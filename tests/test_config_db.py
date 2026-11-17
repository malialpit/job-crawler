from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from sponsorjobs.config import Profile, Settings, StandardAnswer, is_placeholder
from sponsorjobs.db import (
    Application,
    Company,
    Job,
    Lead,
    SponsorRecord,
    init_db,
    session_scope,
    to_utc,
)


def test_shipped_config_matches_the_brief(settings: Settings):
    assert {k: r.weight for k, r in settings.regions.items()} == {"NL": 0.6, "DE": 0.2, "AE": 0.2}
    assert "forward deployed engineer" in settings.titles
    assert "langchain" in settings.must_have_any
    assert settings.max_age_days == 30
    assert settings.salary_floor["NL"].amount == 4357
    assert settings.salary_floor["NL"].period == "month"
    assert settings.salary_floor["DE"].amount == 45934
    assert settings.salary_floor["DE"].period == "year"
    assert settings.salary_floor["AE"] is None
    assert len(settings.seed_companies) == 22
    assert {s.name for s in settings.seed_companies} >= {"Databricks", "Booking.com", "bol"}


def test_defaults_work_without_a_config_file(tmp_path):
    s = Settings()
    assert s.regions["NL"].weight == 0.6
    assert s.sources["smartrecruiters"].enabled is False
    assert s.source_enabled("greenhouse") is True
    assert s.region_weight("NL") > s.region_weight("DE")
    assert s.region_weight(None) == 0.0


def test_paths_live_under_the_data_dir(settings: Settings):
    assert settings.db_path.parent == settings.data_dir
    assert settings.browser_dir.parent == settings.data_dir
    assert settings.resolve("templates/cover_nl.tex") == settings.root / "templates/cover_nl.tex"
    assert settings.resolve("/abs/file.tex").as_posix() == "/abs/file.tex"


def test_placeholders_are_never_real_values():
    assert is_placeholder("PLACEHOLDER full name")
    assert is_placeholder("todo: fill in")
    assert is_placeholder("")
    assert is_placeholder(None)
    assert not is_placeholder("Alpit Mali")
    p = Profile()
    assert p.value("email") is None
    assert p.cv_for("NL") is None


def test_profile_yes_no_and_region_answers(profile: Profile):
    assert profile.work_authorisation["requires_sponsorship"] == "Yes"
    assert profile.cv_for("nl").name == "cv_dummy.pdf"
    answer = StandardAnswer(key="k", patterns=["x"], answer={"NL": "hsm", "default": "other"})
    assert answer.for_region("NL") == "hsm"
    assert answer.for_region("AE") == "other"
    assert StandardAnswer(key="k", patterns=["x"], answer="same").for_region("DE") == "same"


def test_to_utc():
    ist = datetime(2026, 11, 17, 8, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert to_utc(ist) == datetime(2026, 11, 17, 2, 30, tzinfo=UTC)
    assert to_utc(None) is None
    assert to_utc(datetime(2026, 1, 1)) == datetime(2026, 1, 1, tzinfo=UTC)


def test_tables_round_trip(settings: Settings):
    init_db(settings)
    with session_scope(settings) as s:
        company = Company(name="Adyen", norm_name="adyen", is_seed=True)
        s.add(company)
        s.flush()
        job = Job(company_id=company.id, company_name="Adyen", title="Data Engineer",
                  norm_title="data engineer", region="NL", source="greenhouse",
                  url="https://example.com/jobs/1", dedupe_key="adyen|data engineer|NL")
        s.add(job)
        s.flush()
        lead = Lead(dedupe_key=job.dedupe_key, job_id=job.id, score=5,
                    decision="apply_with_referral", reasons='[{"check": "no_fee", "points": 1}]')
        s.add(lead)
        s.flush()
        s.add(Application(lead_id=lead.id, followup_due=date(2026, 11, 24)))
        s.add(SponsorRecord(register_name="ind_nl", name="Adyen N.V.", norm_name="adyen"))

    with session_scope(settings) as s:
        lead = s.exec(select(Lead)).one()
        assert lead.reason_list()[0]["check"] == "no_fee"
        assert s.exec(select(Application)).one().followup_due == date(2026, 11, 24)
        assert s.exec(select(SponsorRecord)).one().register_name == "ind_nl"
        job = s.exec(select(Job)).one()
        assert job.first_seen_at.tzinfo is not None      # aware UTC survives the round trip
        assert s.exec(select(Company)).one().alias_list() == []


def test_job_url_is_unique(settings: Settings):
    init_db(settings)
    with pytest.raises(IntegrityError):
        with session_scope(settings) as s:
            company = Company(name="Adyen", norm_name="adyen")
            s.add(company)
            s.flush()
            for _ in range(2):
                s.add(Job(company_id=company.id, company_name="Adyen", title="Data Engineer",
                          norm_title="data engineer", region="NL", source="greenhouse",
                          url="https://example.com/jobs/1", dedupe_key="k"))
