"""Commit-scoped review requests and resolutions backed by project events."""

import hashlib
import json
import re

from .errors import ValidationError
from .models import PublishResult

PI_REVIEWER_AGENT = "pi-reviewer"


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", value):
        raise ValidationError("commit", "provide a full Git commit SHA")
    return value.lower()


def request(sync, session_id, title, idempotency_key, *, commit=None, reviewer=None,
            references=(), prior_outcome_id=None):
    references = list(references)
    if prior_outcome_id is not None:
        if not any(item.event_id == prior_outcome_id for item in sync.events_of_type("review_outcome_recorded")):
            raise ValidationError("prior_outcome_id", "unknown review outcome")
        references.append(f"review-outcome:{prior_outcome_id}")
    return sync._publish_review_event({
        "type": "review_requested", "summary": title, "idempotency_key": "review-request:" + idempotency_key,
        "details": json.dumps({"commit": _sha(commit) if commit is not None else None, "reviewer": reviewer}),
        "references": list(references),
    }, session_id=session_id)


def _assigned_commits(sync):
    commits = {}
    for event in sync.events_of_type("review_commit_set"):
        for ref in event.references:
            if re.fullmatch(r"review-request:[0-9]+", ref):
                try:
                    commits.setdefault(ref, _sha(event.details))
                except ValidationError:
                    continue
    return commits


def assign_commit(sync, session_id, request_id, commit):
    entry = next((r for r in pending(sync) if r["id"] == request_id), None)
    if entry is None:
        raise ValidationError("request_id", "unknown or closed review request")
    commit = _sha(commit)
    if entry["commit"] and entry["commit"] != commit:
        raise ValidationError("commit", "cancel this request and create a new one for a different commit")
    return sync._publish_review_event({
        "type": "review_commit_set", "summary": f"Assigned commit to review #{request_id}",
        "idempotency_key": f"review-commit:{request_id}", "details": commit,
        "references": [f"review-request:{request_id}"],
    }, session_id=session_id)


def titles(sync):
    """Every review request's title by request ID, open or resolved."""
    return {event.event_id: " ".join(event.summary.split())[:200]
            for event in sync.events_of_type("review_requested")}


def pending(sync):
    commits = _assigned_commits(sync)
    latest = {}
    for outcome in sync.events_of_type("review_outcome_recorded"):
        try:
            data = json.loads(outcome.details or "{}")
            latest[data["request_id"]] = {**data, "event_id": outcome.event_id}
        except (ValueError, KeyError, TypeError):
            continue
    closed = set()
    for event in sync.events_of_type("review_resolved"):
        for ref in event.references:
            if re.fullmatch(r"review-request:[0-9]+", ref):
                closed.add(ref)
    requests = []
    for event in reversed(sync.events_of_type("review_requested")):
        if f"review-request:{event.event_id}" in closed:
            continue
        try:
            data = json.loads(event.details or "{}")
            commit = _sha(data["commit"]) if data.get("commit") is not None else commits.get(
                f"review-request:{event.event_id}"
            )
            reviewer = data.get("reviewer")
            if reviewer is not None and not isinstance(reviewer, str):
                continue
        except (ValueError, AttributeError, ValidationError):
            continue
        requests.append({"id": event.event_id, "title": event.summary, "commit": commit,
                         "reviewer": reviewer, "status": "awaiting_review" if commit else "needs_commit"})
        outcome = latest.get(event.event_id)
        if outcome and outcome.get("reviewed_commit") == commit:
            requests[-1]["latest_outcome"] = outcome
            if outcome["verdict"] == "inconclusive" and outcome.get("evidence_needed"):
                requests[-1]["status"] = "awaiting_evidence"
    return requests


def prior_outcome(sync, request_id, outcome_id):
    request_event = next((event for event in sync.events_of_type("review_requested")
                          if event.event_id == request_id), None)
    outcome = next((event for event in sync.events_of_type("review_outcome_recorded")
                    if event.event_id == outcome_id), None)
    if outcome is None or request_event is None or (
        f"review-request:{request_id}" not in outcome.references
        and f"review-outcome:{outcome_id}" not in request_event.references
    ):
        raise ValidationError("prior_outcome_id", "outcome does not belong to this review chain")
    return {**json.loads(outcome.details), "event_id": outcome_id}


def record_outcome(sync, session_id, request_id, *, reviewed_commit, reviewer,
                   verdict, report, findings=None, evidence_needed=(), run_id=None,
                   report_digest=None, prior_outcome_id=None, attempt_id=None):
    event = next((e for e in sync.events_of_type("review_requested") if e.event_id == request_id), None)
    if event is None:
        raise ValidationError("request_id", "unknown review request")
    if not event.author.session_id or event.author.session_id == session_id:
        raise ValidationError("session_id", "use an independent reviewer session")
    commit = _sha(reviewed_commit)
    planned = json.loads(event.details or "{}").get("commit") or _assigned_commits(sync).get(
        f"review-request:{request_id}"
    )
    if commit != planned:
        raise ValidationError("reviewed_commit", "does not match the requested commit")
    if verdict not in {"approved", "changes_requested", "inconclusive"}:
        raise ValidationError("verdict", "unknown review outcome")
    if not reviewer.strip() or not report.strip():
        raise ValidationError("report", "provide a reviewer and report reference")
    if report_digest is not None and not re.fullmatch(r"[a-f0-9]{64}", report_digest):
        raise ValidationError("report_digest", "provide a lowercase SHA-256 digest")
    if run_id is not None:
        from .review_runner import saved_run

        run = saved_run(sync.root, run_id)
        if not run or any(run.get(key) != value for key, value in {
            "status": "completed", "request_id": request_id, "commit": commit,
            "verdict": verdict, "handoff": report, "model": reviewer,
        }.items()):
            raise ValidationError("run_id", "completed run does not match the review outcome")
        digest = run.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValidationError("run_id", "completed run is missing its handoff digest")
        if report_digest is not None and report_digest != digest:
            raise ValidationError("report_digest", "does not match the completed run")
        root = sync.root.resolve()
        handoff = root / report
        if (handoff.parent != root / "Docs" / "Handoffs"
                or handoff.resolve() != handoff):
            raise ValidationError("report", "review handoff path is redirected or outside Docs/Handoffs")
        try:
            with handoff.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as exc:
            raise ValidationError("report", "review handoff file is unavailable") from exc
        if actual != digest:
            raise ValidationError("report_digest", "review handoff bytes do not match the completed run")
        report_digest = digest
    elif report_digest is None and not (isinstance(attempt_id, str) and attempt_id.strip()):
        raise ValidationError("attempt_id", "manual outcomes require a unique attempt ID or report digest")
    references = [f"review-request:{request_id}"]
    if prior_outcome_id is not None:
        prior_outcome(sync, request_id, prior_outcome_id)
        references.append(f"review-outcome:{prior_outcome_id}")
    data = {"request_id": request_id, "reviewed_commit": commit, "reviewer": reviewer,
            "verdict": verdict, "report": report, "findings": findings,
            "evidence_needed": list(evidence_needed), "run_id": run_id,
            "report_digest": report_digest, "prior_outcome_id": prior_outcome_id,
            "attempt_id": attempt_id}
    identity = f"digest:{report_digest}" if report_digest else f"attempt:{attempt_id}"
    key = hashlib.sha256(f"{request_id}:{identity}".encode()).hexdigest()
    if run_id is not None:
        # D42: the runner may already have recorded this run's outcome. A later
        # call for the same run returns that event instead of conflicting.
        existing = next((e for e in sync.events_of_type("review_outcome_recorded")
                         if e.idempotency_key == f"review-outcome:{key}"), None)
        if existing is not None and json.loads(existing.details or "{}").get("run_id") == run_id:
            return PublishResult(existing, False)
    return sync._publish_review_event({
        "type": "review_outcome_recorded", "summary": f"Review #{request_id} {verdict}",
        "idempotency_key": f"review-outcome:{key}", "references": references,
        "details": json.dumps(data),
    }, session_id=session_id)


def resolve(sync, session_id, request_id, verdict, *, reviewed_commit=None, report=None, findings=None):
    event = next((e for e in sync.events_of_type("review_requested") if e.event_id == request_id), None)
    if event is None:
        raise ValidationError("request_id", "unknown review request")
    commit = None
    if verdict != "cancelled":
        commit = _sha(reviewed_commit)
        planned = json.loads(event.details or "{}").get("commit") or _assigned_commits(sync).get(
            f"review-request:{request_id}"
        )
        if not planned:
            raise ValidationError("reviewed_commit", "assign the commit before resolving the request")
        if commit != planned:
            raise ValidationError("reviewed_commit", "does not match the requested commit")
        if not report or not report.strip():
            raise ValidationError("report", "provide the review report path or commit")
        if not event.author.session_id or event.author.session_id == session_id:
            raise ValidationError("session_id", "use an independent reviewer session")
    return sync._publish_review_event({
        "type": "review_resolved", "summary": f"Review #{request_id} {verdict}",
        "idempotency_key": f"review-resolution:{request_id}",
        "references": [f"review-request:{request_id}"],
        "details": json.dumps({"verdict": verdict, "reviewed_commit": commit,
                               "report": report, "findings": findings}),
    }, session_id=session_id)


def record_run_outcome(project, run):
    """Record a completed Pi review run's outcome as the reviewer (D42).

    The run gets its own reviewer session, ``pi-review:<run_id>``, labelled with
    the model, so the outcome is independent of the session that asked for the
    review. The outcome is bound to the run and its handoff digest; resolving
    the request stays with the lead agent and the user.
    """
    from .core import AgentSync

    session_id = f"pi-review:{run['run_id']}"
    with AgentSync.open(project) as sync:
        sync.register_session(PI_REVIEWER_AGENT, session_id=session_id,
                              provider="openrouter", model=run["model"])
        try:
            return record_outcome(
                sync, session_id, run["request_id"], reviewed_commit=run["commit"],
                reviewer=run["model"], verdict=run["verdict"], report=run["handoff"],
                findings=json.dumps(run.get("findings") or []), run_id=run["run_id"],
                prior_outcome_id=run.get("prior_outcome_id"),
            )
        finally:
            sync.end_session(session_id)
