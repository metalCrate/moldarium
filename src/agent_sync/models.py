"""Enums, dataclasses and event input validation (architecture D5, D8, D11)."""

from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Any

from .errors import ValidationError
from .scanner import ChangeSet

EVENT_TYPES = frozenset(
    {
        "review_requested",
        "review_commit_set",
        "review_resolved",
        "review_outcome_recorded",
        "implementation_changed",
        "knowledge_updated",
        "decision_proposed",
        "decision_accepted",
        "decision_superseded",
        "finding_reported",
        "issue_discovered",
        "issue_resolved",
        "experiment_completed",
        "task_started",
        "task_completed",
        "message_sent",
        "conflict_detected",
        "external_change_detected",
    }
)
# D19: created only by knowledge writes (knowledge_updated, decision_*),
# change detection (external_change_detected) or the review workflow
# (review_*); publish_event rejects them.
RESERVED_EVENT_TYPES = frozenset(
    {
        "knowledge_updated",
        "decision_proposed",
        "decision_accepted",
        "decision_superseded",
        "external_change_detected",
        "review_requested",
        "review_commit_set",
        "review_resolved",
        "review_outcome_recorded",
    }
)
PRIORITIES = ("low", "normal", "high")
VERIFICATION_STATUSES = (
    "unverified",
    "partially_verified",
    "verified",
    "failed",
)
AUTHOR_KINDS = ("agent", "user", "external", "unknown")
# Kinds a caller may state explicitly without a session (D8).
PUBLISH_AUTHOR_KINDS = ("unknown", "user", "external")

_INPUT_FIELDS = frozenset(
    {
        "type",
        "summary",
        "schema_version",
        "system",
        "details",
        "changed_files",
        "invalidates",
        "references",
        "base_revision",
        "verification",
        "priority",
        "idempotency_key",
    }
)
_SYSTEM_ASSIGNED_FIELDS = frozenset({"event_id", "timestamp", "author"})
_VERIFICATION_FIELDS = frozenset(
    {"status", "tests_passed", "tests_failed", "tests_not_run"}
)

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def utc_now() -> str:
    """UTC ISO 8601 timestamp ending in Z, second precision (D11)."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def is_int(value: Any) -> bool:
    """True for real integers only; a boolean is not an integer."""
    return isinstance(value, int) and not isinstance(value, bool)


def _string_list(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise ValidationError(field_name, "must be a list of strings")
    return list(value)


def _normalize_changed_path(path: str, field_name: str = "changed_files") -> str:
    normalized = path.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise ValidationError(
            field_name, f"absolute paths are not allowed: {path!r}"
        )
    if ".." in normalized.split("/"):
        raise ValidationError(
            field_name, f"'..' segments are not allowed: {path!r}"
        )
    # "./a" and "a//b" must match the paths a scan reports.
    normalized = posixpath.normpath(normalized)
    if normalized == ".":
        raise ValidationError(field_name, f"not a file path: {path!r}")
    return normalized


def _validate_verification(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValidationError("verification", "must be an object")
    for key in value:
        if key not in _VERIFICATION_FIELDS:
            raise ValidationError(f"verification.{key}", "unknown field")
    status = value.get("status")
    if not isinstance(status, str) or status not in VERIFICATION_STATUSES:
        raise ValidationError(
            "verification.status",
            "required; must be one of: " + ", ".join(VERIFICATION_STATUSES),
        )
    out: dict = {
        "status": status,
        "tests_passed": None,
        "tests_failed": None,
        "tests_not_run": [],
    }
    for key in ("tests_passed", "tests_failed"):
        if key in value:
            number = value[key]
            if not is_int(number) or number < 0:
                raise ValidationError(
                    f"verification.{key}", "must be a non-negative integer"
                )
            out[key] = number
    if "tests_not_run" in value:
        out["tests_not_run"] = _string_list(
            value["tests_not_run"], "verification.tests_not_run"
        )
    return out


def validate_event(data: Any) -> dict:
    """Validate raw event input and return a normalized dict with defaults.

    The normalized dict contains exactly the input fields; ``event_id``,
    ``timestamp`` and ``author`` are assigned by the system and rejected here.
    The ``base_revision`` upper bound (current revision) is checked by the core
    inside the write transaction.
    """
    if not isinstance(data, dict):
        raise ValidationError("event", "expected a JSON object")
    for key in data:
        if key not in _INPUT_FIELDS:
            if key in _SYSTEM_ASSIGNED_FIELDS:
                raise ValidationError(
                    str(key), "is assigned by the system; do not provide it"
                )
            raise ValidationError(str(key), "unknown field")

    out: dict = {
        "schema_version": 1,
        "system": None,
        "details": None,
        "changed_files": [],
        "invalidates": [],
        "references": [],
        "base_revision": None,
        "verification": None,
        "priority": "normal",
        "idempotency_key": None,
    }

    event_type = data.get("type")
    if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
        raise ValidationError(
            "type", "required; must be one of: " + ", ".join(sorted(EVENT_TYPES))
        )
    out["type"] = event_type

    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValidationError("summary", "required non-blank string")
    if len(summary) > 500:
        raise ValidationError("summary", "must be at most 500 characters")
    out["summary"] = summary

    if "schema_version" in data:
        version = data["schema_version"]
        if not is_int(version) or version != 1:
            raise ValidationError("schema_version", "must be 1")

    for key in ("system", "details"):
        if key in data:
            if not isinstance(data[key], str):
                raise ValidationError(key, "must be a string")
            out[key] = data[key]

    if "changed_files" in data:
        out["changed_files"] = [
            _normalize_changed_path(p)
            for p in _string_list(data["changed_files"], "changed_files")
        ]
    for key in ("invalidates", "references"):
        if key in data:
            out[key] = _string_list(data[key], key)

    if "base_revision" in data:
        revision = data["base_revision"]
        if not is_int(revision) or revision < 0:
            raise ValidationError(
                "base_revision", "must be a non-negative integer"
            )
        out["base_revision"] = revision

    if "verification" in data:
        out["verification"] = _validate_verification(data["verification"])

    if "priority" in data:
        priority = data["priority"]
        if not isinstance(priority, str) or priority not in PRIORITIES:
            raise ValidationError("priority", "must be low, normal or high")
        out["priority"] = priority

    if "idempotency_key" in data:
        key = data["idempotency_key"]
        if not isinstance(key, str) or not key.strip():
            raise ValidationError("idempotency_key", "must be a non-blank string")
        out["idempotency_key"] = key

    return out


def canonical_content(normalized: dict) -> str:
    """Deterministic JSON of normalized input, for idempotency comparison (D5)."""
    return json.dumps(
        normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


@dataclass(frozen=True)
class Author:
    kind: str
    provider: str | None = None
    model: str | None = None
    session_id: str | None = None

    def to_json(self) -> dict:
        return {
            "kind": self.kind,
            "provider": self.provider,
            "model": self.model,
            "session_id": self.session_id,
        }


@dataclass(frozen=True)
class Verification:
    status: str
    tests_passed: int | None = None
    tests_failed: int | None = None
    tests_not_run: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "status": self.status,
            "tests_passed": self.tests_passed,
            "tests_failed": self.tests_failed,
            "tests_not_run": list(self.tests_not_run),
        }

    @classmethod
    def from_json(cls, data: dict) -> "Verification":
        return cls(
            status=data["status"],
            tests_passed=data.get("tests_passed"),
            tests_failed=data.get("tests_failed"),
            tests_not_run=list(data.get("tests_not_run") or []),
        )


@dataclass(frozen=True)
class Event:
    event_id: int
    timestamp: str
    type: str
    author: Author
    summary: str
    schema_version: int = 1
    system: str | None = None
    details: str | None = None
    changed_files: list[str] = field(default_factory=list)
    invalidates: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    base_revision: int | None = None
    verification: Verification | None = None
    priority: str = "normal"
    idempotency_key: str | None = None

    def to_json(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "type": self.type,
            "author": self.author.to_json(),
            "system": self.system,
            "summary": self.summary,
            "details": self.details,
            "changed_files": list(self.changed_files),
            "invalidates": list(self.invalidates),
            "references": list(self.references),
            "base_revision": self.base_revision,
            "verification": (
                self.verification.to_json() if self.verification else None
            ),
            "priority": self.priority,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_row(cls, row) -> "Event":
        verification = row["verification"]
        return cls(
            event_id=row["event_id"],
            timestamp=row["timestamp"],
            type=row["type"],
            author=Author(
                kind=row["author_kind"],
                provider=row["author_provider"],
                model=row["author_model"],
                session_id=row["author_session_id"],
            ),
            summary=row["summary"],
            schema_version=row["schema_version"],
            system=row["system"],
            details=row["details"],
            changed_files=json.loads(row["changed_files"]),
            invalidates=json.loads(row["invalidates"]),
            references=json.loads(row["references"]),
            base_revision=row["base_revision"],
            verification=(
                Verification.from_json(json.loads(verification))
                if verification is not None
                else None
            ),
            priority=row["priority"],
            idempotency_key=row["idempotency_key"],
        )


@dataclass(frozen=True)
class Session:
    session_id: str
    agent: str
    provider: str | None
    model: str | None
    cursor: int
    started_at: str
    ended_at: str | None

    def to_json(self) -> dict:
        return {
            "session_id": self.session_id,
            "agent": self.agent,
            "provider": self.provider,
            "model": self.model,
            "cursor": self.cursor,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }

    @classmethod
    def from_row(cls, row) -> "Session":
        return cls(
            session_id=row["session_id"],
            agent=row["agent"],
            provider=row["provider"],
            model=row["model"],
            cursor=row["cursor"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
        )


@dataclass(frozen=True)
class PublishResult:
    event: Event
    created: bool


@dataclass(frozen=True)
class SessionStatus:
    session: Session
    unseen: int

    def to_json(self) -> dict:
        return {**self.session.to_json(), "unseen": self.unseen}


@dataclass(frozen=True)
class Status:
    revision: int
    sessions: list[SessionStatus]

    def to_json(self) -> dict:
        return {
            "revision": self.revision,
            "sessions": [s.to_json() for s in self.sessions],
        }


DETECTION_STATUSES = ("baseline_created", "rebaselined", "unchanged", "changed")


@dataclass(frozen=True)
class DetectionResult:
    """Outcome of ``AgentSync.detect_changes()`` (TASK-003, M2b).

    ``changes`` holds only the unclaimed changes; ``event`` is the single
    ``external_change_detected`` event they produced, or None.
    """

    status: str
    event: Event | None
    changes: ChangeSet
    unreadable: tuple[str, ...] = ()

    def to_json(self) -> dict:
        return {
            "status": self.status,
            "event": self.event.to_json() if self.event is not None else None,
            "changes": {
                "added": list(self.changes.added),
                "modified": list(self.changes.modified),
                "deleted": list(self.changes.deleted),
            },
            "unreadable": list(self.unreadable),
        }


# ---------------------------------------------------------------------------
# Knowledge records (M3, TASK-004; architecture D10, D16-D19)
# ---------------------------------------------------------------------------

KNOWLEDGE_CATEGORIES = (
    "objective",
    "decision",
    "specification",
    "invariant",
    "implementation",
    "defect",
    "experiment",
    "rejected_approach",
    "procedure",
    "question",
    "preference",
    "finding",
)
KNOWLEDGE_STATUSES = (
    "observed",
    "hypothesis",
    "proposed",
    "verified",
    "accepted",
    "superseded",
    "invalidated",
)
# D17: active means not superseded or invalidated.
INACTIVE_KNOWLEDGE_STATUSES = frozenset({"superseded", "invalidated"})
KNOWLEDGE_REVIEW_REASONS = (
    "disputed",
    "invalidated_by_event",
    "files_changed",
    "anchor_changed",
)

_KNOWLEDGE_INPUT_FIELDS = frozenset(
    {
        "id",
        "category",
        "statement",
        "status",
        "system",
        "rationale",
        "evidence",
        "files",
        "contradicts",
        "superseded_by",
    }
)
_KNOWLEDGE_OUTPUT_FIELDS = frozenset(
    {"revision", "author", "timestamp", "event_id", "disputed_by", "review_reasons"}
)
_KNOWLEDGE_ID_RE = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")


def validate_knowledge_id(value: Any, field_name: str = "id") -> str:
    """Lowercase dotted segments of [a-z0-9_-]+, at most 200 characters."""
    if not isinstance(value, str) or not value:
        raise ValidationError(field_name, "required non-empty string")
    if len(value) > 200:
        raise ValidationError(field_name, "must be at most 200 characters")
    if not _KNOWLEDGE_ID_RE.fullmatch(value):
        raise ValidationError(
            field_name,
            "must be lowercase dotted segments of [a-z0-9_-]+: " + repr(value),
        )
    return value


def _dedupe(items: list[str]) -> list[str]:
    """Remove duplicates, keeping the first occurrence of each item."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def validate_knowledge(data: Any) -> dict:
    """Validate raw knowledge input and return a normalized dict.

    The normalized dict contains exactly the input fields; ``revision``,
    ``author``, ``timestamp``, ``event_id`` and the derived fields are assigned
    by the system and rejected here. Existence of ``contradicts`` targets and
    of an active ``superseded_by`` target, and all author permission rules,
    are checked by the core inside the write transaction.
    """
    if not isinstance(data, dict):
        raise ValidationError("record", "expected a JSON object")
    for key in data:
        if key not in _KNOWLEDGE_INPUT_FIELDS:
            if key in _KNOWLEDGE_OUTPUT_FIELDS:
                raise ValidationError(
                    str(key), "is assigned by the system; do not provide it"
                )
            raise ValidationError(str(key), "unknown field")

    out: dict = {
        "system": None,
        "rationale": None,
        "evidence": [],
        "files": [],
        "contradicts": [],
        "superseded_by": None,
    }

    out["id"] = validate_knowledge_id(data.get("id"))

    category = data.get("category")
    if not isinstance(category, str) or category not in KNOWLEDGE_CATEGORIES:
        raise ValidationError(
            "category",
            "required; must be one of: " + ", ".join(KNOWLEDGE_CATEGORIES),
        )
    out["category"] = category

    statement = data.get("statement")
    if not isinstance(statement, str) or not statement.strip():
        raise ValidationError("statement", "required non-blank string")
    if len(statement) > 4000:
        raise ValidationError("statement", "must be at most 4000 characters")
    out["statement"] = statement

    status = data.get("status")
    if not isinstance(status, str) or status not in KNOWLEDGE_STATUSES:
        raise ValidationError(
            "status", "required; must be one of: " + ", ".join(KNOWLEDGE_STATUSES)
        )
    out["status"] = status

    for key in ("system", "rationale"):
        if key in data:
            if not isinstance(data[key], str):
                raise ValidationError(key, "must be a string")
            out[key] = data[key]

    if "evidence" in data:
        out["evidence"] = _dedupe(_string_list(data["evidence"], "evidence"))
        if not all(item.strip() for item in out["evidence"]):
            raise ValidationError("evidence", "entries must be non-blank")
    if "files" in data:
        out["files"] = _dedupe(
            [
                _normalize_changed_path(p, "files")
                for p in _string_list(data["files"], "files")
            ]
        )
    if "contradicts" in data:
        targets = _dedupe(_string_list(data["contradicts"], "contradicts"))
        for target in targets:
            validate_knowledge_id(target, "contradicts")
            if target == out["id"]:
                raise ValidationError("contradicts", "a record cannot contradict itself")
        out["contradicts"] = targets

    if "superseded_by" in data:
        target = data["superseded_by"]
        validate_knowledge_id(target, "superseded_by")
        if target == out["id"]:
            raise ValidationError("superseded_by", "a record cannot supersede itself")
        out["superseded_by"] = target
    if status == "superseded" and out["superseded_by"] is None:
        raise ValidationError(
            "superseded_by", "required when status is superseded"
        )
    if status != "superseded" and out["superseded_by"] is not None:
        raise ValidationError(
            "superseded_by", "only allowed when status is superseded"
        )

    if status in ("observed", "verified") and not out["evidence"]:
        raise ValidationError(
            "evidence", f"required for status {status}"
        )
    if status == "invalidated" and (
        out["rationale"] is None or not out["rationale"].strip()
    ):
        raise ValidationError("rationale", "required non-blank for status invalidated")

    return out


@dataclass(frozen=True)
class KnowledgeRevision:
    """One stored revision of a knowledge record (append-only, D16)."""

    id: str
    revision: int
    category: str
    statement: str
    status: str
    system: str | None
    rationale: str | None
    evidence: list[str]
    files: list[str]
    contradicts: list[str]
    superseded_by: str | None
    author: Author
    timestamp: str
    event_id: int

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "revision": self.revision,
            "category": self.category,
            "statement": self.statement,
            "status": self.status,
            "system": self.system,
            "rationale": self.rationale,
            "evidence": list(self.evidence),
            "files": list(self.files),
            "contradicts": list(self.contradicts),
            "superseded_by": self.superseded_by,
            "author": self.author.to_json(),
            "timestamp": self.timestamp,
            "event_id": self.event_id,
        }

    @classmethod
    def from_row(cls, row) -> "KnowledgeRevision":
        return cls(
            id=row["knowledge_id"],
            revision=row["revision"],
            category=row["category"],
            statement=row["statement"],
            status=row["status"],
            system=row["system"],
            rationale=row["rationale"],
            evidence=json.loads(row["evidence"]),
            files=json.loads(row["files"]),
            contradicts=json.loads(row["contradicts"]),
            superseded_by=row["superseded_by"],
            author=Author(
                kind=row["author_kind"],
                provider=row["author_provider"],
                model=row["author_model"],
                session_id=row["author_session_id"],
            ),
            timestamp=row["timestamp"],
            event_id=row["event_id"],
        )


@dataclass(frozen=True)
class KnowledgeRecord(KnowledgeRevision):
    """The current revision plus derived dispute/review state (D17, D18)."""

    disputed_by: list[str] = field(default_factory=list)
    review_reasons: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            **super().to_json(),
            "disputed_by": list(self.disputed_by),
            "review_reasons": [dict(r) for r in self.review_reasons],
        }

    @classmethod
    def from_revision(
        cls,
        revision: KnowledgeRevision,
        disputed_by: list[str],
        review_reasons: list[dict],
    ) -> "KnowledgeRecord":
        values = {f.name: getattr(revision, f.name) for f in fields(KnowledgeRevision)}
        return cls(
            **values,
            disputed_by=list(disputed_by),
            review_reasons=[dict(r) for r in review_reasons],
        )


@dataclass(frozen=True)
class KnowledgeResult:
    record: KnowledgeRecord
    created: bool
    events: list[Event]


@dataclass(frozen=True)
class Conflict:
    """A pair of active records that disagree; ``a.id < b.id``, each pair once."""

    a: KnowledgeRecord
    b: KnowledgeRecord

    def to_json(self) -> dict:
        return {"a": self.a.to_json(), "b": self.b.to_json()}
