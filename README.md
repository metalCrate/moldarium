# Moldarium

**Modular Linked Data Archive for Interconnected Unified Memory**

Moldarium is a local project memory for people and coding agents. It keeps two kinds of history together: **what happened** during a session and **what the project learned** from it. A later session can recover a decision, see who proposed it, find the files behind it, and tell when it deserves another look.

[Automatic setup for agents](AGENT-SETUP.md) · [MCP reference](Docs/MCP.md) · [Setup and migration](Docs/Moldarium.md) · [Technical reference](Docs/Technical-reference.md) · [Architecture](Docs/Architecture.md)

Ask your coding agent to “Set up Moldarium in this repository” and give it the [agent setup guide](AGENT-SETUP.md).

## What you can do

| When you need to… | Moldarium helps you… |
| --- | --- |
| Resume work in a repository | Read a compact summary of active knowledge, open questions, and items awaiting review. |
| Coordinate work across sessions | Record progress, findings, and issues in a shared timeline. Each session can acknowledge how far it has read. |
| Preserve a decision or investigation | Save the conclusion, rationale, and supporting files. Keep earlier revisions as the team's understanding changes. |
| Bring in a downloaded research report | Pick the file and destination in the browser or desktop importer. UTF-8 text reports become searchable source documents. [Import a report](Docs/Moldarium.md#import-a-downloaded-research-report) |
| Turn a handoff into lasting knowledge | Preview candidate statements from a structured handoff, check them against existing records, and save selected findings as proposals. |
| Find something you already worked out | Search project records by keyword. A local index can also include project guides, the README, and other Markdown in the docs directory. |
| Review activity & graph yourself | Launch `moldarium ui` to browse the Knowledge Graph (with embeddings & clustering), import research with collision checks, inspect MCP telemetry, and monitor Hub sessions and Pi runs. |
| Connect coding agents | Use the [Model Context Protocol (MCP) server](Docs/MCP.md) for bookkeeping, cross-workspace search, and opt-in automated Pi reviews, red-teaming, and whole-repo audits. |

## How a finding becomes project knowledge

Suppose an investigation establishes that two workers can pick up the same job. The investigating session **logs an event** describing the reproduction and **proposes a knowledge record** explaining the cause, with a reference to the worker code. You can review and accept the decision to change how jobs are claimed.

Months later, another session searching for duplicate jobs can recover both the decision and its reasoning. If the cited code has changed, Moldarium can flag the evidence for review. The original decision remains readable, including what was known when you accepted it.

## Safeguards you can see

- **Concurrent edits are checked.** A writer supplies the revision it started from. If another session has updated the record, Moldarium rejects the stale write so its work cannot silently overwrite the newer decision.
- **Proposal, verification, and acceptance have distinct meanings.** An agent can propose a finding. Verification requires evidence and a separate session for an agent-authored statement. Acceptance is a user-role action. Contradictory records can coexist and surface for review.
- **Retries preserve history.** An event published twice with the same idempotency key and matching content is recorded once. Prior events and knowledge revisions are append-only.
- **MCP writes have a project boundary.** A server bound to one repository can perform bookkeeping there. The shared, unbound endpoint offers read tools, and the local CLI handles setup and user acceptance.

## Under the hood

Each project keeps its sessions, events, revisions, and file evidence in a SQLite database. Linked Git worktrees share the project's database, so work done on a branch is visible from the main checkout. The bookkeeping core runs locally using Python's standard library and SQLite, without a model call for each write or search.

A separate, rebuildable search index ranks keyword matches across records and project Markdown. Accepted records get a ranking boost. If the index is unavailable, record search falls back to substring matching. This separation lets you rebuild search while keeping the original history intact.

## Current limits

| Area | Practical consequence |
| --- | --- |
| Cross-project reuse | The Hub can show several projects, but knowledge search operates on a selected project. Finding a conclusion from another repository requires knowing where to look. |
| Evidence freshness | A file-change flag prompts a review. Unrelated edits can trigger it, missing files can lack an initial evidence anchor, and the system cannot tell whether a newer paper overturns a scientific finding. |
| Trust | The CLI trusts a local caller acting in the user role. Separate sessions can belong to the same person or model. These controls are useful for bookkeeping on a trusted machine. |
| Backup and transfer | Current JSON exports carry knowledge revisions and recorded file fingerprints. Version 1 archives have no saved fingerprints. Use a SQLite-consistent backup when you need the entire project database and event history, and back up the cited files too. |

For a new installation or an existing AgentSync project, follow the [setup and bookkeeping guide](Docs/Moldarium.md) or run `moldarium workspace register` to add a repository to the registry. For MCP server configuration, environment flags, and tool reference, see [MCP reference](Docs/MCP.md). Existing AgentSync integrations have a separate [compatibility reference](Docs/Technical-reference.md).
