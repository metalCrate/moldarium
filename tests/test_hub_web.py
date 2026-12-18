"""TASK-011A: the web hub backend — bounded core reads, overview/history
data, the loopback HTTP server and the --serve CLI.

Focused tests only (the integrator runs regression and browser checks).
Frontend assets are owned by TASK-011B; asset serving is tested with a
monkeypatched loader and with the real (currently absent) bundle.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_sync import cli, completion, db, hub, hub_web, paths, review
from agent_sync.core import AgentSync, PAGE_LIMIT_MAX, SEARCH_TEXT_MAX
from agent_sync.errors import AgentSyncError, DatabaseError, ValidationError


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


def _make_config(root: Path) -> None:
    (root / ".agent-sync").mkdir(parents=True, exist_ok=True)
    (root / ".agent-sync" / "config.json").write_text(
        '{"schema_version": 1}\n', encoding="utf-8"
    )


def _age_session(sync, session_id: str, started_at: str) -> None:
    sync._conn.execute(
        "UPDATE sessions SET started_at = ? WHERE session_id = ?",
        (started_at, session_id),
    )


def _runtime_state(root: Path) -> dict:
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


# ---------------------------------------------------------------------------
# Bounded core reads (the keyset pagination backend)
# ---------------------------------------------------------------------------


def test_events_page_keyset_search_and_caps(sync):
    for i in range(30):
        summary = f"event {i}" + (" needle" if i % 7 == 0 else "")
        sync.publish_event(
            {"type": "finding_reported", "summary": summary}, author_kind="user"
        )
    page1 = sync.events_page(limit=10)
    assert [e.event_id for e in page1] == list(range(30, 20, -1))
    page2 = sync.events_page(before=page1[-1].event_id, limit=10)
    assert [e.event_id for e in page2] == list(range(20, 10, -1))
    assert sync.events_page(before=1, limit=10) == []

    hits = sync.events_page(search="needle", limit=100)
    assert hits and all("needle" in e.summary for e in hits)
    assert [e.event_id for e in hits] == sorted(
        (e.event_id for e in hits), reverse=True
    )
    # Filters combine with AND.
    both = sync.events_page(search="needle", event_type="finding_reported", limit=100)
    assert {e.event_id for e in both} == {e.event_id for e in hits}
    assert sync.events_page(search="needle", event_type="task_completed") == []

    for bad in (0, -1, PAGE_LIMIT_MAX + 1, True, "10", 1.5):
        with pytest.raises(ValidationError):
            sync.events_page(limit=bad)
    with pytest.raises(ValidationError):
        sync.events_page(before=-1)
    with pytest.raises(ValidationError):
        sync.events_page(event_type="not_a_type")
    with pytest.raises(ValidationError):
        sync.events_page(search="x" * (SEARCH_TEXT_MAX + 1))
    with pytest.raises(ValidationError):
        sync.events_page(search="   ")


def test_events_page_search_wildcards_are_literal(sync):
    sync.publish_event(
        {"type": "finding_reported", "summary": "100% done"}, author_kind="user"
    )
    sync.publish_event(
        {"type": "finding_reported", "summary": "1000 done"}, author_kind="user"
    )
    sync.publish_event(
        {"type": "finding_reported", "summary": "a_b literal"}, author_kind="user"
    )
    sync.publish_event(
        {"type": "finding_reported", "summary": "axb other"}, author_kind="user"
    )
    assert [e.summary for e in sync.events_page(search="100%")] == ["100% done"]
    assert [e.summary for e in sync.events_page(search="a_b")] == ["a_b literal"]
    assert sync.events_page(search="back\\slash") == []


def test_sessions_page_keyset_and_search(sync, project_root):
    for i in range(5):
        sid = f"s{i}"
        sync.register_session(
            "claude-code" if i % 2 else "codex", session_id=sid,
            model=f"model-{i}",
        )
        _age_session(sync, sid, f"2026-01-01T00:0{i}:00Z")
    page = sync.sessions_page(limit=2)
    assert [r["session_id"] for r in page] == ["s4", "s3"]
    page2 = sync.sessions_page(
        before=(page[-1]["started_at"], page[-1]["session_id"]), limit=2
    )
    assert [r["session_id"] for r in page2] == ["s2", "s1"]
    assert set(page[0]) >= {
        "session_id", "agent", "provider", "model", "started_at", "ended_at",
        "unseen", "edit_count", "last_edit_at",
    }
    codex = sync.sessions_page(search="codex", limit=100)
    assert {r["session_id"] for r in codex} == {"s0", "s2", "s4"}
    one = sync.sessions_page(session_id="s3")
    assert [r["session_id"] for r in one] == ["s3"]
    with pytest.raises(ValidationError):
        sync.sessions_page(limit=0)
    with pytest.raises(ValidationError):
        sync.sessions_page(before=("only-one",))
    with pytest.raises(ValidationError):
        sync.sessions_page(search="x" * (SEARCH_TEXT_MAX + 1))


def test_session_counts_and_worktrees_for(sync, project_root):
    sync.register_session("claude-code", session_id="s1")
    sync.register_session("claude-code", session_id="s2")
    sync.end_session("s2")
    assert sync.session_counts() == {"total": 2, "ended": 1, "active": 1}
    sync.track_edit(
        "s1", worktree=os.path.normcase(str(project_root)),
        path="a.py", display_path="a.py", digest="d",
    )
    sync.track_edit(
        "s2", worktree=os.path.normcase(str(project_root)),
        path="b.py", display_path="b.py", digest="d",
    )
    assert sync.session_worktrees_for(["s1"]) == {
        "s1": [os.path.normcase(str(project_root))]
    }
    assert sync.session_worktrees_for([]) == {}
    with pytest.raises(ValidationError):
        sync.session_worktrees_for(["s1"] * (PAGE_LIMIT_MAX + 1))
    with pytest.raises(ValidationError):
        sync.session_worktrees_for([""])


def test_events_referencing_matches_whole_element(sync):
    sync.publish_event({
        "type": "finding_reported", "summary": "review of 12",
        "references": ["completion-event:12"],
    }, author_kind="user")
    sync.publish_event({
        "type": "finding_reported", "summary": "review of 123",
        "references": ["completion-event:123"],
    }, author_kind="user")
    hits = sync.events_referencing("completion-event:12")
    assert [e.summary for e in hits] == ["review of 12"]
    assert sync.events_referencing("completion-event:1") == []
    with pytest.raises(ValidationError):
        sync.events_referencing("")
    with pytest.raises(ValidationError):
        sync.events_referencing("x", limit=0)


# ---------------------------------------------------------------------------
# Web overview: contract shape, bounds, dedupe, cache freshness
# ---------------------------------------------------------------------------

CONTRACT_KEYS = {
    "id", "root", "roots", "database", "db_status", "error", "revision",
    "sessions", "delegations", "activity",
}


def test_overview_contract_and_stable_ids(sync, project_root):
    sync.register_session("claude-code", session_id="s1", model="qwen4-max")
    sync.publish_event(
        {"type": "finding_reported", "summary": "x"}, author_kind="user"
    )
    document = hub.web_overview([project_root])
    assert set(document) >= {"projects"}
    project = document["projects"][0]
    assert set(project) == CONTRACT_KEYS
    assert re.fullmatch(r"[0-9a-f]{16}", project["id"])
    assert project["db_status"] == "ok" and project["error"] is None
    assert project["revision"] == 1
    assert project["root"] == str(project_root.resolve())
    session = project["sessions"][0]
    assert session["session_id"] == "s1"
    assert session["state"] == "active_unconfirmed"
    assert session["agent_label"] == "claude-code"
    # The id matches the server's lookup index and is stable across calls.
    index = hub.project_index([project_root])
    assert index[0]["id"] == project["id"]
    assert hub.web_overview([project_root])["projects"][0]["id"] == project["id"]
    # The legacy snapshot keeps its exact shape (no id key added).
    legacy = hub.snapshot([project_root])
    assert "id" not in legacy["projects"][0]
    assert set(legacy["projects"][0]) == {
        "root", "roots", "database", "db_status", "error", "revision",
        "sessions", "delegations", "activity",
    }


def test_overview_sections_are_bounded(sync, project_root):
    for i in range(30):
        sid = f"s{i:02d}"
        sync.register_session("claude-code", session_id=sid)
        _age_session(sync, sid, f"2026-01-01T00:{i:02d}:00Z")
    for i in range(30):
        sync.publish_event({
            "type": "task_completed", "summary": f"report {i}",
            "references": [f"delegation:{i:012x}"],
        }, author_kind="user")
    for i in range(40):
        sync.publish_event(
            {"type": "finding_reported", "summary": f"activity {i}"},
            author_kind="user",
        )
    project = hub.web_overview([project_root])["projects"][0]
    assert hub.WEB_SECTION_LIMIT == 24
    assert len(project["sessions"]) == 24
    assert {s["session_id"] for s in project["sessions"]} == {
        f"s{i:02d}" for i in range(6, 30)
    }  # newest first
    assert len(project["delegations"]) == 24
    assert {d["id"] for d in project["delegations"]} == {
        f"{i:012x}" for i in range(6, 30)
    }  # newest reports
    assert len(project["activity"]) == 24
    ids = [e["event_id"] for e in project["activity"]]
    assert ids == sorted(ids, reverse=True)
    assert project["activity"][0]["summary"] == "activity 39"


def test_overview_error_project_has_same_shape(tmp_path):
    broken = tmp_path / "config only"
    _make_config(broken)
    project = hub.web_overview([broken])["projects"][0]
    assert set(project) == CONTRACT_KEYS
    assert project["db_status"] == "missing"
    assert "init" in project["error"]
    assert project["revision"] is None
    assert project["sessions"] == [] and project["delegations"] == []
    assert project["activity"] == []
    assert re.fullmatch(r"[0-9a-f]{16}", project["id"])
    assert not (broken / ".agent-sync" / "runtime").exists()


def test_overview_dedupes_shared_database(tmp_path, monkeypatch, project_root):
    other = tmp_path / "other"
    _make_config(other)
    monkeypatch.setenv(
        "AGENT_SYNC_DB",
        str(project_root / ".agent-sync" / "runtime" / "state.db"),
    )
    document = hub.web_overview([project_root, other])
    assert document["db_override"] is True
    assert len(document["projects"]) == 1
    assert document["projects"][0]["roots"] == [
        str(project_root.resolve()), str(other.resolve())
    ]
    assert not (other / ".agent-sync" / "runtime").exists()


def test_overview_cache_reuses_event_rows_until_revision_moves(sync, project_root, monkeypatch):
    sync.publish_event(
        {"type": "finding_reported", "summary": "one"}, author_kind="user"
    )
    cache: dict = {}
    first = hub.web_overview([project_root], cache=cache)
    assert cache  # populated on the first poll

    def forbidden(*args, **kwargs):
        raise AssertionError("event rows must be reused while revision is unchanged")

    with monkeypatch.context() as m:
        m.setattr(AgentSync, "events_page", forbidden)
        m.setattr(AgentSync, "latest_events", forbidden)
        second = hub.web_overview([project_root], cache=cache)
    assert second["projects"][0]["activity"] == first["projects"][0]["activity"]

    sync.publish_event(
        {"type": "finding_reported", "summary": "two"}, author_kind="user"
    )
    third = hub.web_overview([project_root], cache=cache)
    assert third["projects"][0]["activity"][0]["summary"] == "two"
    assert third["projects"][0]["revision"] == 2


def test_overview_session_end_and_locks_refresh_without_events(sync, project_root):
    sync.register_session("claude-code", session_id="s1")
    cache: dict = {}
    did = completion.new_id()
    with completion.running(project_root, did):
        inside = hub.web_overview([project_root], cache=cache)["projects"][0]
        assert inside["sessions"][0]["state"] == "active_unconfirmed"
        assert inside["delegations"][0]["state"] == "started_lock_held"
        revision = inside["revision"]
    sync.end_session("s1")
    after = hub.web_overview([project_root], cache=cache)["projects"][0]
    assert after["revision"] == revision  # no event was published
    assert after["sessions"][0]["state"] == "ended"
    assert after["delegations"][0]["state"] == "ended"


def test_overview_live_delegation_ranks_first_when_bounded(sync, project_root):
    for i in range(30):
        sync.publish_event({
            "type": "task_completed", "summary": f"report {i}",
            "references": [f"delegation:{i:012x}"],
        }, author_kind="user")
    live = completion.new_id()
    with completion.running(project_root, live):
        delegations = hub.web_overview([project_root])["projects"][0]["delegations"]
    assert len(delegations) == 24
    assert delegations[0]["id"] == live
    assert delegations[0]["state"] == "started_lock_held"


def test_overview_old_delegation_keeps_its_report(sync, project_root):
    old = completion.new_id()
    sync.publish_event({
        "type": "task_completed", "summary": "old report",
        "references": [f"delegation:{old}"],
    }, author_kind="user")
    for i in range(30):  # push the old report out of the newest-24 window
        sync.publish_event({
            "type": "task_completed", "summary": f"report {i}",
            "references": [f"delegation:{i + 1:012x}"],
        }, author_kind="user")
    with completion.running(project_root, old):
        project = hub.web_overview([project_root])["projects"][0]
    row = next(d for d in project["delegations"] if d["id"] == old)
    assert row["report"] is not None
    assert row["report"]["summary"] == "old report"
    assert row["report_count"] == 1
    assert project["database"]


# ---------------------------------------------------------------------------
# TASK-053: title, self-reported milestone and deterministic live progress
# ---------------------------------------------------------------------------

_PROGRESS_SESSION = "0123abcd-0123-4abc-8abc-0123456789ab"


def _publish_start(sync, did, *, title=None, session=None, task="Docs/Tasks/T.md"):
    refs = [task, f"delegation:{did}"]
    if session:
        refs.append(f"claude-session:{session}")
    if title:
        refs.append(f"title:{title}")
    sync.publish_event({
        "type": "task_started",
        "summary": f"Delegated agent started: {task}",
        "references": refs,
        "priority": "low",
    }, author_kind="user")


def _publish_progress(sync, did, message, *, phase=None, task="Docs/Tasks/T.md"):
    refs = [task, f"delegation:{did}", "kind:progress"]
    if phase:
        refs.append(f"phase:{phase}")
    sync.publish_event({
        "type": "message_sent",
        "summary": message,
        "references": refs,
        "priority": "low",
    }, author_kind="user")


def _progress_transcript(tmp_path, session=_PROGRESS_SESSION):
    folder = tmp_path / "home" / ".claude" / "projects" / "p"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [
        {"type": "user", "timestamp": "2026-12-09T10:00:00Z",
         "message": {"role": "user", "content": "go"}},
        {"type": "assistant", "timestamp": "2026-12-09T10:00:01Z",
         "message": {"id": "m1", "role": "assistant",
                     "content": [{"type": "tool_use", "name": "Edit",
                                  "input": {"file_path": "C:/proj/a.py"}}]}},
        {"type": "assistant", "timestamp": "2026-12-09T10:00:02Z",
         "message": {"id": "m2", "role": "assistant",
                     "content": [{"type": "tool_use", "name": "Bash",
                                  "input": {"command": "python -m pytest tests"}}]}},
    ]
    path = folder / f"{session}.jsonl"
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
    )
    return path


def test_overview_delegation_title_milestone_and_live_progress(
    sync, project_root, tmp_path, monkeypatch
):
    from agent_sync.usage import UsageReader

    reader = UsageReader(home=tmp_path / "home", providers={})
    monkeypatch.setattr(hub, "_usage_reader", lambda: reader)
    did = completion.new_id()
    _publish_start(sync, did, title="Live progress display", session=_PROGRESS_SESSION)
    _publish_progress(sync, did, "parser implemented", phase="implementing")
    _publish_progress(sync, did, "tests green", phase="testing")
    _progress_transcript(tmp_path)
    with completion.running(project_root, did):
        project = hub.web_overview([project_root])["projects"][0]
    row = next(d for d in project["delegations"] if d["id"] == did)
    assert row["title"] == "Live progress display"
    # The newest kind:progress milestone wins; it is a claim, not proof.
    assert row["milestone"]["summary"] == "tests green"
    assert row["milestone"]["phase"] == "testing"
    assert row["milestone"]["timestamp"]
    assert isinstance(row["milestone"]["event_id"], int)
    # Deterministic transcript stats for the running delegation.
    assert row["live_progress"] == {
        "turns": 3,
        "edited_files_count": 1,
        "last_tool": "Bash",
        "last_detail": "python -m pytest tests",
        "phase": "testing",
        "clipped_tail": False,
    }
    # The browser never sees the session ID or a transcript path.
    assert _PROGRESS_SESSION not in json.dumps(row)
    # The legacy terminal snapshot keeps its exact delegation-row shape.
    legacy = hub.snapshot([project_root])["projects"][0]
    lrow = next(d for d in legacy["delegations"] if d["id"] == did)
    assert set(lrow) == {"id", "state", "task", "report", "report_count", "outcome"}


def test_overview_live_progress_none_when_not_live_or_unlinked(
    sync, project_root, tmp_path, monkeypatch
):
    from agent_sync.usage import UsageReader

    reader = UsageReader(home=tmp_path / "home", providers={})
    monkeypatch.setattr(hub, "_usage_reader", lambda: reader)
    did = completion.new_id()
    _publish_start(sync, did, session=_PROGRESS_SESSION)
    # No transcript yet: a running delegation reports None, never zeros.
    with completion.running(project_root, did):
        project = hub.web_overview([project_root])["projects"][0]
        row = next(d for d in project["delegations"] if d["id"] == did)
        assert row["state"] == "started_lock_held"
        assert row["live_progress"] is None
    # Lock released: no longer running, so no live progress either.
    _progress_transcript(tmp_path)
    project = hub.web_overview([project_root])["projects"][0]
    row = next(d for d in project["delegations"] if d["id"] == did)
    assert row["state"] == "ended"
    assert row["live_progress"] is None
    # A reported delegation is not live, even while its lock is still held.
    other = completion.new_id()
    _publish_start(sync, other, session=_PROGRESS_SESSION)
    sync.publish_event({
        "type": "task_completed", "summary": "done",
        "references": [f"delegation:{other}"],
    }, author_kind="user")
    with completion.running(project_root, other):
        project = hub.web_overview([project_root])["projects"][0]
        row = next(d for d in project["delegations"] if d["id"] == other)
        assert row["report"] is not None
        assert row["live_progress"] is None
    # No launch-time session link: nothing to resolve, no fabricated stats.
    third = completion.new_id()
    _publish_start(sync, third)
    with completion.running(project_root, third):
        project = hub.web_overview([project_root])["projects"][0]
        row = next(d for d in project["delegations"] if d["id"] == third)
        assert row["live_progress"] is None
        assert row["title"] is None
        assert row["milestone"] is None


def test_overview_milestone_ignores_non_progress_messages(sync, project_root):
    did = completion.new_id()
    _publish_start(sync, did)
    _publish_progress(sync, did, "real milestone", phase="exploring")
    # A newer message_sent without kind:progress is not a milestone.
    sync.publish_event({
        "type": "message_sent", "summary": "not a milestone",
        "references": [f"delegation:{did}"],
    }, author_kind="user")
    # Another delegation's progress never leaks into this row.
    other = completion.new_id()
    _publish_progress(sync, other, "other delegation milestone")
    with completion.running(project_root, did):
        project = hub.web_overview([project_root])["projects"][0]
    row = next(d for d in project["delegations"] if d["id"] == did)
    assert row["milestone"]["summary"] == "real milestone"
    assert row["milestone"]["phase"] == "exploring"


def test_overview_milestone_and_title_are_terminal_safe(sync, project_root):
    did = completion.new_id()
    _publish_start(sync, did, title="bad\x1btitle")
    _publish_progress(sync, did, "claim\x00 with\ncontrol chars", phase="testing")
    with completion.running(project_root, did):
        project = hub.web_overview([project_root])["projects"][0]
    row = next(d for d in project["delegations"] if d["id"] == did)
    assert row["title"] == "bad title"
    assert row["milestone"]["summary"] == "claim with control chars"
    assert "\x1b" not in json.dumps(row) and "\x00" not in json.dumps(row)


# ---------------------------------------------------------------------------
# History pages: tasks/sessions/events, search, reviews, keyset cursors
# ---------------------------------------------------------------------------


def _project(root: Path) -> dict:
    return hub.project_index([root])[0]


def test_history_tasks_reports_reviews_and_handoff(sync, project_root, monkeypatch):
    did = completion.new_id()
    monkeypatch.setenv(completion.ID_ENV, did)
    monkeypatch.setenv(completion.TASK_ENV, "Docs/Tasks/T 1.md")
    task = project_root / "Docs/Tasks/T 1.md"
    task.parent.mkdir(parents=True)
    task.write_text("Expected handoff: Docs/Handoffs/H 1.md\n", encoding="utf-8")
    handoff = project_root / "Docs/Handoffs/H 1.md"
    handoff.parent.mkdir(parents=True)
    handoff.write_text("# Handoff\n", encoding="utf-8")
    with completion.running(project_root, did):
        completion.finish(sync, "done ✓", None)
    report = sync.events_of_type("task_completed")[-1]
    review.record_review(
        sync, did, base="a" * 40, target="b" * 40, outcome="pass",
        summary="looks right", completion_event_id=report.event_id,
    )
    # A repeated report is preserved as its own row.
    sync.publish_event({
        "type": "task_completed", "summary": "second report",
        "references": [f"delegation:{did}"],
    }, author_kind="user")
    # A non-task event never appears under tasks.
    sync.publish_event(
        {"type": "finding_reported", "summary": "not a task"}, author_kind="user"
    )

    page = hub.history_page(_project(project_root), "tasks", limit=25)
    assert [item["summary"] for item in page["items"]] == [
        "second report", "done ✓"
    ]
    assert all(item["type"] == "task_completed" for item in page["items"])
    reviewed = page["items"][1]
    assert reviewed["references"] == [
        "Docs/Tasks/T 1.md", "handoff:Docs/Handoffs/H 1.md", f"delegation:{did}"
    ]
    assert reviewed["review"]["outcome"] == "pass"
    assert reviewed["review"]["completion_event_id"] == report.event_id
    assert reviewed["review"]["base"] == "a" * 40
    assert "review" not in page["items"][0]  # the newer report is unreviewed
    assert page["next_before"] is None

    # Server-side text search over the same rows.
    found = hub.history_page(_project(project_root), "tasks", q="second", limit=25)
    assert [item["summary"] for item in found["items"]] == ["second report"]


def test_history_sessions_contract_keys_and_order(sync, project_root):
    from datetime import datetime, timezone

    now = datetime(2026, 1, 1, 0, 30, tzinfo=timezone.utc)
    for i, agent in enumerate(("claude-code", "codex", "claude-code")):
        sid = f"s{i}"
        sync.register_session(agent, session_id=sid, model=f"m{i}")
        _age_session(sync, sid, f"2026-01-01T00:0{i}:00Z")
    sync.end_session("s0")
    page = hub.history_page(_project(project_root), "sessions", limit=2, now=now)
    assert [r["session_id"] for r in page["items"]] == ["s2", "s1"]
    row = page["items"][0]
    assert set(row) >= {
        "session_id", "agent", "provider", "model", "started_at", "ended_at",
    }
    assert row["agent"] == "claude-code" and row["model"] == "m2"
    assert row["state"] == "active_unconfirmed"  # honest hub labels travel too
    last = page["items"][-1]
    assert page["next_before"] == [last["started_at"], last["session_id"]]
    older = hub.history_page(
        _project(project_root), "sessions", before=page["next_before"],
        limit=2, now=now,
    )
    assert [r["session_id"] for r in older["items"]] == ["s0"]
    assert older["items"][0]["state"] == "ended"
    assert older["next_before"] is None
    found = hub.history_page(
        _project(project_root), "sessions", q="codex", now=now
    )
    assert [r["session_id"] for r in found["items"]] == ["s1"]


def test_history_events_pages_and_validation(sync, project_root):
    for i in range(12):
        sync.publish_event(
            {"type": "finding_reported", "summary": f"e{i}"}, author_kind="user"
        )
    project = _project(project_root)
    page1 = hub.history_page(project, "events", limit=5)
    assert [e["event_id"] for e in page1["items"]] == [12, 11, 10, 9, 8]
    assert page1["next_before"] == 8
    page2 = hub.history_page(project, "events", before=8, limit=5)
    assert [e["event_id"] for e in page2["items"]] == [7, 6, 5, 4, 3]
    page3 = hub.history_page(project, "events", before=3, limit=5)
    assert [e["event_id"] for e in page3["items"]] == [2, 1]
    assert page3["next_before"] is None
    with pytest.raises(ValidationError):
        hub.history_page(project, "bogus")
    with pytest.raises(ValidationError):
        hub.history_page(project, "events", limit=0)
    with pytest.raises(ValidationError):
        hub.history_page(project, "events", q="x" * (SEARCH_TEXT_MAX + 1))


def test_history_unavailable_database_is_reported(tmp_path):
    broken = tmp_path / "config only"
    _make_config(broken)
    with pytest.raises(DatabaseError):
        hub.history_page(_project(broken), "events")
    # A grouping error (no database path at all) is reported too.
    with pytest.raises(DatabaseError):
        hub.history_page({"root": str(broken), "roots": [str(broken)],
                          "database": None, "error": "bad override"}, "events")


# ---------------------------------------------------------------------------
# The HTTP server: real sockets on 127.0.0.1
# ---------------------------------------------------------------------------


@pytest.fixture
def server(project_root):
    srv = hub_web.HubServer([project_root], 0)
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _request(srv, method, path, headers=None, with_token=True):
    merged = dict(headers or {})
    if with_token:
        merged.setdefault(hub_web.TOKEN_HEADER, srv.token)
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
    try:
        conn.request(method, path, headers=merged)
        response = conn.getresponse()
        body = response.read()
        return response.status, dict(response.getheaders()), body
    finally:
        conn.close()


def _json_request(srv, path, headers=None, with_token=True):
    status, response_headers, body = _request(
        srv, "GET", path, headers, with_token=with_token
    )
    return status, response_headers, json.loads(body.decode("utf-8"))


def test_bookkeeping_hub_serves_history_with_prompt_relay_disabled(project_root):
    with hub_web.HubServer([project_root], prompt_relay=False) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            assert srv.heartbeat is None
            assert _json_request(srv, "/api/overview")[0] == 200
            assert _json_request(srv, "/api/prompts")[2] == {"items": []}
            assert _request(srv, "POST", "/api/prompts/answer")[0] == 405
        finally:
            srv.shutdown()
            thread.join(5)


def test_server_binds_loopback_and_serves_overview(server, project_root):
    assert server.server_address[0] == "127.0.0.1"
    with AgentSync.open(project_root) as sync:
        sync.publish_event(
            {"type": "finding_reported", "summary": "hello ✓"}, author_kind="user"
        )
    status, headers, document = _json_request(server, "/api/overview")
    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    project = document["projects"][0]
    assert set(project) == CONTRACT_KEYS
    assert project["root"] == str(project_root.resolve())
    assert project["activity"][0]["summary"] == "hello ✓"


def test_server_host_and_origin_validation(server):
    port = server.server_port
    assert _json_request(server, "/api/overview")[0] == 200  # default Host
    assert _request(
        server, "GET", "/api/overview", {"Host": "evil.example"}
    )[0] == 403
    assert _request(
        server, "GET", "/api/overview", {"Host": f"localhost:{port + 1}"}
    )[0] == 403
    assert _request(
        server, "GET", "/api/overview", {"Host": f"localhost:{port}"}
    )[0] == 200
    assert _request(
        server, "GET", "/api/overview", {"Host": ""}
    )[0] == 403
    assert _request(
        server, "GET", "/api/overview", {"Origin": "http://evil.example"}
    )[0] == 403
    assert _request(
        server, "GET", "/api/overview", {"Origin": "null"}
    )[0] == 403
    assert _request(
        server, "GET", "/api/overview", {"Origin": f"http://127.0.0.1:{port}"}
    )[0] == 200
    assert _request(
        server, "GET", "/api/overview", {"Origin": f"http://localhost:{port}"}
    )[0] == 200


def test_server_methods_routes_and_query_errors(server):
    for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
        status, headers, body = _request(server, method, "/api/overview")
        assert status == 405
        assert headers["Allow"] == "GET"
        assert json.loads(body)["error"]
    status, _, body = _request(server, "HEAD", "/api/overview")
    assert status == 405 and body == b""
    assert _json_request(server, "/nope")[0] == 404
    assert _json_request(server, "/../agent_sync/core.py")[0] == 404
    assert _json_request(server, "/%2e%2e/secret")[0] == 404
    assert _json_request(server, "/api/history?a")[0] == 400  # strict parsing
    assert _json_request(server, "/api/overview?unknown=1")[0] == 200


def test_server_security_headers_and_no_cors(server, project_root, monkeypatch):
    monkeypatch.setattr(hub_web, "_asset_bytes", lambda name: b"/* asset */")
    for path in ("/api/overview", "/"):
        status, headers, _ = _request(server, "GET", path)
        assert status == 200
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert not any(k.lower().startswith("access-control") for k in headers)


def test_server_assets_fixed_and_missing(server, monkeypatch):
    # A missing bundle (it ships separately, TASK-011B) is a clean 404 JSON.
    def missing(name):
        raise FileNotFoundError(name)

    monkeypatch.setattr(hub_web, "_asset_bytes", missing)
    for path in ("/", "/app.css", "/app.js"):
        status, _, document = _json_request(server, path)
        assert status == 404 and "error" in document
    # Fixed routes serve exactly the bundled bytes with the right types.
    bundled = {
        "index.html": b"<html><body>ok</body></html>",
        "app.css": b"body{}",
        "app.js": b"// js",
    }
    monkeypatch.setattr(hub_web, "_asset_bytes", lambda name: bundled[name])
    for path, content_type in (
        ("/", "text/html; charset=utf-8"),
        ("/app.css", "text/css; charset=utf-8"),
        ("/app.js", "text/javascript; charset=utf-8"),
    ):
        status, headers, body = _request(server, "GET", path)
        assert status == 200
        assert headers["Content-Type"] == content_type
        assert body == bundled[hub_web.ASSETS[path][0]]
    assert _request(server, "GET", "/app2.js")[0] == 404


def test_server_history_cursor_roundtrip(server, project_root):
    with AgentSync.open(project_root) as sync:
        for i in range(12):
            sync.publish_event(
                {"type": "finding_reported", "summary": f"e{i}"},
                author_kind="user",
            )
    project_id = hub.project_index([project_root])[0]["id"]
    base = f"/api/history?project={project_id}&kind=events&limit=5"
    seen = []
    cursor = None
    for _ in range(3):
        path = base + (f"&cursor={cursor}" if cursor else "")
        status, _, document = _json_request(server, path)
        assert status == 200
        seen.extend(item["event_id"] for item in document["items"])
        cursor = document["next_cursor"]
    assert seen == list(range(12, 0, -1))  # every event exactly once, newest first
    assert cursor is None
    # A cursor is bound to its kind and opaque-but-validated.
    status, _, document = _json_request(
        server, f"/api/history?project={project_id}&kind=tasks&cursor="
        + hub_web._encode_cursor("events", 8)
    )
    assert status == 400 and "error" in document
    assert _json_request(
        server, f"/api/history?project={project_id}&kind=events&cursor=abc"
    )[0] == 400
    assert _json_request(
        server, f"/api/history?project={project_id}&kind=events&limit=0"
    )[0] == 400
    assert _json_request(
        server, f"/api/history?project={project_id}&kind=events&limit=101"
    )[0] == 400
    assert _json_request(
        server, f"/api/history?project={project_id}&kind=events&limit=abc"
    )[0] == 400
    assert _json_request(
        server, f"/api/history?project={project_id}&kind=bogus"
    )[0] == 400
    assert _json_request(server, "/api/history?kind=events")[0] == 400
    assert _json_request(
        server, "/api/history?project=ffffffffffffffff&kind=events"
    )[0] == 404


def test_server_history_search_and_unavailable_project(server, project_root, tmp_path):
    with AgentSync.open(project_root) as sync:
        sync.publish_event(
            {"type": "finding_reported", "summary": "apple"}, author_kind="user"
        )
        sync.publish_event(
            {"type": "finding_reported", "summary": "banana needle"},
            author_kind="user",
        )
    broken = tmp_path / "config only"
    _make_config(broken)
    server.roots = [project_root, broken]
    index = hub.project_index(server.roots)
    good, bad = index[0]["id"], index[1]["id"]
    status, _, document = _json_request(
        server, f"/api/history?project={good}&kind=events&q=needle"
    )
    assert status == 200
    assert [item["summary"] for item in document["items"]] == ["banana needle"]
    # An unavailable database is a per-project 503, never a crash or a write.
    status, _, document = _json_request(
        server, f"/api/history?project={bad}&kind=events"
    )
    assert status == 503 and "error" in document
    assert not (broken / ".agent-sync" / "runtime").exists()
    overview = _json_request(server, "/api/overview")[2]
    assert [p["db_status"] for p in overview["projects"]] == ["ok", "missing"]


def test_server_leaves_database_untouched(project_root):
    with AgentSync.open(project_root) as sync:
        sync.register_session("claude-code", session_id="s1")
        sync.publish_event(
            {"type": "finding_reported", "summary": "committed"}, author_kind="user"
        )
    before = _runtime_state(project_root)
    assert before["files"] == {"state.db"}
    srv = hub_web.HubServer([project_root], 0)
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        project_id = hub.project_index([project_root])[0]["id"]
        for _ in range(3):
            assert _json_request(srv, "/api/overview")[0] == 200
            for kind in ("tasks", "sessions", "events"):
                assert _json_request(
                    srv, f"/api/history?project={project_id}&kind={kind}"
                )[0] == 200
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)
    after = _runtime_state(project_root)
    assert after["user_version"] == before["user_version"] == db.SCHEMA_VERSION
    assert after["size"] == before["size"]
    assert after["mtime"] == before["mtime"]
    assert after["files"] - before["files"] <= {"state.db-shm", "state.db-wal"}


def test_server_agent_text_is_sanitized_in_json(server, project_root):
    with AgentSync.open(project_root) as sync:
        sync.publish_event({
            "type": "finding_reported",
            "summary": "\x1b[31mRED\x1b[0m <script>alert(1)</script> Fertig ✓",
            "details": "x" * 5000,
        }, author_kind="user")
    _, _, document = _json_request(server, "/api/overview")
    serialized = json.dumps(document, ensure_ascii=False)
    assert "\x1b" not in serialized and "\\u001b" not in serialized
    assert "Fertig ✓" in serialized
    event = document["projects"][0]["activity"][0]
    assert "<script>alert(1)</script>" in event["summary"]  # inert data
    assert event["details"].endswith("... [truncated]")


# ---------------------------------------------------------------------------
# TASK-011D hardening: cursor bounds, per-server token, cached resolution,
# bounded delegation lock work
# ---------------------------------------------------------------------------


def test_overview_discovery_advances_in_bounded_batches(tmp_path, monkeypatch):
    from types import SimpleNamespace

    class Directory:
        visited = 0
        closed = False

        def __next__(self):
            self.visited += 1
            return SimpleNamespace(name="unrelated")

        def close(self):
            self.closed = True

    directory = Directory()
    monkeypatch.setattr(hub.os, "scandir", lambda path: directory)
    discovery = hub._WebLockDiscovery()
    try:
        limit = hub.WEB_LOCK_PROBE_LIMIT * 2
        assert discovery.refresh(tmp_path, {}) == {}
        assert directory.visited == limit
        assert discovery.refresh(tmp_path, {}) == {}
        assert directory.visited == limit * 2
    finally:
        discovery.close()
    assert directory.closed


def test_cursor_integer_bounds():
    assert hub_web.SQLITE_INT_MAX == 2**63 - 1
    assert hub_web._decode_cursor(
        "events", hub_web._encode_cursor("events", hub_web.SQLITE_INT_MAX)
    ) == hub_web.SQLITE_INT_MAX
    for bad in (hub_web.SQLITE_INT_MAX + 1, 2**64, 10**40):
        for kind in ("events", "tasks"):
            with pytest.raises(ValidationError):
                hub_web._decode_cursor(kind, hub_web._encode_cursor(kind, bad))


def test_server_oversized_cursor_is_400_and_server_survives(server, project_root):
    project_id = hub.project_index([project_root])[0]["id"]
    for kind in ("events", "tasks"):
        cursor = hub_web._encode_cursor(kind, 2**63)
        status, _, document = _json_request(
            server,
            f"/api/history?project={project_id}&kind={kind}&cursor={cursor}",
        )
        assert status == 400 and "error" in document
    # The connection was refused cleanly; the server keeps serving.
    assert _json_request(server, "/api/overview")[0] == 200


def test_server_api_requires_token(server, project_root):
    project_id = hub.project_index([project_root])[0]["id"]
    history = f"/api/history?project={project_id}&kind=events"
    for path in ("/api/overview", history):
        status, _, document = _json_request(server, path, with_token=False)
        assert status == 401 and "error" in document
        status, _, document = _json_request(
            server, path, headers={hub_web.TOKEN_HEADER: "not-the-token"}
        )
        assert status == 401 and "error" in document
        assert _json_request(server, path)[0] == 200
    # A non-ASCII header value is a clean 401, never a traceback.
    assert _request(
        server, "GET", "/api/overview", {hub_web.TOKEN_HEADER: "tökén"}
    )[0] == 401


def test_server_token_is_fresh_per_server_and_never_leaks(server, project_root):
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", server.token)
    other = hub_web.HubServer([project_root], 0)
    try:
        assert other.token != server.token
    finally:
        other.server_close()
    with AgentSync.open(project_root) as sync:
        sync.publish_event(
            {"type": "finding_reported", "summary": "leak check"},
            author_kind="user",
        )
    project_id = hub.project_index([project_root])[0]["id"]
    for path in (
        "/api/overview",
        f"/api/history?project={project_id}&kind=events",
    ):
        status, headers, body = _request(server, "GET", path)
        assert status == 200
        assert server.token.encode("ascii") not in body
        assert not any(server.token in value for value in headers.values())


def test_server_assets_do_not_require_token(server, monkeypatch):
    monkeypatch.setattr(hub_web, "_asset_bytes", lambda name: b"/* asset */")
    for path in ("/", "/app.css", "/app.js"):
        assert _request(server, "GET", path, with_token=False)[0] == 200


def test_app_js_refreshes_on_hash_token_change():
    """L2: a pasted #t= fragment refreshes the open tab without a reload."""
    source = hub_web._asset_bytes("app.js").decode("utf-8")
    assert 'addEventListener("hashchange"' in source
    assert "bootstrapToken" in source
    # The bundle stays text-only: untrusted text never becomes markup.
    assert ".innerHTML" not in source


NODE = shutil.which("node")


def _run_node_hub_script(tmp_path: Path, name: str, script: str) -> None:
    """Run a Node behavior script against the real bundled app.js."""
    app_path = tmp_path / "app.js"
    app_path.write_text(
        hub_web._asset_bytes("app.js").decode("utf-8"), encoding="utf-8"
    )
    script_path = tmp_path / name
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(script_path), str(app_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


OPEN_ROW_STATE_TEST = r'''
"use strict";
/* Behavior test for the hub open-row state logic (TASK-041), extracted from
 * the marked block in app.js and evaluated in an isolated vm context. */
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const appPath = process.argv[2];
assert(appPath, "usage: node state.js /path/to/app.js");
const source = fs.readFileSync(appPath, "utf8");

const BEGIN = "// BEGIN OPEN-ROWS-STATE";
const END = "// END OPEN-ROWS-STATE";
const start = source.indexOf(BEGIN);
const stop = source.indexOf(END);
assert(start >= 0 && stop > start, "OPEN-ROWS-STATE markers missing from app.js");
const block = source.slice(start + BEGIN.length, stop);
const api = vm.runInNewContext(
  block + "\n;({ rowKey: rowKey, isRowOpen: isRowOpen, rememberRow: rememberRow," +
  " OPEN_ROWS_MAX: OPEN_ROWS_MAX, size: function () { return openRows.size; } })",
  {}
);

// Keys include project, section and record ID: the same record in two places
// or two projects is a different row; a missing record ID has no key at all.
const a = api.rowKey("p1", "overview/sessions", "s1");
assert.strictEqual(a, api.rowKey("p1", "overview/sessions", "s1"));
assert.notStrictEqual(a, api.rowKey("p2", "overview/sessions", "s1"));
assert.notStrictEqual(a, api.rowKey("p1", "overview/activity", "s1"));
assert.notStrictEqual(a, api.rowKey("p1", "history/events", "s1"));
assert.strictEqual(api.rowKey("p1", "overview/sessions", null), null);
assert.strictEqual(api.rowKey("p1", "overview/sessions", ""), null);
assert.strictEqual(api.rowKey(null, "overview/sessions", "s1"), null);

// New rows are closed; opening and closing is remembered.
assert.strictEqual(api.isRowOpen(a), false);
assert.strictEqual(api.isRowOpen(null), false);
api.rememberRow(a, true);
assert.strictEqual(api.isRowOpen(a), true);
api.rememberRow(a, false);
assert.strictEqual(api.isRowOpen(a), false);
api.rememberRow(null, true);
assert.strictEqual(api.size(), 0);

// Only open rows are remembered, the set is bounded, and re-opening an
// already open row refreshes it without growing the set.
const cap = api.OPEN_ROWS_MAX;
assert(Number.isInteger(cap) && cap > 0, "OPEN_ROWS_MAX must be a positive integer");
for (let i = 0; i <= cap + 20; i += 1) {
  api.rememberRow(api.rowKey("p", "s", "r" + i), true);
}
assert.strictEqual(api.size(), cap, "open keys must stay bounded");
assert.strictEqual(api.isRowOpen(api.rowKey("p", "s", "r0")), false,
  "the oldest open keys must be evicted");
assert.strictEqual(api.isRowOpen(api.rowKey("p", "s", "r" + (cap + 20))), true,
  "the newest open key must be remembered");
api.rememberRow(api.rowKey("p", "s", "r" + (cap + 20)), true);
assert.strictEqual(api.size(), cap, "re-opening an open row must not grow the set");

// Closing keys shrinks the remembered set.
for (let i = 0; i <= cap + 20; i += 1) {
  api.rememberRow(api.rowKey("p", "s", "r" + i), false);
}
assert.strictEqual(api.size(), 0, "closing every row must empty the set");

console.log("open-row state logic ok");
'''


HUB_ROW_BEHAVIOR_TEST = r'''
"use strict";
/* Behavior test for the hub frontend (TASK-041): runs the real app.js in a
 * small purpose-built DOM fake, polls the fake API, toggles rows, and checks
 * expanded state, focus and scroll across rebuilds. Node built-ins only. */
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const appPath = process.argv[2];
assert(appPath, "usage: node harness.js /path/to/app.js");
const source = fs.readFileSync(appPath, "utf8");

let activeElement = null;

function allDescendants(node, out) {
  for (const child of node.children) {
    if (child.nodeType === 1) { out.push(child); allDescendants(child, out); }
  }
  return out;
}

function allText(node) {
  let text = node._text || "";
  for (const child of node.children) text += allText(child);
  return text;
}

class FakeText {
  constructor(text) {
    this.nodeType = 3; this._text = String(text); this.parentNode = null;
  }
}

class FakeElement {
  constructor(tagName) {
    this.nodeType = 1;
    this.tagName = String(tagName).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = Object.create(null);
    this.dataset = {};
    this.listeners = Object.create(null);
    this.className = "";
    this._text = "";
    this.disabled = false;
    this.hidden = false;
    this.tabIndex = -1;
    this.value = "";
    this._open = false;
  }
  get textContent() { return this._text; }
  set textContent(value) {
    this._text = value == null ? "" : String(value);
    this.children = [];
  }
  get firstChild() { return this.children.length ? this.children[0] : null; }
  append() {
    for (const raw of arguments) {
      if (raw == null) continue;
      const node = typeof raw === "string" || typeof raw === "number" ? new FakeText(raw) : raw;
      if (node.parentNode) {
        const siblings = node.parentNode.children;
        const index = siblings.indexOf(node);
        if (index >= 0) siblings.splice(index, 1);
      }
      node.parentNode = this;
      this.children.push(node);
    }
  }
  replaceChildren() {
    const old = allDescendants(this, []);
    this._text = "";
    this.children = [];
    if (activeElement && old.includes(activeElement)) activeElement = null;
    for (const node of old) node.parentNode = null;
    this.append.apply(this, arguments);
  }
  setAttribute(name, value) { this.attributes[String(name)] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }
  addEventListener(type, listener) {
    (this.listeners[type] || (this.listeners[type] = [])).push(listener);
  }
  dispatchEvent(event) {
    (this.listeners[event.type] || []).forEach((listener) => listener.call(this, event));
    return true;
  }
  dispatch(type) {
    this.dispatchEvent({
      type, target: this, preventDefault() {}, stopPropagation() {},
    });
  }
  focus() { activeElement = this; }
  contains(node) {
    if (!node) return false;
    if (node === this) return true;
    return this.children.some((child) => child.nodeType === 1 && child.contains(node));
  }
  get open() { return this._open; }
  set open(value) {
    value = !!value;
    if (value === this._open) return;
    this._open = value;
    this.dispatch("toggle");
  }
}

// ---- The fixed elements index.html gives app.js ----
const byId = {};
function element(tag, id) {
  const el = new FakeElement(tag);
  if (id) byId[id] = el;
  return el;
}

const document = new FakeElement("#document");
element("div", "conn-badge");
element("div", "conn-detail");
element("select", "project-select");
element("p", "project-meta");
element("div", "overview");
element("p", "overview-note");
element("div", "history-panel");
element("form", "search-form");
element("input", "search-input");
element("button", "search-button");
element("button", "search-clear");
element("nav", "pager");
element("button", "page-prev");
element("button", "page-next");
element("span", "pager-status");
element("div", "announcer");

const tabs = ["tasks", "sessions", "events"].map((kind) => {
  const tab = element("button", "tab-" + kind);
  tab.dataset.kind = kind;
  return tab;
});

document.readyState = "complete";
document.hidden = false;
Object.defineProperty(document, "activeElement", { get() { return activeElement; } });
document.createElement = (tag) => new FakeElement(tag);
document.getElementById = (id) => byId[id] || null;
document.querySelectorAll = (selector) =>
  String(selector).indexOf("history-tabs") >= 0 ? tabs : [];
document.querySelector = (selector) => document.querySelectorAll(selector)[0] || null;

const window = {
  location: { hash: "" },
  listeners: Object.create(null),
  addEventListener(type, listener) {
    (this.listeners[type] || (this.listeners[type] = [])).push(listener);
  },
  dispatch(type) {
    (this.listeners[type] || []).forEach((listener) => listener({ type }));
  },
  pageXOffset: 0,
  pageYOffset: 0,
  scrollTo(x, y) { this.pageXOffset = x; this.pageYOffset = y; },
};

// ---- Fake API ----
function clone(value) { return JSON.parse(JSON.stringify(value)); }

function session(sessionId, model) {
  return {
    session_id: sessionId, agent: "claude-code", agent_label: "claude-code",
    model, state: "active_unconfirmed",
    started_at: "2026-01-01T00:00:00Z", ended_at: null,
    last_activity: "2026-01-01T00:01:00Z", cursor: 1, notified: 0,
    unseen: 0, edit_count: 2, worktrees_touched: [],
  };
}
function delegation(id, state, task) {
  return { id, state, task, report: null, review: null };
}
function activity(eventId, summary, details) {
  return {
    event_id: eventId, type: "task_completed", summary, details: details || "",
    timestamp: "2026-01-01T00:02:00Z", author: { kind: "user" },
    references: [], changed_files: [],
  };
}
function project(id, root) {
  return {
    id, root, roots: [root], db_status: "ok", error: null, revision: 1,
    sessions: [], delegations: [], activity: [],
  };
}

const p1 = project("p1", "C:/one");
p1.sessions = [session("s1", "m1")];
p1.delegations = [delegation("d1", "started_lock_held", "Docs/Tasks/T.md")];
p1.activity = [activity(10, "first event")];

const p2 = project("p2", "C:/two");
p2.sessions = [session("s1", "other")];
p2.delegations = [];
p2.activity = [];

const overviewDoc = { projects: [p1, p2] };

const historyState = {
  tasks: { items: [], next_cursor: null },
  sessions: { items: [], next_cursor: null },
  events: {
    items: [activity(10, "first event"), activity(9, "older event")],
    next_cursor: null,
  },
};

function fakeFetch(url) {
  const target = String(url);
  if (target.indexOf("/api/overview") === 0) {
    return Promise.resolve({
      ok: true, status: 200, json: () => Promise.resolve(clone(overviewDoc)),
    });
  }
  if (target.indexOf("/api/history") === 0) {
    const params = new URLSearchParams(target.split("?")[1] || "");
    const page = clone(historyState[params.get("kind")] || { items: [], next_cursor: null });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(page) });
  }
  return Promise.reject(new Error("unexpected fetch: " + target));
}

// ---- Run the real script ----
const sandbox = {
  window, document, fetch: fakeFetch,
  setInterval: () => 1, clearInterval: () => {},
  setTimeout, clearTimeout, URLSearchParams, console,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: appPath });

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function settle() { await tick(); await tick(); }
async function poll() {
  document.dispatch("visibilitychange");
  await settle();
}

// ---- Helpers ----
function key(projectId, section, recordId) {
  return JSON.stringify([String(projectId), section, String(recordId)]);
}
function rowByKey(container, rowKey) {
  return allDescendants(container, []).find(
    (el) => el.tagName === "DETAILS" && el.dataset.rowKey === rowKey
  ) || null;
}
function summaryOf(row) {
  return row.children.find(
    (child) => child.nodeType === 1 && child.tagName === "SUMMARY"
  ) || null;
}
function mustRow(container, rowKey, where) {
  const row = rowByKey(container, rowKey);
  assert(row, "missing row " + rowKey + " in " + where);
  return row;
}
function clickTab(kind) {
  const tab = tabs.find((item) => item.dataset.kind === kind);
  assert(tab, "no tab " + kind);
  tab.dispatch("click");
}
function selectProject(projectId) {
  const select = byId["project-select"];
  select.value = projectId;
  select.dispatch("change");
}

async function main() {
  await settle();
  const overview = byId.overview;

  // A session row starts closed. Opening it, then changing its content and
  // moving it (a newer row is inserted first), keeps it open.
  const s1Key = key("p1", "overview/sessions", "s1");
  const s1Row = mustRow(overview, s1Key, "initial overview");
  assert.strictEqual(s1Row.open, false, "a new session row must start closed");
  s1Row.open = true;
  overviewDoc.projects[0].sessions = [session("s0", "new"), session("s1", "m2")];
  overviewDoc.projects[0].revision = 2;
  await poll();
  const movedS1 = mustRow(overview, s1Key, "overview after session change");
  assert.notStrictEqual(movedS1, s1Row, "the row should have been rebuilt");
  assert.strictEqual(movedS1.open, true, "an open session row must survive a poll");
  assert(allText(movedS1).indexOf("m2") >= 0, "the refreshed content must be shown");
  assert.strictEqual(
    mustRow(overview, key("p1", "overview/sessions", "s0"), "overview").open,
    false, "a newly inserted row must start closed"
  );

  // Closing it keeps it closed across a reset poll.
  movedS1.open = false;
  overviewDoc.projects[0].revision = 3;
  await poll();
  assert.strictEqual(
    mustRow(overview, s1Key, "overview after close").open, false,
    "a closed session row must stay closed"
  );

  // Delegation rows behave the same way.
  const d1Key = key("p1", "overview/delegations", "d1");
  mustRow(overview, d1Key, "overview").open = true;
  overviewDoc.projects[0].delegations = [
    delegation("d2", "not_started", "newer"),
    delegation("d1", "ended", "Docs/Tasks/T.md"),
  ];
  overviewDoc.projects[0].revision = 4;
  await poll();
  assert.strictEqual(mustRow(overview, d1Key, "overview").open, true,
    "an open delegation row must survive a poll");
  assert.strictEqual(
    mustRow(overview, key("p1", "overview/delegations", "d2"), "overview").open,
    false, "a new delegation row must start closed"
  );

  // Activity rows: same story with events moving down the list.
  const eventKey = key("p1", "overview/activity", 10);
  mustRow(overview, eventKey, "overview").open = true;
  overviewDoc.projects[0].activity = [
    activity(11, "newer event"), activity(10, "changed event", "more details"),
  ];
  overviewDoc.projects[0].revision = 5;
  await poll();
  const eventRowNow = mustRow(overview, eventKey, "overview");
  assert.strictEqual(eventRowNow.open, true, "an open activity row must survive a poll");
  assert(allText(eventRowNow).indexOf("changed event") >= 0, "its content must refresh");
  assert.strictEqual(
    mustRow(overview, key("p1", "overview/activity", 11), "overview").open,
    false, "a new activity row must start closed"
  );

  // Focus on a summary and the page scroll both survive the rebuild.
  const summary = summaryOf(eventRowNow);
  assert(summary, "activity row has no summary");
  summary.focus();
  window.pageYOffset = 240;
  window.pageXOffset = 0;
  overviewDoc.projects[0].activity[1].details = "changed again";
  overviewDoc.projects[0].revision = 6;
  await poll();
  const focusedRow = mustRow(overview, eventKey, "overview after focus poll");
  assert.strictEqual(document.activeElement, summaryOf(focusedRow),
    "keyboard focus on the summary must be restored");
  assert.strictEqual(window.pageYOffset, 240, "the scroll position must be restored");

  // Two projects keep separate state for the same record ID.
  selectProject("p2");
  const p2Key = key("p2", "overview/sessions", "s1");
  const p2Row = mustRow(overview, p2Key, "p2 overview");
  assert.strictEqual(p2Row.open, false, "another project's row starts closed");
  p2Row.open = true;
  selectProject("p1");
  assert.strictEqual(
    mustRow(overview, s1Key, "p1 overview again").open, false,
    "p1 keeps its own closed state"
  );
  selectProject("p2");
  assert.strictEqual(mustRow(overview, p2Key, "p2 overview again").open, true,
    "p2 keeps its own open state");
  selectProject("p1");

  // History: load events on demand. The same record must have independent
  // state from the overview, and a poll with unchanged history must not
  // rebuild the history panel.
  clickTab("events");
  await settle();
  const historyPanel = byId["history-panel"];
  const historyKey = key("p1", "history/events", 10);
  const historyRow = mustRow(historyPanel, historyKey, "history");
  assert.strictEqual(historyRow.open, false,
    "history state is separate from the overview's open activity row");
  assert.strictEqual(mustRow(overview, eventKey, "overview").open, true,
    "the overview activity row is still open");

  const panelBefore = historyPanel.firstChild;
  const rowBefore = historyRow;
  await poll();
  assert.strictEqual(historyPanel.firstChild, panelBefore,
    "a poll with unchanged history must not rebuild the panel");
  assert.strictEqual(rowByKey(historyPanel, historyKey), rowBefore,
    "the history row element must be untouched");

  // Opening a history row and changing the history content (a tab refresh,
  // not a poll) keeps it open and preserves its separate state.
  historyRow.open = true;
  historyState.events.items = [
    activity(12, "newest event"),
    activity(10, "changed event"),
    activity(9, "older event"),
  ];
  clickTab("events");
  await settle();
  const historyAfter = mustRow(historyPanel, historyKey, "history after refresh");
  assert.notStrictEqual(historyAfter, historyRow, "history was expected to rebuild");
  assert.strictEqual(historyAfter.open, true,
    "an open history row must survive a content refresh");
  assert.strictEqual(
    mustRow(historyPanel, key("p1", "history/events", 12), "history").open,
    false, "a new history row must start closed"
  );

  // Closing the overview's activity row must not close the same record's
  // history row.
  mustRow(overview, eventKey, "overview").open = false;
  await poll();
  assert.strictEqual(mustRow(historyPanel, historyKey, "history").open, true,
    "overview and history keep separate state");
  historyAfter.open = false;
  assert.strictEqual(mustRow(historyPanel, historyKey, "history").open, false);

  console.log("hub row state behavior ok");
}

main().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
'''


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_app_js_open_row_state_logic_in_node(tmp_path):
    """TASK-041: keys are stable and independent; open keys are bounded."""
    _run_node_hub_script(tmp_path, "open_row_state.js", OPEN_ROW_STATE_TEST)


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_app_js_keeps_rows_open_across_polls_in_node(tmp_path):
    """TASK-041: expanded rows, focus and scroll survive refreshes."""
    _run_node_hub_script(tmp_path, "hub_row_behavior.js", HUB_ROW_BEHAVIOR_TEST)


LIVE_PROGRESS_RENDER_TEST = r'''
"use strict";
/* TASK-053 rendering behavior: runs the real app.js in a small DOM fake and
 * checks the delegation head ("<Title> · <id>"), the compact live-progress
 * and milestone lines, and that untrusted strings stay text, never markup.
 * Node built-ins only. */
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const appPath = process.argv[2];
assert(appPath, "usage: node live_render.js /path/to/app.js");
const source = fs.readFileSync(appPath, "utf8");

let activeElement = null;

function allDescendants(node, out) {
  for (const child of node.children) {
    if (child.nodeType === 1) { out.push(child); allDescendants(child, out); }
  }
  return out;
}
function allText(node) {
  let text = node._text || "";
  for (const child of node.children) text += allText(child);
  return text;
}
function hasClass(el, name) {
  return String(el.className || "").split(/\s+/).indexOf(name) >= 0;
}

class FakeText {
  constructor(text) {
    this.nodeType = 3; this._text = String(text); this.parentNode = null;
  }
}

class FakeElement {
  constructor(tagName) {
    this.nodeType = 1;
    this.tagName = String(tagName).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = Object.create(null);
    this.dataset = {};
    this.listeners = Object.create(null);
    this.className = "";
    this._text = "";
    this.disabled = false;
    this.hidden = false;
    this.tabIndex = -1;
    this.value = "";
    this._open = false;
  }
  get textContent() { return this._text; }
  set textContent(value) {
    this._text = value == null ? "" : String(value);
    this.children = [];
  }
  get firstChild() { return this.children.length ? this.children[0] : null; }
  append() {
    for (const raw of arguments) {
      if (raw == null) continue;
      const node = typeof raw === "string" || typeof raw === "number" ? new FakeText(raw) : raw;
      if (node.parentNode) {
        const siblings = node.parentNode.children;
        const index = siblings.indexOf(node);
        if (index >= 0) siblings.splice(index, 1);
      }
      node.parentNode = this;
      this.children.push(node);
    }
  }
  replaceChildren() {
    const old = allDescendants(this, []);
    this._text = "";
    this.children = [];
    if (activeElement && old.includes(activeElement)) activeElement = null;
    for (const node of old) node.parentNode = null;
    this.append.apply(this, arguments);
  }
  setAttribute(name, value) { this.attributes[String(name)] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }
  addEventListener(type, listener) {
    (this.listeners[type] || (this.listeners[type] = [])).push(listener);
  }
  dispatchEvent(event) {
    (this.listeners[event.type] || []).forEach((listener) => listener.call(this, event));
    return true;
  }
  dispatch(type) {
    this.dispatchEvent({ type, target: this, preventDefault() {}, stopPropagation() {} });
  }
  focus() { activeElement = this; }
  contains(node) {
    if (!node) return false;
    if (node === this) return true;
    return this.children.some((child) => child.nodeType === 1 && child.contains(node));
  }
  get open() { return this._open; }
  set open(value) {
    value = !!value;
    if (value === this._open) return;
    this._open = value;
    this.dispatch("toggle");
  }
}

// ---- The fixed elements index.html gives app.js ----
const byId = {};
function element(tag, id) {
  const el = new FakeElement(tag);
  if (id) byId[id] = el;
  return el;
}
const document = new FakeElement("#document");
element("div", "conn-badge");
element("div", "conn-detail");
element("select", "project-select");
element("p", "project-meta");
element("div", "overview");
element("p", "overview-note");
element("div", "history-panel");
element("form", "search-form");
element("input", "search-input");
element("button", "search-button");
element("button", "search-clear");
element("nav", "pager");
element("button", "page-prev");
element("button", "page-next");
element("span", "pager-status");
element("div", "announcer");
const tabs = ["tasks", "sessions", "events"].map((kind) => {
  const tab = element("button", "tab-" + kind);
  tab.dataset.kind = kind;
  return tab;
});
document.readyState = "complete";
document.hidden = false;
Object.defineProperty(document, "activeElement", { get() { return activeElement; } });
document.createElement = (tag) => new FakeElement(tag);
document.getElementById = (id) => byId[id] || null;
document.querySelectorAll = (selector) =>
  String(selector).indexOf("history-tabs") >= 0 ? tabs : [];
document.querySelector = (selector) => document.querySelectorAll(selector)[0] || null;
const window = {
  location: { hash: "" },
  listeners: Object.create(null),
  addEventListener(type, listener) {
    (this.listeners[type] || (this.listeners[type] = [])).push(listener);
  },
  dispatch(type) {
    (this.listeners[type] || []).forEach((listener) => listener({ type }));
  },
  pageXOffset: 0, pageYOffset: 0,
  scrollTo(x, y) { this.pageXOffset = x; this.pageYOffset = y; },
};

// ---- Fake API: one project, four delegations ----
function clone(value) { return JSON.parse(JSON.stringify(value)); }
function delegation(extra) {
  return Object.assign({
    id: "d1", state: "started_lock_held", task: "Docs/Tasks/T.md",
    report: null, review: null, title: null, milestone: null, live_progress: null,
  }, extra);
}
const overviewDoc = { projects: [{
  id: "p1", root: "C:/one", roots: ["C:/one"], db_status: "ok", error: null,
  revision: 1, sessions: [], activity: [],
  delegations: [
    delegation({
      id: "d1", title: "Live progress display",
      live_progress: {
        turns: 7, edited_files_count: 3, last_tool: "Bash",
        last_detail: "python -m pytest tests", phase: "testing", clipped_tail: false,
      },
      milestone: {
        summary: "parser done", phase: "implementing",
        timestamp: "2026-12-09T10:00:00Z", event_id: 5,
      },
    }),
    delegation({ id: "d2", state: "ended", task: "Docs/Tasks/U.md" }),
    delegation({
      id: "d3", title: "<img src=x onerror=alert(1)>",
      live_progress: {
        turns: 2, edited_files_count: 0, last_tool: "Read",
        last_detail: "<script>alert(1)</script>", phase: "exploring", clipped_tail: true,
      },
      milestone: { summary: "<b>bold</b> claim", phase: null,
                   timestamp: "2026-12-09T10:00:00Z", event_id: 6 },
    }),
    delegation({
      id: "d4",
      live_progress: {
        turns: 1, edited_files_count: 1, last_tool: "Read",
        last_detail: "a.py", phase: "exploring", clipped_tail: true,
      },
    }),
  ],
}] };
function fakeFetch(url) {
  const target = String(url);
  if (target.indexOf("/api/overview") === 0) {
    return Promise.resolve({
      ok: true, status: 200, json: () => Promise.resolve(clone(overviewDoc)),
    });
  }
  if (target.indexOf("/api/history") === 0) {
    return Promise.resolve({
      ok: true, status: 200, json: () => Promise.resolve({ items: [], next_cursor: null }),
    });
  }
  return Promise.reject(new Error("unexpected fetch: " + target));
}

const sandbox = {
  window, document, fetch: fakeFetch,
  setInterval: () => 1, clearInterval: () => {},
  setTimeout, clearTimeout, URLSearchParams, console,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: appPath });

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function settle() { await tick(); await tick(); }
function key(projectId, section, recordId) {
  return JSON.stringify([String(projectId), section, String(recordId)]);
}
function mustRow(container, rowKey) {
  const row = allDescendants(container, []).find(
    (el) => el.tagName === "DETAILS" && el.dataset.rowKey === rowKey
  );
  assert(row, "missing row " + rowKey);
  return row;
}
function summaryOf(row) {
  return row.children.find(
    (child) => child.nodeType === 1 && child.tagName === "SUMMARY"
  );
}
function liveLines(row) {
  return allDescendants(row, []).filter((el) => hasClass(el, "row-live"));
}

async function main() {
  await settle();
  const overview = byId.overview;

  // Titled head: "<Title> · <id>", id still visible for wait/review.
  const d1 = mustRow(overview, key("p1", "overview/delegations", "d1"));
  const head1 = allText(summaryOf(d1));
  assert(head1.indexOf("Live progress display · d1") >= 0,
    "titled head must read '<Title> · <id>': " + head1);
  const lines1 = liveLines(d1);
  assert.strictEqual(lines1.length, 2, "progress line plus milestone line");
  assert.strictEqual(lines1[0].textContent,
    "testing · 7 turns · 3 edits · last: Bash python -m pytest tests");
  assert(lines1[1].textContent.indexOf("milestone (self-reported): parser done") >= 0);
  assert(lines1[1].textContent.indexOf("[implementing]") >= 0);
  assert(hasClass(lines1[1], "row-live--milestone"));

  // Untitled, ended delegation: plain id head, no live lines at all.
  const d2 = mustRow(overview, key("p1", "overview/delegations", "d2"));
  const head2 = allText(summaryOf(d2));
  assert(head2.indexOf("d2") >= 0, "id must stay visible without a title");
  assert(head2.indexOf("·") < 0, "no title separator without a title");
  assert.strictEqual(liveLines(d2).length, 0, "ended rows show no live lines");

  // Hostile strings stay text: rendered literally, never as elements.
  const d3 = mustRow(overview, key("p1", "overview/delegations", "d3"));
  const text3 = allText(d3);
  assert(text3.indexOf("<img src=x onerror=alert(1)>") >= 0, "title rendered as text");
  assert(text3.indexOf("<script>alert(1)</script>") >= 0, "detail rendered as text");
  assert(text3.indexOf("<b>bold</b> claim") >= 0, "milestone rendered as text");
  assert(text3.indexOf("d3") >= 0, "id visible even with a hostile title");
  assert(allDescendants(overview, []).every(
    (el) => el.tagName !== "IMG" && el.tagName !== "SCRIPT" && el.tagName !== "B"
  ), "untrusted text must never become markup");
  assert(liveLines(d3)[0].textContent.indexOf("tail only") >= 0,
    "a clipped tail is labelled");

  // Singular counts and no milestone line when there is no milestone.
  const d4 = mustRow(overview, key("p1", "overview/delegations", "d4"));
  const lines4 = liveLines(d4);
  assert.strictEqual(lines4.length, 1);
  assert.strictEqual(lines4[0].textContent,
    "exploring · 1 turn · 1 edit · last: Read a.py · tail only");
  const headSpan = summaryOf(d4).children.find(
    (child) => child.nodeType === 1 && hasClass(child, "row-id")
  );
  assert.strictEqual(headSpan.textContent, "d4", "untitled head is the plain id");
  assert(!hasClass(headSpan, "row-id--titled"));

  console.log("live progress rendering ok");
}

main().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
'''


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_app_js_renders_title_and_live_progress_in_node(tmp_path):
    """TASK-053: <Title> · <id>, compact progress/milestone lines, text-only."""
    _run_node_hub_script(tmp_path, "live_progress_render.js", LIVE_PROGRESS_RENDER_TEST)


def test_app_js_live_progress_is_text_only():
    """TASK-053: the new head/progress rendering exists and stays text-only."""
    source = hub_web._asset_bytes("app.js").decode("utf-8")
    assert "delegationHead" in source
    assert "liveProgressLines" in source
    assert "row-live" in source
    assert ".innerHTML" not in source
    css = hub_web._asset_bytes("app.css").decode("utf-8")
    assert ".row-live" in css
    assert ".row-id--titled" in css


def test_app_js_keeps_open_state_in_memory_only():
    source = hub_web._asset_bytes("app.js").decode("utf-8")
    assert "BEGIN OPEN-ROWS-STATE" in source
    assert "localStorage" not in source
    assert "sessionStorage" not in source


def test_server_close_snapshots_cache_against_concurrent_insertion(project_root):
    """L1: /api/history caches its root resolution without the overview lock,
    so server_close must iterate a snapshot of the cache, not a live view."""
    srv = hub_web.HubServer([project_root], 0)
    entered = threading.Event()
    release = threading.Event()

    class BlockingDiscovery(hub._WebLockDiscovery):
        def close(self):
            entered.set()
            release.wait(10)
            super().close()

    first = BlockingDiscovery()
    cache = srv.cache = {"slow": first, "last": hub._WebLockDiscovery()}
    errors = []

    def close_server():
        try:
            srv.server_close()
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    thread = threading.Thread(target=close_server, daemon=True)
    thread.start()
    try:
        assert entered.wait(5)
        # A concurrent /api/history resolution lands while close iterates.
        cache["resolution"] = (None, None)
        release.set()
        thread.join(10)
    finally:
        release.set()
        thread.join(10)
        srv.server_close()
    assert errors == []


def test_server_resolution_is_cached_across_polls(server, project_root, monkeypatch):
    project_id = hub.project_index([project_root])[0]["id"]
    calls = []
    real = paths._main_worktree_root

    def counting(root):
        calls.append(root)
        return real(root)

    monkeypatch.setattr(paths, "_main_worktree_root", counting)
    # Start without the process-wide git cache so the hub's own resolution shows.
    monkeypatch.setattr(paths, "_MAIN_ROOTS", {})
    for _ in range(3):
        assert _json_request(server, "/api/overview")[0] == 200
        assert _json_request(
            server, f"/api/history?project={project_id}&kind=events"
        )[0] == 200
    # One resolution for the server's lifetime; polls and history reuse it.
    assert len(calls) == 1


def test_server_resolution_refreshes_when_roots_change(server, project_root, tmp_path):
    other = tmp_path / "other"
    _make_config(other)
    assert len(_json_request(server, "/api/overview")[2]["projects"]) == 1
    server.roots = [project_root, other]
    document = _json_request(server, "/api/overview")[2]
    assert len(document["projects"]) == 2
    assert document["projects"][1]["db_status"] == "missing"


def test_resolution_cache_tracks_db_override(sync, project_root, tmp_path, monkeypatch):
    cache: dict = {}
    assert hub.web_overview([project_root], cache=cache)["db_override"] is False
    other = tmp_path / "other"
    _make_config(other)
    monkeypatch.setenv(
        "AGENT_SYNC_DB",
        str(project_root / ".agent-sync" / "runtime" / "state.db"),
    )
    document = hub.web_overview([project_root, other], cache=cache)
    assert document["db_override"] is True
    assert len(document["projects"]) == 1


def test_overview_lock_work_bounded_and_live_state_fresh(
    sync, project_root, monkeypatch
):
    # A large historical lock directory: 150 released ("ended") locks.
    directory = project_root / ".agent-sync" / "runtime" / "delegations"
    directory.mkdir(parents=True, exist_ok=True)
    old = time.time() - 3600
    for i in range(150):
        path = directory / f"{i:012x}.lock"
        path.write_bytes(b"started")
        os.utime(path, (old - i, old - i))
    live = completion.new_id()
    probes = []
    real = hub._lock_state

    def counting(path):
        probes.append(path)
        return real(path)

    cache: dict = {}
    with completion.running(project_root, live):
        sync.publish_event({
            "type": "task_completed", "summary": "live report",
            "references": [f"delegation:{live}"],
        }, author_kind="user")
        with monkeypatch.context() as m:
            m.setattr(hub, "_lock_state", counting)
            first = hub.web_overview([project_root], cache=cache)["projects"][0]
            assert len(probes) <= hub.WEB_LOCK_PROBE_LIMIT
            # The live (newest) lock is probed and ranked first even with
            # a cold 150-file backlog.
            assert first["delegations"][0]["id"] == live
            assert first["delegations"][0]["state"] == "started_lock_held"
            # The backlog drains within the per-poll budget, newest first.
            for _ in range(4):
                probes.clear()
                hub.web_overview([project_root], cache=cache)
                assert len(probes) <= hub.WEB_LOCK_PROBE_LIMIT
            probes.clear()
            hub.web_overview([project_root], cache=cache)
            # Steady state: only the live lock is re-probed; released
            # history is remembered and never opened again.
            assert len(probes) == 1
    # The held->released transition is visible without any new event.
    probes.clear()
    after = hub.web_overview([project_root], cache=cache)["projects"][0]
    row = next(d for d in after["delegations"] if d["id"] == live)
    assert row["state"] == "ended"
    probes.clear()
    hub.web_overview([project_root], cache=cache)
    assert probes == []  # every lock is final now


# ---------------------------------------------------------------------------
# serve() lifecycle and the --serve CLI
# ---------------------------------------------------------------------------


def test_serve_prints_url_ctrl_c_exits_zero(project_root, monkeypatch, capsys):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(hub_web.HubServer, "serve_forever", interrupted)
    opened = []
    monkeypatch.setattr(hub_web.webbrowser, "open", lambda url: opened.append(url))
    assert hub_web.serve([project_root], open_browser=True) == 0
    out = capsys.readouterr().out
    match = re.search(r"http://127\.0\.0\.1:(\d+)/#t=([A-Za-z0-9_-]+)", out)
    assert match and "Ctrl+C" in out
    # The browser is launched with the full fragment URL (the bootstrap).
    assert opened == [match.group(0)]
    # The listener was closed: the port is free again.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", int(match.group(1))))


def test_serve_no_open_and_bad_port(project_root, monkeypatch, capsys):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(hub_web.HubServer, "serve_forever", interrupted)

    def forbidden(url):
        raise AssertionError("--no-open must not launch a browser")

    monkeypatch.setattr(hub_web.webbrowser, "open", forbidden)
    assert hub_web.serve([project_root], open_browser=False) == 0
    with pytest.raises(ValidationError):
        hub_web.serve([project_root], port=-1)
    with pytest.raises(ValidationError):
        hub_web.serve([project_root], port=65536)


def test_serve_fixed_port_in_use_is_an_error(project_root):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        port = taken.getsockname()[1]
        with pytest.raises(AgentSyncError, match="cannot bind"):
            hub_web.serve([project_root], port=port)


def test_cli_serve_flag_validation(project_root, run_cli):
    assert run_cli(["hub", "--serve", "--json"], project_root).returncode == 2
    assert run_cli(["hub", "--serve", "--watch", "1"], project_root).returncode == 2
    assert run_cli(["hub", "--port", "8765"], project_root).returncode == 2
    assert run_cli(["hub", "--no-open"], project_root).returncode == 2
    assert run_cli(["hub", "--serve", "--port", "99999"], project_root).returncode == 2
    assert run_cli(["hub", "--serve", "--port", "abc"], project_root).returncode == 2
    assert run_cli(
        ["hub", "--serve", "projects", "list"], project_root
    ).returncode == 2
    # Not a project -> 3, exactly like the rest of the hub.
    assert run_cli(["hub", "--serve"], project_root.parent).returncode == 3


def test_cli_serve_smoke(project_root, cli_env):
    """A real subprocess: prints the URL, serves the API, --no-open honored."""
    with AgentSync.open(project_root) as sync:
        sync.publish_event(
            {"type": "finding_reported", "summary": "smoke"}, author_kind="user"
        )
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_sync", "hub", "--serve", "--no-open"],
        cwd=str(project_root), env=cli_env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            line = pool.submit(proc.stdout.readline).result(timeout=30)
        text = line.decode("utf-8")
        match = re.search(
            r"http://127\.0\.0\.1:(\d+)/#t=([A-Za-z0-9_-]+)", text
        )
        assert match, text
        port, token = int(match.group(1)), match.group(2)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            # Loopback alone grants no API access (TASK-011D).
            conn.request("GET", "/api/overview")
            response = conn.getresponse()
            assert response.status == 401
            response.read()
            # The printed fragment bootstraps the header the API requires.
            conn.request(
                "GET", "/api/overview", headers={hub_web.TOKEN_HEADER: token}
            )
            response = conn.getresponse()
            document = json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()
        assert response.status == 200
        assert document["projects"][0]["root"] == str(project_root.resolve())
        assert document["projects"][0]["activity"][0]["summary"] == "smoke"
        assert token not in json.dumps(document)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_cursor_codec_roundtrip():
    for kind, before in (
        ("events", 42), ("tasks", 1), ("sessions", ("2026-01-01T00:00:00Z", "s1")),
    ):
        token = hub_web._encode_cursor(kind, before)
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token)  # URL-safe, opaque
        decoded = hub_web._decode_cursor(kind, token)
        assert decoded == (tuple(before) if kind == "sessions" else before)
    with pytest.raises(ValidationError):
        hub_web._decode_cursor("events", hub_web._encode_cursor("tasks", 5))
    with pytest.raises(ValidationError):
        hub_web._decode_cursor("events", "!!!not-base64!!!")
    with pytest.raises(ValidationError):
        hub_web._decode_cursor("sessions", hub_web._encode_cursor("sessions", 5))
    with pytest.raises(ValidationError):
        hub_web._decode_cursor("events", "")


class _FakeEvent:
    def __init__(self, timestamp, references, author=None):
        self._data = {
            "timestamp": timestamp,
            "references": references,
            "author": author or {},
            "summary": "s",
        }

    def to_json(self):
        return dict(self._data)


def test_task_starts_keeps_newest_start_and_source():
    events = [
        _FakeEvent("2026-12-09T10:05:00Z", ["x", "delegation:aaaaaaaaaaaa", "source:flash-t1"]),
        _FakeEvent("2026-12-09T09:00:00Z", ["delegation:aaaaaaaaaaaa"]),
        _FakeEvent("2026-12-09T09:30:00Z", ["delegation:bad"]),
    ]
    starts = hub._task_starts(events)
    assert starts == {
        "aaaaaaaaaaaa": {
            "started_at": "2026-12-09T10:05:00Z",
            "source": "flash-t1",
            "claude_session": None,
            "title": None,
        }
    }


def test_task_starts_extracts_title():
    """TASK-053: the deterministic title reference is sanitized, blank is None."""
    events = [
        _FakeEvent("2026-12-09T10:05:00Z",
                   ["delegation:aaaaaaaaaaaa", "title:Live progress and hub display"]),
        _FakeEvent("2026-12-09T10:06:00Z", ["delegation:bbbbbbbbbbbb", "title:   "]),
        _FakeEvent("2026-12-09T10:07:00Z",
                   ["delegation:cccccccccccc", "title:bad\x1btitle\nnext"]),
        _FakeEvent("2026-12-09T10:08:00Z", ["delegation:dddddddddddd"]),
    ]
    starts = hub._task_starts(events)
    assert starts["aaaaaaaaaaaa"]["title"] == "Live progress and hub display"
    assert starts["bbbbbbbbbbbb"]["title"] is None
    assert starts["cccccccccccc"]["title"] == "bad title next"
    assert starts["dddddddddddd"]["title"] is None


def test_task_starts_reads_valid_claude_session_only():
    good = "0123abcd-0123-4abc-8abc-0123456789ab"
    events = [
        _FakeEvent("2026-12-09T10:05:00Z", ["delegation:aaaaaaaaaaaa", f"claude-session:{good}"]),
        _FakeEvent("2026-12-09T10:06:00Z", ["delegation:bbbbbbbbbbbb", "claude-session:../../x"]),
    ]
    starts = hub._task_starts(events)
    assert starts["aaaaaaaaaaaa"]["claude_session"] == good
    assert starts["bbbbbbbbbbbb"]["claude_session"] is None


def test_delegation_timing_running_and_ended():
    start = {"started_at": "2026-12-09T10:00:00Z", "source": None}
    now = hub._parse_timestamp("2026-12-09T10:02:30Z")
    running = hub._delegation_timing({"report": None}, start, now)
    assert running["running"] is True
    assert running["elapsed_seconds"] == 150
    assert running["usage"] is None
    assert running["ended_at"] is None

    report = {"timestamp": "2026-12-09T10:01:00Z", "author": {}}
    ended = hub._delegation_timing({"report": report}, start, now)
    assert ended["running"] is False
    assert ended["elapsed_seconds"] == 60
    assert ended["ended_at"] == "2026-12-09T10:01:00Z"


def test_delegation_timing_without_start_is_none():
    now = hub._parse_timestamp("2026-12-09T10:02:30Z")
    assert hub._delegation_timing({"report": None}, None, now) is None


def test_delegation_usage_none_without_link_and_totals_with_transcript(monkeypatch):
    assert hub._delegation_usage(None) is None
    assert hub._delegation_usage({"author": {}}) is None

    class Reader:
        def read(self, session_id, provider=None):
            assert session_id == "sess-1"
            return {
                "input_tokens": 10, "output_tokens": 4,
                "cache_read_input_tokens": 2, "cache_creation_input_tokens": 0,
                "messages": 3, "partial": False,
            }

    monkeypatch.setattr(hub, "_usage_reader", lambda: Reader())
    report = {"author": {"session_id": "sess-1", "provider": "anthropic"}}
    usage_out = hub._delegation_usage(report)
    assert usage_out["input_tokens"] == 10
    assert usage_out["messages"] == 3
    assert usage_out["partial"] is False


# ---------------------------------------------------------------------------
# D33: /api/transcript (live Messages tab)
# ---------------------------------------------------------------------------

_LIVE_DELEGATION = "0123456789ab"
_LIVE_SESSION = "0123abcd-0123-4abc-8abc-0123456789ab"


def _live_setup(tmp_path, project_root, monkeypatch, *, with_transcript=True):
    from agent_sync.usage import UsageReader

    reader = UsageReader(home=tmp_path / "home", providers={})
    monkeypatch.setattr(hub, "_usage_reader", lambda: reader)
    completion.publish_started(
        project_root, _LIVE_DELEGATION, "Docs/Tasks/T.md", "tester", _LIVE_SESSION
    )
    if with_transcript:
        folder = tmp_path / "home" / ".claude" / "projects" / "p"
        folder.mkdir(parents=True)
        line = {
            "type": "assistant", "timestamp": "2026-12-09T10:00:00Z",
            "message": {"id": "m1", "role": "assistant",
                        "content": [{"type": "text", "text": "working on it"}]},
        }
        (folder / f"{_LIVE_SESSION}.jsonl").write_text(
            json.dumps(line) + "\n", encoding="utf-8"
        )


def test_api_transcript_returns_newest_messages(server, project_root, tmp_path, monkeypatch):
    _live_setup(tmp_path, project_root, monkeypatch)
    _, _, overview = _json_request(server, "/api/overview")
    project = overview["projects"][0]
    delegation = next(d for d in project["delegations"] if d["id"] == _LIVE_DELEGATION) \
        if project["delegations"] else None
    # A started-but-unreported delegation has no lock file, so it may not be a
    # row; the endpoint works from the event log regardless.
    if delegation is not None:
        assert delegation["timing"]["live_link"] is True
        assert "claude_session" not in json.dumps(delegation["timing"])
    status, _, body = _json_request(
        server,
        f"/api/transcript?project={project['id']}&delegation={_LIVE_DELEGATION}",
    )
    assert status == 200
    assert body["available"] is True
    assert body["messages"][0]["parts"][0]["text"] == "working on it"
    assert _LIVE_SESSION not in json.dumps(body)


def test_api_transcript_unavailable_reasons(server, project_root, tmp_path, monkeypatch):
    _live_setup(tmp_path, project_root, monkeypatch, with_transcript=False)
    _, _, overview = _json_request(server, "/api/overview")
    pid = overview["projects"][0]["id"]
    _, _, body = _json_request(
        server, f"/api/transcript?project={pid}&delegation={_LIVE_DELEGATION}"
    )
    assert body["available"] is False and "transcript" in body["reason"]
    _, _, body = _json_request(
        server, f"/api/transcript?project={pid}&delegation=ffffffffffff"
    )
    assert body["available"] is False and "linked" in body["reason"]


def test_api_transcript_validates_input(server, project_root):
    _, _, overview = _json_request(server, "/api/overview")
    pid = overview["projects"][0]["id"]
    for query in (
        "",
        f"?project={pid}",
        f"?project={pid}&delegation=../../x",
        f"?project={pid}&delegation=0123456789ab&limit=0",
        f"?project={pid}&delegation=0123456789ab&limit=999",
    ):
        status, _, _ = _json_request(server, "/api/transcript" + query)
        assert status == 400, query
    status, _, _ = _json_request(
        server, "/api/transcript?project=nope&delegation=0123456789ab"
    )
    assert status == 404
    status, _, _ = _json_request(
        server, f"/api/transcript?project={pid}&delegation=0123456789ab", with_token=False
    )
    assert status == 401
