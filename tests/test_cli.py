"""Tests for cli.py: connections/databases/providers/models add/list commands."""

from __future__ import annotations

from typing import Annotated, ClassVar

import pytest
import typer
from pydantic import Field
from pydantic.fields import FieldInfo
from typer.testing import CliRunner

from oa_configurator import (
    CDMDatabaseConfig,
    ConfigIssue,
    ConfigIssuesError,
    ConnectionConfig,
    GenericDatabaseConfig,
    IssueCode,
    ModelConfig,
    ProviderConfig,
    RefTo,
    StackConfig,
    VectorStoreConfig,
    assert_no_sensitive_values_leak,
    cli,
    cli_support,
)
from oa_configurator.cli_support import _exit_on_config_issues
from oa_configurator.domains.resources.sql import Dialect
from oa_configurator.io import save_stack_config as _real_save_stack_config
from oa_configurator.loader import load_stack_config
from oa_configurator.package_base import PackageConfigBase
from oa_configurator.resolver import _resolve_ref
from oa_configurator.testing.postgres import PostgresTestStrategy

runner = CliRunner()

# Distinctive enough that a substring search for it cannot match anything the
# CLI legitimately prints.
_CANARY = "canary-8f21c0-do-not-render"


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Redirect the active config path/load/save to an isolated tmp_path file."""
    import oa_configurator.io as io_mod
    import oa_configurator.loader as loader_mod

    config_path = tmp_path / "config.toml"
    load = lambda path=config_path: load_stack_config(path)
    save = lambda config, **kwargs: _real_save_stack_config(config, path=config_path, **kwargs)

    monkeypatch.setattr(cli, "load_stack_config", load)
    monkeypatch.setattr(cli, "save_stack_config", save)
    monkeypatch.setattr(loader_mod, "CONFIG_PATH", config_path)
    monkeypatch.setattr(loader_mod, "load_stack_config", load)
    monkeypatch.setattr(io_mod, "save_stack_config", save)
    return config_path


def _seed(config_path, config: StackConfig) -> None:
    _real_save_stack_config(config, path=config_path)


class TestInit:
    def test_save_failure_is_rendered_without_traceback(self, isolated_config, monkeypatch):
        def fail_save(config, **kwargs):
            raise OSError("disk unavailable")

        monkeypatch.setattr(cli, "save_stack_config", fail_save)

        result = runner.invoke(cli.app, ["init", "--force"])

        assert result.exit_code == 1
        assert "Could not save configuration" in result.output
        assert "disk unavailable" in result.output
        assert "Traceback" not in result.output


class TestInitEnvPath:
    def test_init_creates_file_and_parents_at_missing_env_path(self, tmp_path):
        import os
        import subprocess
        import sys

        target = tmp_path / "nested" / "config.toml"
        result = subprocess.run(
            [sys.executable, "-c", "from oa_configurator.cli import app; app()", "init"],
            env={**os.environ, "OA_CONFIG_PATH": str(target)},
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert target.is_file()


class TestConnectionsAdd:
    def test_non_interactive_creates_connection(self, isolated_config):
        result = runner.invoke(
            cli.app,
            [
                "connections",
                "add",
                "cdm",
                "--dialect",
                "sqlite",
                "--database-name",
                ":memory:",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.connections["cdm"].dialect == Dialect.SQLITE
        assert config.connections["cdm"].database_name == ":memory:"

    def test_save_failure_is_rendered_without_traceback(self, isolated_config, monkeypatch):
        import oa_configurator.io as io_module

        def fail_save(config, **kwargs):
            raise OSError("disk unavailable")

        monkeypatch.setattr(io_module, "save_stack_config", fail_save)

        result = runner.invoke(
            cli.app,
            [
                "connections",
                "add",
                "cdm",
                "--dialect",
                "sqlite",
                "--database-name",
                ":memory:",
            ],
        )

        assert result.exit_code == 1
        assert "Could not save configuration" in result.output
        assert "disk unavailable" in result.output
        assert "Traceback" not in result.output

    def test_non_interactive_missing_required_field_fails(self, isolated_config):
        result = runner.invoke(cli.app, ["connections", "add", "cdm", "--host", "localhost"])
        assert result.exit_code != 0
        assert not isolated_config.exists()

    def test_update_existing_connection(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "cdm": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                }
            ),
        )
        result = runner.invoke(cli.app, ["connections", "add", "cdm", "--host", "otherhost"])
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.connections["cdm"].dialect == Dialect.SQLITE
        assert config.connections["cdm"].host == "otherhost"

    def test_test_only_flag_sets_bool_field(self, isolated_config):
        result = runner.invoke(
            cli.app,
            [
                "connections",
                "add",
                "test_cdm",
                "--dialect",
                "sqlite",
                "--database-name",
                ":memory:",
                "--test-only",
                "true",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.connections["test_cdm"].test_only is True

    def test_test_only_flag_accepts_false_variants(self, isolated_config):
        result = runner.invoke(
            cli.app,
            [
                "connections",
                "add",
                "cdm",
                "--dialect",
                "sqlite",
                "--database-name",
                ":memory:",
                "--test-only",
                "no",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.connections["cdm"].test_only is False


class TestConnectionsList:
    def test_empty(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(cli.app, ["connections", "list"])
        assert result.exit_code == 0
        assert "No connections configured" in result.output

    def test_lists_configured_connections(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "cdm": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                }
            ),
        )
        result = runner.invoke(cli.app, ["connections", "list"])
        assert result.exit_code == 0
        assert "cdm" in result.output
        assert Dialect.SQLITE in result.output

    def test_password_is_masked(self, isolated_config):
        """A listing shows that a secret is set, never what it is."""
        stack = StackConfig.for_session(
            connections={
                "cdm": ConnectionConfig(
                    dialect=Dialect.POSTGRESQL + "+psycopg",
                    host="db.hospital.org",
                    user="omop",
                    password=_CANARY,
                    database_name="omop_cdm",
                )
            },
        )
        _seed(isolated_config, stack)
        result = runner.invoke(cli.app, ["connections", "list"])
        assert result.exit_code == 0
        assert_no_sensitive_values_leak(stack, result.output)
        assert "***" in result.output
        assert "omop" in result.output  # the username is not a secret

    def test_lists_test_only_column(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "test_cdm": ConnectionConfig(
                        dialect=Dialect.SQLITE, database_name=":memory:", test_only=True
                    )
                },
            ),
        )
        result = runner.invoke(cli.app, ["connections", "list"])
        assert result.exit_code == 0
        assert "test_only" in result.output
        assert "True" in result.output


class TestDatabasesAdd:
    def test_non_interactive_creates_database(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "cdm": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="localhost",
                        database_name="cdm",
                    )
                }
            ),
        )
        result = runner.invoke(
            cli.app,
            [
                "databases",
                "add",
                "cdm",
                "cdm_db",
                "--connection",
                "cdm",
                "--cdm-schema",
                "omop",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        config_cdm_db = config.databases["cdm_db"]
        assert isinstance(config_cdm_db, CDMDatabaseConfig)
        assert config_cdm_db.connection == "cdm"
        assert config_cdm_db.cdm_schema == "omop"

    def test_non_interactive_creates_generic_database(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "emb": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                }
            ),
        )
        result = runner.invoke(
            cli.app,
            ["databases", "add", "generic", "emb_db", "--connection", "emb"],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        config_db = config.databases["emb_db"]
        assert isinstance(config_db, GenericDatabaseConfig)
        assert config_db.connection == "emb"
        assert config_db.schema_name is None

    def test_unknown_connection_reference_fails(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(
            cli.app,
            [
                "databases",
                "add",
                "generic",
                "cdm_db",
                "--connection",
                "does-not-exist",
            ],
        )
        assert result.exit_code != 0
        config = load_stack_config(isolated_config)
        assert "cdm_db" not in config.databases

    def test_kind_change_refused_when_a_vector_store_depends_on_it(self, isolated_config):
        """emb_db is a GenericDatabaseConfig a vector store depends on
        (RefTo(GenericDatabaseConfig)). Re-adding it as --kind cdm would
        turn that reference into a mismatched-kind error every time the
        config loads -- must be refused up front instead."""
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"emb_db": GenericDatabaseConfig(connection="c")},
                vector_stores={"vs": VectorStoreConfig(backend_type="pgvector", database="emb_db")},
            ),
        )
        result = runner.invoke(
            cli.app,
            ["databases", "add", "cdm", "emb_db", "--connection", "c"],
        )
        assert result.exit_code != 0
        config = load_stack_config(isolated_config)
        assert isinstance(config.databases["emb_db"], GenericDatabaseConfig)

    def test_kind_change_warns_when_nothing_depends_on_it(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"emb_db": GenericDatabaseConfig(connection="c")},
            ),
        )
        result = runner.invoke(
            cli.app,
            ["databases", "add", "cdm", "emb_db", "--connection", "c"],
        )
        assert result.exit_code == 0, result.output
        assert "was a GenericDatabaseConfig" in result.output
        config = load_stack_config(isolated_config)
        assert isinstance(config.databases["emb_db"], CDMDatabaseConfig)

    def test_kind_change_refused_when_a_package_section_depends_on_it(
        self, isolated_config, known_packages
    ):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "c": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="c")},
                tools={
                    "demo_tool": {
                        "cdm_db": "cdm_db",
                        "backend": "x",
                        "_unset": ["secondary_db", "test_cdm_db"],
                    }
                },
            ),
        )
        before = isolated_config.read_bytes()

        result = runner.invoke(
            cli.app, ["databases", "add", "generic", "cdm_db", "--connection", "c"]
        )

        assert result.exit_code == 1
        output = " ".join(result.output.split())
        assert "would make the config invalid" in output
        assert "requires a CDMDatabaseConfig" in output
        assert isolated_config.read_bytes() == before

    def test_cdm_only_flag_on_generic_kind_fails_instead_of_silently_dropping(
        self, isolated_config
    ):
        """--vocab-connection has no meaning on a generic database. The
        `add generic` subcommand doesn't declare it at all, so this is now
        rejected at CLI parse time -- one layer earlier than the old flat
        command's pydantic-level extra="forbid" rejection, and clearer."""
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "emb": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                }
            ),
        )
        result = runner.invoke(
            cli.app,
            [
                "databases",
                "add",
                "generic",
                "emb_db",
                "--connection",
                "emb",
                "--vocab-connection",
                "emb",
            ],
        )
        assert result.exit_code != 0
        assert "no such option" in result.output.lower()
        assert "--vocab-connection" in result.output
        config = load_stack_config(isolated_config)
        assert "emb_db" not in config.databases


class TestDatabasesList:
    def test_empty(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(cli.app, ["databases", "list"])
        assert result.exit_code == 0
        assert "No databases configured" in result.output

    def test_lists_configured_databases(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "cdm": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="localhost",
                        database_name="cdm",
                    )
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="cdm", cdm_schema="omop")},
            ),
        )
        result = runner.invoke(cli.app, ["databases", "list"])
        assert result.exit_code == 0
        assert "cdm_db" in result.output
        assert "omop" in result.output

    def test_shows_cdm_only_columns_in_a_mixed_section(self, isolated_config, monkeypatch):
        """A GenericDatabaseConfig alongside a CDMDatabaseConfig must not
        hide the CDM-only columns (vocab_connection etc.), which the base
        DatabaseConfig type alone doesn't have."""
        monkeypatch.setenv(
            "COLUMNS", "300"
        )  # avoid rich truncating columns under CliRunner's default width
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "cdm": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
                    "vocab": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
                    "emb": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:"),
                },
                databases={
                    "cdm_db": CDMDatabaseConfig(connection="cdm", vocab_connection="vocab"),
                    "emb_db": GenericDatabaseConfig(connection="emb"),
                },
            ),
        )
        result = runner.invoke(cli.app, ["databases", "list"])
        assert result.exit_code == 0
        assert "vocab_connection" in result.output
        assert "vocab" in result.output
        assert "emb_db" in result.output


class TestProvidersAdd:
    def test_non_interactive_creates_provider(self, isolated_config):
        result = runner.invoke(
            cli.app,
            [
                "providers",
                "add",
                "local-ollama",
                "--provider",
                "ollama",
                "--base-url",
                "http://localhost:11434",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.providers["local-ollama"].provider == "ollama"
        assert config.providers["local-ollama"].base_url == "http://localhost:11434"
        assert config.providers["local-ollama"].api_key is None

    def test_non_interactive_missing_required_field_fails(self, isolated_config):
        result = runner.invoke(
            cli.app,
            [
                "providers",
                "add",
                "local-ollama",
                "--base-url",
                "http://localhost:11434",
            ],
        )
        assert result.exit_code != 0
        assert not isolated_config.exists()

    def test_update_existing_provider(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(providers={"p": ProviderConfig(provider="ollama")}),
        )
        result = runner.invoke(cli.app, ["providers", "add", "p", "--api-key", "sk-test"])
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.providers["p"].provider == "ollama"
        assert config.providers["p"].api_key == "sk-test"


class TestProvidersList:
    def test_no_config_file(self, isolated_config):
        result = runner.invoke(cli.app, ["providers", "list"])
        assert result.exit_code != 0

    def test_empty(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(cli.app, ["providers", "list"])
        assert result.exit_code == 0
        assert "No providers configured" in result.output

    def test_lists_configured_providers(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                providers={"p": ProviderConfig(provider="ollama", base_url="http://x")}
            ),
        )
        result = runner.invoke(cli.app, ["providers", "list"])
        assert result.exit_code == 0
        assert "p" in result.output
        assert "ollama" in result.output

    def test_api_key_is_masked(self, isolated_config):
        """A listing shows that a secret is set, never what it is."""
        stack = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="ollama", base_url="http://x", api_key=_CANARY)}
        )
        _seed(isolated_config, stack)
        result = runner.invoke(cli.app, ["providers", "list"])
        assert result.exit_code == 0
        assert_no_sensitive_values_leak(stack, result.output)
        assert "***" in result.output


class TestModelsAdd:
    def test_non_interactive_creates_model(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(providers={"p": ProviderConfig(provider="ollama")}),
        )
        result = runner.invoke(
            cli.app,
            [
                "models",
                "add",
                "nomic-embed",
                "--provider",
                "p",
                "--model",
                "nomic-embed-text:v1.5",
                "--embeddings",
                "--tool-use",
                "--structured-output",
                "--extended-thinking",
                "--embedding-dim",
                "768",
                "--document-prefix",
                "search_document: ",
                "--query-prefix",
                "search_query: ",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        model = config.models["nomic-embed"]
        assert model.provider == "p"
        assert model.model == "nomic-embed-text:v1.5"
        assert model.embedding_dim == 768
        assert model.embeddings is True
        assert model.tool_use is True
        assert model.structured_output is True
        assert model.extended_thinking is True
        assert model.document_prefix == "search_document: "
        assert model.query_prefix == "search_query: "

    def test_unknown_provider_reference_fails(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(
            cli.app,
            [
                "models",
                "add",
                "m",
                "--provider",
                "does-not-exist",
                "--model",
                "local-chat",
            ],
        )
        assert result.exit_code != 0
        config = load_stack_config(isolated_config)
        assert "m" not in config.models

    def test_update_preserves_existing_free_form_configuration(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                providers={"p": ProviderConfig(provider="ollama")},
                models={
                    "m": ModelConfig(
                        provider="p",
                        model="nomic-embed-text",
                        embeddings=True,
                        tool_use=True,
                        structured_output=True,
                        extended_thinking=True,
                        configuration={"max_tokens": 8000},
                    )
                },
            ),
        )
        result = runner.invoke(cli.app, ["models", "add", "m", "--embedding-dim", "768"])
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.models["m"].configuration == {"max_tokens": 8000}
        assert config.models["m"].embedding_dim == 768
        assert config.models["m"].embeddings is True
        assert config.models["m"].tool_use is True
        assert config.models["m"].structured_output is True
        assert config.models["m"].extended_thinking is True

    def test_non_embedding_model_rejects_embedding_dim(self, isolated_config):
        """A schema rejection must read as a config error, not a Python one:
        exit 1 and a named complaint, never a pydantic traceback carrying the
        whole input dict and a docs URL."""
        _seed(
            isolated_config,
            StackConfig.for_session(providers={"p": ProviderConfig(provider="ollama")}),
        )
        result = runner.invoke(
            cli.app,
            [
                "models",
                "add",
                "chat",
                "--provider",
                "p",
                "--model",
                "local-chat",
                "--embedding-dim",
                "768",
            ],
        )
        assert result.exit_code == 1
        assert "Invalid ModelConfig" in result.stderr
        assert "embedding_dim requires embeddings=true" in result.stderr
        assert "pydantic.dev" not in result.stderr  # no raw ValidationError rendering
        config = load_stack_config(isolated_config)
        assert "chat" not in config.models

    def test_field_level_validation_error_names_the_flag(self, isolated_config):
        """A field-level failure has a `loc`, so the message can point at the
        exact flag to change rather than the Python field name."""
        _seed(
            isolated_config,
            StackConfig.for_session(providers={"p": ProviderConfig(provider="ollama")}),
        )
        result = runner.invoke(
            cli.app,
            [
                "models",
                "add",
                "m",
                "--provider",
                "p",
                "--model",
                "local-chat",
                "--embeddings",
                "--embedding-dim",
                "not-an-int",
            ],
        )
        assert result.exit_code == 1
        assert "--embedding-dim:" in result.stderr
        config = load_stack_config(isolated_config)
        assert "m" not in config.models

    def test_validation_error_is_reported_interactively_too(self, isolated_config, monkeypatch):
        """The same guard covers the prompt path -- answering the confirms in a
        way that contradicts an earlier answer must not raise through the CLI."""
        _seed(
            isolated_config,
            StackConfig.for_session(providers={"p": ProviderConfig(provider="ollama")}),
        )
        answers = iter(["p", "local-chat", "768", "", "", "n", "", "", ""])  # declines embeddings
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: next(answers))
        result = runner.invoke(cli.app, ["models", "add", "m"])
        assert result.exit_code == 1
        assert "embedding_dim requires embeddings=true" in result.stderr


class TestResolveRef:
    """_resolve_ref: the generic RefTo-driven reuse-or-create wizard step,
    used both for a package's own RefTo fields and recursively for nested
    ones (e.g. a new database's own connection)."""

    def test_reuse_existing_model(self, monkeypatch):
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "m")
        config = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="ollama")},
            models={"m": ModelConfig(provider="p", model="local-chat")},
        )
        result = _resolve_ref(
            "embedding_model_name",
            FieldInfo(description="desc"),
            ModelConfig,
            config,
            default_name="m",
        )
        assert result == "m"
        assert set(config.models) == {"m"}
        assert set(config.providers) == {"p"}

    def test_new_never_reuses_existing_name(self, monkeypatch, capsys):
        """Choosing 'new' with the default name already taken offers no
        default, and a taken name is asked for again."""
        typed = iter(["new", "", "m", "fresh", "", "local-chat"])
        defaults = []

        def fake_prompt(text, default=None, **_):
            if "New model name" in text:
                defaults.append(default)
            while True:
                answer = next(typed, "")
                if answer or default is not None:
                    return answer or default

        monkeypatch.setattr(cli.typer, "prompt", fake_prompt)
        monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: True)
        config = StackConfig.for_session(
            providers={"p": ProviderConfig(provider="ollama")},
            models={"m": ModelConfig(provider="p", model="local-chat")},
        )
        result = _resolve_ref(
            "embedding_model_name",
            FieldInfo(description="desc"),
            ModelConfig,
            config,
            default_name="m",
        )
        assert result == "fresh"
        assert defaults == [None, None]
        assert "already exists" in capsys.readouterr().err
        assert set(config.models) == {"m", "fresh"}
        assert config.models["m"].provider == "p"

    def test_create_new_model_and_provider(self, monkeypatch):
        answers = iter(
            [
                "new-model",  # "New model name"
                "new-provider",  # "New provider name"
                "ollama",  # provider: provider
                "",  # provider: base_url
                "",  # provider: api_key
                "local-chat",  # model: model
                "",  # model: embedding_dim
                "",  # model: document_prefix
                "",  # model: query_prefix
            ]
        )
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: next(answers, ""))
        monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: True)
        config = StackConfig.for_session()
        result = _resolve_ref(
            "embedding_model_name",
            FieldInfo(description="desc"),
            ModelConfig,
            config,
            default_name="new-model",
        )
        assert result == "new-model"
        assert config.models["new-model"].provider == "new-provider"
        assert config.models["new-model"].model == "local-chat"
        assert config.providers["new-provider"].provider == "ollama"

    def test_danger_message_test_field_pointed_at_prod_entry(self, monkeypatch, capsys):
        """is_test=True field named at an existing non-test entry: the
        issue must say the entry isn't test_only, and nothing is printed."""
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "prod_db")
        config = StackConfig.for_session(
            connections={
                "prod": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
            },
            databases={"prod_db": CDMDatabaseConfig(connection="prod")},
        )
        with pytest.raises(ConfigIssuesError) as exc_info:
            _resolve_ref(
                "test_cdm_db",
                FieldInfo(description="desc"),
                CDMDatabaseConfig,
                config,
                default_name="prod_db",
                is_test=True,
            )
        (issue,) = exc_info.value.issues
        assert issue.code is IssueCode.TEST_ONLY_MISMATCH
        assert issue.entry == "prod_db"
        assert issue.field_path == "test_cdm_db"
        assert "is not marked test_only=true" in issue.message
        assert capsys.readouterr().err == ""

    def test_danger_message_prod_field_pointed_at_test_entry(self, monkeypatch, capsys):
        """is_test=False field named at an existing test-only entry: the
        DANGER message must say the opposite of the test_field case, not
        the same hardcoded text."""
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "test_db")
        config = StackConfig.for_session(
            connections={
                "test_conn": ConnectionConfig(
                    dialect=Dialect.SQLITE, database_name=":memory:", test_only=True
                )
            },
            databases={"test_db": CDMDatabaseConfig(connection="test_conn")},
        )
        with pytest.raises(ConfigIssuesError) as exc_info:
            _resolve_ref(
                "cdm_db",
                FieldInfo(description="desc"),
                CDMDatabaseConfig,
                config,
                default_name="test_db",
                is_test=False,
            )
        (issue,) = exc_info.value.issues
        assert issue.entry == "test_db"
        assert "is marked test_only=true" in issue.message
        assert "is not marked test_only=true" not in issue.message
        assert capsys.readouterr().err == ""


class DemoConfig(PackageConfigBase):
    """Stand-in package: a required database, an opt-in test database, an
    opt-in non-test database, and a plain extra field. Exercises
    PackageConfigBase.run_configure end to end."""

    tool_name: ClassVar[str] = "demo_tool"
    cdm_db: Annotated[str, RefTo(CDMDatabaseConfig)] = "cdm_db"
    test_cdm_db: Annotated[str | None, RefTo(CDMDatabaseConfig, is_test=True)] = None
    secondary_db: Annotated[str | None, RefTo(CDMDatabaseConfig)] = None
    backend: str = "default_backend"


def _echo_default(text, default="", **kwargs):
    """typer.prompt stand-in: always accept whatever default was offered."""
    return default


def _prompt_sqlite_defaults(text, default="", **kwargs):
    """typer.prompt stand-in: supplies a valid sqlite dialect/database_name
    for a freshly-created ConnectionConfig's two required-in-combination
    fields, echoes every other field's offered default.
    """
    if text.startswith("dialect"):
        return "sqlite"
    if text.startswith("database_name"):
        return ":memory:"
    return default


class TestRunConfigurePackage:
    def test_non_interactive_uses_given_names(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
            ),
        )
        DemoConfig.run_configure({"cdm_db": "cdm_db", "backend": "custom"}, interactive=False)
        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"]["cdm_db"] == "cdm_db"
        assert config.tools["demo_tool"]["backend"] == "custom"

    def test_save_failure_is_rendered_without_traceback(self, isolated_config, monkeypatch, capsys):
        import oa_configurator.io as io_module

        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
            ),
        )

        def fail_save(config, **kwargs):
            raise OSError("disk unavailable")

        monkeypatch.setattr(io_module, "save_stack_config", fail_save)

        with pytest.raises(typer.Exit):
            DemoConfig.run_configure({"cdm_db": "cdm_db"}, interactive=False)

        captured = capsys.readouterr()
        assert "Could not save configuration" in captured.err
        assert "disk unavailable" in captured.err
        assert "Traceback" not in captured.err

    def test_invalid_package_values_do_not_change_file(self, isolated_config, capsys):
        class PortConfig(PackageConfigBase):
            tool_name: ClassVar[str] = "port_tool"
            port: int = Field(default=8000, ge=1, le=65535)

        _seed(
            isolated_config,
            StackConfig.for_session(tools={"port_tool": {"port": 8000}}),
        )
        original = isolated_config.read_bytes()

        with pytest.raises(typer.Exit):
            PortConfig.run_configure({"port": "999999"}, interactive=False)

        captured = capsys.readouterr()
        assert "Invalid [tools.port_tool]" in captured.err
        assert captured.err.count("Invalid [tools.port_tool]") == 1
        assert "Saved [tools.port_tool]" not in captured.out
        assert isolated_config.read_bytes() == original

    def test_validated_package_values_are_normalized_before_save(self, isolated_config):
        class PortConfig(PackageConfigBase):
            tool_name: ClassVar[str] = "port_tool"
            port: int = Field(default=8000, ge=1, le=65535)

        _seed(isolated_config, StackConfig.for_session())

        PortConfig.run_configure({"port": "9000"}, interactive=False)

        config = load_stack_config(isolated_config)
        assert config.tools["port_tool"]["port"] == 9000
        assert isinstance(config.tools["port_tool"]["port"], int)

    def test_interactive_creates_database_and_connection_recursively(
        self, isolated_config, monkeypatch
    ):
        monkeypatch.setattr(cli.typer, "prompt", _prompt_sqlite_defaults)
        monkeypatch.setattr(
            cli.typer, "confirm", lambda *a, **k: False
        )  # decline both optional databases
        _seed(isolated_config, StackConfig.for_session())

        DemoConfig.run_configure({}, interactive=True)

        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"] == {
            "cdm_db": "cdm_db",
            "backend": "default_backend",
            "_unset": ["secondary_db", "test_cdm_db"],
        }
        assert "cdm_db" in config.databases
        database = config.databases["cdm_db"]
        assert isinstance(database, CDMDatabaseConfig)
        assert database.connection in config.connections
        assert database.cdm_schema is None
        # vocab_connection is optional, so it is never auto-created
        assert database.vocab_connection is None

    def test_interactive_declines_optional_non_test_database(self, isolated_config, monkeypatch):
        """A plain Optional RefTo field (is_test=False) gets the same
        'Configure this?' skip prompt as a test field; declining leaves it
        unset rather than resolving/creating an entry."""
        monkeypatch.setattr(cli.typer, "prompt", _prompt_sqlite_defaults)
        monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: False)
        _seed(isolated_config, StackConfig.for_session())

        DemoConfig.run_configure({}, interactive=True)

        config = load_stack_config(isolated_config)
        assert "secondary_db" not in config.tools.get("demo_tool", {})

    def test_interactive_opts_into_optional_non_test_database(self, isolated_config, monkeypatch):
        """Accepting the skip prompt for a non-test Optional RefTo field
        resolves it through the normal RefTo flow, with no test_only
        requirement, unlike the test-database path: it happily reuses
        cdm_db (created earlier in the same run) via the offered default."""
        monkeypatch.setattr(cli.typer, "prompt", _prompt_sqlite_defaults)

        def confirm(text, *a, **k):
            return text == "Configure secondary_db?"

        monkeypatch.setattr(cli.typer, "confirm", confirm)
        _seed(isolated_config, StackConfig.for_session())

        DemoConfig.run_configure({}, interactive=True)

        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"]["secondary_db"] == "cdm_db"
        conn_name = config.databases["cdm_db"].connection
        assert config.connections[conn_name].test_only is False

    def test_interactive_opts_into_test_database(self, isolated_config, monkeypatch):
        # Give the second-ever host prompt (the test database's) a distinct
        # value, so it doesn't collide with the production one. Both would
        # otherwise get identical blank host/port/database_name and trip the
        # DANGER collision check, correctly, just not what this test is about.
        seen: dict[str, int] = {}

        def prompt(text, default="", **kwargs):
            seen[text] = seen.get(text, 0) + 1
            if text.startswith("host ") and seen[text] == 2:
                return "test-host"
            return _prompt_sqlite_defaults(text, default, **kwargs)

        monkeypatch.setattr(cli.typer, "prompt", prompt)
        # accept the test database, decline the unrelated non-test optional one
        monkeypatch.setattr(
            cli.typer, "confirm", lambda text, *a, **k: text == "Configure test_cdm_db?"
        )
        _seed(isolated_config, StackConfig.for_session())

        DemoConfig.run_configure({}, interactive=True)

        config = load_stack_config(isolated_config)
        test_name = config.tools["demo_tool"]["test_cdm_db"]
        assert test_name in config.databases
        test_conn_name = config.databases[test_name].connection
        assert config.connections[test_conn_name].test_only is True

    def test_interactive_reconfigure_reprompts_with_stored_default(
        self, isolated_config, monkeypatch
    ):
        """A field that's already configured must be offered for change, not
        silently reused. The prompt default should be the stored value,
        and a different answer should actually change it."""
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
            ),
        )
        DemoConfig.run_configure({"cdm_db": "cdm_db", "backend": "first_value"}, interactive=False)

        seen_labels: list[str] = []

        def prompt(text, default="", **kwargs):
            seen_labels.append(text)
            return "second_value" if text.startswith("backend") else default

        monkeypatch.setattr(cli.typer, "prompt", prompt)
        monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: False)

        DemoConfig.run_configure({}, interactive=True)

        assert any(label.endswith("[Enter = first_value]") for label in seen_labels)
        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"]["backend"] == "second_value"

    def test_interactive_reconfigure_reprompts_refto_field_with_stored_default(
        self, isolated_config, monkeypatch
    ):
        """Same as above but for a RefTo field: _resolve_ref must be offered
        the stored database name as its suggested default, not skipped."""
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
            ),
        )
        DemoConfig.run_configure({"cdm_db": "cdm_db", "backend": "x"}, interactive=False)

        seen_defaults: dict[str, str] = {}

        def prompt(text, default="", **kwargs):
            seen_defaults[text] = default
            return default

        monkeypatch.setattr(cli.typer, "prompt", prompt)
        monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: False)

        DemoConfig.run_configure({}, interactive=True)

        assert seen_defaults["  Point to an existing entry, 'new' to create one"] == "cdm_db"
        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"]["cdm_db"] == "cdm_db"

    @pytest.mark.parametrize(("answer", "expected"), [("", "main"), ("None", None)])
    def test_reference_field_enter_keeps_and_none_unsets(
        self, isolated_config, monkeypatch, answer, expected
    ):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={
                    "cdm_db": CDMDatabaseConfig(connection="db"),
                    "main": CDMDatabaseConfig(connection="db"),
                },
                tools={"demo_tool": {"secondary_db": "main"}},
            ),
        )

        references: list[str] = []

        def prompt(text, default="", **kwargs):
            if text.startswith("  Point"):
                references.append(text)
                if len(references) == 2:  # cdm_db is asked first, then secondary_db
                    return answer or default
            return default

        monkeypatch.setattr(cli.typer, "prompt", prompt)
        monkeypatch.setattr(cli.typer, "confirm", lambda *a, **k: False)

        DemoConfig.run_configure({}, interactive=True)

        config = load_stack_config(isolated_config)
        assert config.tools.get("demo_tool", {}).get("secondary_db") == expected

    def test_non_interactive_one_shot_creates_database_and_connection(self, isolated_config):
        """--set-style nested flags create the whole reference chain (a new
        connection, and the database pointing at it) in one non-interactive
        call, restoring the old one-shot Docker Compose workflow."""
        _seed(isolated_config, StackConfig.for_session())

        DemoConfig.run_configure(
            {
                "backend": "custom",
                "cdm_db": {
                    "connection": {
                        "dialect": Dialect.SQLITE,
                        "database_name": ":memory:",
                    },
                },
            },
            interactive=False,
        )

        config = load_stack_config(isolated_config)
        cdm_db_name = config.tools["demo_tool"]["cdm_db"]
        assert cdm_db_name in config.databases
        conn_name = config.databases[cdm_db_name].connection
        conn_db = config.databases[cdm_db_name]
        assert isinstance(conn_db, CDMDatabaseConfig)
        assert config.connections[conn_name].dialect == Dialect.SQLITE
        assert conn_db.cdm_schema is None

    def test_non_interactive_one_shot_missing_required_nested_field_fails(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())

        with pytest.raises(typer.Exit):
            DemoConfig.run_configure(
                {"cdm_db": {"cdm_schema": "omop"}},  # missing connection.dialect etc.
                interactive=False,
            )


class TestParseSetFlags:
    def test_flat_key(self):
        assert cli._parse_set_flags(("backend=custom",)) == {"backend": "custom"}

    def test_nested_key(self):
        assert cli._parse_set_flags(("cdm_db.dialect=sqlite", "cdm_db.host=db")) == {
            "cdm_db": {"dialect": Dialect.SQLITE, "host": "db"}
        }

    def test_deeply_nested_key(self):
        assert cli._parse_set_flags(("cdm_db.connection.dialect=sqlite",)) == {
            "cdm_db": {"connection": {"dialect": Dialect.SQLITE}}
        }

    def test_missing_equals_raises(self):
        with pytest.raises(typer.BadParameter):
            cli._parse_set_flags(("cdm_db.dialect",))

    def test_path_conflict_raises(self):
        with pytest.raises(typer.BadParameter):
            cli._parse_set_flags(("cdm_db=name", "cdm_db.dialect=sqlite"))


class TestConfigureSetFlag:
    """Full CLI dispatch (not just PackageConfigBase.run_configure directly)
    for the --set flag, via a faked entry point. Proves --set is actually
    wired through Click/Typer parsing, not just the underlying resolution."""

    def test_set_flag_creates_nested_entry_via_full_cli(self, isolated_config, monkeypatch):
        class FakeEP:
            name = "demo_tool"

            def load(self):
                return DemoConfig

        monkeypatch.setattr(cli, "package_entry_points", lambda: [FakeEP()])
        result = runner.invoke(
            cli.app,
            [
                "configure",
                "demo_tool",
                "--backend",
                "custom",
                "--set",
                "cdm_db.connection.dialect=sqlite",
                "--set",
                "cdm_db.connection.database_name=:memory:",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"]["backend"] == "custom"
        cdm_db_name = config.tools["demo_tool"]["cdm_db"]
        assert cdm_db_name in config.databases
        conn_name = config.databases[cdm_db_name].connection
        assert config.connections[conn_name].dialect == Dialect.SQLITE

    def test_help_prints_options_and_exits_cleanly(self, isolated_config, monkeypatch):
        class FakeEP:
            name = "demo_tool"

            def load(self):
                return DemoConfig

        monkeypatch.setattr(cli, "package_entry_points", lambda: [FakeEP()])
        result = runner.invoke(cli.app, ["configure", "demo_tool", "--help"])
        assert result.exit_code == 0, result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "--cdm-db" in result.output
        assert "--set" in result.output

    def test_defaults_flag_writes_every_default_without_prompting(
        self, isolated_config, monkeypatch
    ):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
                tools={"demo_tool": {"backend": "stored"}},
            ),
        )

        class FakeEP:
            name = "demo_tool"

            def load(self):
                return DemoConfig

        monkeypatch.setattr(cli, "package_entry_points", lambda: [FakeEP()])
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: pytest.fail("prompted"))
        result = runner.invoke(cli.app, ["configure", "demo_tool", "--defaults"])
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.tools["demo_tool"] == {
            "backend": "stored",
            "cdm_db": "cdm_db",
            "_unset": ["secondary_db", "test_cdm_db"],
        }

    def test_set_flag_clashing_with_same_field_flag_fails(self, isolated_config, monkeypatch):
        """--cdm-db and --set cdm_db.* both target the cdm_db field: must be
        rejected, not have --set silently win and edit/create the wrong
        (default-named) entry while the flag's chosen entry is untouched."""
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "prod": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="localhost",
                        database_name="prod",
                    )
                },
                databases={
                    "cdm_db_prod": CDMDatabaseConfig(connection="prod", cdm_schema="prod_omop")
                },
            ),
        )

        class FakeEP:
            name = "demo_tool"

            def load(self):
                return DemoConfig

        monkeypatch.setattr(cli, "package_entry_points", lambda: [FakeEP()])
        result = runner.invoke(
            cli.app,
            [
                "configure",
                "demo_tool",
                "--cdm-db",
                "cdm_db_prod",
                "--set",
                "cdm_db.cdm_schema=analytics",
            ],
        )
        assert result.exit_code != 0
        assert "cdm_db" in result.output
        config = load_stack_config(isolated_config)
        config_cdm_db = config.databases["cdm_db_prod"]
        assert isinstance(config_cdm_db, CDMDatabaseConfig)
        assert config_cdm_db.cdm_schema == "prod_omop"
        assert "cdm_db" not in config.databases
        assert "demo_tool" not in config.tools

    def test_set_flag_typo_in_subfield_fails_instead_of_silent_no_op(
        self, isolated_config, monkeypatch
    ):
        """cdm_db.cdm_shema (typo for cdm_schema) must be rejected, not
        silently dropped while the rest of the entry still saves."""

        class FakeEP:
            name = "demo_tool"

            def load(self):
                return DemoConfig

        monkeypatch.setattr(cli, "package_entry_points", lambda: [FakeEP()])
        result = runner.invoke(
            cli.app,
            [
                "configure",
                "demo_tool",
                "--backend",
                "custom",
                "--set",
                "cdm_db.connection.dialect=sqlite",
                "--set",
                "cdm_db.connection.database_name=:memory:",
                "--set",
                "cdm_db.cdm_shema=omop",
            ],
        )
        assert result.exit_code != 0
        assert "cdm_shema" in result.output


class TestModelsList:
    def test_empty(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(cli.app, ["models", "list"])
        assert result.exit_code == 0
        assert "No models configured" in result.output

    def test_lists_configured_models(self, isolated_config, monkeypatch):
        monkeypatch.setenv(
            "COLUMNS", "300"
        )  # avoid rich truncating columns under CliRunner's default width
        _seed(
            isolated_config,
            StackConfig.for_session(
                providers={"p": ProviderConfig(provider="ollama")},
                models={
                    "nomic-embed": ModelConfig(
                        provider="p",
                        model="nomic-embed-text",
                        embedding_dim=768,
                        embeddings=True,
                        document_prefix="search_document: ",
                    )
                },
            ),
        )
        result = runner.invoke(cli.app, ["models", "list"])
        assert result.exit_code == 0
        assert "nomic-embed" in result.output
        assert "768" in result.output


class TestVectorStoresAdd:
    def test_non_interactive_creates_vector_store(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "emb": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"emb_db": GenericDatabaseConfig(connection="emb")},
            ),
        )
        result = runner.invoke(
            cli.app,
            [
                "vector-stores",
                "add",
                "vs",
                "--backend-type",
                "pgvector",
                "--database",
                "emb_db",
            ],
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.vector_stores["vs"].backend_type == "pgvector"
        assert config.vector_stores["vs"].database == "emb_db"

    def test_non_interactive_missing_required_field_fails(self, isolated_config):
        result = runner.invoke(
            cli.app, ["vector-stores", "add", "vs", "--backend-type", "pgvector"]
        )
        assert result.exit_code != 0
        assert not isolated_config.exists()

    def test_unknown_database_reference_fails(self, isolated_config):
        result = runner.invoke(
            cli.app,
            [
                "vector-stores",
                "add",
                "vs",
                "--backend-type",
                "pgvector",
                "--database",
                "does-not-exist",
            ],
        )
        assert result.exit_code != 0
        assert not isolated_config.exists()

    def test_update_existing_vector_store(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "emb": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"emb_db": GenericDatabaseConfig(connection="emb")},
                vector_stores={
                    "vs": VectorStoreConfig(backend_type="sqlitevec", database="emb_db")
                },
            ),
        )
        result = runner.invoke(
            cli.app, ["vector-stores", "add", "vs", "--backend-type", "pgvector"]
        )
        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.vector_stores["vs"].backend_type == "pgvector"
        assert config.vector_stores["vs"].database == "emb_db"


class TestVectorStoresList:
    def test_no_config_file(self, isolated_config):
        result = runner.invoke(cli.app, ["vector-stores", "list"])
        assert result.exit_code != 0

    def test_empty(self, isolated_config):
        _seed(isolated_config, StackConfig.for_session())
        result = runner.invoke(cli.app, ["vector-stores", "list"])
        assert result.exit_code == 0
        assert "No vector_stores configured" in result.output

    def test_lists_configured_vector_stores(self, isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "emb": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"emb_db": GenericDatabaseConfig(connection="emb")},
                vector_stores={"vs": VectorStoreConfig(backend_type="pgvector", database="emb_db")},
            ),
        )
        result = runner.invoke(cli.app, ["vector-stores", "list"])
        assert result.exit_code == 0
        assert "vs" in result.output
        assert "pgvector" in result.output


class TestCleanupTestDatabases:
    def test_preview_filters_to_test_only_postgres_connections(self, isolated_config, monkeypatch):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "prod": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="db",
                        database_name="prod",
                    ),
                    "test": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="db",
                        database_name="test_db",
                        test_only=True,
                    ),
                    "sqlite_test": ConnectionConfig(
                        dialect=Dialect.SQLITE,
                        database_name=":memory:",
                        test_only=True,
                    ),
                }
            ),
        )
        dropped: list[str] = []
        monkeypatch.setattr(
            PostgresTestStrategy,
            "drop_test_database",
            lambda self, connection: dropped.append(connection.url) or True,
        )

        result = runner.invoke(cli.app, ["cleanup-test-databases"])

        assert result.exit_code == 0, result.output
        assert "test_db" in result.output
        assert "prod" not in result.output
        assert "Preview only" in result.output
        assert dropped == []

    def test_confirm_drops_selected_connection(self, isolated_config, monkeypatch):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "test": ConnectionConfig(
                        dialect=Dialect.POSTGRESQL + "+psycopg",
                        host="db",
                        database_name="test_db",
                        test_only=True,
                    )
                }
            ),
        )
        dropped: list[str] = []
        monkeypatch.setattr(
            PostgresTestStrategy,
            "drop_test_database",
            lambda self, connection: dropped.append(connection.url) or True,
        )

        result = runner.invoke(cli.app, ["cleanup-test-databases", "--confirm"])

        assert result.exit_code == 0, result.output
        assert len(dropped) == 1
        assert "test_db" in dropped[0]
        assert "dropped" in result.output


class TestExitOnConfigIssues:
    """The CLI layer renders structured issues and exits with status 1."""

    def test_test_only_mismatch_renders_danger_and_exits(self, monkeypatch, capsys):
        monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "test_db")
        config = StackConfig.for_session(
            connections={
                "test_conn": ConnectionConfig(
                    dialect=Dialect.SQLITE, database_name=":memory:", test_only=True
                )
            },
            databases={"test_db": CDMDatabaseConfig(connection="test_conn")},
        )
        with pytest.raises(typer.Exit) as exc_info, _exit_on_config_issues():
            _resolve_ref(
                "cdm_db",
                FieldInfo(description="d"),
                CDMDatabaseConfig,
                config,
                default_name="test_db",
            )
        assert exc_info.value.exit_code == 1
        err = capsys.readouterr().err
        assert "DANGER" in err
        assert "is marked test_only=true" in err

    def test_missing_required_renders_set_hint_for_dotted_path(self, capsys):
        from oa_configurator.resolver import _check_missing_required

        with pytest.raises(typer.Exit), _exit_on_config_issues():
            _check_missing_required(
                ["cdm_db.connection", "port"], non_interactive=True, package="my_tool"
            )
        err = capsys.readouterr().err
        assert "tool 'my_tool'" in err
        assert "--set cdm_db.connection=<value>" in err
        assert "--port" in err

    def test_invalid_nested_field_renders_set_hint(self, capsys):
        issue = ConfigIssue(
            IssueCode.INVALID_ENTRY,
            "must be an integer",
            schema="ConnectionConfig",
            field_path="cdm_db.connection.port",
        )
        with pytest.raises(typer.Exit), _exit_on_config_issues():
            raise ConfigIssuesError("invalid", [issue])
        err = capsys.readouterr().err
        assert "--set cdm_db.connection.port: must be an integer" in err

    def test_entry_level_issues_name_the_section_and_entry(self, isolated_config, monkeypatch):
        from oa_configurator.cli_support import _add_entry

        seen: list[tuple[ConfigIssue, ...]] = []
        monkeypatch.setattr("oa_configurator.cli_support._render_issues", seen.append)

        with pytest.raises(typer.Exit):
            _add_entry(ConnectionConfig, "conn", {"nope": "x"})

        (issue,) = seen[0]
        assert issue.code is IssueCode.UNKNOWN_FIELD
        assert (issue.section, issue.entry) == ("connections", "conn")

    def test_unrelated_exceptions_pass_through(self):
        with pytest.raises(ValueError, match="boom"), _exit_on_config_issues():
            raise ValueError("boom")


class TestConfigureKeepsUnknownKeys:
    def test_configure_keeps_unrecognised_keys_and_names_them(self, isolated_config, capsys):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
                tools={"demo_tool": {"legacy": "x", "api_secret": _CANARY}},
            ),
        )
        DemoConfig.run_configure({"cdm_db": "cdm_db", "backend": "b"}, interactive=False)
        output = capsys.readouterr().out
        section = load_stack_config(isolated_config).tools["demo_tool"]
        assert section["legacy"] == "x"
        assert section["api_secret"] == _CANARY
        assert "legacy" in output
        assert _CANARY not in output


class TestPrune:
    @pytest.fixture
    def seeded(self, isolated_config, monkeypatch):
        monkeypatch.setattr(
            cli, "discover_package_configs", lambda: ({"demo_tool": DemoConfig}, ())
        )
        _seed(
            isolated_config,
            StackConfig.for_session(
                tools={"demo_tool": {"backend": "b", "legacy": "x", "api_secret": _CANARY}}
            ),
        )
        return isolated_config

    def test_lists_without_changing_the_file(self, seeded):
        before = seeded.read_bytes()
        result = runner.invoke(cli.app, ["prune"])
        assert result.exit_code == 0, result.output
        assert "legacy" in result.output
        assert "api_secret" in result.output
        assert _CANARY not in result.output
        assert seeded.read_bytes() == before

    def test_apply_removes_the_keys(self, seeded):
        result = runner.invoke(cli.app, ["prune", "--apply"])
        assert result.exit_code == 0, result.output
        assert load_stack_config(seeded).tools["demo_tool"] == {"backend": "b"}

    def test_apply_refuses_to_overwrite_a_concurrent_change(self, seeded, monkeypatch):
        prune_report = cli.prune_unknown_keys

        def prune_then_other_writer(*args, **kwargs):
            report = prune_report(*args, **kwargs)
            _seed(
                seeded,
                StackConfig.for_session(
                    tools={"demo_tool": {"backend": "b", "legacy": "x", "newer": "y"}}
                ),
            )
            return report

        monkeypatch.setattr(cli, "prune_unknown_keys", prune_then_other_writer)

        result = runner.invoke(cli.app, ["prune", "--apply"])

        assert result.exit_code == 1
        assert "Could not save configuration" in result.output
        assert "changed after it was read" in result.output
        assert load_stack_config(seeded).tools["demo_tool"]["newer"] == "y"

    def test_nothing_to_prune(self, isolated_config, monkeypatch):
        monkeypatch.setattr(
            cli, "discover_package_configs", lambda: ({"demo_tool": DemoConfig}, ())
        )
        _seed(isolated_config, StackConfig.for_session(tools={"demo_tool": {"backend": "b"}}))
        result = runner.invoke(cli.app, ["prune", "--apply"])
        assert result.exit_code == 0
        assert "Nothing to prune" in result.output


class _FakeEP:
    """An entry point whose class is only imported when it is loaded."""

    def __init__(self, name, value, target=None, error=None):
        self.name = name
        self.value = value
        self._target = target
        self._error = error

    def load(self):
        if self._error is not None:
            raise self._error
        return self._target


@pytest.fixture
def entry_points(monkeypatch):
    """Install the given entry points for ``configure`` and its refusals."""
    from oa_configurator import cli_support

    def install(*eps):
        for module in (cli, cli_support):
            monkeypatch.setattr(module, "package_entry_points", lambda: list(eps))

    return install


class TestConfigureEntryPoints:
    """``configure <name>`` imports only the entry point called ``<name>``."""

    def test_a_broken_plugin_does_not_stop_configuring_another_package(
        self, isolated_config, entry_points
    ):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "db": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="db")},
            ),
        )
        entry_points(
            _FakeEP("broken_tool", "broken:Config", error=RuntimeError("boom")),
            _FakeEP("demo_tool", "demo:DemoConfig", DemoConfig),
        )

        result = runner.invoke(
            cli.app, ["configure", "demo_tool", "--cdm-db", "cdm_db", "--backend", "custom"]
        )

        assert result.exit_code == 0, result.output
        assert load_stack_config(isolated_config).tools["demo_tool"]["backend"] == "custom"

    def test_a_broken_package_that_is_being_configured_still_fails(
        self, isolated_config, entry_points
    ):
        _seed(isolated_config, StackConfig.for_session())
        entry_points(_FakeEP("broken_tool", "broken:Config", error=RuntimeError("boom")))

        result = runner.invoke(cli.app, ["configure", "broken_tool"])

        assert result.exit_code != 0
        assert isinstance(result.exception, RuntimeError)

    def test_an_entry_point_named_differently_from_its_tool_is_refused(
        self, isolated_config, entry_points
    ):
        _seed(isolated_config, StackConfig.for_session())
        entry_points(_FakeEP("other_name", "demo:DemoConfig", DemoConfig))
        before = isolated_config.read_bytes()

        result = runner.invoke(cli.app, ["configure", "other_name", "--backend", "custom"])

        assert result.exit_code == 1
        assert "other_name" in result.output
        assert "demo_tool" in result.output
        assert isolated_config.read_bytes() == before

    def test_a_name_registered_twice_names_both_packages_and_changes_nothing(
        self, isolated_config, entry_points
    ):
        _seed(isolated_config, StackConfig.for_session())
        entry_points(
            _FakeEP("demo_tool", "pkg_a.config:DemoConfig", DemoConfig),
            _FakeEP("demo_tool", "pkg_b.config:DemoConfig", DemoConfig),
        )
        before = isolated_config.read_bytes()

        result = runner.invoke(cli.app, ["configure", "demo_tool", "--backend", "custom"])

        assert result.exit_code == 1
        assert "pkg_a.config:DemoConfig" in result.output
        assert "pkg_b.config:DemoConfig" in result.output
        assert isolated_config.read_bytes() == before


class TestDuplicateToolName:
    """Two packages registering one tool name make that section ambiguous."""

    def test_prune_leaves_the_ambiguous_section_untouched(self, isolated_config, monkeypatch):
        from oa_configurator.references import DiscoveryProblem, DiscoveryProblemKind

        problem = DiscoveryProblem(
            DiscoveryProblemKind.DUPLICATE_NAME,
            "demo_tool",
            "pkg_a.config.DemoConfig, pkg_b.config.DemoConfig",
        )
        monkeypatch.setattr(cli, "discover_package_configs", lambda: ({}, (problem,)))
        _seed(
            isolated_config,
            StackConfig.for_session(tools={"demo_tool": {"backend": "b", "legacy": "x"}}),
        )
        before = isolated_config.read_bytes()

        result = runner.invoke(cli.app, ["prune", "--apply"])

        assert result.exit_code == 0, result.output
        assert "duplicate_name" in result.output
        assert "Nothing to prune" in result.output
        assert isolated_config.read_bytes() == before


class TestPruneWithABrokenPlugin:
    def test_prune_reports_the_plugin_and_leaves_its_section_untouched(
        self, isolated_config, monkeypatch
    ):
        from oa_configurator import references

        monkeypatch.setattr(
            references,
            "package_entry_points",
            lambda: [_FakeEP("broken_tool", "broken:Config", error=RuntimeError("boom"))],
        )
        _seed(
            isolated_config,
            StackConfig.for_session(tools={"broken_tool": {"anything": 1}}),
        )
        before = isolated_config.read_bytes()

        result = runner.invoke(cli.app, ["prune", "--apply"])

        assert result.exit_code == 0, result.output
        assert "broken_tool" in result.output
        assert "broken_import" in result.output
        assert "RuntimeError" in result.output
        assert "boom" not in result.output
        assert isolated_config.read_bytes() == before


class TestStaleDraft:
    """A CLI edit built from an older read must not overwrite a newer save."""

    @staticmethod
    def _other_writer(isolated_config):
        _seed(
            isolated_config,
            StackConfig.for_session(
                connections={
                    "someone_else": ConnectionConfig(
                        dialect=Dialect.SQLITE, database_name=":memory:"
                    )
                },
                databases={"cdm_db": CDMDatabaseConfig(connection="someone_else")},
            ),
        )

    def test_add_entry_refuses_to_overwrite_a_concurrent_change(self, isolated_config, monkeypatch):
        from oa_configurator import cli_support

        self._other_writer(isolated_config)
        resolve = cli_support._resolve_named_entry

        def resolve_then_other_writer(*args, **kwargs):
            entry = resolve(*args, **kwargs)
            _seed(
                isolated_config,
                StackConfig.for_session(
                    connections={
                        "newer": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                    }
                ),
            )
            return entry

        monkeypatch.setattr(cli_support, "_resolve_named_entry", resolve_then_other_writer)

        result = runner.invoke(
            cli.app,
            ["connections", "add", "mine", "--dialect", "sqlite", "--database-name", ":memory:"],
        )

        assert result.exit_code == 1
        assert "Could not save configuration" in result.output
        assert "changed after it was read" in result.output
        assert list(load_stack_config(isolated_config).connections) == ["newer"]

    def test_run_configure_refuses_to_overwrite_a_concurrent_change(
        self, isolated_config, monkeypatch, capsys
    ):
        self._other_writer(isolated_config)
        resolve_fields = DemoConfig.resolve_fields

        def resolve_then_other_writer(config, **kwargs):
            extra = resolve_fields(config, **kwargs)
            _seed(
                isolated_config,
                StackConfig.for_session(
                    connections={
                        "newer": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                    }
                ),
            )
            return extra

        monkeypatch.setattr(DemoConfig, "resolve_fields", resolve_then_other_writer)

        with pytest.raises(typer.Exit):
            DemoConfig.run_configure({"cdm_db": "cdm_db"}, interactive=False)

        assert "changed after it was read" in capsys.readouterr().err
        assert list(load_stack_config(isolated_config).connections) == ["newer"]

    def test_add_entry_on_a_missing_file_refuses_if_the_file_appears(
        self, isolated_config, monkeypatch
    ):
        from oa_configurator import cli_support

        resolve = cli_support._resolve_named_entry

        def resolve_then_other_writer(*args, **kwargs):
            entry = resolve(*args, **kwargs)
            self._other_writer(isolated_config)
            return entry

        monkeypatch.setattr(cli_support, "_resolve_named_entry", resolve_then_other_writer)

        result = runner.invoke(
            cli.app,
            ["connections", "add", "mine", "--dialect", "sqlite", "--database-name", ":memory:"],
        )

        assert result.exit_code == 1
        assert list(load_stack_config(isolated_config).connections) == ["someone_else"]


_PASSWORD = "clone-canary-pw"


def _two_connection_stack(**extra) -> StackConfig:
    return StackConfig.for_session(
        connections={
            "c1": ConnectionConfig(
                dialect=Dialect.SQLITE, database_name="a.db", password=_PASSWORD
            ),
            "c2": ConnectionConfig(dialect=Dialect.SQLITE, database_name="b.db"),
        },
        databases={"cdm_db": CDMDatabaseConfig(connection="c1")},
        providers={
            "p": ProviderConfig(provider="ollama"),
            "spare": ProviderConfig(provider="ollama"),
        },
        **extra,
    )


@pytest.fixture
def known_packages(monkeypatch):
    """Make package discovery deterministic: only DemoConfig is usable."""
    monkeypatch.setattr(
        cli_support, "discover_package_configs", lambda: ({"demo_tool": DemoConfig}, ())
    )


class TestClone:
    def test_connection_clone_with_flags_keeps_the_source_and_copies_the_rest(
        self, isolated_config
    ):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(
            cli.app, ["connections", "clone", "c1", "c3", "--database-name", "c.db"]
        )

        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.connections["c1"].database_name == "a.db"
        assert config.connections["c3"].database_name == "c.db"
        assert config.connections["c3"].password == _PASSWORD
        assert _PASSWORD not in result.output

    def test_cdm_database_clone_onto_another_connection(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(
            cli.app, ["databases", "clone", "cdm", "cdm_db", "cdm_two", "--connection", "c2"]
        )

        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.databases["cdm_two"].connection == "c2"
        assert config.databases["cdm_db"].connection == "c1"

    def test_clone_rejected_by_validation_writes_nothing(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())
        before = isolated_config.read_bytes()

        result = runner.invoke(
            cli.app, ["databases", "clone", "cdm", "cdm_db", "cdm_bad", "--connection", "c1"]
        )

        assert result.exit_code == 1
        output = " ".join(result.output.split())
        assert "would be invalid" in output
        assert "cannot share a schema" in output
        assert isolated_config.read_bytes() == before

    def test_add_rejected_by_validation_lists_the_problem_and_writes_nothing(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())
        before = isolated_config.read_bytes()

        result = runner.invoke(
            cli.app, ["databases", "add", "cdm", "cdm_bad", "--connection", "c1"]
        )

        assert result.exit_code == 1
        output = " ".join(result.output.split())
        assert "would make the config invalid" in output
        assert "cannot share a schema" in output
        assert isolated_config.read_bytes() == before

    def test_clone_to_a_missing_connection_names_the_remedy(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())
        before = isolated_config.read_bytes()

        result = runner.invoke(
            cli.app, ["databases", "clone", "cdm", "cdm_db", "cdm_x", "--connection", "ghost"]
        )

        assert result.exit_code == 1
        assert "Unknown connection" in result.output
        assert isolated_config.read_bytes() == before

    def test_clone_command_for_the_wrong_kind_is_refused(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["databases", "clone", "generic", "cdm_db", "other"])

        assert result.exit_code == 1
        assert "not a GenericDatabaseConfig" in " ".join(result.output.split())

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["connections", "clone", "nope", "x"], "No connection named 'nope'"),
            (["connections", "clone", "c1", "c2"], "already exists"),
        ],
    )
    def test_missing_source_and_taken_name_are_refused(self, isolated_config, args, message):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, args)

        assert result.exit_code == 1
        assert message in result.output

    def test_interactive_clone_offers_the_source_values_as_defaults(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["providers", "clone", "p", "p2"], input="\n\n\n")

        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.providers["p2"] == config.providers["p"]


@pytest.mark.usefixtures("known_packages")
class TestStaleRead:
    """clone, delete and tools remove refuse to overwrite a newer save."""

    @pytest.mark.parametrize(
        ("argv", "planner", "tools"),
        [
            (["connections", "clone", "c1", "c3", "--database-name", "c.db"], "clone_entry", {}),
            (["providers", "delete", "spare", "--yes"], "delete_entry", {}),
            (
                ["tools", "remove", "stale_pkg", "--yes"],
                "remove_tool_section",
                {"stale_pkg": {"x": 1}},
            ),
        ],
    )
    def test_command_refuses_to_overwrite_a_concurrent_change(
        self, isolated_config, monkeypatch, argv, planner, tools
    ):
        _seed(isolated_config, _two_connection_stack(tools=tools))
        plan = getattr(cli_support, planner)

        def plan_then_other_writer(*args, **kwargs):
            planned = plan(*args, **kwargs)
            _seed(
                isolated_config,
                StackConfig.for_session(
                    connections={
                        "newer": ConnectionConfig(dialect=Dialect.SQLITE, database_name=":memory:")
                    }
                ),
            )
            return planned

        monkeypatch.setattr(cli_support, planner, plan_then_other_writer)

        result = runner.invoke(cli.app, argv)

        assert result.exit_code == 1
        assert "changed after it was read" in result.output
        assert list(load_stack_config(isolated_config).connections) == ["newer"]


class TestStoredSecretsAreNotEchoed:
    def test_updating_an_entry_interactively_keeps_the_password_without_showing_it(
        self, isolated_config
    ):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["connections", "add", "c1"], input="\n" * 7)

        assert result.exit_code == 0, result.output
        assert _PASSWORD not in result.output
        assert load_stack_config(isolated_config).connections["c1"].password == _PASSWORD

    def test_cloning_a_connection_interactively_keeps_the_password_without_showing_it(
        self, isolated_config
    ):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(
            cli.app, ["connections", "clone", "c1", "c3"], input="\n\n\n\n\nc.db\n\n"
        )

        assert result.exit_code == 0, result.output
        assert _PASSWORD not in result.output
        assert load_stack_config(isolated_config).connections["c3"].password == _PASSWORD


class TestCloneWithNewReference:
    def test_new_connection_starts_from_the_one_the_source_points_at(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())
        # connection: new, name, then the connection's seven prompts, then the three schemas
        prompts = "new\nc3\n\n\n\n\n\nc.db\n\n\n\n\n"

        result = runner.invoke(
            cli.app, ["databases", "clone", "cdm", "cdm_db", "cdm_new"], input=prompts
        )

        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.databases["cdm_new"].connection == "c3"
        assert config.connections["c3"].dialect == "sqlite"
        assert config.connections["c3"].database_name == "c.db"
        assert config.connections["c3"].password == _PASSWORD
        assert _PASSWORD not in result.output

    def test_add_still_starts_a_new_connection_from_blank_prompts(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())
        prompts = "new\nc3\nsqlite\n\n\n\n\nc.db\n\n\n\n\n"

        result = runner.invoke(cli.app, ["databases", "add", "cdm", "cdm_db"], input=prompts)

        assert result.exit_code == 0, result.output
        config = load_stack_config(isolated_config)
        assert config.connections["c3"].password is None


class TestDelete:
    def test_unreferenced_entry_is_deleted_with_yes(self, isolated_config, known_packages):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["providers", "delete", "spare", "--yes"])

        assert result.exit_code == 0, result.output
        assert list(load_stack_config(isolated_config).providers) == ["p"]

    def test_declining_the_prompt_keeps_the_entry(self, isolated_config, known_packages):
        _seed(isolated_config, _two_connection_stack())
        before = isolated_config.read_bytes()

        result = runner.invoke(cli.app, ["providers", "delete", "spare"], input="n\n")

        assert result.exit_code == 1
        assert isolated_config.read_bytes() == before

    def test_accepting_the_prompt_deletes_the_entry(self, isolated_config, known_packages):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["providers", "delete", "spare"], input="y\n")

        assert result.exit_code == 0, result.output
        assert "spare" not in load_stack_config(isolated_config).providers

    def test_referenced_entry_is_refused_with_the_referencing_fields(
        self, isolated_config, known_packages
    ):
        _seed(isolated_config, _two_connection_stack())
        before = isolated_config.read_bytes()

        result = runner.invoke(cli.app, ["connections", "delete", "c1", "--yes"])

        assert result.exit_code == 1
        assert "databases.cdm_db.connection" in result.output
        assert isolated_config.read_bytes() == before

    def test_unusable_tool_package_blocks_delete_and_explains_the_remedy(
        self, isolated_config, monkeypatch
    ):
        _seed(isolated_config, _two_connection_stack(tools={"stale_pkg": {"x": 1}}))
        from oa_configurator.references import DiscoveryProblem, DiscoveryProblemKind

        monkeypatch.setattr(
            cli_support,
            "discover_package_configs",
            lambda: (
                {},
                (DiscoveryProblem(DiscoveryProblemKind.BROKEN_IMPORT, "stale_pkg", "ImportError"),),
            ),
        )

        result = runner.invoke(cli.app, ["providers", "delete", "spare", "--yes"])

        assert result.exit_code == 1
        assert "[tools.stale_pkg]" in result.output
        assert "ImportError" in result.output
        assert "omop-config tools remove" in result.output
        assert "spare" in load_stack_config(isolated_config).providers

    def test_missing_config_file_is_reported(self, isolated_config, known_packages):
        result = runner.invoke(cli.app, ["providers", "delete", "p", "--yes"])

        assert result.exit_code == 1
        assert "Config file not found" in result.output


class TestTools:
    def test_list_shows_whether_each_package_is_available(self, isolated_config, known_packages):
        _seed(
            isolated_config,
            _two_connection_stack(tools={"demo_tool": {"backend": "x"}, "stale_pkg": {"x": 1}}),
        )

        result = runner.invoke(cli.app, ["tools", "list"])

        assert result.exit_code == 0, result.output
        assert "demo_tool" in result.output
        assert "installed" in result.output
        assert "stale_pkg" in result.output
        assert "not available" in result.output

    def test_list_with_no_tool_sections(self, isolated_config, known_packages):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["tools", "list"])

        assert "No tool sections configured" in result.output

    def test_remove_deletes_a_section_for_a_missing_package(self, isolated_config):
        _seed(isolated_config, _two_connection_stack(tools={"stale_pkg": {"x": 1}}))

        result = runner.invoke(cli.app, ["tools", "remove", "stale_pkg", "--yes"])

        assert result.exit_code == 0, result.output
        assert load_stack_config(isolated_config).tools == {}

    def test_declining_the_prompt_keeps_the_section(self, isolated_config):
        _seed(isolated_config, _two_connection_stack(tools={"stale_pkg": {"x": 1}}))

        result = runner.invoke(cli.app, ["tools", "remove", "stale_pkg"], input="n\n")

        assert result.exit_code == 1
        assert "stale_pkg" in load_stack_config(isolated_config).tools

    def test_unknown_section_is_refused(self, isolated_config):
        _seed(isolated_config, _two_connection_stack())

        result = runner.invoke(cli.app, ["tools", "remove", "nope", "--yes"])

        assert result.exit_code == 1
        assert "No tool section named 'nope'" in result.output

    def test_removing_the_stale_section_unblocks_delete(self, isolated_config, known_packages):
        _seed(isolated_config, _two_connection_stack(tools={"stale_pkg": {"x": 1}}))
        assert runner.invoke(cli.app, ["providers", "delete", "spare", "--yes"]).exit_code == 1

        runner.invoke(cli.app, ["tools", "remove", "stale_pkg", "--yes"])
        result = runner.invoke(cli.app, ["providers", "delete", "spare", "--yes"])

        assert result.exit_code == 0, result.output
        assert "spare" not in load_stack_config(isolated_config).providers
