"""Regression tests from the integration review of TASK-002."""

import os
import subprocess
import sys
from dataclasses import replace

import pytest

from agent_sync import scanner
from agent_sync.scanner import ScanConfig, ScanError, diff, scan

OLD = 1_600_000_000_000_000_000


def put(path, text="x", mtime_ns=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def test_racy_edit_is_found_by_a_much_later_scan(tmp_path):
    # Edited just before the previous scan and again, same size and mtime,
    # just after it. The next scan runs long after both.
    put(tmp_path / "a.txt", "one", OLD)
    first = replace(scan(tmp_path), scanned_at_ns=OLD + 1_000_000)
    put(tmp_path / "a.txt", "two", OLD)
    assert diff(first, scan(tmp_path, previous=first)).modified == ("a.txt",)


def test_previous_with_other_config_is_not_reused(tmp_path):
    put(tmp_path / "a.txt", "content", OLD)
    small = scan(tmp_path, ScanConfig(max_hash_bytes=1))
    assert small.files["a.txt"].digest.startswith("stat:")
    assert scan(tmp_path, previous=small).files["a.txt"].digest.startswith("sha256:")


def test_edit_made_while_locked_is_reported_after_unlock(tmp_path, monkeypatch):
    put(tmp_path / "a.txt", "one", OLD)
    first = scan(tmp_path)
    put(tmp_path / "a.txt", "changed")

    def locked(*args, **kwargs):
        raise PermissionError("locked")

    with monkeypatch.context() as m:
        m.setattr(scanner, "open", locked, raising=False)
        second = scan(tmp_path, previous=first)
    assert second.unreadable == ("a.txt",)
    assert diff(first, second).modified == ()
    assert diff(second, scan(tmp_path, previous=second)).modified == ("a.txt",)


def test_unreadable_directory_is_not_reported_as_deleted(tmp_path, monkeypatch):
    put(tmp_path / "sub" / "deep" / "a.txt", "one")
    first = scan(tmp_path)
    real = os.scandir

    def scandir(path):
        if os.path.basename(os.fspath(path)) == "sub":
            raise PermissionError(13, "denied", os.fspath(path))
        return real(path)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", scandir)
        carried = scan(tmp_path, previous=first)
        fresh = scan(tmp_path)
    for snapshot in (carried, fresh):
        assert diff(first, snapshot) == scanner.ChangeSet((), (), ())
        assert diff(snapshot, scan(tmp_path)) == scanner.ChangeSet((), (), ())


@pytest.mark.parametrize("use_git", [False, True])
def test_directory_patterns_do_not_match_files(tmp_path, use_git):
    if use_git:
        git(tmp_path, "init", "-q")
    put(tmp_path / "src" / "obj")
    put(tmp_path / "build")
    config = ScanConfig(exclude=("obj/", "/build/", ".git/"))
    assert set(scan(tmp_path, config).files) == {"src/obj", "build"}


def test_walk_uses_only_the_configured_excludes(tmp_path):
    put(tmp_path / "a.pyc")
    assert set(scan(tmp_path, ScanConfig(exclude=())).files) == {"a.pyc"}


@pytest.mark.parametrize("pattern", ["//a/", "/a//b/", "a//", "//"])
def test_empty_path_segments_are_rejected(tmp_path, pattern):
    with pytest.raises(ValueError):
        scan(tmp_path, ScanConfig(exclude=(pattern,)))


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
@pytest.mark.parametrize("use_git", [False, True])
def test_junctions_are_not_followed(tmp_path, use_git):
    root = tmp_path / "project"
    put(root / "a.txt")
    put(tmp_path / "outside" / "b.txt")
    if use_git:
        git(root, "init", "-q")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(root / "link"), str(tmp_path / "outside")],
        check=True, capture_output=True,
    )
    assert set(scan(root).files) == {"a.txt"}


@pytest.mark.parametrize("use_git", [False, True])
def test_file_symlinks_are_not_recorded(tmp_path, use_git):
    put(tmp_path / "a.txt")
    if use_git:
        git(tmp_path, "init", "-q")
    try:
        (tmp_path / "link.txt").symlink_to(tmp_path / "a.txt")
    except OSError:
        pytest.skip("symlinks need extra privileges")
    assert set(scan(tmp_path).files) == {"a.txt"}


@pytest.mark.skipif(sys.platform == "win32", reason="tabs are invalid in Windows names")
def test_untracked_name_with_tab(tmp_path):
    git(tmp_path, "init", "-q")
    put(tmp_path / "a\tb.txt")
    assert set(scan(tmp_path).files) == {"a\tb.txt"}


def test_failure_reading_head_raises(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    real = subprocess.run

    def run(args, **kwargs):
        if "ls-files" not in args:
            raise subprocess.TimeoutExpired(args, 30)
        return real(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ScanError):
        scan(tmp_path)
