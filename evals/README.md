# Offline evals (TASK-031)

Developer-side, deterministic, read-only evaluation corpus for AgentSync. It
is not imported by the runtime package and makes **no network or LLM calls**.
Fixtures use fixed data and fixed timestamps, so a run produces the same
report on every platform.

## Run

```sh
python -m evals.run_all
# or
python evals/run_all.py
```

Exit status is 0 only when every check passes. The JSON report is printed to
stdout. Tests exercise the same suite from `tests/test_metrics.py`.

## Suites

### `context_selection/`

Measures which knowledge records a session would be shown for a working
directory and a set of recently edited paths. Each case in `corpus.json`
provides records, optional updates, a project-relative `cwd`, `recent_paths`
and a per-case budget. Two selections are compared:

- **reference** — the deterministic ranking described by TASK-025/TASK-030:
  accepted global invariants, scoped accepted records, disputed/review
  records, scoped unaccepted records, remaining accepted records, then other
  active records; recency and ID break ties. This is the corpus baseline, not
  runtime code. Scope selection has not landed in this tree yet.
- **production** — the real `agent_sync.context.build_snapshot` output. Only
  invariants that already hold are enforced: deterministic output, the
  9,000-character cap, every accepted global invariant shown, no duplicate
  record lines. Scoped-exclusion results are reported for the baseline
  comparison but are not enforced until TASK-030 lands.

Cases include global invariants, `src/a`/`src/b` scope separation, a no-op
empty store, an updates-only negative control, duplicate/inactive records
(reference only), and Windows backslash paths with spaces. The summary line
reports relevant-record inclusion for both selections, which is the
before/after measure TASK-025 asks for.

### `delegation_outcomes/`

Seeds an isolated SQLite database from fixed rows (in a temporary directory
whose path contains a space) and checks `agent_sync.metrics.compute_metrics`.
Coverage includes:

- a delegation with a `task_started` event, a completion report and
  self-reported verification;
- a delegation with a session start but no `task_started` event;
- a report with no session (legacy finish);
- an unreported delegation whose lock ended (`ended`);
- a delegation recorded as a wait timeout (`timeout`);
- an unreported delegation in an unknown/running state (`unknown`);
- malformed verification JSON and an open session.

Both the `AgentSync` instance and the read-only database-path entry points
must produce identical output.

## Determinism and honesty

The metrics output has no clock value, sorted mappings, exact second-based
durations and explicit `unknown` buckets. It never claims token or cost data:
AgentSync does not store them. A session without `ended_at` is `active`, not
proven running; a delegation without a report stays `unknown` unless the
caller supplies an observed lock state or timeout.