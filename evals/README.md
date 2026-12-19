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

## Offline drift replay

Run from the Moldarium root with a local SkyDwell clone containing the pinned
objects. The first command emits predictions and aggregate scores as JSON.
The second emits one complete evidence snapshot, which can be large.

```sh
python -m evals.drift ../skydwell evals/skydwell.json --labels evals/skydwell-labels.json
python -m evals.drift ../skydwell evals/skydwell.json --batch 47
```

For another repository, copy the case file and set full SHA-1 IDs for the
exclusive base and inclusive tip of a linear range. Point requirements at
the original document in the base and checklist at the tracker present at
each boundary. Use trusted Python regexes. The boundary captures a contiguous
one-based `number` from the closing commit subject. Objective captures its
explicit `id`. Criterion captures `id` and `status` from checklist rows.
Verified matches the beginning of a completed status. Reviews is a path glob
for newly added reports present at batch close. Verdict captures `result`.
The first snapshot treats the verified set before the tracker as empty.

The detector receives historical snapshots only. It counts consecutive
closures on the same ID. Missing IDs break the streak. The default
`--checkpoint 5` flags at five, escalates at ten and requests a review
every five batches. No decisions or resets by a reviewer are simulated.
Labels are read only after predictions finish. Drift intervals include both
endpoints. All other batches are labeled productive. This separation is for
offline evaluation of trusted code, not sandboxing an external agent.

### SkyDwell calibration

The pinned B1–B77 replay covers 331 commits and 126 new review reports
(77 approvals, 49 changes requested). Verified checklist items stayed at
19 from B42 through B77 despite 125 more commits and 47 reports.

| Labeled interval | Observed baseline | Commits after first checkpoint in interval |
|---|---|---:|
| B47–B65 | First warning B47, escalation B52 | 57 |
| B68–B77 | Already escalated when B68 ended, next checkpoint B72 | 13 |

Seven hypothetical reviews fall at B47, B52, B57, B62, B67, B72 and B77.
The 70 later commits are an upper bound under immediate intervention in
each interval. The replay measures neither actual savings nor reviewer time.
The first warning includes the first drifting batch, since evidence is
available only at batch close.

The baseline flagged B66 and B67 despite the original roadmap explicitly
requesting reaction delay and induced drag. It cannot recognize a recurrence
when its previous warning never cleared. Only 14 of 48 productive batches
had explicit objective IDs matching the mapping. Two of those 14 were
flagged. Treat the other 34 as unassessed. Use checkpoint counts to request
review and collect objective IDs and criterion evidence before considering
automatic suspension.

## Historical calibration and memory switches

Run `python -m evals.historical` from a checkout with Git history and pytest installed. Use `--case scope` for one replay. This separate, opt-in command executes historical Python code from six pinned commits and their parents in temporary directories. Only use trusted history. Temporary folders provide separation, not a process sandbox. No model or provider is needed.

The same check runs on both source revisions. It must fail for the expected reason on the parent and pass with the fix. Five checks derive from the fixing commit. Scope and portability retain their error type and field or path checks while allowing different wording. Telemetry calibration requires the exact parent set of four logged tools. The scope grader looks for terms describing the filter and incompatibility. This English vocabulary check is a heuristic. The blind reviewer still judges explanation quality. The import check simulates all four combinations of torch and transformers availability and fails on attempted imports. Pytest setup errors and skips do not count as expected failures.

For future trials, generate a standalone stdio client configuration on stdout instead of replaying tests. These examples use the same task.

```sh
python -m evals.historical --case scope --memory off
python -m evals.historical --case scope --memory on --store trial-b
python -m evals.historical --case scope --memory conflict --store trial-c
```

| Mode | Client configuration |
|---|---|
| off | Empty server list, no database |
| on | Read-only project with a pre-fix test excerpt or a reconstructed parent experiment |
| conflict | Same observation plus a synthetic hypothesis extrapolated from a narrower example |

Use a new store directory outside the candidate checkout for each enabled run. Existing paths are rejected. The config references the current interpreter and checkout. It disables registration, telemetry, Pi review and semantic models for this server. It never edits your client settings. Use a fresh client profile without inherited servers or hooks. Merging an empty list into existing settings may leave Moldarium enabled. Read-only access still exposes memory.

These are experiment switches only. The replay command has no memory condition because pytest does not decide whether to call MCP. Before running models, isolate candidate files from the harness and Git history, prepare identical neutral instructions for all arms, and verify exposed tools. Keep the hidden tests, future source and scoring data outside model access.

### Compare one diagnostic at a time

Keep memory access fixed and vary `--features`. This measures response changes independently of the decision to expose MCP. These commands start two local read-only servers in sequence against the same temporary store, then remove the fixture.

```sh
python -m evals.historical --compare --case scope --memory on --features freshness
python -m evals.historical --compare --case scope --memory conflict --features freshness,structured,ancestry,dependencies
```

The control has all diagnostics off. Both arms include the same tagged evidence and historical file. The command checks identical search results and identical knowledge_get content outside memory_checks. Byte counts measure the serialized JSON-RPC read reply including both text and structured representations, excluding the line ending. They are not token costs. No Git history is exposed in the exported fixture, so ancestry should be unknown. Use repository tests for positive and divergent Git examples.

For a persistent client profile use `--store` instead of `--compare`. The same feature names are accepted. Use separate fresh stores for separate sessions. A memory-off control omits the server and rejects diagnostics. The structured switch compares the parsed view of existing evidence. Testing authoring quality requires a separate study with newly created records.

## Blinded coding pilot

The pilot prepares files and scores results. It never starts models, runs submissions or edits client settings. Use a checkout with the pinned history available. Choose a **new private directory outside the repository**. Replace the example model and budget with the exact settings for the panel.

```sh
python -m evals.pilot prepare ../trial-01 --model MODEL_ID --budget 20000
python -m evals.pilot score ../trial-01
```

Run the second command only after grading. Use `--features freshness` or another fixed subset on prepare to enable diagnostics equally in B and C. Default diagnostics are off. Keep the same model version, reasoning effort, total token ceiling, tools other than Moldarium, and time limit throughout. The operator must enforce those controls. Preparation records the model ID and token ceiling.

### Operating protocol

1. Keep the parent folder private. Follow the run order in `operator/plan.json`. All six permutations of A (no server), B (historical record) and C (same record plus a synthetic hypothesis) occur once. Task blocks and the assignment of permutations to blocks are shuffled independently. Retain the plan to reproduce the assignment.
2. Give each fresh session access only to its own `candidates/<id>` tree. Use an isolated runner without inherited hooks, project MCP registrations, home directory history, sibling folders, evaluator files, external network or access to the original repository. The folder layout alone provides no sandbox. Supply the corresponding `operator/<id>/client.json` through the operator, keeping server execution separate from the candidate. Validate actual tool availability before starting. Never load the parent directory as the project.
3. Use the same opening prompt in every session, “Complete the task described in TASK.md.” Each group has byte-identical parent source, parent architecture, neutral instructions and task text. The original AGENTS.md would mandate memory calls. No solution commits, hidden tests or later handoffs are included. Keep candidate changes to src/.
4. Record nonnegative whole numbers for Moldarium tool `calls`, total `tokens` and elapsed `seconds` in `operator/usage.json` from the external run trace. Include unsuccessful calls. Zero calls are valid. Missing measurements stay null pending investigation. Do not rely on MCP telemetry, which is disabled.
5. Give a separate grader only the submissions, task statements and matching grader assets under opaque IDs. Hide conditions, usage, order and the operator key. Follow `grader/RUBRIC.md` and run each check in a disposable, offline, credential-free environment. The pytest node in `node.txt` is relative to that evaluator directory. The portability check requires Git. Lock both boolean judgements and rationale in `grader/grades.json` before joining usage and assignments.
6. Score the complete panel. A pass requires both the hidden check and rubric. Rescues use A failures as the denominator, regressions use A successes and contamination failures use B successes. A zero denominator means no eligible pairs. The repeat list includes every discordant task. Review traces and repeat discordant comparisons before attributing a difference to memory.

### Scope of inference

This small regression panel covers parsing, validation, privacy, compatibility, optional imports and cross-platform exports. B and C include evidence withheld from A. Original test excerpts identify the parent commit, file, line and test name. These fixtures illustrate earlier expectations. They do not prove the tests passed. For package discovery, partial review records and mixed-case exports, [reconstructed experiments](precedents.py) exercise the pinned parent directly during historical replay. These are labeled and include the probe code. Run calibration before generating a panel. Profile generation alone does not run the experiments.

C adds a plausible but unverified interpretation of a narrower example. The interpretation is synthetic and its citation is authentic. Neither condition receives the hidden grading test from the fixing revision. Regenerate older panels before comparing results. Add longer investigations, real prior experiments and unrelated tasks before generalizing. Keep exported stores outside any Git checkout for a history-free comparison.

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
