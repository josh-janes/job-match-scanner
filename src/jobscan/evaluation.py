"""Evaluation harness: how often the scorer agrees with your own labels."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import random
import statistics
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from jobscan.models import Posting, ScoreResult, rubric_version
from jobscan.scorers.base import Scorer
from jobscan.store import Store

log = logging.getLogger(__name__)

LABELS = ["strong", "possible", "weak", "reject"]
ORDINAL = {"reject": 0, "weak": 1, "possible": 2, "strong": 3}
CSV_FIELDS = ["posting_url", "company", "title", "label", "notes"]


class EvalError(Exception):
    pass


@dataclass
class LabelRow:
    posting_url: str
    company: str
    title: str
    label: str
    notes: str = ""


def load_labels(path: Path) -> list[LabelRow]:
    """Labeled rows only; rows with an empty label are skipped (not yet labeled)."""
    if not path.exists():
        raise EvalError(f"missing {path}")
    rows: list[LabelRow] = []
    with path.open(newline="", encoding="utf-8") as fh:
        for i, raw in enumerate(csv.DictReader(fh), start=2):
            label = (raw.get("label") or "").strip().lower()
            if not label:
                continue
            if label not in LABELS:
                raise EvalError(f"{path}:{i}: label must be one of {LABELS}, got {label!r}")
            rows.append(
                LabelRow(
                    posting_url=raw["posting_url"].strip(),
                    company=(raw.get("company") or "").strip(),
                    title=(raw.get("title") or "").strip(),
                    label=label,
                    notes=(raw.get("notes") or "").strip(),
                )
            )
    return rows


def snapshot_path(snapshot_dir: Path, url: str) -> Path:
    return snapshot_dir / f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.json"


def load_snapshot(snapshot_dir: Path, url: str, store: Store | None = None) -> Posting | None:
    """Posting text for a labeled URL: the saved snapshot, else the database (and save it)."""
    path = snapshot_path(snapshot_dir, url)
    if path.exists():
        return Posting.model_validate_json(path.read_text(encoding="utf-8"))
    posting = store.get_posting_by_url(url) if store else None
    if posting:
        save_snapshot(snapshot_dir, posting)
    return posting


def save_snapshot(snapshot_dir: Path, posting: Posting) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    path = snapshot_path(snapshot_dir, posting.url)
    path.write_text(posting.model_dump_json(indent=2), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- metrics


def precision_recall(
    labels: Sequence[str], verdicts: Sequence[str], positive: str = "strong"
) -> tuple[float | None, float | None]:
    tp = sum(1 for lab, v in zip(labels, verdicts, strict=True) if lab == positive == v)
    predicted = sum(1 for v in verdicts if v == positive)
    actual = sum(1 for lab in labels if lab == positive)
    return (tp / predicted if predicted else None, tp / actual if actual else None)


def bootstrap_ci(
    labels: Sequence[str],
    verdicts: Sequence[str],
    *,
    n: int = 1000,
    seed: int = 0,
    positive: str = "strong",
) -> dict[str, tuple[float, float] | None]:
    """95% percentile bootstrap intervals for precision and recall."""
    rng = random.Random(seed)
    pairs = list(zip(labels, verdicts, strict=True))
    precisions: list[float] = []
    recalls: list[float] = []
    for _ in range(n):
        sample = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        p, r = precision_recall([a for a, _ in sample], [b for _, b in sample], positive)
        if p is not None:
            precisions.append(p)
        if r is not None:
            recalls.append(r)

    def interval(values: list[float]) -> tuple[float, float] | None:
        if not values:
            return None
        values.sort()
        return (
            values[int(0.025 * len(values))],
            values[min(len(values) - 1, int(0.975 * len(values)))],
        )

    return {"precision": interval(precisions), "recall": interval(recalls)}


def confusion_matrix(labels: Sequence[str], verdicts: Sequence[str]) -> dict[str, dict[str, int]]:
    cols = [*LABELS, "error"]
    matrix = {lab: dict.fromkeys(cols, 0) for lab in LABELS}
    for lab, v in zip(labels, verdicts, strict=True):
        matrix[lab][v if v in cols else "error"] += 1
    return matrix


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1  # average rank for ties
        i = j + 1
    return ranks


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    if len(x) < 3:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    return cov / (sx * sy) if sx and sy else None


def format_confusion(matrix: dict[str, dict[str, int]]) -> str:
    cols = [*LABELS, "error"]
    width = 9
    out = ["label \\ verdict".ljust(16) + "".join(c.rjust(width) for c in cols)]
    for lab in LABELS:
        out.append(lab.ljust(16) + "".join(str(matrix[lab][c]).rjust(width) for c in cols))
    return "\n".join(out)


# --------------------------------------------------------------------------- run


def _score_all(
    scorer: Scorer, postings: list[Posting], resume: str, rubric: str, concurrency: int
) -> list[ScoreResult]:
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return list(pool.map(lambda p: scorer.score(p, resume, rubric), postings))


def run_eval(
    *,
    labels_path: Path,
    snapshot_dir: Path,
    results_dir: Path,
    store: Store | None,
    scorer_factory: Callable[[], AbstractContextManager[Scorer]],
    model: Callable[[], str],
    resume: str,
    rubric: str,
    stability: bool = True,
    concurrency: int = 8,
    today: date | None = None,
) -> tuple[dict[str, Any], Path]:
    rows = load_labels(labels_path)
    if not rows:
        raise EvalError(
            f"{labels_path} has no labeled rows. Fill in the label column "
            "(strong | possible | weak | reject) first."
        )
    pairs: list[tuple[LabelRow, Posting]] = []
    missing: list[str] = []
    for row in rows:
        posting = load_snapshot(snapshot_dir, row.posting_url, store)
        if posting is None:
            missing.append(row.posting_url)
        else:
            pairs.append((row, posting))
    if not pairs:
        raise EvalError("no labeled row has a snapshot or a matching posting in the database")

    postings = [p for _, p in pairs]
    with scorer_factory() as scorer:
        first = _score_all(scorer, postings, resume, rubric, concurrency)
        second = _score_all(scorer, postings, resume, rubric, concurrency) if stability else None

    labels = [r.label for r, _ in pairs]
    verdicts = [s.verdict for s in first]
    precision, recall = precision_recall(labels, verdicts)
    ok = [(lab, s) for lab, s in zip(labels, first, strict=True) if s.verdict != "error"]
    latencies = [s.latency_s for s in first]
    version = rubric_version(rubric)
    model_name = model()
    metrics: dict[str, Any] = {
        "date": (today or date.today()).isoformat(),
        "model": model_name,
        "rubric_version": version,
        "n": len(pairs),
        "missing_snapshots": missing,
        "strong_precision": precision,
        "strong_recall": recall,
        "ci95": bootstrap_ci(labels, verdicts),
        "confusion": confusion_matrix(labels, verdicts),
        "spearman": spearman([s.score for _, s in ok], [ORDINAL[lab] for lab, _ in ok]),
        "errors": sum(1 for s in first if s.verdict == "error"),
        "cost_usd": sum(s.cost_usd for s in first) + sum(s.cost_usd for s in second or []),
        "median_latency_s": statistics.median(latencies) if latencies else None,
        "verdict_change_rate": (
            sum(1 for a, b in zip(first, second, strict=True) if a.verdict != b.verdict)
            / len(first)
            if second
            else None
        ),
        "rows": [
            {
                "posting_url": r.posting_url,
                "title": p.title,
                "label": r.label,
                "verdict": s.verdict,
                "score": s.score,
                "second_verdict": second[i].verdict if second else None,
            }
            for i, ((r, p), s) in enumerate(zip(pairs, first, strict=True))
        ],
    }
    results_dir.mkdir(parents=True, exist_ok=True)
    safe_model = model_name.replace("/", "_")
    out = results_dir / f"{metrics['date']}-{safe_model}-{version}.json"
    out.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    return metrics, out


def _fmt(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.2f}"


def _fmt_ci(ci: tuple[float, float] | None) -> str:
    return "n/a" if ci is None else f"[{ci[0]:.2f}, {ci[1]:.2f}]"


def format_report(m: dict[str, Any]) -> str:
    lines = [
        f"Evaluated {m['n']} labeled postings with {m['model']} (rubric {m['rubric_version']})",
        f"  strong precision {_fmt(m['strong_precision'])}"
        f" 95% CI {_fmt_ci(m['ci95']['precision'])}",
        f"  strong recall    {_fmt(m['strong_recall'])} 95% CI {_fmt_ci(m['ci95']['recall'])}",
        f"  spearman(score, label) {_fmt(m['spearman'])}",
        f"  cost ${m['cost_usd']:.4f} · median latency {_fmt(m['median_latency_s'])}s"
        f" · errors {m['errors']}",
        f"  verdict change rate between two runs {_fmt(m['verdict_change_rate'])}",
        "",
        format_confusion(m["confusion"]),
    ]
    if m["missing_snapshots"]:
        lines += ["", f"  skipped {len(m['missing_snapshots'])} rows with no snapshot"]
    return "\n".join(lines)


def summary_line(m: dict[str, Any]) -> str:
    return (
        f"{m['date']} {m['model']} {m['rubric_version']} n={m['n']} "
        f"P={_fmt(m['strong_precision'])} R={_fmt(m['strong_recall'])} "
        f"rho={_fmt(m['spearman'])} flip={_fmt(m['verdict_change_rate'])} "
        f"cost=${m['cost_usd']:.4f}"
    )


# --------------------------------------------------------------------------- seeding


def seed_candidates(
    store: Store,
    labels_path: Path,
    snapshot_dir: Path,
    *,
    n: int = 50,
    passes: Callable[[Posting], bool],
    seed: int = 0,
) -> int:
    """Append unlabeled candidate rows (about 70% filter-passing, 30% deliberate bad fits)
    and snapshot their text, so you only have to fill in the label column."""
    existing: set[str] = set()
    if labels_path.exists():
        with labels_path.open(newline="", encoding="utf-8") as fh:
            existing = {r["posting_url"] for r in csv.DictReader(fh)}
    rows = store.conn.execute("SELECT id FROM postings WHERE closed_at IS NULL")
    all_postings = [p for r in rows if (p := store.get_posting(r["id"]))]
    candidates = [p for p in all_postings if p.url not in existing]
    rng = random.Random(seed)
    rng.shuffle(candidates)
    good = [p for p in candidates if passes(p)]
    engineering = [p for p in candidates if not passes(p) and "engineer" in p.title.lower()]
    picked = good[: round(n * 0.7)]
    picked += engineering[: n - len(picked)]
    write_header = not labels_path.exists() or labels_path.stat().st_size == 0
    labels_path.parent.mkdir(parents=True, exist_ok=True)
    with labels_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if write_header:
            writer.writeheader()
        for p in picked:
            save_snapshot(snapshot_dir, p)
            writer.writerow(
                {
                    "posting_url": p.url,
                    "company": p.company,
                    "title": p.title,
                    "label": "",
                    "notes": "",
                }
            )
    return len(picked)
