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


class DatabaseError(AgentSyncError):
    """Schema is newer than the code, or a migration failed."""
