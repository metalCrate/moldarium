"""Section reads and semantic chunks share one fence-aware view of Markdown."""

import pytest

from agent_sync import embeddings, markdown, retrieval
from agent_sync.core import AgentSync
from agent_sync.errors import ValidationError

DOC = """# Solver

## Axis convention

Use frame A.

### Exceptions

Importer B uses frame C.

```python
# not a heading
x = 1
```

## Logging

### Exceptions

Use debug mode.
"""


@pytest.fixture
def root(tmp_path):
    root = tmp_path.resolve()
    (root / "Docs").mkdir()
    (root / "Docs" / "Solver.md").write_text(DOC, encoding="utf-8")
    return root


def test_headings_skip_fenced_code():
    lines = DOC.splitlines()
    assert [(level, title) for _, level, title in markdown.headings(lines)] == [
        (1, "Solver"), (2, "Axis convention"), (3, "Exceptions"),
        (2, "Logging"), (3, "Exceptions"),
    ]


@pytest.mark.parametrize("title", [
    "OPS-67: Orchard dispatch", "D42. Orchard dispatch.", "REQ-7 — Orchard dispatch",
])
def test_entry_search_and_read(tmp_path, monkeypatch, title):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    with AgentSync.init(tmp_path / "project") as sync:
        path = sync.root / "Docs" / "Operations.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            "# Policies\n## Logistics\n**A1. Storage** Old policy.\n\n"
            f"**{title}**\nUse cedar for crates.\n\n"
            "**A3. Transport** Other rules.\n## End\n", encoding="utf-8-sig")
        hit = retrieval.search(sync, "orchard dispatch cedar", kind="doc")["hits"][0]
        assert hit["section"] == title
        assert hit["start_line"] == 5
        assert title in hit["snippet"]
        read = retrieval.read_document(sync.root, hit["source_ref"], section=hit["section"])
        assert read["content"].strip() == f"**{title}**\nUse cedar for crates."
        parent = retrieval.read_document(sync.root, hit["source_ref"], section="Logistics")
        assert "Storage" in parent["content"] and "Transport" in parent["content"]
        assert "## End" not in parent["content"]


def test_entry_outline_excludes_examples_and_ordinary_emphasis():
    lines = ["**Important** text", "~~~", "**X1. Example**", "~~~", "    **X2. Code**",
             "**X3. Broken__", "- __RFC-9: Retention__", "## Next"]
    assert markdown.headings(lines, entries=True) == [
        (6, 1, "RFC-9: Retention"), (7, 2, "Next")]
    assert markdown.headings(lines) == [(7, 2, "Next")]


def test_fences_need_matching_closer():
    lines = ["~~~~", "```", "# inside", "~~~", "# still inside", "~~~~", "# outside"]
    assert markdown.fenced_lines(lines) == [True] * 6 + [False]
    assert [title for _, _, title in markdown.headings(lines)] == ["outside"]


def test_section_read_includes_subsections(root):
    read = retrieval.read_document(root, "Docs/Solver.md", section="Axis convention")
    assert "Use frame A." in read["content"]
    assert "Importer B uses frame C." in read["content"]
    assert "# not a heading" in read["content"]
    assert "Logging" not in read["content"]


def test_outline_reports_levels_and_nested_ends(root):
    sections = retrieval.read_document(root, "Docs/Solver.md", outline=True)["sections"]
    by_start = {s["start_line"]: s for s in sections}
    axis = by_start[3]
    assert (axis["heading"], axis["level"]) == ("Axis convention", 2)
    assert axis["end_line"] == 15
    assert by_start[1]["end_line"] == len(DOC.splitlines())


def test_duplicate_heading_still_needs_a_line(root):
    with pytest.raises(ValidationError):
        retrieval.read_document(root, "Docs/Solver.md", section="Exceptions")


def test_chunks_ignore_fenced_headings_and_keep_subsections():
    chunks = embeddings.chunk_markdown("Solver", DOC)
    assert [heading for _, heading, _ in chunks] == ["Solver", "Axis convention", "Logging"]
    axis = chunks[1][2]
    assert "Importer B uses frame C." in axis and "# not a heading" in axis


def test_long_sections_split_at_paragraphs_and_stay_verbatim():
    paragraphs = [f"Paragraph {i} " + "word " * 40 for i in range(6)]
    fence = "```\n" + "\n".join(f"line {i}" for i in range(10)) + "\n```"
    text = "# Title\n\n## Long\n\n" + "\n\n".join(paragraphs[:3] + [fence] + paragraphs[3:]) + "\n"
    chunks = embeddings.chunk_markdown("Title", text, max_chars=500)
    bodies = [piece.partition("\n")[2] for _, _, piece in chunks]
    assert all(len(body) <= 500 for body in bodies)
    for body in bodies:
        assert body in text
        assert body.count("```") in (0, 2)
    joined = " ".join(bodies)
    for paragraph in paragraphs:
        assert paragraph.strip() in joined


def test_single_overlong_line_is_cut():
    text = "# T\n\n## Wide\n" + "x" * 1200 + "\n"
    bodies = [piece.partition("\n")[2] for _, _, piece in embeddings.chunk_markdown("T", text, max_chars=500)]
    assert [len(body) for body in bodies[-3:]] == [500, 500, 200]
