import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_sync import review_runner


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "hello.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, sha


def test_allow_tools_requires_env_var(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MOLDARIUM_REVIEW_TOOLS", raising=False)
    repo, sha = _init_repo(tmp_path)
    with pytest.raises(ValueError, match="MOLDARIUM_REVIEW_TOOLS=1"):
        review_runner.start(repo, {"id": 1, "title": "T", "commit": sha}, None, "low", "ctx", allow_tools=True)


def test_default_review_uses_no_tools(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MOLDARIUM_REVIEW_TOOLS", raising=False)
    repo, sha = _init_repo(tmp_path)
    captured = {}

    class FakePopen:
        def __init__(self, args, cwd=None, **kwargs):
            captured["args"] = args
            captured["cwd"] = cwd
            self.returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def communicate(self, timeout=None):
            return b"APPROVED\nLooks good.\n\n```findings\n[]\n```\n", b""

    with patch.object(review_runner.subprocess, "Popen", FakePopen):
        res = review_runner._invoke_pi(
            {"run_id": "r1", "commit": sha, "thinking": "low", "allow_tools": False},
            review_runner.threading.Event(),
            ["pi"],
            "evidence",
            "Review.",
            project=repo,
        )
    assert res.startswith("APPROVED")
    assert "--no-tools" in captured["args"]
    assert Path(captured["cwd"]).name != "worktree"


def test_allow_tools_creates_and_cleans_worktree(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_REVIEW_TOOLS", "1")
    repo, sha = _init_repo(tmp_path)
    captured = {}

    real_popen = subprocess.Popen

    def fake_popen(args, cwd=None, **kwargs):
        if args and args[0] == "git":
            return real_popen(args, cwd=cwd, **kwargs)
        captured["args"] = args
        captured["cwd"] = cwd
        captured["has_hello"] = (Path(cwd) / "hello.py").exists()

        class _Proc:
            returncode = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def communicate(self, timeout=None):
                return b"APPROVED\nVerified in worktree.\n\n```findings\n[]\n```\n", b""

        return _Proc()

    with patch.object(review_runner.subprocess, "Popen", fake_popen):
        res = review_runner._invoke_pi(
            {"run_id": "r2", "commit": sha, "thinking": "low", "allow_tools": True},
            review_runner.threading.Event(),
            ["pi"],
            "evidence",
            "Review.",
            project=repo,
        )
    assert res.startswith("APPROVED")
    assert "--tools" in captured["args"]
    assert "--no-tools" not in captured["args"]
    assert captured["has_hello"] is True
    assert not Path(captured["cwd"]).exists()
    wt_list = subprocess.check_output(["git", "-C", str(repo), "worktree", "list"], text=True)
    assert "worktree" not in wt_list.splitlines()[1:]


def test_pid_alive_non_destructive():
    import os
    assert review_runner._pid_alive(os.getpid()) is True
    assert review_runner._pid_alive(-1) is False


def test_parse_pi_json_output_and_fallback():
    import json

    t1 = json.dumps({
        "type": "turn_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Checking files"}],
            "usage": {"input": 100, "output": 20, "cacheRead": 5, "cacheWrite": 0, "reasoning": 2, "totalTokens": 127, "cost": {"total": 0.001}},
        },
    })
    t2 = json.dumps({
        "type": "turn_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "APPROVED\nAll good.\n```findings\n[]\n```"}],
            "usage": {"input": 200, "output": 30, "cacheRead": 0, "cacheWrite": 0, "reasoning": 0, "totalTokens": 230, "cost": {"total": 0.002}},
        },
    })
    text, usage = review_runner._parse_pi_json_output(f"{t1}\n{t2}\n")
    assert text.startswith("APPROVED\nAll good.")
    assert usage == {
        "input": 300, "output": 50, "cache_read": 5, "cache_write": 0,
        "reasoning": 2, "total_tokens": 357, "cost": 0.003,
    }
    plain_text, plain_usage = review_runner._parse_pi_json_output("APPROVED\nPlain.\n```findings\n[]\n```")
    assert plain_text.startswith("APPROVED")
    assert plain_usage is None
