"""Root config model: StackConfig, validated against the RefTo markers of its entries.

The concrete per-domain schemas (ConnectionConfig/DatabaseConfig,
ProviderConfig/ModelConfig) live under :mod:`oa_configurator.domains`.
This module is the one place that needs to know about all of them at once,
to build the root :class:`StackConfig`. The reference helpers live in
:mod:`oa_configurator.references` and are importable from here too.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, get_args

from pydantic import ConfigDict, Field, PrivateAttr, model_validator

from .domains.llm.schema import ModelConfig, ProviderConfig
from .domains.resources.schema import (
    ConnectionConfig,
    DatabaseEntry,
)
from .domains.vector_stores.schema import VectorStoreConfig
from .logging_config import LoggingConfig
from .references import (
    Sectioned,
    # Re-exported so `from oa_configurator.stack_config import UnknownRefTarget` and the forward helpers keep working.
    UnknownRefTarget,  # noqa: F401
    mismatched_kind_refs,  # noqa: F401
    unresolved_refs,  # noqa: F401
)
from .sensitive import SecretSafeBaseModel
from .stack_validation import validate_stack

logger = logging.getLogger(__name__)


def _entry_classes(annotation: Any) -> set[type[Sectioned]]:
    """Every :class:`Sectioned` entry class mentioned in a field annotation."""
    if isinstance(annotation, type):
        return {annotation} if issubclass(annotation, Sectioned) else set()
    return set().union(*(_entry_classes(arg) for arg in get_args(annotation)))


class StackConfig(SecretSafeBaseModel):
    """Root model for ~/.config/omop/config.toml.

    Holds the entire OMOP stack configuration in one object: named
    connections, logical databases, and per-package tool sections. Loaded
    from disk by :func:`~oa_configurator.loader.load_stack_config`;
    constructed in memory via :meth:`for_session` for tests and scripts,
    with no file I/O.
    """

    model_config = ConfigDict(extra="forbid")

    connections: dict[str, ConnectionConfig] = Field(
        default_factory=dict,
        description="Named physical connections (server address, credentials, target database).",
    )
    databases: dict[str, DatabaseEntry] = Field(
        default_factory=dict,
        description="Named databases (generic or CDM/vocab/results bundles), keyed by kind.",
    )
    providers: dict[str, ProviderConfig] = Field(
        default_factory=dict,
        description="Named LLM/embedding provider connections.",
    )
    models: dict[str, ModelConfig] = Field(
        default_factory=dict,
        description="Named, concretely-configured models, each served through a provider.",
    )
    vector_stores: dict[str, VectorStoreConfig] = Field(
        default_factory=dict,
        description="Named vector-store backend configurations, referenced by embedding-capable packages.",
    )
    tools: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Per-package [tools.<name>] sections, keyed by tool_name.",
    )
    logging: LoggingConfig = Field(
        default_factory=LoggingConfig,
        description="Logging configuration. Optional; defaults to WARNING level with no handler.",
    )
    _loaded_path: Path | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def validate_references(self) -> StackConfig:
        """Reject entries that cannot coexist, through :func:`~oa_configurator.stack_validation.validate_stack`."""
        validate_stack(self)
        return self

    @classmethod
    def for_session(
        cls,
        *,
        connections: dict[str, ConnectionConfig] | None = None,
        databases: Mapping[str, DatabaseEntry] | None = None,
        providers: dict[str, ProviderConfig] | None = None,
        models: dict[str, ModelConfig] | None = None,
        vector_stores: dict[str, VectorStoreConfig] | None = None,
        tools: dict[str, dict[str, Any]] | None = None,
    ) -> StackConfig:
        """Build a config in memory without a TOML file.

        Intended for tests and scripts. Cross-references are validated at
        construction time, same as for file-loaded configs.

        Parameters
        ----------
        connections : dict[str, ConnectionConfig], optional
            Connection entries, keyed by name.
        databases : Mapping[str, DatabaseEntry], optional
            Database entries, keyed by name. ``Mapping``, not ``dict``, so a
            caller can pass just one concrete kind, for example
            ``dict[str, GenericDatabaseConfig]``, without a dict-invariance error.
        providers : dict[str, ProviderConfig], optional
            Provider entries, keyed by name.
        models : dict[str, ModelConfig], optional
            Model entries, keyed by name.
        vector_stores : dict[str, VectorStoreConfig], optional
            Vector-store entries, keyed by name.
        tools : dict[str, dict[str, Any]], optional
            Per-package ``[tools.<name>]`` sections, keyed by tool name.
        """
        return cls(
            connections=connections or {},
            databases=databases or {},
            providers=providers or {},
            models=models or {},
            vector_stores=vector_stores or {},
            tools=tools or {},
        )

    @classmethod
    def entry_sections(cls) -> tuple[str, ...]:
        """Names of the fields that hold named entries, in declaration order."""
        return tuple(
            name for name, info in cls.model_fields.items() if _entry_classes(info.annotation)
        )

    def bind_loaded_path(self, path: Path) -> None:
        """Record the path of the TOML file this config was loaded from."""
        self._loaded_path = path.expanduser().resolve()

    @property
    def loaded_path(self) -> Path | None:
        """Path of the TOML file this config was loaded from, if any."""
        return self._loaded_path

    def connection_names(self) -> tuple[str, ...]:
        """Return a sorted tuple of configured connection names."""
        return tuple(sorted(self.connections))

    def database_names(self) -> tuple[str, ...]:
        """Return a sorted tuple of configured database names."""
        return tuple(sorted(self.databases))

    def provider_names(self) -> tuple[str, ...]:
        """Return a sorted tuple of configured provider names."""
        return tuple(sorted(self.providers))

    def model_names(self) -> tuple[str, ...]:
        """Return a sorted tuple of configured model names."""
        return tuple(sorted(self.models))

    def vector_store_names(self) -> tuple[str, ...]:
        """Return a sorted tuple of configured vector store names."""
        return tuple(sorted(self.vector_stores))

    def tool_names(self) -> tuple[str, ...]:
        """Return a sorted tuple of configured tool names."""
        return tuple(sorted(self.tools))
