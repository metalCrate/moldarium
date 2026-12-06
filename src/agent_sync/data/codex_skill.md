---
name: agent-sync-delegate
description: Delegate bounded implementation, testing, repository exploration and independent review tasks to external coding agents through the agent-sync MCP server.
---

# External agent delegation

You remain the primary architect and integration agent.

## Requirement: the MCP server

Use the tools `list_models`, `delegate` and `wait` of the `agent-sync` MCP
server. Do not run `agent-sync delegate` or `agent-sync wait` in the shell
instead: the shell sandbox can block the new window and the network access of
the delegated agent. If the tools are not available, tell the user to add the
output of `agent-sync mcp --config` to `~/.codex/config.toml` and to restart
Codex.

Every `project` argument is the absolute path of the project directory.

## Available models

Call `list_models` to see the models, their roles, the default model and
whether each provider key is configured. Select a model by its listed role;
when no role fits better, use the default. `delegate` always needs the model.

Suggest a review by `opus` before accepting substantial work. It uses the
user's Claude subscription.

Providers have session limits. If one is reached, the new window waits and
starts by itself when another session ends. Do not relaunch it.

## When to delegate

Consider delegation for:

- Repository exploration
- Independent code review
- Bounded feature implementation
- Unit and regression tests
- Documentation
- Routine refactoring
- Alternative solution proposals

Do not delegate architectural authority.

Do not delegate when coordination overhead would
outweigh the expected benefit.

## Delegation procedure

1. Inspect relevant implementation.
2. Select a model by role from `list_models`.
3. Prepare a self-contained task specification.
4. Identify relevant files and dependencies.
5. Define scope, constraints and acceptance criteria.
6. Save the task under Docs/Tasks/.
7. Obtain user approval.
8. Call `delegate` with `project`, `task` and `model`.
9. If the user wants to wait, call `wait` with `project` and the returned
   `delegation`. On outcome `timeout`, call it again only while the delegated
   session is running and the user wants to wait. Otherwise end your turn and
   wait for the user to confirm.
10. Inspect its handoff and actual file changes.
11. Verify the result before accepting it.

## What the tools do

`delegate` checks the model, task file, provider key and the `claude`
executable before it opens anything. On Windows it opens a new console window
running an interactive Claude Code session against the selected provider and
returns at once; the window stays open until Enter is pressed after Claude
exits. Closing Codex can close that window and end the delegated session, so
tell the user to keep Codex open. On other systems nothing is started: give the
user the returned `command_line` to run in a terminal.

The task file must exist inside the project. A launched window is not a
finished task. The report that ends `wait` is the agent's own claim, not proof.
To wait for a second report from the same session, pass the first report's
`event_id` as `since`.

## Task specification requirements

Each task must contain:

- Objective
- Relevant files
- Architectural constraints
- Allowed modifications
- Prohibited modifications
- Acceptance criteria
- Required tests
- Expected handoff file

## Security and coordination

Never include API keys or credentials in tasks.

Do not bypass tool permissions.

Do not launch unattended or scheduled agents.

Do not delegate recursively; a delegated session cannot delegate again.

Do not permit simultaneous edits to overlapping files.

Do not assume that launching an agent means that
its task has completed.

Do not automatically launch repeated agents or poll
indefinitely for completion.

## Responsibility

External agent results are advisory until reviewed.

You retain responsibility for architectural
consistency and integration.
