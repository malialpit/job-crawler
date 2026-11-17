"""IND public register of recognised sponsors: regular labour and highly skilled migrants.

The IND publishes the register as one HTML table (organisation, KvK number). Only an
employer on this list can hire under the Dutch Highly Skilled Migrant scheme.
"""

from __future__ import annotations

from dataclasses import dataclass

from bs4 import BeautifulSoup

REGISTER = "ind_nl"
LABEL = "IND recognised sponsors (work)"
URLS = (
    "https://ind.nl/en/public-register-recognised-sponsors/public-register-work",
    # Older address; the IND redirects it to the one above.
    "https://ind.nl/en/public-register-recognised-sponsors/"
    "public-register-regular-labour-and-highly-skilled-migrants",
)
# The real register holds about 13,000 organisations. A parse far below this means the
# page layout changed, and the previous copy must be kept.
MIN_ROWS = 5000


@dataclass(frozen=True)
class SponsorEntry:
    name: str
    city: str | None = None
    detail: str | None = None


class RegisterFormatError(RuntimeError):
    """The downloaded register did not look like a register."""


def parse(html: str) -> list[SponsorEntry]:
    """Extract (organisation, KvK number) rows from the register page."""
    soup = BeautifulSoup(html, "lxml")
    table = None
    for candidate in soup.find_all("table"):
        header = candidate.find("tr")
        text = header.get_text(" ", strip=True).lower() if header else ""
        if "organisation" in text or "kvk" in text:
            table = candidate
            break
    if table is None:
        raise RegisterFormatError("IND register: no table with an Organisation column")

    entries: list[SponsorEntry] = []
    seen: set[tuple[str, str | None]] = set()
    body = table.find("tbody") or table
    for row in body.find_all("tr"):
        cells = row.find_all(["th", "td"])
        if len(cells) < 1:
            continue
        name = cells[0].get_text(" ", strip=True)
        if not name or name.lower() == "organisation":
            continue
        kvk = cells[1].get_text(" ", strip=True) if len(cells) > 1 else ""
        key = (name, kvk or None)
        if key in seen:
            continue
        seen.add(key)
        entries.append(SponsorEntry(name=name, detail=f"KvK {kvk}" if kvk else None))
    return entries


def download(client) -> tuple[str, str]:  # noqa: ANN001 - PoliteClient
    """Fetch the register page. Returns (html, url actually used)."""
    last_error: Exception | None = None
    for url in URLS:
        try:
            response = client.get(url)
        except Exception as exc:  # noqa: BLE001 - try the fallback address
            last_error = exc
            continue
        if response.status_code == 200 and "<table" in response.text:
            return response.text, url
        last_error = RegisterFormatError(f"{url} answered {response.status_code}")
    raise RegisterFormatError(f"IND register could not be downloaded: {last_error}")


def fetch(client) -> tuple[list[SponsorEntry], str, str]:  # noqa: ANN001
    """Download and parse. Returns (entries, raw html, source url)."""
    html, url = download(client)
    entries = parse(html)
    if len(entries) < MIN_ROWS:
        raise RegisterFormatError(
            f"IND register parsed to only {len(entries)} rows (expected {MIN_ROWS}+)")
    return entries, html, url
