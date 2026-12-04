"""In-process brain for the bundled Test Architect Enterprise (TEA) plugin.

The plugin's behaviour is mostly declarative — six ``[workflows.*]`` inject TEA
sessions at ``post_dev_phase`` / ``pre_commit_gate``, and the generic
workflow-overlay convention (``<name>_enabled`` / ``<name>_blocking``) turns the
per-step settings into enable/blocking switches with no code. This module owns
the two things that need logic:

  * the **readiness gate** (``validate_project``) — fail the run fast, with an actionable
    remediation message, when ``require_tea`` is on but the project has no TEA
    install, so an operator who enabled the plugin without installing TEA learns
    immediately instead of watching every injected session flail.
  * **blocking-gate enforcement** (``on_pre_commit``) — when an operator marks a
    gate step blocking (``trace_blocking`` / ``nfr_blocking`` / ``review_blocking``
    = true), parse that gate's latest TEA artifact at commit time and, on a
    FAIL/CONCERNS verdict, escalate the unit (``ctx.veto("pause", …)``) instead of
    letting it land. ``pre_commit`` is the first vetoable stage *after* the
    ``pre_commit_gate`` workflows have written their artifacts, and both fire
    unconditionally on every path into a commit — review-converged, skip-review
    (``review.trigger="recommended"`` with no follow-up recommended), and the
    review-budget rescue — so the gates evaluate the exact tree about to commit.

**Only reports written during this gate visit count.** The engine stamps when the
unit's ``pre_commit_gate`` stage began (``ctx.gate_started_at``); a report older
than that stamp (less ``FRESH_SLACK_S``) is stale — an earlier attempt's, or a
committed one — and is ignored. Per gate the candidates are the unit's scoped
reports, then the ``system`` scoped reports, then the flat legacy reports, whatever
the config format: a central-TOML install can still run the classic skills that
write flat files.

Enforcement is **fail-open by design**: if a gate has no blocking flag, no fresh
artifact, or an artifact that can't be parsed into a known verdict, the commit is
never blocked. An unknown format must never wrongly stop a commit — only a
confidently-parsed FAIL/CONCERNS on an operator-marked-blocking gate escalates.
Every blocking gate's outcome is recorded per unit in ``ctx.shared["tea_gates"]``
and noted to the run journal (``plugin-note``, code ``tea.<gate>.<outcome>``). A
TEA config that cannot be read while a gate is blocking pauses the unit
(``tea.config.unreadable``): the reports cannot even be located, so failing open
there would be silent.
"""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, NamedTuple

from bmad_loop.bmadconfig import (
    BmadConfigError,
    has_module,
    read_module_value,
    resolve_config_path,
)
from bmad_loop.plugins.model import Plugin, PluginError

if TYPE_CHECKING:
    from bmad_loop.plugins.context import HookContext

# The gate steps that expose a ``*_blocking`` flag (the pre_commit_gate steps
# an operator is likely to enforce). Generation steps (td/atdd/automate) stay
# advisory by design and are deliberately absent — they are never gate-enforced.
GATE_STEPS = ("trace", "nfr", "review")

# Verdicts that escalate a blocking gate. PASS / WAIVED (an explicit human
# approval to proceed) / an unknown-or-not-evaluated verdict never block.
BLOCKING_VERDICTS = frozenset({"FAIL", "CONCERNS"})
NOT_EVALUATED = "NOT_EVALUATED"
DEFAULT_ARTIFACTS = "{project-root}/_bmad-output/test-artifacts"
LEGACY_CONFIG = Path("_bmad/tea/config.yaml")
GATE_FOLDERS = {"trace": "trace", "nfr": "nfr", "review": "test-review"}

# Where each gate writes its decision, in probe order (first parseable wins).
#   * "json"     — a TEA machine-readable file; read ``gate_status`` / ``decision``
#   * "md_trace" — the trace report's ``## Gate Decision: <verdict>`` heading
#   * "md_nfr"   — the NFR report's ``**Overall Status:** / **Gate Status:**`` line
#   * "md_review"— the test-review report's ``**Recommendation**:`` line
# Paths are relative to TEA's configured ``test_artifacts`` directory. trace
# emits JSON for exactly this purpose, so it is preferred over its markdown.
GATE_ARTIFACTS: dict[str, tuple[tuple[str, str], ...]] = {
    "trace": (
        ("json", "gate-decision.json"),
        ("json", "e2e-trace-summary.json"),
        ("md_trace", "traceability-matrix.md"),
    ),
    "nfr": (("md_nfr", "nfr-assessment.md"),),
    "review": (("md_review", "test-review.md"),),
}

# A report counts only when written during this gate visit: its mtime must be on or
# after the engine's ``gate_started_at`` stamp, less this slack. FAT records mtimes
# at 2 s granularity and SMB shares can round similarly, so a report written in the
# first instant of the visit may read up to ~2 s older than the stamp.
FRESH_SLACK_S = 2.0

# The per-gate outcome vocabulary (recorded in the ``tea_gates`` breadcrumb):
#   read          a fresh report gave PASS / CONCERNS / FAIL / WAIVED
#   unstamped     a report gave a verdict, read regardless of age, because the unit
#                 has no gate stamp (a COMMITTING resume of a pre-upgrade run)
#   not_evaluated a fresh report says NOT_EVALUATED (not gate-eligible; fail-open)
#   unparseable   fresh report(s) exist, none yields a verdict
#   stale         report(s) exist, none was written during this gate visit
#   no_scope      the unit has no TeA run key, and no fresh system / flat report exists
#   missing       no candidate report exists at all
ENFORCED_OUTCOMES = frozenset({"read", "unstamped"})

# Labels that precede a verdict on a markdown gate line, per artifact kind.
_LABELS: dict[str, tuple[str, ...]] = {
    "md_trace": ("gate decision",),
    "md_nfr": ("gate status", "overall status", "overall_status"),
    "md_review": ("recommendation",),
}

# test-review's recommendation vocabulary, matched at the start of the value in this
# order: "Request Changes" before "Approve" (which also covers "Approve with
# Comments"), then "Block" / "Blocked".
_REVIEW_VERDICTS = (
    (r"request\s+changes?\b", "CONCERNS"),
    (r"approved?\b", "PASS"),
    (r"block(?:ed)?\b", "FAIL"),
)


class GateResult(NamedTuple):
    """One blocking gate's evaluation: the verdict read (or None), its outcome (see
    the vocabulary above), and the report it came from (None without a verdict)."""

    verdict: str | None
    outcome: str
    path: Path | None


def _run_key(ctx: HookContext) -> str | None:
    """Map Loop's bound unit to TeA's run key (its ``story-identity`` contract).

    * A sweep bundle has no story: ``system``.
    * A ticket (``ctx.ticket``, the plugin API's ``TicketView``) is keyed by its
      own folder (``ticket.epic_slug``): an ``epic-*`` entry is
      ``<init>--e<epic_id>-s<id>`` (``<init>--<epic folder>-s<id>`` when the
      initiative table does not number the epic), where ``<init>`` is the run's
      initiative minus ``initiative-``; an ``initiative-*`` entry is
      ``<folder minus initiative->--s<id>``; a ``backlog`` entry is
      ``backlog--<leaf stem>``. Any other folder has no key.
    * A story is its spec file's stem, or its story key with ``.`` -> ``-`` when it
      has no spec.

    Keys are never slugged; one carrying a path separator is refused (None), since
    TeA would read it as a directory."""
    if ctx.sweep_bundle:
        return "system"
    ticket = ctx.ticket
    if ticket is None:
        if ctx.spec_file:
            key = PurePath(ctx.spec_file).stem
        else:
            key = (ctx.story_key or "").replace(".", "-")
    elif not ticket.id and ticket.epic_slug != "backlog":
        return None
    elif ticket.epic_slug.startswith("epic-"):
        initiative = (ctx.initiative or "").removeprefix("initiative-")
        if not initiative:
            return None
        epic = f"e{ticket.epic_id}" if ticket.epic_id else ticket.epic_slug
        key = f"{initiative}--{epic}-s{ticket.id}"
    elif ticket.epic_slug.startswith("initiative-"):
        container = ticket.epic_slug.removeprefix("initiative-")
        if not container:
            return None
        key = f"{container}--s{ticket.id}"
    elif ticket.epic_slug == "backlog":
        key = f"backlog--{PurePath(ticket.ref).stem}"
    else:
        return None
    if not key or "/" in key or "\\" in key:
        return None
    return f"story-{key}"


def _value(text: str) -> str:
    """A label's value with emphasis and leading status icons stripped (``⚠️
    CONCERNS`` -> ``CONCERNS``). A leading ``{`` or ``[`` survives, so a template
    placeholder never reads as a verdict."""
    return re.sub(r"^[^\w{\[]+", "", text.strip().strip("*` "))


def _verdict(text: str) -> str | None:
    """The gate verdict at the start of a value, including NOT_EVALUATED, or None."""
    match = re.match(r"(NOT_EVALUATED|CONCERNS|FAIL|WAIVED|PASS)\b", _value(text).upper())
    return match[1] if match else None


def _markdown_verdict(text: str, kind: str) -> str | None:
    """The verdict on the first labeled line of a markdown gate report, by label
    priority. The label may follow a heading, list or blockquote marker (``## ``,
    ``- ``, ``* ``, ``> ``). A placeholder value (``{PASS | FAIL}``) is skipped; a
    table row never matches, as it starts with ``|``; a value that merely contains
    ``|`` (``CONCERNS | P1 72%``) is read."""
    for label in _LABELS[kind]:
        pattern = rf"^[ \t]*(?:[-*>][ \t]+)*(?:#+[ \t]+)?\**{label}\**[ \t]*:[ \t]*([^\n]+)"
        for match in re.finditer(pattern, text, re.IGNORECASE | re.MULTILINE):
            value = _value(match[1])
            if not value or value.startswith("{"):
                continue
            if kind != "md_review":
                verdict = _verdict(value)
            else:
                verdict = next(
                    (v for word, v in _REVIEW_VERDICTS if re.match(word, value, re.IGNORECASE)),
                    None,
                )
            if verdict is not None:
                return verdict
    return None


def _report_ref(path: Path, project: Path) -> str:
    """``path`` relative to the project in posix form, or absolute (posix) when the
    artifacts dir lies outside it."""
    for base in (project, project.resolve()):
        try:
            return path.relative_to(base).as_posix()
        except ValueError:
            continue
    return path.as_posix()


class TeaPlugin(Plugin):
    """Trust-gated in-process plugin (loads only when "tea" is in
    ``[plugins] enabled``). Owns the TEA readiness gate + blocking-gate
    enforcement at commit."""

    # a readiness failure is a deliberate config rejection raised from validate()
    # (fails the run fast), not an isolated hook crash — so fail_closed stays off.
    # Enforcement (on_pre_commit) is fail-open too: a parse failure must never
    # wrongly block. A config fault on a blocking gate is caught and paused, never
    # raised, so the bus does not disable the plugin over it.
    fail_closed = False

    # ----------------------------------------------------------- validation

    def validate_project(self, policy: Any, project: Path) -> None:
        """Readiness gate: with ``require_tea`` on, refuse to start unless TEA is set
        up in the selected project — a ``[modules.tea]`` table in BMAD's central
        config (its ``test_artifacts`` must resolve) or a legacy
        ``_bmad/tea/config.yaml``. Raising here propagates through
        ``registry.validate`` so the run fails fast at startup rather than launching
        sessions that each invoke a missing workflow."""
        if not self._require_tea():
            return
        try:
            if self._current_artifacts_dir(project) is not None:
                return
        except BmadConfigError as error:
            raise PluginError(f"plugin 'tea': {error}") from error
        if not (project / LEGACY_CONFIG).is_file():
            raise PluginError(
                "plugin 'tea': the Test Architect Enterprise (TEA) module is not "
                f"installed in this project (missing [modules.tea] in "
                f"{project / '_bmad' / 'config.toml'} "
                f"and legacy {project / LEGACY_CONFIG}). Install the TEA skills and run "
                "`bmad setup tea`, or set require_tea = false under [plugins.tea] "
                "in .bmad-loop/policy.toml."
            )

    # --------------------------------------------------------- enforcement

    def on_pre_commit(self, ctx: "HookContext") -> None:
        """Blocking-gate enforcement. For each gate an operator marked blocking (and
        left enabled), read the report its gate session wrote during this visit
        under the configured ``test_artifacts`` dir (see :meth:`_gate_verdict`) and,
        on a FAIL/CONCERNS verdict, ``pause``-veto so the unit escalates for human
        review instead of committing. Each blocking gate's verdict, outcome and
        report path are recorded under ``ctx.shared["tea_gates"][story_key]``.

        Each blocking gate's outcome is also noted (``ctx.note``, journalled as a
        ``plugin-note`` with code ``tea.<gate>.<outcome>``), so a gate that fails
        open is visible in the run journal.

        Fail-open throughout: a gate with no blocking flag, no fresh report, or an
        unparseable or NOT_EVALUATED one contributes nothing. Only confidently-parsed
        blocking verdicts escalate. The one exception is a config fault: when the
        TEA config cannot be read, the reports cannot be located at all, so the unit
        pauses (note ``tea.config.unreadable``) instead of the hook raising. ``pre_commit`` honors only a ``pause`` veto
        (a COMMITTING task has no legal move to DEFERRED), which is the right
        "blocking gate failed" semantic — escalate-for-human."""
        gates = [
            gate
            for gate in GATE_STEPS
            if self.settings.get(f"{gate}_enabled", True) and self.settings.get(f"{gate}_blocking")
        ]
        if not gates:
            return  # nothing flagged blocking -> advisory only, no artifact read

        # Resolve the tree TEA wrote into: the unit's worktree (where the
        # pre_commit_gate sessions just ran), falling back to the repo root.
        # Under isolation = none the two coincide.
        root = ctx.project_dir or ctx.worktree or ctx.repo_root
        if not root:
            return  # fail-open: no tree to inspect
        project = Path(root)
        # Config format only picks where reports live; it never picks which reports
        # count (a central-TOML install may still run the flat-writing classic skills).
        try:
            current = self._current_artifacts_dir(project)
            artifacts_dir = current if current is not None else self._legacy_artifacts_dir(project)
        except (BmadConfigError, OSError) as error:
            # A blocking gate whose reports cannot be located is not "no report":
            # pause the unit (fail loud) rather than raise, which would make the bus
            # disable the plugin for the rest of the run.
            ctx.note("tea.config.unreadable", str(error))
            ctx.veto(
                "pause",
                f"TEA config unreadable: {error}. Fix the TEA configuration "
                "(`[modules.tea]` in _bmad/config.toml), then resume the run.",
            )
            return
        run_key = _run_key(ctx)

        record: dict[str, dict[str, str | None]] = {}
        failed: list[tuple[str, str]] = []
        for gate in gates:
            result = self._gate_verdict(gate, artifacts_dir, run_key, ctx.gate_started_at)
            report = None if result.path is None else _report_ref(result.path, project)
            record[gate] = {"verdict": result.verdict, "outcome": result.outcome, "report": report}
            ctx.note(
                f"tea.{gate}.{result.outcome}",
                f"verdict={result.verdict or '-'} report={report or '-'}",
            )
            # fail-open: only an enforced FAIL/CONCERNS blocks; missing, stale,
            # unparseable, no-scope and NOT_EVALUATED results never do.
            if result.outcome in ENFORCED_OUTCOMES and result.verdict in BLOCKING_VERDICTS:
                failed.append((gate, result.verdict))

        # breadcrumb for the operator / journal: what each blocking gate of this
        # unit decided, and why (keyed per unit, so units never merge).
        ctx.shared.setdefault("tea_gates", {})[ctx.story_key or ""] = record
        if failed:
            detail = ", ".join(f"{gate}={verdict}" for gate, verdict in failed)
            ctx.veto(
                "pause",
                f"TEA blocking gate(s) failed for {ctx.story_key or 'unit'}: {detail}. "
                f"Review the gate artifacts under {artifacts_dir}, resolve the "
                "findings, then resume the run.",
            )

    # -------------------------------------------------------------- helpers

    def _require_tea(self) -> bool:
        return bool(self.settings.get("require_tea", True))

    def _current_artifacts_dir(self, project: Path) -> Path | None:
        """TEA's ``test_artifacts`` dir from BMAD's central config, canonicalized, or
        None when the project has no ``[modules.tea]`` (a legacy or absent install).
        An unset key under a present table is TEA's installer default. Raises
        :class:`BmadConfigError` on an unreadable layer or a value that is not a
        non-blank string."""
        hit = read_module_value(project, "tea", "test_artifacts")
        if hit is None:
            if not has_module(project, "tea"):
                return None
            raw, origin = DEFAULT_ARTIFACTS, "the default `modules.tea.test_artifacts`"
        else:
            raw, origin = hit
        if not isinstance(raw, str):
            raise BmadConfigError(f"{origin} must be a string, got {type(raw).__name__}")
        if not raw.strip():
            raise BmadConfigError(f"{origin} must not be empty")
        return resolve_config_path(raw, project, origin)

    def _legacy_artifacts_dir(self, root: Path) -> Path:
        """Preserve classic YAML path and token handling."""
        value = DEFAULT_ARTIFACTS
        try:
            for raw in (root / LEGACY_CONFIG).read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if line.startswith("test_artifacts:"):
                    value = line.split(":", 1)[1].strip().strip("\"'")
                    break
        except OSError:
            pass
        value = value.replace("{project-root}", str(root)).replace(
            "{output_folder}", str(root / "_bmad-output")
        )
        return root / value

    def _gate_verdict(
        self, gate: str, artifacts_dir: Path, run_key: str | None, started_at: float | None
    ) -> GateResult:
        """Evaluate one gate from the reports written during this gate visit.

        Candidates, in order: the unit's scoped reports (``<folder>/<stem>-<key>``,
        in ``GATE_ARTIFACTS`` order), then the ``system`` scoped reports (a sweep's
        own key, or a story's fallback when TeA could not resolve its target), then
        the flat legacy reports. A candidate counts only when its mtime is on or
        after ``started_at - FRESH_SLACK_S``; the first counted report that yields a
        verdict wins. With no stamp (``started_at`` None) every report counts, as
        before stamps existed, and a verdict's outcome is ``unstamped``."""
        candidates = self._candidates(gate, artifacts_dir, run_key)
        threshold = None if started_at is None else started_at - FRESH_SLACK_S
        exists = fresh = False
        for kind, path in candidates:
            try:
                info = path.stat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            exists = True
            if threshold is not None and info.st_mtime < threshold:
                continue
            fresh = True
            try:
                verdict = self._parse_artifact(kind, path)
            except (OSError, ValueError, RecursionError):
                continue
            if verdict == NOT_EVALUATED:
                return GateResult(verdict, "not_evaluated", path)
            if verdict is not None:
                return GateResult(verdict, "read" if threshold is not None else "unstamped", path)
        if fresh:
            return GateResult(None, "unparseable", None)
        if run_key is None:
            return GateResult(None, "no_scope", None)
        return GateResult(None, "stale" if exists else "missing", None)

    def _candidates(
        self, gate: str, artifacts_dir: Path, run_key: str | None
    ) -> list[tuple[str, Path]]:
        names = GATE_ARTIFACTS[gate]
        folder = artifacts_dir / GATE_FOLDERS[gate]
        keys = [run_key] if run_key is not None and run_key != "system" else []
        keys.append("system")
        scoped = [
            (kind, folder / f"{PurePath(name).stem}-{key}{PurePath(name).suffix}")
            for key in keys
            for kind, name in names
        ]
        return scoped + [(kind, artifacts_dir / name) for kind, name in names]

    def _parse_artifact(self, kind: str, path: Path) -> str | None:
        """Extract a gate verdict from one artifact, by kind. Scoped and flat reports
        share one parser."""
        text = path.read_text(encoding="utf-8")
        if kind == "json":
            data = json.loads(text)
            if isinstance(data, dict):
                raw = data.get("gate_status") or data.get("decision")
                if isinstance(raw, str):
                    return _verdict(raw)
            return None
        return _markdown_verdict(text, kind)
