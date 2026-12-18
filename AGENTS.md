# Moldarium

- Use Moldarium MCP for project bookkeeping. Start with `project_status` and `context`. For a new checkout, follow [agent setup](AGENT-SETUP.md).
- `Docs/Architecture.md` is authoritative. `AgentSync_Project_Proposal.md` is background; where they differ, Architecture.md wins.
- Work is assigned through `Docs/Tasks/`. Stay inside the task's allowed files and write the handoff it names. If the architecture looks wrong, say so in the handoff instead of changing it.
- Python 3.11+, standard library only at runtime. pytest for tests: `python -m pytest`.
- Everything must work on Windows (paths with spaces, PowerShell 5.1 BOMs, locked files) as well as POSIX.
- No outbound network or LLM calls in the bookkeeping core. The read-only web hub may serve on loopback only (D29). The web UI never downloads models or calls remote embedding or NLI providers; CLI model downloads require explicit opt-in.

## Scope preservation

- Before each implementation batch, cite the approved objective and acceptance criterion.
  Describe the observable gap, why the change is necessary, how to verify it and when to stop.
- If omitting a change still satisfies all approved criteria, defer it. Record optional
  improvements as proposals in the handoff. Get explicit user approval before expanding
  scope or changing acceptance criteria. Prioritize outstanding blockers.
- In the handoff, record the consecutive batch count for this objective and what changed
  against the criterion, with evidence. Carry the count across sessions.
- After five consecutive batches on one objective, pause further work on it for independent
  scope review. Give the reviewer the original requirements, approved amendments and
  cumulative diff. Record the decision to continue, close, defer, redirect or escalate
  and any remaining blocker. Start a new count only after explicit clearance to continue.
- Reviewers should challenge unnecessary extensions even when tests pass. Technical
  approval alone does not authorize another batch.
