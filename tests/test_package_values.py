"""Stored values, defaults and unknown keys in a package's ``[tools.*]`` section."""

from __future__ import annotations

from typing import ClassVar

import pytest
import typer
from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field

from oa_configurator import (
    ConfigurationError,
    ConnectionConfig,
    PackageConfigBase,
    Resolver,
    StackConfig,
    plan_configure,
    prune_unknown_keys,
)
from oa_configurator.sensitive import Secret

_SECRET = "canary-9a3e17-do-not-render"


class ValuesConfig(PackageConfigBase):
    tool_name: ClassVar[str] = "values_tool"
    port: int = 8000
    host: str | None = "localhost"
    verbose: bool = False
    token: Secret = None


def _stack(**section: object) -> StackConfig:
    return StackConfig.for_session(tools={"values_tool": dict(section)})


_DEFAULTS = {"port": 8000, "host": "localhost", "verbose": False, "_unset": ["token"]}


class TestEveryValueIsStored:
    def test_empty_plan_stores_every_default(self):
        planned = plan_configure(ValuesConfig, StackConfig.for_session(), {})
        assert planned.tools["values_tool"] == _DEFAULTS

    def test_stored_value_is_kept_and_the_rest_defaulted(self):
        planned = plan_configure(ValuesConfig, _stack(port=9000), {})
        assert planned.tools["values_tool"] == {**_DEFAULTS, "port": 9000}

    def test_supplied_value_is_normalized(self):
        planned = plan_configure(ValuesConfig, StackConfig.for_session(), {"port": "9001"})
        assert planned.tools["values_tool"]["port"] == 9001

    def test_none_removes_the_key_and_lists_the_field_as_unset(self):
        config = _stack(host="db", token=_SECRET)
        ValuesConfig.commit_section(config, {"host": None, "token": None})
        assert config.tools["values_tool"] == {
            "port": 8000,
            "verbose": False,
            "_unset": ["host", "token"],
        }

    def test_a_field_set_to_none_is_not_defaulted_again(self):
        config = _stack(port=1, verbose=True, _unset=["host", "token"])
        ValuesConfig.commit_section(config, {"port": 2})
        assert config.tools["values_tool"] == {
            "port": 2,
            "verbose": True,
            "_unset": ["host", "token"],
        }


class TestReading:
    """A package reads what is stored, never its class defaults."""

    def test_an_unconfigured_section_is_an_error(self):
        with pytest.raises(ConfigurationError, match="missing port, host, verbose, token") as exc:
            Resolver(StackConfig.for_session()).resolve_package_config(ValuesConfig)
        assert "omop-config configure values_tool" in str(exc.value)

    def test_a_field_listed_as_unset_is_none(self):
        config = _stack(port=1, verbose=True, _unset=["host", "token"])
        resolved = Resolver(config).resolve_package_config(ValuesConfig)
        assert resolved.host is None

    def test_a_field_added_after_configure_is_an_error(self):
        config = _stack(port=1, verbose=True, _unset=["token"])
        with pytest.raises(ConfigurationError, match=r"(?s)missing host.*--defaults"):
            Resolver(config).resolve_package_config(ValuesConfig)

    def test_a_configured_section_reads_the_written_defaults(self):
        planned = plan_configure(ValuesConfig, StackConfig.for_session(), {})
        resolved = Resolver(planned).resolve_package_config(ValuesConfig)
        assert (resolved.port, resolved.host) == (8000, "localhost")


class TestUnknownKeysArePreserved:
    def test_unknown_keys_survive_and_are_reported(self):
        config = _stack(port=9000, legacy="x", api_secret=_SECRET)
        planned = plan_configure(ValuesConfig, config, {"host": "db"})
        assert planned.tools["values_tool"] == {
            **_DEFAULTS,
            "api_secret": _SECRET,
            "legacy": "x",
            "host": "db",
            "port": 9000,
        }
        assert ValuesConfig.unknown_keys(planned) == ("api_secret", "legacy")

    def test_input_stack_is_unchanged(self):
        config = _stack(legacy="x")
        plan_configure(ValuesConfig, config, {"port": 1})
        assert config.tools["values_tool"] == {"legacy": "x"}

    def test_no_unknown_keys_reports_none(self):
        assert ValuesConfig.unknown_keys(_stack(port=1)) == ()

    def test_a_class_accepting_extra_keys_has_no_unknown_keys(self):
        class ExtraAllowConfig(PackageConfigBase):
            model_config = ConfigDict(extra="allow")
            tool_name: ClassVar[str] = "extra_allow_tool"
            port: int = 8000

        config = StackConfig.for_session(tools={"extra_allow_tool": {"flavour": "x"}})
        assert ExtraAllowConfig.unknown_keys(config) == ()
        planned = plan_configure(ExtraAllowConfig, config, {"port": 1})
        assert planned.tools["extra_allow_tool"] == {"flavour": "x", "port": 1}


class Llm(BaseModel):
    enabled: bool = False
    provider: str = "ollama"


class NestedConfig(PackageConfigBase):
    tool_name: ClassVar[str] = "nested_tool"
    port: int = 8000
    llm: Llm = Llm()


def _nested_stack(**section: object) -> StackConfig:
    return StackConfig.for_session(tools={"nested_tool": dict(section)})


class TestNestedTables:
    """A nested model field is its own table, and keys inside it are handled like top-level ones."""

    def test_defaults_are_written_as_a_table(self):
        planned = plan_configure(NestedConfig, StackConfig.for_session(), {})
        assert planned.tools["nested_tool"] == {
            "port": 8000,
            "llm": {"enabled": False, "provider": "ollama"},
        }

    def test_an_unknown_nested_key_is_kept_and_reported(self):
        config = _nested_stack(llm={"enabled": True, "old_key": 1}, legacy="x")
        planned = plan_configure(NestedConfig, config, {})
        assert planned.tools["nested_tool"]["llm"] == {
            "enabled": True,
            "old_key": 1,
            "provider": "ollama",
        }
        assert NestedConfig.unknown_keys(planned) == ("legacy", "llm.old_key")

    def test_prune_removes_an_unknown_nested_key(self):
        config = _nested_stack(port=1, llm={"enabled": True, "old_key": 1})
        report = prune_unknown_keys(config, [NestedConfig])
        assert report.config.tools["nested_tool"] == {"port": 1, "llm": {"enabled": True}}
        assert report.removed == {"nested_tool": ("llm.old_key",)}

    def test_a_nested_field_is_not_prompted(self, monkeypatch):
        seen: list[str] = []
        monkeypatch.setattr(typer, "prompt", lambda text, default="", **kw: seen.append(text) or "")
        NestedConfig.resolve_fields(StackConfig.for_session(), set_dict={}, interactive=True)
        assert not any(text.startswith("llm") for text in seen)


class TestPrune:
    def test_removes_only_unknown_keys(self):
        config = _stack(port=9000, legacy="x", api_secret=_SECRET)
        report = prune_unknown_keys(config, [ValuesConfig])
        assert report.config.tools["values_tool"] == {"port": 9000}
        assert report.removed == {"values_tool": ("api_secret", "legacy")}
        assert _SECRET not in repr(report)

    def test_input_is_unchanged(self):
        config = _stack(legacy="x")
        prune_unknown_keys(config, [ValuesConfig])
        assert config.tools["values_tool"] == {"legacy": "x"}

    def test_sections_without_a_class_are_left_alone(self):
        config = StackConfig.for_session(tools={"other": {"anything": 1}})
        report = prune_unknown_keys(config, [ValuesConfig])
        assert report.config.tools == {"other": {"anything": 1}}
        assert report.removed == {}

    def test_clean_stack_reports_nothing(self):
        report = prune_unknown_keys(_stack(port=1), [ValuesConfig])
        assert report.removed == {}


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")
class TestInvalidStackIsReportedWithoutValues:
    @pytest.fixture
    def broken(self) -> StackConfig:
        config = _stack(legacy="x")
        config.connections["bad"] = ConnectionConfig.model_construct(
            dialect="postgresql+psycopg", host="h", port=_SECRET, database_name="d"
        )
        return config

    def test_plan_raises_a_configuration_error(self, broken):
        with pytest.raises(ConfigurationError) as exc_info:
            plan_configure(ValuesConfig, broken, {})

        assert "connections.bad.port" in str(exc_info.value)
        assert _SECRET not in str(exc_info.value)

    def test_prune_raises_a_configuration_error(self, broken):
        with pytest.raises(ConfigurationError) as exc_info:
            prune_unknown_keys(broken, [ValuesConfig])

        assert "connections.bad.port" in str(exc_info.value)
        assert _SECRET not in str(exc_info.value)


class TestPrompts:
    """Enter keeps the stored value or takes the default; None unsets an optional field."""

    @staticmethod
    def _answer(monkeypatch, answers: dict[str, str]) -> list[str]:
        seen: list[str] = []

        def prompt(text, default="", **kwargs):
            seen.append(text)
            for name, answer in answers.items():
                if text.startswith(name):
                    return answer
            return default

        monkeypatch.setattr(typer, "prompt", prompt)
        return seen

    def _resolve(self, config: StackConfig | None = None) -> dict:
        return ValuesConfig.resolve_fields(
            config or StackConfig.for_session(), set_dict={}, interactive=True
        )

    def test_enter_on_unset_fields_saves_the_defaults(self, monkeypatch):
        self._answer(monkeypatch, {})
        config = StackConfig.for_session()
        ValuesConfig.commit_section(config, self._resolve(config))
        assert config.tools["values_tool"] == _DEFAULTS

    def test_enter_keeps_a_stored_value(self, monkeypatch):
        self._answer(monkeypatch, {})
        config = _stack(host="db", verbose=True)
        assert self._resolve(config) == {}
        ValuesConfig.commit_section(config, {})
        assert config.tools["values_tool"] == {
            "port": 8000,
            "host": "db",
            "verbose": True,
            "_unset": ["token"],
        }

    def test_label_names_what_enter_leaves_in_effect(self, monkeypatch):
        seen = self._answer(monkeypatch, {})
        self._resolve(_stack(host="db"))
        assert any(
            t.startswith("host") and t.endswith("[Enter = db, type None to unset]") for t in seen
        )
        assert any(t.startswith("port") and t.endswith("[Enter = 8000]") for t in seen)

    def test_unset_hint_is_shown_only_for_a_field_that_admits_none(self, monkeypatch):
        seen = self._answer(monkeypatch, {})
        self._resolve(_stack(port=1, verbose=True))
        assert not any("unset" in t for t in seen if t.startswith(("port", "verbose")))

    def test_sensitive_value_is_not_shown(self, monkeypatch):
        seen = self._answer(monkeypatch, {})
        self._resolve(_stack(token=_SECRET))
        assert not any(_SECRET in t for t in seen)
        assert any(
            t.startswith("token") and t.endswith("[Enter = keep, type None to unset]") for t in seen
        )

    def test_sensitive_input_is_hidden(self, monkeypatch):
        hidden: dict[str, bool] = {}

        def prompt(text, default="", hide_input=False, **kwargs):
            hidden[text.split()[0]] = hide_input
            return default

        monkeypatch.setattr(typer, "prompt", prompt)
        self._resolve()
        assert hidden == {"port": False, "host": False, "verbose": False, "token": True}

    @pytest.mark.parametrize(("answer", "expected"), [("y", True), ("n", False)])
    def test_bool_answer_is_stored(self, monkeypatch, answer, expected):
        self._answer(monkeypatch, {"verbose": answer})
        assert self._resolve()["verbose"] is expected

    @pytest.mark.parametrize("refused", ["maybe", "None"])
    def test_bool_asks_again_on_an_invalid_answer(self, monkeypatch, refused):
        replies = iter([refused, "y"])
        monkeypatch.setattr(
            typer,
            "prompt",
            lambda text, default="", **kw: next(replies) if text.startswith("verbose") else default,
        )
        assert self._resolve()["verbose"] is True

    def test_typing_none_unsets_an_optional_field(self, monkeypatch):
        self._answer(monkeypatch, {"host": "None"})
        config = _stack(host="db", port=9000)
        assert self._resolve(config) == {"host": None}
        ValuesConfig.commit_section(config, self._resolve(config))
        assert config.tools["values_tool"] == {
            "port": 9000,
            "verbose": False,
            "_unset": ["host", "token"],
        }

    def test_enter_keeps_a_field_set_to_none(self, monkeypatch):
        seen = self._answer(monkeypatch, {})
        config = _stack(port=9000, verbose=False, _unset=["host", "token"])
        assert self._resolve(config) == {}
        assert any(label.startswith("host") and "[Enter = None]" in label for label in seen)


class TestAliasesAreRefused:
    @pytest.mark.parametrize(
        "declared",
        [
            Field(10, alias="batch"),
            Field(10, validation_alias=AliasChoices("batch_size", "batch")),
            Field(10, validation_alias=AliasPath("options", "batch")),
        ],
    )
    def test_an_aliased_field_fails_at_class_definition(self, declared):
        with pytest.raises(TypeError, match="declares aliases on batch_size"):

            class AliasedConfig(PackageConfigBase):
                tool_name: ClassVar[str] = "aliased_tool"
                batch_size: int = declared
