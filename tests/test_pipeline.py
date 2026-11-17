"""fetch -> filter -> store -> score, driven by a fake source."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import select

from sponsorjobs import pipeline
from sponsorjobs.db import Company, Job, Lead, SponsorRecord, dumps, init_db, session_scope, utcnow
from sponsorjobs.sources.base import JobPosting
from sponsorjobs.sponsors.matcher import normalise_name

from .conftest import make_client

PY = "We build data pipelines in Python and Spark."


def posting(url="https://jobs.example/adyen/1", title="Senior Data Engineer", company="Adyen",
            location="Amsterdam, Netherlands", source="greenhouse", source_type="ats",
            company_id=None, description=PY, posted_days_ago=3, **kw) -> JobPosting:
    return JobPosting(source=source, source_type=source_type, external_id=url.rsplit("/", 1)[-1],
                      company=company, title=title, location=location, url=url,
                      apply_url=url, description=description,
                      posted_at=datetime.now(UTC) - timedelta(days=posted_days_ago),
                      company_id=company_id, **kw)


class FakeSource:
    """A source whose postings the test controls between runs."""

    def __init__(self, name: str = "greenhouse") -> None:
        self.name = name
        self.postings: list[JobPosting] = []
        self.complete: set[int] = set()
        self.fail = False

    def fetch(self, ctx):
        if self.fail:
            raise RuntimeError("board is down")
        ctx.count(self.name, len(self.postings))
        for company_id in self.complete:
            ctx.complete.add((self.name, company_id))
        return list(self.postings)


@pytest.fixture
def env(settings, monkeypatch):
    """A database with Adyen as a seed sponsor, and one fake source wired in."""
    init_db(settings)
    with session_scope(settings) as s:
        adyen = Company(name="Adyen", norm_name=normalise_name("Adyen"), is_seed=True)
        s.add(adyen)
        s.add(SponsorRecord(register_name="ind_nl", name="Adyen N.V.", norm_name="adyen",
                            detail="KvK 34259528"))
        s.flush()
        adyen_id = adyen.id
    source = FakeSource()
    monkeypatch.setattr(pipeline, "SOURCES", {"greenhouse": source})
    client = make_client(settings, lambda request: httpx.Response(404))
    return SimpleNamespace(settings=settings, source=source, client=client, adyen_id=adyen_id)


def fetch(env):
    return pipeline.run_fetch(env.settings, env.client)


def all_rows(env, model):
    with session_scope(env.settings) as s:
        return s.exec(select(model)).all()


# ------------------------------------------------------------------ fetch ---

def test_fetch_keeps_relevant_postings_and_counts_the_rest(env):
    env.source.postings = [
        posting(company_id=env.adyen_id),
        posting("https://jobs.example/adyen/2", title="Account Manager", company_id=env.adyen_id),
        posting("https://jobs.example/adyen/3", location="New York", company_id=env.adyen_id),
        posting("https://jobs.example/adyen/4", title="Data Engineer Intern",
                company_id=env.adyen_id),
    ]
    stats = fetch(env)
    assert (stats.raw, stats.relevant, stats.new) == (4, 1, 1)
    assert stats.seed_raw == 4 and stats.seed_relevant == 1
    assert stats.raw_by_company == {"Adyen": 4}
    assert stats.dropped == {"title is not a target role": 1, "outside NL, DE and AE": 1,
                             "excluded: intern": 1}
    job = all_rows(env, Job)[0]
    assert job.region == "NL" and job.dedupe_key == "adyen|senior data engineer|NL"
    assert job.matched_title == "senior data engineer"
    assert pipeline.load_stats(env.settings)["new"] == 1


def test_same_url_twice_is_one_job_and_refetch_changes_nothing(env):
    env.source.postings = [posting(company_id=env.adyen_id), posting(company_id=env.adyen_id)]
    assert fetch(env).new == 1
    again = fetch(env)
    assert (again.new, again.updated) == (0, 0)
    assert len(all_rows(env, Job)) == 1


def test_changed_posting_is_queued_for_rescoring(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)
    pipeline.run_score(env.settings)
    assert all_rows(env, Job)[0].scored_at is not None

    env.source.postings = [posting(company_id=env.adyen_id,
                                   description=PY + " Salary: €5,500 - €7,000 per month.")]
    assert fetch(env).updated == 1
    job = all_rows(env, Job)[0]
    assert job.scored_at is None
    assert (job.salary_min, job.salary_max, job.salary_period) == (5500, 7000, "month")
    pipeline.run_score(env.settings)
    lead = all_rows(env, Lead)[0]
    assert {r["name"]: r["points"] for r in lead.reason_list()}["salary_ok"] == 1


def test_unknown_company_from_an_aggregator_gets_a_company_row(env):
    env.source.postings = [posting("https://agg.example/9", company="Acme Robotics B.V.",
                                   source="relocate_me", source_type="aggregator")]
    fetch(env)
    names = {c.name: c for c in all_rows(env, Company)}
    assert "Acme Robotics B.V." in names
    assert names["Acme Robotics B.V."].is_seed is False
    assert names["Acme Robotics B.V."].norm_name == "acme robotics"


def test_a_failing_source_is_reported_and_closes_nothing(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    env.source.complete = {env.adyen_id}
    fetch(env)
    env.source.fail = True
    stats = fetch(env)
    assert any("board is down" in w for w in stats.warnings)
    assert stats.closed == 0
    assert all_rows(env, Job)[0].is_active is True


def test_disabled_source_is_skipped(env):
    env.settings.sources["greenhouse"].enabled = False
    env.source.postings = [posting(company_id=env.adyen_id)]
    stats = fetch(env)
    assert stats.skipped_sources == {"greenhouse": "disabled in config.yaml"}
    assert all_rows(env, Job) == []


# ------------------------------------------------------- dedupe and leads ---

def test_two_urls_for_one_opening_make_one_lead(env):
    # Same company, title and region listed in two cities.
    env.source.postings = [
        posting("https://jobs.example/adyen/1", location="Amsterdam", company_id=env.adyen_id),
        posting("https://jobs.example/adyen/2", location="Rotterdam", company_id=env.adyen_id),
    ]
    fetch(env)
    stats = pipeline.run_score(env.settings)
    assert len(all_rows(env, Job)) == 2
    assert len(all_rows(env, Lead)) == 1 and stats.created == 1


def test_same_title_in_another_region_is_a_separate_lead(env):
    env.source.postings = [
        posting("https://jobs.example/adyen/1", location="Amsterdam", company_id=env.adyen_id),
        posting("https://jobs.example/adyen/2", location="Berlin", company_id=env.adyen_id),
    ]
    fetch(env)
    pipeline.run_score(env.settings)
    assert {lead.dedupe_key for lead in all_rows(env, Lead)} == {
        "adyen|senior data engineer|NL", "adyen|senior data engineer|DE"}


def test_ats_posting_wins_over_the_aggregator_copy(env):
    env.source.postings = [
        posting("https://agg.example/adyen-sde", source="relocate_me", source_type="aggregator"),
        posting("https://jobs.example/adyen/1", company_id=env.adyen_id),
    ]
    fetch(env)
    pipeline.run_score(env.settings)
    lead = all_rows(env, Lead)[0]
    jobs = {j.id: j for j in all_rows(env, Job)}
    assert jobs[lead.job_id].source_type == "ats"
    assert {r["name"]: r["points"] for r in lead.reason_list()}["on_careers_page"] == 1


def test_aggregator_only_posting_loses_the_careers_point(env):
    env.source.postings = [posting("https://agg.example/adyen-sde", source="relocate_me",
                                   source_type="aggregator")]
    fetch(env)
    pipeline.run_score(env.settings)
    lead = all_rows(env, Lead)[0]
    assert {r["name"]: r["points"] for r in lead.reason_list()}["on_careers_page"] == 0


# ---------------------------------------------------- closing and reposts ---

def test_job_missing_from_a_complete_read_is_closed(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    env.source.complete = {env.adyen_id}
    fetch(env)
    env.source.postings = []
    assert fetch(env).closed == 1
    job = all_rows(env, Job)[0]
    assert job.is_active is False and job.closed_at is not None


def test_job_missing_from_an_incomplete_read_stays_open(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)                          # source never marks the company complete
    env.source.postings = []
    assert fetch(env).closed == 0
    assert all_rows(env, Job)[0].is_active is True


def test_repost_under_a_new_url_is_detected_and_not_fresh(env):
    env.source.complete = {env.adyen_id}
    env.source.postings = [posting("https://jobs.example/adyen/1", company_id=env.adyen_id)]
    fetch(env)
    pipeline.run_score(env.settings)
    env.source.postings = []
    fetch(env)                          # the opening disappears
    env.source.postings = [posting("https://jobs.example/adyen/777", company_id=env.adyen_id,
                                   posted_days_ago=0)]
    stats = fetch(env)                  # and comes back with a new id
    assert stats.reposts == 1
    pipeline.run_score(env.settings)

    leads = all_rows(env, Lead)
    assert len(leads) == 1              # still one lead for the opening
    jobs = {j.url: j for j in all_rows(env, Job)}
    new_job = jobs["https://jobs.example/adyen/777"]
    assert new_job.repost_of == jobs["https://jobs.example/adyen/1"].id
    assert leads[0].job_id == new_job.id            # the lead follows the live posting
    fresh = next(r for r in leads[0].reason_list() if r["name"] == "fresh")
    assert fresh["points"] == 0 and "repost" in fresh["detail"]


def test_repost_outside_the_window_counts_as_fresh(env):
    env.source.complete = {env.adyen_id}
    env.source.postings = [posting("https://jobs.example/adyen/1", company_id=env.adyen_id)]
    fetch(env)
    env.source.postings = []
    fetch(env)
    with session_scope(env.settings) as s:      # pretend it closed 90 days ago
        job = s.exec(select(Job)).one()
        job.last_seen_at = utcnow() - timedelta(days=90)
        s.add(job)
    env.source.postings = [posting("https://jobs.example/adyen/777", company_id=env.adyen_id)]
    assert fetch(env).reposts == 0


def test_stale_jobs_age_out(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)
    with session_scope(env.settings) as s:
        job = s.exec(select(Job)).one()
        job.last_seen_at = utcnow() - timedelta(days=pipeline.STALE_DAYS + 1)
        s.add(job)
    env.source.postings = []
    assert fetch(env).closed == 1


def test_closed_opening_keeps_its_lead_untouched(env):
    env.source.complete = {env.adyen_id}
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)
    pipeline.run_score(env.settings)
    before = all_rows(env, Lead)[0]
    env.source.postings = []
    fetch(env)
    pipeline.run_score(env.settings)
    after = all_rows(env, Lead)[0]
    assert (after.score, after.job_id, after.status) == (before.score, before.job_id, "new")


# ------------------------------------------------------------------ score ---

def test_score_creates_a_lead_with_rank_and_reasons(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)
    stats = pipeline.run_score(env.settings)
    lead = all_rows(env, Lead)[0]
    assert stats.created == 1 and stats.by_decision == {"skip": 1}
    assert lead.score == 4 and lead.decision == "skip"
    assert lead.rank == pytest.approx(4.6)                 # score + NL weight
    assert len(lead.reason_list()) == 7
    sponsor = lead.reason_list()[0]
    assert sponsor["points"] == 1 and "Adyen N.V." in sponsor["detail"]


def test_score_only_touches_unscored_jobs_unless_asked(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)
    assert pipeline.run_score(env.settings).scored == 1
    assert pipeline.run_score(env.settings).scored == 0
    assert pipeline.run_score(env.settings, rescore_all=True).scored == 1


def test_confirming_footprint_rescoring_lifts_the_lead_and_keeps_its_status(env):
    env.source.postings = [posting(company_id=env.adyen_id)]
    fetch(env)
    pipeline.run_score(env.settings)
    with session_scope(env.settings) as s:
        lead = s.exec(select(Lead)).one()
        lead.status = "drafted"
        s.add(lead)
        company = s.get(Company, env.adyen_id)
        company.footprint_confirmed = True
        s.add(company)
    assert pipeline.rescore_company(env.settings, env.adyen_id) == 1
    lead = all_rows(env, Lead)[0]
    assert lead.score == 5 and lead.decision == "apply_with_referral"
    assert lead.status == "drafted"


def test_region_weight_orders_equal_scores(env):
    env.source.postings = [
        posting("https://jobs.example/adyen/1", location="Berlin", company_id=env.adyen_id),
        posting("https://jobs.example/adyen/2", location="Dubai, UAE", company_id=env.adyen_id,
                title="Data Engineer"),
        posting("https://jobs.example/adyen/3", location="Amsterdam", company_id=env.adyen_id,
                title="Analytics Engineer"),
    ]
    fetch(env)
    pipeline.run_score(env.settings)
    with session_scope(env.settings) as s:
        company = s.get(Company, env.adyen_id)
        company.sponsor_confirmed = True         # level the sponsor point across regions
        company.aliases = dumps([])
        s.add(company)
    pipeline.rescore_company(env.settings, env.adyen_id)
    leads = sorted(all_rows(env, Lead), key=lambda lead: -lead.rank)
    regions = [lead.dedupe_key.rsplit("|", 1)[-1] for lead in leads]
    assert regions[0] in ("DE", "AE")            # DE/AE keep the salary point NL loses
    by_region = {lead.dedupe_key.rsplit("|", 1)[-1]: lead for lead in leads}
    assert by_region["NL"].rank - by_region["NL"].score == pytest.approx(0.6)
    assert by_region["DE"].rank - by_region["DE"].score == pytest.approx(0.2)


def test_build_context_lists_verified_boards_and_careers_sites(env):
    with session_scope(env.settings) as s:
        adyen = s.get(Company, env.adyen_id)
        adyen.ats_extra = dumps({"boards": [
            {"ats": "greenhouse", "token": "adyen", "verified": True, "extra": {}},
            {"ats": "greenhouse", "token": "adyen-empty", "verified": False, "extra": {}}]})
        s.add(adyen)
        s.add(Company(name="ASML", norm_name="asml", is_seed=True,
                      careers_url="https://www.asml.com/en/careers"))
        s.add(Company(name="Random Aggregator Co", norm_name="random aggregator",
                      careers_url="https://random.example/careers"))
    with session_scope(env.settings) as s:
        ctx = pipeline.build_context(s, env.settings, env.client)
    assert [(b.company, b.token) for b in ctx.boards] == [("Adyen", "adyen")]
    assert [b.company for b in ctx.careers_sites] == ["ASML"]     # seeds without an API board
