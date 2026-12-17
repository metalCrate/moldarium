"""Handoff-to-draft knowledge promotion and dedup (Architecture D36).

Deterministic extraction of candidate knowledge records from a handoff's
``## Knowledge to record`` section (KNOWLEDGE-001 Phase 2). No LLM calls, no
network (D29). ``propose_promotions`` is strictly read-only and works on
``AgentSync.open_readonly``; ``apply_promotions`` creates only new
``status="proposed"`` drafts (never ``accepted``, D10) with the handoff path
as evidence, and is idempotent on re-run.

Parsing rules (deterministic, BOM-safe per D12):
- The section is the case-insensitive H2 heading ``## Knowledge to record``;
  fenced code blocks (``` or ~~~) are ignored everywhere. The section ends
  at the next H1/H2 heading outside fences.
- Top-level bullets (``-`` or ``*`` at column 0) start candidates. Indented
  continuation lines and sub-bullets belong to the current candidate.
- An inline ``[prefix]`` sets the category (``decision``, ``fact``,
  ``constraint``, ``architecture``, ``convention``; real category names from
  ``models.KNOWLEDGE_CATEGORIES`` also pass). Aliases map to the stored
  categories: fact->finding, constraint->invariant, architecture->decision,
  convention->specification, runbook/howto/how_to->procedure. The default category
  is ``finding``.
- ``id:`` / ``category:`` / ``files:`` / ``statement:`` / ``rationale:``
  fields are read from sub-bullets, or inline when the bullet itself starts
  with a recognized ``key:`` marker (values may span continuation lines).
- Without an explicit valid id, the candidate id is
  ``<handoff-stem-slug>.<index>`` (1-based item position, stable under caps).
- ``files`` values split on commas when present, otherwise on whitespace;
  surrounding backticks/quotes and trailing prose punctuation are stripped,
  backslashes become ``/`` (D11), and entries that are not valid
  project-relative paths are dropped.

Python 3.11+ stdlib only; Windows (paths with spaces, PowerShell BOMs) and
POSIX compatible.
"""

from __future__ import annotations

import hashlib
import re
import string
from pathlib import Path

from . import knowledge_index
from .errors import AgentSyncError, ValidationError
from .models import (
    KNOWLEDGE_CATEGORIES,
    _normalize_changed_path,
    is_int,
    validate_knowledge_id,
)

# Statuses whose records only the user may revise (D10); apply never touches
# them, and never overwrites any existing record at all (create-only).
_PROTECTED_STATUSES = frozenset({"accepted", "superseded", "invalidated"})

_DEFAULT_CATEGORY = "finding"
_CATEGORY_ALIASES = {
    "fact": "finding",
    "constraint": "invariant",
    "architecture": "decision",
    "convention": "specification",
    "runbook": "procedure",
    "howto": "procedure",
    "how_to": "procedure",
}

# Surrounding punctuation stripped by normalize_statement: ASCII punctuation
# plus common Unicode quotes/dashes/ellipsis (PowerShell and prose artifacts).
_STRIP_PUNCT = string.punctuation + "‘’“”„‟…–—«»"

_SECTION_TITLE = "knowledge to record"
_H2_RE = re.compile(r"^##\s+(.*?)\s*#*\s*$")
_ANY_HEADING_RE = re.compile(r"^(#{1,6})(?:\s|$)")
_BULLET_RE = re.compile(r"^[-*](?:\s+(.*))?$")
_PREFIX_RE = re.compile(r"^\[([a-z_]+)\]\s*(.*)$", re.IGNORECASE)
_FIELD_KEYS = ("id", "category", "files", "statement", "rationale")
_FIELD_KEY_RE = re.compile(
    r"^(id|category|files|statement|rationale)\s*:\s*(.*)$", re.IGNORECASE
)
_INLINE_SPLIT_RE = re.compile(
    r"(?:^|(?<=\s))(id|category|files|statement|rationale)\s*:\s*",
    re.IGNORECASE,
)
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")

_MAX_STATEMENT = 4000  # models.validate_knowledge limit
_MAX_ID = 200  # models.validate_knowledge_id limit


# ---------------------------------------------------------------------------
# Normalization and fingerprints
# ---------------------------------------------------------------------------


def normalize_statement(text: str) -> str:
    """Lowercase, collapse whitespace, strip surrounding punctuation.

    Two statements with the same normalized form are exact duplicates for
    promotion purposes (D36). Deterministic and total: any str maps to a str.
    """
    collapsed = " ".join(text.split()).lower()
    return collapsed.strip(_STRIP_PUNCT + string.whitespace)


def statement_fingerprint(text: str) -> str:
    """SHA-256 hex digest of ``normalize_statement(text)`` (UTF-8)."""
    return hashlib.sha256(normalize_statement(text).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Extraction (read-only, deterministic)
# ---------------------------------------------------------------------------


def _slug(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")
    return slug or "handoff"


def _generated_id(stem_slug: str, index: int) -> str:
    suffix = f".{index}"
    stem = stem_slug[: _MAX_ID - len(suffix)].rstrip("-") or "handoff"
    return stem + suffix


def _resolve_category(raw: str | None) -> str:
    if raw:
        key = raw.strip().strip("`\"'").lower()
        if key in KNOWLEDGE_CATEGORIES:
            return key
        if key in _CATEGORY_ALIASES:
            return _CATEGORY_ALIASES[key]
    return _DEFAULT_CATEGORY


def _clean_statement(text: str) -> str:
    statement = " ".join(text.split())
    if (
        len(statement) >= 2
        and statement[0] == statement[-1]
        and statement[0] in "\"'`"
    ):
        statement = statement[1:-1].strip()
    return statement[:_MAX_STATEMENT]


def _parse_files(raw: str) -> list[str]:
    separator = "," if "," in raw else None
    parts = raw.split(separator) if separator else raw.split()
    files: list[str] = []
    for part in parts:
        # Prose punctuation first, then wrapping quotes/backticks:
        # "`src/c.py`." -> "src/c.py".
        cleaned = part.strip().rstrip(".,;").strip("`\"'").strip()
        if not cleaned:
            continue
        try:
            normalized = _normalize_changed_path(cleaned, "files")
        except ValidationError:
            continue  # absolute paths, '..' segments: not project evidence
        if normalized not in files:
            files.append(normalized)
    return files


def _section_lines(text: str):
    """Yield the raw lines under ``## Knowledge to record`` (fences ignored)."""
    fence = ""
    in_section = False
    for line in text.splitlines():
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        if not in_section:
            match = _H2_RE.match(stripped)
            if match and match.group(1).strip().casefold() == _SECTION_TITLE:
                in_section = True
            continue
        heading = _ANY_HEADING_RE.match(stripped)
        if heading:
            if len(heading.group(1)) <= 2:
                break  # the next H1/H2 ends the section
            continue  # deeper headings are not items
        yield line


def _collect_items(lines) -> list[dict]:
    """Group section lines into bullet items with their indented rest lines."""
    items: list[dict] = []
    current: dict | None = None
    for line in lines:
        if not line.strip():
            continue  # blank lines keep the current item open (loose lists)
        match = _BULLET_RE.match(line)
        if match:  # column-0 bullet starts a new item
            current = {"first": (match.group(1) or "").strip(), "rest": []}
            items.append(current)
            continue
        if current is None:
            continue  # prose before the first bullet is not a candidate
        if line[0] in " \t":
            current["rest"].append(line.strip())
            continue
        current = None  # column-0 prose ends the item
    return items


def _parse_item(item: dict, stem_slug: str, index: int) -> dict | None:
    fields: dict[str, str] = {}
    plain_rest: list[str] = []
    for line in item["rest"]:
        match = _BULLET_RE.match(line)
        content = (match.group(1) or "").strip() if match else line
        field = _FIELD_KEY_RE.match(content)
        if field:
            fields.setdefault(field.group(1).lower(), field.group(2).strip())
        else:
            plain_rest.append(content)

    first = item["first"]
    prefix = _PREFIX_RE.match(first)
    if prefix:
        first = prefix.group(2).strip()
    if _FIELD_KEY_RE.match(first):
        # Inline ``key: value`` pairs; values may span continuation lines.
        text = " ".join([first] + plain_rest)
        parts = _INLINE_SPLIT_RE.split(text)
        pairs = iter(parts[1:])
        for key, value in zip(pairs, pairs):
            # Inline values are prose-separated: drop trailing commas/semicolons
            # so "`inline.demo`," validates as the id inline.demo.
            fields.setdefault(key.lower(), value.strip().rstrip(",;").strip())
        statement = fields.pop("statement", "")
    else:
        statement = " ".join([first] + plain_rest)
    if prefix:
        fields.setdefault("category", prefix.group(1).lower())

    statement = _clean_statement(statement)
    if not statement:
        return None

    raw_id = fields.get("id", "").strip().strip("`\"'")
    try:
        knowledge_id = validate_knowledge_id(raw_id) if raw_id else None
    except ValidationError:
        knowledge_id = None
    if knowledge_id is None:
        knowledge_id = _generated_id(stem_slug, index)

    rationale = " ".join(fields.get("rationale", "").split()) or None
    return {
        "id": knowledge_id,
        "category": _resolve_category(fields.get("category")),
        "statement": statement,
        "files": _parse_files(fields.get("files", "")),
        "rationale": rationale,
        "fingerprint": statement_fingerprint(statement),
    }


def _read_handoff(handoff_path: Path, root: Path) -> tuple[str, list[dict]]:
    """Read and parse a handoff; return (relative POSIX path, all candidates).

    The handoff must lie inside *root* (D11). Relative paths resolve against
    root, or against the cwd when they exist only there (mirrors the CLI's
    ``--file`` handling). Decoded ``utf-8-sig`` (D12, PowerShell BOMs).
    """
    root = Path(root).resolve()
    path = Path(handoff_path)
    if not path.is_absolute():
        if not (root / path).exists() and path.exists():
            path = path.absolute()
        else:
            path = root / path
    path = path.resolve()
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        raise ValidationError("handoff", f"outside the project: {handoff_path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AgentSyncError(f"cannot read {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8-sig")  # D12
    except UnicodeDecodeError as exc:
        raise AgentSyncError(f"{path} is not valid UTF-8: {exc}") from exc

    stem_slug = _slug(path.stem)
    candidates: list[dict] = []
    for index, item in enumerate(_collect_items(_section_lines(text)), start=1):
        candidate = _parse_item(item, stem_slug, index)
        if candidate is not None:
            candidate["evidence_path"] = rel
            candidates.append(candidate)
    return rel, candidates


def _check_max_drafts(max_drafts: int) -> None:
    if not is_int(max_drafts) or max_drafts < 0:
        raise ValidationError("max_drafts", "must be a non-negative integer")


def extract_candidates(
    handoff_path: Path, root: Path, *, max_drafts: int = 10
) -> list[dict]:
    """Deterministically extract up to *max_drafts* candidate records.

    No section means an empty list, never an error. Each candidate carries
    ``id``, ``category``, ``statement``, ``files``, ``rationale``,
    ``fingerprint`` and the project-relative POSIX ``evidence_path``.
    Reads only; never writes anything.
    """
    _check_max_drafts(max_drafts)
    _rel, candidates = _read_handoff(handoff_path, root)
    return candidates[:max_drafts]


# ---------------------------------------------------------------------------
# Proposal (strictly read-only) and apply (create-only drafts)
# ---------------------------------------------------------------------------


def propose_promotions(
    sync, root: Path, handoff_path: Path, *, max_drafts: int = 10
) -> dict:
    """Dry-run promotion proposal (D36). Strictly read-only.

    Flags exact normalized duplicates against active records
    (``duplicate_of``) and attaches up to 3 similar existing record ids and
    scores from the derived index (D34; substring fallback when absent).
    Works on ``AgentSync.open_readonly``; never writes state.db or index.db.
    """
    _check_max_drafts(max_drafts)
    rel, all_candidates = _read_handoff(handoff_path, root)
    candidates = all_candidates[:max_drafts]
    truncated = len(all_candidates) - len(candidates)

    by_fingerprint: dict[str, str] = {}
    for record in sync.list_knowledge(include_inactive=False):
        by_fingerprint.setdefault(statement_fingerprint(record.statement), record.id)

    duplicates = 0
    for candidate in candidates:
        duplicate_of = by_fingerprint.get(candidate["fingerprint"])
        candidate["duplicate_of"] = duplicate_of
        if duplicate_of is not None:
            duplicates += 1
        result = knowledge_index.search_index(
            sync, root, candidate["statement"], limit=3, kind="record"
        )
        candidate["similar"] = [
            {"id": hit["source_ref"], "score": hit["score"]}
            for hit in result["hits"]
        ]
    return {
        "handoff": rel,
        "candidates": candidates,
        "duplicates": duplicates,
        "actionable": len(candidates) - duplicates,
        "truncated": truncated,
    }


def apply_promotions(
    sync,
    root: Path,
    handoff_path: Path,
    *,
    max_drafts: int = 10,
    session_id: str | None = None,
    author_kind: str = "unknown",
) -> dict:
    """Write non-duplicate candidates as ``status="proposed"`` drafts (D36).

    Create-only (``expected_revision=0``): duplicates, ids that already exist
    (``protected`` for accepted/superseded/invalidated, ``exists`` otherwise)
    and repeated statements within the run are skipped, never overwritten
    (D10). Idempotent: a second run on the same handoff writes 0 records.
    Authorship follows ``put_knowledge``: pass a registered *session_id* or
    ``author_kind="user"``.
    """
    result = propose_promotions(sync, root, handoff_path, max_drafts=max_drafts)
    existing = {r.id: r for r in sync.list_knowledge(include_inactive=True)}
    seen: dict[str, str] = {}
    for record in sync.list_knowledge(include_inactive=False):
        seen.setdefault(statement_fingerprint(record.statement), record.id)

    written = 0
    for candidate in result["candidates"]:
        candidate["written"] = False
        candidate["skip_reason"] = None
        if candidate["duplicate_of"] is not None:
            candidate["skip_reason"] = "duplicate"
            continue
        current = existing.get(candidate["id"])
        if current is not None:
            candidate["skip_reason"] = (
                "protected"
                if current.status in _PROTECTED_STATUSES
                else "exists"
            )
            continue
        if candidate["fingerprint"] in seen:
            candidate["skip_reason"] = "duplicate"  # repeated in this run
            continue
        if session_id is None and author_kind != "user":
            raise ValidationError(
                "author_kind",
                "knowledge writes require a session or author_kind='user'; "
                "pass --session or --as-user",
            )
        record = {
            "id": candidate["id"],
            "category": candidate["category"],
            "statement": candidate["statement"],
            "status": "proposed",
            "evidence": [result["handoff"]],
            "files": candidate["files"],
        }
        if candidate["rationale"]:
            record["rationale"] = candidate["rationale"]
        sync.put_knowledge(
            record,
            expected_revision=0,
            session_id=session_id,
            author_kind=author_kind,
        )
        candidate["written"] = True
        written += 1
        seen[candidate["fingerprint"]] = candidate["id"]
    result["written"] = written
    return result
