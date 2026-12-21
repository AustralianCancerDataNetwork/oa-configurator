"""Schema changes for revisions that are safe to run on a database that already has them.

A database created at a later layout still replays every revision from the
start, so each change checks first. Call these from inside a revision's
``upgrade()``. Each takes the schema tag of its table and resolves it to the
physical schema of the running connection, because Alembic builds ``ALTER
TABLE`` from the name it is given and the schema translate map does not
rewrite it.
"""

from __future__ import annotations

from typing import cast

import sqlalchemy as sa
from alembic import op

from ..domains.resources.schema_registry import physical_schema_of
from ..domains.resources.sql import Dialect
from .errors import MigrationError
from .runner import hosts

__all__ = [
    "add_column_if_missing",
    "create_table_if_missing",
    "drop_column_if_exists",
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


def drop_column_if_exists(table_name: str, column_name: str, *, schema_tag: str) -> bool:
    """Drop ``column_name`` from ``table_name`` under ``schema_tag`` if it exists and the running schema hosts the tag.

    Indexes on the column are dropped with it.

    Returns
    -------
    bool
        Whether the column was dropped.

    Raises
    ------
    MigrationError
        If this function has no handling for the dialect of the running
        connection. Nothing is changed.

    Notes
    -----
    - DuckDB cannot alter a table that has an index, so there the table is
      rebuilt without the column and keeps its other indexes.
    - DuckDB does not store primary key names. It reports
      ``<table>_<columns>_pkey``, which SQLAlchemy rejects above 63 characters
      when the rebuild writes it back out. The rebuild gives the key the
      label ``pk_<table>`` to get past that check, and DuckDB discards the
      label, so the key is unchanged.
    """
    if not hosts(schema_tag) or not has_column(table_name, column_name, schema_tag=schema_tag):
        return False
    schema = revision_schema(schema_tag)
    bind = op.get_bind()
    on_column = [
        cast(str, index["name"])
        for index in sa.inspect(bind).get_indexes(table_name, schema=schema)
        if column_name in index["column_names"]
    ]
    match bind.dialect.name:
        case Dialect.POSTGRESQL | Dialect.SQLITE:
            for name in on_column:
                op.drop_index(name, table_name=table_name, schema=schema)
            op.drop_column(table_name, column_name, schema=schema)
        case Dialect.DUCKDB:
            with op.batch_alter_table(
                table_name,
                schema=schema,
                recreate="always",
                naming_convention={"pk": "pk_%(table_name)s"},
            ) as batch:
                for name in on_column:
                    batch.drop_index(name)
                batch.drop_column(column_name)
        case unsupported:
            raise MigrationError(f"Cannot drop a column on the {unsupported!r} dialect.")
    return True
