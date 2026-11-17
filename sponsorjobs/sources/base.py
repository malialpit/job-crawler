"""The interface every source shares: fetch(ctx) -> list[JobPosting]."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..config import Settings
from ..http import PoliteClient

# How much a posting's origin tells us about it being real. Scoring check 2 needs
# "ats" or "careers"; "aggregator" alone does not earn the point.
SOURCE_TYPES = ("ats", "careers", "aggregator")


@dataclass
class Salary:
    minimum: float | None = None
    maximum: float | None = None
    currency: str | None = None
    period: str | None = None           # hour | month | year
    raw: str | None = None

    @property
    def known(self) -> bool:
        return self.minimum is not None or self.maximum is not None


@dataclass
class JobPosting:
    source: str                         # module name: greenhouse, lever, relocate_me, ...
    source_type: str                    # ats | careers | aggregator
    external_id: str
    company: str
    title: str
    location: str
    url: str
    description: str = ""               # plain text
    apply_url: str | None = None
    posted_at: datetime | None = None
    country_code: str | None = None     # ISO-2 when the source gives it
    remote: bool = False
    salary: Salary | None = None
    company_id: int | None = None       # set when the posting came from a known Company
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class CompanyBoard:
    """One board to read: a row of the Company table flattened for the sources."""

    company_id: int
    company: str
    ats: str
    token: str
    extra: dict[str, Any] = field(default_factory=dict)
    careers_url: str | None = None


@dataclass
class FetchContext:
    settings: Settings
    client: PoliteClient
    boards: list[CompanyBoard] = field(default_factory=list)
    careers_sites: list[CompanyBoard] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # (source, company_id) pairs read completely this run. Only those may have their
    # missing jobs marked closed; a failed read must never close anything.
    complete: set[tuple[str, int]] = field(default_factory=set)
    # Postings seen per source before any relevance filter, for the run report.
    raw_counts: dict[str, int] = field(default_factory=dict)
    # Paged and crawled sources skip pages they already hold: known_urls goes in, and
    # every known URL that is still listed comes back in still_listed, so the job stays
    # open without fetching its page again.
    known_urls: set[str] = field(default_factory=set)
    still_listed: set[str] = field(default_factory=set)

    def boards_for(self, ats: str) -> list[CompanyBoard]:
        return [b for b in self.boards if b.ats == ats]

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def count(self, source: str, n: int) -> None:
        self.raw_counts[source] = self.raw_counts.get(source, 0) + n


def parse_datetime(value: Any) -> datetime | None:
    """ISO-8601 string, or epoch seconds / milliseconds, to aware UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if text.isdigit():
        return parse_datetime(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        # Date only, or a format with trailing junk: take the leading date.
        try:
            parsed = datetime.fromisoformat(text[:10])
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
