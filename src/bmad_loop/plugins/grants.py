"""Operator content grants for project plugins, and the pure trust verdict.

Trust is by ORIGIN, then by CONTENT (#496/#497, maintainer decision 2026-08-08,
refined 2026-10-10):

  * builtin and entry-point plugins are trusted by provenance — they ship with
    the installed package. ``[plugins] enabled`` stays the gate for a builtin's
    in-process ``[python]`` module;
  * a project-origin plugin with any executable surface (hooks, workflows,
    ``[python]``, seeds) runs only under a GRANT: an operator's record of the
    sha256 of its whole directory (`digest.read_tree`). For project origin the
    grant subsumes ``enabled``. A plugin with no executable surface loads freely.

Only `TRUSTED_SOURCES` skips the grant. Every other source — the dataclass
default ``"project"`` and anything unknown — needs one, so a new discovery
source is fail-safe until someone decides otherwise here.

Grants live OUT of the tree (the store is P2's), because the tree and its
policy.toml are agent-writable and a grant written there could be forged. This
module is the pure half: the record and its codec, and `classify`, which maps a
manifest plus its grant record to a `Verdict` without touching the store.

`classify` refuses by intent. A plugin nobody granted and nobody named in
``enabled`` is inert (REFUSED) and the run goes on; a granted plugin whose bytes
moved, a granted plugin that lost its whole executable surface, or an
``enabled`` name with no grant, is fatal — the operator asked for it, so
silently dropping it would be the surprise. For the same reason a grant no
discovered plugin claims (its dir deleted or moved out of discovery, or a builtin
answering to a removed override's name) is fatal too (`unclaimed`). A
never-granted plugin is never hashed: the `live` thunk is only called when there
is a record to compare. An ``enabled`` name with no discovered plugin has no
manifest to classify and is not fatal.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from .digest import VerifiedTree, diff_files, map_digest
from .model import PluginError, PluginManifest

TRUSTED_SOURCES: frozenset[str] = frozenset({"builtin", "entry_point"})

GRANTS_VERSION = 1

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_FILE_VALUE_RE = re.compile(r"[0-9a-f]{64}(:x)?")
_RECORD_KEYS = frozenset({"path", "digest", "files", "granted_at"})

# Grants are keyed by the project's path in the state root (#572): a moved or
# re-cloned project starts with none and fails closed until re-accepted.
PER_MACHINE_NOTE = (
    "Grants are per machine and keyed by the project path; re-accept after moving the project."
)


@dataclass(frozen=True)
class GrantRecord:
    """One operator grant: the plugin dir (POSIX relpath from repo_root) and the
    digest and file map it had when the operator accepted it."""

    name: str
    path: str
    digest: str
    files: tuple[tuple[str, str], ...]
    granted_at: str

    def file_map(self) -> dict[str, str]:
        return dict(self.files)

    @classmethod
    def from_tree(cls, name: str, path: str, tree: VerifiedTree, granted_at: str) -> GrantRecord:
        fmap = tree.file_map()
        return cls(name, path, tree.digest, tuple((r, fmap[r]) for r in fmap), granted_at)


@dataclass(frozen=True)
class GrantSet:
    """The grants a launch read, frozen for the run.

    ``snapshot_root`` is where verified copies are materialized (None: no store
    was consulted). ``fault`` names a store that existed but could not be read —
    the set is then empty, and the fault is reported rather than folded away."""

    records: tuple[GrantRecord, ...] = ()
    snapshot_root: Path | None = None
    fault: str | None = None

    def get(self, name: str) -> GrantRecord | None:
        for record in self.records:
            if record.name == name:
                return record
        return None

    def match(self, name: str, rel_path: str, claimants: Iterable[str]) -> GrantRecord | None:
        """The grant covering plugin ``name`` found at ``rel_path``: its own record,
        else a record granted at that same dir under a name no discovered plugin
        claims. ``claimants`` are the names of discovered plugins that consult a
        grant (every non-`TRUSTED_SOURCES` one) — a builtin reappearing under the old name of a
        renamed project override never reads the record, so it cannot hide it.
        ``plugin.toml`` is part of the granted bytes, so a manifest renamed in
        place is a changed grant (`classify` makes it fatal), never a fresh plugin
        that is merely ungranted."""
        record = self.get(name)
        if record is not None:
            return record
        claimed = frozenset(claimants)
        return next((r for r in self.records if r.path == rel_path and r.name not in claimed), None)

    @classmethod
    def empty(cls) -> GrantSet:
        return cls()


def encode_grants(records: Iterable[GrantRecord]) -> str:
    """The store text for a set of records (stable: sorted keys)."""
    plugins: dict[str, dict[str, Any]] = {}
    for r in records:
        if r.name in plugins:
            raise ValueError(f"duplicate grant for plugin {r.name!r}")
        plugins[r.name] = {
            "path": r.path,
            "digest": r.digest,
            "files": dict(r.files),
            "granted_at": r.granted_at,
        }
    doc = {"version": GRANTS_VERSION, "plugins": plugins}
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def grants_digest(grants: GrantSet) -> str:
    """A sha256 hex digest of the trust ``grants`` confers: each record's name,
    plugin dir, content digest and file map, canonically ordered.

    ``granted_at`` is left out, so re-accepting the same bytes confers the same
    trust and keeps the digest. ``fault`` is left out too: a store that could not
    be read is an empty set, which refuses every plugin that needs a grant,
    exactly as a store with no grants does. A parallel fan-out worker compares
    this against the digest its coordinator stamped at launch
    (``runs.write_trusted_grants_digest``), so siblings run the grant set the
    coordinator launched with."""
    doc = {
        r.name: {"path": r.path, "digest": r.digest, "files": dict(r.files)} for r in grants.records
    }
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require_str(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what}: expected a non-empty string")
    return value


def _decode_record(name: str, raw: object) -> GrantRecord:
    if not isinstance(raw, dict):
        raise ValueError(f"grant {name!r}: expected an object")
    entry = cast(dict[str, object], raw)
    if entry.keys() != _RECORD_KEYS:
        raise ValueError(f"grant {name!r}: expected keys {sorted(_RECORD_KEYS)}")
    path = _require_str(entry["path"], f"grant {name!r} path")
    digest = _require_str(entry["digest"], f"grant {name!r} digest")
    if not _SHA_RE.fullmatch(digest):
        raise ValueError(f"grant {name!r} digest: not a sha256 hex digest")
    granted_at = _require_str(entry["granted_at"], f"grant {name!r} granted_at")
    raw_files = entry["files"]
    if not isinstance(raw_files, dict):
        raise ValueError(f"grant {name!r} files: expected an object")
    files: list[tuple[str, str]] = []
    for rel, value in cast(dict[object, object], raw_files).items():
        rel = _require_str(rel, f"grant {name!r} file")
        if not isinstance(value, str) or not _FILE_VALUE_RE.fullmatch(value):
            raise ValueError(f"grant {name!r} file {rel!r}: malformed entry")
        files.append((rel, value))
    if map_digest(dict(files)) != digest:
        raise ValueError(f"grant {name!r}: digest does not match its file list")
    return GrantRecord(name, path, digest, tuple(files), granted_at)


def decode_grants(text: str) -> tuple[GrantRecord, ...]:
    """Parse store text into records sorted by name; any malformed shape is ValueError."""
    doc: object = json.loads(text)  # JSONDecodeError is a ValueError
    if not isinstance(doc, dict):
        raise ValueError("grant store: expected an object")
    top = cast(dict[str, object], doc)
    if top.keys() != {"version", "plugins"}:
        raise ValueError("grant store: expected keys ['plugins', 'version']")
    version = top["version"]
    if type(version) is not int or version != GRANTS_VERSION:
        raise ValueError(f"grant store: unsupported version {version!r}")
    plugins = top["plugins"]
    if not isinstance(plugins, dict):
        raise ValueError("grant store plugins: expected an object")
    records = [
        _decode_record(_require_str(name, "grant store plugin name"), raw)
        for name, raw in cast(dict[object, object], plugins).items()
    ]
    return tuple(sorted(records, key=lambda r: r.name))


def exec_surface(m: PluginManifest) -> bool:
    """Whether the manifest can make anything run: hooks, workflows, an
    in-process module, or seeds copied into a worktree."""
    return bool(m.hooks or m.workflows or m.python is not None or m.seed_files or m.seed_globs)


def needs_grant(m: PluginManifest) -> bool:
    return m.source not in TRUSTED_SOURCES and exec_surface(m)


class TrustState(StrEnum):
    PROVENANCE = "provenance"
    NO_SURFACE = "no-surface"
    GRANTED = "granted"
    UNENABLED = "unenabled"
    REFUSED = "refused"
    FATAL_MISMATCH = "fatal-mismatch"
    FATAL_STALE = "fatal-stale"
    FATAL_ENABLED_UNGRANTED = "fatal-enabled-ungranted"
    FATAL_UNREADABLE = "fatal-unreadable"


_ACTIVE_STATES = frozenset({TrustState.PROVENANCE, TrustState.NO_SURFACE, TrustState.GRANTED})
_FATAL_STATES = frozenset(
    {
        TrustState.FATAL_MISMATCH,
        TrustState.FATAL_STALE,
        TrustState.FATAL_ENABLED_UNGRANTED,
        TrustState.FATAL_UNREADABLE,
    }
)


@dataclass(frozen=True)
class Verdict:
    """What the gate decided for one plugin. ``changed`` lists the relpaths that
    differ from the grant (FATAL_MISMATCH only); ``renamed_from`` is the grant's
    name when the plugin was granted under another one (`GrantSet.match`);
    ``grant`` is the name of the grant record the verdict consulted, None when it
    consulted none (`unclaimed` reads it)."""

    state: TrustState
    reason: str
    changed: tuple[str, ...] = ()
    renamed_from: str | None = None
    grant: str | None = None

    @property
    def active(self) -> bool:
        return self.state in _ACTIVE_STATES

    @property
    def fatal(self) -> bool:
        return self.state in _FATAL_STATES


def classify(
    m: PluginManifest,
    *,
    enabled: frozenset[str],
    record: GrantRecord | None,
    rel_path: str,
    live: Callable[[], VerifiedTree],
) -> Verdict:
    """The trust verdict for one discovered plugin (see module doc).

    ``rel_path`` is the plugin dir's POSIX relpath from repo_root; ``live`` reads
    and digests that dir, and is called only when a grant must be compared."""
    if m.source in TRUSTED_SOURCES:
        if m.python is not None and m.name not in enabled:
            return Verdict(TrustState.UNENABLED, "in-process module not in [plugins] enabled")
        return Verdict(TrustState.PROVENANCE, f"{m.source} plugin")
    if record is None:
        if not exec_surface(m):
            return Verdict(TrustState.NO_SURFACE, "no executable surface")
        if m.name in enabled:
            return Verdict(
                TrustState.FATAL_ENABLED_UNGRANTED, "listed in [plugins] enabled but never granted"
            )
        return Verdict(TrustState.REFUSED, "never granted")
    grant = record.name
    renamed_from = grant if grant != m.name else None
    if not exec_surface(m):
        # A grant is only ever recorded for a plugin with a surface, so its
        # manifest changed; dropping its last hook must not be quieter than
        # dropping one of two.
        return Verdict(
            TrustState.FATAL_STALE,
            "granted, but it no longer has any hooks, workflows, [python] or seeds",
            renamed_from=renamed_from,
            grant=grant,
        )
    try:
        tree = live()
    except PluginError as e:
        return Verdict(TrustState.FATAL_UNREADABLE, str(e), grant=grant)
    reasons: list[str] = []
    differing: tuple[str, ...] = ()
    if renamed_from is not None:
        reasons.append(f'granted as "{renamed_from}", now named "{m.name}"')
    if record.path != rel_path:
        reasons.append(f"granted at {record.path}, now found at {rel_path}")
    if record.digest != tree.digest:
        added, removed, changed = diff_files(record.file_map(), tree.file_map())
        reasons.append(
            f"contents changed since the grant: {len(added)} added, "
            f"{len(removed)} removed, {len(changed)} changed"
        )
        differing = tuple(sorted({*added, *removed, *changed}, key=os.fsencode))
    if reasons:
        return Verdict(
            TrustState.FATAL_MISMATCH, "; ".join(reasons), differing, renamed_from, grant
        )
    return Verdict(TrustState.GRANTED, f"granted sha256:{record.digest[:12]}", grant=grant)


def unclaimed(grants: GrantSet, verdicts: Iterable[Verdict]) -> tuple[GrantRecord, ...]:
    """The grant records no discovered plugin consulted (`Verdict.grant`): the
    granted dir was deleted or moved out of discovery, its manifest no longer
    loads, or a builtin now answers to the name of a removed project override.
    Each is fatal (`missing_message`) until restored or revoked: the plugin the
    operator granted would otherwise vanish from the run without a word."""
    used = {v.grant for v in verdicts}
    return tuple(r for r in grants.records if r.name not in used)


def missing_message(name: str, path: str) -> str:
    """The operator-facing refusal for an `unclaimed` grant ``name`` recorded at ``path``."""
    return (
        f'plugin "{name}" was granted at {path} but is no longer discovered there; '
        f"restore it, or run `bmad-loop plugins revoke {name}`."
    )


_GRANT_STATUS: dict[TrustState, str] = {
    TrustState.GRANTED: "granted",
    TrustState.REFUSED: "ungranted",
    TrustState.FATAL_ENABLED_UNGRANTED: "ungranted",
    TrustState.FATAL_MISMATCH: "mismatch",
    TrustState.FATAL_STALE: "stale",
    TrustState.FATAL_UNREADABLE: "unreadable",
}


def grant_status(m: PluginManifest, verdict: Verdict) -> str:
    """The operator-facing grant column for one plugin — ``granted``,
    ``ungranted``, ``mismatch``, ``stale`` (granted, but no executable surface
    left), ``unreadable``, or ``n/a`` for a plugin that needs no grant and has
    none. One vocabulary for ``plugins --json`` and the TUI roster (which add
    ``missing`` for an `unclaimed` grant)."""
    if verdict.state is TrustState.FATAL_STALE:
        return "stale"
    if not needs_grant(m):
        return "n/a"
    return _GRANT_STATUS.get(verdict.state, "n/a")


def fatal_message(name: str, verdict: Verdict) -> str:
    """The operator-facing refusal for a fatal verdict, naming the verb that clears it."""
    if verdict.state is TrustState.FATAL_MISMATCH:
        return (
            f'plugin "{name}" changed since it was granted ({verdict.reason}); '
            f"review it, then run `bmad-loop plugins accept {name}`. {PER_MACHINE_NOTE}"
        )
    if verdict.state is TrustState.FATAL_STALE:
        return (
            f'plugin "{name}" changed since it was granted ({verdict.reason}); restore '
            f"its executable surface, or run `bmad-loop plugins revoke {verdict.grant or name}`."
        )
    if verdict.state is TrustState.FATAL_ENABLED_UNGRANTED:
        return (
            f'plugin "{name}" is listed in [plugins] enabled but has no grant; '
            f"review it, then run `bmad-loop plugins enable {name}`. {PER_MACHINE_NOTE}"
        )
    if verdict.state is TrustState.FATAL_UNREADABLE:
        return (
            f'plugin "{name}" cannot be verified against its grant: {verdict.reason}; '
            f"fix the plugin dir, then run `bmad-loop plugins accept {name}`."
        )
    raise ValueError(f"not a fatal verdict: {verdict.state}")
