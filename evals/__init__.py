"""Offline, deterministic evaluation corpus for AgentSync (TASK-031).

Developer-side only: nothing here is imported by the runtime package. The
suite makes no network or LLM calls and uses fixed fixtures, so the same
inputs produce the same report on every run and on every platform.

Run everything with::

    python -m evals.run_all

or, from the repository root, ``python evals/run_all.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make ``agent_sync`` importable when the suite is run as a plain script from
# the repository root without installing the package.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))