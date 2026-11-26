from __future__ import annotations

import pytest

from jobscan.models import MAX_DESCRIPTION_CHARS
from jobscan.normalize import (
    country_from_name,
    find_compensation,
    html_to_text,
    normalize_workplace,
    parse_location,
    region_of,
    split_locations,
)


@pytest.mark.parametrize(
    "text, workplace, countries, regions, metros",
    [
        ("Remote - Canada", "remote", ["CA"], [], []),
        ("Toronto, ON", None, ["CA"], [], ["toronto"]),
        ("Remote, US or Canada", "remote", ["US", "CA"], [], []),
        ("Anywhere in the Americas", None, [], ["global", "americas"], []),
        ("Calgary, Alberta", None, ["CA"], [], ["calgary"]),
        ("San Francisco, CA", None, ["US"], [], ["sf_bay_area"]),
        ("New York, NY (HQ)", None, ["US"], [], ["nyc"]),
        ("Hybrid - London", "hybrid", ["GB"], [], []),
        ("Remote - North America", "remote", ["US", "CA"], ["north_america"], []),
        ("Bengaluru, India", None, ["IN"], [], []),
        ("Remote (EMEA)", "remote", [], ["eu"], []),
        ("On-site, Seattle", "onsite", ["US"], [], ["seattle"]),
        ("Somewhere Nice", None, [], [], []),
    ],
)
def test_parse_location(
    text: str, workplace: str | None, countries: list[str], regions: list[str], metros: list[str]
) -> None:
    info = parse_location(text)
    assert info.workplace == workplace
    assert sorted(info.countries) == sorted(countries)
    assert sorted(info.regions) == sorted(regions)
    assert sorted(info.metros) == sorted(metros)


def test_parse_location_unknown_and_hint() -> None:
    info = parse_location("Somewhere Nice")
    assert not info.known
    assert parse_location("Toronto", "Remote").workplace == "remote"


def test_split_locations() -> None:
    assert split_locations("San Francisco; New York City") == ["San Francisco", "New York City"]
    assert split_locations("Remote, US or Canada") == ["Remote, US", "Canada"]
    assert split_locations("") == [""]


def test_normalize_workplace() -> None:
    assert normalize_workplace("OnSite") == "onsite"
    assert normalize_workplace("Hybrid") == "hybrid"
    assert normalize_workplace("remote") == "remote"
    assert normalize_workplace("unspecified") is None
    assert normalize_workplace(None) is None


def test_country_from_name() -> None:
    assert country_from_name("USA") == "US"
    assert country_from_name("Canada") == "CA"
    assert country_from_name("de") == "DE"
    assert country_from_name("Atlantis") is None
    assert country_from_name(None) is None


def test_region_of() -> None:
    assert region_of("CA") == {"north_america", "americas"}
    assert region_of("GB") == {"uk"}
    assert region_of("IN") == {"india"}
    assert "apac" in region_of("JP")
    assert "eu" in region_of("DE")


def test_html_to_text() -> None:
    raw = "<p>Hello&nbsp;<b>world</b></p><ul><li>one</li><li>two</li></ul><script>x()</script>"
    assert html_to_text(raw) == "Hello world\n\n- one\n- two"
    assert html_to_text("&lt;p&gt;A &amp;amp; B&lt;/p&gt;", unescape_first=True) == "A & B"
    assert html_to_text(None) == ""
    assert len(html_to_text("<p>" + "x" * 20_000 + "</p>")) == MAX_DESCRIPTION_CHARS


@pytest.mark.parametrize(
    "text, expected",
    [
        ("The range is $180,000 - $220,000 USD per year.", "$180,000 - $220,000 USD"),
        ("Pay: CA$116K – CA$145K", "CA$116K – CA$145K"),
        ("$59,000—$79,000 USD", "$59,000—$79,000 USD"),
        ("No salary listed.", None),
    ],
)
def test_find_compensation(text: str, expected: str | None) -> None:
    assert find_compensation(text) == expected
