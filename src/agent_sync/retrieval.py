"""Read-only retrieval of workspace knowledge and its source passages."""

from datetime import datetime, timezone
from functools import lru_cache
import hashlib
from pathlib import Path, PurePosixPath
import re
import sqlite3

from . import knowledge_index as index
from . import markdown
from .errors import ValidationError
from .models import KNOWLEDGE_CATEGORIES


def relative_path(value):
    parts = value.split("/")
    if not value or any(p in ("", ".", "..") for p in parts) or any(
        c in value for c in ("\\", ":", "\x00")
    ):
        raise ValidationError("path", "use a workspace-relative POSIX path")
    return PurePosixPath(value)


def in_scope(path, folder=None, recursive=True):
    if folder is None:
        return recursive or "/" not in path
    parent = PurePosixPath(path).parent
    return parent == folder or (recursive and folder in parent.parents)


def _modified(path):
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def page(items, limit, offset):
    end = offset + limit
    return {"total": len(items), "next_offset": end if end < len(items) else None}


def rank_page(items, limit, offset):
    """Keep both source types visible on mixed pages with room for both."""
    if limit > 1 and items:
        other = next((i for i, hit in enumerate(items)
                      if hit["source_kind"] != items[0]["source_kind"]), None)
        if other is not None and other >= limit:
            items = [*items[:limit - 1], items[other], *items[limit - 1:other], *items[other + 1:]]
    return items[offset:offset + limit]


def list_documents(root, *, folder=None, recursive=True, doc_kind=None, limit=30, offset=0):
    prefix = relative_path(folder) if folder else None
    docs = []
    folders = set()
    for path, title, text in index._iter_docs(root):
        if not in_scope(path, prefix):
            continue
        kind = index.classify_doc_kind(path)
        if doc_kind and kind != doc_kind:
            continue
        rel = PurePosixPath(path).relative_to(prefix or PurePosixPath("."))
        if len(rel.parts) > 1:
            folders.add(str((prefix or PurePosixPath(".")) / rel.parts[0]))
        if recursive or len(rel.parts) == 1:
            docs.append({"source_ref": path, "title": title, "doc_kind": kind,
                         **markdown.status(text)})
    return {"folders": sorted(folders), "documents": docs[offset:offset + limit],
            **page(docs, limit, offset)}


def _sections(lines):
    """Sections run to the next heading of the same or a higher level, so a
    section read includes its subsections."""
    found = markdown.headings(lines, entries=True)
    sections = []
    parents = []
    for i, level, title in found:
        while parents and parents[-1]["level"] >= level:
            parents.pop()["end_line"] = i
        section = {"heading": title, "level": level, "start_line": i + 1, "end_line": len(lines)}
        sections.append(section)
        parents.append(section)
    return sections


def read_document(root, source_ref, *, start_line=1, max_lines=40, section=None,
                  outline=False, expected_digest=None):
    rel = relative_path(source_ref)
    if not (str(rel) in index._DOC_ROOT_FILES or (
        rel.suffix.lower() == ".md" and (
            (len(rel.parts) >= 2 and rel.parts[0] == "Docs")
            or (len(rel.parts) == 3 and rel.parts[:2] == (".agent-sync", "knowledge"))
        )
    )):
        raise ValidationError("source_ref", "choose an eligible Markdown document")
    target = root.joinpath(*rel.parts)
    if target.resolve() != target or any(
        (parent / ".agent-sync" / "config.json").is_file()
        for parent in target.parents if parent != root and root in parent.parents
    ):
        raise ValidationError("source_ref", "document is outside the workspace's ownership")
    with target.open("rb") as stream:
        raw = stream.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValidationError("source_ref", "document exceeds the 8 MiB read limit")
    text = raw.decode("utf-8-sig")
    digest = _digest(text)
    if expected_digest is not None and digest != expected_digest:
        raise ValidationError("expected_digest", "document changed since search")
    lines = text.splitlines()
    sections = _sections(lines)
    result = {"source_ref": source_ref, "digest": digest,
              "modified_at": _modified(target), "total_lines": len(lines),
              **markdown.status(text)}
    if outline:
        return {**result, "sections": sections[start_line - 1:start_line - 1 + max_lines],
                "next_section": start_line + max_lines if start_line - 1 + max_lines < len(sections) else None}
    end = len(lines)
    if section:
        matches = [item for item in sections if item["heading"].casefold() == section.casefold()]
        if len(matches) != 1:
            raise ValidationError("section", "heading must match one section. Use its start line if repeated.")
        anchor = matches[0]
        start_line = max(start_line, anchor["start_line"])
        end = anchor["end_line"]
    content = []
    chars = 0
    for line in lines[start_line - 1:min(end, start_line - 1 + max_lines)]:
        if len(line) > 8000 and not content:
            raise ValidationError("start_line", "line exceeds the 8000-character read limit")
        chars += len(line) + 1
        if chars > 8001:
            break
        content.append(line)
    last = start_line + len(content) - 1
    next_line = last + 1 if content and last < end else None
    return {**result, "content": "\n".join(content), "start_line": start_line,
            "end_line": last, "next_line": next_line, "truncated": next_line is not None}


_TOKEN_RE = re.compile(r"[^\W_]+")


def _tokens(text):
    return set(_TOKEN_RE.findall(text.casefold()))


# Search ranks every entry on every call. These caches keep what depends only
# on an entry's text, keyed by that text, so an unchanged document is not
# re-tokenized, re-parsed or re-hashed by a long-lived server. Document text
# comes from index._read_doc, which returns the same string object while the
# file is unchanged, so the key's hash is computed once.
@lru_cache(maxsize=4096)
def _summary(path, title, body, status, is_doc):
    """Per-entry facts every query needs: match text, tokens, digests, status."""
    return {
        "haystack": (path + " " + title + " " + body).casefold(),
        "identity": frozenset(_tokens(path + " " + title)),
        "tokens": frozenset(_tokens(body)),
        "entry_digest": index._entry_digest(title, body, status),
        "digest": _digest(body) if is_doc else None,
        "declared": markdown.status(body) if is_doc else {},
    }


@lru_cache(maxsize=512)
def _layout(body, is_doc):
    """Lines, sections and per-line tokens, needed only for matching entries."""
    lines = body.splitlines()
    sections = _sections(lines) if is_doc else []
    folded = tuple(line.casefold() for line in lines)
    line_tokens = tuple(frozenset(_TOKEN_RE.findall(line)) for line in folded)
    starts = [(0, None)] if not sections or sections[0]["start_line"] != 1 else []
    starts.extend((section["start_line"] - 1, section["heading"]) for section in sections)
    segments = []
    for pos, (start, heading) in enumerate(starts):
        end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        if end > start:
            segments.append((start, end, heading, frozenset().union(*line_tokens[start:end]),
                             frozenset(_tokens(heading or ""))))
    headings = tuple(frozenset(_tokens(section["heading"])) for section in sections)
    return lines, sections, folded, line_tokens, tuple(segments), headings


def _passage(layout, phrase, terms):
    """Choose a passage by phrase, section matches, then local term density."""
    lines, _, folded, line_tokens, segments, _ = layout
    best = (-1, -1, -1, 0)
    anchor = (0, None)
    for start, end, heading, passage_tokens, heading_tokens in segments:
        line = max(range(start, end), key=lambda i: (
            phrase in folded[i], len(terms & line_tokens[i]), -len(lines[i]),
        ))
        score = (phrase in folded[line],
                 len(terms & passage_tokens) + 2 * len(terms & heading_tokens),
                 len(terms & line_tokens[line]), -line)
        if score > best:
            best, anchor = score, (line, heading)
    return anchor


def _document_weight(kind, path, inactive):
    # Match the FTS precedence. D41 overrides authority for historical docs.
    if inactive:
        return index.INACTIVE_FACTOR
    if kind == "doc" and path in index._AUTHORITATIVE_DOCS:
        return index._AUTH_DOC_BOOST
    return 1


def fuse_search_hits(hits):
    """Combine lexical and semantic ranks on a common reciprocal-rank scale."""
    for hit in hits:
        hit["rank_score"] = 0.0
    for key in ("score", "semantic_similarity"):
        ordered = sorted((hit for hit in hits if hit.get(key, 0) > 0),
                         key=lambda hit: -hit[key])
        previous = None
        rank = 0
        for position, hit in enumerate(ordered, 1):
            if hit[key] != previous:
                previous = hit[key]
                rank = position
            hit["rank_score"] += 1 / (60 + rank)
    for hit in hits:
        hit["rank_score"] *= _document_weight(
            hit.get("source_kind"), hit["source_ref"], hit.get("inactive"))
    hits.sort(key=lambda hit: (-hit["rank_score"], -hit.get("semantic_similarity", 0), -hit["score"]))


def _semantic_passage(lines, sections, match):
    _, heading, piece = match
    fragment = piece.partition("\n")[2].strip()
    body = "\n".join(lines)
    start = body.find(fragment) if fragment else -1
    if start >= 0:
        line = body.count("\n", 0, start)
        heading = next((s["heading"] for s in reversed(sections) if s["start_line"] <= line + 1), heading)
        return line, heading, index._fallback_snippet(fragment, [])
    line = next((s["start_line"] - 1 for s in sections if s["heading"] == heading), 0)
    return line, heading, index._fallback_snippet(fragment or piece, [])


def categories(value):
    """Normalize an optional record category filter to a frozenset or None."""
    if value is None:
        return None
    items = [value] if isinstance(value, str) else value
    if isinstance(items, (set, frozenset, tuple)):
        items = list(items)
    if (not isinstance(items, list) or not items or len(items) > len(KNOWLEDGE_CATEGORIES)
            or any(item not in KNOWLEDGE_CATEGORIES for item in items)):
        raise ValidationError("category", "use one or more of: " + ", ".join(KNOWLEDGE_CATEGORIES))
    return frozenset(items)


def search(sync, query, *, kind=None, doc_kind=None, folder=None, recursive=True, reports_only=False,
           semantic=None, category=None):
    """Rank a consistent live snapshot, including files absent from the index.

    ``category`` restricts record hits to those categories; document hits are unaffected.
    """
    if not query.strip():
        raise ValidationError("query", "must be a non-blank string")
    wanted = categories(category)
    if wanted is not None and (kind == "doc" or doc_kind is not None or folder is not None):
        raise ValidationError("category", "filters records; do not combine it with documents only")
    if kind == "record" and (doc_kind is not None or folder is not None):
        raise ValidationError(
            "kind", "record cannot be combined with folder or doc_kind"
        )
    prefix = relative_path(folder) if folder else None
    entries = []
    if kind != "doc" and not doc_kind and not prefix:
        entries.extend(("record", r.id, r.id, index._record_body(r), r)
                       for r in sync.list_knowledge()
                       if wanted is None or r.category in wanted)
    if kind != "record":
        entries.extend(("doc", path, title, body, None)
                       for path, title, body in index._iter_docs(sync.root)
                       if in_scope(path, prefix, recursive)
                       and (not (doc_kind or reports_only)
                            or index.classify_doc_kind(path) == (doc_kind or "report")))
    stored = {}
    try:
        if index.index_path(sync).is_file():
            conn = index._open_readonly(index.index_path(sync))
            try:
                stored = {(row[0], row[1]): row[2] for row in conn.execute(
                    "SELECT source_kind, source_ref, digest FROM indexed_docs")}
            finally:
                conn.close()
    except sqlite3.Error:
        pass
    hits = []
    semantic_matches, diagnostic = semantic.matches(sync, entries) if semantic else ({}, None)
    current = 0
    terms = _tokens(query) - index._QUESTION_WORDS
    terms = terms or _tokens(query)
    phrase = query.strip().casefold()
    for source_kind, path, title, body, record in entries:
        status = record.status if record else ""
        summary = _summary(path, title, body, status, record is None)
        current += stored.get((source_kind, path)) == summary["entry_digest"]
        identity = summary["identity"]
        matched = terms & (identity | summary["tokens"])
        exact = phrase in summary["haystack"]
        lexical = exact or len(matched) >= (2 if len(terms) >= 4 else 1)
        semantic_match = semantic_matches.get((source_kind, path))
        if not lexical and semantic_match is None:
            continue
        layout = _layout(body, record is None)
        lines, sections = layout[0], layout[1]
        line, section = _passage(layout, phrase, matched)
        snippet = index._fallback_snippet(lines[line] if lines else "", sorted(matched))
        heading_matches = max((len(matched & heading) for heading in layout[5]), default=0)
        score = (4 * len(matched) + 3 * len(matched & identity) + 2 * heading_matches + 5 * exact
                 if lexical else 0)
        declared = dict(summary["declared"])
        score *= _document_weight(source_kind, path, declared.get("inactive"))
        hit = {"source_kind": source_kind, "source_ref": path, "title": title,
               "score": score, "snippet": snippet, "matched_terms": sorted(matched),
               "matched_by": ["live_text"] if lexical else [],
               "strength": "strong" if exact or matched == terms else "partial"}
        if lexical and heading_matches:
            hit["matched_by"].append("heading")
        if semantic_match is not None:
            hit["matched_by"].append("semantic")
            hit["semantic_similarity"] = semantic_match[0]
            if not lexical:
                hit["strength"] = "semantic"
            # A semantic chunk may cover an entire log. Keep a lexical match
            # on a specific entry title instead of jumping to the first entry.
            entry_match = lexical and section and _tokens(section) & matched
            if not record and not exact and not entry_match:
                line, section, hit["snippet"] = _semantic_passage(lines, sections, semantic_match)
        if record:
            hit.update(record_id=path, revision=record.revision, status=status,
                       category=record.category,
                       needs_review=bool(record.disputed_by or record.review_reasons),
                       review_reason_codes=[item["reason"] for item in record.review_reasons])
        else:
            hit.update(doc_kind=index.classify_doc_kind(path), start_line=line + 1,
                       section=section, digest=summary["digest"], **declared)
            try:
                hit["modified_at"] = _modified(sync.root / path)
            except OSError:
                pass
        hits.append(hit)
    hits.sort(key=lambda hit: (-hit["score"], hit["source_kind"], hit["source_ref"]))
    result = {"mode": "live_text", "query": query, "hits": hits,
              "coverage": {"eligible_readable": len(entries), "indexed_current": current,
                           "missing_or_stale": len(entries) - current}}
    # Summarize the whole query before pagination. Index gaps do not imply
    # missing lexical results because every readable entry was scanned.
    result["coverage"]["index_complete"] = current == len(entries)
    if not hits:
        result["match"] = "none"
    elif all(hit["strength"] == "partial" for hit in hits):
        result["match"] = "partial"
    if diagnostic is not None:
        result["semantic"] = diagnostic
        if diagnostic["status"] == "used":
            result["mode"] = "hybrid"
            fuse_search_hits(hits)
    return result
