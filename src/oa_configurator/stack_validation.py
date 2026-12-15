"""Which entries of a stack config may coexist.

:func:`validate_stack` is the one place that decides. It runs four layers in
order and raises one ``ValueError`` listing every violation it found.

shape
    Every reference resolves to an entry of the right kind, and the
    connections of one database entry agree on ``test_only``.
capabilities
    Schemas are only configured where the dialect has them, and their names
    are usable.
placement
    Which physical database and schema each role of each database entry
    lands on. The user is ignored, so one database is one database whoever
    logs in to it. A test connection never addresses a production database.
credentials
    The one place the user decides: two connection entries are duplicates
    only when they address the same database as the same user.

An allowed topology is one these rules do not reject.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .domains.resources.sql import (
    Role,
    default_schema,
    fold_schema_name,
    is_ephemeral_url,
    supports_schemas,
    system_schemas,
)
from .references import mismatched_kind_refs, unresolved_refs

if TYPE_CHECKING:
    from .domains.resources.schema import ConnectionConfig, DatabaseConfig
    from .stack_config import StackConfig

__all__ = ["SchemaOfDatabase", "database_schemas", "validate_stack"]

_MAX_SCHEMA_BYTES = 63


@dataclass(frozen=True)
class SchemaOfDatabase:
    """One schema of one physical database.

    Attributes
    ----------
    database : str
        Physical database key, ``host:port/database``, with the user left out.
    schema : str or None
        Physical schema. An unset schema is the dialect's default schema, and
        None for a dialect without schemas.
    """

    database: str
    schema: str | None

    def describe(self) -> str:
        """Human readable name of this schema for an error message."""
        where = f"schema {self.schema!r}" if self.schema is not None else "the default schema"
        return f"{where} of {self.database}"


def validate_stack(stack: StackConfig) -> None:
    """Reject a stack whose entries cannot coexist.

    Parameters
    ----------
    stack : StackConfig
        The stack to check.

    Raises
    ------
    ValueError
        Listing every violation, one per line. A reference that does not
        resolve is reported alone, since the later checks read through
        references.
    """
    problems = list(check_references(stack))
    if not problems:
        for check in (
            check_entries_share_test_only,
            check_schemas_supported,
            check_schema_names_usable,
            check_test_connections_are_not_production,
            check_schemas_are_unique,
            check_vector_stores_have_their_own_entry,
            check_connection_entries_are_distinct,
        ):
            problems.extend(check(stack))
    if problems:
        raise ValueError("\n".join(problems))


# shape


def check_references(stack: StackConfig) -> Iterator[str]:
    """Every reference names an existing entry of the kind it requires."""
    for section in type(stack).entry_sections():
        for name, entry in getattr(stack, section).items():
            for field_name, value, target in unresolved_refs(entry, stack):
                yield (
                    f"{entry.section}.{name}.{field_name} references unknown "
                    f"{target[:-1]} {value!r}"
                )
            for field_name, value, expected, actual in mismatched_kind_refs(entry, stack):
                yield (
                    f"{entry.section}.{name}.{field_name} requires a {expected.__name__} "
                    f"entry, but {value!r} is a {actual.__name__}"
                )


def check_entries_share_test_only(stack: StackConfig) -> Iterator[str]:
    """Every connection one database entry uses has the same ``test_only``.

    The schema provenance guard re-baselines on drift for a test connection and
    raises for a production one, so an entry mixing the two would apply the
    wrong policy to one of its own roles.
    """
    for name, database in stack.databases.items():
        values: dict[bool, str] = {}
        for connection_name, _ in database.role_placements().values():
            connection = stack.connections.get(connection_name)
            if connection is not None:
                values.setdefault(connection.test_only, connection_name)
        if len(values) > 1:
            yield (
                f"{database.section}.{name}: its connections disagree on test_only ({values}). "
                "Every connection referenced by one database entry must share test_only."
            )


# capabilities


def check_schemas_supported(stack: StackConfig) -> Iterator[str]:
    """A schema is only configured on a connection whose dialect has schemas."""
    for name, database in stack.databases.items():
        for role, field_name in database.schema_fields().items():
            value = getattr(database, field_name)
            connection_name = database.connection_name_for_role(role)
            connection = stack.connections.get(connection_name)
            if value is not None and connection and not supports_schemas(connection.dialect_name):
                yield (
                    f"{database.section}.{name}.{field_name}={value!r} is set, but connection "
                    f"{connection_name!r} ({connection.dialect}) has no schema concept."
                )


def check_schema_names_usable(stack: StackConfig) -> Iterator[str]:
    """A configured schema name is not blank, padded, overlong or a system schema."""
    for name, database in stack.databases.items():
        for role, field_name in database.schema_fields().items():
            value = getattr(database, field_name)
            if value is None:
                continue
            location = f"{database.section}.{name}.{field_name}={value!r}"
            connection = stack.connections.get(database.connection_name_for_role(role))
            if not value.strip() or value != value.strip():
                yield f"{location} must not be empty or have leading/trailing whitespace."
            elif len(value.encode("utf-8")) > _MAX_SCHEMA_BYTES:
                yield (
                    f"{location} is longer than {_MAX_SCHEMA_BYTES} bytes, "
                    "Postgres's own identifier limit."
                )
            elif connection is not None and value.lower() in system_schemas(
                connection.dialect_name
            ):
                yield f"{location} names a system schema reserved by {connection.dialect}."


# placement


def database_schemas(
    stack: StackConfig, database: DatabaseConfig
) -> dict[SchemaOfDatabase, set[Role]]:
    """Every schema of a physical database that the roles of *database* land on, with those roles.

    Ephemeral connections have no such schema, since each one is a database of its own.
    """
    schemas: dict[SchemaOfDatabase, set[Role]] = {}
    for role, (connection_name, schema) in database.role_placements().items():
        connection = stack.connections.get(connection_name)
        if connection is None or is_ephemeral_url(connection.safe_url()):
            continue
        schema_of_database = SchemaOfDatabase(
            connection.physical_key(), _effective_schema(connection, schema)
        )
        schemas.setdefault(schema_of_database, set()).add(role)
    return schemas


def check_schemas_are_unique(stack: StackConfig) -> Iterator[str]:
    """No two database entries land on one schema of one physical database.

    Table names are defined in code, not in the config, so the config cannot
    show that two entries would not create a table of the same name. The
    database does not catch it either: ``create_all`` skips an existing table
    by name without comparing columns, and the clash only surfaces later as a
    failing query. Entries are therefore kept in schemas of their own.

    Several entries may share a schema only when each uses it for its vocab
    role alone, since vocabulary tables are the same in every CDM. The roles
    of a single entry may share a schema. Every other sharing is rejected,
    including a vocab role against another entry's primary or results role,
    a CDM entry against a generic entry, and two generic entries.
    """
    claimants: dict[SchemaOfDatabase, dict[str, set[Role]]] = {}
    for name, database in stack.databases.items():
        for schema, roles in database_schemas(stack, database).items():
            claimants.setdefault(schema, {})[name] = roles
    for schema, claims in claimants.items():
        for first, second in itertools.combinations(claims, 2):
            if claims[first] == claims[second] == {Role.VOCAB}:
                continue
            section = stack.databases[first].section
            yield (
                f"{section}.{first} and {section}.{second} both place "
                f"tables in {schema.describe()}. Entries cannot share a schema, because "
                "table names are defined in code and cannot be guaranteed unique. Give "
                "one entry its own schema or its own database."
            )


def check_vector_stores_have_their_own_entry(stack: StackConfig) -> Iterator[str]:
    """Each vector store is backed by a database entry of its own."""
    backing: dict[str, str] = {}
    for name, store in stack.vector_stores.items():
        first = backing.setdefault(store.database, name)
        if first != name:
            yield (
                f"{store.section}.{first} and {store.section}.{name} are both backed by the "
                f"same database entry {store.database!r}. Each vector store needs its own "
                "database entry."
            )


def check_test_connections_are_not_production(stack: StackConfig) -> Iterator[str]:
    """No test connection addresses the same database as a production connection.

    The ``test_only`` flag is the switch that lets the schema provenance guard
    re-baseline, so a test connection on a production database could
    silently overwrite its provenance rows.
    """
    production: dict[str, str] = {}
    for name, connection in _persistent(stack):
        if not connection.test_only:
            production.setdefault(connection.physical_key(), name)
    for name, connection in _persistent(stack):
        other = production.get(connection.physical_key())
        if connection.test_only and other is not None:
            yield (
                f"{connection.section}.{name} is test_only but describes the same physical "
                f"database as {connection.section}.{other} (same dialect, host, port, and "
                "database), which is not test_only. A test_only connection must never "
                "be able to re-baseline a production database's schema provenance."
            )


# credentials


def check_connection_entries_are_distinct(stack: StackConfig) -> Iterator[str]:
    """No two production connection entries address one database as one user.

    Two entries for one database under different users are legitimate, for
    example a reader and a writer. Test connections are exempt because tests
    clone the available test server under several names.
    """
    seen: dict[tuple[str, str | None], str] = {}
    for name, connection in _persistent(stack):
        if connection.test_only:
            continue
        identity = connection.physical_identity()
        if identity in seen:
            yield (
                f"{connection.section}.{name} describes the same connection as "
                f"{connection.section}.{seen[identity]} (same dialect, host, port, database, "
                "and user). Give it different credentials, or remove the duplicate."
            )
        seen[identity] = name


# helpers


def _persistent(stack: StackConfig):
    return (
        (name, connection)
        for name, connection in stack.connections.items()
        if not is_ephemeral_url(connection.safe_url())
    )


def _effective_schema(connection: ConnectionConfig, schema: str | None) -> str | None:
    """*schema* as the database identifies it: the dialect default when unset, None without schemas."""
    if not supports_schemas(connection.dialect_name):
        return None
    effective = schema if schema is not None else default_schema(connection.dialect_name)
    return None if effective is None else fold_schema_name(effective, connection.dialect_name)
