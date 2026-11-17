"""Application log, follow-ups and the Excel sync (on throwaway workbooks)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from openpyxl import Workbook, load_workbook
from sqlmodel import select

from sponsorjobs import tracker
from sponsorjobs.db import Application, Company, Job, Lead, dumps, init_db, session_scope
from sponsorjobs.tracker import map_headers

USER_HEADERS = ["Date applied", "Company", "Job title", "City", "Country", "Job link", "Score",
                "Visa sponsor (IND)", "Status", "Follow-up date", "Notes"]


@pytest.fixture
def env(settings, tmp_path):
    settings.tracker.workbook = str(tmp_path / "Visa_Sponsor_Application_Guide.xlsx")
    init_db(settings)
    reasons = [{"name": "sponsor_registered", "points": 1, "mode": "auto",
                "detail": "IND recognised sponsor 'Adyen N.V.'", "pending": False}]
    with session_scope(settings) as s:
        company = Company(name="Adyen", norm_name="adyen")
        s.add(company)
        s.flush()
        for n, title in enumerate(["Senior Data Engineer", "AI Engineer"]):
            job = Job(company_id=company.id, company_name="Adyen", title=title,
                      norm_title=title.lower(), region="NL", location="Amsterdam, Netherlands",
                      source="greenhouse", url=f"https://jobs.example/{n}", dedupe_key=f"k{n}")
            s.add(job)
            s.flush()
            lead = Lead(dedupe_key=f"k{n}", job_id=job.id, score=5,
                        decision="apply_with_referral", reasons=dumps(reasons))
            s.add(lead)
    return settings


def lead_ids(settings) -> list[int]:
    with session_scope(settings) as s:
        return [lead.id for lead in s.exec(select(Lead).order_by(Lead.id)).all()]


def user_workbook(path):
    wb = Workbook()
    guide = wb.active
    guide.title = "Guide"
    guide["A1"] = "How to apply under the HSM route"
    guide["A2"] = "Step 1: check the IND register"
    log = wb.create_sheet("Application Log")
    log["A1"] = "My applications"                       # a title row above the headers
    for col, header in enumerate(USER_HEADERS, start=1):
        log.cell(row=2, column=col, value=header)
    log.cell(row=3, column=2, value="Earlier Co")       # a row the user typed by hand
    log.cell(row=3, column=3, value="Data Engineer")
    wb.save(path)


def test_header_mapping_reads_the_users_own_columns():
    mapping = map_headers(USER_HEADERS)
    assert mapping == {"applied_on": 1, "company": 2, "role": 3, "city": 4, "country": 5,
                       "url": 6, "score": 7, "sponsor": 8, "status": 9, "followup": 10,
                       "notes": 11}


def test_mark_applied_schedules_a_day_seven_follow_up(env):
    when = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
    logged = tracker.mark_applied(env, lead_ids(env)[0], "  via careers page ", when=when)
    assert logged.application.followup_due == date(2026, 11, 24)
    assert logged.application.note == "via careers page"
    assert logged.lead.status == "applied"
    assert logged.sync.status == "missing"                # no workbook yet: nothing lost
    again = tracker.mark_applied(env, lead_ids(env)[0], "referral from Sanne")
    assert again.application.id == logged.application.id
    assert again.application.note == "via careers page; referral from Sanne"


def test_followups_due_and_done(env):
    old = datetime.now(UTC) - timedelta(days=8)
    tracker.mark_applied(env, lead_ids(env)[0], when=old)
    tracker.mark_applied(env, lead_ids(env)[1])
    due = tracker.followups(env)
    assert [d.lead.id for d in due] == [lead_ids(env)[0]]
    assert len(tracker.followups(env, include_upcoming=True)) == 2
    assert tracker.mark_followup_done(env, lead_ids(env)[0])
    assert tracker.followups(env) == []
    assert not tracker.mark_followup_done(env, 9999)


def test_sync_appends_below_the_users_rows_and_keeps_other_sheets(env):
    path = tracker.workbook_path(env)
    user_workbook(path)
    logged = tracker.mark_applied(env, lead_ids(env)[0], "first",
                                  when=datetime(2026, 11, 17, tzinfo=UTC))
    assert logged.sync.status == "written" and logged.sync.written == 1

    wb = load_workbook(path)
    assert wb["Guide"]["A2"].value == "Step 1: check the IND register"
    log = wb["Application Log"]
    assert log.cell(row=3, column=2).value == "Earlier Co"           # untouched
    row = [log.cell(row=4, column=c).value for c in range(1, 12)]
    assert row[0].date() == date(2026, 11, 17)
    assert row[1:7] == ["Adyen", "Senior Data Engineer", "Amsterdam", "Netherlands",
                        "https://jobs.example/0", 5]
    assert row[7].startswith("yes: IND recognised sponsor")
    assert row[8] == "Applied" and row[9].date() == date(2026, 11, 24) and row[10] == "first"
    assert list((env.data_dir / "backups").glob("Visa_Sponsor_Application_Guide.*.xlsx"))

    with session_scope(env) as s:
        assert s.exec(select(Application)).one().xlsx_row == 4

    # The next application goes on the next row; a done follow-up updates its status.
    tracker.mark_applied(env, lead_ids(env)[1])
    tracker.mark_followup_done(env, lead_ids(env)[0])
    result = tracker.sync_xlsx(env)
    assert result.status == "written" and result.updated == 1
    log = load_workbook(path)["Application Log"]
    assert log.cell(row=5, column=3).value == "AI Engineer"
    assert log.cell(row=4, column=9).value == "Followed up"
    assert tracker.sync_xlsx(env).status == "nothing"


def test_rows_logged_while_the_workbook_was_missing_are_written_later(env):
    tracker.mark_applied(env, lead_ids(env)[0])
    tracker.mark_applied(env, lead_ids(env)[1])
    user_workbook(tracker.workbook_path(env))
    result = tracker.sync_xlsx(env)
    assert result.written == 2


def test_open_workbook_is_not_touched(env):
    path = tracker.workbook_path(env)
    user_workbook(path)
    lock = path.with_name("~$" + path.name)
    lock.write_text("")
    before = path.read_bytes()
    logged = tracker.mark_applied(env, lead_ids(env)[0])
    assert logged.sync.status == "locked"
    assert path.read_bytes() == before
    lock.unlink()
    assert tracker.sync_xlsx(env).written == 1


def test_missing_sheet_is_created_with_default_headers(env):
    path = tracker.workbook_path(env)
    wb = Workbook()
    wb.active.title = "Guide"
    wb.save(path)
    tracker.mark_applied(env, lead_ids(env)[0])
    log = load_workbook(path)["Application Log"]
    assert [c.value for c in log[1]][:3] == ["Date applied", "Company", "Role"]
    assert log.cell(row=2, column=2).value == "Adyen"


def test_sheet_without_recognisable_columns_is_left_alone(env):
    path = tracker.workbook_path(env)
    wb = Workbook()
    log = wb.active
    log.title = "Application Log"
    log["A1"], log["B1"] = "Foo", "Bar"
    wb.save(path)
    before = path.read_bytes()
    assert tracker.mark_applied(env, lead_ids(env)[0]).sync.status == "error"
    assert path.read_bytes() == before
