"""Chat completions endpoint with character tracking, async DB logging, and guardrails."""
from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import json as _json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.backends.claude import call_claude
from src.backends.gemini import call_gemini
from src.backends.vision import call_vision, call_github_model
from src.config import (
    CLAUDE_MODEL,
    GEMINI_MODEL,
    GEMINI_MODELS,
    GITHUB_VISION_MODEL,
    GITHUB_MODELS,
    COST_RATES,
    REQUIRE_AUTH,
)
from src.db.pool import get_pool
from src.guardrails import engine as guardrails
from src.auth import validate_key

logger = logging.getLogger(__name__)
router = APIRouter()

_KNOWN_PROVIDERS = {
    'claude-cli', 'gemini-cli', 'gemini-cli-fallback', 'github-vision',
    'anthropic-passthrough',
    'gemini-cli-3flash', 'gemini-cli-3pro',
} | {f'github-{m}' for m in GITHUB_MODELS}


def _extract_raw_key(request: Request) -> Optional[str]:
    """Extract raw key from 'Authorization: Bearer ...' or 'x-api-key' header."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        k = auth[7:].strip()
        if k:
            return k
    k = request.headers.get("x-api-key", "").strip()
    return k or None


# ---------------------------------------------------------------------------
# Request models (OpenAI-compatible subset)
# ---------------------------------------------------------------------------

class ContentBlock(BaseModel):
    type: str
    text: Optional[str] = None
    image_url: Optional[dict] = None


class Message(BaseModel):
    role: str
    content: str | list[ContentBlock] | list[dict] | None = None
    tool_calls: Optional[list[dict]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


class ChatRequest(BaseModel):
    model: str = "auto"
    messages: list[Message]
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    stream: Optional[bool] = False
    tools: Optional[list[dict]] = None
    tool_choice: Optional[object] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_messages(messages: list[Message]) -> tuple[str, str, list[str]]:
    """Return (system_prompt, user_prompt, image_urls) — for CLI backends."""
    system_parts: list[str] = []
    user_parts: list[str] = []
    image_urls: list[str] = []

    for msg in messages:
        content = msg.content
        if msg.role == "system":
            if isinstance(content, str):
                system_parts.append(content)
        elif msg.role == "assistant":
            tcs = msg.tool_calls or []
            for tc in tcs:
                fn = tc.get("function", {})
                user_parts.append(f"[assistant called: {fn.get('name')}({fn.get('arguments', '{}')})]")
            if isinstance(content, str) and content:
                user_parts.append(f"[assistant]: {content}")
        elif msg.role == "tool":
            tc_id = msg.tool_call_id or ""
            content_str = content if isinstance(content, str) else str(content or "")
            user_parts.append(f"[Tool result{f' ({tc_id})' if tc_id else ''}]: {content_str}")
        elif msg.role == "user":
            if isinstance(content, str):
                user_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    b = block if isinstance(block, dict) else block.model_dump()
                    if b.get("type") == "text":
                        user_parts.append(b.get("text") or "")
                    elif b.get("type") == "image_url":
                        url = (b.get("image_url") or {}).get("url", "")
                        if url:
                            image_urls.append(url)

    return "\n".join(system_parts), "\n".join(user_parts), image_urls


def _messages_to_openai(messages: list[Message]) -> list[dict]:
    """Convert Message objects to raw OpenAI-format dicts — for GitHub model backend."""
    result = []
    for msg in messages:
        content = msg.content
        if msg.role == "tool":
            d: dict = {
                "role": "tool",
                "content": content if isinstance(content, str) else str(content or ""),
            }
            if msg.tool_call_id:
                d["tool_call_id"] = msg.tool_call_id
            if msg.name:
                d["name"] = msg.name
            result.append(d)
        elif msg.role == "assistant":
            d = {"role": "assistant", "content": content if isinstance(content, str) else None}
            if msg.tool_calls:
                d["tool_calls"] = msg.tool_calls
            result.append(d)
        elif msg.role in ("user", "system"):
            if isinstance(content, list):
                parts = []
                for block in content:
                    b = block if isinstance(block, dict) else block.model_dump()
                    if b.get("type") == "text":
                        parts.append({"type": "text", "text": b.get("text", "")})
                    elif b.get("type") == "image_url":
                        parts.append({"type": "image_url", "image_url": b.get("image_url", {})})
                result.append({"role": msg.role, "content": parts})
            else:
                result.append({"role": msg.role, "content": content or ""})
    return result


import re as _re
_TOOL_CALL_RE = _re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", _re.DOTALL)


def _tools_system_injection(tools: list[dict]) -> str:
    """Format tool definitions into a system-prompt block for CLI backends."""
    lines = [
        "## Available Tools",
        "",
        "When you need to call a tool, respond with ONLY a <tool_call> block and nothing else:",
        "",
        "<tool_call>",
        '{"name": "function_name", "arguments": {"param": "value"}}',
        "</tool_call>",
        "",
        "After receiving tool results, continue with your normal response.",
        "",
        "Available functions:",
        "",
    ]
    for tool in tools:
        fn = tool.get("function", tool)
        lines.append(f"- **{fn.get('name')}**: {fn.get('description', '')}")
        params = fn.get("parameters")
        if params:
            lines.append(f"  Parameters: {_json.dumps(params)}")
    return "\n".join(lines)


def _parse_tool_calls(text: str) -> tuple[str, list[dict] | None]:
    """Extract <tool_call> blocks from CLI response; return (remaining_text, tool_calls)."""
    matches = _TOOL_CALL_RE.findall(text)
    if not matches:
        return text, None
    tool_calls = []
    for m in matches:
        try:
            tc = _json.loads(m)
            tool_calls.append(tc)
        except Exception:
            pass
    remaining = _TOOL_CALL_RE.sub("", text).strip()
    return remaining, tool_calls or None


def _check_provider_access(model: str, images: list, allowed: list[str]) -> None:
    """Raise HTTPException(403) if the requested model/provider isn't in allowed_providers."""
    if model == "vision" or (model == "auto" and images):
        needed = "vision"
    elif model == "claude":
        needed = "claude"
    elif model == "gemini" or model in GEMINI_MODELS:
        needed = "gemini"
    elif model == "auto":
        # auto prefers claude, falls back to gemini — allow if either is permitted
        if "claude" not in allowed and "gemini" not in allowed:
            raise HTTPException(403, "No allowed providers available for auto routing with this key")
        return
    elif model in GITHUB_MODELS:
        needed = "vision"  # all GitHub-hosted models share the "vision" provider allowlist
    else:
        return  # unknown model handled downstream
    if needed not in allowed:
        raise HTTPException(403, f"Provider '{needed}' is not allowed for this key")


def _prompt_chars(system: str, prompt: str) -> int:
    """Count chars of the text that actually reaches the LLM."""
    return len(system) + len(prompt)


def _sse_chunks(cmpl_id: str, model: str, text: str) -> list[str]:
    """Build SSE events for a plain text response."""
    base = {
        "id": cmpl_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
    }
    events = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    return [f"data: {_json.dumps(e)}\n\n" for e in events] + ["data: [DONE]\n\n"]


def _sse_tool_call_chunks(cmpl_id: str, model: str, tool_calls: list[dict]) -> list[str]:
    """Build SSE events for a tool_calls response."""
    base = {
        "id": cmpl_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
    }
    # First chunk: announce tool calls with ids and names
    tc_header = [
        {"index": i, "id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
         "function": {"name": tc.get("name", ""), "arguments": ""}}
        for i, tc in enumerate(tool_calls)
    ]
    events = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": tc_header}, "finish_reason": None}]},
    ]
    # Argument chunks
    for i, tc in enumerate(tool_calls):
        args_str = _json.dumps(tc.get("arguments", {}))
        events.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": i, "function": {"arguments": args_str}}]}, "finish_reason": None}]})
    events.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    return [f"data: {_json.dumps(e)}\n\n" for e in events] + ["data: [DONE]\n\n"]


def _build_response(
    model: str,
    content: str | None,
    backend: str,
    real_usage: Optional[dict] = None,
    tool_calls: list[dict] | None = None,
) -> dict:
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    if real_usage:
        pt = real_usage.get("prompt_tokens", 0)
        ct = real_usage.get("completion_tokens", 0)
        usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
    if tool_calls:
        message = {
            "role": "assistant",
            "content": content or None,
            "tool_calls": [
                {
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": tc.get("name", ""),
                        "arguments": _json.dumps(tc.get("arguments", {})),
                    },
                }
                for tc in tool_calls
            ],
        }
        finish_reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": content or ""}
        finish_reason = "stop"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
        "x_backend": backend,
    }


def _compute_cost(
    provider: str,
    prompt_chars: int,
    response_chars: int,
    real_usage: Optional[dict] = None,
) -> tuple[int, int, float]:
    if real_usage:
        pt = real_usage.get("prompt_tokens", 0)
        ct = real_usage.get("completion_tokens", 0)
    else:
        pt = math.ceil(prompt_chars / 4)
        ct = math.ceil(response_chars / 4)
    rates = COST_RATES.get(provider, {"input": 0.00015, "output": 0.0006})
    cost = (pt / 1000 * rates["input"]) + (ct / 1000 * rates["output"])
    return pt, ct, round(cost, 6)


# ---------------------------------------------------------------------------
# Phase 4: Limits enforcement
# ---------------------------------------------------------------------------

async def _check_limits(key_record, prompt_chars: int) -> Optional[JSONResponse]:
    """Return a 429 JSONResponse if the key's char limits would be exceeded, else None."""
    if key_record is None:
        return None
    if key_record.daily_char_limit is None and key_record.monthly_char_limit is None:
        return None

    pool = get_pool()
    if not pool:
        return None  # fail-open if no DB

    now = datetime.now(timezone.utc)
    today = now.date()
    month_start = today.replace(day=1)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                COALESCE(SUM(total_prompt_chars + total_response_chars)
                    FILTER (WHERE date = $2), 0)::bigint AS daily_chars,
                COALESCE(SUM(total_prompt_chars + total_response_chars)
                    FILTER (WHERE date >= $3), 0)::bigint AS monthly_chars
            FROM usage_daily
            WHERE key_id = $1::uuid
            """,
            key_record.id, today, month_start,
        )

    daily_used   = int(row["daily_chars"])
    monthly_used = int(row["monthly_chars"])

    if key_record.daily_char_limit and (daily_used + prompt_chars) > key_record.daily_char_limit:
        return JSONResponse(
            {"error": {
                "message": (
                    f"Daily character limit exceeded. "
                    f"Used: {daily_used:,} / {key_record.daily_char_limit:,}. "
                    "Resets at midnight UTC."
                ),
                "type": "rate_limit_error",
                "daily_used": daily_used,
                "daily_limit": key_record.daily_char_limit,
            }},
            status_code=429,
        )

    if key_record.monthly_char_limit and (monthly_used + prompt_chars) > key_record.monthly_char_limit:
        return JSONResponse(
            {"error": {
                "message": (
                    f"Monthly character limit exceeded. "
                    f"Used: {monthly_used:,} / {key_record.monthly_char_limit:,}. "
                    "Resets on the 1st of each month UTC."
                ),
                "type": "rate_limit_error",
                "monthly_used": monthly_used,
                "monthly_limit": key_record.monthly_char_limit,
            }},
            status_code=429,
        )

    return None


async def _check_and_fire_alerts(key_id: Optional[str], conn) -> None:
    """Check alert rules and update triggered_at for any that cross their threshold."""
    if not key_id:
        return

    now = datetime.now(timezone.utc)
    today = now.date()
    month_start = today.replace(day=1)

    usage = await conn.fetchrow(
        """
        SELECT
            COALESCE(SUM(total_prompt_chars + total_response_chars)
                FILTER (WHERE date = $2), 0)::bigint AS daily_chars,
            COALESCE(SUM(total_prompt_chars + total_response_chars)
                FILTER (WHERE date >= $3), 0)::bigint AS monthly_chars
        FROM usage_daily
        WHERE key_id = $1::uuid
        """,
        key_id, today, month_start,
    )

    limits = await conn.fetchrow(
        "SELECT daily_char_limit, monthly_char_limit FROM proxy_keys WHERE id = $1::uuid",
        key_id,
    )
    if not limits:
        return

    rules = await conn.fetch(
        """
        SELECT id::text, threshold_pct, limit_type, triggered_at, cooldown_minutes
        FROM alert_rules
        WHERE active = true AND (key_id = $1::uuid OR key_id IS NULL)
        """,
        key_id,
    )

    for rule in rules:
        ltype   = rule["limit_type"]
        limit   = limits["daily_char_limit"]   if ltype == "daily" else limits["monthly_char_limit"]
        current = usage["daily_chars"]          if ltype == "daily" else usage["monthly_chars"]

        if not limit or current < int(limit * rule["threshold_pct"] / 100):
            continue

        triggered_at = rule["triggered_at"]
        cooldown     = rule["cooldown_minutes"] or 60
        if triggered_at and (now - triggered_at).total_seconds() / 60 < cooldown:
            continue

        await conn.execute(
            "UPDATE alert_rules SET triggered_at = now() WHERE id = $1::uuid",
            rule["id"],
        )
        logger.info(
            "Alert fired: rule=%s key=%s %s=%s/%s",
            rule["id"], key_id, ltype, current, limit,
        )


# ---------------------------------------------------------------------------
# Async DB logging — fire-and-forget, never blocks the response
# ---------------------------------------------------------------------------

async def _log_to_db(
    model_requested: str,
    provider_used: str,
    prompt_chars: int,
    prompt_chars_original: int,
    response_chars: int,
    est_prompt_tokens: int,
    est_response_tokens: int,
    est_cost_usd: float,
    status_code: int,
    latency_ms: int,
    error_message: Optional[str],
    client_ip: Optional[str],
    guardrail_actions: int = 0,
    blocked_by_guardrail: bool = False,
    violations: Optional[list[dict]] = None,
    key_id: Optional[str] = None,
) -> None:
    pool = get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            row_id = await conn.fetchval(
                """
                INSERT INTO request_logs (
                    key_id,
                    model_requested, provider_used,
                    prompt_chars, prompt_chars_original, response_chars,
                    est_prompt_tokens, est_response_tokens, est_cost_usd,
                    guardrail_actions, blocked_by_guardrail,
                    status_code, latency_ms, error_message, client_ip
                ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15::inet)
                RETURNING id
                """,
                key_id,
                model_requested, provider_used,
                prompt_chars, prompt_chars_original, response_chars,
                est_prompt_tokens, est_response_tokens, est_cost_usd,
                guardrail_actions, blocked_by_guardrail,
                status_code, latency_ms, error_message, client_ip,
            )

            if violations and row_id:
                for v in violations:
                    await conn.execute(
                        """
                        INSERT INTO guardrail_violations
                            (request_log_id, rule_id, key_id, action_taken,
                             matched_text, match_location, replacement_text)
                        VALUES ($1, $2::uuid, $3::uuid, $4, $5, $6, $7)
                        """,
                        row_id,
                        v["rule_id"],
                        key_id,   # ← was None; now passes the actual key_id
                        v["action_taken"],
                        v["matched_text"],
                        v["match_location"],
                        v.get("replacement_text"),
                    )

            # Upsert into usage_daily for actual backend calls
            if provider_used in _KNOWN_PROVIDERS:
                today_date = datetime.now(timezone.utc).date()
                await conn.execute(
                    """
                    INSERT INTO usage_daily
                        (key_id, provider, date,
                         total_prompt_chars, total_response_chars,
                         total_est_tokens, total_est_cost_usd,
                         request_count, avg_latency_ms)
                    VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, 1, $8)
                    ON CONFLICT (key_id, provider, date) DO UPDATE SET
                        total_prompt_chars   = usage_daily.total_prompt_chars   + EXCLUDED.total_prompt_chars,
                        total_response_chars = usage_daily.total_response_chars + EXCLUDED.total_response_chars,
                        total_est_tokens     = usage_daily.total_est_tokens     + EXCLUDED.total_est_tokens,
                        total_est_cost_usd   = usage_daily.total_est_cost_usd   + EXCLUDED.total_est_cost_usd,
                        request_count        = usage_daily.request_count        + 1,
                        avg_latency_ms       = (
                            COALESCE(usage_daily.avg_latency_ms, 0) * usage_daily.request_count
                            + EXCLUDED.avg_latency_ms
                        ) / (usage_daily.request_count + 1)
                    """,
                    key_id, provider_used, today_date,
                    prompt_chars, response_chars,
                    est_prompt_tokens + est_response_tokens, est_cost_usd,
                    latency_ms,
                )
                # Check and fire alert rules after updating usage
                await _check_and_fire_alerts(key_id, conn)

    except Exception as exc:
        logger.error("DB log failed: %s", exc)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/health")
async def health():
    return {
        "status": "ok",
        "backends": {
            "claude": {"model": CLAUDE_MODEL},
            "gemini": {"model": GEMINI_MODEL},
            "vision": {"model": GITHUB_VISION_MODEL},
        },
        "database": get_pool() is not None,
    }


@router.get("/v1/models")
async def list_models():
    core_models = ["auto", "claude", "gemini", "vision"]
    gemini_models = [m for m in sorted(GEMINI_MODELS.keys()) if m != "gemini"]
    github_models = sorted(GITHUB_MODELS.keys())
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "owned_by": "ai-gateway"}
            for m in core_models + gemini_models + github_models
        ],
    }


@router.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, request: Request):
    t0 = time.time()
    client_ip    = request.client.host if request.client else None
    is_internal  = request.headers.get("X-Gateway-Internal") == "true"
    model        = req.model.lower().strip()

    # ── Auth ────────────────────────────────────────────────────────────────
    key_record = None
    raw_key = _extract_raw_key(request)
    if raw_key:
        key_record = await validate_key(raw_key)
        if key_record is None and REQUIRE_AUTH:
            return JSONResponse(
                {"error": {"message": "Invalid or revoked API key.", "type": "auth_error"}},
                status_code=401,
            )

    if REQUIRE_AUTH and key_record is None and not is_internal:
        return JSONResponse(
            {"error": {"message": "Missing API key. Use Authorization: Bearer <your_proxy_key>",
                        "type": "auth_error"}},
            status_code=401,
        )

    system, prompt, images = _parse_messages(req.messages)
    prompt_chars_original = _prompt_chars(system, prompt)

    # Provider access check (after parsing so we have images list)
    if key_record:
        _check_provider_access(model, images, key_record.allowed_providers)

    # ── Limits check ────────────────────────────────────────────────────────
    if key_record and not is_internal:
        limit_resp = await _check_limits(key_record, prompt_chars_original)
        if limit_resp:
            latency_ms = int((time.time() - t0) * 1000)
            asyncio.create_task(_log_to_db(
                model, model,
                prompt_chars_original, prompt_chars_original, 0,
                0, 0, 0.0,
                429, latency_ms, "Rate limit exceeded",
                client_ip,
                key_id=key_record.id,
            ))
            return limit_resp

    # ── Guardrails ──────────────────────────────────────────────────────────
    guardrail_actions    = 0
    blocked_by_guardrail = False
    violation_dicts: list[dict] = []

    system_clean, prompt_clean, violations, blocked = await guardrails.scan(
        system, prompt, is_internal=is_internal
    )
    guardrail_actions = len(violations)
    violation_dicts   = [v.to_dict() for v in violations]

    if blocked:
        blocked_by_guardrail = True
        latency_ms = int((time.time() - t0) * 1000)
        asyncio.create_task(_log_to_db(
            model, model,
            prompt_chars_original, prompt_chars_original, 0,
            0, 0, 0.0,
            400, latency_ms, "Blocked by guardrail",
            client_ip,
            guardrail_actions=guardrail_actions,
            blocked_by_guardrail=True,
            violations=violation_dicts,
            key_id=key_record.id if key_record else None,
        ))
        return JSONResponse(
            {"error": {"message": "Request blocked by content policy.", "type": "guardrail_error"}},
            status_code=400,
        )

    # Use the (possibly redacted) system + prompt for the backend call
    system = system_clean
    prompt = prompt_clean
    prompt_chars = _prompt_chars(system, prompt)

    # ── Backend routing ─────────────────────────────────────────────────────
    text: str | None = ""
    tool_calls: list[dict] | None = None
    provider_used: str = ""
    real_usage: Optional[dict] = None
    status_code = 200
    error_message: Optional[str] = None

    try:
        if model == "vision" or (model == "auto" and images):
            text, real_usage = await call_vision(system, prompt, images)
            provider_used = "github-vision"
        elif model == "claude":
            sys_inj = ((_tools_system_injection(req.tools) + "\n\n") if req.tools else "") + system
            raw_text = await call_claude(sys_inj.strip(), prompt)
            text, tool_calls = _parse_tool_calls(raw_text)
            provider_used = "claude-cli"
        elif model == "gemini":
            sys_inj = ((_tools_system_injection(req.tools) + "\n\n") if req.tools else "") + system
            raw_text = await call_gemini(sys_inj.strip(), prompt, images)
            text, tool_calls = _parse_tool_calls(raw_text)
            provider_used = "gemini-cli"
        elif model in GEMINI_MODELS:
            gemini_model_id = GEMINI_MODELS[model]
            sys_inj = ((_tools_system_injection(req.tools) + "\n\n") if req.tools else "") + system
            raw_text = await call_gemini(sys_inj.strip(), prompt, images, model=gemini_model_id)
            text, tool_calls = _parse_tool_calls(raw_text)
            provider_used = {
                "gemini-3-flash-preview": "gemini-cli-3flash",
                "gemini-3-pro-preview": "gemini-cli-3pro",
            }.get(model, "gemini-cli")
        elif model == "auto":
            try:
                sys_inj = ((_tools_system_injection(req.tools) + "\n\n") if req.tools else "") + system
                raw_text = await call_claude(sys_inj.strip(), prompt)
                text, tool_calls = _parse_tool_calls(raw_text)
                provider_used = "claude-cli"
            except Exception as e:
                logger.warning("[auto] claude failed (%s) — falling back to gemini", e)
                sys_inj = ((_tools_system_injection(req.tools) + "\n\n") if req.tools else "") + system
                raw_text = await call_gemini(sys_inj.strip(), prompt, images)
                text, tool_calls = _parse_tool_calls(raw_text)
                provider_used = "gemini-cli-fallback"
        elif model in GITHUB_MODELS:
            model_id = GITHUB_MODELS[model]
            raw_msgs = _messages_to_openai(req.messages) if req.tools else None
            text, tool_calls, real_usage = await call_github_model(
                system, prompt, model_id=model_id,
                images=images if images else None,
                tools=req.tools,
                raw_messages=raw_msgs,
            )
            provider_used = f"github-{model}"
        else:
            valid = ', '.join(['auto', 'claude', 'gemini', 'vision'] + sorted([m for m in GEMINI_MODELS.keys() if m != 'gemini']) + sorted(GITHUB_MODELS.keys()))
            raise HTTPException(
                status_code=400,
                detail=f"Unknown model '{model}'. Valid: {valid}",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Backend error: %s", e, exc_info=True)
        status_code = 502
        error_message = str(e)
        latency_ms = int((time.time() - t0) * 1000)
        asyncio.create_task(_log_to_db(
            model, provider_used or model,
            prompt_chars, prompt_chars_original, 0,
            0, 0, 0.0,
            status_code, latency_ms, error_message, client_ip,
            guardrail_actions=guardrail_actions,
            blocked_by_guardrail=blocked_by_guardrail,
            violations=violation_dicts,
            key_id=key_record.id if key_record else None,
        ))
        raise HTTPException(status_code=502, detail=str(e))

    response_chars = len(text or "")
    est_pt, est_ct, est_cost = _compute_cost(provider_used, prompt_chars, response_chars, real_usage)
    latency_ms = int((time.time() - t0) * 1000)

    asyncio.create_task(_log_to_db(
        model, provider_used,
        prompt_chars, prompt_chars_original, response_chars,
        est_pt, est_ct, est_cost,
        status_code, latency_ms, None, client_ip,
        guardrail_actions=guardrail_actions,
        blocked_by_guardrail=blocked_by_guardrail,
        violations=violation_dicts,
        key_id=key_record.id if key_record else None,
    ))

    if req.stream:
        cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        chunks = (
            _sse_tool_call_chunks(cmpl_id, model, tool_calls)
            if tool_calls
            else _sse_chunks(cmpl_id, model, text or "")
        )

        async def _generate():
            for chunk in chunks:
                yield chunk

        return StreamingResponse(
            _generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return JSONResponse(_build_response(model, text, provider_used, real_usage, tool_calls))
