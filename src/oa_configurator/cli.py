"""CLI for omop-config: initialise, inspect, test connections, configure packages.

Pure aggregator: discovers/dispatches registered packages' `configure`
subcommands and mounts each domain's own `<section> add/list` sub-app
(domains/resources/cli.py, domains/llm/cli.py). Per-package field
resolution/save lives on PackageConfigBase (resolve_fields/run_configure);
the generic recursive resolution engine lives in resolver.py; shared
`<section> add/list` plumbing lives in cli_support.py. This module owns
only discovery/dispatch and the handful of top-level commands
(init/show/verify/export-env).
"""

from __future__ import annotations

import inspect
import logging
import time
from typing import Annotated, Any

import rich
import sqlalchemy as sa
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from sqlalchemy.exc import SQLAlchemyError
from typer.core import TyperGroup

from .cli_support import (
    _build_entry_params,
    _list_tools,
    _refuse_unusable_entry_point,
    _remove_tool,
    _save_stack_config_or_exit,
)
from .domains.llm.cli import models_app, providers_app
from .domains.resources.cli import connections_app, databases_app
from .domains.resources.rectify import drop_orphan_schema_tables
from .domains.resources.schema import ResolvedCDMDatabase, ResolvedDatabase, Role
from .domains.resources.schema_registry import (
    SchemaDriftError,
    _guard_schema_provenance,
    _list_registry_rows,
    _record_schema_provenance,
    _release_schema_claim,
    physical_schema_of,
)
from .domains.resources.sql import Dialect, connection_key
from .domains.vector_stores.cli import vector_stores_app
from .io import save_stack_config, write_env_file
from .loader import active_config_path, load_stack_config, load_stack_config_with_revision
from .logging_config import configure_logging
from .package_base import (
    ENTRY_POINT_GROUP,
    PackageConfigBase,
    package_entry_points,
    prune_unknown_keys,
)
from .references import discover_package_configs
from .resolver import Resolver
from .stack_config import StackConfig

logger = logging.getLogger(__name__)
app = typer.Typer(name="omop-config", no_args_is_help=True, add_completion=False)
console = Console()
err_console = Console(stderr=True)


# Failures an operator can cause or fix are reported in the UI instead of exception logging
_EXPECTED_ERRORS = (ValueError, RuntimeError, KeyError, OSError, ImportError, SQLAlchemyError)

app.add_typer(connections_app, name="connections")
app.add_typer(databases_app, name="databases")
app.add_typer(providers_app, name="providers")
app.add_typer(models_app, name="models")
app.add_typer(vector_stores_app, name="vector-stores")

tools_app = typer.Typer(
    name="tools",
    no_args_is_help=True,
    help=r"Manage \[tools.<package>] sections.",
)
app.add_typer(tools_app, name="tools")


@tools_app.command("list")
def tools_list() -> None:
    """List configured tool sections and whether their package is available."""
    _list_tools()


@tools_app.command("remove")
def tools_remove(
    name: Annotated[str, typer.Argument(help="Tool section to remove, e.g. 'omop_graph'.")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")] = False,
) -> None:
    r"""Remove a \[tools.<name>] section, including one whose package is not installed."""
    _remove_tool(name, yes)


# ------------------
# Dynamic configure command that discovers packages via entry points and generates a subcommand for each.
# Per-package field resolution/save itself lives on PackageConfigBase
# (resolve_fields/run_configure). This part just discovers and dispatches.
# ------------------


class _DynamicConfigureGroup(TyperGroup):
    def __init__(self, **kwargs):
        kwargs.setdefault("invoke_without_command", True)
        super().__init__(**kwargs)

    def list_commands(self, ctx):
        return sorted(ep.name for ep in package_entry_points())

    def get_command(self, ctx, cmd_name):
        eps = {ep.name: ep for ep in package_entry_points()}
        ep = eps.get(cmd_name)
        return _build_package_command(cmd_name, ep.load()) if ep else None


def _parse_set_flags(raw: tuple[str, ...]) -> dict[str, Any]:
    """Parse repeated ``--set path.to.field=value`` strings into a nested dict.

    A dotted path builds nested dicts, so ``--set cdm_db.dialect=sqlite
    --set cdm_db.host=db`` becomes ``{"cdm_db": {"dialect": "sqlite", "host": "db"}}``.
    Lets a non-interactive ``configure`` call create a brand-new RefTo
    target (e.g. a database and the connection it points at) in the same
    call that points a package's field at it, instead of requiring the
    target to already exist.
    """
    tree: dict[str, Any] = {}
    for item in raw:
        path, sep, value = item.partition("=")
        if not sep or not path:
            raise typer.BadParameter(f"--set value must be path=value, got {item!r}")
        *parents, leaf = path.split(".")
        node = tree
        for part in parents:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise typer.BadParameter(f"--set path conflict at {part!r} in {path!r}")
        node[leaf] = value
    return tree


def _build_package_command(ep_name: str, cls: type[PackageConfigBase]) -> Any:
    """Build the ``configure <ep_name>`` command for one registered package.

    The command is generated through Typer so its ``--help`` and error
    handling use Typer's own exception types.
    """
    entry_params = _build_entry_params(cls)
    entry_names = {p.name for p in entry_params}
    set_param = inspect.Parameter(
        "set_values",
        inspect.Parameter.KEYWORD_ONLY,
        default=(),
        annotation=Annotated[
            list[str] | None,
            typer.Option(
                "--set",
                help=(
                    "Set a nested field non-interactively, e.g. --set cdm_db.dialect=sqlite "
                    "(repeatable). Lets a RefTo field's target be created in this same call "
                    "instead of pointing at an already-existing entry."
                ),
            ),
        ],
    )
    defaults_param = inspect.Parameter(
        "defaults",
        inspect.Parameter.KEYWORD_ONLY,
        default=False,
        annotation=Annotated[
            bool,
            typer.Option(
                "--defaults",
                help="Keep stored values and write defaults for the rest without prompting.",
            ),
        ],
    )
    params = [*entry_params, set_param, defaults_param]

    def callback(**kwargs):
        set_values = kwargs.pop("set_values", None) or ()
        defaults = kwargs.pop("defaults")
        set_dict: dict[str, Any] = {
            k: str(v) for k, v in kwargs.items() if k in entry_names and v is not None
        }
        parsed = _parse_set_flags(tuple(set_values))
        if clash := set(set_dict) & set(parsed):
            raise typer.BadParameter(
                f"--set targets {sorted(clash)}, also given as a flag. Use one or the other."
            )
        set_dict.update(parsed)
        _refuse_unusable_entry_point(ep_name, cls)
        cls.run_configure(set_dict, interactive=not (set_dict or defaults))

    # Typer reads this callback's parameters from __signature__, built per package at runtime.
    callback.__signature__ = inspect.Signature(params)  # ty: ignore[unresolved-attribute]
    callback.__annotations__ = {p.name: p.annotation for p in params}
    command_app = typer.Typer(add_completion=False)
    command_app.command(
        ep_name,
        help=(
            f"Configure {cls.tool_name} settings in config.toml. At a prompt, Enter keeps "
            "the current value or takes the default, and typing None unsets an optional field."
        ),
    )(callback)
    return typer.main.get_command(command_app)


def _list_packages() -> None:
    eps = package_entry_points()
    registered = {ep.name: ep for ep in eps}
    if not registered:
        console.print("[yellow]No packages registered under 'omop.config' entry points.[/yellow]")
        console.print(
            "\nPackages add support in their pyproject.toml:\n"
            f'  [project.entry-points."{ENTRY_POINT_GROUP}"]\n'
            '  my-package = "my-package.config:MyPackageConfig"'
        )
    else:
        console.print("[bold]Registered packages:[/bold]")
        for name in sorted(registered):
            console.print(f"  • {name}")


@app.callback()  # required by Typer to attach global --verbose/-v before any subcommand
def _main(
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            help="Increase log verbosity (-v INFO, -vv DEBUG). Must come before the subcommand name.",
        ),
    ] = 0,
) -> None:
    configure_logging(verbosity=verbose)


@app.command()
def init(
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing config without prompting."),
    ] = False,
) -> None:
    """Create the config file at CONFIG_PATH (default ~/.config/omop/config.toml). Set OA_CONFIG_PATH to write elsewhere. Use 'omop-config configure <pkg>' to populate it."""
    config_path = active_config_path()
    if config_path.exists() and not force:
        overwrite = typer.confirm(
            f"Config already exists at {config_path}. Overwrite?",
            default=False,
        )
        if not overwrite:
            console.print("[yellow]Aborted.[/yellow]")
            raise typer.Exit(0)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    _save_stack_config_or_exit(StackConfig(), save=save_stack_config, expected_revision=None)
    console.print(f"[green]✓[/green] Created [dim]{config_path}[/dim]")

    eps = package_entry_points()
    if eps:
        console.print("\nRun configure for each installed package:")
        for ep in sorted(eps, key=lambda e: e.name):
            console.print(f"  omop-config configure {ep.name}")
    else:
        console.print(
            "\nNo packages registered yet. Install a package that supports oa_configurator."
        )


@app.command()
def show() -> None:
    """Print the resolved configuration as JSON."""
    try:
        config = load_stack_config()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        err_console.print("Run [bold]omop-config init[/bold] to create it.")
        raise typer.Exit(1)
    rich.print_json(config.masked_json(exclude_none=True, indent=2))


@app.command()
def prune(
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Remove the listed keys. Without it nothing is changed."),
    ] = False,
) -> None:
    """List [tools.*] keys that no installed package declares, and remove them with --apply."""
    try:
        config, revision = load_stack_config_with_revision()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        raise typer.Exit(1)

    package_configs, problems = discover_package_configs()
    for problem in problems:
        err_console.print(
            f"[yellow]Skipping {escape(problem.name)}:[/yellow] "
            f"{problem.kind.value} ({escape(problem.detail)})"
        )
    report = prune_unknown_keys(config, package_configs.values())
    if not report.removed:
        console.print("Nothing to prune.")
        return

    for tool_name, keys in sorted(report.removed.items()):
        console.print(f"[bold]\\[tools.{tool_name}][/bold] {', '.join(keys)}")
    if not apply:
        console.print(
            "\n[yellow]Not changed.[/yellow] A key unknown to the installed version may belong "
            "to a newer one sharing this file. Run with --apply to remove them."
        )
        return
    _save_stack_config_or_exit(report.config, expected_revision=revision)
    console.print(f"\n[green]✓[/green] Removed from [dim]{active_config_path()}[/dim]")


@app.command()
def verify() -> None:
    """Test all configured connections and report status."""
    try:
        config = load_stack_config()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        raise typer.Exit(1)

    if not config.connections:
        console.print("[yellow]No connections configured.[/yellow]")
        return

    resolver = Resolver(config)
    table = Table("Connection", "URL", "Status", "Latency")
    all_ok = True

    for name in sorted(config.connections):
        try:
            target = resolver.resolve_connection(name)
        except Exception as exc:
            if not isinstance(exc, _EXPECTED_ERRORS):
                logger.exception("Unexpected error resolving connection %r", name)
            else:
                logger.debug("Failed resolving connection %r: %s", name, exc)
            table.add_row(name, "?", "[red]FAIL[/red]", str(exc)[:60])
            all_ok = False
            continue
        try:
            t0 = time.monotonic()
            engine = target.create_engine()
            with engine.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
            elapsed = (time.monotonic() - t0) * 1000
            table.add_row(name, target.safe_url, "[green]OK[/green]", f"{elapsed:.0f} ms")
        except Exception as exc:
            if not isinstance(exc, _EXPECTED_ERRORS):
                logger.exception("Unexpected error connecting to %r", name)
            else:
                logger.debug("Failed connecting to %r: %s", name, exc)
            table.add_row(name, target.safe_url, "[red]FAIL[/red]", str(exc)[:60])
            all_ok = False

    console.print(table)

    schema_table = Table("Database", "Schema tag", "Schema", "Status", "Detail")
    schema_ok = True
    for db_name in sorted(config.databases):
        try:
            resolved = resolver.resolve_database(db_name)
        except Exception as exc:
            if not isinstance(exc, _EXPECTED_ERRORS):
                logger.exception("Unexpected error resolving database %r", db_name)
            else:
                logger.debug("Failed resolving database %r: %s", db_name, exc)
            schema_table.add_row(db_name, "-", "-", "[red]FAIL[/red]", str(exc)[:60])
            schema_ok = False
            continue
        for schema_tag in resolved.schema_tags():
            schema_ok &= _verify_schema_provenance(
                schema_table, resolved, schema_tag, label=db_name
            )

    for vs_name in sorted(config.vector_stores):
        try:
            resolved_vs = resolver.resolve_vector_store(vs_name)
        except Exception as exc:
            if not isinstance(exc, _EXPECTED_ERRORS):
                logger.exception("Unexpected error resolving vector store %r", vs_name)
            else:
                logger.debug("Failed resolving vector store %r: %s", vs_name, exc)
            schema_table.add_row(vs_name, "-", "-", "[red]FAIL[/red]", str(exc)[:60])
            schema_ok = False
            continue
        schema_ok &= _verify_schema_provenance(
            schema_table, resolved_vs.database, Role.PRIMARY, label=vs_name
        )

    if schema_table.row_count:
        console.print(schema_table)

    _print_registry_rows(resolver, config)

    if not all_ok or not schema_ok:
        raise typer.Exit(1)


def _print_registry_rows(resolver: Resolver, config: StackConfig) -> None:
    """Print every schema_registry row for each configured database's
    physical connection.

    The Role-tag table above only ever shows tags this config itself knows
    about; a package's own custom tag (e.g. omop-emb's "registry",
    orm-loader's "staging") is otherwise invisible to `verify`, and so is
    a stale row left behind by a renamed or removed entry. This is a pure
    read with no drift enforcement of its own -- a custom tag's drift is
    still only enforced at the point its owning package calls
    create_engine() for it.
    """
    rows_table = Table("Database", "Schema tag", "Schema", "Entry", "Owner", "Reserved")
    seen_connection_keys: set[str] = set()
    for db_name in sorted(config.databases):
        try:
            resolved = resolver.resolve_database(db_name)
        except Exception as exc:
            # Already reported as a FAIL row by the schema check above.
            if not isinstance(exc, _EXPECTED_ERRORS):
                logger.exception("Unexpected error resolving database %r", db_name)
            else:
                logger.debug("Failed resolving database %r: %s", db_name, exc)
            continue
        # Bare engines to avoid schema claim registration and drift errors
        roles = (
            (Role.PRIMARY, Role.VOCAB)
            if isinstance(resolved, ResolvedCDMDatabase)
            else (Role.PRIMARY,)
        )
        engines = dict.fromkeys(
            resolved.connection_for_role(role).create_engine() for role in roles
        )
        for engine in engines:
            try:
                with engine.connect() as connection:
                    ck = connection_key(connection.engine.url)
                    if ck in seen_connection_keys:
                        continue
                    seen_connection_keys.add(ck)
                    for row in _list_registry_rows(connection):
                        rows_table.add_row(
                            db_name,
                            row.schema_tag,
                            row.physical_schema or "-",
                            row.database_config_name,
                            row.owner or "-",
                            str(row.reserved),
                        )
            except Exception as exc:
                if isinstance(exc, _EXPECTED_ERRORS):
                    logger.debug("Failed reading registry rows for database %r: %s", db_name, exc)
                else:
                    logger.exception("Unexpected error reading registry rows for %r", db_name)
                continue
            finally:
                engine.dispose()
    if rows_table.row_count:
        console.print(rows_table)


def _verify_schema_provenance(
    table: Table, resolved: ResolvedDatabase, schema_tag: str, *, label: str
) -> bool:
    """Check schema_tag's recorded provenance against its currently-resolved
    physical schema, appending a status row to table.

    Parameters
    ----------
    table : rich.table.Table
        Row appended in place: label, schema_tag, a placeholder schema
        marker ("-" on success, "?" on failure), status, and error detail.
    resolved : ResolvedDatabase
        Database whose schema_tag is being checked.
    schema_tag : str
        Schema tag to verify (a Role value, or "primary" for a vector store).
    label : str
        Row label; the configured database or vector-store name.

    Returns
    -------
    bool
        True if the check passed, False on drift or any other failure.

    Notes
    -----
    Schema registration is performed by ``ResolvedDatabase.create_engine()`` itself.
    This guard only compares the currently-resolved schema against that baseline.
    A separate per-table cross-schema check (does one of this database's own tables
    already exist under some other schema) is separate (see :func:`find_table_in_other_schemas`).
    """
    # Physical split between vocab and primary connection
    connection_role = resolved.route_for_schema_tag(
        schema_tag, vocab=Role.VOCAB, primary=Role.PRIMARY
    )
    try:
        engine = resolved._build_engine(connection_role, register_claims=False)
    except SchemaDriftError as exc:
        table.add_row(
            label, schema_tag, "?", "[red]DRIFT[/red]", f"connection-wide: {str(exc)[:70]}"
        )
        return False
    except Exception as exc:
        if not isinstance(exc, _EXPECTED_ERRORS):
            logger.exception("Unexpected error building engine for %r (%s)", label, schema_tag)
        else:
            logger.debug("Failed building engine for %r (%s): %s", label, schema_tag, exc)
        table.add_row(label, schema_tag, "?", "[red]FAIL[/red]", str(exc)[:60])
        return False
    try:
        with (
            engine.begin() as connection,
            _guard_schema_provenance(
                connection,
                database_config_name=resolved.name,
                test_only=resolved.connection_for_role(connection_role).test_only,
                schema_tag=schema_tag,
                physical_schema=physical_schema_of(connection, schema_tag=schema_tag),
            ),
        ):
            pass
    except SchemaDriftError as exc:
        table.add_row(label, schema_tag, "?", "[red]DRIFT[/red]", str(exc)[:80])
        return False
    except Exception as exc:
        if not isinstance(exc, _EXPECTED_ERRORS):
            logger.exception("Unexpected error in provenance check for %r (%s)", label, schema_tag)
        else:
            logger.debug("Provenance check failed for %r (%s): %s", label, schema_tag, exc)
        table.add_row(label, schema_tag, "?", "[red]FAIL[/red]", str(exc)[:60])
        return False
    finally:
        engine.dispose()
    table.add_row(label, schema_tag, "-", "[green]OK[/green]", "")
    return True


@app.command("acknowledge-schema-migration")
def acknowledge_schema_migration(
    database: Annotated[
        str, typer.Option("--database", help="Name of the [databases.*] entry to acknowledge.")
    ],
    reason: Annotated[
        str,
        typer.Option(
            "--reason",
            help="Free-text justification for this acknowledgment. Mandatory: there is no --yes shortcut.",
        ),
    ],
    schema_tag: Annotated[
        str | None,
        typer.Option(
            "--schema-tag",
            help="Schema tag to acknowledge. A Role value (primary/vocab/results) or a "
            "custom SchemaClaim tag. Omit to acknowledge every Role tag of --database at "
            "once, each resolved fresh from the current config.",
        ),
    ] = None,
    new_physical_schema: Annotated[
        str | None,
        typer.Option(
            "--new-schema",
            help="Schema to record as the new baseline. For a Role tag, omit this to "
            "resolve it from the current config and only pass it to override that. "
            "This option is required for a custom schema tag as its physical schema "
            "lives only in the owning package's own SchemaClaim so there's nothing to resolve it from. "
            "Requires --schema-tag; it has no single meaning across several tags at once "
            "(primary/vocab/results sharing one schema is fine, just acknowledge each "
            "--schema-tag separately with the same --new-schema).",
        ),
    ] = None,
) -> None:
    """Record a schema as the new baseline for one or every Role tag of a
    configured database. Overwrites the existing provenance row(s) and
    records --database as the entry owning the mapping. Does not touch the
    CDM tables themselves. The only CLI-level remediation path for the
    schema-drift check every configured database already gets from
    `verify`. Also the only way to baseline a database being adopted
    (one that already has tables, with no prior baseline at all).

    Note: primary/vocab/results sharing one physical schema is fully
    supported via equal values in config, or by acknowledging each
    --schema-tag separately with the same --new-schema.
    """
    if new_physical_schema is not None and schema_tag is None:
        err_console.print(
            "[red]Error:[/red] --new-physical-schema requires --schema-tag: acknowledging every "
            "Role tag together always resolves each one from the current config."
        )
        raise typer.Exit(1)
    try:
        stack = load_stack_config()
        resolved = Resolver(stack).resolve_database(database)
        role_values = {r.value for r in Role}
        tags_to_acknowledge = (
            [schema_tag] if schema_tag is not None else [r.value for r in resolved.schema_tags()]
        )
        if schema_tag is not None and schema_tag not in role_values and new_physical_schema is None:
            err_console.print(
                f"[red]Error:[/red] --new-schema is required for non-Role schema tag {schema_tag!r}: "
                "its physical schema lives only in the owning package's own SchemaClaim, "
                "never in this config."
            )
            raise typer.Exit(1)

        by_connection_role: dict[Role, list[str]] = {}
        for tag in tags_to_acknowledge:
            connection_role = resolved.route_for_schema_tag(
                tag, vocab=Role.VOCAB, primary=Role.PRIMARY
            )
            by_connection_role.setdefault(connection_role, []).append(tag)

        acknowledged: list[tuple[str, str | None]] = []
        for connection_role, tags in by_connection_role.items():
            # Bare engine to not cause drift errors on baseline acknowledgment
            engine = resolved.connection_for_role(connection_role).create_engine()
            try:
                with engine.begin() as connection:
                    for tag in tags:
                        if tag in role_values:
                            configured = resolved.configured_internal_schema_translate_map().get(
                                tag
                            )
                            resolved_schema = (
                                new_physical_schema
                                if new_physical_schema is not None
                                else configured or sa.inspect(connection).default_schema_name
                            )
                        else:
                            resolved_schema = new_physical_schema
                        _record_schema_provenance(
                            connection,
                            database_config_name=resolved.name,
                            schema_tag=tag,
                            new_physical_schema=resolved_schema,
                            reason=reason,
                        )
                        acknowledged.append((tag, resolved_schema))
            finally:
                engine.dispose()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        raise typer.Exit(1)
    except _EXPECTED_ERRORS as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1)
    for tag, new_schema in acknowledged:
        console.print(
            f"[green]Acknowledged[/green] {database!r} (schema tag {tag!r}) -> schema {new_schema!r}."
        )


@app.command("release-schema-claim")
def release_schema_claim(
    database: Annotated[
        str,
        typer.Option(
            "--database",
            help="Name of the [databases.*] entry whose claim to release. Need not still exist in the config when --connection is given.",
        ),
    ],
    schema_tag: Annotated[str, typer.Option("--schema-tag", help="Schema tag to release.")],
    connection_role: Annotated[
        Role,
        typer.Option(
            "--role",
            help="Which of --database's connections to open: primary or vocab. Ignored when --connection is given.",
        ),
    ] = Role.PRIMARY,
    connection_name: Annotated[
        str | None,
        typer.Option(
            "--connection",
            help="Open this [connections.*] entry directly instead of resolving --database. Use this to release a claim left by a renamed or removed entry.",
        ),
    ] = None,
    confirm: Annotated[
        bool, typer.Option("--confirm", help="Actually delete the row. Omit to preview only.")
    ] = False,
) -> None:
    """Delete a stale schema_registry row for --database/--schema-tag.
    Interface to handle stale rows left behind by a renamed or removed entry,
    or a custom tag's row that has no config-derivable value to re-acknowledge to.

    Rows are matched by the --database name as written in the registry, so a claim
    outlives the entry that made it. Releasing such a claim needs --connection,
    since there is no entry left to derive the connection from.
    """
    released: bool | None = None
    existing_schema: str | None = None
    try:
        stack = load_stack_config()
        resolver = Resolver(stack)
        # Bare engine to not cause drift errors on baseline acknowledgment
        if connection_name is not None:
            engine = resolver.resolve_connection(connection_name).create_engine()
        else:
            engine = (
                resolver.resolve_database(database)
                .connection_for_role(connection_role)
                .create_engine()
            )
        try:
            with engine.begin() as connection:
                existing = next(
                    (
                        row
                        for row in _list_registry_rows(connection)
                        if row.schema_tag == schema_tag and row.database_config_name == database
                    ),
                    None,
                )
                existing_schema = existing.physical_schema if existing is not None else None
                if confirm and existing is not None:
                    released = _release_schema_claim(
                        connection, schema_tag=schema_tag, database_config_name=database
                    )
        finally:
            engine.dispose()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        raise typer.Exit(1)
    except _EXPECTED_ERRORS as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1)
    if existing_schema is None:
        console.print(f"No claim found for databases.{database}'s {schema_tag!r}.")
    elif not confirm:
        console.print(
            f"Would release databases.{database}'s {schema_tag!r} claim (schema {existing_schema!r}). "
            "Pass --confirm to actually delete it."
        )
    elif released:
        console.print(f"[green]Released[/green] databases.{database}'s {schema_tag!r} claim.")


@app.command("drop-orphan-schema-tables")
def drop_orphan_schema_tables_command(
    database: Annotated[
        str,
        typer.Option(
            "--database", help="Name of the [databases.*] entry providing the connection."
        ),
    ],
    schema: Annotated[
        str, typer.Option("--schema", help="Orphan schema to inspect/drop tables from.")
    ],
    connection_role: Annotated[
        Role, typer.Option("--role", help="Which connection to open: primary or vocab.")
    ] = Role.PRIMARY,
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Actually drop the previewed tables. Omit to preview only."),
    ] = False,
    allow_default_schema: Annotated[
        bool,
        typer.Option(
            "--allow-default-schema",
            help="Allow targeting the dialect's own default schema (e.g. Postgres's 'public').",
        ),
    ] = False,
) -> None:
    """Drop tables physically found in an orphaned schema, after a stack-wide safety check.

    Refuses if the named schema is still the current schema target of any
    configured database/role, not just the one named here. Without
    --confirm, only previews what would be dropped. Generic over any
    [databases.*] entry.
    """
    try:
        stack = load_stack_config()
        resolved = Resolver(stack).resolve_database(database)
        # Bare engine to not cause drift errors on baseline acknowledgment
        engine = resolved.connection_for_role(connection_role).create_engine()
        try:
            with engine.begin() as connection:
                preview = drop_orphan_schema_tables(
                    connection,
                    stack=stack,
                    orphan_schema=schema,
                    confirm=confirm,
                    allow_default_schema=allow_default_schema,
                )
        finally:
            engine.dispose()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        raise typer.Exit(1)
    except _EXPECTED_ERRORS as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1)

    if not preview:
        console.print(f"No tables found in schema {schema!r}.")
        return
    for item in preview:
        count = "unknown" if item.row_count is None else str(item.row_count)
        verb = "Dropped" if confirm else "Would drop"
        console.print(f"{verb} {schema}.{item.table_name} (~{count} rows)")
    if not confirm:
        console.print(
            "[yellow]Preview only. Re-run with --confirm to actually drop these tables.[/yellow]"
        )


@app.command("export-env")
def export_env() -> None:
    """Write CONFIG_PATH's sibling .env file (default ~/.config/omop/config.env) for Docker Compose env_file:."""
    try:
        config = load_stack_config()
    except FileNotFoundError:
        err_console.print(f"[red]Config file not found:[/red] {active_config_path()}")
        raise typer.Exit(1)

    env_path = write_env_file(Resolver(config))
    console.print(f"[green]✓[/green] Wrote [dim]{env_path}[/dim]")


@app.command("cleanup-test-databases")
def cleanup_test_databases(
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Actually drop the selected test databases."),
    ] = False,
    connection: Annotated[
        list[str] | None,
        typer.Option("--connection", help="Test connection to clean; repeatable."),
    ] = None,
) -> None:
    """Preview or drop configured PostgreSQL test databases.

    Only connections marked ``test_only=true`` are eligible. Without
    ``--confirm`` this command only previews the selected databases.
    """
    try:
        from .testing.postgres import PostgresTestStrategy
    except ImportError as exc:
        raise typer.BadParameter(
            "cleanup-test-databases needs the dev extras (pytest). "
            "Install with: pip install 'oa-configurator[dev]'."
        ) from exc

    config = load_stack_config()
    selected = set(connection or config.connections)
    unknown = selected - config.connections.keys()
    if unknown:
        raise typer.BadParameter(f"Unknown connection(s): {', '.join(sorted(unknown))}")

    targets = []
    resolver = Resolver(config)
    for name in sorted(selected):
        entry = config.connections[name]
        if not entry.test_only or not entry.dialect.startswith(Dialect.POSTGRESQL):
            continue
        targets.append((name, resolver.resolve_connection(name)))

    if not targets:
        console.print("[yellow]No test-only PostgreSQL connections selected.[/yellow]")
        return

    console.print("Selected test databases:")
    for name, target in targets:
        console.print(f"  {name}: {target.safe_url}")
    if not confirm:
        console.print("[yellow]Preview only. Re-run with --confirm to drop them.[/yellow]")
        return

    strategy = PostgresTestStrategy()
    for name, target in targets:
        dropped = strategy.drop_test_database(target)
        status = "dropped" if dropped else "already absent"
        console.print(f"{name}: {status}")


configure_app = typer.Typer(cls=_DynamicConfigureGroup)
app.add_typer(configure_app, name="configure")


@configure_app.callback(invoke_without_command=True)
def configure(ctx: typer.Context) -> None:
    r"""Configure a package's \[tools.<name>] section.

    Run 'omop-config configure <package> --help' to see that package's flags.
    Packages register support via the 'omop.config' entry-point group.
    """
    if ctx.invoked_subcommand is None:
        _list_packages()
