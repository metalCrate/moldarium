"""Offline delegation-outcome eval (TASK-031).

Seeds an isolated project database from fixed fixture rows (fixed timestamps,
so durations are exact), computes ``agent_sync.metrics.compute_metrics`` twice
— once from the ``AgentSync`` instance and once from the database path opened
read-only — and compares both against the corpus expectations.

No network, no LLM, no real delegation. The temporary project path contains a
space to exercise Windows path handling.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from agent_sync.core import AgentSync
from agent_sync.db import transaction
from agent_sync.metrics import compute_metrics

CORPUS = Path(__file__).with_name("corpus.json")

_INSERT_SESSION = (
    "INSERT INTO sessions (session_id, agent, provider, model, cursor, "
    "started_at, ended_at, notified, stop_reminded) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0)"
)
_INSERT_EVENT = (
    "INSERT INTO events (event_id, schema_version, type, timestamp, "
    "author_kind, author_provider, author_model, author_session_id, system, "
    "summary, details, changed_files, invalidates, \"references\", "
    "base_revision, verification, priority, idempotency_key, content_json) "
    "VALUES (?, 1, ?, ?, ?, NULL, NULL, ?, NULL, 'fixture event', NULL, ?, "
    "'[]', ?, NULL, ?, 'normal', NULL, '{}')"
)


def _seed(sync: AgentSync, fixture: dict) -> None:
    with transaction(sync._conn):
        for session in fixture.get("sessions") or []:
            sync._conn.execute(
                _INSERT_SESSION,
                (
                    session["session_id"],
                    session["agent"],
                    session.get("provider"),
                    session.get("model"),
                    session.get("cursor", 0),
                    session["started_at"],
                    session.get("ended_at"),
                ),
            )
        for event in fixture.get("events") or []:
            if "verification_raw" in event:
                verification = event["verification_raw"]
            elif event.get("verification") is None:
                verification = None
            else:
                verification = json.dumps(event["verification"], sort_keys=True)
            session_id = event.get("author_session_id")
            sync._conn.execute(
                _INSERT_EVENT,
                (
                    event["event_id"],
                    event["type"],
                    event["timestamp"],
                    "agent" if session_id else "unknown",
                    session_id,
                    json.dumps(event.get("changed_files") or []),
                    json.dumps(event.get("references") or []),
                    verification,
                ),
            )


def _compare(expected: object, actual: object, path: str = "") -> list[str]:
    """Every expected value must equal the actual value (a subset compare)."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{path or '<root>'}: expected an object"]
        failures: list[str] = []
        for key, value in expected.items():
            failures.extend(_compare(value, actual.get(key), f"{path}{key}."))
        return failures
    if isinstance(expected, list):
        if not isinstance(actual, list) or expected != actual:
            return [
                f"{path.rstrip('.')}: expected {expected!r}, got {actual!r}"
            ]
        return []
    if expected != actual:
        return [f"{path.rstrip('.')}: expected {expected!r}, got {actual!r}"]
    return []


def _arguments(fixture: dict) -> dict:
    return {
        "delegation_ids": fixture.get("delegation_ids"),
        "lock_states": fixture.get("lock_states"),
        "timeouts": fixture.get("timeouts"),
    }


def run_delegation_outcomes(corpus_path: Path | None = None) -> dict:
    path = Path(corpus_path) if corpus_path is not None else CORPUS
    fixture = json.loads(path.read_text(encoding="utf-8"))
    arguments = _arguments(fixture)
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="agent-sync evals ") as temporary:
        root = Path(temporary) / "fixture project with spaces"
        sync = AgentSync.init(root)
        try:
            _seed(sync, fixture)
            from_instance = compute_metrics(sync, **arguments)
            database_path = sync.db_path
        finally:
            sync.close()

        from_path = compute_metrics(database_path, **arguments)

    failures.extend(_compare(fixture.get("expected") or {}, from_instance))
    if from_instance != from_path:
        failures.append(
            "metrics from the AgentSync instance differ from the read-only "
            "database path"
        )

    items = {
        item["delegation"]: item
        for item in from_instance["delegations"]["items"]
    }
    for delegation, expected in (fixture.get("items") or {}).items():
        failures.extend(
            _compare(expected, items.get(delegation), f"items.{delegation}.")
        )

    limitations = from_instance.get("limitations") or []
    lowered = " ".join(limitations).lower()
    for required in ("token", "cost", "timeout"):
        if required not in lowered:
            failures.append(
                f"limitations do not mention {required!r}"
            )

    return {
        "ok": not failures,
        "corpus": path.name,
        "failures": failures,
        "metrics": from_instance,
    }