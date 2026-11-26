# Choosing a model

jobscan talks to models through the OpenAI-compatible chat API with JSON-schema structured
output, or through the Claude API. Any model works if its server supports
`response_format: {"type": "json_schema"}`: vLLM, SGLang, Ollama, LM Studio, llama.cpp's
server, OpenAI and most hosted providers.

There are three ways to pick, in order of precedence:

1. **Environment variables**, handy for Docker and one-off runs:

   | Variable | Sets |
   | --- | --- |
   | `JOBSCAN_SCORER` | `local` (OpenAI-compatible) or `anthropic` |
   | `JOBSCAN_MODEL` | `local_model.model` |
   | `JOBSCAN_LLM_BASE_URL` | `local_model.base_url` |
   | `JOBSCAN_LLM_API_KEY` | API key sent to that server (never stored in YAML) |
   | `JOBSCAN_ANTHROPIC_MODEL` | `anthropic.model` |

2. **`config/settings.yaml`**, under `local_model` and `anthropic`.
3. **Per command:** `--scorer anthropic` on `run`, `score`, `message`, `eval` and `shortlist`.

## Managed vLLM (default)

With `local_model.base_url: null`, jobscan starts `vllm serve` itself, waits for it to be
healthy, and stops it when the run ends. That needs Linux/WSL2 and an NVIDIA GPU. It retries
once with a smaller context if the first start fails, and falls back to Claude if
`ANTHROPIC_API_KEY` is set.

The default is `Lorbus/Qwen3.6-27B-int4-AutoRound` (27B at 4-bit, about 19 GB, fits a 24 GB
card): about 2.5 s per job posting at 8 concurrent requests, and well under that per resume
thanks to prefix caching. Other models to try:

| GPU memory | Model | Notes |
| --- | --- | --- |
| 24 GB | `Lorbus/Qwen3.6-27B-int4-AutoRound` (default) | tested; used for every number in these docs |
| 24 GB | `cyankiwi/Qwen3.6-27B-AWQ-INT4` | alternative 4-bit build |
| 16-24 GB | `openai/gpt-oss-20b` | faster; check quality with `jobscan eval` |
| 8-12 GB | a 7-9B instruct model at 4-bit | lower quality; run `jobscan eval` first |

## Use a server you already run (`base_url`)

Set `local_model.base_url` (or `JOBSCAN_LLM_BASE_URL`) and jobscan uses that server as is,
without starting or stopping anything. `model` must be the name the server knows the model by.

**Ollama** (macOS, Windows, Linux; CPU or any GPU):

```bash
ollama pull qwen3:14b
JOBSCAN_LLM_BASE_URL=http://localhost:11434/v1 JOBSCAN_MODEL=qwen3:14b \
  uv run jobscan shortlist --resumes examples/recruit/resumes --job examples/recruit/job-senior-backend.md
```

**LM Studio:** start the local server, then use `http://localhost:1234/v1` and the model id it
shows.

**vLLM elsewhere** (another machine, or the Compose `vllm` service): `http://host:8000/v1`.

**Hosted OpenAI-compatible APIs** (OpenAI, Together, Fireworks, Groq, and so on): set
`JOBSCAN_LLM_API_KEY`, and set `enable_thinking: null` in `settings.yaml` so jobscan doesn't
send the vLLM-only `chat_template_kwargs` field.

From inside Docker, a server on your machine is at `http://host.docker.internal:<port>/v1`.

## Claude

Set `JOBSCAN_SCORER=anthropic` and `ANTHROPIC_API_KEY`. The default is `claude-haiku-5-5`
(about $0.0005 per job posting), with `anthropic.model` or `JOBSCAN_ANTHROPIC_MODEL` to change
it. Each run's Claude spend is capped by `max_cost_usd_per_run`. The rubric and resume (or job
description, in recruiter mode) are sent as a cached system prompt, so repeat calls are cheaper.

Even with the local model as default, Claude can serve as:

- **fallback** when vLLM can't start (set `ANTHROPIC_API_KEY`);
- **escalation** for borderline scores (`anthropic.escalate: true` re-scores 70-84 with
  `claude-sonnet-5-5`).

## Thinking

`local_model.enable_thinking: false` turns off Qwen3-style reasoning through vLLM's chat
template: scoring is a rubric lookup, and thinking makes it about 5x slower for no measured
gain. `null` sends nothing, for servers that don't accept the field.

## Comparing models

Changing the model invalidates cached scores, because every cache key includes the model name.
To compare two models with numbers, label a set once and run `jobscan eval` with each
(see [evaluation.md](evaluation.md)).
