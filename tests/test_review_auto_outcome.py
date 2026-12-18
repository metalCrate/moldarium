"""D42: a completed Pi review run records its own outcome as the reviewer."""

import json
from unittest.mock import patch

from agent_sync import review_requests, review_runner
from agent_sync.core import AgentSync
from test_review_hygiene import GOOD, _fake_pi
from test_review_readteam import _only_pi, _repo


def _project(tmp_path, monkeypatch):
    monkeypatch.delenv("MOLDARIUM_REVIEW_TOOLS", raising=False)
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    repo, sha = _repo(tmp_path)
    repo = repo.resolve()
    AgentSync.init(repo)
    with AgentSync.open(repo) as sync:
        sync.register_session("lead", session_id="lead")
        request = review_requests.request(sync, "lead", "Review it", "k1", commit=sha)
    run = {"run_id": "a" * 32, "kind": "review", "request_id": request.event.event_id,
           "commit": sha, "thinking": "low", "model": review_runner.MODEL,
           "allow_tools": False, "status": "running"}
    return repo, run


def _execute(repo, run, output=GOOD):
    with patch.object(review_runner.subprocess, "Popen", _only_pi(_fake_pi({"first": output}, []))):
        review_runner._execute(repo, run, review_runner.threading.Event(), ["pi"], "ev", "Review.")


def test_completed_run_records_its_outcome_as_the_reviewer(tmp_path, monkeypatch):
    repo, run = _project(tmp_path, monkeypatch)
    _execute(repo, run)
    assert run["status"] == "completed" and "outcome_pending" not in run
    assert "outcome_error" not in run, run.get("outcome_error")
    with AgentSync.open(repo) as sync:
        events = sync.events_of_type("review_outcome_recorded")
    assert [e.event_id for e in events] == [run["outcome_id"]]
    event = events[0]
    assert event.author.session_id == f"pi-review:{run['run_id']}"
    assert event.author.model == review_runner.MODEL
    data = json.loads(event.details)
    assert data["run_id"] == run["run_id"] and data["verdict"] == "approved"
    assert data["report"] == run["handoff"] and data["report_digest"] == run["sha256"]
    assert review_runner.saved_run(repo, run["run_id"])["outcome_id"] == run["outcome_id"]


def test_a_later_manual_record_of_the_same_run_returns_the_recorded_outcome(tmp_path, monkeypatch):
    repo, run = _project(tmp_path, monkeypatch)
    _execute(repo, run)
    with AgentSync.open(repo) as sync:
        sync.register_session("other", session_id="other")
        result = review_requests.record_outcome(
            sync, "other", run["request_id"], reviewed_commit=run["commit"],
            reviewer=run["model"], verdict="approved", report=run["handoff"], run_id=run["run_id"],
        )
        assert not result.created and result.event.event_id == run["outcome_id"]
        assert len(sync.events_of_type("review_outcome_recorded")) == 1


def test_recording_failure_is_kept_on_the_run(tmp_path, monkeypatch):
    repo, run = _project(tmp_path, monkeypatch)
    run["request_id"] = 999_999  # unknown request
    _execute(repo, run)
    assert run["status"] == "completed"
    assert "unknown review request" in run["outcome_error"]
    assert "outcome_id" not in run and "outcome_pending" not in run


def test_wait_holds_a_completed_run_until_its_outcome_is_recorded(monkeypatch):
    import time
    states = iter([
        {"status": "completed", "outcome_pending": True, "completed_at": time.time()},
        {"status": "completed", "outcome_id": 7, "completed_at": time.time()},
    ])
    monkeypatch.setattr(review_runner, "inspect", lambda project, run_id: next(states))
    result = review_runner.wait("p", "r", 5, review_runner.threading.Event())
    assert result["outcome_id"] == 7
