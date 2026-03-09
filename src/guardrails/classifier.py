"""Local DeBERTa prompt-injection classifier via ONNX Runtime.

Loads the model once at gateway startup; inference runs in a thread-pool
executor so the async event loop is never blocked.

Model: ProtectAI/deberta-v3-base-prompt-injection-v2
  - Sequence classification: SAFE / INJECTION
  - Single forward pass (~10-30 ms on CPU via ONNX Runtime)
  - All data stays local — no external calls
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

_MODEL_DIR = Path(os.environ.get("INJECTION_MODEL_DIR", "/app/models/injection"))

_session = None          # onnxruntime.InferenceSession
_tokenizer = None        # transformers tokenizer
_id2label: dict[int, str] = {0: "SAFE", 1: "INJECTION"}
_input_names: set[str] = set()

# Thread pool for CPU-bound inference — keeps the event loop free
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="inj-clf")


def load() -> None:
    """Load the ONNX model and tokenizer. Call once at gateway startup."""
    global _session, _tokenizer, _id2label, _input_names

    onnx_path = _MODEL_DIR / "model.onnx"
    if not onnx_path.exists():
        logger.warning(
            "[injection_clf] %s not found — injection detection disabled "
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

        # Cache which input names this graph expects (DeBERTa may omit token_type_ids)
        _input_names = {inp.name for inp in _session.get_inputs()}

        # Cache label mapping from config.json
        config_path = _MODEL_DIR / "config.json"
        if config_path.exists():
            with open(config_path) as f:
                cfg = json.load(f)
            raw = cfg.get("id2label", {})
            if raw:
                _id2label = {int(k): v for k, v in raw.items()}

        logger.info(
            "[injection_clf] ready — labels=%s inputs=%s",
            _id2label,
            _input_names,
        )

    except ImportError as exc:
        logger.warning(
            "[injection_clf] missing dependency (%s) — injection detection disabled", exc
        )
    except Exception as exc:
        logger.error(
            "[injection_clf] failed to load (%s) — injection detection disabled", exc
        )


def is_available() -> bool:
    return _session is not None and _tokenizer is not None


def _run_sync(text: str) -> bool:
    """Synchronous inference — runs in the thread executor, not the event loop."""
    inputs = _tokenizer(
        text,
        return_tensors="np",
        truncation=True,
        max_length=512,
        padding=True,
    )

    # Only feed tensors the ONNX graph declares (avoids unknown-input errors)
    feed = {k: v for k, v in inputs.items() if k in _input_names}

    logits = _session.run(None, feed)[0][0]  # shape: (num_labels,)

    # Numerically stable softmax
    shifted = logits - logits.max()
    probs = np.exp(shifted) / np.exp(shifted).sum()

    pred_idx = int(np.argmax(probs))
    confidence = float(probs[pred_idx])
    label = _id2label.get(pred_idx, str(pred_idx))

    is_unsafe = "INJECTION" in label.upper() or "UNSAFE" in label.upper()
    logger.debug("[injection_clf] label=%s conf=%.3f unsafe=%s", label, confidence, is_unsafe)
    return is_unsafe


async def classify(text: str) -> bool:
    """Async entry point — offloads CPU inference to the thread pool."""
    if not is_available():
        return False
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_executor, _run_sync, text)
