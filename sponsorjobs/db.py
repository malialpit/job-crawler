"""SQLModel tables: Company, Job, Lead, Application, SponsorRecord.

One Job row per posting URL. Postings that share a dedupe key (company, title, region)
collapse into a single Lead, which always points at the best currently open posting.
Datetimes are timezone-aware UTC everywhere; SQLModel converts on the way in and out.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import Engine, event
from sqlmodel import Field, Session, SQLModel, create_engine

from .config import Settings, get_settings


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_utc(value: datetime | None) -> datetime | None:
    """Aware UTC. A naive value is taken to already be UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


# ------------------------------------------------------------------ tables ---


class Company(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    norm_name: str = Field(index=True, unique=True)
    careers_url: str | None = None
    # greenhouse | lever | smartrecruiters | workable | workday | ashby | ... | custom
    ats: str | None = Field(default=None, index=True)
    ats_token: str | None = None
    ats_extra: str = "{}"          # JSON, e.g. {"lever_region": "eu"}
    aliases: str = "[]"            # JSON list: brand variants and legal names
    is_seed: bool = False
    discovery_note: str | None = None
    discovered_at: datetime | None = None
    # Manual checks, set from the dashboard.
    footprint_confirmed: bool = False          # check 6: LinkedIn headcount looked at
    sponsor_confirmed: bool | None = None      # check 1 override (DE and AE are manual)
    created_at: datetime = Field(default_factory=utcnow)

    def alias_list(self) -> list[str]:
        return loads(self.aliases, [])

    def extra(self) -> dict[str, Any]:
        return loads(self.ats_extra, {})


class SponsorRecord(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    register_name: str = Field(index=True)     # ind_nl | uk
    name: str
    norm_name: str = Field(index=True)
    city: str | None = None
    detail: str | None = None                  # KvK number (IND) or route and rating (UK)
    fetched_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    company_id: int = Field(foreign_key="company.id", index=True)
    company_name: str
    title: str
    norm_title: str
    region: str = Field(index=True)            # NL | DE | AE
    location: str = ""
    remote: bool = False
    source: str = Field(index=True)            # greenhouse, lever, relocate_me, ...
    source_type: str = "ats"                   # ats | careers | aggregator
    external_id: str = ""
    url: str = Field(index=True, unique=True)
    apply_url: str | None = None
    description: str = ""
    posted_at: datetime | None = None
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    is_active: bool = True
    closed_at: datetime | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: str | None = None           # hour | month | year
    salary_text: str | None = None
    sponsor_signals: str = "[]"                # JSON list of sponsor keywords found
    matched_title: str | None = None           # which configured title it matched
    dedupe_key: str = Field(index=True)
    repost_of: int | None = None               # earlier Job with the same dedupe key
    scored_at: datetime | None = None
    extra: str = "{}"                          # JSON from the source, e.g. the board token

    def extra_data(self) -> dict[str, Any]:
        return loads(self.extra, {})

    def signals(self) -> list[str]:
        return loads(self.sponsor_signals, [])


class Lead(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    dedupe_key: str = Field(index=True, unique=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    score: int = 0
    decision: str = "skip"                     # apply | apply_with_referral | skip
    rank: float = 0.0                          # score + region weight, for sorting
    reasons: str = "[]"                        # JSON list of check results
    status: str = Field(default="new", index=True)  # new|drafted|prefilled|applied|skipped
    draft_dir: str | None = None
    cover_letter_pdf: str | None = None
    draft_json: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def reason_list(self) -> list[dict[str, Any]]:
        return loads(self.reasons, [])


class Application(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", index=True)
    applied_at: datetime = Field(default_factory=utcnow)
    note: str = ""
    followup_due: date
    followup_done_at: datetime | None = None
    xlsx_row: int | None = None                # row written in the Application Log sheet


# ------------------------------------------------------------------ engine ---

_engines: dict[str, Engine] = {}


def get_engine(settings: Settings | None = None) -> Engine:
    settings = settings or get_settings()
    key = str(settings.db_path)
    if key not in _engines:
        Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{settings.db_path}",
                               connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")   # dashboard reads while the CLI writes
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

        _engines[key] = engine
    return _engines[key]


def init_db(settings: Settings | None = None) -> Engine:
    engine = get_engine(settings)
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    return engine


def _add_missing_columns(engine: Engine) -> None:
    """Tiny migration: add columns that newer versions of a table have gained.

    create_all() never alters an existing table, so a database made by an older
    version would otherwise miss them.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            present = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in present:
                    continue
                kind = column.type.compile(dialect=engine.dialect)
                default = ""
                if column.default is not None and getattr(column.default, "is_scalar", False):
                    value = column.default.arg
                    default = f" DEFAULT {value!r}" if isinstance(value, str) else \
                        f" DEFAULT {int(value)}" if isinstance(value, bool | int) else ""
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {kind}{default}'))


@contextmanager
def session_scope(settings: Settings | None = None) -> Iterator[Session]:
    """A session that commits on success and rolls back on error."""
    session = Session(get_engine(settings), expire_on_commit=False)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
