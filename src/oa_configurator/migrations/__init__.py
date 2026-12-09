"""Versioned schema migrations on Alembic, shared by every package that owns a schema.

A package ships a directory of revision files and builds a :class:`MigrationSpec`.
This package supplies the runner, the revision gate, the command line and the
revision scaffold.
"""

from .cli import build_migration_app
from .errors import MigrationError, SchemaRevisionError
from .runner import (
    BASE,
    HEAD,
    Revision,
    check_revision,
    current_revision,
    downgrade,
    head_revision,
    history,
    new_revision,
    pending,
    revision_extra,
    stamp,
    upgrade,
    validate_chain,
)
from .spec import MigrationSpec

__all__ = [
    "BASE",
    "HEAD",
    "MigrationError",
    "MigrationSpec",
    "Revision",
    "SchemaRevisionError",
    "build_migration_app",
    "check_revision",
    "current_revision",
    "downgrade",
    "head_revision",
    "history",
    "new_revision",
    "pending",
    "revision_extra",
    "stamp",
    "upgrade",
    "validate_chain",
]
