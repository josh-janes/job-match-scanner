# MCP server

`jobscan mcp` exposes jobscan as a [Model Context Protocol](https://modelcontextprotocol.io)
server, so Claude Code, Claude Desktop or any MCP-capable agent can scan for jobs, explore
postings, draft outreach and shortlist candidates by asking in plain language:

> "Shortlist the resumes in resumes/backend-q4 for jobs/senior-backend.md and tell me who
> to call first."
>
> "Any new strong matches today? Draft a message for the best one."

It is built on the official Python SDK (`mcp` 2.x, `MCPServer`).

## Connect it

### Claude Code (stdio, recommended)

From the repo root:

```bash
claude mcp add jobscan -- uv run --directory "$PWD" jobscan mcp
```

With a GPU and jobscan managing vLLM, add the extras, and point uv at your environment if it
lives outside the repo:

```bash
claude mcp add jobscan -e UV_PROJECT_ENVIRONMENT=$HOME/.venvs/job-match-scanner \
  -- uv run --directory "$PWD" --extra local --extra claude jobscan mcp
```

The repo also ships a project-scoped [`.mcp.json`](../.mcp.json); Claude Code offers to enable
it when you open the repo. Check with `/mcp` inside Claude Code.

### Docker

stdio through Compose (`-T` keeps a TTY from corrupting the protocol):

```bash
claude mcp add jobscan -- docker compose -f "$PWD/docker-compose.yml" run --rm -T jobscan mcp
```

Or run the HTTP server and connect over Streamable HTTP:

```bash
echo "JOBSCAN_MCP_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
docker compose --profile mcp up -d mcp
claude mcp add --transport http jobscan http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $(grep JOBSCAN_MCP_TOKEN .env | cut -d= -f2)"
```

### Other clients

Any client that launches stdio servers can use the same command. For Claude Desktop,
add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "jobscan": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/job_scrape", "jobscan", "mcp"]
    }
  }
}
```

## Tools

| Tool | What it does | Hints |
| --- | --- | --- |
| `shortlist_candidates` | Rank a folder of resumes against one job (file, pasted text, or posting id); writes MD/HTML/CSV reports | writes reports, idempotent |
| `scan_jobs` | Full job-seeker run: fetch feeds, filter, score, write today's digest (`force`, `dry_run`) | open world |
| `list_matches` | Matches shown in the digest on a day, with recruiter drafts | read-only |
| `search_postings` | Search stored postings by words, company; title matches first | read-only |
| `get_posting` | One posting with full description, latest score and draft | read-only |
| `score_posting` | Score one posting against the resume now | writes cache |
| `draft_recruiter_message` | ~100-word outreach draft grounded in the resume | writes cache |
| `list_companies` | Companies whose boards are scanned, by tier | read-only |
| `server_status` | Configured model, whether it's loaded, database stats, allowed folders | read-only |
| `release_model` | Stop the model server this session started (free the GPU) | |

Resource: `jobscan://digest/{day}`, the digest Markdown for a day (YYYY-MM-DD).

## Design

The server follows current MCP guidance:

- **Outcome-level tools.** `shortlist_candidates` does the whole workflow (load, screen,
  rank, report) in one call, rather than making the agent chain ten low-level calls. Tools
  are thin wrappers over the same functions the CLI uses, so behaviour can't drift.
- **Typed, structured results.** Every tool returns a Pydantic model, so clients get an
  output schema and `structuredContent` they can rely on, plus a text version.
- **Descriptive inputs.** Parameters carry descriptions and bounds (`top_n` 1-200,
  `limit` 1-100) that end up in the JSON schema the model sees.
- **Tool annotations.** `readOnlyHint`, `destructiveHint`, `idempotentHint` and
  `openWorldHint` tell clients what each tool does. They are hints for the client's UX,
  not a security boundary; the server enforces its own limits.
- **Expected failures are tool errors.** A missing posting, a path outside the allowed
  folders or a model outage comes back as `isError` with a message the agent can act on
  ("use search_postings"), not a stack trace.
- **Path allow-list.** Tools only read resumes and job descriptions inside
  `mcp.allowed_dirs` (default `resumes/`, `jobs/`, `examples/`) plus
  `JOBSCAN_MCP_ALLOWED_DIRS`. Paths are resolved, symlinks included, before the check, so
  `examples/../config` and symlinks out of a folder are refused.
- **Long work doesn't block.** Blocking work runs in worker threads. `shortlist_candidates`
  sends progress notifications (`3/40 resumes`) so clients can show progress and keep the
  call alive.
- **The model starts once.** The first tool that needs the model starts it (or connects to
  `local_model.base_url`). It stays up for the rest of the session, so later calls take
  seconds, and is stopped when the session ends or `release_model` is called.
- **stdio hygiene.** stdout carries only protocol messages. Logs go to stderr and
  `logs/jobscan.log`, and vLLM's output goes to `logs/vllm.log`.
- **HTTP is locked down.** The Streamable HTTP transport binds `127.0.0.1` by default and
  refuses to listen on any other address unless `JOBSCAN_MCP_TOKEN` is set. Every request
  must then carry `Authorization: Bearer <token>` (compared in constant time). Host and Origin
  headers are always checked against a loopback allow-list, even when the server binds
  `0.0.0.0` inside a container, so a web page can't reach it through DNS rebinding. Behind a
  reverse proxy, add its hostname to `JOBSCAN_MCP_ALLOWED_HOSTS`. Compose publishes the port on
  `127.0.0.1:8765` only. For anything beyond one machine, put it behind a proxy that does real
  authentication (MCP specifies OAuth 2.1 for remote servers).
- **Tool results contain untrusted text.** Posting descriptions come from third-party job
  boards, and shortlist summaries are derived from candidates' resumes. Either can contain
  text written to manipulate an AI agent. Treat tool output as data. Review what the agent
  proposes before it acts on it (for example, before sending a drafted message).

## Timeouts

Starting a local 27B model takes 1-3 minutes, longer on the very first download, and a full
`scan_jobs` takes a few minutes. If your client times out, raise its tool timeout. In Claude
Code that's `MCP_TOOL_TIMEOUT` (milliseconds), e.g. `MCP_TOOL_TIMEOUT=900000 claude`. You can
also start the model ahead of time (`jobscan serve-check --keep-server`, or the Compose
`vllm` service). jobscan reuses a server that is already running the configured model.

## Testing it

```bash
uv run pytest tests/test_mcp.py               # in-process client against a fake model
npx @modelcontextprotocol/inspector uv run jobscan mcp   # click through the tools
```
