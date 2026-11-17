"""Application log: SQLite first, mirrored into the Excel guide's "Application Log" sheet.

SQLite is the source of truth. The workbook is updated after every change when it is
present and not open in Excel; rows that could not be written are written on the next
sync, so nothing is lost while the workbook is missing or locked.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlmodel import select

from .config import Settings
from .db import Application, Job, Lead, session_scope, to_utc, utcnow


@dataclass
class LoggedApplication:
    application: Application
    lead: Lead
    job: Job


def mark_applied(settings: Settings, lead_id: int, note: str = "",
                 when: datetime | None = None) -> LoggedApplication:
    """Log that you applied (you clicked Submit yourself) and schedule the follow-up."""
    applied_at = to_utc(when) if when else utcnow()
    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            raise ValueError(f"no lead with id {lead_id}")
        job = session.get(Job, lead.job_id)
        application = session.exec(
            select(Application).where(Application.lead_id == lead_id)).first()
        if application is None:
            application = Application(
                lead_id=lead_id, applied_at=applied_at, note=note.strip(),
                followup_due=applied_at.date() + timedelta(days=settings.tracker.followup_days))
        elif note.strip():
            # Applying twice is the same application; keep the newest note as well.
            application.note = "; ".join(p for p in (application.note, note.strip()) if p)
        lead.status = "applied"
        lead.updated_at = utcnow()
        session.add_all([application, lead])
        session.flush()
        session.expunge_all()
    return LoggedApplication(application, lead, job)


def mark_skipped(settings: Settings, lead_id: int) -> None:
    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            raise ValueError(f"no lead with id {lead_id}")
        lead.status = "skipped"
        lead.updated_at = utcnow()
        session.add(lead)


def followups(settings: Settings, today: date | None = None, *,
              include_upcoming: bool = False) -> list[LoggedApplication]:
    """Follow-ups that are due (or all open ones), oldest first."""
    today = today or utcnow().date()
    with session_scope(settings) as session:
        query = (select(Application, Lead, Job)
                 .where(Application.lead_id == Lead.id, Lead.job_id == Job.id,
                        Application.followup_done_at == None)  # noqa: E711
                 .order_by(Application.followup_due))
        rows = session.exec(query).all()
        session.expunge_all()
    return [LoggedApplication(a, lead, job) for a, lead, job in rows
            if include_upcoming or a.followup_due <= today]


def mark_followup_done(settings: Settings, lead_id: int) -> bool:
    with session_scope(settings) as session:
        application = session.exec(
            select(Application).where(Application.lead_id == lead_id)).first()
        if application is None:
            return False
        application.followup_done_at = utcnow()
        session.add(application)
    return True
