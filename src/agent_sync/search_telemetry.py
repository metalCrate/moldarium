"""Local usage measurements for cross-workspace search."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import stat
import sys

from .errors import ValidationError
from .workspace_registry import local_path


ENV_VAR = "MOLDARIUM_SEARCH_TELEMETRY"
TOOL_NAME = "search_registered_projects"
CALLER_TYPES = ("agent", "human", "automation", "unknown")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS search_calls (
    call_id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    server_mode TEXT NOT NULL,
    caller_type TEXT NOT NULL,
    client_name TEXT,
    client_version TEXT,
    query_text TEXT,
    query_chars INTEGER,
    requested_limit INTEGER,
    outcome TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    response_bytes INTEGER NOT NULL,
    estimated_returned_tokens INTEGER NOT NULL,
    hit_count INTEGER,
    other_workspace_hits INTEGER,
    research_hits INTEGER,
    searched_workspaces INTEGER,
    unavailable_workspaces INTEGER
)
"""


def mode() -> str | None:
    value = os.environ.get(ENV_VAR, "queries")
    return value if value in ("metrics", "queries") else None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.encode("utf-8", errors="backslashreplace").decode("utf-8")


def _secure_database_file(path: Path) -> None:
    if os.name != "posix":
        return
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError("telemetry database must be a regular file owned by the user")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def record_call(
    logging_mode: str, *, arguments: dict, result: dict | None,
    invalid_message: str | None, duration_ms: float, client_info: dict, bound: bool,
) -> None:
    caller = arguments.get("caller_type")
    query = _text(arguments.get("query"))
    limit = arguments.get("limit", 10)
    hits = other_hits = research_hits = searched = unavailable = None
    if result is None:
        outcome = "invalid_params"
        payload = invalid_message or ""
    else:
        payload = result["content"][0]["text"]
        if result["isError"]:
            outcome = "error"
        else:
            data = result["structuredContent"]
            cards = data["hits"]
            hits = len(cards)
            other_hits = sum(card["source"]["scope"] == "other_project" for card in cards)
            research_hits = sum(card["source"]["workspace_type"] == "research" for card in cards)
            searched = len(data["searched_workspaces"])
            unavailable = len(data["unavailable_workspaces"])
            outcome = "partial" if unavailable else ("ok" if hits else "empty")
    size = len(payload.encode("utf-8", errors="backslashreplace"))
    row = (
        datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        TOOL_NAME,
        "bound" if bound else "unbound",
        caller if caller in CALLER_TYPES else "unknown",
        _text(client_info.get("name")),
        _text(client_info.get("version")),
        query if logging_mode == "queries" else None,
        len(query) if query is not None else None,
        limit if type(limit) is int and 1 <= limit <= 50 else None,
        outcome,
        duration_ms,
        size,
        (size + 3) // 4,
        hits,
        other_hits,
        research_hits,
        searched,
        unavailable,
    )
    try:
        directory = local_path(str(Path.home())) / ".moldarium"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = local_path(str(directory.resolve())) / "search-telemetry.db"
        if os.name == "nt":
            path = local_path(str(path.resolve()))
        _secure_database_file(path)
        with closing(sqlite3.connect(path, timeout=0.15)) as conn, conn:
            conn.execute(_SCHEMA)
            conn.execute(
                """INSERT INTO search_calls (
                       recorded_at, tool_name, server_mode, caller_type, client_name,
                       client_version, query_text, query_chars, requested_limit,
                       outcome, duration_ms, response_bytes, estimated_returned_tokens,
                       hit_count, other_workspace_hits, research_hits,
                       searched_workspaces, unavailable_workspaces
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )
    except (OSError, RuntimeError, sqlite3.Error, ValidationError) as exc:
        # Never put call content or paths on stderr. A logging failure must
        # not change the search result.
        print(f"moldarium: could not write search telemetry ({type(exc).__name__})", file=sys.stderr)
