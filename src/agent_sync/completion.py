"""Report the end of a delegated task to whoever is waiting for it (D25).

The delegated agent runs ``agent-sync finish``; the delegating agent runs
``agent-sync wait ID``. While claude runs or waits for a free slot, its window
holds a lock on a file.
The operating system releases it however the window ends, even if it is killed.

A report can carry completion evidence (TASK-008): the task's declared handoff
(a top-level ``Expected handoff: PATH`` line) or an explicit ``--handoff``,
referenced as ``handoff:<project-relative path>``, plus ``changed_files`` and
a ``verification`` object reused from the event model. Evidence is
self-reported; a report is a claim, not proof.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .core import AgentSync
from .db import SCHEMA_VERSION
from .errors import DatabaseError, DelegationError, ValidationError
from .locks import try_lock
from .models import Event, is_int
from .paths import database_path

ID_ENV = "AGENT_SYNC_DELEGATION"
TASK_ENV = "AGENT_SYNC_TASK"
START_GRACE = 60  # seconds for a new window to start
_ID_RE = re.compile(r"[0-9a-f]{12}")
# The canonical declaration: one top-level line, no Markdown markup. Anchored
# at column 0 so prose mentions, list items and indented examples do not count.
# The path must start with a non-whitespace character: "Expected handoff: "
# (trailing whitespace only) is an empty declaration, i.e. no declaration.
_HANDOFF_DECL_RE = re.compile(r"^Expected handoff:[ \t]*(\S.*?)[ \t]*$")
# TASK-051: a blocked report stays ``task_completed`` so ``wait`` wakes
# normally, and carries this self-reported marker. ``models`` has no blocked
# verification status, so the reference -- not the verification object -- is
# what the hub and metrics read as the outcome.
BLOCKED_REFERENCE = "outcome:blocked"
# TASK-052: optional self-reported milestones. A progress event is a
# ``message_sent`` (never ``task_completed``), so ``wait`` and the report
# lookups ignore it: a milestone never ends the task or wakes a waiter.
PROGRESS_PHASES = ("exploring", "implementing", "testing", "reporting", "blocked")
PROGRESS_LIMIT = 500


def report_outcome(references: list[str]) -> str:
    """The report's outcome: ``"blocked"`` when the marker is present, else
    ``"completed"``. A blocked report is still a report, never proof."""
    return "blocked" if BLOCKED_REFERENCE in references else "completed"


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def check_id(value: str) -> str:
    if not _ID_RE.fullmatch(value):
        raise ValidationError("delegation", f"not a delegation ID: {value!r}")
    return value


def _lock_path(database: Path, delegation: str) -> Path:
    return database.parent / "delegations" / f"{check_id(delegation)}.lock"


@contextmanager
def running(root: Path, delegation: str):
    """Mark a delegation as running for the duration of the block."""
    path = _lock_path(database_path(root), delegation)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab+") as handle:
        # A waiter may hold the lock for an instant while it checks.
        while not try_lock(handle):
            time.sleep(0.05)
        # Only now visible as started: see _has_ended.
        handle.write(b"started")
        handle.flush()
        yield


_CLAUDE_SESSION_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def publish_started(
    root: Path,
    delegation: str,
    task_rel: str,
    source: str | None = None,
    claude_session: str | None = None,
    title: str | None = None,
) -> Event:
    """Record one low-priority ``task_started`` event for a tracked delegation
    (TASK-042), authored without a session (D8): the launcher is not a
    registered session. References the task path, ``delegation:<id>`` and,
    when given, the self-reported ``source:<label>``. ``wait``, ``finish`` and
    the review lookups only match ``task_completed``, so this never affects
    them. Any failure raises; the launcher degrades it to one stderr warning
    and starts the agent regardless (criterion 4).

    ``title`` (TASK-052) is the deterministic task title extracted by
    ``delegate.extract_task_title`` — already cleaned to one line of at most
    80 characters with no provider key value — and adds ``title:<text>`` as
    the last reference when non-empty."""
    references = [task_rel, f"delegation:{check_id(delegation)}"]
    if source:
        references.append(f"source:{source}")
    if claude_session:
        if not _CLAUDE_SESSION_RE.fullmatch(claude_session):
            raise ValidationError("claude_session", "must be a lower-case UUID")
        references.append(f"claude-session:{claude_session}")
    if title:
        references.append(f"title:{title}")
    event = {
        "type": "task_started",
        "summary": f"Delegated agent started: {task_rel}",
        "references": references,
        "priority": "low",
    }
    # Never create a database as a side effect of a best-effort start record:
    # a missing project database is a failure (the launcher warns), exactly as
    # the read-only report lookup treats it.
    db_path = database_path(root)
    if not db_path.is_file():
        raise DatabaseError(f"database does not exist: {db_path}")
    with AgentSync.open(root) as sync:
        return sync.publish_event(event, session_id=None).event


def _has_ended(path: Path) -> bool | None:
    """None if claude has not started yet."""
    try:
        if path.stat().st_size == 0:
            return None
        with open(path, "rb") as handle:
            return try_lock(handle)
    except FileNotFoundError:
        return None


def _declared_handoff(root: Path, task: str) -> str | None:
    """The task's ``Expected handoff:`` declaration, or None (legacy report).

    The first canonical top-level line wins. A missing task file means no
    declaration; an existing but unreadable or non-UTF-8 one is an error, so
    evidence is never silently skipped. A task path outside the project is
    not read (``delegate`` only ever sets project-relative paths).
    """
    path = Path(task)
    if not path.is_absolute():
        path = root / path
    try:
        resolved = path.resolve()
        resolved.relative_to(root.resolve())
    except (ValueError, OSError, RuntimeError):
        return None
    try:
        raw = resolved.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValidationError("task", f"cannot read {task!r}: {exc}") from exc
    try:
        text = raw.decode("utf-8-sig")  # D12: tolerate PowerShell BOMs
    except UnicodeDecodeError as exc:
        raise ValidationError("task", f"{task!r} is not valid UTF-8: {exc}") from exc
    fence = ""
    for line in text.splitlines():
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        match = _HANDOFF_DECL_RE.match(line)
        if match:
            return match.group(1)
    return None


def _resolve_handoff(root: Path, value: str) -> str:
    """Canonical resolved project-relative POSIX path of a handoff (D11).

    The handoff must be an actual readable regular file inside the project;
    symlinks are resolved, so one pointing outside is rejected. Like publish
    --file, a relative path that exists only below the current directory is
    taken from there; absolute paths must lie inside the project.
    """
    path = Path(value).expanduser()
    if not path.is_absolute():
        candidate = root / path
        if not candidate.exists() and path.exists():
            candidate = path.absolute()
        path = candidate
    try:
        resolved = path.resolve()
        relative = resolved.relative_to(root.resolve())
    except (ValueError, OSError, RuntimeError) as exc:
        raise ValidationError("handoff", f"outside the project: {value!r}") from exc
    try:
        if not resolved.is_file():
            raise ValidationError(
                "handoff", f"not an existing regular file: {value!r}"
            )
        with open(resolved, "rb") as handle:
            handle.read(1)
    except OSError as exc:
        raise ValidationError("handoff", f"cannot read {value!r}: {exc}") from exc
    return relative.as_posix()


def finish(
    sync: AgentSync,
    summary: str,
    session_id: str | None,
    *,
    handoff: str | None = None,
    files: list[str] | None = None,
    verification: dict | None = None,
    blocked: bool = False,
) -> Event:
    """Publish the result of the delegated task this process belongs to.

    ``handoff`` overrides the task's declaration; a declared or supplied
    handoff must be a readable regular file inside the project and adds the
    reference ``handoff:<relative path>`` beside the task path and
    ``delegation:<id>``. Without either, the legacy event is unchanged.
    ``files`` (project-relative paths, as publish --file supplies) and
    ``verification`` reuse the event model's fields; both stay self-reported.

    ``blocked=True`` adds the self-reported ``outcome:blocked`` reference
    (TASK-051): the event type stays ``task_completed`` so ``wait`` wakes
    cleanly, while the hub and metrics label the outcome ``blocked``. The
    event model has no blocked verification status, so a blocked report
    without explicit evidence carries no verification object; an explicit
    ``verification`` is preserved unchanged.
    """
    delegation, task = os.environ.get(ID_ENV), os.environ.get(TASK_ENV)
    if not delegation or not task:
        raise DelegationError("finish works only in a session started by delegate")
    declared = handoff if handoff is not None else _declared_handoff(sync.root, task)
    references = [task]
    resolved_handoff: str | None = None
    if declared is not None:
        resolved_handoff = _resolve_handoff(sync.root, declared)
        references.append(f"handoff:{resolved_handoff}")
    references.append(f"delegation:{check_id(delegation)}")
    if blocked:
        references.append(BLOCKED_REFERENCE)
    event: dict = {
        "type": "task_completed",
        "summary": summary,
        "references": references,
    }
    if files:
        event["changed_files"] = list(files)
    if verification is not None:
        event["verification"] = verification
    return sync.publish_event(event, session_id=session_id).event


def progress(
    sync: AgentSync,
    message: str,
    session_id: str | None = None,
    *,
    phase: str | None = None,
) -> Event:
    """Publish one self-reported milestone for this delegated task (TASK-052).

    Like ``finish`` it requires the delegation environment; unlike ``finish``
    it publishes a low-priority ``message_sent`` (``kind:progress``), never
    ``task_completed``, so ``wait`` does not wake early and no report lookup
    matches it. *message* is a non-blank string of at most 500 characters;
    *phase*, when given, must be one of ``PROGRESS_PHASES`` and adds
    ``phase:<name>``. A milestone is a claim, not proof.
    """
    delegation, task = os.environ.get(ID_ENV), os.environ.get(TASK_ENV)
    if not delegation or not task:
        raise DelegationError("progress works only in a session started by delegate")
    if not isinstance(message, str) or not message.strip():
        raise ValidationError("message", "must be a non-blank string")
    if len(message) > PROGRESS_LIMIT:
        raise ValidationError(
            "message", f"must be at most {PROGRESS_LIMIT} characters"
        )
    if phase is not None and phase not in PROGRESS_PHASES:
        raise ValidationError(
            "phase", "must be one of: " + ", ".join(PROGRESS_PHASES)
        )
    references = [task, f"delegation:{check_id(delegation)}", "kind:progress"]
    if phase is not None:
        references.append(f"phase:{phase}")
    event = {
        "type": "message_sent",
        "summary": message,
        "references": references,
        "priority": "low",
    }
    return sync.publish_event(event, session_id=session_id).event


def _is_report(event: Event, reference: str) -> bool:
    """The D25 report rule, shared by ``wait`` and the read-only lookup."""
    return event.type == "task_completed" and reference in event.references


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
            if _is_report(event, reference):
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


def report_event(
    sync: AgentSync, delegation: str, *, since: int = 0
) -> Event | None:
    """The newest ``task_completed`` report above *since*, or None.

    One targeted, result-bounded query (``AgentSync.events_referencing`` with
    the event type and ``limit=1``) instead of walking every event page, so a
    delegation that never reported does not load the whole history. The same
    reference rule as ``wait`` (D25), as a pure read: safe on an instance
    opened with ``open_readonly``. A report is a claim, not proof; it says
    nothing about whether claude has exited.
    """
    if not is_int(since) or since < 0:
        raise ValidationError("since", "must be a non-negative integer")
    reference = f"delegation:{check_id(delegation)}"
    for event in sync.events_referencing(
        reference, event_type="task_completed", limit=1
    ):
        # events_referencing matches the reference as a whole JSON array
        # element; _is_report re-applies the shared wait rule to the row.
        if event.event_id > since and _is_report(event, reference):
            return event
    return None


def find_report(root: Path, delegation: str) -> Event | None:
    """Read-only report lookup for a delegation (TASK-016).

    Opens the project database strictly read-only (never creates, migrates
    or writes), refuses a schema that does not match the code (D3), and
    reuses the ``wait`` reference rule. *root* is resolved like every other
    caller: ``database_path`` asks git for the main worktree, so a linked git
    worktree reads the shared database of the main worktree (D2), while
    ``AGENT_SYNC_DB`` still overrides the location and a root outside git
    uses its own ``.agent-sync/runtime/state.db``. Any failure raises; the
    caller keeps the console open and preserves the original exit code or
    exception.
    """
    with AgentSync.open_readonly(root) as sync:
        version = sync.schema_version()
        if version != SCHEMA_VERSION:
            raise DatabaseError(
                f"database schema version {version} does not match the "
                f"supported version {SCHEMA_VERSION}; report not checked"
            )
        return report_event(sync, delegation)
