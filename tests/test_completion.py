"""Reporting the end of a delegated task (D25) and its evidence (TASK-008)."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_sync import completion
from agent_sync.core import AgentSync
from agent_sync.errors import DatabaseError, DelegationError, ValidationError

ID = "0123456789ab"


@pytest.fixture
def delegated(monkeypatch):
    monkeypatch.setenv(completion.ID_ENV, ID)
    monkeypatch.setenv(completion.TASK_ENV, "Docs/Tasks/T 1.md")


def wait(sync, **kwargs):
    return completion.wait(sync, ID, **{"timeout": 20, "poll": 0.05, **kwargs})


def test_report_ends_the_wait(sync, delegated):
    with completion.running(sync.root, ID):
        assert wait(sync, timeout=0.2) == ("timeout", None)
        event = completion.finish(sync, "all good", None)
        assert event.references == ["Docs/Tasks/T 1.md", f"delegation:{ID}"]
        assert wait(sync) == ("finished", event)
        assert wait(sync, since=event.event_id, timeout=0.2) == ("timeout", None)
    assert wait(sync) == ("finished", event)  # reported, then ended
    assert wait(sync, since=event.event_id) == ("ended", None)


def test_blocked_report_keeps_the_wait_and_is_tagged(sync, delegated):
    with completion.running(sync.root, ID):
        event = completion.finish(
            sync, "blocked: needs a decision", None, blocked=True
        )
        # Still task_completed, so wait wakes; the marker is the outcome.
        assert event.type == "task_completed"
        assert event.references == ["Docs/Tasks/T 1.md", f"delegation:{ID}",
                                    "outcome:blocked"]
        # models has no blocked verification status: nothing is fabricated.
        assert event.verification is None
        assert completion.report_outcome(event.references) == "blocked"
        assert wait(sync) == ("finished", event)
    normal = completion.finish(sync, "done", None)
    assert "outcome:blocked" not in normal.references
    assert completion.report_outcome(normal.references) == "completed"


def test_other_delegations_are_ignored(sync, delegated, monkeypatch):
    monkeypatch.setenv(completion.ID_ENV, "ffffffffffff")
    completion.finish(sync, "other", None)
    assert wait(sync, timeout=0.2) == ("timeout", None)


def test_killed_session_ends_the_wait(sync, cli_env):
    code = (
        "import sys, time; from pathlib import Path; from agent_sync import completion\n"
        f"with completion.running(Path(sys.argv[1]), {ID!r}): print('on', flush=True); time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(sync.root)], env=cli_env, stdout=subprocess.PIPE
    )
    try:
        assert process.stdout.readline().strip() == b"on"
        assert wait(sync, timeout=0.3) == ("timeout", None)
        timer = threading.Timer(0.3, process.kill)
        timer.start()
        begin = time.monotonic()
        assert wait(sync) == ("ended", None)
        assert time.monotonic() - begin < 10
    finally:
        process.kill()
        process.communicate()


@pytest.mark.skipif(sys.platform != "win32", reason="elsewhere the user starts it by hand")
def test_window_that_never_starts(sync, monkeypatch):
    monkeypatch.setattr(completion, "START_GRACE", 0.2)
    assert wait(sync) == ("not_started", None)


def test_invalid_use(sync, monkeypatch):
    monkeypatch.delenv(completion.ID_ENV, raising=False)
    with pytest.raises(DelegationError):
        completion.finish(sync, "x", None)
    with pytest.raises(ValidationError):
        completion.wait(sync, "../../x", timeout=0)


def test_cli(project_root, run_cli):
    env = {completion.ID_ENV: ID, completion.TASK_ENV: "T.md"}
    proc = run_cli(["wait", ID, "--timeout", "0.01"], project_root)
    assert proc.returncode == 1 and b"No report yet" in proc.stdout
    assert run_cli(["finish", "Fertig \u2713"], project_root, env=env).returncode == 0
    proc = run_cli(["wait", ID], project_root)
    assert proc.returncode == 0 and "Fertig \u2713" in proc.stdout.decode("utf-8")


# ---------------------------------------------------------------------------
# Completion evidence (TASK-008): declaration, override, escape, full report
# ---------------------------------------------------------------------------

TASK = "Docs/Tasks/T 1.md"  # the delegated fixture's task path
HANDOFF = "Docs/Handoffs/H 1.md"


def write_task(root, text="# Task\n"):
    path = root / TASK
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_handoff(root, rel=HANDOFF):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Handoff\n", encoding="utf-8")
    return path


def test_legacy_event_with_task_file_but_no_declaration(sync, delegated, project_root):
    write_task(project_root, "# Task\n\nProse only, no declaration line.\n")
    event = completion.finish(sync, "legacy", None)
    assert event.references == [TASK, f"delegation:{ID}"]
    assert event.changed_files == [] and event.verification is None


def test_declaration_adds_handoff_reference(sync, delegated, project_root):
    write_task(project_root, f"# Task\n\nExpected handoff: {HANDOFF}\n")
    write_handoff(project_root)
    event = completion.finish(sync, "done", None)
    assert event.references == [TASK, f"handoff:{HANDOFF}", f"delegation:{ID}"]


def test_finish_leaves_knowledge_candidates_for_explicit_promotion(sync, delegated, project_root):
    write_task(project_root, f"Expected handoff: {HANDOFF}\n")
    handoff = write_handoff(project_root)
    handoff.write_text("## Knowledge to record\n- [decision] Retain the report.\n", encoding="utf-8")
    sync.register_session("test", session_id="finish-test")
    event = completion.finish(sync, "done", "finish-test")
    assert f"handoff:{HANDOFF}" in event.references
    assert sync.list_knowledge() == []


def test_explicit_handoff_overrides_declaration(sync, delegated, project_root):
    write_task(project_root, f"Expected handoff: {HANDOFF}\n")
    write_handoff(project_root)
    write_handoff(project_root, "Other.md")
    event = completion.finish(sync, "done", None, handoff="Other.md")
    assert event.references == [TASK, "handoff:Other.md", f"delegation:{ID}"]


def test_explicit_handoff_works_when_declared_one_is_missing(
    sync, delegated, project_root
):
    # The declaration is not even read when --handoff is given.
    write_task(project_root, "Expected handoff: Docs/Handoffs/absent.md\n")
    write_handoff(project_root, "Other.md")
    event = completion.finish(sync, "done", None, handoff="Other.md")
    assert "handoff:Other.md" in event.references


def test_handoff_outside_project_rejected(sync, delegated, project_root, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("x", encoding="utf-8")
    for value in ("../outside.md", str(outside)):
        with pytest.raises(ValidationError, match="outside the project"):
            completion.finish(sync, "x", None, handoff=value)
    assert sync.get_events() == []  # nothing published


def test_declared_handoff_outside_project_rejected(sync, delegated, project_root, tmp_path):
    (tmp_path / "outside.md").write_text("x", encoding="utf-8")
    write_task(project_root, "Expected handoff: ../outside.md\n")
    with pytest.raises(ValidationError, match="outside the project"):
        completion.finish(sync, "x", None)
    assert sync.get_events() == []


def test_declared_handoff_must_exist(sync, delegated, project_root):
    write_task(project_root, f"Expected handoff: {HANDOFF}\n")
    with pytest.raises(ValidationError, match="not an existing regular file"):
        completion.finish(sync, "x", None)
    assert sync.get_events() == []


def test_handoff_must_be_a_regular_file(sync, delegated, project_root):
    (project_root / "Docs").mkdir()
    with pytest.raises(ValidationError, match="not an existing regular file"):
        completion.finish(sync, "x", None, handoff="Docs")


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="POSIX permissions, and root can read anything",
)
def test_unreadable_handoff_rejected(sync, delegated, project_root):
    path = write_handoff(project_root)
    path.chmod(0o000)
    try:
        with pytest.raises(ValidationError, match="cannot read"):
            completion.finish(sync, "x", None, handoff=HANDOFF)
    finally:
        path.chmod(0o644)


def test_symlinked_handoff_outside_rejected(sync, delegated, project_root, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("x", encoding="utf-8")
    link = project_root / "link.md"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not available on this platform/user")
    with pytest.raises(ValidationError, match="outside the project"):
        completion.finish(sync, "x", None, handoff="link.md")


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_junction_handoff_outside_rejected(sync, delegated, project_root, tmp_path):
    # A directory junction needs no privileges, unlike a symlink on Windows.
    outside = tmp_path / "outside dir"
    outside.mkdir()
    (outside / "H.md").write_text("x", encoding="utf-8")
    junction = project_root / "junction"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, timeout=30,
    )
    if proc.returncode != 0 or not junction.exists():
        pytest.skip("mklink /J not available")
    with pytest.raises(ValidationError, match="outside the project"):
        completion.finish(sync, "x", None, handoff="junction/H.md")


def test_handoff_path_is_canonical(sync, delegated, project_root):
    write_handoff(project_root)
    absolute = str(project_root / HANDOFF)
    for value in (absolute, "./Docs/Handoffs/H 1.md", "Docs/Handoffs/../Handoffs/H 1.md"):
        event = completion.finish(sync, "canonical", None, handoff=value)
        assert f"handoff:{HANDOFF}" in event.references


def test_complete_evidence(sync, delegated, project_root):
    write_task(project_root, f"Expected handoff: {HANDOFF}\n")
    write_handoff(project_root)
    event = completion.finish(
        sync, "complete", None,
        files=["src/a.py", "src\\b.py"],
        verification={
            "status": "verified", "tests_passed": 3, "tests_failed": 0,
            "tests_not_run": ["slow suite"],
        },
    )
    assert event.references == [TASK, f"handoff:{HANDOFF}", f"delegation:{ID}"]
    assert event.changed_files == ["src/a.py", "src/b.py"]
    assert event.verification.status == "verified"
    assert event.verification.tests_passed == 3
    assert event.verification.tests_failed == 0
    assert event.verification.tests_not_run == ["slow suite"]


def test_blocked_report_preserves_explicit_verification(
    sync, delegated, project_root
):
    write_task(project_root, f"Expected handoff: {HANDOFF}\n")
    write_handoff(project_root)
    event = completion.finish(
        sync, "blocked", None, blocked=True,
        verification={"status": "unverified"},
    )
    assert event.references == [
        TASK, f"handoff:{HANDOFF}", f"delegation:{ID}", "outcome:blocked",
    ]
    assert event.verification.status == "unverified"
    assert completion.report_outcome(event.references) == "blocked"


def test_evidence_without_handoff_declaration(sync, delegated, project_root):
    write_task(project_root)
    event = completion.finish(
        sync, "x", None, files=["a.py"], verification={"status": "unverified"}
    )
    assert event.references == [TASK, f"delegation:{ID}"]  # legacy references
    assert event.changed_files == ["a.py"]
    assert event.verification.status == "unverified"


def test_declaration_must_be_a_canonical_top_level_line(sync, delegated, project_root):
    write_task(project_root, (
        "# Task\n"
        "Prose mentions Expected handoff: Docs/Handoffs/inline.md here.\n"
        "  Expected handoff: Docs/Handoffs/indented.md\n"
        "- Expected handoff: Docs/Handoffs/list.md\n"
        "> Expected handoff: Docs/Handoffs/quote.md\n"
        "**Expected handoff:** Docs/Handoffs/bold.md\n"
        "```text\nExpected handoff: Docs/Handoffs/example.md\n```\n"
    ))
    event = completion.finish(sync, "legacy", None)
    assert event.references == [TASK, f"delegation:{ID}"]


def test_declaration_first_line_wins_with_crlf_and_bom(sync, delegated, project_root):
    path = write_task(project_root)
    path.write_bytes(
        b"\xef\xbb\xbf"  # PowerShell 5.1 BOM (D12)
        + f"# Task\r\nExpected handoff: {HANDOFF}\r\n"
        "Expected handoff: Docs/Handoffs/second.md\r\n".encode("utf-8")
    )
    write_handoff(project_root)  # only the first declared handoff exists
    event = completion.finish(sync, "done", None)
    assert f"handoff:{HANDOFF}" in event.references


def test_unreadable_task_file_is_an_error(sync, delegated, project_root, monkeypatch):
    write_task(project_root, f"Expected handoff: {HANDOFF}\n")

    def locked(self):
        raise PermissionError("file is locked")

    monkeypatch.setattr(Path, "read_bytes", locked)
    with pytest.raises(ValidationError, match="task"):
        completion.finish(sync, "x", None)
    assert sync.get_events() == []


def test_non_utf8_task_file_is_an_error(sync, delegated, project_root):
    path = write_task(project_root)
    path.write_bytes(b"\xff\xfe\x00broken")
    with pytest.raises(ValidationError, match="not valid UTF-8"):
        completion.finish(sync, "x", None)


# ---------------------------------------------------------------------------
# CLI: the new finish flags end to end (subprocess, real files)
# ---------------------------------------------------------------------------

CLI_TASK = "Docs/Tasks/TASK-X.md"
CLI_HANDOFF = "Docs/Handoffs/HX.md"


def cli_project(project_root, declaration=True):
    task = project_root / CLI_TASK
    task.parent.mkdir(parents=True, exist_ok=True)
    task.write_text(
        f"# Task\n\nExpected handoff: {CLI_HANDOFF}\n" if declaration else "# Task\n",
        encoding="utf-8",
    )
    handoff = project_root / CLI_HANDOFF
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text("# Handoff\n", encoding="utf-8")
    return {completion.ID_ENV: ID, completion.TASK_ENV: CLI_TASK}


def test_cli_finish_evidence(project_root, run_cli):
    env = cli_project(project_root)
    verification = project_root / "verify.json"
    verification.write_bytes(
        b"\xef\xbb\xbf" + json.dumps({
            "status": "partially_verified", "tests_passed": 2,
            "tests_failed": 1, "tests_not_run": ["slow suite"],
        }).encode("utf-8")
    )
    proc = run_cli(
        ["finish", "Done \u2713", "--file", "src/a.py", "--file", "src/b.py",
         "--verification-file", str(verification), "--json"],
        project_root, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    event = json.loads(proc.stdout.decode("utf-8"))
    assert event["references"] == [
        CLI_TASK, f"handoff:{CLI_HANDOFF}", f"delegation:{ID}"
    ]
    assert event["changed_files"] == ["src/a.py", "src/b.py"]
    assert event["verification"] == {
        "status": "partially_verified", "tests_passed": 2,
        "tests_failed": 1, "tests_not_run": ["slow suite"],
    }


def test_cli_finish_handoff_override(project_root, run_cli):
    env = cli_project(project_root)
    other = project_root / "Other.md"
    other.write_text("# Other\n", encoding="utf-8")
    proc = run_cli(
        ["finish", "done", "--handoff", "Other.md", "--json"], project_root, env=env
    )
    assert proc.returncode == 0, proc.stderr
    event = json.loads(proc.stdout.decode("utf-8"))
    assert event["references"] == [CLI_TASK, "handoff:Other.md", f"delegation:{ID}"]


def test_cli_finish_rejects_escape_and_missing_handoff(project_root, run_cli, tmp_path):
    env = cli_project(project_root)
    outside = tmp_path / "outside.md"
    outside.write_text("x", encoding="utf-8")
    proc = run_cli(
        ["finish", "x", "--handoff", str(outside)], project_root, env=env
    )
    assert proc.returncode == 1 and b"outside the project" in proc.stderr
    # A declared handoff that does not exist is an error, not a legacy report.
    (project_root / CLI_HANDOFF).unlink()
    proc = run_cli(["finish", "x"], project_root, env=env)
    assert proc.returncode == 1 and b"not an existing regular file" in proc.stderr
    proc = run_cli(["changes", "--since", "0", "--json"], project_root)
    assert json.loads(proc.stdout.decode("utf-8"))["events"] == []


@pytest.mark.parametrize("content", [
    json.dumps({"status": "nope"}),
    json.dumps({"tests_passed": 1}),
    json.dumps(["not", "an", "object"]),
    "null",
    "{broken json",
])
def test_cli_finish_invalid_verification(project_root, run_cli, content):
    env = cli_project(project_root, declaration=False)
    path = project_root / "verify.json"
    path.write_text(content, encoding="utf-8")
    proc = run_cli(
        ["finish", "x", "--verification-file", str(path)], project_root, env=env
    )
    assert proc.returncode == 1
    assert b"verification" in proc.stderr or b"invalid JSON" in proc.stderr


# ---------------------------------------------------------------------------
# Read-only report lookup (TASK-016): the same reference rule as wait
# ---------------------------------------------------------------------------


def test_report_event_matches_the_wait_rule(sync, delegated):
    assert completion.report_event(sync, ID) is None
    with completion.running(sync.root, ID):
        event = completion.finish(sync, "done", None)
        assert completion.report_event(sync, ID) == event
        assert completion.report_event(sync, ID, since=event.event_id) is None
    # Still found after the session ended; a report is not an exit signal.
    assert completion.report_event(sync, ID) == event


def test_report_event_ignores_other_delegations(sync, delegated, monkeypatch):
    monkeypatch.setenv(completion.ID_ENV, "ffffffffffff")
    completion.finish(sync, "other", None)
    assert completion.report_event(sync, ID) is None


def test_report_event_rejects_invalid_id(sync):
    with pytest.raises(ValidationError):
        completion.report_event(sync, "../../x")


def test_report_event_rejects_invalid_since(sync):
    for since in (-1, True, 1.5, "0", None):
        with pytest.raises(ValidationError):
            completion.report_event(sync, ID, since=since)


def test_report_event_does_not_walk_the_history(sync, delegated, monkeypatch):
    """L7: a targeted query, never page-by-page get_events over all history."""
    def forbidden(*args, **kwargs):
        raise AssertionError("report_event must not page through the event history")

    monkeypatch.setattr(AgentSync, "get_events", forbidden)
    assert completion.report_event(sync, ID) is None
    event = completion.finish(sync, "done", None)
    assert completion.report_event(sync, ID) == event


def test_report_event_in_a_large_history(sync, delegated):
    for number in range(300):
        sync.publish_event({
            "type": "finding_reported", "summary": f"noise {number}",
        })
    event = completion.finish(sync, "late report", None)
    assert completion.report_event(sync, ID) == event
    assert completion.report_event(sync, ID, since=event.event_id) is None
    assert completion.report_event(sync, "ffffffffffff") is None


def test_report_event_safe_on_readonly_instance(sync, delegated, project_root):
    event = completion.finish(sync, "done", None)
    with AgentSync.open_readonly(project_root) as readonly:
        assert completion.report_event(readonly, ID) == event


def test_find_report_reads_the_project_database(sync, delegated, project_root):
    event = completion.finish(sync, "done", None)
    assert completion.find_report(project_root, ID) == event
    assert completion.find_report(project_root, "ffffffffffff") is None


def test_find_report_missing_database_raises(tmp_path):
    with pytest.raises(DatabaseError):
        completion.find_report(tmp_path / "absent", ID)


def _set_user_version(db_path, version):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(f"PRAGMA user_version = {version}")
    finally:
        conn.close()


def test_find_report_never_migrates_an_older_database(sync, project_root):
    _set_user_version(sync.db_path, 3)
    with pytest.raises(DatabaseError, match="schema"):
        completion.find_report(project_root, ID)
    conn = sqlite3.connect(str(sync.db_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        conn.close()


def test_find_report_refuses_a_newer_database(sync, project_root):
    _set_user_version(sync.db_path, 99)
    with pytest.raises(DatabaseError, match="schema"):
        completion.find_report(project_root, ID)
    conn = sqlite3.connect(str(sync.db_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# TASK-042: the task_started event (criteria 3 and 6)
# ---------------------------------------------------------------------------


def test_publish_started_event_shape(sync, project_root):
    event = completion.publish_started(project_root, ID, "Docs/Tasks/T.md", "claude-opus")
    assert event.type == "task_started"
    assert event.priority == "low"
    assert event.author.kind == "unknown" and event.author.session_id is None
    assert event.references == [
        "Docs/Tasks/T.md", f"delegation:{ID}", "source:claude-opus",
    ]


def test_publish_started_without_source(sync, project_root):
    event = completion.publish_started(project_root, ID, "T.md")
    assert event.references == ["T.md", f"delegation:{ID}"]


def test_publish_started_does_not_affect_wait_or_report(sync, delegated, project_root):
    completion.publish_started(project_root, ID, TASK)
    # A start is not a report: wait still times out and no report is found.
    assert wait(sync, timeout=0.2) == ("timeout", None)
    assert completion.report_event(sync, ID) is None
    event = completion.finish(sync, "done", None)
    assert wait(sync) == ("finished", event)
    assert completion.report_event(sync, ID) == event


def test_publish_started_missing_database_raises(tmp_path):
    with pytest.raises(DatabaseError):
        completion.publish_started(tmp_path / "absent", ID, "T.md")
    assert not (tmp_path / "absent" / ".agent-sync" / "runtime" / "state.db").exists()


def test_publish_started_invalid_id(sync, project_root):
    with pytest.raises(ValidationError):
        completion.publish_started(project_root, "../../x", "T.md")


def test_publish_started_records_claude_session(sync, project_root):
    session = "0123abcd-0123-4abc-8abc-0123456789ab"
    event = completion.publish_started(project_root, ID, "T.md", None, session)
    assert event.references == ["T.md", f"delegation:{ID}", f"claude-session:{session}"]


def test_publish_started_rejects_malformed_claude_session(sync, project_root):
    with pytest.raises(ValidationError):
        completion.publish_started(project_root, ID, "T.md", None, "../../x")


# ---------------------------------------------------------------------------
# TASK-052: self-reported milestones (progress) and the task_started title
# ---------------------------------------------------------------------------


def test_progress_event_shape(sync, delegated):
    event = completion.progress(sync, "halfway there", None)
    assert event.type == "message_sent"
    assert event.priority == "low"
    assert event.summary == "halfway there"
    assert event.references == [TASK, f"delegation:{ID}", "kind:progress"]


def test_progress_phase_reference(sync, delegated):
    event = completion.progress(sync, "running tests", None, phase="testing")
    assert event.references == [
        TASK, f"delegation:{ID}", "kind:progress", "phase:testing"
    ]


@pytest.mark.parametrize("phase", completion.PROGRESS_PHASES)
def test_progress_accepts_every_phase(sync, delegated, phase):
    event = completion.progress(sync, "m", None, phase=phase)
    assert f"phase:{phase}" in event.references


def test_progress_does_not_wake_wait_or_report(sync, delegated):
    with completion.running(sync.root, ID):
        completion.progress(sync, "milestone", None, phase="implementing")
        assert wait(sync, timeout=0.2) == ("timeout", None)
        assert completion.report_event(sync, ID) is None
        event = completion.finish(sync, "done", None)
        assert wait(sync) == ("finished", event)
        assert completion.report_event(sync, ID) == event


def test_progress_requires_delegation_env(sync, monkeypatch):
    monkeypatch.delenv(completion.ID_ENV, raising=False)
    monkeypatch.delenv(completion.TASK_ENV, raising=False)
    with pytest.raises(DelegationError):
        completion.progress(sync, "x", None)
    monkeypatch.setenv(completion.ID_ENV, ID)
    with pytest.raises(DelegationError):
        completion.progress(sync, "x", None)


@pytest.mark.parametrize("message", ["", "   \t ", None, 123, "x" * 501])
def test_progress_invalid_message(sync, delegated, message):
    with pytest.raises(ValidationError):
        completion.progress(sync, message, None)


def test_progress_message_at_limit(sync, delegated):
    event = completion.progress(sync, "x" * 500, None)
    assert event.summary == "x" * 500


def test_progress_invalid_phase(sync, delegated):
    with pytest.raises(ValidationError):
        completion.progress(sync, "x", None, phase="done")


def test_progress_invalid_delegation_id(sync, delegated, monkeypatch):
    monkeypatch.setenv(completion.ID_ENV, "../../x")
    with pytest.raises(ValidationError):
        completion.progress(sync, "x", None)


def test_progress_session_author(sync, delegated):
    sync.register_session("claude-code", session_id="prog-1")
    event = completion.progress(sync, "m", "prog-1")
    assert event.author.session_id == "prog-1"


def test_publish_started_title_reference(sync, project_root):
    event = completion.publish_started(
        project_root, ID, "T.md", None, None, title="My title"
    )
    assert event.references == ["T.md", f"delegation:{ID}", "title:My title"]


def test_publish_started_empty_title_omitted(sync, project_root):
    event = completion.publish_started(project_root, ID, "T.md", title="")
    assert event.references == ["T.md", f"delegation:{ID}"]
