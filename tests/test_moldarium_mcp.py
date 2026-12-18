
"""Exercise old and new MCP clients against a shared project on stdio."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import tomllib

import pytest

from agent_sync import knowledge_index
from agent_sync.core import AgentSync


def _rpc(module, args, *requests, cwd, auto_register=False):
    messages = [
        {"jsonrpc": "2.0", "id": index, "method": method, "params": params}
        for index, (method, params) in enumerate(requests)
    ]
    env = {**os.environ, "USERPROFILE": str(cwd.parent), "HOME": str(cwd.parent)}
    if auto_register:
        env.pop("MOLDARIUM_AUTO_REGISTER", None)
    else:
        env["MOLDARIUM_AUTO_REGISTER"] = "off"
    completed = subprocess.run(
        [sys.executable, "-B", "-P", "-m", module, "mcp", *args],
        input="".join(json.dumps(message) + "\n" for message in messages),
        encoding="utf-8", capture_output=True, timeout=30, cwd=cwd,
        env=env,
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


def test_research_discovery_search_and_read_with_stale_index(tmp_path, monkeypatch):
    root = tmp_path / "project"
    research = root / "Docs" / "research"
    with AgentSync.init(root):
        pass
    with AgentSync.init(research) as sync:
        folder = research / "Docs" / "Reports" / "MilSim"
        folder.mkdir(parents=True)
        (folder / "Other.md").write_text("# Other\nShared pipeline", encoding="utf-8")
        knowledge_index.index_project(sync, research)
    (folder / "Sensors.md").write_text(
        "# Sensors\n\n## Architecture\nShared pipeline for all sensors.", encoding="utf-8",
    )
    (folder.parent / "Outside.md").write_text("# Outside\nShared pipeline", encoding="utf-8")
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"workspaces": [
        {"name": "research", "path": str(research), "type": "research"},
    ]}), encoding="utf-8")
    monkeypatch.setenv("MOLDARIUM_MCP_READ_ONLY", "1")
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "queries")
    launch = ["--project", "."]
    tools, reply, parent_search = _rpc(
        "agent_sync.moldarium", launch, ("tools/list", {}), _call("workspace_list"),
        _call("knowledge_search", query="Shared pipeline", all_docs=True),
        cwd=root,
    )
    assert "knowledge_put" not in {tool["name"] for tool in tools["result"]["tools"]}
    assert _document(parent_search)["hits"] == []
    workspace = next(w["id"] for w in _document(reply)["workspaces"] if w["name"] == "research")
    listing, search = _rpc(
        "agent_sync.moldarium", launch,
        _call("document_list", workspace=workspace, folder="Docs/Reports", recursive=False),
        _call("search_registered_projects", workspace=workspace, folder="Docs/Reports/MilSim",
              source_kind="doc", query="shared pipeline"),
        cwd=root,
    )
    assert _document(listing)["folders"] == ["Docs/Reports/MilSim"]
    result = _document(search)
    assert result["total"] == 2
    assert result["coverage"][0]["missing_or_stale"] == 1
    hit = next(h for h in result["hits"] if h["source_ref"].endswith("/Sensors.md"))
    assert hit["section"] == "Architecture"
    read, escape = _rpc(
        "agent_sync.moldarium", launch,
        _call("document_read", workspace=workspace, source_ref=hit["source_ref"],
              start_line=hit["start_line"], expected_digest=hit["digest"]),
        _call("document_read", workspace=workspace, source_ref="../README.md"),
        cwd=root,
    )
    assert _document(read)["content"] == "Shared pipeline for all sensors."
    assert escape["result"]["isError"]
    assert not registry.with_name("search-telemetry.db").exists()


def test_hybrid_mcp_finds_nonlexical_passage_and_excludes_stale_embeddings(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from agent_sync import embeddings

    root = tmp_path / "project"
    with AgentSync.init(root) as sync:
        folder = root / "Docs" / "Reports" / "MilSim"
        folder.mkdir(parents=True)
        live = folder / "Signals.md"
        live.write_text("# Systems\n\n## Common transport\nEmitters share an event bus.", encoding="utf-8")
        stale = folder / "Stale.md"
        stale.write_text("# Old material", encoding="utf-8")
        (folder.parent / "Outside.md").write_text("# Outside scope", encoding="utf-8")
        embeddings.index_embeddings(
            sync, root, model="trial",
            embed_fn=lambda texts: [[1.0, 0.0] if "event bus" in text or "Systems" not in text
                                     else [0.0, 1.0] for text in texts],
        )
    stale.write_text("# Replaced material", encoding="utf-8")

    class Embedder(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert payload["model"] == "trial"
            body = b'{"embeddings":[[1.0,0.0]]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    monkeypatch.setenv("MOLDARIUM_SEMANTIC_MODEL", "trial")
    monkeypatch.delenv("MOLDARIUM_SEMANTIC_MODEL_PATH", raising=False)
    monkeypatch.setenv("MOLDARIUM_MCP_READ_ONLY", "1")
    args = {"query": "how can unlike components cooperate", "folder": "Docs/Reports/MilSim"}
    with HTTPServer(("127.0.0.1", 0), Embedder) as server:
        monkeypatch.setenv("MOLDARIUM_SEMANTIC_ENDPOINT", f"http://127.0.0.1:{server.server_port}/api/embed")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            baseline, hybrid = _rpc(
                "agent_sync.moldarium", ["--project", "."],
                _call("knowledge_search", **args),
                _call("knowledge_search", mode="hybrid", **args), cwd=root,
            )
        finally:
            server.shutdown()
            thread.join()
    assert _document(baseline)["hits"] == []
    result = _document(hybrid)
    assert result["mode"] == "hybrid"
    hit, = result["hits"]
    assert hit["source_ref"] == "Docs/Reports/MilSim/Signals.md"
    assert hit["matched_by"] == ["semantic"]
    assert hit["start_line"] == 3
    assert hit["section"] == "Common transport"
    monkeypatch.delenv("MOLDARIUM_SEMANTIC_MODEL")
    fallback, = _rpc(
        "agent_sync.moldarium", ["--project", "."],
        _call("knowledge_search", mode="hybrid", **args), cwd=root,
    )
    assert _document(fallback)["semantic"]["status"] == "model_not_configured"
    assert _document(fallback)["mode"] == "live_text"


def test_bound_moldarium_and_legacy_share_bookkeeping(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.delenv("AGENT_SYNC_LEGACY_DELEGATION", raising=False)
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
        _call("context"),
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
    snapshot = _document(replies[12])["snapshot"]
    assert "event_publish" in snapshot and "search_registered_projects" in snapshot
    assert "agent-sync publish" not in snapshot
    assert "session mcp" not in snapshot

    legacy = _rpc("agent_sync", [], initialize, list_tools,
                  _call("knowledge_get", project=str(root), id=record["id"]), cwd=root)
    assert legacy[0]["result"]["serverInfo"]["name"] == "agent-sync"
    assert "delegate" not in {tool["name"] for tool in legacy[1]["result"]["tools"]}
    assert _document(legacy[2])["record"]["statement"] == record["statement"]


def test_generated_config_and_unbound_mode(tmp_path):
    module = "agent_sync.moldarium"
    config = subprocess.check_output(
        [sys.executable, "-B", "-m", module, "mcp", "--config", "--project", "."],
        encoding="utf-8", cwd=tmp_path,
    )
    server = tomllib.loads(config)["mcp_servers"]["moldarium"]
    assert server["args"] == ["-P", "-m", module, "mcp", "--project", str(tmp_path)]
    assert server["env_vars"] == [
        "AGENT_SYNC_DB", "MOLDARIUM_SEARCH_TELEMETRY", "MOLDARIUM_AUTO_REGISTER",
    ]

    replies = _rpc(module, [], ("tools/list", {}),
                   _call("project_status", project=str(tmp_path)), cwd=tmp_path)
    tools = {tool["name"]: tool for tool in replies[0]["result"]["tools"]}
    assert "session_start" not in tools
    assert tools["project_status"]["inputSchema"]["required"] == ["project"]
    assert replies[1]["result"]["isError"]
    assert "moldarium init" in replies[1]["result"]["content"][0]["text"]
    assert not (tmp_path / ".agent-sync").exists()



def test_linked_worktree_reads_main_database(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "main"
    worktree = tmp_path / "linked"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    with AgentSync.init(root) as sync:
        (root / "proof.txt").write_text("original evidence", encoding="utf-8")
        sync.put_knowledge(
            {"id": "test.finding", "category": "decision", "status": "proposed",
             "statement": "Archive fingerprints", "files": ["proof.txt"]},
            expected_revision=0, author_kind="user",
        )
        sync.publish_event({"type": "finding_reported", "summary": "From main"})
    subprocess.run(["git", "add", ".agent-sync", "proof.txt"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
         "commit", "-qm", "Initialize bookkeeping"], cwd=root, check=True,
    )
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(worktree)],
                   cwd=root, check=True)
    (worktree / "proof.txt").write_text("changed linked evidence", encoding="utf-8")
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"workspaces": [
        {"name": "Main", "path": str(root), "type": "project"},
        {"name": "Linked", "path": str(worktree), "type": "project"},
    ]}), encoding="utf-8")
    reply, search = _rpc(
        "agent_sync.moldarium", ["--project", "."], _call("event_list"),
        _call("search_registered_projects", query="archive fingerprints"), cwd=worktree,
    )
    assert _document(reply)["events"][0]["summary"] == "From main"
    assert not (worktree / ".agent-sync" / "runtime" / "state.db").exists()
    hit, = _document(search)["hits"]
    assert hit["source"]["project"] == str(worktree)
    assert hit["source"]["scope"] == "this_project"
    assert hit["needs_review"] is True


def test_bookkeeping_cli_runs_without_legacy_setup(tmp_path, monkeypatch, capsys):
    from agent_sync import cli

    def forbidden(*args, **kwargs):
        raise AssertionError("Moldarium invoked legacy startup setup")

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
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
    assert _document(replies[0])["mode"] == "live_text"
    assert _document(replies[0])["coverage"]["indexed_current"] == (5 if indexed else 0)
    assert _document(replies[2])["match"] == "partial"
    assert any(hit["source_kind"] == "doc" for hit in _document(replies[3])["hits"])
    assert _document(replies[4])["hits"] == []
    assert _document(replies[5])["supporting_files"] == [evidence]


@pytest.mark.parametrize("bound", [True, False])
def test_registered_search_returns_only_opted_in_sources(tmp_path, monkeypatch, bound):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    home = tmp_path
    root = home / "working checkout"
    research = home / "research checkout"
    private = home / "private checkout"
    absent = home / "moved checkout"
    for path in (root, research, private):
        with AgentSync.init(path) as sync:
            for number in range(5):
                sync.put_knowledge(
                    {"id": f"proof.{number}", "category": "decision",
                     "statement": f"Archive fingerprints from {path.name}",
                     "status": "proposed"},
                    expected_revision=0, author_kind="user",
                )
    registry = home / ".moldarium" / "workspaces.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"workspaces": [
        {"name": "Research", "path": str(research), "type": "research"},
        {"name": "Project", "path": str(root), "type": "project"},
        {"name": "Moved", "path": str(absent), "type": "project"},
    ]}), encoding="utf-8-sig")
    project = {} if bound else {"project": str(root)}
    args = ["--project", "."] if bound else []
    tools, reply, capped, local = _rpc(
        "agent_sync.moldarium", args, ("tools/list", {}),
        _call("search_registered_projects", query="archive fingerprints", **project),
        _call("search_registered_projects", query="archive fingerprints", limit=1, **project),
        _call("knowledge_search", query="archive fingerprints", **project),
        cwd=root,
    )
    tool = next(t for t in tools["result"]["tools"] if t["name"] == "search_registered_projects")
    assert tool["annotations"]["readOnlyHint"]
    assert ("project" in tool["inputSchema"]["properties"]) is not bound
    result = _document(reply)
    hits = result["hits"]
    assert len(hits) == result["total"] == 10
    assert [hit["source"]["project"] for hit in hits] == [str(root), str(research)] * 5
    assert hits[0]["source"] == {
        "name": "Project", "project": str(root), "workspace_type": "project",
        "scope": "this_project",
    }
    assert hits[1]["source"] == {
        "name": "Research", "project": str(research), "workspace_type": "research",
        "scope": "other_project",
    }
    assert hits[0]["record_id"] == hits[1]["record_id"] == "proof.0"
    assert hits[0]["revision"] == 1
    assert hits[0]["status"] == "proposed"
    assert hits[0]["needs_review"] is False
    assert "private checkout" not in json.dumps(result)
    assert len(result["unavailable_workspaces"]) == 1
    assert result["unavailable_workspaces"][0]["project"] == str(absent)
    assert not absent.exists()
    assert len(_document(capped)["hits"]) == 1
    assert len(_document(local)["hits"]) == 5
    assert "research checkout" not in json.dumps(_document(local))
    for path in (root, research, private):
        with AgentSync.open_readonly(path) as sync:
            assert sync.revision() == 5
            assert not knowledge_index.index_path(sync).exists()

    registry.write_text('{"workspaces":[]}', encoding="utf-8")
    reply, = _rpc("agent_sync.moldarium", args,
                  _call("search_registered_projects", query="archive", **project), cwd=root)
    assert _document(reply)["hits"] == []
    legacy, = _rpc("agent_sync", [], ("tools/list", {}), cwd=root)
    assert all(t["name"] != "search_registered_projects" for t in legacy["result"]["tools"])
    assert not (home / ".moldarium" / "search-telemetry.db").exists()


@pytest.mark.parametrize("drift", ["revision", "new record", "new match"])
def test_registered_search_returns_live_results_when_index_is_stale(tmp_path, monkeypatch, drift):
    if not knowledge_index.fts5_available():
        pytest.skip("SQLite build lacks FTS5")
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "existing project"
    record = {"id": "decision", "category": "decision", "status": "proposed",
              "statement": "Archive fingerprints include obsolete detail", "files": ["proof.txt"]}
    with AgentSync.init(root) as sync:
        proof = root / "proof.txt"
        proof.write_text("original evidence", encoding="utf-8")
        sync.put_knowledge(record, expected_revision=0, author_kind="user")
        if drift == "new match":
            sync.put_knowledge(
                {**record, "id": "new.finding", "statement": "An unrelated conclusion"},
                expected_revision=0, author_kind="user",
            )
        knowledge_index.index_project(sync, root)
        if drift == "revision":
            sync.put_knowledge({**record, "statement": "Archive fingerprints include corrected detail"},
                               expected_revision=1, author_kind="user")
        else:
            sync.put_knowledge(
                {**record, "id": "new.finding", "statement": "Archive fingerprints preserve evidence"},
                expected_revision=1 if drift == "new match" else 0, author_kind="user",
            )
        proof.write_text("edited evidence", encoding="utf-8")
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"workspaces": [
        {"name": "This research", "path": str(root), "type": "research"},
    ]}), encoding="utf-8")
    reply, = _rpc("agent_sync.moldarium", ["--project", "."],
                  _call("search_registered_projects", query="archive fingerprints"), cwd=root)
    hits = {hit["record_id"]: hit for hit in _document(reply)["hits"]}
    hit = hits["decision"]
    if drift == "revision":
        assert hit["revision"] == 2
        assert "corrected detail" in hit["snippet"]
    else:
        assert hits["new.finding"]["revision"] == (2 if drift == "new match" else 1)
    assert hit["needs_review"] is True
    assert hit["source"]["scope"] == "this_project"
    assert hit["source"]["workspace_type"] == "research"


def test_registered_search_preserves_healthy_hits_after_decode_error(tmp_path, monkeypatch):
    from agent_sync import mcp_server, retrieval, workspace_registry

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    healthy, damaged = tmp_path / "healthy", tmp_path / "damaged"
    for root in (healthy, damaged):
        with AgentSync.init(root) as sync:
            sync.put_knowledge(
                {"id": "archive", "category": "decision", "status": "proposed",
                 "statement": "Archive fingerprints"},
                expected_revision=0, author_kind="user",
            )
    monkeypatch.setattr(workspace_registry, "load_workspaces", lambda: [
        workspace_registry.Workspace("Damaged", damaged, "research"),
        workspace_registry.Workspace("Healthy", healthy, "project"),
    ])
    original_search = retrieval.search

    def search(sync, *args, **kwargs):
        if sync.root == damaged:
            raise json.JSONDecodeError("Invalid stored record", "", 0)
        return original_search(sync, *args, **kwargs)

    monkeypatch.setattr(retrieval, "search", search)
    result = mcp_server._search_registered_projects(
        {"project": str(tmp_path), "query": "archive fingerprints"}, threading.Event(),
    )
    hit, = result["hits"]
    unavailable, = result["unavailable_workspaces"]
    assert hit["source"]["project"] == str(healthy)
    assert unavailable["project"] == str(damaged)


def test_registered_search_empty_invalid_and_override(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "existing project"
    with AgentSync.init(root):
        pass
    args = ["--project", "."]
    request = _call("search_registered_projects", query="archive")
    reply, blank, injection = _rpc(
        "agent_sync.moldarium", args, request,
        _call("search_registered_projects", query=" "),
        _call("search_registered_projects", query="archive", project=str(tmp_path)), cwd=root,
    )
    assert _document(reply)["searched_workspaces"] == []
    assert blank["error"]["code"] == -32602
    assert injection["error"]["code"] == -32602
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"workspaces": [
        {"name": "Network", "path": "//server/share", "type": "research"},
    ]}), encoding="utf-8")
    reply, = _rpc("agent_sync.moldarium", args, request, cwd=root)
    assert reply["result"]["isError"]
    assert "absolute local path" in reply["result"]["content"][0]["text"]
    monkeypatch.setenv("AGENT_SYNC_DB", str(root / ".agent-sync" / "runtime" / "state.db"))
    reply, = _rpc("agent_sync.moldarium", args, request, cwd=root)
    assert reply["result"]["isError"]
    assert "AGENT_SYNC_DB" in reply["result"]["content"][0]["text"]


@pytest.mark.parametrize("logging_mode", [None, "metrics", "queries"])
def test_search_telemetry_separates_calls_from_project_state(tmp_path, monkeypatch, logging_mode):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    if logging_mode is None:
        monkeypatch.delenv("MOLDARIUM_SEARCH_TELEMETRY", raising=False)
    else:
        monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", logging_mode)
    root = tmp_path / "workspace"
    research = tmp_path / "research"
    with AgentSync.init(root):
        pass
    with AgentSync.init(research) as sync:
        sync.put_knowledge(
            {"id": "test.result", "category": "decision",
             "statement": "A café finding with an internal snippet", "status": "proposed"},
            expected_revision=0, author_kind="user",
        )
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"workspaces": [
        {"name": "Research", "path": str(research), "type": "research"},
        {"name": "Missing", "path": str(tmp_path / "missing"), "type": "project"},
    ]}), encoding="utf-8")
    initialize = "initialize", {"protocolVersion": "2025-06-18",
                                "clientInfo": {"name": "Eval client", "version": "1.2"}}
    _, tools, reply, invalid, _ = _rpc(
        "agent_sync.moldarium", ["--project", "."], initialize, ("tools/list", {}),
        _call("search_registered_projects", query="café", limit=3, caller_type="agent"),
        _call("search_registered_projects", query="", caller_type="not-a-type"),
        _call("project_status"),
        cwd=root,
    )
    tool = next(t for t in tools["result"]["tools"] if t["name"] == "search_registered_projects")
    assert not tool["annotations"]["readOnlyHint"]
    assert invalid["error"]["code"] == -32602
    assert len(_document(reply)["hits"]) == 1
    registry.unlink()
    empty, = _rpc(
        "agent_sync.moldarium", [],
        _call("search_registered_projects", query="another query", project=str(root)), cwd=root,
    )
    assert _document(empty)["hits"] == []
    registry.write_text("invalid json", encoding="utf-8")
    error, = _rpc(
        "agent_sync.moldarium", ["--project", "."],
        _call("search_registered_projects", query="error call", caller_type="automation"), cwd=root,
    )
    assert error["result"]["isError"]

    database = registry.with_name("search-telemetry.db")
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        from agent_sync import search_telemetry as _st

        success, rejected, no_hits, failed = conn.execute(
            "SELECT * FROM search_calls WHERE tool_name = ? ORDER BY call_id",
            (_st.TOOL_NAME,),
        ).fetchall()
        all_rows = conn.execute("SELECT * FROM search_calls ORDER BY call_id").fetchall()
        status, = [row for row in all_rows if row["tool_name"] == "project_status"]
        # Non-search tools are logged as metrics only: no query text, no path.
        assert status["query_text"] is None and status["project_path"] is None
        assert status["workspace_id"] == _st.workspace_id(str(root))
    expected_size = len(reply["result"]["content"][0]["text"].encode("utf-8"))
    assert success["tool_name"] == "search_registered_projects"
    assert success["server_mode"] == "bound"
    assert success["caller_type"] == "agent"
    assert (success["client_name"], success["client_version"]) == ("Eval client", "1.2")
    assert success["query_text"] == (None if logging_mode == "metrics" else "café")
    assert success["query_chars"] == 4
    assert success["requested_limit"] == 3
    assert success["outcome"] == "partial"
    assert success["duration_ms"] >= 0
    assert success["response_bytes"] == expected_size
    assert success["estimated_returned_tokens"] == (expected_size + 3) // 4
    assert success["hit_count"] == success["other_workspace_hits"] == success["research_hits"] == 1
    assert success["searched_workspaces"] == success["unavailable_workspaces"] == 1
    assert rejected["outcome"] == "invalid_params"
    assert rejected["caller_type"] == "unknown"
    assert no_hits["outcome"] == "empty"
    assert no_hits["hit_count"] == 0
    assert no_hits["server_mode"] == "unbound"
    assert no_hits["client_name"] is None
    assert failed["outcome"] == "error"
    assert failed["caller_type"] == "automation"
    assert failed["hit_count"] is None
    with AgentSync.open_readonly(root) as sync:
        assert sync.revision() == 0
    with AgentSync.open_readonly(research) as sync:
        assert sync.revision() == 1


def test_search_survives_unavailable_telemetry_store(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "queries")
    root = tmp_path / "workspace"
    with AgentSync.init(root):
        pass
    log_path = tmp_path / ".moldarium" / "search-telemetry.db"
    log_path.parent.mkdir()
    log_path.mkdir()
    reply, = _rpc("agent_sync.moldarium", ["--project", "."],
                  _call("search_registered_projects", query="archive"), cwd=root)
    assert _document(reply)["hits"] == []
    assert log_path.is_dir()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
@pytest.mark.parametrize("existing", [False, True])
def test_search_telemetry_file_has_owner_only_mode(tmp_path, monkeypatch, existing):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "queries")
    root = tmp_path / "workspace"
    with AgentSync.init(root):
        pass
    log_path = tmp_path / ".moldarium" / "search-telemetry.db"
    log_path.parent.mkdir(mode=0o755)
    if existing:
        log_path.touch()
        log_path.chmod(0o644)
    reply, = _rpc("agent_sync.moldarium", ["--project", "."],
                  _call("search_registered_projects", query="archive"), cwd=root)
    assert _document(reply)["hits"] == []
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    with sqlite3.connect(log_path) as conn:
        assert conn.execute("SELECT query_text FROM search_calls").fetchone() == ("archive",)


def test_bound_mcp_announces_without_agent_calls_and_honors_opt_out(tmp_path, monkeypatch):
    from agent_sync import workspace_registry

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    research = tmp_path / "research"
    with AgentSync.init(research) as sync:
        sync.put_knowledge(
            {"id": "test.colab", "category": "decision", "status": "proposed",
             "statement": "Colab compute units"},
            expected_revision=0, author_kind="user",
        )
    request = _call("search_registered_projects", project=str(research), query="Colab")
    unbound, = _rpc("agent_sync.moldarium", [], request, cwd=research, auto_register=True)
    assert _document(unbound)["searched_workspaces"] == []
    assert not workspace_registry.registry_path().exists()
    _rpc("agent_sync.moldarium", ["--project", "."], ("tools/list", {}),
         cwd=research, auto_register=True)
    reply, = _rpc("agent_sync.moldarium", [], request, cwd=research, auto_register=True)
    hit, = _document(reply)["hits"]
    assert hit["record_id"] == "test.colab"
    assert hit["source"]["workspace_type"] == "research"

    config_path = research / ".agent-sync" / "config.json"
    config_path.write_text('{"schema_version":1,"moldarium":{"auto_register":false}}',
                           encoding="utf-8-sig")
    reply, = _rpc("agent_sync.moldarium", [], request, cwd=research, auto_register=True)
    assert _document(reply)["hits"] == []
    assert len(workspace_registry.load_workspaces()) == 1
    _rpc("agent_sync.moldarium", ["--project", "."], ("tools/list", {}),
         cwd=research, auto_register=True)
    assert workspace_registry.load_workspaces() == []


def test_retrieval_rejects_record_kind_with_folder_or_doc_kind(tmp_path):
    from agent_sync import retrieval
    from agent_sync.errors import ValidationError

    with AgentSync.init(tmp_path / "proj") as sync:
        sync.put_knowledge({
            "id": "a.one", "category": "decision", "status": "proposed",
            "statement": "Decoder rejects unknown fields",
        }, expected_revision=0, author_kind="user")
        for kwargs in (
            {"kind": "record", "folder": "src"},
            {"kind": "record", "doc_kind": "report"},
        ):
            with pytest.raises(ValidationError) as exc:
                retrieval.search(sync, "decoder", **kwargs)
            assert exc.value.field == "kind"
            assert "cannot be combined" in str(exc.value)


def test_knowledge_search_classifies_and_filters_doc_kinds(tmp_path):
    root = tmp_path / "doc-kinds"
    with AgentSync.init(root) as sync:
        sync.put_knowledge(
            {"id": "dec.boundary", "category": "decision", "status": "accepted",
             "statement": "Signal token for boundary decision"},
            expected_revision=0, author_kind="user",
        )
    (root / "Docs" / "Handoffs").mkdir(parents=True, exist_ok=True)
    (root / "Docs" / "Reports").mkdir(parents=True, exist_ok=True)
    (root / "Docs" / "Tasks").mkdir(parents=True, exist_ok=True)
    (root / "Docs" / "Handoffs" / "H-01.md").write_text("# Handoff One\nSignal token in handoff", encoding="utf-8")
    (root / "Docs" / "Reports" / "R-01.md").write_text("# Report One\nSignal token in report", encoding="utf-8")
    (root / "Docs" / "Tasks" / "T-01.md").write_text("# Task One\nSignal token in task", encoding="utf-8")
    (root / "Docs" / "Architecture.md").write_text("# Architecture\nSignal token in arch", encoding="utf-8")

    # Fallback mode (before index.db exists) and FTS5 mode (after index_project).
    for build_index in (False, True):
        if build_index:
            with AgentSync.open_readonly(root) as sync:
                knowledge_index.index_project(sync, root)
        all_reply, handoff_reply, report_reply = _rpc(
            "agent_sync.moldarium", ["--project", "."],
            _call("knowledge_search", query="Signal token", all_docs=True, limit=10),
            _call("knowledge_search", query="Signal token", doc_kind="handoff", limit=10),
            _call("knowledge_search", query="Signal token", doc_kind="report", limit=10),
            cwd=root,
        )
        all_hits = _document(all_reply)["hits"]
        doc_hits = [h for h in all_hits if h["source_kind"] == "doc"]
        assert doc_hits and all("doc_kind" in h for h in doc_hits)
        assert all("doc_kind" not in h for h in all_hits if h["source_kind"] == "record")

        h_hits = _document(handoff_reply)["hits"]
        assert [(h["source_ref"], h["doc_kind"]) for h in h_hits] == [
            ("Docs/Handoffs/H-01.md", "handoff"),
        ]
        r_hits = _document(report_reply)["hits"]
        assert [(h["source_ref"], h["doc_kind"]) for h in r_hits] == [
            ("Docs/Reports/R-01.md", "report"),
        ]


def test_telemetry_logs_all_tools_and_gathers_summary(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "queries")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "proj"
    with AgentSync.init(root) as sync:
        sync.put_knowledge(
            {"id": "rec.one", "category": "decision", "status": "accepted",
             "statement": "Telemetry logs all tools"},
            expected_revision=0, author_kind="user",
        )

    _rpc(
        "agent_sync.moldarium", ["--project", "."],
        _call("knowledge_search", query="Telemetry", caller_model="Claude", caller_model_version="5.5 Haiku"),
        _call("knowledge_get", id="rec.one", caller_model="GPT", caller_model_version="6.2 Astra"),
        _call("context"),
        _call("project_status"),
        cwd=root,
        auto_register=True,
    )
    from agent_sync import search_telemetry as _st

    summary = _st.gather_telemetry()
    by_tool = {row["tool_name"]: row for row in summary["mcp"]["by_tool"]}
    assert set(by_tool) == {"knowledge_search", "knowledge_get", "context", "project_status"}
    assert by_tool["knowledge_search"]["ok_calls"] == 1
    get = by_tool["knowledge_get"]
    assert get["avg_tokens"] > 0 and get["max_tokens"] >= get["avg_tokens"]
    by_model = {(row["caller_model"], row["caller_model_version"]): row for row in summary["mcp"]["by_model"]}
    assert ("Claude", "5.5 Haiku") in by_model
    assert ("GPT", "6.2 Astra") in by_model
    workspace, = summary["mcp"]["by_workspace"]
    assert (workspace["name"], workspace["calls"]) == ("proj", 4)
    assert summary["mcp"]["by_client"] and summary["mcp"]["first_recorded_at"]
    assert summary["workspaces"][0]["name"] == "proj"
    assert summary["workspaces"][0]["records_total"] == 1
    database = tmp_path / ".moldarium" / "search-telemetry.db"
    with sqlite3.connect(database) as conn:
        rows = conn.execute(
            "SELECT tool_name, query_text, project_path, session_id FROM search_calls "
            "ORDER BY call_id").fetchall()
    # Query text only for searches; paths and session IDs never.
    assert rows == [("knowledge_search", "Telemetry", None, None),
                    ("knowledge_get", None, None, None),
                    ("context", None, None, None),
                    ("project_status", None, None, None)]


def test_telemetry_prunes_oldest_rows(tmp_path, monkeypatch):
    from agent_sync import search_telemetry as _st

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv(_st.MAX_ROWS_ENV, "100")
    result = {"content": [{"type": "text", "text": "{}"}], "isError": False}
    for _ in range(105):
        _st.record_call("metrics", tool_name="project_status", arguments={}, result=result,
                        invalid_message=None, duration_ms=1.0, client_info={}, bound=True)
    with sqlite3.connect(tmp_path / ".moldarium" / "search-telemetry.db") as conn:
        count, low = conn.execute("SELECT COUNT(*), MIN(call_id) FROM search_calls").fetchone()
    assert (count, low) == (100, 6)


def test_blocking_wait_is_logged(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "metrics")
    monkeypatch.setenv("AGENT_SYNC_LEGACY_DELEGATION", "1")
    root = tmp_path / "proj"
    AgentSync.init(root).close()
    _rpc("agent_sync", [],
         _call("wait", project=str(root), delegation="missing", timeout_seconds=1),
         _call("wait", project=str(root), timeout_seconds=0), cwd=root)
    with sqlite3.connect(tmp_path / ".moldarium" / "search-telemetry.db") as conn:
        rows = conn.execute(
            "SELECT tool_name, outcome, error_class FROM search_calls ORDER BY call_id").fetchall()
    assert sorted(row[1] for row in rows) == ["error", "invalid_params"]
    assert {row[0] for row in rows} == {"wait"}
    assert all(row[2] for row in rows)


def test_telemetry_migrates_legacy_db_with_unk_model(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    db = tmp_path / ".moldarium" / "search-telemetry.db"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE search_calls ("
            "call_id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, "
            "tool_name TEXT NOT NULL, server_mode TEXT NOT NULL, "
            "caller_type TEXT NOT NULL, client_name TEXT, client_version TEXT, "
            "query_text TEXT, query_chars INTEGER, requested_limit INTEGER, "
            "outcome TEXT NOT NULL, duration_ms REAL NOT NULL, "
            "response_bytes INTEGER NOT NULL, estimated_returned_tokens INTEGER NOT NULL, "
            "hit_count INTEGER, other_workspace_hits INTEGER, research_hits INTEGER, "
            "searched_workspaces INTEGER, unavailable_workspaces INTEGER)"
        )
        conn.execute(
            "INSERT INTO search_calls (recorded_at, tool_name, server_mode, caller_type, "
            "outcome, duration_ms, response_bytes, estimated_returned_tokens, hit_count) "
            "VALUES ('2026-12-11T00:00:00Z', 'search_registered_projects', 'unbound', 'agent', "
            "'empty', 1.0, 50, 13, 0)"
        )

    from agent_sync import search_telemetry as _st

    _st.record_call(
        "queries", tool_name="context", arguments={"caller_model": "Gemini", "caller_model_version": "4 Hydrogen"},
        result={"content": [{"type": "text", "text": "{}"}], "isError": False, "structuredContent": {}},
        invalid_message=None, duration_ms=2.0, client_info={}, bound=True,
    )
    summary = _st.gather_telemetry(include_workspaces=False)
    by_model = {(row["caller_model"], row["caller_model_version"]): row for row in summary["mcp"]["by_model"]}
    assert ("unk", None) in by_model
    assert ("Gemini", "4 Hydrogen") in by_model


def test_registered_search_includes_research_reports_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    proj = tmp_path / "proj"
    res = tmp_path / "research"
    with AgentSync.init(proj):
        pass
    with AgentSync.init(res):
        pass
    (proj / "Docs" / "Tasks").mkdir(parents=True)
    (proj / "Docs" / "Tasks" / "T-01.md").write_text("# Task\nUnique harmonic signal", encoding="utf-8")
    (res / "Docs" / "Reports").mkdir(parents=True)
    (res / "Docs" / "Reports" / "Theory.md").write_text("# Theory\nUnique harmonic signal", encoding="utf-8")

    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"workspaces": [
        {"name": "proj", "path": str(proj), "type": "project"},
        {"name": "research", "path": str(res), "type": "research"},
    ]}), encoding="utf-8")

    default_reply, all_docs_reply = _rpc(
        "agent_sync.moldarium", ["--project", "."],
        _call("search_registered_projects", query="Unique harmonic signal"),
        _call("search_registered_projects", query="Unique harmonic signal", all_docs=True),
        cwd=proj,
    )
    default_hits = _document(default_reply)["hits"]
    assert len(default_hits) == 1
    assert default_hits[0]["source"]["workspace_type"] == "research"
    assert default_hits[0]["doc_kind"] == "report"
    assert default_hits[0]["source_ref"] == "Docs/Reports/Theory.md"

    all_hits = _document(all_docs_reply)["hits"]
    assert len(all_hits) == 2

def test_documented_mcp_only_profile_and_examples(tmp_path, monkeypatch):
    import re
    from pathlib import Path

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.delenv("MOLDARIUM_MCP_READ_ONLY", raising=False)
    guide = (Path(__file__).resolve().parents[1] / "Docs/MCP.md").read_text(encoding="utf-8")
    config, *examples = [json.loads(block) for block in re.findall(
        r"```json\n(.*?)\n```", guide.split("## 1. Server")[0], re.S)]
    assert list(config) == ["mcpServers"]
    assert set(config["mcpServers"]) == {"moldarium"}
    profile = config["mcpServers"]["moldarium"]
    assert set(profile) == {"command", "args"}
    assert profile["args"][:-1] == ["-P", "-m", "agent_sync.moldarium", "mcp", "--project"]
    root = tmp_path / "My Project"
    with AgentSync.init(root):
        pass
    replies = _rpc("agent_sync.moldarium", ["--project", str(root)],
                   ("initialize", {"protocolVersion": "2025-06-18"}), ("tools/list", {}),
                   _call("session_start", session_id="trial", agent="test"),
                   *(_call("knowledge_put", **example) for example in examples),
                   *(_call("knowledge_get", id=e["record"]["id"]) for e in examples),
                   _call("session_end", session_id="trial"), cwd=root)
    assert len(examples) == 3
    assert [e["record"]["category"] for e in examples] == ["experiment", "rejected_approach", "procedure"]
    assert len(replies) == 4 + 2 * len(examples)
    from agent_sync import installer
    for path, event in ((installer.settings_path(root), "UserPromptSubmit"),
                        (installer.agy_hooks_path(root), "PreInvocation")):
        row = next(line for line in guide.splitlines()
                   if path.relative_to(root).as_posix() in line)
        assert event in row and "SessionStart" in row
        assert not path.exists()
    for reply in replies[2:]:
        assert not reply["result"]["isError"], reply
    for example, reply in zip(examples, replies[3 + len(examples):3 + 2 * len(examples)]):
        record = _document(reply)["record"]
        for field, value in example["record"].items():
            assert record[field] == value


def test_agents_cannot_reach_graph_or_nli(tmp_path, monkeypatch):
    """Graph associations and NLI conflicts are user-facing web UI features only."""
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_EXPERIMENTAL_NLI", "1")
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    AgentSync.init(tmp_path).close()
    replies = _rpc("agent_sync.moldarium", ["--project", str(tmp_path)], ("tools/list", {}), cwd=tmp_path)
    text = json.dumps(replies[0]["result"]["tools"]).lower()
    for word in ("graph", "nli", "association", "entail"):
        assert word not in text
    from pathlib import Path
    source = (Path(__file__).parents[1] / "src" / "agent_sync" / "mcp_server.py").read_text(encoding="utf-8")
    for module in ("library_graph", "nli", "research_web"):
        assert f"import {module}" not in source and f".{module} import" not in source
