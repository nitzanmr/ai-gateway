"""Shared fixtures for AI Gateway tests.

Design notes:
- DATABASE_URL is unset, so init_pool() exits early (pool = None).
  The gateway works in degraded mode: no DB logging, guardrail rules empty.
- Backend calls (claude, gemini, vision) are mocked so no CLI processes spawn.
- asyncio.create_task (used for fire-and-forget DB logging) is also mocked
  so tests don't need a running event loop background worker.
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


# ---------------------------------------------------------------------------
# Test client — uses FastAPI's built-in TestClient (sync).
# DATABASE_URL is not set, so no DB is needed.
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def app():
    import gateway
    return gateway.app


@pytest.fixture(scope="session")
def client(app):
    from fastapi.testclient import TestClient
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


# ---------------------------------------------------------------------------
# Backend mocks (patch at the call site in chat.py)
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_claude():
    with patch("src.api.chat.call_claude", new_callable=AsyncMock) as m:
        m.return_value = "Claude response text"
        yield m


@pytest.fixture
def mock_gemini():
    with patch("src.api.chat.call_gemini", new_callable=AsyncMock) as m:
        m.return_value = "Gemini response text"
        yield m


@pytest.fixture
def mock_vision():
    with patch("src.api.chat.call_vision", new_callable=AsyncMock) as m:
        m.return_value = ("Vision response text", {"prompt_tokens": 10, "completion_tokens": 20})
        yield m


# ---------------------------------------------------------------------------
# Suppress fire-and-forget DB logging tasks in chat tests.
# Without this, asyncio.create_task may emit warnings in some test runners.
# ---------------------------------------------------------------------------

@pytest.fixture
def no_logging():
    with patch("src.api.chat.asyncio.create_task") as m:
        yield m


# ---------------------------------------------------------------------------
# Guardrails engine rule injection helpers
# ---------------------------------------------------------------------------

# A small set of representative rules used in engine unit tests.
SAMPLE_RULES = [
    {
        "id": "aaaaaaaa-0000-0000-0000-000000000001",
        "name": "AWS Access Key",
        "category": "secret",
        "action": "redact",
        "pattern": r"AKIA[0-9A-Z]{16}",
        "replacement": "[REDACTED_AWS_KEY]",
        "severity": "critical",
        "priority": 10,
    },
    {
        "id": "aaaaaaaa-0000-0000-0000-000000000002",
        "name": "GitHub Classic Token",
        "category": "secret",
        "action": "redact",
        "pattern": r"ghp_[A-Za-z0-9_]{36}",
        "replacement": "[REDACTED_GH_TOKEN]",
        "severity": "critical",
        "priority": 12,
    },
    {
        "id": "aaaaaaaa-0000-0000-0000-000000000003",
        "name": "Email Address",
        "category": "pii",
        "action": "redact",
        "pattern": r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
        "replacement": "[REDACTED_EMAIL]",
        "severity": "high",
        "priority": 60,
    },
    {
        "id": "aaaaaaaa-0000-0000-0000-000000000004",
        "name": "US SSN",
        "category": "pii",
        "action": "redact",
        "pattern": r"\b\d{3}-\d{2}-\d{4}\b",
        "replacement": "[REDACTED_SSN]",
        "severity": "critical",
        "priority": 62,
    },
    {
        "id": "aaaaaaaa-0000-0000-0000-000000000005",
        "name": "Block Trigger",
        "category": "custom_regex",
        "action": "block",
        "pattern": r"\bBLOCK_THIS_REQUEST\b",
        "replacement": None,
        "severity": "high",
        "priority": 50,
    },
]


@pytest.fixture
def inject_rules(monkeypatch):
    """Inject SAMPLE_RULES into the engine cache so DB is not needed."""
    import src.guardrails.engine as engine
    monkeypatch.setattr(engine, "_rule_cache", SAMPLE_RULES)
    monkeypatch.setattr(engine, "_rule_cache_ts", float("inf"))


@pytest.fixture
def shadow_off(monkeypatch):
    """Disable shadow mode so redactions + blocks are actually applied."""
    import src.guardrails.engine as engine
    monkeypatch.setattr(engine, "SHADOW_MODE", False)


@pytest.fixture
def shadow_on(monkeypatch):
    """Ensure shadow mode is on (violations logged, no modification)."""
    import src.guardrails.engine as engine
    monkeypatch.setattr(engine, "SHADOW_MODE", True)


@pytest.fixture
def shadow_off_compat(monkeypatch):
    """Disable shadow mode in the anthropic_compat module scope.

    anthropic_compat imports SHADOW_MODE directly from src.config, so patching
    the engine module alone is not enough — both must be patched for full effect.
    """
    monkeypatch.setattr("src.api.anthropic_compat.SHADOW_MODE", False)


@pytest.fixture
def no_injection(monkeypatch):
    """Disable LLM injection detection so tests don't spawn gemini CLI."""
    import src.guardrails.engine as engine
    monkeypatch.setattr(engine, "INJECTION_DETECTION_ENABLED", False)


@pytest.fixture
def no_guardrails(monkeypatch):
    """Replace guardrails.scan with a passthrough (no scanning at all)."""
    async def _passthrough(system, prompt, is_internal=False):
        return system, prompt, [], False
    monkeypatch.setattr("src.api.chat.guardrails.scan", _passthrough)
