# Architecture

jobscan is a single Python package with three front ends (CLI, MCP server, Docker) over
one core. Deterministic code does everything it can; the LLM does only judgment calls, behind
a strict JSON contract.

```mermaid
flowchart TB
    subgraph Front ends
        CLI[Typer CLI<br/>jobscan run / shortlist / ...]
        MCP[MCP server<br/>stdio or Streamable HTTP]
    end
    subgraph Core
        PIPE[pipeline.py<br/>job seeker run]
        REC[recruit.py<br/>resume screening]
        OUT[outreach.py<br/>recruiter drafts]
        FIL[filters.py<br/>rules, no LLM]
        FET[fetchers/<br/>Greenhouse, Lever, Ashby]
    end
    subgraph Models
        SC[scorers/<br/>one interface]
        V[vLLM, managed or external<br/>any OpenAI-compatible API]
        A[Claude API]
    end
    DB[(SQLite<br/>store.py)]
    CLI --> PIPE & REC & OUT
    MCP --> PIPE & REC & OUT
    PIPE --> FET --> DB
    PIPE --> FIL
    PIPE & REC & OUT --> SC
    SC --> V & A
    PIPE & REC & OUT <--> DB
```

## Modules

| Module | Responsibility |
| --- | --- |
| `cli.py` | Typer commands, logging setup (secrets masked), config discovery |
| `mcp_server.py` | MCP tools and resources over the same core functions |
| `pipeline.py` | One job-seeker run: lock, fetch, dedupe, filter, score, select, digest, email |
| `recruit.py` | Resume text extraction, redaction, screening, ranking, reports |
| `fetchers/` | One small class per job board. Retries with backoff, per-platform concurrency limits |
| `normalize.py` | Locations, remote/onsite, countries and regions from messy feed text |
| `filters.py` | Title, seniority, location, age and eligibility rules; every rejection logs its rule |
| `scorers/` | `complete(system, user, schema)` for each provider, plus a validate-and-retry-once contract |
| `vllm_server.py` | Start, health-check, reuse and stop a local vLLM server |
| `outreach.py` | Recruiter message drafts (separate prompt, separate cache) |
| `digest.py` | Markdown/HTML rendering, freshness and score badges |
| `store.py` | SQLite schema (versioned migrations) and every query |
| `evaluation.py` | Labelled-set metrics with bootstrap confidence intervals |
| `models.py` | Pydantic models for config, postings and LLM output, plus env overrides |

## Key decisions

**LLM last, and only where it adds judgment.** Fetching, dedupe and about 92% of filtering
are plain code. The model sees at most 60 postings a run, so a run costs nothing locally and
cents on Claude.

**A strict output contract.** Every LLM call uses JSON-schema structured output. Pydantic
validates the result, recomputes the verdict from the score band (the bands are the contract,
not the model's label), trims lists, and retries once. Failures are recorded and retried on
the next run, never shown as matches.

**Cache everything that cost a model call.** Scores are keyed by posting content hash, model,
rubric version and resume hash. Candidate assessments are keyed by resume text, job text,
model and rubric version. Dry runs keep their scores. Editing your resume or bumping a rubric
version re-queues exactly what it affects.

**Prompt layout for prefix caching.** The stable parts (rubric plus resume in job seeker mode,
rubric plus job description in recruiter mode) form the system prompt. The changing part is
the user message. vLLM's prefix cache and Claude's prompt cache both reuse the stable part.

**Provider-neutral scorers.** One small interface. The OpenAI-compatible scorer covers
managed vLLM, external vLLM, Ollama, LM Studio and hosted APIs. The Claude scorer adds cost
tracking and a per-run spend cap. Model choice is config or environment, never code.

**One model start per session.** `LazyScorer` starts the model on first use and shares it
between scoring, drafting and screening (and across MCP tool calls). Nothing starts at all
when everything is cached or filtered out.

**Idempotent, crash-safe runs.** A lock file prevents concurrent runs. Writes commit per
batch. A failed run is rolled back and recorded. Dedupe is based on what has been seen, not
on dates, so a missed day is caught up.

## Data model

SQLite at `data/jobs.db`, migrated with `PRAGMA user_version`:

| Table | Holds |
| --- | --- |
| `postings` | Normalized postings, first/last seen, closed state, `pending_score` flag |
| `scores` | Every LLM score with tokens, latency, cost, model, rubric and resume hash |
| `messages` | Recruiter drafts per posting version, model and prompt version |
| `notifications` | What was shown in a digest or emailed, and when |
| `runs` | One row per run: counts, cost, timing, errors, resume and rubric version |
| `filter_log` | Which rule rejected which posting in which run |
| `candidate_scores` | Recruiter-mode assessments per resume, job, model and rubric |

## Data, privacy and safety

- Personal config (`settings.yaml`, `companies.yaml`, `filters.yaml`, `rubric.md`,
  `resume.md`) is gitignored; the repo ships `*.example.*` templates that are used until you
  create your own (see [Configuration files](job-seeker.md#configuration-files)).
- Resumes, the database, digests, shortlists, eval labels, logs and `.env` are gitignored and never
  baked into the Docker image. `validate-config` warns if any of them is tracked by git.
- With the default local model, no resume or posting text leaves your machine.
- Recruiter mode redacts emails, phone numbers and links before a resume reaches the model.
- Logs mask API keys and passwords and never include resume text.
- A posting missing from its feed for two consecutive runs is marked closed. Past 50 MB, the
  database prunes descriptions of postings closed more than 90 days ago.
- Feeds are fetched politely: 20 s timeout, 3 retries with backoff on 429/5xx, at most 2
  concurrent requests per platform, and a User-Agent with a contact (`fetch.contact`).
- The MCP server only reads from allow-listed folders and binds HTTP to localhost by default.

## Development

```bash
uv sync                         # dev tools included
uv run ruff check && uv run ruff format --check
uv run mypy --strict src
uv run pytest --cov             # recorded fixtures and a fake model: no network or GPU
```

The test suite (215 tests, 94% coverage) covers fetch fixtures for every platform, each
filter rule, store migrations and dedupe, the full pipeline with a fake scorer, recruiter
screening and reports, and the MCP server through an in-process MCP client. CI runs the same
checks on every push (`.github/workflows/ci.yml`).

The digest snapshot is `tests/snapshots/digest.md`. After an intentional layout change,
regenerate it with `UPDATE_SNAPSHOTS=1 uv run pytest tests/test_digest.py`.

Security model and audit results: [security.md](security.md).
