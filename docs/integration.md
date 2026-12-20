# Integration

!!! info
    This guide showcases how to make your package support `omop-config configure <package>` and use `oa-configurator` for engine creation and logging.

---

## Overview

Each package that integrates with `oa-configurator`:

1. Subclasses `PackageConfigBase` with its typed config fields
2. Registers the class via an entry point in `pyproject.toml`
3. Calls `MyPackageConfig.get_config()` to read its config
4. Resolves its database entry with `Resolver.from_active_config().resolve_database(name)` and builds its SQLAlchemy engines from it
5. Calls `configure_logging(verbosity=verbose, extra_namespaces=["<package>"])` at startup

---
## Steps for integration

### 1: Add the dependency

In your `pyproject.toml`:

```toml
[project.dependencies]
"oa-configurator>=0.2.0"  # version may vary
```

---

### 2. Define your config class

In `src/<package>/config.py`:

```python
from typing import Annotated, ClassVar
from pydantic import Field
from oa_configurator import CDMDatabaseConfig, PackageConfigBase, RefTo


class MyPackageConfig(PackageConfigBase):
    tool_name: ClassVar[str] = "my_package"  # maps to [tools.my_package] in TOML

    # A field naming an entry in [databases.*] of kind "cdm". `omop-config
    # configure` offers to reuse an existing one or create it on the spot.
    cdm_db: Annotated[str, RefTo(CDMDatabaseConfig)] = "cdm_db"

    # Plain typed fields, backed by the [tools.my_package] TOML section
    backend: str = Field(default="default", description="Backend to use.")
    data_path: str | None = Field(default=None, description="Path to local data files.")
```

`get_config()` is inherited from `PackageConfigBase`: call `MyPackageConfig.get_config()` to load from the active stack config. It delegates to `Resolver.resolve_package_config()`, which reads the `[tools.my_package]` section and validates every `RefTo`-marked field against it. Defaults are only offered by `omop-config configure`, which writes every value to the section. A field set to `None` is listed under `_unset` in the section and reads as `None`. A field that is neither stored nor listed, such as one a package release added, raises `ConfigurationError`, so run `omop-config configure my_package` (or `--defaults` in CI) once before the package reads its config. Fields cannot declare aliases.

#### What package users get from the CLI

`omop-config configure my_package` checks the complete proposed section with `MyPackageConfig` before it saves anything. This includes ordinary field constraints, cross-field validators, and missing or wrong-kind `RefTo` targets. CLI strings are converted to the model's real Python types before being written to TOML, and an invalid proposal leaves the existing file unchanged.

A default `RefTo` value is still a real reference. For example, if `cdm_db` defaults to the name `"cdm_db"`, that database must exist before a non-interactive configure command can succeed. In scripted setup, create the target first or pass nested `--set` values that create the target chain in the same command. In the interactive flow, the user can create or select the missing target when prompted.

#### Add configuration to your own application

If your package has its own web form, desktop screen, or API, use `plan_configure()` rather than duplicating the CLI's field and `RefTo` logic:

```python
from oa_configurator import plan_configure

candidate = plan_configure(MyPackageConfig, current_config, proposed_values)
```

The result is a new complete stack; `current_config` is unchanged. Submitted nested dictionaries can create or update the entries behind `RefTo` fields, while omitted fields continue to use their stored values. Resolution and schema failures raise `ConfigIssuesError` (`PackageConfigInvalidError` is one), whose `issues` are `ConfigIssue` values with a stable `IssueCode`, an optional dotted `field_path` to place beside the relevant input (`None` for an entry-level failure such as a cross-field validator), and package or entry context. Present any other `ConfigurationError` as a reference problem. Once the user has reviewed the result, persist it with a separate `save_stack_config(candidate)` call. The library functions raise exceptions without printing CLI text or raising `typer.Exit`.

---

### 3. Register the entry point

```toml
[project.entry-points."omop.config"]
my_package = "my_package.config:MyPackageConfig"
```

After installing your package, `omop-config configure my_package` will find and prompt through your fields.

---

### 4. Engine creation

`resolve_database(name)` returns a different type depending on the entry's `kind`, and each type has its own engine call:

| Entry `kind` | Resolves to | Engine call | Returns |
|---|---|---|---|
| `generic` (`GenericDatabaseConfig`) | `ResolvedDatabase` | `create_engine()` | one engine |
| `cdm` (`CDMDatabaseConfig`) | `ResolvedCDMDatabase` | `create_engines()` | `(primary, vocab)` |

A generic database has one connection and one schema:

```python
from oa_configurator import Resolver

engine = Resolver.from_active_config().resolve_database("my_store").create_engine()
```

A CDM database can keep its vocabulary on a database of its own, so it always yields two engines:

```python
from oa_configurator import Resolver

config = MyPackageConfig.get_config()
primary, vocab = Resolver.from_active_config().resolve_database(config.cdm_db).create_engines()
```

`vocab` is the same object as `primary` when the vocabulary shares the primary database. Both engines apply the `schema_translate_map`, so OMOP ORM models route to the right schemas without changes. `create_engine()` and `Resolver.resolve_engine()` raise `TypeError` on a CDM entry.

Every engine `create_engines()` builds refuses a statement that references a table hosted on the other database (`CrossDatabaseStatementError`), so sending vocabulary work to the primary engine fails instead of reading a stale copy. Raw `text()` SQL carries no table metadata and is not checked.

#### Creating tables with unenforced foreign keys

Use this recipe when your models declare a foreign key the target database cannot enforce, such as DuckDB's rejection of keys crossing schemas. For a DuckDB database with CDM tables in `clinical` and vocabulary tables in `vocabulary`, a condition's reference to a vocabulary concept can't be enforced; its reference to a person in `clinical` can.

Calling `Base.metadata.create_all()` directly fails on the cross-schema key. Inspect the unenforced keys instead, and create copies with those keys removed. The original models keep their foreign keys, so SQLAlchemy can still infer ORM joins from them.

This assumes `Base` is your declarative base, `resolved` is your resolved CDM database, and `primary, vocab = resolved.create_engines()` has already run. All tables below share one physical database, so `vocab` and `primary` are the same engine:

```python
from oa_configurator import (
    claimed_schema_tags,
    physical_schema_of,
    unenforced_foreign_keys,
    without_cross_engine_foreign_keys,
)

tables = list(Base.metadata.tables.values())
with primary.begin() as connection:
    physical_schemas = {
        tag: physical_schema_of(connection, schema_tag=tag)
        for tag in claimed_schema_tags(connection)
    }
    for item in unenforced_foreign_keys(
        tables, resolved=resolved, physical_schemas=physical_schemas
    ):
        print(item.constraint.table.fullname, item.reason)

    ddl_tables = without_cross_engine_foreign_keys(
        tables, resolved=resolved, physical_schemas=physical_schemas
    )
    ddl_tables[0].metadata.create_all(connection, tables=ddl_tables)
```

For a `condition` table in the `primary` tag, the report includes `primary.condition cross_schema`; the copy keeps its `person` foreign key and drops its vocabulary one.

**Omitting a foreign key removes database enforcement.** The report only tells you which references need a separate validation step; it doesn't perform one. Pass the same table batch and `physical_schemas` to both calls, including every table being created together, since cyclic keys are only classified correctly across the whole set. For tables split across physical databases, create each database's batch on its own engine.

See the [foreign-key API reference](api/resources.md#foreign-key-feasibility-and-omission-reporting) for the other `reason` values and the limits of these checks.

#### DuckDB DDL limits for indexes, decimals, and foreign keys

DuckDB has no partial-index support. A partial non-unique index (`postgresql_where` or `sqlite_where`) is logged and omitted. A partial *unique* index raises `CompileError` instead, so table creation can't silently weaken a uniqueness guarantee; set `info={"duckdb_partial_index_policy": "application_enforced"}` on the index only when something else already enforces it.

DuckDB also needs an explicit precision and scale for decimal columns, e.g. `sa.Numeric(18, 6)`; a bare `sa.Numeric()`/`sa.NUMERIC()`/`sa.DECIMAL()` raises `CompileError` rather than silently rounding on DuckDB's implicit default. `sa.Float` is unaffected.

A foreign key declaring `ON DELETE`/`ON UPDATE` `CASCADE`, `SET NULL`, or `SET DEFAULT` raises `CompileError` on `CREATE TABLE`; DuckDB doesn't support those actions. `NO ACTION` and `RESTRICT` are unaffected.

---

### 5. Logging

At your package's CLI entry point or startup:

```python
from oa_configurator import configure_logging

# verbosity comes from the -v/-vv CLI flag count
configure_logging(verbosity=verbose, extra_namespaces=["my_package"])
```

Pass `load_stack_config()` as the first argument instead of `verbosity=` to use the `[logging]` block from the config file:

```python
configure_logging(load_stack_config(), verbosity=verbose, extra_namespaces=["my_package"])
```

---

## Testing

Tests fall into two tiers with different requirements.

### Unit tests: `StackConfig.for_session()`

Unit and mock-based tests must never touch `~/.config/omop/config.toml`. Use `StackConfig.for_session()` with `monkeypatch` to inject a fully in-memory config:

```python
from oa_configurator import StackConfig, Resolver


def test_something(monkeypatch):
    cfg = StackConfig.for_session(
        connections={"db": {"dialect": "sqlite", "database_name": ":memory:"}},
        databases={"cdm": {"kind": "cdm", "connection": "db"}},
        tools={"my_package": {"backend": "test_backend"}},
    )
    monkeypatch.setattr("my_package.module.load_stack_config", lambda: cfg)
    # ... test against the in-memory config
```

This covers the vast majority of tests. No file I/O, no environment-specific setup needed.

!!! success "`for_session() + monkeypatch` is NOT a fallback"
    `for_session()` + `monkeypatch` is for isolated unit tests where only config *values* matter, not config *source*. It **MUST NEVER** be used to paper over missing configuration in CI or local dev. If a code path needs `get_config()`/`load_stack_config()` to succeed at all, you
    need to provide a real configuration for the test case.

### Integration tests: a dedicated test database

For tests that exercise a real database (e.g. PostgreSQL-specific SQL, bulk loading, trigger management), use a **dedicated named database** in the user's config, never a copy of the production database under a different guise.

The convention is `test_<package>_db_<dialect>` (e.g. `test_cdm_db_pg` for a Postgres-backed field, `test_cdm_db_sqlite` for a SQLite one), one field per dialect your package's tests actually exercise. What marks a field as a test field is `RefTo(CDMDatabaseConfig, is_test=True)` (or `RefTo(GenericDatabaseConfig, is_test=True)`, whichever kind the package's real database is), not its Python name, which carries no meaning to `oa-configurator` itself. Keeping the *value* distinct from the production database is still a mandatory safety guard: the test suite must never accidentally connect to a production database. Declare one field per dialect rather than reusing a single field for both: a field that's genuinely dialect-agnostic (works whether it happens to resolve to Postgres or SQLite) is rare in practice, and a field pinned to a specific dialect via `dialect=` (below) will raise if it ever resolves to the wrong one, since a mismatch is treated as a real misconfiguration, never silently substituted.

In `conftest.py`, resolve the test database via the `isolated_test_database()` context manager, which fails with a message naming the field when `config.toml` is missing or doesn't have this database configured yet, provisions it if needed, and yields an already-isolated `.connection`/`.session` pair.
- Postgres wraps the whole thing in one transaction that's rolled back on exit (nothing your test does ever commits, so concurrent test runs against the same shared server can't collide);
- SQLite gets a fresh, disposable database per call:

```python
@pytest.fixture
def pg_db(request):
    from oa_configurator.testing import isolated_test_database
    from my_package.config import MyPackageConfig

    with isolated_test_database(MyPackageConfig, "test_cdm_db_pg", request=request) as db:
        yield db  # db.connection (Core) / db.session (ORM)
```

!!! info
    Passing `request` makes the fixture fail at setup when its test lacks the routing mark (see [Routing marks](#routing-marks)).

`isolated_test_database(cls, field_name)` always takes the field name explicitly, with no auto-discovery, so it resolves without requiring the rest of your package's config (e.g. a required `cdm_db` field) to also be configured. That's deliberate on both counts: a CI runner that only provisions a test database shouldn't need a "production" database configured just to find it, and a class with more than one `is_test=True` field (one per dialect, per the convention above) would otherwise have no way to say which one a caller means.

Pass `dialect=` to pin the resolved connection to a specific dialect regardless of what the field happens to resolve to. A mismatch always raises, and an unconfigured field falls back to that dialect's own zero-config provisioning if it supports one (SQLite always does; Postgres doesn't, since it needs a real server):

```python
@pytest.fixture
def empty_engine(request):
    with isolated_test_database(
        MyPackageConfig,
        "test_cdm_db_sqlite",
        dialect=Dialect.SQLITE,
        request=request,
    ) as db:
        yield db.connection.engine
```

For the rare case where the code under test constructs its own engine/connection and needs to see real, committed state (rather than the rolled-back transaction above), use `isolated_test_schema(engine)` instead (see `oa_configurator.testing`'s module docstring).

!!! note "Migrating from `resolve_test_database` (removed in 2.0)"
    `resolve_test_database`/`ensure_test_db_exists`/`create_fresh_test_db`/`drop_test_db`/`ensure_test_user_exists`/`require_pg_extension` and the `requires_database` pytest marker are removed as of 2.0. Replace any use of them with `isolated_test_database()`, which provisions automatically and needs no manual teardown.

#### Provisioning the test database

The test database must be provisioned for real before pytest runs. There is no fallback that papers over a missing one, by design (see the callout above). A field targeting SQLite needs no provisioning at all: leave it unconfigured in `config.toml`, and `isolated_test_database(..., dialect="sqlite")` builds a disposable instance with no server, no credentials, nothing to set up.

A package field marked `is_test=True` (e.g. `test_cdm_db_pg: Annotated[str | None, RefTo(CDMDatabaseConfig, is_test=True)] = None`) gets special handling in `omop-config configure <package>`'s **interactive** flow: it asks whether to configure a test database, and if you accept, recurses through creating both the connection and the database, marking the connection `test_only = true` automatically and refusing to reuse (or collide with) a non-test connection's host/database combination. `resolve_package_config()` (used by `get_config()` and this interactive flow alike) separately enforces, every time your config loads, that an `is_test=True` field always resolves to a `test_only=true` connection and an `is_test=False` field never does. Pointing either one at the wrong kind of connection raises `ConfigurationError` immediately, not just when a test happens to run.

Non-interactively, `--test-only` is an ordinary flag on `connections add` (accepting `true`/`false`/`yes`/`no`/`1`/`0`):

```bash
omop-config connections add test_cdm \
  --dialect postgresql+psycopg --host localhost --port 5432 \
  --user test --password test --database-name test_db --test-only true

omop-config databases add cdm test_cdm_db_pg --connection test_cdm --cdm-schema <my-schema>

omop-config configure <package> --test-cdm-db-pg test_cdm_db_pg
```

The `--test-cdm-db-pg` flag above is the field's own auto-generated flag (`test_cdm_db_pg` -> `--test-cdm-db-pg`); it points the field at an already-created database by name, same as any other `RefTo` field passed non-interactively. Or do it in the single `configure` call directly with `--set` (see [Docker Compose](#docker-compose) below):

```bash
omop-config configure <package> \
  --set test_cdm_db_pg.kind=cdm \
  --set test_cdm_db_pg.connection.dialect=postgresql+psycopg \
  --set test_cdm_db_pg.connection.host=localhost \
  --set test_cdm_db_pg.connection.database_name=test_db \
  --set test_cdm_db_pg.connection.test_only=true \
  --set test_cdm_db_pg.cdm_schema=<my-schema>
```

=== "Local development"

    Run `omop-config configure <package>` and answer `Y` when asked to configure a test database field.

=== "CI"

    Either provision the connection and database ahead of time (as part of image build or a setup step) and pass the package's test-field flag, or do it all in one `--set`-based `configure` call, as shown above.

!!! info "Safety"
    The test database must point to a dedicated, empty database.
    If your test session drops and recreates schemas, add a runtime guard that compares the
    resolved URL of `test_cdm_db_pg` against all other configured databases and calls
    `pytest.fail()` on any match.

### Routing marks

Every supported dialect has a pytest mark named after it: `postgresql`, `sqlite` and `duckdb`. These routing marks select the CI job that runs a test. A test that needs a database carries the mark of every job it should run in, and a test without a routing mark needs no database. Mark a whole module with `pytestmark` and a single test with a decorator:

```python
pytestmark = pytest.mark.postgresql


@pytest.mark.sqlite
def test_on_sqlite(sqlite_db): ...
```

A fixture that passes `request` to `isolated_test_database()` raises at setup, before any DDL runs, when its test lacks the routing mark. The required mark is the dialect by default. A package whose CI jobs route on something else names it with `routing_mark=`:

```python
with isolated_test_database(
    MyPackageConfig, "test_cdm_db_pg", request=request, routing_mark="pgvector"
) as db:
    yield db
```

A session-scoped fixture cannot see the marks of the test that uses it. A function-scoped fixture that builds on it calls `require_routing_mark(request, field_name, mark)` from `oa_configurator.testing` itself.

A test whose database field is not configured fails, and the message names the field. A machine without that database deselects its tests by routing mark, for example `pytest -m "not postgresql"`. SQLite and DuckDB need no configuration.

Run one job's tests with `pytest -m postgresql`, and the tests that need no database with `pytest -m "not (sqlite or duckdb or postgresql)"`. Set `--strict-markers` in `addopts` so a misspelled mark is an error.

### Testing across dialects

A fixture that needs to exercise the *same* test body against every supported dialect should use `DIALECT_PARAMS` rather than a hand-rolled `params=` list. Each param carries the routing mark of its dialect, so the test runs in each dialect's job:

```python
from oa_configurator import Dialect
from oa_configurator.testing import DIALECT_PARAMS, isolated_test_database

# Maps each dialect to this repo's test database field.
_FIELD_BY_DIALECT = {
    Dialect.POSTGRESQL: "test_cdm_db_pg",
    Dialect.SQLITE: "test_cdm_db_sqlite",
    Dialect.DUCKDB: "test_cdm_db_duckdb",
}


@pytest.fixture(params=DIALECT_PARAMS)
def db(request):
    with isolated_test_database(
        MyPackageConfig,
        _FIELD_BY_DIALECT[request.param],
        dialect=request.param,
        request=request,
    ) as db:
        yield db
```

`DIALECT_PARAMS` is generated from the same registry that backs `isolated_test_database()`'s dialect dispatch, so it always matches whatever dialects your installed `oa-configurator` actually supports.

#### Dialects in one process

The `oa_configurator.testing` plugin wraps `MetaData.create_all()` and `MetaData.drop_all()` in `preserve_create_rules()`, so tests of different dialects share one process. Without it, SQLAlchemy's `create_all()` on a dialect with `ALTER` support defers circular foreign keys and marks those constraints as such, and a later `create_all()` on SQLite then omits them silently.

Code that runs `create_all()` or `drop_all()` outside a test, such as an application bootstrap that may touch several dialects in one process, uses the helper directly:

```python
from oa_configurator import preserve_create_rules

with preserve_create_rules(Base.metadata):
    Base.metadata.create_all(engine)
```

### Adding a new dialect

`oa_configurator.testing` dispatches to one `TestDatabaseStrategy` subclass per dialect via a plain dict, keyed off SQLAlchemy's own dialect name string. Supporting a new dialect in tests means writing one subclass and registering it there. Once registered, that dialect's pytest marker and its slot in `DIALECT_PARAMS` follow automatically. Add the CI job that runs its mark.

---

## Multiple environments

### Adding a second database of the same kind

A package's own field just names a database by default (e.g. `cdm_db: Annotated[str, RefTo(CDMDatabaseConfig)] = "cdm_db"`). To point at a second one, for example a production CDM alongside a local development one, create the extra database under its own name and pass the field's own flag:

```bash
omop-config databases add cdm cdm_db_prod --connection cdm_prod --cdm-schema omop
omop-config configure omop_alchemy --cdm-db cdm_db_prod
```

This creates `cdm_db_prod` without touching the existing `cdm_db`, and points `omop_alchemy` at it.

### Choosing between databases of the same kind

There is no config-level "default database" toggle. When more than one database of the same kind exists, the caller names the one it wants explicitly. For two CDM databases:

```python
from oa_configurator import Resolver
from omop_alchemy.config import OmopAlchemyConfig

config = OmopAlchemyConfig.get_config()
resolver = Resolver.from_active_config()
prod_primary, prod_vocab = resolver.resolve_database("cdm_db_prod").create_engines()
dev_primary, dev_vocab = resolver.resolve_database(
    config.cdm_db
).create_engines()  # whatever cdm_db currently resolves to
```

For switching between whole environments (dev vs. prod) rather than picking one database among several, use distinctly-named connections and databases per environment, and point each deployment's `omop-config configure` flags at the right ones. There is no profile/overlay mechanism; naming is the only axis.

### Cross-package database references

A package that consumes a database owned by another package declares its own field with the same `RefTo(CDMDatabaseConfig)` type and the same default name (e.g. `cdm_db: Annotated[str, RefTo(CDMDatabaseConfig)] = "cdm_db"`). There is no typed cross-package pointer: two packages share an entry simply because both fields resolve to the same name. The shared database must be configured once, under that name, for both packages' references to resolve.

---

## Docker Compose

### How it works

`~/.config/omop/config.toml` lives on the host (or in a container's home directory) and is the single source of truth. Docker Compose is only needed to provide **database credentials** at container startup. The app itself always reads from the TOML file, never from environment variables at runtime.

The workflow:

1. A gitignored `.env` file holds secrets that Docker Compose substitutes into its YAML.
2. The container's startup command calls `omop-config connections add`/`databases add` with `--flags`, then `omop-config configure <package>` to point the package at what was just created, writing those values into `config.toml` **once at startup**.
3. After that, the app reads `config.toml` normally without any environment variables involved.

The `.env` file is a Docker Compose concern only. It is never loaded by the Python app.

### Example

`.env` (gitignored):

```bash
POSTGRES_USER=omop
POSTGRES_PASSWORD=secret
POSTGRES_DB=omop_cdm
```

`docker-compose.yml`:

```yaml
services:
  db:
    image: postgres:16
    environment:
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: ${POSTGRES_DB}

  app:
    build: .
    environment:
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: ${POSTGRES_DB}
    command: >
      bash -c "
        omop-config connections add cdm
          --dialect postgresql+psycopg --host db --port 5432
          --user $$POSTGRES_USER --password $$POSTGRES_PASSWORD
          --database-name $$POSTGRES_DB &&
        omop-config databases add cdm cdm_db --connection cdm --cdm-schema omop &&
        omop-config configure my_package --cdm-db cdm_db &&
        exec my_app_entrypoint
      "
```

!!! note "$$VAR escaping"
    Use `$$VAR` (double dollar) inside a `command:` string so Docker Compose passes the
    literal variable name to the shell rather than substituting it at YAML-parse time.

If your stack has more than one package pointing at the same database (e.g., `my_package` and `omop_alchemy`), the `connections add`/`databases add` steps only need to run once; add one `configure` call per package, chained with `&&`:

```yaml
command: >
  bash -c "
    omop-config connections add cdm
      --dialect postgresql+psycopg --host db --port 5432
      --user $$POSTGRES_USER --password $$POSTGRES_PASSWORD
      --database-name $$POSTGRES_DB &&
    omop-config databases add cdm cdm_db --connection cdm --cdm-schema omop &&
    omop-config configure omop_alchemy --cdm-db cdm_db &&
    omop-config configure my_package --cdm-db cdm_db &&
    exec my_app_entrypoint
  "
```

Each `configure` call is scoped to its own package's flags; `connections add`/`databases add` are shared setup steps run once regardless of how many packages point at the result.

### One-shot alternative: `--set`

For a single package pointing at a database nobody else needs to share, `configure` can create the connection and database in the same call via repeated `--set field.subfield=value` flags, instead of the three separate commands above:

```yaml
command: >
  bash -c "
    omop-config configure my_package
      --set cdm_db.kind=cdm
      --set cdm_db.connection.dialect=postgresql+psycopg
      --set cdm_db.connection.host=db
      --set cdm_db.connection.port=5432
      --set cdm_db.connection.user=$$POSTGRES_USER
      --set cdm_db.connection.password=$$POSTGRES_PASSWORD
      --set cdm_db.connection.database_name=$$POSTGRES_DB
      --set cdm_db.cdm_schema=omop &&
    exec my_app_entrypoint
  "
```

`cdm_db` here is the name of the package's own field (`Annotated[str, RefTo(CDMDatabaseConfig)]`), and `connection` is `DatabaseConfig`'s own field (shared by both kinds) naming a `[connections.*]` entry. The dotted path can go as deep as the reference chain does. The connection this creates is named after the database (`cdm_db`, from the field's own default), or pass `--set cdm_db.connection.name=<explicit-name>` to choose one. Prefer the three-command form above when more than one package needs to point at the same database, since `--set` creates a fresh one per call.

### Security note

The `config.toml` written by the container will contain the database password in plaintext. This is acceptable for local development containers. Restrict the file permissions:

```bash
chmod 600 ~/.config/omop/config.toml
```

`omop-config` will warn at load time if the file has looser permissions.

---

## TOML snippet for your README

Add a **Configuration** section to your package README:

```markdown
## Configuration

Requires `omop-config` to be run once. See the
[`oa-configurator` quickstart](link) for initial setup.

Add the following to `~/.config/omop/config.toml`:

\`\`\`toml
[tools.my_package]
backend   = "default"
data_path = "/path/to/data"
\`\`\`

Then run:
\`\`\`bash
omop-config configure my_package
\`\`\`
```
