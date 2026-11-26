from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from jobscan import cli, pipeline
from jobscan.fetchers.base import FetchOutcome
from jobscan.models import ConfigError
from jobscan.store import Store
from tests.conftest import FakeScorer, factory_for, load_fixture, make_posting

runner = CliRunner()


def test_find_root(root: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    (root / "config" / "sub").mkdir()
    assert cli.find_root(root / "config" / "sub") == root
    with pytest.raises(ConfigError):
        cli.find_root(tmp_path_factory.mktemp("empty"))


def test_validate_config_offline(root: Path) -> None:
    result = runner.invoke(cli.app, ["validate-config", "--offline", "--root", str(root)])
    assert result.exit_code == 0, result.output
    assert "config OK: 4 companies" in result.output and "all checks passed" in result.output


def test_validate_config_flags_problems(root: Path) -> None:
    (root / "config" / "resume.md").unlink()
    (root / "config" / "companies.yaml").write_text(
        "- name: Brex\n  platform: ashby\n  token: brex\n  tier: later\n"
    )
    result = runner.invoke(cli.app, ["validate-config", "--offline", "--root", str(root)])
    assert result.exit_code == 1
    assert "do-not-add" in result.output and "resume.md" in result.output


@respx.mock
def test_validate_config_pings_feeds(root: Path) -> None:
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true").respond(
        json=load_fixture("greenhouse_normal.json")
    )
    respx.get("https://api.lever.co/v0/postings/beta?mode=json").respond(json=[])
    respx.get(
        "https://api.ashbyhq.com/posting-api/job-board/gamma?includeCompensation=true"
    ).respond(404)
    result = runner.invoke(cli.app, ["validate-config", "--root", str(root)])
    assert result.exit_code == 1
    assert "ok    Acme" in result.output and "WARN  Beta" in result.output
    assert "FAIL  Gamma" in result.output and "manual Kinaxis" in result.output


def test_bad_config_exits_nonzero(root: Path) -> None:
    (root / "config" / "filters.yaml").write_text("title_include: ['(unclosed']\n")
    result = runner.invoke(cli.app, ["validate-config", "--offline", "--root", str(root)])
    assert result.exit_code == 1 and "bad regex" in result.output


@respx.mock
def test_fetch_command(root: Path) -> None:
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true").respond(
        json=load_fixture("greenhouse_normal.json")
    )
    result = runner.invoke(cli.app, ["fetch", "--company", "acme", "--root", str(root)])
    assert result.exit_code == 0, result.output
    assert "3 postings from Acme (greenhouse:acme)" in result.output
    as_json = runner.invoke(cli.app, ["fetch", "--company", "Acme", "--json", "--root", str(root)])
    assert '"platform": "greenhouse"' in as_json.output
    manual = runner.invoke(cli.app, ["fetch", "--company", "Kinaxis", "--root", str(root)])
    assert manual.exit_code == 1 and "manual" in manual.output
    unknown = runner.invoke(cli.app, ["fetch", "--company", "Nope", "--root", str(root)])
    assert unknown.exit_code == 1


def _patch_pipeline(monkeypatch: pytest.MonkeyPatch, fake: FakeScorer) -> None:
    def fetch(companies: list, settings: object) -> FetchOutcome:  # type: ignore[type-arg]
        return FetchOutcome(postings={"Acme": [make_posting(job_id="1")]})

    def factory(cfg: object, *, keep_server: bool, kind: str) -> tuple[Callable, Callable]:  # type: ignore[type-arg]
        return factory_for(fake), lambda: "fake"

    monkeypatch.setattr(pipeline, "fetch_all", fetch)
    monkeypatch.setattr(pipeline, "default_scorer_factory", factory)


def test_run_dry_run_and_real(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeScorer(default=92)
    _patch_pipeline(monkeypatch, fake)
    original = pipeline.run

    def run_with_fake_fetch(cfg, opts, **kw):  # type: ignore[no-untyped-def]
        return original(cfg, opts, fetch=pipeline.fetch_all, **kw)

    monkeypatch.setattr(pipeline, "run", run_with_fake_fetch)
    dry = runner.invoke(cli.app, ["run", "--dry-run", "--open", "--root", str(root)])
    assert dry.exit_code == 0, dry.output
    assert "Dry run" in dry.output and "STRONG" in dry.output and "--open ignored" in dry.output
    real = runner.invoke(cli.app, ["run", "--root", str(root)])
    assert real.exit_code == 0, real.output
    assert "digest:" in real.output


def test_score_command(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeScorer(default=77)
    _patch_pipeline(monkeypatch, fake)
    p = make_posting(job_id="1")
    with Store(root / "data" / "jobs.db") as store:
        store.sync_company("Acme", [p])
        store.commit()
    result = runner.invoke(cli.app, ["score", "--posting-id", p.id, "--root", str(root)])
    assert result.exit_code == 0, result.output
    assert '"verdict": "possible"' in result.output
    missing = runner.invoke(cli.app, ["score", "--posting-id", "nope", "--root", str(root)])
    assert missing.exit_code == 1


def test_eval_command_seed_and_no_labels(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch, FakeScorer())
    with Store(root / "data" / "jobs.db") as store:
        store.sync_company("Acme", [make_posting(job_id=str(i)) for i in range(5)])
        store.commit()
    seeded = runner.invoke(cli.app, ["eval", "--seed", "3", "--root", str(root)])
    assert seeded.exit_code == 0, seeded.output and "added 3 unlabeled rows" in seeded.output
    no_labels = runner.invoke(cli.app, ["eval", "--root", str(root)])
    assert no_labels.exit_code == 1 and "no labeled rows" in no_labels.output


def test_secret_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-123456")  # gitleaks:allow (fake key)
    f = cli._SecretFilter()
    record = logging.LogRecord("x", logging.INFO, "", 0, "key=%s", ("sk-secret-123456",), None)
    f.filter(record)
    assert record.getMessage() == "key=***"


def test_message_command(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeScorer()
    fake.message = "Hi, " + " ".join(["fit"] * 30)
    _patch_pipeline(monkeypatch, fake)
    p = make_posting(job_id="1")
    with Store(root / "data" / "jobs.db") as store:
        store.sync_company("Acme", [p])
        store.commit()
    result = runner.invoke(cli.app, ["message", "--posting-id", p.id, "--root", str(root)])
    assert result.exit_code == 0, result.output
    assert fake.message in result.output and p.url in result.output
    fake.message = "Hi, " + " ".join(["new"] * 30)
    cached = runner.invoke(cli.app, ["message", "--posting-id", p.id, "--root", str(root)])
    assert "fit fit" in cached.output  # served from cache
    fresh = runner.invoke(
        cli.app, ["message", "--posting-id", p.id, "--fresh", "--root", str(root)]
    )
    assert "new new" in fresh.output
    missing = runner.invoke(cli.app, ["message", "--posting-id", "nope", "--root", str(root)])
    assert missing.exit_code == 1
