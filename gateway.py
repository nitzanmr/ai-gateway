"""AI Gateway — OpenAI-compatible proxy over local CLI OAuth sessions.

Backends (no API keys needed for Claude/Gemini):
  model=claude   → `claude` CLI subprocess  (~/.claude OAuth)
  model=gemini   → `gemini` CLI subprocess  (~/.gemini OAuth)
  model=vision   → GitHub Models API        (GITHUB_TOKEN env var)
  model=auto     → claude first, fallback to gemini
                   if images present → vision automatically

Exposes:
  POST /v1/chat/completions   (OpenAI-compatible)
  GET  /v1/models
  GET  /health
  GET  /dashboard             (analytics UI)
  GET  /dashboard/api/*       (analytics API)
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.config import (
    AGENT_REPO_BRANCH, AGENT_REPO_URL, AGENT_SYNC_INTERVAL_S,
    EMBED_COLLECTION, EMBED_DATA_DIR, EMBED_ENABLED, GATEWAY_PORT,
    GITHUB_WEBHOOK_SECRET,
)
from src.db.pool import init_pool, close_pool
from src.guardrails import classifier as injection_clf
from src.api.chat import router as chat_router
from src.api.analytics import router as analytics_router
from src.api.guardrails import router as guardrails_router
from src.api.keys import router as keys_router
from src.api.anthropic_compat import router as anthropic_router
from src.api.embeddings import router as embeddings_router
from src.api.agents import router as agents_router
from src.api.webhooks import router as webhooks_router
from src.api.claude_accounts import router as claude_accounts_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
)
logger = logging.getLogger("gateway")

DASHBOARD_DIR = Path(__file__).parent / "src" / "dashboard"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_pool()
    injection_clf.load()
    if EMBED_ENABLED:
        from src.embeddings import model as embed_model
        from src.embeddings import store as embed_store
        from src.embeddings.ingest import startup_ingest
        embed_model.load()
        embed_store.init(EMBED_DATA_DIR, EMBED_COLLECTION)
        asyncio.create_task(startup_ingest())

    # Agent system: sync from git repo on startup
    if AGENT_REPO_URL:
        if not GITHUB_WEBHOOK_SECRET:
            logger.warning(
                "GITHUB_WEBHOOK_SECRET not set — webhook endpoint accepts unsigned requests"
            )
        from src.agents.sync import sync_from_git, periodic_sync
        try:
            n = await sync_from_git(AGENT_REPO_URL, AGENT_REPO_BRANCH)
            logger.info("Synced %d agents from %s", n, AGENT_REPO_URL)
        except Exception as exc:
            logger.error("Initial agent sync failed: %s", exc)
        if AGENT_SYNC_INTERVAL_S > 0:
            asyncio.create_task(periodic_sync())

    logger.info("AI Gateway ready on port %d", GATEWAY_PORT)
    yield
    await close_pool()
    logger.info("AI Gateway stopped")


app = FastAPI(title="AI Gateway", version="2.0.0", lifespan=lifespan)

# Serve dashboard static assets (JS, CSS)
app.mount(
    "/dashboard/static",
    StaticFiles(directory=str(DASHBOARD_DIR)),
    name="dashboard_static",
)

# Main proxy + health routes
app.include_router(chat_router)

# Analytics API under /dashboard/api/
app.include_router(analytics_router, prefix="/dashboard/api")

# Guardrails API under /dashboard/api/
app.include_router(guardrails_router, prefix="/dashboard/api")

# Keys API under /dashboard/api/
app.include_router(keys_router, prefix="/dashboard/api")

# Anthropic Messages API compatibility — POST /v1/messages
app.include_router(anthropic_router)

# Embeddings: /v1/embeddings (OpenAI-compat) + /dashboard/api/knowledge/*
app.include_router(embeddings_router)
app.include_router(embeddings_router, prefix="/dashboard/api")

# Agent system: /v1/agents/*, /v1/runs/*, /dashboard/api/agents/*, /dashboard/api/workspaces/*, /dashboard/api/runs
app.include_router(agents_router)

# GitHub webhook: /v1/webhooks/github
app.include_router(webhooks_router)

# Claude account OAuth + management
app.include_router(claude_accounts_router)


@app.get("/dashboard", include_in_schema=False)
@app.get("/dashboard/", include_in_schema=False)
async def dashboard_index():
    return FileResponse(str(DASHBOARD_DIR / "index.html"))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=GATEWAY_PORT)
