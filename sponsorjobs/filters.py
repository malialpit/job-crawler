"""Relevance: is this posting in a target region, for a target role, and open to me?

classify() is the single gate between "a source returned it" and "it is stored".
It never touches the network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Settings
from .textutil import fold

# ------------------------------------------------------------------ titles ---

_GENDER_MARKERS = re.compile(
    r"\((?:[mfwdxh]\s*[/|]\s*){1,3}[mfwdxh]\)|\(all genders?\)|\(gn\)|\bm/f/d\b|\bm/w/d\b"
    r"|\bf/m/d\b|\bf/m/x\b|\bm/f/x\b", re.I)
_TITLE_SYNONYMS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bbusiness develop\w*"), "bizdev"),      # before developer -> engineer
    (re.compile(r"\bsr\b\.?"), "senior"),
    (re.compile(r"\bjr\b\.?"), "junior"),
    (re.compile(r"\bml\b"), "machine learning"),
    (re.compile(r"\bback[\s-]end\b"), "backend"),
    (re.compile(r"\bgen(?:erative)?[\s-]?ai\b"), "ai"),
    (re.compile(r"\ba\.i\.?(?=\s|$)"), "ai"),
    (re.compile(r"\bartificial intelligence\b"), "ai"),
    (re.compile(r"\bllms\b"), "llm"),
    (re.compile(r"\bdevelopers?\b"), "engineer"),
    (re.compile(r"\bengineers\b"), "engineer"),
    (re.compile(r"\bsolution\b"), "solutions"),
    (re.compile(r"\bforward[\s-]deployed\b"), "forward deployed"),
]
_NON_WORD = re.compile(r"[^a-z0-9+#]+")


def norm_title(title: str) -> str:
    """Lowercase title with spelling variants unified, used for matching and dedupe.

    >>> norm_title("Sr. Back-End Developer (m/f/d) - Python")
    'senior backend engineer python'
    """
    text = _GENDER_MARKERS.sub(" ", fold(title))
    for pattern, replacement in _TITLE_SYNONYMS:
        text = pattern.sub(replacement, text)
    return " ".join(_NON_WORD.sub(" ", text).split())


def match_title(title: str, description: str, targets: list[str]) -> str | None:
    """The first configured title whose words all appear in the job title.

    "python" in a target may come from the description instead ("Backend Engineer"
    whose text asks for Python matches "backend engineer python").
    """
    tokens = set(norm_title(title).split())
    body: str | None = None
    for target in targets:
        wanted = norm_title(target).split()
        missing = [w for w in wanted if w not in tokens]
        if not missing:
            return target
        if missing == ["python"]:
            body = body if body is not None else fold(description)
            if re.search(r"\bpython\b", body):
                return target
    return None


# ----------------------------------------------------------------- regions ---

_SPLIT_LOCATIONS = re.compile(r"\s*(?:;|\||\n|/| or | and | & )\s*")
_CODE_TAIL = re.compile(r",\s*([A-Z]{2,3})\s*$")
_OTHER_COUNTRY = re.compile(
    r"\b(united states|usa|u\.s\.a?\.?|canada|united kingdom|uk|australia|india|ireland"
    r"|new york|ohio|texas|ontario|connecticut|wisconsin|new hampshire|georgia)\b", re.I)


def _word(needle: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(fold(needle)) + r"(?![a-z0-9])")


class RegionDetector:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._codes: dict[str, str] = {}
        self._names: dict[str, list[re.Pattern[str]]] = {}
        self._cities: dict[str, list[re.Pattern[str]]] = {}
        for region, cfg in settings.regions.items():
            for code in cfg.country_codes:
                self._codes[code.upper()] = region
            self._names[region] = [_word(n) for n in [cfg.country, *cfg.names]]
            self._cities[region] = [_word(c) for c in cfg.cities]

    def detect(self, location: str | None, country_code: str | None = None) -> list[str]:
        """Target regions named by a location, highest weight first."""
        found: set[str] = set()
        if country_code and country_code.upper() in self._codes:
            found.add(self._codes[country_code.upper()])
        for part in _SPLIT_LOCATIONS.split(location or ""):
            part = part.strip()
            if not part:
                continue
            folded = fold(part)
            named = [r for r, patterns in self._names.items()
                     if any(p.search(folded) for p in patterns)]
            found.update(named)
            if named:
                continue
            tail = _CODE_TAIL.search(part)
            if tail:
                # "Berlin, DE" is Germany; "Wilmington, DE" is Delaware. A two-letter
                # code only counts next to one of that region's own cities.
                region = self._codes.get(tail.group(1))
                if region and any(p.search(folded) for p in self._cities[region]):
                    found.add(region)
                continue                      # ", NY" / ", CT": some other place
            if _OTHER_COUNTRY.search(part):
                continue                      # "Berlin, Connecticut"
            for region, patterns in self._cities.items():
                if any(p.search(folded) for p in patterns):
                    found.add(region)
        return sorted(found, key=lambda r: -self.settings.region_weight(r))


# ---------------------------------------------------------------- language ---

_STOPWORDS = {
    "en": {"the", "and", "you", "with", "our", "for", "are", "will", "your", "that", "this",
           "have", "from", "we", "of", "to", "is", "as", "be", "an"},
    "nl": {"de", "het", "een", "en", "van", "je", "jij", "wij", "voor", "met", "zijn", "naar",
           "ons", "onze", "bij", "aan", "ook", "als", "dat", "die", "niet", "jouw", "wat",
           "werk", "bent", "jou", "om", "te", "door", "maar", "meer", "ben"},
    "de": {"und", "der", "die", "das", "wir", "sie", "mit", "fur", "ist", "ein", "eine",
           "du", "dein", "deine", "zu", "von", "auf", "bei", "auch", "nicht", "unser",
           "unsere", "sind", "im", "den", "dem", "des", "oder", "wie", "sowie", "uns"},
}
_TOKENS = re.compile(r"[a-z]+")


def detect_language(text: str) -> str | None:
    """'en', 'nl' or 'de' when the text is clearly in one of them, else None."""
    tokens = _TOKENS.findall(fold(text))[:600]
    if len(tokens) < 40:
        return None
    counts = {lang: sum(1 for t in tokens if t in words) for lang, words in _STOPWORDS.items()}
    best = max(counts, key=counts.get)
    ranked = sorted(counts.values(), reverse=True)
    if ranked[0] < 0.08 * len(tokens) or ranked[0] < 1.4 * max(ranked[1], 1):
        return None
    return best


# ------------------------------------------------------------- exclusions ---

_TITLE_EXCLUDES = {
    "intern": r"\b(intern|interns|internship|stagiaire?|stageplek|afstudeer\w*|praktikum|praktikant(?:in)?)\b",
    "junior": r"\b(junior|graduate|trainee|traineeship|entry[\s-]level|apprentice(?:ship)?)\b",
    "working student": r"\b(working student|werkstudent(?:in)?|student)\b",
}
_SENTENCES = re.compile(r"(?<=[.!?;])\s+|\n+|\s+-\s+|\u2022")
# The sentence says the language is optional.
_SOFT = re.compile(
    r"\b(plus|bonus|nice to have|nice-to-have|advantage|advantageous|preferred|preferably"
    r"|beneficial|desirable|desired|optional|asset|is a pre|helpful|welcome|appreciated"
    r"|ideally|willing(?:ness)? to learn|basic|beginner|a1|a2|b1|von vorteil"
    r"|wunschenswert|kein muss|is een pre|not required|not a requirement|not necessary"
    r"|not mandatory|not needed|no need|do not need|don't need|isn't required"
    r"|or english|english or)\b"
    r"|\bno\s+(?:dutch|german|deutsch)\b", re.I)
# The sentence demands it. Checked close to the language word only.
_HARD = re.compile(
    r"\b(fluent|fluency|fluently|native|proficien\w+|required|requirement|must|mandatory"
    r"|essential|necessary|need(?:ed|s)?|excellent|strong|professional|business[\s-]level"
    r"|working proficiency|command of|c1|c2|b2|vloeiend|vereist|verplicht|beheers\w+"
    r"|fliessend|verhandlungssicher|sehr gute|gute|erforderlich|zwingend"
    r"|muttersprach\w+)\b", re.I)
# Words that show the language is meant as a language, not "our German customers".
_LANGUAGE_CONTEXT = re.compile(
    r"\b(fluent|fluency|fluently|proficien\w+|native|speak\w*|spoken|written|verbal"
    r"|command|knowledge|skills?|level|language|c1|c2|b2|english|kenntnisse|vloeiend"
    r"|beheers\w+|sprache|sprachkenntnisse|taal|taalvaardigheid)\b", re.I)
_NEAR = 45
_LANGUAGE_RULES = {
    "dutch required": {
        "words": re.compile(r"\b(dutch|nederlandse?|nederlandstalig\w*|niederlandisch)\b", re.I),
        # these words only ever mean the language
        "always": re.compile(r"\b(nederlandstalig\w*|dutch[\s-]speaking)\b", re.I),
        "language": "nl",
        "label": "Dutch",
    },
    "german required (c1)": {
        "words": re.compile(r"\b(german|deutsch|deutsche|deutschkenntnisse|duits|duitse)\b", re.I),
        "always": re.compile(r"\b(deutschkenntnisse|german[\s-]speaking)\b", re.I),
        "language": "de",
        "label": "German",
    },
}
_NO_SPONSORSHIP = re.compile(
    r"(?:not|unable to|cannot|can't|can not|do not|don't|won't|will not|does not|doesn't"
    r"|no longer|are not able to|is not able to)\s+(?:\w+\s+){0,3}?"
    r"(?:offer|provide|support|sponsor|arrange|assist|consider)\w*\s+(?:\w+\s+){0,5}?"
    r"(?:visa|visas|sponsorship|work permit|work permits|relocation)"
    r"|\bno\s+(?:visa\s+)?sponsorship\b"
    r"|\bsponsorship\s+is\s+not\s+(?:available|offered|provided|possible)"
    r"|\bwithout\s+(?:the\s+)?(?:need\s+for\s+)?(?:visa\s+|employer\s+)?sponsorship\b"
    r"|\bmust\s+(?:already\s+)?(?:have|hold|possess|be in possession of)\s+(?:\w+\s+){0,4}?"
    r"(?:right to work|work permit|work authori[sz]ation|working permit|work visa)"
    r"|\b(?:valid|existing)\s+(?:eu\s+)?(?:work permit|work authori[sz]ation|right to work)\s+"
    r"(?:is\s+)?(?:required|needed|mandatory|essential)"
    r"|\b(?:already\s+)?(?:legally\s+)?(?:authori[sz]ed|eligible|entitled)\s+to\s+work\s+in\s+"
    r"(?:\w+\s+){0,4}?without\s+(?:\w+\s+){0,2}?sponsorship", re.I)


def _language_requirement(text: str, rule: dict) -> str | None:
    """A sentence that makes the language a hard requirement, or None."""
    for sentence in _SENTENCES.split(text):
        folded = fold(sentence)
        match = rule["words"].search(folded)
        if not match:
            continue
        if _SOFT.search(folded):
            continue
        near = folded[max(0, match.start() - _NEAR): match.end() + _NEAR]
        as_language = bool(rule["always"].search(folded) or _LANGUAGE_CONTEXT.search(near))
        if as_language and (_HARD.search(near) or rule["always"].search(folded)):
            return " ".join(sentence.split())[:140]
    return None


@dataclass
class Relevance:
    keep: bool
    region: str | None = None
    regions: list[str] = field(default_factory=list)
    matched_title: str | None = None
    reason: str = ""                          # why it was dropped, when keep is False
    sponsor_signals: list[str] = field(default_factory=list)
    language: str | None = None


class Classifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.regions = RegionDetector(settings)
        self._must = [(kw, re.compile(r"(?<![a-z0-9])" + re.escape(fold(kw)) + r"s?(?![a-z0-9])"))
                      for kw in settings.must_have_any]
        self._signals = [(kw, re.compile(r"(?<![a-z0-9])" + re.escape(fold(kw)) + r"(?![a-z0-9])"))
                         for kw in settings.sponsor_keywords]
        self._title_rules: list[tuple[str, re.Pattern[str]]] = []
        self._language_rules: list[tuple[str, dict]] = []
        self._no_sponsorship = False
        for entry in settings.exclude:
            key = fold(entry).strip()
            if key in _LANGUAGE_RULES:
                self._language_rules.append((entry, _LANGUAGE_RULES[key]))
            elif key in ("no sponsorship", "no visa sponsorship"):
                self._no_sponsorship = True
            elif key in _TITLE_EXCLUDES:
                self._title_rules.append((entry, re.compile(_TITLE_EXCLUDES[key], re.I)))
            else:
                self._title_rules.append(
                    (entry, re.compile(r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])")))

    def sponsor_signals(self, text: str) -> list[str]:
        folded = fold(text)
        return [kw for kw, pattern in self._signals if pattern.search(folded)]

    def classify(self, title: str, location: str, description: str,
                 country_code: str | None = None) -> Relevance:
        regions = self.regions.detect(location, country_code)
        if not regions:
            return Relevance(False, reason="outside NL, DE and AE")
        result = Relevance(True, region=regions[0], regions=regions)

        matched = match_title(title, description, self.settings.titles)
        if not matched:
            result.keep, result.reason = False, "title is not a target role"
            return result
        result.matched_title = matched

        folded_title = fold(title)
        for entry, pattern in self._title_rules:
            if pattern.search(folded_title):
                result.keep, result.reason = False, f"excluded: {entry} (title)"
                return result

        body = fold(f"{title}\n{description}")
        if self._must and not any(p.search(body) for _, p in self._must):
            result.keep, result.reason = False, "none of the must-have keywords"
            return result

        result.language = detect_language(description)
        for entry, rule in self._language_rules:
            if result.language == rule["language"]:
                result.keep = False
                result.reason = f"excluded: {entry} (posting is written in {rule['label']})"
                return result
            sentence = _language_requirement(description, rule)
            if sentence:
                result.keep = False
                result.reason = f"excluded: {entry} (\"{sentence}\")"
                return result

        if self._no_sponsorship:
            match = _NO_SPONSORSHIP.search(description)
            if match:
                snippet = " ".join(description[max(0, match.start() - 30): match.end() + 30].split())
                result.keep = False
                result.reason = f"excluded: no sponsorship (\"{snippet[:140]}\")"
                return result

        result.sponsor_signals = self.sponsor_signals(f"{title}\n{description}")
        return result
