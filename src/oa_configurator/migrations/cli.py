"""Typer commands that run a spec's migrations against a database."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import Annotated, Any

import typer
from sqlalchemy import Engine

from . import runner
from .errors import MigrationError
from .spec import MigrationSpec, SpecAtSchema

__all__ = ["build_migration_app"]


def _describe(revisions: tuple[runner.Revision, ...]) -> str:
    return "\n".join(f"  {revision.revision}  {revision.description}" for revision in revisions)


def build_migration_app(
    spec: MigrationSpec,
    *,
    open_engine: Callable[[], Engine],
    command: str,
    extras: Callable[[], Mapping[str, Any]] | None = None,
    is_new: runner.IsNew | None = None,
    include_new: bool = False,
) -> typer.Typer:
    """Build the migration commands for ``spec``.

    The app has ``history``, ``status``, ``upgrade`` and ``stamp``, plus
    ``downgrade`` when the spec supports it and ``new`` when requested. The
    commands that read or change a database act on every schema the engine
    hosts, each with its own version table, and name the schema they report on.

    Parameters
    ----------
    spec : MigrationSpec
    open_engine : Callable[[], Engine]
        Opens a writable engine on the database. The commands dispose it.
    command : str
        How the user invokes the app, used in messages, for example
        ``"omop-emb migrate"``.
    extras : Callable[[], Mapping[str, Any]], optional
        Called when a command runs revisions, to supply their extras.
    is_new : Callable[[Engine, SpecAtSchema], bool], optional
        Returns whether nothing has been created in a schema yet. A new schema
        needs no upgrade: ``status`` reports it as fine and ``upgrade``
        records the head instead of replaying the history. Without it a schema
        that records no revision is treated as old.
    include_new : bool
        Mount ``new``, which writes the next revision file. For development
        installs, since it writes into the package.

    Returns
    -------
    typer.Typer
    """
    app = typer.Typer(help=f"Manage the schema revision of the {spec.name}.", no_args_is_help=True)

    @contextmanager
    def engine() -> Generator[Engine, None, None]:
        opened = open_engine()
        try:
            yield opened
        finally:
            opened.dispose()

    def fail(message: str) -> typer.Exit:
        typer.secho(message, fg=typer.colors.RED, err=True)
        return typer.Exit(1)

    def run_extras() -> Mapping[str, Any]:
        return extras() if extras is not None else {}

    def where(spec_at_schema: SpecAtSchema) -> str:
        return f"The {spec.name} in {spec_at_schema}"

    @app.command(name="history", help="List the schema revisions, oldest first.")
    def show_history() -> None:
        typer.echo(_describe(runner.history(spec)))

    @app.command(
        name="status",
        help="Show the recorded schema revision of each schema. Exits 1 when one needs an upgrade.",
    )
    def show_status() -> None:
        hint = f"Run `{command} upgrade`."
        needs_upgrade = False
        with engine() as bind:
            for spec_at_schema in spec.at_each_schema(bind):
                status = runner.revision_status(spec_at_schema, bind, is_new=is_new, hint=hint)
                if status.state is runner.RevisionState.MATCHED:
                    typer.echo(
                        f"{where(spec_at_schema)} is at the expected schema revision {status.expected}."
                    )
                    continue
                if status.state is runner.RevisionState.NEW:
                    typer.echo(
                        f"{where(spec_at_schema)} is new and has no recorded revision. No upgrade needed."
                    )
                    continue
                needs_upgrade = True
                typer.echo(
                    f"{where(spec_at_schema)}: recorded revision {status.current or 'none'}, "
                    f"expected {status.expected}."
                )
                if status.state is runner.RevisionState.AHEAD:
                    typer.echo(f"The {spec.name} is newer than this version. Upgrade the package.")
                    continue
                try:
                    behind = runner.pending(spec_at_schema, bind, status.expected)
                except MigrationError as exc:
                    raise fail(str(exc)) from exc
                typer.echo(f"Pending:\n{_describe(behind)}\n{hint}")
        if needs_upgrade:
            raise typer.Exit(1)

    @app.command(name="upgrade", help="Apply the pending schema revisions to every schema.")
    def upgrade_command(
        to: Annotated[str, typer.Option("--to", help="Revision to stop at.")] = runner.HEAD,
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="List the revisions that would run.")
        ] = False,
    ) -> None:
        with engine() as bind:
            try:
                plan = runner.upgrade_or_stamp(
                    spec, bind, to, is_new=is_new, extras=run_extras(), dry_run=True
                )
                if not any(result.stamped or result.revisions for result in plan.values()):
                    typer.echo("Nothing to upgrade.")
                    return
                for spec_at_schema in spec.at_each_schema(bind):
                    result = plan[spec_at_schema.schema]
                    if result.stamped is not None:
                        typer.echo(
                            f"{where(spec_at_schema)} is new. "
                            f"{'Would record' if dry_run else 'Recording'} revision {result.stamped}."
                        )
                    elif result.revisions:
                        typer.echo(
                            f"{where(spec_at_schema)}: {'would apply' if dry_run else 'applying'}:\n"
                            f"{_describe(result.revisions)}"
                        )
                if not dry_run:
                    runner.upgrade_or_stamp(spec, bind, to, is_new=is_new, extras=run_extras())
                    typer.echo("Done.")
            except MigrationError as exc:
                raise fail(str(exc)) from exc

    @app.command(
        name="stamp",
        help="Record a schema revision in every schema without changing it, for a database migrated by hand.",
    )
    def stamp_command(
        revision: Annotated[str, typer.Argument(help="Revision to record.")],
        confirm: Annotated[
            bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")
        ] = False,
    ) -> None:
        if not confirm:
            typer.confirm(
                f"Record revision {revision} without changing the schema? "
                "The database is trusted to already have it.",
                abort=True,
            )
        with engine() as bind:
            try:
                for spec_at_schema in spec.at_each_schema(bind):
                    runner.stamp(spec_at_schema, bind, revision)
            except MigrationError as exc:
                raise fail(str(exc)) from exc
        typer.echo(f"Recorded revision {revision}.")

    if spec.downgrade:

        @app.command(
            name="downgrade", help="Reverse schema revisions in every schema down to a target."
        )
        def downgrade_command(
            to: Annotated[str, typer.Argument(help="Revision to stop at, or 'base'.")],
            confirm: Annotated[
                bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")
            ] = False,
        ) -> None:
            if not confirm:
                typer.confirm(
                    f"Reverse the {spec.name} down to {to}? Data may be lost.", abort=True
                )
            reversed_any = False
            with engine() as bind:
                try:
                    for spec_at_schema in spec.at_each_schema(bind):
                        reversed_revisions = runner.downgrade(
                            spec_at_schema, bind, to, extras=run_extras()
                        )
                        if reversed_revisions:
                            reversed_any = True
                            typer.echo(
                                f"{where(spec_at_schema)}, reversed:\n{_describe(reversed_revisions)}"
                            )
                except MigrationError as exc:
                    raise fail(str(exc)) from exc
            if not reversed_any:
                typer.echo("Nothing to downgrade.")

    if include_new:

        @app.command(name="new", help="Write the next revision file.")
        def new_command(
            message: Annotated[str, typer.Argument(help="Revision description.")],
        ) -> None:
            try:
                typer.echo(f"Created {runner.new_revision(spec, message)}")
            except MigrationError as exc:
                raise fail(str(exc)) from exc

    return app
