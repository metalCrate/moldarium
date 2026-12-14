import pytest

from agent_sync import nli
from agent_sync.core import AgentSync
from agent_sync.errors import UsageError


def test_extract_claim_prefers_conclusion_section():
    text = (
        "# Audio Study\nIntroductory background text.\n\n"
        "## Conclusion\nKeep sub-bass mono below 120 Hz for club playback.\n\n"
        "## References\n[1] Example\n"
    )
    assert nli.extract_claim("Audio Study", text) == "Keep sub-bass mono below 120 Hz for club playback."


def test_check_research_conflicts_skips_task_specs_on_project_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    proj = tmp_path / "my-app"
    (proj / "Docs" / "Tasks").mkdir(parents=True)
    (proj / "Docs" / "Handoffs").mkdir(parents=True)
    (proj / "Docs" / "Tasks" / "T-01.md").write_text(
        "# Task 01\n\n## Conclusion\nLegacy audio pipeline.\n", encoding="utf-8",
    )
    (proj / "Docs" / "Handoffs" / "H-01.md").write_text(
        "# Handoff 01\n\n## Conclusion\nNew audio pipeline.\n", encoding="utf-8",
    )
    (proj / "Docs" / "Handoffs" / "H-02.md").write_text(
        "# Handoff 02\n\n## Conclusion\nAvoid legacy audio pipeline.\n", encoding="utf-8",
    )
    with AgentSync.init(proj) as sync:
        res = nli.check_research_conflicts(
            sync,
            proj,
            score_fn=lambda pairs: [
                {"label": "contradiction", "contradiction": 0.88, "entailment": 0.04, "neutral": 0.08}
                for _ in pairs
            ],
        )
    assert all("Docs/Tasks/" not in p["source"] and "Docs/Tasks/" not in p["target"] for p in res["pairs"])


def test_check_research_conflicts_scores_and_caches_pairs(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    res = tmp_path / "research"
    (res / "Docs" / "Reports").mkdir(parents=True)
    (res / "Docs" / "Reports" / "A.md").write_text(
        "# Study A\n\n## Conclusion\nAlways mono sum sub-bass frequencies below 120 Hz.\n",
        encoding="utf-8",
    )
    (res / "Docs" / "Reports" / "B.md").write_text(
        "# Study B\n\n## Verdict\nNever mono sum sub-bass frequencies below 120 Hz.\n",
        encoding="utf-8",
    )

    calls = []

    def fake_scorer(pairs):
        calls.append(pairs)
        return [
            {"label": "contradiction", "contradiction": 0.91, "entailment": 0.03, "neutral": 0.06}
            for _ in pairs
        ]

    with AgentSync.init(res) as sync:
        first = nli.check_research_conflicts(sync, res, score_fn=fake_scorer)
        assert first["scored_new"] == 1
        assert first["cached"] == 0
        assert first["pairs"][0]["label"] == "contradiction"
        assert first["pairs"][0]["contradiction"] == 0.91

        second = nli.check_research_conflicts(sync, res, score_fn=fake_scorer)
        assert second["scored_new"] == 0
        assert second["cached"] == 1
        assert len(calls) == 1

        from agent_sync.library_graph import build_library_graph

        graph = build_library_graph(sync, res, stage="associations")
        assert all(e.get("method") != "nli" for e in graph["edges"])
        graph = build_library_graph(sync, res, stage="associations", include_experimental_nli=True)
        nli_edges = [e for e in graph["edges"] if e.get("method") == "nli"]
        assert len(nli_edges) == 1
        assert nli_edges[0]["type"] == "nli_contradiction"
        assert nli_edges[0]["score"] == 0.91
