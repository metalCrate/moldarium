from pathlib import Path

import pytest

from agent_sync import cli, knowledge_index, research_import, research_ui, workspace_registry
from agent_sync.core import AgentSync
from agent_sync.errors import UsageError


@pytest.fixture
def research_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("MOLDARIUM_AUTO_REGISTER", raising=False)
    root = tmp_path / "Research workspace"
    with AgentSync.init(root):
        pass
    return root


def test_import_cli_preserves_text_and_indexes_source(tmp_path, research_workspace, capsys):
    source = tmp_path / "Gemini report.txt"
    report = "# Downloaded research\r\nThe experiment studied archive fingerprints.\r\n"
    content = report.encode("utf-8-sig")
    source.write_bytes(content)
    args = ["research", "import", str(source), "--project", str(research_workspace)]
    assert cli.moldarium_main(args) == 0
    assert "Available in document search" in capsys.readouterr().out
    destination = research_workspace / "Docs" / "Reports" / "Gemini report.md"
    assert destination.read_bytes() == source.read_bytes() == content
    assert workspace_registry.registration_status(research_workspace)["is_registered"]
    assert cli.moldarium_main(args) == 0
    assert "Already saved" in capsys.readouterr().out

    with AgentSync.open_readonly(research_workspace) as sync:
        search = knowledge_index.search_index(
            sync, research_workspace, "archive fingerprints", kind="doc",
        )
        assert search["hits"][0]["source_ref"] == "Docs/Reports/Gemini report.md"
        assert sync.revision() == 0
        assert not sync.list_knowledge()


def test_import_refuses_to_replace_different_report(tmp_path, research_workspace):
    source = tmp_path / "results.md"
    source.write_bytes(b"# Original")
    first = research_import.import_report(source, research_workspace)
    source.write_bytes(b"# Changed")
    with pytest.raises(UsageError, match="different report already exists"):
        research_import.import_report(source, research_workspace)
    assert first.path.read_bytes() == b"# Original"
    assert list(first.path.parent.iterdir()) == [first.path]


def test_import_keeps_archived_document_bytes(tmp_path, research_workspace, monkeypatch):
    source = tmp_path / "Results.pdf"
    source.write_bytes(b"%PDF-1.7\nSynthetic binary fixture")
    monkeypatch.setattr(knowledge_index, "index_project", lambda *args: pytest.fail("Archive must not be indexed"))
    result = research_import.import_report(source, research_workspace)
    assert result.path.name == source.name
    assert result.path.read_bytes() == source.read_bytes()
    assert not result.indexed


def test_import_retries_index_without_copy_when_store_is_busy(tmp_path, research_workspace, monkeypatch):
    source = tmp_path / "results.md"
    source.write_bytes(b"# Archive fingerprints")

    def locked(*args):
        raise OSError("index is locked")

    with monkeypatch.context() as patched:
        patched.setattr(knowledge_index, "index_project", locked)
        first = research_import.import_report(source, research_workspace)
    assert first.copied and not first.indexed
    assert first.path.is_file()
    assert "index is locked" in first.message()
    retry = research_import.import_report(source, research_workspace)
    assert retry.indexed and not retry.copied


def test_import_rejects_non_utf8_text_and_uninitialized_destination(tmp_path, research_workspace):
    source = tmp_path / "report.md"
    source.write_bytes(b"\x80")
    uninitialized = tmp_path / "uninitialized"
    with pytest.raises(UsageError, match="initialized Moldarium workspace"):
        research_import.import_report(source, uninitialized)
    assert not uninitialized.exists()
    with pytest.raises(UsageError, match="UTF-8"):
        research_import.import_report(source, research_workspace)
    assert not list((research_workspace / "Docs" / "Reports").iterdir())


def test_import_defaults_to_nested_research_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    monkeypatch.setattr(workspace_registry, "load_workspaces", lambda: [])
    root = tmp_path / "project"
    research = root / "Docs" / "research"
    for path in (root, research):
        with AgentSync.init(path):
            pass
    source = tmp_path / "report.md"
    source.write_bytes(b"# Imported study")
    monkeypatch.chdir(root)
    assert cli.moldarium_main(["research", "import", str(source)]) == 0
    assert (research / "Docs" / "Reports" / "report.md").is_file()
    assert not (root / "Docs" / "Reports").exists()


def test_cli_opens_file_picker_with_selected_destination(research_workspace, monkeypatch):
    selected = []
    monkeypatch.setattr(research_ui, "launch", selected.append)
    assert cli.moldarium_main(["research", "import", "--project", str(research_workspace)]) == 0
    assert selected == [research_workspace]
    assert research_ui._entered_path(f'"{research_workspace}"') == Path(research_workspace)


def test_import_detects_exact_content_duplicate_under_different_filename(tmp_path, research_workspace):
    first_src = tmp_path / "Original.md"
    copy_src = tmp_path / "Original (1).md"
    payload = b"# Study\nLine one.\nLine two.\n"
    first_src.write_bytes(payload)
    copy_src.write_bytes(payload)

    first = research_import.import_report(first_src, research_workspace)
    dup = research_import.import_report(copy_src, research_workspace)
    assert first.copied is True
    assert dup.copied is False
    assert dup.match_kind == "exact"
    assert dup.path == first.path
    assert dup.duplicate_of == first.path
    assert list(first.path.parent.iterdir()) == [first.path]


def test_import_detects_offset_near_duplicate_and_allows_force(tmp_path, research_workspace):
    lines = [f"Finding line {i}: deterministic evidence measurement {i * 7}." for i in range(1, 25)]
    src1 = tmp_path / "ReportA.md"
    src2 = tmp_path / "ReportB.md"
    src1.write_text("# Report A\n" + "\n".join(lines) + "\n", encoding="utf-8")
    # Shifted by an extra header line and minor footer edit.
    src2.write_text("# Report B\nDownloaded 2026-12-12\n" + "\n".join(lines) + "\n", encoding="utf-8")

    first = research_import.import_report(src1, research_workspace)
    assert first.copied is True
    with pytest.raises(UsageError, match="Near-duplicate report"):
        research_import.import_report(src2, research_workspace)

    forced = research_import.import_report(src2, research_workspace, force=True)
    assert forced.copied is True
    assert forced.match_kind == "near_duplicate"
    assert forced.duplicate_of == first.path
    assert forced.similarity and forced.similarity >= 0.85


def test_import_detects_segment_overlap(tmp_path, research_workspace):
    lines = [f"Section {i}: spectral flux and onset calibration step {i}." for i in range(1, 30)]
    full = tmp_path / "FullReport.md"
    excerpt = tmp_path / "Excerpt.md"
    full.write_text("# Full Report\n" + "\n".join(lines) + "\n", encoding="utf-8")
    excerpt.write_text("# Excerpt\n" + "\n".join(lines[5:18]) + "\n", encoding="utf-8")

    first = research_import.import_report(full, research_workspace)
    seg = research_import.import_report(excerpt, research_workspace)
    assert first.copied is True
    assert seg.copied is True
    assert seg.match_kind == "segment"
    assert seg.duplicate_of == first.path
    assert seg.similarity and seg.similarity >= 0.65
    assert "overlaps" in seg.message()
