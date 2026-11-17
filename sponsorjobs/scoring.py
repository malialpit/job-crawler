"""The 7 point genuine test. One point per check, reasons stored with the lead.

  1 sponsor_registered  auto for NL (IND or UK register, match >= 90); manual for DE, AE
  2 on_careers_page     auto: came from the company ATS or careers site
  3 fresh               auto: posted within max_age_days and not a recent repost
  4 salary_ok           auto: salary stated and at or above the regional floor
  5 named_contact       auto: a recruiter or hiring manager is named in the posting
  6 company_footprint   manual: you looked at the LinkedIn headcount and confirmed it
  7 no_fee              auto: nobody asks the applicant for money

Decision: 7 apply, 5 or 6 apply with a referral, 4 or less skip.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .config import Settings
from .salary import check_floor, extract_salary
from .sources.base import Salary
from .sponsors import SponsorDirectory
from .sponsors.matcher import SponsorMatch
from .textutil import fold

CHECKS = ("sponsor_registered", "on_careers_page", "fresh", "salary_ok", "named_contact",
          "company_footprint", "no_fee")
LABELS = {
    "sponsor_registered": "Registered sponsor",
    "on_careers_page": "On the company careers page",
    "fresh": "Fresh posting",
    "salary_ok": "Salary at or above the floor",
    "named_contact": "Named contact",
    "company_footprint": "Company footprint",
    "no_fee": "No fee asked",
}
APPLY, APPLY_WITH_REFERRAL, SKIP = "apply", "apply_with_referral", "skip"
DECISION_LABELS = {APPLY: "Apply", APPLY_WITH_REFERRAL: "Apply with referral", SKIP: "Skip"}
REGION_NAMES = {"NL": "the Netherlands", "DE": "Germany", "AE": "the UAE"}


@dataclass
class Check:
    name: str
    points: int
    mode: str                     # auto | manual
    detail: str
    pending: bool = False         # a manual check still waiting for the owner


@dataclass
class ScoreInput:
    region: str
    company_name: str
    title: str = ""
    description: str = ""
    company_aliases: list[str] = field(default_factory=list)
    sponsor_confirmed: bool | None = None
    footprint_confirmed: bool = False
    source_types: set[str] = field(default_factory=set)
    posted_at: datetime | None = None
    reposted_from: datetime | None = None    # when the earlier identical posting was seen
    salary: Salary | None = None
    sponsor_signals: list[str] = field(default_factory=list)


@dataclass
class ScoreResult:
    score: int
    decision: str
    checks: list[Check]

    def reasons(self) -> list[dict[str, Any]]:
        return [asdict(c) for c in self.checks]

    def check(self, name: str) -> Check:
        return next(c for c in self.checks if c.name == name)

    @property
    def pending(self) -> list[str]:
        return [c.name for c in self.checks if c.pending]


def decide(score: int) -> str:
    if score >= 7:
        return APPLY
    if score >= 5:
        return APPLY_WITH_REFERRAL
    return SKIP


# ------------------------------------------------------------ 5 named contact ---

_GENERIC_MAILBOX = frozenset({
    "jobs", "job", "careers", "career", "recruitment", "recruiting", "recruiter", "hr",
    "info", "talent", "hiring", "people", "privacy", "dpo", "accommodations",
    "accommodation", "accessibility", "support", "hello", "contact", "team", "apply",
    "work", "werkenbij", "vacature", "vacatures", "sollicitatie", "sollicitaties",
    "bewerbung", "karriere", "noreply", "no", "reply", "press", "legal", "security", "gdpr",
    "data", "protection", "dataprotection", "candidate", "candidates", "application",
    "applications", "admin", "office", "mail", "email", "service", "services", "help",
    "ta", "staffing", "resourcing", "campus", "graduates", "university", "global", "emea",
    "nl", "de", "uk", "eu", "us", "compliance", "adjustments", "inclusion", "diversity",
    "feedback", "enquiries", "inquiries", "sales", "marketing", "media", "notifications",
})
_EMAIL = re.compile(r"\b([A-Za-z][A-Za-z0-9._%+-]*)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")
_NAME = (r"([A-Z][a-zà-öø-ÿ'’-]+(?:\s+(?:van|de|der|den|von|el|al|bin|ter|ten|te|le|la|di|da))"
         r"{0,2}\s+[A-Z][a-zà-öø-ÿ'’-]+(?:\s+[A-Z][a-zà-öø-ÿ'’-]+)?)")
_TRIGGER = (r"(?:contact(?:\s+person)?|reach out to|get in touch with|please (?:e-?mail|call)"
            r"|questions[^.\n]{0,60}?(?:contact|reach|ask|e-?mail|call)|recruiter"
            r"|hiring manager|talent (?:acquisition )?(?:partner|specialist|lead)"
            r"|your contact|ansprechpartner(?:in)?|contactpersoon|neem contact op met)")
# The trigger words are case-insensitive; the name itself must be properly capitalised,
# otherwise "contact our recruiter" would read as a person called "our recruiter".
_NAME_AFTER_TRIGGER = re.compile(
    rf"(?i:{_TRIGGER})(?i:\s+(?:is|at|our|your|the|me|us))?[\s:,\-–]*"
    rf"(?i:our\s+\w+(?:\s+\w+){{0,2}},?\s+)?{_NAME}")
_NAME_BEFORE_ROLE = re.compile(
    rf"{_NAME}\s*[,(\-–]\s*(?i:(?:senior|lead|principal|global|tech(?:nical)?|corporate)\s+)?"
    r"(?i:recruiter|talent acquisition|talent partner|hiring manager|recruitment)")
_NOT_A_NAME = frozenset({
    "talent", "acquisition", "team", "human", "resources", "people", "hiring", "manager",
    "recruitment", "recruiting", "recruiter", "support", "us", "our", "the", "department",
    "privacy", "data", "protection", "officer", "careers", "jobs", "application",
    "applications", "please", "your", "you", "we", "if", "for", "more", "information",
    "details", "questions", "contact", "email", "linkedin", "global", "engineering",
    "customer", "service", "services", "hr", "partner", "lead", "senior", "business",
    "office", "amsterdam", "netherlands", "berlin", "germany", "dubai", "europe", "this",
    "that", "any", "all", "with", "via", "through", "about", "notice", "policy",
    "statement", "equal", "opportunity", "employer", "specialist", "technical", "tech",
    "regional", "corporate", "head", "director", "chief", "principal", "staff", "group",
    "company", "website", "page", "portal", "form", "here", "today", "now", "directly",
    "accommodation", "accommodations", "accessibility", "process", "product", "solutions",
    "platform", "payments", "security", "reasonable", "adjustments", "inclusion",
})


def _looks_like_person(name: str, company_tokens: set[str]) -> bool:
    words = [w for w in re.split(r"\s+", name.strip()) if w]
    capitalised = [w for w in words if w[0].isupper()]
    if len(capitalised) < 2:
        return False
    for word in capitalised:
        lowered = fold(word).strip("'’-")
        if lowered in _NOT_A_NAME or lowered in company_tokens or len(lowered) < 2:
            return False
    return True


def _person_mailbox(local: str, company_tokens: set[str]) -> bool:
    parts = [p for p in re.split(r"[._\-+]", local.lower()) if p]
    if len(parts) < 2 or not all(p.isalpha() for p in parts):
        return False
    if any(p in _GENERIC_MAILBOX or p in company_tokens for p in parts):
        return False
    # first.last, or f.last with a real surname
    return len(parts[-1]) >= 3 and (len(parts[0]) >= 2 or len(parts) == 2)


def find_named_contact(text: str, company_names: list[str] | None = None) -> str | None:
    """Evidence that a real person is named as the contact, or None."""
    company_tokens = {t for name in (company_names or []) for t in re.findall(r"[a-z]+", fold(name))}
    for match in _EMAIL.finditer(text):
        if _person_mailbox(match.group(1), company_tokens):
            return match.group(0)
    for pattern in (_NAME_AFTER_TRIGGER, _NAME_BEFORE_ROLE):
        # Overlapping search: "get in touch with our Talent Acquisition Partner, Tom
        # Bakker" first reads the job title as a name; the retry one character on
        # finds the real one.
        position = 0
        while (match := pattern.search(text, position)) is not None:
            if _looks_like_person(match.group(1), company_tokens):
                return " ".join(match.group(0).split())[:100]
            position = match.start() + 1
    return None


# -------------------------------------------------------------------- 7 fees ---

_FEE_DEMANDS = [re.compile(p, re.I) for p in (
    r"\b(?:application|processing|registration|visa|training|placement|admin(?:istration)?"
    r"|recruitment|interview|onboarding|security|enrol?lment|documentation|medical"
    r"|work permit)\s+(?:fees?|charges?)\b",
    r"\b(?:fees?|charges?|deposit)\s+(?:is|are|of|will be|must be)?\s*(?:required|payable"
    r"|applicable|mandatory|non[- ]refundable|refundable|paid)\b",
    r"\bpay(?:ing|ment of)?\s+(?:a|an|the)?\s*(?:\w+\s+){0,3}?(?:fees?|deposit|charges?)\b",
    r"\b(?:refundable|security|advance|upfront)\s+(?:deposit|payment|fee)\b",
    r"\bdeposit\s+(?:of|required|payable)\b",
    r"\bprocessing\s+charges?\b",
    r"\bpay\s+to\s+apply\b",
)]
# A sentence with one of these is a disclaimer or a fraud warning, not a demand.
_FEE_HARMLESS = re.compile(
    r"\b(agency|agencies|unsolicited|third[- ]part(?:y|ies)|headhunters?|search firms?"
    r"|staffing|vendors?|never|beware|fraud\w*|scams?|phishing|free of charge"
    r"|no\s+(?:\w+\s+){0,2}(?:fee|fees|cost|costs|charge|charges|deposit|payment)"
    r"|without (?:any )?(?:fee|fees|cost|charge)"
    r"|(?:do|does|will|did) not (?:charge|ask|request|require)|don't (?:charge|ask)"
    r"|doesn't (?:charge|ask)|not responsible for|reimburs\w+|we (?:cover|pay)|covered by"
    r"|direct deposit|at no cost)\b", re.I)
_SENTENCES = re.compile(r"(?<=[.!?;])\s+|\n+")


def find_fee_demand(text: str) -> str | None:
    """The sentence that asks the applicant for money, or None."""
    for sentence in _SENTENCES.split(text or ""):
        if not any(p.search(sentence) for p in _FEE_DEMANDS):
            continue
        if _FEE_HARMLESS.search(sentence):
            continue
        return " ".join(sentence.split())[:160]
    return None


# ------------------------------------------------------------------ scoring ---


def _describe(match: SponsorMatch) -> str:
    extra = f", {match.detail}" if match.detail else ""
    return f"'{match.matched_name}' (match {match.score}{extra})"


def _check_sponsor(inp: ScoreInput, settings: Settings,
                   directory: SponsorDirectory | None) -> Check:
    names = [inp.company_name, *inp.company_aliases]
    threshold = settings.sponsor_match_threshold
    ind = directory.match(names, "ind_nl") if directory else None
    uk = directory.match(names, "uk") if directory else None
    signals = (f" Posting mentions: {', '.join(inp.sponsor_signals)}."
               if inp.sponsor_signals else "")

    if inp.sponsor_confirmed is True:
        return Check("sponsor_registered", 1, "manual", "confirmed as a sponsor by you")
    if inp.sponsor_confirmed is False:
        return Check("sponsor_registered", 0, "manual", "marked as not a sponsor by you")

    if inp.region == "NL":
        if directory is None or directory.size("ind_nl") == 0:
            return Check("sponsor_registered", 0, "auto",
                         "IND register not downloaded yet: run `sponsorjobs init`")
        assert ind is not None
        if ind.score >= threshold:
            return Check("sponsor_registered", 1, "auto",
                         f"IND recognised sponsor {_describe(ind)}")
        closest = f" Closest IND entry: {_describe(ind)}." if ind.found else ""
        if settings.uk_register_counts_for_nl and uk is not None and uk.score >= threshold:
            return Check("sponsor_registered", 1, "auto",
                         f"on the UK sponsor register as {_describe(uk)}, but NOT found on "
                         f"the IND register.{closest} The Dutch permit needs an IND "
                         "recognised sponsor: confirm before applying")
        return Check("sponsor_registered", 0, "auto",
                     f"not found on the IND register of recognised sponsors.{closest}")

    country = REGION_NAMES.get(inp.region, inp.region)
    hint = ""
    if uk is not None and uk.score >= threshold:
        hint = f" Hint: licensed sponsor in the UK as {_describe(uk)}."
    elif ind is not None and ind.score >= threshold:
        hint = f" Hint: IND recognised sponsor in the Netherlands as {_describe(ind)}."
    return Check("sponsor_registered", 0, "manual",
                 f"no public sponsor register for {country}: confirm in the dashboard."
                 f"{hint}{signals}", pending=True)


def _check_careers_page(inp: ScoreInput) -> Check:
    own = sorted(inp.source_types & {"ats", "careers"})
    if own:
        where = "company ATS" if "ats" in own else "company careers site"
        return Check("on_careers_page", 1, "auto", f"found on the {where}")
    return Check("on_careers_page", 0, "auto",
                 "seen on an aggregator only; not found on the company's own careers page")


def _check_fresh(inp: ScoreInput, settings: Settings, now: datetime) -> Check:
    if inp.posted_at is None:
        return Check("fresh", 0, "auto", "posting date unknown")
    age = max((now - inp.posted_at).days, 0)
    if age > settings.max_age_days:
        return Check("fresh", 0, "auto",
                     f"posted {age} days ago (limit {settings.max_age_days})")
    if inp.reposted_from is not None:
        return Check("fresh", 0, "auto",
                     f"repost: the same title at this company was already listed on "
                     f"{inp.reposted_from:%d %b %Y} (within {settings.repost_window_days} days)")
    return Check("fresh", 1, "auto", f"posted {age} day{'s' if age != 1 else ''} ago")


def _check_salary(inp: ScoreInput, settings: Settings) -> Check:
    salary = inp.salary if inp.salary and inp.salary.known else extract_salary(inp.description)
    result = check_floor(salary, inp.region, settings)
    return Check("salary_ok", 1 if result.ok else 0, "auto", result.detail)


def _check_contact(inp: ScoreInput) -> Check:
    found = find_named_contact(inp.description, [inp.company_name, *inp.company_aliases])
    if found:
        return Check("named_contact", 1, "auto", f"named contact: {found}")
    return Check("named_contact", 0, "auto", "no recruiter or hiring manager named")


def _check_footprint(inp: ScoreInput) -> Check:
    if inp.footprint_confirmed:
        return Check("company_footprint", 1, "manual", "LinkedIn headcount confirmed by you")
    return Check("company_footprint", 0, "manual",
                 "check the LinkedIn headcount yourself, then confirm in the dashboard",
                 pending=True)


def _check_fee(inp: ScoreInput) -> Check:
    demand = find_fee_demand(f"{inp.title}\n{inp.description}")
    if demand:
        return Check("no_fee", 0, "auto", f"asks the applicant for money: \"{demand}\"")
    return Check("no_fee", 1, "auto", "no fee, deposit or processing charge mentioned")


def score(inp: ScoreInput, settings: Settings, directory: SponsorDirectory | None,
          now: datetime) -> ScoreResult:
    checks = [
        _check_sponsor(inp, settings, directory),
        _check_careers_page(inp),
        _check_fresh(inp, settings, now),
        _check_salary(inp, settings),
        _check_contact(inp),
        _check_footprint(inp),
        _check_fee(inp),
    ]
    total = sum(c.points for c in checks)
    return ScoreResult(score=total, decision=decide(total), checks=checks)
