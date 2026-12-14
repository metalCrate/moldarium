"""Read-only hybrid knowledge graph: direct edges + Tier-0 associations."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
import os
import posixpath
import re
from pathlib import Path
from typing import Any

from .embeddings import read_embedding_associations
from .knowledge_index import classify_doc_kind, list_workspace_docs
from .models import INACTIVE_KNOWLEDGE_STATUSES

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_BACKTICK_RE = re.compile(r"`([A-Za-z0-9][A-Za-z0-9._:/-]{1,120})`")
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,40}")
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "did",
    "do", "does", "for", "from", "had", "has", "have", "how", "if", "in",
    "into", "is", "it", "its", "may", "not", "of", "on", "or", "our", "should",
    "so", "such", "that", "the", "their", "there", "these", "they", "this",
    "to", "use", "used", "using", "was", "we", "were", "what", "when",
    "where", "which", "who", "why", "will", "with", "would", "you", "your",
})
_LABEL_NOISE = frozenset({
    "docs", "doc", "handoff", "handoffs", "task", "tasks", "report", "reports",
    "test", "tests", "pytest", "passed", "skipped", "failed", "file", "files",
    "json", "src", "agent_sync", "moldarium", "agentsync", "md", "py", "js",
})
_LABEL_WORD_RE = re.compile(r"[a-z][a-z0-9-]{2,24}")
_MAX_DOC_BYTES = 32 * 1024


def _norm_rel(path: str) -> str:
    return posixpath.normpath(path.replace("\\", "/")).lstrip("/")


def _path_key(path: str) -> str:
    return os.path.normcase(_norm_rel(path))


def _tokenize(text: str) -> list[str]:
    return [
        tok for tok in _TOKEN_RE.findall(text.casefold())
        if len(tok) >= 3 and tok not in _STOPWORDS and not tok.isdigit()
    ]


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round(dt.timestamp(), 3)
    except ValueError:
        return None


def _file_times(path: Path) -> tuple[str | None, float | None]:
    try:
        mtime = path.stat().st_mtime
        iso = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")
        return iso, round(mtime, 3)
    except OSError:
        return None, None
def _read_doc_prefix(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_DOC_BYTES)
        return raw.decode("utf-8-sig", errors="ignore")
    except (OSError, RuntimeError):
        return ""


def _resolve_md_link(source_rel: str, raw_target: str) -> str | None:
    target = raw_target.strip().strip("<>")
    if not target or target.startswith("#") or "://" in target or target.startswith("mailto:"):
        return None
    target = target.split("#", 1)[0].split("?", 1)[0]
    if not target:
        return None
    base = posixpath.dirname(_norm_rel(source_rel))
    joined = posixpath.normpath(posixpath.join(base, target.replace("\\", "/")))
    if joined == "." or joined.startswith("..") or posixpath.isabs(joined):
        return None
    return joined


def _louvain_pass(
    adj: dict[str, dict[str, float]],
    k_deg: dict[str, float],
    total_w: float,
    *,
    resolution: float = 1.0,
    max_passes: int = 15,
) -> dict[str, str]:
    m2 = 2.0 * total_w
    node_order = sorted(adj)
    comm: dict[str, str] = {nid: nid for nid in node_order}
    tot: dict[str, float] = {nid: k_deg[nid] for nid in node_order}

    for _ in range(max_passes):
        moved = False
        for u in node_order:
            ku = k_deg[u]
            cur_c = comm[u]
            neigh_w: dict[str, float] = defaultdict(float)
            for v, w in adj[u].items():
                if v != u:
                    neigh_w[comm[v]] += w

            tot[cur_c] -= ku
            cur_in = neigh_w.get(cur_c, 0.0)
            best_c = cur_c
            best_gain = 0.0

            for cand_c in sorted(neigh_w):
                if cand_c == cur_c:
                    continue
                gain = (neigh_w[cand_c] - cur_in) - resolution * (ku * (tot[cand_c] - tot[cur_c])) / m2
                if gain > best_gain + 1e-6:
                    best_gain = gain
                    best_c = cand_c

            comm[u] = best_c
            tot[best_c] += ku
            if best_c != cur_c:
                moved = True
        if not moved:
            break
    return comm


def _name_group(
    members: list[str],
    nodes: dict[str, dict[str, Any]],
    tf_by_node: dict[str, Counter[str]],
    idf: dict[str, float],
) -> str:
    term_scores: Counter[str] = Counter()
    for nid in members:
        counts = tf_by_node.get(nid)
        if not counts:
            continue
        for raw_term, cnt in counts.items():
            term_idf = idf.get(raw_term)
            if not term_idf:
                continue
            for word in _LABEL_WORD_RE.findall(raw_term):
                if word in _STOPWORDS or word in _LABEL_NOISE or word.isdigit():
                    continue
                term_scores[word] += (1.0 + math.log(cnt)) * term_idf
    top_terms = [t for t, _ in term_scores.most_common(3)]
    if top_terms:
        return " · ".join(top_terms[:2]).title()
    return nodes[members[0]]["label"][:24]


def _detect_clusters(
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    tf_by_node: dict[str, Counter[str]],
    idf: dict[str, float],
    *,
    max_passes: int = 15,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """2-level hierarchical Louvain clustering (sub-groups + super-groups)."""
    adj: dict[str, dict[str, float]] = defaultdict(dict)
    k_deg: dict[str, float] = defaultdict(float)
    total_w = 0.0
    for edge in edges:
        u, v = edge["source"], edge["target"]
        if u == v or u not in nodes or v not in nodes:
            continue
        if edge["layer"] == "direct":
            w = 1.0
        elif edge.get("method") == "embedding_cosine":
            w = 0.7 * float(edge.get("score", 0.5))
        else:
            w = 0.4 * float(edge.get("score", 0.3))
        if w <= 0.0:
            continue
        adj[u][v] = adj[u].get(v, 0.0) + w
        adj[v][u] = adj[v].get(u, 0.0) + w
        k_deg[u] += w
        k_deg[v] += w
        total_w += w

    if total_w <= 0.0:
        return [], []

    # Level 1: fine-grained sub-groups.
    comm1 = _louvain_pass(adj, k_deg, total_w, resolution=1.0, max_passes=max_passes)
    members1: dict[str, list[str]] = defaultdict(list)
    for nid, c in comm1.items():
        members1[c].append(nid)

    groups1 = [sorted(m) for m in members1.values() if len(m) >= 2]
    groups1.sort(key=lambda m: (-len(m), m[0]))

    sub_id_by_comm: dict[str, str] = {}
    clusters: list[dict[str, Any]] = []
    for idx, members in enumerate(groups1):
        cid = f"cluster-{idx}"
        sub_id_by_comm[comm1[members[0]]] = cid
        clusters.append({
            "id": cid,
            "label": _name_group(members, nodes, tf_by_node, idf),
            "members": members,
            "size": len(members),
        })

    # Level 2: contract Level-1 communities into super-nodes and cluster again.
    s_adj: dict[str, dict[str, float]] = defaultdict(dict)
    s_deg: dict[str, float] = defaultdict(float)
    for u, nbrs in adj.items():
        cu = comm1[u]
        for v, w in nbrs.items():
            cv = comm1[v]
            s_adj[cu][cv] = s_adj[cu].get(cv, 0.0) + w
            s_deg[cu] += w

    comm2 = _louvain_pass(s_adj, s_deg, total_w, resolution=0.85, max_passes=max_passes)
    super_members: dict[str, list[str]] = defaultdict(list)
    super_subs: dict[str, set[str]] = defaultdict(set)
    for nid, c1 in comm1.items():
        c2 = comm2[c1]
        super_members[c2].append(nid)
        if c1 in sub_id_by_comm:
            super_subs[c2].add(sub_id_by_comm[c1])

    groups2 = [sorted(m) for m in super_members.values() if len(m) >= 2]
    groups2.sort(key=lambda m: (-len(m), m[0]))

    super_clusters: list[dict[str, Any]] = []
    for idx, members in enumerate(groups2):
        c2 = comm2[comm1[members[0]]]
        super_clusters.append({
            "id": f"super-{idx}",
            "label": _name_group(members, nodes, tf_by_node, idf),
            "members": members,
            "subgroups": sorted(super_subs.get(c2, set())),
            "size": len(members),
        })
    return clusters, super_clusters


def build_library_graph(
    sync,
    root: Path,
    *,
    reports: list[str] | None = None,
    max_assoc_per_node: int = 5,
    min_assoc_score: float = 0.12,
    stage: str = "all",
    include_experimental_nli: bool = False,
) -> dict[str, Any]:
    """Build a deterministic hybrid graph over records and workspace documents.

    ``stage`` may be ``'direct'`` (fast nodes + direct edges only),
    ``'associations'`` (associations + dynamic clusters), or ``'all'``.
    """
    if stage not in ("direct", "associations", "all"):
        raise ValueError("stage must be 'direct', 'associations', or 'all'")
    resolved_root = Path(root).resolve()
    records = sync.list_knowledge(include_inactive=True)
    docs = list_workspace_docs(resolved_root)
    doc_by_key: dict[str, dict] = {_path_key(doc["path"]): doc for doc in docs}
    if reports:
        for rel in reports:
            key = _path_key(rel)
            if key not in doc_by_key:
                entry = {"path": rel, "title": Path(rel).name, "doc_kind": "report"}
                docs.append(entry)
                doc_by_key[key] = entry

    nodes: dict[str, dict[str, Any]] = {}
    record_ids = {rec.id for rec in records}
    text_by_node: dict[str, str] = {}

    for rec in records:
        nid = f"record:{rec.id}"
        nodes[nid] = {
            "id": nid,
            "kind": "record",
            "key": rec.id,
            "label": rec.statement,
            "category": rec.category,
            "status": rec.status,
            "revision": rec.revision,
            "system": rec.system,
            "inactive": rec.status in INACTIVE_KNOWLEDGE_STATUSES,
            "updated_at": rec.timestamp,
            "updated_epoch": _parse_iso_epoch(rec.timestamp),
        }
        parts = [rec.id, rec.statement, rec.rationale or "", *rec.evidence]
        text_by_node[nid] = "\n".join(parts)

    doc_texts: dict[str, str] = {}
    for doc in docs:
        nid = f"doc:{doc['path']}"
        full_path = resolved_root / Path(doc["path"])
        updated_at, updated_epoch = _file_times(full_path)
        nodes[nid] = {
            "id": nid,
            "kind": "doc",
            "key": doc["path"],
            "label": doc["title"] or Path(doc["path"]).name,
            "doc_kind": doc["doc_kind"],
            "inactive": False,
            "updated_at": updated_at,
            "updated_epoch": updated_epoch,
        }
        if doc["path"].lower().endswith((".md", ".markdown", ".txt")):
            body = _read_doc_prefix(full_path)
            doc_texts[doc["path"]] = body
            text_by_node[nid] = f"{doc['title']}\n{body}"
        else:
            text_by_node[nid] = doc["title"]

    direct_edges: list[dict[str, Any]] = []
    seen_direct: set[tuple[str, str, str]] = set()
    undirected_neighbors: dict[str, set[str]] = defaultdict(set)

    def add_direct(src: str, dst: str, rel_type: str, provenance: str) -> None:
        if src == dst:
            return
        key = (src, dst, rel_type)
        if key in seen_direct:
            return
        seen_direct.add(key)
        direct_edges.append({
            "source": src,
            "target": dst,
            "layer": "direct",
            "type": rel_type,
            "provenance": provenance,
        })
        undirected_neighbors[src].add(dst)
        undirected_neighbors[dst].add(src)

    for rec in records:
        src = f"record:{rec.id}"
        for target_id in rec.contradicts:
            dst = f"record:{target_id}"
            if dst not in nodes:
                nodes[dst] = {
                    "id": dst, "kind": "record", "key": target_id,
                    "label": target_id, "status": "missing", "inactive": True,
                }
            add_direct(src, dst, "contradicts", f"{rec.id} r{rec.revision}")
        if rec.superseded_by:
            dst = f"record:{rec.superseded_by}"
            if dst not in nodes:
                nodes[dst] = {
                    "id": dst, "kind": "record", "key": rec.superseded_by,
                    "label": rec.superseded_by, "status": "missing", "inactive": True,
                }
            add_direct(src, dst, "superseded_by", f"{rec.id} r{rec.revision}")
        for raw_path in rec.files:
            norm = _norm_rel(raw_path)
            doc = doc_by_key.get(_path_key(norm))
            if doc is not None:
                dst = f"doc:{doc['path']}"
            else:
                dst = f"path:{norm}"
                if dst not in nodes:
                    nodes[dst] = {
                        "id": dst, "kind": "path", "key": norm,
                        "label": Path(norm).name or norm, "inactive": False,
                    }
            add_direct(src, dst, "references_file", f"{rec.id} r{rec.revision}")

    # Deterministic links extracted from Markdown documents.
    for doc in docs:
        body = doc_texts.get(doc["path"])
        if not body:
            continue
        src = f"doc:{doc['path']}"
        for match in _MD_LINK_RE.finditer(body):
            resolved = _resolve_md_link(doc["path"], match.group(1))
            if not resolved:
                continue
            target_doc = doc_by_key.get(_path_key(resolved))
            if target_doc is not None:
                add_direct(src, f"doc:{target_doc['path']}", "md_link", doc["path"])
        for match in _BACKTICK_RE.finditer(body):
            token = match.group(1)
            if token in record_ids:
                add_direct(src, f"record:{token}", "mentions_record", doc["path"])

    sorted_nodes = [nodes[k] for k in sorted(nodes)]
    sorted_direct = sorted(direct_edges, key=lambda e: (e["source"], e["target"], e["type"]))

    if stage == "direct":
        return {
            "stage": "direct",
            "nodes": sorted_nodes,
            "edges": sorted_direct,
            "clusters": [],
            "stats": {
                "node_count": len(sorted_nodes),
                "direct_edges": len(sorted_direct),
                "association_edges": 0,
                "cluster_count": 0,
            },
        }

    # Tier-0 Associations: (1) Adamic-Adar co-reference, (2) TF-IDF lexical cosine.
    assoc_candidates: dict[tuple[str, str], dict[str, Any]] = {}

    # 1. Co-reference (Adamic-Adar over shared direct neighbors).
    for shared, neighbors in undirected_neighbors.items():
        deg = len(neighbors)
        if deg < 2:
            continue
        weight = 1.0 / math.log(1.0 + deg)
        ordered = sorted(neighbors)
        for i, u in enumerate(ordered):
            for v in ordered[i + 1:]:
                pair = (u, v)
                entry = assoc_candidates.setdefault(pair, {"aa": 0.0, "shared": []})
                entry["aa"] += weight
                entry["shared"].append(nodes[shared]["key"])

    # 2. TF-IDF cosine similarity over workspace text.
    tf_by_node: dict[str, Counter[str]] = {}
    df: Counter[str] = Counter()
    for nid, text in text_by_node.items():
        tokens = _tokenize(text)
        if not tokens:
            continue
        counts = Counter(tokens)
        tf_by_node[nid] = counts
        df.update(counts.keys())

    n_docs = max(1, len(tf_by_node))
    idf = {term: math.log((1.0 + n_docs) / (1.0 + freq)) + 1.0 for term, freq in df.items() if freq >= 2}
    vectors: dict[str, dict[str, float]] = {}
    postings: dict[str, list[str]] = defaultdict(list)

    for nid, counts in tf_by_node.items():
        vec: dict[str, float] = {}
        norm_sq = 0.0
        for term, cnt in counts.items():
            term_idf = idf.get(term)
            if term_idf is None:
                continue
            w = (1.0 + math.log(cnt)) * term_idf
            vec[term] = w
            norm_sq += w * w
        if norm_sq > 0.0:
            inv = 1.0 / math.sqrt(norm_sq)
            for term in vec:
                vec[term] *= inv
                postings[term].append(nid)
            vectors[nid] = vec

    dot_scores: dict[tuple[str, str], float] = defaultdict(float)
    for term, nids in postings.items():
        if len(nids) < 2 or len(nids) > max(40, int(0.6 * n_docs)):
            continue
        ordered = sorted(nids)
        for i, u in enumerate(ordered):
            wu = vectors[u][term]
            vu = vectors[u]
            for v in ordered[i + 1:]:
                dot_scores[(u, v)] += wu * vectors[v][term]

    # Combine & sparsify associations (skip pairs that already have a direct edge).
    direct_pairs = {
        (min(e["source"], e["target"]), max(e["source"], e["target"]))
        for e in direct_edges
    }
    raw_assoc: list[dict[str, Any]] = []
    all_pairs = set(assoc_candidates.keys()) | set(dot_scores.keys())

    for pair in sorted(all_pairs):
        if pair in direct_pairs:
            continue
        u, v = pair
        aa_info = assoc_candidates.get(pair)
        cos = min(1.0, dot_scores.get(pair, 0.0))
        aa_score = min(1.0, (aa_info["aa"] / 1.5)) if aa_info else 0.0

        if aa_score >= cos and aa_score >= min_assoc_score:
            shared_names = ", ".join(aa_info["shared"][:3])
            raw_assoc.append({
                "source": u,
                "target": v,
                "layer": "association",
                "type": "co_reference",
                "method": "adamic_adar",
                "score": round(aa_score, 3),
                "explanation": f"Co-referenced via: {shared_names}",
            })
        elif cos >= min_assoc_score:
            shared_terms = sorted(
                (set(vectors[u]) & set(vectors[v])),
                key=lambda t: -(vectors[u][t] * vectors[v][t]),
            )[:4]
            raw_assoc.append({
                "source": u,
                "target": v,
                "layer": "association",
                "type": "lexical",
                "method": "tfidf_cosine",
                "score": round(cos, 3),
                "explanation": "Shared terms: " + ", ".join(shared_terms),
            })

    # Top-k per node degree cap for association edges (keeps graph readable).
    embed_edges = read_embedding_associations(
        sync,
        min_score=max(min_assoc_score, 0.35),
        max_per_node=max_assoc_per_node,
        exclude_pairs=direct_pairs,
    )
    visible_nodes = set(nodes)
    embed_edges = [
        e for e in embed_edges
        if e["source"] in visible_nodes and e["target"] in visible_nodes
    ]
    embed_pairs = {(e["source"], e["target"]) for e in embed_edges}

    raw_assoc = [
        e for e in raw_assoc
        if (e["source"], e["target"]) not in embed_pairs
    ]
    raw_assoc.sort(key=lambda e: (-e["score"], e["source"], e["target"]))
    assoc_edges: list[dict[str, Any]] = list(embed_edges)
    deg_count: Counter[str] = Counter()
    for edge in embed_edges:
        deg_count[edge["source"]] += 1
        deg_count[edge["target"]] += 1
    for edge in raw_assoc:
        if deg_count[edge["source"]] >= max_assoc_per_node or deg_count[edge["target"]] >= max_assoc_per_node:
            continue
        assoc_edges.append(edge)
        deg_count[edge["source"]] += 1
        deg_count[edge["target"]] += 1

    # Add cached NLI contradiction / corroboration edges above noise threshold (0.70).
    from .nli import read_cached_nli

    nli_data = read_cached_nli(sync, resolved_root) if include_experimental_nli else {}
    for pair in nli_data.get("pairs", []):
        u, v = pair["source"], pair["target"]
        if u not in visible_nodes or v not in visible_nodes:
            continue
        lbl = pair["label"]
        if lbl == "contradiction" and pair["contradiction"] >= 0.70:
            assoc_edges.append({
                "source": u,
                "target": v,
                "layer": "association",
                "type": "nli_contradiction",
                "method": "nli",
                "score": round(pair["contradiction"], 3),
                "explanation": f"Experimental NLI conflict candidate ({pair['contradiction']:.0%} model score): {pair['excerpt_a'][:80]} ↔ {pair['excerpt_b'][:80]}",
            })
        elif lbl == "entailment" and pair["entailment"] >= 0.70:
            assoc_edges.append({
                "source": u,
                "target": v,
                "layer": "association",
                "type": "nli_corroboration",
                "method": "nli",
                "score": round(pair["entailment"], 3),
                "explanation": f"Experimental NLI support candidate ({pair['entailment']:.0%} model score): {pair['excerpt_a'][:80]} ↔ {pair['excerpt_b'][:80]}",
            })

    all_edges = sorted_direct + assoc_edges
    clusters, super_clusters = _detect_clusters(nodes, all_edges, tf_by_node, idf)

    if stage == "associations":
        return {
            "stage": "associations",
            "edges": assoc_edges,
            "clusters": clusters,
            "super_clusters": super_clusters,
            "stats": {
                "node_count": len(sorted_nodes),
                "direct_edges": len(sorted_direct),
                "association_edges": len(assoc_edges),
                "cluster_count": len(clusters),
                "super_cluster_count": len(super_clusters),
            },
        }

    return {
        "stage": "all",
        "nodes": sorted_nodes,
        "edges": all_edges,
        "clusters": clusters,
        "super_clusters": super_clusters,
        "stats": {
            "node_count": len(sorted_nodes),
            "direct_edges": len(sorted_direct),
            "association_edges": len(assoc_edges),
            "cluster_count": len(clusters),
            "super_cluster_count": len(super_clusters),
        },
    }
