"""Delegation for other local agents over MCP (TASK-007, architecture D28).

A stdio server: JSON-RPC 2.0, one message per line, UTF-8. It offers only
``list_models``, ``delegate`` and ``wait``, uses no network and applies the
same checks as the CLI. Only protocol messages reach stdout.
"""

from __future__ import annotations

import json
import math
import os
import shlex
import sys
import threading
from pathlib import Path

from . import __version__, completion, delegate
from .core import AgentSync
from .errors import DelegationError

PROTOCOL_VERSION = "2025-06-18"
# Not 2025-03-26: that version requires JSON-RPC batches.
SUPPORTED_VERSIONS = (PROTOCOL_VERSION, "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

MAX_WAIT = 270  # below the tool_timeout_sec of config_snippet()
DEFAULT_WAIT = 240
WAIT_POLL = 0.5  # also how long a cancellation can take

INSTRUCTIONS = (
    "AgentSync delegates a task file of a project to another coding agent: "
    "list_models, then delegate (only after the user approved), then wait for "
    "its report. A report is a claim, not proof.\n"
    "project is always the absolute path of the project directory. The task "
    "file must be inside it and say what may be changed, how to test and which "
    "handoff to write. delegate opens an interactive window on Windows; "
    "elsewhere it returns a command for the user to run. A timeout of wait "
    "means that there is no report yet. Review the handoff and the actual "
    "changes before accepting any result."
)

_PROJECT = {
    "type": "string",
    "description": "Absolute path of the existing project directory.",
}

TOOLS = (
    {
        "name": "list_models",
        "description": (
            "List the models that can be delegated to, their roles, the default "
            "model and whether each provider key is set (never its value)."
        ),
        "inputSchema": {
            "type": "object", "properties": {}, "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "delegate",
        "description": (
            "Start another coding agent on a task file of the project. Ask the "
            "user before calling this. It does not wait for the agent, and "
            "completion is not verified."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": _PROJECT,
                "task": {
                    "type": "string",
                    "description": "Task file: relative to the project, or "
                                   "absolute inside it.",
                },
                "model": {
                    "type": "string",
                    "description": "A model name from list_models.",
                },
            },
            "required": ["project", "task", "model"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False, "destructiveHint": True, "openWorldHint": True,
        },
    },
    {
        "name": "wait",
        "description": (
            "Block until the delegated agent reports, its session ends or the "
            "time limit passes (outcome timeout: call again to keep waiting). "
            "A report is the agent's own claim, not proof."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": _PROJECT,
                "delegation": {
                    "type": "string",
                    "description": "The delegation ID that delegate returned.",
                },
                "since": {
                    "type": "integer", "minimum": 0, "default": 0,
                    "description": "Ignore reports up to this event_id.",
                },
                "timeout_seconds": {
                    "type": "number", "minimum": 1, "maximum": MAX_WAIT,
                    "default": DEFAULT_WAIT,
                },
            },
            "required": ["project", "delegation"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
)
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}

_WAIT_NOTES = {
    "finished": (
        "This is the agent's own claim, not proof. Review the handoff and the "
        "actual changes. To wait for a later report, pass this event_id as since."
    ),
    "ended": "The session ended without a report. Check its changes.",
    "not_started": "The delegated session did not start.",
    "timeout": (
        "No report yet; the session may still be running. Call wait again to "
        "keep waiting."
    ),
}


# -- config.toml ------------------------------------------------------------


def _toml_string(value: str) -> str:
    # A JSON string is a TOML basic string, except that TOML also forbids a
    # raw DEL character.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def config_snippet() -> str:
    """The Codex config.toml table. Names of variables, never their values."""
    providers = delegate.load_providers()["providers"].values()
    names = [p["key_env"] for p in providers if not p.get("native")]
    # Without AGENT_SYNC_DELEGATED, Codex would drop the nesting guard (D24).
    names += ["CLAUDE_CODE_GIT_BASH_PATH", "AGENT_SYNC_DELEGATED"]
    args = ["-P", "-m", "agent_sync", "mcp"]
    return "\n".join([
        "# Add this to your ~/.codex/config.toml",
        "[mcp_servers.agent-sync]",
        f"command = {_toml_string(os.path.abspath(sys.executable))}",
        f"args = [{', '.join(map(_toml_string, args))}]",
        f"env_vars = [{', '.join(map(_toml_string, dict.fromkeys(names)))}]",
        "startup_timeout_sec = 30",
        "tool_timeout_sec = 300",
        "",
    ])


# -- tools ------------------------------------------------------------------


class _Cancelled(Exception):
    pass


class _Disconnected(Exception):
    """The output cannot be written any more."""


class _Cancellable:
    """What completion.wait uses of an AgentSync, ending when cancelled."""

    def __init__(self, sync: AgentSync, cancelled: threading.Event) -> None:
        self.db_path = sync.db_path
        self._sync = sync
        self._cancelled = cancelled

    def get_events(self, *, since: int):
        if self._cancelled.is_set():
            raise _Cancelled
        return self._sync.get_events(since=since)


def _check_arguments(schema: dict, arguments: dict) -> str | None:
    """The first violation of a tool's input schema, or None."""
    properties = schema["properties"]
    for name in arguments:
        if name not in properties:
            return f"unknown argument: {name}"
    for name in schema.get("required", ()):
        if name not in arguments:
            return f"missing argument: {name}"
    for name, value in arguments.items():
        rule = properties[name]
        if rule["type"] == "string":
            if not isinstance(value, str) or not value.strip():
                return f"{name} must be a non-empty string"
            continue
        kinds = (int,) if rule["type"] == "integer" else (int, float)
        low, high = rule.get("minimum", -math.inf), rule.get("maximum", math.inf)
        # Written so that NaN fails too; bool is not a number here.
        if type(value) not in kinds or not low <= value <= high:
            limits = f"at least {low}" if high == math.inf else f"from {low} to {high}"
            return f"{name} must be a {rule['type']} {limits}"
    return None


def _refuse_network_path(path: str) -> None:
    """Merely checking a network (UNC) path makes Windows contact that host."""
    if os.name == "nt" and path.replace("/", "\\").startswith("\\\\"):
        raise DelegationError(f"network and device paths are not supported: {path}")


def _project(path: str) -> str:
    _refuse_network_path(path)
    # The server's current directory means nothing, so no relative paths.
    if not Path(path).is_absolute():
        raise DelegationError(f"project must be an absolute path: {path}")
    if not Path(path).is_dir():
        raise DelegationError(f"project directory does not exist: {path}")
    return path


def _list_models(arguments: dict, cancelled: threading.Event) -> dict:
    return delegate.model_list()


def _delegate(arguments: dict, cancelled: threading.Event) -> dict:
    _refuse_network_path(arguments["task"])
    plan = delegate.prepare(
        arguments["task"], arguments["model"], _project(arguments["project"]),
        task_in_project=True,
    )
    result = delegate.launch(plan)
    result["verified"] = False
    if result["launched"]:
        note = "A window was opened. Completion is not verified."
    else:
        result["command_line"] = shlex.join(result["command"])
        note = (
            "Nothing was started. Ask the user to run command_line in a terminal "
            "that has the provider key. Completion is not verified."
        )
    if plan.delegation:
        note += " Use wait with this project and delegation to get the report."
    else:
        note += " Without 'agent-sync init' in the project, wait cannot be used."
    result["note"] = note
    return result


def _wait(arguments: dict, cancelled: threading.Event) -> dict:
    project = _project(arguments["project"])
    with AgentSync.open(Path(project)) as sync:
        outcome, event = completion.wait(
            _Cancellable(sync, cancelled), arguments["delegation"],
            since=arguments.get("since", 0),
            timeout=arguments.get("timeout_seconds", DEFAULT_WAIT),
            poll=WAIT_POLL,
        )
    return {
        "outcome": outcome,
        "event": event.to_json() if event else None,
        "note": _WAIT_NOTES[outcome],
    }


_HANDLERS = {"list_models": _list_models, "delegate": _delegate, "wait": _wait}


def _call_tool(name: str, arguments: dict, cancelled: threading.Event) -> dict:
    """A tools/call result. A failure is a result with isError, on one line."""
    try:
        document = _HANDLERS[name](arguments, cancelled)
        text, failed = json.dumps(document, ensure_ascii=False), False
    except _Cancelled:
        raise
    except Exception as exc:  # AgentSync, OS and sqlite errors, and the rest
        text = " ".join(str(exc).splitlines()) or type(exc).__name__
        failed = True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


# -- protocol ---------------------------------------------------------------


def _valid_id(value: object) -> bool:
    if type(value) is float:
        return math.isfinite(value)
    return type(value) in (str, int)


def _reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


class _Server:
    def __init__(self, writer) -> None:
        self._writer = writer
        self._write_lock = threading.Lock()
        # Running waits by request id: (thread, cancellation).
        self._waits: dict = {}

    def _send(self, message: dict) -> None:
        text = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False)
        try:
            data = text.encode("utf-8") + b"\n"
        except UnicodeEncodeError:
            # A lone surrogate: escape it, so that a request id stays the same.
            data = json.dumps({"jsonrpc": "2.0", **message}).encode("ascii") + b"\n"
        with self._write_lock:
            try:
                self._writer.write(data)
                self._writer.flush()
            except (OSError, ValueError) as exc:
                raise _Disconnected(exc) from exc

    def _reply(self, request_id, result: dict) -> None:
        self._send({"id": request_id, "result": result})

    def _error(self, request_id, code: int, message: str) -> None:
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    def handle_line(self, line: bytes) -> None:
        if not line.strip():
            return
        try:
            message = json.loads(
                line.decode("utf-8-sig"),  # D12
                parse_constant=_reject_constant,
            )
        except (ValueError, RecursionError):
            self._error(None, PARSE_ERROR, "parse error")
            return
        if not isinstance(message, dict):
            self._error(None, INVALID_REQUEST, "a message must be a JSON object")
            return
        request_id = message.get("id")
        echo = request_id if _valid_id(request_id) else None
        method = message.get("method")
        if "method" not in message and ("result" in message or "error" in message):
            return  # a response; this server sends no requests
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            self._error(echo, INVALID_REQUEST, "invalid request")
            return
        params = message.get("params", {})
        if "id" not in message:
            # A notification is never answered, and never starts anything.
            if method == "notifications/cancelled" and isinstance(params, dict):
                self._cancel(params.get("requestId"))
            return
        if echo is None:
            self._error(None, INVALID_REQUEST, "id must be a string or a number")
            return
        if not isinstance(params, dict):
            self._error(echo, INVALID_PARAMS, "params must be an object")
            return
        try:
            self._request(echo, method, params)
        except _Disconnected:
            raise
        except Exception as exc:
            self._error(echo, INTERNAL_ERROR, f"internal error: {type(exc).__name__}")

    def _request(self, request_id, method: str, params: dict) -> None:
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                self._error(request_id, INVALID_PARAMS, "protocolVersion is required")
                return
            self._reply(request_id, {
                "protocolVersion": (
                    version if version in SUPPORTED_VERSIONS else PROTOCOL_VERSION
                ),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-sync", "version": __version__},
                "instructions": INSTRUCTIONS,
            })
        elif method == "ping":
            self._reply(request_id, {})
        elif method == "tools/list":
            self._reply(request_id, {"tools": list(TOOLS)})
        elif method == "tools/call":
            self._tools_call(request_id, params)
        else:
            self._error(request_id, METHOD_NOT_FOUND, f"method not found: {method}")

    def _tools_call(self, request_id, params: dict) -> None:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in _SCHEMAS:
            self._error(request_id, INVALID_PARAMS, f"unknown tool: {name!r}")
            return
        if not isinstance(arguments, dict):
            self._error(request_id, INVALID_PARAMS, "arguments must be an object")
            return
        problem = _check_arguments(_SCHEMAS[name], arguments)
        if problem:
            self._error(request_id, INVALID_PARAMS, problem)
            return
        if name != "wait":
            self._reply(request_id, _call_tool(name, arguments, threading.Event()))
            return
        # Only wait blocks, so only wait gets a thread.
        if request_id in self._waits:
            self._error(request_id, INVALID_REQUEST, "this id is already in use")
            return
        cancelled = threading.Event()
        thread = threading.Thread(
            target=self._run_wait, args=(request_id, arguments, cancelled),
            daemon=True,
        )
        self._waits[request_id] = (thread, cancelled)
        thread.start()

    def _run_wait(self, request_id, arguments: dict, cancelled) -> None:
        try:
            result = _call_tool("wait", arguments, cancelled)
            # A cancelled request gets no response.
            if not cancelled.is_set():
                self._reply(request_id, result)
        except _Cancelled:
            pass
        except _Disconnected as exc:
            print(f"agent-sync mcp: cannot reply: {exc}", file=sys.stderr)
        finally:
            self._waits.pop(request_id, None)

    def _cancel(self, request_id) -> None:
        if _valid_id(request_id):
            entry = self._waits.get(request_id)
            if entry:
                entry[1].set()

    def close(self) -> None:
        running = list(self._waits.values())
        for _, cancelled in running:
            cancelled.set()
        for thread, _ in running:
            thread.join(5)


def serve(reader, writer) -> None:
    """Serve the binary streams until the input ends or the output is gone."""
    server = _Server(writer)
    try:
        while line := reader.readline():
            server.handle_line(line)
    except (_Disconnected, OSError) as exc:
        print(f"agent-sync mcp: connection lost: {exc}", file=sys.stderr)
    finally:
        server.close()


def _claim_stdio():
    """Keep the protocol streams to ourselves. Anything else that writes to
    stdout, child processes included, reaches stderr; stdin reads nothing. (On
    Windows a child that inherits a pipe which is being read can also hang.)"""
    sys.stdout.flush()
    read_fd, write_fd = os.dup(0), os.dup(1)  # not inheritable
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(read_fd, os.O_BINARY)
        msvcrt.setmode(write_fd, os.O_BINARY)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    try:
        os.dup2(2, 1)
    except OSError:
        os.dup2(null, 1)
    if null > 2:
        os.close(null)
    sys.stdout = sys.stderr or open(os.devnull, "w", encoding="utf-8")
    return os.fdopen(read_fd, "rb"), os.fdopen(write_fd, "wb")


def main() -> int:
    reader, writer = _claim_stdio()
    # Windows looks for git in the current directory before PATH, and a client
    # may start the server inside a project with a planted git.exe.
    os.chdir(os.path.expanduser("~"))
    try:
        serve(reader, writer)
    except KeyboardInterrupt:
        pass
    return 0
