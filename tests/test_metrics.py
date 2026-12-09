"""Read-only offline metrics and the offline eval suite (TASK-031)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from agent_sync import completion, metrics
from agent_sync.core import AgentSync
from agent_sync.db import SCHEMA_VERSION
from agent_sync.errors import DatabaseError, ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]


def publish(
    sync,
    event_type,
    *,
    references=(),
    session_id=None,
    verification=None,
    changed_files=None,
):
    event = {"type": event_type, "summary": "fixture event"}
    if references:
        event["references"] = list(references)
    if verification is not None:
        event["verification"] = verification
    if changed_files is not None:
        event["changed_files"] = list(changed_files)
    return sync.publish_event(event, session_id=session_id).event


def all_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_keys(item)


def test_empty_database(sync):
    report = metrics.compute_metrics(sync)
    assert report["schema_version"] == metrics.METRICS_SCHEMA_VERSION
    assert report["source"] == "events+sessions"
    assert report["revision"] == 0
    assert report["sessions"]["total"] == 0
    assert report["sessions"]["duration_seconds"]["observed"] == 0
    assert report["events"]["total"] == 0
    assert report["delegations"]["discovered"] == 0
    assert report["delegations"]["outcomes"] == {
        "reported": 0,
        "ended": 0,
        "timeout": 0,
        "unknown": 0,
    }
    assert report["delegations"]["timeout_measured"] is False
    assert report["delegations"]["duration_seconds"] == {
        "observed": 0,
        "unknown": 0,
        "total_seconds": 0,
        "min_seconds": None,
        "max_seconds": None,
        "mean_seconds": None,
        "median_seconds": None,
    }
    limitations = " ".join(report["limitations"]).lower()
    assert "token" in limitations
    assert "cost" in limitations
    assert "timeout" in limitations
    # No fabricated cost/token metric keys at any depth.
    assert not any(
        "token" in key.lower() or "cost" in key.lower()
        for key in all_keys(report)
    )


def test_mixed_outcomes_and_honest_states(sync):
    ended = sync.register_session("claude", provider="native", model="opus")
    running = sync.register_session("codex", provider="openai", model="gpt-x")
    sync.end_session(ended.session_id)

    publish(
        sync,
        "task_started",
        references=["delegation:aaaaaaaaaaaa"],
        session_id=ended.session_id,
    )
    publish(
        sync,
        "task_completed",
        references=[
            "Docs/Tasks/T.md",
            "handoff:Docs/Handoffs/T.md",
            "delegation:aaaaaaaaaaaa",
        ],
        session_id=ended.session_id,
        verification={
            "status": "verified",
            "tests_passed": 3,
            "tests_failed": 0,
            "tests_not_run": [],
        },
        changed_files=["src/a.py"],
    )
    publish(
        sync,
        "task_completed",
        references=["delegation:bbbbbbbbbbbb"],
        session_id=running.session_id,
        verification={"status": "partially_verified", "tests_passed": 1,
                      "tests_failed": 1},
    )
    publish(sync, "implementation_changed")

    arguments = {
        "delegation_ids": [
            "cccccccccccc",
            "dddddddddddd",
            "eeeeeeeeeeee",
        ],
        "lock_states": {
            "dddddddddddd": "ended",
            "eeeeeeeeeeee": "running",
        },
        "timeouts": ["cccccccccccc"],
    }
    report = metrics.compute_metrics(sync, **arguments)
    assert report["revision"] == 4

    delegations = report["delegations"]
    assert delegations["discovered"] == 5
    assert delegations["reported"] == 2
    assert delegations["reports"] == 2
    assert delegations["outcomes"] == {
        "reported": 2,
        "ended": 1,
        "timeout": 1,
        "unknown": 1,
    }
    assert delegations["timeout_measured"] is True
    assert delegations["session_states"] == {
        "ended": 1,
        "active": 1,
        "missing": 3,
    }
    assert delegations["verification"]["by_status"]["verified"] == 1
    assert delegations["verification"]["by_status"]["partially_verified"] == 1
    assert delegations["verification"]["by_status"]["not_reported"] == 3

    items = {item["delegation"]: item for item in delegations["items"]}
    assert items["aaaaaaaaaaaa"]["outcome"] == "reported"
    assert items["aaaaaaaaaaaa"]["session_state"] == "ended"
    assert items["aaaaaaaaaaaa"]["duration_basis"] == "task_started_to_report"
    assert items["aaaaaaaaaaaa"]["duration_seconds"] is not None
    assert items["aaaaaaaaaaaa"]["verification_status"] == "verified"
    assert items["aaaaaaaaaaaa"]["changed_files_count"] == 1
    assert items["aaaaaaaaaaaa"]["handoff"] == "Docs/Handoffs/T.md"

    assert items["bbbbbbbbbbbb"]["session_state"] == "active"
    assert items["bbbbbbbbbbbb"]["duration_basis"] == "session_start_to_report"

    assert items["cccccccccccc"]["outcome"] == "timeout"
    assert items["cccccccccccc"]["duration_seconds"] is None
    assert items["cccccccccccc"]["duration_basis"] is None
    assert items["dddddddddddd"]["outcome"] == "ended"
    assert items["dddddddddddd"]["lock_state"] == "ended"
    assert items["eeeeeeeeeeee"]["outcome"] == "unknown"
    assert items["eeeeeeeeeeee"]["lock_state"] == "running"

    verification = report["events"]["verification"]
    assert verification["present"] == 2
    assert verification["absent"] == 2
    assert verification["by_status"]["verified"] == 1
    assert verification["by_status"]["partially_verified"] == 1
    assert report["events"]["by_type"] == {
        "implementation_changed": 1,
        "task_completed": 2,
        "task_started": 1,
    }
    assert report["sessions"]["ended"] == 1
    assert report["sessions"]["active"] == 1

    # Deterministic for the same database and arguments.
    assert metrics.compute_metrics(sync, **arguments) == report


def test_instance_readonly_and_path_agree(sync, project_root):
    session = sync.register_session("claude", provider="native", model="opus")
    publish(
        sync,
        "task_completed",
        references=["delegation:aaaaaaaaaaaa"],
        session_id=session.session_id,
        verification={"status": "verified"},
    )
    from_instance = metrics.compute_metrics(sync)
    with AgentSync.open_readonly(project_root) as readonly:
        from_readonly = metrics.compute_metrics(readonly)
    from_path = metrics.compute_metrics(sync.db_path)

    assert from_instance == from_readonly == from_path
    assert from_instance["revision"] == 1
    assert from_instance["delegations"]["reported"] == 1


def test_windows_style_path_with_spaces(tmp_path):
    root = tmp_path / "project with spaces" / "nested dir"
    with AgentSync.init(root) as sync:
        session = sync.register_session("claude", provider="native", model="opus")
        publish(
            sync,
            "task_completed",
            references=["delegation:aaaaaaaaaaaa"],
            session_id=session.session_id,
            verification={"status": "verified"},
        )
        report = metrics.compute_metrics(sync)
        database_path = sync.db_path
    assert " " in str(root)
    assert report["revision"] == 1
    assert report["delegations"]["reported"] == 1
    # The database path route works with the same spaced path after closing.
    assert metrics.compute_metrics(database_path)["revision"] == 1


def test_refuses_schema_mismatch(tmp_path):
    root = tmp_path / "proj"
    with AgentSync.init(root) as sync:
        database_path = sync.db_path
    connection = sqlite3.connect(str(database_path))
    try:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(DatabaseError):
        metrics.compute_metrics(database_path)


def test_rejects_invalid_arguments(sync):
    with pytest.raises(ValidationError):
        metrics.compute_metrics(sync, delegation_ids=["not-an-id"])
    with pytest.raises(ValidationError):
        metrics.compute_metrics(sync, delegation_ids="aaaaaaaaaaaa")
    with pytest.raises(ValidationError):
        metrics.compute_metrics(
            sync, lock_states={"aaaaaaaaaaaa": "sleeping"}
        )
    with pytest.raises(ValidationError):
        metrics.compute_metrics(sync, timeouts=["../../etc/passwd"])
    with pytest.raises(TypeError):
        metrics.compute_metrics(object())


def test_read_lock_states(sync):
    directory = metrics.delegation_lock_directory(sync)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "aaaaaaaaaaaa.lock").write_bytes(b"")
    (directory / "bbbbbbbbbbbb.lock").write_bytes(b"started")
    (directory / "not-a-delegation.lock").write_text("ignored", encoding="utf-8")

    states = metrics.read_lock_states(directory)
    assert states["aaaaaaaaaaaa"] == "not_started"
    assert states["bbbbbbbbbbbb"] == "ended"
    assert "not-a-delegation" not in states

    with completion.running(sync.root, "cccccccccccc"):
        assert metrics.read_lock_states(directory)["cccccccccccc"] == "running"
    assert metrics.read_lock_states(directory)["cccccccccccc"] == "ended"
    assert metrics.read_lock_states(directory / "missing") == {}


def test_offline_eval_suite_passes():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from evals.run_all import run

    report = run()
    assert report["ok"] is True, report
    context = report["context_selection"]
    delegation = report["delegation_outcomes"]
    assert delegation["ok"] is True, delegation["failures"]
    assert context["summary"]["cases"] >= 5
    assert context["summary"]["reference_relevant_included"] == (
        context["summary"]["relevant_expected"]
    )
    assert (
        context["summary"]["reference_negative_controls_excluded"]
        == context["summary"]["negative_controls_expected"]
    )
    # The production baseline is measured, not asserted: scope selection is a
    # later task. The no-op and negative-control cases exist.
    case_ids = {case["id"] for case in context["cases"]}
    assert any("noop" in case_id for case_id in case_ids)
    assert any("negative-control" in case_id for case_id in case_ids)
    assert delegation["metrics"]["delegations"]["outcomes"] == {
        "reported": 4,
        "ended": 1,
        "timeout": 1,
        "unknown": 1,
    }


def test_route_tier_and_rolling_windows_aggregation(sync):
    s_t1 = sync.register_session(
        "flash-t1", provider="qwencloud", model="deepseek-v4.1-flash-1017"
    )
    s_t2 = sync.register_session(
        "qwen4-max", provider="qwencloud", model="qwen4-max"
    )
    s_agy = sync.register_session(
        "antigravity", provider="google", model="gemini-4-neon"
    )

    with sync._conn:
        sync._conn.execute(
            "INSERT INTO events (schema_version, type, timestamp, author_kind, "
            "author_provider, author_model, author_session_id, summary, "
            "changed_files, invalidates, \"references\", priority, content_json) "
            "VALUES (1, 'task_completed', ?, 'agent', ?, ?, ?, 'done', "
            "'[]', '[]', '[]', 'normal', '{}')",
            ("2026-12-08T18:00:00Z", "qwencloud", "deepseek-v4.1-flash-1017", s_t1.session_id),
        )
        sync._conn.execute(
            "INSERT INTO events (schema_version, type, timestamp, author_kind, "
            "author_provider, author_model, author_session_id, summary, "
            "changed_files, invalidates, \"references\", priority, content_json) "
            "VALUES (1, 'task_completed', ?, 'agent', ?, ?, ?, 'done 2d ago', "
            "'[]', '[]', '[]', 'normal', '{}')",
            ("2026-12-06T12:00:00Z", "qwencloud", "qwen4-max", s_t2.session_id),
        )
        sync._conn.execute(
            "INSERT INTO events (schema_version, type, timestamp, author_kind, "
            "author_provider, author_model, author_session_id, summary, "
            "changed_files, invalidates, \"references\", priority, content_json) "
            "VALUES (1, 'task_completed', ?, 'agent', ?, ?, ?, 'done 10d ago', "
            "'[]', '[]', '[]', 'normal', '{}')",
            ("2026-11-25T12:00:00Z", "google", "gemini-4-neon", s_agy.session_id),
        )

    without_now = metrics.compute_metrics(sync)
    assert without_now["routing"]["rolling_windows"] is None
    assert without_now["sessions"]["by_route"] == {
        "flash-t1": 1,
        "neon-t3": 1,
        "qwen-t2": 1,
    }
    assert without_now["sessions"]["by_tier"] == {
        "tier_1": 1,
        "tier_2": 1,
        "tier_3": 1,
    }

    anchored = metrics.compute_metrics(sync, now="2026-12-08T20:00:00Z")
    windows = anchored["routing"]["rolling_windows"]
    assert windows["last_5h"] == {
        "total_completed": 1,
        "by_route": {"flash-t1": 1},
        "by_tier": {"tier_1": 1},
        "by_provider": {"qwencloud": 1},
    }
    assert windows["last_7d"] == {
        "total_completed": 2,
        "by_route": {"flash-t1": 1, "qwen-t2": 1},
        "by_tier": {"tier_1": 1, "tier_2": 1},
        "by_provider": {"qwencloud": 2},
    }
    assert not any(
        "token" in key.lower() or "cost" in key.lower()
        for key in all_keys(anchored)
    )