"""Application log: SQLite first, mirrored into the Excel guide's "Application Log" sheet.

SQLite is the source of truth. The workbook is updated after every change when it is
present and not open in Excel; rows that could not be written are written on the next
sync, so nothing is lost while the workbook is missing or locked.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlmodel import select

from .config import Settings
from .db import Application, Job, Lead, session_scope, to_utc, utcnow


@dataclass
class LoggedApplication:
    application: Application
    lead: Lead
    job: Job
    sync: "SyncResult | None" = None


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
    result = sync_xlsx(settings)
    with session_scope(settings) as session:
        application = session.get(Application, application.id)
        session.expunge_all()
    return LoggedApplication(application, lead, job, result)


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


# ------------------------------------------------------------------- Excel sync ---

DEFAULT_HEADERS = ["Date applied", "Company", "Role", "City", "Country", "Job link", "Score",
                   "Decision", "Sponsor check", "Status", "Follow-up date", "Cover letter",
                   "Notes", "sponsorjobs id"]
# Specific before general: "Follow-up date" must not be read as the applied date.
COLUMN_KEYS: list[tuple[str, re.Pattern[str]]] = [(k, re.compile(p, re.I)) for k, p in [
    ("followup", r"follow"),
    ("lead_id", r"sponsorjobs|lead\s*id|^\s*id\s*$"),
    ("url", r"link|url|posting"),
    ("cover_letter", r"cover"),
    ("referral", r"referr"),
    ("sponsor", r"sponsor|\bind\b|register"),
    ("salary", r"salary|pay\b|compensation"),
    ("score", r"score|genuine"),
    ("decision", r"decision|verdict"),
    ("status", r"status|stage|outcome"),
    ("source", r"source|channel|found (on|via)"),
    ("notes", r"note|comment|remark"),
    ("applied_on", r"date|applied|when"),
    ("company", r"company|employer|organi[sz]ation"),
    ("role", r"role|title|position|job"),
    ("city", r"city|location|town"),
    ("country", r"country|region"),
]]
COUNTRY = {"NL": "Netherlands", "DE": "Germany", "AE": "United Arab Emirates"}
KEEP_BACKUPS = 10


@dataclass
class SyncResult:
    status: str            # written | nothing | missing | locked | error
    written: int = 0
    updated: int = 0
    message: str = ""


def workbook_path(settings: Settings) -> Path:
    return settings.resolve(settings.tracker.workbook)


def _lock_file(path: Path) -> Path:
    return path.with_name("~$" + path.name)


def map_headers(headers: list[str | None]) -> dict[str, int]:
    """Our field -> 1-based column, read from the sheet's own header names."""
    mapping: dict[str, int] = {}
    for col, header in enumerate(headers, start=1):
        if not header or not str(header).strip():
            continue
        for key, pattern in COLUMN_KEYS:
            if key not in mapping and pattern.search(str(header)):
                mapping[key] = col
                break
    return mapping


def _header_row(ws) -> int | None:  # noqa: ANN001 - openpyxl worksheet
    best_row, best = None, 1
    for row in range(1, min(ws.max_row, 10) + 1):
        filled = sum(1 for cell in ws[row] if isinstance(cell.value, str) and cell.value.strip())
        if filled > best:
            best_row, best = row, filled
    return best_row


def _values(item: LoggedApplication) -> dict[str, object]:
    lead, job, app = item.lead, item.job, item.application
    reasons = {r["name"]: r for r in lead.reason_list()}
    sponsor = reasons.get("sponsor_registered", {})
    return {
        "applied_on": to_utc(app.applied_at).date(),
        "company": job.company_name,
        "role": job.title,
        "city": (job.location or "").split(",")[0].split(";")[0].strip(),
        "country": COUNTRY.get(job.region, job.region),
        "url": job.url,
        "score": lead.score,
        "decision": lead.decision.replace("_", " "),
        "sponsor": ("yes: " if sponsor.get("points") else "no: ") + str(sponsor.get("detail", ""))[:120],
        "status": "Applied" if app.followup_done_at is None else "Followed up",
        "followup": app.followup_due,
        "cover_letter": lead.cover_letter_pdf or "",
        "referral": "",
        "salary": "",
        "source": job.source,
        "notes": app.note,
        "lead_id": lead.id,
    }


def _same(cell_value: object, value: object) -> bool:
    """openpyxl reads dates back as datetimes: compare them as dates."""
    if isinstance(cell_value, datetime) and isinstance(value, date) \
            and not isinstance(value, datetime):
        return cell_value.date() == value
    return cell_value == value


def sync_xlsx(settings: Settings) -> SyncResult:
    """Append unwritten applications to the Application Log sheet; refresh status cells."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font

    path = workbook_path(settings)
    with session_scope(settings) as session:
        rows = session.exec(select(Application, Lead, Job).where(
            Application.lead_id == Lead.id, Lead.job_id == Job.id)
            .order_by(Application.applied_at)).all()
        session.expunge_all()
    items = [LoggedApplication(a, lead, job) for a, lead, job in rows]
    pending = [i for i in items if i.application.xlsx_row is None]
    if not path.exists():
        return SyncResult("missing", message=f"{path.name} not found at {path}; "
                          f"{len(pending)} application(s) will be written once it is there")
    if _lock_file(path).exists():
        return SyncResult("locked", message=f"{path.name} is open in Excel; close it and run "
                          "`sponsorjobs followups` to write the log")
    if not items:
        return SyncResult("nothing", message="no applications logged yet")

    try:
        wb = load_workbook(path, keep_vba=path.suffix.lower() == ".xlsm")
    except Exception as exc:  # noqa: BLE001 - a corrupt or foreign file is reported, not touched
        return SyncResult("error", message=f"could not open {path.name}: {exc}")
    sheet_name = settings.tracker.sheet
    if sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
    else:
        ws = wb.create_sheet(sheet_name)
    header_row = _header_row(ws)
    if header_row is None:
        header_row = 1
        for col, header in enumerate(DEFAULT_HEADERS, start=1):
            ws.cell(row=1, column=col, value=header).font = Font(bold=True)
    headers = [cell.value for cell in ws[header_row]]
    mapping = map_headers(headers)
    if not {"company", "role"} <= set(mapping):
        return SyncResult("error", message=f"the '{sheet_name}' sheet has no Company and Role "
                          "columns sponsorjobs can recognise; nothing was written")

    last = header_row
    for row in range(header_row + 1, ws.max_row + 1):
        if any(ws.cell(row=row, column=c).value not in (None, "") for c in mapping.values()):
            last = row

    written = updated = 0
    row_for: dict[int, int] = {}
    for item in items:
        values = _values(item)
        if item.application.xlsx_row is None:
            last += 1
            target = last
            for key, col in mapping.items():
                cell = ws.cell(row=target, column=col, value=values.get(key))
                if key in ("applied_on", "followup"):
                    cell.number_format = "yyyy-mm-dd"
            row_for[item.application.id] = target
            written += 1
        else:
            target = item.application.xlsx_row
            for key in ("status", "followup"):
                if key in mapping and not _same(ws.cell(row=target, column=mapping[key]).value,
                                                values[key]):
                    ws.cell(row=target, column=mapping[key], value=values[key])
                    updated += 1
    if not written and not updated:
        return SyncResult("nothing", message=f"{path.name} is up to date")

    backups = settings.data_dir / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, backups / f"{path.stem}.{stamp}{path.suffix}")
    for old in sorted(backups.glob(f"{path.stem}.*{path.suffix}"))[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)
    wb.save(path)

    with session_scope(settings) as session:
        for app_id, row in row_for.items():
            application = session.get(Application, app_id)
            application.xlsx_row = row
            session.add(application)
    return SyncResult("written", written, updated,
                      f"{path.name}: {written} row(s) added, {updated} cell(s) updated "
                      f"(backup in {backups})")
