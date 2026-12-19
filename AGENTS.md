# Moldarium

- Follow the document's existing convention. In `Docs/Architecture.md`, use
  `**D42. Descriptive title.**` for numbered decisions. Elsewhere prefer a
  descriptive Markdown heading per entry. Use the search hit's `section`
  with `document_read` to check the full entry and its exceptions.

- Use Moldarium MCP for project bookkeeping. Start with `project_status` and `context`. For a new checkout, follow [agent setup](AGENT-SETUP.md).
- `Docs/Architecture.md` is authoritative. `AgentSync_Project_Proposal.md` is background; where they differ, Architecture.md wins.
- Work is assigned through `Docs/Tasks/`. Stay inside the task's allowed files and write the handoff it names. If the architecture looks wrong, say so in the handoff instead of changing it.
- Python 3.11+, standard library only at runtime. pytest for tests: `python -m pytest`.
- Everything must work on Windows (paths with spaces, PowerShell 5.1 BOMs, locked files) as well as POSIX.
- No outbound network or LLM calls in the bookkeeping core. The read-only web hub may serve on loopback only (D29). The web UI never downloads models or calls remote embedding or NLI providers; CLI model downloads require explicit opt-in.
