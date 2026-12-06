"""Session limits, main sessions and the native provider (D24, D26)."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from agent_sync import delegate, locks
from agent_sync.errors import DelegationError

HOLD = (
    "import sys, time; from pathlib import Path; from agent_sync import locks\n"
    "with locks.slot(Path(sys.argv[1]), int(sys.argv[2]), lambda: print('wait', flush=True), 0.05):\n"
    "    print('on', flush=True); sys.stdin.readline()"
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith(("ANTHROPIC_", "CLAUDE", "AGENT_SYNC_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("QWENCLOUD_API_KEY", "fake")
    return tmp_path


@pytest.fixture
def hold(tmp_path, cli_env):
    started = []

    def start(limit):
        process = subprocess.Popen(
            [sys.executable, "-c", HOLD, str(tmp_path / "slots"), str(limit)],
            env=cli_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        started.append(process)
        return process

    yield start
    for process in started:
        process.kill()
        process.communicate()


def test_sessions_beyond_the_limit_wait(hold):
    first, second = hold(2), hold(2)
    assert first.stdout.readline() == second.stdout.readline() == "on\n"
    third = hold(2)
    assert third.stdout.readline() == "wait\n"
    first.kill()  # a killed session frees its slot
    assert third.stdout.readline() == "on\n"


def test_lowered_limit_counts_every_running_session(hold):
    running = [hold(3) for _ in range(3)]
    assert [p.stdout.readline() for p in running] == ["on\n"] * 3
    for process in running[:2]:
        process.kill()
        process.wait()
    late = hold(1)
    assert late.stdout.readline() == "wait\n"
    running[2].kill()
    assert late.stdout.readline() == "on\n"


def test_simultaneous_starts_respect_the_limit(tmp_path):
    active, peak, lock = [], [], threading.Lock()

    def work():
        with locks.slot(tmp_path / "s", 2, lambda: None, 0.01):
            with lock:
                active.append(1)
                peak.append(len(active))
            time.sleep(0.05)
            with lock:
                active.pop()

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(peak) == 8 and max(peak) == 2


def test_user_file_may_change_only_the_limit(home):
    (home / ".agent-sync").mkdir()
    path = home / ".agent-sync" / "providers.json"
    for limit in (1, None):
        path.write_text(json.dumps({"schema_version": 1, "max_sessions": {"qwencloud": limit}}))
        config = delegate.load_providers()
        assert config["max_sessions"] == {"qwencloud": limit}
        assert "qwen4-max" in config["model_provider"]


def test_native_environment_has_no_trace_of_another_provider(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://qwen.example")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "qwen-token")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "qwen-profile")
    env = delegate.build_claude_env({"native": True}, "opus", None)
    left = {k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE", "AGENT_SYNC_"))}
    assert left == {"AGENT_SYNC_DELEGATED"}


@pytest.fixture
def launched(home, monkeypatch):
    calls = []
    monkeypatch.setattr(delegate, "find_claude", lambda project, cwd: delegate.Path("claude.exe"))
    monkeypatch.setattr(
        delegate, "_run_claude",
        lambda args, claude, project, env: calls.append((args, env)) or 7,
    )
    monkeypatch.setattr(sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    return calls


def test_main_session_may_delegate(launched, project_root):
    assert delegate.start("qwen4-max", str(project_root)) == 7
    (args, env), = launched
    assert args == ["claude.exe", "--model", "qwen4-max"]
    assert env["ANTHROPIC_MODEL"] == "qwen4-max" and env["ANTHROPIC_AUTH_TOKEN"] == "fake"
    assert "AGENT_SYNC_DELEGATED" not in env


def test_start_is_refused_without_terminal_or_when_delegated(launched, project_root, monkeypatch):
    with monkeypatch.context() as m:
        m.setenv("AGENT_SYNC_DELEGATED", "1")
        with pytest.raises(DelegationError, match="nested"):
            delegate.start("opus", str(project_root))
    monkeypatch.setattr(sys.stdin.__class__, "isatty", lambda self: False)
    with pytest.raises(DelegationError, match="terminal"):
        delegate.start("opus", str(project_root))
    assert launched == []
