"""Session limits, main sessions and the native provider (D24, D26)."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from agent_sync import delegate, locks, main_session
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
    monkeypatch.setattr(main_session, "_has_terminal", lambda: True)
    return calls


def test_main_session_may_delegate(launched, project_root):
    assert main_session.start("qwen4-max", str(project_root)) == 7
    (args, env), = launched
    session_id = main_session.load(project_root)[0]["id"]
    assert args == [
        "claude.exe", "--model", "qwen4-max", "--session-id", session_id,
        *delegate.web_search_args({}),
    ]
    assert env["ANTHROPIC_MODEL"] == "qwen4-max" and env["ANTHROPIC_AUTH_TOKEN"] == "fake"
    assert "AGENT_SYNC_DELEGATED" not in env


def test_route_ids_resolve_to_model_provider_and_default_effort(
    launched, project_root, home
):
    root = str(project_root)
    assert main_session.start("flash-t1", root) == 7
    flash_id = main_session.load(project_root)[0]["id"]
    assert main_session.start("qwen-t2", root) == 7
    qwen_id = main_session.load(project_root)[0]["id"]
    flash, qwen = launched
    for (args, env), model, effort, session_id in (
        (flash, "deepseek-v4.1-flash-1017", "max", flash_id),
        (qwen, "qwen4-max", "high", qwen_id),
    ):
        assert args == [
            "claude.exe", "--model", model, "--session-id", session_id,
            "--effort", effort, *delegate.web_search_args({}),
        ]
        assert env["ANTHROPIC_MODEL"] == model
        assert env["ANTHROPIC_AUTH_TOKEN"] == "fake"
    records = main_session.load(project_root)
    assert [record["model"] for record in records] == [
        "qwen4-max", "deepseek-v4.1-flash-1017",
    ]
    assert [record["effort"] for record in records] == ["high", "max"]


def test_route_default_effort_yields_to_an_explicit_effort(launched, project_root):
    assert main_session.start("qwen-t2", str(project_root), effort="medium") == 7
    (args, _), = launched
    assert args[args.index("--effort") + 1] == "medium"


def test_unavailable_routes_are_rejected(launched, project_root):
    with pytest.raises(DelegationError, match="unavailable"):
        main_session.start("glm-review", str(project_root))
    with pytest.raises(DelegationError, match="unavailable"):
        main_session.start("sol-t2", str(project_root))  # codex runner, disabled
    assert launched == [] and main_session.load(project_root) == []


def test_route_with_an_unimplemented_runner_is_rejected(
    launched, project_root, monkeypatch
):
    config = delegate.load_providers()
    config["routes"]["fake-t1"] = {
        **config["routes"]["flash-t1"], "runner": "codex", "available": True,
    }
    monkeypatch.setattr(delegate, "load_providers", lambda: config)
    with pytest.raises(DelegationError, match="requires runner 'codex'"):
        main_session.start("fake-t1", str(project_root))
    assert launched == [] and main_session.load(project_root) == []


def test_saved_route_id_record_resumes_the_actual_model(
    launched, home, project_root
):
    session_id = "11111111-1111-1111-1111-111111111111"
    main_session.remember(project_root, {
        "id": session_id, "model": "flash-t1",
        "permission_mode": None, "effort": None,
    })
    talk(home, session_id)  # on the route's provider profile
    assert main_session.start(None, str(project_root), resume=True) == 7
    (args, _), = launched
    assert args == [
        "claude.exe", "--model", "deepseek-v4.1-flash-1017", "--resume",
        session_id, *delegate.web_search_args({}),
    ]


def test_web_search_disabled_for_native_and_opt_out(monkeypatch):
    assert delegate.web_search_args({"native": True}) == []
    monkeypatch.setenv("AGENT_SYNC_DISABLE_WEB_SEARCH", "1")
    assert delegate.web_search_args({}) == []
    env = delegate.build_claude_env({"native": True}, "opus", None, delegated=False)
    assert env["AGENT_SYNC_DISABLE_WEB_SEARCH"] == "1"


def test_start_is_refused_without_terminal_or_when_delegated(launched, project_root, monkeypatch):
    with monkeypatch.context() as m:
        m.setenv("AGENT_SYNC_DELEGATED", "1")
        with pytest.raises(DelegationError, match="nested"):
            main_session.start("opus", str(project_root))
    monkeypatch.setattr(main_session, "_has_terminal", lambda: False)
    with pytest.raises(DelegationError, match="terminal"):
        main_session.start("opus", str(project_root))
    assert launched == []


def talk(home, session_id, profile=".claude-qwen", kind="assistant"):
    folder = home / profile / "projects" / "p"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.jsonl").write_text('{"type":"%s"}\n' % kind)


def answers(monkeypatch, *values):
    left = list(values)
    monkeypatch.setattr("builtins.input", lambda prompt: left.pop(0))
    return left


def test_menu_and_resume_with_settings(capsys, launched, home, project_root, monkeypatch):
    root = str(project_root)
    models = list(delegate.load_providers()["model_provider"])
    number = str(models.index("qwen4-max") + 1)
    left = answers(monkeypatch, "99", number, "3", "2")
    assert main_session.start(None, root) == 7 and left == []
    settings = ["--permission-mode", "plan", "--effort", "medium", *delegate.web_search_args({})]
    first = launched[0][0][4]
    assert launched[0][0] == ["claude.exe", "--model", "qwen4-max", "--session-id", first, *settings]
    assert "resume the last" not in capsys.readouterr().out
    talk(home, first)

    # Enter keeps the last values, in a new session, in which nothing is said.
    answers(monkeypatch, "", "", "")
    main_session.start(None, root)
    assert launched[1][0][2:4] == ["qwen4-max", "--session-id"]
    assert launched[1][0][4] != first and launched[1][0][5:] == settings
    talk(home, launched[1][0][4], kind="user")

    resumed = ["claude.exe", "--model", "qwen4-max", "--resume", first, *settings]
    main_session.start(None, root, resume=True)
    answers(monkeypatch, "r")
    main_session.start(None, root)
    assert launched[2][0] == launched[3][0] == resumed
    main_session.start("glm-5.4", root, resume=True, effort="max")
    assert launched[4][0] == [
        "claude.exe", "--model", "glm-5.4", "--resume", first,
        "--permission-mode", "plan", "--effort", "max", *delegate.web_search_args({}),
    ]
    with pytest.raises(DelegationError, match="no earlier"):
        main_session.start("opus", root, resume=True)


def test_cancelled_menu_starts_nothing(launched, project_root, monkeypatch):
    def cancel(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", cancel)
    assert main_session.start(None, str(project_root)) == 1
    assert launched == [] and main_session.load(project_root) == []


def test_hook_follows_clear_but_not_nested_sessions(launched, project_root, monkeypatch):
    from agent_sync import hooks

    main_session.start("qwen4-max", str(project_root), effort="high")
    monkeypatch.setenv(main_session.MAIN_ENV, launched[0][1][main_session.MAIN_ENV])
    first = main_session.load(project_root)[0]
    for source, digit in (("clear", "1"), ("startup", "2")):
        event = {
            "hook_event_name": "SessionStart", "source": source, "cwd": str(project_root),
            "session_id": f"{digit * 8}-1111-1111-1111-111111111111",
        }
        hooks.handle(json.dumps(event).encode())
    cleared = {**first, "id": "11111111-1111-1111-1111-111111111111"}
    assert main_session.load(project_root) == [cleared, first]


def test_damaged_or_unsafe_records_are_ignored(home, project_root):
    path = main_session._store(project_root)
    path.parent.mkdir(parents=True)
    entry = {"id": "11111111-1111-1111-1111-111111111111", "model": "opus"}
    bad = [{**entry, "id": "--x"}, {**entry, "permission_mode": "bypassPermissions"}, 3]
    path.write_text(json.dumps([*bad, entry]))
    assert main_session.load(project_root) == [entry]
    path.write_text("{bad")
    assert main_session.load(project_root) == []
