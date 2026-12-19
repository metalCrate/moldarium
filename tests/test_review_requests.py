import hashlib

import pytest

from agent_sync import hub, mcp_server, review_requests, review_runner
from agent_sync.errors import ValidationError


@pytest.mark.parametrize("enabled", [True, False])
def test_review_request_guides_pi_launch_without_duplicate_runs(sync, monkeypatch, enabled):
    monkeypatch.setattr(review_runner, "enabled", lambda: enabled)
    sync.register_session("author", session_id="author")
    args = dict(project=str(sync.root), session_id="author", title="Review", idempotency_key="hint")
    first = mcp_server._review_request(args, None)
    assert "review_assign_commit" in first["hint"]
    assert "review_run" in first["hint"]
    assert ("review_wait" in first["hint"]) == enabled
    assert ("unavailable" in first["hint"]) != enabled
    retry = mcp_server._review_request(args, None)
    assert retry["request_id"] == first["request_id"]
    assert "review_list_pending" in retry["hint"]


def test_inconclusive_outcome_and_recheck_remain_commit_scoped(sync):
    sync.register_session("author", session_id="author")
    sync.register_session("reviewer", session_id="reviewer")
    original = review_requests.request(sync, "author", "Review", "original", commit="a" * 40)
    request_id = original.event.event_id
    fields = dict(reviewed_commit="a" * 40, reviewer="Independent reviewer",
                  verdict="inconclusive", report="Docs/Handoffs/review.md",
                  evidence_needed=["Hosted CI run"], run_id="1" * 32)
    report = sync.root / fields["report"]
    report.parent.mkdir(parents=True)
    report.write_bytes(b"review evidence")
    review_runner._save(sync.root.resolve(), {
        "run_id": fields["run_id"], "request_id": request_id, "commit": "a" * 40,
        "status": "completed", "verdict": "inconclusive", "handoff": fields["report"],
        "model": fields["reviewer"], "sha256": hashlib.sha256(b"review evidence").hexdigest(),
    })
    with pytest.raises(ValidationError, match="independent"):
        review_requests.record_outcome(sync, "author", request_id, **fields)
    result = review_requests.record_outcome(sync, "reviewer", request_id, **fields)
    assert not review_requests.record_outcome(sync, "reviewer", request_id, **fields).created
    report.unlink()
    with pytest.raises(ValidationError, match="unavailable"):
        review_requests.record_outcome(sync, "reviewer", request_id, **fields)
    report.write_bytes(b"changed")
    with pytest.raises(ValidationError, match="do not match"):
        review_requests.record_outcome(sync, "reviewer", request_id, **fields)
    event_id = result.event.event_id
    projected = hub.web_overview([sync.root])["projects"][0]["pending_reviews"][0]
    assert projected["status"] == "awaiting_evidence"
    assert projected["latest_outcome"]["evidence_needed"] == ["Hosted CI run"]
    followup = review_requests.request(sync, "author", "Recheck", "followup",
                                       commit="b" * 40, prior_outcome_id=event_id)
    followup_id = followup.event.event_id
    prior = review_requests.prior_outcome(sync, followup_id, event_id)
    assert prior["reviewed_commit"] == "a" * 40
    with pytest.raises(ValidationError, match="requested commit"):
        review_requests.record_outcome(sync, "reviewer", followup_id, **fields)
    assert len(review_requests.pending(sync)) == 2


def test_review_outcome_mcp_accepts_evidence_array(sync):
    sync.register_session("author", session_id="author")
    sync.register_session("reviewer", session_id="reviewer")
    request = review_requests.request(sync, "author", "Review", "mcp", commit="a" * 40)
    replies = []
    server = mcp_server._Server(None, moldarium=True, project=sync.root)
    server._reply = lambda _, result: replies.append(result)
    server._error = lambda *args: pytest.fail(str(args))
    arguments = {
        "request_id": request.event.event_id, "session_id": "reviewer",
        "reviewed_commit": "a" * 40, "reviewer": "Independent reviewer",
        "verdict": "inconclusive", "report": "Docs/Handoffs/review.md",
        "evidence_needed": ["CI transcript"], "attempt_id": "first",
    }
    server._tools_call(1, {"name": "review_record_outcome", "arguments": arguments})
    assert replies[0]["structuredContent"]["created"]
    assert review_requests.pending(sync)[0]["status"] == "awaiting_evidence"
    server._tools_call(2, {"name": "review_record_outcome", "arguments": arguments})
    assert not replies[1]["structuredContent"]["created"]
    server._tools_call(3, {"name": "review_record_outcome", "arguments": {
        **arguments, "attempt_id": "second", "verdict": "approved",
    }})
    assert replies[2]["structuredContent"]["created"]


def test_forged_review_events_are_rejected_and_mcp_flow_works(sync, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    sync.register_session("author", session_id="author")
    sync.register_session("reviewer", session_id="reviewer")
    for event_type in (
        "review_requested", "review_commit_set",
        "review_resolved", "review_outcome_recorded",
    ):
        with pytest.raises(ValidationError) as exc:
            sync.publish_event({
                "type": event_type, "summary": "forged",
                "references": ["review-request:1"],
            }, session_id="author")
        assert exc.value.field == "type"
        assert "review workflow" in str(exc.value)
        assert sync.status().revision == 0

    replies = []
    server = mcp_server._Server(None, moldarium=True, project=sync.root)
    server._reply = lambda _, result: replies.append(result)
    server._error = lambda *args: pytest.fail(str(args))
    server._tools_call(1, {
        "name": "review_request",
        "arguments": {
            "session_id": "author", "title": "Review",
            "idempotency_key": "mcp-flow", "commit": "a" * 40,
        },
    })
    assert not replies[0]["isError"]
    assert "review_assign_commit" not in replies[0]["structuredContent"]["hint"]
    request_id = replies[0]["structuredContent"]["request_id"]
    server._tools_call(2, {
        "name": "review_assign_commit",
        "arguments": {
            "session_id": "author", "request_id": request_id,
            "commit": "a" * 40,
        },
    })
    server._tools_call(3, {
        "name": "review_record_outcome",
        "arguments": {
            "session_id": "reviewer", "request_id": request_id,
            "reviewed_commit": "a" * 40, "reviewer": "Independent reviewer",
            "verdict": "approved", "report": "Docs/Handoffs/review.md",
            "attempt_id": "attempt-1",
        },
    })
    server._tools_call(4, {
        "name": "review_resolve",
        "arguments": {
            "session_id": "reviewer", "request_id": request_id,
            "verdict": "approved", "reviewed_commit": "a" * 40,
            "report": "Docs/Handoffs/review.md",
        },
    })
    assert all(not reply["isError"] for reply in replies)
    assert review_requests.pending(sync) == []
    for event_type in (
        "review_requested", "review_commit_set",
        "review_outcome_recorded", "review_resolved",
    ):
        assert len(sync.events_of_type(event_type)) == 1


def test_review_request_lifecycle_visible_in_hub(sync):
    sync.register_session("author", session_id="author")
    sync.register_session("reviewer", session_id="reviewer")
    request = review_requests.request(sync, "author", "0A independent review", "phase-0a")
    assert review_requests.pending(sync)[0]["status"] == "needs_commit"
    assert hub.web_overview([sync.root])["projects"][0]["pending_reviews"][0]["id"] == request.event.event_id
    fields = {"reviewed_commit": "a" * 40, "report": "Docs/Reviews/0A.md"}
    with pytest.raises(ValidationError, match="assign the commit"):
        review_requests.resolve(sync, "reviewer", request.event.event_id, "approved", **fields)
    review_requests.assign_commit(sync, "author", request.event.event_id, fields["reviewed_commit"])
    assert review_requests.pending(sync)[0]["status"] == "awaiting_review"
    with pytest.raises(ValidationError, match="independent"):
        review_requests.resolve(sync, "author", request.event.event_id, "approved", **fields)
    result = review_requests.resolve(sync, "reviewer", request.event.event_id, "approved", **fields)
    assert result.created
    assert not review_requests.resolve(sync, "reviewer", request.event.event_id, "approved", **fields).created
    assert review_requests.pending(sync) == []
