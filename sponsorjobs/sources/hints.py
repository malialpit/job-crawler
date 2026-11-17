"""Cheap relevance hints from a job URL, used to decide which pages are worth a request.

Crawled sources (careers sitemaps, relocate.me) see hundreds of job URLs. Most slugs
carry the title and often the city ("/en/job/amsterdam/senior-data-engineer/3121/4697"),
so a page is only fetched when its slug looks like a target role and does not name a
place outside NL, DE and AE. The classifier still makes the real decision afterwards.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from ..config import Settings
from ..textutil import fold

ROLE_WORDS = frozenset({
    "data", "engineer", "engineers", "engineering", "ai", "ml", "machine", "learning", "llm",
    "python", "backend", "back", "analytics", "platform", "solutions", "solution", "forward",
    "deployed", "fde", "developer", "ontwikkelaar", "entwickler", "mlops", "genai", "spark",
    "databricks", "dataplatform", "pipeline", "pipelines", "applied",
})
# Enough to reject a slug on sight; anything not listed simply gets no bonus.
EXCLUDE_WORDS = frozenset({
    "intern", "internship", "interns", "stage", "stagiair", "stagiaire", "afstudeerstage",
    "trainee", "traineeship", "graduate", "graduates", "werkstudent", "student", "junior",
    "praktikum", "praktikant", "apprentice", "apprenticeship", "new-grad",
})
ELSEWHERE = frozenset({
    "sydney", "melbourne", "australia", "warsaw", "warszawa", "poland", "katowice", "krakow",
    "bucharest", "romania", "cluj", "manila", "philippines", "singapore", "london", "uk",
    "madrid", "barcelona", "spain", "brussels", "belgium", "milan", "milano", "italy",
    "paris", "france", "york", "usa", "us", "india", "bangalore", "bengaluru", "hyderabad",
    "pune", "mumbai", "chennai", "tokyo", "japan", "brazil", "paulo", "mexico", "toronto",
    "canada", "prague", "czech", "bratislava", "slovakia", "istanbul", "turkey", "hong",
    "kong", "shanghai", "china", "taipei", "taiwan", "seoul", "korea", "chicago", "austin",
    "dublin", "ireland", "lisbon", "portugal", "sofia", "bulgaria", "budapest", "hungary",
    "vienna", "austria", "zurich", "switzerland", "luxembourg", "copenhagen", "denmark",
    "stockholm", "sweden", "oslo", "norway", "helsinki", "finland", "belgrade", "serbia",
    "cyprus", "limassol", "malta", "riyadh", "saudi", "doha", "qatar", "cairo", "egypt",
    "lagos", "nairobi", "kenya", "remote-us", "san", "francisco", "seattle", "boston",
})
_SPLIT = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class UrlHint:
    url: str
    role_hits: int
    target_place: bool
    elsewhere: bool
    excluded: bool

    @property
    def worth_fetching(self) -> bool:
        if self.excluded or (self.elsewhere and not self.target_place):
            return False
        return self.role_hits >= 2

    @property
    def rank(self) -> tuple[int, int]:
        return (0 if self.target_place else 1, -self.role_hits)


class UrlHinter:
    def __init__(self, settings: Settings) -> None:
        places: set[str] = set()
        for region in settings.regions.values():
            for name in [region.country, *region.names, *region.cities]:
                places.update(t for t in _SPLIT.split(fold(name)) if len(t) > 2)
        # "the" from "the netherlands" and "den" from "den haag" are not places.
        self.places = places - {"the", "den", "united", "arab", "north", "rhine"}

    def hint(self, url: str) -> UrlHint:
        path = fold(unquote(urlsplit(url).path))
        tokens = [t for t in _SPLIT.split(path) if t]
        token_set = set(tokens)
        joined = "-".join(tokens)
        excluded = bool(token_set & EXCLUDE_WORDS) or "new-grad" in joined
        return UrlHint(
            url=url,
            role_hits=len(token_set & ROLE_WORDS),
            target_place=bool(token_set & self.places),
            elsewhere=bool(token_set & ELSEWHERE),
            excluded=excluded,
        )
