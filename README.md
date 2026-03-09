# AI Gateway

A self-hosted, OpenAI-compatible AI proxy that routes requests to Claude CLI, Gemini CLI, and GitHub Models — with no API keys required for Claude or Gemini (OAuth-based).

Includes a full analytics and management dashboard with guardrails, API key management, alerts, and live request streaming.

---

## Features

- **OpenAI-compatible API** at `/v1/chat/completions` — drop-in replacement for any OpenAI client
- **Multiple backends**: Claude (via `claude` CLI), Gemini (via `gemini` CLI), GitHub Models (GPT-4o, GPT-4.1, Grok, DeepSeek, etc.)
- **Vision support** via GitHub Models
- **Guardrails engine**: 17 built-in rules for secrets, PII, and prompt injection detection
- **API key management** with per-key daily/monthly character limits
- **Analytics dashboard** with cost tracking, usage charts, and live log streaming
- **Alert rules** for threshold-based usage monitoring
- **Anthropic OAuth passthrough** for direct API access with real Anthropic keys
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

## Project Structure

```
gateway.py              — FastAPI app entry point
src/
  config.py             — All env vars and defaults
  auth.py               — Key hashing, validation, cache
  backends/             — claude.py, gemini.py, vision.py
  api/                  — chat.py, analytics.py, guardrails.py, keys.py
  db/pool.py            — asyncpg pool + schema migrations
  guardrails/           — engine.py, seed.py (17 built-in rules)
  dashboard/            — index.html, app.js, style.css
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
