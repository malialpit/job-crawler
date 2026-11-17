"""Job sources. Each module exposes fetch(ctx) -> list[JobPosting] and a pure parse()."""

from __future__ import annotations

from types import ModuleType

from . import careers_sitemap, eures, greenhouse, lever, relocate_me, smartrecruiters, workable

# Order matters: a company's own ATS is read before aggregators, so when the same job
# shows up twice the ATS posting is the one a lead points at.
SOURCES: dict[str, ModuleType] = {
    "greenhouse": greenhouse,
    "lever": lever,
    "smartrecruiters": smartrecruiters,
    "workable": workable,
    "careers_sitemap": careers_sitemap,
    "relocate_me": relocate_me,
    "eures": eures,
}
# Sources that crawl pages: they report still-listed URLs instead of refetching them.
CRAWLED = ("careers_sitemap", "relocate_me")

SOURCE_TYPE = {
    "greenhouse": "ats",
    "lever": "ats",
    "smartrecruiters": "ats",
    "workable": "ats",
    "careers_sitemap": "careers",
    "relocate_me": "aggregator",
    "eures": "aggregator",
}
