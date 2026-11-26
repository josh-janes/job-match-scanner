# jobscan CLI + MCP server. The model runs elsewhere: the `vllm` service in
# docker-compose.yml (NVIDIA GPU), Ollama/LM Studio on the host, any OpenAI-compatible
# API, or Claude (JOBSCAN_SCORER=anthropic). See docs/docker.md.

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.15 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra claude --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --extra claude --no-editable

FROM python:3.12-slim-bookworm
RUN useradd --create-home --uid 1000 jobscan
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
# Templates only; mount your own config over /app/config (personal files are never baked in).
COPY --chown=jobscan:jobscan config/*.example.* config/candidate_rubric.md ./config/
COPY --chown=jobscan:jobscan examples ./examples
RUN mkdir -p data digests shortlists logs resumes jobs && chown -R jobscan:jobscan /app
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1
USER jobscan
ENTRYPOINT ["jobscan"]
CMD ["--help"]
