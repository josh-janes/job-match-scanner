"""SQLite storage: postings, scores, notifications, runs, and dedupe rules."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from jobscan.models import Posting, ScoreResult

log = logging.getLogger(__name__)

CLOSE_AFTER_MISSED_RUNS = 2

MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE postings (
        id TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        company TEXT NOT NULL,
        platform_job_id TEXT NOT NULL,
        title TEXT NOT NULL,
        location_text TEXT NOT NULL,
        workplace TEXT,
        countries TEXT NOT NULL DEFAULT '[]',
        department TEXT,
        url TEXT NOT NULL,
        posted_at TEXT,
        comp_text TEXT,
        description TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        closed_at TEXT,
        missed_runs INTEGER NOT NULL DEFAULT 0,
        pending_score INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX postings_company ON postings(company);
    CREATE INDEX postings_url ON postings(url);

    CREATE TABLE scores (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        posting_id TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        model TEXT NOT NULL,
        rubric_version TEXT NOT NULL,
        score INTEGER NOT NULL,
        verdict TEXT NOT NULL,
        json TEXT NOT NULL,
        scored_at TEXT NOT NULL,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        latency_s REAL NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        run_id TEXT
    );
    CREATE INDEX scores_key ON scores(posting_id, content_hash, model, rubric_version);

    CREATE TABLE notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        posting_id TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        channel TEXT NOT NULL,
        verdict TEXT,
        run_id TEXT
    );
    CREATE INDEX notifications_posting ON notifications(posting_id, channel);

    CREATE TABLE runs (
        run_id TEXT PRIMARY KEY,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL DEFAULT 'running',
        dry_run INTEGER NOT NULL DEFAULT 0,
        fetched INTEGER NOT NULL DEFAULT 0,
        new INTEGER NOT NULL DEFAULT 0,
        changed INTEGER NOT NULL DEFAULT 0,
        filtered INTEGER NOT NULL DEFAULT 0,
        scored INTEGER NOT NULL DEFAULT 0,
        notified INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        scoring_seconds REAL NOT NULL DEFAULT 0,
        errors TEXT NOT NULL DEFAULT '[]'
    );

    CREATE TABLE filter_log (
        run_id TEXT NOT NULL,
        posting_id TEXT NOT NULL,
        rule TEXT NOT NULL,
        detail TEXT
    );
    CREATE INDEX filter_log_run ON filter_log(run_id);
    """,
    # v2: recruiter messages, one per posting version, model and prompt version
    """
    CREATE TABLE messages (
        posting_id TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        model TEXT NOT NULL,
        prompt_version TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (posting_id, content_hash, model, prompt_version)
    );
    """,
    # v3: tie scores and runs to the resume they were made with
    """
    ALTER TABLE scores ADD COLUMN resume_hash TEXT NOT NULL DEFAULT '';
    DROP INDEX scores_key;
    CREATE INDEX scores_key ON scores(posting_id, content_hash, model, rubric_version, resume_hash);
    ALTER TABLE runs ADD COLUMN resume_hash TEXT NOT NULL DEFAULT '';
    ALTER TABLE runs ADD COLUMN rubric_version TEXT NOT NULL DEFAULT '';
    """,
    # v4: recruiter mode, one assessment per resume text, job text, model and rubric version
    """
    CREATE TABLE candidate_scores (
        candidate_hash TEXT NOT NULL,
        job_hash TEXT NOT NULL,
        model TEXT NOT NULL,
        rubric_version TEXT NOT NULL,
        json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (candidate_hash, job_hash, model, rubric_version)
    );
    """,
]

POSTING_FIELDS = [
    "id",
    "platform",
    "company",
    "platform_job_id",
    "title",
    "location_text",
    "workplace",
    "countries",
    "department",
    "url",
    "posted_at",
    "comp_text",
    "description",
    "content_hash",
]


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


@dataclass
class SyncResult:
    new: list[Posting] = field(default_factory=list)
    changed: list[Posting] = field(default_factory=list)
    closed: int = 0


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    # ------------------------------------------------------------------ lifecycle

    def _migrate(self) -> None:
        version: int = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
            log.info("migrating %s to schema v%d", self.path, i)
            self.conn.executescript(script)
            self.conn.execute(f"PRAGMA user_version = {i}")
        self.conn.commit()

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()

    # ------------------------------------------------------------------ postings

    @staticmethod
    def _row_values(p: Posting) -> list[Any]:
        d = p.model_dump()
        d["countries"] = json.dumps(d["countries"])
        d["posted_at"] = iso(p.posted_at)
        return [d[f] for f in POSTING_FIELDS]

    @staticmethod
    def _to_posting(row: sqlite3.Row) -> Posting:
        d = {f: row[f] for f in POSTING_FIELDS}
        d["countries"] = json.loads(d["countries"] or "[]")
        return Posting.model_validate(d)

    def sync_company(
        self, company: str, postings: Iterable[Posting], now: datetime | None = None
    ) -> SyncResult:
        """Upsert one company's feed and apply the dedupe rules.

        - new: id not in postings
        - changed: content_hash differs (marked for re-scoring)
        - missing from the feed for 2 consecutive runs: closed_at set
        """
        now_s = iso(now or utcnow())
        result = SyncResult()
        seen: set[str] = set()
        existing = {
            r["id"]: r
            for r in self.conn.execute(
                "SELECT id, content_hash, closed_at, missed_runs FROM postings WHERE company = ?",
                (company,),
            )
        }
        cols = ", ".join(POSTING_FIELDS)
        marks = ", ".join("?" for _ in POSTING_FIELDS)
        for p in postings:
            if p.id in seen:
                continue
            seen.add(p.id)
            row = existing.get(p.id)
            if row is None:
                self.conn.execute(
                    f"INSERT INTO postings ({cols}, first_seen, last_seen, pending_score) "
                    f"VALUES ({marks}, ?, ?, 1)",
                    [*self._row_values(p), now_s, now_s],
                )
                result.new.append(p)
                continue
            changed = row["content_hash"] != p.content_hash
            sets = ", ".join(f"{f} = ?" for f in POSTING_FIELDS[1:])
            self.conn.execute(
                f"UPDATE postings SET {sets}, last_seen = ?, closed_at = NULL, missed_runs = 0"
                + (", pending_score = 1" if changed else "")
                + " WHERE id = ?",
                [*self._row_values(p)[1:], now_s, p.id],
            )
            if changed:
                result.changed.append(p)
        for pid, row in existing.items():
            if pid in seen or row["closed_at"] is not None:
                continue
            missed = row["missed_runs"] + 1
            closed_at = now_s if missed >= CLOSE_AFTER_MISSED_RUNS else None
            self.conn.execute(
                "UPDATE postings SET missed_runs = ?, closed_at = ? WHERE id = ?",
                (missed, closed_at, pid),
            )
            if closed_at:
                result.closed += 1
        return result

    def get_posting(self, posting_id: str) -> Posting | None:
        row = self.conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()
        return self._to_posting(row) if row else None

    def get_posting_by_url(self, url: str) -> Posting | None:
        row = self.conn.execute(
            "SELECT * FROM postings WHERE url = ? ORDER BY last_seen DESC LIMIT 1", (url,)
        ).fetchone()
        return self._to_posting(row) if row else None

    def pending_postings(self) -> list[Posting]:
        """Open postings that are new, changed, or still waiting for a successful score."""
        rows = self.conn.execute(
            "SELECT * FROM postings WHERE pending_score = 1 AND closed_at IS NULL"
        )
        return [self._to_posting(r) for r in rows]

    def posting_state(self, posting_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT first_seen, last_seen, closed_at, missed_runs, pending_score "
            "FROM postings WHERE id = ?",
            (posting_id,),
        ).fetchone()
        return row

    def clear_pending(self, posting_id: str) -> None:
        self.conn.execute("UPDATE postings SET pending_score = 0 WHERE id = ?", (posting_id,))

    def mark_pending(self, posting_id: str) -> None:
        self.conn.execute("UPDATE postings SET pending_score = 1 WHERE id = ?", (posting_id,))

    def log_filter(self, run_id: str, posting_id: str, rule: str, detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO filter_log (run_id, posting_id, rule, detail) VALUES (?, ?, ?, ?)",
            (run_id, posting_id, rule, detail),
        )

    def count_postings(self, *, open_only: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM postings" + (" WHERE closed_at IS NULL" if open_only else "")
        n: int = self.conn.execute(sql).fetchone()[0]
        return n

    # ------------------------------------------------------------------ scores

    def cached_score(
        self, posting: Posting, model: str, rubric_version: str, resume_hash: str
    ) -> ScoreResult | None:
        row = self.conn.execute(
            "SELECT json FROM scores WHERE posting_id = ? AND content_hash = ? AND model = ? "
            "AND rubric_version = ? AND resume_hash = ? AND verdict != 'error'"
            " ORDER BY id DESC LIMIT 1",
            (posting.id, posting.content_hash, model, rubric_version, resume_hash),
        ).fetchone()
        return ScoreResult.model_validate_json(row["json"]) if row else None

    def previous_verdict(self, posting_id: str, before_hash: str) -> str | None:
        """Most recent successful verdict for an earlier version of a posting."""
        row = self.conn.execute(
            "SELECT verdict FROM scores WHERE posting_id = ? AND content_hash != ? "
            "AND verdict != 'error' ORDER BY id DESC LIMIT 1",
            (posting_id, before_hash),
        ).fetchone()
        return row["verdict"] if row else None

    def save_score(self, result: ScoreResult, run_id: str | None) -> None:
        self.conn.execute(
            "INSERT INTO scores (posting_id, content_hash, model, rubric_version, score, verdict,"
            " json, scored_at, input_tokens, output_tokens, latency_s, cost_usd, run_id,"
            " resume_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result.posting_id,
                result.content_hash,
                result.model,
                result.rubric_version,
                result.score,
                result.verdict,
                result.model_dump_json(),
                iso(utcnow()),
                result.input_tokens,
                result.output_tokens,
                result.latency_s,
                result.cost_usd,
                run_id,
                result.resume_hash,
            ),
        )

    def import_scores_from(self, other: Path) -> int:
        """Copy scores and recruiter messages from another database (kept from dry runs)."""
        self.conn.execute("ATTACH DATABASE ? AS other", (str(other),))
        try:
            cur = self.conn.execute(
                "INSERT INTO scores (posting_id, content_hash, model, rubric_version, score,"
                " verdict, json, scored_at, input_tokens, output_tokens, latency_s, cost_usd,"
                " run_id, resume_hash)"
                " SELECT o.posting_id, o.content_hash, o.model, o.rubric_version, o.score,"
                " o.verdict, o.json, o.scored_at, o.input_tokens, o.output_tokens, o.latency_s,"
                " o.cost_usd, NULL, o.resume_hash FROM other.scores o"
                " WHERE o.verdict != 'error' AND NOT EXISTS (SELECT 1 FROM main.scores m"
                "  WHERE m.posting_id = o.posting_id AND m.content_hash = o.content_hash"
                "  AND m.model = o.model AND m.rubric_version = o.rubric_version"
                "  AND m.resume_hash = o.resume_hash)"
            )
            n = cur.rowcount
            self.conn.execute("INSERT OR IGNORE INTO messages SELECT * FROM other.messages")
            self.conn.commit()
        finally:
            self.conn.execute("DETACH DATABASE other")
        return n

    # ------------------------------------------------------------------ recruiter messages

    def get_message(self, posting: Posting, model: str, prompt_version: str) -> str | None:
        row = self.conn.execute(
            "SELECT message FROM messages WHERE posting_id = ? AND content_hash = ?"
            " AND model = ? AND prompt_version = ?",
            (posting.id, posting.content_hash, model, prompt_version),
        ).fetchone()
        return row["message"] if row else None

    def save_message(self, posting: Posting, model: str, prompt_version: str, message: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO messages (posting_id, content_hash, model, prompt_version,"
            " message, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (posting.id, posting.content_hash, model, prompt_version, message, iso(utcnow())),
        )

    # ------------------------------------------------------------------ recruiter mode

    def get_candidate_json(
        self, candidate_hash: str, job_hash: str, model: str, rubric_version: str
    ) -> str | None:
        row = self.conn.execute(
            "SELECT json FROM candidate_scores WHERE candidate_hash = ? AND job_hash = ?"
            " AND model = ? AND rubric_version = ?",
            (candidate_hash, job_hash, model, rubric_version),
        ).fetchone()
        return row["json"] if row else None

    def save_candidate_json(
        self, candidate_hash: str, job_hash: str, model: str, rubric_version: str, data: str
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO candidate_scores (candidate_hash, job_hash, model,"
            " rubric_version, json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (candidate_hash, job_hash, model, rubric_version, data, iso(utcnow())),
        )

    def search_postings(
        self,
        query: str = "",
        company: str | None = None,
        *,
        open_only: bool = True,
        limit: int = 20,
    ) -> list[Posting]:
        """Every word of `query` must appear in the title or description. Postings with
        more of the words in the title come first, then newest first."""
        where = ["1 = 1"]
        args: list[Any] = []
        if open_only:
            where.append("closed_at IS NULL")
        if company:
            where.append("lower(company) = lower(?)")
            args.append(company)
        title_hits: list[str] = []
        title_args: list[str] = []
        for word in query.split():
            like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\')")
            args += [like, like]
            title_hits.append("(title LIKE ? ESCAPE '\\')")
            title_args.append(like)
        order = f"({' + '.join(title_hits)}) DESC, " if title_hits else ""
        sql = (
            f"SELECT * FROM postings WHERE {' AND '.join(where)}"
            f" ORDER BY {order}COALESCE(posted_at, first_seen) DESC LIMIT ?"
        )
        args += [*title_args, limit]
        return [self._to_posting(r) for r in self.conn.execute(sql, args)]

    def last_real_run(self) -> sqlite3.Row | None:
        return self.conn.execute(  # type: ignore[no-any-return]
            "SELECT started_at, status FROM runs WHERE dry_run = 0 ORDER BY started_at DESC LIMIT 1"
        ).fetchone()

    def any_latest_score(self, posting_id: str) -> ScoreResult | None:
        """The newest successful score for a posting, whatever its verdict."""
        row = self.conn.execute(
            "SELECT json FROM scores WHERE posting_id = ? AND verdict != 'error'"
            " ORDER BY id DESC LIMIT 1",
            (posting_id,),
        ).fetchone()
        return ScoreResult.model_validate_json(row["json"]) if row else None

    # ------------------------------------------------------------------ notifications

    def notified_verdicts(self, posting_id: str, channel: str = "digest") -> set[str]:
        rows = self.conn.execute(
            "SELECT verdict FROM notifications WHERE posting_id = ? AND channel = ?",
            (posting_id, channel),
        )
        return {r["verdict"] for r in rows}

    def record_notification(
        self, posting_id: str, channel: str, verdict: str, run_id: str | None
    ) -> None:
        self.conn.execute(
            "INSERT INTO notifications (posting_id, sent_at, channel, verdict, run_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (posting_id, iso(utcnow()), channel, verdict, run_id),
        )

    def digest_postings_on(self, day: date) -> dict[str, str]:
        """posting id -> best verdict shown in a digest on `day` (local time)."""
        since = iso(utcnow() - timedelta(days=3))
        rows = self.conn.execute(
            "SELECT posting_id, verdict, sent_at FROM notifications"
            " WHERE channel = 'digest' AND sent_at >= ?",
            (since,),
        )
        out: dict[str, str] = {}
        for r in rows:
            if datetime.fromisoformat(r["sent_at"]).astimezone().date() != day:
                continue
            if out.get(r["posting_id"]) != "strong":
                out[r["posting_id"]] = r["verdict"]
        return out

    def ran_today(self) -> str | None:
        """Local start time (HH:MM) of today's successful run, if there was one."""
        since = iso(utcnow() - timedelta(days=2))
        today = datetime.now().astimezone().date()
        rows = self.conn.execute(
            "SELECT started_at FROM runs WHERE status = 'ok' AND dry_run = 0"
            " AND started_at >= ? ORDER BY started_at DESC",
            (since,),
        )
        for r in rows:
            started = datetime.fromisoformat(r["started_at"]).astimezone()
            if started.date() == today:
                return started.strftime("%H:%M")
        return None

    def latest_score(self, posting_id: str, verdict: str) -> ScoreResult | None:
        row = self.conn.execute(
            "SELECT json FROM scores WHERE posting_id = ? AND verdict = ? ORDER BY id DESC LIMIT 1",
            (posting_id, verdict),
        ).fetchone()
        return ScoreResult.model_validate_json(row["json"]) if row else None

    def run_totals_on(self, day: date, exclude_run: str) -> dict[str, float]:
        """Sums of new/changed/scored/cost over the day's successful runs (local time)."""
        totals = {"new": 0.0, "changed": 0.0, "scored": 0.0, "cost_usd": 0.0}
        since = iso(utcnow() - timedelta(days=3))
        rows = self.conn.execute(
            "SELECT started_at, new, changed, scored, cost_usd FROM runs"
            " WHERE status = 'ok' AND run_id != ? AND started_at >= ?",
            (exclude_run, since),
        )
        for r in rows:
            if datetime.fromisoformat(r["started_at"]).astimezone().date() == day:
                for k in totals:
                    totals[k] += r[k]
        return totals

    def unsent_email_ids(self, since_days: int = 7) -> list[str]:
        """Strong postings shown in a recent digest whose email never went out."""
        cutoff = iso(utcnow() - timedelta(days=since_days))
        rows = self.conn.execute(
            "SELECT DISTINCT d.posting_id FROM notifications d WHERE d.channel = 'digest'"
            " AND d.verdict = 'strong' AND d.sent_at >= ? AND NOT EXISTS (SELECT 1"
            "  FROM notifications e WHERE e.posting_id = d.posting_id AND e.channel = 'email')",
            (cutoff,),
        )
        return [r["posting_id"] for r in rows]

    # ------------------------------------------------------------------ runs

    def start_run(
        self, run_id: str, *, dry_run: bool, resume_hash: str = "", rubric_version: str = ""
    ) -> None:
        self.conn.execute(
            "INSERT INTO runs (run_id, started_at, dry_run, resume_hash, rubric_version)"
            " VALUES (?, ?, ?, ?, ?)",
            (run_id, iso(utcnow()), int(dry_run), resume_hash, rubric_version),
        )
        self.conn.commit()

    def last_run_inputs(self, before_run: str) -> tuple[str, str] | None:
        """(resume_hash, rubric_version) of the latest successful earlier run, if any."""
        row = self.conn.execute(
            "SELECT resume_hash, rubric_version FROM runs WHERE status = 'ok' AND run_id != ?"
            " ORDER BY started_at DESC LIMIT 1",
            (before_run,),
        ).fetchone()
        return (row["resume_hash"], row["rubric_version"]) if row else None

    def requeue_scored(self) -> int:
        """Queue open, successfully scored postings for re-scoring. Postings already shown
        as strong are skipped: they can never be shown again, so re-scoring them would only
        use up the per-run budget."""
        cur = self.conn.execute(
            "UPDATE postings SET pending_score = 1 WHERE closed_at IS NULL"
            " AND pending_score = 0 AND EXISTS (SELECT 1 FROM scores s"
            "  WHERE s.posting_id = postings.id AND s.verdict != 'error')"
            " AND NOT EXISTS (SELECT 1 FROM notifications n WHERE n.posting_id = postings.id"
            "  AND n.channel = 'digest' AND n.verdict = 'strong')"
        )
        return cur.rowcount

    def finish_run(self, run_id: str, status: str, **stats: Any) -> None:
        allowed = {
            "fetched",
            "new",
            "changed",
            "filtered",
            "scored",
            "notified",
            "cost_usd",
            "input_tokens",
            "output_tokens",
            "scoring_seconds",
            "errors",
        }
        unknown = set(stats) - allowed
        if unknown:
            raise ValueError(f"unknown run stats: {unknown}")
        if "errors" in stats:
            stats["errors"] = json.dumps(stats["errors"])
        sets = "".join(f", {k} = ?" for k in stats)
        self.conn.execute(
            f"UPDATE runs SET finished_at = ?, status = ?{sets} WHERE run_id = ?",
            [iso(utcnow()), status, *stats.values(), run_id],
        )
        self.conn.commit()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ maintenance

    def prune_if_large(self, max_mb: float = 50, older_than_days: int = 90) -> int:
        """Blank descriptions of long-closed postings once the database passes max_mb."""
        size_mb = self.path.stat().st_size / 1_000_000 if self.path.exists() else 0
        if size_mb <= max_mb:
            return 0
        cutoff = iso(utcnow() - timedelta(days=older_than_days))
        cur = self.conn.execute(
            "UPDATE postings SET description = '' WHERE closed_at IS NOT NULL"
            " AND closed_at < ? AND description != ''",
            (cutoff,),
        )
        self.conn.commit()
        if cur.rowcount:
            self.conn.execute("VACUUM")
        log.info("pruned %d closed postings (db was %.1f MB)", cur.rowcount, size_mb)
        return cur.rowcount
