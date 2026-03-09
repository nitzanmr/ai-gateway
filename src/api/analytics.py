"""Read-only analytics API + SSE live feed + alert rules management."""
from __future__ import annotations

import asyncio
import json
import logging
from calendar import monthrange
from datetime import datetime, timezone, timedelta
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.db.pool import get_pool

logger = logging.getLogger(__name__)
router = APIRouter()


def _month_bounds(month_str: str, now: datetime) -> tuple[datetime, datetime]:
    """Return (inclusive_start, exclusive_end) UTC for a 'YYYY-MM' string."""
    year, mon = int(month_str[:4]), int(month_str[5:7])
    month_start = datetime(year, mon, 1, tzinfo=timezone.utc)
    last_day = monthrange(year, mon)[1]
    next_month = datetime(year, mon, last_day, tzinfo=timezone.utc) + timedelta(days=1)
    now_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    exclusive_end = (now + timedelta(seconds=1)) if month_start >= now_month_start else next_month
    return month_start, exclusive_end


def _no_db() -> JSONResponse:
    return JSONResponse({"error": "Database not configured"}, status_code=503)


def _serialize_rows(rows) -> list[dict]:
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
# Overview — totals for today / this week / this month
# ---------------------------------------------------------------------------

@router.get("/usage/overview")
async def usage_overview(month: Optional[str] = Query(None)):
    pool = get_pool()
    if not pool:
        return _no_db()

    now = datetime.now(timezone.utc)

    _q = """
        SELECT
            COUNT(*)                                                       AS requests,
            COALESCE(SUM(prompt_chars),   0)::bigint                       AS prompt_chars,
            COALESCE(SUM(response_chars), 0)::bigint                       AS response_chars,
            COALESCE(SUM(est_prompt_tokens + est_response_tokens), 0)::bigint AS est_tokens,
            COALESCE(SUM(est_cost_usd), 0.0)::float                        AS est_cost_usd,
            COUNT(*) FILTER (WHERE blocked_by_guardrail)                   AS blocked,
            COALESCE(AVG(latency_ms) FILTER (WHERE status_code = 200), 0)::int AS avg_latency_ms
        FROM request_logs
        WHERE created_at >= $1 AND created_at < $2
    """

    # --- Month-scoped path ---
    if month:
        try:
            month_start, month_end = _month_bounds(month, now)
        except (ValueError, IndexError):
            return JSONResponse({"error": "Invalid month; use YYYY-MM"}, status_code=400)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow    = today_start + timedelta(days=1)
        async with pool.acquire() as conn:
            summary = dict(await conn.fetchrow(_q, month_start, month_end))
            today   = dict(await conn.fetchrow(_q, today_start, tomorrow))
        return {"summary": summary, "today": today, "month_label": month}

    # --- Legacy path: today / week / month buckets (unchanged) ---
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start  = today_start - timedelta(days=today_start.weekday())
    month_start = today_start.replace(day=1)
    tomorrow    = today_start + timedelta(days=1)

    async with pool.acquire() as conn:
        today = dict(await conn.fetchrow(_q, today_start, tomorrow))
        week  = dict(await conn.fetchrow(_q, week_start,  tomorrow))
        month = dict(await conn.fetchrow(_q, month_start, tomorrow))

    return {"today": today, "week": week, "month": month}


# ---------------------------------------------------------------------------
# Time series — bucketed by hour / day / week, optionally filtered by provider
# ---------------------------------------------------------------------------

@router.get("/usage/timeseries")
async def usage_timeseries(
    start:    Optional[str] = Query(None),
    end:      Optional[str] = Query(None),
    interval: str           = Query("day"),
    provider: Optional[str] = Query(None),
):
    pool = get_pool()
    if not pool:
        return _no_db()

    now     = datetime.now(timezone.utc)
    end_dt  = datetime.fromisoformat(end)   if end   else now
    start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=7)

    if interval not in {"hour", "day", "week"}:
        interval = "day"

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                date_trunc($3, created_at)                                     AS bucket,
                provider_used,
                COUNT(*)                                                        AS requests,
                COALESCE(SUM(prompt_chars + response_chars), 0)::bigint        AS total_chars,
                COALESCE(SUM(est_cost_usd), 0.0)::float                        AS est_cost_usd,
                COALESCE(AVG(latency_ms) FILTER (WHERE status_code = 200), 0)::int AS avg_latency_ms
            FROM request_logs
            WHERE created_at >= $1 AND created_at <= $2
              AND ($4::text IS NULL OR provider_used = $4)
            GROUP BY 1, 2
            ORDER BY 1
            """,
            start_dt, end_dt, interval, provider,
        )

    return _serialize_rows(rows)


# ---------------------------------------------------------------------------
# By provider — aggregate per provider for a date range
# ---------------------------------------------------------------------------

@router.get("/usage/by-provider")
async def usage_by_provider(
    start: Optional[str] = Query(None),
    end:   Optional[str] = Query(None),
):
    pool = get_pool()
    if not pool:
        return _no_db()

    now     = datetime.now(timezone.utc)
    end_dt  = datetime.fromisoformat(end)   if end   else now
    start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=30)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                provider_used,
                COUNT(*)                                                       AS requests,
                COALESCE(SUM(prompt_chars),   0)::bigint                       AS prompt_chars,
                COALESCE(SUM(response_chars), 0)::bigint                       AS response_chars,
                COALESCE(SUM(est_prompt_tokens + est_response_tokens), 0)::bigint AS est_tokens,
                COALESCE(SUM(est_cost_usd), 0.0)::float                        AS est_cost_usd,
                COALESCE(AVG(latency_ms) FILTER (WHERE status_code = 200), 0)::int AS avg_latency_ms,
                COUNT(*) FILTER (WHERE status_code >= 500)                     AS error_count
            FROM request_logs
            WHERE created_at >= $1 AND created_at <= $2
            GROUP BY provider_used
            ORDER BY requests DESC
            """,
            start_dt, end_dt,
        )

    return _serialize_rows(rows)


# ---------------------------------------------------------------------------
# By key — aggregate per proxy key
# ---------------------------------------------------------------------------

@router.get("/usage/by-key")
async def usage_by_key(
    start: Optional[str] = Query(None),
    end:   Optional[str] = Query(None),
):
    pool = get_pool()
    if not pool:
        return _no_db()

    now     = datetime.now(timezone.utc)
    end_dt  = datetime.fromisoformat(end)   if end   else now
    start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=30)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                rl.key_id,
                pk.name                                                        AS key_name,
                pk.key_prefix,
                COUNT(*)                                                       AS requests,
                COALESCE(SUM(rl.prompt_chars + rl.response_chars), 0)::bigint AS total_chars,
                COALESCE(SUM(rl.est_cost_usd), 0.0)::float                    AS est_cost_usd
            FROM request_logs rl
            LEFT JOIN proxy_keys pk ON pk.id = rl.key_id
            WHERE rl.created_at >= $1 AND rl.created_at <= $2
            GROUP BY rl.key_id, pk.name, pk.key_prefix
            ORDER BY requests DESC
            """,
            start_dt, end_dt,
        )

    return _serialize_rows(rows)


# ---------------------------------------------------------------------------
# Recent request log
# ---------------------------------------------------------------------------

@router.get("/logs/recent")
async def logs_recent(
    limit:    int           = Query(50, le=200),
    provider: Optional[str] = Query(None),
    status:   Optional[int] = Query(None),
):
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                id, created_at,
                model_requested, provider_used,
                prompt_chars, prompt_chars_original, response_chars,
                est_prompt_tokens, est_response_tokens,
                est_cost_usd::float,
                guardrail_actions, blocked_by_guardrail,
                status_code, latency_ms,
                error_message,
                client_ip::text
            FROM request_logs
            WHERE ($1::text IS NULL OR provider_used = $1)
              AND ($2::smallint IS NULL OR status_code = $2)
            ORDER BY created_at DESC
            LIMIT $3
            """,
            provider, status, limit,
        )

    return _serialize_rows(rows)


# ---------------------------------------------------------------------------
# SSE live feed — streams new log entries in real time (Phase 5)
# ---------------------------------------------------------------------------

@router.get("/logs/stream")
async def logs_stream(request: Request):
    """Server-Sent Events endpoint — pushes new request_log rows every 2s."""
    pool = get_pool()

    async def event_generator():
        if not pool:
            yield 'data: {"error":"Database not configured"}\n\n'
            return

        # Start from the current latest ID so we only stream new entries
        async with pool.acquire() as conn:
            last_id = await conn.fetchval(
                "SELECT COALESCE(MAX(id), 0) FROM request_logs"
            ) or 0

        while True:
            if await request.is_disconnected():
                break

            try:
                async with pool.acquire() as conn:
                    rows = await conn.fetch(
                        """
                        SELECT id, created_at,
                               model_requested, provider_used,
                               prompt_chars, prompt_chars_original, response_chars,
                               est_cost_usd::float,
                               guardrail_actions, blocked_by_guardrail,
                               status_code, latency_ms,
                               client_ip::text
                        FROM request_logs
                        WHERE id > $1
                        ORDER BY id ASC
                        LIMIT 50
                        """,
                        last_id,
                    )
                    if rows:
                        last_id = rows[-1]["id"]
                        for row in rows:
                            d = dict(row)
                            for k, v in d.items():
                                if isinstance(v, datetime):
                                    d[k] = v.isoformat()
                            yield f"data: {json.dumps(d)}\n\n"
            except Exception as exc:
                logger.error("SSE stream error: %s", exc)

            await asyncio.sleep(2)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Cost breakdown
# ---------------------------------------------------------------------------

@router.get("/cost")
async def cost_breakdown(
    start: Optional[str] = Query(None),
    end:   Optional[str] = Query(None),
):
    pool = get_pool()
    if not pool:
        return _no_db()

    now     = datetime.now(timezone.utc)
    end_dt  = datetime.fromisoformat(end)   if end   else now
    start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=30)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                date_trunc('day', created_at)          AS date,
                provider_used,
                COALESCE(SUM(est_cost_usd), 0.0)::float AS est_cost_usd,
                COALESCE(SUM(est_prompt_tokens),   0)::bigint AS prompt_tokens,
                COALESCE(SUM(est_response_tokens), 0)::bigint AS response_tokens
            FROM request_logs
            WHERE created_at >= $1 AND created_at <= $2
            GROUP BY 1, 2
            ORDER BY 1
            """,
            start_dt, end_dt,
        )

    return _serialize_rows(rows)


# ---------------------------------------------------------------------------
# Alert rules — CRUD (Phase 4)
# ---------------------------------------------------------------------------

class AlertCreate(BaseModel):
    key_id:          Optional[str] = None   # None = global alert
    threshold_pct:   int                    # 1–100
    limit_type:      str                    # daily | monthly
    notify_method:   str = "dashboard"      # dashboard | webhook | both
    webhook_url:     Optional[str] = None
    cooldown_minutes: int = 60


class AlertUpdate(BaseModel):
    threshold_pct:    Optional[int]  = None
    limit_type:       Optional[str]  = None
    notify_method:    Optional[str]  = None
    webhook_url:      Optional[str]  = None
    cooldown_minutes: Optional[int]  = None
    active:           Optional[bool] = None


@router.get("/alerts")
async def list_alerts():
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                ar.id::text,
                ar.key_id::text,
                pk.name        AS key_name,
                pk.key_prefix,
                ar.threshold_pct,
                ar.limit_type,
                ar.notify_method,
                ar.webhook_url,
                ar.triggered_at,
                ar.cooldown_minutes,
                ar.active
            FROM alert_rules ar
            LEFT JOIN proxy_keys pk ON pk.id = ar.key_id
            ORDER BY ar.triggered_at DESC NULLS LAST, ar.threshold_pct ASC
            """
        )
    return _serialize_rows(rows)


@router.post("/alerts", status_code=201)
async def create_alert(body: AlertCreate):
    pool = get_pool()
    if not pool:
        return _no_db()

    if body.limit_type not in ("daily", "monthly"):
        raise Exception("limit_type must be 'daily' or 'monthly'")
    if body.notify_method not in ("dashboard", "webhook", "both"):
        raise Exception("notify_method must be 'dashboard', 'webhook', or 'both'")
    if not (1 <= body.threshold_pct <= 100):
        raise Exception("threshold_pct must be between 1 and 100")

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO alert_rules
                (key_id, threshold_pct, limit_type, notify_method, webhook_url, cooldown_minutes)
            VALUES ($1::uuid, $2, $3, $4, $5, $6)
            RETURNING id::text, key_id::text, threshold_pct, limit_type,
                      notify_method, webhook_url, triggered_at, cooldown_minutes, active
            """,
            body.key_id, body.threshold_pct, body.limit_type,
            body.notify_method, body.webhook_url, body.cooldown_minutes,
        )
    return _serialize_rows([row])[0]


@router.patch("/alerts/{alert_id}")
async def update_alert(alert_id: str, body: AlertUpdate):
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

    if body.threshold_pct    is not None: add("threshold_pct",    body.threshold_pct)
    if body.limit_type       is not None: add("limit_type",       body.limit_type)
    if body.notify_method    is not None: add("notify_method",    body.notify_method)
    if body.webhook_url      is not None: add("webhook_url",      body.webhook_url)
    if body.cooldown_minutes is not None: add("cooldown_minutes", body.cooldown_minutes)
    if body.active           is not None: add("active",           body.active)

    if not updates:
        raise Exception("No fields to update")

    params.append(alert_id)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE alert_rules SET {', '.join(updates)}
            WHERE id = ${i}::uuid
            RETURNING id::text, key_id::text, threshold_pct, limit_type,
                      notify_method, webhook_url, triggered_at, cooldown_minutes, active
            """,
            *params,
        )
    if not row:
        return JSONResponse({"error": "Alert rule not found"}, status_code=404)
    return _serialize_rows([row])[0]


@router.delete("/alerts/{alert_id}", status_code=204)
async def delete_alert(alert_id: str):
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM alert_rules WHERE id = $1::uuid", alert_id
        )
    if result == "DELETE 0":
        return JSONResponse({"error": "Alert rule not found"}, status_code=404)
