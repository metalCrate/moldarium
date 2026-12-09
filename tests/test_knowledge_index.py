"""Derived FTS5 recall index (TASK-047, Architecture D34, KNOWLEDGE-001 P1).

Real SQLite files under tmp_path. Covers incremental indexing by digest,
rebuild equivalence, read-only check/search, BM25 ranking and boosts, safe
query sanitization, the substring fallback, Windows paths with spaces and
UTF-8 BOM documents.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_sync import knowledge_index as ki
from agent_sync.core import AgentSync
from agent_sync.errors import ValidationError


def put(sync, id, statement, status="proposed", revision=0, **extra):
    rec = {"id": id, "category": "finding", "statement": statement, "status": status}
    rec.update(extra)
    return sync.put_knowledge(rec, expected_revision=revision, author_kind="user")


def write_doc(root: Path, rel: str, text: str, *, bom: bool = False) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return path


def indexed_rows(sync) -> set:
    conn = sqlite3.connect(str(ki.index_path(sync)))
    try:
        return {
            tuple(r)
            for r in conn.execute(
                "SELECT source_kind, source_ref, title, body, digest, status"
                " FROM indexed_docs"
            )
        }
    finally:
        conn.close()


def index_sidecars(sync) -> list:
    path = ki.index_path(sync)
    return [p for p in path.parent.glob(path.name + "-*")]


# ---------------------------------------------------------------------------
# Location and capability
# ---------------------------------------------------------------------------


class TestIndexPath:
    def test_beside_state_db(self, sync):
        path = ki.index_path(sync)
        assert path.name == "index.db"
        assert path.parent == sync.db_path.parent
        assert path == sync.db_path.with_name("index.db")

    def test_from_db_path(self, sync):
        assert ki.index_path(sync.db_path) == ki.index_path(sync)

    def test_agent_sync_db_override(self, project_root, tmp_path, monkeypatch):
        override = tmp_path / "elsewhere" / "custom.db"
        monkeypatch.setenv("AGENT_SYNC_DB", str(override))
        with AgentSync.open(project_root) as sync:
            assert sync.db_path == override
            assert ki.index_path(sync) == override.with_name("index.db")


class TestFts5:
    def test_available_is_bool(self):
        assert isinstance(ki.fts5_available(), bool)


# ---------------------------------------------------------------------------
# index_project: incremental by digest, rebuild equivalence
# ---------------------------------------------------------------------------


class TestIndexProject:
    def test_stats_keys_and_first_build(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder rejects unknown fields")
        write_doc(project_root, "Docs/Architecture.md", "# Arch\nthe decoder\n")
        stats = ki.index_project(sync, project_root)
        assert set(stats) == {
            "indexed", "updated", "unchanged", "removed", "total", "fts5"
        }
        assert stats["indexed"] == stats["total"] > 0
        assert stats["updated"] == stats["unchanged"] == stats["removed"] == 0
        assert isinstance(stats["fts5"], bool)

    def test_second_run_all_unchanged(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder rejects unknown fields")
        first = ki.index_project(sync, project_root)
        second = ki.index_project(sync, project_root)
        assert second["indexed"] == 0
        assert second["updated"] == 0
        assert second["removed"] == 0
        assert second["unchanged"] == first["total"]
        assert second["total"] == first["total"]

    def test_update_and_remove(self, sync, project_root):
        put(sync, "arch.decoder", "original statement")
        write_doc(project_root, "Docs/Guide.md", "# Guide\noriginal text\n")
        gone = write_doc(project_root, "Docs/Temp.md", "# Temp\nephemeral\n")
        ki.index_project(sync, project_root)
        # Change the record (new revision) and the doc: the next run updates them.
        put(sync, "arch.decoder", "changed statement", revision=1)
        write_doc(project_root, "Docs/Guide.md", "# Guide\nchanged text\n")
        updates = ki.index_project(sync, project_root)
        assert updates["updated"] >= 2  # record + Guide.md
        assert updates["removed"] == 0
        # Remove a doc: the following run drops it.
        gone.unlink()
        removals = ki.index_project(sync, project_root)
        assert removals["removed"] >= 1  # Temp.md
        assert ("doc", "Docs/Temp.md") not in {
            (r[0], r[1]) for r in indexed_rows(sync)
        }

    def test_rebuild_matches_incremental(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder rejects unknown fields")
        put(sync, "arch.accepted", "an accepted decision", status="accepted")
        write_doc(project_root, "Docs/Architecture.md", "# Arch\nbody one\n")
        write_doc(project_root, "AGENTS.md", "# Agents\nbody two\n")
        ki.index_project(sync, project_root)
        incremental = indexed_rows(sync)
        stats = ki.index_project(sync, project_root, rebuild=True)
        rebuilt = indexed_rows(sync)
        assert rebuilt == incremental
        assert stats["indexed"] == stats["total"]
        assert stats["unchanged"] == 0

    def test_only_active_records_indexed(self, sync, project_root):
        put(sync, "live.rec", "a live statement")
        put(sync, "dead.rec", "a dead statement", status="invalidated",
            rationale="gone")
        ki.index_project(sync, project_root)
        refs = {r[1] for r in indexed_rows(sync) if r[0] == "record"}
        assert "live.rec" in refs
        assert "dead.rec" not in refs

    def test_status_change_reindexes(self, sync, project_root):
        put(sync, "arch.x", "a statement")
        ki.index_project(sync, project_root)
        put(sync, "arch.x", "a statement", status="accepted", revision=1)
        stats = ki.index_project(sync, project_root)
        assert stats["updated"] >= 1
        row = next(r for r in indexed_rows(sync) if r[1] == "arch.x")
        assert row[5] == "accepted"


# ---------------------------------------------------------------------------
# check_index: strictly read-only drift report
# ---------------------------------------------------------------------------


class TestCheckIndex:
    def test_no_index_does_not_create(self, sync, project_root):
        path = ki.index_path(sync)
        assert not path.exists()
        report = ki.check_index(sync, project_root)
        assert report["exists"] is False
        assert report["missing"] == report["total_expected"]
        assert report["stale"] == report["orphaned"] == 0
        assert not path.exists()  # never created
        assert index_sidecars(sync) == []

    def test_stale_missing_orphaned(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder")
        write_doc(project_root, "Docs/Stable.md", "# Stable\nunchanged\n")
        write_doc(project_root, "Docs/Edited.md", "# Edited\nbefore\n")
        write_doc(project_root, "Docs/Removed.md", "# Removed\nsoon gone\n")
        ki.index_project(sync, project_root)
        # stale: edit a doc; missing: add a doc; orphaned: remove a doc.
        write_doc(project_root, "Docs/Edited.md", "# Edited\nafter\n")
        write_doc(project_root, "Docs/Added.md", "# Added\nnew\n")
        (project_root / "Docs/Removed.md").unlink()
        report = ki.check_index(sync, project_root)
        assert report["exists"] is True
        assert report["stale"] == 1
        assert report["missing"] == 1
        assert report["orphaned"] == 1

    def test_clean_after_reindex(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder")
        write_doc(project_root, "Docs/A.md", "# A\nbody\n")
        ki.index_project(sync, project_root)
        report = ki.check_index(sync, project_root)
        assert report["stale"] == report["missing"] == report["orphaned"] == 0

    def test_readonly_open(self, project_root):
        with AgentSync.open(project_root) as sync:
            put(sync, "arch.decoder", "the decoder")
            ki.index_project(sync, project_root)
        path = ki.index_path(project_root / ".agent-sync/runtime/state.db")
        before = path.read_bytes()
        with AgentSync.open_readonly(project_root) as ro:
            report = ki.check_index(ro, project_root)
        assert report["exists"] is True
        assert path.read_bytes() == before
        assert index_sidecars(ro) == []


# ---------------------------------------------------------------------------
# search_index: ranking, boosts, sanitization, kind/limit, fallback
# ---------------------------------------------------------------------------


class TestSearchIndex:
    def _corpus(self, sync, project_root):
        put(sync, "z.plain", "alpha beta gamma")
        put(sync, "a.accepted", "alpha beta gamma", status="accepted")
        write_doc(project_root, "Docs/Architecture.md", "# Arch\nalpha beta gamma\n")
        write_doc(project_root, "Docs/Other.md", "# Other\nalpha beta gamma\n")
        ki.index_project(sync, project_root)

    def test_deterministic_ranking(self, sync, project_root):
        self._corpus(sync, project_root)
        first = ki.search_index(sync, project_root, "alpha")
        second = ki.search_index(sync, project_root, "alpha")
        assert first["mode"] == "fts5"
        assert first == second
        assert [h["source_ref"] for h in first["hits"]] == [
            h["source_ref"] for h in second["hits"]
        ]

    def test_boost_accepted_and_authoritative(self, sync, project_root):
        self._corpus(sync, project_root)
        hits = ki.search_index(sync, project_root, "alpha")["hits"]
        order = [h["source_ref"] for h in hits]
        # Accepted record outranks the plain record; Architecture outranks Other.
        assert order.index("a.accepted") < order.index("z.plain")
        assert order.index("Docs/Architecture.md") < order.index("Docs/Other.md")
        by_ref = {h["source_ref"]: h for h in hits}
        assert by_ref["a.accepted"]["score"] < by_ref["z.plain"]["score"]
        assert (
            by_ref["Docs/Architecture.md"]["score"] < by_ref["Docs/Other.md"]["score"]
        )

    def test_hit_fields(self, sync, project_root):
        self._corpus(sync, project_root)
        hit = ki.search_index(sync, project_root, "alpha")["hits"][0]
        assert set(hit) == {
            "source_kind", "source_ref", "title", "status", "digest", "score",
            "snippet",
        }
        assert isinstance(hit["score"], float)
        assert hit["digest"]

    @pytest.mark.parametrize(
        "query",
        [
            "NEAR(alpha beta)", "alpha AND beta OR gamma NOT delta", "title:alpha",
            "***", "alpha*", "^alpha", "(alpha)", '"alpha"', "alpha-beta",
            "col:*", "a/b", "ünïcödé 测试 🚀", "alpha\"", "", "   ",
            "DROP TABLE indexed_docs;--", "alpha OR", "NEAR/",
        ],
    )
    def test_special_characters_never_raise(self, sync, project_root, query):
        self._corpus(sync, project_root)
        if not query.strip():
            with pytest.raises(ValidationError):
                ki.search_index(sync, project_root, query)
            return
        result = ki.search_index(sync, project_root, query)
        assert result["mode"] in {"fts5", "fallback"}
        assert isinstance(result["hits"], list)

    def test_kind_filter(self, sync, project_root):
        self._corpus(sync, project_root)
        records = ki.search_index(sync, project_root, "alpha", kind="record")
        docs = ki.search_index(sync, project_root, "alpha", kind="doc")
        assert {h["source_kind"] for h in records["hits"]} == {"record"}
        assert {h["source_kind"] for h in docs["hits"]} == {"doc"}
        both = ki.search_index(sync, project_root, "alpha", kind=None)
        assert {h["source_kind"] for h in both["hits"]} == {"record", "doc"}

    def test_limit(self, sync, project_root):
        self._corpus(sync, project_root)
        assert len(ki.search_index(sync, project_root, "alpha", limit=1)["hits"]) == 1
        assert len(ki.search_index(sync, project_root, "alpha", limit=2)["hits"]) == 2
        unlimited = ki.search_index(sync, project_root, "alpha", limit=None)["hits"]
        assert len(unlimited) == 4

    def test_fallback_when_no_index(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder rejects unknown fields")
        write_doc(project_root, "Docs/Architecture.md", "# Arch\nthe decoder\n")
        assert not ki.index_path(sync).exists()
        result = ki.search_index(sync, project_root, "decoder")
        assert result["mode"] == "fallback"
        refs = {h["source_ref"] for h in result["hits"]}
        assert "arch.decoder" in refs
        assert "Docs/Architecture.md" in refs
        assert not ki.index_path(sync).exists()  # never created

    def test_fallback_when_fts5_disabled(self, sync, project_root, monkeypatch):
        self._corpus(sync, project_root)
        monkeypatch.setattr(ki, "fts5_available", lambda: False)
        result = ki.search_index(sync, project_root, "alpha")
        assert result["mode"] == "fallback"
        assert {h["source_ref"] for h in result["hits"]} >= {
            "a.accepted", "z.plain", "Docs/Architecture.md", "Docs/Other.md"
        }

    def test_fallback_kind_record(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder")
        write_doc(project_root, "Docs/A.md", "# A\nthe decoder\n")
        result = ki.search_index(sync, project_root, "decoder", kind="record")
        assert result["mode"] == "fallback"
        assert {h["source_kind"] for h in result["hits"]} == {"record"}

    def test_readonly_search_never_writes(self, project_root):
        with AgentSync.open(project_root) as sync:
            put(sync, "arch.decoder", "the decoder rejects unknown fields")
            write_doc(project_root, "Docs/Architecture.md", "# Arch\nthe decoder\n")
            ki.index_project(sync, project_root)
        path = ki.index_path(project_root / ".agent-sync/runtime/state.db")
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns
        with AgentSync.open_readonly(project_root) as ro:
            result = ki.search_index(ro, project_root, "decoder")
            assert result["mode"] == "fts5"
            assert result["hits"]
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime
        assert index_sidecars(ro) == []

    def test_search_no_index_never_creates(self, sync, project_root):
        put(sync, "arch.decoder", "the decoder")
        ki.search_index(sync, project_root, "decoder")
        assert not ki.index_path(sync).exists()
        assert index_sidecars(sync) == []


# ---------------------------------------------------------------------------
# Windows paths with spaces and UTF-8 BOM documents (D12)
# ---------------------------------------------------------------------------


class TestWindowsAndBom:
    def test_path_with_spaces(self, tmp_path):
        root = tmp_path / "proj with spaces"
        with AgentSync.init(root) as sync:
            put(sync, "arch.decoder", "the decoder rejects unknown fields")
            write_doc(root, "Docs/Architecture.md", "# Arch\nthe decoder\n")
            stats = ki.index_project(sync, root)
            assert stats["total"] > 0
            result = ki.search_index(sync, root, "decoder")
            assert result["mode"] == "fts5"
            refs = {h["source_ref"] for h in result["hits"]}
            assert "Docs/Architecture.md" in refs  # POSIX relative path
            assert ki.index_path(sync).parent == sync.db_path.parent

    def test_bom_document_indexed(self, tmp_path):
        root = tmp_path / "bom proj"
        with AgentSync.init(root) as sync:
            write_doc(root, "Docs/Architecture.md",
                      "# Architecture\nthe decoder\n", bom=True)
            ki.index_project(sync, root)
            row = next(r for r in indexed_rows(sync) if r[1] == "Docs/Architecture.md")
            assert row[2] == "Architecture"  # title from H1, BOM stripped
            assert not row[3].startswith("﻿")
            result = ki.search_index(sync, root, "decoder")
            assert any(h["source_ref"] == "Docs/Architecture.md" for h in result["hits"])

    def test_unicode_record_and_search(self, tmp_path):
        root = tmp_path / "unicode proj"
        with AgentSync.init(root) as sync:
            put(sync, "uni.rec", "Ünïcödé 测试 🚀 café")
            ki.index_project(sync, root)
            result = ki.search_index(sync, root, "测试")
            assert any(h["source_ref"] == "uni.rec" for h in result["hits"])
