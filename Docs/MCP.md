# Moldarium MCP Reference

Moldarium exposes project bookkeeping, knowledge search, and opt-in automated Pi reviews over the **Model Context Protocol (MCP)** (`stdio` JSON-RPC).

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
| `MOLDARIUM_SEARCH_TELEMETRY` | `off`, `metrics`, `queries` | Controls local MCP usage logging to `~/.moldarium/search-telemetry.db`. |

---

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
- `document_list` / `document_read` — List and read tracked Markdown documents (`Docs/`, `AGENTS.md`, `README.md`).
- `knowledge_search` — Keyword or hybrid search over records and workspace Markdown (`all_docs=True` scans current Markdown even if the FTS5 index is stale).
- `knowledge_get` — Read one knowledge record with its revisions, evidence, and review flags.
- `event_list` — List recent AgentSync timeline events.
- `search_registered_projects` — Search across registered workspaces that allow discovery.
- `review_list_pending` — List unresolved commit-scoped review requests.

### Bookkeeping Writes (bound `--project`, non-read-only)
- `session_start` / `session_end` / `session_acknowledge` — Session lifecycle and event acknowledgement.
- `event_publish` — Publish a timeline event (supports `idempotency_key`).
- `knowledge_put` — Create or update a knowledge record (optimistic concurrency via `expected_revision`).
- `review_request` / `review_assign_commit` / `review_record_outcome` / `review_resolve` — Manage commit-scoped independent review requests and verdicts.

### Automated Pi Reviews, Red-Team & Audits (`MOLDARIUM_PI_REVIEWS=1`)
- `review_run` — Run an investigative Pi review on `base_commit..commit` (set `allow_tools=True` with `MOLDARIUM_REVIEW_TOOLS=1` for a disposable `git worktree` with `read,grep,find,ls,bash`).
- `review_readteam` — Export the committed repository (without `.git`) and run an adversarial red-team check against core project rules (`AGENTS.md`, `Docs/Architecture.md`).
- `audit_prepare` / `audit_run` — Preview and execute batched whole-repository or path-scoped audits at a pinned commit.
- `review_status` / `review_wait` / `review_list_runs` / `review_cancel` — Inspect, wait for, or cancel running Pi jobs (and `agent_status` / `agent_wait` / `agent_cancel` aliases).

> [!TIP]
> Pi runs record `duration_s` and per-turn token/cost usage (`--mode json`) in `.agent-sync/runtime/review-runs/`, visible in the Hub Web UI (`moldarium ui`).
