"""GitHub webhook endpoint — auto-triggers agent runs on push events."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from src.agents import executor
from src.config import GITHUB_WEBHOOK_SECRET
from src.db.pool import get_pool

logger = logging.getLogger(__name__)
router = APIRouter()


def _verify_signature(body: bytes, signature: str) -> bool:
    """Verify X-Hub-Signature-256 HMAC header."""
    if not GITHUB_WEBHOOK_SECRET:
        return True  # No secret configured → accept all (insecure, warn in startup)
    expected = "sha256=" + hmac.new(
        GITHUB_WEBHOOK_SECRET.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


@router.post("/v1/webhooks/github")
async def github_webhook(request: Request):
    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")

    if not _verify_signature(body, signature):
        raise HTTPException(401, "Invalid webhook signature")

    event = request.headers.get("X-GitHub-Event", "")
    if event != "push":
        # Only handle push events; acknowledge others silently
        return {"ok": True, "event": event, "handled": False}

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON payload")

    repo_full_name = payload.get("repository", {}).get("full_name", "")
    commit_sha = payload.get("after", "HEAD")
    ref = payload.get("ref", "")

    if not repo_full_name:
        raise HTTPException(400, "Missing repository.full_name in payload")

    pool = get_pool()
    if not pool:
        return {"ok": True, "triggered": 0, "reason": "Database unavailable"}

    # Find all active agents that have a github_push trigger for this repo
    async with pool.acquire() as conn:
        agents = await conn.fetch(
            """
            SELECT id, name, model, system_prompt, tools_json, max_iterations, timeout_s,
                   trigger_json
            FROM agents
            WHERE active = TRUE
              AND trigger_json ? 'github_push'
            """
        )

    triggered = []
    for agent_row in agents:
        trigger_cfg = agent_row["trigger_json"] or {}
        if isinstance(trigger_cfg, str):
            trigger_cfg = json.loads(trigger_cfg)
        repos = trigger_cfg.get("github_push", {}).get("repos", [])
        if repos and repo_full_name not in repos:
            continue  # This agent watches different repos

        task = (
            f"Audit commit {commit_sha[:12]} in {repo_full_name} (ref: {ref}). "
            "Fetch the commit diff, run security analysis, and produce a detailed report."
        )
        agent = {
            "id": str(agent_row["id"]),
            "name": agent_row["name"],
            "model": agent_row["model"],
            "system_prompt": agent_row["system_prompt"],
            "tools_json": (
                json.loads(agent_row["tools_json"])
                if isinstance(agent_row["tools_json"], str)
                else agent_row["tools_json"] or []
            ),
            "max_iterations": agent_row["max_iterations"],
            "timeout_s": agent_row["timeout_s"],
        }

        async with pool.acquire() as conn:
            run_row = await conn.fetchrow(
                "INSERT INTO agent_runs (agent_id, task, status) VALUES ($1, $2, 'queued') RETURNING id",
                agent_row["id"], task,
            )
        run_id = str(run_row["id"])
        executor.start_run(run_id, agent, task, workspace_id=None)
        triggered.append({"run_id": run_id, "agent": agent_row["name"]})
        logger.info("Webhook triggered agent '%s' run=%s for %s@%s",
                    agent_row["name"], run_id, repo_full_name, commit_sha[:12])

    return {
        "ok": True,
        "repo": repo_full_name,
        "commit": commit_sha[:12],
        "triggered": triggered,
    }
