"""Install and remove AgentSync's Claude Code hooks (TASK-005).

Merges into ``.claude/settings.local.json`` of the current project, preserving
all other settings and hooks. Writes are atomic; a BOM is tolerated; an
invalid file is left untouched with an error. Repeating install changes
nothing; a changed Python path replaces the old entries. Uninstall removes
only AgentSync's entries and the containers it leaves empty.

TASK-037 adds :func:`ensure_startup_setup`: a cached, best-effort auto-setup
of both hook configs and (when ``~/.gemini`` exists) Antigravity's global MCP
registration, run by project-scoped CLI startup commands.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, locks
from .errors import AgentSyncError
from .paths import database_path

HOOK_CLIENTS = ("claude", "agy")
AGY_HOOK_NAME = "agent-sync"
HOOK_ARGS = ["-P", "-m", "agent_sync", "hook"]
EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "Stop",
    "SessionEnd",
)
MATCHERS = {
    "PreToolUse": "Bash|PowerShell",
    "PostToolUse": "Write|Edit|NotebookEdit",
}
# PermissionRequest may wait for the web hub (prompts.MAX_WAIT is below this).
TIMEOUTS = {"SessionStart": 60, "UserPromptSubmit": 30, "PermissionRequest": 600}
DEFAULT_TIMEOUT = 10


def settings_path(root: Path) -> Path:
    return Path(root) / ".claude" / "settings.local.json"


def agy_hooks_path(root: Path) -> Path:
    return Path(root) / ".agents" / "hooks.json"


def _agy_command(command: str) -> str:
    return f'"{command}" -P -m agent_sync hook'


def _agy_hook_spec(command: str) -> dict:
    cmd = _agy_command(command)
    return {
        "SessionStart": [{"type": "command", "command": cmd, "timeout": 60}],
        "PreInvocation": [{"type": "command", "command": cmd, "timeout": 30}],
        "PreToolUse": [
            {
                "matcher": "run_command",
                "hooks": [{"type": "command", "command": cmd, "timeout": 10}],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "write_file|edit_file",
                "hooks": [{"type": "command", "command": cmd, "timeout": 10}],
            }
        ],
        "Stop": [{"type": "command", "command": cmd, "timeout": 10}],
    }


def _merge_agy(settings: dict, command: str) -> dict:
    merged = json.loads(json.dumps(settings))
    merged[AGY_HOOK_NAME] = _agy_hook_spec(command)
    return merged


def _remove_ours_agy(settings: dict) -> dict:
    cleaned = json.loads(json.dumps(settings))
    cleaned.pop(AGY_HOOK_NAME, None)
    return cleaned


def check_importable() -> bool:
    """Verify in a real subprocess that THIS Python can import agent_sync:
    no PYTHONPATH, from a neutral directory (never the project, so a
    project-local package cannot satisfy the check)."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        proc = subprocess.run(
            [sys.executable, "-P", "-c", "import agent_sync"],
            cwd=tempfile.gettempdir(),
            env=env,
            capture_output=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _entry(command: str, event: str) -> dict:
    return {
        "type": "command",
        "command": command,
        "args": list(HOOK_ARGS),
        "timeout": TIMEOUTS.get(event, DEFAULT_TIMEOUT),
    }


def _is_ours(hook: object) -> bool:
    return (
        isinstance(hook, dict)
        and hook.get("type") == "command"
        and hook.get("args") == HOOK_ARGS
    )


def _read_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    raw = path.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8-sig"))  # D12: tolerate a BOM
    except (UnicodeDecodeError, ValueError) as exc:
        raise AgentSyncError(
            f"{path} is not valid JSON; left untouched: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise AgentSyncError(
            f"{path} must contain a JSON object; left untouched"
        )
    return data


def _atomic_write(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _merge(settings: dict, command: str) -> dict:
    """Add or refresh AgentSync's entries; keep everything else in place."""
    merged = json.loads(json.dumps(settings))  # deep copy
    hooks = merged.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise AgentSyncError("settings 'hooks' must be an object; left untouched")
    for event in EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise AgentSyncError(
                f"settings 'hooks.{event}' must be a list; left untouched"
            )
        matcher = MATCHERS.get(event)
        entry = _entry(command, event)
        replaced = False
        for group in groups:
            if not isinstance(group, dict):
                continue
            if matcher is not None and group.get("matcher") != matcher:
                continue
            hook_list = group.get("hooks")
            if not isinstance(hook_list, list):
                continue
            for i, hook in enumerate(hook_list):
                if _is_ours(hook):
                    hook_list[i] = entry
                    replaced = True
                    break
            if replaced:
                break
        if not replaced:
            group = {"hooks": [entry]}
            if matcher is not None:
                group = {"matcher": matcher, "hooks": [entry]}
            groups.append(group)
    return merged


def _remove_ours(settings: dict) -> dict:
    """Remove AgentSync's entries and the containers *we* leave empty.

    A container that was already empty before our removal (a user-owned
    ``"Stop": []`` or ``"hooks": {}``) is preserved: only event lists we
    emptied by dropping our own groups, and a ``hooks`` object that became
    empty because we deleted such an event, are removed.
    """
    cleaned = json.loads(json.dumps(settings))
    hooks = cleaned.get("hooks")
    if not isinstance(hooks, dict):
        return cleaned
    removed_any = False
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        removed_here = False
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            hook_list = group.get("hooks")
            if isinstance(hook_list, list):
                kept = [h for h in hook_list if not _is_ours(h)]
                if len(kept) != len(hook_list):
                    removed_here = True
                    if not kept:
                        continue  # we emptied the group: drop it
                    group = {**group, "hooks": kept}
            kept_groups.append(group)
        if kept_groups:
            hooks[event] = kept_groups
        elif removed_here:
            del hooks[event]  # we emptied a previously non-empty event
        if removed_here:
            removed_any = True
        # else: a pre-existing empty list is user-owned; leave it in place
    if not hooks and removed_any:
        del cleaned["hooks"]
    return cleaned


def _record_opt_out(path: Path, name: str, disabled: bool) -> None:
    """``set_setup_opt_out`` with a locked/read-only file surfaced as a clear
    domain error instead of an ``OSError`` traceback. A malformed opt-out file
    already raises ``AgentSyncError`` from ``_read_opt_out``."""
    try:
        set_setup_opt_out(path, name, disabled)
    except OSError as exc:
        raise AgentSyncError(
            f"cannot update {path}; fix or delete it: {exc}"
        ) from exc


def _rollback_opt_out(path: Path, name: str, disabled: bool) -> None:
    """Best-effort restore of the previous opt-out after the second step of an
    install/uninstall failed, so the hook file and the recorded choice never
    diverge. Never masks the original error."""
    try:
        set_setup_opt_out(path, name, disabled)
    except (AgentSyncError, OSError):
        pass


def install(root: Path, *, client: str = "claude") -> dict:
    """Merge the hooks into the project's hook config for *client* (``claude``
    -> ``.claude/settings.local.json``, ``agy`` -> ``.agents/hooks.json``),
    then run one detection so the first session does not pay for the initial
    scan. Returns ``{"settings", "detection", "detection_error"}``.

    The opt-out is cleared *before* the hook file is written: a failure to
    record it leaves the hooks untouched and surfaces an error. If the write
    then fails, the opt-out is restored so startup auto-setup does not silently
    install hooks the explicit install reported as failed."""
    if client not in HOOK_CLIENTS:
        raise AgentSyncError(
            f"unknown hooks client {client!r}; expected one of: "
            + ", ".join(HOOK_CLIENTS)
        )
    root = Path(root).resolve()
    if not check_importable():
        raise AgentSyncError(
            f"{sys.executable} cannot import agent_sync without PYTHONPATH; "
            "from the Moldarium checkout, install it with: python -m pip install -e ."
        )
    path = agy_hooks_path(root) if client == "agy" else settings_path(root)
    settings = _read_settings(path)
    command = os.path.abspath(sys.executable)  # resolving would leave a venv
    merged = (
        _merge_agy(settings, command)
        if client == "agy"
        else _merge(settings, command)
    )
    opt_out = _hooks_opt_out_path(root)
    was_opted_out = client in _read_opt_out(opt_out)
    _record_opt_out(opt_out, client, False)
    try:
        if merged != settings or not path.exists():
            _atomic_write(path, merged)
    except (OSError, ValueError) as exc:
        _rollback_opt_out(opt_out, client, was_opted_out)
        raise AgentSyncError(f"cannot update {path}: {exc}") from exc

    detection = None
    detection_error = None
    try:
        from .core import AgentSync

        with AgentSync.open(root) as sync:
            detection = sync.detect_changes().status
    except Exception as exc:
        # The hooks are installed; a failed initial scan is a warning, not a
        # failed install (the first session retries detection anyway).
        detection_error = " ".join(str(exc).split())
    return {
        "settings": path,
        "detection": detection,
        "detection_error": detection_error,
    }


def uninstall(root: Path, *, client: str = "claude") -> Path:
    """Remove only AgentSync's entries (a missing file is fine) and remember
    the choice, so that startup auto-setup does not add them again.

    The opt-out is recorded *before* the hook file is touched: if recording it
    fails (read-only/locked or malformed ``setup_opt_out.json``) the hooks are
    left unchanged and the error surfaces, so a later startup setup does not
    re-add hooks that were never removed. If the hook write then fails, the
    opt-out is restored so the file and the recorded choice do not diverge."""
    if client not in HOOK_CLIENTS:
        raise AgentSyncError(
            f"unknown hooks client {client!r}; expected one of: "
            + ", ".join(HOOK_CLIENTS)
        )
    resolved = Path(root).resolve()
    path = agy_hooks_path(resolved) if client == "agy" else settings_path(resolved)
    opt_out = _hooks_opt_out_path(resolved)
    was_opted_out = client in _read_opt_out(opt_out)
    _record_opt_out(opt_out, client, True)
    try:
        if path.exists():
            settings = _read_settings(path)
            cleaned = (
                _remove_ours_agy(settings)
                if client == "agy"
                else _remove_ours(settings)
            )
            if cleaned != settings:
                if client == "agy" and not cleaned:
                    path.unlink()
                    try:
                        path.parent.rmdir()
                    except OSError:
                        pass
                else:
                    _atomic_write(path, cleaned)
    except AgentSyncError:
        _rollback_opt_out(opt_out, client, was_opted_out)
        raise
    except OSError as exc:
        _rollback_opt_out(opt_out, client, was_opted_out)
        raise AgentSyncError(f"cannot update {path}: {exc}") from exc
    return path


# ---------------------------------------------------------------------------
# Cached startup auto-setup (TASK-037)
# ---------------------------------------------------------------------------

SETUP_CACHE_NAME = "setup_cache.json"
SETUP_CACHE_LOCK_NAME = "setup_cache.lock"
SETUP_OPT_OUT_NAME = "setup_opt_out.json"
_SETUP_CACHE_FORMAT = 2


def _auto_setup_enabled() -> bool:
    """Test isolation: under pytest (or with the explicit opt-out) auto-setup
    is a no-op, so suites never touch the real ``~/.gemini`` or inject files
    into fixtures. ``AGENT_SYNC_AUTO_SETUP=1`` overrides both for tests that
    exercise the real path."""
    if os.environ.get("AGENT_SYNC_AUTO_SETUP") == "1":
        return True
    if os.environ.get("AGENT_SYNC_NO_AUTO_SETUP") == "1":
        return False
    return "PYTEST_CURRENT_TEST" not in os.environ


def _setup_cache_path(root: Path) -> Path:
    """``database_path(root).parent / setup_cache.json`` (D2), computed
    without a git subprocess in the common case so a cache hit stays fast.

    Mirrors ``paths.database_path``: with ``AGENT_SYNC_DB`` the cache sits
    next to the override; otherwise the database is
    ``<root>/.agent-sync/runtime/state.db`` unless a ``.git`` *file* (linked
    worktree / submodule) at or above the root remaps it -- a ``.git``
    *directory* always maps back to the root itself. Only the ``.git``-file
    case pays for the real git query via ``database_path``.
    """
    override = os.environ.get("AGENT_SYNC_DB")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise AgentSyncError("AGENT_SYNC_DB must be an absolute file path")
        return path.parent / SETUP_CACHE_NAME
    root = Path(root).resolve()
    cur = root
    while True:
        git = cur / ".git"
        if git.is_file():
            return database_path(root).parent / SETUP_CACHE_NAME
        if git.is_dir():
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return root / ".agent-sync" / "runtime" / SETUP_CACHE_NAME


def _hooks_opt_out_path(root: Path) -> Path:
    """Hook opt-outs are local to this project: beside the setup cache."""
    return _setup_cache_path(root).with_name(SETUP_OPT_OUT_NAME)


def mcp_opt_out_path() -> Path:
    """The Antigravity MCP entry is user-level, and so is its opt-out."""
    return Path(os.path.expanduser("~")) / ".agent-sync" / SETUP_OPT_OUT_NAME


def _read_opt_out(path: Path) -> set[str]:
    """What an uninstall switched off. An unreadable file raises, so that
    startup warns and installs nothing rather than ignoring the choice."""
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        raise AgentSyncError(f"cannot read {path}; fix or delete it: {exc}") from exc
    names = data.get("disabled") if isinstance(data, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise AgentSyncError(f"{path} needs a 'disabled' list; fix or delete it")
    return set(names)


def set_setup_opt_out(path: Path, name: str, disabled: bool) -> None:
    """Remember an uninstall, or forget it after an explicit install."""
    names = _read_opt_out(path)
    if (name in names) == disabled:
        return
    names ^= {name}
    if names:
        _atomic_write(path, {"disabled": sorted(names)})
    else:
        path.unlink()


def _setup_opt_outs(root: Path) -> set[str]:
    """Opted-out hook clients, plus ``mcp``."""
    return (_read_opt_out(_hooks_opt_out_path(root)) & set(HOOK_CLIENTS)) | (
        _read_opt_out(mcp_opt_out_path()) & {"mcp"}
    )


def _setup_tracked_files(root: Path, opted_out: set[str]) -> dict[str, int | None]:
    """Tracked absolute path -> ``mtime_ns`` (``None`` when absent).

    Opted-out files are not tracked, so changing an opt-out is a cache miss.
    The Antigravity config is tracked only while ``~/.gemini`` exists. The
    home and config paths mirror ``delegate._home()`` and
    ``mcp_server.agy_mcp_config_path()`` without importing those modules, so
    the cache-hit path stays import-free and fast.
    """
    home = Path(os.path.expanduser("~"))
    paths = []
    if "claude" not in opted_out:
        paths.append(settings_path(root))
    if "agy" not in opted_out:
        paths.append(agy_hooks_path(root))
    gemini = home / ".gemini"
    if "mcp" not in opted_out and gemini.is_dir():
        paths.append(gemini / "config" / "mcp_config.json")
    tracked: dict[str, int | None] = {}
    for path in paths:
        try:
            tracked[str(path)] = path.stat().st_mtime_ns
        except OSError:
            tracked[str(path)] = None
    return tracked


def _setup_cache_key(root: Path) -> str:
    """The per-project key inside the shared ``setup_cache.json`` (D2).

    Linked git worktrees of one repository share one database directory, so
    they share this cache file. Each remembers its own tracked hook files
    under its resolved root path, case-normalized on Windows like every other
    path comparison, so two worktrees never overwrite each other's entry.
    """
    return os.path.normcase(str(Path(root).resolve()))


def _read_setup_cache(cache_path: Path) -> dict:
    """The current cache document, or an empty format-2 document.

    A legacy un-keyed file (format 1), a malformed file or a missing file is
    treated as an empty cache: a cache miss that is upgraded on the next
    write. Other projects' well-formed entries are preserved.
    """
    try:
        data = json.loads(cache_path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        data = None
    projects = data.get("projects") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("format") != _SETUP_CACHE_FORMAT
        or not isinstance(projects, dict)
    ):
        return {"format": _SETUP_CACHE_FORMAT, "projects": {}}
    return {
        "format": _SETUP_CACHE_FORMAT,
        "projects": {
            key: entry
            for key, entry in projects.items()
            if isinstance(key, str) and isinstance(entry, dict)
        },
    }


def _setup_cache_hit(
    cache_path: Path, key: str, tracked: dict[str, int | None]
) -> bool:
    """True only when every tracked file still exists with the recorded
    mtime, under the same Python path and package version, for this project
    (worktree root). A legacy un-keyed file is a miss."""
    if any(mtime is None for mtime in tracked.values()):
        return False
    try:
        data = json.loads(cache_path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    projects = data.get("projects") if isinstance(data, dict) else None
    entry = projects.get(key) if isinstance(projects, dict) else None
    return (
        isinstance(data, dict)
        and data.get("format") == _SETUP_CACHE_FORMAT
        and isinstance(entry, dict)
        and entry.get("version") == __version__
        and entry.get("python") == os.path.abspath(sys.executable)
        and entry.get("files") == tracked
    )


def _write_setup_cache(cache_path: Path, key: str, entry: dict) -> None:
    """Merge one project's entry into the shared cache file, preserving the
    other worktrees' entries; a legacy format-1 file is replaced.

    A short lock beside the file serializes first-time setups from two
    worktrees sharing one database directory. If the lock stays busy startup
    still merges, so a lost update can only cost one recomputed startup.
    """
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.with_name(SETUP_CACHE_LOCK_NAME)
    with open(lock_path, "ab+") as lock:
        deadline = time.monotonic() + 5
        while not locks.try_lock(lock):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        document = _read_setup_cache(cache_path)
        document["projects"][key] = entry
        _atomic_write(cache_path, document)


def _setup_warn(result: dict, message: object) -> None:
    """One concise stderr line; never stdout, never raises."""
    text = "agent-sync auto-setup: " + " ".join(str(message).split())
    result["warnings"].append(text)
    try:
        print(text, file=sys.stderr)
    except Exception:
        pass


def ensure_startup_setup(root: Path) -> dict:
    """Ensure both hook configs and (when ``~/.gemini`` exists) Antigravity's
    global MCP entry are installed, backed by ``setup_cache.json`` (TASK-037).

    On a cache hit this returns immediately without spawning
    ``check_importable()`` or rewriting anything. On a miss it checks
    importability once, idempotently merges the hook configs (no detection
    scan: the first hook session detects anyway) and installs the MCP entry.
    The cache is written atomically only after everything applicable
    succeeded, so a failure is retried on the next startup. Whatever an
    explicit uninstall removed stays off until an explicit install.

    Never raises and never prints to stdout: failures log one concise
    ``stderr`` warning when actionable, otherwise they skip silently.
    Returns ``{"status", "cache", "changed", "warnings"}`` where status is
    one of ``disabled``, ``cache_hit``, ``setup``, ``skipped``, ``failed``.
    """
    result: dict = {"status": "skipped", "cache": None, "changed": [], "warnings": []}
    if not _auto_setup_enabled():
        result["status"] = "disabled"
        return result
    try:
        root = Path(root).resolve()
        if not root.is_dir():
            return result
        cache_path = _setup_cache_path(root)
        result["cache"] = str(cache_path)
        opted_out = _setup_opt_outs(root)
        key = _setup_cache_key(root)
        if _setup_cache_hit(
            cache_path, key, _setup_tracked_files(root, opted_out)
        ):
            result["status"] = "cache_hit"
            return result
        return _run_startup_setup(root, cache_path, result, opted_out)
    except Exception as exc:  # never break a CLI command (D20 spirit)
        result["status"] = "failed"
        _setup_warn(result, exc)
        return result


def _agy_long_wait_opted_in(mcp_server) -> bool:
    """True when the installed ``agent-sync`` entry already carries the
    wait-cap env (the user's ``mcp --install --long-wait`` opt-in).

    TASK-040 M1: startup preserves that opt-in instead of silently reverting
    it; only an explicit ``mcp --install`` without ``--long-wait`` removes the
    cap. Reads through the same helpers ``install_agy_config`` uses, so a
    malformed or unreadable config raises here into the caller's existing
    warning path rather than being mistaken for "no opt-in".
    """
    config = mcp_server._read_agy_config(mcp_server.agy_mcp_config_path())
    servers = config.get("mcpServers")
    entry = servers.get("agent-sync") if isinstance(servers, dict) else None
    env = entry.get("env") if isinstance(entry, dict) else None
    return isinstance(env, dict) and mcp_server.WAIT_LIMIT_ENV in env


def _run_startup_setup(
    root: Path, cache_path: Path, result: dict, opted_out: set[str]
) -> dict:
    if not check_importable():
        result["status"] = "skipped"
        _setup_warn(
            result,
            f"{sys.executable} cannot import agent_sync without PYTHONPATH; "
            "hooks were not auto-installed. From the Moldarium checkout, "
            "install it with: python -m pip install -e .",
        )
        return result
    command = os.path.abspath(sys.executable)  # resolving would leave a venv
    ok = True
    for client in HOOK_CLIENTS:
        if client in opted_out:
            continue
        path = agy_hooks_path(root) if client == "agy" else settings_path(root)
        try:
            settings = _read_settings(path)
            merged = (
                _merge_agy(settings, command)
                if client == "agy"
                else _merge(settings, command)
            )
            if merged != settings or not path.exists():
                _atomic_write(path, merged)
                result["changed"].append(str(path))
        except (AgentSyncError, OSError) as exc:
            ok = False
            _setup_warn(result, f"{path}: {exc}")
    if "mcp" not in opted_out and (
        Path(os.path.expanduser("~")) / ".gemini"
    ).is_dir():
        try:
            from . import mcp_server

            install = mcp_server.install_agy_config
        except (ImportError, AttributeError):
            install = None  # TASK-036 not merged: retry on a later startup
        if install is None:
            ok = False
        else:
            try:
                path, changed = install(
                    long_wait=_agy_long_wait_opted_in(mcp_server)
                )
                if changed:
                    result["changed"].append(str(path))
            except Exception as exc:
                ok = False
                _setup_warn(result, f"Antigravity MCP config: {exc}")
    if not ok:
        result["status"] = "failed"
        return result
    try:
        _write_setup_cache(
            cache_path,
            _setup_cache_key(root),
            {
                "version": __version__,
                "python": command,
                "files": _setup_tracked_files(root, opted_out),
            },
        )
    except OSError as exc:
        result["status"] = "failed"
        _setup_warn(result, f"{cache_path}: {exc}")
        return result
    result["status"] = "setup"
    return result
