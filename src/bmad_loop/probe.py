"""`bmad-loop probe-adapter`: collect + sanitize adapter-finalization data.

Finalizing a generic-adapter CLI profile needs facts that live in no doc: the
CLI's exact hook payload shape (field names/casing, whether transcript_path /
session_id / cwd are present), where its transcript lives and in what format,
and the token-usage schema a `usage_parser` must read. This command pulls all of
that and runs it through the audited :mod:`bmad_loop.sanitize` chokepoint, so a
user of any coding CLI can run one command and paste back a clean, content-free
report.

Two strategies, one report shape:

- SCAN (default, zero process launch beyond ``--version``/``--help``): locate the
  newest already-existing transcript by convention, read the declared hook config,
  infer the token schema. Works whenever the user has used the CLI before.
- PROBE (``--probe``, opt-in): register the full-payload capture hook for every
  native event, launch one trivial content-free turn in a tmux window, capture each
  event's complete payload, then tear down. The raw capture and the launch log live
  only in an ephemeral ``mkdtemp`` dir, which is ``rmtree``'d in a ``finally`` (even
  on exception / Ctrl-C). The hook script and its config sit in that same dir for
  every dialect but ``codex-hooks-json``: Codex keys hook trust by config path and
  hash, so a fresh temp dir always reads untrusted. Codex therefore gets a stable
  per-user workspace (:func:`probe_workspace`, under the state root) that is reset
  on every run and rewritten with the same bytes, so a one-time trust grant there
  keeps holding. It holds only the hook script and the config — never captures or
  logs — and is deliberately left in place for the operator to open Codex in.

A third, separate probe, :func:`launch_screen_probe`, launches the CLI with no
prompt and only watches its first screen for a parked startup dialog — zero
tokens; it shares the tmux launcher and the availability checks, not the report.

One finding, two render targets: :func:`render_markdown` for the human report
(the CLI default) and :func:`render_json` for the machine-readable document that
``--json`` emits instead (the :mod:`bmad_loop.machine` contract — one object on
stdout, nothing else). The document carries :data:`SCHEMA_VERSION` as a top-level
``schema_version``; do not confuse it with the document's ``version`` key, which
holds the *probed CLI's* own ``--version`` output.

Safety model — the same two layers as :mod:`bmad_loop.diagnostics` (closed by
#199). Captured data is scrubbed/reduced at COLLECTION time (captured payloads
ship as key-path:type *schema*, never values; paths are per-component redacted
with the project basename routed through a :class:`sanitize.Pseudonymizer`
alias), and both renderers run :func:`sanitize.guard` over their own rendered
bytes before returning — a hard-rule hit (email/secret/home-path/url-creds/
username) refuses to emit, while a stray occurrence of a registered alias
original is repaired, re-verified, and disclosed. The residual is stated
honestly: identifier-shaped proprietary values the probe cannot know about
(an arbitrary slug in a dynamic key, say) match no hard rule and no registered
extra, so the guard cannot see them — which is why collection reduces payloads
to shape instead of trying to enumerate what might be sensitive.
"""

from __future__ import annotations

import errno
import glob
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Literal

import regex

from . import childrun, platform_util, runs, sanitize
from .adapters.generic import PARKED_PROMPT_MATCH_TIMEOUT_S
from .adapters.multiplexer import MultiplexerError, TerminalMultiplexer, get_multiplexer
from .adapters.panematch import Hit, MatchTimeout, match_rows, screen_rows
from .adapters.profile import CLIProfile
from .install import (
    gated_hook_events,
    hook_config_text,
    merge_hooks,
    read_relay_registration,
)
from .process_host import ProcessHostError, get_process_host

# cmd_probe catches `probe.LeakDetected` around the renderers, mirroring
# diagnostics — the noqa keeps ruff's F401 autofix from deleting the re-export.
from .sanitize import LeakDetected  # noqa: F401 — re-export
from .signals import SignalWatcher
from .tokens import _jsonl_entries, codex_home, read_usage

# Version of the `--json` document (machine.py contract). Distinct from the
# document's `version` key, which holds the *probed CLI's* `--version` output.
# v2: `captured_events[].payload` (scrubbed values) was removed in favor of
# `payload_schema` (key paths + leaf types, never values) — a field removal,
# which the additive-only contract says must bump the version (#199).
SCHEMA_VERSION = 2

# Per-parser transcript-location conventions (from tokens.py docstrings).
TRANSCRIPT_GLOBS = {
    "claude-jsonl": "~/.claude/projects/*/*.jsonl",
    "codex-rollout": "~/.codex/sessions/*/*/*/rollout-*.jsonl",
    "gemini-chat": "~/.gemini/tmp/*/chats/session-*.jsonl",
    "copilot-events": "~/.copilot/session-state/*/events.jsonl",
    "antigravity-transcript": (
        "~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl"
    ),
}
# Fallback family glob keyed by the `cli` name, so a CLI whose usage_parser is
# "none" (a freshly added profile, or an override that turns the parser off)
# still gets transcript discovery.
FAMILY_GLOBS = {
    "claude": "~/.claude/projects/*/*.jsonl",
    "codex": "~/.codex/sessions/*/*/*/rollout-*.jsonl",
    "gemini": "~/.gemini/tmp/*/chats/session-*.jsonl",
    "copilot": "~/.copilot/session-state/*/events.jsonl",
    # agy (Antigravity CLI) writes one transcript per conversation, keyed by
    # conversationId. Verified against agy 1.1.3 by capturing a live Stop hook,
    # whose transcriptPath is exactly this shape. Note `transcript_full.jsonl`,
    # not `transcript.jsonl` — agy's own hooks.md shows a WORKSPACE-relative
    # `<ws>/.gemini/antigravity/transcript.jsonl` in its payload example, but
    # that is illustrative: the real path is home-rooted, under brain/.
    "antigravity": (
        "~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript_full.jsonl"
    ),
}
# Codex relocates its whole state root with CODEX_HOME. The live tally resolves
# that root through `tokens.codex_home`, so the convention globs above that are
# rooted here follow it too (see `_convention_glob`).
_CODEX_ROOT_PREFIX = "~/.codex/"

_TOKEN_KEY_RE = re.compile(
    r"(token|tokens|cached|input|output|prompt|completion|thoughts|usage)", re.I
)

PROBE_HOOK_NAME = "bmad_loop_probe_hook.py"
# Under the state root: one stable live-probe workspace per Codex profile.
PROBE_WORKSPACES_DIR = "probe-workspaces"
_UNSAFE_NAME_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]")
PROBE_PROMPT = "Reply with exactly: OK"
PROBE_TASK_ID = "probe"
PROBE_GRACE_S = 3.0
MAX_SCHEMA_ENTRIES = 200


# --------------------------------------------------------------- dataclasses


@dataclass
class FlagFinding:
    binary: str
    found: bool
    version: str | None = None  # scrubbed
    help: str | None = None  # scrubbed


@dataclass
class TranscriptFinding:
    glob: str | None = None  # the convention glob used (already ~-relative)
    location: str | None = None  # redacted path of the chosen transcript
    fmt: str | None = None  # "jsonl" | "json"
    size_bytes: int | None = None
    line_count: int | None = None
    mtime_date: str | None = None  # date only (no time), UTC
    multiple: bool = False
    note: str | None = None
    real_path: Path | None = None  # NOT rendered; used for schema inference


@dataclass
class TokenSchema:
    parser: str
    entries_scanned: int = 0
    parsed_usage: dict | None = None  # only when parser != "none"
    key_paths: list[str] = field(default_factory=list)  # "a.b.c:int", TYPE only
    token_field_candidates: list[str] = field(default_factory=list)


@dataclass
class EventCapture:
    native_event: str
    canonical_event: str | None
    payload_keys: list[str]  # top-level field names, identifier-gated
    payload_schema: list[str]  # dotted key paths + leaf TYPES only, never values


@dataclass
class ProfileFinding:
    cli: str
    mode: str  # "scan" | "probe"
    known_profile: bool
    binary: str
    parser: str
    dialect: str | None = None
    flags: FlagFinding | None = None
    declared_events: dict = field(default_factory=dict)  # native -> canonical
    registered: bool | None = None  # scan: hooks present in the CLI's config?
    hook_trust: str | None = None  # trusted | untrusted | unverifiable (Codex only)
    # trusted | untrusted | unverifiable — only when --workspace was requested
    workspace_trust: str | None = None
    captured_events: list[EventCapture] = field(default_factory=list)  # probe
    transcript: TranscriptFinding | None = None
    tokens: TokenSchema | None = None
    warnings: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)


@dataclass
class Hints:
    binary: str | None = None
    transcript: str | None = None
    session_dir: str | None = None
    model: str | None = None


# ------------------------------------------------------------ version / help


def _run_capture(argv: list[str], timeout_s: float) -> str | None:
    try:
        # errors="replace" is what keeps run_version_help's documented "Never
        # raises" true (#383): a banner byte the locale codec cannot decode is a
        # UnicodeDecodeError — a ValueError, outside the guard below.
        proc = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=timeout_s
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (proc.stdout or "") + (proc.stderr or "")
    return out.strip() or None


def binary_runs(binary: str, timeout_s: float = 10) -> int | None:
    """Return the exit code of ``binary --version``, or None if it never ran.

    The liveness half of a PATH check. ``shutil.which`` answers "a file with that
    name is on PATH and has the execute bit", which a dead WSL/npm shim satisfies
    while every launch of it fails (#294) — so ``validate`` reported OK on an
    install that could not start a session. Running the binary once is the only
    thing that separates the two.

    Never raises, and that is load-bearing rather than defensive style: machine.py
    records that every gate in ``cmd_validate`` runs inside a ``try`` so "the
    command has no error path of its own — its rc is purely the verdict". A probe
    that raised would give it one. The guard names ``_run_capture``'s families
    plus ``ProcessHostError``, the one fault the tree kill adds (a bogus
    ``BMAD_LOOP_PROCESS_HOST`` override surfaces there). The output is never read;
    :func:`childrun.run_argv` decodes it with ``errors="replace"``, so no
    ``UnicodeDecodeError`` can escape either.

    None (could not launch, timed out, or interrupted before spawning) and a
    nonzero code are separate answers to the caller, not one sentinel: the first
    has no return code to report.

    Bounded by :func:`childrun.run_argv`, not ``subprocess.run``: on timeout the
    latter killed only the root and then waited on the pipes with no bound, so a
    Windows ``.cmd`` shim — rooted at ``cmd.exe``, the real program its child —
    returned only when that child exited by itself (a 0.5 s timeout measured at
    120 s). ``run_argv`` kills the whole tree and bounds the drain. It is also
    stop-aware, but no hard-stop probe is installed here: ``cmd_validate`` never
    runs inside ``Engine.run``, and the probe only reads the stop channel.

    ``stdin=DEVNULL`` (``run_argv``'s spawn) is required, not cosmetic. With the
    caller's tty inherited, a shim that prompts blocks on the read for the whole
    timeout — measured 4.00s against 0.00s — inside an interactive command.

    Not folded into :func:`run_version_help`, which discards the return code by
    design and spawns TWO children (``--version`` then ``--help``) at ``timeout_s``
    each: reusing it would cost up to 20s per profile here.
    """
    try:
        run = childrun.run_argv([binary, "--version"], cwd=None, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError, ProcessHostError):
        return None
    if run.timed_out or run.interrupted:
        return None
    return run.returncode


def binary_version_text(binary: str, timeout_s: float = 10) -> str | None:
    """The first line of ``binary --version`` output (stdout, then stderr), or
    None when it could not run, timed out, exited nonzero, or printed nothing.

    Never raises, for :func:`binary_runs`'s reason (cmd_validate has no error
    path of its own), and bounded by the same :func:`childrun.run_argv`. A
    failed run is None rather than a reason; the caller reports it."""
    try:
        run = childrun.run_argv([binary, "--version"], cwd=None, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError, ProcessHostError):
        return None
    if run.timed_out or run.interrupted or run.returncode != 0:
        return None
    output = ((run.stdout or "") + (run.stderr or "")).strip()
    return output.splitlines()[0] if output else None


def run_version_help(binary: str, timeout_s: float = 10) -> FlagFinding:
    """Scrubbed ``--version``/``--help`` for a binary. Never raises."""
    if not shutil.which(binary):
        return FlagFinding(binary=binary, found=False)
    version = _run_capture([binary, "--version"], timeout_s)
    help_txt = _run_capture([binary, "--help"], timeout_s)
    return FlagFinding(
        binary=binary,
        found=True,
        version=(
            sanitize.scrub_text(version, max_lines=5, max_chars=sanitize.SCRUB_TEXT_MAX_CHARS)
            if version
            else None
        ),
        help=(
            sanitize.scrub_text(help_txt, max_lines=80, max_chars=sanitize.SCRUB_TEXT_MAX_CHARS)
            if help_txt
            else None
        ),
    )


# ------------------------------------------------------ transcript discovery


def _redact_location(path: Path, aliases: dict[str, str] | None = None) -> str:
    """Redact a path to a paste-safe form: home -> ``~``, any known-sensitive
    component (e.g. the project directory name, which is identifier-shaped and
    would pass the gate below verbatim) -> its pseudonymizer alias, and any
    other component that isn't a plain machine identifier (e.g. a munged-cwd
    dir that embeds a username) -> ``<redacted>``. The session-id filename
    usually survives."""

    def comp(c: str) -> str:
        if aliases and c in aliases:
            return aliases[c]
        # The username check closes a hole the identifier gate leaves open:
        # a component like `pytest-of-alice` (or a $TMPDIR under /var/folders
        # named after the user) is identifier-shaped yet names the user — and
        # the egress guard's username hard rule would refuse the whole report.
        if not sanitize.looks_like_identifier(c) or sanitize.embeds_current_username(c):
            return "<redacted>"
        return c

    home = Path(os.path.expanduser("~"))
    try:
        rel = path.relative_to(home)
        return "/".join(["~", *(comp(c) for c in rel.parts)])
    except ValueError:
        # ``parts[0]`` is the anchor on an absolute path. A bare root separator
        # ("/" on POSIX, "\\" for a rooted path on Windows) is structure, not a
        # component: drop it, or the identifier gate turns the separator itself
        # into a phantom leading ``<redacted>``. A drive or UNC anchor ("C:\\",
        # "\\\\server\\share\\") does carry content, so it stays and is judged.
        parts = list(path.parts)
        if parts and parts[0] in ("/", "\\"):
            parts.pop(0)
        return "/" + "/".join(comp(c) for c in parts if c)


def _describe_transcript(
    path: Path,
    *,
    glob_pat: str | None,
    multiple: bool,
    aliases: dict[str, str] | None = None,
) -> TranscriptFinding:
    try:
        stat = path.stat()
        size = stat.st_size
        mtime_date = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
    except OSError:
        size, mtime_date = None, None
    line_count = None
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            line_count = sum(1 for _ in f)
    except OSError:
        pass
    return TranscriptFinding(
        glob=glob_pat,
        location=_redact_location(path, aliases),
        fmt="jsonl" if path.suffix == ".jsonl" else (path.suffix.lstrip(".") or "unknown"),
        size_bytes=size,
        line_count=line_count,
        mtime_date=mtime_date,
        multiple=multiple,
        real_path=path,
    )


def _newest(paths: list[Path]) -> Path:
    return max(paths, key=lambda p: p.stat().st_mtime if p.exists() else 0)


def _convention_glob(pattern: str, env: Mapping[str, str]) -> tuple[str | None, str]:
    """The ``(search, display)`` forms of a convention glob.

    A ``~/.codex/``-rooted pattern searches under ``tokens.codex_home(env)``, the
    root live sessions tally from; the root is escaped, so it matches literally
    as live resolution does. Its display names ``$CODEX_HOME`` rather than the
    configured path: the glob renders verbatim, without `_redact_location`.
    ``search`` is None when no codex root can be determined."""
    if not pattern.startswith(_CODEX_ROOT_PREFIX):
        return os.path.expanduser(pattern), pattern
    rest = pattern[len(_CODEX_ROOT_PREFIX) :]
    root = codex_home(env)
    search = None if root is None else os.path.join(glob.escape(str(root)), rest)
    display = f"$CODEX_HOME/{rest}" if env.get("CODEX_HOME") else pattern
    return search, display


def discover_transcript(
    parser: str,
    *,
    cli: str,
    hints: Hints,
    aliases: dict[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> TranscriptFinding | None:
    """Locate the newest existing transcript via override or convention glob.

    ``env`` is the environment the CLI runs under (default: this process's);
    the codex globs resolve CODEX_HOME from it."""
    if hints.transcript:
        path = Path(hints.transcript).expanduser()
        if not path.is_file():
            return TranscriptFinding(note=f"--transcript path does not exist: {path.name}")
        return _describe_transcript(path, glob_pat=None, multiple=False, aliases=aliases)

    if hints.session_dir:
        base = Path(hints.session_dir).expanduser()
        matches = sorted(base.glob("**/*.jsonl")) or sorted(base.glob("**/*.json"))
        if not matches:
            return TranscriptFinding(note=f"no *.jsonl/*.json under --session-dir {base.name}")
        return _describe_transcript(
            _newest(matches), glob_pat=None, multiple=len(matches) > 1, aliases=aliases
        )

    pattern = TRANSCRIPT_GLOBS.get(parser) or FAMILY_GLOBS.get(cli)
    if not pattern:
        return TranscriptFinding(
            note="no transcript-location convention for this CLI; "
            "pass --transcript PATH or --session-dir DIR"
        )
    search, display = _convention_glob(pattern, os.environ if env is None else env)
    matches = [Path(p) for p in glob.glob(search)] if search is not None else []
    matches = [p for p in matches if p.is_file()]
    if not matches:
        return TranscriptFinding(
            glob=display,
            note="no existing transcript matched the convention glob; "
            "use --transcript / --session-dir, or run --probe",
        )
    return _describe_transcript(
        _newest(matches), glob_pat=display, multiple=len(matches) > 1, aliases=aliases
    )


# ---------------------------------------------------------- schema inference


def _type_name(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return "other"


def _walk_paths(obj, prefix: str, out: set[str]) -> None:
    """Collect dotted key paths with the LEAF TYPE only (never values); list
    indices collapse to ``[]`` so ``messages[].tokens.input:int`` is one path.

    A dict key that isn't a plain identifier (e.g. a transcript that keys by
    relative file path or a per-file backup id) is collapsed to ``<key>`` —
    static field names (the ones a parser keys on, like ``input_tokens``) survive
    untouched, but dynamic keys can't leak paths/content into the summary. A
    credential-shaped key (``ghp_…`` as a map key) is identifier-shaped yet must
    not ship, so it collapses too — the same hole :func:`sanitize.scrub_json`
    closes for values."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            key = str(key)
            if not sanitize.looks_like_identifier(key) or sanitize.looks_like_secret(key):
                key = "<key>"
            child = f"{prefix}.{key}" if prefix else key
            _walk_paths(value, child, out)
    elif isinstance(obj, list):
        child = f"{prefix}[]"
        for value in obj:
            _walk_paths(value, child, out)
    else:
        out.add(f"{prefix}:{_type_name(obj)}")


def _is_token_candidate(path: str) -> bool:
    name, _, typ = path.rpartition(":")
    if typ != "int":
        return False
    last = name.split(".")[-1].replace("[]", "")
    return bool(_TOKEN_KEY_RE.search(last))


def infer_token_schema(
    parser: str, path: Path, *, max_entries: int = MAX_SCHEMA_ENTRIES
) -> TokenSchema:
    """Structural key-path summary (types only) + token-field candidates.

    Works even when ``parser == "none"``: the candidates are exactly what a
    maintainer needs to write a parser for a brand-new CLI. When a real parser
    exists, its parsed integer counts are included as a self-check.
    """
    paths: set[str] = set()
    scanned = 0
    for entry in _jsonl_entries(path):
        if scanned >= max_entries:
            break
        scanned += 1
        _walk_paths(entry, "", paths)
    candidates = sorted(p for p in paths if _is_token_candidate(p))
    parsed = None
    if parser != "none":
        usage = read_usage(parser, path)
        if usage is not None:
            parsed = usage.to_dict()
    return TokenSchema(
        parser=parser,
        entries_scanned=scanned,
        parsed_usage=parsed,
        key_paths=sorted(paths),
        token_field_candidates=candidates,
    )


# --------------------------------------------------------------- hook config


def _hooks_registered(project: Path, profile: CLIProfile) -> tuple[bool, str | None]:
    """``(registered, fault)`` for the bmad-loop relay over the profile's events.

    It goes through :func:`install.read_relay_registration`, the same reader
    ``validate``'s ``hooks.*`` checks and the launch relay warning use, so it reads
    only ``project / profile.hooks.config_path``: project-only is the contract. A
    relay registered in a user- or local-scope settings file (or a CLI's
    managed-policy/plugin hooks) is not seen here, though the CLI may still merge
    it; ``bmad-loop init --cli <profile>`` registers the relay in the project
    config.

    ``fault`` names a broken config — invalid JSON, a non-object top level,
    malformed handlers for a declared event, or an unreadable file (named only by
    exception type) — behind the project-relative config path, never an absolute
    one (the report's egress check refuses home-rooted paths). A fault reads as
    unregistered. A missing file is unregistered with no fault."""
    rel_path = profile.hooks.config_path
    try:
        registration = read_relay_registration(project, profile)
    except (OSError, ValueError) as error:
        return False, f"{rel_path} could not be read ({type(error).__name__})"
    if registration.fault_detail is not None:
        return False, f"{rel_path} {registration.fault_detail}"
    return registration.registered, None


def _check_hook_trust(
    finding: ProfileFinding,
    project: Path,
    profile: CLIProfile,
    binary: str,
    *,
    live: bool = False,
    workspace_label: str | None = None,
) -> None:
    """Codex only: query hook trust at ``project`` and record a non-trusted verdict.
    ``live`` is the ``--probe`` path, where ``project`` is the stable probe
    workspace and ``workspace_label`` its paste-safe spelling for the next step."""
    if profile.hooks.dialect != "codex-hooks-json":
        return
    from .codex_trust import project_hook_trust

    marker = PROBE_HOOK_NAME if live else "bmad-loop"
    trust = project_hook_trust(project, profile, binary=binary, marker=marker)
    finding.hook_trust = trust.status
    if trust.status != "trusted":
        scope = "stable probe workspace" if live else "project checkout"
        # Where Codex applies the main checkout's hooks and trust (a linked
        # worktree), that checkout is where a prompt must be accepted and the
        # relay registered.
        target = "the main checkout" if trust.main_checkout is not None else f"the {scope}"
        finding.warnings.append(
            f"Codex hook trust for {scope} using {finding.binary}: "
            f"{_redacted_trust_reason(trust.reason, project, trust.main_checkout, scope)}"
        )
        if live and trust.status == "untrusted":
            finding.next_steps.append(
                f"Open Codex once in the stable probe workspace `{workspace_label}` "
                f"(cd there and run `{finding.binary}` under the profile's `[env]`, if "
                "it sets any), accept its folder trust and "
                "hooks trust prompts, then re-run "
                f"`bmad-loop probe-adapter {finding.cli} --probe` from your project checkout"
            )
        elif live:
            # unverifiable: a trust grant cannot fix a failed or unreadable query
            finding.next_steps.append(
                "Resolve the Codex hook trust diagnostic and re-run "
                f"`bmad-loop probe-adapter {finding.cli} --probe`"
            )
        elif "stale" in trust.reason:
            finding.next_steps.append(f"Open Codex in {target} and accept its hook trust prompt")
        elif "not registered" in trust.reason or "omitted" in trust.reason:
            finding.next_steps.append(
                f"Re-register the Codex relay with `bmad-loop init --cli {profile.name}`"
                + (" in the main checkout" if trust.main_checkout is not None else "")
            )
        else:
            finding.next_steps.append("Resolve the Codex hook trust diagnostic and re-run the scan")


def _redacted_trust_reason(
    reason: str, project: Path, main_checkout: Path | None, scope: str
) -> str:
    """A trust reason fit for the report: the checkout paths it can name (a linked
    worktree's main-checkout hook file, raw git output about the project) replaced
    by labels, then :func:`sanitize.scrub_text`. Path-aware, because scrub_text
    redacts only the current home and the renderers' leak re-scan refuses the
    whole report over any other home-rooted path (another account's checkout)."""
    labels: dict[str, str] = {}
    for path, label in ((project, f"<{scope}>"), (main_checkout, "<main checkout>")):
        if path is None:
            continue
        try:
            spellings = {str(path), str(path.resolve())}
        except (OSError, RuntimeError):
            spellings = {str(path)}
        for spelling in spellings:
            if len(spelling) > 1:
                labels[spelling] = label
    # longest first: a linked worktree can sit below its main checkout
    for spelling in sorted(labels, key=len, reverse=True):
        reason, _ = sanitize.replace_standalone(reason, spelling, labels[spelling])
    return sanitize.scrub_text(reason)


def check_workspace_trust(finding: ProfileFinding, profile: CLIProfile, workspace: Path) -> None:
    """Read-only: is ``workspace`` in the profile's declared workspace-trust list
    (DW-390)? Sets ``finding.workspace_trust``; a non-trusted verdict adds a
    warning and a next step. The workspace path itself is never rendered — the
    reasons from :func:`workspace_trust.trust_status` are path-free, and the
    settings file is named by its ``~/`` spelling only."""
    from . import workspace_trust

    spec = profile.workspace_trust
    if spec is None:
        return
    status, reason = workspace_trust.trust_status(spec, workspace)
    finding.workspace_trust = status
    if status == "trusted":
        return
    finding.warnings.append(f"workspace trust {status} for the requested workspace: {reason}")
    if status == "unverifiable":
        finding.next_steps.append(
            f"Repair {spec.settings_path}: it must be a JSON object whose "
            f"{spec.key!r} is a list of path strings"
        )
    else:
        finding.next_steps.append(
            f"Run `{profile.binary}` in the project root and trust it; bmad-loop seeds "
            "each worktree from that grant (or trust this workspace directly)"
        )


# ----------------------------------------------------------------- SCAN mode


def scan(
    *,
    cli: str,
    profile: CLIProfile | None,
    project: Path,
    hints: Hints,
    pseudo: sanitize.Pseudonymizer | None = None,
) -> ProfileFinding:
    # Aliases registered up front (the project basename) are routed at
    # collection time so a normal run needs zero egress repairs.
    aliases = {orig: alias for _ns, orig, alias in pseudo.entries()} if pseudo else None
    binary = hints.binary or (profile.binary if profile else cli)
    parser = profile.usage_parser if profile else "none"
    finding = ProfileFinding(
        cli=cli,
        mode="scan",
        known_profile=profile is not None,
        # The finding is render-only; a --binary hint may be an absolute path
        # under $HOME, which must not reach the report (the raw local keeps
        # driving which/--version below).
        binary=sanitize.redact_home(binary),
        parser=parser,
        dialect=profile.hooks.dialect if profile else None,
        declared_events=dict(profile.hooks.events) if profile else {},
    )

    finding.flags = run_version_help(binary)
    if not finding.flags.found:
        # finding.binary, not the raw local: a home-rooted --binary hint in a
        # rendered warning would trip the egress guard's home-path rule.
        finding.warnings.append(
            f"binary {finding.binary!r} not found on PATH — version/help unavailable "
            "(scan continues from on-disk conventions)"
        )

    if profile is not None:
        finding.registered, hook_fault = _hooks_registered(project, profile)
        _check_hook_trust(finding, project, profile, binary)
        if hook_fault is not None:
            finding.warnings.append(f"project hook config {hook_fault}")
            finding.next_steps.append(
                f"fix the project hook config: {hook_fault}; then `bmad-loop init --cli "
                f"{cli}` against this project registers the relay there, or re-run "
                "with --probe"
            )
        elif not finding.registered:
            finding.next_steps.append(
                "hooks not registered in the project hook config "
                f"{profile.hooks.config_path} (only this file is read: a relay in "
                "user- or local-scope settings, managed policy or plugin hooks reads "
                f"as unregistered); `bmad-loop init --cli {cli}` against this project "
                "registers the relay there so a run validates the dialect end-to-end, "
                "or re-run with --probe"
            )

    # The profile's env overlays this process's, as it does for live sessions.
    cli_env = {**os.environ, **profile.env} if profile is not None else None
    finding.transcript = discover_transcript(
        parser, cli=cli, hints=hints, aliases=aliases, env=cli_env
    )
    if finding.transcript and finding.transcript.note:
        finding.warnings.append(finding.transcript.note)
    if finding.transcript and finding.transcript.real_path is not None:
        finding.tokens = infer_token_schema(parser, finding.transcript.real_path)
        if finding.transcript.multiple:
            finding.next_steps.append(
                "multiple fresh transcripts matched; pass --transcript to pin the right one"
            )
    return finding


# ---------------------------------------------------------- PROBE tmux launcher


class _ProbeLauncher:
    """The few multiplexer primitives PROBE needs — deliberately NOT a
    GenericAdapter, which mandates a Policy and story-completion logic irrelevant
    here. Drives the shared backend so PROBE shells out to no multiplexer
    directly."""

    def __init__(self, session_name: str):
        self.session_name = session_name
        self.mux = get_multiplexer()
        # The fault behind the last `start` that returned None, as `Type: message`.
        self.error: str | None = None

    def start(self, argv: list[str], env: dict[str, str], cwd: Path, log_file: Path) -> str | None:
        try:
            self.mux.new_session(self.session_name, cwd, 220, 50)
            command = " ".join(shlex.quote(a) for a in argv)
            # `env` carries the profile's own `[env]` table verbatim, and a
            # profile declaring BMAD_LOOP_STATE_DIR would aim a bmad-loop
            # wrapper in that window at a different state root — and so a
            # different registry, where this very session reads as gone. The
            # pin chokepoint forces the entry to this process's own answer in
            # both arms, the underivable one included (runs.pin_state_root);
            # the engine's window merge applies the same rule.
            window_env = runs.pin_state_root(env)
            window_id = self.mux.new_window(
                self.session_name, PROBE_TASK_ID, cwd, window_env, command
            )
        except MultiplexerError as e:
            self.error = f"{type(e).__name__}: {e}"
            return None
        # pipe-pane may race a window that dies instantly; tolerate failure.
        self.mux.pipe_pane(window_id, log_file)
        return window_id

    def window_alive(self, window_id: str) -> bool:
        return self.mux.window_alive(self.session_name, window_id)

    def kill(self) -> None:
        self.mux.kill_session(self.session_name)


def _resolved_binary(profile: CLIProfile, binary: str) -> str:
    if profile.hooks.dialect == "codex-hooks-json":
        from .codex_trust import resolved_codex_binary

        return resolved_codex_binary(binary, profile.env) or binary
    return binary


def _mux_ready(mux: TerminalMultiplexer) -> bool:
    # Gate on the SELECTED backend's availability rather than a hardcoded
    # `which("tmux")` — a Windows host running herdr (or a future psmux) must
    # still probe. Guarded so a backend whose host probe raises reads as
    # unavailable, exactly like selection's _usable().
    try:
        return bool(mux.available())
    except Exception:  # a raising host probe means "cannot probe", not a crash
        return False


def _binary_found(profile: CLIProfile, binary: str) -> bool:
    if profile.hooks.dialect == "codex-hooks-json":
        from .codex_trust import resolved_codex_binary

        return resolved_codex_binary(binary, profile.env) is not None
    return shutil.which(binary) is not None


def _probe_argv(profile: CLIProfile, binary: str, hints: Hints) -> list[str]:
    binary = _resolved_binary(profile, binary)
    argv = [
        binary,
        *profile.launch_args,
        # Send the probe prompt verbatim, NOT through profile.render_prompt: a
        # content-free turn has no skill name, so a skill-templating prompt_template
        # (copilot, codex) would render a nonexistent .../skills//SKILL.md path the
        # agent hunts for, and the turn never ends within the probe timeout.
        PROBE_PROMPT,
        *profile.bypass_args,
    ]
    if hints.model:
        argv += [profile.model_flag, hints.model]
    return argv


def _captured_transcript_path(capture_dir: Path) -> Path | None:
    """The transcript path the CLI handed a hook on stdin, newest signal first.

    Ground truth beats convention: a CLI that reports its own transcript (agy's
    `transcriptPath`, Claude's `transcript_path`) names the exact file the turn
    was recorded to, including the session id a convention glob can only wildcard.
    """
    import json

    for signal_file in sorted(capture_dir.glob("*.signal.json"), reverse=True):
        try:
            raw = json.loads(signal_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        path = raw.get("transcript_path") if isinstance(raw, dict) else None
        if isinstance(path, str) and path:
            return Path(path).expanduser()
    return None


def _collect_captures(capture_dir: Path, events_map: dict[str, str]) -> list[EventCapture]:
    """Reduce each raw captured payload to its SHAPE: top-level keys and dotted
    key-path:type paths. The payload's diagnostic value for profile authoring is
    where the fields live and what type they are — so no payload *value* of any
    kind ships, which removes the widest identifier-shaped egress surface
    outright (#199). The walk sees the raw dict so leaf types are faithful;
    dynamic (non-identifier) keys collapse to ``<key>`` in both projections."""
    captures: list[EventCapture] = []
    for payload_file in sorted(capture_dir.glob("*.payload.json")):
        import json

        try:
            raw = json.loads(payload_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(raw, dict):
            continue
        native = str(raw.pop("argv_event", "Unknown"))
        paths: set[str] = set()
        _walk_paths(raw, "", paths)
        captures.append(
            EventCapture(
                native_event=native,
                canonical_event=events_map.get(native),
                payload_keys=sorted(
                    str(k) if sanitize.looks_like_identifier(str(k)) else "<key>" for k in raw
                ),
                payload_schema=sorted(paths),
            )
        )
    return captures


def probe_workspace(profile: CLIProfile) -> Path:
    """The stable live-probe workspace for a ``codex-hooks-json`` profile:
    ``<state root>/probe-workspaces/<profile name>``. Codex keys hook trust by
    the config's path and hash, so only a path that survives between runs can
    hold a trust grant. The name is made path-safe: anything outside
    ``[A-Za-z0-9._-]`` becomes ``_``, leading and trailing dots go (an empty
    result becomes ``profile``), and a Windows device name (``nul``, ``CON``)
    gets a ``_`` prefix. A changed name also gets ``-<hex8>`` of the raw name,
    so two profiles that coerce alike (``my codex`` and ``my_codex``) never
    share — and keep resetting — one workspace and its trust grant. Raises
    :class:`runs.StateRootError` when no state root exists."""
    name = _UNSAFE_NAME_CHAR_RE.sub("_", profile.name).strip(".") or "profile"
    if platform_util.names_win32_alias(name):
        name = "_" + name
    if name != profile.name:
        raw = profile.name.encode("utf-8", "surrogatepass")
        name += "-" + hashlib.sha256(raw).hexdigest()[:8]
    return runs.state_root() / PROBE_WORKSPACES_DIR / name


def _workspace_label(path: Path) -> str:
    """Paste-safe spelling of the stable probe workspace: home -> ``~``, and the
    per-component :func:`_redact_location` form when that still names the user
    (a state root under ``/tmp/pytest-of-<user>``, say) or trips any other
    egress-guard rule (an email-shaped component of ``BMAD_LOOP_STATE_DIR``) —
    the guard would otherwise refuse the whole report."""
    label = sanitize.redact_home(str(path))
    if sanitize.embeds_current_username(label) or sanitize.assert_no_leak(label):
        label = _redact_location(path)
    return label


def _reset_probe_workspace(workspace: Path) -> None:
    """Empty ``workspace`` so its contents are exactly what this run writes.

    The directory itself is kept: the untrusted next step sends the operator to
    ``cd`` into it, and removing a shell's cwd strands that shell (``Path.cwd()``
    raises) even after the same path is recreated. It and its
    ``probe-workspaces`` parent are made owner-only (``0o700``; a no-op beyond
    the read-only bit on Windows): Codex trusts the hook config's hash, not the
    script it runs, so a script others can rewrite would run in every later
    trusted session. A link (or junction) or a plain file at either of those two
    paths fails loud as :class:`OSError` rather than being followed; links at
    the state root or above are the operator's layout and are followed. A link
    inside the workspace is removed, never followed."""
    parent = workspace.parent
    parent.parent.mkdir(parents=True, exist_ok=True)
    for directory in (parent, workspace):
        if platform_util.is_link_like(directory):
            raise OSError(errno.ELOOP, "a symlink or junction, not a directory", str(directory))
        directory.mkdir(mode=0o700, exist_ok=True)  # a plain file: FileExistsError
        os.chmod(directory, 0o700)  # tighten one made by an older run or a looser umask
    for child in workspace.iterdir():
        if child.is_dir() and not platform_util.is_link_like(child):
            shutil.rmtree(child)
        else:
            child.unlink()


def probe(
    *,
    cli: str,
    profile: CLIProfile,
    project: Path,
    hints: Hints,
    timeout_s: float = 90,
    keep_temp: bool = False,
    pseudo: sanitize.Pseudonymizer | None = None,
) -> ProfileFinding:
    aliases = {orig: alias for _ns, orig, alias in pseudo.entries()} if pseudo else None
    binary = hints.binary or profile.binary
    finding = ProfileFinding(
        cli=cli,
        mode="probe",
        known_profile=True,
        # render-only; see the identical redaction in scan()
        binary=sanitize.redact_home(binary),
        parser=profile.usage_parser,
        dialect=profile.hooks.dialect,
        declared_events=dict(profile.hooks.events),
    )
    finding.flags = run_version_help(binary)

    # The live probe launches through the selected multiplexer backend (see
    # _ProbeLauncher), so gate on THAT backend's availability (_mux_ready).
    mux = get_multiplexer()
    mux_ready = _mux_ready(mux)
    binary_found = _binary_found(profile, binary)
    if not mux_ready or not binary_found:
        # finding.binary, not the raw local — see the identical note in scan()
        missing = f"multiplexer backend {type(mux).__name__}" if not mux_ready else finding.binary
        finding.warnings.append(f"{missing} not on PATH — cannot probe; falling back to scan")
        scanned = scan(cli=cli, profile=profile, project=project, hints=hints, pseudo=pseudo)
        scanned.mode = "probe"
        return scanned

    # `raw` holds everything a run produces (captures, the launch log) and is
    # rmtree'd in the finally. `workspace` holds the hook script + config and is
    # the launch cwd: `raw` itself, except for Codex (see probe_workspace).
    raw = Path(tempfile.mkdtemp(prefix="bmad-loop-probe-"))
    launcher = _ProbeLauncher(session_name=f"bmad-loop-probe-{raw.name}")
    try:
        capture_dir = raw / "capture"
        capture_dir.mkdir(parents=True, exist_ok=True)

        workspace = raw
        workspace_label: str | None = None
        if profile.hooks.dialect == "codex-hooks-json":
            try:
                workspace = probe_workspace(profile)
                workspace_label = _workspace_label(workspace)
                _reset_probe_workspace(workspace)
            except (runs.StateRootError, OSError) as exc:
                if isinstance(exc, runs.StateRootError):
                    why = sanitize.scrub_text(str(exc))
                else:
                    why = f"{type(exc).__name__}: {exc.strerror or 'unknown error'}"
                where = f" at `{workspace_label}`" if workspace_label else ""
                finding.hook_trust = "unverifiable"
                finding.warnings.append(
                    f"Codex hook trust unverifiable: could not prepare the stable probe "
                    f"workspace{where} ({why})"
                )
                if isinstance(exc, runs.StateRootError):
                    finding.next_steps.append(
                        "Make the bmad-loop state directory resolvable (point "
                        "BMAD_LOOP_STATE_DIR at an absolute, writable directory), then "
                        f"re-run `bmad-loop probe-adapter {cli} --probe`"
                    )
                else:
                    finding.next_steps.append(
                        "Close any Codex session running in the probe workspace and "
                        f"make sure `{workspace_label}` is a directory you own that can be "
                        "emptied (remove a file or symlink at that path or its parent; check "
                        "its parent directory is writable), then re-run "
                        f"`bmad-loop probe-adapter {cli} --probe`"
                    )
                return finding

        # 1. lay down the capture hook + a hook config registered through the very
        #    same merge_hooks `bmad-loop init` uses — so a bad dialect surfaces live.
        hook_src = resources.files("bmad_loop.data").joinpath(PROBE_HOOK_NAME)
        hook_path = workspace / PROBE_HOOK_NAME
        hook_path.write_text(hook_src.read_text(encoding="utf-8"), encoding="utf-8")
        host = get_process_host()
        interp = host.hook_interpreter()
        # `init`'s version gate (#865): an event the probed CLI is too old for
        # would make it skip this whole config, so it stays out — and says so.
        events, gate_notes = gated_hook_events(replace(profile, binary=binary))
        finding.warnings.extend(gate_notes)
        registrations = {
            native: f"{interp} {host.shell_quote(str(hook_path))} {canonical}"
            for native, canonical in events.items()
        }
        config, _ = merge_hooks({}, registrations, profile.hooks.dialect)
        config_path = workspace / profile.hooks.config_path
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(hook_config_text(config, profile.hooks.dialect), encoding="utf-8")

        # The source checkout's trust says nothing about the probe workspace.
        # Query after writing its config and before launching a model turn.
        _check_hook_trust(
            finding, workspace, profile, binary, live=True, workspace_label=workspace_label
        )
        if finding.hook_trust is not None and finding.hook_trust != "trusted":
            return finding

        # 2. launch one trivial content-free turn in a fresh tmux window
        argv = _probe_argv(profile, binary, hints)
        env = {
            **profile.env,
            "BMAD_LOOP_RUN_DIR": str(raw),
            "BMAD_LOOP_TASK_ID": PROBE_TASK_ID,
            "BMAD_LOOP_PROBE_CAPTURE_DIR": str(capture_dir),
        }
        log_file = raw / "probe.log"
        watcher = SignalWatcher(capture_dir)
        launched_ns = time.time_ns()
        window_id = launcher.start(argv, env, workspace, log_file)
        if window_id is None:
            finding.warnings.append("could not launch the CLI in tmux; no events captured")
            return finding

        # 3. completion: first of — canonical Stop for `probe`; any capture file
        #    appeared and the window died; window died; deadline.
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                finding.warnings.append(
                    "no Stop event before --timeout; the CLI may need first-run auth "
                    "(a pending login dialog reads as a timeout). See the log tail below."
                )
                break
            event = watcher.wait_for(
                PROBE_TASK_ID,
                {"Stop"},
                timeout_s=min(remaining, 5.0),
                since_ns=launched_ns,
            )
            if event is not None:
                break
            try:
                alive = launcher.window_alive(window_id)
            except MultiplexerError:
                # transient transport hang is not proof the window died; retry
                # on the next tick rather than mis-reporting a dead CLI window.
                continue
            captured_any = any(capture_dir.glob("*.payload.json"))
            if not alive:
                if not captured_any:
                    finding.warnings.append(
                        "the CLI window died before any hook fired — the dialect may be "
                        f"rejected for {profile.hooks.dialect}, or launch/auth failed. "
                        "See the log tail below."
                    )
                break

        # 4. one short grace poll so a Stop's sibling files all land, then collect.
        time.sleep(PROBE_GRACE_S)
        finding.captured_events = _collect_captures(capture_dir, profile.hooks.events)
        if not finding.captured_events:
            finding.next_steps.append(
                "no hook payloads captured — confirm the CLI is authenticated and that "
                f"the {profile.hooks.dialect} hook config is accepted, then re-run --probe"
            )
            tail = _log_tail(log_file)
            if tail:
                finding.warnings.append("log tail (scrubbed):\n" + tail)

        # 5. transcript: prefer the exact path the CLI handed the hook on stdin
        #    over the convention glob — the payload names this turn's file, while
        #    the glob can only pick the newest match and may land on an unrelated
        #    session. Falls back to the glob when the CLI reports no path.
        live = _captured_transcript_path(capture_dir)
        if live is not None and live.is_file():
            finding.transcript = _describe_transcript(
                live, glob_pat=None, multiple=False, aliases=aliases
            )
        else:
            finding.transcript = discover_transcript(
                profile.usage_parser,
                cli=cli,
                hints=hints,
                aliases=aliases,
                env={**os.environ, **profile.env},
            )
        if finding.transcript and finding.transcript.note:
            finding.warnings.append(finding.transcript.note)
        if finding.transcript and finding.transcript.real_path is not None:
            finding.tokens = infer_token_schema(profile.usage_parser, finding.transcript.real_path)
        return finding
    finally:
        launcher.kill()
        if keep_temp:
            # ~-relative so a $TMPDIR under $HOME can't trip the egress guard;
            # the shell expands ~ so the printed path stays inspectable.
            finding.warnings.append(
                f"--keep-temp: RAW probe data retained at {sanitize.redact_home(str(raw))} "
                "— DO NOT SHARE; delete it after inspection"
            )
        else:
            shutil.rmtree(raw, ignore_errors=True)


def _log_tail(log_file: Path, max_lines: int = 20) -> str | None:
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.strip():
        return None
    lines = text.splitlines()[-max_lines:]
    return sanitize.scrub_text(
        "\n".join(lines), max_lines=max_lines, max_chars=sanitize.SCRUB_TEXT_MAX_CHARS
    )


# ------------------------------------------------------- LAUNCH-SCREEN probe

LAUNCH_PROBE_TIMEOUT_S = 15.0
LAUNCH_PROBE_POLL_S = 0.5
LAUNCH_PROBE_TASK_ID = "launchprobe"

LaunchVerdict = Literal[
    "parked", "clean", "died", "unavailable", "launch-failed", "capture-failed", "skipped"
]
LAUNCH_PARKED: LaunchVerdict = "parked"
LAUNCH_CLEAN: LaunchVerdict = "clean"
LAUNCH_DIED: LaunchVerdict = "died"
LAUNCH_UNAVAILABLE: LaunchVerdict = "unavailable"
LAUNCH_FAILED: LaunchVerdict = "launch-failed"
LAUNCH_CAPTURE_FAILED: LaunchVerdict = "capture-failed"
LAUNCH_SKIPPED: LaunchVerdict = "skipped"


@dataclass(frozen=True)
class LaunchScreenResult:
    """The one verdict of :func:`launch_screen_probe`. ``detail`` says why in
    one line; ``evidence``/``line`` are the parked ``Hit``'s; ``log_tail`` is
    the scrubbed pipe-pane tail of a window that died."""

    verdict: LaunchVerdict
    detail: str = ""
    evidence: str | None = None
    line: str | None = None
    log_tail: str | None = None


def _launch_argv(profile: CLIProfile, binary: str, model: str | None) -> list[str]:
    """A real session's argv (``GenericAdapter.interactive_argv``) with no
    prompt, and ``launch_args`` moved to the END.

    The prompt positional is what a launch arg may carry: gemini, copilot and
    agy launch with ``-i <prompt>``. Dropping the prompt in place would hand
    ``-i`` the first bypass arg AS a prompt — a model turn, the one thing this
    probe must never cause. A working profile can only put such a flag last in
    ``launch_args`` (the prompt follows it in a real launch), so ending the
    argv with ``launch_args`` leaves it nothing to consume: the CLI starts with
    no prompt, or refuses the flag and exits."""
    argv = [_resolved_binary(profile, binary), *profile.bypass_args]
    if model:
        argv += [profile.model_flag, model]
    return [*argv, *profile.launch_args]


def launch_screen_probe(
    profile: CLIProfile,
    *,
    binary: str,
    project: Path,
    model: str | None = None,
    timeout_s: float = LAUNCH_PROBE_TIMEOUT_S,
    poll_s: float = LAUNCH_PROBE_POLL_S,
) -> LaunchScreenResult:
    """Launch the CLI the way a session would and watch its first screen for a
    dialog only a human should answer (#727, DW-596).

    ``profile`` must already be resolved for the role's permission mode
    (``profile.for_permission_mode(mode)``), so its ``bypass_args`` are the
    args a real session launches with. The CLI runs in ``project`` in a fresh
    private multiplexer session; its env is ``profile.env`` plus the relay's
    ``BMAD_LOOP_RUN_DIR``/``BMAD_LOOP_TASK_ID``/``BMAD_LOOP_EVENTS_DIR``, all
    aimed into a throwaway temp dir, so a hook the CLI fires at startup writes
    its event file there and never into a run of the project.

    ZERO TOKENS, by construction: no prompt is launched (see
    :func:`_launch_argv`), nothing is ever typed into the pane, and no dialog is
    answered. The pane is only captured, every ``poll_s`` until ``timeout_s``,
    and matched against ``profile.parked_prompt_patterns`` with the adapter's
    own matcher and per-search timeout (``panematch.match_rows``).

    Exactly one verdict:

    - ``parked``: a pattern matched the screen (``evidence``, ``line``).
    - ``clean``: the deadline passed with the window alive and no match.
    - ``died``: the window exited first (``log_tail``). The screen is matched
      before liveness is read, so a CLI that paints a dialog and then exits
      still reads ``parked`` when its last look caught the dialog.
    - ``unavailable``: no usable multiplexer backend, or the binary is not
      found (the codex binary resolved as a session would).
    - ``launch-failed``: the window could not be opened.
    - ``capture-failed``: the pane could not be read, a search timed out, or
      liveness was unknowable — a failed look, never folded into ``clean``.
    - ``skipped``: the profile has no ``parked_prompt_patterns``; nothing is
      launched.

    The session is killed and the temp dir removed on every path."""
    if not profile.parked_prompt_patterns:
        return LaunchScreenResult(LAUNCH_SKIPPED, "profile declares no parked_prompt_patterns")
    patterns = tuple(regex.compile(p) for p in profile.parked_prompt_patterns)
    mux = get_multiplexer()
    if not _mux_ready(mux):
        return LaunchScreenResult(
            LAUNCH_UNAVAILABLE, f"multiplexer backend {type(mux).__name__} is not available"
        )
    if not _binary_found(profile, binary):
        return LaunchScreenResult(
            LAUNCH_UNAVAILABLE, f"binary {sanitize.redact_home(binary)!r} not found"
        )

    tmpdir = Path(tempfile.mkdtemp(prefix="bmad-loop-launchprobe-"))
    launcher = _ProbeLauncher(session_name=f"bmad-loop-launchprobe-{tmpdir.name}")
    try:
        env = {
            **profile.env,
            "BMAD_LOOP_RUN_DIR": str(tmpdir),
            "BMAD_LOOP_TASK_ID": LAUNCH_PROBE_TASK_ID,
            "BMAD_LOOP_EVENTS_DIR": str(tmpdir / "events"),
        }
        log_file = tmpdir / "launch.log"
        window_id = launcher.start(_launch_argv(profile, binary, model), env, project, log_file)
        if window_id is None:
            return LaunchScreenResult(
                LAUNCH_FAILED, launcher.error or "could not open the probe window"
            )

        def died() -> LaunchScreenResult:
            return LaunchScreenResult(
                LAUNCH_DIED,
                "the CLI window exited before the deadline",
                log_tail=_log_tail(log_file),
            )

        deadline = time.monotonic() + timeout_s
        while True:
            try:
                screen = launcher.mux.capture_pane(window_id)
            except MultiplexerError as capture_fault:
                # A window that exited cannot be captured: that is death, not
                # a failed look — but only when liveness says so.
                try:
                    alive = launcher.window_alive(window_id)
                except MultiplexerError as alive_fault:
                    return LaunchScreenResult(
                        LAUNCH_CAPTURE_FAILED,
                        f"{type(capture_fault).__name__}: {capture_fault}; liveness "
                        f"unknowable: {type(alive_fault).__name__}: {alive_fault}",
                    )
                if not alive:
                    return died()
                return LaunchScreenResult(
                    LAUNCH_CAPTURE_FAILED, f"{type(capture_fault).__name__}: {capture_fault}"
                )
            found = match_rows(screen_rows(screen), patterns, timeout=PARKED_PROMPT_MATCH_TIMEOUT_S)
            if isinstance(found, MatchTimeout):
                return LaunchScreenResult(
                    LAUNCH_CAPTURE_FAILED, f"pattern {found.pattern!r}: {found.error}"
                )
            if isinstance(found, Hit):
                return LaunchScreenResult(
                    LAUNCH_PARKED,
                    "a parked prompt is on the launch screen",
                    found.evidence,
                    found.line,
                )
            try:
                alive = launcher.window_alive(window_id)
            except MultiplexerError as e:
                return LaunchScreenResult(
                    LAUNCH_CAPTURE_FAILED, f"liveness unknowable: {type(e).__name__}: {e}"
                )
            if not alive:
                return died()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return LaunchScreenResult(
                    LAUNCH_CLEAN, f"no parked prompt within {timeout_s:g}s of launch"
                )
            time.sleep(min(poll_s, remaining))
    finally:
        try:
            launcher.kill()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ------------------------------------------------------------------ rendering


def _fmt_kv(label: str, value) -> str:
    return f"- **{label}:** {value}"


def render_markdown(
    f: ProfileFinding,
    *,
    pseudo: sanitize.Pseudonymizer | None = None,
    repairs: list[tuple[str, int]] | None = None,
) -> str:
    out: list[str] = []
    out.append(f"# Profile finalize report — {f.cli} ({f.mode})")
    out.append("")

    # Summary
    out.append("## Summary")
    out.append(_fmt_kv("CLI", f.cli))
    out.append(
        _fmt_kv("binary", f"{f.binary} ({'found' if f.flags and f.flags.found else 'NOT found'})")
    )
    out.append(_fmt_kv("known profile", "yes" if f.known_profile else "no (reduced report)"))
    out.append(_fmt_kv("hook dialect", f.dialect or "—"))
    out.append(_fmt_kv("usage_parser", f.parser))
    if f.registered is not None:
        out.append(_fmt_kv("hooks registered", "yes" if f.registered else "no"))
    if f.hook_trust is not None:
        out.append(_fmt_kv("Codex hook trust", f.hook_trust))
    if f.workspace_trust is not None:
        out.append(_fmt_kv("workspace trust", f.workspace_trust))
    out.append(_fmt_kv("warnings", str(len(f.warnings))))
    out.append("")

    # CLI flags
    out.append("## CLI flags")
    out.append(_fmt_kv("launch_args / bypass_args", "see profile (rendered verbatim below)"))
    if f.flags and f.flags.version:
        out.append("\n```\n" + f.flags.version + "\n```")
    if f.flags and f.flags.help:
        out.append("\n<details><summary>--help (scrubbed)</summary>\n")
        out.append("```\n" + f.flags.help + "\n```")
        out.append("</details>")
    if not f.flags or not f.flags.found:
        out.append("_binary not available; flags/help not captured._")
    out.append("")

    # Hook payload shape
    out.append("## Hook payload shape")
    if f.mode == "scan":
        if f.declared_events:
            out.append(
                "Declared native → canonical events (registered = "
                f"{'yes' if f.registered else 'no'}):"
            )
            for native, canonical in f.declared_events.items():
                out.append(f"- `{native}` → `{canonical}`")
        else:
            out.append("_no profile; events unknown. Re-run with --probe to capture payloads._")
    else:
        if f.captured_events:
            for ev in f.captured_events:
                out.append(f"### `{ev.native_event}` → `{ev.canonical_event or '?'}`")
                out.append(
                    _fmt_kv("payload keys", ", ".join(f"`{k}`" for k in ev.payload_keys) or "—")
                )
                out.append("\n**Payload schema** (key paths + leaf types, never values):")
                if ev.payload_schema:
                    out.append("\n```\n" + "\n".join(ev.payload_schema) + "\n```")
                else:
                    out.append("\n- _empty payload._")
        else:
            out.append("_no hook payloads captured (see warnings)._")
    out.append("")

    # Transcript
    out.append("## Transcript")
    t = f.transcript
    if t and t.real_path is not None:
        out.append(_fmt_kv("location", f"`{t.location}`"))
        if t.glob:
            out.append(_fmt_kv("matched glob", f"`{t.glob}`"))
        out.append(_fmt_kv("format", t.fmt))
        out.append(_fmt_kv("size", f"{t.size_bytes} bytes"))
        out.append(_fmt_kv("lines", t.line_count))
        out.append(_fmt_kv("mtime", t.mtime_date))
        if t.multiple:
            out.append("- _multiple candidates matched; newest shown — pass --transcript to pin._")
    else:
        out.append("_no transcript located._" + (f" ({t.note})" if t and t.note else ""))
    out.append("")

    # Token usage schema
    out.append("## Token usage schema")
    tk = f.tokens
    if tk:
        out.append(_fmt_kv("declared parser", tk.parser))
        out.append(_fmt_kv("entries scanned", tk.entries_scanned))
        if tk.parsed_usage is not None:
            out.append(_fmt_kv("parsed counts (self-check)", f"`{tk.parsed_usage}`"))
        out.append(
            "\n**Token-field candidates** (int leaves; per-call-vs-cumulative is a human call):"
        )
        if tk.token_field_candidates:
            for cand in tk.token_field_candidates:
                out.append(f"- `{cand}`")
        else:
            out.append("- _none matched the token-name heuristic._")
        out.append("\n<details><summary>All key paths (types only, no values)</summary>\n")
        out.append("```\n" + "\n".join(tk.key_paths) + "\n```")
        out.append("</details>")
    else:
        out.append("_no transcript to infer from._")
    out.append("")

    # Warnings / next steps
    out.append("## Warnings / next steps")
    if not f.warnings and not f.next_steps:
        out.append("_none._")
    for w in f.warnings:
        out.append(f"- ⚠️ {w}")
    for s in f.next_steps:
        out.append(f"- → {s}")
    out.append("")

    rendered = "\n".join(out)
    rendered, reps = sanitize.guard(rendered, pseudo)
    if reps:
        note = [
            "",
            "### Backstop repairs",
            "",
            "_The leak self-check caught stray occurrences of pseudonymized "
            "identifiers that the per-field routing missed, and substituted "
            "their aliases — a bmad-loop routing gap; please report it._",
            "",
        ]
        for label, count in reps:
            note.append(f"- `{label}`: {count} stray occurrence(s) pseudonymized")
        note.append("")
        rendered += "\n".join(note)
        # The note is appended after the repair loop verified the body, so
        # re-check the whole thing: the note must sit inside the verified bytes.
        sanitize.assert_clean(rendered, pseudo)
    if repairs is not None:
        repairs.extend(reps)
    return rendered


def render_json(
    f: ProfileFinding,
    *,
    pseudo: sanitize.Pseudonymizer | None = None,
    repairs: list[tuple[str, int]] | None = None,
) -> str:
    import json

    def transcript_dict(t: TranscriptFinding | None):
        if t is None:
            return None
        return {
            "glob": t.glob,
            "location": t.location,
            "format": t.fmt,
            "size_bytes": t.size_bytes,
            "line_count": t.line_count,
            "mtime_date": t.mtime_date,
            "multiple": t.multiple,
            "note": t.note,
        }

    data = {
        "schema_version": SCHEMA_VERSION,
        "cli": f.cli,
        "mode": f.mode,
        "known_profile": f.known_profile,
        "binary": f.binary,
        "binary_found": bool(f.flags and f.flags.found),
        "dialect": f.dialect,
        "usage_parser": f.parser,
        "hooks_registered": f.registered,
        "hook_trust": f.hook_trust,
        "workspace_trust": f.workspace_trust,
        "declared_events": f.declared_events,
        "version": f.flags.version if f.flags else None,
        "help": f.flags.help if f.flags else None,
        "captured_events": [
            {
                "native_event": ev.native_event,
                "canonical_event": ev.canonical_event,
                "payload_keys": ev.payload_keys,
                "payload_schema": ev.payload_schema,
            }
            for ev in f.captured_events
        ],
        "transcript": transcript_dict(f.transcript),
        "tokens": (
            {
                "parser": f.tokens.parser,
                "entries_scanned": f.tokens.entries_scanned,
                "parsed_usage": f.tokens.parsed_usage,
                "key_paths": f.tokens.key_paths,
                "token_field_candidates": f.tokens.token_field_candidates,
            }
            if f.tokens
            else None
        ),
        "warnings": f.warnings,
        "next_steps": f.next_steps,
    }
    # sort_keys so two probes of the same CLI diff cleanly — the document has
    # consumers now, and dict-literal order is an implementation detail.
    # ensure_ascii=False is a SAFETY requirement, not cosmetics (see
    # diagnostics.render_json): with the default, a non-ASCII sensitive value
    # reaches the guard as \uXXXX escapes and matches nothing, yet json.loads
    # hands the consumer back the original. machine.emit/write_document emit
    # this string verbatim, so the guarded bytes ARE the emitted bytes.
    rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False)
    rendered, reps = sanitize.guard(rendered, pseudo)
    if reps:
        # Disclose the repair in the document itself so the routing gap surfaces
        # as a reportable bug. Substitution preserved JSON validity — a leaked
        # original is identifier-shaped and its alias is [A-Za-z0-9-], neither
        # side carries quotes or backslashes — so reload-and-extend is safe.
        # backstop_repairs is an optional additive key: absent on a clean report.
        loaded = json.loads(rendered)
        loaded["backstop_repairs"] = dict(reps)
        rendered = json.dumps(loaded, indent=2, sort_keys=True, ensure_ascii=False)
        sanitize.assert_clean(rendered, pseudo)
    if repairs is not None:
        repairs.extend(reps)
    return rendered
