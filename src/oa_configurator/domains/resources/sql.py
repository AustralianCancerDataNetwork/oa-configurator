"""Schema-aware SQL primitives.

schema_translate_map (built in schema.py) only translates Table/Sequence/
Enum-derived Core constructs, never raw text()/table() or Inspector calls.
These primitives close that gap.

Base layer: schema.py imports from here, not the other way around, so
Role lives here rather than in schema.py.
"""

from __future__ import annotations

import functools
import ipaddress
import logging
import re
import socket
import string
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, overload

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import CompileError, InvalidRequestError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import AddConstraint, CreateIndex, DropConstraint
from sqlalchemy.sql.compiler import IdentifierPreparer

# Broader than a literal SQLAlchemy "bind" (Engine | Connection): a Session
# isn't one, it has one. _as_bind() reduces any Bindable down to that.
Bindable = Engine | Connection | Session

# SQLAlchemy's own execution_options key for schema translation
SCHEMA_TRANSLATE_MAP_KEY = "schema_translate_map"

# Provenance context on execution options for create_engine()
# without threading through an entire resolved DB config.
EXECUTION_OPTION_DATABASE_CONFIG_NAME = "oa_configurator_database_config_name"
EXECUTION_OPTION_TEST_ONLY = "oa_configurator_test_only"
EXECUTION_OPTION_ROLE = "oa_configurator_role"
EXECUTION_OPTION_HOSTED_TAGS = "oa_configurator_hosted_tags"

logger = logging.getLogger(__name__)

# normalized_type() result for a column type the database reports but
# SQLAlchemy does not recognize. Angle brackets cannot occur in a type name.
UNRECOGNIZED_TYPE: Final = "<unrecognized>"

# sa.Index.info key acknowledging that something other than DuckDB
# enforces a partial unique index's uniqueness.
DUCKDB_PARTIAL_INDEX_POLICY_KEY = "duckdb_partial_index_policy"
DUCKDB_PARTIAL_INDEX_POLICY_APPLICATION_ENFORCED = "application_enforced"


class Role(StrEnum):
    """Pre-determined logical schema tags for consumers.
    Each tag corresponds to a configurable schema name (depending
    on the database's type [Database vs. CDMDatabase]):
    - Role.PRIMARY -> schema or cdm_schema: primary tables
    - Role.VOCAB -> vocab_schema: vocabulary tables
    - Role.RESULTS -> results_schema: results tables

    Also disambiguates which physical connection to use on a CDMDatabase:
    Role.PRIMARY and Role.VOCAB each select a connection
    (connection_for_role, create_engine(role=...)); Role.RESULTS has no
    connection of its own and always resolves through Role.PRIMARY's.
    """

    PRIMARY = "primary"
    VOCAB = "vocab"
    RESULTS = "results"


class Dialect(StrEnum):
    """SQLAlchemy backend names (``Engine.dialect.name`` / ``get_backend_name()``)
    this codebase recognizes, independent of the driver.

    Distinct from ``ConnectionConfig.dialect``, which stays a free-form
    string to carry a driver suffix such as ``"postgresql+psycopg"``.
    """

    POSTGRESQL = "postgresql"
    SQLITE = "sqlite"
    DUCKDB = "duckdb"


@dataclass(frozen=True)
class DialectProfile:
    """Per-dialect facts this codebase needs, none of which vary by behavior.

    A plain data registry rather than a per-dialect class hierarchy: nothing
    here is a method that differs in *logic* per dialect (that's what
    OMOP_Alchemy's ``Backend`` split is for), it's static facts looked up by
    dialect name.

    Attributes
    ----------
    system_schemas : frozenset[str]
        Schema names this dialect reserves for its own internal catalogs.
    supports_schemas : bool
        Whether the dialect has a genuine multi-schema concept at all.
    requires_host : bool
        Whether this dialect needs a real network host to connect (a
        server-based RDBMS), as opposed to a local file/embedded database
        (e.g. SQLite) that connects via a path instead. Defaults to True,
        since server-based dialects are the common case; a file-based
        dialect's profile overrides it explicitly.
    default_schema : str or None
        This dialect's own literal default schema name (e.g. Postgres's
        "public"), independent of any live connection's search_path. None for
        a dialect with no real multi-schema concept, or none fixed by the
        dialect itself. A live ``Inspector.default_schema_name`` can be misled
        by a role named like a schema; this is a dialect-level cross-check for
        that, not a substitute for it.
    default_port : int or None
        Port this dialect's client library connects to when a URL omits one
        (e.g. libpq's 5432). None for a dialect that takes no port. Used to
        make an omitted port and an explicitly-stated default port compare
        as the same physical address.
    reflected_type_names : dict[str, str]
        Declared type names whose reflection reports a different type. Each
        key is a regular expression matched against the compiled, lowercased
        type name with spaces removed, such as ``"text"`` or
        ``"varchar\\(\\d+\\)"``. Each value is the name reflection reports
        and may refer to groups of the key, such as ``"numeric(\\1,0)"``. The
        first matching key applies. A name with no match reflects as itself.
    schema_names_are_catalog_qualified : bool
        Whether ``Inspector.get_schema_names()`` returns names prefixed with
        a catalog (e.g. ``"mydb.main"``) rather than a bare schema name.
    supports_cross_schema_fks : bool
        Whether a foreign key may reference another physical schema in the
        same physical database. False for a dialect that rejects such a
        key outright, even though two distinct logical tags may still
        share one physical schema and need no cross-schema key at all.
    folds_schema_names : bool
        Whether the dialect folds schema names to lowercase, quoted or not,
        so that differently cased spellings name one schema. Only ASCII
        letters are folded.
    supports_grants : bool
        Whether the dialect has per-table privileges set with ``GRANT``.
    """

    system_schemas: frozenset[str]
    supports_schemas: bool
    requires_host: bool = True
    default_schema: str | None = None
    default_port: int | None = None
    reflected_type_names: dict[str, str] = field(default_factory=dict)
    schema_names_are_catalog_qualified: bool = False
    supports_cross_schema_fks: bool = True
    folds_schema_names: bool = False
    supports_grants: bool = False


_ASCII_LOWERCASE: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)

_DIALECT_PROFILES: dict[str, DialectProfile] = {
    Dialect.POSTGRESQL: DialectProfile(
        system_schemas=frozenset({"information_schema", "pg_catalog", "pg_toast"}),
        supports_schemas=True,
        default_schema="public",
        default_port=5432,
        reflected_type_names={
            r"float\((?:[1-9]|1\d|2[0-4])\)": "real",
            r"float(?:\(\d+\))?": "doubleprecision",
            r"(?:numeric|decimal)\((\d+)\)": r"numeric(\1,0)",
            r"decimal\((\d+),(\d+)\)": r"numeric(\1,\2)",
            "decimal": "numeric",
            r"n?char": "char(1)",
            r"nchar\((\d+)\)": r"char(\1)",
        },
        supports_grants=True,
    ),
    Dialect.SQLITE: DialectProfile(
        system_schemas=frozenset(),
        supports_schemas=False,
        requires_host=False,
        reflected_type_names={"doubleprecision": "real"},
        supports_cross_schema_fks=False,
    ),
    Dialect.DUCKDB: DialectProfile(
        # Catalog-qualified (see get_system_schemas() of DuckDBDialect)
        system_schemas=frozenset({"system.information_schema", "system.main", "temp.main"}),
        supports_schemas=True,
        requires_host=False,
        default_schema="main",
        reflected_type_names={
            r"n?varchar\(\d+\)": "varchar",
            r"n?char(?:\(\d+\))?": "varchar",
            "text": "varchar",
            r"(?:numeric|decimal)\((\d+)\)": r"numeric(\1,0)",
            r"decimal\((\d+),(\d+)\)": r"numeric(\1,\2)",
            "float": "real",
            "doubleprecision": "double",
        },
        schema_names_are_catalog_qualified=True,
        supports_cross_schema_fks=False,
        folds_schema_names=True,
    ),
}


def _profile_for(dialect_name: str) -> DialectProfile:
    """DialectProfile for dialect_name.

    Raises
    ------
    ValueError
        If dialect_name isn't registered in _DIALECT_PROFILES. Deliberately
        not a silent fallback: this codebase only supports the dialects it
        actually models, and guessing schema behavior for one it doesn't
        would be worse than failing loudly at the point of use.
    """
    try:
        return _DIALECT_PROFILES[dialect_name]
    except KeyError:
        raise ValueError(
            f"Unsupported dialect {dialect_name!r}. Supported: "
            f"{sorted(str(d) for d in _DIALECT_PROFILES)}."
        ) from None


@contextmanager
def preserve_create_rules(metadata: sa.MetaData) -> Generator[None, None, None]:
    """Keep ``create_all()`` and ``drop_all()`` from changing *metadata* for later calls.

    On a dialect that supports ``ALTER``, SQLAlchemy defers circular foreign keys
    through ``AddConstraint``, which sets a private ``_create_rule`` on each deferred
    constraint. A later ``create_all()`` on a dialect without ``ALTER`` then omits
    those foreign keys silently. This restores every constraint's ``_create_rule``
    on exit.

    Parameters
    ----------
    metadata : sqlalchemy.MetaData
        Metadata whose constraints are saved on entry and restored on exit.

    Examples
    --------
    >>> with preserve_create_rules(Base.metadata):  # doctest: +SKIP
    ...     Base.metadata.create_all(engine)
    """
    saved = [
        (constraint, constraint._create_rule)
        for table in metadata.tables.values()
        for constraint in table.constraints
    ]
    try:
        yield
    finally:
        for constraint, rule in saved:
            constraint._create_rule = rule


@compiles(AddConstraint, Dialect.DUCKDB)
def _skip_deferred_fk_on_duckdb(element: AddConstraint, compiler, **kw) -> str:
    """No-op a deferred ``ALTER TABLE ADD CONSTRAINT`` FK: DuckDB can't execute it.

    Constructing ``AddConstraint`` already set the constraint's
    ``_create_rule`` to permanently exclude it from any future inline
    ``CREATE TABLE`` rendering. Has to be undone as otherwise a later
    ``create_all()`` against any dialect in the same process would
    silently drop the constraint instead of deferring it again.
    """
    if isinstance(element.element, sa.ForeignKeyConstraint):
        element.element._create_rule = None
        return "SELECT 1"
    return compiler.visit_add_constraint(element, **kw)


@compiles(DropConstraint, Dialect.DUCKDB)
def _skip_dropped_fk_on_duckdb(element: DropConstraint, compiler, **kw) -> str:
    """No-op dropping a deferred FK: DuckDB can't execute ``ALTER TABLE DROP CONSTRAINT``.
    Symmetric with :func:`_skip_deferred_fk_on_duckdb`
    """
    if isinstance(element.element, sa.ForeignKeyConstraint):
        return "SELECT 1"
    return compiler.visit_drop_constraint(element, **kw)


@compiles(CreateIndex, Dialect.DUCKDB)
def _skip_partial_index_on_duckdb(element: CreateIndex, compiler, **kw) -> str:
    """No-op a partial (``WHERE``-filtered) index: DuckDB has no partial-index support.

    Detects a ``postgresql_where`` or ``sqlite_where`` predicate on the
    index. A non-unique match is skipped with a warning. A unique match is
    skipped only with ``info={DUCKDB_PARTIAL_INDEX_POLICY_KEY:
    DUCKDB_PARTIAL_INDEX_POLICY_APPLICATION_ENFORCED}`` set on the index;
    otherwise it raises ``CompileError``.
    """
    index = element.element
    is_partial = any(
        index.dialect_options[dialect]["where"] is not None for dialect in ("postgresql", "sqlite")
    )
    if not is_partial:
        return compiler.visit_create_index(element, **kw)

    table_name = index.table.fullname if index.table is not None else "<unbound>"
    if not index.unique:
        logger.warning(
            "Omitting unsupported partial index %s on %s for DuckDB", index.name, table_name
        )
        return "SELECT 1"

    policy = index.info.get(DUCKDB_PARTIAL_INDEX_POLICY_KEY)
    if policy != DUCKDB_PARTIAL_INDEX_POLICY_APPLICATION_ENFORCED:
        raise CompileError(
            f"DuckDB cannot create partial unique index {index.name!r} on {table_name!r}. "
            f"If something else enforces this uniqueness, set "
            f"info={{{DUCKDB_PARTIAL_INDEX_POLICY_KEY!r}: "
            f"{DUCKDB_PARTIAL_INDEX_POLICY_APPLICATION_ENFORCED!r}}} on the index to acknowledge "
            "that and omit it for DuckDB; otherwise use a database that supports partial indexes."
        )
    logger.info(
        "Omitting DuckDB partial unique index %s on %s under its application-enforced policy",
        index.name,
        table_name,
    )
    return "SELECT 1"


@compiles(sa.Numeric, Dialect.DUCKDB)
@compiles(sa.NUMERIC, Dialect.DUCKDB)
@compiles(sa.DECIMAL, Dialect.DUCKDB)
def _require_duckdb_numeric_precision(type_: sa.Numeric, compiler, **kw) -> str:
    """Require an explicit precision/scale: DuckDB's bare NUMERIC is DECIMAL(18,3).

    Rendering a reasonable default instead (e.g. DOUBLE) would still be
    silently wrong for an exact-decimal use case (float imprecision instead
    of decimal truncation); raising forces the caller to state what they
    actually need.
    """
    if type_.precision is None:
        raise CompileError(
            "DuckDB Numeric columns require explicit precision and scale, e.g. "
            "Numeric(18, 6); a bare Numeric() can silently round decimal values."
        )
    return compiler.visit_NUMERIC(type_, **kw)


@compiles(sa.schema.CreateTable, Dialect.DUCKDB)
def _reject_unsupported_duckdb_fk_actions(element: sa.schema.CreateTable, compiler, **kw) -> str:
    """Raise before DDL if a foreign key requests an ON DELETE/UPDATE action DuckDB can't execute."""
    unsupported = {"CASCADE", "SET NULL", "SET DEFAULT"}
    for constraint in element.element.foreign_key_constraints:
        for foreign_key in constraint.elements:
            for event_name, action in (
                ("DELETE", foreign_key.ondelete),
                ("UPDATE", foreign_key.onupdate),
            ):
                if (action or "").upper() in unsupported:
                    raise CompileError(
                        f"DuckDB does not support ON {event_name} {action} on foreign key "
                        f"{constraint.name or '<unnamed>'!r} in table {element.element.fullname!r}. "
                        "Remove the action or use a database that supports it."
                    )
    return compiler.visit_create_table(element, **kw)


@compiles(sa.Computed, Dialect.DUCKDB)
def _virtual_computed_column_on_duckdb(element: sa.Computed, compiler, **kw) -> str:
    """Render a computed column as ``VIRTUAL``: DuckDB has no ``STORED`` support."""
    if element.persisted is True:
        raise CompileError(
            "DuckDB computed columns do not support 'stored' persistence; "
            "set the 'persisted' flag to None or False for DuckDB support."
        )
    if element.column is not None and element.column.nullable is False:
        raise CompileError(
            "DuckDB does not support constraints (e.g. NOT NULL) on a generated "
            "column; set the column's 'nullable' flag to True for DuckDB support."
        )
    rendered = compiler.sql_compiler.process(
        element.sqltext, include_table=False, literal_binds=True
    )
    return f"GENERATED ALWAYS AS ({rendered}) VIRTUAL"


@overload
def _as_bind(bindable: Engine) -> Engine: ...
@overload
def _as_bind(bindable: Connection | Session) -> Connection: ...
def _as_bind(bindable: Bindable) -> Engine | Connection:
    """Reduce bindable to an Engine/Connection.

    Notes
    -----
    On SQLite's SingletonThreadPool, Session.get_bind() can return
    the same underlying DBAPI connection the session already uses.
    If the inspector's wrapper around it is closed, it rolls back
    the session's own uncommitted work.
    Solution: Return Session.connection() instead.
    """
    if isinstance(bindable, Session):
        return bindable.connection()
    return bindable


@contextmanager
def open_connection(bindable: Bindable) -> Generator[Connection, None, None]:
    """Opens its own transaction for an Engine, or uses an already-open
    Connection or Session directly, participating in the caller's own
    transaction.

    Parameters
    ----------
    bindable : sqlalchemy.engine.Engine, sqlalchemy.engine.Connection, or sqlalchemy.orm.Session
        An Engine opens a new connection and transaction scoped to this
        context manager, committing on a clean exit. A Connection is
        forwarded as-is; its transaction is owned by the caller, and
        passing the same Connection into several calls groups them into
        one shared transaction. A Session reduces to its own live
        connection (via _as_bind), same ownership as a Connection: its
        transaction is the Session's own, not opened or committed here.

    Yields
    ------
    sqlalchemy.engine.Connection
    """
    if isinstance(bindable, Engine):
        with bindable.begin() as connection:
            yield connection
    else:
        yield _as_bind(bindable)


def qualified(
    bindable: Bindable | IdentifierPreparer, name: str, *, physical_schema: str | None
) -> str:
    """Quoted, schema-qualified identifier, for raw SQL that's genuinely unavoidable.
    Utilises IdentifierPreparer.format_table to quote the name according to the dialect's rules.
    Parameters
    ----------
    bindable : Engine | Connection | Session | IdentifierPreparer
        The SQLAlchemy object whose dialect is used to quote the name, or an
        already-resolved IdentifierPreparer directly, for a caller with no
        live bindable in hand (e.g. a dialect-only preparer built ahead of
        any connection).
    name : str
        Unqualified identifier to quote.
    physical_schema : str or None
        The already-resolved schema to prefix with, or None for an
        unqualified name.

    Returns
    -------
    str
        The quoted identifier, schema-prefixed unless *physical_schema* is
        ``None``, e.g. ``"myschema"."mytable"`` or ``"mytable"``.
    """
    preparer = (
        bindable
        if isinstance(bindable, IdentifierPreparer)
        else _as_bind(bindable).dialect.identifier_preparer
    )
    return preparer.format_table(sa.table(name, schema=physical_schema))


def supports_schemas(bindable: Bindable | str) -> bool:
    """True if the dialect has a genuine multi-schema concept.

    Parameters
    ----------
    bindable : Engine | Connection | Session | str
        A live bindable, or a dialect name directly (e.g. "sqlite"),
        for a caller that only has a `ResolvedConnection`/URL in hand and
        doesn't need (or want) to build an engine just to ask this.

    Notes
    -----
    False for SQLite, as:
    - every table lives in one flat file-level namespace, and
    - it can't create an inline FK across a schema boundary even when
    schema_translate_map resolves both sides to the same connection.
    """
    dialect_name = bindable if isinstance(bindable, str) else _as_bind(bindable).dialect.name
    return _profile_for(dialect_name).supports_schemas


def default_schema(bindable: Bindable | str) -> str | None:
    """The dialect's own default schema name, or None when it has none fixed.

    Parameters
    ----------
    bindable : Engine | Connection | Session | str
        A live bindable, or a dialect name directly.
    """
    dialect_name = bindable if isinstance(bindable, str) else _as_bind(bindable).dialect.name
    return _profile_for(dialect_name).default_schema


def fold_schema_name(schema: str, dialect_name: str) -> str:
    """*schema* as the dialect identifies it, so equal results name one schema.

    Parameters
    ----------
    schema : str
        A physical schema name.
    dialect_name : str
        Dialect name, such as "duckdb".
    """
    if not _profile_for(dialect_name).folds_schema_names:
        return schema
    return schema.translate(_ASCII_LOWERCASE)


def schema_if_supported(physical_schema: str | None, bindable: Bindable | str) -> str | None:
    """physical_schema if bindable's dialect has a genuine multi-schema concept, else None."""
    return physical_schema if supports_schemas(bindable) else None


@functools.lru_cache(maxsize=256)
def canonical_host(host: str | None) -> str | None:
    """*host* resolved to a canonical IP via DNS, or *host* unchanged if
    resolution fails.

    Collapses the common host-alias case (the same server reached as a
    hostname and as its IP, or via two hostnames resolving to one IP) into one
    identity, so identity comparisons that key on host (see
    :func:`connection_key`) aren't fooled by spelling alone.

    Soft-fails on an unreachable or unresolvable host (e.g. a deliberately
    broken host in a test) by returning it unchanged, rather than raising:
    callers that compare identities still get a usable value, just without
    alias collapsing for that one host.
    """
    if host is None:
        return None
    try:
        addresses = {
            ipaddress.ip_address(result[4][0])
            for result in socket.getaddrinfo(host.strip("[]"), None, type=socket.SOCK_STREAM)
        }
    except OSError:
        return host
    if addresses and all(address.is_loopback for address in addresses):
        return "loopback"
    return min(str(address) for address in addresses) if addresses else host


def host_is_resolvable(host: str | None) -> bool:
    """Whether *host* resolves to at least one IPv4 or IPv6 address."""
    if host is None:
        return False
    try:
        socket.getaddrinfo(host.strip("[]"), None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return True


def canonical_port(dialect_name: str, port: int | None) -> int | None:
    """*port*, or the dialect's own default when *port* is unset.

    An omitted port and an explicitly-stated default port address the same
    server, so identity comparisons must not treat them as different.

    Parameters
    ----------
    dialect_name : str
        SQLAlchemy backend name, as :class:`Dialect` spells it.
    port : int or None
        Port as configured, which may be unset.

    Returns
    -------
    int or None
        None only for a dialect that takes no port at all.
    """
    return port if port is not None else _profile_for(dialect_name).default_port


def connection_key(url: sa.URL) -> str:
    """Physical identity of the database *url* addresses.

    Notes
    -----
    The single primitive every "is this the same physical database" check
    uses, so they cannot disagree. Driver and credentials are ignored, so
    the same database reached through another driver or as another user
    yields the same key; the host goes through :func:`canonical_host` and
    the port through :func:`canonical_port`, so neither host spelling nor
    an omitted default port splits one database into two identities.

    Parameters
    ----------
    url : sqlalchemy.URL

    Returns
    -------
    str
        ``"<host>:<port>/<database>"``, empty parts left blank.
    """
    backend = url.get_backend_name()
    if url.host is None and not requires_host(backend) and not is_ephemeral_url(url):
        # A file database is identified by its resolved path, not by how it is spelled.
        return f":/{Path(url.database or '').expanduser().resolve()}"
    port = canonical_port(backend, url.port)
    return f"{canonical_host(url.host) or ''}:{port or ''}/{url.database or ''}"


def is_ephemeral_url(safe_url: str | sa.URL) -> bool:
    """True if *safe_url* names a database that cannot be shared across
    independently-built engines.

    SQLite ``:memory:`` (plain, ``file::memory:`` shared-cache, or
    ``mode=memory`` URI) and DuckDB ``:memory:`` databases are ephemeral
    this way: a second engine pointed at the same URL gets its own,
    disconnected, empty database rather than reconnecting to the first
    one's data. A caller that needs two engines to see the same ephemeral
    database must instead share one already-built engine or connection
    between them.

    Parameters
    ----------
    safe_url : str or sqlalchemy.URL
        Database URL, with or without credentials.

    Returns
    -------
    bool

    Notes
    -----
    Classification reads the parsed URL's own components rather than its
    rendered string. SQLAlchemy 2.1 percent-encodes ``:memory:`` when
    rendering (``sqlite:///%3Amemory%3A``), so a string match would stop
    recognising in-memory databases on that version.
    """
    url = safe_url if isinstance(safe_url, sa.URL) else sa.make_url(safe_url)
    backend = url.get_backend_name()
    if backend not in (Dialect.SQLITE, Dialect.DUCKDB):
        return False
    database = url.database
    if database is None or database in ("", ":memory:"):
        return True
    if backend == Dialect.DUCKDB:
        return False  # no mode=memory URI variant; only the literal spelling above
    mode = url.query.get("mode")
    modes = (mode,) if isinstance(mode, str) else (mode or ())
    return ":memory:" in database or "memory" in modes


def declared_schema_tags(tables: Iterable[sa.Table]) -> set[str]:
    """Every schema tag tables declare (Table.schema), skipping untagged tables.

    Parameters
    ----------
    tables : Iterable[sqlalchemy.Table]
        Tables to scan, e.g. ``metadata.tables.values()`` or any subset of it.

    Returns
    -------
    set[str]
        Every distinct non-None Table.schema value among tables.
    """
    return {table.schema for table in tables if table.schema is not None}


def requires_host(bindable: Bindable | str) -> bool:
    """True if the dialect needs a real network host to connect, rather than
    a local file/embedded database (e.g. SQLite).

    Parameters
    ----------
    bindable : Engine | Connection | Session | str
        A live bindable, or a bare dialect name directly (e.g. "sqlite").
    """
    dialect_name = bindable if isinstance(bindable, str) else _as_bind(bindable).dialect.name
    return _profile_for(dialect_name).requires_host


def normalized_type(type_: sa.types.TypeEngine[Any], dialect: sa.engine.Dialect) -> str:
    """Return the comparison form of *type_* as *dialect* would report it.

    Compiles *type_* for *dialect*, lowercases it and removes spaces. A declared
    type and the type reflected back from the database compare equal when their
    normalized forms are equal.

    Parameters
    ----------
    type_ : sqlalchemy.types.TypeEngine
        A declared or reflected column type.
    dialect : sqlalchemy.engine.Dialect
        The dialect of the database the type is declared on or reflected from.

    Returns
    -------
    str
        The normalized type name, or ``UNRECOGNIZED_TYPE`` when *type_* is a
        ``NullType``, which is what reflection returns for a database type
        SQLAlchemy does not know. Callers skip such a column instead of
        reporting it as drift.

    Notes
    -----
    The name is replaced by the first matching entry of the dialect's
    ``reflected_type_names``, which lists the declared names that reflection
    reports differently. Other names are returned as compiled.
    """
    if isinstance(type_, sa.types.NullType):
        return UNRECOGNIZED_TYPE
    normalized = type_.compile(dialect=dialect).lower().replace(" ", "")
    for pattern, reflected in _profile_for(dialect.name).reflected_type_names.items():
        if match := re.fullmatch(pattern, normalized):
            return match.expand(reflected)
    return normalized


def system_schemas(bindable: Bindable | str) -> frozenset[str]:
    """Schema names *bindable*'s dialect reserves for its own internal catalogs.

    Parameters
    ----------
    bindable : Engine | Connection | Session | str
        A live bindable, or a bare dialect name directly (e.g. "postgresql").
    """
    dialect_name = bindable if isinstance(bindable, str) else _as_bind(bindable).dialect.name
    return _profile_for(dialect_name).system_schemas


def ensure_schema(bindable: Engine | Connection, physical_schema: str | None) -> None:
    """CREATE SCHEMA IF NOT EXISTS, for Postgres and SQLite; not validated
    for other dialects.

    Given a Connection, executes directly on it (no nested transaction),
    so it participates in a caller's already-open transaction. Given an
    Engine, opens its own short-lived transaction.

    No-ops on a dialect with no multi-schema concept (e.g. SQLite), when
    physical_schema is None, or when physical_schema is that dialect's own
    default schema (e.g. Postgres's "public").

    Notes
    -----
    Unlike the schema primitives above, this parameter is required, not inferred,
    since creating the wrong schema by silent inference would be far worse
    than a missing default.
    """
    if physical_schema is None:
        return
    bind = _as_bind(bindable)
    if not _profile_for(bind.dialect.name).supports_schemas:
        return
    if physical_schema == sa.inspect(bind).default_schema_name:
        return
    if sa.inspect(bind).has_schema(physical_schema):
        return
    ddl = sa.schema.CreateSchema(physical_schema, if_not_exists=True)
    if isinstance(bind, Engine):
        with bind.begin() as conn:
            conn.execute(ddl)
    else:
        bind.execute(ddl)


def enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
    """Turn on foreign key enforcement for a new SQLite connection.

    Parameters
    ----------
    dbapi_connection : Any
        The new DBAPI connection.
    _connection_record : Any
        The pool's record for the connection. Unused.

    Notes
    -----
    Has the signature of SQLAlchemy's ``connect`` event. SQLite ignores the
    pragma inside an open transaction, so it must run before the first statement.
    """
    dbapi_connection.execute("PRAGMA foreign_keys = ON")


@contextmanager
def autocommit_connection(bindable: Engine | Connection) -> Generator[Connection, None, None]:
    """Yield a ``Connection`` in ``AUTOCOMMIT`` isolation mode.

    Parameters
    ----------
    bindable : sqlalchemy.engine.Engine or sqlalchemy.engine.Connection
        Given an ``Engine``, opens a new connection for the duration of the
        ``with`` block and closes it on exit. Given an already-open
        ``Connection``, yields it with the isolation level overridden,
        restored to what it was on exit rather than left mutated for the
        rest of the connection's life.

    Notes
    -----
    - ``Connection`` has no ``.connect()`` of its own, so the two bindable
      arg types need different handling rather than one blind call chain.
    - The connection must not already have an active transaction:
      SQLAlchemy refuses to change ``isolation_level`` once one has started.

    Yields
    ------
    sqlalchemy.engine.Connection
    """
    bind = _as_bind(bindable)
    if isinstance(bind, Engine):
        connection = bind.connect()
        try:
            connection.execution_options(isolation_level="AUTOCOMMIT")
            yield connection
        finally:
            connection.close()
        return

    if bind.in_transaction():
        raise InvalidRequestError(
            "autocommit_connection() was given a Connection that already has an "
            "active transaction. Isolation level can't change mid-transaction; "
            "pass a fresh Connection or roll back first."
        )
    previous_isolation_level = bind.get_execution_options().get("isolation_level")
    if previous_isolation_level is None:
        previous_isolation_level = bind.get_isolation_level()
    bind.execution_options(isolation_level="AUTOCOMMIT")
    try:
        yield bind
    finally:
        bind.rollback()
        bind.execution_options(isolation_level=previous_isolation_level)


def table_of(model: type) -> sa.Table:
    """Return the one table an ORM class stores its rows in.

    Parameters
    ----------
    model : type
        An ORM class whose rows live in a single table. This holds for a plain
        model and for a single-table-inheritance subclass, which shares its
        parent's table.

    Returns
    -------
    sqlalchemy.Table
        The table, typed as a table so that ``.c``, ``.schema`` and
        ``.primary_key`` need no cast.

    Raises
    ------
    TypeError
        If *model* is not an ORM class, or if its rows span several tables, as
        for a joined-inheritance subclass (parent table joined with its own).

    Notes
    -----
    The table is read from the mapper, not from ``__table__``. For a
    joined-inheritance subclass ``__table__`` is only the subclass's own table,
    and an unmapped class may carry a ``__table__`` that no mapper uses. For
    plain models and single-table subclasses the result is the same object as
    ``__table__``, so schema and ``schema_translate_map`` behaviour are
    unchanged.
    """
    mapper = sa.inspect(model, raiseerr=False)
    if mapper is None:
        raise TypeError(f"{model.__qualname__} is not a mapped ORM class")
    table = mapper.persist_selectable
    if not isinstance(table, sa.Table):
        raise TypeError(
            f"{model.__qualname__} stores its rows in a {type(table).__name__} "
            "of several tables, not in a single table"
        )
    return table
