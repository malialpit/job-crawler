from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from sponsorjobs.config import ROOT, Profile, Settings, load_settings
from sponsorjobs.http import PoliteClient

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """The shipped config.yaml, with all runtime data redirected to a temp dir."""
    s = load_settings(ROOT / "config.yaml", data_dir=tmp_path / "data")
    s.ensure_dirs()
    return s


@pytest.fixture
def profile() -> Profile:
    """A synthetic profile so tests never depend on the owner's real details."""
    return Profile(
        name="Test Person", first_name="Test", last_name="Person",
        email="test.person@example.org", phone="+31 600000000",
        location="Surat, India", city="Surat", country="India", nationality="Indian",
        linkedin="https://www.linkedin.com/in/test-person/",
        github="https://github.com/test-person", website="https://example.org",
        headline="Senior Data Engineer", current_title="Senior Consultant",
        current_company="Example Systems", years_experience="5",
        cv={"NL": str(FIXTURES / "cv_dummy.pdf"), "DE": str(FIXTURES / "cv_dummy.pdf"),
            "AE": str(FIXTURES / "cv_dummy.pdf")},
        work_authorisation={"requires_sponsorship": True, "notice_period": "30 days"},
    )


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_json(name: str):
    return json.loads(fixture_text(name))


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(settings: Settings, handler, clock: FakeClock | None = None) -> PoliteClient:
    """A PoliteClient wired to an in-memory handler: no test ever touches the network."""
    clock = clock or FakeClock()
    return PoliteClient(settings, transport=httpx.MockTransport(handler),
                        agent="sponsorjobs-tests/0 (contact: test@example.org)",
                        sleep=clock.sleep, clock=clock)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()
