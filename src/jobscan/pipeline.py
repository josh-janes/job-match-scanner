"""Orchestrates one run: fetch, store, filter, score, digest, notify."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path

from jobscan.digest import Digest, DigestEntry, render_html, render_markdown
from jobscan.fetchers.base import FetchOutcome, fetch_all
from jobscan.filters import Filters
from jobscan.models import AppConfig, CompanyConfig, FetchSettings, Posting, ScoreResult
from jobscan.models import resume_hash as hash_resume
from jobscan.models import rubric_version as parse_rubric_version
from jobscan.notify import email_configured, send_email
from jobscan.outreach import message_key, messages_for
from jobscan.scorers.base import CostCapReached, Scorer, ScorerUnavailable
from jobscan.store import Store

log = logging.getLogger(__name__)

LOCK_STALE_S = 3600


class RunFailed(Exception):
    """The run cannot continue; the CLI exits non-zero with this message."""


class AlreadyRanToday(Exception):
    """Only one real run per day. Not an error: the CLI can reopen today's digest."""

    def __init__(self, at: str, digest_path: Path) -> None:
        super().__init__(
            f"Already ran today at {at}; the next run is tomorrow. "
            "Use `jobscan run --force` to run again anyway."
        )
        self.digest_path = digest_path


# --------------------------------------------------------------------------- lock


class RunLock:
    """data/.lock prevents two runs at once; a lock older than an hour is stale."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> RunLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > LOCK_STALE_S:
            log.warning("clearing stale lock %s", self.path)
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as e:
            raise RunFailed(
                f"another run holds {self.path} (started {time.ctime(self.path.stat().st_mtime)})."
                " Wait for it, or delete the file if no run is active."
            ) from e
        with os.fdopen(fd, "w") as fh:
            fh.write(f"{os.getpid()}\n")
        return self

    def __exit__(self, *exc: object) -> None:
        self.path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- scoring

ScorerFactory = Callable[[], AbstractContextManager[Scorer]]


@dataclass
class ScoringOutcome:
    results: list[ScoreResult] = field(default_factory=list)  # new and cached, non-error
    scored: int = 0  # LLM calls made this run (excluding cache hits)
    errors: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    cost_cap_hit: bool = False
    notes: list[str] = field(default_factory=list)


def scorer_model_name(cfg: AppConfig, kind: str) -> str:
    s = cfg.settings
    return s.local_model.model if kind == "local" else s.anthropic.model


def score_postings(
    postings: list[Posting],
    *,
    store: Store,
    scorer_factory: ScorerFactory,
    model: str,
    resume: str,
    rubric: str,
    run_id: str,
    max_concurrency: int = 8,
    escalate: Callable[[ScoreResult, Posting], ScoreResult | None] | None = None,
) -> ScoringOutcome:
    """Score postings, reusing cached scores, up to max_concurrency requests in flight."""
    outcome = ScoringOutcome()
    version = parse_rubric_version(rubric)
    resume_key = hash_resume(resume)
    todo: list[Posting] = []
    for p in postings:
        cached = store.cached_score(p, model, version, resume_key)
        if cached:
            outcome.results.append(cached)
            store.clear_pending(p.id)
        else:
            todo.append(p)
    if not todo:
        return outcome

    started = time.monotonic()
    by_id = {p.id: p for p in todo}
    with scorer_factory() as scorer, ThreadPoolExecutor(max_workers=max_concurrency) as pool:
        queue = list(todo)
        running: dict[Future[ScoreResult], Posting] = {}
        stop = False
        while queue or running:
            while queue and not stop and len(running) < max_concurrency:
                p = queue.pop(0)
                running[pool.submit(scorer.score, p, resume, rubric)] = p
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for fut in done:
                posting = running.pop(fut)
                try:
                    result = fut.result()
                except CostCapReached as e:
                    outcome.cost_cap_hit, stop = True, True
                    log.warning("%s; stopping scoring", e)
                    continue
                except ScorerUnavailable as e:
                    if not stop:
                        outcome.notes.append(f"Scoring stopped early: {e}")
                    stop = True
                    log.error("%s; stopping scoring", e)
                    continue
                if escalate and result.verdict != "error":
                    try:
                        better = escalate(result, by_id[result.posting_id])
                    except (CostCapReached, ScorerUnavailable) as e:
                        outcome.cost_cap_hit |= isinstance(e, CostCapReached)
                        better = None
                    if better is not None:
                        store.save_score(result, run_id)
                        outcome.cost_usd += result.cost_usd
                        result = better
                outcome.scored += 1
                outcome.cost_usd += result.cost_usd
                outcome.input_tokens += result.input_tokens
                outcome.output_tokens += result.output_tokens
                store.save_score(result, run_id)
                if result.verdict == "error":
                    outcome.errors += 1  # stays pending; retried next run
                else:
                    outcome.results.append(result)
                    store.clear_pending(posting.id)
                log.info(
                    "scored %s %-8s %3d  %.1fs  %s · %s",
                    posting.id,
                    result.verdict,
                    result.score,
                    result.latency_s,
                    posting.title[:60],
                    posting.company,
                )
            store.commit()
            if stop:
                queue.clear()
    outcome.seconds = round(time.monotonic() - started, 2)
    if outcome.cost_cap_hit:
        outcome.notes.append("Cost cap reached; remaining postings will be scored next run.")
    if outcome.errors:
        outcome.notes.append(
            f"{outcome.errors} postings returned invalid JSON twice; they will be retried."
        )
    return outcome


class LazyScorer:
    """Opens the scorer (and so the local server) on first use and keeps it open, so one
    run starts the model at most once for both scoring and recruiter messages."""

    def __init__(self, factory: ScorerFactory) -> None:
        self._factory = factory
        self._cm: AbstractContextManager[Scorer] | None = None
        self._scorer: Scorer | None = None
        self._lock = threading.Lock()  # the MCP server calls get() from worker threads

    def get(self) -> Scorer:
        with self._lock:
            if self._scorer is None:
                cm = self._factory()
                self._scorer = cm.__enter__()
                self._cm = cm
            return self._scorer

    @property
    def started(self) -> bool:
        return self._scorer is not None

    @contextmanager
    def session(self) -> Iterator[Scorer]:
        yield self.get()  # closed by close(), not at the end of the block

    def close(self) -> None:
        with self._lock:
            cm, self._cm, self._scorer = self._cm, None, None
        if cm is not None:
            cm.__exit__(None, None, None)


def default_scorer_factory(
    cfg: AppConfig, *, keep_server: bool, kind: str
) -> tuple[ScorerFactory, Callable[[], str]]:
    """Return a factory for the configured scorer and a getter for the model actually used.

    Local with local_model.base_url set: use that OpenAI-compatible server as is.
    Local without it: launch/reuse vLLM. If it cannot start and ANTHROPIC_API_KEY is set,
    fall back to Claude; otherwise the run fails with the tail of logs/vllm.log.
    """
    s = cfg.settings
    used = {"model": scorer_model_name(cfg, kind)}

    def anthropic_scorer() -> Scorer:
        from jobscan.scorers.anthropic import AnthropicScorer, CostTracker

        used["model"] = s.anthropic.model
        try:
            return AnthropicScorer(s.anthropic.model, tracker=CostTracker(s.max_cost_usd_per_run))
        except ScorerUnavailable as e:
            raise RunFailed(str(e)) from e

    @contextmanager
    def factory() -> Iterator[Scorer]:
        if kind == "anthropic":
            yield anthropic_scorer()
            return
        from jobscan.scorers.vllm_local import LocalVLLMScorer
        from jobscan.vllm_server import VLLMServer, VLLMStartError

        lm = s.local_model
        if lm.base_url:
            yield LocalVLLMScorer(
                lm.model,
                lm.base_url,
                max_tokens=lm.max_output_tokens,
                enable_thinking=lm.enable_thinking,
                api_key=os.environ.get("JOBSCAN_LLM_API_KEY"),
            )
            return
        server = VLLMServer(
            s.local_model, cfg.path(s.log_dir) / "vllm.log", keep_running=keep_server
        )
        try:
            server.start()
        except VLLMStartError as e:
            if os.environ.get("ANTHROPIC_API_KEY"):
                log.error("vLLM failed to start; falling back to Claude: %s", e)
                yield anthropic_scorer()
                return
            raise RunFailed(f"vLLM failed to start and no ANTHROPIC_API_KEY is set.\n{e}") from e
        try:
            yield LocalVLLMScorer(
                s.local_model.model,
                server.api_url,
                max_tokens=s.local_model.max_output_tokens,
                enable_thinking=s.local_model.enable_thinking,
            )
        finally:
            server.stop()

    return factory, lambda: used["model"]


def make_escalator(
    cfg: AppConfig, rubric: str, resume: str
) -> Callable[[ScoreResult, Posting], ScoreResult | None] | None:
    a = cfg.settings.anthropic
    if not a.escalate or not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    from jobscan.scorers.anthropic import AnthropicScorer, CostTracker

    scorer = AnthropicScorer(
        a.escalation_model, tracker=CostTracker(cfg.settings.max_cost_usd_per_run)
    )
    lo, hi = a.escalate_range

    def escalate(result: ScoreResult, posting: Posting) -> ScoreResult | None:
        if result.model == a.escalation_model or not lo <= result.score <= hi:
            return None
        better = scorer.score(posting, resume, rubric)
        return better if better.verdict != "error" else None

    return escalate


# --------------------------------------------------------------------------- digest selection


def select_for_digest(
    results: list[ScoreResult],
    postings: dict[str, Posting],
    tiers: dict[str, str],
    store: Store,
    *,
    max_matches: int | None = None,
    one_per_company: bool = False,
    shown_today: list[Posting] | None = None,
) -> tuple[list[DigestEntry], list[DigestEntry], list[DigestEntry]]:
    """Never repeat a posting already shown, except one whose verdict rose to strong.
    Picks strong matches first, then possible, best score first, up to max_matches for the
    day and at most one per company (counting what was already shown today).
    Returns (strong, possible, overflow); overflow is carried over to the next run."""
    strong: list[DigestEntry] = []
    possible: list[DigestEntry] = []
    for r in results:
        if r.posting_id not in postings or r.verdict not in ("strong", "possible"):
            continue
        shown = store.notified_verdicts(r.posting_id, "digest")
        entry = DigestEntry(
            postings[r.posting_id], r, tiers.get(postings[r.posting_id].company, "")
        )
        if r.verdict == "strong" and "strong" not in shown:
            strong.append(entry)
        elif r.verdict == "possible" and not shown:
            possible.append(entry)
    strong.sort(key=_rank)
    possible.sort(key=_rank)
    earlier = shown_today or []
    companies = {p.company for p in earlier}
    picked: list[DigestEntry] = []
    overflow: list[DigestEntry] = []
    for e in strong + possible:
        full = max_matches is not None and len(earlier) + len(picked) >= max_matches
        if full or (one_per_company and e.posting.company in companies):
            overflow.append(e)
            continue
        picked.append(e)
        companies.add(e.posting.company)
    return (
        [e for e in picked if e.result.verdict == "strong"],
        [e for e in picked if e.result.verdict == "possible"],
        overflow,
    )


_EPOCH = datetime.min.replace(tzinfo=UTC)


def _rank(e: DigestEntry) -> tuple[int, float]:  # best score, then newest posting
    return -e.result.score, -(e.posting.posted_at or _EPOCH).timestamp()


def earlier_today_needing_drafts(
    store: Store, verdicts: list[str], current: list[DigestEntry]
) -> list[tuple[Posting, ScoreResult]]:
    """Matches shown earlier today, so the daily file gets drafts for all of them.
    messages_for skips any that already have a cached draft for this resume."""
    skip = {e.posting.id for e in current}
    today = datetime.now().astimezone().date()
    out: list[tuple[Posting, ScoreResult]] = []
    for pid, verdict in store.digest_postings_on(today).items():
        if pid in skip or verdict not in verdicts:
            continue
        posting, result = store.get_posting(pid), store.latest_score(pid, verdict)
        if posting and result:
            out.append((posting, result))
    return out


def day_digest(
    run: Digest,
    store: Store,
    tiers: dict[str, str],
    resume: str,
    run_id: str,
    max_age_days: int | None = None,
) -> Digest:
    """Everything shown in a digest today, from every run, plus this run's status."""
    strong: list[DigestEntry] = []
    possible: list[DigestEntry] = []
    today = datetime.now().astimezone().date()  # notifications are stamped with real time
    for pid, verdict in store.digest_postings_on(today).items():
        posting = store.get_posting(pid)
        result = store.latest_score(pid, verdict)
        if posting is None or result is None:
            continue
        too_old = (
            max_age_days is not None
            and posting.posted_at is not None
            and (datetime.now(UTC) - posting.posted_at).days > max_age_days
        )
        if too_old:
            continue
        message = store.get_message(posting, result.model, message_key(resume))
        entry = DigestEntry(posting, result, tiers.get(posting.company, ""), message=message)
        (strong if verdict == "strong" else possible).append(entry)
    strong.sort(key=_rank)
    possible.sort(key=_rank)
    earlier = store.run_totals_on(today, exclude_run=run_id)
    return replace(
        run,
        new=run.new + int(earlier["new"]),
        changed=run.changed + int(earlier["changed"]),
        scored=run.scored + int(earlier["scored"]),
        cost_usd=run.cost_usd + earlier["cost_usd"],
        strong=strong,
        possible=possible,
        strong_overflow=0,
        possible_overflow=0,
    )


# --------------------------------------------------------------------------- run


@dataclass
class RunOptions:
    dry_run: bool = False
    keep_server: bool = False
    scorer: str | None = None  # override settings.scorer
    force: bool = False  # allow a second real run on the same day


@dataclass
class RunReport:
    run_id: str
    digest: Digest
    markdown: str
    md_path: Path | None = None
    html_path: Path | None = None
    emailed: bool = False
    day: Digest | None = None  # the whole day's digest written to md_path


def _earlier_unsent(unsent: list[str], current: set[str], store: Store) -> str:
    earlier = [p for pid in unsent if pid not in current and (p := store.get_posting(pid))]
    if not earlier:
        return ""
    lines = ["", "## Strong matches from earlier digests (not emailed yet)", ""]
    lines += [f"- [{p.title}]({p.url}) · {p.company}" for p in earlier]
    return "\n".join(lines) + "\n"


FetchFn = Callable[[list[CompanyConfig], FetchSettings], FetchOutcome]


def _read_inputs(cfg: AppConfig) -> tuple[str, str]:
    s = cfg.settings
    resume_path, rubric_path = cfg.path(s.resume_path), cfg.config_path(s.rubric_path)
    if not resume_path.exists():
        raise RunFailed(
            f"missing {resume_path}: copy config/resume.example.md to config/resume.md"
            " and replace it with your resume"
        )
    if not rubric_path.exists():
        raise RunFailed(f"missing {rubric_path}")
    return resume_path.read_text(encoding="utf-8"), rubric_path.read_text(encoding="utf-8")


def run(
    cfg: AppConfig,
    opts: RunOptions,
    *,
    fetch: FetchFn = fetch_all,
    scorer_factory: ScorerFactory | None = None,
    model_name: str | None = None,
    send: Callable[[str, str, str], None] | None = None,
    today: date | None = None,
) -> RunReport:
    s = cfg.settings
    db_path = cfg.path(s.db_path)
    with RunLock(db_path.parent / ".lock"):
        if not opts.dry_run and not opts.force and db_path.exists():
            with Store(db_path) as check:
                at = check.ran_today()
            if at:
                day = today or datetime.now().date()
                raise AlreadyRanToday(at, cfg.path(s.digest_dir) / f"{day.isoformat()}.html")
        tmpdir: str | None = None
        if opts.dry_run:
            # Work on a throwaway copy so nothing is committed; scores are copied back after.
            tmpdir = tempfile.mkdtemp(prefix="jobscan-dry-")
            work_path = Path(tmpdir) / "jobs.db"
            if db_path.exists():
                shutil.copy2(db_path, work_path)
        else:
            work_path = db_path
        store = Store(work_path)
        try:
            return _run(cfg, opts, store, fetch, scorer_factory, model_name, send, today)
        finally:
            store.close()
            if tmpdir:
                with Store(db_path) as real:
                    kept = real.import_scores_from(work_path)
                if kept:
                    log.info("kept %d scores from the dry run", kept)
                shutil.rmtree(tmpdir, ignore_errors=True)
            if not opts.dry_run:
                with Store(db_path) as real:
                    real.prune_if_large()


def _run(
    cfg: AppConfig,
    opts: RunOptions,
    store: Store,
    fetch: FetchFn,
    scorer_factory: ScorerFactory | None,
    model_name: str | None,
    send: Callable[[str, str, str], None] | None,
    today: date | None,
) -> RunReport:
    s = cfg.settings
    resume, rubric = _read_inputs(cfg)
    day = today or datetime.now().date()
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
    inputs = (hash_resume(resume), parse_rubric_version(rubric))
    store.start_run(run_id, dry_run=opts.dry_run, resume_hash=inputs[0], rubric_version=inputs[1])
    tiers: dict[str, str] = {c.name: c.tier for c in cfg.companies}
    errors: list[str] = []
    try:
        # 1. fetch
        targets = [c for c in cfg.companies if c.platform != "manual"]
        outcome = fetch(targets, s.fetch)
        errors += [f"fetch {name}: {err}" for name, err in outcome.failures.items()]
        if targets and len(outcome.failures) > len(targets) / 2:
            raise RunFailed(
                f"{len(outcome.failures)} of {len(targets)} company feeds failed "
                f"(more than half): {', '.join(sorted(outcome.failures))}"
            )

        # 2. store + dedupe
        new = changed = closed = 0
        for company, postings in outcome.postings.items():
            sync = store.sync_company(company, postings)
            new, changed, closed = (
                new + len(sync.new),
                changed + len(sync.changed),
                closed + sync.closed,
            )
        store.commit()
        log.info("stored: %d new, %d changed, %d closed", new, changed, closed)

        # Scores are tied to the resume and rubric: if either changed since the last run,
        # re-queue open postings that were already scored so they are judged again.
        requeue_note = ""
        last = store.last_run_inputs(run_id)
        if last is not None and last != inputs:
            n = store.requeue_scored()
            store.commit()
            what = "resume" if last[0] != inputs[0] else "rubric"
            requeue_note = (
                f"Your {what} changed since the last run; {n} previously scored postings"
                " are queued for re-scoring."
            )
            log.info(requeue_note)

        kind = opts.scorer or s.scorer
        if scorer_factory is None:
            scorer_factory, model_getter = default_scorer_factory(
                cfg, keep_server=opts.keep_server, kind=kind
            )
        else:
            model_getter = lambda: model_name or scorer_model_name(cfg, kind)  # noqa: E731

        # 3. filter (freshness = pending: new, changed, or not yet scored successfully)
        # Companies removed from companies.yaml are ignored, even if postings are queued.
        pending = [p for p in store.pending_postings() if p.company in tiers]
        result = Filters(cfg.filters).apply(pending, tiers)
        # Already-scored postings (e.g. carried-over matches) cost nothing; never cap them.
        free = [p for p in result.capped if store.cached_score(p, model_getter(), *inputs[::-1])]
        if free:
            result.kept += free
            result.capped = [p for p in result.capped if p not in free]
        for rej in result.rejected:
            store.log_filter(run_id, rej.posting.id, rej.rule, rej.detail)
            store.clear_pending(rej.posting.id)
        for p in result.capped:
            store.log_filter(run_id, p.id, "cap", "over max_scored_per_run; kept for next run")
        store.commit()
        log.info(
            "filtered %d pending postings: %d to score, rejected %s",
            len(pending),
            len(result.kept),
            result.counts(),
        )

        # 4. score
        concurrency = s.local_model.max_concurrency if kind == "local" else 4
        scoring = ScoringOutcome()
        lazy = LazyScorer(scorer_factory)
        try:
            if result.kept:  # skip the server entirely when nothing survives filtering
                scoring = score_postings(
                    result.kept,
                    store=store,
                    scorer_factory=lazy.session,
                    model=model_getter(),
                    resume=resume,
                    rubric=rubric,
                    run_id=run_id,
                    max_concurrency=concurrency,
                    escalate=make_escalator(cfg, rubric, resume) if kind == "local" else None,
                )
            # 5. pick digest entries, then write recruiter messages (separate LLM task)
            by_id = {p.id: p for p in result.kept}
            strong, possible, overflow = select_for_digest(
                scoring.results,
                by_id,
                tiers,
                store,
                max_matches=s.digest.max_matches,
                one_per_company=s.digest.one_per_company,
                shown_today=[
                    shown
                    for pid in store.digest_postings_on(datetime.now().astimezone().date())
                    if (shown := store.get_posting(pid))
                ],
            )
            if s.outreach.enabled:
                wanted = [e for e in strong + possible if e.result.verdict in s.outreach.verdicts]
                messages, notes = messages_for(
                    [(e.posting, e.result) for e in wanted]
                    + earlier_today_needing_drafts(store, s.outreach.verdicts, wanted),
                    store=store,
                    get_llm=lazy.get,
                    model=model_getter(),
                    resume=resume,
                    concurrency=concurrency,
                )
                for e in wanted:
                    e.message = messages.get(e.posting.id)
                scoring.notes += notes
        finally:
            lazy.close()
        if requeue_note:
            scoring.notes.insert(0, requeue_note)
        if result.capped:
            scoring.notes.append(
                f"{len(result.capped)} matching postings were over the per-run cap of "
                f"{cfg.filters.max_scored_per_run}; they will be scored in later runs."
            )

        digest = Digest(
            day=day,
            fetched=outcome.fetched,
            new=new,
            changed=changed,
            scored=scoring.scored,
            cost_usd=scoring.cost_usd,
            strong=strong,
            possible=possible,
            strong_overflow=sum(e.result.verdict == "strong" for e in overflow),
            possible_overflow=sum(e.result.verdict == "possible" for e in overflow),
            failed_companies=outcome.failures,
            manual_companies=[c for c in cfg.companies if c.platform == "manual"],
            cost_cap_hit=scoring.cost_cap_hit,
            notes=scoring.notes,
            dry_run=opts.dry_run,
        )
        markdown = render_markdown(digest)
        report = RunReport(run_id=run_id, digest=digest, markdown=markdown)
        if not opts.dry_run:
            for e in strong + possible:
                store.record_notification(e.posting.id, "digest", e.result.verdict, run_id)
            for e in overflow:  # show them next run, from the score cache
                store.mark_pending(e.posting.id)
            store.commit()
            # One file per day, rebuilt with every match shown today (all runs).
            report.day = day_digest(digest, store, tiers, resume, run_id, cfg.filters.max_age_days)
            day_md = render_markdown(report.day)
            out_dir = cfg.path(s.digest_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            report.md_path = out_dir / f"{day.isoformat()}.md"
            report.html_path = out_dir / f"{day.isoformat()}.html"
            report.md_path.write_text(day_md, encoding="utf-8")
            report.html_path.write_text(render_html(day_md, report.day.subject), encoding="utf-8")

        # 6. email (optional; only with at least one strong match). Strong matches from
        # earlier digests whose email failed are retried here.
        if not opts.dry_run and s.email.enabled and email_configured():
            unsent = store.unsent_email_ids()
            if unsent:
                body = markdown + _earlier_unsent(unsent, {e.posting.id for e in strong}, store)
                sender = send or send_email
                try:
                    sender(digest.subject, body, render_html(body, digest.subject))
                except Exception as e:  # leave unrecorded so it retries next run
                    log.error("email failed: %s", e)
                    errors.append(f"email: {e}")
                else:
                    for pid in unsent:
                        store.record_notification(pid, "email", "strong", run_id)
                    store.commit()
                    report.emailed = True

        store.finish_run(
            run_id,
            "ok",
            fetched=outcome.fetched,
            new=new,
            changed=changed,
            filtered=len(result.kept),
            scored=scoring.scored,
            notified=len(strong) + len(possible),
            cost_usd=scoring.cost_usd,
            input_tokens=scoring.input_tokens,
            output_tokens=scoring.output_tokens,
            scoring_seconds=scoring.seconds,
            errors=errors,
        )
        return report
    except BaseException as e:
        store.rollback()
        store.finish_run(run_id, "failed", errors=[*errors, f"{type(e).__name__}: {e}"])
        raise
