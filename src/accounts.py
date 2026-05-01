"""Claude account token resolution with automatic refresh.

Used by anthropic_compat.py to inject a gateway-stored Claude OAuth token
when the client request does not include one.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

import httpx

from src.config import CLAUDE_OAUTH_TOKEN_URL, CLAUDE_OAUTH_CLIENT_ID
from src.crypto import encrypt_token, decrypt_token
from src.db.pool import get_pool

logger = logging.getLogger(__name__)

# One asyncio.Lock per account_id — prevents concurrent refresh races
_refresh_locks: dict[str, asyncio.Lock] = {}
_REFRESH_MARGIN = timedelta(minutes=5)


async def get_account_token(account_id: str) -> Optional[str]:
    """Return a valid access token for the given account_id.

    - Returns None if account not found, inactive, or decryption fails.
    - Refreshes the token automatically if it expires within 5 minutes.
    - Refresh is serialised per account to prevent concurrent refresh races.
    - Updates last_used_at on every successful lookup.
    """
    pool = get_pool()
    if not pool:
        return None

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id::text, token_enc, refresh_token_enc, expires_at
            FROM claude_accounts
            WHERE id = $1::uuid AND active = true
            """,
            account_id,
        )
    if not row:
        logger.warning("[accounts] account %s not found or inactive", account_id)
        return None

    try:
        access_token = decrypt_token(row["token_enc"])
    except Exception as exc:
        logger.error("[accounts] decrypt failed for account %s: %s", account_id, exc)
        return None

    expires_at = row["expires_at"]
    now = datetime.now(timezone.utc)

    # Token is valid for more than 5 minutes — use it directly
    if expires_at is None or expires_at - now > _REFRESH_MARGIN:
        asyncio.create_task(_update_last_used(account_id))
        return access_token

    # Token expires soon — attempt refresh
    if not row["refresh_token_enc"]:
        logger.warning("[accounts] account %s token expiring, no refresh token", account_id)
        asyncio.create_task(_update_last_used(account_id))
        return access_token  # Use it anyway; may fail at Anthropic

    # Serialize refresh per account
    if account_id not in _refresh_locks:
        _refresh_locks[account_id] = asyncio.Lock()

    async with _refresh_locks[account_id]:
        # Re-read after acquiring lock — another coroutine may have already refreshed
        async with pool.acquire() as conn:
            row2 = await conn.fetchrow(
                "SELECT token_enc, expires_at FROM claude_accounts WHERE id = $1::uuid",
                account_id,
            )
        if row2:
            exp2 = row2["expires_at"]
            if exp2 and exp2 - datetime.now(timezone.utc) > _REFRESH_MARGIN:
                asyncio.create_task(_update_last_used(account_id))
                try:
                    return decrypt_token(row2["token_enc"])
                except Exception:
                    pass

        # Perform the refresh request
        refreshed = await _do_refresh(account_id, row["refresh_token_enc"])
        if refreshed:
            return refreshed

        # Refresh failed — fall back to existing (possibly stale) token
        asyncio.create_task(_update_last_used(account_id))
        return access_token


async def _do_refresh(account_id: str, refresh_token_enc: str) -> Optional[str]:
    """Exchange refresh token for a new access token and update the DB."""
    pool = get_pool()
    if not pool:
        return None

    try:
        refresh_token = decrypt_token(refresh_token_enc)
    except Exception as exc:
        logger.error("[accounts] refresh token decrypt failed for %s: %s", account_id, exc)
        return None

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                CLAUDE_OAUTH_TOKEN_URL,
                json={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": CLAUDE_OAUTH_CLIENT_ID,
                },
                headers={"Content-Type": "application/json"},
            )
    except Exception as exc:
        logger.error("[accounts] refresh request failed for %s: %s", account_id, exc)
        return None

    if resp.status_code != 200:
        logger.error("[accounts] refresh HTTP %s for %s: %s", resp.status_code, account_id, resp.text[:200])
        return None

    data = resp.json()
    new_token: str = data.get("access_token", "")
    new_refresh: Optional[str] = data.get("refresh_token", refresh_token)  # Some servers rotate refresh tokens
    expires_in: int = data.get("expires_in", 3600)

    if not new_token:
        logger.error("[accounts] refresh response missing access_token for %s", account_id)
        return None

    new_expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE claude_accounts
                SET token_enc = $1,
                    refresh_token_enc = $2,
                    expires_at = $3,
                    last_used_at = now()
                WHERE id = $4::uuid
                """,
                encrypt_token(new_token),
                encrypt_token(new_refresh) if new_refresh else None,
                new_expires_at,
                account_id,
            )
        logger.info("[accounts] refreshed token for account %s, expires %s", account_id, new_expires_at)
    except Exception as exc:
        logger.error("[accounts] DB update after refresh failed for %s: %s", account_id, exc)

    return new_token


async def _update_last_used(account_id: str) -> None:
    pool = get_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE claude_accounts SET last_used_at = now() WHERE id = $1::uuid",
                account_id,
            )
    except Exception as exc:
        logger.debug("[accounts] last_used_at update failed for %s: %s", account_id, exc)
