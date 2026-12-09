"""Read, move, check and scaffold the schema revisions of a database."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError, ProgrammingError

from ..domains.resources.sql import Bindable, open_connection
from .errors import MigrationError, SchemaRevisionError
from .spec import MigrationSpec

__all__ = [
    "BASE",
    "HEAD",
    "Revision",
    "RevisionState",
    "RevisionStatus",
    "UpgradeResult",
    "check_revision",
    "current_revision",
    "downgrade",
    "ensure_revision",
    "head_revision",
    "history",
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
    """All revisions of *spec*, oldest first.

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
    """Latest revision of *spec*.

    Raises
    ------
    MigrationError
        If *spec* has no revisions or more than one branch.
    """
    chain = history(spec)
    if not chain:
        raise MigrationError(f"The {spec.name} has no revisions in {spec.versions}.")
    return chain[-1].revision


def _ids(spec: MigrationSpec) -> list[str]:
    return [revision.revision for revision in history(spec)]


def current_revision(spec: MigrationSpec, bind: Bindable) -> str | None:
    """Revision recorded in the database, or ``None`` when it records none.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
    """
    options = {
        "version_table": spec.table_name(bind),
        "version_table_schema": spec.version_table_schema(bind),
    }
    with open_connection(bind) as connection:
        return MigrationContext.configure(connection, opts=options).get_current_revision()


def _position(spec: MigrationSpec, revision: str | None) -> int:
    """Index of *revision* in the chain, with ``-1`` for the state before the first revision."""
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


def pending(spec: MigrationSpec, bind: Bindable, target: str = HEAD) -> tuple[Revision, ...]:
    """Revisions an upgrade to *target* would apply, oldest first.

    Raises
    ------
    MigrationError
        If *target* is unknown.
    SchemaRevisionError
        If the recorded revision is unknown to this version.
    """
    chain = history(spec)
    start = _recorded_position(spec, current_revision(spec, bind))
    return chain[start + 1 : _position(spec, target) + 1]


def _run(spec: MigrationSpec, bind: Bindable, extras: Mapping[str, Any], run: Any) -> None:
    """Call *run* with a config bound to a connection that Alembic may commit on.

    An Engine gets its own connection with no transaction begun, so each revision
    commits separately. A Connection or Session is used as given, in the caller's transaction.
    """
    config = _config(spec.versions, downgrade=spec.downgrade)
    config.attributes.update(
        target_metadata=spec.target_metadata,
        version_table=spec.table_name(bind),
        version_table_schema=spec.version_table_schema(bind),
        extras=dict(extras),
    )
    if isinstance(bind, Engine):
        with bind.connect() as connection:
            config.attributes["connection"] = connection
            _alembic(run, config)
            connection.commit()
    else:
        with open_connection(bind) as connection:
            config.attributes["connection"] = connection
            _alembic(run, config)


def _alembic(run: Any, config: Config) -> None:
    try:
        run(config)
    except CommandError as exc:
        raise MigrationError(str(exc)) from exc


def upgrade(
    spec: MigrationSpec,
    bind: Bindable,
    target: str = HEAD,
    *,
    extras: Mapping[str, Any] | None = None,
) -> tuple[Revision, ...]:
    """Apply the revisions between the recorded revision and *target*.

    Each revision commits on its own when *bind* is an Engine, so a failure
    leaves the earlier revisions applied and recorded. A Connection or Session takes
    part in the caller's transaction instead.

    Parameters
    ----------
    spec : MigrationSpec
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
    """
    applied = pending(spec, bind, target)
    if applied:
        _run(spec, bind, extras or {}, lambda config: command.upgrade(config, target))
    return applied


def downgrade(
    spec: MigrationSpec,
    bind: Bindable,
    target: str,
    *,
    extras: Mapping[str, Any] | None = None,
) -> tuple[Revision, ...]:
    """Reverse the revisions between the recorded revision and *target*.

    Every revision in range is checked for a ``downgrade()`` before the
    database is touched.

    Parameters
    ----------
    spec : MigrationSpec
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
        If *spec* does not support downgrades, *target* is unknown, or a
        revision in range defines no ``downgrade()``.
    """
    if not spec.downgrade:
        raise MigrationError(f"The {spec.name} does not support downgrades.")
    chain = history(spec)
    end = _recorded_position(spec, current_revision(spec, bind))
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
        _run(spec, bind, extras or {}, lambda config: command.downgrade(config, target))
    return reversed_revisions


def stamp(spec: MigrationSpec, bind: Bindable, revision: str) -> None:
    """Record *revision* without running any revision.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
        Writable.
    revision : str
        A known revision id or ``"head"``.

    Raises
    ------
    MigrationError
        If *revision* is unknown.
    """
    _position(spec, revision)
    _run(spec, bind, {}, lambda config: command.stamp(config, revision))


def revision_extra(name: str) -> Any:
    """Return the extra *name* that the running migration was given.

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


class RevisionState(StrEnum):
    """How a database's recorded revision relates to the revision the code expects."""

    MATCHED = "matched"
    NEW = "new"
    UNVERSIONED = "unversioned"
    BEHIND = "behind"
    AHEAD = "ahead"


@dataclass(frozen=True)
class RevisionStatus:
    """A database's recorded revision compared with the expected one.

    Attributes
    ----------
    current : str or None
        Revision recorded in the database, ``None`` when it records none.
    expected : str
        Revision the code expects.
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
        """Whether the database may be used: at the expected revision, or new."""
        return self.state in (RevisionState.MATCHED, RevisionState.NEW)


def revision_status(
    spec: MigrationSpec,
    bind: Bindable,
    *,
    is_new: Callable[[Bindable], bool] | None = None,
    hint: str = "",
    expected: str | None = None,
) -> RevisionStatus:
    """Compare the database's recorded revision with the expected one.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
    is_new : Callable[[Engine, Connection or Session], bool], optional
        Called with *bind* only when the database records no revision. Returns
        whether nothing has been created in it yet. Without it a database that
        records no revision is never new.
    hint : str
        How the user brings the database to the expected revision, appended to
        the message when it is behind or unversioned.
    expected : str, optional
        Revision the code expects. Defaults to the head of *spec*.

    Returns
    -------
    RevisionStatus
    """
    expected = expected or head_revision(spec)
    current = current_revision(spec, bind)
    if current == expected:
        return RevisionStatus(
            current, expected, RevisionState.MATCHED, f"The {spec.name} is at revision {expected}."
        )
    if current is None:
        if is_new is not None and is_new(bind):
            return RevisionStatus(
                current,
                expected,
                RevisionState.NEW,
                f"The {spec.name} is new and records no revision yet.",
            )
        return RevisionStatus(
            current,
            expected,
            RevisionState.UNVERSIONED,
            f"The {spec.name} records no schema revision, and this version expects "
            f"{expected}. {hint}".rstrip(),
        )
    ids = _ids(spec)
    if current not in ids or ids.index(current) > ids.index(expected):
        return RevisionStatus(
            current,
            expected,
            RevisionState.AHEAD,
            f"The {spec.name} is at schema revision {current}, which is newer than the "
            f"{expected} this version expects. Upgrade the package.",
        )
    return RevisionStatus(
        current,
        expected,
        RevisionState.BEHIND,
        f"The {spec.name} is at schema revision {current}, and this version expects "
        f"{expected}. {hint}".rstrip(),
    )


def check_revision(
    spec: MigrationSpec,
    bind: Bindable,
    *,
    is_new: Callable[[Bindable], bool],
    hint: str,
    expected: str | None = None,
) -> bool:
    """Raise unless the database is at the expected revision or is new.

    Parameters are as for :func:`revision_status`.

    Returns
    -------
    bool
        ``True`` when the database is new and the caller should stamp it,
        ``False`` when it is at the expected revision.

    Raises
    ------
    SchemaRevisionError
        If the database is unversioned but not new, behind the expected
        revision, or ahead of it.
    """
    status = revision_status(spec, bind, is_new=is_new, hint=hint, expected=expected)
    if not status.ok:
        raise SchemaRevisionError(status.message, current=status.current, expected=status.expected)
    return status.state is RevisionState.NEW


def ensure_revision(
    spec: MigrationSpec,
    bind: Bindable,
    *,
    is_new: Callable[[Bindable], bool],
    hint: str,
    writable: bool,
    expected: str | None = None,
    error: type[SchemaRevisionError] = SchemaRevisionError,
) -> RevisionStatus:
    """Refuse a database that is not at the expected revision, and stamp a new one for a writer.

    Two writers that open the same new database at once may both try to stamp
    it. The one that loses finds the expected revision recorded and carries on.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
    is_new : Callable[[Engine, Connection or Session], bool]
        As for :func:`revision_status`.
    hint : str
        As for :func:`revision_status`.
    writable : bool
        Whether the caller may write. Only a writer stamps a new database.
    expected : str, optional
        Revision the code expects. Defaults to the head of *spec*.
    error : type[SchemaRevisionError]
        Raised on a mismatch. A consumer passes its own subclass.

    Returns
    -------
    RevisionStatus
        The status found before any stamp.

    Raises
    ------
    SchemaRevisionError
        Or *error*, if the database is unversioned but not new, behind or ahead.
    """
    status = revision_status(spec, bind, is_new=is_new, hint=hint, expected=expected)
    if not status.ok:
        raise error(status.message, current=status.current, expected=status.expected)
    if status.state is RevisionState.NEW and writable:
        try:
            stamp(spec, bind, status.expected)
        except (IntegrityError, ProgrammingError):
            if current_revision(spec, bind) != status.expected:
                raise
    return status


@dataclass(frozen=True)
class UpgradeResult:
    """What :func:`upgrade_or_stamp` did or, for a dry run, would do.

    Attributes
    ----------
    revisions : tuple[Revision, ...]
        Revisions applied, oldest first. Empty when the database was new.
    stamped : str or None
        Revision recorded without running anything because the database was
        new, ``None`` otherwise.
    """

    revisions: tuple[Revision, ...]
    stamped: str | None = None


def upgrade_or_stamp(
    spec: MigrationSpec,
    bind: Bindable,
    target: str = HEAD,
    *,
    is_new: Callable[[Bindable], bool] | None = None,
    extras: Mapping[str, Any] | None = None,
    dry_run: bool = False,
) -> UpgradeResult:
    """Bring the database to *target*, recording a new database instead of replaying history.

    Parameters
    ----------
    spec : MigrationSpec
    bind : Engine, Connection or Session
        Writable.
    target : str
        Revision to stop at, or ``"head"``.
    is_new : Callable[[Engine, Connection or Session], bool], optional
        As for :func:`revision_status`. A new database is stamped at *target*.
    extras : Mapping[str, Any], optional
        Made available to revisions through :func:`revision_extra`.
    dry_run : bool
        Change nothing and return what would happen.

    Returns
    -------
    UpgradeResult

    Raises
    ------
    MigrationError
        If *target* is unknown.
    SchemaRevisionError
        If the recorded revision is unknown to this version.
    """
    if is_new is not None and current_revision(spec, bind) is None and is_new(bind):
        _position(spec, target)
        if not dry_run:
            stamp(spec, bind, target)
        return UpgradeResult((), head_revision(spec) if target == HEAD else target)
    planned = pending(spec, bind, target)
    if planned and not dry_run:
        upgrade(spec, bind, target, extras=extras)
    return UpgradeResult(planned)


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
