"""Errors raised by the migration framework."""

from __future__ import annotations

__all__ = ["MigrationError", "SchemaRevisionError"]


class MigrationError(Exception):
    """A migration could not be run, planned or scaffolded as requested."""


class SchemaRevisionError(MigrationError):
    """The revision recorded in a database does not match the revision the code expects.

    Parameters
    ----------
    message : str
        Full message, including how to resolve the mismatch.
    current : str or None
        Revision recorded in the database, or ``None`` when it records none.
    expected : str
        Revision the installed code expects.

    Attributes
    ----------
    current : str or None
    expected : str
    """

    def __init__(self, message: str, *, current: str | None, expected: str) -> None:
        super().__init__(message)
        self.current = current
        self.expected = expected
