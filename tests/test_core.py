"""Core API: init, sessions, cursors (D6, D7), authors (D8), idempotency (D5),
validation rules, status. Acceptance criteria 5, 6, 7, 9."""

from __future__ import annotations

import json
import re

import pytest

from agent_sync.core import AgentSync
from agent_sync.errors import ConflictError, ValidationError
from agent_sync.models import EVENT_TYPES, RESERVED_EVENT_TYPES


def minimal(**overrides) -> dict:
    event = {"type": "finding_reported", "summary": "something happened"}
    event.update(overrides)
    return event


# -- init (acceptance 9) ----------------------------------------------------


class TestInit:
    def test_creates_skeleton(self, tmp_path):
        root = tmp_path / "new proj"
        with AgentSync.init(root) as sync:
            assert sync.db_path.is_file()
        config = json.loads(
            (root / ".agent-sync" / "config.json").read_text(encoding="utf-8")
        )
        assert config == {"schema_version": 1}
        assert (
            (root / ".agent-sync" / ".gitignore").read_text(encoding="utf-8")
            == "runtime/\n"
        )
        for name in ("project.md", "constraints.md", "open-questions.md"):
            text = (root / ".agent-sync" / "knowledge" / name).read_text(encoding="utf-8")
            assert text.startswith("# ")
            assert len(text.strip().splitlines()) == 1  # heading only
        systems = json.loads(
            (root / ".agent-sync" / "knowledge" / "systems.json").read_text(encoding="utf-8")
        )
        assert systems == {"schema_version": 1, "systems": {}}

    def test_init_twice_preserves_edited_files(self, tmp_path):
        root = tmp_path / "proj"
        with AgentSync.init(root):
            pass
        edited = "# Project knowledge\n\nHand-written notes.\n"
        (root / ".agent-sync" / "knowledge" / "project.md").write_text(edited, encoding="utf-8")
        (root / ".agent-sync" / "config.json").write_text(
            '{"schema_version": 1, "extra": true}', encoding="utf-8"
        )
        (root / ".agent-sync" / "knowledge" / "constraints.md").unlink()  # missing -> recreated
        with AgentSync.init(root) as sync:
            sync.publish_event(minimal())
        assert (
            (root / ".agent-sync" / "knowledge" / "project.md").read_text(encoding="utf-8")
            == edited
        )
        assert json.loads(
            (root / ".agent-sync" / "config.json").read_text(encoding="utf-8")
        ) == {"schema_version": 1, "extra": True}
        assert (root / ".agent-sync" / "knowledge" / "constraints.md").is_file()
        # The database was not reset either.
        with AgentSync.open(root) as sync:
            assert sync.status().revision == 1


# -- sessions and cursors (acceptance 6) ------------------------------------


class TestSessionsAndCursors:
    def test_register_gets_uuid(self, sync):
        session = sync.register_session("claude")
        assert re.fullmatch(r"[0-9a-f-]{36}", session.session_id)
        assert session.cursor == 0
        assert session.ended_at is None

    def test_explicit_id_and_metadata(self, sync):
        session = sync.register_session(
            "claude", session_id="s1", provider="anthropic", model="opus"
        )
        assert session.session_id == "s1"
        assert session.provider == "anthropic"
        assert session.model == "opus"

    def test_new_session_inherits_highest_cursor_of_same_agent(self, sync):
        for i in range(6):
            sync.publish_event(minimal(summary=f"e{i}"))
        a = sync.register_session("claude", session_id="a")
        sync.acknowledge(a.session_id, 3)
        b = sync.register_session("claude", session_id="b")
        sync.acknowledge(b.session_id, 5)
        c = sync.register_session("claude", session_id="c")
        assert c.cursor == 5  # highest of any earlier session with same agent
        other = sync.register_session("qwen", session_id="q")
        assert other.cursor == 0  # different agent label

    def test_reregister_keeps_cursor_reopens_and_updates_metadata(self, sync):
        for i in range(4):
            sync.publish_event(minimal(summary=f"e{i}"))
        sync.register_session("claude", session_id="s1", provider="p1")
        sync.acknowledge("s1", 2)
        sync.end_session("s1")
        assert sync.get_session("s1").ended_at is not None
        again = sync.register_session(
            "claude", session_id="s1", provider="p2", model="m2"
        )
        assert again.cursor == 2  # kept
        assert again.ended_at is None  # reopened
        assert again.provider == "p2"  # updated
        assert again.model == "m2"  # filled in
        # Omitted metadata is kept, not cleared.
        kept = sync.register_session("claude", session_id="s1")
        assert kept.provider == "p2"
        assert kept.model == "m2"

    def test_reregister_different_agent_is_error(self, sync):
        sync.register_session("claude", session_id="s1")
        with pytest.raises(ValidationError, match="agent"):
            sync.register_session("qwen", session_id="s1")

    def test_acknowledge_moves_cursor(self, sync):
        for i in range(5):
            sync.publish_event(minimal(summary=f"e{i}"))
        sync.register_session("claude", session_id="s1")
        assert sync.acknowledge("s1", 3).cursor == 3
        assert sync.acknowledge("s1", 5).cursor == 5

    def test_acknowledge_at_or_below_cursor_is_noop(self, sync):
        for i in range(5):
            sync.publish_event(minimal(summary=f"e{i}"))
        sync.register_session("claude", session_id="s1")
        sync.acknowledge("s1", 4)
        assert sync.acknowledge("s1", 4).cursor == 4  # equal: no-op
        assert sync.acknowledge("s1", 2).cursor == 4  # below: never moves back
        assert sync.acknowledge("s1", 0).cursor == 4

    def test_acknowledge_above_revision_is_error(self, sync):
        sync.publish_event(minimal())
        sync.register_session("claude", session_id="s1")
        with pytest.raises(ValidationError, match="event_id"):
            sync.acknowledge("s1", 2)
        assert sync.get_session("s1").cursor == 0

    def test_acknowledge_invalid_values(self, sync):
        sync.register_session("claude", session_id="s1")
        for bad in (-1, True, "1", 1.5):
            with pytest.raises(ValidationError, match="event_id"):
                sync.acknowledge("s1", bad)

    def test_unknown_session_errors(self, sync):
        with pytest.raises(ValidationError, match="session_id"):
            sync.acknowledge("ghost", 0)
        with pytest.raises(ValidationError, match="session_id"):
            sync.get_updates("ghost")
        with pytest.raises(ValidationError, match="session_id"):
            sync.end_session("ghost")
        with pytest.raises(ValidationError, match="session_id"):
            sync.publish_event(minimal(), session_id="ghost")

    def test_updates_exclude_own_events_and_acknowledged(self, sync):
        sync.register_session("claude", session_id="s1")
        sync.register_session("qwen", session_id="s2")
        sync.publish_event(minimal(summary="by s1"), session_id="s1")  # 1
        sync.publish_event(minimal(summary="by s2"), session_id="s2")  # 2
        sync.publish_event(minimal(summary="by user"), author_kind="user")  # 3
        sync.publish_event(minimal(summary="unknown"))  # 4
        updates = sync.get_updates("s1")
        assert [e.event_id for e in updates] == [2, 3, 4]  # D7: not own
        sync.acknowledge("s1", 3)
        assert [e.event_id for e in sync.get_updates("s1")] == [4]
        # sync/get_updates does not acknowledge by itself
        assert sync.get_session("s1").cursor == 3

    def test_inherited_cursor_means_inherited_events_are_not_updates(self, sync):
        sync.register_session("claude", session_id="old")
        sync.publish_event(minimal(summary="old news"))  # 1
        sync.acknowledge("old", 1)
        sync.register_session("claude", session_id="new")
        assert sync.get_updates("new") == []


# -- authors (D8) ------------------------------------------------------------


class TestAuthors:
    def test_session_author_is_derived(self, sync):
        sync.register_session(
            "claude", session_id="s1", provider="anthropic", model="opus"
        )
        result = sync.publish_event(minimal(), session_id="s1")
        author = result.event.author
        assert author.kind == "agent"
        assert author.provider == "anthropic"
        assert author.model == "opus"
        assert author.session_id == "s1"

    def test_without_session_default_unknown(self, sync):
        result = sync.publish_event(minimal())
        assert result.event.author.kind == "unknown"
        assert result.event.author.session_id is None

    def test_explicit_user_and_external(self, sync):
        assert sync.publish_event(minimal(), author_kind="user").event.author.kind == "user"
        assert (
            sync.publish_event(minimal(), author_kind="external").event.author.kind
            == "external"
        )

    def test_agent_kind_cannot_be_claimed(self, sync):
        with pytest.raises(ValidationError, match="author_kind"):
            sync.publish_event(minimal(), author_kind="agent")

    def test_session_plus_explicit_kind_is_error(self, sync):
        sync.register_session("claude", session_id="s1")
        for kind in ("user", "external"):
            with pytest.raises(ValidationError, match="author_kind"):
                sync.publish_event(minimal(), session_id="s1", author_kind=kind)


# -- idempotency (acceptance 5, D5) ------------------------------------------


class TestIdempotency:
    def test_retry_returns_existing(self, sync):
        event = minimal(idempotency_key="k1")
        first = sync.publish_event(event)
        retry = sync.publish_event(dict(event))
        assert first.created is True
        assert retry.created is False
        assert retry.event.event_id == first.event.event_id
        assert sync.status().revision == 1

    def test_retry_compares_normalized_input(self, sync):
        first = sync.publish_event(
            minimal(idempotency_key="k1", changed_files=["src\\a.py"])
        )
        retry = sync.publish_event(
            minimal(
                idempotency_key="k1",
                changed_files=["src/a.py"],
                invalidates=[],
                references=[],
                priority="normal",
            )
        )
        assert retry.created is False
        assert retry.event.event_id == first.event.event_id

    def test_conflicting_content_is_error(self, sync):
        sync.publish_event(minimal(idempotency_key="k1"))
        with pytest.raises(ConflictError, match="k1"):
            sync.publish_event(minimal(idempotency_key="k1", summary="different"))
        assert sync.status().revision == 1

    def test_conflicting_author_is_error(self, sync):
        sync.register_session("claude", session_id="s1")
        sync.publish_event(minimal(idempotency_key="k1"), session_id="s1")
        with pytest.raises(ConflictError):
            sync.publish_event(minimal(idempotency_key="k1"))  # unknown author
        with pytest.raises(ConflictError):
            sync.publish_event(minimal(idempotency_key="k1"), author_kind="user")

    def test_keys_are_optional_and_independent(self, sync):
        sync.publish_event(minimal())
        sync.publish_event(minimal())
        assert sync.status().revision == 2


# -- events, status, timestamps ----------------------------------------------


class TestEventsAndStatus:
    def test_revision_and_get_events(self, sync):
        assert sync.status().revision == 0
        assert sync.get_events() == []
        for i in range(5):
            sync.publish_event(minimal(summary=f"e{i}"))
        assert sync.status().revision == 5
        assert [e.event_id for e in sync.get_events(since=2)] == [3, 4, 5]
        assert [e.event_id for e in sync.get_events(since=0, limit=2)] == [1, 2]
        assert sync.get_events(since=99) == []

    def test_get_events_argument_validation(self, sync):
        for bad in (-1, True, "0"):
            with pytest.raises(ValidationError, match="since"):
                sync.get_events(since=bad)
        for bad in (0, -2, True, "3"):
            with pytest.raises(ValidationError, match="limit"):
                sync.get_events(limit=bad)

    def test_status_unseen_counts(self, sync):
        sync.register_session("claude", session_id="s1")
        sync.register_session("qwen", session_id="s2")
        sync.publish_event(minimal(summary="a"), session_id="s1")  # 1
        sync.publish_event(minimal(summary="b"), session_id="s2")  # 2
        sync.publish_event(minimal(summary="c"), author_kind="user")  # 3
        sync.acknowledge("s1", 1)
        status = sync.status()
        assert status.revision == 3
        by_id = {s.session.session_id: s for s in status.sessions}
        assert by_id["s1"].unseen == 2  # events 2, 3
        assert by_id["s2"].unseen == 2  # events 1, 3

    def test_timestamps_utc_z(self, sync):
        sync.register_session("claude", session_id="s1")
        result = sync.publish_event(minimal(), session_id="s1")
        for stamp in (
            result.event.timestamp,
            sync.get_session("s1").started_at,
        ):
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", stamp)
        sync.end_session("s1")
        assert sync.get_session("s1").ended_at.endswith("Z")

    def test_event_json_shape(self, sync):
        sync.register_session("claude", session_id="s1", provider="p", model="m")
        event = sync.publish_event(
            minimal(
                system="atmosphere",
                details="more",
                changed_files=["src/a.py"],
                invalidates=["x.y"],
                references=["doc#1"],
                base_revision=0,
                verification={
                    "status": "partially_verified",
                    "tests_passed": 12,
                    "tests_failed": 0,
                    "tests_not_run": ["PlayMode"],
                },
                priority="high",
                idempotency_key="k",
            ),
            session_id="s1",
        ).event
        data = event.to_json()
        assert data["schema_version"] == 1
        assert data["event_id"] == 1
        assert data["author"] == {
            "kind": "agent", "provider": "p", "model": "m", "session_id": "s1"
        }
        assert data["changed_files"] == ["src/a.py"]
        assert data["verification"] == {
            "status": "partially_verified",
            "tests_passed": 12,
            "tests_failed": 0,
            "tests_not_run": ["PlayMode"],
        }
        assert data["priority"] == "high"
        assert data["base_revision"] == 0
        # Round-trips through JSON.
        assert json.loads(json.dumps(data, ensure_ascii=False)) == data

    def test_base_revision_bounds(self, sync):
        sync.publish_event(minimal())  # revision 1
        sync.publish_event(minimal(base_revision=0))
        sync.publish_event(minimal(base_revision=1))
        sync.publish_event(minimal(base_revision=3))  # == current revision
        with pytest.raises(ValidationError, match="base_revision"):
            sync.publish_event(minimal(base_revision=5))  # revision is 4
        with pytest.raises(ValidationError, match="base_revision"):
            sync.publish_event(minimal(base_revision=-1))
        with pytest.raises(ValidationError, match="base_revision"):
            sync.publish_event(minimal(base_revision=True))

    def test_context_manager_closes(self, project_root):
        with AgentSync.open(project_root) as sync:
            conn = sync._conn
        with pytest.raises(Exception):
            conn.execute("SELECT 1")


# -- validation battery (acceptance 7) ----------------------------------------


class TestValidation:
    def test_all_18_types_accepted(self, sync):
        assert len(EVENT_TYPES) == 18
        assert {
            "review_requested", "review_commit_set",
            "review_resolved", "review_outcome_recorded",
        } <= RESERVED_EVENT_TYPES
        for i, event_type in enumerate(sorted(EVENT_TYPES)):
            if event_type in RESERVED_EVENT_TYPES:
                # TASK-004/D19: publish rejects the reserved types.
                with pytest.raises(ValidationError, match="type"):
                    sync.publish_event(minimal(type=event_type, summary=f"t{i}"))
                continue
            result = sync.publish_event(minimal(type=event_type, summary=f"t{i}"))
            assert result.event.type == event_type

    @pytest.mark.parametrize(
        "event, field",
        [
            # not an object
            ([], "event"),
            ("text", "event"),
            (None, "event"),
            # type
            ({"summary": "s"}, "type"),
            ({"type": "bogus", "summary": "s"}, "type"),
            ({"type": 3, "summary": "s"}, "type"),
            # summary
            ({"type": "finding_reported"}, "summary"),
            ({"type": "finding_reported", "summary": ""}, "summary"),
            ({"type": "finding_reported", "summary": "   "}, "summary"),
            ({"type": "finding_reported", "summary": "x" * 501}, "summary"),
            ({"type": "finding_reported", "summary": 5}, "summary"),
            # schema_version
            (minimal(schema_version=2), "schema_version"),
            (minimal(schema_version=True), "schema_version"),
            (minimal(schema_version="1"), "schema_version"),
            # strings
            (minimal(system=3), "system"),
            (minimal(details=[]), "details"),
            # lists
            (minimal(changed_files="a.py"), "changed_files"),
            (minimal(changed_files=[1]), "changed_files"),
            (minimal(invalidates="x"), "invalidates"),
            (minimal(invalidates=[2]), "invalidates"),
            (minimal(references={}), "references"),
            (minimal(references=[None]), "references"),
            # changed_files path rules
            (minimal(changed_files=["/etc/passwd"]), "changed_files"),
            (minimal(changed_files=["C:\\src\\a.py"]), "changed_files"),
            (minimal(changed_files=["C:/src/a.py"]), "changed_files"),
            (minimal(changed_files=["\\\\server\\share"]), "changed_files"),
            (minimal(changed_files=["../outside.py"]), "changed_files"),
            (minimal(changed_files=["a/../../b.py"]), "changed_files"),
            (minimal(changed_files=["a\\..\\b.py"]), "changed_files"),
            # base_revision structural
            (minimal(base_revision="0"), "base_revision"),
            (minimal(base_revision=1.5), "base_revision"),
            # verification
            (minimal(verification={}), "verification"),
            (minimal(verification={"status": "nope"}), "verification"),
            (minimal(verification={"status": True}), "verification"),
            (minimal(verification="verified"), "verification"),
            (
                minimal(verification={"status": "verified", "tests_passed": -1}),
                "verification",
            ),
            (
                minimal(verification={"status": "verified", "tests_passed": True}),
                "verification",
            ),
            (
                minimal(verification={"status": "verified", "tests_failed": "0"}),
                "verification",
            ),
            (
                minimal(verification={"status": "verified", "tests_not_run": "x"}),
                "verification",
            ),
            (
                minimal(verification={"status": "verified", "tests_not_run": [1]}),
                "verification",
            ),
            (
                minimal(verification={"status": "verified", "extra": 1}),
                "verification",
            ),
            # priority
            (minimal(priority="urgent"), "priority"),
            (minimal(priority=1), "priority"),
            # idempotency_key
            (minimal(idempotency_key=""), "idempotency_key"),
            (minimal(idempotency_key="  "), "idempotency_key"),
            (minimal(idempotency_key=7), "idempotency_key"),
            # unknown / system-assigned fields
            (minimal(event_id=1), "event_id"),
            (minimal(timestamp="2026-01-01T00:00:00Z"), "timestamp"),
            (minimal(author={"kind": "user"}), "author"),
            (minimal(bogus_field=1), "bogus_field"),
        ],
    )
    def test_invalid_input_names_field(self, sync, event, field):
        with pytest.raises(ValidationError) as excinfo:
            sync.publish_event(event)
        assert field in str(excinfo.value)
        assert sync.status().revision == 0  # nothing was written

    def test_summary_500_chars_accepted(self, sync):
        result = sync.publish_event(minimal(summary="x" * 500))
        assert len(result.event.summary) == 500

    def test_changed_files_normalized_to_forward_slashes(self, sync):
        result = sync.publish_event(
            minimal(changed_files=["src\\sub\\a.py", "Docs/B.md"])
        )
        assert result.event.changed_files == ["src/sub/a.py", "Docs/B.md"]

    def test_defaults_filled(self, sync):
        event = sync.publish_event(minimal()).event
        assert event.schema_version == 1
        assert event.priority == "normal"
        assert event.changed_files == []
        assert event.invalidates == []
        assert event.references == []
        assert event.base_revision is None
        assert event.verification is None
        assert event.idempotency_key is None

    def test_non_ascii_text_roundtrip(self, sync):
        summary = "Ünïcödé 测试 🚀 — café"
        result = sync.publish_event(
            minimal(summary=summary, system="système", details="détails")
        )
        assert result.event.summary == summary
        assert sync.get_events()[0].summary == summary


# -- knowledge anchors flow through the core API (TASK-049, D37) -------------


class TestKnowledgeAnchors:
    def test_snapshot_data_includes_anchor_changed(self, sync, project_root):
        sync.register_session("claude", session_id="s1")
        path = project_root / "src" / "a.py"
        path.parent.mkdir(parents=True)
        path.write_text("v1", encoding="utf-8")
        sync.put_knowledge(
            {
                "id": "test.record",
                "category": "finding",
                "statement": "a statement",
                "status": "hypothesis",
                "files": ["src/a.py"],
            },
            expected_revision=0,
            author_kind="user",
        )
        assert sync.snapshot_data("s1")["records"][0]["review_reasons"] == []
        path.write_text("v2", encoding="utf-8")
        records = sync.snapshot_data("s1")["records"]
        assert records[0]["review_reasons"] == [
            {"reason": "anchor_changed", "paths": ["src/a.py"]}
        ]
