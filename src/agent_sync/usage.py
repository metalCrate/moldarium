"""Offline, read-only token usage from local Claude Code transcripts (TASK-043).

This is option R1 of ``Docs/Handoffs/RESEARCH-001-token-rate-estimation.md``.
Claude Code already writes per-message token counts into its local transcript
JSONL files. This module sums those counts for a session; it never estimates,
never writes, never opens a network connection and never stores, returns, logs
or embeds transcript text in an error.

Only ``type``, ``timestamp``, ``message.id``, ``message.model`` and
``message.usage`` are consulted. Of the usage object only the four counters
``input_tokens``, ``output_tokens``, ``cache_read_input_tokens`` and
``cache_creation_input_tokens`` are read. Each ``message.id`` is counted once
(the last occurrence wins, because Claude Code repeats an id across lines).

Transcripts live at ``<profile>/projects/*/<session_id>.jsonl`` where the
profile is ``~/.claude`` for a native provider, or a provider's configured
``profile`` (for example ``~/.claude-qwen``). The same location pattern is used
by :func:`agent_sync.main_session._has_conversation`.

Reads are bounded per line and per file. A file that cannot be finished within
the byte budget yields a ``partial`` result, never a guess. A small bounded,
thread-safe LRU cache makes repeated calls cheap: an unchanged, complete file
is not read again; a file that only grew is read from where the last read
ended; a replaced or shrunk file is read again from the start.

Nothing here is persisted. Sessions with no transcript (for example Codex or
Antigravity sessions) yield ``None``, not zero.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping

# Lower-case UUID, the same shape main_session validates.
_SESSION_ID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

# Bounds. Per-call file budget and per-line cap keep a single read cheap even
# for a very large or hostile transcript. The head fingerprint detects a
# replaced file without re-reading the whole prefix.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 1 * 1024 * 1024
_HEAD_BYTES = 256
_MAX_ENTRIES = 128


def _zero() -> dict[str, int]:
    return {key: 0 for key in TOKEN_KEYS}


def _parse_line(raw: bytes, messages: dict[str, dict]) -> None:
    """Merge one assistant transcript line into *messages* (last id wins).

    Malformed, half-written, non-assistant or non-numeric lines are skipped
    silently. No line content is ever stored beyond the numeric counters, the
    message id and the model label.
    """
    if not raw or not raw.strip():
        return
    try:
        obj = json.loads(raw.decode("utf-8-sig"))  # D12
    except (ValueError, UnicodeDecodeError):
        return
    if not isinstance(obj, dict) or obj.get("type") != "assistant":
        return
    message = obj.get("message")
    if not isinstance(message, dict):
        return
    mid = message.get("id")
    if not isinstance(mid, str) or not mid:
        return
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return
    counts: dict[str, int] = {}
    for key in TOKEN_KEYS:
        if key in usage:
            value = usage[key]
            # type() is int excludes bool; negative is malformed.
            if type(value) is int and value >= 0:
                counts[key] = value
            else:
                return  # a present-but-invalid counter makes the line unusable
        else:
            counts[key] = 0
    model = message.get("model")
    if not isinstance(model, str) or not model:
        model = "unknown"
    messages[mid] = {"model": model, **counts}


def _scan(handle, offset: int, budget: int, line_cap: int):
    """Read complete lines from *offset* within *budget* bytes.

    Returns ``(messages, new_offset, partial)``. ``new_offset`` always sits on
    a line boundary so an append can resume there. A final line without a
    trailing newline is parsed but not consumed, so a later append re-reads it
    (deduplication by id keeps the count correct).
    """
    messages: dict[str, dict] = {}
    partial = False
    start = offset
    while True:
        line_start = handle.tell()
        if line_start - start >= budget:
            partial = True
            break
        line = handle.readline(line_cap + 1)
        if not line:
            break  # EOF
        if line.endswith(b"\n"):
            if len(line) - 1 <= line_cap:
                _parse_line(line[:-1], messages)
            # an over-long complete line is skipped
            continue
        if len(line) > line_cap:
            # Over-long line: drain to its newline within the budget, skip it.
            while True:
                if handle.tell() - start >= budget:
                    partial = True
                    break
                more = handle.readline(line_cap + 1)
                if not more or more.endswith(b"\n"):
                    break
            if partial:
                # Stopped inside the over-long line; resume at its start.
                return messages, line_start, True
            continue
        # EOF without a newline: a half-written final line. Try to parse it,
        # but leave the offset at its start so a later append re-reads it.
        _parse_line(line, messages)
        return messages, line_start, partial
    return messages, handle.tell(), partial


def _aggregate(entry: dict) -> dict | None:
    messages = entry["msgs"]
    if not messages:
        return None
    totals = _zero()
    by_model: dict[str, dict] = {}
    for record in messages.values():
        model = record["model"]
        bucket = by_model.get(model)
        if bucket is None:
            bucket = {**_zero(), "messages": 0}
            by_model[model] = bucket
        for key in TOKEN_KEYS:
            totals[key] += record[key]
            bucket[key] += record[key]
        bucket["messages"] += 1
    return {
        **totals,
        "messages": len(messages),
        "partial": entry["partial"],
        "by_model": {model: by_model[model] for model in sorted(by_model)},
    }


class UsageReader:
    """Bounded, thread-safe, read-only transcript token reader.

    ``home`` anchors ``~`` expansion (defaults to the real user home);
    ``providers`` maps provider name to a provider dict (defaults to
    ``delegate.load_providers()['providers']``). Tests pass a temporary home
    and made-up providers so no real transcript is ever opened.

    ``read(session_id, provider=None)`` returns a totals dict or ``None``.
    The instance is also callable, so it can be passed straight to
    ``metrics.compute_metrics(..., usage_reader=reader)``.
    """

    def __init__(
        self,
        *,
        home: str | os.PathLike | None = None,
        providers: Mapping[str, Mapping[str, Any]] | None = None,
        max_entries: int = _MAX_ENTRIES,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        if home is None:
            from . import delegate

            home = delegate._home()
        self._home = Path(home)
        if providers is None:
            from . import delegate

            try:
                providers = delegate.load_providers().get("providers") or {}
            except Exception:
                providers = {}
        self._providers = dict(providers)
        self._max_entries = max(1, int(max_entries))
        self._max_file_bytes = max(1, int(max_file_bytes))
        self._max_line_bytes = max(1, int(max_line_bytes))
        self._lock = threading.RLock()
        self._cache: OrderedDict[str, dict] = OrderedDict()

    # -- profile resolution -------------------------------------------------
    def _expand(self, profile: str) -> Path:
        text = str(profile)
        if text == "~":
            return self._home
        if text.startswith("~/") or text.startswith("~\\"):
            return self._home / text[2:]
        return Path(text)

    def _candidate_profiles(self, provider: str | None) -> list[Path]:
        main = self._home / ".claude"
        if provider:
            prov = self._providers.get(provider)
            if isinstance(prov, Mapping):
                if prov.get("native"):
                    return [main]
                profile = prov.get("profile")
                if isinstance(profile, str) and profile:
                    return [self._expand(profile)]
                return [main]
        # Unknown or unspecified provider: search the main profile and every
        # configured provider profile. A session id is a UUID, so a transcript
        # is found in at most one of them; nothing is fabricated.
        profiles = [main]
        for prov in self._providers.values():
            if isinstance(prov, Mapping) and not prov.get("native"):
                profile = prov.get("profile")
                if isinstance(profile, str) and profile:
                    profiles.append(self._expand(profile))
        seen: set[str] = set()
        unique: list[Path] = []
        for path in profiles:
            key = os.path.normcase(str(path))
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return unique

    def _find_transcript(self, session_id: str, provider: str | None) -> Path | None:
        matches: list[Path] = []
        for profile in self._candidate_profiles(provider):
            projects = profile / "projects"
            try:
                projects_resolved = projects.resolve()
            except OSError:
                continue
            if not projects_resolved.is_dir():
                continue
            try:
                candidates = list(projects.glob(f"*/{session_id}.jsonl"))
            except OSError:
                continue
            for path in candidates:
                try:
                    resolved = path.resolve()
                except OSError:
                    continue
                # Ignore anything that resolves outside projects (symlink escape).
                try:
                    resolved.relative_to(projects_resolved)
                except ValueError:
                    continue
                if resolved.name != f"{session_id}.jsonl":
                    continue
                if not resolved.is_file():
                    continue
                matches.append(resolved)
        if not matches:
            return None
        matches.sort(key=lambda p: os.path.normcase(str(p)))
        return matches[0]

    # -- cached read --------------------------------------------------------
    def _read_file(self, path: Path, prev: dict | None) -> dict:
        stat = path.stat()
        size, mtime = stat.st_size, stat.st_mtime_ns
        if (
            prev is not None
            and not prev["partial"]
            and prev["size"] == size
            and prev["mtime"] == mtime
        ):
            return prev  # unchanged and complete: do not read again
        offset = 0
        messages: dict[str, dict] = {}
        with open(path, "rb") as handle:
            head = handle.read(_HEAD_BYTES)
            # Append only when the file grew (or is unchanged but partial) and
            # its prefix still matches the cached head. Comparing just the
            # cached prefix length keeps a growing file from looking replaced.
            if (
                prev is not None
                and size >= prev["size"]
                and mtime >= prev["mtime"]
                and head[: len(prev["head"])] == prev["head"]
            ):
                offset = prev["offset"]
                messages = dict(prev["msgs"])
            handle.seek(offset)
            fresh, new_offset, partial = _scan(
                handle, offset, self._max_file_bytes, self._max_line_bytes
            )
            messages.update(fresh)
        return {
            "size": size,
            "mtime": mtime,
            "head": head,
            "offset": new_offset,
            "msgs": messages,
            "partial": partial,
        }

    def locate(self, session_id: str, provider: str | None = None) -> Path | None:
        """The transcript path for *session_id*, or ``None``. The id is
        validated before it reaches any glob; symlink escapes are ignored.
        Used by :mod:`agent_sync.live`, which owns reading message text."""
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            return None
        with self._lock:
            return self._find_transcript(session_id, provider)

    def read(self, session_id: str, provider: str | None = None) -> dict | None:
        """Token totals for *session_id*, or ``None``.

        The session id is validated before it reaches any path or glob. A
        missing transcript, an unreadable file or one with no usable assistant
        count all yield ``None`` (never zero, never an estimate).
        """
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            return None
        with self._lock:
            path = self._find_transcript(session_id, provider)
            if path is None:
                return None
            key = os.path.normcase(str(path))
            prev = self._cache.get(key)
            try:
                entry = self._read_file(path, prev)
            except OSError:
                self._cache.pop(key, None)
                return None
            self._cache[key] = entry
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)
            return _aggregate(entry)

    __call__ = read


def session_usage(
    session_id: str,
    provider: str | None = None,
    *,
    reader: UsageReader | None = None,
) -> dict | None:
    """Convenience wrapper around a (default) :class:`UsageReader`."""
    return (reader or UsageReader()).read(session_id, provider)
