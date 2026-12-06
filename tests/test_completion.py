"""Reporting the end of a delegated task (D25)."""

import subprocess
import sys
import threading
import time

import pytest

from agent_sync import completion
from agent_sync.errors import DelegationError, ValidationError

ID = "0123456789ab"


@pytest.fixture
def delegated(monkeypatch):
    monkeypatch.setenv(completion.ID_ENV, ID)
    monkeypatch.setenv(completion.TASK_ENV, "Docs/Tasks/T 1.md")


def wait(sync, **kwargs):
    return completion.wait(sync, ID, **{"timeout": 20, "poll": 0.05, **kwargs})


def test_report_ends_the_wait(sync, delegated):
    with completion.running(sync.root, ID):
        assert wait(sync, timeout=0.2) == ("timeout", None)
        event = completion.finish(sync, "all good", None)
        assert event.references == ["Docs/Tasks/T 1.md", f"delegation:{ID}"]
        assert wait(sync) == ("finished", event)
        assert wait(sync, since=event.event_id, timeout=0.2) == ("timeout", None)
    assert wait(sync) == ("finished", event)  # reported, then ended
    assert wait(sync, since=event.event_id) == ("ended", None)


def test_other_delegations_are_ignored(sync, delegated, monkeypatch):
    monkeypatch.setenv(completion.ID_ENV, "ffffffffffff")
    completion.finish(sync, "other", None)
    assert wait(sync, timeout=0.2) == ("timeout", None)


def test_killed_session_ends_the_wait(sync, cli_env):
    code = (
        "import sys, time; from pathlib import Path; from agent_sync import completion\n"
        f"with completion.running(Path(sys.argv[1]), {ID!r}): print('on', flush=True); time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(sync.root)], env=cli_env, stdout=subprocess.PIPE
    )
    try:
        assert process.stdout.readline().strip() == b"on"
        assert wait(sync, timeout=0.3) == ("timeout", None)
        timer = threading.Timer(0.3, process.kill)
        timer.start()
        begin = time.monotonic()
        assert wait(sync) == ("ended", None)
        assert time.monotonic() - begin < 10
    finally:
        process.kill()
        process.communicate()


@pytest.mark.skipif(sys.platform != "win32", reason="elsewhere the user starts it by hand")
def test_window_that_never_starts(sync, monkeypatch):
    monkeypatch.setattr(completion, "START_GRACE", 0.2)
    assert wait(sync) == ("not_started", None)


def test_invalid_use(sync, monkeypatch):
    monkeypatch.delenv(completion.ID_ENV, raising=False)
    with pytest.raises(DelegationError):
        completion.finish(sync, "x", None)
    with pytest.raises(ValidationError):
        completion.wait(sync, "../../x", timeout=0)


def test_cli(project_root, run_cli):
    env = {completion.ID_ENV: ID, completion.TASK_ENV: "T.md"}
    proc = run_cli(["wait", ID, "--timeout", "0"], project_root)
    assert proc.returncode == 1 and b"No report yet" in proc.stdout
    assert run_cli(["finish", "Fertig \u2713"], project_root, env=env).returncode == 0
    proc = run_cli(["wait", ID], project_root)
    assert proc.returncode == 0 and "Fertig \u2713" in proc.stdout.decode("utf-8")
