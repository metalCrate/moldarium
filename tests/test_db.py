"""SQLite guarantees (D3, D4) — acceptance criterion 3. Real files, no mocks."""

from __future__ import annotations

import sqlite3

import pytest

from agent_sync import db
from agent_sync.core import AgentSync
from agent_sync.errors import DatabaseError


def test_pragmas(project_root):
    conn = db.connect(project_root / ".agent-sync" / "runtime" / "state.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        conn.close()


def test_update_and_delete_abort_at_sql_level(sync):
    sync.publish_event({"type": "finding_reported", "summary": "original"})
    conn = sqlite3.connect(str(sync.db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE events SET summary = 'tampered' WHERE event_id = 1")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM events WHERE event_id = 1")
        row = conn.execute(
            "SELECT summary FROM events WHERE event_id = 1"
        ).fetchone()
        assert row[0] == "original"
    finally:
        conn.close()


def test_newer_user_version_refused_and_untouched(tmp_path):
    path = tmp_path / "future.db"
    conn = sqlite3.connect(str(path))
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 5}")
    conn.close()

    with pytest.raises(DatabaseError, match="newer"):
        db.open_database(path)

    conn = sqlite3.connect(str(path))
    try:
        assert (
            conn.execute("PRAGMA user_version").fetchone()[0]
            == db.SCHEMA_VERSION + 5
        )
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        assert tables == []  # nothing was created or modified
    finally:
        conn.close()


def test_newer_user_version_refused_through_open(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / ".agent-sync").mkdir(parents=True)
    (root / ".agent-sync" / "config.json").write_text(
        '{"schema_version": 1}', encoding="utf-8"
    )
    runtime = root / ".agent-sync" / "runtime"
    runtime.mkdir()
    conn = sqlite3.connect(str(runtime / "state.db"))
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(DatabaseError):
        AgentSync.open(root)


def test_failing_migration_leaves_no_partial_schema(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    bad_migration = [
        "CREATE TABLE partial_marker (x INTEGER)",
        "INSERT INTO table_that_does_not_exist VALUES (1)",
    ]
    monkeypatch.setattr(db, "MIGRATIONS", [db.MIGRATIONS[0], bad_migration])
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)

    with pytest.raises(DatabaseError, match="migration to schema version 2 failed"):
        db.open_database(path)

    conn = sqlite3.connect(str(path))
    try:
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master").fetchall()
        }
        assert "partial_marker" not in names  # failed migration fully rolled back
        assert "events" in names  # earlier migration committed intact
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        conn.close()


def test_migrations_are_idempotent(project_root):
    path = project_root / ".agent-sync" / "runtime" / "state.db"
    conn = db.open_database(path)
    conn.close()
    conn = db.open_database(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    finally:
        conn.close()


def test_write_transaction_rolls_back_on_error(sync):
    with pytest.raises(RuntimeError):
        with db.transaction(sync._conn):
            sync._conn.execute(
                "INSERT INTO sessions (session_id, agent, cursor, started_at) "
                "VALUES ('rollback-probe', 'probe', 0, '2026-01-01T00:00:00Z')"
            )
            raise RuntimeError("boom")
    row = sync._conn.execute(
        "SELECT * FROM sessions WHERE session_id = 'rollback-probe'"
    ).fetchone()
    assert row is None
