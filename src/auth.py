"""Proxy key authentication.

Validates Bearer tokens against the proxy_keys table.
Maintains an in-memory cache keyed by SHA-256 hash to avoid hitting
the DB on every request.  Cache entries expire after KEY_CACHE_TTL_S.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from src.config import KEY_CACHE_TTL_S
from src.db.pool import get_pool

logger = logging.getLogger(__name__)


@dataclass
class KeyRecord:
    id: str
    name: str
    role: str
    allowed_providers: list[str]
    daily_char_limit: Optional[int]
    monthly_char_limit: Optional[int]
    claude_account_id: Optional[str] = None          # ← add this
    fetched_at: float = field(default_factory=time.time)


# hash → KeyRecord
_key_cache: dict[str, KeyRecord] = {}


# ---------------------------------------------------------------------------
# Key generation
# ---------------------------------------------------------------------------

def generate_key(role: str) -> tuple[str, str, str]:
    """Return (raw_key, key_hash, key_prefix).

    Format: gw_{role}_{32 hex chars}
    Prefix: first 12 characters (e.g. gw_admin_a1b2)
    """
    raw = f"gw_{role}_{secrets.token_hex(16)}"
    h = _hash(raw)
    prefix = raw[:12]
    return raw, h, prefix


def _hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Cache management
# ---------------------------------------------------------------------------

def invalidate_key_cache(key_hash: Optional[str] = None) -> None:
    """Invalidate a specific cached key (by hash) or the entire cache."""
    if key_hash:
        _key_cache.pop(key_hash, None)
    else:
        _key_cache.clear()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

async def validate_key(raw_key: str) -> Optional[KeyRecord]:
    """Validate a raw proxy key string.

    Returns a KeyRecord if the key is valid and active, or None if:
    - the key is not found in the DB
    - the key is inactive / expired
    - the DB is unavailable (fail-open: return None so REQUIRE_AUTH=false still works)

    The caller decides what to do with None (allow or reject based on REQUIRE_AUTH).
    """
    if not raw_key:
        return None

    h = _hash(raw_key)

    # Cache hit
    cached = _key_cache.get(h)
    if cached and (time.time() - cached.fetched_at) < KEY_CACHE_TTL_S:
        return cached

    pool = get_pool()
    if not pool:
        # No DB: fail-open (let REQUIRE_AUTH=false allow the request)
        return None

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id::text, name, role, allowed_providers,
                       daily_char_limit, monthly_char_limit,
                       claude_account_id::text
                FROM proxy_keys
                WHERE key_hash = $1
                  AND active = true
                  AND (expires_at IS NULL OR expires_at > now())
                """,
                h,
            )
    except Exception as exc:
        logger.error("Key validation DB error: %s", exc)
        return None

    if not row:
        return None

    record = KeyRecord(
        id=str(row["id"]),
        name=row["name"],
        role=row["role"],
        allowed_providers=list(row["allowed_providers"]),
        daily_char_limit=row["daily_char_limit"],
        monthly_char_limit=row["monthly_char_limit"],
        claude_account_id=row["claude_account_id"],
    )
    _key_cache[h] = record
    return record
