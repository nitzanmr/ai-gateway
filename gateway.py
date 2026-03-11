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

from src.config import EMBED_COLLECTION, EMBED_DATA_DIR, EMBED_ENABLED, GATEWAY_PORT
from src.db.pool import init_pool, close_pool
from src.guardrails import classifier as injection_clf
from src.api.chat import router as chat_router
from src.api.analytics import router as analytics_router
from src.api.guardrails import router as guardrails_router
from src.api.keys import router as keys_router
from src.api.anthropic_compat import router as anthropic_router
from src.api.embeddings import router as embeddings_router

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


@app.get("/dashboard", include_in_schema=False)
@app.get("/dashboard/", include_in_schema=False)
async def dashboard_index():
    return FileResponse(str(DASHBOARD_DIR / "index.html"))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=GATEWAY_PORT)
