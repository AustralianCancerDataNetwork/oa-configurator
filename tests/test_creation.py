"""Creating the tables of a schema-tagged metadata, and recording the revision of the databases."""

from __future__ import annotations

from dataclasses import replace

import pytest
import sqlalchemy as sa

from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    ResolvedCDMDatabase,
    Resolver,
    SchemaClaim,
    StackConfig,
    create_db,
    create_tables,
    physical_schema_of,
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


def _engine():
    return sa.create_engine(
        "sqlite://",
        execution_options={"schema_translate_map": {"primary": None, "vocab": None}},
    )


def test_create_tables_colocated(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    metadata = sa.MetaData()
    primary = sa.Table(
        "primary_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="primary"
    )
    vocab = sa.Table(
        "vocab_table", metadata, sa.Column("id", sa.Integer, primary_key=True), schema="vocab"
    )
    engine = _engine()

    with engine.begin() as connection:
        create_tables(connection, [primary, vocab], resolved=resolved)

    assert sa.inspect(engine).has_table("primary_table")
    assert sa.inspect(engine).has_table("vocab_table")
    engine.dispose()


def test_create_tables_split_drops_cross_database_fk_and_keeps_local_fk(tmp_path):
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
    engine = _engine()

    with engine.begin() as connection:
        create_tables(connection, [parent, child], resolved=resolved)

    foreign_keys = sa.inspect(engine).get_foreign_keys("child")
    assert [fk["referred_table"] for fk in foreign_keys] == ["parent"]
    engine.dispose()


def test_create_tables_crossing_subset_resolves_local_fk_to_existing_table(tmp_path):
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
    engine = _engine()

    with engine.begin() as connection:
        parent.create(connection)
        create_tables(connection, [child], resolved=resolved)

    assert sa.inspect(engine).has_table("crossing_child")
    assert [
        fk["referred_table"] for fk in sa.inspect(engine).get_foreign_keys("crossing_child")
    ] == ["local_parent"]
    engine.dispose()


def test_create_tables_rejects_multiple_database_transactions(tmp_path):
    resolved = _resolved(tmp_path, split=True)
    metadata = sa.MetaData()
    primary = sa.Table("primary_table", metadata, sa.Column("id", sa.Integer), schema="primary")
    vocab = sa.Table("vocab_table", metadata, sa.Column("id", sa.Integer), schema="vocab")
    engine = _engine()

    with (
        engine.begin() as connection,
        pytest.raises(ValueError, match="share one database transaction"),
    ):
        create_tables(connection, [primary, vocab], resolved=resolved)

    engine.dispose()


def test_create_tables_crossing_path_accepts_non_base_metadata(tmp_path):
    resolved = _resolved(tmp_path, split=True)
    metadata = sa.MetaData()
    external = sa.Table(
        "external_table",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("remote_id", sa.Integer, sa.ForeignKey("vocab.remote.id")),
        schema="primary",
    )
    engine = _engine()

    with engine.begin() as connection:
        create_tables(connection, [external], resolved=resolved)

    assert sa.inspect(engine).has_table("external_table")
    assert sa.inspect(engine).get_foreign_keys("external_table") == []
    engine.dispose()


def test_create_db_rejects_one_bind_for_split_database(tmp_path):
    resolved = _resolved(tmp_path, split=True)
    engine = _engine()

    with pytest.raises(ValueError, match="one bind cannot host both databases"):
        create_db(resolved, sa.MetaData(), bindable=engine)

    engine.dispose()


def test_create_db_requires_a_resolved_database():
    engine = _engine()
    with pytest.raises(TypeError, match="requires a ResolvedDatabase"):
        create_db(engine, sa.MetaData())
    engine.dispose()


def test_create_db_rejects_an_untagged_table(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    metadata = sa.MetaData()
    sa.Table("untagged", metadata, sa.Column("id", sa.Integer, primary_key=True))

    with pytest.raises(ValueError, match="no schema tag"):
        create_db(resolved, metadata)


@pytest.mark.duckdb
@pytest.mark.db_dialect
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
    return MigrationSpec(name, versions, f"{name}_version")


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
    assert current_revision(spec, engine) == "0001"
    engine.dispose()


def test_create_db_records_the_head_on_each_database_of_a_split(tmp_path):
    resolved = _resolved(tmp_path, split=True)
    spec = _spec(tmp_path)

    create_db(resolved, _metadata(), migrations=[spec])

    primary, vocab = resolved.create_engines()
    assert current_revision(spec, primary) == current_revision(spec, vocab) == "0001"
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
    stamp(spec, engine, "0001")

    create_db(resolved, _metadata(), migrations=[spec])

    assert current_revision(spec, engine) == "0001"
    engine.dispose()


def test_create_db_does_not_stamp_a_database_that_already_held_tables(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)
    create_db(resolved, _metadata())

    create_db(resolved, _metadata(), migrations=[spec])

    engine = _database(resolved)
    assert current_revision(spec, engine) is None
    engine.dispose()


def test_create_db_without_specs_records_nothing(tmp_path):
    resolved = _resolved(tmp_path, split=False)
    spec = _spec(tmp_path)

    create_db(resolved, _metadata())

    engine = _database(resolved)
    assert current_revision(spec, engine) is None
    engine.dispose()


@pytest.mark.duckdb
@pytest.mark.db_dialect
def test_create_db_claims_the_schema_a_spec_keeps_its_version_in(tmp_path):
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
    spec = replace(
        _spec(tmp_path),
        version_table_schema=lambda bind: physical_schema_of(bind, schema_tag="bookkeeping"),
    )
    claim = SchemaClaim(schema_tag="bookkeeping", physical_schema="bookkeeping")

    create_db(resolved, _metadata(), schema_claims=[claim], migrations=[spec])

    engine, _ = resolved.create_engines(schema_claims=[claim])
    assert current_revision(spec, engine) == "0001"
    engine.dispose()
