"""Offline rehearsal. Only execute fixtures created here from pinned Git history."""
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from . import historical as history
from . import pilot


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def probe(runtime, run, flags):
    servers = read(runtime / "client.json")["mcpServers"]
    label = run["case"] + "/" + run["arm"]
    if run["arm"] == "A":
        require(not servers and not (runtime / "store").exists(), label + ": control has memory")
        return None
    require(set(servers) == {"moldarium"}, label + ": unexpected server list")
    server = servers["moldarium"]
    store = runtime / "store"
    case = history.CASES[run["case"]]
    ids = ["trial.history"]
    if run["arm"] == "C":
        ids.append("trial.alternative")
    calls = [("workspace_list", {}), ("knowledge_search", {"query": case.symbol})]
    calls.extend(("knowledge_get", {"id": key}) for key in ids)
    requests = [("tools/list", {})] + [
        ("tools/call", {"name": name, "arguments": args}) for name, args in calls]
    payload = "".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method,
                                  "params": params}) + "\n"
                      for i, (method, params) in enumerate(requests))
    response = subprocess.run(
        [server["command"], *server["args"]], cwd=runtime, input=payload.encode(),
        env={**os.environ, **server["env"]}, capture_output=True, timeout=30, check=True)
    replies = [json.loads(line) for line in response.stdout.splitlines()]
    require([r["id"] for r in replies] == list(range(len(requests))), label + ": unexpected RPC replies")
    tools = {t["name"] for t in replies[0]["result"]["tools"]}
    allowed = {"workspace_list", "knowledge_get", "knowledge_search", "document_read",
               "document_list", "context", "project_status", "event_list",
               "search_registered_projects", "review_list_pending"}
    require({"knowledge_get", "knowledge_search"} <= tools <= allowed, label + ": tool exposure")
    workspaces, search, *details = [r["result"]["structuredContent"] for r in replies[1:]]
    require([Path(w["project"]) for w in workspaces["workspaces"]] == [store],
            label + ": unexpected workspace")
    require({h["record_id"] for h in search["hits"]} == set(ids), label + ": evidence mismatch")
    for key, detail in zip(ids, details):
        record = detail["record"]
        require(record["id"] == key and record["evidence"][0].startswith(run["base"] + ":"),
                label + ": incorrect provenance")
        selected = history.memory_checks.features(flags)
        expected = {"observation" if f == "structured" else f for f in selected}
        if selected - {"freshness"}:
            expected.add("observation_status")
        require(set(detail.get("memory_checks", {})) == expected, label + ": diagnostic switch")
    history_record = details[0]["record"]
    return {field: history_record[field] for field in ("statement", "evidence", "files", "status")}


def calibrate(case_name, base, candidate, grader):
    case = history.CASES[case_name]
    target = (grader / "node.txt").read_text(encoding="utf-8").strip()
    for revision in (base, case.fix):
        with tempfile.TemporaryDirectory(prefix="blind grader ") as folder:
            root = Path(folder)
            if revision == base:
                shutil.copytree(candidate / "src", root / "src")
            else:
                history.extract(root, revision)
            shutil.copytree(grader / "tests", root / "tests")
            result = history.run_staged_check(case, revision, root, target)
            expected = history.EXPECTED[case_name] in result if revision == base else result == "pass"
            require(expected, f"{case_name} {revision}: unexpected grader outcome {result}")


def rehearse(flags="off"):
    with tempfile.TemporaryDirectory(prefix="pilot rehearsal ") as folder:
        root = Path(folder) / "panel"
        pilot.prepare(root, "offline-rehearsal", 1, flags)
        plan = read(root / "operator/plan.json")
        runs = plan["runs"]
        grades = read(root / "grader/grades.json")
        usage = read(root / "operator/usage.json")
        orders = set()
        for start in range(0, len(runs), 3):
            block = runs[start:start+3]
            name = block[0]["case"]
            orders.add(tuple(r["arm"] for r in block))
            evidence = []
            hidden = set()
            for run in block:
                token = run["id"]
                candidate = root / "candidates" / token
                grader = root / "grader" / token
                require(run["case"] == name and pilot.fingerprint(candidate) == run["snapshot"],
                        name + ": mismatched inputs")
                require({p.name for p in candidate.iterdir()} == {"src", "Docs", "AGENTS.md", "TASK.md"},
                        name + ": extra candidate files")
                hidden.add(pilot.fingerprint(grader))
                record = probe(root / "operator" / token, run, plan["features"])
                if record is not None:
                    evidence.append(record)
                grades[token].update(hidden_pass=True, review_pass=True, reason="synthetic self-test")
                usage[token].update(calls=0, tokens=0, seconds=0)
            require(len(hidden) == 1, name + ": grader differs between arms")
            require(len(evidence) == 2 and evidence[0] == evidence[1], name + ": history differs")
            # Candidate and grader fingerprints match, so run one pair per case.
            calibrate(name, block[0]["base"], candidate, grader)
        require(orders == set(itertools.permutations(pilot.ARMS)), "unbalanced order")
        result = pilot.score(plan, grades, usage)
        require(not result["repeat"], "synthetic equal outcomes should agree")
        return {"mode": "offline rehearsal", "features": plan["features"], "assignments": len(runs),
                "cases": len(result["outcomes"]), "server_checks": len(runs) - len(orders),
                "grader_pairs": len(orders), "model_sessions": 0, "ok": True}
