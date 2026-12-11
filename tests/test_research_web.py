import http.client
import json
from threading import Thread
from urllib.parse import urlencode

import pytest

from agent_sync import cli, knowledge_index, research_web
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
    assert get("?workspace=0") == {"records": [], "reports": []}
    data = get("?workspace=1")
    assert data["records"][0]["files"] == data["reports"] == ["Docs/Reports/Trial.md"]
    assert [r["revision"] for r in get("?workspace=1&record=trial")["history"]] == [1, 2]


def test_cli_opens_web_import_with_selected_project(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(research_web, "serve", called.append)
    args = ["research", "import", "--web", "--project", str(tmp_path)]
    assert cli.moldarium_main(args) == 0
    assert called == [tmp_path]
    assert cli.moldarium_main([*args, "report.md"]) == 2
