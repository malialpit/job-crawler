"""relocate.me: an aggregator of jobs that come with relocation support.

HTML source, so robots.txt applies (PoliteClient checks it on every request). The
listing at /international-jobs?page=N links to job pages shaped like
/{country}/{city}/{company}/{title-slug}-{id}; country and title are read from the link,
and only promising pages are opened for their JSON-LD JobPosting.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from ..http import BlockedHostError, RobotsDisallowed
from ..textutil import fold
from .base import FetchContext, JobPosting
from .hints import UrlHinter
from .jsonld import find_job_postings, to_posting

SOURCE = "relocate_me"
BASE = "https://relocate.me"
LISTING = BASE + "/international-jobs"
MAX_DETAIL_PAGES = 60
# "... | Relocate.me" and "... | Relocation Offered"
_SUFFIX = re.compile(r"\s*\|\s*relocat\w*\b.*$", re.I)
_JOB_LINK = re.compile(r'href="((?:https://relocate\.me)?/([a-z0-9-]+)/([a-z0-9-]+)/'
                       r'([a-z0-9-]+)/([a-z0-9-]+-(\d+)))"')


def parse_listing(html_text: str) -> list[dict]:
    """Job links on a listing page: url, country slug, city slug, company slug, id."""
    jobs: dict[str, dict] = {}
    for match in _JOB_LINK.finditer(html_text):
        url = urljoin(BASE, match.group(1))
        jobs.setdefault(url, {
            "url": url, "country": match.group(2), "city": match.group(3),
            "company": match.group(4), "slug": match.group(5), "id": match.group(6),
        })
    return list(jobs.values())


def target_country_slugs(ctx: FetchContext) -> set[str]:
    slugs: set[str] = set()
    for region in ctx.settings.regions.values():
        for name in [region.country, *region.names]:
            slugs.add(re.sub(r"[^a-z0-9]+", "-", fold(name)).strip("-"))
    return slugs


def parse_job_page(html_text: str, link: dict) -> JobPosting | None:
    for item in find_job_postings(html_text):
        posting = to_posting(item, source=SOURCE, source_type="aggregator", page_url=link["url"])
        if posting is None:
            continue
        posting.title = _SUFFIX.sub("", posting.title).strip()
        posting.url = link["url"]
        posting.apply_url = link["url"]
        posting.external_id = link["id"]
        if not posting.location:
            posting.location = f"{link['city'].replace('-', ' ')}, {link['country'].replace('-', ' ')}"
        if not posting.company or posting.company == urlsplit(link["url"]).hostname:
            posting.company = link["company"].replace("-", " ").title()
        return posting
    return None


def _get(ctx: FetchContext, url: str):
    try:
        response = ctx.client.get(url)
    except (RobotsDisallowed, BlockedHostError) as exc:
        ctx.warn(f"relocate_me: {exc}")
        return None
    return response if response.status_code == 200 else None


def fetch(ctx: FetchContext) -> list[JobPosting]:
    cfg = ctx.settings.sources.get(SOURCE)
    max_pages = cfg.max_pages if cfg and cfg.max_pages else 40
    countries = target_country_slugs(ctx)
    hinter = UrlHinter(ctx.settings)

    links: list[dict] = []
    seen_urls: set[str] = set()
    for page in range(1, max_pages + 1):
        response = _get(ctx, LISTING if page == 1 else f"{LISTING}?page={page}")
        if response is None:
            break
        found = [j for j in parse_listing(response.text) if j["url"] not in seen_urls]
        if not found:
            break                                   # past the last page
        for job in found:
            seen_urls.add(job["url"])
        links.extend(found)
    ctx.count(SOURCE, len(links))

    postings: list[JobPosting] = []
    fetched = 0
    for link in links:
        if link["country"] not in countries:
            continue
        if not hinter.hint("/" + link["slug"]).worth_fetching:
            continue
        if link["url"] in ctx.known_urls:
            ctx.still_listed.add(link["url"])
            continue
        if fetched >= MAX_DETAIL_PAGES:
            break
        fetched += 1
        response = _get(ctx, link["url"])
        if response is None:
            continue
        posting = parse_job_page(response.text, link)
        if posting is not None:
            postings.append(posting)
    return postings
