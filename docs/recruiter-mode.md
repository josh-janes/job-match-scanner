# Recruiter mode

Give jobscan a folder of resumes and one job description. It scores every resume against
the job with the same LLM as job seeker mode and writes a ranked shortlist a recruiter can
read in a minute.

```bash
uv run jobscan shortlist --resumes examples/recruit/resumes \
    --job examples/recruit/job-senior-backend.md --open
```

```
  1.  95 strong   alex-rivera  Alex Rivera is an exceptional match with direct fintech experience...
  2.  88 strong   priya-natarajan  Priya is a strong technical match with 5+ years of Python, PostgreSQL...
  3.  68 possible samira-haddad  Strong domain fit with relevant Python/PostgreSQL payments experience...
report: shortlists/senior-backend-engineer-payments-platform-20261125-115633.md (also .html, .csv)
```

(Real output from Qwen3.6-27B on the bundled fictional resumes: five resumes in about
10 seconds on an RTX 4090 once the model is loaded.)

## Inputs

**Resumes:** a folder (searched recursively) or a single file. Supported: `.pdf`, `.docx`,
`.md`, `.txt`. Files with the same text are screened once. Unreadable files are listed in the
report instead of stopping the run. A scanned PDF has no text layer and needs OCR first.

**Job:** exactly one of:

- `--job path/to/job.md` (or `.txt`, `.pdf`, `.docx`)
- `--posting-id <id>`, any posting already stored by job seeker mode
- in MCP, `job_description` with the text pasted in

Put working files in `resumes/` and `jobs/`. Both are gitignored, and both are mounted into
the Docker container.

## Output

`shortlists/<job-title>-<timestamp>.md`, `.html` and `.csv`:

- A table of the top candidates (default 10, `--top N` or `recruit.top_n`). Candidates
  scored `reject` are never shortlisted.
- For each one: requirements met (with the evidence), requirements missing, strengths, and
  questions to ask in a screen call.
- Everyone else, with a one-line summary, so nobody silently disappears.
- The CSV has every candidate, ranked, for a spreadsheet or ATS import.

Scores use the same bands as job seeker mode: 80+ strong, 65-79 possible, 40-64 weak, below 40
reject. Ties are broken by fewer missing requirements, then by file name.

## How it works

```mermaid
flowchart LR
    A[resumes/ folder] --> B[extract text<br/>pdf, docx, md, txt]
    B --> C[redact emails,<br/>phones, links]
    J[job description] --> P
    R[candidate_rubric.md] --> P[system prompt:<br/>rubric + job]
    C --> U[user prompt:<br/>one resume]
    P --> L{LLM<br/>JSON schema}
    U --> L
    L --> V[validate, retry once]
    V --> K[(SQLite cache)]
    K --> S[rank + reports]
```

- **One resume per call.** Each resume is scored on its own against a fixed rubric. Ranking a
  batch in one prompt would let file order and the other resumes sway each score.
- **Shared prefix.** The rubric and job description form the system prompt and the resume
  is the user message. With `--enable-prefix-caching`, vLLM processes the job description once
  and reuses it for every resume, which is why screening is fast.
- **Structured output.** The model must return JSON matching a schema (score, matched and
  missing requirements, strengths, concerns, summary). Bad JSON is retried once, then
  reported as an error and retried on the next run.
- **Cache.** Results are cached per resume text, job text, model and rubric version, so
  re-running after adding three resumes to a folder of 200 only scores the three new ones.
  Changing the rubric (bump its `rubric_version`) or the model scores everything again.
- **Concurrency.** Up to `local_model.max_concurrency` (8) resumes are scored at once.

## The rubric

`config/candidate_rubric.md` tells the model to:

1. separate must-have from nice-to-have requirements in the job description,
2. look for **evidence** of each one (work that used the skill counts for more than a keyword
   in a skills list), and
3. score with fixed weights: must-haves 45, depth of relevant experience 25,
   nice-to-haves 15, scope and impact 15, minus 10-20 for each must-have with no evidence.

Edit it to fit your hiring bar, and bump `rubric_version` so cached results are redone.

## Fairness and responsible use

Automated resume screening is a high-risk use of AI. Research on LLM screeners finds
measurable bias by race and gender, and finds that removing names alone does not fix it. This
tool is built to support a recruiter's judgment, not replace it:

- **Fairness rules in the rubric.** The model is told to ignore protected characteristics,
  photos, school or employer prestige, writing polish, employment gaps and non-linear careers,
  and never to mention them as strengths or concerns. Location and work authorisation count
  only when the job states a requirement.
- **Contact details are redacted** (emails, phone numbers, links) before the model sees a
  resume. Names are kept: they can't be removed reliably, and the research above shows
  removing them is not enough on its own.
- **Evidence, not vibes.** Every point must cite something in the resume, so a recruiter can
  check the reasoning in seconds.
- **Nothing is rejected silently.** Every candidate appears in the report and the CSV.
  Errors and unreadable files are listed.
- **Every report says so:** it is a first pass to decide what to read first, not a hiring
  decision.

Laws on automated hiring tools vary and change. Examples: New York City Local Law 144
requires a bias audit before using such tools, and the EU AI Act classes recruitment AI as
high-risk. Check what applies to you before using this on real candidates.

### Checking quality and bias

There is no labelled resume set in the repo, because real resumes can't be published.
Before relying on it:

1. Take 20-50 resumes you've already screened by hand for one role. Run `jobscan shortlist`
   and compare the ranking with your own (how many of your interviews made the top N?).
2. Run a counterfactual check: copy a few resumes, change only the name (and pronouns), and
   confirm the scores don't move. Do the same for a career gap or a different school.
3. Try a second model (`JOBSCAN_MODEL=...`) and compare. Disagreements are where a person
   should look closest.

## Settings

```yaml
recruit:
  rubric_path: config/candidate_rubric.md
  output_dir: shortlists
  top_n: 10
  redact_contact_info: true
  max_resume_chars: 12000   # longer resumes are truncated
```

The model is the same one job seeker mode uses; see [models.md](models.md). From Claude Code,
use the `shortlist_candidates` MCP tool ([mcp.md](mcp.md)).
