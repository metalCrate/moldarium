"""Multi-process concurrency against one real SQLite file — acceptance 4 and 5.

Every worker is a separate OS process (``python -c``), not a thread.
"""

from __future__ import annotations

import json
import subprocess
import sys

PUBLISH_WORKER = """
import json, sys
from pathlib import Path
from agent_sync.core import AgentSync
root, agent, count = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
with AgentSync.open(root) as sync:
    session = sync.register_session(agent)
    ids = []
    for i in range(count):
        result = sync.publish_event(
            {"type": "finding_reported", "summary": f"{agent} event {i}"},
            session_id=session.session_id,
        )
        ids.append(result.event.event_id)
print(json.dumps(ids))
"""

OPEN_WORKER = """
import sys
from pathlib import Path
from agent_sync.core import AgentSync
with AgentSync.open(Path(sys.argv[1])) as sync:
    print(sync.status().revision)
"""

IDEMPOTENT_WORKER = """
import json, sys
from pathlib import Path
from agent_sync.core import AgentSync
from agent_sync.errors import ConflictError
summary = sys.argv[2]
with AgentSync.open(Path(sys.argv[1])) as sync:
    try:
        result = sync.publish_event(
            {"type": "finding_reported", "summary": summary,
             "idempotency_key": "shared-key"}
        )
    except ConflictError:
        print(json.dumps({"conflict": True}))
    else:
        print(json.dumps({"event_id": result.event.event_id,
                          "created": result.created}))
"""


def launch(code, args, cwd, env):
    return subprocess.Popen(
        [sys.executable, "-c", code, *[str(a) for a in args]],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def collect(procs):
    results = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=180)
        assert proc.returncode == 0, stderr.decode("utf-8", "replace")
        results.append(stdout.decode("utf-8"))
    return results


def test_four_processes_publish_100_events(project_root, cli_env):
    procs = [
        launch(PUBLISH_WORKER, [project_root, f"agent-{i}", 25], project_root, cli_env)
        for i in range(4)
    ]
    outputs = collect(procs)
    all_ids = []
    for text in outputs:
        ids = json.loads(text)
        assert len(ids) == 25
        assert ids == sorted(ids)  # monotonic per process
        all_ids.extend(ids)
    assert sorted(all_ids) == list(range(1, 101))  # no gaps, no duplicates

    from agent_sync.core import AgentSync

    with AgentSync.open(project_root) as sync:
        status = sync.status()
        assert status.revision == 100
        assert len(sync.get_events()) == 100
        assert len(status.sessions) == 4


def test_concurrent_open_of_uncreated_database(project_root, cli_env):
    runtime = project_root / ".agent-sync" / "runtime"
    for suffix in ("state.db", "state.db-wal", "state.db-shm"):
        (runtime / suffix).unlink(missing_ok=True)
    assert not (runtime / "state.db").exists()

    procs = [
        launch(OPEN_WORKER, [project_root], project_root, cli_env)
        for _ in range(6)
    ]
    outputs = collect(procs)  # all succeed, no errors
    assert all(text.strip() == "0" for text in outputs)
    assert (runtime / "state.db").is_file()


def test_same_key_same_content_concurrent(project_root, cli_env):
    procs = [
        launch(IDEMPOTENT_WORKER, [project_root, "identical"], project_root, cli_env)
        for _ in range(4)
    ]
    results = [json.loads(text) for text in collect(procs)]
    assert all("conflict" not in r for r in results)
    ids = {r["event_id"] for r in results}
    assert len(ids) == 1  # everyone got the same event
    assert sum(r["created"] for r in results) == 1  # created exactly once

    from agent_sync.core import AgentSync

    with AgentSync.open(project_root) as sync:
        assert sync.status().revision == 1


def test_same_key_different_content_concurrent(project_root, cli_env):
    procs = [
        launch(
            IDEMPOTENT_WORKER, [project_root, f"variant {i}"], project_root, cli_env
        )
        for i in range(4)
    ]
    results = [json.loads(text) for text in collect(procs)]
    created = [r for r in results if not r.get("conflict")]
    conflicts = [r for r in results if r.get("conflict")]
    assert len(created) == 1
    assert len(conflicts) == 3
    assert created[0]["created"] is True

    from agent_sync.core import AgentSync

    with AgentSync.open(project_root) as sync:
        assert sync.status().revision == 1
