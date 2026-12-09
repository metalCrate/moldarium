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
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from .usage import UsageReader

TAIL_BYTES = 256 * 1024
LINE_CAP = 1024 * 1024
MAX_MESSAGES = 40
TEXT_LIMIT = 1200
TOOL_LIMIT = 200

_TOOL_DETAIL_KEYS = ("command", "file_path", "path", "pattern", "url", "description")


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
    truncated = start > 0 or len(messages) > limit
    return {
        "messages": messages[-limit:],
        "truncated": truncated,
        "updated_at": datetime.fromtimestamp(mtime, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
    }
