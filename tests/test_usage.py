"""Offline transcript token reader (TASK-043). All files are made up under a
temporary home; no real transcript is ever opened."""

from __future__ import annotations

import builtins
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_sync import usage

SID = "12345678-1234-1234-1234-123456789abc"
SID2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SID3 = "11111111-2222-3333-4444-555555555555"


def assistant(mid, model="opus", inp=10, out=20, cache_read=5, cache_create=3,
              timestamp="2026-12-08T10:00:00Z", **extra):
    message = {
        "id": mid,
        "model": model,
        "usage": {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_create,
        },
        **extra,
    }
    return {"type": "assistant", "timestamp": timestamp, "message": message}


def write_transcript(home: Path, sid: str, lines, *, profile=".claude",
                     project="proj"):
    directory = home / profile / "projects" / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{sid}.jsonl"
    data = "".join(
        (line if isinstance(line, str) else json.dumps(line)) + "\n"
        for line in lines
    )
    path.write_text(data, encoding="utf-8")
    return path


def reader(home, providers=None, **kwargs):
    return usage.UsageReader(home=home, providers=providers or {}, **kwargs)


def test_totals_dedup_and_by_model(tmp_path):
    home = tmp_path / "home"
    write_transcript(home, SID, [
        {"type": "user", "message": {"content": "secret text"}},
        assistant("m1", "opus", inp=10, out=20, cache_read=5, cache_create=3),
        assistant("m2", "sonnet", inp=1, out=2, cache_read=0, cache_create=0),
        # repeated id: the last occurrence wins
        assistant("m1", "opus", inp=100, out=200, cache_read=50, cache_create=30),
        {"type": "system", "content": "ignored"},
    ])
    result = reader(home).read(SID)
    assert result is not None
    assert result["input_tokens"] == 101
    assert result["output_tokens"] == 202
    assert result["cache_read_input_tokens"] == 50
    assert result["cache_creation_input_tokens"] == 30
    assert result["messages"] == 2
    assert result["partial"] is False
    assert result["by_model"]["opus"]["input_tokens"] == 100
    assert result["by_model"]["sonnet"]["output_tokens"] == 2
    assert result["by_model"]["opus"]["messages"] == 1
    # No transcript text is returned.
    assert "secret text" not in json.dumps(result)


def test_none_when_no_transcript(tmp_path):
    assert reader(tmp_path / "home").read(SID) is None


def test_none_when_no_usable_count(tmp_path):
    home = tmp_path / "home"
    write_transcript(home, SID, [
        {"type": "user", "message": {"content": "hi"}},
        {"type": "assistant", "message": {"id": "m1", "model": "opus"}},
    ])
    assert reader(home).read(SID) is None


def test_invalid_session_id_returns_none_without_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    # A file that a traversal id might otherwise reach.
    (home / ".claude" / "projects").mkdir(parents=True)
    bad = home / ".claude" / "projects" / "pwned.jsonl"
    bad.write_text(json.dumps(assistant("m1")) + "\n", encoding="utf-8")

    def boom(*a, **k):
        raise AssertionError("filesystem must not be touched for an invalid id")

    monkeypatch.setattr(Path, "glob", boom)
    r = reader(home)
    for invalid in ["../../pwned", "not-a-uuid", "", "ABC", SID + ".jsonl",
                    "12345678-1234-1234-1234-123456789ab", None, 5]:
        assert r.read(invalid) is None


def test_malformed_and_half_written_lines_skipped(tmp_path):
    home = tmp_path / "home"
    good = assistant("m1", inp=7, out=8, cache_read=1, cache_create=2)
    lines = [
        json.dumps(good),
        '{"type": "assistant", "message": {"id": "half"',  # half-written
        "not json at all",
        json.dumps({"type": "assistant", "message": {"id": "neg", "model": "x",
                    "usage": {"input_tokens": -1, "output_tokens": 5}}}),
        json.dumps({"type": "assistant", "message": {"id": "bool", "model": "x",
                    "usage": {"input_tokens": True, "output_tokens": 5}}}),
        json.dumps({"type": "assistant", "message": {"id": "float", "model": "x",
                    "usage": {"input_tokens": 1.5, "output_tokens": 5}}}),
        json.dumps({"type": "assistant", "message": {"model": "x",
                    "usage": {"input_tokens": 5}}}),  # no id
        json.dumps({"type": "assistant", "message": {"id": "nouse", "model": "x",
                    "usage": "nope"}}),
        "",
    ]
    write_transcript(home, SID, lines)
    result = reader(home).read(SID)
    assert result["messages"] == 1
    assert result["input_tokens"] == 7
    assert result["output_tokens"] == 8


def test_missing_optional_counters_default_zero(tmp_path):
    home = tmp_path / "home"
    write_transcript(home, SID, [
        {"type": "assistant", "message": {"id": "m1", "model": "opus",
         "usage": {"input_tokens": 4, "output_tokens": 6}}},
    ])
    result = reader(home).read(SID)
    assert result["cache_read_input_tokens"] == 0
    assert result["cache_creation_input_tokens"] == 0
    assert result["input_tokens"] == 4


def test_bounded_file_gives_partial_then_completes(tmp_path):
    home = tmp_path / "home"
    lines = [assistant(f"m{i}", inp=1, out=1, cache_read=0, cache_create=0)
             for i in range(40)]
    path = write_transcript(home, SID, lines)
    r = reader(home, max_file_bytes=200)
    first = r.read(SID)
    assert first["partial"] is True
    assert first["messages"] < 40
    # Repeated calls keep reading from where the last ended until complete.
    result = first
    for _ in range(200):
        result = r.read(SID)
        if not result["partial"]:
            break
    assert result["partial"] is False
    assert result["messages"] == 40
    assert result["input_tokens"] == 40
    assert path.stat().st_size > 200


def test_oversized_line_skipped(tmp_path):
    home = tmp_path / "home"
    huge = assistant("big", inp=999, out=999)
    huge["message"]["padding"] = "x" * 5000
    write_transcript(home, SID, [
        huge,
        assistant("ok", inp=3, out=4, cache_read=0, cache_create=0),
    ])
    r = reader(home, max_line_bytes=400)
    result = r.read(SID)
    assert result["messages"] == 1
    assert result["input_tokens"] == 3
    assert result["output_tokens"] == 4


def test_unchanged_complete_file_not_reread(tmp_path, monkeypatch):
    home = tmp_path / "home"
    path = write_transcript(home, SID, [assistant("m1")])
    r = reader(home)
    assert r.read(SID)["messages"] == 1
    calls = []
    real_open = builtins.open

    def counting_open(file, *a, **k):
        if isinstance(file, (str, os.PathLike)) and Path(file) == path:
            calls.append(file)
        return real_open(file, *a, **k)

    monkeypatch.setattr(builtins, "open", counting_open)
    assert r.read(SID)["messages"] == 1
    assert calls == []  # unchanged and complete: never opened again


def test_append_resumes_from_last_offset(tmp_path, monkeypatch):
    home = tmp_path / "home"
    path = write_transcript(home, SID, [assistant("m1", inp=1, out=1)])
    r = reader(home)
    offsets = []
    real_scan = usage._scan

    def spy_scan(handle, offset, budget, line_cap):
        offsets.append(offset)
        return real_scan(handle, offset, budget, line_cap)

    monkeypatch.setattr(usage, "_scan", spy_scan)
    first = r.read(SID)
    assert first["input_tokens"] == 1
    # Append a new message; the file only grows.
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(assistant("m2", inp=2, out=2)) + "\n")
    second = r.read(SID)
    assert second["input_tokens"] == 3
    assert second["messages"] == 2
    assert offsets[0] == 0
    assert offsets[1] > 0  # resumed where the first read ended


def test_shrunk_file_reread_from_start(tmp_path):
    home = tmp_path / "home"
    path = write_transcript(home, SID, [
        assistant("m1", inp=100, out=100),
        assistant("m2", inp=100, out=100),
    ])
    r = reader(home)
    assert r.read(SID)["messages"] == 2
    # Replace with a smaller, different file.
    path.write_text(json.dumps(assistant("z9", inp=5, out=5)) + "\n",
                    encoding="utf-8")
    result = r.read(SID)
    assert result["messages"] == 1
    assert result["input_tokens"] == 5


def test_replaced_larger_file_reread_from_start(tmp_path):
    home = tmp_path / "home"
    path = write_transcript(home, SID, [assistant("m1", inp=10, out=10)])
    r = reader(home)
    assert r.read(SID)["input_tokens"] == 10
    # A different, larger file (different head) must not be treated as append.
    path.write_text(
        json.dumps(assistant("other", model="zzz", inp=7, out=7)) + "\n"
        + json.dumps(assistant("other2", model="zzz", inp=7, out=7)) + "\n",
        encoding="utf-8",
    )
    result = r.read(SID)
    assert result["messages"] == 2
    assert result["input_tokens"] == 14
    assert "m1" not in result["by_model"]


def test_half_written_final_line_recovered_on_append(tmp_path):
    home = tmp_path / "home"
    path = write_transcript(home, SID, [assistant("m1", inp=1, out=1)])
    # Append a final line WITHOUT a trailing newline (half-written).
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(assistant("m2", inp=2, out=2)))
    r = reader(home)
    first = r.read(SID)
    assert first["messages"] == 2
    assert first["input_tokens"] == 3
    # Complete that line and add another; dedup keeps counts correct.
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n" + json.dumps(assistant("m3", inp=4, out=4)) + "\n")
    second = r.read(SID)
    assert second["messages"] == 3
    assert second["input_tokens"] == 7


def test_provider_profile_selection(tmp_path):
    home = tmp_path / "home"
    providers = {
        "qwencloud": {"profile": "~/.claude-qwen"},
        "claude": {"native": True},
        "openai": {"native": True},
        "google": {"native": True},
    }
    write_transcript(home, SID, [assistant("m1", inp=9, out=9)],
                     profile=".claude-qwen")
    r = reader(home, providers)
    assert r.read(SID, provider="qwencloud")["input_tokens"] == 9
    # A native provider looks only in the main profile, which has nothing.
    assert r.read(SID, provider="claude") is None
    assert r.read(SID, provider="openai") is None  # Codex: none, not zero
    assert r.read(SID, provider="google") is None  # Antigravity: none
    # Unknown provider searches every profile and still finds the transcript.
    assert r.read(SID, provider="mystery")["input_tokens"] == 9
    assert r.read(SID)["input_tokens"] == 9


def test_native_provider_uses_main_profile(tmp_path):
    home = tmp_path / "home"
    write_transcript(home, SID, [assistant("m1", inp=2, out=2)])
    r = reader(home, {"claude": {"native": True}})
    assert r.read(SID, provider="claude")["input_tokens"] == 2


def test_symlink_outside_projects_ignored(tmp_path):
    home = tmp_path / "home"
    projects = home / ".claude" / "projects"
    projects.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / f"{SID}.jsonl"
    target.write_text(json.dumps(assistant("m1", inp=50, out=50)) + "\n",
                      encoding="utf-8")
    link_dir = projects / "link"
    try:
        os.symlink(outside, link_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")
    # The glob matches link/<sid>.jsonl but it resolves outside projects.
    assert reader(home).read(SID) is None


def test_thread_safe_repeated_reads(tmp_path):
    home = tmp_path / "home"
    write_transcript(home, SID, [assistant(f"m{i}", inp=1, out=1)
                                 for i in range(10)])
    r = reader(home)

    def work(_):
        result = r.read(SID)
        assert result["messages"] == 10
        assert result["input_tokens"] == 10
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(work, range(64)))


def test_lru_cache_is_bounded(tmp_path):
    home = tmp_path / "home"
    for sid in (SID, SID2, SID3):
        write_transcript(home, sid, [assistant("m1", inp=1, out=1)])
    r = reader(home, max_entries=2)
    for sid in (SID, SID2, SID3):
        assert r.read(sid) is not None
    assert len(r._cache) <= 2


def test_only_allowed_fields_used_no_text_leaks(tmp_path):
    home = tmp_path / "home"
    secret = "TOP-SECRET-CONVERSATION-TEXT"
    write_transcript(home, SID, [
        assistant("m1", inp=3, out=4, content=secret, role="assistant",
                  stop_reason="end_turn"),
    ])
    r = reader(home)
    result = r.read(SID)
    assert result["input_tokens"] == 3
    assert secret not in json.dumps(result)
    # The cache holds only ids, model labels and numeric counters.
    entry = next(iter(r._cache.values()))
    assert secret not in json.dumps(entry["msgs"])
    assert set(entry["msgs"]["m1"]) == {"model", *usage.TOKEN_KEYS}


def test_session_usage_convenience(tmp_path):
    home = tmp_path / "home"
    write_transcript(home, SID, [assistant("m1", inp=6, out=6)])
    r = reader(home)
    assert usage.session_usage(SID, reader=r)["input_tokens"] == 6


def test_bom_and_crlf_tolerated(tmp_path):
    home = tmp_path / "home"
    directory = home / ".claude" / "projects" / "proj"
    directory.mkdir(parents=True)
    path = directory / f"{SID}.jsonl"
    line = json.dumps(assistant("m1", inp=8, out=8))
    path.write_bytes(b"\xef\xbb\xbf" + (line + "\r\n").encode("utf-8"))
    result = reader(home).read(SID)
    assert result["input_tokens"] == 8
