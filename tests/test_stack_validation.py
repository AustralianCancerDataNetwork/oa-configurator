"""Which connection and database entries may coexist, as decided by ``validate_stack``.

The allowed topologies are listed explicitly. Every other combination is rejected.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    Dialect,
    GenericDatabaseConfig,
    Resolver,
    StackConfig,
)
from oa_configurator.domains.vector_stores.schema import VectorStoreConfig

PLACEMENT_CLASH = "cannot share a schema"
SCHEMA_DIALECTS = ("postgresql", "duckdb")
ALL_DIALECTS = ("postgresql", "duckdb", "sqlite")


def connection(
    dialect: str, tmp_path: Path, name: str = "db", **overrides: Any
) -> ConnectionConfig:
    """A connection entry addressing database *name* on *dialect*."""
    if dialect == "postgresql":
        fields: dict[str, Any] = {
            "dialect": Dialect.POSTGRESQL + "+psycopg",
            "host": "db.example",
            "port": 5432,
            "database_name": name,
        }
    else:
        fields = {"dialect": dialect, "database_name": str(tmp_path / f"{name}.db")}
    return ConnectionConfig(**{**fields, **overrides})


def schemas(dialect: str, **named: str) -> dict[str, Any]:
    """The schema keyword arguments, or none on a dialect without schemas."""
    return named if dialect in SCHEMA_DIALECTS else {}


def build(connections: dict[str, ConnectionConfig], databases: dict[str, Any], **extra: Any):
    return StackConfig.for_session(connections=connections, databases=databases, **extra)


@pytest.fixture(params=ALL_DIALECTS)
def dialect(request) -> str:
    return request.param


@pytest.fixture(params=SCHEMA_DIALECTS)
def schema_dialect(request) -> str:
    return request.param


class TestAllowedTopologies:
    def test_one_cdm_entry_on_its_own_connection(self, dialect, tmp_path):
        build(
            {"c": connection(dialect, tmp_path)},
            {"cdm": CDMDatabaseConfig(connection="c", **schemas(dialect, cdm_schema="a"))},
        )

    def test_a_split_cdm_with_its_vocab_on_another_database(self, dialect, tmp_path):
        build(
            {
                "c": connection(dialect, tmp_path, "main"),
                "v": connection(dialect, tmp_path, "vocab"),
            },
            {"cdm": CDMDatabaseConfig(connection="c", vocab_connection="v")},
        )

    def test_one_cdm_entry_may_use_one_schema_for_every_role(self, schema_dialect, tmp_path):
        build(
            {"c": connection(schema_dialect, tmp_path)},
            {"cdm": CDMDatabaseConfig(connection="c", cdm_schema="a", vocab_schema="a")},
        )

    def test_several_cdm_entries_on_one_connection_with_different_schemas(
        self, schema_dialect, tmp_path
    ):
        build(
            {"c": connection(schema_dialect, tmp_path)},
            {
                "a": CDMDatabaseConfig(connection="c", cdm_schema="a"),
                "b": CDMDatabaseConfig(connection="c", cdm_schema="b"),
            },
        )

    def test_several_cdm_entries_sharing_one_vocab_connection_with_different_schemas(
        self, schema_dialect, tmp_path
    ):
        build(
            {
                "a": connection(schema_dialect, tmp_path, "a"),
                "b": connection(schema_dialect, tmp_path, "b"),
                "v": connection(schema_dialect, tmp_path, "vocab"),
            },
            {
                "cdm_a": CDMDatabaseConfig(
                    connection="a", vocab_connection="v", cdm_schema="a", vocab_schema="vocab1"
                ),
                "cdm_b": CDMDatabaseConfig(
                    connection="b", vocab_connection="v", cdm_schema="b", vocab_schema="vocab2"
                ),
            },
        )

    def test_several_cdm_entries_sharing_one_vocab_schema(self, schema_dialect, tmp_path):
        build(
            {
                "a": connection(schema_dialect, tmp_path, "a"),
                "b": connection(schema_dialect, tmp_path, "b"),
                "v": connection(schema_dialect, tmp_path, "vocab"),
            },
            {
                "cdm_a": CDMDatabaseConfig(
                    connection="a", vocab_connection="v", cdm_schema="a", vocab_schema="vocab"
                ),
                "cdm_b": CDMDatabaseConfig(
                    connection="b", vocab_connection="v", cdm_schema="b", vocab_schema="vocab"
                ),
            },
        )

    def test_several_cdm_entries_sharing_the_default_schema_of_a_vocab_connection(
        self, schema_dialect, tmp_path
    ):
        build(
            {
                "a": connection(schema_dialect, tmp_path, "a"),
                "b": connection(schema_dialect, tmp_path, "b"),
                "v": connection(schema_dialect, tmp_path, "vocab"),
            },
            {
                "cdm_a": CDMDatabaseConfig(connection="a", vocab_connection="v"),
                "cdm_b": CDMDatabaseConfig(connection="b", vocab_connection="v"),
            },
        )

    def test_schema_names_that_differ_in_case_on_postgres(self, tmp_path):
        build(
            {"c": connection("postgresql", tmp_path)},
            {
                "x": GenericDatabaseConfig(connection="c", schema_name="CDM"),
                "y": GenericDatabaseConfig(connection="c", schema_name="cdm"),
            },
        )

    def test_a_vocab_connection_that_is_another_entrys_connection_needs_no_warning(
        self, schema_dialect, tmp_path, caplog
    ):
        build(
            {
                "a": connection(schema_dialect, tmp_path, "a"),
                "b": connection(schema_dialect, tmp_path, "b"),
            },
            {
                "cdm_a": CDMDatabaseConfig(
                    connection="a", vocab_connection="b", cdm_schema="a", vocab_schema="va"
                ),
                "cdm_b": CDMDatabaseConfig(connection="b", cdm_schema="b"),
            },
        )
        assert caplog.records == []

    def test_a_cdm_entry_and_a_generic_entry_on_one_connection_with_different_schemas(
        self, schema_dialect, tmp_path
    ):
        build(
            {"c": connection(schema_dialect, tmp_path)},
            {
                "cdm": CDMDatabaseConfig(connection="c", cdm_schema="a"),
                "other": GenericDatabaseConfig(connection="c", schema_name="b"),
            },
        )

    def test_two_vector_stores_on_one_connection_with_different_schemas(
        self, schema_dialect, tmp_path
    ):
        build(
            {"c": connection(schema_dialect, tmp_path)},
            {
                "db_a": GenericDatabaseConfig(connection="c", schema_name="emb_a"),
                "db_b": GenericDatabaseConfig(connection="c", schema_name="emb_b"),
            },
            vector_stores={
                "vs_a": VectorStoreConfig(backend_type="pgvector", database="db_a"),
                "vs_b": VectorStoreConfig(backend_type="pgvector", database="db_b"),
            },
        )

    def test_two_connection_entries_for_one_database_under_different_users(self, tmp_path):
        build(
            {
                "app": connection("postgresql", tmp_path, user="app"),
                "admin": connection("postgresql", tmp_path, user="admin"),
            },
            {},
        )

    def test_two_entries_on_ephemeral_databases_never_share_a_schema(self):
        memory = {"dialect": Dialect.SQLITE, "database_name": ":memory:"}
        build(
            {"a": ConnectionConfig(**memory), "b": ConnectionConfig(**memory)},
            {
                "x": GenericDatabaseConfig(connection="a"),
                "y": GenericDatabaseConfig(connection="b"),
            },
        )


class TestRejectedTopologies:
    def test_two_entries_naming_one_schema(self, schema_dialect, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {"c": connection(schema_dialect, tmp_path)},
                {
                    "cdm": CDMDatabaseConfig(connection="c", cdm_schema="shared"),
                    "other": GenericDatabaseConfig(connection="c", schema_name="shared"),
                },
            )

    def test_the_error_names_both_entries_and_the_way_out(self, tmp_path):
        with pytest.raises(ValueError) as error:
            build(
                {"c": connection("postgresql", tmp_path)},
                {
                    "cdm": CDMDatabaseConfig(connection="c", cdm_schema="shared"),
                    "other": GenericDatabaseConfig(connection="c", schema_name="shared"),
                },
            )
        message = str(error.value)
        assert "databases.cdm" in message and "databases.other" in message
        assert "its own schema or its own database" in message

    def test_two_entries_leaving_the_schema_unset(self, dialect, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {"c": connection(dialect, tmp_path)},
                {
                    "cdm": CDMDatabaseConfig(connection="c"),
                    "other": GenericDatabaseConfig(connection="c"),
                },
            )

    def test_an_unset_schema_equals_the_dialects_default_schema(self, schema_dialect, tmp_path):
        default = {"postgresql": "public", "duckdb": "main"}[schema_dialect]
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {"c": connection(schema_dialect, tmp_path)},
                {
                    "cdm": CDMDatabaseConfig(connection="c"),
                    "other": GenericDatabaseConfig(connection="c", schema_name=default),
                },
            )

    def test_two_cdm_entries_on_a_dialect_without_schemas(self, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {"c": connection("sqlite", tmp_path)},
                {
                    "a": CDMDatabaseConfig(connection="c"),
                    "b": CDMDatabaseConfig(connection="c"),
                },
            )

    def test_one_schema_reached_through_two_connection_names(self, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {
                    "first": connection("postgresql", tmp_path, user="one"),
                    "second": connection("postgresql", tmp_path, user="two"),
                },
                {
                    "x": GenericDatabaseConfig(connection="first", schema_name="shared"),
                    "y": GenericDatabaseConfig(connection="second", schema_name="shared"),
                },
            )

    def test_a_primary_schema_equal_to_another_entrys_vocab_schema(self, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {
                    "p1": connection("postgresql", tmp_path, "d1"),
                    "v": connection("postgresql", tmp_path, "vocab", user="a"),
                    "p2": connection("postgresql", tmp_path, "vocab", user="b"),
                },
                {
                    "a": CDMDatabaseConfig(
                        connection="p1", vocab_connection="v", cdm_schema="a", vocab_schema="shared"
                    ),
                    "b": CDMDatabaseConfig(connection="p2", cdm_schema="shared"),
                },
            )

    def test_a_vocab_schema_shared_with_another_entrys_results_schema(self, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {
                    "p1": connection("postgresql", tmp_path, "d1"),
                    "v": connection("postgresql", tmp_path, "vocab"),
                },
                {
                    "a": CDMDatabaseConfig(
                        connection="p1", vocab_connection="v", cdm_schema="a", vocab_schema="shared"
                    ),
                    "b": CDMDatabaseConfig(connection="v", cdm_schema="b", results_schema="shared"),
                },
            )

    @pytest.mark.parametrize(
        ("first", "second"), [("CDM", "cdm"), ("MAIN", None)], ids=["cased", "default"]
    )
    def test_schema_names_that_duckdb_folds_to_one_schema(self, tmp_path, first, second):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {"c": connection("duckdb", tmp_path)},
                {
                    "x": GenericDatabaseConfig(connection="c", schema_name=first),
                    "y": GenericDatabaseConfig(connection="c", schema_name=second),
                },
            )

    def test_two_vector_stores_backed_by_one_database_entry(self, tmp_path):
        with pytest.raises(ValueError, match="same database entry"):
            build(
                {"c": connection("postgresql", tmp_path)},
                {"db": GenericDatabaseConfig(connection="c", schema_name="emb")},
                vector_stores={
                    "vs_a": VectorStoreConfig(backend_type="pgvector", database="db"),
                    "vs_b": VectorStoreConfig(backend_type="pgvector", database="db"),
                },
            )

    def test_two_connection_entries_with_the_same_database_and_user(self, tmp_path):
        with pytest.raises(ValueError, match="describes the same connection"):
            build(
                {
                    "a": connection("postgresql", tmp_path, user="app"),
                    "b": connection("postgresql", tmp_path, user="app"),
                },
                {},
            )

    def test_a_test_only_connection_on_a_production_database(self, tmp_path):
        with pytest.raises(ValueError, match="is test_only but describes the same physical"):
            build(
                {
                    "prod": connection("postgresql", tmp_path, user="app"),
                    "twin": connection("postgresql", tmp_path, user="other", test_only=True),
                },
                {},
            )

    def test_one_file_reached_through_two_spellings(self, tmp_path):
        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            build(
                {
                    "plain": connection("sqlite", tmp_path, "store"),
                    "stepped": ConnectionConfig(
                        dialect=Dialect.SQLITE,
                        database_name=str(tmp_path / "sub" / ".." / "store.db"),
                    ),
                },
                {
                    "x": GenericDatabaseConfig(connection="plain"),
                    "y": GenericDatabaseConfig(connection="stepped"),
                },
            )

    def test_a_schema_on_a_dialect_without_schemas(self, tmp_path):
        with pytest.raises(ValueError, match="has no schema concept"):
            build(
                {"c": connection("sqlite", tmp_path)},
                {"cdm": CDMDatabaseConfig(connection="c", cdm_schema="a")},
            )


class TestEveryViolationIsListed:
    def test_independent_violations_are_reported_together(self, tmp_path):
        with pytest.raises(ValueError) as error:
            build(
                {"c": connection("postgresql", tmp_path)},
                {
                    "cdm": CDMDatabaseConfig(connection="c", cdm_schema="shared"),
                    "other": GenericDatabaseConfig(connection="c", schema_name="shared"),
                    "padded": GenericDatabaseConfig(connection="c", schema_name=" x "),
                },
                vector_stores={
                    "vs_a": VectorStoreConfig(backend_type="pgvector", database="other"),
                    "vs_b": VectorStoreConfig(backend_type="pgvector", database="other"),
                },
            )
        lines = str(error.value).splitlines()
        assert any("cannot share a schema" in line for line in lines)
        assert any("leading/trailing whitespace" in line for line in lines)
        assert any("same database entry" in line for line in lines)

    def test_a_dangling_reference_is_reported_alone(self, tmp_path):
        with pytest.raises(ValueError) as error:
            build(
                {"c": connection("postgresql", tmp_path)},
                {
                    "cdm": CDMDatabaseConfig(connection="missing", cdm_schema="shared"),
                    "other": GenericDatabaseConfig(connection="c", schema_name="shared"),
                },
            )
        message = str(error.value)
        assert "unknown connection 'missing'" in message
        assert "cannot share a schema" not in message


class TestAllowedThroughOverrides:
    def test_an_override_is_validated_like_the_config_it_extends(self, tmp_path):
        base = build(
            {"c": connection("postgresql", tmp_path)},
            {"cdm": CDMDatabaseConfig(connection="c", cdm_schema="a")},
        )
        resolver = Resolver(base)

        with pytest.raises(ValueError, match=PLACEMENT_CLASH):
            resolver.with_overrides(
                databases={"other": GenericDatabaseConfig(connection="c", schema_name="a")}
            )
        assert resolver.with_overrides(
            databases={"other": GenericDatabaseConfig(connection="c", schema_name="b")}
        )
