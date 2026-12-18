# Moldarium migration and MCP setup

Moldarium keeps the AgentSync repository's history and SQLite bookkeeping.
The Python module remains `agent_sync`, and `agent-sync` still launches the
original CLI and MCP endpoint. Existing hooks, worktree mapping, Hub settings,
`AGENT_SYNC_*` environment variables, and `.agent-sync/` paths continue to
use the same project files.

## Daily bookkeeping

Start with the [automatic setup guide](../AGENT-SETUP.md). The Moldarium CLI
and MCP tools run without model providers. `moldarium guide` shows the
daily workflow. Use `moldarium status` for current bookkeeping and
`moldarium hub --serve` to browse the event and session history.

Install optional client hooks explicitly with `moldarium hooks install`.
Existing AgentSync integrations can continue to use the original
`agent-sync` command and MCP endpoint. Historical delegation events and
reviews remain available in project history.

## Upgrade an existing checkout

1. Close running MCP clients before replacing their installed executable or
   changing their configuration. Use SQLite's backup API if you need a snapshot
   of a live project database.
2. Install the maintained checkout into the Python environment used by your
   coding client with `python -m pip install -e .`. If that environment still
   lists an older `agent-sync` distribution, uninstall it before installing
   `moldarium` so both packages cannot claim the same module and console script.
3. From an existing project, run `moldarium status` and compare the revision
   and sessions with `agent-sync status`. Run the check from a linked worktree
   if you use them. Both commands honor the same database override.
4. If you move the checkout, reinstall the editable package from the new path.
   Regenerate client configuration if the interpreter moved, and refresh a
   project's hooks with the existing hooks install command if their interpreter
   path moved.

## Verify a Windows checkout rename

From the parent directory, back up the live project databases through SQLite
and check the registered linked worktrees with `git worktree list`. Preserve
the original scaffold under a separate name before moving the maintained
checkout. If the checkout move fails, restore the scaffold to its old path.

After moving the checkout, repair the existing links with `git worktree repair`
from the new root. Keep the old checkout path as a directory junction during
the transition so existing editable installs and hook paths still resolve.
Regenerate the project-bound MCP entry with the new absolute project path.
Use both the old and new endpoints to check that the main checkout and its
linked worktrees report the same database revision and session counts they
reported before the move.

## Use MCP for project work

From the repository you want to bind, generate a client configuration with
`moldarium mcp --config --project .` for Codex or append `--client agy` for
Antigravity. Add the generated entry to your client and reconnect. Existing
`agent-sync` MCP registrations can stay in use during the transition. Use a
project-specific client configuration or a distinct registration name for each
bound repository. The server opens the configured project and uses the same
database path as the CLI.

- Start with `project_status`, `event_list`, and `context`. Use
  `knowledge_search` to find evidence or decisions and `knowledge_get` to read
  a record by ID. Search tries the full query before ranking partial matches.
  When you include project Markdown, the result limit leaves room for both
  records and documents. Retrieved records list cited paths as supporting files.
- Use `session_start` with a stable session ID, and `event_publish` with a
  stable event idempotency key. Use `session_acknowledge` to advance the
  session cursor and `session_end` to close it.
- Use `knowledge_put` with the current record revision, or zero to create a
  record. Agent writes use the same rules as AgentSync. User acceptance,
  initialization, database migration, and hook setup use the CLI.
- A config generated without `--project` has read tools that take an explicit
  project path. Configure a bound server for writes or when using
  `AGENT_SYNC_DB`. Bind the server to the project that owns the override.

## Search across workspaces

Moldarium automatically announces an initialized workspace when you
initialize it, run a project command, start its bound MCP server, or import
a report there. It checks `~/.moldarium/workspaces.json` (under
`%USERPROFILE%\.moldarium` on Windows) and leaves an existing entry alone.
A workspace named `research` is registered as research by default. To set
the type explicitly, use `moldarium.workspace_type` in the workspace's
`.agent-sync/config.json` before its first announcement.

Check or change registration from the workspace:

```text
moldarium workspace registration
moldarium workspace registration --disable
moldarium workspace registration --enable
```

`--disable` removes the registry entry and saves `"auto_register": false`
under `"moldarium"` in the workspace config. This setting also excludes
the workspace from search if an older registry entry still exists.
`--enable` restores enrollment. Use `--project PATH` to target a different
workspace. Set `MOLDARIUM_AUTO_REGISTER=off` in a process environment to
disable that process's automatic announcements. Existing registry entries
remain searchable unless the relevant workspace opts out.

Manual entries still work. Use absolute local paths and forward slashes
or escaped backslashes in JSON.

```json
{
  "workspaces": [
    {"name": "Moldarium", "path": "C:/work/moldarium", "type": "project"},
    {"name": "Moldarium Research", "path": "C:/work/moldarium/Docs/research", "type": "research"}
  ]
}
```

Invoke the Moldarium MCP tool `search_registered_projects` with a `query`
and an optional `limit` (default 10, maximum 50). On an unbound server also
pass the current workspace path as `project`. The bound server takes it
from its configuration. The search covers only registered workspaces,
including the current one if it is listed. Its scope is separate from
ordinary project-local `knowledge_search`. Use a server without
`AGENT_SYNC_DB` for this tool.

Each hit includes a snippet, record ID, revision, status, review flag,
and `source` with the workspace name, absolute `project` locator,
`workspace_type` (`project` or `research`), and `scope`
(`this_project` or `other_project`). Open a hit with `knowledge_get` on a
server bound to the source, or use the locator with an unbound server.
Check that the current revision matches the search result before citing it.

Moldarium reads the registry on each call and queries each workspace's
local recall index or fallback, up to three active records per workspace.
It merges results by local rank, preferring the current workspace on
ties. Check `unavailable_workspaces` before treating an empty search as
complete. Disable registration to stop discovery. After moving a workspace,
Moldarium announces the new path the next time it opens the workspace, and
you can remove the stale path from the registry.

### Measure MCP usage

Moldarium logs every MCP tool call by default, across bound and unbound
servers, including blocking waits and calls rejected for invalid arguments.
For `search_registered_projects` and `knowledge_search` it also keeps the
query text. Set `MOLDARIUM_SEARCH_TELEMETRY=metrics` to collect query length
in place of text, or `MOLDARIUM_SEARCH_TELEMETRY=off` to disable logging. Unrecognized
values also disable logging. For Codex, set the override in the server
configuration and reconnect. Use your actual registration name if it differs.
Generated Codex registrations forward the shell setting through `env_vars`.

```toml
[mcp_servers.moldarium.env]
MOLDARIUM_SEARCH_TELEMETRY = "off"
```

The server stores rows in `~/.moldarium/search-telemetry.db` locally.
Callers can pass `caller_type` as `agent`, `human`, or `automation`.
Unattributed calls are `unknown`. The client name and version come from MCP
initialization when the client supplies them. These values are self-reported.

Each row includes UTC time, tool, MCP server mode, the self-reported caller
model, requested limit, elapsed milliseconds and outcome. Search rows add
counts for hits, research hits, hits from other workspaces, workspaces
searched and workspaces unavailable, and `query_kind` records a category
filter such as `category:procedure`. `workspace_id` is an opaque hash of the
workspace root, the same ID search results report, so usage can be grouped
by workspace without storing the path. `knowledge_put` rows record the
written record's `record_category` and `record_status`, never its text. A
failed call records `error_class`: the exception type and, for invalid
input, the field name, never the message. The store keeps the newest
200,000 rows; set `MOLDARIUM_TELEMETRY_MAX_ROWS` (at least 100) to change
that.
`response_bytes` counts the UTF-8 bytes of one copy of the tool's text
payload. `estimated_returned_tokens` is one token per four bytes, rounded
up. The actual model token count depends on the client and tokenizer.

Open the database with a SQLite client and start with:

```sql
SELECT caller_type, outcome, COUNT(*) AS calls,
       ROUND(AVG(duration_ms), 1) AS avg_ms,
       ROUND(AVG(estimated_returned_tokens), 1) AS avg_estimated_tokens,
       SUM(research_hits) AS research_hits
FROM search_calls
GROUP BY caller_type, outcome;
```

The telemetry store is separate from the workspaces' databases and stores
no result bodies, record text, error messages, source paths, project paths,
or session IDs. Query text
can contain sensitive information. To stop logging, set the override to
`off` and restart the MCP server. Close logging servers before removing the telemetry database.
On POSIX, the server restricts the telemetry file to its owner before writing.
If the store is unavailable, the call still returns its result and the
server writes a diagnostic to stderr. `moldarium ui` shows the totals by
tool, model, harness (MCP client), workspace, knowledge write and error
class. Rows logged before this change lack the workspace, write and error
fields.

## Mark superseded documents

Moldarium reads the status a document declares about itself (D41) and shows it
as `doc_status` in search hits, `document_read` and `document_list`. Any of
these forms works:

- a `Status:` line under the title, such as `Status: superseded by Docs/Frames-v2.md`;
- a YAML header with `status:` and optional `superseded_by:`;
- the first line of a `## Status` section, as in ADRs.

A status starting with `superseded`, `deprecated`, `obsolete`, `archived`,
`historical`, `rejected`, `withdrawn`, `abandoned` or `replaced` marks the
document `inactive`. It ranks lower in search and stays findable. Other
wording is displayed only.

`moldarium init` writes `Docs/WRITING-DOCS.md`, a guide to these conventions
and to writing sections that read well on their own, and adds a line to a new
`AGENTS.md` telling agents to read it before creating, replacing or
restructuring a document. Neither file is overwritten. For an existing
checkout, run `moldarium init` again to add the guide, then add this line to
`AGENTS.md`:

```markdown
- Before creating, replacing or restructuring a document in `Docs/`, read
  `Docs/WRITING-DOCS.md`.
```

Run `moldarium index` afterwards so the full-text index stores the statuses.

## Move project knowledge

Run `moldarium knowledge export` in the source workspace. Copy its
`.agent-sync/export/records.json` and the cited files, retaining their paths
relative to the project root. Initialize the destination, then run
`moldarium knowledge import PATH --as-user` there. Import requires an empty
knowledge store and treats the archive as trusted input.

Format 2 carries the original file fingerprints with each revision. An edited
or missing cited file still calls for review after import. Version 1 archives
remain readable and have no saved fingerprints. Use an updated Moldarium
installation to import a version 2 archive.

JSON transfers knowledge history. Use a SQLite-consistent backup when you
need the original event timeline, sessions, and other workspace state.

## Import a downloaded research report

Run `moldarium research import --web` and open the full localhost URL
printed in the terminal. Select a workspace, choose or drop the downloaded
file, then click **Import report**. The browser importer accepts files
up to 32 MiB. Press Ctrl+C in the terminal to stop it.

Both interfaces suggest registered research workspaces and an initialized
`Docs/research` workspace in the current project. Add `--project PATH`
when launching the browser importer to target a specific workspace.
Run `moldarium research import` without `--web` for the desktop window,
which also accepts pasted file paths and lets you browse to a workspace.

With the file and destination paths in hand, use the same importer directly:

```powershell
moldarium research import "C:\Downloads\Gemini report.md" --project "Docs/research"
```

The report is copied into `Docs/Reports/` inside the selected workspace.
UTF-8 Markdown and plain-text reports keep their original bytes and get a
`.md` extension for document search. The importer refreshes the workspace
index so a project-bound MCP connection can find them with
`knowledge_search` and `all_docs: true`. PDF and Word files are kept as
source files for later reference.

A second import of the same file reuses the saved copy. If the source
name is already used by a different report, rename the download and retry.
An index refresh error leaves the saved file in place. Retry the import to
refresh the index. The import itself adds a source document. Record and
review a conclusion separately when you want it to become project knowledge.

## Research workspace

Open the [research workspace](research/README.md) to find conclusions you can
reuse across coding sessions. For example, the workspace's
`research.export-evidence-portability` tracks the original export limitation
and its fix in format 2. [Original pilot](research/export-evidence-pilot.md) ·
[Format 2 verification](research/export-evidence-v2.md)
