"""Run the whole offline eval suite and print one deterministic JSON report.

Usage, from the repository root::

    python -m evals.run_all
    python evals/run_all.py

Exit status is 0 only when every eval passes. No network, LLM or real
delegation is used.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    # Allow ``python evals/run_all.py`` without an installed package.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run() -> dict:
    from evals.context_selection.runner import run_context_selection
    from evals.delegation_outcomes.runner import run_delegation_outcomes
    from evals.knowledge_retrieval.runner import run_knowledge_retrieval
    from evals.memory import run_memory

    context_selection = run_context_selection()
    delegation_outcomes = run_delegation_outcomes()
    knowledge_retrieval = run_knowledge_retrieval()
    memory = run_memory()
    return {
        "ok": bool(
            context_selection["ok"]
            and delegation_outcomes["ok"]
            and knowledge_retrieval["ok"]
            and memory["ok"]
        ),
        "context_selection": context_selection,
        "delegation_outcomes": delegation_outcomes,
        "knowledge_retrieval": knowledge_retrieval,
        "memory": memory,
    }


def main() -> int:
    report = run()
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
