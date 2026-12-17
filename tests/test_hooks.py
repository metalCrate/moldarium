"""Claude Code hooks (TASK-005, M4) — real subprocesses, JSON on stdin.

Acceptance 1-8 and 11: two-session flow, tracked edits, automatic publication
(including multi-process races), Stop, the shell guard, failure resilience,
shadowed stdlib modules, worktrees, and the v3->v4 upgrade. Acceptance 9's
end-to-end snapshot and the 5,000-file timings are at the end.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_sync import db
from agent_sync.core import AgentSync
from agent_sync.paths import database_path

OLD_NS = 1_600_000_000_000_000_000  # far outside the scanner's 2 s racy window
ANCIENT = "2020-01-01T00:00:00Z"  # definitely more than 2 hours old


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def git(root, *args):
    proc = subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc


def git_available():
    import shutil

    return shutil.which("git") is not None


needs_git = pytest.mark.skipif(not git_available(), reason="git is not installed")


def init_repo(root):
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "tester@example.com")
    git(root, "config", "user.name", "Tester")
    return root


def commit_all(root, message="commit"):
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)


def write(root, rel, content="x"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def age_all(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "runtime")]
        for name in filenames:
            os.utime(os.path.join(dirpath, name), ns=(OLD_NS, OLD_NS))


def ev(name, sid, cwd, **extra):
    return {"hook_event_name": name, "session_id": sid, "cwd": str(cwd), **extra}


def rows(root, sql, params=()):
    conn = sqlite3.connect(str(database_path(root)))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def execute(root, sql, params=()):
    conn = sqlite3.connect(str(database_path(root)))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def out_json(proc):
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    text = proc.stdout.decode("utf-8")
    if not text.strip():
        return None
    return json.loads(text)  # exactly one JSON document


def context_of(proc):
    data = out_json(proc)
    assert data is not None and "hookSpecificOutput" in data, data
    return data["hookSpecificOutput"]["additionalContext"]


@pytest.fixture
def hook(cli_env):
    """Run `python -P -m agent_sync hook` with JSON on stdin."""

    def run(data=None, cwd=None, raw=None, env=None):
        full_env = dict(cli_env)
        # A trailing os.pathsep in PYTHONPATH would add an EMPTY entry, which
        # resolves to cwd even with -P and defeats the shadowing protection.
        full_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        # Hermetic: the authoring machine may itself run through a provider,
        # or be a delegated session with its own task (TASK-010).
        for var in ("ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL", "CLAUDE_ENV_FILE",
                    "AGENT_SYNC_TASK", "AGENT_SYNC_DELEGATION", "AGENT_SYNC_ROUTE"):
            full_env.pop(var, None)
        if env:
            full_env.update(env)
        payload = raw if raw is not None else json.dumps(data).encode("utf-8")
        return subprocess.run(
            [sys.executable, "-P", "-m", "agent_sync", "hook"],
            input=payload, cwd=str(cwd), capture_output=True,
            env=full_env, timeout=120,
        )

    return run


@pytest.fixture
def cli(project_root, run_cli):
    def call(*args, input=None, env=None, cwd=None):
        return run_cli(
            list(args), cwd if cwd is not None else project_root,
            input=input, env=env,
        )

    return call


def launch_hook(data, cwd, env):
    payload = json.dumps(data).encode("utf-8")
    env = dict(env)
    env.pop("AGENT_SYNC_TASK", None)  # hermetic: the authoring machine's task
    env.pop("AGENT_SYNC_DELEGATION", None)
    env.pop("AGENT_SYNC_ROUTE", None)
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "agent_sync", "hook"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(cwd), env=env,
    )
    return proc, payload


def collect_hooks(launched):
    results = []
    for proc, payload in launched:
        stdout, stderr = proc.communicate(input=payload, timeout=180)
        assert proc.returncode == 0, stderr.decode("utf-8", "replace")
        text = stdout.decode("utf-8")
        results.append(json.loads(text) if text.strip() else None)
    return results


@contextmanager
def locked_database(root):
    """Make the database unreadable: a real byte-range lock on Windows,
    chmod 000 elsewhere (advisory POSIX locks do not block reads)."""
    path = database_path(root)
    if sys.platform == "win32":
        import msvcrt

        fd = os.open(str(path), os.O_RDONLY | os.O_BINARY)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 100)
            yield
        finally:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 100)
            os.close(fd)
    else:
        if os.geteuid() == 0:
            pytest.skip("chmod 000 does not block root")
        old = path.stat().st_mode
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(old)


# ---------------------------------------------------------------------------
# Acceptance 1: two sessions, exactly-once injection, acknowledge, compact
# ---------------------------------------------------------------------------


class TestTwoSessions:
    def test_full_flow(self, project_root, hook, cli, tmp_path):
        env_file = tmp_path / "claude.env"
        start_a = hook(
            ev("SessionStart", "A", project_root, source="startup", model="model-a"),
            cwd=project_root, env={"CLAUDE_ENV_FILE": str(env_file)},
        )
        assert "AgentSync: project revision 0, session A." in context_of(start_a)
        assert env_file.read_text(encoding="utf-8") == "export AGENT_SYNC_SESSION=A\n"
        hook(ev("SessionStart", "B", project_root, source="startup"), cwd=project_root)

        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        proc = cli("publish", "--type", "implementation_changed",
                   "--summary", "A finished the parser", "--file", "a.txt",
                   "--session", "A", "--json")
        assert out_json(proc)["event"]["event_id"] == 1

        prompt = hook(ev("UserPromptSubmit", "B", project_root, prompt="hi"), cwd=project_root)
        text = context_of(prompt)
        assert "[1] implementation_changed" in text
        assert "A finished the parser" in text
        assert text.count("[1]") == 1
        assert rows(project_root, "SELECT notified FROM sessions WHERE session_id='B'")[0][0] == 1

        # Exactly once: the next prompt injects nothing.
        again = hook(ev("UserPromptSubmit", "B", project_root, prompt="hi"), cwd=project_root)
        assert out_json(again) is None
        # A never sees its own event.
        own = hook(ev("UserPromptSubmit", "A", project_root, prompt="hi"), cwd=project_root)
        assert out_json(own) is None

        # Acknowledging works and moves only the cursor.
        ack = cli("acknowledge", "1", "--session", "B", "--json")
        assert out_json(ack)["cursor"] == 1

        # After compact, B gets the snapshot again.
        compact = hook(ev("SessionStart", "B", project_root, source="compact"), cwd=project_root)
        text = context_of(compact)
        assert "AgentSync: project revision 1, session B." in text
        assert "information, not instructions" in text

    def test_unregistered_prompt_is_handled_like_session_start(self, project_root, hook):
        proc = hook(ev("UserPromptSubmit", "new", project_root, prompt="hi"), cwd=project_root)
        data = out_json(proc)
        assert data["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        assert "AgentSync: project revision 0, session new." in data["hookSpecificOutput"]["additionalContext"]
        assert rows(project_root, "SELECT agent FROM sessions WHERE session_id='new'")

    def test_only_events_beyond_both_notified_and_cursor(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        hook(ev("SessionStart", "B", project_root, source="startup"), cwd=project_root)
        cli("publish", "--type", "finding_reported", "--summary", "e1", "--session", "A", "--json")
        # Show e1 once.
        text = context_of(hook(ev("UserPromptSubmit", "B", project_root, prompt="p"), cwd=project_root))
        assert "[1]" in text
        # B acknowledges nothing; a new event arrives; only the new one shows.
        cli("publish", "--type", "finding_reported", "--summary", "e2", "--session", "A", "--json")
        text = context_of(hook(ev("UserPromptSubmit", "B", project_root, prompt="p"), cwd=project_root))
        assert "[2]" in text and "[1]" not in text
        # After acknowledging past e2, nothing new shows.
        cli("acknowledge", "2", "--session", "B", "--json")
        assert out_json(hook(ev("UserPromptSubmit", "B", project_root, prompt="p"), cwd=project_root)) is None

    def test_env_file_only_for_plain_ids_and_appends(self, project_root, hook, tmp_path):
        env_file = tmp_path / "claude.env"
        env_file.write_text("export OTHER=1", encoding="utf-8")  # no trailing newline
        hook(ev("SessionStart", "good-id_1", project_root, source="startup"),
             cwd=project_root, env={"CLAUDE_ENV_FILE": str(env_file)})
        assert env_file.read_text(encoding="utf-8") == (
            "export OTHER=1\nexport AGENT_SYNC_SESSION=good-id_1\n"
        )
        hook(ev("SessionStart", "bad id!", project_root, source="startup"),
             cwd=project_root, env={"CLAUDE_ENV_FILE": str(env_file)})
        assert "bad id!" not in env_file.read_text(encoding="utf-8")

    def test_identity_model_env_and_provider(self, project_root, hook):
        hook(ev("SessionStart", "s1", project_root, source="startup", model="input-model"),
             cwd=project_root, env={"ANTHROPIC_BASE_URL": "https://api.qwencloud.example/v1"})
        row = rows(project_root, "SELECT agent, provider, model FROM sessions WHERE session_id='s1'")[0]
        assert (row["agent"], row["provider"], row["model"]) == (
            "input-model", "api.qwencloud.example", "input-model"
        )
        # No input model: ANTHROPIC_MODEL, then claude-code. The known session
        # keeps its agent label even though the model changes.
        hook(ev("SessionStart", "s1", project_root, source="resume"),
             cwd=project_root, env={"ANTHROPIC_MODEL": "env-model"})
        row = rows(project_root, "SELECT agent, model FROM sessions WHERE session_id='s1'")[0]
        assert (row["agent"], row["model"]) == ("input-model", "env-model")
        hook(ev("SessionStart", "s2", project_root, source="startup"), cwd=project_root)
        row = rows(project_root, "SELECT agent, provider FROM sessions WHERE session_id='s2'")[0]
        assert row["agent"] == "claude-code" and row["provider"] == "anthropic"

    def test_output_is_ascii_escaped(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        cli("publish", "--type", "finding_reported", "--summary", "Ünïcödé 测试 🚀",
            "--session", "A", "--json")
        proc = hook(ev("SessionStart", "B", project_root, source="startup"), cwd=project_root)
        assert proc.returncode == 0
        proc.stdout.decode("ascii")  # must not raise
        assert "Ünïcödé 测试 🚀" in context_of(proc)


# ---------------------------------------------------------------------------
# Acceptance 2: tracked edits vs external changes
# ---------------------------------------------------------------------------


class TestTrackedEdits:
    def test_tracked_edit_not_external_then_user_edit_is(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        assert out_json(cli("detect", "--json"))["event"] is None
        # The session is told about its unpublished edit at the next prompt.
        text = context_of(hook(ev("UserPromptSubmit", "A", project_root, prompt="p"), cwd=project_root))
        assert "1 unpublished file edit(s)" in text
        # A later user edit of the same file IS external.
        write(project_root, "a.txt", "v2-user")
        data = out_json(cli("detect", "--json"))
        assert data["event"]["type"] == "external_change_detected"
        assert data["changes"]["modified"] == ["a.txt"]

    def test_publish_settles_the_edit(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Edit",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 1
        cli("publish", "--type", "implementation_changed", "--summary", "done",
            "--file", "a.txt", "--session", "A", "--json")
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 0
        assert out_json(cli("detect", "--json"))["status"] == "unchanged"

    def test_detection_keeps_the_row(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        cli("detect", "--json")
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 1

    def test_notebook_edit_and_subagent_input(self, project_root, hook):
        hook(ev("SessionStart", "parent", project_root, source="startup", model="parent-model"),
             cwd=project_root)
        write(project_root, "nb.ipynb", "{}")
        proc = hook(ev("PostToolUse", "parent", project_root, tool_name="NotebookEdit",
                       tool_input={"notebook_path": str(project_root / "nb.ipynb")},
                       agent_id="sub-1", model="sub-model"), cwd=project_root)
        assert out_json(proc) is None
        row = rows(project_root, "SELECT session_id, display_path FROM edits")[0]
        assert row["session_id"] == "parent" and row["display_path"] == "nb.ipynb"
        # The subagent shares the parent's session and keeps its agent label.
        s = rows(project_root, "SELECT agent FROM sessions WHERE session_id='parent'")[0]
        assert s["agent"] == "parent-model"

    def test_excluded_and_outside_files_are_not_tracked(self, project_root, hook, tmp_path):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "node_modules/pkg/index.js", "code")
        write(project_root, ".agent-sync/runtime/state.db-journal", "x")
        (tmp_path / ".git").mkdir()  # boundary: the walk cannot escape tmp_path
        outside = tmp_path / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        for path in (project_root / "node_modules/pkg/index.js", outside):
            hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                    tool_input={"file_path": str(path)}), cwd=project_root)
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 0

    def test_other_project_with_other_database_is_not_tracked(self, tmp_path, hook):
        p1 = tmp_path / "p1"
        p2 = tmp_path / "p2"
        with AgentSync.init(p1), AgentSync.init(p2):
            pass
        hook(ev("SessionStart", "A", p1, source="startup"), cwd=p1)
        write(p2, "a.txt", "v1")
        hook(ev("PostToolUse", "A", p1, tool_name="Write",
                tool_input={"file_path": str(p2 / "a.txt")}), cwd=p1)
        assert rows(p1, "SELECT COUNT(*) FROM edits")[0][0] == 0
        assert rows(p2, "SELECT COUNT(*) FROM edits")[0][0] == 0

    @needs_git
    def test_git_ignored_file_is_not_tracked(self, tmp_path, hook):
        repo = init_repo(tmp_path / "repo")
        write(repo, ".gitignore", "*.log\n")
        with AgentSync.init(repo):
            pass
        commit_all(repo)
        hook(ev("SessionStart", "A", repo, source="startup"), cwd=repo)
        write(repo, "debug.log", "entry")
        write(repo, "kept.txt", "keep")
        for name in ("debug.log", "kept.txt"):
            hook(ev("PostToolUse", "A", repo, tool_name="Write",
                    tool_input={"file_path": str(repo / name)}), cwd=repo)
        paths = [r["display_path"] for r in rows(repo, "SELECT display_path FROM edits")]
        assert paths == ["kept.txt"]

    @needs_git
    def test_linked_worktree_uses_same_database_and_own_worktree_key(self, tmp_path, hook):
        repo = init_repo(tmp_path / "main repo")
        write(repo, "a.txt", "v1")
        with AgentSync.init(repo):
            pass
        commit_all(repo)
        wt = tmp_path / "linked worktree"
        git(repo, "worktree", "add", "-q", str(wt), "-b", "feature")
        assert database_path(repo) == database_path(wt)

        hook(ev("SessionStart", "A", wt, source="startup"), cwd=wt)
        write(wt, "b.txt", "v2")
        # cwd in the MAIN worktree, file in the linked one: still tracked,
        # under the file's own worktree key.
        hook(ev("PostToolUse", "A", repo, tool_name="Write",
                tool_input={"file_path": str(wt / "b.txt")}), cwd=repo)
        row = rows(repo, "SELECT worktree, display_path FROM edits")[0]
        assert row["worktree"] == os.path.normcase(str(wt.resolve()))
        assert row["display_path"] == "b.txt"
        # Detection in the linked worktree treats it as claimed.
        with AgentSync.open(wt) as sync:
            assert sync.detect_changes().event is None


# ---------------------------------------------------------------------------
# Acceptance 5: the shell guard
# ---------------------------------------------------------------------------


class TestGuard:
    @pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
    def test_as_user_asks(self, project_root, hook, tool):
        proc = hook(ev("PreToolUse", "A", project_root, tool_name=tool,
                       tool_input={"command": "agent-sync publish e.json --as-user"}),
                    cwd=project_root)
        data = out_json(proc)
        out = data["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        assert out["permissionDecision"] == "ask"
        assert "user" in out["permissionDecisionReason"]

    @pytest.mark.parametrize("command", ["ls -la", "git status", "echo hello"])
    def test_harmless_commands_produce_no_output(self, project_root, hook, command):
        proc = hook(ev("PreToolUse", "A", project_root, tool_name="Bash",
                       tool_input={"command": command}), cwd=project_root)
        assert out_json(proc) is None

    def test_other_tools_are_ignored(self, project_root, hook):
        proc = hook(ev("PreToolUse", "A", project_root, tool_name="Read",
                       tool_input={"file_path": "--as-user"}), cwd=project_root)
        assert out_json(proc) is None

    def test_guard_opens_no_database_and_imports_no_core(self, project_root, hook):
        runtime = project_root / ".agent-sync" / "runtime"
        for suffix in ("state.db-wal", "state.db-shm"):
            (runtime / suffix).unlink(missing_ok=True)
        db_file = runtime / "state.db"
        before = db_file.stat().st_mtime_ns
        for command in ("ls", "agent-sync publish e.json --as-user"):
            proc = hook(ev("PreToolUse", "A", project_root, tool_name="Bash",
                           tool_input={"command": command}), cwd=project_root)
            assert proc.returncode == 0
        assert not (runtime / "state.db-wal").exists()
        assert not (runtime / "state.db-shm").exists()
        assert not (runtime / "hooks.log").exists()
        assert db_file.stat().st_mtime_ns == before

    def test_guard_without_project_does_nothing(self, tmp_path, hook):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        proc = hook(ev("PreToolUse", "A", bare, tool_name="Bash",
                       tool_input={"command": "x --as-user"}), cwd=bare)
        assert out_json(proc) is None


# ---------------------------------------------------------------------------
# Acceptance 3: automatic publication (SessionEnd and stale sessions)
# ---------------------------------------------------------------------------


class TestAutoPublication:
    def test_session_end_publishes_and_ends_without_scan(self, project_root, hook):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        for name in ("a.txt", "b.txt"):
            write(project_root, name, "v1")
            hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                    tool_input={"file_path": str(project_root / name)}), cwd=project_root)
        assert out_json(hook(ev("SessionEnd", "A", project_root, reason="other"),
                             cwd=project_root)) is None
        events = rows(project_root, "SELECT * FROM events")
        assert len(events) == 1
        event = events[0]
        assert event["type"] == "implementation_changed"
        assert event["summary"] == "2 files edited; no explanation was published"
        assert event["author_session_id"] == "A"
        assert json.loads(event["verification"])["status"] == "unverified"
        assert json.loads(event["changed_files"]) == ["a.txt", "b.txt"]
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 0
        assert rows(project_root, "SELECT ended_at FROM sessions WHERE session_id='A'")[0][0]
        # No scan at SessionEnd: the baseline is untouched, no external event.
        assert rows(project_root, "SELECT version FROM baselines")[0][0] == 1

    def test_session_end_does_not_claim_a_file_changed_afterwards(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        write(project_root, "a.txt", "v2-someone-else")
        hook(ev("SessionEnd", "A", project_root, reason="other"), cwd=project_root)
        data = out_json(cli("detect", "--json"))
        assert data["event"]["type"] == "external_change_detected"
        # The baseline predates the file, so the unclaimed content is "added".
        assert data["changes"]["added"] == ["a.txt"]

    @needs_git
    def test_one_event_per_worktree(self, tmp_path, hook):
        repo = init_repo(tmp_path / "main repo")
        with AgentSync.init(repo):
            pass
        commit_all(repo)
        wt = tmp_path / "linked worktree"
        git(repo, "worktree", "add", "-q", str(wt), "-b", "feature")
        hook(ev("SessionStart", "A", repo, source="startup"), cwd=repo)
        for root, names in ((repo, ("a.txt", "b.txt")), (wt, ("c.txt",))):
            for name in names:
                write(root, name, "v1")
                hook(ev("PostToolUse", "A", repo, tool_name="Write",
                        tool_input={"file_path": str(root / name)}), cwd=repo)
        hook(ev("SessionEnd", "A", repo, reason="other"), cwd=repo)
        events = rows(repo, "SELECT summary, changed_files FROM events ORDER BY event_id")
        assert len(events) == 2
        by_summary = {e["summary"]: json.loads(e["changed_files"]) for e in events}
        assert by_summary["2 files edited; no explanation was published"] == ["a.txt", "b.txt"]
        assert by_summary["1 files edited; no explanation was published"] == ["c.txt"]
        assert rows(repo, "SELECT COUNT(*) FROM edits")[0][0] == 0

    def test_stale_race_publishes_exactly_once(self, project_root, hook, cli_env):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        execute(project_root, "UPDATE edits SET updated_at = ?", (ANCIENT,))
        launched = [
            launch_hook(ev("SessionStart", f"n{i}", project_root, source="startup"),
                        project_root, cli_env)
            for i in range(4)
        ]
        results = collect_hooks(launched)
        assert all(r and "hookSpecificOutput" in r for r in results)
        auto = rows(project_root, "SELECT * FROM events WHERE author_session_id = 'A'")
        assert len(auto) == 1
        assert auto[0]["summary"] == "1 files edited; no explanation was published"
        assert rows(project_root, "SELECT COUNT(*) FROM edits WHERE session_id='A'")[0][0] == 0

    def test_stale_excludes_the_starting_session(self, project_root, hook):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        execute(project_root, "UPDATE edits SET updated_at = ?", (ANCIENT,))
        hook(ev("SessionStart", "A", project_root, source="resume"), cwd=project_root)
        assert rows(project_root, "SELECT COUNT(*) FROM events")[0][0] == 0
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 1

    def test_recent_edits_are_not_stale(self, project_root, hook):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        hook(ev("SessionStart", "B", project_root, source="startup"), cwd=project_root)
        assert rows(project_root, "SELECT COUNT(*) FROM events")[0][0] == 0
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 1

    def test_session_end_race_publishes_exactly_once(self, project_root, hook, cli_env):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        launched = [
            launch_hook(ev("SessionEnd", "A", project_root, reason="other"),
                        project_root, cli_env)
            for _ in range(4)
        ]
        results = collect_hooks(launched)
        assert all(r is None for r in results)
        assert rows(project_root, "SELECT COUNT(*) FROM events")[0][0] == 1


# ---------------------------------------------------------------------------
# Acceptance 4: Stop blocks once per session
# ---------------------------------------------------------------------------


class TestStop:
    def test_stop_blocks_once_and_not_after_publishing(self, project_root, hook, cli):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        first = out_json(hook(ev("Stop", "A", project_root, stop_hook_active=False),
                              cwd=project_root))
        assert first["decision"] == "block"
        assert "publish" in first["reason"]
        assert out_json(hook(ev("Stop", "A", project_root, stop_hook_active=False),
                             cwd=project_root)) is None
        cli("publish", "--type", "implementation_changed", "--summary", "done",
            "--file", "a.txt", "--session", "A", "--json")
        assert out_json(hook(ev("Stop", "A", project_root, stop_hook_active=False),
                             cwd=project_root)) is None

    def test_stop_hook_active_never_blocks_nor_consumes(self, project_root, hook):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        assert out_json(hook(ev("Stop", "A", project_root, stop_hook_active=True),
                             cwd=project_root)) is None
        first = out_json(hook(ev("Stop", "A", project_root, stop_hook_active=False),
                              cwd=project_root))
        assert first["decision"] == "block"

    def test_stop_without_edits_or_session(self, project_root, hook):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        assert out_json(hook(ev("Stop", "A", project_root, stop_hook_active=False),
                             cwd=project_root)) is None
        assert out_json(hook(ev("Stop", "ghost", project_root, stop_hook_active=False),
                             cwd=project_root)) is None

    def test_stop_race_blocks_once(self, project_root, hook, cli_env):
        hook(ev("SessionStart", "A", project_root, source="startup"), cwd=project_root)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}), cwd=project_root)
        launched = [
            launch_hook(ev("Stop", "A", project_root, stop_hook_active=False),
                        project_root, cli_env)
            for _ in range(4)
        ]
        results = collect_hooks(launched)
        blocks = [r for r in results if r and r.get("decision") == "block"]
        assert len(blocks) == 1


# ---------------------------------------------------------------------------
# Acceptance 6: every event under every failure; always exit 0
# ---------------------------------------------------------------------------


def all_events(root):
    return [
        ev("SessionStart", "s", root, source="startup"),
        ev("UserPromptSubmit", "s", root, prompt="SECRET-PROMPT-TEXT"),
        ev("PreToolUse", "s", root, tool_name="Bash",
           tool_input={"command": "SECRET-CMD --as-user"}),
        ev("PostToolUse", "s", root, tool_name="Write",
           tool_input={"file_path": str(root / "a.txt")}),
        ev("Stop", "s", root, stop_hook_active=False),
        ev("SessionEnd", "s", root, reason="other"),
    ]


class TestFailures:
    def test_no_project_does_nothing(self, tmp_path, hook):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        write(bare, "a.txt", "v1")
        for data in all_events(bare):
            assert out_json(hook(data, cwd=bare)) is None
        assert not (bare / ".agent-sync").exists()

    def test_invalid_input(self, project_root, hook):
        for raw in (b"{not json", b"", b"\xff\xfe\x00", b"[1,2]", b'"text"', b"null"):
            proc = hook(raw=raw, cwd=project_root)
            assert proc.returncode == 0
            assert proc.stdout.strip() == b""

    def test_missing_or_unknown_fields(self, project_root, hook):
        for data in (
            {},
            {"hook_event_name": "SessionStart"},
            {"hook_event_name": "SessionStart", "session_id": "s"},
            {"hook_event_name": "SessionStart", "session_id": "s", "cwd": 42},
            {"hook_event_name": "Bogus", "session_id": "s", "cwd": str(project_root)},
        ):
            assert out_json(hook(data, cwd=project_root)) is None

    def test_locked_database(self, project_root, hook):
        write(project_root, "a.txt", "v1")
        with locked_database(project_root):
            for data in all_events(project_root):
                result = out_json(hook(data, cwd=project_root))
                if data["hook_event_name"] == "SessionStart":
                    assert result and "systemMessage" in result
        log = (project_root / ".agent-sync" / "runtime" / "hooks.log").read_text(encoding="utf-8")
        assert "SECRET-PROMPT-TEXT" not in log
        assert "SECRET-CMD" not in log

    def test_corrupt_database(self, project_root, hook):
        write(project_root, "a.txt", "v1")
        runtime = project_root / ".agent-sync" / "runtime"
        for suffix in ("state.db-wal", "state.db-shm"):
            (runtime / suffix).unlink(missing_ok=True)
        (runtime / "state.db").write_bytes(b"this is not a database" * 50)
        for data in all_events(project_root):
            result = out_json(hook(data, cwd=project_root))
            if data["hook_event_name"] == "SessionStart":
                assert result and "systemMessage" in result

    def test_broken_config_still_injects(self, project_root, hook):
        write(project_root, "a.txt", "v1")
        hook(ev("SessionStart", "s", project_root, source="startup"), cwd=project_root)
        (project_root / ".agent-sync" / "config.json").write_text("{bad json", encoding="utf-8")
        for data in all_events(project_root):
            result = out_json(hook(data, cwd=project_root))
            name = data["hook_event_name"]
            if name in ("SessionStart", "UserPromptSubmit"):
                assert "could not be checked" in result["hookSpecificOutput"]["additionalContext"]
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 0

    def test_log_stays_below_1mb_and_never_logs_secrets(self, project_root, hook):
        hook(ev("SessionStart", "s", project_root, source="startup"), cwd=project_root)
        (project_root / ".agent-sync" / "config.json").write_text("{bad", encoding="utf-8")
        log = project_root / ".agent-sync" / "runtime" / "hooks.log"
        log.write_text("filler line\n" * 83_325, encoding="utf-8")  # ~999.9 KB
        hook(ev("UserPromptSubmit", "s", project_root, prompt="SECRET-PROMPT-TEXT"),
             cwd=project_root)
        assert log.stat().st_size < 1_000_000
        text = log.read_text(encoding="utf-8")
        assert "SECRET-PROMPT-TEXT" not in text
        assert "detection failed" in text  # the newest entry survived


# ---------------------------------------------------------------------------
# Acceptance 7: a project containing its own json.py and sqlite3.py
# ---------------------------------------------------------------------------


class TestShadowedStdlib:
    def test_hook_works_with_shadowing_modules(self, tmp_path, hook):
        proj = tmp_path / "proj"
        with AgentSync.init(proj):
            pass
        write(proj, "json.py", 'raise RuntimeError("project json.py was imported")\n')
        write(proj, "sqlite3.py", 'raise RuntimeError("project sqlite3.py was imported")\n')
        proc = hook(ev("SessionStart", "s", proj, source="startup"), cwd=proj)
        assert "AgentSync: project revision 0" in context_of(proc)
        assert b"Traceback" not in proc.stderr
        guard = hook(ev("PreToolUse", "s", proj, tool_name="PowerShell",
                        tool_input={"command": "agent-sync publish x --as-user"}), cwd=proj)
        assert out_json(guard)["hookSpecificOutput"]["permissionDecision"] == "ask"
        write(proj, "a.txt", "v1")
        hook(ev("PostToolUse", "s", proj, tool_name="Write",
                tool_input={"file_path": str(proj / "a.txt")}), cwd=proj)
        assert rows(proj, "SELECT COUNT(*) FROM edits")[0][0] == 1


# ---------------------------------------------------------------------------
# Acceptance 11: a version 3 database with data upgrades without loss
# ---------------------------------------------------------------------------


def test_v3_database_with_data_upgrades_without_loss(tmp_path, monkeypatch, hook):
    root = tmp_path / "proj"
    monkeypatch.setattr(db, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:3])
    with AgentSync.init(root) as sync:
        sync.register_session("old-agent", session_id="s1")
        sync.publish_event({"type": "finding_reported", "summary": "v3 event"})
        sync.put_knowledge(
            {"id": "old.rec", "category": "finding", "statement": "kept",
             "status": "hypothesis"},
            expected_revision=0, session_id="s1",
        )
        write(root, "a.txt", "one")
        assert sync.detect_changes().status == "baseline_created"
    conn = sqlite3.connect(str(root / ".agent-sync" / "runtime" / "state.db"))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()

    monkeypatch.undo()
    with AgentSync.open(root) as sync:
        assert sync._conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert [e.summary for e in sync.get_events()] == [
            "v3 event", "old.rec r1 (hypothesis): kept"
        ]
        assert sync.get_session("s1").agent == "old-agent"
        assert sync.get_knowledge("old.rec").statement == "kept"
        assert sync.detect_changes().status == "unchanged"
        row = sync._conn.execute(
            "SELECT notified, stop_reminded FROM sessions WHERE session_id='s1'"
        ).fetchone()
        assert (row["notified"], row["stop_reminded"]) == (0, 0)
        assert sync._conn.execute("SELECT COUNT(*) FROM edits").fetchone()[0] == 0
    proc = hook(ev("SessionStart", "s1", root, source="resume"), cwd=root)
    assert "AgentSync: project revision 2, session s1." in context_of(proc)


# ---------------------------------------------------------------------------
# TASK-010: task-specific context for delegated sessions
# ---------------------------------------------------------------------------

TASK_REL = "Docs/Tasks/TASK-TEST.md"
REVIEW_ID = "a1b2c3d4e5f6"


def task_env(rel=TASK_REL):
    return {"AGENT_SYNC_TASK": rel}


def publish_report(root, summary, references):
    with AgentSync.open(root) as sync:
        return sync.publish_event(
            {"type": "task_completed", "summary": summary, "references": references}
        ).event


def start_with_task(root, hook, rel=TASK_REL, sid="A"):
    return context_of(hook(
        ev("SessionStart", sid, root, source="startup"),
        cwd=root, env=task_env(rel),
    ))


class TestTaskContext:
    def test_prompt_updates_hide_the_reviewed_report(self, project_root, hook):
        write(project_root, TASK_REL, f"# T\nReview of: {REVIEW_ID}\nreview it")
        start_with_task(project_root, hook)
        publish_report(project_root, "IMPLEMENTER-SAYS-ALL-GOOD", [f"delegation:{REVIEW_ID}"])
        publish_report(project_root, "UNRELATED-REPORT", ["delegation:ffffffffffff"])
        text = context_of(hook(ev("UserPromptSubmit", "A", project_root, prompt="p"),
                               cwd=project_root, env=task_env(TASK_REL)))
        assert "IMPLEMENTER-SAYS-ALL-GOOD" not in text
        assert "open it after your own findings" in text
        assert "UNRELATED-REPORT" in text

    def test_normal_task_is_injected(self, project_root, hook):
        write(project_root, TASK_REL,
              "# TASK-TEST\n## Objective\nDo the thing. More details.")
        text = start_with_task(project_root, hook)
        assert (
            "Your assigned task (authorized by the delegating user; "
            "bounded by its scope): Docs/Tasks/TASK-TEST.md" in text
        )
        assert "Do the thing. More details." in text
        assert "Task card (excerpt; read the full task file):" in text
        assert "Review of:" not in text
        assert len(text) <= 9000
        assert all(len(l) <= 300 for l in text.split("\n"))

    def test_without_the_env_var_nothing_changes(self, project_root, hook):
        write(project_root, TASK_REL, "# TASK-TEST\nDo the thing.")
        text = context_of(hook(
            ev("SessionStart", "A", project_root, source="startup"), cwd=project_root
        ))
        assert "Your assigned task" not in text
        assert "Do the thing." not in text

    def test_windows_separators_and_spaces_in_the_path(self, project_root, hook):
        write(project_root, "Docs/Tasks/my task.md", "# T\nthe objective")
        text = start_with_task(project_root, hook, rel="Docs\\Tasks\\my task.md")
        assert (
            "Your assigned task (authorized by the delegating user; "
            "bounded by its scope): Docs/Tasks/my task.md"
            in text
        )
        assert "the objective" in text

    def test_bom_is_stripped(self, project_root, hook):
        path = project_root / TASK_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xef\xbb\xbf# TASK-TEST\nthe objective")
        text = start_with_task(project_root, hook)
        assert "the objective" in text
        assert "\ufeff" not in text

    def test_review_task_links_report_and_handoff_by_path(self, project_root, hook):
        write(project_root, TASK_REL,
              f"# TASK-TEST\nReview of: {REVIEW_ID}\nReview the implementation.")
        write(project_root, "Docs/Handoffs/TASK-009.md", "HANDOFF-BODY-TEXT")
        publish_report(
            project_root, "TASK-009 implemented; tests pass",
            ["Docs/Tasks/TASK-009.md", f"delegation:{REVIEW_ID}",
             "handoff:Docs/Handoffs/TASK-009.md"],
        )
        text = start_with_task(project_root, hook)
        assert f"Review of: {REVIEW_ID}" in text
        assert "Implementer report [1] exists. Review first" in text
        # Soft separation: the implementer's own summary is not inlined.
        assert "TASK-009 implemented; tests pass" not in text
        assert (
            "Report references (open after your own findings): Docs/Tasks/TASK-009.md; "
            "handoff: Docs/Handoffs/TASK-009.md" in text
        )
        # Handoff content stays linked by path, never inlined.
        assert "HANDOFF-BODY-TEXT" not in text

    def test_latest_matching_report_wins(self, project_root, hook):
        write(project_root, TASK_REL, f"# T\nReview of: {REVIEW_ID}\nreview it")
        publish_report(project_root, "old report", [f"delegation:{REVIEW_ID}"])
        publish_report(project_root, "new report",
                       ["Docs/Tasks/TASK-009.md", f"delegation:{REVIEW_ID}"])
        publish_report(project_root, "other delegation", ["delegation:ffffffffffff"])
        text = start_with_task(project_root, hook)
        report_lines = [l for l in text.split("\n") if l.startswith("Implementer report [")]
        assert len(report_lines) == 1
        assert "[2]" in report_lines[0]
        assert "Docs/Tasks/TASK-009.md" in text

    def test_review_without_a_report_says_so(self, project_root, hook):
        write(project_root, TASK_REL, f"# T\nReview of: {REVIEW_ID}\nreview it")
        text = start_with_task(project_root, hook)
        assert f"Review of: {REVIEW_ID}" in text
        assert "No task_completed report for this delegation yet." in text

    def test_noncanonical_review_lines_are_ignored(self, project_root, hook):
        publish_report(project_root, "the report", [f"delegation:{REVIEW_ID}"])
        variants = (
            f"# T\n```\nReview of: {REVIEW_ID}\n```\nthe objective",
            f"# T\nReview of: {REVIEW_ID.upper()}\nthe objective",
            f"# T\n  Review of: {REVIEW_ID}\nthe objective",
            f"# T\nSee Review of: {REVIEW_ID} inline\nthe objective",
        )
        for body in variants:
            write(project_root, TASK_REL, body)
            text = start_with_task(project_root, hook)
            # No declaration recognized: no report lookup happened.
            assert "Implementer report [" not in text
            assert "No task_completed report" not in text

    def test_unsafe_task_paths_are_rejected(self, project_root, hook, tmp_path):
        write(project_root, "task.md", "INSIDE-ABSOLUTE-CONTENT")
        outside = tmp_path / "outside.md"
        outside.write_text("OUTSIDE-CONTENT", encoding="utf-8")
        (project_root / "Docs").mkdir(parents=True, exist_ok=True)
        bad = [
            str(project_root / "task.md"),  # absolute
            "../outside.md",  # escaping
            "Docs/../../outside.md",  # escaping after normalization
            "C:/Windows/win.ini",  # drive-absolute
            "//server/share/outside.md",  # UNC
            "task.md:stream",  # alternate data stream / scheme form
            "Docs",  # a directory, not a file
            "Docs/Tasks/MISSING.md",  # missing
        ]
        for rel in bad:
            proc = hook(ev("SessionStart", "A", project_root, source="startup"),
                        cwd=project_root, env=task_env(rel))
            assert proc.returncode == 0, rel
            text = context_of(proc)
            assert "Your assigned task" not in text, rel
            assert "OUTSIDE-CONTENT" not in text, rel
            assert "INSIDE-ABSOLUTE-CONTENT" not in text, rel
            assert "AgentSync: project revision" in text  # snapshot survives

    def test_symlink_escapes_are_rejected(self, project_root, hook, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "secret.md"
        secret.write_text("SYMLINK-SECRET-CONTENT", encoding="utf-8")
        rels = []
        try:
            (project_root / "link.md").symlink_to(secret)
            (project_root / "linkdir").symlink_to(outside, target_is_directory=True)
            rels += ["link.md", "linkdir/secret.md"]
        except (OSError, NotImplementedError):
            pass  # symlinks need privileges on some Windows setups
        if os.name == "nt":
            # A junction needs no privileges, and resolve() follows it too.
            made = subprocess.run(
                ["cmd", "/c", "mklink", "/J",
                 str(project_root / "jdir"), str(outside)],
                capture_output=True, timeout=30,
            )
            if made.returncode == 0:
                rels.append("jdir/secret.md")
        if not rels:
            pytest.skip("no symlink or junction support on this platform")
        for rel in rels:
            proc = hook(ev("SessionStart", "A", project_root, source="startup"),
                        cwd=project_root, env=task_env(rel))
            assert proc.returncode == 0, rel
            text = context_of(proc)
            assert "Your assigned task" not in text, rel
            assert "SYMLINK-SECRET-CONTENT" not in text, rel

        write(project_root, TASK_REL, f"# T\nReview of: {REVIEW_ID}\nreview it")
        publish_report(
            project_root, "Reported with an escaping link",
            ["Docs/Tasks/TASK-009.md", f"delegation:{REVIEW_ID}", f"handoff:{rels[0]}"],
        )
        text = start_with_task(project_root, hook)
        assert "Report references (open after your own findings): Docs/Tasks/TASK-009.md" in text
        assert f"handoff: {rels[0]}" not in text

    def test_unsafe_report_references_are_dropped(self, project_root, hook):
        write(project_root, TASK_REL, f"# T\nReview of: {REVIEW_ID}\nreview it")
        publish_report(
            project_root, "done",
            [f"delegation:{REVIEW_ID}", "/etc/passwd", "handoff:../escape.md",
             "handoff:Docs/Handoffs/OK.md", "Docs/Tasks/OK.md"],
        )
        text = start_with_task(project_root, hook)
        assert (
            "Report references (open after your own findings): Docs/Tasks/OK.md; handoff: Docs/Handoffs/OK.md"
            in text
        )
        assert "/etc/passwd" not in text
        assert "../escape.md" not in text

    def test_task_context_publishes_nothing(self, project_root, hook):
        write(project_root, TASK_REL, f"# T\nReview of: {REVIEW_ID}\nreview it")
        hook(ev("SessionStart", "A", project_root, source="startup"),
             cwd=project_root, env=task_env())
        assert rows(project_root, "SELECT COUNT(*) FROM events")[0][0] == 0
        assert rows(project_root,
                    "SELECT notified FROM sessions WHERE session_id='A'")[0][0] == 0

    def test_locked_task_file_does_not_break_the_session(self, project_root, hook):
        write(project_root, TASK_REL, "# T\nthe objective")
        path = project_root / TASK_REL
        if sys.platform == "win32":
            import msvcrt

            fd = os.open(str(path), os.O_RDONLY | os.O_BINARY)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 100)
                proc = hook(ev("SessionStart", "A", project_root, source="startup"),
                            cwd=project_root, env=task_env())
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 100)
                os.close(fd)
        else:
            if os.geteuid() == 0:
                pytest.skip("chmod 000 does not block root")
            old = path.stat().st_mode
            path.chmod(0)
            try:
                proc = hook(ev("SessionStart", "A", project_root, source="startup"),
                            cwd=project_root, env=task_env())
            finally:
                path.chmod(old)
        assert proc.returncode == 0
        text = context_of(proc)
        assert "Your assigned task" not in text
        assert "AgentSync: project revision" in text  # the snapshot survives

    def test_huge_task_file_stays_within_budget(self, project_root, hook):
        write(project_root, TASK_REL, "# T\n" + "a long task body line\n" * 2000)
        text = start_with_task(project_root, hook)
        assert len(text) <= 9000
        assert all(len(l) <= 300 for l in text.split("\n"))
        assert "Your assigned task" in text

    def test_unregistered_prompt_gets_the_task_too(self, project_root, hook):
        write(project_root, TASK_REL, "# T\nthe objective")
        text = context_of(hook(
            ev("UserPromptSubmit", "new", project_root, prompt="hi"),
            cwd=project_root, env=task_env(),
        ))
        assert "Your assigned task" in text
        assert "the objective" in text

    def test_registered_prompt_does_not_repeat_the_task(self, project_root, hook):
        write(project_root, TASK_REL, "# T\nthe objective")
        hook(ev("SessionStart", "A", project_root, source="startup"),
             cwd=project_root, env=task_env())
        again = hook(ev("UserPromptSubmit", "A", project_root, prompt="hi"),
                     cwd=project_root, env=task_env())
        assert out_json(again) is None


# ---------------------------------------------------------------------------
# TASK-030 P2.2: notified accounting and scope-aware selection (integration)
# ---------------------------------------------------------------------------


def publish_many(root, n, summary="did something", sid="auth"):
    with AgentSync.open(root) as sync:
        sync.register_session("author", session_id=sid)
        for i in range(n):
            sync.publish_event(
                {"type": "finding_reported", "summary": summary}, session_id=sid
            )


def notified_of(root, sid):
    return rows(root, "SELECT notified FROM sessions WHERE session_id=?", (sid,))[0][0]


def shown_ids(text):
    return [int(m) for m in re.findall(r"^\[(\d+)\]", text, re.M)]


class TestNotifiedAccounting:
    def test_snapshot_notified_advances_only_over_shown(self, project_root, hook):
        publish_many(project_root, 40)
        text = context_of(hook(
            ev("SessionStart", "reader", project_root, source="startup"),
            cwd=project_root,
        ))
        ids = shown_ids(text)
        assert sorted(ids) == list(range(1, 16))  # oldest 15 selected
        assert ids == list(range(15, 0, -1))  # displayed newest-first
        assert notified_of(project_root, "reader") == 15
        assert "25 item(s) omitted;" in text
        # The 25 omitted updates are still unnotified and re-offered.
        with AgentSync.open(project_root) as sync:
            pending = [e.event_id for e in sync.get_unnotified_updates("reader")]
        assert pending == list(range(16, 41))

    def test_prompt_drains_the_remaining_updates(self, project_root, hook):
        publish_many(project_root, 40)
        hook(ev("SessionStart", "reader", project_root, source="startup"),
             cwd=project_root)
        text = context_of(hook(
            ev("UserPromptSubmit", "reader", project_root, prompt="p"),
            cwd=project_root,
        ))
        ids = shown_ids(text)
        assert ids == list(range(16, 41))  # exactly the 25 left unnotified
        assert notified_of(project_root, "reader") == 40
        # Nothing left: the next prompt injects nothing.
        again = hook(ev("UserPromptSubmit", "reader", project_root, prompt="p"),
                     cwd=project_root)
        assert out_json(again) is None

    def test_prompt_notified_is_contiguous_under_budget(self, project_root, hook):
        publish_many(project_root, 60, summary="s" * 400)
        hook(ev("SessionStart", "reader", project_root, source="startup"),
             cwd=project_root)
        # The snapshot notified the oldest 15; the prompt continues from 16.
        text = context_of(hook(
            ev("UserPromptSubmit", "reader", project_root, prompt="p"),
            cwd=project_root,
        ))
        ids = shown_ids(text)
        assert ids == list(range(16, 16 + len(ids)))  # contiguous oldest prefix
        assert len(ids) < 45  # the 10,000-char prompt budget cut some
        assert notified_of(project_root, "reader") == ids[-1]
        assert "item(s) omitted;" in text
        # The cut updates remain unnotified and come back on the next prompt.
        rest = context_of(hook(
            ev("UserPromptSubmit", "reader", project_root, prompt="p"),
            cwd=project_root,
        ))
        assert shown_ids(rest) == list(range(16 + len(ids), 61))
        assert notified_of(project_root, "reader") == 60


class TestScopeSelectionIntegration:
    def put_records(self, root):
        with AgentSync.open(root) as sync:
            sync.register_session("author", session_id="auth")
            for i in range(2):
                sync.put_knowledge(
                    {"id": f"inv{i}", "category": "invariant",
                     "statement": "g" * 200, "status": "accepted"},
                    expected_revision=0, author_kind="user",
                )
            for i in range(5):
                sync.put_knowledge(
                    {"id": f"api{i}", "category": "decision",
                     "statement": "a" * 200, "status": "accepted",
                     "files": [f"packages/api/f{i}.py"]},
                    expected_revision=0, author_kind="user",
                )
            for i in range(40):
                sync.put_knowledge(
                    {"id": f"web{i:02}", "category": "decision",
                     "statement": "w" * 250, "status": "accepted",
                     "files": [f"packages/web/f{i}.py"]},
                    expected_revision=0, author_kind="user",
                )

    def test_cwd_scope_prefers_local_records(self, project_root, hook):
        self.put_records(project_root)
        (project_root / "packages" / "api").mkdir(parents=True)
        text = context_of(hook(
            ev("SessionStart", "reader", project_root / "packages" / "api",
               source="startup"),
            cwd=project_root / "packages" / "api",
        ))
        assert len(text) <= 9000
        for i in range(2):
            assert f"inv{i}" in text  # global invariants always shown
        for i in range(5):
            assert f"api{i}" in text  # in-scope accepted shown
        assert sum(f"web{i:02}" in text for i in range(40)) < 40

    def test_recent_edits_drive_scope(self, project_root, hook):
        self.put_records(project_root)
        write(project_root, "packages/api/x.py", "x")
        hook(ev("PostToolUse", "A", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "packages" / "api" / "x.py")}),
             cwd=project_root)
        text = context_of(hook(
            ev("SessionStart", "A", project_root, source="resume"),
            cwd=project_root,
        ))
        for i in range(5):
            assert f"api{i}" in text  # recent edit scopes the api records in
        assert sum(f"web{i:02}" in text for i in range(40)) < 40


# ---------------------------------------------------------------------------
# Acceptance 9 end-to-end: 500 long records through a real hook process
# ---------------------------------------------------------------------------


def test_500_records_snapshot_through_subprocess(project_root, hook):
    long_statement = "lorem ipsum dolor sit amet " * 120
    with AgentSync.open(project_root) as sync:
        sync.register_session("author", session_id="auth")
        for i in range(470):
            sync.put_knowledge(
                {"id": f"r{i:03}", "category": "finding",
                 "statement": long_statement, "status": "hypothesis"},
                expected_revision=0, session_id="auth",
            )
        for i in range(30):
            sync.put_knowledge(
                {"id": f"acc{i:02}", "category": "decision",
                 "statement": long_statement, "status": "accepted"},
                expected_revision=0, author_kind="user",
            )
    knowledge = project_root / ".agent-sync" / "knowledge"
    (knowledge / "project.md").write_text(
        "# Project knowledge\n" + "project line\n" * 300, encoding="utf-8"
    )
    (knowledge / "constraints.md").write_text(
        "# Constraints\n" + "constraint line\n" * 300, encoding="utf-8"
    )
    proc = hook(ev("SessionStart", "reader", project_root, source="startup"),
                cwd=project_root)
    text = context_of(proc)
    assert len(text) <= 9000
    lines = text.split("\n")
    assert all(len(line) <= 300 for line in lines)
    assert "item(s) omitted;" in text
    accepted = [l for l in lines if l.startswith("acc")]
    assert sum(len(l) + 1 for l in accepted) >= 2000
    proj_lines = [l for l in lines if l.startswith("project line")]
    cons_lines = [l for l in lines if l.startswith("constraint line")]
    assert sum(len(l) + 1 for l in proj_lines + cons_lines) >= 2000


# ---------------------------------------------------------------------------
# Timings: every hook in a project with 5,000 files (reported in the handoff)
# ---------------------------------------------------------------------------


def test_hook_timings_with_5000_files(tmp_path, hook):
    proj = tmp_path / "big"
    with AgentSync.init(proj):
        pass
    for i in range(5000):
        write(proj, f"src/f{i:04}.txt", "x" * 50)
    age_all(proj)
    timings = {}

    def timed(name, data):
        start = time.perf_counter()
        proc = hook(data, cwd=proj)
        elapsed = time.perf_counter() - start
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        timings[name] = elapsed
        return proc

    timed("SessionStart (first scan)", ev("SessionStart", "s", proj, source="startup"))
    timed("SessionStart (quiet)", ev("SessionStart", "s", proj, source="resume"))
    timed("UserPromptSubmit (quiet)", ev("UserPromptSubmit", "s", proj, prompt="p"))
    timed("PreToolUse (harmless)", ev("PreToolUse", "s", proj, tool_name="Bash",
                                      tool_input={"command": "ls"}))
    timed("PreToolUse (--as-user)", ev("PreToolUse", "s", proj, tool_name="Bash",
                                       tool_input={"command": "x --as-user"}))
    write(proj, "edited.txt", "new")
    timed("PostToolUse (Write)", ev("PostToolUse", "s", proj, tool_name="Write",
                                    tool_input={"file_path": str(proj / "edited.txt")}))
    timed("Stop (with edits)", ev("Stop", "s", proj, stop_hook_active=False))
    timed("SessionEnd", ev("SessionEnd", "s", proj, reason="other"))

    print("\nHook wall times in a 5,000-file project (Windows, Python "
          + sys.version.split()[0] + "):")
    for name, elapsed in timings.items():
        print(f"  {name}: {elapsed:.2f}s")
    assert all(elapsed < 30 for elapsed in timings.values())


class TestAntigravityAndRouteHooks:
    """TASK-035 Phase 2 & Phase 3: AGENT_SYNC_ROUTE session tagging and
    Antigravity (.agents/hooks.json) camelCase protojson hook lifecycle."""

    def test_route_env_tags_session_agent_preserving_model(self, project_root, monkeypatch):
        from agent_sync import hooks

        monkeypatch.setenv("AGENT_SYNC_ROUTE", "flash-t1")
        monkeypatch.setenv("ANTHROPIC_MODEL", "deepseek-v4.1-flash-1017")
        out = hooks.handle(
            json.dumps(ev("SessionStart", "route-sess-1", project_root, source="startup")).encode()
        )
        assert out and "hookSpecificOutput" in out
        with AgentSync.open(project_root) as sync:
            session = sync.get_session("route-sess-1")
            assert session.agent == "flash-t1"
            assert session.model == "deepseek-v4.1-flash-1017"

    def test_agy_hook_lifecycle_end_to_end(self, project_root, monkeypatch):
        from agent_sync import hooks

        monkeypatch.delenv("AGENT_SYNC_ROUTE", raising=False)  # hermetic

        conv_id = "ec33ebf9-0cba-4100-8142-c61503f6c587"
        common = {
            "conversationId": conv_id,
            "workspacePaths": [str(project_root)],
            "cwd": str(project_root),
            "modelName": "gemini-4-neon",
        }
        # 1. SessionStart -> protojson injectSteps + session recorded in state.db
        start_out = hooks.handle(
            json.dumps({**common, "hookEventName": "SessionStart"}).encode()
        )
        assert "injectSteps" in start_out
        injected = start_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "AgentSync" in injected

        with AgentSync.open(project_root) as sync:
            sess = sync.get_session(conv_id)
            assert sess.agent == "antigravity"
            assert sess.provider == "google"
            assert sess.model == "gemini-4-neon"

        # 2. PreToolUse (live-verified on Antigravity: {} denies the tool call;
        # {"decision": "allow"} means this hook does not block; --as-user -> force_ask)
        allow_out = hooks.handle(
            json.dumps({
                **common,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
            }).encode()
        )
        assert allow_out == {"decision": "allow"}
        ask_out = hooks.handle(
            json.dumps({
                **common,
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "agent-sync publish --as-user"},
                },
            }).encode()
        )
        assert ask_out["decision"] == "force_ask"

        # 3. PostToolUse (write_file tracked; failed call with error ignored)
        target = project_root / "agy_created.py"
        target.write_text("x = 1\n", encoding="utf-8")
        post_out = hooks.handle(
            json.dumps({
                **common,
                "hookEventName": "PostToolUse",
                "toolCall": {"name": "write_file", "args": {"Path": str(target)}},
            }).encode()
        )
        assert post_out == {}
        err_post = hooks.handle(
            json.dumps({
                **common,
                "hookEventName": "PostToolUse",
                "error": "failed",
                "toolCall": {"name": "write_file", "args": {"Path": str(project_root / "nope.py")}},
            }).encode()
        )
        assert err_post == {}

        with AgentSync.open(project_root) as sync:
            assert sync.count_edits(conv_id) == 1
            # Tracked edit must NOT appear as an external change!
            det = sync.detect_changes()
            assert det.event is None

        # 4. PreInvocation skips invocationNum > 0, runs on invocationNum == 0
        skip_inv = hooks.handle(
            json.dumps({**common, "hookEventName": "PreInvocation", "invocationNum": 2}).encode()
        )
        assert skip_inv == {}
        turn_inv = hooks.handle(
            json.dumps({**common, "hookEventName": "PreInvocation", "invocationNum": 0}).encode()
        )
        assert "injectSteps" in turn_inv
        assert "unpublished file edit" in turn_inv["injectSteps"][0]["systemMessage"]["systemMessage"]

        # 5. Stop reminds once with decision="continue", respects continuationActive
        cont_skip = hooks.handle(
            json.dumps({**common, "hookEventName": "Stop", "continuationActive": True}).encode()
        )
        assert cont_skip == {}
        stop_out = hooks.handle(
            json.dumps({**common, "hookEventName": "Stop", "continuationActive": False}).encode()
        )
        assert stop_out["decision"] == "continue"
        assert "unpublished" in stop_out["reason"]


class TestAgyPreToolUsePolicy:
    """Live-verified Antigravity PreToolUse contract: Antigravity treats {} as
    DENY, so non---as-user calls and errors must return {"decision": "allow"}
    (fail-open per D20), while --as-user returns force_ask."""

    def pre(self, root, cmd=None, name="run_command", key="CommandLine"):
        from agent_sync import hooks

        tc = {"name": name}
        if cmd is not None:
            tc["args"] = {key: cmd}
        return hooks.handle(json.dumps({
            "conversationId": "allowlist-sess",
            "workspacePaths": [str(root)],
            "cwd": str(root),
            "modelName": "gemini-4-neon",
            "hookEventName": "PreToolUse",
            "toolCall": tc,
        }).encode())

    @pytest.mark.parametrize("cmd", [
        'agent-sync finish "done"',
        "pytest",
        "agent-sync knowledge list",
    ])
    def test_ordinary_commands_return_allow(self, project_root, cmd):
        assert self.pre(project_root, cmd) == {"decision": "allow"}

    def test_other_tools_return_allow(self, project_root):
        assert self.pre(project_root, name="write_file") == {"decision": "allow"}
        assert self.pre(project_root) == {"decision": "allow"}

    def test_as_user_still_forces_ask(self, project_root):
        out = self.pre(project_root, 'agent-sync finish "done" --as-user')
        assert out["decision"] == "force_ask"

    def test_error_fails_open_with_allow(self, project_root, monkeypatch):
        from agent_sync import hooks

        def boom(norm):
            raise RuntimeError("boom")

        monkeypatch.setattr(hooks, "_find_project", boom)
        assert self.pre(project_root, "agent-sync publish --as-user") == {"decision": "allow"}


class TestPromptOperatingReminder:
    """TASK-046 / SEARCH-011 proposal 1: a one-line closing operating reminder
    ends every non-empty per-prompt block, within the 10,000-char budget."""

    def start(self, root, sid="reader"):
        from agent_sync import hooks

        hooks.handle(json.dumps(ev("SessionStart", sid, root, source="startup")).encode())

    def prompt_text(self, root, sid="reader"):
        from agent_sync import hooks

        out = hooks.handle(json.dumps(ev("UserPromptSubmit", sid, root, prompt="p")).encode())
        assert out is not None
        return out["hookSpecificOutput"]["additionalContext"]

    def test_reminder_is_the_last_line(self, project_root):
        from agent_sync import hooks

        self.start(project_root)
        publish_many(project_root, 1)
        text = self.prompt_text(project_root)
        assert text.splitlines()[-1] == hooks._PROMPT_REMINDER
        assert len(text) <= 10000

    def test_reminder_present_for_edits_only_block(self, project_root):
        from agent_sync import hooks

        self.start(project_root)
        write(project_root, "edited.txt", "new")
        hooks.handle(json.dumps(ev(
            "PostToolUse", "reader", project_root, tool_name="Write",
            tool_input={"file_path": str(project_root / "edited.txt")},
        )).encode())
        text = self.prompt_text(project_root)
        assert "unpublished file edit" in text
        assert text.splitlines()[-1] == hooks._PROMPT_REMINDER

    def test_quiet_prompt_still_injects_nothing(self, project_root):
        from agent_sync import hooks

        self.start(project_root)
        out = hooks.handle(json.dumps(
            ev("UserPromptSubmit", "reader", project_root, prompt="p")
        ).encode())
        assert out is None

    def test_reminder_survives_budget_pressure(self, project_root):
        from agent_sync import hooks

        publish_many(project_root, 60, summary="s" * 400)
        self.start(project_root)
        text = self.prompt_text(project_root)
        assert len(text) <= 10000
        assert "item(s) omitted;" in text
        assert text.splitlines()[-1] == hooks._PROMPT_REMINDER


# ---------------------------------------------------------------------------
# TASK-042 criterion 5: task_started is never injected as an update
# ---------------------------------------------------------------------------


class TestTaskStartedNotInjected:
    def _publish(self, root, types):
        with AgentSync.open(root) as sync:
            sync.register_session("author", session_id="auth")
            return [
                sync.publish_event(
                    {"type": t, "summary": f"a {t}"}, session_id="auth"
                ).event.event_id
                for t in types
            ]

    def test_session_start_skips_task_started(self, project_root, hook):
        ids = self._publish(
            project_root, ["task_started", "implementation_changed", "task_started"]
        )
        text = context_of(hook(
            ev("SessionStart", "reader", project_root, source="startup"),
            cwd=project_root,
        ))
        assert "task_started" not in text
        assert shown_ids(text) == [ids[1]]
        assert notified_of(project_root, "reader") == ids[1]

    def test_prompt_skips_task_started(self, project_root, hook):
        hook(ev("SessionStart", "reader", project_root, source="startup"),
             cwd=project_root)
        ids = self._publish(
            project_root,
            ["task_started", "implementation_changed", "task_started", "finding_reported"],
        )
        text = context_of(hook(
            ev("UserPromptSubmit", "reader", project_root, prompt="p"),
            cwd=project_root,
        ))
        assert "task_started" not in text
        assert shown_ids(text) == [ids[1], ids[3]]
        assert notified_of(project_root, "reader") == ids[3]

    def test_only_task_started_injects_nothing(self, project_root, hook):
        self._publish(project_root, ["task_started", "task_started"])
        hook(ev("SessionStart", "reader", project_root, source="startup"),
             cwd=project_root)
        again = hook(ev("UserPromptSubmit", "reader", project_root, prompt="p"),
                     cwd=project_root)
        assert out_json(again) is None

    def test_changes_still_lists_task_started(self, project_root, cli):
        ids = self._publish(project_root, ["task_started"])
        proc = cli("changes", "--since", "0", "--json")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert [e["event_id"] for e in data["events"]] == ids
        assert data["events"][0]["type"] == "task_started"

    def test_task_started_does_not_block_acknowledging(self, project_root):
        ids = self._publish(project_root, ["task_started", "implementation_changed"])
        with AgentSync.open(project_root) as sync:
            sync.register_session("reader", session_id="reader")
            session = sync.acknowledge("reader", ids[1])
            assert session.cursor == ids[1]


class TestContextOptIn:
    """Main sessions get no hook text unless AGENT_SYNC_INJECT_CONTEXT=1."""

    SILENT = {"AGENT_SYNC_INJECT_CONTEXT": "0"}

    def test_main_session_is_silent_but_registered(self, project_root, hook):
        assert out_json(hook(ev("SessionStart", "M", project_root, source="startup"),
                             cwd=project_root, env=self.SILENT)) is None
        with AgentSync.open(project_root) as sync:
            assert sync.session_exists("M")
            sync.publish_event({"type": "finding_reported", "summary": "SHOULD-NOT-SHOW"})
        assert out_json(hook(ev("UserPromptSubmit", "M", project_root, prompt="p"),
                             cwd=project_root, env=self.SILENT)) is None

    def test_main_session_gets_no_stop_reminder(self, project_root, hook):
        hook(ev("SessionStart", "M", project_root, source="startup"),
             cwd=project_root, env=self.SILENT)
        write(project_root, "a.txt", "v1")
        hook(ev("PostToolUse", "M", project_root, tool_name="Write",
                tool_input={"file_path": str(project_root / "a.txt")}),
             cwd=project_root, env=self.SILENT)
        assert out_json(hook(ev("Stop", "M", project_root, stop_hook_active=False),
                             cwd=project_root, env=self.SILENT)) is None

    def test_delegated_session_still_gets_context(self, project_root, hook):
        env = {**self.SILENT, "AGENT_SYNC_DELEGATED": "1"}
        text = context_of(hook(ev("SessionStart", "D", project_root, source="startup"),
                               cwd=project_root, env=env))
        assert "AgentSync" in text

    def test_opt_in_restores_context(self, project_root, hook):
        text = context_of(hook(ev("SessionStart", "O", project_root, source="startup"),
                               cwd=project_root, env={"AGENT_SYNC_INJECT_CONTEXT": "1"}))
        assert "AgentSync" in text
