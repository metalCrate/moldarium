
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
    assert server["env_vars"] == [
        "AGENT_SYNC_DB", "MOLDARIUM_SEARCH_TELEMETRY", "MOLDARIUM_AUTO_REGISTER",
    ]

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
    assert _document(replies[0])["mode"] == ("fts5" if indexed else "fallback")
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
    assert len(hits) == 6
    assert [hit["source"]["project"] for hit in hits] == [str(root), str(research)] * 3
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
    from agent_sync import mcp_server, workspace_registry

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
    original_search = knowledge_index.search_current_records

    def search(sync, *args, **kwargs):
        if sync.root == damaged:
            raise json.JSONDecodeError("Invalid stored record", "", 0)
        return original_search(sync, *args, **kwargs)

    monkeypatch.setattr(knowledge_index, "search_current_records", search)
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
        success, rejected, no_hits, failed = conn.execute(
            "SELECT * FROM search_calls ORDER BY call_id",
        ).fetchall()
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
