"""An empty record search says whether project documents match."""

import pytest

from agent_sync import mcp_server
from agent_sync.core import AgentSync


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = tmp_path / "proj"
    with AgentSync.init(root):
        pass
    docs = root / "Docs"
    docs.mkdir()
    (docs / "Solver.md").write_text("# Solver\n\nThe solver uses a fixed timestep.\n", encoding="utf-8")
    (docs / "Notes.md").write_text("# Notes\n\nTimestep notes.\n", encoding="utf-8")
    return root


def _search(root, **arguments):
    return mcp_server._knowledge_search({"project": str(root), **arguments}, None, moldarium=True)


def test_empty_record_search_points_to_matching_documents(project):
    result = _search(project, query="fixed timestep")
    assert result["hits"] == []
    assert result["document_matches"] == 2
    assert "all_docs: true" in result["hint"] and "Docs/Solver.md" in result["hint"]


def test_no_hint_when_documents_do_not_match_either(project):
    result = _search(project, query="unrelated quaternion")
    assert result["hits"] == [] and result["document_matches"] == 0
    assert "hint" not in result


def test_document_and_record_hits_get_no_hint(project):
    assert "document_matches" not in _search(project, query="fixed timestep", all_docs=True)
    with AgentSync.open(project) as sync:
        sync.put_knowledge({"id": "rec.timestep", "statement": "Use a fixed timestep.",
                            "category": "decision", "status": "proposed"},
                           expected_revision=0, author_kind="user")
    result = _search(project, query="fixed timestep")
    assert result["hits"] and "document_matches" not in result
