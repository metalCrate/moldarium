"""Revision-bound review packets and review records (TASK-009).

A review is bound to one delegation (D25) and to an exact pair of git
commits. The public Python API (the integrator wires the CLI and hub):

- ``build_review_packet(sync, delegation, *, base, target, completion_event)``
  collects what a reviewer needs: the task path and optional handoff from the
  completion event's references, the changed paths of the exact base-to-target
  commit diff (never the working tree), the reported verification, and the
  current HEAD, so a reviewed target that is no longer current is explicit.
- ``record_review(sync, delegation, *, base, target, outcome, summary,
  completion_event_id, ...)`` stores one append-only review event.
- ``list_reviews(sync, delegation=None)`` reads recorded reviews back.

Event type: ``models.EVENT_TYPES`` has no ``note`` type, so reviews use the
generic, non-reserved ``finding_reported`` (D19 leaves it publishable).
``task_completed`` is never reused: ``completion.wait`` would misclassify a
review as a report (D25). Review events carry no ``delegation:`` reference.

References written by ``record_review``::

    review:<delegation id>
    reviewed-base:<full base object id>
    reviewed-head:<full target object id>
    review-outcome:<pass|needs_changes|blocked>
    completion-event:<event id of the task_completed report>

Git runs as a local subprocess with an argument list (no shell), like
``scanner.py``. Building a packet requires local git; recording and reading
reviews only use the database. ``build_review_packet`` and ``list_reviews``
only read, so they also work on an ``AgentSync.open_readonly`` instance.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import completion
from .core import AgentSync
from .errors import AgentSyncError, ValidationError
from .models import (
    Event,
    PublishResult,
    Verification,
    _normalize_changed_path,
    is_int,
)

# No "note" in models.EVENT_TYPES; finding_reported is the generic,
# non-reserved type. Never task_completed: wait would misclassify it (D25).
REVIEW_EVENT_TYPE = "finding_reported"
REVIEW_OUTCOMES = ("pass", "needs_changes", "blocked")

_FULL_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_GIT_TIMEOUT = 30
# Reference schemes record_review writes; parsed back by list_reviews.
_REVIEW_REF_PREFIXES = (
    "review:",
    "reviewed-base:",
    "reviewed-head:",
    "review-outcome:",
    "completion-event:",
)
# Metadata schemes that are never the task path in a completion report.
_METADATA_PREFIXES = ("delegation:", "handoff:") + _REVIEW_REF_PREFIXES


class ReviewError(AgentSyncError):
    """A review packet cannot be built: git is missing, failed, or does not
    know a revision. Invalid input raises ValidationError instead."""


@dataclass(frozen=True)
class ReviewPacket:
    """Everything a reviewer needs about one delegation's committed revision.

    ``base`` and ``target`` are full git object ids. ``changed_paths`` is the
    exact ``git diff base target`` path set (project-relative, '/' form, D11);
    working-tree changes are never included. ``current_target`` is the HEAD of
    ``sync.root`` when the packet was built (None on an unborn branch), and
    ``target_is_current`` says whether the reviewed target is still that HEAD.
    ``verification`` is what the completion event reported, not a new claim.
    """

    delegation: str
    task: str
    handoff: str | None
    base: str
    target: str
    changed_paths: list[str]
    verification: Verification | None
    completion_event_id: int
    current_target: str | None
    target_is_current: bool

    def to_json(self) -> dict:
        return {
            "delegation": self.delegation,
            "task": self.task,
            "handoff": self.handoff,
            "base": self.base,
            "target": self.target,
            "changed_paths": list(self.changed_paths),
            "verification": (
                self.verification.to_json() if self.verification else None
            ),
            "completion_event_id": self.completion_event_id,
            "current_target": self.current_target,
            "target_is_current": self.target_is_current,
        }


@dataclass(frozen=True)
class ReviewRecord:
    """One stored review event with its references parsed back."""

    event: Event
    delegation: str
    base: str
    target: str
    outcome: str
    completion_event_id: int

    def to_json(self) -> dict:
        return {
            "event": self.event.to_json(),
            "delegation": self.delegation,
            "base": self.base,
            "target": self.target,
            "outcome": self.outcome,
            "completion_event_id": self.completion_event_id,
        }


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


def _check_delegation(value: object) -> str:
    if not isinstance(value, str):
        raise ValidationError("delegation", "must be a string")
    return completion.check_id(value)


def _validate_full_id(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not _FULL_ID_RE.fullmatch(value):
        raise ValidationError(
            field_name,
            "must be a full git object id (40 or 64 lowercase hex characters)",
        )
    return value


def _completion_event(
    sync: AgentSync, value: Event | int, delegation: str, field_name: str
) -> Event:
    """The recorded task_completed report of this delegation, by Event or id."""
    if isinstance(value, Event):
        event = value
    elif is_int(value) and value >= 1:
        rows = sync.get_events(since=value - 1, limit=1)
        if not rows or rows[0].event_id != value:
            raise ValidationError(field_name, f"unknown event id {value}")
        event = rows[0]
    else:
        raise ValidationError(
            field_name, "must be an Event or a positive event id"
        )
    if event.type != "task_completed":
        raise ValidationError(
            field_name,
            f"event {event.event_id} is not a task_completed report",
        )
    if f"delegation:{delegation}" not in event.references:
        raise ValidationError(
            field_name,
            f"event {event.event_id} does not report delegation {delegation}",
        )
    return event


def _packet_paths(event: Event) -> tuple[str, str | None]:
    """Task path and optional handoff from the completion event's references.

    The task is the first reference without a metadata scheme (the form
    ``completion.finish`` writes); the handoff is the first ``handoff:<rel>``
    entry. Both must be project-relative paths (D11), validated like
    ``changed_files``. Existence on disk is not required: the packet describes
    a committed revision, and the handoff may live in another worktree.
    """
    task: str | None = None
    handoff: str | None = None
    for ref in event.references:
        if ref.startswith("handoff:"):
            if handoff is None:
                handoff = _normalize_changed_path(
                    ref[len("handoff:"):], "handoff"
                )
        elif task is None and not ref.startswith(_METADATA_PREFIXES):
            task = _normalize_changed_path(ref, "task")
    if task is None:
        raise ValidationError(
            "completion_event", "references name no task path"
        )
    return task, handoff


# ---------------------------------------------------------------------------
# Local git (argument list, never a shell; same conventions as scanner.py)
# ---------------------------------------------------------------------------


def _require_git() -> None:
    if shutil.which("git") is None:
        raise ReviewError("local git is required; it was not found on PATH")


def _run_git(root: Path, args: list[str], ok: tuple[int, ...] = (0,)) -> str:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ReviewError(
            f"git {args[0]} timed out after {_GIT_TIMEOUT}s"
        ) from exc
    except OSError as exc:
        raise ReviewError(f"failed to run git {args[0]}: {exc}") from exc
    if proc.returncode not in ok:
        stderr = os.fsdecode(proc.stderr).strip()
        raise ReviewError(f"git {' '.join(args)} failed: {stderr}")
    return os.fsdecode(proc.stdout)


def _resolve_commit(root: Path, rev: str, field_name: str) -> str:
    """Resolve a revision to a full commit object id, without a shell."""
    if (
        not isinstance(rev, str)
        or not rev.strip()
        or rev.startswith("-")
        or any(ch in rev for ch in "\0\n\r")
    ):
        raise ValidationError(
            field_name, "must be a non-empty git revision without a leading '-'"
        )
    # ^{commit} peels tags; --quiet exits 1 for an unknown revision.
    out = _run_git(
        root,
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"],
        ok=(0, 1),
    ).strip()
    if not out:
        raise ReviewError(f"{field_name}: unknown revision {rev!r}")
    if not _FULL_ID_RE.fullmatch(out):
        raise ReviewError(
            f"{field_name}: git returned an unexpected object id {out!r}"
        )
    return out


def _head_commit(root: Path) -> str | None:
    """The current HEAD as a full object id; None on an unborn branch."""
    out = _run_git(
        root,
        ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        ok=(0, 1),
    ).strip()
    return out or None


def _changed_paths(root: Path, base: str, target: str) -> list[str]:
    """The exact base-to-target commit diff; the working tree is not read.

    --no-renames lists both sides of a rename (delete + add), so the path set
    is complete. -z keeps paths with spaces or non-ASCII bytes verbatim.
    """
    out = _run_git(
        root,
        ["diff", "--relative", "--no-ext-diff", "--no-textconv",
         "--name-only", "--no-renames", "-z", base, target, "--"],
    )
    return sorted(path for path in out.split("\0") if path)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_review_packet(
    sync: AgentSync,
    delegation: str,
    *,
    base: str,
    target: str,
    completion_event: Event | int,
) -> ReviewPacket:
    """Assemble the review packet for one delegation's committed revision.

    ``sync.root`` is the project root git runs in (a linked worktree reviews
    its own HEAD; the object store is shared). ``base`` and ``target`` are
    resolved to full commit object ids; any revision syntax git understands
    is accepted, and no ancestry between them is required. ``completion_event``
    is the recorded ``task_completed`` report, as an Event or its event id; it
    must reference ``delegation:<delegation>``. Requires local git.
    """
    delegation = _check_delegation(delegation)
    event = _completion_event(
        sync, completion_event, delegation, "completion_event"
    )
    task, handoff = _packet_paths(event)
    _require_git()
    root = sync.root
    base_id = _resolve_commit(root, base, "base")
    target_id = _resolve_commit(root, target, "target")
    changed = _changed_paths(root, base_id, target_id)
    head = _head_commit(root)
    return ReviewPacket(
        delegation=delegation,
        task=task,
        handoff=handoff,
        base=base_id,
        target=target_id,
        changed_paths=changed,
        verification=event.verification,
        completion_event_id=event.event_id,
        current_target=head,
        target_is_current=head == target_id,
    )


def record_review(
    sync: AgentSync,
    delegation: str,
    *,
    base: str,
    target: str,
    outcome: str,
    summary: str,
    completion_event_id: int,
    session_id: str | None = None,
    author_kind: str = "unknown",
    idempotency_key: str | None = None,
) -> PublishResult:
    """Publish one append-only review event (``finding_reported``).

    ``base`` and ``target`` must be full commit object ids (use the packet's
    resolved fields). ``outcome`` is pass, needs_changes or blocked;
    ``summary`` is required (non-blank, at most 500 characters).
    ``completion_event_id`` must name an existing ``task_completed`` report of
    the same delegation; it is linked as ``completion-event:<id>``. The event
    claims no changed files and never satisfies ``completion.wait`` (D25).
    Authorship follows the normal publish rules (D8); ``idempotency_key``
    gives D5 retry semantics. No git is needed to record a review.
    """
    delegation = _check_delegation(delegation)
    if not isinstance(outcome, str) or outcome not in REVIEW_OUTCOMES:
        raise ValidationError(
            "outcome", "must be one of: " + ", ".join(REVIEW_OUTCOMES)
        )
    base = _validate_full_id(base, "base")
    target = _validate_full_id(target, "target")
    if not is_int(completion_event_id) or completion_event_id < 1:
        raise ValidationError(
            "completion_event_id", "must be a positive event id"
        )
    event = _completion_event(
        sync, completion_event_id, delegation, "completion_event_id"
    )
    data: dict = {
        "type": REVIEW_EVENT_TYPE,
        "summary": summary,
        "references": [
            f"review:{delegation}",
            f"reviewed-base:{base}",
            f"reviewed-head:{target}",
            f"review-outcome:{outcome}",
            f"completion-event:{event.event_id}",
        ],
    }
    if idempotency_key is not None:
        data["idempotency_key"] = idempotency_key
    return sync.publish_event(
        data, session_id=session_id, author_kind=author_kind
    )


def list_reviews(
    sync: AgentSync, delegation: str | None = None
) -> list[ReviewRecord]:
    """Recorded reviews, oldest first; optionally only one delegation's.

    Parses the references of ``finding_reported`` events; events without a
    complete, well-formed review reference set are skipped, so unrelated
    findings never appear. Purely reference-based: the linked completion
    event is not re-read. Safe on a read-only instance.
    """
    if delegation is not None:
        delegation = _check_delegation(delegation)
    out: list[ReviewRecord] = []
    for event in sync.events_of_type(REVIEW_EVENT_TYPE):
        record = _review_from_event(event)
        if record is None:
            continue
        if delegation is None or record.delegation == delegation:
            out.append(record)
    return out


def _review_from_event(event: Event) -> ReviewRecord | None:
    refs: dict[str, str] = {}
    for ref in event.references:
        for prefix in _REVIEW_REF_PREFIXES:
            if ref.startswith(prefix):
                refs.setdefault(prefix[:-1], ref[len(prefix):])
                break
    try:
        delegation = _check_delegation(refs["review"])
        base = _validate_full_id(refs["reviewed-base"], "base")
        target = _validate_full_id(refs["reviewed-head"], "target")
        outcome = refs["review-outcome"]
        if outcome not in REVIEW_OUTCOMES:
            raise ValidationError("outcome", "unknown review outcome")
        raw_id = refs["completion-event"]
        if not re.fullmatch(r"[0-9]+", raw_id) or int(raw_id) < 1:
            raise ValidationError(
                "completion_event_id", "must be a positive event id"
            )
    except (KeyError, ValidationError):
        return None
    return ReviewRecord(
        event=event,
        delegation=delegation,
        base=base,
        target=target,
        outcome=outcome,
        completion_event_id=int(raw_id),
    )
