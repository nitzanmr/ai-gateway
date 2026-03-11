"""RAG retrieval: embed a query, find nearest chunks, format as system context."""
from __future__ import annotations

import logging

from src.config import EMBED_MIN_SIMILARITY, EMBED_TOP_K
from src.embeddings import model as embed_model
from src.embeddings import store as embed_store

logger = logging.getLogger(__name__)

# Cosine distance threshold — chunks with distance > (1 - MIN_SIMILARITY) are excluded.
# ChromaDB cosine distance: 0 = identical, 2 = opposite.
_MAX_DISTANCE = 1.0 - EMBED_MIN_SIMILARITY  # default 0.7


async def retrieve(
    query: str,
    n_results: int = EMBED_TOP_K,
    where: dict | None = None,
) -> list[dict]:
    """Embed query and return top-N nearest chunks above the similarity threshold.

    Returns list of {"document": str, "metadata": dict, "distance": float}.
    Falls back to [] on any error (fail-open).
    """
    if not embed_model.is_available() or not embed_store.is_available():
        return []

    try:
        vecs = await embed_model.encode([query])
        query_vec = vecs[0].tolist()
        results = await embed_store.async_query(query_vec, n_results=n_results, where=where)
        # Filter low-quality matches
        return [r for r in results if r["distance"] <= _MAX_DISTANCE]
    except Exception as exc:
        logger.warning("[retriever] retrieve failed: %s", exc)
        return []


def format_rag_context(chunks: list[dict]) -> str:
    """Format retrieved chunks into a system-prompt context block."""
    if not chunks:
        return ""

    lines = ["## Relevant Context\n"]
    lines.append(
        "The following excerpts from the knowledge base may be relevant to the "
        "user's request. Use them to inform your response if applicable.\n"
    )

    for chunk in chunks:
        meta = chunk.get("metadata", {})
        source = meta.get("source", "unknown")
        ctype = meta.get("type", "")
        lang = meta.get("language", "")
        heading = meta.get("heading", "")
        symbol = meta.get("symbol", "")

        # Build a compact source label
        label_parts = [source]
        if ctype == "code" and lang:
            label_parts.append(f"({ctype}/{lang})")
            if symbol:
                label_parts.append(f"— {symbol}")
        elif ctype == "doc" and heading:
            label_parts.append(f"(doc — {heading})")
        elif ctype:
            label_parts.append(f"({ctype})")

        label = " ".join(label_parts)
        doc = chunk.get("document", "").strip()

        lines.append(f"---\nSource: {label}")
        if lang and ctype == "code":
            lines.append(f"```{lang}\n{doc}\n```")
        else:
            lines.append(doc)

    lines.append("---\n")
    return "\n".join(lines)
