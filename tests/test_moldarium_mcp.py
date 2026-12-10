
"""Exercise old and new MCP clients against a shared project on stdio."""

import json
import os
import subprocess
import sys
import tomllib

import pytest

from agent_sync import knowledge_index
from agent_sync.core import AgentSync


def _rpc(module, args, *requests, cwd):
    messages = [
        {"jsonrpc": "2.0", "id": index, "method": method, "params": params}
        for index, (method, params) in enumerate(requests)
    ]
    completed = subprocess.run(
        [sys.executable, "-B", "-P", "-m", module, "mcp", *args],
        input="".join(json.dumps(message) + "\n" for message in messages),
        encoding="utf-8", capture_output=True, timeout=30, cwd=cwd,
        env={**os.environ, "USERPROFILE": str(cwd.parent), "HOME": str(cwd.parent)},
    )
    assert completed.returncode == 0, completed.stderr
    return [json.loads(line) for line in completed.stdout.splitlines()]


def _call(name, **arguments):
    return "tools/call", {"name": name, "arguments": arguments}


def _document(reply):
    result = reply["result"]
    assert not result["isError"], result
    document = json.loads(result["content"][0]["text"])
    assert result.get("structuredContent", document) == document
    return document


def test_bound_moldarium_and_legacy_share_bookkeeping(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "existing project"
    with AgentSync.init(root):
        pass
    with AgentSync.init(tmp_path / "other project"):
        pass

    initialize = "initialize", {"protocolVersion": "2025-06-18"}
    list_tools = "tools/list", {}
    event = {"type": "finding_reported", "summary": "Existing bookkeeping",
             "idempotency_key": "test-key"}
    record = {"id": "test.finding", "category": "decision",
              "statement": "A test decision", "status": "proposed"}
    replies = _rpc(
        "agent_sync.moldarium", ["--project", "."], initialize, list_tools,
        _call("session_start", session_id="test-session", agent="test"),
        _call("event_publish", session_id="test-session", event=event),
        _call("event_publish", session_id="test-session", event=event),
        _call("knowledge_put", session_id="test-session", record=record, expected_revision=0),
        _call("knowledge_put", session_id="test-session",
              record={**record, "status": "accepted"}, expected_revision=1),
        _call("session_acknowledge", session_id="test-session", event_id=1),
        _call("session_end", session_id="test-session"),
        _call("project_status"),
        _call("event_list", limit=1),
        _call("project_status", project=str(tmp_path / "other project")),
        cwd=root,
    )
    assert replies[0]["result"]["serverInfo"]["name"] == "moldarium"
    tools = {tool["name"]: tool for tool in replies[1]["result"]["tools"]}
    assert "delegate" not in tools
    assert "project" not in tools["knowledge_get"]["inputSchema"]["properties"]
    assert _document(replies[2])["session"]["session_id"] == "test-session"
    assert _document(replies[3])["created"]
    assert not _document(replies[4])["created"]
    assert _document(replies[5])["record"]["id"] == record["id"]
    assert replies[6]["result"]["isError"]
    assert _document(replies[7])["session"]["cursor"] == 1
    assert _document(replies[8])["session"]["ended_at"]
    status = _document(replies[9])
    assert status["revision"] == 2
    assert status["sessions"]["ended"] == 1
    assert len(_document(replies[10])["events"]) == 1
    assert replies[11]["error"]["code"] == -32602

    legacy = _rpc("agent_sync", [], initialize, list_tools,
                  _call("knowledge_get", project=str(root), id=record["id"]), cwd=root)
    assert legacy[0]["result"]["serverInfo"]["name"] == "agent-sync"
    assert "delegate" in {tool["name"] for tool in legacy[1]["result"]["tools"]}
    assert _document(legacy[2])["record"]["statement"] == record["statement"]


def test_generated_config_and_unbound_mode(tmp_path):
    module = "agent_sync.moldarium"
    config = subprocess.check_output(
        [sys.executable, "-B", "-m", module, "mcp", "--config", "--project", "."],
        encoding="utf-8", cwd=tmp_path,
    )
    server = tomllib.loads(config)["mcp_servers"]["moldarium"]
    assert server["args"] == ["-P", "-m", module, "mcp", "--project", str(tmp_path)]

    replies = _rpc(module, [], ("tools/list", {}),
                   _call("project_status", project=str(tmp_path)), cwd=tmp_path)
    tools = {tool["name"]: tool for tool in replies[0]["result"]["tools"]}
    assert "session_start" not in tools
    assert tools["project_status"]["inputSchema"]["required"] == ["project"]
    assert replies[1]["result"]["isError"]
    assert not (tmp_path / ".agent-sync").exists()



def test_linked_worktree_reads_main_database(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "main"
    worktree = tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    with AgentSync.init(root) as sync:
        sync.publish_event({"type": "finding_reported", "summary": "From main"})
    subprocess.run(["git", "add", ".agent-sync"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
         "commit", "-qm", "Initialize bookkeeping"], cwd=root, check=True,
    )
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(worktree)],
                   cwd=root, check=True)
    reply, = _rpc("agent_sync.moldarium", ["--project", "."], _call("event_list"),
                  cwd=worktree)
    assert _document(reply)["events"][0]["summary"] == "From main"
    assert not (worktree / ".agent-sync" / "runtime" / "state.db").exists()


def test_bookkeeping_cli_runs_without_legacy_setup(tmp_path, monkeypatch, capsys):
    from agent_sync import cli

    def forbidden(*args, **kwargs):
        raise AssertionError("Moldarium invoked legacy startup setup")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setattr(cli, "_startup_setup", forbidden)
    assert cli.moldarium_main(["init"]) == 0
    with AgentSync.open(tmp_path) as sync:
        sync.publish_event({"type": "task_completed", "summary": "Historical report"})
    assert cli.moldarium_main(["status"]) == 0
    capsys.readouterr()
    assert cli.moldarium_main(["hub", "--json"]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["projects"][0]["activity"][0]["summary"] == "Historical report"
    assert cli.moldarium_main(["changes", "--since", "0", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["events"][0]["summary"] == "Historical report"

    assert cli.moldarium_main(["guide"]) == 0
    assert "event_publish" in capsys.readouterr().out
    assert "delegate" not in cli._build_parser("moldarium").format_help()
    assert "delegate" in cli._build_parser("agent-sync").format_help()


@pytest.mark.parametrize("indexed", [False, True])
def test_fresh_agent_finds_decision_and_evidence_among_docs(tmp_path, monkeypatch, indexed):
    if indexed and not knowledge_index.fts5_available():
        pytest.skip("SQLite build lacks FTS5")
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "existing project"
    evidence = "Docs/phase-three.md"
    record_id = "moldarium.bookkeeping-mcp-boundary"
    with AgentSync.init(root) as sync:
        docs = root / "Docs"
        docs.mkdir()
        (root / evidence).write_text("# Phase three\nProject-bound bookkeeping MCP.", encoding="utf-8")
        for number in range(6):
            (docs / f"guide-{number}.md").write_text(
                "# Client guide\nThe bookkeeping MCP interface option is designed this way.",
                encoding="utf-8",
            )
        for id, statement, rationale, files in (
            (record_id, "Use project-bound MCP for Moldarium bookkeeping writes.",
             "Keep model launch and delegation in the legacy AgentSync entry point.", [evidence]),
            ("a.ui", "Document the dashboard interface.", "Review desktop shortcuts.", []),
            ("b.transport", "Test the MCP transport.", "Check stdio framing.", []),
            ("c.sessions", "Use stable IDs for session bookkeeping.", "Reuse IDs on retries.", []),
            ("d.other", "Document cache eviction.", "See the bookkeeping notes.", []),
        ):
            sync.put_knowledge(
                {"id": id, "category": "decision", "statement": statement,
                 "status": "proposed", "rationale": rationale, "files": files},
                expected_revision=0, author_kind="user",
            )
        if indexed:
            knowledge_index.index_project(sync, root)

    queries = ("bookkeeping MCP", "bookkeeping interface",
               "Why was the bookkeeping interface designed this way?")
    replies = _rpc(
        "agent_sync.moldarium", ["--project", "."],
        *(_call("knowledge_search", query=query, limit=3) for query in queries),
        _call("knowledge_search", query="bookkeeping interface", limit=3, all_docs=True),
        _call("knowledge_search", query="Where is the quasar observatory?"),
        _call("knowledge_get", id=record_id),
        cwd=root,
    )
    for reply in replies[:4]:
        hits = _document(reply)["hits"]
        assert len(hits) <= 3
        assert record_id in [hit["source_ref"] for hit in hits]
    assert _document(replies[0])["mode"] == ("fts5" if indexed else "fallback")
    assert _document(replies[2])["match"] == "partial"
    assert any(hit["source_kind"] == "doc" for hit in _document(replies[3])["hits"])
    assert _document(replies[4])["hits"] == []
    assert _document(replies[5])["supporting_files"] == [evidence]
