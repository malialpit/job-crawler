"""Company name normalisation and sponsor register matching (rapidfuzz).

The register lists legal entities ("Booking.com B.V.", "ING Groep N.V."); job boards use
brand names ("Booking.com", "ING"). normalise_name() strips the legal wrapping, and
score_names() grades how sure we are that two names are the same organisation:

  100  identical once legal forms and punctuation are removed
   99  identical apart from spacing ("Flow Traders" vs "FlowTraders")
   97  differ only by corporate or geographic wording (holding, group, nederland, UK,
       branch), or by a city when the brand itself is distinctive ("Rabobank London")
   94  differ by a business descriptor (bank, technologies, services) and the brand is
       distinctive: "Picnic" vs "Picnic Technologies B.V."
  <90  everything else. A short brand plus a descriptor ("IMC Systems Ltd"), any brand
       plus an unrelated word ("Picnic Media") and plain fuzzy similarity all stay
       below the threshold on purpose.

The threshold for the sponsor point is 90. These tiers were tuned against the live IND
and UK registers, where short brands collide with unrelated companies all the time.
A legal name that shares no words with the brand (Miro is "RealtimeBoard" on the IND
register) needs an alias in config.yaml.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Sequence

from rapidfuzz import fuzz, process

# Legal forms, matched as whole tokens after punctuation is removed.
LEGAL_FORMS = frozenset({
    # Netherlands / Belgium
    "bv", "nv", "vof", "cv", "ua", "ba", "stichting", "cooperatie", "cooperatieve",
    "cooperatief", "maatschap", "bvba", "sprl", "vzw",
    # UK / Ireland / US
    "ltd", "limited", "plc", "llp", "llc", "lp", "inc", "incorporated", "corp",
    "corporation", "co", "company", "pllc",
    # Germany / Austria / Switzerland
    "gmbh", "ag", "se", "kg", "kgaa", "ug", "ohg", "ev", "mbh",
    # Elsewhere
    "sa", "sas", "sarl", "srl", "spa", "ab", "as", "oy", "aps", "pty", "pte", "fze",
    "fzco", "fzc", "dmcc", "wll",
})

# Corporate and geographic wording. Two names that differ only by these are the same
# organisation.
STRUCTURAL = frozenset({
    "the", "and", "of", "group", "groep", "holding", "holdings", "international",
    "global", "worldwide", "nederland", "netherlands", "holland", "europe", "european",
    "emea", "benelux", "uk", "deutschland", "germany", "nl", "branch", "hq",
    "headquarters",
})
# Branch cities: structural for a distinctive brand, not for a three-letter one.
CITIES = frozenset({
    "london", "amsterdam", "rotterdam", "dublin", "berlin", "munich", "dubai",
    "manchester", "edinburgh", "frankfurt",
})
# Business descriptors. "X Technologies" is usually X, but only if X is distinctive.
DESCRIPTORS = frozenset({
    "bank", "services", "service", "solutions", "technologies", "technology", "tech",
    "software", "systems", "digital", "labs", "payments", "trading", "consulting",
    "consultancy", "operations", "development", "engineering",
})

_TLD = re.compile(r"\.(com|nl|io|co|ai|app|de|eu|org|net)\b")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_DOTTED_INITIALS = re.compile(r"\b((?:[a-z]\.){2,})(?=\s|$|[^a-z])")
MIN_DISTINCTIVE_LEN = 5
FUZZY_CAP = 89


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalise_name(name: str) -> str:
    """Lowercase, strip accents, punctuation, web suffixes and legal forms.

    >>> normalise_name("Booking.com B.V.")
    'booking'
    >>> normalise_name("Coöperatieve Rabobank U.A.")
    'rabobank'
    """
    text = _strip_accents(name or "").lower().replace("&", " and ")
    text = re.sub(r"[®™©]", " ", text)
    # "b.v." / "n.v." / "u.a." -> "bv" / "nv" / "ua" so they read as one legal-form token
    text = _DOTTED_INITIALS.sub(lambda m: m.group(1).replace(".", "") + " ", text)
    text = _TLD.sub(" ", text)
    tokens = [t for t in _NON_ALNUM.sub(" ", text).split() if t]
    kept = [t for t in tokens if t not in LEGAL_FORMS]
    # A name made only of legal-form words ("Company Ltd") keeps its tokens.
    return " ".join(kept or tokens)


def _core(tokens: Sequence[str]) -> list[str]:
    """Tokens that identify the organisation: everything but structural wording."""
    return [t for t in tokens if t not in STRUCTURAL]


def score_names(a: str, b: str) -> int:
    """How confident we are that two company names are the same organisation (0-100)."""
    na, nb = normalise_name(a), normalise_name(b)
    if not na or not nb:
        return 0
    if na == nb:
        return 100
    if na.replace(" ", "") == nb.replace(" ", ""):
        return 99
    ca, cb = _core(na.split()), _core(nb.split())
    if ca and ca == cb:
        return 97
    if ca and cb:
        short, long_ = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
        if long_[: len(short)] == short:
            extras = long_[len(short):]
            distinctive = len(short) > 1 or len(short[0]) >= MIN_DISTINCTIVE_LEN
            if all(e in CITIES for e in extras):
                return 97 if distinctive else 84
            if all(e in DESCRIPTORS or e in CITIES for e in extras):
                return 94 if distinctive else 85
            if len(extras) == 1:
                return 88 if distinctive else 80
    fuzzy = max(fuzz.ratio(na, nb), fuzz.token_sort_ratio(na, nb))
    return min(int(round(fuzzy)), FUZZY_CAP)


@dataclass(frozen=True)
class SponsorMatch:
    score: int
    matched_name: str | None
    register: str | None
    queried_as: str | None = None
    detail: str | None = None

    @property
    def found(self) -> bool:
        return self.matched_name is not None


NO_MATCH = SponsorMatch(score=0, matched_name=None, register=None)


class RegisterIndex:
    """An in-memory index over one register for fast candidate lookup."""

    def __init__(self, register: str, names: Iterable[str],
                 details: Iterable[str | None] | None = None) -> None:
        self.register = register
        self.names = list(names)
        self.details = list(details) if details is not None else [None] * len(self.names)
        self.norms = [normalise_name(n) for n in self.names]
        self._by_norm: dict[str, list[int]] = {}
        self._by_first: dict[str, list[int]] = {}
        for i, norm in enumerate(self.norms):
            if not norm:
                continue
            self._by_norm.setdefault(norm, []).append(i)
            core = _core(norm.split()) or norm.split()
            self._by_first.setdefault(core[0], []).append(i)

    def __len__(self) -> int:
        return len(self.names)

    def _candidates(self, norm: str) -> set[int]:
        found: set[int] = set(self._by_norm.get(norm, []))
        core = _core(norm.split()) or norm.split()
        found.update(self._by_first.get(core[0], []))
        # Typo-level variants that do not share a first word.
        for _, _, idx in process.extract(norm, self.norms, scorer=fuzz.ratio,
                                         score_cutoff=86, limit=5):
            found.add(idx)
        return found

    def best(self, name: str) -> SponsorMatch:
        norm = normalise_name(name)
        if not norm:
            return NO_MATCH
        best_score, best_idx = 0, -1
        for idx in self._candidates(norm):
            s = score_names(name, self.names[idx])
            # Prefer the shortest legal name among equal scores: it is the plainest entity.
            if s > best_score or (s == best_score and best_idx >= 0
                                  and len(self.names[idx]) < len(self.names[best_idx])):
                best_score, best_idx = s, idx
        if best_idx < 0:
            return NO_MATCH
        return SponsorMatch(score=best_score, matched_name=self.names[best_idx],
                            register=self.register, queried_as=name,
                            detail=self.details[best_idx])


def match_company(names: Sequence[str], index: RegisterIndex) -> SponsorMatch:
    """Best match across a company's name and aliases."""
    best = NO_MATCH
    for name in names:
        if not name:
            continue
        candidate = index.best(name)
        if candidate.score > best.score:
            best = candidate
        if best.score == 100:
            break
    return best
