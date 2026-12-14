"""The stdio MCP server and the Codex skill (TASK-007, architecture D28).

Reuses the fake home, fake claude, fake key and secret guards of
test_delegate. PATH holds only the fake claude and system directories, so no
real claude can be found, and no test opens a visible window.
"""

from __future__ import annotations

import io
import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import types
from pathlib import Path

import pytest

from agent_sync import completion, delegate, mcp_server


@pytest.fixture(autouse=True)
def _disable_search_telemetry(monkeypatch, no_real_secrets):
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    monkeypatch.setenv("AGENT_SYNC_LEGACY_DELEGATION", "1")


def test_legacy_delegation_is_hidden_by_default(monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_LEGACY_DELEGATION", raising=False)
    server = mcp_server._Server(None)
    assert {"list_models", "delegate", "wait"}.isdisjoint(server._schemas)
    assert "context" in server._schemas


from agent_sync.core import AgentSync
from agent_sync.errors import DelegationError
from test_delegate import (  # noqa: F401  (fixtures; no_real_secrets is autouse)
    DEFAULT_MODEL,
    FAKE_KEY,
    IS_WINDOWS,
    SRC,
    _clean_env,
    assert_no_key_plaintext,
    bin_dir,
    home,
    no_real_secrets,
    proj,
    read_record,
    record_path,
    scan_files_for_key,
    shipped_config,
    wait_for,
    write_trust,
    write_user_providers,
)

TASK = "Docs/Tasks/TASK-TEST.md"
ID = "0123456789ab"


def request(method, params=None, id=1):
    message = {"jsonrpc": "2.0", "id": id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def call(name, arguments=None, id=1):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return request("tools/call", params, id)


def encode(message) -> bytes:
    if isinstance(message, bytes):
        return message + b"\n"
    return json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"


def talk(*messages) -> list[dict]:
    """Serve the messages in this process (no wait: it would be cancelled)."""
    out = io.BytesIO()
    mcp_server.serve(io.BytesIO(b"".join(map(encode, messages))), out)
    return parse_lines(out.getvalue())


def parse_lines(raw: bytes) -> list[dict]:
    """Every line must be a JSON-RPC response."""
    assert not raw or raw.endswith(b"\n")
    replies = []
    for line in raw.split(b"\n")[:-1]:
        reply = json.loads(line.decode("utf-8"))
        assert reply["jsonrpc"] == "2.0" and "id" in reply
        assert ("result" in reply) != ("error" in reply)
        replies.append(reply)
    return replies


def document(reply) -> dict:
    result = reply["result"]
    assert result["isError"] is False, result
    assert [c["type"] for c in result["content"]] == ["text"]
    return json.loads(result["content"][0]["text"])


def failure(reply) -> str:
    result = reply["result"]
    assert result["isError"] is True, result
    text = result["content"][0]["text"]
    assert "\n" not in text and "Traceback" not in text
    return text


class Client:
    """The server as a subprocess, spoken to over real pipes."""

    def __init__(self, command, env, cwd):
        self.process = subprocess.Popen(
            command, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.raw = b""
        self.errors = b""
        self._lines: queue.Queue = queue.Queue()
        self._threads = [
            threading.Thread(target=self._read_out, daemon=True),
            threading.Thread(target=self._read_err, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _read_out(self):
        for line in iter(self.process.stdout.readline, b""):
            self.raw += line
            self._lines.put(line)
        self._lines.put(None)

    def _read_err(self):
        for line in iter(self.process.stderr.readline, b""):
            self.errors += line

    def send(self, message):
        self.process.stdin.write(encode(message))
        self.process.stdin.flush()

    def receive(self, timeout=60) -> dict:
        line = self._lines.get(timeout=timeout)
        assert line is not None, self.errors.decode("utf-8", "replace")
        return parse_lines(line)[0]

    def ask(self, message, timeout=60) -> dict:
        self.send(message)
        reply = self.receive(timeout)
        assert reply["id"] == message["id"]
        return reply

    def close(self, timeout=30) -> int:
        """End the input; the output must end too."""
        self.process.stdin.close()
        code = self.process.wait(timeout)
        for thread in self._threads:
            thread.join(timeout)
            assert not thread.is_alive(), "a pipe of the server is still open"
        parse_lines(self.raw)
        return code

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(30)


@pytest.fixture
def server_env(home, bin_dir, record_path):
    env = _clean_env()
    env["AGENT_SYNC_LEGACY_DELEGATION"] = "1"
    env["USERPROFILE"] = env["HOME"] = str(home)
    env["PYTHONPATH"] = str(SRC)
    system = (
        [os.path.join(os.environ["SYSTEMROOT"], "System32")] if IS_WINDOWS
        else ["/usr/bin", "/bin"]
    )
    env["PATH"] = os.pathsep.join([str(bin_dir), *system])
    env["FAKE_CLAUDE_RECORD"] = str(record_path)
    env["QWENCLOUD_API_KEY"] = FAKE_KEY
    return env


@pytest.fixture
def start(server_env, tmp_path):
    """Start a server in a directory that has nothing to do with the project."""
    clients = []
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def make(code=None, env_extra=None):
        command = (
            [sys.executable, "-c", code] if code
            else [sys.executable, "-P", "-m", "agent_sync", "mcp"]
        )
        client = Client(command, {**server_env, **(env_extra or {})}, elsewhere)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.kill()


# A server whose launches are recorded instead of executed.
NO_LAUNCH = r'''
import sys
from agent_sync import cli, delegate

class Recorded:
    pid = 4242
    def __init__(self, args, **kwargs):
        print("LAUNCHED", kwargs.get("creationflags"), file=sys.stderr, flush=True)

real = delegate.subprocess.Popen

def popen(args, **kwargs):
    if "--here" in args:
        return Recorded(args, **kwargs)
    return real(args, **kwargs)

delegate.subprocess.Popen = popen
sys.exit(cli.main(["mcp"]))
'''

# A real new console, but hidden.
HIDDEN_WINDOW = r'''
import subprocess, sys
from agent_sync import cli

real = subprocess.Popen

class Hidden(real):
    def __init__(self, args, **kwargs):
        if "--here" in args:
            info = subprocess.STARTUPINFO()
            info.dwFlags = subprocess.STARTF_USESHOWWINDOW
            info.wShowWindow = subprocess.SW_HIDE
            kwargs["startupinfo"] = info
        super().__init__(args, **kwargs)

subprocess.Popen = Hidden
sys.exit(cli.main(["mcp"]))
'''


def initialize(version="2025-06-18", id=0):
    return request("initialize", {
        "protocolVersion": version, "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    }, id)


class TestSession:
    def test_every_method_and_tool_over_pipes(self, start, home, proj):
        write_trust(home, proj)
        client = start(NO_LAUNCH)
        init = client.ask(initialize())["result"]
        assert init["protocolVersion"] == "2025-06-18"
        assert init["capabilities"] == {"tools": {}}
        assert init["serverInfo"]["name"] == "agent-sync"
        first = init["instructions"].splitlines()[0]
        assert 0 < len(first) <= 250 and "delegate" in first
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert client.ask(request("ping", id=1))["result"] == {}

        tools = client.ask(request("tools/list", {}, 2))["result"]["tools"]
        tools = {tool["name"]: tool for tool in tools}
        assert set(tools) == {
            "list_models", "delegate", "wait",
            "knowledge_search", "knowledge_get", "context",
        }
        read_only = {"readOnlyHint": True, "openWorldHint": False}
        for name in ("list_models", "wait", "knowledge_search",
                     "knowledge_get", "context"):
            assert tools[name]["annotations"] == read_only
        assert tools["delegate"]["annotations"] == {
            "readOnlyHint": False, "destructiveHint": True, "openWorldHint": True,
        }
        for tool in tools.values():
            assert tool["inputSchema"]["additionalProperties"] is False
        assert tools["delegate"]["inputSchema"]["required"] == [
            "project", "task", "model",
        ]

        listing = document(client.ask(call("list_models", id=3)))
        assert listing["default_model"] == DEFAULT_MODEL
        entry = next(e for e in listing["models"] if e["model"] == DEFAULT_MODEL)
        assert entry["key_set"] is True and entry["key_env"] == "QWENCLOUD_API_KEY"

        result = document(client.ask(call(
            "delegate", {"project": str(proj), "task": TASK, "model": "qwen4-max"}, 4,
        )))
        assert result["task"] == TASK and result["model"] == "qwen4-max"
        assert result["project"] == str(proj.resolve())
        assert result["verified"] is False and "not verified" in result["note"]
        assert result["launched"] is IS_WINDOWS
        delegation = completion.check_id(result["delegation"])

        waiting = {"project": str(proj), "delegation": delegation, "timeout_seconds": 1}
        outcome = document(client.ask(call("wait", waiting, "w1")))
        assert outcome["outcome"] == "timeout" and outcome["event"] is None
        assert "again" in outcome["note"]
        assert "agent-sync wait" in outcome["note"]  # the zero-token option

        with AgentSync.open(proj) as sync:
            event = sync.publish_event({
                "type": "task_completed", "summary": "Fertig \u2713 \u2028 done",
                "references": [TASK, f"delegation:{delegation}"],
            }).event
        outcome = document(client.ask(call("wait", waiting, "w2")))
        assert outcome["outcome"] == "finished"
        assert outcome["event"] == event.to_json()
        assert "claim" in outcome["note"] and "not proof" in outcome["note"]
        outcome = document(client.ask(
            call("wait", {**waiting, "since": event.event_id}, "w3")
        ))
        assert outcome["outcome"] == "timeout"

        assert client.close() == 0
        assert client.errors.count(b"LAUNCHED") == (1 if IS_WINDOWS else 0)
        assert_no_key_plaintext(
            client.raw.decode("utf-8"), client.errors.decode("utf-8", "replace")
        )

    def test_plain_server_entry_point(self, start):
        client = start()
        client.ask(initialize())
        assert document(client.ask(call("list_models", {}, 1)))["models"]
        assert client.close() == 0
        assert client.errors == b""

    def test_nothing_else_reaches_stdout(self, start):
        code = r'''
import os, subprocess, sys
from agent_sync import cli, delegate

real = delegate.model_list

def noisy():
    print("from print")
    sys.__stdout__.write("from the original stdout\n")
    sys.__stdout__.flush()
    os.write(1, b"from the descriptor\n")
    subprocess.run([sys.executable, "-c",
                    "import sys; print('from a child', repr(sys.stdin.read()))"])
    print("read here:", repr(sys.stdin.read()))
    return real()

delegate.model_list = noisy
sys.exit(cli.main(["mcp"]))
'''
        client = start(code)
        assert document(client.ask(call("list_models", id=1)))["models"]
        assert client.ask(request("ping", id=2))["result"] == {}
        assert client.close() == 0
        errors = client.errors.decode("utf-8", "replace")
        for text in ("from print", "from the original stdout",
                     "from the descriptor", "from a child ''", "read here: ''"):
            assert text in errors


class TestProtocol:
    @pytest.mark.parametrize("asked,answered", [
        ("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"),
        ("2025-03-26", "2025-06-18"), ("2099-01-01", "2025-06-18"),
    ])
    def test_versions(self, asked, answered):
        reply = talk(initialize(version=asked))[0]
        assert reply["result"]["protocolVersion"] == answered

    @pytest.mark.parametrize("line,code", [
        (b"{not json", -32700),
        (b"\xff\xfe", -32700),
        (b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}', -32700),
        (b"[" * 100000, -32700),
        (b'{"id":' + b"9" * 5000 + b"}", -32700),
        (b"[]", -32600),
        (b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]', -32600),
        (b'"ping"', -32600),
        (b"null", -32600),
        (b"{}", -32600),
        (b'{"jsonrpc":"1.0","id":1,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":1,"method":5}', -32600),
        (b'{"jsonrpc":"2.0","id":null,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":true,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":[1],"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":1e999,"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}', -32602),
        (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":null}', -32602),
        (b'{"jsonrpc":"2.0","id":1,"method":"initialize"}', -32602),
        (b'{"jsonrpc":"2.0","id":1,"method":"server/discover"}', -32601),
        (b'{"jsonrpc":"2.0","id":1,"method":"resources/list"}', -32601),
    ], ids=lambda value: repr(value[:60]) if isinstance(value, bytes) else None)
    def test_bad_input_is_answered_and_survived(self, line, code):
        bad, after = talk(line, request("ping", id="after"))
        assert bad["error"]["code"] == code
        assert after == {"jsonrpc": "2.0", "id": "after", "result": {}}

    def test_ignored_messages(self):
        replies = talk(
            b"", b"   ",
            {"jsonrpc": "2.0", "method": "notifications/unknown"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": 3},
            {"jsonrpc": "2.0", "method": "notifications/cancelled",
             "params": {"requestId": [1]}},
            {"jsonrpc": "2.0", "id": 9, "result": {}},
            request("ping", id="last"),
        )
        assert [r["id"] for r in replies] == ["last"]

    def test_notification_never_launches(self, monkeypatch, proj):
        monkeypatch.setattr(delegate, "prepare", pytest.fail)
        message = call("delegate", {"project": str(proj), "task": TASK, "model": "opus"})
        del message["id"]
        assert talk(message) == []

    def test_bom_and_crlf_tolerated(self):
        line = b"\xef\xbb\xbf" + json.dumps(request("ping")).encode() + b"\r"
        assert talk(line)[0]["result"] == {}

    def test_lone_surrogate_gives_valid_utf8(self):
        line = b'{"jsonrpc":"2.0","id":"\\ud800","method":"\\udfff"}'
        reply = talk(line)[0]
        assert reply["error"]["code"] == -32601
        assert reply["id"] == chr(0xD800)

    @pytest.mark.skipif(os.name != "nt", reason="UNC paths are Windows paths")
    @pytest.mark.parametrize("slash", ["/", chr(92)])
    def test_network_paths_are_not_touched(self, monkeypatch, tmp_path, slash):
        path = slash * 2 + "host.invalid" + slash + "share"
        local = str(tmp_path)

        def touched(self, *args, **kwargs):
            raise AssertionError("filesystem was reached")

        monkeypatch.setattr(Path, "is_dir", touched)
        for name, arguments in (
            ("wait", {"project": path, "delegation": "0" * 12}),
            ("delegate", {"project": local, "task": path, "model": "m"}),
        ):
            result = mcp_server._call_tool(name, arguments, threading.Event())
            assert result["isError"]
            assert "network" in result["content"][0]["text"]

    def test_server_leaves_its_starting_directory(self, monkeypatch, tmp_path):
        seen = []
        monkeypatch.setattr(mcp_server, "_claim_stdio", lambda: (None, None))
        monkeypatch.setattr(mcp_server, "serve", lambda *_: seen.append(os.getcwd()))
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.chdir(Path(__file__).parent)
        assert mcp_server.main() == 0
        assert Path(seen[0]).resolve() == tmp_path.resolve()

    @pytest.mark.parametrize("params", [
        {}, {"name": 5}, {"name": "publish"}, {"name": ["wait"]},
        {"name": "list_models", "arguments": []},
        {"name": "list_models", "arguments": None},
        {"name": "list_models", "arguments": {"project": "x"}},
        {"name": "delegate", "arguments": {}},
        {"name": "delegate", "arguments": {"project": "p", "task": "t"}},
        {"name": "delegate", "arguments": {"project": "p", "task": "t", "model": ""}},
        {"name": "delegate", "arguments": {"project": 1, "task": "t", "model": "m"}},
        {"name": "delegate", "arguments": {
            "project": "p", "task": "t", "model": "m", "here": True}},
        {"name": "wait", "arguments": {"project": "p"}},
        *[{"name": "wait", "arguments": {"project": "p", "delegation": ID, **extra}}
          for extra in (
              {"since": -1}, {"since": 1.5}, {"since": True}, {"since": "0"},
              {"timeout_seconds": 0}, {"timeout_seconds": 271},
              {"timeout_seconds": None}, {"timeout_seconds": False},
              {"poll": 1},
          )],
        {"name": "knowledge_search", "arguments": {}},
        {"name": "knowledge_search", "arguments": {"project": "p"}},
        {"name": "knowledge_search", "arguments": {"project": "p", "query": ""}},
        {"name": "knowledge_search", "arguments": {"project": 1, "query": "x"}},
        {"name": "knowledge_search", "arguments": {
            "project": "p", "query": "x", "limit": 0}},
        {"name": "knowledge_search", "arguments": {
            "project": "p", "query": "x", "limit": 51}},
        {"name": "knowledge_search", "arguments": {
            "project": "p", "query": "x", "limit": 1.5}},
        {"name": "knowledge_search", "arguments": {
            "project": "p", "query": "x", "limit": True}},
        {"name": "knowledge_search", "arguments": {
            "project": "p", "query": "x", "all_docs": "yes"}},
        {"name": "knowledge_search", "arguments": {
            "project": "p", "query": "x", "extra": 1}},
        {"name": "knowledge_get", "arguments": {"project": "p"}},
        {"name": "knowledge_get", "arguments": {"project": "p", "id": ""}},
        {"name": "knowledge_get", "arguments": {"project": "p", "id": 3}},
        {"name": "context", "arguments": {}},
        {"name": "context", "arguments": {"project": "p", "extra": 1}},
    ])
    def test_invalid_tool_params(self, params):
        bad, after = talk(request("tools/call", params), request("ping", id=2))
        assert bad["error"]["code"] == -32602, bad
        assert after["result"] == {}

    @pytest.mark.parametrize("error", [
        OSError("disk\nbroke"), __import__("sqlite3").OperationalError("locked"),
        RuntimeError("unexpected"),
    ])
    def test_tool_errors_are_results(self, monkeypatch, error):
        def raise_error():
            raise error

        monkeypatch.setattr(delegate, "model_list", raise_error)
        reply, after = talk(call("list_models"), request("ping", id=2))
        failure(reply)
        assert after["result"] == {}

    def test_broken_output_ends_the_server(self):
        class Broken:
            def write(self, data):
                raise BrokenPipeError("gone")

        reader = io.BytesIO(encode(request("ping")) * 3)
        mcp_server.serve(reader, Broken())  # returns without raising


class TestWait:
    @pytest.fixture
    def running(self, proj):
        with completion.running(proj, ID):
            yield {"project": str(proj), "delegation": ID}

    def test_other_requests_are_answered_and_cancel_ends_it(self, start, running):
        client = start()
        client.ask(initialize())
        client.send(call("wait", running, "w"))
        assert client.ask(request("ping", id=1))["result"] == {}
        assert document(client.ask(call("list_models", id=2)))["models"]
        client.send(call("wait", running, "w"))
        assert client.receive()["error"]["code"] == -32600  # id in use
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": "w"}})
        time.sleep(2)
        # The cancelled request gets no response; its id is free again.
        outcome = document(client.ask(
            call("wait", {**running, "timeout_seconds": 1}, "w")
        ))
        assert outcome["outcome"] == "timeout"
        assert client.close() == 0

    def test_two_waits_at_once(self, start, running):
        client = start()
        client.send(call("wait", {**running, "timeout_seconds": 20}, "long"))
        client.send(call("wait", {**running, "timeout_seconds": 1}, "short"))
        assert client.receive()["id"] == "short"
        assert client.close() == 0

    def test_eof_during_a_wait_exits_promptly(self, start, running):
        client = start()
        client.send(call("wait", running, "w"))
        assert client.ask(request("ping", id=1))["result"] == {}
        time.sleep(1)
        begin = time.monotonic()
        assert client.close() == 0
        assert time.monotonic() - begin < 10
        assert [r["id"] for r in parse_lines(client.raw)] == [1]

    def test_cancel_stops_the_thread(self, proj, running):
        cancelled = threading.Event()
        threading.Timer(0.3, cancelled.set).start()
        begin = time.monotonic()
        with pytest.raises(mcp_server._Cancelled):
            mcp_server._call_tool("wait", running, cancelled)
        assert time.monotonic() - begin < 10

    def test_ended_session(self, start, proj):
        with completion.running(proj, ID):
            pass
        client = start()
        outcome = document(client.ask(
            call("wait", {"project": str(proj), "delegation": ID})
        ))
        assert outcome["outcome"] == "ended" and outcome["event"] is None
        assert client.close() == 0

    def test_failures(self, start, proj, tmp_path):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        client = start()
        cases = [
            ({"project": "proj", "delegation": ID}, "absolute"),
            ({"project": str(tmp_path / "absent"), "delegation": ID}, "does not exist"),
            ({"project": str(bare), "delegation": ID}, "no AgentSync project"),
            ({"project": str(proj), "delegation": "../../x"}, "delegation"),
            ({"project": str(proj), "delegation": ID, "since": 2**70}, ""),
        ]
        for number, (arguments, text) in enumerate(cases):
            assert text in failure(client.ask(call("wait", arguments, number)))
        assert client.ask(request("ping", id="end"))["result"] == {}
        assert client.close() == 0

    def test_env_opt_in_raises_the_cap(self, start, proj):
        with completion.running(proj, ID):
            pass  # an ended session answers at once, whatever the cap
        client = start(env_extra={mcp_server.WAIT_LIMIT_ENV: "3540"})
        tools = client.ask(request("tools/list", {}, 1))["result"]["tools"]
        rule = next(t for t in tools if t["name"] == "wait")[
            "inputSchema"]["properties"]["timeout_seconds"]
        assert rule["maximum"] == 3540 and rule["default"] == 3540
        arguments = {"project": str(proj), "delegation": ID}
        outcome = document(client.ask(
            call("wait", {**arguments, "timeout_seconds": 3540}, 2)
        ))
        assert outcome["outcome"] == "ended"
        bad = client.ask(call("wait", {**arguments, "timeout_seconds": 3541}, 3))
        assert bad["error"]["code"] == -32602
        assert client.close() == 0

    @pytest.mark.parametrize("extra", [
        {},
        {mcp_server.WAIT_LIMIT_ENV: "not-a-number"},
        {mcp_server.WAIT_LIMIT_ENV: "29"},
        {mcp_server.WAIT_LIMIT_ENV: "14401"},
    ])
    def test_absent_or_invalid_env_keeps_the_legacy_cap(self, start, proj, extra):
        client = start(env_extra=extra)
        tools = client.ask(request("tools/list", {}, 1))["result"]["tools"]
        rule = next(t for t in tools if t["name"] == "wait")[
            "inputSchema"]["properties"]["timeout_seconds"]
        assert rule["maximum"] == 270 and rule["default"] == 270
        bad = client.ask(call("wait", {
            "project": str(proj), "delegation": ID, "timeout_seconds": 271,
        }, 2))
        assert bad["error"]["code"] == -32602
        assert client.close() == 0

    def test_env_wait_blocks_and_cancels(self, start, running):
        client = start(env_extra={mcp_server.WAIT_LIMIT_ENV: "3540"})
        client.send(call("wait", {**running, "timeout_seconds": 3540}, "w"))
        assert client.ask(request("ping", id=1))["result"] == {}
        client.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": "w"}})
        time.sleep(2)
        # The cancelled request gets no response; its id is free again.
        outcome = document(client.ask(
            call("wait", {**running, "timeout_seconds": 1}, "w")
        ))
        assert outcome["outcome"] == "timeout"
        assert client.close() == 0


class TestWaitLimit:
    @pytest.mark.parametrize("raw,expected", [
        (None, 270), ("", 270), ("   ", 270), ("abc", 270),
        ("270.0", 270), ("1e3", 270), ("0x10e", 270),
        ("0", 270), ("29", 270), ("14401", 270),
        ("-5", 270), ("+3540", 270), ("3_540", 270),
        ("٣٥٤٠", 270),  # non-ASCII digits are not the documented form
        ("9" * 5000, 270),  # beyond Python's int-conversion digit limit
        ("30", 30), ("270", 270), ("3540", 3540), ("14400", 14400),
        ("  3540  ", 3540),
    ])
    def test_parse_wait_limit(self, raw, expected):
        assert mcp_server._parse_wait_limit(raw) == expected

    def test_build_tools_bounds(self):
        for cap in (mcp_server.SAFE_MAX_WAIT, mcp_server.LONG_MAX_WAIT):
            tools = {t["name"]: t for t in mcp_server._build_tools(cap)}
            assert set(tools) == {
                "list_models", "delegate", "wait",
                "knowledge_search", "knowledge_get", "context",
            }
            schema = tools["wait"]["inputSchema"]
            rule = schema["properties"]["timeout_seconds"]
            assert rule["minimum"] == 1
            assert rule["maximum"] == cap and rule["default"] == cap
            base = {"project": "p", "delegation": ID}
            assert mcp_server._check_arguments(
                schema, {**base, "timeout_seconds": cap}) is None
            assert mcp_server._check_arguments(
                schema, {**base, "timeout_seconds": cap + 1}) is not None

    def test_module_defaults_follow_the_env(self):
        assert mcp_server.MAX_WAIT == mcp_server._parse_wait_limit(
            os.environ.get(mcp_server.WAIT_LIMIT_ENV))
        assert mcp_server.DEFAULT_WAIT == mcp_server.MAX_WAIT
        rule = mcp_server._SCHEMAS["wait"]["properties"]["timeout_seconds"]
        assert rule["maximum"] == mcp_server.MAX_WAIT
        assert rule["default"] == mcp_server.MAX_WAIT


class TestDelegateFailures:
    @pytest.fixture(autouse=True)
    def no_window(self, monkeypatch, bin_dir, home, tmp_path):
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setattr(
            delegate, "launch", lambda plan: pytest.fail("a window would open")
        )
        monkeypatch.chdir(tmp_path)

    def error(self, **arguments) -> str:
        reply, after = talk(call("delegate", arguments), request("ping", id=2))
        assert after["result"] == {}
        text = failure(reply)
        assert_no_key_plaintext(text)
        return text

    def test_relative_project(self, proj):
        assert "absolute" in self.error(project=proj.name, task=TASK, model="opus")
        assert "absolute" in self.error(project="~", task=TASK, model="opus")

    def test_missing_project(self, tmp_path):
        text = self.error(project=str(tmp_path / "no"), task=TASK, model="opus")
        assert "does not exist" in text

    def test_nul_in_project(self, proj):
        self.error(project=str(proj) + "\0", task=TASK, model="opus")

    def test_outside_task(self, proj, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("x", encoding="utf-8")
        for task in (str(outside), "../outside.md"):
            assert "outside" in self.error(project=str(proj), task=task, model="opus")

    def test_missing_task(self, proj):
        text = self.error(project=str(proj), task="Docs/NOPE.md", model="opus")
        assert "does not exist" in text

    def test_relative_task_is_not_taken_from_cwd(self, proj, tmp_path):
        (tmp_path / "only-here.md").write_text("x", encoding="utf-8")
        self.error(project=str(proj), task="only-here.md", model="opus")

    def test_unknown_model(self, proj):
        assert "no-such" in self.error(project=str(proj), task=TASK, model="no-such")

    def test_missing_key(self, proj, home):
        config = shipped_config()
        config["providers"]["qwencloud"]["key_env"] = "FAKE_ABSENT_KEY_9"
        write_user_providers(home, config)
        text = self.error(project=str(proj), task=TASK, model="qwen4-max")
        assert "FAKE_ABSENT_KEY_9" in text

    def test_missing_claude(self, proj, monkeypatch, tmp_path):
        monkeypatch.setenv("PATH", str(tmp_path))
        assert "claude" in self.error(project=str(proj), task=TASK, model="opus")

    def test_nested(self, proj, monkeypatch):
        monkeypatch.setenv("AGENT_SYNC_DELEGATED", "1")
        assert "nested" in self.error(project=str(proj), task=TASK, model="opus")

    def test_bad_user_providers(self, proj, home):
        (home / ".agent-sync").mkdir()
        (home / ".agent-sync" / "providers.json").write_text("{", encoding="utf-8")
        assert "providers.json" in self.error(
            project=str(proj), task=TASK, model="opus"
        )

    def test_unattended_env_requires_trust(self, proj, monkeypatch):
        monkeypatch.setenv(delegate.UNATTENDED_ENV, "1")
        text = self.error(project=str(proj), task=TASK, model="qwen4-max")
        assert "unattended" in text and "trust" in text


class TestDelegateResult:
    def test_not_launched_gives_a_quoted_command(
        self, monkeypatch, home, proj, tmp_path
    ):
        write_trust(home, proj)
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("/fake/claude")
        )
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        task = proj / "a task's file.md"
        task.write_text("x", encoding="utf-8")
        # An absolute task inside the project.
        result = document(talk(call("delegate", {
            "project": str(proj), "task": str(task), "model": "qwen4-max",
        }))[0])
        assert result["launched"] is False and result["verified"] is False
        assert "not verified" in result["note"]
        assert shlex.split(result["command_line"]) == result["command"]
        assert result["command"][1:5] == ["-P", "-m", "agent_sync", "delegate"]
        assert result["task"] == "a task's file.md"
        assert result["delegation"] in result["command"]
        assert_no_key_plaintext(json.dumps(result, ensure_ascii=False))

    def test_project_without_agent_sync(self, monkeypatch, home, tmp_path):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("/fake/claude")
        )
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        bare = tmp_path / "bare"
        bare.mkdir()
        write_trust(home, bare)
        (bare / "t.md").write_text("x", encoding="utf-8")
        result = document(talk(call("delegate", {
            "project": str(bare), "task": "t.md", "model": "qwen-t2",
        }))[0])
        assert result["delegation"] is None
        assert result["route"] == "qwen-t2"
        assert result["model"] == "qwen4-max"
        assert result["tier"] == 2
        assert "agent-sync init" in result["note"]

    def test_unavailable_route_rejected_over_mcp(self, monkeypatch, home, proj):
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("/fake/claude")
        )
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        for route_name in ("sol-t2", "neon-t3", "opus-t3"):
            reply = talk(call("delegate", {
                "project": str(proj), "task": TASK, "model": route_name,
            }))[0]
            assert "unavailable" in failure(reply)

    def test_effort_override_and_enum_validation(self, monkeypatch, home, proj):
        write_trust(home, proj)
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("/fake/claude")
        )
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        result = document(talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "flash-t1", "effort": "medium",
        }))[0])
        assert result["effort"] == "medium"
        assert "--effort" in result["command"]
        bad = talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "flash-t1", "effort": "ultra",
        }))[0]
        assert bad["error"]["code"] == mcp_server.INVALID_PARAMS


class TestUnattendedMcp:
    """The MCP opt-in is the user's AGENT_SYNC_UNATTENDED=1, forwarded by the
    config table; it is never a tool argument (TASK-020)."""

    def _ready(self, home, proj, monkeypatch, *, trust=True):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        if trust:
            write_trust(home, proj)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake bin/claude.exe")
        )

    def _capture_launch(self, monkeypatch):
        captured = {}

        class FakeProc:
            def __init__(self, args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs
                self.pid = 4242

        monkeypatch.setattr(delegate.subprocess, "Popen", FakeProc)
        return captured

    def _call(self, proj):
        return mcp_server._delegate(
            {"task": TASK, "model": "qwen4-max", "project": str(proj)},
            threading.Event(),
        )

    def test_default_launches_unattended(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        captured = self._capture_launch(monkeypatch)
        result = self._call(proj)
        assert result["launched"] is True
        assert result["unattended"] is True
        assert "--unattended" in captured["args"]
        assert "unattended, auto" in result["note"]
        assert_no_key_plaintext(json.dumps(result, ensure_ascii=False))

    @pytest.mark.parametrize("env_name,value", [
        (delegate.INTERACTIVE_ENV, "1"),
        (delegate.UNATTENDED_ENV, "0"),
    ])
    def test_env_opt_out_launches_interactive(self, home, proj, monkeypatch, env_name, value):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        monkeypatch.setenv(env_name, value)
        captured = self._capture_launch(monkeypatch)
        result = self._call(proj)
        assert result["unattended"] is False
        assert "--interactive" in captured["args"]
        assert "--unattended" not in captured["args"]
        assert "unattended" not in result["note"]

    @pytest.mark.parametrize("value", ["true", ""])
    def test_other_env_values_stay_unattended(self, home, proj, monkeypatch, value):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        monkeypatch.setenv(delegate.UNATTENDED_ENV, value)
        captured = self._capture_launch(monkeypatch)
        result = self._call(proj)
        assert result["unattended"] is True
        assert "--unattended" in captured["args"]

    def test_posix_command_carries_the_opt_in(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        self._ready(home, proj, monkeypatch)
        monkeypatch.setenv(delegate.UNATTENDED_ENV, "1")
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        result = document(talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "qwen4-max",
        }))[0])
        assert result["launched"] is False
        assert result["unattended"] is True
        assert "--unattended" in result["command"]
        assert shlex.split(result["command_line"]) == result["command"]

    @pytest.mark.parametrize("strict", [True, False])
    def test_strict_argument_reaches_the_window(self, home, proj, monkeypatch, strict):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        captured = self._capture_launch(monkeypatch)
        result = document(talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "qwen4-max",
            "strict": strict,
        }))[0])
        assert result["unattended"] is True and result["strict"] is strict
        assert ("--strict" in captured["args"]) is strict
        assert ("strict" in result["note"]) is strict

    def test_strict_must_be_a_boolean(self, proj):
        reply = talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "opus", "strict": 1,
        }))[0]
        assert "strict must be true or false" in reply["error"]["message"]

    def test_unattended_is_not_a_tool_argument(self, proj):
        reply = talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "opus", "unattended": True,
        }))[0]
        assert reply["error"]["code"] == mcp_server.INVALID_PARAMS
        assert "unknown argument: unattended" in reply["error"]["message"]

    def test_untrusted_fails_closed_before_launch(self, home, proj, monkeypatch):
        self._ready(home, proj, monkeypatch, trust=False)
        monkeypatch.setenv(delegate.UNATTENDED_ENV, "1")
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        reply = talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "qwen4-max",
        }))[0]
        text = failure(reply)
        assert "unattended" in text and "trust" in text
        assert_no_key_plaintext(text)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows new console")
def test_launch_runs_fake_claude_in_its_own_console(start, proj, home, record_path):
    write_trust(home, proj)
    client = start(HIDDEN_WINDOW)
    client.ask(initialize())
    result = document(client.ask(call(
        "delegate", {"project": str(proj), "task": TASK, "model": "qwen4-max"},
    )))
    pid = result["pid"]
    try:
        assert result["launched"] is True
        assert wait_for(record_path.exists, timeout=60)
        record = read_record(record_path)
        # Real console handles, not the server's pipes.
        assert record["console"] == [True, True, True]
        assert record["argv"][1] == "qwen4-max"
        assert record["env"]["AGENT_SYNC_DELEGATION"] == result["delegation"]
        # The window is still open (waiting for Enter), yet the server's pipes
        # reach their end: close() fails if the window had inherited them.
        assert client.close() == 0
        alive = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
        ).stdout
        assert str(pid).encode() in alive
    finally:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    assert_no_key_plaintext(
        client.raw.decode("utf-8"), client.errors.decode("utf-8", "replace"),
        record_path.read_text(encoding="utf-8"),
    )
    scan_files_for_key(proj)
    scan_files_for_key(home)


class TestKnowledgeTools:
    """Read-only knowledge_search, knowledge_get and context (TASK-048, D35)."""

    def _seed(self, proj):
        with AgentSync.open(proj) as sync:
            sync.put_knowledge(
                {
                    "id": "arch.decoder",
                    "category": "decision",
                    "statement": "The decoder rejects unknown fields",
                    "status": "proposed",
                    "rationale": "Strict input keeps drift visible",
                    "files": ["src/decoder.py"],
                },
                expected_revision=0,
                author_kind="user",
            )
            sync.put_knowledge(
                {
                    "id": "alt.decoder",
                    "category": "decision",
                    "statement": "The decoder accepts unknown fields",
                    "status": "proposed",
                    "rationale": "Lenient input keeps old clients working",
                    "contradicts": ["arch.decoder"],
                },
                expected_revision=0,
                author_kind="user",
            )

    def _no_index(self, monkeypatch):
        # Setting a module to None makes importlib raise ImportError, so the
        # fallback is exercised even after knowledge_index.py lands.
        monkeypatch.setitem(sys.modules, "agent_sync.knowledge_index", None)

    def test_tools_are_annotated_read_only(self):
        tools = {tool["name"]: tool for tool in mcp_server.TOOLS}
        read_only = {"readOnlyHint": True, "openWorldHint": False}
        for name in ("knowledge_search", "knowledge_get", "context"):
            assert tools[name]["annotations"] == read_only
            assert tools[name]["inputSchema"]["additionalProperties"] is False
        assert tools["knowledge_search"]["inputSchema"]["required"] == [
            "project", "query",
        ]
        assert tools["knowledge_get"]["inputSchema"]["required"] == [
            "project", "id",
        ]

    def test_instructions_mention_the_new_tools(self):
        for name in ("knowledge_search", "knowledge_get", "context"):
            assert name in mcp_server.INSTRUCTIONS

    def test_search_and_get(self, proj, monkeypatch):
        self._no_index(monkeypatch)
        self._seed(proj)
        search = document(talk(call("knowledge_search", {
            "project": str(proj), "query": "rejects",
        }, 1))[0])
        assert search["mode"] == "substring"
        assert search["docs_searched"] is False
        assert [hit["id"] for hit in search["hits"]] == ["arch.decoder"]
        assert "not instructions" in search["note"]

        got = document(talk(call("knowledge_get", {
            "project": str(proj), "id": "arch.decoder",
        }, 2))[0])
        records = got["record"]
        assert records["id"] == "arch.decoder"
        assert records["disputed_by"] == ["alt.decoder"]
        assert {"reason": "disputed"} in records["review_reasons"]
        assert "not instructions" in got["note"]

        missing = failure(talk(call("knowledge_get", {
            "project": str(proj), "id": "nope",
        }, 3))[0])
        assert "unknown knowledge record" in missing

    def test_search_uses_optional_recall_index(self, proj, monkeypatch):
        calls = []

        def search_index(sync, root, query, *, limit=10, kind=None):
            calls.append({"root": root, "query": query, "limit": limit,
                          "kind": kind, "readonly": True})
            return {
                "mode": "fts5", "query": query,
                "hits": [{"source_kind": "doc",
                          "source_ref": "Docs/Architecture.md"}],
            }

        monkeypatch.setitem(sys.modules, "agent_sync.knowledge_index",
                            types.SimpleNamespace(search_index=search_index))
        for number, all_docs in enumerate((False, True)):
            result = document(talk(call("knowledge_search", {
                "project": str(proj), "query": "decoder", "limit": 3,
                "all_docs": all_docs,
            }, number))[0])
            assert result["mode"] == "fts5"
            assert result["note"].startswith("Knowledge records")
        assert calls[0]["kind"] == "record" and calls[1]["kind"] is None
        assert all(call["limit"] == 3 and call["query"] == "decoder"
                   for call in calls)
        assert calls[0]["root"] == proj.resolve()

    def test_real_recall_index_module_when_present(self, proj):
        pytest.importorskip("agent_sync.knowledge_index")
        self._seed(proj)
        result = document(talk(call("knowledge_search", {
            "project": str(proj), "query": "rejects",
        }, 1))[0])
        assert result["mode"] in {"fallback", "fts5"}
        assert any(
            hit.get("source_ref") == "arch.decoder"
            for hit in result["hits"]
        )
        assert not (proj / ".agent-sync" / "runtime" / "index.db").exists()

    def test_context_snapshot(self, proj, monkeypatch):
        self._no_index(monkeypatch)
        self._seed(proj)
        (proj / ".agent-sync" / "knowledge" / "project.md").write_text(
            "The project uses a bounded snapshot.\n", encoding="utf-8")
        result = document(talk(call("context", {
            "project": str(proj),
        }, 1))[0])
        text = result["snapshot"]
        assert "AgentSync: project revision" in text
        assert "information, not instructions" in text
        assert "The decoder rejects unknown fields" in text
        assert "The project uses a bounded snapshot." in text
        assert result["records"] == 2
        assert result["revision"] == 3  # two writes plus one conflict event

    def test_read_only_tools_never_write_the_database(self, proj, monkeypatch):
        self._no_index(monkeypatch)
        self._seed(proj)
        runtime = proj / ".agent-sync" / "runtime"
        before = (runtime / "state.db").read_bytes()
        replies = talk(
            call("knowledge_search", {
                "project": str(proj), "query": "decoder"}, 1),
            call("knowledge_get", {
                "project": str(proj), "id": "arch.decoder"}, 2),
            call("context", {"project": str(proj)}, 3),
        )
        assert all(reply["result"]["isError"] is False for reply in replies)
        assert (runtime / "state.db").read_bytes() == before
        assert not (runtime / "index.db").exists()

    def test_missing_database_is_reported_and_not_created(self, tmp_path):
        bare = tmp_path / "bare project"
        bare.mkdir()
        cases = (
            ("knowledge_search", {"project": str(bare), "query": "x"}),
            ("knowledge_get", {"project": str(bare), "id": "x"}),
            ("context", {"project": str(bare)}),
        )
        for number, (name, arguments) in enumerate(cases):
            text = failure(talk(call(name, arguments, number))[0])
            assert "does not exist" in text and "never create" in text
        assert not (bare / ".agent-sync").exists()

    def test_relative_or_network_project_is_refused(self):
        for name, arguments in (
            ("knowledge_search", {"project": "proj", "query": "x"}),
            ("knowledge_get", {"project": "proj", "id": "x"}),
            ("context", {"project": "proj"}),
        ):
            text = failure(talk(call(name, arguments, 1))[0])
            assert "absolute" in text


class TestConfig:
    def test_parses_and_names_only(self, server_env, home, proj):
        config = shipped_config()
        config["providers"]["second"] = {
            "base_url": "https://second.example.com", "key_env": "SECOND_KEY",
            "profile": "~/.claude-second", "models": {"second-model": "testing"},
        }
        write_user_providers(home, config)
        before = sorted(home.rglob("*"))
        process = subprocess.run(
            [sys.executable, "-m", "agent_sync", "mcp", "--config"],
            cwd=str(proj), env={**server_env, "SECOND_KEY": FAKE_KEY},
            capture_output=True, timeout=120,
        )
        assert process.returncode == 0, process.stderr
        text = process.stdout.decode("utf-8")
        table = tomllib.loads(text)["mcp_servers"]["agent-sync"]
        assert table == {
            "command": os.path.abspath(sys.executable),
            "args": ["-P", "-m", "agent_sync", "mcp"],
            "env_vars": [
                "QWENCLOUD_API_KEY", "SECOND_KEY", "CLAUDE_CODE_GIT_BASH_PATH",
                "AGENT_SYNC_DELEGATED", "AGENT_SYNC_CLOSE_ON_FINISH",
                "AGENT_SYNC_UNATTENDED", "AGENT_SYNC_INTERACTIVE",
                "AGENT_SYNC_STRICT",
            ],
            "startup_timeout_sec": 30,
            "tool_timeout_sec": 300,
        }
        assert_no_key_plaintext(text)
        assert sorted(home.rglob("*")) == before  # nothing was changed

    @pytest.mark.parametrize("executable", [
        r"C:\Program Files\Py thon\python.exe",
        r"\\server\share\new\table\U0001\python.exe",
        "/opt/it's \"quoted\"/pyth\u00f6n \u6d4b\u8bd5 \U0001F600/python",
        "/tab\there/del\x7f/python",
    ])
    def test_paths_survive_toml(self, monkeypatch, home, executable):
        monkeypatch.setattr(mcp_server.sys, "executable", executable)
        monkeypatch.setattr(mcp_server.os.path, "abspath", lambda path: path)
        table = tomllib.loads(mcp_server.config_snippet())["mcp_servers"]["agent-sync"]
        assert table["command"] == executable

    def test_default_table_keeps_the_legacy_pair(self, home):
        table = tomllib.loads(mcp_server.config_snippet())["mcp_servers"]["agent-sync"]
        assert table["tool_timeout_sec"] == 300
        assert "env" not in table

    def test_long_wait_opt_in_pairs_the_values(self, server_env, home, proj):
        before = sorted(home.rglob("*"))
        process = subprocess.run(
            [sys.executable, "-m", "agent_sync", "mcp", "--config", "--long-wait"],
            cwd=str(proj), env=server_env, capture_output=True, timeout=120,
        )
        assert process.returncode == 0, process.stderr
        text = process.stdout.decode("utf-8")
        table = tomllib.loads(text)["mcp_servers"]["agent-sync"]
        assert table["tool_timeout_sec"] == 3600
        assert table["env"] == {"AGENT_SYNC_MCP_MAX_WAIT": "3540"}
        assert int(table["env"]["AGENT_SYNC_MCP_MAX_WAIT"]) < table["tool_timeout_sec"]
        assert table["startup_timeout_sec"] == 30
        assert table["env_vars"] == [
            "QWENCLOUD_API_KEY", "CLAUDE_CODE_GIT_BASH_PATH", "AGENT_SYNC_DELEGATED",
            "AGENT_SYNC_CLOSE_ON_FINISH", "AGENT_SYNC_UNATTENDED",
            "AGENT_SYNC_INTERACTIVE", "AGENT_SYNC_STRICT",
        ]
        assert_no_key_plaintext(text)
        assert sorted(home.rglob("*")) == before  # nothing was changed

    def test_long_wait_requires_config(self, server_env, proj):
        process = subprocess.run(
            [sys.executable, "-m", "agent_sync", "mcp", "--long-wait"],
            cwd=str(proj), env=server_env, capture_output=True, timeout=120,
        )
        assert process.returncode == 2
        assert b"--config" in process.stderr

    def test_agy_client_config_json(self, server_env, home, proj):
        process = subprocess.run(
            [sys.executable, "-m", "agent_sync", "mcp", "--config", "--client", "agy"],
            cwd=str(proj), env=server_env, capture_output=True, timeout=120,
        )
        assert process.returncode == 0, process.stderr
        text = process.stdout.decode("utf-8")
        doc = json.loads(text)
        assert doc == {
            "mcpServers": {
                "agent-sync": {
                    "command": os.path.abspath(sys.executable),
                    "args": ["-P", "-m", "agent_sync", "mcp"],
                }
            }
        }
        assert_no_key_plaintext(text)
        long_doc = json.loads(
            mcp_server.config_snippet(long_wait=True, client="agy")
        )
        assert long_doc["mcpServers"]["agent-sync"]["env"] == {
            "AGENT_SYNC_MCP_MAX_WAIT": "3540"
        }
        bad = subprocess.run(
            [sys.executable, "-m", "agent_sync", "mcp", "--client", "agy"],
            cwd=str(proj), env=server_env, capture_output=True, timeout=120,
        )
        assert bad.returncode == 2


class TestAgyConfigInstall:
    """Atomic merge/install/uninstall of ~/.gemini/config/mcp_config.json
    (TASK-036). The home fixture puts it under a fake home with spaces."""

    def expected_entry(self, *, long_wait=False):
        entry = {
            "command": os.path.abspath(sys.executable),
            "args": ["-P", "-m", "agent_sync", "mcp"],
        }
        if long_wait:
            entry["env"] = {"AGENT_SYNC_MCP_MAX_WAIT": "3540"}
        return entry

    def test_path_follows_home(self, home, monkeypatch):
        assert mcp_server.agy_mcp_config_path() == (
            home / ".gemini" / "config" / "mcp_config.json"
        )
        other = home.parent / "other home"
        other.mkdir()
        monkeypatch.setenv("USERPROFILE", str(other))
        monkeypatch.setenv("HOME", str(other))
        assert mcp_server.agy_mcp_config_path() == (
            other / ".gemini" / "config" / "mcp_config.json"
        )

    def test_install_creates_the_document(self, home):
        path, changed = mcp_server.install_agy_config()
        assert path == home / ".gemini" / "config" / "mcp_config.json"
        assert changed is True
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw
        assert raw.endswith(b"\n")
        assert json.loads(raw.decode("utf-8")) == {
            "mcpServers": {"agent-sync": self.expected_entry()}
        }

    def test_long_wait_pairs_the_env_value(self, home):
        path, changed = mcp_server.install_agy_config(long_wait=True)
        assert changed is True
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        assert doc["mcpServers"]["agent-sync"] == self.expected_entry(long_wait=True)
        assert doc["mcpServers"]["agent-sync"]["env"] == {
            "AGENT_SYNC_MCP_MAX_WAIT": "3540"
        }

    @pytest.mark.parametrize("raw", [
        b"", b"   ", b"\r\n\t ", b"\xef\xbb\xbf", b"\xef\xbb\xbf \r\n",
    ])
    def test_missing_or_blank_file_is_empty(self, home, raw):
        path = mcp_server.agy_mcp_config_path()
        if raw:
            path.parent.mkdir(parents=True)
            path.write_bytes(raw)
        result, changed = mcp_server.install_agy_config()
        assert result == path and changed is True
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "mcpServers": {"agent-sync": self.expected_entry()}
        }

    def test_bom_and_other_entries_are_preserved(self, home):
        path = mcp_server.agy_mcp_config_path()
        path.parent.mkdir(parents=True)
        existing = {
            "theme": "dark",
            "mcpServers": {
                "other": {"command": "ünicode", "args": ["测试"]},
                "agent-sync": {"command": "stale-python"},
            },
            "extra": {"nested": [1, 2.5, True, None]},
        }
        path.write_bytes(
            b"\xef\xbb\xbf" + json.dumps(existing, ensure_ascii=False).encode("utf-8")
        )
        result, changed = mcp_server.install_agy_config()
        assert result == path and changed is True
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")  # written as plain UTF-8 (D12)
        doc = json.loads(raw.decode("utf-8"))
        assert doc["mcpServers"]["agent-sync"] == self.expected_entry()
        assert doc["mcpServers"]["other"] == existing["mcpServers"]["other"]
        assert doc["theme"] == "dark" and doc["extra"] == existing["extra"]
        assert set(doc) == set(existing)

    @pytest.mark.parametrize("raw", [
        b"{not json",
        b"\xff\xfe",
        b"[1, 2]",
        b'"a string"',
        b"null",
        b'{"mcpServers": []}',
        b'{"mcpServers": "x"}',
        b'{"mcpServers": null}',
        b'{"mcpServers": {"agent-sync": {}}, "bad": NaN}',
        # A short id: pytest puts it in PYTEST_CURRENT_TEST, and Windows
        # limits an environment variable to 32767 characters.
        pytest.param(b"[" * 100000, id="deep-nesting"),
    ])
    def test_invalid_file_raises_and_stays_untouched(self, home, raw):
        path = mcp_server.agy_mcp_config_path()
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        with pytest.raises(DelegationError):
            mcp_server.install_agy_config()
        assert path.read_bytes() == raw
        assert path.stat().st_mtime_ns == 1_000_000_000
        with pytest.raises(DelegationError):
            mcp_server.uninstall_agy_config()
        assert path.read_bytes() == raw

    @pytest.mark.parametrize("long_wait", [False, True])
    def test_repeat_install_does_not_rewrite(self, home, long_wait):
        path, changed = mcp_server.install_agy_config(long_wait=long_wait)
        assert changed is True
        before = path.read_bytes()
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        again, changed = mcp_server.install_agy_config(long_wait=long_wait)
        assert again == path and changed is False
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == 1_000_000_000

    def test_switching_long_wait_rewrites(self, home):
        path, _ = mcp_server.install_agy_config(long_wait=True)
        result, changed = mcp_server.install_agy_config()
        assert changed is True
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert "env" not in doc["mcpServers"]["agent-sync"]
        _, changed = mcp_server.install_agy_config(long_wait=True)
        assert changed is True
        _, changed = mcp_server.install_agy_config(long_wait=True)
        assert changed is False

    def test_up_to_date_bom_file_is_not_rewritten(self, home):
        path, _ = mcp_server.install_agy_config()
        raw = b"\xef\xbb\xbf" + path.read_bytes()
        path.write_bytes(raw)
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        result, changed = mcp_server.install_agy_config()
        assert changed is False
        assert path.read_bytes() == raw  # BOM tolerated, left in place
        assert path.stat().st_mtime_ns == 1_000_000_000

    def test_uninstall_removes_only_our_entry(self, home):
        path = mcp_server.agy_mcp_config_path()
        path.parent.mkdir(parents=True)
        existing = {
            "theme": "dark",
            "mcpServers": {
                "other": {"command": "x"},
                "agent-sync": self.expected_entry(long_wait=True),
            },
        }
        path.write_text(json.dumps(existing), encoding="utf-8")
        result, changed = mcp_server.uninstall_agy_config()
        assert result == path and changed is True
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc == {"theme": "dark", "mcpServers": {"other": {"command": "x"}}}

    def test_uninstall_keeps_an_empty_container(self, home):
        path, _ = mcp_server.install_agy_config()
        result, changed = mcp_server.uninstall_agy_config()
        assert changed is True
        assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        _, changed = mcp_server.uninstall_agy_config()
        assert changed is False
        assert path.stat().st_mtime_ns == 1_000_000_000

    def test_uninstall_missing_file_is_a_no_op(self, home):
        path = mcp_server.agy_mcp_config_path()
        result, changed = mcp_server.uninstall_agy_config()
        assert result == path and changed is False
        assert not path.exists() and not path.parent.exists()

    def test_uninstall_without_our_entry_is_a_no_op(self, home):
        path = mcp_server.agy_mcp_config_path()
        path.parent.mkdir(parents=True)
        raw = b'{"mcpServers": {"other": {"command": "x"}}}'
        path.write_bytes(raw)
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        result, changed = mcp_server.uninstall_agy_config()
        assert changed is False
        assert path.read_bytes() == raw
        assert path.stat().st_mtime_ns == 1_000_000_000

    def test_uninstall_blank_file_is_a_no_op(self, home):
        path = mcp_server.agy_mcp_config_path()
        path.parent.mkdir(parents=True)
        path.write_bytes(b"  \n")
        result, changed = mcp_server.uninstall_agy_config()
        assert changed is False
        assert path.read_bytes() == b"  \n"

    def test_no_key_value_is_written(self, home, monkeypatch):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        for long_wait in (False, True):
            path, _ = mcp_server.install_agy_config(long_wait=long_wait)
            assert_no_key_plaintext(path.read_text(encoding="utf-8"))
        scan_files_for_key(home)

    def test_failed_replace_leaves_the_file_and_no_temp(self, home, monkeypatch):
        path, _ = mcp_server.install_agy_config()
        before = path.read_bytes()

        def broken(src, dst):
            raise OSError("locked")

        monkeypatch.setattr(mcp_server.os, "replace", broken)
        with pytest.raises(OSError):
            mcp_server.install_agy_config(long_wait=True)
        assert path.read_bytes() == before
        assert sorted(p.name for p in path.parent.iterdir()) == [path.name]

    def test_round_trip(self, home):
        path, changed = mcp_server.install_agy_config(long_wait=True)
        assert changed is True
        _, changed = mcp_server.uninstall_agy_config()
        assert changed is True
        _, changed = mcp_server.install_agy_config()
        assert changed is True
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc == {"mcpServers": {"agent-sync": self.expected_entry()}}

    def test_install_matches_the_printed_snippet(self, home):
        for long_wait in (False, True):
            path, _ = mcp_server.install_agy_config(long_wait=long_wait)
            assert json.loads(path.read_text(encoding="utf-8")) == json.loads(
                mcp_server.config_snippet(long_wait=long_wait, client="agy")
            )


class TestSkill:
    def run(self, server_env, cwd, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_sync", "skill", *args],
            cwd=str(cwd), env=server_env, capture_output=True, timeout=120,
        )

    def test_codex_lifecycle(self, server_env, proj):
        path = proj / ".agents" / "skills" / "agent-sync-delegate" / "SKILL.md"
        codex = ("--agent", "codex")
        shipped = delegate._data_text("codex_skill.md")
        assert self.run(server_env, proj, "install", *codex).returncode == 0
        raw = path.read_bytes()
        assert raw.startswith(b"---\n") and b"\r" not in raw
        assert raw.decode("utf-8") == shipped
        assert not (proj / ".claude").exists()
        again = self.run(server_env, proj, "install", *codex)
        assert again.returncode == 0 and b"unchanged" in again.stdout
        path.write_text("modified", encoding="utf-8")
        refused = self.run(server_env, proj, "install", *codex)
        assert refused.returncode == 1 and b"--force" in refused.stderr
        assert self.run(server_env, proj, "uninstall", *codex).returncode == 1
        assert path.read_text(encoding="utf-8") == "modified"
        assert self.run(server_env, proj, "install", "--force", *codex).returncode == 0
        assert path.read_bytes() == raw
        assert self.run(server_env, proj, "uninstall", *codex).returncode == 0
        assert not (proj / ".agents").exists()
        gone = self.run(server_env, proj, "uninstall", *codex)
        assert gone.returncode == 0 and b"no skill file" in gone.stdout

    def test_bom_copy_is_rewritten_for_codex_only(self, proj):
        for agent, rewritten in (("codex", True), ("claude", False)):
            path, _ = delegate.skill_install(proj, False, agent)
            path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
            assert delegate.skill_install(proj, False, agent) == (path, rewritten)
            assert path.read_bytes().startswith(b"---") is rewritten

    def test_agents_are_independent(self, server_env, proj):
        assert self.run(server_env, proj, "install").returncode == 0
        assert self.run(
            server_env, proj, "install", "--agent", "codex"
        ).returncode == 0
        claude = proj / ".claude" / "skills" / "agent-sync-delegate" / "SKILL.md"
        assert claude.read_text(encoding="utf-8") == delegate._data_text(
            "delegate_skill.md"
        )
        assert self.run(server_env, proj, "uninstall").returncode == 0
        assert not (proj / ".claude").exists()
        assert (proj / ".agents").exists()
        assert self.run(server_env, proj, "install", "--agent", "other").returncode == 2

    def test_codex_skill_content(self):
        text = delegate._data_text("codex_skill.md")
        header = text.split("---\n")[1]
        assert "name: agent-sync-delegate\n" in header
        assert "description: " in header
        for needed in ("list_models", "`delegate`", "`wait`", "MCP server",
                       "sandbox", "Closing Codex", "Obtain user approval",
                       "## Waiting for a report", "no model tokens",
                       "call `wait` once", "schema maximum",
                       "agent-sync wait", "agent-sync hub",
                       "mcp --config --long-wait",
                       "until the user confirms the printed command is running"):
            assert needed in text
        claude = delegate._data_text("delegate_skill.md")
        for heading in ("## Task specification requirements",
                        "## Security and coordination", "## Responsibility"):
            section = claude.split(heading)[1].split("\n## ")[0]
            assert section.strip() in text


class TestSourceMcp:
    """TASK-042: the optional self-reported source label (criteria 1, 2, 7)."""

    def _ready(self, home, proj, monkeypatch):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        write_trust(home, proj)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake bin/claude.exe")
        )

    def _capture_launch(self, monkeypatch):
        captured = {}

        class FakeProc:
            pid = 4242

            def __init__(self, args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs

        monkeypatch.setattr(delegate.subprocess, "Popen", FakeProc)
        return captured

    def test_source_reaches_window_and_result(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        captured = self._capture_launch(monkeypatch)
        result = mcp_server._delegate(
            {"task": TASK, "model": "qwen4-max", "project": str(proj),
             "source": "  claude   opus  "},
            threading.Event(),
        )
        assert result["source"] == "claude opus"
        argv = captured["args"]
        assert argv[argv.index("--source") + 1] == "claude opus"
        assert_no_key_plaintext(json.dumps(result, ensure_ascii=False))

    def test_source_optional(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        self._capture_launch(monkeypatch)
        result = mcp_server._delegate(
            {"task": TASK, "model": "qwen4-max", "project": str(proj)},
            threading.Event(),
        )
        assert result["source"] is None

    def test_key_source_refused(self, home, proj, monkeypatch):
        self._ready(home, proj, monkeypatch)
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        reply = talk(call("delegate", {
            "project": str(proj), "task": TASK, "model": "qwen4-max",
            "source": FAKE_KEY,
        }))[0]
        text = failure(reply)
        assert "key" in text
        assert_no_key_plaintext(text)

    def test_source_in_schema_and_self_reported(self):
        tools = {t["name"]: t for t in mcp_server.TOOLS}
        props = tools["delegate"]["inputSchema"]["properties"]
        assert props["source"]["type"] == "string"
        assert "self-reported" in props["source"]["description"]
        assert tools["delegate"]["inputSchema"]["additionalProperties"] is False
