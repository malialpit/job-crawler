"""Job sources. Each module exposes fetch(ctx) -> list[JobPosting] and a pure parse()."""

from __future__ import annotations

from types import ModuleType

from . import greenhouse, lever

# Order matters: a company's own ATS is read before aggregators, so when the same job
# shows up twice the ATS posting is the one a lead points at.
SOURCES: dict[str, ModuleType] = {
    "greenhouse": greenhouse,
    "lever": lever,
}

SOURCE_TYPE = {
    "greenhouse": "ats",
    "lever": "ats",
    "smartrecruiters": "ats",
    "workable": "ats",
    "careers_sitemap": "careers",
    "relocate_me": "aggregator",
    "eures": "aggregator",
}
