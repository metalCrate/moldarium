from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
from threading import Thread
import types

import pytest

from agent_sync import cli, embeddings
from agent_sync.core import AgentSync
from agent_sync.errors import UsageError, ValidationError
from agent_sync.library_graph import build_library_graph


def _fake_embedder(texts):
    # Deterministic 3D vectors separating "cache/latency" from "audio/remix".
    out = []
    for text in texts:
        low = text.casefold()
        if "cache" in low or "latency" in low or "memory" in low:
            out.append([1.0, 0.2, 0.0])
        elif "audio" in low or "remix" in low:
            out.append([0.0, 0.1, 1.0])
        else:
            out.append([0.1, 1.0, 0.1])
    return out


def test_chunk_markdown_splits_sections_and_preserves_headings():
    text = "# Main Title\nIntro.\n\n## Caching\nCache details.\n\n## Audio\nAudio details.\n"
    chunks = embeddings.chunk_markdown("Main Title", text, max_chars=200)
    headings = [h for _, h, _ in chunks]
    assert headings == ["Main Title", "Caching", "Audio"]


def test_incremental_embeddings_and_maxsim_graph_integration(tmp_path):
    root = tmp_path / "ws"
    (root / "Docs" / "Reports").mkdir(parents=True)
    report = root / "Docs" / "Reports" / "Perf.md"
    report.write_text("# Perf\n\n## Cache Warmup\nWarm memory latency drops sharply.\n", encoding="utf-8")

    with AgentSync.init(root) as sync:
        sync.put_knowledge(
            {
                "id": "rec.cache",
                "category": "finding",
                "status": "hypothesis",
                "statement": "In-memory cache reduces p95 latency",
            },
            expected_revision=0,
            author_kind="user",
        )
        sync.put_knowledge(
            {
                "id": "rec.audio",
                "category": "finding",
                "status": "hypothesis",
                "statement": "Audio remix separation uses stems",
            },
            expected_revision=0,
            author_kind="user",
        )

        # First run embeds all chunks.
        stats1 = embeddings.index_embeddings(
            sync, root, provider="hf-local", model="test-model", embed_fn=_fake_embedder,
        )
        assert stats1["embedded"] == stats1["total_chunks"]
        assert stats1["cached"] == 0

        # Second run with no changes caches everything.
        stats2 = embeddings.index_embeddings(
            sync, root, provider="hf-local", model="test-model", embed_fn=_fake_embedder,
        )
        assert stats2["embedded"] == 0
        assert stats2["cached"] == stats1["total_chunks"]

        graph = build_library_graph(sync, root, reports=["Docs/Reports/Perf.md"])
        embed_edges = [
            e for e in graph["edges"]
            if e["layer"] == "association" and e["method"] == "embedding_cosine"
        ]
        pair = tuple(sorted(("record:rec.cache", "doc:Docs/Reports/Perf.md")))
        matching = [e for e in embed_edges if (e["source"], e["target"]) == pair]
        assert matching
        assert matching[0]["score"] > 0.9
        assert "Cache Warmup" in matching[0]["explanation"]


def test_loopback_provider_rejects_remote_urls_and_calls_local_server():
    with pytest.raises(ValidationError):
        embeddings.embed_texts(["hello"], provider="loopback", endpoint="https://example.com/api/embed")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            vecs = [[0.5, 0.5] for _ in body["input"]]
            out = json.dumps({"embeddings": vecs}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    with HTTPServer(("127.0.0.1", 0), _Handler) as srv:
        t = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02})
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/api/embed"
            vecs = embeddings.embed_texts(["one", "two"], provider="loopback", endpoint=url)
            assert vecs == [[0.5, 0.5], [0.5, 0.5]]
        finally:
            srv.shutdown()
            t.join()


def test_cli_index_embed_flag_invokes_embeddings(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    root = tmp_path / "cli-embed"
    with AgentSync.init(root):
        pass
    monkeypatch.chdir(root)
    called = []
    monkeypatch.setattr(
        embeddings,
        "index_embeddings",
        lambda sync, r, **kw: called.append(kw) or {
            "model": "BAAI/bge-small-en-v1.5",
            "provider": kw["provider"],
            "total_chunks": 3,
            "embedded": 3,
            "cached": 0,
            "pruned": 0,
            "db_path": str(root / ".agent-sync" / "runtime" / "embeddings.db"),
        },
    )
    rc = cli.moldarium_main(["index", "--embed", "--json"])
    assert rc == 0
    assert called and called[0]["provider"] == "hf-local"
    assert called[0]["allow_download"] is False


def test_cli_index_embed_allow_download_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("MOLDARIUM_AUTO_REGISTER", "off")
    root = tmp_path / "cli-embed-download"
    with AgentSync.init(root):
        pass
    monkeypatch.chdir(root)
    called = []
    monkeypatch.setattr(
        embeddings,
        "index_embeddings",
        lambda sync, r, **kw: called.append(kw) or {
            "model": "BAAI/bge-small-en-v1.5",
            "provider": kw["provider"],
            "total_chunks": 1,
            "embedded": 1,
            "cached": 0,
            "pruned": 0,
            "db_path": str(root / ".agent-sync" / "runtime" / "embeddings.db"),
        },
    )
    rc = cli.moldarium_main(["index", "--embed", "--allow-download", "--json"])
    assert rc == 0
    assert called[0]["allow_download"] is True


def test_cli_embeddings_fetch_allows_download(monkeypatch):
    called = []
    monkeypatch.setattr(
        embeddings,
        "embed_texts",
        lambda texts, **kw: called.append((texts, kw)) or [[0.1, 0.2]],
    )
    assert cli.moldarium_main(["embeddings", "fetch", "--model", "m", "--json"]) == 0
    assert called[0][1]["provider"] == "hf-local"
    assert called[0][1]["model"] == "m"
    assert called[0][1]["allow_download"] is True


def _fake_fastembed(monkeypatch, seen):
    class FakeTextEmbedding:
        def __init__(self, **kwargs):
            seen.append((kwargs, os.environ.get("HF_HUB_OFFLINE")))

        def embed(self, texts):
            return [[0.1, 0.2] for _ in texts]

    module = types.ModuleType("fastembed")
    module.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", module)


def test_hf_local_is_offline_by_default_and_download_is_explicit(monkeypatch):
    seen = []
    _fake_fastembed(monkeypatch, seen)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    assert embeddings.embed_texts(["x"], provider="hf-local") == [[0.1, 0.2]]
    assert seen[-1][0]["local_files_only"] is True
    assert seen[-1][1] == "1"
    assert "HF_HUB_OFFLINE" not in os.environ
    assert embeddings.embed_texts(
        ["x"], provider="hf-local", allow_download=True
    ) == [[0.1, 0.2]]
    assert "local_files_only" not in seen[-1][0]


def test_hf_local_uncached_model_returns_usage_error(monkeypatch):
    class FailingTextEmbedding:
        def __init__(self, **kwargs):
            raise OSError("not in cache")

    module = types.ModuleType("fastembed")
    module.TextEmbedding = FailingTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", module)
    with pytest.raises(UsageError, match="model not cached.*moldarium embeddings fetch"):
        embeddings.embed_texts(["x"], provider="hf-local")
