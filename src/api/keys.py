"""Proxy key management API — CRUD for proxy_keys table."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.auth import generate_key, invalidate_key_cache
from src.db.pool import get_pool

logger = logging.getLogger(__name__)
router = APIRouter()

_VALID_PROVIDERS = {"claude", "gemini", "vision"}
_VALID_ROLES     = {"admin", "user"}


def _no_db() -> JSONResponse:
    return JSONResponse({"error": "Database not configured"}, status_code=503)


def _serialize(rows) -> list[dict]:
    result = []
    for r in rows:
        d = dict(r)
        for k, v in d.items():
            if isinstance(v, datetime):
                d[k] = v.isoformat()
            elif isinstance(v, UUID):
                d[k] = str(v)
        result.append(d)
    return result


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class KeyCreate(BaseModel):
    name: str
    role: str = "user"
    allowed_providers: list[str] = ["claude", "gemini", "vision"]
    daily_char_limit: Optional[int] = None
    monthly_char_limit: Optional[int] = None
    expires_at: Optional[str] = None
    claude_account_id: Optional[str] = None      # ← add this


class KeyUpdate(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    allowed_providers: Optional[list[str]] = None
    daily_char_limit: Optional[int] = None
    monthly_char_limit: Optional[int] = None
    active: Optional[bool] = None
    expires_at: Optional[str] = None
    claude_account_id: Optional[str] = None      # ← add this (None = no change, "" = unbind)


# ---------------------------------------------------------------------------
# List keys
# ---------------------------------------------------------------------------

@router.get("/keys")
async def list_keys():
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                pk.id::text,
                pk.name,
                pk.key_prefix,
                pk.role,
                pk.allowed_providers,
                pk.daily_char_limit,
                pk.monthly_char_limit,
                pk.active,
                pk.expires_at,
                pk.created_at,
                pk.updated_at,
                pk.claude_account_id::text,
                COUNT(rl.id)                                                            AS requests_today,
                COALESCE(SUM(rl.prompt_chars + rl.response_chars)
                    FILTER (WHERE rl.created_at >= date_trunc('day',   now())), 0)      AS chars_today,
                COALESCE(SUM(rl.prompt_chars + rl.response_chars)
                    FILTER (WHERE rl.created_at >= date_trunc('month', now())), 0)      AS chars_month
            FROM proxy_keys pk
            LEFT JOIN request_logs rl ON rl.key_id = pk.id
            GROUP BY pk.id
            ORDER BY pk.created_at ASC
            """,
        )
    return _serialize(rows)


# ---------------------------------------------------------------------------
# Create key
# ---------------------------------------------------------------------------

@router.post("/keys", status_code=201)
async def create_key(body: KeyCreate):
    pool = get_pool()
    if not pool:
        return _no_db()

    _validate_key_body(body.role, body.allowed_providers)

    raw_key, key_hash, key_prefix = generate_key(body.role)
    expires_at = datetime.fromisoformat(body.expires_at) if body.expires_at else None

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO proxy_keys
                (name, key_hash, key_prefix, role, allowed_providers,
                 daily_char_limit, monthly_char_limit, expires_at, claude_account_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            RETURNING id::text, name, key_prefix, role, allowed_providers,
                      daily_char_limit, monthly_char_limit, active,
                      expires_at, created_at, updated_at, claude_account_id::text
            """,
            body.name, key_hash, key_prefix, body.role,
            body.allowed_providers,
            body.daily_char_limit, body.monthly_char_limit, expires_at,
            body.claude_account_id or None,
        )

    result = _serialize([row])[0]
    result["key"] = raw_key   # shown once — never stored in plain text
    return result


# ---------------------------------------------------------------------------
# Update key
# ---------------------------------------------------------------------------

@router.patch("/keys/{key_id}")
async def update_key(key_id: str, body: KeyUpdate):
    pool = get_pool()
    if not pool:
        return _no_db()

    updates: list[str] = []
    params: list = []
    i = 1

    def add(col: str, val):
        nonlocal i
        updates.append(f"{col} = ${i}")
        params.append(val)
        i += 1

    if body.name              is not None: add("name",               body.name)
    if body.role              is not None:
        if body.role not in _VALID_ROLES:
            raise HTTPException(400, f"role must be one of {sorted(_VALID_ROLES)}")
        add("role", body.role)
    if body.allowed_providers is not None:
        bad = set(body.allowed_providers) - _VALID_PROVIDERS
        if bad:
            raise HTTPException(400, f"Invalid providers: {sorted(bad)}")
        add("allowed_providers", body.allowed_providers)
    if body.daily_char_limit  is not None: add("daily_char_limit",  body.daily_char_limit)
    if body.monthly_char_limit is not None: add("monthly_char_limit", body.monthly_char_limit)
    if body.active            is not None: add("active",             body.active)
    if body.expires_at        is not None: add("expires_at",         datetime.fromisoformat(body.expires_at))
    if body.claude_account_id is not None:
        # Empty string means unbind; any other value sets the account
        add("claude_account_id", body.claude_account_id if body.claude_account_id else None)

    if not updates:
        raise HTTPException(400, "No fields to update")

    add("updated_at", datetime.now(timezone.utc))
    params.append(key_id)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE proxy_keys SET {', '.join(updates)}
            WHERE id = ${i}::uuid
            RETURNING id::text, name, key_prefix, role, allowed_providers,
                      daily_char_limit, monthly_char_limit, active,
                      expires_at, created_at, updated_at, claude_account_id::text
            """,
            *params,
        )

    if not row:
        raise HTTPException(404, "Key not found")

    invalidate_key_cache()
    return _serialize([row])[0]


# ---------------------------------------------------------------------------
# Delete key
# ---------------------------------------------------------------------------

@router.delete("/keys/{key_id}", status_code=204)
async def delete_key(key_id: str):
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        async with conn.transaction():
            # Preserve audit logs — nullify the key reference rather than cascade-delete
            await conn.execute(
                "UPDATE request_logs SET key_id = NULL WHERE key_id = $1::uuid", key_id)
            await conn.execute(
                "UPDATE guardrail_violations SET key_id = NULL WHERE key_id = $1::uuid", key_id)
            # Remove dependent rows that are meaningless without the key
            await conn.execute(
                "DELETE FROM usage_daily WHERE key_id = $1::uuid", key_id)
            await conn.execute(
                "DELETE FROM alert_rules WHERE key_id = $1::uuid", key_id)
            result = await conn.execute(
                "DELETE FROM proxy_keys WHERE id = $1::uuid", key_id)

    if result == "DELETE 0":
        raise HTTPException(404, "Key not found")

    invalidate_key_cache()


# ---------------------------------------------------------------------------
# Regenerate key value (new secret, same metadata)
# ---------------------------------------------------------------------------

@router.post("/keys/{key_id}/regenerate")
async def regenerate_key(key_id: str):
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT role FROM proxy_keys WHERE id = $1::uuid",
            key_id,
        )
        if not existing:
            raise HTTPException(404, "Key not found")

        raw_key, key_hash, key_prefix = generate_key(existing["role"])

        row = await conn.fetchrow(
            """
            UPDATE proxy_keys
            SET key_hash = $1, key_prefix = $2, updated_at = now()
            WHERE id = $3::uuid
            RETURNING id::text, name, key_prefix, role, allowed_providers,
                      daily_char_limit, monthly_char_limit, active,
                      expires_at, created_at, updated_at
            """,
            key_hash, key_prefix, key_id,
        )

    invalidate_key_cache()
    result = _serialize([row])[0]
    result["key"] = raw_key   # shown once
    return result


# ---------------------------------------------------------------------------
# Validation helper
# ---------------------------------------------------------------------------

def _validate_key_body(role: str, providers: list[str]) -> None:
    if role not in _VALID_ROLES:
        raise HTTPException(400, f"role must be one of {sorted(_VALID_ROLES)}")
    bad = set(providers) - _VALID_PROVIDERS
    if bad:
        raise HTTPException(400, f"Invalid providers: {sorted(bad)}. Valid: {sorted(_VALID_PROVIDERS)}")
    if not providers:
        raise HTTPException(400, "allowed_providers must not be empty")
