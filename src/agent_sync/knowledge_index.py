"""Derived, disposable full-text recall index (Architecture D34).

``index.db`` lives beside ``state.db`` (D2): worktrees that share one database
share one index, and an ``AGENT_SYNC_DB`` override moves the index with it.
The index is rebuilt from active knowledge records and project Markdown; it
holds nothing that cannot be derived again, so losing it loses nothing. It
never touches the ``state.db`` schema or migration chain.

Read-only callers (``check_index``, ``search_index``, the hub) never create or
write ``index.db``. When the index or SQLite FTS5 is unavailable, search falls
back to a deterministic substring scan over the live records and documents.
No network, no LLM (D29, D34). Python 3.11+ stdlib only.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

from .errors import ValidationError

# Ranking boosts (D34): accepted records and the authoritative documents are
# amplified. bm25() returns negative scores (more negative == better), so a
# factor > 1 pushes a hit up the ranking deterministically.
_ACCEPTED_BOOST = 2.0
_AUTH_DOC_BOOST = 1.5
_AUTHORITATIVE_DOCS = ("Docs/Architecture.md", "AGENTS.md")

# FTS5 unicode61 splits on punctuation; \w+ keeps letters, digits and
# underscore. Every token is quoted as a phrase so FTS5 operators (AND, OR,
# NOT, NEAR, *, ^, :, parentheses) in user input are treated as literal text
# and can never raise OperationalError.
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_MAX_TOKENS = 64
_H1_RE = re.compile(r"#\s+(.+?)\s*$")

_DOC_ROOT_FILES = ("AGENTS.md", "README.md")


# ---------------------------------------------------------------------------
# Location and capability
# ---------------------------------------------------------------------------


def index_path(sync_or_db_path) -> Path:
    """``index.db`` beside the state database (D2, D34).

    Accepts an ``AgentSync`` instance (uses its ``db_path``) or a database
    path directly. The index is a sibling file, never inside ``state.db``.
    """
    db_path = getattr(sync_or_db_path, "db_path", None)
    if db_path is None:
        db_path = sync_or_db_path
    return Path(db_path).with_name("index.db")


def fts5_available() -> bool:
    """True when this SQLite build can create an FTS5 virtual table.

    Deterministic probe on an in-memory database; never touches project files.
    Callers fall back to substring search when this is False.
    """
    try:
        conn = sqlite3.connect(":memory:")
    except sqlite3.Error:
        return False
    try:
        conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(x)")
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Content collection (read-only)
# ---------------------------------------------------------------------------


def _entry_digest(title: str, body: str, status: str) -> str:
    """SHA-256 over the indexed entry, so a status change also re-indexes."""
    h = hashlib.sha256()
    h.update(title.encode("utf-8"))
    h.update(b"\x00")
    h.update(body.encode("utf-8"))
    h.update(b"\x00")
    h.update(status.encode("utf-8"))
    return h.hexdigest()


def _record_body(record) -> str:
    """statement + rationale + files + evidence (the indexed record text)."""
    parts = [record.statement]
    if record.rationale:
        parts.append(record.rationale)
    if record.files:
        parts.append(" ".join(record.files))
    if record.evidence:
        parts.append(" ".join(record.evidence))
    return "\n".join(parts)


def _first_h1(text: str) -> str | None:
    for line in text.splitlines():
        match = _H1_RE.match(line.strip())
        if match:
            return match.group(1).strip()
    return None


def _iter_docs(root: Path):
    """Yield ``(relative POSIX path, title, text)`` for project Markdown.

    Covers ``AGENTS.md``, ``README.md``, ``Docs/**/*.md`` and
    ``.agent-sync/knowledge/*.md`` (D13, D34). Deterministic order, decoded
    ``utf-8-sig`` (D12, PowerShell BOMs). Unreadable or non-UTF-8 files are
    skipped, never fatal (Windows locked files).
    """
    root = Path(root)
    paths: list[Path] = []
    for name in _DOC_ROOT_FILES:
        candidate = root / name
        if candidate.is_file():
            paths.append(candidate)
    docs_dir = root / "Docs"
    if docs_dir.is_dir():
        paths.extend(sorted(p for p in docs_dir.rglob("*.md") if p.is_file()))
    knowledge_dir = root / ".agent-sync" / "knowledge"
    if knowledge_dir.is_dir():
        paths.extend(sorted(p for p in knowledge_dir.glob("*.md") if p.is_file()))

    seen: set[str] = set()
    for path in paths:
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel in seen:
            continue
        seen.add(rel)
        try:
            text = path.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        title = _first_h1(text) or path.name
        yield rel, title, text


def _collect_entries(sync, root: Path) -> dict:
    """Expected index entries keyed by ``(source_kind, source_ref)``.

    Active knowledge records first (ordered by id), then documents (ordered by
    path), so iteration is deterministic. Reads only; never writes.
    """
    entries: dict[tuple[str, str], dict] = {}
    for record in sync.list_knowledge():  # active only (D17), ordered by id
        body = _record_body(record)
        entries[("record", record.id)] = {
            "title": record.id,
            "body": body,
            "status": record.status,
            "digest": _entry_digest(record.id, body, record.status),
        }
    for rel, title, text in _iter_docs(root):
        entries[("doc", rel)] = {
            "title": title,
            "body": text,
            "status": "",
            "digest": _entry_digest(title, text, ""),
        }
    return entries


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------


def _open_write(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the disposable index for writing.

    A rollback journal (not WAL) keeps the index a single clean file with no
    ``-shm``/``-wal`` sidecars, so read-only callers never create side files.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _open_readonly(path: Path) -> sqlite3.Connection:
    """Open an EXISTING index strictly read-only; never creates the file.

    ``mode=ro`` refuses every write. ``as_uri()`` percent-encodes spaces and
    non-ASCII (D12, Windows). The caller checks ``is_file()`` first.
    """
    conn = sqlite3.connect(
        Path(path).as_uri() + "?mode=ro", uri=True, timeout=5.0, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _ensure_schema(conn: sqlite3.Connection, fts5: bool, rebuild: bool) -> None:
    if rebuild:
        conn.execute("DROP TABLE IF EXISTS docs_fts")
        conn.execute("DROP TABLE IF EXISTS indexed_docs")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS indexed_docs("
        "source_kind TEXT, source_ref TEXT, title TEXT, body TEXT, "
        "digest TEXT, status TEXT, PRIMARY KEY (source_kind, source_ref))"
    )
    if fts5:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5("
            "source_kind, source_ref, title, body)"
        )
    else:
        # No FTS5: keep only the plain table; search uses the substring fallback.
        conn.execute("DROP TABLE IF EXISTS docs_fts")


def _sync_entries(conn: sqlite3.Connection, expected: dict, fts5: bool) -> dict:
    """Incremental update by digest; returns deterministic stats."""
    existing: dict[tuple[str, str], tuple[str, int]] = {}
    for row in conn.execute(
        "SELECT source_kind, source_ref, digest, rowid FROM indexed_docs"
    ):
        existing[(row["source_kind"], row["source_ref"])] = (row["digest"], row["rowid"])

    indexed = updated = unchanged = removed = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for (kind, ref), entry in expected.items():
            key = (kind, ref)
            if key not in existing:
                cur = conn.execute(
                    "INSERT INTO indexed_docs(source_kind, source_ref, title, body,"
                    " digest, status) VALUES(?,?,?,?,?,?)",
                    (kind, ref, entry["title"], entry["body"], entry["digest"],
                     entry["status"]),
                )
                if fts5:
                    conn.execute(
                        "INSERT INTO docs_fts(rowid, source_kind, source_ref, title,"
                        " body) VALUES(?,?,?,?,?)",
                        (cur.lastrowid, kind, ref, entry["title"], entry["body"]),
                    )
                indexed += 1
            else:
                old_digest, rowid = existing[key]
                if old_digest != entry["digest"]:
                    conn.execute(
                        "UPDATE indexed_docs SET title=?, body=?, digest=?, status=?"
                        " WHERE source_kind=? AND source_ref=?",
                        (entry["title"], entry["body"], entry["digest"],
                         entry["status"], kind, ref),
                    )
                    if fts5:
                        conn.execute("DELETE FROM docs_fts WHERE rowid=?", (rowid,))
                        conn.execute(
                            "INSERT INTO docs_fts(rowid, source_kind, source_ref,"
                            " title, body) VALUES(?,?,?,?,?)",
                            (rowid, kind, ref, entry["title"], entry["body"]),
                        )
                    updated += 1
                else:
                    unchanged += 1

        for (kind, ref), (_digest, rowid) in existing.items():
            if (kind, ref) not in expected:
                conn.execute(
                    "DELETE FROM indexed_docs WHERE source_kind=? AND source_ref=?",
                    (kind, ref),
                )
                if fts5:
                    conn.execute("DELETE FROM docs_fts WHERE rowid=?", (rowid,))
                removed += 1

        # Guard against drift (e.g. FTS5 availability changed between runs):
        # realign the mirror only when the row counts disagree.
        if fts5:
            n_docs = conn.execute("SELECT count(*) FROM indexed_docs").fetchone()[0]
            n_fts = conn.execute("SELECT count(*) FROM docs_fts").fetchone()[0]
            if n_docs != n_fts:
                conn.execute("DELETE FROM docs_fts")
                conn.execute(
                    "INSERT INTO docs_fts(rowid, source_kind, source_ref, title, body)"
                    " SELECT rowid, source_kind, source_ref, title, body FROM indexed_docs"
                )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    total = conn.execute("SELECT count(*) FROM indexed_docs").fetchone()[0]
    return {
        "indexed": indexed,
        "updated": updated,
        "unchanged": unchanged,
        "removed": removed,
        "total": total,
        "fts5": fts5,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def index_project(sync, root: Path, *, rebuild: bool = False) -> dict:
    """Build or refresh ``index.db`` incrementally by SHA-256 digest (D34).

    Indexes active knowledge records and project Markdown. ``rebuild=True``
    recreates the index from scratch; the resulting content matches an
    incremental run. Returns deterministic stats. This is the only function
    that writes ``index.db``; it never writes ``state.db``.
    """
    root = Path(root)
    fts5 = fts5_available()
    expected = _collect_entries(sync, root)
    conn = _open_write(index_path(sync))
    try:
        _ensure_schema(conn, fts5, rebuild)
        return _sync_entries(conn, expected, fts5)
    finally:
        conn.close()


def check_index(sync, root: Path) -> dict:
    """Report index drift. Strictly read-only: never creates/writes index.db.

    ``stale`` entries exist but their digest differs; ``missing`` expected
    entries are absent; ``orphaned`` indexed entries are no longer expected.
    """
    root = Path(root)
    fts5 = fts5_available()
    expected = _collect_entries(sync, root)
    total_expected = len(expected)
    path = index_path(sync)
    if not path.is_file():
        return {
            "exists": False, "fts5": fts5, "stale": 0,
            "missing": total_expected, "orphaned": 0,
            "total_expected": total_expected,
        }
    conn = _open_readonly(path)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='indexed_docs'"
        ).fetchone()
        if not has_table:
            stored: dict[tuple[str, str], str] = {}
        else:
            stored = {
                (row["source_kind"], row["source_ref"]): row["digest"]
                for row in conn.execute(
                    "SELECT source_kind, source_ref, digest FROM indexed_docs"
                )
            }
    finally:
        conn.close()
    stale = missing = orphaned = 0
    for key, entry in expected.items():
        if key not in stored:
            missing += 1
        elif stored[key] != entry["digest"]:
            stale += 1
    for key in stored:
        if key not in expected:
            orphaned += 1
    return {
        "exists": True, "fts5": fts5, "stale": stale, "missing": missing,
        "orphaned": orphaned, "total_expected": total_expected,
    }


def _sanitize_query(query: str) -> str | None:
    """Turn user input into a safe FTS5 MATCH string of quoted phrases.

    Returns None when there is no usable token (pure punctuation/blank), so
    the caller returns no hits instead of matching an empty expression.
    """
    tokens = _WORD_RE.findall(query)[:_MAX_TOKENS]
    if not tokens:
        return None
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _fts_hits(conn: sqlite3.Connection, query: str, limit, kind) -> list[dict]:
    match = _sanitize_query(query)
    if match is None:
        return []
    auth_list = ", ".join("'" + d + "'" for d in _AUTHORITATIVE_DOCS)
    boost = (
        "(bm25(docs_fts) * CASE "
        f"WHEN d.status='accepted' THEN {_ACCEPTED_BOOST} "
        f"WHEN f.source_kind='doc' AND f.source_ref IN ({auth_list}) THEN {_AUTH_DOC_BOOST} "
        "ELSE 1.0 END)"
    )
    sql = (
        "SELECT f.source_kind AS source_kind, f.source_ref AS source_ref,"
        " f.title AS title, d.status AS status, d.digest AS digest,"
        f" {boost} AS score,"
        " snippet(docs_fts, 3, '', '', ' … ', 12) AS snippet"
        " FROM docs_fts AS f JOIN indexed_docs AS d"
        " ON d.source_kind = f.source_kind AND d.source_ref = f.source_ref"
        " WHERE docs_fts MATCH ?"
    )
    params: list = [match]
    if kind is not None:
        sql += " AND f.source_kind = ?"
        params.append(kind)
    sql += " ORDER BY score ASC, f.source_kind ASC, f.source_ref ASC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [
        {
            "source_kind": row["source_kind"],
            "source_ref": row["source_ref"],
            "title": row["title"],
            "status": row["status"],
            "digest": row["digest"],
            "score": row["score"],
            "snippet": row["snippet"],
        }
        for row in conn.execute(sql, params)
    ]


def _fallback_snippet(text: str, terms: list[str], max_len: int = 160) -> str:
    low = text.casefold()
    pos = -1
    for term in terms:
        found = low.find(term)
        if found != -1 and (pos == -1 or found < pos):
            pos = found
    if pos == -1:
        pos = 0
    start = max(0, pos - 40)
    end = min(len(text), start + max_len)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "… " + snippet
    if end < len(text):
        snippet = snippet + " …"
    return " ".join(snippet.split())


_QUESTION_WORDS = frozenset(
    "a an and are as at be by can could did do does for from had has have "
    "how i in is it of on or our should that the their there they this to "
    "was way we were what when where which who why will with would you your".split()
)


def _fallback_hits(sync, root: Path, query: str, limit, kind, *, partial=False,
                   records=None) -> list[dict]:
    """Deterministic substring search over live records (and docs).

    Used when ``index.db`` is absent or FTS5 is unavailable. Case-insensitive
    AND over the same text the index would store. Score is the negative total
    term frequency (more matches == better), mirroring bm25's direction.
    """
    if partial:
        terms = [
            term for term in dict.fromkeys(_WORD_RE.findall(query.casefold())[:_MAX_TOKENS])
            if term not in _QUESTION_WORDS
        ]
    else:
        terms = query.casefold().split()
    if not terms:
        return []
    hits: list[dict] = []

    def add(source_kind, source_ref, title, status, body):
        haystack = " ".join([source_ref, title, body]).casefold()
        matched = [term for term in terms if term in haystack]
        if not matched or (not partial and len(matched) != len(terms)):
            return
        if partial:
            identity = f"{source_ref} {title}".casefold()
            statement = body.partition("\n")[0].casefold() if source_kind == "record" else ""
            identity_matches = sum(term in identity for term in matched)
            statement_matches = sum(term in statement for term in matched)
            score = -float(4 * len(matched) + 2 * identity_matches + statement_matches)
        else:
            score = -float(sum(haystack.count(term) for term in terms))
        hits.append({
            "source_kind": source_kind,
            "source_ref": source_ref,
            "title": title,
            "status": status,
            "digest": _entry_digest(title, body, status),
            "score": score,
            "snippet": _fallback_snippet(body, matched),
        })

    if kind != "doc":
        for record in sync.list_knowledge() if records is None else records:
            add("record", record.id, record.id, record.status, _record_body(record))
    if kind != "record":
        for rel, title, text in _iter_docs(root):
            add("doc", rel, title, "", text)

    hits.sort(key=lambda h: (h["score"], h["source_kind"], h["source_ref"]))
    if limit is not None:
        hits = hits[:limit]
    return hits


def search_index(sync, root: Path, query: str, *, limit: int | None = 10,
                 kind: str | None = None, recover: bool = False,
                 records=None) -> dict:
    """Ranked recall over the index, or a deterministic substring fallback.

    Strictly read-only: never creates or writes ``index.db`` or ``state.db``.
    ``kind`` filters to ``'record'`` or ``'doc'`` (None searches both).
    ``limit=None`` returns every hit. Works on ``AgentSync.open_readonly``.
    """
    if not isinstance(query, str) or not query.strip():
        raise ValidationError("query", "must be a non-blank string")
    root = Path(root)
    path = index_path(sync)
    if path.is_file() and fts5_available():
        try:
            conn = _open_readonly(path)
            try:
                # Check the projection and use it in the same read snapshot.
                conn.execute("BEGIN")
                has_fts = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='docs_fts'"
                ).fetchone()
                if has_fts and (records is None or _record_index_matches(conn, records)):
                    hits = _fts_hits(conn, query, limit, kind)
                    if hits or not recover:
                        return {"mode": "fts5", "query": query, "hits": hits}
            finally:
                conn.close()
        except sqlite3.Error:
            # A locked or corrupt index must not break search: fall back.
            pass
    return _search_fallback(sync, root, query, limit, kind, recover, records)


def _record_index_matches(conn, records) -> bool:
    indexed = {
        row["source_ref"]: row["digest"]
        for row in conn.execute(
            "SELECT source_ref, digest FROM indexed_docs WHERE source_kind = 'record'",
        )
    }
    return len(indexed) == len(records) and all(
        indexed.get(record.id) == _entry_digest(record.id, _record_body(record), record.status)
        for record in records
    )


def _search_fallback(sync, root, query, limit, kind, recover, records):
    hits = _fallback_hits(sync, root, query, limit, kind, records=records)
    if recover and not hits:
        hits = _fallback_hits(sync, root, query, limit, kind, partial=True, records=records)
        if hits:
            return {"mode": "fallback", "match": "partial", "query": query, "hits": hits}
    return {"mode": "fallback", "query": query, "hits": hits}


def search_current_records(sync, query: str, *, limit: int) -> list[dict]:
    """Return bounded search cards with metadata from the open database snapshot."""
    records = sync.list_knowledge()
    current = {record.id: record for record in records}
    document = search_index(
        sync, sync.root, query, limit=limit, kind="record", recover=True, records=records,
    )
    cards = []
    for hit in document["hits"]:
        record = current[hit["source_ref"]]
        cards.append({
            "record_id": record.id,
            "revision": record.revision,
            "status": record.status,
            "needs_review": bool(record.disputed_by or record.review_reasons),
            "snippet": hit["snippet"],
        })
    return cards
