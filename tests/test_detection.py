"""Change detection (TASK-003, M2b) — real files, git repositories and SQLite.

Covers acceptance criteria 1-11: baselines, claims, one event per edit across
processes, linked worktrees, HEAD/branch moves, locked files, >200 files,
scan configuration, atomicity, v1->v2 migration and hash reuse.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import zlib
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_sync import db, detection, scanner
from agent_sync.core import AgentSync
from agent_sync.errors import AgentSyncError, ValidationError
from agent_sync.paths import database_path
from agent_sync.scanner import ChangeSet, ScanConfig

OLD = 1_600_000_000_000_000_000  # far outside the 2 s racy window
EMPTY = ChangeSet((), (), ())


# ---------------------------------------------------------------------------
# Helpers (kept in this file; conftest.py belongs to the M1 agent)
# ---------------------------------------------------------------------------


def write(root: Path, rel: str, content: str = "x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def age_all(root: Path) -> None:
    """Set every scanned file's mtime far into the past (quiet period)."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "runtime")]
        for name in filenames:
            os.utime(os.path.join(dirpath, name), ns=(OLD, OLD))


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc


def git_available() -> bool:
    import shutil

    return shutil.which("git") is not None


needs_git = pytest.mark.skipif(not git_available(), reason="git is not installed")


def init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "tester@example.com")
    git(root, "config", "user.name", "Tester")
    return root


def commit_all(root: Path, message: str = "commit") -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD").stdout.strip()


def baseline_row(root: Path):
    # database_path maps a linked worktree to the shared main-worktree db (D2).
    conn = sqlite3.connect(str(database_path(root)))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM baselines WHERE worktree = ?",
            (os.path.normcase(str(root.resolve())),),
        ).fetchone()
    finally:
        conn.close()


def stored_snapshot(root: Path) -> dict:
    row = baseline_row(root)
    assert row is not None
    return json.loads(zlib.decompress(row["snapshot"]).decode("utf-8"))


def claims_rows(root: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(database_path(root)))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM claims WHERE worktree = ? ORDER BY path",
            (os.path.normcase(str(root.resolve())),),
        ).fetchall()
    finally:
        conn.close()


def write_config(root: Path, scan_section, bom: bool = False) -> None:
    data = {"schema_version": 1}
    if scan_section is not None:
        data["scan"] = scan_section
    raw = json.dumps(data).encode("utf-8")
    if bom:
        raw = b"\xef\xbb\xbf" + raw
    (root / ".agent-sync" / "config.json").write_bytes(raw)


@contextmanager
def lock_for_read(path: Path, monkeypatch):
    """Make *path* unreadable: a real byte-range lock on Windows, a patched
    ``scanner.open`` elsewhere (advisory POSIX locks do not block reads)."""
    if sys.platform == "win32":
        import msvcrt

        fd = os.open(str(path), os.O_RDONLY | os.O_BINARY)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 10)
            yield
        finally:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 10)
            os.close(fd)
    else:
        import builtins

        real_open = builtins.open

        def denied(file, *args, **kwargs):
            if os.path.normcase(os.fspath(file)) == os.path.normcase(str(path)):
                raise PermissionError(13, "locked", str(path))
            return real_open(file, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(scanner, "open", denied, raising=False)
            yield


def launch(code, args, cwd, env):
    return subprocess.Popen(
        [sys.executable, "-c", code, *[str(a) for a in args]],
        cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )


def collect(procs):
    results = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=180)
        assert proc.returncode == 0, stderr.decode("utf-8", "replace")
        results.append(stdout.decode("utf-8"))
    return results


DETECT_WORKER = """
import json, sys
from pathlib import Path
from agent_sync.core import AgentSync
with AgentSync.open(Path(sys.argv[1])) as sync:
    result = sync.detect_changes()
    print(json.dumps({"status": result.status,
                      "event_id": result.event.event_id if result.event else None}))
"""


# ---------------------------------------------------------------------------
# file_state (the one public scanner addition)
# ---------------------------------------------------------------------------


def test_file_state_hashes_missing_and_unreadable(tmp_path, monkeypatch):
    write(tmp_path, "a.txt", "content")
    state = scanner.file_state(tmp_path, "a.txt", ScanConfig())
    assert state.digest.startswith("sha256:")
    assert state.size == len("content")
    assert scanner.file_state(tmp_path, "missing.txt", ScanConfig()) is None
    big = scanner.file_state(tmp_path, "a.txt", ScanConfig(max_hash_bytes=1))
    assert big.digest.startswith("stat:")

    with lock_for_read(tmp_path / "a.txt", monkeypatch):
        with pytest.raises(OSError):
            scanner.file_state(tmp_path, "a.txt", ScanConfig())


# ---------------------------------------------------------------------------
# Acceptance 1: first run, no change, added/modified/deleted, second run
# ---------------------------------------------------------------------------


class TestBasics:
    def test_first_run_creates_baseline_without_event(self, sync, project_root):
        write(project_root, "a.txt", "one")
        result = sync.detect_changes()
        assert result.status == "baseline_created"
        assert result.event is None
        assert result.changes == EMPTY
        assert sync.status().revision == 0
        row = baseline_row(project_root)
        assert row["version"] == 1
        assert "a.txt" in stored_snapshot(project_root)["files"]

    def test_second_run_unchanged_keeps_version(self, sync, project_root):
        write(project_root, "a.txt", "one")
        sync.detect_changes()
        result = sync.detect_changes()
        assert result.status == "unchanged"
        assert result.event is None
        assert sync.status().revision == 0
        assert baseline_row(project_root)["version"] == 1

    def test_added_modified_deleted_one_event_then_nothing(self, sync, project_root):
        write(project_root, "modify.txt", "v1")
        write(project_root, "delete.txt", "bye")
        write(project_root, "keep.txt", "same")
        sync.detect_changes()

        write(project_root, "added.txt", "new")
        write(project_root, "modify.txt", "v2-longer")
        (project_root / "delete.txt").unlink()
        result = sync.detect_changes()
        assert result.status == "changed"
        assert result.changes == ChangeSet(
            added=("added.txt",), modified=("modify.txt",), deleted=("delete.txt",)
        )
        event = result.event
        assert event.type == "external_change_detected"
        assert event.author.kind == "external"
        assert event.author.session_id is None
        assert event.summary == "3 files changed without a published event"
        assert set(event.changed_files) == {"added.txt", "modify.txt", "delete.txt"}
        details = json.loads(event.details)
        assert details["added"] == 1
        assert details["modified"] == 1
        assert details["deleted"] == 1
        assert details["omitted"] == 0
        assert sync.status().revision == 1

        again = sync.detect_changes()
        assert again.status == "unchanged"
        assert again.event is None
        assert sync.status().revision == 1  # a second run reports nothing

    def test_single_file_summary_is_singular(self, sync, project_root):
        sync.detect_changes()
        write(project_root, "only.txt", "new")
        result = sync.detect_changes()
        assert result.event.summary == "1 file changed without a published event"

    @needs_git
    def test_git_mode_added_modified_deleted(self, tmp_path):
        root = init_repo(tmp_path / "repo")
        write(root, "modify.txt", "v1")
        write(root, "delete.txt", "bye")
        commit_all(root, "initial")
        with AgentSync.init(root):
            pass
        with AgentSync.open(root) as sync:
            assert sync.detect_changes().status == "baseline_created"
            write(root, "added.txt", "new")
            write(root, "modify.txt", "v2-longer")
            (root / "delete.txt").unlink()
            result = sync.detect_changes()
        assert result.status == "changed"
        assert result.changes == ChangeSet(
            added=("added.txt",), modified=("modify.txt",), deleted=("delete.txt",)
        )
        assert stored_snapshot(root)["mode"] == "git"


# ---------------------------------------------------------------------------
# Acceptance 2 and 3: claims
# ---------------------------------------------------------------------------


class TestClaims:
    def test_published_edit_no_event_then_edit_again_does(self, sync, project_root):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        session = sync.register_session("claude")

        write(project_root, "a.txt", "v2")
        result = sync.publish_event(
            {"type": "implementation_changed", "summary": "edited a",
             "changed_files": ["a.txt"]},
            session_id=session.session_id,
        )
        assert result.created
        rows = claims_rows(project_root)
        assert len(rows) == 1
        assert rows[0]["digest"].startswith("sha256:")
        assert rows[0]["event_id"] == result.event.event_id

        detected = sync.detect_changes()
        assert detected.status == "unchanged"
        assert detected.event is None
        assert sync.status().revision == 1  # only the published event
        assert claims_rows(project_root) == []  # processed claim deleted

        write(project_root, "a.txt", "v3")
        detected = sync.detect_changes()
        assert detected.status == "changed"
        assert detected.changes.modified == ("a.txt",)
        assert sync.status().revision == 2

    def test_claimed_deletion_yields_no_event(self, sync, project_root):
        write(project_root, "gone.txt", "bye")
        sync.detect_changes()
        (project_root / "gone.txt").unlink()
        sync.publish_event(
            {"type": "implementation_changed", "summary": "removed gone",
             "changed_files": ["gone.txt"]},
            author_kind="user",
        )
        rows = claims_rows(project_root)
        assert len(rows) == 1 and rows[0]["digest"] is None
        result = sync.detect_changes()
        assert result.status == "unchanged"
        assert result.event is None
        assert claims_rows(project_root) == []

    def test_mix_of_claimed_and_unclaimed(self, sync, project_root):
        write(project_root, "a.txt", "v1")
        write(project_root, "b.txt", "v1")
        sync.detect_changes()
        write(project_root, "a.txt", "v2")
        write(project_root, "b.txt", "v2")
        sync.publish_event(
            {"type": "implementation_changed", "summary": "edited a",
             "changed_files": ["a.txt"]},
            author_kind="user",
        )
        result = sync.detect_changes()
        assert result.status == "changed"
        assert result.changes == ChangeSet((), ("b.txt",), ())
        assert result.event.changed_files == ["b.txt"]
        assert result.event.summary == "1 file changed without a published event"
        assert claims_rows(project_root) == []

    def test_idempotent_retry_claims_nothing(self, sync, project_root):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        event = {"type": "implementation_changed", "summary": "edit",
                 "changed_files": ["a.txt"], "idempotency_key": "k1"}
        first = sync.publish_event(event, author_kind="user")
        digest_v1 = claims_rows(project_root)[0]["digest"]

        write(project_root, "a.txt", "v2")
        retry = sync.publish_event(event, author_kind="user")
        assert retry.created is False
        rows = claims_rows(project_root)
        assert len(rows) == 1 and rows[0]["digest"] == digest_v1  # not re-claimed

        result = sync.detect_changes()
        assert result.status == "changed"  # v2 != claimed v1
        assert result.changes.modified == ("a.txt",)
        assert first.event.event_id != result.event.event_id

    def test_external_and_unknown_authors_never_claim(self, sync, project_root):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        write(project_root, "a.txt", "v2")
        for kind in ("external", "unknown"):
            sync.publish_event(
                {"type": "finding_reported", "summary": f"by {kind}",
                 "changed_files": ["a.txt"]},
                author_kind=kind,
            )
        assert claims_rows(project_root) == []
        result = sync.detect_changes()
        assert result.status == "changed"
        assert result.changes.modified == ("a.txt",)

    def test_claim_replaces_older_claim(self, sync, project_root):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        write(project_root, "a.txt", "v2")
        sync.publish_event(
            {"type": "implementation_changed", "summary": "e1",
             "changed_files": ["a.txt"]}, author_kind="user",
        )
        write(project_root, "a.txt", "v3")
        sync.publish_event(
            {"type": "implementation_changed", "summary": "e2",
             "changed_files": ["a.txt"]}, author_kind="user",
        )
        rows = claims_rows(project_root)
        assert len(rows) == 1
        assert rows[0]["event_id"] == 2
        assert sync.detect_changes().status == "unchanged"

    def test_unreadable_file_is_skipped_when_claiming(
        self, sync, project_root, monkeypatch
    ):
        write(project_root, "a.txt", "v1-long-enough")
        write(project_root, "b.txt", "v1-long-enough")
        age_all(project_root)
        sync.detect_changes()
        write(project_root, "a.txt", "v2-long-enough")
        write(project_root, "b.txt", "v2-long-enough")
        with lock_for_read(project_root / "a.txt", monkeypatch):
            sync.publish_event(
                {"type": "implementation_changed", "summary": "edits",
                 "changed_files": ["a.txt", "b.txt"]},
                author_kind="user",
            )
            rows = claims_rows(project_root)
            assert [r["path"] for r in rows] == [os.path.normcase("b.txt")]
            result = sync.detect_changes()
            assert result.status == "unchanged"  # a unreadable, b claimed
            assert result.unreadable == ("a.txt",)
        result = sync.detect_changes()
        assert result.status == "changed"
        assert result.changes.modified == ("a.txt",)


# ---------------------------------------------------------------------------
# Acceptance 4: several processes, one event; version guard
# ---------------------------------------------------------------------------


class TestConcurrency:
    def test_four_processes_detecting_same_edit_produce_one_event(
        self, project_root, cli_env
    ):
        write(project_root, "a.txt", "v1")
        with AgentSync.open(project_root) as sync:
            sync.detect_changes()
        write(project_root, "a.txt", "v2")
        procs = [
            launch(DETECT_WORKER, [project_root], project_root, cli_env)
            for _ in range(4)
        ]
        results = [json.loads(text) for text in collect(procs)]
        assert sum(r["event_id"] is not None for r in results) == 1
        assert sum(r["status"] == "changed" for r in results) == 1
        with AgentSync.open(project_root) as sync:
            assert sync.status().revision == 1
            events = sync.get_events()
            assert len(events) == 1
            assert events[0].changed_files == ["a.txt"]

    def test_version_conflict_retries_and_produces_one_event(
        self, sync, project_root, monkeypatch
    ):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        write(project_root, "a.txt", "v2")
        real_scan = detection.scan
        bumped = []

        def racing_scan(root, config, previous=None):
            snapshot = real_scan(root, config, previous=previous)
            if not bumped:
                bumped.append(True)
                # A concurrent writer moves the version after our scan.
                sync._conn.execute(
                    "UPDATE baselines SET version = version + 1"
                )
            return snapshot

        monkeypatch.setattr(detection, "scan", racing_scan)
        result = sync.detect_changes()
        assert bumped == [True]  # the conflict really happened
        assert result.status == "changed"
        assert sync.status().revision == 1  # exactly one event

    def test_persistent_conflict_raises_domain_error(
        self, sync, project_root, monkeypatch
    ):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        write(project_root, "a.txt", "v2")
        monkeypatch.setattr(
            detection, "_current_version", lambda conn, worktree: 10**9
        )
        with pytest.raises(AgentSyncError, match="concurrently"):
            sync.detect_changes()
        assert sync.status().revision == 0
        assert baseline_row(project_root)["version"] == 1  # untouched


# ---------------------------------------------------------------------------
# Acceptance 9: atomicity of event + baseline + claim deletion
# ---------------------------------------------------------------------------


def test_failure_between_event_and_baseline_leaves_neither(
    sync, project_root, monkeypatch
):
    write(project_root, "a.txt", "v1")
    write(project_root, "b.txt", "v1")
    sync.detect_changes()
    sync.publish_event(
        {"type": "implementation_changed", "summary": "claim b",
         "changed_files": ["b.txt"]}, author_kind="user",
    )
    write(project_root, "a.txt", "v2")
    write(project_root, "b.txt", "v2")  # claim now stale: both unclaimed
    before = baseline_row(project_root)

    def boom(snapshot):
        raise RuntimeError("disk full between event and baseline")

    monkeypatch.setattr(detection, "_encode_snapshot", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        sync.detect_changes()
    assert sync.status().revision == 1  # only the published event survives
    after = baseline_row(project_root)
    assert after["version"] == before["version"]
    assert after["scanned_at_ns"] == before["scanned_at_ns"]
    assert after["snapshot"] == before["snapshot"]
    assert len(claims_rows(project_root)) == 1  # claim deletion rolled back


# ---------------------------------------------------------------------------
# Acceptance 5: linked worktrees share the database, not baselines/claims
# ---------------------------------------------------------------------------


@needs_git
def test_two_worktrees_keep_separate_baselines_and_claims(tmp_path):
    repo = init_repo(tmp_path / "main repo")
    write(repo, "a.txt", "v1")
    with AgentSync.init(repo):
        pass
    commit_all(repo, "initial")
    wt = tmp_path / "linked worktree"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "feature")
    assert (wt / ".agent-sync" / "config.json").is_file()

    with AgentSync.open(repo) as main_sync, AgentSync.open(wt) as wt_sync:
        assert main_sync.db_path == wt_sync.db_path
        assert main_sync.detect_changes().status == "baseline_created"
        assert wt_sync.detect_changes().status == "baseline_created"

        conn = sqlite3.connect(str(main_sync.db_path))
        try:
            keys = {
                row[0]
                for row in conn.execute("SELECT worktree FROM baselines")
            }
        finally:
            conn.close()
        assert keys == {
            os.path.normcase(str(repo.resolve())),
            os.path.normcase(str(wt.resolve())),
        }

        # The user publishes a.txt in the MAIN worktree; the same relative
        # path edited in the linked worktree is still unclaimed there.
        write(wt, "a.txt", "v2")
        main_sync.publish_event(
            {"type": "implementation_changed", "summary": "main claim",
             "changed_files": ["a.txt"]}, author_kind="user",
        )
        wt_result = wt_sync.detect_changes()
        assert wt_result.status == "changed"
        assert wt_result.changes.modified == ("a.txt",)
        assert main_sync.detect_changes().status == "unchanged"
        # The main-worktree claim was not consumed by the worktree's run.
        main_claims = claims_rows(repo)
        assert len(main_claims) == 1
        assert claims_rows(wt) == []


# ---------------------------------------------------------------------------
# Acceptance 6: HEAD and branch moves
# ---------------------------------------------------------------------------


@needs_git
class TestGitHead:
    def test_branch_switch_gives_one_event_with_head_details(self, tmp_path):
        root = init_repo(tmp_path / "repo")
        write(root, "a.txt", "v1")
        with AgentSync.init(root):
            pass
        head0 = commit_all(root, "initial")
        with AgentSync.open(root) as sync:
            sync.detect_changes()
            git(root, "checkout", "-q", "-b", "feature")
            write(root, "a.txt", "v2")
            head1 = commit_all(root, "switch")
            result = sync.detect_changes()
            assert result.status == "changed"
            assert result.changes.modified == ("a.txt",)
            details = json.loads(result.event.details)
            assert details["old_head"] == head0
            assert details["new_head"] == head1
            assert details["old_branch"] == "main"
            assert details["new_branch"] == "feature"
            assert sync.status().revision == 1
            assert sync.detect_changes().status == "unchanged"

    def test_commit_without_content_changes_gives_no_event(self, tmp_path):
        root = init_repo(tmp_path / "repo")
        write(root, "a.txt", "v1")
        with AgentSync.init(root):
            pass
        commit_all(root, "initial")
        with AgentSync.open(root) as sync:
            sync.detect_changes()
            blob_before = baseline_row(root)["snapshot"]
            git(root, "commit", "-q", "--allow-empty", "-m", "empty")
            head = git(root, "rev-parse", "HEAD").stdout.strip()
            result = sync.detect_changes()
            assert result.status == "unchanged"
            assert result.event is None
            assert sync.status().revision == 0
        # HEAD-only change still updates the baseline (blob rewritten).
        assert stored_snapshot(root)["head"] == head
        assert baseline_row(root)["snapshot"] != blob_before
        assert baseline_row(root)["version"] == 2


# ---------------------------------------------------------------------------
# Acceptance 7: a file edited while locked is reported after unlock
# ---------------------------------------------------------------------------


def test_edit_while_locked_reported_after_unlock(sync, project_root, monkeypatch):
    write(project_root, "a.txt", "v1-long-enough")
    age_all(project_root)
    sync.detect_changes()
    write(project_root, "a.txt", "v2-long-enough")
    with lock_for_read(project_root / "a.txt", monkeypatch):
        result = sync.detect_changes()
        assert result.status == "unchanged"
        assert result.event is None
        assert result.unreadable == ("a.txt",)
        assert sync.status().revision == 0
    result = sync.detect_changes()
    assert result.status == "changed"
    assert result.changes.modified == ("a.txt",)
    assert result.unreadable == ()
    assert sync.status().revision == 1


# ---------------------------------------------------------------------------
# Acceptance 8: >200 files, scan configuration
# ---------------------------------------------------------------------------


def test_more_than_200_files_truncates_list_and_counts_omitted(sync, project_root):
    sync.detect_changes()
    for i in range(250):
        write(project_root, f"f{i:03d}.txt", str(i))
    result = sync.detect_changes()
    assert result.status == "changed"
    assert len(result.changes.added) == 250
    event = result.event
    assert event.summary == "250 files changed without a published event"
    assert event.changed_files == [f"f{i:03d}.txt" for i in range(200)]
    details = json.loads(event.details)
    assert details == {"added": 250, "modified": 0, "deleted": 0, "omitted": 50}
    assert sync.detect_changes().status == "unchanged"


class TestScanConfig:
    def test_exclude_adds_to_defaults(self, sync, project_root):
        write_config(project_root, {"exclude": ["generated/"]})
        write(project_root, "keep.txt", "v1")
        write(project_root, "generated/inner.txt", "gen")
        write(project_root, "node_modules/dep.txt", "dep")
        sync.detect_changes()
        files = stored_snapshot(project_root)["files"]
        assert "keep.txt" in files
        assert "generated/inner.txt" not in files  # configured exclude
        assert "node_modules/dep.txt" not in files  # default still applies
        write(project_root, "generated/inner.txt", "changed")
        write(project_root, "node_modules/dep.txt", "changed")
        assert sync.detect_changes().status == "unchanged"
        write(project_root, "keep.txt", "v2")
        result = sync.detect_changes()
        assert result.changes.modified == ("keep.txt",)

    def test_max_hash_bytes_from_config(self, sync, project_root):
        write_config(project_root, {"max_hash_bytes": 1})
        write(project_root, "a.txt", "content")
        sync.detect_changes()
        digest = stored_snapshot(project_root)["files"]["a.txt"]["digest"]
        assert digest.startswith("stat:")

    def test_changed_config_rebaselines_without_event(self, sync, project_root):
        write(project_root, "a.txt", "v1")
        sync.detect_changes()
        write_config(project_root, {"exclude": ["extra/"]})
        write(project_root, "a.txt", "v2")  # would be a change under old config
        result = sync.detect_changes()
        assert result.status == "rebaselined"
        assert result.event is None
        assert sync.status().revision == 0
        # The new baseline uses the new config; later edits are detected.
        write(project_root, "a.txt", "v3")
        result = sync.detect_changes()
        assert result.status == "changed"
        assert result.changes.modified == ("a.txt",)

    def test_bom_config_is_tolerated(self, sync, project_root):
        write_config(project_root, {"exclude": ["generated/"]}, bom=True)
        write(project_root, "generated/x.txt", "gen")
        sync.detect_changes()
        assert "generated/x.txt" not in stored_snapshot(project_root)["files"]

    @pytest.mark.parametrize(
        "section,field",
        [
            ({"exclude": "nope"}, "scan.exclude"),
            ({"exclude": [1]}, "scan.exclude"),
            ({"exclude": ["a/b"]}, "scan.exclude"),
            ({"exclude": [""]}, "scan.exclude"),
            ({"max_hash_bytes": "big"}, "scan.max_hash_bytes"),
            ({"max_hash_bytes": -1}, "scan.max_hash_bytes"),
            ({"max_hash_bytes": True}, "scan.max_hash_bytes"),
            ({"bogus": 1}, "scan.bogus"),
            ([], "scan"),
        ],
    )
    def test_invalid_config_names_the_field(self, sync, project_root, section, field):
        write_config(project_root, section)
        with pytest.raises(ValidationError) as excinfo:
            sync.detect_changes()
        assert excinfo.value.field == field
        assert field in str(excinfo.value)

    def test_invalid_config_cli_exit_1(self, project_root, run_cli):
        write_config(project_root, {"max_hash_bytes": "big"})
        proc = run_cli(["detect"], project_root)
        assert proc.returncode == 1
        text = proc.stderr.decode("utf-8", "replace")
        assert "scan.max_hash_bytes" in text
        assert len(text.strip().splitlines()) == 1
        assert "Traceback" not in text


# ---------------------------------------------------------------------------
# Acceptance 11: a quiet unchanged run opens no project file for hashing
# ---------------------------------------------------------------------------


def test_unchanged_second_run_opens_no_file_for_hashing(
    sync, project_root, monkeypatch
):
    write(project_root, "a.txt", "one")
    write(project_root, "sub/deep/b.txt", "two")
    age_all(project_root)
    sync.detect_changes()
    blob_before = baseline_row(project_root)["snapshot"]

    def no_open(*args, **kwargs):
        raise AssertionError(f"opened a file for hashing: {args!r}")

    monkeypatch.setattr(scanner, "open", no_open, raising=False)
    result = sync.detect_changes()
    assert result.status == "unchanged"
    row = baseline_row(project_root)
    assert row["version"] == 1
    assert row["snapshot"] == blob_before  # blob kept; only scanned_at_ns moved
    assert row["scanned_at_ns"] > OLD


# ---------------------------------------------------------------------------
# Acceptance 10: a version 1 database upgrades without loss
# ---------------------------------------------------------------------------


def test_v1_database_with_events_upgrades_without_loss(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    monkeypatch.setattr(db, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:1])
    with AgentSync.init(root) as sync:
        sync.register_session("old-agent", session_id="s1")
        sync.publish_event({"type": "finding_reported", "summary": "v1 event"})
        # TASK-004/D19: publish now rejects decision_*; use a non-reserved type.
        sync.publish_event(
            {"type": "task_started", "summary": "another"},
            author_kind="user",
        )
    conn = sqlite3.connect(str(root / ".agent-sync" / "runtime" / "state.db"))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    conn.close()

    monkeypatch.undo()
    with AgentSync.open(root) as sync:
        # TASK-004: schema version is now 3 (knowledge revisions).
        assert sync._conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert [e.summary for e in sync.get_events()] == ["v1 event", "another"]
        assert sync.get_session("s1").agent == "old-agent"
        assert sync.status().revision == 2
        write(root, "a.txt", "new")
        assert sync.detect_changes().status == "baseline_created"


# ---------------------------------------------------------------------------
# CLI: agent-sync detect [--json]; ScanError exits 1; status/sync do not scan
# ---------------------------------------------------------------------------


class TestCli:
    def test_detect_json_and_human(self, project_root, run_cli):
        proc = run_cli(["detect", "--json"], project_root)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert data["status"] == "baseline_created"
        assert data["event"] is None
        assert data["changes"] == {"added": [], "modified": [], "deleted": []}
        assert data["unreadable"] == []

        write(project_root, "a.txt", "new")
        proc = run_cli(["detect", "--json"], project_root)
        data = json.loads(proc.stdout.decode("utf-8"))
        assert data["status"] == "changed"
        assert data["event"]["type"] == "external_change_detected"
        assert data["event"]["author"]["kind"] == "external"
        assert data["changes"]["added"] == ["a.txt"]

        proc = run_cli(["detect"], project_root)
        assert proc.returncode == 0
        assert b"status: unchanged" in proc.stdout

        write(project_root, "b.txt", "new")
        proc = run_cli(["detect"], project_root)
        assert b"status: changed" in proc.stdout
        assert b"external_change_detected" in proc.stdout

    def test_detect_scan_error_exit_1(self, tmp_path, run_cli):
        root = tmp_path / "proj"
        with AgentSync.init(root):
            pass
        (root / ".git").mkdir()
        (root / ".git" / "HEAD").write_text("garbage", encoding="utf-8")
        proc = run_cli(["detect"], root)
        assert proc.returncode == 1
        text = proc.stderr.decode("utf-8", "replace")
        assert text.startswith("error: ")
        assert len(text.strip().splitlines()) == 1
        assert "Traceback" not in text

    def test_status_and_sync_do_not_scan(self, project_root, run_cli):
        write(project_root, "a.txt", "unpublished")
        assert run_cli(["status", "--json"], project_root).returncode == 0
        assert run_cli(
            ["session", "start", "--agent", "a", "--id", "s1", "--json"],
            project_root,
        ).returncode == 0
        assert run_cli(["sync", "--session", "s1", "--json"], project_root).returncode == 0
        assert run_cli(["changes", "--since", "0", "--json"], project_root).returncode == 0
        conn = sqlite3.connect(
            str(project_root / ".agent-sync" / "runtime" / "state.db")
        )
        try:
            assert conn.execute("SELECT COUNT(*) FROM baselines").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        finally:
            conn.close()
