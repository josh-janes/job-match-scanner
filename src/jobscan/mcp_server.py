"""MCP server: jobscan's job search and recruiter tools for Claude Code and other agents.

Run with `jobscan mcp` (stdio) or `jobscan mcp --transport streamable-http`. Each tool is a
thin layer over the same functions the CLI uses. Tools return typed results (MCP structured
output), report expected failures as tool errors the agent can read, and only read files
inside `mcp.allowed_dirs`. The model server starts on the first tool call that needs it and
stays up until the MCP session ends (or `release_model` is called), so later calls are fast.
"""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, asynccontextmanager, closing
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any

import anyio
import anyio.from_thread
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from jobscan import recruit
from jobscan.models import AppConfig, ConfigError, Posting, ScoreResult
from jobscan.outreach import MessageError, message_key, write_message
from jobscan.pipeline import (
    AlreadyRanToday,
    LazyScorer,
    RunFailed,
    RunOptions,
    _read_inputs,
    default_scorer_factory,
    scorer_model_name,
)
from jobscan.pipeline import run as run_pipeline
from jobscan.scorers.base import CostCapReached, Scorer, ScorerUnavailable
from jobscan.store import Store

log = logging.getLogger(__name__)

INSTRUCTIONS = """jobscan has two modes.

Job seeker: `scan_jobs` fetches new postings from the configured companies, scores them
against the user's resume with an LLM and writes today's digest (one real scan per day).
Use `list_matches` for today's results, `search_postings` / `get_posting` to explore stored
postings, `score_posting` to score one, and `draft_recruiter_message` for an outreach draft.

Recruiter: `shortlist_candidates` ranks a folder of resumes against one job description
(a file, pasted text, or a stored posting id) and writes Markdown, HTML and CSV reports.
Screening is a first pass to decide what to read first; present it that way, and never as a
hiring decision.

Scoring tools start the model on first use, which can take a few minutes; later calls reuse
it. `server_status` shows the configured model and whether it is running."""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
LOCAL_WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


# --------------------------------------------------------------------------- result types


class Match(BaseModel):
    posting_id: str
    title: str
    company: str
    url: str
    location: str
    posted: date | None = None
    score: int
    verdict: str
    reasons: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)
    resume_angle: str = ""
    recruiter_message: str | None = None


class ScanResult(BaseModel):
    ran: bool = Field(description="False when today's scan already ran and force was not set")
    message: str
    run_id: str | None = None
    digest_path: str | None = None
    fetched: int = 0
    new: int = 0
    scored: int = 0
    cost_usd: float = 0.0
    strong: list[Match] = Field(default_factory=list)
    possible: list[Match] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class PostingSummary(BaseModel):
    posting_id: str
    title: str
    company: str
    location: str
    url: str
    posted: date | None = None
    score: int | None = None
    verdict: str | None = None


class PostingDetail(PostingSummary):
    compensation: str | None = None
    open: bool
    description: str
    reasons: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)
    resume_angle: str = ""
    recruiter_message: str | None = None


class RecruiterMessage(BaseModel):
    posting_id: str
    message: str
    cached: bool


class CandidateRow(BaseModel):
    rank: int
    candidate: str
    file: str
    score: int
    verdict: str
    summary: str
    matched_requirements: list[str]
    missing_requirements: list[str]
    strengths: list[str]
    concerns: list[str]


class Shortlist(BaseModel):
    job_title: str
    screened: int
    shortlist: list[CandidateRow]
    not_shortlisted: list[CandidateRow]
    notes: list[str]
    report_markdown: str
    report_html: str
    report_csv: str
    model: str
    disclaimer: str = recruit.DISCLAIMER.lstrip("> ")


class Company(BaseModel):
    name: str
    platform: str
    tier: str
    token: str | None = None
    careers_url: str | None = None


class Status(BaseModel):
    scorer: str
    model: str
    model_server: str = Field(description="managed vLLM, an external URL, or the Claude API")
    model_loaded: bool
    open_postings: int
    last_run: str | None
    allowed_dirs: list[str]


# --------------------------------------------------------------------------- helpers


def _match(p: Posting, r: ScoreResult, message: str | None = None) -> Match:
    return Match(
        posting_id=p.id,
        title=p.title,
        company=p.company,
        url=p.url,
        location=p.location_text,
        posted=p.posted_at.date() if p.posted_at else None,
        score=r.score,
        verdict=r.verdict,
        reasons=r.reasons,
        red_flags=r.red_flags,
        resume_angle=r.resume_angle,
        recruiter_message=message,
    )


def _summary(p: Posting, r: ScoreResult | None) -> PostingSummary:
    return PostingSummary(
        posting_id=p.id,
        title=p.title,
        company=p.company,
        location=p.location_text,
        url=p.url,
        posted=p.posted_at.date() if p.posted_at else None,
        score=r.score if r else None,
        verdict=r.verdict if r else None,
    )


def _candidate(rank: int, r: recruit.CandidateResult) -> CandidateRow:
    return CandidateRow(
        rank=rank,
        candidate=r.name,
        file=r.file,
        score=r.score,
        verdict=r.verdict,
        summary=r.summary,
        matched_requirements=r.matched_requirements,
        missing_requirements=r.missing_requirements,
        strengths=r.strengths,
        concerns=r.concerns,
    )


def allowed_roots(cfg: AppConfig) -> list[Path]:
    roots = [cfg.path(d) for d in cfg.settings.mcp.allowed_dirs]
    extra = os.environ.get("JOBSCAN_MCP_ALLOWED_DIRS", "")
    roots += [Path(d).expanduser() for d in extra.split(os.pathsep) if d.strip()]
    return [r.resolve() for r in roots]


def resolve_allowed(cfg: AppConfig, raw: str) -> Path:
    """A user-supplied path, resolved (symlinks followed) and checked against allowed_dirs."""
    p = Path(raw).expanduser()
    p = (p if p.is_absolute() else cfg.root / p).resolve()
    roots = allowed_roots(cfg)
    if not any(p == r or p.is_relative_to(r) for r in roots):
        raise ToolError(
            f"{raw} is outside the folders this server may read ({', '.join(map(str, roots))}). "
            "Add the folder to mcp.allowed_dirs in config/settings.yaml or to "
            "JOBSCAN_MCP_ALLOWED_DIRS."
        )
    return p


def _parse_day(day: str | None) -> date:
    if not day:
        return datetime.now().astimezone().date()
    try:
        return date.fromisoformat(day)
    except ValueError as e:
        raise ToolError(f"day must be YYYY-MM-DD, got {day!r}") from e


# --------------------------------------------------------------------------- server


ScorerFactory = Callable[[], AbstractContextManager[Scorer]]


def build_server(
    cfg: AppConfig,
    *,
    scorer_factory: ScorerFactory | None = None,
    model_name: str | None = None,
) -> MCPServer[Any]:
    """The MCP server for one config. Tests pass a fake scorer_factory."""
    s = cfg.settings
    kind = s.scorer
    if scorer_factory is None:
        scorer_factory, model_getter = default_scorer_factory(cfg, keep_server=False, kind=kind)
    else:
        model_getter = lambda: model_name or scorer_model_name(cfg, kind)  # noqa: E731
    lazy = LazyScorer(scorer_factory)
    concurrency = s.local_model.max_concurrency if kind == "local" else 4
    db_path = cfg.path(s.db_path)

    def store() -> closing[Store]:
        return closing(Store(db_path))

    def llm() -> Scorer:
        try:
            return lazy.get()
        except RunFailed as e:
            raise ToolError(str(e)) from e

    @asynccontextmanager
    async def lifespan(_: MCPServer[Any]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(lazy.close)  # stop a vLLM server we started

    server: MCPServer[Any] = MCPServer(
        "jobscan",
        title="Job Match Scanner",
        instructions=INSTRUCTIONS,
        version="1.1.0",
        lifespan=lifespan,
    )

    # ------------------------------------------------------------------ job seeker

    @server.tool(
        annotations=ToolAnnotations(
            title="Scan job feeds",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        )
    )
    def scan_jobs(
        force: Annotated[
            bool, Field(description="Run even if today's scan already happened")
        ] = False,
        dry_run: Annotated[
            bool, Field(description="Preview: record nothing, write no digest, send no email")
        ] = False,
    ) -> ScanResult:
        """Fetch new postings from every configured company, filter them, score the
        survivors against the user's resume and write today's digest. Takes minutes."""
        try:
            report = run_pipeline(
                cfg,
                RunOptions(dry_run=dry_run, force=force),
                scorer_factory=lazy.session,
                model_name=model_getter(),
            )
        except AlreadyRanToday as e:
            return ScanResult(ran=False, message=str(e), digest_path=str(e.digest_path))
        except (ConfigError, RunFailed) as e:
            raise ToolError(str(e)) from e
        day = report.day or report.digest
        d = report.digest
        return ScanResult(
            ran=True,
            message="dry run; nothing recorded" if dry_run else "scan complete",
            run_id=report.run_id,
            digest_path=str(report.md_path) if report.md_path else None,
            fetched=d.fetched,
            new=d.new,
            scored=d.scored,
            cost_usd=round(d.cost_usd, 4),
            strong=[_match(e.posting, e.result, e.message) for e in day.strong],
            possible=[_match(e.posting, e.result, e.message) for e in day.possible],
            notes=d.notes,
        )

    @server.tool(annotations=READ_ONLY)
    def list_matches(
        day: Annotated[
            str | None, Field(description="YYYY-MM-DD; default today (local time)")
        ] = None,
    ) -> list[Match]:
        """Matches shown in the digest on one day, best first, with any recruiter drafts."""
        on = _parse_day(day)
        resume, _ = _inputs()
        out: list[Match] = []
        with store() as st:
            for pid, verdict in st.digest_postings_on(on).items():
                p, r = st.get_posting(pid), st.latest_score(pid, verdict)
                if p and r:
                    out.append(_match(p, r, st.get_message(p, r.model, message_key(resume))))
        return sorted(out, key=lambda m: -m.score)

    @server.tool(annotations=READ_ONLY)
    def search_postings(
        query: Annotated[
            str, Field(description="Words that must all appear in the title or description")
        ] = "",
        company: Annotated[str | None, Field(description="Exact company name")] = None,
        include_closed: Annotated[bool, Field(description="Also search closed postings")] = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> list[PostingSummary]:
        """Search stored postings, newest first, with each one's latest score if any."""
        with store() as st:
            postings = st.search_postings(query, company, open_only=not include_closed, limit=limit)
            return [_summary(p, st.any_latest_score(p.id)) for p in postings]

    @server.tool(annotations=READ_ONLY)
    def get_posting(posting_id: str) -> PostingDetail:
        """One stored posting with its full description, latest score and cached draft."""
        resume, _ = _inputs()
        with store() as st:
            p = st.get_posting(posting_id)
            if p is None:
                raise ToolError(f"no posting with id {posting_id}; use search_postings")
            r = st.any_latest_score(p.id)
            state = st.posting_state(p.id)
            message = st.get_message(p, r.model, message_key(resume)) if r else None
        return PostingDetail(
            **_summary(p, r).model_dump(),
            compensation=p.comp_text,
            open=state is None or state["closed_at"] is None,
            description=p.description,
            reasons=r.reasons if r else [],
            red_flags=r.red_flags if r else [],
            resume_angle=r.resume_angle if r else "",
            recruiter_message=message,
        )

    @server.tool(annotations=LOCAL_WRITE)
    def score_posting(posting_id: str) -> Match:
        """Score one stored posting against the user's resume now (starts the model if
        needed) and save the score."""
        resume, rubric = _inputs()
        with store() as st:
            p = st.get_posting(posting_id)
            if p is None:
                raise ToolError(f"no posting with id {posting_id}; use search_postings")
            try:
                r = llm().score(p, resume, rubric)
            except (ScorerUnavailable, CostCapReached) as e:
                raise ToolError(str(e)) from e
            st.save_score(r, None)
            st.commit()
        if r.verdict == "error":
            raise ToolError(f"the model returned invalid JSON twice: {r.error}")
        return _match(p, r)

    @server.tool(annotations=LOCAL_WRITE)
    def draft_recruiter_message(
        posting_id: str,
        fresh: Annotated[bool, Field(description="Write a new draft, ignoring the cache")] = False,
    ) -> RecruiterMessage:
        """A short (about 100 words) message to a recruiter on why the user fits a posting,
        grounded in their resume. Always have the user review it before sending."""
        resume, _ = _inputs()
        with store() as st:
            p = st.get_posting(posting_id)
            if p is None:
                raise ToolError(f"no posting with id {posting_id}; use search_postings")
            if not fresh:
                cached = st.get_message(p, model_getter(), message_key(resume))
                if cached:
                    return RecruiterMessage(posting_id=p.id, message=cached, cached=True)
            model = llm()
            try:
                text = write_message(model, p, st.any_latest_score(p.id), resume)
            except (MessageError, ScorerUnavailable, CostCapReached) as e:
                raise ToolError(str(e)) from e
            st.save_message(p, model.model, message_key(resume), text)
            st.commit()
        return RecruiterMessage(posting_id=p.id, message=text, cached=False)

    @server.tool(annotations=READ_ONLY)
    def list_companies(
        tier: Annotated[
            str | None, Field(description="priority | tier2 | warm_intro | later")
        ] = None,
    ) -> list[Company]:
        """Companies whose job boards are scanned (config/companies.yaml)."""
        return [
            Company(
                name=c.name,
                platform=c.platform,
                tier=c.tier,
                token=c.token,
                careers_url=c.careers_url,
            )
            for c in cfg.companies
            if tier is None or c.tier == tier
        ]

    # ------------------------------------------------------------------ recruiter

    @server.tool(
        annotations=ToolAnnotations(
            title="Shortlist candidates",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        )
    )
    async def shortlist_candidates(
        resumes_path: Annotated[
            str,
            Field(description="Folder of resumes (.pdf .docx .md .txt), or one resume file"),
        ],
        ctx: Context[Any, Any],
        job_path: Annotated[
            str | None, Field(description="Job description file (.md .txt .pdf .docx)")
        ] = None,
        job_description: Annotated[
            str | None, Field(description="The job description text itself")
        ] = None,
        posting_id: Annotated[
            str | None, Field(description="A stored posting id to use as the job")
        ] = None,
        top_n: Annotated[int | None, Field(ge=1, le=200)] = None,
    ) -> Shortlist:
        """Rank resumes against one job description (give exactly one of job_path,
        job_description or posting_id). Each resume is scored on its own against a fixed
        rubric, contact details redacted. Writes Markdown, HTML and CSV reports. This is a
        first-pass screen for a recruiter to review, not a hiring decision."""
        resumes = resolve_allowed(cfg, resumes_path)
        job_file = resolve_allowed(cfg, job_path) if job_path else None
        rc = s.recruit
        try:
            rubric = recruit.load_rubric(cfg)
            candidates, skipped = recruit.load_candidates(resumes, rc.max_resume_chars)
        except (recruit.RecruitError, ConfigError) as e:
            raise ToolError(str(e)) from e

        def progress(done: int, total: int) -> None:
            try:
                anyio.from_thread.run(ctx.report_progress, done, total, f"{done}/{total} resumes")
            except Exception:  # progress is best effort
                log.debug("progress notification failed", exc_info=True)

        def work() -> tuple[recruit.ShortlistOutcome, dict[str, Path]]:
            with store() as st:
                job = recruit.resolve_job(
                    st, path=job_file, text=job_description, posting_id=posting_id
                )
                outcome = recruit.screen(
                    candidates,
                    job,
                    store=st,
                    get_llm=llm,
                    model=model_getter(),
                    rubric=rubric,
                    redact=rc.redact_contact_info,
                    concurrency=concurrency,
                    progress=progress,
                )
            outcome.skipped += skipped
            return outcome, recruit.write_reports(outcome, cfg.path(rc.output_dir), n)

        n = top_n or rc.top_n
        try:
            outcome, paths = await anyio.to_thread.run_sync(work)
        except recruit.RecruitError as e:
            raise ToolError(str(e)) from e
        top = outcome.shortlist(n)
        rest = [r for r in outcome.results if r not in top]
        return Shortlist(
            job_title=outcome.job.title,
            screened=len(outcome.results) + len(outcome.errors),
            shortlist=[_candidate(i, r) for i, r in enumerate(top, 1)],
            not_shortlisted=[_candidate(i, r) for i, r in enumerate(rest, len(top) + 1)],
            notes=outcome.notes + [f"skipped {x}" for x in outcome.skipped],
            report_markdown=str(paths["md"]),
            report_html=str(paths["html"]),
            report_csv=str(paths["csv"]),
            model=outcome.model,
        )

    # ------------------------------------------------------------------ admin

    @server.tool(annotations=READ_ONLY)
    def server_status() -> Status:
        """The configured model, whether it is loaded, and database stats."""
        lm = s.local_model
        if kind == "anthropic":
            where = "Claude API"
        else:
            where = lm.base_url or f"managed vLLM on {lm.host}:{lm.port}"
        with store() as st:
            row = st.last_real_run()
            open_postings = st.count_postings(open_only=True)
        return Status(
            scorer=kind,
            model=model_getter(),
            model_server=where,
            model_loaded=lazy.started,
            open_postings=open_postings,
            last_run=f"{row['started_at']} ({row['status']})" if row else None,
            allowed_dirs=[str(r) for r in allowed_roots(cfg)],
        )

    @server.tool(annotations=LOCAL_WRITE)
    def release_model() -> str:
        """Stop the model server this MCP session started, freeing GPU memory. The next
        scoring call starts it again."""
        was = lazy.started
        lazy.close()
        return "model server stopped" if was else "no model server was running"

    @server.resource(
        "jobscan://digest/{day}",
        title="Daily digest",
        description="The digest Markdown for a day (YYYY-MM-DD)",
        mime_type="text/markdown",
    )
    def digest(day: str) -> str:
        on = _parse_day(day)
        path = cfg.path(s.digest_dir) / f"{on.isoformat()}.md"
        if not path.exists():
            raise ResourceNotFoundError(f"no digest for {on.isoformat()}")
        return path.read_text(encoding="utf-8")

    def _inputs() -> tuple[str, str]:
        try:
            return _read_inputs(cfg)
        except RunFailed as e:
            raise ToolError(str(e)) from e

    log.info("MCP server ready (%s, model %s)", kind, model_getter())
    return server


# --------------------------------------------------------------------------- HTTP transport

LOOPBACK = ("127.0.0.1", "localhost", "::1")


class BearerAuth:
    """ASGI middleware: every HTTP request must carry `Authorization: Bearer <token>`."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(got, self.expected):
                response = PlainTextResponse(
                    "missing or wrong bearer token",
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def http_app(
    server: MCPServer[Any], *, token: str | None, extra_hosts: list[str] | None = None
) -> ASGIApp:
    """The Streamable HTTP app with Host/Origin checks always on, so a web page can't reach
    the server through DNS rebinding even when it binds 0.0.0.0 inside a container; plus
    bearer-token auth when a token is set."""
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", *(extra_hosts or [])]
    origins = [f"http://{h}" for h in hosts] + [f"https://{h}" for h in extra_hosts or []]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )
    app: ASGIApp = server.streamable_http_app(transport_security=security)
    return BearerAuth(app, token) if token else app


def serve_http(server: MCPServer[Any], *, host: str, port: int) -> None:
    """Run over Streamable HTTP. Refuses to listen beyond loopback without a token."""
    import uvicorn

    token = os.environ.get("JOBSCAN_MCP_TOKEN") or None
    if host not in LOOPBACK and not token:
        raise RuntimeError(
            f"refusing to serve MCP on {host} without authentication: set JOBSCAN_MCP_TOKEN"
            " (clients then send 'Authorization: Bearer <token>')"
        )
    extra = [h.strip() for h in os.environ.get("JOBSCAN_MCP_ALLOWED_HOSTS", "").split(",")]
    uvicorn.run(
        http_app(server, token=token, extra_hosts=[h for h in extra if h]),
        host=host,
        port=port,
        log_level="warning",
    )
