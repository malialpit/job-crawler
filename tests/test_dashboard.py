"""Smoke test: the dashboard renders leads and its buttons work, headless."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import select
from streamlit.testing.v1 import AppTest

from sponsorjobs.config import ROOT
from sponsorjobs.db import Application, Company, Job, Lead, dumps, init_db, session_scope, utcnow

APP = str(ROOT / "dashboard" / "app.py")


@pytest.fixture
def seeded(settings, monkeypatch):
    monkeypatch.setenv("SPONSORJOBS_DATA_DIR", str(settings.data_dir))
    init_db(settings)
    reasons = [{"name": "sponsor_registered", "points": 1, "mode": "auto", "detail": "IND match",
                "pending": False},
               {"name": "company_footprint", "points": 0, "mode": "manual",
                "detail": "check LinkedIn", "pending": True}]
    with session_scope(settings) as s:
        company = Company(name="Adyen", norm_name="adyen", is_seed=True)
        s.add(company)
        s.flush()
        for n, (title, score, decision) in enumerate([
                ("Senior Data Engineer", 6, "apply_with_referral"),
                ("Machine Learning Engineer", 4, "skip")]):
            job = Job(company_id=company.id, company_name="Adyen", title=title, norm_title=title.lower(),
                      region="NL", location="Amsterdam", source="greenhouse",
                      url=f"https://jobs.example/{n}", dedupe_key=f"k{n}",
                      posted_at=utcnow() - timedelta(days=2))
            s.add(job)
            s.flush()
            s.add(Lead(dedupe_key=f"k{n}", job_id=job.id, score=score, decision=decision,
                       rank=score + 0.6, reasons=dumps(reasons)))
    return settings


def test_dashboard_lists_leads_by_score(seeded):
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert at.title[0].value == "Today's leads"
    frame = at.dataframe[0].value
    assert list(frame["title"]) == ["Senior Data Engineer", "Machine Learning Engineer"]
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Leads shown"] == "2"
    assert metrics["Apply with referral"] == "1"
    assert metrics["Reach 5+ once confirmed"] == "1"


def test_dashboard_filters_by_score(seeded):
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.sidebar.slider[0].set_value(5).run()
    assert list(at.dataframe[0].value["title"]) == ["Senior Data Engineer"]


def test_mark_applied_and_skip_from_the_tracker(seeded):
    from sponsorjobs import tracker

    with session_scope(seeded) as s:
        first, second = s.exec(select(Lead).order_by(Lead.id)).all()
    logged = tracker.mark_applied(seeded, first.id, "referral from a friend")
    assert logged.application.followup_due == utcnow().date() + timedelta(days=7)
    tracker.mark_skipped(seeded, second.id)
    with session_scope(seeded) as s:
        assert s.get(Lead, first.id).status == "applied"
        assert s.get(Lead, second.id).status == "skipped"
        assert s.exec(select(Application)).one().note == "referral from a friend"
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert at.dataframe[0].value.empty or len(at.dataframe[0].value) == 0   # default status filter
