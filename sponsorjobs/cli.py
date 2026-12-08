"""Typer command line for sponsorjobs."""

from __future__ import annotations

from pathlib import Path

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


def _print_fetch(stats) -> None:  # noqa: ANN001 - pipeline.FetchStats
    console.print(f"[bold]Fetch[/bold]: {stats.raw:,} postings read, {stats.relevant:,} "
                  f"match your targets ({stats.new} new, {stats.updated} changed, "
                  f"{stats.reposts} reposts, {stats.closed} closed)")
    for source, raw in stats.raw_by_source.items():
        console.print(f"  {source:16s} {raw:6,d} read  {stats.relevant_by_source.get(source, 0):4d} kept",
                      highlight=False)
    for source, why in stats.skipped_sources.items():
        console.print(f"  {source:16s} [dim]skipped: {why}[/dim]", highlight=False)
    console.print(f"  Seed companies: {stats.seed_raw:,} postings read, "
                  f"{stats.seed_relevant} match your targets")
    if stats.dropped:
        top = ", ".join(f"{reason} {count:,}" for reason, count in list(stats.dropped.items())[:6])
        console.print(f"  [dim]Dropped: {top}[/dim]", highlight=False)
    for warning in stats.warnings:
        console.print(f"  [yellow]warning[/yellow] {warning}", highlight=False)


def _print_score(stats) -> None:  # noqa: ANN001 - pipeline.ScoreStats
    from .scoring import APPLY, APPLY_WITH_REFERRAL, SKIP

    console.print(f"[bold]Score[/bold]: {stats.scored} openings scored "
                  f"({stats.created} new leads, {stats.updated} refreshed)")
    console.print(f"  Leads now: apply {stats.by_decision.get(APPLY, 0)}, apply with referral "
                  f"{stats.by_decision.get(APPLY_WITH_REFERRAL, 0)}, "
                  f"skip {stats.by_decision.get(SKIP, 0)}", highlight=False)


def print_leads(settings: Settings, *, min_score: int = 0, limit: int = 15,
                include_closed: bool = False) -> int:
    """Leads sorted by score, then region weight. Returns how many were shown."""
    from .db import Job, Lead
    from .scoring import DECISION_LABELS

    with session_scope(settings) as session:
        rows = session.exec(
            select(Lead, Job).where(Lead.job_id == Job.id, Lead.score >= min_score)
            .order_by(Lead.rank.desc(), Job.posted_at.desc())
        ).all()
    rows = [(lead, job) for lead, job in rows if include_closed or job.is_active]
    if not rows:
        console.print("No leads yet. Run `sponsorjobs fetch` and `sponsorjobs score`.")
        return 0
    console.print(f"[bold]Leads[/bold] (score {min_score}+, best first)")
    for lead, job in rows[:limit]:
        colour = {"apply": "green", "apply_with_referral": "cyan", "skip": "dim"}[lead.decision]
        pending = sum(1 for r in lead.reason_list() if r.get("pending"))
        # What the score becomes once the manual checks are confirmed in the dashboard.
        note = f"  [yellow]({lead.score + pending} if confirmed)[/yellow]" if pending else ""
        console.print(
            f"  #{lead.id:<4d} [{colour}]{lead.score}/7 {DECISION_LABELS[lead.decision]:19s}"
            f"[/{colour}] {job.region} {job.company_name[:14]:14s} {job.title[:40]}{note}",
            highlight=False, soft_wrap=True)
    if len(rows) > limit:
        console.print(f"  ... and {len(rows) - limit} more (see the dashboard)")
    return min(len(rows), limit)


@app.command()
def fetch(
    source: list[str] = typer.Option(None, "--source", "-s",
                                     help="Only run this source (repeatable)."),
) -> None:
    """Run all sources, upsert jobs, dedupe by url and (company, title, region)."""
    from .pipeline import run_fetch

    settings = get_settings()
    init_db(settings)
    with PoliteClient(settings) as client:
        with console.status("Fetching ..."):
            stats = run_fetch(settings, client, only=source or None)
    _print_fetch(stats)


@app.command()
def score(
    rescore_all: bool = typer.Option(False, "--all", help="Re-score every opening, not "
                                     "just new or changed ones."),
) -> None:
    """Score unscored jobs and create leads."""
    from .pipeline import run_score

    settings = get_settings()
    init_db(settings)
    with console.status("Scoring ..."):
        stats = run_score(settings, rescore_all=rescore_all)
    _print_score(stats)
    print_leads(settings, min_score=5)


@app.command()
def leads(
    min_score: int = typer.Option(0, "--min-score", "-m", help="Lowest score to show."),
    limit: int = typer.Option(30, "--limit", "-n"),
    include_closed: bool = typer.Option(False, "--closed", help="Include closed postings."),
) -> None:
    """List leads with their ids, best first."""
    settings = get_settings()
    init_db(settings)
    print_leads(settings, min_score=min_score, limit=limit, include_closed=include_closed)


@app.command()
def show(lead_id: int = typer.Argument(..., help="Lead id from `sponsorjobs leads`.")) -> None:
    """Show one lead with the reason behind every point."""
    from .db import Job, Lead
    from .scoring import DECISION_LABELS, LABELS

    settings = get_settings()
    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            console.print(f"[red]No lead with id {lead_id}.[/red]")
            raise typer.Exit(1)
        job = session.get(Job, lead.job_id)
    console.print(f"[bold]#{lead.id} {job.title}[/bold] at {job.company_name} "
                  f"({job.region}, {job.location})", highlight=False)
    console.print(f"  {lead.score}/7  {DECISION_LABELS[lead.decision]}   status: {lead.status}"
                  f"{'' if job.is_active else '   [red]posting closed[/red]'}", highlight=False)
    console.print(f"  {job.url}", highlight=False)
    posted = f"{job.posted_at:%d %b %Y}" if job.posted_at else "unknown"
    console.print(f"  source: {job.source} ({job.source_type})   posted: {posted}",
                  highlight=False)
    for reason in lead.reason_list():
        mark = "[green]+1[/green]" if reason["points"] else "[red] 0[/red]"
        manual = " [yellow](manual)[/yellow]" if reason["mode"] == "manual" else ""
        console.print(f"  {mark} {LABELS.get(reason['name'], reason['name'])}{manual}: "
                      f"{reason['detail']}", highlight=False, soft_wrap=True)


@app.command()
def draft(lead_id: int = typer.Argument(..., help="Lead id from `sponsorjobs leads`.")) -> None:
    """Cover letter PDF, referral note and follow-up note into data/leads/<id>/."""
    import anthropic

    from .drafting import DraftError, draft_lead

    settings = get_settings()
    init_db(settings)
    try:
        with console.status(f"Drafting lead #{lead_id} with {settings.drafting.model} ..."):
            result = draft_lead(lead_id, settings)
    except DraftError as exc:
        console.print(f"[red]Draft failed:[/red] {exc}")
        raise typer.Exit(1) from exc
    except anthropic.AuthenticationError as exc:
        console.print("[red]The Anthropic API rejected the credentials.[/red] Set "
                      "ANTHROPIC_API_KEY in .env, or run `ant auth login`.")
        raise typer.Exit(1) from exc
    except anthropic.APIConnectionError as exc:
        console.print(f"[red]Could not reach the Anthropic API:[/red] {exc}")
        raise typer.Exit(1) from exc
    except anthropic.APIStatusError as exc:
        console.print(f"[red]Anthropic API error {exc.status_code}:[/red] {exc.message}")
        raise typer.Exit(1) from exc
    except TypeError as exc:      # the SDK found no credentials at all
        if "auth" not in str(exc).lower() and "api_key" not in str(exc).lower():
            raise
        console.print("[red]No Anthropic credentials.[/red] Set ANTHROPIC_API_KEY in .env, "
                      "or run `ant auth login`.")
        raise typer.Exit(1) from exc

    d = result.draft
    console.print(f"[green]Drafted[/green] lead #{lead_id} in {result.folder}", highlight=False)
    console.print(f"  Re: {d.role} at {d.company}, {d.city}", highlight=False)
    console.print(f"  Hook: because {d.hook}.", highlight=False, soft_wrap=True)
    if result.pdf:
        console.print(f"  Cover letter: {result.pdf} ({result.compile_note})", highlight=False)
    else:
        console.print(f"  [yellow]No PDF:[/yellow] {result.compile_note}", highlight=False)
        console.print(f"  The filled LaTeX is at {result.folder / 'cover_letter.tex'}",
                      highlight=False)
    console.print(f"  Referral note ({len(d.referral_note)} chars): "
                  f"{result.folder / 'referral_note.txt'}", highlight=False)
    console.print(f"  Follow-up note: {result.folder / 'followup_note.txt'}", highlight=False)
    for note in result.notes:
        console.print(f"  [yellow]note[/yellow] {note}", highlight=False, soft_wrap=True)
    if result.ground_missing:
        console.print(f"  [yellow]Ground truth missing:[/yellow] {', '.join(result.ground_missing)}"
                      " (drafted from the CV only)", highlight=False)


@app.command()
def prefill(lead_id: int = typer.Argument(..., help="Lead id from `sponsorjobs leads`.")) -> None:
    """Open the form in Chromium, fill it, upload the CV, stop before Submit."""
    from .prefill import run_prefill

    settings = get_settings()
    init_db(settings)
    console.print("[bold]sponsorjobs never submits.[/bold] It fills the form and stops; you "
                  "review it and click Submit yourself.")
    try:
        run_prefill(lead_id, settings, get_profile(), out=lambda m: console.print(m, highlight=False,
                                                                                 soft_wrap=True))
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


@app.command()
def dashboard(port: int = typer.Option(8501, help="Port for the local Streamlit server.")) -> None:
    """Launch the Streamlit dashboard."""
    import subprocess
    import sys

    from .config import ROOT

    app_path = ROOT / "dashboard" / "app.py"
    console.print(f"Dashboard on http://localhost:{port} (Ctrl+C to stop)")
    subprocess.run([sys.executable, "-m", "streamlit", "run", str(app_path),
                    "--server.port", str(port), "--server.headless", "true",
                    "--browser.gatherUsageStats", "false"], check=False)


@app.command()
def applied(
    lead_id: int = typer.Argument(..., help="Lead id from `sponsorjobs leads`."),
    note: str = typer.Option("", "--note", "-n", help="Anything worth remembering."),
) -> None:
    """Log that you applied (after clicking Submit yourself); follow-up date +7 days."""
    from . import tracker

    settings = get_settings()
    init_db(settings)
    try:
        logged = tracker.mark_applied(settings, lead_id, note)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"[green]Logged[/green] #{lead_id} {logged.job.title} at {logged.job.company_name}. "
                  f"Follow up on {logged.application.followup_due:%a %d %b %Y}.", highlight=False)
    if logged.sync:
        colour = "dim" if logged.sync.status in ("written", "nothing") else "yellow"
        console.print(f"  [{colour}]{logged.sync.message}[/{colour}]", highlight=False)


@app.command()
def followups(
    show_all: bool = typer.Option(False, "--all", help="Also list follow-ups not due yet."),
    done: int = typer.Option(None, "--done", help="Mark the follow-up for this lead id as sent."),
) -> None:
    """List follow-ups that are due (7 days after applying)."""
    from . import tracker

    settings = get_settings()
    init_db(settings)
    if done is not None:
        ok = tracker.mark_followup_done(settings, done)
        console.print(f"Follow-up for #{done} marked as sent." if ok else
                      f"[red]No application logged for lead #{done}.[/red]")
    items = tracker.followups(settings, include_upcoming=show_all)
    today = utcnow().date()
    if not items:
        console.print("No follow-ups due." if not show_all else "No open follow-ups.")
    for item in items:
        app_ = item.application
        state = "due" if app_.followup_due <= today else "upcoming"
        console.print(f"  #{item.lead.id:<4d} {app_.followup_due:%d %b} {state:8s} "
                      f"{item.job.company_name[:16]:16s} {item.job.title[:40]}", highlight=False)
        note_file = Path(item.lead.draft_dir or "") / "followup_note.txt"
        if item.lead.draft_dir and note_file.exists():
            console.print(f"         note: {note_file}", highlight=False)
    sync = tracker.sync_xlsx(settings)
    if sync.status not in ("nothing",):
        console.print(f"  [dim]{sync.message}[/dim]", highlight=False)


def _discover_new_seeds(settings: Settings, client: PoliteClient) -> None:
    """Seeds added to config.yaml since the last run get their ATS discovered."""
    with session_scope(settings) as session:
        waiting = session.exec(select(Company).where(
            Company.is_seed == True, Company.discovered_at == None)).all()  # noqa: E711, E712
    if waiting:
        discover_ats_tokens(settings, client)


def run_once(settings: Settings) -> None:
    """One daily pass: refresh registers if due, fetch, score."""
    from .pipeline import run_fetch, run_score

    init_db(settings)
    sync_seed_companies(settings)
    with PoliteClient(settings) as client:
        refresh_sponsor_registers(settings, client)
        _discover_new_seeds(settings, client)
        with console.status("Fetching ..."):
            fetch_stats = run_fetch(settings, client)
    _print_fetch(fetch_stats)
    with console.status("Scoring ..."):
        score_stats = run_score(settings)
    _print_score(score_stats)
    print_leads(settings, min_score=5)


@app.command()
def run(
    daemon: bool = typer.Option(False, "--daemon", help="Stay running and repeat every day "
                                "at the time set under `schedule` in config.yaml."),
) -> None:
    """fetch + score. Meant for a daily cron at 08:00 IST."""
    settings = get_settings()
    if not daemon:
        run_once(settings)
        return

    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    cfg = settings.schedule
    scheduler = BlockingScheduler(timezone=cfg.timezone)

    def job() -> None:
        try:
            run_once(settings)
        except Exception as exc:  # noqa: BLE001 - keep the scheduler alive for tomorrow
            console.print(f"[red]Daily run failed:[/red] {type(exc).__name__}: {exc}")

    scheduler.add_job(job, CronTrigger(hour=cfg.hour, minute=cfg.minute, timezone=cfg.timezone),
                      id="daily-run", misfire_grace_time=3600, coalesce=True)
    console.print(f"Scheduler running: daily at {cfg.hour:02d}:{cfg.minute:02d} "
                  f"{cfg.timezone}. Ctrl+C to stop.")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        console.print("Scheduler stopped.")


if __name__ == "__main__":
    app()
