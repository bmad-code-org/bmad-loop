import dataclasses
import errno
import hashlib
import inspect
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from conftest import (
    _FAIL,
    _OK,
    MISSING_TOOL_CMD,
    NUL_PATH_RESOLVE_FAULTS,
    OMIT,
    PROJECT_MARKER_CMD,
    REPO_ROOT_MARKER_CMD,
    UNRESOLVABLE,
    _Omit,
    fault_metadata_probe,
    fault_read_text,
    git,
    ignore_before_commit,
    make_git_noisy,
    nested_repo_root_paths,
    plant_root_markers,
    refuse_to_resolve,
    seed_outer_decoy_ledger,
    spec_path,
    write_ledger,
    write_spec,
    write_sprint,
)

from bmad_loop import childrun, platform_util, verify
from bmad_loop.model import StoryTask
from bmad_loop.policy import EnvironmentPolicy, Policy, VerifyPolicy


def make_task(paths, story_key="1-1-a"):
    task = StoryTask(story_key=story_key, epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.project)
    return task


def dev_result(sp, *, park_asserted: object = False):
    result = {"workflow": "auto-dev", "spec_file": str(sp)}
    if park_asserted is not OMIT:
        result["park_asserted"] = park_asserted
    return result


def _codec_rejects_bad_byte() -> bool:
    """Whether byte 0xff is undecodable in the codec ``text=True`` will use.

    Probes ``TextIOWrapper`` with ``encoding=None`` rather than naming a codec,
    because that is the very default ``subprocess``'s text mode resolves for the
    child's streams — asking the machinery beats predicting it from the locale.
    """
    try:
        io.TextIOWrapper(io.BytesIO(b"\xff")).read()
    except UnicodeDecodeError:
        return True
    return False


def _write_ambiguous_commit_prefix(repo: Path) -> tuple[str, tuple[str, str]]:
    """Write two valid commit objects sharing a seven-hex prefix.

    Generate candidate object bytes in memory so the fixture pays only two Git
    subprocesses rather than the birthday search's roughly 20,000 attempts.
    """
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    parent = git(repo, "rev-parse", "HEAD")
    fixed = (
        f"tree {tree}\n"
        f"parent {parent}\n"
        "author Test <test@example.com> 0 +0000\n"
        "committer Test <test@example.com> 0 +0000\n\n"
    )
    seen: dict[str, tuple[str, bytes]] = {}
    pair: tuple[tuple[str, bytes], tuple[str, bytes]] | None = None
    for nonce in range(500_000):
        body = f"{fixed}ambiguous-prefix-{nonce}\n".encode()
        serialized = f"commit {len(body)}\0".encode() + body
        oid = hashlib.sha1(serialized, usedforsecurity=False).hexdigest()
        prefix = oid[:7]
        previous = seen.get(prefix)
        if previous is not None and previous[0] != oid:
            pair = (previous, (oid, body))
            break
        seen[prefix] = (oid, body)
    if pair is None:  # pragma: no cover - collision probability is effectively 1
        raise AssertionError("failed to generate a seven-hex commit collision")

    for expected_oid, body in pair:
        proc = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=body,
            capture_output=True,
            check=True,
        )
        assert proc.stdout.decode().strip() == expected_oid
    return pair[0][0][:7], (pair[0][0], pair[1][0])


# Guard for every test whose subject is a STRICT DECODE of subprocess output —
# the #378 verify-command pair below and the #377 git-chokepoint test above them.
# Byte 0xff is undecodable only in UTF-8/ASCII; every ISO-8859-x and cp125x codec
# maps all 256 byte values, so under such a locale the strict decode never raises
# and those tests pass *with the bug restored* — a silent vacuity rather than a
# failure (verified: under LC_ALL=et_EE.iso885915 the #378 ablation passes). No
# single byte is undecodable everywhere, so this skips instead, leaving each test
# either exercising the fault or saying plainly that it did not. CI is always on
# the exercising side: the Linux legs run UTF-8 and the Windows legs set
# PYTHONUTF8=1 (.github/workflows/ci.yml).
needs_strict_codec = pytest.mark.skipif(
    not _codec_rejects_bad_byte(),
    reason="host codec decodes 0xff (e.g. an ISO-8859-x locale), so nothing here "
    "would exercise the strict decode this fix is about",
)


def test_attempt_dirty_clean_tree(project):
    """At baseline with no changes — nothing for a rollback to undo."""
    baseline = verify.rev_parse_head(project.project)
    assert verify.attempt_dirty(project.project, baseline, []) is False


def test_attempt_dirty_tracked_change(project):
    """A modified tracked file is a tracked diff vs baseline."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("changed\n")
    assert verify.attempt_dirty(project.project, baseline, []) is True


def test_file_bytes_at_revision_distinguishes_blob_absence_tree_and_git_failure(project):
    """The baseline oracle returns only proven blob bytes, never tree listings.

    Ablation: drop either side of ``entry is None or entry[1] != "blob"`` from
    either oracle — four mutations, each reddening exactly one of the four ``is
    None`` assertions. The absence side raises ``TypeError`` on the ``missing.bin``
    case; the type side reddens the ``oracle`` case, and only there do the two
    oracles differ. Plain ``cat-file blob`` is refused by git on a tree oid, so
    that mutation still fails loudly; ``cat-file --filters`` instead renders the
    tree's listing and hands it back as file content, which nothing but this
    clause keeps out of a baseline comparison.
    """
    repo = project.project
    nested = repo / "oracle" / "spec.bin"
    nested.parent.mkdir()
    expected = b"\x00byte-exact\xff\r\n"
    nested.write_bytes(expected)
    git(repo, "add", "oracle")
    git(repo, "commit", "-q", "-m", "binary oracle fixture")
    baseline = verify.rev_parse_head(repo)

    assert verify.file_bytes_at_revision(repo, baseline, "oracle/spec.bin") == expected
    assert verify.worktree_file_bytes_at_revision(repo, baseline, "oracle/spec.bin") == expected
    assert verify.file_bytes_at_revision(repo, baseline, "missing.bin") is None
    assert verify.worktree_file_bytes_at_revision(repo, baseline, "missing.bin") is None
    assert verify.file_bytes_at_revision(repo, baseline, "oracle") is None
    assert verify.worktree_file_bytes_at_revision(repo, baseline, "oracle") is None
    assert not verify.path_is_non_regular_at_revision(repo, baseline, "oracle/spec.bin")
    assert not verify.path_is_non_regular_at_revision(repo, baseline, "missing.bin")
    assert verify.path_is_non_regular_at_revision(repo, baseline, "oracle")
    with pytest.raises(verify.GitError, match="ls-tree"):
        verify.file_bytes_at_revision(repo, "not-a-revision", "oracle/spec.bin")
    with pytest.raises(verify.GitError, match="ls-tree"):
        verify.worktree_file_bytes_at_revision(repo, "not-a-revision", "oracle/spec.bin")


def _commit_one(repo, rel: str, text: str | None, message: str) -> str:
    """Write (or, for ``None``, delete) ``rel``, commit it, and return HEAD."""
    path = repo / rel
    if text is None:
        git(repo, "rm", "-q", rel)
    else:
        path.write_text(text, encoding="utf-8")
        git(repo, "add", rel)
    git(repo, "commit", "-q", "-m", message)
    return verify.rev_parse_head(repo)


def test_path_entry_unchanged_between_compares_one_tree_entry(project):
    """DW-646's HEAD probe: True only when the path's tree entry (or its absence)
    is identical at both revisions; a git failure raises, never "unchanged"."""
    repo = project.project
    base = _commit_one(repo, "ledger.md", "one\n", "ledger")
    unrelated = _commit_one(repo, "other.txt", "x\n", "unrelated")
    changed = _commit_one(repo, "ledger.md", "two\n", "ledger edit")
    removed = _commit_one(repo, "ledger.md", None, "ledger removed")

    assert verify.path_entry_unchanged_between(repo, base, unrelated, "ledger.md")
    assert not verify.path_entry_unchanged_between(repo, base, changed, "ledger.md")
    assert not verify.path_entry_unchanged_between(repo, changed, removed, "ledger.md")
    assert not verify.path_entry_unchanged_between(repo, base, unrelated, "other.txt")
    with pytest.raises(verify.GitError):
        verify.path_entry_unchanged_between(repo, base, "not-a-revision", "ledger.md")


def test_worktree_file_bytes_at_revision_applies_checkout_eol_filters(project):
    """The live-baseline oracle materializes bytes as Git checkout would.

    Ablation: replace ``cat-file --filters --path`` with raw ``cat-file blob``
    and the filtered assertion returns LF instead of the CRLF checkout form.
    """
    repo = project.project
    git(repo, "config", "core.autocrlf", "true")
    rel = "filtered-baseline.md"
    path = repo / rel
    blob_bytes = b"line one\nline two\n"
    path.write_bytes(blob_bytes)
    git(repo, "add", rel)
    git(repo, "commit", "-q", "-m", "filtered baseline fixture")
    baseline = verify.rev_parse_head(repo)
    path.unlink()
    git(repo, "checkout", "--", rel)

    assert path.read_bytes() == b"line one\r\nline two\r\n"
    assert verify.file_bytes_at_revision(repo, baseline, rel) == blob_bytes
    assert verify.worktree_file_bytes_at_revision(repo, baseline, rel) == path.read_bytes()


@pytest.mark.parametrize("baseline_present", [False, True], ids=["absent", "tracked"])
def test_reset_index_path_restores_baseline_ownership_without_rewriting_bytes(
    project, baseline_present
):
    repo = project.project
    path = repo / "index-owned.md"
    if baseline_present:
        path.write_text("baseline\n")
        git(repo, "add", "index-owned.md")
        git(repo, "commit", "-q", "-m", "tracked index baseline")
    baseline = verify.rev_parse_head(repo)
    path.write_text("working bytes\n")
    if baseline_present:
        git(repo, "rm", "--cached", "index-owned.md")
    else:
        git(repo, "add", "index-owned.md")
    assert verify.index_path_changed_since(repo, baseline, "index-owned.md")

    verify.reset_index_path(repo, baseline, "index-owned.md")

    assert not verify.index_path_changed_since(repo, baseline, "index-owned.md")
    assert verify.path_tracked(repo, "index-owned.md") is baseline_present
    assert path.read_text() == "working bytes\n"


def test_attempt_dirty_run_created_untracked(project):
    """An untracked file absent from the baseline snapshot was created by this
    attempt → dirty."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "new.txt").write_text("fresh\n")
    assert verify.attempt_dirty(project.project, baseline, []) is True


def test_attempt_dirty_preexisting_untracked_ignored(project):
    """An untracked file already in the baseline snapshot is the user's, not this
    attempt's — clean."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "keep.txt").write_text("mine\n")
    assert verify.attempt_dirty(project.project, baseline, ["keep.txt"]) is False


def test_attempt_dirty_none_snapshot_ignores_untracked(project):
    """No snapshot (pre-upgrade run): untracked files never count, only tracked
    diff does."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "new.txt").write_text("fresh\n")
    assert verify.attempt_dirty(project.project, baseline, None) is False
    (project.project / "src.txt").write_text("changed\n")
    assert verify.attempt_dirty(project.project, baseline, None) is True


def test_path_changed_since_detects_one_tracked_path(project):
    baseline = verify.rev_parse_head(project.project)

    assert verify.path_changed_since(project.project, baseline, "src.txt") is False

    (project.project / "src.txt").write_text("changed\n", encoding="utf-8")
    assert verify.path_changed_since(project.project, baseline, "src.txt") is True


def test_path_changed_since_treats_tracked_pathspec_magic_literally(project):
    """A tracked exact-path probe must not interpret brackets as pathspec magic.

    Ablation: remove the `:(literal)` prefix in `_changes_since` and Git reports
    the modified bracketed path clean, so both assertions fail.
    """
    repo = project.project
    rel = "tracked[1].txt"
    (repo / rel).write_text("baseline\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tracked literal path baseline")
    baseline = verify.rev_parse_head(repo)

    (repo / rel).write_text("changed\n", encoding="utf-8")

    assert verify._changes_since(repo, baseline, literal_path=rel) is True
    assert verify.path_changed_since(repo, baseline, rel) is True


def test_path_changed_since_respects_the_untracked_baseline(project):
    baseline = verify.rev_parse_head(project.project)
    (project.project / "ledger[1].md").write_text("finding\n", encoding="utf-8")

    assert verify.path_changed_since(
        project.project,
        baseline,
        "ledger[1].md",
        baseline_untracked=[],
    )
    assert not verify.path_changed_since(
        project.project,
        baseline,
        "ledger[1].md",
        baseline_untracked=["ledger[1].md"],
    )


def test_path_changed_since_routes_the_literal_path_through_the_tri_state(project, monkeypatch):
    """The literal-path public boundary owns only the fail-open collapse; the
    centralized tri-state probe owns the quiet diff and its literal pathspec.

    Ablation: restore an inline `_git(..., "diff", "--quiet", ...)` body in
    `path_changed_since` and this fails because `_changes_since` is never called.
    """
    seen = {}

    def probe(repo, baseline, exclude=(), **kwargs):
        seen.update(repo=repo, baseline=baseline, exclude=exclude, kwargs=kwargs)
        return None

    monkeypatch.setattr(verify, "_changes_since", probe)

    assert verify.path_changed_since(project.project, "baseline", "ledger[1].md") is True
    assert seen == {
        "repo": project.project,
        "baseline": "baseline",
        "exclude": (),
        "kwargs": {"literal_path": "ledger[1].md", "baseline_untracked": None},
    }


def test_attempt_dirty_excludes_untracked_artifact(project):
    """A new untracked spec under an orchestrator-owned artifact folder is not the
    dev attempt's dirtiness when that folder is excluded — but counts otherwise."""
    repo = project.project
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()
    baseline = verify.rev_parse_head(repo)
    (project.implementation_artifacts / "spec-1-1-a.md").write_text("corrected\n")
    assert verify.attempt_dirty(repo, baseline, [], exclude=(artifact_rel,)) is False
    assert verify.attempt_dirty(repo, baseline, []) is True


def test_attempt_dirty_excludes_tracked_artifact(project):
    """A tracked edit confined to the artifact folder reads as clean when excluded;
    a source edit alongside it still counts."""
    repo = project.project
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("orig\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec")
    baseline = verify.rev_parse_head(repo)
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()

    spec.write_text("corrected by resolve\n")  # tracked artifact edit
    assert verify.attempt_dirty(repo, baseline, [], exclude=(artifact_rel,)) is False

    (repo / "src.txt").write_text("dev work\n")  # real source change
    assert verify.attempt_dirty(repo, baseline, [], exclude=(artifact_rel,)) is True


def _timing_out_run(cmd, **kwargs):
    raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0))


def test_git_timeout_becomes_git_error(project, monkeypatch):
    """#156: a git call exceeding the timeout must surface as GitError — the type
    every guard already handles — never as a raw TimeoutExpired, which bypassed
    them all and crashed the run from the rollback path."""
    baseline = verify.rev_parse_head(project.project)
    monkeypatch.setattr(verify.subprocess, "run", _timing_out_run)
    with pytest.raises(verify.GitError, match=r"git diff timed out after \d+s"):
        verify.attempt_dirty(project.project, baseline, [])


def test_capture_diff_timeout_becomes_git_error(project, monkeypatch):
    """capture_diff's inline git spawns (verbatim-stdout diff) share the same
    translation as the `_git` helpers."""
    baseline = verify.rev_parse_head(project.project)
    monkeypatch.setattr(verify.subprocess, "run", _timing_out_run)
    with pytest.raises(verify.GitError, match="timed out"):
        verify.capture_diff(project.project, baseline)


@pytest.mark.parametrize(
    "make_exc",
    [
        lambda: FileNotFoundError(2, "No such file or directory"),
        lambda: OSError(24, "Too many open files"),
        lambda: OSError(12, "Cannot allocate memory"),
    ],
    ids=["enoent", "emfile", "enomem"],
)
def test_git_spawn_oserror_becomes_git_spawn_error(project, monkeypatch, make_exc):
    """#343: a spawn-level OSError (EMFILE/ENOMEM, git gone from PATH) is raised
    by `subprocess.run` before any return code exists, so left untranslated it
    bypassed every `except GitError` guard and crashed the run. It must surface
    as GitSpawnError — a GitError to every existing guard, a distinct type for
    the callers that must tell an environment fault from git refusing.

    Ablation target: delete the `except OSError` arm in `_run_git` and this
    fails with the raw OSError."""
    exc = make_exc()

    def failing_run(cmd, **kwargs):
        raise exc

    monkeypatch.setattr(verify.subprocess, "run", failing_run)
    with pytest.raises(verify.GitError, match="git rev-parse failed to spawn") as excinfo:
        verify.rev_parse_head(project.project)
    assert isinstance(excinfo.value, verify.GitSpawnError)
    assert excinfo.value.__cause__ is exc  # errno stays reachable for callers


def test_configure_git_timeout_overrides_bound(project, monkeypatch):
    """The engine-applied `limits.git_timeout_s` value is what reaches
    subprocess.run; the module default stays GIT_TIMEOUT_S for standalone users."""
    seen: dict[str, object] = {}
    real_run = subprocess.run

    def spying_run(cmd, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", spying_run)
    verify.configure_git_timeout(7)
    try:
        verify.rev_parse_head(project.project)
    finally:
        verify.configure_git_timeout(verify.GIT_TIMEOUT_S)
    assert seen["timeout"] == 7


def test_git_bytes_per_call_timeout_overrides_module_state(project, monkeypatch):
    """`timeout_s=` wins over the engine-configured module bound for one call —
    the interactive callers' seam (#390): the TUI keeps its 5s modal deadline and
    install its 10s probe bound while standing inside the chokepoint, and a call
    that passes nothing keeps the module default. Ablation: ignore the param in
    `_run_git` (or drop `git_bytes`' passthrough) and the spied timeout is the
    120s default on the first call."""
    seen: dict[str, object] = {}
    real_run = subprocess.run

    def spying_run(cmd, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", spying_run)
    verify.git_bytes(project.project, "rev-parse", "HEAD", timeout_s=7)
    assert seen["timeout"] == 7
    verify.git_bytes(project.project, "rev-parse", "HEAD")
    assert seen["timeout"] == verify.GIT_TIMEOUT_S


def test_run_git_forces_c_locale(project, monkeypatch):
    """Every git child runs with LC_ALL=C so message text stays stable English —
    the chokepoint fix for #236 (safe_rollback's "did not match" tolerance must not
    be translated out from under it by a localized parent git). Spy on the actual
    subprocess env rather than the parent LANG, so the guarantee is pinned even on a
    CI box with no non-English locale catalogs installed (where a plain LANG=it_IT
    test would emit English anyway and pass without the fix)."""
    seen: dict[str, object] = {}
    real_run = subprocess.run

    def spying_run(cmd, **kwargs):
        seen["env"] = kwargs.get("env")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", spying_run)
    verify.rev_parse_head(project.project)
    assert seen["env"] is not None
    assert seen["env"]["LC_ALL"] == "C"


def test_run_git_locale_merge_preserves_explicit_env(project, monkeypatch):
    """The LC_ALL=C merge must not clobber a caller-supplied env — the `_git_env`
    callers pass a throwaway GIT_INDEX_FILE / synthetic commit identity that has to
    survive (else snapshot_worktree breaks). Assert both the forced LC_ALL and the
    caller's own key reach subprocess.run together."""
    seen: dict[str, object] = {}
    real_run = subprocess.run

    def spying_run(cmd, **kwargs):
        seen["env"] = kwargs.get("env")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", spying_run)
    verify._git_env(project.project, "status", env={**os.environ, "SENTINEL_X": "1"})
    assert seen["env"] is not None
    assert seen["env"]["LC_ALL"] == "C"
    assert seen["env"]["SENTINEL_X"] == "1"  # caller's env preserved


# ---- the chokepoint's third pre-returncode fault, and its bytes mode (#377)


@needs_strict_codec
@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows filenames are UTF-16; no undecodable path exists"
)
def test_z_output_undecodable_path_becomes_git_error(project):
    """#377: a filename carrying bytes invalid in the run's codec makes `_run_git`'s
    strict decode raise UnicodeDecodeError — a third fault raised before any return
    code exists, and the one the taxonomy missed. Being a ValueError it matched
    neither `except` arm, so it sailed past every `except GitError` guard: here
    `dirty_paths`, reached from `clean_incoming_collisions`' merge pre-flight, whose
    callers guard exactly that type.

    The file is real and so is git. Monkeypatching `subprocess.run` would hand the
    code str objects and never run the stdlib's decoding at all, so that version
    passes identically with the fix ablated (tests/test_install.py:1996 documents
    the same trap).

    Ablation: delete the `except UnicodeDecodeError` arm in `_run_git` and this
    fails with the raw UnicodeDecodeError."""
    repo = project.project
    # POSIX filenames are arbitrary bytes, so build the path as bytes — a str path
    # would have to carry the byte as a surrogate and re-encode on the way out.
    with open(os.fsencode(repo) + b"/weird-\xff-name.txt", "wb") as fh:
        fh.write(b"content\n")

    with pytest.raises(verify.GitError, match="git status returned undecodable output"):
        verify.dirty_paths(repo)

    # Why only the `-z` (and raw-diff) sites were ever exposed: plain porcelain
    # C-quotes the same path down to ASCII. This pins git's `core.quotePath`
    # default, not our fix — adding `-z` to one of the safe callers would
    # reintroduce the fault silently, and this is what would notice.
    rc, out = verify._git(repo, "status", "--porcelain")
    assert rc == 0 and r"weird-\377-name.txt" in out


def test_git_bytes_returns_bytes_and_reads_rc_as_an_answer(project):
    """`git_bytes` hands back the CompletedProcess whatever the rc, with stdout as
    raw bytes. Both halves are load-bearing for the bytes-mode callers: `git config
    --get` of an unset key exits 1 and that non-zero rc *is* the reply (it is what
    tells the git-add shield to enable the extension), so a chokepoint that raised
    on it could not serve them; and bytes are what let a path invalid in the locale
    codec through to an `os.fsdecode` at the point of use.

    Ablation: drop `binary=True` from `git_bytes` and the bytes assertions fail
    against str."""
    unset = verify.git_bytes(project.project, "config", "--get", "bmadloop.definitelyunset")
    assert unset.returncode == 1  # an answer, not a fault — and not raised
    assert unset.stdout == b""

    answered = verify.git_bytes(project.project, "rev-parse", "--abbrev-ref", "HEAD")
    assert answered.returncode == 0
    assert answered.stdout.strip() == b"main"  # bytes, not str


def test_git_bytes_inherits_locale_pin_and_timeout(project, monkeypatch):
    """What standing inside the chokepoint buys the bytes callers, asserted rather
    than assumed: the LC_ALL=C pin (#236) and the engine-set `limits.git_timeout_s`
    bound (#156) reach subprocess.run unchanged, with text mode off."""
    seen: dict[str, object] = {}
    real_run = subprocess.run

    def spying_run(cmd, **kwargs):
        seen.update(kwargs)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", spying_run)
    verify.configure_git_timeout(9)
    try:
        verify.git_bytes(project.project, "rev-parse", "HEAD")
    finally:
        verify.configure_git_timeout(verify.GIT_TIMEOUT_S)

    assert not seen["text"]
    assert seen["timeout"] == 9
    assert seen["env"]["LC_ALL"] == "C"


def test_git_bytes_timeout_still_becomes_git_error(project, monkeypatch):
    """Bytes mode skips the decode, not the taxonomy: a timeout has no return code
    to hand back, so it still raises rather than becoming a CompletedProcess.

    Ablation: delete the `except subprocess.TimeoutExpired` arm and this fails with
    the raw TimeoutExpired."""
    monkeypatch.setattr(verify.subprocess, "run", _timing_out_run)
    with pytest.raises(verify.GitError, match=r"git config timed out after \d+s"):
        verify.git_bytes(project.project, "config", "--get", "core.excludesFile")


def test_git_timeout_carries_its_own_type(project, monkeypatch):
    """A hung git raises `GitTimeoutError` — a `GitError` like every other fault, so
    no existing guard changes, and a distinct type so the one caller that is about
    to spawn ANOTHER git can tell "git answered non-zero" (the next command answers
    just as fast) from "git does not return" (the next command pays the whole
    deadline again). `cli.cmd_validate` is that caller; the class is the only thing
    that separates the two, since both arrive as a bare `GitError` message today.

    Both halves are asserted deliberately: the subclass relation is what keeps the
    taxonomy backward compatible, and losing it would silently break every
    `except GitError` guard in the tree.

    Ablation: raise a bare `GitError` from `_run_git`'s `TimeoutExpired` arm and the
    type assertion fails while the `isinstance(..., GitError)` one stays green."""
    monkeypatch.setattr(verify.subprocess, "run", _timing_out_run)
    with pytest.raises(verify.GitTimeoutError, match=r"git config timed out after \d+s") as excinfo:
        verify.git_bytes(project.project, "config", "--get", "core.excludesFile")
    assert isinstance(excinfo.value, verify.GitError)


def test_git_bytes_spawn_oserror_still_becomes_git_spawn_error(project, monkeypatch):
    """Same for a spawn-level OSError — GitSpawnError, errno still reachable.

    Ablation: delete the `except OSError` arm and this fails with the raw OSError."""
    exc = OSError(24, "Too many open files")

    def failing_run(cmd, **kwargs):
        raise exc

    monkeypatch.setattr(verify.subprocess, "run", failing_run)
    with pytest.raises(verify.GitSpawnError, match="git config failed to spawn") as excinfo:
        verify.git_bytes(project.project, "config", "--get", "core.excludesFile")
    assert excinfo.value.__cause__ is exc


@pytest.mark.parametrize(
    "fm,expected",
    [
        ({"status": "in-review"}, "in-review"),
        ({"status": "  in-review  "}, "in-review"),
        ({"status": "In-Review"}, "in-review"),
        ({"status": "DONE"}, "done"),
        ({}, ""),  # missing key
        ({"status": None}, ""),  # YAML-null (bare `status:`) reads like a missing key
        ({"status": "none"}, "none"),  # a literal token stays itself
        ({"status": 123}, "123"),
    ],
)
def test_status_of_normalizes(fm, expected):
    assert verify.status_of(fm) == expected


def test_verify_dev_happy(project):
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert out.ok
    assert task.spec_file == str(sp)


def test_verify_dev_spawn_fault_escalates(project, monkeypatch):
    """#343 acceptance, escalate class: with the OSError injected at
    `subprocess.run` itself, the shared change-gate's `except GitError` guard
    catches the translated GitSpawnError and escalates (CRITICAL, not
    retryable) instead of crashing. Baseline canonicalization now performs
    fail-closed Git reads first, so the injection targets the proof-of-work diff
    explicitly.

    Ablation target: delete the `except OSError` arm in `verify._run_git` and
    this fails with the raw OSError."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")

    real_run = verify.subprocess.run

    def cannot_spawn_diff(cmd, **kwargs):
        if cmd[3] == "diff" and "--quiet" in cmd:
            raise OSError(12, "Cannot allocate memory")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", cannot_spawn_diff)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL"
    assert "failed to spawn" in out.reason


@pytest.mark.parametrize("subcommand", ["rev-parse", "cat-file"])
def test_verify_dev_canonical_baseline_spawn_fault_escalates(project, monkeypatch, subcommand):
    """Baseline canonicalization is a validation boundary, not a best-effort
    ancestry probe. A machine fault while resolving or typing the claimed object
    must escalate instead of masquerading as a retryable baseline mismatch.

    Ablation: catch ``GitError`` in ``_canonical_commit_oid`` and return ``None``;
    both parameters become retryable mismatches and fail the severity assertions.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")

    real_run = verify.subprocess.run
    fault_args = (
        ["rev-parse", f"--disambiguate={task.baseline_commit}"]
        if subcommand == "rev-parse"
        else ["cat-file", "-t", task.baseline_commit]
    )

    def cannot_spawn_canonicalization(cmd, **kwargs):
        if cmd[3:] == fault_args:
            raise OSError(12, "Cannot allocate memory")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", cannot_spawn_canonicalization)
    out = verify.verify_dev(task, project, dev_result(sp))

    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL"
    assert f"git {subcommand} failed to spawn" in out.reason


def test_verify_dev_status_is_case_insensitive(project):
    # A hand-edited spec with a stray-cased status must still pass the gate —
    # the spec template emits lowercase, but casing must never decide it.
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "In-Review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert out.ok


def test_verify_dev_missing_spec_file_claim(project):
    task = make_task(project)
    out = verify.verify_dev(task, project, {})
    assert not out.ok and out.retryable and "missing spec_file" in out.reason


_NON_MAPPING_DOCUMENTS = [["nope"], "escalations", 7]


@pytest.mark.parametrize("document", _NON_MAPPING_DOCUMENTS)
def test_verify_dev_refuses_a_non_mapping_document_as_a_missing_claim(project, document):
    """DW-206. These three gates are where the CHANGELOG locates the legible
    refusal for a non-mapping result document, and they are reachable WITHOUT
    passing `_run_session`'s guard: `Engine._resumable_session` rebuilds a
    `SessionResult` straight from `record.result_json` behind an `is not None`
    check alone, so a document rehydrated by `SessionRecord.from_dict` (which
    does no shape check) arrives here directly on the resume path.

    A non-mapping claims no `spec_file`, so it refuses exactly as an empty
    document does — retryable, not an escalation and not a raise.

    ABLATION: revert this gate to `(result_json or {}).get(...)` and every row
    raises `AttributeError` instead of reddening."""
    task = make_task(project)
    out = verify.verify_dev(task, project, document)
    assert not out.ok and out.retryable and "missing spec_file" in out.reason


@pytest.mark.parametrize("document", _NON_MAPPING_DOCUMENTS)
def test_verify_dev_bundle_refuses_a_non_mapping_document_as_a_missing_claim(project, document):
    """The bundle twin of the row above — same gate, same refusal, and the lane a
    sweep bundle's dev leg actually verifies through."""
    task = make_bundle_task(project)
    out = verify.verify_dev_bundle(task, project, document)
    assert not out.ok and out.retryable and "missing spec_file" in out.reason


@pytest.mark.parametrize("document", _NON_MAPPING_DOCUMENTS)
def test_verify_dev_stories_refuses_a_non_mapping_document_at_the_plan_halt_marker(
    project, document
):
    """The stories twin, which refuses on a DIFFERENT gate and so is worth its own
    row: `verify_dev_stories` resolves the spec deterministically by id rather
    than trusting a claimed `spec_file`, so its only read of the document is the
    `plan_halt` marker cross-check. A non-mapping carries no marker, so a
    plan-halt leg refuses there — the same channel a died-mid-flight
    `ready-for-dev` takes, which is exactly what that gate exists to catch."""
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "user-auth", "ready-for-dev", task.baseline_commit)

    out = verify.verify_dev_stories(
        task, project, document, spec_folder=spec_folder, review_enabled=False, plan_halt=True
    )

    assert not out.ok and out.retryable and "no plan_halt marker" in out.reason


def test_verify_dev_spec_does_not_exist(project):
    task = make_task(project)
    out = verify.verify_dev(task, project, dev_result(project.project / "ghost.md"))
    assert not out.ok and "does not exist" in out.reason


def test_verify_dev_wrong_status(project):
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "draft", task.baseline_commit)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "expected 'in-review'" in out.reason


def test_verify_dev_wrong_workflow(project):
    # A result.json that exists and points at a real spec but reports the wrong
    # workflow means the wrong skill produced it — reject as retryable.
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    rj = {"workflow": "quick-dev", "spec_file": str(sp)}
    out = verify.verify_dev(task, project, rj)
    assert not out.ok and out.retryable and "auto-dev" in out.reason


def test_verify_dev_review_disabled_expects_done(project):
    write_sprint(project, {"1-1-a": "done"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False)
    assert out.ok
    # the in-review handoff status is now rejected
    write_spec(sp, "in-review", task.baseline_commit)
    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False)
    assert not out.ok and "expected 'done'" in out.reason


# ------------------------------------------- awaiting-operator pair (#335)


def _park(project, *, sprint="awaiting-operator", actions=("publish the TXT record",)):
    """A dev session that finished its agent-doable work and parked the rest."""
    write_sprint(project, {"1-1-a": sprint})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "awaiting-operator", task.baseline_commit, operator_actions=list(actions))
    (project.project / "src.txt").write_text("changed\n")
    return task, sp


def test_verify_dev_accepts_the_park_pair(project):
    """The third accepted pair, selected by the OBSERVED spec status: the skill
    decides whether it parked, and the gate then holds it to the matching board
    state. `review_enabled` is irrelevant here — a park short-circuits both the
    in-review handoff and the straight-to-done finish."""
    task, sp = _park(project)

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False, operator_park=True)

    assert out.ok
    assert task.spec_file == str(sp)


def test_verify_dev_park_needs_the_matching_board(project):
    """Pair, not either half: a parked spec over a board the orchestrator never
    advanced is a sync that did not land, and committing on the spec's word alone
    would leave `bmad-loop confirm` advancing a board that never reached the
    token."""
    task, sp = _park(project, sprint="in-progress")

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False, operator_park=True)

    assert not out.ok and out.retryable
    assert "expected 'awaiting-operator'" in out.reason


@pytest.mark.parametrize(
    "actions, why",
    [
        ([], "an empty list declares nothing"),
        (["", "   "], "blanks are not actions"),
        ("buy the domain", "a bare string is the wrong container"),
    ],
)
def test_verify_dev_park_without_usable_actions_retries_fixable(project, actions, why):
    """A park is DEFINED by owing at least one action, so a spec at the status
    with nothing readable under `operator_actions:` is refused — confirming it
    later would be a human acknowledging a blank.

    `fixable=True` is the load-bearing half: the tree is real work and the defect
    is one frontmatter block, so the reason goes to a repair session as feedback
    instead of throwing the attempt away. This is the ablation detector for the
    non-empty gate — delete it and the malformed park verifies green."""
    write_sprint(project, {"1-1-a": "awaiting-operator"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "awaiting-operator", task.baseline_commit, operator_actions=actions)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False, operator_park=True)

    assert not out.ok and out.retryable, why
    assert out.fixable is True
    assert "operator_actions" in out.reason and "YAML list of strings" in out.reason


def test_verify_dev_park_unknown_when_the_policy_is_off(project):
    """`[operator] enabled = false` does not make the token mean something else —
    it makes it mean nothing. The ordinary status gate then rejects it, and the
    session is retried with that mismatch as feedback rather than committing."""
    task, sp = _park(project)

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False)

    assert not out.ok and out.retryable
    assert "'awaiting-operator'" in out.reason and "expected 'done'" in out.reason


def _residue_free(project, *, status, sprint, baseline: str | _Omit | None = None):
    """A dev attempt whose ONLY residue is the spec and the sprint board — the two
    paths proof-of-work already excludes.

    Deliberately does NOT write `src.txt` the way `_park` does: that one line is
    what gives every other park row a non-empty proof diff, which is why none of
    them can see #676.

    What the park row and its control share is the SET OF PATHS touched — exactly
    the spec and the board, and nothing else — not the bytes in them, which differ
    by the two status tokens `status`/`sprint` select. The set is what
    proof-of-work keys on, so it is the property that makes the control a control:
    both trees are residue-free by the gate's own measure, and only the terminal
    differs.

    `operator_actions:` is written on the park terminal ONLY, because that is the
    only status the product ever emits it on: `devcontract.synthesize_result`
    folds the field from `status == AWAITING_OPERATOR`, and its comment gives the
    reason — carrying it on another terminal would let a story register
    obligations the verify gates never held it to. The park call sites pass
    `verify.AWAITING_OPERATOR` rather than the bare literal so they move with the
    branch above on a rename: were the two to drift, this helper would quietly stop
    writing the field and every park row would fail on "declares no usable
    operator_actions" instead of on the thing it tests.

    `baseline` has three meanings, and the third is not a special case of the
    second. ``None`` (the default) claims the task's own recorded baseline — the
    matching pair every ordinary row wants. A STRING overrides what the spec
    claims, for the row that probes the baseline-match gate. ``OMIT`` writes no
    `baseline_revision` key at all, which is the only way to reach the
    proof-of-work probe with a baseline git cannot resolve: with a claim present
    the baseline-match gate refuses first and the probe is never asked, so the
    git-refusal rows would pass for the wrong reason. That third meaning rides on
    ``OMIT`` being truthy in the `baseline or task.baseline_commit` expression
    below — deliberate, but load-bearing, so do not "simplify" that expression to
    an ``is None`` test without giving ``OMIT`` its own branch."""
    write_sprint(project, {"1-1-a": sprint})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(
        sp,
        status,
        baseline or task.baseline_commit,
        operator_actions=(
            ["publish the TXT record"] if status == verify.AWAITING_OPERATOR else None
        ),
    )
    return task, sp


@pytest.mark.parametrize("review_enabled", [False, True])
def test_verify_dev_park_with_no_code_residue_passes(project, review_enabled):
    """A park may legitimately have produced no code — the story's remaining work
    is a human's, and the session's whole output can be the spec's own park
    declaration plus the board sync. Both are excluded from proof-of-work, so the
    gate used to read a correct park as "no changes", retry it, and roll the park
    commit back (#676). The parked leg now skips proof-of-work outright.

    Parametrized over `review_enabled` because every other park row in this file
    passes `False`, and the skip is now the only thing standing between a park and
    this gate. A park short-circuits both terminals — the pair demanded is
    (awaiting-operator, awaiting-operator) either way — so the flag must not reach
    the outcome, and the `True` leg is what would catch a future edit that let it.

    `park_asserted=True` is the current session's independent marker assertion.
    Without it this row fails on proof-of-work — exactly what the strict-value
    sibling asserts.
    `park_zero_diff` is the accepted skip's record: the tree really was residue-free,
    and the outcome says so instead of the skip passing silently (DW-6)."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=review_enabled,
        operator_park=True,
    )

    assert out.ok
    assert task.spec_file == str(sp)
    assert out.park_proof_skipped is True and out.park_zero_diff is True


@pytest.mark.parametrize("park_asserted", [False, True])
@pytest.mark.parametrize("operator_park", [False, True])
@pytest.mark.parametrize(
    "status, sprint, review_enabled",
    [("in-review", "review", True), ("done", "done", False)],
)
def test_verify_dev_residue_free_non_park_still_fails_proof_of_work(
    project, status, sprint, review_enabled, operator_park, park_asserted
):
    """The control for the row above, and the reason that row proves anything: the
    SAME residue-free tree at an ordinary terminal must still be refused. Without
    this, the park row would pass for any tree that merely happened not to be
    empty, and the skip could have widened past `parked` unnoticed.

    Both non-park terminals are covered, not just `in-review`: the skip is spelled
    `None if parked else engine_written`, and a widening that reached the
    review-disabled `done` leg instead would redden nothing if this row only ever
    ran the handoff terminal.

    `operator_park` is parametrized because it is the ONE input that separates the
    two halves of `parked = operator_park and status_of(fm) == AWAITING_OPERATOR`,
    and the `True` leg is the only thing in this file pinning the skip's SCOPE. Its
    absence was a real hole: rewriting the skip as `None if operator_park` — the
    policy flag alone, ignoring the observed status — left every row in this file
    green, and reddened only incidental `write_src=False` rows over in
    `test_engine.py` that are about harvest, not about park. A run with parking
    enabled but a session that finished ordinarily must still owe a diff.

    `park_asserted` is parametrized for the identical reason, one selector later:
    the assertion alone must not widen the waiver past an observed park. Neither
    half selects the skip on its own.

    Ablation: delete the `if extra_exclude is not None and task.baseline_commit:`
    proof-of-work block in `_verify_shared_gates` and all four rows fail on
    `assert not out.ok` — the residue-free tree then verifies clean at every
    terminal, which is the #676 behavior generalized past the park."""
    task, sp = _residue_free(project, status=status, sprint=sprint)

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=park_asserted),
        review_enabled=review_enabled,
        operator_park=operator_park,
    )

    assert not out.ok and out.retryable
    assert out.reason == "no changes in worktree since baseline commit"
    # neither half of the record: no gate was waived, so there is nothing observed
    assert out.park_proof_skipped is False and out.park_zero_diff is None


@pytest.mark.parametrize(
    "park_asserted",
    [OMIT, False, None, 0, 1, "true"],
    ids=["missing", "false", "null", "zero", "one", "truthy-string"],
)
def test_verify_dev_unasserted_park_with_no_residue_owes_proof_of_work(project, park_asserted):
    """DW-1, and the reason the row above needs its new argument: the skip used to
    be selected entirely by state a fresh session can INHERIT — the policy flag
    plus the spec's own status. A spec an earlier attempt left at
    `awaiting-operator` still reads `awaiting-operator` to a session that did
    nothing at all, so a re-drive over it selected #676's relaxation and verified
    green on someone else's park declaration.

    Missing, false, null, numeric, and truthy-string assertions are all held to
    proof-of-work like every other terminal, and this tree has none to show. The
    ordinary proof-of-work message proves the assertion gates only the waiver.

    Ablation: rewrite the selector as `skip_proof = parked` and every row fails on
    `assert not out.ok` while the asserted twin stays green."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=park_asserted),
        review_enabled=False,
        operator_park=True,
    )

    assert not out.ok and out.retryable
    assert out.reason == "no changes in worktree since baseline commit"
    # no gate was waived here, so neither field carries anything — and the pair is
    # asserted in both directions, because `park_zero_diff is None` alone is also
    # what a WAIVED gate whose probe faulted looks like
    assert out.park_proof_skipped is False and out.park_zero_diff is None


def test_verify_dev_ineligible_park_with_a_real_diff_still_passes(project):
    """The bound on DW-1: ineligibility gates the proof-of-work SKIP, never the
    park itself. An inherited park that carried real work satisfies proof-of-work
    on its own and passes — status pair, actions list, workflow tag, baseline match
    and sprint pair all still select on the OBSERVED status exactly as before.

    This is the row that catches making `park_asserted` select the park's status
    pair as well (rather than only the skip), which turns a
    legitimate repair-then-park into a status mismatch, and refuses work that was
    actually done. `park_zero_diff` stays None because no skip fired — a passing
    park is not automatically a recorded one."""
    task, sp = _park(project)

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp),
        review_enabled=False,
        operator_park=True,
    )

    assert out.ok
    assert task.spec_file == str(sp)
    # a PASSING park that owed and produced its diff: no waiver, nothing observed
    assert out.park_proof_skipped is False and out.park_zero_diff is None


def test_verify_dev_elected_park_with_code_residue_records_a_non_zero_diff(project):
    """DW-6's discriminator, and the half a zero-diff-only record could never
    prove: the skip fires for EVERY elected park, including one that wrote real
    code, and the record has to tell the two apart. `_park` writes `src.txt`, so
    the waived gate would have passed — and the observation says so.

    Ablation: make the observation arm return a constant `True` and this row fails
    while `test_verify_dev_park_with_no_code_residue_passes` stays green, because
    that one cannot distinguish a real probe from a hardcoded answer."""
    task, sp = _park(project)

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
    )

    assert out.ok
    assert out.park_proof_skipped is True and out.park_zero_diff is False


def test_verify_dev_park_zero_diff_observation_degrades_to_unknown(project, monkeypatch):
    """The observation must never change an outcome. The proof-of-work probe can
    raise `GitError` (timeout, spawn or decode fault), and on the gated legs that
    escalates the attempt — here the same fault has to leave the park accepted and
    the answer honestly unknown.

    Load-bearing because a fault swallowed at the wrong level would be recorded as
    a confident answer about a question git never answered, which is worse than no
    record at all.

    This is the row that separates the two reasons `park_zero_diff` can be `None`:
    the probe could not answer, versus no gate was ever waived. They are different
    facts and they live on different fields — `park_proof_skipped` stays True here.
    Collapsing them would make this park look like an ordinary leg and drop its
    journal record, which is the exact silence DW-6 exists to end.

    The patch target is `_changes_since`, the tri-state body BOTH proof arms share
    (`has_changes_since` is its fail-open collapse and no longer what the gate
    calls) — patching the wrapper would leave the probe untouched and this row
    would pass for no reason at all.

    Ablation: drop the `except GitError` in the observation arm and this fails with
    the GitError propagating out of `verify_dev`, turning a bookkeeping probe into
    a failed attempt."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )

    def boom(*_a, **_kw):
        raise verify.GitError("git diff exploded")

    monkeypatch.setattr(verify, "_changes_since", boom)

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
    )

    assert out.ok
    assert task.spec_file == str(sp)
    assert out.park_zero_diff is None
    # the gate WAS waived — unknown is not the same fact as "no waiver"
    assert out.park_proof_skipped is True


def test_verify_dev_park_zero_diff_is_unknown_when_git_refuses_the_probe(project):
    """The THIRD cause of `zero_diff: null`, and the one that used to be recorded
    as a confident answer: git refusing the diff outright.

    `git diff --quiet` reports rc 0 for "no differences" and rc 1 for
    "differences"; anything else — rc 128 for a baseline it cannot resolve — is the
    command failing rather than answering. The gate that this observation stands in
    for reads every non-zero rc as "there are changes", which is right for a gate
    (uncertainty must keep the stricter path) and wrong for a record: it filed "the
    waived gate would have found changes" about a question git never answered, and
    nothing downstream ever re-asks.

    No monkeypatch: the refusal is REAL, produced the way production produces one —
    a recorded baseline that does not resolve in this repository, with the spec
    carrying no `baseline_revision` claim so the baseline-match gate has nothing to
    compare and the attempt reaches the probe. rc 128 is asserted directly first, so
    a future git that answered differently would fail here rather than silently
    turning this row into a duplicate of its `GitError` sibling.

    Two ablations, both measured, and they fail this row to DIFFERENT values —
    which is the point, because only one of them is the defect that shipped. Point
    `proof_of_work_probe` back at `has_changes_since` (the pre-fix spelling, where
    the wrapper folds the refusal into its fail-open) and this fails with
    `park_zero_diff is False`: the record asserting the gate would have found
    changes. Collapse the observation arm's mapping to `not observed` instead and
    it fails with `True`, because `not None` is True — a different wrong answer
    from a different place, and the reason the arm maps the unknown explicitly
    rather than negating it."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR, baseline=OMIT
    )
    task.baseline_commit = "0" * 40
    rc, _ = verify._git(project.repo_root, "diff", "--quiet", task.baseline_commit, "--", ".")
    assert rc == 128, "the premise: git REFUSES this baseline rather than answering"

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
    )

    assert out.ok
    # the waiver is recorded; only the observation is honestly unknown
    assert out.park_proof_skipped is True
    assert out.park_zero_diff is None


def test_verify_dev_proof_of_work_gate_still_fails_open_on_a_refused_probe(project):
    """The control for the row above, and the reason it can be trusted to have
    changed only the record: the GATE's reading of the identical refusal is
    unchanged. An ordinary terminal on a residue-free tree whose baseline git will
    not resolve still PASSES proof-of-work, because uncertainty at a gate keeps the
    stricter path — the same answer the arm gave when it called `has_changes_since`
    and let that function collapse the refusal.

    Without this row the tri-state could have been introduced by narrowing the gate
    too (refusing on `None`), which would turn every unresolvable baseline into a
    burned attempt, and only this residue-free tree — where the refusal is the ONLY
    thing standing between the attempt and a "no changes" retry — can tell the two
    spellings apart."""
    task, sp = _residue_free(project, status="done", sprint="done", baseline=OMIT)
    task.baseline_commit = "0" * 40

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False)

    assert out.ok
    assert out.park_proof_skipped is False and out.park_zero_diff is None


def test_verify_dev_proof_gate_fails_open_on_untracked_enumeration_fault(project, monkeypatch):
    """A clean tracked diff followed by a failed untracked enumeration is an
    unanswerable proof, not an escalation. The ordinary gate keeps its established
    fail-open policy and accepts the attempt.

    Ablation: delete `_changes_since`'s `except GitError: return None` and this
    changes from a passing outcome to a raised/escalated Git fault.
    """
    task, sp = _residue_free(project, status="done", sprint="done")

    def boom(_repo):
        raise verify.GitError("untracked enumeration failed")

    monkeypatch.setattr(verify, "untracked_files", boom)

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False)

    assert out.ok
    assert out.park_proof_skipped is False and out.park_zero_diff is None


def test_verify_dev_park_zero_diff_is_unknown_without_a_recorded_baseline(project):
    """The SECOND documented cause of `zero_diff: null`, and the one a reader is
    likeliest to mistake for the first: not a git fault, but an attempt carrying
    no `baseline_commit` at all. The shared gate runs neither proof arm without
    one, so there is nothing to measure from and the observation never happens —
    yet the waiver did, and the record still has to say so.

    All three causes are named in `verify_dev`'s docstring and in `VerifyOutcome`'s
    field comment; the sibling rows cover the `GitError`
    and the git refusal, and this one covers the missing baseline, so no claim
    rests on prose.

    Ablation, measured rather than assumed, and the measurement changed when the
    refusal fix landed: dropping `and task.baseline_commit` from the observation
    arm's guard ALONE now leaves this row green, because the probe then runs
    against an empty baseline, git REFUSES it, and `_changes_since` reports that
    refusal as the same `None` the guard was suppressing. That convergence is the
    point of the refusal fix, not a hole — the guard is now a spared git spawn
    rather than the only thing standing between this attempt and a confident
    answer. What does redden the row is the pre-fix PAIR: drop the guard and
    collapse the arm's unknown mapping to `not observed`, and an attempt with
    nothing to measure is filed `zero_diff: true`."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )
    # the spec keeps its real `baseline_revision` claim; what is missing is the
    # ORCHESTRATOR's recorded baseline, which is what both proof arms measure from
    task.baseline_commit = ""

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
    )

    assert out.ok
    # the gate was waived and is recorded as such; only the observation is unknown
    assert out.park_proof_skipped is True
    assert out.park_zero_diff is None


def test_verify_dev_park_zero_diff_excludes_the_orchestrators_own_writes(project):
    """The observation must exclude exactly what the waived gate would have, and
    this is the misattribution most likely to be audited: the orchestrator appends
    a harvested deferral to the ledger DURING the attempt, so a park whose session
    wrote nothing still leaves that file changed. Counted, the record would read
    `zero_diff: false` — "the waived gate would have found changes" — about a diff
    the orchestrator itself produced, and an audit of which parks got in without
    proving work would quietly exonerate exactly the wrong ones.

    `engine_written` is what `Engine._harvest_gate_exclude` supplies for this, and
    on the waived leg it is routed to `observe_skipped_proof` rather than
    `extra_exclude` — same tuple, no gate.

    Ablation: drop `+ mode_exclude` from `proof_of_work_probe`'s exclusion (or
    stop passing `observe_skipped_proof` at the call site) and this fails with
    `park_zero_diff is False`, while every other park row stays green — they have
    no orchestrator residue to misattribute."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )
    (project.repo_root / "ledger.md").write_text("- DW-9 harvested by the orchestrator\n")

    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
        engine_written=("ledger.md",),
    )

    assert out.ok
    assert out.park_proof_skipped is True
    # the ONLY residue is the orchestrator's own write, so the park really is
    # zero-diff and the record has to say so
    assert out.park_zero_diff is True


def test_verify_dev_park_still_faces_the_workflow_tag_gate(project):
    """Proof-of-work is the ONLY gate the park leg skips. The tree is residue-free,
    so nothing else can account for a refusal here — with the skip in place, a
    foreign `workflow` is the only thing left to refuse on, and it must.

    This is the gate the park-leg docstrings promise "still runs" and that no row
    asserted: every other park row hands in a well-formed `dev_result(sp)`, so
    deleting the whole shared-gate block on the parked leg left the suite green.

    Ablation: delete the `if workflow != DEV_WORKFLOW:` refusal at the top of
    `_verify_shared_gates` and this fails on `assert not out.ok`. With
    proof-of-work already skipped for the park, that gate is the only thing left
    to refuse the foreign tag, so the outcome goes straight to ok."""
    task, sp = _residue_free(
        project, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )
    rj = {"workflow": "quick-dev", "spec_file": str(sp), "park_asserted": True}

    # park_asserted=True so the skip really is in place: without it proof-of-work
    # would also refuse this tree and the row would pass for a compound reason.
    out = verify.verify_dev(task, project, rj, review_enabled=False, operator_park=True)

    assert not out.ok and out.retryable
    assert "auto-dev" in out.reason


def test_verify_dev_park_still_faces_the_baseline_match_gate(project):
    """The sibling of the row above, and the more load-bearing half: proof-of-work
    was the park's last diff-based tie to the attempt, so baseline-match is now
    what remains binding a park to the attempt the orchestrator actually launched.
    A residue-free park claiming a baseline the orchestrator never recorded must
    still be refused.

    Ablation: delete the `if task.baseline_commit and claimed_baseline not in
    ("", "NO_VCS"):` block in `_verify_shared_gates` and this fails on
    `assert not out.ok`. Ablate that whole block, NOT the inner `canonical_claimed
    is None` early return on its own: the arms below it consume
    `canonical_claimed`, so the narrower cut sends `None` on into
    `commit_reachable_above_baseline` and reddens this row on a subprocess
    `TypeError` instead — an ablation grading itself rather than the gate."""
    task, sp = _residue_free(
        project,
        status=verify.AWAITING_OPERATOR,
        sprint=verify.AWAITING_OPERATOR,
        baseline="deadbeef" * 5,
    )

    # Same reason as the workflow-tag row above: with park_asserted left False the
    # tree would also owe proof-of-work, and baseline-match would stop being the
    # only thing that could refuse here.
    out = verify.verify_dev(
        task,
        project,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
    )

    assert not out.ok and out.retryable
    assert "does not match" in out.reason


def test_verify_review_accepts_the_park_pair(project):
    """The gate the park path runs before committing: at THIS gate parked work
    clears the same deterministic checks `done` work clears. Scoped on purpose —
    a `done` story additionally clears proof-of-work at the dev gate, which a park
    no longer does (#676)."""
    task, sp = _park(project)
    task.spec_file = str(sp)

    out = verify.verify_review(task, project, Policy(), operator_park=True)

    assert out.ok


def test_verify_review_park_refused_without_the_engine_flag(project):
    """The flag is the SAME one `verify_dev` takes, not a second reading of
    `policy.operator.enabled`, so the two gates cannot disagree about whether
    this run parks — `Engine._operator_park_enabled` is an override seam, and a
    mode that opts out (stories, sweep) while still reaching this gate would
    otherwise find it accepting a park the engine itself refuses to take.

    Conservative default, like `sprint_reached_done`: a caller that says nothing
    gets the pre-#335 behavior."""
    task, sp = _park(project)
    task.spec_file = str(sp)

    out = verify.verify_review(task, project, Policy())  # operator_park defaults False

    assert not out.ok and out.retryable
    assert "'awaiting-operator'" in out.reason and "expected 'done'" in out.reason


def test_verify_review_park_requires_actions(project):
    task, sp = _park(project, actions=[])
    task.spec_file = str(sp)

    out = verify.verify_review(task, project, Policy(), operator_park=True)

    assert not out.ok and out.retryable and out.fixable is True
    assert "operator_actions" in out.reason


def test_verify_review_park_board_short_is_a_plain_retry_not_a_contradiction(project):
    """The sign-off-regression arm (#334) stays scoped to the `done` pair. A board
    short of `awaiting-operator` is a stage never reached — escalating it would
    halt a run over a sync that simply has not landed."""
    task, sp = _park(project, sprint="in-progress")
    task.spec_file = str(sp)

    out = verify.verify_review(
        task, project, Policy(), sprint_reached_done=True, operator_park=True
    )

    assert not out.ok and out.retryable and out.contradiction is False
    assert out.reason == "sprint-status for 1-1-a is 'in-progress', expected 'awaiting-operator'"


def test_verify_dev_review_disabled_rejects_review_sprint(project):
    # Skip-review finalizes the sprint to 'done'; a run that left it at 'review'
    # must not slip through the sprint-status gate.
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp), review_enabled=False)
    assert not out.ok and "sprint-status" in out.reason and "expected 'done'" in out.reason


def test_verify_dev_short_hash_baseline(project):
    # Sessions sometimes write `git rev-parse --short HEAD`; an abbreviation
    # of the recorded baseline is the same commit, not a lie.
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit[:7])
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert out.ok


def test_canonical_commit_oid_accepts_full_uppercase_and_unique_abbreviation(project):
    oid = verify.rev_parse_head(project.project)

    assert verify._canonical_commit_oid(project.project, oid) == oid
    assert verify._canonical_commit_oid(project.project, oid.upper()) == oid
    assert verify._canonical_commit_oid(project.project, oid[:7]) == oid


@pytest.mark.parametrize("object_kind", ["blob", "tree", "tag"])
def test_canonical_commit_oid_refuses_non_commit_objects(project, object_kind):
    """Ablation: returning the sole disambiguated object without the
    ``cat-file -t`` direct-commit check makes every parameter fail."""
    if object_kind == "blob":
        oid = git(project.project, "hash-object", "-w", "src.txt")
    elif object_kind == "tree":
        oid = git(project.project, "rev-parse", "HEAD^{tree}")
    else:
        git(project.project, "tag", "-a", "object-tag", "-m", "tag object", "HEAD")
        oid = git(project.project, "rev-parse", "object-tag^{tag}")

    assert verify._canonical_commit_oid(project.project, oid) is None


def test_canonical_commit_oid_refuses_an_ambiguous_prefix(project):
    """Ablation: accepting the first disambiguated object instead of requiring
    ``len(objects) == 1`` makes this assertion fail."""
    prefix, oids = _write_ambiguous_commit_prefix(project.project)

    assert set(git(project.project, "rev-parse", f"--disambiguate={prefix}").splitlines()) == set(
        oids
    )
    assert verify._canonical_commit_oid(project.project, prefix) is None


def test_canonical_commit_oid_accepts_sha256_when_git_supports_it(project):
    repo = project.project / "sha256-repo"
    proc = subprocess.run(
        ["git", "init", "-q", "--object-format=sha256", str(repo)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        pytest.skip(f"Git does not support SHA-256 repositories: {proc.stderr.strip()}")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("sha256 fixture\n")
    git(repo, "add", "file.txt")
    git(repo, "commit", "-q", "-m", "sha256 commit")
    oid = verify.rev_parse_head(repo)

    assert len(oid) == 64
    assert verify._canonical_commit_oid(repo, oid[:12].upper()) == oid


def test_verify_dev_accepts_a_reachable_descendant_baseline(project):
    """A session that commits inside the unit before step-03 stamps
    `baseline_revision` makes that stamp a DESCENDANT of the baseline the
    orchestrator recorded — the shape no branch of the gate could accept, so a
    finished attempt was refused at the door. The immutable descendant is
    accepted when this checkout's HEAD reaches it and later work is proven."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "spec for 1-1-a")
    spec_commit = verify.rev_parse_head(project.project)

    # step-03 stamps "current HEAD before making any changes" — the spec commit
    write_spec(sp, "in-review", spec_commit)
    (project.project / "src.txt").write_text("changed\n")

    assert verify.is_ancestor(project.project, task.baseline_commit, spec_commit)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert out.ok


def test_verify_dev_uses_canonical_oid_after_same_named_ref_moves(project, monkeypatch):
    """Once the claim is disambiguated, later ref movement cannot retarget any
    ancestry or proof-of-work operation back onto the mutable ref name."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "descendant baseline")
    descendant = verify.rev_parse_head(project.project)
    claimed_ref = descendant[:12]
    git(project.project, "branch", claimed_ref, descendant)

    write_spec(sp, "in-review", claimed_ref)
    (project.project / "src.txt").write_text("work after the descendant\n")

    real_is_ancestor = verify.is_ancestor
    calls: list[tuple[str, str]] = []

    def move_ref_then_check(repo, ancestor, candidate):
        if not calls:
            git(repo, "branch", "-f", claimed_ref, task.baseline_commit)
        calls.append((ancestor, candidate))
        return real_is_ancestor(repo, ancestor, candidate)

    monkeypatch.setattr(verify, "is_ancestor", move_ref_then_check)
    out = verify.verify_dev(task, project, dev_result(sp))

    assert out.ok
    assert calls == [
        (task.baseline_commit, descendant),
        (descendant, descendant),
    ]
    assert git(project.project, "rev-parse", f"refs/heads/{claimed_ref}") == task.baseline_commit


def test_verify_dev_still_refuses_a_stale_ancestor_baseline(project):
    """The stale-premise case the gate exists for is untouched: an OLDER
    baseline outside a deferred-work bundle still fails.

    Ablation: force ``commit_reachable_above_baseline`` to return ``True`` and
    the attempt passes, failing the refusal assertion.
    """
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "prior.txt").write_text("work that landed first\n")
    git(project.project, "add", "prior.txt")
    git(project.project, "commit", "-q", "-m", "prior work")
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)  # baseline = the newer HEAD

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", ancestor)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_still_refuses_a_diverged_commit_baseline(project):
    """Ablation: force ``commit_reachable_above_baseline`` to return ``True``
    and this unrelated root passes, failing the refusal assertion."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    tree = git(project.project, "rev-parse", "HEAD^{tree}")
    diverged = git(project.project, "commit-tree", tree, "-m", "unrelated root")

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", diverged)
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_refuses_a_descendant_off_this_worktree(project):
    """The half that keeps the widening narrow: a commit above the baseline that
    this checkout's HEAD does not reach is outside the accepted history.

    Ablation: force ``commit_reachable_above_baseline`` to return ``True``
    (bypassing its final HEAD-ancestry call) and the refusal assertion fails.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    git(project.project, "checkout", "-q", "-b", "elsewhere")
    (project.project / "foreign.txt").write_text("another branch\n")
    git(project.project, "add", "foreign.txt")
    git(project.project, "commit", "-q", "-m", "foreign work")
    foreign = verify.rev_parse_head(project.project)
    git(project.project, "checkout", "-q", "-")

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", foreign)
    (project.project / "src.txt").write_text("changed\n")

    assert verify.is_ancestor(project.project, task.baseline_commit, foreign)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_descendant_baseline_needs_work_above_it(project):
    """Accepting a newer claim re-anchors proof-of-work onto it. Under the default
    `isolation = "none"` the unit works in the shared checkout, so a commit can
    arrive from outside the session and still be reachable from HEAD; measuring
    from the recorded baseline would let that commit satisfy proof-of-work on its
    own, passing an attempt that implemented nothing.

    Ablation: leave ``proof_baseline`` at the recorded baseline after accepting
    the descendant and this no-work attempt passes, failing the assertion.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "someone-elses-work.txt").write_text("not this session\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "a commit from outside the session")
    foreign_but_reachable = verify.rev_parse_head(project.project)

    # the spec claims it, and the session then implements NOTHING
    write_spec(sp, "in-review", foreign_but_reachable)

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok, "a session that implemented nothing passed the gate"


def test_verify_dev_descendant_baseline_refuses_untracked_only_residue(project):
    """The launch-time untracked snapshot says when residue appeared relative
    to the recorded baseline, not relative to a later claimed descendant. It
    therefore cannot prove that an untracked file was made after that claim.

    Ablation: keep ``include_untracked_proof`` true for the accepted descendant
    and the residue makes the attempt pass, failing the refusal assertion.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    task.baseline_untracked = []

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    residue = project.project / "intervening-untracked.txt"
    residue.write_text("created before the descendant claim\n")
    git(
        project.project,
        "add",
        project.sprint_status.relative_to(project.project).as_posix(),
        sp.relative_to(project.project).as_posix(),
    )
    git(project.project, "commit", "-q", "-m", "descendant baseline")
    descendant = verify.rev_parse_head(project.project)

    write_spec(sp, "in-review", descendant)
    out = verify.verify_dev(task, project, dev_result(sp))

    assert residue.is_file()
    assert not out.ok and "no changes" in out.reason


@pytest.mark.parametrize("proof_kind", ["tracked", "staged", "committed"])
def test_verify_dev_descendant_baseline_accepts_tracked_proof(project, proof_kind):
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "descendant baseline")
    descendant = verify.rev_parse_head(project.project)
    write_spec(sp, "in-review", descendant)

    if proof_kind == "tracked":
        (project.project / "src.txt").write_text("tracked modification\n")
    elif proof_kind == "staged":
        (project.project / "staged-proof.txt").write_text("staged new file\n")
        git(project.project, "add", "staged-proof.txt")
    else:
        (project.project / "src.txt").write_text("committed work\n")
        git(project.project, "add", "src.txt")
        git(project.project, "commit", "-q", "-m", "work after descendant")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert out.ok


def test_verify_dev_equal_baseline_still_accepts_new_untracked_file(project):
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    task.baseline_untracked = []
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "untracked-proof.txt").write_text("new after exact baseline\n")

    assert verify.verify_dev(task, project, dev_result(sp)).ok


def test_verify_dev_refuses_a_symbolic_baseline_revision(project):
    """A spec naming a Git revision expression instead of an immutable object id
    (`baseline_revision: HEAD`) resolves at verification time, so every ancestry
    question about it answers yes. It must not buy the relaxation.

    Ablation: restore the old lexical-hex check plus raw-ref ancestry calls and
    ``HEAD`` makes the attempt pass, failing the refusal assertion.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "spec for 1-1-a")

    write_spec(sp, "in-review", "HEAD")
    (project.project / "src.txt").write_text("changed\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


@pytest.mark.parametrize("ref_kind", ["branch", "tag"])
def test_verify_dev_refuses_an_all_hex_ref_baseline(project, ref_kind):
    """Hex spelling alone does not make a claim immutable. Git resolves an
    all-hex branch or tag when no object has that prefix, so the baseline gate
    must disambiguate the object id independently of the ref namespace.

    Ablation: restore the old ``_OBJECT_ID``-only gate and raw-ref ancestry
    calls; both parameters pass verification and fail this refusal assertion.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)

    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "reachable descendant")

    claimed_ref = "deadbeef"
    if ref_kind == "branch":
        git(project.project, "branch", claimed_ref, "HEAD")
    else:
        git(project.project, "tag", claimed_ref, "HEAD")
    assert git(project.project, "rev-parse", claimed_ref) == verify.rev_parse_head(project.project)
    assert git(project.project, "rev-parse", f"--disambiguate={claimed_ref}") == ""

    write_spec(sp, "in-review", claimed_ref)
    (project.project / "src.txt").write_text("changed after the claim\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_no_changes(project):
    # Spec claims NO_VCS baseline (skips the mismatch check); everything is
    # committed, so there are no changes since the orchestrator's baseline.
    write_sprint(project, {"1-1-a": "review"})
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", "NO_VCS")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "artifacts")
    task = make_task(project)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "no changes" in out.reason


def test_verify_dev_sprint_not_synced(project):
    write_sprint(project, {"1-1-a": "in-progress"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "sprint-status" in out.reason


def test_verify_review_happy_and_commands(project):
    write_sprint(project, {"1-1-a": "done"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)

    # The host-shell verbs, not POSIX `true`/`false`: cmd has neither, so those
    # read as a broken environment on Windows rather than pass/fail (#302).
    ok_policy = Policy(verify=VerifyPolicy(commands=(_OK,)))
    assert verify.verify_review(task, project, ok_policy).ok

    fail_policy = Policy(verify=VerifyPolicy(commands=(_OK, _FAIL)))
    out = verify.verify_review(task, project, fail_policy)
    assert not out.ok and "verify command failed" in out.reason


def test_verify_review_spec_not_done(project):
    write_sprint(project, {"1-1-a": "done"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    task.spec_file = str(sp)
    out = verify.verify_review(task, project, Policy())
    assert not out.ok and "expected 'done'" in out.reason


def test_verify_review_sprint_not_done(project):
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)
    out = verify.verify_review(task, project, Policy())
    assert not out.ok and "sprint-status" in out.reason


# ------------------------------------- review revokes the sprint sign-off (#334)


def _signoff_regression_task(project, sprint_status="in-progress"):
    """A story the orchestrator advanced to `done` whose board a review then
    wrote back, leaving the spec frontmatter at `done`."""
    write_sprint(project, {"1-1-a": sprint_status})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)
    return task


def test_verify_review_signoff_regression_escalates(project):
    """A review's board regression is a CRITICAL pause that names both sides,
    instead of a retry no later cycle can satisfy."""
    task = _signoff_regression_task(project)
    out = verify.verify_review(task, project, Policy(), sprint_reached_done=True)

    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL" and out.contradiction is True
    assert not out.fixable  # no repair session can reconcile a disagreement
    # both sides are named, plus the guide's ways out; the removed knob is not
    assert "'in-progress'" in out.reason and "'done'" in out.reason
    assert "1-1-a" in out.reason
    assert "docs/escalations-guide.md" in out.reason
    assert "retry" not in out.reason


def test_verify_review_signoff_regression_needs_the_launch_flag(project):
    """Without the caller's guarantee that the board actually reached `done`, an
    earlier status is a stage never reached — the gate must not escalate. Sweep
    and stories callers never pass the flag."""
    task = _signoff_regression_task(project)
    out = verify.verify_review(task, project, Policy())  # sprint_reached_done defaults False

    assert not out.ok and out.retryable and out.contradiction is False
    assert "sprint-status" in out.reason


@pytest.mark.parametrize(
    "board, why",
    [
        ({"1-2-b": "done"}, "story absent from the board -> story_status returns None"),
        ({"1-1-a": "needs-signoff"}, "token outside STATUS_ORDER (hand-edited board)"),
    ],
)
def test_verify_review_unrecognized_sprint_status_retries(project, board, why):
    """Conservative on every uncertainty: a status the lifecycle does not know
    cannot be *ordered* against `done`, so it is never called a regression — a
    wrong escalation halts an otherwise healthy run."""
    write_sprint(project, board)
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)

    out = verify.verify_review(task, project, Policy(), sprint_reached_done=True)

    assert not out.ok and out.retryable and out.contradiction is False, why


def test_verify_review_awaiting_operator_board_is_a_regression(project):
    """`awaiting-operator` joined STATUS_ORDER below `done`, so a review writing
    it onto a board the orchestrator had already signed off is now ORDERED, and
    therefore a deliberate regression — not the unknown token it used to be.

    This is the one behavior the vocabulary PR changes, and it is the intended
    one: a review session never legitimately writes the board, so a review that
    writes this token onto it has revoked a sign-off the same way `in-progress`
    does. The park path (`operator.on_review_demotion = "park"`, DW-383) routes a
    SPEC-declared demotion through the engine, which moves the board itself; a
    board-only write with the spec still at `done` — this case — still escalates
    under both modes.
    """
    task = _signoff_regression_task(project, sprint_status="awaiting-operator")

    out = verify.verify_review(task, project, Policy(), sprint_reached_done=True)

    assert not out.ok and not out.retryable
    assert out.contradiction is True and out.severity == "CRITICAL"
    assert "'awaiting-operator'" in out.reason


# --------------------------------------------------- verify command exit codes (issue #126)


@pytest.mark.parametrize("rc", [126, 127])
def test_verify_commands_env_fault_rc_escalates(tmp_path, rc):
    """The shell's environment faults (126 = not executable, 127 = not found)
    escalate instead of retrying: a repair session cannot fix the environment,
    so they must never charge the story's attempt budget.

    Runs on both platforms: 126/127 are sh's *convention*, but the rc arm is
    checked ahead of the per-shell branch, so `cmd /c "exit 126"` classifies
    the same way — nothing about the win32 arm narrows it (issue #302)."""
    policy = Policy(verify=VerifyPolicy(commands=(f"exit {rc}",)))
    out = verify.verify_commands_outcome(policy, tmp_path)
    assert not out.ok
    assert out.severity == "CRITICAL"
    assert out.env_fault
    assert not out.retryable and not out.fixable
    assert f"rc={rc}" in out.reason


def test_verify_commands_missing_binary_is_env_fault(tmp_path):
    """Realism check on the host shell: a command no host has is an env fault on
    both — sh exits 127, cmd exits 1 and says "is not recognized" (issue #302)."""
    policy = Policy(verify=VerifyPolicy(commands=(MISSING_TOOL_CMD,)))
    out = verify.verify_commands_outcome(policy, tmp_path)
    assert out.env_fault and not out.fixable
    assert MISSING_TOOL_CMD in out.reason


# --------------------------------------------------- cmd env-fault signals (issue #302)
#
# cmd has no 126/127 convention, so the win32 arm classifies on three other
# signals. These drive verify.env_fault_reason directly with synthetic results:
# actually executing an unrunnable path on Windows would hand it to the file
# association (see #292) — an interactive picker mid-suite, not a test.

WIN32_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="cmd-specific classification")
NOT_RECOGNIZED = (
    "'ruff' is not recognized as an internal or external command,\noperable program or batch file."
)


@WIN32_ONLY
@pytest.mark.parametrize(
    "rc, tail",
    [
        (9009, ""),  # a .cmd/.bat wrapper propagating %ERRORLEVEL%
        (1, NOT_RECOGNIZED),  # cmd's own message, alone in the tail
        # The shape production actually builds: run_verify_commands concatenates
        # stdout + stderr, and cmd's message is on stderr — so a compound command
        # whose earlier half printed to stdout still puts the message last.
        (1, f"1 failed, 3 passed\n{NOT_RECOGNIZED}"),
    ],
)
def test_win32_shell_signals_are_env_faults(tmp_path, rc, tail):
    result = verify.CommandResult("ruff check", rc, tail)
    assert verify.env_fault_reason(result, tmp_path) is not None


@WIN32_ONLY
def test_win32_unresolvable_token_is_env_fault_without_the_message(tmp_path):
    """The localized-Windows path: cmd's message is not English, so the leading
    token is probed against PATH instead."""
    result = verify.CommandResult(f"{MISSING_TOOL_CMD} -q", 1, "nije prepoznat kao naredba")
    assert "not found on PATH" in (verify.env_fault_reason(result, tmp_path) or "")


@WIN32_ONLY
def test_win32_unexecutable_file_is_env_fault_despite_rc_zero(tmp_path):
    """cmd hands a file whose extension is not in PATHEXT to the file association
    and returns 0 without running it — a silent false pass, not a green verify."""
    script = tmp_path / "check.sh"
    script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    result = verify.CommandResult(f'"{script}"', 0, "")
    assert "not executable by cmd" in (verify.env_fault_reason(result, tmp_path) or "")


@WIN32_ONLY
def test_win32_file_named_after_a_builtin_is_not_a_false_fault(tmp_path):
    """cmd answers an unqualified internal name internally, before searching any
    directory, so a file that merely shares the name is never what runs. Without
    the builtin guard on the file probe this escalates at rc 0 — verify could
    then never pass in a repo that happens to carry such a file."""
    (tmp_path / "echo").write_text("not a program\n", encoding="utf-8")
    passing = verify.CommandResult("echo verifying", 0, "")
    assert verify.env_fault_reason(passing, tmp_path) is None
    failing = verify.CommandResult("echo verifying", 1, "checks failed")
    assert verify.env_fault_reason(failing, tmp_path) is None
    # The exemption is the bare name only: a qualified reference to that same file
    # is something cmd does try to run, so it must still classify.
    qualified = verify.CommandResult(str(tmp_path / "echo"), 0, "")
    assert "not executable by cmd" in (verify.env_fault_reason(qualified, tmp_path) or "")


@WIN32_ONLY
@pytest.mark.parametrize(
    "command, rc, tail",
    [
        ('if exist "x" (exit 1)', 1, ""),  # a cmd builtin: which cannot resolve it
        ("pytest -q", 1, "1 failed, 3 passed"),  # the tool exists; the tests failed
        ('pytest "unbalanced', 1, ""),  # untokenizable: probe skipped, not raised
        # Pins the window, not a production shape: cmd's message rides on stderr,
        # which is appended last, so it cannot be pushed out of the closing lines
        # by a real run — only by a command echoing the phrase itself.
        ("ruff check", 1, f"{NOT_RECOGNIZED}\n1 file reformatted"),
        ("pytest -q", 1, "Access is denied\n1 test failed"),
        ("2>nul pytest -q", 1, ""),
        ("(pytest)", 1, "1 failed"),  # grouping parens on both ends, no argument
        ("(pytest -q) && (ruff check)", 1, "1 failed"),
        ("pytest|findstr FAIL", 1, "1 failed"),  # shlex leaves the pipe attached
        ("pytest -q&&ruff check", 1, "1 failed"),
        ("& pytest -q", 1, "1 failed"),  # a leading operator is not a tool name
    ],
)
def test_win32_ordinary_failures_are_not_env_faults(tmp_path, command, rc, tail, monkeypatch):
    # Pin PATH resolution to a host that has exactly pytest and ruff: otherwise
    # every row here silently asserts this interpreter's PATH layout (a
    # `python -m pytest` from an env whose Scripts\ dir is not on PATH reports
    # "pytest not found on PATH" and fails for the wrong reason). Resolving only
    # those two keeps each row load-bearing — `(pytest)` still proves the parens
    # are stripped, `if exist` still proves the builtin allowlist.
    monkeypatch.setattr(
        verify.shutil,
        "which",
        lambda name: rf"C:\tools\{name}.exe" if name in {"pytest", "ruff"} else None,
    )
    assert verify.env_fault_reason(verify.CommandResult(command, rc, tail), tmp_path) is None


@WIN32_ONLY
def test_win32_passing_command_is_never_an_env_fault(tmp_path):
    """rc 0 classifies only via the file probe — a token that is not a file on
    disk must never escalate a green run."""
    assert verify.env_fault_reason(verify.CommandResult("pytest -q", 0, ""), tmp_path) is None


@WIN32_ONLY
@pytest.mark.parametrize(
    "command",
    [
        "%TOOLCHAIN%\\pytest.exe -q",  # cmd expands it; the literal never resolves
        "!DELAYED!\\pytest.exe -q",
    ],
)
def test_win32_expandable_token_skips_the_probe(tmp_path, command):
    """A token cmd expands before running is unprobeable: resolving the literal
    would report "not found" for a tool that is right there."""
    assert verify.env_fault_reason(verify.CommandResult(command, 1, ""), tmp_path) is None


@WIN32_ONLY
def test_win32_failing_script_in_the_run_dir_is_not_a_false_fault(tmp_path, monkeypatch):
    """cmd searches the run's own directory before PATH, so a runnable check that
    simply *fails* there keeps the fixable-retry classification — `which` would
    miss it, since it searches this process's directory instead."""
    (tmp_path / "check.cmd").write_text("@exit /b 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path.parent)
    failing = verify.CommandResult("check.cmd", 1, "checks failed")
    assert verify.env_fault_reason(failing, tmp_path) is None
    assert (
        verify.env_fault_reason(verify.CommandResult("check", 1, "checks failed"), tmp_path) is None
    )


@WIN32_ONLY
def test_win32_relative_script_under_a_foreign_cwd_is_not_a_false_fault(tmp_path, monkeypatch):
    """The run's cwd is not the process cwd under worktree isolation, so
    executability is decided by PATHEXT rather than by resolving the relative
    path against whatever directory this process happens to sit in."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check.cmd").write_text("@exit /b 0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path.parent)
    passing = verify.CommandResult("scripts\\check.cmd", 0, "")
    assert verify.env_fault_reason(passing, tmp_path) is None


@WIN32_ONLY
def test_win32_timeout_is_never_an_env_fault(tmp_path):
    """A timed-out command (rc sentinel -1) ran and hung, so it was found and
    runnable — it keeps the charged fixable-retry classification even when its
    tool happens to be unresolvable from this process."""
    timed_out = verify.CommandResult(f"{MISSING_TOOL_CMD} -q", -1, "timed out")
    assert verify.env_fault_reason(timed_out, tmp_path) is None


@pytest.mark.skipif(sys.platform == "win32", reason="win32 has its own classifier")
def test_posix_ignores_the_cmd_signals(tmp_path):
    """The cmd signals stay win32-only: on sh, 9009 is an ordinary exit code."""
    assert verify.env_fault_reason(verify.CommandResult("ruff", 9009, ""), tmp_path) is None
    assert (
        verify.env_fault_reason(verify.CommandResult("ruff", 1, NOT_RECOGNIZED), tmp_path) is None
    )


def test_env_fault_takes_precedence_over_earlier_ordinary_failure(tmp_path):
    """A mixed run must not classify by the first failure it sees: an env
    fault later in the command list still escalates — a repair session
    dispatched for the earlier rc=1 would run in the broken environment."""
    policy = Policy(verify=VerifyPolicy(commands=(_FAIL, "exit 127")))
    out = verify.verify_commands_outcome(policy, tmp_path)
    assert not out.ok
    assert out.env_fault
    assert not out.retryable and not out.fixable
    assert "rc=127" in out.reason


def test_verify_commands_rc1_stays_fixable_retry(tmp_path):
    """Ordinary failures (tests failing) keep the fixable-retry classification."""
    policy = Policy(verify=VerifyPolicy(commands=(_FAIL,)))
    out = verify.verify_commands_outcome(policy, tmp_path)
    assert not out.ok and out.fixable and out.retryable and not out.env_fault


# ---- unusable `cwd`: the spawn fault has no return code (DW-2) ----------------

_unsearchable_dir_skips = (
    pytest.mark.skipif(os.name == "nt", reason="Windows chmod only toggles the read-only flag"),
    pytest.mark.skipif(
        os.geteuid() == 0 if hasattr(os, "geteuid") else False,
        reason="root searches a 000 directory",
    ),
)


def _unusable_cwd(request, tmp_path, shape: str) -> Path:
    """One of the ``cwd`` shapes ``subprocess.run`` refuses before the target
    program starts — the reachable OSError subclasses of the spawn leg.

    Each is a real filesystem state, never a monkeypatched raise: what is being
    pinned is that the OS's own refusal is caught, and a synthetic
    ``FileNotFoundError`` would pass just as well against a handler that only
    named that one class (the narrowing this change exists to avoid).

    The 000 directory's mode is restored by a finalizer — ``tmp_path``'s own
    cleanup cannot remove a directory it may not search, and the leftover turns
    into an rm_rf warning on every later session sharing the tmp root."""
    if shape == "missing":
        return tmp_path / "nowhere"  # FileNotFoundError
    if shape == "file":
        target = tmp_path / "a-file"
        target.write_text("x\n", encoding="utf-8")
        return target  # NotADirectoryError
    if shape == "under-file":
        target = tmp_path / "a-file-2"
        target.write_text("x\n", encoding="utf-8")
        return target / "beneath"  # NotADirectoryError, one level down
    unsearchable = tmp_path / "locked"
    unsearchable.mkdir()
    request.addfinalizer(lambda: unsearchable.chmod(0o700))
    unsearchable.chmod(0o000)
    return unsearchable  # PermissionError


@pytest.mark.parametrize(
    "shape",
    [
        "missing",
        "file",
        "under-file",
        pytest.param("unsearchable", marks=_unsearchable_dir_skips),
    ],
)
def test_unusable_cwd_becomes_a_result_instead_of_an_exception(request, tmp_path, shape):
    """A `cwd` no command can run in yields a RESULT, not a raised OSError.

    Before this, `run_verify_commands`' only handler was `except
    subprocess.TimeoutExpired`, so all three shapes escaped every guard in the
    engine's verification path and ended the run as a crash (`crash.txt` +
    `state.crashed`) — over a fact that is a textbook environment problem.

    All three shapes are driven, not just the first: `except FileNotFoundError`
    would be a perfectly plausible fix and would leave two of them uncaught, so a
    single-shape row could not tell the narrow handler from the right one.

    Ablation: remove the `except OSError` arm and every parametrization fails with
    the raw OSError, not with a wrong-message assertion."""
    cwd = _unusable_cwd(request, tmp_path, shape)
    policy = Policy(verify=VerifyPolicy(commands=(_OK,)))

    (result,) = verify.run_verify_commands(policy, cwd)

    assert result.command == _OK
    assert result.spawn_error is not None
    assert str(cwd) in result.spawn_error  # the failing cwd, which is the finding
    assert result.returncode == verify.SPAWN_FAULT_RC
    assert result.returncode != -1  # NOT the timeout sentinel: no child ran at all
    assert result.output_tail  # names the exception, for the human reading it


def test_unusable_cwd_yields_one_result_per_command(tmp_path):
    """The documented "one CommandResult apiece" holds on the spawn leg too: the
    loop appends and CONTINUES rather than aborting on the first refusal.

    A caller zipping results against `policy.verify.commands` — or merely counting
    them — must not silently lose the tail of the list, and the engine journals one
    record per result, so a short list is a short audit trail.

    Ablation: `break` (or `raise`) instead of `continue` in the new arm and the
    length assertion fails at 1."""
    commands = ("first-check", "second-check", "third-check")
    policy = Policy(verify=VerifyPolicy(commands=commands))

    results = verify.run_verify_commands(policy, tmp_path / "nowhere")

    assert [r.command for r in results] == list(commands)
    assert all(r.spawn_error is not None for r in results)
    outcome = verify.verify_command_results_outcome(results, tmp_path / "nowhere")
    assert "first-check" in outcome.reason
    assert "second-check" not in outcome.reason and "third-check" not in outcome.reason


def test_embedded_nul_command_is_an_environment_fault_and_later_command_runs(tmp_path):
    """A pre-spawn ValueError is typed without shortening the result list.

    The valid second command proves the loop continues after rejecting only the
    first command. Ablation: remove ``ValueError`` from the spawn handler and the
    raw exception escapes before the second command runs.
    """
    invalid = f"{_OK}\x00ignored"
    policy = Policy(verify=VerifyPolicy(commands=(invalid, _OK)))

    results = verify.run_verify_commands(policy, tmp_path)

    assert [result.command for result in results] == [invalid, _OK]
    rejected, completed = results
    assert rejected.returncode == verify.SPAWN_FAULT_RC
    assert rejected.spawn_error is not None and "ValueError" in rejected.spawn_error
    assert "ValueError" in rejected.output_tail
    assert completed.returncode == 0 and completed.spawn_error is None
    outcome = verify.verify_command_results_outcome(results, tmp_path)
    assert not outcome.ok and outcome.env_fault
    assert not outcome.retryable and not outcome.fixable


def test_embedded_nul_cwd_yields_one_spawn_fault_per_command(tmp_path):
    """An invalid cwd rejects every spawn but still yields one typed result each."""
    cwd = Path(f"{tmp_path}\x00invalid")
    commands = (_OK, _OK)
    policy = Policy(verify=VerifyPolicy(commands=commands))

    results = verify.run_verify_commands(policy, cwd)

    assert [result.command for result in results] == list(commands)
    assert all(result.returncode == verify.SPAWN_FAULT_RC for result in results)
    assert all(result.spawn_error and "ValueError" in result.spawn_error for result in results)
    outcome = verify.verify_command_results_outcome(results, cwd)
    assert not outcome.ok and outcome.env_fault
    assert not outcome.retryable and not outcome.fixable


def test_value_error_after_process_creation_remains_fail_loud(tmp_path, monkeypatch):
    """Only subprocess creation ValueErrors belong to the spawn-fault taxonomy."""

    def broken_result_processing(_text, _max_bytes):
        raise ValueError("result processing defect")

    monkeypatch.setattr(verify, "byte_tail", broken_result_processing)
    policy = Policy(verify=VerifyPolicy(commands=(_OK,)))

    with pytest.raises(ValueError, match="result processing defect"):
        verify.run_verify_commands(policy, tmp_path)


def test_a_spawn_fault_unrelated_to_the_cwd_translates_too(tmp_path, monkeypatch):
    """The handler is `except OSError`, not three named cwd classes — and the
    record must not describe every one of them as a directory problem.

    A missing `/bin/sh`, EMFILE from a descriptor-exhausted host, ENOMEM from a
    fork that could not allocate: all reach the same arm, none is a fact about
    the working directory. The message therefore states what was OBSERVED (the
    child was not started) and names the cwd as context only, leaving the wrapped
    exception to say why.

    Injected, because a real ENOMEM cannot be provoked from a test without
    breaking the host running it. What that costs is honest: this row grades the
    message and the classification, while the sibling rows above drive the OS's
    own refusals for real.

    Ablation: restore a message hardcoding the cwd as the cause (`could not run
    in {cwd}: ...`) and the "does not blame the directory" assertion fails. That
    assertion excludes the whole phrase, not just the `" in"` spelling, because
    the whole phrase is what the production comment promises to omit — it is
    `cli._reverify` that prefixes "could not run", and any reintroduction here
    stutters it, however the rest of the sentence is worded.

    Injected at `subprocess.Popen`, which `childrun.run_child` (the one spawn
    seam verify commands reach since DW-353) calls. `childrun.subprocess` IS the
    global `subprocess` module, so the patch is process-wide, not scoped to
    `childrun`: other spawns pass through only because the fake filters on the
    `shell` keyword, which only the verify command's spawn passes."""
    real_popen = subprocess.Popen

    def out_of_memory(*args, **kwargs):
        if kwargs.get("shell"):
            raise OSError(12, "Cannot allocate memory")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(childrun.subprocess, "Popen", out_of_memory)
    policy = Policy(verify=VerifyPolicy(commands=(_OK,)))

    (result,) = verify.run_verify_commands(policy, tmp_path)

    assert result.spawn_error is not None
    assert "Cannot allocate memory" in result.spawn_error  # the real cause survives
    # the cwd is context, not a verdict: it appears, but not as the diagnosis
    assert str(tmp_path) in result.spawn_error
    assert "could not run" not in result.spawn_error

    out = verify.verify_command_results_outcome([result], tmp_path)
    assert not out.ok and out.env_fault and not out.retryable


def test_unusable_cwd_escalates_as_an_environment_fault(tmp_path):
    """Classified, the spawn fault escalates and PAUSES rather than retrying.

    Same channel as rc 126/127 and for the same reason: an unusable `cwd` is
    deterministic for a given tree, identical for every story, and unfixable by a
    repair session — which is what `env_fault=True` means. A `retryable` outcome
    would burn the attempt budget re-running the same refusal.

    The explanatory clause is asserted from BOTH directions. The rc-based leg's
    fixed "command not found / not executable" is a claim about the command, and
    on this leg no command was ever looked for — so it must be gone, not merely
    joined by better text."""
    cwd = tmp_path / "nowhere"
    policy = Policy(verify=VerifyPolicy(commands=(_OK,)))

    out = verify.verify_commands_outcome(policy, cwd)

    assert not out.ok and out.env_fault
    assert not out.retryable and not out.fixable
    assert "verify environment fault" in out.reason
    assert str(cwd) in out.reason
    assert "could not be started" in out.reason
    assert "command not found / not executable" not in out.reason
    # The exception already rides `spawn_error`, which is interpolated as the
    # environment-fault reason. Repeating `output_tail` would print it twice.
    # The type is the platform's, not a fixed name: POSIX raises
    # FileNotFoundError for a missing cwd, Windows a different OSError
    # subclass. Derive it from the same spawn so the once-only check holds
    # on both rather than pinning one platform's spelling.
    try:
        subprocess.run([sys.executable, "-c", ""], cwd=cwd, check=False)
    except OSError as exc:
        spawn_exc = type(exc).__name__
    else:  # pragma: no cover - a missing cwd is not spawnable
        pytest.fail("spawn into a missing cwd unexpectedly succeeded")
    assert out.reason.count(spawn_exc) == 1


def test_shell_rc_env_fault_does_not_assert_the_cause(tmp_path):
    """rc 127 is the shell's code for a missing command, but a command may also
    exit 127 on purpose — before `[verify] env_fault_rc` it was the operator's only
    "environment broken" escape (DW-523) — so the pause text names the convention
    instead of asserting "command not found / not executable". The `rc=127` token
    stays on the first line, and the spawn leg's clause stays off this one."""
    policy = Policy(verify=VerifyPolicy(commands=("exit 127",)))

    out = verify.verify_commands_outcome(policy, tmp_path)

    assert not out.ok and out.env_fault and out.env_fault_cause == "shell-rc"
    assert out.reason.startswith("verify environment fault (rc=127): exit 127\n")
    assert "command not found / not executable" not in out.reason
    assert "the shell exits 127 when it cannot find a command" in out.reason
    assert "may also exit with it deliberately" in out.reason
    assert "could not be started" not in out.reason


def test_declared_env_fault_rc_escalates_with_declared_wording(tmp_path):
    """A command exiting with `[verify] env_fault_rc` is an environment fault —
    pause, attempt not charged — and the text says the operator's code fired."""
    policy = Policy(verify=VerifyPolicy(commands=("exit 75",), env_fault_rc=75))

    out = verify.verify_commands_outcome(policy, tmp_path)

    assert not out.ok and out.env_fault and not out.retryable and not out.fixable
    assert out.env_fault_cause == "declared-rc"
    assert out.reason.startswith("verify environment fault (rc=75, [verify] env_fault_rc): exit 75")
    assert "exited with the configured environment-fault code" in out.reason
    assert "the shell exits 127" not in out.reason


def test_env_fault_rc_disabled_by_default_is_an_ordinary_failure(tmp_path):
    """Unset (0), the same exit is an ordinary fixable retry — the default stays
    byte-identical to the behavior before the knob existed. Ablation: classify
    with `env_fault_rc=75` hard-wired in `verify_commands_outcome` and this
    escalates instead."""
    policy = Policy(verify=VerifyPolicy(commands=("exit 75",)))

    out = verify.verify_commands_outcome(policy, tmp_path)

    assert not out.ok and out.retryable and out.fixable and not out.env_fault
    assert out.env_fault_cause == ""
    assert out.reason.startswith("verify command failed (rc=75): exit 75")


def test_declared_env_fault_rc_outranks_earlier_ordinary_failure(tmp_path):
    """Same rule as 126/127: an env fault anywhere in the pass wins over an
    earlier ordinary failure, because a repair session for the first would still
    run in the broken environment."""
    policy = Policy(verify=VerifyPolicy(commands=(_FAIL, "exit 75"), env_fault_rc=75))

    out = verify.verify_commands_outcome(policy, tmp_path)

    assert out.env_fault and out.env_fault_cause == "declared-rc"
    assert "exit 75" in out.reason.splitlines()[0]


def _marker_cmd(marker: Path) -> str:
    """A command that leaves `marker` behind when it runs, under sh and cmd."""
    return f"\"{sys.executable}\" -c \"open(r'{marker}', 'w').close()\""


def test_run_environment_probes_none_configured_spawns_nothing(tmp_path, monkeypatch):
    """The default (`probes = []`) spawns nothing and reads as healthy."""
    spawned: list[str] = []
    monkeypatch.setattr(
        verify, "_run_shell_command", lambda command, cwd, timeout: spawned.append(command)
    )

    probe = verify.run_environment_probes(Policy(), tmp_path)

    assert probe.ok and probe.results == () and probe.failed is None and probe.reason == ""
    assert spawned == []
    assert not verify.preflight_required(Policy(verify=VerifyPolicy(commands=(_OK,))))


def test_run_environment_probes_stop_at_first_failure(tmp_path):
    """Fail-fast: the probe after the first failure never spawns."""
    marker = tmp_path / "third-ran"
    policy = Policy(environment=EnvironmentPolicy(probes=(_OK, "exit 3", _marker_cmd(marker))))

    probe = verify.run_environment_probes(policy, tmp_path)

    assert not probe.ok and not probe.interrupted
    assert [r.command for r in probe.results] == [_OK, "exit 3"]
    assert probe.failed is not None and probe.failed.command == "exit 3"
    assert probe.reason == "rc=3"
    assert not marker.exists()


def test_probe_timeout_is_a_failure(tmp_path, monkeypatch):
    """A probe that hangs past `probe_timeout_s` is a failed probe, not a pass and
    not a crash; the reason names the bound. The runner is faked with its timeout
    leg (`rc=-1`, `"timed out"`) — no test sleeps toward a deadline (docs/testing.md)."""
    timeouts: list[float] = []

    def timed_out(command, cwd, timeout):
        timeouts.append(timeout)
        return verify.CommandResult(command, -1, "timed out")

    monkeypatch.setattr(verify, "_run_shell_command", timed_out)
    policy = Policy(environment=EnvironmentPolicy(probes=("hangs",), probe_timeout_s=1))

    probe = verify.run_environment_probes(policy, tmp_path)

    assert timeouts == [1]  # the probe bound reaches the runner

    assert not probe.ok and probe.failed is not None
    assert probe.failed.returncode == -1 and probe.failed.output_tail == "timed out"
    assert probe.reason == "timed out after 1s"


def test_verify_command_timeout_reaches_the_runner(tmp_path, monkeypatch):
    """`[verify] command_timeout_min` reaches the runner in seconds, once per
    command — the bound is per command, not per pass. Faked runner; no test sleeps
    toward a deadline. Ablation: hard-code 1800 in `run_verify_commands`, or drop
    the `* 60`, and a row goes red."""
    timeouts: list[float] = []

    def records(command, cwd, timeout):
        timeouts.append(timeout)
        return verify.CommandResult(command, 0, "")

    monkeypatch.setattr(verify, "_run_shell_command", records)

    verify.run_verify_commands(
        Policy(verify=VerifyPolicy(commands=("a", "b"), command_timeout_min=45)), tmp_path
    )
    assert timeouts == [2700, 2700]

    timeouts.clear()
    verify.run_verify_commands(Policy(verify=VerifyPolicy(commands=("a",))), tmp_path)
    assert timeouts == [1800]  # the default 30 minutes


def test_verify_timeout_reason_names_the_limit_neutrally(tmp_path):
    """A timed-out command's reason names the per-command limit it hit, in words
    that never point the repair agent at policy.toml — this text is written
    verbatim into its feedback, and raising the limit is the operator's call.
    The first line stays byte-identical and the failure stays an ordinary fixable
    retry.

    Ablation: key the note on `rc == -1` alone and the Hangup and spawn-error rows
    gain it; delete the note branch and the positive row loses it."""
    out = verify.verify_command_results_outcome(
        [verify.CommandResult("slow", -1, "timed out")], tmp_path, command_timeout_min=45
    )
    assert out.reason.startswith("verify command failed (rc=-1): slow\n")
    assert "timed out after 45 min (the per-command verify time limit)" in out.reason
    assert "policy.toml" not in out.reason
    assert "command_timeout_min" not in out.reason
    assert not out.ok and out.retryable and out.fixable and not out.env_fault

    # rc -1 from a signal (SIGHUP) is not the timeout leg: its own output stays
    hangup = verify.verify_command_results_outcome(
        [verify.CommandResult("x", -1, "Hangup")], tmp_path, command_timeout_min=45
    )
    assert hangup.reason == "verify command failed (rc=-1): x\nHangup"

    # a timed-out-shaped result that never spawned is not the timeout leg either
    shaped = verify.CommandResult("x", -1, "timed out", spawn_error="child not started")
    assert not verify._timed_out_leg(shaped)
    noted = verify.verify_command_results_outcome([shaped], tmp_path, command_timeout_min=45)
    assert "min (the per-command verify time limit)" not in noted.reason

    # without the keyword, today's exact text
    bare = verify.verify_command_results_outcome(
        [verify.CommandResult("slow", -1, "timed out")], tmp_path
    )
    assert bare.reason == "verify command failed (rc=-1): slow\ntimed out"


def test_review_composition_passes_the_configured_limit_to_the_reason(tmp_path, monkeypatch):
    """`verify_commands_outcome` — the review gates' composition — hands the
    configured limit to the classifier. Ablation: drop the `command_timeout_min`
    keyword there and the reason reverts to the bare tail."""
    monkeypatch.setattr(
        verify,
        "_run_shell_command",
        lambda command, cwd, timeout: verify.CommandResult(command, -1, "timed out"),
    )

    out = verify.verify_commands_outcome(
        Policy(verify=VerifyPolicy(commands=("slow",), command_timeout_min=45)), tmp_path
    )

    assert not out.ok and out.fixable
    assert "timed out after 45 min" in out.reason


def test_probe_spawn_fault_is_a_failure(tmp_path):
    """A probe that cannot even be started (unusable cwd) fails the pass."""
    policy = Policy(environment=EnvironmentPolicy(probes=(_OK,)))

    probe = verify.run_environment_probes(policy, tmp_path / "nowhere")

    assert not probe.ok and probe.failed is not None
    assert probe.failed.spawn_error is not None
    assert probe.reason.startswith("could not be started: child not started")


def test_win32_unrunnable_probe_counts_as_failure(tmp_path, monkeypatch):
    """rc 0 is not proof on win32: cmd exits 0 for a file it cannot execute
    (#302), so a probe the shell classifier calls unrunnable fails even though it
    "passed". Faked through `env_fault_reason` so the wiring is pinned on every
    platform; the cmd classifier itself is pinned by the WIN32_ONLY rows above.
    Ablation: drop the `env_fault_reason` arm from `_probe_failed` and this
    reads as healthy."""
    monkeypatch.setattr(
        verify,
        "env_fault_reason",
        lambda result, cwd, **_: "check.sh is not executable by cmd (extension not in PATHEXT)",
    )
    policy = Policy(environment=EnvironmentPolicy(probes=(_OK,)))

    probe = verify.run_environment_probes(policy, tmp_path)

    assert not probe.ok and probe.failed is not None and probe.failed.returncode == 0
    assert probe.reason == "check.sh is not executable by cmd (extension not in PATHEXT)"


# DW-526: `check_environment_probes`, the `validate --probes` runner.


def test_check_environment_probes_none_configured_spawns_nothing(tmp_path, monkeypatch):
    spawned: list[str] = []
    monkeypatch.setattr(
        verify, "_run_shell_command", lambda command, cwd, timeout: spawned.append(command)
    )

    assert verify.check_environment_probes(Policy(), tmp_path) == ()
    assert spawned == []


def test_check_environment_probes_all_pass(tmp_path):
    policy = Policy(environment=EnvironmentPolicy(probes=(_OK, _OK)))

    checks = verify.check_environment_probes(policy, tmp_path)

    assert [c.status for c in checks] == ["pass", "pass"]
    assert [c.reason for c in checks] == ["", ""]
    assert all(c.result.returncode == 0 for c in checks)


def test_check_environment_probes_is_not_fail_fast(tmp_path):
    """Every probe runs: the one after a failure still spawns. Ablation: `break`
    after a `fail` (the `run_environment_probes` shape) and the marker is absent."""
    marker = tmp_path / "second-ran"
    policy = Policy(environment=EnvironmentPolicy(probes=("exit 3", _marker_cmd(marker))))

    checks = verify.check_environment_probes(policy, tmp_path)

    assert [(c.result.command, c.status) for c in checks] == [
        ("exit 3", "fail"),
        (_marker_cmd(marker), "pass"),
    ]
    assert checks[0].reason == "rc=3" and checks[0].result.returncode == 3
    assert marker.exists()


def test_check_environment_probes_timeout(tmp_path, monkeypatch):
    """Faked with the runner's timeout leg, as `test_probe_timeout_is_a_failure`
    does; the probe bound reaches the runner and the reason names it."""
    timeouts: list[float] = []

    def timed_out(command, cwd, timeout):
        timeouts.append(timeout)
        return verify.CommandResult(command, -1, "timed out")

    monkeypatch.setattr(verify, "_run_shell_command", timed_out)
    policy = Policy(environment=EnvironmentPolicy(probes=("hangs", "also"), probe_timeout_s=2))

    checks = verify.check_environment_probes(policy, tmp_path)

    assert timeouts == [2, 2]  # not fail-fast on a timeout either
    assert [c.status for c in checks] == ["timeout", "timeout"]
    assert checks[0].reason == "timed out after 2s"


def test_check_environment_probes_spawn_fault_is_a_fail(tmp_path):
    policy = Policy(environment=EnvironmentPolicy(probes=(_OK,)))

    [check] = verify.check_environment_probes(policy, tmp_path / "nowhere")

    assert check.status == "fail" and check.result.spawn_error is not None
    assert check.reason.startswith("could not be started: ")


def test_check_environment_probes_interrupt_stops_the_pass(tmp_path, monkeypatch):
    """A hard stop ends the pass: the interrupted probe is reported, nothing after
    it spawns. Ablation: drop the `break` and the second command is spawned."""
    spawned: list[str] = []

    def interrupted(command, cwd, timeout):
        spawned.append(command)
        return verify.CommandResult(command, verify.INTERRUPTED_RC, "interrupted", interrupted=True)

    monkeypatch.setattr(verify, "_run_shell_command", interrupted)
    policy = Policy(environment=EnvironmentPolicy(probes=("first", "second")))

    checks = verify.check_environment_probes(policy, tmp_path)

    assert spawned == ["first"]
    assert [c.status for c in checks] == ["interrupted"]


def test_check_environment_probes_win32_unrunnable_probe_is_a_fail(tmp_path, monkeypatch):
    """Twin of `test_win32_unrunnable_probe_counts_as_failure`: rc 0 from a probe
    cmd cannot run is a `fail`. Ablation: drop the `env_fault_reason` arm from
    `_probe_failed` and this reads `pass`."""
    reason = "check.sh is not executable by cmd (extension not in PATHEXT)"
    monkeypatch.setattr(verify, "env_fault_reason", lambda result, cwd, **_: reason)
    policy = Policy(environment=EnvironmentPolicy(probes=(_OK,)))

    [check] = verify.check_environment_probes(policy, tmp_path)

    assert check.status == "fail" and check.result.returncode == 0
    assert check.reason == reason


def test_preflight_failure_skips_verify_commands(tmp_path):
    """A failed probe escalates as an env fault with cause "probe" and runs NO
    `[verify]` command; `on_results` is not called (nothing ran to record), and
    `on_probes` sees the failed pass. Ablation: remove the `return
    environment_preflight_outcome(probe)` in `verify_commands_outcome` and the
    marker command runs."""
    marker = tmp_path / "verify-ran"
    policy = Policy(
        verify=VerifyPolicy(commands=(_marker_cmd(marker),)),
        environment=EnvironmentPolicy(probes=("exit 4",)),
    )
    seen_results: list[object] = []
    seen_probes: list[verify.ProbeOutcome] = []

    out = verify.verify_commands_outcome(
        policy, tmp_path, on_results=seen_results.append, on_probes=seen_probes.append
    )

    assert not out.ok and out.env_fault and not out.retryable
    assert out.env_fault_cause == "probe"
    assert out.reason.startswith("verify environment fault (environment probe rc=4): exit 4\n")
    assert "an [environment] probe failed, so no [verify] command was run" in out.reason
    assert not marker.exists()
    assert seen_results == []
    assert len(seen_probes) == 1 and not seen_probes[0].ok


def test_preflight_passes_then_runs_verify_commands(tmp_path):
    """The complement: a healthy probe pass is observed and the commands run."""
    marker = tmp_path / "verify-ran"
    policy = Policy(
        verify=VerifyPolicy(commands=(_marker_cmd(marker),)),
        environment=EnvironmentPolicy(probes=(_OK,)),
    )
    seen_probes: list[verify.ProbeOutcome] = []

    out = verify.verify_commands_outcome(policy, tmp_path, on_probes=seen_probes.append)

    assert out.ok and marker.exists()
    assert len(seen_probes) == 1 and seen_probes[0].ok


def test_preflight_skipped_without_verify_commands(tmp_path):
    """No `[verify]` commands, no preflight: probes guard command runs, so a
    pass that runs nothing spawns nothing extra. Ablation: make
    `preflight_required` ignore `verify.commands` and the probe marker appears."""
    marker = tmp_path / "probe-ran"
    policy = Policy(environment=EnvironmentPolicy(probes=(_marker_cmd(marker),)))
    seen_probes: list[verify.ProbeOutcome] = []

    out = verify.verify_commands_outcome(policy, tmp_path, on_probes=seen_probes.append)

    assert out.ok
    assert not marker.exists() and seen_probes == []
    assert not verify.preflight_required(policy)


def test_spawn_fault_rc_cannot_collide_with_a_real_return_code():
    """The sentinel sits outside every value a child that RAN can report.

    On POSIX `subprocess` reports `-N` for a child killed by signal N, so the
    small negatives are all real return codes: `-2` is SIGINT, `-9` SIGKILL. A
    sentinel in that range would make "the verify command was killed" and "the
    verify command never started" the same observation to anything keying on the
    rc — and the journal record invites exactly that, since it ships the rc to
    out-of-process readers.

    Asserted against `signal.Signals` rather than a hardcoded ceiling, so a
    platform with higher real-time signals grades this honestly instead of
    against this test's idea of the range.

    Ablation: set `SPAWN_FAULT_RC = -2` — the value this shipped with first — and
    the collision assertion fails naming SIGINT."""
    import signal as signal_mod

    assert verify.SPAWN_FAULT_RC < 0  # the win32 early-out and the failure arm
    assert verify.SPAWN_FAULT_RC != -1  # not the timeout leg's sentinel
    collisions = [s for s in signal_mod.Signals if -s.value == verify.SPAWN_FAULT_RC]
    assert not collisions, f"SPAWN_FAULT_RC is a signal death: {collisions}"
    # nor an ordinary exit status, which is what the positive range holds
    assert verify.SPAWN_FAULT_RC not in verify.ENV_FAULT_RCS


def test_spawn_fault_is_answered_before_any_rc_or_win32_probe(tmp_path):
    """`env_fault_reason` reads `spawn_error` FIRST, ahead of the rc arms and the
    win32 token probe.

    Not a style preference. The probe resolves a command's leading token as `cwd /
    token` to tell "tool missing" from "command failed" — and on this leg `cwd` is
    exactly what could not be used, so it has nothing true to say about a directory
    the child never entered. Driven through `env_fault_reason` directly so the row
    holds on POSIX, where the probe is not reached at all.

    The result carries `SPAWN_FAULT_RC`, which is in neither `ENV_FAULT_RCS` nor
    `{0}` — so if the ordering ever regressed, the rc arms could not answer for it
    and the reason would come back None on POSIX."""
    result = verify.CommandResult(
        "pytest -q", verify.SPAWN_FAULT_RC, "NotADirectoryError: ...", spawn_error="cwd is a file"
    )

    assert verify.env_fault_reason(result, tmp_path) == "cwd is a file"
    # and a result from a child that really ran is untouched by the new arm
    assert verify.env_fault_reason(verify.CommandResult("pytest -q", 1, "F"), tmp_path) is None


def test_timeout_stays_an_ordinary_fixable_retry_with_no_spawn_error(tmp_path, monkeypatch):
    """The two "no exit status" shapes must not collapse into one.

    A timed-out command RAN — it was found, it was executable, it hung — so it
    stays a fixable retry a repair session can act on. Only a child that never
    started is an environment fault. Sharing a sentinel between them (or letting
    the new arm swallow the timeout) would pause runs over slow test suites.

    Ablation: set `SPAWN_FAULT_RC = -1` and the sentinel assertion below stops
    discriminating; set `spawn_error` on the timeout leg and the classification
    flips to `env_fault`."""
    real = verify._run_shell_command
    monkeypatch.setattr(
        verify, "_run_shell_command", lambda command, cwd, timeout: real(command, cwd, 0.5)
    )
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    policy = Policy(verify=VerifyPolicy(commands=(f'"{sys.executable}" "{sleeper}"',)))

    (result,) = verify.run_verify_commands(policy, tmp_path)

    assert result.spawn_error is None
    assert result.returncode == -1 and result.output_tail == "timed out"

    out = verify.verify_command_results_outcome([result], tmp_path)
    assert not out.ok and out.retryable and out.fixable and not out.env_fault


def test_completed_timed_out_and_never_spawned_legs_survive_one_another(tmp_path, monkeypatch):
    """All three exits of the loop body in ONE call, each followed by a further
    command, so every arm's ``continue`` is load-bearing and the three stay
    distinguishable when they occur together.

    The existing timeout row configures only the timed-out command, leaving the
    timeout arm's ``continue`` unpinned: with one command the result is identical
    whether the loop continues or breaks, so `break` there keeps that row green.
    Only a command AFTER a timeout can tell the two apart — and the documented "one
    CommandResult apiece" is a claim about a mixed list, not about three separate
    single-command runs.

    The discriminators are asserted against each other, not just against
    themselves: the timed-out leg carries ``-1``/``"timed out"`` with NO
    ``spawn_error``, the never-spawned leg carries `SPAWN_FAULT_RC` (deliberately
    not ``-1``) WITH one, so neither leg can be read as the other.

    Ablation: `break` instead of `continue` in the timeout arm and the list comes
    back two long; remove ``ValueError`` from the spawn handler and the raw
    exception escapes before the fifth command runs; set `SPAWN_FAULT_RC = -1` and
    the two no-exit-status legs stop being distinguishable by rc.
    """
    real = verify._run_shell_command
    monkeypatch.setattr(
        verify, "_run_shell_command", lambda command, cwd, timeout: real(command, cwd, 0.5)
    )
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    hangs = f'"{sys.executable}" "{sleeper}"'
    never_spawns = f"{_OK}\x00ignored"  # rejected pre-spawn: embedded NUL
    commands = (_OK, hangs, _OK, never_spawns, _OK)
    policy = Policy(verify=VerifyPolicy(commands=commands))

    results = verify.run_verify_commands(policy, tmp_path)

    # one apiece, in the configured order — a short list is the failure
    assert [result.command for result in results] == list(commands)
    completed, timed_out, after_timeout, never_started, after_spawn_fault = results

    assert completed.returncode == 0 and completed.spawn_error is None

    assert timed_out.returncode == -1
    assert timed_out.output_tail == "timed out"
    assert timed_out.spawn_error is None  # it RAN; only a child that never started faults

    assert never_started.returncode == verify.SPAWN_FAULT_RC
    assert never_started.returncode != timed_out.returncode  # the two sentinels stay apart
    assert never_started.spawn_error is not None and "ValueError" in never_started.spawn_error

    # the commands each fault was followed by still ran, which is what `continue` buys
    assert after_timeout.returncode == 0 and after_timeout.spawn_error is None
    assert after_spawn_fault.returncode == 0 and after_spawn_fault.spawn_error is None


# ---- a hard stop request interrupts the pass (DW-353) -----------------------------


def test_hard_stop_interrupts_the_pass_one_result_apiece_and_spawns_nothing_after(
    tmp_path, monkeypatch
):
    """A command killed by a hard stop yields an interrupted result, and every
    later command yields one too WITHOUT spawning — "one CommandResult apiece"
    survives the fourth leg, and no work starts under a pending stop.

    The probe flips once the second command has started (its marker exists), so
    the first completed normally and the third must never run.

    Ablation: drop the `if interrupted:` short-circuit in `run_verify_commands`
    and the third command spawns (the Popen count reads 3)."""
    marker = tmp_path / "started"
    script = tmp_path / "hang.py"
    script.write_text(
        f"import time\nopen({str(marker)!r}, 'w').close()\ntime.sleep(30)\n", encoding="utf-8"
    )
    hangs = f'"{sys.executable}" "{script}"'
    commands = (_OK, hangs, _OK)
    spawned: list[str] = []
    real_popen = subprocess.Popen

    def counting_popen(*args, **kwargs):
        if kwargs.get("shell"):
            spawned.append(args[0])
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(childrun.subprocess, "Popen", counting_popen)
    token = childrun.install_stop_probe(marker.exists)
    try:
        results = verify.run_verify_commands(
            Policy(verify=VerifyPolicy(commands=commands)), tmp_path
        )
    finally:
        childrun.reset_stop_probe(token)

    assert [r.command for r in results] == list(commands)
    completed, killed, never_spawned = results
    assert completed.returncode == 0 and not completed.interrupted
    for result in (killed, never_spawned):
        assert result.interrupted
        assert result.returncode == verify.INTERRUPTED_RC
        assert result.spawn_error is None  # interrupted is not a spawn fault
    assert spawned == [_OK, hangs]  # the third command never spawned
    # the journalled tail is what says whether the command ran at all
    assert killed.output_tail == "interrupted by a hard stop request"
    assert never_spawned.output_tail.startswith("not started:")
    assert killed.output_tail != never_spawned.output_tail


def test_no_probe_never_interrupts(tmp_path):
    """Outside an engine run (`cli._reverify`, `bmad-loop confirm`) no probe is
    installed and the pass is exactly what it was before DW-353."""
    (result,) = verify.run_verify_commands(Policy(verify=VerifyPolicy(commands=(_OK,))), tmp_path)
    assert result == verify.CommandResult(_OK, 0, "", "", "", 0, 0)


def test_interrupted_rc_collides_with_no_other_sentinel_or_signal():
    import signal as signal_mod

    assert verify.INTERRUPTED_RC < 0
    assert verify.INTERRUPTED_RC not in (-1, verify.SPAWN_FAULT_RC)
    assert not [s for s in signal_mod.Signals if -s.value == verify.INTERRUPTED_RC]


@pytest.mark.parametrize("position", [0, 1])
def test_classifier_refuses_an_interrupted_pass(tmp_path, position):
    """`VerifyInterrupted` is the fail-loud backstop: an interrupted result must
    never be read as a pass, a failure or an env fault — the engine raises
    `RunStopped` before reaching here. Checked ahead of the env-fault loop, so
    even an earlier env-fault result cannot mask it.

    Ablation: delete the guard and the first row classifies as a retry (rc
    -1001 != 0), the second as an env fault."""
    interrupted = verify.CommandResult(
        "pytest", verify.INTERRUPTED_RC, "interrupted", interrupted=True
    )
    other = verify.CommandResult("missing-tool", 127, "sh: missing-tool: not found")
    results = [interrupted, other] if position == 0 else [other, interrupted]

    with pytest.raises(verify.VerifyInterrupted, match="pytest"):
        verify.verify_command_results_outcome(results, tmp_path)


def test_verify_commands_bound_a_stream_instead_of_holding_it_whole(tmp_path, monkeypatch):
    """A chatty command's stream is cut to `MAX_STREAM_MEMORY_BYTES` WHILE it is
    captured, and what it emitted is recorded rather than lost.

    The cap reaches the runner itself (DW-549): `childrun.run_child` keeps a
    rolling tail of each stream as it reads, so peak memory is bounded by the cap
    however long `[verify] command_timeout_min` lets a command run — not only
    once the command has finished, which is all a cut on the returned string
    could bound. Plugins are meant to see streams essentially whole, so the
    ceiling sits far above `stream_capture_kb` and is a backstop, not a knob; the
    test lowers it rather than emitting 32 MiB to prove the same branch. Read at
    call time, which the lowered value here proves.

    Ablations: drop `max_stream_bytes=` from `_run_shell_command`'s `run_child`
    call and the spy records no cap (the returned stream is still cut afterwards,
    which is exactly why the spy is needed); hand the raw `child.stdout` to
    CommandResult and `stdout` comes back 5000 bytes; drop the `child.stdout_bytes`
    pass-through (or `child.stderr_bytes`) and `stdout_full_bytes` (or
    `stderr_full_bytes`) reads 64.
    """
    script = tmp_path / "chatty.py"
    script.write_text(
        "import sys\nsys.stdout.write('o' * 5000)\nsys.stderr.write('e' * 5000)\n",
        encoding="utf-8",
    )
    policy = Policy(verify=VerifyPolicy(commands=(f'"{sys.executable}" "{script}"',)))
    monkeypatch.setattr(verify, "MAX_STREAM_MEMORY_BYTES", 64)
    caps: list[object] = []
    real_run_child = childrun.run_child

    def spy(*args, **kwargs):
        caps.append(kwargs.get("max_stream_bytes"))
        return real_run_child(*args, **kwargs)

    monkeypatch.setattr(childrun, "run_child", spy)

    (result,) = verify.run_verify_commands(policy, tmp_path)

    assert caps == [64]  # bounded while captured, not after
    assert result.stdout == "o" * 64  # the TAIL survives, as at every other bound
    assert result.stdout_full_bytes == 5000  # and the emitted size is not lost
    assert result.stderr == "e" * 64 and result.stderr_full_bytes == 5000
    assert result.output_tail == "o" * 64 + "e" * 64  # merged from the bounded pair


def test_an_interrupted_capped_command_keeps_its_emitted_size(tmp_path, monkeypatch):
    """The hard-stop leg carries the runner's emitted counts too: a command killed
    mid-run after writing past the cap reports what it wrote, not what was held.

    Ablation: drop the `stdout_emitted=` (or `stderr_emitted=`) pass-through to
    `_interrupted_result` in `_run_shell_command` and `stdout_full_bytes` (or
    `stderr_full_bytes`) reads 64 — the held tail measured as if it were the
    whole stream."""
    marker = tmp_path / "written"
    script = tmp_path / "chatty_then_hangs.py"
    script.write_text(
        "import sys, time\n"
        "sys.stdout.write('o' * 5000)\n"
        "sys.stdout.flush()\n"
        "sys.stderr.write('e' * 5000)\n"
        "sys.stderr.flush()\n"
        f"open({str(marker)!r}, 'w').close()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    policy = Policy(verify=VerifyPolicy(commands=(f'"{sys.executable}" "{script}"',)))
    monkeypatch.setattr(verify, "MAX_STREAM_MEMORY_BYTES", 64)
    token = childrun.install_stop_probe(marker.exists)
    try:
        (result,) = verify.run_verify_commands(policy, tmp_path)
    finally:
        childrun.reset_stop_probe(token)

    assert result.interrupted and result.returncode == verify.INTERRUPTED_RC
    assert result.stdout == "o" * 64
    assert result.stdout_full_bytes == 5000
    assert result.stderr == "e" * 64 and result.stderr_full_bytes == 5000


def test_verify_commands_preserve_separate_stdout_and_stderr(tmp_path):
    """The merged bounded tail remains compatible while the raw streams stay
    distinguishable for engine-owned journal pointers and plugin observation."""
    script = tmp_path / "streams.py"
    script.write_text(
        "import sys\nprint('stdout proof')\nprint('stderr proof', file=sys.stderr)\n",
        encoding="utf-8",
    )
    policy = Policy(verify=VerifyPolicy(commands=(f'"{sys.executable}" "{script}"',)))

    (result,) = verify.run_verify_commands(policy, tmp_path)

    assert result.returncode == 0
    assert result.stdout == "stdout proof\n"
    assert result.stderr == "stderr proof\n"
    assert result.output_tail == "stdout proof\nstderr proof\n"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, ""), ("already decoded", "already decoded")],
    ids=["none", "str-passthrough"],
)
def test_timeout_stream_shapes_that_carry_no_decode(value, expected):
    """The two non-bytes shapes of a timeout payload, asserted directly because
    neither reaches a codec — there is no stdlib decoding for a real child to
    exercise, so driving one would add cost without adding evidence.

    ``None`` is POSIX's answer when nothing had been buffered on that stream
    (``_check_timeout`` passes None, not ``b""``, for an empty chunk list); the
    CommandResult must still carry a str. The str arm is Windows, where
    ``subprocess.run`` re-collects through ``communicate()`` after ``kill()`` and
    the text wrapper has already decoded — dropping it would lose that
    platform's output entirely. The bytes shape, the only one that picks a
    codec, is covered by `test_drain_timeout_output_goes_through_timeout_stream`
    in tests/test_childrun.py — since DW-353 the drain-timeout arm there is the
    only production path into the normalisation."""
    assert verify._timeout_stream(value) == expected


# ---- a timed-out child's output reads like a completed one's (#378, follow-on)
#
# Both divergences pinned here are invisible on the hosts the suite usually runs
# on: `bytes.decode()`'s hardcoded UTF-8 equals the locale codec wherever the
# locale is UTF-8, and LF-only output has no carriage returns to collapse. Every
# CI leg is UTF-8 (Linux by locale, Windows by PYTHONUTF8=1), so gating on the
# host codec — the `needs_strict_codec` shape used above — would skip precisely
# where the guard is wanted, the inverse of what that marker buys its own tests.
# The work is therefore driven inside a child interpreter pinned to an ASCII
# locale. Everything below that boundary is genuine: one real grandchild script
# emits the bytes on both paths, and the runner's real timeout leg (tree kill,
# then the post-kill drain) is what hands the hung one over. Monkeypatching `subprocess.run` instead would supply str objects
# directly and never run the stdlib's decoding at all (see the #378 block below).
_TIMEOUT_RAW = b"caf\xc3\xa9\r\nsecond\rthird\n"
"""Undecodable as ASCII and carrying both newline forms, so a single payload
exercises the codec choice, the CRLF pair and the lone CR at once."""


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="LC_ALL is not how Windows resolves the codec, and its text wrapper "
    "decodes in the reader threads, so there is no raw-bytes arm to diverge",
)
def test_verify_commands_timeout_output_matches_the_completed_path(tmp_path):
    """The same bytes must read back the same whether the command finished or
    timed out — the tail a human or a repair session sees cannot depend on that.

    Before DW-353, POSIX raised TimeoutExpired from ``_check_timeout`` with the
    raw chunks joined, *before* the text-mode conversion, so the timeout arm had
    to redo that conversion itself (#378: locale codec, collapsed newlines). Since
    DW-353 the timeout leg kills the tree and collects through a *completed*
    post-kill ``communicate``, which runs the stdlib's own text-mode decode; this
    row now pins that end-to-end equivalence through ``run_verify_commands``
    under an ASCII locale, and no longer reaches ``timeout_stream`` at all.

    The completed result is the reference rather than a literal, so the assertion
    is against what the stdlib actually does, not against this test's idea of it.

    Ablation: this row no longer guards ``childrun.timeout_stream`` — breaking its
    codec or newline half leaves it green, because the post-kill drain completes.
    That normalisation is guarded by the drain-timeout row in
    tests/test_childrun.py, which forces the arm with an unreachable pipe-holder.
    What reddens here is any change that makes the timeout leg's output diverge
    from the completed leg's (e.g. decoding the drained output differently from
    ``text=True``). ``LC_ALL=C`` alone would make the anti-vacuity checks below
    fail — the C locale auto-enables UTF-8 mode (PEP 540) — so ``PYTHONUTF8=0``
    is load-bearing."""
    emit = tmp_path / "emit_timeout.py"
    emit.write_text(
        "import sys, time\n"
        f"sys.stdout.buffer.write({_TIMEOUT_RAW!r})\n"
        "sys.stdout.buffer.flush()\n"
        "if sys.argv[1] == 'hang':\n"
        "    time.sleep(10)\n",
        encoding="utf-8",
    )
    driver = tmp_path / "drive_timeout.py"
    # One script, two modes: the completed and timed-out runs are byte-identical
    # by construction, so comparing their results compares only the two paths.
    # Interpreter is sys.executable, never a bare `python` — the suite runs under
    # uv, where no `python` need be on PATH. json defaults to ensure_ascii, so the
    # report survives the ASCII stdout it is printed on.
    driver.write_text(
        "import json, locale, sys\n"
        "from pathlib import Path\n"
        "from bmad_loop import verify\n"
        "from bmad_loop.policy import Policy, VerifyPolicy\n"
        "_real = verify._run_shell_command\n"
        "verify._run_shell_command = lambda command, cwd, timeout: _real(command, cwd, 1.0)\n"
        "def run(mode):\n"
        '    cmd = \'"%s" "%s" %s\' % (sys.executable, sys.argv[1], mode)\n'
        "    (r,) = verify.run_verify_commands(\n"
        "        Policy(verify=VerifyPolicy(commands=(cmd,))), Path(sys.argv[2])\n"
        "    )\n"
        "    return r\n"
        "done, hung = run('exit'), run('hang')\n"
        "json.dump({'encoding': locale.getpreferredencoding(False),\n"
        "           'completed_rc': done.returncode, 'completed_stdout': done.stdout,\n"
        "           'timeout_rc': hung.returncode, 'timeout_tail': hung.output_tail,\n"
        "           'timeout_stdout': hung.stdout, 'timeout_stderr': hung.stderr},\n"
        "          sys.stdout)\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "LANG", "LC_CTYPE")}
    env["LC_ALL"] = "C"
    env["PYTHONUTF8"] = "0"  # without this the C locale would resolve to UTF-8 (PEP 540)

    proc = subprocess.run(
        [sys.executable, str(driver), str(emit), str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout)
    decoded = _TIMEOUT_RAW.decode(observed["encoding"], errors="replace")
    # One anti-vacuity check per divergence: if the child ever stops resolving a
    # non-UTF-8 codec, or the payload loses its carriage returns, the equality
    # below would hold with the bug in place. These fail instead of going quiet.
    assert decoded != _TIMEOUT_RAW.decode("utf-8", errors="replace")
    assert "\r" in decoded

    assert observed["completed_rc"] == 0
    assert observed["completed_stdout"] == decoded.replace("\r\n", "\n").replace("\r", "\n")

    assert observed["timeout_rc"] == -1
    assert observed["timeout_tail"] == "timed out"
    assert observed["timeout_stdout"] == observed["completed_stdout"]
    # The child wrote nothing to stderr, so the drained stream is empty.
    assert observed["timeout_stderr"] == ""


def test_verify_commands_timeout_stays_charged(tmp_path, monkeypatch):
    """A timeout is plausibly the story's own tests hanging — it keeps the
    fixable-retry classification, not the env-fault escalate."""
    monkeypatch.setattr(
        verify,
        "run_verify_commands",
        lambda policy, cwd: [verify.CommandResult("pytest", -1, "timed out")],
    )
    out = verify.verify_commands_outcome(Policy(), tmp_path)
    assert not out.ok and out.fixable and not out.env_fault


# ---- undecodable verify output (issue #378)
#
# Both tests drive a REAL child process. Monkeypatching subprocess.run hands the
# code str objects directly and never runs the stdlib's decoding at all, so such
# a test passes identically with the bug restored — see the #374 regression
# test's docstring (tests/test_install.py) for the same distinction.
#
# They are also codec-conditional, which is the subtler way they could go quiet;
# `needs_strict_codec` (top of file) is what keeps them honest about it.


def _undecodable_cmd(tmp_path: Path, rc: int) -> str:
    """A shell string running a child that emits byte 0xff on stdout and exits
    with `rc`. Interpreter is `sys.executable`, never a bare `python`: the tests
    run under uv, where no `python` need be on PATH. The double quotes are
    honored by both sh and cmd."""
    script = tmp_path / "emit378.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'before \\xff after\\n')\n"
        "sys.stdout.buffer.flush()\n"
        f"sys.exit({rc})\n",
        encoding="utf-8",
    )
    return f'"{sys.executable}" "{script}"'


@needs_strict_codec
def test_verify_commands_undecodable_output_keeps_every_result(tmp_path):
    """A child emitting a byte invalid in the run's encoding is decoded with
    replacement, not strictly: the strict decode raised UnicodeDecodeError
    *before* any result was appended, so the offender's exit code AND every
    later command's result were lost, and the dev phase crashed instead of
    classifying a failure.

    U+FFFD is asserted, not merely "did not raise": under `needs_strict_codec`
    the codec provably cannot decode the byte, so `errors="replace"` must have
    produced exactly that character. Its *count* stays unasserted — that is what
    varies by codec — and the text on both sides pins the rest of the tail.

    Ablation: remove `errors="replace"` from run_verify_commands and this fails
    with UnicodeDecodeError."""
    policy = Policy(verify=VerifyPolicy(commands=(_undecodable_cmd(tmp_path, 5), _OK)))

    results = verify.run_verify_commands(policy, tmp_path)

    assert [r.returncode for r in results] == [5, 0]
    assert "before" in results[0].output_tail and "after" in results[0].output_tail
    assert "\ufffd" in results[0].output_tail  # the replacement, not a survivor


@needs_strict_codec
def test_verify_commands_undecodable_failure_stays_fixable_retry(tmp_path):
    """Through the outcome path: an undecodable tail still classifies as an
    ordinary fixable failure and still reaches the repair session's feedback.

    What the env-fault probe contributes is platform-split, so this does not
    claim more than it runs: on POSIX `verify.env_fault_reason` returns at its
    `sys.platform != "win32"` guard without ever reading the tail, and only the
    Windows leg takes `_win32_env_fault_reason` over the replaced text. The
    classification asserted here holds on both."""
    policy = Policy(verify=VerifyPolicy(commands=(_undecodable_cmd(tmp_path, 1),)))

    out = verify.verify_commands_outcome(policy, tmp_path)

    assert not out.ok and out.fixable and out.retryable and not out.env_fault
    assert "rc=1" in out.reason
    assert "after" in out.reason


def make_bundle_task(paths, dw_ids=("DW-1", "DW-2")):
    task = StoryTask(story_key="dw-test-bundle", epic=0, dw_ids=list(dw_ids))
    task.baseline_commit = verify.rev_parse_head(paths.project)
    # the attempt-start snapshot `SweepEngine._artifact_baseline` stamps beside
    # the baseline, so the receipt (DW-273) can tell this attempt's residue from
    # what was already there — `None` where the dir cannot be listed at all
    task.baseline_artifacts = verify.artifact_dir_snapshot(
        paths.repo_root, paths.implementation_artifacts
    )
    return task


def bundle_ledger(paths, statuses: dict[str, str]) -> None:
    parts = []
    for dw_id, status in statuses.items():
        parts.append(
            f"### {dw_id}: item {dw_id}\n\norigin: test\nlocation: n/a\n"
            f"reason: test\nstatus: {status}\n"
        )
    paths.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    paths.deferred_work.write_text("\n".join(parts), encoding="utf-8")


def test_verify_dev_bundle_happy_skips_sprint(project):
    # no sprint-status entry for the bundle key — must still pass
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-2", "DW-1"]}
    out = verify.verify_dev_bundle(task, project, rj)
    assert out.ok
    assert task.spec_file == str(sp)


def test_verify_dev_bundle_dw_ids_mismatch(project):
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "dw_ids" in out.reason


@pytest.mark.parametrize(
    "claim",
    [{}, {"dw_ids": []}, {"dw_ids": None}],
    ids=["missing-key", "empty-list", "null"],
)
def test_verify_dev_bundle_absent_dw_ids_passes(project, claim):
    # Generic bmad-dev-auto path: the primitive authors no dw ids, so result.json
    # omits them (missing key), carries an empty list, or an explicit null. The
    # orchestrator owns the bundle→dw-id binding, so verify must pass on an
    # unclaimed bundle without crashing. The empty list is the literal payload
    # that defered in production ("dw_ids []").
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), **claim}
    out = verify.verify_dev_bundle(task, project, rj)
    assert out.ok
    assert task.spec_file == str(sp)


# ------------------------------------------- the bundle's artifact-only receipt (DW-273)


def ignore_artifacts_before_baseline(paths) -> None:
    """Gitignore the whole `_bmad-output/` tree and COMMIT the rule, so the baseline
    a task cut afterwards already carries it and everything later written under
    `implementation_artifacts` is ignored — invisible to the ordinary
    proof-of-work probe (tracked + untracked-not-ignored) and visible only to a
    `--ignored` listing. This is the production shape DW-236 hit: a project that
    keeps its BMAD output out of git."""
    ignore_before_commit(paths, "_bmad-output/")
    git(paths.project, "add", "-A")
    git(paths.project, "commit", "-q", "-m", "ignore bmad output")


def artifact_only_bundle(paths, *, status: str = "in-review"):
    """The accepted-receipt tree: `_bmad-output/` ignored before the baseline, and
    the attempt's ENTIRE residue the bundle spec under `implementation_artifacts`.
    Returns `(task, spec_path)`; the ordinary probe finds nothing here."""
    ignore_artifacts_before_baseline(paths)
    task = make_bundle_task(paths)
    sp = paths.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, status, task.baseline_commit)
    return task, sp


def test_verify_dev_bundle_accepts_an_asserted_artifact_only_receipt(project):
    """DW-273. A bundle whose only permitted deliverable lives under a gitignored
    `implementation_artifacts` (a spec-only erratum) can never satisfy the ordinary
    proof-of-work probe. With the strict `artifact_only: True` assertion in the
    result, the bundle gate consults a directory-scoped `git status --ignored`
    listing instead and accepts a positive one, carrying the count out.

    Ablation, MEASURED: drop the `artifact_only_dir=` argument from
    `verify_dev_bundle`'s call into `_verify_shared_gates` and this fails on
    `assert out.ok` — the retry reason is the verbatim
    `no changes in worktree since baseline commit`."""
    task, sp = artifact_only_bundle(project)
    # a second ignored file, so the count is pinned to FILES: dropping
    # `--untracked-files=all` collapses the listing to one directory record
    (project.implementation_artifacts / "erratum-note.md").write_text("note\n", encoding="utf-8")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert out.ok
    assert out.artifact_only_accepted is True
    assert out.artifact_only_residue == 2
    assert task.spec_file == str(sp)


def test_verify_dev_bundle_refuses_ignored_residue_that_predates_the_attempt(project):
    """The ownership half of the receipt. Everything under the artifacts dir was
    already there — with the same fingerprint — when the attempt's snapshot was
    taken, so an asserted bundle that wrote nothing is refused with the verbatim
    prefix and a cause naming the listing's size and that none of it is this
    attempt's; nothing is accepted, no count is carried.

    Ablation, MEASURED: make `_artifact_dir_owned_entries` return every listed
    entry (drop the baseline comparison) and this passes the gate with
    `artifact_only_residue == 2`."""
    task, sp = artifact_only_bundle(project)
    (project.implementation_artifacts / "erratum-note.md").write_text("note\n", encoding="utf-8")
    # re-snapshot AFTER the residue: the attempt "starts" now and writes nothing
    task.baseline_artifacts = verify.artifact_dir_snapshot(
        project.repo_root, project.implementation_artifacts
    )
    assert task.baseline_artifacts is not None and len(task.baseline_artifacts) == 2
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "artifact-only receipt refused" in out.reason
    assert "lists 2 ignored entries, none created or changed by this attempt" in out.reason
    assert out.artifact_only_accepted is False
    assert out.artifact_only_residue is None


def test_verify_dev_bundle_credits_a_pre_existing_entry_the_attempt_changed(project):
    """ "Created OR changed": an entry that was in the snapshot but now carries a
    different fingerprint — rewritten with more bytes, so size differs whatever
    the filesystem's mtime granularity — is this attempt's, and is the ONLY one
    counted beside an untouched sibling.

    Ablation: compare presence alone (`rel not in baseline`) and this refuses."""
    task, sp = artifact_only_bundle(project)
    sibling = project.implementation_artifacts / "erratum-note.md"
    sibling.write_text("note\n", encoding="utf-8")
    task.baseline_artifacts = verify.artifact_dir_snapshot(
        project.repo_root, project.implementation_artifacts
    )
    # the attempt: append to the spec, leave the sibling alone
    sp.write_text(sp.read_text(encoding="utf-8") + "\n## Erratum\n\nfixed\n", encoding="utf-8")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert out.ok
    assert out.artifact_only_accepted is True
    assert out.artifact_only_residue == 1


def test_verify_dev_bundle_without_a_snapshot_refuses_the_receipt(project):
    """No attempt-start snapshot on the task — a pre-upgrade run, a story task
    handed to the bundle verifier, or a capture that degraded — is uncertainty,
    and uncertainty keeps the gate strict: refused with a cause naming the missing
    snapshot (not "outside the tree": the dir IS listable, and the cause says so
    by not claiming otherwise).

    Ablation: treat a `None` snapshot as `{}` and this accepts with a count of 1."""
    task, sp = artifact_only_bundle(project)
    task.baseline_artifacts = None
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "no attempt-start snapshot" in out.reason
    assert "outside the code tree" not in out.reason
    assert out.artifact_only_accepted is False


def test_verify_dev_bundle_unmeasurable_snapshot_entry_is_never_credited(project):
    """An entry the snapshot lists as `None` — present at attempt start but
    `lstat` refused it — is not credited even though it measures now: a
    fingerprint that could not be taken proves no change. The sibling the attempt
    genuinely created still counts, alone.

    Ablation: treat a `None` baseline fingerprint as "absent" and the count
    reads 2."""
    task, sp = artifact_only_bundle(project)
    task.baseline_artifacts = verify.artifact_dir_snapshot(
        project.repo_root, project.implementation_artifacts
    )
    assert task.baseline_artifacts is not None
    [spec_rel] = list(task.baseline_artifacts)
    task.baseline_artifacts[spec_rel] = None
    (project.implementation_artifacts / "erratum-note.md").write_text("note\n", encoding="utf-8")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert out.ok
    assert out.artifact_only_accepted is True
    assert out.artifact_only_residue == 1


def test_artifact_dir_snapshot_keys_are_paths_git_would_otherwise_quote(project):
    """The listing is read as `-z` bytes and `os.fsdecode`d, so a non-ASCII
    artifact name is a key the receipt can `lstat` — under `core.quotePath`'s
    default the ordinary porcelain would have C-quoted it (`"\\303\\251..."`), a
    record no fingerprint can be taken of. Pins the decode by the fingerprint:
    the snapshot carries the file's real size.

    Ablation: read `--porcelain` text lines instead of `-z` bytes and the key
    is the quoted spelling, whose `lstat` fails and whose fingerprint is `None`."""
    ignore_artifacts_before_baseline(project)
    named = project.implementation_artifacts / "r\u00e9sum\u00e9-erratum.md"
    named.parent.mkdir(parents=True, exist_ok=True)
    named.write_bytes(b"12345")

    snapshot = verify.artifact_dir_snapshot(project.repo_root, project.implementation_artifacts)

    assert snapshot is not None
    rel = named.relative_to(project.repo_root).as_posix()
    assert list(snapshot) == [rel]
    assert snapshot[rel] is not None and snapshot[rel][1] == 5


def test_verify_dev_bundle_unasserted_artifact_only_tree_is_refused(project):
    """The same tree WITHOUT the assertion keeps the ordinary refusal, reason
    verbatim — the receipt is never consulted on the session's behalf.

    Ablation: make the receipt unconditional (pass `artifact_only_dir` regardless
    of `rj`) and this passes the gate."""
    task, sp = artifact_only_bundle(project)
    rj = {"workflow": "auto-dev", "spec_file": str(sp)}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason == "no changes in worktree since baseline commit"
    assert out.artifact_only_accepted is False
    assert out.artifact_only_residue is None


@pytest.mark.parametrize("loose", ["true", 1, "yes"], ids=["str-true", "int-1", "str-yes"])
def test_verify_dev_bundle_loose_truthy_artifact_only_is_no_assertion(project, loose):
    """The selector is `is True` — a truthy string or int never asserts, the same
    strictness `park_asserted` holds.

    Ablation: change the selector to `bool(rj.get("artifact_only"))` and every
    parameter passes the gate."""
    task, sp = artifact_only_bundle(project)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": loose}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok
    assert out.reason == "no changes in worktree since baseline commit"
    assert out.artifact_only_accepted is False


def test_verify_dev_story_ignores_an_artifact_only_assertion(project):
    """The receipt fires on the bundle path ONLY. A sprint story result carrying
    `artifact_only: True` over an artifact-only tree still owes the ordinary diff
    and no receipt field is set.

    Ablation: pass `artifact_only_dir=paths.implementation_artifacts` from
    `verify_dev` and this passes the gate."""
    ignore_artifacts_before_baseline(project)
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    rj = {**dev_result(sp), "artifact_only": True}

    out = verify.verify_dev(task, project, rj)

    assert not out.ok
    assert out.reason == "no changes in worktree since baseline commit"
    assert out.artifact_only_accepted is False
    assert out.artifact_only_residue is None


def test_verify_dev_stories_ignores_an_artifact_only_assertion(project):
    """Stories-mode twin of the sprint row above: `verify_dev_stories` never
    passes `artifact_only_dir`, so the assertion changes nothing."""
    ignore_artifacts_before_baseline(project)
    spec_folder = project.planning_artifacts / "epic-a"
    task = StoryTask(story_key="1", epic=0)
    task.baseline_commit = verify.rev_parse_head(project.project)
    d = spec_folder / "stories"
    d.mkdir(parents=True, exist_ok=True)
    sp = d / "1-user-auth.md"
    write_spec(sp, "done", task.baseline_commit)
    # artifact-only residue the bundle receipt WOULD have counted
    (project.implementation_artifacts / "spec-1.md").write_text("erratum\n", encoding="utf-8")
    rj = {**dev_result(sp), "artifact_only": True}

    out = verify.verify_dev_stories(
        task, project, rj, spec_folder=spec_folder, review_enabled=False
    )

    assert not out.ok
    assert out.reason == "no changes in worktree since baseline commit"
    assert out.artifact_only_accepted is False
    assert out.artifact_only_residue is None


def test_verify_dev_bundle_real_change_passes_the_ordinary_arm_without_a_receipt(project):
    """An asserted bundle that ALSO changed a tracked file passes through the
    ordinary probe; the receipt is consulted only after a positive "nothing
    changed", so nothing is accepted on its account and no count is carried."""
    task, sp = artifact_only_bundle(project)
    (project.project / "src.txt").write_text("real work\n", encoding="utf-8")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert out.ok
    assert out.artifact_only_accepted is False
    assert out.artifact_only_residue is None


def test_verify_dev_bundle_empty_artifacts_listing_refuses_the_receipt(project):
    """An asserted bundle whose artifacts dir holds NO ignored or untracked entry
    — the spec is a tracked file outside it and the attempt only flipped its
    status, which the probe already excludes — is refused with the verbatim
    prefix and the receipt's cause.

    Ablation: make the receipt accept on `entries is not None` and this passes."""
    sp = project.project / "spec-dw-test-bundle.md"
    write_spec(sp, "in-progress", "placeholder")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "track the bundle spec outside the artifacts dir")
    task = make_bundle_task(project)
    write_spec(sp, "in-review", task.baseline_commit)
    assert not any(project.implementation_artifacts.iterdir())
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "artifact-only receipt refused" in out.reason
    assert "lists no ignored entries" in out.reason
    assert out.artifact_only_accepted is False


def test_verify_dev_bundle_tracked_spec_status_flip_under_a_not_ignored_dir_is_refused(project):
    """The `bmad-loop init` default layout: `_bmad-output/` is NOT gitignored. An
    asserted bundle whose only residue is its own TRACKED spec's status flip (a
    ` M` record the ordinary probe already excludes) must not be accepted on that
    record — only `!!` entries count.

    Ablation: keep every porcelain record in `_artifact_dir_entries` and this
    passes the gate with a count of one."""
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-progress", "placeholder")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "track the bundle spec under the artifacts dir")
    task = make_bundle_task(project)
    write_spec(sp, "in-review", task.baseline_commit)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "lists no ignored entries" in out.reason
    assert out.artifact_only_accepted is False


def test_verify_dev_bundle_untracked_spec_under_a_not_ignored_dir_is_refused(project):
    """Same default layout, the other excluded record: the bundle spec newly
    written (`??`) under a not-ignored `implementation_artifacts` is what the
    ordinary probe excludes as the spec path, and it is no receipt either."""
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "lists no ignored entries" in out.reason
    assert out.artifact_only_accepted is False


@pytest.mark.skipif(sys.platform == "win32", reason="`*` is not a legal filename on Windows")
def test_verify_dev_bundle_glob_magic_artifacts_dir_is_listed_literally(project):
    """An ignored artifacts dir whose name carries pathspec magic (`impl*`) is
    listed as ITSELF — pins `_literal_specs`. Measured: git literal-prefix-matches
    a `[1]` or `?` name either way, so a bracket or question mark cannot separate
    the two spellings; a `*` can, because as a glob it sweeps a SIBLING ignored
    dir (`impl-sibling/`) into the listing and the count reads 2 for a dir
    holding one file.

    Ablation, MEASURED: hand `rel.as_posix()` to git bare instead of through
    `_literal_specs` and this fails on the count (2, not 1)."""
    magic = project.output_folder / "impl*"
    magic.mkdir(parents=True)
    sibling = project.output_folder / "impl-sibling"
    sibling.mkdir()
    paths = dataclasses.replace(project, implementation_artifacts=magic)
    ignore_artifacts_before_baseline(paths)
    (sibling / "unrelated.md").write_text("not this bundle's\n", encoding="utf-8")
    task = make_bundle_task(paths)
    sp = magic / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, paths, rj)

    assert out.ok
    assert out.artifact_only_accepted is True
    assert out.artifact_only_residue == 1


def test_verify_dev_bundle_artifacts_dir_at_the_repo_root_refuses_without_git(project, monkeypatch):
    """An `implementation_artifacts` that IS `repo_root` would make the receipt's
    pathspec `.`, listing every ignored file in the tree (`.venv`, caches) and
    accepting the receipt trivially. Refused before any `status --ignored` is
    spawned, with the same cause as the outside-the-tree shape."""
    at_root = dataclasses.replace(project, implementation_artifacts=project.project)
    task = make_bundle_task(at_root)
    sp = project.project / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    real = verify._run_git
    receipt_calls: list[list[str]] = []

    def spy(cmd, repo, **kw):
        if "status" in cmd and "--ignored" in cmd:
            receipt_calls.append(cmd)
        return real(cmd, repo, **kw)

    monkeypatch.setattr(verify, "_run_git", spy)
    out = verify.verify_dev_bundle(task, at_root, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "outside the code tree" in out.reason
    assert receipt_calls == []
    assert out.artifact_only_accepted is False


def test_verify_dev_bundle_artifacts_dir_outside_the_tree_refuses_without_git(
    project, tmp_path, monkeypatch
):
    """An `implementation_artifacts` configured OUTSIDE `repo_root` cannot be listed
    by git in the code tree, so the receipt is refused before any `status --ignored`
    is spawned — fail closed, no git call for the receipt."""
    outside = tmp_path / "outside-artifacts"
    outside.mkdir()
    external = dataclasses.replace(project, implementation_artifacts=outside)
    task = make_bundle_task(external)
    sp = outside / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    real = verify._run_git
    receipt_calls: list[list[str]] = []

    def spy(cmd, repo, **kw):
        if "status" in cmd and "--ignored" in cmd:
            receipt_calls.append(cmd)
        return real(cmd, repo, **kw)

    monkeypatch.setattr(verify, "_run_git", spy)
    out = verify.verify_dev_bundle(task, external, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "artifact-only receipt refused" in out.reason
    assert "outside the code tree" in out.reason
    assert receipt_calls == []
    assert out.artifact_only_accepted is False


def test_verify_dev_bundle_git_refusing_the_listing_refuses_the_receipt(project, monkeypatch):
    """rc 128 on the receipt's `status --ignored` is a REFUSAL, not an answer: the
    receipt fails closed onto the ordinary retry with the cause named."""
    task, sp = artifact_only_bundle(project)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    real = verify._run_git

    def refuse_listing(cmd, repo, **kw):
        proc = real(cmd, repo, **kw)
        if "status" in cmd and "--ignored" in cmd:
            proc.returncode = 128
            proc.stderr = "fatal: simulated refusal\n"
        return proc

    monkeypatch.setattr(verify, "_run_git", refuse_listing)
    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert out.reason.startswith("no changes in worktree since baseline commit (")
    assert "artifact-only receipt refused" in out.reason
    assert "git refused to list it" in out.reason
    assert out.artifact_only_accepted is False


def test_verify_dev_bundle_git_fault_on_the_listing_escalates(project, monkeypatch):
    """A `GitError` from the receipt's listing is an environment fault and takes
    the same `except GitError` the ordinary probe's does: escalate, never retry."""
    task, sp = artifact_only_bundle(project)
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    real = verify._run_git

    def hang_listing(cmd, repo, **kw):
        if "status" in cmd and "--ignored" in cmd:
            raise verify.GitTimeoutError(f"git status timed out after 1s in {repo}")
        return real(cmd, repo, **kw)

    monkeypatch.setattr(verify, "_run_git", hang_listing)
    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL"
    assert "git status timed out" in out.reason


def test_verify_dev_bundle_ancestor_baseline_passes(project):
    """#161: a bundle that adopts a pre-existing story spec (bmad-dev-auto
    routes a "follow-up review of story X" bundle into that story's done spec)
    carries the story's original baseline — an *ancestor* of the unit baseline,
    never equal to it. The bundle gate accepts the ancestor instead of failing
    the whole attempt after the work is done."""
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "story-work.txt").write_text("stories 1.1-1.3\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))  # baseline = new HEAD
    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", ancestor)  # adopted spec: the older baseline
    (project.project / "src.txt").write_text("review fixes\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}
    out = verify.verify_dev_bundle(task, project, rj)
    assert out.ok
    assert task.spec_file == str(sp)


def test_verify_dev_bundle_ancestor_baseline_retains_untracked_proof(project):
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "story-work.txt").write_text("story work\n")
    git(project.project, "add", "story-work.txt")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))
    task.baseline_untracked = []
    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", ancestor)
    (project.project / "untracked-bundle-proof.txt").write_text("new bundle work\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}

    assert verify.verify_dev_bundle(task, project, rj).ok


def test_verify_dev_bundle_symbolic_baseline_is_refused(project):
    """The ancestor relaxation must not be buyable with a claim that pins
    nothing. `baseline_revision: HEAD` is resolved when the gate runs, not when
    the session stamped it, so it reads as an ancestor of the unit baseline
    whenever the checkout's HEAD still equals the recorded baseline — exactly
    the stale premise this gate exists to refuse. Canonicalization has to happen
    before the leg, not after.

    Ablation: bypass ``_canonical_commit_oid`` in the ``allow_ancestor_baseline``
    leg only, letting it consume the raw ``claimed_baseline``, and the attempt
    passes, failing the refusal assertion. The dev-path twin
    (``test_verify_dev_refuses_a_symbolic_baseline_revision``) stays green under
    it: it never sets the flag, and ``_OBJECT_ID`` rejects ``HEAD`` ahead of the
    newer-baseline leg either way.
    """
    (project.project / "story-work.txt").write_text("stories 1.1-1.3\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))  # baseline = new HEAD
    assert verify.is_ancestor(project.project, "HEAD", task.baseline_commit)

    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", "HEAD")
    (project.project / "src.txt").write_text("review fixes\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}

    assert verify._canonical_commit_oid(project.project, "HEAD") is None
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "does not match" in out.reason


@pytest.mark.parametrize("ref_kind", ["branch", "tag"])
def test_verify_dev_bundle_all_hex_ref_baseline_is_refused(project, ref_kind):
    """Hex spelling does not make a claim immutable on the bundle path either.
    An all-hex branch or tag pointing at a genuine ancestor would satisfy the
    relaxation through the ref namespace, so the gate must disambiguate the
    object id independently of refs before the leg is reached.

    Ablation: bypass ``_canonical_commit_oid`` in the ``allow_ancestor_baseline``
    leg only and both parameters pass verification. The dev-path twin
    (``test_verify_dev_refuses_an_all_hex_ref_baseline``) stays green under that
    mutation, because it never sets the flag. It does redden under a *full*
    pre-#645 restore, which strips canonicalization from the newer-baseline leg
    as well — a strictly larger mutation than the one named here.
    """
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "story-work.txt").write_text("stories 1.1-1.3\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))

    claimed_ref = "abcdef0"
    if ref_kind == "branch":
        git(project.project, "branch", claimed_ref, ancestor)
    else:
        git(project.project, "tag", claimed_ref, ancestor)
    assert git(project.project, "rev-parse", claimed_ref) == ancestor
    assert git(project.project, "rev-parse", f"--disambiguate={claimed_ref}") == ""
    assert verify.is_ancestor(project.project, claimed_ref, task.baseline_commit)

    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", claimed_ref)
    (project.project / "src.txt").write_text("review fixes\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}

    assert verify._canonical_commit_oid(project.project, claimed_ref) is None
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_bundle_single_char_ref_baseline_is_refused(project):
    """A ref short enough to be a prefix of its own target defeats any test that
    reasons about spelling: a branch named for its target's first character does
    begin with its own name. The claim is refused because it cannot be
    canonicalized at all — one character is below ``_OBJECT_ID``'s floor and
    below the four ``rev-parse --disambiguate`` requires — so the ref namespace
    is never consulted, and the self-prefix property never gets a chance to
    matter.

    Ablation: bypass ``_canonical_commit_oid`` in the ``allow_ancestor_baseline``
    leg only and the ref resolves through the namespace to a genuine ancestor,
    so the attempt passes. Relaxing ``_OBJECT_ID``'s length floor does NOT redden
    this one — a one-character claim is below every floor git itself will
    resolve.
    """
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "story-work.txt").write_text("stories 1.1-1.3\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))

    claimed_ref = ancestor[0]
    git(project.project, "branch", claimed_ref, ancestor)
    assert git(project.project, "rev-parse", claimed_ref) == ancestor
    assert ancestor.startswith(claimed_ref)  # the target DOES begin with the name
    assert verify.is_ancestor(project.project, claimed_ref, task.baseline_commit)

    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", claimed_ref)
    (project.project / "src.txt").write_text("review fixes\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}

    assert verify._canonical_commit_oid(project.project, claimed_ref) is None
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_bundle_below_floor_abbreviation_is_refused(project):
    """Characterizes the deliberate 7-character floor on the bundle path: an
    abbreviation git itself resolves is still refused when it is shorter than
    ``_OBJECT_ID``'s floor. That 7 is the gate's own constant, set where git's
    auto abbreviation bottoms out (``core.abbrev`` defaults to ``auto``, which
    scales with repository size and clamps upward to 7 only for small repos, so
    there is no fixed default to mirror). The stamp is ``git rev-parse HEAD`` output by
    contract, so the floor costs a well-behaved session nothing, and
    accepting shorter claims would re-admit prefix collisions the gate cannot
    distinguish from drift. The refusal is the floor's doing, not an
    unresolvable string — the premise assertion below pins that.

    Ablation: relax ``_OBJECT_ID``'s length floor from 7 to 4 and the claim
    canonicalizes to the ancestor, buys the relaxation leg, and the attempt
    passes. That mutation reddens no other test in the suite, and none of the
    ref-refusal tests above redden under it.
    """
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "story-work.txt").write_text("stories 1.1-1.3\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))

    claimed = ancestor[:6]
    assert git(project.project, "rev-parse", claimed) == ancestor  # git resolves it
    assert verify.is_ancestor(project.project, claimed, task.baseline_commit)

    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", claimed)
    (project.project / "src.txt").write_text("review fixes\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}

    assert verify._canonical_commit_oid(project.project, claimed) is None
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_bundle_foreign_baseline_still_fails(project):
    """The bundle relaxation is ancestor-only: a baseline unknown to (or
    diverged from) the unit's history still fails the gate."""
    task = make_bundle_task(project, dw_ids=("DW-1",))
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", "0" * 40)
    (project.project / "src.txt").write_text("changed\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "baseline" in out.reason


def test_verify_dev_bundle_ancestor_probe_git_failure_stays_strict(project, monkeypatch):
    """A git failure inside the ancestor probe (e.g. a timeout, which surfaces
    as GitError since #156's `_run_git` translation) must read as
    not-an-ancestor and fail the gate closed — never propagate out of
    `_verify_shared_gates` and crash the run. Baseline canonicalization is an
    earlier escalation boundary, so the injection targets ``merge-base``.

    Ablation: delete the ``except (OSError, GitError)`` guard in ``is_ancestor``;
    the timeout propagates instead of reading as false and this test errors.
    """
    ancestor = verify.rev_parse_head(project.project)
    (project.project / "story-work.txt").write_text("stories 1.1-1.3\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "story work")
    task = make_bundle_task(project, dw_ids=("DW-1",))
    sp = project.implementation_artifacts / "spec-1-1-a.md"
    write_spec(sp, "in-review", ancestor)
    (project.project / "src.txt").write_text("review fixes\n")
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "dw_ids": ["DW-1"]}

    real_run = verify.subprocess.run

    def timing_out_merge_base(cmd, **kwargs):
        if cmd[3] == "merge-base":
            return _timing_out_run(cmd, **kwargs)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", timing_out_merge_base)
    assert verify.is_ancestor(project.project, ancestor, task.baseline_commit) is False
    out = verify.verify_dev_bundle(task, project, rj)
    assert not out.ok and "baseline" in out.reason


def test_verify_dev_bundle_ledger_only_counts_as_real_work(project):
    """Same false-negative as verify_dev (KNOWN-BUG-ledger-only-story-false-no-
    changes.md), on the bundle path: a dw-bundle's entire authorized diff is
    the ledger reconciliation itself, with no sprint-status entry to touch."""
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", task.baseline_commit)
    bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
    rj = {"workflow": "auto-dev", "spec_file": str(sp)}
    out = verify.verify_dev_bundle(task, project, rj)
    assert out.ok


# ------------------------------------------------------------ verify_dev_stories


def make_stories_task(paths, story_key="1"):
    task = StoryTask(story_key=story_key, epic=0)
    task.baseline_commit = verify.rev_parse_head(paths.project)
    return task


def write_story(spec_folder, story_id, slug, status, baseline):
    d = spec_folder / "stories"
    d.mkdir(parents=True, exist_ok=True)
    sp = d / f"{story_id}-{slug}.md"
    write_spec(sp, status, baseline)
    return sp


def test_verify_dev_stories_happy_no_sprint_gate(project):
    # No sprint-status file exists at all — stories mode has no sprint board, so
    # the sprint-status gate that verify_dev enforces is dropped here.
    assert not project.sprint_status.is_file()
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "user-auth", "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert out.ok
    assert task.spec_file == str(sp)  # set to the id-keyed resolution


def test_verify_dev_stories_composite_id(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "3-2")
    sp = write_story(spec_folder, "3-2", "user-auth", "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert out.ok and task.spec_file == str(sp)


def test_verify_dev_stories_pending_retry(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    out = verify.verify_dev_stories(
        task, project, dev_result(spec_folder / "ghost.md"), spec_folder=spec_folder
    )
    assert not out.ok and out.retryable and "no story spec found" in out.reason


def test_verify_dev_stories_ambiguous_retry(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "one", "done", task.baseline_commit)
    write_story(spec_folder, "1", "two", "done", task.baseline_commit)
    out = verify.verify_dev_stories(
        task, project, {"workflow": "auto-dev"}, spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "ambiguous story file match" in out.reason


def test_verify_dev_stories_sentinel_retry(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "unresolved", "blocked", task.baseline_commit)
    out = verify.verify_dev_stories(
        task, project, {"workflow": "auto-dev"}, spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "sentinel" in out.reason


def test_verify_dev_stories_wrong_status(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "draft", task.baseline_commit)
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "expected 'done'" in out.reason


def test_verify_dev_stories_review_enabled_expects_in_review(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=True
    )
    assert not out.ok and "expected 'in-review'" in out.reason


def test_verify_dev_stories_wrong_workflow(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    rj = {"workflow": "quick-dev", "spec_file": str(sp)}
    out = verify.verify_dev_stories(
        task, project, rj, spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "auto-dev" in out.reason


def test_verify_dev_stories_lying_baseline(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", "deadbeef" * 5)
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_stories_no_changes(project):
    # NO_VCS baseline skips the mismatch check; everything committed -> proof-of-
    # work fails since there are no changes vs the orchestrator baseline.
    spec_folder = project.planning_artifacts / "epic-a"
    sp = write_story(spec_folder, "1", "x", "done", "NO_VCS")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "artifacts")
    task = make_stories_task(project, "1")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "no changes" in out.reason


def test_verify_dev_stories_whitespace_story_key(project):
    # A story_key with stray whitespace must resolve identically to its trimmed id:
    # the resolver normalizes via str().strip(), and the filename-prefix check must
    # use the same normalized id (else a spurious "does not match id" retry).
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, " 1 ")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert out.ok and task.spec_file == str(sp)


def test_verify_dev_stories_ledger_only_counts_as_real_work(project):
    """T3 regression: a stories-mode story whose entire authorized diff is
    ledger/spec reconciliation under implementation_artifacts (e.g. deferred-work.md)
    must pass proof-of-work, not false-negative "no changes". Guards the file-granular
    exclude port off #79 — the old whole-folder artifact exclusion swallowed the
    ledger, re-introducing KNOWN-BUG-ledger-only-story-false-no-changes.md in stories
    mode (verify_dev_exclude_relpaths excludes only the session's own spec +
    sprint-status, so sibling ledger content counts)."""
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    # The ONLY real change since baseline is the ledger under implementation_artifacts;
    # the story's own spec (under the spec folder's stories/) is excluded either way.
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("### DW-1: reconciled\n\nstatus: done\n")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert out.ok


def test_verify_dev_stories_spec_only_change_outside_artifacts_is_not_work(project):
    # spec folder OUTSIDE the artifact dirs: the story record + stories.yaml must
    # still not count as implementation work (the _stories_relpaths exclusion),
    # so a story that only wrote its spec fails proof-of-work.
    spec_folder = project.project / "docs" / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    (spec_folder / "stories.yaml").write_text("- id: '1'\n  title: t\n  description: d\n")
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "no changes" in out.reason
    # real code alongside the spec -> proof-of-work passes
    (project.project / "src.txt").write_text("real work\n")
    out2 = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert out2.ok


@pytest.mark.parametrize("refused", ["project", "spec_folder"])
def test_stories_relpaths_is_empty_when_resolution_is_uncertain(project, monkeypatch, refused):
    """An uncertain observation supplies no story excludes. Ablation target: narrow
    `_stories_relpaths`' resolution guard back to `ValueError`, and either refusal
    row raises instead of returning the documented empty tuple."""
    spec_folder = project.planning_artifacts / "epic-a"
    target = project.project if refused == "project" else spec_folder
    refuse_to_resolve(monkeypatch, target)

    assert verify._stories_relpaths(project.project, spec_folder) == ()


def test_verify_dev_stories_plan_halt_expects_ready_for_dev(project):
    # plan-halt leg: the spec is at ready-for-dev (the plan), not done, and there
    # is NO code change — proof-of-work is skipped and the plan spec is recorded.
    # Post-baseline stories bookkeeping is excluded from the observation too.
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "ready-for-dev", task.baseline_commit)
    (spec_folder / "stories.yaml").write_text("stories: []\n", encoding="utf-8")
    write_story(spec_folder, "2", "sibling", "ready-for-dev", task.baseline_commit)
    (project.repo_root / "engine-owned.txt").write_text(
        "orchestrator bookkeeping\n", encoding="utf-8"
    )
    out = verify.verify_dev_stories(
        task,
        project,
        {"workflow": "auto-dev", "plan_halt": True},
        spec_folder=spec_folder,
        review_enabled=False,
        plan_halt=True,
        engine_written=("engine-owned.txt",),
    )
    assert out.ok  # no code change required for a plan
    assert task.spec_file == str(sp)
    assert out.plan_halt_zero_diff is True


def test_verify_dev_stories_plan_halt_observes_a_non_zero_diff(project):
    """The skipped gate is observed even when it would have passed: the marker
    still authorizes the halt, while the independent observation reports residue.

    Ablation: replace the skipped-proof observation with a constant clean answer
    and this fails without changing plan-halt acceptance.
    """
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "x", "ready-for-dev", task.baseline_commit)
    (project.repo_root / "src.txt").write_text("changed during planning\n", encoding="utf-8")

    out = verify.verify_dev_stories(
        task,
        project,
        {"workflow": "auto-dev", "plan_halt": True},
        spec_folder=spec_folder,
        review_enabled=False,
        plan_halt=True,
    )

    assert out.ok
    assert out.plan_halt_zero_diff is False


def test_verify_dev_stories_plan_halt_untracked_fault_is_unknown(project, monkeypatch):
    """A bookkeeping probe fault cannot reject an otherwise valid plan halt; the
    returned observation is unknown so the engine can journal JSON null.

    Ablation: delete `_changes_since`'s untracked `GitError` normalization and
    this still passes only if the outer skipped-proof observer catches it; remove
    that catch as well and the fault escapes. The helper-level sibling pins the
    normalization itself.
    """
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "x", "ready-for-dev", task.baseline_commit)

    def boom(_repo):
        raise verify.GitError("untracked enumeration failed")

    monkeypatch.setattr(verify, "untracked_files", boom)
    out = verify.verify_dev_stories(
        task,
        project,
        {"workflow": "auto-dev", "plan_halt": True},
        spec_folder=spec_folder,
        review_enabled=False,
        plan_halt=True,
    )

    assert out.ok
    assert out.plan_halt_zero_diff is None


def test_verify_dev_stories_plan_halt_rejects_non_plan_status(project):
    # a plan-halt leg that did not reach ready-for-dev (still draft) is a retry
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "x", "draft", task.baseline_commit)
    out = verify.verify_dev_stories(
        task,
        project,
        {"workflow": "auto-dev", "plan_halt": True},
        spec_folder=spec_folder,
        review_enabled=False,
        plan_halt=True,
    )
    assert not out.ok and "expected 'ready-for-dev'" in out.reason


def test_verify_dev_stories_plan_halt_requires_marker(project):
    # plan_halt=True but the result.json carries NO plan_halt marker: a
    # died-mid-flight ready-for-dev must not pass as a successful plan leg.
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    write_story(spec_folder, "1", "x", "ready-for-dev", task.baseline_commit)
    out = verify.verify_dev_stories(
        task,
        project,
        {"workflow": "auto-dev"},  # no plan_halt marker
        spec_folder=spec_folder,
        review_enabled=False,
        plan_halt=True,
    )
    assert not out.ok and "no plan_halt marker" in out.reason
    assert out.plan_halt_zero_diff is None


def test_plan_halt_status_matches_devcontract():
    # verify keeps PLAN_HALT_STATUS as a literal to avoid a verify<-devcontract
    # import cycle; guard the two copies from drifting.
    from bmad_loop import devcontract

    assert verify.PLAN_HALT_STATUS == devcontract.PLAN_HALT_STATUS


def test_verify_review_stories_no_sprint_gate(project):
    # verify_review_stories checks spec == done + verify commands, no sprint gate.
    assert not project.sprint_status.is_file()
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    task.spec_file = str(sp)
    assert verify.verify_review_stories(task, project, Policy()).ok


def test_verify_review_stories_non_done_retries(project):
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "in-review", task.baseline_commit)
    task.spec_file = str(sp)
    out = verify.verify_review_stories(task, project, Policy())
    assert not out.ok and "expected 'done'" in out.reason


def test_verify_review_stories_non_utf8_spec_retries(project):
    """A spec that became undecodable mid-run must produce a clean retry (status
    reads as ""), not a UnicodeDecodeError crash of review verification."""
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    sp.write_bytes(b"\xff\xfe\x00\x01 not utf-8 \x80\x81")
    task.spec_file = str(sp)
    out = verify.verify_review_stories(task, project, Policy())
    assert not out.ok and "expected 'done'" in out.reason


# --- verify_dev_tickets / verify_review_tickets (BMAD v7 ticket plans) ---------


def make_ticket_task(paths, story_key="epic-a/7"):
    task = StoryTask(story_key=story_key, epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.project)
    return task


_NO_TICKET = object()


def write_ticket_plan(
    paths,
    status: str,
    *,
    ticket: object = "7",
    baseline: str | None = None,
    operator_actions: list[str] | None = None,
    name: str = "story-login-plan.md",
) -> Path:
    """Write a v7 build plan under the initiative's epic folder. ``ticket`` is the
    RAW YAML spelling of the `ticket:` value (``"7"``, ``"'7'"``, ``'"7"'``) so a
    test controls whether it parses as an int or a string; ``_NO_TICKET`` omits
    the key. Bytes, not text, so Windows writes the same LF frontmatter."""
    folder = paths.planning_artifacts / "init-a" / "epic-a"
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if ticket is not _NO_TICKET:
        lines.append(f"ticket: {ticket}")
    lines.append(f"status: {status}")
    if baseline is not None:
        lines.append(f"baseline_revision: '{baseline}'")
    if operator_actions is not None:
        lines.append("operator_actions:" if operator_actions else "operator_actions: []")
        lines.extend(f"  - {a}" for a in operator_actions)
    lines += ["---", "", "# plan", ""]
    plan = folder / name
    plan.write_bytes("\n".join(lines).encode("utf-8"))
    return plan


def _real_work(paths) -> None:
    (paths.project / "src.txt").write_bytes(b"changed\n")


def test_verify_dev_tickets_accepts_built(project):
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built", baseline=task.baseline_commit)
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(plan), plan=plan, ticket_id="7")

    assert out.ok, out.reason
    assert task.spec_file == str(plan)


@pytest.mark.parametrize(
    "rj_shape",
    ["no spec_file", "relative spelling"],
)
def test_verify_dev_tickets_reads_the_binding_when_the_result_agrees(project, rj_shape):
    """A result naming no file is read against the bound plan, and a relative
    spelling that resolves to the plan is the same file, not "another file"."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built")
    _real_work(project)
    if rj_shape == "no spec_file":
        rj: dict[str, object] = {"workflow": "auto-dev"}
    else:
        rj = {"workflow": "auto-dev", "spec_file": plan.relative_to(project.project).as_posix()}

    out = verify.verify_dev_tickets(task, project, rj, plan=plan, ticket_id="7")

    assert out.ok, out.reason
    assert task.spec_file == str(plan)


@pytest.mark.parametrize("status", ["done", "in-review"])
def test_verify_dev_tickets_rejects_done_from_dev(project, status):
    """A v7 build finishes at `built` and the orchestrator owns `done`: a dev
    session that marked its own plan `done` (or stopped at `in-review`) is an
    ordinary wrong-status retry, never an escalation."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, status)
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(plan), plan=plan, ticket_id="7")

    assert not out.ok and out.retryable and not out.contradiction
    assert f"spec status is '{status}', expected 'built'" in out.reason
    assert task.spec_file is None


@pytest.mark.parametrize(
    "raw, ticket_id, passes",
    [
        ("7", "7", True),  # YAML int
        ("'7'", "7", True),  # single-quoted string
        ('"7"', "7", True),  # double-quoted string
        ("7", " 7 ", True),  # the bound id is normalized the same way
        ("8", "7", False),
        (_NO_TICKET, "7", False),
        ("", "7", False),  # bare `ticket:` is YAML null -> no id
        ("true", "true", False),  # a boolean is no id, as upstream reads it
        ("2a", "2a", True),
        ("'bug-x'", "bug-x", True),
        ("2a", "2b", False),
    ],
)
def test_verify_dev_tickets_ticket_id_compared_as_upstream(project, raw, ticket_id, passes):
    """The plan's `ticket:` binds by upstream's id key, not by `str()` spelling:
    a bare `7` and a quoted `'7'` are the same ticket. A mismatch or a missing
    id is a fixable retry (one frontmatter field)."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built", ticket=raw)
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(plan), plan=plan, ticket_id=ticket_id)

    if passes:
        assert out.ok, out.reason
    else:
        assert not out.ok and out.retryable and out.fixable is True
        assert "names ticket" in out.reason and f"expected {ticket_id!r}" in out.reason


def test_verify_dev_tickets_non_ascii_digit_id_retries(project):
    """`str.isdigit()` accepts Unicode digits `int()` rejects (superscript two):
    the id key follows upstream's ASCII `ID_RE`, so `ticket: '²'` is a mismatched
    stem that retries, never a ValueError out of the gate."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built", ticket="'²'")
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(plan), plan=plan, ticket_id="7")

    assert not out.ok and out.retryable


def test_verify_dev_tickets_plan_halt_requires_marker(project):
    """A plan-halt leg expects `ready-for-dev`, skips proof-of-work (only the plan
    was written), and demands devcontract's `plan_halt` marker so a
    died-mid-flight `ready-for-dev` cannot pass as a successful plan."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "ready-for-dev", baseline=task.baseline_commit)

    no_marker = verify.verify_dev_tickets(
        task, project, {"workflow": "auto-dev"}, plan=plan, ticket_id="7", plan_halt=True
    )
    assert not no_marker.ok and no_marker.retryable
    assert "no plan_halt marker" in no_marker.reason
    assert no_marker.plan_halt_zero_diff is None
    assert task.spec_file is None

    out = verify.verify_dev_tickets(
        task,
        project,
        {"workflow": "auto-dev", "plan_halt": True},
        plan=plan,
        ticket_id="7",
        plan_halt=True,
    )
    assert out.ok, out.reason  # no code change required for a plan
    assert out.plan_halt_zero_diff is True
    assert out.park_proof_skipped is False
    assert task.spec_file == str(plan)


def test_verify_dev_tickets_plan_halt_rejects_built(project):
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built")
    _real_work(project)

    out = verify.verify_dev_tickets(
        task,
        project,
        {"workflow": "auto-dev", "plan_halt": True},
        plan=plan,
        ticket_id="7",
        plan_halt=True,
    )

    assert not out.ok and out.retryable
    assert "expected 'ready-for-dev'" in out.reason


def test_verify_dev_tickets_park_requires_actions(project):
    """`awaiting-operator` is accepted only under the engine's park flag, and
    only with a usable action list (fixable retry otherwise) — the same gate
    `verify_dev` applies."""
    task = make_ticket_task(project)
    _real_work(project)

    bare = write_ticket_plan(project, "awaiting-operator")
    out = verify.verify_dev_tickets(
        task, project, dev_result(bare), plan=bare, ticket_id="7", operator_park=True
    )
    assert not out.ok and out.retryable and out.fixable is True
    assert "operator_actions" in out.reason

    parked = write_ticket_plan(project, "awaiting-operator", operator_actions=["publish DNS"])
    out = verify.verify_dev_tickets(
        task, project, dev_result(parked), plan=parked, ticket_id="7", operator_park=True
    )
    assert out.ok, out.reason
    assert out.park_proof_skipped is False  # park not asserted: proof-of-work still ran
    assert task.spec_file == str(parked)

    task.spec_file = None
    off = verify.verify_dev_tickets(task, project, dev_result(parked), plan=parked, ticket_id="7")
    assert not off.ok and off.retryable
    assert "'awaiting-operator', expected 'built'" in off.reason
    assert task.spec_file is None


def test_verify_dev_tickets_asserted_park_waives_proof_of_work(project):
    """An asserted park (the result's strict `park_asserted: True`) waives the
    proof-of-work gate exactly as `verify_dev`'s does, and records the waiver."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "awaiting-operator", operator_actions=["publish DNS"])

    unasserted = verify.verify_dev_tickets(
        task, project, dev_result(plan), plan=plan, ticket_id="7", operator_park=True
    )
    assert not unasserted.ok and "no changes" in unasserted.reason

    out = verify.verify_dev_tickets(
        task,
        project,
        dev_result(plan, park_asserted=True),
        plan=plan,
        ticket_id="7",
        operator_park=True,
    )
    assert out.ok, out.reason
    assert out.park_proof_skipped is True and out.park_zero_diff is True


@pytest.mark.parametrize("operator_park", [False, True])
def test_verify_dev_tickets_dropped_escalates(project, operator_park):
    """A plan a human `dropped` while its session ran is a CRITICAL contradiction:
    no retry can build a dropped ticket.

    Ablation: delete the `status == PLAN_DROPPED` arm in `verify_dev_tickets` and
    the plan falls through to the ordinary status gate, which RETRIES
    ("expected 'built'") — so this asserts `not out.retryable`, the CRITICAL
    severity and `contradiction`, never merely `not out.ok`."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "dropped", operator_actions=["x"])
    _real_work(project)

    out = verify.verify_dev_tickets(
        task, project, dev_result(plan), plan=plan, ticket_id="7", operator_park=operator_park
    )

    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL" and out.contradiction is True
    assert not out.fixable
    assert "dropped" in out.reason and str(plan) in out.reason
    assert task.spec_file is None


def test_verify_dev_tickets_claimed_other_file_retries(project):
    """The plan is the orchestrator's binding: a result naming another (existing)
    plan retries rather than being read in its place."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built")
    other = write_ticket_plan(project, "built", name="story-other-plan.md")
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(other), plan=plan, ticket_id="7")

    assert not out.ok and out.retryable and not out.contradiction
    assert "is bound to plan" in out.reason and str(other) in out.reason
    assert task.spec_file is None


@pytest.mark.parametrize("prefix", list(verify.FALLBACK_RESULT_PREFIXES))
def test_verify_dev_tickets_fallback_result_escalates(project, prefix):
    """A session that could not resolve its ticket writes a no-spec fallback
    result; its block is already CRITICAL and re-dispatching cannot resolve it,
    so the gate escalates instead of retrying. The fallback need not exist on
    disk — the name alone selects the arm."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built")
    fallback = project.implementation_artifacts / f"{prefix}x.md"
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(fallback), plan=plan, ticket_id="7")

    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL"
    assert "fallback result" in out.reason and fallback.name in out.reason


def test_verify_dev_tickets_missing_plan_retries(project):
    task = make_ticket_task(project)
    plan = project.planning_artifacts / "init-a" / "epic-a" / "ghost-plan.md"

    out = verify.verify_dev_tickets(
        task, project, {"workflow": "auto-dev"}, plan=plan, ticket_id="7"
    )

    assert not out.ok and out.retryable
    assert "bound ticket plan does not exist" in out.reason


def test_verify_dev_tickets_no_proof_of_work_retries(project):
    """The plan is excluded from proof-of-work as the gate's spec path, so a plan
    at `built` with no other change since baseline is "no changes"."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built", baseline=task.baseline_commit)

    out = verify.verify_dev_tickets(task, project, dev_result(plan), plan=plan, ticket_id="7")

    assert not out.ok and out.retryable
    assert "no changes" in out.reason
    assert task.spec_file is None


def test_verify_dev_tickets_still_faces_the_shared_gates(project):
    """Workflow tag and baseline match are the shared gates, unchanged here."""
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built")
    _real_work(project)
    wrong = verify.verify_dev_tickets(
        task,
        project,
        {"workflow": "quick-dev", "spec_file": str(plan)},
        plan=plan,
        ticket_id="7",
    )
    assert not wrong.ok and "auto-dev" in wrong.reason

    lying = write_ticket_plan(project, "built", baseline="deadbeef" * 5)
    out = verify.verify_dev_tickets(task, project, dev_result(lying), plan=lying, ticket_id="7")
    assert not out.ok and "does not match" in out.reason


@pytest.mark.parametrize("board", [None, "backlog"])
def test_verify_dev_tickets_has_no_board_gate(project, board):
    """Tickets mode has no sprint board: the plan's own status is the record, so
    the gate passes whether the board is absent or holds a contradicting row for
    the story key.

    Ablation: add a `story_status(paths.sprint_status, task.story_key)` check
    (as `verify_dev` makes) to `verify_dev_tickets` and both rows fail — absent
    board reads `None`, the stale row reads `backlog`."""
    if board is None:
        assert not project.sprint_status.is_file()
    else:
        write_sprint(project, {"epic-a/7": board})
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, "built", baseline=task.baseline_commit)
    _real_work(project)

    out = verify.verify_dev_tickets(task, project, dev_result(plan), plan=plan, ticket_id="7")

    assert out.ok, out.reason


def _reviewed_ticket(project, status, **kw):
    task = make_ticket_task(project)
    plan = write_ticket_plan(project, status, **kw)
    task.spec_file = str(plan)
    return task, plan


def test_verify_review_tickets_accepts_built(project):
    """A ticket review leaves the plan where the build left it; `done` is the
    orchestrator's, after this gate. A plan that ENTERED at `done` stays there."""
    task, _ = _reviewed_ticket(project, "built")
    assert verify.verify_review_tickets(task, project, Policy()).ok

    task, _ = _reviewed_ticket(project, "done")
    assert verify.verify_review_tickets(task, project, Policy(), entered_status="done").ok


def test_verify_review_tickets_done_when_entered_built_retries(project):
    """A review that marked the plan `done` itself moved it FORWARD — not a
    regression, so an ordinary retry rather than a contradiction."""
    task, plan = _reviewed_ticket(project, "done")

    out = verify.verify_review_tickets(task, project, Policy())

    assert not out.ok and out.retryable and not out.contradiction
    assert out.reason == f"plan status is 'done', expected 'built': {plan}"


def test_verify_review_tickets_needs_a_recorded_plan(project):
    task = make_ticket_task(project)
    out = verify.verify_review_tickets(task, project, Policy())
    assert not out.ok and out.retryable and "no spec file recorded" in out.reason


@pytest.mark.parametrize(
    "entered, now",
    [("built", "in-progress"), ("built", "in-review"), ("built", "draft"), ("done", "built")],
)
def test_verify_review_tickets_monotonic(project, entered, now):
    """The board's sign-off-regression arm, rebuilt as a monotonic read-back of
    the plan: a status strictly earlier in `PLAN_STATUS_ORDER` than the review's
    entry status is the review walking the ticket backward, and escalates as a
    contradiction.

    Ablation: delete the `_is_plan_regression` arm in `verify_review_tickets` (or
    make `_is_plan_regression` return False) and it retries instead — so it
    asserts `not out.retryable` and `contradiction`."""
    task, _ = _reviewed_ticket(project, now)

    out = verify.verify_review_tickets(task, project, Policy(), entered_status=entered)
    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL" and out.contradiction is True
    assert f"back from {entered!r} to {now!r}" in out.reason
    assert "docs/escalations-guide.md" in out.reason
    assert "retry" not in out.reason


@pytest.mark.parametrize(
    "entered, now",
    [
        ("built", "blocked"),  # outside the lifecycle order
        ("built", "bogus"),  # an unknown token
        ("bogus", "in-progress"),  # an unknown entry status
    ],
)
def test_verify_review_tickets_outside_the_order_is_a_plain_retry(project, entered, now):
    """Conservative like `_is_signoff_regression`: a token outside
    `PLAN_STATUS_ORDER` on either side never escalates."""
    task, _ = _reviewed_ticket(project, now)

    out = verify.verify_review_tickets(task, project, Policy(), entered_status=entered)

    assert not out.ok and out.retryable and out.contradiction is False


@pytest.mark.parametrize("shape", ["blank status", "non-utf8"])
def test_verify_review_tickets_unreadable_status_is_a_plain_retry(project, shape):
    """`""` is `PLAN_STATUS_ORDER[0]`, so a plan read as no status (a blank
    `status:`, bytes that do not decode) would rank below the entry status. It is
    a read fault, not a review walking the ticket back: retry, never a CRITICAL
    contradiction. Ablation: dropping the `not status` guard in
    `_is_plan_regression` escalates both shapes."""
    task, plan = _reviewed_ticket(project, "built")
    if shape == "blank status":
        write_ticket_plan(project, "''")
    else:
        plan.write_bytes(b"\xff\xfe\x00\x01 not utf-8 \x80\x81")

    out = verify.verify_review_tickets(task, project, Policy())

    assert not out.ok and out.retryable and out.contradiction is False


@pytest.mark.parametrize("entered", ["built", "done"])
def test_verify_review_tickets_dropped_is_contradiction(project, entered):
    """A plan dropped during its review escalates as a contradiction from either
    entry status: a withdrawn ticket has nothing to land."""
    task, plan = _reviewed_ticket(project, "dropped")

    out = verify.verify_review_tickets(task, project, Policy(), entered_status=entered)

    assert not out.ok and not out.retryable
    assert out.severity == "CRITICAL" and out.contradiction is True
    assert "dropped" in out.reason and str(plan) in out.reason


def test_verify_review_tickets_park(project):
    """`awaiting-operator` under the engine's park flag clears the actions gate and
    then reaches the verify commands (none configured -> pass); without the flag
    it is an ordinary wrong-status retry."""
    task, _ = _reviewed_ticket(project, "awaiting-operator", operator_actions=["publish DNS"])
    assert verify.verify_review_tickets(task, project, Policy(), operator_park=True).ok

    off = verify.verify_review_tickets(task, project, Policy())
    assert not off.ok and off.retryable and off.contradiction is False
    assert "'awaiting-operator', expected 'built'" in off.reason

    task, _ = _reviewed_ticket(project, "awaiting-operator", operator_actions=[])
    bare = verify.verify_review_tickets(task, project, Policy(), operator_park=True)
    assert not bare.ok and bare.retryable and bare.fixable is True
    assert "operator_actions" in bare.reason


def test_verify_review_tickets_runs_the_verify_commands(project):
    """A plan at the expected status is not the whole gate: the configured verify
    commands still decide it."""
    task, _ = _reviewed_ticket(project, "built")
    pol = Policy(verify=VerifyPolicy(commands=(_FAIL,)))

    out = verify.verify_review_tickets(task, project, pol)

    assert not out.ok


def test_ticket_gate_literals_mirror_devcontract():
    # verify keeps these literal to avoid a verify<-devcontract import cycle;
    # guard the copies from drifting (as test_plan_halt_status_matches_devcontract).
    from bmad_loop import devcontract

    assert verify.PLAN_BUILT == devcontract.BUILT
    assert verify.PLAN_DONE == devcontract.DONE
    assert verify.PLAN_DROPPED == devcontract.DROPPED
    assert verify.FALLBACK_RESULT_PREFIXES == devcontract.FALLBACK_RESULT_PREFIXES


def test_verify_review_bundle_ledger_gate(project):
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)

    bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "open"})
    out = verify.verify_review_bundle(task, project, Policy())
    assert not out.ok and out.fixable and "DW-2" in out.reason and "DW-1" not in out.reason

    bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
    assert verify.verify_review_bundle(task, project, Policy()).ok


def test_verify_review_bundle_missing_entry_fails(project):
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)
    bundle_ledger(project, {"DW-1": "done 2026-06-11"})  # DW-2 absent entirely
    out = verify.verify_review_bundle(task, project, Policy())
    assert not out.ok and out.fixable and "DW-2" in out.reason


def test_verify_shared_gates_oserror_degrades_to_retry(project, monkeypatch):
    """An unreadable spec at the dev gate is a retryable outcome, not a whole-run
    crash: the dev skill is still rewriting the spec this gate reads back, so a
    transient OSError has a designed producer. The reason must name the read fault
    — degrading to frontmatter {} would read as status "" and send a repair
    session after a status bug that does not exist."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("changed\n")
    fault_read_text(monkeypatch, sp)

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and out.retryable and not out.fixable
    assert "spec unreadable" in out.reason and "PermissionError" in out.reason
    assert "spec status is" not in out.reason  # never masquerades as a status mismatch


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_oserror_degrades_to_retry(project, monkeypatch, mode):
    """Same degrade at all three review gates."""
    if mode == "review":
        write_sprint(project, {"1-1-a": "done"})
        task = make_task(project)
        sp = spec_path(project, "1-1-a")
        write_spec(sp, "done", task.baseline_commit)
        gate = verify.verify_review
    elif mode == "review_stories":
        task = make_stories_task(project, "1")
        sp = write_story(
            project.planning_artifacts / "epic-a", "1", "x", "done", task.baseline_commit
        )
        gate = verify.verify_review_stories
    else:
        task = make_bundle_task(project)
        sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
        write_spec(sp, "done", task.baseline_commit)
        bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
        gate = verify.verify_review_bundle
    task.spec_file = str(sp)
    fault_read_text(monkeypatch, sp)

    out = gate(task, project, Policy())
    assert not out.ok and out.retryable
    assert "spec unreadable" in out.reason and "PermissionError" in out.reason
    assert "expected 'done'" not in out.reason


def _review_gate_at_done(project, mode):
    """A task+spec each review gate accepts, so the only thing left to decide the
    outcome is the verify commands. Mirrors the mode fan-out beside it."""
    if mode == "review":
        write_sprint(project, {"1-1-a": "done"})
        task = make_task(project)
        sp = spec_path(project, "1-1-a")
        write_spec(sp, "done", task.baseline_commit)
        gate = verify.verify_review
    elif mode == "review_stories":
        task = make_stories_task(project, "1")
        sp = write_story(
            project.planning_artifacts / "epic-a", "1", "x", "done", task.baseline_commit
        )
        gate = verify.verify_review_stories
    else:
        task = make_bundle_task(project)
        sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
        write_spec(sp, "done", task.baseline_commit)
        bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
        gate = verify.verify_review_bundle
    task.spec_file = str(sp)
    return task, gate


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_run_commands_in_repo_root(project, tmp_path, mode):
    """`[verify] commands` run in the git root, not the BMAD project root (#695).

    The two are the same path everywhere except under an explicit `repo_root:` (in
    place, or under worktree isolation with the project nested inside it, where
    `ProjectPaths.rebased` keeps the project's offset in the mount — DW-379) — and the
    `project` fixture sets no `repo_root`, so no pre-existing row can tell the two
    apart. These three gates were the sole
    callers running the commands in `paths.project`; the dev side and
    `cli._reverify` both already used `repo_root`.

    Pinned from BOTH directions on purpose: a marker only the repo root holds
    must pass AND a marker only the project holds must fail. The positive probe
    identifies `repo_root`; the negative probe rules out `project` explicitly.

    It does NOT pin the other half of the split. The artifact reads resolve
    through `paths.sprint_status` / `paths.deferred_work` (derived from
    `implementation_artifacts`) and an absolute `task.spec_file`, none of which
    `dataclasses.replace(..., repo_root=...)` moves — so no ablation here can
    redden on them, and this row must not be read as evidence they stayed
    project-rooted.

    `repo_root` is a bare directory, not a git repo, deliberately: these three
    gates run no git in that root at all — only `subprocess.run(cwd=...)` — so a
    plain dir is the honest fixture. Turning it into a real repo would let a
    regression that started shelling out to git there pass unnoticed.

    The two markers and their RELATIVE probes come from `conftest`
    (`plant_root_markers`, `REPO_ROOT_MARKER_CMD`, `PROJECT_MARKER_CMD`) rather
    than being built here: the four other unpinned `[verify] commands` callers
    (both `Engine._verify_commands_with_results` stages, both `cli._reverify`
    call sites) are graded by the same two-direction probe, and a re-derived
    fixture would let one of those rows quietly ask a different question.

    INVERSE ablation: restore the pre-#695 root — `verify_commands_outcome(policy,
    paths.project)` in `_verify_review_commands` — and all three modes fail on the
    FIRST assertion, the repo-root marker going missing, before the refusal leg is
    reached. The gate here is a cwd choice rather than a check, so deleting code
    cannot reproduce the bug; only putting the old root back does."""
    repo_root = tmp_path / "code-root"
    repo_root.mkdir()
    plant_root_markers(repo_root=repo_root, project=project.project)
    paths = dataclasses.replace(project, repo_root=repo_root)
    task, gate = _review_gate_at_done(project, mode)

    assert gate(task, paths, Policy(verify=VerifyPolicy(commands=(REPO_ROOT_MARKER_CMD,)))).ok

    out = gate(task, paths, Policy(verify=VerifyPolicy(commands=(PROJECT_MARKER_CMD,))))
    assert not out.ok and "verify command failed" in out.reason


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_classify_against_the_root_they_run_in(
    project, tmp_path, monkeypatch, mode
):
    """The cwd is forwarded TWICE, and the row above pins only the first hop.

    `verify_commands_outcome` hands its `cwd` to `run_verify_commands` (execution)
    and again to `verify_command_results_outcome` -> `env_fault_reason` ->
    `_win32_env_fault_reason`, which resolves a command's leading token as
    `cwd / token` to tell "tool missing" from "command failed". The two outcomes
    are not interchangeable: an env fault ESCALATES and pauses the run, while an
    ordinary failure is `fixable` and routes a repair session.

    The sibling row cannot see the second hop. Both its assertions are rc-based —
    `.ok`, then `"verify command failed"`, which `verify_command_results_outcome`
    reaches only AFTER `env_fault_reason` returned None for every result — so
    re-rooting the classifier alone leaves it green. Confirmed by ablation: rewriting
    the helper as `verify_command_results_outcome(run_verify_commands(policy,
    paths.repo_root), paths.project)` passed all of `test_verify.py` +
    `test_engine.py` at 818 passed / 23 skipped. On Windows that split would probe a
    relative token such as `check.cmd`, living in the code root, against the project
    dir instead, miss it, fall through to the PATH branch and escalate — pausing the
    run over a command that had merely failed.

    Spying both hops rather than asserting on `env_fault` keeps this cross-platform:
    the classifier's own behavior is already pinned by the rows beside
    `_win32_env_fault_reason`, and what was unpinned is only WHICH ROOT reaches it
    from these three gates."""
    repo_root = tmp_path / "code-root"
    repo_root.mkdir()
    paths = dataclasses.replace(project, repo_root=repo_root)
    task, gate = _review_gate_at_done(project, mode)

    seen: dict[str, Path] = {}
    real_run = verify.run_verify_commands
    real_classify = verify.verify_command_results_outcome

    def spy_run(policy, cwd):
        seen["run"] = cwd
        return real_run(policy, cwd)

    def spy_classify(results, cwd, **kwargs):
        seen["classify"] = cwd
        return real_classify(results, cwd, **kwargs)

    monkeypatch.setattr(verify, "run_verify_commands", spy_run)
    monkeypatch.setattr(verify, "verify_command_results_outcome", spy_classify)

    assert gate(task, paths, Policy(verify=VerifyPolicy(commands=(_OK,)))).ok

    # both hops, not just execution: the classifier decides escalate-vs-retry
    assert seen["run"] == repo_root
    assert seen["classify"] == repo_root


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_review_preflight_runs_in_repo_root(project, tmp_path, mode):
    """The review gates' environment preflight runs where their commands run —
    `paths.repo_root` (#695) — and `on_probes` reaches it through all three gates.
    Two-direction probe as in the row above: the repo-root marker passes, the
    project marker fails the preflight (cause "probe") before any command runs."""
    repo_root = tmp_path / "code-root"
    repo_root.mkdir()
    plant_root_markers(repo_root=repo_root, project=project.project)
    paths = dataclasses.replace(project, repo_root=repo_root)
    task, gate = _review_gate_at_done(project, mode)
    seen: list[verify.ProbeOutcome] = []

    def policy_with(probe: str) -> Policy:
        return Policy(
            verify=VerifyPolicy(commands=(_OK,)),
            environment=EnvironmentPolicy(probes=(probe,)),
        )

    assert gate(task, paths, policy_with(REPO_ROOT_MARKER_CMD), on_probes=seen.append).ok
    assert len(seen) == 1 and seen[0].ok

    out = gate(task, paths, policy_with(PROJECT_MARKER_CMD), on_probes=seen.append)
    assert not out.ok and out.env_fault and out.env_fault_cause == "probe"
    assert len(seen) == 2 and not seen[1].ok


def _break_the_check_before_the_commands(project, task, mode) -> None:
    """Fail the LAST gate check that precedes the verify commands, per mode.

    Deliberately the last one rather than the first: every gate opens on the spec
    status, so breaking that would prove only that the earliest check
    short-circuits and would leave the sprint and ledger checks — the ones that
    sit immediately in front of the commands — unexercised in all three modes.
    ``review_stories`` has no later check to break, so its spec status is the
    honest subject there."""
    if mode == "review":
        write_sprint(project, {"1-1-a": "in-progress"})
    elif mode == "review_stories":
        write_spec(Path(task.spec_file), "in-progress", task.baseline_commit)
    else:
        bundle_ledger(project, {"DW-1": "open", "DW-2": "open"})


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_hand_their_results_to_the_sink(project, mode):
    """Every review gate offers its verifier results to `on_results` — the seam
    the engine journals review-leg `verify-command-result` records through.

    Before this the three gates discarded their `CommandResult`s inside core, so a
    review pass left no per-command record and no `verify/` stream files, unlike
    the dev side. The results are handed over BEFORE classification (the order
    `Engine._verify_commands_with_results` already used), so the record exists
    whatever the classifier then decides — including an escalation that ends the
    run.

    Both commands are asserted, not just the count: the sink receives the whole
    tuple in configured order, which is what makes a record-per-command possible."""
    task, gate = _review_gate_at_done(project, mode)
    seen: list[tuple[verify.CommandResult, ...]] = []
    policy = Policy(verify=VerifyPolicy(commands=(_OK, _FAIL)))

    out = gate(task, project, policy, on_results=seen.append)

    assert not out.ok and out.fixable  # the classification is unchanged by the sink
    (results,) = seen  # called exactly once per gate invocation
    assert [r.command for r in results] == [_OK, _FAIL]
    assert [r.returncode for r in results] == [0, 1]


@pytest.mark.parametrize(
    "subject",
    [
        verify.verify_commands_outcome,
        verify._verify_review_commands,
        verify.verify_review,
        verify.verify_review_stories,
        verify.verify_review_bundle,
    ],
)
def test_review_result_sinks_are_keyword_only_with_a_default(subject):
    """The additive observation seam cannot silently bind a new positional
    argument at any layer; every existing call shape remains valid."""
    parameter = inspect.signature(subject).parameters["on_results"]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_skip_the_sink_when_they_short_circuit(project, mode):
    """A gate that refuses before reaching its commands offers nothing: nothing
    ran, so there is nothing to record.

    The distinction is load-bearing for the journal — a record claims a verifier
    pass happened — and it is why the sink is threaded through the composition
    rather than fired at the top of each gate.

    Ablation: fire the sink at the top of each gate — necessarily with an empty
    tuple, since no results exist there yet — and every mode fails here on
    `seen == []`."""
    task, gate = _review_gate_at_done(project, mode)
    _break_the_check_before_the_commands(project, task, mode)
    seen: list[tuple[verify.CommandResult, ...]] = []

    out = gate(task, project, Policy(verify=VerifyPolicy(commands=(_OK,))), on_results=seen.append)

    assert not out.ok
    assert seen == []


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_call_the_sink_with_no_commands_configured(project, mode):
    """With `[verify] commands` empty the sink is still called, with `()`.

    "The pass ran and executed nothing" and "no pass ran" are different facts, and
    only the second is signalled by never calling the sink — which is precisely
    what the short-circuit row above asserts. The engine's sink then records
    nothing and allocates no sequence for an empty tuple, so this costs no journal
    entry; what it buys is that the two cases stay distinguishable at the seam."""
    task, gate = _review_gate_at_done(project, mode)
    seen: list[tuple[verify.CommandResult, ...]] = []

    assert gate(task, project, Policy(), on_results=seen.append).ok

    assert seen == [()]


@pytest.mark.parametrize("mode", ["review", "review_stories", "review_bundle"])
def test_verify_review_gates_are_unchanged_with_no_sink(project, mode):
    """Called from core with no sink — as every pre-existing caller does — the
    gates behave exactly as before: `on_results` is keyword-with-default, and its
    absence is not a second code path.

    Both verdicts, so the row cannot be satisfied by a gate that started refusing
    (or accepting) everything."""
    task, gate = _review_gate_at_done(project, mode)

    assert gate(task, project, Policy(verify=VerifyPolicy(commands=(_OK,)))).ok

    refused = gate(task, project, Policy(verify=VerifyPolicy(commands=(_FAIL,))))
    assert not refused.ok and refused.fixable and "verify command failed" in refused.reason


@pytest.mark.parametrize("mode", ["review", "review_bundle"])
def test_verify_review_gates_read_artifacts_from_the_project_root(project, tmp_path, mode):
    """The other half of the split `_verify_review_commands` states, and the half
    the row above deliberately cannot reach: only the command `cwd` moved to
    `repo_root` — the artifacts these gates read stay project-rooted.

    It has to be a decoy rather than an ablation. `dataclasses.replace(...,
    repo_root=...)` moves nothing else, and both `paths.sprint_status` and
    `paths.deferred_work` derive from `implementation_artifacts`, so no ablation
    of the root can redden on them. Instead plant a complete artifact tree at the
    same RELATIVE path under `repo_root`, carrying statuses that would fail the
    gate, and require the gate to pass anyway: a regression that re-derived either
    artifact from `repo_root` reads the decoy and reddens here.

    `review_stories` is absent on purpose — it reads neither artifact, so there is
    nothing for a decoy to shadow.

    The decoy is followed by a positive control, because on its own it asserts only
    that a gate PASSED, which is what it would also do if the gate had stopped
    reading these artifacts altogether. Planting the same statuses in the project's
    own tree and requiring a refusal is what establishes they are load-bearing —
    the discrimination is then built here rather than borrowed from the rows that
    happen to cover each failure separately.

    The control is ablated per mode, since each mode's refusal is carried by its
    own artifact. ABLATION A1: delete the `if sprint != expected:` refusal in
    `verify_review` and `[review]` fails on `assert not refused.ok` while
    `[review_bundle]` still passes. ABLATION A2: delete the `if not_done:` refusal
    in `verify_review_bundle` and `[review_bundle]` fails there instead, `[review]`
    passing. Reddening DISJOINT params is the point — it is what shows neither
    mode's control is being carried by the other mode's gate."""
    repo_root = tmp_path / "code-root"
    rel = project.implementation_artifacts.relative_to(project.project)
    decoy_paths = dataclasses.replace(project, implementation_artifacts=repo_root / rel)
    decoy_paths.implementation_artifacts.mkdir(parents=True)

    task, gate = _review_gate_at_done(project, mode)

    # both decoys carry the status that WOULD fail this gate, so either artifact
    # resolving off repo_root is a red test rather than a silent pass
    write_sprint(decoy_paths, {"1-1-a": "in-progress"})
    bundle_ledger(decoy_paths, {"DW-1": "open", "DW-2": "open"})

    paths = dataclasses.replace(project, repo_root=repo_root)

    assert gate(task, paths, Policy()).ok

    # positive control: the SAME statuses in the project's own artifacts must
    # refuse. Without this the row above passes for a gate that reads neither file.
    write_sprint(project, {"1-1-a": "in-progress"})
    bundle_ledger(project, {"DW-1": "open", "DW-2": "open"})

    refused = gate(task, paths, Policy())

    assert not refused.ok and refused.retryable
    assert ("in-progress" if mode == "review" else "DW-1") in refused.reason


@pytest.mark.parametrize("fault", ["read_text", "metadata-3.14", "metadata-3.13"])
def test_verify_review_bundle_ledger_oserror_degrades_to_retry(project, monkeypatch, fault):
    """The ledger read is the same TOCTOU class as the spec read beside it — the
    orchestrator's own `mark_done` rewrites it between the dev and review gates.

    Three faults, one arm. `read_text` is the read refused; the two `metadata`
    rows refuse the PRESENCE PROBE (DW-267). `metadata-3.14` pins `Path.is_file`
    False for the ledger AND refuses `stat` — the Python 3.14 shape, where
    `is_file()` suppresses every OS error and answers False, so the old
    `read_text(...) if ledger.is_file() else ""` read the refusal as an empty
    ledger and the verify retried with the misleading "entries not marked done"
    verdict, fixable. `metadata-3.13` refuses `stat` alone. Ablation: restore
    `if ledger.is_file() else ""` and the `metadata-3.14` row reds with "DW-1"
    in the reason and `fixable=True`."""
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)
    bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
    ledger = project.deferred_work
    if fault == "read_text":
        fault_read_text(monkeypatch, ledger)  # spec reads fine
    else:
        if fault == "metadata-3.14":
            real = Path.is_file
            monkeypatch.setattr(
                Path,
                "is_file",
                lambda self, *a, **kw: False if self == ledger else real(self, *a, **kw),
            )
        fault_metadata_probe(monkeypatch, ledger, "stat")

    out = verify.verify_review_bundle(task, project, Policy())
    assert not out.ok and out.retryable and not out.fixable
    assert "deferred-work ledger unreadable" in out.reason and "PermissionError" in out.reason
    assert "DW-1" not in out.reason  # not the "entries not marked done" verdict


def test_verify_review_bundle_ledger_undecodable_degrades_to_retry(project):
    """The sibling the `PermissionError` row above could never cover (DW-146): this
    site caught `except OSError` alone, and `UnicodeDecodeError` is a `ValueError`,
    so undecodable bytes flew straight past a degrade arm sitting right there and
    aborted the verify instead of retrying it. The outcome must be the SAME shape as
    the OSError row — retryable, not fixable — and name the fault so an operator
    knows the ledger is unreadable rather than incomplete.
    Ablation: revert the except tuple to `OSError` alone and this reddens with
    `UnicodeDecodeError` escaping rather than a retryable outcome."""
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)
    bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
    project.deferred_work.write_bytes(b"# Deferred Work\n\n### DW-1: bad \xff byte\n")

    out = verify.verify_review_bundle(task, project, Policy())
    assert not out.ok and out.retryable and not out.fixable
    assert "deferred-work ledger unreadable" in out.reason
    assert "UnicodeDecodeError" in out.reason
    assert "DW-1" not in out.reason  # not the "entries not marked done" verdict


@pytest.mark.parametrize("fault", NUL_PATH_RESOLVE_FAULTS)
def test_verify_review_bundle_non_encodable_ledger_path_degrades_to_retry(
    project, monkeypatch, fault
):
    """The `ValueError` class of this arm's `except`, driven at the PROBE rather
    than the read. `Path.stat` raises a plain `ValueError` for an embedded NUL in
    the configured `deferred_work` path and a `UnicodeEncodeError` (a `ValueError`
    subclass) for a lone surrogate — neither an `OSError`, and both a path
    `is_file()` had answered False for. Before DW-267 that False read as an empty
    ledger and the verify retried, fixable, naming every id; after it the probe
    raised past a tuple spelled `(OSError, UnicodeDecodeError)` and the verify
    ABORTED (#794 review). An observation arm attributes a non-encodable path as a
    fault, never as absence, so the outcome is the SAME shape as the two rows
    above — retryable, not fixable, naming the fault's class. Injected through
    `fault_metadata_probe(..., "stat", error=)` from `NUL_PATH_RESOLVE_FAULTS` so
    both classes are driven on every platform.
    Ablation: narrow the tuple back to `(OSError, UnicodeDecodeError)` and both
    rows red with the injected fault escaping `verify_review_bundle`; the
    `UnicodeDecodeError` row above stays green."""
    task = make_bundle_task(project)
    sp = project.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "done", task.baseline_commit)
    task.spec_file = str(sp)
    bundle_ledger(project, {"DW-1": "done 2026-06-11", "DW-2": "done 2026-06-11"})
    fault_metadata_probe(monkeypatch, project.deferred_work, "stat", error=fault)

    out = verify.verify_review_bundle(task, project, Policy())
    assert not out.ok and out.retryable and not out.fixable
    assert "deferred-work ledger unreadable" in out.reason
    assert type(fault).__name__ in out.reason and str(fault) in out.reason
    assert "DW-1" not in out.reason  # not the "entries not marked done" verdict


def test_safe_rollback_reverts_tracked_and_removes_run_created(project):
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))  # snapshot before the attempt
    (repo / "src.txt").write_text("dirty\n")  # tracked edit
    (repo / "junk.txt").write_text("run-created\n")  # untracked, created now
    keep = repo / ".bmad-loop" / "runs" / "r1"
    keep.mkdir(parents=True)
    (keep / "state.json").write_text("{}")

    verify.safe_rollback(repo, baseline, baseline_untracked=snap, keep=(".bmad-loop",))
    assert (repo / "src.txt").read_text() == "original\n"  # tracked reverted
    assert not (repo / "junk.txt").exists()  # run-created removed
    assert (keep / "state.json").exists()  # .bmad-loop preserved


def test_safe_rollback_preserves_preexisting_untracked(project):
    repo = project.project
    (repo / "_bmad-output").mkdir(exist_ok=True)
    (repo / "_bmad-output" / "project-context.md").write_text("keep me\n")
    (repo / ".design-build").mkdir()
    (repo / ".design-build" / "x").write_text("keep me too\n")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))  # includes the two files above
    (repo / "junk.txt").write_text("run-created\n")

    verify.safe_rollback(repo, baseline, baseline_untracked=snap, keep=(".bmad-loop",))
    assert (repo / "_bmad-output" / "project-context.md").read_text() == "keep me\n"
    assert (repo / ".design-build" / "x").read_text() == "keep me too\n"
    assert not (repo / "junk.txt").exists()  # only run-created file removed


# Names the pre-#783 line-based `untracked_files` did not answer verbatim: git
# C-quotes a non-ASCII or newline-bearing name, and `.strip()` ate edge spaces.
# Windows forbids a newline in a name and silently drops a trailing space.
_POSIX_NAME = pytest.mark.skipif(sys.platform == "win32", reason="illegal Windows filename")
_VERBATIM_NAMES = [
    pytest.param("spec-能力.md", id="unicode"),
    pytest.param(" lead.txt", id="leading-space"),
    pytest.param("trail.txt ", id="trailing-space", marks=_POSIX_NAME),
    pytest.param("new\nline.txt", id="newline", marks=_POSIX_NAME),
]


def _quote_path_default(repo):
    """Pin `core.quotePath` to git's default, whatever the host's global config says."""
    git(repo, "config", "core.quotePath", "true")


def _tree_names(repo, ref):
    """Every path in ``ref``'s tree, verbatim (NUL-delimited, undecoded by git)."""
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--name-only", ref],
        capture_output=True,
        check=True,
    ).stdout
    return {os.fsdecode(rel) for rel in out.split(b"\0") if rel}


def _pre_783_listing(repo):
    """What the pre-#783 reader persisted: git's line-based listing, lines stripped."""
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(line.strip() for line in out.splitlines() if line.strip())


@pytest.mark.parametrize("name", _VERBATIM_NAMES)
def test_untracked_files_answers_exact_on_disk_names(project, name):
    """#783: the answer is the file's own name — not its C-quoted spelling, not
    split at a newline, not stripped of an edge space."""
    repo = project.project
    _quote_path_default(repo)
    (repo / name).write_text("x\n")
    assert name in verify.untracked_files(repo)


@pytest.mark.parametrize("name", _VERBATIM_NAMES)
def test_snapshot_worktree_parks_verbatim_named_untracked(project, name):
    """The snapshot's `git add --` is handed the real name, so it succeeds and
    parks the file; the quoted spelling made `add` fail and the rollback refuse."""
    repo = project.project
    _quote_path_default(repo)
    baseline_untracked = sorted(verify.untracked_files(repo))
    (repo / name).write_text("x\n")

    ref = verify.snapshot_worktree(
        repo, "refs/attempt-preserve-dirty/verbatim", baseline_untracked=baseline_untracked
    )
    assert ref is not None
    assert name in _tree_names(repo, ref)


@pytest.mark.parametrize("name", _VERBATIM_NAMES)
def test_safe_rollback_removes_only_run_created_verbatim_names(project, name):
    """A run-created file of that name is deleted; the operator's pre-existing one
    in the baseline and a keep-dir-protected one both survive: `keep` protects a
    run-created file even though the snapshot never listed it."""
    repo = project.project
    _quote_path_default(repo)
    (repo / "pre").mkdir()
    (repo / "pre" / name).write_text("operator's\n")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    (repo / name).write_text("run-created\n")
    (repo / "_bmad-output").mkdir(exist_ok=True)
    (repo / "_bmad-output" / name).write_text("kept\n")

    verify.safe_rollback(
        repo, baseline, baseline_untracked=snap, keep=(".bmad-loop", "_bmad-output")
    )
    assert not (repo / name).exists()
    assert (repo / "pre" / name).read_text() == "operator's\n"
    assert (repo / "_bmad-output" / name).read_text() == "kept\n"


def test_safe_rollback_legacy_quoted_baseline_protects_preexisting(project):
    """A run persisted before #783 holds the old reader's quoted/stripped records.
    Resumed after the fix, those must still protect the files they listed: an exact
    difference would make each one a run-created deletion target (and park it, and
    read the tree dirty).

    Ablation target: make `_created_untracked` an exact difference and the operator's
    files are deleted."""
    repo = project.project
    _quote_path_default(repo)
    names = ["spec-能力.md", " lead.txt"]
    if sys.platform != "win32":
        names += ["trail.txt ", "new\nline.txt"]
    for name in names:
        (repo / name).write_text("operator's\n")
    baseline = verify.rev_parse_head(repo)
    legacy = _pre_783_listing(repo)
    assert not set(names) & set(legacy)  # the old spellings, not the names

    (repo / "junk.txt").write_text("run-created\n")
    verify.safe_rollback(repo, baseline, baseline_untracked=legacy, keep=(".bmad-loop",))
    assert not (repo / "junk.txt").exists()
    for name in names:
        assert (repo / name).read_text() == "operator's\n"
    assert not verify.attempt_dirty(repo, baseline, legacy)  # the gate agrees


@pytest.mark.parametrize("name", _VERBATIM_NAMES)
def test_capture_diff_includes_verbatim_named_untracked(project, name):
    """The failed-unit patch includes the file: `--no-index` is handed the real
    name. The quoted spelling made it exit 1 with empty stdout, the code the loop
    tolerates as "the files differ", so the file silently dropped out."""
    repo = project.project
    _quote_path_default(repo)
    base = verify.rev_parse_head(repo)
    (repo / name).write_text("verbatim content\n")

    assert "+verbatim content" in verify.capture_diff(repo, base)


def _touch_bytes_name(repo, raw):
    """Create an empty file whose name is the raw bytes ``raw`` (`Path` takes str only)."""
    with open(os.path.join(os.fsencode(repo), raw), "wb"):
        pass


@pytest.mark.skipif(sys.platform != "linux", reason="needs arbitrary-byte filenames")
@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_c_quote_path_matches_git_for_every_byte(project, quote_path):
    """`_c_quote_path` is the legacy-baseline oracle, so pin it to git itself: one
    file per byte a name can hold, compared with git's line-based listing."""
    repo = project.project
    git(repo, "config", "core.quotePath", quote_path)
    before = set(os.listdir(os.fsencode(repo)))
    for b in range(1, 256):
        if b != ord("/"):
            _touch_bytes_name(repo, bytes([b, ord("x")]))
    raws = set(os.listdir(os.fsencode(repo))) - before
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    ).stdout
    want = {line for line in out.split(b"\n") if line}
    got = {verify._c_quote_path(raw, quote_fully=quote_path == "true") for raw in raws}
    assert got <= want and len(got) == len(raws)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 filename")
def test_untracked_files_keeps_quoted_token_for_undecodable_name(project):
    """A name the filesystem codec cannot decode keeps the pre-#783 answer (git's
    quoted spelling) instead of raising — so a stray latin-1 file cannot fail every
    baseline capture — and that token still matches itself across two reads."""
    repo = project.project
    _quote_path_default(repo)
    _touch_bytes_name(repo, b"lat\xff.txt")
    assert verify.untracked_files(repo) >= {'"lat\\377.txt"'}
    baseline = verify.rev_parse_head(repo)
    assert not verify.attempt_dirty(repo, baseline, sorted(verify.untracked_files(repo)))


def test_safe_rollback_none_snapshot_removes_nothing(project):
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "src.txt").write_text("dirty\n")
    (repo / "junk.txt").write_text("untracked\n")

    verify.safe_rollback(repo, baseline, baseline_untracked=None, keep=(".bmad-loop",))
    assert (repo / "src.txt").read_text() == "original\n"  # tracked still reverted
    assert (repo / "junk.txt").exists()  # no snapshot => never delete untracked


def test_safe_rollback_prunes_emptied_dirs(project):
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    nested = repo / "tmpdir" / "sub"
    nested.mkdir(parents=True)
    (nested / "f.txt").write_text("x\n")

    verify.safe_rollback(repo, baseline, baseline_untracked=snap, keep=(".bmad-loop",))
    assert not (repo / "tmpdir").exists()  # emptied parent dirs pruned


def test_safe_rollback_resolution_failure_precedes_every_mutation(project, monkeypatch):
    """A cleanup target that cannot be canonicalized fails typed before stash,
    reset, unlink, or directory pruning, preserving both the checkout and the
    original path fault as the diagnostic cause.

    Ablation target: move `_rollback_cleanup_plan` below `stash create` or
    `reset --hard`, and this test fails on the recorded destructive git call before
    the injected resolution failure; narrow its exception translation and the
    `GitError`/cause assertions fail instead.
    """
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    created = repo / "uncertain" / "created.txt"
    created.parent.mkdir()
    created.write_text("run-created\n")
    (repo / "src.txt").write_text("tracked attempt\n")
    refuse_to_resolve(monkeypatch, created)

    git_calls: list[tuple[str, ...]] = []
    removals: list[tuple[str, Path]] = []
    real_git = verify._git
    real_git_out = verify._git_out
    real_unlink = Path.unlink
    real_rmdir = Path.rmdir

    def spy_git(r, *args):
        git_calls.append(args)
        return real_git(r, *args)

    def spy_git_out(r, *args, env=None):
        git_calls.append(args)
        return real_git_out(r, *args, env=env)

    def spy_unlink(self, *args, **kwargs):
        removals.append(("unlink", self))
        return real_unlink(self, *args, **kwargs)

    def spy_rmdir(self, *args, **kwargs):
        removals.append(("rmdir", self))
        return real_rmdir(self, *args, **kwargs)

    monkeypatch.setattr(verify, "_git", spy_git)
    monkeypatch.setattr(verify, "_git_out", spy_git_out)
    monkeypatch.setattr(Path, "unlink", spy_unlink)
    monkeypatch.setattr(Path, "rmdir", spy_rmdir)

    with pytest.raises(verify.GitError, match="preflight rollback cleanup") as caught:
        verify.safe_rollback(repo, baseline, baseline_untracked=snap)

    assert isinstance(caught.value.__cause__, OSError)
    assert UNRESOLVABLE in str(caught.value.__cause__)
    assert not any(
        args[:2] in {("stash", "create"), ("reset", "--hard")} for args in git_calls
    )  # the read-only untracked probe ran, but no git mutation crossed the boundary
    assert removals == []  # no unlink/rmdir ran on an uncertain plan
    assert created.read_text() == "run-created\n"
    assert (repo / "src.txt").read_text() == "tracked attempt\n"


def test_safe_rollback_consumes_only_the_precomputed_confined_plan(project, tmp_path, monkeypatch):
    """A healthy plan removes and prunes a confined created path, preserves a kept
    path and an external symlink target, and performs no second resolution after
    `reset --hard` crosses the mutation boundary.

    INVERSE ablation: restore the post-reset `repo.resolve()`/per-target resolve
    loop or make `_prune_empty_parents` resolve its start again, and the exact-path
    refusal installed by the reset spy makes this test fail before the planned
    cleanup is consumed.
    """
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    created = repo / "tmpdir" / "sub" / "created.txt"
    created.parent.mkdir(parents=True)
    created.write_text("remove me\n")
    kept = repo / ".bmad-loop" / "keep.txt"
    kept.parent.mkdir()
    kept.write_text("keep me\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("operator data\n")
    external_link = repo / "external-link.txt"
    external_link.symlink_to(outside)
    (repo / "src.txt").write_text("tracked attempt\n")

    real_git = verify._git

    def refuse_after_reset(r, *args):
        result = real_git(r, *args)
        if args[:2] == ("reset", "--hard"):
            refuse_to_resolve(
                monkeypatch,
                repo,
                repo / ".bmad-loop",
                created,
                created.parent,
                external_link,
            )
        return result

    monkeypatch.setattr(verify, "_git", refuse_after_reset)

    verify.safe_rollback(repo, baseline, baseline_untracked=snap)

    assert (repo / "src.txt").read_text() == "original\n"
    assert not created.exists()
    assert not (repo / "tmpdir").exists()  # precomputed parents were pruned
    assert kept.read_text() == "keep me\n"
    assert external_link.is_symlink()  # external canonical targets are never removed
    assert outside.read_text() == "operator data\n"


def test_safe_rollback_preserves_tracked_artifact(project):
    """`preserve` keeps a *tracked* artifact edit (the resolve workflow's corrected
    spec) alive through the hard reset, while a tracked source edit is still
    reverted — `keep` alone only guards untracked deletion, not the reset."""
    repo = project.project
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("frozen: original\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()

    (repo / "src.txt").write_text("dev attempt\n")  # tracked source edit
    spec.write_text("frozen: corrected\n")  # tracked artifact edit (resolve)

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", artifact_rel),
        preserve=(artifact_rel,),
    )
    assert (repo / "src.txt").read_text() == "original\n"  # source reverted
    assert spec.read_text() == "frozen: corrected\n"  # spec correction preserved


def test_safe_rollback_preserves_tracked_artifact_deletion(project):
    """A protected snapshot is authoritative when it deletes a tracked artifact.

    Restoring only paths present in the snapshot resurrects the baseline file and
    can re-wedge a resolved Stories sentinel. Ablation: delete the replay of
    ``deleted_preserve_paths`` after the snapshot checkout and this test fails
    because the deleted spec exists again.
    """
    repo = project.project
    spec = project.implementation_artifacts / "1-unresolved.md"
    spec.write_text("blocked sentinel\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "sentinel")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()

    spec.unlink()  # the resolve workflow deliberately cleared this sentinel
    (repo / "src.txt").write_text("dev attempt\n")

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", artifact_rel),
        preserve=(artifact_rel,),
    )

    assert not spec.exists()  # the protected deletion survives the hard reset
    assert (repo / "src.txt").read_text() == "original\n"  # source still reverts


def test_safe_rollback_preserves_file_to_directory_replacement(project):
    """A snapshot tree at a deleted baseline file path already replaces that file.

    Ablation: delete the snapshot-present filter from the preserved-deletion
    inventory and this test fails when ``git rm -f`` is handed the restored
    replacement directory without ``-r``.
    """
    repo = project.project
    artifact = project.implementation_artifacts / "result"
    artifact.write_text("baseline file\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "artifact file")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()

    artifact.unlink()
    artifact.mkdir()
    nested = artifact / "payload.md"
    nested.write_text("preserved replacement\n")
    git(repo, "add", "-A", "--", artifact_rel)
    (repo / "src.txt").write_text("dev attempt\n")

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", artifact_rel),
        preserve=(artifact_rel,),
    )

    assert artifact.is_dir()
    assert nested.read_text() == "preserved replacement\n"
    assert (repo / "src.txt").read_text() == "original\n"


@needs_strict_codec
@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows filenames are UTF-16; no undecodable path exists"
)
@pytest.mark.parametrize("replace_with_directory", [False, True], ids=["deleted", "replaced"])
def test_safe_rollback_reads_preserved_deletion_inventory_as_bytes(project, replace_with_directory):
    """Protected deletion inventories keep POSIX filenames as bytes until use.

    The plain-deletion row exercises ``git diff --name-only -z`` and the later
    ``git rm`` replay; the file-to-directory row also exercises
    ``git ls-tree --name-only -z``.  All three commands can emit the raw ``0xff``
    byte in the filename; strict text mode turns that into ``GitError`` either
    before reset or, for ``git rm``, after the deletion has already been replayed.

    Ablation: remove ``binary=True`` or ``os.fsdecode`` from the corresponding
    inventory read, or restore text mode for the replay, and one or both rows fail.
    """
    repo = project.project
    artifact_dir = project.implementation_artifacts
    artifact_rel = artifact_dir.relative_to(repo).as_posix()
    raw_artifact = os.fsencode(artifact_dir) + b"/result-\xff"
    assert os.fsencode(os.fsdecode(b"result-\xff")) == b"result-\xff"
    with open(raw_artifact, "wb") as fh:
        fh.write(b"baseline file\n")
    git(repo, "add", "-A", "--", artifact_rel)
    git(repo, "commit", "-q", "-m", "non-UTF-8 artifact")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))

    os.unlink(raw_artifact)
    raw_nested = raw_artifact + b"/payload.md"
    if replace_with_directory:
        os.mkdir(raw_artifact)
        with open(raw_nested, "wb") as fh:
            fh.write(b"preserved replacement\n")
        git(repo, "add", "-A", "--", artifact_rel)
    (repo / "src.txt").write_text("dev attempt\n")

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", artifact_rel),
        preserve=(artifact_rel,),
    )

    if replace_with_directory:
        assert os.path.isdir(raw_artifact)
        with open(raw_nested, "rb") as fh:
            assert fh.read() == b"preserved replacement\n"
    else:
        assert not os.path.exists(raw_artifact)
    assert (repo / "src.txt").read_text() == "original\n"


def test_safe_rollback_raises_on_genuine_restore_failure(project, monkeypatch):
    """A non-benign `git checkout` failure while restoring a `preserve` path must
    raise — not silently drop the correction (which would loop the re-drive). The
    benign 'pathspec did not match' case is tolerated; anything else is loud."""
    repo = project.project
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("frozen: original\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()
    spec.write_text("frozen: corrected\n")

    real_git = verify._git

    def fake_git(r, *args):
        if args[:1] == ("checkout",):  # the restore step only
            return 1, "fatal: unable to read tree (something broke)"
        return real_git(r, *args)

    monkeypatch.setattr(verify, "_git", fake_git)
    with pytest.raises(verify.GitError, match="git checkout"):
        verify.safe_rollback(
            repo,
            baseline,
            baseline_untracked=snap,
            keep=(".bmad-loop", artifact_rel),
            preserve=(artifact_rel,),
        )


def test_safe_rollback_raises_when_the_preserve_snapshot_cannot_be_taken(project, monkeypatch):
    """A failed `git stash create` used to be swallowed into an empty snapshot, which
    silently disabled the whole restore — so the reset reverted exactly the paths
    `preserve` names (a resolved re-drive's corrected spec) with no error anywhere.
    Raise before the reset instead.

    Ablation target: drop the `if rc != 0 and preserve: raise` from safe_rollback
    and this fails — the spec comes back reverted, quietly.

    The fake stands on `_git_out`, which is the helper the `stash create` site reads
    through since #442 — on `_git` it would simply never fire, and the test would go
    green because nothing raised anywhere. The `pytest.raises` below is what proves
    it fired."""
    repo = project.project
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("frozen: original\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()
    spec.write_text("frozen: corrected\n")

    real_git_out = verify._git_out

    def fake_git_out(r, *args, env=None):
        if args[:2] == ("stash", "create"):
            return 1, "", "fatal: unable to write temporary index"
        return real_git_out(r, *args, env=env)

    monkeypatch.setattr(verify, "_git_out", fake_git_out)
    with pytest.raises(verify.GitError, match="git stash create"):
        verify.safe_rollback(
            repo,
            baseline,
            baseline_untracked=snap,
            keep=(".bmad-loop", artifact_rel),
            preserve=(artifact_rel,),
        )
    # raised BEFORE the reset, so the correction is still on disk to be re-tried
    assert spec.read_text() == "frozen: corrected\n"


def test_safe_rollback_degrades_stash_failure_when_nothing_to_preserve(project, monkeypatch):
    """The raise is scoped to callers that asked for a restore. With no `preserve`
    the snapshot is unused, so a `stash create` failure stays a non-event — both
    sweep call sites reset with no preserve and must not start failing.

    INVERSE ablation: drop the `and preserve` guard and this fails.

    The fake stands on `_git_out`, the helper the `stash create` site reads through
    since #442. `fired` is not decoration: this test's whole assertion is that
    NOTHING happened, so a fake patched onto the wrong helper would leave it green
    while proving nothing at all — the failure it exists to catch and the fake going
    inert are indistinguishable from the outside."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    (repo / "src.txt").write_text("dev attempt\n")

    real_git_out = verify._git_out
    fired: list[str] = []

    def fake_git_out(r, *args, env=None):
        if args[:2] == ("stash", "create"):
            fired.append("stash")
            return 1, "", "fatal: unable to write temporary index"
        return real_git_out(r, *args, env=env)

    monkeypatch.setattr(verify, "_git_out", fake_git_out)
    verify.safe_rollback(repo, baseline, baseline_untracked=snap)  # no preserve

    assert fired == ["stash"]  # the injected failure actually reached the site
    assert (repo / "src.txt").read_text() == "original\n"  # reset still happened


def test_safe_rollback_tolerates_empty_preserve_dir(project):
    """A `preserve` dir with no tracked content in the snapshot makes checkout exit
    non-zero ('did not match') — benign, must NOT raise."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    (repo / "src.txt").write_text("dev attempt\n")

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", "_bmad-output"),
        preserve=("_bmad-output",),  # no tracked files here at snapshot time
    )
    assert (repo / "src.txt").read_text() == "original\n"  # source still reverted


def test_safe_rollback_restores_a_preserve_dir_under_host_noise(project):
    """REAL-GIT axis (#442), on the family's most destructive row. `git stash create`
    exits 0 while still warning on stderr, so against `_git`'s merge `snapshot` became
    "<sha>\\nwarning: …" — a non-ref. The restore below then ran
    `git checkout '<non-ref>' -- <dir>`, which fails "fatal: invalid reference" (NOT
    the tolerated "did not match"), so safe_rollback raised — after the
    `git reset --hard` had already discarded the content `preserve` names. Destructive
    first, then loud.

    Both halves are load-bearing: the absent raise, and the corrected content on disk.
    A fix that merely stopped raising would leave the spec reverted just as silently
    as the failure this restore exists to prevent.

    Ablation target: put the `stash create` back on `_git` (the merge) and this fails,
    on `GitError: git checkout … fatal: invalid reference` — together with
    `test_safe_rollback_degrades_on_a_clean_tree_under_host_noise`, which grades the
    same site from its empty-stdout side. Measured, that revert reddens two further
    rows: `…_raises_when_the_preserve_snapshot_cannot_be_taken` and
    `…_degrades_stash_failure_when_nothing_to_preserve`, whose injected failures are
    patched onto `_git_out` because the site reads through it. Four rows, one site."""
    repo = project.project
    make_git_noisy(repo)
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("frozen: original\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()

    spec.write_text("frozen: corrected\n")  # the resolve workflow's correction
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec correction")  # committed above baseline
    (repo / "src.txt").write_text("dev attempt\n")  # dirt, so `stash create` has a tree

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", artifact_rel),
        preserve=(artifact_rel,),
    )

    assert (repo / "src.txt").read_text() == "original\n"  # the reset ran
    assert spec.read_text() == "frozen: corrected\n"  # and the restore ran after it


def test_safe_rollback_degrades_on_a_clean_tree_under_host_noise(project):
    """The empty-stdout row of that same site. `git stash create` on a clean tree exits
    0 with EMPTY stdout, so under host noise the merged read was the warning and
    nothing else — making `snapshot` a non-ref exactly where the code's own comment
    promises "nothing to restore from", and turning the documented degrade into a
    raise (after the reset).

    "Treated as empty" is observed through behavior rather than by reaching into the
    function: with no restore attempted the preserve dir comes back at BASELINE
    content — the clean-tree degrade policy.toml is restored separately to work
    around. A restore driven by a corrupt snapshot cannot produce that; pre-fix it
    raises before it could.

    Ablation target: put the `stash create` back on `_git` (the merge) and this fails,
    on `GitError: git checkout … fatal: invalid reference` — together with
    `test_safe_rollback_restores_a_preserve_dir_under_host_noise`."""
    repo = project.project
    make_git_noisy(repo)
    spec = project.implementation_artifacts / "spec-1-1-a.md"
    spec.write_text("frozen: original\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    artifact_rel = project.implementation_artifacts.relative_to(repo).as_posix()

    spec.write_text("frozen: corrected\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "spec correction")  # committed: no working-tree dirt
    assert git(repo, "status", "--porcelain", "--untracked-files=no") == ""  # nothing to stash

    verify.safe_rollback(
        repo,
        baseline,
        baseline_untracked=snap,
        keep=(".bmad-loop", artifact_rel),
        preserve=(artifact_rel,),
    )

    assert spec.read_text() == "frozen: original\n"  # empty snapshot => no restore


def test_safe_rollback_preserves_uncommitted_policy_edit(project):
    """A hand-edited, tracked but *uncommitted* .bmad-loop/policy.toml (e.g. a
    freshly enabled scm.rollback_on_failure) must survive the hard reset — it is
    operator config, not the dev attempt's work. Regression: a `git reset --hard`
    used to silently revert it, so the very setting that gates auto-rollback was
    gone before it could fire."""
    repo = project.project
    pol = repo / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_text("[scm]\nrollback_on_failure = false\n")
    git(repo, "add", "-f", str(pol))
    git(repo, "commit", "-q", "-m", "track policy")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))

    pol.write_text("[scm]\nrollback_on_failure = true\n")  # operator enables it, uncommitted
    (repo / "src.txt").write_text("dev attempt\n")  # a real dev-attempt change

    verify.safe_rollback(repo, baseline, baseline_untracked=snap, keep=(".bmad-loop",))
    assert (repo / "src.txt").read_text() == "original\n"  # attempt reverted
    assert pol.read_text() == "[scm]\nrollback_on_failure = true\n"  # edit preserved


def test_safe_rollback_restores_policy_deleted_by_reset(project):
    """policy.toml added/committed *after* the baseline would be deleted by a
    reset to that older baseline; it is still restored from the pre-reset on-disk
    capture (the dirty src.txt here keeps the stash snapshot non-empty — the
    clean-tree, empty-snapshot path is covered by
    `test_safe_rollback_restores_the_policy_through_the_atomic_helper`)."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)  # baseline predates policy.toml
    pol = repo / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_text("[scm]\nrollback_on_failure = true\n")
    git(repo, "add", "-f", str(pol))
    git(repo, "commit", "-q", "-m", "add policy after baseline")
    snap = sorted(verify.untracked_files(repo))
    (repo / "src.txt").write_text("dev attempt\n")

    verify.safe_rollback(repo, baseline, baseline_untracked=snap, keep=(".bmad-loop",))
    assert (repo / "src.txt").read_text() == "original\n"
    assert pol.read_text() == "[scm]\nrollback_on_failure = true\n"  # survived the reset


def test_safe_rollback_restores_the_policy_through_the_atomic_helper(project, monkeypatch):
    """#379. The put-back was a bare `policy_path.write_bytes`, which truncates
    the file to zero and refills it in place: a host lost mid-write comes back
    with the operator's config neither reverted nor restored, and a truncated
    TOML is not a smaller config but a parse error the next `bmad-loop run`
    refuses on — arriving immediately after a rollback that already discarded the
    attempt's work. The helper fsyncs before the replace, so the crash window
    yields the old file or the whole new one.

    The tree is otherwise clean, so `git stash create` is empty: the put-back must
    not be stash-gated, or `git reset --hard` reverts the operator's config.

    Graded by WRAPPING the binding rather than replacing it: the real write still
    lands, so the content assertion below is not measuring the stub. Recording
    the call also pins "exactly one write", which the guard above it is there to
    guarantee — a retry loop or a second unconditional write could not creep in
    unnoticed.

    Ablation: revert the call to `policy_path.write_bytes(policy_content)` and
    this reddens on `len(seen) == 1` — the helper is never reached."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)  # baseline predates policy.toml
    pol = repo / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_bytes(b"[scm]\nrollback_on_failure = true\n")
    git(repo, "add", "-f", str(pol))
    git(repo, "commit", "-q", "-m", "add policy after baseline")
    seen: list[tuple[Path, bytes]] = []
    real = verify.atomic_write_bytes_confined

    def record(path, data, *, confine_root, require_writable_target=False):
        seen.append((Path(path), data))
        real(path, data, confine_root=confine_root, require_writable_target=require_writable_target)

    # the CONFINED binding (#593). `verify.atomic_write_bytes` still exists — the
    # frontmatter writer keeps it — so patching that name would not raise, it would
    # simply record nothing; `len(seen) == 1` below is what catches that.
    monkeypatch.setattr(verify, "atomic_write_bytes_confined", record)

    verify.safe_rollback(repo, baseline, baseline_untracked=None, keep=(".bmad-loop",))

    assert len(seen) == 1
    assert seen[0] == (pol, b"[scm]\nrollback_on_failure = true\n")
    assert pol.read_bytes() == b"[scm]\nrollback_on_failure = true\n"  # and it landed


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_safe_rollback_replaces_a_policy_symlink_by_name(project):
    """#379. The one row that grades this SITE's choice of a writer that replaces
    the NAME — since #593 the put-back calls `atomic_write_bytes_confined`, which
    is no-follow by construction; the row below grades the confinement half of
    that same call. Unlike the other writers moved to the helper on this branch,
    the expression replaced here was a direct `write_bytes` — which opens the name
    and so writes THROUGH a planted link — so replacing the name is a genuine
    change of behaviour, not a preservation of what `os.replace` already did.

    It is still the right change. `policy.write_mux_backend` already replaces this
    same file by name, so a link at `.bmad-loop/policy.toml` does not survive the
    orchestrator anyway; and `runsetup` states a driven session can write that
    path, which makes the link a session-chosen redirect for a host-side write.
    The reachable exploit is narrow but real, and it is exactly what this row
    builds: the restore only fires when the reset CHANGED what the name reads, so
    the redirect has to aim at a tracked in-repo file — which the reset then
    reverts and this write immediately clobbers with policy bytes.

    Ablation: swap the put-back's writer for `atomic_write_bytes(policy_path, ...)`
    at its follow-the-link default and this reddens on the link surviving and
    `shared.toml` rewritten (the confined-refusal row below reddens with it, on
    its `DID NOT RAISE`). It is still the one row here that plants a link at the
    policy's own name."""
    repo = project.project
    shared = repo / "shared.toml"  # tracked, and NOT the operator's policy
    shared.write_bytes(b"[scm]\nrollback_on_failure = false\n")
    git(repo, "add", str(shared))
    git(repo, "commit", "-q", "-m", "a tracked file a session could aim at")
    baseline = verify.rev_parse_head(repo)
    pol = repo / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.symlink_to(Path("..") / "shared.toml")
    # the capture reads THROUGH the link, and the reset reverts what it points at,
    # so the put-back is reached with the link still standing
    shared.write_bytes(b"[scm]\nrollback_on_failure = true\n")

    verify.safe_rollback(repo, baseline, baseline_untracked=None, keep=(".bmad-loop",))

    assert not pol.is_symlink()  # the NAME was replaced
    assert pol.read_bytes() == b"[scm]\nrollback_on_failure = true\n"
    assert shared.read_bytes() == b"[scm]\nrollback_on_failure = false\n"  # not through


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_safe_rollback_policy_putback_refuses_a_symlinked_bmad_loop_dir(project, tmp_path):
    """The escape #593 names, at this site. The `follow_symlinks=False` the row
    above grades stops at the FINAL component: `.bmad-loop/` itself was still
    resolved by name, so a link planted there aimed both the temp and the
    published policy.toml out of the repo entirely. The put-back's own
    `mkdir(parents=True, exist_ok=True)` ACCEPTS a symlink-to-a-directory, so the
    planted parent survives the setup step instead of being replaced by it.

    Reaching the writer at all is the hard part, and it is asserted rather than
    assumed: the put-back only fires when the capture read a real file
    (`policy_content is not None`) AND the reset CHANGED what the name reads. So
    the redirect is built the way a session would have to build it — `.bmad-loop/`
    to a directory it owns, and `policy.toml` inside that directory back at a
    TRACKED in-repo file the reset reverts. `UnconfinedWriteError` can only come
    from that one confined call, so the raise itself is the proof the write was
    reached; the pre-assert pins the capture half independently.

    The last two assertions are the load-bearing ones: refusing loudly is worth
    nothing if the operator's config already landed outside the project.

    Ablation: revert the call to
    `atomic_write_bytes(policy_path, policy_content, follow_symlinks=False)` and
    this fails `DID NOT RAISE`, with the planted link in `outside/` replaced by a
    real policy.toml holding the operator's config."""
    repo = project.project
    outside = tmp_path / "outside"  # sibling of the sandbox, genuinely outside it
    outside.mkdir()
    shared = repo / "shared.toml"  # tracked, and NOT the operator's policy
    shared.write_bytes(b"[scm]\nrollback_on_failure = false\n")
    git(repo, "add", str(shared))
    git(repo, "commit", "-q", "-m", "a tracked file a session could aim at")
    baseline = verify.rev_parse_head(repo)

    (repo / ".bmad-loop").symlink_to(outside, target_is_directory=True)
    (outside / "policy.toml").symlink_to(shared)
    shared.write_bytes(b"[scm]\nrollback_on_failure = true\n")
    pol = repo / ".bmad-loop" / "policy.toml"
    # precondition: the capture reads a real file through both hops, so
    # `policy_content` is non-None and the reset below makes `current` differ
    assert pol.read_bytes() == b"[scm]\nrollback_on_failure = true\n"

    with pytest.raises(platform_util.UnconfinedWriteError):
        verify.safe_rollback(repo, baseline, baseline_untracked=None, keep=(".bmad-loop",))

    assert shared.read_bytes() == b"[scm]\nrollback_on_failure = false\n"  # reset, not rewritten
    assert (outside / "policy.toml").is_symlink()  # no file was published out here
    assert sorted(x.name for x in outside.iterdir()) == ["policy.toml"]  # nor staged


def test_safe_rollback_policy_putback_is_confined_to_the_repo(project, monkeypatch):
    """The positive control for the refusal above, and the row that grades the two
    keywords this site passes rather than the behaviour they buy.

    `confine_root` is the one component the anchored walk never checks — it is
    where the walk STARTS — so rooting this call at `policy_path.parent` would be
    lexically confined and still admit the whole #593 escape, silently. It has to
    be the repo, which is exactly what `policy_path` was spelled from at the
    capture. `require_writable_target` is #597: policy.toml is operator config, so
    a read-only one is refused with the kernel's `PermissionError` instead of
    being routed around by a replace that only needs the directory writable.

    The wrap keeps the real write, so this is a control and not a stub
    measurement: the restore below actually lands on disk.

    Ablation: change `confine_root=repo` to `confine_root=policy_path.parent` and
    this reddens alone (every behavioural row above stays green, which is the
    point of grading the keyword); drop `require_writable_target=True` and it
    reddens on the flag row."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)  # baseline predates policy.toml
    pol = repo / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_bytes(b"[scm]\nrollback_on_failure = true\n")
    git(repo, "add", "-f", str(pol))
    git(repo, "commit", "-q", "-m", "add policy after baseline")
    seen: list[dict[str, object]] = []
    real = verify.atomic_write_bytes_confined

    def record(path, data, *, confine_root, require_writable_target=False):
        seen.append({"root": Path(confine_root), "writable": require_writable_target})
        real(path, data, confine_root=confine_root, require_writable_target=require_writable_target)

    monkeypatch.setattr(verify, "atomic_write_bytes_confined", record)

    verify.safe_rollback(repo, baseline, baseline_untracked=None, keep=(".bmad-loop",))

    assert len(seen) == 1  # the writer was reached
    assert seen[0]["root"] == repo  # the REPO, not `.bmad-loop/` — see above
    assert seen[0]["writable"] is True
    assert pol.read_bytes() == b"[scm]\nrollback_on_failure = true\n"  # and it landed


def test_attempt_dirty_ignores_lone_policy_edit(project):
    """A diff confined to policy.toml is operator config, not the attempt's
    dirtiness — so a stopped attempt whose only residue is a policy edit reads as
    clean and the manual-recovery loop can terminate."""
    repo = project.project
    pol = repo / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_text("[scm]\nrollback_on_failure = false\n")
    git(repo, "add", "-f", str(pol))
    git(repo, "commit", "-q", "-m", "track policy")
    baseline = verify.rev_parse_head(repo)

    pol.write_text("[scm]\nrollback_on_failure = true\n")  # lone policy edit
    assert verify.attempt_dirty(repo, baseline, []) is False
    (repo / "src.txt").write_text("real change\n")  # plus a real change
    assert verify.attempt_dirty(repo, baseline, []) is True


def test_worktree_clean_ignores_policy_file(project):
    # A tracked-but-modified .bmad-loop/policy.toml (rewritten by the TUI
    # settings editor) must not count as a dirty tree, or every settings edit
    # would force a commit before run/sweep/validate.
    pol = project.project / ".bmad-loop" / "policy.toml"
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_text('[gates]\nmode = "none"\n')
    git(project.project, "add", "-f", str(pol))
    git(project.project, "commit", "-q", "-m", "track policy")
    assert verify.worktree_clean(project.project)

    pol.write_text('[gates]\nmode = "per-epic"\n')  # edit the tracked config
    assert verify.worktree_clean(project.project)  # still "clean"

    (project.project / "src.txt").write_text("real change\n")  # any other edit
    assert not verify.worktree_clean(project.project)


def test_worktree_clean_flags_untracked_non_policy(project):
    (project.project / "stray.txt").write_text("untracked\n")
    assert not verify.worktree_clean(project.project)


def _porcelain(repo) -> set[str]:
    """`git status --porcelain` as a set of RAW records.

    Not conftest's `git()`: that returns `stdout.strip()`, which eats the leading
    status space of the FIRST line only — so ` M path` arrives as `M path` or not,
    depending on sort order. These assertions are about the exact two-character
    status field, so they need the bytes git actually emitted."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(proc.stdout.splitlines())


def test_worktree_clean_flags_a_stranded_policy_temp(project):
    """#363's PREMISE, not its fix — nothing here exercises the atomic-write
    change. It pins the reason the issue matters: a `.bmad-loop/policy.toml.tmp`
    left behind by a failed replace is an UNTRACKED file that no ignore rule
    covers, so `worktree_clean` goes False and stays False until a human deletes
    it. Deleting the temp is what flips the verdict back, with the policy edit
    still on disk.

    Every porcelain assertion below is a PRECONDITION, deliberately spelled as an
    exhaustive set rather than a fixture. `conftest._isolate_ambient_git_ignores`
    is session-scoped and autouse, so it is inherited with no opt-in — but it
    deliberately does NOT set `GIT_CONFIG_NOSYSTEM` (that would suppress
    Git-for-Windows' system `core.autocrlf`), which leaves a system
    `core.excludesFile`, a system `status.showUntrackedFiles=no`, and
    `.git/info/exclude` all reachable. Step 6's single line closes every one of
    them at once — plus untracked-dir collapsing — and does it as a LOUD red on
    the precondition rather than a silent green on the verdict.

    Ablation A10: change verify.py's `:(exclude){POLICY_FILE_REL}` to
    `:(exclude){POLICY_FILE_REL}*` and step 7 reddens ALONE — the trailing glob
    swallows the `.tmp` sibling too, which is the fake-green this test exists to
    catch. `test_worktree_clean_ignores_policy_file` and
    `test_worktree_clean_flags_untracked_non_policy` stay green.

    Ablation A11: delete the `:(exclude)` element entirely and the OTHER direction
    reddens — `test_worktree_clean_ignores_policy_file` goes red, and here it is
    step 5's CONTROL that fires, ABORTING this test before step 7 is ever reached.
    Read that precisely: under A11 step 7 does not "stay green", it does not run.
    The pair is graded by WHICH STEP each ablation reddens — 7 for A10, 5 for A11 —
    because steps 4-5 and 6-8 present git-visible states identical but for one
    file and demand OPPOSITE verdicts. That is what makes this grade which NAME the
    exclude covers, in both directions, rather than merely that it has one."""
    repo = project.project
    pol = repo / ".bmad-loop" / "policy.toml"
    tmp = repo / ".bmad-loop" / "policy.toml.tmp"

    # 1. track the policy file — this also makes `.bmad-loop/` a TRACKED directory,
    #    so git can never collapse the untracked record below to `?? .bmad-loop/`
    pol.parent.mkdir(parents=True, exist_ok=True)
    pol.write_text('[gates]\nmode = "none"\n')
    git(repo, "add", "-f", str(pol))
    git(repo, "commit", "-q", "-m", "track policy")

    assert _porcelain(repo) == set()  # 2. no ambient dirt
    assert verify.worktree_clean(repo)  # 3. baseline verdict

    # 4. PRECONDITION: git DOES see the edit
    pol.write_text('[gates]\nmode = "per-epic"\n')
    assert _porcelain(repo) == {" M .bmad-loop/policy.toml"}

    assert verify.worktree_clean(repo)  # 5. CONTROL: policy.toml itself reads CLEAN

    # 6. PRECONDITION: untracked reporting is ON, at FILE granularity, and nothing
    #    ignores `*.tmp` — one line closing showUntrackedFiles=no, a system
    #    excludesFile, .git/info/exclude and dir-collapsing together
    tmp.write_text('[gates]\nmode = "per-epic"\n')
    assert _porcelain(repo) == {
        " M .bmad-loop/policy.toml",
        "?? .bmad-loop/policy.toml.tmp",
    }

    assert not verify.worktree_clean(repo)  # 7. THE GRADED ASSERTION

    # 8. differential: the verdict flips back with the policy edit still on disk
    tmp.unlink()
    assert verify.worktree_clean(repo)


# ------------------------------------------------- git pathspec hardening (#423)
#
# Every fixture below is built in PYTHON, never through a shell: fish and zsh
# glob-expand `docs[a]` / `a*b` / `q?r` into non-existence, and `git rm --cached
# '<glob>'` takes its argument as a pathspec too — both produced void fixtures
# (a test that passes because it tested nothing) on the 0.9.1 hotfix.
#
# `*`, `?` and `:` are all reserved in Windows FILENAMES (`:` is the drive
# separator), so a fixture that must CREATE a directory carrying one is
# Linux-only — `mkdir` raises WinError 123 before the test can assert anything.
# `[` and `]` are legal everywhere, and per #423's reachability analysis they are
# also the realistic carrier since `implementation_artifacts` comes out of the
# operator's config, so the bracket rows stay unmarked and cover both CI
# platforms. Note this constrains only fixture FILENAMES: a pathspec STRING
# containing `*` is just a string, so the rows that merely pass `doc*` as a
# configured prefix run everywhere.
RESERVED_IN_WINDOWS_FILENAMES = pytest.mark.skipif(
    sys.platform == "win32", reason="`*`, `?` and `:` are reserved in Windows filenames"
)


def _metachar_pair(repo, meta: str, victim: str):
    """A metachar dir and the sibling its glob collides with, both committed.

    Returns the two `f.md` paths. `doc*` is the shape that matters most: `*`
    crosses `/`, so it is the only one that reaches a sibling DIRECTORY's
    contents — `[…]`/`?` are same-length and reach a sibling FILE only.
    """
    for d in (meta, victim):
        (repo / d).mkdir(parents=True, exist_ok=True)
        (repo / d / "f.md").write_text("v1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "metachar fixture")
    return repo / meta / "f.md", repo / victim / "f.md"


def test_file_holds_content_accepts_a_pristine_board_in_either_eol_domain(project):
    """Sameness here is GIT's question, and a byte compare cannot ask it (#618).

    A board git checked out under a normalizing config is CRLF; one an editor or a
    byte-writing tool left is LF; git reports the tree clean for both. A byte compare
    against HEAD therefore has to guess which end of the round trip the file sits at,
    and each guess refuses a pristine board on the hosts the other guess serves — a raw
    baseline refuses (a), a smudged baseline refuses (b). Hashing both sides through the
    path's clean filter draws exactly the distinction git draws.

    (c) is what keeps that from being a rubber stamp: cleaning collapses terminators,
    never content, so an operator's added row is still not this run's advance.
    """
    repo = project.project
    # `core.autocrlf=true` rather than an `eol=crlf` attribute: it is Git-for-Windows'
    # system default, and it is the config under which BOTH spellings below read clean.
    # An explicit `eol=crlf` is stricter and reports the LF file as ` M`, so case (a)
    # could not arise there at all.
    git(repo, "config", "core.autocrlf", "true")
    (repo / "board.yaml").write_bytes(b"development_status:\n  1-1-a: backlog\n")
    git(repo, "add", "--", "board.yaml")
    git(repo, "commit", "-q", "-m", "an eol-normalizing board")
    head = verify.file_bytes_at_revision(repo, "HEAD", "board.yaml")
    assert head is not None and b"\r\n" not in head  # git stores the LF twin
    board = repo / "board.yaml"

    # (a) the LF form a byte-writing tool leaves. Ordered FIRST because it is only
    # reachable before a checkout has smudged the path: git re-reads the file through
    # the clean filter here and calls it identical, where overwriting an already-CRLF
    # checkout with LF instead reports ` M` and never reaches this comparison at all.
    assert b"\r\n" not in board.read_bytes()
    git(repo, "update-index", "--refresh")  # no stat-cache false green
    assert not verify.dirty_paths(repo)
    assert verify.file_holds_content(repo, "board.yaml", board, head)

    # (b) the CRLF form git itself materializes on checkout — equally clean, and the
    # byte compare that serves (a) refuses this one.
    board.unlink()
    git(repo, "checkout", "--", "board.yaml")
    assert b"\r\n" in board.read_bytes()
    assert not verify.dirty_paths(repo)
    assert verify.file_holds_content(repo, "board.yaml", board, head)

    # (c) content is still compared: an operator's row is not this pass's advance
    board.write_bytes(board.read_bytes() + b"  9-9-operator: backlog\r\n")
    assert not verify.file_holds_content(repo, "board.yaml", board, head)


def test_index_holds_no_foreign_content_guards_the_half_the_working_tree_cannot(project):
    """A staged edit is destroyed by the carry, not committed by it (#618).

    `commit_paths` runs `git add` for the path, which copies the WORKING TREE into the
    commit and overwrites the INDEX in place. So an operator who staged an edit and then
    restored the working copy loses those bytes to a carry that proved only the working
    tree: absent from the commit, which took the other content, and absent from disk.
    Nothing surfaces it — the tree reads clean afterwards.

    HEAD's own content and the advance itself are both safe to overwrite: the first is
    still in history, the second is the write being authorized.
    """
    repo = project.project
    head_bytes = b"development_status:\n  1-1-a: ready-for-dev\n"
    (repo / "board.yaml").write_bytes(head_bytes)
    git(repo, "add", "--", "board.yaml")
    git(repo, "commit", "-q", "-m", "board")
    advance = head_bytes.replace(b"ready-for-dev", b"done")

    assert verify.index_holds_no_foreign_content(repo, "board.yaml", advance)  # HEAD's own

    (repo / "board.yaml").write_bytes(advance)
    git(repo, "add", "--", "board.yaml")
    assert verify.index_holds_no_foreign_content(repo, "board.yaml", advance)  # the advance

    # the operator's own bytes, staged — reachable nowhere else once `git add` runs
    (repo / "board.yaml").write_bytes(head_bytes + b"  9-9-operator: backlog\n")
    git(repo, "add", "--", "board.yaml")
    (repo / "board.yaml").write_bytes(advance)  # ...working tree restored over them
    assert not verify.index_holds_no_foreign_content(repo, "board.yaml", advance)

    # an untracked, unstaged path has nothing to overwrite
    assert verify.index_holds_no_foreign_content(repo, "never-staged.yaml", advance)


def test_index_holds_no_foreign_content_refuses_a_staged_untracking(project):
    """An ABSENT index entry is not by itself "nothing to overwrite".

    With HEAD carrying the path, no entry is a staged DELETION — `git rm --cached`,
    which is how an operator untracks a board they are about to gitignore, and this
    project documents both board shapes rather than treating that as exotic. The
    carry's `git add` restores the entry, and the intent then exists nowhere: not in
    HEAD, which never had it, and not in the index that just lost it. `git status`
    reads clean afterwards, so nothing surfaces the reversal.

    Reachable in earnest, unlike a bare truth-table hole: the probe that gates this
    check reports the path (`??`, the file being on disk and no longer in the index),
    so the ownership proof really is asked and really does answer.

    The sibling row above ends on `never-staged.yaml` — no entry and no HEAD blob —
    which is the case this must NOT break, and is why the answer keys on HEAD rather
    than on refusing every empty index.

    Ablation: restore `if not records: return True` and this row fails while that
    sibling stays green."""
    repo = project.project
    head_bytes = b"development_status:\n  1-1-a: ready-for-dev\n"
    (repo / "board.yaml").write_bytes(head_bytes)
    git(repo, "add", "--", "board.yaml")
    git(repo, "commit", "-q", "-m", "board")
    advance = head_bytes.replace(b"ready-for-dev", b"done")

    git(repo, "rm", "--cached", "-q", "--", "board.yaml")  # untracked, still on disk
    assert git(repo, "ls-files", "-s", "--", "board.yaml") == ""  # no entry at all
    assert "board.yaml" in verify.dirty_paths(repo)  # ...and the gate above still asks

    assert not verify.index_holds_no_foreign_content(repo, "board.yaml", advance)


def test_file_holds_content_raises_rather_than_answering_when_git_cannot_hash(project):
    """An id it could not compute must not read as a verdict either way.

    The caller gates a repair write on this, so the answer has to be git's or nobody's.
    """
    repo = project.project

    with pytest.raises(verify.GitError, match="hash-object"):
        verify.file_holds_content(repo, "board.yaml", repo / "never-written.yaml", b"x")


def test_path_tracked_reports_index_membership(project):
    """The basic contract: an index entry is True, an untracked file is False."""
    repo = project.project
    assert verify.path_tracked(repo, "src.txt")
    (repo / "stray.txt").write_text("untracked\n")
    assert not verify.path_tracked(repo, "stray.txt")
    assert not verify.path_tracked(repo, "never_existed.txt")


@pytest.mark.parametrize(
    ("meta", "neighbour"),
    [
        ("docs[a]", "docsa"),
        pytest.param("a*b", "axb", marks=RESERVED_IN_WINDOWS_FILENAMES),
        pytest.param("q?r", "qxr", marks=RESERVED_IN_WINDOWS_FILENAMES),
    ],
)
def test_path_tracked_refuses_a_glob_match_from_a_neighbour(project, meta, neighbour):
    """An ABSENT path whose name carries pathspec metacharacters must not read as
    tracked just because some OTHER tracked path matches it as a glob.

    This is the inverted, silent failure: `_ledger_is_gits_to_restore` answers
    "git owns it" for a ledger git has never seen, so the harvest revert skips
    its `unlink()` and a finding about discarded code stays open. Ablating the
    `:(literal)` prefix flips the first assertion to True."""
    repo = project.project
    _metachar_pair(repo, meta, neighbour)
    # Untrack ONLY the metachar path; its glob-colliding neighbour stays tracked.
    git(repo, "rm", "-r", "-q", "--cached", "--", f":(literal){meta}")
    assert not verify.path_tracked(repo, f"{meta}/f.md")
    assert verify.path_tracked(repo, f"{neighbour}/f.md")


def test_path_tracked_file_separates_a_file_from_a_directory_prefix(project):
    """Why this predicate is narrower than its sibling: `path_tracked` answers True for
    BOTH a tracked file and a tracked directory, and its callers have to tell those
    apart. Since #484 the shield asks `path_tracked_kind` for that — three answers, not
    two — and this boolean is kept for `_pin_tracked_config_rewrite`, where only a
    tracked FILE can carry the skip-worktree bit the pin depends on (#392, #484). The
    `path_tracked` directory answer is itself a contract: `:(literal)` must not cost
    `cmd_validate`'s render-tracked warning, which probes a DIRECTORY, its prefix match.

    Ablation: return `bool(entries)` instead of comparing the set — the mechanics now
    live in `path_tracked_kind`, which this delegates to — and the directory assertion
    flips to True. The shield would then read a tracked skill tree as a tracked FILE and
    drop its pattern outright, where #484 has it SUBSTITUTE one pattern per file
    provisioning actually wrote; nothing would shield that tree at all."""
    repo = project.project
    (repo / "_bmad" / "render").mkdir(parents=True, exist_ok=True)
    (repo / "_bmad" / "render" / "render_skill.py").write_text("# renderer\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "render")

    # The sibling cannot tell these apart; this one must.
    assert verify.path_tracked(repo, "src.txt")
    assert verify.path_tracked(repo, "_bmad/render")
    assert verify.path_tracked_file(repo, "src.txt")
    assert not verify.path_tracked_file(repo, "_bmad/render")
    assert verify.path_tracked_file(repo, "_bmad/render/render_skill.py")


def test_path_tracked_file_is_false_for_untracked_and_absent(project):
    """An untracked file and a path git has never seen both answer False — the
    shield keeps their patterns, which is the whole point of the shield."""
    repo = project.project
    (repo / "stray.txt").write_text("untracked\n")
    assert not verify.path_tracked_file(repo, "stray.txt")
    assert not verify.path_tracked_file(repo, "never_existed.txt")


def test_path_tracked_file_reads_a_metachar_name_past_its_glob_neighbour(project):
    """The literal-pathspec hazard, in the ONE direction this function can get wrong.

    ⚠️ Written first as the sibling's assertion — an ABSENT metachar path must not read
    as tracked — and that ablated GREEN, because the set comparison already refuses it
    for a different reason: a glob match answers with the NEIGHBOUR'S name, which is not
    the name asked for, so the set differs and the result is False regardless of the
    pathspec. Emptiness-reading `path_tracked` needs `:(literal)` for that direction;
    this one does not.

    What it does need it for is the opposite direction. When the metachar path IS a
    tracked file and its glob neighbour is tracked too, the bare pathspec returns BOTH
    names, the set comparison fails, and a genuine tracked file reads False — the shield
    then keeps an inert pattern and the #392 hygiene failure survives for any project
    whose hook config or skill tree carries `[`, `*` or `?`.

    Ablation: drop the `:(literal)` prefix — the spec now lives in `path_tracked_kind`,
    which this delegates to — and the first assertion flips to False."""
    repo = project.project
    _metachar_pair(repo, "docs[a]", "docsa")  # both committed, and the glob collides
    assert verify.path_tracked_file(repo, "docs[a]/f.md")
    assert verify.path_tracked_file(repo, "docsa/f.md")
    # The absent-path direction still holds; it is just not what pins the pathspec.
    git(repo, "rm", "-r", "-q", "--cached", "--", ":(literal)docs[a]")
    assert not verify.path_tracked_file(repo, "docs[a]/f.md")


def test_path_tracked_file_raises_on_git_failure(project, monkeypatch):
    """Contracted to raise like every other probe here, so the shield's caller can
    make its own keep-the-pattern decision rather than inherit a silent False —
    which would drop a pattern on a fault and leak seeded files into a story commit."""
    repo = project.project

    def boom(_repo, *_args):
        raise verify.GitError("ls-files exploded")

    monkeypatch.setattr(verify, "git_bytes", boom)
    with pytest.raises(verify.GitError):
        verify.path_tracked_file(repo, "src.txt")


def test_path_tracked_kind_separates_untracked_file_and_dir(project):
    """The tri-state the shield reads (#484). A tracked FILE, a tracked DIRECTORY prefix
    and a path with no index entry want three different pattern treatments — drop,
    substitute one pattern per file provisioning wrote, keep — and the boolean sibling
    collapses the last two into a single False.

    Ablation: in `path_tracked_kind`, discriminate on `bool(entries)` instead of
    comparing the set against `{os.fsencode(rel)}`, and the directory case answers
    "file" — the shield would read a tracked skill tree as a tracked file, drop its
    pattern outright, and put nothing at all in its place."""
    repo = project.project
    (repo / "_bmad" / "render").mkdir(parents=True, exist_ok=True)
    (repo / "_bmad" / "render" / "render_skill.py").write_text("# renderer\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "render")
    (repo / "stray.txt").write_text("untracked\n")

    assert verify.path_tracked_kind(repo, "src.txt") == "file"
    assert verify.path_tracked_kind(repo, "_bmad/render/render_skill.py") == "file"
    # A directory lists the entries BENEATH it, never its own name — at either depth.
    assert verify.path_tracked_kind(repo, "_bmad/render") == "dir"
    assert verify.path_tracked_kind(repo, "_bmad") == "dir"
    # Both untracked directions, which `path_tracked` cannot separate either.
    assert verify.path_tracked_kind(repo, "stray.txt") == "untracked"
    assert verify.path_tracked_kind(repo, "never_existed.txt") == "untracked"


def test_path_tracked_kind_reads_a_metachar_name_past_its_glob_neighbour(project):
    """The literal-pathspec hazard, in the direction reading the output's TEXT cannot
    refuse on its own.

    When the metachar path IS a tracked file and its glob neighbour is tracked too, a
    bare pathspec returns BOTH names. The set then exceeds the singleton and a genuine
    tracked FILE reads "dir", so the shield substitutes per-file patterns for a tree it
    never wrote — for any project whose hook config or skill tree carries `[`, `*` or
    `?`.

    Ablation: drop the `:(literal)` prefix from `path_tracked_kind`'s spec alone (inline
    the bare rel in place of `_literal_specs`, so the sibling probes that share that
    helper stay untouched) and the first assertion flips to "dir". The absent-path
    assertion below flips too, to "dir" on the neighbour's name alone — where the
    boolean sibling's own record notes that direction ablates GREEN there, because
    `{neighbour} != {rel}` reads False whichever way it got there. Widening the answer
    from two states to three is what gives the second direction teeth."""
    repo = project.project
    _metachar_pair(repo, "docs[a]", "docsa")  # both committed, and the glob collides
    assert verify.path_tracked_kind(repo, "docs[a]/f.md") == "file"
    assert verify.path_tracked_kind(repo, "docsa/f.md") == "file"
    git(repo, "rm", "-r", "-q", "--cached", "--", ":(literal)docs[a]")
    assert verify.path_tracked_kind(repo, "docs[a]/f.md") == "untracked"


def test_path_tracked_kind_raises_on_git_failure(project, monkeypatch):
    """Contracted to raise like every other probe here, so the shield's caller makes its
    own keep-the-pattern decision rather than inheriting a silent answer. Of the three,
    a silent "file" drops the pattern and leaks seeded files into a story commit and a
    silent "dir" substitutes patterns for a tree provisioning never wrote; only
    "untracked" happens to coincide with the degrade, and a probe must not depend on
    which fault it draws.

    Pins the rc≠0 branch specifically: `git_bytes` returns the returncode as an ANSWER
    and never raises on it, so nothing but this check turns a failed spawn into a fault.

    Ablation: delete the `if proc.returncode != 0` raise and the call returns
    "untracked" — a failed probe reading as a clean answer. That same mutation leaves
    `test_path_tracked_file_raises_on_git_failure` GREEN, because it monkeypatches
    `git_bytes` to RAISE rather than to return a bad rc: the sibling pins propagation,
    not the branch that manufactures the fault, and only this test covers the latter."""
    repo = project.project

    def failed(_repo, *_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=["git"], returncode=128, stdout=b"", stderr=b"fatal: bad index file"
        )

    monkeypatch.setattr(verify, "git_bytes", failed)
    with pytest.raises(verify.GitError) as excinfo:
        verify.path_tracked_kind(repo, "src.txt")
    # The BARE rel is the operator's informative half; the magic prefix is our plumbing.
    assert "src.txt" in str(excinfo.value)
    assert "fatal: bad index file" in str(excinfo.value)


@RESERVED_IN_WINDOWS_FILENAMES
def test_path_tracked_reads_a_rel_beginning_with_a_colon(project):
    """A leading `:` is pathspec magic. Bare, git parses it as an (unknown) magic
    word and answers the empty set — i.e. "untracked", the direction that
    authorizes a delete. The literal prefix disarms it."""
    repo = project.project
    odd = repo / ":weird"
    odd.mkdir(exist_ok=True)
    (odd / "f.md").write_text("v1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "colon dir")
    assert verify.path_tracked(repo, ":weird/f.md")


def test_path_tracked_keeps_a_tracked_but_deleted_path(project):
    """The index entry outlives the file, and that is exactly the state a caller
    must not mistake for "not git's" — `reset --hard` will bring it back."""
    repo = project.project
    (repo / "src.txt").unlink()
    assert verify.path_tracked(repo, "src.txt")


def test_path_tracked_ignores_stderr_chatter_on_success(project, monkeypatch):
    """`ls-files` exits 0 while still writing to stderr (an unexecutable
    `core.fsmonitor` hook, an unknown `core.fsyncMethod`). Read against `_git`'s
    stdout+stderr MERGE that chatter is indistinguishable from an index entry, so
    an untracked path answers "tracked" — silent and inverted. Only stdout counts."""
    real = verify._run_git

    def noisy(cmd, repo, **kw):
        proc = real(cmd, repo, **kw)
        if "ls-files" in cmd:
            proc.stderr = "warning: unable to access '.git/hooks/fsmonitor': no such file\n"
        return proc

    monkeypatch.setattr(verify, "_run_git", noisy)
    assert not verify.path_tracked(project.project, "never_existed.txt")


def test_path_tracked_raises_on_git_failure(project):
    """Raises GitError like every other probe here — callers inside a rollback
    `finally` degrade toward leaving the file alone."""
    with pytest.raises(verify.GitError, match="ls-files"):
        verify.path_tracked(project.project / "not-a-repo", "src.txt")


# ------------------------------------------------------------- path_ignored (#577)
#
# The predicate `confirm` uses to keep a gitignored board OUT of its commit list.
# Contracted to answer git's own `add` refusal, not the ignore rules on their own —
# which is a different question wherever the index disagrees with a pattern.


def _ignore_rule(repo, *patterns: str) -> None:
    gitignore = repo / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
    gitignore.write_text(prefix + "".join(f"{p}\n" for p in patterns), encoding="utf-8")
    git(repo, "add", "--", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore rule")


def test_path_ignored_answers_gits_own_add_refusal(project):
    """The contract, stated as the two calls agreeing: whatever this says, `git add`
    does. An ignored untracked path is the one shape `add` refuses (rc 1) — and it
    refuses the whole operand list with it, which is the loss #577 is about."""
    repo = project.project
    _ignore_rule(repo, "board.yaml")
    (repo / "board.yaml").write_text("a: 1\n")

    assert verify.path_ignored(repo, repo / "board.yaml")
    assert not verify.path_ignored(repo, repo / "src.txt")
    # a path git has never seen, and one under no rule at all: both addable
    assert not verify.path_ignored(repo, repo / "never_existed.txt")
    with pytest.raises(verify.GitError):  # the refusal this predicate exists to avoid
        verify.commit_paths(repo, "would fail", [repo / "board.yaml"])


def test_path_ignored_is_false_for_a_tracked_path_under_a_matching_rule(project):
    """#392 seen from the other side: an ignore rule over a TRACKED regular file
    suppresses nothing, because git consults ignore rules only for untracked paths.
    `git add` stages it regardless, so a probe that read the RULE alone would drop a
    perfectly committable board from the commit list.

    `check-ignore` consults the index unless told not to, which is what makes one
    call answer both halves. Ablation: pass `--no-index` in `path_ignored` and this
    flips to True while the `commit_paths` assertion below still lands the commit —
    the probe and the action would then disagree."""
    repo = project.project
    _ignore_rule(repo, "board.yaml")
    (repo / "board.yaml").write_text("a: 1\n")
    git(repo, "add", "-f", "--", "board.yaml")
    git(repo, "commit", "-q", "-m", "force-track the board")

    assert verify.path_tracked(repo, "board.yaml")
    assert not verify.path_ignored(repo, repo / "board.yaml")
    # and git agrees: a modification to it commits like any other tracked file
    (repo / "board.yaml").write_text("a: 2\n")
    assert verify.commit_paths(repo, "tracked board moves", [repo / "board.yaml"])


def test_path_ignored_reads_a_metachar_name_literally(project):
    """A gitignore PATTERN is the wildmatch and the pathname is the literal, so `[`,
    `]`, `*` and `?` in the operand are inert here — unlike `path_tracked`, which
    needs `:(literal)` to survive them and which this function cannot use at all
    (`check-ignore` rejects pathspec magic outright).

    The collision is live: a `da/` rule DOES ignore `da/new.md`, and the question is
    whether asking about `d[a]/new.md` borrows that answer. It must not.

    Both operands have to be UNTRACKED for that question to be asked at all. This
    function consults the index, so a tracked pair reads not-ignored twice over for a
    reason that has nothing to do with globbing — the row would pass whether or not
    `d[a]` borrowed its neighbour's answer, and the rule would be inert against both.
    The `da/new.md` assertion is the positive control that proves it is not."""
    repo = project.project
    literal, victim = _metachar_pair(repo, "d[a]", "da")  # committed, glob-colliding
    _ignore_rule(repo, "da/")
    for parent in (literal.parent, victim.parent):
        (parent / "new.md").write_text("untracked\n")

    assert not verify.path_ignored(repo, literal.parent / "new.md")
    assert verify.path_ignored(repo, victim.parent / "new.md")  # the rule does reach
    # and the committed pair is the OTHER asymmetry: a rule over a tracked file is
    # inert, so both of those read not-ignored however the operand globs
    assert not verify.path_ignored(repo, literal)
    assert not verify.path_ignored(repo, victim)


# A board rel beginning with `:` is read as pathspec magic, and it fails two ways
# that redden APART — which is why these are two rows rather than one: the loud row's
# assertion never runs if the quiet row's has already failed the test. Exotic names,
# but `sprint_status` is resolved out of the operator's `_bmad/bmm/config.yaml` and
# nothing sanitizes it — the premise that makes `commit_paths` force every operand
# literal. Ablation for both: drop the `./` in `path_ignored`.


@RESERVED_IN_WINDOWS_FILENAMES
def test_path_ignored_disarms_supported_pathspec_magic(project):
    """The QUIET half, and the reason the `./` is not cosmetic. `:(top)` is magic git
    SUPPORTS, so it answers about what the magic denotes — plain `board.yaml`, which
    the rule here does ignore — and a bare operand reads rc 0 for a file no rule
    matches. No error, just the wrong answer, in the direction that drops a
    committable board from `confirm`'s operand list so its advance never commits."""
    repo = project.project
    _ignore_rule(repo, "board.yaml")
    (repo / "board.yaml").write_text("a: 1\n")
    (repo / ":(top)board.yaml").write_text("a: 1\n")

    assert verify.path_ignored(repo, repo / "board.yaml")  # the magic's TARGET
    assert not verify.path_ignored(repo, repo / ":(top)board.yaml")


@RESERVED_IN_WINDOWS_FILENAMES
def test_path_ignored_disarms_unsupported_pathspec_magic(project):
    """The LOUD half. `:(literal)` is magic `check-ignore` rejects outright — rc 128,
    so an un-prefixed operand raises `GitError` here instead of answering. The caller
    degrades to not-ignored, keeping a genuinely ignored board in the operand list,
    and `git add` refuses the whole list along with it: the #577 loss of the spec and
    park-record writes. Under the ablation this row ERRORS on the raise rather than
    failing an assertion, which is how it stays distinct from its sibling above."""
    repo = project.project
    _ignore_rule(repo, ":(literal)board.yaml")
    (repo / ":(literal)board.yaml").write_text("a: 1\n")

    assert verify.path_ignored(repo, repo / ":(literal)board.yaml")


def test_path_ignored_is_false_outside_the_repo(project, tmp_path):
    """Nothing to omit from a commit that will not contain it: `commit_paths` drops
    an out-of-repo path itself, so answering False here keeps the two agreeing."""
    assert not verify.path_ignored(project.project, tmp_path / "elsewhere" / "board.yaml")


@pytest.mark.parametrize("refused", ["repo", "candidate"])
def test_path_ignored_is_false_when_resolution_is_uncertain(project, monkeypatch, refused):
    """Resolution uncertainty keeps the path eligible for the exact commit and never
    fabricates a lexical git operand. Ablation target: move the repo resolve outside
    the guard or narrow it back to `ValueError`, and the matching row raises instead
    of returning False before the empty git-call assertion."""
    repo = project.project
    candidate = repo / "board.yaml"
    refuse_to_resolve(monkeypatch, repo if refused == "repo" else candidate)
    git_calls = []

    def spy_git(*args, **kwargs):
        git_calls.append((args, kwargs))

    monkeypatch.setattr(verify, "_run_git", spy_git)

    assert verify.path_ignored(repo, candidate) is False
    assert git_calls == []


def test_path_ignored_raises_on_git_failure(project):
    """Raises GitError like every other probe here. Its caller degrades by keeping
    the path IN the commit list — uncertainty must not silently drop a write.

    The path has to sit UNDER the bogus root: an out-of-repo one answers False
    without ever spawning git, which is the other branch's contract."""
    missing = project.project / "not-a-repo"
    with pytest.raises(verify.GitError, match="check-ignore"):
        verify.path_ignored(missing, missing / "src.txt")


def test_worktree_clean_ignores_stderr_chatter_on_success(project, monkeypatch):
    """A pristine tree must not read DIRTY because git wrote to stderr while
    exiting 0. Six callers gate on this and `cli.py`'s three refuse the command
    outright, so the merged-stream read made a noisy git config unable to start a
    run — with no file named in the message."""
    real = verify._run_git

    def noisy(cmd, repo, **kw):
        proc = real(cmd, repo, **kw)
        if "status" in cmd:
            proc.stderr = "warning: core.fsyncMethod unknown value\n"
        return proc

    monkeypatch.setattr(verify, "_run_git", noisy)
    assert verify.worktree_clean(project.project)
    (project.project / "stray.txt").write_text("real change\n")
    assert not verify.worktree_clean(project.project)  # a genuine change still shows


def test_path_clean_reports_untracked_files_when_git_hides_them(project):
    """A publication check must see a new file regardless of display preferences.

    Ablation: remove --untracked-files=all and the dirty assertion fails.
    """
    repo = project.project
    git(repo, "config", "status.showUntrackedFiles", "no")
    target = repo / "new-ledger.md"
    target.write_text("published\n", encoding="utf-8")
    assert git(repo, "status", "--porcelain", "--", target.name) == ""
    assert not verify.path_clean(repo, target.name)


def test_path_clean_treats_a_glob_basename_literally(project):
    """A dirty neighbor cannot make a clean published file require staging.

    Ablation: remove literal pathspec escaping and the clean assertion fails.
    """
    repo = project.project
    target = repo / "ledger[1].md"
    neighbor = repo / "ledger1.md"
    target.write_text("published\n", encoding="utf-8")
    neighbor.write_text("before\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "seed ledger names")
    neighbor.write_text("operator edit\n", encoding="utf-8")
    assert git(repo, "status", "--porcelain", "--", target.name)
    assert verify.path_clean(repo, target.name)


def test_path_clean_ignores_stderr_chatter_on_success(project):
    """`path_clean`'s narrow sibling of the row above, and it inherits the hazard for
    the same reason: `status --porcelain` exits 0 while warning on stderr, so against
    a merged stream an UNCHANGED pathspec reads non-empty and the function answers
    DIRTY about a file that matches HEAD.

    That direction is not benign. `sweep._commit_ledger` takes this as the decision
    to publish, so on a host whose git config warns, every already-clean publish
    would stage and re-interrogate a file it had nothing to say about — reaching git
    and the index for a non-event, on the ordinary idempotent-replay path (a resumed
    cycle re-closing ids already `done`).

    REAL-GIT axis (#442), like the `commit_paths` no-op row below: `make_git_noisy`
    sets an unknown VALUE for a known KEY, which is a warning at rc 0 and the normal
    shape on a host the orchestrator does not control — not a synthetic stderr.

    The second assertion is the other half: a read that always answered True would
    satisfy the first alone.

    Ablation target: return `(proc.stdout + proc.stderr).strip() == ""` and this
    fails alone, answering DIRTY for the unchanged pathspec."""
    repo = project.project
    make_git_noisy(repo)

    assert verify.path_clean(repo, "src.txt")  # unchanged, despite the warning

    (repo / "src.txt").write_text("real change\n", encoding="utf-8")
    assert not verify.path_clean(repo, "src.txt")  # ...and a genuine change still shows


def test_path_clean_types_a_directory_in_no_repository(tmp_path, monkeypatch):
    """REAL git in a directory no repository encloses answers `fatal: not a git
    repository (or any ...)`, and `path_clean` types that answer as
    `GitNotARepositoryError` — the one `GitError` `sweep._commit_ledger`'s ledger
    family still degrades on (DW-336). `GIT_CEILING_DIRECTORIES` at the parent stops
    discovery there, so an enclosing checkout (a tmp dir under a repo) cannot turn
    the row into a clean answer.

    Ablation: drop the subtype raise in `path_clean` and this fails on the plain
    `GitError`."""
    bare = tmp_path / "outside"
    bare.mkdir()
    (bare / "ledger.md").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(verify.GitNotARepositoryError, match="not a git repository"):
        verify.path_clean(bare, "ledger.md")


def test_path_clean_leaves_a_broken_gitfile_untyped(tmp_path, monkeypatch):
    """A `.git` gitfile pointing at a missing gitdir answers `fatal: not a git
    repository: <path>` (git 2.56+: `fatal: gitfile does not point to a valid
    repository: <path>`) — no `(or any ` either way. That is a corrupt repository
    pointer, not an absent repository, so it stays a plain `GitError` a ledger
    publish re-raises.

    Ablation: widen the match to `fatal: not a git repository` and this fails on the
    subtype — before git 2.56 only; from 2.56 the gitfile wording no longer carries
    that phrase, and `..._pre_256_broken_gitfile_wording_untyped` pins the narrow
    match on every git."""
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text(f"gitdir: {tmp_path / 'missing'}\n", encoding="utf-8")
    (broken / "ledger.md").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(
        verify.GitError,
        match="not a git repository|gitfile does not point to a valid repository",
    ) as info:
        verify.path_clean(broken, "ledger.md")
    assert not isinstance(info.value, verify.GitNotARepositoryError)


def test_path_clean_matches_the_discovery_failure_in_stderr_only(tmp_path, monkeypatch):
    """The discovery prefix counts only on STDERR: a stdout record carrying the same
    text (a path git lists under that name) is not git's answer about the repository,
    so an rc-128 failure with it in stdout alone stays a plain `GitError`.

    Ablation: match against the merged `stdout + stderr` and this fails on the
    subtype."""

    def stub(cmd, repo, **kw):
        return subprocess.CompletedProcess(
            cmd,
            128,
            stdout="?? fatal: not a git repository (or any of the parent directories)\n",
            stderr="fatal: unable to read index\n",
        )

    monkeypatch.setattr(verify, "_run_git", stub)
    with pytest.raises(verify.GitError, match="unable to read index") as info:
        verify.path_clean(tmp_path, "ledger.md")
    assert not isinstance(info.value, verify.GitNotARepositoryError)


def _stub_status_failure(monkeypatch, stderr):
    """Pin `_run_git` to an rc-128 `git status` failing with `stderr` alone."""

    def stub(cmd, repo, **kw):
        return subprocess.CompletedProcess(cmd, 128, stdout="", stderr=stderr)

    monkeypatch.setattr(verify, "_run_git", stub)


def test_path_clean_leaves_the_pre_256_broken_gitfile_wording_untyped(tmp_path, monkeypatch):
    """Git before 2.56 words a broken gitfile `fatal: not a git repository: <path>`
    — the discovery stem without `(or any `. Stubbed so the narrow match stays
    pinned on a git 2.56+ host, where the real-gitfile row sees the new wording.

    Ablation: widen the match to `fatal: not a git repository` and this fails on the
    subtype."""
    _stub_status_failure(monkeypatch, "fatal: not a git repository: /x/broken/.git\n")
    with pytest.raises(verify.GitError, match="not a git repository: /x/broken") as info:
        verify.path_clean(tmp_path, "ledger.md")
    assert not isinstance(info.value, verify.GitNotARepositoryError)


def test_path_clean_types_the_mount_point_discovery_failure(tmp_path, monkeypatch):
    """Git's OTHER discovery-failure form, printed when the walk stops at a
    filesystem boundary: `(or any parent up to mount point ...)`, followed by a
    `Stopping at filesystem boundary` advisory line. It is the same answer — no
    repository encloses the directory — so it takes the same type.

    Ablation: lengthen the prefix to `(or any of the parent directories)` and this
    fails on the plain `GitError`."""
    _stub_status_failure(
        monkeypatch,
        "fatal: not a git repository (or any parent up to mount point /mnt)\n"
        "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n",
    )
    with pytest.raises(verify.GitNotARepositoryError, match="mount point /mnt"):
        verify.path_clean(tmp_path, "ledger.md")


def test_path_clean_ignores_the_discovery_prefix_quoted_mid_line(tmp_path, monkeypatch):
    """Git quotes operator path text in its own messages (`cannot change to
    '<repo>'`), so a repository path that happens to contain the discovery prefix
    must not type a different fault as not-a-repository: the prefix counts only at
    the START of a stderr line.

    Ablation: match with an unanchored `_NOT_A_REPOSITORY_PREFIX in proc.stderr`
    and this fails on the subtype."""
    _stub_status_failure(
        monkeypatch,
        "fatal: cannot change to '/x/fatal: not a git repository (or any y': "
        "No such file or directory\n",
    )
    with pytest.raises(verify.GitError, match="cannot change to") as info:
        verify.path_clean(tmp_path, "ledger.md")
    assert not isinstance(info.value, verify.GitNotARepositoryError)


def test_verify_dev_bundle_empty_artifacts_listing_refuses_the_receipt_under_host_noise(project):
    """`_artifact_dir_entries` inherits `path_clean`'s hazard: `status --porcelain`
    exits 0 while warning on stderr, so read against a merged stream an EMPTY
    artifacts dir would list one phantom record and the receipt would be accepted
    over nothing. Only stdout counts.

    Two guards stand between the chatter and the receipt — the stdout-alone read
    and the `!! ` record filter — and either alone keeps this row green, so the
    row pins the PAIR: it holds as long as at least one survives. Ablation,
    MEASURED: build the entries from `(proc.stdout + proc.stderr)` AND keep every
    non-blank line, and this fails with the receipt accepted over an empty dir;
    the merged stream with the filter kept still passes, which is why the filter
    is not a license to drop the stdout-alone read (the filter is about which
    RECORDS count, not about which STREAM carries them)."""
    make_git_noisy(project.project)
    sp = project.project / "spec-dw-test-bundle.md"
    write_spec(sp, "in-progress", "placeholder")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "track the bundle spec outside the artifacts dir")
    task = make_bundle_task(project)
    write_spec(sp, "in-review", task.baseline_commit)
    assert not any(project.implementation_artifacts.iterdir())
    rj = {"workflow": "auto-dev", "spec_file": str(sp), "artifact_only": True}

    out = verify.verify_dev_bundle(task, project, rj)

    assert not out.ok and out.retryable
    assert "lists no ignored entries" in out.reason
    assert out.artifact_only_accepted is False


# ------------------------------------------ probes that return git's text (#442)
#
# The rest of the family #441 documented and did not widen to. A real git config
# does the reddening here rather than a synthetic stderr, so the row stands on
# git's own behavior: `make_git_noisy` sets an unknown VALUE for a known KEY,
# which warns on stderr at rc 0 — the normal path on a host whose git config the
# orchestrator does not control.


def test_rev_parse_head_reads_stdout_alone_under_host_noise(project):
    """A warning-suffixed "sha" is not a sha. It reaches every commit comparison
    and the baselines persisted in run state, so a resume grades a warning-carrying
    string against a clean one and reads "moved" — silent, with a plausible-looking
    value.

    The third assertion is not implied by the first: equality alone would also hold
    if the conftest oracle were corrupted the same way, and it reads stdout alone.

    Ablation target: put `rev_parse_head` back on `_git` (the stdout+stderr merge)
    and this fails alone, on a return carrying the warning — while
    `test_last_commit_for_reads_stdout_alone_under_host_noise` and
    `test_current_branch_reads_stdout_alone_under_host_noise` stay green, since each
    site is converted separately."""
    repo = project.project
    warning = make_git_noisy(repo)

    head = verify.rev_parse_head(repo)

    assert head == git(repo, "rev-parse", "HEAD")  # conftest git() = stdout.strip()
    assert len(head) == 40 and all(c in "0123456789abcdef" for c in head)
    assert warning not in head


def test_last_commit_for_reads_stdout_alone_under_host_noise(project):
    """Same shape as its `rev-parse` sibling, one caller further out: this sha backs
    an operator-park record's provenance (operatoractions.py), which is written into
    the very commit it rides and so cannot be re-derived later.

    Ablation target: put `last_commit_for` back on `_git` and this fails alone."""
    repo = project.project
    warning = make_git_noisy(repo)

    sha = verify.last_commit_for(repo, repo / "src.txt")

    assert sha == git(repo, "log", "-n", "1", "--format=%H", "--", "src.txt")
    assert len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
    assert warning not in sha


def test_rev_parse_head_failure_still_carries_git_stderr(tmp_path):
    """The other direction of the split: reading stdout alone for the VALUE must not
    cost the ERROR path its diagnostic. git puts "not a git repository" on stderr, so
    a message built from stdout alone would name the directory and say nothing about
    why — which is the whole content of this failure.

    Ablation target: in `rev_parse_head`, swap the raise's `detail` back to `out`
    (leaving `_git_out` and the `return out` in place) and this fails alone, on an
    empty message — while `test_rev_parse_head_reads_stdout_alone_under_host_noise`
    stays green. That disjointness is what proves this is not a restatement of it."""
    with pytest.raises(verify.GitError) as excinfo:
        verify.rev_parse_head(tmp_path)

    assert "not a git repository" in str(excinfo.value)


def test_untracked_files_reads_stdout_alone_under_host_noise(project):
    """REAL-GIT axis: the reddening comes from git's own rc-0 stderr
    (`make_git_noisy`), not a synthetic line. Against `_git`'s merge that warning
    splits off as a phantom untracked path on a PRISTINE tree, and this probe's
    contract is what a plain `git clean -fd` would remove — so the phantom is a
    ROLLBACK CANDIDATE. Silent, on every host whose git config warns.

    Both halves matter: the empty set proves no phantom, and the second proves the
    fix did not simply blank the probe.

    Ablation target: put `untracked_files` back on `_git` (the merge) and this fails
    alone, on a set carrying the warning — the four sibling #442 rows added with it
    (`commits_above`, `prune_preserve_refs`, `worktree_list`, `capture_diff`) stay
    green, since each site is converted separately."""
    repo = project.project
    make_git_noisy(repo)

    assert verify.untracked_files(repo) == set()  # pristine tree, no phantom

    (repo / "new.txt").write_text("real untracked\n")
    assert verify.untracked_files(repo) == {"new.txt"}  # and it still sees real ones


def test_commits_above_reads_stdout_alone_under_host_noise(project):
    """REAL-GIT axis, same `make_git_noisy` shape. Against the merge the warning is
    a phantom SHA, handed to `preserve_commits` as an attempt commit — and the
    docstring's "Empty when HEAD is at or behind baseline" stops holding. Silent.

    `rev_parse_head` is the oracle here because it already reads stdout alone
    (converted with the same helper), so the baseline it hands back is clean.

    Ablation target: put `commits_above` back on `_git` and this fails alone, on
    `["warning: ignoring unknown core.fsyncMethod value …"]` where `[]` was
    expected."""
    repo = project.project
    make_git_noisy(repo)
    baseline = verify.rev_parse_head(repo)

    assert verify.commits_above(repo, baseline) == []  # HEAD at baseline

    (repo / "impl.txt").write_text("work\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attempt work")

    assert verify.commits_above(repo, baseline) == [verify.rev_parse_head(repo)]


def _inject_git_stderr(monkeypatch, line: str) -> None:
    """Prepend `line` to the stderr of every git spawn verify.py makes, leaving the
    return code and stdout untouched — the house `monkeypatch.setattr(verify.subprocess,
    "run", …)` seam (see `test_capture_diff_timeout_becomes_git_error`), wrapping the
    real `subprocess.run` rather than scripting it.

    A synthetic shape is used only where the real `core.fsyncMethod` warning CANNOT
    redden the row; each caller's docstring says why. Bytes and `None` stderr pass
    through untouched, so a `binary=True` spawn is not corrupted into a type error."""
    real_run = verify.subprocess.run

    def noisy_run(cmd, **kwargs):
        proc = real_run(cmd, **kwargs)
        if not isinstance(proc.stderr, str):
            return proc
        return verify.subprocess.CompletedProcess(
            proc.args, proc.returncode, proc.stdout, line + proc.stderr
        )

    monkeypatch.setattr(verify.subprocess, "run", noisy_run)


def test_capture_diff_untracked_leg_reads_stdout_alone(project, monkeypatch):
    """SEAM axis, deliberately — the real warning cannot redden this row, and a test
    that cannot redden is not evidence. Measured at git 2.55.0: the phantom rel that
    the `core.fsyncMethod` warning splits off reaches
    `git diff --no-index -- /dev/null "<phantom>"`, which exits **1** ("could not
    access") with EMPTY stdout — and rc 1 is exactly the code this caller already
    tolerates as "the files differ", so nothing is appended and the patch is
    unchanged. #442's claim that the phantom "becomes a file that cannot be opened"
    and corrupts the patch does not hold for that shape.

    The injected line is instead the name of a file that IS tracked and unmodified,
    so it can never legitimately appear in `ls-files --others` output. Pre-fix that
    rel is real on disk, `diff --no-index` succeeds against it, and the patch gains
    an add-from-empty `new file mode` hunk for an already-tracked file.

    Ablation target: put the untracked leg back on `_git` (the merge) and this fails
    alone, on a patch carrying that hunk for `src.txt` where `""` was expected."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    _inject_git_stderr(monkeypatch, "src.txt\n")

    assert verify.capture_diff(repo, baseline) == ""


def test_commit_paths_refuses_to_stage_a_glob_neighbour(project):
    """`commit_paths` promises "exactly `paths` (and nothing else)". Unescaped, a
    configured artifacts dir carrying `[` also stages the operator's unrelated
    edit in the colliding sibling — committed under a story's name."""
    repo = project.project
    target, victim = _metachar_pair(repo, "docs[a]", "docsa")
    target.write_text("the artifact this commit is for\n")
    victim.write_text("the operator's own uncommitted work\n")

    sha = verify.commit_paths(repo, "chore: artifact only", [target])

    assert sha is not None
    status = git(repo, "status", "--porcelain")
    assert "docsa/f.md" in status  # the neighbour is STILL uncommitted
    assert "docs[a]" not in status  # the named path did land
    assert victim.read_text() == "the operator's own uncommitted work\n"


def test_commit_paths_leaves_a_record_for_a_gitignored_path(project):
    """With the ledger gitignored — the shape `_carry_harvested_deferrals` hits —
    `git add` REFUSES an explicitly named ignored path (rc 1) but SKIPS a globbed
    one. Bare, the call could exit rc 0 having staged nothing and report success
    having committed no ledger; the literal operand raises instead, so the caller
    still has a record."""
    repo = project.project
    gitignore = repo / ".gitignore"
    gitignore.write_text(gitignore.read_text() + "ignored-dir/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore")
    (repo / "ignored-dir").mkdir(exist_ok=True)
    ledger = repo / "ignored-dir" / "deferred-work.md"
    ledger.write_text("# ledger\n")

    with pytest.raises(verify.GitError, match="git add failed"):
        verify.commit_paths(repo, "chore: ledger", [ledger])


def test_exclude_specs_does_not_hide_a_siblings_diff(project):
    """An artifacts dir whose name carries `*` must not also exclude the sibling
    tree it glob-matches: `has_changes_since` would answer "no changes" for a dev
    attempt that changed real code, the false-green direction (#423 item 3)."""
    repo = project.project
    _metachar_pair(repo, "doc-x", "doc-y")  # committed, both under the `doc*` glob
    baseline = verify.rev_parse_head(repo)
    (repo / "doc-y" / "f.md").write_text("a real change outside the artifacts dir\n")

    assert verify.has_changes_since(repo, baseline, exclude=("doc*",))


def test_exclude_specs_agrees_with_path_under_any(project):
    """The two halves of ONE `has_changes_since` answer — the git exclusion over
    tracked changes and `_path_under_any` over untracked ones — must not disagree
    about what "under the artifact dir" means (#423 item 4)."""
    for prefix, path in (("docs[a]", "docsa"), ("q?r", "qxr"), ("doc*", "docsa/f.md")):
        git_excludes = verify._exclude_specs((prefix,)) == [f":(exclude,literal){prefix}"]
        python_under = verify._path_under_any(path, (prefix,))
        assert git_excludes and not python_under, f"{prefix} vs {path}"


def test_safe_rollback_preserve_does_not_restore_a_glob_neighbour(project):
    """`preserve` restores operator-configured dirs from the snapshot, and this leg
    WRITES. Bare, `checkout <snap> -- 'doc*'` also restores every sibling the glob
    reaches — and because the snapshot is a `stash create` of the DIRTY tree, that
    hands the dev attempt's change back after the reset was supposed to discard it.
    The rollback silently under-reverts, and the next preflight sees a tree the
    engine believes it rolled back (#423 item 5)."""
    repo = project.project
    # Only the NEIGHBOUR exists on disk; `doc*` is the operator's configured
    # preserve dir, which the literal reading matches nothing for (a benign
    # "pathspec did not match"). Keeping it absent is what makes the assertion
    # discriminating AND lets the row run on Windows, where `*` cannot be a
    # filename: bare, the glob reaches `docsa` and hands its change back.
    (repo / "docsa").mkdir(parents=True, exist_ok=True)
    neighbour = repo / "docsa" / "f.md"
    neighbour.write_text("v1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "neighbour")
    baseline = verify.rev_parse_head(repo)
    snap = sorted(verify.untracked_files(repo))
    neighbour.write_text("the dev attempt's change\n")  # outside preserve — must revert

    verify.safe_rollback(
        repo, baseline, baseline_untracked=snap, keep=(".bmad-loop",), preserve=("doc*",)
    )

    assert neighbour.read_text() == "v1\n"  # reverted, not resurrected by the glob


def test_commit_story(project):
    task = make_task(project)
    (project.project / "src.txt").write_text("done work\n")
    sha = verify.commit_story(project.project, f"story {task.story_key}: via bmad-loop")
    assert sha != task.baseline_commit
    assert verify.worktree_clean(project.project)


def test_finalize_commit_squashes_chain_to_one(project):
    """The skill commits each iteration; finalize_commit collapses the whole
    chain since baseline (plus the orchestrator's uncommitted bookkeeping) into
    ONE commit carrying the orchestrator's message."""
    baseline = verify.rev_parse_head(project.project)
    # two "skill" commits since baseline (a dev pass + a review pass)
    (project.project / "src.txt").write_text("dev work\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "skill: implement")
    (project.project / "src.txt").write_text("dev work\nreview fix\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "skill: review fix")
    # an uncommitted orchestrator bookkeeping write (e.g. sprint-status)
    (project.project / "sprint.txt").write_text("done\n")

    sha = verify.finalize_commit(project.project, baseline, "story 1-1-a: via bmad-loop")

    assert sha is not None and sha != baseline
    assert verify.worktree_clean(project.project)
    # exactly one commit on top of baseline, with the orchestrator's message
    log = git(project.project, "log", "--format=%s", f"{baseline}..HEAD")
    assert log.splitlines() == ["story 1-1-a: via bmad-loop"]
    # all the content (skill commits + bookkeeping) is in that single commit
    assert (project.project / "src.txt").read_text() == "dev work\nreview fix\n"
    assert (project.project / "sprint.txt").read_text() == "done\n"


def test_finalize_commit_restores_head_when_commit_fails(project):
    """If `git commit` fails after the soft reset (e.g. a rejecting pre-commit hook),
    HEAD must be restored to the skill commit chain — not left rewound to baseline
    with the chain dropped from the branch pointer."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("dev work\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "skill: implement")
    head_before = verify.rev_parse_head(project.project)
    # a pre-commit hook that always fails makes finalize's commit step fail
    hook = project.project / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="git commit failed"):
        verify.finalize_commit(project.project, baseline, "story: via bmad-loop")

    assert verify.rev_parse_head(project.project) == head_before  # chain preserved


def test_finalize_commit_no_vcs_or_missing_baseline_returns_none(project):
    assert verify.finalize_commit(project.project, None, "msg") is None
    assert verify.finalize_commit(project.project, "NO_VCS", "msg") is None


def test_finalize_commit_nothing_to_finalize_returns_none(project):
    """Tree already equals baseline (no skill commits, no bookkeeping delta)."""
    baseline = verify.rev_parse_head(project.project)
    assert verify.finalize_commit(project.project, baseline, "msg") is None
    assert verify.rev_parse_head(project.project) == baseline


def test_finalize_commit_only_uncommitted_bookkeeping(project):
    """No skill commits, just the orchestrator's uncommitted writes → one commit."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("uncommitted change\n")

    sha = verify.finalize_commit(project.project, baseline, "story: via bmad-loop")

    assert sha is not None and sha != baseline
    assert verify.worktree_clean(project.project)
    log = git(project.project, "log", "--format=%s", f"{baseline}..HEAD")
    assert log.splitlines() == ["story: via bmad-loop"]


def _commit_ledger_at_baseline(project, text: str = "# ledger\nDW-1 open\n") -> tuple[Path, str]:
    """A tracked ledger committed at a fresh baseline; returns it and its rel."""
    ledger = project.project / "_bmad-output" / "impl" / "deferred-work.md"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(text, encoding="utf-8")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "ledger")
    return ledger, ledger.relative_to(project.project).as_posix()


def test_finalize_commit_exclude_paths_leaves_the_path_at_baseline(project):
    """`exclude_paths` (a T1 sweep worker's ledger, DW-692): the ledger, changed
    both in a skill-chain commit and uncommitted, lands at its BASELINE blob in
    the squashed commit, beside the code change, while the working tree keeps
    every edit. The staged validator already sees the reset index.
    Ablation (performed): drop the `reset <baseline> -- :(literal)<rel>` loop
    from `finalize_commit` -> FAILED (the commit carries the chain's and the
    uncommitted ledger bytes)."""
    ledger, rel = _commit_ledger_at_baseline(project)
    baseline = verify.rev_parse_head(project.project)
    baseline_blob = git(project.project, "rev-parse", f"{baseline}:{rel}")
    (project.project / "src.txt").write_text("dev work\n")
    ledger.write_text("# ledger\nDW-1 done (chain)\n", encoding="utf-8")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "skill: implement")
    ledger.write_text("# ledger\nDW-1 done (chain)\nDW-9 open (harvest)\n", encoding="utf-8")
    staged: list[str] = []

    def validate_staged() -> object:
        staged.append(verify.staged_blob_oid(project.repo_root, rel))
        return None

    sha = verify.finalize_commit(
        project.project,
        baseline,
        "sweep: via bmad-loop",
        staged_validator=validate_staged,
        exclude_paths=(rel,),
    )

    assert sha is not None and sha != baseline
    log = git(project.project, "log", "--format=%s", f"{baseline}..HEAD")
    assert log.splitlines() == ["sweep: via bmad-loop"]
    assert git(project.project, "show", "HEAD:src.txt") == "dev work"
    assert git(project.project, "rev-parse", f"HEAD:{rel}") == baseline_blob
    assert staged == [baseline_blob]
    assert ledger.read_text(encoding="utf-8") == (
        "# ledger\nDW-1 done (chain)\nDW-9 open (harvest)\n"
    )
    # modified in the working tree, nothing staged
    assert git(project.project, "diff", "--name-only", "--", rel) == rel
    assert git(project.project, "diff", "--cached", "--name-only") == ""


def test_finalize_commit_exclude_paths_drops_a_path_new_since_baseline(project):
    """An excluded path absent at baseline leaves the index altogether: the
    commit holds the code change only, and the file stays on disk untracked."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("dev work\n")
    ledger = project.project / "_bmad-output" / "impl" / "deferred-work.md"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("# ledger\n", encoding="utf-8")
    rel = ledger.relative_to(project.project).as_posix()

    sha = verify.finalize_commit(project.project, baseline, "msg", exclude_paths=(rel,))

    assert sha is not None
    names = git(project.project, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert names == ["src.txt"]
    assert ledger.read_text(encoding="utf-8") == "# ledger\n"
    assert git(project.project, "status", "--porcelain", "--", rel).startswith("??")


def test_finalize_commit_exclude_paths_only_change_is_the_no_op_arm(project):
    """When the excluded ledger is the only change — even one a chain commit
    already holds — there is nothing to finalize: None, HEAD at baseline, the
    ledger edit still on disk.
    Ablation (performed): drop the reset loop -> FAILED (a commit carrying the
    ledger is made)."""
    ledger, rel = _commit_ledger_at_baseline(project)
    baseline = verify.rev_parse_head(project.project)
    ledger.write_text("# ledger\nDW-1 done\n", encoding="utf-8")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "chore(deferred-work): engine bookkeeping")
    ledger.write_text("# ledger\nDW-1 done\nDW-2 open\n", encoding="utf-8")

    assert verify.finalize_commit(project.project, baseline, "msg", exclude_paths=(rel,)) is None
    assert verify.rev_parse_head(project.project) == baseline
    assert ledger.read_text(encoding="utf-8") == "# ledger\nDW-1 done\nDW-2 open\n"


def test_finalize_commit_exclude_paths_refuses_a_hook_that_restages_the_path(project):
    """A pre-commit hook that restages an excluded path (``git add -- <ledger>``)
    undoes the index reset, so the commit would carry the ledger: finalize raises
    ``GitError``, HEAD returns to the skill chain, and the ledger keeps its edit
    on disk.
    Ablation (performed): drop the post-commit `path_entry_unchanged_between` loop from
    `finalize_commit` -> FAILED (the commit lands carrying the ledger)."""
    ledger, rel = _commit_ledger_at_baseline(project)
    baseline = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("dev work\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "skill: implement")
    original_head = verify.rev_parse_head(project.project)
    ledger.write_text("# ledger\nDW-1 done\n", encoding="utf-8")
    hook = project.project / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ngit add -- '{rel}'\n")
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="a commit hook restaged it"):
        verify.finalize_commit(project.project, baseline, "msg", exclude_paths=(rel,))

    assert verify.rev_parse_head(project.project) == original_head
    assert git(project.project, "rev-parse", f"HEAD:{rel}") == git(
        project.project, "rev-parse", f"{baseline}:{rel}"
    )
    assert ledger.read_text(encoding="utf-8") == "# ledger\nDW-1 done\n"


def test_finalize_commit_validates_once_after_add_and_never_restages(project):
    baseline = verify.rev_parse_head(project.project)
    path = project.project / "src.txt"
    path.write_text("accepted bytes\n")
    rel = path.relative_to(project.repo_root).as_posix()
    accepted_oid = verify.git_normalized_blob_oid(project.repo_root, rel, path)
    calls = []

    def validate_staged():
        calls.append(verify.staged_blob_oid(project.repo_root, rel))
        path.write_text("post-staging writer\n")

    sha = verify.finalize_commit(
        project.project,
        baseline,
        "story: via bmad-loop",
        staged_validator=validate_staged,
    )

    assert sha is not None
    assert calls == [accepted_oid]
    assert git(project.project, "show", "HEAD:src.txt") == "accepted bytes"
    assert path.read_text() == "post-staging writer\n"


def test_finalize_commit_staged_rejection_precedes_commit_and_preserves_head(project):
    baseline = verify.rev_parse_head(project.project)
    path = project.project / "src.txt"
    path.write_text("skill commit bytes\n")
    git(project.project, "add", "--", "src.txt")
    git(project.project, "commit", "-q", "-m", "skill: implementation")
    original_head = verify.rev_parse_head(project.project)
    path.write_text("rejected bytes\n")
    marker = project.project / "commit-hook-ran"
    hook = project.project / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf ran > commit-hook-ran\n")
    hook.chmod(0o755)

    def reject_staged():
        raise RuntimeError("staged deliverable drift")

    with pytest.raises(RuntimeError, match="staged deliverable drift"):
        verify.finalize_commit(
            project.project,
            baseline,
            "story: via bmad-loop",
            staged_validator=reject_staged,
        )

    assert not marker.exists()
    assert verify.rev_parse_head(project.project) == original_head


def test_finalize_commit_restores_original_chain_when_hook_mutates_validated_index(project):
    baseline = verify.rev_parse_head(project.project)
    path = project.project / "src.txt"
    path.write_text("skill commit bytes\n")
    git(project.project, "add", "--", "src.txt")
    git(project.project, "commit", "-q", "-m", "skill: implementation")
    original_head = verify.rev_parse_head(project.project)
    assert original_head != baseline
    path.write_text("accepted bytes\n")
    rel = path.relative_to(project.repo_root).as_posix()
    accepted_oid = verify.git_normalized_blob_oid(project.repo_root, rel, path)
    hook = project.project / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf 'hook mutation\\n' > src.txt\ngit add -- src.txt\n")
    hook.chmod(0o755)

    def validate_commit(revision, staged_snapshot):
        if verify.revision_blob_oids(project.repo_root, revision, (rel,)) != staged_snapshot:
            raise RuntimeError("committed deliverable drift")

    with pytest.raises(RuntimeError, match="committed deliverable drift"):
        verify.finalize_commit(
            project.project,
            baseline,
            "story: via bmad-loop",
            staged_validator=lambda: {rel: accepted_oid},
            committed_validator=validate_commit,
        )

    assert verify.rev_parse_head(project.project) == original_head
    assert git(project.project, "show", "HEAD:src.txt") == "skill commit bytes"


def test_finalize_commit_restores_original_chain_when_head_probe_fails(project, monkeypatch):
    """The squash is not accepted until its HEAD identity is known; a failed
    post-commit probe restores the skill chain and clean index without discarding
    the accepted working-tree bytes staged by the one allowed add pass.

    Ablation: move the post-commit ``rev_parse_head`` above the recovery ``try``;
    the injected fault leaves the squash at HEAD and the accepted bytes staged.
    """
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    path = repo / "src.txt"
    path.write_text("skill commit bytes\n")
    git(repo, "add", "--", "src.txt")
    git(repo, "commit", "-q", "-m", "skill: implementation")
    original_head = verify.rev_parse_head(repo)
    path.write_text("accepted bytes\n")
    marker = repo / "commit-hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf ran > commit-hook-ran\n")
    hook.chmod(0o755)

    real_rev_parse_head = verify.rev_parse_head
    rev_parse_calls = 0

    def fail_second_head_probe(probe_repo):
        nonlocal rev_parse_calls
        rev_parse_calls += 1
        if rev_parse_calls == 2:
            raise RuntimeError("HEAD identity probe failed")
        return real_rev_parse_head(probe_repo)

    real_git = verify._git
    git_calls = []

    def spy_git(git_repo, *args):
        git_calls.append(args)
        return real_git(git_repo, *args)

    monkeypatch.setattr(verify, "rev_parse_head", fail_second_head_probe)
    monkeypatch.setattr(verify, "_git", spy_git)

    with pytest.raises(RuntimeError, match="HEAD identity probe failed"):
        verify.finalize_commit(repo, baseline, "story: via bmad-loop")

    assert rev_parse_calls == 2
    assert verify.rev_parse_head(repo) == original_head
    assert git(repo, "diff", "--cached", "--quiet") == ""
    assert git(repo, "show", "HEAD:src.txt") == "skill commit bytes"
    assert path.read_text() == "accepted bytes\n"
    assert marker.read_text() == "ran"
    assert [args for args in git_calls if args[:1] == ("add",)] == [("add", "-A")]


@pytest.mark.parametrize("raised_restore_fault", [False, True], ids=["nonzero", "raised"])
def test_finalize_commit_reports_head_probe_and_restore_failures(
    project, monkeypatch, raised_restore_fault
):
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "src.txt").write_text("skill commit bytes\n")
    git(repo, "add", "--", "src.txt")
    git(repo, "commit", "-q", "-m", "skill: implementation")
    (repo / "src.txt").write_text("accepted bytes\n")

    real_rev_parse_head = verify.rev_parse_head
    rev_parse_calls = 0

    def fail_second_head_probe(probe_repo):
        nonlocal rev_parse_calls
        rev_parse_calls += 1
        if rev_parse_calls == 2:
            raise RuntimeError("HEAD identity probe failed")
        return real_rev_parse_head(probe_repo)

    real_git = verify._git

    def refuse_mixed_restore(git_repo, *args):
        if args[:2] == ("reset", "--mixed"):
            if raised_restore_fault:
                raise verify.GitTimeoutError("restore timed out")
            return 1, "restore refused"
        return real_git(git_repo, *args)

    monkeypatch.setattr(verify, "rev_parse_head", fail_second_head_probe)
    monkeypatch.setattr(verify, "_git", refuse_mixed_restore)

    with pytest.raises(
        verify.GitError,
        match=(
            r"post-commit finalization failed \(RuntimeError: HEAD identity probe failed\); "
            r"additionally failed to restore HEAD"
        ),
    ) as caught:
        verify.finalize_commit(repo, baseline, "story: via bmad-loop")

    expected_restore_diagnostic = "restore timed out" if raised_restore_fault else "restore refused"
    assert expected_restore_diagnostic in str(caught.value)
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(caught.value.__cause__) == "HEAD identity probe failed"


def test_finalize_commit_no_op_arm_validates_baseline_and_restores_chain_on_index_reset(project):
    """The no-op arm sits INSIDE the validated window: "nothing staged" is read
    off the index after the staged validator returned, so an index reset to
    baseline in between (a concurrent writer) reads as a clean no-op while the
    snapshot says a pending-tracked deliverable was staged. Before the fix
    (#795 review) that returned `None` with HEAD soft-reset to baseline — the
    accepted skill chain orphaned and the caller free to record baseline as the
    commit. Now the committed-tree validator runs against baseline itself,
    refuses, and the original chain AND index are restored; the deliverable is
    still on disk, untracked, for the replay's `add -A`.

    Ablation: drop the validator call from the no-op arm and this reds on
    `pytest.raises` — `finalize_commit` returns None with HEAD at baseline."""
    baseline = verify.rev_parse_head(project.project)
    src = project.project / "src.txt"
    src.write_text("skill commit bytes\n")
    git(project.project, "add", "--", "src.txt")
    git(project.project, "commit", "-q", "-m", "skill: implementation")
    original_head = verify.rev_parse_head(project.project)
    deliverable = project.project / "report.bin"
    deliverable.write_bytes(b"pending-tracked deliverable")
    rel = deliverable.relative_to(project.repo_root).as_posix()
    accepted_oid = verify.git_normalized_blob_oid(project.repo_root, rel, deliverable)
    validated = []

    def snapshot_then_concurrent_reset():
        snapshot = verify.staged_blob_oids(project.repo_root, (rel,))
        git(project.project, "read-tree", baseline)  # the concurrent writer
        return snapshot

    def validate_commit(revision, staged_snapshot):
        validated.append(revision)
        if verify.revision_blob_oids(project.repo_root, revision, (rel,)) != staged_snapshot:
            raise RuntimeError("committed deliverable drift")

    with pytest.raises(RuntimeError, match="committed deliverable drift"):
        verify.finalize_commit(
            project.project,
            baseline,
            "story: via bmad-loop",
            staged_validator=snapshot_then_concurrent_reset,
            committed_validator=validate_commit,
        )

    assert validated == [baseline]  # validated against the tree "nothing" would leave
    assert verify.rev_parse_head(project.project) == original_head
    assert git(project.project, "show", "HEAD:src.txt") == "skill commit bytes"
    assert deliverable.read_bytes() == b"pending-tracked deliverable"
    assert (
        verify.staged_blob_oids(project.repo_root, (rel,)) == {}
    )  # index restored: untracked again
    assert accepted_oid not in git(project.project, "ls-files", "-s")


def test_finalize_commit_no_op_arm_returns_none_when_the_snapshot_is_already_in_baseline(project):
    """The honest no-op: the deliverable's accepted bytes are in baseline already
    and nothing else changed, so the validator agrees with baseline and the
    pre-existing `None` contract stands — HEAD at baseline, no commit."""
    deliverable = project.project / "report.bin"
    deliverable.write_bytes(b"already landed")
    git(project.project, "add", "--", "report.bin")
    git(project.project, "commit", "-q", "-m", "baseline carries the deliverable")
    baseline = verify.rev_parse_head(project.project)
    rel = deliverable.relative_to(project.repo_root).as_posix()
    validated = []

    def validate_commit(revision, staged_snapshot):
        validated.append(revision)
        if verify.revision_blob_oids(project.repo_root, revision, (rel,)) != staged_snapshot:
            raise RuntimeError("committed deliverable drift")

    sha = verify.finalize_commit(
        project.project,
        baseline,
        "story: via bmad-loop",
        staged_validator=lambda: verify.staged_blob_oids(project.repo_root, (rel,)),
        committed_validator=validate_commit,
    )

    assert sha is None
    assert validated == [baseline]
    assert verify.rev_parse_head(project.project) == baseline


def test_staged_blob_oid_requires_an_exact_literal_stage_zero_blob(project):
    literal = project.project / "artifact[1].txt"
    neighbour = project.project / "artifact1.txt"
    literal.write_text("literal\n")
    neighbour.write_text("neighbour\n")
    git(project.project, "add", "-A")
    rel = literal.relative_to(project.repo_root).as_posix()

    assert verify.staged_blob_oid(project.repo_root, rel) == verify.git_normalized_blob_oid(
        project.repo_root, rel, literal
    )
    git(project.project, "reset", "-q", "HEAD", "--", rel)
    with pytest.raises(verify.GitError, match="no exact unambiguous entry"):
        verify.staged_blob_oid(project.repo_root, rel)


@pytest.mark.parametrize(
    "records",
    [
        b"",
        b"malformed\tartifact.txt\0",
        b"100644 0000000000000000000000000000000000000000 0\tother.txt\0",
        (
            b"100644 0000000000000000000000000000000000000000 1\tartifact.txt\0"
            b"100644 0000000000000000000000000000000000000000 2\tartifact.txt\0"
        ),
    ],
    ids=["missing", "malformed", "wrong-path", "unmerged"],
)
def test_staged_blob_oid_fails_closed_on_inexact_index_evidence(project, monkeypatch, records):
    def index_evidence(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 0, stdout=records, stderr=b"")

    monkeypatch.setattr(verify, "git_bytes", index_evidence)

    with pytest.raises(verify.GitError) as raised:
        verify.staged_blob_oid(project.repo_root, "artifact.txt")

    assert "0000000000000000000000000000000000000000" not in str(raised.value)


def test_staged_blob_oid_refuses_gitlinks_without_exposing_the_oid(project, monkeypatch):
    oid = b"0000000000000000000000000000000000000000"

    def gitlink_index(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            [], 0, stdout=b"160000 " + oid + b" 0\tartifact.txt\0", stderr=b""
        )

    monkeypatch.setattr(verify, "git_bytes", gitlink_index)

    with pytest.raises(verify.GitError, match="not a regular") as raised:
        verify.staged_blob_oid(project.repo_root, "artifact.txt")

    assert oid.decode() not in str(raised.value)


def test_staged_blob_oid_fails_closed_when_git_refuses_the_probe(project, monkeypatch):
    secret = b"deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    monkeypatch.setattr(
        verify,
        "git_bytes",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, stdout=b"", stderr=secret),
    )

    with pytest.raises(verify.GitError, match="blob probe failed") as raised:
        verify.staged_blob_oid(project.repo_root, "artifact.txt")

    assert secret.decode() not in str(raised.value)


def test_staged_blob_oid_does_not_turn_executable_mode_into_content_policy(project):
    path = project.project / "src.txt"
    path.write_text("accepted bytes\n")
    rel = path.relative_to(project.repo_root).as_posix()
    git(project.project, "add", "--", rel)
    accepted = verify.staged_blob_oid(project.repo_root, rel)

    git(project.project, "update-index", "--chmod=+x", "--", rel)

    assert verify.staged_blob_oid(project.repo_root, rel) == accepted


def test_finalize_commit_rerun_is_content_idempotent(project):
    """The #115 resume re-drive may run finalize_commit on a post-squash tree
    (the first finalize completed just before a host death). The re-run must
    converge on exactly ONE commit above baseline with an identical tree —
    never stack a second squash or raise. (No sha1 != sha2 assertion: same
    tree/parent/message within one second re-mints the same sha.)"""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("dev work\n")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "skill: implement")

    sha1 = verify.finalize_commit(project.project, baseline, "story 1-1-a: via bmad-loop")
    sha2 = verify.finalize_commit(project.project, baseline, "story 1-1-a: via bmad-loop")

    assert sha1 is not None and sha2 is not None
    tree1 = git(project.project, "rev-parse", f"{sha1}^{{tree}}")
    tree2 = git(project.project, "rev-parse", f"{sha2}^{{tree}}")
    assert tree1 == tree2
    assert verify.worktree_clean(project.project)
    log = git(project.project, "log", "--format=%s", f"{baseline}..HEAD")
    assert log.splitlines() == ["story 1-1-a: via bmad-loop"]


def test_commit_paths_commits_only_listed(project):
    base = verify.rev_parse_head(project.project)
    (project.project / "src.txt").write_text("ledger-ish edit\n")  # the "tracked" target
    (project.project / "other.txt").write_text("unrelated work\n")  # must be left alone

    sha = verify.commit_paths(project.project, "chore: targeted", [project.project / "src.txt"])
    assert sha is not None and sha != base
    # only src.txt landed in the commit; other.txt is still uncommitted
    status = git(project.project, "status", "--porcelain")
    assert "other.txt" in status
    assert "src.txt" not in status


def test_commit_paths_repo_resolution_failure_precedes_staging(project, monkeypatch):
    """An uncertain repository root is a typed exact-write failure before any
    candidate can be staged; it is never converted into an empty successful commit.

    Ablation target: remove the repo-root translation guard and this test fails on
    the raw OSError instead of `GitError`; replace it with a lexical/empty fallback
    and the no-staging/no-success assertions fail.
    """
    repo = project.project
    target = repo / "src.txt"
    target.write_text("exact write\n")
    refuse_to_resolve(monkeypatch, repo)
    git_calls: list[tuple[str, ...]] = []
    real_git = verify._git

    def spy_git(r, *args):
        git_calls.append(args)
        return real_git(r, *args)

    monkeypatch.setattr(verify, "_git", spy_git)

    with pytest.raises(verify.GitError, match="repository root for exact commit") as caught:
        verify.commit_paths(repo, "chore: exact", [target])

    assert isinstance(caught.value.__cause__, OSError)
    assert not any(args[:1] == ("add",) for args in git_calls)
    assert target.read_text() == "exact write\n"


def test_commit_paths_omits_only_an_uncertain_candidate(project, monkeypatch):
    """Per-path uncertainty drops that candidate while a healthy sibling retains
    its input order and is the only path staged and committed.

    Ablation target: narrow the candidate guard back to `ValueError` and this test
    fails on the injected OSError before the healthy sibling can be committed.
    """
    repo = project.project
    uncertain = repo / "src.txt"
    uncertain.write_text("operator edit\n")
    healthy = repo / "healthy.txt"
    healthy.write_text("commit me\n")
    refuse_to_resolve(monkeypatch, uncertain)

    sha = verify.commit_paths(repo, "chore: healthy only", [uncertain, healthy])

    assert sha is not None
    assert git(repo, "show", "--format=", "--name-only", sha).splitlines() == ["healthy.txt"]
    status = git(repo, "status", "--porcelain")
    assert "src.txt" in status  # uncertain path stayed uncommitted
    assert "healthy.txt" not in status


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_commit_paths_raises_when_no_operand_survives_resolution(project, monkeypatch, error_type):
    """A sole uncertain candidate is a typed exact-write failure, not a no-op.

    The harvested-deferral carry clears its durable commit-pending latch after a
    successful return, so returning ``None`` here would permanently suppress the
    retry even though the ledger could still be dirty. Ablation target: remove
    the no-operands resolution guard and both rows return ``None`` instead of
    raising before staging.
    """
    repo = project.project
    uncertain = repo / "src.txt"
    uncertain.write_text("uncommitted exact write\n")
    _refuse_resolution_as(monkeypatch, uncertain, error_type)
    git_calls: list[tuple[str, ...]] = []
    real_git = verify._git

    def spy_git(r, *args):
        git_calls.append(args)
        return real_git(r, *args)

    monkeypatch.setattr(verify, "_git", spy_git)

    with pytest.raises(verify.GitError, match="no exact commit operand remains") as caught:
        verify.commit_paths(repo, "chore: exact", [uncertain])

    assert isinstance(caught.value.__cause__, error_type)
    assert not any(args[:1] == ("add",) for args in git_calls)
    assert uncertain.read_text() == "uncommitted exact write\n"


# ------------------------------------------- unpublishable_target (DW-199/203/205, DW-209/213)

_UNDECODABLE_LEDGER = b"# Deferred Work\n\n### DW-1: bad \xff byte\n\nstatus: open\n"


def test_unpublishable_target_refuses_an_absent_ledger(project):
    """The `target-absent` half of the ledger family: `read_for_write` answers `None`
    for a file that is not there, and that is the whole probe.

    This is the shape the guard exists for — `verify.commit_paths` deliberately
    keeps a missing-but-TRACKED path as a DELETION to stage, so an absent ledger
    reaching git publishes its own removal.

    Ablation: return `None` unconditionally from the ledger arm and this reds."""
    write_ledger(project, {"DW-1": "open"})
    ledger = project.deferred_work
    ledger.unlink()

    assert verify.unpublishable_target(ledger, "ledger") == ("target-absent", None)


@pytest.mark.parametrize(
    "fault,cause,fragment",
    [
        ("undecodable", "target-undecodable", "not valid UTF-8"),
        ("stat-refused", "target-unreadable", "Permission denied"),
    ],
)
def test_unpublishable_target_splits_the_durable_decode_fault_from_the_transient_os_fault(
    project, monkeypatch, fault, cause, fragment
):
    """The DW-237 split, graded on the guard itself: the ledger
    leg's two faults are two CAUSES, not one. Invalid UTF-8 is a DURABLE content
    shape — a replay re-reads the same bytes and refuses them identically — and
    returns `target-undecodable`; a `stat` the OS REFUSED is a TRANSIENT host answer
    the next pass may not see, and returns `target-unreadable`. The split is drawn
    here rather than at a call site because `Engine._carry_harvested_deferrals`, the
    one publisher with a durable commit latch, refuses the first and retries the
    second — and before the split both arrived as `target-unreadable`, so the
    undecodable ledger fell through to git, which accepts any bytes, and reached HEAD.
    The `stat-refused` row is the DW-221 arm: a refused metadata probe used to answer
    `None` on Python 3.14 and was refused `target-absent`, a present file reported as
    gone; drop the `OSError` arm and its `PermissionError` escapes the guard.

    Ablation: collapse the two `except` arms back into
    `except (deferredwork.LedgerReadError, OSError)` returning `target-unreadable`
    and the undecodable row reds on its cause; drop the `deferredwork.LedgerReadError`
    arm and that row raises instead of answering."""
    write_ledger(project, {"DW-1": "open"})
    if fault == "undecodable":
        project.deferred_work.write_bytes(_UNDECODABLE_LEDGER)
    else:
        fault_metadata_probe(monkeypatch, project.deferred_work, "stat")

    got_cause, error = verify.unpublishable_target(project.deferred_work, "ledger")

    assert got_cause == cause
    assert fragment in error


def test_unpublishable_target_folds_a_ledger_oserror_into_the_refusal(project, monkeypatch):
    """The arm that has to be said out loud: `read_for_write`'s contract lets
    `OSError` PROPAGATE, and here it deliberately does not. Both callers are
    best-effort bookkeeping whose degrade discipline exists so a publication fault
    never aborts the work that wrote the file, so an unreadable target is refused
    `target-unreadable` rather than escaping into a caller with no handler for it —
    its OWN cause, kept apart from the decode fault's `target-undecodable` since the
    DW-237 resolution.

    Ablation: drop the `OSError` arm and this reds with the `PermissionError`
    escaping instead of the tuple coming back."""
    write_ledger(project, {"DW-1": "open"})
    fault_read_text(monkeypatch, project.deferred_work)

    cause, error = verify.unpublishable_target(project.deferred_work, "ledger")

    assert cause == "target-unreadable"
    assert "Permission denied" in error


def test_unpublishable_target_refuses_a_ledger_replaced_by_a_directory(project):
    """DW-238: ONE on-disk shape, ONE cause, across both families. A directory
    standing at the ledger's own name is present and the wrong TYPE — exactly what
    the store arm has reported `target-not-a-file` since DW-211/228 — but the
    ledger arm collapsed the reader's `None` into `target-absent` and named an
    operator repair (restore the file) that does not fit a directory sitting right
    there.

    The reader answers `None` for this non-regular path, as it also does for
    absence. A refused metadata probe instead raises out of `read_for_write`
    and folds to `target-unreadable`.

    Ablation: restore the ledger arm's single `return ("target-absent", None)` and
    this reds with the directory reported as an absence."""
    write_ledger(project, {"DW-1": "open"})
    ledger = project.deferred_work
    ledger.unlink()
    ledger.mkdir()
    (ledger / "swept-in.txt").write_text("a descendant `git add` would stage\n")

    assert verify.unpublishable_target(ledger, "ledger") == ("target-not-a-file", None)


@pytest.mark.parametrize("failure", [PermissionError, FileNotFoundError, NotADirectoryError])
def test_unpublishable_target_classifies_second_ledger_probe_independently(
    project, monkeypatch, failure
):
    """A successful first stat cannot guarantee the second probe is readable.

    Simulate 3.14's suppressing exists() independently of the host runtime.
    Ablation: restore the exists() discriminator; the refusal case reports absence.
    """
    ledger = project.deferred_work
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.mkdir()
    real_stat = Path.stat
    real_exists = Path.exists
    calls = 0
    fault = failure("metadata changed between probes")

    def changing_stat(self, *args, **kwargs):
        nonlocal calls
        if self == ledger:
            calls += 1
            if calls > 1:
                raise fault
        return real_stat(self, *args, **kwargs)

    def suppressing_exists(self, *args, **kwargs):
        if self == ledger:
            try:
                self.stat()
            except OSError:
                return False
            return True
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", changing_stat)
    monkeypatch.setattr(Path, "exists", suppressing_exists)
    expected = (
        ("target-unreadable", str(fault)) if failure is PermissionError else ("target-absent", None)
    )
    assert verify.unpublishable_target(ledger, "ledger") == expected
    assert calls == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFOs")
def test_unpublishable_target_refuses_a_ledger_replaced_by_a_fifo(project, monkeypatch):
    """The second of the three shapes DW-238's token actually covers (directory,
    FIFO, socket), and the one that is not merely a variation: a FIFO is what makes
    `S_ISREG` load-bearing rather than decorative in the reader below this guard —
    `read_text` on it would BLOCK forever rather than raise, wedging the publisher.
    It is present and the wrong type, so it reports the wrong-type cause.

    Ablation: restore the ledger arm's single `return ("target-absent", None)` and
    this reds with the FIFO reported as an absence."""
    write_ledger(project, {"DW-1": "open"})
    ledger = project.deferred_work
    ledger.unlink()
    os.mkfifo(ledger)

    real_read = Path.read_text

    def refuse_fifo_read(self, *args, **kwargs):
        if self == ledger:
            pytest.fail("publisher attempted to read a FIFO")
        return real_read(self, *args, **kwargs)

    # Make a missing regular-file guard fail immediately instead of hanging.
    monkeypatch.setattr(Path, "read_text", refuse_fifo_read)
    assert verify.unpublishable_target(ledger, "ledger") == ("target-not-a-file", None)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_unpublishable_target_refuses_a_ledger_symlink_loop_as_unreadable(project):
    """The shape where the two families deliberately DISAGREE, graded so the
    disagreement is a recorded fact rather than an accident. ELOOP used to be
    absence for the ledger (errno 40 is in `pathlib`'s ignored tuple, so
    `is_file()` answered False), and DW-221 made it a refusal — so this arm reports
    `target-unreadable`, naming the errno, where it once said `target-absent`.

    The identical link at the STORE's name still publishes, through the store
    leg's `S_ISLNK` arm (the old `is_symlink()` disjunct, since DW-257 answered
    from one `lstat`) that exists to preserve the 3.13+ loop's link entry — see
    `test_unpublishable_target_publishes_a_store_symlink_loop`. That is not an
    oversight DW-238 left behind: DW-238 unified the present-but-wrong-TYPE
    shapes, and this one is not one of them.

    Ablation: restore `if not path.is_file(): return None` in
    `deferredwork.read_for_write` and this reds with `target-absent` — the guard
    reports a path that is right there as gone."""
    write_ledger(project, {"DW-1": "open"})
    ledger = project.deferred_work
    ledger.unlink()
    other = project.project / "ledger-loop"
    ledger.symlink_to(other)
    other.symlink_to(ledger)

    cause, error = verify.unpublishable_target(ledger, "ledger")

    assert cause == "target-unreadable"
    assert "Too many levels of symbolic links" in error


@pytest.mark.parametrize("shape", ["enoent", "enotdir-parent"])
def test_unpublishable_target_refuses_an_absent_store(project, shape):
    """The store family's absence arm: `lstat` raised `FileNotFoundError`, or
    `NotADirectoryError` for a regular file standing where `.bmad-loop/` should
    be — the two errno shapes the leg absorbs as absence (DW-257), through the
    same `deferredwork.probe_absence` the reader asks (DW-268; the winerror and
    NUL shapes it also absorbs are
    `test_unpublishable_target_absorbs_pathlibs_ignored_store_probe_faults`).

    Ablation: return `None` unconditionally from the store arm and both rows red;
    drop `NotADirectoryError` from `probe_absence` and `enotdir-parent` reds
    with `target-unreadable`."""
    store = project.project / ".bmad-loop" / "decisions.json"
    if shape == "enoent":
        store.parent.mkdir(parents=True, exist_ok=True)
    else:
        store.parent.write_text("a regular file where a directory is expected\n")

    assert verify.unpublishable_target(store, "store") == ("target-absent", None)


def test_unpublishable_target_publishes_a_present_store_that_is_not_decodable(project):
    """NO CONTENT POLICY for the store — DW-211/228 tightened the store leg to a
    TYPE test, not a bytes test — and that boundary is exactly why the family is
    DECLARED by the caller rather than derived from the path: the store's writer
    emits valid UTF-8 JSON, so bytes that will not decode represent a replacement
    after that write, and publication deliberately preserves the existing
    content policy rather than newly refusing them.

    Ablation: route the store family through the ledger validator and this reds
    with `target-unreadable` where `None` is expected."""
    store = project.project / ".bmad-loop" / "decisions.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_bytes(b'{"DW-1": "\xff"}')  # present, and not UTF-8

    assert verify.unpublishable_target(store, "store") is None


def test_unpublishable_target_refuses_a_store_replaced_by_a_directory(project):
    """DW-211/228: a DIRECTORY at the store's own name is present, so the old
    existence-only probe published it — and `commit_paths` hands the literal
    pathspec to `git add`, which stages a directory's descendants RECURSIVELY. The
    wrong TYPE is neither absent nor unreadable, so it gets its own token and names
    its own operator repair.

    Ablation: widen the store leg's publish test from `S_ISREG or S_ISLNK` to
    "anything `lstat` reports", or drop the `target-not-a-file` arm entirely, and
    this reds — the directory publishes, or is misreported as an absence."""
    store = project.project / ".bmad-loop" / "decisions.json"
    store.mkdir(parents=True)
    (store / "swept-in.txt").write_text("a descendant `git add` would stage\n")

    assert verify.unpublishable_target(store, "store") == ("target-not-a-file", None)


def test_unpublishable_target_refuses_a_store_symlinked_to_a_directory(project):
    """The same refusal reached the other way — and the row that pins WHICH path the
    type test is taken on. Callers hand this guard the RESOLVED target (DW-188), and
    a link to a directory resolves to that directory: `lstat` reports a directory,
    neither `S_ISREG` nor `S_ISLNK`, so it lands on `target-not-a-file`. `git add`
    on the operand would otherwise stage that directory's descendants exactly as a
    directory in place of the store does.

    The second half is the property that keeps the tightening from over-refusing:
    a store symlinked to a regular file publishes whether the guard sees the link
    (the `S_ISLNK` arm) or its resolved target (the `S_ISREG` arm).

    Ablation: widen the publish test to "anything `lstat` reports" and the
    resolved directory publishes again; drop the `S_ISLNK` arm and the
    link-to-a-regular-file half still passes on its resolved read while the
    unresolved read and the 3.13+ loop row red — the two arms answer different
    questions."""
    root = project.project / ".bmad-loop"
    root.mkdir(parents=True, exist_ok=True)
    elsewhere = root / "operator-chosen-dir"
    elsewhere.mkdir()
    (elsewhere / "swept-in.txt").write_text("a descendant `git add` would stage\n")
    store = root / "decisions.json"
    try:
        store.symlink_to(elsewhere)
    except OSError as exc:  # pragma: no cover - win32 without developer mode
        pytest.skip(f"symlinks unavailable on this host: {exc}")
    # premise: the lexical path really is a link, and the RESOLVE is what the
    # publishers hand over — it lands on the directory itself
    assert store.is_symlink()
    resolved = store.resolve()
    assert resolved == elsewhere.resolve() and resolved.is_dir()

    assert verify.unpublishable_target(resolved, "store") == ("target-not-a-file", None)

    # ...while a link to a REGULAR file publishes, seen either way
    regular = root / "operator-chosen-file.json"
    regular.write_text("{}", encoding="utf-8")
    store.unlink()
    store.symlink_to(regular)
    assert verify.unpublishable_target(store, "store") is None  # the `S_ISLNK` arm
    assert verify.unpublishable_target(store.resolve(), "store") is None  # `S_ISREG`


def test_unpublishable_target_publishes_a_store_symlink_loop(project):
    """The one entry the old `is_symlink()` disjunct bought, kept by DW-257's
    `S_ISLNK` arm: on Python 3.13+ a symlink LOOP at the store's name resolves to
    the link ITSELF, and `lstat` — declining to follow the last component —
    reports a link where `stat` would raise `ELOOP`. The store leg publishes it,
    where its own ledger leg (`test_unpublishable_target_refuses_a_ledger_symlink_loop_as_unreadable`)
    refuses the same shape `target-unreadable`; the families deliberately still
    disagree here, and this row is what makes that a recorded fact.

    Python 3.11–3.12 raise out of `resolve()` itself, which each caller handles
    before this guard runs — so the row hands the guard the UNRESOLVED link, the
    shape 3.13+'s resolve hands over, and asks nothing of `resolve()`.

    Ablation: drop the `S_ISLNK` arm (publish on `S_ISREG` alone) and this reds
    with `target-not-a-file`; probe with `stat()` instead of `lstat()` and it
    reds with `target-unreadable` naming ELOOP."""
    root = project.project / ".bmad-loop"
    root.mkdir(parents=True, exist_ok=True)
    store = root / "decisions.json"
    other = root / "store-loop"
    try:
        store.symlink_to(other)
        other.symlink_to(store)
    except OSError as exc:  # pragma: no cover - win32 without developer mode
        pytest.skip(f"symlinks unavailable on this host: {exc}")

    assert verify.unpublishable_target(store, "store") is None


@pytest.mark.parametrize("kind", ["file", "dir"])
def test_unpublishable_target_folds_a_store_metadata_fault_into_the_refusal(
    project, monkeypatch, kind
):
    """DW-227: the store probe can FAIL rather than answer. On Python 3.11–3.13
    the `Path.exists()`/`is_file()`/`is_symlink()` probes this leg used until
    DW-257 absorbed only the `ENOENT`/`ENOTDIR`/`ELOOP` class of errnos and RAISED
    the rest, so an `EACCES` arriving after a successful write escaped this
    best-effort guard — aborting `bmad-loop decisions`' walk or undercounting a
    TUI answer. The fault is INJECTED on `lstat`, the one probe the leg takes now,
    which reports the refusal on every interpreter rather than only where the old
    probes raised it on their own.

    ONE probe, so `kind` does not grade separate entry paths into the guard the
    way the pre-DW-257 per-probe rows did; it pins that the fold is taken BEFORE
    the type test, so a present regular file and a present directory fold the same
    way when neither can be examined.

    Ablation: delete the store leg's `except OSError` and both rows red with the
    `PermissionError` escaping instead of the tuple coming back."""
    store = project.project / ".bmad-loop" / "decisions.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    if kind == "file":
        store.write_text("{}", encoding="utf-8")
    else:
        store.mkdir()
    fault_metadata_probe(monkeypatch, store, "lstat")

    cause, error = verify.unpublishable_target(store, "store")

    assert cause == "target-unreadable"
    assert "Permission denied" in error


def test_unpublishable_target_folds_a_refused_store_metadata_probe_on_every_interpreter(
    project, monkeypatch
):
    """DW-257. The store leg asked `is_file() or is_symlink()`, then `exists()`,
    and Python 3.14 suppresses every OS error inside all three, so a refused
    store degraded to `target-absent` there — a present file reported as gone,
    where this guard's own ledger leg says `target-unreadable` for the same
    refusal (DW-221). The leg answers from one `lstat()` now, which reports the
    refusal on every interpreter, and DW-227's fold catches it everywhere.

    The 3.14 CONTRACT is simulated rather than the 3.14 interpreter: the three
    convenience probes are pinned to answer False for the store — what 3.14 does
    with a refusal — while `lstat` carries it. That is what makes the ablation
    real on the 3.13 dev interpreter and not merely on one CI leg.

    Ablation: restore the old `if target.is_file() or target.is_symlink(): return
    None` / `if target.exists(): return ("target-not-a-file", None)` shape and
    this reds with `target-absent`."""
    store = project.project / ".bmad-loop" / "decisions.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{}", encoding="utf-8")
    for probe in ("is_file", "is_symlink", "exists"):
        real = getattr(Path, probe)
        monkeypatch.setattr(
            Path,
            probe,
            lambda self, *a, _real=real, **kw: False if self == store else _real(self, *a, **kw),
        )
    fault_metadata_probe(monkeypatch, store, "lstat")

    cause, error = verify.unpublishable_target(store, "store")

    assert cause == "target-unreadable"
    assert error is not None and "Permission denied" in error


ABSORBED_PROBE_FAULTS = ["winerror-21", "winerror-123", "winerror-1921", "nul-path"]
"""The four probe-fault shapes `deferredwork.probe_absence` absorbs beyond
`ENOENT`/`ENOTDIR` (DW-256/DW-268) — pathlib's `_IGNORED_WINERRORS` and the
`ValueError` a non-encodable path raises; the twin of the table in
`tests/test_deferredwork.py`."""


def _absorb_probe_fault(monkeypatch, target: Path, shape: str, probe: str) -> Path:
    """Install shape `shape` at `target`'s `probe` and return the path to hand the
    guard. Winerrors are simulated the `tests/test_install.py` way — an
    `OSError(errno.EIO)` with `.winerror` set, for this path only, on every
    platform; `nul-path` swaps the target for a sibling with a REAL embedded NUL,
    which the probe refuses with `ValueError` everywhere, so nothing is patched."""
    if shape == "nul-path":
        return Path(str(target.parent) + "/bad\0" + target.name)
    fault = OSError(errno.EIO, "metadata refused", str(target))
    fault.winerror = int(shape.removeprefix("winerror-"))
    real = getattr(Path, probe)

    def faulting(self, *a, **kw):
        if self == target:
            raise fault
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, probe, faulting)
    return target


@pytest.mark.parametrize("shape", ABSORBED_PROBE_FAULTS)
def test_unpublishable_target_absorbs_pathlibs_ignored_store_probe_faults(
    project, monkeypatch, shape
):
    """DW-268 at the store leg. DW-257's one `lstat()` kept only
    `FileNotFoundError`/`NotADirectoryError` as absence, but the
    `is_file()`/`is_symlink()`/`exists()` probes it replaced had also absorbed
    pathlib's `_IGNORED_WINERRORS` (21/123/1921) and the `ValueError` a
    non-encodable path raises — so a store on a disconnected mapped drive folded
    to `target-unreadable` where the old probes said absent, and a NUL in the
    store path ESCAPED as a `ValueError` past every caller's `except OSError`.
    The leg asks `deferredwork.probe_absence` now, the same classification the
    ledger's reader makes, so all four shapes are `target-absent`; `EACCES` is
    still `target-unreadable`
    (`test_unpublishable_target_folds_a_refused_store_metadata_probe_on_every_interpreter`).

    Ablation: restore `except (FileNotFoundError, NotADirectoryError)` (with the
    `except OSError` fold below it) at the store leg and the winerror rows red
    with `target-unreadable`, the `nul-path` row with `ValueError` escaping."""
    store = project.project / ".bmad-loop" / "decisions.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{}", encoding="utf-8")
    target = _absorb_probe_fault(monkeypatch, store, shape, "lstat")

    assert verify.unpublishable_target(target, "store") == ("target-absent", None)


@pytest.mark.parametrize("shape", ABSORBED_PROBE_FAULTS)
def test_unpublishable_target_absorbs_pathlibs_ignored_ledger_probe_faults(
    project, monkeypatch, shape
):
    """DW-256/DW-268 at the ledger leg. The reader answers `None` for these four
    shapes now (`test_read_for_write_absorbs_pathlibs_ignored_probe_faults`), and
    the leg's `stat()` re-probe — which discriminates `target-absent` from
    `target-not-a-file` — asks the SAME `probe_absence`, so the answer is
    `target-absent`, inherited, and never an escaping `ValueError`: the enclosing
    `except OSError` would not catch one, and this is a best-effort publisher.

    Ablation: restore `except (FileNotFoundError, NotADirectoryError)` at the
    re-probe alone and the winerror rows red with `target-unreadable` (the
    re-raised `OSError` lands in the fold), the `nul-path` row with `ValueError`
    escaping; restore it at `read_for_write` instead and every row reds the
    same way one step earlier."""
    write_ledger(project, {"DW-1": "open"})
    target = _absorb_probe_fault(monkeypatch, project.deferred_work, shape, "stat")

    assert verify.unpublishable_target(target, "ledger") == ("target-absent", None)


@pytest.mark.parametrize("staged", [False, True])
def test_commit_paths_omits_a_candidate_whose_presence_probe_faults(project, monkeypatch, staged):
    """DW-227 at the other probe site: `commit_paths`' own presence check can raise,
    and that fault takes the SAME per-candidate uncertainty path a failed `resolve()`
    takes — omit this candidate, commit the healthy sibling, never escape as a bare
    `OSError` into a publisher with no handler for it.

    ONE probe, where this was parametrized over `exists`/`is_symlink` until DW-239:
    both suppress every OS error on Python 3.14, so the fault this row grades could
    not arrive there at all and the candidate was silently ruled MISSING. `lstat`
    suppresses nothing on any interpreter, so the row now grades the same handler on
    every version of the matrix rather than only the older half.

    Ablation: remove the `try/except OSError` around the presence probe and this
    reds with the `PermissionError` escaping before the healthy sibling commits."""
    repo = project.project.resolve()
    faulted = repo / "src.txt"
    faulted.write_text("operator edit\n")
    if staged:
        git(repo, "add", "--", "src.txt")
        staged_blob = git(repo, "show", ":src.txt")
    healthy = repo / "healthy.txt"
    healthy.write_text("commit me\n")
    fault_metadata_probe(monkeypatch, faulted, "lstat")

    sha = verify.commit_paths(repo, "chore: healthy only", [faulted, healthy])

    assert sha is not None
    assert git(repo, "show", "--format=", "--name-only", sha).splitlines() == ["healthy.txt"]
    status = git(repo, "status", "--porcelain")
    assert "src.txt" in status  # the faulted path stayed uncommitted
    assert "healthy.txt" not in status
    if staged:
        assert git(repo, "show", ":src.txt") == staged_blob


def test_commit_paths_raises_when_the_only_candidates_presence_probe_faults(project, monkeypatch):
    """The no-survivor half of the same contract: a sole faulted candidate is a typed
    exact-write failure, not a successful no-op — the harvested-deferral carry clears
    its durable commit-pending latch on a clean return, so `None` here would suppress
    the retry forever. The `OSError` rides as `__cause__`, and no `git add` runs.

    On `lstat` for the reason its sibling row above states (DW-239).

    Ablation: record no fault for a faulted presence probe (leave the uncertainty
    slot untouched) and this returns `None` instead of raising."""
    repo = project.project.resolve()
    faulted = repo / "src.txt"
    faulted.write_text("uncommitted exact write\n")
    fault_metadata_probe(monkeypatch, faulted, "lstat")
    git_calls: list[tuple[str, ...]] = []
    real_git = verify._git

    def spy_git(r, *args):
        git_calls.append(args)
        return real_git(r, *args)

    monkeypatch.setattr(verify, "_git", spy_git)

    with pytest.raises(verify.GitError, match="no exact commit operand remains") as caught:
        verify.commit_paths(repo, "chore: exact", [faulted])

    assert isinstance(caught.value.__cause__, PermissionError)
    assert not any(args[:1] == ("add",) for args in git_calls)
    assert faulted.read_text() == "uncommitted exact write\n"


def test_commit_paths_treats_a_symlink_to_nothing_as_present(project):
    """Half of what the `lstat` probe must PRESERVE (DW-239): a directory entry that
    is a symlink to nothing is still PRESENT — never offered to `ls-files` as a
    possible deletion, and staged as the link entry it is. `exists() or is_symlink()`
    answered True for it on the SECOND disjunct alone, and `lstat` answers the same
    way because it does not follow the last component.

    The entry has to be a symlink LOOP rather than a plainly dangling link, and that
    is not a contrivance — it is the only shape that reaches the probe as a link at
    all. `commit_paths` resolves every operand first, and non-strict `Path.resolve`
    collapses a dangling link to the plain non-existent path it points at (which then
    correctly reads MISSING, identically under either probe); a LOOP is the fixed
    point that survives the resolve as itself, which is exactly the case
    `verify.unpublishable_target`'s RESOLVED-argument paragraph says the store
    leg's `S_ISLNK` arm (once an `is_symlink()` disjunct) is there to buy. Gated
    on 3.13 for the same reason its
    sibling row above is: older `Path.resolve` raises on the loop instead.

    Ablation: swap the probe for a bare `candidate.exists()` and this reds — the link
    is ruled missing, `ls-files` reports it untracked, the operand is dropped, and
    `commit_paths` returns `None` with the link uncommitted."""
    if sys.version_info < (3, 13):
        pytest.skip("Path.resolve raises on a symlink loop before 3.13")
    repo = project.project.resolve()
    loop = repo / "loop.txt"
    try:
        loop.symlink_to("loop.txt")
    except OSError as exc:  # pragma: no cover - win32 without developer mode
        pytest.skip(f"symlinks unavailable on this host: {exc}")
    assert loop.resolve() == loop  # premise: the resolve keeps it a link
    raw_calls: list[tuple[str, ...]] = []
    real_git_raw = verify._git_raw

    with pytest.MonkeyPatch.context() as mp:

        def spy_raw(r, *args):
            raw_calls.append(args)
            return real_git_raw(r, *args)

        mp.setattr(verify, "_git_raw", spy_raw)
        sha = verify.commit_paths(repo, "chore: link", [loop])

    assert sha is not None
    assert git(repo, "show", "--format=", "--name-only", sha).splitlines() == ["loop.txt"]
    # PRESENT, so the deletion probe was never asked about it
    assert not any(args[:1] == ("ls-files",) for args in raw_calls)
    # ...and it rode in as a link, not as a deletion
    assert git(repo, "show", "--format=", "--name-status", sha).split()[0] == "A"
    assert git(repo, "show", f"{sha}:loop.txt") == "loop.txt"
    assert verify.worktree_clean(repo)


def test_commit_paths_still_stages_an_absent_but_tracked_operands_deletion(project):
    """The other half of the preserved semantics: `ENOENT` out of `lstat` is the same
    MISSING the old pair answered False for, so a tracked-but-removed operand still
    takes the missing-but-tracked arm and its DELETION rides the commit. That is the
    contract `cli.confirm` depends on for the park record it unlinks (#356).

    Ablation: fold `FileNotFoundError` into the uncertainty `except OSError` and this
    reds — the operand is omitted, nothing survives, and a `GitError` replaces the
    deletion commit."""
    repo = project.project.resolve()
    doomed = repo / "doomed.txt"
    doomed.write_text("tracked\n")
    git(repo, "add", "--", "doomed.txt")
    git(repo, "commit", "-q", "-m", "track it")
    doomed.unlink()

    sha = verify.commit_paths(repo, "chore: delete", [doomed])

    assert sha is not None
    assert git(repo, "show", "--format=", "--name-only", sha).splitlines() == ["doomed.txt"]
    assert git(repo, "show", "--format=", "--name-status", sha).split()[0] == "D"
    assert verify.worktree_clean(repo)


def test_unpublishable_target_reads_a_present_empty_ledger_as_publishable(project):
    """An empty ledger is present, readable bookkeeping and stays publishable — the
    absence probe is `is None`, not falsiness.

    Ablation: change the ledger arm's `is None` to a falsiness check and this
    reds: empty text would be refused as absent."""
    write_ledger(project, {"DW-1": "open"})
    project.deferred_work.write_text("", encoding="utf-8")

    assert verify.unpublishable_target(project.deferred_work, "ledger") is None


def test_a_dangling_link_resolves_to_an_absence_before_the_probes_run(project):
    """The probe is taken on the RESOLVED argument, and that is what decides what
    the store leg's `S_ISLNK` arm (the old `is_symlink()` disjunct, DW-257)
    actually buys — not the spelling. A DANGLING link does not survive the
    resolve as a link: non-strict `Path.resolve` collapses it to the plain
    non-existent path it points at, so `lstat` raises `ENOENT` and the store is
    refused `target-absent`. That is the right answer for it —
    `atomic_write_text_confined` REFUSES to write through a link at the store's
    own name, so a dangling one holds no write of ours to publish — but it is the
    opposite of what "keeps a dangling link publishable" would mean.

    On Python 3.13+ the arm keeps a symlink LOOP publishable: it resolves to the
    link ITSELF, which `lstat` reports as a link (`S_ISLNK`). Python 3.11-3.12
    raise during resolve, which each caller handles on its own.

    Ablation: on Python 3.13+, drop the `S_ISLNK` arm and the loop case starts
    refusing too. Publish on anything `lstat` reports and the dangling case is
    still refused (ENOENT), but the directory rows above stop being."""
    store = project.project / ".bmad-loop" / "decisions.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    try:
        store.symlink_to(store.parent / "gone.json")
    except OSError as exc:  # pragma: no cover - win32 without developer mode
        pytest.skip(f"symlinks unavailable on this host: {exc}")
    # premise: the link is real, and the RESOLVE is what erases it
    assert store.is_symlink()
    resolved = store.resolve()
    assert not resolved.exists() and not resolved.is_symlink()

    assert verify.unpublishable_target(resolved, "store") == ("target-absent", None)

    # Path.resolve changed its non-strict loop behavior in Python 3.13.
    loop = store.parent / "loop.json"
    loop.symlink_to("loop.json")
    if sys.version_info < (3, 13):
        with pytest.raises(RuntimeError):
            loop.resolve()
    else:
        resolved_loop = loop.resolve()
        assert not resolved_loop.exists() and resolved_loop.is_symlink()
        assert verify.unpublishable_target(resolved_loop, "store") is None


def test_commit_paths_noop_when_unchanged(project):
    assert verify.commit_paths(project.project, "noop", [project.project / "src.txt"]) is None
    # a path outside the repo is ignored, not an error
    assert verify.commit_paths(project.project, "noop", [project.project.parent / "x"]) is None


def test_commit_paths_noops_on_unchanged_paths_under_host_noise(project):
    """REAL-GIT axis (#442), the same no-op contract as its sibling above, on a host
    whose git warns. `status --porcelain` exits 0 while writing that warning to
    stderr, so against `_git`'s merge an UNCHANGED path set reads NON-EMPTY: the
    `if not out: return None` early-out is skipped and `git commit` runs with nothing
    staged, exiting 1. The function then raised
    `GitError("git commit failed: … nothing to commit …")` precisely where its
    contract promises None — and every caller committing an optional artifact (an
    operator park record, a ledger carry) took that raise.

    The HEAD assertion is the second half: a fix that returned None while still
    committing would satisfy the first alone.

    Ablation target: put the `status` read back on `_git` (the merge) and this fails
    alone, on that GitError."""
    repo = project.project
    make_git_noisy(repo)
    head = verify.rev_parse_head(repo)

    assert verify.commit_paths(repo, "noop", [repo / "src.txt"]) is None

    assert verify.rev_parse_head(repo) == head  # and nothing was committed


_HOOK_NAMES = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "post-index-change")


def _install_marker_hooks(hooks_dir: Path) -> None:
    """One marker-writing script per `_HOOK_NAMES` entry. A hook runs at the
    worktree root, so each marker lands as `hook-<name>` beside `src.txt`."""
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for name in _HOOK_NAMES:
        hook = hooks_dir / name
        hook.write_text(f"#!/bin/sh\nprintf ran > hook-{name}\n")
        hook.chmod(0o755)


@pytest.mark.parametrize("hooks_at", ["git-dir", "configured"])
def test_commit_paths_run_hooks_false_skips_pre_commit_and_commit_msg_hooks(
    project, tmp_path, hooks_at
):
    """#772: `run_hooks=False` silences every repository hook across `add`, `status`
    and `commit` — the `--no-verify` pair, and the `prepare-commit-msg`,
    `post-commit` and `post-index-change` hooks that flag leaves live — whether they
    sit in `.git/hooks` or in a repo-configured `core.hooksPath`, which the
    command-line `-c core.hooksPath` outranks.

    The default commit afterwards is the in-test proof that the installed hooks
    bite: without it, a hook that never runs for an unrelated reason passes the
    marker assertions too. It also characterizes the default `run_hooks=True`: it
    keeps every existing caller's hooks live and the commit still lands at HEAD.

    Ablation: make `commit_paths` ignore `run_hooks` (always pass `()`) and every
    marker appears after the first commit."""
    repo = project.project
    if hooks_at == "git-dir":
        hooks_dir = repo / ".git" / "hooks"
    else:
        hooks_dir = tmp_path / "configured-hooks"
        git(repo, "config", "core.hooksPath", hooks_dir.as_posix())
    _install_marker_hooks(hooks_dir)
    base = verify.rev_parse_head(repo)
    (repo / "src.txt").write_text("bookkeeping\n")

    sha = verify.commit_paths(repo, "chore: ledger", [repo / "src.txt"], run_hooks=False)

    assert sha is not None and sha != base
    assert sha == verify.rev_parse_head(repo)
    assert git(repo, "show", "HEAD:src.txt") == "bookkeeping"
    assert [name for name in _HOOK_NAMES if (repo / f"hook-{name}").exists()] == []

    (repo / "src.txt").write_text("hooks live\n")
    live = verify.commit_paths(repo, "chore: hooks", [repo / "src.txt"])
    assert live is not None and live == verify.rev_parse_head(repo)
    assert [name for name in _HOOK_NAMES if (repo / f"hook-{name}").exists()] == list(_HOOK_NAMES)


def test_commit_paths_run_hooks_false_ignores_gpgsign(project, tmp_path):
    """#772: `run_hooks=False` commits with `commit.gpgsign=false`, so a repo that
    signs every commit cannot block (or, unattended, hang on a pinentry) the
    engine's bookkeeping commit. A `gpg.program` that does not exist makes signing
    fail outright — portable, and the default call's `GitError` below proves the
    configuration bites before the hookless call is trusted.

    Ablation: drop `commit.gpgsign=false` from `_hookless_git_config` and the
    hookless commit raises the same `GitError`."""
    repo = project.project
    git(repo, "config", "commit.gpgsign", "true")
    git(repo, "config", "gpg.program", (tmp_path / "no-such-gpg").as_posix())
    base = verify.rev_parse_head(repo)
    (repo / "src.txt").write_text("signed?\n")

    with pytest.raises(verify.GitError, match="git commit failed"):
        verify.commit_paths(repo, "chore: signed", [repo / "src.txt"])
    assert verify.rev_parse_head(repo) == base

    sha = verify.commit_paths(repo, "chore: unsigned", [repo / "src.txt"], run_hooks=False)

    assert sha is not None and sha != base
    assert sha == verify.rev_parse_head(repo)
    assert git(repo, "log", "-1", "--format=%s") == "chore: unsigned"


def test_apply_patch_replays_saved_diff(project):
    """A patch saved off the baseline re-applies cleanly onto that same baseline —
    tracked edits AND new (untracked) files — reproducing the reverted attempt."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    # the "attempt": edit a tracked file + add a new file, then capture the diff
    (repo / "src.txt").write_text("original\nattempted change\n")
    (repo / "new_module.py").write_text("print('hi')\n")
    patch = project.implementation_artifacts / "attempt.patch"
    # git diff HEAD includes new files with --binary-safe text; -N stages intent so
    # untracked files appear in the diff (mirrors how the skill saves the attempt)
    git(repo, "add", "-N", "new_module.py")
    patch.write_text(git(repo, "diff", "HEAD") + "\n", encoding="utf-8")
    # revert the attempt back to baseline (as the skill does before halting)
    git(repo, "reset", "-q", "--hard", baseline)
    (repo / "new_module.py").unlink(missing_ok=True)
    assert (repo / "src.txt").read_text() == "original\n"

    verify.apply_patch(repo, patch)

    assert (repo / "src.txt").read_text() == "original\nattempted change\n"
    assert (repo / "new_module.py").read_text() == "print('hi')\n"


def test_apply_patch_missing_file_raises(project):
    with pytest.raises(verify.GitError, match="restore patch not found"):
        verify.apply_patch(project.project, project.implementation_artifacts / "nope.patch")


def test_apply_patch_conflict_raises(project):
    """A patch that does not apply against the current tree raises GitError with
    git's output — the caller escalates rather than dispatch onto a broken tree."""
    repo = project.project
    patch = project.implementation_artifacts / "bad.patch"
    # a diff against content the tree does not have
    patch.write_text(
        "--- a/src.txt\n+++ b/src.txt\n@@ -1 +1 @@\n-something-else\n+patched\n",
        encoding="utf-8",
    )
    with pytest.raises(verify.GitError, match="git apply"):
        verify.apply_patch(repo, patch)


def _saved_patch(project, name="attempt.patch"):
    """Capture the working tree as a restore patch, the way the skill saves one."""
    repo = project.project
    git(repo, "add", "-AN")  # intent-to-add so new files appear in `git diff HEAD`
    patch = project.implementation_artifacts / name
    patch.write_text(git(repo, "diff", "HEAD") + "\n", encoding="utf-8")
    return patch


def test_patch_new_files_names_created_files(project):
    repo = project.project
    (repo / "new_module.py").write_text("print('hi')\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "deep.txt").write_text("nested\n")
    assert verify.patch_new_files(_saved_patch(project)) == {"new_module.py", "pkg/deep.txt"}


def test_patch_new_files_multi_file_patch(project):
    """One patch carrying a creation, a modification and a deletion — only the
    creation comes back. A deleted file must not land in the exclusion set: the
    human may re-create that path, and excluding it would make the next rollback
    delete their copy."""
    repo = project.project
    (repo / "created.txt").write_text("new\n")
    (repo / ".gitignore").write_text("*.log\n")
    git(repo, "rm", "-q", "src.txt")
    assert verify.patch_new_files(_saved_patch(project)) == {"created.txt"}


def test_patch_new_files_ignores_header_lookalikes_in_hunk_bodies(project):
    """Hunk *content* that reads like a file header (a removed `-- /dev/null` line
    renders as `--- /dev/null`) must not be mistaken for a creation."""
    patch = project.implementation_artifacts / "tricky.patch"
    patch.write_text(
        "diff --git a/real.txt b/real.txt\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/real.txt\n"
        "@@ -0,0 +1 @@\n"
        "+hello\n"
        "diff --git a/mod.txt b/mod.txt\n"
        "index 1111111..2222222 100644\n"
        "--- a/mod.txt\n"
        "+++ b/mod.txt\n"
        "@@ -1 +1 @@\n"
        "--- /dev/null\n"  # a removed line whose content is `-- /dev/null`
        "+++ b/evil.txt\n"  # an added line whose content is `++ b/evil.txt`
        "\\ No newline at end of file\n",
        encoding="utf-8",
    )
    assert verify.patch_new_files(patch) == {"real.txt"}


def test_patch_new_files_skips_quoted_paths(project):
    """core.quotePath output is skipped rather than guessed — under-reporting is
    safe, a wrong path would get a user file deleted."""
    patch = project.implementation_artifacts / "quoted.patch"
    patch.write_text(
        'diff --git "a/w\\303\\251ird.txt" "b/w\\303\\251ird.txt"\n'
        "new file mode 100644\n"
        "--- /dev/null\n"
        '+++ "b/w\\303\\251ird.txt"\n'
        "@@ -0,0 +1 @@\n"
        "+x\n",
        encoding="utf-8",
    )
    assert verify.patch_new_files(patch) == set()


def test_patch_new_files_strips_mnemonic_prefixes(project):
    """`diff.mnemonicPrefix=true` in the user's config makes `git diff HEAD` emit
    `c/`/`w/` instead of `a/`/`b/`. `apply_patch`'s plain `git apply` (-p1) strips
    the first component whatever it is, so the parser must mirror that or the
    recorded residue is `w/<path>` and the exclusion silently no-ops."""
    repo = project.project
    (repo / "new_module.py").write_text("print('hi')\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "deep.txt").write_text("nested\n")
    git(repo, "add", "-AN")
    patch = project.implementation_artifacts / "mnemonic.patch"
    patch.write_text(
        git(repo, "-c", "diff.mnemonicPrefix=true", "diff", "HEAD") + "\n", encoding="utf-8"
    )
    assert "+++ w/new_module.py" in patch.read_text(encoding="utf-8")  # fixture sanity
    assert verify.patch_new_files(patch) == {"new_module.py", "pkg/deep.txt"}


def test_patch_new_files_skips_unstrippable_targets(project):
    """A prefixless single-component target (`git diff --no-prefix`) cannot survive
    `git apply`'s -p1 strip — the apply would have failed, so no residue can exist.
    Recording it verbatim could exclude (and later delete) a same-named file the
    human created; skip it instead."""
    patch = project.implementation_artifacts / "noprefix.patch"
    patch.write_text(
        "diff --git newfile.txt newfile.txt\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ newfile.txt\n"
        "@@ -0,0 +1 @@\n"
        "+x\n",
        encoding="utf-8",
    )
    assert verify.patch_new_files(patch) == set()


def test_patch_new_files_missing_patch_raises_oserror(project):
    """The caller (rearm) turns this into a journaled best-effort degrade."""
    with pytest.raises(OSError):
        verify.patch_new_files(project.implementation_artifacts / "gone.patch")


def test_read_frontmatter_tolerates_garbage(project):
    p = project.project / "x.md"
    p.write_text("no frontmatter here")
    assert verify.read_frontmatter(p) == {}
    p.write_text("---\n: : :\nbroken yaml [\n---\nbody")
    assert verify.read_frontmatter(p) == {}


def test_read_frontmatter_tolerates_non_utf8(project):
    """UnicodeDecodeError is a ValueError, so it slipped past every caller's
    except-OSError guard. An undecodable file now degrades exactly like
    unparseable YAML — {} → status "" → the status gates return a clean retry
    instead of crashing verify (stories dev/review gates and the pre-existing
    sprint/bundle paths alike)."""
    p = project.project / "x.md"
    p.write_bytes(b"\xff\xfe\x00\x01 not utf-8 \x80\x81")
    assert verify.read_frontmatter(p) == {}


def test_read_frontmatter_oserror_still_raises(project, monkeypatch):
    """`read_frontmatter` degrades a *decode* fault to {} but must keep RAISING on
    OSError. Repair callers (`reset_spec_status`, `mark_done`) read through it and
    depend on the raise: silently skipping a rewrite leaves the spec in a state the
    caller believes it fixed. The observation callers wrap it instead —
    `verify._gate_frontmatter`, `Engine._observed_frontmatter`,
    `devcontract.synthesize_result`. Widening the except here would erase that
    distinction everywhere at once."""
    p = project.project / "x.md"
    p.write_text("---\nstatus: done\n---\n")
    fault_read_text(monkeypatch, p)
    with pytest.raises(PermissionError):
        verify.read_frontmatter(p)


def test_read_frontmatter_ignores_triple_dash_in_value(project):
    """A `---` inside a scalar value must NOT be read as the closing delimiter.
    A plain `split("---", 2)` truncates the block at the first substring match →
    YAMLError → {}, silently zeroing status; the closing boundary is a standalone
    `---` line only."""
    p = project.project / "x.md"
    p.write_text("---\ntitle: 'restore --- review'\nstatus: done\n---\nbody\n")
    fm = verify.read_frontmatter(p)
    assert fm["status"] == "done"
    assert fm["title"] == "restore --- review"


# ------------------------------------------- repo_root override (divergent roots)
#
# A `repo_root:` key in _bmad/bmm/config.yaml is the shape where `paths.project` and
# `paths.repo_root` name different directories (in place, or nested in a worktree
# mount since DW-379; `bmadconfig.worktree_isolation_conflict` refuses a disjoint one
# under worktree isolation). The `project` fixture sets no override, so
# `repo_root == project` and no pre-existing row here can tell the two apart — which
# is why the wrong-root bug survived.


def _repo_root_override(project, tmp_path):
    """ProjectPaths for the override: BMAD artifacts under a `project` directory
    that is not a checkout, code + git under a separate `repo_root`.

    The session's cwd under this config IS `repo_root` (`Workspace.default` sets
    `root = paths.repo_root`), so the dev writer already stamps its baseline there.
    Only the readers were anchored on `project`."""
    art = tmp_path / "artifacts-root"
    impl = art / "_bmad-output" / "implementation-artifacts"
    plan = art / "_bmad-output" / "planning-artifacts"
    impl.mkdir(parents=True)
    plan.mkdir(parents=True)
    return dataclasses.replace(
        project,
        project=art,
        implementation_artifacts=impl,
        planning_artifacts=plan,
        output_folder=art / "_bmad-output",
        repo_root=project.project,
    )


def test_verify_dev_measures_proof_of_work_in_the_code_tree(project, tmp_path):
    """The baseline is written in `repo_root` (by `Engine._dev_phase`, off
    `workspace.root`) and must be READ there too. Anchored on `paths.project` the
    gate asked a directory that is not the code checkout about a commit only the
    code checkout has.

    Ablation: put the canonical-oid probe back on `paths.project` and this reddens
    with "does not match" — `artifacts-root` is not a repo, so the claimed commit
    cannot be resolved there.

    The proof-of-work probe deliberately is NOT graded by this row, and cannot be:
    the gate arm refuses only on a positive "nothing changed" (`is False` over
    `_changes_since`'s tri-state), so pointing the probe at a non-repo yields the
    unanswerable `None`, the gate PASSES, and a green row proves nothing. Measured:
    re-anchor `proof_of_work_probe` on `paths.project` and this row stays green
    while its sibling below reddens. That sibling is what grades the probe, which
    is why it asserts the exact reason rather than `not out.ok`.
    """
    paths = _repo_root_override(project, tmp_path)
    write_sprint(paths, {"1-1-a": "review"})
    task = StoryTask(story_key="1-1-a", epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    sp = spec_path(paths, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    # the session's work lands where the session's cwd is: the CODE tree
    (paths.repo_root / "src.txt").write_text("real work\n")

    out = verify.verify_dev(task, paths, dev_result(sp))
    assert out.ok
    assert task.spec_file == str(sp)


def test_verify_dev_refuses_proof_of_work_only_the_project_tree_holds(project, tmp_path):
    """The other half of the same anchor: residue under `project` is not evidence
    that anything was implemented, because no session writes code there.

    The assertion is on the exact refusal REASON, not merely on `not out.ok` — but
    NOT for the reason a reader might assume. Re-anchoring the probe on
    `paths.project` does not make the gate fault: pointing `_changes_since` at a
    directory that is not a git repository yields its unanswerable `None`, which the
    gate arm folds toward "there are changes" (`is False` is the only refusal), so
    the gate PASSES. The exact-reason assertion is still the right call, for the
    neighbouring row's sake — that one cannot grade this probe at all, precisely
    because the fail-open answer is also the answer a correct run gives.

    Ablation names the surface actually reached, not `has_changes_since`: that
    wrapper has no production caller left, so substituting it would prove nothing.
    Change `proof_of_work_probe`'s first argument from `paths.repo_root` to
    `paths.project` (verify.py, in `_verify_shared_gates`) and this row reddens,
    measured, on `assert not out.ok` with `ok=True` — the neighbouring row staying
    green in the same run.
    """
    paths = _repo_root_override(project, tmp_path)
    write_sprint(paths, {"1-1-a": "review"})
    task = StoryTask(story_key="1-1-a", epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    sp = spec_path(paths, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    # a marker ONLY the project tree holds; the code tree is untouched
    (paths.project / "marker.txt").write_text("not implementation work\n")

    out = verify.verify_dev(task, paths, dev_result(sp))
    assert not out.ok
    assert out.reason == "no changes in worktree since baseline commit"


def test_verify_dev_exclude_relpaths_follows_the_root_it_is_given(project, tmp_path):
    """The pathspecs handed to git must be relative to the root git is invoked
    against. A relpath computed against the other root does not raise — git simply
    matches nothing — so the exclusion vanishes silently, which is why this is
    pinned rather than left to the gate's behavior.

    Ablation: make the helper ignore `root` (pin `base = paths.project`) and the
    second half reddens — the board and spec come back as `project`-relative entries
    that name nothing inside the code tree, which is the silent-no-op shape.
    """
    paths = _repo_root_override(project, tmp_path)
    sp = spec_path(paths, "1-1-a")
    sp.write_text("---\nstatus: in-review\n---\n", encoding="utf-8")

    # project-rooted (the default): the board and the spec are both inside it
    default = verify.verify_dev_exclude_relpaths(paths, sp, root=paths.project)
    assert any(r.endswith("sprint-status.yaml") for r in default)
    assert any(r.endswith("spec-1-1-a.md") for r in default)
    # code-tree-rooted: neither artifact lives there, so there is nothing to exclude
    assert verify.verify_dev_exclude_relpaths(paths, sp, root=paths.repo_root) == ()


def test_verify_dev_accepts_a_newer_reachable_claim_in_the_code_tree(project, tmp_path):
    """The `newer_ok` leg asks its ancestry question in the CODE tree.

    An intervening commit before step-03 stamps `baseline_revision` makes the claim a
    descendant of the recorded baseline. That reachability is a fact about the
    checkout the code lives in; asked of `paths.project` — which under this override
    is not a repository at all — `commit_reachable_above_baseline` reads the Git
    failure as False and a correct attempt is refused forever. That is the
    burn-every-attempt shape #716 exists to close, and no pre-existing row could see
    it: every other ancestry row runs on the `project` fixture where the two roots
    are the same object, and both divergent-root rows above claim a baseline EQUAL to
    the recorded one, so neither enters this branch.

    Adopting a newer claim sets `include_untracked_proof = False`, so the proof here
    is a TRACKED modification rather than a new untracked file.

    Ablation: re-anchor `commit_reachable_above_baseline` on `paths.project` and this
    reddens with "does not match".
    """
    paths = _repo_root_override(project, tmp_path)
    write_sprint(paths, {"1-1-a": "review"})
    task = StoryTask(story_key="1-1-a", epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)

    # the session commits inside the unit before step-03 stamps its baseline
    (paths.repo_root / "prior.txt").write_text("prior work\n")
    git(paths.repo_root, "add", "-A")
    git(paths.repo_root, "commit", "-q", "-m", "intervening commit in the code tree")
    descendant = verify.rev_parse_head(paths.repo_root)

    sp = spec_path(paths, "1-1-a")
    write_spec(sp, "in-review", descendant)
    (paths.repo_root / "src.txt").write_text("real work\n")

    out = verify.verify_dev(task, paths, dev_result(sp))
    assert out.ok


def test_verify_dev_bundle_accepts_an_ancestor_claim_in_the_code_tree(project, tmp_path):
    """The `older_ok` leg — #161's bundle-only relaxation — asks the same question in
    the same tree.

    `allow_ancestor_baseline` is set at exactly one site (`verify_dev_bundle`), so
    this is the only route into `is_ancestor`. Anchored on `paths.project` the call
    lands on a non-repository, `is_ancestor` reads any Git failure as False, and a
    legitimate bundle adopting a story's older spec baseline is refused.

    Ablation: re-anchor `is_ancestor` on `paths.project` and this reddens with
    "does not match".
    """
    paths = _repo_root_override(project, tmp_path)
    ancestor = verify.rev_parse_head(paths.repo_root)

    # the unit worktree is cut after the story's own baseline
    (paths.repo_root / "prior.txt").write_text("unit history\n")
    git(paths.repo_root, "add", "-A")
    git(paths.repo_root, "commit", "-q", "-m", "unit worktree cut")

    task = StoryTask(story_key="dw-test-bundle", epic=0)
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    sp = paths.implementation_artifacts / "spec-dw-test-bundle.md"
    write_spec(sp, "in-review", ancestor)
    (paths.repo_root / "src.txt").write_text("real work\n")

    out = verify.verify_dev_bundle(task, paths, dev_result(sp))
    assert out.ok


def test_verify_dev_exclude_relpaths_anchors_the_restore_patch_on_the_root(project, tmp_path):
    """The latched `restore_patch` follows `root` like every other candidate.

    `base` feeds TWO steps — `resolve_restore_path`'s join and the `relative_to`
    that follows — and only a RELATIVE latch can tell them apart. Joined under
    `project` but measured against `repo_root`, it is not relative to that root at
    all, raises `ValueError`, and drops out of the exclude set silently. A missing
    exclusion does not raise — it just stops excluding, letting a restore re-drive
    whose session produced nothing pass proof-of-work on the patch file's mere
    presence, the hazard this function's own docstring names.

    An ABSOLUTE latch deliberately is not the probe, even though it is what
    `cli._resolve_restore_patch` stores: `resolve_restore_path` ignores its base for
    an absolute input, so both halves agree however the join is anchored and the row
    would pass with the anchor ablated.

    The existing root row passes no `restore_patch`, and both restore-patch rows run
    on the `project` fixture where the roots are the same object, so this line was
    unpinned in both directions.

    Ablation: pin the `resolve_restore_path` base to `paths.project` and the first
    assertion reddens — the latch is no longer relative to the code tree and drops.
    """
    paths = _repo_root_override(project, tmp_path)
    sp = spec_path(paths, "1-1-a")
    sp.write_text("---\nstatus: in-review\n---\n", encoding="utf-8")
    (paths.repo_root / "restore.patch").write_text("a saved intent-gap patch\n")

    out = verify.verify_dev_exclude_relpaths(paths, sp, "restore.patch", root=paths.repo_root)
    assert "restore.patch" in out


def test_verify_dev_stories_roots_its_exclude_on_the_code_tree(project, tmp_path, monkeypatch):
    """`_stories_relpaths` is one of the four exclude sources that had to move with
    the gate's git root, and it is pinned at the SEAM rather than by outcome — on
    purpose.

    Under the SIBLING fixture this row uses (`_repo_root_override`: an artifact
    tree disjoint from the code tree) the story record and manifest sit outside the
    code tree whichever root is used, so both spellings end in "nothing was
    excluded" and no outcome assertion over THIS fixture can separate them. What
    the wrong root actually costs is invisible in a passing gate: a
    `project`-relative pathspec is resolved by git against the CODE tree, silently
    excluding whatever happens to live at that relative path there. So the
    contract here is the root itself.

    The claim is scoped to the fixture, not to the function. Under the NESTED
    (monorepo) shape the artifacts are inside the code tree and the two spellings
    differ by value and by outcome — see
    `test_stories_relpaths_separates_the_two_roots_in_a_monorepo` for the value
    and, for THIS gate's outcome,
    `test_verify_dev_stories_refuses_a_bare_spec_flip_under_the_monorepo_shape`
    (whose sprint-mode twin drops the `_stories` infix).

    Ablation: pass `paths.project` at the call site and the recorded root reddens.
    """
    paths = _repo_root_override(project, tmp_path)
    spec_folder = paths.planning_artifacts / "epic-a"
    # built by hand rather than via `make_stories_task`, which reads HEAD of
    # `paths.project` — under this override that directory is not a checkout
    task = StoryTask(story_key="1", epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    sp = write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    (paths.repo_root / "src.txt").write_text("real work\n")

    seen = []
    real = verify._stories_relpaths
    monkeypatch.setattr(
        verify,
        "_stories_relpaths",
        lambda root, folder: (seen.append(root), real(root, folder))[1],
    )
    out = verify.verify_dev_stories(
        task, paths, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )

    assert out.ok
    assert seen == [paths.repo_root]
    # the premise the assertion above rests on: under this override the two roots are
    # genuinely different directories. Should the fixture ever collapse them, the
    # recorded-root assertion stops separating the two spellings and this reddens.
    assert paths.project != paths.repo_root


# ------------------------------------------------ accepted exact-path publication


def _bound_publish_inputs(project):
    repo = project.project
    path = repo / "src.txt"
    baseline = path.read_text(encoding="utf-8")
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    return repo, path, baseline, accepted


def test_commit_path_bound_publishes_only_accepted_path_and_preserves_real_index(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    unrelated = repo / "operator.txt"
    unrelated.write_text("staged operator work\n", encoding="utf-8")
    git(repo, "add", "--", unrelated.name)

    sha = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert sha == verify.rev_parse_head(repo)
    assert git(repo, "show", "--format=", "--name-only", sha) == "src.txt"
    assert git(repo, "show", f"{sha}:src.txt") == accepted.rstrip("\n")
    assert git(repo, "diff", "--cached", "--name-only") == unrelated.name


@pytest.mark.parametrize("index_flag", ["--assume-unchanged", "--skip-worktree"])
def test_commit_path_bound_does_not_accept_a_false_clean_index_flag(project, index_flag):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    # Apply the hiding bit after the working-tree edit: both flags can suppress
    # porcelain even though HEAD still contains the legacy baseline.
    git(repo, "update-index", index_flag, "--", path.name)
    assert verify.path_clean(repo, path.name)

    sha = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert sha is not None
    assert git(repo, "show", f"{sha}:src.txt") == accepted.rstrip("\n")


def test_commit_path_bound_refuses_current_tree_outside_the_bound_baseline(project):
    repo, path, _baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    wrong_baseline = "different claimed baseline\n"

    with pytest.raises(verify.GitError, match="committed publication target holds rival"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=wrong_baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.read_text(encoding="utf-8") == accepted


def test_commit_path_bound_rejects_hook_mutation_before_authoritative_publication(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf 'hook bytes\\n' > src.txt\ngit add -- src.txt\n")
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="accepted ledger"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.read_text(encoding="utf-8") == accepted


def test_commit_path_bound_rejects_hook_added_paths_before_authoritative_publication(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\nprintf 'extra hook path\\n' > hook-extra.txt\ngit add -- hook-extra.txt\n"
    )
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="outside its declared scope"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert not (repo / "hook-extra.txt").exists()


def test_bound_candidate_refuses_a_merge_commit_even_with_an_exact_path_delta(project):
    repo = project.project
    path = repo / "src.txt"
    rel = path.name
    baseline = path.read_text(encoding="utf-8")
    original_branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    git(repo, "checkout", "-q", "-b", "bound-side")
    accepted = "accepted merge candidate\n"
    path.write_text(accepted, encoding="utf-8")
    git(repo, "add", "--", rel)
    git(repo, "commit", "-q", "-m", "side ledger change")
    git(repo, "checkout", "-q", original_branch)
    git(repo, "merge", "-q", "--no-ff", "bound-side", "-m", "merge ledger candidate")
    candidate = verify.rev_parse_head(repo)
    first_parent = git(repo, "rev-parse", "HEAD^1")
    accepted_oid = verify.git_normalized_blob_oid_for_bytes(repo, rel, accepted.encode())
    baseline_oid = verify.git_normalized_blob_oid_for_bytes(repo, rel, baseline.encode())

    with pytest.raises(verify.GitError, match="exactly one parent"):
        verify._validate_bound_candidate(
            repo,
            candidate,
            first_parent,
            rel,
            accepted_oid,
            baseline_oid,
        )


def test_commit_path_bound_refuses_a_tracked_target_index_deletion(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    git(repo, "rm", "--cached", "--", path.name)

    with pytest.raises(verify.GitError, match="foreign content"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert git(repo, "ls-files", "--", path.name) == ""


def test_commit_path_bound_refuses_a_committed_deletion_of_the_tracked_baseline(project):
    """The committed twin of the staged deletion above: a rival commits the
    ledger's removal while the working tree still holds the accepted rewrite.
    Building the candidate on that commit would re-add the ledger over the
    rival's decision. Ablation: drop `_preflight_bound_absence` and this
    publishes a child of the deleting commit that carries the ledger again."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    baseline_commit = verify.rev_parse_head(repo)
    git(repo, "rm", "--cached", "-q", "--", path.name)
    git(repo, "commit", "-q", "-m", "rival: drop the ledger")
    deleting_head = verify.rev_parse_head(repo)

    with pytest.raises(verify.GitError, match="deleted after the accepted baseline"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=baseline_commit,
        )

    assert verify.rev_parse_head(repo) == deleting_head
    assert git(repo, "ls-files", "--", path.name) == ""
    assert path.read_text(encoding="utf-8") == accepted


def test_commit_path_bound_refuses_an_absent_target_without_baseline_authority(project):
    repo = project.project
    path = repo / "new-ledger.md"
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    original_head = verify.rev_parse_head(repo)

    with pytest.raises(verify.GitError, match="absence has no baseline authority"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text="legacy\n",
        )

    assert verify.rev_parse_head(repo) == original_head
    assert git(repo, "ls-files", "--", path.name) == ""


def test_commit_path_bound_publishes_a_target_proven_untracked_at_the_baseline(project):
    repo = project.project
    path = repo / "new-ledger.md"
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    baseline_commit = verify.rev_parse_head(repo)

    sha = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text="legacy\n",
        baseline_commit=baseline_commit,
    )

    assert sha == verify.rev_parse_head(repo)
    assert git(repo, "show", "--format=", "--name-only", sha) == path.name
    assert git(repo, "show", f"{sha}:{path.name}") == accepted.rstrip("\n")


def test_commit_path_bound_refuses_replay_over_a_committed_deletion_of_its_own_publication(
    project,
):
    """The originally-untracked arm of the deletion refusal: the transition
    published the ledger, a rival then committed its removal, and a COMMITTING
    replay arrives with the accepted text still live. The baseline commit
    proves nothing here (it never tracked the ledger), so the accepted
    transition beneath the absent HEAD is what refuses. Ablation: drop the
    ancestry probe in `_preflight_bound_absence` and the replay publishes a
    second child that re-adds the ledger over the deletion."""
    repo = project.project
    path = repo / "new-ledger.md"
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    baseline_commit = verify.rev_parse_head(repo)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text="legacy\n",
        baseline_commit=baseline_commit,
    )
    assert published == verify.rev_parse_head(repo)
    git(repo, "rm", "--cached", "-q", "--", path.name)
    git(repo, "commit", "-q", "-m", "rival: drop the published ledger")
    deleting_head = verify.rev_parse_head(repo)
    assert path.read_text(encoding="utf-8") == accepted

    with pytest.raises(verify.GitError, match="deleted after its accepted publication"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text="legacy\n",
            baseline_commit=baseline_commit,
        )

    assert verify.rev_parse_head(repo) == deleting_head
    assert git(repo, "ls-files", "--", path.name) == ""


def test_commit_path_bound_terminal_ref_cas_preserves_concurrent_head(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    real_run_git = verify._run_git
    concurrent_head = []

    def advance_before_cas(cmd, git_repo, **kwargs):
        if kwargs.get("prepared_update") is not None and not concurrent_head:
            rival = repo / "concurrent.txt"
            rival.write_text("keep concurrent commit\n", encoding="utf-8")
            git(repo, "add", "--", rival.name)
            git(repo, "commit", "-q", "-m", "concurrent commit")
            concurrent_head.append(verify.rev_parse_head(repo))
        return real_run_git(cmd, git_repo, **kwargs)

    monkeypatch.setattr(verify, "_run_git", advance_before_cas)

    with pytest.raises(verify.GitError, match="prepared ref transaction failed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == concurrent_head[0]
    assert (repo / "concurrent.txt").read_text(encoding="utf-8") == "keep concurrent commit\n"


def test_commit_path_bound_replays_accepted_ancestor_beneath_unrelated_descendant(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )
    descendant = repo / "descendant.txt"
    descendant.write_text("keep descendant\n", encoding="utf-8")
    git(repo, "add", "--", descendant.name)
    git(repo, "commit", "-q", "-m", "unrelated descendant")
    descendant_head = verify.rev_parse_head(repo)

    replayed = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert replayed == published
    assert verify.rev_parse_head(repo) == descendant_head
    assert git(repo, "diff", "--cached", "--name-only") == ""


def test_commit_path_bound_skips_newer_invalid_same_ledger_descendant(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )
    extra = repo / "descendant-extra.txt"
    extra.write_text("wider descendant\n", encoding="utf-8")
    git(repo, "update-index", "--chmod=+x", "--", path.name)
    path.chmod(path.stat().st_mode | 0o111)
    git(repo, "add", "--", extra.name)
    git(repo, "commit", "-q", "-m", "multi-path same-ledger descendant")
    descendant_head = verify.rev_parse_head(repo)
    assert set(git(repo, "show", "--format=", "--name-only", "HEAD").splitlines()) == {
        path.name,
        extra.name,
    }

    replayed = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert replayed == published
    assert verify.rev_parse_head(repo) == descendant_head
    assert git(repo, "show", "HEAD:src.txt") == accepted.rstrip("\n")


def test_commit_path_bound_propagates_probe_failure_on_a_newer_candidate(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )
    git(repo, "update-index", "--chmod=+x", "--", path.name)
    path.chmod(path.stat().st_mode | 0o111)
    git(repo, "commit", "-q", "-m", "newer ledger mode transition")
    descendant_head = verify.rev_parse_head(repo)

    def unavailable_scope(*_args, **_kwargs):
        raise verify.GitError("candidate scope unavailable")

    monkeypatch.setattr(verify, "_bound_changed_paths", unavailable_scope)

    with pytest.raises(verify.GitError, match="candidate scope unavailable"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == descendant_head


def test_commit_path_bound_keeps_published_commit_when_index_sync_faults(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    # The target-local `reset` runs raw through `_git_env` (DW-400).
    real_git = verify._git_env
    faulted = []

    def fail_target_sync(git_repo, *args, **kwargs):
        if args[:1] == ("reset",) and not faulted:
            faulted.append(True)
            return 1, "injected sync fault"
        return real_git(git_repo, *args, **kwargs)

    monkeypatch.setattr(verify, "_git_env", fail_target_sync)
    with pytest.raises(verify.GitError, match="index synchronization"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    published = verify.rev_parse_head(repo)
    assert published != original_head
    monkeypatch.setattr(verify, "_git_env", real_git)
    assert (
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )
        == published
    )
    assert git(repo, "diff", "--cached", "--name-only") == ""


def test_commit_path_bound_refuses_foreign_target_index_change_before_sync(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    shadow = repo / "foreign-index.txt"
    shadow.write_text("foreign staged ledger\n", encoding="utf-8")
    foreign_oid = git(repo, "hash-object", "-w", "--", str(shadow))
    shadow.unlink()
    real_run_git = verify._run_git
    published = []

    def change_index_after_cas(cmd, git_repo, **kwargs):
        result = real_run_git(cmd, git_repo, **kwargs)
        update = kwargs.get("prepared_update")
        if update is not None and not published:
            published.append(update.new_oid)
            git(repo, "update-index", "--cacheinfo", "100644", foreign_oid, path.name)
        return result

    monkeypatch.setattr(verify, "_run_git", change_index_after_cas)

    with pytest.raises(verify.GitError, match="real index target changed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == published[0]
    assert verify.staged_blob_oid(repo, path.name) == foreign_oid


def test_commit_path_bound_rejects_lossy_filter_live_text_drift(project, monkeypatch):
    repo = project.project
    attributes = repo / ".gitattributes"
    attributes.write_text("src.txt filter=collapse\n", encoding="utf-8")
    git(repo, "config", "filter.collapse.clean", "sed s/rival/accepted/")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-q", "-m", "configure lossy filter")
    repo, path, baseline, _accepted = _bound_publish_inputs(project)
    accepted = "accepted\n"
    path.write_text(accepted, encoding="utf-8")
    original_head = verify.rev_parse_head(repo)
    # The candidate commit runs raw through `_git_env` (DW-331).
    real_git = verify._git_env

    def rival_after_staging(git_repo, *args, **kwargs):
        if args[:1] == ("commit",) and git_repo != repo:
            path.write_text("rival\n", encoding="utf-8")
        return real_git(git_repo, *args, **kwargs)

    assert verify.git_normalized_blob_oid_for_bytes(
        repo, "src.txt", accepted.encode()
    ) == verify.git_normalized_blob_oid_for_bytes(repo, "src.txt", b"rival\n")
    monkeypatch.setattr(verify, "_git_env", rival_after_staging)

    with pytest.raises(verify.GitError, match="target changed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.read_text(encoding="utf-8") == "rival\n"


def test_commit_path_bound_rejects_post_staging_symlink_substitution(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    replacement = repo / "replacement.txt"
    replacement.write_text(accepted, encoding="utf-8")
    # The candidate commit runs raw through `_git_env` (DW-331).
    real_git = verify._git_env

    def substitute_after_staging(git_repo, *args, **kwargs):
        if args[:1] == ("commit",) and git_repo != repo:
            path.unlink()
            path.symlink_to(replacement.name)
        return real_git(git_repo, *args, **kwargs)

    monkeypatch.setattr(verify, "_git_env", substitute_after_staging)
    with pytest.raises(verify.GitError, match="target changed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.is_symlink()


def test_commit_path_bound_publishes_the_live_bytes_under_any_line_ending(project):
    # `atomic_write_text` renders the accepted rewrite with the host's line
    # ending, so on Windows the live ledger is CRLF while the accepted text is
    # LF. Under `core.autocrlf=false` a candidate built from the text's own
    # encoding commits LF over a CRLF checkout and DONE is earned beside a
    # dirty ledger; the candidate must carry the bytes actually validated.
    repo = project.project
    path = repo / "src.txt"
    baseline = path.read_text(encoding="utf-8")
    accepted = "accepted migration ledger\n"
    live = b"accepted migration ledger\r\n"
    path.write_bytes(live)
    git(repo, "config", "core.autocrlf", "false")

    sha = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert sha == verify.rev_parse_head(repo)
    assert verify.git_bytes(repo, "show", f"{sha}:src.txt").stdout == live
    assert git(repo, "status", "--porcelain", "--", "src.txt") == ""
    assert path.read_bytes() == live


def test_commit_path_bound_publishes_over_a_crlf_committed_baseline(project):
    """A tracked legacy ledger Git preserves with CRLF bytes (`core.autocrlf=false`,
    the shape every Windows-written ledger takes) reads back as LF text, so
    hashing that text's own encoding names a blob HEAD never held. Ablation:
    derive `baseline_oid` from `baseline_text.encode()` and the unchanged
    committed baseline refuses as rival content, leaving the migration in
    COMMITTING for good."""
    repo = project.project
    path = repo / "src.txt"
    git(repo, "config", "core.autocrlf", "false")
    committed = b"legacy ledger\r\nsecond line\r\n"
    path.write_bytes(committed)
    git(repo, "add", "--", path.name)
    git(repo, "commit", "-q", "-m", "crlf legacy ledger")
    baseline_commit = verify.rev_parse_head(repo)
    baseline = path.read_text(encoding="utf-8")
    assert baseline == "legacy ledger\nsecond line\n"
    accepted = "accepted migration ledger\n"
    live = accepted.replace("\n", "\r\n").encode("utf-8")
    path.write_bytes(live)

    sha = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
        baseline_commit=baseline_commit,
    )

    assert sha == verify.rev_parse_head(repo)
    assert git(repo, "rev-parse", f"{sha}^") == baseline_commit
    assert verify.git_bytes(repo, "show", f"{sha}:src.txt").stdout == live
    assert git(repo, "status", "--porcelain", "--", "src.txt") == ""


def test_commit_path_bound_refuses_a_baseline_text_outside_its_commit(project):
    """The committed blob lends the baseline its identity only while the text
    still decodes to it: a baseline record that describes some other content
    than the commit it claims to have been read beside is refused, not given
    that commit's blob as its name. Ablation: drop the decoded comparison in
    `_bound_baseline_blob` and this publishes on the committed blob's word."""
    repo, path, _baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)

    with pytest.raises(verify.GitError, match="does not match the committed baseline"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text="different claimed baseline\n",
            baseline_commit=original_head,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.read_text(encoding="utf-8") == accepted


def test_commit_path_bound_refuses_the_same_text_under_other_line_endings(project, monkeypatch):
    # A rival rendering of the accepted text — CRLF where the observation read
    # LF — decodes identically under the universal-newline reading, so only a
    # raw-byte comparison tells the live file from the candidate's bytes.
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    rival = accepted.replace("\n", "\r\n").encode("utf-8")
    # The candidate commit runs raw through `_git_env` (DW-331).
    real_git = verify._git_env

    def rerender_after_staging(git_repo, *args, **kwargs):
        if args[:1] == ("commit",) and git_repo != repo:
            path.write_bytes(rival)
        return real_git(git_repo, *args, **kwargs)

    monkeypatch.setattr(verify, "_git_env", rerender_after_staging)
    with pytest.raises(verify.GitError, match="target changed during validation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.read_bytes() == rival


def test_commit_path_bound_refuses_an_in_place_rewrite_inside_the_final_validation(
    project, monkeypatch
):
    # The rival lands on the SAME inode between the final pre-publication read
    # and its trailing stat: the bytes read are still the accepted ones and the
    # device/inode pair is unchanged, so only the size/mtime/ctime bracket can
    # refuse it before the transaction commits over rival live content.
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original_head = verify.rev_parse_head(repo)
    rival = b"rival bytes written in place over the same inode\n"
    armed = False
    real_validate = verify._validate_bound_candidate
    real_read_bytes = Path.read_bytes

    def arm_after_candidate_validation(*args, **kwargs):
        nonlocal armed
        real_validate(*args, **kwargs)
        armed = True

    def rewrite_in_place_after_reading(self):
        nonlocal armed
        data = real_read_bytes(self)
        if armed and self == path:
            armed = False
            with open(path, "r+b") as handle:
                handle.write(rival)
                handle.truncate()
        return data

    monkeypatch.setattr(verify, "_validate_bound_candidate", arm_after_candidate_validation)
    monkeypatch.setattr(Path, "read_bytes", rewrite_in_place_after_reading)
    with pytest.raises(verify.GitError, match="target changed during validation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original_head
    assert path.read_bytes() == rival


def test_commit_path_bound_refuses_detached_head_before_candidate_hooks(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    marker = repo / "bound-hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\nprintf ran > '{marker}'\n")
    hook.chmod(0o755)
    git(repo, "checkout", "-q", "--detach")

    with pytest.raises(verify.GitError, match="attached direct branch"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert not marker.exists()


def test_commit_path_bound_refuses_same_oid_checkout_switch_before_hooks(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    marker = repo / "bound-hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\nprintf ran > '{marker}'\n")
    hook.chmod(0o755)
    real_identity = verify._bound_checkout_identity
    captures = []

    def switch_on_revalidation(git_repo):
        if captures:
            git(repo, "branch", "same-object-rival", original)
            git(repo, "symbolic-ref", "HEAD", "refs/heads/same-object-rival")
        captures.append(True)
        return real_identity(git_repo)

    monkeypatch.setattr(verify, "_bound_checkout_identity", switch_on_revalidation)

    with pytest.raises(verify.GitError, match="checkout changed before.*hooks"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert not marker.exists()


def test_commit_path_bound_publishes_terminal_branch_through_symbolic_chain(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    terminal = git(repo, "symbolic-ref", "HEAD")
    alias = "refs/heads/publication-alias"
    git(repo, "symbolic-ref", alias, terminal)
    git(repo, "symbolic-ref", "HEAD", alias)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert git(repo, "symbolic-ref", "--no-recurse", "HEAD") == alias
    assert git(repo, "symbolic-ref", "--no-recurse", alias) == terminal
    assert git(repo, "rev-parse", terminal) == published


def test_commit_path_bound_lock_held_direct_ref_proof_is_load_bearing(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    real_probe = verify._bound_direct_ref_probe
    probes = []

    def fail_publication_probe(git_repo, ref, *, timeout_s=None):
        probes.append(ref)
        if len(probes) == 3:
            raise verify.GitError("exact-path publication branch changed ref kind")
        return real_probe(git_repo, ref, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "_bound_direct_ref_probe", fail_publication_probe)

    with pytest.raises(verify.GitError, match="changed ref kind"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_commit_path_bound_refuses_terminal_ref_converted_to_same_oid_symref_before_prepare(
    project, monkeypatch
):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    terminal = git(repo, "symbolic-ref", "HEAD")
    referent = "refs/heads/publication-referent"
    git(repo, "branch", referent.removeprefix("refs/heads/"), original)
    real_probe = verify._bound_direct_ref_probe
    probes = []

    def convert_terminal_inside_prepared_window(git_repo, ref, *, timeout_s=None):
        probes.append(ref)
        if len(probes) == 3:
            terminal_path = repo / ".git" / terminal
            terminal_path.write_text(f"ref: {referent}\n", encoding="ascii")
        return real_probe(git_repo, ref, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "_bound_direct_ref_probe", convert_terminal_inside_prepared_window)

    with pytest.raises(verify.GitError, match="changed ref kind"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert git(repo, "symbolic-ref", "--no-recurse", terminal) == referent
    assert git(repo, "rev-parse", terminal) == original
    assert git(repo, "rev-parse", referent) == original


def test_commit_path_bound_does_not_publish_new_head_selected_while_prepared(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    captured_branch = git(repo, "symbolic-ref", "HEAD")
    rival_branch = "refs/heads/same-object-rival"
    git(repo, "branch", rival_branch.removeprefix("refs/heads/"), original)
    real_probe = verify._bound_direct_ref_probe
    probes = []

    def switch_head_inside_prepared_window(git_repo, ref, *, timeout_s=None):
        probes.append(ref)
        if len(probes) == 3:
            (repo / ".git" / "HEAD").write_text(f"ref: {rival_branch}\n", encoding="ascii")
        return real_probe(git_repo, ref, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "_bound_direct_ref_probe", switch_head_inside_prepared_window)

    with pytest.raises(verify.GitError, match="checkout changed during.*reconciliation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert git(repo, "rev-parse", rival_branch) == original
    assert git(repo, "rev-parse", captured_branch) != original
    assert verify.rev_parse_head(repo) == original


def test_commit_path_bound_repairs_index_after_detach_during_prepared(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    captured_branch = git(repo, "symbolic-ref", "HEAD")
    original_index = verify._bound_index_entry(repo, path.name)
    real_probe = verify._bound_direct_ref_probe
    probes = []

    def detach_head_inside_prepared_window(git_repo, ref, *, timeout_s=None):
        probes.append(ref)
        if len(probes) == 3:
            (repo / ".git" / "HEAD").write_text(f"{original}\n", encoding="ascii")
        return real_probe(git_repo, ref, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "_bound_direct_ref_probe", detach_head_inside_prepared_window)

    with pytest.raises(verify.GitError, match="checkout changed during.*reconciliation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert git(repo, "rev-parse", captured_branch) != original
    assert verify.rev_parse_head(repo) == original
    assert verify._bound_index_entry(repo, path.name) == original_index


def test_prepared_ref_transaction_redacts_protocol_authority(project):
    repo = project.project
    oid = verify.rev_parse_head(repo)
    secret_ref = "refs/heads/secret ref"
    update = verify._PreparedRefUpdate(secret_ref, oid, oid, lambda _remaining: None)

    with pytest.raises(verify.GitError) as raised:
        verify._run_git(
            ["git", "-C", str(repo), "update-ref", "--stdin"],
            repo,
            prepared_update=update,
        )

    evidence = str(raised.value)
    assert secret_ref not in evidence
    assert oid not in evidence


def test_prepared_ref_transaction_start_failure_changes_no_ref(project):
    repo = project.project
    oid = verify.rev_parse_head(repo)
    ref = git(repo, "symbolic-ref", "HEAD")
    update = verify._PreparedRefUpdate(ref, oid, oid, lambda _remaining: None)

    with pytest.raises(verify.GitError, match="prepared ref transaction failed"):
        verify._run_git(
            ["git", "-C", str(repo), "update-ref", "--stdin", "--invalid-option"],
            repo,
            prepared_update=update,
        )

    assert verify.rev_parse_head(repo) == oid


def test_prepared_ref_transaction_spawn_failure_is_typed_and_chained(project, monkeypatch):
    repo = project.project
    oid = verify.rev_parse_head(repo)
    ref = git(repo, "symbolic-ref", "HEAD")
    cause = OSError(errno.EMFILE, "injected descriptor exhaustion")

    def fail_spawn(*_args, **_kwargs):
        raise cause

    monkeypatch.setattr(verify.subprocess, "Popen", fail_spawn)
    update = verify._PreparedRefUpdate(ref, oid, oid, lambda _remaining: None)
    with pytest.raises(verify.GitSpawnError) as raised:
        verify._run_git(
            ["git", "-C", str(repo), "update-ref", "--stdin"],
            repo,
            prepared_update=update,
        )

    assert raised.value.__cause__ is cause


def test_prepared_ref_transaction_propagates_non_git_validation_fault(project):
    repo = project.project
    oid = verify.rev_parse_head(repo)
    ref = git(repo, "symbolic-ref", "HEAD")
    fault = RuntimeError("non-git validation fault")

    def fail_validation(_remaining):
        raise fault

    update = verify._PreparedRefUpdate(ref, oid, oid, fail_validation)
    with pytest.raises(RuntimeError) as raised:
        verify._run_git(
            ["git", "-C", str(repo), "update-ref", "--stdin"],
            repo,
            prepared_update=update,
        )

    assert raised.value is fault
    assert verify.rev_parse_head(repo) == oid


def test_prepared_ref_transaction_abort_failure_changes_no_ref(project, monkeypatch):
    repo = project.project
    oid = verify.rev_parse_head(repo)
    ref = git(repo, "symbolic-ref", "HEAD")
    real_popen = subprocess.Popen
    children = []

    def record_child(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    def broken_write(_line):
        raise OSError("injected command stream fault")

    def break_abort(_remaining):
        # Break the command stream WITHOUT closing it: closing the pipe hands
        # git EOF, and git aborts and exits on its own — if it does so before
        # the except arm polls it, there is no live transaction left to abort
        # and the injected fault is what propagates (seen on a loaded CI leg).
        # Overriding the wrapper's write keeps git waiting in `prepare` so the
        # abort is attempted and fails, deterministically.
        children[0].stdin.write = broken_write
        raise verify.GitError("injected prepared validation fault")

    monkeypatch.setattr(verify.subprocess, "Popen", record_child)
    update = verify._PreparedRefUpdate(ref, oid, oid, break_abort)
    with pytest.raises(verify.GitError, match="transaction abort failed"):
        verify._run_git(
            ["git", "-C", str(repo), "update-ref", "--stdin"],
            repo,
            prepared_update=update,
        )

    assert verify.rev_parse_head(repo) == oid


def test_commit_path_bound_recovers_lost_commit_acknowledgement(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    real_run_git = verify._run_git
    faulted = []

    def lose_ack_after_commit(cmd, git_repo, **kwargs):
        result = real_run_git(cmd, git_repo, **kwargs)
        if kwargs.get("prepared_update") is not None and not faulted:
            faulted.append(True)
            raise verify._GitCommitIndeterminate("injected acknowledgement loss")
        return result

    monkeypatch.setattr(verify, "_run_git", lose_ack_after_commit)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert faulted == [True]
    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")


def test_commit_path_bound_retries_after_lost_ack_with_unchanged_ref(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    real_run_git = verify._run_git

    def lose_ack_without_commit(cmd, git_repo, **kwargs):
        if kwargs.get("prepared_update") is not None:
            raise verify._GitCommitIndeterminate("injected acknowledgement loss")
        return real_run_git(cmd, git_repo, **kwargs)

    monkeypatch.setattr(verify, "_run_git", lose_ack_without_commit)
    with pytest.raises(verify.GitError, match="lost before ref movement"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )
    assert verify.rev_parse_head(repo) == original

    monkeypatch.setattr(verify, "_run_git", real_run_git)
    assert verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    ) == verify.rev_parse_head(repo)


def test_commit_path_bound_refuses_committed_rival_before_candidate_hooks(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    path.write_text("committed rival ledger\n", encoding="utf-8")
    git(repo, "add", "--", path.name)
    git(repo, "commit", "-q", "-m", "rival ledger")
    rival_head = verify.rev_parse_head(repo)
    path.write_text(accepted, encoding="utf-8")
    marker = repo / "bound-hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\nprintf ran > '{marker}'\n")
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="committed publication target holds rival"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == rival_head
    assert not marker.exists()


def test_commit_path_bound_repairs_index_to_moved_checkout_then_refuses(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    unrelated = repo / "operator.txt"
    unrelated.write_text("staged operator work\n", encoding="utf-8")
    git(repo, "add", "--", unrelated.name)
    # The target-local `reset` runs raw through `_git_env` (DW-400).
    real_git = verify._git_env
    moved = []

    def move_head_during_first_reset(git_repo, *args, **kwargs):
        result = real_git(git_repo, *args, **kwargs)
        if args[:1] == ("reset",) and not moved:
            git(repo, "branch", "index-race", original)
            git(repo, "symbolic-ref", "HEAD", "refs/heads/index-race")
            moved.append(True)
        return result

    monkeypatch.setattr(verify, "_git_env", move_head_during_first_reset)
    with pytest.raises(verify.GitError, match="checkout changed during.*reconciliation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert moved == [True]
    assert verify.rev_parse_head(repo) == original
    assert verify.staged_blob_oid(repo, path.name) == git(repo, "rev-parse", f"{original}:src.txt")
    assert git(repo, "diff", "--cached", "--name-only") == unrelated.name


def test_commit_path_bound_refuses_staged_mode_only_target_change(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    git(repo, "update-index", "--chmod=+x", "--", path.name)

    with pytest.raises(verify.GitError, match="real index holds foreign content"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert git(repo, "ls-files", "-s", "--", path.name).startswith("100755 ")


def test_commit_path_bound_preserves_tracked_executable_target_mode(project):
    repo = project.project
    path = repo / "src.txt"
    git(repo, "update-index", "--chmod=+x", "--", path.name)
    git(repo, "commit", "-q", "-m", "track executable ledger")
    # Match the live exec bit to the committed 100755 (DW-328); Git ignores
    # the bit where core.fileMode is false.
    path.chmod(path.stat().st_mode | 0o111)
    baseline = path.read_text(encoding="utf-8")
    accepted = "accepted executable migration ledger\n"
    path.write_text(accepted, encoding="utf-8")

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    assert git(repo, "ls-tree", published, "--", path.name).startswith("100755 blob ")
    assert git(repo, "ls-files", "-s", "--", path.name).startswith("100755 ")
    assert git(repo, "diff", "--cached", "--name-only") == ""
    if os.name != "nt":
        # The live-bit-matches-index half where core.fileMode is on: the worktree
        # (exec bit included) reads clean against the published index.
        assert git(repo, "status", "--porcelain", "--", path.name) == ""


def test_commit_path_bound_keeps_executable_mode_when_a_hook_re_adds_the_target(project):
    # `--chmod=+x` pins the staged mode, but a pre-commit hook that re-adds the
    # file stages the inode's own mode: the confined writer creates it 0600, so
    # without the exec bit carried onto the inode the hook flips it to 100644.
    repo = project.project
    path = repo / "src.txt"
    git(repo, "update-index", "--chmod=+x", "--", path.name)
    git(repo, "commit", "-q", "-m", "track executable ledger")
    # Match the live exec bit to the committed 100755 (DW-328); Git ignores
    # the bit where core.fileMode is false.
    path.chmod(path.stat().st_mode | 0o111)
    baseline = path.read_text(encoding="utf-8")
    accepted = "accepted executable migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ngit add -- src.txt\n")
    hook.chmod(0o755)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    assert git(repo, "ls-tree", published, "--", path.name).startswith("100755 blob ")


def test_commit_path_bound_rejects_hook_mode_mutation(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ngit update-index --chmod=+x -- src.txt\n")
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="changed the publication target mode"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original


def test_commit_path_bound_refuses_committed_symlink_parent_before_candidate_write(project):
    repo = project.project
    parent = repo / "ledger-parent"
    outside = repo / "outside-target"
    outside.mkdir()
    parent.symlink_to(outside.name)
    git(repo, "add", "--", parent.name)
    git(repo, "commit", "-q", "-m", "track ledger parent symlink")
    parent.unlink()
    parent.mkdir()
    path = parent / "ledger.md"
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")

    with pytest.raises(verify.GitError, match="non-directory committed parent"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text="legacy migration ledger\n",
            baseline_commit=verify.rev_parse_head(repo),
        )

    assert not (outside / "ledger.md").exists()


# DW-324/325/326/331: the detached candidate worktree's hardening.


def _raw_git(repo, *args, env=None, input_bytes=None):
    """A test-owned git spawn that never honours replace refs — the raw view a
    published commit is judged by."""
    proc = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        capture_output=True,
        check=True,
        env=env,
        input=input_bytes,
    )
    return proc.stdout.decode("utf-8").strip()


def _raw_tree_with(repo, base, tmp_dir, changes):
    """The tree of `base` with each `path -> bytes` of `changes` written in,
    built in a throwaway index so the real one is untouched."""
    env = {**os.environ, "GIT_INDEX_FILE": str(tmp_dir / "scratch-index")}
    _raw_git(repo, "read-tree", base, env=env)
    for rel, data in changes.items():
        oid = _raw_git(repo, "hash-object", "-w", "--stdin", input_bytes=data)
        _raw_git(repo, "update-index", "--add", "--cacheinfo", f"100644,{oid},{rel}", env=env)
    return _raw_git(repo, "write-tree", env=env)


def _commit_tree(repo, tree, *parents, message="bound fixture"):
    args = ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    return _raw_git(repo, *args, "-m", message)


def _rewrite_gitfile(gitfile, data):
    """Replace a git-written `.git` gitfile's bytes in place. Git for Windows
    marks it hidden, and Windows refuses to truncate-create (`"wb"`) over a
    hidden file with ERROR_ACCESS_DENIED; opening the existing file does not."""
    with open(gitfile, "r+b") as fh:
        fh.truncate()
        fh.write(data)


def _intercept_candidate_checkout(monkeypatch, after_add):
    """Run `after_add(candidate_root)` right after the candidate `worktree add`
    returns — the window between checkout and the accepted-bytes write."""
    real_git_env = verify._git_env

    def intercept(git_repo, *args, **kwargs):
        result = real_git_env(git_repo, *args, **kwargs)
        if "worktree" in args and "add" in args and result[0] == 0:
            after_add(Path(args[args.index("--detach") + 1]))
        return result

    monkeypatch.setattr(verify, "_git_env", intercept)


@pytest.mark.parametrize("hooks_location", ["git-dir", "configured-hooks-path"])
def test_commit_path_bound_candidate_checkout_runs_no_post_checkout_hook(
    project, tmp_path, hooks_location
):
    """DW-326/401: the candidate `worktree add` and its `read-tree` index
    population run hook-free, so neither `post-checkout` nor the
    `post-index-change` the index write fires runs in the candidate, while the
    candidate commit is still gated by pre-commit. Ablation: drop `-c
    core.hooksPath` from the candidate `read-tree` and `post-index-change` runs.
    (`--no-checkout` alone already keeps `post-checkout` from firing.)"""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    post_checkout = tmp_path / "post-checkout-ran"
    post_index_change = tmp_path / "post-index-change-candidate"
    pre_commit = tmp_path / "pre-commit-ran"
    if hooks_location == "git-dir":
        hooks = repo / ".git" / "hooks"
    else:
        # A repo-configured `core.hooksPath` (husky/lefthook): the command-line
        # `-c` override must still outrank it for the candidate checkout.
        hooks = tmp_path / "configured-hooks"
        hooks.mkdir()
        git(repo, "config", "core.hooksPath", hooks.as_posix())
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\n: > '{post_checkout.as_posix()}'\n")
    hook.chmod(0o755)
    # `post-index-change` also fires for the live checkout's index sync and for
    # the (deliberately hooked) candidate `git add`/`commit`, so it records only
    # a run inside the candidate BEFORE the accepted bytes land there.
    index_hook = hooks / "post-index-change"
    index_hook.write_text(
        "#!/bin/sh\n"
        'case "$(pwd)" in */candidate) '
        f"[ -e src.txt ] || : > '{post_index_change.as_posix()}' ;; esac\n"
    )
    index_hook.chmod(0o755)
    gate = hooks / "pre-commit"
    gate.write_text(f"#!/bin/sh\n: > '{pre_commit.as_posix()}'\n")
    gate.chmod(0o755)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")
    assert not post_checkout.exists()
    assert not post_index_change.exists()
    # Only the checkout is hook-free: the candidate commit is still gated.
    assert pre_commit.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_commit_path_bound_replaces_a_leaf_symlink_left_after_checkout(
    project, tmp_path_factory, monkeypatch
):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    outside = tmp_path_factory.mktemp("outside") / "outside.txt"
    outside.write_bytes(b"outside bytes\n")

    def swap_leaf(candidate_root):
        leaf = candidate_root / "src.txt"
        # The checkout is `--no-checkout` (DW-401), so the leaf is normally
        # absent; a planted link is what the confined writer must replace.
        leaf.unlink(missing_ok=True)
        leaf.symlink_to(outside)

    _intercept_candidate_checkout(monkeypatch, swap_leaf)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert outside.read_bytes() == b"outside bytes\n"
    assert published == verify.rev_parse_head(repo)
    assert git(repo, "ls-tree", published, "--", "src.txt").startswith("100644 blob ")
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_commit_path_bound_refuses_an_ancestor_symlink_left_after_checkout(
    project, tmp_path_factory, monkeypatch
):
    repo = project.project
    ledger_dir = repo / "ledger-dir"
    ledger_dir.mkdir()
    path = ledger_dir / "ledger.md"
    baseline = "legacy migration ledger\n"
    path.write_text(baseline, encoding="utf-8")
    git(repo, "add", "--", "ledger-dir/ledger.md")
    git(repo, "commit", "-q", "-m", "track nested ledger")
    original = verify.rev_parse_head(repo)
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    outside = tmp_path_factory.mktemp("outside-dir")

    def swap_ancestor(candidate_root):
        nested = candidate_root / "ledger-dir"
        # Absent after the `--no-checkout` add (DW-401); cleared if present.
        if nested.is_dir():
            shutil.rmtree(nested)
        nested.symlink_to(outside, target_is_directory=True)

    _intercept_candidate_checkout(monkeypatch, swap_ancestor)
    with pytest.raises(verify.GitError, match="candidate content could not be written"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=original,
        )

    assert list(outside.iterdir()) == []
    assert verify.rev_parse_head(repo) == original


def test_commit_path_bound_builds_on_the_raw_captured_parent(project, tmp_path):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    head = verify.rev_parse_head(repo)
    head_parents = _raw_git(repo, "rev-list", "--parents", "--max-count=1", head).split()[1:]
    smuggled_tree = _raw_tree_with(
        repo, head, tmp_path, {"smuggled.txt": b"smuggled through a replace ref\n"}
    )
    replacement = _commit_tree(repo, smuggled_tree, *head_parents, message="replacement")
    git(repo, "replace", head, replacement)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published is not None
    raw_lineage = _raw_git(repo, "rev-list", "--parents", "--max-count=1", published).split()
    assert raw_lineage == [published, head]
    assert (
        _raw_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", head, published)
        == "src.txt"
    )


@pytest.mark.parametrize(
    ("masked_read", "message"),
    [
        ("parent", "unexpected parent"),
        ("scope", "outside its declared scope"),
        ("ledger", "does not contain the accepted ledger"),
    ],
)
def test_bound_candidate_validation_reads_raw_objects_past_a_replace_ref(
    project, tmp_path, masked_read, message
):
    repo = project.project
    rel = "src.txt"
    baseline = (repo / rel).read_text(encoding="utf-8")
    accepted = "accepted migration ledger\n"
    expected_parent = verify.rev_parse_head(repo)
    accepted_oid = verify.git_normalized_blob_oid_for_bytes(repo, rel, accepted.encode())
    baseline_oid = verify.git_normalized_blob_oid_for_bytes(repo, rel, baseline.encode())
    accepted_tree = _raw_tree_with(repo, expected_parent, tmp_path, {rel: accepted.encode()})
    if masked_read == "parent":
        rival = _commit_tree(repo, f"{expected_parent}^{{tree}}", expected_parent)
        raw = _commit_tree(repo, accepted_tree, rival)
    elif masked_read == "scope":
        wide_tree = _raw_tree_with(
            repo, expected_parent, tmp_path, {rel: accepted.encode(), "extra.txt": b"extra\n"}
        )
        raw = _commit_tree(repo, wide_tree, expected_parent)
    else:
        rival_tree = _raw_tree_with(repo, expected_parent, tmp_path, {rel: b"rival ledger\n"})
        raw = _commit_tree(repo, rival_tree, expected_parent)
    # The replacement is a candidate the validator would accept: exact parent,
    # exact one-path delta, the accepted blob.
    looks_valid = _commit_tree(repo, accepted_tree, expected_parent, message="looks valid")
    verify._validate_bound_candidate(
        repo, looks_valid, expected_parent, rel, accepted_oid, baseline_oid
    )
    git(repo, "replace", raw, looks_valid)

    with pytest.raises(verify._BoundCandidateMismatch, match=message):
        verify._validate_bound_candidate(
            repo, raw, expected_parent, rel, accepted_oid, baseline_oid
        )


# DW-398/399/400: every remaining publication read is raw past a replace ref.


def _replace_rel_on_head_parent(repo, tmp_path, head, rel, data):
    """A replacement for `head`: its raw parents, with `rel` rewritten to `data`."""
    parents = _raw_git(repo, "rev-list", "--parents", "--max-count=1", head).split()[1:]
    tree = _raw_tree_with(repo, head, tmp_path, {rel: data})
    return _commit_tree(repo, tree, *parents, message="replacement")


def test_commit_path_bound_reads_the_raw_baseline_blob_past_a_replace_ref(project):
    """DW-398. The baseline commit really holds rival text; a replace ref maps
    that blob to one reading as `baseline_text`. Ablation: drop the env on the
    baseline `cat-file` and the substitute vouches for the rival blob, so the
    publication overwrites it."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    path.write_text("rival committed ledger\n", encoding="utf-8")
    git(repo, "add", "--", path.name)
    git(repo, "commit", "-q", "-m", "rival ledger")
    rival_head = verify.rev_parse_head(repo)
    rival_blob = _raw_git(repo, "rev-parse", f"{rival_head}:src.txt")
    baseline_blob = _raw_git(
        repo, "hash-object", "-w", "--stdin", input_bytes=baseline.encode("utf-8")
    )
    git(repo, "replace", rival_blob, baseline_blob)
    path.write_text(accepted, encoding="utf-8")

    with pytest.raises(
        verify.GitError, match="accepted baseline does not match the committed baseline"
    ):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=rival_head,
        )

    assert verify.rev_parse_head(repo) == rival_head


def test_accepted_bound_transition_walks_raw_first_parent_ancestry(project, tmp_path):
    """DW-399. Raw HEAD H is a wide commit on P; the exact transition T on P is
    reachable only through `replace H -> R(parent T)`. Ablation: drop the env on
    the `rev-list` and the replaced walk surfaces T, which validates in isolation."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    parent = verify.rev_parse_head(repo)
    (repo / "extra.txt").write_text("wide commit\n", encoding="utf-8")
    git(repo, "add", "--", path.name, "extra.txt")
    git(repo, "commit", "-q", "-m", "wide accepted ledger")
    head = verify.rev_parse_head(repo)
    exact_tree = _raw_tree_with(repo, parent, tmp_path, {"src.txt": accepted.encode("utf-8")})
    transition = _commit_tree(repo, exact_tree, parent, message="exact transition")
    replacement = _commit_tree(repo, f"{head}^{{tree}}", transition, message="replacement")
    git(repo, "replace", head, replacement)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
        baseline_commit=parent,
    )

    assert published is None
    assert verify.rev_parse_head(repo) == head


def test_commit_path_bound_replay_stages_the_raw_entry_past_a_replaced_head(project, tmp_path):
    """DW-400. HEAD is the published transition A, replaced by a same-parent
    commit holding rival text. Ablation: drop the env on the in-loop index
    `reset` and it stages the replacement's entry, which the raw comparison
    refuses on every replay."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )
    assert published is not None
    replacement = _replace_rel_on_head_parent(
        repo, tmp_path, published, "src.txt", b"rival replacement ledger\n"
    )
    git(repo, "replace", published, replacement)

    replayed = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert replayed == published
    raw_blob = _raw_git(repo, "rev-parse", f"{published}:src.txt")
    assert verify.staged_blob_oid(repo, path.name) == raw_blob
    assert verify._bound_index_entry(repo, "src.txt") == verify._bound_tree_entry(
        repo, published, "src.txt"
    )


def test_bound_index_final_repair_stages_the_raw_newest_entry(project, tmp_path, monkeypatch):
    """DW-400, final repair. With four observations only the post-loop repair
    targets `commits[-1]`, which a replace ref maps to rival text. Ablation: drop
    the env on the final `reset` and it stages the rival entry, surfacing
    `synchronization did not match` instead of the non-stabilizing refusal."""
    repo = project.project
    path = repo / "src.txt"
    rel = path.name
    commits = []
    for number in range(4):
        path.write_text(f"moving target {number}\n", encoding="utf-8")
        git(repo, "add", "--", rel)
        git(repo, "commit", "-q", "-m", f"moving target {number}")
        commits.append(verify.rev_parse_head(repo))
    replacement = _replace_rel_on_head_parent(
        repo, tmp_path, commits[-1], rel, b"rival replacement target\n"
    )
    git(repo, "replace", commits[-1], replacement)
    observed_index = verify._bound_index_entry(repo, rel)
    branch = git(repo, "symbolic-ref", "HEAD")
    observations = [verify._BoundCheckoutIdentity(branch, branch, commit) for commit in commits]

    def keep_moving(_repo, *, require_branch=True):
        assert require_branch is False
        return observations.pop(0)

    monkeypatch.setattr(verify, "_bound_checkout_identity", keep_moving)
    expected = verify._BoundCheckoutIdentity(branch, branch, commits[0])
    with pytest.raises(verify.GitError, match="checkout did not stabilize"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert observations == []
    raw_blob = _raw_git(repo, "rev-parse", f"{commits[-1]}:{rel}")
    assert verify.staged_blob_oid(repo, rel) == raw_blob
    assert verify._bound_index_entry(repo, rel) == verify._bound_tree_entry(repo, commits[-1], rel)


def test_commit_path_bound_clean_probe_reads_raw_head_past_a_replace_ref(
    project, tmp_path, monkeypatch
):
    """DW-399. Raw HEAD already holds the accepted ledger (no exact transition), and a
    replace ref maps HEAD to rival text at the target. Ablation: drop the env on
    `path_clean` and the replaced status answers dirty, reaching the candidate."""
    repo, path, baseline, accepted = _bound_clean_inputs(project)
    head = verify.rev_parse_head(repo)
    replacement = _replace_rel_on_head_parent(
        repo, tmp_path, head, "src.txt", b"rival replacement ledger\n"
    )
    git(repo, "replace", head, replacement)
    _no_candidate_worktree(monkeypatch)

    assert (
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )
        is None
    )
    assert verify.rev_parse_head(repo) == head


def test_commit_path_bound_non_tree_ancestor_probe_reads_raw_head(project, tmp_path):
    """DW-399. A replace ref maps HEAD to a commit where the nested ledger's parent
    directory is a blob. Ablation: drop the env forwarded to
    `path_has_non_tree_ancestor_at_revision` and the publication refuses with
    `non-directory committed parent`."""
    repo = project.project
    ledger_dir = repo / "ledger-dir"
    ledger_dir.mkdir()
    path = ledger_dir / "ledger.md"
    baseline = "legacy migration ledger\n"
    path.write_text(baseline, encoding="utf-8")
    git(repo, "add", "--", "ledger-dir/ledger.md")
    git(repo, "commit", "-q", "-m", "track nested ledger")
    original = verify.rev_parse_head(repo)
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")

    env = {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "scratch-index")}
    _raw_git(repo, "read-tree", original, env=env)
    _raw_git(repo, "update-index", "--force-remove", "--", "ledger-dir/ledger.md", env=env)
    blob = _raw_git(repo, "hash-object", "-w", "--stdin", input_bytes=b"not a directory\n")
    _raw_git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},ledger-dir", env=env)
    flattened = _raw_git(repo, "write-tree", env=env)
    parents = _raw_git(repo, "rev-list", "--parents", "--max-count=1", original).split()[1:]
    replacement = _commit_tree(repo, flattened, *parents, message="replacement")
    git(repo, "replace", original, replacement)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
        baseline_commit=original,
    )

    assert published is not None
    assert published == verify.rev_parse_head(repo)
    assert _raw_git(repo, "rev-list", "--parents", "--max-count=1", published).split() == [
        published,
        original,
    ]
    assert _raw_git(repo, "show", f"{published}:ledger-dir/ledger.md") == accepted.rstrip("\n")


def test_commit_path_bound_candidate_commit_builds_on_raw_head_past_a_replace_ref(
    project, tmp_path
):
    """DW-331, the candidate commit. A replace ref maps the captured HEAD to a
    same-parent commit whose tree already holds the accepted text. Ablation: drop
    the env on the candidate `git commit` and it compares the index to the
    replacement's tree, answers "nothing to commit", and every publication fails
    with `candidate commit failed`."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    head = verify.rev_parse_head(repo)
    replacement = _replace_rel_on_head_parent(
        repo, tmp_path, head, "src.txt", accepted.encode("utf-8")
    )
    git(repo, "replace", head, replacement)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published is not None
    assert published == verify.rev_parse_head(repo)
    raw_lineage = _raw_git(repo, "rev-list", "--parents", "--max-count=1", published).split()
    assert raw_lineage == [published, head]
    assert _raw_git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")


def _fail_candidate_cleanup(monkeypatch, fault):
    real_git = verify._git

    def failing_remove(git_repo, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            if fault == "raise":
                raise verify.GitError("injected cleanup timeout")
            return 1, "injected cleanup fault"
        return real_git(git_repo, *args, **kwargs)

    monkeypatch.setattr(verify, "_git", failing_remove)


@pytest.mark.parametrize("fault", ["rc", "raise"])
def test_commit_path_bound_notes_a_cleanup_fault_on_the_propagating_error(
    project, monkeypatch, fault
):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _fail_candidate_cleanup(monkeypatch, fault)

    with pytest.raises(verify.GitError, match="candidate commit failed") as raised:
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    notes = getattr(raised.value, "__notes__", [])
    assert any("candidate cleanup also failed" in note for note in notes)
    assert verify.rev_parse_head(repo) == original
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("fault", ["rc", "raise"])
def test_commit_path_bound_raises_and_prunes_a_cleanup_only_fault(project, monkeypatch, fault):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    _fail_candidate_cleanup(monkeypatch, fault)

    with pytest.raises(verify.GitError, match="detached candidate cleanup failed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) != original
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


# DW-402/403/404: candidate worktree cleanup and confined parent creation.


@pytest.mark.parametrize("fault", ["rc", "timeout"])
def test_commit_path_bound_prunes_a_candidate_add_that_fails_after_registering(
    project, monkeypatch, fault
):
    """DW-402: a `worktree add` that registers its entry and then exits non-zero
    or times out still has that entry pruned. Ablation: stop setting
    `cleanup_fault` on an add failure and the stale entry stays listed."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    real_git_env = verify._git_env

    def failing_add(git_repo, *args, **kwargs):
        result = real_git_env(git_repo, *args, **kwargs)
        if "worktree" in args and "add" in args:
            assert result[0] == 0  # the entry really is registered
            if fault == "timeout":
                raise verify.GitTimeoutError("injected candidate add timeout")
            return 1, "injected"
        return result

    monkeypatch.setattr(verify, "_git_env", failing_add)
    expected = verify.GitTimeoutError if fault == "timeout" else verify.GitError
    match = "injected candidate add timeout" if fault == "timeout" else "candidate checkout failed"
    with pytest.raises(expected, match=match) as raised:
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    notes = getattr(raised.value, "__notes__", [])
    assert not any("temporary directory was left" in note for note in notes)
    assert verify.rev_parse_head(repo) == original
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def _stick_candidate_temp_rmtree(monkeypatch):
    """Make `TemporaryDirectory`'s rmtree of the candidate temp directory (the
    one holding `no-hooks`) fail with a non-permission `OSError`, reported to
    the handler it passes exactly as a real rmtree would: from inside an
    `except` block, through `onexc` (3.12+) or `onerror` (3.11). Returns the
    list the stuck directories are appended to.

    Debian/Ubuntu's CPython patches `tempfile` to bind `_rmtree =
    _shutil.rmtree` at import, so `TemporaryDirectory` never sees a later
    `shutil.rmtree` patch there; that binding is replaced too when present."""
    real_rmtree = shutil.rmtree
    stuck: list[Path] = []

    def stuck_rmtree(target, *args, **kwargs):
        if not (Path(target) / "no-hooks").is_dir():
            return real_rmtree(target, *args, **kwargs)
        stuck.append(Path(target))
        fault = OSError(errno.EBUSY, "injected busy temp directory", str(target))
        try:
            raise fault
        except OSError:
            if kwargs.get("onexc") is not None:
                kwargs["onexc"](os.rmdir, target, fault)
            elif kwargs.get("onerror") is not None:
                kwargs["onerror"](os.rmdir, target, sys.exc_info())
            else:
                raise
        return None

    monkeypatch.setattr(shutil, "rmtree", stuck_rmtree)
    if getattr(tempfile, "_rmtree", None) is real_rmtree:
        monkeypatch.setattr(tempfile, "_rmtree", stuck_rmtree)
    return stuck


def test_commit_path_bound_keeps_the_cleanup_error_when_the_temp_dir_sticks(project, monkeypatch):
    """DW-403: a failed `worktree remove` whose checkout then cannot be deleted
    still raises the typed cleanup `GitError`, with a note naming the surviving
    temporary directory. Ablation: drop `ignore_cleanup_errors=True` and the
    rmtree `OSError` replaces the `GitError`; drop the note arm and the leftover
    goes unnamed."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    _fail_candidate_cleanup(monkeypatch, "rc")
    stuck: list[Path] = []

    try:
        with monkeypatch.context() as m:
            stuck = _stick_candidate_temp_rmtree(m)
            with pytest.raises(
                verify.GitError, match="detached candidate cleanup failed"
            ) as raised:
                verify.commit_path_bound(
                    repo,
                    "chore: bound ledger",
                    path,
                    accepted_text=accepted,
                    baseline_text=baseline,
                )
        assert len(stuck) == 1
        notes = getattr(raised.value, "__notes__", [])
        assert any(
            "temporary directory was left" in note and str(stuck[0]) in note for note in notes
        )
    finally:
        for leftover in stuck:
            shutil.rmtree(leftover, ignore_errors=True)
        git(repo, "worktree", "prune")


def test_commit_path_bound_tolerates_a_stuck_temp_dir_after_publishing(project, monkeypatch):
    """DW-403: once the candidate is published and its worktree removed, a temp
    directory that cannot be deleted is tolerated — the published commit is
    truthful. Ablation: drop `ignore_cleanup_errors=True` and the rmtree
    `OSError` fails a successful publication."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    stuck: list[Path] = []

    try:
        with monkeypatch.context() as m:
            stuck = _stick_candidate_temp_rmtree(m)
            published = verify.commit_path_bound(
                repo,
                "chore: bound ledger",
                path,
                accepted_text=accepted,
                baseline_text=baseline,
            )
        assert len(stuck) == 1
    finally:
        for leftover in stuck:
            shutil.rmtree(leftover, ignore_errors=True)

    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def _nested_bound_publish_inputs(project, rel):
    """A tracked ledger at nested `rel`, committed, with the accepted text live."""
    repo = project.project
    path = repo / rel
    path.parent.mkdir(parents=True)
    baseline = "legacy migration ledger\n"
    path.write_text(baseline, encoding="utf-8")
    git(repo, "add", "--", rel)
    git(repo, "commit", "-q", "-m", "track nested ledger")
    original = verify.rev_parse_head(repo)
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    return repo, path, baseline, accepted, original


def _select_candidate_parent_arm(monkeypatch, arm):
    if arm == "fallback":
        monkeypatch.setattr(verify, "DIR_FD_ANCHORED_WRITES", False)
        monkeypatch.setattr(verify, "WIN32_HANDLE_PARENTS", False)
    elif not (verify.DIR_FD_ANCHORED_WRITES or verify.WIN32_HANDLE_PARENTS):
        pytest.skip("host has no handle-anchored parent creation")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize("arm", ["anchored", "fallback"])
def test_commit_path_bound_creates_no_parent_through_a_redirected_ancestor(
    project, tmp_path_factory, monkeypatch, arm
):
    """DW-404: a candidate ancestor swapped for a link to an outside directory
    refuses before any missing parent is created through it. Ablation: restore
    `candidate_path.parent.mkdir(parents=True, exist_ok=True)` and `inner` is
    created inside the outside directory."""
    repo, path, baseline, accepted, original = _nested_bound_publish_inputs(
        project, "outer/inner/ledger.md"
    )
    outside = tmp_path_factory.mktemp("outside-dir")
    _select_candidate_parent_arm(monkeypatch, arm)

    def swap_ancestor(candidate_root):
        outer = candidate_root / "outer"
        # Absent after the `--no-checkout` add (DW-401); cleared if present.
        if outer.is_dir():
            shutil.rmtree(outer)
        outer.symlink_to(outside, target_is_directory=True)

    _intercept_candidate_checkout(monkeypatch, swap_ancestor)
    with pytest.raises(verify.GitError, match="candidate content could not be written"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=original,
        )

    assert list(outside.iterdir()) == []
    assert verify.rev_parse_head(repo) == original


@pytest.mark.parametrize("arm", ["anchored", "fallback"])
def test_commit_path_bound_recreates_a_missing_candidate_parent(project, monkeypatch, arm):
    """DW-404: the confined parent creation still recreates a plain missing
    candidate parent, so publication succeeds. Since DW-401 the `--no-checkout`
    add leaves every parent missing, so this is the ordinary publication path."""
    repo, path, baseline, accepted, original = _nested_bound_publish_inputs(
        project, "ledger-dir/ledger.md"
    )
    _select_candidate_parent_arm(monkeypatch, arm)
    missing = []

    def observe_parent(candidate_root):
        missing.append(not os.path.lexists(candidate_root / "ledger-dir"))

    _intercept_candidate_checkout(monkeypatch, observe_parent)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
        baseline_commit=original,
    )

    assert missing == [True]
    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", "--format=", "--name-only", published) == "ledger-dir/ledger.md"
    assert git(repo, "show", f"{published}:ledger-dir/ledger.md") == accepted.rstrip("\n")


def _swap_candidate_root(candidate_root, outside):
    """Replace the candidate worktree root with a link to ``outside`` (DW-338)."""
    candidate_root.rename(candidate_root.with_name("candidate-aside"))
    candidate_root.symlink_to(outside, target_is_directory=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize(
    "swap_point", ["before-pin", "after-pin", "before-parents", "before-write"]
)
@pytest.mark.parametrize("arm", ["anchored", "fallback"])
def test_commit_path_bound_refuses_a_candidate_root_swapped_for_a_link(
    project, tmp_path_factory, monkeypatch, arm, swap_point
):
    """DW-338: the engine-minted candidate root is pinned once after `worktree
    add`. A root that is already a link at the pin is refused (`before-pin`); one
    swapped right after the pin is refused by the re-check before the index
    population (`after-pin`, DW-425); one swapped after the index population is
    refused by the parent creation (`before-parents`) or by the confined writer
    (`before-write`, the outside tree carrying the same subpath so only the
    root pin can refuse). Nothing lands outside, HEAD stays.

    Ablations, each failing its rows: drop the `candidate_identity is None`
    refusal (`before-pin` — parents are created in `outside`); drop
    `root_identity=` to `_make_candidate_parents` or its path-arm
    `_root_still_pinned` check (`before-parents`); drop `root_identity=` to
    `atomic_write_bytes_confined` (`before-write` — `ledger.md` lands outside);
    drop the cleanup's `candidate_identity is None` skip (`before-pin` — the
    remove runs on the linked root). `after-pin` is pinned by message in the
    DW-425 test below."""
    repo, path, baseline, accepted, original = _nested_bound_publish_inputs(
        project, "outer/inner/ledger.md"
    )
    outside = tmp_path_factory.mktemp("outside-root")
    _select_candidate_parent_arm(monkeypatch, arm)
    swapped = []

    def swap(candidate_root):
        _swap_candidate_root(candidate_root, outside)
        swapped.append(True)

    removes = None
    if swap_point == "before-pin":
        removes = _record_worktree_removes(monkeypatch)
        _intercept_candidate_checkout(monkeypatch, swap)
    elif swap_point == "after-pin":
        real_pin = verify.pinned_root_identity

        def pin_then_swap(root):
            identity = real_pin(root)
            swap(root)
            return identity

        monkeypatch.setattr(verify, "pinned_root_identity", pin_then_swap)
    elif swap_point == "before-parents":
        real_git_env = verify._git_env

        def read_tree_then_swap(git_repo, *args, **kwargs):
            result = real_git_env(git_repo, *args, **kwargs)
            if "read-tree" in args:
                swap(Path(git_repo))
            return result

        monkeypatch.setattr(verify, "_git_env", read_tree_then_swap)
    else:
        (outside / "outer" / "inner").mkdir(parents=True)
        real_parents = verify._make_candidate_parents

        def parents_then_swap(root, parent, **kwargs):
            real_parents(root, parent, **kwargs)
            swap(root)

        monkeypatch.setattr(verify, "_make_candidate_parents", parents_then_swap)

    with pytest.raises(verify.GitError) as raised:
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=original,
        )

    assert swapped
    written = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))
    expected = ["outer", "outer/inner"] if swap_point == "before-write" else []
    assert written == expected
    assert verify.rev_parse_head(repo) == original
    if swap_point == "before-pin":
        # A root never pinned is never handed to `worktree remove` (DW-425).
        notes = getattr(raised.value, "__notes__", [])
        assert any("never pinned; worktree remove skipped" in note for note in notes)
        assert removes == []
        assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_commit_path_bound_refuses_a_candidate_parent_swapped_for_a_link_holding_a_real_root(
    project, tmp_path, monkeypatch
):
    """DW-446: the candidate is pinned at its mint (right after `worktree add`) and
    that pin is HELD for its one-call lifetime, so it needs no persisted record. Its
    `TemporaryDirectory` parent swapped after the pin for a link to a tree holding a
    REAL `candidate/` (a full copy, `.git` gitfile included) makes the candidate path
    reach a real, non-link directory — a fresh `lstat` of it accepts that tree — but
    the re-check compares against the held pin and refuses. Nothing is written into
    the outside copy, HEAD stays.

    Ablation: make `platform_util._root_still_pinned` accept any fresh non-link
    `lstat` (re-take the pin at each re-check) and this reddens — the root
    re-checks pass the outside candidate and the call goes on to fail elsewhere."""
    import tempfile

    temp_base = tmp_path / "tmp"
    temp_base.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_base))
    repo, path, baseline, accepted, original = _nested_bound_publish_inputs(
        project, "outer/inner/ledger.md"
    )
    outside = tmp_path / "outside"
    real_pin = verify.pinned_root_identity
    swapped: list[Path] = []
    snapshot: list[str] = []

    def pin_then_swap_parent(root):
        identity = real_pin(root)
        if root.name == "candidate" and not swapped:
            parent = root.parent
            shutil.copytree(parent, outside, symlinks=True)
            parent.rename(parent.with_name(parent.name + "-aside"))
            parent.symlink_to(outside, target_is_directory=True)
            assert root.is_dir() and not root.is_symlink()  # the premise
            swapped.append(parent)
            snapshot.extend(sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")))
        return identity

    monkeypatch.setattr(verify, "pinned_root_identity", pin_then_swap_parent)

    with pytest.raises(verify.GitError, match="replaced"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=original,
        )

    assert swapped
    written = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))
    assert written == snapshot  # nothing created in the outside candidate
    assert verify.rev_parse_head(repo) == original


# DW-401/420/425: filter-free candidate checkout, root re-checks, handle-anchored
# win32 parent creation.


def test_commit_path_bound_candidate_checkout_runs_no_smudge_filter(project, tmp_path, monkeypatch):
    """DW-401: the candidate `worktree add` is `--no-checkout` and its index is
    filled by `read-tree` without `-u`, so a repo-configured smudge driver never
    runs, while the published blob and the rest of the tree are exactly right,
    and the candidate `git add` still applies the clean driver. Ablation: drop
    `--no-checkout` and the smudge marker is written; a candidate `git add`
    that stopped cleaning appends no `candidate` line to the clean record."""
    repo = project.project
    marker = tmp_path / "smudge-ran"
    cleaned_in = tmp_path / "clean-ran-in"
    git(repo, "config", "filter.recorder.smudge", f": > '{marker.as_posix()}'; cat")
    git(repo, "config", "filter.recorder.clean", f"pwd >> '{cleaned_in.as_posix()}'; cat")
    (repo / ".gitattributes").write_text("* filter=recorder\n", encoding="utf-8")
    git(repo, "add", "--", ".gitattributes")
    git(repo, "commit", "-q", "-m", "route tracked files through a smudge recorder")
    marker.unlink(missing_ok=True)
    cleaned_in.unlink(missing_ok=True)
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    # Only the lines the candidate `git add` itself appends: a later candidate
    # `git commit` may re-clean a racily-clean target and would mask a lost filter.
    cleaned_by_add = []
    real_git = verify._git

    def observe_add(git_repo, *args, **kwargs):
        if args[:1] != ("add",):
            return real_git(git_repo, *args, **kwargs)
        before = cleaned_in.read_text(encoding="utf-8") if cleaned_in.exists() else ""
        result = real_git(git_repo, *args, **kwargs)
        after = cleaned_in.read_text(encoding="utf-8") if cleaned_in.exists() else ""
        cleaned_by_add.extend(after[len(before) :].splitlines())
        return result

    monkeypatch.setattr(verify, "_git", observe_add)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    assert not marker.exists()
    # The candidate `git add` still cleans: with no `.gitattributes` on disk the
    # checkin attributes fall back to the index.
    assert any(line.rstrip("/").endswith("candidate") for line in cleaned_by_add)
    accepted_oid = git(repo, "hash-object", "--", "src.txt")
    assert git(repo, "rev-parse", f"{published}:src.txt") == accepted_oid
    assert git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", original, published) == (
        "src.txt"
    )


def _candidate_tree(candidate_root):
    """Every entry under the candidate root, relative and sorted. A linked
    worktree's `.git` is a gitdir FILE, so it is listed like any other file."""
    found = []
    for dirpath, dirs, files in os.walk(candidate_root):
        base = Path(dirpath).relative_to(candidate_root)
        found.extend((base / name).as_posix() for name in [*dirs, *files])
    return sorted(found)


def test_commit_path_bound_candidate_holds_only_the_target(project, monkeypatch):
    """DW-401: the candidate worktree holds only `.git` after the add, and only
    the target path (with its parents) once the confined write lands. Ablation:
    drop `--no-checkout` and every tracked file is listed after the add."""
    repo, path, baseline, accepted, original = _nested_bound_publish_inputs(
        project, "outer/inner/ledger.md"
    )
    seen = {}
    _intercept_candidate_checkout(
        monkeypatch, lambda root: seen.setdefault("after-add", _candidate_tree(root))
    )
    real_git = verify._git

    def observe_add(git_repo, *args, **kwargs):
        if args[:1] == ("add",):
            seen["before-stage"] = _candidate_tree(Path(git_repo))
        return real_git(git_repo, *args, **kwargs)

    monkeypatch.setattr(verify, "_git", observe_add)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
        baseline_commit=original,
    )

    assert published == verify.rev_parse_head(repo)
    assert seen["after-add"] == [".git"]
    assert seen["before-stage"] == [
        ".git",
        "outer",
        "outer/inner",
        "outer/inner/ledger.md",
    ]
    assert git(repo, "show", "--format=", "--name-only", published) == "outer/inner/ledger.md"


def _outside_repo(tmp_path_factory):
    """A separate repository the swapped candidate root points at: a git call
    that follows the link would stage or commit here."""
    outside = tmp_path_factory.mktemp("outside-repo")
    git(outside, "init", "-q")
    (outside / "keep.txt").write_text("outside\n", encoding="utf-8")
    git(outside, "add", "--", "keep.txt")
    git(outside, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "outside")
    return outside


def _record_worktree_removes(monkeypatch):
    removes = []
    real_git = verify._git

    def recording(git_repo, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            removes.append(args)
        return real_git(git_repo, *args, **kwargs)

    monkeypatch.setattr(verify, "_git", recording)
    return removes


_CANDIDATE_POINTS = [
    "before-pin",
    "before-read-tree",
    "before-add",
    "before-index-read",
    "before-commit",
    "before-rev-parse",
]


def _at_candidate_point(monkeypatch, point, act):
    """Run `act(candidate_root)` at one point of the candidate flow: right after
    `worktree add` (`before-pin`), right after the root pin (`after-root-pin`,
    between it and the gitfile pin), right after the gitfile pin
    (`before-read-tree`), or at the DW-425 re-check hooks before `git add`, the
    staged-entry read, `git commit` and the candidate `rev-parse`."""
    if point == "before-pin":
        _intercept_candidate_checkout(monkeypatch, act)
    elif point == "after-root-pin":
        real_root_pin = verify.pinned_root_identity

        def root_pin_then_act(root):
            identity = real_root_pin(root)
            act(root)
            return identity

        monkeypatch.setattr(verify, "pinned_root_identity", root_pin_then_act)
    elif point == "before-read-tree":
        real_pin = verify._pin_candidate_gitfile

        def pin_then_act(repo_root, root, *rest):
            pin = real_pin(repo_root, root, *rest)
            act(root)
            return pin

        monkeypatch.setattr(verify, "_pin_candidate_gitfile", pin_then_act)
    elif point == "before-add":
        real_write = verify.atomic_write_bytes_confined

        def write_then_act(target, data, **kwargs):
            real_write(target, data, **kwargs)
            act(kwargs["confine_root"])

        monkeypatch.setattr(verify, "atomic_write_bytes_confined", write_then_act)
    elif point == "before-index-read":
        real_git = verify._git

        def add_then_act(git_repo, *args, **kwargs):
            result = real_git(git_repo, *args, **kwargs)
            if args[:1] == ("add",):
                act(Path(git_repo))
            return result

        monkeypatch.setattr(verify, "_git", add_then_act)
    elif point == "before-commit":
        real_entry = verify._bound_index_entry

        def entry_then_act(git_repo, rel):
            result = real_entry(git_repo, rel)
            if Path(git_repo).name == "candidate":
                act(Path(git_repo))
            return result

        monkeypatch.setattr(verify, "_bound_index_entry", entry_then_act)
    else:
        assert point == "before-rev-parse"
        real_git_env = verify._git_env

        def commit_then_act(git_repo, *args, **kwargs):
            result = real_git_env(git_repo, *args, **kwargs)
            if args[:1] == ("commit",):
                act(Path(git_repo))
            return result

        monkeypatch.setattr(verify, "_git_env", commit_then_act)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize(
    "swap_point",
    [
        "after-root-pin",
        "before-read-tree",
        "before-add",
        "before-index-read",
        "before-commit",
        "before-rev-parse",
    ],
)
def test_commit_path_bound_rechecks_the_candidate_root_before_each_git_call(
    project, tmp_path_factory, monkeypatch, swap_point
):
    """DW-425: the pinned candidate root is re-checked before every later git
    call on it. A root swapped for a link to another repository right before
    the index population, `git add`, the staged-entry read, `git commit` or the
    candidate `rev-parse` refuses with a typed `GitError`; nothing runs in the
    other repository, HEAD stays, cleanup skips `worktree remove` and the
    registration is pruned. A root swapped between the root pin and the gitfile
    pin (`after-root-pin`, DW-442) refuses as a replaced root too, not as a
    foreign gitfile read through the link — ablate the root re-check in
    `_pin_candidate_gitfile` and that row's message changes.

    Ablation: drop the matching `_require_pinned_candidate` call and its row
    fails — the refusal message changes (the git call runs in `outside`, e.g.
    `before-commit` finds nothing staged there and fails as "candidate commit
    failed"). Drop the cleanup pin
    check and `worktree remove` runs on the swapped path."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    outside = _outside_repo(tmp_path_factory)
    outside_head = verify.rev_parse_head(outside)
    swapped = []

    def swap(candidate_root):
        _swap_candidate_root(candidate_root, outside)
        swapped.append(True)

    removes = _record_worktree_removes(monkeypatch)
    _at_candidate_point(monkeypatch, swap_point, swap)

    with pytest.raises(verify.GitError, match="candidate checkout root was replaced") as raised:
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert swapped
    notes = getattr(raised.value, "__notes__", [])
    assert any("worktree remove skipped" in note for note in notes)
    assert removes == []
    assert verify.rev_parse_head(repo) == original
    assert verify.rev_parse_head(outside) == outside_head
    assert git(outside, "status", "--porcelain") == ""
    assert sorted(p.name for p in outside.iterdir()) == [".git", "keep.txt"]
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("rewrite_point", _CANDIDATE_POINTS)
def test_commit_path_bound_refuses_a_rewritten_candidate_gitfile(
    project, tmp_path_factory, monkeypatch, rewrite_point
):
    """DW-442: git picks the candidate's repository from its `.git` gitfile, so
    the gitfile is pinned beside the root. One rewritten to name another
    repository's gitdir right after `worktree add` is refused at the pin (it
    names no directory under this repo's `<git-common-dir>/worktrees/`); one
    rewritten after the pin is refused by the re-check before the index
    population, `git add`, the staged-entry read, `git commit` or the candidate
    `rev-parse`. Nothing lands in the other repository (HEAD, index bytes,
    status), this repo's HEAD stays, and the registration is pruned (git refuses
    `worktree remove` on a gitfile that does not point back). No links, so it
    runs on win32 too.

    Ablations, each failing its row on the refusal message: the `before-pin`
    row is refused twice over (no `worktrees/` location, no back-pointer in
    `outside`), so only dropping both of those pin checks fails it — `read-tree`
    runs against `outside` and fails there (each alone is isolated by a
    `..._naming_no_candidate_admin_dir` row); drop the gitfile half of
    `_require_pinned_candidate` (every other row — the next candidate git call
    runs against `outside`, e.g. `before-add` stages into its index and fails
    later as "candidate commit failed")."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    outside = _outside_repo(tmp_path_factory)
    outside_head = verify.rev_parse_head(outside)
    outside_index = (outside / ".git" / "index").read_bytes()
    rewritten = []

    def rewrite(candidate_root):
        _rewrite_gitfile(
            candidate_root / ".git", f"gitdir: {(outside / '.git').as_posix()}\n".encode()
        )
        rewritten.append(True)

    _at_candidate_point(monkeypatch, rewrite_point, rewrite)
    expected = (
        "gitfile .* does not name a worktree of"
        if rewrite_point == "before-pin"
        else "candidate checkout gitfile was rewritten"
    )

    with pytest.raises(verify.GitError, match=expected):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert rewritten
    assert verify.rev_parse_head(repo) == original
    assert verify.rev_parse_head(outside) == outside_head
    assert (outside / ".git" / "index").read_bytes() == outside_index
    assert git(outside, "status", "--porcelain") == ""
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def _gitfile_target(gitfile):
    """The admin dir a worktree gitfile's `gitdir:` line names, as a Path."""
    value = gitfile.read_bytes()[len(b"gitdir: ") :].rstrip(b"\r\n")
    return gitfile.parent / os.fsdecode(value)


@pytest.mark.parametrize(
    "forgery",
    ["dotdot", "linked-admin", "sibling", "foreign", "foreign-commondir", "nul-byte", "no-prefix"],
)
def test_commit_path_bound_pin_refuses_a_gitfile_naming_no_candidate_admin_dir(
    project, tmp_path_factory, monkeypatch, forgery
):
    """DW-442: right after `worktree add`, the pin accepts only a gitfile whose
    `gitdir:` names a real directory directly under this repo's `worktrees/`
    whose `gitdir` back-pointer names this candidate's `.git` and whose
    `commondir` names this repo's common dir. Each row plants
    whatever else it needs so that only one guard stands between the forgery
    and the candidate git calls:

    - `dotdot` names `worktrees/..` (this repo's own gitdir, back-pointer
      planted) — ablate the `..` name guard and the candidate calls run against
      this repo's own gitdir (the refusal becomes a later ref-transaction
      failure);
    - `linked-admin` names `worktrees/evil`, a symlink to another repository's
      gitdir (back-pointer planted there; POSIX symlinks) — ablate the
      `pinned_root_identity` link guard and git runs against `outside`; the
      link stays planted through cleanup, so it also holds DW-494's guard on
      the cleanup `worktree remove` and `worktree prune`;
    - `sibling` names a real sibling linked worktree's admin dir — ablate the
      back-pointer check and the candidate calls run in the sibling's admin dir
      and publication goes through (only cleanup fails);
    - `foreign` names another repository's gitdir directly, with a back-pointer
      and a `commondir` naming this repo's common dir planted there — ablate
      the `worktrees/` location check and `read-tree` writes `outside`'s
      index;
    - `foreign-commondir` names a real admin dir planted under `worktrees/`
      whose back-pointer names the candidate but whose `commondir` names
      another repository's gitdir — ablate the `commondir` check and git takes
      its objects and refs from `outside` (`read-tree` fails there);
    - `nul-byte` holds a NUL in the value — ablate the `ValueError` conversion
      and an untyped `ValueError` escapes;
    - `no-prefix` spells the prefix `GITDIR: ` before the real admin dir —
      ablate the prefix check and the pin passes, leaving git's own parse to
      fail `read-tree`.

    Every row refuses with the typed "does not name a worktree of" `GitError`,
    and nothing moves: this repo's HEAD and index, the other repository's HEAD,
    index and status, the sibling's HEAD and index."""
    if forgery == "linked-admin" and sys.platform == "win32":
        pytest.skip("POSIX symlinks")
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    outside = _outside_repo(tmp_path_factory)
    outside_head = verify.rev_parse_head(outside)
    outside_index = (outside / ".git" / "index").read_bytes()
    sibling = None
    if forgery == "sibling":
        sibling = tmp_path_factory.mktemp("sibling-parent") / "sibling"
        git(repo, "worktree", "add", "-q", "--detach", str(sibling), "HEAD")
    sibling_head = verify.rev_parse_head(sibling) if sibling else None
    sibling_admin = _gitfile_target(sibling / ".git") if sibling else None
    sibling_index = (sibling_admin / "index").read_bytes() if sibling_admin else None
    seen = {}

    def forge(candidate_root):
        gitfile = candidate_root / ".git"
        admin = _gitfile_target(gitfile)
        worktrees = admin.parent
        seen["repo-index"] = (repo / ".git" / "index").read_bytes()
        back = f"{gitfile.as_posix()}\n"
        if forgery == "dotdot":
            (worktrees.parent / "gitdir").write_text(back, encoding="utf-8")
            value = f"{worktrees.as_posix()}/.."
        elif forgery == "linked-admin":
            (outside / ".git" / "gitdir").write_text(back, encoding="utf-8")
            (worktrees / "evil").symlink_to(outside / ".git", target_is_directory=True)
            value = f"{worktrees.as_posix()}/evil"
        elif forgery == "sibling":
            value = sibling_admin.as_posix()
        elif forgery == "foreign":
            (outside / ".git" / "gitdir").write_text(back, encoding="utf-8")
            (outside / ".git" / "commondir").write_text(
                f"{worktrees.parent.as_posix()}\n", encoding="utf-8"
            )
            value = (outside / ".git").as_posix()
        elif forgery == "foreign-commondir":
            evil = worktrees / "evil"
            evil.mkdir()
            (evil / "gitdir").write_text(back, encoding="utf-8")
            (evil / "commondir").write_text(f"{(outside / '.git').as_posix()}\n", encoding="utf-8")
            (evil / "HEAD").write_bytes((admin / "HEAD").read_bytes())
            value = evil.as_posix()
        elif forgery == "nul-byte":
            value = f"{worktrees.as_posix()}/cand\x00idate"
        else:
            _rewrite_gitfile(gitfile, f"GITDIR: {admin.as_posix()}\n".encode())
            return
        _rewrite_gitfile(gitfile, f"gitdir: {value}\n".encode())

    _intercept_candidate_checkout(monkeypatch, forge)
    if forgery == "foreign-commondir":
        # With the back-pointer planted, the cleanup's `worktree remove --force`
        # resolves the candidate path to the real `evil` entry, validates it,
        # and deletes that admin dir, leaving the real entry unpruned. That is
        # the unchanged cleanup flow, not the pin, so undo the plant before it
        # runs and observe only the candidate calls.
        real_git = verify._git

        def unplant_then_git(git_repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                for evil in Path(git_repo).glob(".git/worktrees/evil"):
                    shutil.rmtree(evil)
                (outside / ".git" / "gitdir").unlink(missing_ok=True)
            return real_git(git_repo, *args, **kwargs)

        monkeypatch.setattr(verify, "_git", unplant_then_git)

    try:
        with pytest.raises(verify.GitError, match="gitfile .* does not name a worktree of") as info:
            verify.commit_path_bound(
                repo,
                "chore: bound ledger",
                path,
                accepted_text=accepted,
                baseline_text=baseline,
            )
    finally:
        (outside / ".git" / "gitdir").unlink(missing_ok=True)
        (outside / ".git" / "commondir").unlink(missing_ok=True)

    if forgery == "linked-admin":
        # DW-494: the `evil` link stays planted through cleanup. Git follows it
        # during `worktree remove --force` (its back-pointer claims the
        # candidate) and during `worktree prune`, emptying `outside/.git`, so
        # both are skipped and named on the refusal — ablate either guard and
        # the `outside` asserts below fail. The manual recovery then clears the
        # left-over registration.
        evil = repo / ".git" / "worktrees" / "evil"
        assert (outside / ".git" / "HEAD").is_file()
        assert verify.rev_parse_head(outside) == outside_head
        assert evil.is_symlink()
        notes = "\n".join(getattr(info.value, "__notes__", []))
        assert f"cleanup also failed in {repo}: linked worktree admin entry {evil}" in notes
        assert f"git worktree prune skipped in {repo}: linked worktree admin entry {evil}" in notes
        evil.unlink()
        git(repo, "worktree", "prune")

    assert seen
    assert verify.rev_parse_head(repo) == original
    assert (repo / ".git" / "index").read_bytes() == seen["repo-index"]
    assert verify.rev_parse_head(outside) == outside_head
    assert (outside / ".git" / "index").read_bytes() == outside_index
    assert git(outside, "status", "--porcelain") == ""
    if sibling is not None:
        assert verify.rev_parse_head(sibling) == sibling_head
        assert (sibling_admin / "index").read_bytes() == sibling_index
    expected_worktrees = 2 if sibling is not None else 1
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == expected_worktrees


@pytest.mark.parametrize("kind", ["directory", "fifo", "link"])
@pytest.mark.parametrize("replace_point", ["before-pin", "before-add"])
def test_commit_path_bound_refuses_a_non_regular_candidate_gitfile(
    project, monkeypatch, kind, replace_point
):
    """DW-442: a candidate `.git` replaced by a directory, a FIFO or a link to a
    copy of itself — at the pin or at a later re-check — is refused with a
    typed `GitError` (win32: the open of a directory already fails), and the
    FIFO never blocks the read. Ablations: drop `O_NONBLOCK` from
    `_read_pinned_file` and the `fifo` rows hang; drop its `S_ISREG` check and
    every POSIX `directory`/`fifo` row fails on the reason (a directory read
    raises `IsADirectoryError`, a writerless FIFO reads as empty); drop its
    `O_NOFOLLOW` and both `link` rows fail — `before-pin` publishes through the
    link, `before-add` is still refused, but by the identity compare rather
    than at the open."""
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs on this platform")
    if kind == "link" and sys.platform == "win32":
        pytest.skip("POSIX symlinks; O_NOFOLLOW degrades to 0 on win32")
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    replaced = []

    def replace(candidate_root):
        gitfile = candidate_root / ".git"
        data = gitfile.read_bytes()
        gitfile.unlink()
        if kind == "directory":
            gitfile.mkdir()
        elif kind == "fifo":
            os.mkfifo(gitfile)
        else:
            copy = candidate_root.parent / "gitfile-copy"
            copy.write_bytes(data)
            gitfile.symlink_to(copy)
        replaced.append(True)

    _at_candidate_point(monkeypatch, replace_point, replace)

    with pytest.raises(verify.GitError, match="candidate checkout gitfile") as raised:
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    # The re-check chains the reader's refusal; the pin raises it directly.
    reason = raised.value if replace_point == "before-pin" else raised.value.__cause__
    expected = (
        "could not be opened" if kind == "link" else "is not a regular file|could not be opened"
    )
    assert re.search(expected, str(reason))
    assert replaced
    assert verify.rev_parse_head(repo) == original
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def _admin_copy_into(parent, admin):
    """A copy of the candidate admin dir `admin` at `parent/<its name>` whose
    `commondir` is a hard link to the pinned one — same `(st_dev, st_ino)`, same
    bytes — so only the admin dir's own identity tells the two apart. With
    `parent` directly under the common dir, the relative `commondir` still
    resolves there: a working stand-in git would take the candidate's index,
    HEAD and commit through without a complaint."""
    copy = parent / admin.name
    shutil.copytree(admin, copy, symlinks=True)
    (copy / "commondir").unlink()
    os.link(admin / "commondir", copy / "commondir")
    return copy


@pytest.mark.parametrize("tamper_point", _CANDIDATE_POINTS[1:])
@pytest.mark.parametrize("tamper", ["admin-link", "commondir", "intermediate-link"])
def test_commit_path_bound_refuses_a_candidate_admin_dir_changed_after_the_pin(
    project, tmp_path_factory, monkeypatch, tamper, tamper_point
):
    """DW-493/DW-495: git re-resolves the admin dir the candidate gitfile names,
    and that dir's `commondir`, by path on every call, so both are pinned beside
    the gitfile and every re-check refuses — the gitfile untouched — when after
    the pin:

    - `admin-link`: `<common-dir>/worktrees/<name>` is swapped for a link to a
      working copy of itself (POSIX symlinks);
    - `commondir`: its `commondir` is rewritten in place (same inode) to name
      another repository's gitdir;
    - `intermediate-link`: the gitfile, rewritten before the pin to reach the
      admin dir through `L -> <common-dir>/worktrees` (which the pin accepts),
      keeps its bytes while `L` is retargeted to a tree holding a working copy
      of the admin dir (DW-495; POSIX symlinks).

    Nothing moves: this repo's HEAD, the other repository's HEAD and index, and
    the registration is gone after cleanup.

    The link rows' stand-in shares the pinned `commondir` by hard link and sits
    where its relative `commondir` still names this repo's common dir, so the
    `commondir` half cannot see the swap. Ablations, each failing its rows:
    drop the admin-dir half of `_require_pinned_candidate` and the link rows
    run the candidate calls in the stand-in and publish (`intermediate-link`
    then fails only its cleanup); drop its `commondir` half and the `commondir`
    rows run them against `outside`'s objects and refs — refused later on
    another reason ("candidate commit failed"), or not at all."""
    if tamper != "commondir" and sys.platform == "win32":
        pytest.skip("POSIX symlinks")
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    common_dir = repo / ".git"
    outside = _outside_repo(tmp_path_factory)
    outside_head = verify.rev_parse_head(outside)
    outside_index = (outside / ".git" / "index").read_bytes()
    stand_in = common_dir / "stand-in"
    stand_in.mkdir()
    link = tmp_path_factory.mktemp("link-parent") / "wt-link"
    tampered = []
    restore = []

    if tamper == "intermediate-link":

        def via_link(candidate_root):
            admin = _gitfile_target(candidate_root / ".git")
            link.symlink_to(admin.parent, target_is_directory=True)
            _rewrite_gitfile(
                candidate_root / ".git", f"gitdir: {(link / admin.name).as_posix()}\n".encode()
            )

        _intercept_candidate_checkout(monkeypatch, via_link)

    def tamper_with(candidate_root):
        admin = _gitfile_target(candidate_root / ".git")
        if tamper == "admin-link":
            copy = _admin_copy_into(stand_in, admin)
            pinned = common_dir / f"{admin.name}-pinned"
            admin.rename(pinned)
            admin.symlink_to(copy, target_is_directory=True)

            def put_back():
                admin.unlink()
                pinned.rename(admin)

            restore.append(put_back)
        elif tamper == "commondir":
            (admin / "commondir").write_bytes(f"{(outside / '.git').as_posix()}\n".encode())
        else:
            _admin_copy_into(stand_in, admin)
            link.unlink()
            link.symlink_to(stand_in, target_is_directory=True)
        tampered.append(True)

    _at_candidate_point(monkeypatch, tamper_point, tamper_with)
    # The cleanup refuses to hand git a linked admin entry (DW-494), which would
    # leave the registration behind; put the pinned one back before that guard
    # looks and observe only the candidate calls.
    real_fault = verify._linked_worktree_admin_fault

    def restore_then_check(repo_root):
        while restore:
            restore.pop()()
        return real_fault(repo_root)

    monkeypatch.setattr(verify, "_linked_worktree_admin_fault", restore_then_check)
    expected = "commondir was rewritten" if tamper == "commondir" else "admin dir was replaced"

    with pytest.raises(verify.GitError, match=expected):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert tampered
    assert verify.rev_parse_head(repo) == original
    assert verify.rev_parse_head(outside) == outside_head
    assert (outside / ".git" / "index").read_bytes() == outside_index
    assert git(outside, "status", "--porcelain") == ""
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_commit_path_bound_publishes_through_an_intact_intermediate_admin_link(
    project, tmp_path_factory, monkeypatch
):
    """DW-495: the pin holds the admin dir through the path the gitfile names,
    with no canonical-path check, so a gitfile reaching the admin dir through an
    intermediate `L -> <common-dir>/worktrees` link that stays put publishes as
    before. Ablation (the other direction): add a canonical-path check at the
    pin — the resolved `gitdir:` path against its lexical spelling — and this
    publish is refused."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    link = tmp_path_factory.mktemp("link-parent") / "wt-link"
    seen = []

    def via_link(candidate_root):
        admin = _gitfile_target(candidate_root / ".git")
        link.symlink_to(admin.parent, target_is_directory=True)
        _rewrite_gitfile(
            candidate_root / ".git", f"gitdir: {(link / admin.name).as_posix()}\n".encode()
        )
        seen.append(True)

    _intercept_candidate_checkout(monkeypatch, via_link)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert seen
    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("which", ["admin-dir", "commondir"])
def test_commit_path_bound_pin_refuses_a_zero_inode_admin_dir_or_commondir(
    project, monkeypatch, which
):
    """DW-493: an admin dir or `commondir` whose stat carries a zero inode (some
    win32 filesystems) has no identity to hold, so the pin refuses it outright,
    as it does a zero-inode gitfile, rather than letting the first re-check
    report it as replaced. Ablation: drop the matching zero-inode check in
    `_pin_candidate_gitfile` and the refusal moves to that re-check ("admin dir
    was replaced" / "commondir was rewritten")."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    if which == "admin-dir":
        real_identity = verify.pinned_root_identity

        def zero_admin(root):
            info = real_identity(root)
            if info is not None and Path(root).parent.name == "worktrees":
                return os.stat_result((info.st_mode, 0, *tuple(info)[2:10]))
            return info

        monkeypatch.setattr(verify, "pinned_root_identity", zero_admin)
    else:
        real_read = verify._read_candidate_commondir
        monkeypatch.setattr(
            verify,
            "_read_candidate_commondir",
            lambda admin: dataclasses.replace(real_read(admin), ino=0),
        )
    expected = "admin dir" if which == "admin-dir" else "commondir"

    with pytest.raises(verify.GitError, match=f"worktree {expected} carries no file identity"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def _unit_candidate_pin(tmp_path):
    """A candidate root and a full `_CandidateGitdirPin` for it, built without
    git: a gitfile, and an admin dir holding a `commondir`."""
    root = tmp_path / "candidate"
    root.mkdir()
    admin = tmp_path / "worktrees" / "candidate"
    admin.mkdir(parents=True)
    (admin / "commondir").write_bytes(b"../..\n")
    (root / ".git").write_bytes(f"gitdir: {admin.as_posix()}\n".encode())
    identity = platform_util.pinned_root_identity(root)
    admin_identity = platform_util.pinned_root_identity(admin)
    assert identity is not None and admin_identity is not None
    pin = verify._CandidateGitdirPin(
        verify._read_candidate_gitfile(root),
        admin,
        admin_identity,
        verify._read_candidate_commondir(admin),
    )
    verify._require_pinned_candidate(root, identity, pin)
    return root, identity, pin


def test_linked_worktree_admin_fault_names_only_link_entries(project, tmp_path, monkeypatch):
    """DW-494: no `worktrees/` and a real admin dir under it are no fault; a
    symlinked entry is, named with the recovery; a failed common-dir probe or an
    unlistable `worktrees/` fails closed; an entry gone before its stat is
    skipped, not taken for an empty scan. Ablation: drop the `link_like_stat`
    filter and the real-dir case faults; return None on the listing fault, the
    probe's non-zero exit or its `GitError` and that case fails; let the
    vanished entry's `FileNotFoundError` end the scan and the later link is
    missed."""
    repo = project.project
    worktrees = repo / ".git" / "worktrees"
    assert not worktrees.exists()
    assert verify._linked_worktree_admin_fault(repo) is None
    (worktrees / "real").mkdir(parents=True)
    assert verify._linked_worktree_admin_fault(repo) is None
    if sys.platform != "win32":
        (worktrees / "evil").symlink_to(tmp_path, target_is_directory=True)
        fault = verify._linked_worktree_admin_fault(repo)
        assert fault is not None
        assert str(worktrees / "evil") in fault
        assert str(worktrees / "real") not in fault
        assert "then run `git worktree prune`" in fault
        (worktrees / "evil").unlink()

        # An entry gone between the listing and its stat is skipped, never
        # taken for an empty scan that hides a later link.
        real_scandir = os.scandir

        class Vanished:
            name = "vanished"

            def stat(self, *, follow_symlinks=True):
                raise FileNotFoundError(2, "gone")

        class Listing:
            def __init__(self, path):
                self.inner = real_scandir(path)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                yield Vanished()
                yield from self.inner

        (worktrees / "evil").symlink_to(tmp_path, target_is_directory=True)
        with monkeypatch.context() as patched:
            patched.setattr(verify.os, "scandir", Listing)
            assert str(worktrees / "evil") in (verify._linked_worktree_admin_fault(repo) or "")
        (worktrees / "evil").unlink()

    def unlistable(_path):
        raise PermissionError("denied")

    def probe_raises(*_args):
        raise verify.GitError("git timed out")

    with monkeypatch.context() as patched:
        patched.setattr(verify.os, "scandir", unlistable)
        assert "could not be listed" in (verify._linked_worktree_admin_fault(repo) or "")
    with monkeypatch.context() as patched:
        patched.setattr(verify, "_git_raw_out", lambda *_a: (128, "", "fatal: nope"))
        assert "probe failed: fatal: nope" in (verify._linked_worktree_admin_fault(repo) or "")
    with monkeypatch.context() as patched:
        patched.setattr(verify, "_git_raw_out", probe_raises)
        assert "probe failed: git timed out" in (verify._linked_worktree_admin_fault(repo) or "")


def test_require_pinned_candidate_holds_the_gitfile_identity_and_bytes(tmp_path, monkeypatch):
    """DW-442: the re-check refuses a gitfile whose bytes changed in place, one
    replaced by an identical copy (a new inode), and any pin with a zero inode —
    an identity that proves nothing never matches, even against a current read
    that is also zero. Ablation: drop the `(st_dev, st_ino)` compare and the
    identical-copy case passes (as does a zero pin against a real read, which
    only that compare refuses); drop BOTH zero-inode guards and the
    zero-against-zero case passes. Either guard alone refuses that case, since
    it only arises when both sides are zero, so dropping just one stays green."""
    root, identity, pin = _unit_candidate_pin(tmp_path)
    gitfile = root / ".git"

    zero = dataclasses.replace(pin.gitfile, ino=0)
    zero_pin = dataclasses.replace(pin, gitfile=zero)
    with pytest.raises(verify.GitError, match="gitfile was rewritten"):
        verify._require_pinned_candidate(root, identity, zero_pin)
    with monkeypatch.context() as patched:
        patched.setattr(verify, "_read_candidate_gitfile", lambda _root: zero)
        with pytest.raises(verify.GitError, match="gitfile was rewritten"):
            verify._require_pinned_candidate(root, identity, zero_pin)

    copy = root / "gitfile-copy"
    copy.write_bytes(pin.gitfile.data)
    os.replace(copy, gitfile)
    with pytest.raises(verify.GitError, match="gitfile was rewritten"):
        verify._require_pinned_candidate(root, identity, pin)

    repinned = dataclasses.replace(pin, gitfile=verify._read_candidate_gitfile(root))
    verify._require_pinned_candidate(root, identity, repinned)
    gitfile.write_bytes(b"gitdir: /elsewhere/.git\n")
    with pytest.raises(verify.GitError, match="gitfile was rewritten"):
        verify._require_pinned_candidate(root, identity, repinned)


def test_require_pinned_candidate_holds_the_commondir_identity_and_bytes(tmp_path, monkeypatch):
    """DW-493: the re-check holds the admin dir's `commondir` as it holds the
    gitfile — bytes changed in place, an identical copy (a new inode) and a
    zero-inode pin all refuse, the gitfile untouched. Ablation: drop the
    `commondir` half of `_require_pinned_candidate` and every case passes."""
    root, identity, pin = _unit_candidate_pin(tmp_path)
    commondir = pin.admin_dir / "commondir"

    zero = dataclasses.replace(pin.commondir, ino=0)
    zero_pin = dataclasses.replace(pin, commondir=zero)
    with pytest.raises(verify.GitError, match="commondir was rewritten"):
        verify._require_pinned_candidate(root, identity, zero_pin)
    with monkeypatch.context() as patched:
        patched.setattr(verify, "_read_candidate_commondir", lambda _admin: zero)
        with pytest.raises(verify.GitError, match="commondir was rewritten"):
            verify._require_pinned_candidate(root, identity, zero_pin)

    copy = pin.admin_dir / "commondir-copy"
    copy.write_bytes(pin.commondir.data)
    os.replace(copy, commondir)
    with pytest.raises(verify.GitError, match="commondir was rewritten"):
        verify._require_pinned_candidate(root, identity, pin)

    repinned = dataclasses.replace(pin, commondir=verify._read_candidate_commondir(pin.admin_dir))
    verify._require_pinned_candidate(root, identity, repinned)
    commondir.write_bytes(b"/elsewhere/.git\n")
    with pytest.raises(verify.GitError, match="commondir was rewritten"):
        verify._require_pinned_candidate(root, identity, repinned)
    commondir.unlink()
    with pytest.raises(verify.GitError, match="commondir was rewritten") as raised:
        verify._require_pinned_candidate(root, identity, repinned)
    assert "could not be opened" in str(raised.value.__cause__)


def test_require_pinned_candidate_holds_the_admin_dir_identity(tmp_path):
    """DW-493: the re-check refuses an admin dir replaced — by a fresh directory
    holding identical files (a new inode), or by a link to it on POSIX — with the
    gitfile untouched and the `commondir` bytes the same, and refuses a zero-inode
    admin pin. Ablation: drop the admin-dir half of `_require_pinned_candidate`
    and every case fails: the zero-inode pin and the link — it names the
    original admin dir, so its `commondir` still matches — pass, and the fresh
    directory is refused only as a rewritten `commondir`."""
    root, identity, pin = _unit_candidate_pin(tmp_path)
    zero = os.stat_result((pin.admin_identity.st_mode, 0, *tuple(pin.admin_identity)[2:10]))
    with pytest.raises(verify.GitError, match="admin dir was replaced"):
        verify._require_pinned_candidate(
            root, identity, dataclasses.replace(pin, admin_identity=zero)
        )

    moved = tmp_path / "moved-admin"
    pin.admin_dir.rename(moved)
    pin.admin_dir.mkdir()
    (pin.admin_dir / "commondir").write_bytes(pin.commondir.data)
    with pytest.raises(verify.GitError, match="admin dir was replaced"):
        verify._require_pinned_candidate(root, identity, pin)

    if sys.platform == "win32":
        return  # POSIX symlinks
    shutil.rmtree(pin.admin_dir)
    pin.admin_dir.symlink_to(moved, target_is_directory=True)
    with pytest.raises(verify.GitError, match="admin dir was replaced"):
        verify._require_pinned_candidate(root, identity, pin)


def test_commit_path_bound_publishes_through_a_relative_candidate_gitfile(project, monkeypatch):
    """DW-442: with `worktree.useRelativePaths` (git >= 2.48) the candidate
    gitfile names its gitdir relative to the candidate root; the pin resolves it
    there, finds it under this repo's `worktrees/`, resolves the admin dir's
    relative back-pointer and `commondir` against that dir, and publication
    proceeds. Ablation: resolve the `gitdir:` value, the back-pointer or the
    `commondir` against the process cwd instead and the pin refuses."""
    reported = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
    if not verify.git_version_at_least(reported, (2, 48)):
        pytest.skip("worktree.useRelativePaths needs git >= 2.48")
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    git(repo, "config", "worktree.useRelativePaths", "true")
    gitfiles = []

    def record(root):
        gitfiles.append((root / ".git").read_bytes())
        admin = _gitfile_target(root / ".git")
        gitfiles.append((admin / "gitdir").read_bytes())
        gitfiles.append((admin / "commondir").read_bytes())

    _intercept_candidate_checkout(monkeypatch, record)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    gitfile, back, commondir = gitfiles
    assert not Path(os.fsdecode(gitfile[len(b"gitdir: ") :].rstrip(b"\r\n"))).is_absolute()
    assert not Path(os.fsdecode(back.rstrip(b"\r\n"))).is_absolute()
    assert not Path(os.fsdecode(commondir.rstrip(b"\r\n"))).is_absolute()
    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("fault", ["swapped", "unpinned"])
def test_commit_path_bound_skips_worktree_remove_on_a_replaced_candidate_root(
    project, tmp_path_factory, monkeypatch, fault
):
    """DW-425: a candidate root replaced after the last git call on it (here,
    after publication) is never handed to `worktree remove --force`. The
    successful publication raises the typed cleanup `GitError`, and the
    registration is pruned once the temporary directory is gone. `unpinned`
    stands in for the swap by failing the pin check at cleanup, so the row runs
    on every host. Ablation: drop the cleanup pin check and `removes` records
    the remove (on `swapped`, git deletes through the link)."""
    if fault == "swapped" and sys.platform == "win32":
        pytest.skip("POSIX symlinks")
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    outside = _outside_repo(tmp_path_factory)
    removes = _record_worktree_removes(monkeypatch)
    real_publish = verify._publish_bound_candidate
    roots = []
    _intercept_candidate_checkout(monkeypatch, roots.append)

    def publish_then_replace(*args, **kwargs):
        real_publish(*args, **kwargs)
        if fault == "swapped":
            _swap_candidate_root(roots[0], outside)
        else:
            monkeypatch.setattr(platform_util, "_root_still_pinned", lambda *_a: False)

    monkeypatch.setattr(verify, "_publish_bound_candidate", publish_then_replace)

    with pytest.raises(verify.GitError, match="cleanup failed.*worktree remove skipped"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    published = verify.rev_parse_head(repo)
    assert published != original
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")
    assert removes == []
    assert sorted(p.name for p in outside.iterdir()) == [".git", "keep.txt"]
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_commit_path_bound_refuses_a_hook_staging_the_missing_tree(project):
    """DW-401: the candidate worktree holds only the target, so a pre-commit
    hook running `git add -A` stages every other tracked path as deleted; the
    one-path scope validation refuses that candidate before anything publishes.
    Ablation: drop the scope check in `_validate_bound_candidate` and the
    deletions publish."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    others = [rel for rel in git(repo, "ls-files").splitlines() if rel != "src.txt"]
    assert others
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ngit add -A\n")
    hook.chmod(0o755)

    with pytest.raises(verify.GitError, match="outside its declared scope"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert all((repo / rel).exists() for rel in others)


def _plant_directory_link(link, target):
    """A junction on win32 (the unprivileged redirect), a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi  # Windows-only stdlib module, as test_win32_at uses it

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.skipif(not platform_util.HANDLE_ANCHORED_WRITES, reason="no handle-anchored arm")
def test_make_candidate_parents_refuses_a_linked_component_without_the_path_check(
    tmp_path, monkeypatch
):
    """DW-420: on every handle-anchored host `_make_candidate_parents` refuses a
    link at a missing-parent component by handle, not by the path check — on
    win32 through `win32_at`'s create-or-open with `AT_NOFOLLOW`, on POSIX
    through the `dir_fd` walk. `path_is_confined` is forced True to stand in for
    the check-then-act race the path arm loses. Ablation (win32): drop the
    `WIN32_HANDLE_PARENTS` arm and the path arm creates `inner` through the
    junction, inside `outside`."""
    monkeypatch.setattr(verify, "path_is_confined", lambda *_a: True)
    root = tmp_path / "candidate"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _plant_directory_link(root / "outer", outside)

    with pytest.raises(OSError) as raised:
        verify._make_candidate_parents(
            root,
            root / "outer" / "inner",
            root_identity=platform_util.pinned_root_identity(root),
        )

    assert raised.value.errno in (errno.ELOOP, errno.ENOTDIR)
    assert platform_util.is_link_like(root / "outer")
    assert list(outside.iterdir()) == []
    # Positive control: plain missing parents are created, and existing ones reused.
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "a").mkdir()
    verify._make_candidate_parents(
        clean,
        clean / "a" / "b" / "c",
        root_identity=platform_util.pinned_root_identity(clean),
    )
    assert (clean / "a" / "b" / "c").is_dir()


@pytest.mark.skipif(not platform_util.HANDLE_ANCHORED_WRITES, reason="no handle-anchored arm")
def test_make_candidate_parents_refuses_a_root_replaced_by_a_link(tmp_path):
    """DW-338/420: the handle arms open `root` through `open_dir_confined` with
    the pin, so a root renamed aside and replaced by a directory link (a
    junction on win32) is refused before any parent is created through it.
    Ablation: drop `root_identity=` from the arm's `open_dir_confined` and
    `outer/inner` is created inside `outside`."""
    root = tmp_path / "candidate"
    root.mkdir()
    identity = platform_util.pinned_root_identity(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    root.rename(tmp_path / "candidate-aside")
    _plant_directory_link(root, outside)

    with pytest.raises(OSError):
        verify._make_candidate_parents(root, root / "outer" / "inner", root_identity=identity)

    assert list(outside.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_snapshot_bytes_fallback_refuses_a_linked_snapshot_directory(tmp_path, monkeypatch):
    """DW-338: without descriptor anchoring `_snapshot_bytes` pins its
    orchestrator-minted snapshot directory, so a linked one is refused rather than
    written through. Ablation: drop the `pinned_root_identity` refusal and this
    fails `DID NOT RAISE`, the sidecar landing in `outside`."""
    monkeypatch.setattr(verify, "DIR_FD_ANCHORED_WRITES", False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    pin = verify._run_dir_pin(run_dir, platform_util.root_identity_record(run_dir))
    outside = tmp_path / "outside"
    outside.mkdir()
    snapshots = run_dir / "snapshots"
    snapshots.symlink_to(outside, target_is_directory=True)

    with pytest.raises(verify.IntegrationEvidenceError, match="missing or redirected"):
        verify._snapshot_bytes(b"target bytes", snapshots / "sidecar", pin)

    assert list(outside.iterdir()) == []
    # Positive control: the same arm writes into a real snapshot directory.
    real = run_dir / "real-snapshots"
    real.mkdir()
    verify._snapshot_bytes(b"target bytes", real / "sidecar", pin)
    assert (real / "sidecar").read_bytes() == b"target bytes"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
def test_stream_snapshot_fallback_refuses_a_linked_snapshot_directory(tmp_path, monkeypatch):
    """DW-338: `_stream_snapshot`'s no-dir-fd arm stages with `mkstemp` into
    `destination.parent`, so it pre-checks the pin like `_snapshot_bytes`.
    Ablation: drop the pre-check and this fails `DID NOT RAISE`, the sidecar
    landing in `outside`."""
    monkeypatch.setattr(verify, "DIR_FD_ANCHORED_WRITES", False)
    source = tmp_path / "source.bin"
    source.write_bytes(b"target bytes")
    outside = tmp_path / "outside"
    outside.mkdir()
    snapshots = tmp_path / "snapshots"
    snapshots.symlink_to(outside, target_is_directory=True)

    with pytest.raises(verify.IntegrationEvidenceError, match="missing or redirected"):
        verify._stream_snapshot(source, snapshots / "sidecar")

    assert list(outside.iterdir()) == []
    real = tmp_path / "real-snapshots"
    real.mkdir()
    verify._stream_snapshot(source, real / "sidecar")
    assert (real / "sidecar").read_bytes() == b"target bytes"


def _snapshot_arm(arm, monkeypatch):
    """Select the integration-snapshot arm under test: ``dir-fd`` (POSIX descriptor
    anchoring, skipped where absent) or ``path`` (the no-dir-fd check-then-write arm)."""
    if arm == "dir-fd" and not verify.DIR_FD_ANCHORED_WRITES:
        pytest.skip("dir-fd anchoring is POSIX-only")
    if arm == "path":
        monkeypatch.setattr(verify, "DIR_FD_ANCHORED_WRITES", False)


def _snapshot_run(project, tmp_path):
    """A target file to capture and a minted run dir under ``runs/``, with its record."""
    (project.project / "captured.bin").write_bytes(b"target bytes")
    runs_dir = tmp_path / "state" / "runs"
    run_dir = runs_dir / "r1"
    run_dir.mkdir(parents=True)
    return runs_dir, run_dir, platform_util.root_identity_record(run_dir)


def _swap_for_a_link(runs_dir, run_dir, outside, swapped):
    """Replace ``runs/`` — or the run dir itself — with a link to a tree holding a
    REAL ``r1/`` (``outside/r1``, which the caller has populated)."""
    moved = runs_dir if swapped == "runs" else run_dir
    moved.rename(moved.with_name(moved.name + "-aside"))
    moved.symlink_to(outside if swapped == "runs" else outside / "r1", target_is_directory=True)


def _files_under(tree):
    return sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize("when", ["before-capture", "after-root"])
@pytest.mark.parametrize("swapped", ["runs", "run-dir"])
@pytest.mark.parametrize("arm", ["dir-fd", "path"])
def test_capture_integration_state_refuses_a_run_dir_swapped_after_the_mint(
    project, tmp_path, monkeypatch, arm, swapped, when
):
    """DW-500: the capture root and every sidecar are pinned to the run dir's
    MINT-TIME record (`RunState.run_dir_identity`, DW-446). `runs/` — or the run
    dir — swapped after the mint for a link to a tree holding a real `r1/` refuses
    on both arms, whether the swap lands before the capture (the root's pin) or
    after the capture root was created (the sidecar writers' pin), and no sidecar
    lands outside.

    A fresh `lstat` refuses a link only at the final component, and
    `run_dir.resolve()` follows one anywhere: the run dir reached THROUGH the link
    is a real directory, so the pre-DW-500 pins accepted it.

    Ablations. Build the pin from `pinned_root_identity(run_dir)` (a fresh `lstat`)
    instead of the record in `verify._run_dir_pin` and both `runs-before-capture`
    rows fail `DID NOT RAISE`, the sidecar written under `outside/r1/` (the
    `run-dir-before-capture` rows stay green: a run dir that is itself a link
    fails that `lstat` too, the DW-338 leaf refusal). Pass ``pin=None`` to the
    capture's `_stream_snapshot` (the pre-DW-500 leaf-only writer) and all four
    `after-root` rows fail `DID NOT RAISE`: the pin is taken once, before the swap,
    so only the writers' own pin sees a swap that lands mid-capture."""
    _snapshot_arm(arm, monkeypatch)
    runs_dir, run_dir, record = _snapshot_run(project, tmp_path)
    outside = tmp_path / "outside"
    if when == "before-capture":
        (outside / "r1").mkdir(parents=True)
        _swap_for_a_link(runs_dir, run_dir, outside, swapped)
    else:
        original = verify._integration_snapshot_root

        def root_then_swap(*args):
            root = original(*args)
            # the outside tree holds a real copy of the freshly created capture root
            shutil.copytree(run_dir, outside / "r1")
            _swap_for_a_link(runs_dir, run_dir, outside, swapped)
            return root

        monkeypatch.setattr(verify, "_integration_snapshot_root", root_then_swap)

    with pytest.raises(verify.IntegrationEvidenceError):
        verify.capture_integration_state(
            project.project, run_dir, "c" * 32, ("captured.bin",), run_dir_identity=record
        )

    assert _files_under(outside) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")
@pytest.mark.parametrize("arm", ["dir-fd", "path"])
def test_capture_ignored_entries_refuses_a_runs_dir_swapped_after_the_mint(
    project, tmp_path, monkeypatch, arm
):
    """DW-500 for the ignored-entry sidecar (`_snapshot_bytes`): `runs/` swapped,
    after the capture, for a link to a tree holding a real copy of the run dir
    refuses, and the outside copy's capture root gains nothing.

    Ablation: build the pin from `pinned_root_identity(run_dir)` in
    `verify._run_dir_pin` and both rows fail `DID NOT RAISE`, `ignored.lst`
    written under `outside/r1/`."""
    _snapshot_arm(arm, monkeypatch)
    runs_dir, run_dir, record = _snapshot_run(project, tmp_path)
    operation = "d" * 32
    verify.capture_integration_state(
        project.project, run_dir, operation, ("captured.bin",), run_dir_identity=record
    )
    outside = tmp_path / "outside"
    shutil.copytree(run_dir, outside / "r1")
    before = _files_under(outside)
    _swap_for_a_link(runs_dir, run_dir, outside, "runs")

    with pytest.raises(verify.IntegrationEvidenceError):
        verify.capture_ignored_entries(project.project, run_dir, operation, run_dir_identity=record)

    assert _files_under(outside) == before


@pytest.mark.parametrize("arm", ["dir-fd", "path"])
def test_capture_integration_state_writes_under_an_intact_minted_run_dir(
    project, tmp_path, monkeypatch, arm
):
    """DW-500's positive control: an intact run dir whose record matches captures
    as before on both arms — the regular file's sidecar and the ignored-entry
    sidecar land under `integration-snapshots/<operation>/` with their bytes."""
    _snapshot_arm(arm, monkeypatch)
    _runs_dir, run_dir, record = _snapshot_run(project, tmp_path)
    operation = "e" * 32

    [entry], _submodules = verify.capture_integration_state(
        project.project, run_dir, operation, ("captured.bin",), run_dir_identity=record
    )
    ignored = verify.capture_ignored_entries(
        project.project, run_dir, operation, run_dir_identity=record
    )

    assert (run_dir / str(entry["sidecar"])).read_bytes() == b"target bytes"
    assert str(entry["sidecar"]).startswith(f"integration-snapshots/{operation}/")
    assert (run_dir / str(ignored["sidecar"])).is_file()


@pytest.mark.parametrize("arm", ["dir-fd", "path"])
def test_capture_integration_state_refuses_a_legacy_run_until_its_record_is_backfilled(
    project, tmp_path, monkeypatch, arm
):
    """DW-446's rule for a legacy run, applied to the snapshots (DW-500): a run dir
    with no mint-time record (a pre-DW-446 state not yet resumed) REFUSES — it never
    degrades to a fresh `lstat` — and creates nothing; the locked resume/re-arm
    backfill (`runs.reconcile_root_identities`) records it, and the capture then
    proceeds.

    Ablation: map a None record to `pinned_root_identity(run_dir)` in
    `verify._run_dir_pin` and both rows fail `DID NOT RAISE`."""
    from bmad_loop import runs
    from bmad_loop.journal import Journal
    from bmad_loop.model import RunState

    _snapshot_arm(arm, monkeypatch)
    _runs_dir, run_dir, _record = _snapshot_run(project, tmp_path)
    state = RunState(run_id="r1", project=str(project.project), started_at="now")
    assert state.run_dir_identity is None  # the legacy premise

    with pytest.raises(verify.IntegrationEvidenceError):
        verify.capture_integration_state(
            project.project,
            run_dir,
            "f" * 32,
            ("captured.bin",),
            run_dir_identity=state.run_dir_identity,
        )
    assert not (run_dir / "integration-snapshots").exists()

    assert runs.reconcile_root_identities(state, run_dir, Journal(run_dir), project.project)
    [entry], _submodules = verify.capture_integration_state(
        project.project,
        run_dir,
        "f" * 32,
        ("captured.bin",),
        run_dir_identity=state.run_dir_identity,
    )
    assert (run_dir / str(entry["sidecar"])).read_bytes() == b"target bytes"


def test_prepared_ref_timeout_before_commit_is_not_indeterminate(project):
    repo = project.project
    oid = verify.rev_parse_head(repo)
    ref = git(repo, "symbolic-ref", "HEAD")

    def expire_deadline(_remaining):
        time.sleep(0.02)

    update = verify._PreparedRefUpdate(ref, oid, oid, expire_deadline)
    with pytest.raises(verify.GitError) as raised:
        verify._run_git(
            ["git", "-C", str(repo), "update-ref", "--stdin"],
            repo,
            timeout_s=0.01,
            prepared_update=update,
        )

    assert not isinstance(raised.value, verify._GitCommitIndeterminate)
    assert verify.rev_parse_head(repo) == oid


def _bound_transaction_only(monkeypatch, timeout_s: float) -> list[str]:
    """Bound only the prepared `update-ref --stdin` transaction to `timeout_s`.

    Shrinking `_git_timeout_s` instead would put the same bound on every other
    git child `commit_path_bound` spawns (`worktree add`, the candidate commit,
    the index reconciliation), and a loaded runner — Windows CI in particular —
    turned that into `git worktree timed out after 1s` before the transaction
    under test ever started. Returns the log of how each bounded transaction
    ended: `"ok"`, or the name of the `GitError` it raised."""
    real_run_git = verify._run_git
    outcomes: list[str] = []

    def bounded(cmd, git_repo, **kwargs):
        if kwargs.get("prepared_update") is None:
            return real_run_git(cmd, git_repo, **kwargs)
        try:
            result = real_run_git(cmd, git_repo, timeout_s=timeout_s, **kwargs)
        except verify.GitError as exc:
            outcomes.append(type(exc).__name__)
            raise
        outcomes.append("ok")
        return result

    monkeypatch.setattr(verify, "_run_git", bounded)
    return outcomes


def test_commit_path_bound_recovers_post_commit_timeout(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    hook = repo / ".git" / "hooks" / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = committed ] && grep -q ' refs/heads/'; then\n"
        "  sleep 4\n"
        "fi\n"
    )
    hook.chmod(0o755)
    outcomes = _bound_transaction_only(monkeypatch, 2)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    # premise: the acknowledgement really was lost, and recovery observed the
    # moved ref rather than retrying the transaction
    assert outcomes == ["_GitCommitIndeterminate"]
    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")
    assert git(repo, "diff", "--cached", "--name-only") == ""


def test_commit_path_bound_hands_the_prepared_probe_its_fractional_remaining(project, monkeypatch):
    """The lock-held probe gets what is LEFT of the transaction's budget, as a
    float. A `prepared` hook that sleeps makes that remainder non-integral, so an
    `int(...)` anywhere between the deadline and the probe's `timeout_s` shows up
    as a whole number here — the shape that once truncated a sub-second remainder
    to `0` and timed the probe out on the spot. Observed at the probe rather than
    provoked with a one-second budget: the provoked form raced the runner's load
    (the probe, commit and exit all had to fit in what the sleep left of 1s) and
    reddened on healthy trees."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    hook = repo / ".git" / "hooks" / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = prepared ] && grep -q ' refs/heads/'; then\n"
        "  sleep 0.2\n"
        "fi\n"
    )
    hook.chmod(0o755)
    budget = 5
    _bound_transaction_only(monkeypatch, budget)
    real_probe = verify._bound_direct_ref_probe
    handed = []

    def record_prepared_probe(git_repo, ref, *, timeout_s=None):
        if timeout_s is not None:  # only the lock-held call carries a remainder
            handed.append(timeout_s)
        return real_probe(git_repo, ref, timeout_s=timeout_s)

    monkeypatch.setattr(verify, "_bound_direct_ref_probe", record_prepared_probe)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    [remaining] = handed
    assert isinstance(remaining, float)
    assert 0 < remaining < budget - 0.2  # the sleep came off the budget...
    assert remaining != int(remaining)  # ...and nothing rounded what was left


def test_commit_path_bound_recovers_real_git_commit_ack_loss(project):
    if sys.platform == "win32":
        pytest.skip("POSIX signal injection")
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    hook = repo / ".git" / "hooks" / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = committed ] && grep -q ' refs/heads/'; then\n"
        '  kill -KILL "$PPID"\n'
        "fi\n"
    )
    hook.chmod(0o755)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    assert git(repo, "show", f"{published}:src.txt") == accepted.rstrip("\n")


def test_commit_path_bound_refuses_rival_after_lost_commit_acknowledgement(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    real_run_git = verify._run_git
    rival_head = []

    def replace_transaction_with_rival(cmd, git_repo, **kwargs):
        if kwargs.get("prepared_update") is not None and not rival_head:
            rival = repo / "rival.txt"
            rival.write_text("rival branch commit\n", encoding="utf-8")
            git(repo, "add", "--", rival.name)
            git(repo, "commit", "-q", "-m", "rival branch commit")
            rival_head.append(verify.rev_parse_head(repo))
            raise verify._GitCommitIndeterminate("injected acknowledgement loss")
        return real_run_git(cmd, git_repo, **kwargs)

    monkeypatch.setattr(verify, "_run_git", replace_transaction_with_rival)
    with pytest.raises(verify.GitError, match="captured branch changed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == rival_head[0]


def test_bound_index_reconciliation_is_bounded_and_repairs_latest_observation(project, monkeypatch):
    repo = project.project
    path = repo / "src.txt"
    rel = path.name
    commits = []
    for number in range(4):
        path.write_text(f"moving target {number}\n", encoding="utf-8")
        git(repo, "add", "--", rel)
        git(repo, "commit", "-q", "-m", f"moving target {number}")
        commits.append(verify.rev_parse_head(repo))
    unrelated = repo / "operator.txt"
    unrelated.write_text("staged operator work\n", encoding="utf-8")
    git(repo, "add", "--", unrelated.name)
    observed_index = verify._bound_index_entry(repo, rel)
    branch = git(repo, "symbolic-ref", "HEAD")
    observations = [verify._BoundCheckoutIdentity(branch, branch, commit) for commit in commits]

    def keep_moving(_repo, *, require_branch=True):
        assert require_branch is False
        return observations.pop(0)

    monkeypatch.setattr(verify, "_bound_checkout_identity", keep_moving)
    expected = verify._BoundCheckoutIdentity(branch, branch, commits[0])
    with pytest.raises(verify.GitError, match="checkout did not stabilize"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert observations == []
    assert verify._bound_index_entry(repo, rel) == verify._bound_tree_entry(repo, commits[-1], rel)
    assert git(repo, "diff", "--cached", "--name-only") == unrelated.name


def test_bound_index_reconciliation_can_align_a_moved_symlink_entry(project, monkeypatch):
    repo = project.project
    path = repo / "src.txt"
    rel = path.name
    original = verify.rev_parse_head(repo)
    original_index = verify._bound_index_entry(repo, rel)
    target = repo / "symlink-target.txt"
    target.write_text("target\n", encoding="utf-8")
    path.unlink()
    path.symlink_to(target.name)
    git(repo, "add", "--", rel)
    git(repo, "commit", "-q", "-m", "move target to symlink")
    symlink_commit = verify.rev_parse_head(repo)
    git(repo, "reset", "--hard", original)
    branch = git(repo, "symbolic-ref", "HEAD")
    moved = verify._BoundCheckoutIdentity(branch, branch, symlink_commit)
    observations = [moved, moved]

    def observe_moved(_repo, *, require_branch=True):
        assert require_branch is False
        return observations.pop(0)

    monkeypatch.setattr(verify, "_bound_checkout_identity", observe_moved)
    expected = verify._BoundCheckoutIdentity(branch, branch, original)
    with pytest.raises(verify.GitError, match="checkout changed during.*reconciliation"):
        verify._synchronize_bound_index(repo, expected, rel, original_index)

    entry = verify._bound_index_entry(repo, rel)
    assert entry is not None and entry.mode == "120000"
    assert entry == verify._bound_tree_entry(repo, symlink_commit, rel)


# --- DW-327: the bound index compare-then-reset holds index.lock across the pair


def _real_index(repo):
    return repo / git(repo, "rev-parse", "--git-path", "index")


def _stage_drift(repo, tmp_path, rel):
    """Stage worktree drift on `rel` (so the sync has a reset to do), stage an
    unrelated operator path, and write a rival blob; returns the rival oid."""
    (repo / rel).write_text("staged drift\n", encoding="utf-8")
    git(repo, "add", "--", rel)
    unrelated = repo / "operator.txt"
    unrelated.write_text("staged operator work\n", encoding="utf-8")
    git(repo, "add", "--", unrelated.name)
    rival_file = tmp_path / "rival.txt"
    rival_file.write_text("rival staged content\n", encoding="utf-8")
    return git(repo, "hash-object", "-w", str(rival_file))


def test_bound_index_sync_refuses_a_rival_stage_between_compare_and_reset(
    project, tmp_path, monkeypatch
):
    """DW-327 headline. A cooperating writer stages the target just before the
    reset runs. Under the held `index.lock` its write is refused and never
    lands. Ablation: restore the bare compare-then-reset (or drop the lock) and
    the rival's `update-index` succeeds, then the reset silently overwrites it."""
    repo = project.project
    rel = "src.txt"
    rival = _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    real_git_env = verify._git_env
    rivals = []

    def rival_before_reset(git_repo, *args, env):
        if "reset" in args:
            rivals.append(
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"100644,{rival},{rel}",
                    ],
                    capture_output=True,
                    text=True,
                )
            )
        return real_git_env(git_repo, *args, env=env)

    monkeypatch.setattr(verify, "_git_env", rival_before_reset)
    verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert len(rivals) == 1
    assert rivals[0].returncode != 0
    assert "index.lock" in rivals[0].stdout + rivals[0].stderr
    entry = verify._bound_index_entry(repo, rel)
    assert entry == verify._bound_tree_entry(repo, expected.oid, rel)
    assert entry is not None and entry.oid != rival
    assert git(repo, "diff", "--cached", "--name-only") == "operator.txt"
    assert not _real_index(repo).with_name("index.lock").exists()


def test_bound_index_sync_refuses_a_rival_staged_before_the_lock(project, tmp_path):
    """DW-327. The rival staged before the lock was taken: the locked compare
    sees it, refuses, and the rival entry stays staged."""
    repo = project.project
    rel = "src.txt"
    rival = _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{rival},{rel}")

    with pytest.raises(verify.GitError, match="real index target changed"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    entry = verify._bound_index_entry(repo, rel)
    assert entry is not None and entry.oid == rival
    assert not _real_index(repo).with_name("index.lock").exists()


def test_bound_index_sync_refuses_a_foreign_index_lock_and_leaves_it(project, tmp_path):
    """DW-327. A pre-existing `index.lock` belongs to another writer: refuse,
    keep its bytes, and leave the index untouched. Ablation: drop `O_EXCL` and
    the call writes into the foreign lock and renames it over the index."""
    repo = project.project
    rel = "src.txt"
    _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    index = _real_index(repo)
    lock = index.with_name("index.lock")
    lock.write_bytes(b"foreign writer in progress")
    before = index.read_bytes()

    with pytest.raises(verify.GitError, match="locked by another git process"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert lock.read_bytes() == b"foreign writer in progress"
    assert index.read_bytes() == before


def test_bound_index_sync_failed_reset_leaves_index_and_removes_lock(
    project, tmp_path, monkeypatch
):
    """DW-327. A reset failing under the lock refuses with the existing message,
    removes only its own lock, and never touches the real index."""
    repo = project.project
    rel = "src.txt"
    _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    index = _real_index(repo)
    before = index.read_bytes()
    real_git_env = verify._git_env
    locked_during_reset = []

    def failing_reset(git_repo, *args, env):
        if "reset" in args:
            locked_during_reset.append(index.with_name("index.lock").exists())
            return 1, "injected reset failure"
        return real_git_env(git_repo, *args, env=env)

    monkeypatch.setattr(verify, "_git_env", failing_reset)
    with pytest.raises(verify.GitError, match="target-local index synchronization failed"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert locked_during_reset == [True]
    assert index.read_bytes() == before
    assert not index.with_name("index.lock").exists()


def test_bound_index_sync_mismatched_side_index_leaves_index_and_removes_lock(
    project, tmp_path, monkeypatch
):
    """DW-327. The side index's verify failing under the lock refuses with the
    existing message and publishes nothing."""
    repo = project.project
    rel = "src.txt"
    _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    index = _real_index(repo)
    before = index.read_bytes()
    real_tree_entry = verify._bound_tree_entry

    def wrong_target(*args, **kwargs):
        entry = real_tree_entry(*args, **kwargs)
        assert entry is not None
        return dataclasses.replace(entry, oid="0" * len(entry.oid))

    monkeypatch.setattr(verify, "_bound_tree_entry", wrong_target)
    with pytest.raises(verify.GitError, match="synchronization did not match committed content"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert index.read_bytes() == before
    assert not index.with_name("index.lock").exists()


def test_bound_index_sync_publishes_when_no_index_exists(project):
    """DW-327. With no index file the side index starts absent, the reset
    creates it, and the result is published as the real index."""
    repo = project.project
    rel = "src.txt"
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    index = _real_index(repo)
    index.unlink()

    verify._synchronize_bound_index(repo, expected, rel, None)

    assert index.exists()
    assert verify._bound_index_entry(repo, rel) == verify._bound_tree_entry(repo, expected.oid, rel)
    assert not index.with_name("index.lock").exists()


def test_bound_index_sync_keeps_a_racily_clean_edit_visible(project):
    """DW-327. An unrelated same-size edit whose mtime equals the index's is only
    caught by Git's racy-clean check against the index file's mtime. Ablation:
    drop the `os.utime` onto the side index and the fresh mtime stops `reset`
    smudging the entry, so the published index hides the edit."""
    repo = project.project
    rel = "src.txt"
    git(repo, "config", "core.trustctime", "false")
    other = repo / "other.txt"
    other.write_text("aaaa\n", encoding="utf-8")
    git(repo, "add", "--", other.name)
    git(repo, "commit", "-q", "-m", "add other")
    (repo / rel).write_text("staged drift\n", encoding="utf-8")
    git(repo, "add", "--", rel)
    index = _real_index(repo)
    index_stat = index.stat()
    other.write_text("bbbb\n", encoding="utf-8")
    os.utime(other, ns=(index_stat.st_mtime_ns, index_stat.st_mtime_ns))
    time.sleep(1.2)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)

    verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert verify._bound_index_entry(repo, rel) == verify._bound_tree_entry(repo, expected.oid, rel)
    assert other.name in git(repo, "diff", "--name-only").splitlines()
    assert not index.with_name("index.lock").exists()


def test_bound_index_sync_publishes_the_side_index_write_time(project, tmp_path, monkeypatch):
    """DW-327. The published index carries the mtime `reset` gave the side index,
    not the later copy-back time, so Git's racy-clean check still compares entry
    mtimes against Git's own write time. Ablation: drop the `os.utime` onto the
    lock and the published mtime is the copy time instead."""
    repo = project.project
    rel = "src.txt"
    _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    real_git_env = verify._git_env
    written = []

    def record_side_index_mtime(git_repo, *args, env):
        result = real_git_env(git_repo, *args, env=env)
        if "reset" in args:
            written.append(os.stat(env["GIT_INDEX_FILE"]).st_mtime_ns)
        return result

    monkeypatch.setattr(verify, "_git_env", record_side_index_mtime)
    verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert len(written) == 1
    assert _real_index(repo).stat().st_mtime_ns == written[0]


def _keep_moving_checkout(repo, monkeypatch, rel):
    """Commit `rel` four times and make every checkout observation move, so the
    sync exhausts its retry loop and reaches the final repair (the 4th reset)."""
    path = repo / rel
    commits = []
    for number in range(4):
        path.write_text(f"moving target {number}\n", encoding="utf-8")
        git(repo, "add", "--", rel)
        git(repo, "commit", "-q", "-m", f"moving target {number}")
        commits.append(verify.rev_parse_head(repo))
    branch = git(repo, "symbolic-ref", "HEAD")
    observations = [verify._BoundCheckoutIdentity(branch, branch, commit) for commit in commits]

    def keep_moving(_repo, *, require_branch=True):
        assert require_branch is False
        return observations.pop(0)

    monkeypatch.setattr(verify, "_bound_checkout_identity", keep_moving)
    return commits, verify._BoundCheckoutIdentity(branch, branch, commits[0])


def test_bound_index_sync_final_repair_refuses_a_rival_stage_under_the_lock(
    project, tmp_path, monkeypatch
):
    """DW-327, final-repair site. A cooperating writer stages the target just
    before the post-loop repair's reset: the held lock refuses it. Ablation:
    restore a bare `reset` at the final repair and the rival lands."""
    repo = project.project
    rel = "src.txt"
    rival_file = tmp_path / "rival.txt"
    rival_file.write_text("rival staged content\n", encoding="utf-8")
    rival = git(repo, "hash-object", "-w", str(rival_file))
    commits, expected = _keep_moving_checkout(repo, monkeypatch, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    real_git_env = verify._git_env
    resets = []
    rivals = []

    def rival_before_final_reset(git_repo, *args, env):
        if "reset" in args:
            resets.append(args)
            if len(resets) == 4:
                rivals.append(
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(repo),
                            "update-index",
                            "--add",
                            "--cacheinfo",
                            f"100644,{rival},{rel}",
                        ],
                        capture_output=True,
                        text=True,
                    )
                )
        return real_git_env(git_repo, *args, env=env)

    monkeypatch.setattr(verify, "_git_env", rival_before_final_reset)
    with pytest.raises(verify.GitError, match="checkout did not stabilize"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert len(resets) == 4
    assert len(rivals) == 1
    assert rivals[0].returncode != 0
    assert "index.lock" in rivals[0].stdout + rivals[0].stderr
    entry = verify._bound_index_entry(repo, rel)
    assert entry == verify._bound_tree_entry(repo, commits[-1], rel)
    assert entry is not None and entry.oid != rival
    assert not _real_index(repo).with_name("index.lock").exists()


def test_bound_index_sync_final_repair_refuses_a_rival_staged_before_its_lock(
    project, tmp_path, monkeypatch
):
    """DW-327, final-repair site. A rival staged before the post-loop repair
    takes its lock is caught by the locked compare, and stays staged. Ablation:
    drop the final repair's compare and its reset overwrites the rival."""
    repo = project.project
    rel = "src.txt"
    rival_file = tmp_path / "rival.txt"
    rival_file.write_text("rival staged content\n", encoding="utf-8")
    rival = git(repo, "hash-object", "-w", str(rival_file))
    _commits, expected = _keep_moving_checkout(repo, monkeypatch, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    real_tree_entry = verify._bound_tree_entry
    lookups = []

    def rival_before_final_lookup(*args, **kwargs):
        lookups.append(args)
        if len(lookups) == 4:
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{rival},{rel}")
        return real_tree_entry(*args, **kwargs)

    monkeypatch.setattr(verify, "_bound_tree_entry", rival_before_final_lookup)
    with pytest.raises(verify.GitError, match="real index target changed"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert len(lookups) == 4
    entry = verify._bound_index_entry(repo, rel)
    assert entry is not None and entry.oid == rival
    assert not _real_index(repo).with_name("index.lock").exists()


def test_bound_index_sync_failed_publish_rename_leaves_index_and_removes_lock(
    project, tmp_path, monkeypatch
):
    """DW-327. A failure after the lock is written (the rename) refuses and
    removes the lock without touching the real index."""
    repo = project.project
    rel = "src.txt"
    _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    index = _real_index(repo)
    before = index.read_bytes()

    def failing_replace(_tmp, _target):
        raise OSError(errno.EIO, "injected rename failure")

    monkeypatch.setattr(verify, "atomic_replace", failing_replace)
    with pytest.raises(verify.GitError, match="real index could not be published"):
        verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert index.read_bytes() == before
    assert not index.with_name("index.lock").exists()


def test_bound_index_sync_locks_and_publishes_a_linked_worktree_index(project, tmp_path):
    """DW-327. In a linked worktree the lock and publish land on that worktree's
    own index; the main checkout's index is untouched."""
    repo = project.project
    rel = "src.txt"
    worktree = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "dw327-linked", str(worktree))
    try:
        main_index = _real_index(repo)
        main_before = main_index.read_bytes()
        _stage_drift(worktree, tmp_path, rel)
        observed_index = verify._bound_index_entry(worktree, rel)
        expected = verify._bound_checkout_identity(worktree, require_branch=False)
        worktree_index = _real_index(worktree)
        assert worktree_index.parent == repo / ".git" / "worktrees" / worktree.name

        verify._synchronize_bound_index(worktree, expected, rel, observed_index)

        assert verify._bound_index_entry(worktree, rel) == verify._bound_tree_entry(
            worktree, expected.oid, rel
        )
        assert main_index.read_bytes() == main_before
        assert not worktree_index.with_name("index.lock").exists()
    finally:
        git(repo, "worktree", "remove", "--force", str(worktree))


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod only toggles the read-only flag")
def test_bound_index_sync_preserves_the_index_permission_bits(project, tmp_path):
    """DW-327. The published index keeps the real index's permission bits
    rather than taking the lock file's umask-derived mode."""
    repo = project.project
    rel = "src.txt"
    _stage_drift(repo, tmp_path, rel)
    observed_index = verify._bound_index_entry(repo, rel)
    expected = verify._bound_checkout_identity(repo, require_branch=False)
    index = _real_index(repo)
    index.chmod(0o600)

    verify._synchronize_bound_index(repo, expected, rel, observed_index)

    assert stat.S_IMODE(index.stat().st_mode) == 0o600
    assert verify._bound_index_entry(repo, rel) == verify._bound_tree_entry(repo, expected.oid, rel)
    assert not index.with_name("index.lock").exists()


# --- DW-328/329/330: every success return is closed by a final observation

_POSIX_EXEC_BIT = pytest.mark.skipif(
    os.name == "nt", reason="exec bit is ignored where core.fileMode is false (every Windows init)"
)


def _no_candidate_worktree(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("candidate publication was reached")

    monkeypatch.setattr(verify, "path_has_non_tree_ancestor_at_revision", refuse)


def _bound_clean_inputs(project):
    """HEAD already holds the accepted text through a commit that is not an
    exact one-path transition, so the call takes the clean `None` return."""
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    extra = repo / "clean-extra.txt"
    extra.write_text("wider commit\n", encoding="utf-8")
    git(repo, "add", "--", path.name, extra.name)
    git(repo, "commit", "-q", "-m", "multi-path accepted ledger")
    return repo, path, baseline, accepted


def _bound_ignored_inputs(project):
    repo = project.project
    path = repo / "ignored-ledger.md"
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write(f"\n/{path.name}\n")
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    assert verify.path_ignored(repo, path)
    return repo, path, "legacy\n", accepted, verify.rev_parse_head(repo)


@_POSIX_EXEC_BIT
@pytest.mark.parametrize("committed_exec", [False, True], ids=["live-plus-x", "live-minus-x"])
def test_commit_path_bound_refuses_live_mode_mismatch_before_candidate(
    project, monkeypatch, committed_exec
):
    repo = project.project
    path = repo / "src.txt"
    assert verify._honors_file_mode(repo)
    if committed_exec:
        git(repo, "update-index", "--chmod=+x", "--", path.name)
        git(repo, "commit", "-q", "-m", "track executable ledger")
        path.chmod(path.stat().st_mode & ~0o111)
    else:
        path.chmod(path.stat().st_mode | 0o111)
    baseline = path.read_text(encoding="utf-8")
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    original = verify.rev_parse_head(repo)
    index_before = git(repo, "ls-files", "-s", "--", path.name)
    live_mode = path.stat().st_mode
    _no_candidate_worktree(monkeypatch)

    with pytest.raises(verify.GitError, match="target mode does not match its committed mode"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert verify.rev_parse_head(repo) == original
    assert git(repo, "ls-files", "-s", "--", path.name) == index_before
    assert path.stat().st_mode == live_mode
    assert path.read_text(encoding="utf-8") == accepted


@_POSIX_EXEC_BIT
def test_commit_path_bound_refuses_replay_over_a_live_mode_flip(project, monkeypatch):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )
    path.chmod(path.stat().st_mode | 0o111)
    synced = []
    monkeypatch.setattr(verify, "_synchronize_bound_index", lambda *a, **k: synced.append(a))

    with pytest.raises(verify.GitError, match="target mode does not match its committed mode"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert synced == []
    assert verify.rev_parse_head(repo) == published


@_POSIX_EXEC_BIT
def test_commit_path_bound_ignores_live_mode_where_file_mode_is_off(project):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    git(repo, "config", "core.fileMode", "false")
    path.chmod(path.stat().st_mode | 0o111)

    published = verify.commit_path_bound(
        repo,
        "chore: bound ledger",
        path,
        accepted_text=accepted,
        baseline_text=baseline,
    )

    assert published == verify.rev_parse_head(repo)
    assert git(repo, "ls-tree", published, "--", path.name).startswith("100644 blob ")


@_POSIX_EXEC_BIT
def test_commit_path_bound_refuses_an_executable_never_tracked_ledger(project, monkeypatch):
    # HEAD does not track the target, so its committed mode is 100644.
    repo = project.project
    path = repo / "new-ledger.md"
    accepted = "accepted migration ledger\n"
    path.write_text(accepted, encoding="utf-8")
    path.chmod(path.stat().st_mode | 0o111)
    baseline_commit = verify.rev_parse_head(repo)
    _no_candidate_worktree(monkeypatch)

    with pytest.raises(verify.GitError, match="target mode does not match its committed mode"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text="legacy\n",
            baseline_commit=baseline_commit,
        )

    assert verify.rev_parse_head(repo) == baseline_commit
    assert git(repo, "ls-files", "--", path.name) == ""


class _PinnedTimesStat:
    def __init__(self, real, mtime_ns, ctime_ns):
        self._real = real
        self.st_mtime_ns = mtime_ns
        self.st_ctime_ns = ctime_ns

    def __getattr__(self, name):
        return getattr(self._real, name)


@_POSIX_EXEC_BIT
def test_commit_path_bound_refuses_a_chmod_that_moves_no_stat_time(project, monkeypatch):
    # A coarse-ctime filesystem can leave ctime (and chmod never moves mtime)
    # where they were, so only the observed mode itself refuses the flip.
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    target = path.resolve()
    real_lstat = Path.lstat
    pinned = {}

    def lstat_with_pinned_times(self, *args, **kwargs):
        st = real_lstat(self, *args, **kwargs)
        if self != target:
            return st
        pinned.setdefault("times", (st.st_mtime_ns, st.st_ctime_ns))
        return _PinnedTimesStat(st, *pinned["times"])

    real_validate = verify._validate_bound_candidate
    flipped = []

    def chmod_after_candidate_validation(*args, **kwargs):
        real_validate(*args, **kwargs)
        if not flipped:
            flipped.append(True)
            path.chmod(path.stat().st_mode | 0o111)

    monkeypatch.setattr(Path, "lstat", lstat_with_pinned_times)
    monkeypatch.setattr(verify, "_validate_bound_candidate", chmod_after_candidate_validation)

    with pytest.raises(verify.GitError, match="changed during validation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    assert flipped
    assert verify.rev_parse_head(repo) == original


def test_commit_path_bound_returns_none_for_a_clean_accepted_target(project):
    repo, path, baseline, accepted = _bound_clean_inputs(project)
    head = verify.rev_parse_head(repo)

    assert (
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )
        is None
    )
    assert verify.rev_parse_head(repo) == head


@pytest.mark.parametrize("move", ["advance", "same-oid-switch"])
def test_commit_path_bound_refuses_checkout_move_after_the_clean_probe(project, monkeypatch, move):
    repo, path, baseline, accepted = _bound_clean_inputs(project)
    original = verify.rev_parse_head(repo)
    real_clean = verify.path_clean

    def move_after_probe(git_repo, rel, **kwargs):
        result = real_clean(git_repo, rel, **kwargs)
        if move == "advance":
            git(repo, "commit", "-q", "--allow-empty", "-m", "rival advance")
        else:
            git(repo, "branch", "same-object-rival", original)
            git(repo, "symbolic-ref", "HEAD", "refs/heads/same-object-rival")
        return result

    monkeypatch.setattr(verify, "path_clean", move_after_probe)

    with pytest.raises(
        verify.GitError, match="checkout changed during exact-path clean validation"
    ):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )


@pytest.mark.parametrize("shape", ["tracked", "ignored-untracked"])
def test_commit_path_bound_refuses_target_stage_after_the_clean_probe(project, monkeypatch, shape):
    if shape == "tracked":
        repo, path, baseline, accepted = _bound_clean_inputs(project)
        baseline_commit = None
    else:
        repo, path, baseline, accepted, baseline_commit = _bound_ignored_inputs(project)
    shadow = repo / "foreign-index.txt"
    shadow.write_text("foreign staged ledger\n", encoding="utf-8")
    foreign_oid = git(repo, "hash-object", "-w", "--", str(shadow))
    shadow.unlink()
    # The cleanliness probe is `path_clean`, then (for an untracked target)
    # `path_ignored`; the stage lands after whichever runs last.
    probe = "path_clean" if shape == "tracked" else "path_ignored"
    real_probe = getattr(verify, probe)

    def stage_after_probe(*args, **kwargs):
        result = real_probe(*args, **kwargs)
        git(repo, "update-index", "--add", "--cacheinfo", "100644", foreign_oid, path.name)
        return result

    monkeypatch.setattr(verify, probe, stage_after_probe)

    with pytest.raises(verify.GitError, match="real index target changed"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=baseline_commit,
        )

    assert verify.staged_blob_oid(repo, path.name) == foreign_oid


@_POSIX_EXEC_BIT
def test_commit_path_bound_refuses_live_mode_mismatch_behind_a_false_clean(project):
    # `--assume-unchanged` makes porcelain read clean over a live exec-bit flip,
    # so only the clean return's own mode check refuses it.
    repo, path, baseline, accepted = _bound_clean_inputs(project)
    path.chmod(path.stat().st_mode | 0o111)
    git(repo, "update-index", "--assume-unchanged", "--", path.name)
    assert verify.path_clean(repo, path.name)

    with pytest.raises(verify.GitError, match="target mode does not match its committed mode"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )


@_POSIX_EXEC_BIT
def test_commit_path_bound_never_mode_checks_an_ignored_untracked_target(project):
    repo, path, baseline, accepted, baseline_commit = _bound_ignored_inputs(project)
    path.chmod(path.stat().st_mode | 0o111)
    head = verify.rev_parse_head(repo)

    assert (
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
            baseline_commit=baseline_commit,
        )
        is None
    )
    assert verify.rev_parse_head(repo) == head


@pytest.mark.parametrize("route", ["fresh", "replay"])
def test_commit_path_bound_refuses_a_rival_live_write_during_index_sync(
    project, monkeypatch, route
):
    repo, path, baseline, accepted = _bound_publish_inputs(project)
    original = verify.rev_parse_head(repo)
    published = None
    if route == "replay":
        published = verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )
    rival = b"rival ledger written during index synchronization\n"
    real_sync = verify._synchronize_bound_index

    def rewrite_during_sync(*args, **kwargs):
        real_sync(*args, **kwargs)
        path.write_bytes(rival)

    monkeypatch.setattr(verify, "_synchronize_bound_index", rewrite_during_sync)

    with pytest.raises(verify.GitError, match="changed during validation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )

    head = verify.rev_parse_head(repo)
    if published is not None:
        assert head == published
    else:
        assert head != original
        assert git(repo, "show", f"{head}:src.txt") == accepted.rstrip("\n")
    assert path.read_bytes() == rival
    # The refusal is nonterminal: replay then refuses the rival text.
    monkeypatch.setattr(verify, "_synchronize_bound_index", real_sync)
    with pytest.raises(verify.GitError, match="changed during validation"):
        verify.commit_path_bound(
            repo,
            "chore: bound ledger",
            path,
            accepted_text=accepted,
            baseline_text=baseline,
        )
    assert verify.rev_parse_head(repo) == head


def test_stories_relpaths_follows_the_root_it_is_given(project, tmp_path):
    """Same rule for the stories-mode exclude: rooted where git runs."""
    paths = _repo_root_override(project, tmp_path)
    spec_folder = paths.implementation_artifacts / "spec-x"
    spec_folder.mkdir(parents=True)
    assert verify._stories_relpaths(paths.project, spec_folder) == (
        "_bmad-output/implementation-artifacts/spec-x/stories",
        "_bmad-output/implementation-artifacts/spec-x/stories.yaml",
    )
    # outside the code tree: nothing to exclude there, and no exception
    assert verify._stories_relpaths(paths.repo_root, spec_folder) == ()


# ------------------------------------- the MONOREPO shape of the same override
#
# `_repo_root_override` above builds the SIBLING shape: `artifacts-root` beside
# `sandbox`, so every artifact sits outside the code tree. The code-root spelling
# collapses to `()` while the project-root spelling is a non-empty tail that still
# matches nothing in the code tree. Values can differ, but both spellings have the
# same gate outcome, so the seam rows assert on the recorded root instead.
#
# `conftest.nested_repo_root_paths` is the shape that CAN separate them: the BMAD
# project at `<repo>/app`, `repo_root` its ancestor. There the wrong pathspec is
# not empty, it is *plausible* — `_bmad-output/implementation-artifacts/...`
# resolved against the code root names the OUTER project's real artifact dir.
# That is the "not merely wrong, it is SILENTLY wrong" failure the production
# docstrings describe, and the sibling fixture could never exhibit it. An
# ADDITIONAL variant, not a replacement: the sibling rows grade the disjoint
# layout, which is a supported configuration in its own right.


def test_verify_dev_exclude_relpaths_separates_the_two_roots_in_a_monorepo(project):
    """Both spellings are non-empty and unequal, and the code-tree one is prefixed.

    The silently-wrong value assertion the sibling shape cannot make. There the
    wrong non-empty tail matches nothing in the code tree; here it names a real
    outer artifact. The two spellings differ by exactly the `app/` prefix, so the
    equality pins WHICH root the relpaths were measured against rather than merely
    that something was measured.

    The last assertion is the point of the whole shape: the `project`-rooted
    spelling, handed to git in the CODE tree, resolves onto a real file that is
    NOT the one it meant to exclude. A silently-wrong exclusion, not an absent
    one.

    Ablation: pin `base = paths.project` inside `verify_dev_exclude_relpaths` and
    the prefix assertions redden — both spellings come back identical.
    """
    paths = nested_repo_root_paths(project)
    # the premise every assertion below rests on: genuinely divergent, and
    # genuinely NESTED (the sibling shape satisfies the first and not the second)
    assert paths.project != paths.repo_root
    assert paths.project.parent == paths.repo_root
    sp = spec_path(paths, "1-1-a")
    sp.write_text("---\nstatus: in-review\n---\n", encoding="utf-8")
    # the OUTER project's board — the file a `project`-rooted pathspec silently
    # names when git resolves it in the code tree
    write_sprint(project, {"1-1-a": "review"})

    from_code_root = verify.verify_dev_exclude_relpaths(paths, sp, root=paths.repo_root)
    from_project = verify.verify_dev_exclude_relpaths(paths, sp, root=paths.project)

    assert from_code_root and from_project and from_code_root != from_project
    assert from_code_root == tuple(f"app/{rel}" for rel in from_project)
    assert from_code_root == (
        "app/_bmad-output/implementation-artifacts/sprint-status.yaml",
        "app/_bmad-output/implementation-artifacts/spec-1-1-a.md",
    )
    # silently wrong, not empty: the wrong spelling names the outer board
    assert (paths.repo_root / from_project[0]).is_file()
    assert (paths.repo_root / from_project[0]) != paths.sprint_status


def test_verify_dev_exclude_relpaths_roots_restore_patch_on_the_outer_repo(project):
    """A relative restore latch selects the code-root file, not a nested decoy.

    Both candidates exist so the assertion grades root selection by value; an
    absence-only assertion would pass if setup simply forgot to create the decoy.

    Ablation: resolve `restore_patch` against `paths.project` instead of `root`
    and the final equality selects `app/restore.patch`, reddening this row.
    """
    paths = nested_repo_root_paths(project)
    assert paths.project.parent == paths.repo_root
    outer = paths.repo_root / "restore.patch"
    decoy = paths.project / "restore.patch"
    outer.write_text("outer\n", encoding="utf-8")
    decoy.write_text("nested decoy\n", encoding="utf-8")
    assert outer.is_file() and decoy.is_file() and outer.resolve() != decoy.resolve()
    sp = paths.implementation_artifacts / "spec-1-1-a.md"

    relpaths = verify.verify_dev_exclude_relpaths(paths, sp, "restore.patch", root=paths.repo_root)

    restore_rel = relpaths[-1]
    assert restore_rel == "restore.patch"
    assert (paths.repo_root / restore_rel).resolve() == outer.resolve()
    assert (paths.repo_root / restore_rel).resolve() != decoy.resolve()


def test_stories_relpaths_separates_the_two_roots_in_a_monorepo(project):
    """Same rule, same shape, for the stories-mode exclude.

    Its sibling row above asserts `() `for the code-tree spelling because under the
    disjoint layout there is genuinely nothing to exclude. Nested, both spellings
    produce two pathspecs and only the prefix tells them apart.

    Ablation: drop the `relative_to(root)` rebase in `_stories_relpaths` (return
    the project-relative tail whatever the root) and the prefix assertion reddens.
    """
    paths = nested_repo_root_paths(project)
    assert paths.project != paths.repo_root
    assert paths.project.parent == paths.repo_root
    spec_folder = paths.implementation_artifacts / "spec-x"
    spec_folder.mkdir(parents=True)

    from_code_root = verify._stories_relpaths(paths.repo_root, spec_folder)
    from_project = verify._stories_relpaths(paths.project, spec_folder)

    assert from_code_root and from_project and from_code_root != from_project
    assert from_code_root == tuple(f"app/{rel}" for rel in from_project)
    assert from_code_root == (
        "app/_bmad-output/implementation-artifacts/spec-x/stories",
        "app/_bmad-output/implementation-artifacts/spec-x/stories.yaml",
    )


def test_verify_dev_park_zero_diff_excludes_engine_writes_under_the_monorepo_shape(
    project,
):
    """The collapsed sibling park row cannot distinguish exclusion roots because
    its project and repo root are the same directory. Nested, the correct spelling
    gains ``app/`` while the plausible wrong spelling names a real outer ledger,
    so the two spellings produce opposite ``park_zero_diff`` observations.

    The outer decoy comes from the shared ``seed_outer_decoy_ledger`` seeder (DW-208)
    rather than being re-spelled here: the seeder DERIVES the decoy's location from
    ``paths.deferred_work``, so this row and the rule under test move together if the
    artifact layout changes, and its exists-guard makes a template that grew an outer
    ``deferred-work.md`` fail loudly instead of degrading this row's premise into a
    setup accident. Staging and committing stay here — the seeder only writes, and
    whether the decoy ends up TRACKED is this row's own premise, graded by value with
    ``ls-files --error-unmatch`` exactly as the inner ledger's mirror-image UNTRACKED
    premise is graded below.

    Ablation performed: drop ``+ mode_exclude`` from ``proof_of_work_probe``'s
    exclusion composition and this row reddens on the correct spelling's
    ``park_zero_diff is True`` assertion; restoring the composition makes it green.
    """
    paths = nested_repo_root_paths(project)
    assert paths.project != paths.repo_root
    assert paths.project.parent == paths.repo_root

    decoy, decoy_bytes = seed_outer_decoy_ledger(paths)
    from_repo_root = decoy.relative_to(paths.repo_root).as_posix()
    git(paths.repo_root, "add", from_repo_root)
    git(paths.repo_root, "commit", "-q", "-m", "seed outer deferred-work decoy")
    # TRACKED, by value: `--error-unmatch` exits non-zero (and `git` raises) on a path
    # git does not have in the index, so the premise the misrooted spelling's
    # `park_zero_diff is False` rests on is asserted rather than merely commented.
    git(paths.repo_root, "ls-files", "--error-unmatch", "--", from_repo_root)

    task, sp = _residue_free(
        paths, status=verify.AWAITING_OPERATOR, sprint=verify.AWAITING_OPERATOR
    )
    paths.deferred_work.write_text("- DW-132 harvested by the orchestrator\n", encoding="utf-8")

    from_code_root = paths.deferred_work.relative_to(paths.repo_root).as_posix()
    from_project = paths.deferred_work.relative_to(paths.project).as_posix()
    assert (
        from_code_root
        in git(
            paths.repo_root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "--",
            from_code_root,
        ).splitlines()
    )
    assert from_code_root == f"app/{from_project}"
    assert (paths.repo_root / from_project).is_file()
    assert (paths.repo_root / from_project) != paths.deferred_work

    out = verify.verify_dev(
        task,
        paths,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
        engine_written=(from_code_root,),
    )

    assert out.ok
    assert out.park_proof_skipped is True
    assert out.park_zero_diff is True

    misrooted = verify.verify_dev(
        task,
        paths,
        dev_result(sp, park_asserted=True),
        review_enabled=False,
        operator_park=True,
        engine_written=(from_project,),
    )

    assert misrooted.ok
    assert misrooted.park_proof_skipped is True
    assert misrooted.park_zero_diff is False

    # Graded HERE, after both verifications, rather than beside the seed call: the seeder
    # writes and returns these exact bytes, so a check placed there grades nothing. What
    # is worth grading is that the file the misrooted spelling names IS the seeded decoy
    # and that nothing in `verify_dev` disturbed it — so the `False` above is about the
    # pathspec landing on a real, unrelated, unchanged file rather than on residue.
    assert paths.repo_root / from_project == decoy
    assert decoy.is_file() and decoy.read_bytes() == decoy_bytes


def test_verify_dev_refuses_a_bare_spec_flip_under_the_monorepo_shape(project):
    """The OUTCOME assertion the sibling shape cannot make (DW-9).

    An attempt whose only residue is its own spec's status flip and the board has
    produced nothing, and the proof-of-work gate must say so. That refusal is only
    reachable when the exclusions actually MATCH: git has to recognise
    `app/_bmad-output/.../sprint-status.yaml` and the spec as excluded before its
    tracked-diff probe can come back empty.

    Under the sibling shape this is unaskable — the artifacts sit outside the code
    tree, so a `project`-rooted exclude names nothing there, but so does a correct
    one, and `_changes_since` answers False either way. The two seam rows above
    say exactly that about their own fixture; this row is the counterexample their
    prose now points at.

    Ablation: force `root=paths.project` at the `verify_dev_exclude_relpaths` call
    site inside `_verify_shared_gates.proof_of_work_probe` and this reddens with
    `ok=True` — the exclusions stop matching the two tracked bookkeeping changes,
    which then count as the work the attempt never did.

    Deliberately asserts the SPECIFIC reason: `not out.ok` alone passes for every
    other gate this function runs (workflow tag, status, baseline match, sprint
    pair), none of which is what this row is about.
    """
    paths = nested_repo_root_paths(project)
    # the premise the refusal rests on: genuinely divergent, and genuinely NESTED.
    # `!=` alone is satisfied by the sibling shape, under which the exclusions
    # match nothing and this row would grade a different question entirely.
    assert paths.project != paths.repo_root
    assert paths.project.parent == paths.repo_root
    # Seed the bookkeeping as tracked content first. The attempt below then
    # exercises git's exclude pathspec branch, not only the separate untracked
    # filtering branch in `_changes_since`.
    initial_baseline = verify.rev_parse_head(paths.repo_root)
    write_sprint(paths, {"1-1-a": "ready-for-dev"})
    sp = spec_path(paths, "1-1-a")
    write_spec(sp, "ready-for-dev", initial_baseline)
    git(
        paths.repo_root,
        "add",
        paths.sprint_status.relative_to(paths.repo_root).as_posix(),
        sp.relative_to(paths.repo_root).as_posix(),
    )
    git(paths.repo_root, "commit", "-q", "-m", "seed tracked BMAD bookkeeping")

    task = StoryTask(story_key="1-1-a", epic=1)
    # the baseline is stamped where the session's cwd is: the CODE tree
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    write_sprint(paths, {"1-1-a": "review"})
    write_spec(sp, "in-review", task.baseline_commit)
    # ...and no source edit at all: the spec flip and the board ARE the residue

    out = verify.verify_dev(task, paths, dev_result(sp))

    assert not out.ok
    assert out.reason == "no changes in worktree since baseline commit"
    # the same attempt with one real source edit passes, so the refusal above is
    # about the missing work and not about the fixture being unusable
    (paths.project / "src.txt").write_text("real work\n", encoding="utf-8")
    assert verify.verify_dev(task, paths, dev_result(sp)).ok


def test_verify_dev_stories_refuses_bookkeeping_only_changes_under_the_monorepo_shape(project):
    """The stories-mode twin of the outcome row above (DW-9).

    `_stories_relpaths` had a VALUE row and a SEAM row but no outcome row, so its
    production caller — the stories-mode proof-of-work gate — was still graded
    solely by `test_verify_dev_stories_roots_its_exclude_on_the_code_tree`, whose
    own amended docstring now says that fixture cannot separate the two roots. A
    value row proves the helper computes the right string; only this proves the
    gate ACTS on it.

    Same construction as `test_verify_dev_refuses_a_bare_spec_flip_under_the_monorepo_shape`,
    driving `verify_dev_stories` instead: the attempt's residue is only bookkeeping
    git must recognise as excluded before the tracked-diff probe can come back empty.
    Nested, the exclude is `app/_bmad-output/planning-artifacts/epic-a/...`; rooted
    on `project` it loses the `app/` prefix, matches nothing in the code tree, and
    the bookkeeping then counts as the work the attempt never did.

    The residue is deliberately NOT the driven story's own spec. That file is
    already excluded by `verify_dev_exclude_relpaths` (the gate's own
    `spec_path` exclusion), so a row whose only residue was the spec refuses
    identically whichever root `_stories_relpaths` was given — it grades a
    different exclude and passes the relevant ablation. The residue is therefore
    the two paths ONLY `_stories_relpaths` covers, one per element of its returned
    tuple: the `stories.yaml` manifest, and a sibling record under `stories/`.

    Ablation: pass `paths.project` to `_stories_relpaths` at its call site in
    `verify_dev_stories` and this reddens with `ok=True`.

    Asserts the SPECIFIC reason for the reason the dev twin gives: `not out.ok`
    alone is reachable from every other gate this function runs (spec resolution,
    id prefix, workflow tag, status, baseline match).
    """
    paths = nested_repo_root_paths(project)
    assert paths.project != paths.repo_root
    assert paths.project.parent == paths.repo_root
    spec_folder = paths.planning_artifacts / "epic-a"
    initial_baseline = verify.rev_parse_head(paths.repo_root)
    sp = write_story(spec_folder, "1", "x", "ready-for-dev", initial_baseline)
    manifest = spec_folder / "stories.yaml"
    manifest.write_text("stories: [1]\n", encoding="utf-8")
    sibling = write_story(spec_folder, "2", "y", "draft", initial_baseline)
    git(
        paths.repo_root,
        "add",
        spec_folder.relative_to(paths.repo_root).as_posix(),
    )
    git(paths.repo_root, "commit", "-q", "-m", "seed tracked stories bookkeeping")

    task = StoryTask(story_key="1", epic=1)
    # stamped where the session's cwd is: the CODE tree
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    write_story(spec_folder, "1", "x", "done", task.baseline_commit)
    # The manifest and sibling record are tracked modifications, so git itself
    # must honor both pathspecs returned by `_stories_relpaths`.
    manifest.write_text("stories: [1, 2]\n", encoding="utf-8")
    write_spec(sibling, "done", task.baseline_commit)

    out = verify.verify_dev_stories(
        task, paths, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )

    assert not out.ok
    assert out.reason == "no changes in worktree since baseline commit"
    # the same attempt with one real source edit passes, so the refusal above is
    # about the missing work and not about the fixture being unusable
    (paths.project / "src.txt").write_text("real work\n", encoding="utf-8")
    assert verify.verify_dev_stories(
        task, paths, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    ).ok


def test_changes_since_reports_a_git_refusal_and_has_changes_since_collapses_it(project):
    """The two-function split, at its own layer: `_changes_since` answers the
    tri-state and `has_changes_since` is its fail-open collapse.

    `git diff --quiet` uses rc 0 / rc 1 for its two real answers, so any other rc
    is git failing rather than answering. A GATE must read that as "there are
    changes" — uncertainty keeps the stricter path, which is the long-standing
    behavior this asserts unchanged — while an OBSERVER (the parked leg's skipped
    proof-of-work record) must be able to say "unknown" rather than file a
    confident answer git never gave.

    Both are asserted against ONE refusal so the collapse is pinned as a collapse:
    the same call that answers `None` here answers `True` there. Ablation: make
    `has_changes_since` return the tri-state unchanged and its assertion fails on
    `None is True`; make `_changes_since` fold rc 128 back into `True` and its own
    assertion fails.

    The refusal is real rather than injected — an all-zero oid no repository
    resolves — so this row also carries the premise the park observation rows rest
    on."""
    baseline = "0" * 40

    assert verify._changes_since(project.project, baseline) is None
    assert verify.has_changes_since(project.project, baseline) is True

    # and a resolvable baseline is untouched by the split: both answer the same
    # real question, `False` on a tree that has not moved
    head = verify.rev_parse_head(project.project)
    assert verify._changes_since(project.project, head) is False
    assert verify.has_changes_since(project.project, head) is False


@pytest.mark.parametrize("literal_path", [None, "src.txt"], ids=["whole-tree", "literal-path"])
def test_changes_since_reports_untracked_enumeration_fault_as_unknown(
    project, monkeypatch, literal_path
):
    """Tracked diff and untracked enumeration are halves of one tri-state answer.
    Once the clean tracked half succeeds, a `GitError` from the untracked half is
    unknown too; both public boolean boundaries then fail open to changed.

    Ablation: delete `_changes_since`'s `except GitError: return None` and both
    rows raise instead of reaching either fail-open boundary.
    """
    baseline = verify.rev_parse_head(project.project)

    def boom(_repo):
        raise verify.GitError("untracked enumeration failed")

    monkeypatch.setattr(verify, "untracked_files", boom)

    assert verify._changes_since(project.project, baseline, literal_path=literal_path) is None
    if literal_path is None:
        assert verify.has_changes_since(project.project, baseline) is True
    else:
        assert verify.path_changed_since(project.project, baseline, literal_path) is True


def test_has_changes_since_subtracts_baseline_untracked(project):
    """Untracked files already on disk when the baseline snapshot was taken are
    not this session's work. `None` deliberately keeps counting all of them —
    the opposite of `attempt_dirty`'s ignore-all — so a pre-snapshot run's
    proof-of-work gate is never silently weakened."""
    baseline = verify.rev_parse_head(project.project)
    (project.project / "residue.txt").write_text("left by an earlier halt\n")

    assert verify.has_changes_since(project.project, baseline) is True
    assert verify.has_changes_since(project.project, baseline, baseline_untracked=None) is True
    assert verify.has_changes_since(project.project, baseline, include_untracked=False) is False
    assert (
        verify.has_changes_since(project.project, baseline, baseline_untracked=["residue.txt"])
        is False
    )

    # a file created after the snapshot is this session's
    (project.project / "fresh.txt").write_text("this session\n")
    assert (
        verify.has_changes_since(project.project, baseline, baseline_untracked=["residue.txt"])
        is True
    )
    # and a tracked edit counts regardless of how complete the snapshot is
    (project.project / "fresh.txt").unlink()
    (project.project / "src.txt").write_text("real\n")
    assert (
        verify.has_changes_since(project.project, baseline, baseline_untracked=["residue.txt"])
        is True
    )
    assert verify.has_changes_since(project.project, baseline, include_untracked=False) is True


def test_verify_dev_exclude_relpaths_is_file_granular(project):
    """Excludes only the sprint-status ledger and the session's own claimed spec
    file — sibling artifact-folder content (deferred-work.md, other stories' specs)
    is left un-excluded so it can register as real work."""
    sp = spec_path(project, "1-1-a")
    rels = verify.verify_dev_exclude_relpaths(project, sp, root=project.repo_root)
    assert "_bmad-output/implementation-artifacts/sprint-status.yaml" in rels
    assert "_bmad-output/implementation-artifacts/spec-1-1-a.md" in rels
    assert "_bmad-output/implementation-artifacts" not in rels
    # output_folder itself is NOT excluded here — it is the parent dir of
    # implementation_artifacts in the standard layout, so excluding it as a
    # prefix would swallow the artifact dirs' content right back out of view.
    assert "_bmad-output" not in rels
    assert "_bmad-output/implementation-artifacts/deferred-work.md" not in rels


def test_verify_dev_exclude_relpaths_includes_latched_restore_patch(project):
    """T4 (patch-restore x #79): a latched intent-gap patch file joins the
    file-granular excludes — absolute or project-relative, both derive the same
    repo-relative entry; no latch leaves the excludes unchanged."""
    sp = spec_path(project, "1-1-a")
    patch = project.implementation_artifacts / "attempt.patch"
    rel = "_bmad-output/implementation-artifacts/attempt.patch"
    assert rel in verify.verify_dev_exclude_relpaths(
        project, sp, str(patch), root=project.repo_root
    )
    assert rel in verify.verify_dev_exclude_relpaths(project, sp, rel, root=project.repo_root)
    assert rel not in verify.verify_dev_exclude_relpaths(project, sp, root=project.repo_root)


def test_verify_dev_exclude_relpaths_omits_only_an_uncertain_candidate(project, monkeypatch):
    """A refused exclude is dropped while healthy siblings retain order and normalized
    relpaths, using the canonical project snapshot without resolving it again.

    ABLATION A1: restore `paths.project.resolve()` and this test raises on the scoped
    project-root refusal before producing excludes. ABLATION A2: narrow the candidate
    guard back to `ValueError` and it raises on the refused spec instead of omitting it.
    """
    refused_spec = spec_path(project, "1-1-a")
    patch = project.implementation_artifacts / "attempt.patch"
    refuse_to_resolve(monkeypatch, project.project, refused_spec)

    assert verify.verify_dev_exclude_relpaths(
        project, refused_spec, str(patch), root=project.repo_root
    ) == (
        "_bmad-output/implementation-artifacts/sprint-status.yaml",
        "_bmad-output/implementation-artifacts/attempt.patch",
    )


def test_verify_dev_latched_restore_patch_is_not_proof_of_work(project):
    """T4 (patch-restore x #79): the latched patch file is untracked halt residue
    under the protected artifact dirs — it survives every reset, so counting it
    would let a restore re-drive whose session produced nothing pass the
    proof-of-work gate on the patch's mere presence. The gate must key on the
    APPLIED work (tracked diff from baseline), not the patch that carried it."""
    write_sprint(project, {"1-1-a": "review"})
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", "NO_VCS")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "baseline")
    task = make_task(project)
    patch = project.implementation_artifacts / "attempt.patch"
    patch.write_text("stale attempt diff\n", encoding="utf-8")  # untracked residue

    # control: unlatched, the residue is indistinguishable from session work and
    # passes the gate — exactly the vacuous pass the latch exclusion prevents
    assert verify.verify_dev(task, project, dev_result(sp)).ok

    task.restore_patch = str(patch)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "no changes" in out.reason


def test_verify_dev_stories_latched_restore_patch_is_not_proof_of_work(project):
    """The same T4 exclusion, reached through the stories gate. `_verify_shared_gates`
    derives it from `task.restore_patch` for every mode, so a mode that forgets to
    thread the latch through can no longer regress silently (#91)."""
    spec_folder = project.planning_artifacts / "epic-a"
    task = make_stories_task(project, "1")
    sp = write_story(spec_folder, "1", "x", "done", "NO_VCS")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "baseline")
    task.baseline_commit = verify.rev_parse_head(project.project)
    patch = project.implementation_artifacts / "attempt.patch"
    patch.write_text("stale attempt diff\n", encoding="utf-8")  # untracked residue

    # control: unlatched, the residue passes for real session work
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert out.ok

    task.restore_patch = str(patch)
    out = verify.verify_dev_stories(
        task, project, dev_result(sp), spec_folder=spec_folder, review_enabled=False
    )
    assert not out.ok and "no changes" in out.reason


def test_resolve_restore_path_joins_only_relative_latches(tmp_path):
    """The one normalizer behind engine/verify/cli/runs (#91): absolute latches pass
    through untouched, relative ones anchor on the caller's root, and nothing is
    `.resolve()`d (the CLI adds that itself, for its containment check)."""
    absolute = tmp_path / "sub" / "attempt.patch"
    assert verify.resolve_restore_path(str(absolute), tmp_path / "other") == absolute
    assert verify.resolve_restore_path("art/attempt.patch", tmp_path) == tmp_path / "art" / (
        "attempt.patch"
    )
    # no normalization: the `..` survives, so a containment check still sees it
    assert ".." in str(verify.resolve_restore_path("../escape.patch", tmp_path))


def test_verify_dev_baseline_era_untracked_is_not_proof_of_work(project):
    """#88: the from-scratch case the T4 latch exclusion cannot reach. After an
    intent-gap halt the saved patch is untracked residue under the protected
    artifact dirs, and a from-scratch re-arm (`restore_patch=None`) never learns
    its path — but the re-arm's snapshot captured it. Subtracting
    `baseline_untracked` is the only mechanical close: a re-driven session that
    produced nothing but a status flip must not pass the gate on that residue."""
    write_sprint(project, {"1-1-a": "review"})
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", "NO_VCS")
    git(project.project, "add", "-A")
    git(project.project, "commit", "-q", "-m", "baseline")
    task = make_task(project)
    residue = project.implementation_artifacts / "attempt.patch"
    residue.write_text("stale intent-gap diff\n", encoding="utf-8")
    rel = residue.relative_to(project.project).as_posix()

    # no latch (from-scratch re-arm) — only the snapshot can rule the residue out
    assert task.restore_patch is None
    task.baseline_untracked = [rel]
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "no changes" in out.reason

    # None (a pre-snapshot run) still counts every untracked file: the gate fails
    # open toward "work happened", never toward a silently disabled gate
    task.baseline_untracked = None
    assert verify.verify_dev(task, project, dev_result(sp)).ok

    # real work passes with the snapshot in place
    task.baseline_untracked = [rel]
    (project.project / "src.txt").write_text("real work\n")
    assert verify.verify_dev(task, project, dev_result(sp)).ok


def test_verify_dev_baseline_gate_reads_the_skills_baseline_revision_key(project):
    """#89: the generic bmad-dev-auto skill's step-03 stamps `baseline_revision`;
    `baseline_commit` exists only in the orchestrator's synthesized result.json.
    Reading just the latter made the baseline-match gate dead code in production
    (an absent key skips the check), so a spec claiming a foreign baseline sailed
    through. Masked for years by fixtures that stamped the key the skill never
    writes."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")

    write_spec(sp, "in-review", "0" * 40)  # a foreign baseline, skill-style key
    body = sp.read_text()
    assert "baseline_revision:" in body and "baseline_commit:" not in body
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason

    # matching baseline + real work → the gate passes
    write_spec(sp, "in-review", task.baseline_commit)
    (project.project / "src.txt").write_text("real work\n")
    assert verify.verify_dev(task, project, dev_result(sp)).ok


def test_verify_dev_accepts_an_optional_baseline_claim_but_still_requires_work(project):
    """A missing baseline claim is valid, but it does not disable proof-of-work:
    the orchestrator-owned task baseline remains the measurement authority."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", OMIT)
    body = sp.read_text()
    assert "baseline_revision:" not in body and "baseline_commit:" not in body

    no_work = verify.verify_dev(task, project, dev_result(sp))
    assert not no_work.ok and "no changes in worktree since baseline commit" in no_work.reason

    (project.project / "src.txt").write_text("real work\n")
    git(project.project, "add", "src.txt")
    git(project.project, "commit", "-q", "-m", "real work after task baseline")
    assert verify.verify_dev(task, project, dev_result(sp)).ok


def test_verify_dev_baseline_gate_prefers_the_fresh_revision_over_a_stale_legacy_key(project):
    """#716: a spec carrying BOTH keys is what `runs.rearm_escalation` produces —
    it inserts `baseline_revision` and never removes a pre-existing
    `baseline_commit`. The gate must judge the value the skill just wrote, not the
    leftover.

    Ablation: swap `_BASELINE_KEYS` back to ("baseline_commit", "baseline_revision")
    and this row reddens with "does not match", which is precisely the attempt this
    bug burned — everything the session did was correct.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit, legacy_baseline="0" * 40)
    body = sp.read_text()
    assert "baseline_revision:" in body and "baseline_commit:" in body  # the dual-key shape
    (project.project / "src.txt").write_text("real work\n")

    assert verify.verify_dev(task, project, dev_result(sp)).ok


@pytest.mark.parametrize("legacy", ["", None])
def test_verify_dev_baseline_gate_skips_an_unusable_legacy_key(project, legacy):
    """An EMPTY (`baseline_commit: ''`) or YAML-null (bare `baseline_commit:`) legacy
    key must not shadow the fresh claim. `dict.get`'s default fires only on a MISSING
    key, so the empty value used to be selected and read back as "no claim" — which
    skips the baseline-match check entirely, on the very spec shape the re-arm writes.

    Ablation: drop the `if value:` / `if raw is None` guards in `auto_dev_baseline_of`
    and the gate stops checking (the empty case) or fails on the token "None" (the
    null case); either way the pairing below no longer holds.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    (project.project / "src.txt").write_text("real work\n")

    # the fresh key still decides: matching passes ...
    write_spec(sp, "in-review", task.baseline_commit, legacy_baseline=legacy)
    assert verify.verify_dev(task, project, dev_result(sp)).ok
    # ... and a foreign fresh key is still REFUSED (the gate is live, not skipped)
    write_spec(sp, "in-review", "0" * 40, legacy_baseline=legacy)
    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_baseline_gate_refuses_a_stale_revision_beside_a_matching_legacy_key(project):
    """The reverse-mismatch row, and a DELIBERATE tightening: `baseline_revision`
    wins whenever it is non-empty, so a stale fresh key is refused even though the
    legacy key names the right commit. That is the point of a precedence rule —
    the stale field cannot override in EITHER direction, and a spec whose two keys
    disagree is not silently rescued by whichever one happens to match.

    Ablation: make the reader prefer whichever key matches and this row passes,
    which is the "reads as green for the wrong reason" outcome it exists to refuse.
    """
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", "0" * 40, legacy_baseline=task.baseline_commit)
    (project.project / "src.txt").write_text("real work\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "does not match" in out.reason


def test_verify_dev_baseline_gate_reads_a_legacy_only_spec(project):
    """Back-compat: a spec predating the `baseline_revision` rename claims only
    `baseline_commit`, and the gate must still read it."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", OMIT, legacy_baseline=task.baseline_commit)
    body = sp.read_text()
    assert "baseline_revision:" not in body and "baseline_commit:" in body
    (project.project / "src.txt").write_text("real work\n")

    assert verify.verify_dev(task, project, dev_result(sp)).ok


def test_verify_dev_exclude_relpaths_normalizes_dotdot_segments(project):
    """A spec_path with a lexical '..' hop (as an un-normalized session-reported
    spec_file could produce) must resolve to the same exclude entry as the plain
    path — otherwise the raw string wouldn't match git's own normalized path
    output, silently defeating the exclude for that spec."""
    sp = spec_path(project, "1-1-a")
    messy = (
        project.output_folder / "planning-artifacts" / ".." / "implementation-artifacts" / sp.name
    )
    assert messy != sp  # genuinely a different (messier) Path object
    assert verify.verify_dev_exclude_relpaths(
        project, sp, root=project.repo_root
    ) == verify.verify_dev_exclude_relpaths(project, messy, root=project.repo_root)


def test_verify_dev_own_spec_status_flip_via_dotdot_path_is_not_real_work(project):
    """End-to-end regression: a dev result.json claiming its own spec through a
    '..'-laden path (but pointing at the same on-disk file) must not let a bare
    status flip slip past the proof-of-work gate."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    messy = (
        project.output_folder / "planning-artifacts" / ".." / "implementation-artifacts" / sp.name
    )
    assert messy.is_file()  # same on-disk file as sp, reached via a messier path

    out = verify.verify_dev(task, project, dev_result(messy))
    assert not out.ok and "no changes" in out.reason


def test_has_changes_since_ledger_content_counts_with_narrow_exclude(project):
    """Reproduces KNOWN-BUG-ledger-only-story-false-no-changes.md: a story whose
    entire authorized diff is sibling ledger content must not read as 'no
    changes', while a bare own-spec + sprint-status bookkeeping edit still does."""
    baseline = verify.rev_parse_head(project.project)
    sp = spec_path(project, "1-1-a")
    exclude = verify.verify_dev_exclude_relpaths(project, sp, root=project.repo_root)

    sp.write_text("bookkeeping\n")
    project.sprint_status.write_text("bookkeeping\n")
    assert verify.has_changes_since(project.project, baseline, exclude=exclude) is False

    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("### DW-1: reconciled\n\nstatus: done\n")
    assert verify.has_changes_since(project.project, baseline, exclude=exclude) is True


def test_verify_dev_ledger_only_story_counts_as_real_work(project):
    """A 'paper-trail reconciliation only' story (KNOWN-BUG-ledger-only-story-
    false-no-changes.md) whose entire real diff sits under implementation_artifacts
    (e.g. deferred-work.md) must pass, not false-negative 'no changes'."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    project.deferred_work.parent.mkdir(parents=True, exist_ok=True)
    project.deferred_work.write_text("### DW-1: reconciled\n\nstatus: done\n")

    out = verify.verify_dev(task, project, dev_result(sp))
    assert out.ok


def test_verify_dev_own_spec_status_flip_alone_is_not_real_work(project):
    """Guards the original loophole the exclusion targets: flipping only the
    session's own spec status (plus routine sprint-status bookkeeping) must
    still retry as 'no changes', even with the narrower file-level exclude."""
    write_sprint(project, {"1-1-a": "review"})
    task = make_task(project)
    sp = spec_path(project, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)

    out = verify.verify_dev(task, project, dev_result(sp))
    assert not out.ok and "no changes" in out.reason


def test_spec_within_roots(project, tmp_path):
    """Specs under the project / artifact roots are writable; an out-of-tree
    absolute path is refused (guards the reconcile mutation)."""
    assert verify.spec_within_roots(project.implementation_artifacts / "spec-x.md", project)
    assert verify.spec_within_roots(project.project / "anywhere.md", project)
    assert verify.spec_within_roots(project.output_folder, project)  # the root itself
    # an artifact root configured OUTSIDE project is still a valid root
    external_impl = tmp_path / "external-artifacts"
    external_impl.mkdir()
    external = dataclasses.replace(project, implementation_artifacts=external_impl)
    assert verify.spec_within_roots(external_impl / "spec-x.md", external)
    outside = tmp_path / "outside" / "spec.md"
    assert verify.spec_within_roots(outside, project) is False
    assert verify.spec_within_roots(Path("/etc/passwd"), project) is False


def _refuse_resolution_as(monkeypatch, target: Path, error_type: type[Exception]) -> None:
    """Make `target` fail to resolve in the named class, through the shared seam.

    Every class goes through `refuse_to_resolve`'s `error=` keyword. The `OSError` branch
    used to take that seam while every other class got a local `Path.resolve` stub beside
    it, which left the parametrized rows below differing by FAULT SEAM as well as by
    class — only the seam clears `platform_util._LEXICAL_FALLBACK_NOTED`, so the two rows
    were not the controlled comparison their parametrization claims.
    """
    refuse_to_resolve(monkeypatch, target, error=error_type("injected resolution uncertainty"))


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_spec_within_roots_refuses_uncertain_reported_path(
    project, tmp_path, monkeypatch, error_type
):
    """A session-reported spec is untrusted when it cannot be resolved. Ablation
    target: move the reported-path resolve above the centralized guard and each
    error row raises instead of returning the fail-closed False."""
    reported = tmp_path / "reported" / "spec.md"
    _refuse_resolution_as(monkeypatch, reported, error_type)

    assert verify.spec_within_roots(reported, project) is False


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
@pytest.mark.parametrize(
    "root_name",
    ["project", "output_folder", "implementation_artifacts", "planning_artifacts"],
)
def test_spec_within_roots_refuses_uncertain_trusted_root(
    project, tmp_path, monkeypatch, error_type, root_name
):
    """Every trusted root must resolve before containment can be trusted. Ablation
    target: move trusted-root resolution outside the centralized guard and the
    corresponding root/error row raises instead of returning fail-closed False."""
    reported = tmp_path / "outside" / "spec.md"
    _refuse_resolution_as(monkeypatch, getattr(project, root_name), error_type)

    assert verify.spec_within_roots(reported, project) is False


@pytest.mark.parametrize("resolve_fault", NUL_PATH_RESOLVE_FAULTS)
@pytest.mark.parametrize(
    "refused_operand",
    ["reported", "project", "output_folder", "implementation_artifacts", "planning_artifacts"],
)
def test_spec_within_roots_refuses_value_error_family_from_every_operand(
    project, tmp_path, monkeypatch, resolve_fault, refused_operand
):
    reported = tmp_path / "outside" / "spec.md"
    refused = reported if refused_operand == "reported" else getattr(project, refused_operand)
    refuse_to_resolve(monkeypatch, refused, error=resolve_fault)

    assert verify.spec_within_roots(reported, project) is False


def test_commits_above_empty_at_baseline(project):
    """HEAD sitting at baseline has no attempt commits to preserve."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    assert verify.commits_above(repo, baseline) == []


def test_commits_above_lists_attempt_commits_newest_first(project):
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "impl.txt").write_text("work\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attempt work")
    head = verify.rev_parse_head(repo)
    commits = verify.commits_above(repo, baseline)
    assert commits == [head]


def _commit_files(repo: Path, message: str, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (repo / rel).write_text(text)
    git(repo, "add", "--", *files)
    git(repo, "commit", "-q", "-m", message)
    return verify.rev_parse_head(repo)


def test_bookkeeping_only_commits_filters_mixed_commits(project):
    """#772: only a commit whose own change set is exactly the ledger is
    bookkeeping-only. A commit that ALSO carries other work, one that touches
    only other work, a merge (whose plain `diff-tree` names nothing) and an empty
    commit all stay out — a misrecorded sha never filters real work out of a
    preserve range. A sha git cannot read raises rather than reading as "not
    bookkeeping".

    Ablation: replace `names == {rel}` with `rel in names` and the mixed commit
    joins the result; with `names <= {rel}` the merge and the empty commit do."""
    repo = project.project
    ledger = "deferred-work.md"
    trunk = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    only_ledger = _commit_files(repo, "ledger", {ledger: "DW-1\n"})
    mixed = _commit_files(repo, "ledger + work", {ledger: "DW-2\n", "src.txt": "work\n"})
    other = _commit_files(repo, "work", {"other.txt": "other\n"})
    git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    empty = verify.rev_parse_head(repo)
    git(repo, "checkout", "-q", "-b", "side", only_ledger)
    _commit_files(repo, "side work", {"side.txt": "side\n"})
    git(repo, "checkout", "-q", trunk)
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    merge = verify.rev_parse_head(repo)

    found = verify.bookkeeping_only_commits(repo, [only_ledger, mixed, other, empty, merge], ledger)

    assert found == {only_ledger}
    assert verify.bookkeeping_only_commits(repo, [], ledger) == set()
    with pytest.raises(verify.GitError, match="diff-tree"):
        verify.bookkeeping_only_commits(repo, [only_ledger, "0" * 40], ledger)


def test_path_absent_at_revision_reads_presence_and_raises_on_git_failure(project):
    """#772: the ledger's `added` bit — absence is a successful empty `ls-tree`
    answer; a tracked file or a directory both read as present, and an unreadable
    revision raises instead of reading as "absent".

    Ablation: make `_entry_at_revision` return None on a nonzero `ls-tree` and the
    raise below fails."""
    repo = project.project
    nested = repo / "dir" / "f.txt"
    nested.parent.mkdir()
    nested.write_text("x\n")
    git(repo, "add", "dir")
    git(repo, "commit", "-q", "-m", "nested")
    head = verify.rev_parse_head(repo)

    assert verify.path_absent_at_revision(repo, head, "src.txt") is False
    assert verify.path_absent_at_revision(repo, head, "dir") is False
    assert verify.path_absent_at_revision(repo, head, "dir/f.txt") is False
    assert verify.path_absent_at_revision(repo, head, "missing.md") is True
    with pytest.raises(verify.GitError, match="ls-tree"):
        verify.path_absent_at_revision(repo, "not-a-revision", "src.txt")


def test_pinned_revision_preservation_does_not_follow_checkout_head(project):
    """A named story tip, not whichever branch the caller has checked out, is parked."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    git(repo, "checkout", "-q", "-b", "story-tip")
    (repo / "story.txt").write_text("story\n", encoding="utf-8")
    git(repo, "add", "story.txt")
    git(repo, "commit", "-q", "-m", "story work")
    story_tip = verify.rev_parse_head(repo)
    git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    git(repo, "add", "main.txt")
    git(repo, "commit", "-q", "-m", "main moved")
    main_tip = verify.rev_parse_head(repo)

    commits = verify.commits_above(repo, baseline, story_tip)
    ref = verify.preserve_commits(
        repo,
        baseline,
        "attempt-preserve/run-story",
        commits=commits,
        revision=story_tip,
    )

    assert ref == "attempt-preserve/run-story"
    assert git(repo, "rev-parse", ref) == story_tip
    assert git(repo, "rev-parse", ref) != main_tip


def test_reset_branch_if_tip_refuses_a_concurrent_move(project):
    """CAS failure leaves the rival tip intact.

    INVERSE ablation: replace ``update-ref <new> <old>`` with an unconditional
    branch force-update and this test loses ``rival_tip``.
    """
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    git(repo, "branch", "story", baseline)
    git(repo, "checkout", "-q", "story")
    git(repo, "commit", "--allow-empty", "-q", "-m", "old story tip")
    old_tip = verify.rev_parse_head(repo)
    git(repo, "commit", "--allow-empty", "-q", "-m", "rival advances")
    rival_tip = verify.rev_parse_head(repo)
    git(repo, "checkout", "-q", "main")

    with pytest.raises(verify.GitError):
        verify.reset_branch_if_tip(repo, "story", baseline, old_tip)

    assert git(repo, "rev-parse", "story") == rival_tip


def test_reset_branch_if_tip_does_not_follow_symbolic_story_ref(project):
    """A story ref must never redirect its reset onto the branch it names.

    Ablation: remove ``--no-deref`` and update-ref resets ``main`` through the
    symbolic story ref instead of replacing the named ref itself.
    """
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "advance-symbolic-main.txt").write_text("main stays here\n", encoding="utf-8")
    git(repo, "add", "advance-symbolic-main.txt")
    git(repo, "commit", "-q", "-m", "advance main before symbolic reset")
    main_tip = verify.rev_parse_head(repo)
    git(repo, "symbolic-ref", "refs/heads/story", "refs/heads/main")

    verify.reset_branch_if_tip(repo, "story", baseline, main_tip)

    assert verify.rev_parse_head(repo) == main_tip
    assert git(repo, "rev-parse", "refs/heads/story") == baseline


def test_preserve_commits_survives_reset_and_gc(project):
    """The parked ref keeps committed attempt work reachable through the exact
    destructive sequence safe_rollback performs (reset --hard baseline) and a gc."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "impl.txt").write_text("committed work\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attempt work")
    head = verify.rev_parse_head(repo)

    ref = verify.preserve_commits(repo, baseline, "attempt-preserve/run-abc12345")
    assert ref == "attempt-preserve/run-abc12345"

    git(repo, "reset", "--hard", baseline)
    git(repo, "gc", "--prune=now")

    assert verify.rev_parse_head(repo) == baseline  # reset landed
    assert git(repo, "rev-parse", ref).strip() == head  # work still reachable by name
    assert (repo / "impl.txt").exists() is False  # gone from the working tree...
    git(repo, "checkout", ref, "--", "impl.txt")  # ...but recoverable
    assert (repo / "impl.txt").read_text() == "committed work\n"


def test_preserve_commits_noop_without_commits(project):
    """An uncommitted-only attempt (HEAD at baseline) creates no ref and returns
    None — the caller then resets as before."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "dirty.txt").write_text("uncommitted\n")  # dirty but never committed
    assert verify.preserve_commits(repo, baseline, "attempt-preserve/run-none") is None
    assert git(repo, "branch", "--list", "attempt-preserve/run-none").strip() == ""


def test_preserve_commits_raises_on_branch_failure(project):
    """When commits exist but the branch cannot be created (here, an illegal ref
    name), raise GitError — never return None, so a caller can't mistake a
    preservation failure for a harmless no-op and reset past committed work."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "impl.txt").write_text("committed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attempt work")
    with pytest.raises(verify.GitError):
        verify.preserve_commits(repo, baseline, "bad..ref")  # ".." is an illegal git ref name


def _dated_commit(repo, message, date):
    """Empty commit with a forced committer date, so ref-age ordering across
    branches is deterministic (back-to-back commits share a same-second date)."""
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", message],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    )


def _preserve_ref_names(repo):
    out = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/attempt-preserve/")
    return sorted(line for line in out.splitlines() if line)


def test_prune_preserve_refs_deletes_oldest_beyond_keep(project):
    """5 preserve refs, keep=3: the 2 oldest by committer date are deleted (and
    returned); the 3 newest survive. Dates deliberately disagree with creation/
    name order, so this proves committer-date ordering — not name or creation
    order."""
    repo = project.project
    # ref index -> date rank: run-2 is oldest, run-4 second-oldest, run-1 newest
    for i, day in ((0, 3), (1, 5), (2, 1), (3, 4), (4, 2)):
        _dated_commit(repo, f"attempt {i}", f"2026-01-0{day}T12:00:00")
        git(repo, "branch", "-f", f"attempt-preserve/run-{i}")

    deleted = verify.prune_preserve_refs(repo, keep=3)

    assert sorted(deleted) == ["attempt-preserve/run-2", "attempt-preserve/run-4"]
    assert _preserve_ref_names(repo) == [f"attempt-preserve/run-{i}" for i in (0, 1, 3)]


def test_prune_preserve_refs_at_or_under_budget_noop(project):
    """At/under budget (refs <= keep) nothing is deleted."""
    repo = project.project
    for i in range(3):
        _dated_commit(repo, f"attempt {i}", f"2026-01-0{i + 1}T12:00:00")
        git(repo, "branch", "-f", f"attempt-preserve/run-{i}")
    assert verify.prune_preserve_refs(repo, keep=3) == []
    assert len(_preserve_ref_names(repo)) == 3


def test_prune_preserve_refs_keep_zero_never_prunes(project):
    """keep=0 means "never prune" — no ref is deleted no matter how many exist."""
    repo = project.project
    for i in range(4):
        _dated_commit(repo, f"attempt {i}", f"2026-01-0{i + 1}T12:00:00")
        git(repo, "branch", "-f", f"attempt-preserve/run-{i}")
    assert verify.prune_preserve_refs(repo, keep=0) == []
    assert len(_preserve_ref_names(repo)) == 4


def test_prune_preserve_refs_ignores_other_branches(project):
    """Only attempt-preserve/* refs are considered or deleted: user and unit
    branches alongside them never count against the budget and are never
    touched, however old they are."""
    repo = project.project
    _dated_commit(repo, "old user work", "2025-06-01T12:00:00")
    git(repo, "branch", "-f", "feature/user-branch")
    git(repo, "branch", "-f", "bmad-loop/test-run/1-1-a")
    for i in range(2):
        _dated_commit(repo, f"attempt {i}", f"2026-01-0{i + 1}T12:00:00")
        git(repo, "branch", "-f", f"attempt-preserve/run-{i}")

    deleted = verify.prune_preserve_refs(repo, keep=1)

    assert deleted == ["attempt-preserve/run-0"]  # only the older preserve ref
    assert _preserve_ref_names(repo) == ["attempt-preserve/run-1"]
    assert git(repo, "branch", "--list", "feature/user-branch").strip() != ""
    assert git(repo, "branch", "--list", "bmad-loop/test-run/1-1-a").strip() != ""


def test_prune_preserve_refs_ties_break_by_refname(project):
    """Equal committer dates (same-second rollbacks, or two refs parked on the
    same commit) break by ascending refname — an explicit deterministic order,
    so the same repo state always prunes the same ref."""
    repo = project.project
    _dated_commit(repo, "tied attempts", "2026-01-01T12:00:00")
    git(repo, "branch", "-f", "attempt-preserve/tie-a")  # same commit ⇒ same date
    git(repo, "branch", "-f", "attempt-preserve/tie-b")
    _dated_commit(repo, "fresh attempt", "2026-01-02T12:00:00")
    git(repo, "branch", "-f", "attempt-preserve/newer")

    deleted = verify.prune_preserve_refs(repo, keep=2)

    # newest survives outright; within the tie, ascending refname wins (tie-a kept)
    assert deleted == ["attempt-preserve/tie-b"]
    assert _preserve_ref_names(repo) == ["attempt-preserve/newer", "attempt-preserve/tie-a"]


def test_prune_preserve_refs_continues_past_undeletable_ref(project):
    """A tail ref that can't be deleted (here: checked out) must not wedge the
    prune — the rest of the tail is still deleted, and the error raised at the
    end names both what was deleted and what was not."""
    repo = project.project
    for i in range(3):
        _dated_commit(repo, f"attempt {i}", f"2026-01-0{i + 1}T12:00:00")
        git(repo, "branch", "-f", f"attempt-preserve/run-{i}")
    git(repo, "checkout", "-q", "attempt-preserve/run-0")  # oldest tail ref is checked out

    with pytest.raises(verify.GitError) as excinfo:
        verify.prune_preserve_refs(repo, keep=1)

    # run-1 (the deletable tail ref) is gone; run-0 survived only because git
    # refuses to delete the checked-out branch; run-2 (newest) was kept
    assert _preserve_ref_names(repo) == ["attempt-preserve/run-0", "attempt-preserve/run-2"]
    assert "attempt-preserve/run-1" in str(excinfo.value)  # deleted, still auditable
    assert "attempt-preserve/run-0" in str(excinfo.value)  # the stuck ref is named
    # the destructive half is carried structurally, not just in the message
    assert isinstance(excinfo.value, verify.PrunePreserveError)
    assert excinfo.value.deleted == ["attempt-preserve/run-1"]
    assert len(excinfo.value.failed) == 1 and "run-0" in excinfo.value.failed[0]


def test_prune_preserve_refs_survives_host_noise(project):
    """REAL-GIT axis (#442): `make_git_noisy` gives the sandbox a git that warns on
    stderr at rc 0, which is the normal path on a host whose git config the
    orchestrator does not control. Against `_git`'s stdout+stderr merge the warning
    enters `_prune_refs`' ref list, lands in the `refs[keep:]` tail and is handed to
    `delete_branch`, which fails — so retention is WEDGED with a PrunePreserveError
    on every such host. The loud member of the family.

    The absence of the raise is the assertion, not `pytest.raises`: pre-fix this is
    the row that blows up. The kept refs are then re-read through `branch_exists`,
    because "did not raise" alone would also hold for a prune that deleted nothing.

    Ablation target: put `_prune_refs`' listing back on `_git` (the merge) and this
    fails alone, on the PrunePreserveError naming the warning line as an undeletable
    ref — the four sibling #442 rows stay green."""
    repo = project.project
    make_git_noisy(repo)
    for i in range(4):
        _dated_commit(repo, f"attempt {i}", f"2026-01-0{i + 1}T12:00:00")
        git(repo, "branch", "-f", f"attempt-preserve/run-{i}")

    deleted = verify.prune_preserve_refs(repo, 2)

    assert sorted(deleted) == ["attempt-preserve/run-0", "attempt-preserve/run-1"]
    assert verify.branch_exists(repo, "attempt-preserve/run-2")
    assert verify.branch_exists(repo, "attempt-preserve/run-3")


def _dirty_ref(repo, name):
    """Point a refs/attempt-preserve-dirty/* snapshot ref at HEAD — the same
    plain `update-ref` write snapshot_worktree uses (these are not branches)."""
    git(repo, "update-ref", f"refs/attempt-preserve-dirty/{name}", "HEAD")


def _dirty_ref_names(repo):
    out = git(repo, "for-each-ref", "--format=%(refname)", "refs/attempt-preserve-dirty/")
    return sorted(line for line in out.splitlines() if line)


def test_prune_preserve_dirty_refs_deletes_oldest_beyond_keep(project):
    """5 dirty snapshot refs, keep=3: the 2 whose commits are oldest by
    committer date are deleted (and returned as full refnames); the 3 newest
    survive. Dates disagree with creation order, so this proves committer-date
    ordering. A second call at budget is then a no-op."""
    repo = project.project
    for i, day in ((0, 3), (1, 5), (2, 1), (3, 4), (4, 2)):
        _dated_commit(repo, f"snapshot {i}", f"2026-01-0{day}T12:00:00")
        _dirty_ref(repo, f"run-{i}")

    deleted = verify.prune_preserve_dirty_refs(repo, keep=3)

    assert sorted(deleted) == [f"refs/attempt-preserve-dirty/run-{i}" for i in (2, 4)]
    assert _dirty_ref_names(repo) == [f"refs/attempt-preserve-dirty/run-{i}" for i in (0, 1, 3)]
    assert verify.prune_preserve_dirty_refs(repo, keep=3) == []  # at budget now


def test_prune_preserve_dirty_refs_keep_zero_never_runs_git(project, monkeypatch):
    """keep=0 means "never prune" — return [] without even invoking git.

    Both helpers are patched, not just `_git`: the `for-each-ref` LISTING moved to
    `_git_out` (#442) while the deletes still route via `_git`, so a `_git`-only
    guard stays green against a regression that lists and then deletes nothing.
    Measured, not assumed — with the early return deleted and no dirty ref present,
    the `_git`-only form passes and this form fails on the listing."""
    repo = project.project
    _dirty_ref(repo, "run-0")

    def _boom(*a, **k):
        raise AssertionError("git must not run when keep=0")

    monkeypatch.setattr(verify, "_git", _boom)
    monkeypatch.setattr(verify, "_git_out", _boom)
    assert verify.prune_preserve_dirty_refs(repo, keep=0) == []
    monkeypatch.undo()
    assert _dirty_ref_names(repo) == ["refs/attempt-preserve-dirty/run-0"]


def test_prune_preserve_dirty_refs_ignores_branches_and_other_refs(project):
    """Only refs/attempt-preserve-dirty/* is considered or deleted: user
    branches, attempt-preserve/* branches, and tags never count against the
    budget and are never touched, however old they are."""
    repo = project.project
    _dated_commit(repo, "old work", "2025-06-01T12:00:00")
    git(repo, "branch", "-f", "feature/user-branch")
    git(repo, "branch", "-f", "attempt-preserve/run-old")
    git(repo, "tag", "old-tag")
    for i in range(2):
        _dated_commit(repo, f"snapshot {i}", f"2026-01-0{i + 1}T12:00:00")
        _dirty_ref(repo, f"run-{i}")

    deleted = verify.prune_preserve_dirty_refs(repo, keep=1)

    assert deleted == ["refs/attempt-preserve-dirty/run-0"]
    assert _dirty_ref_names(repo) == ["refs/attempt-preserve-dirty/run-1"]
    assert git(repo, "branch", "--list", "feature/user-branch").strip() != ""
    assert git(repo, "branch", "--list", "attempt-preserve/run-old").strip() != ""
    assert git(repo, "tag", "--list", "old-tag").strip() != ""


def test_prune_preserve_dirty_refs_ties_break_by_refname(project):
    """Equal committer dates (two snapshots parked on the same commit) break by
    ascending refname — the same repo state always prunes the same ref."""
    repo = project.project
    _dated_commit(repo, "tied snapshots", "2026-01-01T12:00:00")
    _dirty_ref(repo, "tie-a")  # same commit ⇒ same date
    _dirty_ref(repo, "tie-b")
    _dated_commit(repo, "fresh snapshot", "2026-01-02T12:00:00")
    _dirty_ref(repo, "newer")

    deleted = verify.prune_preserve_dirty_refs(repo, keep=2)

    # newest survives outright; within the tie, ascending refname wins (tie-a kept)
    assert deleted == ["refs/attempt-preserve-dirty/tie-b"]
    assert _dirty_ref_names(repo) == [
        "refs/attempt-preserve-dirty/newer",
        "refs/attempt-preserve-dirty/tie-a",
    ]


def test_prune_preserve_dirty_refs_continues_past_undeletable_ref(project):
    """A tail ref that can't be deleted (here: a stale .lock blocks update-ref)
    must not wedge the prune — the rest of the tail is still deleted, and the
    error raised at the end names both what was deleted and what was not."""
    repo = project.project
    for i in range(3):
        _dated_commit(repo, f"snapshot {i}", f"2026-01-0{i + 1}T12:00:00")
        _dirty_ref(repo, f"run-{i}")
    lock = repo / ".git" / "refs" / "attempt-preserve-dirty" / "run-0.lock"
    lock.write_text("")  # stale lock: update-ref -d on run-0 now fails

    try:
        with pytest.raises(verify.GitError) as excinfo:
            verify.prune_preserve_dirty_refs(repo, keep=1)
    finally:
        lock.unlink(missing_ok=True)  # let the fixture's teardown git calls run
        # unimpeded even when the block above fails in an unexpected way
    # run-1 (the deletable tail ref) is gone; run-0 survived only because of the
    # lock; run-2 (newest) was kept
    assert _dirty_ref_names(repo) == [
        "refs/attempt-preserve-dirty/run-0",
        "refs/attempt-preserve-dirty/run-2",
    ]
    assert isinstance(excinfo.value, verify.PrunePreserveError)
    assert excinfo.value.deleted == ["refs/attempt-preserve-dirty/run-1"]
    assert len(excinfo.value.failed) == 1 and "run-0" in excinfo.value.failed[0]
    assert "run-1" in str(excinfo.value)  # deleted, still auditable
    assert "run-0" in str(excinfo.value)  # the stuck ref is named


def test_snapshot_worktree_survives_reset_and_gc(project):
    """The parked ref keeps an attempt's *uncommitted* work — both a tracked edit
    and a run-created untracked file — reachable through the exact destructive
    sequence a rollback performs (reset --hard baseline, which does not delete
    untracked files, followed by safe_rollback's untracked cleanup / a gc). This
    is what `git stash create` alone cannot do: it never captures the untracked
    add."""
    repo = project.project
    baseline = verify.rev_parse_head(repo)
    (repo / "src.txt").write_text("tracked edit\n")  # modify a tracked file
    (repo / "new_test.txt").write_text("untracked new file\n")  # run-created untracked

    ref = verify.snapshot_worktree(
        repo, "refs/attempt-preserve-dirty/run-abc12345", baseline_untracked=[]
    )
    assert ref == "refs/attempt-preserve-dirty/run-abc12345"
    # parked at a commit whose parent is HEAD (recoverable via `git diff HEAD <ref>`)
    assert git(repo, "rev-parse", f"{ref}^").strip() == baseline

    git(repo, "reset", "--hard", baseline)  # revert the tracked edit
    (repo / "new_test.txt").unlink()  # simulate safe_rollback's untracked cleanup
    git(repo, "gc", "--prune=now")

    # both the tracked edit and the untracked add are recoverable by name
    # (conftest `git` strips, so compare against the newline-free blob content)
    assert git(repo, "show", f"{ref}:src.txt") == "tracked edit"
    assert git(repo, "show", f"{ref}:new_test.txt") == "untracked new file"


def test_ref_exists_sees_full_refnames_outside_heads(project):
    """`ref_exists` must resolve FULL refnames in both families the engine probes:
    the refs/attempt-preserve-dirty/* snapshots (outside refs/heads/, invisible to
    `branch_exists`) and ordinary branches given as refs/heads/<name>. Absent refs
    — and git failures, per the best-effort contract — read as False."""
    repo = project.project
    ref = "refs/attempt-preserve-dirty/run-abc12345-1"
    assert verify.ref_exists(repo, ref) is False
    git(repo, "update-ref", ref, "HEAD")
    assert verify.ref_exists(repo, ref) is True
    assert verify.ref_exists(repo, "refs/heads/main") is True
    assert verify.ref_exists(repo, "refs/heads/no-such-branch") is False
    assert verify.ref_exists(repo / "no-such-repo", ref) is False  # git failure -> absent


def test_branch_exists_checked_raises_on_an_unreadable_repo(project):
    """`branch_exists_checked` answers True/False for a readable repo — matching the
    exact branch, not a ref nested beneath it — and RAISES where `branch_exists`
    folds a git failure into False.

    Ablation: return `rc == 0 and ...` instead of raising and the last row fails."""
    repo = project.project
    assert verify.branch_exists_checked(repo, "main") is True
    assert verify.branch_exists_checked(repo, "no-such-branch") is False
    git(repo, "branch", "nest/inner")
    assert verify.branch_exists_checked(repo, "nest") is False  # pattern prefix, not a match
    assert verify.branch_exists(repo / "no-such-repo", "main") is False
    with pytest.raises(verify.GitError):
        verify.branch_exists_checked(repo / "no-such-repo", "main")


def test_create_ref_refuses_to_overwrite(project):
    """`create_ref` writes a new full ref and refuses one that already exists."""
    repo = project.project
    ref = "refs/attempt-preserve-dirty/run-abc12345-abandon"
    head = git(repo, "rev-parse", "HEAD").strip()
    verify.create_ref(repo, ref, head)
    assert git(repo, "rev-parse", ref).strip() == head
    git(repo, "commit", "-q", "--allow-empty", "-m", "next")
    with pytest.raises(verify.GitError):
        verify.create_ref(repo, ref, "HEAD")
    assert git(repo, "rev-parse", ref).strip() == head


def test_snapshot_worktree_noop_clean_tree(project):
    """A clean tree (identical to HEAD) has nothing uncommitted to park: returns
    None and creates no ref, so a plain reset proceeds unchanged."""
    repo = project.project
    ref_name = "refs/attempt-preserve-dirty/run-clean"
    assert verify.snapshot_worktree(repo, ref_name, baseline_untracked=[]) is None
    assert git(repo, "for-each-ref", ref_name).strip() == ""


def test_snapshot_worktree_excludes_gitignored(project):
    """The snapshot honours .gitignore (`untracked_files` uses --exclude-standard),
    so ignored build output (e.g. a Unity Library/) is never dragged into the
    recovery snapshot."""
    repo = project.project
    (repo / ".gitignore").write_text("ignored.txt\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add gitignore")
    (repo / "src.txt").write_text("tracked edit\n")  # a real change so the tree isn't clean
    (repo / "ignored.txt").write_text("build artifact\n")  # ignored — must not be snapshotted

    ref = verify.snapshot_worktree(
        repo, "refs/attempt-preserve-dirty/run-ignore", baseline_untracked=[]
    )
    assert ref is not None
    tree = git(repo, "ls-tree", "-r", "--name-only", ref)
    assert "src.txt" in tree
    assert "ignored.txt" not in tree


@pytest.mark.parametrize("kind", ["baseline-untracked", "ignored"])
def test_snapshot_worktree_force_includes_one_trusted_git_invisible_path(project, kind):
    """Recovery can park a byte-snapshotted spec that normal staging excludes."""
    repo = project.project
    rel = f"artifacts/{kind}.md"
    path = repo / rel
    path.parent.mkdir()
    if kind == "ignored":
        (repo / ".gitignore").write_text(f"/{rel}\n")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-q", "-m", "ignore recovery input")
    path.write_text("failed child bytes\n")
    baseline_untracked = [rel] if kind == "baseline-untracked" else []

    ref = verify.snapshot_worktree(
        repo,
        f"refs/attempt-preserve-dirty/forced-{kind}",
        baseline_untracked=baseline_untracked,
        force_include=(rel,),
    )

    assert ref is not None
    assert git(repo, "show", f"{ref}:{rel}") == "failed child bytes"


def test_snapshot_worktree_succeeds_without_git_identity(project, monkeypatch, tmp_path):
    """The snapshot commit uses a synthetic `bmad-loop` identity, so it succeeds even
    with no git user.name/user.email configured — otherwise the best-effort caller
    would catch the GitError and reset past the very work this ref preserves. Locks
    the fix machine-independently by isolating ambient git config and unsetting the
    repo's local identity."""
    repo = project.project
    # isolate from any global/system identity so the local unset actually bites
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "no-system-gitconfig"))
    git(repo, "config", "--local", "--unset", "user.email")
    git(repo, "config", "--local", "--unset", "user.name")
    (repo / "src.txt").write_text("edit with no identity\n")  # a real change to capture

    ref = verify.snapshot_worktree(
        repo, "refs/attempt-preserve-dirty/run-noident", baseline_untracked=[]
    )
    assert ref == "refs/attempt-preserve-dirty/run-noident"
    assert git(repo, "show", "-s", "--format=%an", ref) == "bmad-loop"  # synthetic author used
    assert git(repo, "show", f"{ref}:src.txt") == "edit with no identity"  # work captured


@pytest.mark.parametrize("kind", ["worktree", "commit"])
def test_snapshot_commits_ignore_an_inherited_commit_date(project, monkeypatch, kind):
    """A launching shell's ``GIT_COMMITTER_DATE``/``GIT_AUTHOR_DATE`` does not reach a
    preservation commit: retention ranks preserve refs by ``committerdate``, so a
    snapshot back-dated to 2001 would be the first one pruned.

    Ablation: build the env from ``os.environ`` unfiltered (the pre-fix
    ``_snapshot_ident_env``) and both rows read 2001."""
    repo = project.project
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2001-01-01T00:00:00Z")
    ref = f"refs/attempt-preserve-dirty/run-dated-{kind}"
    if kind == "worktree":
        (repo / "src.txt").write_text("dirty\n")
        assert verify.snapshot_worktree(repo, ref, baseline_untracked=[]) == ref
    else:
        verify.snapshot_commit(repo, ref, git(repo, "rev-parse", "HEAD"), "detached snapshot")
    dates = git(repo, "show", "-s", "--format=%cI %aI", ref).split()
    assert all(not d.startswith("2001") for d in dates), dates


def test_snapshot_worktree_scopes_to_run_created_untracked(project):
    """A pre-existing untracked file (present in `baseline_untracked`) is NOT baked
    into the snapshot — safe_rollback never removes it, so capturing it would be a
    scope mismatch and a privacy leak — while a run-created untracked file IS."""
    repo = project.project
    (repo / "preexisting.txt").write_text("user's own untracked file\n")  # present at baseline
    baseline_untracked = ["preexisting.txt"]
    (repo / "run_created.txt").write_text("this run's new file\n")  # appeared after baseline

    ref = verify.snapshot_worktree(
        repo, "refs/attempt-preserve-dirty/run-scope", baseline_untracked=baseline_untracked
    )
    assert ref is not None
    tree = git(repo, "ls-tree", "-r", "--name-only", ref)
    assert "run_created.txt" in tree  # what a rollback would destroy — captured
    assert "preexisting.txt" not in tree  # the user's own file — never captured


def test_snapshot_worktree_unknown_baseline_skips_untracked(project):
    """`baseline_untracked=None` (a pre-upgrade/resumed run with no snapshot) means the
    baseline is *unknown*, not empty: safe_rollback deletes no untracked files in that
    case, so the snapshot must park none either — coercing None to [] would bake every
    current untracked file (incl. the user's own) into the recovery ref. Tracked edits
    are still parked."""
    repo = project.project
    (repo / "src.txt").write_text("tracked edit\n")  # a real change so the tree isn't clean
    (repo / "user_untracked.txt").write_text("user's own untracked file\n")  # unknown provenance

    ref = verify.snapshot_worktree(
        repo, "refs/attempt-preserve-dirty/run-unknown", baseline_untracked=None
    )
    assert ref is not None  # tracked edit still parked
    tree = git(repo, "ls-tree", "-r", "--name-only", ref)
    assert "src.txt" in tree  # tracked edit captured
    assert "user_untracked.txt" not in tree  # unknown-baseline untracked left untouched


def test_snapshot_worktree_parks_a_dirty_tree_under_host_noise(project):
    """REAL-GIT axis (#442): `write-tree` and `commit-tree` exit 0 while still warning
    on stderr, so against `_git`'s merge both answered a warning-suffixed "sha" —
    `commit-tree` was handed a non-object, or `update-ref` a non-commit, and
    snapshot_worktree raised. Since #340 that ref is a GATE, not a safety net: a plain
    rollback refuses to reset past work it could not park. So a host whose git config
    warns had no working rollback at all, on every attempt.

    The tree comparison is what stops this passing on a ref that exists but points at
    nothing useful — a snapshot whose tree equals HEAD's has parked none of the work
    it was called to save.

    Ablation targets, reverted singly and measured — the two are NOT symmetric:

    * `write-tree` back on `_git_env` (the merge): this fails on
      `GitError: git commit-tree (snapshot) failed … fatal: not a valid object
      name`, the corrupt tree carried into the next call. It reddens
      `test_snapshot_worktree_still_noops_on_a_clean_tree_under_host_noise` too, and
      not incidentally: a corrupt `tree` cannot equal a clean `head_tree`, so the
      clean-tree no-op stops returning early and walks into the same call. Recorded
      because the overlap is real, and because miscounting it would credit that row
      with coverage of this site.
    * `commit-tree` back on `_git_env`: this fails ALONE, on
      `GitError: git update-ref refs/attempt-preserve-dirty/run-noisy … not a valid
      SHA1` — a clean tree returns before ever reaching it."""
    repo = project.project
    make_git_noisy(repo)
    ref_name = "refs/attempt-preserve-dirty/run-noisy"
    (repo / "src.txt").write_text("attempt work\n")  # the uncommitted edit to park

    ref = verify.snapshot_worktree(repo, ref_name, baseline_untracked=[])

    assert ref == ref_name
    assert verify.ref_exists(repo, ref_name) is True
    # and it parked the work: the snapshot's tree is not just a copy of HEAD's
    assert git(repo, "rev-parse", f"{ref_name}^{{tree}}") != git(repo, "rev-parse", "HEAD^{tree}")
    assert git(repo, "show", f"{ref_name}:src.txt") == "attempt work"


def test_snapshot_worktree_still_noops_on_a_clean_tree_under_host_noise(project):
    """The comparison row. `rev-parse <head>^{tree}` also exits 0 while warning on
    stderr, so against the merge `head_tree` carried the warning and
    `tree == head_tree` read UNEQUAL on a tree identical to HEAD: the clean-tree no-op
    became a snapshot ref parking nothing, created on every non-destructive rollback.

    Only a test that demands `None` can catch a comparison corrupted on one side. The
    ref it wrongly creates is well-formed and its commit is real — there is nothing
    malformed downstream for another assertion to trip over.

    Ablation target: put the `rev-parse <head>^{tree}` read back on `_git` and restore
    its `head_tree.strip()`, and this fails alone, on the ref name where None was
    expected — `test_snapshot_worktree_parks_a_dirty_tree_under_host_noise` stays
    green, since a dirty tree differs from HEAD's under either read. Reverting
    `write-tree` reddens this row as well, for a different reason; that test's record
    carries the measurement."""
    repo = project.project
    make_git_noisy(repo)
    ref_name = "refs/attempt-preserve-dirty/run-clean-noisy"

    assert verify.snapshot_worktree(repo, ref_name, baseline_untracked=[]) is None

    assert verify.ref_exists(repo, ref_name) is False  # and no ref was created


def test_engine_written_is_keyword_only_on_all_dev_verifiers():
    """The three mode gates share one call contract; stories was positional in 0.9.x."""
    import inspect

    for fn in (verify.verify_dev, verify.verify_dev_bundle, verify.verify_dev_stories):
        parameter = inspect.signature(fn).parameters["engine_written"]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert "operator_park" in inspect.signature(verify.verify_dev).parameters
    assert "park_eligible" not in inspect.signature(verify.verify_dev).parameters


# --------------------------------------------------- the git support floor (GIT_FLOOR)


@pytest.mark.parametrize(
    ("reported", "supported"),
    [
        ("git version 2.34.0\n", True),  # the boundary itself
        ("git version 2.33.8\n", False),  # one minor below it
        ("git version 2.9.5\n", False),  # numeric, not lexicographic: "9" > "34" as text
        ("git version 2.44.0.windows.1\n", True),
        # The four-component fork spelling `_shield_home_git_ignore` gates its
        # `%APPDATA%/Git/ignore` preference on (#403). The lookahead has to accept the
        # `.` that continues into `0.windows.1` for that gate to read 2.46 at all.
        ("git version 2.46.0.windows.1\n", True),
        ("git version 2.39.5 (Apple Git-154)\n", True),
        ("git version 3.0\n", True),
        ("git version 2.34\n", True),  # bare major.minor: the end-of-string arm
        # Trailing garbage where a delimiter belongs. Load-bearing because the DIGITS
        # clear the floor: without the lookahead this parses as 2.34 and authorizes
        # both a run and the shield's permanent repo-format write off an answer no
        # git ever produced. The fail-closed doctrine has to reach it.
        ("git version 2.34broken\n", False),
        ("", False),  # nothing at all: a spawn that produced no stdout
        ("fatal: not a git repository\n", False),
        # No `git version` prefix. Refused deliberately: a bare-number answer is not
        # this program's output, and the callers read False as "abort the run" and
        # "do not touch this repository".
        ("2.55.0\n", False),
    ],
)
def test_git_version_at_least_reads_only_a_git_version_line(reported, supported):
    """The PREDICATE behind every floor refusal. Unreadable answers must come back
    False: both callers read False as a refusal, so an optimistic parse is the only
    failure mode that costs anything."""
    assert verify.git_version_at_least(reported, (2, 34)) is supported


def test_git_version_at_least_is_inclusive_of_the_floor():
    """`GIT_FLOOR` is INCLUSIVE — the constant's own docstring says so, because the
    neighbouring psmux `_LAST_UNSUPPORTED` is exclusive and reads identically."""
    floor = f"git version {verify.GIT_FLOOR[0]}.{verify.GIT_FLOOR[1]}.0\n"
    assert verify.git_version_at_least(floor, verify.GIT_FLOOR) is True


def test_git_floor_text_renders_the_constant():
    """One formatter, so the four messages naming the floor cannot drift from it."""
    assert verify.git_floor_text() == f"{verify.GIT_FLOOR[0]}.{verify.GIT_FLOOR[1]}"
    assert verify.git_floor_text((2, 7)) == "2.7"


def _fake_git_version(monkeypatch, stdout, returncode=0):
    """Drive `git_below_floor`'s WIRING without touching the real git (2.55 here)."""

    def fake(repo, *args, timeout_s=None):
        assert args == ("version",)
        return subprocess.CompletedProcess(
            args=["git", "version"], returncode=returncode, stdout=stdout.encode(), stderr=b""
        )

    monkeypatch.setattr(verify, "git_bytes", fake)


def test_git_below_floor_passes_a_current_git(project, monkeypatch):
    _fake_git_version(monkeypatch, "git version 2.55.0\n")
    assert verify.git_below_floor(project.project) is None


def test_git_below_floor_reports_the_version_it_refused(project, monkeypatch):
    """The REPORTED TEXT, not a bool — every caller names the version in its own
    message, and a bool would leave them saying only "too old"."""
    _fake_git_version(monkeypatch, "git version 2.25.1\n")
    assert verify.git_below_floor(project.project) == "git version 2.25.1"


def test_git_below_floor_refuses_an_unparseable_answer(project, monkeypatch):
    """Fail closed. A git that will not say what it is does not clear the floor —
    this is the arm that still fires on a perfectly current host."""
    _fake_git_version(monkeypatch, "2.55.0\n")
    assert verify.git_below_floor(project.project) == "2.55.0"


def test_git_below_floor_refuses_a_non_zero_rc(project, monkeypatch):
    """`git version` does no repository setup, so a bad rc is a broken binary rather
    than a repo answer — and an unanswerable probe must refuse, not pass."""
    _fake_git_version(monkeypatch, "", returncode=127)
    assert verify.git_below_floor(project.project) == "git exited 127"


def test_git_below_floor_refuses_an_empty_answer(project, monkeypatch):
    """rc 0 with no stdout is still no answer. Tested apart from the rc arm because
    they reach the refusal down different branches."""
    _fake_git_version(monkeypatch, "\n")
    assert verify.git_below_floor(project.project) == "no version reported"


def test_git_below_floor_lets_a_spawn_failure_through(project, monkeypatch):
    """ "Too old" and "could not be run" are different facts and each caller
    dispositions them differently, so the raise is deliberately not folded in."""

    def boom(repo, *args, timeout_s=None):
        raise verify.GitSpawnError("git failed to spawn")

    monkeypatch.setattr(verify, "git_bytes", boom)
    with pytest.raises(verify.GitSpawnError):
        verify.git_below_floor(project.project)


def test_git_below_floor_forwards_a_per_call_timeout(project, monkeypatch):
    """The #390 seam, forwarded rather than swallowed. The CLI gates keep the engine
    bound; the TUI guard runs on the event loop and must ask with its own short
    deadline, which it cannot do if this drops the argument on the floor.

    Both rows are here because a signature that ACCEPTS `timeout_s` and ignores it
    reads identically at the call site: the None row pins the default the CLI gates
    depend on, and would stay green on a hard-coded 5.

    Ablation: drop `timeout_s=timeout_s` from the `git_bytes` call and the second
    row fails."""
    seen = []

    def fake(repo, *args, timeout_s=None):
        seen.append(timeout_s)
        return subprocess.CompletedProcess(
            args=["git", "version"], returncode=0, stdout=b"git version 2.55.0\n", stderr=b""
        )

    monkeypatch.setattr(verify, "git_bytes", fake)

    assert verify.git_below_floor(project.project) is None
    assert verify.git_below_floor(project.project, timeout_s=5) is None
    assert seen == [None, 5]


def test_under_floor_git_message_names_the_floor_and_the_answer(project):
    """One sentence for four surfaces — the CLI's abort, `validate`'s finding, the
    dry-run banner and the TUI toast — so they cannot read as different findings
    about one host. Pinned to the constant rather than to "2.34": the floor is
    allowed to move, the drift is not."""
    message = verify.under_floor_git_message("git version 2.25.1")
    assert "git version 2.25.1" in message
    assert verify.git_floor_text() in message


def test_git_below_floor_honours_the_floor_argument(project, monkeypatch):
    """The floor is a parameter so the predicate and the wiring can be ablated
    separately (#464) — and so this test does not have to move when GIT_FLOOR does."""
    _fake_git_version(monkeypatch, "git version 2.30.0\n")
    assert verify.git_below_floor(project.project, (2, 20)) is None
    assert verify.git_below_floor(project.project, (2, 40)) == "git version 2.30.0"


def test_verify_dev_roots_its_exclude_on_the_code_tree(project, tmp_path, monkeypatch):
    """The gate's OWN exclude composition, pinned at the seam.

    `_stories_relpaths` has carried a seam pin since this wave landed; the sprint
    gate's call did not, and no outcome row OVER THE SIBLING FIXTURE can supply one.
    Under `_repo_root_override` the artifact tree is disjoint from the code tree, so
    a `project`-rooted exclude yields pathspecs git matches nothing against — and
    `has_changes_since` fails OPEN (`rc != 0 -> return True`), so the passing row
    stays green and the refusal row reddens for its own unrelated reason. Reverting
    `root=paths.repo_root` to `root=paths.project` left the entire suite green before
    this row existed, which is how the anchor this wave exists to establish could be
    silently undone.

    The contract here is therefore the ROOT itself, exactly as the stories-mode row
    states it: a pathspec relative to the wrong root is not merely wrong, it is
    SILENTLY wrong.

    "No outcome row can supply one" was true of this fixture and is no longer true
    of the function: `test_verify_dev_refuses_a_bare_spec_flip_under_the_monorepo_shape`
    is that outcome row, built on the NESTED shape where the artifacts live inside
    the code tree and the wrong pathspec is plausible rather than empty. Both rows
    are kept — the seam pin grades the disjoint layout, which is a supported
    configuration the outcome row does not cover.

    Ablation: pass `root=paths.project` at the call site and the recorded root reddens.
    """
    paths = _repo_root_override(project, tmp_path)
    write_sprint(paths, {"1-1-a": "review"})
    task = StoryTask(story_key="1-1-a", epic=1)
    task.baseline_commit = verify.rev_parse_head(paths.repo_root)
    sp = spec_path(paths, "1-1-a")
    write_spec(sp, "in-review", task.baseline_commit)
    # the session's work lands where the session's cwd is: the CODE tree
    (paths.repo_root / "src.txt").write_text("real work\n")

    seen = []
    real = verify.verify_dev_exclude_relpaths
    monkeypatch.setattr(
        verify,
        "verify_dev_exclude_relpaths",
        lambda *a, **kw: (seen.append(kw.get("root")), real(*a, **kw))[1],
    )
    out = verify.verify_dev(task, paths, dev_result(sp))

    assert out.ok
    assert seen == [paths.repo_root]
    # the premise the assertion above rests on: under this override the two roots are
    # genuinely different directories. Should the fixture ever collapse them, the
    # recorded-root assertion stops separating the two spellings and this reddens.
    assert paths.project != paths.repo_root


def test_unfolded_changes_reads_a_squashed_unit_against_the_targets_tree(project):
    """The reading a consumed squash integration stands on (#796 review): every
    change the unit made over its baseline — an add, a rewrite, a delete, a
    mode flip and a rename's two sides — is folded into the target's tree
    blob for blob after a squash over an unmoved target, whose commit is never
    the unit's descendant; a target that drifted on any of them names exactly
    those paths. The target that moved before the squash is the next row's.

    Ablation: compare object ids alone and the mode-flip row reads folded;
    skip the deleted arm and a resurrected path reads folded."""
    repo = project.repo_root
    (repo / "kept.txt").write_text("kept\n")
    (repo / "gone.txt").write_text("gone\n")
    (repo / "moved.txt").write_text("moved\n")
    (repo / "flip.sh").write_text("#!/bin/sh\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "baseline")
    baseline = git(repo, "rev-parse", "HEAD")
    target = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    git(repo, "checkout", "-q", "-b", "unit")
    (repo / "kept.txt").write_text("rewritten\n")
    (repo / "added.txt").write_text("added\n")
    (repo / "gone.txt").unlink()
    (repo / "moved.txt").rename(repo / "renamed.txt")
    git(repo, "add", "-A")
    git(repo, "update-index", "--chmod=+x", "flip.sh")
    git(repo, "commit", "-q", "-m", "unit")
    source = git(repo, "rev-parse", "HEAD")
    # `-f`: the index seals the chmod, the checkout never did (a filemode=false
    # host never would), and the mode-only dirt would otherwise refuse the switch.
    git(repo, "checkout", "-q", "-f", target)
    git(repo, "merge", "-q", "--squash", "unit")
    git(repo, "commit", "-q", "-m", "squash")
    squashed = git(repo, "rev-parse", "HEAD")

    assert not verify.is_ancestor(repo, source, squashed)
    assert verify.unfolded_changes(repo, baseline, source, squashed) == ()
    assert verify.unfolded_changes(repo, baseline, source, baseline) == (
        "added.txt",
        "flip.sh",
        "gone.txt",
        "kept.txt",
        "moved.txt",
        "renamed.txt",
    )

    (repo / "gone.txt").write_text("resurrected\n")
    git(repo, "add", "-A")
    git(repo, "update-index", "--chmod=-x", "flip.sh")
    git(repo, "commit", "-q", "-m", "drift")
    drifted = git(repo, "rev-parse", "HEAD")
    assert verify.unfolded_changes(repo, baseline, source, drifted) == ("flip.sh", "gone.txt")
    with pytest.raises(verify.IntegrationEvidenceError, match="change set"):
        verify.unfolded_changes(repo, baseline, "0" * 40, drifted)


def test_unfolded_changes_reads_a_squash_the_target_had_moved_under_three_way(project):
    """A squash over a target that had itself edited a file the unit also
    edited, on other lines, seals the three-way result: a blob holding both
    sides' edits, never the unit's own (Codex, #796 review). Blob equality
    read every such file as unfolded, and the consumed-source resume paused a
    landed, validated integration for ever. The reading is now git's own
    three-way merge of the unit's change over its baseline into the held
    blob: clean and byte-identical to what is held means folded, on a file
    with and without a final newline alike. Read as unfolded: a held blob the
    target rewrote on the unit's own lines (the replay would conflict), a
    binary the target rewrote (git three-way merges no binary, so a divergent
    one is a later change of the target's), and an added file the target
    edited afterwards (add/add over an empty base).

    Ablation: read `row[2] != new_oid` as unfolded without the three-way
    probe and the landed row names `shared.txt` and `tail.txt`; skip the
    binary guard and `blob.bin` raises out of `merge-file` instead of
    reading unfolded."""
    repo = project.repo_root
    (repo / "shared.txt").write_text("a\nb\nc\nd\ne\nf\ng\nh\n")
    (repo / "tail.txt").write_text("one\ntwo\nthree")
    (repo / "blob.bin").write_bytes(b"\x00base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "baseline")
    baseline = git(repo, "rev-parse", "HEAD")
    target = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    git(repo, "checkout", "-q", "-b", "unit")
    (repo / "shared.txt").write_text("a\nb\nc\nd\ne\nf\ng\nH\n")
    (repo / "tail.txt").write_text("one\ntwo\nTHREE")
    (repo / "blob.bin").write_bytes(b"\x00unit\n")
    (repo / "added.txt").write_text("added\nby the unit\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "unit")
    source = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", target)
    # the target moves on the same files, on lines the unit left alone
    (repo / "shared.txt").write_text("A\nb\nc\nd\ne\nf\ng\nh\n")
    (repo / "tail.txt").write_text("ONE\ntwo\nthree")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "target moved")
    git(repo, "merge", "-q", "--squash", "unit")
    git(repo, "commit", "-q", "-m", "squash")
    squashed = git(repo, "rev-parse", "HEAD")

    assert (repo / "shared.txt").read_text() == "A\nb\nc\nd\ne\nf\ng\nH\n"
    assert (repo / "tail.txt").read_text() == "ONE\ntwo\nTHREE"
    assert not verify.is_ancestor(repo, source, squashed)
    assert verify.unfolded_changes(repo, baseline, source, squashed) == ()

    (repo / "shared.txt").write_text("A\nb\nc\nd\ne\nf\ng\nX\n")
    (repo / "blob.bin").write_bytes(b"\x00rewritten\n")
    (repo / "added.txt").write_text("added\nby the unit\nand grown by the target\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "drift")
    drifted = git(repo, "rev-parse", "HEAD")
    assert verify.unfolded_changes(repo, baseline, source, drifted) == (
        "added.txt",
        "blob.bin",
        "shared.txt",
    )


# --------------------------------------------- worktree-mount pin (DW-423)


@pytest.mark.skipif(
    not platform_util.DIR_FD_ANCHORED_WRITES or sys.platform == "win32",
    reason="dir-fd anchoring and POSIX symlinks",
)
def test_set_frontmatter_field_pinned_mount_refuses_a_mount_swapped_for_a_link(tmp_path):
    """`root_identity=` pins the worktree mount `set_frontmatter_field` confines to:
    the mount renamed aside and a link planted at its name to an outside tree with
    the same spec subpath refuses the re-stamp; the outside bytes are unchanged. The
    unpinned control shows the swap really lands outside.

    Ablation: drop the `root_identity=` forward in `set_frontmatter_field` and the
    pinned call lands outside instead of raising."""
    text = "---\nstatus: blocked\nbaseline_revision: old\n---\nbody\n"
    mount = tmp_path / "project" / ".bmad-loop" / "runs" / "r1" / "worktrees" / "1"
    (mount / "specs").mkdir(parents=True)
    (mount / "specs" / "6-4.md").write_text(text, encoding="utf-8")
    identity = os.lstat(mount)
    outside = tmp_path / "outside"
    (outside / "specs").mkdir(parents=True)
    outside_spec = outside / "specs" / "6-4.md"
    outside_spec.write_text(text, encoding="utf-8")
    mount.rename(mount.with_name("1-aside"))
    mount.symlink_to(outside, target_is_directory=True)
    spec = mount / "specs" / "6-4.md"

    with pytest.raises(platform_util.UnconfinedWriteError):
        verify.set_frontmatter_field(
            spec, "baseline_revision", "new", confine_root=mount, root_identity=identity
        )
    assert outside_spec.read_text(encoding="utf-8") == text

    # Control: unpinned, the swap carries the write outside the repository.
    assert verify.set_frontmatter_field(spec, "baseline_revision", "new", confine_root=mount)
    assert "baseline_revision: new" in outside_spec.read_text(encoding="utf-8")


def test_worktree_clean_excludes_a_nested_projects_policy_at_its_offset(project):
    """DW-379: probing the CODE root of a nested layout must still ignore the project's
    own policy.toml, which sits at `app/.bmad-loop/policy.toml` there — a TUI settings
    edit is not a dirty tree — while any other change still reads dirty. Tracked here
    (force-added past the nested `.gitignore`) so the edit is a real modification.

    Ablation: spell the exclusion as the bare `POLICY_FILE_REL` whatever `project` says
    and the first assertion reddens."""
    paths = nested_repo_root_paths(project)
    repo, app = paths.repo_root, paths.project
    policy_file = app / ".bmad-loop" / "policy.toml"
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    policy_file.write_text("[scm]\n", encoding="utf-8")
    git(repo, "add", "-f", "app/.bmad-loop/policy.toml")
    git(repo, "commit", "-q", "-m", "track the nested policy")
    policy_file.write_text("[scm]\n# edited in the settings screen\n", encoding="utf-8")

    assert verify.worktree_clean(repo, project=app)
    assert not verify.worktree_clean(repo), "without the project the edit reads dirty"

    (app / "src.txt").write_text("real work\n", encoding="utf-8")
    assert not verify.worktree_clean(repo, project=app)


# --- [verify] reuse_unchanged: worktree fingerprint + reuse seam (#1002) ------------


def _fp(repo: Path) -> verify.TreeFingerprint:
    return verify.worktree_fingerprint(repo)


def test_worktree_fingerprint_stable_on_clean_tree(project):
    repo = project.project
    first = _fp(repo)
    assert first == _fp(repo)
    assert first.head == git(repo, "rev-parse", "HEAD")
    assert first.tree == git(repo, "rev-parse", "HEAD^{tree}")


def test_worktree_fingerprint_tracked_edit_moves_tree(project):
    repo = project.project
    before = _fp(repo)
    (repo / "src.txt").write_text("edited\n")
    after = _fp(repo)
    assert after.head == before.head
    assert after.tree != before.tree


def test_worktree_fingerprint_untracked_file_moves_tree(project):
    repo = project.project
    before = _fp(repo)
    (repo / "new.txt").write_text("new\n")
    assert _fp(repo).tree != before.tree


def test_worktree_fingerprint_ignored_file_is_a_blind_spot(project):
    """Pins the documented blind spot: an ignored path never reaches the tree, so
    a change there (node_modules, build output) leaves the fingerprint equal.
    `.git/info/exclude` keeps the ignore rule itself out of the tree."""
    repo = project.project
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write("build/\n")
    before = _fp(repo)
    (repo / "build").mkdir()
    (repo / "build" / "out.bin").write_text("artifact\n")
    assert _fp(repo) == before


def test_worktree_fingerprint_excludes_automator_dir_without_ignore(project):
    """`.bmad-loop/` is left out by the fingerprint itself, not by `.gitignore`:
    the sandbox ignores only `.bmad-loop/runs/`, so a file beside it is NOT
    ignored and must still leave the fingerprint equal.

    Ablation: drop both the `:(exclude)` walk prune on `worktree_fingerprint`'s
    `add` and `AUTOMATOR_DIR_REL` from its post-stage `reset`; the file is staged
    and the trees differ (either one alone still leaves it out)."""
    repo = project.project
    before = _fp(repo)
    (repo / ".bmad-loop").mkdir(exist_ok=True)
    (repo / ".bmad-loop" / "notes.txt").write_text("orchestrator state\n")
    assert "notes.txt" in git(repo, "status", "--porcelain", "-uall")  # not ignored
    assert _fp(repo) == before


@pytest.mark.parametrize("rule", [".bmad-loop/", ".bmad-loop/runs/"])
def test_worktree_fingerprint_under_an_ignored_automator_dir(project, rule):
    """A project that gitignores the whole `.bmad-loop/` (this repo's own layout)
    fingerprints at all, as does one ignoring only `.bmad-loop/runs/`: edits under
    `.bmad-loop/` — a tracked file there (force-added under the whole-dir rule)
    and new run state — leave the fingerprint equal, while a code edit moves it.

    Ablation: pass the `:(exclude).bmad-loop` prune to the `add` whatever
    `check-ignore` says; the whole-dir case raises `GitError` ("paths are
    ignored"). Dropping `AUTOMATOR_DIR_REL` from the post-stage `reset` instead
    restages the force-added file and moves the whole-dir tree."""
    repo = project.project
    tracked = _committed(repo, ".bmad-loop/profiles/x.toml", "a = 1\n", force=True)
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write(f"{rule}\n")
    before = _fp(repo)
    assert before.tree == git(repo, "rev-parse", "HEAD^{tree}")
    tracked.write_text("a = 2\n")
    runs = repo / ".bmad-loop" / "runs" / "r1"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "journal.jsonl").write_text("{}\n")
    (repo / ".bmad-loop" / "notes.txt").write_text("orchestrator state\n")
    assert _fp(repo) == before
    (repo / "src.txt").write_text("edited\n")
    after = _fp(repo)
    assert after.head == before.head
    assert after.tree != before.tree


def test_worktree_fingerprint_never_hashes_the_automator_archive(project):
    """In the `init` layout (only `.bmad-loop/runs/` ignored) an archived run's
    tarball under `.bmad-loop/archive/` is not ignored, yet the fingerprint never
    walks it: its blob never reaches the object store, and it leaves the
    fingerprint equal.

    Ablation: drop the `:(exclude)` walk prune from `worktree_fingerprint`'s
    `add`; the tarball is hashed (its blob is written) before the reset drops it."""
    repo = project.project

    def ignored(rel: str) -> bool:
        cmd = ["git", "-C", str(repo), "check-ignore", "-q", "--no-index", rel]
        return subprocess.run(cmd, capture_output=True, check=False).returncode == 0

    assert ignored(".bmad-loop/runs/x") and not ignored(".bmad-loop")
    before = _fp(repo)
    archive = repo / ".bmad-loop" / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "20261111-000000-abcd.tar.gz").write_bytes(b"archived run state\n")
    assert ".bmad-loop/archive/" in git(repo, "status", "--porcelain", "-uall")  # not ignored
    blob = git(repo, "hash-object", ".bmad-loop/archive/20261111-000000-abcd.tar.gz")
    assert _fp(repo) == before
    probe = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", blob], capture_output=True, check=False
    )
    assert probe.returncode != 0, "the archive blob was written to the object store"


def test_worktree_fingerprint_check_ignore_fault_raises(project, monkeypatch):
    """A `check-ignore` that neither answers ignored (0) nor not ignored (1) is a
    git fault: the fingerprint raises rather than guessing a prune.

    Ablation: treat any non-zero exit as "not ignored"; no `GitError` is raised."""
    repo = project.project
    real = verify._git

    def broken(where: Path, *args: str) -> tuple[int, str]:
        if args[:1] == ("check-ignore",):
            return 128, "fatal: simulated"
        return real(where, *args)

    monkeypatch.setattr(verify, "_git", broken)
    with pytest.raises(verify.GitError, match="check-ignore"):
        _fp(repo)


def test_worktree_fingerprint_automator_dir_created_after_the_ignore_check(project, monkeypatch):
    """Under a dir-only whole-dir rule, a `.bmad-loop/` missing at the ignore check
    and created before the `add` still fingerprints: the check reads the missing
    directory as ignored, so no prune pathspec is passed for git to refuse.

    Ablation: drop the trailing slash from the `check-ignore` path; the missing
    directory reads as not ignored, the prune is passed, and `add` raises."""
    repo = project.project
    assert not (repo / ".bmad-loop").exists()
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write(".bmad-loop/\n")
    real = verify._git

    def creating(where: Path, *args: str) -> tuple[int, str]:
        result = real(where, *args)
        if args[:1] == ("check-ignore",):
            (repo / ".bmad-loop").mkdir(exist_ok=True)
            (repo / ".bmad-loop" / "late.txt").write_text("written mid-read\n")
        return result

    monkeypatch.setattr(verify, "_git", creating)
    assert _fp(repo).tree == git(repo, "rev-parse", "HEAD^{tree}")


def test_worktree_fingerprint_commit_moves_head(project):
    repo = project.project
    before = _fp(repo)
    (repo / "src.txt").write_text("committed\n")
    git(repo, "commit", "-qam", "move")
    after = _fp(repo)
    assert after.head != before.head
    assert after.head == git(repo, "rev-parse", "HEAD")


def test_worktree_fingerprint_never_touches_real_index(project):
    """An operator's staged state survives the read byte for byte: the staged
    `src.txt` differs from both HEAD and the worktree, and stays staged.

    Ablation: point the fingerprint's `add` at the real index (drop the
    `GIT_INDEX_FILE` env); the bytes change and `staged` is overwritten."""
    repo = project.project
    (repo / "src.txt").write_text("staged\n")
    git(repo, "add", "src.txt")
    (repo / "src.txt").write_text("edited\n")
    (repo / "new.txt").write_text("new\n")
    assert git(repo, "diff", "--cached", "--name-only") == "src.txt"
    assert git(repo, "show", ":src.txt") == "staged"
    index = repo / ".git" / "index"
    before = index.read_bytes()
    _fp(repo)
    assert index.read_bytes() == before
    assert git(repo, "diff", "--cached", "--name-only") == "src.txt"
    assert git(repo, "show", ":src.txt") == "staged"


def test_worktree_fingerprint_covers_siblings_of_a_subdirectory_project(project):
    """A project in a subdirectory of a larger repo: its verify commands may read
    a sibling, so a sibling edit (tracked or untracked) moves the fingerprint.

    Ablation: scope the fingerprint's `add` to `.` instead of `:/`; both edits
    leave the fingerprint taken from `app/` equal."""
    repo = project.project
    app = repo / "app"
    app.mkdir()
    (app / "main.txt").write_text("app\n")
    git(repo, "add", "app")
    git(repo, "commit", "-qm", "app")
    before = _fp(app)
    (repo / "src.txt").write_text("sibling edit\n")
    tracked = _fp(app)
    assert tracked.tree != before.tree
    (repo / "shared.txt").write_text("sibling new\n")
    assert _fp(app).tree != tracked.tree


def test_worktree_fingerprint_covers_force_added_ignored_files(project):
    """A file the real index tracks although an ignore rule matches it (`add -f`,
    not yet in HEAD) is what the commit after a reuse takes, so an edit or a
    deletion of it moves the fingerprint.

    Ablation: drop the `update-index` restage; the edit and the deletion both
    leave the fingerprint equal."""
    repo = project.project
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write("gen/\n")
    (repo / "gen").mkdir()
    (repo / "gen" / "out.txt").write_text("generated\n")
    git(repo, "add", "-f", "gen/out.txt")
    before = _fp(repo)
    (repo / "gen" / "out.txt").write_text("regenerated\n")
    edited = _fp(repo)
    assert edited.tree != before.tree
    (repo / "gen" / "out.txt").unlink()
    assert _fp(repo).tree not in (before.tree, edited.tree)


def _committed(repo: Path, rel: str, text: str, *, force: bool = False) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(repo, "add", *(("-f",) if force else ()), rel)
    git(repo, "commit", "-qm", f"add {rel}")
    return path


def test_worktree_fingerprint_exclude_leaves_the_path_out(project):
    """An `exclude` path is left out of the fingerprint: an edit to it keeps the
    fingerprint equal, while an edit to any other path still moves it.

    Ablation: drop the excluded-path `reset` from `worktree_fingerprint`; the
    excluded edit moves the tree."""
    repo = project.project
    ledger = _committed(repo, "notes/ledger.md", "open\n")
    exclude = ("notes/ledger.md",)
    before = verify.worktree_fingerprint(repo, exclude)
    ledger.write_text("done\n")
    assert verify.worktree_fingerprint(repo, exclude) == before
    assert _fp(repo).tree != before.tree  # the edit is real; only the exclusion hides it
    (repo / "src.txt").write_text("edited\n")
    assert verify.worktree_fingerprint(repo, exclude).tree != before.tree


def test_worktree_fingerprint_exclude_covers_a_force_added_path(project):
    """An excluded file an ignore rule matches (tracked by `add -f`) is restaged
    by the force-added listing, and the exclusion still leaves its edit out —
    without git refusing the stage over a pathspec that names an ignored path.

    Ablation: spell the exclusion as `:(exclude,literal)` pathspecs on the
    listing and the `add` instead of the `reset`; `add` refuses ("paths are
    ignored") and the fingerprint raises `GitError`."""
    repo = project.project
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write("gen/\n")
    ledger = _committed(repo, "gen/ledger.md", "open\n", force=True)
    exclude = ("gen/ledger.md",)
    before = verify.worktree_fingerprint(repo, exclude)
    ledger.write_text("done\n")
    assert verify.worktree_fingerprint(repo, exclude) == before
    assert _fp(repo).tree != before.tree


def test_worktree_fingerprint_exclude_of_an_untracked_ignored_path(project):
    """A gitignored, untracked excluded file (a ledger under an ignored output
    folder) fingerprints at all — `add` never sees a pathspec naming it — and a
    new excluded file that is NOT ignored stays out of the tree too.

    Ablation: spell the exclusion as `:(exclude,literal)` pathspecs on the
    `add`; the ignored case raises `GitError`."""
    repo = project.project
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write("out/\n")
    (repo / "out").mkdir()
    (repo / "out" / "ledger.md").write_text("open\n")
    before = verify.worktree_fingerprint(repo, ("out/ledger.md",))
    assert before == _fp(repo)
    (repo / "notes").mkdir()
    (repo / "notes" / "ledger.md").write_text("new\n")
    assert verify.worktree_fingerprint(repo, ("notes/ledger.md",)) == before


def _embedded_repo(repo: Path, name: str = "sub") -> None:
    sub = repo / name
    sub.mkdir()
    git(sub, "init", "-q", "-b", "main")
    (sub / "f.txt").write_text("inner\n")
    git(sub, "add", "f.txt")
    git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "inner")


def _tracked_gitlink(repo: Path) -> None:
    """A committed gitlink with its checkout present: the submodule shape, minus
    the `.gitmodules` URL plumbing a clone would need."""
    _embedded_repo(repo, "vendored")
    git(repo, "add", "vendored")
    git(repo, "commit", "-qm", "gitlink")


@pytest.mark.parametrize("make", [_embedded_repo, _tracked_gitlink], ids=["embedded", "submodule"])
def test_worktree_fingerprint_fingerprints_gitlinks(project, make):
    """A gitlink's working tree is fingerprinted as a level of its own: an
    untracked embedded repo (which `add -A` stages as a gitlink) and a committed
    gitlink both read stable, with the checkout's HEAD in `submodules`."""
    repo = project.project
    make(repo)
    first = _fp(repo)
    assert first == _fp(repo)
    assert len(first.submodules) == 1
    path, head, tree = first.submodules[0]
    assert head == git(repo / path, "rev-parse", "HEAD")
    assert tree is not None


def _add_submodule(repo: Path, tmp_path: Path, name: str = "module") -> Path:
    """A populated submodule at `name`, committed in `repo`; returns its checkout.
    Mirrors `_add_test_submodule` in test_verify_worktree.py."""
    origin = tmp_path / f"{name}-origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "test@example.com")
    git(origin, "config", "user.name", "Test")
    (origin / "payload.txt").write_text("submodule old\n")
    git(origin, "add", "payload.txt")
    git(origin, "commit", "-q", "-m", "submodule baseline")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), name)
    git(repo, "commit", "-q", "-m", f"add submodule {name}")
    checkout = repo / name
    git(checkout, "config", "user.email", "test@example.com")
    git(checkout, "config", "user.name", "Test")
    return checkout


def _uninitialized_submodule(repo: Path, tmp_path: Path) -> Path:
    """A populated submodule deinitialised: gitlink in the index, `.gitmodules`
    in place, and an empty directory at the path — the shape a clone without
    `--recurse-submodules` leaves every gitlink in."""
    checkout = _add_submodule(repo, tmp_path)
    git(repo, "submodule", "deinit", "-q", "-f", "--", "module")
    assert checkout.is_dir() and not any(checkout.iterdir())
    return checkout


def _nested_submodule(repo: Path, tmp_path: Path) -> Path:
    """`module` holding its own submodule `inner`, both checked out; returns the
    `inner` checkout."""
    inner_origin = tmp_path / "inner-origin"
    inner_origin.mkdir()
    git(inner_origin, "init", "-q", "-b", "main")
    (inner_origin / "deep.txt").write_text("deep\n")
    git(inner_origin, "add", "deep.txt")
    git(inner_origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "deep")
    outer_origin = tmp_path / "outer-origin"
    outer_origin.mkdir()
    git(outer_origin, "init", "-q", "-b", "main")
    (outer_origin / "payload.txt").write_text("outer\n")
    git(
        outer_origin,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(inner_origin),
        "inner",
    )
    git(outer_origin, "add", "-A")
    git(outer_origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "outer")
    git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(outer_origin),
        "module",
    )
    git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "-q",
        "--init",
        "--recursive",
    )
    git(repo, "commit", "-q", "-m", "add nested submodule")
    inner = repo / "module" / "inner"
    assert (inner / "deep.txt").is_file()
    return inner


def _same_dir(a: str | Path, b: Path) -> bool:
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(b.resolve()))


def _entry(fp: verify.TreeFingerprint, path: str) -> tuple[str, str | None, str | None]:
    found = [entry for entry in fp.submodules if entry[0] == path]
    assert len(found) == 1, fp.submodules
    return found[0]


def test_worktree_fingerprint_submodule_tracked_edit_moves(project, tmp_path):
    """A tracked edit inside a submodule leaves the parent's tree hash (it pins
    only the gitlink commit) equal, and still moves the fingerprint.

    Ablation: skip the recursion (append the entry without fingerprinting the
    checkout); the two reads compare equal."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    before = _fp(repo)
    (checkout / "payload.txt").write_text("edited\n")
    after = _fp(repo)
    assert after.tree == before.tree
    assert after != before


def test_worktree_fingerprint_submodule_untracked_file_moves(project, tmp_path):
    """A new untracked file inside a submodule moves the fingerprint.

    Ablation: skip the recursion; the two reads compare equal."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    before = _fp(repo)
    (checkout / "new.txt").write_text("new\n")
    after = _fp(repo)
    assert after.tree == before.tree
    assert after != before


def test_worktree_fingerprint_submodule_head_moves(project, tmp_path):
    """A commit inside a submodule moves its recorded HEAD (and the parent's
    staged gitlink).

    Ablation: drop `sub_head` from the entry; the entry no longer names the new
    commit."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    before = _fp(repo)
    git(checkout, "commit", "-q", "--allow-empty", "-m", "moved")
    after = _fp(repo)
    assert after != before
    assert _entry(after, "module")[1] == git(checkout, "rev-parse", "HEAD")


def test_worktree_fingerprint_submodule_ignore_all_head_moves(project, tmp_path):
    """Under `.gitmodules`' `ignore = all` the parent's `add -A` keeps the old
    gitlink commit, and an empty commit leaves the submodule's tree alike: only
    the recorded HEAD sees the move.

    Ablation: drop `sub_head` from the entry; the two reads compare equal."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    git(repo, "config", "-f", ".gitmodules", "submodule.module.ignore", "all")
    git(repo, "commit", "-q", "-am", "ignore all")
    before = _fp(repo)
    git(checkout, "commit", "-q", "--allow-empty", "-m", "moved")
    after = _fp(repo)
    assert after.tree == before.tree
    assert _entry(after, "module")[2] == _entry(before, "module")[2]
    assert after != before


def test_worktree_fingerprint_nested_submodule_recurses(project, tmp_path):
    """A submodule inside a submodule is found in the outer one's own listing and
    fingerprinted at its top-relative path; an edit there moves only its entry.

    Ablation: a depth cap of 1; the read refuses `depth: module/inner`."""
    repo = project.project
    inner = _nested_submodule(repo, tmp_path)
    before = _fp(repo)
    assert [entry[0] for entry in before.submodules] == ["module", "module/inner"]
    assert before == _fp(repo)
    (inner / "deep.txt").write_text("edited\n")
    after = _fp(repo)
    assert after.tree == before.tree
    assert _entry(after, "module") == _entry(before, "module")
    assert _entry(after, "module/inner") != _entry(before, "module/inner")


def test_worktree_fingerprint_gitlink_beside_a_subdirectory_project(project, tmp_path):
    """Read from a project in a subdirectory, a submodule at the repository root
    is still found at its root-relative path and fingerprinted.

    Ablation: drop `--full-name` from the gitlink listing; the path reads
    `../module` from `app/` and the read refuses."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    app = repo / "app"
    app.mkdir()
    (app / "main.txt").write_text("app\n")
    git(repo, "add", "app")
    git(repo, "commit", "-q", "-m", "app")
    before = _fp(app)
    assert [entry[0] for entry in before.submodules] == ["module"]
    (checkout / "payload.txt").write_text("edited\n")
    assert _fp(app) != before


def test_worktree_fingerprint_depth_cap_refuses(project, tmp_path, monkeypatch):
    """A gitlink deeper than the cap refuses with its top-relative path.

    Ablation: drop the depth check; the read returns a fingerprint."""
    repo = project.project
    _nested_submodule(repo, tmp_path)
    monkeypatch.setattr(verify, "_FINGERPRINT_MAX_DEPTH", 1)
    with pytest.raises(verify.FingerprintRefused, match=r"^depth: module/inner$"):
        _fp(repo)


def test_worktree_fingerprint_uninitialized_submodule_is_stable(project, tmp_path):
    """An unpopulated submodule (an empty directory) is pinned as empty, and reads
    stable.

    Ablation: classify an empty directory like a populated one; the toplevel
    probe names the superproject and the read refuses `not-a-checkout`."""
    repo = project.project
    _uninitialized_submodule(repo, tmp_path)
    first = _fp(repo)
    assert first.submodules == (("module", None, None),)
    assert first == _fp(repo)


def test_worktree_fingerprint_unpopulated_then_populated_moves(project, tmp_path):
    """Populating an uninitialised submodule at its pinned commit leaves the
    parent's staged gitlink equal, and still moves the fingerprint.

    Ablation: record no entry for either an unpopulated directory or a checked-out
    one (skip the recursion); the two reads compare equal."""
    repo = project.project
    _uninitialized_submodule(repo, tmp_path)
    before = _fp(repo)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    after = _fp(repo)
    assert after.tree == before.tree
    assert after != before
    assert _entry(after, "module")[1] is not None


def test_worktree_fingerprint_unpopulated_dir_with_files_refuses(project, tmp_path):
    """Files written into an unpopulated submodule's directory belong to no
    repository of their own (git keeps the gitlink staged): the toplevel probe
    from inside names the superproject, so the read refuses.

    Ablation: drop the toplevel check; the read no longer refuses
    `not-a-checkout`."""
    repo = project.project
    checkout = _uninitialized_submodule(repo, tmp_path)
    (checkout / "stray.txt").write_text("stray\n")
    with pytest.raises(verify.FingerprintRefused, match=r"^not-a-checkout: module$"):
        _fp(repo)


def test_worktree_fingerprint_unborn_nested_head_faults(project, tmp_path):
    """A submodule switched to an unborn branch cannot be staged or read: a
    git fault, never a fingerprint."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    git(checkout, "checkout", "-q", "--orphan", "unborn")
    with pytest.raises(verify.GitError):
        _fp(repo)


def test_worktree_fingerprint_nested_repo_without_commit_faults(project):
    """An untracked nested repo with no commit is a git fault (`add -A` refuses
    it), never a fingerprint."""
    repo = project.project
    nested = repo / "fresh"
    nested.mkdir()
    git(nested, "init", "-q", "-b", "main")
    (nested / "f.txt").write_text("x\n")
    with pytest.raises(verify.GitError):
        _fp(repo)


def test_worktree_fingerprint_submodule_real_index_untouched(project, tmp_path):
    """A submodule's staged state survives the read byte for byte, like the
    parent's (`test_worktree_fingerprint_never_touches_real_index`).

    Ablation: drop the nested level's own `GIT_INDEX_FILE` (stage into the
    submodule's real index); the bytes change and `staged` is overwritten.
    Ablation: drop `GIT_OPTIONAL_LOCKS=0`; the `git status` the parent's `add`
    runs inside the submodule refreshes its index, and the bytes change."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    (checkout / "payload.txt").write_text("staged\n")
    git(checkout, "add", "payload.txt")
    (checkout / "payload.txt").write_text("edited\n")
    (checkout / "new.txt").write_text("new\n")
    index = checkout / git(checkout, "rev-parse", "--git-path", "index")
    before = index.read_bytes()
    _fp(repo)
    assert index.read_bytes() == before
    assert git(checkout, "diff", "--cached", "--name-only") == "payload.txt"
    assert git(checkout, "show", ":payload.txt") == "staged"


def test_worktree_fingerprint_nested_env_isolated(project, tmp_path, monkeypatch):
    """No git call inside a submodule inherits the parent level's environment:
    not its temp `GIT_INDEX_FILE` (which would stage the submodule into the
    parent's temp index), nor a repository-local variable from the process
    environment. The parent tree stays the fresh build's.

    Ablation: pass the parent level's `env` down as the nested `base`; the
    parent's `GIT_INDEX_FILE` reaches the submodule's calls."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    (checkout / "payload.txt").write_text("edited\n")
    monkeypatch.setenv("GIT_REPLACE_REF_BASE", "refs/fingerprint-test-replace/")
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    real = verify._run_git

    def spy(cmd, repo_arg, **kwargs):
        calls.append((list(cmd), kwargs.get("env")))
        return real(cmd, repo_arg, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(verify, "_run_git", spy)
        fp = _fp(repo)
    parent_indexes = {
        env["GIT_INDEX_FILE"]
        for cmd, env in calls
        if env and "GIT_INDEX_FILE" in env and cmd[2] == str(repo)
    }
    assert len(parent_indexes) == 1
    nested = [(cmd, env) for cmd, env in calls if cmd[1] == "-C" and _same_dir(cmd[2], checkout)]
    assert nested
    for cmd, env in nested:
        assert env is not None, cmd
        assert "GIT_REPLACE_REF_BASE" not in env, cmd
        assert "GIT_DIR" not in env and "GIT_WORK_TREE" not in env, cmd
        assert env.get("GIT_INDEX_FILE") not in parent_indexes, cmd
    assert fp.tree == _fresh_fp(repo, monkeypatch).tree


def test_worktree_fingerprint_submodule_mixed_eol_under_safecrlf(project, tmp_path):
    """`core.autocrlf=true` + `core.safecrlf=true` inside a submodule: the nested
    `add` takes the same `-c core.safecrlf=false` as the top level.

    Ablation: drop `-c core.safecrlf=false`; the nested `add` fails and this
    raises GitError."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    git(checkout, "config", "core.autocrlf", "true")
    git(checkout, "config", "core.safecrlf", "true")
    (checkout / "payload.txt").write_bytes(b"one\r\ntwo\nthree\r\n")
    fp = _fp(repo)
    assert _entry(fp, "module")[1] == git(checkout, "rev-parse", "HEAD")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_worktree_fingerprint_symlinked_gitlink_refuses(project, tmp_path):
    """A gitlink whose checkout is a symlink refuses. `add -A` restages a symlink
    as a link, so the gitlink survives only where the post-stage reset restores
    HEAD's entry: an `exclude`d path.

    Ablation: drop the `is_symlink` check; the read follows the link and returns."""
    repo = project.project
    _tracked_gitlink(repo)
    elsewhere = tmp_path / "elsewhere"
    (repo / "vendored").rename(elsewhere)
    (repo / "vendored").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(verify.FingerprintRefused, match=r"^symlink: vendored$"):
        verify.worktree_fingerprint(repo, ("vendored",))


def test_worktree_fingerprint_unborn_head_raises(project):
    repo = project.project
    git(repo, "checkout", "-q", "--orphan", "unborn")
    with pytest.raises(verify.GitError):
        _fp(repo)


def test_worktree_fingerprint_mixed_eol_under_safecrlf(project):
    """`core.autocrlf=true` + `core.safecrlf=true` makes `add` refuse an
    irreversible EOL conversion, which a mixed-EOL tracked file is.

    Ablation: drop `-c core.safecrlf=false`; the `add` fails and this raises
    GitError."""
    repo = project.project
    git(repo, "config", "core.autocrlf", "true")
    git(repo, "config", "core.safecrlf", "true")
    (repo / "src.txt").write_bytes(b"one\r\ntwo\nthree\r\n")
    fp = _fp(repo)
    assert fp.head == git(repo, "rev-parse", "HEAD")


# --- fingerprint temp index seeded from the real index (DW-638) -------------------


def _fresh_fp(repo: Path, monkeypatch, exclude: tuple[str, ...] = ()) -> verify.TreeFingerprint:
    """The fingerprint with the seed forced off: the temp index built from HEAD."""
    with monkeypatch.context() as m:
        m.setattr(verify, "_seed_fingerprint_index", lambda *_args: "forced")
        return verify.worktree_fingerprint(repo, exclude)


def _seeded_fp(repo: Path, monkeypatch, exclude: tuple[str, ...] = ()) -> verify.TreeFingerprint:
    """The fingerprint, asserting it really took the seeded path."""
    real = verify._seed_fingerprint_index
    reasons: list[str | None] = []

    def spy(*args):
        reasons.append(real(*args))
        return reasons[-1]

    with monkeypatch.context() as m:
        m.setattr(verify, "_seed_fingerprint_index", spy)
        fp = verify.worktree_fingerprint(repo, exclude)
    assert reasons == [None]
    return fp


def test_fingerprint_seed_with_a_submodule_matches_fresh_build(project, tmp_path, monkeypatch):
    """Each level seeds its own temp index from its own real index (the nested
    seed locates the submodule's index, not the parent's temp one), and the
    seeded read equals the fresh build with edits at both levels.

    Ablation: hand the nested seed its temp-index `env` as `base_env`; `--git-path
    index` names the temp index itself and the nested seed is refused."""
    repo = project.project
    checkout = _add_submodule(repo, tmp_path)
    (checkout / "payload.txt").write_text("edited\n")
    (checkout / "new.txt").write_text("new\n")
    (repo / "top.txt").write_text("top\n")
    real = verify._seed_fingerprint_index
    reasons: list[str | None] = []

    def spy(*args):
        reasons.append(real(*args))
        return reasons[-1]

    with monkeypatch.context() as m:
        m.setattr(verify, "_seed_fingerprint_index", spy)
        seeded = verify.worktree_fingerprint(repo)
    assert reasons == [None, None]
    assert seeded == _fresh_fp(repo, monkeypatch)
    assert _entry(seeded, "module")[1] == git(checkout, "rev-parse", "HEAD")


def _seed_reason(repo: Path, tmp_path: Path) -> str | None:
    """`_seed_fingerprint_index` run directly against a temp index outside the repo."""
    env = {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "seed-index")}
    return verify._seed_fingerprint_index(repo, git(repo, "rev-parse", "HEAD"), env)


def _debug_stat(repo: Path, index: Path, rel: str) -> tuple[str, str]:
    """`(mtime, size)` of `rel`'s entry in `index`, from `ls-files --debug`."""
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--debug", "--", rel],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_INDEX_FILE": str(index)},
    ).stdout
    mtime = re.search(r"mtime: (\S+)", out)
    size = re.search(r"size: (\d+)", out)
    assert mtime and size, out
    return mtime[1], size[1]


def test_fingerprint_seed_matches_fresh_build_over_staged_only_state(project, monkeypatch):
    """The seeded read equals the fresh build in a state mixing worktree changes
    with every kind of staged-only real-index state the copy carries: a staged edit
    that differs from the worktree, a staged new file since deleted, an `add -N`
    entry, a staged file under the excluded `.bmad-loop/`, and a `git rm --cached`
    of a committed file `.git/info/exclude` matches.

    Ablation: drop the `read-tree -m -i` and fingerprint the raw copy; the staged
    `.bmad-loop/` file and the `rm --cached` file diverge from the fresh build."""
    repo = project.project
    _committed(repo, "gone.txt", "doomed\n").unlink()
    staged = _committed(repo, "staged.txt", "head\n")
    cached = _committed(repo, "cached.log", "kept in HEAD\n")
    (repo / "src.txt").write_text("edited\n")
    (repo / "new.txt").write_text("untracked\n")
    staged.write_text("staged\n")
    git(repo, "add", "staged.txt")
    staged.write_text("worktree\n")
    (repo / "ghost.txt").write_text("staged then deleted\n")
    git(repo, "add", "ghost.txt")
    (repo / "ghost.txt").unlink()
    (repo / "intent.txt").write_text("intent to add\n")
    git(repo, "add", "-N", "intent.txt")
    (repo / ".bmad-loop").mkdir(exist_ok=True)
    (repo / ".bmad-loop" / "staged.txt").write_text("orchestrator\n")
    git(repo, "add", ".bmad-loop/staged.txt")
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write("*.log\n")
    git(repo, "rm", "-q", "--cached", "cached.log")
    assert cached.exists()

    seeded = _seeded_fp(repo, monkeypatch)
    assert seeded == _fresh_fp(repo, monkeypatch)
    assert seeded.tree != git(repo, "rev-parse", "HEAD^{tree}")


def test_fingerprint_seed_matches_fresh_build_with_exclude_and_force_added(project, monkeypatch):
    """An `exclude` and a force-added ignored file take the same tree seeded as
    fresh, both before and after an edit to each."""
    repo = project.project
    with (repo / ".git" / "info" / "exclude").open("a") as f:
        f.write("gen/\n")
    ledger = _committed(repo, "notes/ledger.md", "open\n")
    (repo / "gen").mkdir()
    (repo / "gen" / "out.txt").write_text("generated\n")
    git(repo, "add", "-f", "gen/out.txt")
    exclude = ("notes/ledger.md",)
    before = _seeded_fp(repo, monkeypatch, exclude)
    assert before == _fresh_fp(repo, monkeypatch, exclude)
    ledger.write_text("done\n")
    (repo / "gen" / "out.txt").write_text("regenerated\n")
    after = _seeded_fp(repo, monkeypatch, exclude)
    assert after == _fresh_fp(repo, monkeypatch, exclude)
    assert after.tree != before.tree


def test_fingerprint_seed_keeps_the_stat_cache(project, tmp_path):
    """The point of the seed: an entry whose blob matches HEAD keeps the real
    index's stat info (a fresh `read-tree HEAD` has none, so `add -A` re-hashes).

    Ablation: swap `read-tree -m -i` for a plain `read-tree` on the copy; the entry
    comes back with a zero mtime and size."""
    repo = project.project
    past = time.time() - 100  # well before the index write: never racily clean
    os.utime(repo / "src.txt", (past, past))
    git(repo, "update-index", "-q", "--refresh")
    real = _debug_stat(repo, repo / ".git" / "index", "src.txt")
    assert real[1] != "0"
    assert _seed_reason(repo, tmp_path) is None
    assert _debug_stat(repo, tmp_path / "seed-index", "src.txt") == real


def test_fingerprint_seed_leaves_the_real_index_untouched(project, monkeypatch):
    """A seeded read only copies the real index: its bytes and its mtime survive.

    Ablation: seed by running `read-tree -m` on the real index (drop the copy and
    the temp `GIT_INDEX_FILE` from the seed); the staged edit is lost."""
    repo = project.project
    (repo / "src.txt").write_text("staged\n")
    git(repo, "add", "src.txt")
    (repo / "src.txt").write_text("edited\n")
    index = repo / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    _seeded_fp(repo, monkeypatch)
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def _subdir_project(repo: Path) -> Path:
    app = repo / "app"
    app.mkdir()
    (app / "main.txt").write_text("app\n")
    git(repo, "add", "app")
    git(repo, "commit", "-qm", "app")
    return app


def test_fingerprint_seed_from_a_subdirectory_project(project, monkeypatch):
    """A project in a subdirectory seeds too: `--git-path index` answers relative
    to it (`../.git/index`), and a dirty sibling lands the same tree as fresh."""
    app = _subdir_project(project.project)
    (project.project / "src.txt").write_text("sibling edit\n")
    assert _seeded_fp(app, monkeypatch) == _fresh_fp(app, monkeypatch)


def test_fingerprint_seed_flags_check_covers_siblings(project, tmp_path, monkeypatch):
    """A flagged entry outside a subdirectory project still refuses: `add -A :/`
    would skip the sibling's edit, so the flags check reads the whole index.

    Ablation: drop the `:/` pathspec from the `ls-files -v`; the reason is
    `None`."""
    repo = project.project
    app = _subdir_project(repo)
    git(repo, "update-index", "--assume-unchanged", "src.txt")
    (repo / "src.txt").write_text("sibling edit\n")
    assert _seed_reason(app, tmp_path) == "index-flags"
    assert verify.worktree_fingerprint(app) == _fresh_fp(app, monkeypatch)


def _assert_refused_to_fresh(repo: Path, tmp_path: Path, monkeypatch, reason: str) -> None:
    """The seed refuses with `reason`, and the fingerprint still answers — the
    fresh build's tree, which carries the dirty `src.txt`."""
    (repo / "src.txt").write_text("dirty\n")
    assert _seed_reason(repo, tmp_path) == reason
    fp = verify.worktree_fingerprint(repo)
    assert fp == _fresh_fp(repo, monkeypatch)
    assert fp.tree != git(repo, "rev-parse", "HEAD^{tree}")


def test_fingerprint_seed_refuses_split_index(project, tmp_path, monkeypatch):
    """A split index's shared half is not in the copy.

    Ablation: drop the `core.splitindex` check; the reason becomes
    `shared-index` (or `None` once the shared file is gone)."""
    repo = project.project
    git(repo, "config", "core.splitIndex", "true")
    git(repo, "update-index", "--split-index")
    _assert_refused_to_fresh(repo, tmp_path, monkeypatch, "split-index")


def test_fingerprint_seed_refuses_a_shared_index_file(project, tmp_path, monkeypatch):
    """A `sharedindex.*` beside the index refuses even with `core.splitIndex` unset.

    Ablation: drop the `sharedindex.*` glob; the seed returns `None`."""
    repo = project.project
    (repo / ".git" / "sharedindex.0").write_bytes(b"")
    _assert_refused_to_fresh(repo, tmp_path, monkeypatch, "shared-index")


@pytest.mark.parametrize("value", ["true", "", "a-hook"])
def test_fingerprint_seed_refuses_fsmonitor(project, tmp_path, value):
    """Any `core.fsmonitor` value but a clear false refuses — its valid bits stand
    in for the stat check. Reason only: a fingerprint under `true` would spawn the
    fsmonitor daemon; the full fallback runs in the hook row of the next test.

    Ablation: drop the `core.fsmonitor` check; every row returns `None`."""
    repo = project.project
    git(repo, "config", "core.fsmonitor", value)
    assert _seed_reason(repo, tmp_path) == "fsmonitor"


def test_fingerprint_seed_fsmonitor_hook_falls_back(project, tmp_path, monkeypatch):
    """A (missing) fsmonitor hook refuses and the fresh build still answers.

    Ablation: drop the `core.fsmonitor` check; the reason is `None`."""
    repo = project.project
    git(repo, "config", "core.fsmonitor", str(tmp_path / "missing-hook"))
    _assert_refused_to_fresh(repo, tmp_path, monkeypatch, "fsmonitor")


@pytest.mark.parametrize("value", ["false", "No", "OFF", "0"])
def test_fingerprint_seed_accepts_a_clear_false_fsmonitor(project, tmp_path, monkeypatch, value):
    """A clear-false `core.fsmonitor` does not refuse.

    Ablation: treat any set value as on; every row refuses `fsmonitor`."""
    repo = project.project
    git(repo, "config", "core.fsmonitor", value)
    assert _seed_reason(repo, tmp_path) is None
    (repo / "src.txt").write_text("dirty\n")
    assert _seeded_fp(repo, monkeypatch) == _fresh_fp(repo, monkeypatch)


def test_fingerprint_seed_refuses_a_missing_index(project, tmp_path, monkeypatch):
    """No real index file, nothing to copy.

    Ablation: drop the `is_file()` check; the copy fails and the reason is
    `copy`."""
    repo = project.project
    (repo / ".git" / "index").unlink()
    _assert_refused_to_fresh(repo, tmp_path, monkeypatch, "no-index")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_fingerprint_seed_refuses_flagged_entries(project, tmp_path, monkeypatch, flag):
    """`read-tree -m` keeps an entry's assume-unchanged / skip-worktree bit, and
    `add -A` would then skip the flagged file's edit.

    Ablation: drop the `ls-files -v` tag check; the reason is `None` and the
    seeded tree misses the `src.txt` edit."""
    repo = project.project
    git(repo, "update-index", flag, "src.txt")
    _assert_refused_to_fresh(repo, tmp_path, monkeypatch, "index-flags")


def test_fingerprint_seed_refuses_an_unmerged_index(project, tmp_path, monkeypatch):
    """A conflicted merge leaves stages `read-tree -m -i` will not merge onto.

    Ablation: swap `read-tree -m -i` for a plain `read-tree`; it discards the
    stages and the reason is `None`."""
    repo = project.project
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "src.txt").write_text("side\n")
    git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "-")
    (repo / "src.txt").write_text("main\n")
    git(repo, "commit", "-qam", "main")
    merge = subprocess.run(["git", "-C", str(repo), "merge", "-q", "side"], capture_output=True)
    assert merge.returncode != 0
    assert git(repo, "ls-files", "-u")
    _assert_refused_to_fresh(repo, tmp_path, monkeypatch, "read-tree-m")


def test_fingerprint_seed_refuses_a_config_read_fault(project, tmp_path, monkeypatch):
    """A `config --get-regexp` rc other than 0/1 is a fault, not "unset".

    Ablation: accept any rc from the config read; the reason is `None`."""
    repo = project.project
    (repo / "src.txt").write_text("dirty\n")
    fresh = _fresh_fp(repo, monkeypatch)
    real = verify.git_bytes

    def faulty(repo_: Path, *args: str, **kwargs):
        if args[:2] == ("config", "--get-regexp"):
            return subprocess.CompletedProcess(list(args), 2, b"", b"config broke")
        return real(repo_, *args, **kwargs)

    monkeypatch.setattr(verify, "git_bytes", faulty)
    assert _seed_reason(repo, tmp_path) == "config"
    assert verify.worktree_fingerprint(repo) == fresh


def test_verify_reuse_key_folds_case_under_normcase(tmp_path, monkeypatch):
    import ntpath

    monkeypatch.setattr(os.path, "normcase", ntpath.normcase)
    pol = Policy(verify=VerifyPolicy(commands=(_OK,)))
    assert verify.verify_reuse_key(pol, tmp_path / "Root") == verify.verify_reuse_key(
        pol, tmp_path / "ROOT"
    )
    assert verify.verify_reuse_key(pol, tmp_path / "a") != verify.verify_reuse_key(
        pol, tmp_path / "b"
    )


def test_verify_reuse_key_ignores_stream_capture_kb(tmp_path):
    a = Policy(verify=VerifyPolicy(commands=(_OK,), stream_capture_kb=1))
    b = Policy(verify=VerifyPolicy(commands=(_OK,), stream_capture_kb=2))
    assert verify.verify_reuse_key(a, tmp_path) == verify.verify_reuse_key(b, tmp_path)


_REUSE_FP = verify.TreeFingerprint(head="h" * 40, tree="t" * 40)
_REUSE_OUTCOME = verify.VerifyOutcome(ok=True, reason="stored green pass")


class _ReuseRig:
    """Counts `run_verify_commands` calls and fingerprint reads, and records every
    reuse decision; `fp` is what the stubbed fingerprint answers (an exception
    instance is raised instead)."""

    def __init__(self, monkeypatch, fp: object = _REUSE_FP):
        self.runs = 0
        self.fp_reads = 0
        self.fp = fp
        self.decisions: list[verify.ReuseDecision] = []
        self.results: list[tuple] = []

        def run(policy, cwd):
            self.runs += 1
            return []

        def fingerprint(repo):
            self.fp_reads += 1
            if isinstance(self.fp, BaseException):
                raise self.fp
            return self.fp

        monkeypatch.setattr(verify, "run_verify_commands", run)
        monkeypatch.setattr(verify, "worktree_fingerprint", fingerprint)

    def request(self, key: verify.VerifyReuseKey) -> verify.VerifyReuse:
        return verify.VerifyReuse(
            key=key,
            fingerprint=_REUSE_FP,
            outcome=_REUSE_OUTCOME,
            on_decision=self.decisions.append,
        )


def _reuse_policy(**kw) -> Policy:
    return Policy(verify=VerifyPolicy(commands=(_OK,), **kw))


def test_reuse_seam_match_returns_stored_outcome_without_running(project, monkeypatch):
    rig = _ReuseRig(monkeypatch)
    pol = _reuse_policy()
    reuse = rig.request(verify.verify_reuse_key(pol, project.repo_root))
    out = verify._verify_review_commands(pol, project, on_results=rig.results.append, reuse=reuse)
    assert out is _REUSE_OUTCOME
    assert rig.runs == 0
    assert rig.results == []
    assert rig.decisions == [verify.ReuseDecision(True, None, None, _REUSE_FP)]


@pytest.mark.parametrize(
    "field",
    [
        {"commands": ("exit 0", "exit 0")},
        {"command_timeout_min": 7},
        {"env_fault_rc": 75},
        {"cwd": "elsewhere"},
    ],
    ids=["commands", "timeout", "env_fault_rc", "cwd"],
)
def test_reuse_seam_policy_mismatch_runs(project, monkeypatch, field):
    """Each key field on its own refuses the reuse, before any fingerprint is spent.

    Ablation: drop the key comparison in `_decide_reuse`; every row reuses."""
    rig = _ReuseRig(monkeypatch)
    pol = _reuse_policy()
    key = dataclasses.replace(verify.verify_reuse_key(pol, project.repo_root), **field)
    out = verify._verify_review_commands(pol, project, reuse=rig.request(key))
    assert out is not _REUSE_OUTCOME
    assert rig.runs == 1
    assert rig.fp_reads == 0
    assert [d.decline for d in rig.decisions] == ["policy-mismatch"]
    assert not rig.decisions[0].reused


def test_reuse_seam_tree_mismatch_runs(project, monkeypatch):
    """Ablation: drop the fingerprint comparison in `_decide_reuse`; it reuses."""
    moved = verify.TreeFingerprint(head=_REUSE_FP.head, tree="u" * 40)
    rig = _ReuseRig(monkeypatch, fp=moved)
    pol = _reuse_policy()
    out = verify._verify_review_commands(
        pol, project, reuse=rig.request(verify.verify_reuse_key(pol, project.repo_root))
    )
    assert out is not _REUSE_OUTCOME
    assert rig.runs == 1
    assert rig.decisions == [verify.ReuseDecision(False, "tree-mismatch", None, moved)]


@pytest.mark.parametrize(
    ("exc", "decline", "detail"),
    [
        (verify.GitError("git broke"), "fingerprint-fault", "git broke"),
        (verify.GitSpawnError("no spawn"), "fingerprint-fault", "no spawn"),
        (OSError("disk full"), "fingerprint-fault", "disk full"),
        (
            verify.FingerprintRefused("not-a-checkout: vendored"),
            "gitlinks",
            "not-a-checkout: vendored",
        ),
    ],
    ids=["git", "spawn", "oserror", "gitlinks"],
)
def test_reuse_seam_fingerprint_fault_runs(project, monkeypatch, exc, decline, detail):
    """A fault is never a match: it declines with its reason and the commands run.
    A refusal's cause and path ride in `detail`, like a fault's text.

    Ablation: let `_decide_reuse` treat a fault as a match; every row reuses.
    Ablation: decline `gitlinks` with a `None` detail; the `gitlinks` row fails."""
    rig = _ReuseRig(monkeypatch, fp=exc)
    pol = _reuse_policy()
    out = verify._verify_review_commands(
        pol, project, reuse=rig.request(verify.verify_reuse_key(pol, project.repo_root))
    )
    assert out is not _REUSE_OUTCOME
    assert rig.runs == 1
    assert rig.decisions == [verify.ReuseDecision(False, decline, detail, None)]


def test_decide_reuse_fingerprints_with_the_request_exclude(project):
    """`_decide_reuse` takes the gate-time fingerprint with `VerifyReuse.exclude`,
    so a pass fingerprinted with an exclusion matches at the gate after a change
    to the excluded path alone — and declines `tree-mismatch` without it.

    Ablation: call `worktree_fingerprint(cwd)` in `_decide_reuse` regardless of
    the request's `exclude`; the first decision declines."""
    repo = project.repo_root
    ledger = _committed(repo, "notes/ledger.md", "open\n")
    exclude = ("notes/ledger.md",)
    pol = _reuse_policy()
    key = verify.verify_reuse_key(pol, repo)
    minted = verify.worktree_fingerprint(repo, exclude)
    ledger.write_text("done\n")

    def request(excl: tuple[str, ...]) -> verify.VerifyReuse:
        return verify.VerifyReuse(
            key=key,
            fingerprint=minted,
            outcome=_REUSE_OUTCOME,
            on_decision=lambda _d: None,
            exclude=excl,
        )

    assert verify._decide_reuse(request(exclude), pol, repo) == verify.ReuseDecision(
        True, None, None, minted
    )
    declined = verify._decide_reuse(request(()), pol, repo)
    assert (declined.reused, declined.decline) == (False, "tree-mismatch")


def test_reuse_seam_hard_stop_declines_a_match(project, monkeypatch):
    """A hard stop pending once the fingerprint matched must not let the stored
    green pass commit the story: the match declines with `hard-stop` and the
    commands run, where a pending stop yields interrupted, unspawned results.

    Ablation: drop the `hard_stop_pending()` check in `verify_commands_outcome`;
    the stored outcome comes back and nothing runs."""
    rig = _ReuseRig(monkeypatch)
    monkeypatch.setattr(childrun, "hard_stop_pending", lambda: True)
    pol = _reuse_policy()
    out = verify._verify_review_commands(
        pol, project, reuse=rig.request(verify.verify_reuse_key(pol, project.repo_root))
    )
    assert out is not _REUSE_OUTCOME
    assert rig.runs == 1
    assert rig.decisions == [verify.ReuseDecision(False, "hard-stop", None, _REUSE_FP)]


def test_reuse_seam_failed_preflight_decides_nothing(project, monkeypatch):
    """The environment preflight still runs ahead of a reuse, and a failed one
    returns before any decision is taken.

    Ablation: move the reuse decision above the preflight; a decision lands."""
    rig = _ReuseRig(monkeypatch)
    pol = Policy(
        verify=VerifyPolicy(commands=(_OK,)), environment=EnvironmentPolicy(probes=(_FAIL,))
    )
    out = verify._verify_review_commands(
        pol, project, reuse=rig.request(verify.verify_reuse_key(pol, project.repo_root))
    )
    assert not out.ok
    assert out is not _REUSE_OUTCOME
    assert rig.runs == 0
    assert rig.decisions == []


def test_verify_review_status_failure_decides_nothing(project, monkeypatch):
    """Status checks stay ahead of the commands: a spec short of `done` fails the
    gate with no reuse decision and no run."""
    task, gate = _review_gate_at_done(project, "review")
    write_spec(Path(task.spec_file), "in-progress", task.baseline_commit)
    rig = _ReuseRig(monkeypatch)
    pol = _reuse_policy()
    out = gate(
        task, project, pol, reuse=rig.request(verify.verify_reuse_key(pol, project.repo_root))
    )
    assert not out.ok and "spec status" in out.reason
    assert rig.runs == 0
    assert rig.decisions == []


@pytest.mark.parametrize(
    "mode", ["review", "review_stories", "review_bundle", "review_tickets", "review_tickets_park"]
)
def test_review_gates_forward_reuse(project, monkeypatch, mode):
    """Each eligible review gate threads `reuse=` through to the seam, the tickets
    gate on both of its command paths (built, and the awaiting-operator park), and
    the sweep bundle gate past its ledger done-check.

    Ablation: drop `reuse=reuse` from a gate's `_verify_review_commands` call; its
    row runs the commands."""
    kw: dict[str, object] = {}
    if mode == "review_tickets":
        task, _ = _reviewed_ticket(project, "built")
        gate = verify.verify_review_tickets
    elif mode == "review_tickets_park":
        task, _ = _reviewed_ticket(project, "awaiting-operator", operator_actions=["publish DNS"])
        gate = verify.verify_review_tickets
        kw["operator_park"] = True
    else:
        task, gate = _review_gate_at_done(project, mode)
    rig = _ReuseRig(monkeypatch)
    pol = _reuse_policy()
    out = gate(
        task,
        project,
        pol,
        reuse=rig.request(verify.verify_reuse_key(pol, project.repo_root)),
        **kw,
    )
    assert out is _REUSE_OUTCOME
    assert rig.runs == 0
    assert [d.reused for d in rig.decisions] == [True]
