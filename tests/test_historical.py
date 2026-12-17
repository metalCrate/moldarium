"""Check pilot profiles without launching a model or needing historical Git data."""
import json
import os
import subprocess

import pytest

from evals import historical


def fixture_git(op, arg):
    if op == "rev-parse":
        return b"a" * 40
    assert op == "show" and arg.startswith("a" * 40 + ":")
    if arg.endswith("tests/test_moldarium_mcp.py"):
        return (b"def test_knowledge_search_classifies_and_filters_doc_kinds(): pass\n"
                b"def test_research_discovery_search_and_read_with_stale_index(): pass\n")
    assert arg.endswith("src/agent_sync/retrieval.py")
    return b"def search():\n    return 'historical source'\n"


def test_off_omits_server_and_store(tmp_path):
    root = tmp_path / "unused"
    assert historical.profile("scope", "off", root) == {"mcpServers": {}}
    assert not root.exists()
    with pytest.raises(ValueError):
        historical.profile("scope", "off", root, "freshness")


@pytest.mark.parametrize("mode", ["on", "conflict"])
@pytest.mark.parametrize("features", ["off", "structured,dependencies,freshness,ancestry"])
def test_profile_stdio(mode, features, tmp_path, monkeypatch):
    monkeypatch.setattr(historical, "git", fixture_git)
    override = tmp_path / "unrelated.db"
    monkeypatch.setenv("AGENT_SYNC_DB", str(override))
    root = tmp_path / "memory store"
    server = historical.profile("scope", mode, root, features)["mcpServers"]["moldarium"]
    with pytest.raises(FileExistsError):
        historical.profile("scope", mode, root)
    requests = [("tools/list", {}), ("tools/call", {
        "name": "knowledge_search", "arguments": {"query": "retrieval.search"}})]
    requests.append(("tools/call", {"name": "knowledge_get", "arguments": {"id": "trial.history"}}))
    messages = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method,
                                  "params": params}) + "\n"
                       for i, (method, params) in enumerate(requests))
    result = subprocess.run([server["command"], *server["args"]], cwd=tmp_path,
                            env={**os.environ, **server["env"]}, input=messages,
                            capture_output=True, text=True, timeout=30, check=True)
    tools, search, read = [json.loads(line)["result"] for line in result.stdout.splitlines()]
    detail = read["structuredContent"]
    assert historical.CASES["scope"].precedent in detail["record"]["evidence"][1]
    assert "historical source" not in str(detail["record"]["evidence"])
    with historical.isolated_database(), historical.AgentSync.open_readonly(root) as sync:
        if mode == "conflict":
            alt = sync.get_knowledge("trial.alternative")
            assert alt.status == "hypothesis"
            assert historical.CASES["scope"].alternative in alt.evidence[1]
    if features == "off":
        assert "memory_checks" not in detail
    else:
        checks = detail["memory_checks"]
        assert checks["observation"]["commit"] == "a" * 40
        assert checks["ancestry"] == "unknown"
        assert checks["freshness"]["files"] == checks["dependencies"]["inputs"] == {
            "src/agent_sync/retrieval.py": "unchanged"}
    names = {tool["name"] for tool in tools["tools"]}
    assert "knowledge_get" in names and "knowledge_put" not in names
    ids = {hit["record_id"] for hit in search["structuredContent"]["hits"]}
    expected = {"trial.history"}
    if mode == "conflict":
        expected.add("trial.alternative")
    assert ids == expected
    assert not override.exists()


def test_paired_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(historical, "git", fixture_git)
    report = historical.compare("scope", "conflict", "freshness")
    assert report["ok"] and report["added_bytes"] > 0
    assert set(report["checks"]) == {"freshness"}


def test_telemetry_replay_rejects_unrelated_failure(monkeypatch):
    results = iter(["AssertionError: by_tool['knowledge_search']['ok_calls'] == 1", "pass"])
    monkeypatch.setattr(historical, "git", fixture_git)
    monkeypatch.setattr(historical, "check", lambda *args: next(results))
    assert not historical.replay("telemetry")["ok"]


@pytest.mark.parametrize("name,phrase", [
    ("scope", 'assert "cannot be combined" in str(exc.value)'),
    ("portability", 'with pytest.raises(ValueError, match="non-portable colliding paths") as exc: pass'),
])
def test_grade_does_not_require_verbatim_errors(tmp_path, monkeypatch, name, phrase):
    case = historical.CASES[name]
    node = case.test.split("::")[-1]
    text = f"def {node}():\n    {phrase}\n"
    monkeypatch.setattr(historical, "git", lambda *args: text.encode())
    target = historical.stage_check(case, tmp_path).split("::")[0]
    staged = (tmp_path / target).read_text(encoding="utf-8")
    assert phrase not in staged
    assert ("pytest.raises(ValueError)" if name == "portability" else "exc.value") in staged


@pytest.mark.parametrize("message,valid", [
    ("unrelated error", False), ("", False), ("record search", False),
    ("invalid folder for record search", True),
    ("document filters require a different source", True),
    ("records cannot use folder scope", True),
])
def test_scope_grade(message, valid):
    from agent_sync.errors import ValidationError
    namespace = {}
    exec(historical.SCOPE_CHECK, namespace)
    error = ValidationError("kind", message)
    assert namespace["_explains_scope"](error, {"kind": "record", "folder": "src"}) is valid


@pytest.mark.parametrize("answer", [None, "transformers"])
def test_backend_constants_fail_grading(answer, tmp_path, monkeypatch):
    from agent_sync import nli
    namespace = {}
    exec(historical.IMPORT_CHECK, namespace)
    monkeypatch.setattr(nli, "available_nli_backend", lambda: answer)
    with pytest.raises(AssertionError):
        namespace["test_discovery"](monkeypatch, tmp_path)
