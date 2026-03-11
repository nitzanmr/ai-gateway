"""Embeddings API router.

Mounts at two prefixes in gateway.py:
  /v1/embeddings                  — OpenAI-compatible embeddings endpoint
  /dashboard/api/knowledge/*      — Dashboard Knowledge Base management APIs
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Union

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from src.auth import validate_key
from src.config import (
    EMBED_COLLECTION,
    EMBED_DATA_DIR,
    EMBED_DIRS,
    EMBED_ENABLED,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _extract_raw_key(request: Request) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        k = auth[7:].strip()
        if k:
            return k
    k = request.headers.get("x-api-key", "").strip()
    return k or None


# ---------------------------------------------------------------------------
# OpenAI-compatible /v1/embeddings
# ---------------------------------------------------------------------------

class EmbeddingRequest(BaseModel):
    input: Union[str, list[str]]
    model: str = "text-embedding-local"
    encoding_format: str = "float"


@router.post("/v1/embeddings")
async def create_embeddings(req: EmbeddingRequest, request: Request):
    from src.config import REQUIRE_AUTH

    if not EMBED_ENABLED:
        raise HTTPException(status_code=501, detail="Embeddings not enabled. Set EMBED_ENABLED=true.")

    from src.embeddings import model as embed_model
    if not embed_model.is_available():
        raise HTTPException(status_code=503, detail="Embedding model not loaded.")

    # Auth — same pattern as chat.py
    raw_key = _extract_raw_key(request)
    if raw_key:
        key_record = await validate_key(raw_key)
        if key_record is None and REQUIRE_AUTH:
            raise HTTPException(status_code=401, detail="Invalid API key.")
    elif REQUIRE_AUTH:
        raise HTTPException(status_code=401, detail="Authorization required.")

    # Normalize to list
    texts: list[str] = [req.input] if isinstance(req.input, str) else req.input
    if not texts:
        raise HTTPException(status_code=400, detail="input must be non-empty.")

    try:
        import numpy as np
        vecs = await embed_model.encode(texts)
    except Exception as exc:
        logger.error("[embeddings] encode error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Encoding failed: {exc}")

    # Estimate token count (rough: 1 token ≈ 4 chars)
    total_chars = sum(len(t) for t in texts)
    est_tokens = max(1, total_chars // 4)

    data = [
        {"object": "embedding", "index": i, "embedding": vec.tolist()}
        for i, vec in enumerate(vecs)
    ]
    return {
        "object": "list",
        "data": data,
        "model": req.model,
        "usage": {"prompt_tokens": est_tokens, "total_tokens": est_tokens},
    }


# ---------------------------------------------------------------------------
# Dashboard Knowledge Base APIs  (prefix: /dashboard/api)
# ---------------------------------------------------------------------------

@router.get("/knowledge/status")
async def kb_status():
    from src.embeddings import model as embed_model
    from src.embeddings import store as embed_store
    return {
        "enabled": EMBED_ENABLED,
        "model_loaded": embed_model.is_available(),
        "store_available": embed_store.is_available(),
        "total_chunks": embed_store.count(),
        "embed_dirs": EMBED_DIRS,
        "collection": EMBED_COLLECTION,
        "data_dir": EMBED_DATA_DIR,
    }


@router.get("/knowledge/collections")
async def kb_collections():
    from src.embeddings import store as embed_store
    return {"collections": embed_store.list_collections()}


@router.post("/knowledge/reindex")
async def kb_reindex(background_tasks: BackgroundTasks):
    if not EMBED_ENABLED:
        raise HTTPException(status_code=501, detail="Embeddings not enabled.")
    from src.embeddings.ingest import startup_ingest
    background_tasks.add_task(startup_ingest)
    return {"status": "started", "message": "Re-indexing started in the background."}


class ReindexFileBody(BaseModel):
    pass  # no body needed; path is in URL


@router.post("/knowledge/reindex/{file_path:path}")
async def kb_reindex_file(file_path: str):
    if not EMBED_ENABLED:
        raise HTTPException(status_code=501, detail="Embeddings not enabled.")
    from src.embeddings.ingest import ingest_file
    p = Path(file_path)
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {file_path}")
    if not p.is_file():
        raise HTTPException(status_code=400, detail=f"Not a file: {file_path}")
    chunks = await ingest_file(p)
    return {"chunks": chunks, "file": file_path}


class SearchRequest(BaseModel):
    query: str
    n_results: int = 10


@router.post("/knowledge/search")
async def kb_search(body: SearchRequest):
    if not EMBED_ENABLED:
        raise HTTPException(status_code=501, detail="Embeddings not enabled.")
    from src.embeddings.retriever import retrieve
    results = await retrieve(body.query, n_results=body.n_results)
    return {"results": results, "count": len(results)}


@router.delete("/knowledge/source/{source_path:path}")
async def kb_delete_source(source_path: str):
    from src.embeddings import store as embed_store
    await embed_store.async_delete_by_source(source_path)
    return {"deleted": True, "source": source_path}
