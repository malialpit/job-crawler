"""schema.org JobPosting from JSON-LD, shared by careers_sitemap and relocate_me.

Careers sites publish JSON-LD for Google Jobs, so it is the most portable structured
source of title, location, date and salary on a job page.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..textutil import html_to_text, squash
from .base import JobPosting, Salary, parse_datetime

_UNIT = {"HOUR": "hour", "DAY": None, "WEEK": None, "MONTH": "month", "YEAR": "year"}


def _items(node: Any) -> list[dict]:
    """Flatten @graph wrappers and lists into plain JSON-LD objects."""
    if isinstance(node, list):
        out: list[dict] = []
        for item in node:
            out.extend(_items(item))
        return out
    if isinstance(node, dict):
        if "@graph" in node:
            return _items(node["@graph"])
        return [node]
    return []


def _is_job(item: dict) -> bool:
    kind = item.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return any(str(k).lower() == "jobposting" for k in kinds)


def find_job_postings(html_text: str) -> list[dict]:
    """Every JobPosting object in the page's JSON-LD blocks."""
    soup = BeautifulSoup(html_text, "lxml")
    found: list[dict] = []
    for tag in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        raw = tag.string or tag.get_text() or ""
        if not raw.strip():
            continue
        try:
            # strict=False accepts raw newlines and tabs inside strings, which several
            # careers sites (relocate.me among them) emit.
            data = json.loads(raw, strict=False)
        except json.JSONDecodeError:
            continue
        found.extend(item for item in _items(data) if _is_job(item))
    return found


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("name") or value.get("@id") or "").strip()
    if isinstance(value, list):
        return ", ".join(t for t in (_text(v) for v in value) if t)
    return str(value).strip()


def _location(item: dict) -> tuple[str, str | None]:
    """A readable location string and a country code when one is clean."""
    places = item.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    parts: list[str] = []
    codes: list[str] = []
    for place in places:
        if not isinstance(place, dict):
            text = _text(place)
            if text:
                parts.append(text)
            continue
        address = place.get("address") or {}
        if isinstance(address, str):
            parts.append(address)
            continue
        country = _text(address.get("addressCountry"))
        bits = [_text(address.get("addressLocality")), _text(address.get("addressRegion")),
                country]
        # addressRegion is often a numeric code ("02"); it only adds noise.
        bits = [b for b in bits if b and not b.isdigit()]
        if bits:
            parts.append(", ".join(dict.fromkeys(bits)))
        if re.fullmatch(r"[A-Za-z]{2,3}", country or ""):
            codes.append(country.upper())
    if not parts and str(item.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        parts.append("Remote " + _text(item.get("applicantLocationRequirements")))
    location = "; ".join(dict.fromkeys(p for p in parts if p))
    return location, (codes[0] if len(set(codes)) == 1 else None)


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def salary(item: dict) -> Salary | None:
    base = item.get("baseSalary") or item.get("estimatedSalary")
    if isinstance(base, list):
        base = base[0] if base else None
    if not isinstance(base, dict):
        return None
    value = base.get("value")
    if isinstance(value, dict):
        low = _number(value.get("minValue")) or _number(value.get("value"))
        high = _number(value.get("maxValue"))
        unit = str(value.get("unitText") or base.get("unitText") or "").upper()
    else:
        low, high = _number(value), None
        unit = str(base.get("unitText") or "").upper()
    if low is None and high is None:
        return None
    period = _UNIT.get(unit, "year" if (high or low or 0) >= 20000 else None)
    if period is None:
        return None                        # per day or per week: not comparable, skip
    currency = (base.get("currency") or "").upper() or None
    raw = f"{currency or ''} {low or ''}{' - ' + str(high) if high else ''} per {period}"
    return Salary(minimum=low, maximum=high, currency=currency, period=period, raw=squash(raw))


def to_posting(item: dict, *, source: str, source_type: str, page_url: str,
               company: str | None = None, company_id: int | None = None) -> JobPosting | None:
    title = " ".join(html_to_text(_text(item.get("title"))).split())
    if not title:
        return None
    url = _text(item.get("url")) or page_url
    if urlsplit(url).scheme not in ("http", "https"):
        url = page_url
    organisation = _text(item.get("hiringOrganization"))
    location, country_code = _location(item)
    identifier = item.get("identifier")
    external_id = _text(identifier.get("value") if isinstance(identifier, dict) else identifier)
    return JobPosting(
        source=source,
        source_type=source_type,
        external_id=external_id or url,
        company=company or organisation or urlsplit(page_url).hostname or "",
        title=title,
        location=location,
        url=url,
        apply_url=url,
        description=html_to_text(_text(item.get("description"))),
        posted_at=parse_datetime(item.get("datePosted")),
        country_code=country_code,
        remote=str(item.get("jobLocationType", "")).upper() == "TELECOMMUTE",
        salary=salary(item),
        company_id=company_id,
        extra={"hiring_organization": organisation or None,
               "valid_through": _text(item.get("validThrough")) or None},
    )
