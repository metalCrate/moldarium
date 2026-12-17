"""The AgentSync class: the only API that CLI, hooks and MCP call (M1)."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import TracebackType

from . import knowledge
from .db import connect_readonly, open_database, transaction
from .detection import (
    compute_claims,
    detect_changes,
    load_scan_config,
    worktree_key,
)
from .errors import ConflictError, ValidationError
from .models import (
    EVENT_TYPES,
    PUBLISH_AUTHOR_KINDS,
    RESERVED_EVENT_TYPES,
    Author,
    Conflict,
    DetectionResult,
    Event,
    KnowledgeRecord,
    KnowledgeResult,
    KnowledgeRevision,
    PublishResult,
    Session,
    SessionStatus,
    Status,
    canonical_content,
    is_int,
    utc_now,
    validate_event,
)
from .paths import database_path, find_root

_CONFIG_JSON = json.dumps({"schema_version": 1}, indent=2) + "\n"
_SYSTEMS_JSON = (
    json.dumps({"schema_version": 1, "systems": {}}, indent=2) + "\n"
)
_INIT_FILES = {
    ".agent-sync/config.json": _CONFIG_JSON,
    ".agent-sync/.gitignore": "runtime/\n",
    ".agent-sync/knowledge/project.md": "# Project knowledge\n",
    ".agent-sync/knowledge/constraints.md": "# Constraints\n",
    ".agent-sync/knowledge/open-questions.md": "# Open questions\n",
    ".agent-sync/knowledge/systems.json": _SYSTEMS_JSON,
}


def _write_if_missing(path: Path, text: str) -> None:
    """Create a file only if absent; never overwrite (also race-safe)."""
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except FileExistsError:
        pass


# -- bounded history read support (web hub, TASK-011 / PLAN-003 W2) ---------
# Pure-read helpers shared by the keyset-paginated methods below. Caps keep
# every browser request bounded regardless of history size; search text is
# always bound as a parameter, never interpolated into SQL.

SEARCH_TEXT_MAX = 200  # longest search/filter string accepted from a caller
PAGE_LIMIT_MAX = 100   # hard cap on any single history page

# The session overview columns, shared by session_overview (all rows, oldest
# first) and sessions_page (a bounded keyset page, newest first). The per-row
# subqueries are bounded by the number of rows returned, never by history.
_SESSION_OVERVIEW_SELECT = (
    "SELECT s.session_id, s.agent, s.provider, s.model, s.cursor, "
    "s.notified, s.started_at, s.ended_at, "
    "(SELECT COUNT(*) FROM events e WHERE e.event_id > s.cursor "
    " AND (e.author_session_id IS NULL "
    "      OR e.author_session_id <> s.session_id)) AS unseen, "
    "(SELECT COUNT(*) FROM edits d WHERE d.session_id = s.session_id) "
    " AS edit_count, "
    "(SELECT MAX(d.updated_at) FROM edits d "
    " WHERE d.session_id = s.session_id) AS last_edit_at, "
    "(SELECT MAX(e.timestamp) FROM events e "
    " WHERE e.author_session_id = s.session_id) AS last_event_at "
    "FROM sessions s"
)


def _check_page_limit(limit: object) -> None:
    if not is_int(limit) or not 1 <= limit <= PAGE_LIMIT_MAX:
        raise ValidationError(
            "limit", f"must be an integer between 1 and {PAGE_LIMIT_MAX}"
        )


def _check_search(search: object) -> str | None:
    if search is None:
        return None
    if (
        not isinstance(search, str)
        or not search.strip()
        or len(search) > SEARCH_TEXT_MAX
    ):
        raise ValidationError(
            "search",
            f"must be a non-blank string of at most {SEARCH_TEXT_MAX} characters",
        )
    return search


def _like_escape(text: str) -> str:
    """Escape LIKE wildcards so search text matches literally (ESCAPE '\\')."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_contains(text: str) -> str:
    return "%" + _like_escape(text) + "%"


def _insert_event_row(conn, normalized: dict, author: Author, content: str):
    """INSERT one validated event and return its row. Caller owns the
    transaction; shared by publish_event and detection (M2b)."""
    cursor = conn.execute(
        "INSERT INTO events (schema_version, type, timestamp, "
        "author_kind, author_provider, author_model, author_session_id, "
        'system, summary, details, changed_files, invalidates, "references", '
        "base_revision, verification, priority, idempotency_key, "
        "content_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            normalized["schema_version"],
            normalized["type"],
            utc_now(),
            author.kind,
            author.provider,
            author.model,
            author.session_id,
            normalized["system"],
            normalized["summary"],
            normalized["details"],
            json.dumps(normalized["changed_files"], ensure_ascii=False),
            json.dumps(normalized["invalidates"], ensure_ascii=False),
            json.dumps(normalized["references"], ensure_ascii=False),
            normalized["base_revision"],
            (
                json.dumps(normalized["verification"], ensure_ascii=False)
                if normalized["verification"] is not None
                else None
            ),
            normalized["priority"],
            normalized["idempotency_key"],
            content,
        ),
    )
    return conn.execute(
        "SELECT * FROM events WHERE event_id = ?", (cursor.lastrowid,)
    ).fetchone()


class AgentSync:
    def __init__(self, root: Path, db_path: Path, conn) -> None:
        self.root = root
        self.db_path = db_path
        self._conn = conn

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def init(cls, root: Path) -> "AgentSync":
        """Create the project skeleton and database; never overwrite files."""
        root = Path(root).expanduser().resolve()
        (root / ".agent-sync" / "knowledge").mkdir(parents=True, exist_ok=True)
        for relpath, text in _INIT_FILES.items():
            _write_if_missing(root / relpath, text)
        db_path = database_path(root)
        conn = open_database(db_path)
        return cls(root, db_path, conn)

    @classmethod
    def open(cls, start: Path | None = None) -> "AgentSync":
        """Find the project root from *start* (default cwd) and open its db."""
        root = find_root(start)
        db_path = database_path(root)
        conn = open_database(db_path)
        return cls(root, db_path, conn)

    @classmethod
    def open_readonly(cls, root: Path) -> "AgentSync":
        """Open an existing project database strictly read-only (hub).

        Never creates a directory or file, never migrates and never writes
        (``db.connect_readonly``). The caller checks ``schema_version()``
        before querying tables: an older or newer database is reported, not
        changed (D3). Only the read methods below are safe on this instance.
        """
        root = Path(root).expanduser().resolve()
        db_path = database_path(root)
        conn = connect_readonly(db_path)
        return cls(root, db_path, conn)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "AgentSync":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- sessions ----------------------------------------------------------

    def register_session(
        self,
        agent: str,
        *,
        session_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> Session:
        if not isinstance(agent, str) or not agent.strip():
            raise ValidationError("agent", "must be a non-blank string")
        if session_id is not None and (
            not isinstance(session_id, str) or not session_id.strip()
        ):
            raise ValidationError("session_id", "must be a non-blank string")
        for name, value in (("provider", provider), ("model", model)):
            if value is not None and not isinstance(value, str):
                raise ValidationError(name, "must be a string")
        sid = session_id if session_id is not None else str(uuid.uuid4())
        with transaction(self._conn):
            row = self._session_row(sid, required=False)
            if row is not None:
                if row["agent"] != agent:
                    raise ValidationError(
                        "agent",
                        f"session {sid!r} is already registered to agent "
                        f"{row['agent']!r}",
                    )
                # Reopen an ended session; fill in or update provider/model.
                self._conn.execute(
                    "UPDATE sessions SET provider = ?, model = ?, "
                    "ended_at = NULL WHERE session_id = ?",
                    (
                        provider if provider is not None else row["provider"],
                        model if model is not None else row["model"],
                        sid,
                    ),
                )
            else:
                # D6: inherit the highest cursor of any earlier session with
                # the same agent label, or 0.
                cursor = self._conn.execute(
                    "SELECT COALESCE(MAX(cursor), 0) FROM sessions "
                    "WHERE agent = ?",
                    (agent,),
                ).fetchone()[0]
                self._conn.execute(
                    "INSERT INTO sessions (session_id, agent, provider, model, "
                    "cursor, started_at, ended_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (sid, agent, provider, model, cursor, utc_now()),
                )
        return self.get_session(sid)

    def end_session(self, session_id: str) -> Session:
        with transaction(self._conn):
            row = self._session_row(session_id)
            if row["ended_at"] is None:
                self._conn.execute(
                    "UPDATE sessions SET ended_at = ? WHERE session_id = ?",
                    (utc_now(), session_id),
                )
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> Session:
        return Session.from_row(self._session_row(session_id))

    def _session_row(self, session_id: str, required: bool = True):
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None and required:
            raise ValidationError(
                "session_id", f"unknown session {session_id!r}"
            )
        return row

    # -- events ------------------------------------------------------------

    def publish_event(
        self,
        event: dict,
        *,
        session_id: str | None = None,
        author_kind: str = "unknown",
    ) -> PublishResult:
        return self._publish_event(
            event,
            session_id=session_id,
            author_kind=author_kind,
            allow_reserved=False,
        )

    def _publish_review_event(
        self,
        event: dict,
        *,
        session_id: str | None = None,
    ) -> PublishResult:
        """Internal path for review_requests to create reserved review events.

        Only the four review workflow event types are accepted here; public
        publish_event still rejects every reserved type (D19).
        """
        event_type = event.get("type") if isinstance(event, dict) else None
        if event_type not in {
            "review_requested",
            "review_commit_set",
            "review_resolved",
            "review_outcome_recorded",
        }:
            raise ValidationError(
                "type", "internal review path accepts only review workflow events"
            )
        return self._publish_event(
            event,
            session_id=session_id,
            author_kind="unknown",
            allow_reserved=True,
        )

    def _publish_event(
        self,
        event: dict,
        *,
        session_id: str | None,
        author_kind: str,
        allow_reserved: bool,
    ) -> PublishResult:
        if author_kind not in PUBLISH_AUTHOR_KINDS:
            raise ValidationError(
                "author_kind",
                "must be one of: " + ", ".join(PUBLISH_AUTHOR_KINDS),
            )
        if session_id is not None and author_kind != "unknown":
            raise ValidationError(
                "author_kind",
                "cannot combine session_id with an explicit author_kind",
            )
        normalized = validate_event(event)
        if normalized["type"] in RESERVED_EVENT_TYPES and not allow_reserved:
            # D19: these types belong to knowledge writes, detection and the
            # review workflow only.
            if normalized["type"] == "external_change_detected":
                origin = "change detection"
            elif normalized["type"].startswith("review_"):
                origin = "review workflow"
            else:
                origin = "knowledge writes"
            raise ValidationError(
                "type",
                f"{normalized['type']} is reserved for {origin} (D19); "
                "publish cannot create it",
            )
        content = canonical_content(normalized)
        # M2b claims: a session (agent) or explicit user event claims its
        # changed files. Digests are computed BEFORE the transaction; an
        # idempotent retry below returns without storing any claim, and
        # external/unknown authors never claim.
        claims: dict[str, str | None] | None = None
        if normalized["changed_files"] and (
            session_id is not None or author_kind == "user"
        ):
            claims = compute_claims(
                self.root,
                normalized["changed_files"],
                load_scan_config(self.root),
            )
        with transaction(self._conn):
            revision = self._revision()
            base = normalized["base_revision"]
            if base is not None and base > revision:
                raise ValidationError(
                    "base_revision",
                    f"must be between 0 and the current revision {revision}",
                )
            if session_id is not None:
                row = self._session_row(session_id)
                author = Author(
                    kind="agent",
                    provider=row["provider"],
                    model=row["model"],
                    session_id=row["session_id"],
                )
            else:
                author = Author(kind=author_kind)
            key = normalized["idempotency_key"]
            if key is not None:
                existing = self._conn.execute(
                    "SELECT * FROM events WHERE idempotency_key = ?", (key,)
                ).fetchone()
                if existing is not None:
                    # D5: compare the normalized input and the author.
                    same_author = (
                        existing["author_kind"] == author.kind
                        and existing["author_provider"] == author.provider
                        and existing["author_model"] == author.model
                        and existing["author_session_id"] == author.session_id
                    )
                    if existing["content_json"] == content and same_author:
                        return PublishResult(Event.from_row(existing), False)
                    raise ConflictError(
                        f"idempotency_key {key!r} was already used with "
                        "different content or a different author"
                    )
            row = _insert_event_row(self._conn, normalized, author, content)
            if claims:
                # Same transaction as the event: replace older claims.
                worktree = worktree_key(self.root)
                for path_key, digest in claims.items():
                    self._conn.execute(
                        "INSERT INTO claims (worktree, path, digest, event_id) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(worktree, path) DO UPDATE SET "
                        "digest = excluded.digest, event_id = excluded.event_id",
                        (worktree, path_key, digest, row["event_id"]),
                    )
            if session_id is not None and normalized["changed_files"]:
                # D22: a session event settles that session's tracked edits of
                # its changed_files in this worktree, in the same transaction.
                worktree = worktree_key(self.root)
                for path in normalized["changed_files"]:
                    self._conn.execute(
                        "DELETE FROM edits WHERE worktree = ? AND session_id = ? "
                        "AND path = ?",
                        (worktree, session_id, os.path.normcase(path)),
                    )
        return PublishResult(Event.from_row(row), True)

    def get_events(
        self, *, since: int = 0, limit: int | None = None
    ) -> list[Event]:
        if not is_int(since) or since < 0:
            raise ValidationError("since", "must be a non-negative integer")
        if limit is not None and (not is_int(limit) or limit < 1):
            raise ValidationError("limit", "must be a positive integer")
        sql = "SELECT * FROM events WHERE event_id > ? ORDER BY event_id"
        params: list = [since]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [Event.from_row(row) for row in rows]

    def get_updates(self, session_id: str) -> list[Event]:
        """D7: events past the session's cursor that it did not author."""
        row = self._session_row(session_id)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE event_id > ? "
            "AND (author_session_id IS NULL OR author_session_id <> ?) "
            "ORDER BY event_id",
            (row["cursor"], session_id),
        ).fetchall()
        return [Event.from_row(r) for r in rows]

    def acknowledge(self, session_id: str, event_id: int) -> Session:
        if not is_int(event_id) or event_id < 0:
            raise ValidationError(
                "event_id", "must be a non-negative integer"
            )
        with transaction(self._conn):
            row = self._session_row(session_id)
            revision = self._revision()
            if event_id > revision:
                raise ValidationError(
                    "event_id",
                    f"cannot acknowledge past the current revision {revision}",
                )
            # At or below the cursor: no-op. The cursor never moves back.
            if event_id > row["cursor"]:
                self._conn.execute(
                    "UPDATE sessions SET cursor = ? WHERE session_id = ?",
                    (event_id, session_id),
                )
        return self.get_session(session_id)

    def status(self) -> Status:
        revision = self._revision()
        rows = self._conn.execute(
            "SELECT * FROM sessions ORDER BY started_at, session_id"
        ).fetchall()
        sessions = []
        for row in rows:
            unseen = self._conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_id > ? "
                "AND (author_session_id IS NULL OR author_session_id <> ?)",
                (row["cursor"], row["session_id"]),
            ).fetchone()[0]
            sessions.append(SessionStatus(Session.from_row(row), unseen))
        return Status(revision, sessions)

    # -- read-only queries (hub, HUB-001) ------------------------------------
    # Pure SELECTs, safe on an instance opened with open_readonly. They never
    # write, migrate or scan.

    def schema_version(self) -> int:
        """The stored ``PRAGMA user_version``; read without changing it."""
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def revision(self) -> int:
        """The project revision: the highest event_id, or 0 (D4)."""
        return self._revision()

    def session_overview(self) -> list[dict]:
        """One row per session with unseen count, edit count and activity
        timestamps, in a single statement (no per-session queries).

        ``last_event_at`` is the newest timestamp of an event the session
        authored; ``last_edit_at`` the newest tracked edit (D22). Both may be
        None. ``notified`` is the highest event id shown to the session (D21).
        """
        rows = self._conn.execute(
            _SESSION_OVERVIEW_SELECT + " ORDER BY s.started_at, s.session_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def session_worktrees(self) -> dict[str, list[str]]:
        """Worktree keys (normcased, C8) each session has tracked edits in.

        Only a partial list: sessions themselves carry no worktree column.
        """
        rows = self._conn.execute(
            "SELECT session_id, worktree FROM edits "
            "GROUP BY session_id, worktree ORDER BY session_id, worktree"
        ).fetchall()
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(row["session_id"], []).append(row["worktree"])
        return out

    def session_worktrees_for(self, session_ids: list[str]) -> dict[str, list[str]]:
        """Worktree keys for at most one page of sessions (bounded IN list).

        Like ``session_worktrees`` but restricted to the given session ids, so
        a web history page never aggregates the whole edits table. Uses the
        ``edits_session`` index; same partial-list caveat (no worktree column
        on sessions themselves).
        """
        if (
            not isinstance(session_ids, (list, tuple))
            or len(session_ids) > PAGE_LIMIT_MAX
            or not all(
                isinstance(sid, str) and sid and len(sid) <= SEARCH_TEXT_MAX
                for sid in session_ids
            )
        ):
            raise ValidationError(
                "session_ids",
                f"must be a list of at most {PAGE_LIMIT_MAX} non-blank session ids",
            )
        if not session_ids:
            return {}
        placeholders = ",".join("?" for _ in session_ids)
        rows = self._conn.execute(
            "SELECT session_id, worktree FROM edits "
            f"WHERE session_id IN ({placeholders}) "
            "GROUP BY session_id, worktree ORDER BY session_id, worktree",
            list(session_ids),
        ).fetchall()
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(row["session_id"], []).append(row["worktree"])
        return out

    def latest_events(self, limit: int) -> list[Event]:
        """The newest *limit* events, newest first.

        ``get_events(limit=N)`` returns the OLDEST N (C6); this is the read
        for a recent-activity view.
        """
        if not is_int(limit) or limit < 1:
            raise ValidationError("limit", "must be a positive integer")
        rows = self._conn.execute(
            "SELECT * FROM events ORDER BY event_id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [Event.from_row(row) for row in rows]

    def events_of_type(self, event_type: str) -> list[Event]:
        """All events of one type, oldest first (e.g. task_completed reports)."""
        if event_type not in EVENT_TYPES:
            raise ValidationError(
                "type", "must be one of: " + ", ".join(sorted(EVENT_TYPES))
            )
        rows = self._conn.execute(
            "SELECT * FROM events WHERE type = ? ORDER BY event_id",
            (event_type,),
        ).fetchall()
        return [Event.from_row(row) for row in rows]

    # -- bounded history reads (web hub, TASK-011 / PLAN-003 W2) -------------
    # Pure SELECTs with keyset pagination (never OFFSET) and server-side text
    # search via bound LIKE parameters. Safe on an open_readonly instance.
    # Caps keep every browser request bounded regardless of history size.

    def session_counts(self) -> dict:
        """One aggregate scan of the sessions table: total, ended and active
        (no end recorded). No per-session subqueries — cheap enough to poll.
        "active" never means proven running (PLAN-002 C2)."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN ended_at IS NOT NULL THEN 1 ELSE 0 END) AS ended "
            "FROM sessions"
        ).fetchone()
        total = row["total"]
        ended = row["ended"] or 0
        return {"total": total, "ended": ended, "active": total - ended}

    def events_page(
        self,
        *,
        before: int | None = None,
        limit: int = 50,
        event_type: str | None = None,
        author_session: str | None = None,
        search: str | None = None,
    ) -> list[Event]:
        """A bounded page of events, newest first, with a stable keyset cursor.

        ``before`` is an event_id: the page is strictly older than it (pass the
        last id of the previous page). ``search`` matches summary, details,
        system, references and changed_files with a bound, escaped LIKE
        (case-insensitive for ASCII, SQLite's default). Filters combine with
        AND. Never OFFSET, never a full-history fetch.
        """
        _check_page_limit(limit)
        if before is not None and (not is_int(before) or before < 0):
            raise ValidationError("before", "must be a non-negative event id")
        if event_type is not None and event_type not in EVENT_TYPES:
            raise ValidationError(
                "type", "must be one of: " + ", ".join(sorted(EVENT_TYPES))
            )
        if author_session is not None and (
            not isinstance(author_session, str)
            or not author_session.strip()
            or len(author_session) > SEARCH_TEXT_MAX
        ):
            raise ValidationError(
                "author_session",
                f"must be a non-blank string of at most {SEARCH_TEXT_MAX} characters",
            )
        search = _check_search(search)
        clauses: list[str] = []
        params: list = []
        if before is not None:
            clauses.append("event_id < ?")
            params.append(before)
        if event_type is not None:
            clauses.append("type = ?")
            params.append(event_type)
        if author_session is not None:
            clauses.append("author_session_id = ?")
            params.append(author_session)
        if search is not None:
            pattern = _like_contains(search)
            clauses.append(
                "(summary LIKE ? ESCAPE '\\' OR details LIKE ? ESCAPE '\\' "
                "OR system LIKE ? ESCAPE '\\' OR \"references\" LIKE ? ESCAPE '\\' "
                "OR changed_files LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern] * 5)
        sql = "SELECT * FROM events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY event_id DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [Event.from_row(row) for row in rows]

    def sessions_page(
        self,
        *,
        before: tuple[str, str] | None = None,
        limit: int = 50,
        search: str | None = None,
        session_id: str | None = None,
    ) -> list[dict]:
        """A bounded page of session overview rows, newest first.

        Same columns as ``session_overview`` (unseen, edit_count, activity
        timestamps). The keyset cursor is the ``(started_at, session_id)`` pair
        of the last row; ``before`` returns rows strictly older than it.
        ``search`` matches session_id, agent, provider and model (bound LIKE).
        ``session_id`` fetches one exact row (drill-down). The per-row subqueries
        are bounded by the page size, never by the whole history.
        """
        _check_page_limit(limit)
        if before is not None and (
            not isinstance(before, (tuple, list))
            or len(before) != 2
            or not all(isinstance(x, str) and x for x in before)
        ):
            raise ValidationError(
                "before", "must be a (started_at, session_id) pair of strings"
            )
        if session_id is not None and (
            not isinstance(session_id, str)
            or not session_id.strip()
            or len(session_id) > SEARCH_TEXT_MAX
        ):
            raise ValidationError(
                "session_id",
                f"must be a non-blank string of at most {SEARCH_TEXT_MAX} characters",
            )
        search = _check_search(search)
        clauses: list[str] = []
        params: list = []
        if session_id is not None:
            clauses.append("s.session_id = ?")
            params.append(session_id)
        if before is not None:
            clauses.append(
                "(s.started_at < ? OR (s.started_at = ? AND s.session_id < ?))"
            )
            params.extend([before[0], before[0], before[1]])
        if search is not None:
            pattern = _like_contains(search)
            clauses.append(
                "(s.session_id LIKE ? ESCAPE '\\' OR s.agent LIKE ? ESCAPE '\\' "
                "OR s.provider LIKE ? ESCAPE '\\' OR s.model LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern] * 4)
        sql = _SESSION_OVERVIEW_SELECT
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY s.started_at DESC, s.session_id DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def events_referencing(
        self,
        reference: str,
        *,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[Event]:
        """Events whose references contain one exact element, newest first.

        The reference is matched as a whole JSON array element (the stored
        ``references`` text is ``json.dumps(..., ensure_ascii=False)``), so
        ``delegation:abc`` never matches ``delegation:abcd``. Bound, escaped
        LIKE; bounded by ``limit``. Used for delegation drill-down.
        """
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or len(reference) > SEARCH_TEXT_MAX
        ):
            raise ValidationError(
                "reference",
                f"must be a non-blank string of at most {SEARCH_TEXT_MAX} characters",
            )
        _check_page_limit(limit)
        if event_type is not None and event_type not in EVENT_TYPES:
            raise ValidationError(
                "type", "must be one of: " + ", ".join(sorted(EVENT_TYPES))
            )
        needle = json.dumps(reference, ensure_ascii=False)
        pattern = "%" + _like_escape(needle) + "%"
        sql = "SELECT * FROM events WHERE \"references\" LIKE ? ESCAPE '\\'"
        params: list = [pattern]
        if event_type is not None:
            sql += " AND type = ?"
            params.append(event_type)
        sql += " ORDER BY event_id DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [Event.from_row(row) for row in rows]

    # -- change detection (M2b) ----------------------------------------------

    def detect_changes(self) -> DetectionResult:
        """Scan for changes nobody published; record them as one external
        event. See ``detection.py`` for the binding algorithm (TASK-003)."""
        return detect_changes(self._conn, self.root)

    # -- knowledge (M3) ------------------------------------------------------

    def put_knowledge(
        self,
        record: dict,
        *,
        expected_revision: int,
        session_id: str | None = None,
        author_kind: str = "unknown",
    ) -> KnowledgeResult:
        return knowledge.put_knowledge(
            self._conn,
            record,
            expected_revision=expected_revision,
            session_id=session_id,
            author_kind=author_kind,
            root=self.root,
        )

    def get_knowledge(self, id: str) -> KnowledgeRecord:
        return knowledge.get_knowledge(self._conn, id, root=self.root)

    def knowledge_history(self, id: str, *, latest: int | None = None) -> list[KnowledgeRevision]:
        return knowledge.knowledge_history(self._conn, id, latest=latest)

    def list_knowledge(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
        system: str | None = None,
        include_inactive: bool = False,
    ) -> list[KnowledgeRecord]:
        return knowledge.list_knowledge(
            self._conn,
            status=status,
            category=category,
            system=system,
            include_inactive=include_inactive,
            root=self.root,
        )

    def search_knowledge(
        self, query: str, *, include_inactive: bool = False
    ) -> list[KnowledgeRecord]:
        return knowledge.search_knowledge(
            self._conn, query, include_inactive=include_inactive, root=self.root
        )

    def list_conflicts(self) -> list[Conflict]:
        return knowledge.list_conflicts(self._conn, root=self.root)

    def export_knowledge(self) -> Path:
        return knowledge.export_knowledge(self._conn, self.root)

    def import_knowledge(self, path: Path) -> int:
        return knowledge.import_knowledge(self._conn, path)

    # -- hooks: sessions, tracked edits, notification (M4, D21, D22) ---------

    def ensure_session(
        self,
        agent: str,
        *,
        session_id: str,
        provider: str | None = None,
        model: str | None = None,
    ) -> Session:
        """Register or refresh a hook session; a known session keeps its agent
        label even if its model changed (TASK-005 identity rule)."""
        row = self._session_row(session_id, required=False)
        if row is not None:
            agent = row["agent"]
        return self.register_session(
            agent, session_id=session_id, provider=provider, model=model
        )

    def session_exists(self, session_id: str) -> bool:
        return self._session_row(session_id, required=False) is not None

    def mark_notified(self, session_id: str, event_id: int) -> None:
        """D21: record the highest event id shown to the session; never moves
        back."""
        if not is_int(event_id) or event_id < 0:
            raise ValidationError("event_id", "must be a non-negative integer")
        with transaction(self._conn):
            self._session_row(session_id)
            self._conn.execute(
                "UPDATE sessions SET notified = MAX(notified, ?) "
                "WHERE session_id = ?",
                (event_id, session_id),
            )

    def get_unnotified_updates(self, session_id: str) -> list[Event]:
        """Events beyond both ``notified`` and the cursor that the session did
        not author (D7 + D21)."""
        row = self._session_row(session_id)
        floor = max(row["cursor"], row["notified"])
        rows = self._conn.execute(
            "SELECT * FROM events WHERE event_id > ? "
            "AND (author_session_id IS NULL OR author_session_id <> ?) "
            "ORDER BY event_id",
            (floor, session_id),
        ).fetchall()
        return [Event.from_row(r) for r in rows]

    def count_edits(self, session_id: str) -> int:
        """Number of unpublished tracked edits of the session (all worktrees)."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM edits WHERE session_id = ?", (session_id,)
        ).fetchone()[0]

    def recent_edit_paths(self, session_id: str, *, limit: int = 20) -> list[str]:
        """Display paths of the session's unpublished tracked edits, newest
        first, at most *limit* (read-only scope input for the snapshot,
        TASK-030 P2.2). Pure SELECT; safe on an open_readonly instance."""
        rows = self._conn.execute(
            "SELECT display_path FROM edits WHERE session_id = ? "
            "ORDER BY updated_at DESC, path LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [r[0] for r in rows]

    def track_edit(
        self,
        session_id: str,
        *,
        worktree: str,
        path: str,
        display_path: str,
        digest: str | None,
    ) -> None:
        """Record one file-tool edit (D22). Keys match ``claims``: normcased
        worktree and path; ``display_path`` keeps the D11 "/" form. ``digest``
        None means the file does not exist (a tracked deletion)."""
        with transaction(self._conn):
            self._session_row(session_id)
            self._conn.execute(
                "INSERT INTO edits (worktree, path, display_path, digest, "
                "session_id, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(worktree, path, session_id) DO UPDATE SET "
                "display_path = excluded.display_path, digest = excluded.digest, "
                "updated_at = excluded.updated_at",
                (worktree, path, display_path, digest, session_id, utc_now()),
            )

    def publish_unpublished_edits(self, session_id: str) -> list[Event]:
        """Automatic publication (D22): one ``implementation_changed`` event
        per worktree, authored by the session, verification ``unverified``.
        The event and the row deletions share one transaction, so concurrent
        processes publish exactly once. The tracked digests become claims, so
        detection does not report the edits again. Current contents are not
        claimed: someone else may have changed the files since."""
        self._session_row(session_id)
        worktrees = [
            r[0]
            for r in self._conn.execute(
                "SELECT DISTINCT worktree FROM edits WHERE session_id = ? "
                "ORDER BY worktree",
                (session_id,),
            )
        ]
        events: list[Event] = []
        for worktree in worktrees:
            with transaction(self._conn):
                rows = self._conn.execute(
                    "SELECT display_path FROM edits WHERE worktree = ? "
                    "AND session_id = ? ORDER BY path",
                    (worktree, session_id),
                ).fetchall()
                if not rows:
                    continue  # another process published first
                session = self._session_row(session_id)
                paths = sorted(row["display_path"] for row in rows)
                normalized = validate_event(
                    {
                        "type": "implementation_changed",
                        "summary": (
                            f"{len(paths)} files edited; "
                            "no explanation was published"
                        ),
                        "verification": {"status": "unverified"},
                    }
                )
                # Like detection, scanned paths skip input validation: names
                # such as "c:d" are valid POSIX file names (TASK-003 rule).
                normalized["changed_files"] = paths
                author = Author(
                    kind="agent",
                    provider=session["provider"],
                    model=session["model"],
                    session_id=session_id,
                )
                row = _insert_event_row(
                    self._conn, normalized, author, canonical_content(normalized)
                )
                # A claim published after the edit describes newer content.
                self._conn.execute(
                    "INSERT INTO claims (worktree, path, digest, event_id) "
                    "SELECT worktree, path, digest, ? FROM edits "
                    "WHERE worktree = ? AND session_id = ? "
                    "ON CONFLICT(worktree, path) DO UPDATE SET "
                    "digest = excluded.digest, event_id = excluded.event_id "
                    "WHERE (SELECT timestamp FROM events "
                    "       WHERE event_id = claims.event_id) "
                    "   <= (SELECT updated_at FROM edits "
                    "       WHERE worktree = excluded.worktree "
                    "       AND path = excluded.path AND session_id = ?)",
                    (row["event_id"], worktree, session_id, session_id),
                )
                self._conn.execute(
                    "DELETE FROM edits WHERE worktree = ? AND session_id = ?",
                    (worktree, session_id),
                )
                events.append(Event.from_row(row))
        return events

    def stale_edit_sessions(
        self,
        *,
        exclude_session_id: str | None = None,
        max_age_seconds: int = 7200,
    ) -> list[str]:
        """Sessions whose latest tracked edit is more than ``max_age_seconds``
        old (D22 stale rule). ISO-8601 Z strings compare chronologically."""
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        rows = self._conn.execute(
            "SELECT session_id FROM edits GROUP BY session_id "
            "HAVING MAX(updated_at) < ? ORDER BY session_id",
            (cutoff,),
        ).fetchall()
        return [
            r[0] for r in rows if r[0] != exclude_session_id
        ]

    def claim_stop_reminder(self, session_id: str) -> bool:
        """True exactly once per session, and only while it has unpublished
        edits: the Stop hook may block (TASK-005). Check and flag share one
        write transaction, so concurrent Stops block at most once."""
        with transaction(self._conn):
            row = self._session_row(session_id, required=False)
            if row is None or row["stop_reminded"]:
                return False
            count = self._conn.execute(
                "SELECT COUNT(*) FROM edits WHERE session_id = ?", (session_id,)
            ).fetchone()[0]
            if count == 0:
                return False
            self._conn.execute(
                "UPDATE sessions SET stop_reminded = 1 WHERE session_id = ?",
                (session_id,),
            )
            return True

    def snapshot_data(self, session_id: str) -> dict:
        """Plain JSON-able data for ``context.build_snapshot`` (pure
        formatting): revision, session, unseen updates (D7) and active
        knowledge records. The caller adds the knowledge file texts."""
        row = self._session_row(session_id)
        return {
            "revision": self._revision(),
            "session_id": session_id,
            "cursor": row["cursor"],
            "updates": [e.to_json() for e in self.get_updates(session_id)],
            "records": [r.to_json() for r in self.list_knowledge()],
        }

    def _revision(self) -> int:
        return self._conn.execute(
            "SELECT COALESCE(MAX(event_id), 0) FROM events"
        ).fetchone()[0]
