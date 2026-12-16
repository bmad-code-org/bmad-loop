"""Pure spec-frontmatter parsing: read the YAML ``---``…``---`` block, normalize
the status token, and rewrite ``status:`` in place.

No git dependency, so a pure domain module can read spec status without importing
``verify`` and dragging in its whole git surface (assessment finding F-1).
``stories`` still collects on that: ``import bmad_loop.stories`` genuinely leaves
``bmad_loop.verify`` out of ``sys.modules``. ``devcontract`` no longer does — it
imports ``verify`` directly for `read_frontmatter` and `operator_actions_of` — so
the rule now has one beneficiary, not the two it was written for. ``verify``
re-exports these names either way, so every existing ``verify.<name>`` /
``from .verify import <name>`` call site stays valid.

That rule is about ``verify``, NOT about ``subprocess``: this module imports
``platform_util`` (#379), which pulls ``subprocess`` in, and both named modules
already paid that cost anyway — ``devcontract`` imports it directly and
``stories`` reaches it through ``deferredwork``. So the writes here are atomic as
well as byte-verbatim: ``read_bytes().decode`` in, ``atomic_write_bytes`` out.
The byte path is load-bearing on its own — ``read_text``'s universal-newline
translation would hand the writer an all-LF copy of a CRLF spec, and every line
ending in the file would be relaid on the way back out.

READER AND WRITER DEGRADE IN OPPOSITE DIRECTIONS, deliberately. `read_frontmatter`
turns an unparseable or undecodable block into ``{}``: it runs on the observation
path, where the orchestrator's job is to classify what it finds, and every status
gate then reads ``""`` and answers with a clean retry. `set_frontmatter_status`
runs on the *repair* path and does the opposite — when it can see a status it
cannot safely rewrite, it RAISES `FrontmatterWriteError`. That is AGENTS.md's
"observation may degrade, repair writes must raise", and it is what makes a
``False`` return mean one thing only: there was nothing to change.

TWO status writers share that edit, and they differ only in how they reach the
file. `set_frontmatter_status` is PATH-BASED: ``read_bytes`` in, a confined (or,
outside the project, plain no-follow) atomic write out, each step naming the path
again. `set_frontmatter_status_anchored` is DESCRIPTOR-ANCHORED (DW-319/DW-323):
it reaches the parent once, reads the target through that handle, and binds one
`FileIdentity` from the read through staging, publication and acceptance, raising
`FrontmatterTargetChangedError` rather than writing over a target that changed
underneath it. Recovery's attempt-owned spec normalization uses the second; every
other caller keeps the first.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .platform_util import (
    AT_NOFOLLOW,
    AT_NONBLOCK,
    HANDLE_ANCHORED_WRITES,
    UnconfinedWriteError,
    atomic_write_bytes,
    atomic_write_bytes_at,
    atomic_write_bytes_confined,
    has_parent_ref,
    is_link_like,
    open_at,
    open_dir_confined,
    require_root_pinned,
    stat_at,
)


def _split_frontmatter(text: str) -> tuple[str, str, str] | None:
    """Split a document into ``(before, block, after)`` around its YAML
    frontmatter, where ``before + block + after == text`` exactly.

    The opening and closing ``---`` are recognized ONLY as standalone delimiter
    lines (``line.rstrip() == "---"``), so a ``---`` substring inside a scalar
    value (e.g. ``title: 'restore --- review'``) is never mistaken for the
    closing boundary — the flaw a plain ``text.split("---", 2)`` has. ``before``
    is the opening delimiter line, ``block`` is the YAML content between the
    delimiters, and ``after`` begins with the closing delimiter line; callers
    rewrite ``block`` and reconstruct the file byte-for-byte. Returns ``None``
    when the text has no opening delimiter line or no closing delimiter line.
    """
    lines = text.splitlines(keepends=True)  # "".join(lines) == text
    if not lines or lines[0].rstrip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            return lines[0], "".join(lines[1:i]), "".join(lines[i:])
    return None


def _peel_bom(text: str) -> tuple[str, str]:
    """``(bom, rest)``: a leading UTF-8 byte-order mark set aside, so a writer edits
    the block `read_frontmatter` (``utf-8-sig``) sees and writes the BOM back (#965)."""
    return ("\ufeff", text[1:]) if text.startswith("\ufeff") else ("", text)


def is_frontmatter_only(text: str) -> bool:
    """Whether ``text`` is a frontmatter block and nothing else (whitespace
    aside) — the shape ``tickets.py mark`` gives a plan it creates, before any
    build has written a body into it."""
    split = _split_frontmatter(text)
    if split is None:
        return False
    return "".join(split[2].splitlines(keepends=True)[1:]).strip() == ""


def parse_frontmatter(text: str) -> dict[str, Any]:
    """The frontmatter mapping ``text`` carries, or ``{}`` when it carries none.

    Split out of `read_frontmatter` so a spec that never touches the filesystem — a
    blob read back out of git with `verify.file_bytes_at_revision`, say — parses
    through the SAME reader as a live file rather than through a second copy free to
    drift from it. Degrades rather than raising on every shape: no frontmatter block,
    unparseable YAML, or a document that is not a mapping. Callers tell "absent" from
    "present but empty" by asking the `*_of` readers, never by inspecting this.
    """
    split = _split_frontmatter(text)
    if split is None:
        return {}
    try:
        doc = yaml.safe_load(split[1])
    except yaml.YAMLError:
        return {}
    return doc if isinstance(doc, dict) else {}


def frontmatter_fault(text: str) -> str | None:
    """Why ``text`` carries no frontmatter mapping, or None when it does: the
    shapes `parse_frontmatter` folds into ``{}`` (no block, unparseable YAML, a
    document that is not a mapping), named for a caller that must not read a
    malformed block as an absent status."""
    split = _split_frontmatter(text)
    if split is None:
        return "no frontmatter block"
    try:
        doc = yaml.safe_load(split[1])
    except yaml.YAMLError as e:
        return f"unparseable frontmatter YAML ({type(e).__name__})"
    if not isinstance(doc, dict):
        return "frontmatter is not a mapping"
    return None


def read_frontmatter(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        # `utf-8-sig`, as the BMAD v7 `tickets.py` and `TicketTree` read a plan: a BOM
        # (Windows PowerShell 5.1, "UTF-8 with signature" editors) must not hide the block.
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        # A non-UTF-8 file carries no readable frontmatter — degrade exactly like the
        # unparseable-YAML arm in `parse_frontmatter` above. Every status gate then
        # reads status "" and returns a clean retry/repair outcome instead of crashing
        # mid-verify (UnicodeDecodeError is a ValueError, so it slipped past callers'
        # except-OSError guards).
        return {}
    return parse_frontmatter(text)


def status_of(fm: dict[str, Any]) -> str:
    """Normalized spec status from a frontmatter dict: stripped + lowercased.

    The single point all spec-frontmatter status gates read through, so casing
    never decides a gate — the spec template and sprint-status tokens are
    lowercase, so a stray ``Done``/``In-Review`` from a hand-edited spec still
    matches. (``devcontract`` reads its frontmatter status through here too; the
    separate lowercasing it keeps is for the skill-written *prose* ``Status:``
    line, where casing genuinely varies.)

    A YAML-null status (a bare ``status:`` line, or ``status: null``) reads as
    ``""`` — the same as a missing key — because a spec template may legitimately
    leave the value blank (see the comment on ``devcontract._FM_STATUS_RE``, whose
    writer side fills exactly that shape). Without the guard ``str(None)`` would
    make it the token ``"none"``, which every allowlist then treats as a
    deliberate custom status (#358). A *literal* ``status: none`` is the string
    ``"none"`` — PyYAML resolves only ``~``/``null``/``Null``/``NULL``/empty as
    null — so a hand-written token still reads back exactly as written.
    """
    raw = fm.get("status", "")
    return ("" if raw is None else str(raw)).strip().lower()


def operator_actions_of(fm: dict[str, Any]) -> tuple[str, ...]:
    """The external, human-only actions a spec's ``operator_actions:`` frontmatter
    declares — normalized, order-preserving, deduped.

    Lives here rather than in ``devcontract`` because both sides of the park
    contract need the same reading and ``verify`` cannot import ``devcontract``
    (the dependency runs the other way).

    Strict about the container, lenient about each scalar item — the
    ``closes_deferred`` reading (:func:`deferredwork.parse_declaration`), for the
    same reason: a bare ``operator_actions: buy the domain`` is iterable, so a
    lenient container reading would silently turn one instruction into a list of
    characters. Items that are themselves containers are dropped rather than
    stringified: ``[{action: ..., check: ...}]`` is the deliberate v2 shape (a
    per-action verification command), and ``str()``-ing it would hand a human a
    line of Python repr as their instruction. ``None`` items drop for the same
    reason — ``str(None)`` is the word "None", not an action.

    Every malformed shape therefore collapses to ``()``, which the verify gates
    read as "declared nothing" and answer with one fixable retry naming the
    expected shape — a park is *defined* by owing at least one action, so an
    empty reading can never be mistaken for a valid park.
    """
    raw = fm.get("operator_actions")
    if not isinstance(raw, list):
        return ()
    items = (str(x).strip() for x in raw if x is not None and not isinstance(x, (list, dict)))
    return tuple(dict.fromkeys(a for a in items if a))


# The two frontmatter keys a bmad-build-auto spec can carry a dev baseline under,
# in precedence order. `baseline_revision` is what the skill's step-03 actually
# stamps; `baseline_commit` is the legacy spelling (the name the orchestrator's
# synthesized result.json uses) kept readable for specs written before the rename.
_BASELINE_KEYS = ("baseline_revision", "baseline_commit")


def auto_dev_baseline_of(fm: dict[str, Any]) -> str:
    """The dev baseline a bmad-build-auto spec CLAIMS: the first non-empty value
    among ``baseline_revision`` then ``baseline_commit``, stripped; ``""`` when the
    spec claims neither.

    Deliberately not the bare ``baseline_of`` the siblings' naming would suggest.
    ``status_of`` and ``operator_actions_of`` are field-generic — they read one key
    and normalize it — whereas this precedence belongs to the bmad-build-auto
    contract specifically: the skill stamps ``baseline_revision``, the orchestrator's
    own result.json says ``baseline_commit``, and a spec re-armed by
    ``runs.rearm_escalation`` can carry both. A bare ``baseline_of`` would read as
    universal when it is not (#716).

    ``baseline_revision`` WINS whenever it is non-empty, even against a
    ``baseline_commit`` that would have matched. Both consumers — the dev
    devcontract's synthesized result and verify's baseline-match gate — read
    through here so the two cannot drift, and the two byte-identical
    ``fm.get("baseline_commit", fm.get("baseline_revision", ""))`` expressions
    this replaces had the precedence the other way round. That flip is deliberate
    and tightening: the legacy key is a leftover the re-arm never removes, so
    ranking it first let a stale sha silently outrank the fresh value the skill
    had just written, killing the gate on an attempt that did everything right.

    An EMPTY legacy key is skipped rather than returned. ``dict.get``'s default
    only fires on a MISSING key, so ``baseline_commit: ''`` used to be selected and
    yield ``""`` — which every consumer reads as "no claim" and which therefore
    disabled the baseline-match gate outright.

    A YAML-null value (a bare ``baseline_commit:`` line, or ``: null``) is treated
    as absent for the same reason ``status_of`` guards it: ``str(None)`` is the
    token ``"None"``, which is not a sha but IS non-empty, so it would flow into
    the gate as a claim and fail an attempt that never made one (#358). A YAML
    BOOLEAN is the same trap class and is skipped with it: PyYAML resolves ``no``,
    ``off`` and ``false`` to ``False`` (``yes``/``on``/``true`` to ``True``), and
    ``str(False)`` is the token ``"False"`` — again not a sha, again non-empty.
    Worse than null: because the truthiness test is on the STRINGIFIED value, a
    bool on ``baseline_revision`` outranks and SHADOWS a correct ``baseline_commit``
    sitting right beside it, refusing an attempt whose legacy claim was good.
    """
    for key in _BASELINE_KEYS:
        raw = fm.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        value = str(raw).strip()
        if value:
            return value
    return ""


class FrontmatterWriteError(Exception):
    """A frontmatter block carries a key the reader can see but no minimal line
    edit can safely rewrite.

    Raised, not returned, because ``False`` already means "nothing to change" and
    no caller reads the return value — a ``False`` refusal would be invisible at
    every call site, which is the failure this exists to stop rather than
    relocate. `runs.rearm_escalation` translates it to `RearmError` (already
    surfaced by the CLI and the TUI); `cli.cmd_confirm` catches it and names the
    recoverable state; anything else lands on `cli.main`'s backstop as a clean
    one-liner."""


# A frontmatter ``<key>:`` line. Anchored, so only indentation may precede it —
# a `#` comment line and a `- ` list item are structurally excluded rather than
# excluded by a special case. Matching quotes around the key (`"status": x`),
# and whitespace before the colon (`status : x`), because YAML accepts both and
# the old `lstrip().startswith("status:")` scan silently skipped them. The
# `status_note:` exclusion is structural too: after the key the pattern demands
# a quote-or-whitespace-or-colon, and `_` is none of those.
def _key_line_re(key: str) -> re.Pattern[str]:
    return re.compile(rf"^[ \t]*(?P<q>['\"]?){re.escape(key)}(?P=q)[ \t]*:")


_STATUS_KEY_RE = _key_line_re("status")

# Builds the replacement for a matched key line, line ending included. A hook
# rather than one fixed rendering because the two writers on this helper preserve
# deliberately different things: `_replace_value` drops the value's quotes (its
# callers read the result back as a bare `status: done`), while
# `devcontract.reset_spec_status` keeps them (its own tests pin them). Both carry
# a trailing inline comment through. What they share is the VERIFICATION, which
# is the part that was wrong in all three writers — not the formatting, which
# each already had right.
LineRenderer = Callable[[str, "re.Match[str]", str], str]


# What follows a key line's colon when the remainder is a bare scalar token and
# nothing else but a trailing inline comment. Only `sep` and `comment` are data;
# `q` and `val` are GATES — they certify that the scalar ends exactly where the
# render assumes it does, which is the one fact a `#` on the line cannot tell you
# by itself.
#
# NEVER WIDEN `val` TO `[^#]*?`. `_verified` cannot backstop this. Against
# `status: "a # b"` a widened pattern matches with `val` = `"a` and renders
# `status: done # b"` — which `yaml.safe_load` reads as a clean `status: done`,
# because it strips comments BEFORE the oracle compares. All three `_verified`
# gates pass and a fabricated comment lands in the spec. The conservative token
# class is therefore the gate and `_verified` is only the backstop, the reverse
# of everywhere else in this module. `[A-Za-z0-9._-]` is every shape a status
# token and the ordinary scalar frontmatter values have; anything richer than
# that falls back to the full-drop render, which is merely lossy, never wrong.
#
# `sprintstatus._set_mapping_value` solves the same problem with a wider value
# class than this one accepts, and the asymmetry is deliberate rather than an
# oversight: it writes the orchestrator-owned board, whose `last_updated` is a
# bare scalar WITH SPACES that this token class would refuse outright, while this
# writes a hand-authored spec where a value richer than a token is exactly the
# shape whose boundary cannot be trusted. Since #366 the two agree on the part
# that matters — neither guesses where a QUOTED scalar ends — and they part only
# on how much of an unquoted one they will read. Do not "unify" them by widening
# this one back; the token class is this side's whole gate.
_VALUE_COMMENT_RE = re.compile(
    r"^[ \t]*(?P<q>['\"]?)(?P<val>[A-Za-z0-9._-]*)(?P=q)(?P<sep>[ \t]+)(?P<comment>#.*)$"
)


def _replace_value(line: str, m: re.Match[str], value: str) -> str:
    """Keep everything through the colon verbatim — indent, a quoted key,
    whitespace before the colon — then ``<space><value>``, then any trailing
    inline comment the old value carried, then THIS LINE'S OWN terminator.

    The gap after the colon is normalized rather than preserved because a bare
    ``status:`` has none to preserve, and filling it would write ``status:done``,
    which is not the key at all.

    The comment is carried only when `_VALUE_COMMENT_RE` can certify where the
    scalar ends, and its separating whitespace comes through as authored. When it
    cannot — a quoted value containing a ``#``, a ``#`` abutting the scalar
    (``done#x``, where it is part of the value, not a comment), a value richer
    than a bare token — the whole remainder is dropped, which is what this
    renderer did for every input before. Lossy, never wrong.

    The value's own quotes are still dropped, and that non-preservation is
    load-bearing rather than pending: `conftest.write_spec` writes
    ``status: '<v>'`` and three tests read the result back as an unquoted
    ``status: done`` (tests/test_runs.py, tests/test_stories_e2e.py).

    The terminator is carried rather than re-emitted as ``"\\n"``: a CRLF spec
    would otherwise come back with exactly one bare-LF line — the status line the
    writer was asked to touch — leaving the file mixed. ``rstrip`` is safe here
    because the caller splits with ``splitlines(keepends=True)``, so a line
    carries at most one terminator; ``\\r\\n``, ``\\n``, a bare ``\\r`` and a
    final line with no terminator at all each round-trip as authored."""
    stripped = line.rstrip("\r\n")
    nl = line[len(stripped) :]
    cm = _VALUE_COMMENT_RE.match(stripped[m.end() :])
    if cm is not None:
        return f"{line[: m.end()]} {value}{cm['sep']}{cm['comment']}{nl}"
    return f"{line[: m.end()]} {value}{nl}"


def _last_line_ending(block: str) -> str:
    """The terminator of ``block``'s last line — what an INSERTED line must carry
    so an append does not introduce a foreign ending into the file.

    The same per-line reading `_replace_value` does, for the branch that has no
    line to copy from: an inserted key goes directly after the block's last line,
    so that line's ending is the one it should share. Falls back to ``"\\n"`` for
    an empty block (``---``/``---`` with nothing between) and for a last line
    carrying no terminator at all — neither can happen through
    `_split_frontmatter`, whose block is always followed by the closing delimiter
    line, but an appended key that started on the previous line would be a
    corruption rather than a formatting nit, so it is guarded rather than
    reasoned about."""
    lines = block.splitlines(keepends=True)
    if not lines:
        return "\n"
    last = lines[-1]
    return last[len(last.rstrip("\r\n")) :] or "\n"


def _edit_frontmatter_block(
    block: str,
    key: str,
    value: str,
    *,
    pattern: re.Pattern[str] | None = None,
    render: LineRenderer = _replace_value,
    insert: bool = False,
) -> str | None:
    """Rewrite ``<key>:`` inside a frontmatter block, verifying the edit MEANS
    what it was supposed to mean. Returns the new block, None when there is
    nothing to change, and raises `FrontmatterWriteError` otherwise.

    Enumerating the shapes a line scan must not touch is a losing game — a flow
    mapping, a block scalar, a value continued on the next line, an anchor
    another key aliases, a nested key of the same name, the key quoted inside
    ANOTHER key's literal block. Each of those had the old scanner either write
    nothing or corrupt the spec, and every enumeration written for this (mine and
    both reviewers') missed shapes the next one caught.

    So this does not widen a pattern. It makes the trial edit, re-parses it with
    ``yaml.safe_load`` as an ORACLE, and keeps it only if the block still parses
    as a mapping, its top-level ``key`` is exactly ``value``, and **every other
    key is unchanged**. YAML is never used as a serializer — the edit stays the
    formatting-preserving single-line replacement — so one gate replaces six and
    it also rejects shapes nobody has enumerated. The other-keys comparison is
    the half no pattern-widening design has: it is what catches an edit with the
    right effect on ``key`` and a wrong effect somewhere else.

    Candidates are ITERATED, not broken on at the first match. That is what fixes
    the wrong-target write: a decoy line inside another key's literal block fails
    verification and the real key is still reached.

    The parse is of the block the READER would see, so the two agree on what is
    there. An unparseable block raises rather than returning None: the reader
    degrades it to ``{}`` because observation may, but a writer that concluded
    "no status here" from a block it could not read would report success for a
    spec it never touched.

    ``insert`` adds the key as the block's last line when the reader sees no such
    top-level key — what `verify.set_frontmatter_field` and
    `devcontract.reset_spec_status` need and `set_frontmatter_status` must never
    do. It is gated on the READER's view rather than on a scan miss, which is the
    other half of the same defect: a scan that missed a quoted key then appended
    a SECOND one, and the file ended up with two. The inserted line takes the
    ending of the line it follows (`_last_line_ending`), so an insert cannot
    introduce a foreign line ending any more than a replacement can."""
    pattern = _key_line_re(key) if pattern is None else pattern
    try:
        original = yaml.safe_load(block)
    except yaml.YAMLError as e:
        raise FrontmatterWriteError(
            f"the frontmatter block does not parse as YAML, so a {key!r} edit "
            f"cannot be verified ({e.__class__.__name__}: {e})"
        ) from e
    rest = {k: v for k, v in original.items() if k != key} if isinstance(original, dict) else {}
    if not isinstance(original, dict) or key not in original:
        if not insert:
            return None  # the reader sees no such top-level key — nothing to change
        return _verified(block + f"{key}: {value}{_last_line_ending(block)}", key, value, rest)
    if original[key] == value:
        return None  # already at the target — idempotent no-op, no write
    lines = block.splitlines(keepends=True)
    for i, line in enumerate(lines):
        m = pattern.match(line)
        if m is None:
            continue
        trial = list(lines)
        trial[i] = render(line, m, value)
        candidate = _verified("".join(trial), key, value, rest)
        if candidate is not None:
            return candidate
    raise FrontmatterWriteError(
        f"the frontmatter carries {key!r} in a shape no in-place line edit can "
        f"safely rewrite to {value!r} (a flow mapping, a block scalar, a value "
        f"continued on the next line, or an anchor another key aliases) — set it "
        f"as a plain `{key}: <value>` line and re-run"
    )


def _verified(candidate: str, key: str, value: str, rest: dict[str, Any]) -> str | None:
    """``candidate`` if it means what the edit intended, else None.

    Three conditions, and the third is the one no pattern-widening design has:
    the block still parses as a mapping, its top-level ``key`` is exactly
    ``value``, and every OTHER key is unchanged. Without the last one an edit
    with the right effect on ``key`` and a wrong effect elsewhere passes — a
    ``status`` merged in from an anchor block is only reachable by rewriting the
    anchor, which is shared state the story does not own."""
    try:
        parsed = yaml.safe_load(candidate)
    except yaml.YAMLError:
        return None  # the edit broke the block — this line is not a scalar key
    if not isinstance(parsed, dict) or parsed.get(key) != value:
        return None  # edited something that is not the key the reader resolves
    if {k: v for k, v in parsed.items() if k != key} != rest:
        return None  # right key, collateral damage — e.g. another key's block
    return candidate


def set_frontmatter_status(
    path: Path,
    status: str,
    *,
    confine_root: Path,
    root_identity: os.stat_result | None = None,
) -> bool:
    """Rewrite the `status:` field in a spec's `---`…`---` frontmatter block.

    A minimal in-place line replacement (not a YAML round-trip) so the spec's
    formatting, comments, and field order survive — only the status value
    changes, and the edit is verified by re-parsing before it lands (see
    `_edit_frontmatter_block`).

    That includes the file's LINE ENDINGS, every one of them: the read is
    ``read_bytes().decode`` and the write is ``write_bytes``, so a CRLF spec
    stays CRLF and a mixed-ending spec keeps each line's own terminator. Going
    through ``read_text``/``write_text`` instead relaid the whole file — CRLF in,
    LF out on POSIX, and every LF out as CRLF on Windows — which is the largest
    violation a writer contracted to "only the status value changes" can commit.

    The rewrite is also atomic (#379): the bytes go out through
    `platform_util.atomic_write_bytes`, which is byte-verbatim on the same terms
    as `write_bytes` and additionally leaves either the old file or the whole new
    one. That matters most here, where the layout is ``before + edited + after``
    — a truncating write that faults after the frontmatter has landed leaves
    intact frontmatter saying ``status: done`` over a decapitated body, a spec
    that lies and that the loop then commits. `devcontract._atomic_write_spec`
    reached the same conclusion on the same files, with fault injection: it cut a
    46-byte spec to 12.

    The write is CONFINED, and this is the canonical statement of the rule the
    FOUR path-based writers of a spec's bytes share (`verify.set_frontmatter_field` and
    `devcontract._atomic_write_spec` restate it by reference; `runs._restore_rearmed_spec`
    — the re-arm transaction's UNDO — implements it so it can put back exactly what the
    other three published, and a spec they can write but it refuses is the transaction's
    write set going unhonoured). A FIFTH writer, `set_frontmatter_status_anchored`
    (recovery's attempt-owned normalization), shares the in-project arm below but
    not the external one — see the second bullet:

    * A spec path under ``confine_root`` goes through
      `platform_util.atomic_write_bytes_confined`, which walks the components
      below that root ``O_NOFOLLOW`` and writes through the descriptor the walk
      produced. Refusing a link at the FINAL component was never enough (#593):
      `mkstemp(dir=...)` and `os.replace`'s destination still looked every
      DIRECTORY above the spec up by name, so a link planted at the artifacts
      folder landed both the temp and the published spec wherever it pointed —
      and the callers' own ``mkdir(parents=True, exist_ok=True)`` accepts a
      symlinked directory, so a planted parent survives the setup step.
    * A spec path OUTSIDE ``confine_root`` keeps the plain no-follow write. An
      artifacts folder configured outside the checkout is real, supported
      configuration (`bmadconfig` resolves one; `verify.spec_within_roots` trusts
      it), and a confined writer cannot vouch for a tree it was not given — so
      refusing there would break working setups rather than close a hole. The
      anchored fifth writer differs here: it reaches an external parent by a
      canonical filesystem-root walk and writes through that handle instead.

    ``follow_symlinks=False`` on that second arm matches the name-replacing
    `atomic_replace` this writer's `devcontract` sibling always had. A spec path
    is handed to this writer from a session-driven scan, so honouring a link
    planted there would aim a host-side write wherever that session chose. The
    confined arm needs no such flag — it never follows anything.

    ``confine_root`` is a REQUIRED keyword: a caller that has not decided which
    checkout the spec belongs to is a pyright error rather than an unconfined
    write, which is how every call site of this and its two siblings was found.

    ``root_identity`` pins ``confine_root`` (DW-423): on the confined arm it is
    forwarded to `platform_util.atomic_write_bytes_confined`, and on the external
    arm it is pre-checked (`platform_util.require_root_pinned`, DW-445) before
    anything is written, so a path resolved through a mount swapped for a link —
    which lands it outside ``confine_root`` — refuses with `UnconfinedWriteError`
    while that swap still stands at the write, and an intact mount whose
    ``_bmad-output`` is a link resolving outside it writes as before. A swap
    reverted between resolution and the pre-check passes it: the documented
    check-then-write residual. ``None`` (the default) is the
    unpinned write on both arms. The pin rule: a caller pins only an
    ORCHESTRATOR-MINTED worktree mount (``<project>/.bmad-loop/runs/<id>/
    worktrees/<unit>``, or ``<worktree>/<offset>`` under a nested project), whose
    parent is session-writable, so a mount swapped for a link would otherwise
    carry the write outside the repository; the project root the operator chose
    stays unpinned. `runs.mount_root_identity` answers the identity — through
    `runs.live_spec_root_identity` for the re-arm/replan writers (DW-423), and
    directly for the engine's and `recovery_flow`'s writers when their workspace
    is a unit mount (DW-445; under isolation ``workspace.paths.project`` IS the
    mount project) — pinned to the mount's MINT-TIME identity
    (``StoryTask.worktree_identity``, DW-446) with an ``O_NOFOLLOW`` walk down to
    the pinned root, so a swapped parent directory ABOVE the worktree
    (``worktrees/``, ``runs/<id>/``) refuses too.
    `verify.set_frontmatter_field`, `devcontract._atomic_write_spec` and
    `set_frontmatter_status_anchored` take the keyword on the same terms.

    ``require_writable_target=True`` on both arms (#597): a spec is
    operator-editable, and a temp-and-replace write needs write permission on the
    PARENT DIRECTORY, never on the entry it replaces — so before this a spec an
    operator had marked ``0444`` was rewritten anyway and, where the mode was
    inherited, came back reading ``0444`` with nothing in the permission bits to
    record it. The kernel's `PermissionError` is what a bare ``write_bytes``
    raised, and it is what this raises again.

    Returns True when the file was rewritten. Returns False for **nothing to
    change** only: no file, no frontmatter block, no top-level `status` for
    `read_frontmatter` to see, or already at the target. A leading UTF-8 BOM is
    set aside before the split and written back, as `read_frontmatter` reads it. Raises
    `FrontmatterWriteError` when the reader CAN see a status the edit cannot
    safely move — `False` never means "I failed".

    A trailing inline comment on the status line survives too, when the render
    can certify where the scalar ends (`_VALUE_COMMENT_RE`); a value it cannot
    read as a bare token drops the comment rather than guessing at one.

    ONE deliberate non-preservation remains, pinned in tests/test_frontmatter.py:
    the value's own quotes are dropped (`status: 'x'` -> `status: done`), because
    the standard fixture shape is quoted and callers read the result back
    unquoted.
    """
    if not path.is_file():
        return False
    bom, text = _peel_bom(path.read_bytes().decode("utf-8"))
    split = _split_frontmatter(text)
    if split is None:
        return False
    before, block, after = split
    edited = _edit_frontmatter_block(block, "status", status, pattern=_STATUS_KEY_RE)
    if edited is None:
        return False
    payload = (bom + before + edited + after).encode("utf-8")
    if path.is_relative_to(confine_root):
        atomic_write_bytes_confined(
            path,
            payload,
            confine_root=confine_root,
            require_writable_target=True,
            root_identity=root_identity,
        )
    else:
        require_root_pinned(confine_root, root_identity)
        atomic_write_bytes(path, payload, follow_symlinks=False, require_writable_target=True)
    return True


@dataclass(frozen=True)
class FileIdentity:
    """One regular file as a descriptor-anchored read observed it: the inode's
    ``stat`` (from ``os.fstat`` of the open descriptor) and the exact ``data`` it
    held.

    Equality for this module's purposes is `_same_identity`, not ``==``: the
    same inode (``os.path.samestat``), the same mutation-sensitive version
    ``(st_size, st_mtime_ns, st_ctime_ns)``, AND the same bytes. Stat equality
    alone is not enough — two writes inside one mtime tick leave the version
    unchanged — so the bytes are compared too."""

    stat: os.stat_result
    data: bytes


class FrontmatterTargetChangedError(FrontmatterWriteError):
    """`set_frontmatter_status_anchored` refused because its target is not the
    file it bound: missing, a link or other non-regular entry at the final name,
    a different inode, or the same inode with different contents — whether
    against the caller's ``expected`` identity or between the writer's own read
    and publication. Nothing is published when this is raised before the
    replace; raised after it, the published inode failed acceptance. Never
    retried: the change is someone else's write, and the right response is to
    leave it alone and escalate."""


# `open_at` errnos that mean "the final name is not the plain regular file we
# bound": a link (ELOOP), gone (ENOENT/ENOTDIR), or a special file a nonblocking
# open refuses (ENXIO for a reader-less FIFO, ENODEV). The same set the owned-spec
# restoration in `recovery_flow` translates to an authority error.
_CHANGED_OPEN_ERRNOS = frozenset(
    {errno.ELOOP, errno.ENOENT, errno.ENOTDIR, errno.ENXIO, errno.ENODEV}
)


def _stat_version(observed: os.stat_result) -> tuple[int, int, int]:
    return observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns


def _same_identity(a: FileIdentity, b: FileIdentity) -> bool:
    return (
        os.path.samestat(a.stat, b.stat)
        and _stat_version(a.stat) == _stat_version(b.stat)
        and a.data == b.data
    )


def _read_fd_exactly(fd: int, size: int) -> bytes:
    """Up to ``size + 1`` bytes from offset 0 — one past the stat'd size so a
    file that grew while being read shows up as a length mismatch."""
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = size + 1
    while remaining:
        chunk = os.read(fd, min(1024 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _open_target_at(dir_fd: int, name: str, path: Path) -> int:
    try:
        return open_at(dir_fd, name, os.O_RDONLY | AT_NOFOLLOW | AT_NONBLOCK)
    except OSError as exc:
        if exc.errno in _CHANGED_OPEN_ERRNOS:
            raise FrontmatterTargetChangedError(
                f"{path} is no longer a regular file this writer can bind"
            ) from exc
        raise


def _named_regular_stat(dir_fd: int, name: str, path: Path) -> os.stat_result:
    try:
        observed = stat_at(dir_fd, name)
    except OSError as exc:
        if exc.errno in _CHANGED_OPEN_ERRNOS:
            raise FrontmatterTargetChangedError(f"{path} is missing") from exc
        raise
    if not stat.S_ISREG(observed.st_mode):
        raise FrontmatterTargetChangedError(f"{path} is not a regular file")
    return observed


def _read_bound(dir_fd: int, name: str, path: Path) -> FileIdentity:
    """A stable, descriptor-anchored read of ``name`` under ``dir_fd``.

    The name is stat'd no-follow, opened ``AT_NOFOLLOW | AT_NONBLOCK`` (a link
    fails the open, a planted FIFO answers ``ENXIO`` instead of blocking), and the
    read is bracketed by ``os.fstat`` on the descriptor plus a final name stat:
    the named entry, the opened inode before the read, and the same inode after
    it must all be one inode at one version, and the bytes must be exactly the
    stat'd size. Anything else is a concurrent change and raises
    `FrontmatterTargetChangedError`."""
    observed = _named_regular_stat(dir_fd, name, path)
    fd = _open_target_at(dir_fd, name, path)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or not os.path.samestat(observed, before)
            or _stat_version(observed) != _stat_version(before)
        ):
            raise FrontmatterTargetChangedError(f"{path} changed while it was opened")
        data = _read_fd_exactly(fd, before.st_size)
        after = os.fstat(fd)
        named = _named_regular_stat(dir_fd, name, path)
        if (
            len(data) != before.st_size
            or not os.path.samestat(before, after)
            or _stat_version(before) != _stat_version(after)
            or not os.path.samestat(after, named)
            or _stat_version(after) != _stat_version(named)
        ):
            raise FrontmatterTargetChangedError(f"{path} changed while it was read")
        return FileIdentity(after, data)
    finally:
        os.close(fd)


def _open_anchored_parent(
    path: Path, confine_root: Path, root_identity: os.stat_result | None = None
) -> tuple[int, bool]:
    """The parent directory handle ``path`` is written through, and whether it
    was reached by the EXTERNAL arm.

    In-project (``path`` lexically under ``confine_root``): exactly the gates of
    `platform_util._atomic_write_confined` — no ``..`` below the root, then
    `open_dir_confined(confine_root, path.parent)`, which refuses a link at any
    component below the root. ``root_identity`` pins ``confine_root`` there
    (DW-445), forwarded to `open_dir_confined`: a root that is not that same
    directory refuses like any other unreachable parent.

    External (a configured artifacts folder outside the project): no root
    vouches for that tree, so the parent must be spelled canonically
    (``path.parent.resolve(strict=True) == path.parent``, which also rejects any
    ``..`` and any link along the way), the final name must not be a link, and
    the walk starts at the filesystem root with ``search_only=True`` — the model
    `recovery_flow`'s owned-spec restoration established. A given
    ``root_identity`` is pre-checked first (`platform_util.require_root_pinned`,
    DW-445): a path bound through a mount swapped before binding is canonical
    OUTSIDE the mount, and only the root no longer being the pinned directory
    tells it apart from a legitimately external artifacts folder. It refuses while
    the swap still stands at this check; a swap reverted in between passes — the
    check-then-write residual `platform_util.require_root_pinned` documents.

    A parent either arm cannot reach raises `platform_util.UnconfinedWriteError`,
    as the confined path writer does, so a caller's existing handling of that
    refusal is kept; a link at the external final name is a changed target."""
    if path.is_relative_to(confine_root):
        if has_parent_ref(path.relative_to(confine_root)):
            raise UnconfinedWriteError(f"{path} climbs back out of {confine_root} through '..'")
        dir_fd = open_dir_confined(confine_root, path.parent, root_identity=root_identity)
        if dir_fd is None:
            raise UnconfinedWriteError(
                f"cannot reach {path.parent} from {confine_root} without a redirect"
            )
        return dir_fd, False
    require_root_pinned(confine_root, root_identity)
    unsafe = f"cannot reach external target {path} by its canonical spelling"
    try:
        canonical = path.is_absolute() and path.parent.resolve(strict=True) == path.parent
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnconfinedWriteError(unsafe) from exc
    if not canonical:
        raise UnconfinedWriteError(unsafe)
    if is_link_like(path):
        # The descriptor read refuses a link too; saying so by name first keeps
        # the external arm from even opening a parent it would write through
        # for a target that is not the file it was handed.
        raise FrontmatterTargetChangedError(f"{path} is a link, not the spec it names")
    dir_fd = open_dir_confined(Path(path.anchor), path.parent, search_only=True)
    if dir_fd is None:
        raise UnconfinedWriteError(unsafe)
    return dir_fd, True


def _require_parent_authority(path: Path, parent_fd: int) -> None:
    """A fresh filesystem-root walk to ``path.parent`` still reaches the directory
    ``parent_fd`` holds — the external arm's last acceptance step."""
    probe_fd = open_dir_confined(Path(path.anchor), path.parent, search_only=True)
    if probe_fd is None:
        raise FrontmatterTargetChangedError(f"{path.parent} no longer resolves canonically")
    try:
        if not os.path.samestat(os.fstat(parent_fd), os.fstat(probe_fd)):
            raise FrontmatterTargetChangedError(f"{path.parent} now names another directory")
    finally:
        os.close(probe_fd)


def _accept_published(
    dir_fd: int, name: str, path: Path, published_fd: int, payload: bytes
) -> FileIdentity:
    """Post-publication acceptance: the live name (opened no-follow) is the inode
    the writer staged and still holds, that inode is stable across a read, and
    it holds exactly ``payload``. Returns the published identity."""
    live_fd = _open_target_at(dir_fd, name, path)
    try:
        before = os.fstat(published_fd)
        live = os.fstat(live_fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or not stat.S_ISREG(live.st_mode)
            or not os.path.samestat(before, live)
        ):
            raise FrontmatterTargetChangedError(f"{path} does not name the published inode")
        data = _read_fd_exactly(published_fd, len(payload))
        after = os.fstat(published_fd)
        if not os.path.samestat(before, after) or _stat_version(before) != _stat_version(after):
            raise FrontmatterTargetChangedError(f"{path} changed while it was accepted")
        named = _named_regular_stat(dir_fd, name, path)
        if not os.path.samestat(live, named):
            raise FrontmatterTargetChangedError(f"{path} does not name the published inode")
    finally:
        os.close(live_fd)
    if data != payload:
        raise FrontmatterTargetChangedError(f"{path} does not hold the bytes just published")
    return FileIdentity(after, data)


def set_frontmatter_status_anchored(
    path: Path,
    status: str,
    *,
    confine_root: Path,
    expected: FileIdentity | None = None,
    root_identity: os.stat_result | None = None,
) -> FileIdentity:
    """`set_frontmatter_status`'s edit, as ONE descriptor-anchored transaction
    over one bound inode (DW-319/DW-323). Returns the identity the name holds
    afterwards: the published file's, or — when there was nothing to change —
    the file as read, untouched.

    The EDIT is exactly `set_frontmatter_status`'s: `_split_frontmatter` plus
    `_edit_frontmatter_block` on `_STATUS_KEY_RE`, byte-verbatim (every line
    ending kept), `FrontmatterWriteError` on a status no line edit can safely
    move, and ``require_writable_target`` so a ``0444`` spec raises the kernel's
    `PermissionError`. No frontmatter block, no top-level status, or already at
    the target writes nothing.

    What differs is the AUTHORITY. The parent is reached once
    (`_open_anchored_parent`: the confined walk in-project, a canonical
    filesystem-root walk for a configured external artifacts folder) and every
    later step is relative to that handle:

    * the read binds a `FileIdentity` (inode, ``(size, mtime_ns, ctime_ns)``,
      bytes) through `_read_bound`, which never follows a link and never blocks
      on a FIFO;
    * ``expected``, when given, must be that same identity — the caller's proof
      that nothing touched the file since IT last established it (restoration
      hands in what it just published);
    * `platform_util.atomic_write_bytes_at`'s ``_before_staging`` and
      ``_before_replace`` hooks re-read and require the bound identity again,
      so a swap or edit caught by either re-check leaves nothing published and
      the temp removed. The ``_before_replace`` re-check is the LAST comparison
      against the bound identity and it is not a compare-and-swap: an in-place
      edit of the old inode in the instant between it and the replace is not
      detected, and that edit is replaced;
    * ``_after_replace`` accepts the publication — it checks the PUBLISHED
      inode, not the bound one: the live name is the staged inode, stable,
      holding exactly the payload — and on the external arm a fresh root walk
      still reaches the held parent. The identity returned is one more
      `_read_bound` once the writer has closed the inode, required to be that
      inode with those bytes.

    Every identity mismatch raises `FrontmatterTargetChangedError` and is never
    retried. A parent that cannot be reached without a redirect raises
    `platform_util.UnconfinedWriteError`, as the confined path writer does.

    ``root_identity`` pins ``confine_root`` exactly as `set_frontmatter_status`
    pins it (DW-445) — forwarded to the in-project walk, pre-checked on the
    external arm: recovery's attempt-owned normalization passes
    `runs.mount_root_identity` of the unit mount project it confines to, so a
    mount swapped for a link refuses with `UnconfinedWriteError`, whether the
    path was bound before or after the swap. ``None`` (the default) is the
    unpinned walk.

    No path-based fallback: without handle-anchored writes
    (`platform_util.HANDLE_ANCHORED_WRITES` False) this raises
    `FrontmatterWriteError` before reading anything."""
    if not HANDLE_ANCHORED_WRITES:
        raise FrontmatterWriteError(
            f"cannot rewrite {path}: descriptor-anchored writes are unavailable on this host"
        )
    dir_fd, external = _open_anchored_parent(path, confine_root, root_identity)
    name = path.name
    try:
        current = _read_bound(dir_fd, name, path)
        if expected is not None and not _same_identity(expected, current):
            raise FrontmatterTargetChangedError(f"{path} changed since it was last established")
        bom, text = _peel_bom(current.data.decode("utf-8"))
        split = _split_frontmatter(text)
        if split is None:
            return current
        before, block, after = split
        edited = _edit_frontmatter_block(block, "status", status, pattern=_STATUS_KEY_RE)
        if edited is None:
            return current
        payload = (bom + before + edited + after).encode("utf-8")

        def revalidate() -> None:
            if not _same_identity(current, _read_bound(dir_fd, name, path)):
                raise FrontmatterTargetChangedError(f"{path} changed before publication")

        published: list[FileIdentity] = []

        def accept(published_fd: int) -> None:
            published.append(_accept_published(dir_fd, name, path, published_fd, payload))
            if external:
                _require_parent_authority(path, dir_fd)

        atomic_write_bytes_at(
            dir_fd,
            name,
            payload,
            _require_writable_target=True,
            _before_staging=revalidate,
            _before_replace=revalidate,
            _after_replace=accept,
        )
        # The returned identity is read back after the writer released the
        # inode, through the same `_read_bound` a later caller's `expected`
        # check uses, so it compares like with like even if a host settles
        # timestamps when the writing handle closes.
        settled = _read_bound(dir_fd, name, path)
        if not os.path.samestat(settled.stat, published[0].stat) or settled.data != payload:
            raise FrontmatterTargetChangedError(f"{path} changed right after publication")
        return settled
    finally:
        os.close(dir_fd)
