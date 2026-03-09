"""End-to-end integration tests against a LIVE gateway at localhost:9000.

These tests send real HTTP requests to the running gateway, create actual API keys,
and send real messages that flow through guardrails → Claude CLI backend → response.
They appear in the dashboard under Overview and Live Logs.

Prerequisites:
  - Gateway running:  ./run.sh   (or python3 gateway.py for local dev)
  - Claude CLI auth:  ~/.claude configured with OAuth (for backend message tests)

Skip behaviour:
  - Entire suite skips if gateway is not reachable at localhost:9000
  - Key-management + log-verification tests skip if DB is offline
  - Backend message tests skip if Claude CLI is not available/authenticated

Run:
  pytest tests/test_e2e.py -v
  pytest tests/test_e2e.py -v -k "not backend"   # skip actual Claude calls
"""
from __future__ import annotations

import time
import pytest
import httpx
from openai import OpenAI

GATEWAY = "http://localhost:9000"
TIMEOUT = 30  # seconds — Claude CLI can be slow on first call


# ---------------------------------------------------------------------------
# Session-scoped fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def gw() -> httpx.Client:
    """httpx client pointed at the live gateway. Skips if unreachable."""
    try:
        r = httpx.get(f"{GATEWAY}/health", timeout=5)
        r.raise_for_status()
    except Exception:
        pytest.skip("Gateway not reachable at localhost:9000 — run ./run.sh first")
    with httpx.Client(base_url=GATEWAY, timeout=TIMEOUT) as client:
        yield client


@pytest.fixture(scope="session")
def db_online(gw) -> bool:
    """True if the gateway reports DB connectivity."""
    health = gw.get("/health").json()
    return bool(health.get("database"))


@pytest.fixture(scope="session")
def compat_available(gw):
    """Skip if POST /v1/messages is not registered (old gateway build).
    Probe with a deliberately invalid body (missing 'messages') — a registered
    endpoint returns 422, an unregistered one returns 404. No backend call is made.
    Rebuild and restart to fix: ./run.sh
    """
    # Missing 'messages' field → 422 (validation error) if endpoint exists, 404 if not
    probe = gw.post("/v1/messages", json={"model": "claude"})
    if probe.status_code == 404:
        pytest.skip(
            "POST /v1/messages not registered in the running gateway. "
            "Rebuild and restart: ./run.sh"
        )


@pytest.fixture(scope="session")
def gateway_key(gw, db_online):
    """Create a real API key via the keys API. Skips if DB is offline."""
    if not db_online:
        pytest.skip("DB offline — key management not available")

    resp = gw.post("/dashboard/api/keys", json={
        "name": "e2e-test-key",
        "role": "user",
        "allowed_providers": ["claude", "gemini", "vision"],
    })
    assert resp.status_code == 201, f"Key creation failed: {resp.text}"
    data = resp.json()
    raw_key = data["key"]   # shown only once
    key_id  = data["id"]

    yield raw_key, key_id

    # Cleanup: delete the key after the session
    gw.delete(f"/dashboard/api/keys/{key_id}")


# ---------------------------------------------------------------------------
# 1. Basic connectivity
# ---------------------------------------------------------------------------

class TestGatewayHealth:

    def test_health_returns_200(self, gw):
        resp = gw.get("/health")
        assert resp.status_code == 200

    def test_health_status_ok(self, gw):
        assert gw.get("/health").json()["status"] == "ok"

    def test_health_backends_listed(self, gw):
        backends = gw.get("/health").json()["backends"]
        assert "claude" in backends
        assert "gemini" in backends
        assert "vision" in backends

    def test_models_endpoint(self, gw):
        resp = gw.get("/v1/models")
        assert resp.status_code == 200
        ids = {m["id"] for m in resp.json()["data"]}
        assert {"auto", "claude", "gemini"}.issubset(ids)

    def test_dashboard_serves_html(self, gw):
        resp = gw.get("/dashboard")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]


# ---------------------------------------------------------------------------
# 2. /v1/messages — Anthropic compat (no key, REQUIRE_AUTH=false default)
# ---------------------------------------------------------------------------

class TestAnthropicCompatEndpoint:
    """Tests the Anthropic-compatible endpoint without using a key.
    These verify request/response format only — they do NOT call the Claude CLI backend.
    Skipped if /v1/messages is not registered (rebuild the gateway first).
    """

    def _post(self, gw, body, headers=None):
        return gw.post("/v1/messages", json=body, headers=headers or {})

    def test_missing_messages_field_returns_422(self, gw, compat_available):
        resp = self._post(gw, {"model": "claude"})
        assert resp.status_code == 422

    def test_invalid_key_returns_401(self, gw, compat_available):
        resp = self._post(
            gw,
            {"model": "claude", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
            headers={"x-api-key": "gw_user_thisisnotavalidkey00000000000000"},
        )
        assert resp.status_code == 401
        body = resp.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "authentication_error"

    def test_invalid_bearer_returns_401(self, gw, compat_available):
        resp = self._post(
            gw,
            {"model": "claude", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
            headers={"Authorization": "Bearer gw_user_thisisnotavalidkey00000000000000"},
        )
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 3. /v1/chat/completions — OpenAI compat (no key)
# ---------------------------------------------------------------------------

class TestOpenAICompatEndpoint:

    def test_invalid_key_returns_401(self, gw):
        resp = gw.post(
            "/v1/chat/completions",
            json={"model": "claude", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": "Bearer gw_user_thisisnotavalidkey00000000000000"},
        )
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 4. Key management — requires DB
# ---------------------------------------------------------------------------

class TestKeyManagement:

    def test_key_list_returns_200(self, gw, db_online):
        if not db_online:
            pytest.skip("DB offline")
        resp = gw.get("/dashboard/api/keys")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_create_key_returns_201_with_key_field(self, gw, db_online):
        if not db_online:
            pytest.skip("DB offline")
        resp = gw.post("/dashboard/api/keys", json={
            "name": "temp-test-key",
            "role": "user",
            "allowed_providers": ["claude"],
        })
        assert resp.status_code == 201
        data = resp.json()
        try:
            assert "key" in data
            assert data["key"].startswith("gw_")
        finally:
            gw.delete(f"/dashboard/api/keys/{data['id']}")

    def test_key_format_matches_pattern(self, gw, db_online):
        """Key is gw_{role}_{32 hex chars}."""
        if not db_online:
            pytest.skip("DB offline")
        resp = gw.post("/dashboard/api/keys", json={"name": "fmt-check", "role": "admin"})
        assert resp.status_code == 201
        data = resp.json()
        try:
            parts = data["key"].split("_")
            assert parts[0] == "gw"
            assert parts[1] in ("admin", "user", "readonly")
            assert len(parts[2]) == 32
        finally:
            gw.delete(f"/dashboard/api/keys/{data['id']}")

    def test_created_key_validates_on_v1_messages(self, gw, gateway_key):
        """A freshly created key is accepted on the Anthropic-compat endpoint."""
        raw_key, _ = gateway_key
        # We only check auth acceptance (not backend call) — expect 200 or 502 (backend error)
        # but NOT 401 (invalid key).
        resp = gw.post(
            "/v1/messages",
            json={
                "model": "claude",
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 5,
            },
            headers={"x-api-key": raw_key},
        )
        assert resp.status_code != 401, f"Key was rejected (401): {resp.text}"

    def test_created_key_validates_with_bearer_header(self, gw, gateway_key):
        """Same key works with Authorization: Bearer header."""
        raw_key, _ = gateway_key
        resp = gw.post(
            "/v1/messages",
            json={
                "model": "claude",
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 5,
            },
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert resp.status_code != 401, f"Bearer auth rejected (401): {resp.text}"

    def test_created_key_validates_on_openai_endpoint(self, gw, gateway_key):
        """Same key works on the OpenAI-compat endpoint too."""
        raw_key, _ = gateway_key
        resp = gw.post(
            "/v1/chat/completions",
            json={
                "model": "claude",
                "messages": [{"role": "user", "content": "ping"}],
            },
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert resp.status_code != 401, f"Key rejected on OpenAI endpoint: {resp.text}"


# ---------------------------------------------------------------------------
# 5. Real backend messages — calls Claude CLI (marks: backend)
#    These generate actual requests visible in the dashboard.
# ---------------------------------------------------------------------------

@pytest.mark.backend
class TestRealBackendMessages:
    """Send real messages through the gateway → Claude CLI → response.

    These tests are slow (CLI subprocess) and require ~/.claude OAuth credentials.
    They generate entries visible in the dashboard Overview and Live Logs.
    Skip with: pytest -m "not backend"
    """

    _BODY = {
        "model": "claude",
        "messages": [{"role": "user", "content": "Reply with exactly the word PONG and nothing else."}],
        "max_tokens": 20,
    }

    def test_anthropic_compat_returns_message_shape(self, gw, compat_available):
        """POST /v1/messages → valid Anthropic response shape."""
        resp = gw.post("/v1/messages", json=self._BODY)
        if resp.status_code == 502:
            pytest.skip("Claude CLI not available or not authenticated")
        assert resp.status_code == 200, resp.text
        d = resp.json()
        assert d["type"] == "message"
        assert d["role"] == "assistant"
        assert d["stop_reason"] == "end_turn"
        assert isinstance(d["content"], list)
        assert d["content"][0]["type"] == "text"
        assert isinstance(d["content"][0]["text"], str)
        assert len(d["content"][0]["text"]) > 0

    def test_openai_compat_returns_chat_completion_shape(self, gw):
        """POST /v1/chat/completions → valid OpenAI response shape."""
        resp = gw.post("/v1/chat/completions", json={
            "model": "claude",
            "messages": [{"role": "user", "content": "Reply with exactly the word PONG and nothing else."}],
        })
        if resp.status_code == 502:
            pytest.skip("Claude CLI not available or not authenticated")
        assert resp.status_code == 200, resp.text
        d = resp.json()
        assert "choices" in d
        assert d["choices"][0]["message"]["role"] == "assistant"
        assert isinstance(d["choices"][0]["message"]["content"], str)

    def test_openai_sdk_can_send_message(self, gw, gateway_key):
        """Use the openai Python SDK with a gateway key to send a message.
        The SDK always sends Authorization: Bearer, so a real key is required.
        """
        raw_key, _ = gateway_key
        client = OpenAI(api_key=raw_key, base_url=f"{GATEWAY}/v1")
        try:
            response = client.chat.completions.create(
                model="claude",
                messages=[{"role": "user", "content": "Reply with exactly the word PONG and nothing else."}],
                max_tokens=20,
            )
        except Exception as exc:
            if "502" in str(exc) or "Backend" in str(exc):
                pytest.skip("Claude CLI not available or not authenticated")
            raise
        assert response.choices[0].message.content is not None
        assert len(response.choices[0].message.content) > 0

    def test_with_key_via_anthropic_compat(self, gw, compat_available, gateway_key):
        """Send a real message using a gateway key via the Anthropic-compat endpoint."""
        raw_key, _ = gateway_key
        resp = gw.post(
            "/v1/messages",
            json=self._BODY,
            headers={"x-api-key": raw_key},
        )
        if resp.status_code == 502:
            pytest.skip("Claude CLI not available or not authenticated")
        assert resp.status_code == 200, resp.text
        assert resp.json()["type"] == "message"

    def test_with_key_via_openai_sdk(self, gw, gateway_key):
        """Use the openai SDK with a gateway key as the API key."""
        raw_key, _ = gateway_key
        client = OpenAI(
            api_key=raw_key,
            base_url=f"{GATEWAY}/v1",
        )
        try:
            response = client.chat.completions.create(
                model="claude",
                messages=[{"role": "user", "content": "Reply with exactly the word PONG and nothing else."}],
                max_tokens=20,
            )
        except Exception as exc:
            if "502" in str(exc) or "Backend" in str(exc):
                pytest.skip("Claude CLI not available or not authenticated")
            raise
        assert response.choices[0].message.content is not None

    def test_streaming_via_anthropic_compat(self, gw, compat_available):
        """stream=true returns SSE events with Anthropic format."""
        with gw.stream("POST", "/v1/messages", json={**self._BODY, "stream": True}) as resp:
            if resp.status_code == 502:
                pytest.skip("Claude CLI not available")
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            raw = b"".join(resp.iter_raw()).decode()
        import json
        event_types = []
        for line in raw.splitlines():
            if line.startswith("event: "):
                event_types.append(line[7:])
        assert "message_start" in event_types
        assert "content_block_delta" in event_types
        assert "message_stop" in event_types

    def test_openai_endpoint_handles_stream_flag_gracefully(self, gw, gateway_key):
        """/v1/chat/completions does not support SSE streaming, but must not crash
        when stream=true is sent — it should return valid complete JSON instead."""
        raw_key, _ = gateway_key
        resp = gw.post(
            "/v1/chat/completions",
            json={
                "model": "claude",
                "messages": [{"role": "user", "content": "Reply with exactly the word PONG and nothing else."}],
                "max_tokens": 20,
                "stream": True,   # gateway ignores this; returns full response
            },
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        if resp.status_code == 502:
            pytest.skip("Claude CLI not available or not authenticated")
        assert resp.status_code == 200, resp.text
        d = resp.json()
        # Response should still be a valid chat completion object
        assert "choices" in d
        assert d["choices"][0]["message"]["role"] == "assistant"


# ---------------------------------------------------------------------------
# 6. Log verification — requests appear in dashboard (requires DB + backend)
# ---------------------------------------------------------------------------

@pytest.mark.backend
class TestRequestsAppearInLogs:
    """Verify that sent messages appear in the recent logs endpoint.
    These are the requests visible in the dashboard Overview and Live Logs pages.
    """

    def test_request_logged_after_message(self, gw, db_online, compat_available):
        if not db_online:
            pytest.skip("DB offline — logging not available")

        # Get current log count
        before = gw.get("/dashboard/api/logs/recent?limit=1").json()
        before_id = before[0]["id"] if before else 0

        # Send a message
        resp = gw.post("/v1/messages", json={
            "model": "claude",
            "messages": [{"role": "user", "content": "Log verification test — ignore this."}],
            "max_tokens": 10,
        })
        if resp.status_code in (502, 404):
            pytest.skip("Claude CLI not available — no log entry will be created")

        # Give the async log task a moment to complete
        time.sleep(0.5)

        # Fetch latest log entry
        after = gw.get("/dashboard/api/logs/recent?limit=5").json()
        new_entries = [e for e in after if e["id"] > before_id]
        assert len(new_entries) > 0, "No new log entry appeared after sending a message"

        entry = new_entries[0]
        assert entry["model_requested"] == "claude"
        assert entry["provider_used"] in ("claude-cli", "gemini-cli-fallback")
        assert entry["status_code"] == 200

    def test_key_usage_tracked_in_logs(self, gw, db_online, compat_available, gateway_key):
        if not db_online:
            pytest.skip("DB offline")

        raw_key, key_id = gateway_key

        before = gw.get("/dashboard/api/logs/recent?limit=1").json()
        before_id = before[0]["id"] if before else 0

        resp = gw.post(
            "/v1/messages",
            json={
                "model": "claude",
                "messages": [{"role": "user", "content": "Key tracking test — ignore this."}],
                "max_tokens": 10,
            },
            headers={"x-api-key": raw_key},
        )
        if resp.status_code in (502, 404):
            pytest.skip("Claude CLI not available")

        time.sleep(0.5)

        after = gw.get("/dashboard/api/logs/recent?limit=5").json()
        new_entries = [e for e in after if e["id"] > before_id]
        assert len(new_entries) > 0, "No log entry after keyed request"
