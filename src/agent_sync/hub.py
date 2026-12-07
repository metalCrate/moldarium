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
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import locks
from .core import AgentSync
from .db import SCHEMA_VERSION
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

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DELEGATION_ID_RE = re.compile(r"[0-9a-f]{12}")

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


def _delegations(db_path: Path, reports_by_id: dict[str, list[dict]]) -> list[dict]:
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
    out = []
    for did in sorted(set(states) | set(reports_by_id)):
        reports = reports_by_id.get(did, [])
        report = reports[-1] if reports else None  # latest report
        task = None
        if report is not None:
            for ref in report["references"]:
                if not ref.startswith("delegation:"):
                    task = ref
                    break
        out.append({
            "id": did,
            "state": states.get(did, "unknown"),
            "task": task,
            "report": report,
            "report_count": len(reports),
        })
    return out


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
    if not db_path.is_file():
        entry["db_status"] = "missing"
        entry["error"] = (
            "database not found; run 'agent-sync init' in this project "
            "(the hub never creates it)"
        )
    else:
        sync = None
        try:
            sync = AgentSync.open_readonly(root)
            version = sync.schema_version()
            if version < SCHEMA_VERSION:
                entry["db_status"] = "needs_migration"
                entry["error"] = (
                    f"database schema version {version} is older than "
                    f"{SCHEMA_VERSION}; run a normal agent-sync command "
                    "(e.g. 'agent-sync status') to migrate — the hub never "
                    "migrates"
                )
            elif version > SCHEMA_VERSION:
                entry["db_status"] = "newer"
                entry["error"] = (
                    f"database schema version {version} is newer than the "
                    f"supported version {SCHEMA_VERSION}; unsupported, "
                    "never modified (D3)"
                )
            else:
                entry["revision"] = sync.revision()
                known = {_root_key(r): str(r) for r in roots}
                # The database location names the main worktree root.
                if (
                    db_path.parent.name == "runtime"
                    and db_path.parent.parent.name == ".agent-sync"
                ):
                    main_root = db_path.parent.parent.parent
                    known.setdefault(_root_key(main_root), str(main_root))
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
                entry["activity"] = [
                    _sanitize_event(event.to_json())
                    for event in sync.latest_events(activity_limit)
                ]
        except (DatabaseError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            entry["db_status"] = _classify_db_error(exc)
            message = _safe_text(str(exc))
            if entry["db_status"] == "busy":
                message += (
                    "; retry, or run a normal agent-sync command first "
                    "(WAL recovery needs a writable open; the hub never "
                    "falls back to one)"
                )
            entry["error"] = message
        finally:
            if sync is not None:
                sync.close()
    # Lock files are independent of the database; probe them either way.
    entry["delegations"] = _delegations(db_path, reports_by_id)
    return entry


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
    cutoff = (
        (now - timedelta(seconds=STALE_AFTER_SECONDS))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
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
