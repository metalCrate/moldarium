"""Handoff promotion and dedup (TASK-050, Architecture D36, KNOWLEDGE-001 P2).

Real SQLite files under tmp_path. Covers deterministic extraction (fences,
BOMs, prefixes, sub-bullets, inline fields, caps), fingerprint dedup,
read-only proposals with similar records, and create-only idempotent apply
that never touches accepted records.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from agent_sync import knowledge_index as ki
from agent_sync import knowledge_promote as kp
from agent_sync.core import AgentSync
from agent_sync.errors import AgentSyncError, ValidationError

HANDOFF_REL = "Docs/Handoffs/TASK-050-demo.md"

SECTION = """\
# TASK-050 demo handoff

Prose before the section is ignored.

## Knowledge to record

- [decision] The decoder rejects unknown fields.
- [fact] Paths are stored project-relative with slashes.
  - id: paths.posix
  - files: `src/agent_sync/paths.py`
"""


def write_handoff(
    root: Path, text: str = SECTION, rel: str = HANDOFF_REL, *, bom: bool = False
) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return path


def put(sync, id, statement, status="proposed", revision=0, **extra):
    record = {"id": id, "category": "finding", "statement": statement, "status": status}
    record.update(extra)
    return sync.put_knowledge(record, expected_revision=revision, author_kind="user")


# ---------------------------------------------------------------------------
# normalize_statement / statement_fingerprint
# ---------------------------------------------------------------------------


class TestNormalize:
    def test_case_whitespace_and_surrounding_punctuation(self):
        assert kp.normalize_statement("  The Decoder   rejects unknown fields.  ") == (
            "the decoder rejects unknown fields"
        )
        assert kp.normalize_statement('"Quoted statement!"') == "quoted statement"
        assert kp.normalize_statement("…dash—") == "dash"

    def test_unicode_lowercase(self):
        assert kp.normalize_statement("Ünïcödé CAFÉ") == "ünïcödé café"

    def test_blank_and_punctuation_only(self):
        assert kp.normalize_statement("") == ""
        assert kp.normalize_statement("  ... !!! ") == ""

    def test_internal_punctuation_kept(self):
        assert kp.normalize_statement("a, b; c.") == "a, b; c"

    def test_fingerprint_is_sha256_of_normalized(self):
        text = "  The Decoder rejects unknown fields. "
        expected = hashlib.sha256(
            kp.normalize_statement(text).encode("utf-8")
        ).hexdigest()
        assert kp.statement_fingerprint(text) == expected
        assert len(expected) == 64

    def test_fingerprint_equivalence_and_difference(self):
        a = kp.statement_fingerprint("The decoder rejects unknown fields.")
        b = kp.statement_fingerprint("  the DECODER   rejects unknown FIELDS!  ")
        c = kp.statement_fingerprint("The decoder accepts unknown fields")
        assert a == b
        assert a != c


# ---------------------------------------------------------------------------
# extract_candidates
# ---------------------------------------------------------------------------


class TestExtract:
    def test_prefix_with_inline_fields(self, project_root):
        path = write_handoff(
            project_root,
            "## Knowledge to record\n- [decision] id: smoke.three, "
            "statement: Preserve canonical paths. files: Docs/Notes.md\n",
        )
        item, = kp.extract_candidates(path, project_root)
        assert item["id"] == "smoke.three"
        assert item["category"] == "decision"
        assert item["statement"] == "Preserve canonical paths."
        assert item["files"] == ["Docs/Notes.md"]

    def test_prefix_categories(self, project_root):
        text = (
            "## Knowledge to record\n"
            "- [decision] a decision statement\n"
            "- [fact] a fact statement\n"
            "- [constraint] a constraint statement\n"
            "- [architecture] an architecture statement\n"
            "- [convention] a convention statement\n"
            "- [finding] a finding statement\n"
            "- plain statement without prefix\n"
        )
        path = write_handoff(project_root, text)
        cats = [c["category"] for c in kp.extract_candidates(path, project_root)]
        assert cats == [
            "decision", "finding", "invariant", "decision",
            "specification", "finding", "finding",
        ]

    def test_generated_ids_are_stem_slug_and_index(self, project_root):
        path = write_handoff(
            project_root,
            "## Knowledge to record\n- first statement\n- second statement\n",
            rel="Docs/Handoffs/TASK-050 Some Task.md",
        )
        ids = [c["id"] for c in kp.extract_candidates(path, project_root)]
        assert ids == ["task-050-some-task.1", "task-050-some-task.2"]

    def test_sub_bullet_fields(self, project_root):
        path = write_handoff(project_root)
        candidates = kp.extract_candidates(path, project_root)
        assert candidates[1]["id"] == "paths.posix"
        assert candidates[1]["category"] == "finding"
        assert candidates[1]["files"] == ["src/agent_sync/paths.py"]

    def test_inline_fields_with_continuation_lines(self, project_root):
        text = (
            "## Knowledge to record\n"
            "- id: `inline.demo`, category: `decision`, statement:\n"
            '  "Inline statement spans lines.", files: `src/c.py`.\n'
        )
        path = write_handoff(project_root, text)
        (candidate,) = kp.extract_candidates(path, project_root)
        assert candidate["id"] == "inline.demo"
        assert candidate["category"] == "decision"
        assert candidate["statement"] == "Inline statement spans lines."
        assert candidate["files"] == ["src/c.py"]

    def test_indented_field_continuation_lines(self, project_root):
        text = (
            "## Knowledge to record\n"
            "- [decision] The decoder rejects unknown fields.\n"
            "  id: arch.decoder\n"
            "  files: src/decoder.py\n"
        )
        path = write_handoff(project_root, text)
        (candidate,) = kp.extract_candidates(path, project_root)
        assert candidate["id"] == "arch.decoder"
        assert candidate["category"] == "decision"
        assert candidate["statement"] == "The decoder rejects unknown fields."
        assert candidate["files"] == ["src/decoder.py"]

    def test_code_fences_ignored(self, project_root):
        text = (
            "```markdown\n"
            "## Knowledge to record\n"
            "- [decision] fenced fake section\n"
            "```\n"
            "## Knowledge to record\n"
            "- real statement\n"
            "```\n"
            "- fenced bullet inside the section\n"
            "```\n"
            "- another real statement\n"
        )
        path = write_handoff(project_root, text)
        statements = [
            c["statement"] for c in kp.extract_candidates(path, project_root)
        ]
        assert statements == ["real statement", "another real statement"]

    def test_bom_safe(self, project_root):
        path = write_handoff(project_root, bom=True)
        assert len(kp.extract_candidates(path, project_root)) == 2

    def test_heading_case_insensitive(self, project_root):
        path = write_handoff(
            project_root, "## KNOWLEDGE TO RECORD\n- a statement\n"
        )
        assert len(kp.extract_candidates(path, project_root)) == 1

    def test_no_section_returns_empty(self, project_root):
        path = write_handoff(project_root, "# Handoff\n\nNo knowledge here.\n")
        assert kp.extract_candidates(path, project_root) == []

    def test_section_ends_at_next_heading(self, project_root):
        text = (
            "## Knowledge to record\n- inside statement\n"
            "## Next section\n- outside statement\n"
        )
        path = write_handoff(project_root, text)
        statements = [
            c["statement"] for c in kp.extract_candidates(path, project_root)
        ]
        assert statements == ["inside statement"]
        text_h1 = (
            "## Knowledge to record\n- inside statement\n"
            "# Top level\n- outside statement\n"
        )
        path = write_handoff(project_root, text_h1)
        assert len(kp.extract_candidates(path, project_root)) == 1

    def test_star_bullets_and_continuation_lines(self, project_root):
        text = (
            "## Knowledge to record\n"
            "* a star bullet\n"
            "  continued on the next line\n"
        )
        path = write_handoff(project_root, text)
        (candidate,) = kp.extract_candidates(path, project_root)
        assert candidate["statement"] == "a star bullet continued on the next line"

    def test_max_drafts_caps_output(self, project_root):
        text = "## Knowledge to record\n" + "".join(
            f"- statement number {i}\n" for i in range(5)
        )
        path = write_handoff(project_root, text)
        assert len(kp.extract_candidates(path, project_root, max_drafts=2)) == 2
        assert len(kp.extract_candidates(path, project_root, max_drafts=0)) == 0
        assert len(kp.extract_candidates(path, project_root)) == 5

    def test_blank_statements_skipped(self, project_root):
        text = "## Knowledge to record\n-\n-   \n- real statement\n"
        path = write_handoff(project_root, text)
        (candidate,) = kp.extract_candidates(path, project_root)
        assert candidate["statement"] == "real statement"
        # The skipped items keep their slots: numbering is by item position.
        assert candidate["id"] == "task-050-demo.3"

    def test_invalid_explicit_id_falls_back_to_generated(self, project_root):
        text = (
            "## Knowledge to record\n"
            "- a statement\n  - id: Not A Valid ID!\n"
        )
        path = write_handoff(project_root, text)
        (candidate,) = kp.extract_candidates(path, project_root)
        assert candidate["id"] == "task-050-demo.1"

    def test_files_cleaning_and_validation(self, project_root):
        text = (
            "## Knowledge to record\n"
            "- a statement\n"
            "  - files: `src/a.py`, `src\\b.py`, /absolute.py, ../escape.py, src/a.py\n"
        )
        path = write_handoff(project_root, text)
        (candidate,) = kp.extract_candidates(path, project_root)
        assert candidate["files"] == ["src/a.py", "src/b.py"]

    def test_evidence_path_is_project_relative_posix(self, project_root):
        path = write_handoff(project_root)
        for candidate in kp.extract_candidates(path, project_root):
            assert candidate["evidence_path"] == HANDOFF_REL
        # A Windows-style absolute path inside the project also works.
        if os.name == "nt":
            windows_style = str(path).replace("/", "\\")
            candidates = kp.extract_candidates(Path(windows_style), project_root)
            assert candidates[0]["evidence_path"] == HANDOFF_REL

    def test_relative_path_resolves_against_root(self, project_root):
        write_handoff(project_root)
        candidates = kp.extract_candidates(Path(HANDOFF_REL), project_root)
        assert len(candidates) == 2

    def test_outside_root_rejected(self, project_root, tmp_path):
        outside = write_handoff(tmp_path, rel="outside.md")
        with pytest.raises(ValidationError):
            kp.extract_candidates(outside, project_root)

    def test_missing_file_is_error(self, project_root):
        with pytest.raises(AgentSyncError):
            kp.extract_candidates(
                project_root / "Docs/Handoffs/nope.md", project_root
            )

    def test_invalid_utf8_is_error(self, project_root):
        path = project_root / "Docs/Handoffs/bad.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\x00bad")
        with pytest.raises(AgentSyncError):
            kp.extract_candidates(path, project_root)

    def test_paths_with_spaces(self, tmp_path):
        root = tmp_path / "my project"
        with AgentSync.init(root):
            pass
        path = write_handoff(root)
        candidates = kp.extract_candidates(path, root)
        assert len(candidates) == 2
        assert candidates[0]["evidence_path"] == HANDOFF_REL

    def test_deterministic(self, project_root):
        path = write_handoff(project_root)
        first = kp.extract_candidates(path, project_root)
        second = kp.extract_candidates(path, project_root)
        assert first == second

    def test_invalid_max_drafts_rejected(self, project_root):
        path = write_handoff(project_root)
        for bad in (-1, 1.5, "3"):
            with pytest.raises(ValidationError):
                kp.extract_candidates(path, project_root, max_drafts=bad)


# ---------------------------------------------------------------------------
# propose_promotions (strictly read-only)
# ---------------------------------------------------------------------------


class TestPropose:
    def test_duplicate_flagged_on_normalized_match(self, sync, project_root):
        put(sync, "arch.decoder", "The decoder rejects unknown fields")
        path = write_handoff(
            project_root,
            "## Knowledge to record\n"
            "- [decision] the DECODER rejects unknown FIELDS!\n"
            "- a genuinely new statement\n",
        )
        with AgentSync.open_readonly(project_root) as ro:
            result = kp.propose_promotions(ro, project_root, path)
        assert result["handoff"] == HANDOFF_REL
        assert result["duplicates"] == 1
        assert result["actionable"] == 1
        assert result["truncated"] == 0
        assert result["candidates"][0]["duplicate_of"] == "arch.decoder"
        assert result["candidates"][1]["duplicate_of"] is None

    def test_similar_records_attached_without_index(self, sync, project_root):
        put(sync, "arch.decoder", "The decoder rejects unknown fields")
        # The substring fallback ANDs raw whitespace tokens (knowledge_index),
        # so the query statement carries no trailing punctuation here.
        path = write_handoff(
            project_root,
            "## Knowledge to record\n"
            "- [decision] The decoder rejects unknown fields\n",
        )
        with AgentSync.open_readonly(project_root) as ro:
            result = kp.propose_promotions(ro, project_root, path)
        similar = result["candidates"][0]["similar"]
        assert any(s["id"] == "arch.decoder" for s in similar)
        assert all(set(s) == {"id", "score"} for s in similar)
        assert len(similar) <= 3

    def test_similar_records_with_built_index(self, sync, project_root):
        put(sync, "arch.decoder", "The decoder rejects unknown fields")
        ki.index_project(sync, project_root)
        path = write_handoff(project_root)
        with AgentSync.open_readonly(project_root) as ro:
            result = kp.propose_promotions(ro, project_root, path)
        assert any(
            s["id"] == "arch.decoder" for s in result["candidates"][0]["similar"]
        )

    def test_truncated_count(self, sync, project_root):
        text = "## Knowledge to record\n" + "".join(
            f"- statement number {i}\n" for i in range(5)
        )
        path = write_handoff(project_root, text)
        with AgentSync.open_readonly(project_root) as ro:
            result = kp.propose_promotions(ro, project_root, path, max_drafts=2)
        assert len(result["candidates"]) == 2
        assert result["truncated"] == 3
        assert result["actionable"] == 2

    def test_never_writes(self, sync, project_root):
        put(sync, "arch.decoder", "The decoder rejects unknown fields")
        revision = sync.revision()
        path = write_handoff(project_root)
        with AgentSync.open_readonly(project_root) as ro:
            kp.propose_promotions(ro, project_root, path)
            assert not ki.index_path(ro).exists()  # no index.db created
        with AgentSync.open(project_root) as check:
            assert check.revision() == revision
            assert len(check.list_knowledge()) == 1
            assert not ki.index_path(check).exists()

    def test_no_section_zero_candidates(self, sync, project_root):
        path = write_handoff(project_root, "# Handoff\nNothing to record.\n")
        with AgentSync.open_readonly(project_root) as ro:
            result = kp.propose_promotions(ro, project_root, path)
        assert result == {
            "handoff": HANDOFF_REL, "candidates": [], "duplicates": 0,
            "actionable": 0, "truncated": 0,
        }

    def test_inactive_records_not_duplicates(self, sync, project_root):
        put(sync, "old.record", "The decoder rejects unknown fields")
        put(
            sync, "old.record", "The decoder rejects unknown fields",
            status="invalidated", revision=1, rationale="no longer true",
        )
        path = write_handoff(
            project_root,
            "## Knowledge to record\n- The decoder rejects unknown fields.\n",
        )
        with AgentSync.open_readonly(project_root) as ro:
            result = kp.propose_promotions(ro, project_root, path)
        assert result["candidates"][0]["duplicate_of"] is None
        assert result["actionable"] == 1


# ---------------------------------------------------------------------------
# apply_promotions (create-only, idempotent)
# ---------------------------------------------------------------------------


class TestApply:
    def test_writes_proposed_drafts_with_evidence(self, sync, project_root):
        session = sync.register_session("test-agent")
        path = write_handoff(project_root)
        result = kp.apply_promotions(
            sync, project_root, path, session_id=session.session_id
        )
        assert result["written"] == 2
        records = {r.id: r for r in sync.list_knowledge()}
        assert set(records) == {"task-050-demo.1", "paths.posix"}
        for record in records.values():
            assert record.status == "proposed"
            assert record.evidence == [HANDOFF_REL]
            assert record.author.kind == "agent"
            assert record.revision == 1
        assert records["task-050-demo.1"].category == "decision"
        assert records["paths.posix"].files == ["src/agent_sync/paths.py"]

    def test_user_author(self, sync, project_root):
        path = write_handoff(project_root)
        result = kp.apply_promotions(
            sync, project_root, path, author_kind="user"
        )
        assert result["written"] == 2
        for record in sync.list_knowledge():
            assert record.status == "proposed"  # never accepted (D10)
            assert record.author.kind == "user"

    def test_skips_duplicates(self, sync, project_root):
        put(sync, "arch.decoder", "The decoder rejects unknown fields")
        path = write_handoff(project_root)
        result = kp.apply_promotions(sync, project_root, path, author_kind="user")
        assert result["written"] == 1
        assert result["candidates"][0]["skip_reason"] == "duplicate"
        assert result["candidates"][0]["written"] is False
        assert result["candidates"][1]["written"] is True
        assert sync.get_knowledge("arch.decoder").revision == 1

    def test_never_touches_accepted_records(self, sync, project_root):
        put(sync, "paths.posix", "An accepted statement", status="accepted")
        path = write_handoff(project_root)
        result = kp.apply_promotions(sync, project_root, path, author_kind="user")
        accepted = sync.get_knowledge("paths.posix")
        assert accepted.status == "accepted"
        assert accepted.revision == 1
        assert accepted.statement == "An accepted statement"
        skipped = [c for c in result["candidates"] if c["id"] == "paths.posix"][0]
        assert skipped["skip_reason"] == "protected"
        assert result["written"] == 1

    def test_skips_existing_active_id_without_overwrite(self, sync, project_root):
        put(sync, "paths.posix", "A different proposed statement")
        path = write_handoff(project_root)
        result = kp.apply_promotions(sync, project_root, path, author_kind="user")
        existing = sync.get_knowledge("paths.posix")
        assert existing.revision == 1
        assert existing.statement == "A different proposed statement"
        skipped = [c for c in result["candidates"] if c["id"] == "paths.posix"][0]
        assert skipped["skip_reason"] == "exists"

    def test_idempotent_on_rerun(self, sync, project_root):
        path = write_handoff(project_root)
        first = kp.apply_promotions(sync, project_root, path, author_kind="user")
        assert first["written"] == 2
        second = kp.apply_promotions(sync, project_root, path, author_kind="user")
        assert second["written"] == 0
        assert second["duplicates"] == 2
        assert all(c["skip_reason"] == "duplicate" for c in second["candidates"])
        assert len(sync.list_knowledge()) == 2
        for record in sync.list_knowledge():
            assert record.revision == 1

    def test_max_drafts_respected(self, sync, project_root):
        path = write_handoff(project_root)
        result = kp.apply_promotions(
            sync, project_root, path, max_drafts=1, author_kind="user"
        )
        assert result["written"] == 1
        assert result["truncated"] == 1
        assert len(sync.list_knowledge()) == 1

    def test_intra_handoff_duplicate_written_once(self, sync, project_root):
        path = write_handoff(
            project_root,
            "## Knowledge to record\n"
            "- The decoder rejects unknown fields.\n"
            "- the DECODER rejects unknown FIELDS!\n",
        )
        result = kp.apply_promotions(sync, project_root, path, author_kind="user")
        assert result["written"] == 1
        assert result["candidates"][1]["skip_reason"] == "duplicate"
        assert len(sync.list_knowledge()) == 1

    def test_requires_session_or_user_author(self, sync, project_root):
        path = write_handoff(project_root)
        with pytest.raises(ValidationError, match="pass --session or --as-user"):
            kp.apply_promotions(sync, project_root, path)
        assert sync.list_knowledge() == []

    def test_no_candidates_writes_nothing_without_author(self, sync, project_root):
        path = write_handoff(project_root, "# Handoff\nNo section.\n")
        result = kp.apply_promotions(sync, project_root, path)
        assert result["written"] == 0
        assert result["candidates"] == []

    def test_invalidated_id_is_protected(self, sync, project_root):
        put(sync, "paths.posix", "Old statement")
        put(
            sync, "paths.posix", "Old statement",
            status="invalidated", revision=1, rationale="wrong",
        )
        path = write_handoff(project_root)
        result = kp.apply_promotions(sync, project_root, path, author_kind="user")
        skipped = [c for c in result["candidates"] if c["id"] == "paths.posix"][0]
        assert skipped["skip_reason"] == "protected"
        assert sync.get_knowledge("paths.posix").revision == 2
