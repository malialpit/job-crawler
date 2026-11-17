"""UK Home Office register of licensed sponsors (Worker and Temporary Worker).

Published on gov.uk as a CSV whose file name changes with every update, so the current
link is read from the gov.uk content API first.
"""

from __future__ import annotations

import csv
import io

from .ind_nl import RegisterFormatError, SponsorEntry

REGISTER = "uk"
LABEL = "UK licensed sponsors (Worker)"
CONTENT_API = ("https://www.gov.uk/api/content/government/publications/"
               "register-of-licensed-sponsors-workers")
MIN_ROWS = 20000


def find_csv_url(content: dict) -> str:
    """Pick the CSV attachment out of the gov.uk content API document."""
    attachments = (content.get("details") or {}).get("attachments") or []
    for attachment in attachments:
        url = attachment.get("url") or ""
        kind = (attachment.get("content_type") or "").lower()
        if url.lower().endswith(".csv") or "csv" in kind:
            return url
    raise RegisterFormatError("gov.uk publication has no CSV attachment")


def _column(fieldnames: list[str], *needles: str) -> str | None:
    for field in fieldnames:
        lowered = field.lower()
        if any(n in lowered for n in needles):
            return field
    return None


def parse(csv_text: str) -> list[SponsorEntry]:
    """One entry per organisation and town; routes and ratings are merged."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))
    fields = reader.fieldnames or []
    name_col = _column(fields, "organisation name", "organisation")
    if not name_col:
        raise RegisterFormatError(f"UK register: no organisation column in {fields}")
    town_col = _column(fields, "town")
    rating_col = _column(fields, "rating")
    route_col = _column(fields, "route")

    merged: dict[tuple[str, str], dict[str, list[str]]] = {}
    for row in reader:
        name = (row.get(name_col) or "").strip()
        if not name:
            continue
        town = (row.get(town_col) or "").strip() if town_col else ""
        slot = merged.setdefault((name, town), {"routes": [], "ratings": []})
        route = (row.get(route_col) or "").strip() if route_col else ""
        rating = (row.get(rating_col) or "").strip() if rating_col else ""
        if route and route not in slot["routes"]:
            slot["routes"].append(route)
        if rating and rating not in slot["ratings"]:
            slot["ratings"].append(rating)

    entries = []
    for (name, town), slot in merged.items():
        parts = [", ".join(slot["routes"]), ", ".join(slot["ratings"])]
        detail = " | ".join(p for p in parts if p) or None
        entries.append(SponsorEntry(name=name, city=town or None, detail=detail))
    return entries


def fetch(client) -> tuple[list[SponsorEntry], str, str]:  # noqa: ANN001 - PoliteClient
    """Download and parse. Returns (entries, raw csv, source url)."""
    meta = client.get(CONTENT_API)
    if meta.status_code != 200:
        raise RegisterFormatError(f"gov.uk content API answered {meta.status_code}")
    url = find_csv_url(meta.json())
    response = client.get(url)
    if response.status_code != 200:
        raise RegisterFormatError(f"UK register CSV answered {response.status_code}")
    # The file is published as UTF-8, occasionally with stray Windows-1252 bytes.
    try:
        text = response.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = response.content.decode("cp1252", errors="replace")
    entries = parse(text)
    if len(entries) < MIN_ROWS:
        raise RegisterFormatError(
            f"UK register parsed to only {len(entries)} rows (expected {MIN_ROWS}+)")
    return entries, text, url
