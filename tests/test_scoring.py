"""The 7 point genuine test and its edge cases."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sponsorjobs.scoring import (
    APPLY,
    APPLY_WITH_REFERRAL,
    CHECKS,
    SKIP,
    ScoreInput,
    decide,
    find_fee_demand,
    find_named_contact,
    score,
)
from sponsorjobs.sources.base import Salary
from sponsorjobs.sponsors import SponsorDirectory, ind_nl, uk_register
from sponsorjobs.sponsors.matcher import RegisterIndex

from .conftest import fixture_text

NOW = datetime(2026, 11, 17, 2, 30, tzinfo=UTC)
PLAIN = "We build data pipelines in Python and Spark."


@pytest.fixture(scope="module")
def directory():
    ind = ind_nl.parse(fixture_text("ind_register_sample.html"))
    uk = uk_register.parse(fixture_text("uk_register_sample.csv"))
    return SponsorDirectory({
        "ind_nl": RegisterIndex("ind_nl", [e.name for e in ind], [e.detail for e in ind]),
        "uk": RegisterIndex("uk", [e.name for e in uk], [e.detail for e in uk]),
    })


def make(**overrides) -> ScoreInput:
    base = dict(
        region="NL", company_name="Adyen", title="Senior Data Engineer", description=PLAIN,
        source_types={"ats"}, posted_at=NOW - timedelta(days=3),
    )
    base.update(overrides)
    return ScoreInput(**base)


def points(result) -> dict[str, int]:
    return {c.name: c.points for c in result.checks}


# -------------------------------------------------------------- decision ---

@pytest.mark.parametrize("total, expected", [
    (7, APPLY), (6, APPLY_WITH_REFERRAL), (5, APPLY_WITH_REFERRAL), (4, SKIP), (0, SKIP),
])
def test_decision_thresholds(total, expected):
    assert decide(total) == expected


def test_every_check_is_reported_once_in_order(settings, directory):
    result = score(make(), settings, directory, NOW)
    assert tuple(c.name for c in result.checks) == CHECKS
    assert all(c.detail for c in result.checks)
    assert result.score == sum(c.points for c in result.checks)
    assert {r["name"] for r in result.reasons()} == set(CHECKS)


def test_a_perfect_lead_scores_seven_and_says_apply(settings, directory):
    result = score(make(
        description=PLAIN + " Salary: €5,500 - €7,000 gross per month. "
                    "Questions? Contact our recruiter Sanne de Vries.",
        footprint_confirmed=True,
    ), settings, directory, NOW)
    assert result.score == 7 and result.decision == APPLY
    assert result.pending == []


def test_typical_nl_seed_lead_is_four_until_footprint_is_confirmed(settings, directory):
    # Registered sponsor, own ATS, fresh, no fee; no salary, no named contact.
    result = score(make(), settings, directory, NOW)
    assert points(result) == {
        "sponsor_registered": 1, "on_careers_page": 1, "fresh": 1, "salary_ok": 0,
        "named_contact": 0, "company_footprint": 0, "no_fee": 1,
    }
    assert result.score == 4 and result.decision == SKIP
    assert result.pending == ["company_footprint"]
    confirmed = score(make(footprint_confirmed=True), settings, directory, NOW)
    assert confirmed.score == 5 and confirmed.decision == APPLY_WITH_REFERRAL


# -------------------------------------------------- 1 sponsor_registered ---

def test_nl_sponsor_found_on_the_ind_register(settings, directory):
    check = score(make(company_name="Booking.com"), settings, directory, NOW).check(
        "sponsor_registered")
    assert check.points == 1 and check.mode == "auto"
    assert "Booking.com B.V." in check.detail and "KvK" in check.detail


def test_nl_sponsor_found_through_an_alias(settings, directory):
    without = score(make(company_name="Miro"), settings, directory, NOW)
    # Miro EMEA UK Ltd. is on the UK register, which the spec lets count for NL.
    assert without.check("sponsor_registered").points == 1
    assert "NOT found on the IND register" in without.check("sponsor_registered").detail
    with_alias = score(make(company_name="Miro", company_aliases=["RealtimeBoard"]),
                       settings, directory, NOW)
    assert "IND recognised sponsor 'RealtimeBoard'" in with_alias.check(
        "sponsor_registered").detail


def test_nl_uk_only_match_can_be_switched_off(settings, directory):
    strict = settings.model_copy(update={"uk_register_counts_for_nl": False})
    check = score(make(company_name="Miro"), strict, directory, NOW).check("sponsor_registered")
    assert check.points == 0 and "not found on the IND register" in check.detail


def test_nl_unknown_company_gets_no_sponsor_point(settings, directory):
    check = score(make(company_name="Totally Unknown Startup"), settings, directory,
                  NOW).check("sponsor_registered")
    assert check.points == 0 and not check.pending


def test_nl_lookalike_is_not_a_sponsor(settings, directory):
    # "Booking Experts B.V." is on the register; a company called "Booking Heroes" is not.
    check = score(make(company_name="Booking Heroes"), settings, directory, NOW).check(
        "sponsor_registered")
    assert check.points == 0


@pytest.mark.parametrize("region, country", [("DE", "Germany"), ("AE", "the UAE")])
def test_de_and_ae_are_manual_with_hints(settings, directory, region, country):
    check = score(make(region=region, company_name="Databricks",
                       sponsor_signals=["blue card", "relocation"]),
                  settings, directory, NOW).check("sponsor_registered")
    assert check.points == 0 and check.mode == "manual" and check.pending
    assert country in check.detail
    assert "Databricks UK Limited" in check.detail          # UK register as a hint only
    assert "blue card, relocation" in check.detail


def test_manual_confirmation_overrides_in_both_directions(settings, directory):
    yes = score(make(region="DE", sponsor_confirmed=True), settings, directory, NOW)
    assert yes.check("sponsor_registered").points == 1
    assert not yes.check("sponsor_registered").pending
    no = score(make(region="NL", company_name="Adyen", sponsor_confirmed=False),
               settings, directory, NOW)
    assert no.check("sponsor_registered").points == 0


def test_missing_register_is_reported_not_guessed(settings):
    empty = SponsorDirectory({"ind_nl": RegisterIndex("ind_nl", []),
                              "uk": RegisterIndex("uk", [])})
    check = score(make(), settings, empty, NOW).check("sponsor_registered")
    assert check.points == 0 and "sponsorjobs init" in check.detail
    assert score(make(), settings, None, NOW).check("sponsor_registered").points == 0


# ------------------------------------------------------ 2 on_careers_page ---

@pytest.mark.parametrize("sources, expected", [
    ({"ats"}, 1), ({"careers"}, 1), ({"aggregator", "ats"}, 1), ({"aggregator"}, 0), (set(), 0),
])
def test_careers_page_point(settings, directory, sources, expected):
    result = score(make(source_types=sources), settings, directory, NOW)
    assert result.check("on_careers_page").points == expected


# ------------------------------------------------------------------ 3 fresh ---

@pytest.mark.parametrize("age_days, expected", [(0, 1), (1, 1), (30, 1), (31, 0), (400, 0)])
def test_freshness_boundary(settings, directory, age_days, expected):
    result = score(make(posted_at=NOW - timedelta(days=age_days)), settings, directory, NOW)
    assert result.check("fresh").points == expected


def test_unknown_posting_date_is_not_fresh(settings, directory):
    check = score(make(posted_at=None), settings, directory, NOW).check("fresh")
    assert check.points == 0 and "unknown" in check.detail


def test_recent_repost_is_not_fresh(settings, directory):
    check = score(make(posted_at=NOW - timedelta(days=2),
                       reposted_from=NOW - timedelta(days=40)),
                  settings, directory, NOW).check("fresh")
    assert check.points == 0 and "repost" in check.detail


# -------------------------------------------------------------- 4 salary_ok ---

def test_salary_from_structured_field_beats_text(settings, directory):
    result = score(make(salary=Salary(5000, 6500, "EUR", "month"),
                        description=PLAIN + " Salary: €2,000 per month."),
                   settings, directory, NOW)
    assert result.check("salary_ok").points == 1


def test_salary_is_read_from_the_description(settings, directory):
    ok = score(make(description=PLAIN + " Salary: €5,000 - €6,500 gross per month."),
               settings, directory, NOW)
    assert ok.check("salary_ok").points == 1
    low = score(make(description=PLAIN + " Salary: €3,000 - €3,800 gross per month."),
                settings, directory, NOW)
    assert low.check("salary_ok").points == 0


def test_absent_salary_costs_the_point_only_in_nl(settings, directory):
    assert score(make(region="NL"), settings, directory, NOW).check("salary_ok").points == 0
    assert score(make(region="DE"), settings, directory, NOW).check("salary_ok").points == 1
    assert score(make(region="AE"), settings, directory, NOW).check("salary_ok").points == 1


# ---------------------------------------------------------- 5 named_contact ---

@pytest.mark.parametrize("text", [
    "For questions please contact Sanne de Vries.",
    "Questions about this role? Reach out to Pieter van den Berg.",
    "Recruiter: Maria Schmidt",
    "Your recruiter is Ahmed Khan, he will guide you through the process.",
    "Hiring Manager: Lotte Jansen",
    "Send your application to sanne.devries@adyen.com.",
    "Any questions? Mail j.jansen@bol.com",
    "Maria Schmidt, Senior Recruiter, is happy to answer your questions.",
    "Ansprechpartnerin: Julia Meier",
    "Get in touch with our Talent Acquisition Partner, Tom Bakker.",
])
def test_named_contact_is_found(text):
    assert find_named_contact(text, ["Adyen"]) is not None, text


@pytest.mark.parametrize("text", [
    "Contact our Talent Acquisition team for more information.",
    "Reach out to Human Resources.",
    "Email careers@adyen.com or jobs@company.com with questions.",
    "Please contact us at recruitment@bol.com.",
    "If you need accommodations, contact accessibility@databricks.com.",
    "Our recruiter will contact you within two weeks.",
    "Contact Adyen Amsterdam for details.",
    "privacy.office@company.com handles data requests.",
    "The hiring manager will review your application.",
    "We build data pipelines in Python and Spark.",
])
def test_generic_contact_is_not_a_named_contact(text):
    assert find_named_contact(text, ["Adyen"]) is None, text


def test_named_contact_point(settings, directory):
    result = score(make(description=PLAIN + " Recruiter: Maria Schmidt"), settings,
                   directory, NOW)
    assert result.check("named_contact").points == 1
    assert "Maria Schmidt" in result.check("named_contact").detail


# -------------------------------------------------------------------- 7 no_fee ---

@pytest.mark.parametrize("text", [
    "A refundable visa processing fee of USD 200 is required before the interview.",
    "Candidates must pay a registration fee to be considered.",
    "Security deposit of AED 1,500 payable on selection.",
    "Pay to apply: your profile is reviewed once payment is received.",
    "A processing charge applies to all applications.",
    "Training fee is required and will be deducted from your first salary.",
])
def test_fee_demand_is_detected(text):
    assert find_fee_demand(text) is not None, text


@pytest.mark.parametrize("text", [
    "We do not accept unsolicited resumes and will not pay agency fees.",
    "Adyen will never ask you to pay a fee during the recruitment process.",
    "Beware of fraudulent offers that ask for a processing fee.",
    "We reimburse tuition fees and your relocation costs.",
    "Your salary is paid by direct deposit.",
    "Applying is free of charge; there is no application fee.",
    "You will design fee calculation logic for our payments platform.",
    "We serve coffee and lunch every day.",
    "We build data pipelines in Python and Spark.",
])
def test_harmless_fee_wording_is_ignored(text):
    assert find_fee_demand(text) is None, text


def test_fee_costs_the_point_and_quotes_the_sentence(settings, directory):
    result = score(make(description=PLAIN + " Candidates must pay a registration fee."),
                   settings, directory, NOW)
    check = result.check("no_fee")
    assert check.points == 0 and "registration fee" in check.detail
    assert score(make(), settings, directory, NOW).check("no_fee").points == 1


# --------------------------------------------------------- 6 footprint ---

def test_footprint_is_manual_and_defaults_to_zero(settings, directory):
    check = score(make(), settings, directory, NOW).check("company_footprint")
    assert check.points == 0 and check.mode == "manual" and check.pending
    confirmed = score(make(footprint_confirmed=True), settings, directory, NOW)
    assert confirmed.check("company_footprint").points == 1
    assert not confirmed.check("company_footprint").pending


def test_aggregator_only_scam_like_posting_is_skipped(settings, directory):
    result = score(make(
        company_name="Global Visa Jobs", region="AE", source_types={"aggregator"},
        posted_at=None,
        description="Data Engineer wanted. A visa processing fee of USD 300 is required.",
    ), settings, directory, NOW)
    assert result.score == 1          # only the AE "no floor" salary point
    assert result.decision == SKIP
