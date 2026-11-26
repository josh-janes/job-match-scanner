"""jobscan command-line interface."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import subprocess
import sys
import webbrowser
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated

import typer
from dotenv import load_dotenv

from jobscan.models import (
    AppConfig,
    ConfigError,
    Posting,
    load_config,
    rubric_version,
)

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Job Match Scanner")
log = logging.getLogger("jobscan")

# Files with personal data. They are gitignored; validate-config warns if git tracks one.
PERSONAL_FILES = (
    ".env",
    "config/settings.yaml",
    "config/companies.yaml",
    "config/filters.yaml",
    "config/rubric.md",
    "config/resume.md",
    "eval/labels.csv",
)

RootOpt = Annotated[
    Path | None, typer.Option("--root", help="Repo root (default: search up from cwd)")
]
VerboseOpt = Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging")]


class _SecretFilter(logging.Filter):
    """Never let API keys or passwords reach the logs."""

    def __init__(self) -> None:
        super().__init__()
        self.secrets = [
            v
            for k in (
                "ANTHROPIC_API_KEY",
                "SMTP_PASSWORD",
                "HF_TOKEN",
                "JOBSCAN_LLM_API_KEY",
                "JOBSCAN_MCP_TOKEN",
            )
            if (v := os.environ.get(k)) and len(v) > 4
        ]

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secrets:
            msg = record.getMessage()
            for s in self.secrets:
                msg = msg.replace(s, "***")
            record.msg, record.args = msg, None
        return True


def find_root(start: Path | None = None) -> Path:
    here = (start or Path.cwd()).resolve()
    for p in (here, *here.parents):
        if any((p / "config" / f).exists() for f in ("settings.yaml", "settings.example.yaml")):
            return p
    raise ConfigError(f"no config/settings.yaml found in {here} or its parents")


def setup(root: Path | None, verbose: bool) -> AppConfig:
    root = find_root(root)
    load_dotenv(root / ".env")
    cfg = load_config(root)
    log_dir = cfg.path(cfg.settings.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    pkg = logging.getLogger("jobscan")
    pkg.setLevel(logging.DEBUG if verbose else logging.INFO)
    pkg.handlers.clear()
    secret_filter = _SecretFilter()
    fh = logging.handlers.TimedRotatingFileHandler(
        log_dir / "jobscan.log", when="midnight", backupCount=30, encoding="utf-8"
    )
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    fh.addFilter(secret_filter)
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    console.addFilter(secret_filter)
    pkg.addHandler(fh)
    pkg.addHandler(console)
    for noisy in ("httpx", "httpcore", "openai", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return cfg


def fail(message: str) -> typer.Exit:
    typer.secho(f"error: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(1)


def open_in_browser(path: Path) -> None:
    """Open a file in the default browser, handling WSL2 (open with Windows)."""
    try:
        is_wsl = "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        is_wsl = False
    if is_wsl:
        win_path = subprocess.run(
            ["wslpath", "-w", str(path)], capture_output=True, text=True, check=False
        ).stdout.strip()
        if win_path:
            subprocess.run(["explorer.exe", win_path], check=False)
            return
    webbrowser.open(path.resolve().as_uri())


# --------------------------------------------------------------------------- run


@app.command()
def run(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Do everything except send and commit")
    ] = False,
    open_: Annotated[bool, typer.Option("--open", help="Open the HTML digest")] = False,
    keep_server: Annotated[
        bool, typer.Option("--keep-server", help="Leave vLLM running after the run")
    ] = False,
    scorer: Annotated[
        str | None, typer.Option(help="Override settings.yaml scorer: local | anthropic")
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Run even if today's run already happened")
    ] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Full pipeline: fetch, store, filter, score, digest, notify."""
    from jobscan.digest import terminal_summary
    from jobscan.pipeline import AlreadyRanToday, RunFailed, RunOptions
    from jobscan.pipeline import run as run_pipeline

    try:
        cfg = setup(root, verbose)
        report = run_pipeline(
            cfg, RunOptions(dry_run=dry_run, keep_server=keep_server, scorer=scorer, force=force)
        )
    except AlreadyRanToday as e:
        typer.echo(str(e))
        if open_ and e.digest_path.exists():
            open_in_browser(e.digest_path)
        return
    except (ConfigError, RunFailed) as e:
        raise fail(str(e)) from e
    except KeyboardInterrupt as e:
        raise fail("interrupted") from e
    if dry_run:
        typer.echo(report.markdown)
    typer.echo(terminal_summary(report.digest))
    if report.md_path and report.day:
        typer.echo(
            f"digest: {report.md_path} ({len(report.day.strong)} strong, "
            f"{len(report.day.possible)} possible today)"
        )
    if report.emailed:
        typer.echo("emailed digest")
    if open_:
        if report.html_path:
            open_in_browser(report.html_path)
        else:
            typer.echo("(--open ignored for a dry run)")


# --------------------------------------------------------------------------- fetch


@app.command()
def fetch(
    company: Annotated[str, typer.Option(help="Company name from companies.yaml")],
    as_json: Annotated[bool, typer.Option("--json", help="Print full JSON")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Fetch and print normalized postings for one company."""
    from jobscan.fetchers.base import FetchError, fetcher_for, make_client

    try:
        cfg = setup(root, verbose)
        c = cfg.company(company)
    except ConfigError as e:
        raise fail(str(e)) from e
    if c.platform == "manual":
        raise fail(f"{c.name} is a manual company; check {c.careers_url}")
    with make_client(cfg.settings.fetch) as client:
        try:
            postings = fetcher_for(c.platform, client, cfg.settings.fetch.retries).fetch(c)
        except FetchError as e:
            raise fail(str(e)) from e
    if as_json:
        typer.echo(json.dumps([p.model_dump(mode="json") for p in postings], indent=2))
        return
    for p in postings:
        where = f"{p.location_text} [{p.workplace or '?'} {','.join(p.countries) or '?'}]"
        typer.echo(f"{p.id}  {p.title}  |  {where}  |  {p.comp_text or ''}")
    typer.echo(f"{len(postings)} postings from {c.name} ({c.platform}:{c.token})")


# --------------------------------------------------------------------------- score


@app.command()
def score(
    posting_id: Annotated[str, typer.Option(help="Posting id from the database")],
    scorer: Annotated[str | None, typer.Option(help="local | anthropic")] = None,
    keep_server: Annotated[bool, typer.Option("--keep-server")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Score one stored posting and print the JSON."""
    from jobscan.pipeline import RunFailed, _read_inputs, default_scorer_factory
    from jobscan.store import Store

    try:
        cfg = setup(root, verbose)
        resume, rubric = _read_inputs(cfg)
        with Store(cfg.path(cfg.settings.db_path)) as store:
            posting = store.get_posting(posting_id)
            if posting is None:
                raise fail(f"no posting with id {posting_id}")
            factory, _ = default_scorer_factory(
                cfg, keep_server=keep_server, kind=scorer or cfg.settings.scorer
            )
            with factory() as s:
                result = s.score(posting, resume, rubric)
            store.save_score(result, None)
            store.commit()
    except (ConfigError, RunFailed) as e:
        raise fail(str(e)) from e
    typer.echo(result.model_dump_json(indent=2))


# --------------------------------------------------------------------------- message


@app.command()
def message(
    posting_id: Annotated[str, typer.Option(help="Posting id from the database")],
    fresh: Annotated[bool, typer.Option("--fresh", help="Ignore the cached message")] = False,
    scorer: Annotated[str | None, typer.Option(help="local | anthropic")] = None,
    keep_server: Annotated[bool, typer.Option("--keep-server")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Draft a short recruiter message on why you fit one stored posting."""
    from jobscan.outreach import MessageError, message_key, write_message
    from jobscan.pipeline import RunFailed, _read_inputs, default_scorer_factory
    from jobscan.store import Store

    try:
        cfg = setup(root, verbose)
        resume, _ = _read_inputs(cfg)
        with Store(cfg.path(cfg.settings.db_path)) as store:
            posting = store.get_posting(posting_id)
            if posting is None:
                raise fail(f"no posting with id {posting_id}")
            factory, model = default_scorer_factory(
                cfg, keep_server=keep_server, kind=scorer or cfg.settings.scorer
            )
            text = None if fresh else store.get_message(posting, model(), message_key(resume))
            if text is None:
                result = store.any_latest_score(posting.id)
                with factory() as llm:
                    text = write_message(llm, posting, result, resume)
                    store.save_message(posting, llm.model, message_key(resume), text)
                store.commit()
    except (ConfigError, RunFailed, MessageError) as e:
        raise fail(str(e)) from e
    typer.echo(f"{posting.title} · {posting.company}\n{posting.url}\n")
    typer.echo(text)


# --------------------------------------------------------------------------- validate-config


def _git_tracked(root: Path, rel: str) -> bool:
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--error-unmatch", rel],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    return r.returncode == 0


@app.command("validate-config")
def validate_config(
    offline: Annotated[bool, typer.Option(help="Skip pinging the feeds")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Check the YAML files and ping each company's feed."""
    from jobscan.fetchers.base import fetch_all

    problems: list[str] = []
    try:
        cfg = setup(root, verbose)
    except ConfigError as e:
        raise fail(str(e)) from e
    typer.echo(
        f"config OK: {len(cfg.companies)} companies, "
        f"{len(cfg.filters.title_include)} include / {len(cfg.filters.title_exclude)} "
        "exclude title patterns"
    )
    s = cfg.settings
    resume_path = cfg.path(s.resume_path)
    if not resume_path.exists():
        problems.append(
            f"missing {resume_path} (copy config/resume.example.md and add your resume)"
        )
    try:
        version = rubric_version(cfg.config_path(s.rubric_path).read_text(encoding="utf-8"))
        typer.echo(f"rubric_version: {version}")
    except (OSError, ConfigError) as e:
        problems.append(f"rubric: {e}")
    blocked = {name.lower() for name in s.do_not_add}
    for c in cfg.companies:
        if c.name.lower() in blocked:
            problems.append(f"{c.name} is on the do-not-add list")
    for name in ("settings.yaml", "companies.yaml", "filters.yaml", "rubric.md"):
        if not (cfg.root / "config" / name).exists():
            typer.echo(f"using config/{Path(name).stem}.example{Path(name).suffix} (no {name})")
    for rel in PERSONAL_FILES:
        if _git_tracked(cfg.root, rel):
            typer.secho(
                f"warning: {rel} is tracked by git; remove it with `git rm --cached {rel}`",
                fg=typer.colors.YELLOW,
            )
    if s.scorer == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):
        problems.append("scorer is anthropic but ANTHROPIC_API_KEY is not set")

    if not offline:
        targets = [c for c in cfg.companies if c.platform != "manual"]
        outcome = fetch_all(targets, s.fetch)
        for c in targets:
            if c.name in outcome.failures:
                problems.append(f"{c.name} ({c.platform}:{c.token}): {outcome.failures[c.name]}")
                typer.secho(f"  FAIL  {c.name:22} {c.platform}:{c.token}", fg=typer.colors.RED)
                continue
            n = len(outcome.postings[c.name])
            if n == 0:
                typer.secho(
                    f"  WARN  {c.name:22} {c.platform}:{c.token} returned 0 postings "
                    "(wrong token, or no openings)",
                    fg=typer.colors.YELLOW,
                )
            else:
                typer.echo(f"  ok    {c.name:22} {c.platform}:{c.token}  {n} postings")
        for c in cfg.companies:
            if c.platform == "manual":
                typer.echo(f"  manual {c.name:21} {c.careers_url}")
    if problems:
        for p in problems:
            typer.secho(f"problem: {p}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.secho("all checks passed", fg=typer.colors.GREEN)


# --------------------------------------------------------------------------- eval


@app.command("eval")
def eval_(
    scorer: Annotated[str | None, typer.Option(help="local | anthropic")] = None,
    stability: Annotated[
        bool, typer.Option(help="Score the set twice and report verdict changes")
    ] = True,
    seed: Annotated[
        int,
        typer.Option(help="Instead of evaluating, append N unlabeled candidates to labels.csv"),
    ] = 0,
    keep_server: Annotated[bool, typer.Option("--keep-server")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Run the evaluation harness and print metrics."""
    from jobscan import evaluation as ev
    from jobscan.filters import Filters
    from jobscan.pipeline import RunFailed, _read_inputs, default_scorer_factory
    from jobscan.store import Store

    try:
        cfg = setup(root, verbose)
        eval_dir = cfg.root / "eval"
        with Store(cfg.path(cfg.settings.db_path)) as store:
            if seed:
                filters = Filters(cfg.filters)
                n = ev.seed_candidates(
                    store,
                    eval_dir / "labels.csv",
                    eval_dir / "snapshots",
                    n=seed,
                    passes=lambda p: filters.check(p) is None,
                )
                typer.echo(f"added {n} unlabeled rows to {eval_dir / 'labels.csv'}; label them")
                return
            resume, rubric = _read_inputs(cfg)
            kind = scorer or cfg.settings.scorer
            factory, model = default_scorer_factory(cfg, keep_server=keep_server, kind=kind)
            metrics, out = ev.run_eval(
                labels_path=eval_dir / "labels.csv",
                snapshot_dir=eval_dir / "snapshots",
                results_dir=eval_dir / "results",
                store=store,
                scorer_factory=factory,
                model=model,
                resume=resume,
                rubric=rubric,
                stability=stability,
                concurrency=cfg.settings.local_model.max_concurrency if kind == "local" else 4,
            )
    except (ConfigError, RunFailed, ev.EvalError) as e:
        raise fail(str(e)) from e
    typer.echo(ev.format_report(metrics))
    typer.echo(f"\nresults: {out}")
    typer.echo(ev.summary_line(metrics))


# --------------------------------------------------------------------------- shortlist


@app.command()
def shortlist(
    resumes: Annotated[
        Path, typer.Option("--resumes", help="Folder of resumes (.pdf .docx .md .txt) or one file")
    ],
    job: Annotated[
        Path | None, typer.Option("--job", help="Job description file (.md .txt .pdf .docx)")
    ] = None,
    posting_id: Annotated[
        str | None, typer.Option(help="Use a stored job posting as the job description")
    ] = None,
    top: Annotated[
        int | None, typer.Option(help="Shortlist size (default recruit.top_n)", min=1)
    ] = None,
    scorer: Annotated[str | None, typer.Option(help="local | anthropic")] = None,
    open_: Annotated[bool, typer.Option("--open", help="Open the HTML report")] = False,
    keep_server: Annotated[bool, typer.Option("--keep-server")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Recruiter mode: rank a folder of resumes against one job description."""
    from jobscan import recruit
    from jobscan.pipeline import LazyScorer, RunFailed, default_scorer_factory
    from jobscan.store import Store

    try:
        cfg = setup(root, verbose)
        rc = cfg.settings.recruit
        rubric = recruit.load_rubric(cfg)
        candidates, skipped = recruit.load_candidates(resumes, rc.max_resume_chars)
        kind = scorer or cfg.settings.scorer
        factory, model = default_scorer_factory(cfg, keep_server=keep_server, kind=kind)
        lazy = LazyScorer(factory)
        with Store(cfg.path(cfg.settings.db_path)) as store:
            the_job = recruit.resolve_job(store, path=job, posting_id=posting_id)
            typer.echo(f"screening {len(candidates)} resumes for: {the_job.title}", err=True)
            try:
                outcome = recruit.screen(
                    candidates,
                    the_job,
                    store=store,
                    get_llm=lazy.get,
                    model=model(),
                    rubric=rubric,
                    redact=rc.redact_contact_info,
                    concurrency=cfg.settings.local_model.max_concurrency if kind == "local" else 4,
                )
            finally:
                lazy.close()
        outcome.skipped += skipped
        top_n = top or rc.top_n
        paths = recruit.write_reports(outcome, cfg.path(rc.output_dir), top_n)
    except (ConfigError, RunFailed, recruit.RecruitError) as e:
        raise fail(str(e)) from e
    for i, r in enumerate(outcome.shortlist(top_n), 1):
        typer.echo(f"{i:>3}. {r.score:>3} {r.verdict:<8} {r.name}  {r.summary}")
    for note in outcome.notes:
        typer.secho(f"note: {note}", fg=typer.colors.YELLOW, err=True)
    typer.echo(f"report: {paths['md']} (also .html, .csv)")
    if open_:
        open_in_browser(paths["html"])


# --------------------------------------------------------------------------- mcp


@app.command()
def mcp(
    transport: Annotated[
        str, typer.Option(help="stdio (Claude Code, local agents) | streamable-http")
    ] = "stdio",
    host: Annotated[str, typer.Option(help="HTTP bind address")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="HTTP port")] = 8765,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Run the MCP server so Claude Code or another agent can use jobscan's tools.

    HTTP binds 127.0.0.1 by default. Any other address needs JOBSCAN_MCP_TOKEN (bearer auth).
    """
    from jobscan.mcp_server import build_server, serve_http

    if transport not in ("stdio", "streamable-http"):
        raise fail("--transport must be stdio or streamable-http")
    try:
        cfg = setup(root, verbose)
    except ConfigError as e:
        raise fail(str(e)) from e
    server = build_server(cfg)
    if transport == "stdio":
        server.run("stdio")  # stdout carries the protocol; logs go to stderr and logs/
        return
    try:
        serve_http(server, host=host, port=port)
    except RuntimeError as e:
        raise fail(str(e)) from e


# --------------------------------------------------------------------------- serve-check

SAMPLE_POSTING = Posting.build(
    platform="ashby",
    company="Example Fintech",
    platform_job_id="serve-check-1",
    title="Senior Software Engineer, AI Platform",
    description=(
        "We are hiring a Senior Software Engineer to build our AI platform: model serving, "
        "LLM orchestration, and observability for production ML. You will design Python and "
        "Kotlin services on GCP, own auth for internal AI APIs, and handle PII redaction for "
        "sensitive financial data. 5+ years of backend experience required. Remote in Canada."
    ),
    location_text="Remote (Canada)",
    workplace="remote",
    countries=["CA"],
    url="https://example.com/jobs/serve-check-1",
    comp_text="CA$170K - CA$210K",
)


@app.command("serve-check")
def serve_check(
    keep_server: Annotated[bool, typer.Option("--keep-server")] = False,
    root: RootOpt = None,
    verbose: VerboseOpt = False,
) -> None:
    """Start vLLM (or use local_model.base_url), score one fixture posting, stop the server."""
    from jobscan.pipeline import RunFailed, _read_inputs
    from jobscan.scorers.base import ScorerUnavailable
    from jobscan.scorers.vllm_local import LocalVLLMScorer
    from jobscan.vllm_server import VLLMServer, VLLMStartError

    try:
        cfg = setup(root, verbose)
        resume, rubric = _read_inputs(cfg)
        lm = cfg.settings.local_model
        server = VLLMServer(
            lm, cfg.path(cfg.settings.log_dir) / "vllm.log", keep_running=keep_server
        )
        with nullcontext() if lm.base_url else server:
            scorer = LocalVLLMScorer(
                lm.model,
                lm.base_url or server.api_url,
                max_tokens=lm.max_output_tokens,
                enable_thinking=lm.enable_thinking,
                api_key=os.environ.get("JOBSCAN_LLM_API_KEY"),
            )
            result = scorer.score(SAMPLE_POSTING, resume, rubric)
    except (ConfigError, RunFailed, VLLMStartError, ScorerUnavailable) as e:
        raise fail(str(e)) from e
    typer.echo(result.model_dump_json(indent=2))
    if result.verdict == "error":
        raise fail(f"model did not return valid JSON: {result.error}")
    typer.secho(
        f"serve-check OK: {result.verdict} {result.score} in {result.latency_s:.1f}s",
        fg=typer.colors.GREEN,
    )


if __name__ == "__main__":  # pragma: no cover
    app()
