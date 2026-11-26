# Quick start

Pick how to run the model, try recruiter mode on the bundled sample resumes, then connect
Claude Code. Allow about 10 minutes, plus the model download on first use.

## 1. Get it running

**A. Docker + NVIDIA GPU** (24 GB for the default model)

```bash
git clone https://github.com/josh-janes/job-match-scanner.git jobscan && cd jobscan
docker compose up -d vllm                  # first start downloads ~19 GB
docker compose logs -f vllm                # wait for "Application startup complete"
alias jobscan='docker compose run --rm jobscan'
```

**B. Docker, no GPU:** use Ollama on your machine (or Claude):

```bash
ollama pull qwen3:14b
cat >> .env <<'EOF'
JOBSCAN_LLM_BASE_URL=http://host.docker.internal:11434/v1
JOBSCAN_MODEL=qwen3:14b
EOF
alias jobscan='docker compose run --rm jobscan'
# Claude instead: put JOBSCAN_SCORER=anthropic and ANTHROPIC_API_KEY=... in .env
```

**C. Native (Linux/WSL2 + NVIDIA GPU):** jobscan starts and stops vLLM for you:

```bash
uv sync --extra local --extra claude
alias jobscan='uv run jobscan'
jobscan serve-check                        # downloads the model, scores one sample posting
```

Without a GPU, natively: `uv sync`, then set `JOBSCAN_LLM_BASE_URL` and `JOBSCAN_MODEL` as in B
(with `localhost` instead of `host.docker.internal`).

## 2. Recruiter mode: shortlist candidates

```bash
jobscan shortlist --resumes examples/recruit/resumes \
                  --job examples/recruit/job-senior-backend.md
```

You get a ranked list in the terminal and a report in `shortlists/` (`.md`, `.html`,
`.csv`). Each candidate shows requirements met with evidence, gaps, and questions for a screen
call. For your own hiring, put resumes (`.pdf`, `.docx`, `.md`, `.txt`) in `resumes/<role>/`
and the job description in `jobs/`. More: [docs/recruiter-mode.md](docs/recruiter-mode.md).

## 3. Job seeker mode: daily job matches

```bash
cp .env.example .env                       # optional settings
cp config/resume.example.md config/resume.md        # then replace with your resume
cp config/companies.example.yaml config/companies.yaml   # companies to watch
cp config/filters.example.yaml config/filters.yaml       # titles and locations you want
cp config/rubric.example.md config/rubric.md             # what a good match means to you
jobscan validate-config                    # checks config and pings every job board
jobscan run --dry-run                      # preview
jobscan run                                # writes digests/YYYY-MM-DD.md/.html
```

More: [docs/job-seeker.md](docs/job-seeker.md).

Your copies are gitignored, so your resume and targets never end up in git. Until you
create one, jobscan uses the matching `*.example.*` template.

## 4. Use it from Claude Code (MCP)

```bash
claude mcp add jobscan -- uv run --directory "$PWD" jobscan mcp
# Docker instead:
claude mcp add jobscan -- docker compose -f "$PWD/docker-compose.yml" run --rm -T jobscan mcp
```

Then ask Claude: *"Shortlist the resumes in examples/recruit/resumes for
examples/recruit/job-senior-backend.md"* or *"Any strong job matches today? Draft a message for
the best one."* More: [docs/mcp.md](docs/mcp.md).

## Choosing another model

Set `JOBSCAN_MODEL` (and `JOBSCAN_LLM_BASE_URL` for a server you run) in `.env`, or edit
`local_model` in `config/settings.yaml` (copy it from `config/settings.example.yaml`).
Options and trade-offs: [docs/models.md](docs/models.md).
