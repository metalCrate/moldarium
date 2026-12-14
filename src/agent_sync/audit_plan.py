"""Prepare bounded, immutable scoped audit payloads from a local Git commit."""

from collections import OrderedDict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import threading

from . import review_runner

_CHECKS = {"consistency", "bugs_and_edge_cases", "alignment"}
_EXCLUDED_DIRS = {"node_modules", "vendor", "dist", "build", ".venv", ".agent-sync"}
_MAX_BYTES = 160_000
_MAX_FILES = 80
_MAX_REPOSITORY_FILES = 1200
_MAX_PASSES = 128
_PLANS = OrderedDict()
_LOCK = threading.Lock()


def _selector(value):
    path = PurePosixPath(value)
    if path.is_absolute() or "\\" in value or ":" in value or ".." in path.parts:
        raise ValueError("Provide Git paths relative to the project")
    if path.as_posix() == ".":
        raise ValueError("Select files or directories for a scoped audit")
    return path.as_posix()


def _excluded(path):
    parts = PurePosixPath(path).parts
    name = parts[-1].lower()
    return (any(part.lower() in _EXCLUDED_DIRS for part in parts[:-1])
            or name.startswith(".env") or name in {"auth.json", "credentials.json", "secrets.json"}
            or name.endswith((".key", ".pem", ".pfx", ".p12")))


def prepare(project, revision, paths, references, checks, thinking, *, whole_repository=False):
    root = Path(project).resolve()
    if not isinstance(revision, str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", revision):
        raise ValueError("Provide a full Git commit SHA")
    revision = revision.lower()
    if review_runner._git(root, "cat-file", "-t", revision).strip() != b"commit":
        raise ValueError("Revision is not a Git commit")
    if whole_repository and paths:
        raise ValueError("Choose whole_repository or explicit paths")
    if (not whole_repository and not paths) or len(paths) + len(references) > _MAX_FILES:
        raise ValueError("Select at least one path and at most 80 paths and references")
    if not checks or any(check not in _CHECKS for check in checks):
        raise ValueError("Select consistency, bugs_and_edge_cases, or alignment")
    if "alignment" in checks and not references:
        raise ValueError("Alignment requires at least one reference file")
    tree = {}
    for entry in review_runner._git(root, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if not entry:
            continue
        attributes, path = entry.split(b"\t", 1)
        mode, _, object_id = attributes.decode("ascii").split()
        tree[path.decode("utf-8", errors="surrogateescape")] = (mode, object_id)

    source = set(tree) if whole_repository else set()
    for value in paths:
        selector = _selector(value)
        matches = {path for path in tree if path == selector or path.startswith(selector + "/")}
        if not matches:
            raise ValueError(f"No tracked files match {selector}")
        source.update(matches)
    ref_paths = {_selector(value) for value in references}
    if not ref_paths.issubset(tree):
        raise ValueError("References must be files tracked at the reviewed commit")
    limit = _MAX_REPOSITORY_FILES if whole_repository else _MAX_FILES
    if len(source | ref_paths) > limit:
        raise ValueError(f"Scope exceeds {limit} files. Split it into smaller audits.")

    files, excluded, contents = [], [], []
    budget = 0
    for path in sorted(source | ref_paths):
        mode, object_id = tree[path]
        role = "reference" if path in ref_paths else "source"
        if mode not in {"100644", "100755"} or _excluded(path):
            excluded.append({"path": path, "reason": "special file, generated path, or likely credential"})
            continue
        size = int(review_runner._git(root, "cat-file", "-s", object_id))
        if size > _MAX_BYTES and whole_repository:
            excluded.append({"path": path, "reason": "file exceeds the per-pass input limit"})
            continue
        if not whole_repository and budget + size > _MAX_BYTES:
            raise ValueError("Scope exceeds 160 KB of text. Split it into smaller audits.")
        raw = review_runner._git(root, "cat-file", "blob", object_id)
        try:
            if b"\0" in raw:
                raise UnicodeError("binary file")
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            excluded.append({"path": path, "reason": "binary or non-UTF-8 file"})
            continue
        budget += size
        if whole_repository and budget > _MAX_BYTES * _MAX_PASSES:
            raise ValueError("Repository exceeds the run input budget. Audit selected directories.")
        files.append({"path": path, "role": role, "sha256": hashlib.sha256(raw).hexdigest(),
                      "bytes": size})
        contents.append({"path": path, "role": role, "text": text})
    if not any(item["path"] in source for item in files) or any(
        item["path"] in ref_paths for item in excluded
    ):
        raise ValueError("No readable source files or a required reference was excluded")
    if whole_repository:
        passes, excluded = _repository_passes(revision, checks, contents, excluded)
        skipped = {item["path"] for item in excluded}
        files = [item for item in files if item["path"] not in skipped]
        payload = tuple(item["payload"] for item in passes)
    else:
        payload = json.dumps({"commit": revision, "checks": list(dict.fromkeys(checks)),
                              "files": contents, "excluded": excluded}, ensure_ascii=True)
    manifest = {"commit": revision, "checks": list(dict.fromkeys(checks)), "files": files,
                "excluded": excluded, "thinking": thinking, "model": review_runner.MODEL,
                "destination": "DeepSeek via OpenRouter",
                "payload_bytes": sum(len(part) for part in payload) if whole_repository else len(payload.encode("utf-8"))}
    if whole_repository:
        manifest["passes"] = [{key: value for key, value in item.items() if key != "payload"} for item in passes]
        manifest["synthesis"] = "One additional pass receives bounded findings from the planned passes and their coverage."
    elif manifest["payload_bytes"] > _MAX_BYTES:
        raise ValueError("Serialized audit evidence exceeds 160 KB. Split the scope.")
    identity = hashlib.sha256(json.dumps([manifest, payload], sort_keys=True).encode()).hexdigest()
    with _LOCK:
        key = (root, identity)
        _PLANS[key] = (manifest, payload)
        _PLANS.move_to_end(key)
        if len(_PLANS) > 16:
            _PLANS.popitem(last=False)
    return {**manifest, "plan_id": identity}


def _repository_passes(revision, checks, contents, excluded):
    refs = [item for item in contents if item["role"] == "reference"]
    sources = [item for item in contents if item["role"] != "reference"]
    passes = []

    def encode(items):
        return json.dumps({"commit": revision, "checks": checks, "files": refs + items},
                          ensure_ascii=True)

    if not sources or len(refs) >= _MAX_FILES or len(encode([])) >= _MAX_BYTES:
        raise ValueError("Repository passes need source files and a smaller reference bundle")
    batch = []

    def save():
        if len(passes) == _MAX_PASSES:
            raise ValueError(f"Repository requires more than {_MAX_PASSES} passes. Audit selected directories.")
        paths = [item["path"] for item in batch]
        payload = encode(batch)
        passes.append({"paths": paths, "references": [item["path"] for item in refs],
                       "payload_bytes": len(payload), "payload": payload})

    for item in sources:
        if len(encode([item])) > _MAX_BYTES:
            excluded.append({"path": item["path"], "reason": "file exceeds pass limit with references"})
            continue
        if batch and (len(batch) + len(refs) == _MAX_FILES or len(encode(batch + [item])) > _MAX_BYTES):
            save()
            batch = []
        batch.append(item)
    if batch:
        save()
    if not passes:
        raise ValueError("No source files fit in a repository pass")
    return passes, excluded


def launch(project, plan_id, *, resume_run_id=None, retry_run_id=None):
    root = Path(project).resolve()
    with _LOCK:
        entry = _PLANS.get((root, plan_id))
    if entry is None:
        raise ValueError("Unknown audit plan. Prepare it again in this MCP server.")
    manifest, evidence = entry
    if manifest["model"] != review_runner.MODEL:
        raise ValueError("Reviewer model changed. Prepare and approve a new plan.")
    return review_runner.start_audit(root, plan_id, manifest, evidence,
                                     resume_run_id=resume_run_id, retry_run_id=retry_run_id)
