from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

import pytest

from jobscan import evaluation as ev
from jobscan.store import Store
from tests.conftest import FakeScorer, factory_for, make_posting

RUBRIC = "rubric_version: v-test\n"


def test_precision_recall_and_confusion() -> None:
    labels = ["strong", "strong", "possible", "reject", "weak"]
    verdicts = ["strong", "possible", "strong", "reject", "error"]
    assert ev.precision_recall(labels, verdicts) == (0.5, 0.5)
    assert ev.precision_recall(["weak"], ["weak"]) == (None, None)
    m = ev.confusion_matrix(labels, verdicts)
    assert m["strong"]["strong"] == 1 and m["weak"]["error"] == 1
    assert "label \\ verdict" in ev.format_confusion(m)


def test_bootstrap_ci_brackets_point_estimate() -> None:
    labels = ["strong"] * 10 + ["weak"] * 10
    verdicts = ["strong"] * 8 + ["weak"] * 2 + ["strong"] * 2 + ["weak"] * 8
    ci = ev.bootstrap_ci(labels, verdicts, n=500)
    lo, hi = ci["precision"]  # type: ignore[misc]
    assert lo <= 0.8 <= hi and lo >= 0 and hi <= 1
    assert ev.bootstrap_ci(["weak"], ["weak"], n=10) == {"precision": None, "recall": None}


def test_spearman() -> None:
    assert ev.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert ev.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert ev.spearman([1, 1, 2, 3], [0, 0, 1, 1]) == pytest.approx(0.9428, abs=1e-3)
    assert ev.spearman([1, 2], [1, 2]) is None
    assert ev.spearman([1, 1, 1], [1, 2, 3]) is None


def write_labels(path: Path, rows: list[tuple[str, str, str]]) -> None:
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(ev.CSV_FIELDS)
        for url, title, label in rows:
            w.writerow([url, "Acme", title, label, ""])


def test_load_labels_validates(tmp_path: Path) -> None:
    path = tmp_path / "labels.csv"
    write_labels(path, [("u1", "t", "strong"), ("u2", "t", ""), ("u3", "t", "maybe")])
    with pytest.raises(ev.EvalError, match="label must be one of"):
        ev.load_labels(path)
    write_labels(path, [("u1", "t", "Strong"), ("u2", "t", "")])
    assert [r.label for r in ev.load_labels(path)] == ["strong"]
    with pytest.raises(ev.EvalError):
        ev.load_labels(tmp_path / "missing.csv")


def test_run_eval_end_to_end(tmp_path: Path) -> None:
    snaps, results = tmp_path / "snapshots", tmp_path / "results"
    store = Store(tmp_path / "jobs.db")
    good = make_posting("Senior Backend Engineer", job_id="g")
    bad = make_posting("Staff Engineer", job_id="b")
    unknown_url = "https://example.com/gone"
    ev.save_snapshot(snaps, good)  # from a snapshot
    store.sync_company("Acme", [bad])  # from the database (and snapshotted on use)
    labels = tmp_path / "labels.csv"
    write_labels(
        labels,
        [
            (good.url, good.title, "strong"),
            (bad.url, bad.title, "reject"),
            (unknown_url, "x", "weak"),
        ],
    )
    fake = FakeScorer({good.title: 88, bad.title: 20})
    metrics, out = ev.run_eval(
        labels_path=labels,
        snapshot_dir=snaps,
        results_dir=results,
        store=store,
        scorer_factory=factory_for(fake),
        model=lambda: "org/model",
        resume="resume",
        rubric=RUBRIC,
        today=date(2026, 11, 24),
    )
    assert metrics["n"] == 2 and metrics["missing_snapshots"] == [unknown_url]
    assert metrics["strong_precision"] == 1.0 and metrics["strong_recall"] == 1.0
    assert metrics["verdict_change_rate"] == 0.0 and len(fake.calls) == 4
    assert out.name == "2026-11-24-org_model-v-test.json"
    assert json.loads(out.read_text())["confusion"]["reject"]["reject"] == 1
    assert ev.snapshot_path(snaps, bad.url).exists()
    report = ev.format_report(metrics)
    assert "strong precision 1.00" in report and "skipped 1 rows" in report
    assert ev.summary_line(metrics).startswith("2026-11-24 org/model v-test n=2 P=1.00")


def test_run_eval_requires_labels(tmp_path: Path) -> None:
    labels = tmp_path / "labels.csv"
    write_labels(labels, [("u", "t", "")])
    with pytest.raises(ev.EvalError, match="no labeled rows"):
        ev.run_eval(
            labels_path=labels,
            snapshot_dir=tmp_path,
            results_dir=tmp_path,
            store=None,
            scorer_factory=factory_for(FakeScorer()),
            model=lambda: "m",
            resume="",
            rubric=RUBRIC,
        )


def test_seed_candidates(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    postings = [make_posting(f"Senior Engineer {i}", job_id=str(i)) for i in range(10)]
    postings += [make_posting(f"Staff Engineer {i}", job_id=f"s{i}") for i in range(10)]
    store.sync_company("Acme", postings)
    labels = tmp_path / "labels.csv"
    n = ev.seed_candidates(
        store, labels, tmp_path / "snaps", n=10, passes=lambda p: "Senior" in p.title
    )
    assert n == 10
    rows = list(csv.DictReader(labels.open()))
    assert len(rows) == 10 and all(r["label"] == "" for r in rows)
    assert sum("Senior" in r["title"] for r in rows) == 7
    # Already-listed URLs are skipped; with no bad fits left only the 70% share is added.
    assert ev.seed_candidates(store, labels, tmp_path / "snaps", n=10, passes=lambda p: True) == 7
    assert len({r["posting_url"] for r in csv.DictReader(labels.open())}) == 17
