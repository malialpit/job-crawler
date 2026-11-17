"""Greenhouse public job board API.

https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
Documented, unauthenticated, and allowed by the host's robots.txt.
"""

from __future__ import annotations

from typing import Any

from ..textutil import html_to_text, squash
from .base import CompanyBoard, FetchContext, JobPosting, Salary, parse_datetime

SOURCE = "greenhouse"
API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"


def _salary(job: dict[str, Any]) -> Salary | None:
    """Pay transparency ranges, when the board publishes them (amounts are in cents)."""
    ranges = job.get("pay_input_ranges") or []
    for item in ranges:
        low, high = item.get("min_cents"), item.get("max_cents")
        if low is None and high is None:
            continue
        title = (item.get("title") or "").lower()
        blurb = html_to_text(item.get("blurb") or "").lower()
        hint = f"{title} {blurb}"
        if "hour" in hint:
            period = "hour"
        elif "month" in hint:
            period = "month"
        else:
            period = "year"
        return Salary(
            minimum=low / 100 if low is not None else None,
            maximum=high / 100 if high is not None else None,
            currency=item.get("currency_type"),
            period=period,
            raw=squash(f"{item.get('title') or 'Pay range'}: {low and low / 100:,.0f} - "
                       f"{high and high / 100:,.0f} {item.get('currency_type') or ''}"),
        )
    return None


def _legal_entity(job: dict[str, Any]) -> str | None:
    """Some boards expose the hiring legal entity as job metadata (Databricks does)."""
    for meta in job.get("metadata") or []:
        name = (meta.get("name") or "").lower()
        value = meta.get("value")
        if isinstance(value, str) and value and ("company" in name or "entity" in name
                                                 or "employer" in name):
            return value
    return None


def parse(payload: dict[str, Any], company: str, token: str,
          company_id: int | None = None) -> list[JobPosting]:
    """Turn a board response into postings. Pure: no network, no filtering."""
    postings: list[JobPosting] = []
    for job in payload.get("jobs") or []:
        url = job.get("absolute_url")
        title = (job.get("title") or "").strip()
        if not url or not title:
            continue
        location = ((job.get("location") or {}).get("name") or "").strip()
        offices = [o.get("name") for o in job.get("offices") or [] if o.get("name")]
        extra: dict[str, Any] = {
            "board_token": token,
            "departments": [d.get("name") for d in job.get("departments") or []
                            if d.get("name")],
            "offices": offices,
        }
        entity = _legal_entity(job)
        if entity:
            extra["legal_entity"] = entity
        postings.append(JobPosting(
            source=SOURCE,
            source_type="ats",
            external_id=str(job.get("id")),
            company=company,
            title=title,
            location=location or "; ".join(offices),
            url=url,
            apply_url=url,
            description=html_to_text(job.get("content")),
            # updated_at moves on every edit; first_published is the real posting date.
            posted_at=parse_datetime(job.get("first_published") or job.get("updated_at")),
            remote="remote" in location.lower(),
            salary=_salary(job),
            company_id=company_id,
            extra=extra,
        ))
    return postings


def fetch_board(ctx: FetchContext, board: CompanyBoard) -> list[JobPosting]:
    response = ctx.client.get(API.format(token=board.token),
                              params={"content": "true", "pay_transparency": "true"})
    if response.status_code != 200:
        raise RuntimeError(f"greenhouse board '{board.token}' answered {response.status_code}")
    return parse(response.json(), board.company, board.token, board.company_id)


def fetch(ctx: FetchContext) -> list[JobPosting]:
    """Every posting on every known Greenhouse board."""
    postings: list[JobPosting] = []
    failed: set[int] = set()
    for board in ctx.boards_for(SOURCE):
        try:
            found = fetch_board(ctx, board)
        except Exception as exc:  # noqa: BLE001 - one bad board must not stop the run
            ctx.warn(f"greenhouse {board.company} ({board.token}): {exc}")
            failed.add(board.company_id)
            continue
        ctx.count(SOURCE, len(found))
        postings.extend(found)
    # A company with several boards is complete only if all of them were read.
    for board in ctx.boards_for(SOURCE):
        if board.company_id not in failed:
            ctx.complete.add((SOURCE, board.company_id))
    return postings
