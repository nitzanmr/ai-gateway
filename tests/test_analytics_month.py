"""Tests for monthly analytics (Phase 4/5/month change):
- _month_bounds() helper
- /usage/overview?month=YYYY-MM
- /logs/stream SSE endpoint
"""
from __future__ import annotations

import json
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_conn(fetchrow_return=None, fetchval_return=0, fetch_return=None):
    conn = MagicMock()
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=False)
    conn.fetchrow = AsyncMock(return_value=fetchrow_return)
    conn.fetchval = AsyncMock(return_value=fetchval_return)
    conn.fetch = AsyncMock(return_value=fetch_return or [])
    conn.execute = AsyncMock(return_value="UPDATE 1")
    return conn


def _make_pool(conn):
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=conn)
    return pool


def _overview_row():
    return {
        "requests": 42,
        "prompt_chars": 1000,
        "response_chars": 2000,
        "est_tokens": 750,
        "est_cost_usd": 0.0025,
        "blocked": 3,
        "avg_latency_ms": 320,
    }


# ---------------------------------------------------------------------------
# _month_bounds unit tests
# ---------------------------------------------------------------------------

class TestMonthBounds:

    def test_past_month_ends_at_first_of_next_month(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 15, tzinfo=timezone.utc)
        start, end = _month_bounds("2026-02", now)
        assert start == datetime(2026, 2, 1, tzinfo=timezone.utc)
        assert end == datetime(2026, 3, 1, tzinfo=timezone.utc)

    def test_current_month_ends_just_past_now(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 15, 12, 0, 0, tzinfo=timezone.utc)
        start, end = _month_bounds("2026-03", now)
        assert start == datetime(2026, 3, 1, tzinfo=timezone.utc)
        assert end == now + timedelta(seconds=1)

    def test_february_leap_year(self):
        """2024-02 is a leap year — end must be 2024-03-01."""
        from src.api.analytics import _month_bounds
        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        start, end = _month_bounds("2024-02", now)
        assert start == datetime(2024, 2, 1, tzinfo=timezone.utc)
        assert end == datetime(2024, 3, 1, tzinfo=timezone.utc)

    def test_february_non_leap_year(self):
        """2023-02 is not a leap year — end must be 2023-03-01."""
        from src.api.analytics import _month_bounds
        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        _, end = _month_bounds("2023-02", now)
        assert end == datetime(2023, 3, 1, tzinfo=timezone.utc)

    def test_december_rolls_into_next_year(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 1, tzinfo=timezone.utc)
        _, end = _month_bounds("2025-12", now)
        assert end == datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_january_start_is_jan_1(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 1, tzinfo=timezone.utc)
        start, _ = _month_bounds("2026-01", now)
        assert start == datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_invalid_month_string_raises(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 15, tzinfo=timezone.utc)
        with pytest.raises((ValueError, IndexError)):
            _month_bounds("not-a-month", now)

    def test_too_short_month_raises(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 15, tzinfo=timezone.utc)
        with pytest.raises((ValueError, IndexError)):
            _month_bounds("2026", now)

    def test_start_is_always_first_of_month(self):
        from src.api.analytics import _month_bounds
        now = datetime(2026, 3, 1, tzinfo=timezone.utc)
        for month_str in ["2025-01", "2025-06", "2025-11"]:
            start, _ = _month_bounds(month_str, now)
            assert start.day == 1
            assert start.hour == 0
            assert start.tzinfo == timezone.utc


# ---------------------------------------------------------------------------
# /usage/overview — legacy path (no month param)
# ---------------------------------------------------------------------------

class TestUsageOverviewLegacy:

    def test_no_param_returns_today_week_month(self, client, monkeypatch):
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        resp = client.get("/dashboard/api/usage/overview")
        assert resp.status_code == 200
        body = resp.json()
        assert "today" in body
        assert "week" in body
        assert "month" in body
        assert "summary" not in body
        assert "month_label" not in body

    def test_no_param_queries_db_three_times(self, client, monkeypatch):
        """Legacy path runs 3 queries: today + week + month."""
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        client.get("/dashboard/api/usage/overview")
        assert conn.fetchrow.call_count == 3

    def test_no_db_returns_503(self, client, monkeypatch):
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: None)
        resp = client.get("/dashboard/api/usage/overview")
        assert resp.status_code == 503


# ---------------------------------------------------------------------------
# /usage/overview?month=YYYY-MM — new month-scoped path
# ---------------------------------------------------------------------------

class TestUsageOverviewMonthParam:

    def test_month_param_returns_summary_today_month_label(self, client, monkeypatch):
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        resp = client.get("/dashboard/api/usage/overview?month=2026-01")
        assert resp.status_code == 200
        body = resp.json()
        assert "summary" in body
        assert "today" in body
        assert body["month_label"] == "2026-01"
        assert "week" not in body

    def test_month_label_matches_requested_month(self, client, monkeypatch):
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        for month in ["2025-11", "2026-02", "2024-12"]:
            resp = client.get(f"/dashboard/api/usage/overview?month={month}")
            assert resp.json()["month_label"] == month

    def test_month_param_queries_db_twice(self, client, monkeypatch):
        """Month path runs 2 queries: summary + today."""
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        client.get("/dashboard/api/usage/overview?month=2026-01")
        assert conn.fetchrow.call_count == 2

    def test_summary_fields_are_populated(self, client, monkeypatch):
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        resp = client.get("/dashboard/api/usage/overview?month=2026-01")
        summary = resp.json()["summary"]
        assert summary["requests"] == 42
        assert summary["est_cost_usd"] == 0.0025
        assert summary["blocked"] == 3
        assert summary["avg_latency_ms"] == 320

    def test_invalid_month_returns_400(self, client, monkeypatch):
        conn = _make_conn(fetchrow_return=_overview_row())
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        resp = client.get("/dashboard/api/usage/overview?month=invalid-month")
        assert resp.status_code == 400
        assert "error" in resp.json()

    def test_no_db_with_month_param_returns_503(self, client, monkeypatch):
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: None)
        resp = client.get("/dashboard/api/usage/overview?month=2026-01")
        assert resp.status_code == 503

    def test_current_month_param_uses_live_end_boundary(self, client, monkeypatch):
        """The month query for the current month uses 'now+1s' (not month-end)
        so that live data is included. Verify the end boundary passed to the DB
        is close to now, not the first of next month."""
        captured_args = []

        async def _fake_fetchrow(sql, start, end):
            captured_args.append((start, end))
            return _overview_row()

        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchrow = AsyncMock(side_effect=_fake_fetchrow)

        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))

        now = datetime.now(timezone.utc)
        current_month = f"{now.year}-{str(now.month).zfill(2)}"
        resp = client.get(f"/dashboard/api/usage/overview?month={current_month}")
        assert resp.status_code == 200

        # First call's end boundary should be close to now (within 5 seconds)
        assert captured_args, "fetchrow should have been called"
        _, end_boundary = captured_args[0]
        delta = abs((end_boundary - now).total_seconds())
        assert delta < 5, f"Expected end near now, got delta={delta}s"


# ---------------------------------------------------------------------------
# /logs/stream — SSE endpoint
# ---------------------------------------------------------------------------

class TestLogsStream:

    def test_no_db_returns_error_sse_event(self, client, monkeypatch):
        """When no pool, stream yields one error event and terminates."""
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: None)
        with client.stream("GET", "/dashboard/api/logs/stream") as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    payload = json.loads(line[5:].strip())
                    assert "error" in payload
                    break  # generator returns after this

    def test_response_content_type_is_event_stream(self, client, monkeypatch):
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: None)
        with client.stream("GET", "/dashboard/api/logs/stream") as resp:
            assert "text/event-stream" in resp.headers["content-type"]

    def test_response_has_no_cache_header(self, client, monkeypatch):
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: None)
        with client.stream("GET", "/dashboard/api/logs/stream") as resp:
            assert resp.headers.get("cache-control") == "no-cache"

    def test_response_has_no_accel_buffering_header(self, client, monkeypatch):
        monkeypatch.setattr("src.api.analytics.get_pool", lambda: None)
        with client.stream("GET", "/dashboard/api/logs/stream") as resp:
            assert resp.headers.get("x-accel-buffering") == "no"

    @pytest.mark.asyncio
    async def test_stream_yields_row_as_sse_event(self, monkeypatch):
        """Direct test: event_generator yields a data line for each new row."""
        from src.api.analytics import logs_stream

        db_row = {
            "id": 101,
            "created_at": datetime(2026, 3, 5, 10, 0, 0, tzinfo=timezone.utc),
            "model_requested": "claude",
            "provider_used": "claude-cli",
            "prompt_chars": 100,
            "prompt_chars_original": 100,
            "response_chars": 200,
            "est_cost_usd": 0.001,
            "guardrail_actions": 0,
            "blocked_by_guardrail": False,
            "status_code": 200,
            "latency_ms": 350,
            "client_ip": "127.0.0.1",
        }

        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchval = AsyncMock(return_value=100)
        conn.fetch = AsyncMock(side_effect=[[db_row], []])

        # Mock Request: disconnect after first loop iteration so generator exits
        disconnect_calls = [0]
        async def _is_disconnected():
            disconnect_calls[0] += 1
            return disconnect_calls[0] > 1  # True on 2nd call → break

        mock_request = MagicMock()
        mock_request.is_disconnected = _is_disconnected

        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        monkeypatch.setattr("src.api.analytics.asyncio.sleep", AsyncMock())

        response = await logs_stream(mock_request)
        events = []
        async for chunk in response.body_iterator:
            chunk_str = chunk.decode() if isinstance(chunk, bytes) else chunk
            for line in chunk_str.splitlines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].strip()))

        assert len(events) == 1
        assert events[0]["id"] == 101
        assert events[0]["model_requested"] == "claude"

    @pytest.mark.asyncio
    async def test_stream_serializes_datetime_to_iso(self, monkeypatch):
        """datetime fields in rows are serialized as ISO strings, not datetime objects."""
        from src.api.analytics import logs_stream

        row = {
            "id": 202,
            "created_at": datetime(2026, 1, 15, 8, 30, 0, tzinfo=timezone.utc),
            "model_requested": "gemini",
            "provider_used": "gemini-cli",
            "prompt_chars": 50,
            "prompt_chars_original": 50,
            "response_chars": 100,
            "est_cost_usd": 0.0001,
            "guardrail_actions": 0,
            "blocked_by_guardrail": False,
            "status_code": 200,
            "latency_ms": 200,
            "client_ip": None,
        }

        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchval = AsyncMock(return_value=201)
        conn.fetch = AsyncMock(side_effect=[[row], []])

        disconnect_calls = [0]
        async def _is_disconnected():
            disconnect_calls[0] += 1
            return disconnect_calls[0] > 1

        mock_request = MagicMock()
        mock_request.is_disconnected = _is_disconnected

        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        monkeypatch.setattr("src.api.analytics.asyncio.sleep", AsyncMock())

        response = await logs_stream(mock_request)
        payloads = []
        async for chunk in response.body_iterator:
            chunk_str = chunk.decode() if isinstance(chunk, bytes) else chunk
            for line in chunk_str.splitlines():
                if line.startswith("data:"):
                    payloads.append(json.loads(line[5:].strip()))

        assert len(payloads) == 1
        assert isinstance(payloads[0]["created_at"], str)
        assert "T" in payloads[0]["created_at"]
        assert "2026-01-15" in payloads[0]["created_at"]

    @pytest.mark.asyncio
    async def test_stream_starts_from_current_max_id(self, monkeypatch):
        """SSE stream initialises last_id from MAX(id) so existing rows are not replayed."""
        from src.api.analytics import logs_stream

        conn = MagicMock()
        conn.__aenter__ = AsyncMock(return_value=conn)
        conn.__aexit__ = AsyncMock(return_value=False)
        conn.fetchval = AsyncMock(return_value=500)  # max existing id = 500
        conn.fetch = AsyncMock(return_value=[])       # no new rows

        disconnect_calls = [0]
        async def _is_disconnected():
            disconnect_calls[0] += 1
            return disconnect_calls[0] > 1

        mock_request = MagicMock()
        mock_request.is_disconnected = _is_disconnected

        monkeypatch.setattr("src.api.analytics.get_pool", lambda: _make_pool(conn))
        monkeypatch.setattr("src.api.analytics.asyncio.sleep", AsyncMock())

        response = await logs_stream(mock_request)
        data_events = []
        async for chunk in response.body_iterator:
            chunk_str = chunk.decode() if isinstance(chunk, bytes) else chunk
            for line in chunk_str.splitlines():
                if line.startswith("data:"):
                    data_events.append(line)

        # No data events — all existing rows are older than last_id=500
        assert data_events == []
        # Verify last_id was initialised from DB
        conn.fetchval.assert_called_once()
        assert "MAX(id)" in conn.fetchval.call_args[0][0]
