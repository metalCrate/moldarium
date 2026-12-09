"""Bounded, read-only tail of a Claude Code transcript for the web hub (D33).

The hub's "Messages" tab shows the newest messages of a running or finished
delegation. This is the only module that returns transcript *text*; the token
reader in :mod:`agent_sync.usage` never does. Everything is bounded:

* only the last ``TAIL_BYTES`` of the file are read, and a first line cut by
  the window is dropped;
* a line longer than ``LINE_CAP`` is skipped;
* at most ``MAX_MESSAGES`` messages are returned, each part clipped
  (``TEXT_LIMIT`` for text, ``TOOL_LIMIT`` for tool input and results).

Malformed or half-written lines are skipped. Nothing is written, cached on
disk or sent anywhere. The hub serves on loopback only and behind its access
token (D29); transcript text can still contain whatever the agent saw, so it
is returned only for one delegation at a time, on demand.

:func:`read_live_progress` (TASK-053) applies the same bounded tail rules to
compute deterministic, non-LLM progress stats (turns, edited files, the last
tool and a ~60-char clipped detail, and an inferred phase) for the hub's
delegation rows. It returns counts and one clipped detail, never messages.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .usage import UsageReader

TAIL_BYTES = 256 * 1024
LINE_CAP = 1024 * 1024
MAX_MESSAGES = 40
TEXT_LIMIT = 1200
TOOL_LIMIT = 200

_TOOL_DETAIL_KEYS = ("command", "file_path", "path", "pattern", "url", "description")

# Deterministic live progress (TASK-053). The phase is inferred from the most
# recent tool activity in the tail, never from an LLM: reporting and testing
# win over editing, a recent edit keeps the phase "editing" for a short
# window, read-only tools/commands are "exploring", anything else "working".
PROGRESS_DETAIL_LIMIT = 60
_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "WebSearch", "WebFetch"})
_TEST_MARKERS = ("pytest", "unittest", "evals")
_RECENT_EDIT_WINDOW = 3
_PATH_KEYS = ("file_path", "notebook_path", "path")
_READONLY_COMMANDS = frozenset({
    "ls", "dir", "cat", "head", "tail", "grep", "rg", "find", "pwd",
    "wc", "which", "echo", "type", "stat", "file", "tree",
})
_READONLY_GIT = frozenset({"status", "log", "diff", "show", "branch"})


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    text = "".join(ch for ch in text if ch in "\n\t" or ch >= " ")
    text = text.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return text


def _tool_detail(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in _TOOL_DETAIL_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value, TOOL_LIMIT)
    return ""


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(piece for piece in pieces if isinstance(piece, str))
    return ""


def _parts(content: Any) -> list[dict]:
    if isinstance(content, str):
        text = _clip(content, TEXT_LIMIT)
        return [{"kind": "text", "text": text}] if text else []
    parts: list[dict] = []
    if not isinstance(content, list):
        return parts
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = _clip(block.get("text"), TEXT_LIMIT)
            if text:
                parts.append({"kind": "text", "text": text})
        elif kind == "tool_use":
            name = _clip(block.get("name"), 60) or "tool"
            parts.append(
                {"kind": "tool_use", "name": name, "detail": _tool_detail(block.get("input"))}
            )
        elif kind == "tool_result":
            text = _clip(_result_text(block.get("content")), TOOL_LIMIT)
            parts.append(
                {"kind": "tool_result", "text": text, "error": bool(block.get("is_error"))}
            )
    return parts


def _entry(raw: bytes) -> tuple[str | None, dict] | None:
    """One transcript line as ``(message id, entry)``, or None to skip it."""
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict) or obj.get("type") not in ("user", "assistant"):
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    parts = _parts(message.get("content"))
    if not parts:
        return None
    mid = message.get("id") if isinstance(message.get("id"), str) else None
    timestamp = obj.get("timestamp") if isinstance(obj.get("timestamp"), str) else None
    return mid, {"role": obj["type"], "timestamp": timestamp, "parts": parts}


def _tail_lines(path: Path) -> tuple[list[bytes], bool, float] | None:
    """The last ``TAIL_BYTES`` of *path* as raw lines, whether the window cut
    the file, and the file mtime; ``None`` when it cannot be read. A first
    line cut by the window is dropped. Strictly read-only."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            start = max(0, size - TAIL_BYTES)
            handle.seek(start)
            data = handle.read(TAIL_BYTES + 1)
            mtime = os.fstat(handle.fileno()).st_mtime
    except OSError:
        return None
    lines = data.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]  # the window cut this line
    return lines, start > 0, mtime


def read_tail(
    reader: UsageReader,
    session_id: str,
    provider: str | None = None,
    *,
    limit: int = MAX_MESSAGES,
) -> dict | None:
    """The newest messages of *session_id*'s transcript, oldest first, or
    ``None`` when there is no (readable) transcript. Claude Code writes one
    line per content block with a shared message id; consecutive assistant
    lines with the same id are merged into one message."""
    limit = max(1, min(int(limit), MAX_MESSAGES))
    path = reader.locate(session_id, provider)
    if path is None:
        return None
    tailed = _tail_lines(path)
    if tailed is None:
        return None
    lines, clipped, mtime = tailed
    messages: list[dict] = []
    last_id: str | None = None
    for raw in lines:
        if len(raw) > LINE_CAP:
            continue
        parsed = _entry(raw)
        if parsed is None:
            continue
        mid, item = parsed
        if (
            mid is not None
            and mid == last_id
            and messages
            and messages[-1]["role"] == "assistant"
            and item["role"] == "assistant"
        ):
            messages[-1]["parts"].extend(item["parts"])
        else:
            messages.append(item)
        last_id = mid
    truncated = clipped or len(messages) > limit
    return {
        "messages": messages[-limit:],
        "truncated": truncated,
        "updated_at": datetime.fromtimestamp(mtime, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
    }


# ---------------------------------------------------------------------------
# Deterministic live progress (TASK-053). Same bounded, read-only tail rules
# as read_tail; only counts, tool names and one clipped detail leave here.
# ---------------------------------------------------------------------------


def _one_line(value: Any, limit: int) -> str:
    """Sanitized single-line clip: control characters gone, whitespace
    collapsed, at most *limit* characters plus an ellipsis."""
    text = " ".join(_clip(value, TEXT_LIMIT).split())
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return text


def _input_path(tool_input: dict) -> str | None:
    for key in _PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _basename(path: str) -> str:
    """Last path component, tolerant of Windows and POSIX separators."""
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _progress_detail(name: str, tool_input: Any) -> str:
    """~60-char single-line detail: the target basename for file tools, the
    command prefix for Bash, else the first useful input field."""
    if not isinstance(tool_input, dict):
        return ""
    path = _input_path(tool_input)
    if path:
        return _one_line(_basename(path), PROGRESS_DETAIL_LIMIT)
    command = tool_input.get("command")
    if isinstance(command, str) and command.strip():
        return _one_line(command, PROGRESS_DETAIL_LIMIT)
    return _one_line(_tool_detail(tool_input), PROGRESS_DETAIL_LIMIT)


def _progress_entry(raw: bytes) -> tuple[str, str | None, list[tuple]] | None:
    """One transcript line as ``(role, message id, tool calls)`` for progress
    stats, or None to skip it. A tool call is ``(name, command, path, detail)``
    — only the fields the stats need, never the full tool input (a Write's
    content can be huge). Usability mirrors :func:`_entry`: blank, malformed
    and content-less lines are skipped."""
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict) or obj.get("type") not in ("user", "assistant"):
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        if not content.strip():
            return None
        blocks: list = []
    elif isinstance(content, list):
        blocks = content
        usable = any(
            isinstance(block, dict)
            and (
                block.get("type") in ("tool_use", "tool_result")
                or (
                    block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                    and block["text"].strip()
                )
            )
            for block in blocks
        )
        if not usable:
            return None
    else:
        return None
    mid = message.get("id") if isinstance(message.get("id"), str) else None
    tools: list[tuple] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = block.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        name = _clip(name, 60)
        tool_input = block.get("input")
        tool_input = tool_input if isinstance(tool_input, dict) else {}
        command = tool_input.get("command")
        command = command if isinstance(command, str) else None
        tools.append(
            (name, command, _input_path(tool_input), _progress_detail(name, tool_input))
        )
    return obj["type"], mid, tools


def _is_readonly_command(command: str) -> bool:
    """A conservative, deterministic read-only command prefix test."""
    words = command.split()
    if not words:
        return False
    if words[0] in _READONLY_COMMANDS:
        return True
    return words[0] == "git" and len(words) > 1 and words[1] in _READONLY_GIT


def _infer_phase(tools: list[tuple]) -> str:
    """Deterministic phase from the most recent tool activity. Precedence:
    reporting (``agent-sync finish`` or a handoff write) > testing
    (pytest/unittest/evals) > editing (an edit tool now, or within the last
    ``_RECENT_EDIT_WINDOW`` calls) > exploring (read tools / read-only
    commands) > working."""
    if not tools:
        return "working"
    name, command, path, _detail = tools[-1]
    cmd = " ".join(command.split()) if command else ""
    if "agent-sync finish" in cmd:
        return "reporting"
    if (
        name in _EDIT_TOOLS
        and path
        and "docs/handoffs/" in path.replace("\\", "/").lower()
    ):
        return "reporting"
    if any(marker in cmd for marker in _TEST_MARKERS):
        return "testing"
    if name in _EDIT_TOOLS or any(
        tool[0] in _EDIT_TOOLS for tool in tools[-_RECENT_EDIT_WINDOW:]
    ):
        return "editing"
    if name in _READ_TOOLS or (name == "Bash" and _is_readonly_command(cmd)):
        return "exploring"
    return "working"


def read_live_progress(transcript_path: Path) -> dict | None:
    """Deterministic, read-only progress stats from the bounded tail of a
    transcript (TASK-053), or ``None`` when it is missing or unreadable.

    Reuses the same 256 KiB window and line-safety rules as :func:`read_tail`
    (D31/D33): a first line cut by the window is dropped, over-long and
    malformed lines are skipped, nothing is written or sent anywhere.

    Returns ``{"turns", "edited_files_count", "last_tool", "last_detail",
    "phase", "clipped_tail"}``:

    * ``turns`` — assistant/user message entries in the tail; consecutive
      assistant lines sharing a message id count once (the read_tail merge);
    * ``edited_files_count`` — distinct paths passed to Edit/Write/MultiEdit/
      NotebookEdit in the tail (normcased, so Windows case variants dedupe);
    * ``last_tool`` / ``last_detail`` — the most recent tool call and a
      sanitized ~60-char single-line detail (basename or command prefix);
    * ``phase`` — reporting | testing | editing | exploring | working,
      inferred deterministically from the most recent tool activity;
    * ``clipped_tail`` — True when the window cut the file, so the stats
      cover only the tail, never the whole run.

    A readable file with no usable entries yields zeroed stats, not None.
    """
    if transcript_path is None:
        return None
    try:
        path = Path(transcript_path)
    except (TypeError, ValueError):
        return None
    tailed = _tail_lines(path)
    if tailed is None:
        return None
    lines, clipped, _mtime = tailed
    turns = 0
    last_id: str | None = None
    last_role: str | None = None
    edited: set[str] = set()
    tools: list[tuple] = []
    for raw in lines:
        if len(raw) > LINE_CAP:
            continue
        parsed = _progress_entry(raw)
        if parsed is None:
            continue
        role, mid, calls = parsed
        if not (
            role == "assistant"
            and last_role == "assistant"
            and mid is not None
            and mid == last_id
        ):
            turns += 1
        last_id, last_role = mid, role
        for name, command, tool_path, detail in calls:
            if name in _EDIT_TOOLS and tool_path:
                edited.add(os.path.normcase(tool_path))
            tools.append((name, command, tool_path, detail))
    last = tools[-1] if tools else None
    return {
        "turns": turns,
        "edited_files_count": len(edited),
        "last_tool": last[0] if last else None,
        "last_detail": (last[3] or None) if last else None,
        "phase": _infer_phase(tools),
        "clipped_tail": clipped,
    }
