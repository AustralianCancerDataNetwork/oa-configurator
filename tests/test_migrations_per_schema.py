"""Migrations on a database that hosts several schemas: each keeps its own version table."""

from __future__ import annotations

from dataclasses import replace

import pytest
import sqlalchemy as sa
import typer
from sqlalchemy.exc import ProgrammingError
from typer.testing import CliRunner

from oa_configurator import (
    SCHEMA_REGISTRY_SCHEMA,
    CDMDatabaseConfig,
    ConnectionConfig,
    GenericDatabaseConfig,
    ResolvedCDMDatabase,
    Resolver,
    Role,
    SchemaClaim,
    StackConfig,
    UnregisteredSchemaTagError,
    hosted_schemas,
)
from oa_configurator.migrations import (
    MigrationError,
    MigrationSpec,
    SchemaRevisionError,
    build_migration_app,
    current_revision,
    ensure_revision,
    stamp,
    upgrade,
    upgrade_or_stamp,
)

_REVISION = '''"""Create one table named after the tags hosted in the schema."""

import sqlalchemy as sa

from oa_configurator import Role
from oa_configurator.migrations import create_table_if_missing

revision = "0001"
down_revision = None


def upgrade() -> None:
    for tag in Role:
        create_table_if_missing(f"tag_{tag}", sa.Column("id", sa.Integer), schema_tag=tag)
'''


@pytest.fixture
def resolved(tmp_path) -> ResolvedCDMDatabase:
    stack = StackConfig.for_session(
        connections={
            "main": ConnectionConfig(dialect="duckdb", database_name=str(tmp_path / "store.duckdb"))
        },
        databases={
            "test_cdm": CDMDatabaseConfig(
                connection="main", cdm_schema="cdm", vocab_schema="vocab", results_schema="cdm"
            )
        },
    )
    database = Resolver(stack).resolve_database("test_cdm")
    assert isinstance(database, ResolvedCDMDatabase)
    return database


@pytest.fixture
def engine(resolved):
    built, _ = resolved.create_engines()
    yield built
    built.dispose()


@pytest.fixture
def spec(tmp_path) -> MigrationSpec:
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "0001_tags.py").write_text(_REVISION)
    return MigrationSpec("toy store", versions, "toy_alembic_version", frozenset(Role))


def _is_new(bind, spec_at_schema) -> bool:
    return True


@pytest.mark.duckdb
class TestHostedSchemas:
    def test_each_schema_lists_the_tags_that_live_in_it(self, engine):
        assert hosted_schemas(engine) == {
            "cdm": frozenset({"primary", "results"}),
            "vocab": frozenset({"vocab"}),
        }

    def test_a_caller_claim_adds_its_tag_to_the_schema_it_names(self, resolved):
        claim = SchemaClaim(schema_tag="extra", physical_schema="cdm")
        engine, _ = resolved.create_engines(schema_claims=[claim])

        assert hosted_schemas(engine)["cdm"] == frozenset({"primary", "results", "extra"})
        engine.dispose()

    def test_a_caller_claim_is_hosted_only_by_the_engine_it_routes_to(self, tmp_path):
        stack = StackConfig.for_session(
            connections={
                name: ConnectionConfig(dialect="sqlite", database_name=str(tmp_path / f"{name}.db"))
                for name in ("main", "vocab")
            },
            databases={"test_cdm": CDMDatabaseConfig(connection="main", vocab_connection="vocab")},
        )
        database = Resolver(stack).resolve_database("test_cdm")
        assert isinstance(database, ResolvedCDMDatabase)
        claim = SchemaClaim(schema_tag="extra", physical_schema=None)
        primary, vocab = database.create_engines(schema_claims=[claim])

        assert hosted_schemas(primary) == {None: frozenset({"primary", "results", "extra"})}
        assert hosted_schemas(vocab) == {None: frozenset({"vocab"})}
        primary.dispose()
        vocab.dispose()

    def test_a_bind_not_built_by_create_engine_is_refused(self):
        with pytest.raises(UnregisteredSchemaTagError, match="create_engine"):
            hosted_schemas(sa.create_engine("sqlite://"))  # noqa: TID251


_SECOND_LOGIN = "oa_configurator_test_vocab_login"


@pytest.fixture
def second_login(pg_db, cleanup_after_test) -> str:
    """A second login on pg_db's database that may read the schema registry."""
    server = pg_db.connection.engine
    with server.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql(
            f"CREATE ROLE {_SECOND_LOGIN} LOGIN PASSWORD '{server.url.password}'"
        )
        connection.exec_driver_sql(
            f"GRANT USAGE ON SCHEMA {SCHEMA_REGISTRY_SCHEMA} TO {_SECOND_LOGIN}"
        )
        connection.exec_driver_sql(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA_REGISTRY_SCHEMA} TO {_SECOND_LOGIN}"
        )

    def drop_login() -> None:
        with server.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f"DROP OWNED BY {_SECOND_LOGIN}")
            connection.exec_driver_sql(f"DROP ROLE {_SECOND_LOGIN}")

    cleanup_after_test(drop_login)
    return _SECOND_LOGIN


@pytest.mark.postgresql
class TestTwoLogins:
    def test_two_logins_on_one_database_each_host_their_own_roles(self, pg_db, second_login):
        login = pg_db.connection.engine.url
        connection_for = {
            name: ConnectionConfig(
                dialect=login.drivername,
                host=login.host,
                port=login.port,
                user=user,
                password=login.password,
                database_name=login.database,
            )
            for name, user in (("primary", login.username), ("vocab", second_login))
        }
        stack = StackConfig.for_session(
            connections=connection_for,
            databases={
                "test_cdm": CDMDatabaseConfig(
                    connection="primary", vocab_connection="vocab", vocab_schema="public"
                )
            },
        )
        database = Resolver(stack).resolve_database("test_cdm")
        assert isinstance(database, ResolvedCDMDatabase)
        primary, vocab = database.create_engines(register_claims=False)

        assert primary is not vocab
        assert Role.VOCAB not in set().union(*hosted_schemas(primary).values())
        assert set().union(*hosted_schemas(vocab).values()) == {Role.VOCAB}
        primary.dispose()
        vocab.dispose()

    @pytest.fixture
    def reader_schema(self, pg_db, second_login, cleanup_after_test) -> str:
        """A schema on pg_db's database that ``second_login`` may use, with no tables yet."""
        owner = pg_db.committing_engine
        schema = "oa_configurator_test_reader"
        with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {second_login}")
            connection.exec_driver_sql(
                f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {second_login}"
            )

        def drop_schema() -> None:
            with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")

        cleanup_after_test(drop_schema)
        return schema

    @pytest.fixture
    def reader(self, pg_connection_config, second_login):
        stack = StackConfig.for_session(
            connections={"reader": pg_connection_config.model_copy(update={"user": second_login})},
            databases={"store": GenericDatabaseConfig(connection="reader")},
        )
        engine = Resolver(stack).resolve_database("store").create_engine(register_claims=False)
        yield engine
        engine.dispose()

    def test_a_reader_granted_before_the_version_table_existed_can_read_it(
        self, pg_db, reader_schema, reader, spec
    ):
        stamp(spec.at_schema(reader_schema), pg_db.committing_engine, "0001")

        assert current_revision(spec.at_schema(reader_schema), reader) == "0001"

    def test_a_reader_without_select_on_the_version_table_is_told_the_grant(
        self, pg_db, reader_schema, reader, spec
    ):
        owner = pg_db.committing_engine
        stamp(spec.at_schema(reader_schema), owner, "0001")
        with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(
                f"REVOKE SELECT ON {reader_schema}.{spec.version_table} FROM PUBLIC"
            )

        with pytest.raises(
            MigrationError, match=rf"Grant it SELECT on {reader_schema}\.{spec.version_table}"
        ):
            current_revision(spec.at_schema(reader_schema), reader)


@pytest.mark.duckdb
class TestPerSchema:
    def test_each_schema_gets_its_own_version_table_and_hosted_tags(self, engine, spec):
        results = upgrade_or_stamp(spec, engine)

        assert {
            schema: [r.revision for r in result.revisions] for schema, result in results.items()
        } == {
            "cdm": ["0001"],
            "vocab": ["0001"],
        }
        inspector = sa.inspect(engine)
        for schema in ("cdm", "vocab"):
            assert inspector.has_table(spec.version_table, schema=schema)
        assert set(inspector.get_table_names(schema="cdm")) - {spec.version_table} == {
            "tag_primary",
            "tag_results",
        }
        assert set(inspector.get_table_names(schema="vocab")) - {spec.version_table} == {
            "tag_vocab"
        }

    def test_a_new_schema_is_stamped_and_the_others_upgraded_on_their_own(self, engine, spec):
        upgrade(spec.at_schema("cdm", frozenset({"primary", "results"})), engine)

        results = upgrade_or_stamp(spec, engine, is_new=_is_new)

        assert results["cdm"].revisions == () and results["cdm"].stamped is None
        assert results["vocab"].stamped == "0001"

    def test_the_gate_names_the_schema_that_is_behind(self, engine, spec):
        upgrade(spec.at_schema("cdm", frozenset({"primary", "results"})), engine)

        with pytest.raises(SchemaRevisionError, match="in schema 'vocab'"):
            ensure_revision(
                spec, engine, is_new=lambda bind, spec_at_schema: False, hint="", writable=True
            )

    def test_the_gate_stamps_only_the_new_schemas_of_a_writer(self, engine, spec):
        upgrade(spec.at_schema("cdm", frozenset({"primary", "results"})), engine)

        statuses = ensure_revision(
            spec,
            engine,
            is_new=lambda bind, spec_at_schema: spec_at_schema.schema == "vocab",
            hint="",
            writable=True,
        )

        assert set(statuses) == {"cdm", "vocab"}
        assert current_revision(spec.at_schema("vocab"), engine) == "0001"

    def test_the_gate_stamps_nothing_when_another_schema_is_refused(self, engine, spec):
        with pytest.raises(SchemaRevisionError, match="in schema 'vocab'"):
            ensure_revision(
                spec,
                engine,
                is_new=lambda bind, spec_at_schema: spec_at_schema.schema == "cdm",
                hint="",
                writable=True,
            )

        assert current_revision(spec.at_schema("cdm"), engine) is None

    def test_only_schemas_hosting_a_tag_of_the_spec_are_versioned(self, engine, spec):
        primary_only = replace(spec, schema_tags=frozenset({Role.PRIMARY}))

        statuses = ensure_revision(primary_only, engine, is_new=_is_new, hint="", writable=True)

        assert set(statuses) == {"cdm"}
        assert primary_only.at_each_schema(engine) == (
            primary_only.at_schema("cdm", frozenset({"primary"})),
        )
        assert not sa.inspect(engine).has_table(spec.version_table, schema="vocab")

    def test_stamping_records_the_revision_in_the_schema_it_is_given(self, engine, spec):
        stamp(spec.at_schema("vocab"), engine, "0001")

        assert current_revision(spec.at_schema("vocab"), engine) == "0001"
        assert current_revision(spec.at_schema("cdm"), engine) is None

    def test_a_login_that_cannot_write_a_schema_is_told_who_must_upgrade(
        self, engine, spec, monkeypatch
    ):
        class Denied(Exception):
            sqlstate = "42501"

        def deny(config, target):
            raise ProgrammingError("CREATE", {}, Denied("permission denied for schema vocab"))

        monkeypatch.setattr("oa_configurator.migrations.runner.command.upgrade", deny)

        with pytest.raises(MigrationError, match="in schema 'vocab'.*must run the upgrade"):
            upgrade(spec.at_schema("vocab", frozenset({"vocab"})), engine)


@pytest.mark.duckdb
class TestCli:
    def run(self, app, *args):
        return CliRunner().invoke(app, list(args))

    def app(self, resolved, spec) -> typer.Typer:
        return build_migration_app(
            spec, open_engine=lambda: resolved.create_engines()[0], command="toy migrate"
        )

    def test_status_reports_each_schema(self, resolved, engine, spec):
        upgrade(spec.at_schema("cdm", frozenset({"primary", "results"})), engine)

        result = self.run(self.app(resolved, spec), "status")

        assert result.exit_code == 1
        assert "in schema 'cdm' is at the expected schema revision 0001" in result.output
        assert "in schema 'vocab': recorded revision none, expected 0001" in result.output

    def test_upgrade_names_the_schema_it_changes(self, resolved, engine, spec):
        app = self.app(resolved, spec)

        dry = self.run(app, "upgrade", "--dry-run")
        assert dry.exit_code == 0
        assert "in schema 'cdm': would apply" in dry.output
        assert "in schema 'vocab': would apply" in dry.output

        assert self.run(app, "upgrade").exit_code == 0
        assert "Nothing to upgrade" in self.run(app, "upgrade").output

    def test_stamp_records_the_revision_in_every_schema(self, resolved, engine, spec):
        assert self.run(self.app(resolved, spec), "stamp", "0001", "--yes").exit_code == 0

        assert current_revision(spec.at_schema("cdm"), engine) == "0001"
        assert current_revision(spec.at_schema("vocab"), engine) == "0001"


@pytest.mark.duckdb
class TestVersionTableName:
    def test_the_bare_alembic_name_is_refused(self, tmp_path):
        with pytest.raises(MigrationError, match="prefix followed by '_alembic_version'"):
            MigrationSpec("toy store", tmp_path, "alembic_version", frozenset(Role))

    def test_a_spec_without_schema_tags_is_refused(self, tmp_path):
        with pytest.raises(MigrationError, match="names no schema tags"):
            MigrationSpec("toy store", tmp_path, "toy_alembic_version", frozenset())

    def test_a_name_without_the_suffix_is_refused(self, tmp_path):
        with pytest.raises(MigrationError, match="prefix followed by"):
            MigrationSpec("toy store", tmp_path, "toy_versions", frozenset(Role))
