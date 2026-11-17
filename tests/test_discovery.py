"""ATS discovery against a fake internet.

Each scenario mirrors something the live seed companies actually do: a token hidden on
a job detail page (IMC, Backbase), a suffixed token (Miro, Optiver), several regional
boards (Xebia), an empty decoy board, a short brand that collides with another company.
"""

from __future__ import annotations

import httpx

from sponsorjobs.discovery import (
    discover,
    extended_slugs,
    registrable,
    scan_html,
    slug_candidates,
)

from .conftest import make_client


class FakeWeb:
    """Routes for careers pages and the public ATS APIs."""

    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        self.greenhouse: dict[str, dict] = {}     # token -> {"name", "jobs": [(id, url)]}
        self.lever: dict[tuple[str, str], int] = {}   # (region, token) -> postings
        self.workable: dict[str, dict] = {}       # token -> {"name", "jobs": n}
        self.status: dict[str, int] = {}
        self.calls: list[str] = []

    def page(self, url: str, body: str) -> None:
        self.pages[url.rstrip("/")] = body

    def board(self, token: str, name: str, jobs: list[tuple[int, str]]) -> None:
        self.greenhouse[token] = {"name": name, "jobs": jobs}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        host, path = request.url.host, request.url.path
        if path == "/robots.txt":
            return httpx.Response(404)
        if host == "boards-api.greenhouse.io":
            parts = path.strip("/").split("/")          # v1 boards token [jobs]
            board = self.greenhouse.get(parts[2])
            if board is None:
                return httpx.Response(404, json={"status": 404})
            if len(parts) == 3:
                return httpx.Response(200, json={"name": board["name"], "content": ""})
            return httpx.Response(200, json={"jobs": [
                {"id": i, "absolute_url": u, "title": "x"} for i, u in board["jobs"]]})
        if host in ("api.lever.co", "api.eu.lever.co"):
            region = "eu" if host == "api.eu.lever.co" else "global"
            n = self.lever.get((region, path.rsplit("/", 1)[-1]), 0)
            if not n:
                return httpx.Response(404, json={"ok": False})
            return httpx.Response(200, json=[{"id": str(i)} for i in range(n)])
        if host == "apply.workable.com":
            account = self.workable.get(path.rsplit("/", 1)[-1])
            if account is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"name": account["name"],
                                             "jobs": [{}] * account["jobs"]})
        key = url.split("?")[0].rstrip("/")
        if key in self.status:
            return httpx.Response(self.status[key])
        if key in self.pages:
            return httpx.Response(200, text=self.pages[key])
        return httpx.Response(404)

    def api_calls(self, host: str) -> list[str]:
        return [c for c in self.calls if host in c and not c.endswith("/robots.txt")]


def run(settings, web: FakeWeb, name: str, aliases=None, careers_url=None):
    return discover(make_client(settings, web), name, aliases or [], careers_url)


# ------------------------------------------------------------- helpers ---

def test_slug_candidates():
    assert slug_candidates("Flow Traders") == ["flowtraders", "flow-traders"]
    assert slug_candidates("Booking.com") == ["bookingcom", "booking-com", "booking"]
    assert slug_candidates("ABN AMRO") == ["abnamro", "abn-amro"]
    assert slug_candidates("Miro", ["RealtimeBoard"]) == ["miro", "realtimeboard"]
    assert "bolcom" in slug_candidates("bol", ["bol.com"])


def test_extended_slugs_cover_the_real_world_decorations():
    extended = extended_slugs("Miro", ["RealtimeBoard"])
    assert "realtimeboardglobal" in extended
    assert "optiverus" in extended_slugs("Optiver")
    assert "workatbackbase" in extended_slugs("Backbase")
    assert all("-" not in s for s in extended)


def test_scan_html_finds_every_ats_family():
    html = """
      <a href="https://job-boards.greenhouse.io/xebiadach">DACH</a>
      <iframe src="https://boards.greenhouse.io/embed/job_app?token=4814983101&amp;for=imc"></iframe>
      <script src="https://boards.greenhouse.io/embed/job_board/js?for=flowtraders"></script>
      <a href="https://jobs.lever.co/acme/123">a</a><a href="https://jobs.eu.lever.co/euro">b</a>
      <a href="https://apply.workable.com/shop/j/ABC/">c</a>
      <a href="https://ing.wd3.myworkdayjobs.com/en-US/ICSGBLCOR/job/x">d</a>
      <a href="https://jobs.ashbyhq.com/mollie/1">e</a>
      <a href="https://bunq.recruitee.com/o/x">f</a>
      <a href="https://jobs.smartrecruiters.com/BoschGroup/7">g</a>
      <img src="https://www.greenhouse.io/logo.png"><a href="https://api.recruitee.com/x">h</a>
    """
    found = {(e.ats, e.token) for e in scan_html(html)}
    assert found == {
        ("greenhouse", "xebiadach"), ("greenhouse", "imc"), ("greenhouse", "flowtraders"),
        ("lever", "acme"), ("lever", "euro"), ("workable", "shop"), ("workday", "ing"),
        ("ashby", "mollie"), ("recruitee", "bunq"), ("smartrecruiters", "BoschGroup"),
    }
    by_token = {e.token: e for e in scan_html(html)}
    assert by_token["euro"].extra == {"lever_region": "eu"}
    assert by_token["acme"].extra == {"lever_region": "global"}
    assert by_token["ing"].extra["workday_site"] == "ICSGBLCOR"


def test_registrable_domain():
    assert registrable("careers.imc.com") == "imc.com"
    assert registrable("www.optiver.com") == "optiver.com"
    assert registrable("jobs.example.co.uk") == "example.co.uk"
    assert registrable(None) == ""


# ----------------------------------------------------------- scenarios ---

def test_token_embedded_on_the_careers_page(settings):
    web = FakeWeb()
    web.page("https://www.flowtraders.com/careers",
             '<script src="https://boards.greenhouse.io/embed/job_board/js?for=flowtraders">')
    web.board("flowtraders", "Flow Traders", [(1, "https://www.flowtraders.com/careers/1")])
    d = run(settings, web, "Flow Traders", careers_url="https://www.flowtraders.com/careers")
    assert (d.ats, d.token) == ("greenhouse", "flowtraders")
    assert d.primary.verified and "token on careers site" in d.note


def test_token_only_on_a_job_detail_page_solves_a_short_brand(settings):
    # IMC: the landing page shows nothing; the job page embeds the application form.
    web = FakeWeb()
    web.page("https://www.imc.com/eu/search-careers",
             '<a href="/eu/careers/jobs/4814983101">Software Engineer</a>')
    web.page("https://www.imc.com/eu/careers/jobs/4814983101",
             '<iframe src="https://boards.greenhouse.io/embed/job_app?for=imc&token=4814983101">')
    web.board("imc", "IMC", [(4814983101, "https://job-boards.greenhouse.io/imc/jobs/4814983101")])
    d = run(settings, web, "IMC", ["IMC Trading"], "https://www.imc.com/eu/search-careers")
    assert (d.ats, d.token) == ("greenhouse", "imc")
    assert d.primary.verified
    assert "careers/jobs/4814983101" in d.note


def test_short_brand_with_nothing_tying_the_board_to_the_company_is_not_trusted(settings):
    web = FakeWeb()
    web.page("https://www.imc.com/careers", "<p>We are hiring.</p>")
    # A board called IMC exists, but it belongs to somebody else's domain.
    web.board("imc", "IMC", [(55, "https://careers.imc-other.org/jobs/55")])
    d = run(settings, web, "IMC", careers_url="https://www.imc.com/careers")
    assert d.primary is None and not d.found
    assert d.note.startswith("unverified")
    assert d.boards[0].verified is False


def test_short_brand_verified_by_shared_job_ids(settings):
    web = FakeWeb()
    web.page("https://careers.bol.com", '<a href="/en/jobs/7001234/data-engineer">Data</a>')
    web.page("https://careers.bol.com/en/jobs/7001234/data-engineer", "<h1>Data Engineer</h1>")
    web.board("bolcom", "bol.com NL", [(7001234, "https://job-boards.greenhouse.io/bolcom/7001234")])
    d = run(settings, web, "bol", ["bol.com"], "https://careers.bol.com")
    assert (d.ats, d.token) == ("greenhouse", "bolcom")
    assert "job ids match the careers site" in d.note


def test_suffixed_token_is_found_when_the_site_hints_at_greenhouse(settings):
    # Miro: job links carry gh_jid, the board is "realtimeboardglobal".
    web = FakeWeb()
    web.page("https://miro.com/careers", '<a href="/careers/open-positions/">Open roles</a>')
    web.page("https://miro.com/careers/open-positions",
             '<a href="/careers/vacancy/8654691002/?gh_jid=8654691002">Engineer</a>')
    web.page("https://miro.com/careers/vacancy/8654691002", "<h1>Engineer</h1>")
    web.board("realtimeboardglobal", "Miro",
              [(8654691002, "https://miro.com/careers/vacancy/8654691002/")])
    d = run(settings, web, "Miro", ["RealtimeBoard"], "https://miro.com/careers")
    assert d.token == "realtimeboardglobal"
    assert d.primary.verified


def test_no_suffix_guessing_without_a_greenhouse_hint(settings):
    web = FakeWeb()
    web.page("https://www.asml.com/en/careers", "<p>Find your job</p>")
    d = run(settings, web, "ASML", careers_url="https://www.asml.com/en/careers")
    assert not d.found and d.note.startswith("not found")
    probed = web.api_calls("boards-api.greenhouse.io")
    assert all("asmlglobal" not in c for c in probed)
    assert len(probed) == 1                                   # just the plain "asml" slug


def test_empty_board_is_skipped_in_favour_of_the_live_one(settings):
    # Optiver: "optiver" exists but is empty; "optiverus" has the jobs.
    web = FakeWeb()
    web.page("https://optiver.com/jobs", "<p>Jobs</p>")
    web.board("optiver", "Optiver", [])
    web.board("optiverus", "Optiver ", [(1, "https://www.optiver.com/join-us/jobs/1")])
    d = run(settings, web, "Optiver", careers_url="https://optiver.com/jobs")
    assert d.token == "optiverus" and d.primary.jobs == 1
    assert [b.token for b in d.boards] == ["optiverus", "optiver"]
    assert d.boards[1].verified is False


def test_several_regional_boards_are_all_kept(settings):
    web = FakeWeb()
    web.page("https://xebia.com/careers", """
        <a href="https://job-boards.greenhouse.io/xebiadach">DACH</a>
        <a href="https://job-boards.greenhouse.io/xebiamea">MEA</a>
        <a href="https://job-boards.greenhouse.io/xebiaapac">APAC</a>
        <a href="https://xebiacareers.recruitee.com/">NL</a>""")
    web.board("xebiadach", "Xebia DACH", [(1, "https://job-boards.greenhouse.io/xebiadach/1"),
                                          (2, "https://job-boards.greenhouse.io/xebiadach/2")])
    web.board("xebiamea", "Xebia MEA", [(3, "https://job-boards.greenhouse.io/xebiamea/3")])
    web.board("xebiaapac", "Xebia APAC", [])
    d = run(settings, web, "Xebia", careers_url="https://xebia.com/careers")
    verified = [b.token for b in d.boards if b.verified]
    assert verified == ["xebiadach", "xebiamea"]              # most jobs first, empty dropped
    assert d.token == "xebiadach"
    assert [(e.ats, e.token) for e in d.other] == [("recruitee", "xebiacareers")]
    assert "+1 more board(s)" in d.note


def test_board_whose_name_is_a_different_company_is_rejected(settings):
    web = FakeWeb()
    web.board("picnic", "Picnic Media Ltd", [(1, "https://picnicmedia.example/jobs/1")])
    d = run(settings, web, "Picnic")
    assert not d.found and d.boards == []


def test_dormant_workable_account_is_not_a_board(settings):
    web = FakeWeb()
    web.workable["backbase"] = {"name": "Backbase", "jobs": 0}
    d = run(settings, web, "Backbase")
    assert not d.found
    web.workable["backbase"]["jobs"] = 12
    d = run(settings, web, "Backbase")
    assert (d.ats, d.token) == ("workable", "backbase")


def test_lever_token_from_the_careers_page_including_eu(settings):
    web = FakeWeb()
    web.page("https://acme.example/careers", '<a href="https://jobs.eu.lever.co/acme/1">x</a>')
    web.lever[("eu", "acme")] = 3
    d = run(settings, web, "Acme Robotics", careers_url="https://acme.example/careers")
    assert (d.ats, d.token) == ("lever", "acme")
    assert d.primary.extra == {"lever_region": "eu"}


def test_probed_lever_slug_stays_unverified(settings):
    web = FakeWeb()
    web.lever[("global", "acmerobotics")] = 4
    d = run(settings, web, "Acme Robotics")
    assert not d.found                                   # Lever has no board name to check
    assert d.boards[0].ats == "lever" and d.boards[0].verified is False


def test_ats_without_public_api_is_recorded(settings):
    web = FakeWeb()
    web.page("https://careers.ing.com", '<a href="/en/job/amsterdam/data-engineer/3121/469">x</a>')
    web.page("https://careers.ing.com/en/job/amsterdam/data-engineer/3121/469",
             '<a href="https://ing.wd3.myworkdayjobs.com/ICSGBLCOR/job/x/apply">Apply</a>')
    d = run(settings, web, "ING", careers_url="https://careers.ing.com")
    assert d.primary is None
    assert (d.ats, d.token) == ("workday", "ing")
    assert "careers_sitemap" in d.note


def test_careers_page_that_refuses_us_is_reported_not_worked_around(settings):
    web = FakeWeb()
    web.status["https://rabobank.jobs"] = 403
    d = run(settings, web, "Rabobank", careers_url="https://rabobank.jobs")
    assert not d.found
    assert "answered 403" in d.note
    assert len([c for c in web.calls if "rabobank.jobs" in c and "robots" not in c]) == 1


def test_smartrecruiters_is_noted_but_its_api_is_never_probed(settings):
    web = FakeWeb()
    web.page("https://acme.example/jobs",
             '<a href="https://jobs.smartrecruiters.com/AcmeGroup/123-data-engineer">x</a>')
    d = run(settings, web, "Acme Group", careers_url="https://acme.example/jobs")
    assert (d.ats, d.token) == ("smartrecruiters", "AcmeGroup")
    assert web.api_calls("api.smartrecruiters.com") == []
