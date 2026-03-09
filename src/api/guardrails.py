"""Guardrails management API — CRUD for rules, violation log, stats, and rule testing."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone, timedelta
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.db.pool import get_pool
from src.guardrails.engine import invalidate_cache

logger = logging.getLogger(__name__)
router = APIRouter()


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

class RuleCreate(BaseModel):
    name: str
    category: str           # secret | pii | custom_regex | injection
    action: str             # redact | block
    pattern: Optional[str] = None
    replacement: Optional[str] = "[REDACTED]"
    description: Optional[str] = None
    severity: str           # low | medium | high | critical
    priority: int = 100


class RuleUpdate(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None
    action: Optional[str] = None
    pattern: Optional[str] = None
    replacement: Optional[str] = None
    description: Optional[str] = None
    severity: Optional[str] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = None


class RuleTest(BaseModel):
    test_input: str


# ---------------------------------------------------------------------------
# List rules (with match counts from last 30 days)
# ---------------------------------------------------------------------------

@router.get("/guardrails")
async def list_rules():
    pool = get_pool()
    if not pool:
        return _no_db()

    now = datetime.now(timezone.utc)
    month_ago = now - timedelta(days=30)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                gr.id::text,
                gr.name,
                gr.category,
                gr.action,
                gr.pattern,
                gr.replacement,
                gr.description,
                gr.severity,
                gr.enabled,
                gr.priority,
                gr.created_at,
                gr.updated_at,
                COUNT(gv.id) FILTER (WHERE gv.created_at >= $1)  AS matches_30d,
                MAX(gv.created_at)                                AS last_triggered
            FROM guardrail_rules gr
            LEFT JOIN guardrail_violations gv ON gv.rule_id = gr.id
            GROUP BY gr.id
            ORDER BY gr.priority ASC, gr.created_at ASC
            """,
            month_ago,
        )
    return _serialize(rows)


# ---------------------------------------------------------------------------
# Create rule
# ---------------------------------------------------------------------------

@router.post("/guardrails", status_code=201)
async def create_rule(body: RuleCreate):
    pool = get_pool()
    if not pool:
        return _no_db()

    _validate_rule(body.category, body.action, body.pattern)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO guardrail_rules
                (name, category, action, pattern, replacement, description, severity, priority)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING id::text, name, category, action, pattern, replacement,
                      description, severity, enabled, priority, created_at, updated_at
            """,
            body.name, body.category, body.action, body.pattern,
            body.replacement, body.description, body.severity, body.priority,
        )

    invalidate_cache()
    return _serialize([row])[0]


# ---------------------------------------------------------------------------
# Update rule
# ---------------------------------------------------------------------------

@router.patch("/guardrails/{rule_id}")
async def update_rule(rule_id: str, body: RuleUpdate):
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

    if body.name      is not None: add("name",        body.name)
    if body.category  is not None: add("category",    body.category)
    if body.action    is not None: add("action",      body.action)
    if body.pattern   is not None: add("pattern",     body.pattern)
    if body.replacement is not None: add("replacement", body.replacement)
    if body.description is not None: add("description", body.description)
    if body.severity  is not None: add("severity",    body.severity)
    if body.enabled   is not None: add("enabled",     body.enabled)
    if body.priority  is not None: add("priority",    body.priority)

    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")

    add("updated_at", datetime.now(timezone.utc))
    params.append(rule_id)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE guardrail_rules SET {', '.join(updates)}
            WHERE id = ${i}::uuid
            RETURNING id::text, name, category, action, pattern, replacement,
                      description, severity, enabled, priority, created_at, updated_at
            """,
            *params,
        )

    if not row:
        raise HTTPException(status_code=404, detail="Rule not found")

    invalidate_cache()
    return _serialize([row])[0]


# ---------------------------------------------------------------------------
# Delete rule
# ---------------------------------------------------------------------------

@router.delete("/guardrails/{rule_id}", status_code=204)
async def delete_rule(rule_id: str):
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM guardrail_rules WHERE id = $1::uuid",
            rule_id,
        )

    if result == "DELETE 0":
        raise HTTPException(status_code=404, detail="Rule not found")

    invalidate_cache()


# ---------------------------------------------------------------------------
# Test rule against sample text
# ---------------------------------------------------------------------------

@router.post("/guardrails/{rule_id}/test")
async def test_rule(rule_id: str, body: RuleTest):
    pool = get_pool()
    if not pool:
        return _no_db()

    async with pool.acquire() as conn:
        rule = await conn.fetchrow(
            "SELECT pattern, replacement, category FROM guardrail_rules WHERE id = $1::uuid",
            rule_id,
        )

    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")

    if rule["category"] == "injection":
        return {"matches": [], "note": "Injection rules use LLM classification — not testable with regex."}

    pattern = rule["pattern"]
    if not pattern:
        return {"matches": []}

    try:
        compiled = re.compile(pattern, re.DOTALL)
    except re.error as exc:
        raise HTTPException(status_code=400, detail=f"Invalid regex: {exc}")

    matches = []
    replacement = rule["replacement"] or "[REDACTED]"
    for m in compiled.finditer(body.test_input):
        matches.append({
            "matched_text": m.group(0),
            "start": m.start(),
            "end": m.end(),
            "replacement": replacement,
        })

    return {"matches": matches}


# ---------------------------------------------------------------------------
# Violation log
# ---------------------------------------------------------------------------

@router.get("/guardrails/violations")
async def violations_log(
    limit:    int           = Query(50, le=200),
    rule_id:  Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    start:    Optional[str] = Query(None),
    end:      Optional[str] = Query(None),
):
    pool = get_pool()
    if not pool:
        return _no_db()

    now = datetime.now(timezone.utc)
    end_dt   = datetime.fromisoformat(end)   if end   else now
    start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=30)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                gv.id,
                gv.created_at,
                gv.action_taken,
                gv.matched_text,
                gv.match_location,
                gv.replacement_text,
                gr.name          AS rule_name,
                gr.category,
                gr.severity,
                gv.request_log_id
            FROM guardrail_violations gv
            JOIN guardrail_rules gr ON gr.id = gv.rule_id
            WHERE gv.created_at >= $1 AND gv.created_at <= $2
              AND ($3::uuid IS NULL OR gv.rule_id = $3::uuid)
              AND ($4::text IS NULL OR gr.severity = $4)
            ORDER BY gv.created_at DESC
            LIMIT $5
            """,
            start_dt, end_dt, rule_id, severity, limit,
        )

    return _serialize(rows)


# ---------------------------------------------------------------------------
# Guardrails stats
# ---------------------------------------------------------------------------

@router.get("/guardrails/stats")
async def guardrails_stats():
    pool = get_pool()
    if not pool:
        return _no_db()

    now = datetime.now(timezone.utc)
    month_ago = now - timedelta(days=30)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    async with pool.acquire() as conn:
        # Violations per rule (last 30 days)
        by_rule = await conn.fetch(
            """
            SELECT gr.id::text AS rule_id, gr.name AS rule_name, gr.category, gr.severity,
                   COUNT(gv.id) AS violations
            FROM guardrail_rules gr
            LEFT JOIN guardrail_violations gv ON gv.rule_id = gr.id AND gv.created_at >= $1
            GROUP BY gr.id
            ORDER BY violations DESC
            """,
            month_ago,
        )

        # Daily trend (last 30 days)
        by_day = await conn.fetch(
            """
            SELECT date_trunc('day', created_at) AS day,
                   COUNT(*) AS violations,
                   COUNT(*) FILTER (WHERE action_taken = 'blocked') AS blocked
            FROM guardrail_violations
            WHERE created_at >= $1
            GROUP BY 1
            ORDER BY 1
            """,
            month_ago,
        )

        # By category
        by_category = await conn.fetch(
            """
            SELECT gr.category, COUNT(gv.id) AS violations
            FROM guardrail_rules gr
            LEFT JOIN guardrail_violations gv ON gv.rule_id = gr.id AND gv.created_at >= $1
            GROUP BY gr.category
            """,
            month_ago,
        )

        # Today's totals
        today = await conn.fetchrow(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE action_taken = 'blocked') AS blocked,
                   COUNT(*) FILTER (WHERE action_taken = 'redacted') AS redacted
            FROM guardrail_violations
            WHERE created_at >= $1
            """,
            today_start,
        )

    return {
        "by_rule":     _serialize(by_rule),
        "by_day":      _serialize(by_day),
        "by_category": _serialize(by_category),
        "today":       dict(today),
    }


# ---------------------------------------------------------------------------
# Validation helper
# ---------------------------------------------------------------------------

def _validate_rule(category: str, action: str, pattern: Optional[str]) -> None:
    valid_categories = {"secret", "pii", "custom_regex", "injection"}
    valid_actions    = {"redact", "block"}

    if category not in valid_categories:
        raise HTTPException(400, f"category must be one of {sorted(valid_categories)}")
    if action not in valid_actions:
        raise HTTPException(400, f"action must be one of {sorted(valid_actions)}")
    if category != "injection" and not pattern:
        raise HTTPException(400, "pattern is required for non-injection rules")
    if pattern:
        try:
            re.compile(pattern, re.DOTALL)
        except re.error as exc:
            raise HTTPException(400, f"Invalid regex pattern: {exc}")
