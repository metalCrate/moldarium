"""On-demand local NLI contradiction & entailment checker for research workspaces."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from importlib.util import find_spec
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Callable

from . import embeddings, library_graph, workspace_registry
from .errors import UsageError
from .knowledge_index import _iter_docs, classify_doc_kind

DEFAULT_NLI_MODEL = "cross-encoder/nli-deberta-v3-small"
_CONCLUSION_RE = re.compile(
    r"^#{1,3}\s+(?:conclusion|conclusions|verdict|summary|key\s+takeaways?|recommendation|findings)\b.*$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^#{1,3}\s+")


def is_research_workspace(root: Path) -> bool:
    resolved = Path(root).resolve()
    if resolved.name.casefold() == "research":
        return True
    try:
        config = json.loads((resolved / ".agent-sync" / "config.json").read_text(encoding="utf-8-sig"))
        if config.get("moldarium", {}).get("workspace_type") == "research":
            return True
    except (OSError, ValueError):
        pass
    for ws in workspace_registry.load_workspaces():
        try:
            if ws.path.resolve() == resolved and ws.workspace_type == "research":
                return True
        except OSError:
            continue
    return False


def available_nli_backend() -> str | None:
    """Report whether the optional backend is installed without importing it.

    Importing torch/transformers is expensive enough to stall read-only status
    requests, so only inspect module availability here.
    """
    def installed(name: str) -> bool:
        if name in sys.modules:
            return sys.modules[name] is not None
        try:
            return find_spec(name) is not None
        except (ImportError, ValueError):
            return False

    return "transformers" if installed("transformers") and installed("torch") else None


def extract_claim(title: str, text: str, *, max_chars: int = 480) -> str:
    """Extract the conclusion/verdict/summary section, or leading body text."""
    lines = text.splitlines()
    captured: list[str] = []
    in_section = False
    for line in lines:
        stripped = line.strip()
        if not in_section:
            if _CONCLUSION_RE.match(stripped):
                in_section = True
            continue
        if _HEADING_RE.match(stripped) and captured:
            break
        if stripped:
            captured.append(stripped)
        if sum(len(s) for s in captured) >= max_chars:
            break

    if not captured:
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            captured.append(stripped)
            if sum(len(s) for s in captured) >= max_chars:
                break

    claim = " ".join(captured).strip() or title
    if len(claim) > max_chars:
        claim = claim[:max_chars].rsplit(" ", 1)[0] + "…"
    return claim


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _open_nli_cache(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS nli_cache ("
        "model_id TEXT NOT NULL, pair_key TEXT NOT NULL, "
        "digest_a TEXT NOT NULL, digest_b TEXT NOT NULL, "
        "label TEXT NOT NULL, contradiction REAL NOT NULL, "
        "entailment REAL NOT NULL, neutral REAL NOT NULL, "
        "excerpt_a TEXT NOT NULL, excerpt_b TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, "
        "PRIMARY KEY (model_id, pair_key))"
    )
    return conn


def _score_with_transformers(
    pairs: list[tuple[str, str]],
    model_name: str,
    *,
    allow_download: bool = False,
) -> list[dict[str, Any]]:
    try:
        import torch  # type: ignore[import-not-found]
        from transformers import AutoModelForSequenceClassification, AutoTokenizer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise UsageError(
            "Local NLI requires 'transformers' and 'torch' installed in this Python environment."
        ) from exc

    def load() -> tuple[Any, Any]:
        if allow_download:
            tokenizer = AutoTokenizer.from_pretrained(model_name)
            model = AutoModelForSequenceClassification.from_pretrained(model_name)
        else:
            tokenizer = AutoTokenizer.from_pretrained(
                model_name, local_files_only=True
            )
            model = AutoModelForSequenceClassification.from_pretrained(
                model_name, local_files_only=True
            )
        return tokenizer, model

    try:
        if allow_download:
            tokenizer, model = load()
        else:
            with embeddings._offline_hf_env():
                tokenizer, model = load()
    except Exception as exc:
        if not allow_download:
            raise UsageError(embeddings.MODEL_NOT_CACHED) from exc
        raise UsageError(f"NLI model failed: {exc}") from exc
    model.eval()
    id2label = {int(k): str(v).lower() for k, v in model.config.id2label.items()}

    results: list[dict[str, Any]] = []
    batch_size = 8
    with torch.no_grad():
        for start in range(0, len(pairs), batch_size):
            batch = pairs[start:start + batch_size]
            inputs = tokenizer(
                [a for a, _ in batch],
                [b for _, b in batch],
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            )
            logits = model(**inputs).logits
            probs = torch.softmax(logits, dim=-1).tolist()
            for row in probs:
                scores = {"contradiction": 0.0, "entailment": 0.0, "neutral": 0.0}
                for idx, val in enumerate(row):
                    lbl = id2label.get(idx, "neutral")
                    if "contradict" in lbl:
                        scores["contradiction"] = float(val)
                    elif "entail" in lbl:
                        scores["entailment"] = float(val)
                    else:
                        scores["neutral"] = float(val)
                best_label = max(scores, key=lambda k: scores[k])
                results.append({
                    "label": best_label,
                    "contradiction": round(scores["contradiction"], 4),
                    "entailment": round(scores["entailment"], 4),
                    "neutral": round(scores["neutral"], 4),
                })
    return results


def _workspace_claims(sync, root: Path) -> dict[str, dict[str, str]]:
    claims: dict[str, dict[str, str]] = {}
    for rec in sync.list_knowledge(include_inactive=False):
        text = rec.statement if not rec.rationale else f"{rec.statement} {rec.rationale}"
        claim = extract_claim(rec.id, text)
        claims[f"record:{rec.id}"] = {
            "title": rec.statement[:80],
            "claim": claim,
            "digest": _text_digest(claim),
        }
    for rel, title, text in _iter_docs(root):
        if classify_doc_kind(rel) == "task":
            continue
        claim = extract_claim(title, text)
        claims[f"doc:{rel}"] = {
            "title": title or Path(rel).name,
            "claim": claim,
            "digest": _text_digest(claim),
        }
    return claims


def read_cached_nli(sync, root: Path, *, model: str = DEFAULT_NLI_MODEL) -> dict[str, Any]:
    """Read-only NLI cache status and previously scored pairs."""
    research = is_research_workspace(root)
    backend = available_nli_backend()
    db_path = embeddings.embeddings_path(sync)
    if not db_path.is_file():
        return {
            "is_research": research,
            "backend": backend,
            "model": model,
            "pairs": [],
        }
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {"is_research": research, "backend": backend, "model": model, "pairs": []}
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nli_cache'"
        ).fetchone()
        if not has_table:
            return {"is_research": research, "backend": backend, "model": model, "pairs": []}
        rows = conn.execute(
            "SELECT pair_key, label, contradiction, entailment, neutral, excerpt_a, excerpt_b, updated_at "
            "FROM nli_cache WHERE model_id = ? "
            "ORDER BY CASE label WHEN 'contradiction' THEN 0 WHEN 'entailment' THEN 1 ELSE 2 END, "
            "contradiction DESC, pair_key ASC",
            (model,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()

    pairs = []
    for row in rows:
        src, _, dst = row["pair_key"].partition("|")
        pairs.append({
            "source": src,
            "target": dst,
            "label": row["label"],
            "contradiction": row["contradiction"],
            "entailment": row["entailment"],
            "neutral": row["neutral"],
            "excerpt_a": row["excerpt_a"],
            "excerpt_b": row["excerpt_b"],
            "updated_at": row["updated_at"],
        })
    return {"is_research": research, "backend": backend, "model": model, "pairs": pairs}


def check_research_conflicts(
    sync,
    root: Path,
    *,
    model: str = DEFAULT_NLI_MODEL,
    max_pairs: int = 25,
    score_fn: Callable[[list[tuple[str, str]]], list[dict[str, Any]]] | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Run on-demand NLI scoring over top candidate pairs in a workspace."""
    resolved = Path(root).resolve()

    claims = _workspace_claims(sync, resolved)
    # Candidate pairs: prefer semantic embedding edges, fall back to Tier-0 graph associations.
    candidates = embeddings.read_embedding_associations(sync, min_score=0.55, max_per_node=5)
    if not candidates:
        graph = library_graph.build_library_graph(sync, resolved, min_assoc_score=0.20, stage="associations")
        candidates = [e for e in graph["edges"] if e["layer"] == "association"]

    pair_items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for edge in sorted(candidates, key=lambda e: -float(e.get("score", 0.0))):
        u, v = sorted((edge["source"], edge["target"]))
        if u not in claims or v not in claims:
            continue
        key = f"{u}|{v}"
        if key in seen:
            continue
        seen.add(key)
        pair_items.append({
            "pair_key": key,
            "source": u,
            "target": v,
            "source_title": claims[u]["title"],
            "target_title": claims[v]["title"],
            "cosine": edge.get("score"),
            "claim_a": claims[u]["claim"],
            "claim_b": claims[v]["claim"],
            "digest_a": claims[u]["digest"],
            "digest_b": claims[v]["digest"],
        })
        if len(pair_items) >= max_pairs:
            break

    db_path = embeddings.embeddings_path(sync)
    conn = _open_nli_cache(db_path)
    try:
        cached = {
            row["pair_key"]: dict(row)
            for row in conn.execute("SELECT * FROM nli_cache WHERE model_id = ?", (model,))
        }
        to_score = [
            item for item in pair_items
            if (
                item["pair_key"] not in cached
                or cached[item["pair_key"]]["digest_a"] != item["digest_a"]
                or cached[item["pair_key"]]["digest_b"] != item["digest_b"]
            )
        ]
        if to_score:
            raw_pairs = [(item["claim_a"], item["claim_b"]) for item in to_score]
            scored = (
                score_fn(raw_pairs)
                if score_fn is not None
                else _score_with_transformers(
                    raw_pairs, model, allow_download=allow_download
                )
            )
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for item, res in zip(to_score, scored):
                conn.execute(
                    "INSERT OR REPLACE INTO nli_cache "
                    "(model_id, pair_key, digest_a, digest_b, label, contradiction, entailment, neutral, "
                    "excerpt_a, excerpt_b, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        model,
                        item["pair_key"],
                        item["digest_a"],
                        item["digest_b"],
                        res["label"],
                        res["contradiction"],
                        res["entailment"],
                        res["neutral"],
                        item["claim_a"],
                        item["claim_b"],
                        now,
                    ),
                )
            conn.commit()
            cached = {
                row["pair_key"]: dict(row)
                for row in conn.execute("SELECT * FROM nli_cache WHERE model_id = ?", (model,))
            }
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for item in pair_items:
        row = cached[item["pair_key"]]
        results.append({
            "source": item["source"],
            "target": item["target"],
            "source_title": item["source_title"],
            "target_title": item["target_title"],
            "cosine": item["cosine"],
            "label": row["label"],
            "contradiction": row["contradiction"],
            "entailment": row["entailment"],
            "neutral": row["neutral"],
            "excerpt_a": row["excerpt_a"],
            "excerpt_b": row["excerpt_b"],
        })
    rank_order = {"contradiction": 0, "entailment": 1, "neutral": 2}
    results.sort(key=lambda r: (rank_order.get(r["label"], 3), -r["contradiction"], r["source"], r["target"]))
    return {
        "model": model,
        "scored_new": len(to_score),
        "cached": len(pair_items) - len(to_score),
        "pairs": results,
    }
