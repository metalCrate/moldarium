"""Revision-bound review packets and review records (TASK-009).

Git fixtures live in this file: a real temp repository with two commits,
inside a directory whose name contains a space. The database-only tests
(record/list/wait) use the plain ``sync`` fixture and need no git.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from conftest import git_available

from agent_sync import completion, review
from agent_sync.core import AgentSync
from agent_sync.errors import ConflictError, ValidationError
from agent_sync.review import ReviewError

ID = "0123456789ab"
OTHER_ID = "ffffffffffff"
CHANGED = ["added.txt", "delete.txt", "docs/Änderung ü.txt", "modify.txt"]

needs_git = pytest.mark.skipif(not git_available(), reason="git is not installed")


# ---------------------------------------------------------------------------
# Helpers and fixtures
# ---------------------------------------------------------------------------


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def report(
    sync,
    delegation=ID,
    task="Docs/Tasks/T 1.md",
    handoff=None,
    verification=None,
):
    """Publish a task_completed report; legacy form has no handoff/verification."""
    refs = [task, f"delegation:{delegation}"]
    if handoff is not None:
        refs.append(f"handoff:{handoff}")
    data = {"type": "task_completed", "summary": "done", "references": refs}
    if verification is not None:
        data["verification"] = verification
    return sync.publish_event(data).event


@pytest.fixture
def repo(tmp_path):
    """A git repo with two commits, then initialized as an AgentSync project.

    The .agent-sync files stay untracked working-tree content, like a real
    project that was initialized after the reviewed commits were made.
    """
    root = tmp_path / "re po"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "tester@example.com")
    git(root, "config", "user.name", "Tester")
    write(root, "keep.txt", "same")
    write(root, "modify.txt", "v1")
    write(root, "delete.txt", "bye")
    write(root, "docs/Änderung ü.txt", "v1")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    write(root, "modify.txt", "v2")
    (root / "delete.txt").unlink()
    write(root, "added.txt", "new")
    write(root, "docs/Änderung ü.txt", "v2")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "target")
    target = git(root, "rev-parse", "HEAD")
    AgentSync.init(root)
    return root, base, target


@pytest.fixture
def gsync(repo):
    root, base, target = repo
    with AgentSync.open(root) as sync:
        yield sync, base, target


# ---------------------------------------------------------------------------
# Review packets (real git)
# ---------------------------------------------------------------------------


@needs_git
def test_packet_from_two_commits(gsync):
    sync, base, target = gsync
    event = report(sync)  # legacy completion: no handoff, no verification
    packet = review.build_review_packet(
        sync, ID, base=base[:8], target="HEAD", completion_event=event
    )
    assert packet.delegation == ID
    assert packet.base == base and packet.target == target
    assert packet.changed_paths == CHANGED
    assert packet.task == "Docs/Tasks/T 1.md"
    assert packet.handoff is None
    assert packet.verification is None
    assert packet.completion_event_id == event.event_id
    assert packet.current_target == target
    assert packet.target_is_current is True
    # The completion event may also be given by id.
    by_id = review.build_review_packet(
        sync, ID, base=base, target=target, completion_event=event.event_id
    )
    assert by_id == packet


@needs_git
def test_packet_handoff_and_verification(gsync):
    sync, base, target = gsync
    event = report(
        sync,
        task="Docs\\Tasks\\T 1.md",
        handoff="Docs/Handoffs/T 1.md",
        verification={"status": "verified", "tests_passed": 3},
    )
    packet = review.build_review_packet(
        sync, ID, base=base, target=target, completion_event=event
    )
    assert packet.task == "Docs/Tasks/T 1.md"  # D11 '/' form
    assert packet.handoff == "Docs/Handoffs/T 1.md"
    assert packet.verification.to_json() == {
        "status": "verified",
        "tests_passed": 3,
        "tests_failed": None,
        "tests_not_run": [],
    }


@needs_git
def test_working_tree_changes_stay_out_of_the_packet(gsync):
    sync, base, target = gsync
    event = report(sync)
    write(sync.root, "keep.txt", "edited after the target commit")
    write(sync.root, "untracked.txt", "never committed")
    packet = review.build_review_packet(
        sync, ID, base=base, target=target, completion_event=event
    )
    assert packet.changed_paths == CHANGED  # exact commit-to-commit diff


@needs_git
def test_current_target_vs_reviewed_target(gsync):
    sync, base, target = gsync
    event = report(sync)
    write(sync.root, "third.txt", "3")
    git(sync.root, "add", "third.txt")
    git(sync.root, "commit", "-qm", "third")
    head = git(sync.root, "rev-parse", "HEAD")
    stale = review.build_review_packet(
        sync, ID, base=base, target=target, completion_event=event
    )
    assert stale.current_target == head
    assert stale.target_is_current is False
    fresh = review.build_review_packet(
        sync, ID, base=base, target="HEAD", completion_event=event
    )
    assert fresh.target == head
    assert fresh.target_is_current is True


@needs_git
def test_empty_diff_when_base_equals_target(gsync):
    sync, base, target = gsync
    event = report(sync)
    packet = review.build_review_packet(
        sync, ID, base=target, target=target, completion_event=event
    )
    assert packet.changed_paths == []
    assert packet.target_is_current is True


@needs_git
def test_packet_requires_local_git(gsync, monkeypatch):
    sync, base, target = gsync
    event = report(sync)
    monkeypatch.setattr(review.shutil, "which", lambda name: None)
    with pytest.raises(ReviewError):
        review.build_review_packet(
            sync, ID, base=base, target=target, completion_event=event
        )


@needs_git
def test_unknown_revision(gsync):
    sync, base, target = gsync
    event = report(sync)
    with pytest.raises(ReviewError):
        review.build_review_packet(
            sync, ID, base="0" * 40, target=target, completion_event=event
        )
    with pytest.raises(ReviewError):
        review.build_review_packet(
            sync, ID, base=base, target="no-such-rev", completion_event=event
        )


@needs_git
def test_malformed_revision(gsync):
    sync, base, target = gsync
    event = report(sync)
    for bad in ("", "   ", "-x", "a\nb", 123, None):
        with pytest.raises(ValidationError):
            review.build_review_packet(
                sync, ID, base=bad, target=target, completion_event=event
            )


@needs_git
def test_bad_delegation_id(gsync):
    sync, base, target = gsync
    event = report(sync)
    for bad in ("xyz", "../../x", ID.upper(), 5, None):
        with pytest.raises(ValidationError):
            review.build_review_packet(
                sync, bad, base=base, target=target, completion_event=event
            )


@needs_git
def test_completion_event_checks(gsync):
    sync, base, target = gsync

    def build(completion_event, delegation=ID):
        return review.build_review_packet(
            sync, delegation, base=base, target=target,
            completion_event=completion_event,
        )

    # Not a task_completed report.
    other = sync.publish_event(
        {
            "type": "implementation_changed",
            "summary": "x",
            "references": [f"delegation:{ID}"],
        }
    ).event
    with pytest.raises(ValidationError):
        build(other)
    # A report of another delegation.
    with pytest.raises(ValidationError):
        build(report(sync, delegation=OTHER_ID))
    # Missing or malformed event ids.
    for bad in (999, 0, -1, "5", True, None):
        with pytest.raises(ValidationError):
            build(bad)
    # No task path in the references.
    bare = sync.publish_event(
        {
            "type": "task_completed",
            "summary": "x",
            "references": [f"delegation:{ID}"],
        }
    ).event
    with pytest.raises(ValidationError):
        build(bare)
    # Unsafe task and handoff paths.
    for bad_task in ("../evil.md", "C:/abs.md", "/abs.md"):
        with pytest.raises(ValidationError):
            build(report(sync, task=bad_task))
    with pytest.raises(ValidationError):
        build(report(sync, handoff="../escape.md"))


@needs_git
def test_packet_on_readonly_instance(gsync):
    sync, base, target = gsync
    event = report(sync)
    with AgentSync.open_readonly(sync.root) as readonly:
        packet = review.build_review_packet(
            readonly, ID, base=base, target=target,
            completion_event=event.event_id,
        )
    assert packet.changed_paths == CHANGED
    assert packet.completion_event_id == event.event_id


@needs_git
def test_packet_to_json(gsync):
    sync, base, target = gsync
    event = report(sync, handoff="Docs/Handoffs/T 1.md")
    packet = review.build_review_packet(
        sync, ID, base=base, target=target, completion_event=event
    )
    data = packet.to_json()
    assert set(data) == {
        "delegation", "task", "handoff", "base", "target", "changed_paths",
        "verification", "completion_event_id", "current_target",
        "target_is_current",
    }
    assert data["changed_paths"] == CHANGED
    assert json.loads(json.dumps(data)) == data


# ---------------------------------------------------------------------------
# record_review (database only, no git)
# ---------------------------------------------------------------------------


def test_record_review_event(sync):
    event = report(sync)
    result = review.record_review(
        sync, ID, base="a" * 40, target="b" * 40, outcome="pass",
        summary="Looks good", completion_event_id=event.event_id,
    )
    assert result.created is True
    stored = result.event
    assert stored.type == "finding_reported"
    assert stored.type != "task_completed"
    assert stored.summary == "Looks good"
    assert stored.references == [
        f"review:{ID}",
        f"reviewed-base:{'a' * 40}",
        f"reviewed-head:{'b' * 40}",
        "review-outcome:pass",
        f"completion-event:{event.event_id}",
    ]
    assert stored.changed_files == []
    assert stored.author.kind == "unknown"
    assert not any(r.startswith("delegation:") for r in stored.references)


def test_record_review_outcomes(sync):
    event = report(sync)
    for outcome in review.REVIEW_OUTCOMES:
        result = review.record_review(
            sync, ID, base="a" * 40, target="b" * 40, outcome=outcome,
            summary="s", completion_event_id=event.event_id,
        )
        assert f"review-outcome:{outcome}" in result.event.references
    for bad in ("approved", "", None, 1):
        with pytest.raises(ValidationError):
            review.record_review(
                sync, ID, base="a" * 40, target="b" * 40, outcome=bad,
                summary="s", completion_event_id=event.event_id,
            )


def test_record_review_validation(sync):
    event = report(sync)
    kwargs = dict(
        base="a" * 40, target="b" * 40, outcome="pass", summary="s",
        completion_event_id=event.event_id,
    )
    for bad in ("xyz", "../../x", ID.upper(), None):
        with pytest.raises(ValidationError):
            review.record_review(sync, bad, **kwargs)
    for bad in ("abc123", "A" * 40, "a" * 39, "a" * 41, "", None, 5):
        with pytest.raises(ValidationError):
            review.record_review(sync, ID, **{**kwargs, "base": bad})
        with pytest.raises(ValidationError):
            review.record_review(sync, ID, **{**kwargs, "target": bad})
    for bad in (0, -1, "3", True, None, 999):
        with pytest.raises(ValidationError):
            review.record_review(
                sync, ID, **{**kwargs, "completion_event_id": bad}
            )
    for bad in ("", "   ", "x" * 501, None):
        with pytest.raises(ValidationError):
            review.record_review(sync, ID, **{**kwargs, "summary": bad})
    # The linked event must be a task_completed report of this delegation.
    wrong_type = sync.publish_event(
        {"type": "finding_reported", "summary": "x"}
    ).event
    with pytest.raises(ValidationError):
        review.record_review(
            sync, ID, **{**kwargs, "completion_event_id": wrong_type.event_id}
        )
    other_report = report(sync, delegation=OTHER_ID, task="Docs/Tasks/O.md")
    with pytest.raises(ValidationError):
        review.record_review(
            sync, ID,
            **{**kwargs, "completion_event_id": other_report.event_id},
        )


def test_record_review_needs_no_git(sync, monkeypatch):
    event = report(sync)
    monkeypatch.setattr(review.shutil, "which", lambda name: None)
    result = review.record_review(
        sync, ID, base="a" * 40, target="b" * 40, outcome="blocked",
        summary="cannot build", completion_event_id=event.event_id,
    )
    assert result.created is True


def test_record_review_author_rules(sync):
    event = report(sync)
    kwargs = dict(
        base="a" * 40, target="b" * 40, outcome="pass", summary="s",
        completion_event_id=event.event_id,
    )
    as_user = review.record_review(sync, ID, author_kind="user", **kwargs)
    assert as_user.event.author.kind == "user"
    session = sync.register_session("reviewer")
    as_agent = review.record_review(
        sync, ID, session_id=session.session_id, **kwargs
    )
    assert as_agent.event.author.kind == "agent"
    assert as_agent.event.author.session_id == session.session_id


def test_record_review_idempotency(sync):
    event = report(sync)
    kwargs = dict(
        base="a" * 40, target="b" * 40, outcome="pass", summary="s",
        completion_event_id=event.event_id, idempotency_key="review-1",
    )
    first = review.record_review(sync, ID, **kwargs)
    again = review.record_review(sync, ID, **kwargs)
    assert again.created is False
    assert again.event.event_id == first.event.event_id
    with pytest.raises(ConflictError):
        review.record_review(sync, ID, **{**kwargs, "outcome": "blocked"})


# ---------------------------------------------------------------------------
# wait is not satisfied by a review (D25)
# ---------------------------------------------------------------------------


def test_review_record_does_not_satisfy_wait(sync):
    with completion.running(sync.root, ID):
        pass  # the window ended; only a task_completed report may finish wait
    event = report(sync)
    assert completion.wait(sync, ID, timeout=5, poll=0.05) == ("finished", event)
    result = review.record_review(
        sync, ID, base="a" * 40, target="b" * 40, outcome="needs_changes",
        summary="fix the diff", completion_event_id=event.event_id,
    )
    assert result.event.type != "task_completed"
    # Past the report, the review alone never counts as a new report.
    status, found = completion.wait(
        sync, ID, since=event.event_id, timeout=0.2, poll=0.05
    )
    assert (status, found) == ("ended", None)
    # From the start, wait still returns the completion, not the review.
    status, found = completion.wait(sync, ID, timeout=5, poll=0.05)
    assert status == "finished"
    assert found.event_id == event.event_id


# ---------------------------------------------------------------------------
# list_reviews (the explicit read API)
# ---------------------------------------------------------------------------


def test_list_reviews(sync):
    first = report(sync)
    second = report(sync, delegation=OTHER_ID, task="Docs/Tasks/O.md")
    r1 = review.record_review(
        sync, ID, base="a" * 40, target="b" * 40, outcome="needs_changes",
        summary="fix", completion_event_id=first.event_id,
    )
    r2 = review.record_review(
        sync, OTHER_ID, base="c" * 40, target="d" * 40, outcome="pass",
        summary="ok", completion_event_id=second.event_id,
    )
    # Unrelated and malformed finding_reported events are skipped.
    sync.publish_event({"type": "finding_reported", "summary": "unrelated"})
    sync.publish_event(
        {
            "type": "finding_reported",
            "summary": "broken",
            "references": ["review:not-an-id"],
        }
    )
    sync.publish_event(
        {
            "type": "finding_reported",
            "summary": "incomplete",
            "references": [f"review:{ID}", "review-outcome:pass"],
        }
    )
    everything = review.list_reviews(sync)
    assert [r.event.event_id for r in everything] == [
        r1.event.event_id, r2.event.event_id,
    ]
    assert everything[0].delegation == ID
    assert everything[0].base == "a" * 40
    assert everything[0].target == "b" * 40
    assert everything[0].outcome == "needs_changes"
    assert everything[0].completion_event_id == first.event_id
    only = review.list_reviews(sync, ID)
    assert [r.event.event_id for r in only] == [r1.event.event_id]
    assert review.list_reviews(sync, "abcdefabcdef") == []
    with pytest.raises(ValidationError):
        review.list_reviews(sync, "bad-id")
    data = everything[0].to_json()
    assert data["event"]["event_id"] == r1.event.event_id
    assert json.loads(json.dumps(data)) == data


def test_list_reviews_on_readonly_instance(sync):
    event = report(sync)
    result = review.record_review(
        sync, ID, base="a" * 40, target="b" * 40, outcome="pass",
        summary="ok", completion_event_id=event.event_id,
    )
    with AgentSync.open_readonly(sync.root) as readonly:
        records = review.list_reviews(readonly, ID)
    assert [r.event.event_id for r in records] == [result.event.event_id]
