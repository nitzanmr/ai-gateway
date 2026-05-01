"""Agent storage & execution API.

Dashboard CRUD endpoints:
  GET    /dashboard/api/agents
  GET    /dashboard/api/agents/{id}
  DELETE /dashboard/api/agents/{id}
  POST   /dashboard/api/agents/sync

  GET    /dashboard/api/workspaces
  GET    /dashboard/api/workspaces/{id}
  POST   /dashboard/api/workspaces
  PATCH  /dashboard/api/workspaces/{id}
  DELETE /dashboard/api/workspaces/{id}

Runtime endpoints:
  POST   /v1/agents/{name}/run
  GET    /v1/runs/{run_id}
  DELETE /v1/runs/{run_id}          (cancel)
"""
from __future__ import annotations

import json
import logging
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.agents import executor
from src.agents.sync import sync_from_git
from src.config import AGENT_REPO_BRANCH, AGENT_REPO_URL
from src.db.pool import get_pool

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pool_or_503():
    pool = get_pool()
    if not pool:
        raise HTTPException(503, "Database unavailable")
    return pool


def _parse_tools(row_tools) -> list:
    if isinstance(row_tools, list):
        return row_tools
    if isinstance(row_tools, str):
        return json.loads(row_tools)
    return []


def _fmt_agent(row: dict) -> dict:
    d = dict(row)
    d["tools_json"] = _parse_tools(d.get("tools_json", []))
    d["trigger_json"] = d.get("trigger_json") or {}
    if isinstance(d["trigger_json"], str):
        d["trigger_json"] = json.loads(d["trigger_json"])
    for k in ("id", "created_at", "updated_at"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    return d


def _fmt_run(row: dict) -> dict:
    d = dict(row)
    for k in ("id", "agent_id", "workspace_id", "key_id",
              "started_at", "finished_at", "created_at"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    return d


def _fmt_step(row: dict) -> dict:
    d = dict(row)
    for k in ("id", "run_id", "created_at"):
        if d.get(k) is not None:
            d[k] = str(d[k])
    if isinstance(d.get("tool_input"), str):
        try:
            d["tool_input"] = json.loads(d["tool_input"])
        except Exception:
            pass
    return d


# ---------------------------------------------------------------------------
# Agent registry endpoints (dashboard)
# ---------------------------------------------------------------------------

@router.get("/dashboard/api/agents")
async def list_agents():
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT a.*,
                   (SELECT COUNT(*) FROM agent_runs r WHERE r.agent_id = a.id) AS run_count,
                   (SELECT MAX(r.created_at) FROM agent_runs r WHERE r.agent_id = a.id) AS last_run_at
            FROM agents a
            ORDER BY a.name
            """
        )
    return [_fmt_agent(dict(r)) for r in rows]


@router.get("/dashboard/api/agents/{agent_id}")
async def get_agent(agent_id: str):
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM agents WHERE id = $1", agent_id)
    if not row:
        raise HTTPException(404, "Agent not found")
    return _fmt_agent(dict(row))


@router.delete("/dashboard/api/agents/{agent_id}", status_code=204)
async def delete_agent(agent_id: str):
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE agents SET active = FALSE, updated_at = NOW() WHERE id = $1",
            agent_id,
        )
    if result == "UPDATE 0":
        raise HTTPException(404, "Agent not found")


@router.post("/dashboard/api/agents/sync")
async def sync_agents():
    if not AGENT_REPO_URL:
        raise HTTPException(400, "AGENT_REPO_URL is not configured")
    try:
        n = await sync_from_git(AGENT_REPO_URL, AGENT_REPO_BRANCH)
    except Exception as exc:
        raise HTTPException(500, f"Sync failed: {exc}")
    return {"synced": n, "repo": AGENT_REPO_URL}


# ---------------------------------------------------------------------------
# Workspace endpoints (dashboard)
# ---------------------------------------------------------------------------

class WorkspaceCreate(BaseModel):
    name: str
    description: Optional[str] = None


class WorkspacePatch(BaseModel):
    state: Optional[dict] = None
    description: Optional[str] = None


@router.get("/dashboard/api/workspaces")
async def list_workspaces():
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, description, updated_at, created_at, "
            "(SELECT COUNT(*) FROM jsonb_object_keys(state)) AS key_count "
            "FROM agent_workspaces "
            "ORDER BY updated_at DESC"
        )
    return [
        {
            "id": str(r["id"]),
            "name": r["name"],
            "description": r["description"],
            "updated_at": str(r["updated_at"]),
            "created_at": str(r["created_at"]),
            "key_count": r["key_count"],
        }
        for r in rows
    ]


@router.get("/dashboard/api/workspaces/{ws_id}")
async def get_workspace(ws_id: str):
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM agent_workspaces WHERE id = $1", ws_id
        )
    if not row:
        raise HTTPException(404, "Workspace not found")
    d = dict(row)
    d["id"] = str(d["id"])
    d["state"] = d["state"] if isinstance(d["state"], dict) else json.loads(d["state"] or "{}")
    for k in ("created_at", "updated_at"):
        d[k] = str(d[k])
    return d


@router.post("/dashboard/api/workspaces", status_code=201)
async def create_workspace(body: WorkspaceCreate):
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO agent_workspaces (name, description) VALUES ($1, $2) RETURNING id",
            body.name, body.description,
        )
    return {"id": str(row["id"]), "name": body.name}


@router.patch("/dashboard/api/workspaces/{ws_id}")
async def patch_workspace(ws_id: str, body: WorkspacePatch):
    pool = _pool_or_503()
    updates = {}
    if body.state is not None:
        updates["state"] = json.dumps(body.state)
    if body.description is not None:
        updates["description"] = body.description
    if not updates:
        raise HTTPException(400, "Nothing to update")
    sets = ", ".join(f"{k} = ${i+2}" for i, k in enumerate(updates))
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"UPDATE agent_workspaces SET {sets}, updated_at = NOW() WHERE id = $1",
            ws_id, *updates.values(),
        )
    if result == "UPDATE 0":
        raise HTTPException(404, "Workspace not found")
    return {"ok": True}


@router.delete("/dashboard/api/workspaces/{ws_id}", status_code=204)
async def delete_workspace(ws_id: str):
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM agent_workspaces WHERE id = $1", ws_id
        )
    if result == "DELETE 0":
        raise HTTPException(404, "Workspace not found")


# ---------------------------------------------------------------------------
# Run endpoints (public API)
# ---------------------------------------------------------------------------

class RunRequest(BaseModel):
    task: str
    workspace: Optional[str] = None  # workspace name (creates if not exists)


@router.post("/v1/agents/{agent_name}/run", status_code=202)
async def start_agent_run(agent_name: str, body: RunRequest, request: Request):
    pool = _pool_or_503()

    async with pool.acquire() as conn:
        agent_row = await conn.fetchrow(
            "SELECT id, name, model, system_prompt, tools_json, max_iterations, timeout_s "
            "FROM agents WHERE name = $1 AND active = TRUE",
            agent_name,
        )
        if not agent_row:
            raise HTTPException(404, f"Agent '{agent_name}' not found or inactive")

        agent = _fmt_agent(dict(agent_row))
        workspace_id = None

        if body.workspace:
            ws_row = await conn.fetchrow(
                "SELECT id FROM agent_workspaces WHERE name = $1", body.workspace
            )
            if ws_row:
                workspace_id = str(ws_row["id"])
            else:
                new_ws = await conn.fetchrow(
                    "INSERT INTO agent_workspaces (name) VALUES ($1) RETURNING id",
                    body.workspace,
                )
                workspace_id = str(new_ws["id"])

        # Create run record
        run_row = await conn.fetchrow(
            """
            INSERT INTO agent_runs (agent_id, workspace_id, task, status)
            VALUES ($1, $2, $3, 'queued')
            RETURNING id
            """,
            agent["id"], workspace_id, body.task,
        )
        run_id = str(run_row["id"])

    # Launch background execution task
    executor.start_run(run_id, agent, body.task,
                       UUID(workspace_id) if workspace_id else None)

    return {
        "run_id": run_id,
        "status": "queued",
        "agent": agent_name,
        "workspace": body.workspace,
    }


@router.get("/v1/runs/{run_id}")
async def get_run(run_id: str):
    pool = _pool_or_503()
    async with pool.acquire() as conn:
        run_row = await conn.fetchrow(
            """
            SELECT r.*, a.name AS agent_name
            FROM agent_runs r
            JOIN agents a ON r.agent_id = a.id
            WHERE r.id = $1
            """,
            run_id,
        )
        if not run_row:
            raise HTTPException(404, "Run not found")
        steps = await conn.fetch(
            "SELECT * FROM agent_run_steps WHERE run_id = $1 ORDER BY step_num",
            run_id,
        )

    result = _fmt_run(dict(run_row))
    result["steps"] = [_fmt_step(dict(s)) for s in steps]
    return result


@router.get("/dashboard/api/runs")
async def list_runs(agent_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50):
    pool = _pool_or_503()
    conditions = []
    params = []
    if agent_id:
        params.append(agent_id)
        conditions.append(f"r.agent_id = ${len(params)}")
    if status:
        params.append(status)
        conditions.append(f"r.status = ${len(params)}")
    params.append(limit)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT r.*, a.name AS agent_name
            FROM agent_runs r
            JOIN agents a ON r.agent_id = a.id
            {where}
            ORDER BY r.created_at DESC
            LIMIT ${len(params)}
            """,
            *params,
        )
    return [_fmt_run(dict(r)) for r in rows]


@router.delete("/v1/runs/{run_id}", status_code=202)
async def cancel_run(run_id: str):
    was_running = executor.cancel_run(run_id)
    pool = get_pool()
    if pool:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE agent_runs SET status = 'cancelled', finished_at = NOW() "
                "WHERE id = $1 AND status IN ('queued', 'running')",
                run_id,
            )
    return {"run_id": run_id, "cancelled": was_running}
