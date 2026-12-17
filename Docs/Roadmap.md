# AgentSync roadmap

See the [Moldarium retrieval roadmap](Retrieval-Roadmap.md) for the research access and search work prompted by the independent MCP trials.

Status as of 2026-12-09. This is the project-state overview, not a binding
document: `Docs/Architecture.md` wins where they differ. Milestone labels M1
to M9 come from `AgentSync_Project_Proposal.md` section 16.

Every line carries one status: `done`, `in progress`, `planned`, `deferred`
or `dropped`. "Planned" rows are ordered; the order is the recommended one.

## Delivered

| Area | Status | Current state |
| --- | --- | --- |
| M1 Core storage | `done` | SQLite with WAL and append-only events, revisions, sessions and the CLI (`core.py`, `db.py`, `models.py`, `cli.py`; D1 to D12). |
| M2 Change detection | `done` | File scan and diff (`scanner.py`), per-worktree baselines and `external_change_detected` events (`detection.py`; D14, D15). |
| M3 Shared knowledge | `done` | Records with revisions, stale-write rejection, user-only acceptance, derived dispute and review flags (`knowledge.py`; D16 to D18). |
| M4 Claude Code integration | `done` | Hooks (`hooks.py`, `installer.py`), skills (`agent-sync skill install`) and the injected snapshot (`context.py`; D20, D21, D23). |
| Delegation | `done` | Route catalog with tiers and efforts, unattended and strict modes, provider slots, completion evidence and review packets (`delegate.py`, `main_session.py`, `locks.py`, `completion.py`, `review.py`; D24 to D27, D30, D33). |
| MCP server | `done` | `list_models`, `delegate` and `wait` (`mcp_server.py`; D28), plus the read-only `knowledge_search`, `knowledge_get` and `context` tools (TASK-048; D35). The optional recall index is used when importable (TASK-047). |
| Web hub | `done` | Read-only loopback browser and JSON APIs (`hub.py`, `hub_web.py`, bundled assets; D29), delegated-agent permission prompts answered from the hub (D32), live per-delegation messages (D33), and per-delegation source, elapsed time and approximate tokens (D31). |
| Usage and metrics | `done` | Approximate token totals from local transcripts (`usage.py`; D31) and an offline metrics module (`metrics.py`). |
| Evaluation | `done` | Offline `context_selection`, `delegation_outcomes` and the KNOWLEDGE-001 Phase 0 `knowledge_retrieval` baseline in `evals/`. |
| Knowledge graph module | `done` | Derived graph (`knowledge_graph.py`). The approved `agent-sync graph` CLI is not wired yet (see Deferred). |
| Prompts and setup | `done` | Prompt relay (`prompts.py`) and cached startup auto-setup, including opt-out memory. |

### Proposal milestones beyond M4

| Milestone | Status | Current state |
| --- | --- | --- |
| M5 Coordination | `in progress` | Events, sessions, task ownership, delegation and derived dispute/review flags exist. There is no dedicated coordination layer. |
| M6 Context retrieval | `in progress` | A bounded, scope-aware snapshot exists (`context.py`). Ranked full-text recall over project documents is KNOWLEDGE-001 Phase 1. |
| M7 MCP integration | `done` | `mcp_server.py`; see Delivered. |
| M8 Management UI | `done` | Read-only hub with prompts, live messages, elapsed time and approximate tokens. A knowledge browser, provider views, task-file listings and queue positions are not built in the current release. |
| M9 Evaluation | `done` | Offline metrics and the three eval suites above; no live-agent scoring in the current release. |

## KNOWLEDGE-001 phases

The plan is `Docs/Plans/KNOWLEDGE-001-knowledge-database.md`; D34 to D37 are
binding.

| Phase | Status | Current state and next step |
| --- | --- | --- |
| 0 Baseline and decisions | `done` | D34 to D37 are recorded. `evals/knowledge_retrieval/` holds 20 fixed questions; the plain-substring baseline scores 14/20 documents in the top 3 (0.70). |
| 1 Ranked recall index | `done` | TASK-047 adds the derived `index.db`, `agent-sync index` and ranked `knowledge search --all-docs`; read-only callers fall back cleanly when the index or FTS5 is missing. Indexes 168 docs and hits 14/20 top-3 (0.70) across the full corpus; doc-kind boost tuning can raise this further. |
| 2 Promotion and dedup | `done` | TASK-050 adds `knowledge_promote.py` and `agent-sync knowledge promote PATH [--apply]` (D36): deterministic extraction from `## Knowledge to record`, exact normalized fingerprint dedup, similar-record surfacing, dry-run by default, and create-only idempotent `--apply` (`status="proposed"`). |
| 3 Content anchors | `done` | TASK-049 adds migration M5 (`knowledge_anchors`, `SCHEMA_VERSION = 5`, D37), content digests recorded at `put_knowledge`, read-only `anchor_changed` verification, and re-anchoring on confirmation. |
| 4 Freshness and core card | `deferred` | Freshness classes and a user-curated `CORE.md`. Go/no-go after Phase 1 to 3 usage. |
| 5 Field-level patch | `deferred` | `agent-sync knowledge patch ID --revision N --field value`. Go/no-go after Phase 1 to 3 usage. |

## Next, in order

1. `planned` — Headless Antigravity (`agy`) runner: plan in `Docs/Plans/PLAN-004-agy-headless.md`.
2. `planned` — Tune FTS5 doc-kind boosts in `knowledge_index.py` so the 168-doc eval beats the 8-doc 0.70 baseline.
3. `deferred` — KNOWLEDGE-001 Phases 4 and 5 (go/no-go after using Phases 1 to 3).

## Known bugs

| Bug | Status | Fix |
| --- | --- | --- |
| Blocked delegated runs are logged as `task_completed`. | `done` | TASK-051 + CLI `--blocked`: `completion.finish(..., blocked=True)` tags `outcome:blocked` (waking `wait`) and is surfaced as `blocked` in `hub.py` and `metrics.py`. |
| `agent-sync start --model <route>` passes the route name to Claude as a model name. | `done` | TASK-051: `main_session.py` resolves routes through `delegate._resolve_route` and rejects unavailable routes. |
| Git worktrees of one repository overwrite each other's `setup_cache.json` entries. | `done` | TASK-051: `installer.py` keys `setup_cache.json` (format 2) by normalized resolved worktree root. |
| `delegate.py` `_NON_SECRET_RE` exempts `AUTH_SOCK` / `AGENT_INFO`, passing `SSH_AUTH_SOCK` / `GPG_AGENT_INFO` into third-party sessions. | `planned` | Remove `AUTH_SOCK` / `AGENT_INFO` / `AGENT_PID` from `_NON_SECRET_RE` (or scrub by default with explicit opt-in). |
| `knowledge.py` `_record()` loads all current records and re-hashes all anchored files even for a single-ID `get_knowledge()`. | `planned` | Add a single-record fast path in `_Derived` / `_record` for `get_knowledge(id)`. |

Test limitations, not product bugs: the symlink-escape test is skipped on
Windows without symlink privilege, and a few wall-clock benchmark tests can
fail under parallel pytest load (rerun them with `-n 0`).

## Decisions waiting on the user

| Decision | Status | Current state |
| --- | --- | --- |
| Keep pytest-xdist parallel by default or make it optional. | `deferred` | `pyproject.toml` currently sets `addopts = "-n auto"`; `-n 0` gives a serial run. |
| Serialize the wall-clock benchmark tests. | `deferred` | They are not marked or grouped; they can fail under parallel load. |
| Scrub the old `hooks.json` path from history. | `deferred` | The machine-specific file is no longer tracked; rewriting history is a user decision. |
| Phase 4 freshness and core card go/no-go. | `deferred` | Decide after Phase 1 to 3 results. |
| Who owns promotion in Phase 2. | `deferred` | The plan recommends agents propose and the user confirms; not yet approved. |

## Deferred and dropped

| Item | Status | Condition or reason |
| --- | --- | --- |
| Branch-per-agent knowledge plus a merge queue | `deferred` | Revisit when several agents routinely write the same records and Phase 5 conflicts appear in events. |
| Topic leases and fencing tokens | `deferred` | Same condition; only if conflicts are write races, not lost fields. |
| Bitemporal valid time and as-of queries | `deferred` | Revisit when "what was true at revision N" is needed. |
| `agent-sync graph` CLI (approved under AUDIT-001) | `deferred` | Approved but unscheduled; `knowledge_graph.py` stays as is. Graph-based retrieval is not planned. |
| Vector or graph databases | `deferred` | Revisit only if the BM25 eval shows a recall gap the index cannot close. |
| Automatic LLM summaries of every tool action | `dropped` | AgentSync makes no network or LLM calls. |
| Continuous background model inference | `dropped` | Same rule; not a local-first stdlib feature. |
| Automatic consensus between models | `dropped` | Same rule. |
| Full autonomous multi-agent orchestration | `dropped` | Out of scope; delegation stays user-approved and reviewed. |
| Subscription-backed Gemini delegation for third-party harnesses | `dropped` | Ruled out by SEARCH-006. Antigravity's unmodified harness is the narrow permitted pattern (headless `agy` is planned). |

## Stated non-issues (AUDIT-001)

The user closed these AUDIT-001 items as non-issues; no work is planned.

| Item | Status | Note |
| --- | --- | --- |
| `session_counts` helper | `done` | Closed; not worth removing or rewiring. |
| `fit_lines` helper | `done` | Closed; not worth removing. |
| Helper consolidation | `done` | Closed; duplication is accepted. |
| Context-selection eval relabel | `done` | Closed; the eval is labelled as a reference/production comparison, and `context.py` is left as is. |
