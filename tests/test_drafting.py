"""Drafting with a mocked Anthropic client: schema validation, checks, files, LaTeX."""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest

from sponsorjobs import drafting
from sponsorjobs.config import ROOT
from sponsorjobs.db import Company, Job, Lead, init_db, session_scope
from sponsorjobs.drafting import (
    FIELDS,
    SCHEMA,
    Draft,
    DraftError,
    check_draft,
    clean_style,
    draft_lead,
    fill_template,
    latex_escape,
    parse_response,
    tex_to_text,
)

GROUND = """Alpit Mali. Senior Data Engineer with 5+ years of production experience.
Built PySpark pipelines on Azure Databricks processing 50M+ retail records for NielsenIQ.
Architected the NueGO backend: 100K+ monthly active users. Available within 30 days."""

JOB_TEXT = """Adyen is building a new real-time risk platform for merchant payouts.
You will design streaming pipelines on Kafka and Spark that score 10,000 transactions
per second, and help migrate our batch fraud features to the new feature store."""

GOOD = {
    "company": "Adyen",
    "role": "Senior Data Engineer",
    "city": "Amsterdam",
    "hook": "your team is moving batch fraud features onto a real-time feature store, and I "
            "have built PySpark pipelines on Databricks at a scale of 50M+ records",
    "referral_note": "Hello, I am applying for the Senior Data Engineer role at Adyen. I build "
                     "PySpark pipelines on Databricks for NielsenIQ. Would you be open to "
                     "referring me? Thank you.",
    "followup_note": "Dear Hiring Team, I applied for the Senior Data Engineer position seven "
                     "days ago and wanted to follow up. My work on PySpark pipelines processing "
                     "50M+ records fits your feature store migration. I am available within 30 "
                     "days of visa approval. Kind regards, Alpit Mali",
}


def response(payload, stop_reason="end_turn"):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(stop_reason=stop_reason, stop_details=None,
                           content=[SimpleNamespace(type="thinking", thinking=""),
                                    SimpleNamespace(type="text", text=text)])


class FakeClient:
    """Stands in for anthropic.Anthropic: returns queued responses, records requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


@pytest.fixture
def lead_env(settings, tmp_path, monkeypatch):
    context = tmp_path / "context.md"
    context.write_text(GROUND)
    settings.drafting.context_files = [str(context)]
    settings.drafting.cv_sources = {}
    example = str(ROOT / "templates" / "cover_example.tex")
    settings.drafting.cover_templates = {"NL": example, "DE": example, "AE": example}
    monkeypatch.setattr(drafting, "compile_pdf", lambda tex, s: (None, "compile skipped in tests"))
    init_db(settings)
    with session_scope(settings) as s:
        company = Company(name="Adyen", norm_name="adyen", is_seed=True)
        s.add(company)
        s.flush()
        job = Job(company_id=company.id, company_name="Adyen", title="Senior Data Engineer",
                  norm_title="senior data engineer", region="NL", location="Amsterdam",
                  source="greenhouse", url="https://jobs.example/adyen/1",
                  description=JOB_TEXT, dedupe_key="adyen|senior data engineer|NL")
        s.add(job)
        s.flush()
        lead = Lead(dedupe_key=job.dedupe_key, job_id=job.id, score=5)
        s.add(lead)
        s.flush()
        lead_id = lead.id
    return SimpleNamespace(settings=settings, lead_id=lead_id)


# -------------------------------------------------------------- the schema ---

def test_schema_is_exactly_the_six_fields():
    assert tuple(SCHEMA["required"]) == FIELDS
    assert set(SCHEMA["properties"]) == set(FIELDS)
    assert SCHEMA["additionalProperties"] is False
    assert FIELDS == ("company", "role", "city", "hook", "referral_note", "followup_note")


def test_parse_response_accepts_a_valid_draft():
    draft = parse_response(response(GOOD))
    assert draft.company == "Adyen" and draft.hook.startswith("your team")


@pytest.mark.parametrize("payload, message", [
    ({k: v for k, v in GOOD.items() if k != "hook"}, "exactly these keys"),
    ({**GOOD, "salary": "100k"}, "exactly these keys"),
    ("not json at all", "not JSON"),
    ('["a", "list"]', "exactly these keys"),
    ({**GOOD, "city": ""}, "failed validation"),
    ({**GOOD, "referral_note": "x" * 400}, "failed validation"),
])
def test_parse_response_rejects_bad_shapes(payload, message):
    with pytest.raises(DraftError, match=message):
        parse_response(response(payload))


def test_refusal_and_truncation_are_reported():
    with pytest.raises(DraftError, match="declined"):
        parse_response(response(GOOD, stop_reason="refusal"))
    with pytest.raises(DraftError, match="max_tokens"):
        parse_response(response(GOOD, stop_reason="max_tokens"))
    with pytest.raises(DraftError, match="no text block"):
        parse_response(SimpleNamespace(stop_reason="end_turn", content=[]))


# ---------------------------------------------------------------- the checks ---

def test_a_good_draft_has_no_problems():
    assert check_draft(Draft(**GOOD), GROUND, JOB_TEXT) == []


def test_invented_number_is_caught():
    bad = Draft(**{**GOOD, "followup_note": GOOD["followup_note"].replace("50M+", "80M+")})
    problems = check_draft(bad, GROUND, JOB_TEXT)
    assert any("numbers that are not" in p and "80M" not in p and "80" in p for p in problems)


def test_numbers_from_the_job_text_are_allowed():
    ok = Draft(**{**GOOD, "hook": "you score 10,000 transactions per second on Kafka and Spark, "
                                  "close to the PySpark work I do on Databricks today"})
    assert check_draft(ok, GROUND, JOB_TEXT) == []


@pytest.mark.parametrize("field, value, expect", [
    ("hook", GOOD["hook"].replace(", and I", " — and I"), "dash"),
    ("referral_note", GOOD["referral_note"].replace("I am applying", "I'm applying"), "contractions"),
    ("followup_note", GOOD["followup_note"].replace("I am available", "I’m available"), "contractions"),
    ("hook", "Your team is moving batch fraud features onto a real-time feature store today",
     "lowercase"),
    ("hook", "because your fraud features are moving to a feature store this year",
     "repeat the word"),
    ("hook", "it sounds like a great opportunity for me to grow as an engineer at a scale-up",
     "concrete"),
])
def test_style_and_hook_problems(field, value, expect):
    problems = check_draft(Draft(**{**GOOD, field: value}), GROUND, JOB_TEXT)
    assert any(expect in p for p in problems), problems


def test_clean_style_fixes_dashes_and_contractions():
    messy = Draft(**{**GOOD,
                     "hook": GOOD["hook"].replace(", and I", " — and I"),
                     "referral_note": GOOD["referral_note"].replace("I am applying", "I'm applying")})
    cleaned = clean_style(messy)
    assert "—" not in cleaned.hook and ", and I" in cleaned.hook
    assert cleaned.referral_note.startswith("Hello, I am applying")
    assert check_draft(cleaned, GROUND, JOB_TEXT) == []


# ------------------------------------------------------------------- latex ---

def test_latex_escape():
    assert latex_escape("Test Automation & Data Engineer") == r"Test Automation \& Data Engineer"
    assert latex_escape("100% of R&D_team #1 {x} ~ ^ \\") == (
        r"100\% of R\&D\_team \#1 \{x\} \textasciitilde{} \textasciicircum{} \textbackslash{}")
    assert latex_escape("bol’s") == "bol's"


def test_fill_template_replaces_only_the_four_macros():
    template = (ROOT / "templates" / "cover_example.tex").read_text()
    filled = fill_template(template, Draft(**{**GOOD, "role": "Test & Data Engineer"}))
    assert r"\newcommand{\Company}{Adyen}" in filled
    assert r"\newcommand{\Role}{Test \& Data Engineer}" in filled
    assert r"\newcommand{\City}{Amsterdam}" in filled
    assert r"\newcommand{\Hook}{your team is moving" in filled
    assert filled.count("\n") == template.count("\n")
    with pytest.raises(DraftError, match="Hook"):
        fill_template(template.replace(r"\newcommand{\Hook}", r"\newcommand{\Other}"), Draft(**GOOD))


def test_tex_to_text_keeps_the_facts():
    tex = (r"\documentclass{article}\begin{document}\section{Experience}"
           r"\job{Senior Consultant}{Persistent Systems}{Mumbai}{2025 to Present}"
           r"\begin{itemize}\item \textbf{Scale:} 50M+ records, cut cost by 40\%."
           r"\item \href{https://x.example}{x.example} \& more\end{itemize}\end{document}")
    text = tex_to_text(tex)
    assert "## Experience" in text
    assert "Senior Consultant, Persistent Systems, Mumbai, 2025 to Present" in text
    assert "Scale: 50M+ records, cut cost by 40%." in text and "x.example & more" in text
    assert "\\" not in text


@pytest.mark.skipif(not (shutil.which("tectonic") or shutil.which("pdflatex")),
                    reason="no LaTeX engine installed")
def test_compile_example_template(settings, tmp_path):
    tex = tmp_path / "cover_letter.tex"
    tex.write_text(fill_template((ROOT / "templates" / "cover_example.tex").read_text(),
                                 Draft(**{**GOOD, "role": "Test & Data Engineer"})))
    pdf, note = drafting.compile_pdf(tex, settings)
    assert pdf is not None and pdf.stat().st_size > 1000, note


# --------------------------------------------------------------- end to end ---

def test_draft_lead_writes_files_and_updates_the_lead(lead_env):
    client = FakeClient(response(GOOD))
    result = draft_lead(lead_env.lead_id, lead_env.settings, client=client)

    folder = lead_env.settings.leads_dir / str(lead_env.lead_id)
    assert result.folder == folder
    assert (folder / "referral_note.txt").read_text().startswith("Hello, I am applying")
    assert "Alpit Mali" in (folder / "followup_note.txt").read_text()
    tex = (folder / "cover_letter.tex").read_text()
    assert r"\newcommand{\Company}{Adyen}" in tex
    record = json.loads((folder / "draft.json").read_text())
    assert {k: record[k] for k in FIELDS} == GOOD
    assert record["notes"] == [] and record["job_url"] == "https://jobs.example/adyen/1"

    with session_scope(lead_env.settings) as s:
        lead = s.get(Lead, lead_env.lead_id)
    assert lead.status == "drafted" and lead.draft_dir == str(folder)
    assert json.loads(lead.draft_json)["hook"] == GOOD["hook"]


def test_request_shape(lead_env):
    client = FakeClient(response(GOOD))
    draft_lead(lead_env.lead_id, lead_env.settings, client=client)
    [call] = client.calls
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"]["effort"] == "high"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}
    assert call["betas"] == ["server-side-fallback-2026-07-01"] and call["fallbacks"] == "default"
    assert "thinking" not in call and "temperature" not in call
    system = call["system"][0]
    assert system["cache_control"] == {"type": "ephemeral"}
    assert "Never invent" in system["text"] and "50M+ retail records" in system["text"]
    prompt = call["messages"][0]["content"]
    assert "real-time risk platform" in prompt and "<hook>" in prompt


def test_a_bad_first_draft_is_sent_back_once(lead_env):
    first = {**GOOD, "hook": GOOD["hook"].replace(", and I", " — and I")}
    client = FakeClient(response(first), response(GOOD))
    result = draft_lead(lead_env.lead_id, lead_env.settings, client=client)
    assert len(client.calls) == 2
    retry_prompt = client.calls[1]["messages"][0]["content"]
    assert "Fix these problems" in retry_prompt and "dash" in retry_prompt
    assert result.draft.hook == GOOD["hook"]
    assert result.notes and result.notes[0].startswith("first draft was sent back once")


def test_style_slips_that_survive_the_retry_are_fixed(lead_env):
    slip = {**GOOD, "referral_note": GOOD["referral_note"].replace("I am applying", "I'm applying")}
    client = FakeClient(response(slip), response(slip))
    result = draft_lead(lead_env.lead_id, lead_env.settings, client=client)
    assert result.draft.referral_note.startswith("Hello, I am applying")
    assert any("mechanically" in n for n in result.notes)


def test_an_invented_number_is_refused_and_nothing_is_written(lead_env):
    invented = {**GOOD, "followup_note": GOOD["followup_note"].replace("50M+", "900M+")}
    client = FakeClient(response(invented), response(invented))
    with pytest.raises(DraftError, match="refused"):
        draft_lead(lead_env.lead_id, lead_env.settings, client=client)
    assert not (lead_env.settings.leads_dir / str(lead_env.lead_id)).exists()
    with session_scope(lead_env.settings) as s:
        assert s.get(Lead, lead_env.lead_id).status == "new"


def test_missing_lead_and_missing_ground_truth(lead_env):
    with pytest.raises(DraftError, match="no lead"):
        draft_lead(9999, lead_env.settings, client=FakeClient())
    lead_env.settings.drafting.context_files = ["does/not/exist.md"]
    with pytest.raises(DraftError, match="no ground truth"):
        draft_lead(lead_env.lead_id, lead_env.settings, client=FakeClient())
