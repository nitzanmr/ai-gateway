"""Tests for gateway-stored token injection in anthropic_compat routing."""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


# ---------------------------------------------------------------------------
# KeyRecord extension
# ---------------------------------------------------------------------------

def test_key_record_has_claude_account_id():
    """KeyRecord accepts claude_account_id field."""
    from src.auth import KeyRecord
    import time
    rec = KeyRecord(
        id="test-id",
        name="test",
        role="user",
        allowed_providers=["claude"],
        daily_char_limit=None,
        monthly_char_limit=None,
        claude_account_id="some-account-uuid",
        fetched_at=time.time(),
    )
    assert rec.claude_account_id == "some-account-uuid"


def test_key_record_default_none():
    """KeyRecord.claude_account_id defaults to None for backward compatibility."""
    from src.auth import KeyRecord
    rec = KeyRecord(
        id="test-id",
        name="test",
        role="user",
        allowed_providers=["claude"],
        daily_char_limit=None,
        monthly_char_limit=None,
    )
    assert rec.claude_account_id is None


# ---------------------------------------------------------------------------
# get_account_token — no pool
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_account_token_no_pool(monkeypatch):
    """Returns None when DB pool is unavailable."""
    monkeypatch.setattr("src.db.pool._pool", None)
    from src.accounts import get_account_token
    result = await get_account_token("any-id")
    assert result is None


@pytest.mark.asyncio
async def test_get_account_token_not_found(monkeypatch):
    """Returns None when account ID does not exist in DB."""
    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(return_value=None)
    mock_pool_obj = MagicMock()
    mock_pool_obj.acquire = MagicMock(
        return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock(return_value=False))
    )
    monkeypatch.setattr("src.db.pool._pool", mock_pool_obj)

    from src.accounts import get_account_token
    result = await get_account_token("nonexistent-uuid")
    assert result is None


@pytest.mark.asyncio
async def test_get_account_token_valid(monkeypatch):
    """Returns decrypted token when account is valid and not expired."""
    from cryptography.fernet import Fernet
    import src.crypto as crypto
    crypto._fernet = Fernet(Fernet.generate_key())

    from src.crypto import encrypt_token
    from datetime import datetime, timezone, timedelta

    raw_token = "sk-ant-test-valid-token"
    mock_row = {
        "id": "test-account-id",
        "token_enc": encrypt_token(raw_token),
        "refresh_token_enc": None,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
    }
    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(return_value=mock_row)
    mock_conn.execute  = AsyncMock()
    mock_pool_obj = MagicMock()
    mock_pool_obj.acquire = MagicMock(
        return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock(return_value=False))
    )
    monkeypatch.setattr("src.db.pool._pool", mock_pool_obj)

    from src.accounts import get_account_token
    result = await get_account_token("test-account-id")
    assert result == raw_token
