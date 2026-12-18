"""Creating the tables of a schema-tagged metadata, and recording the revision of the databases."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.schema import CreateTable

from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    ResolvedCDMDatabase,
    Resolver,
    Role,
    SchemaClaim,
    StackConfig,
    create_db,
    create_tables,
)
from oa_configurator.migrations import MigrationSpec, current_revision, stamp


def _resolved(tmp_path, *, split: bool):
    connections = {
        "primary": ConnectionConfig(dialect="sqlite", database_name=str(tmp_path / "primary.db")),
    }
    vocab_connection = "primary"
    if split:
        connections["vocab"] = ConnectionConfig(
            dialect="sqlite", database_name=str(tmp_path / "vocab.db")
        )
        vocab_connection = "vocab"
    resolver = Resolver(
        StackConfig.for_session(
            connections=connections,
            databases={
                "test_cdm": CDMDatabaseConfig(
                    connection="primary", vocab_connection=vocab_connection
                )
            },
        )
    )
    return resolver.resolve_database("test_cdm")


@pytest.fixture
def engine(sqlite_db):
    return sqlite_db.committing_engine.execution_options(
        schema_translate_map={"primary": None, "vocab": None}
    )


@pytest.mark.sqlite
def test_create_tables_colocated(tmp_path, engine):
    resolved = _resolved(tmp_path, split=False)
    metadata = sa.MetaData()
    primary = sa.Table(
        "primary_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="primary"
    )
    vocab = sa.Table(
        "vocab_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="vocab"
    )
    with engine.begin() as connection:
        create_tables(connection, [primary, vocab], resolved=resolved)

    assert sa.inspect(engine).has_table("primary_table")
    assert sa.inspect(engine).has_table("vocab_table")


@pytest.mark.sqlite
def test_create_tables_split_drops_cross_database_fk_and_keeps_local_fk(tmp_path, engine):
    resolved = _resolved(tmp_path, split=True)
    metadata = sa.MetaData()
    parent = sa.Table(
        "parent", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="primary"
    )
    child = sa.Table(
        "child",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parent_id", sa.Integer, sa.ForeignKey("primary.parent.id")),
        sa.Column("remote_id", sa.Integer, sa.ForeignKey("vocab.remote.id")),
        schema="primary",
    )
    with engine.begin() as connection:
        create_tables(connection, [parent, child], resolved=resolved)

    foreign_keys = sa.inspect(engine).get_foreign_keys("child")
    assert [fk["referred_table"] for fk in foreign_keys] == ["parent"]


@pytest.mark.sqlite
def test_create_tables_crossing_subset_resolves_local_fk_to_existing_table(tmp_path, engine):
    resolved = _resolved(tmp_path, split=True)
    metadata = sa.MetaData()
    parent = sa.Table(
        "local_parent", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="primary"
    )
    sa.Table(
        "remote_parent", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="vocab"
    )
    child = sa.Table(
        "crossing_child",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parent_id", sa.Integer, sa.ForeignKey("primary.local_parent.id")),
        sa.Column("remote_id", sa.Integer, sa.ForeignKey("vocab.remote_parent.id")),
        schema="primary",
    )
    with engine.begin() as connection:
        parent.create(connection)
        create_tables(connection, [child], resolved=resolved)

    assert sa.inspect(engine).has_table("crossing_child")
    assert [
        fk["referred_table"] for fk in sa.inspect(engine).get_foreign_keys("crossing_child")
    ] == ["local_parent"]


@pytest.mark.sqlite
def test_create_tables_rejects_multiple_database_transactions(tmp_path, engine):
    resolved = _resolved(tmp_path, split=True)
    metadata = sa.MetaData()
    primary = sa.Table("primary_table", metadata, sa.Column("id", sa.Integer), schema="primary")
    vocab = sa.Table("vocab_table", metadata, sa.Column("id", sa.Integer), schema="vocab")
    with (
        engine.begin() as connection,
        pytest.raises(ValueError, match="share one database transaction"),
    ):
        create_tables(connection, [primary, vocab], resolved=resolved)


@pytest.mark.sqlite
def test_create_tables_crossing_path_accepts_non_base_metadata(tmp_path, engine):
    resolved = _resolved(tmp_path, split=True)
    metadata = sa.MetaData()
    external = sa.Table(
        "external_table",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("remote_id", sa.Integer, sa.ForeignKey("vocab.remote.id")),
        schema="primary",
    )
    with engine.begin() as connection:
        create_tables(connection, [external], resolved=resolved)

    assert sa.inspect(engine).has_table("external_table")
    assert sa.inspect(engine).get_foreign_keys("external_table") == []


@pytest.mark.sqlite
def test_create_db_rejects_one_bind_for_split_database(tmp_path, engine):
    resolved = _resolved(tmp_path, split=True)
    with pytest.raises(ValueError, match="one bind cannot host both databases"):
        create_db(resolved, sa.MetaData(), bindable=engine)


@pytest.mark.sqlite
def test_create_db_requires_a_resolved_database(engine):
    with pytest.raises(TypeError, match="requires a ResolvedDatabase"):
        create_db(engine, sa.MetaData())


def test_create_db_rejects_an_untagged_table(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    metadata = sa.MetaData()
    sa.Table("untagged", metadata, sa.Column("id", sa.Integer, primary_key=True))

    with pytest.raises(ValueError, match="no schema tag"):
        create_db(resolved, metadata)


@pytest.mark.duckdb
def test_create_tables_resolves_a_schema_claims_only_tag_on_duckdb():
    """A tag claimed only via create_engine(schema_claims=[...]), not present in
    resolved's own config, must still resolve inside foreign_key_can_span()
    instead of raising UnregisteredSchemaTagError."""
    stack = StackConfig.for_session(
        connections={"main": ConnectionConfig(dialect="duckdb", database_name=":memory:")},
        databases={
            "test_cdm": CDMDatabaseConfig(connection="main", cdm_schema="cdm", vocab_schema="vocab")
        },
    )
    resolved = Resolver(stack).resolve_database("test_cdm")
    assert isinstance(resolved, ResolvedCDMDatabase)
    engine, _ = resolved.create_engines(
        schema_claims=[SchemaClaim(schema_tag="custom", physical_schema="cdm")]
    )

    metadata = sa.MetaData()
    primary = sa.Table(
        "primary_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="primary"
    )
    custom = sa.Table(
        "custom_table",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("primary_id", sa.Integer, sa.ForeignKey("primary.primary_table.id")),
        schema="custom",
    )

    with engine.begin() as connection:
        create_tables(connection, [primary, custom], resolved=resolved)
        foreign_keys = sa.inspect(connection).get_foreign_keys("custom_table", schema="cdm")

    assert [fk["referred_table"] for fk in foreign_keys] == ["primary_table"]
    engine.dispose()


def _spec(tmp_path, name: str = "toy") -> MigrationSpec:
    versions = tmp_path / f"{name}_versions"
    versions.mkdir()
    (versions / "0001_first.py").write_text(
        '"""First."""\nrevision = "0001"\ndown_revision = None\n\ndef upgrade() -> None:\n    pass\n'
    )
    return MigrationSpec(
        name, versions, f"{name}_alembic_version", frozenset({Role.PRIMARY, Role.VOCAB})
    )


def _revisions(spec: MigrationSpec, bind) -> dict[str | None, str | None]:
    """The revision recorded in each schema *bind* hosts."""
    return {
        spec_at_schema.schema: current_revision(spec_at_schema, bind)
        for spec_at_schema in spec.at_each_schema(bind)
    }


def _metadata() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table(
        "primary_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="primary"
    )
    sa.Table("vocab_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="vocab")
    return metadata


def _database(resolved) -> sa.Engine:
    engine, _ = resolved.create_engines()
    return engine


def test_create_db_creates_the_tables(tmp_path):
    resolved = _resolved(tmp_path, split=False)

    create_db(resolved, _metadata())

    engine = _database(resolved)
    assert {"primary_table", "vocab_table"} <= set(sa.inspect(engine).get_table_names())
    engine.dispose()


def test_create_db_records_the_head_of_each_spec(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)

    create_db(resolved, _metadata(), migrations=[spec])

    engine = _database(resolved)
    assert _revisions(spec, engine) == {None: "0001"}
    engine.dispose()


def test_create_db_records_the_head_on_each_database_of_a_split(tmp_path):
    resolved = _resolved(tmp_path, split=True)
    spec = _spec(tmp_path)

    create_db(resolved, _metadata(), migrations=[spec])

    primary, vocab = resolved.create_engines()
    assert _revisions(spec, primary) == _revisions(spec, vocab) == {None: "0001"}
    primary.dispose()
    vocab.dispose()


def test_create_db_leaves_a_recorded_revision_alone(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)
    (spec.versions / "0002_second.py").write_text(
        '"""Second."""\nrevision = "0002"\ndown_revision = "0001"\n\n'
        "def upgrade() -> None:\n    pass\n"
    )
    create_db(resolved, _metadata(), migrations=[spec])
    engine = _database(resolved)
    stamp(spec.at_schema(None), engine, "0001")

    create_db(resolved, _metadata(), migrations=[spec])

    assert _revisions(spec, engine) == {None: "0001"}
    engine.dispose()


def test_create_db_does_not_stamp_a_database_that_already_held_tables(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)
    create_db(resolved, _metadata())

    create_db(resolved, _metadata(), migrations=[spec])

    engine = _database(resolved)
    assert _revisions(spec, engine) == {None: None}
    engine.dispose()


def test_create_db_without_specs_records_nothing(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)

    create_db(resolved, _metadata())

    engine = _database(resolved)
    assert _revisions(spec, engine) == {None: None}
    engine.dispose()


def _duckdb_resolved(tmp_path) -> ResolvedCDMDatabase:
    stack = StackConfig.for_session(
        connections={
            "main": ConnectionConfig(dialect="duckdb", database_name=str(tmp_path / "store.duckdb"))
        },
        databases={
            "test_cdm": CDMDatabaseConfig(connection="main", cdm_schema="cdm", vocab_schema="vocab")
        },
    )
    resolved = Resolver(stack).resolve_database("test_cdm")
    assert isinstance(resolved, ResolvedCDMDatabase)
    return resolved


@pytest.mark.duckdb
def test_create_db_records_the_head_in_each_schema_it_hosts(tmp_path):
    resolved = _duckdb_resolved(tmp_path)
    spec = _spec(tmp_path)

    create_db(resolved, _metadata(), migrations=[spec])

    engine, _ = resolved.create_engines()
    assert _revisions(spec, engine) == {"cdm": "0001", "vocab": "0001"}
    inspector = sa.inspect(engine)
    for schema in ("cdm", "vocab"):
        assert inspector.has_table(spec.version_table, schema=schema)
    engine.dispose()


@pytest.mark.duckdb
def test_a_failing_stamp_leaves_no_tables(tmp_path, monkeypatch):
    resolved = _duckdb_resolved(tmp_path)

    def failing(spec_at_schema, bind, revision):
        raise RuntimeError("cannot stamp")

    monkeypatch.setattr("oa_configurator.migrations.stamp", failing)

    with pytest.raises(RuntimeError, match="cannot stamp"):
        create_db(resolved, _metadata(), migrations=[_spec(tmp_path)])

    engine, _ = resolved.create_engines()
    inspector = sa.inspect(engine)
    assert not inspector.has_table("primary_table", schema="cdm")
    assert not inspector.has_table("vocab_table", schema="vocab")
    engine.dispose()


def test_a_failed_stamp_on_sqlite_leaves_no_tables_and_a_retry_records_the_revision(
    tmp_path, monkeypatch
):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)

    def failing(spec_at_schema, bind, revision):
        raise RuntimeError("cannot stamp")

    with monkeypatch.context() as patch:
        patch.setattr("oa_configurator.migrations.stamp", failing)
        with pytest.raises(RuntimeError, match="cannot stamp"):
            create_db(resolved, _metadata(), migrations=[spec])

    engine = _database(resolved)
    assert not sa.inspect(engine).has_table("primary_table")
    create_db(resolved, _metadata(), migrations=[spec])
    assert _revisions(spec, engine) == {None: "0001"}
    engine.dispose()


def test_failed_table_creation_on_sqlite_rolls_back_the_stamp(tmp_path, monkeypatch):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)
    real_create_tables = create_tables

    def failing_after_one(connection, tables, **kwargs):
        real_create_tables(connection, tables[:1], **kwargs)
        raise RuntimeError("cannot create")

    with monkeypatch.context() as patch:
        patch.setattr("oa_configurator.domains.resources.creation.create_tables", failing_after_one)
        with pytest.raises(RuntimeError, match="cannot create"):
            create_db(resolved, _metadata(), migrations=[spec])

    engine = _database(resolved)
    assert set(sa.inspect(engine).get_table_names()) <= {spec.version_table}
    assert _revisions(spec, engine) == {None: None}
    engine.dispose()


@pytest.mark.duckdb
def test_a_schema_holding_only_a_version_table_can_be_claimed(tmp_path):
    resolved = _duckdb_resolved(tmp_path)
    spec = _spec(tmp_path)
    create_db(resolved, _metadata(), migrations=[spec])
    engine, _ = resolved.create_engines()
    with engine.begin() as connection:
        connection.execute(sa.text("DELETE FROM oa_configurator_provenance.schema_registry"))
        connection.execute(sa.text('DROP TABLE "cdm"."primary_table"'))
        connection.execute(sa.text('DROP TABLE "vocab"."vocab_table"'))
    engine.dispose()

    resolved.create_engines()[0].dispose()


@pytest.mark.postgresql
def test_create_tables_leaves_the_constraints_of_the_metadata_as_it_found_them(pg_db, monkeypatch):
    """Without the testing plugin's global guard, Postgres' deferred key would leak into SQLite DDL."""
    monkeypatch.setattr(
        sa.MetaData,
        "create_all",
        getattr(sa.MetaData.create_all, "__wrapped__", sa.MetaData.create_all),
    )
    metadata = sa.MetaData()
    sa.Table(
        "circular_a",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("b_id", sa.Integer, sa.ForeignKey("primary.circular_b.id", name="fk_a_b")),
        schema="primary",
    )
    sa.Table(
        "circular_b",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("a_id", sa.Integer, sa.ForeignKey("primary.circular_a.id", name="fk_b_a")),
        schema="primary",
    )

    assert pg_db.resolved is not None
    create_tables(pg_db.connection, list(metadata.tables.values()), resolved=pg_db.resolved)

    sqlite = sqlite_dialect()
    ddl = [str(CreateTable(table).compile(dialect=sqlite)) for table in metadata.tables.values()]
    assert all("FOREIGN KEY" in statement for statement in ddl)
