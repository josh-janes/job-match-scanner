from __future__ import annotations

import os
from datetime import UTC, date, datetime
from pathlib import Path

from jobscan.digest import Digest, DigestEntry, render_html, render_markdown, terminal_summary
from jobscan.models import CompanyConfig, ScoreResult
from tests.conftest import make_posting

SNAPSHOT = Path(__file__).parent / "snapshots" / "digest.md"


def sample_digest() -> Digest:
    def entry(title: str, company: str, tier: str, score: int, **kw: object) -> DigestEntry:
        p = make_posting(title, company=company, job_id=title)
        if company == "Acme":
            p.comp_text = "CA$170K – CA$210K"
        r = ScoreResult(
            posting_id=p.id,
            content_hash=p.content_hash,
            model="m",
            rubric_version="v1",
            score=score,
            verdict="strong" if score >= 80 else "possible",
            reasons=["Python backend at scale", "Built an AI platform", "Auth experience"],
            red_flags=kw.get("red_flags", []),  # type: ignore[arg-type]
            resume_angle="Lead with the Example Payments LLM platform work.",
        )
        p.posted_at = None if kw.get("undated") else datetime(2026, 11, 20, tzinfo=UTC)
        return DigestEntry(p, r, tier, message=kw.get("message"))  # type: ignore[arg-type]

    return Digest(
        day=date(2026, 11, 24),
        fetched=6241,
        new=120,
        changed=3,
        scored=42,
        cost_usd=0.0,
        strong=[
            entry(
                "Senior Software Engineer [AI Platform]",
                "Acme",
                "priority",
                91,
                message="Hi, I saw the Senior Software Engineer role at Acme.\n\nThanks, Test",
            ),
            entry("Senior Backend Engineer", "Beta", "warm_intro", 84, red_flags=["Go-heavy"]),
        ],
        possible=[
            entry("Software Engineer, Platform", "Gamma", "later", 70),
            entry("Platform Engineer", "Acme", "tier2", 66, undated=True),
        ],
        strong_overflow=1,
        failed_companies={"Okta": "HTTP 500"},
        manual_companies=[
            CompanyConfig(
                name="Kinaxis",
                platform="manual",
                careers_url="https://www.kinaxis.com/en/careers",
                tier="priority",
            )
        ],
        notes=["2 postings returned invalid JSON twice; they will be retried."],
    )


def test_markdown_snapshot() -> None:
    rendered = render_markdown(sample_digest())
    if os.environ.get("UPDATE_SNAPSHOTS") or not SNAPSHOT.exists():
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(rendered, encoding="utf-8")
    assert rendered == SNAPSHOT.read_text(encoding="utf-8")


def test_empty_digest_and_cost_cap() -> None:
    d = Digest(day=date(2026, 11, 24), cost_cap_hit=True, dry_run=True)
    md = render_markdown(d)
    assert "No new strong matches." in md and "No new possible matches." in md
    assert "Cost cap:** reached" in md and "Dry run" in md
    assert d.subject == "Job matches: 0 strong, 0 possible (Nov 24)"


def test_html_and_terminal() -> None:
    d = sample_digest()
    html = render_html(render_markdown(d), d.subject)
    assert "<title>Job matches: 2 strong, 2 possible (Nov 24)</title>" in html
    assert '<a href="https://example.com/' in html and "<blockquote>" in html
    summary = terminal_summary(d)
    assert "[ 91] STRONG" in summary and "failed to fetch: Okta" in summary
    assert "posted 2026-11-20" in summary and "posted date unknown" in summary


def test_colour_indicators() -> None:
    from datetime import UTC, datetime

    from jobscan.digest import freshness, score_badge

    day = date(2026, 11, 24)
    p = make_posting()
    cases = [
        (24, "🟢", "today"),
        (22, "🟢", "2 days ago"),
        (18, "🟡", "6 days ago"),
        (12, "🟠", "12 days ago"),
        (1, "🔴", "23 days ago"),
    ]
    for dom, dot, when in cases:
        p.posted_at = datetime(2026, 11, dom, tzinfo=UTC)
        assert freshness(p, day) == f"{dot} posted 2026-11-{dom:02d} ({when})"
    p.posted_at = None
    assert freshness(p, day).startswith("⚪")
    assert [score_badge(s) for s in (95, 85, 70)] == ["🟩 95", "🟦 85", "🟨 70"]
