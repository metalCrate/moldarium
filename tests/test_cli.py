"""CLI through subprocess with `python -m agent_sync` — acceptance criterion 8.

Covers every command, --json, all exit codes, a BOM-prefixed file, and
non-ASCII text through stdin and stdout.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import agent_sync

UNICODE_SUMMARY = "Ünïcödé 测试 🚀 — café"


def out_json(proc):
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    text = proc.stdout.decode("utf-8")
    return json.loads(text)  # exactly one JSON document


def err_text(proc):
    return proc.stderr.decode("utf-8", "replace")


@pytest.fixture
def cli(project_root, run_cli):
    def call(*args, input=None, env=None, cwd=None):
        return run_cli(
            list(args), cwd if cwd is not None else project_root,
            input=input, env=env,
        )

    return call


class TestInitAndStatus:
    def test_init_and_init_json(self, tmp_path, run_cli):
        target = tmp_path / "fresh proj"
        proc = run_cli(["init", "--root", str(target), "--json"], tmp_path)
        data = out_json(proc)
        assert data["root"] == str(target.resolve())
        assert (target / ".agent-sync" / "config.json").is_file()
        assert (target / ".agent-sync" / "knowledge" / "project.md").is_file()
        # init again: success, files preserved
        (target / ".agent-sync" / "knowledge" / "project.md").write_text(
            "# edited\n", encoding="utf-8"
        )
        proc = run_cli(["init", "--root", str(target)], tmp_path)
        assert proc.returncode == 0
        assert (
            target / ".agent-sync" / "knowledge" / "project.md"
        ).read_text(encoding="utf-8") == "# edited\n"

    def test_init_defaults_to_cwd(self, tmp_path, run_cli):
        proc = run_cli(["init"], tmp_path)
        assert proc.returncode == 0
        assert (tmp_path / ".agent-sync" / "config.json").is_file()

    def test_status_empty(self, cli):
        data = out_json(cli("status", "--json"))
        assert data == {"revision": 0, "sessions": []}

    def test_status_human(self, cli):
        proc = cli("status")
        assert proc.returncode == 0
        assert b"revision: 0" in proc.stdout

    def test_not_initialized_exit_3(self, tmp_path, run_cli):
        (tmp_path / ".git").mkdir()  # boundary so the walk cannot escape
        for args in (["status"], ["sync"], ["changes", "--since", "0"]):
            proc = run_cli(args, tmp_path)
            assert proc.returncode == 3, err_text(proc)
            assert len(err_text(proc).strip().splitlines()) == 1
            assert "Traceback" not in err_text(proc)


class TestSessions:
    def test_session_start_end_json(self, cli):
        data = out_json(
            cli(
                "session", "start", "--agent", "claude", "--id", "s1",
                "--provider", "anthropic", "--model", "opus", "--json",
            )
        )
        assert data["session_id"] == "s1"
        assert data["agent"] == "claude"
        assert data["cursor"] == 0
        assert data["ended_at"] is None
        ended = out_json(cli("session", "end", "--session", "s1", "--json"))
        assert ended["ended_at"] is not None
        # Re-register reopens.
        reopened = out_json(
            cli("session", "start", "--agent", "claude", "--id", "s1", "--json")
        )
        assert reopened["ended_at"] is None

    def test_session_start_generates_uuid(self, cli):
        data = out_json(cli("session", "start", "--agent", "qwen", "--json"))
        assert len(data["session_id"]) == 36

    def test_session_start_requires_agent(self, cli):
        proc = cli("session", "start")
        assert proc.returncode == 2

    def test_env_session_fallback(self, cli):
        out_json(cli("session", "start", "--agent", "claude", "--id", "envs", "--json"))
        proc = cli("session", "end", env={"AGENT_SYNC_SESSION": "envs"})
        assert proc.returncode == 0, err_text(proc)
        assert b"envs" in proc.stdout

    def test_missing_session_is_usage_error(self, cli):
        for args in (
            ["session", "end"],
            ["sync"],
            ["acknowledge", "0"],
        ):
            proc = cli(*args)
            assert proc.returncode == 2, err_text(proc)
            assert "Traceback" not in err_text(proc)


class TestPublishSyncChanges:
    def test_publish_file_with_bom_and_unicode(self, cli, tmp_path):
        out_json(
            cli("session", "start", "--agent", "claude", "--id", "s1",
                "--provider", "anthropic", "--model", "opus", "--json")
        )
        event = {
            "type": "implementation_changed",
            "summary": UNICODE_SUMMARY,
            "changed_files": ["src\\a.py"],
            "priority": "high",
        }
        path = tmp_path / "event.json"
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps(event, ensure_ascii=False).encode("utf-8"))
        data = out_json(cli("publish", str(path), "--session", "s1", "--json"))
        assert data["created"] is True
        assert data["event"]["summary"] == UNICODE_SUMMARY
        assert data["event"]["changed_files"] == ["src/a.py"]
        assert data["event"]["author"] == {
            "kind": "agent", "provider": "anthropic", "model": "opus",
            "session_id": "s1",
        }
        assert data["event"]["event_id"] == 1

    def test_publish_stdin_unicode_as_user(self, cli):
        event = {"type": "finding_reported", "summary": UNICODE_SUMMARY}
        proc = cli(
            "publish", "-", "--as-user", "--json",
            input=json.dumps(event, ensure_ascii=False).encode("utf-8"),
        )
        data = out_json(proc)
        assert data["event"]["summary"] == UNICODE_SUMMARY
        assert data["event"]["author"]["kind"] == "user"
        assert data["event"]["author"]["session_id"] is None

    def test_publish_stdin_bom(self, cli):
        event = {"type": "finding_reported", "summary": "bom stdin"}
        proc = cli(
            "publish", "-", "--json",
            input=b"\xef\xbb\xbf" + json.dumps(event).encode("utf-8"),
        )
        assert out_json(proc)["event"]["summary"] == "bom stdin"

    def test_as_user_ignores_env_session(self, cli):
        out_json(cli("session", "start", "--agent", "claude", "--id", "s1", "--json"))
        event = {"type": "finding_reported", "summary": "user override"}
        proc = cli(
            "publish", "-", "--as-user", "--json",
            input=json.dumps(event).encode("utf-8"),
            env={"AGENT_SYNC_SESSION": "s1"},
        )
        data = out_json(proc)
        assert data["event"]["author"]["kind"] == "user"
        assert data["event"]["author"]["session_id"] is None

    def test_as_user_conflicts_with_explicit_session(self, cli):
        proc = cli("publish", "-", "--as-user", "--session", "s1")
        assert proc.returncode == 2
        assert "Traceback" not in err_text(proc)

    def test_publish_uses_env_session(self, cli):
        out_json(cli("session", "start", "--agent", "claude", "--id", "s1", "--json"))
        event = {"type": "finding_reported", "summary": "via env"}
        proc = cli(
            "publish", "-", "--json",
            input=json.dumps(event).encode("utf-8"),
            env={"AGENT_SYNC_SESSION": "s1"},
        )
        assert out_json(proc)["event"]["author"]["session_id"] == "s1"

    def test_publish_without_session_is_unknown(self, cli):
        event = {"type": "finding_reported", "summary": "no session"}
        proc = cli("publish", "-", "--json", input=json.dumps(event).encode("utf-8"))
        assert out_json(proc)["event"]["author"]["kind"] == "unknown"

    def test_publish_idempotent_retry(self, cli, tmp_path):
        event = {"type": "finding_reported", "summary": "once", "idempotency_key": "k"}
        path = tmp_path / "e.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        first = out_json(cli("publish", str(path), "--json"))
        second = out_json(cli("publish", str(path), "--json"))
        assert first["created"] is True
        assert second["created"] is False
        assert second["event"]["event_id"] == first["event"]["event_id"]

    def test_publish_invalid_json_exit_1(self, cli, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not json", encoding="utf-8")
        proc = cli("publish", str(path))
        assert proc.returncode == 1
        assert len(err_text(proc).strip().splitlines()) == 1
        assert "Traceback" not in err_text(proc)

    def test_publish_invalid_event_exit_1(self, cli):
        proc = cli(
            "publish", "-", "--json",
            input=json.dumps({"type": "finding_reported", "summary": ""}).encode("utf-8"),
        )
        assert proc.returncode == 1
        assert "summary" in err_text(proc)

    def test_publish_missing_file_exit_1(self, cli, tmp_path):
        proc = cli("publish", str(tmp_path / "nope.json"))
        assert proc.returncode == 1

    def test_sync_does_not_acknowledge(self, cli):
        out_json(cli("session", "start", "--agent", "claude", "--id", "s1", "--json"))
        out_json(cli("session", "start", "--agent", "qwen", "--id", "s2", "--json"))
        for i in range(3):
            event = {"type": "finding_reported", "summary": f"q{i}"}
            out_json(
                cli("publish", "-", "--session", "s2", "--json",
                    input=json.dumps(event).encode("utf-8"))
            )
        own = {"type": "finding_reported", "summary": "own"}
        out_json(
            cli("publish", "-", "--session", "s1", "--json",
                input=json.dumps(own).encode("utf-8"))
        )
        data = out_json(cli("sync", "--session", "s1", "--json"))
        assert [e["event_id"] for e in data["events"]] == [1, 2, 3]
        status = out_json(cli("status", "--json"))
        s1 = next(s for s in status["sessions"] if s["session_id"] == "s1")
        assert s1["cursor"] == 0  # sync did NOT acknowledge
        assert s1["unseen"] == 3
        # Human output works too.
        proc = cli("sync", "--session", "s1")
        assert proc.returncode == 0
        assert b"3 update(s)" in proc.stdout

    def test_changes_since_and_limit(self, cli):
        for i in range(5):
            event = {"type": "finding_reported", "summary": f"e{i}"}
            out_json(
                cli("publish", "-", "--json", input=json.dumps(event).encode("utf-8"))
            )
        data = out_json(cli("changes", "--since", "2", "--limit", "2", "--json"))
        assert [e["event_id"] for e in data["events"]] == [3, 4]
        data = out_json(cli("changes", "--since", "0", "--json"))
        assert len(data["events"]) == 5
        proc = cli("changes", "--since", "4")
        assert proc.returncode == 0
        assert b"[5]" in proc.stdout

    def test_changes_requires_since(self, cli):
        assert cli("changes").returncode == 2

    def test_acknowledge(self, cli):
        out_json(cli("session", "start", "--agent", "claude", "--id", "s1", "--json"))
        event = {"type": "finding_reported", "summary": "e"}
        out_json(cli("publish", "-", "--json", input=json.dumps(event).encode("utf-8")))
        data = out_json(cli("acknowledge", "1", "--session", "s1", "--json"))
        assert data["cursor"] == 1
        # Beyond revision: domain error.
        proc = cli("acknowledge", "5", "--session", "s1")
        assert proc.returncode == 1
        assert "event_id" in err_text(proc)
        # Non-integer: usage error from argparse.
        assert cli("acknowledge", "abc", "--session", "s1").returncode == 2


class TestVersion:
    def test_version_prints_version_and_package_path(self, cli):
        proc = cli("--version")
        assert proc.returncode == 0, err_text(proc)
        text = proc.stdout.decode("utf-8")
        assert f"agent-sync {agent_sync.__version__}" in text
        package = Path(agent_sync.__file__).resolve().parent
        assert f"package: {package}" in text
        # The final line is where the import came from, so a stale
        # site-packages copy that shadows the checkout is visible.
        assert text.strip().splitlines()[-1].startswith("package: ")


class TestUsageAndErrors:
    def test_no_command_exit_2(self, cli):
        assert cli().returncode == 2

    def test_unknown_command_exit_2(self, cli):
        assert cli("bogus").returncode == 2

    def test_unknown_flag_exit_2(self, cli):
        assert cli("status", "--bogus").returncode == 2

    def test_error_output_is_one_line_no_traceback(self, cli):
        proc = cli("acknowledge", "99", "--session", "ghost")
        assert proc.returncode == 1
        text = err_text(proc).strip()
        assert len(text.splitlines()) == 1
        assert "Traceback" not in text

    def test_json_flag_on_every_command(self, cli, tmp_path):
        # Each command accepts --json after the command name and emits
        # exactly one JSON document.
        path = tmp_path / "e.json"
        path.write_text(
            json.dumps({"type": "finding_reported", "summary": "j"}),
            encoding="utf-8",
        )
        out_json(cli("session", "start", "--agent", "a", "--id", "j1", "--json"))
        out_json(cli("publish", str(path), "--session", "j1", "--json"))
        out_json(cli("sync", "--session", "j1", "--json"))
        out_json(cli("changes", "--since", "0", "--json"))
        out_json(cli("acknowledge", "1", "--session", "j1", "--json"))
        out_json(cli("session", "end", "--session", "j1", "--json"))
        out_json(cli("status", "--json"))
        out_json(cli("init", "--json"))

    def test_runs_from_subdirectory(self, project_root, run_cli):
        deep = project_root / "src" / "deep"
        deep.mkdir(parents=True)
        proc = run_cli(["status", "--json"], deep)
        assert out_json(proc)["revision"] == 0

    def test_module_entry_point_matches_console_shape(self, project_root, cli_env):
        # python -m agent_sync --help works (exit 0).
        proc = subprocess.run(
            [sys.executable, "-m", "agent_sync", "--help"],
            cwd=str(project_root), capture_output=True, env=cli_env, timeout=60,
        )
        assert proc.returncode == 0
        assert b"agent-sync" in proc.stdout


def test_unstorable_input_is_a_one_line_error(cli, tmp_path):
    cli("init")
    event = tmp_path / "event.json"
    event.write_text('{"type": "finding_reported", "summary": "\\ud800"}', encoding="utf-8")
    for args in (["publish", str(event)], ["changes", "--since", "9" * 30]):
        proc = cli(*args)
        assert proc.returncode == 1
        assert err_text(proc).startswith("error: ")
        assert len(err_text(proc).splitlines()) == 1


class TestDelegateSourceHelp:
    """TASK-042 criterion 7: the help and guide text call --source self-reported."""

    def test_guide_calls_source_self_reported(self, cli):
        proc = cli("guide")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "--source" in text and "self-reported" in text

    def test_delegate_help_lists_source(self, cli):
        proc = cli("delegate", "--help")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "--source" in text and "self-reported" in text
