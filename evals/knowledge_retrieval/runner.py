"""Offline knowledge-retrieval baseline eval (KNOWLEDGE-001 Phase 0).

Twenty fixed questions whose ground-truth answers live in current project
documents (``Docs/Architecture.md``, ``AGENTS.md``, the technical reference and the
current Docs tree). The baseline is a plain case-insensitive substring count
over a fixed document set: each query term is counted in each document, the
documents are ranked by the summed count, and a question scores a hit when
its answer document appears in the top 3.

The pass condition is structural, not an accuracy floor: the corpus must be
well formed, every declared answer must exist and contain its recorded ground
truth, and the ranking must be deterministic. The reported ``top3_accuracy``
is the baseline Phase 1 must beat (KNOWLEDGE-001 §4).

When ``agent_sync.knowledge_index`` is importable and the project has a
readable database, the same questions are also measured against its
``search_index`` under ``optional_index``. That block never affects ``ok``:
it is advisory, because the index is derived and may be absent or stale. No
network, no LLM, and no write to ``state.db`` or ``index.db`` is made.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORPUS = Path(__file__).with_name("corpus.json")
TOP_K = 3
EXPECTED_QUESTIONS = 20

# The fixed document set keeps the baseline comparable across runs; new
# documents do not silently change an old score. Phase 1's index may search
# a wider tree, which is measured separately.
DOCS = (
    "AGENTS.md",
    "Docs/Technical-reference.md",
    "Docs/Architecture.md",
    "Docs/Roadmap.md",
    "Docs/Tasks/TEMPLATE.md",
    "Docs/Plans/KNOWLEDGE-001-knowledge-database.md",
    "Docs/Plans/PLAN-004-agy-headless.md",
    "Docs/Handoffs/AUDIT-002-agent-prompts.md",
)

_TERM_RE = re.compile(r"[a-z0-9][a-z0-9_.+-]*")


def _terms(text: str) -> list[str]:
    """Lowercase alphanumeric terms; punctuation splits words (deterministic)."""
    return _TERM_RE.findall(str(text).casefold())


def _load_documents() -> dict[str, str]:
    documents = {}
    for relative in DOCS:
        path = ROOT / relative
        try:
            documents[relative] = path.read_text(encoding="utf-8-sig")  # D12
        except (OSError, UnicodeDecodeError):
            documents[relative] = ""
    return documents


def rank_documents(query: str, documents: dict[str, str]) -> list[dict]:
    """Plain substring ranking: summed term counts, then the path as a tie-break."""
    terms = _terms(query)
    ranked = []
    for relative, text in documents.items():
        haystack = text.casefold()
        score = sum(haystack.count(term) for term in terms)
        ranked.append({"doc": relative, "score": score})
    ranked.sort(key=lambda hit: (-hit["score"], hit["doc"]))
    return ranked


def _validate(questions: list[dict], documents: dict[str, str]) -> list[str]:
    failures: list[str] = []
    if len(questions) != EXPECTED_QUESTIONS:
        failures.append(
            f"corpus has {len(questions)} questions, expected "
            f"{EXPECTED_QUESTIONS}"
        )
    identifiers: set[str] = set()
    for index, question in enumerate(questions):
        identifier = question.get("id")
        where = f"question {index + 1}"
        if not isinstance(identifier, str) or not identifier.strip():
            failures.append(f"{where}: missing id")
            continue
        where = f"question {identifier!r}"
        if identifier in identifiers:
            failures.append(f"{where}: duplicate id")
        identifiers.add(identifier)
        for field in ("question", "query", "answer_doc"):
            value = question.get(field)
            if not isinstance(value, str) or not value.strip():
                failures.append(f"{where}: missing {field}")
        answer = question.get("answer_doc")
        if answer not in documents:
            failures.append(f"{where}: answer doc {answer!r} is not in the set")
            continue
        must_contain = question.get("must_contain")
        if not isinstance(must_contain, list) or not must_contain:
            failures.append(f"{where}: must_contain must be a non-empty list")
            continue
        haystack = documents[answer].casefold()
        for item in must_contain:
            if not isinstance(item, str) or not item:
                failures.append(f"{where}: must_contain has a non-string item")
            elif item.casefold() not in haystack:
                failures.append(
                    f"{where}: answer doc {answer!r} does not contain {item!r}"
                )
    return failures


def _evaluate(questions: list[dict], documents: dict[str, str]) -> list[dict]:
    results = []
    for question in questions:
        ranked = rank_documents(question["query"], documents)
        top = [hit["doc"] for hit in ranked[:TOP_K]]
        answer = question["answer_doc"]
        rank = next(
            (position for position, hit in enumerate(ranked, start=1)
             if hit["doc"] == answer),
            None,
        )
        results.append({
            "id": question["id"],
            "answer_doc": answer,
            "hit": answer in top,
            "rank": rank,
            "top3": top,
            "ok": answer in top,
        })
    return results


def _summarize(results: list[dict]) -> dict:
    hits = sum(1 for result in results if result["hit"])
    total = len(results)
    return {
        "questions": total,
        "top3_hits": hits,
        "top3_accuracy": round(hits / total, 4) if total else 0.0,
        "misses": [result["id"] for result in results if not result["hit"]],
    }


def _optional_index(questions: list[dict]) -> dict:
    """Measure the derived recall index when it is importable; advisory only."""
    try:
        from agent_sync import knowledge_index
    except ImportError:
        return {
            "evaluated": False,
            "reason": "agent_sync.knowledge_index is not available",
        }
    from agent_sync.core import AgentSync

    try:
        with AgentSync.open_readonly(ROOT) as sync:
            answers = []
            modes = set()
            for question in questions:
                found = knowledge_index.search_index(
                    sync, ROOT, question["query"], limit=TOP_K, kind="doc",
                )
                modes.add(found.get("mode"))
                docs = [
                    hit.get("source_ref")
                    for hit in found.get("hits") or []
                    if hit.get("source_kind") == "doc"
                ]
                answers.append(docs)
    except Exception as exc:  # a derived index must never break the suite
        return {
            "evaluated": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }

    results = []
    for question, docs in zip(questions, answers):
        top = [doc for doc in docs if isinstance(doc, str)][:TOP_K]
        results.append({
            "id": question["id"],
            "answer_doc": question["answer_doc"],
            "hit": question["answer_doc"] in top,
            "top3": top,
            "ok": question["answer_doc"] in top,
        })
    summary = _summarize(results)
    return {
        "evaluated": True,
        "mode": sorted(mode for mode in modes if isinstance(mode, str)),
        "summary": summary,
        "questions": results,
    }


def run_knowledge_retrieval(corpus_path: Path | None = None) -> dict:
    path = Path(corpus_path) if corpus_path is not None else CORPUS
    try:
        corpus = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "corpus": path.name,
            "failures": [f"cannot read corpus: {type(exc).__name__}: {exc}"],
        }
    if not isinstance(corpus, dict) or corpus.get("schema_version") != 1:
        return {
            "ok": False,
            "corpus": path.name,
            "failures": ["corpus must be an object with schema_version 1"],
        }
    raw_questions = corpus.get("questions")
    if not isinstance(raw_questions, list):
        return {
            "ok": False,
            "corpus": path.name,
            "failures": ["corpus.questions must be a list"],
        }

    documents = _load_documents()
    failures = _validate(raw_questions, documents)
    results = _evaluate(raw_questions, documents) if not failures else []
    # Determinism: the exact same inputs must produce the exact same ranking.
    deterministic = not failures and _evaluate(raw_questions, documents) == results
    if not deterministic and not failures:
        failures.append("substring ranking is not deterministic")

    summary = _summarize(results) if results else {
        "questions": len(raw_questions), "top3_hits": 0,
        "top3_accuracy": 0.0, "misses": [],
    }
    return {
        "ok": not failures,
        "corpus": path.name,
        "baseline": {
            "mode": "plain-substring",
            "top_k": TOP_K,
            "documents": len(DOCS),
        },
        "summary": summary,
        "failures": failures,
        "questions": results,
        "optional_index": (
            _optional_index(raw_questions) if not failures else {
                "evaluated": False, "reason": "corpus is not valid",
            }
        ),
    }
