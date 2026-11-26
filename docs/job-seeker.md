# Job seeker mode

Pull open roles from target companies' public job feeds (Greenhouse, Lever, Ashby), filter
them with plain rules, score the survivors against your resume with an LLM, and get one
short digest a day.

```
fetch (feeds) -> store + dedupe (SQLite) -> filter (~92% removed) -> score (LLM) -> digest (MD + HTML, optional email)
```

- Plain code does fetching, filtering and dedupe. The LLM only sees what survives the filters
  (at most 60 a run).
- The digest holds at most 10 roles a day, one per company, strong matches first. Anything
  that doesn't fit is carried over to the next day. One real run per day (`--force` overrides).
- A posting is never shown twice, unless it changes and its verdict rises to `strong`.
- Each strong match comes with a draft recruiter message.

## Setup (native)

This section covers a native install, where jobscan starts vLLM itself. That needs Linux or
Windows WSL2, an NVIDIA GPU with 24 GB (RTX 4090 class), a current driver, and
[uv](https://docs.astral.sh/uv/). No GPU? Use [Docker](docker.md) with Ollama or Claude, or see
[models.md](models.md).

1. Install dependencies:

   ```bash
   uv sync --extra local            # add --extra claude for the optional Claude fallback
   ```

   vLLM pins its own PyTorch/CUDA build and adds several GB. If the repo lives in a synced
   folder (OneDrive, Dropbox), keep the environment on the Linux filesystem instead:

   ```bash
   export UV_PROJECT_ENVIRONMENT=~/.venvs/job-match-scanner   # put in ~/.bashrc
   uv sync --extra local --extra claude
   ```

2. `cp .env.example .env` and fill in what you need (everything is optional; see below).
3. Put your resume in `config/resume.md` (Markdown; gitignored), then check the config and
   every feed:

   ```bash
   uv run jobscan validate-config
   ```

4. Start the model once. The first run downloads about 19 GB of weights:

   ```bash
   uv run jobscan serve-check
   ```

5. Preview, then run for real:

   ```bash
   uv run jobscan run --dry-run     # prints the digest, records and sends nothing
   uv run jobscan run --open        # writes digests/YYYY-MM-DD.md/.html and opens it
   ```

### Configuration files

Everything specific to you lives in gitignored files under `config/`. The repo ships a
template for each one, and jobscan uses the template until you create your own copy:

| Your file (gitignored) | Template | Holds |
| --- | --- | --- |
| `settings.yaml` | `settings.example.yaml` | model, digest, outreach, contact for the User-Agent, `do_not_add` |
| `companies.yaml` | `companies.example.yaml` | the companies you watch, and their tiers |
| `filters.yaml` | `filters.example.yaml` | titles, seniority and locations you want |
| `rubric.md` | `rubric.example.md` | what a strong match means to you |
| `resume.md` | `resume.example.md` | your resume (required; there's no fallback) |

`candidate_rubric.md` (recruiter mode) is generic and committed. `eval/labels.csv` (your
labels) is gitignored too; `eval/labels.example.csv` shows the format. `jobscan validate-config`
says which templates are in use, and warns if git tracks any personal file.

### Environment variables (`.env`)

| Variable | Purpose |
| --- | --- |
| `JOBSCAN_MODEL`, `JOBSCAN_LLM_BASE_URL`, `JOBSCAN_LLM_API_KEY`, `JOBSCAN_SCORER` | Pick the model and server without editing YAML ([models.md](models.md)) |
| `HF_TOKEN` | Hugging Face access, only if the weights download needs it |
| `HF_HOME` | Weight cache location (default `~/.cache/huggingface`) |
| `VLLM_PORT` | Local vLLM port (default 8000) |
| `ANTHROPIC_API_KEY` | Claude fallback when vLLM can't start, `--scorer anthropic`, and escalation |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `DIGEST_TO` | Email digest; enabled only when `SMTP_HOST` is set |

Gmail works with `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587` and an
[app password](https://support.google.com/accounts/answer/185833). The email is sent only when
there is at least one strong match. If a send fails, it is retried on the next run.

### One-click run on Windows

`Run Job Scanner.bat` runs a fresh scan inside WSL and opens today's digest. Double-click it
in the project folder, or copy it to your desktop and set `REPO` near the top of the file to
the project folder. It uses `~/.venvs/job-match-scanner` inside WSL.

## Commands

| Command | What it does |
| --- | --- |
| `jobscan run` | Full pipeline: fetch, store, filter, score, digest, notify |
| `jobscan run --dry-run` | Everything except sending and committing; prints the digest (scores are kept as a cache) |
| `jobscan run --open` | Also opens the HTML digest in your browser (works from WSL) |
| `jobscan run --force` | Run again on a day that already had a real run |
| `jobscan run --keep-server` | Leave vLLM running after the run, for quick repeat runs |
| `jobscan run --scorer anthropic` | Score with Claude instead of the local model for this run |
| `jobscan fetch --company Jane` | Fetch and print normalized postings for one company (`--json` for full records) |
| `jobscan score --posting-id <id>` | Score one stored posting and print the JSON |
| `jobscan message --posting-id <id>` | Draft a recruiter message for any stored posting (`--fresh` ignores the cache) |
| `jobscan validate-config` | Check the YAML files and ping each company's feed (`--offline` skips the pings) |
| `jobscan eval` | Run the evaluation harness ([evaluation.md](evaluation.md)) |
| `jobscan serve-check` | Start the model (or use `local_model.base_url`), score one sample posting |
| `jobscan shortlist` | Recruiter mode ([recruiter-mode.md](recruiter-mode.md)) |
| `jobscan mcp` | MCP server for Claude Code and other agents ([mcp.md](mcp.md)) |

A run exits non-zero with a clear message if more than half of the feeds fail, the config is
invalid, another run is in progress, or the model can't start and there is no Claude key.

## Adding a company

Add one entry to `config/companies.yaml`. No code changes are needed:

```yaml
- name: Example Co
  platform: ashby        # greenhouse | lever | ashby | manual
  token: exampleco       # the board slug, e.g. jobs.ashbyhq.com/exampleco
  tier: tier2            # priority | tier2 | warm_intro | later
```

To find the token, look at the company's careers page URL (`boards.greenhouse.io/<token>`,
`jobs.lever.co/<token>`, `jobs.ashbyhq.com/<token>`). Then run `uv run jobscan validate-config`:
a wrong token shows `FAIL` (HTTP 404) or `WARN` (0 postings). Companies on Workday or custom
sites use `platform: manual` with a `careers_url`; they are listed in the digest footer as a
reminder to check by hand.

Tiers decide which postings get scored first when more than 60 survive the filters, and add a
note to the digest: `warm_intro` means "find a referral before applying", and `later` means
"previously rejected; check timing".

## The daily digest

`digests/YYYY-MM-DD.md` and `.html`, rebuilt after each run with everything shown that day.

- At most `digest.max_matches` (10) roles a day and one per company, strong matches first,
  best score first. The rest are carried over to the next day's run from the score cache.
- Each entry shows the posting date with a freshness colour (🟢 ≤3 days, 🟡 ≤7, 🟠 ≤14,
  🔴 older) and a score colour (🟩 90+, 🟦 80-89, 🟨 65-79).
- Roles open longer than `max_age_days` (30, in `config/filters.yaml`) are dropped.

## Recruiter messages

Each strong match in the digest comes with a short draft message (at most about 100 words) to
a recruiter. It names the role and gives two concrete reasons from your resume, then a short
ask. Writing it is a separate LLM call from scoring. It uses the same model and server in the
same run, and it is cached per posting version, so each draft is written once. Drafts
sometimes stretch a claim or drop the sign-off, so read and edit each one before sending.

Configure it under `outreach` in `config/settings.yaml`. Set `enabled: false` to turn it off,
or `verdicts: [strong, possible]` to draft for possible matches too. To change the wording,
edit the prompt in `src/jobscan/outreach.py` and bump `PROMPT_VERSION` so cached drafts are
regenerated.

## Recency

When more postings pass the filters than `max_scored_per_run` (60), roles posted in the last
`recent_days` (14, in `config/filters.yaml`) are scored first, then the rest by tier and
newest first. In the digest, matches are ordered by score, newer first among equal scores.
Recency doesn't change the score itself, which stays a measure of fit, so `jobscan eval` keeps
measuring the same thing.

## Tuning the filters

All rules live in `config/filters.yaml`: title include/exclude regexes, seniority words,
allowed locations (`remote_countries`, `remote_regions`, `metros`), excluded regions,
description patterns that mean ineligible (citizenship or clearance), `max_age_days` and
`max_scored_per_run`. Every rejected posting records the rule that rejected it:

```bash
sqlite3 data/jobs.db "SELECT rule, COUNT(*) FROM filter_log GROUP BY rule"
```

For example, to also allow remote-US roles, set `remote_countries: [CA, US]`.

## Changing the rubric or resume

Edit `config/rubric.md` and **bump the `rubric_version:` line at the top**. Run
`uv run jobscan eval` before and after to compare.

Scores and recruiter messages are tied to the resume and rubric they were made with. Each is
cached per posting version, model, `rubric_version` and a hash of `config/resume.md`. If you
edit the resume or bump the rubric version, the next run queues every open posting that was
already scored for re-scoring (except ones already shown as strong), worked through at up to
60 a run, most recent first.

**Claude escalation (optional, off by default):** set `anthropic.escalate: true` to re-score
local results between 70 and 84 with `claude-sonnet-5-5`. Claude spend is capped per run by
`max_cost_usd_per_run` (default $0.50). When the cap is hit, scoring stops, the digest says
so, and the remaining postings are scored next run.

## Scheduling a daily run

Dedupe is based on what has been seen, not on dates, so a skipped day (computer asleep) is
caught up by the next run.

**Linux / WSL cron** (7 a.m.). Use the full path to `uv` (`which uv`), because cron runs with
a minimal PATH:

```text
0 7 * * * cd ~/job-match-scanner && /full/path/to/uv run jobscan run >> logs/scan.log 2>&1
```

If you set `UV_PROJECT_ENVIRONMENT`, put it in the crontab line too. WSL cron only runs while
WSL is up; start it with `sudo service cron start`, or use Windows Task Scheduler with
`wsl.exe -e bash -lc "cd ~/job-match-scanner && uv run jobscan run"`.

**Docker:** `docker compose run --rm jobscan run` from cron or Task Scheduler.
