from __future__ import annotations

import httpx
import pytest
import respx

from jobscan.fetchers.ashby import AshbyFetcher
from jobscan.fetchers.base import FetchError, fetch_all, fetcher_for, get_json, user_agent
from jobscan.fetchers.greenhouse import GreenhouseFetcher
from jobscan.fetchers.lever import LeverFetcher
from jobscan.fetchers.util import parse_dt
from jobscan.models import CompanyConfig, FetchSettings
from tests.conftest import load_fixture

GH = CompanyConfig(name="Affirm", platform="greenhouse", token="affirm", tier="priority")
LV = CompanyConfig(name="Palantir", platform="lever", token="palantir", tier="warm_intro")
AB = CompanyConfig(name="Ramp", platform="ashby", token="ramp", tier="later")


@pytest.fixture
def client() -> httpx.Client:
    return httpx.Client()


# ------------------------------------------------------------------ parsers


def test_greenhouse_normal(client: httpx.Client) -> None:
    postings = GreenhouseFetcher(client).parse(GH, load_fixture("greenhouse_normal.json"))
    assert len(postings) == 3
    p = postings[0]
    assert p.platform == "greenhouse" and p.company == "Affirm"
    assert p.title.startswith("Machine Learning Engineer II")
    assert p.location_text == "Remote Canada"
    assert p.workplace == "remote" and p.countries == ["CA"]
    assert p.url.startswith("https://job-boards.greenhouse.io/affirm/jobs/")
    assert p.posted_at is not None and p.posted_at.tzinfo is not None
    assert "<" not in p.description and "&lt;" not in p.description
    assert p.description.startswith("At Affirm")
    assert len(p.id) == 16 and len(p.content_hash) == 64
    assert postings[2].countries == ["GB"]


def test_lever_normal(client: httpx.Client) -> None:
    postings = LeverFetcher(client).parse(LV, load_fixture("lever_normal.json"))
    assert len(postings) == 3
    london, nyc, sg = postings
    assert london.comp_text == "USD 150,000 - 200,000 per year salary"
    assert "GB" in london.countries
    assert nyc.location_text == "New York, NY" and "US" in nyc.countries
    assert nyc.url.startswith("https://jobs.lever.co/palantir/")
    assert sg.countries == ["SG"]
    assert nyc.workplace in ("remote", "hybrid", "onsite")
    assert nyc.description  # descriptionPlain + lists + additional


def test_ashby_normal_skips_unlisted(client: httpx.Client) -> None:
    postings = AshbyFetcher(client).parse(AB, load_fixture("ashby_normal.json"))
    assert len(postings) == 3  # one isListed=false posting dropped
    p = postings[0]
    assert p.title == "Software Engineer, Security, Cloud"  # stripped
    assert "Remote (Canada)" in p.location_text and "New York" in p.location_text
    assert set(p.countries) >= {"US", "CA"}
    assert p.workplace == "hybrid"
    assert p.comp_text and "$" in p.comp_text


@pytest.mark.parametrize(
    "fetcher_cls, company, name",
    [
        (GreenhouseFetcher, GH, "greenhouse"),
        (LeverFetcher, LV, "lever"),
        (AshbyFetcher, AB, "ashby"),
    ],
)
def test_empty_and_malformed(
    client: httpx.Client, fetcher_cls: type, company: CompanyConfig, name: str
) -> None:
    fetcher = fetcher_cls(client)
    assert fetcher.parse(company, load_fixture(f"{name}_empty.json")) == []
    with pytest.raises((FetchError, KeyError)):
        fetcher.parse(company, load_fixture(f"{name}_malformed.json"))


@respx.mock
def test_fetch_wraps_parse_errors(client: httpx.Client) -> None:
    respx.get(AshbyFetcher(client).url("ramp")).respond(json=load_fixture("ashby_malformed.json"))
    with pytest.raises(FetchError, match="unexpected ashby payload"):
        AshbyFetcher(client).fetch(AB)


def test_fetcher_for_unknown(client: httpx.Client) -> None:
    assert isinstance(fetcher_for("lever", client), LeverFetcher)
    with pytest.raises(ValueError):
        fetcher_for("workday", client)


def test_parse_dt() -> None:
    assert parse_dt(None) is None
    assert parse_dt("not a date") is None
    assert parse_dt(1786469891368).year == 2026  # type: ignore[union-attr]
    assert parse_dt("2026-11-09T16:12:05-05:00").utcoffset() is not None  # type: ignore[union-attr]
    assert parse_dt("2026-11-09T16:12:05").tzinfo is not None  # type: ignore[union-attr]


# ------------------------------------------------------------------ HTTP behaviour


@respx.mock
def test_get_json_retries_429_and_5xx(client: httpx.Client) -> None:
    route = respx.get("https://x.test/feed").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(503),
            httpx.Response(200, json={"jobs": []}),
        ]
    )
    sleeps: list[float] = []
    assert get_json(client, "https://x.test/feed", sleep=sleeps.append) == {"jobs": []}
    assert route.call_count == 3
    assert sleeps == [1.0, 2.0]  # Retry-After honoured, then exponential backoff


@respx.mock
def test_get_json_gives_up_after_retries(client: httpx.Client) -> None:
    respx.get("https://x.test/feed").respond(500)
    with pytest.raises(FetchError, match="HTTP 500 after 3 retries"):
        get_json(client, "https://x.test/feed", sleep=lambda s: None)


@respx.mock
def test_get_json_404_and_transport_errors(client: httpx.Client) -> None:
    respx.get("https://x.test/missing").respond(404)
    with pytest.raises(FetchError, match="HTTP 404"):
        get_json(client, "https://x.test/missing", sleep=lambda s: None)
    respx.get("https://x.test/down").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(FetchError, match="ConnectError"):
        get_json(client, "https://x.test/down", retries=1, sleep=lambda s: None)
    respx.get("https://x.test/html").respond(200, text="<html>")
    with pytest.raises(FetchError, match="not JSON"):
        get_json(client, "https://x.test/html", sleep=lambda s: None)


@respx.mock
def test_fetch_all_collects_failures_and_skips_manual() -> None:
    respx.get(GreenhouseFetcher.url(None, "affirm")).respond(  # type: ignore[arg-type]
        json=load_fixture("greenhouse_normal.json")
    )
    respx.get(LeverFetcher.url(None, "palantir")).respond(404)  # type: ignore[arg-type]
    manual = CompanyConfig(
        name="Kinaxis", platform="manual", careers_url="https://example.com", tier="priority"
    )
    out = fetch_all([GH, LV, manual], FetchSettings(retries=0, contact="me@example.com"))
    assert set(out.postings) == {"Affirm"}
    assert "Palantir" in out.failures and "404" in out.failures["Palantir"]
    assert out.fetched == 3


def test_user_agent() -> None:
    assert user_agent("x@y.z") == "job-match-scanner/1.0 (+x@y.z)"
    assert user_agent("") == "job-match-scanner/1.0"
