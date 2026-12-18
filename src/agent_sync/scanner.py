"""Pure file scanning and snapshot comparison.

This module snapshots a project's files and compares two snapshots so that
edits made outside agent sessions can be detected later. It is deliberately
standalone: no database, no events, no imports from other ``agent_sync``
modules, and it never writes to the scanned project.

See ``Docs/Tasks/TASK-002-scanner.md`` for the binding specification.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import stat as stat_module
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

# Root-anchored directories, any-depth directories, file-name patterns and
# root-anchored files, as specified in D11 / TASK-002 and extended by
# TASK-037.  All forms are matched case-insensitively.
DEFAULT_EXCLUDE: tuple[str, ...] = (
    "/.agent-sync/runtime/",
    "/.agent-sync/export/",
    ".git/",
    "node_modules/",
    "__pycache__/",
    ".venv/",
    "obj/",
    ".vs/",
    "settings.local.json",  # Claude Code rewrites it on every saved permission
    "/.agents/hooks.json",  # TASK-037: auto-installed Antigravity hooks
)

# Unity generated directories, added only when the project is a Unity project.
_UNITY_EXCLUDE: tuple[str, ...] = (
    "/Library/",
    "/Temp/",
    "/Logs/",
    "/UserSettings/",
)

_GIT_TIMEOUT = 30
_CHUNK = 1024 * 1024  # read files in 1 MiB chunks
_RACY_NS = 2_000_000_000  # assumed worst-case mtime resolution
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003  # Windows junction


class ScanError(Exception):
    """The scan could not be completed (e.g. a git failure)."""


class IncompatibleSnapshots(ScanError):
    """Two snapshots cannot be compared because their bases differ."""


@dataclass(frozen=True)
class ScanConfig:
    exclude: tuple[str, ...] = DEFAULT_EXCLUDE
    max_hash_bytes: int = 50_000_000


@dataclass(frozen=True)
class FileState:
    digest: str  # "sha256:<hex>", or "stat:<size>:<mtime_ns>" above max_hash_bytes
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class Snapshot:
    mode: str  # "git" or "walk"
    config_key: str  # hash of the effective excludes and max_hash_bytes
    scanned_at_ns: int  # taken before the first file is read
    head: str | None  # commit; None without git or before the first commit
    branch: str | None  # None when detached or without git
    files: dict[str, FileState]  # project-relative path with "/"
    unreadable: tuple[str, ...]  # sorted; a directory covers everything below it

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "config_key": self.config_key,
            "scanned_at_ns": self.scanned_at_ns,
            "head": self.head,
            "branch": self.branch,
            "files": {
                path: {
                    "digest": fs.digest,
                    "size": fs.size,
                    "mtime_ns": fs.mtime_ns,
                }
                for path, fs in self.files.items()
            },
            "unreadable": list(self.unreadable),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        files_raw = data.get("files", {})
        files: dict[str, FileState] = {}
        for path, fs_data in files_raw.items():
            if not isinstance(fs_data, dict):
                raise ValueError("FileState entries must be objects")
            files[str(path)] = FileState(
                digest=str(fs_data["digest"]),
                size=int(fs_data["size"]),
                mtime_ns=int(fs_data["mtime_ns"]),
            )
        unreadable = tuple(sorted(data.get("unreadable") or ()))
        return cls(
            mode=str(data["mode"]),
            config_key=str(data["config_key"]),
            scanned_at_ns=int(data["scanned_at_ns"]),
            head=data.get("head"),
            branch=data.get("branch"),
            files=files,
            unreadable=unreadable,
        )


@dataclass(frozen=True)
class ChangeSet:
    # sorted tuples of project-relative paths
    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]


# ---------------------------------------------------------------------------
# Exclude matching
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Exclude:
    kind: str  # "anchored", "anydir", "file", "anchored_file"
    parts: tuple[str, ...]  # already lowercased


def _compile_exclude(pattern: str) -> _Exclude:
    """Validate and compile one exclude pattern.

    Four forms are accepted, case-insensitively:
      * ``/a/b/``      -- a directory anchored at the root;
      * ``name/``      -- a directory at any depth;
      * ``name``       -- an ``fnmatch`` pattern on the file name (no ``/``);
      * ``/a/b.json``  -- one file anchored at the root (TASK-037).
    Anything else raises :class:`ValueError`.
    """
    if not isinstance(pattern, str) or not pattern:
        raise ValueError(f"invalid exclude pattern {pattern!r}: must be non-empty")
    if pattern.endswith("/"):
        anchored = pattern.startswith("/")
        parts = tuple(pattern.lower()[1 if anchored else 0 : -1].split("/"))
        if not all(parts):
            raise ValueError(f"invalid exclude pattern {pattern!r}: empty path segment")
        if len(parts) > 1 and not anchored:
            raise ValueError(
                f"invalid exclude pattern {pattern!r}: directories at any depth "
                f"must be a bare name ending in '/'"
            )
        return _Exclude("anchored" if anchored else "anydir", parts)
    if pattern.startswith("/"):
        # A root-anchored file path (TASK-037): every segment must be a
        # plain name, so empty, '.' and '..' segments stay invalid.
        parts = tuple(pattern.lower()[1:].split("/"))
        if not all(parts) or any(p in (".", "..") for p in parts):
            raise ValueError(
                f"invalid exclude pattern {pattern!r}: empty or relative "
                f"path segment"
            )
        return _Exclude("anchored_file", parts)
    # No trailing slash and not anchored: a file-name pattern with no '/'.
    if "/" in pattern:
        raise ValueError(
            f"invalid exclude pattern {pattern!r}: a pattern with '/' must be "
            f"a directory ending in '/' or a root-anchored file path"
        )
    if pattern == "." or pattern == "..":
        raise ValueError(f"invalid exclude pattern {pattern!r}")
    return _Exclude("file", (pattern.lower(),))


def _compile_excludes(patterns: tuple[str, ...]) -> tuple[_Exclude, ...]:
    return tuple(_compile_exclude(p) for p in patterns)


def _match_file_pattern(pattern: str, filename: str) -> bool:
    return fnmatch.fnmatchcase(filename.lower(), pattern)


def _is_excluded(excludes: tuple[_Exclude, ...], parts: tuple[str, ...], is_dir: bool) -> bool:
    """Return True if a path (given as lowercased parts) should be excluded.

    ``is_dir`` marks whether the path in question is a directory (for pruning)
    or a file (for filtering).
    """
    dirs = parts if is_dir else parts[:-1]
    for ex in excludes:
        if ex.kind == "file":
            if not is_dir and _match_file_pattern(ex.parts[0], parts[-1]):
                return True
            continue
        if ex.kind == "anchored_file":
            # One exact root-anchored file path (TASK-037); a directory at
            # that path is not itself excluded, only the file would be.
            if not is_dir and parts == ex.parts:
                return True
            continue
        # Directory patterns.  The pattern matches the directory itself and
        # everything underneath it.
        if ex.kind == "anchored":
            # parts must start with the anchored directory's own parts.
            if dirs[: len(ex.parts)] == ex.parts:
                return True
        else:  # anydir
            # The directory appearing as any component of the path.
            if ex.parts[0] in dirs:
                return True
    return False


def is_excluded(root: Path, rel: str, config: ScanConfig = ScanConfig()) -> bool:
    """True if a project-relative file path is excluded (TASK-005, D22).

    Applies exactly the scan's rules to one path: the configured excludes
    plus the defaults and the Unity additions, matched case-insensitively.
    ``rel`` uses "/" separators (D11); backslashes are tolerated. An empty
    path is never excluded.
    """
    parts = tuple(p for p in str(rel).replace("\\", "/").split("/") if p)
    if not parts:
        return False
    effective = _effective_excludes(config, Path(root))
    excludes = _compile_excludes(effective)
    return _is_excluded(excludes, tuple(p.lower() for p in parts), is_dir=False)


# ---------------------------------------------------------------------------
# Digests
# ---------------------------------------------------------------------------


def _stat_digest(size: int, mtime_ns: int) -> str:
    return f"stat:{size}:{mtime_ns}"


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _git_available() -> bool:
    return shutil.which("git") is not None


def _find_git_dir(root: Path) -> Path | None:
    """Return the nearest ``.git`` (file or directory) at or above ``root``."""
    cur = root.resolve() if root.is_dir() else root
    while True:
        candidate = cur / ".git"
        if candidate.is_dir():
            return candidate
        if candidate.is_file():
            return candidate
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _run_git(root: Path, args: list[str], ok: tuple[int, ...] = (0,)) -> str:
    """Run git in ``root`` and return stdout decoded via ``os.fsdecode``.

    A timeout or an exit code outside ``ok`` raises :class:`ScanError`.
    """
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_GIT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ScanError(f"git {args[0]} timed out after {_GIT_TIMEOUT}s") from exc
    except OSError as exc:
        raise ScanError(f"failed to run git {args[0]}: {exc}") from exc

    if proc.returncode not in ok:
        stderr = os.fsdecode(proc.stderr).strip()
        raise ScanError(f"git {' '.join(args)} failed: {stderr}")

    return os.fsdecode(proc.stdout)


def _git_head_and_branch(root: Path) -> tuple[str | None, str | None]:
    """Return (commit, branch); None before the first commit / when detached."""
    # With -q, git exits with 1 for exactly those two cases.
    head = _run_git(root, ["rev-parse", "-q", "--verify", "HEAD"], ok=(0, 1)).strip()
    branch = _run_git(root, ["symbolic-ref", "-q", "--short", "HEAD"], ok=(0, 1)).strip()
    return head or None, branch or None


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def _effective_excludes(config: ScanConfig, root: Path) -> tuple[str, ...]:
    excludes = list(config.exclude)
    if (root / "ProjectSettings" / "ProjectVersion.txt").is_file():
        excludes.extend(_UNITY_EXCLUDE)
    return tuple(excludes)


def _config_key(effective: tuple[str, ...], max_hash_bytes: int) -> str:
    payload = json.dumps(
        {"exclude": sorted(effective), "max_hash_bytes": max_hash_bytes},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_link(path: Path) -> bool:
    """True for symlinks and Windows junctions."""
    try:
        st = path.lstat()
    except OSError:
        return False  # reported when the files below it are read
    return (
        stat_module.S_ISLNK(st.st_mode)
        or getattr(st, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT
    )


def _scan_git(
    root: Path,
    config: ScanConfig,
    excludes: tuple[_Exclude, ...],
    previous: Snapshot | None,
) -> tuple[dict[str, FileState], list[str]]:
    listing = _run_git(
        root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    )
    files: dict[str, FileState] = {}
    unreadable: list[str] = []
    linked: dict[str, bool] = {"": False}

    def below_link(directory: str) -> bool:
        # Git for Windows lists files behind junctions.
        if directory not in linked:
            parent = directory.rpartition("/")[0]
            linked[directory] = below_link(parent) or _is_link(root / directory)
        return linked[directory]

    # A set, because unmerged files are listed once per stage.
    for rel in sorted(set(listing.split("\0"))):
        # Nested repositories are listed as "dir/". Submodules are listed like
        # files, but are directories, which _capture_file skips.
        if not rel or rel.endswith("/"):
            continue
        if _is_excluded(excludes, tuple(rel.lower().split("/")), is_dir=False):
            continue
        if below_link(rel.rpartition("/")[0]):
            continue
        state = _capture_file(root / rel, rel, config, previous, unreadable)
        if state is not None:
            files[rel] = state
    return files, unreadable


def _hash_state(full: Path, size: int, mtime_ns: int, config: ScanConfig) -> FileState:
    """Digest one regular file; shared by the scan and :func:`file_state`.

    Raises ``OSError`` when the file cannot be read.
    """
    if size > config.max_hash_bytes:
        return FileState(_stat_digest(size, mtime_ns), size, mtime_ns)
    h = hashlib.sha256()
    with open(full, "rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return FileState(f"sha256:{h.hexdigest()}", size, mtime_ns)


def _capture_file(
    full: Path,
    rel: str,
    config: ScanConfig,
    previous: Snapshot | None,
    unreadable: list[str],
) -> FileState | None:
    """Return the state of one file, or None if there is nothing to record."""
    prev = previous.files.get(rel) if previous is not None else None
    try:
        st = full.lstat()
        if not stat_module.S_ISREG(st.st_mode):
            return None  # link, directory or device
        size, mtime_ns = st.st_size, st.st_mtime_ns

        # A file modified around the previous scan may have been modified again
        # within the timestamp resolution, so equal metadata proves nothing.
        if (
            prev is not None
            and (prev.size, prev.mtime_ns) == (size, mtime_ns)
            and mtime_ns <= previous.scanned_at_ns - _RACY_NS
        ):
            return prev

        return _hash_state(full, size, mtime_ns, config)
    except (FileNotFoundError, NotADirectoryError):
        return None  # deleted, possibly during the scan
    except OSError:
        unreadable.append(rel)
        return prev


def _scan_walk(
    root: Path,
    config: ScanConfig,
    excludes: tuple[_Exclude, ...],
    previous: Snapshot | None,
) -> tuple[dict[str, FileState], list[str]]:
    files: dict[str, FileState] = {}
    unreadable: list[str] = []

    def on_error(exc: OSError) -> None:
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            return  # deleted during the scan
        rel = Path(exc.filename).relative_to(root).as_posix()
        if rel == ".":
            raise ScanError(f"cannot read {root}: {exc}") from exc
        unreadable.append(rel)
        if previous is not None:
            for path, state in previous.files.items():
                if path.startswith(rel + "/"):
                    files[path] = state

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        directory = Path(dirpath)
        prefix = directory.relative_to(root).parts
        lowered = tuple(part.lower() for part in prefix)
        # Prune excluded directories and links without entering them.
        dirnames[:] = [
            name
            for name in dirnames
            if not _is_excluded(excludes, (*lowered, name.lower()), is_dir=True)
            and not _is_link(directory / name)
        ]
        for name in filenames:
            if _is_excluded(excludes, (*lowered, name.lower()), is_dir=False):
                continue
            rel = "/".join((*prefix, name))
            state = _capture_file(directory / name, rel, config, previous, unreadable)
            if state is not None:
                files[rel] = state
    return files, unreadable


def scan(
    root: Path,
    config: ScanConfig = ScanConfig(),
    previous: Snapshot | None = None,
) -> Snapshot:
    """Snapshot ``root`` and (optionally) reuse ``previous`` hashes.

    Uses git mode when ``root`` or a parent contains ``.git`` and git is
    installed; otherwise walks the tree.  A git failure raises
    :class:`ScanError` (it never falls back to walking).
    """
    root = Path(root)
    if not root.is_dir():
        raise ScanError(f"not a directory: {root}")

    effective = _effective_excludes(config, root)
    excludes = _compile_excludes(effective)
    config_key = _config_key(effective, config.max_hash_bytes)
    if previous is not None and previous.config_key != config_key:
        previous = None
    scanned_at_ns = time.time_ns()

    head = branch = None
    if _git_available() and _find_git_dir(root) is not None:
        mode = "git"
        files, unreadable = _scan_git(root, config, excludes, previous)
        head, branch = _git_head_and_branch(root)
    else:
        mode = "walk"
        files, unreadable = _scan_walk(root, config, excludes, previous)
    return Snapshot(
        mode=mode,
        config_key=config_key,
        scanned_at_ns=scanned_at_ns,
        head=head,
        branch=branch,
        files=files,
        unreadable=tuple(sorted(unreadable)),
    )


_STATE_CACHE: dict[tuple, tuple[tuple, int, FileState]] = {}


def cached_file_state(
    root: Path, rel: str, config: ScanConfig = ScanConfig()
) -> FileState | None:
    """Like :func:`file_state`, but reuse this process's earlier digest.

    For read-only freshness checks that hash the same files on every call.
    A digest is reused only when size, mtime and file ID are unchanged and
    the mtime is older than the hash by more than the racy window, the
    scan's own rule. Writes (new anchors) use :func:`file_state`.
    """
    full = Path(root) / rel
    try:
        st = full.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat_module.S_ISREG(st.st_mode):
        return None
    key = (str(full), config.max_hash_bytes)
    signature = (st.st_size, st.st_mtime_ns, st.st_ino)
    cached = _STATE_CACHE.get(key)
    if cached is not None and cached[0] == signature and st.st_mtime_ns <= cached[1] - _RACY_NS:
        return cached[2]
    hashed_at = time.time_ns()
    state = _hash_state(full, st.st_size, st.st_mtime_ns, config)
    if len(_STATE_CACHE) >= 8192:
        _STATE_CACHE.clear()
    _STATE_CACHE[key] = (signature, hashed_at, state)
    return state


def file_state(
    root: Path, rel: str, config: ScanConfig = ScanConfig()
) -> FileState | None:
    """Return the current state of one project-relative file (TASK-003).

    Shares the scan's hashing code and ``max_hash_bytes`` rule, but never
    reuses a previous digest.  Returns ``None`` for a missing file (or one
    that is not a regular file, like the scan); raises ``OSError`` for an
    unreadable one.
    """
    full = Path(root) / rel
    try:
        st = full.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat_module.S_ISREG(st.st_mode):
        return None
    return _hash_state(full, st.st_size, st.st_mtime_ns, config)


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------


def _is_unreadable(path: str, unreadable: set[str]) -> bool:
    """True if the path or a directory above it could not be read."""
    while path:
        if path in unreadable:
            return True
        path = path.rpartition("/")[0]
    return False


def diff(old: Snapshot, new: Snapshot) -> ChangeSet:
    """Compare two snapshots of the same basis.

    Raises :class:`IncompatibleSnapshots` when ``mode`` or ``config_key``
    differ.  Paths unreadable in ``new`` are ignored.  Paths unreadable in
    ``old`` are compared with their carried-over state, so that an edit made
    while a file was locked is still reported; without one they are ignored.
    """
    if old.mode != new.mode or old.config_key != new.config_key:
        raise IncompatibleSnapshots(
            f"cannot compare snapshots with mode={old.mode!r}/{new.mode!r} "
            f"and config_key={old.config_key!r}/{new.config_key!r}"
        )

    old_unreadable, new_unreadable = set(old.unreadable), set(new.unreadable)
    old_files = {
        p: fs for p, fs in old.files.items() if not _is_unreadable(p, new_unreadable)
    }
    new_files = {
        p: fs
        for p, fs in new.files.items()
        if not _is_unreadable(p, new_unreadable)
        and (p in old.files or not _is_unreadable(p, old_unreadable))
    }

    added = sorted(p for p in new_files if p not in old_files)
    deleted = sorted(p for p in old_files if p not in new_files)
    modified = sorted(
        p
        for p in old_files.keys() & new_files.keys()
        if old_files[p].digest != new_files[p].digest
    )

    return ChangeSet(
        added=tuple(added), modified=tuple(modified), deleted=tuple(deleted)
    )