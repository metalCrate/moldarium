"""FIX-001 regression tests: three reviewed edge-case bugs.

1. ``wait --timeout`` rejects non-finite and non-positive minutes (NaN/inf
   would never satisfy ``elapsed >= timeout``); the 240-minute (4-hour)
   default is unchanged.
2. ``publish FILE --details/--system`` is a usage error, not a silent ignore.
3. An ``Expected handoff:`` line with trailing whitespace only is an empty
   declaration (no handoff), not a one-space path.

Existing tests are intentionally untouched per the task scope; the known
conflict with test_completion.py::test_cli (its ``--timeout 0`` case) is
recorded in Docs/Handoffs/FIX-001-cli-completion-edges.md.
"""

from __future__ import annotations

import json

import pytest

from agent_sync import completion

ID = "0123456789ab"
TASK = "Docs/Tasks/T 1.md"


def err_text(proc):
    return proc.stderr.decode("utf-8", "replace")


def assert_usage_error(proc):
    assert proc.returncode == 2, err_text(proc)
    lines = err_text(proc).strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("error:")
    assert "Traceback" not in err_text(proc)


class TestWaitTimeoutEdges:
    @pytest.mark.parametrize(
        "value", ["nan", "-nan", "inf", "-inf", "0", "-1", "0.0", "1e400"]
    )
    def test_invalid_timeout_is_usage_error(self, project_root, run_cli, value):
        proc = run_cli(["wait", ID, f"--timeout={value}"], project_root)
        assert_usage_error(proc)
        assert "timeout" in err_text(proc)
        assert proc.stdout == b""

    def test_positive_timeout_still_times_out(self, project_root, run_cli):
        # 0.01 minutes = 0.6 s: valid, so the wait runs and reports timeout
        # (exit 1) after the first 2 s poll.
        proc = run_cli(["wait", ID, "--timeout", "0.01"], project_root)
        assert proc.returncode == 1, err_text(proc)
        assert b"No report yet" in proc.stdout

    def test_positive_timeout_still_finds_report(self, project_root, run_cli):
        env = {completion.ID_ENV: ID, completion.TASK_ENV: "T.md"}
        assert run_cli(["finish", "done"], project_root, env=env).returncode == 0
        proc = run_cli(["wait", ID, "--timeout", "1"], project_root)
        assert proc.returncode == 0, err_text(proc)
        assert b"done" in proc.stdout

    def test_default_timeout_is_still_four_hours(self):
        from agent_sync import cli

        args = cli._build_parser().parse_args(["wait", ID])
        assert args.timeout == 240  # minutes; the documented 4-hour default


@pytest.fixture
def event_file(tmp_path):
    path = tmp_path / "ev.json"
    path.write_text(
        json.dumps({"type": "finding_reported", "summary": "from file"}),
        encoding="utf-8",
    )
    return path


class TestPublishFileFlagEdges:
    @pytest.mark.parametrize("flag", ["--details", "--system"])
    def test_file_with_details_or_system_is_usage_error(
        self, project_root, run_cli, event_file, flag
    ):
        proc = run_cli(["publish", str(event_file), flag, "x"], project_root)
        assert_usage_error(proc)
        assert "publish" in err_text(proc)

    def test_file_with_both_flags_is_usage_error(
        self, project_root, run_cli, event_file
    ):
        proc = run_cli(
            ["publish", str(event_file), "--details", "x", "--system", "y"],
            project_root,
        )
        assert_usage_error(proc)

    def test_stdin_with_details_is_usage_error(self, project_root, run_cli):
        proc = run_cli(["publish", "-", "--details", "x"], project_root, input=b"{}")
        assert_usage_error(proc)

    def test_details_without_type_summary_is_usage_error(self, project_root, run_cli):
        proc = run_cli(["publish", "--details", "x"], project_root)
        assert_usage_error(proc)

    def test_file_alone_still_publishes(self, project_root, run_cli, event_file):
        proc = run_cli(["publish", str(event_file), "--json"], project_root)
        assert proc.returncode == 0, err_text(proc)
        data = json.loads(proc.stdout.decode("utf-8"))
        assert data["created"] is True
        assert data["event"]["summary"] == "from file"

    def test_details_and_system_still_work_with_flags(self, project_root, run_cli):
        proc = run_cli(
            ["publish", "--type", "finding_reported", "--summary", "s",
             "--details", "d", "--system", "sys", "--json"],
            project_root,
        )
        assert proc.returncode == 0, err_text(proc)
        event = json.loads(proc.stdout.decode("utf-8"))["event"]
        assert event["details"] == "d"
        assert event["system"] == "sys"


class TestEmptyHandoffDeclarationEdges:
    @pytest.mark.parametrize("body", [
        "Expected handoff: \n",
        "Expected handoff:\t\n",
        "Expected handoff:   \n",
        "Expected handoff:\n",
        "Expected handoff: \t \n",
    ])
    def test_empty_declaration_is_none(self, tmp_path, body):
        (tmp_path / "T.md").write_bytes(("# Task\n" + body).encode("utf-8"))
        assert completion._declared_handoff(tmp_path, "T.md") is None

    def test_empty_declaration_with_crlf_and_bom(self, tmp_path):
        (tmp_path / "T.md").write_bytes(
            b"\xef\xbb\xbf# Task\r\nExpected handoff: \r\n"
        )
        assert completion._declared_handoff(tmp_path, "T.md") is None

    def test_real_declaration_still_found_and_trimmed(self, tmp_path):
        (tmp_path / "T.md").write_text(
            "# Task\nExpected handoff: Docs/Handoffs/H 1.md \t\n", encoding="utf-8"
        )
        assert completion._declared_handoff(tmp_path, "T.md") == "Docs/Handoffs/H 1.md"

    def test_empty_line_does_not_hide_a_later_declaration(self, tmp_path):
        (tmp_path / "T.md").write_text(
            "# Task\nExpected handoff: \nExpected handoff: Docs/H.md\n",
            encoding="utf-8",
        )
        assert completion._declared_handoff(tmp_path, "T.md") == "Docs/H.md"

    def test_finish_with_empty_declaration_is_legacy(
        self, sync, project_root, monkeypatch
    ):
        monkeypatch.setenv(completion.ID_ENV, ID)
        monkeypatch.setenv(completion.TASK_ENV, TASK)
        path = project_root / TASK
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Task\n\nExpected handoff: \n", encoding="utf-8")
        event = completion.finish(sync, "done", None)
        assert event.references == [TASK, f"delegation:{ID}"]
        assert event.changed_files == [] and event.verification is None

    def test_cli_finish_with_empty_declaration_succeeds(self, project_root, run_cli):
        path = project_root / TASK
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Task\n\nExpected handoff: \n", encoding="utf-8")
        env = {completion.ID_ENV: ID, completion.TASK_ENV: TASK}
        proc = run_cli(["finish", "done", "--json"], project_root, env=env)
        assert proc.returncode == 0, err_text(proc)
        event = json.loads(proc.stdout.decode("utf-8"))
        assert event["references"] == [TASK, f"delegation:{ID}"]
