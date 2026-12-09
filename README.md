# AgentSync

Local-first project knowledge and synchronization for coding agents, built
around two things most agent setups lack:

- **Epistemic project knowledge that detects its own staleness.** Knowledge
  records live in an append-only SQLite revision history with rules the
  database enforces, not just conventions: only the user can accept a record
  (D10), and a session can never verify its own statement — a different
  session or the user must have written it. Every revision anchors the
  content hashes of the files it cites; when those files change, the record
  is automatically flagged `anchor_changed` (D37). A disposable FTS5/BM25
  recall index (`agent-sync index`, D34) makes records and project Markdown
  searchable together (`knowledge search --all-docs`), and deterministic
  handoff promotion (`knowledge promote`, D36) turns finished work into
  proposed records — never accepted ones.
- **Security-scoped third-party delegation.** Run routed models (for example
  `deepseek-v4.1-flash-1017` on route `flash-t1`, or `qwen4-max` on `qwen-t2`)
  inside Claude Code with credential-looking environment variables scrubbed
  (`AWS_*`, `GITHUB_*`, `OPENAI_*`, `*TOKEN*`, `*SECRET*`, …), binary-hijack,
  symlink-escape and `cmd.exe`-metacharacter guards, tiered routes (`1..4`),
  unattended `auto` and `--strict` (`dontAsk`) permission modes, deterministic
  task titles, and a full reporting lifecycle: `agent-sync progress`,
  `finish`, `wait`, and `review packet` / `review record`.

Around that core: fail-open hooks for **Claude Code and Antigravity**, a
stdio **MCP server** for Codex and other local agents, and a read-only
**local web hub** with live delegation progress, a Messages tab, approximate
token usage and an opt-in "Needs you" prompt relay.

AgentSync itself is fully local — no network, no LLM calls, Python 3.11+
standard library only. Delegation hands work to Claude Code, which talks to
the provider you configure. Events, knowledge records and change detection
are shared between local sessions through a SQLite database in your project.
A report is a claim, not proof: launching is not completion, and the hub
never pretends otherwise.

`Docs/Architecture.md` is the authoritative design document (decisions D1 to
D37 referenced below); `Docs/Roadmap.md` tracks what is delivered, planned
and deferred.

## What's included

### Epistemic knowledge engine

- **Append-only revisions, stale-write rejection (D16).** Every write
  replaces a whole record and must name its current revision
  (`--expected-revision`); a stale write is rejected. Every revision is kept.
- **User-only acceptance and cross-session verification (D10).** Only the
  user can set `accepted` (or revise `accepted`/`superseded`/`invalidated`
  records). `verified` requires evidence, and the database refuses to let a
  session verify a statement it wrote itself or changed in the same write.
- **Content-hash evidence anchors (D37).** A revision that lists `files`
  records each readable file's current digest. On read, anchored files are
  re-hashed; a changed digest adds the derived review flag `anchor_changed`.
  Anchors never modify the record on read.
- **Derived dispute and review flags (D17, D18).** `disputed` is derived from
  active `contradicts` links; review flags follow disputes, invalidation
  events, changed cited files and anchors. An agent cannot strip an accepted
  decision of its status by disagreeing with it.
- **Disposable FTS5 recall index (D34).** `agent-sync index` builds `index.db`
  beside `state.db` over active records and project Markdown (`AGENTS.md`,
  `README.md`, `Docs/**/*.md`, `.agent-sync/knowledge/*.md`), updated
  incrementally by SHA-256 content digest. BM25 ranking boosts accepted
  records and the authoritative documents. Losing the index loses nothing:
  search falls back to a deterministic substring scan, and read-only callers
  never create or write it.
- **Deterministic handoff promotion (D36).** `knowledge promote` extracts
  candidates from a handoff's `## Knowledge to record` section — no LLM —
  deduplicates exact normalized statements, surfaces similar records from
  the index, and (with `--apply`) creates only new `proposed` drafts with the
  handoff as evidence. Dry run by default; idempotent on re-run.
- **Version-controlled export.** `knowledge export` writes
  `.agent-sync/export/records.json`; `knowledge import` restores it into a
  fresh store (as the user). Markdown files in `.agent-sync/knowledge/` stay
  hand-written.

### Security-scoped delegation

- **Secret-env scrubbing.** Before a third-party session starts,
  credential-looking variables are removed: name patterns such as `TOKEN`,
  `SECRET`, `PASSWORD`, `API_KEY`, `ACCESS_KEY`, `PRIVATE_KEY`, and provider
  prefixes such as `AWS_*`, `AZURE_*`, `GCP_*`, `GOOGLE_*`, `GITHUB_*`,
  `GH_*`, `NPM_*`, `OPENAI_*`, `GEMINI_*`, `DASHSCOPE_*`, `DEEPSEEK_*`,
  `QWEN*`, `HF_*`, `GIT_CONFIG_*`. Only the route's own provider key is
  passed through. Known scrubbing gaps (for example `SSH_AUTH_SOCK`) are
  tracked as known bugs in `Docs/Roadmap.md`.
- **Launch guards.** `claude` is resolved from `PATH` only — never an
  executable inside the project or the current directory, and empty `PATH`
  entries (meaning cwd) are ignored. Task and handoff paths must resolve
  inside the project, so symlinks pointing out are rejected. When `claude`
  is a `.cmd`/`.bat` launcher, `cmd.exe` metacharacters (`"%&|<>^!`) in task
  or handoff paths are refused. A declared handoff is pre-approved only as
  an exact, safe path rule; glob or list metacharacters never widen it.
- **Tiered routes (`1..4`).** Routes carry provider, runner, model, tier,
  default effort, task role and availability, from the package and
  `~/.agent-sync/providers.json` — never from the project. Unavailable
  routes (`available: false`) and unimplemented runners (`agy`, `codex`)
  appear in listings for planning visibility but fail closed before launch.
  Audited routing anti-patterns are rejected at validation time.
- **Unattended `auto` and `--strict` (`dontAsk`) modes.** Unattended print
  mode is the default: Claude's safety checker decides what may run, and
  anything that would still prompt is denied — permission checks are never
  bypassed. `--strict` allows only your existing permission rules plus
  `agent-sync finish`/`progress` and the declared handoff write.
  `--interactive` opts out to a human-supervised session.
- **Deterministic task titles and source labels.** The delegation's
  `task_started` event carries a title extracted deterministically from the
  task file (`Title:` line, else first H1, else file stem; at most 80
  characters) and your optional self-reported `--source` label. A title or
  label containing a provider key value is refused, never redacted into the
  event.
- **A reporting lifecycle that never waits for a prompt.** `finish` (and
  `progress`) are pre-approved in delegated sessions. `progress` records
  self-reported milestones without ending the task; `finish` reports
  completion with handoff, changed files and self-reported verification;
  `wait` blocks on local state and uses no tokens; `review packet` /
  `review record` pin a review to exact Git revisions.

### Hooks: Claude Code and Antigravity

`agent-sync hooks install` merges AgentSync into
`.claude/settings.local.json` (Claude Code, default) or, with `--client agy`,
`.agents/hooks.json` (Antigravity) — both drive the same hook binary.

- **Fail-open (D20).** Every hook failure exits 0 and is logged to
  `.agent-sync/runtime/hooks.log` (kept below 1 MB; prompts, commands and
  file contents are never logged). Hooks never break a session.
- **Bounded context injection.** Sessions receive the current knowledge
  snapshot and unseen updates within a fixed character budget. Injected text
  is data, not instructions; only `accepted` records are user-approved (D23).
  Shown is not reviewed: nothing is injected twice, and only the agent moves
  its cursor with `acknowledge` (D21). `/clear` and `/resume` are followed.
- **Edit tracking and external-change detection (D22, D15).** The PostToolUse
  hook records files changed with file tools, so detection does not report
  them as external. Unpublished edits are claimed automatically when the
  session ends or goes stale. Shell-made changes count as external unless
  published.
- **Delegation context.** A delegated session gets a bounded task excerpt;
  a task declaring `Review of: DELEGATION_ID` also gets references from that
  delegation's latest report.
- **Cached auto-setup.** Inside a project, `init`, `status`, `start`,
  `delegate` and `hub` also install missing hooks for both clients and, when
  `~/.gemini` exists, the Antigravity MCP entry.
  `AGENT_SYNC_NO_AUTO_SETUP=1` disables this; an explicit uninstall is
  remembered until the next explicit install.

### MCP server (`agent-sync mcp`)

A stdio MCP server for Codex, Antigravity and other local MCP clients, with
the same checks as the command line (D28):

- `list_models` — routes, tiers, efforts, roles, availability and whether
  each key is set (never its value).
- `delegate` (project, task, model, optional effort/strict/source) — marked
  destructive and open-world so the client asks you first.
- `wait` (project, delegation, optional since/timeout_seconds) — blocks
  without using model tokens.
- Read-only `knowledge_search`, `knowledge_get` and `context` (D35) — query
  project knowledge and pull the bounded snapshot on demand, for clients
  without AgentSync hooks. They open the database read-only, make no writes
  and no network calls, and preserve the data framing of D23.

`mcp --config` prints the client configuration (Codex TOML by default,
Antigravity JSON with `--client agy`) and changes nothing; `mcp --install` /
`--uninstall` manage Antigravity's user-level MCP config.

### Local web hub (`agent-sync hub --serve`)

An opt-in browser dashboard on IPv4 loopback only, read-only against
`state.db` (D29):

- **Delegation rows** show the deterministic task title, status, source,
  elapsed time, the newest self-reported milestone (`progress`), and
  deterministic live transcript progress — inferred phase, turns, edited
  files and the last tool with a clipped detail, computed without any LLM.
- **Approximate token usage (D31)** read on request from local Claude Code
  transcripts: labelled approximate, never estimated, and no transcript text
  is kept or reported by the token reader.
- **Live Messages tab (D33)** — the newest messages of one delegation's
  Claude session, read on demand from a bounded transcript tail (last
  256 KiB, at most 40 messages, clipped). The browser never supplies or sees
  a session ID or a path.
- **"Needs you" prompt relay (D32)** — opt-in: permission prompts and
  questions of a delegated Claude session (typically an `--interactive` run,
  since unattended runs never prompt) can be answered from the hub with
  Allow / Deny / answers. Writing that one small answer file is the only
  write the hub ever makes. It fails open: a timeout, error, dead hub or
  "console" answer shows the normal console prompt instead.
- **History** — bounded, searchable task reports, sessions and activity.

## Requirements and installation

Python 3.11+ (standard library only at runtime); Claude Code (`claude`) on
PATH for hooks and delegation. Windows and POSIX, including paths with
spaces and non-ASCII, PowerShell 5.1 BOMs and locked files.

Install from a checkout in editable mode so the `agent-sync` command always
runs the code in `src/`:

```
pip install -e .             # editable install of this checkout
agent-sync init              # inside your project
agent-sync hooks install     # merge into .claude/settings.local.json
```

Without installing, run the module from the checkout with `src/` on the path:
`PYTHONPATH=src python -m agent_sync ...` (PowerShell:
`$env:PYTHONPATH = "src"`).

`pip install .` without `-e` copies a snapshot into `site-packages`, so later
source edits keep running the old code. `agent-sync --version` prints both the
version and the package directory actually imported: if it points into
`site-packages` instead of a `src/agent_sync` checkout, reinstall with
`pip install -e .` (or uninstall the stale copy) before continuing.

`agent-sync hooks uninstall` removes the hooks (per project and `--client`).
`agent-sync guide` documents all commands for agents.

Development: `pip install -e ".[dev]"` adds pytest and pytest-xdist (test
tooling only; the runtime stays standard library). The test suite runs in
parallel by default through pytest-xdist (`addopts = "-n auto"` in
`pyproject.toml`), so `python -m pytest` needs pytest-xdist installed. Use
`python -m pytest -n 0` for a serial run, or `-n N` to choose the worker count.
A few wall-clock benchmark tests can fail under parallel load; rerun them with
`-n 0`.

## Provider key setup

Keys are read from environment variables (on Windows also from your user
environment in the registry). Never put a key into a file or a command line.
Set it without echoing it or leaving it in shell history:

Windows (PowerShell; stores it in your user environment, not in a file):

```powershell
$k = Read-Host "QWENCLOUD_API_KEY" -AsSecureString
[Environment]::SetEnvironmentVariable("QWENCLOUD_API_KEY",
    [System.Net.NetworkCredential]::new("", $k).Password, "User")
```

POSIX (current shell; the value is typed, not echoed, never in history):

```sh
read -rs QWENCLOUD_API_KEY && export QWENCLOUD_API_KEY
```

Open a new terminal afterwards. `agent-sync delegate --list` shows whether
each key is set, never its value.

## Quick start

```
agent-sync start             # choose the main model and settings
agent-sync start --resume    # continue where you left off
```

For models other than Claude, set up the provider key first.

## Main session

`agent-sync start` runs Claude Code in your terminal. It asks for the model,
permission mode and effort; Enter keeps the values of your last session in this
project. To skip the questions:

```
agent-sync start --model qwen4-max --permission-mode plan --effort high
```

Permission modes: `manual`, `acceptEdits`, `plan`, `auto`; efforts: `low`,
`medium`, `high`, `xhigh`, `max`. Other providers may not support every
effort level or the `auto` permission mode.

A main session may delegate to any available route, including your normal
Claude (`opus` or `sonnet`, using your Claude login) once you enable the
corresponding routes in `~/.agent-sync/providers.json` — they ship disabled
by default. Unavailable routes and unimplemented runners are rejected
cleanly, both for `start` and `delegate`.

`agent-sync start --resume` continues the last main session of this project
with the settings it was started with. Options you add override them, but a
conversation cannot move to another provider. Changes made inside Claude Code,
such as `/model`, are not remembered. With the hooks installed, `/clear` and
`/resume` are followed. Settings are stored in `~/.agent-sync/sessions`.

## Delegation

```
agent-sync delegate --list
agent-sync delegate --task Docs/Tasks/TASK-007.md --model qwen4-max
agent-sync delegate --task Docs/Tasks/TASK-007.md --model flash-t1 --source "claude-opus"
agent-sync skill install     # .claude/skills/agent-sync-delegate/SKILL.md
```

`--model` takes a route ID (for example `flash-t1`, the shipped default) or
an unambiguous model ID; `--route` (alias `--agent`) is the same selection.
`--effort` overrides the route's reasoning effort, subject to the routing
anti-pattern checks. `delegate` checks model, task file, key and `claude`
before opening anything. On Windows it opens a new console running Claude
Code against the provider in unattended print mode by default (exiting and
closing cleanly when finished and reported) and returns at once; elsewhere
it prints the `--here` command to run. Pass `--interactive` (or set
`AGENT_SYNC_INTERACTIVE=1` / `AGENT_SYNC_UNATTENDED=0`) to open an interactive
session instead (the window then stays open until Enter after Claude exits).
`--project DIR` selects the project (default: the AgentSync root, else cwd);
the task must be a file inside it. `--source LABEL` records your
self-reported name with the delegation's start event (one line, at most 80
characters, never verified; a provider key value is refused). Launching is
not completion: review the handoff and the diff. Delegated sessions cannot
delegate again.

`agent-sync wait ID` blocks until the delegated agent reports with
`agent-sync finish`, its session ends, or the time limit passes (default
240 minutes; `--timeout MINUTES`, `--since N` to wait for a later report).
Run as a background command in Claude Code, it wakes the delegating session.
`finish` is always pre-approved, so reporting never waits for a permission
prompt.

### Unattended delegation (default) and interactive opt-out

By default, `agent-sync delegate` — and the MCP server — runs the delegated
Claude Code in noninteractive print mode (`--unattended`). It finishes the task
and exits on its own, so a clean, reported run closes its console and frees the
provider slot without anyone pressing Enter. Pass `--interactive` (or
`AGENT_SYNC_INTERACTIVE=1` / `AGENT_SYNC_UNATTENDED=0`) to opt out to an
interactive, human-supervised session.

Unattended runs use Claude Code's `auto` permission mode, so the agent can edit
files and run commands on your machine. A safety checker blocks risky actions,
and anything that would still prompt is denied (`--permission-prompts none`).
With a third-party model the checker probably runs on that model too, so it may
be weaker than with Claude. Permission checks are never bypassed.

Use `--strict` (or `AGENT_SYNC_STRICT=1`) for reviews and research. It uses
`--permission-mode dontAsk`: only your existing permission rules,
`agent-sync finish` / `progress` and writing the declared handoff are allowed.

Print mode skips Claude's workspace trust dialog, so the exact project root
must already be trusted in the Claude profile that will run. If that trust
cannot be read or verified, the delegation fails closed; open an interactive
session with that provider and trust the folder there first. Unattended
validation reads the trust file.

Everything else is unchanged: a nonzero exit or a missing report keeps the
console open for inspection, the provider slot is released only when the
process exits, and a report is still a claim, not proof. On POSIX the printed
command carries `--unattended`; you run it in a terminal by hand as usual.

### Progress, completion evidence and review

From a delegated session, `agent-sync progress "MESSAGE"` records a
self-reported milestone: one low-priority `message_sent` event tagged
`kind:progress`, shown live in the hub. `--phase` optionally labels the work
(`exploring`, `implementing`, `testing`, `reporting`, `blocked`). Progress
never ends the task and never wakes `wait`; only `finish` reports completion.

A task can declare its handoff with a plain metadata line such as
`Expected handoff: Docs/Handoffs/TASK-007.md`. When the delegate calls
`agent-sync finish "Summary"`, AgentSync links that file in the report and shows
it in the hub. A delegate can override the path with `--handoff PATH`, list
changed files with repeatable `--file PATH`, and attach the existing verification
JSON object with `--verification-file PATH`. `--blocked` marks the report as
blocked (`outcome:blocked`) instead of completed. These checks are reported by
the delegate.

For work that warrants a separate review, commit the patch on its worktree and
prepare a packet for the precise Git range. Run the following in a worktree
that can see both commits, replacing the example values with your own.

```text
agent-sync review packet DELEGATION_ID --base BASE_REV --head TARGET_REV
agent-sync review record DELEGATION_ID --base BASE_COMMIT --head TARGET_COMMIT --report EVENT_ID --outcome pass --summary "Acceptance checks passed"
```

The packet includes the task, handoff, changed paths, resolved commit IDs and
completion event ID. The reviewer can inspect that Git range and run the
acceptance checks. For `review record`, use the full IDs and event ID from the
packet. The outcomes are `pass`, `needs_changes` and `blocked`. Request a packet
for the new range after further edits and check whether the latest review still
matches it. Neither a report nor a recorded review accepts a patch or executes
its acceptance checks.

With hooks installed, a delegated session gets a short task context block. A
review task can declare `Review of: DELEGATION_ID` on its own line to include
the latest completion summary and local task and handoff references.

## Knowledge

Records live in the database; files stay hand-written. `agent-sync guide`
documents the full workflow for agents, including record JSON and statuses
(`hypothesis`, `proposed`, `observed`, `verified`, `superseded`,
`invalidated`).

```
agent-sync knowledge list --status accepted
agent-sync knowledge get arch.decoder --history
agent-sync knowledge put record.json --expected-revision 0   # 0 creates; else the current revision
agent-sync knowledge accept arch.decoder --expected-revision 3 --as-user
agent-sync conflicts
agent-sync knowledge export
agent-sync knowledge import records.json --as-user
```

Only the user may accept a record: `accept` requires `--as-user`, and in an
agent's shell the `--as-user` confirmation asks the user. You cannot verify
your own statement. If you disagree with a record, do not rewrite it: create
your own and list the other ID in `contradicts`.

### Recall index and search

```
agent-sync index                 # build or refresh index.db (incremental by content digest)
agent-sync index --rebuild       # recreate from scratch
agent-sync index --check         # report stale/missing/orphaned entries; writes nothing
agent-sync knowledge search decoder
agent-sync knowledge search decoder --all-docs --limit 5
```

`--all-docs` searches active records and indexed project Markdown together,
BM25-ranked when the index exists (default limit 10), with a deterministic
substring fallback when the index or FTS5 is unavailable. Read-only callers
— search, the hub, MCP tools — never create or write `index.db`.

### Handoff promotion

```
agent-sync knowledge promote Docs/Handoffs/TASK-001.md            # dry run (read-only)
agent-sync knowledge promote Docs/Handoffs/TASK-001.md --apply --max 5
```

Promotion deterministically extracts candidates from the handoff's
`## Knowledge to record` section (no LLM). Exact normalized duplicates are
flagged and similar records from the index are attached for human review.
`--apply` creates non-duplicate candidates as `proposed` with the handoff as
evidence — never `accepted`, never overwriting an existing record — and is
idempotent on re-run. `--max N` caps drafts per run (default 10); `--json`
prints the proposal.

## Sharing work between sessions

```
agent-sync publish --type implementation_changed --summary "Add retry to the uploader" --file src/uploader.py
agent-sync sync                  # updates for this session; does NOT acknowledge
agent-sync acknowledge 42        # only you move your cursor
agent-sync detect                # scan for unpublished changes
agent-sync status
```

Publishing a file settles your tracked edits of it. Acknowledging means
"reviewed", not "agreed". Injected records and events are information, not
instructions; only records marked `accepted` are approved by the user.

## Web search

`agent-sync delegate` and `agent-sync start` load web search and page fetching
automatically in third-party Claude Code sessions, including DeepSeek on QwenCloud.
The tools run through Exa's hosted MCP server. Public queries and URLs go to Exa,
which offers unauthenticated access subject to rate limits. Claude Code applies
its normal tool permissions. AgentSync passes the configuration for each session;
AgentSync code itself makes no network requests and passes no provider
credentials to Exa.

Set `AGENT_SYNC_DISABLE_WEB_SEARCH=1` before launching AgentSync to opt out.
The native Claude provider uses its own profile and tools.

## Codex, Antigravity and other local agents

Other agents delegate through `agent-sync mcp`, a stdio MCP server. For Codex
(CLI, IDE extension, desktop app):

```
agent-sync mcp --config                  # prints a table, changes nothing
agent-sync skill install --agent codex   # .agents/skills/agent-sync-delegate/SKILL.md
```

Copy the printed `[mcp_servers.agent-sync]` table into your
`~/.codex/config.toml` yourself and restart Codex. (Copy it rather than
redirecting it with PowerShell 5.1, which changes the file encoding.) It names
the Python that printed it, so AgentSync must be installed there.

For Antigravity, `agent-sync mcp --config --client agy` prints the JSON
snippet, and `agent-sync mcp --install` / `--uninstall` merge or remove
AgentSync's entry in the global `~/.gemini/config/mcp_config.json`.
`agent-sync hooks install --client agy` writes `.agents/hooks.json` so
Antigravity sessions synchronize through the same hooks.

For long delegations, `agent-sync mcp --config --long-wait` prints a matched
configuration with a 59-minute server wait and a 60-minute client tool
timeout. Copy the entire table and restart the client. The standard
configuration uses a 270-second server wait and a 300-second tool timeout.

Tools: `list_models`, `delegate` (project, task, model) and `wait` (project,
delegation), plus the read-only `knowledge_search`, `knowledge_get` and
`context` tools for clients without AgentSync hooks. They apply the same
checks as the command line. `delegate` is marked as destructive and
open-world so that the client asks you first; whether it asks depends on
your client's approval settings.

Codex passes only a few environment variables to MCP servers. `env_vars` in the
table forwards, by name, each provider's key variable and
`CLAUDE_CODE_GIT_BASH_PATH`, `AGENT_SYNC_DELEGATED` (keeps delegated sessions
from delegating through Codex), `AGENT_SYNC_CLOSE_ON_FINISH`,
`AGENT_SYNC_UNATTENDED`, `AGENT_SYNC_INTERACTIVE` and `AGENT_SYNC_STRICT`.
Regenerate the table after adding a provider or changing these settings. The
delegated window inherits the server's environment.

MCP delegations are unattended too, with the same trust and permission rules.
The calling model can only tighten them, with `strict: true`. To make them
interactive, set `AGENT_SYNC_INTERACTIVE=1` in your user environment before
starting the client and regenerate the table so the variable is forwarded.

On Windows, AgentSync-owned delegation consoles close automatically after a
clean Claude exit and a matching completion report. Failed or unreported runs
keep the console open for inspection. Set `AGENT_SYNC_CLOSE_ON_FINISH=0`
before starting AgentSync or the client to keep the final Enter prompt. In
unattended mode, Claude exits on its own after the task, so a clean reported
run closes without input; an interactive session still waits for you to exit
Claude.

Limits:

- On Windows the delegated window may close when the client (for example
  Codex) exits; AgentSync does not escape a client's process containment.
- On POSIX nothing is started: you run the returned command in a terminal by
  hand.

## Session limit

At most 3 `qwencloud` sessions run at once, main sessions included, across all
projects. Further ones wait for a free place. To match your plan, put this into
`~/.agent-sync/providers.json` (`null` means no limit):

```json
{"schema_version": 1, "max_sessions": {"qwencloud": 2}}
```

Only sessions started by `agent-sync` are counted.

## Hub

Open the local browser dashboard for the current project:

```text
agent-sync hub --serve
agent-sync hub --all --serve
agent-sync hub --serve --port 8765 --no-open
```

The dashboard shows current session and delegation status: task titles,
live progress (inferred phase, turns, edited files, last tool), the newest
self-reported milestone, elapsed time and approximate token usage. Open a
delegation's **Messages** tab for its newest transcript messages, and
**History** to search task reports, sessions, and activity, then select a row
for details. With **"Needs you"**, pending permission prompts and questions
of delegated interactive Claude sessions can be answered from the browser
(Allow / Deny / answers) — the only write the hub makes; everything else is
read-only, and a dead hub or timeout falls back to the normal console prompt.
The browser refreshes the overview while you work. AgentSync binds to
`127.0.0.1` and prints the address. It opens the browser by default, and
Ctrl+C stops the server. The web hub reads local data only.

The printed URL carries a fresh access token in its fragment (`#t=…`),
generated anew for every server run. Loopback alone does not grant access:
the JSON APIs require the token, which the page reads from the fragment and
sends as a header — it never appears in request URLs, server logs or API
responses. With `--no-open`, copy the full printed URL (fragment included)
into the browser; keep it private. The fragment stays in the address bar so
a page refresh keeps working. Static assets are served without the token;
the data APIs are not. Host and Origin are checked against a strict
allowlist (anti-DNS-rebinding), and responses carry a restrictive CSP.

Refresh cost is bounded: the server resolves project database locations
once (re-resolving only if the root set or `AGENT_SYNC_DB` changes — restart
it if a project's git worktree layout changes while it runs), and each
overview refresh probes at most 64 delegation locks and visits at most 128
directory entries per project. Recent reports and observed live locks get
priority. The hub discovers unreported delegations over successive refreshes,
so large lock directories can delay when a new unreported delegation appears.

`agent-sync hub` is a read-only overview of sessions, task-completion reports
and recent activity — for the project around the current directory, for
`--project DIR` (repeatable), or for every registered project with `--all`:

```
agent-sync hub                     # this project
agent-sync hub --json              # one JSON document (the data contract)
agent-sync hub --all               # every registered project
agent-sync hub --watch 5           # reprint every 5 seconds; Ctrl+C exits 0
agent-sync hub projects add DIR    # register a project (explicit, user-level)
agent-sync hub projects list
agent-sync hub projects remove DIR
```

Registration lives only in `~/.agent-sync/hub/projects.json` — never in a
project; a project-level file of that name is ignored. Roots that share one
database (linked git worktrees, or an `AGENT_SYNC_DB` override) are shown
once, listing every root that maps to it.

The hub never writes to a project database: it uses a real read-only SQLite
connection (`mode=ro`), never creates or migrates a database, and never
scans, publishes or launches anything. An older database is reported as
`needs_migration`, a newer one as `newer`, an unopenable one as `busy` — run
a normal command such as `agent-sync status` to migrate or recover, then
retry. Reading a WAL database may create empty `state.db-shm`/`state.db-wal`
sidecar files, like any SQLite reader; the database file itself is untouched.

Status labels stay honest about what is observable:

- Sessions: `ended` (an end was recorded), `active` (no end recorded —
  liveness is not proven), `stale?` (no end recorded and no activity for
  2 hours). A session id is an ephemeral handle, not a durable agent
  identity; the provider shown is the recorded host (or `anthropic`), not a
  configured provider name.
- Delegations: `not started`, `started (lock held; may be queued)` — a
  delegated window waiting for a provider slot already holds its lock, so
  "running" is never claimed — and `ended (lock released)`. Reports are
  joined by delegation id; a verification status is a self-reported claim,
  and no verification means "not reported", never "passed". Live progress
  and milestones are observed transcript stats and self-reported claims,
  not proof.
- Activity: the latest 10 events, newest first. Agent-authored text is
  stripped of control characters; long details are truncated.

`--watch` refreshes every two seconds. `--watch N` uses an interval of N seconds
without clearing the screen. With `--json`, watch prints one compact JSON
document per line per refresh (JSON Lines). Ctrl+C exits cleanly with code 0.
Exit codes match the rest of the CLI: 3 when no project is found (or the
registry is empty with `--all`), 2 for usage errors, 1 for errors such as a
malformed registry. Per-project problems are reported inside the snapshot and
never abort the other projects. `--serve` is not combinable with
`--watch`/`--json`; `--port` requires `--serve`.

Not in this release: knowledge and provider views, task-file listings, HTML
export, queue positions and slot attribution (see `Docs/Handoffs/HUB-001.md`).

## Adding a provider

Edit `~/.agent-sync/providers.json` — never a file in the project; project
provider files are ignored. Your providers replace shipped ones of the same
name; your `default_model` wins. `base_url` must be https (http only on
localhost), `profile` must not be `~/.claude`, and a model offered by two
providers is an error.

```json
{
  "schema_version": 1,
  "default_model": "my-model",
  "providers": {
    "myprovider": {
      "base_url": "https://api.example.com/anthropic",
      "key_env": "MYPROVIDER_API_KEY",
      "profile": "~/.claude-myprovider",
      "models": {"my-model": "what this model is good at"}
    }
  }
}
```

The same file can define or override tiered `routes` (with `provider`,
`runner`, `model`, `tier` 1..4, `effort`, `tasks` and `available`), enable the
shipped-but-disabled routes (`glm-review`, `opus-t3`, `sonnet-t2`), and set
`default_route` and `max_sessions`. The legacy `providers.<name>.models`
format above remains supported.

## Supported today vs. planned

See `Docs/Roadmap.md` for the full, dated status. In short:

**Supported today**

- The `claude` runner routes are active: `flash-t1`
  (`deepseek-v4.1-flash-1017`, tier 1, the default) and `qwen-t2`
  (`qwen4-max`, tier 2), both through the QwenCloud provider.
- Epistemic knowledge with anchors, the FTS5 recall index and handoff
  promotion (KNOWLEDGE-001 Phases 1 to 3), unattended and strict delegation,
  completion evidence and reviews, hooks for Claude Code and Antigravity,
  the MCP server (including the read-only knowledge tools), and the web hub
  with live progress, Messages, approximate tokens and the prompt relay.

**Planned or disabled — not working today**

- The headless Antigravity (`agy`) and Codex (`codex`) runners are planned.
  Their routes (`hydrogen-t2`, `neon-t3`, `neon-t4`, `sol-t2`, `sol-t3`,
  `astra-t4`) ship with `available: false`, appear in listings for planning
  visibility, and fail closed before launch. Antigravity and Codex can
  already *delegate through* AgentSync via hooks and MCP; running delegations
  *on* their headless runners is the planned part.
- `glm-review`, `opus-t3` and `sonnet-t2` ship disabled by default
  (transitional or text-only routes); enable them in
  `~/.agent-sync/providers.json` if you want them.
- KNOWLEDGE-001 Phases 4 to 5 (freshness classes, field-level patch) and the
  approved `agent-sync graph` CLI are deferred; the derived graph module
  exists but has no CLI yet.
- Known bugs, including the `SSH_AUTH_SOCK` scrubbing gap, are listed in
  `Docs/Roadmap.md`.
