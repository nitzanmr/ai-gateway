"""Tests for Phase 4: per-key character limits, usage_daily upsert, alert firing."""
from __future__ import annotations

import json
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_conn(fetchval_return=42, fetchrow_return=None, fetch_return=None):
    conn = MagicMock()
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=False)
    conn.fetchval = AsyncMock(return_value=fetchval_return)
    conn.fetchrow = AsyncMock(return_value=fetchrow_return)
    conn.fetch = AsyncMock(return_value=fetch_return or [])
    conn.execute = AsyncMock(return_value="UPDATE 1")
    return conn


def _make_pool(conn):
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=conn)
    return pool


def _make_key_record(daily_limit=None, monthly_limit=None, key_id="key-uuid-test"):
    kr = MagicMock()
    kr.id = key_id
    kr.daily_char_limit = daily_limit
    kr.monthly_char_limit = monthly_limit
    kr.allowed_providers = ["claude", "gemini", "vision"]
    kr.role = "user"
    kr.active = True
    kr.expires_at = None
    return kr


# ---------------------------------------------------------------------------
# _check_limits
# ---------------------------------------------------------------------------

class TestCheckLimits:

    @pytest.mark.asyncio
    async def test_no_key_record_returns_none(self):
        from src.api.chat import _check_limits
        assert await _check_limits(None, 100) is None

    @pytest.mark.asyncio
    async def test_no_limits_set_returns_none(self):
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=None, monthly_limit=None)
        assert await _check_limits(kr, 100) is None

    @pytest.mark.asyncio
    async def test_no_pool_fails_open(self):
        """When DB is unavailable, limits check returns None (fail-open)."""
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=1000)
        with patch("src.api.chat.get_pool", return_value=None):
            assert await _check_limits(kr, 100) is None

    @pytest.mark.asyncio
    async def test_daily_not_exceeded_returns_none(self):
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=1000)
        conn = _make_conn(fetchrow_return={"daily_chars": 500, "monthly_chars": 500})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            assert await _check_limits(kr, 400) is None  # 500+400=900 < 1000

    @pytest.mark.asyncio
    async def test_daily_exactly_at_limit_is_allowed(self):
        """500 used + 500 prompt = 1000 = limit → NOT exceeded (uses >)."""
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=1000)
        conn = _make_conn(fetchrow_return={"daily_chars": 500, "monthly_chars": 500})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            assert await _check_limits(kr, 500) is None  # 500+500=1000, not >1000

    @pytest.mark.asyncio
    async def test_daily_exceeded_returns_429(self):
        from src.api.chat import _check_limits
        from fastapi.responses import JSONResponse
        kr = _make_key_record(daily_limit=1000)
        conn = _make_conn(fetchrow_return={"daily_chars": 900, "monthly_chars": 900})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            result = await _check_limits(kr, 200)  # 900+200=1100 > 1000
        assert isinstance(result, JSONResponse)
        assert result.status_code == 429
        body = json.loads(result.body)
        assert body["error"]["type"] == "rate_limit_error"
        assert body["error"]["daily_limit"] == 1000
        assert body["error"]["daily_used"] == 900

    @pytest.mark.asyncio
    async def test_monthly_exceeded_returns_429(self):
        from src.api.chat import _check_limits
        kr = _make_key_record(monthly_limit=5000)
        conn = _make_conn(fetchrow_return={"daily_chars": 100, "monthly_chars": 4900})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            result = await _check_limits(kr, 200)  # 4900+200=5100 > 5000
        assert result is not None
        assert result.status_code == 429
        body = json.loads(result.body)
        assert body["error"]["monthly_limit"] == 5000
        assert body["error"]["monthly_used"] == 4900

    @pytest.mark.asyncio
    async def test_daily_checked_before_monthly(self):
        """When both limits exist and daily is exceeded, daily error is returned."""
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=100, monthly_limit=10000)
        conn = _make_conn(fetchrow_return={"daily_chars": 90, "monthly_chars": 90})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            result = await _check_limits(kr, 50)  # daily: 90+50=140 > 100
        body = json.loads(result.body)
        assert "daily_limit" in body["error"]

    @pytest.mark.asyncio
    async def test_only_monthly_limit_still_enforced(self):
        """daily_limit=None, monthly_limit set — monthly check still runs."""
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=None, monthly_limit=500)
        conn = _make_conn(fetchrow_return={"daily_chars": 200, "monthly_chars": 450})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            result = await _check_limits(kr, 100)  # 450+100=550 > 500
        assert result is not None
        assert result.status_code == 429

    @pytest.mark.asyncio
    async def test_daily_and_monthly_both_within_limit(self):
        """Both limits set, neither exceeded — returns None."""
        from src.api.chat import _check_limits
        kr = _make_key_record(daily_limit=1000, monthly_limit=10000)
        conn = _make_conn(fetchrow_return={"daily_chars": 100, "monthly_chars": 500})
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            assert await _check_limits(kr, 50) is None


# ---------------------------------------------------------------------------
# _check_and_fire_alerts
# ---------------------------------------------------------------------------

class TestCheckAndFireAlerts:

    def _make_alert_conn(self, usage_row, limits_row, rules):
        """conn where fetchrow is called twice (usage, limits) then fetch (rules)."""
        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchrow = AsyncMock(side_effect=[usage_row, limits_row])
        conn.fetch = AsyncMock(return_value=rules)
        conn.execute = AsyncMock(return_value="UPDATE 1")
        return conn

    @pytest.mark.asyncio
    async def test_no_key_id_returns_without_db_call(self):
        from src.api.chat import _check_and_fire_alerts
        conn = MagicMock()
        conn.fetchrow = AsyncMock()
        await _check_and_fire_alerts(None, conn)
        conn.fetchrow.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_limits_row_skips_everything(self):
        from src.api.chat import _check_and_fire_alerts
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 900, "monthly_chars": 900},
            limits_row=None,
            rules=[],
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_threshold_not_yet_reached_does_not_fire(self):
        from src.api.chat import _check_and_fire_alerts
        rules = [{"id": "r1", "threshold_pct": 80, "limit_type": "daily",
                  "triggered_at": None, "cooldown_minutes": 60}]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 500, "monthly_chars": 500},
            limits_row={"daily_char_limit": 1000, "monthly_char_limit": None},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_not_called()  # 500 < 800 (80% of 1000)

    @pytest.mark.asyncio
    async def test_daily_threshold_exceeded_fires_alert(self):
        from src.api.chat import _check_and_fire_alerts
        rules = [{"id": "r1", "threshold_pct": 80, "limit_type": "daily",
                  "triggered_at": None, "cooldown_minutes": 60}]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 850, "monthly_chars": 850},
            limits_row={"daily_char_limit": 1000, "monthly_char_limit": None},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_called_once()
        assert "triggered_at" in conn.execute.call_args[0][0]

    @pytest.mark.asyncio
    async def test_monthly_threshold_exceeded_fires_alert(self):
        from src.api.chat import _check_and_fire_alerts
        rules = [{"id": "r2", "threshold_pct": 90, "limit_type": "monthly",
                  "triggered_at": None, "cooldown_minutes": 60}]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 100, "monthly_chars": 9200},
            limits_row={"daily_char_limit": None, "monthly_char_limit": 10000},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_cooldown_active_prevents_re_fire(self):
        """triggered_at within cooldown window — alert must NOT fire again."""
        from src.api.chat import _check_and_fire_alerts
        recent = datetime.now(timezone.utc) - timedelta(minutes=30)
        rules = [{"id": "r1", "threshold_pct": 80, "limit_type": "daily",
                  "triggered_at": recent, "cooldown_minutes": 60}]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 900, "monthly_chars": 900},
            limits_row={"daily_char_limit": 1000, "monthly_char_limit": None},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_not_called()  # 30m < 60m cooldown

    @pytest.mark.asyncio
    async def test_cooldown_elapsed_allows_re_fire(self):
        """triggered_at was 2 hours ago; cooldown is 60 min — fires again."""
        from src.api.chat import _check_and_fire_alerts
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        rules = [{"id": "r1", "threshold_pct": 80, "limit_type": "daily",
                  "triggered_at": old, "cooldown_minutes": 60}]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 900, "monthly_chars": 900},
            limits_row={"daily_char_limit": 1000, "monthly_char_limit": None},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_multiple_rules_fires_only_those_above_threshold(self):
        """Rule at 80% fires; rule at 95% does not (usage is 85%)."""
        from src.api.chat import _check_and_fire_alerts
        rules = [
            {"id": "r1", "threshold_pct": 80, "limit_type": "daily",
             "triggered_at": None, "cooldown_minutes": 60},
            {"id": "r2", "threshold_pct": 95, "limit_type": "daily",
             "triggered_at": None, "cooldown_minutes": 60},
        ]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 850, "monthly_chars": 850},
            limits_row={"daily_char_limit": 1000, "monthly_char_limit": None},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        assert conn.execute.call_count == 1  # only r1 fired

    @pytest.mark.asyncio
    async def test_rule_with_no_limit_for_its_type_is_skipped(self):
        """Daily rule but daily_char_limit is None — skip (no limit to check against)."""
        from src.api.chat import _check_and_fire_alerts
        rules = [{"id": "r1", "threshold_pct": 80, "limit_type": "daily",
                  "triggered_at": None, "cooldown_minutes": 60}]
        conn = self._make_alert_conn(
            usage_row={"daily_chars": 900, "monthly_chars": 900},
            limits_row={"daily_char_limit": None, "monthly_char_limit": 10000},
            rules=rules,
        )
        await _check_and_fire_alerts("key-uuid", conn)
        conn.execute.assert_not_called()


# ---------------------------------------------------------------------------
# _log_to_db
# ---------------------------------------------------------------------------

class TestLogToDb:

    @pytest.mark.asyncio
    async def test_no_pool_returns_without_error(self):
        from src.api.chat import _log_to_db
        with patch("src.api.chat.get_pool", return_value=None):
            await _log_to_db("claude", "claude-cli", 100, 100, 200, 25, 50, 0.001,
                             200, 150, None, "127.0.0.1")

    @pytest.mark.asyncio
    async def test_request_log_is_inserted(self):
        from src.api.chat import _log_to_db
        conn = _make_conn(fetchval_return=99)
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)), \
             patch("src.api.chat._check_and_fire_alerts", new_callable=AsyncMock):
            await _log_to_db("claude", "claude-cli", 100, 100, 200, 25, 50, 0.001,
                             200, 150, None, "127.0.0.1")
        conn.fetchval.assert_called_once()
        assert "INSERT INTO request_logs" in conn.fetchval.call_args[0][0]

    @pytest.mark.asyncio
    async def test_usage_daily_upserted_for_known_provider(self):
        from src.api.chat import _log_to_db
        conn = _make_conn(fetchval_return=1)
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)), \
             patch("src.api.chat._check_and_fire_alerts", new_callable=AsyncMock) as mock_alerts:
            await _log_to_db("claude", "claude-cli", 100, 100, 200, 25, 50, 0.001,
                             200, 150, None, None, key_id="key-123")
        assert conn.execute.called
        sql = conn.execute.call_args[0][0]
        assert "usage_daily" in sql
        assert "ON CONFLICT" in sql
        mock_alerts.assert_called_once_with("key-123", conn)

    @pytest.mark.asyncio
    async def test_usage_daily_not_upserted_for_unknown_provider(self):
        from src.api.chat import _log_to_db
        conn = _make_conn(fetchval_return=1)
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            await _log_to_db("claude", "unknown-backend", 100, 100, 0, 0, 0, 0.0,
                             500, 10, "error", None)
        conn.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_gemini_fallback_is_known_provider(self):
        """gemini-cli-fallback is in _KNOWN_PROVIDERS and triggers upsert."""
        from src.api.chat import _log_to_db
        conn = _make_conn(fetchval_return=1)
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)), \
             patch("src.api.chat._check_and_fire_alerts", new_callable=AsyncMock):
            await _log_to_db("gemini", "gemini-cli-fallback", 50, 50, 100, 12, 25, 0.0001,
                             200, 100, None, None)
        assert conn.execute.called

    @pytest.mark.asyncio
    async def test_violation_insert_passes_key_id(self):
        """guardrail_violations INSERT must include the actual key_id, not None."""
        from src.api.chat import _log_to_db
        conn = _make_conn(fetchval_return=42)
        violations = [{
            "rule_id": "rule-uuid-1",
            "action_taken": "redacted",
            "matched_text": "secret123",
            "match_location": "prompt",
            "replacement_text": "[REDACTED]",
        }]
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)), \
             patch("src.api.chat._check_and_fire_alerts", new_callable=AsyncMock):
            await _log_to_db("claude", "claude-cli", 100, 100, 200, 25, 50, 0.001,
                             200, 150, None, None,
                             guardrail_actions=1, violations=violations,
                             key_id="test-key-id")
        # First execute call = guardrail_violations INSERT
        viol_call = conn.execute.call_args_list[0]
        sql = viol_call[0][0]
        assert "guardrail_violations" in sql
        # key_id "test-key-id" must be in the positional args
        assert "test-key-id" in viol_call[0]

    @pytest.mark.asyncio
    async def test_db_exception_does_not_propagate(self):
        """Any DB error is caught and logged — must not raise."""
        from src.api.chat import _log_to_db
        conn = _make_conn()
        conn.fetchval = AsyncMock(side_effect=RuntimeError("connection lost"))
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)):
            await _log_to_db("claude", "claude-cli", 100, 100, 200, 25, 50, 0.001,
                             200, 150, None, None)

    @pytest.mark.asyncio
    async def test_alerts_not_fired_for_error_status(self):
        """For status 500 responses, provider is typically the requested model
        string (not a known provider), so alerts are not fired."""
        from src.api.chat import _log_to_db
        conn = _make_conn(fetchval_return=1)
        with patch("src.api.chat.get_pool", return_value=_make_pool(conn)), \
             patch("src.api.chat._check_and_fire_alerts", new_callable=AsyncMock) as mock_alerts:
            await _log_to_db("claude", "claude", 100, 100, 0, 25, 0, 0.0,
                             500, 10, "backend error", None)
        # "claude" is not in _KNOWN_PROVIDERS, so alerts should not fire
        mock_alerts.assert_not_called()


# ---------------------------------------------------------------------------
# Chat endpoint — limits integration
# ---------------------------------------------------------------------------

class TestChatLimitsIntegration:

    PAYLOAD = {"model": "claude", "messages": [{"role": "user", "content": "hello world"}]}

    def test_unauthenticated_request_skips_limits(self, client, mock_claude, no_logging,
                                                   no_guardrails):
        """No key_record → limits check is skipped entirely."""
        with patch("src.api.chat._check_limits", new_callable=AsyncMock) as mock_limits:
            resp = client.post("/v1/chat/completions", json=self.PAYLOAD)
        assert resp.status_code == 200
        mock_limits.assert_not_called()

    def test_limits_exceeded_returns_429(self, client, no_guardrails):
        """When _check_limits returns a 429, endpoint returns 429."""
        from fastapi.responses import JSONResponse
        limit_resp = JSONResponse(
            {"error": {"message": "Daily limit exceeded", "type": "rate_limit_error",
                       "daily_used": 900, "daily_limit": 1000}},
            status_code=429,
        )
        mock_key = _make_key_record(daily_limit=1000)
        with patch("src.api.chat.validate_key", return_value=mock_key), \
             patch("src.api.chat._check_limits", new_callable=AsyncMock,
                   return_value=limit_resp), \
             patch("src.api.chat.asyncio.create_task"):
            resp = client.post(
                "/v1/chat/completions",
                json=self.PAYLOAD,
                headers={"Authorization": "Bearer gw_user_testtoken"},
            )
        assert resp.status_code == 429
        body = resp.json()
        assert body["error"]["type"] == "rate_limit_error"

    def test_internal_request_skips_limits(self, client, mock_claude, no_logging, no_guardrails):
        """X-Gateway-Internal: true bypasses limits check."""
        with patch("src.api.chat._check_limits", new_callable=AsyncMock) as mock_limits:
            resp = client.post(
                "/v1/chat/completions",
                json=self.PAYLOAD,
                headers={"X-Gateway-Internal": "true"},
            )
        mock_limits.assert_not_called()
        assert resp.status_code == 200

    def test_limits_not_exceeded_proceeds_to_backend(self, client, mock_claude,
                                                       no_logging, no_guardrails):
        """When limits are not exceeded, request proceeds normally."""
        mock_key = _make_key_record(daily_limit=10000)
        with patch("src.api.chat.validate_key", return_value=mock_key), \
             patch("src.api.chat._check_limits", new_callable=AsyncMock, return_value=None):
            resp = client.post(
                "/v1/chat/completions",
                json=self.PAYLOAD,
                headers={"Authorization": "Bearer gw_user_testtoken"},
            )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "Claude response text"
