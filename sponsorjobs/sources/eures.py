"""EURES, the European Commission's public job mobility portal.

Uses the JSON endpoint behind the public search page
(https://europa.eu/eures/portal/jv-se/search). No account, no login. EURES covers the
EU and EEA, so it serves NL and DE; the UAE is not part of it.

The title search matches any word of the query, so results are broad; the classifier
does the precise title matching afterwards.
"""

from __future__ import annotations

from typing import Any

from ..textutil import html_to_text
from .base import FetchContext, JobPosting, parse_datetime

SOURCE = "eures"
SEARCH_API = "https://europa.eu/eures/api/jv-searchengine/public/jv-search/search"
DETAIL_URL = "https://europa.eu/eures/portal/jv-se/jv-details/{id}?lang=en"
PAGE_SIZE = 50
COUNTRY_NAMES = {"NL": "Netherlands", "DE": "Germany"}


def search_body(title: str, country_codes: list[str], page: int) -> dict[str, Any]:
    return {
        "resultsPerPage": PAGE_SIZE, "page": page, "sortSearch": "BEST_MATCH",
        "keywords": [{"keyword": title, "specificSearchCode": "TITLE"}],
        "publicationPeriod": "LAST_MONTH", "occupationUris": [], "skillUris": [],
        "requiredExperienceCodes": [], "positionScheduleCodes": [], "sectorCodes": [],
        "educationAndQualificationLevelCodes": [], "positionOfferingCodes": [],
        "locationCodes": [c.lower() for c in country_codes], "euresFlagCodes": [],
        "otherBenefitsCodes": [], "requiredLanguages": [], "minNumberPost": None,
        "sessionId": "sponsorjobs",
    }


def _english(jv: dict[str, Any]) -> tuple[str, str]:
    """Title and description, from the English translation when EURES has one."""
    translations = jv.get("translations") or {}
    english = translations.get("en") if isinstance(translations, dict) else None
    if isinstance(english, dict) and english.get("title"):
        return english.get("title") or "", english.get("description") or ""
    return jv.get("title") or "", jv.get("description") or ""


def parse(payload: dict[str, Any]) -> list[JobPosting]:
    postings: list[JobPosting] = []
    for jv in payload.get("jvs") or []:
        jv_id = jv.get("id")
        title, description = _english(jv)
        if not jv_id or not title.strip():
            continue
        countries = [c.upper() for c in (jv.get("locationMap") or {})]
        location = "; ".join(COUNTRY_NAMES.get(c, c) for c in countries)
        employer = (jv.get("employer") or {}).get("name") or ""
        url = DETAIL_URL.format(id=jv_id)
        postings.append(JobPosting(
            source=SOURCE, source_type="aggregator", external_id=str(jv_id),
            company=employer.strip(), title=title.strip(), location=location, url=url,
            apply_url=url, description=html_to_text(description),
            posted_at=parse_datetime(jv.get("creationDate")),
            country_code=countries[0] if len(countries) == 1 else None,
            extra={"nuts": jv.get("locationMap"), "posts": jv.get("numberOfPosts")},
        ))
    return postings


def fetch(ctx: FetchContext) -> list[JobPosting]:
    cfg = ctx.settings.sources.get(SOURCE)
    max_results = cfg.max_results if cfg and cfg.max_results else 100
    countries = [c for c in ctx.settings.regions if c in COUNTRY_NAMES]
    if not countries:
        return []
    postings: dict[str, JobPosting] = {}
    for title in ctx.settings.titles:
        page, collected = 1, 0
        while collected < max_results:
            response = ctx.client.post(SEARCH_API, json=search_body(title, countries, page),
                                       headers={"Accept": "application/json"})
            if response.status_code != 200:
                ctx.warn(f"eures '{title}': search answered {response.status_code}")
                break
            batch = parse(response.json())
            if not batch:
                break
            for posting in batch:
                postings.setdefault(posting.url, posting)
            collected += len(batch)
            if len(batch) < PAGE_SIZE:
                break
            page += 1
    found = list(postings.values())
    ctx.count(SOURCE, len(found))
    return found
