from __future__ import annotations

import asyncio
import logging
import os

from src.config import CLAUDE_BIN, CLAUDE_MODEL

logger = logging.getLogger(__name__)

# Env vars that, if inherited, would cause the claude subprocess to loop back
# through this gateway instead of hitting the real Anthropic API.
_STRIP_ENV_VARS = {"ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"}

# Cap concurrent claude CLI subprocesses — spawning too many at once causes
# the container to OOM-kill them (exit -9 / timeout).
_CLI_SEMAPHORE = asyncio.Semaphore(3)


def _subprocess_env() -> dict:
    """Return os.environ minus any vars that would cause gateway recursion."""
    return {k: v for k, v in os.environ.items() if k not in _STRIP_ENV_VARS}


async def call_claude(system: str, prompt: str, model: str = CLAUDE_MODEL) -> str:
    cmd = [CLAUDE_BIN, "--model", model, "--output-format", "text", "-p", prompt]
    if system:
        cmd += ["--system-prompt", system]
    logger.info("[claude] model=%s prompt_len=%d", model, len(prompt))
    async with _CLI_SEMAPHORE:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_subprocess_env(),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120.0)
        except asyncio.TimeoutError:
            raise RuntimeError("claude CLI timed out (120s)")
        except FileNotFoundError:
            raise RuntimeError(f"claude CLI not found at '{CLAUDE_BIN}'")
        if proc.returncode != 0:
            err = stderr.decode(errors="replace").strip()
            raise RuntimeError(f"claude exited {proc.returncode}: {err}")
        return stdout.decode(errors="replace").strip()
