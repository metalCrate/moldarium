"""Report the end of a delegated task to whoever is waiting for it (D25).

The delegated agent runs ``agent-sync finish``; the delegating agent runs
``agent-sync wait ID``. While claude runs, its window holds a lock on a file.
The operating system releases it however the window ends, even if it is killed.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .core import AgentSync
from .errors import DelegationError, ValidationError
from .models import Event
from .paths import database_path

ID_ENV = "AGENT_SYNC_DELEGATION"
TASK_ENV = "AGENT_SYNC_TASK"
START_GRACE = 60  # seconds for a new window to start claude
_ID_RE = re.compile(r"[0-9a-f]{12}")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def check_id(value: str) -> str:
    if not _ID_RE.fullmatch(value):
        raise ValidationError("delegation", f"not a delegation ID: {value!r}")
    return value


def _lock_path(database: Path, delegation: str) -> Path:
    return database.parent / "delegations" / f"{check_id(delegation)}.lock"


def _try_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def running(root: Path, delegation: str):
    """Mark a delegation as running for the duration of the block."""
    path = _lock_path(database_path(root), delegation)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab+") as handle:
        # A waiter may hold the lock for an instant while it checks.
        while not _try_lock(handle):
            time.sleep(0.05)
        # Only now visible as started: see _has_ended.
        handle.write(b"started")
        handle.flush()
        yield


def _has_ended(path: Path) -> bool | None:
    """None if claude has not started yet."""
    try:
        if path.stat().st_size == 0:
            return None
        with open(path, "rb") as handle:
            return _try_lock(handle)
    except FileNotFoundError:
        return None


def finish(sync: AgentSync, summary: str, session_id: str | None) -> Event:
    """Publish the result of the delegated task this process belongs to."""
    delegation, task = os.environ.get(ID_ENV), os.environ.get(TASK_ENV)
    if not delegation or not task:
        raise DelegationError("finish works only in a session started by delegate")
    event = {
        "type": "task_completed",
        "summary": summary,
        "references": [task, f"delegation:{check_id(delegation)}"],
    }
    return sync.publish_event(event, session_id=session_id).event


def wait(
    sync: AgentSync, delegation: str, *, since: int = 0, timeout: float, poll: float = 2
) -> tuple[str, Event | None]:
    """Block until the task is ``finished`` (with its event), the session has
    ``ended`` without reporting, it was ``not_started``, or ``timeout``."""
    path = _lock_path(sync.db_path, delegation)
    reference = f"delegation:{delegation}"
    begin = time.monotonic()
    while True:
        # Checked before the events, so that a report made just before the
        # session ended is never missed.
        ended = _has_ended(path)
        for event in sync.get_events(since=since):
            if event.type == "task_completed" and reference in event.references:
                return "finished", event
            since = event.event_id
        elapsed = time.monotonic() - begin
        if ended:
            return "ended", None
        # Elsewhere the user starts the session by hand, at any time.
        if ended is None and os.name == "nt" and elapsed > START_GRACE:
            return "not_started", None
        if elapsed >= timeout:
            return "timeout", None
        time.sleep(poll)
