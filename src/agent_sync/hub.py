"""Read-only multi-project hub (HUB-001; PLAN-002 U1, bounded release).

Shows sessions, task-completion reports (delegations) and recent activity
across explicitly registered projects, with honest status labels. Database
access goes through read-only ``core`` methods (``AgentSync.open_readonly``);
this module never creates, migrates or writes a project database, never
scans, publishes or launches anything. The only writes are the explicit
registry actions (``add_roots``/``remove_roots``), which touch the user-level
``~/.agent-sync/hub/projects.json`` — never a project file (D24 rationale).

Delegation lock files are probed exactly like ``completion._has_ended``:
size-0 guard first, then a ``try_lock`` that is released immediately. A held
lock is labelled "started (lock held; may be queued)", never "running"
(PLAN-002 C2). All agent-authored text is stripped of control characters
before it reaches any output surface (C5); ``details`` is truncated.

The web hub backend (TASK-011A: ``project_index``, ``web_overview``,
``history_page``) builds the fixed browser contract on the same row builders
and labels, with every section bounded to ``WEB_SECTION_LIMIT`` rows and
keyset-paginated history reads in ``core``. The terminal snapshot keeps its
exact legacy shape. ``hub_web`` serves these reads on loopback only.

TASK-011D hardening: the server-owned cache also memoizes the root->database
resolution (refreshed when the root set or ``AGENT_SYNC_DB`` changes) and
final delegation lock states, and each overview refresh opens/probes at most
``WEB_LOCK_PROBE_LIMIT`` lock files — so poll cost does not grow with git
subprocesses or the historical lock directory. Live sessions, lock observations and
the staleness cutoff still refresh on every poll.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import completion, live, locks, review, review_requests, usage
from .core import AgentSync
from .db import SCHEMA_VERSION, connect_readonly
from .errors import (
    AgentSyncError,
    DatabaseError,
    NotInitializedError,
    ValidationError,
)
from .models import Event
from .paths import database_path, find_root

ACTIVITY_LIMIT = 10
DETAILS_LIMIT = 2000
STALE_AFTER_SECONDS = 7200  # matches core.stale_edit_sessions' default
# Web hub (TASK-011A): every overview section is bounded to this many rows,
# and history pages are capped by core.PAGE_LIMIT_MAX. The overview never
# fetches all history: newest-N keyset reads only (PLAN-003 W2).
WEB_SECTION_LIMIT = 24
# TASK-011D: at most this many delegation lock files are opened/probed per
# overview refresh. Directory discovery also advances in bounded batches.
WEB_LOCK_PROBE_LIMIT = 64
HISTORY_KINDS = ("tasks", "sessions", "events")

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DELEGATION_ID_RE = re.compile(r"[0-9a-f]{12}")
_CLAUDE_SESSION_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

SESSION_STATE_LABELS = {
    "ended": "ended",
    "active_unconfirmed": "active (no end recorded; liveness unconfirmed)",
    "stale_candidate": "stale? (no end recorded, no recent activity)",
}
DELEGATION_STATE_LABELS = {
    "not_started": "not started",
    "started_lock_held": "started (lock held; may be queued)",
    "ended": "ended (lock released)",
    "unknown": "unknown (no lock file)",
}


# ---------------------------------------------------------------------------
# Terminal-safe text (PLAN-002 C5)
# ---------------------------------------------------------------------------


def _safe_text(value: object) -> str | None:
    """Control characters (ANSI escapes, C0/C1) become spaces; None stays."""
    if value is None:
        return None
    return _CONTROL_RE.sub(" ", str(value))


def _line(value: object, limit: int = 200) -> str:
    """One terminal-safe line: sanitized, whitespace collapsed, truncated."""
    if value is None:
        return ""
    text = " ".join(_safe_text(value).split())
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..." if limit >= 4 else text[:limit]
    return text


def _sanitize_event(data: dict) -> dict:
    """Sanitize every agent-authored field of an ``Event.to_json()`` dict."""
    out = dict(data)
    out["summary"] = _safe_text(data.get("summary"))
    details = _safe_text(data.get("details"))
    if details is not None and len(details) > DETAILS_LIMIT:
        details = details[:DETAILS_LIMIT] + "... [truncated]"
    out["details"] = details
    out["system"] = _safe_text(data.get("system"))
    author = dict(data.get("author") or {})
    for key in ("kind", "provider", "model", "session_id"):
        author[key] = _safe_text(author.get(key))
    out["author"] = author
    for key in ("changed_files", "invalidates", "references"):
        out[key] = [_safe_text(item) for item in data.get(key) or []]
    out["idempotency_key"] = _safe_text(data.get("idempotency_key"))
    verification = data.get("verification")
    if verification is not None:
        verification = dict(verification)
        verification["tests_not_run"] = [
            _safe_text(item) for item in verification.get("tests_not_run") or []
        ]
    out["verification"] = verification
    return out


# ---------------------------------------------------------------------------
# User-level project registry (PLAN-002 7.3). Never read from a project.
# ---------------------------------------------------------------------------


def registry_path() -> Path:
    return _resolve_root("~") / ".agent-sync" / "hub" / "projects.json"


def _validate_root_string(value: object, *, require_absolute: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("project", "must be a non-blank path string")
    if _CONTROL_RE.search(value):
        raise ValidationError("project", "control characters in path")
    if value.replace("\\", "/").startswith("//"):
        # Checking a UNC/device path would contact the host (PLAN-002 8).
        raise ValidationError(
            "project", f"UNC/network paths are not supported: {value!r}"
        )
    if require_absolute and not (
        value.startswith("~") or Path(value).is_absolute()
    ):
        raise ValidationError(
            "project", f"must be an absolute path or start with ~: {value!r}"
        )
    return value


def _resolve_root(value: str, *, require_absolute: bool = True) -> Path:
    _validate_root_string(value, require_absolute=require_absolute)
    expanded = os.path.expanduser(value)
    _validate_root_string(expanded, require_absolute=require_absolute)
    if expanded.startswith("~"):
        raise ValidationError("project", f"cannot expand home directory: {value!r}")
    return Path(expanded).resolve()


def _project_root(start: Path) -> Path:
    try:
        return find_root(start)
    except NotInitializedError:
        return start


def _root_key(root: Path) -> str:
    return os.path.normcase(str(root))


def load_roots() -> list[Path]:
    """The registered project roots, resolved and deduplicated. A missing
    registry means an empty list; a malformed one is an error (never
    silently ignored). ``utf-8-sig`` tolerates PowerShell 5.1 BOMs (D12)."""
    path = registry_path()
    if not path.is_file():
        return []
    try:
        raw = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise AgentSyncError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise AgentSyncError(f"invalid JSON in {path}: {exc}") from exc
    source = str(path)
    if not isinstance(data, dict):
        raise AgentSyncError(f"{source}: must be a JSON object")
    unknown = set(data) - {"schema_version", "projects"}
    if unknown:
        raise AgentSyncError(
            f"{source}: unknown field(s): " + ", ".join(sorted(unknown))
        )
    version = data.get("schema_version")
    if isinstance(version, bool) or version != 1:
        raise AgentSyncError(f"{source}: schema_version must be 1")
    projects = data.get("projects")
    if not isinstance(projects, list):
        raise AgentSyncError(f"{source}: projects must be a list of paths")
    roots: list[Path] = []
    seen: set[str] = set()
    for item in projects:
        try:
            root = _resolve_root(item)
        except ValidationError as exc:
            raise AgentSyncError(f"{source}: {exc}") from exc
        key = _root_key(root)
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def _save_roots(roots: list[Path]) -> None:
    """Atomic write of the user-level registry (an explicit config action)."""
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"schema_version": 1, "projects": [str(r) for r in roots]}
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".projects-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def _registry_update():
    directory = registry_path().parent
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "projects.lock").open("a+b") as lock:
        deadline = time.monotonic() + 5
        while not locks.try_lock(lock):
            if time.monotonic() >= deadline:
                raise AgentSyncError("project registry is busy")
            time.sleep(0.05)
        yield


@_registry_update()
def add_roots(dirs: list[str]) -> dict:
    """Register project directories (explicit user action, never a refresh)."""
    roots = load_roots()
    seen = {_root_key(r) for r in roots}
    added: list[str] = []
    already: list[str] = []
    for value in dirs:
        root = _resolve_root(value)
        if not root.is_dir():
            raise AgentSyncError(f"not a directory: {root}")
        root = _project_root(root)
        key = _root_key(root)
        if key in seen:
            already.append(str(root))
        else:
            seen.add(key)
            roots.append(root)
            added.append(str(root))
    if added:
        _save_roots(roots)
    return {
        "added": added,
        "already_registered": already,
        "registry": str(registry_path()),
    }


@_registry_update()
def remove_roots(dirs: list[str]) -> dict:
    """Unregister project directories; nothing in the project is touched."""
    roots = load_roots()
    seen = {_root_key(r) for r in roots}
    targets = set()
    not_registered = []
    for value in dirs:
        candidate = _resolve_root(value)
        keys = {_root_key(candidate), _root_key(_project_root(candidate))}
        targets.update(keys)
        if keys.isdisjoint(seen):
            not_registered.append(value)
    removed = [str(r) for r in roots if _root_key(r) in targets]
    kept = [r for r in roots if _root_key(r) not in targets]
    if removed:
        _save_roots(kept)
    return {
        "removed": removed,
        "not_registered": not_registered,
        "registry": str(registry_path()),
    }


def select_roots(
    project_dirs: list[str] | None, all_projects: bool
) -> list[Path]:
    """Which roots a hub invocation shows.

    ``--all``: the registry (empty -> NotInitializedError, exit 3).
    ``--project DIR`` (repeatable): find the project root from each directory;
    a directory without a project is kept and shown as a per-project error.
    Default: the project around the cwd (NotInitializedError if none).
    """
    if all_projects:
        roots = load_roots()
        if not roots:
            raise NotInitializedError(
                "no projects registered; run 'agent-sync hub projects add DIR'"
            )
        return roots
    if project_dirs:
        roots = []
        seen: set[str] = set()
        for value in project_dirs:
            start = _resolve_root(value, require_absolute=False)
            root = _project_root(start)
            key = _root_key(root)
            if key not in seen:
                seen.add(key)
                roots.append(root)
        return roots
    return [find_root()]


# ---------------------------------------------------------------------------
# Delegation lock probing (read-only; PLAN-002 3.5, C2)
# ---------------------------------------------------------------------------


def _lock_state(path: Path) -> str:
    """not_started | started_lock_held | ended | unknown.

    The size-0 guard comes first: ``try_lock`` on a zero-length file can
    fail for OS reasons and would mislabel "not started" as locked. The
    probe lock is released immediately when the handle closes.
    """
    try:
        if path.stat().st_size == 0:
            return "not_started"
        with open(path, "rb") as handle:
            held = not locks.try_lock(handle)
        return "started_lock_held" if held else "ended"
    except FileNotFoundError:
        return "not_started"
    except OSError:
        return "unknown"


def _reports_by_delegation(reports: list[Event]) -> dict[str, list[dict]]:
    """Join task_completed events to delegation IDs by reference (D25)."""
    out: dict[str, list[dict]] = {}
    for event in reports:
        data = _sanitize_event(event.to_json())
        for ref in data["references"]:
            if ref.startswith("delegation:"):
                did = ref[len("delegation:"):]
                if _DELEGATION_ID_RE.fullmatch(did):
                    out.setdefault(did, []).append(data)
    return out


def _handoff_reference(report: dict) -> str | None:
    """The report's ``handoff:<path>`` reference (TASK-008), if any.

    The JSON document keeps its existing shape: the handoff travels inside
    ``report.references``; only the text view names it explicitly.
    """
    for ref in report.get("references") or []:
        if ref.startswith("handoff:"):
            return ref[len("handoff:"):]
    return None


def _delegation_rows(
    states: dict[str, str], reports_by_id: dict[str, list[dict]]
) -> list[dict]:
    """One row per delegation id (lock state or report), ordered by id.

    ``outcome`` is ``blocked`` when the latest report carries the
    self-reported ``outcome:blocked`` marker (TASK-051), ``completed`` for
    any other report, and None before a report.
    """
    out = []
    for did in sorted(set(states) | set(reports_by_id)):
        reports = reports_by_id.get(did, [])
        report = reports[-1] if reports else None  # latest report
        task = None
        if report is not None:
            for ref in report["references"]:
                if not ref.startswith(("delegation:", "handoff:", "outcome:")):
                    task = ref
                    break
        out.append({
            "id": did,
            "state": states.get(did, "unknown"),
            "task": task,
            "report": report,
            "report_count": len(reports),
            "outcome": (
                completion.report_outcome(report["references"])
                if report is not None else None
            ),
        })
    return out


def _rank_delegations(out: list[dict], section_limit: int) -> list[dict]:
    """Bounded web view: live work first (a held lock may be queued, C2),
    then the most recently reported delegations, then the rest. The legacy
    terminal/JSON order (by id) is untouched when unbounded."""
    def rank(delegation: dict):
        if delegation["state"] == "started_lock_held":
            return (0, 0, delegation["id"])
        report = delegation["report"]
        if report is not None:
            return (1, -report["event_id"], delegation["id"])
        return (2, 0, delegation["id"])

    out.sort(key=rank)
    return out[:section_limit]


def _delegations(
    db_path: Path,
    reports_by_id: dict[str, list[dict]],
    *,
    section_limit: int | None = None,
) -> list[dict]:
    directory = db_path.parent / "delegations"
    states: dict[str, str] = {}
    try:
        candidates = sorted(directory.glob("*.lock"))
    except OSError:
        candidates = []
    for path in candidates:
        did = path.stem
        if _DELEGATION_ID_RE.fullmatch(did):
            states[did] = _lock_state(path)
    out = _delegation_rows(states, reports_by_id)
    if section_limit is not None:
        out = _rank_delegations(out, section_limit)
    return out


class _WebLockDiscovery:
    """Discover lock files incrementally and retain a bounded set of states."""

    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.entries = None

    def close(self) -> None:
        if self.entries is not None:
            self.entries.close()
            self.entries = None

    def refresh(self, directory: Path, reports_by_id: dict[str, list[dict]]) -> dict:
        states = self.states
        probed: set[str] = set()

        def probe(did: str) -> None:
            path = directory / f"{did}.lock"
            probed.add(did)
            states.pop(did, None)
            try:
                if path.is_file():
                    states[did] = _lock_state(path)
            except OSError:
                states[did] = "unknown"

        # Refresh reported and known live locks first. Reserve at least
        # half the probe budget for discovery and round-robin rechecks.
        priority = dict.fromkeys(reports_by_id)
        priority.update(dict.fromkeys(
            did for did, state in states.items() if state != "ended"
        ))
        for did in priority:
            if len(probed) >= WEB_LOCK_PROBE_LIMIT // 2:
                break
            if states.get(did) != "ended":
                probe(did)

        try:
            if self.entries is None:
                self.entries = os.scandir(directory)
            # Bound directory entries visited as well as native lock probes.
            for _ in range(WEB_LOCK_PROBE_LIMIT * 2):
                if len(probed) >= WEB_LOCK_PROBE_LIMIT:
                    break
                entry = next(self.entries, None)
                if entry is None:
                    self.close()
                    break
                did = entry.name.removesuffix(".lock")
                if did != entry.name and _DELEGATION_ID_RE.fullmatch(did):
                    if did not in states and did not in probed:
                        probe(did)
        except OSError:
            self.close()

        # Eviction order: released ("ended") history goes first and, inside
        # each group, the earliest-inserted entry first. Probing an existing
        # lock pops and reinserts it, so still-observed live/unknown
        # (non-ended) locks move to the back and are the last to be dropped.
        capacity = WEB_LOCK_PROBE_LIMIT * 4
        if len(states) > capacity:
            evict = sorted(states, key=lambda did: states[did] != "ended")
            for did in evict[:len(states) - capacity]:
                del states[did]
        return states


def _backfill_reports(
    root: Path,
    db_path: Path,
    rows: list[dict],
    reviews_by_id: dict[str, review.ReviewRecord],
) -> None:
    """Per-delegation lookup for rows whose report fell outside the newest
    ``WEB_SECTION_LIMIT`` completions (the windowed read is global, so an
    older delegation would otherwise read "No report yet."). Bounded: only
    rows without a report, at most ``WEB_SECTION_LIMIT`` of them, each one
    ``events_referencing`` read. Best effort; any error leaves the row as is."""
    missing = [row for row in rows if row.get("report") is None][:WEB_SECTION_LIMIT]
    if not missing:
        return
    sync = None
    try:
        sync = _open_readonly_at(root, db_path)
        for row in missing:
            events = sync.events_referencing(
                f"delegation:{row['id']}", event_type="task_completed", limit=WEB_SECTION_LIMIT
            )
            if not events:
                continue
            found = _reports_by_delegation(list(reversed(events))).get(row["id"], [])
            if not found:
                continue
            fixed = _delegation_rows({row["id"]: row["state"]}, {row["id"]: found})[0]
            row.update(task=fixed["task"], report=fixed["report"],
                       report_count=fixed["report_count"],
                       outcome=fixed["outcome"])
            event_id = (fixed["report"] or {}).get("event_id")
            if isinstance(event_id, int):
                record = _latest_review_for(sync, event_id)
                if record is not None:
                    reviews_by_id.setdefault(row["id"], record)
    except (DatabaseError, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        return
    finally:
        if sync is not None:
            sync.close()


def _web_delegations(
    db_path: Path,
    reports_by_id: dict[str, list[dict]],
    discovery: _WebLockDiscovery | None,
) -> list[dict]:
    tracker = discovery if discovery is not None else _WebLockDiscovery()
    try:
        states = tracker.refresh(db_path.parent / "delegations", reports_by_id)
        return _rank_delegations(
            _delegation_rows(states, reports_by_id), WEB_SECTION_LIMIT
        )
    finally:
        if discovery is None:
            tracker.close()


# ---------------------------------------------------------------------------
# Snapshot (pure reads; per-project errors never abort the aggregation)
# ---------------------------------------------------------------------------


def _classify_db_error(exc: Exception) -> str:
    text = str(exc).lower()
    if "does not exist" in text:
        return "missing"
    if any(word in text for word in (
        "unable to open", "locked", "busy", "readonly", "read-only",
        "recovery", "permission", "access",
    )):
        return "busy"
    return "error"


def _empty_project(root: Path, db_path: Path | None, status: str, error: str) -> dict:
    return {
        "root": str(root),
        "roots": [str(root)],
        "database": str(db_path) if db_path is not None else None,
        "db_status": status,
        "error": _safe_text(error),
        "revision": None,
        "sessions": [],
        "delegations": [],
        "activity": [],
    }


def _session_entry(
    row: dict, worktree_keys: list[str], known_worktrees: dict[str, str], cutoff: str
) -> dict:
    started = _safe_text(row["started_at"])
    ended = _safe_text(row["ended_at"])
    stamps = [
        stamp for stamp in (started, row["last_event_at"], row["last_edit_at"])
        if stamp
    ]
    # D11: UTC ISO-8601 Z strings compare chronologically.
    last_activity = max(stamps) if stamps else None
    if ended:
        state = "ended"
    elif last_activity is not None and last_activity < cutoff:
        state = "stale_candidate"
    else:
        state = "active_unconfirmed"
    touched: list[str] = []
    for key in worktree_keys:
        # C8: a worktree key is an opaque normcased path, not a display path.
        display = known_worktrees.get(key, "unknown worktree")
        if display not in touched:
            touched.append(display)
    return {
        "session_id": _safe_text(row["session_id"]),
        "agent_label": _safe_text(row["agent"]),
        # C3: the stored provider is a hostname (or "anthropic"), not a
        # configured provider name. Shown as recorded, never mapped.
        "provider_host": _safe_text(row["provider"]),
        "model": _safe_text(row["model"]),
        "cursor": row["cursor"],
        "notified": row["notified"],
        "started_at": started,
        "ended_at": ended,
        "state": state,
        "last_activity": last_activity,
        "unseen": row["unseen"],
        "edit_count": row["edit_count"],
        "worktrees_touched": touched,
    }


_MISSING_DB_ERROR = (
    "database not found; run 'agent-sync init' in this project "
    "(the hub never creates it)"
)
_BUSY_SUFFIX = (
    "; retry, or run a normal agent-sync command first "
    "(WAL recovery needs a writable open; the hub never falls back to one)"
)


def _schema_status(sync: AgentSync, entry: dict) -> bool:
    """Report an older/newer schema without touching it (D3). True when the
    schema matches and the regular reads may run. Shared by the terminal
    snapshot and the web overview so the messages never drift."""
    version = sync.schema_version()
    if version < SCHEMA_VERSION:
        entry["db_status"] = "needs_migration"
        entry["error"] = (
            f"database schema version {version} is older than "
            f"{SCHEMA_VERSION}; run a normal agent-sync command "
            "(e.g. 'agent-sync status') to migrate — the hub never migrates"
        )
        return False
    if version > SCHEMA_VERSION:
        entry["db_status"] = "newer"
        entry["error"] = (
            f"database schema version {version} is newer than the "
            f"supported version {SCHEMA_VERSION}; unsupported, "
            "never modified (D3)"
        )
        return False
    return True


def _apply_db_error(entry: dict, exc: Exception) -> None:
    entry["db_status"] = _classify_db_error(exc)
    message = _safe_text(str(exc))
    if entry["db_status"] == "busy":
        message += _BUSY_SUFFIX
    entry["error"] = message


def _known_roots(roots: list[Path], db_path: Path) -> dict[str, str]:
    """Opaque worktree key -> display path, including the main worktree root
    named by the database location (C8)."""
    known = {_root_key(r): str(r) for r in roots}
    if (
        db_path.parent.name == "runtime"
        and db_path.parent.parent.name == ".agent-sync"
    ):
        main_root = db_path.parent.parent.parent
        known.setdefault(_root_key(main_root), str(main_root))
    return known


def _attach_reviews(delegations: list[dict], reviews_by_id: dict) -> None:
    for delegation in delegations:
        record = reviews_by_id.get(delegation["id"])
        if record:
            report = delegation["report"]
            delegation["review"] = {
                "event_id": record.event.event_id,
                "completion_event_id": record.completion_event_id,
                "base": record.base,
                "target": record.target,
                "outcome": record.outcome,
                "matches_latest_report": bool(
                    report and report["event_id"] == record.completion_event_id
                ),
            }


def _project_snapshot(
    root: Path,
    roots: list[Path],
    db_path: Path,
    activity_limit: int,
    cutoff: str,
) -> dict:
    entry = _empty_project(root, db_path, "ok", "")
    entry["roots"] = [str(r) for r in roots]
    entry["error"] = None
    reports_by_id: dict[str, list[dict]] = {}
    reviews_by_id: dict[str, review.ReviewRecord] = {}
    if not db_path.is_file():
        entry["db_status"] = "missing"
        entry["error"] = _MISSING_DB_ERROR
    else:
        sync = None
        try:
            sync = AgentSync.open_readonly(root)
            if _schema_status(sync, entry):
                entry["revision"] = sync.revision()
                known = _known_roots(roots, db_path)
                worktrees = sync.session_worktrees()
                entry["sessions"] = [
                    _session_entry(
                        row, worktrees.get(row["session_id"], []), known, cutoff
                    )
                    for row in sync.session_overview()
                ]
                reports_by_id = _reports_by_delegation(
                    sync.events_of_type("task_completed")
                )
                reviews_by_id = {record.delegation: record for record in review.list_reviews(sync)}
                entry["activity"] = [
                    _sanitize_event(event.to_json())
                    for event in sync.latest_events(activity_limit)
                ]
        except (DatabaseError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            _apply_db_error(entry, exc)
        finally:
            if sync is not None:
                sync.close()
    # Lock files are independent of the database; probe them either way.
    entry["delegations"] = _delegations(db_path, reports_by_id)
    _attach_reviews(entry["delegations"], reviews_by_id)
    return entry


def _stale_cutoff(now: datetime) -> str:
    return (
        (now - timedelta(seconds=STALE_AFTER_SECONDS))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _group_roots(roots: list[Path]):
    """Deduplicate roots by normcased database path (C11), preserving order.

    Returns ``(ordered, groups, override)``: ``ordered`` is a list of
    ``("group", key)`` / ``("entry", error_project)`` pairs, ``groups`` maps
    each key to ``{"root", "roots", "database"}``. Shared unchanged by the
    terminal snapshot, the web overview and the web project index.
    """
    override = bool(os.environ.get("AGENT_SYNC_DB"))
    groups: dict[str, dict] = {}
    ordered: list[tuple[str, object]] = []
    seen_roots: set[str] = set()
    for root in roots:
        root = Path(root)
        if _root_key(root) in seen_roots:
            continue
        seen_roots.add(_root_key(root))
        try:
            override_path = os.environ.get("AGENT_SYNC_DB")
            if override_path:
                _validate_root_string(override_path)
            db_path = database_path(root)
        except AgentSyncError as exc:
            ordered.append((
                "entry", _empty_project(root, None, "error", str(exc))
            ))
            continue
        key = os.path.normcase(str(db_path))
        if key in groups:
            groups[key]["roots"].append(root)
            continue
        groups[key] = {"root": root, "roots": [root], "database": db_path}
        ordered.append(("group", key))
    return ordered, groups, override


def snapshot(
    roots: list[Path],
    *,
    activity_limit: int = ACTIVITY_LIMIT,
    now: datetime | None = None,
) -> dict:
    """One JSON-able document: every project's sessions, delegation reports
    and recent activity. Roots that resolve to the same database (linked
    worktrees, ``AGENT_SYNC_DB``) are shown once, listing all their roots
    (C11). Pure reads; per-project errors are data, not exceptions."""
    if now is None:
        now = datetime.now(timezone.utc)
    cutoff = _stale_cutoff(now)
    ordered, groups, override = _group_roots(roots)
    projects = []
    for kind, item in ordered:
        if kind == "entry":
            projects.append(item)
        else:
            group = groups[item]
            projects.append(_project_snapshot(
                group["root"], group["roots"], group["database"],
                activity_limit, cutoff,
            ))
    return {
        "schema_version": 1,
        "generated_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "activity_limit": activity_limit,
        "stale_after_seconds": STALE_AFTER_SECONDS,
        "db_override": override,
        "projects": projects,
    }


# ---------------------------------------------------------------------------
# Web hub backend (TASK-011A; PLAN-003 W1/W2). Pure reads, bounded rows.
# The terminal snapshot above keeps its exact legacy shape; these functions
# build the fixed browser contract on the same row builders and labels.
# ---------------------------------------------------------------------------


def _project_key(root: Path, db_path: Path | None) -> str:
    """Opaque, stable project id: sha256 of the normcased database path
    (PLAN-003 4.2). A root whose database path cannot be computed keys on
    the root itself, so even an errored project row has a usable id."""
    basis = os.path.normcase(str(db_path if db_path is not None else root))
    return hashlib.sha256(os.fsencode(basis)).hexdigest()[:16]


# Reserved key in the server-owned web cache for the resolved project
# groups. Event-row cache keys are normcased absolute database paths and
# lock caches use ("locks", path) tuples, so neither can collide with it.
_RESOLUTION_CACHE_KEY = "resolution"


def _resolved_groups(roots: list[Path], cache: dict | None):
    """``_group_roots`` with a per-server resolution cache (TASK-011D).

    Refresh policy: recompute when the ordered, normcased root set or the
    ``AGENT_SYNC_DB`` override changes; otherwise reuse for the server's
    lifetime. Only the root->database resolution (which runs ``git
    rev-parse`` subprocesses) is cached — database existence, sessions,
    locks and events are still re-read every poll. A git worktree layout
    change while the server runs is picked up on restart.
    """
    key = (
        tuple(_root_key(Path(r)) for r in roots),
        os.environ.get("AGENT_SYNC_DB"),
    )
    if cache is not None:
        hit = cache.get(_RESOLUTION_CACHE_KEY)
        if hit is not None and hit[0] == key:
            return hit[1]
    resolved = _group_roots(roots)
    if cache is not None:
        cache[_RESOLUTION_CACHE_KEY] = (key, resolved)
    return resolved


def _open_readonly_at(root: Path, db_path: Path) -> AgentSync:
    """Read-only open at an already-resolved database path (TASK-011D).

    Same guarantees as ``AgentSync.open_readonly`` (never creates,
    migrates or writes; ``db.connect_readonly``), but skips re-running
    ``database_path``: the server resolved it once through the cached
    project index, so a poll spawns no git subprocesses.
    """
    root = Path(root).expanduser().resolve()
    return AgentSync(root, db_path, connect_readonly(db_path))


def project_index(roots: list[Path], *, cache: dict | None = None) -> list[dict]:
    """The project groups as ``{id, root, roots, database, ...}`` without
    opening any database. The web server maps ``?project=<id>`` through this
    on every history request, so it never trusts a browser-supplied path.
    ``cache`` (owned by the server) memoizes the root->database resolution;
    pass None to always re-resolve."""
    ordered, groups, _ = _resolved_groups(roots, cache)
    out: list[dict] = []
    for kind, item in ordered:
        if kind == "entry":
            out.append({
                "id": _project_key(Path(item["root"]), None),
                "root": item["root"],
                "roots": item["roots"],
                "database": None,
                "db_status": item["db_status"],
                "error": item["error"],
            })
        else:
            group = groups[item]
            out.append({
                "id": _project_key(group["root"], group["database"]),
                "root": str(group["root"]),
                "roots": [str(r) for r in group["roots"]],
                "database": str(group["database"]),
            })
    return out


def _web_entry(entry: dict, key: str) -> dict:
    """Project an internal snapshot entry onto the fixed browser contract."""
    from . import review_runner

    review_runs = review_runner.recent(entry["root"])
    # Runs saved before titles were recorded fall back to their request's
    # title, whether the request is still open or already resolved.
    titles_by_req = dict(entry.get("review_titles") or {})
    titles_by_req.update({
        req["id"]: req["title"]
        for req in entry.get("pending_reviews", [])
        if isinstance(req.get("id"), int) and isinstance(req.get("title"), str)
    })
    for run in review_runs:
        if not run.get("title") and run.get("request_id") in titles_by_req:
            run["title"] = titles_by_req[run["request_id"]]
    return {
        "id": key,
        "root": entry["root"],
        "roots": entry["roots"],
        "database": entry.get("database"),
        "db_status": entry["db_status"],
        "error": entry["error"],
        "revision": entry["revision"],
        "sessions": entry["sessions"],
        "delegations": entry["delegations"],
        "activity": entry["activity"],
        **({"review_runs": review_runs} if review_runs else {}),
        **({"pending_reviews": entry["pending_reviews"][:WEB_SECTION_LIMIT],
            "pending_review_count": len(entry["pending_reviews"])} if entry.get("pending_reviews") else {}),
    }


def _web_project_snapshot(
    root: Path,
    roots: list[Path],
    db_path: Path,
    cutoff: str,
    cache: dict | None,
) -> dict:
    """One bounded overview entry for the web hub.

    Every section reads at most ``WEB_SECTION_LIMIT`` rows (newest first).
    Event-derived rows (reports, reviews, activity) are reused from ``cache``
    while the revision is unchanged — events are append-only, so the revision
    is a sound cache key. Session rows are always re-read: register/end/
    acknowledge/track_edit change them without any event. Lock probes and the
    staleness cutoff are always fresh for the same reason.

    TASK-053: each web delegation row also carries ``title`` (from the
    ``title:`` reference on ``task_started``), ``milestone`` (the newest
    self-reported ``kind:progress`` message) and ``live_progress``
    (deterministic transcript stats for a running delegation, else None).
    Milestone lookups are bounded per displayed row, like report backfill.
    """
    entry = _empty_project(root, db_path, "ok", "")
    entry["roots"] = [str(r) for r in roots]
    entry["error"] = None
    reports_by_id: dict[str, list[dict]] = {}
    reviews_by_id: dict[str, review.ReviewRecord] = {}
    starts_by_id: dict[str, dict] = {}
    if not db_path.is_file():
        entry["db_status"] = "missing"
        entry["error"] = _MISSING_DB_ERROR
    else:
        sync = None
        try:
            sync = _open_readonly_at(root, db_path)
            if _schema_status(sync, entry):
                revision = sync.revision()
                entry["revision"] = revision
                key = os.path.normcase(str(db_path))
                rows = cache.get(key) if cache is not None else None
                if rows is None or rows["revision"] != revision:
                    rows = {
                        "revision": revision,
                        # Newest N of each kind; bounded keyset reads, never
                        # a full-history fetch (PLAN-003 W2).
                        "reports": sync.events_page(
                            event_type="task_completed", limit=WEB_SECTION_LIMIT
                        ),
                        "starts": sync.events_page(
                            event_type="task_started", limit=WEB_SECTION_LIMIT
                        ),
                        "reviews": sync.events_page(
                            event_type=review.REVIEW_EVENT_TYPE,
                            limit=WEB_SECTION_LIMIT,
                        ),
                        "activity": sync.latest_events(WEB_SECTION_LIMIT),
                        "pending_reviews": review_requests.pending(sync),
                        "review_titles": review_requests.titles(sync),
                    }
                    if cache is not None:
                        cache[key] = rows
                session_rows = sync.sessions_page(limit=WEB_SECTION_LIMIT)
                worktrees = sync.session_worktrees_for(
                    [row["session_id"] for row in session_rows]
                )
                known = _known_roots(roots, db_path)
                entry["sessions"] = [
                    _session_entry(
                        row, worktrees.get(row["session_id"], []), known, cutoff
                    )
                    for row in session_rows
                ]
                # _reports_by_delegation expects oldest first (latest last).
                reports_by_id = _reports_by_delegation(
                    list(reversed(rows["reports"]))
                )
                starts_by_id = _task_starts(rows.get("starts", []))
                # Newest review per delegation wins (rows are newest first).
                for event in rows["reviews"]:
                    record = review._review_from_event(event)
                    if record is not None:
                        reviews_by_id.setdefault(record.delegation, record)
                entry["activity"] = [
                    _sanitize_event(event.to_json()) for event in rows["activity"]
                ]
                entry["pending_reviews"] = rows["pending_reviews"]
                entry["review_titles"] = rows.get("review_titles", {})
        except (DatabaseError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            _apply_db_error(entry, exc)
        finally:
            if sync is not None:
                sync.close()
    # Lock files are independent of the database; probe them either way,
    # within the per-refresh budget and with the server-owned state cache.
    lock_cache = (
        cache.setdefault(("locks", os.path.normcase(str(db_path))), _WebLockDiscovery())
        if cache is not None
        else None
    )
    entry["delegations"] = _web_delegations(db_path, reports_by_id, lock_cache)
    if entry["db_status"] == "ok":
        _backfill_reports(root, db_path, entry["delegations"], reviews_by_id)
    now = datetime.now(timezone.utc)
    for delegation in entry["delegations"]:
        start = starts_by_id.get(delegation["id"])
        delegation["timing"] = _delegation_timing(delegation, start, now)
        # TASK-053 web-row extras. The terminal snapshot keeps its exact
        # legacy shape; these keys exist only on the browser contract.
        delegation["title"] = (start or {}).get("title")
        delegation["milestone"] = None
        delegation["live_progress"] = _delegation_live_progress(delegation, start)
    if entry["db_status"] == "ok":
        _attach_milestones(root, db_path, entry["delegations"])
    _attach_reviews(entry["delegations"], reviews_by_id)
    return entry


_USAGE_LOCK = threading.Lock()
_USAGE_READER: usage.UsageReader | None = None


def _usage_reader() -> usage.UsageReader:
    """One bounded, read-only transcript reader shared by the hub (D31)."""
    global _USAGE_READER
    with _USAGE_LOCK:
        if _USAGE_READER is None:
            _USAGE_READER = usage.UsageReader()
        return _USAGE_READER


def _task_starts(events: list[Event]) -> dict[str, dict]:
    """Delegation ID -> the newest ``task_started`` (TASK-042), with the
    self-reported source label and deterministic task title (TASK-052/053).
    ``events`` are newest first."""
    out: dict[str, dict] = {}
    for event in events:
        data = _sanitize_event(event.to_json())
        did = None
        source = None
        session = None
        title = None
        for ref in data["references"]:
            if did is None and ref.startswith("delegation:"):
                did = ref[len("delegation:"):]
            elif source is None and ref.startswith("source:"):
                source = _line(ref[len("source:"):], 80) or None
            elif session is None and ref.startswith("claude-session:"):
                candidate = ref[len("claude-session:"):]
                if _CLAUDE_SESSION_RE.fullmatch(candidate):
                    session = candidate
            elif title is None and ref.startswith("title:"):
                title = _line(ref[len("title:"):], 80) or None
        if did and _DELEGATION_ID_RE.fullmatch(did) and did not in out:
            out[did] = {
                "started_at": data["timestamp"],
                "source": source,
                "claude_session": session,
                "title": title,
            }
    return out


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _delegation_usage(report: dict | None, session_id: str | None = None) -> dict | None:
    """Approximate token totals for a delegation's Claude session, read from
    its local transcript. The session is the launch-time ID recorded on
    ``task_started`` (TASK-045), else the session that filed *report*. None
    (not zero) when there is no session link or no transcript."""
    author = (report or {}).get("author") or {}
    if not session_id:
        session_id = author.get("session_id")
    if not session_id:
        return None
    try:
        result = _usage_reader().read(session_id, provider=author.get("provider"))
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if result is None:
        return None
    out = {key: result[key] for key in usage.TOKEN_KEYS}
    out["messages"] = result["messages"]
    out["partial"] = bool(result.get("partial", False))
    return out


def _delegation_timing(row: dict, start: dict | None, now: datetime) -> dict | None:
    """Start, source, elapsed time and approximate usage for one delegation.
    Elapsed time runs to the report, or to *now* while the run is unreported.
    Without a recorded start there is nothing honest to show: None."""
    started = _parse_timestamp((start or {}).get("started_at"))
    if started is None:
        return None
    report = row.get("report")
    ended_at = (report or {}).get("timestamp")
    ended = _parse_timestamp(ended_at) if ended_at else None
    end = ended if ended is not None else now
    return {
        "started_at": start["started_at"],
        "source": start.get("source"),
        "ended_at": ended_at if ended is not None else None,
        "elapsed_seconds": max(0, int((end - started).total_seconds())),
        "running": report is None,
        "usage": _delegation_usage(report, start.get("claude_session")),
        # The browser never sees the session ID; it asks /api/transcript by
        # delegation ID. This only says whether a transcript can be linked.
        "live_link": bool(
            start.get("claude_session") or ((report or {}).get("author") or {}).get("session_id")
        ),
    }


def _delegation_milestone(sync: AgentSync, delegation_id: str) -> dict | None:
    """The newest self-reported milestone for one delegation (TASK-053):
    the latest ``message_sent`` event referencing ``delegation:<id>`` with
    ``kind:progress`` in its references (TASK-052's ``agent-sync progress``).
    One bounded reference lookup; a milestone is a claim, not proof. None
    when no such event exists."""
    events = sync.events_referencing(
        f"delegation:{delegation_id}",
        event_type="message_sent",
        limit=WEB_SECTION_LIMIT,
    )
    for event in events:  # newest first
        data = _sanitize_event(event.to_json())
        refs = data["references"]
        if "kind:progress" not in refs:
            continue
        phase = None
        for ref in refs:
            if ref.startswith("phase:"):
                phase = _line(ref[len("phase:"):], 40) or None
                break
        return {
            "summary": _line(data["summary"], 500),
            "phase": phase,
            "timestamp": data["timestamp"],
            "event_id": data.get("event_id"),
        }
    return None


def _attach_milestones(root: Path, db_path: Path, rows: list[dict]) -> None:
    """Per-delegation milestone lookup for the displayed web rows (bounded
    by the section limit, one page-sized reference read each). Best effort:
    any error leaves the remaining milestones as None."""
    if not rows:
        return
    sync = None
    try:
        sync = _open_readonly_at(root, db_path)
        for row in rows:
            row["milestone"] = _delegation_milestone(sync, row["id"])
    except (DatabaseError, sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        return
    finally:
        if sync is not None:
            sync.close()


def _delegation_live_progress(row: dict, start: dict | None) -> dict | None:
    """Deterministic transcript progress for a running delegation (TASK-053).

    Only an unreported delegation whose lock is held counts as running; the
    transcript is the launch-time Claude session (D33), resolved read-only
    through the shared usage reader. None when the run is not live, there is
    no session link or no transcript — progress is never fabricated."""
    if row.get("report") is not None or row.get("state") != "started_lock_held":
        return None
    session = (start or {}).get("claude_session")
    if not session:
        return None
    try:
        path = _usage_reader().locate(session)
    except (OSError, ValueError, TypeError):
        return None
    if path is None:
        return None
    return live.read_live_progress(path)


def delegation_messages(project: dict, delegation_id: str, *, limit: int = live.MAX_MESSAGES) -> dict:
    """Newest transcript messages for one delegation (``/api/transcript``).

    ``project`` is an entry from ``project_index``. The Claude session comes
    from the launch-time ID on ``task_started`` (TASK-045), else the author of
    the latest completion report. Returns ``{"available": bool, "reason":
    str|None, "messages": [...], ...}``; a missing link or transcript is a
    reason, never an empty success. Raises DatabaseError / ValidationError
    like ``history_page``."""
    if not isinstance(delegation_id, str) or not _DELEGATION_ID_RE.fullmatch(delegation_id):
        raise ValidationError("delegation", "must be a 12-character delegation ID")
    database = project.get("database")
    if database is None:
        raise DatabaseError(project.get("error") or "project database is unavailable")
    db_path = Path(database)
    if not db_path.is_file():
        raise DatabaseError(_MISSING_DB_ERROR)
    session_id = None
    provider = None
    with _open_readonly_at(Path(project["root"]), db_path) as sync:
        ref = f"delegation:{delegation_id}"
        starts = sync.events_referencing(ref, event_type="task_started", limit=WEB_SECTION_LIMIT)
        found = _task_starts(starts).get(delegation_id)
        if found:
            session_id = found.get("claude_session")
        if session_id is None:
            reports = sync.events_referencing(ref, event_type="task_completed", limit=WEB_SECTION_LIMIT)
            grouped = _reports_by_delegation(list(reversed(reports))).get(delegation_id, [])
            if grouped:
                author = grouped[-1].get("author") or {}
                session_id = author.get("session_id")
                provider = author.get("provider")
    if not session_id:
        return {
            "available": False,
            "reason": "No session is linked to this delegation. Runs started before "
                      "TASK-045 are linked only after they report.",
            "messages": [],
        }
    tail = live.read_tail(_usage_reader(), session_id, provider, limit=limit)
    if tail is None:
        return {
            "available": False,
            "reason": "No transcript found for the linked session (yet).",
            "messages": [],
        }
    return {"available": True, "reason": None, **tail}


def web_overview(
    roots: list[Path],
    *,
    now: datetime | None = None,
    cache: dict | None = None,
) -> dict:
    """The bounded ``/api/overview`` document: ``{"projects": [...]}`` with
    the fixed contract keys per project. Same dedupe, error isolation and
    honest labels as ``snapshot``; every section capped at
    ``WEB_SECTION_LIMIT`` rows. ``cache`` (owned by the server) lets idle
    polls reuse event-derived rows, the resolved project groups and final
    delegation lock states; pass None to always re-read/re-resolve."""
    if now is None:
        now = datetime.now(timezone.utc)
    cutoff = _stale_cutoff(now)
    ordered, groups, override = _resolved_groups(roots, cache)
    projects = []
    for kind, item in ordered:
        if kind == "entry":
            entry = item
            key = _project_key(Path(entry["root"]), None)
        else:
            group = groups[item]
            entry = _web_project_snapshot(
                group["root"], group["roots"], group["database"], cutoff, cache
            )
            key = _project_key(group["root"], group["database"])
        projects.append(_web_entry(entry, key))
    return {
        "projects": projects,
        "generated_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "stale_after_seconds": STALE_AFTER_SECONDS,
        "db_override": override,
    }


def _latest_review_for(sync: AgentSync, completion_event_id: int):
    """The newest review record bound to one report, or None. One bounded,
    parameterized reference lookup per report row (page-sized, not history-
    sized)."""
    events = sync.events_referencing(
        f"completion-event:{completion_event_id}",
        event_type=review.REVIEW_EVENT_TYPE,
        limit=1,
    )
    for event in events:
        record = review._review_from_event(event)
        if record is not None and record.completion_event_id == completion_event_id:
            return record
    return None


def history_page(
    project: dict,
    kind: str,
    *,
    q: str | None = None,
    before=None,
    limit: int = 25,
    now: datetime | None = None,
) -> dict:
    """One bounded history page for ``/api/history``.

    ``project`` is an entry from ``project_index`` (never a browser-supplied
    path). ``kind`` is tasks | sessions | events; ``before`` is the decoded
    keyset cursor (an event id, or a ``(started_at, session_id)`` pair for
    sessions). Returns ``{"items", "next_before"}``; the server encodes
    ``next_before`` into the opaque cursor. Items are the existing sanitized
    ``Event.to_json()`` dicts (tasks filtered to task_completed server-side,
    each with an optional ``review`` object) or session rows carrying the
    contract keys plus the honest hub state labels. Raises DatabaseError when
    the database is unavailable (reported, never created or migrated) and
    ValidationError for malformed parameters.
    """
    if kind not in HISTORY_KINDS:
        raise ValidationError("kind", "must be one of: " + ", ".join(HISTORY_KINDS))
    if now is None:
        now = datetime.now(timezone.utc)
    database = project.get("database")
    if database is None:
        raise DatabaseError(
            project.get("error") or "project database is unavailable"
        )
    db_path = Path(database)
    if not db_path.is_file():
        raise DatabaseError(_MISSING_DB_ERROR)
    root = Path(project["root"])
    roots = [Path(r) for r in project["roots"]]
    items: list[dict] = []
    next_before = None
    # The index already resolved this path; opening at it directly keeps
    # history requests free of git subprocesses (TASK-011D).
    with _open_readonly_at(root, db_path) as sync:
        version = sync.schema_version()
        if version != SCHEMA_VERSION:
            entry: dict = {}
            _schema_status(sync, entry)
            raise DatabaseError(entry["error"])
        if kind == "sessions":
            rows = sync.sessions_page(
                before=tuple(before) if before is not None else None,
                limit=limit,
                search=q,
            )
            worktrees = sync.session_worktrees_for(
                [row["session_id"] for row in rows]
            )
            known = _known_roots(roots, db_path)
            cutoff = _stale_cutoff(now)
            for row in rows:
                session = _session_entry(
                    row, worktrees.get(row["session_id"], []), known, cutoff
                )
                # The fixed contract names the raw columns; the hub labels
                # (agent_label/provider_host, state, ...) travel alongside.
                session["agent"] = _safe_text(row["agent"])
                session["provider"] = _safe_text(row["provider"])
                items.append(session)
            if len(rows) == limit:
                next_before = [rows[-1]["started_at"], rows[-1]["session_id"]]
        else:
            events = sync.events_page(
                before=before,
                limit=limit,
                event_type="task_completed" if kind == "tasks" else None,
                search=q,
            )
            items = [_sanitize_event(event.to_json()) for event in events]
            if kind == "tasks":
                for item in items:
                    record = _latest_review_for(sync, item["event_id"])
                    if record is not None:
                        item["review"] = {
                            "event_id": record.event.event_id,
                            "completion_event_id": record.completion_event_id,
                            "base": record.base,
                            "target": record.target,
                            "outcome": record.outcome,
                        }
            if len(events) == limit:
                next_before = events[-1].event_id
    return {"items": items, "next_before": next_before}


# ---------------------------------------------------------------------------
# Text rendering (pure formatting; every dynamic value is terminal-safe)
# ---------------------------------------------------------------------------


def _author_label(author: dict) -> str:
    if author.get("kind") == "agent":
        who = author.get("model") or author.get("session_id") or "?"
        return f"agent:{_line(who, 60)}"
    return _line(author.get("kind") or "unknown", 60)


def _verification_label(report: dict) -> str:
    verification = report.get("verification")
    if verification is None:
        return "none reported (a report is a claim, not proof)"
    status = verification.get("status")
    label = {
        "unverified": "unverified (self-reported)",
        "partially_verified": "partially verified (self-reported)",
        "verified": "verified (self-reported claim)",
        "failed": "FAILED (self-reported)",
    }.get(status, _line(status, 60))
    counts = []
    if verification.get("tests_passed") is not None:
        counts.append(f"{verification['tests_passed']} passed")
    if verification.get("tests_failed") is not None:
        counts.append(f"{verification['tests_failed']} failed")
    if counts:
        label += "; tests: " + ", ".join(counts)
    not_run = verification.get("tests_not_run") or []
    if not_run:
        label += "; not run: " + ", ".join(_line(t, 60) for t in not_run[:5])
    return label


def render_text(document: dict) -> str:
    """The terminal view of a snapshot. No ANSI, no screen clearing: every
    dynamic value passes through ``_line`` (C5)."""
    projects = document["projects"]
    lines = [
        f"AgentSync hub — {document['generated_at']} — "
        f"{len(projects)} project(s)"
    ]
    if document.get("db_override"):
        lines.append(
            "AGENT_SYNC_DB override in effect: every root maps to one database"
        )
    for project in projects:
        lines.append("")
        head = f"Project: {_line(project['root'], 300)}"
        extra = [r for r in project["roots"] if r != project["root"]]
        if extra:
            head += "  (also: " + ", ".join(_line(r, 200) for r in extra) + ")"
        lines.append(head)
        lines.append(f"  database: {_line(project['database'], 300)}")
        if project["db_status"] != "ok":
            lines.append(
                f"  status: {project['db_status']} — {_line(project['error'], 300)}"
            )
        else:
            lines.append(f"  revision: {project['revision']}")
        sessions = project["sessions"]
        if sessions:
            lines.append(f"  Sessions ({len(sessions)}):")
            for session in sessions:
                head = (
                    f"    {_line(session['session_id'], 60)} "
                    f"agent={_line(session['agent_label'], 60)}"
                )
                if session["model"]:
                    head += f" model={_line(session['model'], 60)}"
                if session["provider_host"]:
                    head += f" provider={_line(session['provider_host'], 60)}"
                lines.append(head)
                lines.append(
                    f"      {SESSION_STATE_LABELS[session['state']]}  "
                    f"cursor={session['cursor']} notified={session['notified']} "
                    f"unseen={session['unseen']} edits={session['edit_count']}"
                )
                detail = (
                    f"      started={session['started_at']} "
                    f"last activity={session['last_activity'] or 'unknown'}"
                )
                if session["ended_at"]:
                    detail += f" ended={session['ended_at']}"
                lines.append(detail)
                if session["worktrees_touched"]:
                    lines.append(
                        "      worktrees touched: "
                        + ", ".join(
                            _line(w, 200) for w in session["worktrees_touched"]
                        )
                    )
        elif project["db_status"] == "ok":
            lines.append("  Sessions: none")
        delegations = project["delegations"]
        if delegations:
            lines.append(f"  Delegations ({len(delegations)}):")
            for delegation in delegations:
                lines.append(
                    f"    {delegation['id']} "
                    f"{DELEGATION_STATE_LABELS[delegation['state']]}"
                )
                report = delegation["report"]
                if report is not None:
                    task = _line(delegation["task"], 200) or "?"
                    lines.append(
                        f"      task: {task}  reported (event "
                        f"{report['event_id']}, by {_author_label(report['author'])}): "
                        f"{_line(report['summary'], 200)}"
                    )
                    if delegation.get("outcome") == "blocked":
                        lines.append(
                            "      outcome: blocked (the run could not "
                            "complete its task)"
                        )
                    handoff = _handoff_reference(report)
                    if handoff:
                        lines.append(f"      handoff: {_line(handoff, 300)}")
                    lines.append(
                        f"      verification: {_verification_label(report)}"
                    )
                    if delegation["report_count"] > 1:
                        lines.append(
                            f"      ({delegation['report_count']} reports; "
                            "latest shown)"
                        )
                else:
                    lines.append("      task: ? (no report yet)")
                recorded = delegation.get("review")
                if recorded:
                    status = " (earlier report)" if not recorded["matches_latest_report"] else ""
                    lines.append(
                        f"      review: {recorded['outcome']} at {recorded['target'][:12]}"
                        f" (event {recorded['event_id']}){status}"
                    )
        activity = project["activity"]
        if activity:
            lines.append(
                f"  Activity (latest {len(activity)}, newest first):"
            )
            for event in activity:
                lines.append(
                    f"    [{event['event_id']}] {event['timestamp']} "
                    f"{event['type']} (by {_author_label(event['author'])}): "
                    f"{_line(event['summary'], 200)}"
                )
        elif project["db_status"] == "ok":
            lines.append("  Activity: none")
    lines.append("")
    lines.append(
        "Read-only view: no scans, no writes, no launches. 'active' means no "
        "end recorded, not proven running; 'stale?' means no activity for "
        f"{STALE_AFTER_SECONDS // 3600}h."
    )
    return "\n".join(lines)
