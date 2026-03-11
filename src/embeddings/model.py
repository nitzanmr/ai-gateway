"""Local sentence-transformers embedding model via ONNX Runtime.

Loads sentence-transformers/all-MiniLM-L6-v2 (ONNX export) once at startup.
Inference runs in a thread-pool executor so the async event loop is never blocked.

Output: 384-dimensional L2-normalized float32 vectors (cosine similarity = dot product).
"""
from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

_MODEL_DIR = Path(os.environ.get("EMBED_MODEL_DIR", "/app/models/embeddings"))

_session = None      # onnxruntime.InferenceSession
_tokenizer = None    # transformers tokenizer
_input_names: set[str] = set()

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="embed")


def load() -> None:
    """Load the ONNX model and tokenizer. Call once at gateway startup."""
    global _session, _tokenizer, _input_names

    onnx_path = _MODEL_DIR / "model.onnx"
    if not onnx_path.exists():
        logger.warning(
            "[embed_model] %s not found — embeddings disabled "
            "(rebuild image to bake in the model)",
            onnx_path,
        )
        return

    try:
        import onnxruntime as ort
        from transformers import AutoTokenizer

        _tokenizer = AutoTokenizer.from_pretrained(str(_MODEL_DIR))

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        _session = ort.InferenceSession(
            str(onnx_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        _input_names = {inp.name for inp in _session.get_inputs()}

        logger.info("[embed_model] ready — inputs=%s dim=384", _input_names)

    except ImportError as exc:
        logger.warning("[embed_model] missing dependency (%s) — embeddings disabled", exc)
    except Exception as exc:
        logger.error("[embed_model] failed to load (%s) — embeddings disabled", exc)


def is_available() -> bool:
    return _session is not None and _tokenizer is not None


def _mean_pool(last_hidden: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
    """Mean pooling over non-padding tokens. Returns shape (batch, hidden)."""
    # Expand mask from (batch, seq) to (batch, seq, hidden)
    mask = np.expand_dims(attention_mask, axis=-1).astype(np.float32)
    # Zero out padding positions, sum over sequence dim
    summed = (last_hidden * mask).sum(axis=1)
    # Divide by count of real tokens (clamp to avoid div-by-zero)
    counts = mask.sum(axis=1).clip(min=1e-9)
    return summed / counts


def _normalize(vectors: np.ndarray) -> np.ndarray:
    """L2-normalize each row."""
    norms = np.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-9)
    return vectors / norms


def _run_sync(texts: list[str]) -> np.ndarray:
    """Synchronous inference — runs in the thread executor, not the event loop."""
    inputs = _tokenizer(
        texts,
        return_tensors="np",
        truncation=True,
        max_length=512,
        padding=True,
    )
    feed = {k: v for k, v in inputs.items() if k in _input_names}
    # Output: last_hidden_state shape (batch, seq, 384)
    last_hidden = _session.run(None, feed)[0]
    attention_mask = inputs["attention_mask"]
    pooled = _mean_pool(last_hidden, attention_mask)
    return _normalize(pooled).astype(np.float32)


async def encode(texts: list[str]) -> np.ndarray:
    """Async entry point — offloads CPU inference to the thread pool.

    Returns np.ndarray of shape (N, 384), L2-normalized float32.
    """
    if not is_available():
        raise RuntimeError("Embedding model not loaded")
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_executor, _run_sync, texts)
