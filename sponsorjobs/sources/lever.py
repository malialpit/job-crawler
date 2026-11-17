"""Lever public postings API.

https://api.lever.co/v0/postings/{company}?mode=json      (global instance)
https://api.eu.lever.co/v0/postings/{company}?mode=json   (EU instance)
Documented, unauthenticated, and allowed by the host's robots.txt (Crawl-delay: 1).
"""

from __future__ import annotations

from typing import Any

from ..textutil import html_to_text, squash
from .base import CompanyBoard, FetchContext, JobPosting, Salary, parse_datetime

SOURCE = "lever"
API = {
    "global": "https://api.lever.co/v0/postings/{token}",
    "eu": "https://api.eu.lever.co/v0/postings/{token}",
}
_INTERVALS = {
    "per-year-salary": "year", "per-year": "year", "yearly": "year", "annual": "year",
    "per-month-salary": "month", "per-month": "month", "monthly": "month",
    "per-hour-wage": "hour", "per-hour": "hour", "hourly": "hour",
}


def _salary(posting: dict[str, Any]) -> Salary | None:
    data = posting.get("salaryRange") or {}
    low, high = data.get("min"), data.get("max")
    note = squash(posting.get("salaryDescriptionPlain") or "")
    if low is None and high is None:
        return Salary(raw=note) if note else None
    interval = (data.get("interval") or "").lower()
    return Salary(minimum=low, maximum=high, currency=data.get("currency"),
                  period=_INTERVALS.get(interval, "year"),
                  raw=note or f"{low} - {high} {data.get('currency') or ''} {interval}".strip())


def _description(posting: dict[str, Any]) -> str:
    parts = [posting.get("descriptionPlain") or html_to_text(posting.get("description"))]
    for block in posting.get("lists") or []:
        heading = (block.get("text") or "").strip()
        body = html_to_text(block.get("content"))
        parts.append(f"{heading}\n{body}" if heading else body)
    parts.append(posting.get("additionalPlain") or html_to_text(posting.get("additional")))
    return squash("\n\n".join(p for p in parts if p))


def parse(payload: list[dict[str, Any]], company: str, token: str,
          company_id: int | None = None) -> list[JobPosting]:
    """Turn a postings response into JobPostings. Pure: no network, no filtering."""
    postings: list[JobPosting] = []
    for item in payload or []:
        url = item.get("hostedUrl")
        title = (item.get("text") or "").strip()
        if not url or not title:
            continue
        categories = item.get("categories") or {}
        locations = categories.get("allLocations") or []
        location = categories.get("location") or ""
        if len(locations) > 1:
            location = "; ".join(locations)
        workplace = (item.get("workplaceType") or "").lower()
        postings.append(JobPosting(
            source=SOURCE,
            source_type="ats",
            external_id=str(item.get("id")),
            company=company,
            title=title,
            location=location,
            url=url,
            apply_url=item.get("applyUrl") or url.rstrip("/") + "/apply",
            description=_description(item),
            posted_at=parse_datetime(item.get("createdAt")),
            country_code=(item.get("country") or None),
            remote=workplace == "remote",
            salary=_salary(item),
            company_id=company_id,
            extra={
                "board_token": token,
                "team": categories.get("team"),
                "department": categories.get("department"),
                "commitment": categories.get("commitment"),
                "workplace_type": workplace or None,
            },
        ))
    return postings


def fetch_board(ctx: FetchContext, board: CompanyBoard) -> list[JobPosting]:
    region = board.extra.get("lever_region", "global")
    response = ctx.client.get(API[region].format(token=board.token), params={"mode": "json"})
    if response.status_code != 200:
        raise RuntimeError(f"lever board '{board.token}' answered {response.status_code}")
    return parse(response.json(), board.company, board.token, board.company_id)


def fetch(ctx: FetchContext) -> list[JobPosting]:
    """Every posting on every known Lever board."""
    postings: list[JobPosting] = []
    failed: set[int] = set()
    for board in ctx.boards_for(SOURCE):
        try:
            found = fetch_board(ctx, board)
        except Exception as exc:  # noqa: BLE001 - one bad board must not stop the run
            ctx.warn(f"lever {board.company} ({board.token}): {exc}")
            failed.add(board.company_id)
            continue
        ctx.count(SOURCE, len(found))
        postings.extend(found)
    for board in ctx.boards_for(SOURCE):
        if board.company_id not in failed:
            ctx.complete.add((SOURCE, board.company_id))
    return postings
