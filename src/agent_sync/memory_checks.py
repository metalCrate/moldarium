"""Diagnostics for an explicitly requested knowledge revision.

All four are on by default on the bound Moldarium server. Set
``MOLDARIUM_MEMORY_FEATURES=off`` or a comma-separated subset to narrow them.
"""
import json
import os
import re
import sqlite3
import subprocess

from . import knowledge, scanner
from .errors import ValidationError
from .models import validate_knowledge_id, _normalize_changed_path

FEATURES = ("freshness", "structured", "ancestry", "dependencies")
PREFIX = "moldarium:observation:v1:"
LIMIT = 16
TEXT = {"preconditions", "command", "expected", "observed", "retry_when"}
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def features(value=None):
    if value is None:
        value = os.environ.get("MOLDARIUM_MEMORY_FEATURES", "").strip() or "all"
    if value == "all":
        return frozenset(FEATURES)
    if value in ("", "off"):
        return frozenset()
    selected = frozenset(value.split(","))
    if not selected <= set(FEATURES):
        raise ValidationError("MOLDARIUM_MEMORY_FEATURES",
                              "use all, off or a subset of " + ", ".join(FEATURES))
    return selected


def encode(data, files):
    """Use one ordinary evidence string so revision, import and export stay atomic."""
    if not isinstance(data, dict) or not data or data.keys() - TEXT - {"commit", "records", "inputs"}:
        raise ValidationError("observation", "expected a nonempty object with supported fields")
    for key in TEXT & data.keys():
        if not isinstance(data[key], str) or not data[key].strip() or len(data[key]) > 1024:
            raise ValidationError(key, "expected 1–1024 characters")
    commit = data.get("commit", "")
    if "commit" in data and (not isinstance(commit, str) or not COMMIT.fullmatch(commit)):
        raise ValidationError("commit", "expected a full lowercase Git object ID")
    records = data.get("records", {})
    if not isinstance(records, dict) or len(records) > LIMIT:
        raise ValidationError("records", "expected up to 16 record IDs mapped to revisions")
    for key, revision in records.items():
        validate_knowledge_id(key)
        if type(revision) is not int or not 1 <= revision < 2**63:
            raise ValidationError("records", "expected positive revision numbers")
    inputs = data.get("inputs", [])
    if not isinstance(inputs, list) or len(inputs) > LIMIT or any(
        not isinstance(p, str) or p not in files[:LIMIT] for p in inputs
    ):
        raise ValidationError("inputs", "use up to 16 paths among the first 16 cited files")
    if len(set(inputs)) != len(inputs):
        raise ValidationError("inputs", "duplicate path")
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if len(payload) > 8192:
        raise ValidationError("observation", "maximum 8192 characters")
    return PREFIX + payload


def prepare(record):
    if "observation" not in record:
        return record
    record = dict(record)
    evidence = record.get("evidence", [])
    files = record.get("files", [])
    if not isinstance(evidence, list) or not isinstance(files, list):
        raise ValidationError("record", "evidence and files must be arrays")
    data = record.pop("observation")
    if not all(isinstance(p, str) for p in files):
        raise ValidationError("files", "expected strings")
    normalized = list(dict.fromkeys(_normalize_changed_path(p, "files") for p in files))
    plain = [s for s in evidence if not isinstance(s, str) or not s.startswith(PREFIX)]
    record["evidence"] = plain + [encode(data, normalized)]
    return record


def decode(record):
    tagged = [s[len(PREFIX):] for s in record.evidence if s.startswith(PREFIX)]
    if not tagged:
        return {}, "absent"
    if len(tagged) == 1 and len(tagged[0]) <= 8192:
        try:
            data = json.loads(tagged[0])
            encode(data, record.files)
            return data, "present"
        except (ValueError, RecursionError, ValidationError):
            pass
    return {}, "invalid"


def file_check(root, path, digest, config):
    if digest is None:
        return "unanchored"
    metadata = digest.startswith("stat:")
    if not metadata and not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        return "unsupported"
    try:
        if not (root / path).resolve().is_relative_to(root.resolve()):
            return "unavailable"
        state = scanner.file_state(root, path, config)
        if state is not None and state.digest.startswith("stat:"):
            # Never turn a bounded sample into a whole-file readability claim.
            with (root / path).open("rb", buffering=0) as handle:
                for offset in (0, state.size // 2, state.size - 1):
                    handle.seek(offset)
                    if not handle.read(1):
                        return "unavailable"
            return "partial_read"
    except (FileNotFoundError, NotADirectoryError):
        return "missing_or_nonregular"
    except (OSError, RuntimeError):
        return "unavailable"
    if state is None:
        return "missing_or_nonregular"
    if metadata or not state.digest.startswith("sha256:"):
        return "metadata_only"
    return "unchanged" if state.digest == digest else "changed"


def check_files(sync, record):
    try:
        anchors = dict(sync._conn.execute(
            "SELECT path,digest FROM knowledge_anchors WHERE knowledge_id=? AND revision=?",
            (record.id, record.revision)))
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        anchors = {}
    config = knowledge._anchor_scan_config(sync.root)
    return {path: file_check(sync.root, path, anchors.get(path), config)
            for path in record.files[:LIMIT]}


def ancestry(root, commit):
    """Use the bound worktree. Never fetch missing objects or interpret ref names."""
    if not commit or not COMMIT.fullmatch(commit):
        return "unknown"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, env=env, timeout=3,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)

    try:
        # Let Git locate the containing worktree, including nested projects.
        info = git("rev-parse", "--is-inside-work-tree", "--is-shallow-repository",
                   "--show-object-format")
        expected = b"sha1" if len(commit) == 40 else b"sha256"
        if info.returncode or info.stdout.splitlines() != [b"true", b"false", expected]:
            return "unknown"
        if git("cat-file", "-t", commit).stdout.strip() != b"commit":
            return "unknown"
        code = git("merge-base", "--is-ancestor", commit, "HEAD").returncode
        return {0: "ancestor", 1: "not_ancestor"}.get(code, "unknown")
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def dependencies(sync, data, checks):
    # A single query gives all direct revision edges the same snapshot.
    refs = data.get("records", {})
    latest = {}
    if refs:
        placeholders = ",".join("?" for _ in refs)
        latest = dict(sync._conn.execute(
            "SELECT knowledge_id,MAX(revision) FROM knowledge_revisions "
            f"WHERE knowledge_id IN ({placeholders}) GROUP BY knowledge_id", tuple(refs)))
    return {
        "records": [
            {"id": key, "expected": rev, "current": latest.get(key),
             "state": "missing" if key not in latest else
                      "unchanged" if rev == latest[key] else "revision_changed"}
            for key, rev in refs.items()
        ],
        "inputs": {path: checks[path] for path in data.get("inputs", [])},
    }


def inspect_record(sync, record, enabled):
    result = {}
    data, status = decode(record) if enabled - {"freshness"} else ({}, "absent")
    if "structured" in enabled:
        result["observation"] = data
    if enabled - {"freshness"}:
        result["observation_status"] = status
    checks = {}
    if "freshness" in enabled or ("dependencies" in enabled and data.get("inputs")):
        checks = check_files(sync, record)
    if "freshness" in enabled:
        result["freshness"] = {"files": checks, "omitted": max(0, len(record.files) - LIMIT)}
    if "ancestry" in enabled:
        result["ancestry"] = ancestry(sync.root, data.get("commit"))
    if "dependencies" in enabled:
        result["dependencies"] = dependencies(sync, data, checks)
    return result
