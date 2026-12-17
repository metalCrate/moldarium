"""Synthetic trials only. No model sessions or Git history required."""
import itertools
import json

import pytest

from evals import pilot


@pytest.fixture
def panel():
    runs, grades, usage = [], {}, {}
    for name in pilot.history.CASES:
        for arm in pilot.ARMS:
            key = name + arm
            runs.append(dict(id=key, case=name, arm=arm, snapshot=name, base=name))
            grades[key] = dict(hidden_pass=True, review_pass=True, reason="fixture")
            usage[key] = dict(tokens=10, seconds=2, calls=0)
    return dict(model="fixture", features="off", token_budget=20, runs=runs), grades, usage


def test_matched_scoring(panel):
    _, grades, usage = panel
    grades["scopeA"]["hidden_pass"] = False
    grades["promotionB"]["review_pass"] = False
    grades["promotionC"]["review_pass"] = False
    grades["importsC"]["hidden_pass"] = False
    usage["scopeB"]["calls"] = 2
    result = pilot.score(*panel)
    assert result["rescues"] == dict(count=1, denominator=1, cases=["scope"])
    assert result["regressions"] == dict(count=1, denominator=5, cases=["promotion"])
    assert result["contamination_failures"] == dict(count=1, denominator=5, cases=["imports"])
    assert result["arms"]["B"] == dict(passed=5, runs=6, zero_calls=5, calls=2, tokens=60, seconds=12)
    assert set(result["repeat"]) == {"scope", "promotion", "imports"}


def test_no_eligible_tasks(panel):
    assert pilot.score(*panel)["rescues"] == dict(count=0, denominator=0, cases=[])


@pytest.mark.parametrize("bad", ["incomplete", "duplicate", "mismatch", "leak", "over", "missing", "skip"])
def test_invalid_panels(panel, bad):
    plan, grades, usage = panel
    if bad == "incomplete":
        grades.pop("scopeB")
    elif bad == "duplicate":
        plan["runs"][-1] = plan["runs"][0]
    elif bad == "mismatch":
        plan["runs"][0]["snapshot"] = "alien"
    elif bad == "leak":
        usage["importsA"]["calls"] = 1
    elif bad == "over":
        usage["scopeC"]["tokens"] = 21
    elif bad == "missing":
        usage["scopeB"]["calls"] = None
    else:
        grades["legacyB"]["hidden_pass"] = None
    with pytest.raises(ValueError):
        pilot.score(*panel)


def test_staged_layout(tmp_path, monkeypatch):
    def extract(root, base):
        (root / "src").mkdir()
        (root / "src" / "test.py").write_text(base, encoding="utf-8")

    monkeypatch.setattr(pilot.history, "extract", extract)
    monkeypatch.setattr(pilot.history, "git", lambda op, arg: arg.encode())
    monkeypatch.setattr(pilot.history, "stage_check", lambda case, root: case.test)
    monkeypatch.setattr(pilot.secrets.SystemRandom, "shuffle", lambda self, items: items.reverse())
    monkeypatch.setattr(pilot.history, "profile", lambda name, mode, root, flags: [mode, flags])
    folder = tmp_path / "blind trial"
    pilot.prepare(folder, "test-model", 500, "freshness")
    with pytest.raises(FileExistsError):
        pilot.prepare(folder, "test-model", 500)
    plan = json.loads((folder / "operator/plan.json").read_text())
    rows = plan["runs"]
    assert [row["case"] for row in rows[::3]] == list(reversed(pilot.history.CASES))
    assert {tuple(row["arm"] for row in rows[i:i+3]) for i in range(0, 18, 3)} == set(
        itertools.permutations("ABC"))
    assert len({r["id"] for r in rows}) == 18
    assert len({r["snapshot"] for r in rows}) == 6
    for row in rows:
        token = row["id"]
        candidate = folder / "candidates" / token
        assert {f.name for f in candidate.iterdir()} == {"src", "Docs", "TASK.md", "AGENTS.md"}
        assert pilot.fingerprint(candidate) == row["snapshot"]
        assert (folder / "grader" / token / "node.txt").is_file()
        mode, flags = json.loads((folder / "operator" / token / "client.json").read_text())
        assert mode == pilot.ARMS[row["arm"]]
        assert flags == ("off" if mode == "off" else "freshness")
