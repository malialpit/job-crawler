"""Settings and profile loading.

Targets, keywords, thresholds and paths live in config.yaml. Personal details live in
profile.yaml (gitignored). Both files are optional at import time so the test suite and
`sponsorjobs init` work on a fresh checkout; defaults below mirror the shipped config.yaml.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

ROOT = Path(__file__).resolve().parent.parent

PLACEHOLDER_PREFIXES = ("PLACEHOLDER", "TODO", "CHANGEME")

APP_NAME = "sponsorjobs"
APP_VERSION = "0.1.0"


# ------------------------------------------------------------------ models ---


class RegionCfg(BaseModel):
    weight: float = 0.0
    country: str
    country_codes: list[str] = []
    names: list[str] = []
    cities: list[str] = []


class SalaryFloor(BaseModel):
    amount: float
    period: Literal["month", "year"]
    currency: str = "EUR"


class SeedCompany(BaseModel):
    name: str
    careers_url: str | None = None
    aliases: list[str] = []


class SourceCfg(BaseModel):
    enabled: bool = True
    max_pages: int | None = None
    max_results: int | None = None


class HttpCfg(BaseModel):
    rate_limit_seconds: float = 1.0
    timeout_seconds: float = 30.0
    max_retries: int = 2


class DraftingCfg(BaseModel):
    model: str = "claude-opus-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    context_files: list[str] = ["CONTEXT_abroad_job_search.md"]
    cv_sources: dict[str, str] = {}
    max_tokens: int = 16000
    cover_templates: dict[str, str] = {
        "NL": "templates/cover_nl.tex",
        "DE": "templates/cover_de.tex",
        "AE": "templates/cover_ae.tex",
    }
    latex_engines: list[str] = ["pdflatex", "tectonic"]


class TrackerCfg(BaseModel):
    workbook: str = "Visa_Sponsor_Application_Guide.xlsx"
    sheet: str = "Application Log"
    followup_days: int = 7


class ScheduleCfg(BaseModel):
    hour: int = 8
    minute: int = 0
    timezone: str = "Asia/Kolkata"


def _default_regions() -> dict[str, RegionCfg]:
    return {
        "NL": RegionCfg(
            weight=0.6,
            country="Netherlands",
            country_codes=["NL", "NLD"],
            names=["netherlands", "the netherlands", "nederland", "holland"],
            cities=[
                "amsterdam", "rotterdam", "utrecht", "eindhoven", "the hague", "den haag",
                "delft", "veldhoven", "leiden", "haarlem", "groningen", "nijmegen", "arnhem",
                "breda", "tilburg", "den bosch", "'s-hertogenbosch", "amstelveen",
                "hoofddorp", "schiphol", "zaandam", "almere", "maastricht", "enschede",
                "zwolle", "apeldoorn", "hilversum", "amersfoort", "diemen", "zoetermeer",
            ],
        ),
        "DE": RegionCfg(
            weight=0.2,
            country="Germany",
            country_codes=["DE", "DEU"],
            names=["germany", "deutschland"],
            cities=[
                "berlin", "munich", "münchen", "muenchen", "hamburg", "frankfurt", "cologne",
                "köln", "koeln", "stuttgart", "düsseldorf", "dusseldorf", "duesseldorf",
                "leipzig", "dresden", "nuremberg", "nürnberg", "karlsruhe", "hannover",
                "hanover", "bonn", "mannheim", "heidelberg", "walldorf", "dortmund", "essen",
                "bremen", "aachen", "darmstadt", "potsdam", "wiesbaden", "mainz", "münster",
                "bavaria", "bayern", "hesse", "hessen", "baden-württemberg",
                "north rhine-westphalia",
            ],
        ),
        "AE": RegionCfg(
            weight=0.2,
            country="United Arab Emirates",
            country_codes=["AE", "ARE", "UAE"],
            names=["united arab emirates", "uae", "u.a.e.", "emirates"],
            cities=["dubai", "abu dhabi", "sharjah", "ajman", "ras al khaimah", "fujairah",
                    "al ain"],
        ),
    }


def _default_sources() -> dict[str, SourceCfg]:
    return {
        "greenhouse": SourceCfg(),
        "lever": SourceCfg(),
        # api.smartrecruiters.com/robots.txt disallows every agent.
        "smartrecruiters": SourceCfg(enabled=False),
        "workable": SourceCfg(),
        "relocate_me": SourceCfg(max_pages=40),
        "eures": SourceCfg(max_results=100),
        "careers_sitemap": SourceCfg(max_pages=60),
    }


class Settings(BaseModel):
    regions: dict[str, RegionCfg] = Field(default_factory=_default_regions)
    titles: list[str] = [
        "senior data engineer", "data engineer", "analytics engineer", "AI engineer",
        "LLM engineer", "machine learning engineer", "backend engineer python",
        "solutions engineer", "forward deployed engineer",
    ]
    must_have_any: list[str] = [
        "python", "pyspark", "databricks", "spark", "airflow", "snowflake", "fastapi",
        "django", "kafka", "langchain", "llm",
    ]
    exclude: list[str] = [
        "intern", "junior", "working student", "dutch required", "german required (C1)",
        "no sponsorship",
    ]
    max_age_days: int = 30
    repost_window_days: int = 60
    salary_floor: dict[str, SalaryFloor | None] = Field(
        default_factory=lambda: {
            "NL": SalaryFloor(amount=4357, period="month"),
            "DE": SalaryFloor(amount=45934, period="year"),
            "AE": None,
        }
    )
    nl_annual_to_monthly_divisor: float = 12.96
    sponsor_keywords: list[str] = [
        "relocation", "visa sponsorship", "highly skilled migrant", "30% ruling",
        "blue card", "visa-sponsoring",
    ]
    sponsor_match_threshold: int = 90
    uk_register_counts_for_nl: bool = True
    seed_companies: list[SeedCompany] = []
    sources: dict[str, SourceCfg] = Field(default_factory=_default_sources)
    http: HttpCfg = HttpCfg()
    drafting: DraftingCfg = DraftingCfg()
    tracker: TrackerCfg = TrackerCfg()
    schedule: ScheduleCfg = ScheduleCfg()

    # Filled in by load_settings(); not read from yaml.
    root: Path = ROOT
    data_dir: Path = ROOT / "data"

    @field_validator("regions")
    @classmethod
    def _upper_region_keys(cls, v: dict[str, RegionCfg]) -> dict[str, RegionCfg]:
        return {k.upper(): r for k, r in v.items()}

    @field_validator("salary_floor")
    @classmethod
    def _upper_floor_keys(cls, v: dict[str, Any]) -> dict[str, Any]:
        return {k.upper(): f for k, f in v.items()}

    # ---- paths -------------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "sponsorjobs.db"

    @property
    def registers_dir(self) -> Path:
        return self.data_dir / "registers"

    @property
    def leads_dir(self) -> Path:
        return self.data_dir / "leads"

    @property
    def browser_dir(self) -> Path:
        return self.data_dir / "browser"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    def resolve(self, path: str | Path) -> Path:
        """Resolve a config path: absolute stays, relative is taken from the repo root."""
        p = Path(path).expanduser()
        return p if p.is_absolute() else self.root / p

    def source_enabled(self, name: str) -> bool:
        cfg = self.sources.get(name)
        return cfg.enabled if cfg else True

    def region_weight(self, region: str | None) -> float:
        cfg = self.regions.get(region or "")
        return cfg.weight if cfg else 0.0

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.registers_dir, self.leads_dir, self.browser_dir,
                  self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)


# ----------------------------------------------------------------- profile ---


class StandardAnswer(BaseModel):
    """A canned answer for a free-text or choice question, matched on the label text."""

    key: str
    patterns: list[str]
    # One answer for every region, or a mapping such as {NL: ..., DE: ..., default: ...}.
    # {company}, {role}, {city} and {hook} are filled in from the lead's draft.
    answer: str | dict[str, str]
    # short answers go into inputs and selects; long ones only into text areas
    kind: Literal["short", "long"] = "short"

    def for_region(self, region: str | None) -> str | None:
        if isinstance(self.answer, str):
            return self.answer
        upper = {k.upper(): v for k, v in self.answer.items()}
        return upper.get((region or "").upper()) or upper.get("DEFAULT")


class Profile(BaseModel):
    name: str = "PLACEHOLDER full name"
    first_name: str = "PLACEHOLDER"
    last_name: str = "PLACEHOLDER"
    email: str = "PLACEHOLDER"
    phone: str = "PLACEHOLDER"
    location: str = "PLACEHOLDER"
    city: str = "PLACEHOLDER"
    country: str = "PLACEHOLDER"
    nationality: str = "PLACEHOLDER"
    linkedin: str = "PLACEHOLDER"
    github: str = "PLACEHOLDER"
    website: str = "https://www.alpitmali.com"
    headline: str = "PLACEHOLDER"
    current_title: str = "PLACEHOLDER"
    current_company: str = "PLACEHOLDER"
    years_experience: str = "PLACEHOLDER"
    cv: dict[str, str] = {}
    work_authorisation: dict[str, str] = {}
    standard_answers: list[StandardAnswer] = []

    @field_validator("cv")
    @classmethod
    def _upper_cv_keys(cls, v: dict[str, str]) -> dict[str, str]:
        return {k.upper(): p for k, p in v.items()}

    @field_validator("work_authorisation", mode="before")
    @classmethod
    def _stringify(cls, v: Any) -> Any:
        # YAML turns a bare yes/no into a bool; forms want the words.
        if isinstance(v, dict):
            return {k: _yes_no(val) for k, val in v.items()}
        return v

    def cv_for(self, region: str | None) -> Path | None:
        raw = self.cv.get((region or "").upper())
        if not raw or is_placeholder(raw):
            return None
        return Path(raw).expanduser()

    def value(self, field: str) -> str | None:
        """A profile value, or None when it is missing or still a placeholder."""
        raw = getattr(self, field, None)
        if raw is None or is_placeholder(str(raw)):
            return None
        return str(raw)


def _yes_no(val: Any) -> str:
    if isinstance(val, bool):
        return "Yes" if val else "No"
    return str(val)


def is_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    return not text or text.upper().startswith(PLACEHOLDER_PREFIXES)


# ----------------------------------------------------------------- loading ---


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping at the top level")
    return data


def load_settings(config_path: str | Path | None = None,
                  data_dir: str | Path | None = None) -> Settings:
    load_dotenv(ROOT / ".env")
    path = Path(config_path or os.environ.get("SPONSORJOBS_CONFIG") or ROOT / "config.yaml")
    path = path.expanduser()
    if not path.is_absolute():
        path = ROOT / path
    data = _read_yaml(path)
    settings = Settings(**data)
    settings.root = path.parent if path.exists() else ROOT
    chosen = data_dir or os.environ.get("SPONSORJOBS_DATA_DIR")
    settings.data_dir = settings.resolve(chosen) if chosen else settings.root / "data"
    return settings


def load_profile(profile_path: str | Path | None = None) -> Profile:
    load_dotenv(ROOT / ".env")
    path = Path(profile_path or os.environ.get("SPONSORJOBS_PROFILE") or ROOT / "profile.yaml")
    path = path.expanduser()
    if not path.is_absolute():
        path = ROOT / path
    return Profile(**_read_yaml(path))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()


@lru_cache(maxsize=1)
def get_profile() -> Profile:
    return load_profile()


def contact_email() -> str | None:
    """Email for the User-Agent: env override first, then the profile."""
    env = os.environ.get("SPONSORJOBS_CONTACT_EMAIL")
    if env and not is_placeholder(env):
        return env.strip()
    return get_profile().value("email")


def user_agent() -> str:
    email = contact_email()
    contact = f"contact: {email}" if email else "contact: not configured"
    return f"{APP_NAME}/{APP_VERSION} (personal job search tool; {contact})"
