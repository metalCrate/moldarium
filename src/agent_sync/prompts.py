"""Answer a delegated Claude agent's permission prompts and questions from
the web hub (TASK-044, Architecture D32).

Two sides, joined only by small files under the project's
``.agent-sync/runtime/prompts/`` (stdlib only, no network, no database):

- the **hook side** (``hook_decision``, called by the PermissionRequest hook
  of a delegated session) writes ``<id>.req.json``, polls for
  ``<id>.ans.json`` and prints a decision, or nothing (so Claude Code shows
  its normal console dialog);
- the **hub side** (``list_pending`` / ``answer``) reads the requests of the
  projects the hub serves and writes the answers. Nothing here edits the
  project database.

The hook only waits while a hub is alive (a heartbeat file in the user's
``~/.agent-sync`` that the hub refreshes every couple of seconds) and only
for sessions AgentSync delegated (AGENT_SYNC_DELEGATION is set). Everything
fails open: an error, a timeout, a dead hub or a "console" answer prints
nothing and the console prompt appears as before (D20).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

HEARTBEAT_NAME = "hub-alive"
HEARTBEAT_EVERY = 2.0
HEARTBEAT_FRESH = 8.0  # a heartbeat older than this means no hub is serving
REQUEST_FRESH = 6.0  # the hook touches its request every poll; older = dead
WAIT_ENV = "AGENT_SYNC_PROMPT_WAIT"
DEFAULT_WAIT = 120.0
MAX_WAIT = 540.0  # below the 600 s hook timeout the installer sets
POLL = 0.4
TEXT_LIMIT = 8000  # chars of one shown field
INPUT_LIMIT = 20000  # chars of the shown tool input
ID_RE = re.compile(r"^[0-9a-f]{16}$")
QUESTION_TOOL = "AskUserQuestion"
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def heartbeat_path() -> Path:
    return _home() / ".agent-sync" / HEARTBEAT_NAME


def prompts_dir(root: Path) -> Path:
    return Path(root) / ".agent-sync" / "runtime" / "prompts"


def _clean(value: object, limit: int = TEXT_LIMIT) -> str:
    text = value if isinstance(value, str) else str(value)
    text = _CONTROL_RE.sub("", text)
    return text if len(text) <= limit else text[:limit] + "\n[truncated]"


def _atomic_write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".p-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(document, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Hub liveness
# ---------------------------------------------------------------------------


def hub_alive(now: float | None = None) -> bool:
    try:
        age = (now if now is not None else time.time()) - heartbeat_path().stat().st_mtime
    except OSError:
        return False
    return age <= HEARTBEAT_FRESH


class Heartbeat:
    """Keeps the heartbeat file fresh while a hub serves. Best-effort: if the
    file cannot be written the hub still works, it just cannot take over
    prompts (the hook sees no hub and the console prompt appears)."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._beat()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            heartbeat_path().unlink()
        except OSError:
            pass

    def _beat(self) -> None:
        try:
            _atomic_write(heartbeat_path(), {"pid": os.getpid(), "at": time.time()})
        except OSError:
            pass

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_EVERY):
            self._beat()


# ---------------------------------------------------------------------------
# Hook side
# ---------------------------------------------------------------------------


def _wait_seconds() -> float:
    try:
        value = float(os.environ.get(WAIT_ENV, DEFAULT_WAIT))
    except ValueError:
        return DEFAULT_WAIT
    return max(0.0, min(value, MAX_WAIT))


def _questions(tool_input: object) -> list[dict]:
    """The AskUserQuestion questions, reduced to what the page shows."""
    out: list[dict] = []
    raw = tool_input.get("questions") if isinstance(tool_input, dict) else None
    for item in (raw if isinstance(raw, list) else [])[:4]:
        if not isinstance(item, dict) or not isinstance(item.get("question"), str):
            continue
        options = []
        for opt in (item.get("options") if isinstance(item.get("options"), list) else [])[:8]:
            if isinstance(opt, dict) and isinstance(opt.get("label"), str):
                options.append({
                    "label": _clean(opt["label"], 200),
                    "description": _clean(opt.get("description") or "", 1000),
                })
        out.append({
            "question": _clean(item["question"]),
            "header": _clean(item.get("header") or "", 40),
            "multi_select": bool(item.get("multiSelect")),
            "options": options,
        })
    return out


def build_request(data: dict, delegation: str) -> dict:
    tool = data.get("tool_name") if isinstance(data.get("tool_name"), str) else "?"
    tool_input = data.get("tool_input")
    try:
        shown = json.dumps(tool_input, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        shown = str(tool_input)
    request = {
        "id": secrets.token_hex(8),
        "kind": "question" if tool == QUESTION_TOOL else "permission",
        "delegation": delegation,
        "task": _clean(os.environ.get("AGENT_SYNC_TASK") or "", 300),
        "route": _clean(os.environ.get("AGENT_SYNC_ROUTE") or "", 100),
        "session": _clean(data.get("session_id") or "", 100),
        "tool": _clean(tool, 100),
        "input": _clean(shown, INPUT_LIMIT),
        "created": time.time(),
        "pid": os.getpid(),
    }
    if request["kind"] == "question":
        request["questions"] = _questions(tool_input)
        if not request["questions"]:
            request["kind"] = "permission"  # malformed: plain allow/deny
    return request


def _decision(behavior: str, **fields) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": behavior, **fields},
        }
    }


def decision_from_answer(request: dict, data: dict, answer: dict) -> dict | None:
    """The hook output for a validated answer; None leaves it to the console."""
    behavior = answer.get("behavior")
    if behavior == "deny":
        message = _clean(answer.get("message") or "Denied from the AgentSync hub.", 500)
        return _decision("deny", message=message)
    if behavior != "allow":
        return None  # "console" (or anything else): fall through
    if request["kind"] == "question":
        answers = answer.get("answers")
        original = data.get("tool_input")
        if not isinstance(answers, dict) or not isinstance(original, dict):
            return None
        return _decision("allow", updatedInput={
            "questions": original.get("questions", []),
            "answers": answers,
        })
    return _decision("allow")


def hook_decision(data: dict, root: Path) -> dict | None:
    """Called by the PermissionRequest hook. Returns the hook output or None."""
    delegation = os.environ.get("AGENT_SYNC_DELEGATION")
    if not delegation or not hub_alive():
        return None
    wait = _wait_seconds()
    if wait <= 0:
        return None
    request = build_request(data, delegation)
    directory = prompts_dir(root)
    req_path = directory / f"{request['id']}.req.json"
    ans_path = directory / f"{request['id']}.ans.json"
    try:
        _atomic_write(req_path, request)
    except OSError:
        return None
    deadline = time.monotonic() + wait
    try:
        while time.monotonic() < deadline:
            answer = _read_json(ans_path)
            if answer is not None:
                return decision_from_answer(request, data, answer)
            if not hub_alive():
                return None
            try:
                os.utime(req_path)  # proves this hook is still waiting
            except OSError:
                return None
            time.sleep(POLL)
        return None
    finally:
        for path in (req_path, ans_path):
            try:
                path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Hub side
# ---------------------------------------------------------------------------


def list_pending(roots: list[Path]) -> list[dict]:
    """Pending requests of the given project roots, oldest first. A request
    whose hook stopped touching it (the console answered, the hook timed out
    or the agent ended) is skipped, so the page never offers a dead prompt."""
    now = time.time()
    items: list[dict] = []
    for root in roots:
        directory = prompts_dir(root)
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            if not name.endswith(".req.json") or not ID_RE.match(name[:-9]):
                continue
            path = directory / name
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            doc = _read_json(path)
            if doc is None or age > REQUEST_FRESH or doc.get("id") != name[:-9]:
                continue
            if (directory / f"{doc['id']}.ans.json").exists():
                continue
            doc = {k: v for k, v in doc.items() if k != "pid"}
            doc["project_root"] = str(root)
            items.append(doc)
    items.sort(key=lambda d: d.get("created", 0))
    return items


class AnswerError(ValueError):
    pass


def _validate_answers(request: dict, answers: object) -> dict:
    if not isinstance(answers, dict):
        raise AnswerError("answers must be an object")
    expected = {q["question"]: q for q in request.get("questions", [])}
    out: dict = {}
    for question, value in answers.items():
        spec = expected.get(question)
        if spec is None:
            raise AnswerError("answer for an unknown question")
        values = value if isinstance(value, list) else [value]
        if not values or not all(isinstance(v, str) and v for v in values):
            raise AnswerError("each answer must be text")
        if len(values) > 1 and not spec["multi_select"]:
            raise AnswerError("only one choice allowed for this question")
        out[question] = (
            [_clean(v, 1000) for v in values]
            if spec["multi_select"] else _clean(values[0], 1000)
        )
    if set(out) != set(expected):
        raise AnswerError("every question needs an answer")
    return out


def answer(roots: list[Path], request_id: str, body: dict) -> bool:
    """Record an answer for a pending request of one of *roots*. Returns False
    if no such request is pending. Raises AnswerError for a bad body."""
    if not isinstance(request_id, str) or not ID_RE.match(request_id):
        raise AnswerError("malformed request id")
    behavior = body.get("behavior")
    if behavior not in ("allow", "deny", "console"):
        raise AnswerError("behavior must be allow, deny or console")
    for pending in list_pending(roots):
        if pending["id"] != request_id:
            continue
        doc: dict = {"behavior": behavior, "at": time.time()}
        if behavior == "deny":
            message = body.get("message")
            if isinstance(message, str) and message.strip():
                doc["message"] = _clean(message, 500)
        if behavior == "allow" and pending["kind"] == "question":
            doc["answers"] = _validate_answers(pending, body.get("answers"))
        path = prompts_dir(Path(pending["project_root"])) / f"{request_id}.ans.json"
        _atomic_write(path, doc)
        return True
    return False
