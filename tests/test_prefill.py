"""Prefill: ATS detection, label mapping, the never-submit rules, and a real browser run."""

from __future__ import annotations

from pathlib import Path

import pytest

from sponsorjobs.config import Profile, StandardAnswer
from sponsorjobs.db import Company, Job, dumps
from sponsorjobs.prefill import (
    AnswerBook,
    FieldInfo,
    ForbiddenClick,
    detect_ats,
    fill_page,
    form_url,
    is_forbidden_control,
    pick_option,
    plan_actions,
    safe_check,
)

from .conftest import FIXTURES


def answers(profile: Profile) -> Profile:
    profile.standard_answers = [
        StandardAnswer(key="requires_sponsorship",
                       patterns=[r"require.{0,40}(sponsor|visa|work permit)"], answer="Yes"),
        StandardAnswer(key="authorised_to_work",
                       patterns=[r"(authori[sz]ed|eligible|entitled|right).{0,30}work"], answer="No"),
        StandardAnswer(key="notice_period", patterns=["notice period"], answer="30 days"),
        StandardAnswer(key="salary_expectation", patterns=["salary expect"], answer="PLACEHOLDER"),
        StandardAnswer(key="why_company", kind="long", patterns=[r"why (do you want|would you like)"],
                       answer="I am applying for the {role} position at {company} because {hook}."),
    ]
    return profile


@pytest.fixture
def book(profile, tmp_path) -> AnswerBook:
    cv = tmp_path / "resume_nl.pdf"
    cv.write_bytes(b"%PDF-1.4 test cv")
    return AnswerBook(profile=answers(profile), region="NL", cv_path=cv,
                      vars={"company": "Adyen", "role": "Senior Data Engineer", "city": "Amsterdam",
                            "hook": "your feature store migration needs Spark pipelines"})


# ---------------------------------------------------------------- safety ---

@pytest.mark.parametrize("text, kind", [
    ("Submit application", ""), ("Apply now", ""), ("Apply for this job", ""), ("Send", ""),
    ("Confirm", ""), ("Solliciteer nu", ""), ("Versturen", ""), ("Jetzt bewerben", ""),
    ("Absenden", ""), ("Bestätigen", ""), ("", "submit"), ("Next", "submit"),
])
def test_forbidden_controls(text, kind):
    assert is_forbidden_control(text, kind)


@pytest.mark.parametrize("text", ["Attach", "Upload file", "Yes", "No", "Add another", "Next", ""])
def test_allowed_controls(text):
    assert not is_forbidden_control(text, "radio")


# ------------------------------------------------------------------ ATS ---

@pytest.mark.parametrize("url, html, expected", [
    ("https://job-boards.greenhouse.io/adyen/jobs/123", "", "greenhouse"),
    ("https://databricks.com/company/careers/open-positions/job?gh_jid=8805655002", "", "greenhouse"),
    ("https://jobs.lever.co/palantir/e6be/apply", "", "lever"),
    ("https://jobs.eu.lever.co/acme/1", "", "lever"),
    ("https://ing.wd3.myworkdayjobs.com/en-US/ICSGBLCOR/job/x", "", "workday"),
    ("https://jobs.smartrecruiters.com/AcmeGroup/7", "", "smartrecruiters"),
    ("https://apply.workable.com/acme/j/ABC/apply/", "", "workable"),
    ("https://careers.example.com/job/1", '<div id="grnhse_app"></div>', "greenhouse"),
    ("https://careers.example.com/job/1", '<div data-automation-id="jobPostingHeader">', "workday"),
    ("https://careers.example.com/job/1", "<form></form>", "unknown"),
])
def test_detect_ats(url, html, expected):
    assert detect_ats(url, html) == expected


def _job(**kw) -> Job:
    base = dict(company_id=1, company_name="Adyen", title="Senior Data Engineer",
                norm_title="senior data engineer", region="NL", source="greenhouse",
                external_id="6919020", url="https://job-boards.greenhouse.io/adyen/jobs/6919020",
                dedupe_key="k")
    base.update(kw)
    return Job(**base)


def test_form_url_opens_the_form_directly_so_no_apply_button_is_clicked():
    url, ats = form_url(_job())
    assert (url, ats) == ("https://job-boards.greenhouse.io/embed/job_app?for=adyen&token=6919020",
                          "greenhouse")
    hosted = _job(url="https://databricks.com/careers/job?gh_jid=8805655002",
                  external_id="8805655002", extra=dumps({"board_token": "databricks"}))
    assert form_url(hosted)[0].endswith("for=databricks&token=8805655002")
    company = Company(name="Miro", norm_name="miro", ats_extra=dumps(
        {"boards": [{"ats": "greenhouse", "token": "realtimeboardglobal", "verified": True}]}))
    miro = _job(url="https://miro.com/careers/vacancy/8654691002/", external_id="8654691002")
    assert "for=realtimeboardglobal" in form_url(miro, company)[0]

    lever = _job(source="lever", url="https://jobs.lever.co/acme/abc", apply_url=None)
    assert form_url(lever) == ("https://jobs.lever.co/acme/abc/apply", "lever")
    workable = _job(source="workable", url="https://apply.workable.com/acme/j/ABC", apply_url=None)
    assert form_url(workable)[0] == "https://apply.workable.com/acme/j/ABC/apply/"
    workday = _job(source="careers_sitemap", url="https://ing.wd3.myworkdayjobs.com/x/job/1",
                   apply_url=None)
    assert form_url(workday) == ("https://ing.wd3.myworkdayjobs.com/x/job/1", "workday")


# --------------------------------------------------------------- mapping ---

def F(idx, label, tag="input", type_="text", **kw) -> FieldInfo:
    return FieldInfo(idx=idx, tag=tag, type=type_, label=label, question=kw.pop("question", label), **kw)


def test_plan_maps_fields_by_label_text(book):
    fields = [
        F(0, "First Name *", required=True), F(1, "Last Name *", required=True),
        F(2, "Email", type_="email"), F(3, "Phone"), F(4, "LinkedIn Profile"),
        F(5, "Website"), F(6, "Current company", value="Prefilled Ltd"),
        F(7, "Resume/CV *", type_="file", required=True),
        F(8, "Will you now or in the future require visa sponsorship?", tag="select",
          type_="select", options=["Please select", "Yes", "No"]),
        F(9, "Yes", type_="radio", name="auth", question="Are you legally authorised to work here?"),
        F(10, "No", type_="radio", name="auth", question="Are you legally authorised to work here?"),
        F(11, "What is your notice period?"),
        F(12, "Why do you want to work at Adyen?", tag="textarea", type_="textarea", required=True),
        F(13, "What are your salary expectations?", required=True),
        F(14, "I agree to the privacy policy", type_="checkbox", required=True),
        F(15, "Favourite colour?", required=True),
    ]
    actions, needs = plan_actions(fields, book)
    by_idx = {a.idx: a for a in actions}
    assert by_idx[0].value == "Test" and by_idx[1].value == "Person"
    assert by_idx[2].value == "test.person@example.org" and by_idx[3].value == "+31 600000000"
    assert by_idx[4].value.startswith("https://www.linkedin.com/")
    assert by_idx[5].value == "https://example.org"
    assert 6 not in by_idx                                   # never overwrite what is there
    assert by_idx[7].kind == "upload" and by_idx[7].value.endswith("resume_nl.pdf")
    assert (by_idx[8].kind, by_idx[8].value) == ("select", "Yes")
    assert (by_idx[10].kind, by_idx[10].value) == ("check", "No")
    assert by_idx[11].value == "30 days"
    why = by_idx[12]
    assert why.review is True
    assert why.value == ("I am applying for the Senior Data Engineer position at Adyen because "
                         "your feature store migration needs Spark pipelines.")
    assert 13 not in by_idx and 14 not in by_idx and 15 not in by_idx
    assert any("salary expectations" in n and "salary_expectation" in n for n in needs)
    assert any("privacy policy" in n and "tick it yourself" in n for n in needs)
    assert any("Favourite colour" in n for n in needs)


def test_long_answers_only_go_into_text_areas(book):
    actions, _ = plan_actions([F(0, "Why do you want to work at Adyen?")], book)
    assert actions == []


def test_answers_that_need_a_draft_wait_for_one(book):
    book.vars["hook"] = ""
    actions, needs = plan_actions(
        [F(0, "Why do you want to work at Adyen?", tag="textarea", type_="textarea")], book)
    assert actions == [] and any("needs a draft" in n for n in needs)


def test_missing_cv_is_reported(book):
    book.cv_path = None
    _, needs = plan_actions([F(0, "Resume *", type_="file", required=True)], book)
    assert any("no CV for NL" in n for n in needs)


def test_cover_letter_upload_and_text(book, tmp_path):
    pdf = tmp_path / "cover_letter.pdf"
    pdf.write_bytes(b"%PDF")
    book.cover_pdf, book.cover_text = pdf, "Dear Hiring Team, ..."
    actions, _ = plan_actions([F(0, "Cover Letter", type_="file"),
                               F(1, "Cover letter", tag="textarea", type_="textarea")], book)
    assert actions[0].kind == "upload" and actions[0].value.endswith("cover_letter.pdf")
    assert actions[1].value == "Dear Hiring Team, ..." and actions[1].review


@pytest.mark.parametrize("options, answer, expected", [
    (["Please select", "Yes", "No"], "Yes", "Yes"),
    (["--", "Yes, I will", "No, I will not"], "No", "No, I will not"),
    (["Select...", "Netherlands", "Germany", "India"], "India", "India"),
    (["Choose", "0-2 years", "3-5 years"], "Yes", None),
    (["Please select", "Option A"], "Something else entirely", None),
])
def test_pick_option(options, answer, expected):
    assert pick_option(options, answer) == expected


# ------------------------------------------------------------ real browser ---

def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


browser = pytest.mark.skipif(not _chromium_available(), reason="Playwright Chromium not installed")


@pytest.fixture
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_page()
        pg.goto((FIXTURES / "apply_form.html").as_uri())
        yield pg
        b.close()


@browser
@pytest.mark.browser
def test_fill_page_end_to_end_and_nothing_is_submitted(page, book):
    report = fill_page(page, book)
    value = lambda sel: page.eval_on_selector(sel, "el => el.value")  # noqa: E731
    assert value("#a1") == "Test" and value("#a2") == "Person"
    assert value("#a3") == "test.person@example.org"
    assert value("#a4") == "+31 600000000"                       # aria-label
    assert value("#a5").startswith("https://www.linkedin.com/")   # aria-labelledby
    assert value("#a7") == "Prefilled Ltd"                        # left alone
    # Type-ahead: typed key by key, then the matching option was picked from the list.
    assert page.eval_on_selector("#loc", "el => el.dataset.chosen") == "Surat, Gujarat, India"
    assert page.eval_on_selector("#cv", "el => el.files.length") == 1
    assert page.eval_on_selector("#cv", "el => el.files[0].name") == "resume_nl.pdf"
    assert page.eval_on_selector("#q1", "el => el.options[el.selectedIndex].text") == "Yes"
    assert page.eval_on_selector("input[name=auth][value=n]", "el => el.checked") is True
    assert value("#q2") == "30 days"
    assert value("#q3").startswith("I am applying for the Senior Data Engineer position at Adyen")
    assert value("#q4") == "" and value("#q5") == "" and value("#pw") == ""
    assert page.eval_on_selector("#c1", "el => el.checked") is False   # consent is yours

    # Drafted free text is highlighted in yellow.
    assert page.eval_on_selector("#q3", "el => el.classList.contains('sponsorjobs-review')")
    background = page.eval_on_selector("#q3", "el => getComputedStyle(el).backgroundColor")
    assert background == "rgb(255, 245, 157)"

    # Nothing was clicked or sent.
    flags = page.evaluate("[window.__submitted, window.__submitClicked, window.__applyClicked,"
                          " window.__attachClicked]")
    assert flags == [None, None, None, None]
    assert page.url.endswith("apply_form.html")

    assert len(report["review"]) == 1
    assert any("salary" in n for n in report["needs_you"])
    assert any("privacy policy" in n for n in report["needs_you"])


@browser
@pytest.mark.browser
def test_safe_check_refuses_submit_controls(page):
    with pytest.raises(ForbiddenClick):
        safe_check(page.locator("#submit"))
    page.set_content('<input type="radio" id="r" value="I confirm"><input type="radio" id="ok" value="y">')
    with pytest.raises(ForbiddenClick):
        safe_check(page.locator("#r"))
    safe_check(page.locator("#ok"))
    assert page.eval_on_selector("#ok", "el => el.checked") is True


@browser
@pytest.mark.browser
def test_form_submission_is_blocked_while_filling(page, book):
    from sponsorjobs.prefill import _guard_submission

    page.set_content('<form method="post" action="https://example.invalid/apply" id="f">'
                     '<input name="x"></form>')
    page.route("**/*", _guard_submission)
    with pytest.raises(Exception):
        with page.expect_navigation(timeout=3000):
            page.evaluate("document.getElementById('f').submit()")
    page.unroute("**/*", _guard_submission)
    assert "example.invalid" not in page.url
