"""careers_sitemap, relocate_me, eures, workable and smartrecruiters.

EURES, relocate.me and ING fixtures are trimmed captures of live responses. The Workable
and SmartRecruiters fixtures are hand-written in the shape of their public APIs (no seed
company uses Workable, and SmartRecruiters' robots.txt rules out a live capture).
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime

import httpx
import pytest

from sponsorjobs.sources import careers_sitemap, eures, relocate_me, smartrecruiters, workable
from sponsorjobs.sources.base import CompanyBoard, FetchContext
from sponsorjobs.sources.hints import UrlHinter

from .conftest import fixture_json, fixture_text, make_client


# ---------------------------------------------------------------- url hints ---

@pytest.mark.parametrize("url, worth", [
    ("https://careers.ing.com/en/job/amsterdam/senior-data-engineer/3121/46978", True),
    ("https://www.asml.com/en/careers/find-your-job/machine-learning-engineer-j00277", True),
    ("https://jobs.picnic.app/en/vacancies/J4RU/engineering/ai-platform-engineer/amsterdam/north-holland/netherlands", True),
    ("https://careers.ing.com/en/job/sydney/senior-data-engineer/3121/46978", False),       # elsewhere
    ("https://careers.ing.com/en/job/amsterdam/customer-care-specialist/3121/1", False),    # not a role
    ("https://careers.ing.com/en/job/amsterdam/data-engineer-internship/3121/2", False),    # intern
    ("https://www.asml.com/en/careers/find-your-job/customer-support-engineer-j002769", False),
])
def test_url_hints(settings, url, worth):
    assert UrlHinter(settings).hint(url).worth_fetching is worth


def test_target_place_ranks_first(settings):
    hinter = UrlHinter(settings)
    berlin = hinter.hint("https://x.example/jobs/berlin/data-engineer/1")
    unknown = hinter.hint("https://x.example/jobs/data-engineer-python/2")
    assert berlin.rank < unknown.rank


# ------------------------------------------------------------ careers_sitemap ---

INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://careers.acme.example/sitemap/blog.xml</loc></sitemap>
  <sitemap><loc>https://careers.acme.example/sitemap/vacancies.xml</loc></sitemap>
</sitemapindex>"""
URLSET = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://careers.acme.example/jobs</loc></url>
  <url><loc>https://careers.acme.example/en/job/amsterdam/senior-data-engineer/3121/1001</loc><lastmod>2026-11-10</lastmod></url>
  <url><loc>https://careers.acme.example/en/job/sydney/senior-data-engineer/3121/1002</loc></url>
  <url><loc>https://careers.acme.example/en/job/amsterdam/office-manager/3121/1003</loc></url>
  <url><loc>https://careers.acme.example/en/job/berlin/machine-learning-engineer/3121/1004</loc></url>
  <url><loc>https://careers.acme.example/en/job/amsterdam/ai-engineer/3121/1005</loc></url>
  <url><loc>https://careers.acme.example/about-us</loc></url>
</urlset>"""
FALLBACK_PAGE = """<html><head><meta property="og:title" content="ML Engineer | Acme"></head>
<body><header>Menu</header><main><h1>Machine Learning Engineer</h1>
<p>Location: Berlin, Germany</p><p>You train models in Python and ship them.</p></main>
<footer>Cookies</footer></body></html>"""


def test_parse_sitemap_index_and_urlset():
    children, pages = careers_sitemap.parse_sitemap(INDEX)
    assert children[1].endswith("vacancies.xml") and pages == []
    children, pages = careers_sitemap.parse_sitemap(URLSET)
    assert children == [] and len(pages) == 7
    assert pages[1] == ("https://careers.acme.example/en/job/amsterdam/senior-data-engineer/3121/1001",
                        "2026-11-10")


@pytest.mark.parametrize("url, expected", [
    ("https://careers.acme.example/en/job/amsterdam/senior-data-engineer/3121/1001", True),
    ("https://www.asml.com/en/careers/find-your-job/data-engineer-j00276930", True),
    ("https://jobs.mollie.com/vacancies/469128ef-c306-413f-b2f8-145bffe5322c", True),
    ("https://careers.acme.example/jobs", False),
    ("https://careers.acme.example/jobs?page=2", False),
    ("https://careers.acme.example/about-us", False),
])
def test_is_job_url(url, expected):
    assert careers_sitemap.is_job_url(url, "https://careers.acme.example/jobs") is expected


def test_json_ld_job_page_from_ing():
    site = CompanyBoard(5, "ING", "workday", "ing", {}, "https://careers.ing.com")
    url = "https://careers.ing.com/en/job/sydney/x/3121/46978688576"
    [job] = careers_sitemap.parse_job_page(fixture_text("ing_job.html"), url, site)
    assert job.title == "Learning & Capability Consultant - 12 months fixed term contract"
    assert job.company == "ING" and job.company_id == 5
    assert job.location == "Sydney, AU" and job.country_code == "AU"
    assert job.posted_at == datetime(2026, 11, 17, tzinfo=UTC)
    assert job.salary is None                        # ING publishes an empty salary object
    assert job.url == url and job.source_type == "careers"
    assert job.description.startswith("At ING")


def test_fallback_page_without_json_ld(settings):
    site = CompanyBoard(6, "Acme", "custom", "", {}, "https://careers.acme.example/jobs")
    [job] = careers_sitemap.parse_job_page(
        FALLBACK_PAGE, "https://careers.acme.example/en/job/berlin/ml/1", site, UrlHinter(settings))
    assert job.title == "Machine Learning Engineer"
    assert job.location == "Berlin, Germany"
    assert "train models in Python" in job.description
    assert "Cookies" not in job.description and "Menu" not in job.description
    assert job.posted_at is None and job.extra["parsed"] == "html-fallback"


def test_fallback_location_comes_from_the_url_when_unlabelled(settings):
    site = CompanyBoard(6, "Picnic", "custom", "", {}, "https://jobs.picnic.app/en")
    page = "<html><body><main><h1>AI Platform Engineer</h1><p>Python</p></main></body></html>"
    url = "https://jobs.picnic.app/en/vacancies/J4/engineering/ai-platform-engineer/amsterdam/north-holland/netherlands"
    [job] = careers_sitemap.parse_job_page(page, url, site, UrlHinter(settings))
    assert job.location == "Amsterdam, Holland, Netherlands"


class CareersSite:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        if url in self.pages:
            return httpx.Response(200, text=self.pages[url])
        return httpx.Response(404)


def _site_pages() -> dict[str, str]:
    job = fixture_text("ing_job.html")
    return {
        "https://careers.acme.example/robots.txt":
            "User-agent: *\nDisallow: /private/\nSitemap: https://careers.acme.example/sitemap_index.xml\n",
        "https://careers.acme.example/sitemap_index.xml": INDEX,
        "https://careers.acme.example/sitemap/vacancies.xml": URLSET,
        "https://careers.acme.example/en/job/amsterdam/senior-data-engineer/3121/1001": job,
        "https://careers.acme.example/en/job/berlin/machine-learning-engineer/3121/1004": FALLBACK_PAGE,
        "https://careers.acme.example/en/job/amsterdam/ai-engineer/3121/1005": job,
    }


def _ctx(settings, handler, known=()):
    ctx = FetchContext(settings, make_client(settings, handler))
    ctx.careers_sites = [CompanyBoard(9, "Acme", "custom", "", {}, "https://careers.acme.example/jobs")]
    ctx.known_urls = set(known)
    return ctx


def test_careers_sitemap_fetch_end_to_end(settings):
    site = CareersSite(_site_pages())
    known = "https://careers.acme.example/en/job/amsterdam/ai-engineer/3121/1005"
    ctx = _ctx(settings, site, known=[known])
    postings = careers_sitemap.fetch(ctx)

    fetched = {p.url for p in postings}
    assert fetched == {"https://careers.acme.example/en/job/amsterdam/senior-data-engineer/3121/1001",
                       "https://careers.acme.example/en/job/berlin/machine-learning-engineer/3121/1004"}
    assert all(p.company == "Acme" and p.company_id == 9 for p in postings)
    assert ctx.still_listed == {known}                   # known page: kept open, not refetched
    assert not any("blog.xml" in c for c in site.calls)  # blog sitemaps are skipped
    assert not any("sydney" in c or "office-manager" in c for c in site.calls)
    assert ctx.raw_counts["careers_sitemap"] == 5        # job URLs in the sitemap
    assert ("careers_sitemap", 9) in ctx.complete

    # A second run skips pages it opened in the last two weeks.
    site.calls.clear()
    careers_sitemap.fetch(_ctx(settings, site))
    assert not any("/3121/1001" in c or "/3121/1004" in c for c in site.calls)


def test_careers_sitemap_respects_the_page_budget(settings):
    settings.sources["careers_sitemap"].max_pages = 1
    ctx = _ctx(settings, CareersSite(_site_pages()))
    assert len(careers_sitemap.fetch(ctx)) == 1
    assert ("careers_sitemap", 9) not in ctx.complete    # cut short: closes nothing


def test_careers_sitemap_without_a_sitemap(settings):
    ctx = _ctx(settings, CareersSite({"https://careers.acme.example/robots.txt": "User-agent: *\n"}))
    assert careers_sitemap.fetch(ctx) == []
    assert ctx.complete == set()


# ---------------------------------------------------------------- relocate_me ---

def test_relocate_listing_links():
    links = relocate_me.parse_listing(fixture_text("relocate_listing.html"))
    by_id = {link["id"]: link for link in links}
    picnic = by_id["10314"]
    assert picnic["url"] == ("https://relocate.me/netherlands/amsterdam/picnic/"
                             "software-engineer-java-warehouse-automation-10314")
    assert (picnic["country"], picnic["city"], picnic["company"]) == ("netherlands", "amsterdam", "picnic")
    assert "10080" in by_id                                  # remote listings are parsed too
    assert all("page=2" not in link["url"] for link in links)


def test_relocate_job_page():
    link = {"url": "https://relocate.me/netherlands/amsterdam/picnic/software-engineer-java-10314",
            "country": "netherlands", "city": "amsterdam", "company": "picnic",
            "slug": "software-engineer-java-10314", "id": "10314"}
    job = relocate_me.parse_job_page(fixture_text("relocate_job.html"), link)
    assert job.title == "Software Engineer (Java) - Warehouse Automation"
    assert job.company == "Picnic"
    assert job.location == "Amsterdam, Netherlands"
    assert job.posted_at == datetime(2026, 11, 9, tzinfo=UTC)
    assert job.source_type == "aggregator" and job.external_id == "10314"
    assert job.url == link["url"]
    assert "<" not in job.description and len(job.description) > 200


def test_relocate_fetch_opens_only_promising_target_jobs(settings):
    listing = fixture_text("relocate_listing.html")
    job_page = fixture_text("relocate_job.html")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /manager/\n")
        if url == relocate_me.LISTING:
            return httpx.Response(200, text=listing)
        if "page=" in url:
            return httpx.Response(200, text="<html></html>")    # no more jobs
        return httpx.Response(200, text=job_page)

    ctx = FetchContext(settings, make_client(settings, handler))
    known = "https://relocate.me/netherlands/amsterdam/acme/senior-data-engineer-10400"
    ctx.known_urls = {known}
    postings = relocate_me.fetch(ctx)
    opened = [c for c in calls if "/netherlands/" in c or "/germany/" in c or "/japan/" in c]
    # The Java warehouse role is not a target (one role word); the data engineer is
    # already known; the Berlin intern is excluded; Tokyo is not a target country.
    assert opened == []
    assert postings == []
    assert ctx.still_listed == {known}
    assert ctx.raw_counts["relocate_me"] == 10


# ---------------------------------------------------------------------- eures ---

def test_eures_parse_real_records():
    postings = eures.parse(fixture_json("eures_search.json"))
    assert [p.company for p in postings] == ["BORA Lüftungstechnik GmbH", "inovex GmbH", "T-pion"]
    first = postings[0]
    assert first.title.startswith("Data Engineer (all genders)")
    assert (first.location, first.country_code) == ("Germany", "DE")
    assert first.url.startswith("https://europa.eu/eures/portal/jv-se/jv-details/")
    assert first.posted_at.year == 2026 and first.source_type == "aggregator"
    assert postings[2].country_code == "NL"


def test_eures_prefers_the_english_translation_and_keeps_unnamed_employers_blank():
    payload = fixture_json("eures_search.json")
    record = copy.deepcopy(payload["jvs"][0])
    record["id"] = "synthetic-1"
    record["translations"]["en"] = {"title": "Data Engineer", "description": "<p>English text</p>"}
    record["employer"]["name"] = None
    [job] = eures.parse({"jvs": [record]})
    assert (job.title, job.description) == ("Data Engineer", "English text")
    assert job.company == ""                                  # the pipeline drops these


def test_eures_fetch_pages_and_dedupes(settings):
    settings.titles = ["data engineer", "senior data engineer"]
    settings.sources["eures"].max_results = 100
    record = fixture_json("eures_search.json")["jvs"][0]
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        body = json.loads(request.content)
        bodies.append(body)
        if body["page"] == 1:
            jvs = []
            for i in range(eures.PAGE_SIZE):
                jv = copy.deepcopy(record)
                jv["id"] = f"job-{i}"
                jvs.append(jv)
            return httpx.Response(200, json={"jvs": jvs})
        return httpx.Response(200, json={"jvs": [record]})       # short page ends paging

    ctx = FetchContext(settings, make_client(settings, handler))
    postings = eures.fetch(ctx)
    assert len(postings) == eures.PAGE_SIZE + 1                 # same ids from both titles merge
    assert [b["page"] for b in bodies] == [1, 2, 1, 2]
    assert bodies[0]["locationCodes"] == ["nl", "de"]           # the UAE is not in EURES
    assert bodies[0]["keywords"][0] == {"keyword": "data engineer", "specificSearchCode": "TITLE"}
    assert bodies[0]["sortSearch"] == "BEST_MATCH"


# -------------------------------------------------------------------- workable ---

def test_workable_parse():
    postings = workable.parse(fixture_json("workable_widget.json"), "Acme Data", "acmedata", 3)
    assert len(postings) == 2
    job = postings[0]
    assert (job.title, job.location, job.country_code) == (
        "Senior Data Engineer", "Amsterdam, North Holland, Netherlands", "NL")
    assert job.apply_url.endswith("/apply") and job.source_type == "ats"
    assert job.posted_at == datetime(2026, 11, 10, tzinfo=UTC)
    assert "Python" in job.description and "<" not in job.description
    assert postings[1].location == "Berlin, Germany" and postings[1].remote is True


def test_workable_fetch_reads_known_boards(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        assert request.url.params["details"] == "true"
        return httpx.Response(200, json=fixture_json("workable_widget.json"))

    ctx = FetchContext(settings, make_client(settings, handler),
                       boards=[CompanyBoard(3, "Acme Data", "workable", "acmedata")])
    assert len(workable.fetch(ctx)) == 2
    assert ctx.complete == {("workable", 3)}


# ------------------------------------------------------------- smartrecruiters ---

def test_smartrecruiters_parse_with_detail():
    listing = fixture_json("smartrecruiters_postings.json")
    detail = fixture_json("smartrecruiters_detail.json")
    postings = smartrecruiters.parse(listing, "AcmeGroup", "Acme Group", 4,
                                     {"744000012345678": detail})
    first, second = postings
    assert (first.title, first.location, first.country_code) == (
        "Machine Learning Engineer", "Dubai, AE", "AE")
    assert first.url == detail["postingUrl"]
    assert first.apply_url.endswith("?oga=true")
    assert "Train models in Python" in first.description
    assert "Visa sponsorship" in first.description
    assert first.posted_at == datetime(2026, 11, 12, 9, 30, tzinfo=UTC)
    assert second.remote is True and second.location.startswith("Remote, Munich")
    assert second.url == "https://jobs.smartrecruiters.com/AcmeGroup/744000099999999"
    assert second.description == ""                       # no detail fetched for it


def test_smartrecruiters_is_off_by_default(settings):
    assert settings.source_enabled("smartrecruiters") is False
