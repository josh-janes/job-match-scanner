# Job Match Scanner

LLM-powered matching between people and jobs, running on your own GPU or any model you choose.

- **Job seeker mode** watches the job boards of companies you choose, filters thousands of postings down to
  the few worth reading, scores each against your resume, and writes a daily digest with a
  draft recruiter message for every strong match.
- **Recruiter mode** takes a folder of resumes (PDF, Word, Markdown) and a job description and
  returns an evidence-based shortlist: who meets which requirements, what's missing, and what
  to ask in the screen call.
- **MCP server:** every feature is a tool for Claude Code or any MCP agent, e.g. *"shortlist
  these resumes for this role"* or *"any strong matches today? draft a message."*

```text
$ jobscan shortlist --resumes examples/recruit/resumes --job examples/recruit/job-senior-backend.md
screening 5 resumes for: Senior Backend Engineer, Payments Platform
  1.  95 strong   alex-rivera  Alex Rivera is an exceptional match with direct fintech experience...
  2.  88 strong   priya-natarajan  Priya is a strong technical match with 5+ years of Python, PostgreSQL...
  3.  68 possible samira-haddad  Strong domain fit with relevant Python/PostgreSQL payments experience...
report: shortlists/senior-backend-engineer-payments-platform-20261125-115633.md (also .html, .csv)
```

**[Quick start](QUICKSTART.md)** · [Recruiter mode](docs/recruiter-mode.md) ·
[Job seeker mode](docs/job-seeker.md) · [MCP server](docs/mcp.md) ·
[Models](docs/models.md) · [Docker](docs/docker.md) · [Architecture](docs/architecture.md) ·
[Evaluation](docs/evaluation.md) · [Security](docs/security.md)

## How it works

```mermaid
flowchart LR
    subgraph seeker [Job seeker]
        F[Greenhouse / Lever / Ashby<br/>thousands of postings] --> D[dedupe<br/>SQLite] --> R[rule filters<br/>~92% removed] --> S1[LLM score<br/>vs resume]
        S1 --> G[daily digest<br/>+ recruiter drafts]
    end
    subgraph recruiter [Recruiter]
        C[resume folder<br/>pdf, docx, md] --> X[extract + redact] --> S2[LLM score<br/>vs job + rubric] --> L[ranked shortlist<br/>MD / HTML / CSV]
    end
    S1 & S2 --> M{{vLLM · Ollama · any OpenAI-compatible API · Claude}}
    A[Claude Code / MCP agents] -.tools.-> seeker & recruiter
```

## Engineering highlights

- **The LLM only does judgment.** Fetching, dedupe and about 92% of filtering are plain
  code, so the model sees at most 60 postings a run. Every rejection records the rule that
  caused it.
- **Strict output contract.** JSON-schema structured output, Pydantic validation, verdicts
  recomputed from score bands, one retry, and failures retried next run, never shown as
  results.
- **Fast local inference.** Prompts put the stable part (rubric + resume, or rubric + job)
  first, so vLLM's prefix cache reuses it. A 27B model screens five resumes in about 10 s
  on one RTX 4090, and a day's job scoring costs $0.
- **Caching keyed on what matters.** Results are keyed by content hash, model, rubric version
  and resume hash. Editing your resume re-scores exactly what it affects. Re-running a
  shortlist after adding three resumes scores only those three.
- **Any model.** Managed vLLM by default; set one variable for Ollama, LM Studio, a hosted
  API or Claude (with a per-run spend cap). See [docs/models.md](docs/models.md).
- **Responsible screening.** A rubric that demands evidence, fairness rules (no protected
  traits, prestige, gaps or writing polish), contact-detail redaction, and no silent
  rejections. Every report says it is a first pass, not a hiring decision. See
  [why and its limits](docs/recruiter-mode.md#fairness-and-responsible-use).
- **MCP done properly.** Outcome-level tools with typed structured output, tool annotations,
  input bounds, a path allow-list, progress notifications, actionable tool errors, and a model
  that starts once per session. See [docs/mcp.md](docs/mcp.md).
- **Measured, not vibed.** An eval harness reports precision/recall with bootstrap confidence
  intervals, a confusion matrix, rank correlation and run-to-run stability.
- **Production hygiene.** Typed throughout (`mypy --strict`), 215 tests at 94% coverage with no
  network or GPU needed, ruff, CI, SQLite migrations, run locking, secret masking in logs,
  polite fetching, and a non-root Docker image.

## Quick start

```bash
# Docker + NVIDIA GPU
docker compose up -d vllm
docker compose run --rm jobscan shortlist \
  --resumes examples/recruit/resumes --job examples/recruit/job-senior-backend.md

# Or natively (Linux/WSL2 + GPU): jobscan manages vLLM itself
uv sync --extra local && uv run jobscan shortlist \
  --resumes examples/recruit/resumes --job examples/recruit/job-senior-backend.md

# Connect Claude Code
claude mcp add jobscan -- uv run --directory "$PWD" jobscan mcp
```

No GPU? Use Ollama or Claude; see [QUICKSTART.md](QUICKSTART.md).

## Commands

| Command | What it does |
| --- | --- |
| `jobscan shortlist --resumes DIR --job FILE` | Rank resumes against a job description |
| `jobscan run` | Daily job-seeker pipeline: fetch, filter, score, digest, email |
| `jobscan score` / `message --posting-id ID` | Score one posting / draft a recruiter message |
| `jobscan mcp` | MCP server (stdio, or `--transport streamable-http`) |
| `jobscan validate-config` | Check config and ping every job board |
| `jobscan eval` | Measure scorer agreement with your labels |
| `jobscan serve-check` | Start the model and score a sample |

## Tech

Python 3.12 · uv · Typer · Pydantic v2 · httpx · SQLite · vLLM (Qwen3.6-27B, 4-bit) ·
OpenAI-compatible API · Anthropic SDK · MCP Python SDK 2.x · pypdf · pytest · mypy · ruff ·
Docker · GitHub Actions

## Project layout

```text
src/jobscan/       core package (CLI, MCP server, pipeline, recruit, scorers, fetchers, store)
config/            *.example.* templates; your own copies (and resume.md) are gitignored
examples/recruit/  a sample job description and five fictional resumes (md, pdf, docx)
tests/             215 tests: fixtures for every job board, fake model, in-process MCP client
eval/              labelled evaluation set and results
docs/              guides and architecture
```

## License

[MIT](LICENSE)
