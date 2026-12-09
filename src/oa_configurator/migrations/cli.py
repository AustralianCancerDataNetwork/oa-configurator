"""Typer commands that run a spec's migrations against a database."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import Annotated, Any

import typer
from sqlalchemy import Engine

from ..domains.resources.sql import Bindable
from . import runner
from .errors import MigrationError
from .spec import MigrationSpec

__all__ = ["build_migration_app"]


def _describe(revisions: tuple[runner.Revision, ...]) -> str:
    return "\n".join(f"  {revision.revision}  {revision.description}" for revision in revisions)


def build_migration_app(
    spec: MigrationSpec,
    *,
    open_engine: Callable[[], Engine],
    command: str,
    expected: str | None = None,
    extras: Callable[[], Mapping[str, Any]] | None = None,
    is_new: Callable[[Bindable], bool] | None = None,
    include_new: bool = False,
) -> typer.Typer:
    """Build the migration commands for *spec*.

    The app has ``history``, ``status``, ``upgrade`` and ``stamp``, plus
    ``downgrade`` when the spec supports it and ``new`` when requested.

    Parameters
    ----------
    spec : MigrationSpec
    open_engine : Callable[[], Engine]
        Opens a writable engine on the database. The commands dispose it.
    command : str
        How the user invokes the app, used in messages, for example
        ``"omop-emb migrate"``.
    expected : str, optional
        Revision the installed code expects. Defaults to the head of *spec*.
    extras : Callable[[], Mapping[str, Any]], optional
        Called when a command runs revisions, to supply their extras.
    is_new : Callable[[Engine], bool], optional
        Returns whether nothing has been created in the database yet. A new
        database needs no upgrade: ``status`` reports it as fine and ``upgrade``
        records the expected revision instead of replaying the history. Without
        it a database that records no revision is treated as old.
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

    def is_new_database(bind: Engine) -> bool:
        return is_new is not None and runner.current_revision(spec, bind) is None and is_new(bind)

    def run_extras() -> Mapping[str, Any]:
        return extras() if extras is not None else {}

    @app.command(name="history", help="List the schema revisions, oldest first.")
    def show_history() -> None:
        typer.echo(_describe(runner.history(spec)))

    @app.command(
        name="status", help="Show the recorded schema revision. Exits 1 when it needs an upgrade."
    )
    def show_status() -> None:
        goal = expected or runner.head_revision(spec)
        with engine() as bind:
            current = runner.current_revision(spec, bind)
            if current == goal:
                typer.echo(f"The {spec.name} is at the expected schema revision {goal}.")
                return
            if is_new_database(bind):
                typer.echo(
                    f"The {spec.name} is new and has no recorded revision. No upgrade needed."
                )
                return
            typer.echo(f"Recorded revision: {current or 'none'}. Expected: {goal}.")
            try:
                behind = runner.pending(spec, bind, goal)
            except MigrationError as exc:
                raise fail(str(exc)) from exc
        if behind:
            typer.echo(f"Pending:\n{_describe(behind)}\nRun `{command} upgrade` to apply them.")
        else:
            typer.echo(f"The {spec.name} is newer than this version. Upgrade the package.")
        raise typer.Exit(1)

    @app.command(name="upgrade", help="Apply the pending schema revisions.")
    def upgrade_command(
        to: Annotated[str, typer.Option("--to", help="Revision to stop at.")] = runner.HEAD,
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="List the revisions that would run.")
        ] = False,
    ) -> None:
        with engine() as bind:
            try:
                if is_new_database(bind):
                    goal = expected or runner.head_revision(spec)
                    typer.echo(
                        f"The {spec.name} is new. {'Would record' if dry_run else 'Recorded'} revision {goal}."
                    )
                    if not dry_run:
                        runner.stamp(spec, bind, goal)
                    return
                planned = runner.pending(spec, bind, to)
                if not planned:
                    typer.echo("Nothing to upgrade.")
                    return
                typer.echo(f"{'Would apply' if dry_run else 'Applying'}:\n{_describe(planned)}")
                if not dry_run:
                    runner.upgrade(spec, bind, to, extras=run_extras())
                    typer.echo("Done.")
            except MigrationError as exc:
                raise fail(str(exc)) from exc

    @app.command(
        name="stamp",
        help="Record a schema revision without changing the schema, for a database migrated by hand.",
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
                runner.stamp(spec, bind, revision)
            except MigrationError as exc:
                raise fail(str(exc)) from exc
        typer.echo(f"Recorded revision {revision}.")

    if spec.downgrade:

        @app.command(name="downgrade", help="Reverse schema revisions down to a target revision.")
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
            with engine() as bind:
                try:
                    reversed_revisions = runner.downgrade(spec, bind, to, extras=run_extras())
                except MigrationError as exc:
                    raise fail(str(exc)) from exc
            typer.echo(
                f"Reversed:\n{_describe(reversed_revisions)}"
                if reversed_revisions
                else "Nothing to downgrade."
            )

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
