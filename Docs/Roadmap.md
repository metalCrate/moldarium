# AgentSync roadmap

Status as of 2026-12-09, on `main` at `81f1ec6`.

This file tracks what is built and what is next. It does not replace the
proposal's milestone plan (`AgentSync_Project_Proposal.md`, section 16) or the
binding decisions in `Docs/Architecture.md`, which wins where they differ.
Milestone labels below (M1 to M9) come from the proposal.

## Implemented

### Milestones M1 to M4 (first usable version)

- **M1 Core storage**: SQLite with WAL and append-only events, revisions,
  sessions and the CLI (`core.py`, `db.py`, `models.py`, `cli.py`). Decisions
  D1 to D12.
- **M2 Change detection**: file scan and diff (`scanner.py`), per-worktree
  baselines and `external_change_detected` events (`detection.py`). D14, D15.
- **M3 Shared knowledge**: records with revisions, stale-write rejection,
  user-only acceptance, derived disputed and review flags (`knowledge.py`).
  D16 to D18.
- **M4 Claude Code integration**: hooks (`hooks.py`, `installer.py`), skills
  (`agent-sync skill install`), and the context block injected into sessions
  (`context.py`). D20.

### Beyond the proposal's first version

- **Delegation**: route catalog and launches for delegated agents (`delegate.py`,
  `main_session.py`, `locks.py`), with completion evidence and review
  (`completion.py`, `review.py`), unattended permission modes, and the
  provider admission queue.
- **MCP server**: AgentSync tools for agents over MCP (`mcp_server.py`).
- **Web hub**: a read-only loopback browser (`hub.py`, `hub_web.py`, bundled
  assets in `src/agent_sync/data/web/`). Delegated Claude agents' permission
  prompts and questions can be answered from the hub (TASK-044).
- **Derived knowledge graph** (`knowledge_graph.py`, TASK-032). It is not yet
  exposed as a CLI command.
- **Usage and metrics**: approximate token usage from local transcripts
  (`usage.py`, TASK-043) and an offline metrics and evaluation module
  (`metrics.py`, TASK-031).
- **Prompts and setup**: prompt tooling (`prompts.py`) and cached startup
  auto-setup.

### Coverage against the proposal's later milestones

- **M5 Coordination**: partly. Events, sessions, task ownership and delegation
  exist. Conflict detection rests on the disputed flag (D17) and the review
  flags (D18), not on a dedicated coordination layer.
- **M6 Context retrieval**: partly. Context selection and the context card
  exist (TASK-030). Full-text search and summaries are not built.
- **M7 MCP integration**: built (`mcp_server.py`).
- **M8 Management UI**: a read-only hub exists. Knowledge browser and
  timeline views are partial. The hub does not yet show each delegation's
  source label, elapsed time or approximate tokens.
- **M9 Evaluation**: offline metrics exist (`metrics.py`). The
  context-selection eval is being relabelled (AUDIT-001).

## Planned and in progress

- **Headless Antigravity (agy) runner**: plan in `Docs/Plans/PLAN-004-agy-headless.md`.
  Antigravity's hook tool names and approval behavior are still unverified
  against a real install.
- **`agent-sync graph` CLI**: approved by B under `Docs/Plans/AUDIT-001-unwired-and-redundant-code.md`.
- **AUDIT-001 cleanup**: relabel the context-selection eval, consolidate
  helpers, and remove `session_counts` and `fit_lines`. Leave `context.py` as is.
- **Hub display** (built): each delegation shows its source label, elapsed
  time since `task_started`, and approximate tokens. A delegation with no
  transcript shows "no transcript found", not 0.
- **Live Messages tab** (built): a per-delegation tab shows the newest
  messages of the run, linked by a launch-time `--session-id` (D33).

## Known bugs and open items

Taken from `Docs/Handoffs/SESSION-2026-12-09-state.md`:

1. Blocked runs are logged as `task_completed`. A `blocked` outcome or a
   verification status is needed.
2. `agent-sync start --model <route>` passes the route name to Claude as a
   model name. It should resolve routes the way `delegate` does.
3. Git worktrees of one repository overwrite each other's `setup_cache.json`
   entries. The cache should be keyed by worktree root.
4. Independent reviews with a non-GLM route are still missing for TASK-035 and
   TASK-038.
5. The symlink-escape test is skipped on Windows (no symlink privilege).

## Future additions (proposal, not scheduled)

These were postponed by the proposal and remain postponed:

- Vector databases and knowledge graph databases as storage.
- Automatic LLM-generated summaries of every tool action.
- Continuous background model inference.
- Automatic consensus between models.
- Full autonomous multi-agent orchestration.

Under evaluation, not decided:

- Gemini through a translating proxy with an API key (researched, undecided).
- Subscription-backed Gemini delegation is ruled out for third-party harnesses
  (SEARCH-006). Antigravity unmodified-harness delegation is the narrow
  permitted pattern.
