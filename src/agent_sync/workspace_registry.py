"""The machine-local registry for Moldarium's cross-workspace search."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import locks
from .errors import AgentSyncError, ValidationError


AUTO_REGISTER_ENV = "MOLDARIUM_AUTO_REGISTER"


@dataclass(frozen=True)
class Workspace:
    name: str
    path: Path
    workspace_type: str


def local_path(value: str) -> Path:
    """Validate path syntax before any filesystem access."""
    if (
        not value.strip()
        or any(ord(char) < 32 for char in value)
        or value.replace("\\", "/").startswith("//")
        or not Path(value).is_absolute()
    ):
        raise ValidationError("workspace path", "must be an absolute local path")
    return Path(value)


def registry_path() -> Path:
    return local_path(str(Path.home())) / ".moldarium" / "workspaces.json"


def _read_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise ValidationError(str(path), f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValidationError(str(path), "must be a JSON object")
    return data


def load_workspaces() -> list[Workspace]:
    path = registry_path()
    try:
        data = _read_object(path)
    except FileNotFoundError:
        return []
    if set(data) != {"workspaces"}:
        raise ValidationError(str(path), "expected an object with a workspaces list")
    if not isinstance(data["workspaces"], list):
        raise ValidationError(str(path), "workspaces must be a list")
    workspaces = []
    for entry in data["workspaces"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"name", "path", "type"}
            or any(not isinstance(value, str) or not value.strip() for value in entry.values())
            or entry["type"] not in ("project", "research")
        ):
            raise ValidationError(
                str(path), "each entry needs a name, path and type (project or research)",
            )
        workspaces.append(Workspace(entry["name"].strip(), local_path(entry["path"]), entry["type"]))
    return workspaces


def _settings(config: dict) -> dict:
    settings = config.get("moldarium", {})
    if not isinstance(settings, dict):
        raise ValidationError("moldarium", "must be an object")
    if type(settings.get("auto_register", True)) is not bool:
        raise ValidationError("moldarium.auto_register", "must be a boolean")
    if "workspace_type" in settings and settings["workspace_type"] not in ("project", "research"):
        raise ValidationError("moldarium.workspace_type", "must be project or research")
    return settings


def _config_path(root: Path) -> Path:
    return root / ".agent-sync" / "config.json"


def auto_registration_enabled(root: Path) -> bool:
    try:
        config = _read_object(_config_path(root))
    except FileNotFoundError:
        return True
    return _settings(config).get("auto_register", True)


def _write_object(path: Path, data: dict) -> None:
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".workspace-", suffix=".tmp")
    pending = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


@contextmanager
def _registry_lock():
    directory = registry_path().parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "workspaces.lock").open("a+b") as lock:
        deadline = time.monotonic() + 1
        while not locks.try_lock(lock):
            if time.monotonic() >= deadline:
                raise AgentSyncError("Moldarium's workspace registry is busy")
            time.sleep(0.025)
        yield


def _update_root(root: Path, settings: dict, workspaces: list[Workspace]) -> None:
    match = next((workspace for workspace in workspaces if workspace.path == root), None)
    enabled = settings.get("auto_register", True)
    if enabled == (match is not None):
        return
    if enabled:
        kind = settings.get("workspace_type", "research" if root.name.casefold() == "research" else "project")
        workspaces.append(Workspace(root.name, root, kind))
    else:
        workspaces = [workspace for workspace in workspaces if workspace.path != root]
    _write_object(registry_path(), {"workspaces": [
        {"name": workspace.name, "path": str(workspace.path), "type": workspace.workspace_type}
        for workspace in workspaces
    ]})


def announce(root: Path) -> None:
    """Best-effort registration on normal Moldarium startup."""
    if os.environ.get(AUTO_REGISTER_ENV) == "off" or os.environ.get("AGENT_SYNC_DB"):
        return
    try:
        root = local_path(str(root)).resolve()
        local_path(str(root))
        settings = _settings(_read_object(_config_path(root)))
        registered = any(workspace.path == root for workspace in load_workspaces())
        if settings.get("auto_register", True) == registered:
            return
        with _registry_lock():
            settings = _settings(_read_object(_config_path(root)))
            _update_root(root, settings, load_workspaces())
    except (AgentSyncError, OSError, RuntimeError) as exc:
        print(f"Moldarium workspace registration: {exc}", file=sys.stderr)


def registration_status(root: Path, enabled: bool | None = None) -> dict:
    """Read or explicitly update this workspace's registration policy."""
    root = local_path(str(root)).resolve()
    local_path(str(root))
    path = _config_path(root)
    if enabled is not None:
        with _registry_lock():
            config = _read_object(path)
            settings = _settings(config)
            if settings.get("auto_register") is not enabled:
                config["moldarium"] = {**settings, "auto_register": enabled}
                _write_object(path, config)
            _update_root(root, config["moldarium"], load_workspaces())
    auto_register = auto_registration_enabled(root)
    return {
        "workspace": str(root),
        "auto_register": auto_register,
        "is_registered": auto_register and any(item.path == root for item in load_workspaces()),
    }


def register_workspace(
    root: Path,
    *,
    name: str | None = None,
    workspace_type: str | None = None,
) -> dict:
    """Explicitly register an initialized workspace in the machine registry."""
    root = local_path(str(root)).resolve()
    local_path(str(root))
    if workspace_type is not None and workspace_type not in ("project", "research"):
        raise ValidationError("workspace_type", "must be project or research")
    if name is not None and not name.strip():
        raise ValidationError("name", "must be non-blank")
    path = _config_path(root)
    with _registry_lock():
        config = _read_object(path)
        settings = _settings(config)
        updated_settings = {**settings, "auto_register": True}
        if workspace_type is not None:
            updated_settings["workspace_type"] = workspace_type
        if updated_settings != settings:
            config["moldarium"] = updated_settings
            _write_object(path, config)
        kind = updated_settings.get(
            "workspace_type",
            "research" if root.name.casefold() == "research" else "project",
        )
        chosen_name = name.strip() if name is not None else root.name
        workspaces = [w for w in load_workspaces() if w.path != root]
        workspaces.append(Workspace(chosen_name, root, kind))
        _write_object(registry_path(), {"workspaces": [
            {"name": w.name, "path": str(w.path), "type": w.workspace_type}
            for w in workspaces
        ]})
    return {
        "workspace": str(root),
        "name": chosen_name,
        "type": kind,
        "auto_register": True,
        "is_registered": True,
    }
