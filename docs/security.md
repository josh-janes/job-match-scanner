# Security

How jobscan protects the data it handles, what it trusts, and the results of the last audit
(2026-11-25). To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## What it handles

- **Your data:** resume, target companies, preferences, eval labels, job digests, recruiter
  drafts.
- **Candidates' data (recruiter mode):** resumes containing personal information, and
  assessments derived from them.
- **Secrets:** `ANTHROPIC_API_KEY`, `JOBSCAN_LLM_API_KEY`, `HF_TOKEN`, `SMTP_PASSWORD`,
  `JOBSCAN_MCP_TOKEN`.

## Trust boundaries

| Input | Trusted? | Handling |
| --- | --- | --- |
| `config/*`, `.env`, CLI arguments | Yes (you wrote them) | Validated with Pydantic; board tokens must be slugs, URLs must be http(s) |
| Job board feeds | **No** (third party) | Parsed as JSON; HTML stripped to text; shown as text only; wrapped as data in prompts |
| Resume files (recruiter mode) | **No** (candidates) | Size and page limits, DTDs refused, contact info redacted, wrapped as data in prompts |
| LLM output | **No** | JSON-schema constrained, Pydantic-validated, verdict recomputed from score, shown as text only |
| MCP tool calls | Semi (an agent acting for you) | Typed and bounded inputs, path allow-list, no config or shell access |
| MCP over HTTP | **No** (network) | Loopback bind by default, bearer token required otherwise, Host/Origin allow-list |

## Controls

**Personal data stays out of git and images.** Personal config (`settings.yaml`,
`companies.yaml`, `filters.yaml`, `rubric.md`, `resume.md`), eval labels and snapshots, `.env`,
the database, digests, shortlists, resumes and logs are gitignored. The repo ships
`*.example.*` templates instead. The Docker image contains only the templates, and
`.dockerignore` excludes everything else personal. `jobscan validate-config` warns if git
tracks any personal file. CI scans the full git history for secrets with gitleaks.

**Untrusted text never runs.** HTML reports and emails render Markdown with raw HTML
disabled, so markup in a job title, resume or model answer appears as text. Link targets are
checked by markdown-it, which refuses `javascript:`, `vbscript:`, `file:` and `data:` URLs. Page
titles are HTML-escaped. Every page carries a Content-Security-Policy (`default-src 'none'`)
so no script could run even if markup got through.

**Prompt injection is contained, not solved.** Postings and resumes are wrapped in
`<posting>` / `<resume>` tags, any copies of those tags inside the text are stripped, and the
system prompt tells the model the content is data. Recruiter mode asks the model to flag
manipulation attempts as a concern. A determined injection can still move a score, so a
person reviews every shortlist and digest (both say so), and no action is taken automatically
on a model's say-so. Outreach drafts are never sent by jobscan.

**Files.** Resumes over 10 MB, PDFs over 30 pages and `.docx` files whose XML is over 20 MB
are skipped (decompression bombs). `.docx` files containing a DTD are refused, which rules out
XML entity attacks. ElementTree never fetches external entities in any case. In folders,
symlinks that lead outside the folder are skipped.

**MCP server.** Tools read files only inside `mcp.allowed_dirs` (plus
`JOBSCAN_MCP_ALLOWED_DIRS`), after resolving symlinks. No tool can edit config, run shell
commands or write outside `data/`, `digests/`, `shortlists/` and `logs/`. Inputs have types and bounds.
Expected failures return readable errors without stack traces. Over HTTP:

- binds `127.0.0.1` by default;
- refuses any other bind address unless `JOBSCAN_MCP_TOKEN` is set;
- with a token, requires `Authorization: Bearer <token>` (constant-time compare);
- always validates Host and Origin against a loopback allow-list (DNS-rebinding protection),
  including inside Docker where it binds `0.0.0.0`.

**Network.** Feeds are fetched over HTTPS with certificate verification, timeouts, bounded
retries and per-platform concurrency limits. Board tokens are restricted to slug characters,
so config can't redirect a fetch to another host or path. SMTP uses implicit TLS (465) or
STARTTLS with certificate verification. The managed vLLM server binds `127.0.0.1`, and Compose
publishes ports on `127.0.0.1` only.

**Secrets.** Read from the environment or `.env` only, never from YAML. Log handlers mask
the values of all five secret variables. Resume text is never logged.

**Database.** SQLite with parameterized values everywhere. The few dynamic SQL fragments
are built from constant column names (and an allow-list in `finish_run`).

**Supply chain.** All dependencies are locked with hashes in `uv.lock`, and CI installs with
`--frozen`. CI actions are pinned to commit SHAs, with read-only permissions and no persisted
credentials. CI runs bandit, pip-audit on runtime dependencies, and gitleaks. The Docker image
runs as a non-root user and contains no compiler, model server or credentials.

## Audit results (2026-11-25)

Scope: all source, config, tests, Docker, CI and docs. Tools: manual review, bandit 1.9.4,
pip-audit 2.9.0, gitleaks 8.24.3.

| # | Finding | Severity | Status |
| --- | --- | --- | --- |
| 1 | HTML reports and emails rendered raw HTML from feeds, resumes and LLM output (stored XSS in local files and email) | High | Fixed: HTML disabled, title escaped, CSP added; tests |
| 2 | MCP HTTP had no DNS-rebinding protection when bound to `0.0.0.0` (Docker), so any web page could call tools through the published port | High | Fixed: Host/Origin allow-list always on, bearer token, refuses non-loopback without token; tests |
| 3 | Personal data in tracked files: config, eval labels and snapshots, original spec, prompts, test strings, a hard-coded do-not-add list | Medium | Fixed: gitignored with templates, prompts and tests made generic, `do_not_add` moved to settings |
| 4 | Docker image would bake in whatever `config/*.yaml` existed locally | Medium | Fixed: image copies only templates; personal files in `.dockerignore` |
| 5 | Untrusted posting and resume text could pose as instructions or close the prompt section | Medium | Mitigated: tagged as data, tags stripped, model instructed; residual risk documented |
| 6 | Resume parsing had no size limits (zip/PDF bombs) and parsed DTDs in `.docx` | Medium | Fixed: size, page and XML limits; DTDs refused; tests |
| 7 | Board tokens were interpolated into URLs unvalidated; `careers_url` scheme unchecked | Low | Fixed: slug regex, http(s) only; tests |
| 8 | New secrets (`JOBSCAN_LLM_API_KEY`, `JOBSCAN_MCP_TOKEN`) weren't masked in logs | Low | Fixed |
| 9 | CI actions pinned by tag only; checkout persisted credentials | Low | Fixed: SHA pins, `persist-credentials: false`, security job added |
| 10 | `setuptools` 80.10.2 (PYSEC-2026-3447, GHSA-xmj3-9gf7-h52w) via the optional vLLM extra | Low | Accepted: vLLM 0.34 requires `setuptools<81`, so it can't be upgraded yet. Not in the Docker image or core install; used by vLLM at runtime, not to install untrusted packages. Revisit when vLLM lifts the cap |
| 11 | bandit B608 (SQL built from strings) in `store.py` | Info | False positive: constant column names, bound values; skipped in config with a comment |
| 12 | gitleaks hit in `tests/test_cli.py` | Info | False positive: fake key used to test log masking; marked inline |

Runtime dependencies (`uv export --no-dev --extra claude`): no known vulnerabilities.

## Residual risks and advice

- **Prompt injection** can still skew a score. Never automate decisions from scores.
- **Candidate data (recruiter mode)** is personal data under most privacy laws. Keep
  `resumes/` and `shortlists/` on an encrypted disk. Delete what you no longer need,
  including cached assessments: `sqlite3 data/jobs.db "DELETE FROM candidate_scores"`.
  Check the rules on automated hiring tools where you hire
  (see [recruiter-mode.md](recruiter-mode.md#fairness-and-responsible-use)).
- **Hosted models** (Claude or another API) receive the posting or resume text. Use the
  local model when that matters.
- **MCP agents** can spend model time and Claude budget, and `scan_jobs` can send the digest
  email to your configured address. Claude spend is capped per run.
- Base images are pinned by tag, not digest. Pin digests if you need reproducible images.
