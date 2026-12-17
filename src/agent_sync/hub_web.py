"""Loopback-only read-only web hub server (TASK-011A; PLAN-003 W1/W2, D29).

Serves fixed bundled assets (``data/web/index.html``, ``app.css``, ``app.js``)
and two read-only JSON APIs on 127.0.0.1 — nothing else. Standard library
only; no outbound calls, no writes, no CORS, GET only. Every request is
checked against a strict Host allowlist and a same-origin Origin check
(anti-DNS-rebinding); responses carry a restrictive CSP. All data comes from
``hub.web_overview`` / ``hub.history_page`` (bounded, parameterized reads via
``AgentSync.open_readonly``); agent-authored text is control-character-stripped
there and must reach the DOM only through ``textContent`` in the bundled page.

Routes (fixed; no filesystem lookup from browser input):

- ``GET /``            -> index.html
- ``GET /app.css``     -> app.css
- ``GET /app.js``      -> app.js
- ``GET /api/overview``-> ``{"projects": [...]}`` (bounded hub rows)
- ``GET /api/history?project=&kind=tasks|sessions|events&q=&cursor=&limit=``
                         -> ``{"items": [...], "next_cursor": ...}``
- ``GET /api/transcript?project=&delegation=&limit=``
                         -> ``{"available", "reason", "messages": [...]}`` the
  newest messages of one delegation's Claude session (D33), read on demand
- ``GET /api/prompts``  -> ``{"items": [...]}`` pending agent prompts (D32)
- ``POST /api/prompts/answer`` body ``{"id", "behavior": allow|deny|console,
  "message"?, "answers"?}`` -> ``{"ok": true}``; the only write the hub
  makes (D32): one small answer file for a pending request, never the
  project database. Requires the token header, a same-origin ``Origin``
  and ``Content-Type: application/json`` (so a cross-site form cannot post).

API errors are ``{"error": "message"}`` with 400 (malformed input), 401
(missing/invalid hub token), 403 (Host/Origin), 404 (unknown
route/project/asset), 405 (non-GET), 503 (unavailable database) or 500.
The cursor is opaque: base64url of a small JSON keyset payload bound to
its history kind; event cursors are bounded to the SQLite INTEGER range.

TASK-011D: loopback alone grants no API access. Every server run generates
a fresh secret, printed in the launch URL's fragment (``#t=...``). The
bundled page reads it from the fragment and sends it as the
``X-AgentSync-Token`` header on ``/api/*`` requests; the token never
appears in HTTP request URLs, server logs or API responses. Static assets
stay open so the page can bootstrap. Host/Origin checks are unchanged.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import secrets
import sqlite3
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlsplit

from . import hub, prompts
from .core import PAGE_LIMIT_MAX
from .errors import AgentSyncError, DatabaseError, ValidationError

HOST_ALLOWLIST = ("127.0.0.1", "localhost")
TOKEN_HEADER = "X-AgentSync-Token"
# Largest integer SQLite can bind (SQLITE_MAX_INTEGER); a wider cursor
# would raise OverflowError inside sqlite3 instead of a clean 400.
SQLITE_INT_MAX = 2**63 - 1
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/prompts.css": ("prompts.css", "text/css; charset=utf-8"),
    "/prompts.js": ("prompts.js", "text/javascript; charset=utf-8"),
}
MAX_BODY_BYTES = 32768  # an answer is small; refuse anything larger
DEFAULT_PAGE_LIMIT = 25
MAX_URI_CHARS = 4096
MAX_QUERY_FIELDS = 16
MAX_CURSOR_CHARS = 512


def _asset_bytes(name: str) -> bytes:
    """A bundled web asset, loaded from the package (source tree or wheel).
    Only the fixed names in ASSETS are ever requested."""
    return (
        resources.files("agent_sync")
        .joinpath("data", "web", name)
        .read_bytes()
    )


# ---------------------------------------------------------------------------
# Opaque keyset cursors (never OFFSET; the payload is bound to its kind)
# ---------------------------------------------------------------------------


def _encode_cursor(kind: str, before) -> str:
    payload = json.dumps(
        {"kind": kind, "before": before},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(kind: str, token: str):
    if not token or len(token) > MAX_CURSOR_CHARS:
        raise ValidationError("cursor", "must be a non-empty opaque token")
    padded = token + "=" * (-len(token) % 4)
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        )
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise ValidationError("cursor", "malformed cursor") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != kind
        or "before" not in payload
    ):
        raise ValidationError("cursor", "cursor does not match this history kind")
    before = payload["before"]
    if kind == "sessions":
        if (
            not isinstance(before, list)
            or len(before) != 2
            or not all(isinstance(x, str) and x for x in before)
        ):
            raise ValidationError("cursor", "malformed session cursor")
        return tuple(before)
    if (
        not isinstance(before, int)
        or isinstance(before, bool)
        or not 0 <= before <= SQLITE_INT_MAX
    ):
        raise ValidationError("cursor", "malformed event cursor")
    return before


# ---------------------------------------------------------------------------
# HTTP handler: fixed routes, strict Host/Origin, JSON errors, no CORS
# ---------------------------------------------------------------------------


class HubReadRoutes:
    """Bounded JSON reads shared by both authenticated hub surfaces."""

    def _query_params(self, query: str) -> dict:
        try:
            parsed = parse_qs(
                query,
                strict_parsing=True,
                keep_blank_values=True,
                max_num_fields=MAX_QUERY_FIELDS,
            )
        except ValueError as exc:
            raise ValidationError("query", "malformed query string") from exc
        # Deterministic first-wins for repeated keys; unknown keys ignored.
        return {key: values[0] for key, values in parsed.items()}

    def _api_overview(self) -> None:
        try:
            document = self.server.overview()
        except (AgentSyncError, sqlite3.Error, OSError, ValueError) as exc:
            self._send_error_json(500, str(exc))
            return
        self._send_json(200, document)

    def _api_handoff(self, query: str) -> None:
        from . import review_runner

        try:
            params = self._query_params(query)
            project_id = params.get("project")
            rel_path = params.get("path")
            if not project_id or not rel_path:
                raise ValidationError("handoff", "project and path are required")
            project = next(
                (p for p in hub.project_index(self.server.roots, cache=self.server.cache) if p["id"] == project_id),
                None,
            )
            if project is None:
                self._send_error_json(404, "unknown project")
                return
            content = review_runner.read_handoff(project["root"], rel_path)
        except ValidationError as exc:
            self._send_error_json(400, str(exc))
            return
        except (ValueError, OSError) as exc:
            self._send_error_json(404, str(exc))
            return
        self._send_json(200, {"path": rel_path, "content": content})

    def _api_history(self, query: str) -> None:
        try:
            params = self._query_params(query)
            project_id = params.get("project")
            if not project_id:
                raise ValidationError("project", "required")
            kind = params.get("kind")
            if kind not in hub.HISTORY_KINDS:
                raise ValidationError(
                    "kind", "must be one of: " + ", ".join(hub.HISTORY_KINDS)
                )
            q = params.get("q") or None  # a blank search box means no filter
            limit_text = params.get("limit", str(DEFAULT_PAGE_LIMIT))
            if not limit_text.isdigit() or len(limit_text) > 4:
                raise ValidationError("limit", "must be a positive integer")
            limit = int(limit_text)
            if not 1 <= limit <= PAGE_LIMIT_MAX:
                raise ValidationError(
                    "limit", f"must be between 1 and {PAGE_LIMIT_MAX}"
                )
            before = None
            cursor = params.get("cursor")
            if cursor:
                before = _decode_cursor(kind, cursor)
            project = next(
                (
                    p
                    for p in hub.project_index(
                        self.server.roots, cache=self.server.cache
                    )
                    if p["id"] == project_id
                ),
                None,
            )
            if project is None:
                self._send_error_json(404, "unknown project")
                return
            page = hub.history_page(
                project, kind, q=q, before=before, limit=limit
            )
            next_cursor = (
                _encode_cursor(kind, page["next_before"])
                if page["next_before"] is not None
                else None
            )
            self._send_json(
                200, {"items": page["items"], "next_cursor": next_cursor}
            )
        except ValidationError as exc:
            self._send_error_json(400, str(exc))
        except (DatabaseError, sqlite3.Error, OSError) as exc:
            self._send_error_json(503, str(exc))
        except AgentSyncError as exc:
            self._send_error_json(500, str(exc))
        except (ValueError, TypeError, KeyError, OverflowError):
            # OverflowError is defense in depth: _decode_cursor already
            # bounds event cursors to the SQLite INTEGER range.
            self._send_error_json(400, "malformed request")

    def _api_transcript(self, query: str) -> None:
        try:
            params = self._query_params(query)
            project_id = params.get("project")
            delegation = params.get("delegation")
            if not project_id:
                raise ValidationError("project", "required")
            if not delegation:
                raise ValidationError("delegation", "required")
            limit_text = params.get("limit", "20")
            if not limit_text.isdigit() or len(limit_text) > 3:
                raise ValidationError("limit", "must be a positive integer")
            limit = int(limit_text)
            if not 1 <= limit <= 40:
                raise ValidationError("limit", "must be between 1 and 40")
            project = next(
                (
                    p
                    for p in hub.project_index(
                        self.server.roots, cache=self.server.cache
                    )
                    if p["id"] == project_id
                ),
                None,
            )
            if project is None:
                self._send_error_json(404, "unknown project")
                return
            self._send_json(
                200, hub.delegation_messages(project, delegation, limit=limit)
            )
        except ValidationError as exc:
            self._send_error_json(400, str(exc))
        except (DatabaseError, sqlite3.Error, OSError) as exc:
            self._send_error_json(503, str(exc))
        except AgentSyncError as exc:
            self._send_error_json(500, str(exc))
        except (ValueError, TypeError, KeyError, OverflowError):
            self._send_error_json(400, "malformed request")

class _HubHandler(HubReadRoutes, BaseHTTPRequestHandler):
    server_version = "AgentSyncHub"
    sys_version = ""
    protocol_version = "HTTP/1.1"  # every response carries Content-Length
    timeout = 30  # drop idle keep-alive connections

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass  # a dashboard poller must not spam the terminal

    # -- responses ----------------------------------------------------------

    def _send_json(self, status: int, document: dict) -> None:
        body = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": hub._safe_text(message)})

    # -- request guards ------------------------------------------------------

    def _guard(self) -> bool:
        """Strict Host allowlist + same-origin Origin check. The hostname
        allowlist is the DNS-rebinding defense: a foreign name that resolves
        to 127.0.0.1 still sends its own Host header and is rejected."""
        port = self.server.server_port
        host = self.headers.get("Host")
        if not host or len(host) > 256:
            self._send_error_json(403, "missing or malformed Host header")
            return False
        hostname, sep, port_text = host.rpartition(":")
        if not sep:
            hostname, port_text = host, ""
        if hostname.lower() not in HOST_ALLOWLIST:
            self._send_error_json(403, "Host not allowed")
            return False
        if port_text and (
            not port_text.isdigit() or int(port_text) != port
        ):
            self._send_error_json(403, "Host port does not match this server")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in (
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        ):
            self._send_error_json(403, "foreign Origin")
            return False
        return True

    def _token_ok(self) -> bool:
        """Fresh per-server secret (TASK-011D): loopback alone grants no
        API access. The browser bootstraps it from the launch URL fragment
        and sends it as a header — never in a request URL, log or response.
        Compared in constant time; the token is never echoed back."""
        supplied = self.headers.get(TOKEN_HEADER) or ""
        return supplied.isascii() and hmac.compare_digest(
            supplied, self.server.token
        )

    # -- routes --------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._guard():
            return
        if len(self.path) > MAX_URI_CHARS:
            self._send_error_json(414, "request URI too long")
            return
        try:
            parts = urlsplit(self.path)
        except ValueError:
            self._send_error_json(400, "malformed request URI")
            return
        path = parts.path  # never unquoted: no filesystem lookup from input
        if path.startswith("/api/") and not self._token_ok():
            self._send_error_json(
                401,
                "missing or invalid hub token; open the full URL printed "
                "by 'agent-sync hub --serve' (it carries the token)",
            )
            return
        if path in ASSETS:
            self._serve_asset(path)
        elif path == "/api/overview":
            self._api_overview()
        elif path == "/api/history":
            self._api_history(parts.query)
        elif path == "/api/transcript":
            self._api_transcript(parts.query)
        elif path == "/api/prompts":
            self._api_prompts()
        elif path == "/api/handoff":
            self._api_handoff(parts.query)
        else:
            self._send_error_json(404, "not found")

    def _serve_asset(self, path: str) -> None:
        name, content_type = ASSETS[path]
        try:
            body = _asset_bytes(name)
        except (OSError, ValueError):
            # The frontend bundle ships separately (TASK-011B); a missing
            # asset is a clean 404, never a traceback or a directory listing.
            self._send_error_json(404, f"asset not bundled: {name}")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _prompt_roots(self) -> list:
        from pathlib import Path

        seen: list = []
        for project in hub.project_index(
            self.server.roots, cache=self.server.cache
        ):
            for root in project.get("roots") or [project["root"]]:
                path = Path(root)
                if path not in seen:
                    seen.append(path)
        return seen

    def _api_prompts(self) -> None:
        if self.server.heartbeat is None:
            self._send_json(200, {"items": []})
            return
        try:
            items = prompts.list_pending(self._prompt_roots())
        except (AgentSyncError, sqlite3.Error, OSError, ValueError) as exc:
            self._send_error_json(500, str(exc))
            return
        self._send_json(200, {"items": items})

    def do_POST(self) -> None:
        if not self._guard():
            return
        path = urlsplit(self.path).path if len(self.path) <= MAX_URI_CHARS else ""
        if path != "/api/prompts/answer" or self.server.heartbeat is None:
            self._reject_method(guarded=True)
            return
        if not self._token_ok():
            self._send_error_json(401, "missing or invalid hub token")
            return
        # A browser always sends Origin on POST; require it so that only the
        # bundled page (same origin, checked by _guard) can write.
        if self.headers.get("Origin") is None:
            self._send_error_json(403, "Origin required")
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send_error_json(415, "Content-Type must be application/json")
            return
        length_text = self.headers.get("Content-Length") or ""
        if not length_text.isdigit() or int(length_text) > MAX_BODY_BYTES:
            self._send_error_json(400, "missing or oversized body")
            return
        try:
            body = json.loads(self.rfile.read(int(length_text)).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("body must be an object")
            found = prompts.answer(self._prompt_roots(), body.get("id"), body)
        except prompts.AnswerError as exc:
            self._send_error_json(400, str(exc))
            return
        except (ValueError, UnicodeDecodeError):
            self._send_error_json(400, "malformed JSON body")
            return
        except (AgentSyncError, sqlite3.Error, OSError) as exc:
            self._send_error_json(500, str(exc))
            return
        if not found:
            self._send_error_json(404, "no such pending prompt (already answered?)")
            return
        self._send_json(200, {"ok": True})

    # -- everything else is refused ------------------------------------------

    def _reject_method(self, guarded: bool = False) -> None:
        if not guarded and not self._guard():
            return
        self.send_response(405)
        self.send_header("Allow", "GET")
        body = json.dumps({"error": "method not allowed"}).encode("utf-8")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_OPTIONS = _reject_method

    def do_HEAD(self) -> None:
        if not self._guard():
            return
        self.send_response(405)
        self.send_header("Allow", "GET")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True


def close_web_cache(cache: dict | None) -> None:
    # A standalone history request can still be resolving roots during shutdown.
    for entry in list((cache or {}).values()):
        if isinstance(entry, hub._WebLockDiscovery):
            entry.close()


class HubServer(ThreadingHTTPServer):
    """127.0.0.1 only. ``allow_reuse_address`` stays False so a fixed --port
    that is taken fails loudly instead of sharing/hijacking the bind
    (SO_REUSEADDR semantics differ on Windows). Each request opens its own
    read-only connection; the shared cache holds immutable Event objects
    keyed by normcased database path + revision, the resolved project
    groups (refreshed when roots or AGENT_SYNC_DB change) and final
    delegation lock states (TASK-011D)."""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, roots, port: int = 0, *, prompt_relay: bool = True) -> None:
        self.roots = list(roots)
        self.cache: dict | None = {}
        self._overview_lock = threading.Lock()
        # Fresh per-server secret (TASK-011D): never reused across runs,
        # never sent in a request URL, never logged, never in a response.
        self.token = secrets.token_urlsafe(32)
        # Before the bind: a failed bind calls server_close().
        self.heartbeat = prompts.Heartbeat() if prompt_relay else None
        super().__init__(("127.0.0.1", port), _HubHandler)

    def overview(self) -> dict:
        with self._overview_lock:
            return hub.web_overview(self.roots, cache=self.cache)

    def server_close(self) -> None:
        if self.heartbeat is not None:
            self.heartbeat.stop()
        super().server_close()
        with self._overview_lock:
            cache, self.cache = self.cache, None
            close_web_cache(cache)


def serve(
    roots, *, port: int = 0, open_browser: bool = True, prompt_relay: bool = True,
) -> int:
    """Run the read-only web hub until Ctrl+C; exits 0 like ``hub --watch``.
    Port 0 asks the OS for a free port; the actual URL is always printed."""
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        raise ValidationError("port", "must be an integer between 0 and 65535")
    try:
        server = HubServer(roots, port, prompt_relay=prompt_relay)
    except OSError as exc:
        raise AgentSyncError(f"cannot bind 127.0.0.1:{port}: {exc}") from exc
    # The token rides in the URL fragment: fragments are never sent to the
    # server (not in request URLs, logs or Referer); the bundled page reads
    # it and attaches it as the X-AgentSync-Token header on /api/* calls.
    url = f"http://127.0.0.1:{server.server_port}/#t={server.token}"
    program = "AgentSync" if prompt_relay else "Moldarium"
    print(f"{program} web hub (read-only): {url}", flush=True)
    print(
        "The #t= fragment is this run's access token; keep the URL private.",
        flush=True,
    )
    print("Ctrl+C stops the server.", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except (OSError, webbrowser.Error):
            pass  # a missing browser never kills the server
    if server.heartbeat is not None:
        server.heartbeat.start()  # delegated agents may now ask this hub (D32)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
