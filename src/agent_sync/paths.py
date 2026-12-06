"""Project root and database location (architecture D1, D2)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .errors import AgentSyncError, NotInitializedError


def find_root(start: Path | None = None) -> Path:
    """Walk up from *start* to the first directory with ``.agent-sync/config.json``.

    Each directory is checked for the config first; the walk then stops if the
    directory contains ``.git`` (file or directory). Raises
    ``NotInitializedError`` if no root is found.
    """
    if start is None:
        start = Path.cwd()
    start = Path(start).expanduser().resolve()
    for directory in (start, *start.parents):
        if (directory / ".agent-sync" / "config.json").is_file():
            return directory
        if (directory / ".git").exists():
            break
    raise NotInitializedError(
        f"no AgentSync project found from {start} "
        "(stopped at a .git boundary or the filesystem root); run 'agent-sync init'"
    )


def database_path(root: Path) -> Path:
    """Return the database file path for a project root (D2).

    ``AGENT_SYNC_DB`` (an absolute file path) overrides everything. In a linked
    git worktree the database lives at the same project subpath inside the main
    worktree, so all worktrees share one database.
    """
    override = os.environ.get("AGENT_SYNC_DB")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise AgentSyncError("AGENT_SYNC_DB must be an absolute file path")
        return path
    root = Path(root).resolve()
    main_root = _main_worktree_root(root)
    return main_root / ".agent-sync" / "runtime" / "state.db"


def _main_worktree_root(root: Path) -> Path:
    """Map a project root inside a linked worktree to the main worktree.

    Returns *root* unchanged when there is no git, when the common dir is not
    named ``.git`` (submodule, bare repo), or when git cannot be asked.
    """
    try:
        proc = subprocess.run(
            [
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
                "--show-toplevel",
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return root
    if proc.returncode != 0:
        return root
    lines = proc.stdout.strip().splitlines()
    if len(lines) < 2:
        return root
    common_dir = Path(lines[0].strip())
    toplevel = Path(lines[1].strip())
    if common_dir.name != ".git":
        # Submodule (.git/modules/<name>) or bare repo: use the root itself.
        return root
    main_toplevel = common_dir.parent
    try:
        subpath = root.relative_to(toplevel)
    except ValueError:
        return root
    return main_toplevel / subpath
