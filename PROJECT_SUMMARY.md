# AI Gateway — Project Summary

## What It Is

A self-hosted, OpenAI-compatible AI proxy that routes requests to multiple LLM backends (Claude, Gemini, GitHub Vision) without requiring API keys for Claude or Gemini — it reuses your local OAuth sessions (`~/.claude`, `~/.gemini`).

It exposes a single `POST /v1/chat/completions` endpoint that any OpenAI-compatible client can target by setting `OPENAI_BASE_URL=http://localhost:9000`.

---

## Architecture

```
Client (any OpenAI SDK)
    │
    ▼
POST /v1/chat/completions
    │
    ├─ Auth          → validate Bearer key (SHA-256 hash lookup, 60s cache)
    ├─ Guardrails    → scan for secrets/PII/injection (regex + LLM classifier)
    ├─ Routing       → claude-cli │ gemini-cli │ github-vision
    ├─ Response      → OpenAI-format JSON + cost estimate
    └─ Async logging → PostgreSQL (non-blocking, fire-and-forget)
```

---

## Backends

| Model flag | Backend | Auth |
|---|---|---|
| `claude` | `claude` CLI subprocess | `~/.claude` OAuth |
| `gemini` | `gemini` CLI subprocess | `~/.gemini` OAuth |
| `vision` | GitHub Models API (gpt-4o-mini) | `GITHUB_TOKEN` env |
| `auto` | Claude first, Gemini fallback; vision if images present | — |

---

## Key Features

### Guardrails Engine
- 17 built-in rules: 12 secret patterns (AWS keys, GitHub tokens, JWTs, DB strings, etc.), 5 PII patterns (email, phone, SSN, credit card, IPv4), 1 LLM-based injection detector (via Gemini)
- Two modes: `SHADOW_MODE=true` (log violations, don't redact) — current default; `false` to actually redact/block
- Rules are configurable at runtime via dashboard — enable/disable/add/delete without restart
- Injection detection calls Gemini CLI to classify prompts as `SAFE` or `UNSAFE`, with 3-second timeout (fail-open)

### API Key Management
- Keys: `gw_{role}_{32 hex chars}` — only the SHA-256 hash is ever stored
- Roles: `admin` or `user`; per-key provider allowlists and char limits
- Raw key shown once on creation or regeneration (never retrievable after)
- Bootstrap admin key auto-generated on first DB init, logged to stdout once

### Analytics
- PostgreSQL stores every request: provider, tokens, cost estimate, latency, guardrail hits
- REST API for time-series, per-provider, per-key breakdowns, violation logs

### Dashboard
- Vanilla JS single-page app at `http://localhost:9000/dashboard`
- Tabs: Overview, Live Logs, Guardrails, API Keys
- Auto-refreshes every 30 seconds
- Charts: usage time-series (Chart.js), provider doughnut

---

## Project Structure

```
gateway.py              Entry point — FastAPI app, lifespan, router mounts
src/
  config.py             All env vars + cost rates
  auth.py               Key generation, SHA-256 validation, in-memory cache
  db/pool.py            asyncpg pool, full schema migration, seed scripts
  backends/
    claude.py           Subprocess call to claude CLI
    gemini.py           Subprocess call to gemini CLI
    vision.py           OpenAI SDK → GitHub Models API
  guardrails/
    engine.py           Rule cache, injection detection, regex scan, redaction
    seed.py             17 built-in rules (inserted at first startup)
  api/
    chat.py             /v1/chat/completions — main proxy logic
    analytics.py        /dashboard/api/usage/* and /logs/*
    guardrails.py       /dashboard/api/guardrails/* CRUD + violations
    keys.py             /dashboard/api/keys/* CRUD + regenerate
  dashboard/
    index.html          Single-page shell
    app.js              All dashboard UI logic (~1500 lines)
    style.css           Light theme

Containerfile           node:22-slim + Python + Claude/Gemini CLIs via npm
pod.yaml                Podman pod spec (gateway + PostgreSQL sidecar)
run.sh                  Build image, deploy pod, set up pgdata dir
requirements.txt        fastapi, uvicorn, openai, asyncpg, pydantic
```

---

## Database (PostgreSQL 16)

Six tables, schema applied at startup:

| Table | Purpose |
|---|---|
| `proxy_keys` | API key metadata (hash, role, limits, expiry) |
| `request_logs` | Append-only audit trail — every request |
| `usage_daily` | Pre-rolled daily aggregates per key/provider |
| `guardrail_rules` | Rule definitions (enabled, pattern, action, severity) |
| `guardrail_violations` | Every matched secret/PII/injection per request |
| `alert_rules` | Threshold rules (defined, not yet enforced) |

---

## Configuration (Key Env Vars)

| Variable | Default | Effect |
|---|---|---|
| `GATEWAY_PORT` | `9000` | Listening port |
| `DATABASE_URL` | `""` | Empty = logging disabled, gateway still works |
| `REQUIRE_AUTH` | `false` | `true` = reject requests without valid key |
| `SHADOW_MODE` | `true` | `false` = actually redact/block on violations |
| `INJECTION_DETECTION_ENABLED` | `true` | LLM-based prompt injection classifier |
| `INJECTION_DETECTION_TIMEOUT_MS` | `3000` | Fail-open after this many ms |
| `CLAUDE_MODEL` | `claude-sonnet-4-6` | Model passed to claude CLI |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Model passed to gemini CLI |
| `GITHUB_TOKEN` | — | Required for vision backend |
| `ADMIN_BOOTSTRAP_KEY` | — | Override the auto-generated first admin key |

---

## Deployment

```bash
./run.sh    # builds Podman image, starts pod (gateway + Postgres), opens port 9000
```

PostgreSQL runs as a sidecar in the same pod, reachable at `host.containers.internal:5432`.
The gateway mounts `~/.claude` and `~/.gemini` from the host for CLI OAuth.

---

## Current Status (Phase 3 complete)

| Phase | Status | What it adds |
|---|---|---|
| 1 — Analytics | Done | Request logging, cost tracking, dashboard charts |
| 2 — Guardrails | Done | 17 built-in rules, injection detection, shadow mode |
| 3 — Key Management | Done | CRUD keys, roles, bootstrap admin, dashboard UI |
| 4 — Enforcement | Planned | Enforce char limits (429), alert triggers |
| 5 — Polish | Planned | SSE live feed, DB partitioning, guardrail allowlist |

---

## Cost Model

Token cost is estimated (`chars / 4`) for CLI backends; exact for Vision.

| Backend | Input / 1K tokens | Output / 1K tokens |
|---|---|---|
| Claude (Sonnet 4.6) | $0.003 | $0.015 |
| Gemini (2.5 Flash) | $0.00015 | $0.0006 |
| Vision (GPT-4o-mini) | $0.00015 | $0.0006 |

In practice, Claude and Gemini cost nothing (CLI OAuth, no paid API calls). Only the Vision backend incurs real cost via GitHub Models.

---

## Security Posture

- API keys stored as SHA-256 hash only — plaintext never persisted
- All SQL uses parameterized queries (asyncpg) — no injection risk
- `X-Gateway-Internal` header skips guardrails for classifier sub-requests — must be blocked at ingress
- `matched_text` in violations table contains real secrets — access should be admin-only
- Gateway fails open on DB/injection-detector outages — requests still served

---

## Agent Team — Secure Product Development

The gateway is designed to be the single choke point for any LLM call made in a system. This makes it a natural foundation for running a team of specialized AI agents where every inter-agent message, every code output, and every external query is subject to the same guardrails as a human user's request.

### The Problem with Unguarded Agent Teams

When multiple AI agents collaborate on building a product, the risk surface multiplies:
- One agent can receive a poisoned response from an external source and relay it to the others (indirect injection)
- Agents handling infrastructure tasks routinely see credentials, connection strings, and private keys
- No single human reviews every message exchanged between agents
- Without logging, it is impossible to audit what was generated and acted on

Running agents through the gateway solves all of this: every message is scanned, every violation is logged, and any blocked agent is visible in the dashboard.

### The Team

Each agent is a separate LLM session with a distinct system prompt and a dedicated gateway API key tied to a specific role and provider allowlist. They communicate through a shared task context — a structured document passed between agents — rather than direct agent-to-agent calls.

```
┌─────────────────────────────────────────────────────┐
│                  PROJECT MANAGER                     │
│  Owns the task context. Defines scope, assigns work, │
│  synthesizes outputs, makes final decisions.          │
└────────────┬──────────────────────────┬─────────────┘
             │ assigns sub-tasks        │ receives reports
    ┌────────▼────────┐       ┌─────────▼────────────┐
    │ SOFTWARE        │       │ SECURITY EXPERT       │
    │ ENGINEER        │       │ Reviews every design  │
    │ Designs arch,   │       │ and implementation    │
    │ writes code,    │       │ decision for vulns,   │
    │ API contracts   │       │ threat model, creds   │
    └────────┬────────┘       └─────────┬────────────┘
             │                          │
    ┌────────▼────────┐       ┌─────────▼────────────┐
    │ DEVOPS          │       │ QA ENGINEER           │
    │ ENGINEER        │       │ Validates outputs,    │
    │ Infra, deploy,  │       │ defines test cases,   │
    │ secrets mgmt,   │       │ regression criteria,  │
    │ observability   │       │ acceptance conditions  │
    └─────────────────┘       └──────────────────────┘
```

Every agent call passes through:
```
Agent prompt → Gateway → Guardrails scan → LLM backend → Response logged
```

### What Each Agent Contributes

**Project Manager**
Holds the master task context document. Breaks work into subtasks, assigns them to the right agent, resolves conflicts between agents' outputs, and produces the final deliverable. Does not write code or infrastructure — only coordinates and decides.

**Security Expert**
Reviews every architecture decision, code snippet, and infrastructure plan produced by the other agents before it is accepted into the task context. Identifies threat models, flags hardcoded credentials, checks for injection surfaces, proposes least-privilege designs, and raises blockers the PM must resolve before work continues.

**Software Engineer**
Designs the system architecture, writes implementation code, defines API contracts, and documents interfaces. Outputs are always submitted to the Security Expert for review before the PM accepts them. Works within the provider allowlist assigned to its gateway key.

**DevOps Engineer**
Handles infrastructure design, deployment plans, secrets management strategy, container configuration, and observability setup. Pays specific attention to how credentials are injected at runtime (never hardcoded), how services are isolated, and what logging and alerting is in place. All infra plans are reviewed by the Security Expert.

**QA Engineer**
For every feature or component produced, defines the acceptance criteria, test cases (unit, integration, security), and regression conditions. Validates that the final output meets the defined criteria before the PM marks the task complete. Also reviews Security Expert findings to ensure they are covered by test cases.

### How the Guardrails Protect the Team

The guardrails are not just a safety layer for humans — they are a structural safeguard for agent output:

| Risk | Guardrail defence |
|---|---|
| Agent generates a real AWS key in an example | AWS key pattern → redacted before it reaches the log or the next agent |
| External source injects a malicious instruction into a fetched document | Injection detector classifies the prompt as UNSAFE, request blocked |
| DevOps agent outputs a real DB connection string | DB connection string pattern → redacted |
| Any agent leaks PII from a test dataset | Email, phone, SSN patterns → redacted |
| Agent is fed a prompt designed to override its system prompt | LLM injection classifier + shadow mode audit trail |

In shadow mode (current default) violations are logged but not blocked — useful for calibrating which rules fire on legitimate agent traffic before going live. Once tuned, setting `SHADOW_MODE=false` turns on hard enforcement: the gateway blocks the call and the agent receives a `400 Content policy` error, which the orchestrator must handle as a task failure.

### Per-Agent Key Isolation

Each agent role gets its own gateway API key with a scoped provider allowlist:

| Agent | Suggested providers | Reason |
|---|---|---|
| Project Manager | `claude` | High reasoning quality, coordinates work |
| Security Expert | `claude` | Deep reasoning for threat modelling |
| Software Engineer | `claude`, `gemini` | Can use either; Gemini for faster iteration |
| DevOps Engineer | `gemini` | Fast, sufficient for infra templating |
| QA Engineer | `gemini` | Fast, cost-efficient for test generation |

Isolating keys means a compromised or misbehaving agent can only access its allowed backends. The violation log in the dashboard shows exactly which agent key triggered each guardrail, making it easy to identify which agent in the team was targeted by an injection or leaked sensitive data.

### Audit Trail

Because every agent call is logged in `request_logs` and every guardrail hit in `guardrail_violations`, the full history of a team run is available in the dashboard:
- Which agent made how many calls
- What was redacted from each agent's output
- Which agent triggered a block
- Total cost and token usage per agent across the full task

This is the core value of routing agent teams through a gateway: not just cheaper or faster LLM access, but a complete, tamper-evident record of everything the team produced and what the safety layer caught.
