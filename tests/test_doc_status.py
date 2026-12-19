"""Documents declare their own status; search shows it and ranks inactive ones lower (D41)."""

import sqlite3
import subprocess
import sys
from importlib import resources

import pytest

from agent_sync import knowledge_index, markdown, retrieval
from agent_sync.core import AgentSync

BODY = "The solver uses a fixed timestep of 1/120 s for integration.\n"


def test_yaml_header_status_and_superseded_by():
    text = '---\ntitle: "Old"\nstatus: superseded\nsuperseded_by: "../New.md"\n---\n# Old\n'
    assert markdown.status(text) == {"doc_status": "superseded", "superseded_by": "../New.md",
                                     "inactive": True}


def test_status_line_with_markdown_emphasis():
    text = "# Note\n\nStatus: **verified** in batch B24 (review #696).\n\n## Body\n"
    assert markdown.status(text) == {"doc_status": "verified in batch B24 (review #696)."}


def test_status_line_names_its_replacement():
    text = "# Old\n\nStatus: Superseded by `Docs/New.md`.\n"
    fields = markdown.status(text)
    assert fields["superseded_by"] == "Docs/New.md"
    assert fields["inactive"] is True


def test_adr_status_section_with_link():
    text = "# ADR 3\n\n## Status\n\nSuperseded by [ADR-0007](0007-local-frames.md)\n\n## Context\n"
    fields = markdown.status(text)
    assert fields["superseded_by"] == "0007-local-frames.md"
    assert fields["inactive"] is True


def test_no_status_and_late_or_fenced_status_lines_are_ignored():
    assert markdown.status("# Doc\n\nText.\n") == {}
    assert markdown.status("# Doc\n\n## Data\n\nStatus: superseded\n") == {}
    assert markdown.status("# Doc\n\n```\nStatus: superseded\n```\n") == {}


def test_long_status_is_shortened():
    fields = markdown.status("# Doc\n\nStatus: verified " + "word " * 40 + "\n")
    assert len(fields["doc_status"]) <= 80 and fields["doc_status"].endswith("…")


def test_shipped_guide_is_current_and_its_examples_are_not_read():
    guide = resources.files("agent_sync").joinpath("data", "docs_guide.md").read_text(encoding="utf-8")
    assert markdown.status(guide) == {"doc_status": "current"}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    root = tmp_path / "proj"
    with AgentSync.init(root) as sync:
        docs = root / "Docs"
        docs.mkdir()
        (docs / "A-old.md").write_text(
            "# Timestep\n\nStatus: superseded by Docs/B-new.md\n\n" + BODY, encoding="utf-8")
        (docs / "B-new.md").write_text("# Timestep\n\nStatus: current\n\n" + BODY, encoding="utf-8")
        yield sync


def test_live_search_ranks_superseded_document_lower(project):
    hits = retrieval.search(project, "solver fixed timestep", kind="doc")["hits"]
    assert [hit["source_ref"] for hit in hits] == ["Docs/B-new.md", "Docs/A-old.md"]
    old = hits[1]
    assert old["inactive"] is True and old["superseded_by"] == "Docs/B-new.md"
    assert hits[0]["doc_status"] == "current" and "inactive" not in hits[0]


@pytest.mark.skipif(not knowledge_index.fts5_available(), reason="SQLite without FTS5")
def test_full_text_index_ranks_superseded_document_lower(project):
    knowledge_index.index_project(project, project.root)
    result = knowledge_index.search_index(project, project.root, "solver timestep", kind="doc")
    assert result["mode"] == "fts5"
    assert [hit["source_ref"] for hit in result["hits"]] == ["Docs/B-new.md", "Docs/A-old.md"]
    assert result["hits"][1]["inactive"] is True
    assert result["hits"][1]["status"] == ""


def test_fallback_search_ranks_superseded_document_lower(project):
    hits = knowledge_index._fallback_hits(project, project.root, "solver timestep", None, "doc")
    assert [hit["source_ref"] for hit in hits] == ["Docs/B-new.md", "Docs/A-old.md"]


@pytest.mark.parametrize("query", [
    "review_resolve run_id completed review outcome report digest verdict",
    "review report search ranking old reports current documents authority",
    "review report earlier round ranking below current document review_resolve run short approval findings handoff",
    "independent reviewer outcome",
    "document status superseded ranking",
])
def test_authority_for_trial_queries(project, query):
    for path in ("Docs/Architecture.md", "AGENTS.md", "Docs/Other.md"):
        (project.root / path).write_text("# Notes\n\n" + query, encoding="utf-8")
    hits = retrieval.search(project, query, kind="doc")["hits"]
    scores = {hit["source_ref"]: hit["score"] for hit in hits}
    assert scores["Docs/Architecture.md"] == scores["AGENTS.md"] == 1.5 * scores["Docs/Other.md"]
    for hit in hits:
        hit["semantic_similarity"] = 0.9
        hit["score"] = 0  # Isolate the semantic contribution to fusion.
    retrieval.fuse_search_hits(hits)
    ranks = {hit["source_ref"]: hit["rank_score"] for hit in hits}
    assert ranks["Docs/Architecture.md"] == ranks["AGENTS.md"] == 1.5 * ranks["Docs/Other.md"]


def test_inactive_authority_keeps_only_d41_penalty(project):
    (project.root / "Docs/Architecture.md").write_text(
        "# Timestep\n\nStatus: historical\n\n" + BODY, encoding="utf-8")
    hits = retrieval.search(project, "solver fixed timestep", kind="doc")["hits"]
    assert hits[1]["score"] == hits[2]["score"] == hits[0]["score"] / 2
    retrieval.fuse_search_hits(hits)
    assert hits[1]["rank_score"] == hits[2]["rank_score"] == pytest.approx(0.5 / 62)


def test_fused_ranking_keeps_inactive_documents_below():
    hits = [
        {"source_ref": "old", "score": 9, "semantic_similarity": 0.9, "inactive": True},
        {"source_ref": "new", "score": 8, "semantic_similarity": 0.8},
    ]
    retrieval.fuse_search_hits(hits)
    assert [hit["source_ref"] for hit in hits] == ["new", "old"]


@pytest.mark.skipif(not knowledge_index.fts5_available(), reason="SQLite without FTS5")
def test_accepted_document_gets_no_record_boost(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    root = tmp_path / "adr"
    with AgentSync.init(root) as sync:
        docs = root / "Docs"
        docs.mkdir()
        for name, state in (("A.md", "accepted"), ("B.md", "proposed")):
            (docs / name).write_text(f"---\nstatus: {state}\n---\n# Frames\n\n" + BODY, encoding="utf-8")
        knowledge_index.index_project(sync, root)
        hits = knowledge_index.search_index(sync, root, "solver timestep", kind="doc")["hits"]
    assert hits[0]["score"] == pytest.approx(hits[1]["score"])


@pytest.mark.skipif(not knowledge_index.fts5_available(), reason="SQLite without FTS5")
def test_older_index_picks_up_statuses_without_content_changes(project):
    knowledge_index.index_project(project, project.root)
    path = knowledge_index.index_path(project)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE indexed_docs SET status='' WHERE source_kind='doc'")
    assert knowledge_index.check_index(project, project.root)["stale"] == 0
    stats = knowledge_index.index_project(project, project.root)
    assert stats["updated"] == 2
    hits = knowledge_index.search_index(project, project.root, "solver timestep", kind="doc")["hits"]
    assert hits[1]["inactive"] is True


def test_read_and_list_report_status(project):
    read = retrieval.read_document(project.root, "Docs/A-old.md")
    assert read["inactive"] is True and read["superseded_by"] == "Docs/B-new.md"
    listing = retrieval.list_documents(project.root, folder="Docs")["documents"]
    assert {doc["source_ref"]: doc.get("doc_status") for doc in listing} == {
        "Docs/A-old.md": "superseded by Docs/B-new.md", "Docs/B-new.md": "current"}


def test_init_writes_guide_and_points_agents_to_it(tmp_path, cli_env):
    root = tmp_path / "fresh repo"
    env = {**cli_env, "MOLDARIUM_AUTO_REGISTER": "off"}

    def init():
        done = subprocess.run([sys.executable, "-m", "agent_sync.moldarium", "init", "--root", str(root)],
                              cwd=str(tmp_path), env=env, capture_output=True, timeout=120)
        assert done.returncode == 0, done.stderr.decode("utf-8", "replace")

    init()
    guide = root / "Docs" / "WRITING-DOCS.md"
    assert "superseded by" in guide.read_text(encoding="utf-8")
    assert "Docs/WRITING-DOCS.md" in (root / "AGENTS.md").read_text(encoding="utf-8")
    guide.write_text("# Local guide\n", encoding="utf-8")
    init()
    assert guide.read_text(encoding="utf-8") == "# Local guide\n"
