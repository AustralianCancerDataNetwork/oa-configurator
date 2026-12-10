# Schema migrations

`oa_configurator.migrations` gives a package versioned schema changes on Alembic. The package ships a directory of revision files and builds one `MigrationSpec`. oa-configurator supplies the runner, the revision gate, the command line and the revision scaffold. Alembic is used as a library, so there is no `alembic.ini` and no `env.py` to maintain.

## Define a spec

```python
from pathlib import Path

from oa_configurator import physical_schema_of
from oa_configurator.migrations import MigrationSpec

SPEC = MigrationSpec(
    name="widget store",
    versions=Path(__file__).parent / "versions",
    version_table="my_package_alembic_version",
    version_table_schema=physical_schema_of,
)
```

The revision is stored in a version table in the database, one row holding the id of the last applied revision. It travels with backups and copied files.

`version_table` takes a string or a function of the bind, so a package can keep one version table per store. `version_table_name(prefix, database_config_name, role)` builds a table name for a `[databases.*]` entry, shortened to fit the identifier limit. A CDM entry whose vocabulary connection logs in as another user to the same database has two engines, and `role_of(bind)` tells which one a bind is, so each engine can keep its own revision. `version_table_schema` is a function of the bind as well, not a schema tag, so a schema that is resolved beneath `create_engine` can use it. It defaults to no schema. Binds are an `Engine`, a `Connection` or a `Session`.

## Write revisions

Revisions are files named `NNNN_slug.py` with sequential four digit ids. Order comes from `down_revision`, not from the file name.

```python
"""Add the widget table."""

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.create_table("widget", sa.Column("id", sa.Integer, primary_key=True))
```

`new_revision(SPEC, "Add the widget table")` writes the next file with the right ids, and `my-package migrate new "Add the widget table"` does the same when the command line is built with `include_new=True`. `validate_chain(SPEC)` belongs in the package's tests: it fails on branches, gaps in the ids and file names that do not match their revision.

Each revision commits on its own when the runner is given an `Engine`, so a failure at `0003` leaves `0002` applied and recorded. Given a `Connection` or `Session`, the runner takes part in the caller's transaction.

A revision that needs something only the caller has, such as a session on another database, reads it with `revision_extra("name")`. The caller passes `extras={"name": ...}` to `upgrade`. A revision that did not get its extra fails with a message naming it.

## Run revisions

| Function | Purpose |
|----------|---------|
| `current_revision(spec, bind)` | Revision recorded in the database, or `None` |
| `head_revision(spec)` | Latest revision in the package |
| `history(spec)` | All revisions, oldest first |
| `pending(spec, bind, target)` | Revisions an upgrade would apply |
| `upgrade(spec, bind, target, extras=...)` | Apply revisions up to `target` (default `"head"`) |
| `stamp(spec, bind, revision)` | Record a revision without running anything |
| `downgrade(spec, bind, target)` | Reverse revisions, when the spec sets `downgrade=True` |

Downgrade is off unless the spec turns it on. Even then a revision without a `downgrade()` stops the run before anything changes.

## Check a database when it is opened

A package decides what "new" means for its own database. This one is new when its table does not exist yet.

```python
import sqlalchemy as sa

from oa_configurator import open_connection
from oa_configurator.migrations import SchemaRevisionError, ensure_revision


# Each package defines its own error so existing `except RuntimeError` handlers keep working.
class WidgetStoreVersionError(SchemaRevisionError, RuntimeError):
    pass


def is_new(bind) -> bool:
    with open_connection(bind) as connection:
        return not sa.inspect(connection).has_table("widget")


def open_store(engine: sa.Engine, *, writable: bool) -> None:
    ensure_revision(
        SPEC,
        engine,
        is_new=is_new,
        hint="Run `my-package migrate upgrade`.",
        writable=writable,
        error=WidgetStoreVersionError,
    )
```

`ensure_revision` raises when the database is behind, ahead of the installed code, or has no recorded revision although it already holds data. The error carries `current` and `expected`, and is the class passed as `error`, so a package can raise its own. `is_new` receives the bind and is called only when no revision is recorded. A new database is stamped at the expected revision when `writable` is true and left alone otherwise. Two writers that open the same new database at once may both try to stamp it, and the one that loses carries on. Pass `expected` to compare against a revision other than head.

`revision_status` returns the same comparison without raising: a `RevisionStatus` with the recorded and expected revision, a `RevisionState` (`MATCHED`, `NEW`, `UNVERSIONED`, `BEHIND` or `AHEAD`) and a message. Use it to report on a database. `check_revision` is the lower level form of `ensure_revision` that only reports whether the database is new.

## Upgrade a database

`upgrade_or_stamp(spec, bind, target, is_new=..., dry_run=...)` brings a database to `target`. A new database is stamped at `target` instead of replaying the history. It returns an `UpgradeResult` with the revisions applied, or the revision stamped. With `dry_run=True` nothing changes and the result says what would happen.

## Changes that are safe to repeat

A database created at a later layout still replays every revision from the start, so a revision checks before it changes. Call these from inside `upgrade()`.

| Function | Purpose |
|----------|---------|
| `has_table(name, schema=...)` | Whether the table exists |
| `has_column(table, column, schema=...)` | Whether the table has the column |
| `create_table_if_missing(name, *columns, schema=...)` | Create the table unless it exists |
| `add_column_if_missing(table, column, schema=...)` | Add the column unless it exists |
| `revision_schema(tag)` | Physical schema of a schema tag on the running connection |

Schemas are physical names. Alembic builds `ALTER TABLE` from the name it is given and the connection's schema translate map does not rewrite it, so resolve a tag with `revision_schema` before passing it on.

## Create a database

`create_db(resolved, metadata, schema_claims=..., migrations=...)` creates every schema-tagged table of `metadata` on the databases a resolved database spans, routing each tag to the database that hosts it. Each spec in `migrations` is stamped at its head on every database that held none of the metadata's tables beforehand and records no revision for it, because that database was created at the current layout. A database that already held tables is left unversioned, since its tables may predate the current layout. Upgrade or stamp it with the command line. `schema_claims` are added to the engines it builds, for example the schema a spec keeps its version table in. `create_tables(connection, tables, resolved=...)` creates a given set of tables on one connection and leaves out foreign keys to a database that cannot hold them.

## Command line

```python
import typer

from oa_configurator.migrations import build_migration_app


def open_engine() -> sa.Engine:
    return sa.create_engine("sqlite:///widgets.db")


app = typer.Typer()
app.add_typer(
    build_migration_app(SPEC, open_engine=open_engine, command="my-package migrate", is_new=is_new),
    name="migrate",
)
```

The app has `history`, `status` (exit code 1 when an upgrade is needed), `upgrade [--to] [--dry-run]` and `stamp`. `downgrade` is added when the spec supports it, and `new` when `include_new=True`. The commands dispose the engine that `open_engine` returns.

`is_new` is optional. With it, a new database needs no upgrade: `status` reports it as fine and `upgrade` records the expected revision instead of replaying the history, as `upgrade_or_stamp` does. Without it, a database that records no revision is treated as old and every revision runs. Add package specific commands to the returned app as to any Typer app.
