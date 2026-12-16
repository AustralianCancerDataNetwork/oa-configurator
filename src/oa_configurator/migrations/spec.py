"""Description of one versioned schema: where its revisions live and what its version table is called."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..domains.resources.schema_registry import (
    VERSION_TABLE_SUFFIX,
    hosted_schemas,
    is_version_table,
)
from ..domains.resources.sql import Bindable
from .errors import MigrationError

__all__ = ["MigrationSpec", "SpecAtSchema"]


@dataclass(frozen=True)
class MigrationSpec:
    """One chain of revisions that versions every schema a package owns.

    A consumer ships a directory of revision files and builds one spec. The
    revision is a fact about a schema, so it is recorded in a version table
    inside each schema that hosts one of the package's ``schema_tags``. Every
    such schema is gated, upgraded and stamped on its own, see
    :meth:`at_each_schema`.

    Parameters
    ----------
    name : str
        Display name used in messages, for example ``"embedding store"``.
    versions : pathlib.Path
        Directory holding the revision files.
    version_table : str
        Name of the table that records the revision, the same in every schema.
        It is the package's prefix followed by ``_alembic_version``, for
        example ``"my_package_alembic_version"``, never the bare
        ``alembic_version``, which another package may use. A dialect without
        schemas has one namespace, so one table results and no second spec may
        use the name.
    schema_tags : frozenset[str]
        Schema tags the package's tables live in, including those of tables
        built at runtime.
    downgrade : bool
        Whether the consumer supports downgrades. When ``False`` the runner
        refuses to downgrade and the scaffold writes no ``downgrade()``.

    Raises
    ------
    MigrationError
        If ``version_table`` is not a prefix followed by ``_alembic_version``,
        or ``schema_tags`` is empty.
    """

    name: str
    versions: Path
    version_table: str
    schema_tags: frozenset[str]
    downgrade: bool = False

    def __post_init__(self) -> None:
        if not is_version_table(self.version_table):
            raise MigrationError(
                f"The {self.name} version table {self.version_table!r} must be the package's "
                f"prefix followed by {VERSION_TABLE_SUFFIX!r}, because another package may "
                "use the bare name."
            )
        if not self.schema_tags:
            raise MigrationError(f"The {self.name} names no schema tags its tables live in.")

    def at_schema(self, schema: str | None, tags: frozenset[str] = frozenset()) -> SpecAtSchema:
        """This spec at one physical *schema*, hosting the schema *tags*."""
        return SpecAtSchema(self, schema, tags)

    def at_each_schema(self, bind: Bindable) -> tuple[SpecAtSchema, ...]:
        """This spec at every schema *bind* hosts that holds one of its tags.

        Each schema carries the spec's tags hosted there, see
        :func:`hosted_schemas`. A bind that ``create_engine()`` did not build
        carries no tags, so its default schema is kept.
        """
        return tuple(
            self.at_schema(schema, tags & self.schema_tags)
            for schema, tags in hosted_schemas(bind).items()
            if not tags or tags & self.schema_tags
        )


@dataclass(frozen=True)
class SpecAtSchema:
    """A :class:`MigrationSpec` at one physical schema, where its version table lives.

    Attributes
    ----------
    spec : MigrationSpec
    schema : str or None
        Physical schema holding the version table. ``None`` is the connection's
        default schema, and the only namespace on a dialect without schemas.
    tags : frozenset[str]
        Schema tags hosted in *schema*. Revisions read them through
        ``revision_extra("hosted_tags")`` to touch only the tables that live there.
    """

    spec: MigrationSpec
    schema: str | None
    tags: frozenset[str]

    def __str__(self) -> str:
        """Human readable name of the schema for a message."""
        return f"schema {self.schema!r}" if self.schema is not None else "the default schema"
