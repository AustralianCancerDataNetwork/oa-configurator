"""Description of one versioned schema: where its revisions live and where its version is stored."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import MetaData

from ..domains.resources.sql import Bindable, Role

__all__ = ["MigrationSpec", "version_table_name"]

_MAX_IDENTIFIER_LENGTH = 63


def version_table_name(prefix: str, database_config_name: str, role: Role = Role.PRIMARY) -> str:
    """Name of the version table that records the revision of one engine of a database entry.

    Parameters
    ----------
    prefix : str
        The package's version table name, for example ``"my_package_alembic_version"``.
    database_config_name : str
        The ``[databases.*]`` entry whose revision the table records.
    role : Role, optional
        The role the engine was built for, see :func:`role_of`. A vocabulary
        engine on the same database as the primary engine, logging in as another
        user, records its own revision.

    Returns
    -------
    str
        ``<prefix>_<slug of the entry name>``, followed by ``__<role>`` for any
        role other than the primary. It is shortened with a hash of the entry
        name and role when it would exceed the 63 byte identifier limit.
    """
    slug = re.sub(r"[^a-z0-9_]+", "_", database_config_name.lower()).strip("_")
    suffix = "" if role == Role.PRIMARY else f"__{role.value}"
    name = f"{prefix}_{slug}{suffix}"
    if len(name) <= _MAX_IDENTIFIER_LENGTH:
        return name
    digest = hashlib.sha1(f"{database_config_name}{suffix}".encode()).hexdigest()[:10]
    return f"{name[: _MAX_IDENTIFIER_LENGTH - len(digest) - 1]}_{digest}"


def _no_schema(bind: Bindable) -> str | None:
    return None


@dataclass(frozen=True)
class MigrationSpec:
    """One versioned schema.

    A consumer ships a directory of revision files and builds one spec. The
    version table name and schema may depend on the bind, for example when
    every database keeps its own version table.

    Parameters
    ----------
    name : str
        Display name used in messages, for example ``"embedding store"``.
    versions : pathlib.Path
        Directory holding the revision files.
    version_table : str or Callable[[Bindable], str]
        Name of the table that records the revision, or a function of the bind.
    version_table_schema : Callable[[Bindable], str or None]
        Physical schema of the version table. Resolved by a function, not a
        schema tag, so a schema that sits beneath ``create_engine`` can use it.
    target_metadata : sqlalchemy.MetaData, optional
        Made available to revisions through the Alembic context options.
    downgrade : bool
        Whether the consumer supports downgrades. When ``False`` the runner
        refuses to downgrade and the scaffold writes no ``downgrade()``.
    """

    name: str
    versions: Path
    version_table: str | Callable[[Bindable], str]
    version_table_schema: Callable[[Bindable], str | None] = _no_schema
    target_metadata: MetaData | None = None
    downgrade: bool = False

    def table_name(self, bind: Bindable) -> str:
        """Name of the version table for *bind*."""
        return (
            self.version_table if isinstance(self.version_table, str) else self.version_table(bind)
        )
