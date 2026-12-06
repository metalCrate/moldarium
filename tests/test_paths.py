"""Root lookup and database location (D1, D2) — acceptance criteria 1 and 2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_sync.core import AgentSync
from agent_sync.errors import AgentSyncError, NotInitializedError
from agent_sync.paths import database_path, find_root

from conftest import git_available, run_git


def make_config(root: Path) -> None:
    (root / ".agent-sync").mkdir(parents=True, exist_ok=True)
    (root / ".agent-sync" / "config.json").write_text(
        json.dumps({"schema_version": 1}), encoding="utf-8"
    )


def test_root_lookup_from_subdirectory(tmp_path):
    root = tmp_path / "project"
    make_config(root)
    deep = root / "a" / "b" / "c"
    deep.mkdir(parents=True)
    assert find_root(deep) == root.resolve()


def test_git_boundary_stops_walk(tmp_path):
    # A .git directory stops the walk even if a config exists above it.
    outer = tmp_path / "outer"
    make_config(outer)
    repo = outer / "repo"
    (repo / ".git").mkdir(parents=True)
    start = repo / "sub"
    start.mkdir()
    with pytest.raises(NotInitializedError):
        find_root(start)


def test_git_file_boundary_stops_walk(tmp_path):
    # A .git *file* (worktree/submodule style) is also a boundary.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    with pytest.raises(NotInitializedError):
        find_root(repo)


def test_config_wins_over_git_in_same_directory(tmp_path):
    root = tmp_path / "project"
    make_config(root)
    (root / ".git").mkdir()
    assert find_root(root) == root.resolve()


def test_path_with_spaces(tmp_path):
    root = tmp_path / "my project with spaces"
    make_config(root)
    deep = root / "src dir" / "nested"
    deep.mkdir(parents=True)
    assert find_root(deep) == root.resolve()
    with AgentSync.open(deep) as sync:
        assert sync.db_path == root.resolve() / ".agent-sync" / "runtime" / "state.db"
        result = sync.publish_event(
            {"type": "finding_reported", "summary": "spaces work"}
        )
        assert result.event.event_id == 1
    assert sync.db_path.is_file()


def test_not_initialized(tmp_path):
    (tmp_path / ".git").mkdir()  # guarantee a boundary near the start
    start = tmp_path / "sub"
    start.mkdir()
    with pytest.raises(NotInitializedError):
        find_root(start)


def test_no_git_uses_root_itself(project_root):
    assert database_path(project_root) == (
        project_root.resolve() / ".agent-sync" / "runtime" / "state.db"
    )


def test_agent_sync_db_override(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    make_config(root)  # config only; no database created yet
    override = tmp_path / "elsewhere" / "custom.db"
    monkeypatch.setenv("AGENT_SYNC_DB", str(override))
    with AgentSync.open(root) as sync:
        assert sync.db_path == override
        sync.publish_event({"type": "finding_reported", "summary": "override"})
    assert override.is_file()
    # The default location was not created.
    assert not (root / ".agent-sync" / "runtime" / "state.db").exists()


def test_agent_sync_db_must_be_absolute(monkeypatch, project_root):
    monkeypatch.setenv("AGENT_SYNC_DB", "relative/state.db")
    with pytest.raises(AgentSyncError, match="AGENT_SYNC_DB"):
        database_path(project_root)


@pytest.mark.skipif(not git_available(), reason="git is not installed")
class TestWorktrees:
    def _init_repo(self, path: Path, project_rel: str) -> Path:
        path.mkdir(parents=True)
        assert run_git(["init", "-q", "-b", "main"], path).returncode == 0
        project = path / project_rel if project_rel else path
        make_config(project)
        assert run_git(["add", "-A"], path).returncode == 0
        commit = run_git(
            [
                "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "-q", "-m", "init",
            ],
            path,
        )
        assert commit.returncode == 0, commit.stderr
        return project

    def _add_worktree(self, repo: Path, wt: Path) -> None:
        result = run_git(["worktree", "add", "-q", str(wt), "-b", "wt"], repo)
        assert result.returncode == 0, result.stderr

    def test_linked_worktree_subdirectory_project(self, tmp_path):
        repo = tmp_path / "main repo"
        self._init_repo(repo, "sub/proj")
        wt = tmp_path / "linked worktree"
        self._add_worktree(repo, wt)
        wt_project = wt / "sub" / "proj"
        assert (wt_project / ".agent-sync" / "config.json").is_file()

        with AgentSync.open(wt_project) as sync:
            expected = repo / "sub" / "proj" / ".agent-sync" / "runtime" / "state.db"
            assert sync.db_path == expected
            sync.publish_event(
                {"type": "finding_reported", "summary": "from worktree"}
            )
        assert expected.is_file()
        # The worktree itself got no database.
        assert not (wt_project / ".agent-sync" / "runtime").exists()

        # Opening from the main worktree shares the same database.
        with AgentSync.open(repo / "sub" / "proj") as sync:
            assert sync.db_path == expected
            assert sync.status().revision == 1

    def test_linked_worktree_root_project(self, tmp_path):
        repo = tmp_path / "mainrepo"
        self._init_repo(repo, "")
        wt = tmp_path / "wt"
        self._add_worktree(repo, wt)
        with AgentSync.open(wt) as sync:
            assert sync.db_path == repo / ".agent-sync" / "runtime" / "state.db"

    def test_open_from_worktree_subdirectory_of_project(self, tmp_path):
        repo = tmp_path / "mainrepo"
        self._init_repo(repo, "sub/proj")
        wt = tmp_path / "wt"
        self._add_worktree(repo, wt)
        deep = wt / "sub" / "proj" / "src"
        deep.mkdir(parents=True)
        with AgentSync.open(deep) as sync:
            assert sync.db_path == (
                repo / "sub" / "proj" / ".agent-sync" / "runtime" / "state.db"
            )
