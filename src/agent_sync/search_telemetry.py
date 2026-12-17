"""Local usage measurements for cross-workspace search."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from .errors import AgentSyncError, ValidationError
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
    unavailable_workspaces INTEGER,
    project_path TEXT,
    caller_model TEXT NOT NULL DEFAULT 'unk',
    caller_model_version TEXT,
    query_kind TEXT,
    search_mode TEXT,
    session_id TEXT
)
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(search_calls)")}
    migrations = [
        ("project_path", "TEXT"),
        ("caller_model", "TEXT NOT NULL DEFAULT 'unk'"),
        ("caller_model_version", "TEXT"),
        ("query_kind", "TEXT"),
        ("search_mode", "TEXT"),
        ("session_id", "TEXT"),
    ]
    for col_name, col_def in migrations:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE search_calls ADD COLUMN {col_name} {col_def}")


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


def _infer_caller_model(client_info: dict) -> str:
    name = str(client_info.get("name") or "").casefold()
    if "codex" in name:
        return "GPT"
    if "claude" in name:
        return "Claude"
    if "antigravity" in name or "gemini" in name:
        return "Gemini"
    return "unk"


def record_call(
    logging_mode: str, *, tool_name: str = TOOL_NAME, arguments: dict, result: dict | None,
    invalid_message: str | None, duration_ms: float, client_info: dict, bound: bool,
    server_mode: str | None = None,
) -> None:
    caller = arguments.get("caller_type")
    caller_model = _text(
        arguments.get("caller_model") or os.environ.get("MOLDARIUM_CALLER_MODEL")
    ) or _infer_caller_model(client_info)
    caller_model_version = _text(
        arguments.get("caller_model_version") or os.environ.get("MOLDARIUM_CALLER_MODEL_VERSION")
    )
    query = _text(arguments.get("query"))
    limit = arguments.get("limit")
    # Query mode keeps only the query text; paths and session IDs are never stored.
    project_path = None
    session_id = None
    query_kind = None
    if tool_name == "knowledge_search":
        if arguments.get("doc_kind"):
            query_kind = _text(arguments.get("doc_kind"))
        elif arguments.get("all_docs"):
            query_kind = "all_docs"
        else:
            query_kind = "record"
    elif tool_name == TOOL_NAME:
        query_kind = "cross_workspace_record"
    category = arguments.get("category")
    if tool_name in ("knowledge_search", TOOL_NAME) and isinstance(category, list) and category:
        query_kind = _text("category:" + ",".join(sorted(str(item) for item in category)))
    search_mode = None
    hits = other_hits = research_hits = searched = unavailable = None
    if result is None:
        outcome = "invalid_params"
        payload = invalid_message or ""
    else:
        payload = result["content"][0]["text"]
        if result["isError"]:
            outcome = "error"
        else:
            data = result.get("structuredContent") or {}
            if isinstance(data.get("mode"), str):
                search_mode = _text(data.get("mode"))
            if tool_name == TOOL_NAME:
                cards = data.get("hits", [])
                hits = len(cards)
                other_hits = sum(card["source"]["scope"] == "other_project" for card in cards)
                research_hits = sum(card["source"]["workspace_type"] == "research" for card in cards)
                searched = len(data.get("searched_workspaces", []))
                unavailable = len(data.get("unavailable_workspaces", []))
                outcome = "partial" if unavailable else ("ok" if hits else "empty")
            elif tool_name == "knowledge_search":
                cards = data.get("hits", [])
                hits = len(cards)
                outcome = "ok" if hits else "empty"
            elif tool_name == "event_list":
                events = data.get("events", [])
                hits = len(events)
                outcome = "ok" if hits else "empty"
            else:
                outcome = "ok"
    size = len(payload.encode("utf-8", errors="backslashreplace"))
    row = (
        datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        tool_name,
        server_mode or ("bound" if bound else "unbound"),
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
        project_path,
        caller_model,
        caller_model_version,
        query_kind,
        search_mode,
        session_id,
    )
    try:
        directory = local_path(str(Path.home())) / ".moldarium"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = local_path(str(directory.resolve())) / "search-telemetry.db"
        if os.name == "nt":
            path = local_path(str(path.resolve()))
        _secure_database_file(path)
        with closing(sqlite3.connect(path, timeout=0.15)) as conn, conn:
            _ensure_schema(conn)
            conn.execute(
                """INSERT INTO search_calls (
                       recorded_at, tool_name, server_mode, caller_type, client_name,
                       client_version, query_text, query_chars, requested_limit,
                       outcome, duration_ms, response_bytes, estimated_returned_tokens,
                       hit_count, other_workspace_hits, research_hits,
                       searched_workspaces, unavailable_workspaces, project_path,
                       caller_model, caller_model_version, query_kind, search_mode, session_id
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )
    except (OSError, RuntimeError, sqlite3.Error, ValidationError) as exc:
        # Never put call content or paths on stderr. A logging failure must
        # not change the search result.
        print(f"moldarium: could not write search telemetry ({type(exc).__name__})", file=sys.stderr)


def telemetry_db_path() -> Path:
    return local_path(str(Path.home())) / ".moldarium" / "search-telemetry.db"


def _workspace_entries(workspaces) -> list[tuple[str, Path, str]]:
    """(name, path, type) for the requested or registered workspaces."""
    from . import workspace_registry

    registered = []
    try:
        registered = workspace_registry.load_workspaces()
    except (AgentSyncError, OSError, RuntimeError, ValueError):
        registered = []
    if workspaces is None:
        return [(ws.name, ws.path, ws.workspace_type) for ws in registered]
    by_path = {}
    for ws in registered:
        try:
            by_path[os.path.normcase(str(ws.path.resolve()))] = ws
        except (OSError, RuntimeError):
            continue
    entries: list[tuple[str, Path, str]] = []
    seen: set[str] = set()
    for value in workspaces:
        try:
            root = workspace_registry.local_path(str(Path(value).resolve()))
        except (AgentSyncError, OSError, RuntimeError):
            continue
        key = os.path.normcase(str(root))
        if key in seen:
            continue
        seen.add(key)
        ws = by_path.get(key)
        if ws is not None:
            entries.append((ws.name, ws.path, ws.workspace_type))
            continue
        kind = "research" if root.name.casefold() == "research" else "project"
        try:
            config = json.loads(
                (root / ".agent-sync" / "config.json").read_text(encoding="utf-8-sig")
            )
            configured = config.get("moldarium", {}).get("workspace_type")
            if configured in ("project", "research"):
                kind = configured
        except (OSError, ValueError, AttributeError):
            pass
        entries.append((root.name, root, kind))
    return entries


def gather_telemetry(
    *, include_workspaces: bool = True, recent_limit: int = 20, workspaces=None
) -> dict:
    """Read-only summary of MCP call telemetry and per-workspace Moldarium state.

    ``workspaces`` limits the workspace summary to those roots; otherwise all
    registered workspaces are considered. Disabled (opted-out) workspaces are
    omitted entirely.
    """
    db_path = telemetry_db_path()
    mcp_summary: dict = {
        "db_path": str(db_path),
        "exists": db_path.is_file(),
        "total_calls": 0,
        "total_estimated_tokens": 0,
        "by_tool": [],
        "by_model": [],
        "by_mode": [],
        "recent_calls": [],
    }
    if db_path.is_file():
        try:
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_calls'"
                ).fetchone()
                if has_table:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(search_calls)")}
                    totals = conn.execute(
                        "SELECT COUNT(*) AS calls, COALESCE(SUM(estimated_returned_tokens), 0) AS tokens "
                        "FROM search_calls"
                    ).fetchone()
                    mcp_summary["total_calls"] = totals["calls"]
                    mcp_summary["total_estimated_tokens"] = totals["tokens"]
                    mcp_summary["by_tool"] = [
                        dict(row)
                        for row in conn.execute(
                            "SELECT tool_name, COUNT(*) AS calls, "
                            "SUM(outcome IN ('ok', 'partial')) AS ok_calls, "
                            "SUM(outcome = 'empty') AS empty_calls, "
                            "SUM(outcome IN ('error', 'invalid_params')) AS error_calls, "
                            "ROUND(AVG(duration_ms), 2) AS avg_ms, "
                            "COALESCE(SUM(estimated_returned_tokens), 0) AS total_tokens "
                            "FROM search_calls GROUP BY tool_name ORDER BY calls DESC, tool_name ASC"
                        )
                    ]
                    mcp_summary["by_mode"] = [
                        dict(row)
                        for row in conn.execute(
                            "SELECT server_mode, COUNT(*) AS calls, "
                            "COALESCE(SUM(estimated_returned_tokens), 0) AS total_tokens "
                            "FROM search_calls GROUP BY server_mode ORDER BY calls DESC"
                        )
                    ]
                    model_col = "caller_model" if "caller_model" in cols else "'unk'"
                    ver_col = "caller_model_version" if "caller_model_version" in cols else "NULL"
                    mcp_summary["by_model"] = [
                        dict(row)
                        for row in conn.execute(
                            f"SELECT {model_col} AS caller_model, {ver_col} AS caller_model_version, "
                            "COUNT(*) AS calls, "
                            "SUM(outcome IN ('ok', 'partial')) AS ok_calls, "
                            "ROUND(AVG(duration_ms), 2) AS avg_ms, "
                            "COALESCE(SUM(estimated_returned_tokens), 0) AS total_tokens "
                            f"FROM search_calls GROUP BY {model_col}, {ver_col} "
                            "ORDER BY calls DESC, caller_model ASC"
                        )
                    ]
                    proj_col = "project_path" if "project_path" in cols else "NULL AS project_path"
                    kind_col = "query_kind" if "query_kind" in cols else "NULL AS query_kind"
                    mode_col = "search_mode" if "search_mode" in cols else "NULL AS search_mode"
                    mcp_summary["recent_calls"] = [
                        dict(row)
                        for row in conn.execute(
                            f"SELECT call_id, recorded_at, tool_name, server_mode, caller_type, "
                            f"client_name, client_version, "
                            f"{model_col} AS caller_model, {ver_col} AS caller_model_version, "
                            f"outcome, hit_count, estimated_returned_tokens, "
                            f"ROUND(duration_ms, 2) AS duration_ms, query_text, {proj_col}, "
                            f"{kind_col}, {mode_col} "
                            f"FROM search_calls ORDER BY call_id DESC LIMIT ?",
                            (recent_limit,),
                        )
                    ]
        except sqlite3.Error as exc:
            mcp_summary["error"] = str(exc)

    workspaces_summary: list[dict] = []
    if include_workspaces:
        from . import embeddings, knowledge_index, workspace_registry
        from .core import AgentSync

        for name, ws_path, ws_type in _workspace_entries(workspaces):
            entry: dict = {
                "name": name,
                "path": str(ws_path),
                "type": ws_type,
            }
            try:
                root = workspace_registry.local_path(str(ws_path.resolve()))
                if not workspace_registry.auto_registration_enabled(root):
                    continue
                with AgentSync.open_readonly(root) as sync:
                    recs = sync.list_knowledge(include_inactive=True)
                    st = sync.status()
                    idx = knowledge_index.check_index(sync, root)
                    emb = embeddings.embedding_status(sync, root)
                    entry.update({
                        "status": "ok",
                        "revision": st.revision,
                        "records_total": len(recs),
                        "records_accepted": sum(r.status == "accepted" for r in recs),
                        "records_proposed": sum(r.status == "proposed" for r in recs),
                        "sessions_total": len(st.sessions),
                        "events_total": st.revision,
                        "index_exists": idx["exists"],
                        "index_expected": idx["total_expected"],
                        "embeddings_exists": emb["exists"],
                        "embeddings_chunks": f"{emb['embedded_chunks']}/{emb['total_chunks']}",
                        "embeddings_model": emb["model"],
                    })
            except Exception as exc:
                entry["status"] = "unavailable"
                entry["error"] = str(exc)
            workspaces_summary.append(entry)

    return {
        "mcp": mcp_summary,
        "workspaces": workspaces_summary,
    }
