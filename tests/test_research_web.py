import http.client
import json
import os
from pathlib import Path
import sys
from threading import Thread
import types
from urllib.parse import urlencode

import pytest

from agent_sync import cli, knowledge_index, research_web, workspace_registry
from agent_sync.core import AgentSync


@pytest.fixture
def importer(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    roots = [tmp_path / "Research One", tmp_path / "Research Two"]
    for root in roots:
        with AgentSync.init(root):
            pass
    with research_web.ResearchServer(roots) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server, roots
        finally:
            server.shutdown()
            thread.join()


def _request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


def test_web_import_serves_local_assets_and_indexes_selected_report(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    for path in ("/", "/app.js", "/app.css"):
        status, headers, body = _request(server, "GET", path)
        assert status == 200 and body
        assert headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"
        assert server.token.encode("ascii") not in body
    status, _, body = _request(server, "GET", "/api/workspaces", headers=auth)
    assert status == 200
    assert [entry["path"] for entry in json.loads(body)["workspaces"]] == list(map(str, roots))
    headers = {
        **auth, "Origin": server.origin, "Content-Type": "application/octet-stream",
    }
    original = b"# Downloaded research\nArchive fingerprints"
    path = "/api/import?" + urlencode({"workspace": "1", "name": "Gemini report.txt"})
    assert _request(server, "POST", path, original, headers)[0] == 200
    status, _, body = _request(server, "POST", path, original, headers)
    assert status == 200
    result = json.loads(body)
    assert result["indexed"] and not result["copied"]
    assert result["path"] == str(roots[1] / "Docs" / "Reports" / "Gemini report.md")
    assert not (roots[0] / "Docs" / "Reports").exists()
    assert (roots[1] / "Docs" / "Reports" / "Gemini report.md").read_bytes() == original
    with AgentSync.open_readonly(roots[1]) as sync:
        result = knowledge_index.search_index(sync, roots[1], "archive fingerprints", kind="doc")
        assert result["hits"][0]["source_ref"] == "Docs/Reports/Gemini report.md"
        assert sync.revision() == 0


def test_integrated_hub_reads_authorized_workspace_history(importer):
    server, roots = importer
    with AgentSync.open(roots[1]) as sync:
        sync.register_session("codex", session_id="hub-test-session")
    auth = {"X-Moldarium-Import": server.token}
    for path in ("/", "/library", "/telemetry"):
        status, _, body = _request(server, "GET", path)
        assert status == 200 and b'href="/hub/"' in body
    for path in ("/hub/", "/hub/app.js", "/hub/app.css"):
        status, headers, body = _request(server, "GET", path)
        assert status == 200 and body
        assert headers["Content-Security-Policy"]
        assert server.token.encode() not in body
    overview = "/hub/api/overview"
    assert _request(server, "GET", overview)[0] == 403
    assert _request(server, "GET", overview, headers={**auth, "Origin": "http://example.test"})[0] == 403
    status, _, body = _request(server, "GET", overview, headers=auth)
    assert status == 200
    projects = json.loads(body)["projects"]
    assert len(projects) == 2
    assert _request(server, "GET", "/hub/api/history?project=unknown&kind=events", headers=auth)[0] == 404
    session_ids = []
    for project in projects:
        query = urlencode({"project": project["id"], "kind": "sessions", "limit": 1})
        status, _, body = _request(server, "GET", f"/hub/api/history?{query}", headers=auth)
        assert status == 200
        session_ids.extend(item["session_id"] for item in json.loads(body)["items"])
    assert session_ids == ["hub-test-session"]
    assert _request(server, "GET", "/hub/api/prompts", headers=auth)[0] == 404
    assert _request(
        server, "POST", "/hub/api/prompts/answer", headers={**auth, "Origin": server.origin},
    )[0] == 404


def test_integrated_hub_serves_confined_handoff_content(importer):
    server, roots = importer
    handoffs = roots[0] / "Docs" / "Handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "note.md").write_text("# Note\nBounded preview body.", encoding="utf-8")
    (roots[0] / "outside.md").write_text("not a handoff", encoding="utf-8")
    auth = {"X-Moldarium-Import": server.token}
    status, _, body = _request(server, "GET", "/hub/api/overview", headers=auth)
    assert status == 200
    project = next(
        item for item in json.loads(body)["projects"] if Path(item["root"]) == roots[0].resolve()
    )
    query = urlencode({"project": project["id"], "path": "Docs/Handoffs/note.md"})
    status, _, body = _request(server, "GET", f"/hub/api/handoff?{query}", headers=auth)
    assert status == 200
    assert json.loads(body)["content"] == "# Note\nBounded preview body."
    bad_query = urlencode({"project": project["id"], "path": "Docs/Handoffs/../../outside.md"})
    assert _request(server, "GET", f"/hub/api/handoff?{bad_query}", headers=auth)[0] == 404
    assert _request(server, "GET", f"/hub/api/handoff?{query}")[0] == 403


def test_web_creates_and_imports_into_nested_report_folders(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    headers = {**auth, "Origin": server.origin, "Content-Type": "application/octet-stream"}
    folders = "/api/report-folders?workspace=1"
    assert _request(server, "POST", folders + "&folder=../escape", headers=headers)[0] == 400
    folder = "Audio ML/Benchmarks"
    status, _, body = _request(server, "POST", folders + "&" + urlencode({"folder": folder}), headers=headers)
    assert status == 200
    assert json.loads(body)["folders"] == ["Audio ML", folder]
    query = urlencode({"workspace": "1", "folder": folder, "name": "Trial.md"})
    assert _request(server, "POST", "/api/import?" + query, b"# Nested fingerprint", headers)[0] == 200
    status, _, body = _request(server, "GET", "/api/library?workspace=1", headers=auth)
    assert status == 200
    relative = f"Docs/Reports/{folder}/Trial.md"
    assert relative in json.loads(body)["reports"]
    with AgentSync.open_readonly(roots[1]) as sync:
        result = knowledge_index.search_index(sync, roots[1], "nested fingerprint", kind="doc")
        assert result["hits"][0]["source_ref"] == relative


def test_web_moves_report_without_overwriting_and_refreshes_index(importer):
    server, roots = importer
    root = roots[1]
    auth = {"X-Moldarium-Import": server.token}
    headers = {**auth, "Origin": server.origin}
    source_ref = "Docs/Reports/Trial.md"
    moved_ref = "Docs/Reports/Audio ML/Benchmarks/Trial.md"
    source = root / source_ref
    target = root / moved_ref
    target.parent.mkdir(parents=True)
    source.write_text("# Unmistakable research fingerprint", encoding="utf-8")
    target.write_text("# Existing destination", encoding="utf-8")
    with AgentSync.open_readonly(root) as sync:
        knowledge_index.index_project(sync, root)
    params = {"workspace": "1", "source": source_ref, "folder": "Audio ML/Benchmarks"}

    def move(args=params, request_headers=headers):
        return _request(server, "POST", "/api/report-move?" + urlencode(args), headers=request_headers)

    assert move(request_headers=auth)[0] == 403
    assert move({**params, "workspace": "0"})[0] == 400
    assert move({**params, "source": "../README.md"})[0] == 400
    assert move({**params, "folder": "../escape"})[0] == 400
    assert move()[0] == 400
    assert source.is_file()
    assert target.read_text(encoding="utf-8") == "# Existing destination"
    target.unlink()
    status, _, body = move()
    assert status == 200
    assert json.loads(body) == {"source_ref": moved_ref, "index_error": None}
    assert not source.exists()
    assert target.read_text(encoding="utf-8") == "# Unmistakable research fingerprint"
    status, _, body = _request(server, "GET", "/api/library?workspace=1", headers=auth)
    assert status == 200
    assert json.loads(body)["reports"] == [moved_ref]
    status, _, body = _request(
        server, "GET", "/api/library?workspace=1&view=graph&stage=direct", headers=auth,
    )
    assert status == 200
    ids = {node["id"] for node in json.loads(body)["nodes"]}
    assert f"doc:{moved_ref}" in ids
    assert f"doc:{source_ref}" not in ids
    with AgentSync.open_readonly(root) as sync:
        result = knowledge_index.search_index(sync, root, "unmistakable fingerprint", kind="doc")
        assert [hit["source_ref"] for hit in result["hits"]] == [moved_ref]
        assert sync.revision() == 0
    # The Reports root is itself a valid destination.
    assert move({**params, "source": moved_ref, "folder": ""})[0] == 200
    assert source.is_file() and not target.exists()


def test_library_search_finds_unindexed_report_body(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    reports = roots[1] / "Docs" / "Reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "Remix.md").write_text("# Remix\nPress play to hear the beat.", encoding="utf-8")
    for workspace, expected in ((0, []), (1, ["Docs/Reports/Remix.md"])):
        status, _, body = _request(
            server, "GET", f"/api/library?workspace={workspace}&search=play", headers=auth,
        )
        assert status == 200
        assert json.loads(body)["matches"] == expected


def test_web_import_requires_local_authorized_session_and_known_workspace(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    headers = {**auth, "Origin": server.origin, "Content-Type": "application/octet-stream"}
    assert _request(server, "GET", "/api/workspaces")[0] == 403
    assert _request(server, "GET", "/", headers={"Host": "example.invalid"})[0] == 403
    path = "/api/import?workspace=0&name=Report.md"
    assert _request(server, "POST", path, b"# Test", auth)[0] == 403
    assert _request(server, "POST", path, b"# Test", {**headers, "X-Moldarium-Import": "wrong"})[0] == 403
    assert _request(server, "POST", "/api/import?workspace=4&name=Report.md", b"# Test", headers)[0] == 400
    assert not (roots[0] / "Docs" / "Reports").exists()


def test_web_import_enforces_size_and_type(importer, monkeypatch):
    server, roots = importer
    headers = {
        "X-Moldarium-Import": server.token, "Origin": server.origin,
        "Content-Type": "application/octet-stream",
    }
    monkeypatch.setattr(research_web, "MAX_UPLOAD_BYTES", 8)
    assert _request(server, "POST", "/api/import?workspace=0&name=Report.md", b"Too large", headers)[0] == 413
    assert _request(server, "POST", "/api/import?workspace=0&name=Report.zip", b"archive", headers)[0] == 400
    assert not (roots[0] / "Docs" / "Reports").exists()


def test_knowledge_browser_reads_only_selected_workspace(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    for path in ("/library", "/library.css", "/library.js"):
        assert _request(server, "GET", path)[0] == 200
    for path in ("/api/library", "/api/library?workspace=0"):
        assert _request(server, "GET", path)[0] == 403
    assert _request(server, "GET", "/api/library?workspace=9", headers=auth)[0] == 400
    reports = roots[1] / "Docs" / "Reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "Trial.md").write_text("# Trial", encoding="utf-8")
    record = dict(id="trial", category="finding", status="hypothesis",
                  statement="First observation", files=["Docs/Reports/Trial.md"])
    with AgentSync.open(roots[1]) as sync:
        sync.put_knowledge(record, expected_revision=0, author_kind="user")
        sync.put_knowledge({**record, "statement": "Revised observation"},
                           expected_revision=1, author_kind="user")
        assert [r.revision for r in sync.knowledge_history("trial", latest=1)] == [2]
    def get(query):
        status, _, body = _request(server, "GET", "/api/library" + query, headers=auth)
        assert status == 200
        return json.loads(body)
    assert len(get("")["workspaces"]) == 2
    empty = get("?workspace=0")
    assert empty["records"] == []
    assert empty["reports"] == []
    assert all(doc["doc_kind"] == "knowledge_note" for doc in empty["documents"])
    data = get("?workspace=1")
    assert data["records"][0]["files"] == data["reports"] == ["Docs/Reports/Trial.md"]
    assert any(
        doc["path"] == "Docs/Reports/Trial.md" and doc["doc_kind"] == "report" and doc["title"] == "Trial"
        for doc in data["documents"]
    )
    assert [r["revision"] for r in get("?workspace=1&record=trial")["history"]] == [1, 2]


def test_cli_opens_web_import_with_selected_project(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(research_web, "serve", called.append)
    args = ["research", "import", "--web", "--project", str(tmp_path)]
    assert cli.moldarium_main(args) == 0
    assert called == [tmp_path]
    assert cli.moldarium_main(["research", "import", "--web"]) == 0
    assert called == [tmp_path, None]
    assert cli.moldarium_main([*args, "report.md"]) == 2


def _write_registry(home: Path, entries: list[dict]) -> None:
    registry = home / ".moldarium" / "workspaces.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"workspaces": entries}), encoding="utf-8")


def _disable_auto_register(root: Path) -> None:
    config_path = root / ".agent-sync" / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["moldarium"] = {**config.get("moldarium", {}), "auto_register": False}
    config_path.write_text(json.dumps(config), encoding="utf-8")


def _serve_discovered(project: Path | None = None):
    roots, library = research_web.discover_workspaces(project)
    server = research_web.ResearchServer(roots, library)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    return server, thread


def test_discovery_excludes_disabled_stale_registry_entries_and_blocks_id_guessing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.chdir(tmp_path)

    active = tmp_path / "active-research"
    disabled_project = tmp_path / "disabled-project"
    disabled_research = tmp_path / "disabled-research"
    for root in (active, disabled_project, disabled_research):
        with AgentSync.init(root) as sync:
            sync.put_knowledge(
                {"id": f"rec-{root.name}", "category": "finding", "status": "accepted",
                 "statement": f"Secret from {root.name}"},
                expected_revision=0, author_kind="user",
            )
    _disable_auto_register(disabled_project)
    _disable_auto_register(disabled_research)
    _write_registry(home, [
        {"name": active.name, "path": str(active.resolve()), "type": "research"},
        {"name": disabled_project.name, "path": str(disabled_project.resolve()), "type": "project"},
        {"name": disabled_research.name, "path": str(disabled_research.resolve()), "type": "research"},
    ])

    server, thread = _serve_discovered(None)
    try:
        auth = {"X-Moldarium-Import": server.token}
        status, _, body = _request(server, "GET", "/api/library", headers=auth)
        assert status == 200
        workspaces = json.loads(body)["workspaces"]
        assert [w["path"] for w in workspaces] == [str(active.resolve())]

        status, _, body = _request(server, "GET", "/api/workspaces", headers=auth)
        assert status == 200
        assert [w["path"] for w in json.loads(body)["workspaces"]] == [str(active.resolve())]

        # Guessing IDs beyond the discovered active workspace cannot read disabled data.
        for guessed in ("1", "2", "-1"):
            assert _request(server, "GET", f"/api/library?workspace={guessed}", headers=auth)[0] == 400
        status, _, body = _request(server, "GET", "/api/library?workspace=0", headers=auth)
        assert status == 200
        assert [r["id"] for r in json.loads(body)["records"]] == [f"rec-{active.name}"]
    finally:
        server.shutdown()
        thread.join()

    # Explicit --project selection still opens a disabled workspace locally.
    explicit_roots, explicit_library = research_web.discover_workspaces(disabled_project)
    assert explicit_roots == [disabled_project.resolve()]
    assert explicit_library == [disabled_project.resolve()]


def test_discovery_separates_import_destinations_from_library_workspaces(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.chdir(tmp_path)

    research_ws = tmp_path / "research-notes"
    dev_ws = tmp_path / "dev-app"
    unrelated_ws = tmp_path / "unrelated-app"
    for root in (research_ws, dev_ws, unrelated_ws):
        with AgentSync.init(root) as sync:
            sync.put_knowledge(
                {"id": f"item-{root.name}", "category": "decision", "status": "accepted",
                 "statement": f"Decision in {root.name}"},
                expected_revision=0, author_kind="user",
            )

    # 1. Default discovery with research + dev workspaces.
    _write_registry(home, [
        {"name": research_ws.name, "path": str(research_ws.resolve()), "type": "research"},
        {"name": dev_ws.name, "path": str(dev_ws.resolve()), "type": "project"},
    ])
    server, thread = _serve_discovered(None)
    try:
        auth = {"X-Moldarium-Import": server.token}
        headers = {**auth, "Origin": server.origin, "Content-Type": "application/octet-stream"}
        _, _, imp_body = _request(server, "GET", "/api/workspaces", headers=auth)
        _, _, lib_body = _request(server, "GET", "/api/library", headers=auth)
        assert [w["path"] for w in json.loads(imp_body)["workspaces"]] == [str(research_ws.resolve())]
        assert [w["path"] for w in json.loads(lib_body)["workspaces"]] == [
            str(research_ws.resolve()), str(dev_ws.resolve()),
        ]
        # Library ID "1" (dev_ws) is readable in /api/library, but rejected by POST /api/import.
        assert _request(server, "GET", "/api/library?workspace=1", headers=auth)[0] == 200
        assert _request(server, "POST", "/api/import?workspace=1&name=Report.md", b"# Test", headers)[0] == 400
        assert not (dev_ws / "Docs" / "Reports").exists()
    finally:
        server.shutdown()
        thread.join()

    # 2. Default discovery with only dev workspaces.
    _write_registry(home, [
        {"name": dev_ws.name, "path": str(dev_ws.resolve()), "type": "project"},
    ])
    server, thread = _serve_discovered(None)
    try:
        auth = {"X-Moldarium-Import": server.token}
        headers = {**auth, "Origin": server.origin, "Content-Type": "application/octet-stream"}
        _, _, imp_body = _request(server, "GET", "/api/workspaces", headers=auth)
        _, _, lib_body = _request(server, "GET", "/api/library", headers=auth)
        assert json.loads(imp_body)["workspaces"] == []
        assert [w["path"] for w in json.loads(lib_body)["workspaces"]] == [str(dev_ws.resolve())]
        assert _request(server, "POST", "/api/import?workspace=0&name=Report.md", b"# Test", headers)[0] == 400
    finally:
        server.shutdown()
        thread.join()

    # 3. Explicit --project scopes both lists to that project despite unrelated registrations.
    _write_registry(home, [
        {"name": research_ws.name, "path": str(research_ws.resolve()), "type": "research"},
        {"name": unrelated_ws.name, "path": str(unrelated_ws.resolve()), "type": "project"},
    ])
    server, thread = _serve_discovered(dev_ws)
    try:
        auth = {"X-Moldarium-Import": server.token}
        _, _, imp_body = _request(server, "GET", "/api/workspaces", headers=auth)
        _, _, lib_body = _request(server, "GET", "/api/library", headers=auth)
        assert [w["path"] for w in json.loads(imp_body)["workspaces"]] == [str(dev_ws.resolve())]
        assert [w["path"] for w in json.loads(lib_body)["workspaces"]] == [str(dev_ws.resolve())]
    finally:
        server.shutdown()
        thread.join()


def test_library_returns_categorized_workspace_documents(importer):
    server, roots = importer
    root = roots[0]
    (root / "Docs" / "Handoffs").mkdir(parents=True, exist_ok=True)
    (root / "Docs" / "Tasks").mkdir(parents=True, exist_ok=True)
    (root / "Docs" / "Reports").mkdir(parents=True, exist_ok=True)
    (root / "Docs" / "Handoffs" / "MOLDARIUM-014.md").write_text("# Handoff 014\nSummary", encoding="utf-8")
    (root / "Docs" / "Tasks" / "MOLDARIUM-014.md").write_text("# Task 014\nScope", encoding="utf-8")
    (root / "Docs" / "Architecture.md").write_text("# Architecture\nD29", encoding="utf-8")
    (root / "Docs" / "Reports" / "Brief.pdf").write_bytes(b"%PDF-1.4")

    auth = {"X-Moldarium-Import": server.token}
    status, _, body = _request(server, "GET", "/api/library?workspace=0", headers=auth)
    assert status == 200
    payload = json.loads(body)
    by_path = {doc["path"]: doc for doc in payload["documents"]}
    assert by_path["Docs/Handoffs/MOLDARIUM-014.md"] == {
        "path": "Docs/Handoffs/MOLDARIUM-014.md",
        "title": "Handoff 014",
        "doc_kind": "handoff",
    }
    assert by_path["Docs/Tasks/MOLDARIUM-014.md"]["doc_kind"] == "task"
    assert by_path["Docs/Architecture.md"]["doc_kind"] == "doc"
    assert by_path["Docs/Reports/Brief.pdf"]["doc_kind"] == "report"
    assert by_path[".agent-sync/knowledge/project.md"]["doc_kind"] == "knowledge_note"
    assert payload["reports"] == ["Docs/Reports/Brief.pdf"]

    status, _, graph_body = _request(server, "GET", "/api/library?workspace=0&view=graph", headers=auth)
    assert status == 200
    graph = json.loads(graph_body)
    assert graph["stats"]["node_count"] >= 5
    status, _, direct_body = _request(server, "GET", "/api/library?workspace=0&view=graph&stage=direct", headers=auth)
    assert status == 200
    assert json.loads(direct_body)["stage"] == "direct"
    status, _, assoc_body = _request(server, "GET", "/api/library?workspace=0&view=graph&stage=associations", headers=auth)
    assert status == 200
    assert json.loads(assoc_body)["stage"] == "associations"
    assert _request(server, "GET", "/api/library?workspace=0&view=unknown", headers=auth)[0] == 400
    assert _request(server, "GET", "/api/library?workspace=0&view=graph&stage=bad", headers=auth)[0] == 400


def test_embeddings_status_and_run_endpoints(importer, monkeypatch):
    server, _ = importer
    auth = {"X-Moldarium-Import": server.token}
    assert _request(server, "GET", "/api/embeddings?workspace=0")[0] == 403
    assert _request(server, "POST", "/api/embeddings?workspace=0", headers=auth)[0] == 403

    status, _, body = _request(server, "GET", "/api/embeddings?workspace=0", headers=auth)
    assert status == 200
    info = json.loads(body)
    assert info["exists"] is False
    assert info["total_chunks"] >= 1
    assert info["embedded_chunks"] == 0

    calls = []

    def fake_index(sync, root, provider="hf-local", allow_download=False):
        calls.append({"provider": provider, "allow_download": allow_download})
        return {
            "model": "BAAI/bge-small-en-v1.5",
            "provider": provider,
            "total_chunks": 3,
            "embedded": 3,
            "cached": 0,
            "pruned": 0,
        }

    monkeypatch.setattr(research_web, "index_embeddings", fake_index)
    post_headers = {**auth, "Origin": server.origin}
    status, _, body = _request(server, "POST", "/api/embeddings?workspace=0", headers=post_headers)
    assert status == 200
    result = json.loads(body)
    assert result["embedded"] == 3 and result["provider"] == "hf-local"
    assert calls == [{"provider": "hf-local", "allow_download": False}]
    status, _, body = _request(
        server, "POST", "/api/embeddings?workspace=0&provider=hf-api",
        headers=post_headers,
    )
    assert status == 400
    assert b"hf-local" in body
    assert len(calls) == 1


def test_ui_embeddings_forces_offline_local_model(importer, monkeypatch):
    server, roots = importer
    (roots[0] / "README.md").write_text("# R\nA local sentence for embedding.", encoding="utf-8")
    seen = []

    class FakeTextEmbedding:
        def __init__(self, **kwargs):
            seen.append((kwargs, os.environ.get("HF_HUB_OFFLINE")))

        def embed(self, texts):
            return [[0.1, 0.2] for _ in texts]

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    auth = {"X-Moldarium-Import": server.token}
    status, _, body = _request(
        server, "POST", "/api/embeddings?workspace=0",
        headers={**auth, "Origin": server.origin},
    )
    assert status == 200, body
    assert seen and seen[0][0].get("local_files_only") is True
    assert seen[0][1] == "1"


def test_ui_nli_path_keeps_model_download_disabled(importer, monkeypatch):
    server, _ = importer
    monkeypatch.setattr(server, "experimental_nli", True)
    calls = []

    def fake_conflicts(sync, root, **kwargs):
        calls.append(kwargs)
        return {"model": "m", "scored_new": 0, "cached": 0, "pairs": []}

    monkeypatch.setattr(research_web, "check_research_conflicts", fake_conflicts)
    auth = {"X-Moldarium-Import": server.token}
    status, _, body = _request(
        server, "POST", "/api/nli?workspace=0",
        headers={**auth, "Origin": server.origin},
    )
    assert status == 200, body
    assert calls == [{"allow_download": False}]


def test_telemetry_page_and_api_require_token(importer, tmp_path, monkeypatch):
    server, _ = importer
    auth = {"X-Moldarium-Import": server.token}
    for path in ("/telemetry", "/telemetry.css", "/telemetry.js"):
        status, headers, body = _request(server, "GET", path)
        assert status == 200 and body
        assert headers["Content-Security-Policy"]
    assert _request(server, "GET", "/api/telemetry")[0] == 403
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    status, _, body = _request(server, "GET", "/api/telemetry", headers=auth)
    assert status == 200
    payload = json.loads(body)
    assert "mcp" in payload and "workspaces" in payload


def test_ui_telemetry_is_scoped_and_omits_disabled_workspaces(tmp_path, monkeypatch):
    from agent_sync import search_telemetry

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    a = tmp_path / "workspace-a"
    b = tmp_path / "workspace-b"
    disabled = tmp_path / "workspace-disabled"
    for root in (a, b, disabled):
        with AgentSync.init(root):
            pass
    (disabled / ".agent-sync" / "config.json").write_text(
        '{"schema_version":1,"moldarium":{"auto_register":false}}',
        encoding="utf-8",
    )
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"workspaces": [
        {"name": "Workspace A Name", "path": str(a), "type": "project"},
        {"name": "Workspace B Name", "path": str(b), "type": "project"},
        {"name": "Workspace Disabled Name", "path": str(disabled), "type": "project"},
    ]}), encoding="utf-8")

    scoped = search_telemetry.gather_telemetry(workspaces=[a, b, disabled])
    names = [entry["name"] for entry in scoped["workspaces"]]
    assert names == ["Workspace A Name", "Workspace B Name"]
    assert str(disabled) not in json.dumps(scoped)

    with research_web.ResearchServer([a], [a]) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            auth = {"X-Moldarium-Import": server.token}
            status, _, body = _request(server, "GET", "/api/telemetry", headers=auth)
            assert status == 200, body
            text = body.decode("utf-8")
            assert "Workspace B Name" not in text
            assert str(b) not in text
            assert "Workspace Disabled Name" not in text
            assert str(disabled) not in text
        finally:
            server.shutdown()
            thread.join()


def test_web_import_preflight_check_and_rename(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    headers = {**auth, "Origin": server.origin, "Content-Type": "application/octet-stream"}
    content = b"# Preflight Study\n" + b"\n".join(
        f"Finding line {i}: calibrated benchmark result {i}.".encode("utf-8") for i in range(1, 20)
    )
    # 1. Check before import -> ok
    status, _, body = _request(server, "POST", "/api/import/check?workspace=0&name=Study.md", content, headers)
    assert status == 200
    assert json.loads(body)["status"] == "ok"

    # 2. Import Study.md
    assert _request(server, "POST", "/api/import?workspace=0&name=Study.md", content, headers)[0] == 200

    # 3. Check exact match under different name -> exact
    status, _, body = _request(server, "POST", "/api/import/check?workspace=0&name=StudyCopy.md", content, headers)
    assert status == 200
    assert json.loads(body)["status"] == "exact"

    # 4. Check shifted near-duplicate -> near_duplicate
    shifted = b"# Preflight Study\nNew header\n" + content
    status, _, body = _request(server, "POST", "/api/import/check?workspace=0&name=Study2.md", shifted, headers)
    assert status == 200
    assert json.loads(body)["status"] == "near_duplicate"

    # 5. Rename on name_conflict saves as Study (2).md
    different = b"# Completely different study\n"
    status, _, body = _request(server, "POST", "/api/import?workspace=0&name=Study.md&rename=1", different, headers)
    assert status == 200
    assert json.loads(body)["path"].endswith("Study (2).md")


def test_cli_ui_command_opens_web_ui(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(research_web, "serve", called.append)
    assert cli.moldarium_main(["ui"]) == 0
    assert cli.moldarium_main(["ui", "--project", str(tmp_path)]) == 0
    assert called == [None, tmp_path]


def test_nli_endpoints_require_auth_and_work_on_workspaces(importer, monkeypatch):
    server, _ = importer
    auth = {"X-Moldarium-Import": server.token}
    assert _request(server, "GET", "/api/nli?workspace=0")[0] == 403
    assert _request(server, "POST", "/api/nli?workspace=0", headers=auth)[0] == 403
    post_headers = {**auth, "Origin": server.origin}
    assert _request(server, "GET", "/api/nli?workspace=0", headers=auth)[0] == 404
    assert _request(server, "POST", "/api/nli?workspace=0", headers=post_headers)[0] == 404
    monkeypatch.setattr(server, "experimental_nli", True)

    status, _, body = _request(server, "GET", "/api/nli?workspace=0", headers=auth)
    assert status == 200
    assert json.loads(body)["is_research"] is False

    status, _, body = _request(server, "POST", "/api/nli?workspace=0", headers=post_headers)
    assert status == 200
    assert json.loads(body)["pairs"] == []


def test_library_file_preview_and_traversal_protection(importer):
    server, roots = importer
    auth = {"X-Moldarium-Import": server.token}
    reports = roots[1] / "Docs" / "Reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "Note.md").write_text("# Note\nPreview body text.", encoding="utf-8", newline="\n")

    status, _, body = _request(
        server, "GET", "/api/library?" + urlencode({"workspace": "1", "file": "Docs/Reports/Note.md"}), headers=auth,
    )
    assert status == 200
    payload = json.loads(body)
    assert payload["content"] == "# Note\nPreview body text."
    assert payload["truncated"] is False

    # Traversal outside workspace is rejected.
    assert _request(
        server, "GET", "/api/library?" + urlencode({"workspace": "1", "file": "../../outside.txt"}), headers=auth,
    )[0] == 400
