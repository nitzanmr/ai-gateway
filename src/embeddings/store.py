"""ChromaDB embedded vector store wrapper.

Uses ChromaDB in persistent mode (no server required). All operations are
synchronous and must be called from the thread executor to avoid blocking
the async event loop.
"""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

_client = None       # chromadb.PersistentClient
_collection = None   # chromadb.Collection
_last_indexed: Optional[str] = None

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chroma")


def init(data_dir: str, collection_name: str) -> None:
    """Open or create the ChromaDB collection. Call once at gateway startup."""
    global _client, _collection

    try:
        import chromadb

        _client = chromadb.PersistentClient(path=data_dir)
        _collection = _client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )
        count = _collection.count()
        logger.info(
            "[embed_store] ready — collection=%s existing_chunks=%d path=%s",
            collection_name, count, data_dir,
        )

    except ImportError as exc:
        logger.warning("[embed_store] chromadb not installed (%s) — vector store disabled", exc)
    except Exception as exc:
        logger.error("[embed_store] failed to initialize (%s) — vector store disabled", exc)


def is_available() -> bool:
    return _collection is not None


def upsert(
    ids: list[str],
    embeddings: list[list[float]],
    documents: list[str],
    metadatas: list[dict],
) -> None:
    """Insert or update chunks in the collection."""
    if not is_available():
        return
    _collection.upsert(
        ids=ids,
        embeddings=embeddings,
        documents=documents,
        metadatas=metadatas,
    )


def query(
    query_embedding: list[float],
    n_results: int = 5,
    where: dict | None = None,
) -> list[dict]:
    """Return top-N nearest chunks.

    Returns list of {"document": str, "metadata": dict, "distance": float}.
    """
    if not is_available():
        return []
    kwargs: dict = {
        "query_embeddings": [query_embedding],
        "n_results": min(n_results, max(_collection.count(), 1)),
        "include": ["documents", "metadatas", "distances"],
    }
    if where:
        kwargs["where"] = where

    results = _collection.query(**kwargs)
    out = []
    docs = results.get("documents", [[]])[0]
    metas = results.get("metadatas", [[]])[0]
    dists = results.get("distances", [[]])[0]
    for doc, meta, dist in zip(docs, metas, dists):
        out.append({"document": doc, "metadata": meta or {}, "distance": float(dist)})
    return out


def count() -> int:
    if not is_available():
        return 0
    return _collection.count()


def list_collections() -> list[dict]:
    """Return stats for all collections in the client."""
    if _client is None:
        return []
    out = []
    for col in _client.list_collections():
        c = _client.get_collection(col.name)
        out.append({
            "name": col.name,
            "count": c.count(),
            "last_indexed": _last_indexed,
        })
    return out


def delete_by_source(source_path: str) -> None:
    """Delete all chunks from a given source file (for idempotent re-indexing)."""
    if not is_available():
        return
    try:
        _collection.delete(where={"source": source_path})
    except Exception as exc:
        logger.debug("[embed_store] delete_by_source(%s): %s", source_path, exc)


def mark_indexed() -> None:
    """Record the current time as the last indexed timestamp."""
    global _last_indexed
    _last_indexed = datetime.now(timezone.utc).isoformat()


async def async_upsert(
    ids: list[str],
    embeddings: list[list[float]],
    documents: list[str],
    metadatas: list[dict],
) -> None:
    """Async wrapper — offloads the ChromaDB write to the thread executor."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        _executor,
        lambda: upsert(ids, embeddings, documents, metadatas),
    )


async def async_query(
    query_embedding: list[float],
    n_results: int = 5,
    where: dict | None = None,
) -> list[dict]:
    """Async wrapper — offloads the ChromaDB read to the thread executor."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        _executor,
        lambda: query(query_embedding, n_results, where),
    )


async def async_delete_by_source(source_path: str) -> None:
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(_executor, lambda: delete_by_source(source_path))
