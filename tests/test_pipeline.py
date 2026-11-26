from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from jobscan import pipeline
from jobscan.fetchers.base import FetchOutcome
from jobscan.models import AppConfig, CompanyConfig, FetchSettings, Posting, load_config
from jobscan.pipeline import RunFailed, RunLock, RunOptions, run
from jobscan.scorers.base import CostCapReached, ScorerUnavailable
from jobscan.store import Store
from tests.conftest import FakeScorer, factory_for, make_posting

GOOD = "Senior Software Engineer, Backend"
OK = "Software Engineer, Platform"
WEAK = "Senior Backend Engineer, Payments"


def feed(*postings: Posting, failures: dict[str, str] | None = None) -> Callable[..., FetchOutcome]:
    def fetch(companies: list[CompanyConfig], settings: FetchSettings) -> FetchOutcome:
        out = FetchOutcome(failures=dict(failures or {}))
        for p in postings:
            out.postings.setdefault(p.company, []).append(p)
        for c in companies:
            if c.name not in out.failures:
                out.postings.setdefault(c.name, [])
        return out

    return fetch


def add_companies(cfg: AppConfig, *names: str) -> None:
    """Register extra test companies; postings from unlisted companies are ignored."""
    cfg.companies += [
        CompanyConfig(name=n, platform="ashby", token=n.lower(), tier="tier2") for n in names
    ]


def next_day(cfg: AppConfig) -> None:
    """Age everything recorded so far by a day, as a real next-day run would see it."""
    with Store(cfg.path(cfg.settings.db_path)) as store:
        for table, col in (("notifications", "sent_at"), ("runs", "started_at")):
            rows = store.conn.execute(f"SELECT rowid, {col} FROM {table}").fetchall()
            for rowid, value in rows:
                earlier = datetime.fromisoformat(value) - timedelta(days=1)
                store.conn.execute(
                    f"UPDATE {table} SET {col} = ? WHERE rowid = ?",
                    (earlier.isoformat(timespec="seconds"), rowid),
                )
        store.commit()


def base_postings() -> list[Posting]:
    return [
        make_posting(GOOD, job_id="1"),
        make_posting(OK, company="Beta", platform="lever", job_id="2"),
        make_posting(WEAK, company="Gamma", platform="ashby", job_id="3"),
        make_posting("Account Executive", job_id="4"),  # filtered out
        make_posting(
            "Senior Backend Engineer", job_id="5", location="London, UK", countries=["GB"]
        ),
    ]


def scorer() -> FakeScorer:
    return FakeScorer({GOOD: 90, OK: 70, WEAK: 45})


def do_run(
    cfg: AppConfig, fake: FakeScorer, fetch: Callable[..., FetchOutcome], **kw: object
) -> object:
    return run(
        cfg,
        RunOptions(dry_run=bool(kw.pop("dry_run", False)), force=bool(kw.pop("force", True))),
        fetch=fetch,
        scorer_factory=factory_for(fake),
        model_name="fake",
        today=date(2026, 11, 24),
        **kw,  # type: ignore[arg-type]
    )


def test_full_run_then_no_repeats(cfg: AppConfig) -> None:
    fake = scorer()
    report = do_run(cfg, fake, feed(*base_postings()))
    d = report.digest  # type: ignore[attr-defined]
    assert [e.posting.title for e in d.strong] == [GOOD]
    assert [e.posting.title for e in d.possible] == [OK]
    assert d.possible[0].tier == "warm_intro"
    assert (d.fetched, d.new, d.scored) == (5, 5, 3)
    assert sorted(fake.calls) == sorted([GOOD, OK, WEAK])
    assert report.md_path.read_text().startswith("# Job matches: 2026-11-24")  # type: ignore[attr-defined]
    assert report.html_path.read_text().startswith("<!doctype html>")  # type: ignore[attr-defined]
    assert "Kinaxis" in report.markdown  # type: ignore[attr-defined]

    with Store(cfg.path(cfg.settings.db_path)) as store:
        rules = dict(
            store.conn.execute("SELECT rule, COUNT(*) FROM filter_log GROUP BY rule").fetchall()
        )
        assert rules == {"title_include": 1, "location_exclude": 1}
        run_row = store.conn.execute("SELECT * FROM runs").fetchone()
        assert run_row["status"] == "ok" and run_row["new"] == 5 and run_row["notified"] == 2
        assert run_row["input_tokens"] == 300

    fake2 = scorer()
    report2 = do_run(cfg, fake2, feed(*base_postings()))
    d2 = report2.digest  # type: ignore[attr-defined]
    assert d2.new == 0 and d2.strong == [] and d2.possible == [] and fake2.calls == []
    # One file per day: the second run rewrites it and it still lists the first run's matches.
    assert report2.md_path == report.md_path  # type: ignore[attr-defined]
    day_md = report2.md_path.read_text()  # type: ignore[attr-defined]
    assert GOOD in day_md and OK in day_md
    assert report2.day.new == 5 and report2.day.scored == 3  # type: ignore[attr-defined]


def test_changed_posting_rescored_and_shown_only_if_rises_to_strong(cfg: AppConfig) -> None:
    do_run(cfg, scorer(), feed(*base_postings()))
    next_day(cfg)
    ok_edited = make_posting(OK, company="Beta", platform="lever", job_id="2", description="v2")
    still_possible = do_run(
        cfg, scorer(), feed(*base_postings()[:1], ok_edited, *base_postings()[2:])
    )
    assert still_possible.digest.changed == 1  # type: ignore[attr-defined]
    assert still_possible.digest.possible == []  # type: ignore[attr-defined]

    next_day(cfg)
    ok_v3 = make_posting(OK, company="Beta", platform="lever", job_id="2", description="v3")
    rises = do_run(
        cfg, FakeScorer({OK: 85}), feed(*base_postings()[:1], ok_v3, *base_postings()[2:])
    )
    assert [e.posting.title for e in rises.digest.strong] == [OK]  # type: ignore[attr-defined]


def test_dry_run_commits_nothing_but_keeps_scores(cfg: AppConfig) -> None:
    fake = scorer()
    report = do_run(cfg, fake, feed(*base_postings()), dry_run=True)
    assert report.md_path is None and "Dry run" in report.markdown  # type: ignore[attr-defined]
    with Store(cfg.path(cfg.settings.db_path)) as store:
        assert store.count_postings() == 0
        assert store.conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 3
    # The real run reuses the dry run's scores instead of calling the model again.
    fake2 = scorer()
    report2 = do_run(cfg, fake2, feed(*base_postings()))
    assert fake2.calls == [] and len(report2.digest.strong) == 1  # type: ignore[attr-defined]


def test_more_than_half_of_feeds_failing_fails_the_run(cfg: AppConfig) -> None:
    fetch = feed(*base_postings()[:1], failures={"Beta": "HTTP 500", "Gamma": "HTTP 404"})
    with pytest.raises(RunFailed, match="more than half"):
        do_run(cfg, scorer(), fetch)
    with Store(cfg.path(cfg.settings.db_path)) as store:
        assert store.conn.execute("SELECT status FROM runs").fetchone()[0] == "failed"


def test_one_failed_feed_is_listed_in_footer(cfg: AppConfig) -> None:
    report = do_run(cfg, scorer(), feed(*base_postings()[:1], failures={"Gamma": "HTTP 404"}))
    assert report.digest.failed_companies == {"Gamma": "HTTP 404"}  # type: ignore[attr-defined]
    assert "**Failed to fetch:** Gamma" in report.markdown  # type: ignore[attr-defined]


def test_no_survivors_skips_scorer(cfg: AppConfig) -> None:
    def boom() -> object:
        raise AssertionError("scorer should not start")

    report = run(
        cfg,
        RunOptions(),
        fetch=feed(make_posting("Account Executive", job_id="x")),
        scorer_factory=boom,  # type: ignore[arg-type]
    )
    assert report.digest.scored == 0


def test_invalid_json_stays_pending_and_is_retried(cfg: AppConfig) -> None:
    fake = FakeScorer({GOOD: None})
    report = do_run(cfg, fake, feed(base_postings()[0]))
    assert report.digest.strong == [] and any("invalid JSON" in n for n in report.digest.notes)  # type: ignore[attr-defined]
    report2 = do_run(cfg, FakeScorer({GOOD: 91}), feed(base_postings()[0]))
    assert [e.result.score for e in report2.digest.strong] == [91]  # type: ignore[attr-defined]


class StoppingScorer(FakeScorer):
    def __init__(self, exc: Exception) -> None:
        super().__init__(default=90)
        self.exc = exc

    def complete(self, system: str, user: str, schema=None):  # type: ignore[no-untyped-def]
        if self.calls:
            raise self.exc
        return super().complete(system, user, schema)


@pytest.mark.parametrize("exc", [CostCapReached("cap"), ScorerUnavailable("down")])
def test_scoring_stops_on_cap_or_outage(cfg: AppConfig, exc: Exception) -> None:
    cfg.settings.local_model.max_concurrency = 1
    postings = [make_posting(f"Senior Software Engineer {i}", job_id=str(i)) for i in range(4)]
    report = do_run(cfg, StoppingScorer(exc), feed(*postings))
    d = report.digest  # type: ignore[attr-defined]
    assert d.scored == 1
    assert d.cost_cap_hit is isinstance(exc, CostCapReached)
    assert d.notes
    with Store(cfg.path(cfg.settings.db_path)) as store:
        assert len(store.pending_postings()) == 3  # left for the next run


def test_email_sent_and_recorded(cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    sent: list[str] = []
    report = do_run(cfg, scorer(), feed(*base_postings()), send=lambda s, t, h: sent.append(s))
    assert sent == ["Job matches: 1 strong, 1 possible (Nov 24)"]
    assert report.emailed  # type: ignore[attr-defined]


def test_email_failure_is_retried_next_run(cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")

    def broken(s: str, t: str, h: str) -> None:
        raise OSError("connection refused")

    report = do_run(cfg, scorer(), feed(*base_postings()), send=broken)
    assert not report.emailed  # type: ignore[attr-defined]
    assert report.md_path.exists()  # type: ignore[attr-defined]
    bodies: list[str] = []
    report2 = do_run(cfg, scorer(), feed(*base_postings()), send=lambda s, t, h: bodies.append(t))
    assert report2.emailed and "not emailed yet" in bodies[0] and GOOD in bodies[0]  # type: ignore[attr-defined]


def test_lock_blocks_second_run_and_clears_stale(tmp_path: Path) -> None:
    lock_path = tmp_path / ".lock"
    with RunLock(lock_path), pytest.raises(RunFailed, match="another run"), RunLock(lock_path):
        pass
    assert not lock_path.exists()
    lock_path.write_text("123")
    old = time.time() - 7200
    os.utime(lock_path, (old, old))
    with RunLock(lock_path):
        pass


def test_missing_resume_fails(cfg: AppConfig) -> None:
    cfg.path(cfg.settings.resume_path).unlink()
    with pytest.raises(RunFailed, match=r"resume\.md"):
        do_run(cfg, scorer(), feed())


def test_overflow_matches_are_shown_next_run_without_rescoring(cfg: AppConfig) -> None:
    cfg.settings.digest.max_matches = 2
    add_companies(cfg, *(f"Co{i}" for i in range(3)))
    postings = [
        make_posting(f"Senior Software Engineer {i}", company=f"Co{i}", job_id=str(i))
        for i in range(3)
    ]
    fake = FakeScorer({p.title: 90 - i for i, p in enumerate(postings)})
    first = do_run(cfg, fake, feed(*postings))
    assert len(first.digest.strong) == 2 and first.digest.strong_overflow == 1  # type: ignore[attr-defined]
    next_day(cfg)
    fake2 = FakeScorer()
    second = do_run(cfg, fake2, feed(*postings))
    assert [e.posting.title for e in second.digest.strong] == [postings[2].title]  # type: ignore[attr-defined]
    assert fake2.calls == []  # served from the score cache
    next_day(cfg)
    third = do_run(cfg, FakeScorer(), feed(*postings))
    assert third.digest.strong == []  # type: ignore[attr-defined]


def test_recruiter_messages_for_strong_matches(cfg: AppConfig) -> None:
    fake = scorer()
    fake.message = "Hi, " + " ".join(["fit"] * 30)
    report = do_run(cfg, fake, feed(*base_postings()))
    d = report.digest  # type: ignore[attr-defined]
    assert d.strong[0].message == fake.message
    assert d.possible[0].message is None  # default: strong only
    assert "Recruiter message (draft)" in report.markdown  # type: ignore[attr-defined]
    posted = d.strong[0].posting.posted_at
    assert f"posted {posted:%Y-%m-%d}" in report.markdown  # type: ignore[attr-defined]


def test_recruiter_messages_disabled(cfg: AppConfig) -> None:
    cfg.settings.outreach.enabled = False
    report = do_run(cfg, scorer(), feed(*base_postings()))
    assert "Recruiter message" not in report.markdown  # type: ignore[attr-defined]


def test_scorer_opened_once_for_scoring_and_messages(cfg: AppConfig) -> None:
    from contextlib import contextmanager

    fake = scorer()
    fake.message = "Hi, " + " ".join(["fit"] * 30)
    opened: list[int] = []

    @contextmanager
    def factory():  # type: ignore[no-untyped-def]
        opened.append(1)
        yield fake

    run(cfg, RunOptions(), fetch=feed(*base_postings()), scorer_factory=factory, model_name="fake")
    assert opened == [1]


def test_digest_ties_broken_by_newest(cfg: AppConfig) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    add_companies(cfg, "A", "B", "C")

    older = make_posting(
        "Senior Software Engineer A",
        company="A",
        job_id="a",
        posted_at=now - timedelta(days=20),
    )
    newer = make_posting(
        "Senior Software Engineer B",
        company="B",
        job_id="b",
        posted_at=now - timedelta(days=2),
    )
    best = make_posting(
        "Senior Software Engineer C",
        company="C",
        job_id="c",
        posted_at=now - timedelta(days=25),
    )
    fake = FakeScorer({older.title: 85, newer.title: 85, best.title: 92})
    report = do_run(cfg, fake, feed(older, newer, best))
    assert [e.posting.platform_job_id for e in report.digest.strong] == ["c", "b", "a"]  # type: ignore[attr-defined]


def test_resume_change_rescores_scored_postings(cfg: AppConfig) -> None:
    do_run(cfg, scorer(), feed(*base_postings()))
    fake = scorer()
    unchanged = do_run(cfg, fake, feed(*base_postings()))
    assert fake.calls == []  # same resume: nothing re-scored

    next_day(cfg)
    resume = cfg.path(cfg.settings.resume_path)
    resume.write_text(resume.read_text() + "\nNew: built MCP servers.\n")
    fake2 = FakeScorer({GOOD: 90, OK: 85, WEAK: 45})  # OK rises to strong with the new resume
    report = do_run(cfg, fake2, feed(*base_postings()))
    assert sorted(fake2.calls) == sorted([OK, WEAK])  # GOOD was already shown as strong
    d = report.digest  # type: ignore[attr-defined]
    assert [e.posting.title for e in d.strong] == [OK]  # GOOD was already shown as strong
    assert any("resume changed" in n and "2 previously scored" in n for n in d.notes)
    assert unchanged.digest.notes == []  # type: ignore[attr-defined]

    fake3 = scorer()
    do_run(cfg, fake3, feed(*base_postings()))
    assert fake3.calls == []  # requeue happens once per change


def test_rubric_change_also_rescores(cfg: AppConfig) -> None:
    do_run(cfg, scorer(), feed(*base_postings()))
    rubric = cfg.path(cfg.settings.rubric_path)
    rubric.write_text(
        rubric.read_text().replace("rubric_version: v1-2026-11-24", "rubric_version: v2")
    )
    fake = scorer()
    report = do_run(cfg, fake, feed(*base_postings()))
    assert len(fake.calls) == 2  # the posting shown as strong is skipped
    assert any("rubric changed" in n for n in report.digest.notes)  # type: ignore[attr-defined]


def test_day_digest_collects_matches_from_every_run(cfg: AppConfig) -> None:
    first = make_posting(GOOD, job_id="1")
    do_run(cfg, scorer(), feed(first))
    later = make_posting("Senior Software Engineer, Platform", company="Beta", job_id="9")
    report = do_run(cfg, FakeScorer({later.title: 88}), feed(first, later))
    assert [e.posting.title for e in report.digest.strong] == [later.title]  # type: ignore[attr-defined]
    day = report.day  # type: ignore[attr-defined]
    assert [e.posting.title for e in day.strong] == [GOOD, later.title]  # 90, then 88
    assert day.subject.startswith("Job matches: 2 strong, 0 possible")
    assert "2 strong" in report.html_path.read_text()  # type: ignore[attr-defined]


def test_daily_cap_one_per_company_and_carry_over(cfg: AppConfig) -> None:
    add_companies(cfg, *(f"Co{i}" for i in range(12)))
    postings = [
        make_posting(f"Senior Software Engineer {i}", company=f"Co{i % 12}", job_id=str(i))
        for i in range(14)
    ]  # 12 companies; Co0 and Co1 have two roles each
    first = do_run(cfg, FakeScorer(default=90), feed(*postings))
    d = first.digest  # type: ignore[attr-defined]
    assert len(d.strong) == 10 and len({e.posting.company for e in d.strong}) == 10
    assert d.strong_overflow == 4
    fake = FakeScorer(default=90)
    same_day = do_run(cfg, fake, feed(*postings))
    assert fake.calls == [] and same_day.digest.strong == []  # type: ignore[attr-defined]
    next_day(cfg)
    tomorrow = do_run(cfg, fake, feed(*postings))  # carried-over matches appear
    shown = tomorrow.digest.strong  # type: ignore[attr-defined]
    # The 4 carried over: Co0/Co1's second roles and the two companies that missed the cap.
    assert fake.calls == [] and len(shown) == 4
    companies = {e.posting.company for e in shown}
    assert len(companies) == 4 and {"Co0", "Co1"} <= companies  # equal scores: any 2 others


def test_day_digest_gets_drafts_for_earlier_matches(cfg: AppConfig) -> None:
    first = make_posting(GOOD, job_id="1")
    cfg.settings.outreach.enabled = False
    do_run(cfg, scorer(), feed(first))  # shown without a draft
    cfg.settings.outreach.enabled = True
    fake = FakeScorer()
    fake.message = "Hi, " + " ".join(["fit"] * 30)
    report = do_run(cfg, fake, feed(first))  # nothing new this run
    day = report.day  # type: ignore[attr-defined]
    assert [e.posting.title for e in day.strong] == [GOOD]
    assert day.strong[0].message == fake.message
    assert "Recruiter message (draft)" in report.md_path.read_text()  # type: ignore[attr-defined]


def test_one_real_run_per_day(cfg: AppConfig) -> None:
    from jobscan.pipeline import AlreadyRanToday

    do_run(cfg, scorer(), feed(*base_postings()), force=False)
    with pytest.raises(AlreadyRanToday, match="Already ran today"):
        do_run(cfg, scorer(), feed(*base_postings()), force=False)
    do_run(cfg, scorer(), feed(*base_postings()), dry_run=True, force=False)  # dry runs allowed


def test_postings_from_removed_companies_are_ignored(cfg: AppConfig) -> None:
    gone = make_posting(GOOD, company="Removed Co", job_id="x")
    with Store(cfg.path(cfg.settings.db_path)) as store:
        store.sync_company("Removed Co", [gone])  # queued before the company was removed
        store.commit()
    fake = scorer()
    report = do_run(cfg, fake, feed(make_posting(OK, company="Beta", job_id="2")))
    assert fake.calls == [OK]
    assert [e.posting.company for e in report.digest.possible] == ["Beta"]  # type: ignore[attr-defined]


def test_env_overrides_pick_any_model(root: Path) -> None:
    env = {
        "JOBSCAN_MODEL": "qwen3:8b",
        "JOBSCAN_LLM_BASE_URL": "http://localhost:11434/v1",
        "JOBSCAN_SCORER": "local",
        "JOBSCAN_ANTHROPIC_MODEL": "claude-sonnet-5-5",
    }
    cfg = load_config(root, env=env)
    assert cfg.settings.local_model.model == "qwen3:8b"
    assert cfg.settings.local_model.base_url == "http://localhost:11434/v1"
    assert cfg.settings.anthropic.model == "claude-sonnet-5-5"
    assert load_config(root, env={}).settings.local_model.base_url is None


def test_external_server_skips_vllm(cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    import jobscan.vllm_server as vs
    from jobscan.scorers.vllm_local import LocalVLLMScorer

    monkeypatch.setattr(vs.VLLMServer, "start", lambda self: pytest.fail("started vLLM"))
    monkeypatch.setenv("JOBSCAN_LLM_API_KEY", "sk-test")
    cfg.settings.local_model.base_url = "http://localhost:11434/v1"
    factory, model = pipeline.default_scorer_factory(cfg, keep_server=False, kind="local")
    with factory() as s:
        assert isinstance(s, LocalVLLMScorer) and s.client.api_key == "sk-test"
    assert model() == cfg.settings.local_model.model
