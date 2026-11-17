"""Workable public widget API.

https://apply.workable.com/api/v1/widget/accounts/{token}?details=true
Unauthenticated; apply.workable.com/robots.txt allows it.
"""

from __future__ import annotations

from typing import Any

from ..textutil import html_to_text
from .base import CompanyBoard, FetchContext, JobPosting, parse_datetime

SOURCE = "workable"
API = "https://apply.workable.com/api/v1/widget/accounts/{token}"


def _location(job: dict[str, Any]) -> tuple[str, str | None]:
    places = [p for p in job.get("locations") or [] if not p.get("hidden")]
    if not places:
        places = [{"city": job.get("city"), "region": job.get("state"),
                   "country": job.get("country"), "countryCode": None}]
    parts, codes = [], []
    for place in places:
        bits = [place.get("city"), place.get("region"), place.get("country")]
        text = ", ".join(dict.fromkeys(b for b in bits if b))
        if text:
            parts.append(text)
        if place.get("countryCode"):
            codes.append(place["countryCode"].upper())
    return "; ".join(parts), (codes[0] if len(set(codes)) == 1 else None)


def parse(payload: dict[str, Any], company: str, token: str,
          company_id: int | None = None) -> list[JobPosting]:
    postings: list[JobPosting] = []
    for job in payload.get("jobs") or []:
        url = job.get("url") or job.get("shortlink")
        title = (job.get("title") or "").strip()
        if not url or not title:
            continue
        location, code = _location(job)
        postings.append(JobPosting(
            source=SOURCE, source_type="ats",
            external_id=str(job.get("shortcode") or job.get("code") or url),
            company=company, title=title, location=location, url=url,
            apply_url=job.get("application_url") or url,
            description=html_to_text(job.get("description")),
            posted_at=parse_datetime(job.get("published_on") or job.get("created_at")),
            country_code=code, remote=bool(job.get("telecommuting")),
            company_id=company_id,
            extra={"board_token": token, "department": job.get("department"),
                   "employment_type": job.get("employment_type")},
        ))
    return postings


def fetch(ctx: FetchContext) -> list[JobPosting]:
    postings: list[JobPosting] = []
    for board in ctx.boards_for(SOURCE):
        try:
            response = ctx.client.get(API.format(token=board.token), params={"details": "true"})
            if response.status_code != 200:
                raise RuntimeError(f"answered {response.status_code}")
            found = parse(response.json(), board.company, board.token, board.company_id)
        except Exception as exc:  # noqa: BLE001 - one bad board must not stop the run
            ctx.warn(f"workable {board.company} ({board.token}): {exc}")
            continue
        ctx.count(SOURCE, len(found))
        ctx.complete.add((SOURCE, board.company_id))
        postings.extend(found)
    return postings
