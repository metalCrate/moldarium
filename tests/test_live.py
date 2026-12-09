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


# ---------------------------------------------------------------------------
# TASK-053: deterministic live progress from the bounded tail
# ---------------------------------------------------------------------------


def _tool(name, **tool_input):
    return {"type": "tool_use", "name": name, "input": tool_input}


def test_progress_counts_turns_edits_and_last_tool(tmp_path):
    path = _write(tmp_path, [
        _msg("user", "do the thing"),
        _msg("assistant", [{"type": "text", "text": "On it."}], mid="m1"),
        _msg("assistant", [_tool("Edit", file_path="C:/proj/a.py")], mid="m1"),
        _msg("user", [{"type": "tool_result", "content": "ok"}]),
        _msg("assistant", [_tool("Bash", command="python -m pytest -n 0 tests")], mid="m2"),
    ])
    out = live.read_live_progress(path)
    # Consecutive assistant lines sharing a message id count as one turn.
    assert out["turns"] == 4
    assert out["edited_files_count"] == 1
    assert out["last_tool"] == "Bash"
    assert out["last_detail"] == "python -m pytest -n 0 tests"
    assert out["phase"] == "testing"
    assert out["clipped_tail"] is False


def test_progress_phase_reporting(tmp_path):
    path = _write(tmp_path, [
        _msg("assistant", [_tool("Bash", command='agent-sync finish "done"')], mid="m1"),
    ])
    assert live.read_live_progress(path)["phase"] == "reporting"
    path = _write(tmp_path, [
        _msg("assistant", [
            _tool("Write", file_path="C:/proj/Docs/Handoffs/H 1.md", content="x"),
        ], mid="m1"),
    ])
    out = live.read_live_progress(path)
    assert out["phase"] == "reporting"
    assert out["edited_files_count"] == 1
    assert out["last_detail"] == "H 1.md"
    # Windows separators and case are normalized for the handoff check.
    path = _write(tmp_path, [
        _msg("assistant", [
            _tool("Edit", file_path="C:\\proj\\docs\\handoffs\\h.md"),
        ], mid="m1"),
    ])
    assert live.read_live_progress(path)["phase"] == "reporting"


def test_progress_phase_editing_and_recent_window(tmp_path):
    path = _write(tmp_path, [
        _msg("assistant", [_tool("Edit", file_path="a.py")], mid="m1"),
        _msg("assistant", [_tool("Read", file_path="b.py")], mid="m2"),
    ])
    assert live.read_live_progress(path)["phase"] == "editing"  # recent edit
    path = _write(tmp_path, [
        _msg("assistant", [_tool("Edit", file_path="a.py")], mid="m1"),
        _msg("assistant", [_tool("Read", file_path="b.py")], mid="m2"),
        _msg("assistant", [_tool("Read", file_path="c.py")], mid="m3"),
        _msg("assistant", [_tool("Read", file_path="d.py")], mid="m4"),
    ])
    # The edit fell out of the recent window: exploring again.
    assert live.read_live_progress(path)["phase"] == "exploring"


def test_progress_phase_exploring_and_working(tmp_path):
    for name, tool_input in (
        ("Read", {"file_path": "a.py"}),
        ("Grep", {"pattern": "needle"}),
        ("Glob", {"pattern": "*.py"}),
        ("WebSearch", {"query": "docs"}),
        ("WebFetch", {"url": "https://example.invalid"}),
    ):
        path = _write(tmp_path, [_msg("assistant", [_tool(name, **tool_input)], mid="m1")])
        assert live.read_live_progress(path)["phase"] == "exploring", name
    for command in ("ls -la", "git status", "cat a.py", "rg needle"):
        path = _write(tmp_path, [_msg("assistant", [_tool("Bash", command=command)], mid="m1")])
        assert live.read_live_progress(path)["phase"] == "exploring", command
    path = _write(tmp_path, [_msg("assistant", [_tool("Bash", command="npm run build")], mid="m1")])
    assert live.read_live_progress(path)["phase"] == "working"
    path = _write(tmp_path, [_msg("user", "hello"), _msg("assistant", "thinking")])
    out = live.read_live_progress(path)
    assert out["phase"] == "working"
    assert out["last_tool"] is None and out["last_detail"] is None
    assert out["turns"] == 2


def test_progress_testing_markers(tmp_path):
    for command in ("python -m pytest tests", "python -m unittest discover", "python evals/run.py"):
        path = _write(tmp_path, [_msg("assistant", [_tool("Bash", command=command)], mid="m1")])
        assert live.read_live_progress(path)["phase"] == "testing", command


def test_progress_edits_are_distinct_and_cover_all_edit_tools(tmp_path):
    path = _write(tmp_path, [
        _msg("assistant", [_tool("Edit", file_path="a.py")], mid="m1"),
        _msg("assistant", [_tool("Edit", file_path="a.py")], mid="m2"),
        _msg("assistant", [_tool("MultiEdit", file_path="b.py")], mid="m3"),
        _msg("assistant", [_tool("NotebookEdit", notebook_path="c.ipynb")], mid="m4"),
        _msg("assistant", [_tool("Write", file_path="d.py")], mid="m5"),
    ])
    out = live.read_live_progress(path)
    assert out["edited_files_count"] == 4  # a.py twice counts once
    assert out["phase"] == "editing"
    assert out["last_tool"] == "Write"
    assert out["last_detail"] == "d.py"


def test_progress_none_when_missing_or_unreadable(tmp_path):
    assert live.read_live_progress(tmp_path / "nope.jsonl") is None
    assert live.read_live_progress(None) is None
    directory = tmp_path / "dir"
    directory.mkdir()
    assert live.read_live_progress(directory) is None


def test_progress_skips_malformed_and_empty(tmp_path):
    path = _write(tmp_path, [
        b"not json",
        b"[]",
        _msg("user", "ok"),
        b'{"type": "assistant", "message": {"content": "cut off',
    ])
    out = live.read_live_progress(path)
    assert out["turns"] == 1
    assert out["phase"] == "working"
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    assert live.read_live_progress(empty) == {
        "turns": 0, "edited_files_count": 0, "last_tool": None,
        "last_detail": None, "phase": "working", "clipped_tail": False,
    }


def test_progress_clipped_tail_counts_only_the_window(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "TAIL_BYTES", 600)
    lines = [_msg("user", f"line {i:02d} " + "y" * 60) for i in range(30)]
    lines.append(_msg("assistant", [_tool("Edit", file_path="z.py")], mid="m1"))
    path = _write(tmp_path, lines)
    out = live.read_live_progress(path)
    assert out["clipped_tail"] is True
    assert out["turns"] < 31  # only the window is counted, never the whole run
    assert out["edited_files_count"] == 1
    assert out["phase"] == "editing"


def test_progress_detail_is_single_line_and_clipped(tmp_path):
    path = _write(tmp_path, [
        _msg("assistant", [
            _tool("Bash", command="echo\x00 hi\nthere   " + "z" * 200),
        ], mid="m1"),
    ])
    detail = live.read_live_progress(path)["last_detail"]
    assert "\n" not in detail and "\x00" not in detail
    assert len(detail) <= live.PROGRESS_DETAIL_LIMIT + 2
    assert detail.startswith("echo hi there")


def test_progress_is_read_only(tmp_path):
    path = _write(tmp_path, [_msg("user", "hello")])
    before = path.stat()
    live.read_live_progress(path)
    after = path.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
