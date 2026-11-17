"""SmartRecruiters public Posting API.

https://api.smartrecruiters.com/v1/companies/{company}/postings
https://api.smartrecruiters.com/v1/companies/{company}/postings/{id}

OFF by default: api.smartrecruiters.com/robots.txt disallows every agent (it only lets
LinkedInBot read /v1/companies/). The API itself is documented for public careers
pages, and robots.txt governs crawlers of HTML, so the owner may switch this on in
config.yaml; it then reads only the documented JSON endpoints, at the same one request
per second. The README explains the choice.
"""

from __future__ import annotations

from typing import Any

from ..textutil import html_to_text, squash
from .base import CompanyBoard, FetchContext, JobPosting, parse_datetime

SOURCE = "smartrecruiters"
LIST_API = "https://api.smartrecruiters.com/v1/companies/{token}/postings"
DETAIL_API = "https://api.smartrecruiters.com/v1/companies/{token}/postings/{id}"
PUBLIC_URL = "https://jobs.smartrecruiters.com/{token}/{id}"
PAGE_SIZE = 100


def _location(item: dict[str, Any]) -> tuple[str, str | None]:
    loc = item.get("location") or {}
    country = str(loc.get("country") or "")
    bits = [loc.get("city"), loc.get("region"), country.upper() if len(country) == 2 else country]
    text = ", ".join(dict.fromkeys(str(b).strip() for b in bits if b))
    if loc.get("remote"):
        text = f"Remote, {text}" if text else "Remote"
    code = (loc.get("country") or "").upper()
    return text, (code if len(code) == 2 else None)


def description(detail: dict[str, Any]) -> str:
    sections = ((detail.get("jobAd") or {}).get("sections") or {})
    parts = []
    for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
        section = sections.get(key) or {}
        title = (section.get("title") or "").strip()
        body = html_to_text(section.get("text"))
        if body:
            parts.append(f"{title}\n{body}" if title else body)
    return squash("\n\n".join(parts))


def parse(listing: dict[str, Any], token: str, company: str | None = None,
          company_id: int | None = None,
          details: dict[str, dict[str, Any]] | None = None) -> list[JobPosting]:
    postings: list[JobPosting] = []
    for item in listing.get("content") or []:
        job_id = str(item.get("id") or "")
        title = (item.get("name") or "").strip()
        if not job_id or not title:
            continue
        detail = (details or {}).get(job_id) or {}
        url = detail.get("postingUrl") or PUBLIC_URL.format(token=token, id=job_id)
        location, code = _location(item)
        postings.append(JobPosting(
            source=SOURCE, source_type="ats", external_id=job_id,
            company=company or (item.get("company") or {}).get("name") or token,
            title=title, location=location, url=url,
            apply_url=detail.get("applyUrl") or url,
            description=description(detail),
            posted_at=parse_datetime(item.get("releasedDate")),
            country_code=code, remote=bool((item.get("location") or {}).get("remote")),
            company_id=company_id,
            extra={"board_token": token, "ref": item.get("ref")},
        ))
    return postings


def fetch(ctx: FetchContext) -> list[JobPosting]:
    postings: list[JobPosting] = []
    for board in ctx.boards_for(SOURCE):
        try:
            listing: dict[str, Any] = {"content": []}
            offset = 0
            while True:
                # robots=False: documented JSON API, enabled only by the owner (see module doc).
                response = ctx.client.get(LIST_API.format(token=board.token), robots=False,
                                          params={"limit": PAGE_SIZE, "offset": offset})
                if response.status_code != 200:
                    raise RuntimeError(f"answered {response.status_code}")
                page = response.json()
                listing["content"].extend(page.get("content") or [])
                offset += PAGE_SIZE
                if offset >= int(page.get("totalFound") or 0):
                    break
            details = {}
            for item in listing["content"]:
                detail = ctx.client.get(DETAIL_API.format(token=board.token, id=item["id"]),
                                        robots=False)
                if detail.status_code == 200:
                    details[str(item["id"])] = detail.json()
            found = parse(listing, board.token, board.company, board.company_id, details)
        except Exception as exc:  # noqa: BLE001 - one bad board must not stop the run
            ctx.warn(f"smartrecruiters {board.company} ({board.token}): {exc}")
            continue
        ctx.count(SOURCE, len(found))
        ctx.complete.add((SOURCE, board.company_id))
        postings.extend(found)
    return postings
