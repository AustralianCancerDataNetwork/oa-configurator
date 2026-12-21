# Schema migrations

`oa_configurator.migrations` gives a package versioned schema changes on Alembic. The package ships a directory of revision files and builds one `MigrationSpec`. oa-configurator supplies the runner, the revision gate, the command line and the revision scaffold. Alembic is used as a library, so there is no `alembic.ini` and no `env.py` to maintain.

## Define a spec

```python
from pathlib import Path

from oa_configurator import Role
from oa_configurator.migrations import MigrationSpec

SPEC = MigrationSpec(
    name="widget store",
    versions=Path(__file__).parent / "versions",
    version_table="my_package_alembic_version",
    schema_tags=frozenset({Role.PRIMARY}),
)
```

`schema_tags` are the schema tags the package's tables live in, including tables the package builds at runtime. The spec versions only the schemas that host one of them, so a package with tables only in the primary schema never writes to the vocab schema.

A package has one chain of revisions. The revision is a fact about a schema, so it is stored in a version table inside each schema the package's tables live in, one row holding the id of the last applied revision. The table has the same name in every schema, so nothing is keyed by the name of a `[databases.*]` entry. It travels with the schema: it is gone when the schema is dropped, a renamed schema keeps it, and two entries that share a schema share its revision.

`version_table` is the package's prefix followed by `_alembic_version`, and never the bare `alembic_version`, which another package may use. A dialect without schemas, such as SQLite, has one namespace, so one table results and no second spec may use the name.

## Schemas an engine hosts

`hosted_schemas(bind)` lists the physical schemas an engine built by `create_engine()` hosts, each with the schema tags that live there. A colocated CDM entry is one schema with the primary, results and vocab tags. A split entry has the vocab tag in its own schema on the vocab engine. An engine hosts only the tags of the connection it logs in as, so with two logins on one database each engine versions only its own schemas. A schema claim adds its tag to the schema it names. SQLite has the one schema `None`. A bind that `create_engine()` did not build is refused, since it hosts no tags.

`spec.at_each_schema(bind)` gives the spec at each of those schemas that hosts one of its `schema_tags`, and `spec.at_schema(schema, tags)` at one of them. The functions that read or change one schema take such a `SpecAtSchema`. The gate, `upgrade_or_stamp` and the command line act on every schema `at_each_schema` gives. Each schema is gated and upgraded on its own, and a revision asks with `hosts(tag)` whether the schema it runs in hosts a tag of the spec, so it touches only the tables that live there.

Binds are an `Engine`, a `Connection` or a `Session`.

## Write revisions

Revisions are files named `NNNN_slug.py` with sequential four digit ids. Order comes from `down_revision`, not from the file name.

```python
"""Add the widget table."""

import sqlalchemy as sa

from oa_configurator import Role
from oa_configurator.migrations import create_table_if_missing

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    create_table_if_missing(
        "widget",
        sa.Column("id", sa.Integer, primary_key=True),
        schema_tag=Role.PRIMARY,
    )
```

A revision runs once in each schema the spec is at. The helpers below change a table only in the schema that hosts its tag. A change made with Alembic's `op` directly asks `hosts(tag)` first and resolves the tag with `revision_schema(tag)`.

`new_revision(SPEC, "Add the widget table")` writes the next file with the right ids, and `my-package migrate new "Add the widget table"` does the same when the command line is built with `include_new=True`. `validate_chain(SPEC)` belongs in the package's tests: it fails on branches, gaps in the ids and file names that do not match their revision.

Each revision commits on its own when the runner is given an `Engine`, so a failure at `0003` leaves `0002` applied and recorded. Given a `Connection` or `Session`, the runner takes part in the caller's transaction.

A revision that needs something only the caller has, such as a session on another database, reads it with `revision_extra("name")`. The caller passes `extras={"name": ...}` to `upgrade`. A revision that did not get its extra fails with a message naming it.

## Run revisions

| Function | Purpose |
|----------|---------|
| `current_revision(spec_at_schema, bind)` | Revision recorded in one schema, or `None` |
| `head_revision(spec)` | Latest revision in the package |
| `history(spec)` | All revisions, oldest first |
| `pending(spec_at_schema, bind, target)` | Revisions an upgrade of one schema would apply |
| `upgrade(spec_at_schema, bind, target, extras=...)` | Apply revisions to one schema up to `target` (default `"head"`) |
| `stamp(spec_at_schema, bind, revision)` | Record a revision in one schema without running anything |
| `downgrade(spec_at_schema, bind, target)` | Reverse revisions in one schema, when the spec sets `downgrade=True` |

`spec_at_schema` is `spec.at_schema(schema, tags)` or an item of `spec.at_each_schema(bind)`. Downgrade is off unless the spec turns it on. Even then a revision without a `downgrade()` stops the run before anything changes.

A login that cannot write a schema it has to change gets a `MigrationError` naming the schema and the login, which says that a user with write access must run the upgrade. Opening an engine reads the revision, which needs only `SELECT` on the version table. On Postgres every upgrade and stamp grants `SELECT` on it to `PUBLIC`, so a reader granted access before the table existed can still read it. The table holds only a revision id, and a login still needs `USAGE` on the schema to reach it. A login that cannot read it anyway gets a `MigrationError` naming the grant to run.

## Check a database when it is opened

A package decides what "new" means for its own database. `holds_no_tables_of` finds a schema new when none of the tables of a metadata under the tags it hosts exist there. A package whose data decides it passes its own function.

```python
from functools import partial

import sqlalchemy as sa

from oa_configurator.migrations import SchemaRevisionError, ensure_revision, holds_no_tables_of

from my_package.models import Base


# Each package defines its own error so existing `except RuntimeError` handlers keep working.
class WidgetStoreVersionError(SchemaRevisionError, RuntimeError):
    pass


is_new = partial(holds_no_tables_of, metadata=Base.metadata)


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

`ensure_revision` checks every schema of the spec against the head before it stamps any. It raises when one is behind, ahead of the installed code, or has no recorded revision although it already holds data, and the message names the schema. The error carries `current` and `expected`, and is the class passed as `error`, so a package can raise its own. `is_new` receives the bind and the schema, and is called only when that schema records no revision. A new schema is stamped at the head when `writable` is true and left alone otherwise. Two writers that open the same new schema at once may both try to stamp it. The one whose stamp fails finds the revision recorded and carries on, whatever error its database raised. Alembic keeps the running migration in process-wide state, so the runner lets one Alembic command run at a time in a process. It returns the status of each schema.

`revision_status(spec_at_schema, bind)` returns the same comparison for one schema without raising: a `RevisionStatus` with the recorded and expected revision, a `RevisionState` (`MATCHED`, `NEW`, `UNVERSIONED`, `BEHIND` or `AHEAD`) and a message. Use it to report on a schema.

## Upgrade a database

`upgrade_or_stamp(spec, bind, target, is_new=..., dry_run=...)` brings every schema of the spec to `target`. A new schema is stamped at `target` instead of replaying the history. It returns an `UpgradeResult` for each schema, with the revisions applied or the revision stamped. With `dry_run=True` nothing changes and the results say what would happen.

Each schema is upgraded in its own transactions. Schemas on different databases cannot be changed atomically, so a failure leaves the schemas not yet reached behind. The gate reports them and running the upgrade again continues, which is why revisions are written to be repeatable.

## Changes that are safe to repeat

A database created at a later layout still replays every revision from the start, so a revision checks before it changes. Call these from inside `upgrade()`.

| Function | Purpose |
|----------|---------|
| `has_table(name, schema_tag=...)` | Whether the table exists |
| `has_column(table, column, schema_tag=...)` | Whether the table has the column |
| `create_table_if_missing(name, *columns, schema_tag=...)` | Create the table unless it exists or the running schema does not host the tag |
| `add_column_if_missing(table, column, schema_tag=...)` | Add the column unless it exists or the running schema does not host the tag |
| `drop_column_if_exists(table, column, schema_tag=...)` | Drop the column and the indexes on it, if the table has the column and the running schema hosts the tag |
| `revision_schema(tag)` | Physical schema of a schema tag on the running connection |

DuckDB cannot alter a table that has an index, so `drop_column_if_exists` rebuilds the table there and keeps its other indexes.

Each helper resolves the tag to the physical schema itself, because Alembic builds `ALTER TABLE` from the name it is given and the connection's schema translate map does not rewrite it.

## Create a database

`create_db(resolved, metadata, schema_claims=..., migrations=...)` creates every schema-tagged table of `metadata` on the databases a resolved database spans, routing each tag to the database that hosts it. Each spec in `migrations` is stamped at its head in every hosted schema that held none of the metadata's tables beforehand, as `holds_no_tables_of` decides, and records no revision for it, because that schema was created at the current layout. A schema that already held tables is left unversioned, since its tables may predate the current layout. Upgrade or stamp it with the command line. The revisions are written before the tables, in one transaction per database, so a failed stamp or a failed table creation leaves no tables behind, also on SQLite. `schema_claims` are added to the engines it builds. `create_tables(connection, tables, resolved=...)` creates a given set of tables on one connection and leaves out foreign keys to a database that cannot hold them.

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

The app has `history`, `status` (exit code 1 when an upgrade is needed), `upgrade [--to] [--dry-run]` and `stamp`. `downgrade` is added when the spec supports it, and `new` when `include_new=True`. The commands that touch a database act on every schema of the spec and name the schema they report on. The commands dispose the engine that `open_engine` returns.

`is_new` is optional. With it, a new schema needs no upgrade: `status` reports it as fine and `upgrade` records the head instead of replaying the history, as `upgrade_or_stamp` does. Without it, a schema that records no revision is treated as old and every revision runs. Add package specific commands to the returned app as to any Typer app.
