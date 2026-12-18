"""Read, move, check and scaffold the schema revisions of a database."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from threading import Lock
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Connection, Engine, MetaData, Table, inspect
from sqlalchemy.exc import DBAPIError, ProgrammingError

from ..domains.resources.schema_registry import is_insufficient_privilege
from ..domains.resources.sql import Bindable, _as_bind, _profile_for, open_connection
from .errors import MigrationError, SchemaRevisionError
from .spec import MigrationSpec, SpecAtSchema

__all__ = [
    "BASE",
    "HEAD",
    "IsNew",
    "Revision",
    "RevisionState",
    "RevisionStatus",
    "UpgradeResult",
    "current_revision",
    "downgrade",
    "ensure_revision",
    "head_revision",
    "history",
    "holds_no_tables_of",
    "hosts",
    "new_revision",
    "pending",
    "revision_extra",
    "revision_status",
    "stamp",
    "upgrade",
    "upgrade_or_stamp",
    "validate_chain",
]

HEAD = "head"
HOSTED_TAGS = "hosted_tags"
BASE = "base"
_ENV_DIR = Path(__file__).parent / "alembic_env"
_ID_WIDTH = 4


@dataclass(frozen=True)
class Revision:
    """One schema revision.

    Attributes
    ----------
    revision : str
        Revision id.
    description : str
        First line of the revision's docstring.
    """

    revision: str
    description: str


def _config(versions: Path, *, downgrade: bool = False) -> Config:
    config = Config()
    config.set_main_option("script_location", str(_ENV_DIR))
    config.set_main_option("version_locations", str(versions))
    config.set_main_option("path_separator", "os")
    config.set_main_option("file_template", "%%(rev)s_%%(slug)s")
    config.attributes["downgrade"] = downgrade
    return config


def _scripts(spec: MigrationSpec) -> ScriptDirectory:
    return ScriptDirectory.from_config(_config(spec.versions))


def history(spec: MigrationSpec) -> tuple[Revision, ...]:
    """All revisions of ``spec``, oldest first.

    Raises
    ------
    MigrationError
        If the revisions form more than one branch.
    """
    scripts = _scripts(spec)
    if len(scripts.get_heads()) > 1:
        raise MigrationError(
            f"The {spec.name} revisions have more than one head. Branches are not supported."
        )
    return tuple(
        Revision(script.revision, script.doc or "")
        for script in reversed(list(scripts.walk_revisions()))
    )


def head_revision(spec: MigrationSpec) -> str:
    """Latest revision of ``spec``.

    Raises
    ------
    MigrationError
        If ``spec`` has no revisions or more than one branch.
    """
    chain = history(spec)
    if not chain:
        raise MigrationError(f"The {spec.name} has no revisions in {spec.versions}.")
    return chain[-1].revision


def _ids(spec: MigrationSpec) -> list[str]:
    return [revision.revision for revision in history(spec)]


def current_revision(spec_at_schema: SpecAtSchema, bind: Bindable) -> str | None:
    """Revision recorded in one schema, or ``None`` when it records none.

    Parameters
    ----------
    spec_at_schema : SpecAtSchema
        The spec at the schema to read, see :meth:`MigrationSpec.at_each_schema`.
    bind : Engine, Connection or Session

    Raises
    ------
    MigrationError
        If the login of ``bind`` may not read the version table.
    """
    spec = spec_at_schema.spec
    options = {"version_table": spec.version_table, "version_table_schema": spec_at_schema.schema}
    table = ".".join(filter(None, (spec_at_schema.schema, spec.version_table)))
    remedy = (
        f"Grant it SELECT on {table}, or have the owner run ALTER DEFAULT PRIVILEGES GRANT "
        f"SELECT ON TABLES TO {_as_bind(bind).engine.url.username} before creating it."
    )
    with (
        _privilege_errors(spec_at_schema, bind, "read the revision of", remedy),
        open_connection(bind) as connection,
    ):
        return MigrationContext.configure(connection, opts=options).get_current_revision()


def _position(spec: MigrationSpec, revision: str | None) -> int:
    """Index of ``revision`` in the chain, with ``-1`` for the state before the first revision."""
    ids = _ids(spec)
    if revision is None or revision == BASE:
        return -1
    if revision == HEAD:
        return len(ids) - 1
    if revision not in ids:
        raise MigrationError(f"Unknown {spec.name} revision '{revision}'.")
    return ids.index(revision)


def _recorded_position(spec: MigrationSpec, current: str | None) -> int:
    if current is not None and current not in _ids(spec):
        raise SchemaRevisionError(
            f"The {spec.name} is at schema revision {current}, which this version does not "
            "know. It was probably migrated by a newer version, so upgrade the package.",
            current=current,
            expected=head_revision(spec),
        )
    return _position(spec, current)


def pending(
    spec_at_schema: SpecAtSchema, bind: Bindable, target: str = HEAD
) -> tuple[Revision, ...]:
    """Revisions an upgrade of one schema to ``target`` would apply, oldest first.

    Raises
    ------
    MigrationError
        If ``target`` is unknown.
    SchemaRevisionError
        If the recorded revision is unknown to this version.
    """
    spec = spec_at_schema.spec
    chain = history(spec)
    start = _recorded_position(spec, current_revision(spec_at_schema, bind))
    return chain[start + 1 : _position(spec, target) + 1]


def _run(spec_at_schema: SpecAtSchema, bind: Bindable, extras: Mapping[str, Any], run: Any) -> None:
    """Call ``run`` with a config bound to a connection that Alembic may commit on.

    An Engine gets its own connection with no transaction begun, so each revision
    commits separately. A Connection or Session is used as given, in the caller's transaction.
    """
    config = _config(spec_at_schema.spec.versions, downgrade=spec_at_schema.spec.downgrade)
    config.attributes.update(
        version_table=spec_at_schema.spec.version_table,
        version_table_schema=spec_at_schema.schema,
        extras={**extras, HOSTED_TAGS: spec_at_schema.tags},
    )
    remedy = "A user that can write there must run the upgrade."
    with _privilege_errors(spec_at_schema, bind, "write", remedy):
        if isinstance(bind, Engine):
            with bind.connect() as connection:
                config.attributes["connection"] = connection
                _alembic(run, config)
                _share_version_table(connection, spec_at_schema)
                connection.commit()
        else:
            with open_connection(bind) as connection:
                config.attributes["connection"] = connection
                _alembic(run, config)
                _share_version_table(connection, spec_at_schema)


def _share_version_table(connection: Connection, spec_at_schema: SpecAtSchema) -> None:
    """Grant every login ``SELECT`` on the version table, where the dialect has grants.

    Each login that opens an engine reads the table, and a reader's grant
    made before the table existed does not cover it. The table holds only a
    revision id, and a login still needs ``USAGE`` on the schema to reach it.
    """
    if not _profile_for(connection.dialect.name).supports_grants:
        return
    table = Table(spec_at_schema.spec.version_table, MetaData(), schema=spec_at_schema.schema)
    name = connection.dialect.identifier_preparer.format_table(table)
    connection.exec_driver_sql(f"GRANT SELECT ON {name} TO PUBLIC")


@contextmanager
def _privilege_errors(
    spec_at_schema: SpecAtSchema, bind: Bindable, action: str, remedy: str
) -> Generator[None]:
    """Turn a denied privilege inside the block into a ``MigrationError`` naming the login.

    Parameters
    ----------
    spec_at_schema : SpecAtSchema
        The spec at the schema the block touches.
    bind : Engine, Connection or Session
        The bind whose login runs the block.
    action : str
        What the login cannot do, such as ``"write"``.
    remedy : str
        What resolves it.
    """
    try:
        yield
    except ProgrammingError as exc:
        if not is_insufficient_privilege(exc):
            raise
        raise MigrationError(
            f"The login {_as_bind(bind).engine.url.username!r} cannot {action} the "
            f"{spec_at_schema.spec.name} in {spec_at_schema} ({str(exc.orig).splitlines()[0]}). "
            f"{remedy}"
        ) from exc


_ALEMBIC_LOCK = Lock()


def _alembic(run: Any, config: Config) -> None:
    """Call ``run`` with ``config``, one call per process at a time.

    Alembic keeps the running migration in the module-level ``context`` and
    ``op`` proxies, so two threads running commands at once use each
    other's connection.
    """
    try:
        with _ALEMBIC_LOCK:
            run(config)
    except CommandError as exc:
        raise MigrationError(str(exc)) from exc


def upgrade(
    spec_at_schema: SpecAtSchema,
    bind: Bindable,
    target: str = HEAD,
    *,
    extras: Mapping[str, Any] | None = None,
) -> tuple[Revision, ...]:
    """Apply the revisions between the revision recorded in one schema and ``target``.

    Each revision commits on its own when ``bind`` is an Engine, so a failure
    leaves the earlier revisions applied and recorded. A Connection or Session takes
    part in the caller's transaction instead.

    Parameters
    ----------
    spec_at_schema : SpecAtSchema
        The spec at the schema to upgrade. Revisions ask whether it hosts a
        tag with :func:`hosts`.
    bind : Engine, Connection or Session
        Writable.
    target : str
        Revision to stop at, or ``"head"``.
    extras : Mapping[str, Any], optional
        Made available to revisions through :func:`revision_extra`.

    Returns
    -------
    tuple[Revision, ...]
        The revisions applied, oldest first.

    Raises
    ------
    MigrationError
        If the login cannot write the schema.
    """
    applied = pending(spec_at_schema, bind, target)
    if applied:
        _run(spec_at_schema, bind, extras or {}, lambda config: command.upgrade(config, target))
    return applied


def downgrade(
    spec_at_schema: SpecAtSchema,
    bind: Bindable,
    target: str,
    *,
    extras: Mapping[str, Any] | None = None,
) -> tuple[Revision, ...]:
    """Reverse the revisions between the revision recorded in one schema and ``target``.

    Every revision in range is checked for a ``downgrade()`` before the
    database is touched.

    Parameters
    ----------
    spec_at_schema : SpecAtSchema
    bind : Engine, Connection or Session
        Writable.
    target : str
        Revision to stop at, or ``"base"`` to reverse everything.
    extras : Mapping[str, Any], optional
        Made available to revisions through :func:`revision_extra`.

    Returns
    -------
    tuple[Revision, ...]
        The revisions reversed, newest first.

    Raises
    ------
    MigrationError
        If ``spec`` does not support downgrades, ``target`` is unknown, or a
        revision in range defines no ``downgrade()``.
    """
    spec = spec_at_schema.spec
    if not spec.downgrade:
        raise MigrationError(f"The {spec.name} does not support downgrades.")
    chain = history(spec)
    end = _recorded_position(spec, current_revision(spec_at_schema, bind))
    reversed_revisions = tuple(reversed(chain[_position(spec, target) + 1 : end + 1]))
    scripts = _scripts(spec)
    for revision in reversed_revisions:
        module = scripts.get_revision(revision.revision).module
        if not callable(getattr(module, "downgrade", None)):
            raise MigrationError(
                f"Revision {revision.revision} of the {spec.name} cannot be reversed. "
                "Restore a backup instead."
            )
    if reversed_revisions:
        _run(spec_at_schema, bind, extras or {}, lambda config: command.downgrade(config, target))
    return reversed_revisions


def stamp(spec_at_schema: SpecAtSchema, bind: Bindable, revision: str) -> None:
    """Record ``revision`` in one schema without running any revision.

    Parameters
    ----------
    spec_at_schema : SpecAtSchema
    bind : Engine, Connection or Session
        Writable.
    revision : str
        A known revision id or ``"head"``.

    Raises
    ------
    MigrationError
        If ``revision`` is unknown, or the login cannot write the schema.
    """
    _position(spec_at_schema.spec, revision)
    _run(spec_at_schema, bind, {}, lambda config: command.stamp(config, revision))


def revision_extra(name: str) -> Any:
    """Return the extra ``name`` that the running migration was given.

    Called from inside a revision's ``upgrade()`` or ``downgrade()``.

    Raises
    ------
    MigrationError
        If the migration was run without that extra.
    """
    from alembic import op

    extras: Mapping[str, Any] = op.get_context().opts["revision_extras"]
    if name not in extras:
        raise MigrationError(
            f"This revision needs the '{name}' extra, which this run did not provide."
        )
    return extras[name]


def hosts(schema_tag: str) -> bool:
    """Return whether the schema the running migration is in hosts ``schema_tag``.

    Called from inside a revision's ``upgrade()`` or ``downgrade()``, so a
    revision changes only the tables of the tags that live in that schema.
    """
    return schema_tag in revision_extra(HOSTED_TAGS)


class RevisionState(StrEnum):
    """How a database's recorded revision relates to the revision the code expects."""

    MATCHED = "matched"
    NEW = "new"
    UNVERSIONED = "unversioned"
    BEHIND = "behind"
    AHEAD = "ahead"


@dataclass(frozen=True)
class RevisionStatus:
    """The revision recorded in one schema compared with the expected one.

    Attributes
    ----------
    current : str or None
        Revision recorded in the schema, ``None`` when it records none.
    expected : str
        Revision the code expects, the head of the spec.
    state : RevisionState
    message : str
        Full sentence describing the state, ending with how to resolve a mismatch.
    """

    current: str | None
    expected: str
    state: RevisionState
    message: str

    @property
    def ok(self) -> bool:
        """Whether the schema may be used: at the expected revision, or new."""
        return self.state in (RevisionState.MATCHED, RevisionState.NEW)


IsNew = Callable[[Bindable, SpecAtSchema], bool]
"""Whether nothing has been created in a schema yet, given the bind and the schema."""


def holds_no_tables_of(bind: Bindable, spec_at_schema: SpecAtSchema, *, metadata: MetaData) -> bool:
    """Whether none of the tables of ``metadata`` under the tags of one schema exist there.

    An :class:`IsNew` for a package whose tables are all declared up front,
    given as ``functools.partial(holds_no_tables_of, metadata=...)``.

    Parameters
    ----------
    bind : Engine, Connection or Session
    spec_at_schema : SpecAtSchema
        The spec at the schema to look at, with the tags it hosts.
    metadata : sqlalchemy.MetaData
        Tables whose ``schema`` is their schema tag.
    """
    with open_connection(bind) as connection:
        inspector = inspect(connection)
        return not any(
            inspector.has_table(table.name, schema=spec_at_schema.schema)
            for table in metadata.tables.values()
            if table.schema in spec_at_schema.tags
        )


def revision_status(
    spec_at_schema: SpecAtSchema,
    bind: Bindable,
    *,
    is_new: IsNew | None = None,
    hint: str = "",
) -> RevisionStatus:
    """Compare the revision recorded in one schema with the head of the spec.

    Parameters
    ----------
    spec_at_schema : SpecAtSchema
    bind : Engine, Connection or Session
    is_new : Callable[[Engine, Connection or Session, SpecAtSchema], bool], optional
        Called with ``bind`` and ``spec_at_schema`` only when the schema records no revision.
        Returns whether nothing has been created in it yet. Without it a
        schema that records no revision is never new.
    hint : str
        How the user brings the schema to the expected revision, appended to
        the message when it is behind or unversioned.

    Returns
    -------
    RevisionStatus
    """
    spec = spec_at_schema.spec
    subject = f"The {spec.name} in {spec_at_schema}"
    expected = head_revision(spec)
    current = current_revision(spec_at_schema, bind)
    if current == expected:
        return RevisionStatus(
            current, expected, RevisionState.MATCHED, f"{subject} is at revision {expected}."
        )
    if current is None:
        if is_new is not None and is_new(bind, spec_at_schema):
            return RevisionStatus(
                current,
                expected,
                RevisionState.NEW,
                f"{subject} is new and records no revision yet.",
            )
        return RevisionStatus(
            current,
            expected,
            RevisionState.UNVERSIONED,
            f"{subject} records no schema revision, and this version expects "
            f"{expected}. {hint}".rstrip(),
        )
    ids = _ids(spec)
    if current not in ids or ids.index(current) > ids.index(expected):
        return RevisionStatus(
            current,
            expected,
            RevisionState.AHEAD,
            f"{subject} is at schema revision {current}, which is newer than the "
            f"{expected} this version expects. Upgrade the package.",
        )
    return RevisionStatus(
        current,
        expected,
        RevisionState.BEHIND,
        f"{subject} is at schema revision {current}, and this version expects "
        f"{expected}. {hint}".rstrip(),
    )


def ensure_revision(
    spec: MigrationSpec,
    bind: Bindable,
    *,
    is_new: IsNew,
    hint: str,
    writable: bool,
    error: type[SchemaRevisionError] = SchemaRevisionError,
) -> dict[str | None, RevisionStatus]:
    """Refuse a database whose hosted schemas are not all at the head, and stamp new ones for a writer.

    Every schema ``bind`` hosts is checked on its own, see
    :meth:`MigrationSpec.at_each_schema`, and all are checked before any is
    stamped. Two writers that open the same new schema at once may both try
    to stamp it. The one whose stamp fails finds the expected revision
    recorded and carries on.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
    is_new : Callable[[Engine, Connection or Session, SpecAtSchema], bool]
        As for :func:`revision_status`.
    hint : str
        As for :func:`revision_status`.
    writable : bool
        Whether the caller may write. Only a writer stamps a new schema.
    error : type[SchemaRevisionError]
        Raised on a mismatch. A consumer passes its own subclass.

    Returns
    -------
    dict[str or None, RevisionStatus]
        The status of each hosted schema found before any stamp.

    Raises
    ------
    SchemaRevisionError
        Or ``error``, if a schema is unversioned but not new, behind or ahead.
        Names the first such schema.
    MigrationError
        If a writer cannot write the schema it has to stamp.
    """
    statuses = {
        spec_at_schema: revision_status(spec_at_schema, bind, is_new=is_new, hint=hint)
        for spec_at_schema in spec.at_each_schema(bind)
    }
    for status in statuses.values():
        if not status.ok:
            raise error(status.message, current=status.current, expected=status.expected)
    for spec_at_schema, status in statuses.items():
        if status.state is RevisionState.NEW and writable:
            try:
                stamp(spec_at_schema, bind, status.expected)
            except DBAPIError:
                if current_revision(spec_at_schema, bind) != status.expected:
                    raise
    return {spec_at_schema.schema: status for spec_at_schema, status in statuses.items()}


@dataclass(frozen=True)
class UpgradeResult:
    """What :func:`upgrade_or_stamp` did or, for a dry run, would do in one schema.

    Attributes
    ----------
    revisions : tuple[Revision, ...]
        Revisions applied, oldest first. Empty when the schema was new.
    stamped : str or None
        Revision recorded without running anything because the schema was
        new, ``None`` otherwise.
    """

    revisions: tuple[Revision, ...]
    stamped: str | None = None


def upgrade_or_stamp(
    spec: MigrationSpec,
    bind: Bindable,
    target: str = HEAD,
    *,
    is_new: IsNew | None = None,
    extras: Mapping[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str | None, UpgradeResult]:
    """Bring every hosted schema to ``target``, recording a new schema instead of replaying history.

    Each schema is upgraded in its own transactions. Schemas on different
    databases cannot be made atomic, so a failure leaves the schemas not yet
    reached behind. The gate reports them, and running this again continues.
    Revisions are therefore written to be repeatable.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
        Writable.
    target : str
        Revision to stop at, or ``"head"``.
    is_new : Callable[[Engine, Connection or Session, SpecAtSchema], bool], optional
        As for :func:`revision_status`. A new schema is stamped at ``target``.
    extras : Mapping[str, Any], optional
        Made available to revisions through :func:`revision_extra`.
    dry_run : bool
        Change nothing and return what would happen.

    Returns
    -------
    dict[str or None, UpgradeResult]
        What happened in each hosted schema.

    Raises
    ------
    MigrationError
        If ``target`` is unknown, or the login cannot write a schema.
    SchemaRevisionError
        If a recorded revision is unknown to this version.
    """
    results: dict[str | None, UpgradeResult] = {}
    for spec_at_schema in spec.at_each_schema(bind):
        if (
            is_new is not None
            and current_revision(spec_at_schema, bind) is None
            and is_new(bind, spec_at_schema)
        ):
            _position(spec, target)
            if not dry_run:
                stamp(spec_at_schema, bind, target)
            results[spec_at_schema.schema] = UpgradeResult(
                (), head_revision(spec) if target == HEAD else target
            )
            continue
        planned = pending(spec_at_schema, bind, target)
        if planned and not dry_run:
            upgrade(spec_at_schema, bind, target, extras=extras)
        results[spec_at_schema.schema] = UpgradeResult(planned)
    return results


def new_revision(spec: MigrationSpec, message: str) -> Path:
    """Write the next revision file after the current head.

    The id is the head's id plus one, zero padded to four digits, and the file
    is named ``<id>_<slug>.py``.

    Parameters
    ----------
    spec : MigrationSpec
    message : str
        Description. Becomes the docstring and the file name slug.

    Returns
    -------
    pathlib.Path
        The new file.

    Raises
    ------
    MigrationError
        If the revisions have several heads or the head's id is not a number.
    """
    chain = history(spec)
    next_number = 1
    if chain:
        head = head_revision(spec)
        if not head.isdecimal():
            raise MigrationError(f"Revision ids must be numbers, but the head is '{head}'.")
        next_number = int(head) + 1
    script = command.revision(
        _config(spec.versions, downgrade=spec.downgrade),
        message=message,
        rev_id=f"{next_number:0{_ID_WIDTH}d}",
    )
    assert script is not None and not isinstance(script, list)
    return Path(script.path)


def validate_chain(spec: MigrationSpec) -> None:
    """Check that the revisions form one chain with sequential ids and matching file names.

    Intended for a consumer's own tests.

    Raises
    ------
    MigrationError
        Listing every problem found.
    """
    chain = history(spec)
    scripts = _scripts(spec)
    problems = []
    for number, revision in enumerate(chain, start=1):
        expected_id = f"{number:0{_ID_WIDTH}d}"
        if revision.revision != expected_id:
            problems.append(f"revision {revision.revision} sits at position {expected_id}")
        path = Path(scripts.get_revision(revision.revision).path)
        if not path.name.startswith(f"{revision.revision}_"):
            problems.append(f"file {path.name} does not start with '{revision.revision}_'")
    if problems:
        raise MigrationError(f"The {spec.name} revisions are malformed: " + "; ".join(problems))
