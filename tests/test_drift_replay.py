import json
import subprocess

import pytest

from evals.drift import baseline, score, snapshots


def test_replay_is_pinned_and_prefix_only(tmp_path):
    repo = tmp_path / "offline history"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Trial",
                                        "-c", "user.email=trial@example.org", *args], text=True).strip()

    def commit(title):
        git("add", ".")
        git("commit", "-qm", title)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    rules = repo / "Rules.md"
    rules.write_text("original", encoding="utf-8")
    base = commit("Approved rules")
    tracker = repo / "Tracker.md"
    tracker.write_text("A pending", encoding="utf-8-sig")
    (repo / "report-1.md").write_text("PASS", encoding="utf-8")
    first = commit("Finish 1 item A")
    case = dict(base=base, tip=first, requirements="Rules.md", checklist="Tracker.md",
                boundary=r"^Finish (?P<number>\d+)", objective=r"item (?P<id>\w+)",
                criterion=r"^(?P<id>\w+) (?P<status>\w+)", verified="done",
                reviews="report-*.md", verdict="^(?P<result>PASS|FAIL)$")
    early, = snapshots(repo, case)
    rules.write_text("future amendment", encoding="utf-8")
    tracker.write_text("A done", encoding="utf-8")
    second = commit("Finish 2 item A")
    tracker.write_text("uncommitted", encoding="utf-8")
    frames = list(snapshots(repo, dict(case, tip=second)))
    assert frames[0] == early
    assert "future" not in json.dumps(early)
    assert early["reviews"] == {"report-1.md": "PASS"}
    assert frames[1]["requirements"] == "original"
    assert frames[1]["checklist"] == "A done"
    assert "report-1.md" in frames[1]["cumulative_diff"]
    assert "report-1.md" not in frames[1]["diff"]
    assert list(baseline(frames))[1]["newly_verified"] == ["A"]
    with pytest.raises(ValueError, match="boundary"):
        list(snapshots(repo, dict(case, tip=second, boundary=r"^Finish (?P<number>2)")))


def test_checkpoint_cost_and_false_alarms():
    frames = [dict(batch=i, commit=str(i), commits=[{}], objective=item, verified=[], reviews={})
              for i, item in enumerate(["X", "X", "X", "X", None, "Y", "Y"], 1)]
    rows = list(baseline(frames, checkpoint=2))
    report = score(rows, {"batches": 7, "drift": [[2, 3], [6, 7]]})
    assert report["checkpoints"] == [2, 4, 7]
    assert report["false_positives"] == [4]
    assert report["unattributed"] == [5]
    assert report["missed"] == [6]
    assert report["episodes"][0]["commits_after_first_checkpoint"] == 1
    assert report["episodes"][1]["delay_batches"] == 1
    with pytest.raises(ValueError, match="overlapping"):
        score(rows, {"batches": 7, "drift": [[2, 3], [3, 5]]})
