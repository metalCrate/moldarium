import subprocess
import sys
import threading

import pytest

from agent_sync import audit_plan, review_runner


def test_scoped_audit_previews_and_sends_only_pinned_inputs(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("committed source", encoding="utf-8")
    (tmp_path / "src" / ".env").write_text("excluded secret", encoding="utf-8")
    (tmp_path / "roadmap.md").write_text("reference text", encoding="utf-8")
    git("add", "-f", "src", "roadmap.md")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Audit")
    commit = git("rev-parse", "HEAD").decode().strip()
    (tmp_path / "src" / "app.py").write_text("dirty", encoding="utf-8")
    plan = audit_plan.prepare(tmp_path, commit, ["src"], ["roadmap.md"], ["alignment"], "low")
    assert [(item["path"], item["role"]) for item in plan["files"]] == [
        ("roadmap.md", "reference"), ("src/app.py", "source"),
    ]
    assert plan["excluded"][0]["path"] == "src/.env"
    with pytest.raises(ValueError, match="Unknown audit plan"):
        audit_plan.launch(tmp_path.parent, plan["plan_id"])
    fake = tmp_path / "fake-pi.py"
    fake.write_text(
        "import json, pathlib\n"
        "data = json.loads(pathlib.Path('evidence.txt').read_text())\n"
        "assert [item['text'] for item in data['files']] == ['reference text', 'committed source']\n"
        "print('APPROVED\\nReviewed the scoped source.\\n\\n```findings\\n[]\\n```')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(review_runner, "_pi", lambda: [sys.executable, str(fake)])
    run = audit_plan.launch(tmp_path, plan["plan_id"])
    completed = review_runner.wait(tmp_path, run["run_id"], 10, threading.Event())
    assert (completed["kind"], completed["status"]) == ("audit", "completed")
    assert (tmp_path / completed["handoff"]).exists()
    assert review_runner.saved_run(tmp_path, run["run_id"])["plan_id"] == plan["plan_id"]


def test_repository_audit_preserves_partial_passes(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args])

    git("init")
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text("committed source", encoding="utf-8")
    git("add", "a.py", "b.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Audit")
    commit = git("rev-parse", "HEAD").decode().strip()
    monkeypatch.setattr(audit_plan, "_MAX_FILES", 1)
    monkeypatch.setattr(review_runner, "_AUDIT_BATCH_SIZE", 1)
    plan = audit_plan.prepare(tmp_path, commit, [], [], ["consistency"], "low", whole_repository=True)
    assert [item["paths"] for item in plan["passes"]] == [["a.py"], ["b.py"]]
    monkeypatch.setattr(review_runner, "_pi", lambda: [sys.executable])

    def simulate(run, cancel, command, payload, assignment):
        if '"role": "source"' in payload and '"path": "b.py"' in payload:
            raise ValueError("simulated failure")
        return "APPROVED\nFinding preserved.\n\n```findings\n[]\n```"

    monkeypatch.setattr(review_runner, "_invoke_pi", simulate)
    run = audit_plan.launch(tmp_path, plan["plan_id"])
    paused = review_runner.wait(tmp_path, run["run_id"], 10, threading.Event())
    assert (paused["status"], paused["completed_passes"]) == ("paused", 1)
    monkeypatch.delitem(review_runner._RUNS, tmp_path.resolve())
    run = audit_plan.launch(tmp_path, plan["plan_id"], resume_run_id=run["run_id"])
    result = review_runner.wait(tmp_path, run["run_id"], 10, threading.Event())
    assert (result["status"], result["completed_passes"], result["failed_passes"]) == ("partial", 1, 1)
    assert result["verdict"] == "inconclusive"
    assert result["failure_reasons"] == [{"reason": "simulated failure", "count": 1}]
    assert review_runner.recent(tmp_path)[0]["failure_reasons"] == result["failure_reasons"]
    report = (tmp_path / result["handoff"]).read_text(encoding="utf-8")
    assert "Finding preserved." in report
    assert "simulated failure" in report

    invoked = []

    def succeed(run, cancel, command, payload, assignment):
        invoked.append(payload)
        return "APPROVED\nRetry evidence.\n\n```findings\n[]\n```"

    monkeypatch.setattr(review_runner, "_invoke_pi", succeed)
    retry = audit_plan.launch(tmp_path, plan["plan_id"], retry_run_id=run["run_id"])
    result = review_runner.wait(tmp_path, retry["run_id"], 10, threading.Event())
    assert (result["status"], result["completed_passes"], result["failed_passes"]) == ("completed", 2, 0)
    assert result["retry_of"] == run["run_id"]
    assert len(invoked) == 2  # Failed source pass and consolidation only.
    assert '"path": "b.py"' in invoked[0]
    assert '"path": "a.py"' not in invoked[0]
