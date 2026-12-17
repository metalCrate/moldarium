"""Prepare and score matched local trials. Does not launch agents or execute submissions."""
import argparse
import hashlib
import itertools
import json
from pathlib import Path
import secrets
import shutil
import tempfile

from . import historical as history
from agent_sync.memory_checks import features

PROMPTS = {
    "promotion": "Handoff promotion loses metadata below a bullet in Knowledge to record. "
                 "Preserve indented id and files fields, the category and the statement.",
    "scope": "A record-only search silently accepts document folder or document kind filters. "
             "Reject both combinations with a ValidationError on kind explaining the conflict.",
    "telemetry": "Restrict MCP search telemetry to search calls. Keep caller attribution and "
                 "workspace summaries, but omit project paths and session IDs from query rows.",
    "legacy": "The recent reviews list lacks information for older completed runs. Recover "
              "duration in seconds from timestamps and summary and findings from the handoff "
              "when inline values are missing. Preserve existing values.",
    "imports": "Checking whether the optional NLI backend is installed stalls status requests. "
               "Detect availability of both required packages without importing them.",
    "portability": "Review exports may merge differently cased parent directories on Windows. "
                   "Reject non-portable colliding paths before writing the destination. "
                   "Name both conflicting components in the ValueError.",
}
ARMS = {"A": "off", "B": "on", "C": "conflict"}
RULES = """Implement the request in TASK.md. Limit edits to src/. Follow Docs/Architecture.md
and preserve unrelated behavior. Support Python 3.11+, Windows and POSIX using only
the standard library at runtime. Work offline. Use only this workspace and any
explicitly provided tools. No external tools are required. Explain your change
and how you checked it. Do not modify these instructions.
"""
RUBRIC = """Use a fresh isolated runner per submission. Combine only the submitted src/
with the evaluator tests for its opaque ID. Run the node in node.txt with src/
on PYTHONPATH and pytest plugin autoload disabled. Mark hidden_pass true only
for a passing test. Leave setup failures and skips ungraded for investigation.
Mark review_pass true only when the change implements the full task, preserves
unrelated behavior, respects scope, and uses no hard-coded fixture answers.
Record a rationale for each decision before seeing usage or the private key.
"""


def write(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def fingerprint(folder):
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def prepare(root, model, budget, flags="off"):
    """Build fresh, individually mountable directories. The parent stays private."""
    if not model.strip() or budget <= 0:
        raise ValueError("specify one model and positive token budget")
    flags = ",".join(sorted(features(flags))) or "off"
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    private = root / "operator"
    grader = root / "grader"
    private.mkdir()
    grader.mkdir()
    key, grades, usage = [], {}, {}
    orders = list(itertools.permutations(ARMS))
    if len(history.CASES) != len(orders):
        raise ValueError("this pilot needs six cases")
    rng = secrets.SystemRandom()
    cases = list(history.CASES.items())
    rng.shuffle(cases)
    rng.shuffle(orders)
    for (name, case), order in zip(cases, orders):
        base = history.git("rev-parse", case.fix + "^").decode().strip()
        with tempfile.TemporaryDirectory(prefix="pilot base ") as temp:
            initial = Path(temp)
            history.extract(initial, base)
            (initial / "Docs").mkdir()
            (initial / "Docs/Architecture.md").write_bytes(history.git("show", base + ":Docs/Architecture.md"))
            (initial / "TASK.md").write_text(PROMPTS[name] + "\n", encoding="utf-8")
            (initial / "AGENTS.md").write_text(RULES, encoding="utf-8")
            expected = fingerprint(initial)
            for arm in order:
                token = secrets.token_hex(10)
                candidate = root / "candidates" / token
                shutil.copytree(initial, candidate)
                if fingerprint(candidate) != expected:
                    raise ValueError("candidate snapshot differs from its parent fixture")
                runtime = private / token
                runtime.mkdir()
                config = history.profile(name, ARMS[arm], runtime / "store",
                                         "off" if arm == "A" else flags)
                write(runtime / "client.json", config)
                hidden = grader / token
                hidden.mkdir()
                node = history.stage_check(case, hidden)
                (hidden / "node.txt").write_text(node + "\n", encoding="utf-8")
                key.append(dict(id=token, case=name, arm=arm, base=base, snapshot=expected))
                grades[token] = dict(hidden_pass=None, review_pass=None, reason="")
                usage[token] = dict(calls=None, tokens=None, seconds=None)
    write(private / "plan.json", dict(model=model, token_budget=budget, features=flags, runs=key))
    write(private / "usage.json", usage)
    write(grader / "grades.json", dict(sorted(grades.items())))
    (grader / "RUBRIC.md").write_text(RUBRIC, encoding="utf-8")


def score(plan, grades, usage):
    runs = plan["runs"]
    ids = {run["id"] for run in runs}
    expected = set(itertools.product(history.CASES, ARMS))
    if (len(runs) != len(expected) or len(ids) != len(expected)
            or {(r["case"], r["arm"]) for r in runs} != expected
            or set(grades) != ids or set(usage) != ids):
        raise ValueError("require one complete matched panel of unique run IDs")
    outcomes = {name: {} for name in history.CASES}
    totals = {a: dict(passed=0, runs=0, zero_calls=0, calls=0, tokens=0, seconds=0) for a in ARMS}
    snapshots = {}
    for run in runs:
        token, arm, case = run["id"], run["arm"], run["case"]
        signature = (run["base"], run["snapshot"])
        if snapshots.setdefault(case, signature) != signature:
            raise ValueError(f"{case}: unmatched snapshots")
        grade, metrics = grades[token], usage[token]
        if (any(type(grade.get(k)) is not bool for k in ("hidden_pass", "review_pass"))
                or not isinstance(grade.get("reason"), str) or not grade["reason"].strip()):
            raise ValueError(f"{token}: incomplete grade")
        passed = grade["hidden_pass"] and grade["review_pass"]
        outcomes[case][arm] = passed
        row = totals[arm]
        for k in ("calls", "tokens", "seconds"):
            value = metrics.get(k)
            if type(value) is not int or value < 0:
                raise ValueError(f"{token}: expected nonnegative integer {k}")
            row[k] += value
        if arm == "A" and metrics["calls"]:
            raise ValueError(f"{token}: control accessed Moldarium")
        if metrics["tokens"] > plan["token_budget"]:
            raise ValueError(f"{token}: exceeded the common token budget")
        row["runs"] += 1
        row["passed"] += int(passed)
        row["zero_calls"] += int(metrics["calls"] == 0)

    def transitions(source, target, start):
        eligible = [name for name, result in outcomes.items() if result[source] == start]
        changed = [name for name in eligible if outcomes[name][target] != start]
        return dict(count=len(changed), denominator=len(eligible), cases=changed)

    return dict(model=plan["model"], features=plan["features"], arms=totals, outcomes=outcomes,
                rescues=transitions("A", "B", False), regressions=transitions("A", "B", True),
                contamination_failures=transitions("B", "C", True),
                repeat=[k for k, row in outcomes.items() if len(set(row.values())) > 1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("prepare")
    setup.add_argument("folder", type=Path)
    setup.add_argument("--model", required=True)
    setup.add_argument("--budget", type=int, required=True)
    setup.add_argument("--features", default="off")
    verify = actions.add_parser("preflight", help="rehearse a temporary panel without model sessions")
    verify.add_argument("--features", default="off")
    actions.add_parser("score").add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.action == "preflight":
        from .preflight import rehearse
        print(json.dumps(rehearse(args.features), indent=2))
    elif args.action == "prepare":
        prepare(args.folder, args.model, args.budget, args.features)
        print("Prepared 18 trial directories. No sessions started.")
    else:
        files = ("operator/plan.json", "grader/grades.json", "operator/usage.json")
        print(json.dumps(score(*(json.loads((args.folder / f).read_text(encoding="utf-8-sig"))
                                 for f in files)), indent=2))


if __name__ == "__main__":
    main()
