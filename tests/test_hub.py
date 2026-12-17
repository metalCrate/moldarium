"""HUB-001: the read-only hub — snapshot, registry, dedupe, labels, safety.

Milestone tests from PLAN-002 (U1), bounded to the HUB-001 release:
sessions, task-completion reports and recent activity.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_sync import cli, completion, db, hub, locks
from agent_sync.core import AgentSync
from agent_sync.errors import (
    AgentSyncError,
    DatabaseError,
    NotInitializedError,
    ValidationError,
)

from conftest import git_available, run_git


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Never touch the real user home or ambient AgentSync environment."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in (
        "AGENT_SYNC_DB", "AGENT_SYNC_SESSION",
        completion.ID_ENV, completion.TASK_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture
def unicode_root(tmp_path):
    root = tmp_path / "pröject spëce"
    with AgentSync.init(root):
        pass
    return root


def _runtime_state(root: Path) -> dict:
    """Everything the read-only guarantee must not change."""
    runtime = root / ".agent-sync" / "runtime"
    db_path = runtime / "state.db"
    files = {p.name for p in runtime.iterdir()} if runtime.is_dir() else set()
    state = {
        "files": files,
        "size": db_path.stat().st_size if db_path.is_file() else None,
        "mtime": db_path.stat().st_mtime_ns if db_path.is_file() else None,
        "user_version": None,
    }
    if db_path.is_file():
        conn = db.connect_readonly(db_path)
        try:
            state["user_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    return state


def _make_config(root: Path) -> None:
    (root / ".agent-sync").mkdir(parents=True, exist_ok=True)
    (root / ".agent-sync" / "config.json").write_text(
        '{"schema_version": 1}\n', encoding="utf-8"
    )


def _aged_session(sync, session_id: str, started_at: str) -> None:
    """Test setup write: age a session row (no trigger on sessions)."""
    sync._conn.execute(
        "UPDATE sessions SET started_at = ? WHERE session_id = ?",
        (started_at, session_id),
    )


# ---------------------------------------------------------------------------
# Read-only guarantee (PLAN-002 C1, 7.1; acceptance 1)
# ---------------------------------------------------------------------------


def test_snapshot_leaves_database_untouched(sync, project_root):
    sync.register_session("claude-code", session_id="s1")
    sync.publish_event(
        {"type": "finding_reported", "summary": "before"}, session_id="s1"
    )
    sync.close()  # checkpoint: -wal/-shm gone, only state.db remains
    before = _runtime_state(project_root)
    assert before["files"] == {"state.db"}

    document = hub.snapshot([project_root])
    assert document["projects"][0]["db_status"] == "ok"
    assert document["projects"][0]["revision"] == 1

    after = _runtime_state(project_root)
    assert after["user_version"] == before["user_version"] == db.SCHEMA_VERSION
    assert after["size"] == before["size"]
    assert after["mtime"] == before["mtime"]
    # SQLite WAL readers may create empty sidecar files; nothing else.
    assert after["files"] - before["files"] <= {"state.db-shm", "state.db-wal"}


def test_missing_database_creates_nothing(tmp_path):
    root = tmp_path / "config only"
    _make_config(root)
    before = {p.name for p in root.rglob("*")}
    document = hub.snapshot([root])
    project = document["projects"][0]
    assert project["db_status"] == "missing"
    assert "init" in project["error"]
    assert project["sessions"] == [] and project["activity"] == []
    assert {p.name for p in root.rglob("*")} == before
    assert not (root / ".agent-sync" / "runtime").exists()


def test_older_database_reports_needs_migration_without_writing(tmp_path):
    root = tmp_path / "old"
    runtime = root / ".agent-sync" / "runtime"
    runtime.mkdir(parents=True)
    conn = sqlite3.connect(runtime / "state.db")
    conn.execute("PRAGMA user_version = 1")
    conn.close()
    before = _runtime_state(root)
    project = hub.snapshot([root])["projects"][0]
    assert project["db_status"] == "needs_migration"
    assert "never migrates" in project["error"]
    assert project["sessions"] == []
    after = _runtime_state(root)
    assert after["user_version"] == 1
    assert after["mtime"] == before["mtime"]


def test_newer_database_unsupported_and_untouched(tmp_path):
    root = tmp_path / "new"
    runtime = root / ".agent-sync" / "runtime"
    runtime.mkdir(parents=True)
    conn = sqlite3.connect(runtime / "state.db")
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.close()
    before = _runtime_state(root)
    project = hub.snapshot([root])["projects"][0]
    assert project["db_status"] == "newer"
    assert project["sessions"] == []
    after = _runtime_state(root)
    assert after["user_version"] == db.SCHEMA_VERSION + 1
    assert after["mtime"] == before["mtime"]


def test_connect_readonly_refuses_missing_and_writes(tmp_path, project_root):
    missing = tmp_path / "absent" / "state.db"
    with pytest.raises(DatabaseError):
        db.connect_readonly(missing)
    assert not (tmp_path / "absent").exists()

    conn = db.connect_readonly(project_root / ".agent-sync" / "runtime" / "state.db")
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute(
                "INSERT INTO sessions (session_id, agent, cursor, started_at) "
                "VALUES ('x', 'a', 0, '2026-01-01T00:00:00Z')"
            )
    finally:
        conn.close()


def test_no_write_api_is_ever_called(sync, project_root, monkeypatch):
    sync.register_session("claude-code", session_id="s1")
    sync.publish_event(
        {"type": "finding_reported", "summary": "x"}, session_id="s1"
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("the hub must not call a write API")

    for name in (
        "detect_changes", "publish_unpublished_edits", "acknowledge",
        "export_knowledge", "register_session", "end_session",
        "publish_event", "put_knowledge", "track_edit", "mark_notified",
        "import_knowledge",
    ):
        monkeypatch.setattr(AgentSync, name, forbidden)
    for name in ("connect", "migrate", "open_database"):
        monkeypatch.setattr(db, name, forbidden)

    document = hub.snapshot([project_root])
    assert document["projects"][0]["db_status"] == "ok"
    assert hub.render_text(document)


# ---------------------------------------------------------------------------
# Sessions: states, counts, staleness (PLAN-002 6; acceptance 2)
# ---------------------------------------------------------------------------


def test_session_states_counts_and_cursor(sync, project_root):
    sync.register_session("claude-code", session_id="s1", model="qwen4-max")
    sync.register_session("claude-code", session_id="s2")
    sync.publish_event(
        {"type": "implementation_changed", "summary": "mine"}, session_id="s1"
    )
    sync.publish_event(
        {"type": "finding_reported", "summary": "user note"}, author_kind="user"
    )
    sync.track_edit(
        "s1", worktree=os.path.normcase(str(project_root)),
        path="a.py", display_path="a.py", digest="d",
    )
    sync.mark_notified("s1", 1)
    sync.end_session("s2")

    sessions = {
        s["session_id"]: s for s in hub.snapshot([project_root])["projects"][0]["sessions"]
    }
    s1, s2 = sessions["s1"], sessions["s2"]
    assert s1["state"] == "active_unconfirmed"
    assert s1["unseen"] == 1  # the user event; its own event does not count
    assert s1["edit_count"] == 1
    assert s1["cursor"] == 0 and s1["notified"] == 1
    assert s1["model"] == "qwen4-max"
    assert s1["agent_label"] == "claude-code"
    assert s2["state"] == "ended" and s2["ended_at"] is not None
    assert s1["last_activity"] >= s1["started_at"]

    sync.acknowledge("s1", 2)
    s1 = hub.snapshot([project_root])["projects"][0]["sessions"][0]
    assert s1["unseen"] == 0 and s1["cursor"] == 2


def test_staleness_uses_activity_not_hooks_log(sync, project_root):
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    sync.register_session("claude-code", session_id="stale")
    sync.register_session("claude-code", session_id="fresh")
    sync.register_session("claude-code", session_id="edited")
    _aged_session(sync, "stale", "2026-01-01T08:00:00Z")  # 4h before now
    _aged_session(sync, "fresh", "2026-01-01T11:00:00Z")  # 1h before now
    _aged_session(sync, "edited", "2026-01-01T08:00:00Z")
    sync.track_edit(
        "edited", worktree=os.path.normcase(str(project_root)),
        path="a.py", display_path="a.py", digest="d",
    )
    sync._conn.execute(
        "UPDATE edits SET updated_at = '2026-01-01T11:30:00Z' "
        "WHERE session_id = 'edited'"
    )
    sessions = {
        s["session_id"]: s
        for s in hub.snapshot([project_root], now=now)["projects"][0]["sessions"]
    }
    assert sessions["stale"]["state"] == "stale_candidate"
    assert sessions["fresh"]["state"] == "active_unconfirmed"
    # A recent tracked edit counts as activity even with an old start.
    assert sessions["edited"]["state"] == "active_unconfirmed"
    assert sessions["edited"]["last_activity"] == "2026-01-01T11:30:00Z"
    text = hub.render_text(hub.snapshot([project_root], now=now))
    assert "stale?" in text and "liveness unconfirmed" in text


def test_worktrees_touched_maps_known_roots(sync, project_root, tmp_path):
    sync.register_session("claude-code", session_id="s1")
    sync.track_edit(
        "s1", worktree=os.path.normcase(str(project_root)),
        path="a.py", display_path="a.py", digest="d",
    )
    sync.track_edit(
        "s1", worktree=os.path.normcase(str(tmp_path / "elsewhere")),
        path="b.py", display_path="b.py", digest="d",
    )
    session = hub.snapshot([project_root])["projects"][0]["sessions"][0]
    assert str(project_root) in session["worktrees_touched"]
    assert "unknown worktree" in session["worktrees_touched"]
    # C8: the opaque normcased key itself is never shown as a path.
    assert os.path.normcase(str(tmp_path / "elsewhere")) not in session["worktrees_touched"]


# ---------------------------------------------------------------------------
# Delegations and reports (PLAN-002 C2, 3.5; acceptance 2, 3)
# ---------------------------------------------------------------------------


def test_delegation_lock_states_and_size_zero_guard(sync, project_root):
    delegations = project_root / ".agent-sync" / "runtime" / "delegations"
    delegations.mkdir(parents=True)
    # Zero-length file: not started, even though try_lock would fail on it.
    (delegations / "aaaaaaaaaaaa.lock").write_bytes(b"")
    # Non-hex / foreign files are ignored.
    (delegations / "not-a-delegation.lock").write_bytes(b"started")
    (delegations / "zzzzzzzzzzzz.lock").write_bytes(b"started")

    running_id = completion.new_id()
    with completion.running(project_root, running_id):
        document = hub.snapshot([project_root])
        states = {d["id"]: d["state"] for d in document["projects"][0]["delegations"]}
        assert states["aaaaaaaaaaaa"] == "not_started"
        assert states[running_id] == "started_lock_held"
        assert "not-a-delegation" not in states and "zzzzzzzzzzzz" not in states
        text = hub.render_text(document)
        assert "may be queued" in text
        assert "no report yet" in text

    document = hub.snapshot([project_root])
    states = {d["id"]: d["state"] for d in document["projects"][0]["delegations"]}
    assert states[running_id] == "ended"
    # The probe released its lock: running can re-acquire immediately.
    with completion.running(project_root, running_id):
        pass


def test_queued_delegation_is_not_labelled_running(sync, project_root, tmp_path):
    """C2: the delegation lock is held while waiting for a provider slot."""
    release = threading.Event()
    held = threading.Event()

    def hold_slot():
        with locks.slot(tmp_path / "slots", 1, lambda: None):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold_slot, daemon=True)
    thread.start()
    assert held.wait(5)
    try:
        did = completion.new_id()
        with completion.running(project_root, did):
            # No session row exists yet: queued behind the slot.
            document = hub.snapshot([project_root])
            delegation = document["projects"][0]["delegations"][0]
            assert delegation["state"] == "started_lock_held"
            assert document["projects"][0]["sessions"] == []
            label = hub.DELEGATION_STATE_LABELS[delegation["state"]]
            assert "may be queued" in label and "running" not in label
    finally:
        release.set()
        thread.join(10)


def test_report_join_and_verification_tiers(sync, project_root, monkeypatch):
    did = completion.new_id()
    monkeypatch.setenv(completion.ID_ENV, did)
    monkeypatch.setenv(completion.TASK_ENV, "Docs/Tasks/T 1.md")
    with completion.running(project_root, did):
        completion.finish(sync, "All done ✓", None)
    project = hub.snapshot([project_root])["projects"][0]
    delegation = project["delegations"][0]
    assert delegation["id"] == did
    assert delegation["state"] == "ended"
    assert delegation["task"] == "Docs/Tasks/T 1.md"
    assert delegation["report"]["summary"] == "All done ✓"
    assert delegation["report"]["verification"] is None
    text = hub.render_text(hub.snapshot([project_root]))
    assert "none reported" in text and "claim, not proof" in text

    # A self-reported verification claim is a different tier.
    other = "abcdef012345"
    sync.publish_event({
        "type": "task_completed",
        "summary": "verified claim",
        "references": [f"delegation:{other}"],
        "verification": {
            "status": "verified", "tests_passed": 5, "tests_failed": 0,
            "tests_not_run": ["slow suite"],
        },
    }, author_kind="user")
    failed = "fedcba987654"
    sync.publish_event({
        "type": "task_completed",
        "summary": "failed claim",
        "references": [f"delegation:{failed}"],
        "verification": {"status": "failed", "tests_failed": 2},
    }, author_kind="user")
    document = hub.snapshot([project_root])
    entries = {d["id"]: d for d in document["projects"][0]["delegations"]}
    # No lock file for these IDs: state unknown, report still joined.
    assert entries[other]["state"] == "unknown"
    assert entries[other]["report"]["verification"]["status"] == "verified"
    text = hub.render_text(document)
    assert "verified (self-reported claim)" in text
    assert "5 passed" in text and "slow suite" in text
    assert "FAILED (self-reported)" in text and "2 failed" in text


def test_multiple_reports_latest_shown(sync, project_root):
    did = "0123456789ab"
    for summary in ("first", "second"):
        sync.publish_event({
            "type": "task_completed", "summary": summary,
            "references": [f"delegation:{did}"],
        }, author_kind="user")
    delegation = hub.snapshot([project_root])["projects"][0]["delegations"][0]
    assert delegation["report_count"] == 2
    assert delegation["report"]["summary"] == "second"
    assert "latest shown" in hub.render_text(hub.snapshot([project_root]))


def test_blocked_report_outcome_is_distinct(sync, project_root, monkeypatch):
    did = completion.new_id()
    monkeypatch.setenv(completion.ID_ENV, did)
    monkeypatch.setenv(completion.TASK_ENV, "Docs/Tasks/T 1.md")
    with completion.running(project_root, did):
        completion.finish(sync, "blocked: no decision yet", None, blocked=True)
    delegation = hub.snapshot([project_root])["projects"][0]["delegations"][0]
    assert delegation["outcome"] == "blocked"
    # The marker is never mistaken for the task path.
    assert delegation["task"] == "Docs/Tasks/T 1.md"
    assert delegation["report"]["references"] == [
        "Docs/Tasks/T 1.md", f"delegation:{did}", "outcome:blocked",
    ]
    assert delegation["report"]["verification"] is None
    text = hub.render_text(hub.snapshot([project_root]))
    assert "outcome: blocked" in text and "could not" in text
    # The latest report decides: a normal retry is completed, not blocked.
    completion.finish(sync, "done", None)
    delegation = hub.snapshot([project_root])["projects"][0]["delegations"][0]
    assert delegation["outcome"] == "completed"
    assert delegation["report_count"] == 2
    assert "outcome: blocked" not in hub.render_text(hub.snapshot([project_root]))


def test_terminal_snapshot_unchanged_by_title_and_progress_events(sync, project_root):
    """TASK-053: title/milestone/live_progress are web-row extras only; the
    legacy terminal JSON contract and text view keep their exact shape."""
    did = completion.new_id()
    sync.publish_event({
        "type": "task_started",
        "summary": "started",
        "references": [f"delegation:{did}", "title:Some title"],
        "priority": "low",
    }, author_kind="user")
    sync.publish_event({
        "type": "message_sent",
        "summary": "milestone claim",
        "references": [f"delegation:{did}", "kind:progress", "phase:testing"],
        "priority": "low",
    }, author_kind="user")
    with completion.running(project_root, did):
        document = hub.snapshot([project_root])
    delegation = document["projects"][0]["delegations"][0]
    assert set(delegation) == {
        "id", "state", "task", "report", "report_count", "outcome",
    }
    text = hub.render_text(document)
    assert "Some title" not in text
    # The milestone event is ordinary activity; the delegation rows themselves
    # gain no title/milestone/live-progress lines in the legacy text view.
    delegations_section = text.split("Activity (latest")[0]
    assert "milestone claim" not in delegations_section


def test_web_lock_discovery_eviction_past_capacity(tmp_path, monkeypatch):
    """L6: past the cache cap, released history is evicted first (oldest
    insertion first) while observed live locks are retained, and the cache
    stays bounded."""
    from types import SimpleNamespace

    capacity = hub.WEB_LOCK_PROBE_LIMIT * 4
    total = capacity + 100
    live_start = total - 20
    directory = tmp_path / "delegations"
    directory.mkdir()
    names = [f"{i:012x}.lock" for i in range(total)]
    for name in names:
        (directory / name).write_bytes(b"started")

    class Scan:
        """A deterministic scandir: names in creation order, restartable."""

        def __init__(self):
            self._entries = iter(names)

        def __iter__(self):
            return self

        def __next__(self):
            return SimpleNamespace(name=next(self._entries))

        def close(self):
            pass

    monkeypatch.setattr(hub.os, "scandir", lambda path: Scan())
    monkeypatch.setattr(
        hub,
        "_lock_state",
        lambda path: (
            "started_lock_held"
            if int(path.stem, 16) >= live_start
            else "ended"
        ),
    )

    discovery = hub._WebLockDiscovery()
    seen: set[str] = set()
    live = {f"{i:012x}" for i in range(live_start, total)}
    try:
        for _ in range(50):
            states = discovery.refresh(directory, {})
            assert len(states) <= capacity
            seen.update(states)
            if live <= set(states) and len(seen) > capacity:
                break
        else:
            pytest.fail("eviction or live-lock discovery never completed")
    finally:
        discovery.close()

    # Eviction ran: more observations were retained at some point than fit.
    assert len(states) == capacity
    assert len(seen) > capacity
    dropped = seen - set(states)
    assert dropped
    # Evicted states are released lock history, never a live lock, and the
    # live locks survive every eviction.
    assert all(int(did, 16) < live_start for did in dropped)
    assert live <= set(states)


# ---------------------------------------------------------------------------
# Completion evidence (TASK-008): handoff in text, JSON contract unchanged
# ---------------------------------------------------------------------------


def test_report_handoff_in_text_json_shape_unchanged(sync, project_root, monkeypatch):
    did = completion.new_id()
    monkeypatch.setenv(completion.ID_ENV, did)
    monkeypatch.setenv(completion.TASK_ENV, "Docs/Tasks/T 1.md")
    task = project_root / "Docs/Tasks/T 1.md"
    task.parent.mkdir(parents=True)
    task.write_text(
        "Expected handoff: Docs/Handoffs/H 1.md\n", encoding="utf-8"
    )
    handoff = project_root / "Docs/Handoffs/H 1.md"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("# Handoff\n", encoding="utf-8")
    with completion.running(project_root, did):
        completion.finish(sync, "done ✓", None)  # declaration, no explicit flag
    document = hub.snapshot([project_root])
    delegation = document["projects"][0]["delegations"][0]
    # Existing JSON contract: same keys; the handoff travels in references.
    assert set(delegation) == {
        "id", "state", "task", "report", "report_count", "outcome",
    }
    assert delegation["outcome"] == "completed"
    assert delegation["task"] == "Docs/Tasks/T 1.md"
    assert delegation["report"]["references"] == [
        "Docs/Tasks/T 1.md", "handoff:Docs/Handoffs/H 1.md", f"delegation:{did}"
    ]
    text = hub.render_text(document)
    assert "handoff: Docs/Handoffs/H 1.md" in text


def test_handoff_reference_without_task_and_legacy(sync, project_root):
    did = "0123456789ab"
    sync.publish_event({
        "type": "task_completed", "summary": "handoff only",
        "references": ["handoff:Docs/Handoffs/H.md", f"delegation:{did}"],
    }, author_kind="user")
    other = "abcdef012345"
    sync.publish_event({
        "type": "task_completed", "summary": "legacy",
        "references": ["Docs/Tasks/T.md", f"delegation:{other}"],
    }, author_kind="user")
    document = hub.snapshot([project_root])
    entries = {d["id"]: d for d in document["projects"][0]["delegations"]}
    # A handoff reference is never mistaken for the task path.
    assert entries[did]["task"] is None
    assert entries[other]["task"] == "Docs/Tasks/T.md"
    text = hub.render_text(document)
    assert "handoff: Docs/Handoffs/H.md" in text
    assert text.count("handoff:") == 1  # the legacy report has no handoff line


def test_handoff_reference_is_terminal_safe(sync, project_root):
    did = "0123456789ab"
    sync.publish_event({
        "type": "task_completed", "summary": "x",
        "references": ["handoff:Docs/\x1b[31mH.md", f"delegation:{did}"],
    }, author_kind="user")
    document = hub.snapshot([project_root])
    assert "\x1b" not in json.dumps(document, ensure_ascii=False)
    text = hub.render_text(document)
    assert "\x1b" not in text
    assert "handoff: Docs/ [31mH.md" in text  # control char became a space


# ---------------------------------------------------------------------------
# Activity: the LATEST N (PLAN-002 C6 regression; acceptance 4)
# ---------------------------------------------------------------------------


def test_activity_shows_latest_not_oldest(sync, project_root):
    for i in range(15):
        sync.publish_event(
            {"type": "finding_reported", "summary": f"event {i}"},
            author_kind="user",
        )
    project = hub.snapshot([project_root], activity_limit=5)["projects"][0]
    ids = [e["event_id"] for e in project["activity"]]
    assert ids == [15, 14, 13, 12, 11]  # newest first
    assert project["revision"] == 15
    default = hub.snapshot([project_root])["projects"][0]
    assert len(default["activity"]) == hub.ACTIVITY_LIMIT == 10
    assert default["activity"][0]["event_id"] == 15


def test_core_read_methods(sync, project_root):
    assert sync.schema_version() == db.SCHEMA_VERSION
    assert sync.revision() == 0
    sync.publish_event(
        {"type": "finding_reported", "summary": "x"}, author_kind="user"
    )
    assert sync.revision() == 1
    assert [e.event_id for e in sync.latest_events(1)] == [1]
    assert sync.events_of_type("task_completed") == []
    with pytest.raises(ValidationError):
        sync.latest_events(0)
    with pytest.raises(ValidationError):
        sync.events_of_type("not_a_type")


# ---------------------------------------------------------------------------
# Sanitization and platform (PLAN-002 C5, D12; acceptance 5, 7)
# ---------------------------------------------------------------------------


def test_agent_text_is_terminal_safe(sync, project_root):
    sync.register_session("bad\x1b[31mlabel", session_id="s1")
    sync.publish_event({
        "type": "finding_reported",
        "summary": "\x1b[31mRED\x1b[0m <script>alert(1)</script> Fertig ✓",
        "details": "x" * 5000 + "\x00\x1b[2J",
    }, session_id="s1")
    document = hub.snapshot([project_root])
    serialized = json.dumps(document, ensure_ascii=False)
    assert "\x1b" not in serialized and "\\u001b" not in serialized
    assert "\x00" not in serialized and "\\u0000" not in serialized
    assert "Fertig ✓" in serialized  # D12: non-ASCII survives
    event = document["projects"][0]["activity"][0]
    assert "<script>alert(1)</script>" in event["summary"]  # inert data
    assert event["details"].endswith("... [truncated]")
    assert len(event["details"]) <= hub.DETAILS_LIMIT + 20
    session = document["projects"][0]["sessions"][0]
    assert "\x1b" not in session["agent_label"]
    text = hub.render_text(document)
    assert "\x1b" not in text and "\x00" not in text
    assert "Fertig ✓" in text


def test_spaces_non_ascii_and_bom_config(unicode_root):
    config = unicode_root / ".agent-sync" / "config.json"
    config.write_bytes(b"\xef\xbb\xbf" + config.read_bytes())  # PowerShell BOM
    with AgentSync.open(unicode_root) as sync:
        sync.publish_event(
            {"type": "finding_reported", "summary": "BOM ✓"}, author_kind="user"
        )
    document = hub.snapshot([unicode_root])
    project = document["projects"][0]
    assert project["db_status"] == "ok"
    assert project["activity"][0]["summary"] == "BOM ✓"
    assert "pröject spëce" in hub.render_text(document)


# ---------------------------------------------------------------------------
# Multi-project aggregation and dedupe (PLAN-002 C11; acceptance 6)
# ---------------------------------------------------------------------------


def test_two_projects_shown_separately(tmp_path):
    roots = []
    for name in ("one", "two"):
        root = tmp_path / name
        with AgentSync.init(root) as sync:
            sync.publish_event(
                {"type": "finding_reported", "summary": name}, author_kind="user"
            )
        roots.append(root)
    document = hub.snapshot(roots)
    assert len(document["projects"]) == 2
    assert {p["root"] for p in document["projects"]} == {str(r) for r in roots}


def test_shared_database_override_dedupes(tmp_path, monkeypatch):
    root1 = tmp_path / "one"
    with AgentSync.init(root1) as sync:
        sync.publish_event(
            {"type": "finding_reported", "summary": "shared"}, author_kind="user"
        )
    root2 = tmp_path / "two"
    _make_config(root2)
    override = root1 / ".agent-sync" / "runtime" / "state.db"
    monkeypatch.setenv("AGENT_SYNC_DB", str(override))
    document = hub.snapshot([root1, root2])
    assert document["db_override"] is True
    assert len(document["projects"]) == 1
    project = document["projects"][0]
    assert project["roots"] == [str(root1), str(root2)]
    assert project["revision"] == 1
    assert "override in effect" in hub.render_text(document)
    # The second root's own database was never created.
    assert not (root2 / ".agent-sync" / "runtime").exists()


@pytest.mark.skipif(not git_available(), reason="git is not installed")
def test_linked_worktree_dedupes(tmp_path):
    repo = tmp_path / "main repo"
    repo.mkdir()
    assert run_git(["init", "-q", "-b", "main"], repo).returncode == 0
    with AgentSync.init(repo):
        pass
    assert run_git(["add", "-A"], repo).returncode == 0
    assert run_git(
        ["-c", "user.name=Test", "-c", "user.email=test@example.com",
         "commit", "-q", "-m", "init"], repo
    ).returncode == 0
    wt = tmp_path / "linked worktree"
    assert run_git(["worktree", "add", "-q", str(wt), "-b", "wt"], repo).returncode == 0

    document = hub.snapshot([repo, wt])
    assert len(document["projects"]) == 1
    assert document["projects"][0]["roots"] == [str(repo), str(wt)]
    assert not (wt / ".agent-sync" / "runtime").exists()


def test_per_project_errors_do_not_abort_others(tmp_path, project_root):
    broken = tmp_path / "broken"
    _make_config(broken)
    document = hub.snapshot([broken, project_root])
    assert document["projects"][0]["db_status"] == "missing"
    assert document["projects"][1]["db_status"] == "ok"


# ---------------------------------------------------------------------------
# Concurrency and busy classification (PLAN-002 C12; acceptance 8)
# ---------------------------------------------------------------------------


def test_reader_while_writer_holds_begin_immediate(sync, project_root):
    sync.publish_event(
        {"type": "finding_reported", "summary": "committed"}, author_kind="user"
    )
    writer = db.connect(sync.db_path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO events (schema_version, type, timestamp, author_kind, "
            'summary, changed_files, invalidates, "references", priority, '
            "content_json) VALUES (1, 'finding_reported', "
            "'2026-01-01T00:00:00Z', 'user', 'uncommitted', '[]', '[]', '[]', "
            "'normal', '{}')"
        )
        begin = time.monotonic()
        project = hub.snapshot([project_root])["projects"][0]
        assert time.monotonic() - begin < 5  # never hangs on the write lock
        assert project["db_status"] == "ok"
        assert project["revision"] == 1  # the uncommitted event is invisible
    finally:
        writer.execute("ROLLBACK")
        writer.close()


@pytest.mark.parametrize("message,expected", [
    ("database is locked", "busy"),
    ("unable to open database file", "busy"),
    ("attempt to write a readonly database", "busy"),
    ("database disk image is malformed", "error"),
])
def test_db_error_classification(sync, project_root, monkeypatch, message, expected):
    def fail(root):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr("agent_sync.core.connect_readonly", fail)
    project = hub.snapshot([project_root])["projects"][0]
    assert project["db_status"] == expected
    assert project["error"]
    if expected == "busy":
        assert "never falls back" in project["error"]


# ---------------------------------------------------------------------------
# Registry (PLAN-002 7.3; acceptance 10)
# ---------------------------------------------------------------------------


def test_registry_add_list_remove(project_root, isolated_env):
    assert hub.load_roots() == []
    result = hub.add_roots([str(project_root), str(project_root)])
    assert result["added"] == [str(project_root.resolve())]
    assert result["already_registered"] == [str(project_root.resolve())]
    assert hub.load_roots() == [project_root.resolve()]
    # Atomic write: no temp files left behind.
    assert list(hub.registry_path().parent.glob(".projects-*")) == []
    result = hub.remove_roots([str(project_root)])
    assert result["removed"] == [str(project_root.resolve())]
    assert hub.load_roots() == []
    result = hub.remove_roots([str(project_root)])
    assert result["not_registered"] == [str(project_root)]


def test_registry_tolerates_bom(project_root):
    path = hub.registry_path()
    path.parent.mkdir(parents=True)
    document = {"schema_version": 1, "projects": [str(project_root)]}
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(document).encode("utf-8"))
    assert hub.load_roots() == [project_root.resolve()]


def test_registry_resolves_subdirectory_and_preserves_json(project_root, run_cli):
    child = project_root / "child"
    child.mkdir()
    hub.add_roots([str(child)])
    result = run_cli(["hub", "--json", "projects", "list"], child)
    assert json.loads(result.stdout)["projects"] == [str(project_root.resolve())]
    assert hub.remove_roots([str(child)])["removed"] == [str(project_root.resolve())]


def test_network_home_rejected_before_io(monkeypatch):
    monkeypatch.setattr(os.path, "expanduser", lambda value: "//offline/share")
    with pytest.raises(ValidationError, match="network"):
        hub.registry_path()


def test_concurrent_registry_additions(project_root, unicode_root):
    from concurrent.futures import ThreadPoolExecutor

    roots = [project_root, unicode_root]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(hub.add_roots, ([str(root)] for root in roots)))
    assert set(hub.load_roots()) == set(roots)


def test_reader_keeps_one_revision(project_root):
    with AgentSync.open(project_root) as writer, AgentSync.open_readonly(project_root) as reader:
        before = reader.revision()
        writer.publish_event({"type": "finding_reported", "summary": "new event"})
        assert reader.revision() == before
    with AgentSync.open_readonly(project_root) as refreshed:
        assert refreshed.revision() == before + 1


def test_malformed_event_isolated(project_root, unicode_root):
    with AgentSync.open(project_root) as writer:
        writer.publish_event({"type": "finding_reported", "summary": "example"})
    with sqlite3.connect(project_root / ".agent-sync/runtime/state.db") as conn:
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("UPDATE events SET changed_files = 'bad json'")
    projects = hub.snapshot([project_root, unicode_root])["projects"]
    assert [project["db_status"] for project in projects] == ["error", "ok"]


@pytest.mark.parametrize("content", [
    "{not json",
    json.dumps([str("x")]),
    json.dumps({"schema_version": 2, "projects": []}),
    json.dumps({"schema_version": 1, "projects": "nope"}),
    json.dumps({"schema_version": 1, "projects": ["relative/path"]}),
    json.dumps({"schema_version": 1, "projects": [], "extra": 1}),
])
def test_registry_malformed_is_an_error(content):
    path = hub.registry_path()
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    with pytest.raises(AgentSyncError):
        hub.load_roots()


def test_registry_rejects_unsafe_paths(tmp_path):
    with pytest.raises(ValidationError, match="UNC"):
        hub.add_roots(["\\\\server\\share"])
    with pytest.raises(ValidationError, match="control"):
        hub.add_roots([str(tmp_path) + "\x00x"])
    with pytest.raises(ValidationError, match="absolute"):
        hub.add_roots(["relative/path"])
    with pytest.raises(AgentSyncError, match="not a directory"):
        hub.add_roots([str(tmp_path / "absent")])


def test_project_level_registry_is_ignored(project_root):
    for path in (
        project_root / ".agent-sync" / "hub" / "projects.json",
        project_root / "projects.json",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"schema_version": 1, "projects": [str(project_root)]}),
            encoding="utf-8",
        )
    assert hub.load_roots() == []  # only the user-level file counts (D24)


def test_select_roots(project_root, tmp_path, monkeypatch):
    monkeypatch.chdir(project_root)
    assert hub.select_roots(None, False) == [project_root.resolve()]
    assert hub.select_roots([str(project_root)], False) == [project_root.resolve()]
    # A directory without a project is kept for a per-project error.
    nowhere = tmp_path / "nowhere"
    assert hub.select_roots([str(nowhere)], False) == [nowhere.resolve()]
    with pytest.raises(NotInitializedError):
        hub.select_roots(None, True)
    hub.add_roots([str(project_root)])
    assert hub.select_roots(None, True) == [project_root.resolve()]


# ---------------------------------------------------------------------------
# CLI: exit codes, JSON contract, watch, Ctrl+C (acceptance 1, 9)
# ---------------------------------------------------------------------------


def test_cli_hub_json(project_root, run_cli):
    proc = run_cli(["hub", "--json"], project_root)
    assert proc.returncode == 0, proc.stderr
    document = json.loads(proc.stdout.decode("utf-8"))
    assert document["schema_version"] == 1
    assert document["projects"][0]["db_status"] == "ok"
    assert document["projects"][0]["root"] == str(project_root.resolve())


def test_cli_hub_text_is_safe_and_honest(project_root, run_cli):
    with AgentSync.open(project_root) as sync:
        sync.register_session("claude-code", session_id="s1")
        sync.publish_event(
            {"type": "finding_reported", "summary": "\x1b[31mred\x1b[0m"},
            author_kind="user",
        )
    proc = run_cli(["hub"], project_root)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.decode("utf-8")
    assert "\x1b" not in out
    assert "Read-only view" in out and "liveness unconfirmed" in out


def test_cli_exit_codes(project_root, run_cli, tmp_path, isolated_env):
    # Not a project -> 3 (matches the rest of the CLI).
    assert run_cli(["hub"], tmp_path).returncode == 3
    # Empty registry with --all -> 3.
    proc = run_cli(["hub", "--all"], tmp_path)
    assert proc.returncode == 3 and b"no projects registered" in proc.stderr
    # Usage errors -> 2.
    assert run_cli(["hub", "--watch", "0"], project_root).returncode == 2
    assert run_cli(["hub", "--watch", "nan"], project_root).returncode == 2
    assert run_cli(
        ["hub", "--all", "--project", str(project_root)], project_root
    ).returncode == 2
    # Malformed registry -> 1.
    path = hub.registry_path()
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    assert run_cli(["hub", "--all"], tmp_path).returncode == 1


def test_cli_registry_round_trip(project_root, run_cli, tmp_path):
    proc = run_cli(["hub", "projects", "add", str(project_root)], tmp_path)
    assert proc.returncode == 0, proc.stderr
    proc = run_cli(["hub", "--all", "--json"], tmp_path)
    assert proc.returncode == 0
    document = json.loads(proc.stdout.decode("utf-8"))
    assert len(document["projects"]) == 1
    proc = run_cli(["hub", "projects", "list", "--json"], tmp_path)
    listing = json.loads(proc.stdout.decode("utf-8"))
    assert listing["projects"] == [str(project_root.resolve())]
    proc = run_cli(["hub", "projects", "remove", str(project_root)], tmp_path)
    assert proc.returncode == 0
    assert run_cli(["hub", "--all"], tmp_path).returncode == 3


def test_cli_project_flag_reports_missing_project(project_root, run_cli, tmp_path):
    proc = run_cli(
        ["hub", "--json", "--project", str(tmp_path / "nowhere")], tmp_path
    )
    assert proc.returncode == 0  # per-project error, not a hard failure
    document = json.loads(proc.stdout.decode("utf-8"))
    assert document["projects"][0]["db_status"] == "missing"


def test_watch_json_lines_and_clean_ctrl_c(project_root, monkeypatch, capsys):
    monkeypatch.chdir(project_root)
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    assert cli.main(["hub", "--json", "--watch", "0.05"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    for line in lines:
        document = json.loads(line)  # one compact JSON document per line
        assert document["projects"][0]["db_status"] == "ok"
    assert sleeps == [0.05, 0.05]


def test_watch_text_and_clean_ctrl_c(project_root, monkeypatch, capsys):
    monkeypatch.chdir(project_root)
    calls = []

    def fake_sleep(seconds):
        calls.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    assert cli.main(["hub", "--watch"]) == 0
    assert calls == [2.0]
    out = capsys.readouterr().out
    assert out.count("AgentSync hub —") == 1  # one reprint, then Ctrl+C
    assert "\x1b" not in out  # no screen-clearing escapes


def test_ctrl_c_during_single_snapshot(project_root, monkeypatch, capsys):
    monkeypatch.chdir(project_root)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(hub, "snapshot", interrupted)
    assert cli.main(["hub"]) == 0
    assert capsys.readouterr().out == ""


def test_web_review_runs_take_titles_from_resolved_requests(tmp_path, monkeypatch):
    """Runs saved before titles were recorded show their request's title."""
    from agent_sync import review_requests, review_runner

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    with AgentSync.init(tmp_path) as sync:
        sync.register_session("test", session_id="rev")
        sync.register_session("reviewer", session_id="other")
        request = review_requests.request(sync, "rev", "Check the widget parser", "k1").event
        review_requests.assign_commit(sync, "rev", request.event_id, "a" * 40)
        review_requests.resolve(sync, "other", request.event_id, "approved", reviewed_commit="a" * 40, report="a" * 40)
        assert not review_requests.pending(sync)
    review_runner._save(tmp_path, {"run_id": "c" * 32, "kind": "review", "status": "completed",
                                   "verdict": "approved", "request_id": request.event_id})
    review_runner._save(tmp_path, {"run_id": "d" * 32, "kind": "review", "status": "completed",
                                   "verdict": "approved", "request_id": 9999})
    runs = hub.web_overview([tmp_path])["projects"][0]["review_runs"]
    titles = {run["request_id"]: run.get("title") for run in runs}
    assert titles[request.event_id] == "Check the widget parser"
    assert titles[9999] is None
