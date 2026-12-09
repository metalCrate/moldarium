"""Main sessions: choose a model and settings, and resume the last one (D27).

For each project, ``~/.agent-sync/sessions`` remembers the latest main sessions
and their settings. This is kept out of the project so that a repository cannot
choose the model or permission mode.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path

from . import delegate
from .errors import DelegationError

MAIN_ENV = "AGENT_SYNC_MAIN"
# Deliberately without bypassPermissions and dontAsk.
PERMISSION_MODES = ("manual", "acceptEdits", "plan", "auto")
EFFORTS = delegate.EFFORTS
_KEEP = 10
_ID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _store(project: Path) -> Path:
    name = hashlib.sha256(delegate._norm(project).encode("utf-8")).hexdigest()[:16]
    return delegate._home() / ".agent-sync" / "sessions" / f"{name}.json"


def _valid(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("id"), str)
        and _ID_RE.fullmatch(entry["id"]) is not None
        and isinstance(entry.get("model"), str)
        and entry.get("permission_mode") in (None, *PERMISSION_MODES)
        and entry.get("effort") in (None, *EFFORTS)
    )


def load(project: Path) -> list[dict]:
    """Remembered sessions, newest first. A damaged file counts as empty."""
    try:
        data = json.loads(_store(project).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    return [e for e in data if _valid(e)] if isinstance(data, list) else []


def remember(project: Path, entry: dict) -> None:
    if not _valid(entry):
        return
    others = [e for e in load(project) if e["id"] != entry["id"]]
    path = _store(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps([entry, *others][:_KEEP], indent=2)
    delegate._atomic_write_text(path, text + "\n")


def on_session_start(data: dict) -> None:
    """Hook: follow /clear and /resume, which switch to another session ID.
    ``startup`` is ignored: it is our own, or a claude started by a tool."""
    if data.get("source") not in ("clear", "resume"):
        return
    main = json.loads(os.environ[MAIN_ENV])
    remember(Path(main.pop("project")), {**main, "id": data.get("session_id")})


def _has_conversation(provider: dict, session_id: str) -> bool:
    """Claude refuses to resume a session in which nothing was said."""
    profile = Path(provider.get("profile", "~/.claude")).expanduser()
    for path in (profile / "projects").glob(f"*/{session_id}.jsonl"):
        try:
            with open(path, "rb") as f:
                if any(b'"type":"assistant"' in line for line in f):
                    return True
        except OSError:
            continue
    return False


def _actual_model(config: dict, model: str) -> str:
    """The real model behind a stored or requested selector.

    Older builds saved a route ID (for example ``flash-t1``) as the session
    model. Resuming such a record must launch the route's actual model, not
    pass the route ID to Claude as a model name.
    """
    route = config["routes"].get(model)
    return route["model"] if route is not None else model


def _resolve_model(
    config: dict, selector: str, effort: str | None
) -> tuple[str, str | None]:
    """Resolve ``--model`` the way ``delegate`` does (TASK-051).

    A route ID becomes its provider's actual model and, when no explicit
    ``--effort`` is given, the route's default effort. An unavailable or
    unimplemented (non-Claude runner) route is rejected cleanly. A raw,
    unambiguous model name is kept as is, so existing invocations and saved
    session records keep working.
    """
    if selector not in config["routes"]:
        delegate._provider_of(config, selector)  # unknown model: clear error
        return selector, effort
    route_id, route = delegate._resolve_route(config, selector)
    delegate._require_route_available(config, route_id, route)
    return route["model"], effort if effort is not None else route["effort"]


def find_last(config: dict, sessions: list[dict], model: str | None) -> dict | None:
    """The newest session that can be resumed; with *model*, on its provider,
    because each provider's conversations are in its own profile."""
    owner = config["model_provider"]
    for entry in sessions:
        name = owner.get(_actual_model(config, entry["model"]))
        if name is None or (model and owner[model] != name):
            continue
        if _has_conversation(config["providers"][name], entry["id"]):
            return entry
    return None


def _describe(entry: dict) -> str:
    text = entry["model"]
    if entry.get("permission_mode"):
        text += f", {entry['permission_mode']} permissions"
    if entry.get("effort"):
        text += f", {entry['effort']} effort"
    return text


def _choose(title: str, options: list[tuple[str, str]], default: str) -> str:
    """*options* are (key to type, label); Enter picks *default*."""
    print(f"\n{title}")
    for key, label in options:
        print(f"  {key}  {label}")
    keys = {key for key, _ in options}
    while True:
        answer = input(f"Choose [{default}]: ").strip().lower() or default
        if answer in keys:
            return answer
        print("Type one of: " + ", ".join(key for key, _ in options))


def _choose_setting(title: str, values: tuple, current: str | None) -> str | None:
    options = [("0", "Claude Code default")]
    options += [(str(i), value) for i, value in enumerate(values, 1)]
    default = str(values.index(current) + 1) if current else "0"
    number = int(_choose(title, options, default))
    return values[number - 1] if number else None


def _choose_model(config: dict, current: str, last: dict | None) -> str | None:
    """None means: resume *last*."""
    models = list(config["model_provider"])
    options = []
    for i, model in enumerate(models, 1):
        provider = config["providers"][config["model_provider"][model]]
        missing = not provider.get("native") and not delegate.find_key(provider["key_env"])
        note = f" [{provider['key_env']} is not set]" if missing else ""
        options.append((str(i), f"{model}: {provider['models'][model]}{note}"))
    if last:
        options.append(("r", f"resume the last session ({_describe(last)})"))
    answer = _choose("Main model", options, str(models.index(current) + 1))
    return None if answer == "r" else models[int(answer) - 1]


def _has_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def start(
    model: str | None = None, project_arg: str | None = None, resume: bool = False,
    permission_mode: str | None = None, effort: str | None = None,
) -> int:
    """Run a main session in this terminal. Unlike a delegated session it has
    no task, and may delegate. Without *model* and *resume*, ask."""
    delegate._refuse_nested()
    config = delegate.load_providers()
    if model:
        model, effort = _resolve_model(config, model, effort)
    project = delegate.resolve_project(project_arg)
    claude = delegate.find_claude(project, Path.cwd())
    if not _has_terminal():
        raise DelegationError("start needs a terminal; run it there yourself")

    sessions = load(project)
    last = find_last(config, sessions, model) if resume or not model else None
    if resume and not last:
        raise DelegationError("there is no earlier main session to resume here")
    if not resume and not model:
        previous = sessions[0] if sessions else {}
        current = previous.get("model")
        if current not in config["model_provider"]:
            current = config["default_model"]
        try:
            model = _choose_model(config, current, last)
            resume = model is None
            if not resume:
                permission_mode = permission_mode or _choose_setting(
                    "Permissions", PERMISSION_MODES, previous.get("permission_mode")
                )
                effort = effort or _choose_setting(
                    "Effort", EFFORTS, previous.get("effort")
                )
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1

    entry = {
        "id": str(uuid.uuid4()), "model": model,
        "permission_mode": permission_mode, "effort": effort,
    }
    if resume:
        # Options given on the command line win over the remembered ones.
        entry = {**last, **{k: v for k, v in entry.items() if v and k != "id"}}
        # A record saved by an older build may name a route; resume its model.
        entry["model"] = _actual_model(config, entry["model"])
        print(f"Resuming: {_describe(entry)}", flush=True)
    model = entry["model"]
    name, provider = delegate._provider_of(config, model)
    delegate.validate_model_effort(model, entry.get("effort"), "effort")
    key = delegate._require_key(provider)
    args = [str(claude), "--model", model]
    args += ["--resume" if resume else "--session-id", entry["id"]]
    if entry.get("permission_mode"):
        args += ["--permission-mode", entry["permission_mode"]]
    if entry.get("effort"):
        args += ["--effort", entry["effort"]]
    args += delegate.web_search_args(provider)
    env = delegate.build_claude_env(provider, model, key, delegated=False)
    settings = {k: v for k, v in entry.items() if k != "id"}
    env[MAIN_ENV] = json.dumps({**settings, "project": str(project)})
    with delegate._session_slot(config, name):
        delegate._print_trust(project, provider)
        try:
            remember(project, entry)
        except OSError as exc:
            print(f"This session cannot be resumed later: {exc}", flush=True)
        return delegate._run_claude(args, claude, project, env)
