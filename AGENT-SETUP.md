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
