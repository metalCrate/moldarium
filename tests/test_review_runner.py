import subprocess
import sys
import threading

import pytest

from agent_sync import mcp_server, review_runner


def test_pi_failure_does_not_disclose_provider_output():
    failure = review_runner._pi_failure(1, b"HTTP 401 Unauthorized: secret")
    assert failure == "Pi exited with code 1 (credentials missing or rejected)"
    assert review_runner._pi_failure(1, b"402 This API key has a spending limit").endswith(
        "(provider balance, billing, or API key spending limit)"
    )
    assert review_runner._pi_failure(1, b"HTTP 429: API key temporarily rate limited").endswith(
        "(provider rate limit)"
    )
    assert review_runner._pi_failure(1, b"").endswith("(Pi supplied no error output)")


def test_agent_wait_and_legacy_alias_read_saved_outcome(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    run_id = "1" * 32
    review_runner._save(root, {"run_id": run_id, "status": "completed", "verdict": "approved"})
    monkeypatch.setenv("MOLDARIUM_PI_REVIEWS", "1")
    monkeypatch.setenv("MOLDARIUM_MCP_READ_ONLY", "")
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    server = mcp_server._Server(None, moldarium=True, project=root)
    finished = threading.Event()
    replies = {}

    def reply(request_id, result):
        replies[request_id] = result["structuredContent"]
        finished.set()

    monkeypatch.setattr(server, "_reply", reply)
    for request_id, name in enumerate(("agent_status", "agent_wait", "review_wait"), 1):
        finished.clear()
        server._tools_call(request_id, {"name": name, "arguments": {"run_id": run_id}})
        assert finished.wait(2)
        assert replies[request_id]["kind"] == "review"
        assert replies[request_id]["verdict"] == "approved"
    server.close()


def test_wait_timeout_leaves_run_active(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    run_id = "2" * 32
    cancel = threading.Event()
    monkeypatch.setitem(review_runner._RUNS, root, {
        run_id: ({"run_id": run_id, "kind": "review", "status": "running"}, cancel),
    })
    result = review_runner.wait(root, run_id, 0, threading.Event())
    assert result["wait_timed_out"]
    assert result["status"] == "running"
    assert not cancel.is_set()


def test_review_run_record_over_16kb_round_trips(tmp_path):
    run_id = "a" * 32
    run = {
        "run_id": run_id, "kind": "review", "status": "completed",
        "verdict": "approved", "handoff": "Docs/Handoffs/x.md",
        "findings": [
            {"severity": "info", "title": "x" * 200, "location": "a" * 200}
            for _ in range(120)
        ],
    }
    review_runner._save(tmp_path, run)
    path = tmp_path / ".agent-sync" / "runtime" / "review-runs" / f"{run_id}.json"
    assert path.stat().st_size > 16_384
    assert review_runner.saved_run(tmp_path, run_id) == run
    assert review_runner.recent(tmp_path)[0] == run


def test_oversized_review_run_record_is_an_explicit_error(tmp_path, monkeypatch):
    run_id = "b" * 32
    review_runner._save(tmp_path, {"run_id": run_id, "status": "completed"})
    monkeypatch.setattr(review_runner, "_RUN_FILE_MAX_BYTES", 32)
    try:
        review_runner.saved_run(tmp_path, run_id)
    except ValueError as exc:
        assert "exceeds" in str(exc)
    else:
        raise AssertionError("oversized run record was not rejected")
    entry = review_runner.recent(tmp_path)[0]
    assert entry["status"] == "failed"
    assert "exceeds" in entry["error"]


def test_read_handoff_is_bounded_and_confined(tmp_path):
    handoffs = tmp_path / "Docs" / "Handoffs"
    handoffs.mkdir(parents=True)
    note = handoffs / "note.md"
    note.write_text("hello", encoding="utf-8")
    assert review_runner.read_handoff(tmp_path, "Docs/Handoffs/note.md") == "hello"

    note.write_text("x" * 100_010, encoding="utf-8")
    assert len(review_runner.read_handoff(tmp_path, "Docs/Handoffs/note.md")) == 100_000

    outside = tmp_path / "outside.md"
    outside.write_text("not a handoff", encoding="utf-8")
    for bad in (
        "",
        "outside.md",
        "../outside.md",
        "Docs/Handoffs/../../outside.md",
        "Docs/Handoffs/missing.md",
    ):
        with pytest.raises(ValueError):
            review_runner.read_handoff(tmp_path, bad)


def test_recent_enriches_legacy_run_from_handoff_and_duration(tmp_path):
    run_id = "c" * 32
    handoffs = tmp_path / "Docs" / "Handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "auto.md").write_text(
        "# Automated review\n\n"
        "Commit: " + "a" * 40 + "\n\n"
        "Model: test (low)\n\n"
        "APPROVED\n\n"
        "## Summary\n"
        "Scoped change is correct.\n\n"
        "## Findings\n"
        "```findings\n[]\n```\n",
        encoding="utf-8",
    )
    review_runner._save(tmp_path, {
        "run_id": run_id, "kind": "review", "status": "completed",
        "verdict": "approved", "handoff": "Docs/Handoffs/auto.md",
        "started_at": 100.0, "completed_at": 142.5,
    })
    run = review_runner.recent(tmp_path)[0]
    assert run["duration_s"] == 42.5
    assert run["findings"] == []
    assert run["summary"] == "Scoped change is correct."


def test_review_persists_handoff_from_assigned_commit(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init")
    (tmp_path / "source.txt").write_text("committed evidence", encoding="utf-8")
    git("add", "source.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com",
        "commit", "-m", "Evidence")
    commit = git("rev-parse", "HEAD").decode().strip()
    (tmp_path / "source.txt").write_text("dirty", encoding="utf-8")
    fake = tmp_path / "fake-pi.py"
    fake.write_text(
        "import pathlib, sys\n"
        "assert '--no-tools' in sys.argv and '--no-mcp' in sys.argv\n"
        "assert 'Challenge unnecessary extensions' in sys.argv[-1]\n"
        "assert sys.argv[sys.argv.index('--model') + 1] == "
        "'openrouter/deepseek/deepseek-v4.1-flash-1214'\n"
        "assert '+committed evidence' in pathlib.Path('evidence.txt').read_text()\n"
        "print('APPROVED\\nReviewed committed evidence.\\n\\n```findings\\n[]\\n```')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(review_runner, "_pi", lambda: [sys.executable, str(fake)])
    run = review_runner.start(tmp_path, {"id": 5, "title": "test", "commit": commit},
                              None, "low", "project context")
    run = review_runner.wait(tmp_path, run["run_id"], 10, threading.Event())
    assert run["status"] == "completed", run
    assert review_runner.recent(tmp_path)[0]["handoff"] == run["handoff"]
    assert commit in (tmp_path / run["handoff"]).read_text(encoding="utf-8")
    assert (tmp_path / "source.txt").read_text(encoding="utf-8") == "dirty"
