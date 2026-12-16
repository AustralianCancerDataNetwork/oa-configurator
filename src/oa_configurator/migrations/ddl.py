"""Schema changes for revisions that are safe to run on a database that already has them.

A database created at a later layout still replays every revision from the
start, so each change checks first. Call these from inside a revision's
``upgrade()``. Each takes the schema tag of its table and resolves it to the
physical schema of the running connection, because Alembic builds ``ALTER
TABLE`` from the name it is given and the schema translate map does not
rewrite it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from ..domains.resources.schema_registry import physical_schema_of
from .runner import hosts

__all__ = [
    "add_column_if_missing",
    "create_table_if_missing",
    "has_column",
    "has_table",
    "revision_schema",
]


def revision_schema(schema_tag: str | None) -> str | None:
    """Physical schema of ``schema_tag`` on the connection the running revision uses."""
    return physical_schema_of(op.get_bind(), schema_tag=schema_tag)


def has_table(table_name: str, *, schema_tag: str) -> bool:
    """Whether ``table_name`` exists under ``schema_tag``."""
    return sa.inspect(op.get_bind()).has_table(table_name, schema=revision_schema(schema_tag))


def has_column(table_name: str, column_name: str, *, schema_tag: str) -> bool:
    """Whether ``table_name`` under ``schema_tag`` has ``column_name``."""
    columns = sa.inspect(op.get_bind()).get_columns(table_name, schema=revision_schema(schema_tag))
    return any(column["name"] == column_name for column in columns)


def create_table_if_missing(
    table_name: str, *columns: sa.schema.SchemaItem, schema_tag: str
) -> bool:
    """Create ``table_name`` under ``schema_tag`` unless it exists or the running schema does not host the tag.

    Returns
    -------
    bool
        Whether the table was created.
    """
    if not hosts(schema_tag) or has_table(table_name, schema_tag=schema_tag):
        return False
    op.create_table(table_name, *columns, schema=revision_schema(schema_tag))
    return True


def add_column_if_missing(table_name: str, column: sa.Column, *, schema_tag: str) -> bool:
    """Add ``column`` to ``table_name`` under ``schema_tag`` unless it has it or the running schema does not host the tag.

    Returns
    -------
    bool
        Whether the column was added.
    """
    if not hosts(schema_tag) or has_column(table_name, column.name, schema_tag=schema_tag):
        return False
    op.add_column(table_name, column, schema=revision_schema(schema_tag))
    return True
