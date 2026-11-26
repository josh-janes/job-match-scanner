from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from jobscan import mcp_server, pipeline
from jobscan.fetchers.base import FetchOutcome
from jobscan.models import AppConfig
from jobscan.store import Store
from tests.conftest import REPO, FakeScorer, factory_for, make_posting

pytestmark = pytest.mark.anyio

EXAMPLES = REPO / "examples" / "recruit"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def scorer() -> FakeScorer:
    return FakeScorer({"Senior Software Engineer, Backend": 88}, default=40)


@pytest.fixture
def mcp_cfg(cfg: AppConfig, root: Path) -> AppConfig:
    shutil.copy(REPO / "config" / "candidate_rubric.md", root / "config")
    shutil.copytree(EXAMPLES, root / "examples" / "recruit")
    return cfg


def server(cfg: AppConfig, scorer: FakeScorer) -> Any:
    return mcp_server.build_server(cfg, scorer_factory=factory_for(scorer), model_name="fake")


def seed(cfg: AppConfig) -> list[str]:
    posts = [
        make_posting(description="Python payments platform with PostgreSQL. " * 3),
        make_posting("Staff Data Scientist", job_id="ds", description="Research models."),
    ]
    with Store(cfg.path(cfg.settings.db_path)) as store:
        store.sync_company("Acme", posts)
        store.commit()
    return [p.id for p in posts]


async def call(client: Client, name: str, **args: Any) -> Any:
    result = await client.call_tool(name, args)
    assert not result.is_error, result.content
    return result.structured_content


async def test_lists_tools_with_annotations(mcp_cfg: AppConfig, scorer: FakeScorer) -> None:
    async with Client(server(mcp_cfg, scorer)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {
        "scan_jobs",
        "list_matches",
        "search_postings",
        "get_posting",
        "score_posting",
        "draft_recruiter_message",
        "list_companies",
        "shortlist_candidates",
        "server_status",
        "release_model",
    }
    assert tools["search_postings"].annotations.read_only_hint is True
    assert tools["scan_jobs"].annotations.open_world_hint is True
    assert tools["shortlist_candidates"].output_schema is not None
    assert "resumes_path" in tools["shortlist_candidates"].input_schema["required"]


async def test_search_get_score_and_draft(mcp_cfg: AppConfig, scorer: FakeScorer) -> None:
    pid, _ = seed(mcp_cfg)
    async with Client(server(mcp_cfg, scorer)) as client:
        found = (await call(client, "search_postings", query="payments postgresql"))["result"]
        assert [p["posting_id"] for p in found] == [pid] and found[0]["score"] is None

        scored = await call(client, "score_posting", posting_id=pid)
        assert scored["score"] == 88 and scored["verdict"] == "strong"

        detail = await call(client, "get_posting", posting_id=pid)
        assert detail["score"] == 88 and detail["open"] and "PostgreSQL" in detail["description"]

        draft = await call(client, "draft_recruiter_message", posting_id=pid)
        assert draft["message"].startswith("Hi") and draft["cached"] is False
        again = await call(client, "draft_recruiter_message", posting_id=pid)
        assert again["cached"] is True

        missing = await client.call_tool("get_posting", {"posting_id": "nope"})
        assert missing.is_error and "search_postings" in missing.content[0].text


async def test_scan_jobs_and_list_matches(
    mcp_cfg: AppConfig, scorer: FakeScorer, monkeypatch: pytest.MonkeyPatch
) -> None:
    posting = make_posting()
    outcome = FetchOutcome(postings={"Acme": [posting], "Beta": [], "Gamma": []})
    real_run = pipeline.run
    monkeypatch.setattr(
        mcp_server,
        "run_pipeline",
        lambda cfg, opts, **kw: real_run(cfg, opts, fetch=lambda *_: outcome, **kw),
    )
    async with Client(server(mcp_cfg, scorer)) as client:
        first = await call(client, "scan_jobs")
        assert first["ran"] and [m["title"] for m in first["strong"]] == [posting.title]
        assert first["strong"][0]["recruiter_message"]

        second = await call(client, "scan_jobs")
        assert second["ran"] is False and "Already ran today" in second["message"]

        matches = (await call(client, "list_matches"))["result"]
        assert [m["posting_id"] for m in matches] == [posting.id]

        digest = await client.read_resource(f"jobscan://digest/{first['digest_path'][-13:-3]}")
        assert posting.title in digest.contents[0].text


async def test_shortlist_candidates(mcp_cfg: AppConfig, scorer: FakeScorer) -> None:
    scorer.candidate_scores = {"Ledgerly": 93, "Brightside": 25}
    async with Client(server(mcp_cfg, scorer)) as client:
        out = await call(
            client,
            "shortlist_candidates",
            resumes_path="examples/recruit/resumes",
            job_path="examples/recruit/job-senior-backend.md",
            top_n=2,
        )
    assert out["screened"] == 5 and out["shortlist"][0]["candidate"] == "alex-rivera"
    assert len(out["shortlist"]) == 2 and out["not_shortlisted"][-1]["candidate"] == "jordan-lee"
    assert Path(out["report_csv"]).exists() and "not a hiring decision" in out["disclaimer"]


async def test_shortlist_refuses_paths_outside_allowed_dirs(
    mcp_cfg: AppConfig, scorer: FakeScorer, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("elsewhere")
    async with Client(server(mcp_cfg, scorer)) as client:
        for path in (str(outside), "examples/../config", "/etc"):
            result = await client.call_tool(
                "shortlist_candidates", {"resumes_path": path, "job_description": "x " * 30}
            )
            assert result.is_error and "outside the folders" in result.content[0].text


async def test_allowed_dirs_env_extends_roots(
    mcp_cfg: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    extra = tmp_path_factory.mktemp("cvs")
    monkeypatch.setenv("JOBSCAN_MCP_ALLOWED_DIRS", str(extra))
    assert mcp_server.resolve_allowed(mcp_cfg, str(extra / "a.pdf")) == (extra / "a.pdf").resolve()


async def test_status_release_and_companies(mcp_cfg: AppConfig, scorer: FakeScorer) -> None:
    pid, _ = seed(mcp_cfg)
    async with Client(server(mcp_cfg, scorer)) as client:
        status = await call(client, "server_status")
        assert status["model_loaded"] is False and status["open_postings"] == 2
        await call(client, "score_posting", posting_id=pid)
        assert (await call(client, "server_status"))["model_loaded"] is True
        assert (await call(client, "release_model"))["result"] == "model server stopped"
        companies = (await call(client, "list_companies", tier="priority"))["result"]
    assert [c["name"] for c in companies] == ["Acme", "Kinaxis"]
