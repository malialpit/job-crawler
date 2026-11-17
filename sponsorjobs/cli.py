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


def _evidence_label(note: str) -> str:
    """The stored discovery note, cut down to a few words for the terminal."""
    if note.startswith("token on careers site") or note.startswith("link on careers site"):
        return "careers site"
    if note.startswith("probed slug"):
        extras = [label for needle, label in (("link to", "links home"), ("job ids", "job ids"))
                  if needle in note]
        return "name probe" + (f" + {', '.join(extras)}" if extras else "")
    if "no public API" in note:
        return "careers site, no API"
    if "answered 403" in note:
        return "careers page refused (403)"
    if note.startswith("unverified"):
        return "unverified guess"
    return "no fingerprint found"


def discover_ats_tokens(settings: Settings, client: PoliteClient, *,
                        rediscover: bool = False) -> None:
    """Find each seed company's ATS and board token and store it on the Company row."""
    from .discovery import discover

    with session_scope(settings) as session:
        companies = session.exec(
            select(Company).where(Company.is_seed == True).order_by(Company.name)  # noqa: E712
        ).all()
        todo = [c for c in companies if rediscover or c.discovered_at is None]
    if not todo:
        console.print(f"ATS tokens: all {len(companies)} seed companies already discovered "
                      "(use --rediscover to run again)")
    for company in todo:
        with console.status(f"Discovering {company.name} ..."):
            result = discover(client, company.name, company.alias_list(), company.careers_url)
        with session_scope(settings) as session:
            row = session.get(Company, company.id)
            row.ats = result.ats
            row.ats_token = result.token
            row.ats_extra = dumps({
                "boards": [b.as_dict() for b in result.boards],
                "other": [{"ats": e.ats, "token": e.token, "extra": e.extra, "where": e.where}
                          for e in result.other],
            })
            row.discovery_note = result.note
            row.discovered_at = utcnow()
            session.add(row)

    with session_scope(settings) as session:
        companies = session.exec(
            select(Company).where(Company.is_seed == True).order_by(Company.name)  # noqa: E712
        ).all()
    console.print("[bold]ATS discovery[/bold]")
    api_backed = 0
    for c in companies:
        boards = [b for b in c.extra().get("boards", []) if b.get("verified")]
        api_backed += bool(boards)
        colour = "green" if boards else ("yellow" if c.ats else "red")
        token = c.ats_token or "-"
        if len(boards) > 1:
            token += f" +{len(boards) - 1}"
        jobs = str(sum(b.get("jobs") or 0 for b in boards)) if boards else "-"
        # Plain fixed-width lines: a Rich table squeezes its columns in an 80-column shell.
        console.print(f"  {c.name[:15]:15s} [{colour}]{(c.ats or 'not found')[:10]:10s}[/{colour}] "
                      f"{token[:21]:21s} {jobs:>4s}  {_evidence_label(c.discovery_note or '')}",
                      highlight=False, soft_wrap=True)
    console.print(f"{api_backed} of {len(companies)} seed companies have a verified public "
                  "board; the rest are left to the careers_sitemap source.")


# --------------------------------------------------------------- commands ---


@app.command()
def init(
    refresh: bool = typer.Option(False, "--refresh",
                                 help="Download the registers again even if under a week old."),
    rediscover: bool = typer.Option(False, "--rediscover",
                                    help="Run ATS discovery again for every seed company."),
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
        discover_ats_tokens(settings, client, rediscover=rediscover)


if __name__ == "__main__":
    app()
