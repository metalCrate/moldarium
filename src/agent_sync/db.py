"""SQLite connection, transactions and migrations (architecture D3, D4)."""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import DatabaseError

SCHEMA_VERSION = 5

# Ordered migrations. MIGRATIONS[i] upgrades user_version from i to i+1.
# Each migration is a list of individual statements (triggers keep their
# internal semicolons) applied inside one BEGIN IMMEDIATE transaction.
_M1: list[str] = [
    """
    CREATE TABLE sessions (
        session_id TEXT PRIMARY KEY,
        agent      TEXT NOT NULL,
        provider   TEXT,
        model      TEXT,
        cursor     INTEGER NOT NULL,
        started_at TEXT NOT NULL,
        ended_at   TEXT
    )
    """,
    """
    CREATE TABLE events (
        event_id          INTEGER PRIMARY KEY AUTOINCREMENT,
        schema_version    INTEGER NOT NULL,
        type              TEXT NOT NULL,
        timestamp         TEXT NOT NULL,
        author_kind       TEXT NOT NULL,
        author_provider   TEXT,
        author_model      TEXT,
        author_session_id TEXT REFERENCES sessions(session_id),
        system            TEXT,
        summary           TEXT NOT NULL,
        details           TEXT,
        changed_files     TEXT NOT NULL,
        invalidates       TEXT NOT NULL,
        "references"      TEXT NOT NULL,
        base_revision     INTEGER,
        verification      TEXT,
        priority          TEXT NOT NULL,
        idempotency_key   TEXT UNIQUE,
        content_json      TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER events_no_update BEFORE UPDATE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events are append-only (UPDATE)');
    END
    """,
    """
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events are append-only (DELETE)');
    END
    """,
    "CREATE INDEX events_author_session ON events(author_session_id)",
]

# M2b (TASK-003): scan baselines and published-change claims.
# ``worktree`` is os.path.normcase of the resolved project root: linked git
# worktrees share one database but keep separate baselines and claims.
# ``claims.path`` is stored normcased; ``digest`` NULL means the file does not
# exist (a claimed deletion).
_M2: list[str] = [
    """
    CREATE TABLE baselines (
        worktree      TEXT PRIMARY KEY,
        version       INTEGER NOT NULL,
        scanned_at_ns INTEGER NOT NULL,
        snapshot      BLOB NOT NULL
    )
    """,
    """
    CREATE TABLE claims (
        worktree TEXT NOT NULL,
        path     TEXT NOT NULL,
        digest   TEXT,
        event_id INTEGER NOT NULL REFERENCES events(event_id),
        PRIMARY KEY (worktree, path)
    )
    """,
]

# M3 (TASK-004): append-only knowledge revisions (D16). The current revision
# of a record is its highest revision number; there is no mutable head table.
# ``author_session_id`` deliberately has NO foreign key: import preserves the
# original authors, whose sessions do not exist in the new database. Normal
# writes validate the session inside the transaction instead.
_M3: list[str] = [
    """
    CREATE TABLE knowledge_revisions (
        knowledge_id      TEXT NOT NULL,
        revision          INTEGER NOT NULL,
        category          TEXT NOT NULL,
        statement         TEXT NOT NULL,
        status            TEXT NOT NULL,
        system            TEXT,
        rationale         TEXT,
        evidence          TEXT NOT NULL,
        files             TEXT NOT NULL,
        contradicts       TEXT NOT NULL,
        superseded_by     TEXT,
        author_kind       TEXT NOT NULL,
        author_provider   TEXT,
        author_model      TEXT,
        author_session_id TEXT,
        timestamp         TEXT NOT NULL,
        event_id          INTEGER NOT NULL REFERENCES events(event_id),
        content_json      TEXT NOT NULL,
        PRIMARY KEY (knowledge_id, revision)
    )
    """,
    """
    CREATE TRIGGER knowledge_no_update BEFORE UPDATE ON knowledge_revisions
    BEGIN
        SELECT RAISE(ABORT, 'knowledge revisions are append-only (UPDATE)');
    END
    """,
    """
    CREATE TRIGGER knowledge_no_delete BEFORE DELETE ON knowledge_revisions
    BEGIN
        SELECT RAISE(ABORT, 'knowledge revisions are append-only (DELETE)');
    END
    """,
    "CREATE INDEX knowledge_revisions_event ON knowledge_revisions(event_id)",
]

# M4 (TASK-005): hook state (D21, D22). ``notified`` is the highest event id
# shown to the session; ``stop_reminded`` marks the one Stop block per session.
# ``edits`` tracks unpublished file-tool edits, keyed exactly like ``claims``
# (normcased worktree and path), one row per worktree, path and session.
# ``display_path`` keeps the D11 project-relative "/" form for events.
_M4: list[str] = [
    "ALTER TABLE sessions ADD COLUMN notified INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sessions ADD COLUMN stop_reminded INTEGER NOT NULL DEFAULT 0",
    """
    CREATE TABLE edits (
        worktree     TEXT NOT NULL,
        path         TEXT NOT NULL,
        display_path TEXT NOT NULL,
        digest       TEXT,
        session_id   TEXT NOT NULL REFERENCES sessions(session_id),
        updated_at   TEXT NOT NULL,
        PRIMARY KEY (worktree, path, session_id)
    )
    """,
    "CREATE INDEX edits_session ON edits(session_id)",
]

# M5 (TASK-049): content-hash evidence anchors (D37). One row per cited file
# that was readable when the revision was written; ``path`` keeps the D11
# project-relative "/" form. ``recorded_at_event`` is the revision's event.
# Anchors are written only by put_knowledge and verified on read; reads never
# write them, so a pre-M5 database opened read-only simply has no anchors.
_M5: list[str] = [
    """
    CREATE TABLE knowledge_anchors (
        knowledge_id      TEXT NOT NULL,
        revision          INTEGER NOT NULL,
        path              TEXT NOT NULL,
        digest            TEXT NOT NULL,
        recorded_at_event INTEGER NOT NULL,
        PRIMARY KEY (knowledge_id, revision, path)
    )
    """,
    "CREATE INDEX knowledge_anchors_id_rev ON knowledge_anchors(knowledge_id, revision)",
]

MIGRATIONS: list[list[str]] = [_M1, _M2, _M3, _M4, _M5]


def connect(db_path: Path, *, create: bool = True) -> sqlite3.Connection:
    """Open (creating if needed) the database with WAL, FKs and busy timeout."""
    db_path = Path(db_path)
    if create:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        target = str(db_path)
    else:
        target = db_path.absolute().as_uri() + "?mode=rw"
    conn = sqlite3.connect(
        target, uri=not create, timeout=5.0, isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    _enable_wal(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an EXISTING database strictly read-only (hub, HUB-001).

    Unlike ``connect`` this never creates a directory or a database file,
    never migrates and never changes the journal mode. The ``mode=ro`` URI
    makes SQLite refuse every write, including WAL checkpointing. Reading a
    WAL database may still create empty ``-shm``/``-wal`` sidecar files (a
    SQLite reader behavior shared by every read connection); the database
    file itself is untouched. A missing file raises ``DatabaseError``; an
    open that fails (e.g. the directory is not writable so WAL recovery
    cannot set up shared memory) raises the sqlite3 error for the caller to
    report as busy — there is deliberately no writable fallback.
    """
    db_path = Path(os.path.abspath(str(db_path)))
    if not db_path.is_file():
        raise DatabaseError(f"database does not exist: {db_path}")
    # as_uri() percent-encodes spaces, non-ASCII, '?' and '#' (D12, Windows).
    conn = sqlite3.connect(
        db_path.as_uri() + "?mode=ro", uri=True, timeout=5.0, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    # Pin a single WAL snapshot across all SELECTs in this hub refresh.
    conn.execute("BEGIN")
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL, retrying on lock contention.

    ``PRAGMA journal_mode = WAL`` needs a brief exclusive lock and does not
    honour busy_timeout, so simultaneous first opens of a fresh database can
    fail with 'database is locked'. Retry with backoff for up to 5 seconds.
    """
    deadline = time.monotonic() + 5.0
    delay = 0.01
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                raise
            mode = None
        if mode is not None and str(mode).lower() == "wal":
            return
        if time.monotonic() >= deadline:
            raise DatabaseError(
                f"could not enable WAL journal mode (last result: {mode!r})"
            )
        time.sleep(delay)
        delay = min(delay * 2, 0.2)


def migrate(conn: sqlite3.Connection) -> None:
    """Apply ordered migrations atomically. Refuse a newer database untouched."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise DatabaseError(
            f"database schema version {version} is newer than the supported "
            f"version {SCHEMA_VERSION}; refusing to modify it"
        )
    for target in range(version + 1, SCHEMA_VERSION + 1):
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-check under the write lock: another process may have migrated.
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            if current > SCHEMA_VERSION:
                raise DatabaseError(
                    f"database schema version {current} is newer than the "
                    f"supported version {SCHEMA_VERSION}; refusing to modify it"
                )
            if current >= target:
                conn.execute("COMMIT")
                continue
            try:
                for statement in MIGRATIONS[target - 1]:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {target}")
            except sqlite3.Error as exc:
                raise DatabaseError(
                    f"migration to schema version {target} failed: {exc}"
                ) from exc
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def open_database(db_path: Path) -> sqlite3.Connection:
    """Connect and migrate; closes the connection if migration fails."""
    conn = connect(db_path)
    try:
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a block inside BEGIN IMMEDIATE, committing or rolling back."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
