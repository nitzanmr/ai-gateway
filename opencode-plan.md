# OpenCode ↔ AI Gateway — Connection Plan

## Goal

Route OpenCode (opencode.ai) through the AI Gateway so that every request from OpenCode is logged, guardrailed, and tracked — exactly like the Claude Code integration.

---

## How Claude Code Was Connected (Reference)

Claude Code speaks the **Anthropic Messages API** (`POST /v1/messages`).

The gateway added:
1. A full Anthropic-compatible endpoint at `POST /v1/messages` ([src/api/anthropic_compat.py](src/api/anthropic_compat.py))
2. Two routing modes:
   - **OAuth passthrough** — if the request carries a non-`gw_` Bearer token, the gateway scans it with guardrails and forwards it verbatim to `api.anthropic.com`
   - **CLI backend** — if no upstream token is found, the gateway calls the local `claude` CLI subprocess
3. Supporting endpoints: `POST /v1/messages/count_tokens`, `POST /api/event_logging/batch` (stub)
4. Configuration: `ANTHROPIC_BASE_URL=http://localhost:9000` on the Claude Code side

---

## How OpenCode Connects to Providers

OpenCode (v2, by Anomaly Co — opencode.ai) uses the **AI SDK** and supports 75+ providers. Key facts:

- **Anthropic provider** — uses the native Anthropic Messages API (`/v1/messages`)
- **OpenAI provider** — uses the OpenAI Chat Completions API (`/v1/chat/completions`)
- **Custom providers** — any OpenAI-compatible endpoint via `@ai-sdk/openai-compatible`
- **Configuration** — `opencode.json` in the project root or `~/.config/opencode/opencode.json`
- **Per-provider `baseURL` override** — any provider's endpoint can be pointed to a custom URL
- **API keys** — stored in `~/.local/share/opencode/auth.json` via `/connect` command, or set via `options.apiKey` in config

---

## Connection Strategy

OpenCode can connect to the gateway through **two independent paths**, depending on which provider/model the user wants:

### Path A — Anthropic Models (Reuse Existing `/v1/messages`)

OpenCode's Anthropic provider already speaks the Anthropic Messages API — the **same endpoint** the gateway already implements for Claude Code.

**No gateway changes needed.** Just configure OpenCode to point at the gateway.

#### OpenCode Configuration

```jsonc
// opencode.json (project root or ~/.config/opencode/opencode.json)
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "anthropic": {
      "options": {
        "baseURL": "http://localhost:9000/v1"
      }
    }
  }
}
```

#### Authentication Options

| Method | How | Notes |
|---|---|---|
| Claude Pro/Max OAuth | `/connect` → Anthropic → Claude Pro/Max | OAuth token flows in `Authorization: Bearer <token>`, gateway passthrough forwards to `api.anthropic.com` |
| Anthropic API key | `/connect` → Anthropic → API Key | Same passthrough path, key in `x-api-key` header |
| Gateway key only (CLI mode) | Set `options.apiKey` to `gw_admin_...` | No upstream token → gateway falls back to local `claude` CLI subprocess |

**What works out of the box:**
- ✅ Streaming (`stream: true`)
- ✅ Guardrails (secret/PII redaction, injection detection)
- ✅ Request logging & analytics
- ✅ Gateway key auth (`x-api-key: gw_...` or `options.apiKey`)
- ✅ Token counting (`POST /v1/messages/count_tokens`)

---

### Path B — OpenAI Models via Gateway (Reuse Existing `/v1/chat/completions`)

OpenCode's OpenAI provider speaks the OpenAI Chat Completions API — the gateway's **primary endpoint**.

**No gateway changes needed.** Point OpenCode's OpenAI provider at the gateway.

#### OpenCode Configuration

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "openai": {
      "options": {
        "baseURL": "http://localhost:9000/v1"
      }
    }
  }
}
```

This routes OpenAI-format requests through the gateway, which can then forward to any configured backend (claude, gemini, vision, auto).

---

### Path C — Custom Provider (Most Flexible)

Register the gateway as a custom OpenAI-compatible provider. This keeps the native Anthropic/OpenAI providers untouched.

#### OpenCode Configuration

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "ai-gateway": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "AI Gateway",
      "options": {
        "baseURL": "http://localhost:9000/v1",
        "apiKey": "{env:GATEWAY_API_KEY}"
      },
      "models": {
        "claude": {
          "name": "Claude (via Gateway)",
          "limit": {
            "context": 200000,
            "output": 65536
          }
        },
        "gemini": {
          "name": "Gemini (via Gateway)",
          "limit": {
            "context": 1000000,
            "output": 65536
          }
        },
        "auto": {
          "name": "Auto (Claude→Gemini fallback)",
          "limit": {
            "context": 200000,
            "output": 65536
          }
        },
        "vision": {
          "name": "Vision (GPT-4o-mini via GitHub)",
          "limit": {
            "context": 128000,
            "output": 16384
          }
        }
      }
    }
  }
}
```

Then set the environment variable:
```bash
export GATEWAY_API_KEY="gw_admin_..."
```

This hits `POST /v1/chat/completions` on the gateway with OpenAI-format payloads.

---

## Recommended Path

**Path A (Anthropic baseURL)** is the best starting point if you're using Claude models:

- Zero gateway code changes
- Full streaming support
- Guardrails + logging + analytics all work
- Identical to the Claude Code setup — the gateway can't even tell the difference between Claude Code and OpenCode

**Path C (Custom Provider)** is best if you want all gateway backends (Claude, Gemini, Vision, Auto) available as models inside OpenCode.

---

## Implementation Checklist

### Phase 1 — Zero-Code Connection (works today)

- [ ] Install OpenCode: `curl -fsSL https://opencode.ai/install | bash`
- [ ] Create `opencode.json` in your project root with Path A or Path C config above
- [ ] Set gateway API key: `export GATEWAY_API_KEY="gw_admin_..."` (or use `/connect` to store it)
- [ ] Verify: `opencode` → `/models` → select a gateway model → send a test message
- [ ] Check the gateway dashboard at `http://localhost:9000/dashboard` — the request should appear in logs

### Phase 2 — Optional Gateway Enhancements

These are **not required** but would improve the experience:

| Enhancement | Effort | Description |
|---|---|---|
| `GET /v1/models` for Anthropic format | Small | Return model list in Anthropic format (currently only OpenAI format). OpenCode may call this to discover available models. |
| Provider tagging in logs | Small | Tag requests from OpenCode distinctly (e.g. detect `user-agent` or a custom header) so the dashboard can filter by client. |
| Cost rate for `anthropic-passthrough` | Tiny | Add `"anthropic-passthrough"` to `COST_RATES` in [src/config.py](src/config.py) for accurate cost estimates on passthrough requests. |
| `/v1/messages` streaming fidelity | Medium | Currently the CLI-mode streaming in `anthropic_compat.py` buffers the full response then emits it as one SSE chunk. True incremental streaming would improve UX for long responses. |

### Phase 3 — Team Setup

- [ ] Create per-developer gateway keys with appropriate provider allowlists
- [ ] Share the `opencode.json` config in the repo (with `baseURL` pointing to the gateway's LAN IP)
- [ ] Enable `REQUIRE_AUTH=true` on the gateway
- [ ] Switch `SHADOW_MODE=false` once guardrail rules are tuned

---

## Quick-Start Commands

```bash
# 1. Make sure the gateway is running
./run.sh

# 2. Install OpenCode
curl -fsSL https://opencode.ai/install | bash

# 3. Create config (Anthropic passthrough — Path A)
cat > opencode.json << 'EOF'
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "anthropic": {
      "options": {
        "baseURL": "http://localhost:9000/v1"
      }
    }
  }
}
EOF

# 4. Connect your Anthropic credentials
opencode
# Then run: /connect → Anthropic → Claude Pro/Max (or API key)

# 5. Select a model and start coding
# /models → pick Claude Sonnet 4 → start chatting
```

---

## Comparison: Claude Code vs OpenCode Connection

| Aspect | Claude Code | OpenCode |
|---|---|---|
| Protocol | Anthropic Messages API | Anthropic Messages API (Path A) or OpenAI Chat API (Path B/C) |
| Gateway endpoint | `POST /v1/messages` | `POST /v1/messages` (A) or `POST /v1/chat/completions` (B/C) |
| Client config | `ANTHROPIC_BASE_URL=http://localhost:9000` | `opencode.json` → `provider.anthropic.options.baseURL` |
| Auth flow | OAuth token in `Authorization` header | Same (via `/connect` in OpenCode) |
| Gateway key | `x-gateway-key` header via Claude settings | `options.apiKey` in provider config or `x-api-key` header |
| Streaming | Native SSE relay | Native SSE relay (same endpoint) |
| Gateway code changes | Added `anthropic_compat.py` | **None required** (reuses existing endpoints) |
