"""Bounded transcript tail for the hub Messages tab (D33)."""

from __future__ import annotations

import json
from pathlib import Path

from agent_sync import live
from agent_sync.usage import UsageReader

SESSION = "0123abcd-0123-4abc-8abc-0123456789ab"


def _reader(tmp_path: Path) -> UsageReader:
    return UsageReader(home=tmp_path, providers={})


def _write(tmp_path: Path, lines: list, session: str = SESSION) -> Path:
    folder = tmp_path / ".claude" / "projects" / "proj"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.jsonl"
    with open(path, "wb") as handle:
        for line in lines:
            raw = line if isinstance(line, bytes) else json.dumps(line).encode("utf-8")
            handle.write(raw + b"\n")
    return path


def _msg(kind, content, mid=None, ts="2026-12-09T10:00:00Z"):
    message = {"role": kind, "content": content}
    if mid:
        message["id"] = mid
    return {"type": kind, "timestamp": ts, "message": message}


def test_tail_merges_blocks_of_one_assistant_message(tmp_path):
    _write(tmp_path, [
        _msg("user", "do the thing"),
        _msg("assistant", [{"type": "text", "text": "On it."}], mid="m1"),
        _msg("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}], mid="m1"),
        _msg("user", [{"type": "tool_result", "content": "a.txt", "is_error": False}]),
    ])
    out = live.read_tail(_reader(tmp_path), SESSION)
    roles = [m["role"] for m in out["messages"]]
    assert roles == ["user", "assistant", "user"]
    kinds = [p["kind"] for p in out["messages"][1]["parts"]]
    assert kinds == ["text", "tool_use"]
    assert out["messages"][1]["parts"][1] == {"kind": "tool_use", "name": "Bash", "detail": "ls"}
    assert out["messages"][2]["parts"][0]["text"] == "a.txt"
    assert out["truncated"] is False
    assert out["updated_at"].endswith("Z")


def test_tail_limits_messages_and_clips_text(tmp_path):
    lines = [_msg("user", f"message {i} " + "x" * 5000) for i in range(60)]
    _write(tmp_path, lines)
    out = live.read_tail(_reader(tmp_path), SESSION, limit=5)
    assert len(out["messages"]) == 5
    assert out["truncated"] is True
    text = out["messages"][-1]["parts"][0]["text"]
    assert text.startswith("message 59")
    assert len(text) <= live.TEXT_LIMIT + 2


def test_tail_skips_malformed_and_half_written_lines(tmp_path):
    _write(tmp_path, [
        b"not json",
        b"[]",
        _msg("user", "ok"),
        b'{"type": "assistant", "message": {"content": "cut off',
    ])
    out = live.read_tail(_reader(tmp_path), SESSION)
    assert [m["role"] for m in out["messages"]] == ["user"]


def test_tail_window_drops_cut_first_line(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "TAIL_BYTES", 600)
    lines = [_msg("user", f"line {i:02d} " + "y" * 60) for i in range(30)]
    _write(tmp_path, lines)
    out = live.read_tail(_reader(tmp_path), SESSION, limit=40)
    assert out["truncated"] is True
    texts = [m["parts"][0]["text"] for m in out["messages"]]
    assert texts and texts[-1].startswith("line 29")
    assert all(t.startswith("line ") for t in texts)  # no half-line leaked


def test_tail_none_without_transcript_or_with_bad_id(tmp_path):
    reader = _reader(tmp_path)
    assert live.read_tail(reader, SESSION) is None
    assert live.read_tail(reader, "../../etc/passwd") is None
    assert live.read_tail(reader, "NOT-A-UUID") is None


def test_tool_result_errors_and_control_chars(tmp_path):
    _write(tmp_path, [
        _msg("user", [{"type": "tool_result", "content": [{"type": "text", "text": "bad\x00 thing"}], "is_error": True}]),
    ])
    out = live.read_tail(_reader(tmp_path), SESSION)
    part = out["messages"][0]["parts"][0]
    assert part["error"] is True
    assert "\x00" not in part["text"]
