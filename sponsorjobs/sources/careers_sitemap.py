"""Generic careers-site source: sitemap.xml plus JSON-LD JobPosting.

Used for seed companies whose ATS has no public API (Workday, iCIMS, Ashby, Recruitee,
custom sites). For each site:

  1. find sitemaps through robots.txt, falling back to /sitemap.xml
  2. follow a sitemap index into the job-like child sitemaps
  3. pick job detail URLs whose slug looks like a target role in a target place
  4. read each page's JSON-LD JobPosting; without JSON-LD, fall back to the page title,
     its labelled location and its main text

robots.txt is checked on every request (PoliteClient). Pages already stored are not
fetched again while they stay in the sitemap.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..db import utcnow
from ..http import BlockedHostError, RobotsDisallowed
from ..textutil import html_to_text, squash
from .base import CompanyBoard, FetchContext, JobPosting, parse_datetime
from .hints import UrlHinter
from .jsonld import find_job_postings, to_posting

SOURCE = "careers_sitemap"
MAX_CHILD_SITEMAPS = 4
SEEN_TTL_DAYS = 14                 # an irrelevant page is not fetched again for two weeks
_JOB_PATH = re.compile(
    r"/(jobs?|vacanc\w*|vacatures?|positions?|openings?|careers?|stellen\w*|o|"
    r"find-your-job|job-posting|join-us)(/|$)", re.I)
_GOOD_CHILD = re.compile(r"job|vacanc|vacature|career|position|posting|opening|stellen", re.I)
_BAD_CHILD = re.compile(r"blog|news|event|testimonial|story|stories|press|page|option|"
                        r"company|image|video|author|tag|category|post-sitemap", re.I)
_LOCATION_LABEL = re.compile(
    r"\b(?:location|locatie|standort|arbeitsort|werklocatie|office)s?\s*[:\-]\s*([^\n|]{3,80})",
    re.I)


# ----------------------------------------------------------------- sitemaps ---


def parse_sitemap(xml_text: str) -> tuple[list[str], list[tuple[str, str | None]]]:
    """(child sitemaps, [(page url, lastmod)]) from a sitemap or sitemap index."""
    soup = BeautifulSoup(xml_text, "xml")
    children = [loc.get_text(strip=True) for sm in soup.find_all("sitemap")
                for loc in sm.find_all("loc")[:1]]
    pages: list[tuple[str, str | None]] = []
    for node in soup.find_all("url"):
        loc = node.find("loc")
        if loc is None or not loc.get_text(strip=True):
            continue
        lastmod = node.find("lastmod")
        pages.append((loc.get_text(strip=True), lastmod.get_text(strip=True) if lastmod else None))
    return children, pages


def is_job_url(url: str, careers_url: str | None = None) -> bool:
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if not _JOB_PATH.search(path + "/") or parts.query:
        return False
    if careers_url and path == urlsplit(careers_url).path.rstrip("/"):
        return False
    segments = [s for s in path.split("/") if s]
    # A detail page has an id or sits a few levels deep; "/jobs" alone is the listing.
    return bool(re.search(r"\d{4,}|[a-z]\d{5,}|[0-9a-f]{8}-[0-9a-f]{4}", path)) or len(segments) >= 3


def _get(ctx: FetchContext, url: str):
    try:
        response = ctx.client.get(url)
    except (RobotsDisallowed, BlockedHostError):
        return None
    except Exception:  # noqa: BLE001 - one dead page must not stop the site
        return None
    return response if response.status_code == 200 else None


def collect_urls(ctx: FetchContext, site: CompanyBoard) -> tuple[list[tuple[str, str | None]], bool]:
    """All page URLs from the site's sitemaps. The flag says every sitemap was read."""
    assert site.careers_url
    parts = urlsplit(site.careers_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    queue = ctx.client.sitemaps(site.careers_url) or [origin + "/sitemap.xml"]
    seen: set[str] = set()
    pages: list[tuple[str, str | None]] = []
    complete = True
    children_read = 0
    while queue:
        url = queue.pop(0)
        if url in seen or url.endswith(".gz"):
            continue
        seen.add(url)
        response = _get(ctx, url)
        if response is None:
            complete = False
            continue
        children, found = parse_sitemap(response.text)
        pages.extend(found)
        wanted = [c for c in children if not _BAD_CHILD.search(urlsplit(c).path)]
        wanted.sort(key=lambda c: 0 if _GOOD_CHILD.search(c) else 1)
        for child in wanted:
            if children_read >= MAX_CHILD_SITEMAPS:
                complete = False
                break
            queue.append(child)
            children_read += 1
    return pages, complete and bool(pages)


# ---------------------------------------------------------------- job pages ---


def _places_in_url(url: str, hinter: UrlHinter | None) -> str:
    words = [w for w in re.split(r"[^a-z]+", urlsplit(url).path.lower()) if len(w) > 2]
    places = hinter.places if hinter else set()
    return ", ".join(dict.fromkeys(w.title() for w in words if w in places))


def fallback_posting(html_text: str, url: str, site: CompanyBoard,
                     hinter: UrlHinter | None = None) -> JobPosting | None:
    """A posting from a page without JSON-LD: title, labelled location, main text."""
    soup = BeautifulSoup(html_text, "lxml")
    meta_title = soup.find("meta", attrs={"property": "og:title"})
    h1 = soup.find("h1")
    title = squash(h1.get_text(" ", strip=True) if h1 else "") or \
        squash(meta_title.get("content", "") if meta_title else "")
    if not title:
        return None
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "form"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = html_to_text(str(main))
    labelled = _LOCATION_LABEL.search(text)
    # Prefer the page's own "Location:" line; otherwise the city the URL path names.
    location = labelled.group(1).strip() if labelled else _places_in_url(url, hinter)
    published = soup.find("meta", attrs={"property": "article:published_time"})
    return JobPosting(
        source=SOURCE, source_type="careers", external_id=url, company=site.company,
        title=title, location=location, url=url, apply_url=url, description=text[:20000],
        posted_at=parse_datetime(published.get("content")) if published else None,
        company_id=site.company_id, extra={"parsed": "html-fallback"},
    )


def parse_job_page(html_text: str, url: str, site: CompanyBoard,
                   hinter: UrlHinter | None = None) -> list[JobPosting]:
    items = find_job_postings(html_text)
    postings = [p for p in (to_posting(i, source=SOURCE, source_type="careers", page_url=url,
                                       company=site.company, company_id=site.company_id)
                            for i in items) if p is not None]
    for posting in postings:
        # The page URL is what we track; JSON-LD "url" sometimes points at an apply form.
        posting.extra["jsonld_url"] = posting.url
        posting.url = url
    if postings:
        return postings
    fallback = fallback_posting(html_text, url, site, hinter)
    return [fallback] if fallback else []


# --------------------------------------------------------------- seen cache ---


def _seen_path(ctx: FetchContext):
    return ctx.settings.cache_dir / "careers_sitemap_seen.json"


def _load_seen(ctx: FetchContext) -> dict[str, str]:
    path = _seen_path(ctx)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    cutoff = utcnow() - timedelta(days=SEEN_TTL_DAYS)
    return {u: t for u, t in data.items() if parse_datetime(t) and parse_datetime(t) > cutoff}


def _save_seen(ctx: FetchContext, seen: dict[str, str]) -> None:
    ctx.settings.cache_dir.mkdir(parents=True, exist_ok=True)
    _seen_path(ctx).write_text(json.dumps(seen, indent=0), encoding="utf-8")


# -------------------------------------------------------------------- fetch ---


def fetch_site(ctx: FetchContext, site: CompanyBoard, hinter: UrlHinter,
               seen: dict[str, str], budget: int) -> list[JobPosting]:
    pages, complete = collect_urls(ctx, site)
    job_urls = list(dict.fromkeys(u for u, _ in pages if is_job_url(u, site.careers_url)))
    ctx.count(SOURCE, len(job_urls))
    hints = [hinter.hint(u) for u in job_urls]
    candidates = sorted((h for h in hints if h.worth_fetching), key=lambda h: h.rank)

    postings: list[JobPosting] = []
    fetched = 0
    for hint in candidates:
        if hint.url in ctx.known_urls:
            ctx.still_listed.add(hint.url)
            continue
        if hint.url in seen:
            continue
        if fetched >= budget:
            complete = False
            break
        fetched += 1
        response = _get(ctx, hint.url)
        seen[hint.url] = utcnow().isoformat()
        if response is None:
            continue
        postings.extend(parse_job_page(response.text, hint.url, site, hinter))
    if complete:
        ctx.complete.add((SOURCE, site.company_id))
    return postings


def fetch(ctx: FetchContext) -> list[JobPosting]:
    cfg = ctx.settings.sources.get(SOURCE)
    budget = (cfg.max_pages if cfg and cfg.max_pages else 60)
    hinter = UrlHinter(ctx.settings)
    seen = _load_seen(ctx)
    postings: list[JobPosting] = []
    for site in ctx.careers_sites:
        if not site.careers_url:
            continue
        try:
            postings.extend(fetch_site(ctx, site, hinter, seen, budget))
        except Exception as exc:  # noqa: BLE001 - one site failing must not stop the rest
            ctx.warn(f"careers_sitemap {site.company}: {type(exc).__name__}: {exc}")
    _save_seen(ctx, seen)
    return postings
