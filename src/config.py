from __future__ import annotations

import os

GATEWAY_PORT         = int(os.environ.get("GATEWAY_PORT", "9000"))

CLAUDE_BIN           = os.environ.get("CLAUDE_BIN", "claude")
GEMINI_BIN           = os.environ.get("GEMINI_BIN", "gemini")
CLAUDE_MODEL         = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-6")
GEMINI_MODEL         = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

# Additional Gemini CLI-routable model aliases exposed by /v1/models
GEMINI_MODELS: dict[str, str] = {
    "gemini": GEMINI_MODEL,
    "gemini-3-flash-preview": os.environ.get("GEMINI_3_FLASH_PREVIEW_MODEL", GEMINI_MODEL),
    "gemini-3-pro-preview": os.environ.get("GEMINI_3_PRO_PREVIEW_MODEL", GEMINI_MODEL),
}

GITHUB_TOKEN         = os.environ.get("GITHUB_TOKEN", "")
GITHUB_VISION_MODEL  = os.environ.get("GITHUB_VISION_MODEL", "gpt-4o-mini")
GITHUB_BASE          = "https://models.inference.ai.azure.com"

# All models available via GitHub Models API (same endpoint, same GITHUB_TOKEN)
# Keys = gateway model name, values = model ID sent to the API
GITHUB_MODELS: dict[str, str] = {
    "gpt-4o":        os.environ.get("GITHUB_MODEL_GPT_4O", "gpt-4o"),
    "gpt-4o-mini":   os.environ.get("GITHUB_MODEL_GPT_4O_MINI", "gpt-4o-mini"),
    "gpt-4.1":       os.environ.get("GITHUB_MODEL_GPT_4_1", "gpt-4.1"),
    "gpt-4.1-mini":  os.environ.get("GITHUB_MODEL_GPT_4_1_MINI", "gpt-4.1-mini"),
    "gpt-4.1-nano":  os.environ.get("GITHUB_MODEL_GPT_4_1_NANO", "gpt-4.1-nano"),
    "gpt-5-mini":    os.environ.get("GITHUB_MODEL_GPT_5_MINI", "gpt-5-mini"),
    # Aliases for requested names (GitHub Models currently exposes GPT-5 family without .x suffixes)
    "gpt-5.1":       os.environ.get("GITHUB_MODEL_GPT_5_1", "gpt-5"),
    "gpt-5.2":       os.environ.get("GITHUB_MODEL_GPT_5_2", "gpt-5"),
    "gpt-5.3-codex": os.environ.get("GITHUB_MODEL_GPT_5_3_CODEX", "gpt-5-codex"),
    "o4-mini":       os.environ.get("GITHUB_MODEL_O4_MINI", "o4-mini"),
    "o3-mini":       os.environ.get("GITHUB_MODEL_O3_MINI", "o3-mini"),
    "deepseek-r1":   os.environ.get("GITHUB_MODEL_DEEPSEEK_R1", "DeepSeek-R1"),
    "grok-3":        os.environ.get("GITHUB_MODEL_GROK_3", "xai-grok-3"),
    "grok-3-mini":   os.environ.get("GITHUB_MODEL_GROK_3_MINI", "xai-grok-3-mini"),
}

DATABASE_URL         = os.environ.get("DATABASE_URL", "")

REQUIRE_AUTH         = os.environ.get("REQUIRE_AUTH", "false").lower() == "true"

# Anthropic OAuth passthrough — forward requests directly to the real API
ANTHROPIC_UPSTREAM_URL = os.environ.get("ANTHROPIC_UPSTREAM_URL", "https://api.anthropic.com")

# Proxy key auth
KEY_CACHE_TTL_S      = int(os.environ.get("KEY_CACHE_TTL_S", "60"))
ADMIN_BOOTSTRAP_KEY  = os.environ.get("ADMIN_BOOTSTRAP_KEY", "")
# Claude account token encryption key (Fernet base64url-encoded 32-byte key)
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
GATEWAY_ENCRYPTION_KEY = os.environ.get("GATEWAY_ENCRYPTION_KEY", "")

# Claude OAuth 2.0 parameters — used for browser-based account connection
# These match the Claude Code CLI's registered OAuth application.
# Override if Anthropic changes endpoints or if using a custom OAuth app.
CLAUDE_OAUTH_CLIENT_ID  = os.environ.get("CLAUDE_OAUTH_CLIENT_ID", "9d1c250a-e61b-44d9-88ed-5944d1962f5e")
CLAUDE_OAUTH_AUTH_URL   = os.environ.get("CLAUDE_OAUTH_AUTH_URL",  "https://claude.ai/oauth/authorize")
CLAUDE_OAUTH_TOKEN_URL  = os.environ.get("CLAUDE_OAUTH_TOKEN_URL", "https://api.anthropic.com/oauth/token")
CLAUDE_OAUTH_SCOPES     = os.environ.get("CLAUDE_OAUTH_SCOPES",    "user:inference")

# Guardrails
SHADOW_MODE                    = os.environ.get("SHADOW_MODE", "false").lower() == "true"
INJECTION_DETECTION_ENABLED    = os.environ.get("INJECTION_DETECTION_ENABLED", "true").lower() == "true"
INJECTION_DETECTION_BACKEND    = os.environ.get("INJECTION_DETECTION_BACKEND", "gemini")
INJECTION_DETECTION_TIMEOUT_MS = int(os.environ.get("INJECTION_DETECTION_TIMEOUT_MS", "3000"))
GUARDRAIL_RULE_CACHE_TTL_S     = int(os.environ.get("GUARDRAIL_RULE_CACHE_TTL_S", "60"))

# Estimated cost per 1 000 tokens (input, output) — for display purposes only
COST_RATES: dict[str, dict[str, float]] = {
    "claude-cli":          {"input": 0.003,   "output": 0.015},
    "gemini-cli":          {"input": 0.00015, "output": 0.0006},
    "gemini-cli-fallback": {"input": 0.00015, "output": 0.0006},
    "github-vision":       {"input": 0.00015, "output": 0.0006},
    "github-gpt-4o":       {"input": 0.0025,  "output": 0.01},
    "github-gpt-4o-mini":  {"input": 0.00015, "output": 0.0006},
    "github-gpt-4.1":      {"input": 0.002,   "output": 0.008},
    "github-gpt-4.1-mini": {"input": 0.0004,  "output": 0.0016},
    "github-gpt-4.1-nano": {"input": 0.0001,  "output": 0.0004},
    "github-gpt-5-mini":   {"input": 0.00025, "output": 0.001},
    "github-gpt-5.1":      {"input": 0.00125, "output": 0.005},
    "github-gpt-5.2":      {"input": 0.0015,  "output": 0.006},
    "github-gpt-5.3-codex": {"input": 0.002,  "output": 0.008},
    "github-o4-mini":      {"input": 0.0011,  "output": 0.0044},
    "github-o3-mini":      {"input": 0.0011,  "output": 0.0044},
    "github-deepseek-r1":  {"input": 0.00055, "output": 0.00219},
    "github-grok-3":       {"input": 0.003,   "output": 0.015},
    "github-grok-3-mini":  {"input": 0.0003,  "output": 0.0005},
    "gemini-cli-3flash": {"input": 0.00015, "output": 0.0006},
    "gemini-cli-3pro":   {"input": 0.00125, "output": 0.005},
    "anthropic-passthrough": {"input": 0.003, "output": 0.015},
}

# Embeddings / RAG
EMBED_ENABLED        = os.environ.get("EMBED_ENABLED", "false").lower() == "true"
EMBED_MODEL_DIR      = os.environ.get("EMBED_MODEL_DIR", "/app/models/embeddings")
EMBED_DATA_DIR       = os.environ.get("EMBED_DATA_DIR", "/app/data/embeddings")
EMBED_DIRS           = [d.strip() for d in os.environ.get("EMBED_DIRS", "").split(",") if d.strip()]
EMBED_CHUNK_SIZE     = int(os.environ.get("EMBED_CHUNK_SIZE", "512"))
EMBED_CHUNK_OVERLAP  = int(os.environ.get("EMBED_CHUNK_OVERLAP", "64"))
EMBED_TOP_K          = int(os.environ.get("EMBED_TOP_K", "5"))
EMBED_RAG_ENABLED    = os.environ.get("EMBED_RAG_ENABLED", "true").lower() == "true"
EMBED_MIN_SIMILARITY = float(os.environ.get("EMBED_MIN_SIMILARITY", "0.3"))
EMBED_COLLECTION     = os.environ.get("EMBED_COLLECTION", "gateway_kb")

# Agent system
AGENT_REPO_URL        = os.environ.get("AGENT_REPO_URL", "")           # git URL or file:// path; empty = no auto-sync
AGENT_REPO_BRANCH     = os.environ.get("AGENT_REPO_BRANCH", "main")
AGENT_REPO_LOCAL_PATH = os.environ.get("AGENT_REPO_LOCAL_PATH", "/tmp/agent-repo")
AGENT_SYNC_INTERVAL_S = int(os.environ.get("AGENT_SYNC_INTERVAL_S", "300"))  # 0 = only on startup
AGENT_CODE_SANDBOX    = os.environ.get("AGENT_CODE_SANDBOX", "docker")  # docker | subprocess | none
GITHUB_WEBHOOK_SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET", "")    # HMAC secret for GitHub push webhooks
