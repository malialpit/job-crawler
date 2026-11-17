"""The only door to the network for job and register data.

Every request made by a source goes through PoliteClient, which enforces the
compliance rules in one place:

  * LinkedIn, Indeed and Glassdoor are refused outright, including as redirect targets.
  * robots.txt is fetched once per host and obeyed (wildcards and Crawl-delay included).
  * At most one request per second per host, slower if the host asks for it.
  * A User-Agent that names the tool and carries the owner's contact email.
"""

from __future__ import annotations

import time
from collections import Counter
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from protego import Protego

from .config import Settings, get_settings, user_agent

ROBOTS_AGENT = "sponsorjobs"
BLOCKED_LABELS = frozenset({"linkedin", "indeed", "glassdoor"})
BLOCKED_HOSTS = ("lnkd.in", "licdn.com")
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_REDIRECTS = 5
MAX_RETRY_WAIT = 30.0


class BlockedHostError(RuntimeError):
    """The URL points at a site this tool must never touch."""


class RobotsDisallowed(RuntimeError):
    """robots.txt for the host does not allow this path."""


def is_blocked_host(host: str | None) -> bool:
    if not host:
        return False
    host = host.lower().strip(".")
    if any(label in BLOCKED_LABELS for label in host.split(".")):
        return True
    return any(host == h or host.endswith("." + h) for h in BLOCKED_HOSTS)


def is_blocked_url(url: str | None) -> bool:
    if not url:
        return False
    return is_blocked_host(urlsplit(url).hostname)


class _AllowAll:
    def can_fetch(self, url: str, agent: str) -> bool:
        return True

    def crawl_delay(self, agent: str) -> float | None:
        return None


class _DenyAll(_AllowAll):
    def can_fetch(self, url: str, agent: str) -> bool:
        return False


class PoliteClient:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        agent: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings or get_settings()
        self.user_agent = agent or user_agent()
        self._sleep = sleep
        self._clock = clock
        self._last_request: dict[str, float] = {}
        self._robots: dict[str, Any] = {}
        self.requests_by_host: Counter[str] = Counter()
        self._client = httpx.Client(
            transport=transport,
            timeout=self.settings.http.timeout_seconds,
            follow_redirects=False,  # redirects are followed by hand so each hop is checked
            headers={
                "User-Agent": self.user_agent,
                "Accept-Language": "en-GB,en;q=0.9",
            },
        )

    # ------------------------------------------------------------ public ---
    def get(self, url: str, *, robots: bool = True, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, robots=robots, **kwargs)

    def post(self, url: str, *, robots: bool = True, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, robots=robots, **kwargs)

    def request(self, method: str, url: str, *, robots: bool = True,
                **kwargs: Any) -> httpx.Response:
        """Send a request, following redirects one checked hop at a time.

        robots stays True for every source that ships enabled. The one caller that
        passes False is the SmartRecruiters source, which is off by default and only
        runs when the owner switches it on in config.yaml (see README, Compliance).
        """
        for _ in range(MAX_REDIRECTS + 1):
            self._check(url, robots=robots)
            response = self._send(method, url, **kwargs)
            if response.is_redirect and response.headers.get("location"):
                url = urljoin(url, response.headers["location"])
                if response.status_code in (301, 302, 303):
                    method = "GET"
                    for key in ("json", "data", "content"):
                        kwargs.pop(key, None)
                continue
            return response
        raise httpx.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects for {url}")

    def allowed(self, url: str) -> bool:
        """True when the URL is not blocked and robots.txt permits it."""
        try:
            self._check(url, robots=True)
        except (BlockedHostError, RobotsDisallowed):
            return False
        return True

    def sitemaps(self, url: str) -> list[str]:
        """Sitemap URLs that the host's robots.txt advertises."""
        try:
            rules = self._rules(url)
        except Exception:  # noqa: BLE001 - no robots.txt means no advertised sitemaps
            return []
        return [u for u in getattr(rules, "sitemaps", []) or [] if not is_blocked_url(u)]

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "PoliteClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----------------------------------------------------------- internals ---
    def _check(self, url: str, *, robots: bool) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"not an http(s) URL: {url}")
        if is_blocked_host(parts.hostname):
            raise BlockedHostError(
                f"{parts.hostname} is on the never-touch list (LinkedIn, Indeed, Glassdoor)")
        if robots and not self._rules(url).can_fetch(url, ROBOTS_AGENT):
            raise RobotsDisallowed(f"robots.txt disallows {url}")

    def _origin(self, url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}"

    def _rules(self, url: str) -> Any:
        origin = self._origin(url)
        if origin not in self._robots:
            self._robots[origin] = self._load_robots(origin)
        return self._robots[origin]

    def _load_robots(self, origin: str) -> Any:
        robots_url = origin + "/robots.txt"
        try:
            response = self._send("GET", robots_url)
            hops = 0
            while response.is_redirect and response.headers.get("location") and hops < 3:
                target = urljoin(robots_url, response.headers["location"])
                if is_blocked_url(target):
                    return _DenyAll()
                response = self._send("GET", target)
                hops += 1
        except httpx.HTTPError:
            return _DenyAll()         # unreachable: assume we are not welcome
        if response.status_code >= 500:
            return _DenyAll()
        if response.status_code >= 400:
            return _AllowAll()        # no robots.txt: nothing is restricted
        return Protego.parse(response.text)

    def _interval(self, url: str) -> float:
        base = self.settings.http.rate_limit_seconds
        rules = self._robots.get(self._origin(url))
        delay = None
        if rules is not None:
            try:
                delay = rules.crawl_delay(ROBOTS_AGENT)
            except Exception:  # noqa: BLE001 - a malformed Crawl-delay must not stop a fetch
                delay = None
        return max(base, float(delay)) if delay else base

    def _throttle(self, url: str) -> None:
        host = urlsplit(url).netloc.lower()
        last = self._last_request.get(host)
        if last is not None:
            wait = self._interval(url) - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        attempts = self.settings.http.max_retries + 1
        response: httpx.Response | None = None
        for attempt in range(attempts):
            self._throttle(url)
            self.requests_by_host[urlsplit(url).netloc.lower()] += 1
            try:
                response = self._client.request(method, url, **kwargs)
            except httpx.TransportError:
                if attempt == attempts - 1:
                    raise
                self._sleep(2.0 * (attempt + 1))
                continue
            if response.status_code in RETRY_STATUSES and attempt < attempts - 1:
                self._sleep(_retry_wait(response, attempt))
                continue
            return response
        assert response is not None
        return response


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    header = response.headers.get("retry-after", "")
    try:
        return min(float(header), MAX_RETRY_WAIT)
    except ValueError:
        return min(2.0 * (attempt + 1), MAX_RETRY_WAIT)
