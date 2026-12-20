"""Which roles of a CDM entry share one engine: the same database under the same user."""

from __future__ import annotations

import logging
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError

from oa_configurator import (
    CDMDatabaseConfig,
    ConnectionConfig,
    Dialect,
    ResolvedCDMDatabase,
    Resolver,
    Role,
    SchemaClaim,
    SchemaRegistryAccessError,
    StackConfig,
    role_of,
)
from oa_configurator.domains.resources import schema as schema_module
from oa_configurator.domains.resources.schema import ResolvedConnection


# test_only connections may repeat one database under several names.
def _pg(database: str = "omop", user: str = "app", **overrides: Any) -> ConnectionConfig:
    return ConnectionConfig(
        dialect=Dialect.POSTGRESQL + "+psycopg",
        host="db.example",
        port=5432,
        database_name=database,
        user=user,
        test_only=True,
        **overrides,
    )


def _resolved(primary: ConnectionConfig, vocab: ConnectionConfig | None) -> ResolvedCDMDatabase:
    connections = {"primary": primary}
    entry: dict[str, Any] = {"connection": "primary", "cdm_schema": "cdm", "vocab_schema": "vocab"}
    if vocab is not None:
        connections["vocab"] = vocab
        entry["vocab_connection"] = "vocab"
    stack = StackConfig.for_session(
        connections=connections, databases={"cdm": CDMDatabaseConfig(**entry)}
    )
    resolved = Resolver(stack).resolve_database("cdm")
    assert isinstance(resolved, ResolvedCDMDatabase)
    return resolved


def _connection(config: ConnectionConfig, name: str = "c") -> ResolvedConnection:
    return config.resolve(name)


class TestUsesSameEngine:
    def test_the_same_database_and_user(self):
        assert _connection(_pg()).uses_same_engine_as(_connection(_pg(), "d"))

    def test_the_same_database_under_another_user(self):
        assert not _connection(_pg(user="a")).uses_same_engine_as(_connection(_pg(user="b"), "d"))

    def test_another_database(self):
        assert not _connection(_pg("one")).uses_same_engine_as(_connection(_pg("two"), "d"))

    def test_the_users_do_not_change_which_database_is_addressed(self):
        first, second = _connection(_pg(user="a")), _connection(_pg(user="b"), "d")
        assert first.addresses_same_database_as(second)

    def test_an_ephemeral_connection_never_shares(self):
        memory = ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
        assert not _connection(memory).uses_same_engine_as(_connection(memory, "d"))


class TestTransactionSharing:
    def test_roles_on_one_database_and_user_share_a_transaction(self):
        resolved = _resolved(_pg(), _pg())
        assert resolved.tags_share_a_transaction(Role.PRIMARY, Role.VOCAB)

    def test_roles_on_one_database_under_two_users_do_not(self):
        resolved = _resolved(_pg(user="a"), _pg(user="b"))
        assert not resolved.tags_share_a_transaction(Role.PRIMARY, Role.VOCAB)

    def test_roles_on_two_databases_do_not(self):
        resolved = _resolved(_pg("one"), _pg("two"))
        assert not resolved.tags_share_a_transaction(Role.PRIMARY, Role.VOCAB)

    def test_a_foreign_key_does_not_span_two_engines_of_one_database(self):
        resolved = _resolved(_pg(user="a"), _pg(user="b"))
        assert not resolved.foreign_key_can_span(Role.PRIMARY, Role.VOCAB)


class TestCreateEngines:
    @staticmethod
    def _record_builds(monkeypatch, resolved: ResolvedCDMDatabase) -> list[Role]:
        built: list[Role] = []

        def build(self, role: Role, **options: Any) -> object:
            built.append(role)
            return object()

        monkeypatch.setattr(type(resolved), "_build_engine", build)
        return built

    def test_one_engine_for_both_roles_when_database_and_user_match(self, monkeypatch):
        resolved = _resolved(_pg(), _pg())
        built = self._record_builds(monkeypatch, resolved)

        primary, vocab = resolved.create_engines()

        assert primary is vocab
        assert built == [Role.PRIMARY]

    def test_two_engines_when_the_users_differ(self, monkeypatch):
        resolved = _resolved(_pg(user="a"), _pg(user="b"))
        built = self._record_builds(monkeypatch, resolved)

        primary, vocab = resolved.create_engines()

        assert primary is not vocab
        assert built == [Role.PRIMARY, Role.VOCAB]

    def test_the_differing_users_are_reported_once_at_info_level(self, monkeypatch, caplog):
        resolved = _resolved(_pg(user="a"), _pg(user="b"))
        self._record_builds(monkeypatch, resolved)

        with caplog.at_level(logging.INFO, logger="oa_configurator"):
            resolved.create_engines()

        messages = [record.getMessage() for record in caplog.records]
        assert len(messages) == 1
        assert "different users" in messages[0] and "same user" in messages[0]
        assert caplog.records[0].levelno == logging.INFO

    def test_nothing_is_reported_when_one_engine_serves_both(self, monkeypatch, caplog):
        resolved = _resolved(_pg(), None)
        self._record_builds(monkeypatch, resolved)

        with caplog.at_level(logging.INFO, logger="oa_configurator"):
            resolved.create_engines()

        assert caplog.records == []

    def test_the_default_schema_of_each_user_is_probed_separately(self):
        """A user's own default schema can differ from another user's on one database."""
        resolved = _resolved(_pg(user="a"), _pg(user="b"))
        assert (
            resolved.connection_for_schema_tag(Role.PRIMARY).physical_identity()
            != resolved.connection_for_schema_tag(Role.VOCAB).physical_identity()
        )


class TestRegistryAccess:
    @pytest.mark.duckdb
    def test_a_login_that_cannot_write_the_registry_is_told_so(self, monkeypatch, duckdb_db):
        class Denied(Exception):
            sqlstate = "42501"

        def deny(*args: Any, **kwargs: Any) -> None:
            raise ProgrammingError("INSERT", {}, Denied("permission denied for schema reg"))

        monkeypatch.setattr(schema_module, "_register_schema_claim", deny)

        with pytest.raises(SchemaRegistryAccessError) as caught:
            schema_module._process_schema_claims(
                duckdb_db.committing_engine,
                [SchemaClaim(schema_tag="cdm", physical_schema="cdm_schema")],
                database_config_name="my_cdm",
            )

        message = str(caught.value)
        assert "'my_cdm'" in message and "cdm_schema" in message
        assert "permission denied for schema reg" in message
        assert "write access to the schema registry" in message

    @pytest.mark.duckdb
    def test_any_other_database_error_is_left_alone(self, monkeypatch, duckdb_db):
        def fail(*args: Any, **kwargs: Any) -> None:
            raise ProgrammingError("INSERT", {}, Exception("syntax"))

        monkeypatch.setattr(schema_module, "_register_schema_claim", fail)

        with pytest.raises(ProgrammingError):
            schema_module._process_schema_claims(
                duckdb_db.committing_engine,
                [SchemaClaim(schema_tag="cdm", physical_schema="cdm_schema")],
                database_config_name="my_cdm",
            )


class TestRoleOf:
    def test_each_engine_reports_the_role_it_was_built_for(self, tmp_path):
        stack = StackConfig.for_session(
            connections={
                name: ConnectionConfig(dialect=Dialect.SQLITE, database_name=str(tmp_path / name))
                for name in ("primary", "vocab")
            },
            databases={"cdm": CDMDatabaseConfig(connection="primary", vocab_connection="vocab")},
        )
        resolved = Resolver(stack).resolve_database("cdm")
        assert isinstance(resolved, ResolvedCDMDatabase)

        primary, vocab = resolved.create_engines(register_claims=False)

        assert (role_of(primary), role_of(vocab)) == (Role.PRIMARY, Role.VOCAB)
        primary.dispose()
        vocab.dispose()

    def test_a_bind_not_built_by_create_engine_has_no_role(self):
        assert role_of(sa.create_engine("sqlite://")) is None  # noqa: TID251 - a bare engine is the point
