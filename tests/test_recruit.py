from __future__ import annotations

import csv
import io
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jobscan import cli, pipeline, recruit
from jobscan.models import AppConfig
from jobscan.scorers.base import ScorerUnavailable
from jobscan.store import Store
from tests.conftest import REPO, FakeScorer, factory_for, make_posting

EXAMPLES = REPO / "examples" / "recruit"
RUBRIC = (REPO / "config" / "candidate_rubric.md").read_text(encoding="utf-8")
JOB_TEXT = (EXAMPLES / "job-senior-backend.md").read_text(encoding="utf-8")


def resumes(tmp_path: Path, **files: str) -> Path:
    folder = tmp_path / "resumes"
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / f"{name}.md").write_text(text, encoding="utf-8")
    return folder


def run_screen(
    store: Store, folder: Path, scorer: FakeScorer, **kw: object
) -> recruit.ShortlistOutcome:
    candidates, _ = recruit.load_candidates(folder)
    return recruit.screen(
        candidates,
        recruit.job_from_text(JOB_TEXT),
        store=store,
        get_llm=lambda: scorer,
        model=scorer.model,
        rubric=RUBRIC,
        **kw,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------- inputs


def test_extracts_every_example_format() -> None:
    candidates, skipped = recruit.load_candidates(EXAMPLES / "resumes")
    assert skipped == []
    by_suffix = {c.path.suffix: c.text for c in candidates}
    assert set(by_suffix) == {".md", ".pdf", ".docx"}
    assert "Kinetic Bank" in by_suffix[".pdf"]
    assert "Freightline" in by_suffix[".docx"]


def test_skips_unreadable_and_duplicate_files(tmp_path: Path) -> None:
    folder = resumes(tmp_path, a="Python engineer " * 5, b="Python engineer " * 5)
    (folder / "scan.pdf").write_bytes(b"not a pdf")
    (folder / "notes.xlsx").write_bytes(b"ignored type")
    candidates, skipped = recruit.load_candidates(folder)
    assert [c.name for c in candidates] == ["a"]
    assert any("same text as a.md" in s for s in skipped)
    assert any("scan.pdf" in s for s in skipped)


def test_symlinks_out_of_the_folder_are_skipped(tmp_path: Path) -> None:
    secret = tmp_path / "secret.md"
    secret.write_text("private notes " * 10)
    folder = resumes(tmp_path, real="Python engineer resume. " * 5)
    (folder / "link.md").symlink_to(secret)
    (folder / "linked_dir").symlink_to(tmp_path, target_is_directory=True)
    candidates, _ = recruit.load_candidates(folder)
    assert [c.name for c in candidates] == ["real"]


def test_no_readable_resumes_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "empty.txt").write_text("   ")
    with pytest.raises(recruit.RecruitError, match="no readable resumes"):
        recruit.load_candidates(tmp_path)
    with pytest.raises(recruit.RecruitError, match="does not exist"):
        recruit.load_candidates(tmp_path / "missing")


def test_redacts_contact_info_but_not_dates_or_numbers() -> None:
    text = (
        "Ana Diaz · ana.diaz@example.com · +1 (555) 201-3344 · 555.404.7781\n"
        "linkedin.com/in/ana · https://ana.dev\n"
        "Acme · 2018 - 2021 · served 3,500 rps · 1.2B entries"
    )
    out = recruit.redact_contact_info(text)
    assert "example.com" not in out and "201-3344" not in out and "404.7781" not in out
    assert "linkedin" not in out and "ana.dev" not in out
    assert out.count("[phone]") == 2 and out.count("[link]") == 2
    assert "2018 - 2021" in out and "3,500 rps" in out and "Ana Diaz" in out


def test_job_sources(tmp_path: Path) -> None:
    job = recruit.job_from_text(JOB_TEXT)
    assert job.title == "Senior Backend Engineer, Payments Platform"
    with pytest.raises(recruit.RecruitError, match="too short"):
        recruit.job_from_text("Backend engineer")
    posting = make_posting(description="Build payment services in Python. " * 5)
    from_posting = recruit.job_from_posting(posting)
    assert "Acme" in from_posting.title and "payment services" in from_posting.text
    with Store(tmp_path / "jobs.db") as store:
        with pytest.raises(recruit.RecruitError, match="exactly one"):
            recruit.resolve_job(store, text=JOB_TEXT, posting_id="x")
        with pytest.raises(recruit.RecruitError, match="no posting"):
            recruit.resolve_job(store, posting_id="missing")


# --------------------------------------------------------------------------- screening


def test_ranks_by_score_then_fewer_gaps_and_skips_rejects_in_shortlist(tmp_path: Path) -> None:
    folder = resumes(
        tmp_path,
        alice="Alice: Python, PostgreSQL, payments ledger. " * 3,
        bob="Bob: Python services on GCP. " * 3,
        cara="Cara: React frontend only. " * 3,
    )
    scorer = FakeScorer()
    scorer.candidate_scores = {"Alice": 91, "Bob": 70, "Cara": 20}
    with Store(tmp_path / "jobs.db") as store:
        out = run_screen(store, folder, scorer)
    assert [r.name for r in out.results] == ["alice", "bob", "cara"]
    assert [r.verdict for r in out.results] == ["strong", "possible", "reject"]
    assert [r.name for r in out.shortlist(10)] == ["alice", "bob"]
    assert [r.name for r in out.shortlist(1)] == ["alice"]
    assert out.scored == 3 and out.cached == 0


def test_resume_reaches_model_redacted_and_job_is_shared_prefix(tmp_path: Path) -> None:
    folder = resumes(tmp_path, ana="Ana · ana@example.com · Python payments engineer. " * 2)
    scorer = FakeScorer()
    with Store(tmp_path / "jobs.db") as store:
        run_screen(store, folder, scorer)
    assert "ana@example.com" not in scorer.prompts[0] and "[email]" in scorer.prompts[0]
    candidate = recruit.load_candidates(folder)[0][0]
    system, _ = recruit.build_prompts(candidate, recruit.job_from_text(JOB_TEXT), RUBRIC)
    assert "Fairness rules" in system and "Payments Platform" in system


def test_results_are_cached_per_resume_job_and_rubric(tmp_path: Path) -> None:
    folder = resumes(tmp_path, a="Python engineer with payments. " * 3)
    scorer = FakeScorer()
    with Store(tmp_path / "jobs.db") as store:
        run_screen(store, folder, scorer)
        again = run_screen(store, folder, scorer)
        assert again.cached == 1 and again.scored == 0 and len(scorer.prompts) == 1
        bumped = RUBRIC.replace("c1-2026-11-25", "c2-test")
        candidates, _ = recruit.load_candidates(folder)
        recruit.screen(
            candidates,
            recruit.job_from_text(JOB_TEXT),
            store=store,
            get_llm=lambda: scorer,
            model="fake",
            rubric=bumped,
        )
    assert len(scorer.prompts) == 2


def test_cache_hit_never_starts_the_model(tmp_path: Path) -> None:
    folder = resumes(tmp_path, a="Python engineer with payments. " * 3)
    with Store(tmp_path / "jobs.db") as store:
        run_screen(store, folder, FakeScorer())
        candidates, _ = recruit.load_candidates(folder)

        def boom() -> FakeScorer:
            raise AssertionError("model started for a cached result")

        out = recruit.screen(
            candidates,
            recruit.job_from_text(JOB_TEXT),
            store=store,
            get_llm=boom,
            model="fake",
            rubric=RUBRIC,
        )
    assert out.cached == 1


def test_invalid_json_twice_is_an_error_and_not_cached(tmp_path: Path) -> None:
    folder = resumes(tmp_path, bad="Broken resume text here. " * 3, good="Good Python dev. " * 3)
    scorer = FakeScorer()
    scorer.candidate_scores = {"Broken": None}
    with Store(tmp_path / "jobs.db") as store:
        out = run_screen(store, folder, scorer)
        assert [r.name for r in out.errors] == ["bad"] and [r.name for r in out.results] == ["good"]
        assert any("invalid JSON" in n for n in out.notes)
        scorer.candidate_scores = {}
        retry = run_screen(store, folder, scorer)
    assert retry.scored == 1 and retry.cached == 1 and not retry.errors


def test_provider_outage_stops_screening(tmp_path: Path) -> None:
    folder = resumes(tmp_path, **{f"c{i}": f"Candidate {i} Python. " * 3 for i in range(5)})

    class Down(FakeScorer):
        def complete(self, *a: object, **k: object) -> object:  # type: ignore[override]
            raise ScorerUnavailable("server down")

    with Store(tmp_path / "jobs.db") as store:
        out = run_screen(store, folder, Down(), concurrency=1)
    assert out.results == [] and out.scored == 0
    assert any("server down" in n for n in out.notes)
    assert any("5 resumes were not screened" in n for n in out.notes)


def test_progress_reports_every_resume(tmp_path: Path) -> None:
    folder = resumes(tmp_path, a="Python a. " * 5, b="Python b. " * 5)
    seen: list[tuple[int, int]] = []
    with Store(tmp_path / "jobs.db") as store:
        run_screen(store, folder, FakeScorer(), progress=lambda d, t: seen.append((d, t)))
    assert seen[0] == (0, 2) and seen[-1] == (2, 2)


# --------------------------------------------------------------------------- reports


def test_reports(tmp_path: Path) -> None:
    folder = resumes(tmp_path, alice="Alice Python payments. " * 3, cara="Cara | React. " * 3)
    scorer = FakeScorer()
    scorer.candidate_scores = {"Alice": 92, "Cara": 30}
    with Store(tmp_path / "jobs.db") as store:
        out = run_screen(store, folder, scorer)
    paths = recruit.write_reports(out, tmp_path / "shortlists", top_n=5)
    md = paths["md"].read_text(encoding="utf-8")
    assert md.startswith("# Shortlist: Senior Backend Engineer, Payments Platform")
    assert "First-pass AI screen" in md and "## 1. alice · 92 strong" in md
    assert "## Not shortlisted" in md and "| cara | 30 reject |" in md
    rows = list(csv.DictReader(io.StringIO(paths["csv"].read_text(encoding="utf-8"))))
    assert [r["candidate"] for r in rows] == ["alice", "cara"] and rows[0]["rank"] == "1"
    assert "<table>" in paths["html"].read_text(encoding="utf-8")
    assert paths["md"].name.startswith("senior-backend-engineer-payments-platform-")


# --------------------------------------------------------------------------- CLI


def test_shortlist_command(root: Path, cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copy(REPO / "config" / "candidate_rubric.md", root / "config")
    scorer = FakeScorer(default=85)
    monkeypatch.setattr(
        pipeline,
        "default_scorer_factory",
        lambda *a, **k: (factory_for(scorer), lambda: "fake"),
    )
    runner = CliRunner()
    args = ["shortlist", "--resumes", str(EXAMPLES / "resumes"), "--root", str(root)]
    result = runner.invoke(cli.app, [*args, "--job", str(EXAMPLES / "job-senior-backend.md")])
    assert result.exit_code == 0, result.output
    assert "screening 5 resumes" in result.output and "report:" in result.output
    assert len(list((root / "shortlists").glob("*.csv"))) == 1

    missing = runner.invoke(cli.app, args)
    assert missing.exit_code == 1 and "exactly one job" in missing.output
