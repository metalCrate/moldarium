# Moldarium retrieval roadmap

See the [model-initiated memory roadmap](Memory-Roadmap.md) for proposed MCP improvements ranked by expected gain per engineering day.

The DeepSeek trials exposed an incomplete research workflow. Agents could identify likely MilSim reports through snippets, but could neither browse the corpus nor read the passage. Unrelated workspaces and stale indexes also hid relevant results.

| Phase | Deliverables |
| --- | --- |
| 1. Research access | Workspace discovery, document and folder enumeration, bounded document reads, explicit recursive search scope, MCP guidance, strict read-only mode |
| 2. Retrieval correctness | Shared search behavior, index coverage diagnostics and recovery, nearest-workspace ownership, canonical paths and kinds |
| 3. Search usability | Comparable ranking, heading and line anchors, modification times, pagination and weak-match diagnostics |
| 4. Hybrid retrieval | Evaluate local embeddings and rank fusion against the lexical baseline. Measure Recall@5 on paraphrases before making it the default. |
| 5. MCP refinement | Document error conventions, expose bounded session details, improve attribution and telemetry, remove irrelevant fields through compatible changes |

Use the research workspace and MilSim to evaluate discovery, scoped search and passage verification. Include both short keyword queries and paraphrases, stale indexes with existing hits, nested workspaces, opt-outs, moves and edits between search and read, and Windows junctions. Equivalent CLI and MCP queries should return the same eligible results. Strict read-only MCP should leave project state, the registry, indexes and telemetry untouched. Measure search-to-read calls and tokens against the two DeepSeek runs before changing ranking defaults again.

Keep the registry local and workspace databases independent. Treat document contents as untrusted information. Preserve opt-out usage logging and make its storage and settings discoverable.
