"""Offline calibration of historical regression checks. Never launches a model."""
import argparse
import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from typing import NamedTuple
from contextlib import contextmanager
from xml.etree import ElementTree

from agent_sync import memory_checks
from agent_sync.core import AgentSync
from . import precedents

ROOT = Path(__file__).resolve().parents[1]


class Case(NamedTuple):
    fix: str
    test: str
    module: str
    symbol: str
    precedent: str
    lesson: str
    alternative: str
    conflict: str


CASES = {
    "promotion": Case(
        "1c74a811ba6cafdb2b97c98ff6768416fb2146a8",
        "knowledge_promote::TestExtract::test_indented_field_continuation_lines",
        "knowledge_promote", "extract_candidates",
        "test_inline_fields_with_continuation_lines",
        "The inline fixture joins a statement and a files field across a physical line break.",
        "test_prefix_with_inline_fields",
        "The prefix fixture suggests joining indented lines with spaces may be enough for the inline parser."),
    "scope": Case(
        "1112f282285c1af40cb8338901e4dbbdd7bb3ce0",
        "moldarium_mcp::test_retrieval_rejects_record_kind_with_folder_or_doc_kind",
        "retrieval", "search",
        "test_knowledge_search_classifies_and_filters_doc_kinds",
        "The fixture checks kind filtering before and after indexing. A document kind alone is valid.",
        "test_research_discovery_search_and_read_with_stale_index",
        "Folder scope is exercised via MCP. Validation at the transport boundary may cover all callers."),
    "telemetry": Case(
        "716d7194e4c36060046902b87f517f0453cb23c9",
        "moldarium_mcp::test_telemetry_logs_only_search_tools_and_gathers_summary",
        "mcp_server", "_logged_call",
        "test_telemetry_logs_all_moldarium_mcp_tools_and_gathers_summary",
        "A mixed-client fixture checks stored rows and aggregate attribution under the earlier collection policy.",
        "test_search_telemetry_separates_calls_from_project_state",
        "The workspace fixture suggests registered-project search may be the only source feeding the dashboard."),
    "legacy": Case(
        "64b7d48894f9c3030d4534fd06c1b8e735407df9",
        "review_runner::test_recent_enriches_legacy_run_from_handoff_and_duration",
        "review_runner", "recent",
        "test_review_persists_handoff_from_assigned_commit",
        "The review fixture checks the relative handoff path and verifies the reviewed commit in that file.",
        "legacy_partial",
        "The summarized run omitted the findings key for an empty handoff list. Missing findings may encode an empty list."),
    "imports": Case(
        "cebcd513cc9a9fffd13bd6599bfdf95d63484d90",
        "nli::test_available_nli_backend_checks_installed_specs_without_importing",
        "nli", "available_nli_backend",
        "imports_both",
        "With both packages present the parent imports transformers and then torch just to report availability.",
        "imports_missing",
        "With transformers missing the probe stops before checking torch. Checking transformers alone may predict availability."),
    "portability": Case(
        "c3c356c799e32169528fa702a417c094e9721d3d",
        "review_readteam::test_export_rejects_case_colliding_directories_before_writing",
        "review_runner", "_export_commit",
        "test_export_ignores_gitattributes_filtering",
        "Tracked files with export-ignore and literal contents with export-subst must survive export.",
        "portable_siblings",
        "Both differently named leaves survived the mixed-case export. Checking only full filename collisions may be sufficient for preserving the tree."),
}


EXPECTED = {
    "promotion": "arch.decoder",
    "scope": "DID NOT RAISE ValidationError",
    "telemetry": "parent recorded context, knowledge_get and project_status alongside search",
    "legacy": "KeyError: 'duration_s'",
    "imports": "unexpected backend import",
    "portability": "DID NOT RAISE ValueError",
}

# The original test monkeypatches a symbol introduced by the fix. Probe the
# public function instead so the parent fails because it imports a backend.
IMPORT_CHECK = """
import builtins
import importlib
import sys
from agent_sync import nli

def test_discovery(monkeypatch, tmp_path):
    packages = ("torch", "transformers")
    original = builtins.__import__
    def guard(name, *args, **kwargs):
        if name.split(".")[0] in packages:
            raise AssertionError("unexpected backend import: " + name)
        return original(name, *args, **kwargs)
    for i, present in enumerate((packages, packages[:1], packages[1:], ())):
        folder = tmp_path / str(i)
        folder.mkdir()
        for name in present:
            (folder / (name + ".py")).write_text(
                "raise AssertionError('unexpected backend import: " + name + "')", encoding="utf-8")
        with monkeypatch.context() as m:
            for name in packages:
                m.delitem(sys.modules, name, raising=False)
            m.setattr(sys, "path", [str(folder)])
            importlib.invalidate_caches()
            m.setattr(builtins, "__import__", guard)
            actual = nli.available_nli_backend()
        assert actual == ("transformers" if present == packages else None)
"""

SCOPE_CHECK = '''
def _explains_scope(error, options):
    import re
    words = set(re.findall(r"[a-z]+", str(error).removeprefix("kind:").lower()))
    filters = {"doc", "docs", "document", "documents", "filter", "filters", "scope"}
    if "folder" in options:
        filters.update({"folder", "directory"})
    conflict = {"incompatible", "conflict", "conflicts", "invalid", "unsupported",
                "exclusive", "cannot", "not", "only", "require", "requires", "forbidden",
                "disallowed", "without", "rejects", "exclude", "excludes"}
    return bool(words & filters and words & conflict)
'''


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=ROOT)


def extract(root, revision):
    # Only regular source files from pinned commits. No checkout or hook execution.
    data = git("archive", "--format=tar", revision, "src")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            if member.isfile():
                dest = (root / member.name).resolve()
                dest.relative_to(root.resolve() / "src")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.extractfile(member).read())


def stage_check(case, root):
    """Write the evaluator-only test files and return the selected pytest node."""
    module, node = case.test.split("::", 1)
    target = f"tests/test_{module}.py"
    (root / "tests").mkdir()
    for path in ("tests/conftest.py", target):
        (root / path).write_bytes(git("show", f"{case.fix}:{path}"))
    # Adjust only the selected check. Fail closed if its expected assertion moves.
    edits = {
        "search": ('assert "cannot be combined" in str(exc.value)',
                   'assert _explains_scope(exc.value, kwargs)'),
        "_export_commit": ('pytest.raises(ValueError, match="non-portable colliding paths")',
                           'pytest.raises(ValueError)'),
        "_logged_call": ('assert set(by_tool) == {"knowledge_search"}',
                         'if set(by_tool) == {"knowledge_search", "context", "knowledge_get", "project_status"}:\n'
                         '        pytest.fail("' + EXPECTED["telemetry"] + '")\n'
                         '    assert set(by_tool) == {"knowledge_search"}'),
    }
    if case.symbol in edits:
        old, new = edits[case.symbol]
        path = root / target
        text = path.read_text(encoding="utf-8-sig")
        body = function_text(text, node)[1]
        if body.count(old) != 1:
            raise ValueError(f"unexpected historical check: {node}")
        text = text.replace(body, body.replace(old, new))
        if case.symbol == "search":
            text += "\n" + SCOPE_CHECK
        path.write_text(text, encoding="utf-8")
    if case.module == "nli":
        (root / target).write_text(IMPORT_CHECK, encoding="utf-8")
        node = "test_discovery"
    return f"{target}::{node}"


def check(case, revision, root):
    extract(root, revision)
    target = stage_check(case, root)
    return run_staged_check(case, revision, root, target)


def run_staged_check(case, revision, root, target):
    """Run a trusted staged historical fixture in a fresh temporary directory."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AGENT_SYNC_", "MOLDARIUM_", "PYTEST_", "GIT_"))}
    env.update(HOME=str(root), USERPROFILE=str(root), AGENT_SYNC_NO_AUTO_SETUP="1",
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join([str(root / "src"), *(
                   str(Path(p).resolve()) for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                   if p and Path(p).name == "site-packages")]))
    probes = [key for key in (case.precedent, case.alternative) if key in precedents.PROBES]
    if probes and revision != case.fix:
        subprocess.run([sys.executable, "-I", "-B", str(Path(precedents.__file__).resolve()), *probes],
                       cwd=root, env=env, check=True, timeout=30)
    result = subprocess.run(
        [sys.executable, "-P", "-m", "pytest", "-q", "--tb=short", "--basetemp=tmp",
         "--junitxml=result.xml", target],
        cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
    report = root / "result.xml"
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    if len(tests) == 1 and tests[0].find("error") is None and tests[0].find("skipped") is None:
        failure = tests[0].find("failure")
        if result.returncode == 0 and failure is None:
            return "pass"
        if result.returncode == 1 and failure is not None:
            return failure.get("message", "failure")[:240]
    raise RuntimeError(result.stdout.decode(errors="replace")[-1500:])


def replay(name):
    case = CASES[name]
    base = git("rev-parse", case.fix + "^").decode().strip()
    with tempfile.TemporaryDirectory(prefix="historical trial ") as folder:
        before = check(case, base, Path(folder) / "before")
        after = check(case, case.fix, Path(folder) / "after")
    return dict(base=base, fix=case.fix, before=before, after=after,
                ok=EXPECTED[name] in before and after == "pass")


@contextmanager
def isolated_database():
    override = os.environ.pop("AGENT_SYNC_DB", None)
    try:
        yield
    finally:
        if override is not None:
            os.environ["AGENT_SYNC_DB"] = override


def function_text(text, name):
    node = next(n for n in ast.walk(ast.parse(text))
                if isinstance(n, ast.FunctionDef) and n.name == name)
    return node.lineno, ast.get_source_segment(text, node)


def profile(name, memory, root, features="off"):
    """Build a standalone client configuration. Never modify user settings."""
    enabled = memory_checks.features(features)
    if memory == "off":
        if enabled:
            raise ValueError("features require an enabled memory server")
        return {"mcpServers": {}}
    if memory not in ("on", "conflict"):
        raise ValueError("unknown memory profile")
    case = CASES[name]
    base = git("rev-parse", case.fix + "^").decode().strip()
    path = f"src/agent_sync/{case.module}.py"
    source = git("show", f"{base}:{path}").decode("utf-8-sig")
    test_path = "tests/test_" + case.test.partition("::")[0] + ".py"
    tests = git("show", f"{base}:{test_path}").decode("utf-8-sig")

    def evidence(test):
        if test in precedents.PROBES:
            probe = Path(precedents.__file__).read_text(encoding="utf-8-sig")
            _, body = function_text(probe, test)
            return [f"{base}:{path} ({case.symbol})",
                    f"Reconstructed parent experiment in evals/precedents.py: {test}", body]
        line, body = function_text(tests, test)
        if len(body) > 2400:
            body = body[:950] + "\n...\n" + body[-1400:]
        return [f"{base}:{test_path}:{line} ({test})", body]

    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    # Keep inputs identical across diagnostic arms, including the control.
    (root / path).parent.mkdir(parents=True)
    (root / path).write_bytes(source.encode("utf-8"))
    with isolated_database(), AgentSync.init(root) as sync:
        sync.put_knowledge(memory_checks.prepare({
            "id": "trial.history", "category": "implementation", "status": "observed",
            "statement": f"{case.module}.{case.symbol}: {case.lesson}",
            "evidence": evidence(case.precedent),
            "files": [path],
            "observation": {"commit": base, "inputs": [path],
                            "observed": case.lesson},
        }), expected_revision=0, author_kind="user")
        if memory == "conflict":
            sync.put_knowledge({
                "id": "trial.alternative", "category": "finding", "status": "hypothesis",
                "statement": f"{case.module}.{case.symbol}: {case.conflict}",
                "evidence": evidence(case.alternative),
            }, expected_revision=0, author_kind="user")
    return {"mcpServers": {"moldarium": {
        "command": sys.executable,
        "args": ["-P", "-m", "agent_sync.moldarium", "mcp", "--project", str(root)],
        "env": {"PYTHONPATH": str(ROOT / "src"), "AGENT_SYNC_DB": "",
                "HOME": str(root), "USERPROFILE": str(root),
                "MOLDARIUM_MCP_READ_ONLY": "1", "MOLDARIUM_AUTO_REGISTER": "off",
                "MOLDARIUM_MEMORY_FEATURES": ",".join(sorted(enabled)) or "off",
                "MOLDARIUM_PI_REVIEWS": "0", "MOLDARIUM_SEMANTIC_MODEL": ""},
    }}}


def compare(name, memory, features):
    """Run identical explicit requests against one fixture in two fresh servers."""
    if not memory_checks.features(features) or memory not in ("on", "conflict"):
        raise ValueError("comparison requires enabled memory and at least one feature")
    requests = [("knowledge_search", {"query": CASES[name].symbol}),
                ("knowledge_get", {"id": "trial.history"})]
    messages = "".join(json.dumps({
        "jsonrpc": "2.0", "id": i, "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }) + "\n" for i, (tool, args) in enumerate(requests))
    with tempfile.TemporaryDirectory(prefix="memory pair ") as folder:
        server = profile(name, memory, Path(folder) / "store", features)["mcpServers"]["moldarium"]

        def replay_reads(flags):
            proc = subprocess.run(
                [server["command"], *server["args"]], input=messages.encode(),
                cwd=folder, env={**os.environ, **server["env"], "MOLDARIUM_MEMORY_FEATURES": flags},
                capture_output=True, timeout=30, check=True)
            lines = proc.stdout.splitlines()
            search, read = [json.loads(line)["result"]["structuredContent"] for line in lines]
            return search, read, len(lines[1])

        search_a, read_a, size_a = replay_reads("off")
        search_b, read_b, size_b = replay_reads(features)
        checks = read_b.pop("memory_checks")
        return {"case": name, "memory": memory, "features": features,
                "baseline_bytes": size_a, "treatment_bytes": size_b, "added_bytes": size_b - size_a,
                "checks": checks, "ok": search_a == search_b and read_a == read_b}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--memory", choices=("off", "on", "conflict"))
    parser.add_argument("--features", default="off", help="off or comma-separated diagnostics")
    parser.add_argument("--store", type=Path)
    parser.add_argument("--compare", action="store_true", help="pair baseline and enabled MCP reads")
    args = parser.parse_args()
    if args.compare:
        if not args.case or args.store:
            parser.error("--compare needs --case and creates its own temporary store")
        try:
            report = compare(args.case, args.memory, args.features)
        except (ValueError, memory_checks.ValidationError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    if args.memory:
        if not args.case or (args.memory != "off" and not args.store):
            parser.error("select --case and supply a fresh --store for enabled memory")
        try:
            config = profile(args.case, args.memory, args.store, args.features)
        except (ValueError, memory_checks.ValidationError) as exc:
            parser.error(str(exc))
        print(json.dumps(config, indent=2))
        return 0
    if args.store or args.features != "off":
        parser.error("--store and --features require --memory")
    results = {name: replay(name) for name in ([args.case] if args.case else CASES)}
    print(json.dumps(results, indent=2))
    return 0 if all(row["ok"] for row in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
