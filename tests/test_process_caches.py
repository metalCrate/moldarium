"""Per-process caches reuse work only for files that cannot have changed."""

import os
import subprocess
import time

from agent_sync import knowledge_index, paths, retrieval, scanner

OLD = 1_000_000_000_000_000_000  # 2001, far outside the racy window


def _age(path, ns=OLD):
    os.utime(path, ns=(ns, ns))


def test_cached_file_state_reuses_only_old_unchanged_files(tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    target.write_text("one", encoding="utf-8")
    _age(target)
    calls = []
    real = scanner._hash_state
    monkeypatch.setattr(scanner, "_hash_state", lambda *a: calls.append(1) or real(*a))
    first = scanner.cached_file_state(tmp_path, "a.txt")
    assert scanner.cached_file_state(tmp_path, "a.txt") == first
    assert len(calls) == 1
    target.write_text("two", encoding="utf-8")  # same size, new mtime
    assert scanner.cached_file_state(tmp_path, "a.txt").digest != first.digest
    assert scanner.cached_file_state(tmp_path, "a.txt").digest != first.digest
    assert len(calls) == 3  # the fresh mtime is inside the racy window: rehash


def test_cached_file_state_sees_deletion(tmp_path):
    target = tmp_path / "gone.txt"
    target.write_text("x", encoding="utf-8")
    _age(target)
    assert scanner.cached_file_state(tmp_path, "gone.txt") is not None
    target.unlink()
    assert scanner.cached_file_state(tmp_path, "gone.txt") is None


def test_doc_cache_returns_new_text_after_an_edit(tmp_path):
    doc = tmp_path / "Doc.md"
    doc.write_bytes(b"# A\n\nfirst\n")
    _age(doc)
    assert knowledge_index._read_doc(doc) == ("A", "# A\n\nfirst\n")
    assert knowledge_index._read_doc(doc)[1] is knowledge_index._read_doc(doc)[1]
    doc.write_bytes(b"# B\n\nsecond\n")
    _age(doc, OLD + 1)
    assert knowledge_index._read_doc(doc) == ("B", "# B\n\nsecond\n")


def test_search_layout_cache_matches_uncached_ranking(tmp_path):
    body = "# Solver\n\n## Timestep\n\nfixed timestep of 1/120 s\n\n## Logging\n\nverbose\n"
    first = retrieval._passage(retrieval._layout(body, True), "fixed timestep", {"fixed", "timestep"})
    retrieval._layout.cache_clear()
    again = retrieval._passage(retrieval._layout(body, True), "fixed timestep", {"fixed", "timestep"})
    assert first == again == (4, "Timestep")


def test_worktree_root_is_cached_until_git_changes(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    calls = []
    real = paths._main_worktree_root
    monkeypatch.setattr(paths, "_main_worktree_root", lambda r: calls.append(r) or real(r))
    paths.database_path(root)
    paths.database_path(root)
    assert len(calls) == 1
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    paths.database_path(root)
    assert len(calls) == 2
