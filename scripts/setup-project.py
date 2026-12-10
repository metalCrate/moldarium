"""Install Moldarium and configure its project-bound Codex MCP server."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import venv


def run(command, project, env, *, capture=False, input_text=None):
    return subprocess.run(
        command, cwd=project, env=env, check=True, encoding="utf-8",
        capture_output=capture, input=input_text,
    ).stdout


def setup(project):
    source = Path(__file__).resolve().parents[1]
    profile = project / ".codex" / "config.toml"
    original = profile.read_bytes() if profile.exists() else b""
    settings = tomllib.loads(original.decode("utf-8-sig"))
    servers = settings.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Expected an MCP server table in the project Codex config")
    existing = servers.get("moldarium")

    env = {**os.environ, "AGENT_SYNC_NO_AUTO_SETUP": "1"}
    if env.get("AGENT_SYNC_DB"):
        raise ValueError("Clear AGENT_SYNC_DB for setup so the project uses its own database")

    # Keep the environment beside the runtime data managed by Moldarium.
    environment = project / ".agent-sync" / "runtime" / "moldarium-venv"
    python_paths = (
        environment / "Scripts" / "python.exe",
        environment / "bin" / "python",
        environment / "bin" / "python.exe",
    )
    args = ["-P", "-m", "agent_sync.moldarium", "mcp", "--project", str(project)]
    if "moldarium" in servers and (
        not isinstance(existing, dict)
        or existing.get("args") != args
        or not existing.get("command")
        or existing.get("enabled") is False
    ):
        raise ValueError(f"{profile} already defines a different Moldarium server")

    if existing is None:
        if not any(path.is_file() for path in python_paths):
            venv.EnvBuilder(with_pip=True).create(environment)
        python = next(path for path in python_paths if path.is_file())
        run([str(python), "-m", "pip", "install", "--no-deps", str(source)], project, env)
    else:
        python = Path(existing["command"])

    cli = [str(python), "-P", "-m", "agent_sync.moldarium"]
    snippet = run([*cli, "mcp", "--config", "--project", str(project)], project, env, capture=True)
    updated = original
    if existing is None:
        updated = original + (b"\n\n" if original else b"") + snippet.encode("utf-8")
        tomllib.loads(updated.decode("utf-8-sig"))

    run([*cli, "init", "--root", str(project)], project, env)
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "project_status", "arguments": {}},
    }
    response = json.loads(run(
        [str(python), *args], project, env, capture=True,
        input_text=json.dumps(request) + "\n",
    ))
    result = response.get("result", {})
    if result.get("isError") or "structuredContent" not in result:
        raise ValueError(f"Moldarium MCP status check failed: {response}")

    if updated != original:
        profile.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=profile.parent, delete=False) as pending:
            pending.write(updated)
        temporary = Path(pending.name)
        try:
            current = profile.read_bytes() if profile.exists() else b""
            if current != original:
                raise ValueError(f"{profile} changed during setup. Run setup again")
            temporary.replace(profile)
        finally:
            temporary.unlink(missing_ok=True)

    exclude = Path(run(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"],
        project, env, capture=True,
    ).strip())
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a+b") as file:
        file.seek(0)
        if b"/.codex/config.toml" not in file.read().splitlines():
            file.write(b"\n/.codex/config.toml\n")

    revision = result["structuredContent"]["revision"]
    print(f"Moldarium MCP ready for {project} at revision {revision}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path, help="Target Git repository root")
    options = parser.parse_args()
    project = options.project.expanduser().resolve()
    if not (project / ".git").exists():
        parser.error("--project must be a Git repository root or linked worktree")
    try:
        setup(project)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Setup failed: {error}\n")


if __name__ == "__main__":
    main()
