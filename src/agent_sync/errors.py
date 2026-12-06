"""Exception types of the AgentSync core.

Exit-code mapping used by the CLI:
``UsageError`` -> 2, ``NotInitializedError`` -> 3, any other
``AgentSyncError`` -> 1.
"""

from __future__ import annotations


class AgentSyncError(Exception):
    """Base class for all domain errors."""


class ValidationError(AgentSyncError):
    """Invalid input. The message always names the offending field."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        super().__init__(f"{field}: {message}")


class UsageError(AgentSyncError):
    """The command line itself is wrong (missing session, bad flag combo)."""


class NotInitializedError(AgentSyncError):
    """No AgentSync project root was found."""


class ConflictError(AgentSyncError):
    """An idempotency key was reused with different content or author."""


class StaleWriteError(AgentSyncError):
    """A knowledge write named a revision other than the current one (D16)."""

    def __init__(self, knowledge_id: str, expected: int, current: int) -> None:
        self.knowledge_id = knowledge_id
        self.expected = expected
        self.current = current
        super().__init__(
            f"{knowledge_id}: stale write, expected revision {expected} "
            f"but the current revision is {current}"
        )


class DatabaseError(AgentSyncError):
    """Schema is newer than the code, or a migration failed."""


class DelegationError(AgentSyncError):
    """Delegation cannot start: missing key or claude, nested delegation,
    an unsafe task path for a .cmd launcher, or a skill file conflict."""
