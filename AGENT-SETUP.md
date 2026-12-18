# Set up Moldarium in a repository

When the user asks you to set up Moldarium, run the bootstrap from this
checkout. Use the repository where the user wants bookkeeping as the target.
If the user is already working in that repository, use its Git root.
If you only have a link to this guide, first clone the Moldarium repository
that contains it into a separate directory.

```text
python scripts/setup-project.py --project "/absolute/path/to/target-repo"
```

Use Python 3.11 or newer and Git. On Windows, use `py -3` if `python` is
unavailable. The initial install may need access to the Python package index
for build dependencies.

The bootstrap installs Moldarium in a project-local Python environment,
initializes the database, and adds a project-bound server to the target's
Codex configuration. It checks the server by calling `project_status` over
MCP. Existing Moldarium registrations generated for the same project are
reused. If setup reports a conflicting registration, inspect it before
changing the user's client configuration.

After the command succeeds, report the target path and the verified revision
to the user. Reconnect Codex if the current session started before setup.
Project-scoped Codex configuration loads for trusted repositories. For other
clients, use the [MCP setup guide](Docs/Moldarium.md#use-mcp-for-project-work).

## Find and verify research

Use `workspace_list` to discover registered workspaces, then `document_list` to browse their Markdown. Pass a workspace ID, folder and `source_kind: "doc"` to `search_registered_projects` for focused research. Folder searches include descendants by default. Pass the resulting workspace, source path and start line to `document_read`, and pass the hit's digest as `expected_digest` to check for edits.

Set `MOLDARIUM_MCP_READ_ONLY=1` in the server environment to disable write tools, automatic registration and usage logging. To disable only logging, set `MOLDARIUM_SEARCH_TELEMETRY=off`. The usual `queries` setting can retain query text in `~/.moldarium/search-telemetry.db`. Use `metrics` to omit query text.

Set `MOLDARIUM_MCP_READ_ONLY=project` to disable write tools and automatic registration while honoring the telemetry setting.

For a remembered concept or paraphrase, use `mode: "hybrid"` on either search tool. For a known filename or phrase, use `mode: "lexical"`, the default. Hybrid mode uses the existing workspace embeddings. Set `MOLDARIUM_SEMANTIC_MODEL` to the model ID used to build that index and `MOLDARIUM_SEMANTIC_MODEL_PATH` to an installed FastEmbed model directory for offline inference. A local embedding service can instead be selected with `MOLDARIUM_SEMANTIC_ENDPOINT` on loopback. Hybrid queries fall back to lexical search with an explicit status when the model, service, or current embeddings are unavailable.

Use `moldarium knowledge promote PATH` to review handoff drafts, then add `--apply --as-user` (or `--apply --session ID`) to create proposed records. Completing a task records the handoff in its completion event.

The Web UI hides model-predicted conflicts by default. To try them, start the Web UI with `MOLDARIUM_EXPERIMENTAL_NLI=1` in its environment. Treat the results as candidates for manual comparison. The check uses locally cached model files only and writes a local cache; downloading a model requires explicit CLI opt-in.

## Scope preservation for existing projects

`moldarium init` adds scope guidance when creating `AGENTS.md` and preserves existing files.
For an existing file, merge the [Scope preservation section](AGENTS.md#scope-preservation)
into the target project's instructions. Check the latest handoffs for the current
objective and consecutive batch count before resuming work.

At the five-batch checkpoint, ask an independent reviewer to compare the cumulative
changes with the approved criteria, identify extensions and cite any remaining gap.
Record the decision in the handoff before resuming. The implementing agent tracks
the pause manually. A routine commit review only covers its supplied evidence.

## Independent reviews

Use the project-bound Moldarium MCP server. Enable `MOLDARIUM_PI_REVIEWS=1` on its writable configuration and restart it to expose `review_run`. The legacy AgentSync delegation MCP tools are deprecated and hidden by default. See the [MCP reference](Docs/MCP.md) for the available review and audit tools.
