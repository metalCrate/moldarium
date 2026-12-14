import json

from agent_sync.core import AgentSync
from agent_sync.library_graph import build_library_graph


def test_build_library_graph_direct_and_tier0_associations(tmp_path):
    root = tmp_path / "ws"
    (root / "Docs" / "Handoffs").mkdir(parents=True)
    (root / "Docs" / "Reports").mkdir(parents=True)
    (root / "Docs" / "Reports" / "Latency.md").write_text(
        "# Latency Report\nCache latency benchmark under warm load with redis queue.\n",
        encoding="utf-8",
    )
    (root / "Docs" / "Handoffs" / "H-01.md").write_text(
        "# Handoff 01\nSee [Latency](../Reports/Latency.md), "
        "[external](https://example.com), and [escape](../../outside.md).\n"
        "Also updates `rec.cache`.\n",
        encoding="utf-8",
    )
    (root / "Docs" / "Architecture.md").write_text(
        "# Architecture\nCache latency benchmark under warm load with redis queue and worker pool.\n",
        encoding="utf-8",
    )

    with AgentSync.init(root) as sync:
        sync.put_knowledge(
            {
                "id": "rec.cache",
                "category": "decision",
                "status": "accepted",
                "statement": "Use warm in-memory cache",
                "files": ["Docs/Reports/Latency.md", "Docs/Reports/Missing.md"],
            },
            expected_revision=0,
            author_kind="user",
        )
        sync.put_knowledge(
            {
                "id": "rec.old",
                "category": "decision",
                "status": "superseded",
                "statement": "Legacy disk cache",
                "superseded_by": "rec.cache",
                "files": ["Docs/Reports/Latency.md"],
            },
            expected_revision=0,
            author_kind="user",
        )

        graph = build_library_graph(sync, root, reports=["Docs/Reports/Latency.md"])

    # JSON-serializable & deterministic.
    assert json.dumps(graph)
    by_id = {n["id"]: n for n in graph["nodes"]}
    assert by_id["record:rec.cache"]["updated_at"]
    assert isinstance(by_id["record:rec.cache"]["updated_epoch"], float)
    assert by_id["doc:Docs/Reports/Latency.md"]["updated_at"]
    assert isinstance(by_id["doc:Docs/Reports/Latency.md"]["updated_epoch"], float)
    node_ids = set(by_id)
    assert {
        "record:rec.cache",
        "record:rec.old",
        "doc:Docs/Reports/Latency.md",
        "doc:Docs/Handoffs/H-01.md",
        "doc:Docs/Architecture.md",
        "path:Docs/Reports/Missing.md",
    }.issubset(node_ids)
    # External and path-traversal markdown links are ignored.
    assert not any("outside.md" in n["id"] or "example.com" in n["id"] for n in graph["nodes"])

    direct = {(e["source"], e["target"], e["type"]) for e in graph["edges"] if e["layer"] == "direct"}
    assert ("record:rec.old", "record:rec.cache", "superseded_by") in direct
    assert ("record:rec.cache", "doc:Docs/Reports/Latency.md", "references_file") in direct
    assert ("record:rec.cache", "path:Docs/Reports/Missing.md", "references_file") in direct
    assert ("doc:Docs/Handoffs/H-01.md", "doc:Docs/Reports/Latency.md", "md_link") in direct
    assert ("doc:Docs/Handoffs/H-01.md", "record:rec.cache", "mentions_record") in direct

    assoc = [e for e in graph["edges"] if e["layer"] == "association"]
    assert assoc
    # Latency.md and Architecture.md share high-IDF lexical terms and have no direct edge.
    lexical_pairs = {
        (e["source"], e["target"]): e
        for e in assoc
        if e["method"] == "tfidf_cosine"
    }
    pair = tuple(sorted(("doc:Docs/Architecture.md", "doc:Docs/Reports/Latency.md")))
    assert pair in lexical_pairs
    assert lexical_pairs[pair]["score"] > 0.12
    assert "Shared terms:" in lexical_pairs[pair]["explanation"]


def test_build_library_graph_coreference_and_cycle_safety(tmp_path):
    root = tmp_path / "cycles"
    (root / "Docs" / "Reports").mkdir(parents=True)
    (root / "Docs" / "Reports" / "Shared.md").write_text("# Shared\nUnique alpha.", encoding="utf-8")

    with AgentSync.init(root) as sync:
        sync.put_knowledge(
            {
                "id": "a", "category": "finding", "status": "hypothesis",
                "statement": "Quantum compiler optimization",
                "files": ["Docs/Reports/Shared.md"],
            },
            expected_revision=0, author_kind="user",
        )
        sync.put_knowledge(
            {
                "id": "b", "category": "finding", "status": "hypothesis",
                "statement": "Database vacuum schedule",
                "files": ["Docs/Reports/Shared.md"],
                "contradicts": ["a"],
            },
            expected_revision=0, author_kind="user",
        )
        sync.put_knowledge(
            {
                "id": "c", "category": "finding", "status": "hypothesis",
                "statement": "Rendering shader pipeline",
                "files": ["Docs/Reports/Shared.md"],
            },
            expected_revision=0, author_kind="user",
        )
        graph = build_library_graph(sync, root, reports=["Docs/Reports/Shared.md"])
        direct_stage = build_library_graph(sync, root, reports=["Docs/Reports/Shared.md"], stage="direct")
        assoc_stage = build_library_graph(sync, root, reports=["Docs/Reports/Shared.md"], stage="associations")

    assoc = {(e["source"], e["target"]): e for e in graph["edges"] if e["layer"] == "association"}
    # (record:a, record:c) share Docs/Reports/Shared.md with no direct edge -> co_reference.
    assert ("record:a", "record:c") in assoc
    assert assoc[("record:a", "record:c")]["method"] == "adamic_adar"
    # (record:a, record:b) already have a direct contradicts edge -> excluded from associations.
    assert ("record:a", "record:b") not in assoc

    # Staged build & dynamic clusters.
    assert direct_stage["stage"] == "direct"
    assert direct_stage["clusters"] == []
    assert all(e["layer"] == "direct" for e in direct_stage["edges"])
    assert assoc_stage["stage"] == "associations"
    assert all(e["layer"] == "association" for e in assoc_stage["edges"])
    assert assoc_stage["clusters"] and assoc_stage["clusters"][0]["size"] >= 2
    assert "super_clusters" in assoc_stage and assoc_stage["super_clusters"]
