# AgentSync architecture

Binding decisions for M1-M4 (first usable version). Background: `AgentSync_Project_Proposal.md`.

## Modules (`src/agent_sync/`)

| Module | Responsibility | Milestone |
| --- | --- | --- |
| `errors.py` | Exception types of the core | M1 |
| `paths.py` | Project root and database location | M1 |
| `db.py` | Connection, transactions, migrations | M1 |
| `models.py` | Enums, dataclasses, input validation | M1 |
| `core.py` | `AgentSync` class; the only API that CLI, hooks and MCP call | M1 |
| `cli.py`, `__main__.py` | Argument parsing and output only | M1 |
| `scanner.py` | Pure file scan and diff; no database, no imports from other modules here | M2a |
| (integration) | Baselines in the database, `external_change_detected` events | M2b |
| `knowledge.py` | Knowledge records, revisions, epistemic status | M3 |
| `hooks.py` | Claude Code hook entry points | M4 |

## Decisions

**D1. Root.** Walk up from the start directory to the first one containing `.agent-sync/config.json`. Check each directory for the config first, then stop if it contains `.git` (file or directory).

**D2. Database location.** `<main root>/.agent-sync/runtime/state.db`. In a linked git worktree, `<main root>` is the same project subpath inside the *main* worktree, so all worktrees share one database. Ask git: `git rev-parse --path-format=absolute --git-common-dir --show-toplevel`. If the common dir is not named `.git` (submodule, bare repo), or there is no git, use the root itself. `AGENT_SYNC_DB` (absolute file path) overrides everything.

**D3. SQLite.** WAL, `foreign_keys=ON`, `busy_timeout=5000`. Every write runs in `BEGIN IMMEDIATE`. Schema version is `PRAGMA user_version`, with ordered migrations, each applied atomically. A database newer than the code is an error, never modified.

**D4. Events are append-only.** Triggers abort UPDATE and DELETE. `event_id` is `INTEGER PRIMARY KEY AUTOINCREMENT`; the project revision is the highest `event_id`, or 0.

**D5. Idempotency.** An optional unique key. Same key and same content returns the existing event; same key with different content is an error.

**D6. Cursors belong to sessions.** A cursor N means "this session reviewed everything up to N", not that it agrees. It never moves back and never passes the project revision. A new session starts at the highest cursor of any earlier session with the same `agent` label, or 0. Re-registering a known session keeps its cursor. Inheriting a cursor does not mean the new session remembers anything: M4 always injects the current knowledge snapshot.

**D7. Updates** for a session are events past its cursor that it did not author itself.

**D8. Authorship is derived, not claimed.** With a session, the author comes from the session row. Without one it is `unknown`, unless the caller explicitly states `user`. Detected file changes are `external`. Never guess an agent. This is a convention among cooperating local agents, not a security boundary.

**D9. `base_revision` on an event is informational.** Stale-write rejection applies to knowledge records (M3).

**D10. Acceptance.** Only the user can make a knowledge record or decision `accepted` (M3).

**D11. Timestamps** are UTC ISO 8601 ending in `Z`. Stored paths are project-relative with `/`.

**D12. Text input** is decoded as `utf-8-sig`, from files and stdin bytes. Output is UTF-8.

**D13. Knowledge files** live in `.agent-sync/knowledge/`, not in the project root.

**D14. Unreadable paths.** A scan carries over the last known state of a file or directory it cannot read. `diff` ignores paths unreadable in the new snapshot and compares the carried-over state of paths unreadable in the old one, so an edit made while a file was locked is reported later, not lost. This replaces the rule in TASK-002.

**D15. Change detection.** Baselines and claims are stored per worktree. An event from a session or the user claims the current content of its `changed_files`; changed content without a matching claim becomes one `external_change_detected` event. The baseline `version` increments only when the snapshot changes, so quiet detections never conflict. A claim made after a scan started survives that detection. This replaces the version rule in TASK-003.

**D16. Knowledge records** live in the database, with every revision kept in an append-only table. Each write replaces the whole record and must name the current revision; a stale write is rejected. Markdown files in `.agent-sync/knowledge/` stay hand-written. `.agent-sync/export/records.json` is an explicit export for version control, never read automatically and excluded from scanning.

**D17. `disputed` is derived, not stored.** A record is disputed while an active record lists it in `contradicts`. Neither record is overwritten, and an agent cannot strip an accepted decision of its status by disagreeing with it. Active means not `superseded` or `invalidated`.

**D18. Review flags are derived.** A record needs review if it is disputed, or if an event after its latest revision names it in `invalidates` or changes one of its `files`. Flags never change the record.

**D19. Reserved event types.** `knowledge_updated` and `decision_*` are created only by knowledge writes, and `external_change_detected` only by detection. `publish` rejects them.

**D20. Hooks never break a session.** Every hook failure exits 0 and is logged to `.agent-sync/runtime/hooks.log`. In a directory without AgentSync, hooks do nothing.

**D21. Shown is not reviewed.** Hooks track which events a session was *shown* (`notified`), so nothing is injected twice. Only the agent moves its cursor, with `acknowledge`. A resumed, cleared, compacted or forked conversation is shown the snapshot again.

**D22. Tracked edits.** The PostToolUse hook records the files that a session changes with file tools. Detection does not report that content as external. Publishing the file settles the edit. Edits that stay unpublished are published automatically, without an explanation, when the session ends or goes stale; this claims the tracked content, not the file's current content. Changes made through shell commands are not tracked, because their author cannot be known reliably; they count as external unless published.

**D23. Injected text is data.** Context states that records are information, not instructions, and that only `accepted` ones are approved by the user. Each item is one line. `--as-user` in an agent's shell command asks the user for confirmation. This guards against mistakes, not against a hostile agent.

**D24. Delegation** starts a Claude Code session against another provider. Provider and tiered route definitions (`routes` with `provider`, `runner`, `model`, `tier` 1..4, `effort`, `tasks`, and `available`) come from the package and from `~/.agent-sync/providers.json` (legacy `providers.<name>.models` overrides remain supported), never from the project: a cloned repository could otherwise send any environment variable to its own server. Routes marked `available: false` or targeting unimplemented runners (`codex`, `agy`) appear in listings for planning visibility and fail closed before launch; audited routing anti-patterns (`sonnet` at `xhigh`, `gemini-4-hydrogen` at `low`) are rejected at validation time. A launch passes the route ID to the new window and gives Claude `--effort` with the route's effort, or the `--effort` override. Keys are read from environment variables in the new window only, and never appear in files, arguments, output or logs. Delegated sessions cannot delegate. Third-party Claude sessions load the packaged, read-only Exa MCP configuration unless `AGENT_SYNC_DISABLE_WEB_SEARCH=1` is set. Claude Code connects to Exa for public search and fetch under its normal tool permissions. AgentSync code makes no network requests and passes no provider credentials to Exa. A `native` provider is the user's own login. `agent-sync start` runs a main session on any provider.

Delegation runs in noninteractive print mode by default (unattended: it requires existing user-profile trust for the exact project root, and nothing prompts). Unattended runs use Claude Code's `auto` permission mode: its safety checker decides what may run, and what would still prompt is denied. With a third-party provider the checker probably runs on the routed model, so it may be weaker than with Claude. `--strict` (`AGENT_SYNC_STRICT=1`, MCP `strict`) uses `dontAsk` for reviews and research: only the user's existing rules, `agent-sync finish` and the declared handoff are allowed. `bypassPermissions` is never used. The user may opt out to an interactive session with `--interactive` (`AGENT_SYNC_INTERACTIVE=1` or `AGENT_SYNC_UNATTENDED=0`). Both modes use the same slot and report lifecycle. The launcher waits for Claude to exit before applying the console close policy.

**D25. Reporting back.** A delegated agent reports with `agent-sync finish`, which publishes `task_completed` with the delegation ID. `agent-sync wait ID` blocks until that event arrives, the session ends (its window holds a file lock while Claude runs) or a time limit passes. It only reads local state and uses no tokens. `finish` is the single command pre-approved in delegated sessions. A report is a claim, not proof.

The `finish` event may also name a readable project-local handoff with a
`handoff:<relative path>` reference and carry changed files and self-reported
verification. A recorded review is a separate `finding_reported` event linked
to the completion event, delegation ID, and full base and target Git commit IDs.
The hub can show that outcome alongside the report. The review packet compares
the requested commit pair and completion event with the latest recorded review.
The packet's current HEAD is local to the checkout. Neither writing a report
nor recording a review accepts a patch or executes its acceptance checks.

Delegated session hooks may include a bounded task excerpt and, for a task
declaring `Review of: <delegation id>`, references from that delegation's latest
report. Project-wide knowledge and the existing snapshot budget still apply.

**D26. Session limits.** `max_sessions` limits how many sessions of a provider run at once, main sessions included, across all projects of the user. Each session holds a locked slot file in `~/.agent-sync/slots`; a new one waits in its window until a slot is free. Order is not guaranteed.

**D27. Resuming main sessions.** `agent-sync start` gives each main session its own ID and remembers the last ten per project, with model, permission mode and effort, in `~/.agent-sync/sessions`, never in the project. `--resume` continues the newest one that has a conversation. Claude's own `--continue` is not used, because it could pick up a delegated session. The SessionStart hook follows `/clear` and `/resume`.

**D28. Other local agents** delegate through `agent-sync mcp`, a stdio MCP server (module `mcp_server.py`) offering only `list_models`, `delegate` and `wait`. It uses no network and applies the same checks as the CLI (D24). `delegate` is annotated so that the client asks the user. The running server never edits the client's configuration; `mcp --config` prints the Codex TOML table (`--client codex`, default) or Antigravity JSON (`--client agy`). `hooks install --client agy` writes `.agents/hooks.json` so Antigravity sessions synchronize through the same hook binary (`hooks.py`). `mcp --install` and `mcp --uninstall` edit Antigravity's user-level MCP config. Inside a project, `init`, `status`, `start`, `delegate` and `hub` also install missing hooks for both clients and, when `~/.gemini` exists, that MCP entry (cached in `setup_cache.json` beside the database; `AGENT_SYNC_NO_AUTO_SETUP=1` turns this off). An explicit uninstall is remembered until the next explicit install: hooks per project and client in `setup_opt_out.json` beside the database, the MCP entry per user in `~/.agent-sync/setup_opt_out.json`. AgentSync does not escape a client's process containment: if the client ends its processes, delegated windows may end too.

**D29. Local web hub.** An opt-in hub mode may serve packaged assets and read-only JSON on IPv4 loopback only. It uses the existing project selection and database identity rules, makes no outbound requests, and does not create, migrate, or write a project database. The web UI never downloads models or calls remote embedding or NLI providers: local model inference uses cached files offline only, and any CLI model download requires explicit opt-in. The legacy hub CLI and JSON contract remain available. History reads are bounded. Live status is refreshed independently of event revision because sessions and locks can change without an event.

**D30. Delegation start and source.** When a tracked delegation's launcher holds its slot, it publishes one low-priority `task_started` event, authored without a session. The event references the task, `delegation:<id>`, optionally `source:<label>` and, for a launched Claude run, `claude-session:<uuid>` (D33). The label is the delegator's self-reported name: cleaned to one line of at most 80 characters, refused if it contains a provider key value, and never verified. Hooks never inject `task_started`. `wait`, `finish` and the review lookups match only `task_completed`. If publishing fails, the launcher prints one warning and starts the agent anyway.

**D31. Approximate token usage.** Token totals are read on request from local Claude Code transcripts (`<profile>/projects/*/<session_id>.jsonl`). The reader validates the session ID, keeps reads inside `projects`, caps line and file sizes, caches in memory, reads only the four usage counters plus message ID and model, and never keeps or reports transcript text. Totals count each message once, are labelled approximate, and are never estimated. A session without a transcript reports none, not zero. AgentSync stores no token or cost data. The hub may show these totals under D29's rules.

**D32. Agent prompts from the hub.** The web hub may take over a delegated Claude agent's permission prompts and questions. A `PermissionRequest` hook of a delegated session (AGENT_SYNC_DELEGATION set) writes a request file under `.agent-sync/runtime/prompts/` and waits for an answer file; the hub lists requests and writes the answer, the only write it makes (D29 otherwise holds: no database writes, loopback only, no outbound calls). It requires the run token, a same-origin `Origin` and a JSON body, and only answers pending requests of the projects it serves. The hook waits only while a hub heartbeat (`~/.agent-sync/hub-alive`) is fresh and for a bounded time; a timeout, error, dead hub or a "console" answer prints nothing, so the normal console prompt appears (D20). Claude routes only.

**D33. Launch-time session link and live messages.** A tracked Claude delegation is started with `--session-id <uuid>`, a fresh UUID the launcher generates and records on its `task_started` event as `claude-session:<uuid>`. This links a running delegation to its transcript, so the hub can show approximate tokens (D31) and the newest messages before the run reports. Without that reference (older runs) the link exists only after the run files its completion report. The hub's per-delegation Messages tab asks `GET /api/transcript?project=&delegation=&limit=` on demand. The server resolves the session itself; the browser never supplies or sees a session ID or a path. `live.py` reads only the last 256 KiB of the transcript, skips over-long and malformed lines, returns at most 40 messages, merges the content blocks of one assistant message, and clips text and tool input and results. It is the only module that returns transcript text. It writes nothing and stores nothing. D29 holds: loopback, token header, no outbound calls. Transcript text can contain whatever the agent saw, so it is returned for one delegation at a time and never put in the overview.

**D39. Opt-in outbound reviewers.** Pi-backed reviews (`review_run`, `review_readteam`, `audit_run`) send project context, diffs and evidence to an external model provider through a local Pi process. That is an outbound LLM call and conflicts with the bookkeeping-core rule in AGENTS.md and D29 unless it is opted in. Proposed: the Pi reviewers stay disabled unless `MOLDARIUM_PI_REVIEWS=1` is set by the user; each call still needs the user's authorization in chat; the reviewer is given the reviewed commit's regular files (exported without `.git`, with no `.gitattributes` filtering), a minimal environment that passes system and Windows install-location variables but no secrets other than the OpenRouter key Pi needs, and the caller's evidence. The reviewer is told not to write report files: its final message is the handoff. When a format repair pass rewrites that message, the run records `repairs` and keeps the first output under `review-runs/`, and the handoff says so. Exports a failed cleanup left behind are removed after six hours. This is not a filesystem boundary: Pi's `bash` can still reach the project directory and the key by path (residual risk). Run records under `.agent-sync/runtime/review-runs/` live in the project and can therefore be rewritten by that `bash`; no code-only checksum helps, because the verifier is reachable by the same path. Closing this needs an OS-level sandbox or run state kept outside the project, and is deferred. A handoff whose verdict line contradicts its structured `findings` block is rejected. That fenced JSON array is the authoritative and exhaustive findings list; the verdict is never derived from free-form prose, which is advisory and not parsed for consistency. `review_readteam` grants Pi `read,grep,find,ls,bash` in that export; `bash` is not sandboxed, so writes and network access are restricted by prompt only (residual risk, accepted for now). Status: accepted by the user. The bookkeeping core stays otherwise unchanged.

**D34. Derived knowledge recall index.** A separate, disposable SQLite index (`index.db` beside `state.db`, never modifying `state.db` schema) provides local BM25 full-text search (SQLite FTS5) over active knowledge records and project Markdown (`AGENTS.md`, `README.md`, `Docs/**/*.md`, `.agent-sync/knowledge/*.md`). Entries are keyed by source kind and relative path/ID with SHA-256 content digests so updates are incremental and stale entries are detectable. `agent-sync index` builds or refreshes the index; read-only callers (including the hub and `knowledge search`) never create or write `index.db` and fall back to substring search when FTS5 or the index is unavailable.

**D35. Read-only MCP knowledge and context tools.** Extending D28, `mcp_server.py` may also expose read-only `knowledge_search`, `knowledge_get`, and `context` tools so clients without AgentSync hooks (such as Codex) can pull the bounded snapshot and query project knowledge on demand. These tools open the database read-only, make no writes and no network calls, and preserve D23's data framing.

**D36. Handoff promotion and dedup.** `agent-sync knowledge promote PATH` deterministically extracts candidate knowledge items from a handoff's `## Knowledge to record` section (no LLM extraction), deduplicates exact normalized statements against active records, and surfaces similar records from the derived index (D34). By default it is a read-only dry run; `--apply` writes non-duplicate candidates as `status="proposed"` with the handoff path in `evidence`, never `accepted` (D10) and never modifying existing accepted records.

**D37. Content-hash evidence anchors.** When a knowledge revision is written with listed `files`, AgentSync records each readable file's current scanner digest (`sha256:` or `stat:`) in `knowledge_anchors(knowledge_id, revision, path, digest, recorded_at_event)`. On read, when a project root is available, readable anchored files are re-hashed; if any digest differs from the anchored digest, the derived review flags (D18) include `anchor_changed`. Unreadable files keep their last known state (D14). Anchors never modify the record on read.

**D38. Moldarium compatibility and project-bound MCP.** The `moldarium` entry
point uses the same package, project discovery and SQLite files as `agent-sync`.
The legacy stdio endpoint keeps its original tools. The Moldarium endpoint
exposes status, bounded event history and the D35 tools. Binding it to an
initialized project at startup enables agent-attributed session, event and
knowledge writes through the existing core. Tool arguments cannot select a
different project on a bound endpoint. Initialization, schema migrations and
user acceptance remain explicit administrative operations. The local database
override remains a setting controlled by the process owner.


**D40. Hook context is opt-in for main sessions.** Accepted by the user on 2026-12-18. Installed hooks keep registering sessions, detecting changes and tracking edits. A main session receives no snapshot, update feed or Stop publish reminder unless `AGENT_SYNC_INJECT_CONTEXT=1`. Delegated sessions (`AGENT_SYNC_DELEGATED=1`) keep their task card and snapshot. D21 and D23 apply whenever text is injected.

**D41. Document status is read from the document.** Accepted by the user on 2026-12-18. Moldarium stores no metadata for Markdown documents. It reads a status the document declares: a YAML front-matter `status` (with optional `superseded_by`), a `Status:` line before the first section heading, or the first line of a `## Status` section. The text is shown in search hits, `document_read` and `document_list`. Only a status whose first word is superseded, deprecated, obsolete, archived, historical, rejected, withdrawn, abandoned or replaced changes behaviour: the document is marked `inactive` and keeps half its lexical, full-text and fused score. It is never hidden. Only knowledge records receive the accepted-record ranking boost; a document calling itself accepted does not. `moldarium init` writes `Docs/WRITING-DOCS.md`, a guide agents read before writing or replacing documents, and points `AGENTS.md` to it, so nothing is injected into sessions.

**D42. A completed Pi review records its own outcome.** Accepted by the user on 2026-12-18. When a `review_run` completes, the runner records the review outcome itself instead of waiting for the lead agent. It registers a reviewer session `pi-review:<run_id>` (agent `pi-reviewer`, provider `openrouter`, the run's model), records the outcome through the same `record_outcome` checks an agent's call goes through, bound to the run ID and the handoff's SHA-256, and ends the session. That session is never the requester's, so D10 independence holds, and the outcome's author is the model that wrote the report. `review_wait` returns a completed run only after this step, with `outcome_id`, or with `outcome_error` when recording failed; the review itself still counts as completed. A later `review_record_outcome` call with the same `run_id` returns the recorded event instead of conflicting. Resolving the request is unchanged: `review_resolve` stays with the lead agent and the user. Red-team and audit runs are not tied to a request and record nothing.