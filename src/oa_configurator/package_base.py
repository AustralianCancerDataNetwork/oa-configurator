"""Base class for per-package configuration sections.

Each package that wants to support ``omop-config configure <name>`` subclasses
:class:`PackageConfigBase`, declares its typed fields, and registers itself via
the ``omop.config`` entry-point group in its ``pyproject.toml``.

Example
-------
In ``<my-package>/config.py``::

    from typing import Annotated, ClassVar

    from oa_configurator import CDMDatabaseConfig, ModelConfig, PackageConfigBase, RefTo

    class MyPackageConfig(PackageConfigBase):
        tool_name: ClassVar[str] = "<my-package>"
        # A field naming an entry in another section. `omop-config configure`
        # offers to reuse an existing one or create it on the spot, recursing
        # into any RefTo fields the target itself has (e.g. a database's own
        # connection). No separate declaration list: the field IS the
        # declaration. Whether the entry ends up shared with another package
        # is simply a matter of both packages' fields resolving to the same
        # name.
        cdm_db: Annotated[str, RefTo(CDMDatabaseConfig)] = "cdm_db"
        embedding_model_name: Annotated[str, RefTo(ModelConfig)] = "embed-default"
        <additional typed fields here>

    config = MyPackageConfig.get_config()

In ``pyproject.toml``::

    [project.entry-points."omop.config"]
    <my-package> = "<my-package>.config:<MyPackageConfig>"
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoints, entry_points
from pathlib import Path
from types import UnionType
from typing import TYPE_CHECKING, Any, ClassVar, Self, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails, PydanticUndefined

from .issues import ConfigIssuesError, ConfigurationError, issue_context, issues_from_errors
from .sensitive import SecretSafeBaseModel, describe_errors, sanitized_errors

if TYPE_CHECKING:
    from .stack_config import StackConfig


ENTRY_POINT_GROUP = "omop.config"
"""Entry-point group in which packages register their :class:`PackageConfigBase`."""


def package_entry_points() -> EntryPoints:
    """Return the entry points of every package registered under ``omop.config``."""
    return entry_points(group=ENTRY_POINT_GROUP)


def _nested_model(info: FieldInfo) -> type[BaseModel] | None:
    """Return the model a field holds as a table, or ``None``.

    The field's type is a model or a union of a model and ``None``. A model
    inside a list or dict does not count.
    """
    annotation = info.annotation
    members = (
        get_args(annotation) if get_origin(annotation) in (Union, UnionType) else (annotation,)
    )
    for member in members:
        if isinstance(member, type) and issubclass(member, BaseModel):
            return member
    return None


def _split_unknown(
    model: type[BaseModel], data: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Split *data* into the keys *model* declares and the dotted paths of the rest.

    Nested tables of model fields are split too. A model that accepts extra
    keys declares every key, and :attr:`PackageConfigBase.unset_key` is
    always declared.
    """
    if model.model_config.get("extra") == "allow":
        return dict(data), []
    known: dict[str, Any] = {}
    unknown: list[str] = []
    for key, value in data.items():
        info = model.model_fields.get(key)
        if key == PackageConfigBase.unset_key:
            known[key] = value
            continue
        if info is None:
            unknown.append(key)
            continue
        nested = _nested_model(info)
        if nested is not None and isinstance(value, Mapping):
            value, inner = _split_unknown(nested, value)
            unknown.extend(f"{key}.{path}" for path in inner)
        known[key] = value
    return known, unknown


def _merge(
    model: type[BaseModel], stored: Mapping[str, Any], update: Mapping[str, Any]
) -> dict[str, Any]:
    """Return *stored* with *update* written over it.

    A ``None`` in *update* removes the key. The nested table of a model field
    is merged the same way, so keys it does not declare are kept.
    """
    merged = dict(stored)
    for key, value in update.items():
        if value is None:
            merged.pop(key, None)
            continue
        info = model.model_fields.get(key)
        nested = _nested_model(info) if info is not None else None
        old = merged.get(key)
        if nested is not None and isinstance(old, Mapping) and isinstance(value, Mapping):
            value = _merge(nested, old, value)
        merged[key] = value
    return merged


class _SanitizedValidationErrorMixin:
    """Shared sanitizing/storage/accessor for exceptions built from a
    pydantic :class:`~pydantic.ValidationError`.

    Both :class:`PackageConfigInvalidError` and
    :class:`StackConfigInvalidError` wrap a validation failure whose
    ``.errors()`` may be pasted into an issue or a CI log: both need the
    input sanitized via :func:`~oa_configurator.sensitive.sanitized_errors`
    before it touches ``self`` or the exception message, and both expose it
    back the same way. Centralising the call means neither ``__init__`` can
    accidentally store or format the raw, un-sanitized errors instead.

    Notes
    -----
    Neither subclass *is* a :class:`~pydantic.ValidationError` as it is not
    subclassable for this purpose. Its ``__new__`` is Rust-backed and always
    requires ``title``/``line_errors``, which a sanitizing constructor has no
    use for.

    """

    _errors: tuple[ErrorDetails, ...]

    def _sanitize(self, validation_error: ValidationError) -> str:
        """Store the sanitized errors on self and return them rendered as text."""
        self._errors = sanitized_errors(validation_error)
        return describe_errors(self._errors)

    def errors(self) -> list[ErrorDetails]:
        """Return locations and messages without rejected input or context."""
        return list(self._errors)


class PackageConfigInvalidError(_SanitizedValidationErrorMixin, ConfigIssuesError):
    """A package section failed its concrete pydantic schema.

    ``issues`` holds one ``INVALID_ENTRY`` issue per error, with a ``None``
    ``field_path`` for model-level validators. :meth:`errors` exposes the same
    sanitized pydantic details without retaining rejected input or validator
    context.
    """

    def __init__(self, tool_name: str, validation_error: ValidationError) -> None:
        self.tool_name = tool_name
        message = f"Invalid [tools.{tool_name}]: " + self._sanitize(validation_error)
        super().__init__(message, issues_from_errors(self._errors, package=tool_name))


class StackConfigInvalidError(_SanitizedValidationErrorMixin, ConfigurationError):
    """The config file parsed as TOML but failed :class:`StackConfig` validation.

    Sibling of :class:`PackageConfigInvalidError`, sharing its sanitising: a
    stack config holds every connection password and API key in the deployment,
    so this is the error most likely to be pasted into an issue or a CI log.
    The message names the file and the offending field paths and nothing else.

    Attributes
    ----------
    path : pathlib.Path
        The file that failed to validate.
    """

    def __init__(self, path: Path, validation_error: ValidationError) -> None:
        self.path = path
        super().__init__(f"Invalid stack config {path}: " + self._sanitize(validation_error))


class PackageConfigBase(SecretSafeBaseModel):
    """Typed view over a package's ``[tools.<tool_name>]`` TOML section.

    Subclass this and declare typed fields for whatever this package needs.
    A field typed ``Annotated[str, RefTo(CDMDatabaseConfig)]`` (or ``RefTo(GenericDatabaseConfig)``/
    ``RefTo(ModelConfig)``/``RefTo(ProviderConfig)``/``RefTo(ConnectionConfig)``) names an entry in that
    section. ``omop-config configure`` resolves it interactively: reuse an
    existing entry, or create one, recursing into any ``RefTo`` fields the
    target itself has (e.g. a database's own connection).
    :meth:`~oa_configurator.Resolver.resolve_package_config` validates that it
    resolves, raising :exc:`ConfigurationError` if not. There is no separate
    "required"/"owned" declaration. The field itself is the declaration,
    and two packages share an entry simply by their fields resolving to the
    same name.

    A field is stored under its own name, so a subclass cannot declare
    aliases. A field set to ``None`` is not stored and is listed under
    ``unset_key`` instead, so a field that is neither stored nor listed is
    one the package added after the section was configured.

    Attributes
    ----------
    tool_name : str
        Key used in ``[tools.<name>]``. Must be set on every subclass.
    extra_logging_namespaces : tuple[str, ...]
        Logger namespaces of transitive dependencies to configure alongside
        this package. The package's own ``tool_name``
        is always included; only list additional roots here, e.g.
        ``("my_extra_package_to_log",)``. Missing namespaces are harmless.
    unset_key : str
        Key of the list of fields set to ``None`` in the section. Field names
        cannot start with an underscore, so it never names a field.
    """

    tool_name: ClassVar[str]
    extra_logging_namespaces: ClassVar[tuple[str, ...]] = ()
    unset_key: ClassVar[str] = "_unset"

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """Refuse a subclass whose fields declare an alias.

        Raises
        ------
        TypeError
            If a field has an ``alias`` or ``validation_alias``.
        """
        super().__pydantic_init_subclass__(**kwargs)
        aliased = [
            name
            for name, info in cls.model_fields.items()
            if info.alias is not None or info.validation_alias is not None
        ]
        if aliased:
            raise TypeError(
                f"{cls.__name__} declares aliases on {', '.join(aliased)}. "
                "A package field is stored under its own name."
            )

    @classmethod
    def get_config(cls) -> Self:
        """Load this package's config from the active stack config file."""
        from .resolver import Resolver

        return Resolver.from_active_config().resolve_package_config(cls)

    @classmethod
    def configure_logging(cls, config=None, *, verbosity: int = 0, console=None) -> None:
        """Configure logging for this package and its declared transitive dependencies."""
        from .logging_config import configure_logging as _configure_logging

        _configure_logging(
            config,
            verbosity=verbosity,
            extra_namespaces=list(cls.extra_logging_namespaces) + [cls.tool_name],
            console=console,
        )

    @classmethod
    def get_engine(cls, database: str, **engine_kwargs: Any) -> Any:
        """Create a SQLAlchemy engine for a database.

        Parameters
        ----------
        database : str
            The database name to resolve, typically read off your own
            resolved config (e.g. ``MyPackageConfig.get_config().cdm_db``).
        **engine_kwargs:
            Forwarded to :meth:`~oa_configurator.resolver.ResolvedDatabase.create_engine`.

        Raises
        ------
        TypeError
            If *database* is a CDM entry. Use ``resolve_database(database).create_engines()``.
        """
        from .resolver import Resolver

        return Resolver.from_active_config().resolve_engine(database, **engine_kwargs)

    @classmethod
    def unknown_keys(cls, config: StackConfig) -> tuple[str, ...]:
        """Return the stored ``[tools.<tool_name>]`` keys that are not fields.

        A key inside the table of a nested model field is named by its dotted
        path, e.g. ``llm.old_key``. A model that accepts extra keys has none.
        """
        _, unknown = _split_unknown(cls, config.tools.get(cls.tool_name, {}))
        return tuple(sorted(unknown))

    @classmethod
    def commit_section(cls, config: StackConfig, changes: Mapping[str, Any]) -> Self:
        """Write *changes* to the stored section and validate.

        A field that is neither stored, set to ``None`` before, nor in
        *changes* takes its default. Every field is then stored in its
        validated form, except that a ``None`` value removes the key and lists
        the field under :attr:`unset_key`. Keys that are not fields are left
        as they are, also inside the table of a nested model field. *config*
        is modified in place.

        Parameters
        ----------
        config : StackConfig
            The stack holding the section.
        changes : Mapping[str, Any]
            New values keyed by field name. ``None`` unsets the field.

        Returns
        -------
        Self
            The validated section.

        Raises
        ------
        ConfigurationError
            If the section fails validation.
        """
        stored = config.tools.get(cls.tool_name, {})
        unset = set(stored.get(cls.unset_key, ()))
        section = _merge(cls, stored, changes)
        for name, info in cls.model_fields.items():
            if name in section or name in changes or name in unset or info.is_required():
                continue
            section[name] = info.get_default(call_default_factory=True, validated_data={})
        config.tools[cls.tool_name] = cls._list_unset(section)
        validated = cls.validate_candidate(config)
        config.tools[cls.tool_name] = cls._list_unset(_merge(cls, section, validated.model_dump()))
        return validated

    @classmethod
    def _list_unset(cls, section: dict[str, Any]) -> dict[str, Any]:
        """Return ``section`` with the fields it does not store listed under :attr:`unset_key`."""
        section.pop(cls.unset_key, None)
        unset = sorted(name for name in cls.model_fields if name not in section)
        return {**section, cls.unset_key: unset} if unset else section

    @classmethod
    def validate_candidate(cls, config: StackConfig) -> Self:
        """Validate this package's section and references in *config*.

        This is the package-aware apply boundary for the otherwise untyped
        ``StackConfig.tools`` mapping. Field and model-validator failures raise
        :class:`PackageConfigInvalidError`; reference failures raise
        :class:`ConfigurationError`. Neither path performs file I/O.
        """
        from .resolver import Resolver

        error: PackageConfigInvalidError | None = None
        try:
            return Resolver(config).resolve_package_config(cls)
        except ValidationError as exc:
            error = PackageConfigInvalidError(cls.tool_name, exc)
        assert error is not None
        raise error from None

    @classmethod
    def resolve_fields(
        cls,
        config: StackConfig,
        *,
        set_dict: dict[str, Any],
        interactive: bool,
    ) -> dict[str, Any]:
        """Return the changes to this package's fields: flag (``--set`` or the
        field's own auto-generated flag), then an interactive prompt,
        recursing into any ``RefTo``-marked field via the generic resolver
        machinery in :mod:`~oa_configurator.resolver`.

        Only flagged values and answered fields are returned. At a prompt,
        Enter keeps the stored value, or the default when nothing is stored,
        and ``None`` returns ``None`` for a field that admits it.

        A ``RefTo``-marked field's ``set_dict`` value may also be a nested
        ``dict`` instead of a plain string, built from repeated
        ``--set field.subfield=value`` CLI flags. Using a nested dict
        creates the target entry from those flags in the same call,
        instead of requiring it to already exist.

        Parameters
        ----------
        config : StackConfig
            The current StackConfig, used to read the stored values.
        set_dict : dict[str, Any]
            Flag values, keyed by field name. Checked first. A value is
            either the field's plain string value, or (for a ``RefTo``
            field only) a nested ``dict`` of the target's own field values.
        interactive : bool
            Whether to prompt for fields not covered by set_dict.

        Returns
        -------
        dict[str, Any]
            New values keyed by field name. ``None`` unsets the field.

        Raises
        ------
        ConfigIssuesError
            If resolution fails; ``issues`` holds the structured problems.
            Nothing is printed.
        """
        with issue_context(package=cls.tool_name):
            return cls._resolve_field_values(config, set_dict=set_dict, interactive=interactive)

    @classmethod
    def _resolve_field_values(
        cls,
        config: StackConfig,
        *,
        set_dict: dict[str, Any],
        interactive: bool,
    ) -> dict[str, Any]:
        """Resolve every field of this package; see :meth:`resolve_fields`."""
        import typer
        from rich.console import Console

        from .resolver import (
            _check_missing_required,
            _check_unrecognized_keys,
            _is_flag_settable,
            _nested_ref,
            _prompt_field,
            _Reply,
            _resolve_nested_flag_value,
            _resolve_ref,
        )

        console = Console()

        _check_unrecognized_keys(cls.tool_name, set_dict, cls.model_fields.keys())

        section = config.tools.get(cls.tool_name, {})
        unset = set(section.get(cls.unset_key, ()))

        extra: dict[str, Any] = {}
        missing_required: list[str] = []
        for field_name, info in cls.model_fields.items():
            nested = _nested_ref(info)
            stored = section.get(field_name)
            raw_set = set_dict.get(field_name)

            if isinstance(raw_set, dict) and nested is not None:
                is_test = nested.is_test
                resolved_name = _resolve_nested_flag_value(
                    field_name,
                    info,
                    nested,
                    raw_set,
                    config,
                    name_hint=field_name,
                    is_test=is_test,
                    missing_required=missing_required,
                )
                if resolved_name is not None:
                    extra[field_name] = resolved_name
            elif field_name in set_dict:
                extra[field_name] = set_dict[field_name]
            elif not interactive or not _is_flag_settable(info):
                continue
            elif nested is not None:
                is_test = nested.is_test
                if stored is None and info.default is None:
                    if is_test:
                        console.print("\n[dim]─── Test database (optional) ───[/dim]")
                        console.print(
                            "[yellow]⚠[/yellow]  Test databases are used by the test suite, which runs"
                            " DROP SCHEMA CASCADE on every run.\n"
                            "   Point to a [bold]dedicated test_only connection[/bold], never to real data."
                        )
                    else:
                        desc = info.description or ""
                        console.print(
                            f"\n[dim]─── {field_name} (optional){f': {desc}' if desc else ''} ───[/dim]"
                        )
                    if not typer.confirm(f"Configure {field_name}?", default=False):
                        continue
                default_name = (
                    stored
                    if stored is not None
                    else (
                        str(info.default)
                        if info.default not in (None, PydanticUndefined)
                        else field_name
                    )
                )
                resolved = _resolve_ref(
                    field_name,
                    info,
                    nested.target,
                    config,
                    default_name=default_name,
                    is_test=is_test,
                )
                extra[field_name] = None if resolved is _Reply.UNSET else resolved
            else:
                answer = _prompt_field(
                    field_name, info, _Reply.UNSET if field_name in unset else stored
                )
                if answer is _Reply.UNSET:
                    extra[field_name] = None
                elif answer is not _Reply.KEEP:
                    extra[field_name] = answer

        _check_missing_required(
            missing_required, non_interactive=not interactive, package=cls.tool_name
        )
        return extra

    @classmethod
    def run_configure(cls, set_dict: dict[str, Any], *, interactive: bool) -> None:
        """Run the configure flow for this package: resolve every one of its
        own fields (see :meth:`resolve_fields`) and save to the active
        stack config file.
        """
        from rich.console import Console

        from .cli_support import _exit_on_config_issues, _load_draft, _save_stack_config_or_exit
        from .loader import active_config_path

        console = Console()

        config, revision = _load_draft()

        tool_name = cls.tool_name
        console.print(f"\n[bold]Configuring [cyan]{tool_name}[/cyan][/bold]")
        console.print(f"[dim]TOML section: \\[tools.{tool_name}][/dim]")

        with _exit_on_config_issues():
            extra = cls.resolve_fields(config, set_dict=set_dict, interactive=interactive)

        unknown = cls.unknown_keys(config)
        try:
            cls.commit_section(config, extra)
        except ConfigurationError as exc:
            import typer
            from rich.markup import escape

            Console(stderr=True).print(
                f"[red bold]Configuration rejected:[/red bold] {escape(str(exc))}"
            )
            raise typer.Exit(1) from exc

        _save_stack_config_or_exit(config, expected_revision=revision)
        console.print(
            f"\n[green]✓[/green] Saved \\[tools.{tool_name}] to [dim]{active_config_path()}[/dim]"
        )
        if unknown:
            console.print(
                f"[yellow]Kept unrecognised keys:[/yellow] {', '.join(unknown)}. "
                "Run 'omop-config prune' to review them."
            )


def plan_configure(
    package_config: type[PackageConfigBase],
    config: StackConfig,
    set_dict: Mapping[str, object],
) -> StackConfig:
    """Return a complete validated package candidate without file I/O.

    Values passed in *set_dict* are written, and every field that is not
    stored takes its default and is written too. Stored keys that are not
    fields are kept; :meth:`PackageConfigBase.unknown_keys` names them.

    The input stack is deep-copied before field resolution, including nested
    ``RefTo`` creation or updates. The returned stack preserves the input's
    ``loaded_path`` as provenance and the caller's stack remains unchanged on
    success and failure. Nothing is printed.

    Raises
    ------
    ConfigIssuesError
        If field resolution fails; ``issues`` holds the structured problems.
    ConfigurationError
        If the assembled candidate fails package or reference validation.
    """
    from .stack_config import StackConfig

    candidate = config.model_copy(deep=True)
    values = package_config.resolve_fields(candidate, set_dict=dict(set_dict), interactive=False)
    package_config.commit_section(candidate, values)

    # Reconstruct the full root after nested resolution so all core section
    # references are checked too, without carrying any accidental shared state.
    planned = StackConfig.model_validate(candidate.model_dump(mode="python"))
    if config.loaded_path is not None:
        planned.bind_loaded_path(config.loaded_path)
    return planned


@dataclass(frozen=True)
class PruneReport:
    """The result of :func:`prune_unknown_keys`.

    Attributes
    ----------
    config : StackConfig
        A validated copy of the stack with the unknown keys removed. Left out
        of the repr because tool sections may hold secrets.
    removed : dict[str, tuple[str, ...]]
        Removed key names per tool name, as :meth:`PackageConfigBase.unknown_keys`
        names them. Values are never reported.
    """

    config: StackConfig = field(repr=False)
    removed: dict[str, tuple[str, ...]]


def prune_unknown_keys(
    config: StackConfig, package_configs: Iterable[type[PackageConfigBase]]
) -> PruneReport:
    """Remove stored keys that the given package classes do not declare.

    Only ``[tools.*]`` sections that have a class in *package_configs* are
    touched, and only keys with no matching field, also inside the table of
    a nested model field. The input is left
    unchanged and nothing is written to disk. A key unknown to this version
    may belong to a newer one that shares the file.
    """
    from .stack_config import StackConfig

    pruned = config.model_copy(deep=True)
    removed: dict[str, tuple[str, ...]] = {}
    for package_config in package_configs:
        known, unknown = _split_unknown(
            package_config, pruned.tools.get(package_config.tool_name, {})
        )
        if not unknown:
            continue
        pruned.tools[package_config.tool_name] = known
        removed[package_config.tool_name] = tuple(sorted(unknown))
    result = StackConfig.model_validate(pruned.model_dump(mode="python"))
    if config.loaded_path is not None:
        result.bind_loaded_path(config.loaded_path)
    return PruneReport(result, removed)
