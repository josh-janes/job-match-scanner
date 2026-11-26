from __future__ import annotations

from datetime import UTC, datetime

import pytest

from jobscan.filters import Filters
from jobscan.models import AppConfig
from tests.conftest import make_posting


@pytest.fixture
def filters(cfg: AppConfig) -> Filters:
    return Filters(cfg.filters)


@pytest.mark.parametrize(
    "title",
    [
        "Senior Software Engineer",
        "Software Developer",
        "Backend Engineer",
        "Platform Engineer",
        "Infrastructure Engineer",
        "Senior AI Engineer",
        "ML Engineer",
        "Applied AI Engineer",
        "LLM Inference Engineer",
        "Full-Stack Developer",
        "Full Stack Engineer",
        "Forward Deployed Engineer",
    ],
)
def test_title_include_passes(filters: Filters, title: str) -> None:
    assert filters.check_title(title) is None


@pytest.mark.parametrize("title", ["Account Executive", "Data Scientist", "Product Designer II"])
def test_title_include_rejects(filters: Filters, title: str) -> None:
    rule = filters.check_title(title)
    assert rule is not None and rule[0] in ("title_include", "title_exclude")


@pytest.mark.parametrize(
    "title, pattern",
    [
        ("Staff Software Engineer", "staff"),
        ("Principal Platform Engineer", "principal"),
        ("Distinguished Engineer, Infrastructure", "distinguished"),
        ("Director, Platform Engineering", "director"),
        ("Engineering Manager, Backend", "manager"),
        ("Head of Platform", "head of"),
        ("VP, Infrastructure Engineering", "\\bvp\\b"),
        ("Software Engineer Intern", "intern"),
        ("New Grad Software Engineer", "new grad"),
        ("Junior Backend Developer", "junior"),
        ("Associate Software Engineer", "associate"),
        ("Sales Engineer, Platform", "sales"),
        ("Solutions Engineer, LLM", "solutions? engineer"),
        ("Solution Engineer, Backend", "solutions? engineer"),
        ("Support Engineer, Platform", "support engineer"),
        ("Data Analyst, Platform", "data analyst"),
        ("Platform Designer", "designer"),
        ("Technical Recruiter, Software Engineering", "recruit"),
        ("Research Scientist, LLM", "research scientist"),
    ],
)
def test_title_exclude(filters: Filters, title: str, pattern: str) -> None:
    assert filters.check_title(title) == ("title_exclude", pattern)


@pytest.mark.parametrize(
    "title, ok",
    [
        ("Senior Software Engineer", True),
        ("Sr. Backend Engineer", True),
        ("Software Engineer II", True),
        ("Software Engineer III, Platform", True),
        ("Software Engineer", True),  # no level word passes to the scorer
        ("Software Engineer I", False),
        ("Software Engineer I/II", True),  # a preferred level wins
        ("Entry-Level Software Engineer", False),
        ("Software Engineer, Early Career", False),
    ],
)
def test_seniority(filters: Filters, title: str, ok: bool) -> None:
    result = filters.check_title(title)
    assert (result is None) is ok
    if not ok:
        assert result is not None and result[0] == "seniority"


@pytest.mark.parametrize(
    "location, workplace, countries, expected",
    [
        ("Remote Canada", "remote", ["CA"], None),
        ("Remote (Canada)", "remote", [], None),
        ("Calgary, AB", "onsite", ["CA"], None),
        ("San Francisco, CA", "hybrid", ["US"], None),
        ("New York, NY", "onsite", ["US"], None),
        ("Remote - North America", "remote", [], None),
        ("Anywhere in the Americas", None, [], None),
        ("Hybrid", "hybrid", [], None),  # unknown passes
        ("Remote", "remote", [], None),  # remote, country unknown: scorer decides
        ("New York, NY (HQ); Remote (Canada); Remote (US)", "hybrid", ["US", "CA"], None),
        ("Remote US", "remote", ["US"], "location"),
        ("Toronto, ON", "onsite", ["CA"], "location"),
        ("Austin, TX", None, ["US"], "location"),
        ("London, United Kingdom", "hybrid", ["GB"], "location_exclude"),
        ("Remote - EMEA", "remote", [], "location_exclude"),
        ("Bengaluru, India", None, ["IN"], "location_exclude"),
        ("Tokyo, Japan; Singapore", None, ["JP", "SG"], "location_exclude"),
        ("Berlin; London", None, [], "location_exclude"),
    ],
)
def test_location(
    filters: Filters,
    location: str,
    workplace: str | None,
    countries: list[str],
    expected: str | None,
) -> None:
    p = make_posting(location=location, workplace=workplace, countries=countries)
    result = filters.check_location(p)
    assert (result[0] if result else None) == expected


@pytest.mark.parametrize(
    "text, rejected",
    [
        ("Must be a U.S. citizen to be considered.", True),
        ("US citizenship is required for this role.", True),
        ("Requires an active Secret clearance.", True),
        ("Candidates need TS/SCI eligibility.", True),
        ("Ability to obtain a security clearance.", True),
        ("We do not discriminate on the basis of citizenship status.", False),
        ("Build backend services.", False),
    ],
)
def test_description_exclude(filters: Filters, text: str, rejected: bool) -> None:
    assert (filters.check_description(text) is not None) is rejected


def test_apply_records_rules_and_caps_by_tier_then_newest(cfg: AppConfig) -> None:
    cfg.filters.max_scored_per_run = 3
    cfg.filters.max_age_days = None  # this test is about cap order, not age
    f = Filters(cfg.filters)
    old, new = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
    postings = [
        make_posting("Senior Backend Engineer", company="Gamma", job_id="g1", posted_at=new),
        make_posting("Senior Backend Engineer", company="Beta", job_id="b1", posted_at=new),
        make_posting("Senior Backend Engineer", company="Acme", job_id="a-old", posted_at=old),
        make_posting("Senior Backend Engineer", company="Acme", job_id="a-new", posted_at=new),
        make_posting("Staff Software Engineer", company="Acme", job_id="staff"),
        make_posting("Account Executive", company="Acme", job_id="ae"),
    ]
    tiers = {"Acme": "priority", "Beta": "warm_intro", "Gamma": "later"}
    result = f.apply(postings, tiers)
    assert [p.platform_job_id for p in result.kept] == ["a-new", "a-old", "b1"]
    assert [p.platform_job_id for p in result.capped] == ["g1"]
    assert result.counts() == {"title_exclude": 1, "title_include": 1, "cap": 1}


def test_cap_scores_recent_postings_before_tier(cfg: AppConfig) -> None:
    cfg.filters.max_scored_per_run = 3
    now = datetime(2026, 11, 24, tzinfo=UTC)
    f = Filters(cfg.filters, now=now)
    old = datetime(2026, 10, 30, tzinfo=UTC)  # stale (>14 days) but within max_age_days
    fresh, fresher = datetime(2026, 11, 15, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC)
    postings = [
        make_posting(
            "Senior Backend Engineer", company="Acme", job_id="old-priority", posted_at=old
        ),
        make_posting(
            "Senior Backend Engineer", company="Gamma", job_id="fresh-later", posted_at=fresh
        ),
        make_posting(
            "Senior Backend Engineer", company="Beta", job_id="fresher-warm", posted_at=fresher
        ),
        make_posting(
            "Senior Backend Engineer", company="Acme", job_id="fresh-priority", posted_at=fresh
        ),
    ]
    tiers = {"Acme": "priority", "Beta": "warm_intro", "Gamma": "later"}
    result = f.apply(postings, tiers, now=now)
    assert [p.platform_job_id for p in result.kept] == [
        "fresh-priority",
        "fresher-warm",
        "fresh-later",
    ]
    assert [p.platform_job_id for p in result.capped] == ["old-priority"]


def test_postings_older_than_max_age_are_dropped(cfg: AppConfig) -> None:
    now = datetime(2026, 11, 24, tzinfo=UTC)
    f = Filters(cfg.filters, now=now)  # max_age_days: 30
    assert f.check(make_posting(posted_at=datetime(2026, 11, 1, tzinfo=UTC))) is None
    rule = f.check(make_posting(posted_at=datetime(2026, 10, 1, tzinfo=UTC)))
    assert rule == ("too_old", "posted 54 days ago")
    undated = make_posting()
    undated.posted_at = None
    assert f.check(undated) is None  # unknown age passes
