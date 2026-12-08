"""Derived read-only knowledge graph (TASK-032) — acceptance criteria 1-3.

Pure in-memory tests: no database, no subprocesses. The benchmark builds
a 10,000-record synthetic store and asserts the < 100 ms target from the
task (best of three runs to absorb scheduler noise on loaded machines).
"""

from __future__ import annotations

import json
import os
import random
import time

import pytest

from agent_sync.knowledge_graph import (
    PATH_IDENTITY_NOTE,
    SCHEMA_VERSION,
    KnowledgeGraph,
    build_graph,
)
from agent_sync.models import Author, Event, KnowledgeRecord, KnowledgeRevision

TS = "2026-12-08T00:00:00Z"


def rec(record_id: str, **overrides) -> dict:
    base = {
        "id": record_id,
        "revision": 1,
        "category": "finding",
        "statement": "a statement",
        "status": "hypothesis",
        "system": None,
        "files": [],
        "contradicts": [],
        "superseded_by": None,
        "event_id": 1,
        "timestamp": TS,
        "author": {"kind": "user", "provider": None, "model": None, "session_id": None},
    }
    base.update(overrides)
    return base


def ev(event_id: int, **overrides) -> dict:
    base = {
        "event_id": event_id,
        "type": "implementation_changed",
        "system": None,
        "changed_files": [],
        "invalidates": [],
        "timestamp": TS,
        "author": {"kind": "user", "provider": None, "model": None, "session_id": None},
    }
    base.update(overrides)
    return base


def agent_author(session_id: str) -> dict:
    return {
        "kind": "agent",
        "provider": "anthropic",
        "model": "opus",
        "session_id": session_id,
    }


# ---------------------------------------------------------------------------
# Acceptance 1: deterministic graph from records and events
# ---------------------------------------------------------------------------


class TestBuild:
    def test_empty_graph(self):
        graph = build_graph([], [])
        data = graph.to_json()
        assert data["schema_version"] == SCHEMA_VERSION
        assert data["counts"]["records"] == 0
        assert data["nodes"] == {
            "records": [],
            "events": [],
            "files": [],
            "systems": [],
        }
        assert all(group == [] for group in data["edges"].values())
        json.dumps(data)  # serializable

    def test_accepts_dataclasses(self):
        revision = KnowledgeRevision(
            id="graph.a",
            revision=2,
            category="decision",
            statement="s",
            status="accepted",
            system="auth",
            rationale=None,
            evidence=[],
            files=["src/a.py"],
            contradicts=["graph.b"],
            superseded_by=None,
            author=Author(kind="user"),
            timestamp=TS,
            event_id=3,
        )
        record = KnowledgeRecord.from_revision(revision, [], [])
        other = KnowledgeRecord.from_revision(
            KnowledgeRevision(
                id="graph.b",
                revision=1,
                category="finding",
                statement="t",
                status="hypothesis",
                system=None,
                rationale=None,
                evidence=[],
                files=[],
                contradicts=[],
                superseded_by=None,
                author=Author(kind="user"),
                timestamp=TS,
                event_id=4,
            ),
            [],
            [],
        )
        event = Event(
            event_id=5,
            timestamp=TS,
            type="implementation_changed",
            author=Author(kind="agent", session_id="s1"),
            summary="changed a",
            changed_files=["src/a.py"],
        )
        graph = build_graph([record, other], [event])
        assert graph.conflict_pairs() == [{"a": "graph.a", "b": "graph.b"}]
        impact = graph.file_impact("src/a.py")
        assert [r["id"] for r in impact["records"]] == ["graph.a"]
        assert [e["event_id"] for e in impact["events"]] == [5]
        assert impact["events"][0]["author"]["session_id"] == "s1"

    def test_rejects_malformed_items(self):
        with pytest.raises(ValueError):
            build_graph([{"no_id": True}])
        with pytest.raises(ValueError):
            build_graph([], [{"event_id": "five"}])
        with pytest.raises(ValueError):
            build_graph([42])

    def test_duplicate_record_keeps_highest_revision(self):
        graph = build_graph(
            [rec("dup", revision=1, statement="old"), rec("dup", revision=3, statement="new")]
        )
        data = graph.to_json()
        assert data["counts"]["records"] == 1
        assert data["nodes"]["records"][0]["revision"] == 3

    def test_output_independent_of_input_order(self):
        records = [
            rec("order.a", files=["src/a.py"], contradicts=["order.b"]),
            rec("order.b", files=["src/b.py"], system="auth"),
            rec("order.c", status="superseded", superseded_by="order.a"),
            rec("dup", revision=1, statement="one"),
            rec("dup", revision=1, statement="two"),  # tie: canonical JSON wins
        ]
        events = [
            ev(2, changed_files=["src/a.py"], invalidates=["order.b"]),
            ev(1, system="auth"),
            ev(2, changed_files=["src/a.py"], invalidates=["order.b"]),
        ]
        expected = json.dumps(build_graph(records, events).to_json(), sort_keys=True)
        shuffled_records = list(records)
        shuffled_events = list(events)
        rng = random.Random(42)
        for _ in range(5):
            rng.shuffle(shuffled_records)
            rng.shuffle(shuffled_events)
            actual = json.dumps(
                build_graph(shuffled_records, shuffled_events).to_json(),
                sort_keys=True,
            )
            assert actual == expected

    def test_to_json_does_not_alias_internals(self):
        graph = build_graph([rec("alias.a", files=["src/a.py"])])
        data = graph.to_json()
        data["nodes"]["records"][0]["files"].append("src/evil.py")
        data["edges"]["files"].clear()
        assert graph.file_impact("src/a.py")["records"]
        assert graph.file_impact("src/evil.py")["records"] == []
        assert graph.to_json()["edges"]["files"]

    def test_every_record_appears_in_nodes(self):
        records = [rec(f"all.r{i}") for i in range(50)]
        records.append(rec("all.inactive", status="invalidated"))
        graph = build_graph(records)
        data = graph.to_json()
        ids = [r["id"] for r in data["nodes"]["records"]]
        assert ids == sorted(r["id"] for r in records)
        assert len(ids) == len(set(ids))
        assert data["counts"]["records"] == 51
        assert data["counts"]["active_records"] == 50


# ---------------------------------------------------------------------------
# Acceptance 1: contradiction pairs A <-> B (D17 semantics)
# ---------------------------------------------------------------------------


class TestContradictions:
    def test_pair_reported_once_and_sorted(self):
        graph = build_graph(
            [
                rec("c.b", contradicts=["c.a"]),
                rec("c.a", contradicts=["c.b"]),
                rec("c.c", contradicts=["c.a"]),
            ]
        )
        assert graph.conflict_pairs() == [
            {"a": "c.a", "b": "c.b"},
            {"a": "c.a", "b": "c.c"},
        ]
        # Both directed edges remain visible with their provenance.
        edges = graph.to_json()["edges"]["contradicts"]
        assert {"source": "c.a", "target": "c.b"} in edges
        assert {"source": "c.b", "target": "c.a"} in edges

    def test_inactive_source_does_not_dispute(self):
        graph = build_graph(
            [
                rec("d.a"),
                rec(
                    "d.old",
                    status="superseded",
                    superseded_by="d.a",
                    contradicts=["d.a"],
                ),
            ]
        )
        assert graph.conflict_pairs() == []
        data = graph.to_json()
        target = next(r for r in data["nodes"]["records"] if r["id"] == "d.a")
        assert target["disputed_by"] == []
        # The stored edge is still projected; only the derived pair is gated.
        assert data["edges"]["contradicts"] == [
            {"source": "d.old", "target": "d.a"}
        ]

    def test_active_source_disputes_inactive_target(self):
        # D17: disputed while an ACTIVE record lists it; target status is
        # irrelevant for disputed_by, but a conflict pair needs two actives.
        graph = build_graph(
            [
                rec("e.dead", status="invalidated"),
                rec("e.live", contradicts=["e.dead"]),
            ]
        )
        assert graph.conflict_pairs() == []
        data = graph.to_json()
        dead = next(r for r in data["nodes"]["records"] if r["id"] == "e.dead")
        assert dead["disputed_by"] == ["e.live"]
        assert dead["active"] is False

    def test_dangling_contradicts_target(self):
        graph = build_graph([rec("f.a", contradicts=["f.missing"])])
        assert graph.conflict_pairs() == []
        data = graph.to_json()
        assert data["edges"]["contradicts"] == []
        assert data["dangling"] == [
            {
                "kind": "contradicts",
                "source_kind": "record",
                "source": "f.a",
                "target": "f.missing",
            }
        ]

    def test_self_contradiction_is_ignored(self):
        graph = build_graph([rec("g.a", contradicts=["g.a"])])
        assert graph.conflict_pairs() == []
        assert graph.to_json()["edges"]["contradicts"] == []
        assert graph.to_json()["dangling"] == []


# ---------------------------------------------------------------------------
# Acceptance 1/2: supersession chains, cycles, dangling targets
# ---------------------------------------------------------------------------


class TestSupersession:
    def test_chain_r1_r2_r3(self):
        graph = build_graph(
            [
                rec("s.r1", status="superseded", superseded_by="s.r2"),
                rec("s.r2", status="superseded", superseded_by="s.r3"),
                rec("s.r3", status="accepted"),
            ]
        )
        assert graph.supersession_chains() == [
            {
                "records": ["s.r1", "s.r2", "s.r3"],
                "cycle": False,
                "dangling_target": None,
            }
        ]
        assert graph.supersession_chain("s.r1")["records"] == [
            "s.r1",
            "s.r2",
            "s.r3",
        ]
        # A query from the middle walks forward only.
        assert graph.supersession_chain("s.r2")["records"] == ["s.r2", "s.r3"]
        assert graph.to_json()["edges"]["superseded_by"] == [
            {"source": "s.r1", "target": "s.r2"},
            {"source": "s.r2", "target": "s.r3"},
        ]

    def test_two_node_cycle_terminates(self):
        graph = build_graph(
            [
                rec("y.a", status="superseded", superseded_by="y.b"),
                rec("y.b", status="superseded", superseded_by="y.a"),
            ]
        )
        chains = graph.supersession_chains()
        assert len(chains) == 1
        assert chains[0]["cycle"] is True
        assert chains[0]["records"] == ["y.a", "y.b"]
        assert graph.supersession_chain("y.b")["cycle"] is True

    def test_chain_leading_into_cycle(self):
        graph = build_graph(
            [
                rec("z.head", status="superseded", superseded_by="z.a"),
                rec("z.a", status="superseded", superseded_by="z.b"),
                rec("z.b", status="superseded", superseded_by="z.a"),
            ]
        )
        chains = graph.supersession_chains()
        assert chains == [
            {
                "records": ["z.head", "z.a", "z.b"],
                "cycle": True,
                "dangling_target": None,
            }
        ]

    def test_self_supersession_is_a_graceful_cycle(self):
        graph = build_graph([rec("self.a", status="superseded", superseded_by="self.a")])
        chains = graph.supersession_chains()
        assert chains == [
            {"records": ["self.a"], "cycle": True, "dangling_target": None}
        ]

    def test_dangling_superseded_by(self):
        graph = build_graph(
            [rec("t.r1", status="superseded", superseded_by="t.gone")]
        )
        assert graph.supersession_chains() == [
            {
                "records": ["t.r1"],
                "cycle": False,
                "dangling_target": "t.gone",
            }
        ]
        assert graph.to_json()["dangling"] == [
            {
                "kind": "superseded_by",
                "source_kind": "record",
                "source": "t.r1",
                "target": "t.gone",
            }
        ]

    def test_unknown_record_query_is_empty(self):
        graph = build_graph([rec("u.a")])
        assert graph.supersession_chain("u.nope") == {
            "records": [],
            "cycle": False,
            "dangling_target": None,
        }

    def test_chains_sorted_by_first_id(self):
        graph = build_graph(
            [
                rec("m.b1", status="superseded", superseded_by="m.b2"),
                rec("m.b2"),
                rec("m.a1", status="superseded", superseded_by="m.a2"),
                rec("m.a2"),
            ]
        )
        chains = graph.supersession_chains()
        assert [c["records"][0] for c in chains] == ["m.a1", "m.b1"]


# ---------------------------------------------------------------------------
# Acceptance 1/2: file and system impact, invalidates, provenance
# ---------------------------------------------------------------------------


class TestImpact:
    def test_file_impact_records_and_events(self):
        graph = build_graph(
            [
                rec("i.a", files=["src/a.py"], revision=2, event_id=7),
                rec("i.b", files=["src/b.py"]),
            ],
            [
                ev(9, changed_files=["src/a.py"], author=agent_author("s9")),
                ev(10, changed_files=["src/b.py"]),
            ],
        )
        impact = graph.file_impact("src/a.py")
        assert impact["path"] == "src/a.py"
        assert impact["path_identity"] == PATH_IDENTITY_NOTE
        assert [r["id"] for r in impact["records"]] == ["i.a"]
        assert impact["records"][0]["revision"] == 2
        assert impact["records"][0]["event_id"] == 7
        assert [e["event_id"] for e in impact["events"]] == [9]
        assert impact["events"][0]["author"]["session_id"] == "s9"

    def test_file_impact_normalizes_separators(self):
        graph = build_graph(
            [rec("n.a", files=["src/sub/a.py"])],
            [ev(1, changed_files=["src/sub/a.py"])],
        )
        impact = graph.file_impact("src\\sub\\a.py")
        assert [r["id"] for r in impact["records"]] == ["n.a"]
        assert [e["event_id"] for e in impact["events"]] == [1]
        assert graph.file_impact("./src//sub/a.py")["records"]

    @pytest.mark.skipif(
        os.path.normcase("A") == "A", reason="case-sensitive path matching"
    )
    def test_file_impact_case_variants_match_on_windows(self):
        graph = build_graph([rec("w.a", files=["SRC/A.py"])])
        assert [r["id"] for r in graph.file_impact("src/a.py")["records"]] == ["w.a"]

    def test_unknown_path_is_empty_not_an_error(self):
        graph = build_graph([rec("p.a", files=["src/a.py"])])
        impact = graph.file_impact("src/unknown.py")
        assert impact["records"] == []
        assert impact["events"] == []
        assert impact["path"] == "src/unknown.py"

    def test_system_impact(self):
        graph = build_graph(
            [
                rec("y.a", system="auth"),
                rec("y.b", system="billing"),
                rec("y.c", system=None),
            ],
            [ev(3, system="auth"), ev(4, system="billing")],
        )
        impact = graph.system_impact("auth")
        assert [r["id"] for r in impact["records"]] == ["y.a"]
        assert [e["event_id"] for e in impact["events"]] == [3]
        assert graph.system_impact("nope")["records"] == []
        edges = graph.to_json()["edges"]["system"]
        assert {"source_kind": "record", "source": "y.a", "system": "auth"} in edges
        assert {"source_kind": "event", "source": 3, "system": "auth"} in edges

    def test_invalidates_edges_and_dangling(self):
        graph = build_graph(
            [rec("v.a")],
            [ev(8, invalidates=["v.a", "v.gone"])],
        )
        data = graph.to_json()
        assert data["edges"]["invalidates"] == [{"event_id": 8, "record": "v.a"}]
        assert data["dangling"] == [
            {
                "kind": "invalidates",
                "source_kind": "event",
                "source": 8,
                "target": "v.gone",
            }
        ]

    def test_multi_worktree_provenance_is_preserved(self):
        # The shared DB has no worktree column: two sessions in different
        # worktrees report the same relative path. The graph must keep both
        # provenances and never claim they are the same content change.
        graph = build_graph(
            [rec("mw.a", files=["src/shared.py"], event_id=1)],
            [
                ev(2, changed_files=["src/shared.py"], author=agent_author("worktree-1")),
                ev(3, changed_files=["src/shared.py"], author=agent_author("worktree-2")),
            ],
        )
        impact = graph.file_impact("src/shared.py")
        assert impact["path_identity"] == PATH_IDENTITY_NOTE
        sessions = [e["author"]["session_id"] for e in impact["events"]]
        assert sessions == ["worktree-1", "worktree-2"]
        assert impact["records"][0]["event_id"] == 1
        data = graph.to_json()
        assert data["path_identity"] == PATH_IDENTITY_NOTE
        assert data["nodes"]["files"] == ["src/shared.py"]

    def test_inactive_records_stay_queryable(self):
        graph = build_graph(
            [
                rec("q.old", status="superseded", superseded_by="q.new", files=["src/a.py"]),
                rec("q.new", status="accepted", files=["src/a.py"]),
                rec("q.bad", status="invalidated", files=["src/a.py"]),
            ]
        )
        impact = graph.file_impact("src/a.py")
        assert [r["id"] for r in impact["records"]] == ["q.bad", "q.new", "q.old"]
        assert [r["active"] for r in impact["records"]] == [False, True, False]


# ---------------------------------------------------------------------------
# Acceptance 3: 10,000-record synthetic benchmark < 100 ms
# ---------------------------------------------------------------------------


def synthetic_store(n_records: int = 10_000, n_events: int = 1_000):
    records = []
    for i in range(n_records):
        record_id = f"bench.rec-{i:05d}"
        overrides = {
            "files": [f"src/mod{i % 50}/file{i % 7}.py"],
            "system": f"sys{i % 20}",
            "event_id": i + 1,
        }
        if i % 5 == 0:
            overrides["contradicts"] = [f"bench.rec-{(i + 7) % n_records:05d}"]
        if i % 10 == 0 and i + 1 < n_records:
            overrides["status"] = "superseded"
            overrides["superseded_by"] = f"bench.rec-{i + 1:05d}"
        records.append(rec(record_id, **overrides))
    events = [
        ev(
            n_records + j + 1,
            changed_files=[f"src/mod{j % 50}/file{j % 7}.py"],
            invalidates=[f"bench.rec-{j % n_records:05d}"],
            system=f"sys{j % 20}",
        )
        for j in range(n_events)
    ]
    return records, events


class TestBenchmark:
    def test_10k_records_build_under_100ms(self):
        records, events = synthetic_store()
        durations = []
        for _ in range(3):
            start = time.perf_counter()
            graph = build_graph(records, events)
            durations.append(time.perf_counter() - start)
        best = min(durations)
        assert best < 0.1, f"build took {best * 1000:.1f} ms (best of 3)"

        counts = graph.counts()
        assert counts["records"] == 10_000
        assert counts["events"] == 1_000
        assert counts["dangling"] == 0
        # Every active record appears; no duplicate ids.
        data = graph.to_json()
        ids = [r["id"] for r in data["nodes"]["records"]]
        assert len(ids) == len(set(ids)) == 10_000
        json.dumps(data)  # fully JSON-serializable

        # Queries stay bounded on the same store.
        start = time.perf_counter()
        assert graph.file_impact("src/mod3/file4.py")["records"]
        assert graph.system_impact("sys7")["records"]
        assert graph.supersession_chain("bench.rec-00000")["records"]
        assert graph.conflict_pairs()
        assert time.perf_counter() - start < 0.1

    def test_benchmark_graph_is_deterministic(self):
        records, events = synthetic_store(n_records=500, n_events=50)
        first = json.dumps(build_graph(records, events).to_json(), sort_keys=True)
        rng = random.Random(7)
        rng.shuffle(records)
        rng.shuffle(events)
        second = json.dumps(build_graph(records, events).to_json(), sort_keys=True)
        assert first == second

    def test_large_cycle_terminates(self):
        n = 2_000
        records = [
            rec(
                f"cyc.r-{i:05d}",
                status="superseded",
                superseded_by=f"cyc.r-{(i + 1) % n:05d}",
            )
            for i in range(n)
        ]
        start = time.perf_counter()
        graph = build_graph(records)
        chains = graph.supersession_chains()
        assert time.perf_counter() - start < 1.0
        assert len(chains) == 1
        assert chains[0]["cycle"] is True
        assert len(chains[0]["records"]) == n


class TestPublicSurface:
    def test_build_graph_returns_knowledge_graph(self):
        assert isinstance(build_graph([]), KnowledgeGraph)

    def test_counts_match_nodes_and_edges(self):
        graph = build_graph(
            [rec("cnt.a", files=["src/a.py"], system="auth", contradicts=["cnt.b"]),
             rec("cnt.b")],
            [ev(2, changed_files=["src/a.py"], system="auth", invalidates=["cnt.a"])],
        )
        data = graph.to_json()
        counts = data["counts"]
        assert counts["records"] == len(data["nodes"]["records"])
        assert counts["events"] == len(data["nodes"]["events"])
        assert counts["files"] == len(data["nodes"]["files"])
        assert counts["systems"] == len(data["nodes"]["systems"])
        assert counts["edges"] == sum(len(g) for g in data["edges"].values())
        assert counts["conflict_pairs"] == len(data["conflict_pairs"])
        assert counts["supersession_chains"] == len(data["supersession_chains"])
        assert counts["dangling"] == len(data["dangling"])
