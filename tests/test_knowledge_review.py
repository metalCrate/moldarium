"""Regression tests from the integration review of TASK-004."""

import json

import pytest

from agent_sync.core import AgentSync
from agent_sync.errors import ValidationError


@pytest.fixture
def project(tmp_path):
    with AgentSync.init(tmp_path / "p") as sync:
        sync.register_session("agent", session_id="s")
        yield sync


def record(**overrides):
    return {"id": "a.b", "category": "finding", "statement": "text", "status": "hypothesis", **overrides}


def put(sync, expected=0, **overrides):
    return sync.put_knowledge(record(**overrides), expected_revision=expected, session_id="s")


def test_id_with_trailing_newline_is_rejected(project):
    with pytest.raises(ValidationError):
        put(project, id="a.b\n")


@pytest.mark.parametrize("evidence", [[""], ["report.md", "  "]])
def test_blank_evidence_is_rejected(project, evidence):
    with pytest.raises(ValidationError):
        put(project, status="observed", evidence=evidence)


def test_event_details_cannot_suppress_a_review_flag(project):
    put(project, files=["a.txt"])
    event = project.publish_event({
        "type": "implementation_changed", "summary": "edit",
        "changed_files": ["a.txt"], "invalidates": ["a.b"],
        "details": json.dumps({"knowledge_id": "a.b"}),
    }).event
    assert project.get_knowledge("a.b").review_reasons == [
        {"reason": "invalidated_by_event", "event_id": event.event_id},
        {"reason": "files_changed", "event_id": event.event_id},
    ]


def test_import_works_after_a_session_was_registered(project, tmp_path):
    # With hooks, a fresh clone has a session before anyone can import.
    put(project)
    path = project.export_knowledge()
    with AgentSync.init(tmp_path / "clone") as clone:
        clone.register_session("agent")
        assert clone.import_knowledge(path) == 1
        assert clone.export_knowledge().read_bytes() == path.read_bytes()


def test_event_summary_is_one_line(project):
    event = put(project, statement="first\n\nsecond\tthird").events[0]
    assert event.summary == "a.b r1 (hypothesis): first second third"
    assert project.get_knowledge("a.b").statement == "first\n\nsecond\tthird"


def test_described_file_is_flagged_in_a_huge_external_change(project):
    project.detect_changes()
    put(project, files=["zzz.txt"])
    for i in range(250):
        (project.root / f"f{i:03}.txt").write_text("x")
    (project.root / "zzz.txt").write_text("x")
    event = project.detect_changes().event
    assert len(event.changed_files) == 200
    assert project.get_knowledge("a.b").review_reasons == [
        {"reason": "files_changed", "event_id": event.event_id}
    ]
