"""Migrations on a database that hosts several schemas: each keeps its own version table."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
import typer
from sqlalchemy.exc import ProgrammingError
from typer.testing import CliRunner

from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    ResolvedCDMDatabase,
    Resolver,
    SchemaClaim,
    StackConfig,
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

pytestmark = pytest.mark.duckdb

_REVISION = '''"""Create one table named after the tags hosted in the schema."""

from alembic import op
import sqlalchemy as sa

from oa_configurator.migrations import revision_extra, revision_schema

revision = "0001"
down_revision = None


def upgrade() -> None:
    tags = sorted(revision_extra("hosted_tags"))
    op.create_table(
        f"tags_{'_'.join(tags)}", sa.Column("id", sa.Integer), schema=revision_schema(tags[0])
    )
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
    return MigrationSpec("toy store", versions, "toy_alembic_version")


def _is_new(bind, spec_at_schema) -> bool:
    return True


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

    def test_a_bind_without_hosting_information_hosts_the_default_schema(self):
        assert hosted_schemas(sa.create_engine("sqlite://")) == {None: frozenset()}  # noqa: TID251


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
        assert inspector.has_table("tags_primary_results", schema="cdm")
        assert inspector.has_table("tags_vocab", schema="vocab")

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


class TestVersionTableName:
    def test_the_bare_alembic_name_is_refused(self, tmp_path):
        with pytest.raises(MigrationError, match="prefix followed by '_alembic_version'"):
            MigrationSpec("toy store", tmp_path, "alembic_version")

    def test_a_name_without_the_suffix_is_refused(self, tmp_path):
        with pytest.raises(MigrationError, match="prefix followed by"):
            MigrationSpec("toy store", tmp_path, "toy_versions")
