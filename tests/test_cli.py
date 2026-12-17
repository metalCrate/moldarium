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
from agent_sync import knowledge_index
from agent_sync.core import AgentSync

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


def _seed(project_root):
    """One record and one authoritative doc mentioning 'decoder'."""
    with AgentSync.open(project_root) as sync:
        sync.put_knowledge(
            {"id": "arch.decoder", "category": "decision",
             "statement": "The decoder rejects unknown fields", "status": "proposed"},
            expected_revision=0, author_kind="user",
        )
    docs = project_root / "Docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "Architecture.md").write_text(
        "# Architecture\nThe decoder rejects unknown fields.\n", encoding="utf-8"
    )


class TestIndexCommand:
    """TASK-047: agent-sync index [--rebuild] [--check] [--json] (D34)."""

    def test_index_build_json(self, cli, project_root):
        _seed(project_root)
        data = out_json(cli("index", "--json"))
        assert set(data) == {
            "indexed", "updated", "unchanged", "removed", "total", "fts5"
        }
        assert data["indexed"] == data["total"] > 0
        with AgentSync.open(project_root) as sync:
            assert knowledge_index.index_path(sync).is_file()

    def test_index_incremental_then_rebuild(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        second = out_json(cli("index", "--json"))
        assert second["indexed"] == 0
        assert second["unchanged"] == second["total"]
        rebuilt = out_json(cli("index", "--rebuild", "--json"))
        assert rebuilt["indexed"] == rebuilt["total"]
        assert rebuilt["unchanged"] == 0
        assert rebuilt["total"] == second["total"]

    def test_index_check_json(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        data = out_json(cli("index", "--check", "--json"))
        assert data["exists"] is True
        assert data["stale"] == data["missing"] == data["orphaned"] == 0
        assert data["total_expected"] > 0

    def test_index_check_without_index_creates_nothing(self, cli, project_root):
        _seed(project_root)
        with AgentSync.open(project_root) as sync:
            path = knowledge_index.index_path(sync)
        assert not path.exists()
        data = out_json(cli("index", "--check", "--json"))
        assert data["exists"] is False
        assert data["missing"] == data["total_expected"]
        assert not path.exists()  # --check never creates index.db

    def test_index_human_output(self, cli, project_root):
        _seed(project_root)
        proc = cli("index")
        assert proc.returncode == 0, err_text(proc)
        assert b"total" in proc.stdout
        proc = cli("index", "--check")
        assert proc.returncode == 0
        assert b"stale" in proc.stdout

    def test_index_not_initialized_exit_3(self, tmp_path, run_cli):
        (tmp_path / ".git").mkdir()
        proc = run_cli(["index"], tmp_path)
        assert proc.returncode == 3, err_text(proc)


class TestKnowledgeSearchIndex:
    """TASK-047: knowledge search --all-docs/--limit and default compatibility."""

    def test_default_search_no_index_keeps_record_format(self, cli, project_root):
        _seed(project_root)
        data = out_json(cli("knowledge", "search", "decoder", "--json"))
        assert "records" in data and "hits" not in data
        assert [r["id"] for r in data["records"]] == ["arch.decoder"]
        assert data["records"][0]["revision"] == 1

    def test_default_search_with_index_keeps_record_format(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        data = out_json(cli("knowledge", "search", "decoder", "--json"))
        assert "records" in data and "hits" not in data
        assert [r["id"] for r in data["records"]] == ["arch.decoder"]
        # Full record shape preserved (statement/status/revision present).
        rec = data["records"][0]
        assert rec["statement"] == "The decoder rejects unknown fields"
        assert rec["status"] == "proposed"

    def test_default_search_human_format(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        proc = cli("knowledge", "search", "decoder")
        assert proc.returncode == 0, err_text(proc)
        text = proc.stdout.decode("utf-8")
        assert "1 record(s)" in text
        assert "arch.decoder r1 (proposed):" in text

    def test_all_docs_returns_ranked_hits(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        data = out_json(cli("knowledge", "search", "decoder", "--all-docs", "--json"))
        assert data["mode"] == "fts5"
        assert data["query"] == "decoder"
        refs = {h["source_ref"] for h in data["hits"]}
        assert "arch.decoder" in refs
        assert "Docs/Architecture.md" in refs
        for hit in data["hits"]:
            expected = {
                "source_kind", "source_ref", "title", "status", "digest",
                "score", "snippet",
            }
            if hit["source_kind"] == "doc":
                expected.add("doc_kind")
            assert set(hit) == expected

    def test_all_docs_limit(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        data = out_json(
            cli("knowledge", "search", "decoder", "--all-docs", "--limit", "1", "--json")
        )
        assert len(data["hits"]) == 1

    def test_all_docs_fallback_without_index(self, cli, project_root):
        _seed(project_root)
        data = out_json(cli("knowledge", "search", "decoder", "--all-docs", "--json"))
        assert data["mode"] == "fallback"
        refs = {h["source_ref"] for h in data["hits"]}
        assert "arch.decoder" in refs

    def test_all_docs_human_output(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        proc = cli("knowledge", "search", "decoder", "--all-docs")
        assert proc.returncode == 0, err_text(proc)
        assert b"hit(s)" in proc.stdout

    def test_special_query_all_docs_no_error(self, cli, project_root):
        _seed(project_root)
        out_json(cli("index", "--json"))
        proc = cli("knowledge", "search", "NEAR(decode*)", "--all-docs", "--json")
        assert proc.returncode == 0, err_text(proc)
        assert "hits" in out_json(proc)

    def test_guide_documents_index_and_all_docs(self, cli):
        proc = cli("guide")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "agent-sync index" in text
        assert "--all-docs" in text
        assert "--rebuild" in text and "--check" in text


PROMOTE_HANDOFF = "Docs/Handoffs/TASK-050-demo.md"
PROMOTE_TEXT = (
    "# Demo handoff\n\n"
    "## Knowledge to record\n\n"
    "- [decision] The decoder rejects unknown fields.\n"
    "- [fact] Paths are stored project-relative.\n"
)


def _write_promote_handoff(project_root, text=PROMOTE_TEXT):
    path = project_root / PROMOTE_HANDOFF
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


class TestKnowledgePromote:
    """TASK-050: agent-sync knowledge promote PATH [--apply] [--max N] (D36)."""

    def test_dry_run_default_writes_nothing(self, cli, project_root):
        _write_promote_handoff(project_root)
        data = out_json(cli("knowledge", "promote", PROMOTE_HANDOFF, "--json"))
        assert set(data) == {
            "handoff", "candidates", "duplicates", "actionable", "truncated"
        }
        assert data["handoff"] == PROMOTE_HANDOFF
        assert len(data["candidates"]) == 2
        assert data["actionable"] == 2
        assert data["duplicates"] == data["truncated"] == 0
        for candidate in data["candidates"]:
            assert candidate["duplicate_of"] is None
            assert candidate["evidence_path"] == PROMOTE_HANDOFF
            assert "fingerprint" in candidate and "similar" in candidate
        # Nothing written: no records, no index.db.
        listed = out_json(cli("knowledge", "list", "--json"))
        assert listed["records"] == []
        with AgentSync.open(project_root) as sync:
            assert not knowledge_index.index_path(sync).exists()

    def test_dry_run_bom_and_fences(self, cli, project_root):
        text = (
            "```markdown\n## Knowledge to record\n- fenced fake\n```\n"
            "## Knowledge to record\n- real statement\n"
        )
        path = project_root / PROMOTE_HANDOFF
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        data = out_json(cli("knowledge", "promote", PROMOTE_HANDOFF, "--json"))
        assert [c["statement"] for c in data["candidates"]] == ["real statement"]

    def test_apply_writes_proposed_then_idempotent(self, cli, project_root):
        _write_promote_handoff(project_root)
        out_json(cli("session", "start", "--agent", "test", "--id", "s1", "--json"))
        env = {"AGENT_SYNC_SESSION": "s1"}
        first = out_json(
            cli("knowledge", "promote", PROMOTE_HANDOFF, "--apply", "--json", env=env)
        )
        assert first["written"] == 2
        records = out_json(cli("knowledge", "list", "--json"))["records"]
        assert len(records) == 2
        for record in records:
            assert record["status"] == "proposed"
            assert record["evidence"] == [PROMOTE_HANDOFF]
        second = out_json(
            cli("knowledge", "promote", PROMOTE_HANDOFF, "--apply", "--json", env=env)
        )
        assert second["written"] == 0
        assert second["duplicates"] == 2
        assert len(out_json(cli("knowledge", "list", "--json"))["records"]) == 2

    def test_apply_explicit_session_flag(self, cli, project_root):
        _write_promote_handoff(project_root)
        out_json(cli("session", "start", "--agent", "test", "--id", "s2", "--json"))
        data = out_json(
            cli(
                "knowledge", "promote", PROMOTE_HANDOFF, "--apply",
                "--session", "s2", "--json",
            )
        )
        assert data["written"] == 2

    def test_dry_run_flags_duplicates_and_similar(self, cli, project_root):
        _seed(project_root)  # arch.decoder: The decoder rejects unknown fields
        _write_promote_handoff(project_root)
        out_json(cli("index", "--json"))
        data = out_json(cli("knowledge", "promote", PROMOTE_HANDOFF, "--json"))
        assert data["duplicates"] == 1
        assert data["actionable"] == 1
        first = data["candidates"][0]
        assert first["duplicate_of"] == "arch.decoder"
        assert any(s["id"] == "arch.decoder" for s in first["similar"])
        # The dry run with an existing index still writes nothing.
        assert len(out_json(cli("knowledge", "list", "--json"))["records"]) == 1

    def test_max_caps_drafts(self, cli, project_root):
        _write_promote_handoff(project_root)
        data = out_json(
            cli("knowledge", "promote", PROMOTE_HANDOFF, "--max", "1", "--json")
        )
        assert len(data["candidates"]) == 1
        assert data["truncated"] == 1
        out_json(cli("session", "start", "--agent", "test", "--id", "s3", "--json"))
        applied = out_json(
            cli(
                "knowledge", "promote", PROMOTE_HANDOFF, "--apply", "--max", "1",
                "--json", env={"AGENT_SYNC_SESSION": "s3"},
            )
        )
        assert applied["written"] == 1
        assert len(out_json(cli("knowledge", "list", "--json"))["records"]) == 1

    def test_no_section_zero_candidates(self, cli, project_root):
        _write_promote_handoff(project_root, "# Handoff\n\nNothing to record.\n")
        data = out_json(cli("knowledge", "promote", PROMOTE_HANDOFF, "--json"))
        assert data["candidates"] == []
        assert data["duplicates"] == data["actionable"] == data["truncated"] == 0

    def test_human_output(self, cli, project_root):
        _write_promote_handoff(project_root)
        proc = cli("knowledge", "promote", PROMOTE_HANDOFF)
        assert proc.returncode == 0, err_text(proc)
        text = proc.stdout.decode("utf-8")
        assert "dry run" in text and "2 candidate(s)" in text
        out_json(cli("session", "start", "--agent", "test", "--id", "s4", "--json"))
        proc = cli(
            "knowledge", "promote", PROMOTE_HANDOFF, "--apply",
            env={"AGENT_SYNC_SESSION": "s4"},
        )
        assert proc.returncode == 0, err_text(proc)
        assert b"wrote 2 draft(s) as proposed" in proc.stdout

    def test_missing_file_exit_1(self, cli):
        proc = cli("knowledge", "promote", "Docs/Handoffs/nope.md")
        assert proc.returncode == 1
        assert err_text(proc).startswith("error: ")
        assert len(err_text(proc).splitlines()) == 1

    def test_outside_project_exit_1(self, cli, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("## Knowledge to record\n- a statement\n", encoding="utf-8")
        proc = cli("knowledge", "promote", str(outside))
        assert proc.returncode == 1
        assert "outside the project" in err_text(proc)

    def test_apply_without_session_exit_1(self, cli, project_root):
        _write_promote_handoff(project_root)
        proc = cli("knowledge", "promote", PROMOTE_HANDOFF, "--apply")
        assert proc.returncode == 1
        assert "Traceback" not in err_text(proc)
        assert "pass --session or --as-user" in err_text(proc)
        assert out_json(cli("knowledge", "list", "--json"))["records"] == []

    def test_apply_as_user_writes_user_authored_drafts(self, cli, project_root):
        _write_promote_handoff(project_root)
        data = out_json(
            cli("knowledge", "promote", PROMOTE_HANDOFF, "--apply", "--as-user", "--json")
        )
        assert data["written"] == 2
        records = out_json(cli("knowledge", "list", "--json"))["records"]
        assert len(records) == 2
        assert all(record["status"] == "proposed" for record in records)
        assert all(record["author"]["kind"] == "user" for record in records)

    def test_apply_as_user_conflicts_with_session(self, cli, project_root):
        _write_promote_handoff(project_root)
        out_json(cli("session", "start", "--agent", "test", "--id", "s5", "--json"))
        proc = cli(
            "knowledge", "promote", PROMOTE_HANDOFF, "--apply",
            "--as-user", "--session", "s5",
        )
        assert proc.returncode == 2
        assert "cannot be combined" in err_text(proc)

    def test_init_template_round_trip_preserves_category_and_files(
        self, tmp_path, run_cli, cli_env, monkeypatch
    ):
        monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
        root = tmp_path / "fresh-repo"
        env = {**cli_env, "MOLDARIUM_AUTO_REGISTER": "off"}
        init = subprocess.run(
            [sys.executable, "-m", "agent_sync.moldarium", "init", "--root", str(root)],
            cwd=str(tmp_path), env=env, capture_output=True, timeout=120,
        )
        assert init.returncode == 0, init.stderr.decode("utf-8", "replace")
        template = (root / "Docs" / "Tasks" / "TEMPLATE.md").read_text(encoding="utf-8")
        assert "## Knowledge to record" in template
        handoff_text = (
            template
            .replace("<one durable statement>", "The decoder rejects unknown fields.")
            .replace("<optional-record.id>", "arch.decoder")
            .replace("<comma-separated project-relative paths>", "src/decoder.py")
        )
        handoff = root / "Docs" / "Handoffs" / "TASK-XXX-short-title.md"
        handoff.parent.mkdir(parents=True, exist_ok=True)
        handoff.write_text(handoff_text, encoding="utf-8")
        proc = run_cli(
            ["knowledge", "promote", "Docs/Handoffs/TASK-XXX-short-title.md",
             "--apply", "--as-user", "--json"],
            root, env={"MOLDARIUM_AUTO_REGISTER": "off"},
        )
        data = out_json(proc)
        assert data["written"] == 1
        candidate, = data["candidates"]
        assert candidate["id"] == "arch.decoder"
        assert candidate["category"] == "decision"
        assert candidate["files"] == ["src/decoder.py"]
        stored = out_json(run_cli(["knowledge", "list", "--json"], root))["records"]
        assert stored[0]["id"] == "arch.decoder"
        assert stored[0]["category"] == "decision"
        assert stored[0]["files"] == ["src/decoder.py"]

    def test_max_must_be_positive_exit_2(self, cli, project_root):
        _write_promote_handoff(project_root)
        proc = cli("knowledge", "promote", PROMOTE_HANDOFF, "--max", "0")
        assert proc.returncode == 2

    def test_not_initialized_exit_3(self, tmp_path, run_cli):
        (tmp_path / ".git").mkdir()
        proc = run_cli(["knowledge", "promote", "handoff.md"], tmp_path)
        assert proc.returncode == 3, err_text(proc)

    def test_guide_documents_promote(self, cli):
        proc = cli("guide")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "agent-sync knowledge promote" in text
        assert "--apply" in text and "Knowledge to record" in text


class TestProgressCommand:
    """TASK-052: agent-sync progress MESSAGE [--phase P] [--session ID]
    [--project DIR] [--json] — a milestone, never a completion report."""

    ENV = {
        "AGENT_SYNC_DELEGATION": "0123456789ab",
        "AGENT_SYNC_TASK": "Docs/Tasks/T.md",
    }

    def test_progress_json(self, cli):
        event = out_json(cli(
            "progress", "halfway", "--phase", "testing", "--json", env=self.ENV
        ))
        assert event["type"] == "message_sent"
        assert event["priority"] == "low"
        assert event["summary"] == "halfway"
        assert event["references"] == [
            "Docs/Tasks/T.md", "delegation:0123456789ab",
            "kind:progress", "phase:testing",
        ]

    def test_progress_human_output(self, cli):
        proc = cli("progress", "milestone", env=self.ENV)
        assert proc.returncode == 0, proc.stderr
        assert b"progress recorded as event" in proc.stdout

    def test_progress_unicode(self, cli):
        event = out_json(cli("progress", UNICODE_SUMMARY, "--json", env=self.ENV))
        assert event["summary"] == UNICODE_SUMMARY

    def test_progress_without_delegation_exit_1(self, cli):
        # Explicitly blank: the outer environment may itself be delegated.
        env = {"AGENT_SYNC_DELEGATION": "", "AGENT_SYNC_TASK": ""}
        proc = cli("progress", "x", env=env)
        assert proc.returncode == 1
        assert b"delegate" in proc.stderr

    def test_progress_blank_message_exit_1(self, cli):
        proc = cli("progress", "   ", env=self.ENV)
        assert proc.returncode == 1
        assert b"message" in proc.stderr

    def test_progress_overlong_message_exit_1(self, cli):
        proc = cli("progress", "x" * 501, env=self.ENV)
        assert proc.returncode == 1
        assert b"500" in proc.stderr

    def test_progress_invalid_phase_exit_2(self, cli):
        proc = cli("progress", "x", "--phase", "done", env=self.ENV)
        assert proc.returncode == 2

    def test_progress_does_not_end_the_task(self, cli):
        assert cli("progress", "m", env=self.ENV).returncode == 0
        proc = cli("wait", "0123456789ab", "--timeout", "0.01")
        assert proc.returncode == 1 and b"No report yet" in proc.stdout

    def test_progress_project_flag(self, cli, project_root, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        event = out_json(cli(
            "progress", "m", "--project", str(project_root), "--json",
            env=self.ENV, cwd=elsewhere,
        ))
        assert event["references"][0] == "Docs/Tasks/T.md"

    def test_progress_session_flag(self, cli):
        assert cli("session", "start", "--agent", "a", "--id", "p1").returncode == 0
        event = out_json(cli(
            "progress", "m", "--session", "p1", "--json", env=self.ENV
        ))
        assert event["author"]["session_id"] == "p1"

    def test_guide_documents_progress(self, cli):
        proc = cli("guide")
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        assert "agent-sync progress" in text
        assert "kind:progress" in text
