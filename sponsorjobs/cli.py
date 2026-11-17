"""Typer command line for sponsorjobs."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table
from sqlmodel import select

from . import __version__
from .config import Settings, get_profile, get_settings
from .db import Company, dumps, init_db, session_scope, utcnow
from .http import PoliteClient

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


# ------------------------------------------------------------------ steps ---


def sync_seed_companies(settings: Settings) -> tuple[int, int]:
    """Make sure every seed company in config.yaml has a Company row.

    Returns (created, total seeds).
    """
    from .sponsors.matcher import normalise_name

    created = 0
    with session_scope(settings) as session:
        for seed in settings.seed_companies:
            norm = normalise_name(seed.name)
            company = session.exec(select(Company).where(Company.norm_name == norm)).first()
            if company is None:
                company = Company(name=seed.name, norm_name=norm, created_at=utcnow())
                created += 1
            company.is_seed = True
            if seed.careers_url:
                company.careers_url = seed.careers_url
            aliases = list(dict.fromkeys([*company.alias_list(), *seed.aliases]))
            company.aliases = dumps(aliases)
            session.add(company)
    return created, len(settings.seed_companies)


def refresh_sponsor_registers(settings: Settings, client: PoliteClient, *,
                              force: bool = False) -> bool:
    """Download the IND and UK registers when the stored copy is over a week old."""
    from .sponsors import refresh_registers

    with session_scope(settings) as session:
        results = refresh_registers(client, session, settings, force=force)
    table = Table(title="Sponsor registers", show_edge=False)
    for column in ("register", "status", "rows", "detail"):
        table.add_column(column)
    for r in results:
        colour = {"downloaded": "green", "cached": "cyan", "failed": "red"}[r.status]
        table.add_row(r.register, f"[{colour}]{r.status}[/{colour}]", f"{r.rows:,}", r.message)
    console.print(table)
    return all(r.status != "failed" for r in results)


# --------------------------------------------------------------- commands ---


@app.command()
def init(
    refresh: bool = typer.Option(False, "--refresh",
                                 help="Download the registers again even if under a week old."),
) -> None:
    """Create the database, download the sponsor registers and discover ATS tokens."""
    settings = get_settings()
    settings.ensure_dirs()
    init_db(settings)
    console.print(f"[green]Database ready[/green] at {settings.db_path}")

    profile = get_profile()
    if profile.value("email") is None:
        console.print("[yellow]profile.yaml has no email yet.[/yellow] Copy "
                      "profile.example.yaml to profile.yaml so requests carry your contact.")

    created, total = sync_seed_companies(settings)
    console.print(f"Seed companies: {total} in config.yaml, {created} newly added")

    with PoliteClient(settings) as client:
        refresh_sponsor_registers(settings, client, force=refresh)


if __name__ == "__main__":
    app()
