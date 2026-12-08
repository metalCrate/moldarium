"""Offline context-selection eval (TASK-031).

Two selections are measured for each fixture case:

* ``reference`` — a small deterministic selector implementing the ranking
  TASK-025/TASK-030 describe: accepted global invariants, then scoped accepted
  records, then disputed/review, then scoped unaccepted, then remaining
  accepted, then other active records, with recency and ID tie-breaks. It is
  the corpus baseline, not runtime code.
* ``production`` — the real ``agent_sync.context.build_snapshot`` output. Only
  invariants that already hold are asserted (determinism, the 9,000-character
  cap, every accepted global invariant shown, no duplicate record lines). The
  scoped-exclusion expectations are reported against production but not
  enforced, because scope selection (TASK-030) has not landed in this tree;
  the summary line is the before/after measurement.

No network, no LLM, no database: the inputs are fixture dicts.
"""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path

from agent_sync import context

CORPUS = Path(__file__).with_name("corpus.json")
_INACTIVE = frozenset({"superseded", "invalidated"})
_RECORD_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9_.-]*) r(\d+) \(")


def _normalize(value: object) -> str:
    text = str(value).replace("\\", "/")
    if not text:
        return "."
    return posixpath.normpath(text)


def _under(path: str, prefix: str) -> bool:
    path, prefix = _normalize(path), _normalize(prefix).rstrip("/")
    if prefix in ("", "."):
        return False
    return path == prefix or path.startswith(prefix + "/")


def _files(record: dict) -> list[str]:
    return [_normalize(item) for item in record.get("files") or []]


def _is_scoped(record: dict, cwd: str, recent: list[str], systems: list[str]) -> bool:
    files = _files(record)
    if cwd and cwd != ".":
        if any(_under(item, cwd) for item in files):
            return True
    for item in files:
        for recent_path in recent:
            normalized = _normalize(recent_path)
            if item == normalized or _under(item, normalized) or _under(normalized, item):
                return True
            if posixpath.dirname(item) == posixpath.dirname(normalized):
                return True
    system = record.get("system")
    return bool(system and systems and system in systems)


def _global_invariant(record: dict) -> bool:
    return (
        record.get("status") == "accepted"
        and record.get("category") == "invariant"
        and not record.get("files")
        and not record.get("system")
    )


def _group(record: dict, cwd: str, recent: list[str], systems: list[str]) -> int | None:
    status = record.get("status")
    if status in _INACTIVE:
        return None
    scoped = _is_scoped(record, cwd, recent, systems)
    if _global_invariant(record):
        return 0
    if status == "accepted" and scoped:
        return 1
    if record.get("disputed_by") or record.get("review_reasons"):
        return 2
    if scoped:
        return 3
    if status == "accepted":
        return 4
    return 5


def _recency(record: dict) -> int:
    value = record.get("recency", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def select_records(case: dict) -> tuple[list[dict], int]:
    """Reference selection and its used character count (including newlines)."""
    budget = int(case.get("budget_chars", 9000))
    cwd = _normalize(case.get("cwd", ""))
    recent = list(case.get("recent_paths") or [])
    systems = list(case.get("systems") or [])

    ranked: list[tuple[int, int, str, dict]] = []
    seen: set[str] = set()
    for record in case.get("records") or []:
        identifier = record.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            continue
        seen.add(identifier)
        group = _group(record, cwd, recent, systems)
        if group is None:
            continue
        ranked.append((group, -_recency(record), identifier, record))
    ranked.sort(key=lambda item: (item[0], item[1], item[2]))

    selected: list[dict] = []
    used = 0
    for group, _negative_recency, _identifier, record in ranked:
        cost = len(context.format_record(record)) + 1
        if used + cost > budget and group != 0:
            break  # ranked order: everything later is no more important
        selected.append(record)
        used += cost
    return selected, used


def _production(case: dict) -> tuple[str, list[str], bool]:
    data = {
        "revision": 0,
        "session_id": "eval",
        "cursor": 0,
        "updates": case.get("updates") or [],
        "records": case.get("records") or [],
        "files": case.get("files") or {},
    }
    text = context.build_snapshot(data)
    again = context.build_snapshot(data)
    ids = []
    for line in text.splitlines():
        match = _RECORD_LINE_RE.match(line)
        if match:
            ids.append(match.group(1))
    return text, ids, text == again


def _run_case(case: dict) -> dict:
    failures: list[str] = []
    expect = case.get("expect") or {}
    must_include = list(expect.get("must_include") or [])
    must_exclude = list(expect.get("must_exclude") or [])

    selected, used = select_records(case)
    reference_ids = [record["id"] for record in selected]
    reference_set = set(reference_ids)

    for identifier in must_include:
        if identifier not in reference_set:
            failures.append(f"reference missing required record {identifier!r}")
    for identifier in must_exclude:
        if identifier in reference_set:
            failures.append(f"reference selected excluded record {identifier!r}")
    max_chars = int(expect.get("max_chars", case.get("budget_chars", 9000)))
    if used > max_chars:
        failures.append(
            f"reference used {used} characters, over the {max_chars} budget"
        )
    if expect.get("no_duplicates", True) and len(reference_ids) != len(reference_set):
        failures.append("reference selected duplicate record IDs")
    if expect.get("empty") and reference_ids:
        failures.append("reference selected records for an empty case")

    result = {
        "id": case["id"],
        "reference": {
            "selected": reference_ids,
            "chars": used,
            "relevant_included": sum(1 for i in must_include if i in reference_set),
            "negative_controls_excluded": sum(
                1 for i in must_exclude if i not in reference_set
            ),
        },
        "failures": failures,
    }

    if case.get("evaluate_production", True):
        text, production_ids, deterministic = _production(case)
        production_set = set(production_ids)
        if not deterministic:
            failures.append("production snapshot is not deterministic")
        if len(text) > context.TOTAL_LIMIT:
            failures.append(
                f"production snapshot used {len(text)} characters, over "
                f"{context.TOTAL_LIMIT}"
            )
        if len(production_ids) != len(production_set):
            failures.append("production snapshot shows duplicate record IDs")
        for record in case.get("records") or []:
            if _global_invariant(record) and record.get("id") not in production_set:
                failures.append(
                    f"production snapshot omitted global invariant "
                    f"{record.get('id')!r}"
                )
        if expect.get("empty") and production_ids:
            failures.append("production snapshot shows records for an empty case")
        result["production"] = {
            "selected": production_ids,
            "chars": len(text),
            "deterministic": deterministic,
            "relevant_included": sum(
                1 for i in must_include if i in production_set
            ),
            "negative_controls_excluded": sum(
                1 for i in must_exclude if i not in production_set
            ),
        }
    else:
        result["production"] = {"evaluated": False}

    result["ok"] = not failures
    return result


def run_context_selection(corpus_path: Path | None = None) -> dict:
    path = Path(corpus_path) if corpus_path is not None else CORPUS
    corpus = json.loads(path.read_text(encoding="utf-8"))
    cases = [_run_case(case) for case in corpus.get("cases") or []]

    relevant_expected = sum(
        len((case.get("expect") or {}).get("must_include") or [])
        for case in corpus.get("cases") or []
    )
    negative_expected = sum(
        len((case.get("expect") or {}).get("must_exclude") or [])
        for case in corpus.get("cases") or []
    )
    summary = {
        "cases": len(cases),
        "passed": sum(1 for case in cases if case["ok"]),
        "relevant_expected": relevant_expected,
        "reference_relevant_included": sum(
            case["reference"]["relevant_included"] for case in cases
        ),
        "production_relevant_included": sum(
            (case.get("production") or {}).get("relevant_included", 0)
            for case in cases
        ),
        "negative_controls_expected": negative_expected,
        "reference_negative_controls_excluded": sum(
            case["reference"]["negative_controls_excluded"] for case in cases
        ),
        "production_negative_controls_excluded": sum(
            (case.get("production") or {}).get("negative_controls_excluded", 0)
            for case in cases
        ),
    }
    return {
        "ok": all(case["ok"] for case in cases),
        "corpus": path.name,
        "summary": summary,
        "cases": cases,
    }