"""Relevance filters and salary parsing."""

from __future__ import annotations

import pytest

from sponsorjobs.filters import (
    Classifier,
    RegionDetector,
    detect_language,
    match_title,
    norm_title,
)
from sponsorjobs.salary import check_floor, extract_salary
from sponsorjobs.sources.base import Salary

PY = "We build data pipelines in Python and Spark on Databricks."


# ----------------------------------------------------------------- titles ---

@pytest.mark.parametrize("raw, expected", [
    ("Sr. Back-End Developer (m/f/d) - Python", "senior backend engineer python"),
    ("Senior Data Engineer", "senior data engineer"),
    ("ML Engineer (all genders)", "machine learning engineer"),
    ("GenAI Engineer", "ai engineer"),
    ("Generative AI Engineer", "ai engineer"),
    ("Solution Engineer – EMEA", "solutions engineer emea"),
    ("Forward-Deployed Engineer", "forward deployed engineer"),
    ("Data Engineer (m/w/d)", "data engineer"),
    ("Senior Software Engineer - Backend", "senior software engineer backend"),
])
def test_norm_title(raw, expected):
    assert norm_title(raw) == expected


@pytest.mark.parametrize("title, description, expected", [
    ("Senior Data Engineer", "", "senior data engineer"),
    ("Data Engineer II, Platform", "", "data engineer"),
    ("Staff Analytics Engineer", "", "analytics engineer"),
    ("Applied AI Engineer", "", "AI engineer"),
    ("LLM Engineer", "", "LLM engineer"),
    ("Sr. ML Engineer", "", "machine learning engineer"),
    ("Senior Solutions Engineer", "", "solutions engineer"),
    ("Sr. Forward Deployed Engineer - FDE (Fullstack)", "", "forward deployed engineer"),
    ("Senior Software Engineer - Backend", "You write Python services.", "backend engineer python"),
    ("Backend Developer (Python)", "", "backend engineer python"),
])
def test_match_title_accepts_target_roles(settings, title, description, expected):
    assert match_title(title, description, settings.titles) == expected


@pytest.mark.parametrize("title, description", [
    ("Senior Software Engineer - Backend", "You write Go and Java services."),
    ("Engineering Manager, Data", PY),
    ("Manager, Forward Deployed Engineering", PY),
    ("Account Manager", PY),
    ("Specialist Solutions Architect - Data Engineering", PY),
    ("Product Designer", PY),
])
def test_match_title_rejects_other_roles(settings, title, description):
    assert match_title(title, description, settings.titles) is None


# ---------------------------------------------------------------- regions ---

@pytest.mark.parametrize("location, code, expected", [
    ("Amsterdam, Netherlands", None, ["NL"]),
    ("Amsterdam", None, ["NL"]),
    ("Berlin", None, ["DE"]),
    ("München, Deutschland", None, ["DE"]),
    ("Baden-Württemberg, Germany", None, ["DE"]),
    ("Remote - Germany", None, ["DE"]),
    ("United Arab Emirates", None, ["AE"]),
    ("Dubai, UAE", None, ["AE"]),
    ("Abu Dhabi, United Arab Emirates", "AE", ["AE"]),
    ("Den Haag", None, ["NL"]),
    ("Veldhoven, NL", None, ["NL"]),
    ("Berlin, DE", None, ["DE"]),
    ("Somewhere unlisted", "NL", ["NL"]),
    ("Amsterdam, Netherlands; Berlin, Germany; London, United Kingdom", None, ["NL", "DE"]),
    ("Berlin, Germany; Munich, Germany", None, ["DE"]),
    ("Belgrade, Serbia; Munich, Germany; Zürich, Switzerland", None, ["DE"]),
    ("Amsterdam / Dubai", None, ["NL", "AE"]),
])
def test_region_detection(settings, location, code, expected):
    assert RegionDetector(settings).detect(location, code) == expected


@pytest.mark.parametrize("location", [
    "London, United Kingdom", "New York", "Remote, EMEA", "Europe", "Tokyo, Japan",
    "Wilmington, DE", "Amsterdam, NY", "Berlin, Connecticut", "St. John's, NL",
    "Dublin, Ireland", "", "Remote",
])
def test_region_detection_rejects_everything_else(settings, location):
    assert RegionDetector(settings).detect(location) == []


# --------------------------------------------------------------- language ---

def test_detect_language():
    english = ("We are looking for a data engineer who will build and run the pipelines "
               "that our analysts use every day. You will work with the platform team and "
               "you have experience with Python and Spark. This is a role for people that "
               "like to own their work from design to production and are happy to share.")
    dutch = ("Wij zoeken een data engineer die de pipelines bouwt en beheert die onze "
             "analisten elke dag gebruiken. Je werkt samen met het platform team en je "
             "hebt ervaring met Python en Spark. Dit is een rol voor mensen die graag "
             "verantwoordelijkheid nemen voor hun werk, van ontwerp tot productie.")
    german = ("Wir suchen einen Data Engineer, der die Pipelines baut und betreibt, die "
              "unsere Analysten jeden Tag nutzen. Du arbeitest mit dem Plattform-Team und "
              "du hast Erfahrung mit Python und Spark. Das ist eine Rolle für Menschen, "
              "die Verantwortung für ihre Arbeit übernehmen, vom Entwurf bis zum Betrieb.")
    assert detect_language(english) == "en"
    assert detect_language(dutch) == "nl"
    assert detect_language(german) == "de"
    assert detect_language("Python, Spark, Kafka") is None


# ------------------------------------------------------------- classifier ---

@pytest.fixture
def classifier(settings):
    return Classifier(settings)


def test_keeps_a_target_role_in_a_target_region(classifier):
    r = classifier.classify("Senior Data Engineer", "Amsterdam, Netherlands",
                            PY + " We offer visa sponsorship and a relocation package, "
                            "and you may qualify for the 30% ruling.")
    assert r.keep and r.region == "NL" and r.matched_title == "senior data engineer"
    assert r.sponsor_signals == ["relocation", "visa sponsorship", "30% ruling"]


def test_multi_region_posting_takes_the_heaviest_region(classifier):
    r = classifier.classify("Data Engineer", "Berlin, Germany; Amsterdam, Netherlands", PY)
    assert r.keep and r.region == "NL" and r.regions == ["NL", "DE"]


@pytest.mark.parametrize("title, location, description, reason", [
    ("Senior Data Engineer", "London, United Kingdom", PY, "outside NL, DE and AE"),
    ("Account Executive", "Amsterdam", PY, "title is not a target role"),
    ("Data Engineer Intern", "Amsterdam", PY, "excluded: intern (title)"),
    ("Data Engineering Internship - Data Engineer", "Berlin", PY, "excluded: intern (title)"),
    ("Junior Data Engineer", "Amsterdam", PY, "excluded: junior (title)"),
    ("Graduate Data Engineer", "Amsterdam", PY, "excluded: junior (title)"),
    ("Working Student Data Engineer", "Berlin", PY, "excluded: working student (title)"),
    ("Werkstudent Data Engineer (m/w/d)", "Berlin", PY, "excluded: working student (title)"),
    ("Data Engineer", "Amsterdam", "We use Scala and Flink.", "none of the must-have keywords"),
])
def test_drop_reasons(classifier, title, location, description, reason):
    r = classifier.classify(title, location, description)
    assert not r.keep and r.reason == reason


def test_internal_and_international_are_not_interns(classifier):
    assert classifier.classify("Data Engineer, Internal Tools", "Amsterdam", PY).keep
    assert classifier.classify("Data Engineer - International Payments", "Amsterdam", PY).keep
    assert classifier.classify("Early Stage Data Engineer", "Amsterdam", PY).keep


@pytest.mark.parametrize("sentence", [
    "You are fluent in English and Dutch.",
    "Fluency in Dutch is required.",
    "Native Dutch speaker with excellent English.",
    "Excellent command of the Dutch language, both written and spoken.",
    "Je spreekt vloeiend Nederlands en Engels.",
    "Dutch-speaking candidates only.",
])
def test_hard_dutch_requirement_is_excluded(classifier, sentence):
    r = classifier.classify("Data Engineer", "Amsterdam", f"{PY} {sentence}")
    assert not r.keep and r.reason.startswith("excluded: dutch required")


@pytest.mark.parametrize("sentence", [
    "Fluent in English; Dutch is a plus.",
    "Dutch is not required, we work in English.",
    "Knowledge of Dutch is a nice to have.",
    "Fluent in English or Dutch.",
    "No Dutch needed: the whole company works in English.",
    "You will support our Dutch customers and the Dutch market.",
    "We are a Dutch scale-up based in Amsterdam.",
    "We offer free Dutch lessons to help you settle in.",
])
def test_soft_or_incidental_dutch_is_kept(classifier, sentence):
    assert classifier.classify("Data Engineer", "Amsterdam", f"{PY} {sentence}").keep


@pytest.mark.parametrize("sentence", [
    "Fluent German (C1) and English are required.",
    "Verhandlungssichere Deutschkenntnisse in Wort und Schrift.",
    "You need business-level German to work with our clients.",
    "Sehr gute Deutschkenntnisse sind erforderlich.",
])
def test_hard_german_requirement_is_excluded(classifier, sentence):
    r = classifier.classify("Data Engineer", "Berlin", f"{PY} {sentence}")
    assert not r.keep and r.reason.startswith("excluded: german required")


@pytest.mark.parametrize("sentence", [
    "German is a plus but not required.",
    "You will work with our German and French entities.",
    "Basic German (A2) is helpful for daily life.",
    "Our office is in Germany and our working language is English.",
])
def test_soft_or_incidental_german_is_kept(classifier, sentence):
    assert classifier.classify("Data Engineer", "Berlin", f"{PY} {sentence}").keep


def test_posting_written_in_dutch_is_excluded(classifier):
    dutch = ("Wij zoeken een data engineer die de pipelines bouwt en beheert die onze "
             "analisten elke dag gebruiken. Je werkt samen met het platform team en je "
             "hebt ervaring met Python en Spark. Dit is een rol voor mensen die graag "
             "verantwoordelijkheid nemen voor hun werk, van ontwerp tot productie.")
    r = classifier.classify("Data Engineer", "Utrecht", dutch)
    assert not r.keep and "written in Dutch" in r.reason


@pytest.mark.parametrize("sentence", [
    "Unfortunately we are unable to offer visa sponsorship for this role.",
    "We do not provide relocation or sponsorship.",
    "Please note: no visa sponsorship is available.",
    "You must already have the right to work in the Netherlands.",
    "A valid work permit is required.",
    "Candidates must be authorized to work in the EU without sponsorship.",
    "We cannot sponsor work permits for this position.",
])
def test_explicit_no_sponsorship_is_excluded(classifier, sentence):
    r = classifier.classify("Data Engineer", "Amsterdam", f"{PY} {sentence}")
    assert not r.keep and r.reason.startswith("excluded: no sponsorship")


@pytest.mark.parametrize("sentence", [
    "We offer visa sponsorship and relocation support.",
    "Visa sponsorship is available for the right candidate.",
    "We will support your work permit application.",
    "We are a recognised sponsor and can help with the highly skilled migrant visa.",
])
def test_offered_sponsorship_is_kept(classifier, sentence):
    assert classifier.classify("Data Engineer", "Amsterdam", f"{PY} {sentence}").keep


# ----------------------------------------------------------------- salary ---

@pytest.mark.parametrize("text, low, high, currency, period", [
    ("Salary: €4,500 - €6,000 gross per month", 4500, 6000, "EUR", "month"),
    ("The salary range is EUR 70.000 – 90.000 per year.", 70000, 90000, "EUR", "year"),
    ("Compensation: €70k-€90k annually", 70000, 90000, "EUR", "year"),
    ("We pay €70 - 90k base salary.", 70000, 90000, "EUR", "year"),
    ("Gross monthly salary between €5.000 and €7.000", 5000, 7000, "EUR", "month"),
    ("Salary up to AED 35,000 per month", 35000, None, "AED", "month"),
    ("Annual salary: 85,000 EUR", 85000, None, "EUR", "year"),
    ("Bruto maandsalaris: € 4.357,50 per maand", 4357.5, None, "EUR", "month"),
    ("Base pay range $120,000 - $160,000 per year", 120000, 160000, "USD", "year"),
    ("Jahresgehalt: 65.000 € bis 80.000 € brutto", 65000, 80000, "EUR", "year"),
])
def test_extract_salary(text, low, high, currency, period):
    s = extract_salary(text)
    assert s is not None, text
    assert (s.minimum, s.maximum, s.currency, s.period) == (low, high, currency, period)


@pytest.mark.parametrize("text", [
    "We raised €250 million in Series C funding.",
    "Adyen processed €1.2 billion per day last year.",
    "You get a home office budget of €500.",
    "Relocation allowance of €5,000 and a learning budget of €2,000 per year.",
    "Join 4,000 colleagues in 27 offices.",
    "We offer the 30% ruling and 25 holidays.",
    "Founded in 2006, serving 10,000 customers.",
    "Competitive salary and equity.",
    "",
])
def test_extract_salary_ignores_other_money(text):
    assert extract_salary(text) is None, text


def test_extract_salary_finds_pay_after_a_perk():
    text = ("Benefits: a learning budget of €2,000 per year. "
            "Salary: €5,500 - €7,000 gross per month plus 8% holiday allowance.")
    s = extract_salary(text)
    assert (s.minimum, s.maximum, s.period) == (5500, 7000, "month")


# ------------------------------------------------------------ floor check ---

def test_nl_monthly_salary_against_the_floor(settings):
    assert check_floor(Salary(4500, 6000, "EUR", "month"), "NL", settings).ok
    assert check_floor(Salary(4357, None, "EUR", "month"), "NL", settings).ok
    below = check_floor(Salary(3200, 4000, "EUR", "month"), "NL", settings)
    assert not below.ok and "below the floor" in below.detail


def test_nl_range_straddling_the_floor_passes_with_a_warning(settings):
    r = check_floor(Salary(3900, 5200, "EUR", "month"), "NL", settings)
    assert r.ok and "top of the range" in r.detail


def test_nl_annual_salary_is_converted_without_holiday_allowance(settings):
    # 56,000 / 12.96 = 4,321 a month: under 4,357 although 56,000 / 12 would pass.
    assert not check_floor(Salary(56000, None, "EUR", "year"), "NL", settings).ok
    ok = check_floor(Salary(60000, None, "EUR", "year"), "NL", settings)
    assert ok.ok and "from a per-year figure" in ok.detail


def test_nl_without_salary_loses_the_point(settings):
    r = check_floor(None, "NL", settings)
    assert not r.ok and not r.stated and "not stated" in r.detail
    assert not check_floor(Salary(raw="competitive"), "NL", settings).ok


def test_de_floor_is_yearly_and_absence_is_tolerated(settings):
    assert check_floor(Salary(65000, 80000, "EUR", "year"), "DE", settings).ok
    assert not check_floor(Salary(38000, 42000, "EUR", "year"), "DE", settings).ok
    assert check_floor(Salary(4200, None, "EUR", "month"), "DE", settings).ok    # 50,400 a year
    absent = check_floor(None, "DE", settings)
    assert absent.ok and "not stated" in absent.detail


def test_ae_has_no_floor(settings):
    assert check_floor(None, "AE", settings).ok
    r = check_floor(Salary(25000, None, "AED", "month", raw="AED 25,000 per month"), "AE", settings)
    assert r.ok and "no salary floor" in r.detail and "AED 25,000" in r.detail


def test_other_currency_cannot_be_compared(settings):
    r = check_floor(Salary(120000, 160000, "USD", "year", raw="$120k-$160k"), "NL", settings)
    assert not r.ok and "USD" in r.detail
