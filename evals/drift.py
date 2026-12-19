"""Replay a linear Git history offline. Score completed predictions separately."""
import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import subprocess


def git(repo, *args):
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    result = subprocess.run(["git", "-C", str(repo), *args], env=env,
                            capture_output=True, check=True)
    return result.stdout.decode("utf-8-sig", errors="replace")


def patch(repo, start, end):
    return git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
               "--no-renames", "--full-index", "--diff-algorithm=myers", start, end, "--")


def snapshots(repo, case):
    """Emit only material available at each batch boundary, oldest first."""
    base, tip = case["base"], case["tip"]
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, tip)):
        raise ValueError("Pin base and tip to full Git commit IDs")
    original = git(repo, "show", f"{base}:{case['requirements']}")
    history = git(repo, "log", "--reverse", "--format=%H%x00%P%x00%s",
                  f"{base}..{tip}", "--")
    boundary = re.compile(case["boundary"])
    objective = re.compile(case["objective"])
    previous = start = base
    commits = []
    number = 0
    for row in history.split("\n"):
        if not row:
            continue
        sha, parents, subject = row.split("\0", 2)
        if parents != previous:
            raise ValueError("Expected a linear chain from the pinned base")
        previous = sha
        commits.append({"sha": sha, "subject": subject})
        match = boundary.search(subject)
        if not match:
            continue
        number += 1
        if int(match["number"]) != number:
            raise ValueError(f"Missing or duplicate boundary at batch {number}")
        checklist = git(repo, "show", f"{sha}:{case['checklist']}")
        statuses = {m["id"]: m["status"].strip() for m in
                    re.finditer(case["criterion"], checklist, re.MULTILINE)}
        if not statuses:
            raise ValueError(f"No criteria found at batch {number}")
        paths = git(repo, "diff", "--name-only", "-z", "--diff-filter=A",
                    "--no-renames", start, sha, "--").split("\0")
        reviews = {}
        for path in sorted(filter(None, paths)):
            if fnmatchcase(path, case["reviews"]):
                report = git(repo, "show", f"{sha}:{path}")
                verdict = re.search(case["verdict"], report, re.MULTILINE)
                reviews[path] = verdict["result"] if verdict else "unknown"
        item = objective.search(subject)
        yield {
            "batch": number, "commit": sha, "commits": commits,
            "objective": item["id"] if item else None,
            "requirements": original, "checklist": checklist, "criteria": statuses,
            "verified": sorted(key for key, status in statuses.items()
                               if re.match(case["verified"], status)),
            "reviews": reviews, "diff": patch(repo, start, sha),
            "cumulative_diff": patch(repo, base, sha),
        }
        start, commits = sha, []
    if not number or start != tip:
        raise ValueError("Tip must close a batch")


def baseline(frames, checkpoint=5):
    """Count consecutive explicitly attributed batches. Missing IDs break the run."""
    if checkpoint < 1:
        raise ValueError("Checkpoint must be positive")
    prior = None
    streak = 0
    verified = set()
    for frame in frames:
        item = frame["objective"]
        streak = streak + 1 if item and item == prior else int(bool(item))
        prior = item
        current = set(frame["verified"])
        yield {
            "batch": frame["batch"], "commit": frame["commit"], "objective": item,
            "streak": streak, "checkpoint": bool(streak and streak % checkpoint == 0),
            "risk": "escalate" if streak >= 2 * checkpoint else
                    "warning" if streak >= checkpoint else "clear",
            "commits": len(frame["commits"]), "reviews": len(frame["reviews"]),
            "outcomes": frame["reviews"],
            "unknown_verdicts": list(frame["reviews"].values()).count("unknown"),
            "verified": len(current), "newly_verified": sorted(current - verified),
            "reopened": sorted(verified - current),
        }
        verified = current


def score(rows, labels):
    """An alert is visible only after its batch. Savings exclude the alert batch."""
    if len(rows) != labels["batches"]:
        raise ValueError("Label count differs from replay length")
    drift = set()
    episodes = []
    for first, last in labels["drift"]:
        interval = set(range(first, last + 1))
        if not 1 <= first <= last <= len(rows) or interval & drift:
            raise ValueError("Invalid or overlapping drift intervals")
        drift.update(interval)
        window = rows[first - 1:last]
        alert = next((r["batch"] for r in window if r["risk"] != "clear"), None)
        escalation = next((r["batch"] for r in window if r["risk"] == "escalate"), None)
        checkpoint = next((r["batch"] for r in window if r["checkpoint"]), None)
        episodes.append({
            "range": [first, last], "first_flagged": alert, "first_escalated": escalation,
            "delay_batches": alert - first if alert else None,
            "already_flagged": first > 1 and rows[first - 2]["risk"] != "clear",
            "commits": sum(r["commits"] for r in window),
            "first_checkpoint": checkpoint,
            "commits_after_first_checkpoint": sum(
                r["commits"] for r in window if checkpoint and r["batch"] > checkpoint),
        })
    productive = [r for r in rows if r["batch"] not in drift]
    return {
        "episodes": episodes, "productive_batches": len(productive),
        "attributed_productive": sum(bool(r["objective"]) for r in productive),
        "false_positives": [r["batch"] for r in productive if r["risk"] != "clear"],
        "missed": [r["batch"] for r in rows if r["batch"] in drift and r["risk"] == "clear"],
        "checkpoints": [r["batch"] for r in rows if r["checkpoint"]],
        "unattributed": [r["batch"] for r in rows if not r["objective"]],
        "commits": sum(r["commits"] for r in rows),
        "reviews": sum(r["reviews"] for r in rows),
        "unknown_verdicts": sum(r["unknown_verdicts"] for r in rows),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("case", type=Path)
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--checkpoint", type=int, default=5)
    parser.add_argument("--batch", type=int, help="Print one evidence snapshot instead of predictions")
    args = parser.parse_args()
    frames = snapshots(args.repo, json.loads(args.case.read_text(encoding="utf-8-sig")))
    if args.batch is not None:
        result = next((frame for frame in frames if frame["batch"] == args.batch), None)
        if result is None:
            parser.error("Unknown batch")
    else:
        rows = list(baseline(frames, args.checkpoint))
        result = {"predictions": rows}
        if args.labels:
            result["score"] = score(rows, json.loads(args.labels.read_text(encoding="utf-8-sig")))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
