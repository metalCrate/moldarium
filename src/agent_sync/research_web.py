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
from .workspace_registry import auto_registration_enabled, load_workspaces
from .research_import import (
    ARCHIVE_TYPES, TEXT_TYPES, import_report, research_destinations, resolve_workspace,
)

MAX_UPLOAD_BYTES = 32 * 1024 * 1024
_ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/library": ("library.html", "text/html"),
    "/library.js": ("library.js", "text/javascript"),
    "/library.css": ("library.css", "text/css"),
}
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


class ResearchServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, workspaces: list[Path], library: list[Path] | None = None) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.workspaces = {str(number): path for number, path in enumerate(workspaces)}
        self.library = dict(enumerate(workspaces if library is None else library))
        self.token = secrets.token_urlsafe(32)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.import_lock = Lock()


class _Handler(BaseHTTPRequestHandler):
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

    def _authorized(self) -> bool:
        token = self.headers.get("X-Moldarium-Import", "").encode("latin-1")
        return secrets.compare_digest(token, self.server.token.encode("ascii"))

    def do_GET(self) -> None:
        if self.headers.get("Host") != self.server.host:
            self._json(HTTPStatus.FORBIDDEN, {"error": "Open the localhost URL printed by Moldarium."})
            return
        if self.path.partition("?")[0] == "/api/library":
            self._library()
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
                {"id": key, "name": path.name, "path": str(path)}
                for key, path in self.server.library.items()
            ]})
            return
        try:
            params = parse_qs(self.path.partition("?")[2], max_num_fields=2, strict_parsing=True)
            key, = params.pop("workspace")
            root = self.server.library[int(key)]
            with AgentSync.open_readonly(root) as sync:
                if sync.schema_version() != SCHEMA_VERSION:
                    raise UsageError("This workspace uses an incompatible database version.")
                if params:
                    record, = params["record"]
                    result = {"history": [r.to_json() for r in sync.knowledge_history(record, latest=50)]}
                else:
                    directory = root / "Docs" / "Reports"
                    reports = []
                    if directory.resolve() == directory and directory.is_dir():
                        reports = sorted(
                            path.relative_to(root).as_posix() for path in directory.iterdir()
                            if path.suffix.lower() in TEXT_TYPES + ARCHIVE_TYPES
                            and path.resolve() == path and path.is_file()
                        )
                    result = {"reports": reports, "records": [
                        r.to_json() for r in sync.list_knowledge(include_inactive=True)
                    ]}
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "This workspace or record could not be read."})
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
        if path != "/api/import":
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
            params = parse_qs(query, max_num_fields=2)
            key, = params.get("workspace", [])
            name, = params.get("name", [])
            workspace = self.server.workspaces[key]
            _check_name(name)
            result = self._import(name, workspace, int(length))
        except (ValueError, KeyError, AgentSyncError, OSError, RuntimeError, sqlite3.Error) as exc:
            error = str(exc) if isinstance(exc, (AgentSyncError, OSError, sqlite3.Error)) else "Choose a report and a listed workspace."
            self._json(HTTPStatus.BAD_REQUEST, {"error": error})
            return
        self._json(HTTPStatus.OK, {
            "path": str(result.path), "copied": result.copied, "indexed": result.indexed,
            "index_error": result.index_error,
        })

    def _import(self, name: str, workspace: Path, remaining: int):
        with tempfile.TemporaryDirectory(prefix="moldarium-report-") as directory:
            source = Path(directory) / name
            with source.open("xb") as handle:
                while remaining:
                    chunk = self.rfile.read(min(remaining, 64 * 1024))
                    if not chunk:
                        raise UsageError("The upload ended before the complete report arrived.")
                    handle.write(chunk)
                    remaining -= len(chunk)
            with self.server.import_lock:
                return import_report(source, workspace)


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
        print(f"Open the research importer at {server.origin}/#{server.token}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
