"""Tests for resolver.py: Resolver, ResolvedConnection, ResolvedDatabase, ResolvedProvider, ResolvedModel."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import IntegrityError

from oa_configurator import (
    CDMDatabaseConfig,
    ConfigIssuesError,
    ConnectionConfig,
    Dialect,
    GenericDatabaseConfig,
    IssueCode,
    ModelConfig,
    ProviderConfig,
    ResolvedCDMDatabase,
    ResolvedConnection,
    ResolvedDatabase,
    ResolvedModel,
    ResolvedProvider,
    ResolvedVectorStore,
    Resolver,
    Role,
    SchemaClaim,
    StackConfig,
    VectorStoreConfig,
)
from oa_configurator.domains.resources.sql import enable_sqlite_foreign_keys
from oa_configurator.resolver import _check_test_collision


class TestResolveConnection:
    def test_sqlite_url(self, minimal_stack):
        r = Resolver(minimal_stack)
        target = r.resolve_connection("db")
        assert isinstance(target, ResolvedConnection)
        assert make_url(target.url) == make_url("sqlite:///:memory:")
        assert make_url(target.safe_url) == make_url("sqlite:///:memory:")

    def test_pg_url_contains_password(self, pg_stack):
        r = Resolver(pg_stack)
        target = r.resolve_connection("cdm")
        assert "secret" in target.url
        assert "secret" not in target.safe_url
        assert "***" in target.safe_url

    def test_unknown_connection_raises(self, minimal_stack):
        r = Resolver(minimal_stack)
        with pytest.raises(KeyError, match="Unknown connection"):
            r.resolve_connection("does_not_exist")

    def test_dialect_name_needs_no_engine(self, minimal_stack, pg_stack):
        assert Resolver(minimal_stack).resolve_connection("db").dialect_name == Dialect.SQLITE
        assert Resolver(pg_stack).resolve_connection("cdm").dialect_name == Dialect.POSTGRESQL

    @pytest.mark.sqlite
    def test_sqlite_path_with_reserved_characters_connects_to_the_right_file(self, tmp_path):
        """`?`/`#` in a sqlite path are query/fragment syntax once rendered
        to a URL string and re-parsed -- create_engine() must not round-trip
        through the string form, or it silently connects to a truncated path."""
        db_path = tmp_path / "emb?x=1#frag.db"
        cfg = StackConfig.for_session(
            connections={"db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=str(db_path))}
        )
        target = Resolver(cfg).resolve_connection("db")
        engine = target.create_engine()
        try:
            with engine.connect():
                pass
        finally:
            engine.dispose()
        assert db_path.exists()

    def test_sqlite_url_string_still_reflects_reserved_characters(self, tmp_path):
        """.url/.safe_url stay plain strings for logging/.env export."""
        db_path = tmp_path / "emb?x=1#frag.db"
        cfg = StackConfig.for_session(
            connections={"db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=str(db_path))}
        )
        target = Resolver(cfg).resolve_connection("db")
        expected = URL.create("sqlite", database=str(db_path))
        assert make_url(target._engine_url) == expected
        assert isinstance(target.url, str)
        assert isinstance(target.safe_url, str)


class TestSQLiteForeignKeys:
    """A SQLite engine enforces foreign keys on every connection, as the other dialects do."""

    @staticmethod
    def _engine(tmp_path, dialect=Dialect.SQLITE, filename="fk.db"):
        cfg = StackConfig.for_session(
            connections={
                "db": ConnectionConfig(dialect=dialect, database_name=str(tmp_path / filename))
            }
        )
        return Resolver(cfg).resolve_connection("db").create_engine()

    @pytest.mark.sqlite
    def test_every_pooled_connection_has_enforcement_on(self, tmp_path):
        engine = self._engine(tmp_path)
        try:
            with engine.connect() as first, engine.connect() as second:
                assert first.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
                assert second.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        finally:
            engine.dispose()

    @pytest.mark.sqlite
    def test_child_inserted_before_its_parent_is_refused(self, tmp_path):
        engine = self._engine(tmp_path)
        metadata = sa.MetaData()
        parent = sa.Table("parent", metadata, sa.Column("id", sa.Integer, primary_key=True))
        child = sa.Table(
            "child",
            metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("parent_id", sa.ForeignKey("parent.id")),
        )
        metadata.create_all(engine)
        try:
            with engine.begin() as connection, pytest.raises(IntegrityError):
                connection.execute(child.insert().values(id=1, parent_id=7))
            with engine.begin() as connection:
                connection.execute(parent.insert().values(id=7))
                connection.execute(child.insert().values(id=1, parent_id=7))
        finally:
            engine.dispose()

    @pytest.mark.sqlite
    def test_listener_attached_afterwards_can_turn_enforcement_off(self, tmp_path):
        engine = self._engine(tmp_path)

        @event.listens_for(engine, "connect")
        def _relax(dbapi_connection, _connection_record):
            dbapi_connection.execute("PRAGMA foreign_keys = OFF")

        try:
            with engine.connect() as connection:
                assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 0
        finally:
            engine.dispose()

    @pytest.mark.sqlite
    def test_isolated_test_database_has_enforcement_on(self, sqlite_db):
        with sqlite_db.committing_engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1

    @pytest.mark.duckdb
    def test_other_dialects_get_no_sqlite_listener(self, tmp_path):
        engine = self._engine(tmp_path, dialect=Dialect.DUCKDB, filename="fk.duckdb")
        try:
            assert not event.contains(engine, "connect", enable_sqlite_foreign_keys)
        finally:
            engine.dispose()


class TestResolveDatabase:
    def test_ephemeral_connection_urls_never_compare_as_the_same_database(self):
        stack = StackConfig.for_session(
            connections={
                "primary": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
                "vocab": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
            },
            databases={"cdm": CDMDatabaseConfig(connection="primary", vocab_connection="vocab")},
        )
        resolved = Resolver(stack).resolve_database("cdm")
        assert isinstance(resolved, ResolvedCDMDatabase)
        assert not resolved.connection.addresses_same_database_as(resolved.vocab_connection)
        assert not resolved.tags_share_a_transaction(Role.PRIMARY, Role.VOCAB)

    @pytest.mark.parametrize("schema_tag", [role.value for role in Role])
    def test_generic_database_rejects_cdm_role_schema_claims(self, schema_tag):
        stack = StackConfig.for_session(
            connections={"c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")},
            databases={"generic": GenericDatabaseConfig(connection="c")},
        )
        resolved = Resolver(stack).resolve_database("generic")
        with pytest.raises(ValueError, match="CDM role tag.*generic database"):
            resolved.create_engine(
                schema_claims=[SchemaClaim(schema_tag=schema_tag, physical_schema=schema_tag)]
            )

    def test_schema_probe_uses_create_engines_creator_without_a_server(self):
        class ProbeAttempt(Exception):
            pass

        calls = []

        def recording_creator():
            calls.append("creator")
            raise ProbeAttempt

        stack = StackConfig.for_session(
            connections={
                "c": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="127.0.0.1",
                    port=55437,
                    database_name="unused",
                )
            },
            databases={"cdm": CDMDatabaseConfig(connection="c")},
        )
        resolved = Resolver(stack).resolve_database("cdm")
        assert isinstance(resolved, ResolvedCDMDatabase)
        with pytest.raises(ProbeAttempt):
            resolved.create_engines(creator=recording_creator)
        assert calls == ["creator"]

    def test_schema_probe_forwards_connect_args_without_a_server(self, monkeypatch):
        import psycopg

        class ProbeAttempt(Exception):
            pass

        calls = []

        def recording_connect(*args, **kwargs):
            calls.append(kwargs)
            raise ProbeAttempt

        monkeypatch.setattr(psycopg, "connect", recording_connect)
        stack = StackConfig.for_session(
            connections={
                "c": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="127.0.0.1",
                    port=55437,
                    database_name="unused",
                )
            },
            databases={"cdm": CDMDatabaseConfig(connection="c")},
        )
        resolved = Resolver(stack).resolve_database("cdm")
        assert isinstance(resolved, ResolvedCDMDatabase)
        with pytest.raises(ProbeAttempt):
            resolved.create_engines(connect_args={"application_name": "probe-test"})
        assert calls[0]["application_name"] == "probe-test"

    def test_connection_resolved(self, minimal_stack):
        r = Resolver(minimal_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert isinstance(res, ResolvedDatabase)
        assert res.connection.name == "db"
        assert res.schema_name is None

    def test_generic_database_has_no_vocab_role(self):
        cfg = StackConfig.for_session(
            connections={
                "c": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg", host="localhost", database_name="c"
                )
            },
            databases={"default": GenericDatabaseConfig(connection="c", schema_name="public")},
        )
        r = Resolver(cfg)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedDatabase)
        assert not isinstance(res, ResolvedCDMDatabase)
        assert res.schema_name == "public"

    def test_vocab_fallback_to_primary(self, minimal_stack):
        r = Resolver(minimal_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert res.vocab_connection.name == res.connection.name

    def test_vocab_connection_separate(self):
        cfg = StackConfig.for_session(
            connections={
                "cdm": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
                "vocab": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
            },
            databases={
                "default": CDMDatabaseConfig(connection="cdm", vocab_connection="vocab"),
            },
        )
        r = Resolver(cfg)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert res.vocab_connection.name == "vocab"

    def test_vocab_schema_falls_back_to_cdm_schema(self, pg_stack_defaults):
        r = Resolver(pg_stack_defaults)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert res.vocab_schema == "omop"

    def test_vocab_schema_and_results_schema_fold_to_none_on_sqlite(self, minimal_stack):
        """SQLite has no schema concept: even the fallback-to-CDM-schema
        value resolves to None here, not the literal "omop" string that
        would only be valid on a dialect with real schema support."""
        r = Resolver(minimal_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert res.vocab_schema is None
        assert res.results_schema is None

    def test_explicit_vocab_schema(self, pg_stack):
        r = Resolver(pg_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert res.vocab_schema == "omop_vocab"
        assert res.results_schema == "results"

    def test_unknown_database_raises(self, minimal_stack):
        r = Resolver(minimal_stack)
        with pytest.raises(KeyError, match="Unknown database"):
            r.resolve_database("does_not_exist")


class TestResolveProvider:
    def test_resolved(self):
        cfg = StackConfig.for_session(
            providers={
                "p": ProviderConfig(provider="llamacpp", base_url="http://localhost:8080/v1")
            },
        )
        r = Resolver(cfg)
        provider = r.resolve_provider("p")
        assert isinstance(provider, ResolvedProvider)
        assert provider.provider == "llamacpp"
        assert provider.base_url == "http://localhost:8080/v1"

    def test_unknown_provider_raises(self):
        cfg = StackConfig.for_session()
        r = Resolver(cfg)
        with pytest.raises(KeyError, match="Unknown provider"):
            r.resolve_provider("does_not_exist")


class TestResolveModel:
    def test_resolved(self):
        cfg = StackConfig.for_session(
            providers={
                "p": ProviderConfig(provider="llamacpp", base_url="http://localhost:8080/v1")
            },
            models={
                "m": ModelConfig(
                    provider="p", model="local-chat", configuration={"max_tokens": 8000}
                )
            },
        )
        r = Resolver(cfg)
        model = r.resolve_model("m")
        assert isinstance(model, ResolvedModel)
        assert model.provider.provider == "llamacpp"
        assert model.model == "local-chat"
        assert model.configuration == {"max_tokens": 8000}

    def test_resolved_embedding_fields(self):
        cfg = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="ollama")},
            models={
                "m": ModelConfig(
                    provider="p",
                    model="nomic-embed-text",
                    embedding_dim=768,
                    embeddings=True,
                    document_prefix="search_document: ",
                    query_prefix="search_query: ",
                )
            },
        )
        r = Resolver(cfg)
        model = r.resolve_model("m")
        assert model.embedding_dim == 768
        assert model.document_prefix == "search_document: "
        assert model.query_prefix == "search_query: "

    def test_resolved_embedding_fields_default_to_none(self):
        cfg = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="ollama")},
            models={"m": ModelConfig(provider="p", model="local-chat")},
        )
        r = Resolver(cfg)
        model = r.resolve_model("m")
        assert model.embedding_dim is None
        assert model.document_prefix is None
        assert model.query_prefix is None

    def test_capability_fields_default_to_false(self):
        """Opt-in, not opt-out: neither any-llm nor omop-llm can introspect
        a model's real capabilities, so an unconfigured model is assumed
        to support nothing rather than everything -- a wrong "no" fails
        loudly at the call site, a wrong "yes" fails silently in production."""
        cfg = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="p")},
            models={"m": ModelConfig(provider="p", model="local-chat")},
        )
        r = Resolver(cfg)
        model = r.resolve_model("m")
        assert model.embeddings is False
        assert model.tool_use is False
        assert model.structured_output is False
        assert model.extended_thinking is False

    def test_capability_fields_can_be_declared(self):
        cfg = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="anthropic")},
            models={
                "m": ModelConfig(
                    provider="p",
                    model="claude-test",
                    embeddings=False,
                    tool_use=True,
                    structured_output=True,
                    extended_thinking=True,
                )
            },
        )
        r = Resolver(cfg)
        model = r.resolve_model("m")
        assert model.tool_use is True
        assert model.embeddings is False

    def test_unknown_model_raises(self):
        cfg = StackConfig.for_session()
        r = Resolver(cfg)
        with pytest.raises(KeyError, match="Unknown model"):
            r.resolve_model("does_not_exist")

    def test_resolved_model_exposes_plain_primitives_for_a_consumer_to_use(self):
        """ResolvedModel is pure data, oa-configurator never imports a consumer package.

        A consumer (e.g. omop-llm) builds whatever it needs from these plain
        fields on its own side, the same way omop_alchemy.config.create_cdm_engine()
        takes a plain ResolvedDatabase and does the omop-alchemy-specific part itself.
        """
        cfg = StackConfig.for_session(
            providers={
                "p": ProviderConfig(provider="llamacpp", base_url="http://localhost:8080/v1")
            },
            models={"m": ModelConfig(provider="p", model="local-chat")},
        )
        r = Resolver(cfg)
        model = r.resolve_model("m")
        assert model.provider.provider == "llamacpp"
        assert model.provider.base_url == "http://localhost:8080/v1"
        assert model.model == "local-chat"


class TestResolveVectorStore:
    def test_database_backed(self):
        cfg = StackConfig.for_session(
            connections={
                "db": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg", host="localhost", database_name="db"
                )
            },
            databases={"default": GenericDatabaseConfig(connection="db", schema_name="public")},
            vector_stores={"vs": VectorStoreConfig(backend_type="pgvector", database="default")},
        )
        r = Resolver(cfg)
        vs = r.resolve_vector_store("vs")
        assert isinstance(vs, ResolvedVectorStore)
        assert vs.backend_type == "pgvector"
        assert vs.database.name == "default"

    def test_file_backed(self):
        """A sqlite-backed store is a GenericDatabaseConfig whose connection has
        dialect='sqlite'. No separate sqlite_path field, same shape as pgvector."""
        cfg = StackConfig.for_session(
            connections={
                "f": ConnectionConfig(dialect=Dialect.SQLITE, database_name="/data/emb.db")
            },
            databases={"emb": GenericDatabaseConfig(connection="f")},
            vector_stores={"vs": VectorStoreConfig(backend_type="sqlitevec", database="emb")},
        )
        r = Resolver(cfg)
        vs = r.resolve_vector_store("vs")
        assert vs.backend_type == "sqlitevec"
        assert make_url(vs.database.connection.url) == make_url("sqlite:////data/emb.db")

    def test_database_required(self):
        with pytest.raises(ValidationError, match="database"):
            VectorStoreConfig.model_validate({"backend_type": "sqlitevec"})

    def test_configuration_passthrough(self):
        cfg = StackConfig.for_session(
            connections={"f": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")},
            databases={"emb": GenericDatabaseConfig(connection="f")},
            vector_stores={
                "vs": VectorStoreConfig(
                    backend_type="sqlitevec",
                    database="emb",
                    configuration={"index_nlist": 128},
                ),
            },
        )
        r = Resolver(cfg)
        vs = r.resolve_vector_store("vs")
        assert vs.configuration == {"index_nlist": 128}

    def test_faiss_cache_dir_passthrough(self):
        cfg = StackConfig.for_session(
            connections={"f": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")},
            databases={"emb": GenericDatabaseConfig(connection="f")},
            vector_stores={
                "vs": VectorStoreConfig(
                    backend_type="sqlitevec",
                    database="emb",
                    faiss_cache_dir="/data/faiss",
                ),
            },
        )
        r = Resolver(cfg)
        vs = r.resolve_vector_store("vs")
        assert vs.faiss_cache_dir == "/data/faiss"

    def test_faiss_cache_dir_defaults_to_none(self):
        cfg = StackConfig.for_session(
            connections={"f": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")},
            databases={"emb": GenericDatabaseConfig(connection="f")},
            vector_stores={"vs": VectorStoreConfig(backend_type="sqlitevec", database="emb")},
        )
        r = Resolver(cfg)
        vs = r.resolve_vector_store("vs")
        assert vs.faiss_cache_dir is None

    def test_unknown_vector_store_raises(self):
        cfg = StackConfig.for_session()
        r = Resolver(cfg)
        with pytest.raises(KeyError, match="Unknown vector store"):
            r.resolve_vector_store("does_not_exist")

    def test_dangling_database_reference_rejected_at_construction(self):
        """oa-configurator never imports the owning package's BackendType enum
        (backend_type is a plain string), but a RefTo(GenericDatabaseConfig)
        target still has to actually exist, same as any other domain."""
        with pytest.raises(ValueError, match="unknown database"):
            StackConfig.for_session(
                vector_stores={
                    "vs": VectorStoreConfig(backend_type="pgvector", database="does_not_exist")
                },
            )

    def test_cdm_database_reference_rejected(self):
        """A vector store's database must be generic-kind. CDM-shaped
        fields (vocab/results roles) mean nothing for an embedding store."""
        cfg_databases = {"cdm_db": CDMDatabaseConfig(connection="c")}
        with pytest.raises(ValueError, match="GenericDatabaseConfig"):
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases=cfg_databases,
                vector_stores={"vs": VectorStoreConfig(backend_type="pgvector", database="cdm_db")},
            )


@pytest.fixture
def pg_stack_defaults() -> StackConfig:
    """PostgreSQL CDM setup with vocab_schema/results_schema left unconfigured.

    Unlike pg_stack, which sets both explicitly (for testing a genuine
    three-schema split), this fixture is for testing that they fall back
    to schema_name. Postgres, not SQLite, since schema_translate_map()
    folds every key to None on a dialect with no real schema support
    (e.g. SQLite) -- irrelevant to what this fixture tests.
    """
    return StackConfig.for_session(
        connections={
            "cdm": ConnectionConfig(
                dialect=Dialect.POSTGRESQL + "+psycopg",
                host="localhost",
                port=5432,
                user="omop",
                password="secret",
                database_name="omop_cdm",
            )
        },
        databases={
            "default": CDMDatabaseConfig(connection="cdm", cdm_schema="omop"),
        },
    )


class TestSchemaTranslateMap:
    def test_results_schema_defaults_to_cdm(self, pg_stack_defaults):
        r = Resolver(pg_stack_defaults)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        stm = res.configured_internal_schema_translate_map()
        assert stm[Role.PRIMARY.value] == "omop"
        assert stm["results"] == "omop"

    def test_with_all_schemas(self, pg_stack):
        r = Resolver(pg_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        stm = res.configured_internal_schema_translate_map()
        assert stm[Role.PRIMARY.value] == "omop"
        assert stm["vocab"] == "omop_vocab"
        assert stm["results"] == "results"

    def test_vocab_schema_defaults_to_cdm(self, pg_stack_defaults):
        r = Resolver(pg_stack_defaults)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        stm = res.configured_internal_schema_translate_map()
        assert stm["vocab"] == "omop"

    def test_folds_to_none_on_sqlite(self, minimal_stack):
        """SQLite has no real multi-schema concept: every key folds to
        None instead of carrying a literal name it would reject at query
        time (the bug found and fixed under review comment 10.3)."""
        r = Resolver(minimal_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        stm = res.configured_internal_schema_translate_map()
        assert stm == {Role.PRIMARY.value: None, "vocab": None, "results": None}


class TestResolveTool:
    def test_tool_extra_dict(self):
        cfg = StackConfig.for_session(
            connections={"db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")},
            databases={"default": CDMDatabaseConfig(connection="db")},
            tools={"omop_emb": {"backend": "sqlitevec", "path": "/data"}},
        )
        r = Resolver(cfg)
        tool = r.resolve_tool("omop_emb")
        assert tool.extra["backend"] == "sqlitevec"
        assert tool.extra["path"] == "/data"

    def test_unknown_tool_raises(self, minimal_stack):
        r = Resolver(minimal_stack)
        with pytest.raises(KeyError, match="Unknown tool"):
            r.resolve_tool("nonexistent")


class TestCreateEngine:
    def test_sqlite_engine_from_target(self, minimal_stack):
        r = Resolver(minimal_stack)
        target = r.resolve_connection("db")
        engine = target.create_engine()
        assert engine.dialect.name == Dialect.SQLITE

    def test_cdm_database_create_engines(self, minimal_stack):
        r = Resolver(minimal_stack)
        res = r.resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        primary, vocab = res.create_engines()
        assert primary.dialect.name == Dialect.SQLITE
        assert vocab is primary

    def test_cdm_database_create_engine_raises(self, minimal_stack):
        """A CDM entry has two engines, so the single-engine call is refused."""
        res = Resolver(minimal_stack).resolve_database("default")
        with pytest.raises(TypeError, match="create_engines"):
            res.create_engine()

    def test_execution_options_schema_translate_map_is_rejected_outright(self, minimal_stack):
        """create_engines() is the one way to add anything
        to schema_translate_map, so a raw execution_options override is
        rejected unconditionally."""
        resolved = Resolver(minimal_stack).resolve_database("default")
        assert isinstance(resolved, ResolvedCDMDatabase)

        with pytest.raises(ValueError, match="Utilise schema_claims instead"):
            resolved.create_engines(
                execution_options={"schema_translate_map": {"unrelated_tag": "wrong"}}
            )

    def test_schema_claims_rejects_a_resolver_managed_tag(self, pg_stack):
        resolved = Resolver(pg_stack).resolve_database("default")
        assert isinstance(resolved, ResolvedCDMDatabase)

        with pytest.raises(ValueError, match="resolver-managed schema_tag"):
            resolved.create_engines(
                schema_claims=[SchemaClaim(schema_tag="vocab", physical_schema="wrong")]
            )

    @pytest.mark.sqlite
    def test_extensions_callable_fires_on_the_first_connection(self, minimal_stack):
        """Attached before anything else touches the engine, so it covers even the
        very first connection opened after create_engines() returns -- the exact
        timing gap a connect-event listener attached afterwards would miss."""
        resolved = Resolver(minimal_stack).resolve_database("default")
        assert isinstance(resolved, ResolvedCDMDatabase)
        calls = []
        engine, _ = resolved.create_engines(extensions=[lambda conn, record: calls.append(1)])

        with engine.connect():
            pass

        assert len(calls) == 1

    @pytest.mark.sqlite
    def test_extensions_callable_fires_on_every_new_physical_connection(self, tmp_path):
        """Not a one-shot setup hook: it must fire again for every later
        connection the engine's pool opens, for as long as the engine lives."""
        stack = StackConfig.for_session(
            connections={
                "db": ConnectionConfig(
                    dialect=Dialect.SQLITE, database_name=str(tmp_path / "ext.db")
                )
            },
            databases={"default": CDMDatabaseConfig(connection="db")},
        )
        resolved = Resolver(stack).resolve_database("default")
        assert isinstance(resolved, ResolvedCDMDatabase)
        calls = []
        engine, _ = resolved.create_engines(extensions=[lambda conn, record: calls.append(1)])

        with engine.connect(), engine.connect():
            assert len(calls) == 2


class TestResolveDoesNotCheckReservations:
    """Reservation collision is checked at create_engine() time (see
    test_schema_registry_postgres.py). resolve() is connection-free and may run
    with no reachable database at all (e.g. ``omop-config show``), while a
    reservation only matters once a connection actually exists to share it with."""

    def test_resolve_does_not_require_a_connection_or_raise_on_any_schema_name(self):
        """pydantic validation and resolve() are both connection-free, so this must
        succeed even though nothing reachable backs "c"."""
        res = Resolver(
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="unreachable-host",
                        user="u",
                        password="p",
                        database_name="d",
                    )
                },
                databases={
                    "default": GenericDatabaseConfig(connection="c", schema_name="anything_at_all")
                },
            )
        ).resolve_database("default")
        assert res.schema_name == "anything_at_all"

    def test_non_reserved_schema_name_resolves_fine(self, minimal_stack):
        res = Resolver(minimal_stack).resolve_database("default")
        assert res.schema_name is None


class TestCdmSchemaDialectValidation:
    """StackConfig itself rejects a vocab_schema/results_schema configured
    against a connection with no real multi-schema concept, rather than
    letting it be silently folded away at resolve() time."""

    def test_raises_on_vocab_schema_against_sqlite(self):
        with pytest.raises(ValidationError, match="vocab_schema.*no schema concept"):
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"default": CDMDatabaseConfig(connection="c", vocab_schema="vocab")},
            )

    def test_raises_on_results_schema_against_sqlite(self):
        with pytest.raises(ValidationError, match="results_schema.*no schema concept"):
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"default": CDMDatabaseConfig(connection="c", results_schema="results")},
            )

    def test_schema_name_against_sqlite_raises(self):
        """cdm_schema is opt-in (default None) exactly like vocab_schema/
        results_schema now, so it gets the same dialect check, no more
        exemption."""
        with pytest.raises(ValidationError, match="cdm_schema.*no schema concept"):
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"default": CDMDatabaseConfig(connection="c", cdm_schema="omop")},
            )

    def test_vocab_schema_against_postgres_is_fine(self, pg_stack):
        res = Resolver(pg_stack).resolve_database("default")
        assert isinstance(res, ResolvedCDMDatabase)
        assert res.vocab_schema == "omop_vocab"


class TestPoolPrePing:
    def test_defaults_to_true(self, minimal_stack):
        target = Resolver(minimal_stack).resolve_connection("db")
        engine = target.create_engine()
        try:
            assert engine.pool._pre_ping is True
        finally:
            engine.dispose()

    def test_overridable(self, minimal_stack):
        target = Resolver(minimal_stack).resolve_connection("db")
        engine = target.create_engine(pool_pre_ping=False)
        try:
            assert engine.pool._pre_ping is False
        finally:
            engine.dispose()


class TestWithOverrides:
    def test_override_connection(self, minimal_stack):
        r = Resolver(minimal_stack)
        r2 = r.with_overrides(
            connections={"db": ConnectionConfig(dialect=Dialect.SQLITE, database_name="/other.db")}
        )
        assert make_url(r2.resolve_connection("db").url) == make_url("sqlite:////other.db")

    def test_original_unchanged(self, minimal_stack):
        r = Resolver(minimal_stack)
        r.with_overrides(
            connections={"db": ConnectionConfig(dialect=Dialect.SQLITE, database_name="/other.db")}
        )
        assert make_url(r.resolve_connection("db").url) == make_url("sqlite:///:memory:")


class TestDiscovery:
    def test_connection_names(self, minimal_stack):
        r = Resolver(minimal_stack)
        assert r.connection_names() == ("db",)

    def test_database_names(self, minimal_stack):
        r = Resolver(minimal_stack)
        assert r.database_names() == ("default",)

    def test_provider_and_model_names(self):
        cfg = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="ollama")},
            models={"m": ModelConfig(provider="p", model="llama3:8b")},
        )
        r = Resolver(cfg)
        assert r.provider_names() == ("p",)
        assert r.model_names() == ("m",)

    def test_vector_store_names(self):
        cfg = StackConfig.for_session(
            connections={"f": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")},
            databases={"emb": GenericDatabaseConfig(connection="f")},
            vector_stores={"vs": VectorStoreConfig(backend_type="sqlitevec", database="emb")},
        )
        r = Resolver(cfg)
        assert r.vector_store_names() == ("vs",)


class TestCheckTestCollision:
    """_check_test_collision must catch a colliding production connection
    regardless of how it's reachable in the config, since it derives its
    checks from config.connections directly rather than from
    config.databases's own `connection` field."""

    def test_collision_via_primary_connection_raises(self):
        cfg = StackConfig.for_session(
            connections={
                "prod": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="localhost",
                    port=5432,
                    database_name="d",
                )
            },
            databases={"cdm_db": CDMDatabaseConfig(connection="prod")},
        )
        new_conn = ConnectionConfig(
            dialect=Dialect.POSTGRESQL + "+psycopg",
            host="127.0.0.1",
            port=5432,
            database_name="d",
            test_only=True,
        )
        with pytest.raises(ConfigIssuesError) as exc_info:
            _check_test_collision(new_conn, cfg)
        (issue,) = exc_info.value.issues
        assert issue.code is IssueCode.TEST_COLLISION
        assert issue.related

    def test_collision_via_vocab_connection_only_raises(self):
        """The production connection is reachable only as a CDM database's
        vocab_connection, never as its primary `connection` -- a check
        derived from db.connection alone would miss this."""
        cfg = StackConfig.for_session(
            connections={
                "primary": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="localhost",
                    port=5432,
                    database_name="primary_db",
                ),
                "vocab_prod": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="localhost",
                    port=5432,
                    database_name="vocab_db",
                ),
            },
            databases={
                "cdm_db": CDMDatabaseConfig(connection="primary", vocab_connection="vocab_prod")
            },
        )
        new_conn = ConnectionConfig(
            dialect=Dialect.POSTGRESQL + "+psycopg",
            host="127.0.0.1",
            port=5432,
            database_name="vocab_db",
            test_only=True,
        )
        with pytest.raises(ConfigIssuesError) as exc_info:
            _check_test_collision(new_conn, cfg)
        (issue,) = exc_info.value.issues
        assert issue.code is IssueCode.TEST_COLLISION
        assert issue.related

    def test_collision_via_connection_not_referenced_by_any_database_raises(self):
        """The production connection isn't wired to any [databases.*] entry
        at all -- deriving connections from config.databases would never
        see it."""
        cfg = StackConfig.for_session(
            connections={
                "orphan_prod": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="localhost",
                    port=5432,
                    database_name="d",
                )
            },
        )
        new_conn = ConnectionConfig(
            dialect=Dialect.POSTGRESQL + "+psycopg",
            host="127.0.0.1",
            port=5432,
            database_name="d",
            test_only=True,
        )
        with pytest.raises(ConfigIssuesError) as exc_info:
            _check_test_collision(new_conn, cfg)
        (issue,) = exc_info.value.issues
        assert issue.code is IssueCode.TEST_COLLISION
        assert issue.related

    def test_no_collision_passes(self):
        cfg = StackConfig.for_session(
            connections={
                "prod": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="localhost",
                    port=5432,
                    database_name="d",
                )
            },
            databases={"cdm_db": CDMDatabaseConfig(connection="prod")},
        )
        new_conn = ConnectionConfig(
            dialect=Dialect.POSTGRESQL + "+psycopg",
            host="127.0.0.1",
            port=5432,
            database_name="other_db",
            test_only=True,
        )
        _check_test_collision(new_conn, cfg)  # must not raise

    def test_unresolvable_host_fails_closed(self, monkeypatch):
        cfg = StackConfig.for_session(
            connections={
                "prod": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="production.example",
                    database_name="d",
                )
            }
        )
        new_conn = ConnectionConfig(
            dialect=Dialect.POSTGRESQL + "+psycopg",
            host="unresolvable.example",
            database_name="d",
            test_only=True,
        )

        def no_dns(*args, **kwargs):
            raise OSError("no resolver")

        monkeypatch.setattr("oa_configurator.domains.resources.sql.socket.getaddrinfo", no_dns)
        with pytest.raises(ConfigIssuesError, match="Cannot verify production safety") as exc_info:
            _check_test_collision(new_conn, cfg)
        assert exc_info.value.issues[0].code is IssueCode.COLLISION_UNVERIFIABLE


def _sqlite_production_and_test_connections(tmp_path, test_path):
    config = StackConfig.for_session(
        connections={
            "prod": ConnectionConfig(
                dialect=Dialect.SQLITE, database_name=str(tmp_path / "production.db")
            )
        }
    )
    target = ConnectionConfig(dialect=Dialect.SQLITE, database_name=str(test_path), test_only=True)
    return target, config


class TestHostlessSQLiteProductionCollision:
    def test_distinct_test_only_sqlite_file_is_allowed(self, tmp_path):
        target, config = _sqlite_production_and_test_connections(tmp_path, tmp_path / "test.db")

        _check_test_collision(target, config)

    def test_same_normalized_sqlite_file_is_refused(self, tmp_path):
        alias_path = tmp_path / "alias.db"
        alias_path.symlink_to(tmp_path / "production.db")
        target, config = _sqlite_production_and_test_connections(tmp_path, alias_path)

        with pytest.raises(ConfigIssuesError):
            _check_test_collision(target, config)

    def test_postgres_target_ignores_hostless_sqlite_candidate(self, monkeypatch, tmp_path):
        cfg = StackConfig.for_session(
            connections={
                "prod_sqlite": ConnectionConfig(
                    dialect=Dialect.SQLITE, database_name=str(tmp_path / "production.db")
                )
            }
        )
        monkeypatch.setattr("oa_configurator.resolver.host_is_resolvable", lambda host: True)
        target = ConnectionConfig(
            dialect=Dialect.POSTGRESQL + "+psycopg",
            host="test-db.example",
            database_name="test_db",
            test_only=True,
        )

        _check_test_collision(target, cfg)


def _duckdb_production_and_test_connections(tmp_path, test_path):
    config = StackConfig.for_session(
        connections={
            "prod": ConnectionConfig(
                dialect=Dialect.DUCKDB, database_name=str(tmp_path / "production.duckdb")
            )
        }
    )
    target = ConnectionConfig(dialect=Dialect.DUCKDB, database_name=str(test_path), test_only=True)
    return target, config


class TestHostlessDuckDBProductionCollision:
    """Mirrors TestHostlessSQLiteProductionCollision: _find_production_collision's
    path-canonicalization branch now covers any hostless/file-based dialect
    (via requires_host()), not just a hardcoded sqlite check."""

    def test_distinct_test_only_duckdb_file_is_allowed(self, tmp_path):
        target, config = _duckdb_production_and_test_connections(tmp_path, tmp_path / "test.duckdb")

        _check_test_collision(target, config)

    def test_same_normalized_duckdb_file_is_refused(self, tmp_path):
        alias_path = tmp_path / "alias.duckdb"
        alias_path.symlink_to(tmp_path / "production.duckdb")
        target, config = _duckdb_production_and_test_connections(tmp_path, alias_path)

        with pytest.raises(ConfigIssuesError) as exc_info:
            _check_test_collision(target, config)
        (issue,) = exc_info.value.issues
        assert issue.code is IssueCode.TEST_COLLISION

    def test_duckdb_target_does_not_collide_with_a_same_named_sqlite_file(self, tmp_path):
        """Two different file-based dialects sharing a path string are not
        the same physical database: the canonical key is backend-prefixed."""
        cfg = StackConfig.for_session(
            connections={
                "prod_sqlite": ConnectionConfig(
                    dialect=Dialect.SQLITE, database_name=str(tmp_path / "shared_name")
                )
            }
        )
        target = ConnectionConfig(
            dialect=Dialect.DUCKDB, database_name=str(tmp_path / "shared_name"), test_only=True
        )

        _check_test_collision(target, cfg)
