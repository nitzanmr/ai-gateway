"""File ingestion and chunking for the embeddings knowledge base.

Three chunking strategies:
  - Code (.py, .ts, .go, etc.): AST-aware for Python; heuristic top-level
    block split for others; sliding window as fallback.
  - Docs (.md, .rst, .txt): split on heading boundaries.
  - Generic: sliding window with overlap.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Optional

from src.config import (
    EMBED_CHUNK_OVERLAP,
    EMBED_CHUNK_SIZE,
    EMBED_DIRS,
)
from src.embeddings import model as embed_model
from src.embeddings import store as embed_store

logger = logging.getLogger(__name__)

CODE_EXTENSIONS: frozenset[str] = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx",
    ".go", ".rs", ".java", ".c", ".cpp", ".h",
    ".rb", ".swift", ".kt", ".cs", ".php",
})
DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".rst", ".txt"})

_BATCH_SIZE = 32          # max chunks per encode() call
_MAX_FILE_BYTES = 1 << 20  # 1 MB


# ---------------------------------------------------------------------------
# Chunk ID helpers
# ---------------------------------------------------------------------------

def _chunk_id(source: str, index: int) -> str:
    raw = f"{source}:{index}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Sliding window
# ---------------------------------------------------------------------------

def _sliding_window(text: str, source: str, extra_meta: dict) -> list[dict]:
    chunks = []
    step = max(1, EMBED_CHUNK_SIZE - EMBED_CHUNK_OVERLAP)
    i = 0
    while i < len(text):
        segment = text[i:i + EMBED_CHUNK_SIZE]
        if segment.strip():
            chunks.append({"text": segment, "metadata": {"source": source, **extra_meta}})
        i += step
    return chunks


# ---------------------------------------------------------------------------
# Code chunking
# ---------------------------------------------------------------------------

def _chunk_python_ast(source_text: str, source: str) -> list[dict]:
    """Extract top-level functions and classes via Python AST."""
    import ast

    lines = source_text.splitlines(keepends=True)
    chunks: list[dict] = []

    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return _sliding_window(source_text, source, {"type": "code", "language": "py"})

    nodes = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and hasattr(n, "end_lineno")
    ]
    # Only top-level nodes (parent is module)
    top_level = [
        n for n in nodes
        if not any(
            other is not n
            and hasattr(other, "lineno") and hasattr(other, "end_lineno")
            and other.lineno <= n.lineno
            and other.end_lineno >= n.end_lineno
            for other in nodes
        )
    ]
    top_level.sort(key=lambda n: n.lineno)

    for node in top_level:
        chunk_text = "".join(lines[node.lineno - 1:node.end_lineno])
        if len(chunk_text) > EMBED_CHUNK_SIZE * 2:
            # Sub-chunk with sliding window
            chunks.extend(_sliding_window(
                chunk_text, source,
                {"type": "code", "language": "py", "symbol": node.name},
            ))
        else:
            chunks.append({
                "text": chunk_text,
                "metadata": {"source": source, "type": "code", "language": "py", "symbol": node.name},
            })

    if not chunks:
        chunks = _sliding_window(source_text, source, {"type": "code", "language": "py"})
    return chunks


def _chunk_code_heuristic(source_text: str, source: str, lang: str) -> list[dict]:
    """Heuristic: split on blank lines that precede a top-level definition."""
    # A top-level definition starts at column 0 and is not a comment/blank
    block_start = re.compile(r"^[^\s#\n]")
    lines = source_text.splitlines(keepends=True)
    blocks: list[list[str]] = []
    current: list[str] = []
    prev_blank = False
    for line in lines:
        is_blank = not line.strip()
        if not is_blank and prev_blank and block_start.match(line) and current:
            blocks.append(current)
            current = [line]
        else:
            current.append(line)
        prev_blank = is_blank
    if current:
        blocks.append(current)

    chunks: list[dict] = []
    for block in blocks:
        text = "".join(block)
        if not text.strip():
            continue
        if len(text) > EMBED_CHUNK_SIZE * 2:
            chunks.extend(_sliding_window(text, source, {"type": "code", "language": lang}))
        else:
            chunks.append({"text": text, "metadata": {"source": source, "type": "code", "language": lang}})
    return chunks or _sliding_window(source_text, source, {"type": "code", "language": lang})


def chunk_code(source_text: str, source: str, lang: str) -> list[dict]:
    if lang == "py":
        return _chunk_python_ast(source_text, source)
    return _chunk_code_heuristic(source_text, source, lang)


# ---------------------------------------------------------------------------
# Markdown / doc chunking
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^#{1,6}\s+.+", re.MULTILINE)
_RST_UNDERLINE_RE = re.compile(r"""^[=\-~^#*+`:.'"!|_]{3,}\s*$""", re.MULTILINE)


def chunk_markdown(source_text: str, source: str) -> list[dict]:
    """Split markdown on heading boundaries."""
    matches = list(_HEADING_RE.finditer(source_text))
    if not matches:
        return _sliding_window(source_text, source, {"type": "doc", "heading": ""})

    sections: list[tuple[str, str]] = []
    for i, m in enumerate(matches):
        heading = m.group(0).lstrip("#").strip()
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(source_text)
        sections.append((heading, source_text[start:end]))

    chunks: list[dict] = []
    for heading, text in sections:
        if not text.strip():
            continue
        if len(text) > EMBED_CHUNK_SIZE * 2:
            chunks.extend(_sliding_window(text, source, {"type": "doc", "heading": heading}))
        else:
            chunks.append({"text": text, "metadata": {"source": source, "type": "doc", "heading": heading}})
    return chunks or _sliding_window(source_text, source, {"type": "doc", "heading": ""})


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def chunk_file(path: Path) -> list[dict]:
    """Read and chunk a file. Returns list of {"text": str, "metadata": dict}."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        logger.debug("[ingest] cannot read %s: %s", path, exc)
        return []

    if len(data) > _MAX_FILE_BYTES:
        logger.debug("[ingest] skipping %s — too large (%d bytes)", path, len(data))
        return []

    try:
        source_text = data.decode("utf-8")
    except UnicodeDecodeError:
        logger.debug("[ingest] skipping %s — not UTF-8", path)
        return []

    source = str(path)
    ext = path.suffix.lower()

    if ext in CODE_EXTENSIONS:
        return chunk_code(source_text, source, ext.lstrip("."))
    if ext in DOC_EXTENSIONS:
        return chunk_markdown(source_text, source)
    return _sliding_window(source_text, source, {"type": "generic"})


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------

async def ingest_file(path: Path) -> int:
    """Chunk, embed and store a single file. Returns number of chunks stored."""
    if not embed_model.is_available() or not embed_store.is_available():
        return 0

    chunks = chunk_file(path)
    if not chunks:
        return 0

    source = str(path)
    # Delete stale chunks for this file before re-inserting (idempotent)
    await embed_store.async_delete_by_source(source)

    total = 0
    for batch_start in range(0, len(chunks), _BATCH_SIZE):
        batch = chunks[batch_start:batch_start + _BATCH_SIZE]
        texts = [c["text"] for c in batch]
        try:
            vecs = await embed_model.encode(texts)
        except Exception as exc:
            logger.warning("[ingest] encode failed for %s: %s", path, exc)
            continue

        ids = [_chunk_id(source, batch_start + i) for i in range(len(batch))]
        embeddings = vecs.tolist()
        documents = texts
        metadatas = [c["metadata"] for c in batch]

        await embed_store.async_upsert(ids, embeddings, documents, metadatas)
        total += len(batch)

    logger.debug("[ingest] %s → %d chunks", path, total)
    return total


async def ingest_directory(directory: Path) -> dict:
    """Walk directory and ingest all supported files.

    Returns {"files": int, "chunks": int, "errors": int}.
    """
    if not directory.is_dir():
        logger.warning("[ingest] %s is not a directory", directory)
        return {"files": 0, "chunks": 0, "errors": 1}

    files = [
        p for p in directory.rglob("*")
        if p.is_file() and p.suffix.lower() in CODE_EXTENSIONS | DOC_EXTENSIONS
        and not any(part.startswith(".") for part in p.parts)  # skip hidden dirs
        and "__pycache__" not in p.parts
        and "node_modules" not in p.parts
    ]

    stats = {"files": 0, "chunks": 0, "errors": 0}
    semaphore = asyncio.Semaphore(4)

    async def _ingest_one(p: Path) -> None:
        async with semaphore:
            try:
                n = await ingest_file(p)
                stats["files"] += 1
                stats["chunks"] += n
            except Exception as exc:
                logger.warning("[ingest] error on %s: %s", p, exc)
                stats["errors"] += 1

    await asyncio.gather(*[_ingest_one(f) for f in files])
    return stats


async def startup_ingest() -> None:
    """Scan all EMBED_DIRS and ingest files. Fire-and-forget background task."""
    if not EMBED_DIRS:
        logger.info("[ingest] EMBED_DIRS not set — skipping startup indexing")
        return

    total_files = 0
    total_chunks = 0
    for dir_str in EMBED_DIRS:
        d = Path(dir_str)
        logger.info("[ingest] indexing %s …", d)
        try:
            stats = await ingest_directory(d)
            total_files += stats["files"]
            total_chunks += stats["chunks"]
            logger.info(
                "[ingest] %s done — files=%d chunks=%d errors=%d",
                d, stats["files"], stats["chunks"], stats["errors"],
            )
        except Exception as exc:
            logger.error("[ingest] failed to index %s: %s", d, exc)

    embed_store.mark_indexed()
    logger.info("[ingest] startup indexing complete — total files=%d chunks=%d", total_files, total_chunks)
