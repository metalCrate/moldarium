"""TASK-044: answering delegated agents' prompts from the web hub (D30)."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from pathlib import Path

import pytest

from agent_sync import hooks, hub_web, installer, prompts


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name in ("AGENT_SYNC_DB", "AGENT_SYNC_DELEGATION", "AGENT_SYNC_TASK",
                 "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(prompts, "POLL", 0.05)
    return home


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "proj with space"
    (root / ".agent-sync").mkdir(parents=True)
    (root / ".agent-sync" / "config.json").write_text(
        '{"schema_version": 1}\n', encoding="utf-8"
    )
    return root


def _heartbeat():
    prompts._atomic_write(prompts.heartbeat_path(), {"pid": 1})


def _event(root, tool="Bash", tool_input=None):
    return {
        "hook_event_name": "PermissionRequest", "session_id": "s1",
        "cwd": str(root), "tool_name": tool,
        "tool_input": tool_input if tool_input is not None else {"command": "ls"},
    }


def _answer_when_pending(roots, body, results):
    for _ in range(200):
        pending = prompts.list_pending(roots)
        if pending:
            results.append(prompts.answer(roots, pending[0]["id"], body))
            return
        time.sleep(0.02)


def _run_hook(root, data, body):
    results: list = []
    t = threading.Thread(target=_answer_when_pending, args=([root], body, results))
    t.start()
    out = hooks.handle(json.dumps(data).encode())
    t.join(5)
    return out, results


def test_hook_does_nothing_without_delegation_or_hub(root, monkeypatch):
    _heartbeat()
    assert hooks.handle(json.dumps(_event(root)).encode()) is None  # no delegation
    monkeypatch.setenv("AGENT_SYNC_DELEGATION", "0123456789ab")
    prompts.heartbeat_path().unlink()
    assert hooks.handle(json.dumps(_event(root)).encode()) is None  # no hub
    assert not prompts.prompts_dir(root).exists() or not list(prompts.prompts_dir(root).iterdir())


def test_allow_and_deny_round_trip(root, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_DELEGATION", "0123456789ab")
    monkeypatch.setenv("AGENT_SYNC_TASK", "Docs/Tasks/X.md")
    _heartbeat()
    out, results = _run_hook(root, _event(root), {"behavior": "allow"})
    assert results == [True]
    assert out == {"hookSpecificOutput": {
        "hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}
    out, _ = _run_hook(root, _event(root), {"behavior": "deny", "message": "no\x00pe"})
    decision = out["hookSpecificOutput"]["decision"]
    assert decision == {"behavior": "deny", "message": "nope"}
    # Requests and answers are cleaned up.
    assert list(prompts.prompts_dir(root).iterdir()) == []


def test_console_answer_and_timeout_fall_through(root, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_DELEGATION", "0123456789ab")
    _heartbeat()
    out, _ = _run_hook(root, _event(root), {"behavior": "console"})
    assert out is None
    monkeypatch.setenv(prompts.WAIT_ENV, "0.3")
    assert hooks.handle(json.dumps(_event(root)).encode()) is None


def test_question_answers_validated_and_returned(root, monkeypatch):
    monkeypatch.setenv("AGENT_SYNC_DELEGATION", "0123456789ab")
    _heartbeat()
    questions = [{
        "question": "Format?", "header": "Fmt", "multiSelect": False,
        "options": [{"label": "Summary", "description": "Short"},
                    {"label": "Detailed", "description": "Long"}],
    }, {
        "question": "Sections?", "header": "Sec", "multiSelect": True,
        "options": [{"label": "A", "description": ""}, {"label": "B", "description": ""}],
    }]
    data = _event(root, "AskUserQuestion", {"questions": questions})
    seen: list = []

    def shown():
        for _ in range(200):
            pending = prompts.list_pending([root])
            if pending:
                seen.extend(pending)
                rid = pending[0]["id"]
                for bad in (
                    {"behavior": "allow"},
                    {"behavior": "allow", "answers": {"Format?": "Summary"}},
                    {"behavior": "allow", "answers": {"Format?": ["Summary", "Detailed"], "Sections?": ["A"]}},
                    {"behavior": "allow", "answers": {"Nope?": "x", "Format?": "Summary", "Sections?": ["A"]}},
                ):
                    with pytest.raises(prompts.AnswerError):
                        prompts.answer([root], rid, bad)
                prompts.answer([root], rid, {"behavior": "allow", "answers": {
                    "Format?": "Summary", "Sections?": ["A", "B"]}})
                return
            time.sleep(0.02)

    t = threading.Thread(target=shown)
    t.start()
    out = hooks.handle(json.dumps(data).encode())
    t.join(5)
    assert seen[0]["kind"] == "question"
    assert [o["label"] for o in seen[0]["questions"][0]["options"]] == ["Summary", "Detailed"]
    decision = out["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    assert decision["updatedInput"]["questions"] == questions
    assert decision["updatedInput"]["answers"] == {
        "Format?": "Summary", "Sections?": ["A", "B"]}


def test_stale_and_foreign_requests_are_not_listed(root):
    directory = prompts.prompts_dir(root)
    rid = "0123456789abcdef"
    prompts._atomic_write(directory / f"{rid}.req.json", {"id": rid, "kind": "permission"})
    assert [p["id"] for p in prompts.list_pending([root])] == [rid]
    old = time.time() - 60
    os.utime(directory / f"{rid}.req.json", (old, old))
    assert prompts.list_pending([root]) == []
    prompts._atomic_write(directory / "../../x.req.json", {"id": "x"})
    with pytest.raises(prompts.AnswerError):
        prompts.answer([root], "../../x", {"behavior": "allow"})
    assert prompts.answer([root], "ffffffffffffffff", {"behavior": "allow"}) is False


def test_installer_registers_permission_request_with_long_timeout():
    assert "PermissionRequest" in installer.EVENTS
    assert installer.TIMEOUTS["PermissionRequest"] > prompts.MAX_WAIT


# -- HTTP ------------------------------------------------------------------


@pytest.fixture
def server(root):
    srv = hub_web.HubServer([root], 0)
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _http(srv, method, path, body=None, headers=None, token=True):
    h = dict(headers or {})
    if token:
        h[hub_web.TOKEN_HEADER] = srv.token
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
    try:
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read()
        return r.status, (json.loads(raw) if raw else None)
    finally:
        conn.close()


def test_http_list_and_answer(server, root):
    rid = "0123456789abcdef"
    prompts._atomic_write(prompts.prompts_dir(root) / f"{rid}.req.json",
                          {"id": rid, "kind": "permission", "tool": "Bash", "input": "ls"})
    status, doc = _http(server, "GET", "/api/prompts")
    assert status == 200 and [i["id"] for i in doc["items"]] == [rid]
    assert _http(server, "GET", "/api/prompts", token=False)[0] == 401
    origin = {"Origin": f"http://127.0.0.1:{server.server_port}"}
    body = {"id": rid, "behavior": "allow"}
    assert _http(server, "POST", "/api/prompts/answer", body, origin, token=False)[0] == 401
    assert _http(server, "POST", "/api/prompts/answer", body)[0] == 403  # no Origin
    assert _http(server, "POST", "/api/prompts/answer", body,
                 {"Origin": "http://evil.example"})[0] == 403
    assert _http(server, "POST", "/api/prompts/answer", body,
                 {**origin, "Content-Type": "text/plain"})[0] == 415
    assert _http(server, "POST", "/api/prompts/answer", {"id": rid, "behavior": "x"}, origin)[0] == 400
    assert _http(server, "POST", "/api/prompts/answer", {"id": "../x", "behavior": "allow"}, origin)[0] == 400
    assert _http(server, "POST", "/api/overview", body, origin)[0] == 405
    assert _http(server, "POST", "/api/prompts/answer", body, origin) == (200, {"ok": True})
    ans = json.loads((prompts.prompts_dir(root) / f"{rid}.ans.json").read_text())
    assert ans["behavior"] == "allow"
    assert _http(server, "POST", "/api/prompts/answer", body, origin)[0] == 404


def test_serve_heartbeat_and_assets(server):
    server.heartbeat.start()
    try:
        assert prompts.hub_alive()
    finally:
        server.heartbeat.stop()
    assert not prompts.hub_alive()
    for path in ("/prompts.js", "/prompts.css", "/"):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request("GET", path)
        r = conn.getresponse()
        text = r.read().decode()
        conn.close()
        assert r.status == 200
    assert 'id="prompts-panel"' in text and "/prompts.js" in text
