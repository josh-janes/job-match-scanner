from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobscan.models import Posting, ScoreResult
from jobscan.store import Store
from tests.conftest import make_posting


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "data" / "jobs.db")


def edited(p: Posting, description: str) -> Posting:
    return make_posting(
        p.title, company=p.company, job_id=p.platform_job_id, description=description
    )


def result_for(
    p: Posting, verdict: str = "strong", score: int = 85, model: str = "m"
) -> ScoreResult:
    return ScoreResult(
        posting_id=p.id,
        content_hash=p.content_hash,
        model=model,
        rubric_version="v1",
        score=score,
        verdict=verdict,  # type: ignore[arg-type]
        resume_hash="r1",
    )


def test_new_then_unchanged(store: Store) -> None:
    a, b = make_posting(job_id="a"), make_posting(job_id="b")
    first = store.sync_company("Acme", [a, b, a])  # duplicate ids in one feed are ignored
    assert [p.id for p in first.new] == [a.id, b.id]
    second = store.sync_company("Acme", [a, b])
    assert second.new == [] and second.changed == []
    assert store.count_postings() == 2
    assert store.get_posting(a.id) == a


def test_changed_is_marked_pending(store: Store) -> None:
    a = make_posting(job_id="a")
    store.sync_company("Acme", [a])
    store.clear_pending(a.id)
    assert store.pending_postings() == []
    a2 = edited(a, "New description")
    result = store.sync_company("Acme", [a2])
    assert result.changed == [a2] and result.new == []
    assert [p.id for p in store.pending_postings()] == [a.id]
    assert store.get_posting(a.id).description == "New description"  # type: ignore[union-attr]


def test_closed_after_two_missed_runs_and_reopened(store: Store) -> None:
    a, b = make_posting(job_id="a"), make_posting(job_id="b")
    store.sync_company("Acme", [a, b])
    assert store.sync_company("Acme", [a]).closed == 0
    state = store.posting_state(b.id)
    assert state is not None and state["missed_runs"] == 1 and state["closed_at"] is None
    assert store.sync_company("Acme", [a]).closed == 1
    assert store.posting_state(b.id)["closed_at"] is not None  # type: ignore[index]
    assert store.count_postings(open_only=True) == 1
    # Other companies are untouched by Acme's feed.
    store.sync_company("Beta", [make_posting(company="Beta", job_id="x")])
    assert store.sync_company("Acme", [a, b]).new == []  # reappears: reopened, not new
    assert store.posting_state(b.id)["closed_at"] is None  # type: ignore[index]


def test_score_cache_ignores_errors_and_other_versions(store: Store) -> None:
    a = make_posting(job_id="a")
    store.sync_company("Acme", [a])
    store.save_score(result_for(a, verdict="error", score=0), "r1")
    assert store.cached_score(a, "m", "v1", "r1") is None
    store.save_score(result_for(a), "r1")
    cached = store.cached_score(a, "m", "v1", "r1")
    assert cached is not None and cached.verdict == "strong"
    assert store.cached_score(a, "m", "v2", "r1") is None
    assert store.cached_score(a, "m", "v1", "other-resume") is None
    assert store.cached_score(a, "other", "v1", "r1") is None
    a2 = edited(a, "changed")
    assert store.cached_score(a2, "m", "v1", "r1") is None
    assert store.previous_verdict(a.id, a2.content_hash) == "strong"


def test_notifications(store: Store) -> None:
    a = make_posting(job_id="a")
    store.sync_company("Acme", [a])
    assert store.notified_verdicts(a.id) == set()
    store.record_notification(a.id, "digest", "strong", "r1")
    assert store.notified_verdicts(a.id) == {"strong"}
    assert store.unsent_email_ids() == [a.id]
    store.record_notification(a.id, "email", "strong", "r1")
    assert store.unsent_email_ids() == []
    assert store.notified_verdicts(a.id, "email") == {"strong"}


def test_runs(store: Store) -> None:
    store.start_run("r1", dry_run=False)
    store.finish_run("r1", "ok", fetched=10, errors=["x"])
    run = store.get_run("r1")
    assert run is not None and run["fetched"] == 10 and run["status"] == "ok"
    assert run["errors"] == '["x"]'
    with pytest.raises(ValueError):
        store.finish_run("r1", "ok", bogus=1)
    assert store.get_run("missing") is None


def test_import_scores_from(store: Store, tmp_path: Path) -> None:
    a = make_posting(job_id="a")
    other = Store(tmp_path / "other.db")
    other.save_score(result_for(a), None)
    other.save_score(result_for(a, verdict="error"), None)
    other.commit()
    other.close()
    assert store.import_scores_from(tmp_path / "other.db") == 1
    assert store.import_scores_from(tmp_path / "other.db") == 0  # no duplicates


def test_prune_if_large(store: Store) -> None:
    a = make_posting(job_id="a", description="x" * 5000)
    store.sync_company("Acme", [a])
    long_ago = (datetime.now(UTC) - timedelta(days=200)).isoformat()
    store.conn.execute("UPDATE postings SET closed_at = ?", (long_ago,))
    store.commit()
    assert store.prune_if_large(max_mb=1000) == 0
    assert store.prune_if_large(max_mb=0) == 1
    assert store.get_posting(a.id).description == ""  # type: ignore[union-attr]


def test_transaction_rolls_back(store: Store) -> None:
    with pytest.raises(RuntimeError), store.transaction():
        store.sync_company("Acme", [make_posting(job_id="a")])
        raise RuntimeError
    assert store.count_postings() == 0
    with store.transaction():
        store.sync_company("Acme", [make_posting(job_id="a")])
    assert store.count_postings() == 1


def test_migration_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "jobs.db"
    with Store(path) as s:
        s.sync_company("Acme", [make_posting(job_id="a")])
        s.commit()
    with Store(path) as s:
        assert s.count_postings() == 1


def test_requeue_scored_and_last_run_inputs(store: Store) -> None:
    a, b, c = make_posting(job_id="a"), make_posting(job_id="b"), make_posting(job_id="c")
    store.sync_company("Acme", [a, b, c])
    for p in (a, b, c):
        store.clear_pending(p.id)
    store.save_score(result_for(a), "r1")
    store.save_score(result_for(b, verdict="error"), "r1")  # never scored successfully
    store.save_score(result_for(c), "r1")
    store.record_notification(c.id, "digest", "strong", "r1")  # already shown as strong
    assert store.requeue_scored() == 1
    assert [p.id for p in store.pending_postings()] == [a.id]
    assert store.last_run_inputs("now") is None
    store.start_run("old", dry_run=False, resume_hash="h1", rubric_version="v1")
    store.finish_run("old", "ok")
    store.start_run("now", dry_run=False, resume_hash="h2", rubric_version="v1")
    assert store.last_run_inputs("now") == ("h1", "v1")


def test_search_postings_ranks_title_matches_and_escapes_wildcards(tmp_path: Path) -> None:
    title_hit = make_posting(
        "Platform Engineer", job_id="1", posted_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    desc_hit = make_posting(
        "Analyst",
        job_id="2",
        description="Work with the platform engineer team.",
        posted_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    other = make_posting("Designer", job_id="3", description="100% remote_first")
    with Store(tmp_path / "jobs.db") as store:
        store.sync_company("Acme", [title_hit, desc_hit, other])
        assert [p.title for p in store.search_postings("platform engineer")] == [
            "Platform Engineer",
            "Analyst",
        ]
        assert [p.title for p in store.search_postings("100%")] == ["Designer"]
        assert store.search_postings("0%_r") == []  # % and _ are literal, not wildcards
        assert store.search_postings("", company="nobody") == []
        assert len(store.search_postings(limit=2)) == 2
