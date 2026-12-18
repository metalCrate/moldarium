"""Knowledge records, revisions and epistemic status (M3, TASK-004).

Binding decisions: D8 (derived authorship), D10 (only the user accepts),
D16 (append-only revisions, stale-write rejection), D17 (disputed is
derived), D18 (review flags are derived), D19 (reserved event types).

All functions take an open connection; ``AgentSync`` in core.py is the only
public API. Every write runs in one BEGIN IMMEDIATE transaction together
with its events, so a failure leaves neither a revision nor an event.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

from . import scanner
from .db import transaction
from .detection import load_scan_config
from .errors import AgentSyncError, StaleWriteError, ValidationError
from .models import (
    INACTIVE_KNOWLEDGE_STATUSES,
    KNOWLEDGE_CATEGORIES,
    KNOWLEDGE_STATUSES,
    Author,
    Conflict,
    Event,
    KnowledgeRecord,
    KnowledgeResult,
    KnowledgeRevision,
    canonical_content,
    is_int,
    validate_event,
    validate_knowledge,
    validate_knowledge_id,
)

# Statuses whose records only the user may revise further (D10 and TASK-004).
_PROTECTED_STATUSES = frozenset({"accepted", "superseded", "invalidated"})

_INSERT_REVISION_SQL = (
    "INSERT INTO knowledge_revisions (knowledge_id, revision, category, "
    "statement, status, system, rationale, evidence, files, contradicts, "
    "superseded_by, author_kind, author_provider, author_model, "
    "author_session_id, timestamp, event_id, content_json) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_CURRENT_SQL = (
    "SELECT kr.* FROM knowledge_revisions kr "
    "JOIN (SELECT knowledge_id, MAX(revision) AS max_revision "
    "      FROM knowledge_revisions GROUP BY knowledge_id) latest "
    "ON kr.knowledge_id = latest.knowledge_id AND kr.revision = latest.max_revision "
    "ORDER BY kr.knowledge_id"
)


def _insert_revision(
    conn,
    knowledge_id: str,
    revision: int,
    normalized: dict,
    author: Author,
    timestamp: str,
    event_id: int,
    content: str,
) -> None:
    conn.execute(
        _INSERT_REVISION_SQL,
        (
            knowledge_id,
            revision,
            normalized["category"],
            normalized["statement"],
            normalized["status"],
            normalized["system"],
            normalized["rationale"],
            json.dumps(normalized["evidence"], ensure_ascii=False),
            json.dumps(normalized["files"], ensure_ascii=False),
            json.dumps(normalized["contradicts"], ensure_ascii=False),
            normalized["superseded_by"],
            author.kind,
            author.provider,
            author.model,
            author.session_id,
            timestamp,
            event_id,
            content,
        ),
    )


def _anchor_scan_config(root: Path) -> scanner.ScanConfig:
    """The project's scan rules for anchor digests (same ``max_hash_bytes``
    threshold detection claims use). A missing or invalid config falls back
    to the defaults: anchoring must never fail a write or a read (D14)."""
    try:
        return load_scan_config(root)
    except (AgentSyncError, ValidationError, OSError):
        return scanner.ScanConfig()


def _current_row(conn, knowledge_id: str):
    return conn.execute(
        "SELECT * FROM knowledge_revisions WHERE knowledge_id = ? "
        "ORDER BY revision DESC LIMIT 1",
        (knowledge_id,),
    ).fetchone()


def _current_rows(conn) -> dict:
    """The current revision of every record, keyed by id, ordered by id."""
    return {row["knowledge_id"]: row for row in conn.execute(_CURRENT_SQL)}


def _latest_statement_revision(conn, knowledge_id: str):
    """The most recent revision in which ``statement`` changed.

    Revision 1 always counts as a change (the statement was first written).
    """
    rows = conn.execute(
        "SELECT * FROM knowledge_revisions WHERE knowledge_id = ? "
        "ORDER BY revision",
        (knowledge_id,),
    ).fetchall()
    previous = None
    changed = rows[0]
    for row in rows:
        if row["statement"] != previous:
            changed = row
        previous = row["statement"]
    return changed


class _Derived:
    """Dispute and review state (D17, D18, D37) of all records, read in one
    pass. Strictly read-only: with ``root`` set, anchored files are re-hashed
    to derive ``anchor_changed``, but nothing is ever written — safe on
    ``AgentSync.open_readonly`` and on pre-M5 databases without the
    ``knowledge_anchors`` table."""

    def __init__(self, conn, currents: dict, root: Path | None = None) -> None:
        self._disputed_by: dict[str, list[str]] = {}
        for other_id, other in currents.items():  # ordered by id
            if other["status"] not in INACTIVE_KNOWLEDGE_STATUSES:
                for target in json.loads(other["contradicts"]):
                    self._disputed_by.setdefault(target, []).append(other_id)

        # The latest event that invalidates each ID and changes each path.
        self._invalidated: dict[str, int] = {}
        self._changed: dict[str, int] = {}
        oldest = min((row["event_id"] for row in currents.values()), default=0)
        for event in conn.execute(
            "SELECT event_id, invalidates, changed_files FROM events "
            "WHERE event_id > ? AND (invalidates <> '[]' OR changed_files <> '[]') "
            "ORDER BY event_id",
            (oldest,),
        ):
            for target in json.loads(event["invalidates"]):
                self._invalidated[target] = event["event_id"]
            for path in json.loads(event["changed_files"]):
                self._changed[os.path.normcase(path)] = event["event_id"]

        # D37: anchors of the CURRENT revisions, loaded in one query. A
        # missing table (pre-M5 database opened read-only) means no anchors.
        self._anchor_changed: dict[str, list[str]] = {}
        if root is not None and currents:
            try:
                anchor_rows = conn.execute(
                    "SELECT a.knowledge_id, a.path, a.digest "
                    "FROM knowledge_anchors a "
                    "JOIN (SELECT knowledge_id, MAX(revision) AS max_revision "
                    "      FROM knowledge_revisions GROUP BY knowledge_id) latest "
                    "ON a.knowledge_id = latest.knowledge_id "
                    "AND a.revision = latest.max_revision"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                anchor_rows = []
            if anchor_rows:
                config = _anchor_scan_config(root)
                for arow in anchor_rows:
                    try:
                        # Read-only freshness flag: an unchanged file keeps
                        # its digest for the process (racy window applies).
                        state = scanner.cached_file_state(root, arow["path"], config)
                    except OSError:
                        continue  # unreadable: keep the last state (D14)
                    if state is None or state.digest != arow["digest"]:
                        # None: the anchored file was deleted (or is no
                        # longer a regular file) — that is a change too.
                        self._anchor_changed.setdefault(
                            arow["knowledge_id"], []
                        ).append(arow["path"])

    def record(self, row) -> KnowledgeRecord:
        knowledge_id = row["knowledge_id"]
        disputed_by = self._disputed_by.get(knowledge_id, [])
        reasons: list[dict] = [{"reason": "disputed"}] if disputed_by else []
        invalidated = self._invalidated.get(knowledge_id, 0)
        changed = max(
            (
                self._changed.get(os.path.normcase(path), 0)
                for path in json.loads(row["files"])
            ),
            default=0,
        )
        for reason, event_id in (
            ("invalidated_by_event", invalidated),
            ("files_changed", changed),
        ):
            if event_id > row["event_id"]:
                reasons.append({"reason": reason, "event_id": event_id})
        changed_paths = self._anchor_changed.get(knowledge_id)
        if changed_paths:
            reasons.append(
                {"reason": "anchor_changed", "paths": sorted(changed_paths)}
            )
        return KnowledgeRecord.from_revision(
            KnowledgeRevision.from_row(row), disputed_by, reasons
        )


def _record(conn, row, root: Path | None = None) -> KnowledgeRecord:
    return _Derived(conn, _current_rows(conn), root).record(row)


def _event_type(normalized: dict) -> str:
    if normalized["category"] == "decision" and normalized["status"] in (
        "proposed",
        "accepted",
        "superseded",
    ):
        return "decision_" + normalized["status"]
    return "knowledge_updated"


def _check_permissions(conn, normalized: dict, author: Author, current) -> None:
    """Author rules for a NEW revision (retries return before this)."""
    if author.kind == "user":
        return
    knowledge_id = normalized["id"]
    if normalized["status"] == "accepted":
        raise ValidationError(
            "status", "only the user may set status accepted (D10)"
        )
    if current is not None and current["status"] in _PROTECTED_STATUSES:
        raise ValidationError(
            "status",
            f"record {knowledge_id!r} is {current['status']}; "
            "only the user may write a new revision of it",
        )
    if normalized["status"] == "verified":
        if current is None:
            raise ValidationError(
                "status",
                "creating a record as verified is reserved for the user",
            )
        if normalized["statement"] != current["statement"]:
            raise ValidationError(
                "status",
                "a session cannot verify a statement it changes in the same write",
            )
        statement_row = _latest_statement_revision(conn, knowledge_id)
        if (
            statement_row["author_kind"] != "user"
            and statement_row["author_session_id"] == author.session_id
        ):
            raise ValidationError(
                "status",
                "a session cannot verify its own statement; a different "
                "session or the user must have written the current statement",
            )


def _check_references(conn, normalized: dict) -> None:
    for target in normalized["contradicts"]:
        if _current_row(conn, target) is None:
            raise ValidationError("contradicts", f"unknown record {target!r}")
    target_id = normalized["superseded_by"]
    if target_id is not None:
        target = _current_row(conn, target_id)
        if target is None:
            raise ValidationError("superseded_by", f"unknown record {target_id!r}")
        if target["status"] in INACTIVE_KNOWLEDGE_STATUSES:
            raise ValidationError(
                "superseded_by",
                f"record {target_id!r} is {target['status']}; "
                "must be an active record",
            )


def put_knowledge(
    conn,
    record: dict,
    *,
    expected_revision: int,
    session_id: str | None = None,
    author_kind: str = "unknown",
    root: Path | None = None,
) -> KnowledgeResult:
    """Write a whole record as a new revision (D16), with its events.

    ``expected_revision`` 0 creates; otherwise it must equal the current
    revision. Exception: a retry after a lost response (expected == current
    - 1, same content and author session) returns the current revision with
    ``created=False`` and no new events. Identical content at the CURRENT
    revision is a confirmation: it writes a new revision, clearing D18
    event flags and re-anchoring cited files to their current digests (D37).

    With ``root`` set, each readable cited file's scanner digest is stored
    in ``knowledge_anchors`` for the new revision; missing or unreadable
    files are skipped and never fail the write (D14).
    """
    if author_kind not in ("unknown", "user"):
        raise ValidationError(
            "author_kind",
            "knowledge writes require a session or author_kind='user'; "
            "unknown and external authors are rejected",
        )
    if session_id is not None and author_kind != "unknown":
        raise ValidationError(
            "author_kind", "cannot combine session_id with an explicit author_kind"
        )
    if session_id is None and author_kind != "user":
        raise ValidationError(
            "author_kind",
            "knowledge writes require a session or author_kind='user'",
        )
    if not is_int(expected_revision) or expected_revision < 0:
        raise ValidationError("expected_revision", "must be a non-negative integer")

    normalized = validate_knowledge(record)
    content = canonical_content(normalized)
    knowledge_id = normalized["id"]

    with transaction(conn):
        if session_id is not None:
            session = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise ValidationError("session_id", f"unknown session {session_id!r}")
            author = Author(
                kind="agent",
                provider=session["provider"],
                model=session["model"],
                session_id=session["session_id"],
            )
        else:
            author = Author(kind="user")

        current = _current_row(conn, knowledge_id)
        current_revision = current["revision"] if current is not None else 0

        if current is not None and expected_revision == current_revision - 1:
            # Retry after a lost response: same content, same author session.
            if (
                current["content_json"] == content
                and current["author_kind"] == author.kind
                and current["author_session_id"] == author.session_id
            ):
                return KnowledgeResult(_record(conn, current, root), False, [])
            raise StaleWriteError(knowledge_id, expected_revision, current_revision)
        if expected_revision != current_revision:
            raise StaleWriteError(knowledge_id, expected_revision, current_revision)

        _check_permissions(conn, normalized, author, current)
        _check_references(conn, normalized)

        new_revision = current_revision + 1
        summary = (
            f"{knowledge_id} r{new_revision} ({normalized['status']}): "
            f"{' '.join(normalized['statement'].split())}"
        )[:500]
        details = json.dumps(
            {
                "knowledge_id": knowledge_id,
                "revision": new_revision,
                "status": normalized["status"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        event_input = validate_event(
            {
                "type": _event_type(normalized),
                "summary": summary,
                "details": details,
                "references": normalized["evidence"],
            }
        )
        # Imported here because core imports this module at its top level.
        from .core import _insert_event_row

        event_row = _insert_event_row(
            conn, event_input, author, canonical_content(event_input)
        )
        _insert_revision(
            conn,
            knowledge_id,
            new_revision,
            normalized,
            author,
            event_row["timestamp"],
            event_row["event_id"],
            content,
        )
        if root is not None and normalized["files"]:
            # D37: anchor the content the record was written against, in the
            # same transaction as the revision and its event.
            config = _anchor_scan_config(root)
            for rel_path in normalized["files"]:
                try:
                    state = scanner.file_state(root, rel_path, config)
                except OSError:
                    continue  # unreadable: no anchor, never fail the write
                if state is None:
                    continue  # missing or not a regular file: nothing to anchor
                conn.execute(
                    "INSERT INTO knowledge_anchors (knowledge_id, revision, "
                    "path, digest, recorded_at_event) VALUES (?, ?, ?, ?, ?)",
                    (
                        knowledge_id,
                        new_revision,
                        rel_path,
                        state.digest,
                        event_row["event_id"],
                    ),
                )
        events = [Event.from_row(event_row)]

        previous = json.loads(current["contradicts"]) if current is not None else []
        added = [t for t in normalized["contradicts"] if t not in previous]
        if added:
            conflict_input = validate_event(
                {
                    "type": "conflict_detected",
                    "summary": f"{knowledge_id} contradicts {', '.join(added)}"[:500],
                    "details": json.dumps(
                        {"knowledge_id": knowledge_id, "contradicts": added},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "priority": "high",
                }
            )
            conflict_row = _insert_event_row(
                conn, conflict_input, author, canonical_content(conflict_input)
            )
            events.append(Event.from_row(conflict_row))

        result = KnowledgeResult(
            _record(conn, _current_row(conn, knowledge_id), root), True, events
        )
    return result


def get_knowledge(
    conn, knowledge_id: str, *, root: Path | None = None
) -> KnowledgeRecord:
    if not isinstance(knowledge_id, str) or not knowledge_id.strip():
        raise ValidationError("id", "must be a non-blank string")
    row = _current_row(conn, knowledge_id)
    if row is None:
        raise ValidationError("id", f"unknown knowledge record {knowledge_id!r}")
    return _record(conn, row, root)


def knowledge_history(conn, knowledge_id: str, *, latest: int | None = None) -> list[KnowledgeRevision]:
    if not isinstance(knowledge_id, str) or not knowledge_id.strip():
        raise ValidationError("id", "must be a non-blank string")
    query = "SELECT * FROM knowledge_revisions WHERE knowledge_id = ? ORDER BY revision"
    if latest is None:
        rows = conn.execute(query, (knowledge_id,)).fetchall()
    else:
        rows = conn.execute(query + " DESC LIMIT ?", (knowledge_id, latest)).fetchall()[::-1]
    if not rows:
        raise ValidationError("id", f"unknown knowledge record {knowledge_id!r}")
    return [KnowledgeRevision.from_row(row) for row in rows]


def list_knowledge(
    conn,
    *,
    status: str | None = None,
    category: str | None = None,
    system: str | None = None,
    include_inactive: bool = False,
    root: Path | None = None,
) -> list[KnowledgeRecord]:
    if status is not None and status not in KNOWLEDGE_STATUSES:
        raise ValidationError(
            "status", "must be one of: " + ", ".join(KNOWLEDGE_STATUSES)
        )
    if category is not None and category not in KNOWLEDGE_CATEGORIES:
        raise ValidationError(
            "category", "must be one of: " + ", ".join(KNOWLEDGE_CATEGORIES)
        )
    if system is not None and not isinstance(system, str):
        raise ValidationError("system", "must be a string")
    currents = _current_rows(conn)
    derived = _Derived(conn, currents, root)
    out = []
    for row in currents.values():  # ordered by id
        if not include_inactive and row["status"] in INACTIVE_KNOWLEDGE_STATUSES:
            continue
        if status is not None and row["status"] != status:
            continue
        if category is not None and row["category"] != category:
            continue
        if system is not None and row["system"] != system:
            continue
        out.append(derived.record(row))
    return out


def search_knowledge(
    conn, query: str, *, include_inactive: bool = False, root: Path | None = None
) -> list[KnowledgeRecord]:
    """Case-insensitive AND search over id, statement, system and rationale."""
    if not isinstance(query, str) or not query.strip():
        raise ValidationError("query", "must be a non-blank string")
    terms = query.casefold().split()
    currents = _current_rows(conn)
    derived = _Derived(conn, currents, root)
    out = []
    for row in currents.values():  # ordered by id
        if not include_inactive and row["status"] in INACTIVE_KNOWLEDGE_STATUSES:
            continue
        haystacks = (
            row["knowledge_id"].casefold(),
            row["statement"].casefold(),
            (row["system"] or "").casefold(),
            (row["rationale"] or "").casefold(),
        )
        if all(any(term in text for text in haystacks) for term in terms):
            out.append(derived.record(row))
    return out


def list_conflicts(conn, *, root: Path | None = None) -> list[Conflict]:
    """Pairs of active records where one contradicts the other; each pair once."""
    currents = _current_rows(conn)
    active = {
        kid: row
        for kid, row in currents.items()
        if row["status"] not in INACTIVE_KNOWLEDGE_STATUSES
    }
    pairs: set[tuple[str, str]] = set()
    for kid, row in active.items():
        for target in json.loads(row["contradicts"]):
            if target != kid and target in active:
                pairs.add(tuple(sorted((kid, target))))
    derived = _Derived(conn, currents, root)
    return [
        Conflict(derived.record(currents[a]), derived.record(currents[b]))
        for a, b in sorted(pairs)
    ]


# ---------------------------------------------------------------------------
# Export / import (D16: .agent-sync/export/records.json, never read
# automatically, excluded from scanning)
# ---------------------------------------------------------------------------


def _revision_export(row) -> dict:
    return {
        "revision": row["revision"],
        "category": row["category"],
        "statement": row["statement"],
        "status": row["status"],
        "system": row["system"],
        "rationale": row["rationale"],
        "evidence": json.loads(row["evidence"]),
        "files": json.loads(row["files"]),
        "contradicts": json.loads(row["contradicts"]),
        "superseded_by": row["superseded_by"],
        "author": {
            "kind": row["author_kind"],
            "provider": row["author_provider"],
            "model": row["author_model"],
            "session_id": row["author_session_id"],
        },
        "timestamp": row["timestamp"],
        "anchors": [],
    }


def export_knowledge(conn, root: Path) -> Path:
    """Write ALL revisions deterministically and atomically; return the path.

    ``event_id`` is intentionally not exported: import assigns one new event
    to every imported revision, so exporting it would break the
    export -> import -> export byte-identity guarantee.
    """
    rows = conn.execute(
        "SELECT kr.*, a.path AS anchor_path, a.digest AS anchor_digest "
        "FROM knowledge_revisions kr LEFT JOIN knowledge_anchors a "
        "ON a.knowledge_id = kr.knowledge_id AND a.revision = kr.revision "
        "ORDER BY kr.knowledge_id, kr.revision, a.path"
    )
    records: list[dict] = []
    for row in rows:
        if not records or records[-1]["id"] != row["knowledge_id"]:
            records.append({"id": row["knowledge_id"], "revisions": []})
        revisions = records[-1]["revisions"]
        if not revisions or revisions[-1]["revision"] != row["revision"]:
            revisions.append(_revision_export(row))
        if row["anchor_path"] is not None:
            revisions[-1]["anchors"].append({
                "path": row["anchor_path"], "digest": row["anchor_digest"],
            })
    document = {"schema_version": 2, "records": records}
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    out = Path(root) / ".agent-sync" / "export" / "records.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix=".records-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, out)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return out


def _validate_import_author(value, knowledge_id: str, revision: int) -> Author:
    field = "import.records.revisions.author"
    where = f" (record {knowledge_id!r} r{revision})"
    if not isinstance(value, dict):
        raise ValidationError(field, "must be an object" + where)
    for key in value:
        if key not in ("kind", "provider", "model", "session_id"):
            raise ValidationError(f"{field}.{key}", "unknown field" + where)
    kind = value.get("kind")
    if kind not in ("agent", "user"):
        raise ValidationError(f"{field}.kind", "must be agent or user" + where)
    session_id = value.get("session_id")
    if kind == "agent":
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValidationError(
                f"{field}.session_id", "required for agent authors" + where
            )
    elif session_id is not None:
        raise ValidationError(
            f"{field}.session_id", "must be null for user authors" + where
        )
    for key in ("provider", "model"):
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise ValidationError(f"{field}.{key}", "must be a string or null" + where)
    return Author(
        kind=kind,
        provider=value.get("provider"),
        model=value.get("model"),
        session_id=session_id,
    )


_ANCHOR_DIGEST = re.compile(r"(?:sha256:[0-9a-f]{64}|stat:[0-9]+:-?[0-9]+)")


def _validate_import_anchors(value, files: list[str], where: str) -> list[tuple[str, str]]:
    field = "import.records.revisions.anchors"
    if not isinstance(value, list):
        raise ValidationError(field, "must be a list" + where)
    cited = set(files)
    anchors = {}
    for item in value:
        if not isinstance(item, dict) or set(item) != {"path", "digest"}:
            raise ValidationError(field, "each anchor requires path and digest" + where)
        path, digest = item["path"], item["digest"]
        if not isinstance(path, str) or path not in cited or path in anchors:
            raise ValidationError(f"{field}.path", "must be a unique cited file" + where)
        if not isinstance(digest, str) or not _ANCHOR_DIGEST.fullmatch(digest):
            raise ValidationError(f"{field}.digest", "invalid file fingerprint" + where)
        anchors[path] = digest
    return list(anchors.items())


def _validate_import(data) -> list[tuple]:
    """Validate the WHOLE file before anything is written.

    Field rules and internal references are re-checked. Author permissions
    and the activeness of a ``superseded_by`` target at the time of the
    original write are NOT re-enforced: they held when the revision was
    written, and the global order of revisions across records is not
    recoverable from the export.
    """
    if not isinstance(data, dict):
        raise ValidationError("import", "expected a JSON object")
    for key in data:
        if key not in ("schema_version", "records"):
            raise ValidationError(f"import.{key}", "unknown field")
    version = data.get("schema_version")
    if not is_int(version) or version not in (1, 2):
        raise ValidationError("import.schema_version", "must be 1 or 2")
    records = data.get("records")
    if not isinstance(records, list):
        raise ValidationError("import.records", "must be a list")

    entries: list[tuple] = []
    seen: set[str] = set()
    for item in records:
        if not isinstance(item, dict):
            raise ValidationError("import.records", "each record must be an object")
        for key in item:
            if key not in ("id", "revisions"):
                raise ValidationError(f"import.records.{key}", "unknown field")
        knowledge_id = validate_knowledge_id(item.get("id"), "import.records.id")
        if knowledge_id in seen:
            raise ValidationError(
                "import.records.id", f"duplicate record {knowledge_id!r}"
            )
        seen.add(knowledge_id)
        revisions = item.get("revisions")
        if not isinstance(revisions, list) or not revisions:
            raise ValidationError(
                "import.records.revisions",
                f"record {knowledge_id!r} must have a non-empty list of revisions",
            )
        for number, revision in enumerate(revisions, start=1):
            where = f" (record {knowledge_id!r} r{number})"
            if not isinstance(revision, dict):
                raise ValidationError(
                    "import.records.revisions", "each revision must be an object" + where
                )
            if not is_int(revision.get("revision")) or revision["revision"] != number:
                raise ValidationError(
                    "import.records.revisions.revision",
                    "revisions must be numbered 1..n in order" + where,
                )
            if "id" in revision and revision["id"] != knowledge_id:
                raise ValidationError(
                    "import.records.revisions.id", "does not match the record id" + where
                )
            fields = {
                key: value
                for key, value in revision.items()
                if key not in ("revision", "author", "timestamp", "id")
                and not (key == "anchors" and version == 2)
                # Exported null optionals mean "absent"; put input is strict.
                and not (
                    key in ("system", "rationale", "superseded_by") and value is None
                )
            }
            fields["id"] = knowledge_id
            normalized = validate_knowledge(fields)
            author = _validate_import_author(
                revision.get("author"), knowledge_id, number
            )
            timestamp = revision.get("timestamp")
            if not isinstance(timestamp, str) or not timestamp.strip():
                raise ValidationError(
                    "import.records.revisions.timestamp",
                    "required non-blank string" + where,
                )
            anchors = (
                _validate_import_anchors(revision.get("anchors"), normalized["files"], where)
                if version == 2 else []
            )
            entries.append((knowledge_id, number, normalized, author, timestamp, anchors))

    for knowledge_id, _number, normalized, _author, _timestamp, _anchors in entries:
        for target in normalized["contradicts"]:
            if target not in seen:
                raise ValidationError(
                    "contradicts",
                    f"record {knowledge_id!r} contradicts unknown record {target!r}",
                )
        target = normalized["superseded_by"]
        if target is not None and target not in seen:
            raise ValidationError(
                "superseded_by",
                f"record {knowledge_id!r} names unknown record {target!r}",
            )
    return entries


def import_knowledge(conn, path: Path) -> int:
    """Import an export into a store with no knowledge records.

    Preserves revision numbers, content, original authors, timestamps, and
    version 2 file fingerprints without reading the destination files.
    Creates ONE ``knowledge_updated`` event authored by ``user``; every
    imported revision references it. Returns the number of revisions.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AgentSyncError(f"cannot read {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8-sig")  # D12: tolerate PowerShell BOMs
    except UnicodeDecodeError as exc:
        raise AgentSyncError(f"{path} is not valid UTF-8: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError("import", f"invalid JSON in {path}: {exc}") from exc

    entries = _validate_import(data)
    total = len(entries)
    record_count = len({entry[0] for entry in entries})

    with transaction(conn):
        if conn.execute(
            "SELECT 1 FROM knowledge_revisions LIMIT 1"
        ).fetchone() is not None:
            raise ValidationError(
                "import",
                "the store already has knowledge records; import requires an "
                "empty knowledge store",
            )
        from .core import _insert_event_row

        event_input = validate_event(
            {
                "type": "knowledge_updated",
                "summary": (
                    f"imported {record_count} knowledge record(s), "
                    f"{total} revision(s)"
                )[:500],
                "details": json.dumps(
                    {"imported_records": record_count, "imported_revisions": total},
                    sort_keys=True,
                ),
            }
        )
        event_row = _insert_event_row(
            conn, event_input, Author(kind="user"), canonical_content(event_input)
        )
        event_id = event_row["event_id"]
        for knowledge_id, number, normalized, author, timestamp, anchors in entries:
            _insert_revision(
                conn,
                knowledge_id,
                number,
                normalized,
                author,
                timestamp,
                event_id,
                canonical_content(normalized),
            )
            conn.executemany(
                "INSERT INTO knowledge_anchors (knowledge_id, revision, "
                "path, digest, recorded_at_event) VALUES (?, ?, ?, ?, ?)",
                ((knowledge_id, number, file, digest, event_id) for file, digest in anchors),
            )
    return total
