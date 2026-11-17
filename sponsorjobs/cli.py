"""Typer command line for sponsorjobs."""

from __future__ import annotations

import typer
from rich.console import Console

from . import __version__
from .config import get_profile, get_settings
from .db import init_db

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Find, verify, score and prepare visa-sponsored job applications. "
         "Never submits anything: you click Submit yourself.",
)
console = Console()


def _version(value: bool) -> None:
    if value:
        console.print(f"sponsorjobs {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(False, "--version", callback=_version, is_eager=True,
                                 help="Show the version and exit."),
) -> None:
    """sponsorjobs"""


@app.command()
def init() -> None:
    """Create the database, download the sponsor registers and discover ATS tokens."""
    settings = get_settings()
    settings.ensure_dirs()
    init_db(settings)
    console.print(f"[green]Database ready[/green] at {settings.db_path}")

    profile = get_profile()
    if profile.value("email") is None:
        console.print("[yellow]profile.yaml has no email yet.[/yellow] Copy "
                      "profile.example.yaml to profile.yaml so requests carry your contact.")


if __name__ == "__main__":
    app()
