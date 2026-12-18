"""Reviewer runs: toolchain environment, no report files, repair record, export cleanup."""

import os
import time
from pathlib import Path
from unittest.mock import patch

from agent_sync import review_runner
from test_review_readteam import _only_pi, _repo


def _fake_pi(outputs, calls):
    class FakePopen:
        def __init__(self, args, cwd=None, **kwargs):
            calls.append({"args": args, "cwd": cwd, "env": kwargs.get("env")})
            evidence = Path(next(a for a in args if a.startswith("@"))[1:]).read_text(encoding="utf-8")
            self.output = outputs["repair" if "Previous handoff:" in evidence else "first"]
            self.returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def kill(self):
            pass

        def communicate(self, timeout=None):
            return self.output, b""
    return FakePopen


GOOD = b"APPROVED\n## Scope\n\nLooks fine.\n\n```findings\n[]\n```\n"
NO_BLOCK = b"APPROVED\nLooks fine, see also report.md.\n"


def test_pi_gets_windows_install_locations(monkeypatch):
    monkeypatch.setenv("PROGRAMFILES", r"C:\Program Files")
    monkeypatch.setenv("PROGRAMDATA", r"C:\ProgramData")
    env = review_runner._pi_environment()
    assert env["PROGRAMFILES"] == r"C:\Program Files"
    assert env["PROGRAMDATA"] == r"C:\ProgramData"
    assert env["MSBUILDDISABLENODEREUSE"] == "1"


def test_tool_review_is_told_not_to_write_files(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_REVIEW_TOOLS", "1")
    repo, sha = _repo(tmp_path)
    calls = []
    run = {"run_id": "t1", "kind": "review", "commit": sha, "thinking": "low", "allow_tools": True}
    with patch.object(review_runner.subprocess, "Popen", _only_pi(_fake_pi({"first": GOOD}, calls))):
        review_runner._invoke_pi(run, review_runner.threading.Event(), ["pi"], "ev", "Review.", project=repo)
    prompt = calls[0]["args"][-1]
    assert "Do not edit, create or delete project files" in prompt
    assert "do not write a report file" in prompt
    assert "tracked files only" in prompt
    assert not Path(calls[0]["cwd"]).exists()  # the export is gone afterwards


def test_repair_is_recorded_with_the_first_output(tmp_path, monkeypatch):
    monkeypatch.delenv("MOLDARIUM_REVIEW_TOOLS", raising=False)
    repo, sha = _repo(tmp_path)
    repo = repo.resolve()
    calls = []
    run = {"run_id": "t2", "kind": "review", "request_id": "req", "commit": sha,
           "thinking": "low", "allow_tools": False, "status": "running"}
    fake = _fake_pi({"first": NO_BLOCK, "repair": GOOD}, calls)
    with patch.object(review_runner.subprocess, "Popen", _only_pi(fake)):
        review_runner._execute(repo, run, review_runner.threading.Event(), ["pi"], "ev", "Review.")
    assert run["status"] == "completed" and len(calls) == 2
    assert run["repairs"] == 1 and "findings" in run["repair_reason"]
    first = repo / run["first_pass"]
    assert first.read_text(encoding="utf-8").startswith("APPROVED\nLooks fine, see also report.md.")
    handoff = (repo / run["handoff"]).read_text(encoding="utf-8")
    assert "Repaired: a text-only pass" in handoff and run["first_pass"] in handoff


def test_unrepaired_handoff_has_no_repair_note(tmp_path, monkeypatch):
    monkeypatch.delenv("MOLDARIUM_REVIEW_TOOLS", raising=False)
    repo, sha = _repo(tmp_path)
    repo = repo.resolve()
    run = {"run_id": "t3", "kind": "review", "request_id": "req", "commit": sha,
           "thinking": "low", "allow_tools": False, "status": "running"}
    with patch.object(review_runner.subprocess, "Popen", _only_pi(_fake_pi({"first": GOOD}, []))):
        review_runner._execute(repo, run, review_runner.threading.Event(), ["pi"], "ev", "Review.")
    assert "repairs" not in run
    assert "Repaired:" not in (repo / run["handoff"]).read_text(encoding="utf-8")


def test_sweep_removes_only_stale_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(review_runner.tempfile, "gettempdir", lambda: str(tmp_path))
    stale = tmp_path / "moldarium-review-old"
    (stale / "worktree").mkdir(parents=True)
    (stale / "worktree" / "a.txt").write_text("x", encoding="utf-8")
    fresh = tmp_path / "moldarium-review-new"
    fresh.mkdir()
    other = tmp_path / "unrelated-old"
    other.mkdir()
    old = time.time() - 7 * 3600
    for path in (stale, other):
        os.utime(path, (old, old))
    assert review_runner._sweep_exports() == 1
    assert not stale.exists() and fresh.exists() and other.exists()
