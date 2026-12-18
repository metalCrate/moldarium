"""Procedural memory: procedure records, category search and handoff promotion."""

import pytest

from agent_sync import knowledge_promote, retrieval
from agent_sync.core import AgentSync
from agent_sync.errors import ValidationError
from agent_sync.models import KNOWLEDGE_CATEGORIES
from evals.memory import _call


@pytest.fixture
def sync(tmp_path, monkeypatch):
    for name in ("AGENT_SYNC_DB", "MOLDARIUM_MCP_READ_ONLY", "MOLDARIUM_MEMORY_FEATURES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    with AgentSync.init(tmp_path / "procedure project") as store:
        store.register_session("test", session_id="trial")
        (store.root / "check.py").write_text("print('ok')\n", encoding="utf-8")
        store.detect_changes()  # baseline
        yield store


def procedure(**fields):
    return {"id": "bench.reproduce", "category": "procedure", "status": "proposed",
            "statement": "1. Run python check.py twice. 2. Compare the outputs.",
            "rationale": "Windows and POSIX. Warm cache only.",
            "files": ["check.py"], "evidence": ["2026-12-17: ok"], **fields}


def put(store, record, revision=0):
    return store.put_knowledge(record, expected_revision=revision, author_kind="user")


def search(store, query, **options):
    return _call(store.root, "knowledge_search", query=query, **options)["result"]


def test_procedure_is_a_category():
    assert "procedure" in KNOWLEDGE_CATEGORIES


def test_round_trip_with_observation(sync):
    observation = {"command": "python check.py", "expected": "ok", "observed": "ok",
                   "retry_when": "check.py changes", "inputs": ["check.py"]}
    reply = _call(sync.root, "knowledge_put", session_id="trial", expected_revision=0,
                  record=procedure(observation=observation))
    assert not reply["result"].get("isError"), reply
    got = _call(sync.root, "knowledge_get", id="bench.reproduce")["result"]["structuredContent"]
    assert got["record"]["category"] == "procedure"
    assert got["record"]["files"] == ["check.py"]
    assert got["memory_checks"]["observation"]["command"] == "python check.py"


def test_script_change_flags_procedure(sync):
    put(sync, procedure())
    assert not sync.get_knowledge("bench.reproduce").review_reasons
    (sync.root / "check.py").write_text("print('changed')\n", encoding="utf-8")
    sync.detect_changes()
    reasons = {item["reason"] for item in sync.get_knowledge("bench.reproduce").review_reasons}
    assert reasons & {"files_changed", "anchor_changed"}


def test_category_filter(sync):
    put(sync, procedure())
    put(sync, {"id": "bench.result", "category": "experiment", "status": "observed",
               "statement": "Run python check.py printed ok.", "evidence": ["2026-12-17"]})
    unfiltered = search(sync, "python check.py")["structuredContent"]
    assert {hit["record_id"] for hit in unfiltered["hits"]} == {"bench.reproduce", "bench.result"}
    filtered = search(sync, "python check.py", category=["procedure"])["structuredContent"]
    assert [hit["record_id"] for hit in filtered["hits"]] == ["bench.reproduce"]
    assert filtered["hits"][0]["category"] == "procedure"
    both = search(sync, "python check.py", category=["procedure", "experiment"])["structuredContent"]
    assert len(both["hits"]) == 2


def test_category_filter_rejects_unknown_and_documents(sync):
    reply = search(sync, "check", category=["recipe"])
    assert reply["isError"]
    assert "procedure" in reply["content"][0]["text"]
    with pytest.raises(ValidationError):
        retrieval.search(sync, "check", kind="doc", category="procedure")
    with pytest.raises(ValidationError):
        retrieval.categories([])


@pytest.mark.parametrize("prefix", ["procedure", "runbook", "howto", "how_to"])
def test_promotion_yields_proposed_procedure(sync, prefix):
    handoff = sync.root / "handoff.md"
    handoff.write_text(
        "# Handoff\n\n## Knowledge to record\n\n"
        f"- [{prefix}] Reproduce the flake: 1. run python check.py 20 times;\n"
        "  2. any failure reproduces it.\n"
        "  - files: check.py\n"
        "  - rationale: Windows only.\n",
        encoding="utf-8",
    )
    candidate, = knowledge_promote.extract_candidates(handoff, sync.root)
    assert candidate["category"] == "procedure"
    assert candidate["files"] == ["check.py"]
    knowledge_promote.apply_promotions(sync, sync.root, handoff, author_kind="user")
    record = sync.get_knowledge(candidate["id"])
    assert (record.category, record.status) == ("procedure", "proposed")


def test_template_example_parses(tmp_path):
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "Docs" / "Tasks" / "TEMPLATE.md").read_text(
        encoding="utf-8")
    body = text[text.index("- [procedure]"):text.index("## Stop conditions")]
    (tmp_path / "h.md").write_text("## Knowledge to record\n\n" + body, encoding="utf-8")
    candidate, = knowledge_promote.extract_candidates(tmp_path / "h.md", tmp_path)
    assert candidate["category"] == "procedure"
    assert "1. run python -m pytest" in candidate["statement"]


def test_registered_search_filters_procedures_across_workspaces(tmp_path, monkeypatch):
    import json
    from test_moldarium_mcp import _call as rpc_call, _document, _rpc

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "off")
    one, two = tmp_path / "one", tmp_path / "two"
    for root, kind in ((one, "procedure"), (two, "experiment")):
        with AgentSync.init(root) as store:
            store.put_knowledge({"id": f"{root.name}.rec", "category": kind, "status": "proposed",
                                 "statement": "Unique calibration routine for the solver",
                                 "evidence": ["2026-12-18"]},
                                expected_revision=0, author_kind="user")
    registry = tmp_path / ".moldarium" / "workspaces.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"workspaces": [
        {"name": "one", "path": str(one), "type": "project"},
        {"name": "two", "path": str(two), "type": "project"},
    ]}), encoding="utf-8")
    tools, unfiltered, filtered, refused = _rpc(
        "agent_sync.moldarium", ["--project", "."],
        ("tools/list", {}),
        rpc_call("search_registered_projects", query="Unique calibration routine"),
        rpc_call("search_registered_projects", query="Unique calibration routine",
                 category=["procedure"]),
        rpc_call("search_registered_projects", query="Unique calibration routine",
                 category=["procedure"], source_kind="doc"),
        cwd=one,
    )
    schema = {t["name"]: t for t in tools["result"]["tools"]}["search_registered_projects"]
    assert "category" in schema["inputSchema"]["properties"]
    assert {h["record_id"] for h in _document(unfiltered)["hits"]} == {"one.rec", "two.rec"}
    hits = _document(filtered)["hits"]
    assert [(h["record_id"], h["category"]) for h in hits] == [("one.rec", "procedure")]
    assert refused["result"]["isError"]


def test_search_telemetry_records_category_filter(tmp_path, monkeypatch):
    import sqlite3
    from test_moldarium_mcp import _call as rpc_call, _rpc

    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.setenv("MOLDARIUM_SEARCH_TELEMETRY", "metrics")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "proj"
    with AgentSync.init(root) as store:
        store.put_knowledge(procedure(files=[]), expected_revision=0, author_kind="user")
    _rpc("agent_sync.moldarium", ["--project", "."],
         rpc_call("knowledge_search", query="python", category=["procedure"]),
         rpc_call("knowledge_put", session_id="none", expected_revision=0,
                  record=procedure(id="other.proc", files=[])),
         cwd=root)
    with sqlite3.connect(tmp_path / ".moldarium" / "search-telemetry.db") as conn:
        rows = conn.execute(
            "SELECT tool_name, query_kind, query_text, record_category, record_status, "
            "error_class, outcome FROM search_calls ORDER BY call_id").fetchall()
    search_row, put_row = rows
    assert search_row == ("knowledge_search", "category:procedure", None, None, None, None, "ok")
    # A write records category and status, never the statement; a failed
    # write records a content-free error class.
    assert put_row[:5] == ("knowledge_put", None, None, "procedure", "proposed")
    assert put_row[6] == "error" and put_row[5].startswith(("ValidationError", "AgentSyncError",
                                                             "UsageError", "NotFoundError"))
    from agent_sync import search_telemetry
    summary = search_telemetry.gather_telemetry(include_workspaces=False)
    assert summary["mcp"]["by_write"] == [
        {"record_category": "procedure", "record_status": "proposed", "calls": 1, "ok_calls": 0}]
    assert summary["mcp"]["by_error"][0]["tool_name"] == "knowledge_put"
