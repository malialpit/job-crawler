"""Greenhouse and Lever parsers against saved responses from the live APIs."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from sponsorjobs.sources import greenhouse, lever
from sponsorjobs.sources.base import CompanyBoard, FetchContext, parse_datetime
from sponsorjobs.textutil import html_to_text

from .conftest import fixture_json, make_client


# ------------------------------------------------------------ greenhouse ---

def test_greenhouse_parses_every_job_in_the_fixture():
    postings = greenhouse.parse(fixture_json("greenhouse_adyen.json"), "Adyen", "adyen", 7)
    assert len(postings) == 8
    by_id = {p.external_id: p for p in postings}
    job = by_id["6919020"]
    assert job.title == "Senior Data Engineer"
    assert job.location == "Amsterdam"
    assert job.company == "Adyen" and job.company_id == 7
    assert job.source == "greenhouse" and job.source_type == "ats"
    assert job.url.startswith("https://")
    assert job.apply_url == job.url
    assert job.extra["board_token"] == "adyen"


def test_greenhouse_uses_first_published_not_updated_at():
    postings = greenhouse.parse(fixture_json("greenhouse_adyen.json"), "Adyen", "adyen")
    job = next(p for p in postings if p.external_id == "6919020")
    # first_published 2025-06-27T06:11:52-04:00, converted to UTC
    assert job.posted_at == datetime(2025, 6, 27, 10, 11, 52, tzinfo=UTC)


def test_greenhouse_description_is_clean_text():
    postings = greenhouse.parse(fixture_json("greenhouse_adyen.json"), "Adyen", "adyen")
    text = postings[0].description
    assert text.startswith("This is Adyen")
    assert "<" not in text and "&lt;" not in text and "&amp;" not in text
    assert len(text) > 1000


def test_greenhouse_reads_pay_transparency_ranges():
    postings = greenhouse.parse(fixture_json("greenhouse_adyen.json"), "Adyen", "adyen")
    paid = next(p for p in postings if p.external_id == "8376508")
    assert paid.salary.minimum == 78300.0
    assert paid.salary.maximum == 122550.0
    assert paid.salary.currency == "EUR"
    assert paid.salary.period == "year"
    assert all(p.salary is None for p in postings if p.external_id != "8376508")


def test_greenhouse_skips_jobs_without_url_or_title():
    payload = {"jobs": [{"id": 1, "title": "", "absolute_url": "https://x/1"},
                        {"id": 2, "title": "Data Engineer"},
                        {"id": 3, "title": "Data Engineer", "absolute_url": "https://x/3",
                         "location": {"name": "Remote - Netherlands"}}]}
    postings = greenhouse.parse(payload, "X", "x")
    assert [p.external_id for p in postings] == ["3"]
    assert postings[0].remote is True
    assert greenhouse.parse({}, "X", "x") == []


def test_greenhouse_exposes_the_legal_entity_when_the_board_publishes_it():
    payload = {"jobs": [{"id": 9, "title": "Solutions Engineer", "absolute_url": "https://x/9",
                         "metadata": [{"name": "Company Assignment",
                                       "value": "Databricks B.V."}]}]}
    assert greenhouse.parse(payload, "Databricks", "databricks")[0].extra["legal_entity"] \
        == "Databricks B.V."


def _board_site(calls: list[str], status: dict[str, int] | None = None):
    status = status or {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /embed/\n")
        # /v1/boards/{token}/jobs for Greenhouse, /v0/postings/{token} for Lever
        parts = request.url.path.strip("/").split("/")
        token = parts[2]
        if status.get(token, 200) != 200:
            return httpx.Response(status[token])
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=fixture_json("greenhouse_adyen.json"))
        return httpx.Response(200, json=fixture_json("lever_palantir.json"))

    return handler


def test_greenhouse_fetch_reads_each_board_and_survives_a_bad_one(settings):
    calls: list[str] = []
    client = make_client(settings, _board_site(calls, {"broken": 500}))
    ctx = FetchContext(settings, client, boards=[
        CompanyBoard(1, "Adyen", "greenhouse", "adyen"),
        CompanyBoard(2, "Broken Co", "greenhouse", "broken"),
        CompanyBoard(3, "Lever Co", "lever", "leverco"),
    ])
    postings = greenhouse.fetch(ctx)
    assert len(postings) == 8
    assert ctx.raw_counts == {"greenhouse": 8}
    assert ("greenhouse", 1) in ctx.complete
    assert ("greenhouse", 2) not in ctx.complete        # failed read: nothing gets closed
    assert any("Broken Co" in w for w in ctx.warnings)
    assert any("content=true" in c for c in calls)
    assert not any("leverco" in c for c in calls)        # other ATS boards are not touched


# ----------------------------------------------------------------- lever ---

def test_lever_parses_the_fixture():
    postings = lever.parse(fixture_json("lever_palantir.json"), "Palantir", "palantir", 4)
    assert len(postings) == 2
    job = postings[0]
    assert job.title == "Workplace Operations Analyst"
    assert job.location == "Abu Dhabi, United Arab Emirates"
    assert job.country_code == "AE"
    assert job.source == "lever" and job.source_type == "ats"
    assert job.url == "https://jobs.lever.co/palantir/e6be4159-c8d1-481d-ad15-13274861b795"
    assert job.apply_url == job.url + "/apply"
    assert job.posted_at == datetime(2026, 7, 29, 16, 32, 24, 185000, tzinfo=UTC)
    assert job.remote is False
    assert job.extra["team"] == "Core Operations"
    assert postings[1].remote is True


def test_lever_description_joins_body_lists_and_closing():
    job = lever.parse(fixture_json("lever_palantir.json"), "Palantir", "palantir")[0]
    assert job.description.startswith("A World-Changing Company")
    assert "<" not in job.description
    assert len(job.description) > 2000


def test_lever_salary_range_and_intervals():
    payload = [{
        "id": "abc", "text": "Data Engineer", "hostedUrl": "https://jobs.lever.co/acme/abc",
        "categories": {"location": "Berlin", "allLocations": ["Berlin", "Munich"]},
        "createdAt": 1785342744185, "country": "DE", "workplaceType": "hybrid",
        "descriptionPlain": "Build pipelines.",
        "lists": [{"text": "What you will do", "content": "<li>Ship Spark jobs</li>"}],
        "additionalPlain": "We sponsor visas.",
        "salaryRange": {"min": 70000, "max": 90000, "currency": "EUR",
                        "interval": "per-year-salary"},
    }]
    job = lever.parse(payload, "Acme", "acme")[0]
    assert (job.salary.minimum, job.salary.maximum) == (70000, 90000)
    assert job.salary.currency == "EUR" and job.salary.period == "year"
    assert job.location == "Berlin; Munich"
    assert "What you will do" in job.description and "Ship Spark jobs" in job.description
    assert job.description.endswith("We sponsor visas.")
    assert job.apply_url == "https://jobs.lever.co/acme/abc/apply"

    payload[0]["salaryRange"]["interval"] = "per-month-salary"
    assert lever.parse(payload, "Acme", "acme")[0].salary.period == "month"
    payload[0].pop("salaryRange")
    assert lever.parse(payload, "Acme", "acme")[0].salary is None


def test_lever_fetch_uses_the_eu_instance_when_told(settings):
    calls: list[str] = []
    client = make_client(settings, _board_site(calls))
    ctx = FetchContext(settings, client, boards=[
        CompanyBoard(1, "Global Co", "lever", "globalco"),
        CompanyBoard(2, "Euro Co", "lever", "euroco", {"lever_region": "eu"}),
    ])
    postings = lever.fetch(ctx)
    assert len(postings) == 4
    assert any(c.startswith("https://api.lever.co/v0/postings/globalco") for c in calls)
    assert any(c.startswith("https://api.eu.lever.co/v0/postings/euroco") for c in calls)
    assert ctx.complete == {("lever", 1), ("lever", 2)}


# ---------------------------------------------------------------- helpers ---

def test_parse_datetime_variants():
    assert parse_datetime("2026-11-16T17:44:11-05:00") == datetime(2026, 11, 16, 22, 44, 11,
                                                                 tzinfo=UTC)
    assert parse_datetime("2026-11-01T10:00:00.000Z") == datetime(2026, 11, 1, 10, tzinfo=UTC)
    assert parse_datetime(1785342744185).year == 2026          # epoch milliseconds
    assert parse_datetime("1785342744").year == 2026           # epoch seconds as text
    assert parse_datetime("2026-11-05") == datetime(2026, 11, 5, tzinfo=UTC)
    assert parse_datetime("") is None and parse_datetime(None) is None
    assert parse_datetime("not a date") is None


def test_html_to_text_handles_escaped_and_plain_markup():
    escaped = "&lt;p&gt;Fish &amp;amp; chips&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;/ul&gt;"
    assert html_to_text(escaped) == "Fish & chips\n\n- Python"
    assert html_to_text("<p>One</p><p>Two</p><script>x()</script>") == "One\n\nTwo"
    assert html_to_text("plain &amp; simple") == "plain & simple"
    assert html_to_text(None) == ""
