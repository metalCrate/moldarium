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

## Research workspace

Open the [research workspace](research/README.md) to find conclusions you can
reuse across coding sessions. For example, the workspace's
`research.export-evidence-portability` tracks the original export limitation
and its fix in format 2. [Original pilot](research/export-evidence-pilot.md) ·
[Format 2 verification](research/export-evidence-v2.md)
