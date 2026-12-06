"""Detect unpublished changes (M2b, TASK-003).

Connects the pure scanner to the database: scan baselines live in the
``baselines`` table, published edits claim file digests in ``claims``, and
changes nobody claimed become one ``external_change_detected`` event.

All worktree-specific rows are keyed by ``os.path.normcase`` of the resolved
project root, because linked git worktrees share one database (D2) but have
different files. Claim paths are stored and compared normcased as well.
"""

from __future__ import annotations

import json
import os
import zlib
from dataclasses import replace
from pathlib import Path

from .db import transaction
from .errors import AgentSyncError, ValidationError
from .models import (
    Author,
    ChangeSet,
    DetectionResult,
    Event,
    canonical_content,
    is_int,
    validate_event,
)
from .scanner import (
    DEFAULT_EXCLUDE,
    IncompatibleSnapshots,
    ScanConfig,
    Snapshot,
    _compile_exclude,
    diff,
    file_state,
    scan,
)

_MAX_ATTEMPTS = 3
_MAX_LISTED_FILES = 200
_EMPTY = ChangeSet((), (), ())


def worktree_key(root: Path) -> str:
    """The baselines/claims key for a project root (normcased, resolved)."""
    return os.path.normcase(str(Path(root).resolve()))


# ---------------------------------------------------------------------------
# Scan configuration from .agent-sync/config.json
# ---------------------------------------------------------------------------


def load_scan_config(root: Path) -> ScanConfig:
    """Read the optional ``scan`` section; invalid values name the field.

    ``exclude`` adds to the scanner defaults. The file is decoded as
    ``utf-8-sig`` (D12) so PowerShell BOMs are tolerated.
    """
    path = Path(root) / ".agent-sync" / "config.json"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AgentSyncError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("config.json", f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValidationError("config.json", "must be a JSON object")

    section = data.get("scan")
    if section is None:
        return ScanConfig()
    if not isinstance(section, dict):
        raise ValidationError("scan", "must be an object")
    for key in section:
        if key not in ("exclude", "max_hash_bytes"):
            raise ValidationError(f"scan.{key}", "unknown field")

    exclude = DEFAULT_EXCLUDE
    if "exclude" in section:
        value = section["exclude"]
        if not isinstance(value, list) or any(
            not isinstance(p, str) for p in value
        ):
            raise ValidationError("scan.exclude", "must be a list of strings")
        for pattern in value:
            try:
                _compile_exclude(pattern)
            except ValueError as exc:
                raise ValidationError("scan.exclude", str(exc)) from exc
        exclude = DEFAULT_EXCLUDE + tuple(value)

    max_hash_bytes = ScanConfig().max_hash_bytes
    if "max_hash_bytes" in section:
        value = section["max_hash_bytes"]
        if not is_int(value) or value < 0:
            raise ValidationError(
                "scan.max_hash_bytes", "must be a non-negative integer"
            )
        max_hash_bytes = value
    return ScanConfig(exclude=exclude, max_hash_bytes=max_hash_bytes)


# ---------------------------------------------------------------------------
# Claims
# ---------------------------------------------------------------------------


def compute_claims(root: Path, paths, config: ScanConfig) -> dict[str, str | None]:
    """Current digests for published paths; call BEFORE opening a transaction.

    Keys are normcased paths. A missing file maps to None (claimed deletion);
    an unreadable file is skipped entirely (no claim).
    """
    claims: dict[str, str | None] = {}
    for path in paths:
        try:
            state = file_state(root, path, config)
        except OSError:
            continue  # unreadable: skip, do not claim
        claims[os.path.normcase(path)] = state.digest if state is not None else None
    return claims


def _load_claims(conn, worktree: str) -> dict[str, str | None]:
    rows = conn.execute(
        "SELECT path, digest FROM claims WHERE worktree = ?", (worktree,)
    ).fetchall()
    return {row["path"]: row["digest"] for row in rows}


def _load_tracked(conn, worktree: str) -> dict[str, set]:
    """Digests tracked by unpublished session edits (M4, D22), per path.

    Several sessions may track the same path; any tracked digest counts.
    Unlike claims, these rows are NEVER deleted by detection: they are
    settled by publication or removed by automatic publication only.
    """
    tracked: dict[str, set] = {}
    for row in conn.execute(
        "SELECT path, digest FROM edits WHERE worktree = ?", (worktree,)
    ):
        tracked.setdefault(row["path"], set()).add(row["digest"])
    return tracked


def _unclaimed(
    changes: ChangeSet, claims: dict, new: Snapshot, tracked: dict | None = None
) -> ChangeSet:
    """Split off changes whose new digest equals their claim (NULL = deleted)
    or a tracked edit digest (D22)."""
    tracked = tracked or {}

    def claimed(path: str, digest: str | None) -> bool:
        key = os.path.normcase(path)
        if key in claims and claims[key] == digest:
            return True
        return digest in tracked.get(key, ())

    return ChangeSet(
        added=tuple(
            p for p in changes.added if not claimed(p, new.files[p].digest)
        ),
        modified=tuple(
            p for p in changes.modified if not claimed(p, new.files[p].digest)
        ),
        deleted=tuple(p for p in changes.deleted if not claimed(p, None)),
    )


# ---------------------------------------------------------------------------
# Baselines
# ---------------------------------------------------------------------------


def _encode_snapshot(snapshot: Snapshot) -> bytes:
    # ASCII escapes, because undecodable POSIX file names contain surrogates.
    payload = json.dumps(snapshot.to_dict(), separators=(",", ":"))
    return zlib.compress(payload.encode("ascii"))


def _load_baseline(conn, worktree: str) -> tuple[int | None, Snapshot | None]:
    row = conn.execute(
        "SELECT version, scanned_at_ns, snapshot FROM baselines WHERE worktree = ?",
        (worktree,),
    ).fetchone()
    if row is None:
        return None, None
    try:
        snapshot = Snapshot.from_dict(
            json.loads(zlib.decompress(row["snapshot"]).decode("utf-8"))
        )
    except (zlib.error, ValueError, KeyError, TypeError) as exc:
        raise AgentSyncError(
            f"corrupt baseline snapshot for {worktree}: {exc}"
        ) from exc
    # The column is authoritative: scanned_at_ns is refreshed on every run
    # even when the blob itself is not rewritten.
    return row["version"], replace(snapshot, scanned_at_ns=row["scanned_at_ns"])


def _current_version(conn, worktree: str) -> int | None:
    row = conn.execute(
        "SELECT version FROM baselines WHERE worktree = ?", (worktree,)
    ).fetchone()
    return None if row is None else row["version"]


def _snapshot_differs(previous: Snapshot, new: Snapshot) -> bool:
    return (
        previous.mode != new.mode
        or previous.config_key != new.config_key
        or previous.files != new.files
        or previous.unreadable != new.unreadable
        or previous.head != new.head
        or previous.branch != new.branch
    )


def _store_baseline(conn, worktree, new, old_version, previous) -> None:
    """Always store scanned_at_ns; write the blob and increment version only
    when the snapshot differs, so that quiet detections never conflict."""
    if previous is None:
        conn.execute(
            "INSERT INTO baselines (worktree, version, scanned_at_ns, snapshot) "
            "VALUES (?, 1, ?, ?)",
            (worktree, new.scanned_at_ns, _encode_snapshot(new)),
        )
    elif _snapshot_differs(previous, new):
        conn.execute(
            "UPDATE baselines SET version = ?, scanned_at_ns = ?, snapshot = ? "
            "WHERE worktree = ?",
            (old_version + 1, new.scanned_at_ns, _encode_snapshot(new), worktree),
        )
    else:
        conn.execute(
            "UPDATE baselines SET scanned_at_ns = ? WHERE worktree = ?",
            (new.scanned_at_ns, worktree),
        )


# ---------------------------------------------------------------------------
# The external event
# ---------------------------------------------------------------------------


def _described_files(conn) -> set[str]:
    """Normcased paths that any knowledge revision describes."""
    rows = conn.execute(
        "SELECT DISTINCT files FROM knowledge_revisions WHERE files <> '[]'"
    )
    return {os.path.normcase(path) for row in rows for path in json.loads(row["files"])}


def _build_event(
    previous: Snapshot, new: Snapshot, unclaimed: ChangeSet, described: set[str]
) -> dict:
    # Described files come first, so that the limit does not hide a change
    # that must flag a knowledge record (D18).
    paths = sorted(
        unclaimed.added + unclaimed.modified + unclaimed.deleted,
        key=lambda path: os.path.normcase(path) not in described,
    )
    total = len(paths)
    listed = paths[:_MAX_LISTED_FILES]
    details = {
        "added": len(unclaimed.added),
        "modified": len(unclaimed.modified),
        "deleted": len(unclaimed.deleted),
        "omitted": total - len(listed),
    }
    # A checkout or pull explains many changes: record the HEAD/branch move.
    if previous.head != new.head:
        details["old_head"] = previous.head
        details["new_head"] = new.head
    if previous.branch != new.branch:
        details["old_branch"] = previous.branch
        details["new_branch"] = new.branch
    noun = "file" if total == 1 else "files"
    event = validate_event(
        {
            "type": "external_change_detected",
            "summary": f"{total} {noun} changed without a published event",
            "details": json.dumps(details, ensure_ascii=False, sort_keys=True),
        }
    )
    # Scanned paths skip input validation: "c:d" and "e\\f" are valid POSIX
    # names. Undecodable bytes are escaped, since SQLite cannot store them.
    event["changed_files"] = [
        p.encode("utf-8", "backslashreplace").decode("utf-8") for p in listed
    ]
    return event


class _BaselineChanged(Exception):
    """Internal signal: roll back and restart the detection attempt."""


def detect_changes(conn, root: Path) -> DetectionResult:
    """Scan ``root`` against its baseline; record unclaimed changes as one event.

    The scan runs outside any transaction. The event, the new baseline and
    the claim deletions are written in one BEGIN IMMEDIATE transaction,
    guarded by the baseline version observed before the scan; a concurrent
    writer forces a retry (at most 3 attempts), so one edit never produces
    two events.
    """
    root = Path(root).resolve()
    worktree = worktree_key(root)
    config = load_scan_config(root)
    for _attempt in range(_MAX_ATTEMPTS):
        try:
            return _detect_once(conn, root, worktree, config)
        except _BaselineChanged:
            continue
    raise AgentSyncError(
        f"baseline for {root} changed concurrently during {_MAX_ATTEMPTS} "
        "detection attempts; no event was written"
    )


def _detect_once(conn, root, worktree, config) -> DetectionResult:
    # Step 1: load the baseline and scan with it as previous, no transaction.
    last_event = conn.execute(
        "SELECT COALESCE(MAX(event_id), 0) FROM events"
    ).fetchone()[0]
    old_version, previous = _load_baseline(conn, worktree)
    new = scan(root, config, previous=previous)

    # Step 2: no baseline, or an incomparable one: store/replace, no event.
    if previous is None:
        with transaction(conn):
            if _current_version(conn, worktree) is not None:
                raise _BaselineChanged
            _store_baseline(conn, worktree, new, None, None)
        return DetectionResult("baseline_created", None, _EMPTY, new.unreadable)
    try:
        changes = diff(previous, new)
    except IncompatibleSnapshots:
        with transaction(conn):
            if _current_version(conn, worktree) != old_version:
                raise _BaselineChanged
            _store_baseline(conn, worktree, new, old_version, previous)
        return DetectionResult("rebaselined", None, _EMPTY, new.unreadable)

    processed = changes.added + changes.modified + changes.deleted

    # Step 4: event + baseline + claim deletion in one transaction.
    with transaction(conn):
        if _current_version(conn, worktree) != old_version:
            raise _BaselineChanged
        # Step 3: claimed changes are already published; the rest is one event.
        # Read under the write lock to include a publish made since the scan.
        claims = _load_claims(conn, worktree)
        tracked = _load_tracked(conn, worktree)
        unclaimed = _unclaimed(changes, claims, new, tracked)
        event = None
        if unclaimed.added or unclaimed.modified or unclaimed.deleted:
            # Imported here because core imports this module at its top level.
            from .core import _insert_event_row

            normalized = _build_event(
                previous, new, unclaimed, _described_files(conn)
            )
            row = _insert_event_row(
                conn, normalized, Author(kind="external"),
                canonical_content(normalized),
            )
            event = Event.from_row(row)
        _store_baseline(conn, worktree, new, old_version, previous)
        # A claim made since the scan may describe content newer than the scan
        # saw, so it stays for the next detection.
        for key in claims.keys() & {os.path.normcase(p) for p in processed}:
            conn.execute(
                "DELETE FROM claims WHERE worktree = ? AND path = ? "
                "AND event_id <= ?",
                (worktree, key, last_event),
            )
    status = "changed" if event is not None else "unchanged"
    return DetectionResult(status, event, unclaimed, new.unreadable)
