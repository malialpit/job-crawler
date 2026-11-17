"""Cover letter, referral note and follow-up note for one lead, via the Anthropic API.

Claude writes only the four cover-letter macros (\\Company, \\Role, \\City, \\Hook) and
two short notes; every other sentence of the letter is your own template. The output
is checked before anything is written:

  * JSON shape: exactly {company, role, city, hook, referral_note, followup_note}
  * no invented metrics: every number must appear in your CV / context or the job text
  * British English house style: no em dashes, no contractions
  * the hook completes "because ..." and mentions something concrete from the job text

A draft that fails is sent back once with the problems listed. Style slips that
survive are fixed mechanically; an invented number is never fixed silently, the draft
is refused instead.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .config import Settings
from .db import Company, Job, Lead, dumps, session_scope, utcnow

FIELDS = ("company", "role", "city", "hook", "referral_note", "followup_note")
REFERRAL_MAX_CHARS = 300          # fits a LinkedIn connection note, which you send yourself
FOLLOWUP_MAX_WORDS = 130
DESCRIPTION_LIMIT = 14000
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "company": {"type": "string", "description": "Employer name as a reader would write it"},
        "role": {"type": "string", "description": "Job title as advertised, without gender markers"},
        "city": {"type": "string", "description": "The one city of this job in the target country"},
        "hook": {"type": "string", "description": "Clause completing 'because ...', lowercase start, no final full stop"},
        "referral_note": {"type": "string", "description": f"Under {REFERRAL_MAX_CHARS} characters"},
        "followup_note": {"type": "string", "description": f"Under {FOLLOWUP_MAX_WORDS} words"},
    },
    "required": list(FIELDS),
    "additionalProperties": False,
}


class DraftError(RuntimeError):
    """The draft could not be produced or did not pass the checks."""


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    company: str = Field(min_length=1, max_length=80)
    role: str = Field(min_length=2, max_length=120)
    city: str = Field(min_length=2, max_length=60)
    hook: str = Field(min_length=20, max_length=400)
    referral_note: str = Field(min_length=40, max_length=REFERRAL_MAX_CHARS)
    followup_note: str = Field(min_length=40, max_length=1200)

    @field_validator("hook")
    @classmethod
    def _hook_shape(cls, value: str) -> str:
        return value.rstrip(" .")


# -------------------------------------------------------------- ground truth ---

_TEX_DROP = re.compile(r"\\(?:vspace|hspace|hfill|newline|noindent|centering|today)\b(?:\{[^}]*\})?")


def tex_to_text(tex: str) -> str:
    """Rough plain text from a LaTeX CV: enough for a model to read the facts."""
    body = tex
    if "\\begin{document}" in tex:
        body = tex.split("\\begin{document}", 1)[1].split("\\end{document}", 1)[0]
    body = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("%"))
    body = re.sub(r"\\job\{([^}]*)\}\{([^}]*)\}\{([^}]*)\}\{([^}]*)\}", r"\n\1, \2, \3, \4", body)
    body = re.sub(r"\\section\*?\{([^}]*)\}", r"\n## \1", body)
    body = re.sub(r"\\href\{[^}]*\}\{([^}]*)\}", r"\1", body)
    body = re.sub(r"\\(?:textbf|textit|emph|underline|LARGE|Large|large)\{([^}]*)\}", r"\1", body)
    body = body.replace("\\item", "- ").replace("\\\\", "\n")
    body = re.sub(r"\\(begin|end)\{[^}]*\}", "", body)
    body = _TEX_DROP.sub("", body)
    body = re.sub(r"\[[0-9.]+em\]", "", body)
    body = body.replace("\\%", "%").replace("\\&", "&").replace("\\_", "_").replace("\\#", "#")
    body = re.sub(r"\\[a-zA-Z]+\*?", "", body).replace("{", "").replace("}", "")
    return re.sub(r"\n\s*\n+", "\n\n", body).strip()


@dataclass
class GroundTruth:
    text: str
    sources: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def load_ground_truth(settings: Settings, region: str) -> GroundTruth:
    paths = list(settings.drafting.context_files)
    cv = settings.drafting.cv_sources.get(region)
    if cv:
        paths.append(cv)
    parts, sources, missing = [], [], []
    for raw in paths:
        path = settings.resolve(raw)
        if not path.exists():
            missing.append(str(raw))
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".tex":
            text = tex_to_text(text)
        parts.append(f"<document source=\"{path.name}\">\n{text}\n</document>")
        sources.append(str(path))
    if not parts:
        raise DraftError("no ground truth found: add CONTEXT_abroad_job_search.md or set "
                         "drafting.cv_sources in config.yaml")
    return GroundTruth("\n\n".join(parts), sources, missing)


# ------------------------------------------------------------------ prompts ---

SYSTEM_RULES = """You draft short, factual job-application text for one applicant. The \
documents below are the only truth about the applicant. Use nothing else about them.

Rules that are never broken:
1. Never invent or estimate a number, metric, client, employer, date or skill. Every \
figure you write must appear in the documents or in the job text exactly.
2. British English spelling (organise, optimise, programme, centre).
3. No em dashes or en dashes anywhere. Use commas, full stops or "and".
4. No contractions (write "I am", "do not", "it is").
5. Plain, warm and specific. No clichés such as "passionate", "excited to", \
"leverage", "synergy", "dynamic", "fast-paced".

You fill these fields:
- company: the employer as a reader would write it (for example "Booking.com", not \
"Booking.com B.V.").
- role: the advertised title without gender markers such as (m/f/d).
- city: the one city of this job in the target country.
- hook: it is inserted into this sentence of the applicant's own letter: "I am applying \
for the <role> position at <company> because <hook>." Write only the clause after \
"because": start in lowercase, no full stop at the end, 12 to 40 words. It must refer \
to one concrete thing named in the job text (a product, team, system, dataset or \
problem), and may link it to one fact from the documents.
- referral_note: a message the applicant will send themselves to an employee of the \
company, asking whether they would refer them for this role. Under 300 characters. \
Mention the role and one relevant fact from the documents. No greeting by name.
- followup_note: a polite follow-up email body to send seven days after applying if \
there has been no reply. Under 130 words. Restate the role, one fact from the \
documents that fits the job, and availability. Sign off with the applicant's name.

<documents>
{ground_truth}
</documents>"""

def letter_context(template: str) -> str:
    """The applicant's own letter, macros shown as placeholders, so the hook adds to it."""
    body = template.split("\\begin{document}", 1)[-1]
    for macro in ("Company", "Role", "City", "Hook"):
        body = body.replace("\\" + macro + "\\ ", f"<{macro.lower()}> ")
        body = body.replace("\\" + macro, f"<{macro.lower()}>")
    body = tex_to_text("\\begin{document}" + body)
    return ("The rest of the cover letter is fixed and written by the applicant. The hook "
            "is inserted where it says <hook>. Do not repeat what the letter already says; "
            "the hook is about this employer and this job.\n<letter>\n" + body + "\n</letter>")


def user_prompt(job: Job, company: Company, region_name: str, template: str) -> str:
    description = job.description
    if len(description) > DESCRIPTION_LIMIT:
        description = description[:DESCRIPTION_LIMIT] + "\n[job text shortened]"
    return (
        f"{letter_context(template)}\n\n"
        f"<job>\nEmployer: {company.name}\nTitle: {job.title}\n"
        f"Location: {job.location} ({region_name})\nLink: {job.url}\n\n"
        f"{description}\n</job>\n\n"
        "Return the JSON object only."
    )


# ---------------------------------------------------------------- validation ---

_DASHES = re.compile("[\u2014\u2013]")
_CONTRACTION = re.compile(
    r"\b(?:i'm|i've|i'll|i'd|you're|you've|you'll|you'd|we're|we've|we'll|we'd|they're|"
    r"they've|it's|that's|there's|here's|what's|who's|let's|isn't|aren't|wasn't|weren't|"
    r"don't|doesn't|didn't|can't|couldn't|won't|wouldn't|shouldn't|haven't|hasn't|hadn't|"
    r"mustn't|needn't)\b", re.I)
_EXPANSIONS = {
    "i'm": "I am", "i've": "I have", "i'll": "I will", "i'd": "I would", "you're": "you are",
    "you've": "you have", "you'll": "you will", "you'd": "you would", "we're": "we are",
    "we've": "we have", "we'll": "we will", "we'd": "we would", "they're": "they are",
    "they've": "they have", "it's": "it is", "that's": "that is", "there's": "there is",
    "here's": "here is", "what's": "what is", "who's": "who is", "let's": "let us",
    "isn't": "is not", "aren't": "are not", "wasn't": "was not", "weren't": "were not",
    "don't": "do not", "doesn't": "does not", "didn't": "did not", "can't": "cannot",
    "couldn't": "could not", "won't": "will not", "wouldn't": "would not",
    "shouldn't": "should not", "haven't": "have not", "hasn't": "has not",
    "hadn't": "had not", "mustn't": "must not", "needn't": "need not",
}
_NUMBER = re.compile(r"\d[\d,.]*")
_WORD = re.compile(r"[a-zà-ÿ]{5,}")
_GENERIC = frozenset({
    "about", "would", "their", "there", "these", "those", "which", "where", "while", "should",
    "could", "being", "other", "every", "because", "through", "across", "within", "between",
    "position", "applying", "company", "experience", "engineer", "engineering", "senior",
    "team", "teams", "build", "building", "work", "working", "data", "systems", "role",
    "production", "years", "using", "based", "platform",
})


def _norm_quotes(text: str) -> str:
    return text.replace("\u2019", "'").replace("\u2018", "'")


def _numbers(text: str) -> set[str]:
    return {m.group(0).rstrip(".,").replace(",", "") for m in _NUMBER.finditer(text)}


def check_draft(draft: Draft, allowed_text: str, job_text: str) -> list[str]:
    """Problems with a draft, as sentences the model can act on. Empty means good."""
    problems: list[str] = []
    allowed_numbers = _numbers(allowed_text) | _numbers(job_text)
    for name in FIELDS:
        value = _norm_quotes(getattr(draft, name))
        if _DASHES.search(value):
            problems.append(f"{name} contains an em or en dash; use a comma or 'and'.")
        found = sorted({m.group(0) for m in _CONTRACTION.finditer(value)})
        if found:
            problems.append(f"{name} uses contractions ({', '.join(found)}); write them out.")
        invented = sorted(n for n in _numbers(value) if n not in allowed_numbers)
        if invented:
            problems.append(f"{name} contains numbers that are not in the documents or the "
                            f"job text: {', '.join(invented)}. Remove them.")

    hook = draft.hook
    if hook[:1].isupper() and not re.match(r"^(I\b|[A-Z]{2,}|[A-Z][a-z]+[A-Z])", hook):
        problems.append("hook must start in lowercase: it continues the word 'because'.")
    if re.match(r"(?i)^because\b", hook):
        problems.append("hook must not repeat the word 'because'.")
    words = len(hook.split())
    if not 8 <= words <= 45:
        problems.append(f"hook has {words} words; write 12 to 40.")
    job_words = set(_WORD.findall(job_text.lower()))
    title_words = set(_WORD.findall(f"{draft.company} {draft.role}".lower()))
    concrete = (set(_WORD.findall(hook.lower())) & job_words) - _GENERIC - title_words
    if not concrete:
        problems.append("hook does not name anything concrete from the job text; refer to "
                        "one product, team, system or problem the posting mentions.")
    if len(draft.referral_note) > REFERRAL_MAX_CHARS:
        problems.append(f"referral_note is over {REFERRAL_MAX_CHARS} characters.")
    if len(draft.followup_note.split()) > FOLLOWUP_MAX_WORDS:
        problems.append(f"followup_note is over {FOLLOWUP_MAX_WORDS} words.")
    return problems


def clean_style(draft: Draft) -> Draft:
    """Mechanical fixes for the style rules: dashes to commas, contractions written out."""
    def fix(text: str) -> str:
        text = re.sub(r"\s*[\u2014\u2013]\s*", ", ", _norm_quotes(text))
        text = re.sub(r",\s*,", ",", text)
        def expand(match: re.Match[str]) -> str:
            word = match.group(0)
            out = _EXPANSIONS[word.lower()]
            return out[0].upper() + out[1:] if word[0].isupper() else out
        return _CONTRACTION.sub(expand, text)
    return Draft(**{name: fix(getattr(draft, name)) for name in FIELDS})


def parse_response(response: Any) -> Draft:
    """The Draft inside an API response, or DraftError with the reason."""
    stop = getattr(response, "stop_reason", None)
    if stop == "refusal":
        details = getattr(response, "stop_details", None)
        raise DraftError(f"the model declined this request ({getattr(details, 'category', None)})")
    if stop == "max_tokens":
        raise DraftError("the response was cut off (max_tokens); raise drafting.max_tokens")
    texts = [b.text for b in getattr(response, "content", []) if getattr(b, "type", "") == "text"]
    if not texts:
        raise DraftError("the response had no text block")
    try:
        data = json.loads(texts[-1])
    except json.JSONDecodeError as exc:
        raise DraftError(f"the response was not JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != set(FIELDS):
        raise DraftError(f"the JSON must have exactly these keys: {', '.join(FIELDS)}")
    try:
        return Draft(**data)
    except ValidationError as exc:
        raise DraftError(f"the JSON failed validation: {exc.errors()[0]['msg']}") from exc


# ------------------------------------------------------------------- the API ---


def make_client():  # noqa: ANN201 - anthropic.Anthropic
    import anthropic

    return anthropic.Anthropic(max_retries=3)


def request_draft(client, settings: Settings, system: str, prompt: str) -> Any:  # noqa: ANN001
    """One API call. Server-side fallback is on: a policy decline retries on another model."""
    return client.beta.messages.create(
        model=settings.drafting.model,
        max_tokens=settings.drafting.max_tokens,
        betas=[FALLBACK_BETA],
        fallbacks="default",
        output_config={
            "effort": settings.drafting.effort,
            "format": {"type": "json_schema", "schema": SCHEMA},
        },
        # The documents are the same for every lead in a region: cache them.
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": prompt}],
    )


def generate(client, settings: Settings, ground: GroundTruth, job: Job,  # noqa: ANN001
             company: Company, template: str) -> tuple[Draft, list[str]]:
    """Ask, check, ask once more with the problems listed, then clean or refuse."""
    from .scoring import REGION_NAMES

    system = SYSTEM_RULES.replace("{ground_truth}", ground.text)
    prompt = user_prompt(job, company, REGION_NAMES.get(job.region, job.region), template)
    job_text = f"{job.title}\n{job.location}\n{job.description}"

    draft = parse_response(request_draft(client, settings, system, prompt))
    problems = check_draft(draft, ground.text, job_text)
    notes: list[str] = []
    if problems:
        retry = (prompt + "\n\nYour previous answer was:\n"
                 + json.dumps(draft.model_dump(), ensure_ascii=False)
                 + "\n\nFix these problems and return the corrected JSON:\n- "
                 + "\n- ".join(problems))
        draft = parse_response(request_draft(client, settings, system, retry))
        notes.append("first draft was sent back once: " + "; ".join(problems))
        problems = check_draft(draft, ground.text, job_text)
    if problems:
        cleaned = clean_style(draft)
        remaining = check_draft(cleaned, ground.text, job_text)
        hard = [p for p in remaining if "numbers that are not" in p]
        if hard:
            raise DraftError("refused: " + " ".join(hard))
        if cleaned.model_dump() != draft.model_dump():
            notes.append("style fixed mechanically (dashes or contractions)")
        draft = cleaned
        notes.extend(f"check: {p}" for p in remaining)
    return draft, notes


# ------------------------------------------------------------------ LaTeX ---

_LATEX_SPECIAL = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
    "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
}


def latex_escape(text: str) -> str:
    text = _norm_quotes(text)
    return "".join(_LATEX_SPECIAL.get(ch, ch) for ch in text)


def fill_template(template: str, draft: Draft) -> str:
    values = {"Company": draft.company, "Role": draft.role, "City": draft.city,
              "Hook": draft.hook}
    out = template
    for macro, value in values.items():
        pattern = re.compile(r"(\\newcommand\{\\" + macro + r"\}\{)([^}\n]*)(\})")
        if not pattern.search(out):
            raise DraftError(f"the template has no \\newcommand{{\\{macro}}} line")
        escaped = latex_escape(value)
        out = pattern.sub(lambda m: m.group(1) + escaped + m.group(3), out, count=1)
    return out


def latex_engine(settings: Settings) -> tuple[str, str] | None:
    for name in settings.drafting.latex_engines:
        path = shutil.which(name) or (f"/Library/TeX/texbin/{name}"
                                      if Path(f"/Library/TeX/texbin/{name}").exists() else None)
        if path:
            return name, path
    return None


def compile_pdf(tex_path: Path, settings: Settings) -> tuple[Path | None, str]:
    engine = latex_engine(settings)
    if engine is None:
        return None, ("no LaTeX engine found (tried " + ", ".join(settings.drafting.latex_engines)
                      + "); install one with `brew install tectonic`")
    name, path = engine
    if name == "tectonic":
        cmd = [path, "--outdir", str(tex_path.parent), str(tex_path)]
    else:
        cmd = [path, "-interaction=nonstopmode", "-halt-on-error",
               f"-output-directory={tex_path.parent}", str(tex_path)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                                cwd=tex_path.parent)
    except subprocess.TimeoutExpired:
        return None, f"{name} timed out"
    pdf = tex_path.with_suffix(".pdf")
    if result.returncode != 0 or not pdf.exists():
        tail = (result.stdout + result.stderr).strip().splitlines()[-12:]
        return None, f"{name} failed:\n" + "\n".join(tail)
    for leftover in (".aux", ".log", ".out"):
        tex_path.with_suffix(leftover).unlink(missing_ok=True)
    return pdf, f"compiled with {name}"


# ------------------------------------------------------------------ entry ---


@dataclass
class DraftResult:
    lead_id: int
    folder: Path
    draft: Draft
    pdf: Path | None
    compile_note: str
    notes: list[str]
    ground_sources: list[str]
    ground_missing: list[str]


def draft_lead(lead_id: int, settings: Settings, client=None) -> DraftResult:  # noqa: ANN001
    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            raise DraftError(f"no lead with id {lead_id}")
        job = session.get(Job, lead.job_id)
        company = session.get(Company, job.company_id)
        session.expunge_all()

    template_path = settings.drafting.cover_templates.get(job.region)
    if not template_path or not settings.resolve(template_path).exists():
        raise DraftError(f"no cover letter template for {job.region}: set "
                         "drafting.cover_templates in config.yaml")
    template = settings.resolve(template_path).read_text(encoding="utf-8")
    ground = load_ground_truth(settings, job.region)

    draft, notes = generate(client or make_client(), settings, ground, job, company, template)

    folder = settings.leads_dir / str(lead_id)
    folder.mkdir(parents=True, exist_ok=True)
    tex_path = folder / "cover_letter.tex"
    tex_path.write_text(fill_template(template, draft), encoding="utf-8")
    (folder / "referral_note.txt").write_text(draft.referral_note + "\n", encoding="utf-8")
    (folder / "followup_note.txt").write_text(draft.followup_note + "\n", encoding="utf-8")
    record = {**draft.model_dump(), "model": settings.drafting.model,
              "drafted_at": utcnow().isoformat(), "notes": notes,
              "ground_truth": ground.sources, "ground_truth_missing": ground.missing,
              "job_url": job.url}
    (folder / "draft.json").write_text(json.dumps(record, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
    pdf, compile_note = compile_pdf(tex_path, settings)

    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        lead.draft_dir = str(folder)
        lead.cover_letter_pdf = str(pdf) if pdf else None
        lead.draft_json = dumps(record)
        if lead.status == "new":
            lead.status = "drafted"
        lead.updated_at = utcnow()
        session.add(lead)
    return DraftResult(lead_id, folder, draft, pdf, compile_note, notes, ground.sources,
                       ground.missing)
