"""The compliance layer: blocked hosts, robots.txt, rate limit, User-Agent."""

from __future__ import annotations

import httpx
import pytest

from sponsorjobs.http import (
    BlockedHostError,
    RobotsDisallowed,
    is_blocked_host,
    is_blocked_url,
)

from .conftest import FakeClock, make_client

ROBOTS = "User-agent: *\nDisallow: /private/\nDisallow: /*?page=\nCrawl-delay: 3\n"


def site(robots: str | None = ROBOTS, robots_status: int = 200):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/robots.txt":
            if robots is None:
                return httpx.Response(404)
            return httpx.Response(robots_status, text=robots)
        return httpx.Response(200, text="ok")

    return handler, seen


@pytest.mark.parametrize("host", [
    "linkedin.com", "www.linkedin.com", "nl.linkedin.com", "indeed.com", "nl.indeed.com",
    "indeed.nl", "www.glassdoor.co.uk", "glassdoor.de", "lnkd.in", "media.licdn.com",
])
def test_blocked_hosts(host):
    assert is_blocked_host(host)


@pytest.mark.parametrize("host", [
    "boards-api.greenhouse.io", "api.lever.co", "relocate.me", "ind.nl",
    "indeedflex.example.com", "notlinkedin.com", "www.gov.uk",
])
def test_allowed_hosts(host):
    assert not is_blocked_host(host)


def test_blocked_url_helper():
    assert is_blocked_url("https://www.linkedin.com/jobs/view/123")
    assert not is_blocked_url("https://jobs.lever.co/acme/123")
    assert not is_blocked_url(None)


def test_request_to_blocked_host_never_leaves(settings):
    handler, seen = site()
    client = make_client(settings, handler)
    with pytest.raises(BlockedHostError):
        client.get("https://www.linkedin.com/jobs/search?keywords=data")
    assert seen == []


def test_redirect_to_blocked_host_is_refused(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "https://www.linkedin.com/jobs/1"})

    client = make_client(settings, handler)
    with pytest.raises(BlockedHostError):
        client.get("https://example.com/apply")


def test_robots_disallow_is_obeyed(settings):
    handler, seen = site()
    client = make_client(settings, handler)
    with pytest.raises(RobotsDisallowed):
        client.get("https://example.com/private/jobs")
    assert [r.url.path for r in seen] == ["/robots.txt"]
    assert client.get("https://example.com/jobs").status_code == 200


def test_robots_wildcards_are_understood(settings):
    handler, _ = site()
    client = make_client(settings, handler)
    assert not client.allowed("https://example.com/jobs?page=2")
    assert client.allowed("https://example.com/jobs")


def test_missing_robots_allows_everything(settings):
    handler, _ = site(robots=None)
    client = make_client(settings, handler)
    assert client.allowed("https://example.com/private/jobs")


def test_broken_robots_blocks_everything(settings):
    handler, _ = site(robots_status=503)
    client = make_client(settings, handler)
    assert not client.allowed("https://example.com/jobs")


def test_robots_is_fetched_once_per_host(settings):
    handler, seen = site()
    client = make_client(settings, handler)
    for _ in range(3):
        client.get("https://example.com/jobs")
    assert sum(1 for r in seen if r.url.path == "/robots.txt") == 1


def test_one_request_per_second_per_host(settings):
    handler, _ = site(robots=None)
    clock = FakeClock()
    client = make_client(settings, handler, clock)
    client.get("https://a.example.com/1", robots=False)
    client.get("https://a.example.com/2", robots=False)
    client.get("https://a.example.com/3", robots=False)
    assert clock.sleeps == [pytest.approx(1.0), pytest.approx(1.0)]


def test_rate_limit_is_per_host(settings):
    handler, _ = site(robots=None)
    clock = FakeClock()
    client = make_client(settings, handler, clock)
    client.get("https://a.example.com/1", robots=False)
    client.get("https://b.example.com/1", robots=False)
    assert clock.sleeps == []


def test_crawl_delay_slows_us_down(settings):
    handler, _ = site()  # Crawl-delay: 3
    clock = FakeClock()
    client = make_client(settings, handler, clock)
    client.get("https://example.com/a")
    client.get("https://example.com/b")
    assert clock.sleeps[-1] == pytest.approx(3.0)


def test_user_agent_names_the_tool_and_contact(settings):
    handler, seen = site(robots=None)
    client = make_client(settings, handler)
    client.get("https://example.com/jobs")
    assert all("sponsorjobs" in r.headers["user-agent"] for r in seen)
    assert all("contact:" in r.headers["user-agent"] for r in seen)


def test_retry_after_is_honoured(settings):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        return httpx.Response(200, text="ok")

    clock = FakeClock()
    client = make_client(settings, handler, clock)
    assert client.get("https://example.com/jobs").status_code == 200
    assert 7.0 in clock.sleeps
