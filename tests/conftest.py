from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from jobscan.models import AppConfig, CompanyConfig, Posting, load_config
from jobscan.scorers.base import BaseScorer, RawResponse, Scorer

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"

COMPANIES_YAML = """
- name: Acme
  platform: greenhouse
  token: acme
  tier: priority
- name: Beta
  platform: lever
  token: beta
  tier: warm_intro
- name: Gamma
  platform: ashby
  token: gamma
  tier: later
- name: Kinaxis
  platform: manual
  careers_url: https://www.kinaxis.com/en/careers
  tier: priority
"""


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    """CLI tests attach handlers to captured streams; drop them so later tests don't
    log into closed files."""
    yield
    import logging

    logging.getLogger("jobscan").handlers.clear()


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A throwaway repo root with fixture filters/settings/rubric and a tiny company list."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    for name in ("filters.yaml", "settings.yaml", "rubric.md"):
        shutil.copy(FIXTURES / "config" / name, cfg_dir / name)
    (cfg_dir / "companies.yaml").write_text(COMPANIES_YAML, encoding="utf-8")
    (cfg_dir / "resume.md").write_text("# Test Person\nSenior Python engineer.\n")
    return tmp_path


@pytest.fixture
def cfg(root: Path) -> AppConfig:
    return load_config(root)


def make_posting(
    title: str = "Senior Software Engineer, Backend",
    *,
    company: str = "Acme",
    platform: str = "greenhouse",
    job_id: str | None = None,
    location: str = "Remote Canada",
    workplace: str | None = "remote",
    countries: list[str] | None = None,
    description: str = "Build backend services in Python.",
    posted_at: datetime | None = None,
) -> Posting:
    return Posting.build(
        platform=platform,
        company=company,
        platform_job_id=job_id or title,
        title=title,
        description=description,
        location_text=location,
        workplace=workplace,
        countries=["CA"] if countries is None else countries,
        url=f"https://example.com/{company}/{job_id or title}".replace(" ", "-"),
        posted_at=posted_at or (datetime.now(UTC) - timedelta(days=4)).replace(microsecond=0),
    )


def output_json(score: int, **over: Any) -> str:
    data = {
        "score": score,
        "verdict": "strong",
        "level": "senior",
        "location_ok": True,
        "reasons": ["Python backend", "LLM platform", "auth"],
        "red_flags": [],
        "resume_angle": "Lead with the Example Payments LLM platform.",
    }
    data.update(over)
    return json.dumps(data)


class FakeScorer(BaseScorer):
    """Returns fixed JSON. Scores come from `scores` (title -> score) or `default`.
    A title mapped to None returns invalid JSON every time."""

    name = "fake"

    def __init__(
        self, scores: dict[str, int | None] | None = None, default: int = 50, model: str = "fake"
    ) -> None:
        self.scores = scores or {}
        self.default = default
        self.model = model
        self.calls: list[str] = []
        # Recruiter mode: the first key found in the resume text sets its score
        # (None: invalid JSON every time); otherwise `default`.
        self.candidate_scores: dict[str, int | None] = {}
        self.prompts: list[str] = []
        self.message = (
            "Hi, I'm interested in this role. At Example Payments I built the LLM platform and "
            "cost dashboards, and at Example Analytics I led the API rebuild. Could we chat? Sam"
        )

    def complete(self, system: str, user: str, schema: dict[str, Any] | None = None) -> RawResponse:
        if schema and "message" in schema.get("properties", {}):
            return RawResponse(text=json.dumps({"message": self.message}), output_tokens=60)
        if schema and "matched_requirements" in schema.get("properties", {}):
            return self._assess(user)
        title = next(line[7:] for line in user.splitlines() if line.startswith("Title: "))
        self.calls.append(title)
        score = self.scores.get(title, self.default)
        if score is None:
            return RawResponse(text="not json", input_tokens=10, output_tokens=2)
        return RawResponse(text=output_json(score), input_tokens=100, output_tokens=40)

    def _assess(self, user: str) -> RawResponse:
        self.prompts.append(user)
        score = next((v for k, v in self.candidate_scores.items() if k in user), self.default)
        if score is None:
            return RawResponse(text="{oops", input_tokens=10, output_tokens=2)
        data = {
            "score": score,
            "verdict": "reject",  # corrected from the score band
            "matched_requirements": ["Python: 5 years", "PostgreSQL: ledger"],
            "missing_requirements": [] if score >= 80 else ["Kubernetes"],
            "strengths": ["Payments experience"],
            "concerns": ["Confirm on-call depth"],
            "summary": f"Scored {score}.",
        }
        return RawResponse(text=json.dumps(data), input_tokens=200, output_tokens=50)


def factory_for(scorer: Scorer) -> Callable[[], Any]:
    @contextmanager
    def factory() -> Iterator[Scorer]:
        yield scorer

    return factory


def companies(cfg: AppConfig) -> list[CompanyConfig]:
    return [c for c in cfg.companies if c.platform != "manual"]
