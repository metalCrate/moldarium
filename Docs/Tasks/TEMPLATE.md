# TASK-XXX <short title>

Expected handoff: Docs/Handoffs/TASK-XXX-short-title.md
Delegation mode: implement

<!--
Copy this file to Docs/Tasks/TASK-XXX-short-title.md and replace every
placeholder. Keep the "Expected handoff:" line top-level (column 0, no
Markdown markup, outside code fences): it is the canonical declaration that
`agent-sync finish` links and that unattended launch pre-approves for writing.
Every task declares a handoff, including research and review tasks. A
read-only task is one whose Allowed modifications list contains only the
handoff file. `delegate` warns (it does not block) when the handoff
declaration, the scope or the acceptance criteria are missing.

"Delegation mode:" is an optional top-level line (column 0, outside code
fences) with one of: implement | review | research | explore. It adds one
contract sentence to the launch prompt for review, research and explore
tasks; implement adds none. Remove the line to use the default (implement);
a "Review of:" line infers review when no mode is declared. An unknown
value is ignored with a launch warning.

For a review task, also add a top-level line naming the delegation under
review, with its 12-hex id, so the prior report is injected as context:

```text
Review of: 0123456789ab
```
-->

## Objective

<What changes, and why. One short paragraph; the task must be self-contained.>

## Relevant files

- `src/...`
- `tests/...`

## Architectural constraints

- `Docs/Architecture.md` <decision ids, e.g. D24, D25>.
- Python 3.11+ stdlib only at runtime; Windows (paths with spaces, cmd.exe
  metacharacters, PowerShell BOMs, locked files) and POSIX compatible.

## Allowed modifications

- <exact project-relative files the agent may write; always include the
  declared handoff file>

## Prohibited modifications

- <files and systems the agent must not touch>
- Do not commit or delegate further.

## Acceptance criteria

1. <Observable, checkable outcomes. The agent checks each one before
   finishing and reports actual pass/fail.>

## Required tests

- `python -m pytest tests/<file>.py`

## Knowledge to record

<Optional (KNOWLEDGE-001 Phase 2): durable facts this task should leave in
project knowledge. List candidate records (id, statement, category, files)
in the handoff and propose them with `agent-sync knowledge put`; acceptance
is the user's decision, never the agent's. Remove this section when there
is nothing to record.>

Example of a reusable procedure (how this project reproduces, validates or
reviews something), recorded with its checking script:

- [procedure] Reproduce the Windows lock flake before changing locks.py:
  1. run python -m pytest tests/test_provider_queue.py -x 20 times;
  2. any failure reproduces it, zero failures proves nothing.
  - files: tests/test_provider_queue.py
  - rationale: Windows only; needs two processes. Not for POSIX lock bugs.

## Stop conditions

- <When to stop and report instead of continuing, e.g. an unverifiable
  external behavior: implement the bounded part, document it, flag it.>
- Finish with
  `agent-sync finish "<brief summary>" --handoff Docs/Handoffs/TASK-XXX-short-title.md`.
