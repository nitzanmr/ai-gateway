"""Claude account management — OAuth flow and CRUD.

OAuth flow (PKCE, authorization code grant):
  GET /dashboard/oauth/start
    → generates state + PKCE challenge, stores in memory, returns auth URL
  GET /dashboard/oauth/callback?code=...&state=...
    → exchanges code for tokens, stores encrypted in DB
    → redirects browser to /dashboard#accounts

CRUD (dashboard API):
  GET    /dashboard/api/claude-accounts          — list accounts (masked tokens)
  DELETE /dashboard/api/claude-accounts/{id}    — remove account (nullifies FK on proxy_keys)
  POST   /dashboard/api/claude-accounts/{id}/test — verify token is accepted by Anthropic
  POST   /dashboard/api/claude-accounts/paste   — add account via manually pasted token
"""
from __future__ import annotations

import asyncio
import hashlib
import base64
import logging
import secrets
import time
from datetime import datetime, timezone, timedelta
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from src.config import (
    CLAUDE_OAUTH_AUTH_URL,
    CLAUDE_OAUTH_TOKEN_URL,
    CLAUDE_OAUTH_CLIENT_ID,
    CLAUDE_OAUTH_SCOPES,
)
from src.crypto import encrypt_token, decrypt_token
from src.db.pool import get_pool

logger = logging.getLogger(__name__)
router = APIRouter()

# ---------------------------------------------------------------------------
# In-memory OAuth state store (short-lived: 10 minutes TTL)
# ---------------------------------------------------------------------------

_oauth_states: dict[str, dict] = {}  # state → {code_verifier, redirect_uri, created_at}
_STATE_TTL_S = 600  # 10 minutes


def _prune_states() -> None:
    """Remove expired OAuth states."""
    cutoff = time.time() - _STATE_TTL_S
    expired = [k for k, v in _oauth_states.items() if v["created_at"] < cutoff]
    for k in expired:
        del _oauth_states[k]


def _make_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) for PKCE S256."""
    code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    digest = hashlib.sha256(code_verifier.encode()).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return code_verifier, code_challenge


def _no_db() -> JSONResponse:
    return JSONResponse({"error": "Database not configured"}, status_code=503)


def _mask_prefix(prefix: str) -> str:
    """Return a display-safe masked token hint."""
    return prefix + "..." if prefix else ""


# ---------------------------------------------------------------------------
# OAuth: start flow
# ---------------------------------------------------------------------------

@router.get("/dashboard/oauth/start")
async def oauth_start(request: Request, account_name: str = "My Account"):
    """Initiate OAuth PKCE flow.

    Returns JSON: {"auth_url": "https://claude.ai/oauth/authorize?..."}
    The dashboard opens this URL (or shows it for copy-paste).
    """
    _prune_states()

    code_verifier, code_challenge = _make_pkce()
    state = secrets.token_urlsafe(32)

    # Redirect URI is this gateway's own /dashboard/oauth/callback
    base_url = str(request.base_url).rstrip("/")
    redirect_uri = f"{base_url}/dashboard/oauth/callback"

    _oauth_states[state] = {
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "account_name": account_name,
        "created_at": time.time(),
    }

    params = {
        "response_type": "code",
        "client_id": CLAUDE_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": CLAUDE_OAUTH_SCOPES,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    auth_url = f"{CLAUDE_OAUTH_AUTH_URL}?{urlencode(params)}"
    logger.info("[oauth] started flow state=%s redirect_uri=%s", state[:8] + "...", redirect_uri)
    return {"auth_url": auth_url, "state": state}


# ---------------------------------------------------------------------------
# OAuth: callback
# ---------------------------------------------------------------------------

@router.get("/dashboard/oauth/callback")
async def oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """Receive OAuth callback from claude.ai, exchange code for tokens, store in DB."""
    if error:
        logger.warning("[oauth] callback error: %s", error)
        return RedirectResponse(f"/dashboard#accounts?error={error}", status_code=302)

    if not code or not state:
        return RedirectResponse("/dashboard#accounts?error=missing_params", status_code=302)

    stored = _oauth_states.pop(state, None)
    if not stored:
        logger.warning("[oauth] unknown or expired state: %s", state[:8])
        return RedirectResponse("/dashboard#accounts?error=invalid_state", status_code=302)

    redirect_uri = stored["redirect_uri"]
    code_verifier = stored["code_verifier"]
    account_name = stored.get("account_name", "Claude Account")

    # Exchange code for tokens
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                CLAUDE_OAUTH_TOKEN_URL,
                json={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": CLAUDE_OAUTH_CLIENT_ID,
                    "code_verifier": code_verifier,
                },
                headers={"Content-Type": "application/json"},
            )
    except Exception as exc:
        logger.error("[oauth] token exchange request failed: %s", exc)
        return RedirectResponse("/dashboard#accounts?error=token_exchange_failed", status_code=302)

    if resp.status_code != 200:
        logger.error("[oauth] token exchange failed: %s %s", resp.status_code, resp.text[:200])
        return RedirectResponse(
            f"/dashboard#accounts?error=token_exchange_{resp.status_code}",
            status_code=302,
        )

    data = resp.json()
    access_token: str = data.get("access_token", "")
    refresh_token: Optional[str] = data.get("refresh_token")
    expires_in: int = data.get("expires_in", 3600)

    if not access_token:
        return RedirectResponse("/dashboard#accounts?error=no_access_token", status_code=302)

    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    token_prefix = access_token[:20] if len(access_token) >= 20 else access_token

    pool = get_pool()
    if not pool:
        return RedirectResponse("/dashboard#accounts?error=no_db", status_code=302)

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO claude_accounts
                (name, token_enc, refresh_token_enc, expires_at, token_prefix)
            VALUES ($1, $2, $3, $4, $5)
            """,
            account_name,
            encrypt_token(access_token),
            encrypt_token(refresh_token) if refresh_token else None,
            expires_at,
            token_prefix,
        )

    logger.info("[oauth] stored new Claude account name=%s prefix=%s", account_name, token_prefix)
    return RedirectResponse("/dashboard#accounts?connected=1", status_code=302)


# ---------------------------------------------------------------------------
# CRUD: list accounts
# ---------------------------------------------------------------------------

@router.get("/dashboard/api/claude-accounts")
async def list_accounts():
    """List all Claude accounts. Tokens are never returned in plaintext."""
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id::text, name, token_prefix, expires_at,
                   active, created_at, last_used_at,
                   (SELECT COUNT(*) FROM proxy_keys WHERE claude_account_id = ca.id) AS bound_keys
            FROM claude_accounts ca
            ORDER BY created_at ASC
            """,
        )

    result = []
    for r in rows:
        now = datetime.now(timezone.utc)
        exp = r["expires_at"]
        if exp is None:
            status = "connected"
        elif exp < now:
            status = "expired"
        elif exp - now < timedelta(hours=24):
            status = "expiring_soon"
        else:
            status = "connected"

        result.append({
            "id": r["id"],
            "name": r["name"],
            "token_prefix": _mask_prefix(r["token_prefix"]),
            "expires_at": r["expires_at"].isoformat() if r["expires_at"] else None,
            "active": r["active"],
            "status": status,
            "created_at": r["created_at"].isoformat(),
            "last_used_at": r["last_used_at"].isoformat() if r["last_used_at"] else None,
            "bound_keys": r["bound_keys"],
        })
    return result


# ---------------------------------------------------------------------------
# CRUD: delete account
# ---------------------------------------------------------------------------

@router.delete("/dashboard/api/claude-accounts/{account_id}", status_code=204)
async def delete_account(account_id: str):
    """Remove a Claude account. Nullifies claude_account_id on bound proxy_keys."""
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE proxy_keys SET claude_account_id = NULL WHERE claude_account_id = $1::uuid",
                account_id,
            )
            result = await conn.execute(
                "DELETE FROM claude_accounts WHERE id = $1::uuid",
                account_id,
            )

    if result == "DELETE 0":
        return JSONResponse({"error": "Account not found"}, status_code=404)


# ---------------------------------------------------------------------------
# Test connection
# ---------------------------------------------------------------------------

@router.post("/dashboard/api/claude-accounts/{account_id}/test")
async def test_account(account_id: str):
    """Verify the stored token is accepted by Anthropic."""
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT token_enc FROM claude_accounts WHERE id = $1::uuid AND active = true",
            account_id,
        )
    if not row:
        return JSONResponse({"error": "Account not found"}, status_code=404)

    try:
        token = decrypt_token(row["token_enc"])
    except Exception:
        return JSONResponse({"ok": False, "error": "Token decryption failed (key changed?)"})

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.anthropic.com/v1/models",
                headers={"Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01"},
            )
        ok = resp.status_code == 200
        return {"ok": ok, "status_code": resp.status_code}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Manual token paste fallback
# ---------------------------------------------------------------------------

class PasteTokenBody(BaseModel):
    name: str
    token: str


@router.post("/dashboard/api/claude-accounts/paste", status_code=201)
async def paste_token(body: PasteTokenBody):
    """Add a Claude account by pasting a token directly (fallback for OAuth redirect issues)."""
    pool = get_pool()
    if not pool:
        return _no_db()

    if not body.token.strip():
        return JSONResponse({"error": "token is required"}, status_code=400)

    token = body.token.strip()
    token_prefix = token[:20] if len(token) >= 20 else token

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO claude_accounts (name, token_enc, token_prefix)
            VALUES ($1, $2, $3)
            RETURNING id::text, name, token_prefix, active, created_at
            """,
            body.name,
            encrypt_token(token),
            token_prefix,
        )

    return {
        "id": row["id"],
        "name": row["name"],
        "token_prefix": _mask_prefix(row["token_prefix"]),
        "active": row["active"],
        "created_at": row["created_at"].isoformat(),
    }


# ---------------------------------------------------------------------------
# Import from ~/.claude/credentials.json (claude auth session)
# ---------------------------------------------------------------------------

class ImportLocalBody(BaseModel):
    name: str = "Local session"


@router.post("/dashboard/api/claude-accounts/import-local", status_code=201)
async def import_local(body: ImportLocalBody):
    """Import the current Claude session from ~/.claude/credentials.json.

    Run `claude auth login` on the gateway machine first, then call this endpoint.
    """
    import json
    from pathlib import Path

    creds_path = Path.home() / ".claude" / ".credentials.json"
    if not creds_path.exists():
        return JSONResponse(
            {"error": "~/.claude/credentials.json not found. Run 'claude auth login' first."},
            status_code=404,
        )

    try:
        creds = json.loads(creds_path.read_text())
        oauth = creds.get("claudeAiOauth") or creds.get("oauth") or {}
    except Exception as exc:
        return JSONResponse({"error": f"Failed to read credentials: {exc}"}, status_code=500)

    access_token: str = oauth.get("accessToken", "")
    refresh_token: Optional[str] = oauth.get("refreshToken")
    expires_at_ms: Optional[int] = oauth.get("expiresAt")

    if not access_token:
        return JSONResponse(
            {"error": "No accessToken found in credentials.json. Make sure you are logged in."},
            status_code=400,
        )

    expires_at = None
    if expires_at_ms:
        expires_at = datetime.fromtimestamp(expires_at_ms / 1000, tz=timezone.utc)

    token_prefix = access_token[:20] if len(access_token) >= 20 else access_token

    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO claude_accounts (name, token_enc, refresh_token_enc, expires_at, token_prefix)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING id::text, name, token_prefix, active, created_at
            """,
            body.name,
            encrypt_token(access_token),
            encrypt_token(refresh_token) if refresh_token else None,
            expires_at,
            token_prefix,
        )

    logger.info("[accounts] imported local session name=%s prefix=%s", body.name, token_prefix)
    return {
        "id": row["id"],
        "name": row["name"],
        "token_prefix": _mask_prefix(row["token_prefix"]),
        "active": row["active"],
        "created_at": row["created_at"].isoformat(),
    }
