"""Opt-in, on-request dense embeddings for Moldarium's hybrid knowledge graph (G3).

Stores L2-normalized float32 vectors in a disposable ``embeddings.db`` beside
``index.db``. Never modifies ``state.db`` and never makes network or model calls
for graph reads. Opt-in semantic search sends its query to a local embedder.
"""

from __future__ import annotations

from array import array
from collections import defaultdict
import contextlib
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from . import markdown
from .errors import UsageError, ValidationError
from .knowledge_index import _iter_docs, index_path

PROVIDERS = ("loopback", "hf-local", "hf-api")
DEFAULT_MODELS = {
    "loopback": "nomic-embed-text",
    "hf-local": "BAAI/bge-small-en-v1.5",
    "hf-api": "BAAI/bge-small-en-v1.5",
}
DEFAULT_LOOPBACK_ENDPOINT = "http://127.0.0.1:11434/api/embed"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def embeddings_path(sync) -> Path:
    return index_path(sync).with_name("embeddings.db")


def _normalize(vec: list[float]) -> list[float]:
    norm_sq = sum(x * x for x in vec)
    if norm_sq <= 0.0:
        return [0.0 for _ in vec]
    inv = 1.0 / math.sqrt(norm_sq)
    return [x * inv for x in vec]


def _pack_vector(vec: list[float]) -> bytes:
    normed = _normalize([float(x) for x in vec])
    buf = array("f", normed)
    return buf.tobytes()


def _unpack_vector(blob: bytes) -> list[float]:
    buf = array("f")
    buf.frombytes(blob)
    return list(buf)


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _chunk_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunk_markdown(title: str, text: str, *, max_chars: int = 1500) -> list[tuple[str, str, str]]:
    """Split Markdown into ``(chunk_id, heading, chunk_text)`` tuples."""
    lines = text.splitlines()
    breaks = [i for i, level, _ in markdown.headings(lines) if level <= 2]
    titles = {i: t for i, level, t in markdown.headings(lines) if level <= 2}
    starts = ([0] if not breaks or breaks[0] != 0 else []) + breaks
    sections = [(titles.get(start, title or "Document"), lines[start:end])
                for start, end in zip(starts, starts[1:] + [len(lines)])]

    chunks: list[tuple[str, str, str]] = []
    idx = 0
    for heading, section_lines in sections:
        prefix = f"{title} — {heading}\n" if heading != title else f"{title}\n"
        for body in _split_section(section_lines, max_chars):
            chunks.append((str(idx), heading, prefix + body))
            idx += 1
    if not chunks:
        chunks.append(("0", title or "Document", title or "Document"))
    return chunks


def _split_section(lines: list[str], max_chars: int) -> list[str]:
    """Split a section into pieces of at most ``max_chars`` characters.

    Cuts prefer a blank line outside code fences, then any line boundary
    outside a fence, then any line boundary. Only a single line longer than
    ``max_chars`` is cut mid-line. Every piece is verbatim document text, so
    a semantic hit can be located in the source again.
    """
    fenced = markdown.fenced_lines(lines)
    ends = [0]
    for line in lines:
        ends.append(ends[-1] + len(line) + 1)

    def size(a: int, b: int) -> int:
        return ends[b] - ends[a] - 1

    def paragraph(k: int) -> bool:
        return not lines[k - 1].strip() and not fenced[k - 1]

    def outside(k: int) -> bool:
        return k >= len(lines) or not (fenced[k - 1] and fenced[k])

    pieces: list[str] = []
    start, n = 0, len(lines)
    while start < n:
        if size(start, n) <= max_chars:
            pieces.append("\n".join(lines[start:n]))
            break
        fits = [k for k in range(start + 1, n + 1) if size(start, k) <= max_chars]
        cut = next((k for k in reversed(fits) if paragraph(k) and size(start, k) >= max_chars // 3), None)
        if cut is None:
            cut = next((k for k in reversed(fits) if outside(k)), None)
        if cut is None and fits:
            cut = fits[-1]
        if cut is None:
            line = lines[start]
            pieces.extend(line[i:i + max_chars] for i in range(0, len(line), max_chars))
            start += 1
            continue
        pieces.append("\n".join(lines[start:cut]))
        start = cut
    return [piece.strip() for piece in pieces if piece.strip()]


def _collect_chunks(sync, root: Path) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for rec in sync.list_knowledge(include_inactive=True):
        body = record_embedding_text(rec)
        items.append({
            "source_kind": "record",
            "source_ref": rec.id,
            "chunk_id": "0",
            "heading": rec.id,
            "text": body,
            "digest": _chunk_digest(body),
        })
    for rel, title, text in _iter_docs(root):
        for chunk_id, heading, piece in chunk_markdown(title, text):
            items.append({
                "source_kind": "doc",
                "source_ref": rel,
                "chunk_id": chunk_id,
                "heading": heading,
                "text": piece,
                "digest": _chunk_digest(piece),
            })
    return items


def record_embedding_text(record) -> str:
    return "\n".join([record.id, record.statement, record.rationale or "", *record.evidence]).strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _embed_loopback(texts: list[str], model: str, endpoint: str | None) -> list[list[float]]:
    url = endpoint or DEFAULT_LOOPBACK_ENDPOINT
    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme not in ("http", "https") or parsed.username is not None
            or (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS):
        raise ValidationError("endpoint", "loopback provider only allows 127.0.0.1, localhost, or ::1")
    payload: dict[str, Any]
    if parsed.path.rstrip("/").endswith("/v1/embeddings"):
        payload = {"model": model, "input": texts}
    elif parsed.path.rstrip("/").endswith("/embedding"):
        payload = {"content": texts[0] if len(texts) == 1 else texts}
    else:
        payload = {"model": model, "input": texts}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise UsageError(f"Loopback embedder request failed at {url}: {exc}") from exc

    if isinstance(data, dict) and "embeddings" in data:
        return data["embeddings"]
    if isinstance(data, dict) and "data" in data:
        rows = sorted(data["data"], key=lambda r: r.get("index", 0))
        return [r["embedding"] for r in rows]
    if isinstance(data, dict) and "embedding" in data:
        return [data["embedding"]]
    if isinstance(data, list) and data and isinstance(data[0], dict) and "embedding" in data[0]:
        return [r["embedding"] for r in data]
    if isinstance(data, list) and data and isinstance(data[0], list):
        return data
    raise UsageError("Unexpected response format from loopback embedder.")


MODEL_NOT_CACHED = (
    "model not cached; run `moldarium embeddings fetch`"
)


@contextlib.contextmanager
def _offline_hf_env():
    """Keep Hugging Face helpers offline while a local model is loaded."""
    keys = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    previous = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            os.environ[key] = "1"
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _embed_hf_local(
    texts: list[str], model: str, *, allow_download: bool = False
) -> list[list[float]]:
    def load_and_embed() -> list[list[float]]:
        try:
            from fastembed import TextEmbedding  # type: ignore[import-not-found]
        except ImportError:
            pass
        else:
            try:
                if allow_download:
                    embedder = TextEmbedding(model_name=model)
                else:
                    embedder = TextEmbedding(
                        model_name=model, local_files_only=True
                    )
                return [list(map(float, vec)) for vec in embedder.embed(texts)]
            except Exception as exc:
                if not allow_download:
                    raise UsageError(MODEL_NOT_CACHED) from exc
                raise UsageError(f"hf-local model failed: {exc}") from exc
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore[import-not-found]
        except ImportError as exc:
            raise UsageError(
                "hf-local requires an optional local embedder package: "
                "install 'fastembed' (lightweight ONNX) or 'sentence-transformers'."
            ) from exc
        try:
            if allow_download:
                st = SentenceTransformer(model)
            else:
                st = SentenceTransformer(model, local_files_only=True)
            vecs = st.encode(texts, normalize_embeddings=True)
            return [[float(x) for x in row] for row in vecs]
        except Exception as exc:
            if not allow_download:
                raise UsageError(MODEL_NOT_CACHED) from exc
            raise UsageError(f"hf-local model failed: {exc}") from exc

    if allow_download:
        return load_and_embed()
    with _offline_hf_env():
        return load_and_embed()


def fetch_local_model(model: str | None = None) -> dict[str, Any]:
    """Download and load the local embedding model into the HF cache."""
    resolved = model or DEFAULT_MODELS["hf-local"]
    embed_texts(
        ["model fetch"], provider="hf-local", model=resolved, allow_download=True
    )
    return {"provider": "hf-local", "model": resolved, "status": "ready"}


def _embed_hf_api(texts: list[str], model: str, endpoint: str | None) -> list[list[float]]:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise UsageError("Set HF_TOKEN before using --provider hf-api.")
    safe_model = urllib.parse.quote(model, safe="/-_.")
    url = endpoint or f"https://router.huggingface.co/hf-inference/models/{safe_model}/pipeline/feature-extraction"
    req = urllib.request.Request(
        url,
        data=json.dumps({"inputs": texts}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise UsageError(f"Hugging Face Inference API request failed: {exc}") from exc

    if isinstance(data, list) and data and isinstance(data[0], list):
        # Mean-pool token embeddings if the endpoint returned [batch, seq, dim].
        if data[0] and isinstance(data[0][0], list):
            pooled = []
            for seq in data:
                dim = len(seq[0])
                n = max(1, len(seq))
                pooled.append([sum(tok[d] for tok in seq) / n for d in range(dim)])
            return pooled
        return data
    raise UsageError("Unexpected response format from Hugging Face Inference API.")


def embed_texts(
    texts: list[str],
    *,
    provider: str = "hf-local",
    model: str | None = None,
    endpoint: str | None = None,
    allow_download: bool = False,
) -> list[list[float]]:
    if provider not in PROVIDERS:
        raise ValidationError("provider", "must be one of: " + ", ".join(PROVIDERS))
    if not texts:
        return []
    resolved_model = model or DEFAULT_MODELS[provider]
    if provider == "loopback":
        return _embed_loopback(texts, resolved_model, endpoint)
    if provider == "hf-local":
        return _embed_hf_local(
            texts, resolved_model, allow_download=allow_download
        )
    return _embed_hf_api(texts, resolved_model, endpoint)


@lru_cache(maxsize=1)
def _offline_embedder(model: str, model_path: str):
    from fastembed import TextEmbedding

    path = Path(model_path)
    if not path.is_absolute() or str(path).replace("\\", "/").startswith("//"):
        raise ValueError("the embedding model path must be absolute and local")
    resolved = path.resolve(strict=True)
    if str(resolved).replace("\\", "/").startswith("//") or not resolved.is_dir():
        raise ValueError("the embedding model path must be a local directory")
    return TextEmbedding(model_name=model, specific_model_path=str(resolved), local_files_only=True)


class SemanticQuery:
    """Reuse one local query vector across all selected workspaces."""

    def __init__(self, query: str):
        self.query = query
        self.model = os.environ.get("MOLDARIUM_SEMANTIC_MODEL", "").strip()
        self.model_path = os.environ.get("MOLDARIUM_SEMANTIC_MODEL_PATH")
        self.endpoint = os.environ.get("MOLDARIUM_SEMANTIC_ENDPOINT", DEFAULT_LOOPBACK_ENDPOINT)
        self.vector = None
        self.error = None

    def _query_vector(self):
        if self.vector is None and self.error is None:
            try:
                if self.model_path:
                    embedder = _offline_embedder(self.model, self.model_path)
                    vectors = [row.tolist() for row in embedder.query_embed(self.query)]
                else:
                    vectors = embed_texts([self.query], provider="loopback",
                                          model=self.model, endpoint=self.endpoint)
                if len(vectors) != 1 or not vectors[0]:
                    raise ValueError("expected one nonempty query vector")
                vector = _normalize([float(value) for value in vectors[0]])
                if not any(vector) or not all(math.isfinite(value) for value in vector):
                    raise ValueError("invalid query vector")
                self.vector = vector
            except Exception:
                # Optional backends can fail during initialization or inference.
                self.error = "embedder_unavailable"
        return self.vector

    def matches(self, sync, entries):
        if not self.model:
            return {}, {"status": "model_not_configured"}
        path = embeddings_path(sync)
        if not path.is_file():
            return {}, {"status": "index_missing", "model": self.model}
        try:
            with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                rows = {(kind, ref, chunk): (digest, dims, vector)
                        for kind, ref, chunk, digest, dims, vector in conn.execute(
                            "SELECT source_kind, source_ref, chunk_id, digest, dims, vector "
                            "FROM embeddings WHERE model_id = ?", (self.model,))}
        except sqlite3.Error:
            return {}, {"status": "index_unavailable", "model": self.model}
        if not rows:
            return {}, {"status": "model_not_indexed", "model": self.model}
        scores = {}
        eligible = compatible = 0
        for kind, ref, title, body, record in entries:
            chunks = (("0", ref, record_embedding_text(record)),) if record else chunk_markdown(title, body)
            for chunk, heading, piece in chunks:
                stored = rows.get((kind, ref, chunk))
                if stored is None or stored[0] != _chunk_digest(piece):
                    continue
                eligible += 1
                query = self._query_vector()
                if query is None:
                    return {}, {"status": self.error, "model": self.model}
                if stored[1] != len(query) or len(stored[2]) != len(query) * array("f").itemsize:
                    continue
                compatible += 1
                score = _dot(query, _unpack_vector(stored[2]))
                key = (kind, ref)
                if math.isfinite(score) and score >= 0.35 and (
                    key not in scores or score > scores[key][0]
                ):
                    scores[key] = (score, heading, piece)
        status = "used" if compatible else "dimension_mismatch" if eligible else "no_current_chunks"
        return scores, {"status": status, "model": self.model, "searched_chunks": compatible}


def _open_rw(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embeddings ("
        "source_kind TEXT NOT NULL, source_ref TEXT NOT NULL, "
        "chunk_id TEXT NOT NULL, heading TEXT NOT NULL, "
        "digest TEXT NOT NULL, model_id TEXT NOT NULL, "
        "dims INTEGER NOT NULL, vector BLOB NOT NULL, "
        "PRIMARY KEY (source_kind, source_ref, chunk_id, model_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS semantic_edge_cache ("
        "model_id TEXT NOT NULL, corpus_digest TEXT NOT NULL, "
        "min_score REAL NOT NULL, max_per_node INTEGER NOT NULL, "
        "edges_json TEXT NOT NULL, "
        "PRIMARY KEY (model_id, corpus_digest, min_score, max_per_node))"
    )
    return conn


def index_embeddings(
    sync,
    root: Path,
    *,
    provider: str = "hf-local",
    model: str | None = None,
    endpoint: str | None = None,
    batch_size: int = 32,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Incrementally embed missing/changed chunks into ``embeddings.db``."""
    if provider not in PROVIDERS:
        raise ValidationError("provider", "must be one of: " + ", ".join(PROVIDERS))
    resolved_model = model or DEFAULT_MODELS[provider]
    chunks = _collect_chunks(sync, Path(root).resolve())
    db_path = embeddings_path(sync)
    conn = _open_rw(db_path)
    try:
        existing = {
            (row["source_kind"], row["source_ref"], row["chunk_id"]): row["digest"]
            for row in conn.execute(
                "SELECT source_kind, source_ref, chunk_id, digest "
                "FROM embeddings WHERE model_id = ?",
                (resolved_model,),
            )
        }
        desired_keys = {(c["source_kind"], c["source_ref"], c["chunk_id"]) for c in chunks}
        stale = [key for key in existing if key not in desired_keys]
        for source_kind, source_ref, chunk_id in stale:
            conn.execute(
                "DELETE FROM embeddings WHERE source_kind = ? AND source_ref = ? "
                "AND chunk_id = ? AND model_id = ?",
                (source_kind, source_ref, chunk_id, resolved_model),
            )

        pending = [
            c for c in chunks
            if existing.get((c["source_kind"], c["source_ref"], c["chunk_id"])) != c["digest"]
        ]
        embedded_count = 0
        for start in range(0, len(pending), batch_size):
            batch = pending[start:start + batch_size]
            texts = [c["text"] for c in batch]
            vectors = (
                embed_fn(texts)
                if embed_fn is not None
                else embed_texts(
                    texts, provider=provider, model=resolved_model,
                    endpoint=endpoint, allow_download=allow_download,
                )
            )
            if len(vectors) != len(batch):
                raise UsageError("Embedder returned a different number of vectors than inputs.")
            for item, vec in zip(batch, vectors):
                conn.execute(
                    "INSERT OR REPLACE INTO embeddings "
                    "(source_kind, source_ref, chunk_id, heading, digest, model_id, dims, vector) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item["source_kind"],
                        item["source_ref"],
                        item["chunk_id"],
                        item["heading"],
                        item["digest"],
                        resolved_model,
                        len(vec),
                        _pack_vector(vec),
                    ),
                )
                embedded_count += 1
        conn.commit()
    finally:
        conn.close()

    return {
        "model": resolved_model,
        "provider": provider,
        "total_chunks": len(chunks),
        "embedded": embedded_count,
        "cached": len(chunks) - embedded_count,
        "pruned": len(stale),
        "db_path": str(db_path),
    }


def available_local_backend() -> str | None:
    """Return the name of an installed local HF embedding package, or None."""
    for mod in ("fastembed", "sentence_transformers"):
        try:
            __import__(mod)
            return mod
        except ImportError:
            continue
    return None


def embedding_status(
    sync,
    root: Path,
    *,
    model: str | None = None,
) -> dict[str, Any]:
    """Read-only status of cached embeddings vs. current workspace chunks."""
    chunks = _collect_chunks(sync, Path(root).resolve())
    db_path = embeddings_path(sync)
    backend = available_local_backend()
    if not db_path.is_file():
        return {
            "exists": False,
            "model": model or DEFAULT_MODELS["hf-local"],
            "total_chunks": len(chunks),
            "embedded_chunks": 0,
            "missing_chunks": len(chunks),
            "stale_chunks": 0,
            "backend": backend,
        }
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {
            "exists": False,
            "model": model or DEFAULT_MODELS["hf-local"],
            "total_chunks": len(chunks),
            "embedded_chunks": 0,
            "missing_chunks": len(chunks),
            "stale_chunks": 0,
            "backend": backend,
        }
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
        ).fetchone()
        if not has_table:
            return {
                "exists": False,
                "model": model or DEFAULT_MODELS["hf-local"],
                "total_chunks": len(chunks),
                "embedded_chunks": 0,
                "missing_chunks": len(chunks),
                "stale_chunks": 0,
                "backend": backend,
            }
        if model is None:
            row = conn.execute(
                "SELECT model_id, COUNT(*) AS cnt FROM embeddings GROUP BY model_id ORDER BY cnt DESC LIMIT 1"
            ).fetchone()
            resolved_model = row["model_id"] if row else DEFAULT_MODELS["hf-local"]
        else:
            resolved_model = model
        existing = {
            (row["source_kind"], row["source_ref"], row["chunk_id"]): row["digest"]
            for row in conn.execute(
                "SELECT source_kind, source_ref, chunk_id, digest "
                "FROM embeddings WHERE model_id = ?",
                (resolved_model,),
            )
        }
    except sqlite3.Error:
        existing = {}
        resolved_model = model or DEFAULT_MODELS["hf-local"]
    finally:
        conn.close()

    desired = {(c["source_kind"], c["source_ref"], c["chunk_id"]): c["digest"] for c in chunks}
    up_to_date = sum(1 for key, dig in desired.items() if existing.get(key) == dig)
    stale = sum(1 for key in existing if key not in desired)
    return {
        "exists": bool(existing),
        "model": resolved_model,
        "total_chunks": len(chunks),
        "embedded_chunks": up_to_date,
        "missing_chunks": len(chunks) - up_to_date,
        "stale_chunks": stale,
        "backend": backend,
    }


def _corpus_digest(rows: list[sqlite3.Row]) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(row["source_kind"].encode("utf-8"))
        h.update(b":")
        h.update(row["source_ref"].encode("utf-8"))
        h.update(b":")
        h.update(row["digest"].encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _compute_embedding_associations(
    rows: list[sqlite3.Row],
    model: str,
    *,
    min_score: float,
    max_per_node: int,
    candidate_k: int = 25,
) -> list[dict[str, Any]]:
    by_node: dict[str, list[tuple[str, list[float]]]] = defaultdict(list)
    dims: int | None = None
    for row in rows:
        if dims is None:
            dims = row["dims"]
        elif row["dims"] != dims:
            continue
        nid = f"{row['source_kind']}:{row['source_ref']}"
        by_node[nid].append((row["heading"], _unpack_vector(row["vector"])))

    node_ids = sorted(by_node)
    if len(node_ids) < 2 or dims is None:
        return []

    # Stage 1 (Coarse): mean-pooled L2-normalized centroid per node to pick top candidates.
    centroids: dict[str, list[float]] = {}
    for nid in node_ids:
        chunks = by_node[nid]
        if len(chunks) == 1:
            centroids[nid] = chunks[0][1]
        else:
            acc = [0.0] * dims
            for _, vec in chunks:
                for d, val in enumerate(vec):
                    acc[d] += val
            centroids[nid] = _normalize(acc)

    candidate_pairs: set[tuple[str, str]] = set()
    if len(node_ids) <= candidate_k + 1:
        for i, u in enumerate(node_ids):
            for v in node_ids[i + 1:]:
                candidate_pairs.add((u, v))
    else:
        for u in node_ids:
            cu = centroids[u]
            scored = []
            for v in node_ids:
                if v == u:
                    continue
                scored.append((_dot(cu, centroids[v]), v))
            scored.sort(key=lambda item: (-item[0], item[1]))
            for _, v in scored[:candidate_k]:
                pair = (u, v) if u < v else (v, u)
                candidate_pairs.add(pair)

    # Stage 2 (Fine): chunk-level MaxSim only on coarse candidate pairs.
    raw_sim: dict[tuple[str, str], tuple[float, str, str]] = {}
    top_sims: dict[str, list[float]] = defaultdict(list)
    for u, v in sorted(candidate_pairs):
        cu = by_node[u]
        cv = by_node[v]
        best = -1.0
        best_hu = ""
        best_hv = ""
        for hu, vu in cu:
            for hv, vv in cv:
                s = _dot(vu, vv)
                if s > best:
                    best = s
                    best_hu = hu
                    best_hv = hv
        if best > 0.0:
            raw_sim[(u, v)] = (best, best_hu, best_hv)
            top_sims[u].append(best)
            top_sims[v].append(best)

    k_csls = min(5, max(1, len(node_ids) - 1))
    mean_top = {
        nid: sum(sorted(sims, reverse=True)[:k_csls]) / max(1, min(k_csls, len(sims)))
        for nid, sims in top_sims.items()
    }
    use_csls = len(node_ids) >= 4

    candidates: list[dict[str, Any]] = []
    for (u, v), (cos, hu, hv) in raw_sim.items():
        if cos < min_score:
            continue
        csls = (2.0 * cos - mean_top.get(u, cos) - mean_top.get(v, cos)) if use_csls else cos
        if use_csls and csls < 0.0:
            continue
        explanation = (
            f"Matches section '{hu}' ↔ '{hv}' (cos={cos:.2f})"
            if hu != hv
            else f"Matches section '{hu}' (cos={cos:.2f})"
        )
        candidates.append({
            "source": u,
            "target": v,
            "layer": "association",
            "type": "semantic",
            "method": "embedding_cosine",
            "score": round(min(1.0, cos), 3),
            "csls": round(csls, 4),
            "model": model,
            "explanation": explanation,
        })

    candidates.sort(key=lambda e: (-e["csls"], -e["score"], e["source"], e["target"]))
    deg: dict[str, int] = defaultdict(int)
    selected: list[dict[str, Any]] = []
    for edge in candidates:
        if deg[edge["source"]] >= max_per_node or deg[edge["target"]] >= max_per_node:
            continue
        edge.pop("csls", None)
        selected.append(edge)
        deg[edge["source"]] += 1
        deg[edge["target"]] += 1
    return selected


def read_embedding_associations(
    sync,
    *,
    model: str | None = None,
    min_score: float = 0.45,
    max_per_node: int = 5,
    exclude_pairs: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Read-only coarse-to-fine MaxSim + CSLS associations with cache lookup."""
    db_path = embeddings_path(sync)
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    cached_edges: list[dict[str, Any]] | None = None
    corpus_hash = ""
    rows: list[sqlite3.Row] = []
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
        ).fetchone()
        if not has_table:
            return []
        if model is None:
            row = conn.execute(
                "SELECT model_id, COUNT(*) AS cnt FROM embeddings GROUP BY model_id ORDER BY cnt DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return []
            model = row["model_id"]
        rows = conn.execute(
            "SELECT source_kind, source_ref, heading, digest, dims, vector "
            "FROM embeddings WHERE model_id = ? ORDER BY source_kind, source_ref, chunk_id",
            (model,),
        ).fetchall()
        if not rows:
            return []
        corpus_hash = _corpus_digest(rows)
        has_cache = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_edge_cache'"
        ).fetchone()
        if has_cache:
            hit = conn.execute(
                "SELECT edges_json FROM semantic_edge_cache "
                "WHERE model_id = ? AND corpus_digest = ? AND min_score = ? AND max_per_node = ?",
                (model, corpus_hash, float(min_score), int(max_per_node)),
            ).fetchone()
            if hit is not None:
                cached_edges = json.loads(hit["edges_json"])
    except (sqlite3.Error, ValueError):
        return []
    finally:
        conn.close()

    if cached_edges is None:
        cached_edges = _compute_embedding_associations(
            rows, model, min_score=min_score, max_per_node=max_per_node,
        )
        # Best-effort write-through to disposable embeddings.db cache.
        try:
            rw = _open_rw(db_path)
            try:
                rw.execute(
                    "INSERT OR REPLACE INTO semantic_edge_cache "
                    "(model_id, corpus_digest, min_score, max_per_node, edges_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (model, corpus_hash, float(min_score), int(max_per_node), json.dumps(cached_edges)),
                )
                rw.commit()
            finally:
                rw.close()
        except sqlite3.Error:
            pass

    excluded = exclude_pairs or set()
    return [
        edge for edge in cached_edges
        if (edge["source"], edge["target"]) not in excluded
    ]
