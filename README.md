# AI Gateway

A self-hosted, OpenAI-compatible AI proxy that routes requests to Claude CLI, Gemini CLI, and GitHub Models — with no API keys required for Claude or Gemini (OAuth-based).

Includes a full analytics and management dashboard, guardrails engine, API key management, an agent execution system, embeddings/RAG pipeline, and live request streaming.

---

## Features

- **OpenAI-compatible API** at `/v1/chat/completions` — drop-in replacement for any OpenAI client
- **Anthropic Messages API** at `/v1/messages` — drop-in for Anthropic SDK clients
- **Multiple backends**: Claude (via `claude` CLI), Gemini (via `gemini` CLI), GitHub Models (GPT-4o, GPT-4.1, Grok, DeepSeek, etc.)
- **Vision support** via GitHub Models
- **Guardrails engine**: 17 built-in rules for secrets, PII, and prompt injection detection; runtime-configurable
- **API key management** with per-key daily/monthly character limits and role-based provider allowlists
- **Analytics dashboard** with cost tracking, usage charts, and live log streaming
- **Alert rules** for threshold-based usage monitoring
- **Agent execution system**: YAML-defined agents running server-side async tool loops (HTTP, git, code sandbox, sub-agent)
- **Embeddings / RAG**: ONNX-based local embeddings + ChromaDB; retrieved chunks injected into chat transparently
- **Claude account management**: multi-account OAuth support
- **PostgreSQL logging** (optional — gateway works without a DB)

---

## Prerequisites

| Requirement | Notes |
|---|---|
| Python 3.11+ | Or use the container (includes Python) |
| `claude` CLI | Install: `npm install -g @anthropic-ai/claude-code` then `claude login` |
| `gemini` CLI | Install: `npm install -g @google/gemini-cli` then `gemini login` |
| PostgreSQL 16 | Optional — for logging, dashboard, keys, and alerts |
| Podman | Only needed for container deployment |
| GitHub token | Only needed for GitHub-hosted models (GPT, Grok, DeepSeek, etc.) |

---

## Quick Start — Local (no container)

### 1. Clone and install dependencies

```bash
git clone <repo-url> ai-gateway
cd ai-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
# Edit .env and fill in your values (see Configuration section below)
```

### 3. Authenticate CLI backends

```bash
claude login     # OAuth — credentials stored in ~/.claude
gemini login     # OAuth — credentials stored in ~/.gemini
```

### 4. Start the gateway

```bash
python gateway.py
```

Gateway is now running at `http://localhost:9000`.

- **Health check**: `http://localhost:9000/health`
- **Dashboard**: `http://localhost:9000/dashboard`
- **API**: `http://localhost:9000/v1/chat/completions`

---

## Quick Start — Container (Podman)

```bash
./run.sh
```

This builds the image, creates a PostgreSQL sidecar, mounts your `~/.claude` and `~/.gemini` OAuth directories, and starts the pod.

> The script auto-extracts a `GITHUB_TOKEN` from macOS Keychain if available.
> Set it manually via `export GITHUB_TOKEN=...` if not on macOS or if Keychain lookup fails.

---

## Configuration

Copy `.env.example` to `.env` and configure:

```bash
cp .env.example .env
```

Key variables:

| Variable | Default | Description |
|---|---|---|
| `GATEWAY_PORT` | `9000` | Port to listen on |
| `DATABASE_URL` | _(empty)_ | PostgreSQL DSN — leave empty to disable logging |
| `GITHUB_TOKEN` | _(empty)_ | GitHub personal access token for GitHub Models |
| `REQUIRE_AUTH` | `false` | Enforce gateway API key auth on all requests |
| `ADMIN_BOOTSTRAP_KEY` | _(auto)_ | Fixed bootstrap admin key (auto-generated if not set) |
| `SHADOW_MODE` | `true` | Log guardrail violations without blocking/redacting |
| `CLAUDE_MODEL` | `claude-sonnet-4-6` | Default Claude model |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Default Gemini model |
| `CONTEXT7_API_KEY` | _(empty)_ | Context7 MCP key (only needed if using opencode + Context7) |

See `.env.example` for the full list.

---

## Database Setup (optional)

The gateway works without a database but you lose logging, the dashboard, API key management, guardrails, and alerts.

To enable, run PostgreSQL and set `DATABASE_URL`:

```bash
# Example: local postgres
DATABASE_URL=postgresql://gateway:gateway@localhost:5432/gateway
```

Schema is applied automatically on startup — no manual migrations needed.

---

## API Usage

The gateway is a drop-in OpenAI replacement. Point any OpenAI client at it:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:9000/v1",
    api_key="none",          # no key required by default
)

response = client.chat.completions.create(
    model="claude",          # or "gemini", "auto", "gpt-4o", "gpt-4.1", "vision", etc.
    messages=[{"role": "user", "content": "Hello!"}],
)
print(response.choices[0].message.content)
```

#### Anthropic SDK usage

The gateway also exposes `/v1/messages` so Anthropic SDK clients work without change:

```python
import anthropic

client = anthropic.Anthropic(
    base_url="http://localhost:9000",
    api_key="none",
)
message = client.messages.create(
    model="claude-sonnet-4-6",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}],
)
```

### Available Models

| Model name | Backend |
|---|---|
| `claude` | Claude CLI (OAuth) |
| `gemini` | Gemini CLI (OAuth) |
| `auto` | Claude → Gemini fallback |
| `vision` | GitHub Models (GPT-4o-mini, accepts images) |
| `gpt-4o`, `gpt-4o-mini` | GitHub Models |
| `gpt-4.1`, `gpt-4.1-mini`, `gpt-4.1-nano` | GitHub Models |
| `o4-mini`, `o3-mini` | GitHub Models |
| `deepseek-r1` | GitHub Models |
| `grok-3`, `grok-3-mini` | GitHub Models |

Full list: `GET http://localhost:9000/v1/models`

---

## Dashboard

Visit `http://localhost:9000/dashboard` for:

- **Overview** — requests, cost, latency, and provider usage charts
- **Live Logs** — real-time SSE-powered request feed
- **Guardrails** — manage rules, view violations, test patterns
- **API Keys** — create/rotate keys with per-key usage limits
- **Alerts** — configure threshold alerts with cooldown and notification rules
- **Agents** — registry of defined agents, run history with step traces, and shared workspaces

### First-time admin key

On first startup (with a database), a bootstrap admin key is printed to stdout:

```
Bootstrap admin key: gw_admin_<32 hex chars>
```

Save this — it is shown once. Use it in the dashboard or as `Authorization: Bearer <key>` to manage keys via API.

---

## opencode Integration

If using [opencode](https://opencode.ai/) as your AI coding assistant, copy the example config and fill in your keys:

```bash
cp opencode.example.json opencode.json
# Set CONTEXT7_API_KEY in .env (or export it in your shell)
```

Load environment variables before starting opencode:

```bash
export $(grep -v '^#' .env | xargs)
opencode
```

---

## Agent System

Agents are YAML files stored in a git repo and synced into the DB on startup. Configure with `AGENT_REPO_URL`.

```yaml
# agents/my-agent.yaml
name: my-agent
description: Does something useful
system_prompt: |
  You are a helpful assistant. Use tools to complete tasks.
tools:
  - http
  - code
```

Run an agent:

```bash
curl -X POST http://localhost:9000/v1/agents/my-agent/run \
  -H "Content-Type: application/json" \
  -d '{"input": "Summarise the latest commits in https://github.com/org/repo"}'
```

Poll for results:

```bash
curl http://localhost:9000/v1/runs/<run_id>
```

Agents run a server-side loop: call the LLM → parse tool calls → execute → repeat until `DONE: <result>` or no tool calls remain.

---

## Embeddings / RAG

Enable with `EMBED_ENABLED=true`. The gateway uses a local ONNX `all-MiniLM-L6-v2` model and ChromaDB — no external embedding API needed.

```bash
EMBED_ENABLED=true
EMBED_DIRS=/path/to/your/docs   # auto-indexed on startup
EMBED_RAG_ENABLED=true          # inject retrieved chunks into chat system prompts
```

Use the OpenAI embeddings endpoint directly:

```python
client.embeddings.create(input="some text", model="text-embedding-ada-002")
```

---

## Project Structure

```
gateway.py              — FastAPI app entry point
agents/                 — YAML agent definitions (git sync source)
src/
  config.py             — All env vars and defaults
  auth.py               — Key hashing, validation, cache
  crypto.py             — Encryption utilities
  accounts.py           — Claude account management
  backends/             — claude.py, gemini.py, vision.py
  api/
    chat.py             — /v1/chat/completions
    anthropic_compat.py — /v1/messages (Anthropic SDK compat)
    embeddings.py       — /v1/embeddings + RAG
    agents.py           — /v1/agents/*, /v1/runs/*
    claude_accounts.py  — Claude OAuth account management
    webhooks.py         — GitHub webhook handler
    analytics.py        — /dashboard/api/usage/* and /logs/*
    guardrails.py       — /dashboard/api/guardrails/* CRUD
    keys.py             — /dashboard/api/keys/* CRUD
  db/pool.py            — asyncpg pool + schema migrations
  guardrails/           — engine.py, seed.py (17 built-in rules)
  embeddings/           — ONNX model, ChromaDB store, ingest pipeline
  agents/               — sync.py, executor.py, tools/ (http, git, code, sub_agent)
  dashboard/            — index.html, app.js, accounts.js, agents.js, style.css
Containerfile           — Container image (Node 22 + Python 3)
pod.yaml                — Podman pod spec (gateway + PostgreSQL sidecar)
run.sh                  — Build and deploy script
requirements.txt        — Python dependencies
.env.example            — Environment variable reference
opencode.example.json   — opencode config template
```

---

## License

MIT
