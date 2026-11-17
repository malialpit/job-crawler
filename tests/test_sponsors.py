"""Sponsor registers: name matching, parsers, weekly cache.

The register fixtures are small cuts of the live IND and gov.uk downloads, so every
legal name below is one that really appears on a register.
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlmodel import select

from sponsorjobs.db import SponsorRecord, init_db, session_scope, utcnow
from sponsorjobs.sponsors import (
    RegisterFormatError,
    SponsorDirectory,
    ind_nl,
    refresh_register,
    refresh_registers,
    register_status,
    uk_register,
)
from sponsorjobs.sponsors.matcher import (
    NO_MATCH,
    RegisterIndex,
    match_company,
    normalise_name,
    score_names,
)

from .conftest import fixture_json, fixture_text, make_client

THRESHOLD = 90


# ------------------------------------------------------------ normalise ---

@pytest.mark.parametrize("raw, expected", [
    ("Booking.com B.V.", "booking"),
    ("Booking.com", "booking"),
    ("BOOKING.COM LIMITED", "booking"),
    ("Adyen N.V.", "adyen"),
    ("Coöperatieve Rabobank U.A.", "rabobank"),
    ("bol.com B.V.", "bol"),
    ("DEPT®", "dept"),
    ("ABN AMRO Bank N.V.", "abn amro bank"),
    ("Schuberg Philis B.V.", "schuberg philis"),
    ("Flow Traders B.V.", "flow traders"),
    ("Ernst & Young LLP", "ernst and young"),
    ("  Asian African Foods Ltd ", "asian african foods"),
    ("Müller GmbH & Co. KG", "muller and"),
])
def test_normalise_name(raw, expected):
    assert normalise_name(raw) == expected


def test_normalise_keeps_a_name_made_of_legal_words():
    assert normalise_name("Company Ltd") == "company ltd"
    assert normalise_name("") == ""


# --------------------------------------------------------- score tiers ---

@pytest.mark.parametrize("brand, legal", [
    ("Booking.com", "Booking.com B.V."),
    ("Booking.com B.V.", "Booking.com"),
    ("Adyen", "Adyen N.V."),
    ("bol", "Bol.com B.V."),
    ("Databricks", "Databricks"),
    ("Rabobank", "Coöperatieve Rabobank U.A."),
    ("Schuberg Philis", "Schuberg Philis B.V."),
    ("IMC", "IMC B.V."),
])
def test_legal_form_variants_are_exact(brand, legal):
    assert score_names(brand, legal) == 100


def test_spacing_only_difference():
    assert score_names("FlowTraders", "Flow Traders B.V.") == 99


@pytest.mark.parametrize("brand, legal", [
    ("ING", "ING Groep N.V."),
    ("ASML", "ASML Holding N.V."),
    ("Dept", "Dept Holding B.V."),
    ("Xebia", "Xebia Nederland B.V."),
    ("Optiver", "Optiver Holding B.V."),
    ("Databricks", "Databricks UK Limited"),
    ("Miro", "Miro EMEA UK Ltd."),
    ("Rabobank", "Rabobank London"),
    ("Adyen", "ADYEN N.V. LONDON BRANCH"),
])
def test_corporate_and_geographic_wording_is_the_same_company(brand, legal):
    assert score_names(brand, legal) == 97


@pytest.mark.parametrize("brand, legal", [
    ("Picnic", "Picnic Technologies B.V."),
    ("ABN AMRO", "ABN AMRO Bank N.V."),
    ("Flow Traders", "Flow Traders UK Services Ltd"),
])
def test_distinctive_brand_plus_descriptor_passes(brand, legal):
    assert score_names(brand, legal) == 94


@pytest.mark.parametrize("brand, other", [
    ("IMC", "IMC Systems Ltd"),            # unrelated UK company
    ("IMC", "IMC London Limited"),
    ("ING", "ING MEDIA LIMITED"),
    ("ING", "ING Services Limited"),
    ("Miro", "Miro Technologies Limited"),
    ("bol", "Bol Accountants B.V."),
    ("Picnic", "Picnic Media"),
    ("Booking.com", "Booking Experts B.V."),
    ("Elastic", "Elastic Path Software"),
    ("Adyen", "Ayden Ltd"),                # typo-distance is not identity
    ("Mollie", "Molly Maid Ltd"),
    ("Miro", "RealtimeBoard"),             # true match, but only an alias can know that
])
def test_lookalikes_stay_below_the_threshold(brand, other):
    assert score_names(brand, other) < THRESHOLD


def test_score_is_symmetric_and_handles_empty():
    assert score_names("Adyen N.V.", "Adyen") == score_names("Adyen", "Adyen N.V.")
    assert score_names("", "Adyen") == 0
    assert score_names("B.V.", "") == 0


# ------------------------------------------------------- register index ---

@pytest.fixture
def ind_index():
    entries = ind_nl.parse(fixture_text("ind_register_sample.html"))
    return RegisterIndex("ind_nl", [e.name for e in entries], [e.detail for e in entries])


@pytest.fixture
def uk_index():
    entries = uk_register.parse(fixture_text("uk_register_sample.csv"))
    return RegisterIndex("uk", [e.name for e in entries], [e.detail for e in entries])


def test_match_returns_score_and_legal_name(ind_index):
    m = ind_index.best("Booking.com")
    assert (m.score, m.matched_name, m.register) == (100, "Booking.com B.V.", "ind_nl")
    assert m.detail.startswith("KvK ")
    assert m.found


def test_match_picks_the_right_entity_among_neighbours(ind_index):
    assert ind_index.best("bol").matched_name == "Bol.com B.V."
    assert ind_index.best("ING").matched_name == "ING Groep N.V."
    assert ind_index.best("IMC").matched_name == "IMC B.V."
    picnic = ind_index.best("Picnic")
    assert picnic.score >= THRESHOLD and picnic.matched_name.startswith("Picnic ")


def test_alias_finds_a_legal_name_that_shares_no_words(ind_index):
    assert ind_index.best("Miro").score < THRESHOLD
    m = match_company(["Miro", "RealtimeBoard"], ind_index)
    assert (m.score, m.matched_name) == (100, "RealtimeBoard")
    m = match_company(["Elastic", "Elasticsearch"], ind_index)
    assert (m.score, m.matched_name) == (100, "elasticsearch B.V.")


def test_unknown_company_does_not_match(ind_index):
    m = ind_index.best("Totally Unknown Startup")
    assert m.score < THRESHOLD
    assert match_company([], ind_index) is NO_MATCH
    assert RegisterIndex("ind_nl", []).best("Adyen") is NO_MATCH


def test_uk_register_rejects_short_brand_collisions(uk_index):
    assert uk_index.best("IMC").score < THRESHOLD
    assert uk_index.best("ING").score < THRESHOLD
    assert uk_index.best("Picnic").score < THRESHOLD
    assert uk_index.best("Miro").matched_name == "Miro EMEA UK Ltd."
    assert uk_index.best("Booking.com").score == 100


# -------------------------------------------------------------- parsers ---

def test_ind_parser_reads_names_and_kvk():
    entries = ind_nl.parse(fixture_text("ind_register_sample.html"))
    by_name = {e.name: e for e in entries}
    assert len(entries) == 33
    assert by_name["Adyen N.V."].detail == "KvK 34259528"
    assert "Coöperatieve Rabobank U.A." in by_name
    assert all(e.name and e.name != "Organisation" for e in entries)


def test_ind_parser_rejects_a_page_without_the_table():
    with pytest.raises(RegisterFormatError):
        ind_nl.parse("<html><body><p>We are redesigning this page.</p></body></html>")


def test_uk_parser_merges_routes_per_organisation():
    entries = uk_register.parse(fixture_text("uk_register_sample.csv"))
    by_name = {e.name: e for e in entries}
    assert len(entries) == len(by_name)                    # one entry per organisation
    adyen = by_name["ADYEN N.V. LONDON BRANCH"]
    assert adyen.city == "London"
    assert "Skilled Worker" in adyen.detail
    assert "Global Business Mobility" in adyen.detail
    assert "A rating" in adyen.detail
    assert "Asian African Foods Ltd" in by_name            # padding is stripped


def test_uk_parser_rejects_a_csv_without_an_organisation_column():
    with pytest.raises(RegisterFormatError):
        uk_register.parse("Name of thing,Town\nx,y\n")


def test_govuk_csv_link_is_found():
    url = uk_register.find_csv_url(fixture_json("govuk_content_sample.json"))
    assert url.endswith("2026-11-12.csv")
    with pytest.raises(RegisterFormatError):
        uk_register.find_csv_url({"details": {"attachments": []}})


# ---------------------------------------------------------- weekly cache ---

def _register_site(calls: list[str], ind_html: str | None = None):
    ind_html = ind_html if ind_html is not None else fixture_text("ind_register_sample.html")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "ind.nl":
            return httpx.Response(200, text=ind_html)
        if request.url.host == "www.gov.uk":
            return httpx.Response(200, json=fixture_json("govuk_content_sample.json"))
        if request.url.host == "assets.publishing.service.gov.uk":
            return httpx.Response(200, text=fixture_text("uk_register_sample.csv"))
        return httpx.Response(404)

    return handler


@pytest.fixture
def small_registers(monkeypatch):
    # The fixtures are tiny cuts, so lower the "is this really a register" floor.
    monkeypatch.setattr(ind_nl, "MIN_ROWS", 10)
    monkeypatch.setattr(uk_register, "MIN_ROWS", 10)


def test_refresh_downloads_then_serves_from_cache(settings, small_registers):
    init_db(settings)
    calls: list[str] = []
    client = make_client(settings, _register_site(calls))
    with session_scope(settings) as session:
        first = refresh_registers(client, session, settings)
    assert [r.status for r in first] == ["downloaded", "downloaded"]
    assert first[0].rows == 33
    assert (settings.registers_dir / "ind_nl.html").exists()
    assert register_status(settings)["uk"]["source_url"].endswith(".csv")

    calls.clear()
    with session_scope(settings) as session:
        second = refresh_registers(client, session, settings)
    assert [r.status for r in second] == ["cached", "cached"]
    assert calls == []                                     # nothing fetched within the week


def test_refresh_after_a_week_downloads_again(settings, small_registers):
    init_db(settings)
    calls: list[str] = []
    client = make_client(settings, _register_site(calls))
    with session_scope(settings) as session:
        refresh_register("ind_nl", client, session, settings)

    import json
    meta_path = settings.registers_dir / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["ind_nl"]["fetched_at"] = (utcnow() - timedelta(days=8)).isoformat()
    meta_path.write_text(json.dumps(meta))

    with session_scope(settings) as session:
        result = refresh_register("ind_nl", client, session, settings)
    assert result.status == "downloaded"


def test_a_broken_download_keeps_the_stored_register(settings, small_registers):
    init_db(settings)
    good = make_client(settings, _register_site([]))
    with session_scope(settings) as session:
        refresh_register("ind_nl", good, session, settings)

    broken = make_client(settings, _register_site([], ind_html="<html><p>maintenance</p></html>"))
    with session_scope(settings) as session:
        result = refresh_register("ind_nl", broken, session, settings, force=True)
    assert result.status == "failed"
    assert "RegisterFormatError" in result.message

    with session_scope(settings) as session:
        kept = session.exec(
            select(SponsorRecord).where(SponsorRecord.register_name == "ind_nl")).all()
        assert len(kept) == 33
        directory = SponsorDirectory.from_db(session)
    assert directory.match(["Adyen"], "ind_nl").score == 100
    assert directory.match(["Adyen"], "uk") is NO_MATCH    # UK register was never loaded
