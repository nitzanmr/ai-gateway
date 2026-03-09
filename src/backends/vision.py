from __future__ import annotations

import logging
from typing import Optional

import openai

from src.config import GITHUB_TOKEN, GITHUB_BASE, GITHUB_VISION_MODEL, GITHUB_MODELS

logger = logging.getLogger(__name__)


async def call_github_model(
    system: str,
    prompt: str,
    model_id: str,
    images: list[str] | None = None,
    max_tokens: int = 4096,
    tools: list[dict] | None = None,
    raw_messages: list[dict] | None = None,
) -> tuple[str | None, list[dict] | None, Optional[dict[str, int]]]:
    """Call any model on the GitHub Models API (models.inference.ai.azure.com).

    Returns (text, tool_calls, usage). When the model calls tools, text is None
    and tool_calls is a list of {name, arguments} dicts.
    """
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN not set")
    client = openai.AsyncOpenAI(base_url=GITHUB_BASE, api_key=GITHUB_TOKEN)

    if raw_messages is not None:
        # Full message list provided (tool-calling multi-turn path)
        msgs = raw_messages
    else:
        # Simple text/image path
        user_content: list[dict] | str
        if images:
            parts: list[dict] = [{"type": "image_url", "image_url": {"url": u}} for u in images[:10]]
            parts.append({"type": "text", "text": prompt})
            user_content = parts
        else:
            user_content = prompt

        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": user_content})

    logger.info("[github-model] model=%s images=%d prompt_len=%d tools=%d",
                model_id, len(images or []), len(prompt), len(tools or []))

    prefers_max_completion_tokens = model_id.startswith("gpt-5") or "codex" in model_id

    req_kwargs: dict = {
        "model": model_id,
        "messages": msgs,
        "timeout": 120.0,
    }
    if prefers_max_completion_tokens:
        req_kwargs["max_completion_tokens"] = max_tokens
    else:
        req_kwargs["max_tokens"] = max_tokens
    if tools:
        req_kwargs["tools"] = tools
        req_kwargs["tool_choice"] = "auto"

    try:
        resp = await client.chat.completions.create(**req_kwargs)
    except openai.BadRequestError as exc:
        err = getattr(exc, "body", {}) or {}
        err_obj = err.get("error", {}) if isinstance(err, dict) else {}
        code = str(err_obj.get("code", "")).lower()
        msg = str(err_obj.get("message", "")).lower()

        if code == "unsupported_parameter" and "max_completion_tokens" in msg:
            logger.info("[github-model] model=%s requires max_completion_tokens; retrying", model_id)
            req_kwargs.pop("max_tokens", None)
            req_kwargs["max_completion_tokens"] = max_tokens
            resp = await client.chat.completions.create(**req_kwargs)
        elif code == "unknown_model" or "unknown model" in msg:
            fallback_model = "gpt-4.1"
            logger.warning("[github-model] unknown model=%s — falling back to %s", model_id, fallback_model)
            req_kwargs["model"] = fallback_model
            resp = await client.chat.completions.create(**req_kwargs)
        else:
            raise
    except openai.RateLimitError:
        fallback_model = "gpt-4.1-mini"
        logger.warning("[github-model] rate-limited model=%s — falling back to %s", model_id, fallback_model)
        req_kwargs["model"] = fallback_model
        resp = await client.chat.completions.create(**req_kwargs)

    choice = resp.choices[0]
    usage: Optional[dict[str, int]] = None
    if resp.usage:
        usage = {
            "prompt_tokens": resp.usage.prompt_tokens,
            "completion_tokens": resp.usage.completion_tokens,
        }

    # Native tool calls returned by the model
    if choice.finish_reason == "tool_calls" and choice.message.tool_calls:
        tool_calls = [
            {
                "name": tc.function.name,
                "arguments": tc.function.arguments,  # already a JSON string from API
                "id": tc.id,
            }
            for tc in choice.message.tool_calls
        ]
        return None, tool_calls, usage

    return choice.message.content or "", None, usage


async def call_vision(
    system: str,
    prompt: str,
    images: list[str],
    model: str = GITHUB_VISION_MODEL,
) -> tuple[str, Optional[dict[str, int]]]:
    """Legacy wrapper — calls the GitHub Models API with images."""
    text, _, usage = await call_github_model(system, prompt, model_id=model, images=images, max_tokens=1024)
    return text or "", usage
