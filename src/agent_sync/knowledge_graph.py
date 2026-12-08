"""Derived, read-only knowledge-record graph (TASK-032; D16, D17, D18).

A pure in-memory projection over existing knowledge records and events.
Edges come only from explicit stored fields: ``contradicts``,
``superseded_by``, ``files`` and ``system`` on records; ``invalidates``,
``changed_files`` and ``system`` on events. Nothing is written, no
database is opened, no LLM is called and no source code is parsed.

Inputs are ``KnowledgeRecord`` / ``KnowledgeRevision`` / ``Event``
instances (anything exposing ``to_json()``) or plain dicts in the same
shape. The caller decides what to project, typically every current
record (including inactive ones) plus the events::

    graph = build_graph(list_knowledge(conn, include_inactive=True), events)

Path identity (multi-worktree): ``files`` and ``changed_files`` are
project-relative paths with no worktree column. A file node is a *path*
node, never a content identity: references from different worktrees
share the node, and each reference keeps its own provenance (record
revision / event_id / author, event author). A path match is a review
signal (D18), not proof that the same content changed. Lookup
normalizes separators and case exactly like ``knowledge.py``
(``os.path.normcase``), so Windows case variants match.

Determinism: every output list is sorted and ``to_json()`` is
JSON-serializable. Duplicate record ids resolve to the highest
revision (ties: lexicographically smallest canonical JSON), duplicate
event ids to the smallest canonical JSON, so input order never changes
the output. Cycles, dangling targets and inactive records are handled
explicitly, never by raising or looping forever.
"""

from __future__ import annotations

import json
import os
import posixpath
from functools import lru_cache
from typing import Any, Iterable

from .models import INACTIVE_KNOWLEDGE_STATUSES

__all__ = ["KnowledgeGraph", "build_graph", "SCHEMA_VERSION", "PATH_IDENTITY_NOTE"]

SCHEMA_VERSION = 1
PATH_IDENTITY_NOTE = (
    "project-relative path; a match is a review signal (D18), "
    "not a cross-worktree content identity"
)


def _as_dict(item: Any, what: str) -> dict:
    if not isinstance(item, dict):
        to_json = getattr(item, "to_json", None)
        if callable(to_json):
            item = to_json()
    if not isinstance(item, dict):
        raise ValueError(f"{what} must be a dict or expose to_json()")
    return item


def _canonical(data: dict) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _norm_path(path: str) -> str:
    # Stored paths are already normalized (models._normalize_changed_path);
    # skip the relatively slow posixpath.normpath for the common clean case.
    if (
        "\\" not in path
        and "//" not in path
        and "/." not in path
        and not path.startswith("./")
        and not path.endswith("/")
    ):
        return path
    return posixpath.normpath(path.replace("\\", "/"))


@lru_cache(maxsize=16384)
def _normcase(path: str) -> str:
    """Memoized os.path.normcase (a pure function; costly on Windows)."""
    return os.path.normcase(path)


def _path_key(path: str) -> str:
    return _normcase(_norm_path(path))


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or not value:
        return []
    return sorted({item for item in value if isinstance(item, str)})


def _norm_paths(value: Any) -> list[str]:
    """Normalized display paths, deduplicated by lookup key, sorted."""
    out: dict[str, str] = {}
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item:
                display = _norm_path(item)
                key = _normcase(display)
                if key not in out or display < out[key]:
                    out[key] = display
    return sorted(out.values())


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _author(value: Any) -> dict | None:
    return dict(value) if isinstance(value, dict) else None


def _normalize_record(item: Any) -> dict:
    data = _as_dict(item, "record")
    record_id = data.get("id")
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("record id must be a non-empty string")
    status = _optional_str(data.get("status"))
    # A self-supersession (forbidden by models, possible in raw input) is
    # kept and projected as a degenerate cycle, not silently rewritten.
    superseded_by = _optional_str(data.get("superseded_by"))
    return {
        "id": record_id,
        "revision": _optional_int(data.get("revision")) or 0,
        "category": _optional_str(data.get("category")),
        "status": status,
        "active": status not in INACTIVE_KNOWLEDGE_STATUSES,
        "system": _optional_str(data.get("system")),
        "files": _norm_paths(data.get("files")),
        "contradicts": [
            t for t in _string_list(data.get("contradicts")) if t != record_id
        ],
        "superseded_by": superseded_by,
        "disputed_by": [],
        "event_id": _optional_int(data.get("event_id")),
        "timestamp": _optional_str(data.get("timestamp")),
        "author": _author(data.get("author")),
    }


def _normalize_event(item: Any) -> dict:
    data = _as_dict(item, "event")
    event_id = _optional_int(data.get("event_id"))
    if event_id is None:
        raise ValueError("event_id must be an integer")
    return {
        "event_id": event_id,
        "type": _optional_str(data.get("type")),
        "system": _optional_str(data.get("system")),
        "changed_files": _norm_paths(data.get("changed_files")),
        "invalidates": _string_list(data.get("invalidates")),
        "timestamp": _optional_str(data.get("timestamp")),
        "author": _author(data.get("author")),
    }


class KnowledgeGraph:
    """Immutable derived graph; build it with :func:`build_graph`.

    All queries are read-only and return fresh JSON-serializable
    structures. Unknown ids and paths yield empty results, never errors.
    """

    def __init__(self, records: Iterable[Any], events: Iterable[Any] = ()) -> None:
        recs: dict[str, dict] = {}
        for item in records:
            record = _normalize_record(item)
            previous = recs.get(record["id"])
            if previous is not None:
                if record["revision"] < previous["revision"]:
                    continue
                if record["revision"] == previous["revision"] and (
                    _canonical(record) >= _canonical(previous)
                ):
                    continue
            recs[record["id"]] = record
        self._records: dict[str, dict] = dict(sorted(recs.items()))

        evs: dict[int, dict] = {}
        for item in events:
            event = _normalize_event(item)
            previous = evs.get(event["event_id"])
            if previous is not None and _canonical(event) >= _canonical(previous):
                continue
            evs[event["event_id"]] = event
        self._events: dict[int, dict] = dict(sorted(evs.items()))

        # Adjacency indexes for impact queries (keys: normcase paths).
        self._file_records: dict[str, list[str]] = {}
        self._file_events: dict[str, list[int]] = {}
        self._file_display: dict[str, str] = {}
        self._system_records: dict[str, list[str]] = {}
        self._system_events: dict[str, list[int]] = {}
        file_edges: list[dict] = []
        system_edges: list[dict] = []
        for record_id, record in self._records.items():
            for path in record["files"]:
                key = _normcase(path)
                self._file_records.setdefault(key, []).append(record_id)
                if key not in self._file_display or path < self._file_display[key]:
                    self._file_display[key] = path
                file_edges.append({"record": record_id, "path": path})
            system = record["system"]
            if system is not None:
                self._system_records.setdefault(system, []).append(record_id)
                system_edges.append(
                    {"source_kind": "record", "source": record_id, "system": system}
                )
        changed_edges: list[dict] = []
        invalidates_edges: list[dict] = []
        dangling: list[dict] = []
        for event_id, event in self._events.items():
            for path in event["changed_files"]:
                key = _normcase(path)
                self._file_events.setdefault(key, []).append(event_id)
                if key not in self._file_display or path < self._file_display[key]:
                    self._file_display[key] = path
                changed_edges.append({"event_id": event_id, "path": path})
            system = event["system"]
            if system is not None:
                self._system_events.setdefault(system, []).append(event_id)
                system_edges.append(
                    {"source_kind": "event", "source": event_id, "system": system}
                )
            for target in event["invalidates"]:
                if target in self._records:
                    invalidates_edges.append({"event_id": event_id, "record": target})
                else:
                    dangling.append(
                        {
                            "kind": "invalidates",
                            "source_kind": "event",
                            "source": event_id,
                            "target": target,
                        }
                    )

        # Record-to-record edges; dangling targets are reported, not fatal.
        contradicts_edges: list[dict] = []
        superseded_edges: list[dict] = []
        self._succ: dict[str, str] = {}
        disputed: dict[str, list[str]] = {}
        pairs: set[tuple[str, str]] = set()
        for record_id, record in self._records.items():
            for target in record["contradicts"]:
                if target not in self._records:
                    dangling.append(
                        {
                            "kind": "contradicts",
                            "source_kind": "record",
                            "source": record_id,
                            "target": target,
                        }
                    )
                    continue
                contradicts_edges.append({"source": record_id, "target": target})
                if record["active"]:
                    # D17: an active record disputes its target.
                    disputed.setdefault(target, []).append(record_id)
                    if self._records[target]["active"]:
                        pairs.add(
                            (record_id, target)
                            if record_id < target
                            else (target, record_id)
                        )
            target = record["superseded_by"]
            if target is not None:
                if target in self._records:
                    superseded_edges.append({"source": record_id, "target": target})
                    self._succ[record_id] = target
                else:
                    dangling.append(
                        {
                            "kind": "superseded_by",
                            "source_kind": "record",
                            "source": record_id,
                            "target": target,
                        }
                    )
        for target, sources in disputed.items():
            self._records[target]["disputed_by"] = sources  # appended in id order

        system_edges.sort(
            key=lambda e: (e["source_kind"], str(e["source"]), e["system"])
        )
        dangling.sort(
            key=lambda d: (d["kind"], d["source_kind"], str(d["source"]), d["target"])
        )
        self._edges: dict[str, list[dict]] = {
            "contradicts": contradicts_edges,
            "superseded_by": superseded_edges,
            "files": file_edges,
            "system": system_edges,
            "invalidates": invalidates_edges,
            "changed_files": changed_edges,
        }
        self._conflict_pairs = [{"a": a, "b": b} for a, b in sorted(pairs)]
        self._dangling: list[dict] = dangling
        self._chains: list[dict] = self._build_chains()

    # -- supersession chains ------------------------------------------------

    def _walk(self, start: str) -> dict:
        """Follow ``superseded_by`` from ``start``; stop at end, gap or cycle."""
        chain: list[str] = []
        seen: set[str] = set()
        node = start
        dangling_target = None
        cycle = False
        while node not in seen:
            seen.add(node)
            chain.append(node)
            successor = self._succ.get(node)
            if successor is None:
                declared = self._records[node]["superseded_by"]
                if declared is not None:
                    dangling_target = declared
                break
            node = successor
        else:
            cycle = True
        return {"records": chain, "cycle": cycle, "dangling_target": dangling_target}

    def _build_chains(self) -> list[dict]:
        # Participants include records whose declared target is missing:
        # they form a one-record chain ending in a dangling target.
        declared = {
            rid
            for rid, record in self._records.items()
            if record["superseded_by"] is not None
        }
        targets = set(self._succ.values())
        heads = sorted(rid for rid in declared if rid not in targets)
        visited: set[str] = set()
        chains: list[dict] = []
        for head in heads:
            chain = self._walk(head)
            visited.update(chain["records"])
            chains.append(chain)
        # Whatever is left is a pure cycle component (every node is a target).
        for start in sorted((declared | targets) - visited):
            if start in visited:
                continue
            chain = self._walk(start)
            visited.update(chain["records"])
            chains.append(chain)
        chains.sort(key=lambda c: c["records"][0])
        return chains

    # -- queries -------------------------------------------------------------

    def conflict_pairs(self) -> list[dict]:
        """Active/active contradiction pairs, each once, ``a`` < ``b``."""
        return [dict(pair) for pair in self._conflict_pairs]

    def supersession_chains(self) -> list[dict]:
        """All maximal ``superseded_by`` chains, sorted by first record id."""
        return [dict(c, records=list(c["records"])) for c in self._chains]

    def supersession_chain(self, record_id: str) -> dict:
        """Chain starting at ``record_id``; empty when the id is unknown."""
        if record_id not in self._records:
            return {"records": [], "cycle": False, "dangling_target": None}
        return self._walk(record_id)

    def _record_provenance(self, record_id: str) -> dict:
        record = self._records[record_id]
        return {
            "id": record_id,
            "status": record["status"],
            "active": record["active"],
            "revision": record["revision"],
            "event_id": record["event_id"],
            "timestamp": record["timestamp"],
            "author": _author(record["author"]),
        }

    def _event_provenance(self, event_id: int) -> dict:
        event = self._events[event_id]
        return {
            "event_id": event_id,
            "type": event["type"],
            "timestamp": event["timestamp"],
            "author": _author(event["author"]),
        }

    def file_impact(self, path: str) -> dict:
        """Records naming ``path`` in ``files`` and events changing it.

        Every hit carries its own provenance; the shared path node never
        asserts that two worktrees changed the same content.
        """
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string")
        key = _path_key(path)
        return {
            "path": self._file_display.get(key, _norm_path(path)),
            "path_identity": PATH_IDENTITY_NOTE,
            "records": [
                self._record_provenance(rid)
                for rid in self._file_records.get(key, [])
            ],
            "events": [
                self._event_provenance(eid)
                for eid in self._file_events.get(key, [])
            ],
        }

    def system_impact(self, system: str) -> dict:
        """Records and events naming ``system`` (exact string match)."""
        if not isinstance(system, str):
            raise ValueError("system must be a string")
        return {
            "system": system,
            "records": [
                self._record_provenance(rid)
                for rid in self._system_records.get(system, [])
            ],
            "events": [
                self._event_provenance(eid)
                for eid in self._system_events.get(system, [])
            ],
        }

    def counts(self) -> dict:
        return {
            "records": len(self._records),
            "active_records": sum(r["active"] for r in self._records.values()),
            "events": len(self._events),
            "files": len(self._file_display),
            "systems": len(set(self._system_records) | set(self._system_events)),
            "edges": sum(len(group) for group in self._edges.values()),
            "conflict_pairs": len(self._conflict_pairs),
            "supersession_chains": len(self._chains),
            "dangling": len(self._dangling),
        }

    def to_json(self) -> dict:
        """Deterministic, JSON-serializable projection of the whole graph."""
        records = []
        for record in self._records.values():
            records.append(
                {
                    **record,
                    "files": list(record["files"]),
                    "contradicts": list(record["contradicts"]),
                    "disputed_by": list(record["disputed_by"]),
                    "author": _author(record["author"]),
                }
            )
        events = []
        for event in self._events.values():
            events.append(
                {
                    **event,
                    "changed_files": list(event["changed_files"]),
                    "invalidates": list(event["invalidates"]),
                    "author": _author(event["author"]),
                }
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "path_identity": PATH_IDENTITY_NOTE,
            "nodes": {
                "records": records,
                "events": events,
                "files": sorted(self._file_display.values()),
                "systems": sorted(set(self._system_records) | set(self._system_events)),
            },
            "edges": {
                kind: [dict(edge) for edge in group]
                for kind, group in self._edges.items()
            },
            "conflict_pairs": self.conflict_pairs(),
            "supersession_chains": self.supersession_chains(),
            "dangling": [dict(d) for d in self._dangling],
            "counts": self.counts(),
        }


def build_graph(
    records: Iterable[Any], events: Iterable[Any] = ()
) -> KnowledgeGraph:
    """Project records and events into a derived, read-only graph.

    Accepts dataclasses with ``to_json()`` (``KnowledgeRecord``,
    ``KnowledgeRevision``, ``Event``) or plain dicts in that shape.
    Inactive records stay in the graph, marked ``active: false``.
    """
    return KnowledgeGraph(records, events)
