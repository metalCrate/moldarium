"""Knowledge records (M3, TASK-004) — acceptance criteria 1-9.

Real SQLite files, real subprocesses for the concurrency and CLI tests.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_sync import db, scanner
from agent_sync.core import AgentSync
from agent_sync.errors import StaleWriteError, ValidationError
from agent_sync.models import (
    KNOWLEDGE_CATEGORIES,
    KNOWLEDGE_STATUSES,
    RESERVED_EVENT_TYPES,
)

UNICODE = "Ünïcödé 测试 🚀 — café"


def record(id="test.record", **overrides) -> dict:
    base = {
        "id": id,
        "category": "finding",
        "statement": "a statement",
        "status": "hypothesis",
    }
    base.update(overrides)
    return base


def put(sync, rec, expected, **kwargs):
    return sync.put_knowledge(rec, expected_revision=expected, **kwargs)


@pytest.fixture
def sessions(sync):
    sync.register_session(
        "claude", session_id="s1", provider="anthropic", model="opus"
    )
    sync.register_session("qwen", session_id="s2")
    return ("s1", "s2")


# ---------------------------------------------------------------------------
# Acceptance 1: every field rule
# ---------------------------------------------------------------------------


class TestFieldRules:
    @pytest.mark.parametrize(
        "overrides, field",
        [
            # unknown and system-assigned fields
            ({"bogus": 1}, "bogus"),
            ({"revision": 1}, "revision"),
            ({"author": {"kind": "user"}}, "author"),
            ({"timestamp": "now"}, "timestamp"),
            ({"event_id": 1}, "event_id"),
            ({"disputed_by": []}, "disputed_by"),
            ({"review_reasons": []}, "review_reasons"),
            # id
            ({"id": None}, "id"),
            ({"id": ""}, "id"),
            ({"id": 3}, "id"),
            ({"id": "Upper"}, "id"),
            ({"id": "a..b"}, "id"),
            ({"id": ".a"}, "id"),
            ({"id": "a."}, "id"),
            ({"id": "a b"}, "id"),
            ({"id": "a/b"}, "id"),
            ({"id": "ä"}, "id"),
            ({"id": "a" * 201}, "id"),
            # category
            ({"category": None}, "category"),
            ({"category": "bogus"}, "category"),
            ({"category": 3}, "category"),
            # statement
            ({"statement": None}, "statement"),
            ({"statement": ""}, "statement"),
            ({"statement": "   "}, "statement"),
            ({"statement": "x" * 4001}, "statement"),
            ({"statement": 3}, "statement"),
            # status
            ({"status": None}, "status"),
            ({"status": "disputed"}, "status"),  # disputed is derived, not a status
            ({"status": 3}, "status"),
            # optional strings
            ({"system": 3}, "system"),
            ({"rationale": []}, "rationale"),
            # evidence
            ({"evidence": "e1"}, "evidence"),
            ({"evidence": [1]}, "evidence"),
            ({"status": "observed"}, "evidence"),
            ({"status": "observed", "evidence": []}, "evidence"),
            ({"status": "verified", "evidence": []}, "evidence"),
            # files
            ({"files": "a.py"}, "files"),
            ({"files": [1]}, "files"),
            ({"files": ["/abs/a.py"]}, "files"),
            ({"files": ["C:/a.py"]}, "files"),
            ({"files": ["../a.py"]}, "files"),
            ({"files": ["a/../b.py"]}, "files"),
            ({"files": ["."]}, "files"),
            # contradicts
            ({"contradicts": "test.record"}, "contradicts"),
            ({"contradicts": [1]}, "contradicts"),
            ({"contradicts": ["test.record"]}, "contradicts"),
            ({"contradicts": ["Bad Id"]}, "contradicts"),
            # superseded_by
            ({"status": "superseded"}, "superseded_by"),
            ({"superseded_by": "other.record"}, "superseded_by"),
            ({"status": "superseded", "superseded_by": "test.record"}, "superseded_by"),
            ({"status": "superseded", "superseded_by": "Bad Id"}, "superseded_by"),
            # invalidated needs a rationale
            ({"status": "invalidated"}, "rationale"),
            ({"status": "invalidated", "rationale": "  "}, "rationale"),
        ],
    )
    def test_invalid_input_names_the_field(self, sync, overrides, field):
        data = record(**overrides)
        if field == "id" and overrides.get("id") is None and "id" in overrides:
            del data["id"]  # missing id, not null id
        with pytest.raises(ValidationError) as exc:
            put(sync, data, 0, author_kind="user")
        assert exc.value.field == field

    def test_missing_required_fields(self, sync):
        for key in ("id", "category", "statement", "status"):
            data = record()
            del data[key]
            with pytest.raises(ValidationError) as exc:
                put(sync, data, 0, author_kind="user")
            assert exc.value.field == key

    def test_not_an_object(self, sync):
        for data in ([], "text", None, 3):
            with pytest.raises(ValidationError) as exc:
                put(sync, data, 0, author_kind="user")
            assert exc.value.field == "record"

    @pytest.mark.parametrize("category", KNOWLEDGE_CATEGORIES)
    def test_every_category_accepted(self, sync, category):
        result = put(sync, record(category=category), 0, author_kind="user")
        assert result.record.category == category

    @pytest.mark.parametrize("status", KNOWLEDGE_STATUSES)
    def test_every_status_accepted_with_companions(self, sync, status):
        if status == "superseded":
            put(sync, record(id="target.record"), 0, author_kind="user")
        companions = {
            "observed": {"evidence": ["e1"]},
            "verified": {"evidence": ["e1"]},
            "invalidated": {"rationale": "obsolete"},
            "superseded": {"superseded_by": "target.record"},
        }
        result = put(
            sync, record(status=status, **companions.get(status, {})),
            0, author_kind="user",
        )
        assert result.record.status == status

    def test_max_lengths_accepted(self, sync):
        result = put(
            sync, record(id="a" * 200, statement="x" * 4000), 0, author_kind="user"
        )
        assert result.record.id == "a" * 200
        assert len(result.record.statement) == 4000

    def test_dotted_id_segments(self, sync):
        result = put(
            sync, record(id="atmosphere.pressure_issue.cause-2_v1"),
            0, author_kind="user",
        )
        assert result.record.id == "atmosphere.pressure_issue.cause-2_v1"

    def test_duplicates_removed_keeping_order(self, sync):
        put(sync, record(id="t.one"), 0, author_kind="user")
        put(sync, record(id="t.two"), 0, author_kind="user")
        result = put(
            sync,
            record(
                evidence=["e2", "e1", "e2"],
                files=["src\\a.py", "./src/a.py", "b.py", "src/a.py"],
                contradicts=["t.two", "t.one", "t.two"],
            ),
            0,
            author_kind="user",
        )
        assert result.record.evidence == ["e2", "e1"]
        assert result.record.files == ["src/a.py", "b.py"]
        assert result.record.contradicts == ["t.two", "t.one"]

    def test_optional_strings_and_unicode_preserved(self, sync):
        result = put(
            sync,
            record(statement=UNICODE, system="atmosphere", rationale=UNICODE),
            0,
            author_kind="user",
        )
        assert result.record.statement == UNICODE
        assert result.record.system == "atmosphere"
        assert result.record.rationale == UNICODE

    def test_empty_optional_strings_allowed(self, sync):
        result = put(sync, record(system="", rationale=""), 0, author_kind="user")
        assert result.record.system == ""
        assert result.record.rationale == ""

    def test_unknown_contradicts_target(self, sync):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(contradicts=["no.such"]), 0, author_kind="user")
        assert exc.value.field == "contradicts"

    def test_unknown_superseded_by_target(self, sync):
        with pytest.raises(ValidationError) as exc:
            put(
                sync,
                record(status="superseded", superseded_by="no.such"),
                0, author_kind="user",
            )
        assert exc.value.field == "superseded_by"

    @pytest.mark.parametrize("target_status", ["superseded", "invalidated"])
    def test_superseded_by_must_be_active(self, sync, target_status):
        put(sync, record(id="target.record"), 0, author_kind="user")
        companions = (
            {"superseded_by": "third.record"}
            if target_status == "superseded"
            else {"rationale": "gone"}
        )
        if target_status == "superseded":
            put(sync, record(id="third.record"), 0, author_kind="user")
        put(
            sync,
            record(id="target.record", status=target_status, **companions),
            1, author_kind="user",
        )
        with pytest.raises(ValidationError) as exc:
            put(
                sync,
                record(status="superseded", superseded_by="target.record"),
                0, author_kind="user",
            )
        assert exc.value.field == "superseded_by"


# ---------------------------------------------------------------------------
# Acceptance 1: every permission rule
# ---------------------------------------------------------------------------


class TestPermissions:
    @pytest.mark.parametrize("kind", ["unknown", "external", "agent", "bogus"])
    def test_rejected_author_kinds(self, sync, kind):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(), 0, author_kind=kind)
        assert exc.value.field == "author_kind"

    def test_no_session_default_unknown_rejected(self, sync):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(), 0)
        assert exc.value.field == "author_kind"

    def test_session_with_explicit_author_kind_rejected(self, sync, sessions):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(), 0, session_id="s1", author_kind="user")
        assert exc.value.field == "author_kind"

    def test_unknown_session_rejected(self, sync):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(), 0, session_id="ghost")
        assert exc.value.field == "session_id"

    def test_session_cannot_set_accepted(self, sync, sessions):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(status="accepted"), 0, session_id="s1")
        assert exc.value.field == "status"

    def test_user_can_set_accepted(self, sync):
        result = put(sync, record(status="accepted"), 0, author_kind="user")
        assert result.record.status == "accepted"
        assert result.record.author.kind == "user"

    @pytest.mark.parametrize("status", ["accepted", "superseded", "invalidated"])
    def test_session_cannot_revise_protected_record(self, sync, sessions, status):
        companions = (
            {"superseded_by": "target.record"}
            if status == "superseded"
            else {"rationale": "gone"}
            if status == "invalidated"
            else {}
        )
        if status == "superseded":
            put(sync, record(id="target.record"), 0, author_kind="user")
        put(sync, record(status=status, **companions), 0, author_kind="user")
        with pytest.raises(ValidationError) as exc:
            put(sync, record(statement="changed"), 1, session_id="s1")
        assert exc.value.field == "status"
        # The user may revise it.
        result = put(
            sync, record(statement="changed", status=status, **companions),
            1, author_kind="user",
        )
        assert result.record.revision == 2

    def test_session_cannot_create_verified(self, sync, sessions):
        with pytest.raises(ValidationError) as exc:
            put(
                sync, record(status="verified", evidence=["e"]),
                0, session_id="s1",
            )
        assert exc.value.field == "status"

    def test_user_can_create_verified(self, sync):
        result = put(
            sync, record(status="verified", evidence=["e"]), 0, author_kind="user"
        )
        assert result.record.status == "verified"

    def test_session_cannot_verify_while_changing_statement(self, sync, sessions):
        put(sync, record(status="observed", evidence=["e"]), 0, session_id="s1")
        with pytest.raises(ValidationError) as exc:
            put(
                sync,
                record(statement="new statement", status="verified", evidence=["e"]),
                1, session_id="s2",
            )
        assert exc.value.field == "status"

    def test_session_cannot_verify_own_statement(self, sync, sessions):
        put(sync, record(status="observed", evidence=["e"]), 0, session_id="s1")
        with pytest.raises(ValidationError) as exc:
            put(
                sync, record(status="verified", evidence=["e"]),
                1, session_id="s1",
            )
        assert exc.value.field == "status"

    def test_different_session_can_verify(self, sync, sessions):
        put(sync, record(status="observed", evidence=["e"]), 0, session_id="s1")
        result = put(
            sync, record(status="verified", evidence=["e"]), 1, session_id="s2"
        )
        assert result.record.status == "verified"

    def test_user_can_verify_any_statement(self, sync, sessions):
        put(sync, record(status="observed", evidence=["e"]), 0, session_id="s1")
        result = put(
            sync, record(status="verified", evidence=["e"]), 1, author_kind="user"
        )
        assert result.record.status == "verified"

    def test_statement_authorship_tracks_last_statement_change(self, sync, sessions):
        # r1: s1 writes statement A. r2: s2 changes to statement B.
        put(sync, record(statement="A", status="observed", evidence=["e"]),
            0, session_id="s1")
        put(sync, record(statement="B", status="observed", evidence=["e"]),
            1, session_id="s2")
        # s1 may verify B (a different session wrote the current statement).
        result = put(
            sync, record(statement="B", status="verified", evidence=["e"]),
            2, session_id="s1",
        )
        assert result.record.status == "verified"

    def test_status_only_change_does_not_reset_statement_authorship(self, sync, sessions):
        # r1: s1 writes statement A. r2: s2 only changes the status.
        put(sync, record(statement="A", status="observed", evidence=["e"]),
            0, session_id="s1")
        put(sync, record(statement="A", status="hypothesis"), 1, session_id="s2")
        # The current statement is still s1's: s1 cannot verify it, s2 can.
        with pytest.raises(ValidationError):
            put(sync, record(statement="A", status="verified", evidence=["e"]),
                2, session_id="s1")
        result = put(
            sync, record(statement="A", status="verified", evidence=["e"]),
            2, session_id="s2",
        )
        assert result.record.status == "verified"

    def test_session_authorship_is_derived_from_session(self, sync, sessions):
        result = put(sync, record(), 0, session_id="s1")
        author = result.record.author
        assert author.kind == "agent"
        assert author.provider == "anthropic"
        assert author.model == "opus"
        assert author.session_id == "s1"


# ---------------------------------------------------------------------------
# Acceptance 2: stale writes, retries, confirmations, multi-process races
# ---------------------------------------------------------------------------


class TestRevisions:
    def test_create_and_update(self, sync):
        first = put(sync, record(), 0, author_kind="user")
        assert first.created is True
        assert first.record.revision == 1
        second = put(sync, record(statement="changed"), 1, author_kind="user")
        assert second.record.revision == 2
        history = sync.knowledge_history("test.record")
        assert [r.revision for r in history] == [1, 2]
        assert [r.statement for r in history] == ["a statement", "changed"]

    def test_stale_write_reports_expected_and_current(self, sync):
        put(sync, record(), 0, author_kind="user")
        put(sync, record(statement="v2"), 1, author_kind="user")
        with pytest.raises(StaleWriteError) as exc:
            put(sync, record(statement="v3"), 1, author_kind="user")
        assert exc.value.expected == 1
        assert exc.value.current == 2
        assert "1" in str(exc.value) and "2" in str(exc.value)
        assert len(sync.knowledge_history("test.record")) == 2

    def test_create_over_existing_is_stale(self, sync):
        put(sync, record(), 0, author_kind="user")
        with pytest.raises(StaleWriteError) as exc:
            put(sync, record(statement="other"), 0, author_kind="user")
        assert exc.value.expected == 0
        assert exc.value.current == 1

    def test_future_revision_is_stale(self, sync):
        with pytest.raises(StaleWriteError) as exc:
            put(sync, record(), 5, author_kind="user")
        assert exc.value.expected == 5
        assert exc.value.current == 0

    @pytest.mark.parametrize("bad", [-1, True, 1.5, "1", None])
    def test_invalid_expected_revision(self, sync, bad):
        with pytest.raises(ValidationError) as exc:
            put(sync, record(), bad, author_kind="user")
        assert exc.value.field == "expected_revision"

    def test_retry_after_lost_response(self, sync, sessions):
        first = put(sync, record(), 0, session_id="s1")
        events_before = sync.status().revision
        retry = put(sync, record(), 0, session_id="s1")
        assert retry.created is False
        assert retry.record.revision == 1
        assert retry.record.event_id == first.record.event_id
        assert retry.events == []
        assert sync.status().revision == events_before  # nothing new written
        assert len(sync.knowledge_history("test.record")) == 1

    def test_retry_with_different_content_is_stale(self, sync, sessions):
        put(sync, record(), 0, session_id="s1")
        with pytest.raises(StaleWriteError):
            put(sync, record(statement="different"), 0, session_id="s1")

    def test_retry_with_different_session_is_stale(self, sync, sessions):
        put(sync, record(), 0, session_id="s1")
        with pytest.raises(StaleWriteError):
            put(sync, record(), 0, session_id="s2")

    def test_retry_user_write(self, sync):
        put(sync, record(), 0, author_kind="user")
        retry = put(sync, record(), 0, author_kind="user")
        assert retry.created is False
        assert retry.record.revision == 1

    def test_retry_must_name_current_minus_one(self, sync):
        put(sync, record(), 0, author_kind="user")
        put(sync, record(statement="v2"), 1, author_kind="user")
        # Same content as r1, but expected 0 while current is 2: stale.
        with pytest.raises(StaleWriteError):
            put(sync, record(), 0, author_kind="user")

    def test_confirmation_writes_new_revision(self, sync):
        put(sync, record(), 0, author_kind="user")
        confirmation = put(sync, record(), 1, author_kind="user")
        assert confirmation.created is True
        assert confirmation.record.revision == 2
        assert len(confirmation.events) == 1

    def test_confirmation_clears_event_flags(self, sync):
        put(sync, record(files=["f.py"]), 0, author_kind="user")
        sync.publish_event(
            {"type": "issue_discovered", "summary": "bad", "invalidates": ["test.record"]}
        )
        assert sync.get_knowledge("test.record").review_reasons
        put(sync, record(files=["f.py"]), 1, author_kind="user")
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_history_unknown_id(self, sync):
        with pytest.raises(ValidationError) as exc:
            sync.knowledge_history("no.such")
        assert exc.value.field == "id"

    def test_get_unknown_id(self, sync):
        with pytest.raises(ValidationError) as exc:
            sync.get_knowledge("no.such")
        assert exc.value.field == "id"


RACE_WORKER = """
import json, sys
from pathlib import Path
from agent_sync.core import AgentSync
from agent_sync.errors import StaleWriteError
root, agent, statement, expected = (
    Path(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4]))
with AgentSync.open(root) as sync:
    session = sync.register_session(agent)
    rec = {"id": "race.record", "category": "finding",
           "statement": statement, "status": "hypothesis"}
    try:
        result = sync.put_knowledge(rec, expected_revision=expected,
                                    session_id=session.session_id)
    except StaleWriteError as exc:
        print(json.dumps({"stale": True, "expected": exc.expected,
                          "current": exc.current}))
    else:
        print(json.dumps({"stale": False, "created": result.created,
                          "revision": result.record.revision}))
"""


def launch(code, args, cwd, env):
    return subprocess.Popen(
        [sys.executable, "-c", code, *[str(a) for a in args]],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def collect(procs):
    results = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=180)
        assert proc.returncode == 0, stderr.decode("utf-8", "replace")
        results.append(json.loads(stdout.decode("utf-8")))
    return results


class TestMultiProcess:
    def test_four_processes_create_exactly_one_wins(self, project_root, cli_env):
        procs = [
            launch(
                RACE_WORKER,
                [project_root, f"agent-{i}", f"statement {i}", 0],
                project_root,
                cli_env,
            )
            for i in range(4)
        ]
        results = collect(procs)
        winners = [r for r in results if not r["stale"]]
        losers = [r for r in results if r["stale"]]
        assert len(winners) == 1
        assert winners[0]["created"] is True
        assert winners[0]["revision"] == 1
        assert len(losers) == 3
        assert all(r["current"] == 1 for r in losers)
        with AgentSync.open(project_root) as sync:
            assert len(sync.knowledge_history("race.record")) == 1

    def test_four_processes_update_exactly_one_wins(self, project_root, cli_env):
        with AgentSync.open(project_root) as sync:
            put(sync, record(id="race.record"), 0, author_kind="user")
        procs = [
            launch(
                RACE_WORKER,
                [project_root, f"agent-{i}", f"update {i}", 1],
                project_root,
                cli_env,
            )
            for i in range(4)
        ]
        results = collect(procs)
        winners = [r for r in results if not r["stale"]]
        losers = [r for r in results if r["stale"]]
        assert len(winners) == 1
        assert winners[0]["revision"] == 2
        assert len(losers) == 3
        assert all(r["current"] == 2 for r in losers)
        with AgentSync.open(project_root) as sync:
            history = sync.knowledge_history("race.record")
            assert len(history) == 2
            assert history[1].statement.startswith("update ")


# ---------------------------------------------------------------------------
# Acceptance 3: contradicting an accepted record
# ---------------------------------------------------------------------------


class TestDispute:
    def test_accepted_record_stays_accepted_and_becomes_disputed(self, sync, sessions):
        decision = record(id="arch.decision", category="decision", statement="use X")
        put(sync, decision, 0, session_id="s1")
        put(sync, {**decision, "status": "accepted"}, 1, author_kind="user")
        against = record(
            id="arch.against", statement="X fails", status="observed",
            evidence=["report.md"], contradicts=["arch.decision"],
        )
        result = put(sync, against, 0, session_id="s2")
        # A high-priority conflict_detected event naming both sides.
        conflict_events = [e for e in result.events if e.type == "conflict_detected"]
        assert len(conflict_events) == 1
        assert conflict_events[0].priority == "high"
        assert "arch.against" in conflict_events[0].summary
        assert "arch.decision" in conflict_events[0].summary

        disputed = sync.get_knowledge("arch.decision")
        assert disputed.status == "accepted"  # status untouched (D17)
        assert disputed.disputed_by == ["arch.against"]
        assert {"reason": "disputed"} in disputed.review_reasons
        conflicts = sync.list_conflicts()
        assert len(conflicts) == 1
        assert {conflicts[0].a.id, conflicts[0].b.id} == {"arch.against", "arch.decision"}

        # Invalidating the contradicting record ends the dispute.
        put(
            sync, {**against, "status": "invalidated", "rationale": "measurement error"},
            1, author_kind="user",
        )
        disputed = sync.get_knowledge("arch.decision")
        assert disputed.status == "accepted"
        assert disputed.disputed_by == []
        assert disputed.review_reasons == []
        assert sync.list_conflicts() == []

    def test_session_cannot_strip_accepted_status_by_disagreeing(self, sync, sessions):
        decision = record(id="arch.decision", category="decision", status="accepted")
        put(sync, decision, 0, author_kind="user")
        with pytest.raises(ValidationError):
            put(
                sync,
                {**decision, "statement": "use Y instead", "status": "hypothesis"},
                1, session_id="s1",
            )
        assert sync.get_knowledge("arch.decision").status == "accepted"

    def test_mutual_contradiction_reported_once(self, sync, sessions):
        put(sync, record(id="a.one"), 0, session_id="s1")
        put(sync, record(id="b.two", contradicts=["a.one"]), 0, session_id="s2")
        put(sync, record(id="a.one", contradicts=["b.two"]), 1, session_id="s1")
        conflicts = sync.list_conflicts()
        assert len(conflicts) == 1
        assert conflicts[0].a.id == "a.one"
        assert conflicts[0].b.id == "b.two"
        assert sync.get_knowledge("a.one").disputed_by == ["b.two"]
        assert sync.get_knowledge("b.two").disputed_by == ["a.one"]

    def test_inactive_records_do_not_conflict(self, sync, sessions):
        put(sync, record(id="a.one"), 0, author_kind="user")
        put(
            sync,
            record(id="b.two", status="invalidated", rationale="gone",
                   contradicts=["a.one"]),
            0, author_kind="user",
        )
        assert sync.list_conflicts() == []
        assert sync.get_knowledge("a.one").disputed_by == []

    def test_conflict_event_only_for_added_targets(self, sync, sessions):
        put(sync, record(id="t.one"), 0, author_kind="user")
        put(sync, record(id="t.two"), 0, author_kind="user")
        r1 = put(sync, record(contradicts=["t.one"]), 0, session_id="s1")
        assert [e.type for e in r1.events] == ["knowledge_updated", "conflict_detected"]
        r2 = put(
            sync, record(statement="v2", contradicts=["t.one"]), 1, session_id="s1"
        )
        assert [e.type for e in r2.events] == ["knowledge_updated"]
        r3 = put(
            sync, record(statement="v3", contradicts=["t.one", "t.two"]),
            2, session_id="s1",
        )
        assert [e.type for e in r3.events] == ["knowledge_updated", "conflict_detected"]
        assert "t.two" in r3.events[1].summary
        assert "t.one" not in r3.events[1].summary

    def test_conflicts_sorted_and_complete(self, sync, sessions):
        for kid in ("c.three", "a.one", "b.two"):
            put(sync, record(id=kid), 0, author_kind="user")
        put(sync, record(id="a.one", contradicts=["b.two"]), 1, author_kind="user")
        put(sync, record(id="b.two", contradicts=["c.three"]), 1, author_kind="user")
        conflicts = sync.list_conflicts()
        assert [(c.a.id, c.b.id) for c in conflicts] == [
            ("a.one", "b.two"), ("b.two", "c.three")
        ]


# ---------------------------------------------------------------------------
# Acceptance 4: review flags (D18)
# ---------------------------------------------------------------------------


class TestReviewFlags:
    def test_invalidated_by_event_reports_latest_only(self, sync):
        put(sync, record(), 0, author_kind="user")
        first = sync.publish_event(
            {"type": "issue_discovered", "summary": "one", "invalidates": ["test.record"]}
        )
        second = sync.publish_event(
            {"type": "issue_discovered", "summary": "two", "invalidates": ["test.record"]}
        )
        reasons = sync.get_knowledge("test.record").review_reasons
        assert reasons == [
            {"reason": "invalidated_by_event", "event_id": second.event.event_id}
        ]
        assert first.event.event_id < second.event.event_id

    def test_files_changed_from_published_change(self, sync):
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        event = sync.publish_event(
            {
                "type": "implementation_changed",
                "summary": "edit",
                "changed_files": ["src/a.py"],
            },
            author_kind="user",
        )
        reasons = sync.get_knowledge("test.record").review_reasons
        assert reasons == [{"reason": "files_changed", "event_id": event.event.event_id}]

    @pytest.mark.skipif(os.name != "nt", reason="normcase is identity on POSIX")
    def test_files_changed_compares_normcase_on_windows(self, sync):
        put(sync, record(files=["src/A.py"]), 0, author_kind="user")
        event = sync.publish_event(
            {
                "type": "implementation_changed",
                "summary": "edit",
                "changed_files": ["src/a.py"],
            },
            author_kind="user",
        )
        assert sync.get_knowledge("test.record").review_reasons == [
            {"reason": "files_changed", "event_id": event.event.event_id}
        ]

    def test_files_changed_from_external_change(self, sync, project_root):
        (project_root / "src").mkdir()
        (project_root / "src" / "a.py").write_text("v1", encoding="utf-8")
        sync.detect_changes()  # baseline
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        (project_root / "src" / "a.py").write_text("v2", encoding="utf-8")
        result = sync.detect_changes()
        assert result.status == "changed"
        # TASK-049 (D37): the edit also breaks the content anchor recorded
        # at write time, so anchor_changed is derived next to files_changed.
        assert sync.get_knowledge("test.record").review_reasons == [
            {"reason": "files_changed", "event_id": result.event.event_id},
            {"reason": "anchor_changed", "paths": ["src/a.py"]},
        ]

    @pytest.mark.parametrize("source", ["invalidates", "published", "external"])
    def test_confirmation_clears_each_flag(self, sync, project_root, source):
        files = ["src/a.py"] if source != "invalidates" else []
        if source == "external":
            (project_root / "src").mkdir()
            (project_root / "src" / "a.py").write_text("v1", encoding="utf-8")
            sync.detect_changes()
        put(sync, record(files=files), 0, author_kind="user")
        if source == "invalidates":
            sync.publish_event(
                {"type": "issue_discovered", "summary": "x", "invalidates": ["test.record"]}
            )
        elif source == "published":
            sync.publish_event(
                {"type": "implementation_changed", "summary": "x",
                 "changed_files": ["src/a.py"]},
                author_kind="user",
            )
        else:
            (project_root / "src" / "a.py").write_text("v2", encoding="utf-8")
            assert sync.detect_changes().status == "changed"
        assert sync.get_knowledge("test.record").review_reasons
        put(sync, record(files=files), 1, author_kind="user")  # confirmation
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_any_new_revision_clears_event_flags(self, sync):
        put(sync, record(), 0, author_kind="user")
        sync.publish_event(
            {"type": "issue_discovered", "summary": "x", "invalidates": ["test.record"]}
        )
        put(sync, record(statement="changed"), 1, author_kind="user")
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_event_before_latest_revision_does_not_flag(self, sync):
        sync.publish_event(
            {"type": "issue_discovered", "summary": "x", "invalidates": ["test.record"]}
        )
        put(sync, record(), 0, author_kind="user")
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_disputed_survives_confirmation(self, sync, sessions):
        put(sync, record(id="target.rec"), 0, author_kind="user")
        put(sync, record(contradicts=["target.rec"]), 0, session_id="s1")
        put(sync, record(id="target.rec"), 1, author_kind="user")  # confirmation
        reasons = sync.get_knowledge("target.rec").review_reasons
        assert reasons == [{"reason": "disputed"}]

    def test_own_events_never_flag_the_record(self, sync, sessions):
        put(sync, record(id="target.rec"), 0, author_kind="user")
        result = put(
            sync,
            record(files=["src/a.py"], contradicts=["target.rec"]),
            0, session_id="s1",
        )
        assert len(result.events) == 2  # knowledge_updated + conflict_detected
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_all_reasons_in_order(self, sync, sessions):
        put(sync, record(id="target.rec", files=["f.py"]), 0, author_kind="user")
        put(sync, record(contradicts=["target.rec"]), 0, session_id="s1")
        inv = sync.publish_event(
            {"type": "issue_discovered", "summary": "x", "invalidates": ["target.rec"]}
        )
        changed = sync.publish_event(
            {"type": "implementation_changed", "summary": "x", "changed_files": ["f.py"]},
            author_kind="user",
        )
        reasons = sync.get_knowledge("target.rec").review_reasons
        assert reasons == [
            {"reason": "disputed"},
            {"reason": "invalidated_by_event", "event_id": inv.event.event_id},
            {"reason": "files_changed", "event_id": changed.event.event_id},
        ]

    def test_flags_never_change_the_record(self, sync):
        put(sync, record(files=["f.py"]), 0, author_kind="user")
        before = sync.get_knowledge("test.record")
        sync.publish_event(
            {"type": "issue_discovered", "summary": "x",
             "invalidates": ["test.record"], "changed_files": ["f.py"]}
        )
        after = sync.get_knowledge("test.record")
        assert after.revision == before.revision
        assert after.statement == before.statement
        assert after.status == before.status
        assert after.event_id == before.event_id


# ---------------------------------------------------------------------------
# Acceptance 5: event types, summaries, D19
# ---------------------------------------------------------------------------


class TestEvents:
    @pytest.mark.parametrize(
        "status, expected_type",
        [
            ("proposed", "decision_proposed"),
            ("accepted", "decision_accepted"),
            ("superseded", "decision_superseded"),
            ("observed", "knowledge_updated"),
            ("hypothesis", "knowledge_updated"),
            ("verified", "knowledge_updated"),
            ("invalidated", "knowledge_updated"),
        ],
    )
    def test_decision_event_types(self, sync, status, expected_type):
        companions = {
            "observed": {"evidence": ["e"]},
            "verified": {"evidence": ["e"]},
            "invalidated": {"rationale": "gone"},
            "superseded": {"superseded_by": "target.rec"},
        }
        if status == "superseded":
            put(sync, record(id="target.rec"), 0, author_kind="user")
        result = put(
            sync,
            record(category="decision", status=status, **companions.get(status, {})),
            0, author_kind="user",
        )
        assert [e.type for e in result.events] == [expected_type]

    @pytest.mark.parametrize("status", ["proposed", "accepted"])
    def test_non_decision_categories_use_knowledge_updated(self, sync, status):
        result = put(
            sync, record(category="finding", status=status), 0, author_kind="user"
        )
        assert [e.type for e in result.events] == ["knowledge_updated"]

    def test_summary_format_and_fields(self, sync, sessions):
        result = put(
            sync,
            record(statement="diffusion may be the cause", evidence=["report.md", "log.txt"]),
            0, session_id="s1",
        )
        event = result.events[0]
        assert event.summary == (
            "test.record r1 (hypothesis): diffusion may be the cause"
        )
        details = json.loads(event.details)
        assert details == {
            "knowledge_id": "test.record", "revision": 1, "status": "hypothesis"
        }
        assert event.references == ["report.md", "log.txt"]
        assert event.changed_files == []
        assert event.author.kind == "agent"
        assert event.author.session_id == "s1"
        assert event.timestamp == result.record.timestamp
        assert event.event_id == result.record.event_id

    def test_long_summary_cut_to_500_keeps_status(self, sync):
        result = put(sync, record(statement="x" * 4000), 0, author_kind="user")
        summary = result.events[0].summary
        assert len(summary) == 500
        assert summary.startswith("test.record r1 (hypothesis): ")

    def test_hypothesis_summary_never_reads_as_fact(self, sync):
        result = put(
            sync, record(statement="numerical diffusion causes the defect"),
            0, author_kind="user",
        )
        assert "(hypothesis)" in result.events[0].summary

    @pytest.mark.parametrize("event_type", sorted(RESERVED_EVENT_TYPES))
    def test_publish_rejects_reserved_types(self, sync, event_type):
        with pytest.raises(ValidationError) as exc:
            sync.publish_event({"type": event_type, "summary": "nope"})
        assert exc.value.field == "type"
        assert sync.status().revision == 0

    def test_revisions_append_only_at_sql_level(self, sync):
        put(sync, record(), 0, author_kind="user")
        conn = sqlite3.connect(str(sync.db_path))
        try:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(
                    "UPDATE knowledge_revisions SET statement = 'tampered'"
                )
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute("DELETE FROM knowledge_revisions")
            row = conn.execute(
                "SELECT statement FROM knowledge_revisions"
            ).fetchone()
            assert row[0] == "a statement"
        finally:
            conn.close()

    def test_failure_between_event_and_revision_leaves_neither(self, sync):
        put(sync, record(), 0, author_kind="user")
        revision_before = sync.status().revision
        sync._conn.execute(
            "CREATE TRIGGER boom BEFORE INSERT ON knowledge_revisions "
            "WHEN NEW.statement = 'boom' "
            "BEGIN SELECT RAISE(ABORT, 'forced failure'); END"
        )
        try:
            with pytest.raises(sqlite3.IntegrityError, match="forced failure"):
                put(sync, record(statement="boom"), 1, author_kind="user")
        finally:
            sync._conn.execute("DROP TRIGGER boom")
        assert sync.status().revision == revision_before  # event rolled back
        assert len(sync.knowledge_history("test.record")) == 1

    def test_conflict_event_details(self, sync, sessions):
        put(sync, record(id="target.rec"), 0, author_kind="user")
        result = put(sync, record(contradicts=["target.rec"]), 0, session_id="s1")
        event = result.events[1]
        assert event.type == "conflict_detected"
        assert event.priority == "high"
        assert json.loads(event.details) == {
            "knowledge_id": "test.record", "contradicts": ["target.rec"]
        }
        assert event.changed_files == []


# ---------------------------------------------------------------------------
# Acceptance 6 (listing/search) and the read API
# ---------------------------------------------------------------------------


class TestListAndSearch:
    def seed(self, sync):
        put(sync, record(id="b.hyp", system="atmosphere"), 0, author_kind="user")
        put(
            sync,
            record(id="a.dec", category="decision", status="accepted", system="solver"),
            0, author_kind="user",
        )
        put(
            sync,
            record(id="c.old", status="invalidated", rationale="gone", system="atmosphere"),
            0, author_kind="user",
        )

    def test_list_default_excludes_inactive_and_sorts_by_id(self, sync):
        self.seed(sync)
        assert [r.id for r in sync.list_knowledge()] == ["a.dec", "b.hyp"]

    def test_list_all_includes_inactive(self, sync):
        self.seed(sync)
        assert [r.id for r in sync.list_knowledge(include_inactive=True)] == [
            "a.dec", "b.hyp", "c.old"
        ]

    def test_list_filters(self, sync):
        self.seed(sync)
        assert [r.id for r in sync.list_knowledge(status="accepted")] == ["a.dec"]
        assert [r.id for r in sync.list_knowledge(category="decision")] == ["a.dec"]
        assert [r.id for r in sync.list_knowledge(system="atmosphere")] == ["b.hyp"]
        assert [
            r.id for r in sync.list_knowledge(system="atmosphere", include_inactive=True)
        ] == ["b.hyp", "c.old"]
        assert sync.list_knowledge(status="hypothesis", category="decision") == []

    @pytest.mark.parametrize(
        "kwargs, field",
        [
            ({"status": "bogus"}, "status"),
            ({"category": "bogus"}, "category"),
            ({"system": 3}, "system"),
        ],
    )
    def test_list_invalid_filters(self, sync, kwargs, field):
        with pytest.raises(ValidationError) as exc:
            sync.list_knowledge(**kwargs)
        assert exc.value.field == field

    def test_search_casefold_and_terms(self, sync):
        put(
            sync,
            record(id="pressure.cause", statement="Numerical Diffusion may contribute",
                   system="Atmosphere", rationale="see REPORT"),
            0, author_kind="user",
        )
        put(sync, record(id="other.rec", statement="unrelated"), 0, author_kind="user")
        assert [r.id for r in sync.search_knowledge("DIFFUSION")] == ["pressure.cause"]
        assert [r.id for r in sync.search_knowledge("numerical atmosphere")] == ["pressure.cause"]
        assert [r.id for r in sync.search_knowledge("report")] == ["pressure.cause"]
        assert [r.id for r in sync.search_knowledge("pressure")] == ["pressure.cause"]
        assert sync.search_knowledge("diffusion unrelated") == []

    def test_search_casefold_sharp_s(self, sync):
        put(sync, record(id="street.rec", statement="Straße"), 0, author_kind="user")
        assert [r.id for r in sync.search_knowledge("STRASSE")] == ["street.rec"]
        assert [r.id for r in sync.search_knowledge("straße")] == ["street.rec"]

    def test_search_orders_by_id_and_excludes_inactive(self, sync):
        put(sync, record(id="z.rec", statement="shared term"), 0, author_kind="user")
        put(sync, record(id="a.rec", statement="shared term"), 0, author_kind="user")
        put(
            sync,
            record(id="m.rec", statement="shared term", status="invalidated", rationale="x"),
            0, author_kind="user",
        )
        assert [r.id for r in sync.search_knowledge("shared")] == ["a.rec", "z.rec"]
        assert [r.id for r in sync.search_knowledge("shared", include_inactive=True)] == [
            "a.rec", "m.rec", "z.rec"
        ]

    def test_search_blank_query_rejected(self, sync):
        with pytest.raises(ValidationError) as exc:
            sync.search_knowledge("   ")
        assert exc.value.field == "query"

    def test_output_shape(self, sync, sessions):
        result = put(sync, record(), 0, session_id="s1")
        data = result.record.to_json()
        assert set(data) == {
            "id", "category", "statement", "status", "system", "rationale",
            "evidence", "files", "contradicts", "superseded_by",
            "revision", "author", "timestamp", "event_id",
            "disputed_by", "review_reasons",
        }
        assert data["disputed_by"] == []
        assert data["review_reasons"] == []
        assert data["author"]["session_id"] == "s1"


# ---------------------------------------------------------------------------
# Acceptance 7: export / import
# ---------------------------------------------------------------------------


class TestExportImport:
    def seed(self, sync, sessions):
        s1, _s2 = sessions
        put(
            sync,
            record(id="a.one", statement=UNICODE, status="observed",
                   evidence=["e1", "e2"], files=["src/a.py"], system="atmosphere"),
            0, session_id=s1,
        )
        put(
            sync,
            record(id="a.one", statement="revised " + UNICODE, status="verified",
                   evidence=["e1"], rationale="checked"),
            1, author_kind="user",
        )
        put(sync, record(id="b.two", category="decision", status="proposed"),
            0, author_kind="user")
        put(sync, record(id="b.two", category="decision", status="accepted"),
            1, author_kind="user")
        put(
            sync,
            record(id="c.three", statement="against", status="observed",
                   evidence=["x"], contradicts=["b.two"]),
            0, session_id=s1,
        )

    def test_roundtrip_identical_bytes(self, sync, sessions, tmp_path):
        self.seed(sync, sessions)
        path = sync.export_knowledge()
        assert path == sync.root / ".agent-sync" / "export" / "records.json"
        assert path.is_file()
        # Deterministic: exporting again gives the same bytes.
        assert sync.export_knowledge().read_bytes() == path.read_bytes()
        # No temporary files left behind.
        assert [p.name for p in path.parent.iterdir()] == ["records.json"]

        fresh = tmp_path / "fresh proj"
        with AgentSync.init(fresh) as sync2:
            count = sync2.import_knowledge(path)
            assert count == 5
            for kid in ("a.one", "b.two", "c.three"):
                original = sync.knowledge_history(kid)
                imported = sync2.knowledge_history(kid)
                assert len(original) == len(imported)
                for before, after in zip(original, imported):
                    assert before.to_json() | {"event_id": None} == (
                        after.to_json() | {"event_id": None}
                    )
            # One knowledge_updated event by user; every revision refers to it.
            events = sync2.get_events()
            assert len(events) == 1
            assert events[0].type == "knowledge_updated"
            assert events[0].author.kind == "user"
            for kid in ("a.one", "b.two", "c.three"):
                for revision in sync2.knowledge_history(kid):
                    assert revision.event_id == events[0].event_id
            # Derived state survives too.
            assert sync2.get_knowledge("b.two").disputed_by == ["c.three"]
            assert len(sync2.list_conflicts()) == 1
            again = sync2.export_knowledge()
            assert again.read_bytes() == path.read_bytes()

    def test_import_into_store_with_records_changes_nothing(self, sync, sessions, tmp_path):
        self.seed(sync, sessions)
        path = sync.export_knowledge()
        events_before = sync.status().revision
        with pytest.raises(ValidationError) as exc:
            sync.import_knowledge(path)
        assert exc.value.field == "import"
        assert sync.status().revision == events_before
        assert len(sync.knowledge_history("a.one")) == 2

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda d: d.update(bogus=1),
            lambda d: d.update(schema_version=3),
            lambda d: d.update(records="nope"),
            lambda d: d["records"].append(d["records"][0]),  # duplicate id
            lambda d: d["records"][0].update(id="Bad Id"),
            lambda d: d["records"][0].update(revisions=[]),
            lambda d: d["records"][0]["revisions"].reverse(),  # out of order
            lambda d: d["records"][0]["revisions"][0].update(revision=2),
            lambda d: d["records"][0]["revisions"][0].update(bogus=1),
            lambda d: d["records"][-1]["revisions"][-1].pop("anchors"),
            lambda d: d["records"][-1]["revisions"][-1].update(
                files=["a.py"], anchors=[{"path": "../a.py", "digest": "sha256:" + "a" * 64}]),
            lambda d: d["records"][-1]["revisions"][-1].update(
                files=["a.py"], anchors=[{"path": "a.py", "digest": "invalid"}]),
            lambda d: d["records"][-1]["revisions"][-1].update(
                files=["a.py"], anchors=[{"path": "a.py", "digest": "sha256:" + "a" * 64}] * 2),
            lambda d: d["records"][0]["revisions"][0].update(status="observed", evidence=[]),
            lambda d: d["records"][0]["revisions"][0].update(contradicts=["no.such"]),
            lambda d: d["records"][0]["revisions"][0].update(contradicts=["a.one"]),
            lambda d: d["records"][0]["revisions"][0].update(author={"kind": "external"}),
            lambda d: d["records"][0]["revisions"][0].update(
                author={"kind": "agent", "provider": None, "model": None, "session_id": None}),
            lambda d: d["records"][0]["revisions"][0].update(
                author={"kind": "user", "provider": None, "model": None, "session_id": "s1"}),
            lambda d: d["records"][0]["revisions"][0].update(timestamp=""),
            lambda d: d["records"][0]["revisions"][0].pop("timestamp"),
        ],
    )
    def test_invalid_import_changes_nothing(self, sync, sessions, tmp_path, mutate):
        self.seed(sync, sessions)
        path = sync.export_knowledge()
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        fresh = tmp_path / "fresh"
        with AgentSync.init(fresh) as sync2:
            with pytest.raises(ValidationError):
                sync2.import_knowledge(bad)
            assert sync2.status().revision == 0
            assert sync2.list_knowledge(include_inactive=True) == []

    def test_import_not_json_and_missing_file(self, sync, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValidationError):
            sync.import_knowledge(bad)
        from agent_sync.errors import AgentSyncError
        with pytest.raises(AgentSyncError):
            sync.import_knowledge(tmp_path / "missing.json")
        assert sync.status().revision == 0

    def test_import_tolerates_bom(self, sync, sessions, tmp_path):
        self.seed(sync, sessions)
        path = sync.export_knowledge()
        bom = tmp_path / "bom.json"
        bom.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
        fresh = tmp_path / "fresh"
        with AgentSync.init(fresh) as sync2:
            assert sync2.import_knowledge(bom) == 5

    def test_export_empty_store(self, sync, tmp_path):
        path = sync.export_knowledge()
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "schema_version": 2, "records": []
        }
        fresh = tmp_path / "fresh"
        with AgentSync.init(fresh) as sync2:
            assert sync2.import_knowledge(path) == 0
            assert sync2.get_events()[0].type == "knowledge_updated"

    def test_export_causes_no_detected_change(self, sync, project_root):
        sync.detect_changes()  # baseline
        put(sync, record(), 0, author_kind="user")
        sync.export_knowledge()
        result = sync.detect_changes()
        assert result.status == "unchanged"
        assert result.event is None

    def test_import_preserves_superseded_history(self, sync, tmp_path):
        put(sync, record(id="new.rec"), 0, author_kind="user")
        put(sync, record(id="old.rec"), 0, author_kind="user")
        put(
            sync,
            record(id="old.rec", status="superseded", superseded_by="new.rec"),
            1, author_kind="user",
        )
        # new.rec later becomes superseded too; old.rec's historical reference
        # must still import (activeness held at write time).
        put(sync, record(id="newest.rec"), 0, author_kind="user")
        put(
            sync,
            record(id="new.rec", status="superseded", superseded_by="newest.rec"),
            1, author_kind="user",
        )
        path = sync.export_knowledge()
        fresh = tmp_path / "fresh"
        with AgentSync.init(fresh) as sync2:
            assert sync2.import_knowledge(path) == 5
            assert sync2.export_knowledge().read_bytes() == path.read_bytes()
            history = sync2.knowledge_history("old.rec")
            assert history[1].superseded_by == "new.rec"


# ---------------------------------------------------------------------------
# Acceptance 8: a version 2 database upgrades without loss
# ---------------------------------------------------------------------------


def test_v2_database_with_data_upgrades_without_loss(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
    with AgentSync.init(root) as sync:
        sync.register_session("old-agent", session_id="s1")
        sync.publish_event({"type": "finding_reported", "summary": "v2 event"})
        (root / "a.txt").write_text("one", encoding="utf-8")
        assert sync.detect_changes().status == "baseline_created"
    conn = sqlite3.connect(str(root / ".agent-sync" / "runtime" / "state.db"))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()

    monkeypatch.undo()
    with AgentSync.open(root) as sync:
        # TASK-005: schema version is now 4 (hook state and tracked edits).
        assert sync._conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert [e.summary for e in sync.get_events()] == ["v2 event"]
        assert sync.get_session("s1").agent == "old-agent"
        assert sync.detect_changes().status == "unchanged"
        # The new knowledge API works on the upgraded database.
        result = put(sync, record(), 0, session_id="s1")
        assert result.record.revision == 1
        assert sync.list_knowledge()[0].id == "test.record"


# ---------------------------------------------------------------------------
# Acceptance 9: every CLI command, with non-ASCII text
# ---------------------------------------------------------------------------


def out_json(proc):
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(proc.stdout.decode("utf-8"))


def err_text(proc):
    return proc.stderr.decode("utf-8", "replace")


@pytest.fixture
def cli(project_root, run_cli):
    def call(*args, input=None, env=None, cwd=None):
        return run_cli(
            list(args), cwd if cwd is not None else project_root,
            input=input, env=env,
        )

    return call


def write_record_file(tmp_path, rec, bom=False):
    path = tmp_path / "record.json"
    raw = json.dumps(rec, ensure_ascii=False).encode("utf-8")
    path.write_bytes(b"\xef\xbb\xbf" + raw if bom else raw)
    return path


class TestCliKnowledge:
    def test_put_file_bom_unicode_session(self, cli, tmp_path):
        out_json(cli("session", "start", "--agent", "claude", "--id", "s1", "--json"))
        path = write_record_file(
            tmp_path, record(statement=UNICODE), bom=True
        )
        data = out_json(
            cli("knowledge", "put", str(path), "--expected-revision", "0",
                "--session", "s1", "--json")
        )
        assert data["created"] is True
        assert data["record"]["statement"] == UNICODE
        assert data["record"]["author"]["kind"] == "agent"
        assert data["record"]["author"]["session_id"] == "s1"
        assert data["events"][0]["type"] == "knowledge_updated"
        assert data["events"][0]["summary"].endswith(UNICODE)

    def test_put_stdin_as_user_unicode(self, cli):
        rec = record(status="observed", evidence=[UNICODE], statement=UNICODE)
        proc = cli(
            "knowledge", "put", "-", "--expected-revision", "0",
            "--as-user", "--json",
            input=json.dumps(rec, ensure_ascii=False).encode("utf-8"),
        )
        data = out_json(proc)
        assert data["record"]["author"]["kind"] == "user"
        assert data["record"]["statement"] == UNICODE

    def test_put_env_session(self, cli):
        out_json(cli("session", "start", "--agent", "claude", "--id", "s1", "--json"))
        proc = cli(
            "knowledge", "put", "-", "--expected-revision", "0", "--json",
            input=json.dumps(record()).encode("utf-8"),
            env={"AGENT_SYNC_SESSION": "s1"},
        )
        assert out_json(proc)["record"]["author"]["session_id"] == "s1"

    def test_put_retry_human(self, cli, tmp_path):
        path = write_record_file(tmp_path, record())
        out_json(cli("knowledge", "put", str(path), "--expected-revision", "0",
                     "--as-user", "--json"))
        proc = cli("knowledge", "put", str(path), "--expected-revision", "0", "--as-user")
        assert proc.returncode == 0
        assert b"already current" in proc.stdout

    def test_put_no_session_exit_1(self, cli):
        proc = cli(
            "knowledge", "put", "-", "--expected-revision", "0",
            input=json.dumps(record()).encode("utf-8"),
        )
        assert proc.returncode == 1
        assert "author_kind" in err_text(proc)
        assert "Traceback" not in err_text(proc)

    def test_put_as_user_with_session_exit_2(self, cli):
        proc = cli(
            "knowledge", "put", "-", "--expected-revision", "0",
            "--as-user", "--session", "s1",
        )
        assert proc.returncode == 2
        assert "Traceback" not in err_text(proc)

    def test_put_expected_revision_usage_errors(self, cli):
        assert cli("knowledge", "put", "-", "--as-user").returncode == 2
        assert cli(
            "knowledge", "put", "-", "--expected-revision", "abc", "--as-user"
        ).returncode == 2

    def test_put_stale_exit_1(self, cli, tmp_path):
        path = write_record_file(tmp_path, record())
        out_json(cli("knowledge", "put", str(path), "--expected-revision", "0",
                     "--as-user", "--json"))
        other = write_record_file(tmp_path, record(statement="different"))
        proc = cli("knowledge", "put", str(other), "--expected-revision", "0", "--as-user")
        assert proc.returncode == 1
        text = err_text(proc)
        assert "stale" in text
        assert len(text.strip().splitlines()) == 1
        assert "Traceback" not in text

    def test_put_invalid_input_exit_1(self, cli, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        assert cli("knowledge", "put", str(bad), "--expected-revision", "0",
                   "--as-user").returncode == 1
        assert cli("knowledge", "put", str(tmp_path / "missing.json"),
                   "--expected-revision", "0", "--as-user").returncode == 1
        proc = cli(
            "knowledge", "put", "-", "--expected-revision", "0", "--as-user",
            input=json.dumps(record(bogus=1)).encode("utf-8"),
        )
        assert proc.returncode == 1
        assert "bogus" in err_text(proc)

    def test_list_filters_and_all(self, cli, project_root):
        with AgentSync.open(project_root) as sync:
            put(sync, record(id="b.hyp", system="atmosphere"), 0, author_kind="user")
            put(sync, record(id="a.dec", category="decision", status="accepted"),
                0, author_kind="user")
            put(sync, record(id="c.old", status="invalidated", rationale="gone"),
                0, author_kind="user")
        data = out_json(cli("knowledge", "list", "--json"))
        assert [r["id"] for r in data["records"]] == ["a.dec", "b.hyp"]
        data = out_json(cli("knowledge", "list", "--status", "accepted", "--json"))
        assert [r["id"] for r in data["records"]] == ["a.dec"]
        data = out_json(cli("knowledge", "list", "--category", "decision", "--json"))
        assert [r["id"] for r in data["records"]] == ["a.dec"]
        data = out_json(cli("knowledge", "list", "--system", "atmosphere", "--json"))
        assert [r["id"] for r in data["records"]] == ["b.hyp"]
        data = out_json(cli("knowledge", "list", "--all", "--json"))
        assert [r["id"] for r in data["records"]] == ["a.dec", "b.hyp", "c.old"]
        proc = cli("knowledge", "list")
        assert proc.returncode == 0
        assert "(accepted)".encode("utf-8") in proc.stdout
        assert "(hypothesis)".encode("utf-8") in proc.stdout

    def test_list_human_marks_disputed_and_review(self, cli, project_root):
        with AgentSync.open(project_root) as sync:
            sync.register_session("qwen", session_id="s1")
            put(sync, record(id="target.rec", files=["f.py"]), 0, author_kind="user")
            put(sync, record(id="against.rec", contradicts=["target.rec"]),
                0, session_id="s1")
            sync.publish_event(
                {"type": "issue_discovered", "summary": "x",
                 "invalidates": ["target.rec"], "changed_files": ["f.py"]}
            )
        proc = cli("knowledge", "list")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "[disputed]" in text
        assert "[needs review:" in text
        assert "invalidated_by_event" in text
        assert "files_changed" in text
        assert "(hypothesis)" in text

    def test_get_and_history(self, cli, project_root):
        with AgentSync.open(project_root) as sync:
            put(sync, record(statement=UNICODE), 0, author_kind="user")
            put(sync, record(statement="v2 " + UNICODE), 1, author_kind="user")
        data = out_json(cli("knowledge", "get", "test.record", "--json"))
        assert data["revision"] == 2
        assert data["statement"] == "v2 " + UNICODE
        assert data["status"] == "hypothesis"
        data = out_json(cli("knowledge", "get", "test.record", "--history", "--json"))
        assert [r["revision"] for r in data["history"]] == [1, 2]
        assert data["record"]["revision"] == 2
        proc = cli("knowledge", "get", "test.record", "--history")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "(hypothesis)" in text
        assert "history (2 revision(s))" in text
        assert UNICODE in text
        assert cli("knowledge", "get", "no.such").returncode == 1

    def test_search_unicode_and_all(self, cli, project_root):
        with AgentSync.open(project_root) as sync:
            put(sync, record(id="street.rec", statement="Straße"), 0, author_kind="user")
            put(sync, record(id="old.rec", statement="Straße", status="invalidated",
                             rationale="gone"), 0, author_kind="user")
        data = out_json(cli("knowledge", "search", "STRASSE", "--json"))
        assert [r["id"] for r in data["records"]] == ["street.rec"]
        data = out_json(cli("knowledge", "search", "strasse", "--all", "--json"))
        assert [r["id"] for r in data["records"]] == ["old.rec", "street.rec"]
        proc = cli("knowledge", "search", "straße")
        assert proc.returncode == 0
        assert "Straße".encode("utf-8") in proc.stdout

    def test_accept(self, cli, project_root):
        with AgentSync.open(project_root) as sync:
            sync.register_session("claude", session_id="s1")
            put(sync, record(id="arch.dec", category="decision", statement=UNICODE),
                0, session_id="s1")
        data = out_json(
            cli("knowledge", "accept", "arch.dec", "--expected-revision", "1",
                "--as-user", "--json")
        )
        assert data["record"]["status"] == "accepted"
        assert data["record"]["statement"] == UNICODE
        assert data["events"][0]["type"] == "decision_accepted"
        assert data["events"][0]["author"]["kind"] == "user"
        # Missing --as-user: usage error. Stale revision: domain error.
        assert cli("knowledge", "accept", "arch.dec",
                   "--expected-revision", "2").returncode == 2
        assert cli("knowledge", "accept", "arch.dec", "--expected-revision", "0",
                   "--as-user").returncode == 1

    def test_export_and_import_cli(self, cli, project_root, tmp_path, run_cli):
        with AgentSync.open(project_root) as sync:
            put(sync, record(statement=UNICODE), 0, author_kind="user")
            put(sync, record(statement="v2 " + UNICODE), 1, author_kind="user")
        data = out_json(cli("knowledge", "export", "--json"))
        path = Path(data["path"])
        assert path.is_file()
        proc = cli("knowledge", "export")
        assert proc.returncode == 0
        assert b"exported knowledge to" in proc.stdout

        fresh = tmp_path / "fresh proj"
        out_json(run_cli(["init", "--root", str(fresh), "--json"], tmp_path))
        # Missing --as-user: usage error.
        assert run_cli(
            ["knowledge", "import", str(path)], fresh
        ).returncode == 2
        data = out_json(run_cli(
            ["knowledge", "import", str(path), "--as-user", "--json"], fresh
        ))
        assert data["imported"] == 2
        proc = run_cli(["knowledge", "get", "test.record"], fresh)
        assert proc.returncode == 0
        assert UNICODE.encode("utf-8") in proc.stdout
        # Import again: the store now has records.
        assert run_cli(
            ["knowledge", "import", str(path), "--as-user"], fresh
        ).returncode == 1

    def test_conflicts_cli(self, cli, project_root):
        with AgentSync.open(project_root) as sync:
            sync.register_session("qwen", session_id="s1")
            put(sync, record(id="a.one", statement=UNICODE), 0, author_kind="user")
            put(sync, record(id="b.two", contradicts=["a.one"]), 0, session_id="s1")
        data = out_json(cli("conflicts", "--json"))
        assert len(data["conflicts"]) == 1
        assert data["conflicts"][0]["a"]["id"] == "a.one"
        assert data["conflicts"][0]["b"]["id"] == "b.two"
        proc = cli("conflicts")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "1 conflict(s)" in text
        assert "a.one" in text and "b.two" in text
        assert UNICODE in text

    def test_not_initialized_exit_3(self, tmp_path, run_cli):
        (tmp_path / ".git").mkdir()
        for args in (["knowledge", "list"], ["conflicts"], ["knowledge", "export"]):
            proc = run_cli(args, tmp_path)
            assert proc.returncode == 3, err_text(proc)
            assert len(err_text(proc).strip().splitlines()) == 1
            assert "Traceback" not in err_text(proc)

    def test_publish_reserved_type_exit_1(self, cli):
        proc = cli(
            "publish", "-", "--as-user",
            input=json.dumps(
                {"type": "decision_accepted", "summary": "nope"}
            ).encode("utf-8"),
        )
        assert proc.returncode == 1
        assert "type" in err_text(proc)
        assert "Traceback" not in err_text(proc)


# ---------------------------------------------------------------------------
# TASK-049 (D37, M5): content-hash evidence anchors and anchor_changed
# ---------------------------------------------------------------------------


def anchor_rows(sync, knowledge_id="test.record"):
    return sync._conn.execute(
        "SELECT revision, path, digest, recorded_at_event FROM knowledge_anchors "
        "WHERE knowledge_id = ? ORDER BY revision, path",
        (knowledge_id,),
    ).fetchall()


def write_scan_config(root: Path, scan_section) -> None:
    data = {"schema_version": 1, "scan": scan_section}
    (root / ".agent-sync" / "config.json").write_text(
        json.dumps(data), encoding="utf-8"
    )


@contextmanager
def lock_for_read(path: Path, monkeypatch):
    """Make *path* unreadable: a real byte-range lock on Windows, a patched
    ``scanner.open`` elsewhere (same pattern as test_detection.py)."""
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


def make_file(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestAnchors:
    def test_write_stores_digests(self, sync, project_root):
        make_file(project_root, "src/a.py", "v1")
        result = put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        rows = anchor_rows(sync)
        assert len(rows) == 1
        row = rows[0]
        assert row["revision"] == 1
        assert row["path"] == "src/a.py"
        assert row["digest"] == scanner.file_state(project_root, "src/a.py").digest
        assert row["digest"].startswith("sha256:")
        assert row["recorded_at_event"] == result.record.event_id
        assert result.record.review_reasons == []

    def test_edit_flags_and_revert_clears(self, sync, project_root):
        path = make_file(project_root, "src/a.py", "v1")
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        assert sync.get_knowledge("test.record").review_reasons == []
        path.write_text("v2", encoding="utf-8")
        expected = [{"reason": "anchor_changed", "paths": ["src/a.py"]}]
        assert sync.get_knowledge("test.record").review_reasons == expected
        assert sync.list_knowledge()[0].review_reasons == expected
        assert sync.search_knowledge("statement")[0].review_reasons == expected
        path.write_text("v1", encoding="utf-8")  # revert
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_confirmation_reanchors(self, sync, project_root):
        path = make_file(project_root, "src/a.py", "v1")
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        path.write_text("v2", encoding="utf-8")
        assert sync.get_knowledge("test.record").review_reasons == [
            {"reason": "anchor_changed", "paths": ["src/a.py"]}
        ]
        result = put(sync, record(files=["src/a.py"]), 1, author_kind="user")
        assert result.record.revision == 2
        assert sync.get_knowledge("test.record").review_reasons == []
        rows = anchor_rows(sync)
        assert [r["revision"] for r in rows] == [1, 2]
        assert rows[0]["digest"] != rows[1]["digest"]
        assert rows[1]["digest"] == scanner.file_state(project_root, "src/a.py").digest
        assert rows[1]["recorded_at_event"] == result.record.event_id

    def test_deleted_file_flags(self, sync, project_root):
        path = make_file(project_root, "src/a.py", "v1")
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        path.unlink()
        assert sync.get_knowledge("test.record").review_reasons == [
            {"reason": "anchor_changed", "paths": ["src/a.py"]}
        ]

    def test_missing_at_write_is_not_anchored(self, sync, project_root):
        put(sync, record(files=["ghost.py"]), 0, author_kind="user")
        assert anchor_rows(sync) == []
        make_file(project_root, "ghost.py", "appears later")
        # Nothing was anchored at write time, so there is nothing to compare.
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_unreadable_file_never_fails_write_or_false_flags(
        self, sync, project_root, monkeypatch
    ):
        a = make_file(project_root, "a.txt", "one")
        make_file(project_root, "b.txt", "two")
        with lock_for_read(a, monkeypatch):
            result = put(
                sync, record(files=["a.txt", "b.txt"]), 0, author_kind="user"
            )
            assert result.record.revision == 1
            # a.txt was locked: skipped cleanly; b.txt anchored.
            assert [r["path"] for r in anchor_rows(sync)] == ["b.txt"]
        with lock_for_read(a, monkeypatch):
            # a.txt has no anchor; even if it had, a locked file is skipped
            # on read (D14), never flagged and never crashing.
            assert sync.get_knowledge("test.record").review_reasons == []
        # An anchored file that becomes locked keeps its last state (D14).
        b = project_root / "b.txt"
        b.write_text("changed", encoding="utf-8")
        with lock_for_read(b, monkeypatch):
            assert sync.get_knowledge("test.record").review_reasons == []
        assert sync.get_knowledge("test.record").review_reasons == [
            {"reason": "anchor_changed", "paths": ["b.txt"]}
        ]

    def test_readonly_verifies_without_writing(self, sync, project_root):
        path = make_file(project_root, "src/a.py", "v1")
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        write_digest = anchor_rows(sync)[0]["digest"]
        path.write_text("v2", encoding="utf-8")
        db_bytes = sync.db_path.read_bytes()
        version = sync.schema_version()
        with AgentSync.open_readonly(project_root) as ro:
            assert ro.schema_version() == version
            assert ro.get_knowledge("test.record").review_reasons == [
                {"reason": "anchor_changed", "paths": ["src/a.py"]}
            ]
            assert ro.list_knowledge()[0].review_reasons
            assert ro.search_knowledge("statement")[0].review_reasons
        # The read-only open changed nothing in the database file.
        assert sync.db_path.read_bytes() == db_bytes
        assert sync.schema_version() == version
        rows = anchor_rows(sync)
        assert len(rows) == 1
        # The anchor still holds the WRITE-time digest, not the new one.
        assert rows[0]["digest"] == write_digest
        assert rows[0]["digest"] != scanner.file_state(project_root, "src/a.py").digest

    def test_pre_m5_readonly_database_reads_without_anchors(
        self, tmp_path, monkeypatch
    ):
        root = tmp_path / "old proj"
        monkeypatch.setattr(db, "SCHEMA_VERSION", 4)
        monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:4])
        with AgentSync.init(root) as old:
            # ghost.py does not exist, so no anchor insert is attempted and
            # the write works on the pre-M5 schema.
            put(old, record(files=["ghost.py"]), 0, author_kind="user")
        monkeypatch.undo()
        make_file(root, "ghost.py", "now here")
        with AgentSync.open_readonly(root) as ro:
            assert ro.schema_version() == 4  # never migrated
            rec = ro.get_knowledge("test.record")
            assert rec.review_reasons == []  # no anchors table: no flag
            assert ro.list_knowledge()[0].id == "test.record"

    def test_windows_paths_with_spaces(self, tmp_path):
        root = tmp_path / "my project"
        with AgentSync.init(root) as sync:
            make_file(root, "docs/with space.md", "v1")
            put(
                sync,
                record(files=["docs\\with space.md"]),  # backslash input
                0, author_kind="user",
            )
            rows = anchor_rows(sync)
            assert rows[0]["path"] == "docs/with space.md"  # D11 "/" form
            make_file(root, "docs/with space.md", "v2")
            assert sync.get_knowledge("test.record").review_reasons == [
                {"reason": "anchor_changed", "paths": ["docs/with space.md"]}
            ]

    def test_large_file_uses_stat_digest_from_config(self, sync, project_root):
        write_scan_config(project_root, {"max_hash_bytes": 1})
        path = make_file(project_root, "big.bin", "more than one byte")
        put(sync, record(files=["big.bin"]), 0, author_kind="user")
        rows = anchor_rows(sync)
        assert rows[0]["digest"].startswith("stat:")
        path.write_text("even more bytes now", encoding="utf-8")
        assert sync.get_knowledge("test.record").review_reasons == [
            {"reason": "anchor_changed", "paths": ["big.bin"]}
        ]

    def test_large_file_default_threshold(self, sync, project_root):
        path = project_root / "huge.bin"
        path.write_bytes(b"x" * (scanner.ScanConfig().max_hash_bytes + 1))
        put(sync, record(files=["huge.bin"]), 0, author_kind="user")
        rows = anchor_rows(sync)
        assert rows[0]["digest"].startswith("stat:")
        assert sync.get_knowledge("test.record").review_reasons == []

    def test_flag_order_and_sorted_paths(self, sync, project_root, sessions):
        make_file(project_root, "b.py", "b1")
        make_file(project_root, "a.py", "a1")
        put(
            sync,
            record(id="target.rec", files=["b.py", "a.py"]),
            0, author_kind="user",
        )
        put(sync, record(contradicts=["target.rec"]), 0, session_id="s1")
        inv = sync.publish_event(
            {"type": "issue_discovered", "summary": "x",
             "invalidates": ["target.rec"]}
        )
        changed = sync.publish_event(
            {"type": "implementation_changed", "summary": "x",
             "changed_files": ["a.py"]},
            author_kind="user",
        )
        make_file(project_root, "b.py", "b2")
        make_file(project_root, "a.py", "a2")
        assert sync.get_knowledge("target.rec").review_reasons == [
            {"reason": "disputed"},
            {"reason": "invalidated_by_event", "event_id": inv.event.event_id},
            {"reason": "files_changed", "event_id": changed.event.event_id},
            {"reason": "anchor_changed", "paths": ["a.py", "b.py"]},
        ]

    def test_conflicts_carry_anchor_flags(self, sync, project_root, sessions):
        make_file(project_root, "a.py", "v1")
        put(
            sync, record(id="a.one", files=["a.py"]), 0, author_kind="user"
        )
        put(sync, record(id="b.two", contradicts=["a.one"]), 0, session_id="s1")
        make_file(project_root, "a.py", "v2")
        conflicts = sync.list_conflicts()
        assert len(conflicts) == 1
        # a.one is the dispute TARGET and has the broken anchor; b.two
        # contradicts it but is not itself disputed.
        assert conflicts[0].a.review_reasons == [
            {"reason": "disputed"},
            {"reason": "anchor_changed", "paths": ["a.py"]},
        ]
        assert conflicts[0].b.review_reasons == []

    @pytest.mark.parametrize("destination_content", ["original", "different content", None])
    def test_import_preserves_original_anchors(self, sync, sessions, tmp_path, destination_content):
        source = make_file(sync.root, "src/a.py", "earlier")
        make_file(sync.root, "src/b.py", "second cited file")
        draft = record(id="a.one", status="observed", evidence=["e"],
                       files=["src/a.py", "src/b.py", "src/missing.py"])
        put(sync, draft, 0, session_id="s1")
        source.write_text("original", encoding="utf-8")
        put(sync, draft, 1, session_id="s1")
        anchors = [tuple(row)[:3] for row in anchor_rows(sync, "a.one")]
        assert len(anchors) == 4 and anchors[0][2] != anchors[2][2]
        path = sync.export_knowledge()
        fresh = tmp_path / "fresh"
        with AgentSync.init(fresh) as sync2:
            if destination_content is not None:
                make_file(fresh, "src/a.py", destination_content)
            make_file(fresh, "src/b.py", "second cited file")
            assert sync2.import_knowledge(path) == 2
            assert [tuple(row)[:3] for row in anchor_rows(sync2, "a.one")] == anchors
            assert sync2.export_knowledge().read_bytes() == path.read_bytes()
            review = [] if destination_content == "original" else [
                {"reason": "anchor_changed", "paths": ["src/a.py"]},
            ]
            assert sync2.get_knowledge("a.one").review_reasons == review

    def test_legacy_import_has_no_anchors_and_does_not_reanchor(self, sync, sessions, tmp_path):
        make_file(sync.root, "src/a.py", "original")
        put(
            sync,
            record(id="a.one", status="observed", evidence=["e"],
                   files=["src/a.py"]),
            0, session_id="s1",
        )
        document = json.loads(sync.export_knowledge().read_bytes())
        document["schema_version"] = 1
        del document["records"][0]["revisions"][0]["anchors"]
        path = tmp_path / "legacy.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        fresh = tmp_path / "fresh"
        with AgentSync.init(fresh) as sync2:
            make_file(fresh, "src/a.py", "different content")
            assert sync2.import_knowledge(path) == 1
            assert anchor_rows(sync2, "a.one") == []
            assert sync2.get_knowledge("a.one").review_reasons == []

    def test_anchor_flag_never_changes_the_record(self, sync, project_root):
        path = make_file(project_root, "src/a.py", "v1")
        put(sync, record(files=["src/a.py"]), 0, author_kind="user")
        before = sync.get_knowledge("test.record")
        path.write_text("v2", encoding="utf-8")
        after = sync.get_knowledge("test.record")
        assert after.revision == before.revision
        assert after.statement == before.statement
        assert after.status == before.status
        assert after.event_id == before.event_id
        assert after.review_reasons == [
            {"reason": "anchor_changed", "paths": ["src/a.py"]}
        ]
