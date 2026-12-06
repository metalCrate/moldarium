"""Entry point for ``python -m agent_sync``.

``hook`` is handled before the CLI is imported: the hook path (and above all
the PreToolUse shell guard) must not pull in the core or open the database.
"""

import sys

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "hook":
        from .hooks import main as hook_main

        sys.exit(hook_main(sys.argv[2:]))
    from .cli import main

    sys.exit(main())
