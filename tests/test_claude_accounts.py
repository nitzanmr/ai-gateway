"""Integration tests for Claude accounts API.

Uses FastAPI TestClient with a mocked DB pool so no live PostgreSQL is required.
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    """TestClient with DB pool mocked out."""
    from gateway import app
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture(autouse=True)
def mock_pool(monkeypatch):
    """Return None pool so endpoints that call get_pool() get the 503 path,
    unless the test patches it further."""
    monkeypatch.setattr("src.db.pool._pool", None)


# ---------------------------------------------------------------------------
# /dashboard/api/claude-accounts — list
# ---------------------------------------------------------------------------

def test_list_accounts_no_db(client):
    """Returns 503 when DB is not configured."""
    resp = client.get("/dashboard/api/claude-accounts")
    assert resp.status_code == 503


def test_list_accounts_empty(client, monkeypatch):
    """Returns empty list when no accounts exist."""
    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(return_value=[])
    mock_pool_obj = MagicMock()
    mock_pool_obj.acquire = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock(return_value=False)))
    monkeypatch.setattr("src.db.pool._pool", mock_pool_obj)

    resp = client.get("/dashboard/api/claude-accounts")
    assert resp.status_code == 200
    assert resp.json() == []


# ---------------------------------------------------------------------------
# /dashboard/api/claude-accounts/paste — create via paste
# ---------------------------------------------------------------------------

def test_paste_token_no_db(client):
    resp = client.post("/dashboard/api/claude-accounts/paste", json={"name": "test", "token": "sk-ant-test"})
    assert resp.status_code == 503


def test_paste_token_missing_fields(client, monkeypatch):
    mock_pool_obj = MagicMock()
    monkeypatch.setattr("src.db.pool._pool", mock_pool_obj)
    resp = client.post("/dashboard/api/claude-accounts/paste", json={"name": "test", "token": ""})
    assert resp.status_code == 400


def test_paste_token_success(client, monkeypatch):
    """Posting a valid token returns 201 with masked prefix."""
    from cryptography.fernet import Fernet
    import src.crypto as crypto
    crypto._fernet = Fernet(Fernet.generate_key())  # ensure fresh key

    from datetime import datetime, timezone
    import uuid

    mock_row = {
        "id": str(uuid.uuid4()),
        "name": "test-account",
        "token_prefix": "sk-ant-test-token",
        "active": True,
        "created_at": datetime.now(timezone.utc),
    }
    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(return_value=mock_row)
    mock_pool_obj = MagicMock()
    mock_pool_obj.acquire = MagicMock(
        return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock(return_value=False))
    )
    monkeypatch.setattr("src.db.pool._pool", mock_pool_obj)

    resp = client.post("/dashboard/api/claude-accounts/paste", json={"name": "test-account", "token": "sk-ant-test-token-value"})
    assert resp.status_code == 201
    data = resp.json()
    assert "id" in data
    assert data["name"] == "test-account"


# ---------------------------------------------------------------------------
# /dashboard/oauth/start
# ---------------------------------------------------------------------------

def test_oauth_start_returns_auth_url(client):
    """OAuth start endpoint returns an auth_url pointing to claude.ai."""
    resp = client.get("/dashboard/oauth/start?account_name=test")
    assert resp.status_code == 200
    data = resp.json()
    assert "auth_url" in data
    assert "claude.ai" in data["auth_url"] or "anthropic" in data["auth_url"]
    assert "state" in data
    assert "code_challenge" in data["auth_url"]


def test_oauth_callback_invalid_state(client):
    """Callback with unknown state redirects with error."""
    resp = client.get("/dashboard/oauth/callback?code=abc&state=invalid-state", follow_redirects=False)
    assert resp.status_code == 302
    assert "error=invalid_state" in resp.headers["location"]


def test_oauth_callback_error_param(client):
    """Callback with error param redirects with that error."""
    resp = client.get("/dashboard/oauth/callback?error=access_denied", follow_redirects=False)
    assert resp.status_code == 302
    assert "error=access_denied" in resp.headers["location"]
