"""Single-user browser interface for importing a research source locally."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from threading import Lock
from urllib.parse import parse_qs

from .errors import AgentSyncError, UsageError
from .core import AgentSync
from .db import SCHEMA_VERSION
from .embeddings import embedding_status, index_embeddings
from . import hub, hub_web
from .knowledge_index import list_workspace_docs, search_live_documents
from .library_graph import build_library_graph
from .nli import check_research_conflicts, is_research_workspace, read_cached_nli
from .search_telemetry import gather_telemetry
from .workspace_registry import auto_registration_enabled, load_workspaces
from .research_import import (
    ARCHIVE_TYPES, TEXT_TYPES, check_report_collision, import_report, move_report,
    report_directory, report_entries, research_destinations, resolve_workspace,
)

MAX_UPLOAD_BYTES = 32 * 1024 * 1024
_ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/library": ("library.html", "text/html"),
    "/library.js": ("library.js", "text/javascript"),
    "/library.css": ("library.css", "text/css"),
    "/telemetry": ("telemetry.html", "text/html"),
    "/telemetry.js": ("telemetry.js", "text/javascript"),
    "/telemetry.css": ("telemetry.css", "text/css"),
}
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
_HUB_ASSETS = {
    "/hub" + path: (name, content_type.partition(";")[0])
    for path, (name, content_type) in hub_web.ASSETS.items()
}


class ResearchServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, workspaces: list[Path], library: list[Path] | None = None) -> None:
        self.workspaces = {str(number): path for number, path in enumerate(workspaces)}
        self.library = dict(enumerate(workspaces if library is None else library))
        self.roots = list(self.library.values())
        self.cache = {}
        self._overview_lock = Lock()
        self.experimental_nli = os.environ.get("MOLDARIUM_EXPERIMENTAL_NLI") == "1"
        super().__init__(("127.0.0.1", 0), _Handler)
        self.token = secrets.token_urlsafe(32)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.import_lock = Lock()

    def overview(self) -> dict:
        with self._overview_lock:
            return hub.web_overview(self.roots, cache=self.cache)

    def server_close(self) -> None:
        super().server_close()
        hub_web.close_web_cache(self.cache)


class _Handler(hub_web.HubReadRoutes, BaseHTTPRequestHandler):
    server: ResearchServer

    def setup(self) -> None:
        self.request.settimeout(15)
        super().setup()

    def log_message(self, format: str, *args) -> None:
        # Report filenames and workspace selections are local user data.
        pass

    def _respond(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, value: dict) -> None:
        self._respond(status, json.dumps(value).encode("utf-8"), "application/json")

    # Hub reads reuse the existing validation and pagination with this server's headers.
    _send_json = _json

    def _send_error_json(self, status: int, message: str) -> None:
        self._json(status, {"error": hub._safe_text(message)})

    def _authorized(self) -> bool:
        token = self.headers.get("X-Moldarium-Import", "").encode("latin-1")
        return secrets.compare_digest(token, self.server.token.encode("ascii"))

    def do_GET(self) -> None:
        if self.headers.get("Host") != self.server.host:
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the localhost URL printed by Moldarium."})
            return
        path, _, query = self.path.partition("?")
        if path in ("/hub/api/overview", "/hub/api/history", "/hub/api/transcript", "/hub/api/handoff"):
            if not self._authorized() or self.headers.get("Origin") not in (None, self.server.origin):
                self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
            elif len(self.path) > hub_web.MAX_URI_CHARS:
                self._json(HTTPStatus.REQUEST_URI_TOO_LONG, {"error": "Request URI too long."})
            elif path == "/hub/api/overview":
                self._api_overview()
            elif path == "/hub/api/history":
                self._api_history(query)
            elif path == "/hub/api/handoff":
                self._api_handoff(query)
            else:
                self._api_transcript(query)
        elif self.path == "/hub":
            self.send_response(HTTPStatus.TEMPORARY_REDIRECT)
            self.send_header("Location", "/hub/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path in _HUB_ASSETS:
            name, content_type = _HUB_ASSETS[self.path]
            self._respond(HTTPStatus.OK, hub_web._asset_bytes(name), content_type)
        elif path == "/api/library":
            self._library()
        elif self.path.partition("?")[0] == "/api/embeddings":
            self._embeddings_status()
        elif self.path.partition("?")[0] == "/api/nli":
            self._nli_status()
        elif self.path.partition("?")[0] == "/api/telemetry":
            self._telemetry()
        elif self.path == "/api/workspaces" and self._authorized():
            self._json(HTTPStatus.OK, {
                "workspaces": [
                    {"id": key, "name": path.name, "path": str(path)}
                    for key, path in self.server.workspaces.items()
                ],
                "max_bytes": MAX_UPLOAD_BYTES,
            })
        elif self.path == "/api/workspaces":
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
        elif self.path in _ASSETS:
            name, content_type = _ASSETS[self.path]
            asset = files("agent_sync").joinpath("data", "research_web", name).read_bytes()
            self._respond(HTTPStatus.OK, asset, content_type)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

    def _library(self) -> None:
        if not self._authorized():
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
            return
        if self.path == "/api/library":
            self._json(HTTPStatus.OK, {"workspaces": [
                {
                    "id": key,
                    "name": path.name,
                    "path": str(path),
                    "type": "research" if is_research_workspace(path) else "project",
                }
                for key, path in self.server.library.items()
            ]})
            return
        try:
            params = parse_qs(self.path.partition("?")[2], max_num_fields=3, strict_parsing=True)
            key, = params.pop("workspace")
            root = self.server.library[int(key)]
            with AgentSync.open_readonly(root) as sync:
                if sync.schema_version() != SCHEMA_VERSION:
                    raise UsageError("This workspace uses an incompatible database version.")
                if params.keys() == {"search"}:
                    query, = params["search"]
                    if len(query) > 256:
                        raise UsageError("Search terms must be at most 256 characters.")
                    result = {"matches": search_live_documents(sync, root, query)}
                elif "record" in params:
                    record, = params["record"]
                    if params.keys() != {"record"}:
                        raise UsageError("Unexpected query parameter.")
                    result = {"history": [r.to_json() for r in sync.knowledge_history(record, latest=50)]}
                elif "file" in params:
                    rel_file, = params["file"]
                    if params.keys() != {"file"}:
                        raise UsageError("Unexpected query parameter.")
                    norm_rel = rel_file.replace("\\", "/").lstrip("/")
                    resolved_root = root.resolve()
                    target = (resolved_root / norm_rel).resolve()
                    if not target.is_relative_to(resolved_root) or not target.is_file():
                        raise UsageError("File is not inside this workspace.")
                    if target.suffix.lower() not in TEXT_TYPES:
                        result = {
                            "path": norm_rel,
                            "content": f"Binary archive ({target.suffix.lower()}); text preview is available for Markdown and TXT files.",
                            "truncated": False,
                        }
                    else:
                        max_bytes = 200 * 1024
                        raw = target.read_bytes()
                        truncated = len(raw) > max_bytes
                        text = raw[:max_bytes].decode("utf-8-sig", errors="replace")
                        result = {"path": norm_rel, "content": text, "truncated": truncated}
                else:
                    folders, reports = report_entries(root)
                    if params:
                        view_name, = params.pop("view")
                        stage_name = params.pop("stage", ["all"])[0]
                        if params or view_name != "graph" or stage_name not in ("direct", "associations", "all"):
                            raise UsageError("Unsupported library view.")
                        result = build_library_graph(
                            sync, root, reports=reports, stage=stage_name,
                            include_experimental_nli=self.server.experimental_nli,
                        )
                    else:
                        documents = list_workspace_docs(root)
                        seen_paths = {doc["path"] for doc in documents}
                        for rel in reports:
                            if rel not in seen_paths:
                                documents.append({
                                    "path": rel,
                                    "title": Path(rel).name,
                                    "doc_kind": "report",
                                })
                        documents.sort(key=lambda doc: doc["path"])
                        result = {
                            "reports": reports,
                            "documents": documents,
                            "records": [
                                r.to_json() for r in sync.list_knowledge(include_inactive=True)
                            ],
                        }
                        if folders:
                            result["folders"] = folders
                        if self.server.experimental_nli:
                            result["experimental_nli"] = True
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "This workspace or record could not be read."})
            return
        self._json(HTTPStatus.OK, result)

    def _embeddings_status(self) -> None:
        if not self._authorized():
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
            return
        try:
            params = parse_qs(self.path.partition("?")[2], max_num_fields=1, strict_parsing=True)
            key, = params.pop("workspace")
            root = self.server.library[int(key)]
            with AgentSync.open_readonly(root) as sync:
                if sync.schema_version() != SCHEMA_VERSION:
                    raise UsageError("This workspace uses an incompatible database version.")
                status = embedding_status(sync, root)
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Could not read embedding status."})
            return
        self._json(HTTPStatus.OK, status)

    def _nli_status(self) -> None:
        if not self._authorized():
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
            return
        if not self.server.experimental_nli:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Experimental NLI is disabled."})
            return
        try:
            params = parse_qs(self.path.partition("?")[2], max_num_fields=1, strict_parsing=True)
            key, = params.pop("workspace")
            root = self.server.library[int(key)]
            with AgentSync.open_readonly(root) as sync:
                if sync.schema_version() != SCHEMA_VERSION:
                    raise UsageError("This workspace uses an incompatible database version.")
                data = read_cached_nli(sync, root)
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Could not read NLI conflict status."})
            return
        self._json(HTTPStatus.OK, data)

    def _nli_run(self, query: str) -> None:
        if not self.server.experimental_nli:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Experimental NLI is disabled."})
            return
        try:
            params = parse_qs(query, max_num_fields=1, strict_parsing=True)
            key, = params.pop("workspace")
            root = self.server.library[int(key)]
            with AgentSync.open_readonly(root) as sync:
                if sync.schema_version() != SCHEMA_VERSION:
                    raise UsageError("This workspace uses an incompatible database version.")
                with self.server.import_lock:
                    result = check_research_conflicts(
                        sync, root, allow_download=False
                    )
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error) as exc:
            error = str(exc) if isinstance(exc, (AgentSyncError, OSError, sqlite3.Error)) else "Could not run NLI conflict check."
            self._json(HTTPStatus.BAD_REQUEST, {"error": error})
            return
        self._json(HTTPStatus.OK, result)

    def _telemetry(self) -> None:
        if not self._authorized():
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
            return
        try:
            summary = gather_telemetry(
                recent_limit=30, workspaces=self.server.roots
            )
        except (AgentSyncError, OSError, RuntimeError, sqlite3.Error):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Could not load telemetry summary."})
            return
        self._json(HTTPStatus.OK, summary)

    def _embeddings_run(self, query: str) -> None:
        try:
            params = parse_qs(query, max_num_fields=2, strict_parsing=True)
            key, = params.pop("workspace")
            provider = params.pop("provider", ["hf-local"])[0]
            if provider != "hf-local":
                raise UsageError(
                    "The web UI allows only the local hf-local embedding provider."
                )
            root = self.server.library[int(key)]
            with AgentSync.open_readonly(root) as sync:
                if sync.schema_version() != SCHEMA_VERSION:
                    raise UsageError("This workspace uses an incompatible database version.")
                with self.server.import_lock:
                    result = index_embeddings(
                        sync, root, provider=provider, allow_download=False
                    )
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error) as exc:
            error = str(exc) if isinstance(exc, (AgentSyncError, OSError, sqlite3.Error)) else "Could not run embeddings."
            self._json(HTTPStatus.BAD_REQUEST, {"error": error})
            return
        self._json(HTTPStatus.OK, result)

    def do_POST(self) -> None:
        if (
            self.headers.get("Host") != self.server.host
            or self.headers.get("Origin") != self.server.origin
            or not self._authorized()
        ):
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the full URL printed by Moldarium."})
            return
        path, _, query = self.path.partition("?")
        if path == "/api/report-move":
            try:
                params = parse_qs(query, keep_blank_values=True, max_num_fields=3, strict_parsing=True)
                key, = params["workspace"]
                source, = params["source"]
                folder, = params["folder"]
                with self.server.import_lock:
                    result = move_report(self.server.library[int(key)], source, folder)
            except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error) as exc:
                error = str(exc) if isinstance(exc, (AgentSyncError, OSError)) else "Could not move the report."
                self._json(HTTPStatus.BAD_REQUEST, {"error": error})
                return
            self._json(HTTPStatus.OK, result)
            return
        if path == "/api/report-folders":
            try:
                params = parse_qs(query, max_num_fields=2)
                key, = params["workspace"]
                folder, = params.get("folder", [""])
                root = resolve_workspace(self.server.workspaces[key])
                with self.server.import_lock:
                    if folder:
                        report_directory(root, folder, create=True)
                    folders, _ = report_entries(root)
            except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError) as exc:
                error = str(exc) if isinstance(exc, AgentSyncError) else "Could not open or create the report folder."
                self._json(HTTPStatus.BAD_REQUEST, {"error": error})
                return
            self._json(HTTPStatus.OK, {"folders": folders})
            return
        if path == "/api/embeddings":
            self._embeddings_run(query)
            return
        if path == "/api/nli":
            self._nli_run(query)
            return
        if path not in ("/api/import", "/api/import/check"):
            self._json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})
            return
        length = self.headers.get("Content-Length", "")
        if not (length.isascii() and length.isdecimal()) or self.headers.get("Transfer-Encoding"):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Provide a file with a known size."})
            return
        if len(length) > 10 or int(length) > MAX_UPLOAD_BYTES:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "The report exceeds the 32 MiB limit."})
            return
        if self.headers.get("Content-Type") != "application/octet-stream" or int(length) == 0:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Choose a non-empty report file."})
            return
        try:
            params = parse_qs(query, max_num_fields=5)
            key, = params.get("workspace", [])
            name, = params.get("name", [])
            folder, = params.get("folder", [""])
            force = params.get("force", ["0"])[0] in ("1", "true")
            rename = params.get("rename", ["0"])[0] in ("1", "true")
            workspace = self.server.workspaces[key]
            _check_name(name)
            if path == "/api/import/check":
                check = self._check(name, workspace, int(length), folder=folder)
                self._json(HTTPStatus.OK, check)
                return
            result = self._import(name, workspace, int(length), force=force, rename=rename, folder=folder)
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error) as exc:
            error = str(exc) if isinstance(exc, (AgentSyncError, OSError, sqlite3.Error)) else "Choose a report and a listed workspace."
            self._json(HTTPStatus.BAD_REQUEST, {"error": error})
            return
        self._json(HTTPStatus.OK, {
            "path": str(result.path), "copied": result.copied, "indexed": result.indexed,
            "index_error": result.index_error,
            "duplicate_of": str(result.duplicate_of) if result.duplicate_of else None,
            "match_kind": result.match_kind,
            "similarity": result.similarity,
        })

    def _stage_upload(self, directory: str, name: str, remaining: int) -> Path:
        source = Path(directory) / name
        with source.open("xb") as handle:
            while remaining:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    raise UsageError("The upload ended before the complete report arrived.")
                handle.write(chunk)
                remaining -= len(chunk)
        return source

    def _check(self, name: str, workspace: Path, remaining: int, *, folder: str = "") -> dict:
        with tempfile.TemporaryDirectory(prefix="moldarium-check-") as directory:
            source = self._stage_upload(directory, name, remaining)
            with self.server.import_lock:
                return check_report_collision(source, workspace, name=name, folder=folder)

    def _import(self, name: str, workspace: Path, remaining: int, *, force: bool = False, rename: bool = False, folder: str = ""):
        with tempfile.TemporaryDirectory(prefix="moldarium-report-") as directory:
            source = self._stage_upload(directory, name, remaining)
            with self.server.import_lock:
                return import_report(source, workspace, force=force, rename=rename, folder=folder)


def _check_name(name: str) -> None:
    if (
        not name or Path(name).suffix.lower() not in TEXT_TYPES + ARCHIVE_TYPES
        or any(ord(char) < 32 or char in '/\\:<>?"|*' for char in name)
        or name.endswith((".", " "))
    ):
        raise UsageError("Use a report filename with a supported extension and no path separators.")


def discover_workspaces(project: Path | None = None) -> tuple[list[Path], list[Path]]:
    """Return deduplicated (import_destinations, library_workspaces) roots."""
    if project is not None:
        root = resolve_workspace(project)
        return [root], [root]

    roots: list[Path] = []
    for candidate in research_destinations():
        try:
            root = resolve_workspace(candidate)
            if not auto_registration_enabled(root):
                continue
            roots.append(root)
        except (AgentSyncError, OSError, RuntimeError):
            continue

    library = list(roots)
    for workspace in load_workspaces():
        try:
            root = resolve_workspace(workspace.path)
            if not auto_registration_enabled(root):
                continue
            library.append(root)
        except (AgentSyncError, OSError, RuntimeError):
            continue

    return list(dict.fromkeys(roots)), list(dict.fromkeys(library))


def serve(project: Path | None = None) -> None:
    if os.environ.get("AGENT_SYNC_DB"):
        raise UsageError("Clear AGENT_SYNC_DB before opening the research importer.")
    roots, library = discover_workspaces(project)
    if not library:
        raise UsageError("Select an initialized workspace with --project PATH.")
    with ResearchServer(roots, library) as server:
        print(f"Open the Moldarium UI at {server.origin}/#{server.token}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
