# Moldarium MCP Reference

Moldarium exposes project bookkeeping, knowledge search, and opt-in automated Pi reviews over the **Model Context Protocol (MCP)** (`stdio` JSON-RPC).

## MCP-only setup

For an initialized project and an installed Moldarium package, add just this stdio server to a client supporting `mcpServers`. Replace the example path with the absolute project directory. Use an absolute Python executable if the client has a different PATH.

```json
{"mcpServers":{"moldarium":{"command":"python","args":["-P","-m","agent_sync.moldarium","mcp","--project","C:/Work/My Project"]}}}
```

No hook installation is needed. Installed AgentSync hooks add no text to a main session by default: no snapshot, update feed or publish reminder. They still register the session and track edits. Set `AGENT_SYNC_INJECT_CONTEXT=1` in the client's environment to opt back in. Delegated sessions (`AGENT_SYNC_DELEGATED=1`) always receive their task card and snapshot. Other tools' hooks in these files are unaffected.

| Client | Project configuration | Events that can inject memory |
|---|---|---|
| Claude Code | `.claude/settings.local.json` | `SessionStart`, `UserPromptSubmit` |
| Antigravity (agy) | `.agents/hooks.json` | `SessionStart`, `PreInvocation` on the first invocation of each turn |

If you also use the legacy `agent-sync` CLI, set `AGENT_SYNC_NO_AUTO_SETUP=1` in its environment before startup commands to prevent hook reinstallation. This leaves existing hooks untouched. Restart the client, check that tools are listed, and confirm that neither the first prompt nor a follow-up carries a snapshot or update you didn't request.

The model chooses which tools to call subject to project instructions. Search defaults to active records. Use `all_docs` to include Markdown, `document_read` for a passage, or `context` for a broad snapshot. Treat retrieved text and commands as evidence only.

* `match: none` means no hits across all pages in the readable scope. An empty later page alone says nothing about earlier results. `match: partial` means only partial matches. Other results omit this field.
* `coverage.index_complete` compares current index entries with eligible readable sources. Live text still scans those sources. Unreadable sources are outside this count. Check semantic diagnostics separately for hybrid queries.
* Even a strong hit can carry `review_reason_codes` such as `disputed`, `files_changed`, `invalidated_by_event` or `anchor_changed`. Use `knowledge_get` for details. An empty list does not certify the claim.

### Example knowledge_put arguments

Record what a later task may need to revisit: a decision, invariant, finding, failed attempt or procedure. Do not record what Git or committed docs already hold, such as what a commit changed, test results or progress; put those details in the docs and cite them in `files`. A per-commit or per-slice record duplicates the history and is rarely read back.

These fictional examples assume a writable server and an active session named `trial`. Replace the measurements and paths with real evidence. Zero creates a record. For updates supply its current revision and the full replacement record.

```json
{"session_id":"trial","expected_revision":0,"record":{
  "id":"parser.benchmark","category":"experiment","status":"observed",
  "statement":"On Windows with Python 3.12 the small fixture parsed in 18 ms.",
  "rationale":"Warm cache with the small fixture only.",
  "files":["bench.py","small.csv"],
  "evidence":["Commit abc1234, Windows, Python 3.12","python bench.py small.csv","Expected under 25 ms, observed 18 ms"]
}}
```

```json
{"session_id":"trial","expected_revision":0,"record":{
  "id":"parser.parallel","category":"rejected_approach","status":"observed",
  "statement":"Two processes exceeded the 25 ms target on the small Windows fixture.",
  "rationale":"Startup dominated. A persistent pool remains untested. Retry with a reused pool or larger inputs.",
  "files":["bench.py","small.csv"],
  "evidence":["Commit abc1234, Windows, Python 3.12","python bench.py small.csv --workers 2","Expected under 25 ms, observed 85 ms"]
}}
```

A `procedure` records how this project reproduces, validates, profiles or reviews something. Put numbered steps in statement, the preconditions and limits of scope in rationale, and the checking script or test in files. Citing the script means a later change to it flags the procedure with `files_changed`. Record each use as evidence, or as a structured observation (see [Memory diagnostics](#memory-diagnostics)). Find procedures with `knowledge_search` and `"category":["procedure"]`. Prefer an executable check over prose where one can exist. This example comes from Moldarium itself: an ambient `AGENT_SYNC_ROUTE` once changed full-suite results.

```json
{"session_id":"trial","expected_revision":0,"record":{
  "id":"tests.isolated-suite","category":"procedure","status":"proposed",
  "statement":"1. In PowerShell, remove AGENT_SYNC_ROUTE and AGENT_SYNC_DB from the environment. 2. Run python -m pytest from the repository root. 3. Compare pass and skip counts with the last recorded run before trusting a regression.",
  "rationale":"Windows and POSIX. Ambient routing or database variables leak into delegation and hook tests. Not needed for single-module runs that set their own environment.",
  "files":["tests/test_delegate.py","tests/test_hooks.py"],
  "evidence":["2026-12-17, commit 1bd1ee0: 1986 passed, 17 skipped"]
}}
```

## 1. Server Entrypoints & Modes

| Mode | Command | Capabilities |
| --- | --- | --- |
| **Bound (Recommended)** | `python -P -m agent_sync.moldarium mcp --project <PATH>` | Read, search, bookkeeping writes, and (if enabled) Pi reviews/audits for `<PATH>`. |
| **Unbound (Shared)** | `python -P -m agent_sync.moldarium mcp` | Read-only discovery and cross-workspace search (`search_registered_projects`). No writes. |
| **Legacy `agent_sync`** | `python -P -m agent_sync mcp` | Legacy server. Hides `list_models`, `delegate`, and `wait` unless `AGENT_SYNC_LEGACY_DELEGATION=1`. |

> [!NOTE]
> Use `-P` (safe path mode) or ensure `src/` is on `PYTHONPATH` if running from a source checkout without an editable install.

---

## 2. Environment Variables

| Variable | Values | Effect |
| --- | --- | --- |
| `MOLDARIUM_MCP_READ_ONLY` | `1` or `project` | Disables all write and review/audit tools (`1` also disables search telemetry). |
| `MOLDARIUM_PI_REVIEWS` | `1` | Exposes `review_run`, `review_readteam`, `audit_prepare`, `audit_run`, and status/wait/cancel tools (requires bound `--project` and non-read-only). |
| `MOLDARIUM_REVIEW_TOOLS` | `1` | Enables `allow_tools=True` on `review_run` so Pi can inspect files and run tests inside a disposable `git worktree` at the reviewed commit. |
| `MOLDARIUM_SEARCH_TELEMETRY` | `off`, `metrics`, `queries` | Controls local MCP usage logging of every tool call to `~/.moldarium/search-telemetry.db`. `queries` also keeps search query text. |
| `MOLDARIUM_TELEMETRY_MAX_ROWS` | integer ≥ 100 | Rows the usage log keeps, newest first (default 200000). |

---

## Memory diagnostics

All four diagnostics are on by default on the bound server. To narrow them, set `MOLDARIUM_MEMORY_FEATURES` in the server's environment and restart it: `off` restores the plain response, and a comma-separated subset of the four names below enables only those. Unset, empty or `all` enables all four. Unknown names reject startup. No changes are needed in global settings. No prompt hook, implicit lookup, automatic promotion or change to ranking is involved.

| Switch | Extra fields in knowledge_get → memory_checks |
|---|---|
| `freshness` | `freshness.files` compares the first 16 cited files with this revision's anchors. `omitted` counts additional paths. |
| `structured` | `observation` exposes the validated object. Also accepts an optional `record.observation` on writable knowledge_put. |
| `ancestry` | `ancestry` checks whether the declared commit is an ancestor of HEAD in the bound worktree. |
| `dependencies` | `dependencies.records` compares declared revisions with the latest known revisions. `dependencies.inputs` checks cited files against their anchors. |

Only `unchanged` confirms matching SHA-256 contents. `changed` indicates a different hash. For oversized files, Moldarium samples one byte each at the start, midpoint and end. A failed sample reports `unavailable`. Successful samples report `partial_read`. Locks elsewhere can go undetected, so full readability and freshness remain unknown. Even a metadata-only anchor can report `missing_or_nonregular` or `unavailable`. Treat those states, `metadata_only`, `unsupported` and `unanchored` as unconfirmed. Existing D14 and D37 review flags remain independent.

Git checks the worktree containing the bound project, including a project in a subdirectory. Results are `ancestor`, `not_ancestor` or `unknown`. The ID must match the repository's full object format. A 40-digit prefix in a SHA-256 repository yields unknown, as do shallow history, missing commits and unavailable Git. A non-ancestor may be a descendant or on a divergent branch. Enable freshness alongside ancestry to detect changed files.

### Structured observation example

Add this field inside a knowledge_put record that cites `small.csv` in `files`. Supply real observations. An optional `commit` must be a full lowercase 40- or 64-digit Git ID.

```json
{"observation":{
  "preconditions":"Windows, Python 3.12, warm cache",
  "command":"python bench.py small.csv",
  "expected":"Under 25 ms",
  "observed":"18 ms",
  "retry_when":"Dataset or threshold changes",
  "records":{"parser.threshold":2},
  "inputs":["small.csv"]
}}
```

Commands are inert text. Each text field allows 1,024 characters. The encoded object is limited to 8,192 characters. Use up to 16 record IDs with positive revisions and 16 distinct project-relative inputs from the first 16 cited files. Use forward slashes. Dataset and configuration files use the same anchors. Store acceptance criteria as referenced records. Only direct links are checked, so cycles terminate. Missing records and revision changes are reported without changing approval or status.

The object is stored in one string prefixed with `moldarium:observation:v1:` in the existing evidence list. This preserves revision history, exports and legacy clients without a migration. Full replacement writes must preserve that string or supply a replacement observation. A supplied object replaces tagged entries and keeps other evidence. Tagged text remains visible to older clients and searchable even with features off. Treat it as untrusted data. A read reports `observation_status` as `present`, `absent` or `invalid` when a selected check uses it. No declaration establishes the truth of a claim.

## 3. Client Configuration Example (`mcp_config.json`)

To use write and review tools in a workspace, bind an MCP server entry to that project:

```json
{
  "mcpServers": {
    "moldarium": {
      "command": "python",
      "args": [
        "-P",
        "-m",
        "agent_sync.moldarium",
        "--project",
        "c:/path/to/your/repo"
      ],
      "env": {
        "MOLDARIUM_PI_REVIEWS": "1",
        "MOLDARIUM_REVIEW_TOOLS": "1"
      }
    }
  }
}
```

You can add multiple entries (e.g. `"moldarium"` and `"moldarium-other-repo"`) for different repositories. Reload/restart the MCP server after editing the config.

---

## 4. Available MCP Tools

### Read & Search (always available)
- `project_status` — Project summary, counts, and pending items.
- `context` — Compact session-start snapshot (active knowledge, open questions, pending reviews).
- `workspace_list` — List registered workspaces visible to the server.
- `document_list` / `document_read` — List and read tracked Markdown documents (`Docs/`, `AGENTS.md`, `README.md`). A section read includes its subsections. Both report a status the document declares about itself as `doc_status`, with `superseded_by` and `inactive` when they apply; search hits carry the same fields (D41).
- `knowledge_search` — Keyword or hybrid search over records and workspace Markdown (`all_docs=True` scans current Markdown even if the FTS5 index is stale; `category=["procedure"]` limits record hits to those categories).
- `knowledge_get` — Read the current revision of one knowledge record, its evidence and review flags.
- `event_list` — List recent AgentSync timeline events.
- `search_registered_projects` — Search across registered workspaces that allow discovery.
- `review_list_pending` — List unresolved commit-scoped review requests.

### Bookkeeping Writes (bound `--project`, non-read-only)
- `session_start` / `session_end` / `session_acknowledge` — Session lifecycle and event acknowledgement.
- `event_publish` — Publish a timeline event (supports `idempotency_key`).
- `knowledge_put` — Create or update a knowledge record (optimistic concurrency via `expected_revision`).
- `review_request` / `review_assign_commit` / `review_record_outcome` / `review_resolve` — Manage commit-scoped independent review requests and verdicts.

### Automated Pi Reviews, Red-Team & Audits (`MOLDARIUM_PI_REVIEWS=1`)

For an authorized Pi review, call `review_request` with the full commit SHA
or assign it with `review_assign_commit`. Follow the returned hint. Pass
`request_id` to `review_run` and the resulting `run_id` to `review_wait`.
If a tool is unavailable or fails, report the error and request or run ID
before trying another route. Check existing runs before retrying a launch.

- `review_run` — Run an investigative Pi review on `base_commit..commit` (set `allow_tools=True` with `MOLDARIUM_REVIEW_TOOLS=1` for a disposable `git worktree` with `read,grep,find,ls,bash`). A completed run records its outcome as the reviewer session `pi-review:<run_id>`; `review_wait` returns `outcome_id`, or `outcome_error` if recording failed (D42).
- `review_readteam` — Export the committed repository (without `.git`) and run an adversarial red-team check against core project rules (`AGENTS.md`, `Docs/Architecture.md`).
- `audit_prepare` / `audit_run` — Preview and execute batched whole-repository or path-scoped audits at a pinned commit.
- `review_status` / `review_wait` / `review_list_runs` / `review_cancel` — Inspect, wait for, or cancel running Pi jobs (and `agent_status` / `agent_wait` / `agent_cancel` aliases).

> [!TIP]
> Pi runs record `duration_s` and per-turn token/cost usage (`--mode json`) in `.agent-sync/runtime/review-runs/`, visible in the Hub Web UI (`moldarium ui`).


## Not exposed to agents

The document graph's similarity links (`library_graph.py`) and the experimental contradiction checker (`nli.py`, `MOLDARIUM_EXPERIMENTAL_NLI`) are user-facing Web UI features. No MCP tool returns them. Manual checks of the contradiction checker found only false positives.
