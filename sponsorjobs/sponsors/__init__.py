"""Sponsor registers: download weekly, store in SponsorRecord, match company names."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, insert
from sqlmodel import Session, select

from ..config import Settings
from ..db import SponsorRecord, to_utc, utcnow
from . import ind_nl, uk_register
from .ind_nl import RegisterFormatError, SponsorEntry
from .matcher import NO_MATCH, RegisterIndex, SponsorMatch, match_company, normalise_name

REFRESH_DAYS = 7
REGISTERS = {
    ind_nl.REGISTER: ind_nl,
    uk_register.REGISTER: uk_register,
}
RAW_FILES = {ind_nl.REGISTER: "ind_nl.html", uk_register.REGISTER: "uk_register.csv"}

__all__ = [
    "REGISTERS", "RegisterFormatError", "RefreshResult", "SponsorDirectory", "SponsorEntry",
    "SponsorMatch", "refresh_register", "refresh_registers", "register_status",
]


@dataclass
class RefreshResult:
    register: str
    status: str                 # downloaded | cached | failed
    rows: int = 0
    fetched_at: datetime | None = None
    message: str = ""


def _meta_path(settings: Settings) -> Path:
    return settings.registers_dir / "meta.json"


def _read_meta(settings: Settings) -> dict:
    path = _meta_path(settings)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _write_meta(settings: Settings, meta: dict) -> None:
    settings.registers_dir.mkdir(parents=True, exist_ok=True)
    _meta_path(settings).write_text(json.dumps(meta, indent=2), encoding="utf-8")


def register_status(settings: Settings) -> dict[str, dict]:
    """What we hold for each register: rows, when fetched, where from."""
    return _read_meta(settings)


def _is_fresh(entry: dict | None, now: datetime) -> bool:
    if not entry or not entry.get("fetched_at"):
        return False
    fetched = to_utc(datetime.fromisoformat(entry["fetched_at"]))
    return now - fetched < timedelta(days=REFRESH_DAYS)


def store_entries(session: Session, register: str, entries: list[SponsorEntry],
                  fetched_at: datetime) -> int:
    """Replace every stored row of one register with a fresh download."""
    session.exec(delete(SponsorRecord).where(SponsorRecord.register_name == register))
    rows = [
        {
            "register_name": register,
            "name": e.name,
            "norm_name": normalise_name(e.name),
            "city": e.city,
            "detail": e.detail,
            "fetched_at": fetched_at,
        }
        for e in entries
    ]
    for start in range(0, len(rows), 5000):
        session.exec(insert(SponsorRecord), params=rows[start:start + 5000])
    return len(rows)


def refresh_register(register: str, client, session: Session, settings: Settings,  # noqa: ANN001
                     *, force: bool = False) -> RefreshResult:
    """Download one register unless the copy we hold is under a week old.

    A failed or malformed download never replaces a good stored copy.
    """
    module = REGISTERS[register]
    now = utcnow()
    meta = _read_meta(settings)
    held = session.exec(
        select(SponsorRecord.id).where(SponsorRecord.register_name == register).limit(1)
    ).first()
    if not force and held is not None and _is_fresh(meta.get(register), now):
        entry = meta[register]
        return RefreshResult(register, "cached", entry.get("rows", 0),
                             to_utc(datetime.fromisoformat(entry["fetched_at"])),
                             "under a week old")
    try:
        entries, raw, url = module.fetch(client)
    except Exception as exc:  # noqa: BLE001 - keep the old copy, report the reason
        entry = meta.get(register) or {}
        return RefreshResult(register, "failed", entry.get("rows", 0), None,
                             f"{type(exc).__name__}: {exc}")
    rows = store_entries(session, register, entries, now)
    settings.registers_dir.mkdir(parents=True, exist_ok=True)
    (settings.registers_dir / RAW_FILES[register]).write_text(raw, encoding="utf-8")
    meta[register] = {"fetched_at": now.isoformat(), "rows": rows, "source_url": url,
                      "label": module.LABEL}
    _write_meta(settings, meta)
    return RefreshResult(register, "downloaded", rows, now, url)


def refresh_registers(client, session: Session, settings: Settings, *,  # noqa: ANN001
                      force: bool = False) -> list[RefreshResult]:
    return [refresh_register(name, client, session, settings, force=force)
            for name in REGISTERS]


class SponsorDirectory:
    """Loads the stored registers once and answers 'is this company a sponsor?'."""

    def __init__(self, indexes: dict[str, RegisterIndex]) -> None:
        self.indexes = indexes

    @classmethod
    def from_db(cls, session: Session) -> "SponsorDirectory":
        indexes: dict[str, RegisterIndex] = {}
        for register in REGISTERS:
            rows = session.exec(
                select(SponsorRecord.name, SponsorRecord.detail, SponsorRecord.city)
                .where(SponsorRecord.register_name == register)
            ).all()
            details = [" | ".join(p for p in (city, detail) if p) or None
                       for _, detail, city in rows]
            indexes[register] = RegisterIndex(register, [r[0] for r in rows], details)
        return cls(indexes)

    def size(self, register: str) -> int:
        index = self.indexes.get(register)
        return len(index) if index else 0

    def match(self, names: list[str], register: str) -> SponsorMatch:
        index = self.indexes.get(register)
        if index is None or len(index) == 0:
            return NO_MATCH
        return match_company(names, index)
