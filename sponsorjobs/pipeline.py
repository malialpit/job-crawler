"""fetch -> filter -> store -> score.

Storage model: one Job per posting URL. Jobs that share a dedupe key (company, title,
region) are the same opening seen more than once: on two sources, in two cities of one
region, or reposted later. They collapse into one Lead.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from sqlmodel import Session, select

from .config import Settings
from .db import Company, Job, Lead, dumps, session_scope, to_utc, utcnow
from .discovery import API_BACKED
from .filters import Classifier, norm_title
from .http import PoliteClient
from .salary import extract_salary
from .scoring import ScoreInput, score
from .sources import CRAWLED, SOURCE_TYPE, SOURCES
from .sources.base import CompanyBoard, FetchContext, JobPosting, Salary
from .sponsors import SponsorDirectory
from .sponsors.matcher import normalise_name

SOURCE_RANK = {"ats": 0, "careers": 1, "aggregator": 2}
STALE_DAYS = 10          # a job no source has shown for this long is treated as closed


# ------------------------------------------------------------------ stats ---


@dataclass
class FetchStats:
    started_at: str = ""
    finished_at: str = ""
    raw_by_source: dict[str, int] = field(default_factory=dict)
    relevant_by_source: dict[str, int] = field(default_factory=dict)
    raw_by_company: dict[str, int] = field(default_factory=dict)
    relevant_by_company: dict[str, int] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    new: int = 0
    updated: int = 0
    reposts: int = 0
    closed: int = 0
    seed_raw: int = 0
    seed_relevant: int = 0
    skipped_sources: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    requests_by_host: dict[str, int] = field(default_factory=dict)

    @property
    def raw(self) -> int:
        return sum(self.raw_by_source.values())

    @property
    def relevant(self) -> int:
        return sum(self.relevant_by_source.values())


@dataclass
class ScoreStats:
    scored: int = 0
    created: int = 0
    updated: int = 0
    by_decision: dict[str, int] = field(default_factory=dict)
    by_score: dict[int, int] = field(default_factory=dict)


def save_stats(settings: Settings, stats: FetchStats) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "last_run.json").write_text(
        json.dumps(asdict(stats), indent=2), encoding="utf-8")


def load_stats(settings: Settings) -> dict | None:
    path = settings.data_dir / "last_run.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- context ---


def build_context(session: Session, settings: Settings, client: PoliteClient) -> FetchContext:
    """Flatten the Company table into the boards and careers sites the sources read."""
    ctx = FetchContext(settings=settings, client=client)
    for company in session.exec(select(Company)).all():
        boards = [b for b in company.extra().get("boards", []) if b.get("verified")]
        api_boards = [b for b in boards if b.get("ats") in API_BACKED]
        for board in api_boards:
            ctx.boards.append(CompanyBoard(
                company_id=company.id, company=company.name, ats=board["ats"],
                token=board["token"], extra=board.get("extra") or {},
                careers_url=company.careers_url))
        if not api_boards and company.careers_url and company.is_seed:
            ctx.careers_sites.append(CompanyBoard(
                company_id=company.id, company=company.name, ats=company.ats or "custom",
                token=company.ats_token or "", extra=company.extra(),
                careers_url=company.careers_url))
    ctx.known_urls = set(session.exec(
        select(Job.url).where(Job.source.in_(CRAWLED), Job.is_active == True)  # noqa: E712
    ).all())
    return ctx


def touch_listed(session: Session, urls: set[str], now: datetime) -> int:
    """Keep crawled jobs open while their page is still listed, without refetching it."""
    touched = 0
    for url in urls:
        job = session.exec(select(Job).where(Job.url == url)).first()
        if job is not None and job.is_active:
            job.last_seen_at = now
            session.add(job)
            touched += 1
    return touched


# ------------------------------------------------------------------ store ---


def dedupe_key(company_norm: str, title: str, region: str) -> str:
    return f"{company_norm}|{norm_title(title)}|{region}"


def _company_for(session: Session, posting: JobPosting, cache: dict[str, Company]) -> Company:
    if posting.company_id is not None:
        key = f"id:{posting.company_id}"
        if key not in cache:
            cache[key] = session.get(Company, posting.company_id)
        if cache[key] is not None:
            return cache[key]
    norm = normalise_name(posting.company)
    if norm not in cache:
        company = session.exec(select(Company).where(Company.norm_name == norm)).first()
        if company is None:
            company = Company(name=posting.company.strip(), norm_name=norm)
            session.add(company)
            session.flush()
        cache[norm] = company
    return cache[norm]


def _salary_fields(posting: JobPosting) -> Salary | None:
    if posting.salary and posting.salary.known:
        return posting.salary
    return extract_salary(posting.description)


def _apply(job: Job, posting: JobPosting, region: str, matched_title: str | None,
           signals: list[str], company: Company, now: datetime) -> bool:
    """Copy a posting onto a Job row. Returns True when anything scoring reads changed."""
    salary = _salary_fields(posting)
    new = {
        "title": posting.title,
        "norm_title": norm_title(posting.title),
        "region": region,
        "location": posting.location,
        "remote": posting.remote,
        "description": posting.description,
        "apply_url": posting.apply_url,
        "posted_at": to_utc(posting.posted_at),
        "salary_min": salary.minimum if salary else None,
        "salary_max": salary.maximum if salary else None,
        "salary_currency": salary.currency if salary else None,
        "salary_period": salary.period if salary else None,
        "salary_text": salary.raw if salary else None,
        "sponsor_signals": dumps(signals),
        "matched_title": matched_title,
        "dedupe_key": dedupe_key(company.norm_name, posting.title, region),
        "extra": dumps({k: v for k, v in (posting.extra or {}).items() if v not in (None, "", [])}),
    }
    changed = any(getattr(job, k) != v for k, v in new.items())
    for k, v in new.items():
        setattr(job, k, v)
    if not job.is_active:
        changed = True                       # it came back
    job.is_active = True
    job.closed_at = None
    job.last_seen_at = now
    return changed


def store_postings(session: Session, settings: Settings,
                   postings: list[tuple[JobPosting, str, str | None, list[str]]],
                   now: datetime, stats: FetchStats) -> None:
    """Insert or update jobs. `postings` holds (posting, region, matched title, signals)."""
    cache: dict[str, Company] = {}
    window = timedelta(days=settings.repost_window_days)
    seen_urls: set[str] = set()
    for posting, region, matched_title, signals in postings:
        if posting.url in seen_urls:
            continue                         # same URL twice in one run
        seen_urls.add(posting.url)
        company = _company_for(session, posting, cache)
        job = session.exec(select(Job).where(Job.url == posting.url)).first()
        if job is not None:
            if _apply(job, posting, region, matched_title, signals, company, now):
                job.scored_at = None
                stats.updated += 1
            session.add(job)
            continue

        job = Job(company_id=company.id, company_name=company.name, title=posting.title,
                  norm_title="", region=region, source=posting.source,
                  source_type=posting.source_type, external_id=posting.external_id,
                  url=posting.url, dedupe_key="", first_seen_at=now, last_seen_at=now)
        _apply(job, posting, region, matched_title, signals, company, now)

        # A new URL for an opening we saw close recently is a repost.
        earlier = session.exec(
            select(Job)
            .where(Job.dedupe_key == job.dedupe_key, Job.is_active == False)  # noqa: E712
            .order_by(Job.last_seen_at.desc())
        ).first()
        if earlier is not None and now - to_utc(earlier.last_seen_at) <= window:
            job.repost_of = earlier.id
            stats.reposts += 1
        session.add(job)
        stats.new += 1
    session.flush()


def close_missing(session: Session, ctx: FetchContext, run_started: datetime,
                  now: datetime) -> int:
    """Mark jobs closed when their source was read in full and no longer lists them."""
    closed = 0
    for source, company_id in ctx.complete:
        gone = session.exec(
            select(Job).where(Job.source == source, Job.company_id == company_id,
                              Job.is_active == True,  # noqa: E712
                              Job.last_seen_at < run_started)
        ).all()
        for job in gone:
            job.is_active = False
            job.closed_at = now
            job.scored_at = None
            session.add(job)
            closed += 1
    # Sources that are read in pages (aggregators, sitemaps) cannot prove absence;
    # those jobs age out instead.
    stale = session.exec(
        select(Job).where(Job.is_active == True,  # noqa: E712
                          Job.last_seen_at < now - timedelta(days=STALE_DAYS))
    ).all()
    for job in stale:
        job.is_active = False
        job.closed_at = now
        job.scored_at = None
        session.add(job)
        closed += 1
    return closed


# ------------------------------------------------------------------ fetch ---


def run_fetch(settings: Settings, client: PoliteClient,
              only: list[str] | None = None) -> FetchStats:
    """Run the sources, keep relevant postings, upsert them, close what disappeared."""
    run_started = utcnow()
    stats = FetchStats(started_at=run_started.isoformat())
    classifier = Classifier(settings)

    with session_scope(settings) as session:
        ctx = build_context(session, settings, client)
        seed_ids = {c.id for c in session.exec(
            select(Company).where(Company.is_seed == True)).all()}  # noqa: E712

    kept: list[tuple[JobPosting, str, str | None, list[str]]] = []
    dropped: Counter[str] = Counter()
    for name, module in SOURCES.items():
        if only and name not in only:
            continue
        if not settings.source_enabled(name):
            stats.skipped_sources[name] = "disabled in config.yaml"
            continue
        try:
            postings = module.fetch(ctx)
        except Exception as exc:  # noqa: BLE001 - one source failing must not stop the rest
            ctx.warn(f"{name}: {type(exc).__name__}: {exc}")
            continue
        stats.raw_by_source[name] = ctx.raw_counts.get(name, len(postings))
        relevant = 0
        for posting in postings:
            posting.source_type = posting.source_type or SOURCE_TYPE.get(name, "aggregator")
            is_seed = posting.company_id in seed_ids
            if is_seed:
                stats.seed_raw += 1
                stats.raw_by_company[posting.company] = \
                    stats.raw_by_company.get(posting.company, 0) + 1
            if not posting.company.strip():
                dropped["employer not named"] += 1      # nothing to check a register against
                continue
            result = classifier.classify(posting.title, posting.location,
                                         posting.description, posting.country_code)
            if not result.keep:
                dropped[result.reason.split(" (")[0]] += 1
                continue
            relevant += 1
            if is_seed:
                stats.seed_relevant += 1
                stats.relevant_by_company[posting.company] = \
                    stats.relevant_by_company.get(posting.company, 0) + 1
            kept.append((posting, result.region, result.matched_title, result.sponsor_signals))
        stats.relevant_by_source[name] = relevant

    now = utcnow()
    with session_scope(settings) as session:
        store_postings(session, settings, kept, now, stats)
        touch_listed(session, ctx.still_listed, now)
        stats.closed = close_missing(session, ctx, run_started, now)

    stats.dropped = dict(dropped.most_common())
    stats.warnings = list(ctx.warnings)
    stats.requests_by_host = dict(client.requests_by_host)
    stats.finished_at = utcnow().isoformat()
    save_stats(settings, stats)
    return stats


# ------------------------------------------------------------------ score ---


def _canonical(jobs: list[Job]) -> Job:
    """The posting a lead should point at: own ATS first, then the one seen first."""
    return min(jobs, key=lambda j: (SOURCE_RANK.get(j.source_type, 9),
                                    to_utc(j.first_seen_at), j.id or 0))


def job_salary(job: Job) -> Salary | None:
    if job.salary_min is None and job.salary_max is None:
        return None
    return Salary(job.salary_min, job.salary_max, job.salary_currency, job.salary_period,
                  job.salary_text)


def build_score_input(session: Session, job: Job, company: Company,
                      source_types: set[str]) -> ScoreInput:
    reposted_from = None
    if job.repost_of is not None:
        earlier = session.get(Job, job.repost_of)
        if earlier is not None:
            reposted_from = to_utc(earlier.posted_at or earlier.first_seen_at)
    return ScoreInput(
        region=job.region,
        company_name=company.name,
        company_aliases=company.alias_list(),
        title=job.title,
        description=job.description,
        sponsor_confirmed=company.sponsor_confirmed,
        footprint_confirmed=company.footprint_confirmed,
        source_types=source_types,
        posted_at=to_utc(job.posted_at),
        reposted_from=reposted_from,
        salary=job_salary(job),
        sponsor_signals=job.signals(),
    )


def score_key(session: Session, settings: Settings, directory: SponsorDirectory, key: str,
              now: datetime, stats: ScoreStats | None = None) -> Lead | None:
    """Score one opening (all jobs sharing a dedupe key) and upsert its lead."""
    jobs = session.exec(select(Job).where(Job.dedupe_key == key)).all()
    if not jobs:
        return None
    active = [j for j in jobs if j.is_active]
    lead = session.exec(select(Lead).where(Lead.dedupe_key == key)).first()
    for job in jobs:
        job.scored_at = now
        session.add(job)
    if not active:
        return lead                              # closed everywhere: leave the lead as it was

    job = _canonical(active)
    company = session.get(Company, job.company_id)
    result = score(build_score_input(session, job, company, {j.source_type for j in active}),
                   settings, directory, now)
    created = lead is None
    if lead is None:
        lead = Lead(dedupe_key=key, job_id=job.id, created_at=now)
    lead.job_id = job.id
    lead.score = result.score
    lead.decision = result.decision
    lead.rank = result.score + settings.region_weight(job.region)
    lead.reasons = dumps(result.reasons())
    lead.updated_at = now
    session.add(lead)
    session.flush()
    if stats is not None:
        stats.scored += 1
        stats.created += created
        stats.updated += not created
    return lead


def run_score(settings: Settings, *, rescore_all: bool = False) -> ScoreStats:
    """Score unscored jobs and create or refresh their leads."""
    stats = ScoreStats()
    now = utcnow()
    with session_scope(settings) as session:
        directory = SponsorDirectory.from_db(session)
        query = select(Job.dedupe_key).distinct()
        if not rescore_all:
            query = query.where(Job.scored_at == None)  # noqa: E711
        for key in session.exec(query).all():
            score_key(session, settings, directory, key, now, stats)
        for lead in session.exec(select(Lead)).all():
            stats.by_decision[lead.decision] = stats.by_decision.get(lead.decision, 0) + 1
            stats.by_score[lead.score] = stats.by_score.get(lead.score, 0) + 1
    return stats


def rescore_company(settings: Settings, company_id: int) -> int:
    """Re-score every lead of one company, after a manual flag changed in the dashboard."""
    now = utcnow()
    with session_scope(settings) as session:
        directory = SponsorDirectory.from_db(session)
        keys = session.exec(
            select(Job.dedupe_key).where(Job.company_id == company_id).distinct()).all()
        for key in keys:
            score_key(session, settings, directory, key, now)
    return len(keys)
