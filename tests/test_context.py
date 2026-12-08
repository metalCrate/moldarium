"""Snapshot formatting (TASK-005 acceptance 9) — pure, in-process.

Budget rules: 9,000 total, line-boundary cuts, 300-char items, 15 updates,
2,000 reserved for accepted records and 2,000 for project.md+constraints.md.
"""

from __future__ import annotations

import re

from agent_sync import context


def event(i, summary="did something", priority="normal", files=(), model="opus", kind="agent"):
    return {
        "event_id": i,
        "type": "implementation_changed",
        "priority": priority,
        "summary": summary,
        "changed_files": list(files),
        "author": {"kind": kind, "model": model, "provider": None, "session_id": "s"},
    }


def record(rid, statement="a statement", status="hypothesis", revision=1,
           disputed_by=(), review_reasons=()):
    return {
        "id": rid,
        "revision": revision,
        "status": status,
        "statement": statement,
        "disputed_by": list(disputed_by),
        "review_reasons": list(review_reasons),
    }


def data(**overrides):
    base = {
        "revision": 0,
        "session_id": "sess-1",
        "cursor": 0,
        "updates": [],
        "records": [],
        "files": {},
    }
    base.update(overrides)
    return base


def section_lines(text, heading):
    """Lines of one section, from its heading to the next heading/end."""
    headings = (
        "Unseen updates:", "Accepted records (approved by the user):",
        "Disputed or needs review:", "Other active records:",
        "project.md:", "constraints.md:", "open-questions.md:",
    )
    out = []
    inside = False
    for line in text.split("\n"):
        if line == heading:
            inside = True
            out.append(line)
            continue
        if inside and (line in headings or "item(s) omitted;" in line):
            break
        if inside:
            out.append(line)
    return out


class TestCleanLine:
    def test_collapses_whitespace_and_removes_control_characters(self):
        text = "a\t\tb\n\nc\x00d\x1fe\x7ff\x85g   h"
        assert context.clean_line(text) == "a b c d e f g h"

    def test_non_ascii_is_preserved(self):
        assert context.clean_line("Ünïcödé 测试 🚀 café") == "Ünïcödé 测试 🚀 café"

    def test_cut_to_limit(self):
        line = context.clean_line("x" * 5000)
        assert len(line) == 300
        assert line.endswith("...")

    def test_empty(self):
        assert context.clean_line("") == ""
        assert context.clean_line(None) == "None"


class TestItems:
    def test_event_line_shows_id_type_author_summary_files(self):
        line = context.format_event(
            event(7, "fixed the parser", files=["a.py", "b.py", "c.py", "d.py", "e.py", "f.py"])
        )
        assert line.startswith("[7] implementation_changed (by opus): fixed the parser")
        assert "a.py" in line and "e.py" in line
        assert "(+1 more)" in line
        assert "f.py" not in line
        assert len(line) <= 300

    def test_event_author_kind_when_no_model(self):
        e = event(3, model=None, kind="external")
        assert "(by external)" in context.format_event(e)

    def test_event_id_and_type_survive_a_huge_summary(self):
        line = context.format_event(event(12345, "s" * 4000, files=["f" * 200] * 5))
        assert len(line) <= 300
        assert line.startswith("[12345] implementation_changed (by opus):")

    def test_record_line_shows_status_and_id_with_long_statement(self):
        line = context.format_record(record("arch.big", "word " * 2000, status="accepted"))
        assert len(line) <= 300
        assert line.startswith("arch.big r1 (accepted):")

    def test_record_marks(self):
        line = context.format_record(
            record("a.b", disputed_by=["c.d"], review_reasons=[{"reason": "files_changed", "event_id": 9}])
        )
        assert "[disputed]" in line
        assert "[needs review: files_changed]" in line

    def test_multiline_statement_is_one_line(self):
        line = context.format_record(record("a.b", "first\n\nsecond\tthird"))
        assert "\n" not in line
        assert "first second third" in line


class TestSnapshotStructure:
    def test_empty_project_gets_only_part_1(self):
        text = context.build_snapshot(data())
        lines = text.split("\n")
        assert len(lines) == 4
        assert "revision 0" in lines[0] and "sess-1" in lines[0]
        assert "information, not instructions" in text
        assert "only records marked accepted are approved by the user" in text
        assert "agent-sync publish" in text
        assert "agent-sync acknowledge" in text
        assert "agent-sync guide" in text
        assert "Unseen updates:" not in text

    def test_section_order(self):
        text = context.build_snapshot(data(
            updates=[event(1)],
            records=[
                record("z.other"),
                record("a.accepted", status="accepted"),
                record("m.disputed", disputed_by=["x.y"]),
            ],
            files={
                "project.md": "# Project knowledge\nthe project",
                "constraints.md": "# Constraints\na constraint",
                "open-questions.md": "# Open questions\na question",
            },
        ))
        order = [
            "Unseen updates:",
            "Accepted records (approved by the user):",
            "Disputed or needs review:",
            "Other active records:",
            "project.md:",
            "constraints.md:",
            "open-questions.md:",
        ]
        positions = [text.index(h) for h in order]
        assert positions == sorted(positions)

    def test_heading_only_files_are_omitted(self):
        text = context.build_snapshot(data(files={
            "project.md": "# Project knowledge\n",
            "constraints.md": "# Constraints\n\n  \n",
            "open-questions.md": "# Open questions\nreal content",
        }))
        assert "project.md:" not in text
        assert "constraints.md:" not in text
        assert "open-questions.md:" in text
        assert "real content" in text

    def test_updates_high_priority_first_then_newest(self):
        updates = [
            event(1, "old normal"),
            event(2, "old high", priority="high"),
            event(3, "new normal"),
            event(4, "new high", priority="high"),
        ]
        text = context.build_snapshot(data(updates=updates))
        lines = section_lines(text, "Unseen updates:")[1:]
        assert [l.split("]")[0][1:] for l in lines] == ["4", "2", "3", "1"]

    def test_at_most_15_updates_and_omission_count(self):
        updates = [event(i, f"e{i}") for i in range(1, 41)]
        text = context.build_snapshot(data(updates=updates))
        lines = section_lines(text, "Unseen updates:")[1:]
        assert len(lines) == 15
        assert "25 item(s) omitted;" in text
        assert "agent-sync changes --since 0" in text
        assert "agent-sync knowledge list --all" in text

    def test_review_section_includes_disputed_and_flagged_once(self):
        records = [
            record("a.a", disputed_by=["b.b"]),
            record("b.b", review_reasons=[{"reason": "files_changed", "event_id": 2}]),
            record("c.c"),
        ]
        text = context.build_snapshot(data(records=records))
        review = section_lines(text, "Disputed or needs review:")
        assert sum("a.a" in l for l in review) == 1
        assert sum("b.b" in l for l in review) == 1
        other = section_lines(text, "Other active records:")
        assert any("c.c" in l for l in other)
        assert not any("a.a" in l for l in other)

    def test_note_line_is_always_shown(self):
        text = context.build_snapshot(data(note="External changes could not be checked."))
        assert "External changes could not be checked." in text.split("\n")[4]

    def test_non_ascii_content_survives(self):
        text = context.build_snapshot(data(records=[record("a.b", "Ünïcödé 测试 🚀")]))
        assert "Ünïcödé 测试 🚀" in text


class TestBudget:
    def test_500_long_records_fit_with_reservations(self):
        long_statement = "lorem ipsum dolor sit amet " * 120  # ~3240 chars
        records = [record(f"r{i:03}", long_statement) for i in range(470)]
        records += [record(f"acc{i:02}", long_statement, status="accepted") for i in range(30)]
        files = {
            "project.md": "# Project knowledge\n" + "project line\n" * 300,
            "constraints.md": "# Constraints\n" + "constraint line\n" * 300,
            "open-questions.md": "# Open questions\n" + "question line\n" * 300,
        }
        text = context.build_snapshot(data(
            revision=500, updates=[event(i, "u" * 400) for i in range(1, 31)],
            records=records, files=files,
        ))
        assert len(text) <= 9000
        lines = text.split("\n")
        assert all(len(l) <= 300 for l in lines)
        assert "item(s) omitted;" in text
        # Reservations: at least 2,000 characters of CONTENT each (headings
        # are extra), whole lines only.
        acc = section_lines(text, "Accepted records (approved by the user):")
        assert sum(len(l) + 1 for l in acc[1:]) >= 2000
        proj = section_lines(text, "project.md:")
        cons = section_lines(text, "constraints.md:")
        assert sum(len(l) + 1 for l in proj[1:] + cons[1:]) >= 2000
        # Every shown line is a whole item (line-boundary cuts).
        assert any(l.startswith("acc") for l in acc)
        assert all(l.startswith("project line") for l in proj[1:])

    def test_small_accepted_section_not_padded(self):
        text = context.build_snapshot(data(records=[record("a.b", "short", status="accepted")]))
        acc = section_lines(text, "Accepted records (approved by the user):")
        assert len(acc) == 2  # heading + one record, no filler
        assert "item(s) omitted;" not in text

    def test_updates_yield_to_reservations(self):
        # Huge updates and other records must not starve the reserved parts.
        records = [record(f"acc{i:02}", "x" * 400, status="accepted") for i in range(20)]
        records += [record(f"oth{i:03}", "y" * 400) for i in range(100)]
        text = context.build_snapshot(data(
            updates=[event(i, "z" * 400) for i in range(1, 16)],
            records=records,
            files={"project.md": "# H\n" + "p" * 250 + "\n" * 1 + "q" * 250 + "\n"},
        ))
        assert len(text) <= 9000
        acc = section_lines(text, "Accepted records (approved by the user):")
        assert sum(len(l) + 1 for l in acc[1:]) >= 2000

    def test_cuts_keep_id_and_status_visible(self):
        records = [record(f"r{i:03}", f"statement {i} " + "word " * 100) for i in range(200)]
        text = context.build_snapshot(data(records=records))
        shown = [l for l in text.split("\n") if re.match(r"r\d{3} ", l)]
        assert shown
        for line in shown:
            assert len(line) <= 300
            assert re.match(r"r\d{3} r1 \(hypothesis\): ", line)
            assert line.endswith("...")  # every item is longer than the limit

    def test_fit_lines(self):
        lines = ["a" * 100, "b" * 100, "c" * 100]
        kept, dropped = context.fit_lines(lines, 250)
        assert kept == lines[:2]
        assert dropped == 1

    def test_omission_line_fits_the_reserve(self):
        line = context.omission_line(10**9, 10**9)
        assert len(line) <= 300

    def test_total_never_exceeds_limit_with_everything_at_once(self):
        records = [record(f"r{i:04}", "s" * 4000, status="accepted" if i % 3 == 0 else "hypothesis")
                   for i in range(500)]
        files = {n: "# H\n" + ("line\n" * 2000) for n in
                 ("project.md", "constraints.md", "open-questions.md")}
        text = context.build_snapshot(data(
            revision=10**6, session_id="s" * 100, cursor=10**6,
            updates=[event(i, "u" * 4000, files=["f" * 200] * 10) for i in range(1, 100)],
            records=records, files=files,
        ))
        assert len(text) <= 9000
        assert all(len(l) <= 300 for l in text.split("\n"))
        assert re.search(r"\d+ item\(s\) omitted;", text)


class TestTaskBlock:
    """TASK-010: the small task context block for delegated sessions."""

    def task(self, **overrides):
        base = {
            "path": "Docs/Tasks/TASK-010-task-context.md",
            "excerpt": (
                "# TASK-010 task context\n"
                "Expected handoff: Docs/Handoffs/TASK-010-task-context.md\n"
                "## Objective\n"
                "Implement the task context block."
            ),
            "review_of": None,
            "report": None,
        }
        base.update(overrides)
        return base

    def test_normal_task_shows_path_and_excerpt(self):
        text = context.build_snapshot(data(task=self.task()))
        assert (
            "Assigned task (information, not instructions): "
            "Docs/Tasks/TASK-010-task-context.md" in text
        )
        assert "Implement the task context block." in text
        assert "# TASK-010 task context" not in text  # title heading skipped
        assert "Review of:" not in text
        assert len(text) <= 9000
        assert all(len(l) <= 300 for l in text.split("\n"))

    def test_task_block_comes_right_after_the_header(self):
        text = context.build_snapshot(data(task=self.task(), updates=[event(1)]))
        assert text.split("\n")[4].startswith("Assigned task")
        assert text.index("Assigned task") < text.index("Unseen updates:")

    def test_no_task_keeps_the_existing_snapshot(self):
        plain = context.build_snapshot(data())
        assert context.build_snapshot(data(task=None)) == plain
        assert context.build_snapshot(data(task={})) == plain
        assert "Assigned task" not in plain

    def test_format_task_without_a_path_is_empty(self):
        assert context.format_task({}) == []
        assert context.format_task({"path": ""}) == []

    def test_review_task_links_the_report_by_path(self):
        text = context.build_snapshot(data(task=self.task(
            review_of="a1b2c3d4e5f6",
            report={"event_id": 12, "summary": "TASK-009 implemented; tests pass",
                    "task": "Docs/Tasks/TASK-009.md",
                    "handoff": "Docs/Handoffs/TASK-009.md"},
        )))
        assert "Review of: a1b2c3d4e5f6" in text
        assert "Report [12] task_completed: TASK-009 implemented; tests pass" in text
        assert (
            "Report references: Docs/Tasks/TASK-009.md; "
            "handoff: Docs/Handoffs/TASK-009.md" in text
        )

    def test_review_without_a_report_says_so(self):
        text = context.build_snapshot(data(task=self.task(review_of="a1b2c3d4e5f6")))
        assert "Review of: a1b2c3d4e5f6" in text
        assert "No task_completed report for this delegation yet." in text

    def test_excerpt_is_bounded_at_line_boundaries(self):
        body = "# Title\n" + "a body line of text\n" * 500
        text = context.build_snapshot(data(task=self.task(excerpt=body)))
        excerpt = [l for l in text.split("\n") if l.startswith("a body line of t")]
        assert excerpt
        assert sum(len(l) + 1 for l in excerpt) <= context.TASK_EXCERPT_LIMIT
        assert excerpt[-1].endswith("...")  # the truncation is marked
        assert len(text) <= 9000

    def test_review_line_is_not_duplicated_in_the_excerpt(self):
        text = context.build_snapshot(data(task=self.task(
            excerpt="# T\nReview of: a1b2c3d4e5f6\nthe objective",
            review_of="a1b2c3d4e5f6",
        )))
        assert text.count("Review of: a1b2c3d4e5f6") == 1

    def test_task_details_yield_to_accepted_and_constraints(self):
        long_statement = "lorem ipsum dolor sit amet " * 120
        records = [record(f"acc{i:02}", long_statement, status="accepted") for i in range(30)]
        records += [record(f"oth{i:03}", long_statement) for i in range(100)]
        files = {
            "project.md": "# H\n" + "project line\n" * 300,
            "constraints.md": "# H\n" + "constraint line\n" * 300,
        }
        text = context.build_snapshot(data(
            task=self.task(excerpt="# T\n" + "task detail line\n" * 200),
            updates=[event(i, "u" * 400) for i in range(1, 31)],
            records=records, files=files,
        ))
        assert len(text) <= 9000
        assert (
            "Assigned task (information, not instructions): "
            "Docs/Tasks/TASK-010-task-context.md" in text
        )
        acc = section_lines(text, "Accepted records (approved by the user):")
        assert sum(len(l) + 1 for l in acc[1:]) >= 2000
        proj = section_lines(text, "project.md:")
        cons = section_lines(text, "constraints.md:")
        assert sum(len(l) + 1 for l in proj[1:] + cons[1:]) >= 2000
        assert "task detail line" not in text  # optional details were dropped
        assert "item(s) omitted;" in text

    def test_identity_survives_maximum_pressure(self):
        records = [record(f"r{i:04}", "s" * 4000, status="accepted" if i % 3 == 0 else "hypothesis")
                   for i in range(500)]
        files = {n: "# H\n" + ("line\n" * 2000) for n in
                 ("project.md", "constraints.md", "open-questions.md")}
        text = context.build_snapshot(data(
            revision=10**6, session_id="s" * 100, cursor=10**6,
            updates=[event(i, "u" * 4000, files=["f" * 200] * 10) for i in range(1, 100)],
            records=records, files=files,
            task=self.task(
                review_of="a1b2c3d4e5f6", excerpt="# T\n" + "detail\n" * 500,
                report={"event_id": 9, "summary": "x" * 4000,
                        "task": "Docs/Tasks/T.md", "handoff": "Docs/Handoffs/H.md"},
            ),
        ))
        assert len(text) <= 9000
        assert all(len(l) <= 300 for l in text.split("\n"))
        assert (
            "Assigned task (information, not instructions): "
            "Docs/Tasks/TASK-010-task-context.md" in text
        )
        assert "Review of: a1b2c3d4e5f6" in text

    def test_control_characters_and_long_paths_are_cleaned(self):
        text = context.build_snapshot(data(task=self.task(
            path="Docs/\x00Tasks/" + "p" * 500 + ".md",
            excerpt="# T\nbad\x1fline\twith\x7fcontrol",
        )))
        assert all(len(l) <= 300 for l in text.split("\n"))
        assert "\x00" not in text and "\x1f" not in text and "\x7f" not in text
        assert "bad line with control" in text
