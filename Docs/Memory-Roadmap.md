# Model-initiated memory roadmap

Proposed 2026-12-17 against d495444. This ranks memory work within the [retrieval roadmap](Retrieval-Roadmap.md). It leaves unrelated milestones and [architecture decisions](Architecture.md) in place.

**The model decides when to request memory and whether to use it.** Keep MCP available without pushing records, summaries, reminders or search results into prompts. No automatic search before a turn, forced retrieval sequence, silent promotion or execution of stored commands. Existing project instructions still apply.

## Investment order

Gain is a planning judgment from 1 to 5. A 5 addresses a common source of incorrect work or informs several investment decisions. A 3 helps a narrower workflow. Cost estimates include implementation, docs and tests for one engineer on Windows and POSIX. Score divides gain by the midpoint of the effort range in days. Scores express priority, not measured productivity. Ties favor smaller changes.

| Rank | Deliverable | Gain | Days | Score | Depends on |
|---|---|---:|---:|---:|---|
| 1 | MCP-only setup and accurate tool descriptions | 5 | 0.5–1.5 | 5.00 | Existing MCP |
| 2 | Reusable evidence and failed-attempt templates | 4 | 0.5–1.5 | 4.00 | Existing records |
| 3 | Adversarial offline retrieval fixtures | 5 | 1–2 | 3.33 | Existing evals |
| 4 | Explain weak matches and review flags in search | 5 | 1–3 | 2.50 | 3 |
| 4a | Procedural memory: procedure records linked to executable checks | 5 | 2–4 | 1.67 | 2, 9 |
| 5 | Historical task pilot with and without MCP | 5 | 3–5 | 1.25 | 1–4 |
| 6 | Distinguish changed, unavailable and unchecked evidence | 4 | 3–5 | 1.00 | 3, 5 |
| 7 | Optional structured evidence per revision | 4 | 4–6 | 0.80 | 2, 5 |
| 8 | Git applicability for scoped observations | 4 | 5–9 | 0.57 | 7 |
| 9 | Revalidation through explicit dependencies | 3 | 6–10 | 0.38 | 6, 7 |

**First release candidate: ranks 1–4, roughly 3–8 engineering days.** Run the pilot before committing to schema or Git work. Pilot effort assumes historical tasks already have runnable checks. Model runtime, provider charges and rebuilding missing environments are excluded.

## First release

### 1. Make MCP-only use straightforward

Document a clean setup in [MCP.md](MCP.md) and test the installer or configuration examples. Identify legacy SessionStart and UserPromptSubmit paths in [hooks.py](../src/agent_sync/hooks.py), including the agy adapter. Keep them out of the MCP-only setup. Explain how existing users can identify them without overwriting unrelated hooks or silently changing installed clients.

Describe tools by purpose. Use knowledge_search for discovery, knowledge_get for the current record and evidence, document_read for source passages and context for an explicitly requested broad snapshot. Correct the suggestion that knowledge_get returns full revision history. The [handler](../src/agent_sync/mcp_server.py) returns the current revision. Preserve locally required startup calls.

**Done when** a clean MCP-only client can start and submit a prompt with zero injected memory text. Explicit reads still work. No hook is required for discovery or verification.

### 2. Capture useful evidence with existing fields

Add two worked knowledge_put examples and round-trip tests using [existing categories and fields](../src/agent_sync/models.py). For an experiment, put scope and result in statement, assumptions in rationale, relative paths in files, and commit, environment, command, expected and actual output in evidence. For rejected_approach, include failure conditions, untested alternatives and a concrete retry trigger.

**Done when** a model can recover why an attempt failed and when to retry through knowledge_get. A failed trial with one compiler must not become a universal prohibition. Examples require no migration, auto-write or new tool.

### 3. Test misleading memories cheaply

Extend [offline evals](../evals/README.md) with paired cases for current versus stale evidence, disputed decisions, superseded records, unrelated scopes, weak lexical overlap, missing sources and an empty store. Include a document containing instructions disguised as evidence. Run against the actual project-bound MCP response as well as the reference scorer.

**Done when** fixtures report relevant hits, misleading hits, missing warnings and response size separately. Assert inactive records stay out of default discovery and untrusted text cannot trigger actions. Preserve the existing 20-question corpus for comparison. Its 15/20 substring and 13/20 optional-index top-three results measure document retrieval only.

### 4. Let the model judge applicability from search

Reuse strength, status, needs_review and coverage in [retrieval.py](../src/agent_sync/retrieval.py). Add bounded reason codes from the existing record and make empty, partial-only and incomplete-coverage results distinguishable. Keep relevance separate from authority. An exact match can still be disputed. Preserve weak hits for inspection and avoid a mandatory cutoff or automatic follow-up call.

**Done when** a caller can distinguish a clean miss from incomplete coverage and a strong stale hit from a current one. Check lexical and optional hybrid paths, pagination, output bounds and strict read-only operation. Require no lost relevant top-three hits on the fixed baseline for each path.

## Procedural memory (added 2026-12-17, ahead of the pilot)

**Implemented 2026-12-17:** `procedure` category, `category` filter on knowledge_search, `[procedure]`, `[runbook]`, `[howto]` and `[how_to]` handoff promotion, a template example and an MCP.md worked example. `search_registered_projects` takes the same `category` filter (added 2026-12-18), and MCP telemetry records the filter and, since 2026-12-18, the category and status of every `knowledge_put`, so procedure creation is counted. Still deferred: repeated-work detection and outcome tracking.

**Ranked above the pilot by user decision.** Procedures ("how we reproduce, validate, profile or review X here") transfer between tasks better than remembered patches, and Moldarium has no place to store them. Today procedural knowledge exists only as hand-written, Moldarium-specific files: the delegation skills, `Docs/Tasks/TEMPLATE.md`, the handoff format and `AGENTS.md`.

Minimal version, no new tool or migration:

- Add a `procedure` knowledge category. Put the steps in statement, preconditions and scope in rationale, the validating script or command and its relative path in files and evidence. Use the structured observation (rank 7) to record each use as command, expected, observed and retry_when.
- Prefer executable checks. When a procedure can be made deterministic, the record points to the script or test rather than restating it. Freshness and dependency diagnostics (ranks 6 and 9) then flag the procedure when its script changes.
- Allow handoffs to propose procedures through the existing `## Knowledge to record` promotion (D36) with a `[procedure]` prefix. Drafts stay `proposed` until the user accepts them (D10).
- Let knowledge_search filter by category so an agent can ask for procedures only. Cross-workspace search restricted to accepted procedures is the lowest-risk form of sharing between projects, because procedures generalize and specific fixes do not.

Defer automatic detection of repeated work and outcome-based ranking until hand-written procedures prove useful. Record outcomes as evidence; never rank by retrieval count.

**Done when** a procedure round-trips through knowledge_put and knowledge_get with its linked script, a change to that script raises a review flag, handoff promotion yields a proposed procedure, and category-filtered search returns only procedures.

## Investment checkpoint

### 5. Measure whether voluntary MCP use improves completed work

**Calibration and pilot preparation complete. Model comparison deferred.**

> **Deferred 2026-12-17: compute budget.** Do not run live model sessions for this pilot or any longitudinal memory benchmark without the user's explicit go-ahead. One run per condition is dominated by run-to-run variance, and a meaningful sample costs more compute than is available. Offline evals, preflight and isolation checks stay in scope. When resuming: confirm MCP-only setup injects nothing into trajectory directories (rank 1), run a small slice of this pilot to see whether agents call memory tools voluntarily, and include a baseline that may keep a handoff file in the repository. A longitudinal benchmark must plant knowledge the repository cannot carry and specify in advance which pass needs it.

The [historical harness](../evals/README.md#historical-calibration-and-memory-switches) reproduced all six expected failures and passed all six fixes. The [blinded pilot](../evals/README.md#blinded-coding-pilot) prepares 18 matched assignments with neutral prompts, separated grading materials and a private scoring key. Run isolation must be enforced externally. The six regression tasks do not cover longer investigations or genuine prior experiments. No coding benefit has been measured.

Start with six historical tasks covering a regression, migration, rejected approach, invariant, resumed investigation and unrelated change. Freeze base commits, tests and only information available before each fix. Isolate worktrees, memory stores and sessions. Exclude future handoffs, current project snapshots and solution commits from model access.

Run each task under three conditions with the same model, budget, prompt and repository instructions. Rotate order and judge by hidden checks using a blinded rubric.

| Condition | Available information |
|---|---|
| A | Repository documentation alone |
| B | A plus voluntary MCP access to historical evidence |
| C | B plus plausible obsolete or conflicting records in the isolated store |

Count a rescue when A fails and B passes, a regression when A passes and B fails, and a contamination failure when B passes and C fails. Report counts and denominators, tool use including zero calls, tokens and time. Include no-call runs in the main comparison. Inspect traces before attributing a failure to memory. Keep the harness separate from the bookkeeping core and use authorized model sessions only.

**Decision after 18 exploratory runs** — repeat discordant pairs before drawing conclusions. If tools go unused, revisit discoverability. If evidence is found but misunderstood, improve presentation. If stale evidence causes repeatable failures, prioritize the corresponding check below. If no recurring failure warrants extra machinery, stop here. Six tasks cannot establish small effects.

## Conditional investments

**Phase 3 experimental implementation.** Ranks 6–9 are available independently through [bound MCP configuration](MCP.md#memory-diagnostics). **On by default since 2026-12-17** by user decision, ahead of coding trials; `MOLDARIUM_MEMORY_FEATURES=off` restores the plain response. Use [paired historical reads](../evals/README.md#compare-one-diagnostic-at-a-time) to measure response overhead and confirm isolation. Keep default adoption conditional on later coding trials. No model outcomes have been measured.

### 6. Explain evidence freshness

On explicit reads, expose bounded per-file check outcomes using [existing anchors](../src/agent_sync/knowledge.py). Preserve D14 and D37. A locked, missing, oversized or unanchored file provides no fresh confirmation. Keep its last known state and avoid rewriting records. Test deletion, restoration, Windows locking and unsupported hashes. Ship when callers can tell changed evidence from an unavailable check without inspecting raw files.

### 7. Structure only evidence that models repeatedly need to parse

If templates prove insufficient, propose an optional revision-linked evidence object for source commit, preconditions, reproduction command, expected result, observed result and retry trigger. Keep string evidence readable. Cover migration, export, optimistic concurrency and old clients. Never execute evidence. Ship when old records round-trip unchanged and a revision retains its own evidence after later edits.

### 8. Check Git applicability on demand

Use the source commit from 7, ancestry in the requesting worktree and relevant file hashes. Treat branch names as hints. Explain divergence separately from changed content. Return unknown for missing history or absent Git. Never demote an accepted global decision. Test sibling branches, merged history, dirty paths, shallow clones and linked worktrees. Ship when identical branch names alone cannot establish applicability.

### 9. Revalidate explicit dependencies

Start with direct, declared links to a record revision, dataset digest, configuration file or acceptance criterion. Derive a bounded review reason when a dependency changes. Show the triggering dependency on request. Test cycles, missing links and concurrent revisions. Preserve historical status and defer transitive traversal until direct links prove insufficient.

## Outside this sequence

Keep reviewer isolation as a separate security workstream under D39. **Audited 2026-12-17: no isolation exists.** Pi reviews (`review_run`, `review_readteam`) receive the full knowledge snapshot from `_context`, which includes proposed agent-authored records, project.md and open-questions.md, plus caller-supplied evidence and the request title written by the implementer. Delegated Claude reviewers in review mode are deliberately given the implementer's `task_completed` summary and handoff path (`hooks._review_report`), together with the ordinary update feed. The only safeguard is the instruction to treat reports as claims. Pi itself runs with `--no-mcp` and `--no-context-files`, and handoffs are untracked, so tool-enabled exports do not contain them. Revisit ranking changes, embeddings or graph traversal only for demonstrated retrieval failures. Do not rank authority by access frequency. Any schema or architecture changes require a separate scoped implementation task and decision review.
