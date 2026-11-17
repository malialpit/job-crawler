"""Find each company's applicant tracking system and board tokens.

Evidence, strongest first:

  1. The company's own careers site links to or embeds a board. The landing page rarely
     shows it, so up to two listing pages and two job detail pages are read as well:
     that is where the embedded application form (and so the token) lives.
  2. Guessing slugs from the company name and aliases, then probing the public
     Greenhouse, Lever and Workable endpoints. A hit only counts when the board
     identifies as the company: its name matches, and for short brands (IMC, ING, bol)
     it must also link back to the careers domain or share job ids with the careers
     site. A 200 alone proves nothing: Workable answers 200 with zero jobs for dead
     accounts, and Greenhouse keeps empty boards around.
  3. An ATS with no public API (Workday, iCIMS, ...) is recorded so the generic
     careers_sitemap source knows the company is not covered by an API source.

A company can have several boards (Xebia runs one per region); all verified boards with
open jobs are kept. Nothing here logs in anywhere, and every request goes through
PoliteClient.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlsplit

from .http import BlockedHostError, PoliteClient, RobotsDisallowed
from .sponsors.matcher import normalise_name, score_names

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{token}"
LEVER_API = {
    "global": "https://api.lever.co/v0/postings/{token}?mode=json&limit=5",
    "eu": "https://api.eu.lever.co/v0/postings/{token}?mode=json&limit=5",
}
WORKABLE_API = "https://apply.workable.com/api/v1/widget/accounts/{token}"

NAME_MATCH = 90
SHORT_BRAND = 5              # brands shorter than this need a second piece of evidence
MAX_LISTING_PAGES = 2
MAX_DETAIL_PAGES = 2
MAX_PAGE_BOARDS = 12         # tokens from one careers site that get confirmed
# Tried only when the careers site smells of Greenhouse but shows no token.
SLUG_SUFFIXES = ("global", "us", "eu", "nl", "inc", "hq", "careers", "jobs")
SLUG_PREFIXES = ("workat", "join")

# ATSes with a public JSON API that a source in this tool reads directly.
API_BACKED = ("greenhouse", "lever", "workable", "smartrecruiters")

# ATS fingerprints in careers-site HTML.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(
        r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?!embed\b)([A-Za-z0-9_]+)", re.I)),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_]+)", re.I)),
    ("greenhouse", re.compile(
        r"greenhouse\.io/embed/job_(?:board|app)(?:/js)?\?(?:[^\"'\s<>]*?&(?:amp;)?)?for=([A-Za-z0-9_]+)",
        re.I)),
    ("lever", re.compile(r"jobs\.(eu\.)?lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("lever", re.compile(r"api\.(eu\.)?lever\.co/v0/postings/([A-Za-z0-9_.-]+)", re.I)),
    ("smartrecruiters", re.compile(
        r"(?:jobs|careers)\.smartrecruiters\.com/(?!oneclick-ui|sr-jobs)([A-Za-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/(?!api/)([A-Za-z0-9_-]+)", re.I)),
    ("workable", re.compile(
        r"apply\.workable\.com/api/v\d/(?:widget/)?accounts/([A-Za-z0-9_-]+)", re.I)),
    ("workday", re.compile(
        r"([A-Za-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", re.I)),
    ("recruitee", re.compile(r"([A-Za-z0-9-]+)\.recruitee\.com", re.I)),
    ("personio", re.compile(r"([A-Za-z0-9-]+)\.jobs\.personio\.(?:de|com)", re.I)),
    ("teamtailor", re.compile(r"([A-Za-z0-9-]+)\.teamtailor\.com", re.I)),
    ("icims", re.compile(r"([A-Za-z0-9-]+)\.icims\.com", re.I)),
    ("successfactors", re.compile(r"([A-Za-z0-9-]+)\.successfactors\.(?:com|eu)", re.I)),
    ("jobvite", re.compile(r"jobs\.jobvite\.com/([A-Za-z0-9_-]+)", re.I)),
]
_JUNK_TOKENS = frozenset({
    "www", "api", "app", "apply", "jobs", "careers", "career", "static", "cdn", "assets",
    "embed", "help", "support", "docs", "js", "css", "images", "img", "fonts", "widget",
    "widgets", "job_board", "job_app", "v1", "boards", "postings", "login", "status",
    "blog", "scripts", "script", "media", "files", "public", "privacy", "terms",
})
_GREENHOUSE_HINT = re.compile(r"gh_jid|greenhouse", re.I)
_JOBS_LINK = re.compile(
    r"(jobs?|vacanc|openings?|open-positions|positions|opportunit|search|vacatures|werken"
    r"|careers?/)", re.I)
_LISTING_PAGE = re.compile(
    r"^(open-?positions?|openings?|all-jobs|jobs?|vacanc\w*|vacatures|search(-jobs|-careers)?"
    r"|opportunit\w*|positions?|find-your-job)$")
_HREF = re.compile(r"""href\s*=\s*["']([^"'#]+)["']""", re.I)
_LONG_ID = re.compile(r"(?<!\d)(\d{6,})(?!\d)")
_ASSET = re.compile(r"\.(pdf|png|jpe?g|gif|svg|css|js|xml|ico|woff2?|webp|mp4|json)$", re.I)


@dataclass
class Evidence:
    ats: str
    token: str
    extra: dict = field(default_factory=dict)
    where: str = ""


@dataclass
class Board:
    ats: str
    token: str
    extra: dict = field(default_factory=dict)
    jobs: int | None = None
    verified: bool = False
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Discovery:
    boards: list[Board] = field(default_factory=list)   # API-backed, best first
    other: list[Evidence] = field(default_factory=list) # ATSes without a public API
    note: str = ""

    @property
    def primary(self) -> Board | None:
        verified = [b for b in self.boards if b.verified]
        return verified[0] if verified else None

    @property
    def ats(self) -> str | None:
        if self.primary:
            return self.primary.ats
        return self.other[0].ats if self.other else None

    @property
    def token(self) -> str | None:
        if self.primary:
            return self.primary.token
        return self.other[0].token if self.other else None

    @property
    def found(self) -> bool:
        return self.primary is not None


def slug_candidates(name: str, aliases: list[str] | None = None) -> list[str]:
    """Plausible board tokens for a company name.

    >>> slug_candidates("Flow Traders")
    ['flowtraders', 'flow-traders']
    >>> slug_candidates("Booking.com")
    ['bookingcom', 'booking-com', 'booking']
    """
    out: list[str] = []
    for raw in [name, *(aliases or [])]:
        lowered = raw.lower().replace("&", "and")
        with_tld = re.sub(r"[^a-z0-9]+", " ", lowered).split()
        without_tld = normalise_name(raw).split()
        for tokens in (with_tld, without_tld):
            if not tokens:
                continue
            for slug in ("".join(tokens), "-".join(tokens)):
                if len(slug) >= 2 and slug not in out:
                    out.append(slug)
    return out


def extended_slugs(name: str, aliases: list[str] | None = None) -> list[str]:
    """Suffix and prefix variants: realtimeboard -> realtimeboardglobal, workatbackbase."""
    bases = [s for s in slug_candidates(name, aliases) if "-" not in s]
    out: list[str] = []
    for base in bases:
        for suffix in SLUG_SUFFIXES:
            out.append(base + suffix)
        for prefix in SLUG_PREFIXES:
            out.append(prefix + base)
    return list(dict.fromkeys(out))


def scan_html(html_text: str, where: str = "") -> list[Evidence]:
    """Every ATS fingerprint in a page, in order of appearance, without duplicates."""
    hits: list[tuple[int, Evidence]] = []
    for ats, pattern in _PATTERNS:
        for match in pattern.finditer(html_text):
            groups = match.groups()
            extra: dict = {}
            if ats == "lever":
                token = groups[1]
                extra = {"lever_region": "eu" if groups[0] else "global"}
            elif ats == "workday":
                token = groups[0]
                extra = {"workday_host": f"{groups[0]}.{groups[1]}.myworkdayjobs.com",
                         "workday_site": groups[2]}
            else:
                token = groups[0]
            token = token.strip(".-_")
            if not token or token.lower() in _JUNK_TOKENS:
                continue
            hits.append((match.start(), Evidence(ats, token, extra, where)))
    found: list[Evidence] = []
    seen: set[tuple[str, str]] = set()
    for _, evidence in sorted(hits, key=lambda h: h[0]):
        key = (evidence.ats, evidence.token.lower())
        if key not in seen:
            seen.add(key)
            found.append(evidence)
    return found


def registrable(host: str | None) -> str:
    """Last two labels of a host: good enough to compare a company's own domains."""
    if not host:
        return ""
    parts = host.lower().split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _safe_get(client: PoliteClient, url: str):
    try:
        return client.get(url)
    except (RobotsDisallowed, BlockedHostError):
        return None
    except Exception:  # noqa: BLE001 - a dead careers page must not stop discovery
        return None


def _names_match(board_name: str, names: list[str]) -> int:
    return max((score_names(board_name, n) for n in names if n), default=0)


def _is_short_brand(names: list[str]) -> bool:
    return len(normalise_name(names[0]).replace(" ", "")) < SHORT_BRAND


# ----------------------------------------------------------------- probes ---


def probe_greenhouse(client: PoliteClient, token: str) -> dict | None:
    """Board name, job count, job ids and the domains its job links point at."""
    response = _safe_get(client, GREENHOUSE_API.format(token=token))
    if response is None or response.status_code != 200:
        return None
    try:
        board = response.json()
    except ValueError:
        return None
    if not isinstance(board, dict) or "name" not in board:
        return None
    jobs: list[dict] = []
    jobs_response = _safe_get(client, GREENHOUSE_API.format(token=token) + "/jobs")
    if jobs_response is not None and jobs_response.status_code == 200:
        try:
            jobs = jobs_response.json().get("jobs", [])
        except ValueError:
            jobs = []
    hosts = {registrable(urlsplit(j.get("absolute_url", "")).hostname) for j in jobs}
    hosts.discard("")
    return {"name": (board.get("name") or "").strip(), "jobs": len(jobs), "hosts": hosts,
            "ids": {str(j.get("id")) for j in jobs}}


def probe_lever(client: PoliteClient, token: str) -> dict | None:
    for region, template in LEVER_API.items():
        response = _safe_get(client, template.format(token=token))
        if response is None or response.status_code != 200:
            continue
        try:
            postings = response.json()
        except ValueError:
            continue
        if isinstance(postings, list) and postings:
            return {"region": region, "jobs": len(postings)}
    return None


def probe_workable(client: PoliteClient, token: str) -> dict | None:
    response = _safe_get(client, WORKABLE_API.format(token=token))
    if response is None or response.status_code != 200:
        return None
    try:
        account = response.json()
    except ValueError:
        return None
    jobs = account.get("jobs") or []
    if not jobs:
        return None                     # dormant account: answers 200 with nothing in it
    return {"name": (account.get("name") or "").strip(), "jobs": len(jobs)}


# ----------------------------------------------------------- careers site ---


@dataclass
class SiteScan:
    evidence: list[Evidence] = field(default_factory=list)
    job_ids: set[str] = field(default_factory=set)
    greenhouse_hint: bool = False
    pages: int = 0
    note: str = ""
    final_url: str | None = None


def _is_detail(path: str) -> bool:
    segments = [s for s in path.split("/") if s]
    return bool(_LONG_ID.search(path)) or len(segments) >= 4


def _job_links(html_text: str, base_url: str) -> tuple[list[str], list[str]]:
    """Same-site job links on a page, split into (listing pages, detail pages)."""
    host = registrable(urlsplit(base_url).hostname)
    listing: list[str] = []
    detail: list[str] = []
    for href in _HREF.findall(html_text):
        target = urljoin(base_url, href.strip())
        parts = urlsplit(target)
        if parts.scheme not in ("http", "https") or registrable(parts.hostname) != host:
            continue
        if _ASSET.search(parts.path) or not _JOBS_LINK.search(parts.path):
            continue
        clean = target.split("#")[0]
        if clean.rstrip("/") == base_url.rstrip("/"):
            continue
        bucket = detail if _is_detail(parts.path) else listing
        if clean not in bucket:
            bucket.append(clean)
    listing.sort(key=_listing_rank)
    return listing, detail


def _listing_rank(url: str) -> tuple[int, int]:
    """Pages that list jobs ("/open-positions", "/jobs") before "/careers/teams"."""
    segments = [s for s in urlsplit(url).path.lower().split("/") if s]
    last = segments[-1] if segments else ""
    return (0 if _LISTING_PAGE.search(last) else 1, len(url))


def scan_careers_site(client: PoliteClient, careers_url: str) -> SiteScan:
    """Read the careers landing page, then a few listing and job detail pages."""
    scan = SiteScan()
    response = _safe_get(client, careers_url)
    if response is None:
        scan.note = "careers page not fetched (robots.txt or network)"
        return scan
    if response.status_code != 200:
        scan.note = f"careers page answered {response.status_code}"
        return scan
    scan.final_url = str(response.url)
    seen_pages = {scan.final_url.rstrip("/")}

    def absorb(html_text: str, url: str) -> None:
        scan.pages += 1
        scan.greenhouse_hint = scan.greenhouse_hint or bool(_GREENHOUSE_HINT.search(html_text))
        known = {(e.ats, e.token.lower()) for e in scan.evidence}
        for item in scan_html(html_text + " " + url, where=url):
            if (item.ats, item.token.lower()) not in known:
                scan.evidence.append(item)
                known.add((item.ats, item.token.lower()))
        for href in _HREF.findall(html_text):
            scan.job_ids.update(_LONG_ID.findall(href))

    def has_api_board() -> bool:
        return any(e.ats in API_BACKED for e in scan.evidence)

    absorb(response.text, scan.final_url)
    listing, detail = _job_links(response.text, scan.final_url)

    if not has_api_board():
        for target in listing[:MAX_LISTING_PAGES]:
            if target.rstrip("/") in seen_pages:
                continue
            seen_pages.add(target.rstrip("/"))
            page = _safe_get(client, target)
            if page is None or page.status_code != 200:
                continue
            absorb(page.text, str(page.url))
            more_listing, more_detail = _job_links(page.text, str(page.url))
            detail.extend(d for d in more_detail if d not in detail)
            if has_api_board():
                break
    if not has_api_board():
        for target in detail[:MAX_DETAIL_PAGES]:
            if target.rstrip("/") in seen_pages:
                continue
            seen_pages.add(target.rstrip("/"))
            page = _safe_get(client, target)
            if page is None or page.status_code != 200:
                continue
            absorb(page.text, str(page.url))
            if has_api_board():
                break
    scan.note = (f"read {scan.pages} careers page(s)" if scan.evidence
                 else f"no ATS fingerprint on {scan.pages} careers page(s)")
    return scan


# -------------------------------------------------------------- discovery ---


def _confirm_page_board(client: PoliteClient, evidence: Evidence) -> Board | None:
    """Confirm a token found on the company's own site against the public API."""
    where = evidence.where
    if evidence.ats == "greenhouse":
        board = probe_greenhouse(client, evidence.token)
        if board:
            return Board("greenhouse", evidence.token, {"board_name": board["name"]},
                         board["jobs"], board["jobs"] > 0,
                         f"token on careers site ({where}); board '{board['name']}' "
                         f"with {board['jobs']} jobs")
    elif evidence.ats == "lever":
        board = probe_lever(client, evidence.token)
        if board:
            return Board("lever", evidence.token, {"lever_region": board["region"]},
                         board["jobs"], True,
                         f"token on careers site ({where}); Lever {board['region']} instance")
    elif evidence.ats == "workable":
        board = probe_workable(client, evidence.token)
        if board:
            return Board("workable", evidence.token, {"board_name": board["name"]},
                         board["jobs"], True,
                         f"token on careers site ({where}); {board['jobs']} jobs")
    elif evidence.ats == "smartrecruiters":
        # Not probed: api.smartrecruiters.com disallows robots. The link is the evidence.
        return Board("smartrecruiters", evidence.token, {}, None, True,
                     f"link on careers site ({where}); API not probed (robots.txt)")
    return None


def _judge_greenhouse(slug: str, board: dict, names: list[str], careers_domain: str,
                      page_job_ids: set[str]) -> Board | None:
    """Decide whether a guessed Greenhouse board really is this company's."""
    name_score = _names_match(board["name"], names)
    if name_score < NAME_MATCH:
        return None
    links_home = bool(careers_domain) and careers_domain in board["hosts"]
    shares_ids = bool(page_job_ids & board["ids"])
    reasons = [f"board name '{board['name']}' matches ({name_score})"]
    if links_home:
        reasons.append(f"its jobs link to {careers_domain}")
    if shares_ids:
        reasons.append("job ids match the careers site")
    second_signal = links_home or shares_ids
    if _is_short_brand(names) and not second_signal:
        return Board("greenhouse", slug, {"board_name": board["name"]}, board["jobs"], False,
                     f"probed slug '{slug}': name matches but the brand is short and "
                     "nothing ties the board to the careers site")
    if board["jobs"] == 0:
        return Board("greenhouse", slug, {"board_name": board["name"]}, 0, False,
                     f"probed slug '{slug}': {'; '.join(reasons)}, but the board is empty")
    return Board("greenhouse", slug, {"board_name": board["name"]}, board["jobs"], True,
                 f"probed slug '{slug}': {'; '.join(reasons)}; {board['jobs']} jobs")


def _probe_by_name(client: PoliteClient, names: list[str], careers_domain: str,
                   scan: SiteScan) -> list[Board]:
    boards: list[Board] = []
    greenhouse_seen = scan.greenhouse_hint

    for slug in slug_candidates(names[0], names[1:]):
        board = probe_greenhouse(client, slug)
        if board:
            greenhouse_seen = True
            judged = _judge_greenhouse(slug, board, names, careers_domain, scan.job_ids)
            if judged:
                boards.append(judged)
                if judged.verified:
                    return boards
        lever = probe_lever(client, slug)
        if lever and not _is_short_brand(names) and len(slug) >= 6:
            # Lever boards carry no company name, so only a long exact slug is accepted,
            # and it stays unverified until a careers page confirms it.
            boards.append(Board("lever", slug, {"lever_region": lever["region"]},
                                lever["jobs"], False,
                                f"probed slug '{slug}' on Lever {lever['region']}; Lever "
                                "exposes no board name to cross-check"))
        workable = probe_workable(client, slug)
        if (workable and not _is_short_brand(names)
                and _names_match(workable["name"], names) >= NAME_MATCH):
            boards.append(Board("workable", slug, {"board_name": workable["name"]},
                                workable["jobs"], True,
                                f"probed slug '{slug}': account '{workable['name']}' "
                                f"with {workable['jobs']} jobs"))
            return boards

    if greenhouse_seen:
        # The site uses Greenhouse but hides the token: try the usual decorations.
        for slug in extended_slugs(names[0], names[1:]):
            board = probe_greenhouse(client, slug)
            if not board:
                continue
            judged = _judge_greenhouse(slug, board, names, careers_domain, scan.job_ids)
            if judged:
                boards.append(judged)
                if judged.verified:
                    break
    return boards


def discover(client: PoliteClient, name: str, aliases: list[str] | None = None,
             careers_url: str | None = None) -> Discovery:
    """Work out which ATS a company uses and its board token(s)."""
    names = [name, *(aliases or [])]
    scan = SiteScan(note="no careers URL configured")
    if careers_url:
        scan = scan_careers_site(client, careers_url)
    careers_domain = registrable(urlsplit(scan.final_url or careers_url or "").hostname)

    boards: list[Board] = []
    # 1. Boards the company links to itself.
    page_tokens = [e for e in scan.evidence if e.ats in API_BACKED][:MAX_PAGE_BOARDS]
    for evidence in page_tokens:
        confirmed = _confirm_page_board(client, evidence)
        if confirmed:
            boards.append(confirmed)

    # 2. Slug probing, when the site itself gave no usable board.
    if not any(b.verified for b in boards):
        boards.extend(_probe_by_name(client, names, careers_domain, scan))

    boards.sort(key=lambda b: (not b.verified, -(b.jobs or 0)))
    other = [e for e in scan.evidence if e.ats not in API_BACKED]
    discovery = Discovery(boards=boards, other=other)

    if discovery.primary:
        extra = len([b for b in boards if b.verified]) - 1
        discovery.note = discovery.primary.note + (f" (+{extra} more board(s))" if extra else "")
    elif boards:
        discovery.note = "unverified: " + boards[0].note
    elif other:
        discovery.note = (f"{other[0].ats} link on careers site ({other[0].where}); no "
                          "public API, covered by careers_sitemap")
    else:
        discovery.note = (f"not found: {scan.note}; no board answered to "
                          f"{', '.join(slug_candidates(name, aliases)[:4])}")
    return discovery
