"""Module entry point for the Moldarium command and MCP server."""

from .cli import moldarium_main

if __name__ == "__main__":
    raise SystemExit(moldarium_main())
