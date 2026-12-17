import itertools
import os
import subprocess

import pytest

from agent_sync import memory_checks as mc
from agent_sync.core import AgentSync
from agent_sync.errors import ValidationError
from evals.memory import _call


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.delenv("MOLDARIUM_MCP_READ_ONLY", raising=False)
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "off")
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    with AgentSync.init(tmp_path / "memory checks") as sync:
        sync.register_session("test", session_id="trial")
        (sync.root / "data.txt").write_bytes(b"one")
        yield sync


def draft(key="benchmark", **fields):
    return {"id": key, "category": "experiment", "status": "observed",
            "statement": "Small dataset result", "files": ["data.txt"],
            "evidence": ["trial 1"], **fields}


def put(sync, record, revision=0):
    return sync.put_knowledge(mc.prepare(record), expected_revision=revision, author_kind="user")


def read(sync):
    return _call(sync.root, "knowledge_get", id="benchmark")["result"]["structuredContent"]


def test_independent_arms(store, monkeypatch):
    put(store, draft(observation={"inputs": ["data.txt"], "command": "never execute"}))
    baseline = read(store)
    assert "memory_checks" not in baseline
    revision = store.revision()
    monkeypatch.setenv("MOLDARIUM_MCP_READ_ONLY", "1")
    for bits in itertools.product((False, True), repeat=4):
        selected = set(itertools.compress(mc.FEATURES, bits))
        monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", ",".join(sorted(selected)) or "off")
        result = read(store)
        extra = result.pop("memory_checks", {})
        assert result == baseline
        assert ("observation" in extra) == ("structured" in selected)
        for key in ("freshness", "ancestry", "dependencies"):
            assert (key in extra) == (key in selected)
    assert store.revision() == revision


def test_round_trip(store, monkeypatch, tmp_path):
    record = draft(observation={"command": "python bench.py", "observed": "12 ms",
                                "preconditions": "warm", "expected": "20 ms", "retry_when": "cold"})
    def write(rev):
        return _call(store.root, "knowledge_put", record=record, session_id="trial",
                     expected_revision=rev)["result"]

    assert write(0)["isError"]
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "structured")
    assert not write(0)["isError"]
    assert not write(0)["structuredContent"]["created"]
    record["evidence"] = read(store)["record"]["evidence"]
    record["observation"]["observed"] = "15 ms"
    assert write(0)["isError"]
    assert not write(1)["isError"]
    assert read(store)["memory_checks"]["observation"] == record["observation"]
    assert len(read(store)["record"]["evidence"]) == 2
    put(store, draft("legacy"))
    path = store.export_knowledge()
    with AgentSync.init(tmp_path / "import") as other:
        assert other.import_knowledge(path) == 3
        assert other.export_knowledge().read_bytes() == path.read_bytes()
        assert mc.decode(other.get_knowledge("legacy")) == ({}, "absent")
        assert {mc.decode(r)[0]["observed"] for r in other.knowledge_history("benchmark")} == {
            "12 ms", "15 ms"}


@pytest.mark.parametrize("data", [
    {"records": {"test": True}}, {"inputs": ["../other"]}, {"commit": "--help"},
    {"command": "x"*1025}, {"unexpected": True}, {"records": {"a": 0}},
])
def test_bad_structure(data):
    with pytest.raises(ValidationError):
        mc.prepare(draft(observation=data))


def test_untrusted_evidence(store, monkeypatch):
    put(store, draft(evidence=[mc.PREFIX + "{bad"]))
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "structured,ancestry")
    result = read(store)["memory_checks"]
    assert result["observation_status"] == "invalid" and result["ancestry"] == "unknown"
    with pytest.raises(ValidationError):
        mc.features("off,structured")


def test_file_states(store, monkeypatch):
    put(store, draft(files=["data.txt", "absent"] + [f"x{i}" for i in range(20)]))
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "freshness")
    path = store.root / "data.txt"

    def state():
        report = read(store)["memory_checks"]["freshness"]
        assert report["omitted"] == 6 and report["files"]["absent"] == "unanchored"
        return report["files"]["data.txt"]

    assert state() == "unchanged"
    path.write_bytes(b"two")
    assert state() == "changed"
    path.unlink()
    assert state() == "missing_or_nonregular"
    path.write_bytes(b"one")
    assert state() == "unchanged"
    with monkeypatch.context() as m:
        def locked(*args):
            raise PermissionError("locked")
        m.setattr(mc.scanner, "file_state", locked)
        assert state() == "unavailable"
    config = mc.scanner.ScanConfig(max_hash_bytes=1)
    assert mc.file_check(store.root, "data.txt", "sha256:" + "0"*64, config) == "partial_read"
    assert mc.file_check(store.root, "data.txt", "unsupported", config) == "unsupported"
    old = "stat:3:123"
    assert mc.file_check(store.root, "data.txt", old, config) == "partial_read"
    assert mc.file_check(store.root, "data.txt", old, mc.scanner.ScanConfig()) == "metadata_only"
    path.unlink()
    assert mc.file_check(store.root, "data.txt", old, config) == "missing_or_nonregular"


def test_direct_links(store, monkeypatch):
    put(store, draft(status="accepted", observation={
        "records": {"criterion": 1, "missing": 1}, "inputs": ["data.txt"]}))
    put(store, draft("criterion", observation={"records": {"benchmark": 1}}))
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "dependencies")
    assert read(store)["memory_checks"]["dependencies"]["records"][0]["state"] == "unchanged"
    with AgentSync.open(store.root) as other:
        put(other, draft("criterion", statement="Threshold changed"), 1)
    (store.root / "data.txt").write_bytes(b"two")
    result = read(store)
    assert result["record"]["status"] == "accepted"
    deps = result["memory_checks"]["dependencies"]
    assert deps["inputs"] == {"data.txt": "changed"}
    assert [r["state"] for r in deps["records"]] == ["revision_changed", "missing"]


@pytest.mark.skipif(os.name != "nt", reason="Windows range locks")
def test_locked_then_restored(store, monkeypatch):
    import msvcrt

    put(store, draft())
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "freshness")
    with (store.root / "data.txt").open("r+b") as handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 3)
        try:
            assert read(store)["memory_checks"]["freshness"]["files"]["data.txt"] == "unavailable"
            assert mc.file_check(store.root, "data.txt", "stat:3:123",
                                 mc.scanner.ScanConfig(max_hash_bytes=1)) == "unavailable"
        finally:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 3)
    assert read(store)["memory_checks"]["freshness"]["files"]["data.txt"] == "unchanged"


@pytest.mark.skipif(os.name != "nt", reason="Windows range locks")
@pytest.mark.parametrize("offset", [16384, 32767, 8192])
def test_oversized_range_lock(store, offset):
    import msvcrt

    path = store.root / "data.txt"
    path.write_bytes(b"x" * 32768)
    args = store.root, path.name, "stat:32768:0", mc.scanner.ScanConfig(max_hash_bytes=1024)
    with path.open("r+b", buffering=0) as handle:
        handle.seek(offset)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            assert mc.file_check(*args) == ("partial_read" if offset == 8192 else "unavailable")
        finally:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    assert mc.file_check(*args) == "partial_read"


def test_ancestry(store, monkeypatch, tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c",
            "user.email=test@example.com", "-c", "commit.gpgsign=false", *args],
            cwd=store.root, text=True).strip()

    git("init", "-b", "main")
    git("add", "data.txt")
    git("commit", "-m", "root")
    git("checkout", "-b", "side")
    git("commit", "--allow-empty", "-m", "side")
    side = git("rev-parse", "HEAD")
    put(store, draft(observation={"commit": side}))
    git("checkout", "main")
    git("commit", "--allow-empty", "-m", "parallel")
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "ancestry,freshness")
    assert read(store)["memory_checks"]["ancestry"] == "not_ancestor"
    # A linked checkout has a .git file and a distinct HEAD. Exercise this
    # layout with a private Git directory and the same branch name.
    linked = tmp_path / "different checkout"
    git("clone", "--separate-git-dir", str(tmp_path / "metadata"), str(store.root), str(linked))
    subprocess.check_call(["git", "update-ref", "refs/heads/main", side], cwd=linked)
    assert mc.ancestry(linked, side) == "ancestor"
    assert mc.ancestry(store.root, side) == "not_ancestor"
    git("merge", "--no-edit", "side")
    (store.root / "data.txt").write_bytes(b"dirty")
    checks = read(store)["memory_checks"]
    assert checks["ancestry"] == "ancestor"
    assert checks["freshness"]["files"]["data.txt"] == "changed"
    assert mc.ancestry(store.root, "0"*40) == "unknown"
    shallow = tmp_path / "shallow"
    git("clone", "--depth=1", store.root.as_uri(), str(shallow))
    assert mc.ancestry(shallow, side) == "unknown"


def test_nested_sha256(tmp_path):
    repo = tmp_path / "outer"
    init = subprocess.run(["git", "init", "--object-format=sha256", str(repo)],
                          capture_output=True)
    if init.returncode:
        pytest.skip("Git lacks SHA-256 support")
    subprocess.check_call(["git", "-c", "user.name=Test", "-c", "user.email=t@example.com",
                           "commit", "--no-gpg-sign", "--allow-empty", "-m", "root"], cwd=repo)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    with AgentSync.init(repo / "nested project") as nested:
        assert mc.ancestry(nested.root, commit) == "ancestor"
        assert mc.ancestry(nested.root, commit[:40]) == "unknown"


@pytest.mark.parametrize("value", [None, "", "  ", "all"])
def test_default_enables_all(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("MOLDARIUM_MEMORY_FEATURES", raising=False)
    else:
        monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", value)
    assert mc.features() == frozenset(mc.FEATURES)


def test_off_and_subset(monkeypatch):
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "off")
    assert mc.features() == frozenset()
    monkeypatch.setenv("MOLDARIUM_MEMORY_FEATURES", "freshness")
    assert mc.features() == {"freshness"}


def test_default_server_reports_checks(store, monkeypatch):
    put(store, draft(observation={"inputs": ["data.txt"], "observed": "ok"}))
    monkeypatch.delenv("MOLDARIUM_MEMORY_FEATURES", raising=False)
    extra = read(store)["memory_checks"]
    assert {"observation", "freshness", "ancestry", "dependencies"} <= extra.keys()
