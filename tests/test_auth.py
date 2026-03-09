"""Tests for src/auth.py and Phase 3 auth integration in chat endpoint."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import src.auth as auth_module
from src.auth import generate_key, _hash, invalidate_key_cache


# ---------------------------------------------------------------------------
# Key generation
# ---------------------------------------------------------------------------

class TestGenerateKey:
    def test_format_admin(self):
        raw, h, prefix = generate_key("admin")
        assert raw.startswith("gw_admin_")
        assert len(raw) == len("gw_admin_") + 32  # 32 hex chars

    def test_format_user(self):
        raw, h, prefix = generate_key("user")
        assert raw.startswith("gw_user_")

    def test_prefix_is_first_12_chars(self):
        raw, h, prefix = generate_key("user")
        assert prefix == raw[:12]
        assert len(prefix) == 12

    def test_hash_is_sha256_hex(self):
        raw, h, prefix = generate_key("admin")
        import hashlib
        assert h == hashlib.sha256(raw.encode()).hexdigest()
        assert len(h) == 64

    def test_keys_are_unique(self):
        keys = {generate_key("user")[0] for _ in range(10)}
        assert len(keys) == 10


# ---------------------------------------------------------------------------
# Cache invalidation
# ---------------------------------------------------------------------------

class TestCache:
    def setup_method(self):
        auth_module._key_cache.clear()

    def test_invalidate_specific_key(self):
        from src.auth import KeyRecord
        import time
        record = KeyRecord(id="1", name="n", role="user",
                           allowed_providers=["claude"], daily_char_limit=None,
                           monthly_char_limit=None, fetched_at=time.time())
        auth_module._key_cache["abc"] = record
        invalidate_key_cache("abc")
        assert "abc" not in auth_module._key_cache

    def test_invalidate_all(self):
        from src.auth import KeyRecord
        import time
        record = KeyRecord(id="1", name="n", role="user",
                           allowed_providers=[], daily_char_limit=None,
                           monthly_char_limit=None, fetched_at=time.time())
        auth_module._key_cache["x"] = record
        auth_module._key_cache["y"] = record
        invalidate_key_cache()
        assert len(auth_module._key_cache) == 0


# ---------------------------------------------------------------------------
# validate_key — DB-backed
# ---------------------------------------------------------------------------

class TestValidateKey:
    def setup_method(self):
        auth_module._key_cache.clear()

    async def test_returns_none_for_empty_key(self):
        result = await auth_module.validate_key("")
        assert result is None

    async def test_returns_none_when_no_pool(self, monkeypatch):
        monkeypatch.setattr("src.auth.get_pool", lambda: None)
        raw, _, _ = generate_key("user")
        result = await auth_module.validate_key(raw)
        assert result is None

    async def test_valid_key_returns_record(self, monkeypatch):
        raw, h, prefix = generate_key("user")
        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchrow = AsyncMock(return_value={
            "id": "aaaaaaaa-0000-0000-0000-000000000001",
            "name": "Test Key",
            "role": "user",
            "allowed_providers": ["claude", "gemini"],
            "daily_char_limit": None,
            "monthly_char_limit": None,
        })
        pool = MagicMock()
        pool.acquire = MagicMock(return_value=conn)
        monkeypatch.setattr("src.auth.get_pool", lambda: pool)

        result = await auth_module.validate_key(raw)
        assert result is not None
        assert result.role == "user"
        assert result.allowed_providers == ["claude", "gemini"]

    async def test_invalid_key_returns_none(self, monkeypatch):
        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchrow = AsyncMock(return_value=None)
        pool = MagicMock()
        pool.acquire = MagicMock(return_value=conn)
        monkeypatch.setattr("src.auth.get_pool", lambda: pool)

        result = await auth_module.validate_key("gw_user_" + "a" * 32)
        assert result is None

    async def test_valid_key_cached_on_second_call(self, monkeypatch):
        raw, h, prefix = generate_key("admin")
        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchrow = AsyncMock(return_value={
            "id": "aaaaaaaa-0000-0000-0000-000000000001",
            "name": "Bootstrap Admin", "role": "admin",
            "allowed_providers": ["claude", "gemini", "vision"],
            "daily_char_limit": None, "monthly_char_limit": None,
        })
        pool = MagicMock()
        pool.acquire = MagicMock(return_value=conn)
        monkeypatch.setattr("src.auth.get_pool", lambda: pool)

        await auth_module.validate_key(raw)
        await auth_module.validate_key(raw)
        # DB should only have been hit once (second call hits cache)
        assert conn.fetchrow.call_count == 1


# ---------------------------------------------------------------------------
# Keys API — no DB
# ---------------------------------------------------------------------------

class TestKeysApiNoDb:
    def test_list_no_db(self, client):
        r = client.get("/dashboard/api/keys")
        assert r.status_code == 503

    def test_create_no_db(self, client):
        r = client.post("/dashboard/api/keys", json={
            "name": "Test", "role": "user",
            "allowed_providers": ["claude"],
        })
        assert r.status_code == 503

    def test_update_no_db(self, client):
        r = client.patch("/dashboard/api/keys/aaaaaaaa-0000-0000-0000-000000000001",
                         json={"name": "New Name"})
        assert r.status_code == 503

    def test_delete_no_db(self, client):
        r = client.delete("/dashboard/api/keys/aaaaaaaa-0000-0000-0000-000000000001")
        assert r.status_code == 503

    def test_regenerate_no_db(self, client):
        r = client.post("/dashboard/api/keys/aaaaaaaa-0000-0000-0000-000000000001/regenerate")
        assert r.status_code == 503


# ---------------------------------------------------------------------------
# Keys API — input validation (pool mocked to be non-None)
# ---------------------------------------------------------------------------

def _mock_key_pool(monkeypatch, fetchrow=None, fetch=None, execute=None):
    conn = MagicMock()
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=False)
    conn.fetchrow = AsyncMock(return_value=fetchrow)
    conn.fetch = AsyncMock(return_value=fetch if fetch is not None else [])
    conn.execute = AsyncMock(return_value=execute or "DELETE 1")
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=conn)
    monkeypatch.setattr("src.api.keys.get_pool", lambda: pool)
    monkeypatch.setattr("src.auth.invalidate_key_cache", lambda *_: None)
    return conn


class TestKeysApiValidation:
    def test_invalid_role(self, client, monkeypatch):
        _mock_key_pool(monkeypatch)
        r = client.post("/dashboard/api/keys", json={
            "name": "Bad", "role": "superuser",
            "allowed_providers": ["claude"],
        })
        assert r.status_code == 400
        assert "role" in r.json()["detail"].lower()

    def test_invalid_provider(self, client, monkeypatch):
        _mock_key_pool(monkeypatch)
        r = client.post("/dashboard/api/keys", json={
            "name": "Bad", "role": "user",
            "allowed_providers": ["unknown_backend"],
        })
        assert r.status_code == 400
        assert "providers" in r.json()["detail"].lower()

    def test_empty_providers(self, client, monkeypatch):
        _mock_key_pool(monkeypatch)
        r = client.post("/dashboard/api/keys", json={
            "name": "Bad", "role": "user",
            "allowed_providers": [],
        })
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# Chat auth integration
# ---------------------------------------------------------------------------

class TestChatAuth:
    def test_no_auth_allowed_when_require_auth_false(self, client, mock_claude, no_logging,
                                                      no_guardrails):
        """REQUIRE_AUTH=false (default): requests without Bearer should pass."""
        r = client.post("/v1/chat/completions",
                        json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200

    def test_invalid_bearer_returns_401(self, client, no_logging, no_guardrails, monkeypatch):
        """A Bearer token that doesn't match any key → 401."""
        monkeypatch.setattr("src.api.chat.validate_key", AsyncMock(return_value=None))
        r = client.post(
            "/v1/chat/completions",
            json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer gw_user_invalidkeyvalue12345678901234"},
        )
        assert r.status_code == 401
        assert r.json()["error"]["type"] == "auth_error"

    def test_require_auth_true_no_key_returns_401(self, client, no_logging, no_guardrails,
                                                    monkeypatch):
        monkeypatch.setattr("src.api.chat.REQUIRE_AUTH", True)
        r = client.post(
            "/v1/chat/completions",
            json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r.status_code == 401

    def test_require_auth_true_valid_key_allowed(self, client, mock_claude, no_logging,
                                                   no_guardrails, monkeypatch):
        from src.auth import KeyRecord
        import time
        monkeypatch.setattr("src.api.chat.REQUIRE_AUTH", True)
        record = KeyRecord(id="aaa", name="k", role="user",
                           allowed_providers=["claude", "gemini", "vision"],
                           daily_char_limit=None, monthly_char_limit=None,
                           fetched_at=time.time())
        monkeypatch.setattr("src.api.chat.validate_key", AsyncMock(return_value=record))
        r = client.post(
            "/v1/chat/completions",
            json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer gw_user_validkeyhere123456789012345678"},
        )
        assert r.status_code == 200

    def test_provider_not_in_allowed_returns_403(self, client, no_logging, no_guardrails,
                                                   monkeypatch):
        from src.auth import KeyRecord
        import time
        record = KeyRecord(id="aaa", name="k", role="user",
                           allowed_providers=["gemini"],  # claude not allowed
                           daily_char_limit=None, monthly_char_limit=None,
                           fetched_at=time.time())
        monkeypatch.setattr("src.api.chat.validate_key", AsyncMock(return_value=record))
        r = client.post(
            "/v1/chat/completions",
            json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer gw_user_validkeyhere123456789012345678"},
        )
        assert r.status_code == 403
