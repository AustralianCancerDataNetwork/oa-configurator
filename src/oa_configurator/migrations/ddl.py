"""Schema changes for revisions that are safe to run on a database that already has them.

A database created at a later layout still replays every revision from the
start, so each change checks first. Call these from inside a revision's
``upgrade()``. Schemas are physical names: Alembic builds ``ALTER TABLE`` from
the name it is given and the connection's schema translate map does not rewrite
it, so resolve a schema tag with :func:`revision_schema` first.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from ..domains.resources.schema_registry import physical_schema_of

__all__ = [
    "add_column_if_missing",
    "create_table_if_missing",
    "has_column",
    "has_table",
    "revision_schema",
]


def revision_schema(schema_tag: str | None) -> str | None:
    """Physical schema of *schema_tag* on the connection the running revision uses."""
    return physical_schema_of(op.get_bind(), schema_tag=schema_tag)


def has_table(table_name: str, *, schema: str | None = None) -> bool:
    """Whether *table_name* exists in physical *schema*."""
    return sa.inspect(op.get_bind()).has_table(table_name, schema=schema)


def has_column(table_name: str, column_name: str, *, schema: str | None = None) -> bool:
    """Whether *table_name* in physical *schema* has *column_name*."""
    columns = sa.inspect(op.get_bind()).get_columns(table_name, schema=schema)
    return any(column["name"] == column_name for column in columns)


def create_table_if_missing(
    table_name: str, *columns: sa.schema.SchemaItem, schema: str | None = None
) -> bool:
    """Create *table_name* in physical *schema* unless it exists.

    Returns
    -------
    bool
        Whether the table was created.
    """
    if has_table(table_name, schema=schema):
        return False
    op.create_table(table_name, *columns, schema=schema)
    return True


def add_column_if_missing(table_name: str, column: sa.Column, *, schema: str | None = None) -> bool:
    """Add *column* to *table_name* in physical *schema* unless it has a column of that name.

    Returns
    -------
    bool
        Whether the column was added.
    """
    if has_column(table_name, column.name, schema=schema):
        return False
    op.add_column(table_name, column, schema=schema)
    return True
