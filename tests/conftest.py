"""Shared fixtures: real SQLite files under tmp_path, real subprocesses."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    """An initialized project (real files, real database), closed afterwards."""
    from agent_sync.core import AgentSync

    root = tmp_path / "proj"
    with AgentSync.init(root):
        pass
    return root


@pytest.fixture
def sync(project_root: Path):
    from agent_sync.core import AgentSync

    with AgentSync.open(project_root) as instance:
        yield instance


@pytest.fixture
def cli_env() -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("AGENT_SYNC_SESSION", None)
    env.pop("AGENT_SYNC_DB", None)
    env.pop("AGENT_SYNC_DELEGATED", None)
    # Most hook tests check injected text; the opt-out default has its own tests.
    env["AGENT_SYNC_INJECT_CONTEXT"] = "1"
    return env


@pytest.fixture
def run_cli(cli_env):
    """Run `python -m agent_sync ...` in a subprocess; returns CompletedProcess."""

    def run(args, cwd, input=None, env=None):
        full_env = dict(cli_env)
        if env:
            full_env.update(env)
        return subprocess.run(
            [sys.executable, "-m", "agent_sync", *args],
            cwd=str(cwd),
            input=input,
            capture_output=True,
            env=full_env,
            timeout=120,
        )

    return run


def git_available() -> bool:
    import shutil

    return shutil.which("git") is not None


def run_git(args, cwd):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


@pytest.fixture(autouse=True)
def _hooks_speak(monkeypatch):
    """Hook output is opt-in for main sessions; most tests check that output.
    Tests of the silent default delete AGENT_SYNC_INJECT_CONTEXT themselves."""
    monkeypatch.setenv("AGENT_SYNC_INJECT_CONTEXT", "1")
    monkeypatch.delenv("AGENT_SYNC_DELEGATED", raising=False)


@pytest.fixture(autouse=True)
def _no_real_telemetry(monkeypatch):
    """Never write MCP usage rows into the developer's real ~/.moldarium.
    Telemetry tests set MOLDARIUM_SEARCH_TELEMETRY and an isolated HOME."""
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
