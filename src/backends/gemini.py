from __future__ import annotations

import asyncio
import logging

from src.config import GEMINI_BIN, GEMINI_MODEL

logger = logging.getLogger(__name__)


async def call_gemini(system: str, prompt: str, images: list[str], model: str = GEMINI_MODEL) -> str:
    full = f"{system}\n\n{prompt}" if system else prompt
    if images:
        refs = "\n".join(f"Image URL: {u}" for u in images[:3])
        full = f"{refs}\n\n{full}"
    cmd = [GEMINI_BIN, "--model", model, "--yolo", "-p", full]
    logger.info("[gemini] model=%s prompt_len=%d images=%d", model, len(full), len(images))
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300.0)
    except asyncio.TimeoutError:
        raise RuntimeError("gemini CLI timed out (300s)")
    except FileNotFoundError:
        raise RuntimeError(f"gemini CLI not found at '{GEMINI_BIN}'")
    if proc.returncode != 0:
        err = stderr.decode(errors="replace").strip()
        err_lower = err.lower()

        # Preview/alias model not available in this CLI/account/region.
        # Fail soft to the configured stable default Gemini model.
        model_not_found = (
            "modelnotfounderror" in err_lower
            or "requested entity was not found" in err_lower
            or "unknown model" in err_lower
        )
        if model_not_found and model != GEMINI_MODEL:
            logger.warning(
                "[gemini] model=%s not found — falling back to model=%s",
                model,
                GEMINI_MODEL,
            )
            return await call_gemini(system, prompt, images, model=GEMINI_MODEL)

        raise RuntimeError(f"gemini exited {proc.returncode}: {err}")
    return stdout.decode(errors="replace").strip()
