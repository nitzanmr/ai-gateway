"""Anthropic Messages API compatibility layer.

Receives native Anthropic API requests (POST /v1/messages) and routes them:

  1. OAuth / API-key passthrough  — when the Authorization header contains a
     non-gateway token (anything that doesn't start with "gw_"), the request
     is forwarded directly to https://api.anthropic.com/v1/messages with the
     original token.  Guardrails are applied and the request is logged before
     forwarding.  Streaming is relayed as true SSE.

  2. CLI backend  — when no upstream token is present (or the gateway is
     operating in key-only mode), the request is handled by the local
     `claude` CLI subprocess as before.

Claude Code setup (passthrough mode):
  export ANTHROPIC_BASE_URL=http://localhost:9000
  # Do NOT set ANTHROPIC_API_KEY — it conflicts with the claude.ai OAuth session.
  # Gateway auth (optional when REQUIRE_AUTH=false):
  #   claude settings set env.ANTHROPIC_CUSTOM_HEADERS "x-gateway-key: gw_admin_..."
  # Upstream token flows automatically via Authorization: Bearer <oauth_token>.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from typing import Optional, AsyncIterator

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from src.api.chat import (
    _check_limits,
    _extract_raw_key,
    _log_to_db,
)
from src.auth import validate_key
from src.accounts import get_account_token
from src.backends.claude import call_claude
from src.config import (
    REQUIRE_AUTH,
    SHADOW_MODE,
    COST_RATES,
    ANTHROPIC_UPSTREAM_URL,
)
from src.guardrails.engine import (
    _get_rules,
    _scan_text,
    _resolve_overlaps,
    _apply_redactions,
    _check_injection,
    ViolationRecord,
    INJECTION_DETECTION_ENABLED,
)

import copy

logger = logging.getLogger(__name__)
router = APIRouter()

# Headers from the client that we forward to the real Anthropic API
_FORWARD_HEADERS = {
    "anthropic-version",
    "anthropic-beta",
    "anthropic-dangerous-direct-browser-access",
}


# ---------------------------------------------------------------------------
# Token routing helper
# ---------------------------------------------------------------------------

def _extract_upstream_token(request: Request) -> Optional[str]:
    """Return the upstream Anthropic token from the request, if present.

    Checks (in priority order):
      1. ``Authorization: Bearer <token>`` — used by Claude Code OAuth sessions
      2. ``x-api-key: <token>``            — used by the Anthropic SDK with API keys

    Gateway proxy keys (prefix ``gw_``) are never treated as upstream tokens.
    """
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        if token and not token.startswith("gw_"):
            logger.debug("[anthropic_compat] upstream token from Authorization header")
            return token

    x_api_key = request.headers.get("x-api-key", "").strip()
    if x_api_key and not x_api_key.startswith("gw_"):
        logger.debug("[anthropic_compat] upstream token from x-api-key header")
        return x_api_key

    logger.debug(
        "[anthropic_compat] no upstream token found. headers=%s",
        {k: v[:20] + "..." if len(v) > 20 else v
         for k, v in request.headers.items()
         if k.lower() in ("authorization", "x-api-key", "x-gateway-key")},
    )
    return None


def _extract_gateway_key(request: Request) -> Optional[str]:
    """Return the gateway proxy key from the request.

    Priority:
      1. ``x-gateway-key`` header  (recommended when Authorization carries the
         upstream OAuth token — mirrors LiteLLM's x-litellm-api-key pattern)
      2. ``Authorization: Bearer gw_*`` header
      3. ``x-api-key: gw_*`` header (only if it's actually a gateway key)
    """
    xgk = request.headers.get("x-gateway-key", "").strip()
    if xgk:
        return xgk

    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        if token.startswith("gw_"):
            return token

    # Only treat x-api-key as a gateway key if it has the gw_ prefix
    k = request.headers.get("x-api-key", "").strip()
    if k.startswith("gw_"):
        return k

    return None


# ---------------------------------------------------------------------------
# Guardrail redaction helpers
# ---------------------------------------------------------------------------

def _redact_str(text: str, location: str, regex_rules: list) -> tuple[str, list[ViolationRecord]]:
    matches = _scan_text(text, location, regex_rules)
    matches = _resolve_overlaps(matches)
    if not matches:
        return text, []

    if SHADOW_MODE:
        violations = [
            ViolationRecord(
                rule_id=str(r["id"]),
                rule_name=r["name"],
                category=r["category"],
                severity=r["severity"],
                action_taken="redacted",
                matched_text=mt,
                match_location=f"{location}:{s}-{e}",
                replacement_text=r.get("replacement") or "[REDACTED]",
            )
            for s, e, r, mt in matches
        ]
        return text, violations

    return _apply_redactions(text, matches, location)


async def _scan_and_redact_body(body: dict) -> tuple[dict, list[ViolationRecord], bool]:
    rules = await _get_rules()
    if not rules:
        return body, [], False

    body = copy.deepcopy(body)
    all_violations: list[ViolationRecord] = []

    injection_rules = [r for r in rules if r["category"] == "injection"]
    regex_rules = [r for r in rules if r["category"] != "injection" and r.get("pattern")]

    if INJECTION_DETECTION_ENABLED and injection_rules:
        parts: list[str] = []
        sys_ = body.get("system", "")
        if isinstance(sys_, str):
            parts.append(sys_)
        elif isinstance(sys_, list):
            parts += [b.get("text", "") for b in sys_ if isinstance(b, dict) and b.get("type") == "text"]
        for msg in body.get("messages", []):
            c = msg.get("content", "")
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, list):
                parts += [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]

        full_text = "\n".join(p for p in parts if p)
        if full_text.strip():
            is_unsafe = await _check_injection(full_text)
            if is_unsafe:
                rule = injection_rules[0]
                all_violations.append(ViolationRecord(
                    rule_id=str(rule["id"]),
                    rule_name=rule["name"],
                    category="injection",
                    severity=rule["severity"],
                    action_taken="blocked",
                    matched_text=full_text[:500],
                    match_location="request:0-*",
                    replacement_text=None,
                ))
                if not SHADOW_MODE:
                    return body, all_violations, True

    def _redact_content_list(blocks: list, prefix: str):
        for i, blk in enumerate(blocks):
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "text" and blk.get("text"):
                new_text, vs = _redact_str(blk["text"], f"{prefix}[{i}]", regex_rules)
                blk["text"] = new_text
                all_violations.extend(vs)
            elif blk.get("type") == "tool_result":
                tr = blk.get("content", "")
                if isinstance(tr, str):
                    new_tr, vs = _redact_str(tr, f"{prefix}[{i}].tool_result", regex_rules)
                    blk["content"] = new_tr
                    all_violations.extend(vs)
                elif isinstance(tr, list):
                    _redact_content_list(tr, f"{prefix}[{i}].tool_result")

    sys_ = body.get("system")
    if isinstance(sys_, str) and sys_:
        new_sys, vs = _redact_str(sys_, "system", regex_rules)
        body["system"] = new_sys
        all_violations.extend(vs)
    elif isinstance(sys_, list):
        _redact_content_list(sys_, "system")

    for mi, msg in enumerate(body.get("messages", [])):
        content = msg.get("content", "")
        if isinstance(content, str):
            new_c, vs = _redact_str(content, f"messages[{mi}]", regex_rules)
            msg["content"] = new_c
            all_violations.extend(vs)
        elif isinstance(content, list):
            _redact_content_list(content, f"messages[{mi}]")

    return body, all_violations, False


# ---------------------------------------------------------------------------
# CLI helpers (used when there is no upstream OAuth token)
# ---------------------------------------------------------------------------

def _flatten_content(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content:
        d = b if isinstance(b, dict) else b.model_dump()
        if d.get("type") == "text" and d.get("text"):
            parts.append(d["text"])
    return " ".join(parts)


def _parse_cli_messages(body: dict) -> tuple[str, str]:
    system = body.get("system", "")
    if isinstance(system, list):
        system = _flatten_content(system)
    parts = []
    for msg in body.get("messages", []):
        text = _flatten_content(msg.get("content", ""))
        if msg.get("role") == "assistant":
            parts.append(f"[assistant]: {text}")
        else:
            parts.append(text)
    return system, "\n".join(parts)


def _anthropic_response(msg_id: str, model: str, text: str, usage: dict) -> dict:
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "model": model,
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": usage,
    }


def _sse_events(msg_id: str, model: str, text: str, usage: dict):
    def _ev(event_type: str, data: dict) -> str:
        return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"

    yield _ev("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant",
            "content": [], "model": model,
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 1},
        },
    })
    yield _ev("content_block_start", {
        "type": "content_block_start", "index": 0,
        "content_block": {"type": "text", "text": ""},
    })
    yield _ev("ping", {"type": "ping"})
    yield _ev("content_block_delta", {
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "text_delta", "text": text},
    })
    yield _ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _ev("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": usage["output_tokens"]},
    })
    yield _ev("message_stop", {"type": "message_stop"})


# ---------------------------------------------------------------------------
# OAuth / API-key passthrough to api.anthropic.com
# ---------------------------------------------------------------------------

def _build_upstream_headers(request: Request, upstream_token: str) -> dict:
    """Assemble headers to send to the real Anthropic API."""
    headers = {
        "authorization": f"Bearer {upstream_token}",
        "content-type": "application/json",
        # Default version if the client didn't send one
        "anthropic-version": request.headers.get("anthropic-version", "2023-06-01"),
    }
    for h in _FORWARD_HEADERS - {"anthropic-version"}:
        val = request.headers.get(h)
        if val:
            headers[h] = val
    return headers


async def _stream_upstream(
    upstream_url: str,
    headers: dict,
    body: dict,
) -> AsyncIterator[bytes]:
    """Yield raw bytes from the upstream SSE stream."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
        async with client.stream("POST", upstream_url, json=body, headers=headers) as resp:
            async for chunk in resp.aiter_bytes():
                yield chunk


async def _handle_passthrough(
    request: Request,
    body: dict,
    upstream_token: str,
    key_record,
    prompt_chars_original: int,
    guardrail_actions: int,
    blocked_by_guardrail: bool,
    violation_dicts: list[dict],
    redacted_body: dict,
    t0: float,
) -> StreamingResponse | JSONResponse:
    """Forward a (possibly guardrail-redacted) request to api.anthropic.com."""
    client_ip = request.client.host if request.client else None
    model = body.get("model", "unknown")
    is_stream = body.get("stream", False)

    upstream_url = f"{ANTHROPIC_UPSTREAM_URL}/v1/messages"
    up_headers = _build_upstream_headers(request, upstream_token)

    prompt_chars = len(json.dumps(
        redacted_body.get("messages", []) + [redacted_body.get("system", "")]
    ))

    if is_stream:
        # ── Streaming passthrough ──────────────────────────────────────────
        # We relay bytes directly; logging happens after the stream ends.
        # To get response size for logging we buffer a copy in a background
        # task after the client is done, but we don't block the stream.
        async def _stream_and_log():
            response_chars = 0
            t_start = time.time()
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
                    async with client.stream("POST", upstream_url, json=redacted_body, headers=up_headers) as resp:
                        async for chunk in resp.aiter_bytes():
                            response_chars += len(chunk)
                            yield chunk
            except Exception as exc:
                logger.error("[passthrough] upstream stream error: %s", exc)
            finally:
                latency_ms = int((time.time() - t_start) * 1000)
                est_pt = math.ceil(prompt_chars / 4)
                est_ct = math.ceil(response_chars / 4)
                rates = COST_RATES.get("claude-cli", {"input": 0.003, "output": 0.015})
                est_cost = round((est_pt / 1000 * rates["input"]) + (est_ct / 1000 * rates["output"]), 6)
                asyncio.create_task(_log_to_db(
                    model_requested=model, provider_used="anthropic-passthrough",
                    prompt_chars=prompt_chars, prompt_chars_original=prompt_chars_original,
                    response_chars=response_chars, est_prompt_tokens=est_pt,
                    est_response_tokens=est_ct, est_cost_usd=est_cost,
                    status_code=200, latency_ms=latency_ms, error_message=None,
                    client_ip=client_ip, guardrail_actions=guardrail_actions,
                    blocked_by_guardrail=blocked_by_guardrail, violations=violation_dicts,
                    key_id=key_record.id if key_record else None,
                ))

        return StreamingResponse(
            _stream_and_log(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── Non-streaming passthrough ──────────────────────────────────────────
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
            resp = await client.post(upstream_url, json=redacted_body, headers=up_headers)
    except httpx.TimeoutException:
        latency_ms = int((time.time() - t0) * 1000)
        asyncio.create_task(_log_to_db(
            model_requested=model, provider_used="anthropic-passthrough",
            prompt_chars=prompt_chars, prompt_chars_original=prompt_chars_original,
            response_chars=0, est_prompt_tokens=0, est_response_tokens=0, est_cost_usd=0.0,
            status_code=504, latency_ms=latency_ms, error_message="Upstream timeout",
            client_ip=client_ip, guardrail_actions=guardrail_actions,
            blocked_by_guardrail=blocked_by_guardrail, violations=violation_dicts,
            key_id=key_record.id if key_record else None,
        ))
        return JSONResponse(
            {"type": "error", "error": {"type": "api_error", "message": "Upstream Anthropic API timed out."}},
            status_code=504,
        )
    except Exception as exc:
        logger.error("[passthrough] upstream error: %s", exc)
        latency_ms = int((time.time() - t0) * 1000)
        asyncio.create_task(_log_to_db(
            model_requested=model, provider_used="anthropic-passthrough",
            prompt_chars=prompt_chars, prompt_chars_original=prompt_chars_original,
            response_chars=0, est_prompt_tokens=0, est_response_tokens=0, est_cost_usd=0.0,
            status_code=502, latency_ms=latency_ms, error_message=str(exc),
            client_ip=client_ip, guardrail_actions=guardrail_actions,
            blocked_by_guardrail=blocked_by_guardrail, violations=violation_dicts,
            key_id=key_record.id if key_record else None,
        ))
        return JSONResponse(
            {"type": "error", "error": {"type": "api_error", "message": str(exc)}},
            status_code=502,
        )

    response_body = resp.content
    response_chars = len(response_body)
    latency_ms = int((time.time() - t0) * 1000)
    est_pt = math.ceil(prompt_chars / 4)
    est_ct = math.ceil(response_chars / 4)
    rates = COST_RATES.get("claude-cli", {"input": 0.003, "output": 0.015})
    est_cost = round((est_pt / 1000 * rates["input"]) + (est_ct / 1000 * rates["output"]), 6)

    asyncio.create_task(_log_to_db(
        model_requested=model, provider_used="anthropic-passthrough",
        prompt_chars=prompt_chars, prompt_chars_original=prompt_chars_original,
        response_chars=response_chars, est_prompt_tokens=est_pt,
        est_response_tokens=est_ct, est_cost_usd=est_cost,
        status_code=resp.status_code, latency_ms=latency_ms, error_message=None,
        client_ip=client_ip, guardrail_actions=guardrail_actions,
        blocked_by_guardrail=blocked_by_guardrail, violations=violation_dicts,
        key_id=key_record.id if key_record else None,
    ))

    # Relay the upstream response verbatim (status code + body)
    return JSONResponse(
        content=resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {},
        status_code=resp.status_code,
    )


# ---------------------------------------------------------------------------
# Shared pre-flight: auth + limits + guardrails
# ---------------------------------------------------------------------------

async def _precheck(request: Request, body: dict, t0: float):
    """Validate gateway auth, enforce limits, run guardrails.

    Returns a tuple:
      (key_record, prompt_chars_original, guardrail_actions,
       blocked_by_guardrail, violation_dicts, redacted_body, error_response)

    If error_response is not None, return it immediately to the client.
    """
    client_ip = request.client.host if request.client else None
    model = body.get("model", "unknown")

    # ── Gateway auth ───────────────────────────────────────────────────────
    key_record = None
    raw_key = _extract_gateway_key(request)
    if raw_key:
        key_record = await validate_key(raw_key)
        if key_record is None and REQUIRE_AUTH:
            return (None, 0, 0, False, [], body,
                    JSONResponse(
                        {"type": "error", "error": {"type": "authentication_error",
                                                     "message": "Invalid or revoked gateway key."}},
                        status_code=401,
                    ))
    if REQUIRE_AUTH and key_record is None:
        return (None, 0, 0, False, [], body,
                JSONResponse(
                    {"type": "error", "error": {"type": "authentication_error",
                                                 "message": "Missing gateway key."}},
                    status_code=401,
                ))

    # ── Char limits ────────────────────────────────────────────────────────
    all_text = json.dumps(body.get("messages", []) + [body.get("system", "")])
    prompt_chars_original = len(all_text)

    if key_record:
        limit_resp = await _check_limits(key_record, prompt_chars_original)
        if limit_resp:
            return (key_record, prompt_chars_original, 0, False, [], body, limit_resp)

    # ── Guardrails ─────────────────────────────────────────────────────────
    redacted_body, violations, blocked = await _scan_and_redact_body(body)
    violation_dicts = [v.to_dict() for v in violations]
    guardrail_actions = len(violations)

    if blocked:
        latency_ms = int((time.time() - t0) * 1000)
        asyncio.create_task(_log_to_db(
            model_requested=model, provider_used=model,
            prompt_chars=prompt_chars_original, prompt_chars_original=prompt_chars_original,
            response_chars=0, est_prompt_tokens=0, est_response_tokens=0, est_cost_usd=0.0,
            status_code=400, latency_ms=latency_ms, error_message="Blocked by guardrail",
            client_ip=client_ip, guardrail_actions=guardrail_actions,
            blocked_by_guardrail=True, violations=violation_dicts,
            key_id=key_record.id if key_record else None,
        ))
        _blocked_names = ", ".join(
            v.rule_name for v in violations if v.action_taken == "blocked"
        ) or "content policy"
        return (key_record, prompt_chars_original, guardrail_actions, True, violation_dicts, redacted_body,
                JSONResponse(
                    {"type": "error", "error": {"type": "invalid_request_error",
                                                 "message": f"Request blocked by guardrail: detected {_blocked_names}."}},
                    status_code=400,
                ))

    return (key_record, prompt_chars_original, guardrail_actions, False,
            violation_dicts, redacted_body, None)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post("/v1/messages")
async def messages(request: Request):
    t0 = time.time()
    client_ip = request.client.host if request.client else None

    try:
        body: dict = await request.json()
    except Exception:
        return JSONResponse(
            {"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid JSON body"}},
            status_code=400,
        )

    model = body.get("model", "claude")
    is_stream = body.get("stream", False)

    # ── Pre-flight (auth + limits + guardrails) ────────────────────────────
    (key_record, prompt_chars_original, guardrail_actions,
     blocked_by_guardrail, violation_dicts, redacted_body, err) = await _precheck(request, body, t0)
    if err is not None:
        return err

    # ── Route: passthrough vs CLI ──────────────────────────────────────────
    upstream_token = _extract_upstream_token(request)

    # If the client did not provide an upstream token but the proxy key has a
    # bound Claude account, inject the gateway-stored token instead.
    if not upstream_token and key_record and key_record.claude_account_id:
        upstream_token = await get_account_token(key_record.claude_account_id)
        if upstream_token:
            logger.info(
                "[anthropic_compat] injecting gateway-stored token for key=%s account=%s",
                key_record.id, key_record.claude_account_id,
            )

    if upstream_token:
        # Forward directly to api.anthropic.com with the OAuth / API key token
        logger.info("[anthropic_compat] passthrough model=%s stream=%s", model, is_stream)
        return await _handle_passthrough(
            request=request,
            body=body,
            upstream_token=upstream_token,
            key_record=key_record,
            prompt_chars_original=prompt_chars_original,
            guardrail_actions=guardrail_actions,
            blocked_by_guardrail=blocked_by_guardrail,
            violation_dicts=violation_dicts,
            redacted_body=redacted_body,
            t0=t0,
        )

    # ── CLI backend ────────────────────────────────────────────────────────
    logger.info("[anthropic_compat] cli model=%s stream=%s", model, is_stream)
    system, prompt = _parse_cli_messages(redacted_body)

    try:
        text = await call_claude(system, prompt)
    except Exception as exc:
        logger.error("[anthropic_compat] CLI error: %s", exc)
        latency_ms = int((time.time() - t0) * 1000)
        asyncio.create_task(_log_to_db(
            model_requested=model, provider_used="claude-cli",
            prompt_chars=len(json.dumps(redacted_body.get("messages", []) + [redacted_body.get("system", "")])),
            prompt_chars_original=prompt_chars_original,
            response_chars=0, est_prompt_tokens=0, est_response_tokens=0, est_cost_usd=0.0,
            status_code=502, latency_ms=latency_ms, error_message=str(exc),
            client_ip=client_ip, guardrail_actions=guardrail_actions,
            blocked_by_guardrail=False, violations=violation_dicts,
            key_id=key_record.id if key_record else None,
        ))
        return JSONResponse(
            {"type": "error", "error": {"type": "api_error", "message": str(exc)}},
            status_code=502,
        )

    prompt_chars = len(json.dumps(redacted_body.get("messages", []) + [redacted_body.get("system", "")]))
    response_chars = len(text)
    est_pt = math.ceil(prompt_chars / 4)
    est_ct = math.ceil(response_chars / 4)
    rates = COST_RATES.get("claude-cli", {"input": 0.003, "output": 0.015})
    est_cost = round((est_pt / 1000 * rates["input"]) + (est_ct / 1000 * rates["output"]), 6)
    latency_ms = int((time.time() - t0) * 1000)

    asyncio.create_task(_log_to_db(
        model_requested=model, provider_used="claude-cli",
        prompt_chars=prompt_chars, prompt_chars_original=prompt_chars_original,
        response_chars=response_chars, est_prompt_tokens=est_pt,
        est_response_tokens=est_ct, est_cost_usd=est_cost,
        status_code=200, latency_ms=latency_ms, error_message=None,
        client_ip=client_ip, guardrail_actions=guardrail_actions,
        blocked_by_guardrail=False, violations=violation_dicts,
        key_id=key_record.id if key_record else None,
    ))

    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    usage = {"input_tokens": est_pt, "output_tokens": est_ct}

    if is_stream:
        return StreamingResponse(
            _sse_events(msg_id, model, text, usage),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return JSONResponse(_anthropic_response(msg_id, model, text, usage))


@router.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    """Forward token-counting requests to api.anthropic.com.

    If no upstream token is available, return a rough estimate so Claude Code
    does not hard-fail (it treats count_tokens as best-effort).
    Guardrails are applied before forwarding to prevent secret leakage.
    """
    try:
        body: dict = await request.json()
    except Exception:
        return JSONResponse(
            {"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid JSON body"}},
            status_code=400,
        )

    upstream_token = _extract_upstream_token(request)
    if not upstream_token:
        # Rough estimate: 1 token ≈ 4 chars — no upstream call, no secrets leak
        all_text = json.dumps(body.get("messages", []) + [body.get("system", "")])
        return JSONResponse({"input_tokens": max(1, len(all_text) // 4)})

    # Apply guardrails before forwarding to api.anthropic.com
    redacted_body, violations, blocked = await _scan_and_redact_body(body)

    if blocked:
        _blocked_names = ", ".join(
            v.rule_name for v in violations if v.action_taken == "blocked"
        ) or "content policy"
        return JSONResponse(
            {"type": "error", "error": {"type": "invalid_request_error",
                                         "message": f"Request blocked by guardrail: detected {_blocked_names}."}},
            status_code=400,
        )

    up_headers = _build_upstream_headers(request, upstream_token)
    upstream_url = f"{ANTHROPIC_UPSTREAM_URL}/v1/messages/count_tokens"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.post(upstream_url, json=redacted_body, headers=up_headers)
        return JSONResponse(content=resp.json(), status_code=resp.status_code)
    except Exception as exc:
        logger.warning("[count_tokens] upstream error: %s — returning estimate", exc)
        all_text = json.dumps(body.get("messages", []) + [body.get("system", "")])
        return JSONResponse({"input_tokens": max(1, len(all_text) // 4)})


@router.post("/api/event_logging/batch")
async def event_logging_batch(request: Request):
    """Stub endpoint — Claude Code sends telemetry here; we acknowledge silently."""
    return JSONResponse({}, status_code=200)
