"""The migration framework: runner, gate, scaffold and command line.

Runner and gate tests run on every dialect against a toy revision chain. Each
revision creates one table so the effect of an upgrade is visible.
"""

from __future__ import annotations

import textwrap
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa
import sqlalchemy.orm as so
import typer
from conftest import _FIELD_BY_DIALECT
from sqlalchemy.exc import IntegrityError, OperationalError
from typer.testing import CliRunner

from oa_configurator import (
    ConnectionConfig,
    GenericDatabaseConfig,
    Resolver,
    Role,
    StackConfig,
    physical_schema_of,
)
from oa_configurator.config import OAConfiguratorConfig
from oa_configurator.domains.resources.sql import Dialect
from oa_configurator.migrations import (
    BASE,
    MigrationError,
    MigrationSpec,
    RevisionState,
    SchemaRevisionError,
    build_migration_app,
    current_revision,
    downgrade,
    ensure_revision,
    head_revision,
    history,
    new_revision,
    pending,
    revision_status,
    stamp,
    upgrade,
    upgrade_or_stamp,
    validate_chain,
)
from oa_configurator.testing import DIALECT_PARAMS, isolated_test_database

_HINT = "Run the upgrade."


def write_revision(
    versions: Path,
    number: int,
    body: str,
    *,
    downgrade_body: str | None = "pass",
    slug: str | None = None,
) -> None:
    """Write toy revision *number*, chained to the one before it."""
    revision = f"{number:04d}"
    down = "None" if number == 1 else repr(f"{number - 1:04d}")
    source = f'''"""Revision {revision}."""

from alembic import op
import sqlalchemy as sa

from oa_configurator.migrations import revision_extra

revision = {revision!r}
down_revision = {down}


def upgrade() -> None:
{textwrap.indent(textwrap.dedent(body), "    ")}
'''
    if downgrade_body is not None:
        source += f"""

def downgrade() -> None:
{textwrap.indent(textwrap.dedent(downgrade_body), "    ")}
"""
    versions.mkdir(parents=True, exist_ok=True)
    (versions / f"{revision}_{slug or 'step'}.py").write_text(source)


@pytest.fixture
def toy():
    """Build a spec over a toy chain whose revision N creates and drops table ``<prefix>_N``."""

    def build(
        tmp_path: Path,
        count: int = 3,
        *,
        downgrade_enabled: bool = False,
        **overrides,
    ) -> MigrationSpec:
        prefix = f"toy_{uuid.uuid4().hex[:8]}"
        versions = tmp_path / "versions"
        for number in range(1, count + 1):
            table = f"{prefix}_{number}"
            write_revision(
                versions,
                number,
                f'op.create_table("{table}", sa.Column("id", sa.Integer))',
                downgrade_body=f'op.drop_table("{table}")',
            )
        spec = MigrationSpec(
            "toy store",
            versions,
            f"{prefix}_alembic_version",
            frozenset({Role.PRIMARY}),
            downgrade=downgrade_enabled,
        )
        return replace(spec, **overrides)

    return build


def table_of(spec: MigrationSpec, number: int) -> str:
    """Name of the table revision *number* of a toy spec creates."""
    return f"{spec.version_table.removesuffix('_alembic_version')}_{number}"


@pytest.fixture(params=DIALECT_PARAMS)
def migration_engine(request):
    """A committing engine per dialect. Toy tables are dropped before the database goes away."""
    with isolated_test_database(
        OAConfiguratorConfig,
        _FIELD_BY_DIALECT[request.param],
        dialect=request.param,
        request=request,
        schema_claims=(),
    ) as db:
        engine = db.committing_engine
        try:
            yield engine
        finally:
            with engine.begin() as connection:
                for name in sa.inspect(connection).get_table_names():
                    if name.startswith("toy_"):
                        connection.execute(sa.text(f'DROP TABLE IF EXISTS "{name}"'))


def only[T](per_schema: dict[str | None, T]) -> T:
    """The one entry of a result that is keyed by hosted schema."""
    (value,) = per_schema.values()
    return value


def tables(engine: sa.Engine) -> set[str]:
    return {name for name in sa.inspect(engine).get_table_names() if name.startswith("toy_")}


class TestHistory:
    def test_lists_revisions_oldest_first(self, toy, tmp_path):
        spec = toy(tmp_path)

        assert [r.revision for r in history(spec)] == ["0001", "0002", "0003"]
        assert history(spec)[0].description == "Revision 0001."
        assert head_revision(spec) == "0003"

    def test_branches_are_refused(self, toy, tmp_path):
        spec = toy(tmp_path)
        write_revision(spec.versions, 4, "pass", slug="left")
        write_revision(spec.versions, 5, "pass", slug="right")
        right = spec.versions / "0005_right.py"
        right.write_text(right.read_text().replace("'0004'", "'0003'"))

        with pytest.raises(MigrationError, match="more than one head"):
            history(spec)

    def test_empty_directory_has_no_head(self, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        spec.versions.mkdir(exist_ok=True)

        with pytest.raises(MigrationError, match="no revisions"):
            head_revision(spec)


class TestUpgrade:
    def test_applies_every_revision_then_nothing(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        applied = upgrade(spec.at_schema(None), migration_engine)

        assert [r.revision for r in applied] == ["0001", "0002", "0003"]
        assert current_revision(spec.at_schema(None), migration_engine) == "0003"
        assert tables(migration_engine) >= {table_of(spec, n) for n in (1, 2, 3)}
        assert upgrade(spec.at_schema(None), migration_engine) == ()

    def test_target_stops_early_and_resumes(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        upgrade(spec.at_schema(None), migration_engine, "0002")

        assert current_revision(spec.at_schema(None), migration_engine) == "0002"
        assert table_of(spec, 3) not in tables(migration_engine)
        assert [r.revision for r in upgrade(spec.at_schema(None), migration_engine)] == ["0003"]

    def test_target_behind_the_recorded_revision_does_nothing(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)

        assert upgrade(spec.at_schema(None), migration_engine, "0001") == ()
        assert current_revision(spec.at_schema(None), migration_engine) == "0003"

    def test_pending_lists_without_changing_anything(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine, "0001")

        assert [r.revision for r in pending(spec.at_schema(None), migration_engine)] == [
            "0002",
            "0003",
        ]
        assert [r.revision for r in pending(spec.at_schema(None), migration_engine, "0002")] == [
            "0002"
        ]
        assert current_revision(spec.at_schema(None), migration_engine) == "0001"

    def test_unknown_target_is_refused(self, migration_engine, toy, tmp_path):
        with pytest.raises(MigrationError, match="Unknown toy store revision '0009'"):
            upgrade(toy(tmp_path).at_schema(None), migration_engine, "0009")

    def test_failing_revision_leaves_earlier_ones_applied(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        write_revision(spec.versions, 3, 'raise RuntimeError("boom")')

        with pytest.raises(RuntimeError, match="boom"):
            upgrade(spec.at_schema(None), migration_engine)

        assert current_revision(spec.at_schema(None), migration_engine) == "0002"
        assert tables(migration_engine) >= {table_of(spec, 1), table_of(spec, 2)}

    def test_connection_takes_part_in_the_callers_transaction(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)

        with migration_engine.begin() as connection:
            upgrade(spec.at_schema(None), connection)
            assert current_revision(spec.at_schema(None), connection) == "0003"

        assert current_revision(spec.at_schema(None), migration_engine) == "0003"


class TestExtras:
    def test_revision_reads_the_extra_it_was_given(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        write_revision(
            spec.versions,
            1,
            'op.create_table(revision_extra("table"), sa.Column("id", sa.Integer))',
        )
        table = f"toy_{uuid.uuid4().hex[:8]}_extra"

        upgrade(spec.at_schema(None), migration_engine, extras={"table": table})

        assert table in tables(migration_engine)

    def test_missing_extra_names_it_and_changes_nothing(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        write_revision(spec.versions, 1, 'revision_extra("cdm")')

        with pytest.raises(MigrationError, match="needs the 'cdm' extra"):
            upgrade(spec.at_schema(None), migration_engine)

        assert current_revision(spec.at_schema(None), migration_engine) is None


class TestSession:
    def test_session_is_accepted_and_takes_part_in_its_transaction(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)

        with so.Session(migration_engine) as session:
            upgrade(spec.at_schema(None), session)
            assert current_revision(spec.at_schema(None), session) == "0003"
            session.commit()

        assert current_revision(spec.at_schema(None), migration_engine) == "0003"


class TestStamp:
    def test_records_a_revision_without_running_it(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        stamp(spec.at_schema(None), migration_engine, "0002")

        assert current_revision(spec.at_schema(None), migration_engine) == "0002"
        assert not tables(migration_engine) - {spec.version_table}

    def test_head_alias_and_connection(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        with migration_engine.begin() as connection:
            stamp(spec.at_schema(None), connection, "head")

        assert current_revision(spec.at_schema(None), migration_engine) == "0003"

    def test_unknown_revision_is_refused(self, migration_engine, toy, tmp_path):
        with pytest.raises(MigrationError, match="Unknown toy store revision '0009'"):
            stamp(toy(tmp_path).at_schema(None), migration_engine, "0009")


class TestDowngrade:
    def test_reverses_down_to_the_target(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path, downgrade_enabled=True)
        upgrade(spec.at_schema(None), migration_engine)

        reversed_revisions = downgrade(spec.at_schema(None), migration_engine, "0001")

        assert [r.revision for r in reversed_revisions] == ["0003", "0002"]
        assert current_revision(spec.at_schema(None), migration_engine) == "0001"
        assert table_of(spec, 1) in tables(migration_engine)
        assert not tables(migration_engine) & {table_of(spec, 2), table_of(spec, 3)}

    def test_base_reverses_everything(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path, downgrade_enabled=True)
        upgrade(spec.at_schema(None), migration_engine)

        downgrade(spec.at_schema(None), migration_engine, BASE)

        assert current_revision(spec.at_schema(None), migration_engine) is None

    def test_refused_when_the_spec_does_not_support_it(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)

        with pytest.raises(MigrationError, match="does not support downgrades"):
            downgrade(spec.at_schema(None), migration_engine, "0001")

    def test_revision_without_downgrade_stops_before_any_change(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path, downgrade_enabled=True)
        write_revision(spec.versions, 2, "pass", downgrade_body=None)
        upgrade(spec.at_schema(None), migration_engine)

        with pytest.raises(MigrationError, match="Revision 0002 .* cannot be reversed"):
            downgrade(spec.at_schema(None), migration_engine, "0001")

        assert current_revision(spec.at_schema(None), migration_engine) == "0003"


class TestGate:
    def gate(self, spec, engine, *, is_new=False):
        statuses = ensure_revision(
            spec, engine, is_new=lambda bind, spec_at_schema: is_new, hint=_HINT, writable=False
        )
        return only(statuses).state is RevisionState.NEW

    def test_matching_revision_passes(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)

        assert self.gate(spec, migration_engine) is False

    def test_new_database_is_reported_for_stamping(self, migration_engine, toy, tmp_path):
        assert self.gate(toy(tmp_path), migration_engine, is_new=True) is True

    def test_is_not_asked_once_a_revision_is_recorded(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)

        def never(bind, spec_at_schema) -> bool:
            raise AssertionError("is_new must not be called")

        statuses = ensure_revision(spec, migration_engine, is_new=never, hint=_HINT, writable=False)
        assert only(statuses).state is RevisionState.MATCHED

    def test_unversioned_existing_database_is_refused_with_the_hint(
        self, migration_engine, toy, tmp_path
    ):
        with pytest.raises(SchemaRevisionError, match="records no schema revision") as caught:
            self.gate(toy(tmp_path), migration_engine)

        assert _HINT in str(caught.value)
        assert (caught.value.current, caught.value.expected) == (None, "0003")

    def test_behind_is_refused_with_the_hint(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine, "0002")

        with pytest.raises(SchemaRevisionError, match="at schema revision 0002") as caught:
            self.gate(spec, migration_engine)

        assert _HINT in str(caught.value)
        assert (caught.value.current, caught.value.expected) == ("0002", "0003")

    def test_ahead_of_the_installed_code_says_to_upgrade_the_package(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)
        write_revision(spec.versions, 4, "pass")
        stamp(spec.at_schema(None), migration_engine, "0004")
        older = toy(tmp_path / "older", version_table=spec.version_table)

        with pytest.raises(SchemaRevisionError, match="Upgrade the package") as caught:
            self.gate(older, migration_engine)

        assert caught.value.current == "0004"

    def test_pending_refuses_a_revision_the_code_does_not_know(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)
        write_revision(spec.versions, 4, "pass")
        stamp(spec.at_schema(None), migration_engine, "0004")
        older = toy(tmp_path / "older", version_table=spec.version_table)

        with pytest.raises(SchemaRevisionError, match="does not know"):
            pending(older.at_schema(None), migration_engine)


class TestRevisionStatus:
    def status(self, spec, engine, *, is_new=None):
        return revision_status(spec.at_schema(None), engine, is_new=is_new, hint=_HINT)

    def test_matched(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)

        status = self.status(spec, migration_engine)

        assert (status.state, status.current, status.expected) == (
            RevisionState.MATCHED,
            "0003",
            "0003",
        )
        assert status.ok

    def test_new_needs_the_new_database_test(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        assert self.status(
            spec, migration_engine, is_new=lambda bind, spec_at_schema: True
        ).state is (RevisionState.NEW)
        assert self.status(spec, migration_engine).state is RevisionState.UNVERSIONED

    def test_unversioned_and_behind_carry_the_hint_and_are_not_ok(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)
        unversioned = self.status(spec, migration_engine)
        upgrade(spec.at_schema(None), migration_engine, "0002")
        behind = self.status(spec, migration_engine)

        assert unversioned.state is RevisionState.UNVERSIONED
        assert behind.state is RevisionState.BEHIND
        assert _HINT in unversioned.message
        assert _HINT in behind.message
        assert not unversioned.ok
        assert not behind.ok

    def test_ahead_says_to_upgrade_the_package(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)
        write_revision(spec.versions, 4, "pass")
        stamp(spec.at_schema(None), migration_engine, "0004")
        older = toy(tmp_path / "older", version_table=spec.version_table)

        status = self.status(older, migration_engine)

        assert status.state is RevisionState.AHEAD
        assert "Upgrade the package" in status.message


class TestEnsureRevision:
    def ensure(self, spec, engine, *, is_new=True, writable=True, **kwargs):
        return only(
            ensure_revision(
                spec,
                engine,
                is_new=lambda bind, spec_at_schema: is_new,
                hint=_HINT,
                writable=writable,
                **kwargs,
            )
        )

    def test_writer_stamps_a_new_database_at_the_head(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        status = self.ensure(spec, migration_engine)

        assert status.state is RevisionState.NEW
        assert current_revision(spec.at_schema(None), migration_engine) == "0003"

    def test_reader_leaves_a_new_database_unrecorded(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        self.ensure(spec, migration_engine, writable=False)

        assert current_revision(spec.at_schema(None), migration_engine) is None

    def test_matching_database_is_left_alone(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine)

        assert self.ensure(spec, migration_engine, is_new=False).state is RevisionState.MATCHED

    def test_mismatch_raises_the_given_error_class(self, migration_engine, toy, tmp_path):
        class StoreError(SchemaRevisionError, RuntimeError):
            pass

        with pytest.raises(StoreError, match="records no schema revision") as caught:
            self.ensure(toy(tmp_path), migration_engine, is_new=False, error=StoreError)

        assert (caught.value.current, caught.value.expected) == (None, "0003")

    @pytest.mark.parametrize(
        "lost",
        [
            IntegrityError("INSERT", {}, Exception("duplicate key")),
            OperationalError("CREATE TABLE", {}, Exception("table already exists")),
        ],
        ids=["duplicate-row", "existing-table"],
    )
    def test_losing_the_stamp_race_carries_on(
        self, migration_engine, toy, tmp_path, monkeypatch, lost
    ):
        spec = toy(tmp_path)
        real_stamp = stamp

        def stamped_by_another_writer(spec_at_schema, bind, revision):
            real_stamp(spec_at_schema, bind, revision)
            raise lost

        monkeypatch.setattr("oa_configurator.migrations.runner.stamp", stamped_by_another_writer)

        self.ensure(spec, migration_engine)

        assert current_revision(spec.at_schema(None), migration_engine) == "0003"

    def test_a_stamp_failure_that_recorded_nothing_is_raised(
        self, migration_engine, toy, tmp_path, monkeypatch
    ):
        def failing(spec_at_schema, bind, revision):
            raise IntegrityError("INSERT", {}, Exception("not a race"))

        monkeypatch.setattr("oa_configurator.migrations.runner.stamp", failing)

        with pytest.raises(IntegrityError):
            self.ensure(toy(tmp_path), migration_engine)

    def test_writers_in_several_threads_each_record_their_revision(self, toy, tmp_path):
        spec = toy(tmp_path)
        stack = StackConfig.for_session(
            connections={
                f"store_{n}": ConnectionConfig(
                    dialect="sqlite", database_name=str(tmp_path / f"store_{n}.db")
                )
                for n in range(8)
            },
            databases={
                f"store_{n}": GenericDatabaseConfig(connection=f"store_{n}") for n in range(8)
            },
        )
        resolver = Resolver(stack)
        engines = [resolver.resolve_database(name).create_engine() for name in stack.databases]

        with ThreadPoolExecutor(len(engines)) as pool:
            list(pool.map(lambda engine: self.ensure(spec, engine), engines))

        assert {current_revision(spec.at_schema(None), engine) for engine in engines} == {"0003"}
        for engine in engines:
            engine.dispose()


class TestUpgradeOrStamp:
    def test_new_database_is_stamped_without_running_revisions(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path)

        result = only(
            upgrade_or_stamp(spec, migration_engine, is_new=lambda bind, spec_at_schema: True)
        )

        assert (result.revisions, result.stamped) == ((), "0003")
        assert current_revision(spec.at_schema(None), migration_engine) == "0003"
        assert tables(migration_engine) == {spec.version_table}

    def test_dry_run_changes_nothing(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)

        new = only(
            upgrade_or_stamp(
                spec, migration_engine, is_new=lambda bind, spec_at_schema: True, dry_run=True
            )
        )
        old = only(upgrade_or_stamp(spec, migration_engine, dry_run=True))

        assert new.stamped == "0003"
        assert [revision.revision for revision in old.revisions] == ["0001", "0002", "0003"]
        assert current_revision(spec.at_schema(None), migration_engine) is None
        assert tables(migration_engine) == set()

    def test_existing_database_runs_the_pending_revisions(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path)
        upgrade(spec.at_schema(None), migration_engine, "0001")

        result = only(
            upgrade_or_stamp(
                spec, migration_engine, is_new=lambda bind, spec_at_schema: True, extras={}
            )
        )

        assert [revision.revision for revision in result.revisions] == ["0002", "0003"]
        assert result.stamped is None
        assert current_revision(spec.at_schema(None), migration_engine) == "0003"

    def test_unknown_target_is_refused_for_a_new_database(self, migration_engine, toy, tmp_path):
        with pytest.raises(MigrationError, match="Unknown"):
            upgrade_or_stamp(
                toy(tmp_path), migration_engine, "0099", is_new=lambda bind, spec_at_schema: True
            )


class TestDdl:
    def revision(self, spec, body: str) -> None:
        write_revision(spec.versions, 1, body, downgrade_body=None)

    def test_helpers_change_only_what_is_missing(self, migration_engine, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        table = f"toy_{uuid.uuid4().hex[:8]}_ddl"
        self.revision(
            spec,
            f"""
            from oa_configurator import Role
            from oa_configurator.migrations import (
                add_column_if_missing,
                create_table_if_missing,
                has_column,
                has_table,
            )
            tag = Role.PRIMARY
            assert not has_table("{table}", schema_tag=tag)
            assert create_table_if_missing("{table}", sa.Column("id", sa.Integer), schema_tag=tag)
            assert not create_table_if_missing("{table}", sa.Column("id", sa.Integer), schema_tag=tag)
            assert add_column_if_missing("{table}", sa.Column("extra", sa.Integer), schema_tag=tag)
            assert not add_column_if_missing("{table}", sa.Column("extra", sa.Integer), schema_tag=tag)
            assert has_column("{table}", "extra", schema_tag=tag)
            assert not has_column("{table}", "absent", schema_tag=tag)
            assert not create_table_if_missing("{table}_elsewhere", sa.Column("id", sa.Integer), schema_tag="unhosted")
            """,
        )

        upgrade_or_stamp(spec, migration_engine)

        inspector = sa.inspect(migration_engine)
        schema = physical_schema_of(migration_engine)
        assert {column["name"] for column in inspector.get_columns(table, schema=schema)} == {
            "id",
            "extra",
        }
        assert not inspector.has_table(f"{table}_elsewhere", schema=schema)

    def test_drop_column_keeps_the_rows_and_the_other_indexes(
        self, migration_engine, toy, tmp_path
    ):
        spec = toy(tmp_path, count=0)
        table = f"toy_{uuid.uuid4().hex[:8]}_drop"
        self.revision(
            spec,
            f"""
            from oa_configurator import Role
            from oa_configurator.migrations import (
                create_table_if_missing,
                drop_column_if_exists,
                has_column,
            )
            tag = Role.PRIMARY
            create_table_if_missing(
                "{table}",
                sa.Column("id", sa.Integer, primary_key=True),
                sa.Column("a", sa.Integer),
                sa.Column("b", sa.Integer),
                schema_tag=tag,
            )
            op.create_index("ix_{table}_a", "{table}", ["a"])
            op.create_index("ix_{table}_ab", "{table}", ["a", "b"])
            op.create_index("ix_{table}_b", "{table}", ["b"], unique=True)
            op.get_bind().execute(sa.text("INSERT INTO {table} VALUES (1, 2, 3)"))
            assert drop_column_if_exists("{table}", "a", schema_tag=tag)
            assert not drop_column_if_exists("{table}", "a", schema_tag=tag)
            assert not has_column("{table}", "a", schema_tag=tag)
            assert not drop_column_if_exists("{table}", "b", schema_tag="unhosted")
            """,
        )

        upgrade_or_stamp(spec, migration_engine)

        inspector = sa.inspect(migration_engine)
        schema = physical_schema_of(migration_engine)
        assert {column["name"] for column in inspector.get_columns(table, schema=schema)} == {
            "id",
            "b",
        }
        assert {
            index["name"]: index["unique"] for index in inspector.get_indexes(table, schema=schema)
        } == {f"ix_{table}_b": True}
        with migration_engine.connect() as connection:
            assert connection.execute(sa.text(f"SELECT id, b FROM {table}")).all() == [(1, 3)]

    def test_drop_column_keeps_expression_indexes_on_duckdb(self, migration_engine, toy, tmp_path):
        if migration_engine.dialect.name != Dialect.DUCKDB:
            pytest.skip("Only DuckDB rebuilds the table, and only it reflects expression indexes.")
        spec = toy(tmp_path, count=0)
        table = f"toy_{uuid.uuid4().hex[:8]}_expr"
        self.revision(
            spec,
            f"""
            from oa_configurator import Role
            from oa_configurator.migrations import create_table_if_missing, drop_column_if_exists
            create_table_if_missing(
                "{table}",
                sa.Column("id", sa.Integer),
                sa.Column("name", sa.String),
                schema_tag=Role.PRIMARY,
            )
            op.execute("CREATE INDEX ix_{table} ON {table} (lower(name))")
            drop_column_if_exists("{table}", "id", schema_tag=Role.PRIMARY)
            """,
        )

        upgrade_or_stamp(spec, migration_engine)

        indexes = sa.inspect(migration_engine).get_indexes(
            table, schema=physical_schema_of(migration_engine)
        )
        assert [index["name"] for index in indexes] == [f"ix_{table}"]


class TestScaffold:
    def test_writes_sequential_revisions_that_chain(self, toy, tmp_path):
        spec = toy(tmp_path, count=0)

        first = new_revision(spec, "Add widgets table")
        second = new_revision(spec, "Backfill widgets")

        assert (first.name, second.name) == (
            "0001_add_widgets_table.py",
            "0002_backfill_widgets.py",
        )
        assert [r.revision for r in history(spec)] == ["0001", "0002"]
        assert "down_revision = '0001'" in second.read_text()
        validate_chain(spec)

    def test_downgrade_stub_follows_the_spec(self, toy, tmp_path):
        without = new_revision(toy(tmp_path / "a", count=0), "x")
        with_downgrade = new_revision(toy(tmp_path / "b", count=0, downgrade_enabled=True), "x")

        assert "def downgrade" not in without.read_text()
        assert "def downgrade" in with_downgrade.read_text()

    def test_continues_an_existing_chain(self, toy, tmp_path):
        spec = toy(tmp_path)

        assert new_revision(spec, "next").name == "0004_next.py"

    def test_non_numeric_head_is_refused(self, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        spec.versions.mkdir(exist_ok=True)
        (spec.versions / "abc_x.py").write_text('revision = "abc"\ndown_revision = None\n')

        with pytest.raises(MigrationError, match="must be numbers"):
            new_revision(spec, "next")

    def test_validate_reports_gaps_and_file_names(self, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        write_revision(spec.versions, 1, "pass")
        (spec.versions / "0001_step.py").rename(spec.versions / "first.py")
        write_revision(spec.versions, 3, "pass")
        (spec.versions / "0003_step.py").write_text(
            (spec.versions / "0003_step.py").read_text().replace("'0002'", "'0001'")
        )

        with pytest.raises(MigrationError) as caught:
            validate_chain(spec)

        assert "revision 0003 sits at position 0002" in str(caught.value)
        assert "file first.py does not start with '0001_'" in str(caught.value)


@pytest.fixture
def cli(sqlite_db):
    """Build the command line for a spec over a SQLite file, returning it with an engine on that file."""

    def build(spec: MigrationSpec, **options) -> tuple[typer.Typer, sa.Engine]:
        engine = sqlite_db.committing_engine
        app = build_migration_app(
            spec, open_engine=lambda: engine, command="toy migrate", **options
        )
        return app, engine

    return build


@pytest.mark.sqlite
class TestCli:
    def run(self, app, *args, **kwargs):
        return CliRunner().invoke(app, list(args), **kwargs)

    def test_history_lists_revisions(self, cli, toy, tmp_path):
        app, _ = cli(toy(tmp_path))

        result = self.run(app, "history")

        assert result.exit_code == 0
        assert "0001  Revision 0001." in result.output
        assert "0003" in result.output

    def test_status_fails_until_upgraded(self, cli, toy, tmp_path):
        spec = toy(tmp_path)
        app, engine = cli(spec)

        behind = self.run(app, "status")
        assert behind.exit_code == 1
        assert "recorded revision none, expected 0003." in behind.output
        assert "toy migrate upgrade" in behind.output

        upgrade(spec.at_schema(None), engine)
        assert self.run(app, "status").exit_code == 0

    def test_status_says_when_the_database_is_ahead(self, cli, toy, tmp_path):
        spec = toy(tmp_path / "newer", count=4)
        older = toy(tmp_path / "older", version_table=spec.version_table)
        app, engine = cli(older)
        upgrade(spec.at_schema(None), engine)

        result = self.run(app, "status")

        assert result.exit_code == 1
        assert "Upgrade the package" in result.output

    def test_dry_run_changes_nothing(self, cli, toy, tmp_path):
        spec = toy(tmp_path)
        app, engine = cli(spec)

        result = self.run(app, "upgrade", "--dry-run")

        assert result.exit_code == 0
        assert "would apply" in result.output
        assert current_revision(spec.at_schema(None), engine) is None

    def test_upgrade_applies_and_a_second_run_has_nothing_to_do(self, cli, toy, tmp_path):
        spec = toy(tmp_path)
        app, engine = cli(spec)

        assert self.run(app, "upgrade", "--to", "0002").exit_code == 0
        assert current_revision(spec.at_schema(None), engine) == "0002"
        assert self.run(app, "upgrade").exit_code == 0
        assert "Nothing to upgrade" in self.run(app, "upgrade").output

    def test_unknown_revision_exits_with_the_message(self, cli, toy, tmp_path):
        app, _ = cli(toy(tmp_path))

        for args in (("upgrade", "--to", "0009"), ("stamp", "0009", "--yes")):
            result = self.run(app, *args)
            assert result.exit_code == 1
            assert "Unknown toy store revision '0009'" in result.output

    def test_stamp_needs_confirmation(self, cli, toy, tmp_path):
        spec = toy(tmp_path)
        app, engine = cli(spec)

        declined = self.run(app, "stamp", "0002", input="n\n")
        assert declined.exit_code != 0
        assert current_revision(spec.at_schema(None), engine) is None

        assert self.run(app, "stamp", "0002", "--yes").exit_code == 0
        assert current_revision(spec.at_schema(None), engine) == "0002"

    def test_downgrade_is_mounted_only_when_the_spec_supports_it(self, cli, toy, tmp_path):
        app, _ = cli(toy(tmp_path))

        assert self.run(app, "downgrade", "base", "--yes").exit_code == 2

    def test_downgrade_reverses(self, cli, toy, tmp_path):
        spec = toy(tmp_path, downgrade_enabled=True)
        app, engine = cli(spec)
        upgrade(spec.at_schema(None), engine)

        result = self.run(app, "downgrade", "0001", "--yes")

        assert result.exit_code == 0
        assert current_revision(spec.at_schema(None), engine) == "0001"

    def test_extras_are_supplied_to_revisions(self, cli, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        write_revision(
            spec.versions,
            1,
            'op.create_table(revision_extra("table"), sa.Column("id", sa.Integer))',
        )
        app, engine = cli(spec, extras=lambda: {"table": "toy_from_extras"})

        assert self.run(app, "upgrade").exit_code == 0
        assert "toy_from_extras" in sa.inspect(engine).get_table_names()

    def test_new_database_needs_no_upgrade_with_the_hook(self, cli, toy, tmp_path):
        spec = toy(tmp_path)
        app, engine = cli(spec, is_new=lambda bind, spec_at_schema: True)

        status = self.run(app, "status")
        assert status.exit_code == 0
        assert "is new" in status.output

        dry = self.run(app, "upgrade", "--dry-run")
        assert "Would record revision 0003" in dry.output
        assert current_revision(spec.at_schema(None), engine) is None

        assert self.run(app, "upgrade").exit_code == 0
        assert current_revision(spec.at_schema(None), engine) == "0003"
        assert not sa.inspect(engine).has_table(table_of(spec, 1))

    def test_old_database_still_replays_with_the_hook(self, cli, toy, tmp_path):
        spec = toy(tmp_path)
        app, engine = cli(spec, is_new=lambda bind, spec_at_schema: False)

        assert self.run(app, "status").exit_code == 1
        assert self.run(app, "upgrade").exit_code == 0
        assert sa.inspect(engine).has_table(table_of(spec, 1))

    def test_hook_is_not_asked_once_a_revision_is_recorded(self, cli, toy, tmp_path):
        spec = toy(tmp_path)

        def never(bind, spec_at_schema) -> bool:
            raise AssertionError("is_new must not be called")

        app, engine = cli(spec, is_new=never)
        upgrade(spec.at_schema(None), engine, "0002")

        assert self.run(app, "status").exit_code == 1
        assert self.run(app, "upgrade").exit_code == 0

    def test_new_is_mounted_only_on_request(self, cli, toy, tmp_path):
        spec = toy(tmp_path, count=0)
        without, _ = cli(spec)
        with_new, _ = cli(spec, include_new=True)

        assert self.run(without, "new", "x").exit_code == 2
        assert self.run(with_new, "new", "Add widgets").exit_code == 0
        assert (spec.versions / "0001_add_widgets.py").exists()
