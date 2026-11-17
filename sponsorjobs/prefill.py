"""Open the application form, fill what profile.yaml and the draft know, stop before Submit.

Rules this module keeps, whatever the page does:
  * Never clicks a button or control whose text means submit, apply, send or confirm
    (English, Dutch, German). It never clicks a button at all; it only types into
    fields, picks options, ticks radio answers and attaches files.
  * Never presses Enter (Enter in a text field can submit a form).
  * While it fills, any form-submission navigation is blocked as a second safety net.
  * Never types a password and never signs in. If a site wants a login, you sign in
    yourself in the window; the persistent profile in data/browser remembers it.
  * Never ticks consent or confirmation checkboxes; those are listed for you.
  * Drafted free-text answers are highlighted in yellow for review.
  * The window stays open until you close it. You click Submit yourself.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from rapidfuzz import fuzz

from .config import Profile, Settings, is_placeholder
from .db import Company, Job, Lead, loads, session_scope, utcnow

# --------------------------------------------------------------------- safety ---

FORBIDDEN = re.compile(
    r"submit|apply|application\s+sen|send|confirm|"
    r"solliciteer|solliciteren|verstuur|versturen|verzend|bevestig|"
    r"bewerb|absenden|senden|bestätig|bestaetig|einreichen|abschicken", re.I)
REVIEW_CLASS = "sponsorjobs-review"
FILLED_CLASS = "sponsorjobs-filled"
HIGHLIGHT_CSS = f"""
.{REVIEW_CLASS} {{ background: #fff59d !important; outline: 3px solid #f9a825 !important;
                  outline-offset: 1px !important; }}
.{FILLED_CLASS} {{ outline: 2px solid #64b5f6 !important; outline-offset: 1px !important; }}
"""


class ForbiddenClick(RuntimeError):
    """Something tried to click a control that could submit the application."""


def is_forbidden_control(text: str, kind: str = "") -> bool:
    """True for anything that could send the application: never click it."""
    if kind.lower() in ("submit", "image"):
        return True
    return bool(FORBIDDEN.search(text or ""))


# ------------------------------------------------------------------ ATS logic ---

ATS_URL = [
    ("greenhouse", re.compile(r"greenhouse\.io|[?&]gh_jid=", re.I)),
    ("lever", re.compile(r"(jobs|api)\.(eu\.)?lever\.co", re.I)),
    ("workday", re.compile(r"myworkdayjobs\.com|\.workday\.com", re.I)),
    ("smartrecruiters", re.compile(r"smartrecruiters\.com", re.I)),
    ("workable", re.compile(r"workable\.com", re.I)),
]
ATS_DOM = [
    ("greenhouse", re.compile(r"grnhse_app|grnhse_iframe|greenhouse\.io/embed", re.I)),
    ("workday", re.compile(r"data-automation-id=|wd-|workday", re.I)),
    ("lever", re.compile(r"lever-application|lever\.co|postings-btn", re.I)),
    ("smartrecruiters", re.compile(r"smartrecruiters", re.I)),
    ("workable", re.compile(r"workable", re.I)),
]
MULTI_STEP = ("workday", "smartrecruiters")


def detect_ats(url: str, html: str = "") -> str:
    for name, pattern in ATS_URL:
        if pattern.search(url or ""):
            return name
    for name, pattern in ATS_DOM:
        if pattern.search(html or ""):
            return name
    return "unknown"


def greenhouse_token(job: Job, company: Company | None) -> str | None:
    token = job.extra_data().get("board_token")
    if token:
        return token
    match = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([A-Za-z0-9_]+)", job.url)
    if match and match.group(1) not in ("embed", "v1"):
        return match.group(1)
    if company is not None:
        boards = [b for b in company.extra().get("boards", [])
                  if b.get("ats") == "greenhouse" and b.get("verified")]
        if len(boards) == 1:
            return boards[0]["token"]
    return None


def form_url(job: Job, company: Company | None = None) -> tuple[str, str]:
    """(url to open, ats). Opens the form itself where the ATS allows, so no Apply
    button ever has to be clicked."""
    ats = job.source if job.source in ("greenhouse", "lever", "workable", "smartrecruiters") \
        else detect_ats(job.apply_url or job.url)
    if ats == "greenhouse":
        token = greenhouse_token(job, company)
        if token and job.external_id.isdigit():
            return (f"https://job-boards.greenhouse.io/embed/job_app?for={quote(token)}"
                    f"&token={job.external_id}", ats)
    if ats == "lever":
        url = job.apply_url or job.url
        on_form = urlsplit(url).path.rstrip("/").endswith("/apply")
        return (url if on_form else url.rstrip("/") + "/apply"), ats
    if ats == "workable":
        url = job.apply_url or job.url
        on_form = urlsplit(url).path.rstrip("/").endswith("/apply")
        return (url if on_form else url.rstrip("/") + "/apply/"), ats
    return job.apply_url or job.url, ats


# ------------------------------------------------------------------- answers ---

PROFILE_RULES: list[tuple[str, re.Pattern[str]]] = [(k, re.compile(p, re.I)) for k, p in [
    ("first_name", r"\b(first|given|fore)[\s-]*name\b|\bvoornaam\b|\bvorname\b"),
    ("last_name", r"\b(last|family)[\s-]*name\b|\bsurname\b|\bachternaam\b|\bnachname\b"),
    ("email", r"e-?mail"),
    ("phone", r"phone|mobile|telephone|telefoon|telefon|\bcell\b"),
    ("linkedin", r"linked\s*-?\s*in"),
    ("github", r"git\s*hub"),
    ("website", r"website|portfolio|personal (site|page)|homepage|\bblog\b|other (link|url)"),
    ("current_company", r"current (company|employer)|present employer|employer name|"
                        r"^\s*company\s*(name)?\s*\*?\s*$"),
    ("current_title", r"current (job )?(title|role|position)|^\s*job title|current designation"),
    ("years_experience", r"years? of (professional |relevant |total )?experience|how many years"),
    ("city", r"^\s*(city|town)\b|current city|city of residence|woonplaats|wohnort"),
    ("location", r"location|where are you (currently )?(based|located)|current address|"
                 r"place of residence"),
    ("country", r"^\s*country\b|country of residence|country you (live|reside)"),
    ("nationality", r"nationality|citizenship"),
    ("name", r"^\s*(full |legal |your |preferred )?name\b|^\s*naam\b"),
]]
CV_LABEL = re.compile(r"resume|r[ée]sum[ée]|\bcv\b|curriculum|lebenslauf", re.I)
COVER_LABEL = re.compile(r"cover\s*letter|motivation(al)?\s*letter|anschreiben|motivatiebrief|"
                         r"begeleidende brief", re.I)
CONSENT_LABEL = re.compile(r"consent|agree|privacy|gdpr|terms|accept|acknowledge|certify|"
                           r"confirm|declare|toestemming|einwillig|datenschutz", re.I)


@dataclass
class FieldInfo:
    idx: int
    tag: str
    type: str
    label: str
    question: str = ""
    name: str = ""
    required: bool = False
    value: str = ""
    checked: bool = False
    options: list[str] = field(default_factory=list)
    visible: bool = True
    id: str = ""
    role: str = ""
    group: str = ""

    @property
    def text(self) -> str:
        parts = [self.group, self.question, self.label] if self.type == "file" else \
            [self.question, self.label]
        if self.type == "file":
            parts.append(f"{self.id} {self.name}".replace("_", " "))
        return " ".join(" ".join(dict.fromkeys(p for p in parts if p)).split())


@dataclass
class Action:
    idx: int
    kind: str              # fill | select | check | upload
    value: str
    label: str
    review: bool = False   # drafted free text: highlight in yellow
    combobox: bool = False # type, then pick the matching option from its list


@dataclass
class AnswerBook:
    """Everything prefill may type, for one lead."""

    profile: Profile
    region: str
    cv_path: Path | None
    cover_pdf: Path | None = None
    cover_text: str | None = None
    vars: dict[str, str] = field(default_factory=dict)       # company, role, city, hook

    def profile_value(self, key: str) -> str | None:
        if key == "location":
            city, country = self.profile.value("city"), self.profile.value("country")
            if city and country:
                return f"{city}, {country}"
            return self.profile.value("location")
        return self.profile.value(key)

    def standard(self, text: str, long_ok: bool) -> tuple[str | None, str | None, bool]:
        """(answer, key, is_long) for the first standard answer whose pattern matches."""
        for item in self.profile.standard_answers:
            if item.kind == "long" and not long_ok:
                continue
            if any(re.search(p, text, re.I) for p in item.patterns):
                answer = item.for_region(self.region)
                if answer is None or is_placeholder(answer):
                    return None, item.key, item.kind == "long"
                missing = [v for v in re.findall(r"\{(\w+)\}", answer) if not self.vars.get(v)]
                if missing:
                    return None, item.key, item.kind == "long"
                return answer.format(**self.vars), item.key, item.kind == "long"
        return None, None, False


def pick_option(options: list[str], answer: str) -> str | None:
    """The select or radio option that best expresses an answer."""
    clean = [o for o in options if o and not re.match(r"^(select|choose|please|--)", o, re.I)]
    lowered = answer.strip().lower()
    for option in clean:
        if option.strip().lower() == lowered:
            return option
    if lowered in ("yes", "no"):
        for option in clean:
            if re.match(rf"^{lowered}\b", option.strip(), re.I):
                return option
        return None
    best, score = None, 0.0
    for option in clean:
        s = fuzz.token_set_ratio(lowered, option.lower())
        if s > score:
            best, score = option, s
    return best if score >= 85 else None


def plan_actions(fields: list[FieldInfo], book: AnswerBook) -> tuple[list[Action], list[str]]:
    """Decide what goes where. Returns (actions, things you must fill yourself)."""
    actions: list[Action] = []
    needs: list[str] = []
    radios: dict[str, list[FieldInfo]] = {}
    for f in fields:
        if f.type == "radio":
            radios.setdefault(f.name or f.question, []).append(f)
            continue
        text = f.text
        if f.type == "file":
            if COVER_LABEL.search(text):
                if book.cover_pdf and book.cover_pdf.exists():
                    actions.append(Action(f.idx, "upload", str(book.cover_pdf), text))
                elif f.required:
                    needs.append(f"{text}: run `sponsorjobs draft` first or attach it yourself")
            elif CV_LABEL.search(text) or (f.required and not COVER_LABEL.search(text)):
                if book.cv_path and book.cv_path.exists():
                    actions.append(Action(f.idx, "upload", str(book.cv_path), text))
                else:
                    needs.append(f"{text}: no CV for {book.region} in profile.yaml")
            continue
        if f.type == "checkbox":
            if f.required or CONSENT_LABEL.search(text):
                needs.append(f"{text}: tick it yourself if you agree")
            continue
        if not f.visible or (f.value and f.value.strip()):
            continue

        is_text_area = f.tag == "textarea"
        value: str | None = None
        review = False
        if is_text_area and COVER_LABEL.search(text) and book.cover_text:
            value, review = book.cover_text, True
        if value is None:
            answer, key, is_long = book.standard(text, long_ok=is_text_area)
            if key is not None:
                if answer is None:
                    if f.required or is_long:
                        needs.append(f"{text}: answer '{key}' is not set in profile.yaml "
                                     "(or needs a draft)")
                    continue
                value, review = answer, is_text_area or is_long
        if value is None and not is_text_area:
            for key, pattern in PROFILE_RULES:
                if pattern.search(text):
                    value = book.profile_value(key)
                    if value is None and f.required:
                        needs.append(f"{text}: profile.yaml has no {key}")
                    break
        if value is None:
            if f.required:
                needs.append(f"{text}: no answer known")
            continue
        if f.tag == "select":
            option = pick_option(f.options, value)
            if option is None:
                needs.append(f"{text}: none of the options fits '{value}'")
                continue
            actions.append(Action(f.idx, "select", option, text))
        else:
            actions.append(Action(f.idx, "fill", value, text, review=review,
                                  combobox=f.role == "combobox"))

    for group in radios.values():
        question = group[0].question or group[0].label
        answer, key, _ = book.standard(question, long_ok=False)
        if answer is None:
            if any(g.required for g in group):
                needs.append(f"{question}: choose an option yourself")
            continue
        option = pick_option([g.label for g in group], answer)
        chosen = next((g for g in group if g.label == option), None)
        if chosen is None:
            needs.append(f"{question}: no option fits '{answer}'")
            continue
        actions.append(Action(chosen.idx, "check", chosen.label, question))
    return actions, needs


# -------------------------------------------------------------------- browser ---

COLLECT_JS = r"""
() => {
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const textOf = (el) => el ? clean(el.innerText || el.textContent) : '';
  const labelFor = (el) => {
    let label = '';
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) label = textOf(l);
    }
    if (!label) { const l = el.closest('label'); if (l) label = textOf(l); }
    if (!label && el.getAttribute('aria-labelledby')) {
      label = el.getAttribute('aria-labelledby').split(/\s+/)
        .map(id => textOf(document.getElementById(id))).join(' ');
    }
    if (!label) label = clean(el.getAttribute('aria-label'));
    if (!label) {
      const box = el.closest('.field, .form-group, .application-question, .application-field,'
        + ' [data-automation-id], [class*="question"], [class*="Field"], [class*="field"]');
      if (box) { const l = box.querySelector('label, legend, [class*="label"], [class*="Label"]');
                 if (l) label = textOf(l); }
    }
    if (!label) label = clean(el.getAttribute('placeholder') || el.getAttribute('name'));
    return label;
  };
  const questionFor = (el) => {
    const fs = el.closest('fieldset');
    if (fs) { const lg = fs.querySelector('legend'); if (lg) return textOf(lg); }
    const group = el.closest('[role="radiogroup"], [role="group"], .application-question,'
      + ' [class*="question"], .field, .form-group');
    if (group) {
      const l = group.querySelector('legend, [class*="label"], [class*="Label"], label:not(:has(input))');
      if (l) return textOf(l);
    }
    return '';
  };
  // The question a widget belongs to, read from its wrappers: file inputs are labelled
  // "Attach" while "Resume/CV" sits a few levels up.
  const groupFor = (el, own) => {
    let node = el.parentElement;
    for (let depth = 0; node && depth < 5; depth++, node = node.parentElement) {
      for (const l of node.querySelectorAll('label, legend, [class*="label"], [class*="Label"], h3, h4')) {
        const t = textOf(l);
        if (t && t !== own && !/^(attach|upload|browse|drop|or|enter manually)/i.test(t)) return t;
      }
    }
    return '';
  };
  const out = [];
  let i = 0;
  for (const el of document.querySelectorAll('input, textarea, select')) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'password', 'search'].includes(type)) continue;
    const style = getComputedStyle(el);
    // Dropdown widgets keep a hidden twin input for validation: not a real field.
    if (type !== 'file' && (el.getAttribute('aria-hidden') === 'true'
        || (el.tabIndex === -1 && parseFloat(style.opacity) === 0))) continue;
    const rect = el.getBoundingClientRect();
    const visible = style.visibility !== 'hidden' && style.display !== 'none'
      && (rect.width > 0 || rect.height > 0);
    const label = labelFor(el);
    const question = (type === 'radio' || type === 'checkbox') ? (questionFor(el) || label) : label;
    el.setAttribute('data-sj-idx', String(i));
    out.push({idx: i, tag: el.tagName.toLowerCase(), type, label, question,
      name: el.name || '', id: el.id || '', role: el.getAttribute('role') || '',
      group: type === 'file' ? groupFor(el, label) : '',
      required: el.required || el.getAttribute('aria-required') === 'true',
      value: el.tagName === 'SELECT' ? '' : (el.value || ''), checked: !!el.checked,
      options: el.tagName === 'SELECT' ? Array.from(el.options).map(o => clean(o.text)) : [],
      visible});
    i++;
  }
  return out;
}
"""
DESCRIBE_JS = """(el) => [el.innerText || '', el.value || '', el.getAttribute('aria-label') || '',
                    el.getAttribute('type') || '', el.tagName]"""
LOGIN_HINT = re.compile(r"sign[\s-]?in|log[\s-]?in|signin|login|/auth|account/", re.I)


def collect_fields(page) -> list[FieldInfo]:  # noqa: ANN001 - playwright Page or Frame
    return [FieldInfo(**raw) for raw in page.evaluate(COLLECT_JS)]


def _guard_submission(route, request) -> None:  # noqa: ANN001
    """While filling: a POST that navigates the page is a form submission. Block it."""
    if request.is_navigation_request() and request.method.upper() == "POST":
        route.abort()
    else:
        route.continue_()


def safe_check(locator) -> None:  # noqa: ANN001
    """Tick a radio answer, after making sure the control cannot submit anything."""
    text, value, aria, kind, tag = locator.evaluate(DESCRIBE_JS)
    if tag.lower() == "button" or is_forbidden_control(f"{text} {value} {aria}", kind):
        raise ForbiddenClick(f"refused to click '{text or value or aria}'")
    locator.check()


OPTIONS_JS = """(el) => {
  const id = el.getAttribute('aria-controls') || el.getAttribute('aria-owns');
  const scope = (id && document.getElementById(id)) || document;
  return Array.from(scope.querySelectorAll('[role="option"]'))
    .filter(o => o.getBoundingClientRect().height > 0)
    .map((o, n) => { o.setAttribute('data-sj-opt', String(n)); return (o.innerText || '').trim(); });
}"""


def choose_combobox_option(frame, locator, value: str) -> str | None:  # noqa: ANN001
    """After typing into a type-ahead, click the listed option that matches the value."""
    for _ in range(8):                     # options can arrive from a lookup a moment later
        frame.wait_for_timeout(400)
        options = locator.evaluate(OPTIONS_JS)
        choice = pick_option(options, value)
        if choice is not None:
            if is_forbidden_control(choice):
                raise ForbiddenClick(f"refused to pick option '{choice}'")
            frame.locator(f'[data-sj-opt="{options.index(choice)}"]').first.click()
            return choice
    return None


def apply_actions(page, actions: list[Action]) -> list[str]:  # noqa: ANN001
    """Carry out the plan on the page. Returns problems that came up."""
    problems: list[str] = []
    for action in actions:
        locator = page.locator(f'[data-sj-idx="{action.idx}"]').first
        try:
            if action.kind == "fill" and action.combobox:
                # Type-ahead lists only open on real key presses. Characters only: no Enter.
                locator.fill("")
                locator.press_sequentially(action.value, delay=40)
                if choose_combobox_option(page, locator, action.value) is None:
                    problems.append(f"{action.label}: typed '{action.value}', pick the matching "
                                    "option from the list yourself")
            elif action.kind == "fill":
                locator.fill(action.value)
            elif action.kind == "select":
                locator.select_option(label=action.value)
            elif action.kind == "check":
                safe_check(locator)
            elif action.kind == "upload":
                locator.set_input_files(action.value)
            css = REVIEW_CLASS if action.review else FILLED_CLASS
            if action.kind != "upload":
                locator.evaluate("(el, cls) => el.classList.add(cls)", css)
        except ForbiddenClick as exc:
            problems.append(f"{action.label}: {exc}, left for you")
        except Exception as exc:  # noqa: BLE001 - one odd field must not stop the rest
            problems.append(f"{action.label}: could not fill ({type(exc).__name__})")
    return problems


def fill_page(page, book: AnswerBook) -> dict[str, Any]:  # noqa: ANN001
    """Fill every frame of the current page. Never clicks a button, never presses Enter."""
    page.route("**/*", _guard_submission)
    try:
        report: dict[str, Any] = {"filled": [], "review": [], "needs_you": [], "problems": []}
        for frame in page.frames:
            try:
                fields = collect_fields(frame)
            except Exception:  # noqa: BLE001 - cross-origin or detached frame
                continue
            if not fields:
                continue
            frame.add_style_tag(content=HIGHLIGHT_CSS)
            actions, needs = plan_actions(fields, book)
            report["problems"] += apply_actions(frame, actions)
            report["filled"] += [f"{a.label} = {a.value if a.kind != 'upload' else Path(a.value).name}"
                                 for a in actions if not a.review]
            report["review"] += [a.label for a in actions if a.review]
            report["needs_you"] += needs
        return report
    finally:
        page.unroute("**/*", _guard_submission)


# ---------------------------------------------------------------------- entry ---


def build_answer_book(lead: Lead, job: Job, profile: Profile) -> AnswerBook:
    from .drafting import tex_to_text

    draft = loads(lead.draft_json, {}) if lead.draft_json else {}
    cover_pdf = Path(lead.cover_letter_pdf) if lead.cover_letter_pdf else None
    cover_text = None
    if lead.draft_dir and (Path(lead.draft_dir) / "cover_letter.tex").exists():
        cover_text = tex_to_text((Path(lead.draft_dir) / "cover_letter.tex").read_text())
        cover_text = "\n".join(line for line in cover_text.splitlines()
                               if not re.match(r"^\s*(\+\d|github|linkedin|[\w.]+@)", line))
    vars_ = {"company": draft.get("company") or job.company_name,
             "role": draft.get("role") or job.title,
             "city": draft.get("city") or job.location.split(",")[0],
             "hook": draft.get("hook") or ""}
    return AnswerBook(profile=profile, region=job.region, cv_path=profile.cv_for(job.region),
                      cover_pdf=cover_pdf, cover_text=cover_text, vars=vars_)


def print_report(report: dict[str, Any], out=print) -> None:  # noqa: ANN001
    out(f"Filled {len(report['filled'])} field(s):")
    for item in report["filled"]:
        out(f"  - {item}")
    if report["review"]:
        out("Drafted text to review (yellow):")
        for item in report["review"]:
            out(f"  - {item}")
    if report["needs_you"]:
        out("Needs your input:")
        for item in dict.fromkeys(report["needs_you"]):
            out(f"  - {item}")
    for item in report["problems"]:
        out(f"  ! {item}")


def run_prefill(lead_id: int, settings: Settings, profile: Profile, *,
                interactive: bool | None = None, out=print) -> dict[str, Any]:  # noqa: ANN001
    from playwright.sync_api import sync_playwright

    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            raise RuntimeError(f"no lead with id {lead_id}")
        job = session.get(Job, lead.job_id)
        company = session.get(Company, job.company_id)
        session.expunge_all()

    url, ats = form_url(job, company)
    book = build_answer_book(lead, job, profile)
    if book.cv_path is None or not book.cv_path.exists():
        out(f"Warning: no CV file for {job.region} (profile.yaml cv.{job.region}).")
    interactive = sys.stdin.isatty() if interactive is None else interactive
    settings.browser_dir.mkdir(parents=True, exist_ok=True)
    folder = settings.leads_dir / str(lead_id)
    folder.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(settings.browser_dir), headless=False, viewport=None,
            args=["--start-maximized"])
        page = context.pages[0] if context.pages else context.new_page()
        out(f"Opening {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001 - busy pages never go idle; fill what is there
            pass
        ats = detect_ats(page.url, page.content()) if ats == "unknown" else ats
        out(f"ATS: {ats}")
        if ats == "workday" or LOGIN_HINT.search(page.url):
            out("This site needs you to click Apply and sign in yourself. sponsorjobs never "
                "signs in for you. Once the form is on screen, press Enter here.")
        report = fill_page(page, book)
        report.update({"lead_id": lead_id, "url": url, "ats": ats, "at": utcnow().isoformat()})
        print_report(report, out)
        (folder / "prefill_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        with session_scope(settings) as session:
            row = session.get(Lead, lead_id)
            if row.status in ("new", "drafted"):
                row.status = "prefilled"
            row.updated_at = utcnow()
            session.add(row)

        out("Ready for review")
        out("Check every field, attach anything listed above, then click Submit yourself.")
        if interactive:
            out("Press Enter to fill the page you are on again (next step of a multi-step "
                "form, or after you signed in). Type q and Enter to stop filling.")
            while True:
                try:
                    line = input()
                except (EOFError, KeyboardInterrupt):
                    break
                if line.strip().lower() == "q" or not context.pages:
                    break
                page = context.pages[-1]
                again = fill_page(page, book)
                print_report(again, out)
                out("Ready for review")
        out("The browser stays open. Close its window when you are done.")
        try:
            context.wait_for_event("close", timeout=0)
        except KeyboardInterrupt:
            pass
    return report

