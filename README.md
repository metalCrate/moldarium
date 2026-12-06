# AgentSync

Local-first project knowledge and synchronization for coding agents: events,
knowledge records and change detection shared between local sessions through
a SQLite database in your project. AgentSync itself is fully local — no
network, no LLM calls. Delegation hands work to Claude Code, which talks to
the provider you configure.

## Requirements and installation

Python 3.11+ (standard library only); Claude Code (`claude`) on PATH for hooks
and delegation. Windows and POSIX, including paths with spaces and non-ASCII.

```
pip install .        # or: pip install -e .
agent-sync init      # inside your project
agent-sync hooks install     # merge into .claude/settings.local.json
```

Hooks inject the knowledge snapshot, track edits and detect external changes;
they never break a session (every failure exits 0 and is logged).
`agent-sync hooks uninstall` removes them. `agent-sync guide` documents all
commands.

## Quick start

```
agent-sync start             # choose the main model and settings
agent-sync start --resume    # continue where you left off
```

For models other than Claude, set up the provider key first.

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

## Delegation

```
agent-sync delegate --list
agent-sync delegate --task Docs/Tasks/TASK-007.md --model qwen4-max
agent-sync skill install     # .claude/skills/agent-sync-delegate/SKILL.md
```

`delegate` checks model, task file, key and `claude` before opening anything.
On Windows it opens a new console with an interactive Claude Code session
against the provider and returns at once; the window stays open until Enter
after Claude exits. Elsewhere it prints the `--here` command to run.
`--project DIR` selects the project (default: the AgentSync root, else cwd);
the task must be a file inside it. Launching is not completion: review the
handoff and the diff. Delegated sessions cannot delegate again.

`agent-sync wait ID` blocks until the delegated agent reports with
`agent-sync finish` or its session ends. Run as a background command in Claude
Code, it wakes the delegating session. `finish` is the only command that a
delegated session may run without a permission prompt.

## Codex and other local agents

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

Tools: `list_models`, `delegate` (project, task, model) and `wait` (project,
delegation). They apply the same checks as the command line. `delegate` is
marked as destructive and open-world so that Codex asks you first; whether it
asks depends on your Codex approval settings.

Codex passes only a few environment variables to MCP servers. `env_vars` in the
table forwards, by name, each provider's key variable and
`CLAUDE_CODE_GIT_BASH_PATH` and `AGENT_SYNC_DELEGATED` (keeps delegated sessions
from delegating through Codex); print it again after adding a provider. The
delegated window gets only the environment that the server has.

Limits:

- On Windows the delegated window may close when Codex exits.
- On POSIX nothing is started: you run the returned command in a terminal by
  hand.

## Main session

`agent-sync start` runs Claude Code in your terminal. It asks for the model,
permission mode and effort; Enter keeps the values of your last session in this
project. To skip the questions:

```
agent-sync start --model qwen4-max --permission-mode plan --effort high
```

A main session may delegate to any model, including your normal Claude
(`opus` or `sonnet`, using your Claude login). Other providers may not support
every effort level or the `auto` permission mode.

`agent-sync start --resume` continues the last main session of this project
with the settings it was started with. Options you add override them, but a
conversation cannot move to another provider. Changes made inside Claude Code,
such as `/model`, are not remembered. With the hooks installed, `/clear` and
`/resume` are followed. Settings are stored in `~/.agent-sync/sessions`.

## Session limit

At most 3 `qwencloud` sessions run at once, main sessions included, across all
projects. Further ones wait for a free place. To match your plan, put this into
`~/.agent-sync/providers.json` (`null` means no limit):

```json
{"schema_version": 1, "max_sessions": {"qwencloud": 2}}
```

Only sessions started by `agent-sync` are counted.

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
