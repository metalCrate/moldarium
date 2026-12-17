import contextlib
import os
import sys
import types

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


def test_available_nli_backend_checks_installed_specs_without_importing(monkeypatch):
    for name in ("torch", "transformers"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    seen = []

    def fake_find_spec(name):
        seen.append(name)
        return object()

    monkeypatch.setattr(nli, "find_spec", fake_find_spec)
    assert nli.available_nli_backend() == "transformers"
    assert set(seen) == {"torch", "transformers"}

    def missing_torch(name):
        return None if name == "torch" else object()

    monkeypatch.setattr(nli, "find_spec", missing_torch)
    assert nli.available_nli_backend() is None


def test_score_with_transformers_defaults_to_local_only(monkeypatch):
    seen = []

    class FakeTokenizer:
        @staticmethod
        def from_pretrained(model, **kwargs):
            seen.append(("tokenizer", kwargs, os.environ.get("HF_HUB_OFFLINE")))
            return lambda *args, **kw: {}

    class FakeModel:
        def __init__(self):
            self.config = types.SimpleNamespace(
                id2label={0: "contradiction", 1: "entailment", 2: "neutral"}
            )

        def eval(self):
            return self

        def __call__(self, **inputs):
            return types.SimpleNamespace(logits=[[0.1, 0.2, 0.7]])

    class FakeAutoModel:
        @staticmethod
        def from_pretrained(model, **kwargs):
            seen.append(("model", kwargs, os.environ.get("HF_HUB_OFFLINE")))
            return FakeModel()

    class Softmax:
        def tolist(self):
            return [[0.1, 0.2, 0.7]]

    fake_torch = types.ModuleType("torch")
    fake_torch.no_grad = lambda: contextlib.nullcontext()
    fake_torch.softmax = lambda logits, dim=-1: Softmax()
    fake_transformers = types.ModuleType("transformers")
    fake_transformers.AutoTokenizer = types.SimpleNamespace(
        from_pretrained=FakeTokenizer.from_pretrained
    )
    fake_transformers.AutoModelForSequenceClassification = types.SimpleNamespace(
        from_pretrained=FakeAutoModel.from_pretrained
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)

    result = nli._score_with_transformers([("a", "b")], "test-model")
    assert result[0]["label"] == "neutral"
    assert seen and all(item[1].get("local_files_only") is True for item in seen)
    assert all(item[2] == "1" for item in seen)
    seen.clear()
    nli._score_with_transformers([("a", "b")], "test-model", allow_download=True)
    assert seen and all("local_files_only" not in item[1] for item in seen)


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
