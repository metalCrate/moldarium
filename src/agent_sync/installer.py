"""Install and remove AgentSync's Claude Code hooks (TASK-005).

Merges into ``.claude/settings.local.json`` of the current project, preserving
all other settings and hooks. Writes are atomic; a BOM is tolerated; an
invalid file is left untouched with an error. Repeating install changes
nothing; a changed Python path replaces the old entries. Uninstall removes
only AgentSync's entries and the containers it leaves empty.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .errors import AgentSyncError

HOOK_ARGS = ["-P", "-m", "agent_sync", "hook"]
EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "Stop",
    "SessionEnd",
)
MATCHERS = {
    "PreToolUse": "Bash|PowerShell",
    "PostToolUse": "Write|Edit|NotebookEdit",
}
TIMEOUTS = {"SessionStart": 60, "UserPromptSubmit": 30}
DEFAULT_TIMEOUT = 10


def settings_path(root: Path) -> Path:
    return Path(root) / ".claude" / "settings.local.json"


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
    """Remove AgentSync's entries and the containers they leave empty."""
    cleaned = json.loads(json.dumps(settings))
    hooks = cleaned.get("hooks")
    if not isinstance(hooks, dict):
        return cleaned
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            hook_list = group.get("hooks")
            if isinstance(hook_list, list):
                kept = [h for h in hook_list if not _is_ours(h)]
                if len(kept) != len(hook_list):
                    if not kept:
                        continue  # we emptied the group: drop it
                    group = {**group, "hooks": kept}
            kept_groups.append(group)
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if not hooks:
        del cleaned["hooks"]
    return cleaned


def install(root: Path) -> dict:
    """Merge the hooks into the project's settings.local.json, then run one
    detection so the first session does not pay for the initial scan.
    Returns {"settings", "detection", "detection_error"}."""
    root = Path(root).resolve()
    if not check_importable():
        raise AgentSyncError(
            f"{sys.executable} cannot import agent_sync without PYTHONPATH; "
            "install the package first: pip install agent-sync "
            "(or pip install -e . from the repository)"
        )
    path = settings_path(root)
    settings = _read_settings(path)
    command = os.path.abspath(sys.executable)  # resolving would leave a venv
    merged = _merge(settings, command)
    if merged != settings or not path.exists():
        _atomic_write(path, merged)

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


def uninstall(root: Path) -> Path:
    """Remove only AgentSync's entries; a missing file is a no-op."""
    path = settings_path(Path(root).resolve())
    if not path.exists():
        return path
    settings = _read_settings(path)
    cleaned = _remove_ours(settings)
    if cleaned != settings:
        _atomic_write(path, cleaned)
    return path
