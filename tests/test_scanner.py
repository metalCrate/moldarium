"""Tests for the pure file scanner (TASK-002).

Fixtures are kept in this file on purpose: ``tests/conftest.py`` belongs to
another agent working on the core.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from agent_sync.scanner import (
    DEFAULT_EXCLUDE,
    ChangeSet,
    IncompatibleSnapshots,
    ScanConfig,
    ScanError,
    Snapshot,
    diff,
    is_excluded,
    scan,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode(errors='replace')}"
        )
    return proc


def init_repo(root: Path) -> Path:
    """Create a real git repository with a configured identity."""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    git(root, "config", "user.email", "tester@example.com")
    git(root, "config", "user.name", "Tester")
    return root


def write(root: Path, rel, content: str = "") -> Path:
    """Write ``content`` to ``rel``; if ``rel`` is relative, join it to root."""
    p = Path(rel)
    if not p.is_absolute():
        p = root / p
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def set_mtime(p: Path, mtime_ns: int) -> None:
    os.utime(p, ns=(mtime_ns, mtime_ns))


# ---------------------------------------------------------------------------
# ScanConfig / exclude forms
# ---------------------------------------------------------------------------


def test_scan_config_defaults_are_tuples_and_immutable():
    cfg = ScanConfig()
    assert isinstance(cfg.exclude, tuple)
    assert cfg.exclude == DEFAULT_EXCLUDE
    assert cfg.max_hash_bytes == 50_000_000


def test_invalid_exclude_patterns_raise_value_error(tmp_path):
    bad = [
        "a/b",        # '/'-but-no-trailing-slash
        "a/b/",       # directory at depth, not a bare name
        "/",          # empty anchored
        ".",          # bare dot
        "..",         # bare parent
        "",           # empty
    ]
    for pattern in bad:
        with pytest.raises(ValueError):
            scan(tmp_path, ScanConfig(exclude=(pattern,)))


# ---------------------------------------------------------------------------
# Basic change detection, both modes
# ---------------------------------------------------------------------------


def test_git_mode_added_modified_deleted_touched(tmp_path):
    root = init_repo(tmp_path / "repo")
    write(root, "keep.txt", "same")
    write(root, "modify.txt", "v1")
    write(root, "delete.txt", "bye")
    p_touch = write(root, "touch.txt", "content")
    # Put the touched file's mtime far outside the 2 s rehash window so a
    # content-identical rewrite is correctly classified as "unchanged".
    set_mtime(p_touch, 1_000_000_000_000)  # ~2001, far in the past
    git(root, "add", "-A")
    git(root, "commit", "-qm", "initial")

    old = scan(root)
    assert old.mode == "git"
    assert old.head is not None
    assert old.branch is not None

    write(root, "added.txt", "new")
    write(root, "modify.txt", "v2-longer")
    (root / "delete.txt").unlink()
    # Re-touch "touch.txt": same content, same (old) mtime.
    p_touch.write_text("content", encoding="utf-8")
    set_mtime(p_touch, 1_000_000_000_000)

    new = scan(root)
    changes = diff(old, new)
    assert changes.added == ("added.txt",)
    assert changes.modified == ("modify.txt",)
    assert changes.deleted == ("delete.txt",)
    # Same digest -> not reported, even though size/mtime look identical.
    assert "touch.txt" not in changes.modified


def test_walk_mode_added_modified_deleted(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    write(root, "keep.txt", "same")
    write(root, "modify.txt", "v1")
    write(root, "delete.txt", "bye")

    old = scan(root)
    assert old.mode == "walk"
    assert old.head is None and old.branch is None

    write(root, "added.txt", "new")
    write(root, "modify.txt", "v2")
    (root / "delete.txt").unlink()

    new = scan(root)
    changes = diff(old, new)
    assert changes.added == ("added.txt",)
    assert changes.modified == ("modify.txt",)
    assert changes.deleted == ("delete.txt",)


def test_git_mode_ignored_and_untracked_files(tmp_path):
    root = init_repo(tmp_path / "repo")
    write(root, ".gitignore", "*.log\n")
    write(root, "src.py", "print(1)")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")

    # Untracked is included by --others; ignored is excluded.
    write(root, "untracked.txt", "hi")
    write(root, "debug.log", "ignored")

    snap = scan(root)
    assert "src.py" in snap.files
    assert "untracked.txt" in snap.files
    assert "debug.log" not in snap.files


def test_walk_mode_records_untracked_like_files(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    write(root, "a.txt", "a")
    write(root, Path("sub") / "b.txt", "b")
    snap = scan(root)
    assert "a.txt" in snap.files
    assert "sub/b.txt" in snap.files


# ---------------------------------------------------------------------------
# Repository shapes
# ---------------------------------------------------------------------------


def test_repository_without_commits(tmp_path):
    root = init_repo(tmp_path / "repo")
    write(root, "a.txt", "no commit yet")
    snap = scan(root)
    assert snap.mode == "git"
    assert snap.head is None
    assert "a.txt" in snap.files


def test_detached_head(tmp_path):
    root = init_repo(tmp_path / "repo")
    write(root, "a.txt", "x")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "one")
    git(root, "checkout", "-q", "--detach", "HEAD")

    snap = scan(root)
    assert snap.mode == "git"
    assert snap.head is not None
    assert snap.branch is None


def test_root_inside_repository_subdirectory(tmp_path):
    root = init_repo(tmp_path / "repo")
    write(root, "top.txt", "t")
    write(root, Path("src") / "inner" / "a.txt", "a")
    write(root, Path("src") / "inner" / "b.txt", "b")
    write(root, Path("other") / "c.txt", "c")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")

    subroot = root / "src" / "inner"
    snap = scan(subroot)
    assert snap.mode == "git"
    assert set(snap.files) == {"a.txt", "b.txt"}


def test_linked_worktree(tmp_path):
    main = init_repo(tmp_path / "main")
    write(main, "a.txt", "a")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "init")

    wt = tmp_path / "wt"
    wt.mkdir(parents=True)
    git(main, "worktree", "add", "-q", str(wt), "-b", "feature")

    assert (wt / ".git").is_file()  # a worktree uses a .git file, not dir

    snap = scan(wt)
    assert snap.mode == "git"
    assert snap.branch == "feature"
    assert "a.txt" in snap.files

    write(wt, "wtfile.txt", "hello")
    snap2 = scan(wt)
    assert "wtfile.txt" in snap2.files


# ---------------------------------------------------------------------------
# Paths with spaces and non-ASCII
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_git", [True, False])
def test_paths_with_spaces_and_non_ascii(tmp_path, use_git):
    root = tmp_path / "root"
    if use_git:
        root = init_repo(root)
    else:
        root.mkdir()
    write(root, Path("dir with space") / "café.txt", "emoji 🚀")
    write(root, Path("директория") / "файл.txt", "кириллица")

    snap = scan(root)
    assert snap.mode == ("git" if use_git else "walk")
    assert "dir with space/café.txt" in snap.files
    assert "директория/файл.txt" in snap.files

    if use_git:
        git(root, "add", "-A")
        git(root, "commit", "-qm", "unicode")
        snap2 = scan(root)
        assert "dir with space/café.txt" in snap2.files
        assert "директория/файл.txt" in snap2.files


# ---------------------------------------------------------------------------
# Excludes: three forms, pruning, Unity detection
# ---------------------------------------------------------------------------


def test_exclude_three_forms(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, Path("anchored") / "deep" / "x.txt", "x")
    write(root, Path("a") / "skip" / "y.txt", "y")
    write(root, Path("skip") / "z.txt", "z")
    write(root, "notes.tmp", "tmp")
    write(root, "notes.txt", "keep")
    write(root, Path("sub") / "notes.tmp", "tmp2")

    cfg = ScanConfig(exclude=("/anchored/", "skip/", "*.tmp"))
    snap = scan(root, cfg)
    assert set(snap.files) == {"notes.txt"}


def test_exclude_pruning_walk_mode(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    write(root, Path("skip") / "deep" / "hidden.txt", "h")
    write(root, Path("keep") / "visible.txt", "v")

    entered: list[str] = []
    real_walk = os.walk

    def recording_walk(*args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(*args, **kwargs):
            entered.append(Path(dirpath).name)
            yield dirpath, dirnames, filenames

    monkeypatch.setattr("agent_sync.scanner.os.walk", recording_walk)
    snap = scan(root, ScanConfig(exclude=("skip/",)))
    assert "keep/visible.txt" in snap.files
    assert "skip/deep/hidden.txt" not in snap.files
    assert "deep" not in entered  # pruned before entering


def test_exclude_case_insensitive(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, Path("Node_Modules") / "x.txt", "x")
    write(root, Path("A") / "B" / "y.txt", "y")
    write(root, Path("a") / "b" / "z.txt", "z")
    write(root, "README.MD", "fm")

    snap = scan(root, ScanConfig(exclude=("node_modules/", "/a/b/", "*.md")))
    assert "Node_Modules/x.txt" not in snap.files
    assert "A/B/y.txt" not in snap.files
    assert "a/b/z.txt" not in snap.files
    assert "README.MD" not in snap.files


@pytest.mark.parametrize("use_git", [False, True])
def test_unity_detection(tmp_path, use_git):
    root = tmp_path / "root"
    if use_git:
        root = init_repo(root)
    else:
        root.mkdir()
    write(root, Path("ProjectSettings") / "ProjectVersion.txt", "2022.3.0f1")
    write(root, Path("Library") / "generated.bin", "gen")
    write(root, Path("Temp") / "scratch.txt", "tmp")
    write(root, Path("Logs") / "editor.log", "log")
    write(root, Path("UserSettings") / "prefs.txt", "prefs")
    write(root, Path("Assets") / "Scripts" / "Logs" / "Logger.cs", "class L {}")
    write(root, Path("Assets") / "Scripts" / "Temp.cs", "class T {}")

    snap = scan(root)
    files = set(snap.files)
    assert "ProjectSettings/ProjectVersion.txt" in files
    assert "Assets/Scripts/Logs/Logger.cs" in files
    assert "Assets/Scripts/Temp.cs" in files
    assert "Library/generated.bin" not in files
    assert "Temp/scratch.txt" not in files
    assert "Logs/editor.log" not in files
    assert "UserSettings/prefs.txt" not in files


def test_no_unity_detection_without_project_version(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, Path("Temp") / "keep.txt", "k")
    snap = scan(root)
    assert "Temp/keep.txt" in snap.files  # not a Unity project


# ---------------------------------------------------------------------------
# Hash reuse
# ---------------------------------------------------------------------------


def test_hash_reuse_skips_reading(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    p = write(root, "f.txt", "hello world")
    set_mtime(p, 1_000_000_000_000)  # old: outside the 2 s window
    old_scan = scan(root)  # first scan reads (before the monkeypatch below)

    reads: list[str] = []
    real_open = open

    def counting_open(file, mode="r", *a, **k):
        if "b" in mode:
            reads.append(str(file))
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", counting_open)

    snap = scan(root, previous=old_scan)
    # size + mtime unchanged and mtime is old -> the digest is reused and the
    # file is never opened for reading.
    assert reads == []
    assert snap.files["f.txt"].digest == old_scan.files["f.txt"].digest


def test_recent_same_size_edit_with_restored_mtime_detected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    p = write(root, "f.txt", "aaaaaaaaaa")
    old_scan = scan(root)

    # Same-size edit whose mtime lands inside the 2 s resolution window of the
    # previous scan, then restored (rounded) to a value that looks unchanged.
    # The guard must rehash and catch it.
    recent = old_scan.scanned_at_ns - 1_000_000_000  # -1s
    set_mtime(p, recent)
    p.write_text("bbbbbbbbbb", encoding="utf-8")  # same length
    set_mtime(p, recent)   # restore the rounded (looking) mtime

    snap = scan(root, previous=old_scan)
    changes = diff(old_scan, snap)
    assert changes.modified == ("f.txt",)
    assert snap.files["f.txt"].digest != old_scan.files["f.txt"].digest


# ---------------------------------------------------------------------------
# Unreadable files
# ---------------------------------------------------------------------------


def _make_unreadable(monkeypatch, target: Path):
    real_open = open

    def blocked_open(file, mode="r", *a, **k):
        fp = Path(file)
        try:
            same = fp.resolve() == target.resolve()
        except OSError:
            same = False
        if same and "b" in mode:
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", blocked_open)


def test_unreadable_without_previous_state(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    write(root, "good.txt", "ok")
    bad = write(root, "locked.txt", "locked")
    _make_unreadable(monkeypatch, bad)

    snap = scan(root)
    assert "good.txt" in snap.files
    assert "locked.txt" not in snap.files
    assert snap.unreadable == ("locked.txt",)


def test_unreadable_with_previous_state_carried_forward(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    bad = write(root, "locked.txt", "content")
    old = scan(root)

    _make_unreadable(monkeypatch, bad)
    new = scan(root, previous=old)
    assert "locked.txt" in new.files
    assert new.files["locked.txt"].digest == old.files["locked.txt"].digest
    assert new.unreadable == ("locked.txt",)

    changes = diff(old, new)
    assert changes.added == ()
    assert changes.modified == ()
    assert changes.deleted == ()


def test_unreadable_ignored_by_diff(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    write(root, "good.txt", "keep")
    locked = write(root, "locked.txt", "one")

    old = scan(root)
    # The file becomes unreadable; its content may have changed but we cannot
    # know, so it must not surface as a change of any kind.
    _make_unreadable(monkeypatch, locked)
    new = scan(root, previous=old)

    changes = diff(old, new)
    assert "locked.txt" not in changes.modified
    assert "locked.txt" not in changes.deleted
    assert "locked.txt" not in changes.added


# ---------------------------------------------------------------------------
# Large-file digest, JSON round trip, incompatible snapshots
# ---------------------------------------------------------------------------


def test_large_file_digest_is_stat_based(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, "big.bin", "x" * 20)
    cfg = ScanConfig(max_hash_bytes=10)
    snap = scan(root, cfg)
    fs = snap.files["big.bin"]
    assert fs.digest == f"stat:{fs.size}:{fs.mtime_ns}"
    assert not fs.digest.startswith("sha256:")


def test_snapshot_json_round_trip(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, "a.txt", "a")
    write(root, Path("sub") / "b.txt", "b")
    snap = scan(root)

    data = snap.to_dict()
    assert data["mode"] == snap.mode
    assert set(data["files"]) == {"a.txt", "sub/b.txt"}

    restored = Snapshot.from_dict(data)
    assert restored == snap
    assert restored.to_dict() == snap.to_dict()

    import json

    roundtrip = Snapshot.from_dict(json.loads(json.dumps(snap.to_dict())))
    assert roundtrip == snap


def test_incompatible_snapshots(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, "a.txt", "a")
    walk_snap = scan(root, ScanConfig(exclude=("node_modules/",)))
    other_config = scan(root, ScanConfig(exclude=("node_modules/", ".venv/")))

    with pytest.raises(IncompatibleSnapshots):
        diff(walk_snap, other_config)

    repo = init_repo(tmp_path / "repo")
    write(repo, "a.txt", "a")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    git_snap = scan(repo)

    with pytest.raises(IncompatibleSnapshots):
        diff(git_snap, walk_snap)


# ---------------------------------------------------------------------------
# Corrupt repository / no fallback
# ---------------------------------------------------------------------------


def test_corrupt_repository_raises_scan_error(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").write_text(
        "gitdir: " + str(tmp_path / "nowhere" / ".git"), encoding="utf-8"
    )
    write(root, "a.txt", "a")

    with pytest.raises(ScanError):
        scan(root)


def test_git_failure_does_not_fall_back_to_walk(tmp_path, monkeypatch):
    root = init_repo(tmp_path / "repo")
    write(root, "a.txt", "a")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")

    def fail(*args, **kwargs):
        raise ScanError("forced git failure")

    monkeypatch.setattr("agent_sync.scanner._run_git", fail)
    with pytest.raises(ScanError):
        scan(root)


def test_not_a_directory_raises_scan_error(tmp_path):
    with pytest.raises(ScanError):
        scan(tmp_path / "missing")


# ---------------------------------------------------------------------------
# Symlinks are not recorded
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.name == "nt", reason="symlink creation needs privileges on Windows"
)
def test_symlinks_not_recorded(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target = write(root, "target.txt", "real")
    link = root / "link.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks not available")

    snap = scan(root)
    assert "target.txt" in snap.files
    assert "link.txt" not in snap.files


# ---------------------------------------------------------------------------
# TASK-037: root-anchored file excludes (auto-installed Antigravity hooks)
# ---------------------------------------------------------------------------


def test_default_exclude_contains_anchored_agy_hooks():
    assert "/.agents/hooks.json" in DEFAULT_EXCLUDE


@pytest.mark.parametrize("use_git", [False, True])
def test_agy_hooks_excluded_in_both_modes(tmp_path, use_git):
    root = tmp_path / "root"
    if use_git:
        root = init_repo(root)
    else:
        root.mkdir()
    write(root, Path(".agents") / "hooks.json", "{}")
    write(root, Path(".agents") / "other.json", "{}")
    # Anchored at the root only: a nested lookalike stays visible.
    write(root, Path("sub") / ".agents" / "hooks.json", "{}")
    write(root, "keep.txt", "k")

    snap = scan(root)
    assert snap.mode == ("git" if use_git else "walk")
    assert ".agents/hooks.json" not in snap.files
    assert ".agents/other.json" in snap.files
    assert "sub/.agents/hooks.json" in snap.files
    assert "keep.txt" in snap.files


@pytest.mark.parametrize("use_git", [False, True])
def test_auto_installed_hooks_do_not_surface_as_changes(tmp_path, use_git):
    root = tmp_path / "root"
    if use_git:
        root = init_repo(root)
        write(root, "a.txt", "a")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "init")
    else:
        root.mkdir()
        write(root, "a.txt", "a")

    old = scan(root)
    write(root, Path(".agents") / "hooks.json", '{"agent-sync": {}}')
    new = scan(root, previous=old)
    assert diff(old, new) == ChangeSet((), (), ())


def test_anchored_file_pattern_is_case_insensitive_and_exact(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, Path(".AGENTS") / "HOOKS.JSON", "{}")
    write(root, Path(".agents") / "hooks.json.bak", "{}")
    snap = scan(root, ScanConfig(exclude=("/.agents/hooks.json",)))
    # Windows keeps the directory's original casing, so compare lowercased.
    assert {p.lower() for p in snap.files} == {".agents/hooks.json.bak"}


def test_anchored_file_single_segment_matches_root_only(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    write(root, "hooks.json", "{}")
    write(root, Path("sub") / "hooks.json", "{}")
    snap = scan(root, ScanConfig(exclude=("/hooks.json",)))
    assert set(snap.files) == {"sub/hooks.json"}


def test_anchored_file_invalid_forms_raise(tmp_path):
    bad = [
        "//a.json",     # empty first segment
        "/a//b.json",   # empty middle segment
        "/./a.json",    # relative segment
        "/../a.json",   # relative segment
        "/a/./b.json",
        "/a/../b.json",
        "/.",
        "/..",
        "a/b.json",     # not anchored: still rejected (TASK-002 form)
    ]
    for pattern in bad:
        with pytest.raises(ValueError):
            scan(tmp_path, ScanConfig(exclude=(pattern,)))


def test_is_excluded_anchored_agy_hooks(tmp_path):
    assert is_excluded(tmp_path, ".agents/hooks.json")
    assert is_excluded(tmp_path, ".agents\\hooks.json")
    assert is_excluded(tmp_path, ".AGENTS/HOOKS.JSON")
    assert not is_excluded(tmp_path, "sub/.agents/hooks.json")
    assert not is_excluded(tmp_path, ".agents/other.json")
    assert not is_excluded(tmp_path, "")