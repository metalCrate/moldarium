# **Shared agent knowledge and synchronization system**

I think this is worth developing, particularly if you intend to alternate between Claude, Qwen, GLM and DeepSeek over the lifetime of a project.

I would build it as a **persistent, provider-independent project knowledge system with an incremental synchronization protocol**, rather than a direct communication channel between two running models.

This would work whether agents are running simultaneously, hours apart, or in entirely new sessions. It would also work if you eventually introduce a different coding harness.

The objectives would be to synchronize:

- **Knowledge:** what exists in the project and how it works.
- **Decisions:** why particular implementations and architectures were chosen.
- **Constraints:** what must remain true when modifying the project.
- **State:** what is implemented, incomplete, broken or being worked on.
- **Uncertainty:** what is assumed, unverified or disputed.
- **Communication:** findings, requests and warnings from other agents.

The agents should not necessarily have identical beliefs. Independent reasoning is valuable. They should instead have access to the same evidence, approved decisions and project state, while retaining the ability to disagree.

## **1. Proposed architecture**

There are two fundamentally different storage layers:

| Layer            | Purpose                                       |
| ---------------- | --------------------------------------------- |
| Shared knowledge | What agents should currently know             |
| Event log        | What happened, when, by whom and what changed |

The knowledge layer prevents agents from having to read thousands of historical events. The event log prevents important changes from going unnoticed.

This borrows from established event-sourcing and architecture decision record patterns, without requiring the entire Unity project to become an event-sourced application. Append-only events and revision checking are established methods for maintaining auditable state and detecting concurrent updates.

_Source label in the original: Microsoft Learn + one additional source._

## **2. What should the agents share?**

I would divide knowledge into several categories rather than maintaining one enormous `ProjectMemory.md`.

| Category                 | Example from RimCombat                                         |
| ------------------------ | -------------------------------------------------------------- |
| Project objectives       | Real-time tactical combat simulation with configurable realism |
| Architectural decisions  | Simulation logic separated from Unity presentation             |
| System specifications    | Atmospheric solver, health system, inventory                   |
| Invariants               | Atmospheric pressure uses absolute units                       |
| Implementation knowledge | Location of the pressure equalisation implementation           |
| Known defects            | Pressure equalisation is slower than expected                  |
| Experimental results     | Solver stability and performance measurements                  |
| Rejected approaches      | A method tested and abandoned, with its rationale              |
| Open questions           | Whether additional solver approximations are appropriate       |
| User preferences         | Prefer data-driven systems over hard-coded special cases       |
| Agent messages           | Request for independent review of a recent change              |

Some of these already exist in your project documentation. The communication system should **index and reference existing documents rather than duplicate them**.

One of its most valuable applications would be preventing agents from repeatedly investigating previously solved problems or reintroducing approaches that were deliberately rejected.

## **3. Directory structure**

I would implement the system as a reusable tool, independent of RimCombat, with project-specific storage.

```text
RimCombat/
├── CLAUDE.md
├── Assets/
├── Docs/
│   ├── Systems/
│   ├── Decisions/
│   ├── Tasks/
│   └── Handoffs/
│
├── .claude/
│   ├── settings.json
│   └── skills/
│
└── .agent-sync/
    ├── config.json
    ├── knowledge/
    │   ├── project.md
    │   ├── constraints.md
    │   ├── systems.json
    │   └── open-questions.md
    └── runtime/
        └── state.db
```

And a reusable application installed separately:

```text
AgentSync/
├── core/
├── adapters/
│   ├── claude_code/
│   └── generic_cli/
├── hooks/
├── tests/
└── ui/
```

I would use Python and SQLite for the core implementation.

SQLite is particularly suitable because it provides transactions, indexing and concurrency handling without requiring a continuously running database server. You can later expose the same functionality through an MCP interface, CLI or graphical application.

Version-controlled knowledge would remain in the project. Local runtime state, session cursors and temporary coordination information would normally be Git-ignored.

For separate Git worktrees, the runtime database would need to reside in a common project-specific location outside the individual working directories.

## **4. Incremental synchronization protocol**

Your original idea of checking a log for updates is sound. I would extend it with version numbers, file hashes and acknowledgements.

Imagine the shared event log currently contains 147 events.

### **Project synchronization state**

Latest revision: 147

| Agent | Sync status | Last acknowledged revision |
| --- | --- | ---: |
| Claude | Up to date | 147 |
| Qwen4 Max | 8 unseen events | 139 |
| DeepSeek Flash | 21 unseen events | 126 |

Illustrative state, not actual project telemetry.

When Qwen starts another session:

1. Retrieve the last acknowledged revision.
2. Check the latest project revision.
3. Retrieve events 140–147.
4. Identify changed knowledge, code and documentation.
5. Present a compact summary to the agent.
6. Have the agent inspect relevant changed files.
7. Record acknowledgement of the reviewed updates.
8. Continue normal work.

If no updates exist, the system does essentially nothing.

However, a new conversation must still load the relevant current knowledge snapshot. The fact that a previous Qwen session read something does not mean a new Qwen session remembers it.

For this reason, synchronization cursors should be associated primarily with **individual sessions**, not just model names.

## **5. Event format**

Each important project event would have a structured record.

For example, after Claude modifies the atmosphere solver:

```json
{
  "schema_version": 1,
  "event_id": 148,
  "timestamp": "2026-12-06T16:30:00Z",
  "type": "implementation_changed",
  "author": {
    "provider": "anthropic",
    "model": "claude-opus-5-5",
    "session_id": "session-abc"
  },
  "system": "atmosphere",
  "summary": "Updated pressure transfer calculation.",
  "changed_files": [
    "Assets/Scripts/Atmosphere/PressureSolver.cs",
    "Docs/Systems/Atmosphere.md"
  ],
  "invalidates": [
    "atmosphere.pressure_transfer.previous_method"
  ],
  "base_revision": 147,
  "verification": {
    "status": "partially_verified",
    "tests_passed": 12,
    "tests_failed": 0,
    "tests_not_run": ["PlayMode"]
  },
  "priority": "high"
}
```

The file names and test counts above are illustrative.

The important fields are not just the changed files, but also:

- Which subsystem was affected.
- Which previous assumptions are now invalid.
- Whether the change was tested.
- Which knowledge records need updating.
- Whether the receiving agent must act on the information.

An agent that is currently developing UI might ignore most of this event. An agent working on the atmospheric solver should inspect it before continuing.

### **Event types**

| Event                    | Meaning                                     |
| ------------------------ | ------------------------------------------- |
| `implementation_changed` | Source code or assets changed               |
| `knowledge_updated`      | Project knowledge revised                   |
| `decision_proposed`      | An architectural decision requires review   |
| `decision_accepted`      | A decision is now authoritative             |
| `decision_superseded`    | A previous decision is obsolete             |
| `finding_reported`       | An agent discovered something               |
| `issue_discovered`       | New defect or inconsistency                 |
| `issue_resolved`         | Previously reported issue resolved          |
| `experiment_completed`   | New experimental results                    |
| `task_started`           | Agent begins working on a task              |
| `task_completed`         | Agent reports completion                    |
| `message_sent`           | Direct communication to another agent       |
| `conflict_detected`      | Contradictory claims or overlapping changes |

## **6. Synchronizing beliefs without propagating hallucinations**

This is arguably the most important design problem.

Suppose Qwen investigates the solver and concludes that numerical diffusion is responsible for a particular defect.

The system should not immediately tell Claude:

> Numerical diffusion is responsible for the defect.

It should communicate:

> Qwen reported numerical diffusion as a possible explanation. The claim is unverified. Relevant evidence is available in report X.

I would assign knowledge records explicit epistemic statuses.

| Status      | Meaning                                         |
| ----------- | ----------------------------------------------- |
| Observed    | Directly observed in source code or output      |
| Hypothesis  | Possible explanation requiring investigation    |
| Proposed    | Suggested design or decision                    |
| Verified    | Supported by recorded evidence                  |
| Accepted    | Approved project decision                       |
| Disputed    | Another agent has raised a contradiction        |
| Superseded  | Replaced by a newer record                      |
| Invalidated | Evidence or implementation has made it obsolete |

Example knowledge record:

```json
{
  "id": "atmosphere.pressure_issue.cause",
  "revision": 3,
  "statement": "Numerical diffusion may contribute to slow pressure equalisation.",
  "status": "hypothesis",
  "author": "qwen4-max",
  "evidence": [
    "Docs/Handoffs/pressure-investigation.md"
  ],
  "contradicts": [],
  "requires_review": true
}
```

Avoid having models generate subjective numerical confidence scores such as 87%. Evidence and verification status are generally more actionable.

**Shared knowledge must not become shared hallucination.**

### **Authority hierarchy**

I would establish the following order:

1. Explicit user requirements.
2. Approved architectural decisions and specifications.
3. Verified implementation and experimental evidence.
4. Agent interpretations and findings.
5. Unverified hypotheses.

If the implementation contradicts an approved specification, the system should report a discrepancy rather than silently choose one as correct.

Claude could act as the integration reviewer, but even Claude's claims should not automatically become verified knowledge merely because it is the lead model.

## **7. Automatic change detection**

Relying entirely on agents to remember to write logs would be unreliable.

The system should detect changes independently, while agents provide their semantic meaning.

| Information                      | Collection method          |
| -------------------------------- | -------------------------- |
| Changed files                    | Automatic                  |
| Git commit and branch            | Automatic                  |
| File content hashes              | Automatic                  |
| Session identity                 | Automatic                  |
| Test execution                   | Automatic where observable |
| Test interpretation              | Agent                      |
| Reason for implementation change | Agent                      |
| Architectural consequences       | Agent                      |
| New hypotheses                   | Agent                      |
| Decisions and approval           | Agent/user                 |

At minimum, the system should compare:

```text
git HEAD
Git working tree status
Changed file hashes
Knowledge record revisions
Latest event sequence
```

This also catches changes made directly by you in VS Code or Unity, even if no coding agent was involved.

For example:

```text
External changes detected:

  Assets/Scripts/Inventory/Inventory.cs
  Docs/Systems/Inventory.md

Author: unknown (outside registered agent session)
Status: interpretation pending
```

The system should not guess that Claude or Qwen made the changes.

For Unity, generated directories such as `Library`, `Temp`, `Logs` and `obj` should be excluded from routine synchronization. Otherwise, ordinary Editor activity could generate enormous amounts of irrelevant change data.

## **8. Integration with Claude Code hooks**

Fortunately, Claude Code already has an appropriate mechanism for this.

Its hooks allow external scripts to execute at specific points during the agent lifecycle. In particular, `SessionStart` and `UserPromptSubmit` can inject additional context directly into the agent's conversation. Session startup hooks also run when an existing session is resumed.

_Source label in the original: Claude Code Docs + one additional source._

This means the agent does not need to remember to check for updates manually.

| Hook               | Proposed use                                               |
| ------------------ | ---------------------------------------------------------- |
| `SessionStart`     | Register session and synchronize project state             |
| `UserPromptSubmit` | Check for updates before processing a new request          |
| `PreToolUse`       | Warn about stale assumptions or conflicting edits          |
| `PostToolUse`      | Record relevant file modifications                         |
| `Stop`             | Detect unpublished changes and incomplete handoffs         |
| `SessionEnd`       | Close session registration and record final observed state |

I would not initially perform an expensive check before every tool call. Checking the latest event revision is cheap; inspecting the entire repository is not.

The hook could return something like:

```json
{
  "hookSpecificOutput": {
    "hookEventName": "SessionStart",
    "additionalContext": "Project revision: 148. Three relevant updates are available. The atmosphere pressure transfer implementation changed. Review Docs/Systems/Atmosphere.md before modifying the solver."
  }
}
```

Both native Claude and QwenCloud-powered Claude Code sessions would execute the same project-level hooks, assuming their local configuration permits them.

This is why using Claude Code as the common harness is beneficial.

The current documentation supports these hook capabilities, but compatibility with your installed version, especially Desktop, should still be tested.

## **9. Context-efficient synchronization**

One concern is that the shared knowledge system could gradually consume a substantial portion of the model's context window.

I would use three levels of context.

**Level 1 — Global project context**

Suggested budget: 1,000–3,000 tokens

Project objectives, architectural boundaries, important constraints and current development priorities.

**Level 2 — Relevant system context**

Suggested budget: 2,000–8,000 tokens, task-dependent

System specifications, recent decisions, dependencies, known defects and relevant implementation locations.

**Level 3 — Retrieved evidence**

Loaded only as needed

Source code, experimental reports, detailed handoffs, historical events and test outputs.

The token budgets are initial design targets, not hard limits.

For example, a DeepSeek session tasked with changing inventory filtering should not receive the entire history of atmospheric solver development.

I would initially use explicit subsystem identifiers, dependency relationships, file mappings and full-text search for retrieval.

Vector embeddings and semantic search could be introduced later, but I would not make them a dependency of the first implementation.

## **10. Detecting disagreements between agents**

The system should support disagreement as a first-class operation.

Imagine Claude and Qwen independently investigate the same problem.

### **Example conflict**

| Agent | Finding | Claim |
| --- | --- | --- |
| Claude | F-102 | Pressure equalisation is limited primarily by the transfer coefficient. |
| Qwen | F-108 | Pressure equalisation is limited primarily by the numerical integration method. |

**Unresolved disagreement**

Both explanations are preserved. A controlled experiment is required to distinguish between them.

Neither claim should overwrite the other.

A third agent could investigate the disagreement, or Claude could design a discriminating experiment.

This is particularly valuable for scientific and simulation projects, where multiple plausible explanations may exist and premature consensus can be harmful.

## **11. Agent communication interface**

The system should also allow agents to communicate explicitly, rather than only publishing knowledge.

Example message:

```json
{
  "from": "claude-session-123",
  "to": "qwen-session-456",
  "type": "review_request",
  "subject": "Atmosphere solver stability",
  "body": "Review the proposed numerical method.",
  "references": [
    "Docs/Systems/Atmosphere.md"
  ],
  "priority": "normal",
  "status": "pending"
}
```

Messages could be addressed to:

- A particular active session.
- A model or provider.
- The next agent working on a specific subsystem.
- All project agents.
- The user.

This would allow asynchronous communication across sessions without requiring both models to run simultaneously.

Importantly, receiving a message would not automatically launch an inference request. The message would become available when the receiving agent next runs its synchronization check.

## **12. Core interface**

I would expose the synchronization system initially as a small CLI.

Example commands:

```powershell
agent-sync init

agent-sync status

agent-sync sync

agent-sync changes --since 147

agent-sync knowledge search "pressure"

agent-sync publish event.json

agent-sync acknowledge 148

agent-sync inbox

agent-sync send message.json

agent-sync conflicts

agent-sync task claim ATM-042

agent-sync task release ATM-042
```

Internally, the same functionality could be exposed through Python methods.

```python
class AgentSync:

    def register_session(self, session):
        ...

    def get_updates(self, session_id):
        ...

    def acknowledge(self, session_id, event_id):
        ...

    def search_knowledge(self, query):
        ...

    def publish_event(self, event):
        ...

    def propose_knowledge(self, record):
        ...

    def detect_changes(self):
        ...

    def claim_task(self, task_id, session_id):
        ...

    def detect_conflicts(self):
        ...
```

Acknowledging an event should mean that the agent reviewed it, not that it agrees with every claim contained within it.

A later MCP integration could expose these methods directly to Claude Code as tools. The CLI and hooks would remain available for other harnesses.

## **13. Coordination and concurrency**

Although your initial motivation concerns agents working separately, I would design the storage layer to tolerate simultaneous sessions from the beginning.

Important mechanisms would include:

| Mechanism                | Purpose                                |
| ------------------------ | -------------------------------------- |
| Database transactions    | Prevent partially written events       |
| Monotonic event IDs      | Establish reliable ordering            |
| Expected revision checks | Detect stale knowledge updates         |
| Per-session cursors      | Track reviewed information             |
| Task ownership           | Prevent duplicate implementation       |
| Resource claims          | Warn about overlapping edits           |
| File hashes              | Detect changes outside the protocol    |
| Idempotency keys         | Prevent duplicate events after retries |

For example, Claude and Qwen may both read knowledge revision 7.

Claude publishes revision 8. When Qwen attempts to update revision 7, the system rejects the stale write and asks Qwen to inspect revision 8 before proceeding.

That avoids silently overwriting new knowledge with outdated conclusions.

Task ownership and resource claims should initially be advisory unless enforced by a reliable locking mechanism. Git worktrees remain a better way of isolating concurrent source modifications.

## **14. Potential graphical interface**

A UI could be useful, but it should be a management and inspection layer rather than a requirement for agent communication.

### **AgentSync concept preview**

Navigation: Overview · Events · Knowledge · Tasks

| Overview metric | Value |
| --- | ---: |
| Project revision | 148 |
| Registered sessions | 3 |
| Knowledge records | 64 |
| Unresolved conflicts | 2 |

**Agent synchronization**

| Agent | Session status | Revision (acknowledged / latest) |
| --- | --- | --- |
| Claude Opus | Active | 148/148 |
| Qwen4 Max | Offline | 139/148 |
| DeepSeek Flash | Active | 146/148 |

Interactive mock-up using illustrative data. Not connected to your local project.

The UI could eventually include a knowledge dependency graph, revision history, comparison of conflicting claims, agent activity, delegated tasks and test results.

I would avoid creating an entirely new coding chat interface. Claude Code already provides that. The application would focus specifically on **shared project intelligence and coordination**.

## **15. What existing tools fail to address**

| Mechanism                     | Strength                        | Limitation                                   |
| ----------------------------- | ------------------------------- | -------------------------------------------- |
| `CLAUDE.md`                   | Persistent project instructions | No incremental synchronization               |
| Native agent memory           | Useful learned information      | Profile-specific and not authoritative       |
| Git                           | Reliable code change history    | Limited semantic understanding               |
| Architecture decision records | Decision rationale              | No notification or acknowledgement mechanism |
| Handoff files                 | Explicit context transfer       | Requires manual discovery                    |
| MCP                           | Standardized tool access        | Does not itself define memory semantics      |
| Proposed AgentSync            | Combines these mechanisms       | Requires implementation and maintenance      |

The distinctive feature of this project would not be storing additional memories. It would be **maintaining consistency between persistent knowledge, actual implementation, and multiple independent agent contexts**.

## **16. Recommended implementation roadmap**

| Milestone                    | Scope                                                  |
| ---------------------------- | ------------------------------------------------------ |
| M1 — Core storage            | SQLite schema, events, revisions, sessions, CLI        |
| M2 — Change detection        | Git integration, file hashing, external edit detection |
| M3 — Shared knowledge        | Knowledge records, evidence, status, revisions         |
| M4 — Claude Code integration | Hooks, skills, automatic context injection             |
| M5 — Coordination            | Messages, task ownership, conflict detection           |
| M6 — Context retrieval       | System-aware filtering, full-text search, summaries    |
| M7 — MCP integration         | Direct agent-accessible synchronization tools          |
| M8 — Management UI           | Knowledge browser, event timeline, session monitoring  |
| M9 — Evaluation              | Measure synchronization effectiveness and overhead     |

For the first usable version, M1–M4 should be sufficient.

I would explicitly postpone:

- Vector databases.
- Knowledge graph databases.
- Automatic LLM-generated summaries of every tool action.
- Continuous background model inference.
- Automatic consensus between models.
- Full autonomous multi-agent orchestration.

The synchronization system itself should be deterministic and operate locally. It should not require any additional LLM API calls to detect or distribute changes. This also avoids introducing unnecessary QwenCloud Token Plan usage-policy concerns.

Since the shared knowledge will be injected into different models, sensitive project information should support provider-specific access restrictions. A local database does not guarantee privacy if its contents are subsequently sent to an external inference provider.

## **17. How to evaluate whether it actually works**

I would treat this as an engineering experiment rather than assume that additional agent memory necessarily improves performance.

| Metric                                 | Desired result                        |
| -------------------------------------- | ------------------------------------- |
| Repeated investigation of known issues | Decrease                              |
| Contradictions with approved decisions | Decrease                              |
| Reintroduction of rejected approaches  | Decrease                              |
| Time spent onboarding a new session    | Decrease                              |
| Missed external changes                | Approach zero for monitored files     |
| Additional context consumption         | Remain bounded                        |
| Incorrect knowledge propagation        | Approach zero                         |
| Successful task handoffs               | Increase                              |
| Synchronization latency                | Small relative to agent response time |

A useful comparison would involve three groups of coding sessions:

- **Baseline:** ordinary Claude Code with existing project documentation.
- **Manual coordination:** shared documentation and handoff files.
- **AgentSync:** automatic synchronization, structured knowledge and event tracking.

Then evaluate whether AgentSync actually improves results relative to the considerably simpler manual approach.

## **Overall recommendation**

I would develop this as a separate, reusable open-source-style utility rather than a RimCombat-specific script.

Suggested name: **AgentSync — Cross-Model Project Knowledge and Coordination Protocol**.

The core design principles would be:

- Local-first.
- Provider-agnostic.
- Incremental synchronization.
- Evidence-backed knowledge.
- Explicit uncertainty and disagreement.
- Automatic change detection.
- Minimal context overhead.
- No dependence on one model's private memory.
- Compatibility with existing coding tools.

The key design decision is to **synchronize knowledge and evidence, not conversation histories**.

That would give you many of the benefits of persistent multi-agent collaboration while avoiding the incompatibilities, context bloat and privacy issues associated with sharing raw model transcripts.

This is currently a proposed architecture, not an implemented system. The first prototype should establish whether Claude and Qwen reliably receive, inspect and acknowledge project updates before introducing more elaborate communication or graphical features.
