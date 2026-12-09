"""Read-only offline metrics over AgentSync events and sessions (TASK-031).

The module answers "what happened?" from the append-only log. It issues only
``SELECT`` statements, never migrates or writes, and makes no network or LLM
calls. It reports only what the data records:

* a session without ``ended_at`` is labelled ``active`` and is **not** proof
  that a process is still running;
* a delegation without a completion report is ``unknown`` unless the caller
  supplies an observed lock state or a recorded wait timeout;
* a missing, malformed or negative timestamp yields ``unknown`` rather than an
  estimate, so no duration is fabricated;
* token and cost data are not stored by AgentSync. By default no token figure
  is claimed. When the caller opts in with ``usage_reader``, approximate token
  totals are summed from local Claude Code transcripts (read-only, bounded,
  never estimated); cost is still never reported, and a session with no
  transcript reports none, not zero.

The output is a plain JSON-able dict and is deterministic for a fixed database
and fixed caller-supplied arguments: it contains no "generated at" clock value
and every mapping is sorted.

``compute_metrics`` accepts an :class:`~agent_sync.core.AgentSync` instance, a
``sqlite3.Connection`` (for example from ``db.connect_readonly``) or a path to
an existing database. A path is opened with ``connect_readonly`` and closed
again; a caller-owned connection is never closed or modified.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .completion import BLOCKED_REFERENCE
from .core import AgentSync
from .db import SCHEMA_VERSION, connect_readonly
from .errors import DatabaseError, ValidationError
from .locks import try_lock
from .models import VERIFICATION_STATUSES
from .usage import TOKEN_KEYS

METRICS_SCHEMA_VERSION = 1
OUTCOMES = ("reported", "blocked", "ended", "timeout", "unknown")
LOCK_STATES = ("running", "ended", "not_started", "unknown")
SESSION_STATES = ("ended", "active", "missing")

_DELEGATION_RE = re.compile(r"[0-9a-f]{12}")
_DELEGATION_PREFIX = "delegation:"
_HANDOFF_PREFIX = "handoff:"

LIMITATIONS = (
    "Token and cost data are not stored by AgentSync and are not reported.",
    "A session without ended_at is labelled active, not proven running.",
    "A delegation without a completion report is unknown unless the caller "
    "supplies lock_states or timeouts; wait timeouts are not persisted.",
    "Missing, malformed or negative timestamps yield unknown durations; "
    "nothing is estimated.",
    "Verification counts are self-reported by events, not independently "
    "checked.",
)


def _limitations(with_usage: bool) -> list[str]:
    """Accurate limitation strings for the no-reader and reader cases.

    Without a reader the default ``LIMITATIONS`` are returned verbatim, so the
    existing output and the no-token-keys test stay unchanged. With a reader
    the token statement is replaced by one that describes the approximate,
    transcript-sourced totals, and the honest gaps are spelled out.
    """
    if not with_usage:
        return list(LIMITATIONS)
    items = list(LIMITATIONS)
    items[0] = (
        "Token totals are approximate and read from local Claude Code "
        "transcripts; AgentSync stores no token or cost data and reports no "
        "cost."
    )
    items.append(
        "Sessions without a local transcript (for example Codex or "
        "Antigravity) report no token usage, not zero."
    )
    items.append(
        "Transcript reads are bounded; a partial result is marked as such and "
        "never estimated."
    )
    return items


def _usage_add(target: dict, label: str, result: Mapping[str, Any]) -> None:
    bucket = target.get(label)
    if bucket is None:
        bucket = {**{key: 0 for key in TOKEN_KEYS}, "messages": 0}
        target[label] = bucket
    for key in TOKEN_KEYS:
        bucket[key] += result[key]
    bucket["messages"] += result["messages"]


def _usage_section(
    session_rows: list[dict],
    session_routes: Mapping[str, tuple[str, str]],
    items: list[dict],
    reader: Any,
) -> dict:
    """Approximate token totals per session, delegation, route and model.

    Only sessions whose reader returns a result contribute; a session with no
    transcript is counted in ``sessions_without_transcript`` and omitted from
    every total (none, not zero). All mappings are sorted for determinism.
    """
    by_session: dict[str, dict] = {}
    by_delegation: dict[str, dict] = {}
    by_route: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    totals = {key: 0 for key in TOKEN_KEYS}
    total_messages = 0
    with_transcript = 0
    without_transcript = 0
    partial_sessions = 0
    usage_by_sid: dict[str, dict] = {}

    for row in session_rows:
        sid = row["session_id"]
        result = reader(sid, provider=row["provider"])
        if result is None:
            without_transcript += 1
            continue
        with_transcript += 1
        if result.get("partial"):
            partial_sessions += 1
        usage_by_sid[sid] = result
        by_session[sid] = {
            **{key: result[key] for key in TOKEN_KEYS},
            "messages": result["messages"],
            "partial": bool(result.get("partial", False)),
        }
        for key in TOKEN_KEYS:
            totals[key] += result[key]
        total_messages += result["messages"]
        rid = session_routes.get(sid, ("unclassified", "unclassified"))[0]
        _usage_add(by_route, rid, result)
        for model, model_result in (result.get("by_model") or {}).items():
            _usage_add(by_model, model, model_result)

    for item in items:
        result = usage_by_sid.get(item["session_id"])
        if result is not None:
            _usage_add(by_delegation, item["delegation"], result)

    return {
        "approximate": True,
        "source": "local Claude Code transcripts",
        "sessions_with_transcript": with_transcript,
        "sessions_without_transcript": without_transcript,
        "partial_sessions": partial_sessions,
        "totals": {**totals, "messages": total_messages},
        "by_session": {k: by_session[k] for k in sorted(by_session)},
        "by_delegation": {k: by_delegation[k] for k in sorted(by_delegation)},
        "by_route": {k: by_route[k] for k in sorted(by_route)},
        "by_model": {k: by_model[k] for k in sorted(by_model)},
    }


def _delegation_id_set(name: str, values: Iterable[str] | None) -> set[str]:
    if values is None:
        return set()
    if isinstance(values, (str, bytes)):
        raise ValidationError(name, "must be an iterable of delegation IDs")
    try:
        items = list(values)
    except TypeError as exc:
        raise ValidationError(
            name, "must be an iterable of delegation IDs"
        ) from exc
    out: set[str] = set()
    for value in items:
        if not isinstance(value, str) or not _DELEGATION_RE.fullmatch(value):
            raise ValidationError(name, f"not a delegation ID: {value!r}")
        out.add(value)
    return out


def _lock_state_map(
    lock_states: Mapping[str, str] | None,
) -> dict[str, str]:
    if lock_states is None:
        return {}
    if not isinstance(lock_states, Mapping):
        raise ValidationError("lock_states", "must be a mapping")
    out: dict[str, str] = {}
    for key, value in lock_states.items():
        if not isinstance(key, str) or not _DELEGATION_RE.fullmatch(key):
            raise ValidationError(
                "lock_states", f"not a delegation ID: {key!r}"
            )
        if value not in LOCK_STATES:
            raise ValidationError(
                "lock_states",
                f"state for {key!r} must be one of: " + ", ".join(LOCK_STATES),
            )
        out[key] = value
    return out


def _query(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    """Rows as dicts, independent of the connection's row factory.

    Index access works for both tuples and ``sqlite3.Row``. A connection whose
    custom row factory yields mappings instead of sequences is not supported.
    """
    cursor = conn.execute(sql, params)
    columns = [desc[0] for desc in cursor.description]
    return [
        {columns[i]: row[i] for i in range(len(columns))}
        for row in cursor.fetchall()
    ]


def _check_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        raise DatabaseError(
            f"database schema version {version} does not match the supported "
            f"version {SCHEMA_VERSION}; metrics were not computed"
        )


def _json_list(raw: Any) -> list:
    if not isinstance(raw, str) or not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _verification(raw: Any) -> dict | None:
    """A normalized self-reported verification object, or None when absent.

    A present but malformed object becomes ``{"status": "unknown", ...}`` so
    the event is counted as reported with an unknown status, never dropped.
    """
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, dict):
        return {
            "status": "unknown",
            "tests_passed": None,
            "tests_failed": None,
            "tests_not_run": 0,
        }

    def count(name: str) -> int | None:
        number = value.get(name)
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
            return number
        return None

    status = value.get("status")
    if not isinstance(status, str) or status not in VERIFICATION_STATUSES:
        status = "unknown"
    not_run = value.get("tests_not_run")
    return {
        "status": status,
        "tests_passed": count("tests_passed"),
        "tests_failed": count("tests_failed"),
        "tests_not_run": len(not_run) if isinstance(not_run, list) else 0,
    }


def _timestamp(value: Any) -> datetime | None:
    """A timezone-aware UTC datetime, or None for a missing/invalid value."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _seconds_between(start: Any, end: Any) -> int | float | None:
    """Whole seconds between two stored timestamps, or None.

    A negative difference (clock skew) is unknown, never clamped to zero.
    """
    begin, finish = _timestamp(start), _timestamp(end)
    if begin is None or finish is None:
        return None
    seconds = (finish - begin).total_seconds()
    if seconds < 0:
        return None
    return int(seconds) if seconds.is_integer() else round(seconds, 3)


def _duration_stats(values: list[int | float | None]) -> dict:
    observed = [value for value in values if value is not None]
    ordered = sorted(observed)
    total = sum(ordered)
    count = len(ordered)
    median: float | None = None
    if count:
        middle = count // 2
        if count % 2:
            median = ordered[middle]
        else:
            median = (ordered[middle - 1] + ordered[middle]) / 2
    return {
        "observed": count,
        "unknown": len(values) - count,
        "total_seconds": total,
        "min_seconds": ordered[0] if count else None,
        "max_seconds": ordered[-1] if count else None,
        "mean_seconds": round(total / count, 3) if count else None,
        "median_seconds": round(median, 3) if median is not None else None,
    }


def _counts(counter: Counter) -> dict:
    return {key: counter[key] for key in sorted(counter)}


_WINDOW_5H_SECONDS = 5 * 3600
_WINDOW_7D_SECONDS = 7 * 24 * 3600


def _default_routes() -> dict[str, dict]:
    try:
        from . import delegate

        return dict(delegate.load_providers().get("routes") or {})
    except Exception:
        return {}


def _classify_route(
    agent: str | None, model: str | None, routes: Mapping[str, Mapping[str, Any]]
) -> tuple[str, str]:
    """Map ``(agent, model)`` to ``(route_id, tier_label)`` using *routes*."""
    if agent and agent in routes:
        tier = routes[agent].get("tier")
        return agent, f"tier_{tier}" if tier in (1, 2, 3, 4) else "unclassified"
    if model:
        matches = [
            (rid, r) for rid, r in routes.items() if r.get("model") == model
        ]
        if matches:
            avail = [(rid, r) for rid, r in matches if r.get("available", True)]
            chosen_id, chosen = sorted(
                avail or matches,
                key=lambda item: (item[1].get("tier", 99), item[0]),
            )[0]
            tier = chosen.get("tier")
            return (
                chosen_id,
                f"tier_{tier}" if tier in (1, 2, 3, 4) else "unclassified",
            )
    return "unclassified", "unclassified"


def _open_source(source: Any) -> tuple[sqlite3.Connection, sqlite3.Connection | None]:
    if isinstance(source, AgentSync):
        return source._conn, None
    if isinstance(source, sqlite3.Connection):
        return source, None
    if isinstance(source, (str, os.PathLike)):
        conn = connect_readonly(Path(source))
        return conn, conn
    raise TypeError(
        "source must be an AgentSync, sqlite3.Connection or database path"
    )


def compute_metrics(
    source: Any,
    *,
    delegation_ids: Iterable[str] | None = None,
    lock_states: Mapping[str, str] | None = None,
    timeouts: Iterable[str] | None = None,
    routes: Mapping[str, Mapping[str, Any]] | None = None,
    now: str | None = None,
    usage_reader: Any = None,
) -> dict:
    """Compute deterministic, read-only delegation metrics.

    ``source`` is an ``AgentSync`` instance, a ``sqlite3.Connection`` or a path
    to an existing database. ``delegation_ids`` adds delegations that have no
    events (for example, enumerated from lock files). ``lock_states`` maps a
    delegation ID to ``running``, ``ended``, ``not_started`` or ``unknown``;
    only ``ended`` changes an unreported delegation's outcome. ``timeouts``
    lists delegations whose ``wait`` was observed to time out; this is the only
    way a timeout is counted, because waits themselves are not persisted.
    ``routes`` optionally supplies the route catalog (defaulting to
    ``delegate.load_providers()['routes']``), and ``now`` (UTC ISO-8601 string)
    anchors deterministic 5-hour and 7-day rolling task windows.

    ``usage_reader`` is an opt-in callable ``reader(session_id, provider=None)``
    returning approximate token totals (see :class:`agent_sync.usage.UsageReader`)
    or ``None``. When supplied, the report gains a ``usage`` section with totals
    per session, delegation, route and model, labelled approximate and read
    from local transcripts, plus the number of sessions with no transcript.
    When omitted, the output is unchanged and no token figure is claimed.

    Returns a JSON-able dict. Only read-only ``SELECT`` / ``PRAGMA`` statements
    are issued against the database; the optional reader only reads transcripts.
    """
    if usage_reader is not None and not callable(usage_reader):
        raise TypeError("usage_reader must be callable or None")
    requested = _delegation_id_set("delegation_ids", delegation_ids)
    lock_map = _lock_state_map(lock_states)
    timeout_set = _delegation_id_set("timeouts", timeouts)
    timeout_measured = timeouts is not None
    requested |= set(lock_map) | timeout_set
    now_dt: datetime | None = None
    if now is not None:
        now_dt = _timestamp(now)
        if now_dt is None:
            raise ValidationError("now", f"invalid ISO-8601 timestamp: {now!r}")
    route_map = _default_routes() if routes is None else dict(routes)

    conn, owned = _open_source(source)
    try:
        _check_schema(conn)
        return _compute(
            conn, requested, lock_map, timeout_set, timeout_measured,
            route_map, now, now_dt, usage_reader,
        )
    finally:
        if owned is not None:
            owned.close()


def _compute(
    conn: sqlite3.Connection,
    requested: set[str],
    lock_map: dict[str, str],
    timeout_set: set[str],
    timeout_measured: bool,
    route_map: Mapping[str, Mapping[str, Any]],
    now_iso: str | None,
    now_dt: datetime | None,
    usage_reader: Any = None,
) -> dict:
    revision = conn.execute(
        "SELECT COALESCE(MAX(event_id), 0) FROM events"
    ).fetchone()[0]
    session_rows = _query(
        conn,
        "SELECT session_id, agent, provider, model, cursor, started_at, "
        "ended_at FROM sessions ORDER BY started_at, session_id",
    )
    event_rows = _query(
        conn,
        'SELECT event_id, type, timestamp, author_provider, author_model, '
        'author_session_id, "references", changed_files, verification '
        "FROM events ORDER BY event_id",
    )
    sessions = {row["session_id"]: row for row in session_rows}
    session_routes: dict[str, tuple[str, str]] = {}
    session_route_counter: Counter = Counter()
    session_tier_counter: Counter = Counter()
    for row in session_rows:
        rid, tier_label = _classify_route(row["agent"], row["model"], route_map)
        session_routes[row["session_id"]] = (rid, tier_label)
        session_route_counter[rid] += 1
        session_tier_counter[tier_label] += 1

    ended_sessions = [row for row in session_rows if row["ended_at"] is not None]
    session_summary = {
        "total": len(session_rows),
        "ended": len(ended_sessions),
        # Not proof that a process is alive; only that no end was recorded.
        "active": len(session_rows) - len(ended_sessions),
        "by_agent": _counts(Counter(row["agent"] for row in session_rows)),
        "by_provider": _counts(
            Counter(
                row["provider"] if row["provider"] is not None else "unknown"
                for row in session_rows
            )
        ),
        "by_model": _counts(
            Counter(
                row["model"] if row["model"] is not None else "unknown"
                for row in session_rows
            )
        ),
        "by_route": _counts(session_route_counter),
        "by_tier": _counts(session_tier_counter),
        "duration_seconds": _duration_stats(
            [
                _seconds_between(row["started_at"], row["ended_at"])
                for row in ended_sessions
            ]
        ),
        "duration_basis": "started_at_to_ended_at",
    }

    by_type = Counter(row["type"] for row in event_rows)
    verification_status = Counter()
    verification_present = 0
    tests_passed = tests_failed = tests_not_run = 0
    events_with_counts = 0
    for row in event_rows:
        verification = _verification(row["verification"])
        if verification is None:
            continue
        verification_present += 1
        verification_status[verification["status"]] += 1
        counted = False
        if verification["tests_passed"] is not None:
            tests_passed += verification["tests_passed"]
            counted = True
        if verification["tests_failed"] is not None:
            tests_failed += verification["tests_failed"]
            counted = True
        if verification["tests_not_run"]:
            tests_not_run += verification["tests_not_run"]
            counted = True
        if counted:
            events_with_counts += 1
    event_summary = {
        "total": len(event_rows),
        "by_type": _counts(by_type),
        "verification": {
            "present": verification_present,
            "absent": len(event_rows) - verification_present,
            "by_status": {
                **{
                    status: verification_status.get(status, 0)
                    for status in VERIFICATION_STATUSES
                },
                "unknown": verification_status.get("unknown", 0),
            },
            "self_reported_tests": {
                "passed": tests_passed,
                "failed": tests_failed,
                "not_run": tests_not_run,
                "events_with_counts": events_with_counts,
            },
        },
    }

    entries: dict[str, dict] = {}

    def entry(delegation: str) -> dict:
        return entries.setdefault(delegation, {"reports": [], "starts": []})

    for row in event_rows:
        seen: set[str] = set()
        for reference in _json_list(row["references"]):
            if not isinstance(reference, str) or not reference.startswith(
                _DELEGATION_PREFIX
            ):
                continue
            delegation = reference[len(_DELEGATION_PREFIX):]
            if (
                not _DELEGATION_RE.fullmatch(delegation)
                or delegation in seen
            ):
                continue
            seen.add(delegation)
            item = entry(delegation)
            if row["type"] == "task_completed":
                item["reports"].append(row)
            elif row["type"] == "task_started":
                item["starts"].append(row)
    for delegation in sorted(requested):
        entry(delegation)

    items: list[dict] = []
    for delegation in sorted(entries):
        data = entries[delegation]
        reports = sorted(data["reports"], key=lambda row: row["event_id"])
        starts = sorted(data["starts"], key=lambda row: row["event_id"])
        latest = reports[-1] if reports else None
        earliest_start = starts[0] if starts else None

        session_id = latest["author_session_id"] if latest is not None else None
        session_row = sessions.get(session_id) if session_id else None
        if session_id is None or session_row is None:
            session_state = "missing"
        elif session_row["ended_at"] is not None:
            session_state = "ended"
        else:
            session_state = "active"

        duration: int | float | None = None
        duration_basis: str | None = None
        if latest is not None:
            if earliest_start is not None:
                start_timestamp = earliest_start["timestamp"]
                duration_basis = "task_started_to_report"
            elif session_row is not None:
                start_timestamp = session_row["started_at"]
                duration_basis = "session_start_to_report"
            else:
                start_timestamp = None
            duration = _seconds_between(start_timestamp, latest["timestamp"])
            if duration is None:
                duration_basis = None

        verification = (
            _verification(latest["verification"]) if latest is not None else None
        )
        verification_status_value = (
            verification["status"] if verification is not None else None
        )
        handoff = None
        if latest is not None:
            for reference in _json_list(latest["references"]):
                if isinstance(reference, str) and reference.startswith(
                    _HANDOFF_PREFIX
                ):
                    handoff = reference[len(_HANDOFF_PREFIX):] or None
                    break

        lock_state = lock_map.get(delegation)
        if reports:
            outcome = (
                "blocked"
                if BLOCKED_REFERENCE in _json_list(latest["references"])
                else "reported"
            )
        elif delegation in timeout_set:
            outcome = "timeout"
        elif lock_state == "ended":
            outcome = "ended"
        else:
            outcome = "unknown"

        items.append(
            {
                "delegation": delegation,
                "outcome": outcome,
                "report_count": len(reports),
                "latest_report_event_id": (
                    latest["event_id"] if latest is not None else None
                ),
                "latest_report_at": (
                    latest["timestamp"] if latest is not None else None
                ),
                "session_id": session_id,
                "session_state": session_state,
                "lock_state": lock_state,
                "duration_seconds": duration,
                "duration_basis": duration_basis,
                "verification_status": verification_status_value,
                "changed_files_count": (
                    len(_json_list(latest["changed_files"]))
                    if latest is not None
                    else None
                ),
                "handoff": handoff,
            }
        )

    outcome_counts = Counter(item["outcome"] for item in items)
    session_state_counts = Counter(item["session_state"] for item in items)
    delegation_verification = Counter(
        item["verification_status"] or "not_reported" for item in items
    )
    delegations_summary = {
        "discovered": len(items),
        "reported": sum(1 for item in items if item["report_count"]),
        "reports": sum(item["report_count"] for item in items),
        "outcomes": {
            outcome: outcome_counts.get(outcome, 0) for outcome in OUTCOMES
        },
        # True only when the caller supplied observed wait timeouts.
        "timeout_measured": timeout_measured,
        "session_states": {
            state: session_state_counts.get(state, 0)
            for state in SESSION_STATES
        },
        "verification": {
            "by_status": {
                **{
                    status: delegation_verification.get(status, 0)
                    for status in VERIFICATION_STATUSES
                },
                "unknown": delegation_verification.get("unknown", 0),
                "not_reported": delegation_verification.get(
                    "not_reported", 0
                ),
            }
        },
        "duration_seconds": _duration_stats(
            [item["duration_seconds"] for item in items]
        ),
        "items": items,
    }

    completed_by_route: Counter = Counter()
    completed_by_tier: Counter = Counter()
    win_5h_route: Counter = Counter()
    win_5h_tier: Counter = Counter()
    win_5h_provider: Counter = Counter()
    win_7d_route: Counter = Counter()
    win_7d_tier: Counter = Counter()
    win_7d_provider: Counter = Counter()
    win_5h_total = 0
    win_7d_total = 0

    for row in event_rows:
        if row["type"] != "task_completed":
            continue
        sid = row["author_session_id"]
        sess = sessions.get(sid) if sid else None
        if sid and sid in session_routes:
            rid, tier_label = session_routes[sid]
        else:
            rid, tier_label = _classify_route(
                sess["agent"] if sess else None,
                row["author_model"] or (sess["model"] if sess else None),
                route_map,
            )
        prov_label = (
            (route_map[rid]["provider"] if rid in route_map else None)
            or row["author_provider"]
            or (sess["provider"] if sess else None)
            or "unknown"
        )
        completed_by_route[rid] += 1
        completed_by_tier[tier_label] += 1
        if now_dt is not None:
            ev_dt = _timestamp(row["timestamp"])
            if ev_dt is not None:
                age = (now_dt - ev_dt).total_seconds()
                if 0 <= age <= _WINDOW_7D_SECONDS:
                    win_7d_total += 1
                    win_7d_route[rid] += 1
                    win_7d_tier[tier_label] += 1
                    win_7d_provider[prov_label] += 1
                    if age <= _WINDOW_5H_SECONDS:
                        win_5h_total += 1
                        win_5h_route[rid] += 1
                        win_5h_tier[tier_label] += 1
                        win_5h_provider[prov_label] += 1

    routing_summary = {
        "sessions_by_route": _counts(session_route_counter),
        "sessions_by_tier": _counts(session_tier_counter),
        "completed_tasks_by_route": _counts(completed_by_route),
        "completed_tasks_by_tier": _counts(completed_by_tier),
        "window_anchor": now_iso if now_dt is not None else None,
        "rolling_windows": (
            None
            if now_dt is None
            else {
                "last_5h": {
                    "total_completed": win_5h_total,
                    "by_route": _counts(win_5h_route),
                    "by_tier": _counts(win_5h_tier),
                    "by_provider": _counts(win_5h_provider),
                },
                "last_7d": {
                    "total_completed": win_7d_total,
                    "by_route": _counts(win_7d_route),
                    "by_tier": _counts(win_7d_tier),
                    "by_provider": _counts(win_7d_provider),
                },
            }
        ),
    }

    report = {
        "schema_version": METRICS_SCHEMA_VERSION,
        "source": "events+sessions",
        "revision": revision,
        "sessions": session_summary,
        "events": event_summary,
        "delegations": delegations_summary,
        "routing": routing_summary,
        "limitations": _limitations(usage_reader is not None),
    }
    if usage_reader is not None:
        report["usage"] = _usage_section(
            session_rows, session_routes, items, usage_reader
        )
    return report


def read_lock_states(directory: str | os.PathLike) -> dict[str, str]:
    """Read-only states of ``*.lock`` files in a delegations directory.

    Returns ``not_started`` for an empty file, ``ended`` when the probe can
    take the lock (the owner released it), ``running`` when the lock is held,
    and ``unknown`` when the file cannot be read. Files whose stem is not a
    12-hex delegation ID are ignored. Nothing is created or written; the probe
    lock is released when the file is closed.

    The directory is ``<database parent>/delegations`` (the same location as
    ``completion._lock_path``); use ``delegation_lock_directory(sync)`` for an
    ``AgentSync`` instance.
    """
    base = Path(directory)
    if not base.is_dir():
        return {}
    stored: dict[str, str] = {}
    for path in sorted(base.glob("*.lock")):
        delegation = path.stem
        if not _DELEGATION_RE.fullmatch(delegation):
            continue
        try:
            if path.stat().st_size == 0:
                stored[delegation] = "not_started"
                continue
            with open(path, "rb") as handle:
                stored[delegation] = "ended" if try_lock(handle) else "running"
        except OSError:
            stored[delegation] = "unknown"
    return stored


def delegation_lock_directory(sync: AgentSync) -> Path:
    """The delegations lock directory for an opened ``AgentSync`` instance."""
    return Path(sync.db_path).parent / "delegations"