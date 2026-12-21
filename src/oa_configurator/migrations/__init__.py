"""Versioned schema migrations on Alembic, shared by every package that owns a schema.

A package ships a directory of revision files and builds a :class:`MigrationSpec`.
This package supplies the runner, the revision gate, the command line and the
revision scaffold.
"""

from .cli import build_migration_app
from .ddl import (
    add_column_if_missing,
    create_table_if_missing,
    drop_column_if_exists,
    has_column,
    has_table,
    revision_schema,
)
from .errors import MigrationError, SchemaRevisionError
from .runner import (
    BASE,
    HEAD,
    IsNew,
    Revision,
    RevisionState,
    RevisionStatus,
    UpgradeResult,
    current_revision,
    downgrade,
    ensure_revision,
    head_revision,
    history,
    holds_no_tables_of,
    hosts,
    new_revision,
    pending,
    revision_extra,
    revision_status,
    stamp,
    upgrade,
    upgrade_or_stamp,
    validate_chain,
)
from .spec import MigrationSpec, SpecAtSchema

__all__ = [
    "BASE",
    "HEAD",
    "IsNew",
    "MigrationError",
    "MigrationSpec",
    "Revision",
    "RevisionState",
    "RevisionStatus",
    "SchemaRevisionError",
    "SpecAtSchema",
    "UpgradeResult",
    "add_column_if_missing",
    "build_migration_app",
    "create_table_if_missing",
    "current_revision",
    "downgrade",
    "drop_column_if_exists",
    "ensure_revision",
    "has_column",
    "has_table",
    "head_revision",
    "history",
    "holds_no_tables_of",
    "hosts",
    "new_revision",
    "pending",
    "revision_extra",
    "revision_schema",
    "revision_status",
    "stamp",
    "upgrade",
    "upgrade_or_stamp",
    "validate_chain",
]
