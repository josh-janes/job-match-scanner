# Docker

The image contains the jobscan CLI and MCP server (Python 3.12, about 230 MB, runs as a
non-root user). The model runs separately:

- **NVIDIA GPU:** the `vllm` service in `docker-compose.yml` (official `vllm/vllm-openai`
  image).
- **No GPU:** Ollama or LM Studio on your machine, any OpenAI-compatible API, or Claude.

## With an NVIDIA GPU

Needs Docker with the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
(Docker Desktop on Windows with WSL2 includes GPU support).

```bash
cp .env.example .env                 # optional: HF_TOKEN, ANTHROPIC_API_KEY, JOBSCAN_MODEL
docker compose up -d vllm            # first start downloads ~19 GB; watch: docker compose logs -f vllm
docker compose run --rm jobscan shortlist \
  --resumes examples/recruit/resumes --job examples/recruit/job-senior-backend.md
```

Compose starts vLLM with the same flags jobscan uses natively (prefix caching, 8 concurrent
sequences, thinking off) and keeps it running, so every command after the first is fast. The
model weights are cached in `~/.cache/huggingface` on the host (`HF_HOME` to change it).

## Without a GPU

Skip the `vllm` service and point jobscan at another model:

```bash
# Ollama on the host
ollama pull qwen3:14b
JOBSCAN_LLM_BASE_URL=http://host.docker.internal:11434/v1 JOBSCAN_MODEL=qwen3:14b \
  docker compose run --rm jobscan shortlist --resumes examples/recruit/resumes \
  --job examples/recruit/job-senior-backend.md

# Claude
JOBSCAN_SCORER=anthropic ANTHROPIC_API_KEY=sk-ant-... \
  docker compose run --rm jobscan shortlist --resumes examples/recruit/resumes \
  --job examples/recruit/job-senior-backend.md
```

Put those variables in `.env` to avoid repeating them. See [models.md](models.md) for hosted
APIs.

## Your files

Compose mounts these folders from the repo:

| Host | Container | Purpose |
| --- | --- | --- |
| `config/` | `/app/config` | your config and `resume.md` (the image itself has only the templates) |
| `resumes/` | `/app/resumes` (read-only) | resumes to screen |
| `jobs/` | `/app/jobs` (read-only) | job descriptions |
| `shortlists/` | `/app/shortlists` | recruiter reports |
| `digests/` | `/app/digests` | daily job digests |
| `data/` | `/app/data` | SQLite database |
| `logs/` | `/app/logs` | logs |

Paths you pass to commands are inside the container, e.g. `--resumes resumes/backend-q4`.

## Job seeker mode

```bash
docker compose run --rm jobscan validate-config
docker compose run --rm jobscan run          # writes digests/YYYY-MM-DD.md/.html
```

Put your resume in `config/resume.md` first.

## MCP server

```bash
echo "JOBSCAN_MCP_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
docker compose --profile mcp up -d mcp       # Streamable HTTP on http://127.0.0.1:8765/mcp
claude mcp add --transport http jobscan http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $(grep JOBSCAN_MCP_TOKEN .env | cut -d= -f2)"
```

Or stdio, launched by the client: `docker compose run --rm -T jobscan mcp`. See [mcp.md](mcp.md).

## Without Compose

```bash
docker build -t jobscan .
docker run --rm -v "$PWD/resumes:/app/resumes:ro" -v "$PWD/shortlists:/app/shortlists" \
  -e JOBSCAN_LLM_BASE_URL=http://host.docker.internal:11434/v1 -e JOBSCAN_MODEL=qwen3:14b \
  --add-host host.docker.internal:host-gateway \
  jobscan shortlist --resumes resumes --job examples/recruit/job-senior-backend.md
```

## Notes

- On Linux the container user is uid 1000. If your user has a different uid, either
  `chown` the mounted folders or add `user: "${UID}:${GID}"` to the service.
- The image doesn't include vLLM or CUDA. vLLM always runs as its own service or server,
  which keeps the app image small and lets the model run on another machine.
- The build works with both the classic builder and BuildKit.
