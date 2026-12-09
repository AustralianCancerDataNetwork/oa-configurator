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

`version_table` takes a string or a function of the bind, so a package can keep one version table per store. `version_table_schema` is a function of the bind as well, not a schema tag, so a schema that is resolved beneath `create_engine` can use it. It defaults to no schema. Binds are an `Engine`, a `Connection` or a `Session`.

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
from oa_configurator.migrations import HEAD, check_revision, stamp


def is_new(bind) -> bool:
    with open_connection(bind) as connection:
        return not sa.inspect(connection).has_table("widget")


def open_store(engine: sa.Engine, *, writable: bool) -> None:
    new = check_revision(
        SPEC,
        engine,
        is_new=is_new,
        hint="Run `my-package migrate upgrade`.",
    )
    if new and writable:
        stamp(SPEC, engine, HEAD)
```

`check_revision` raises `SchemaRevisionError` when the database is behind, ahead of the installed code, or has no recorded revision although it already holds data. The error carries `current` and `expected`. `is_new` receives the bind and is called only when no revision is recorded. A database for which it returns true is reported as new, and the caller decides whether to stamp it. Pass `expected` to compare against a revision other than head.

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

`is_new` is optional. With it, a new database needs no upgrade: `status` reports it as fine and `upgrade` records the expected revision instead of replaying the history. Without it, a database that records no revision is treated as old and every revision runs. Add package specific commands to the returned app as to any Typer app.
