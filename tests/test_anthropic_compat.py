"""Tests for POST /v1/messages — Anthropic Messages API compatibility endpoint.

Covers:
- Helper unit tests: _flatten_content, _parse_anthropic_messages, _sse_events
- Integration: response shape, routing, auth (x-api-key + Bearer), guardrails,
  backend errors, streaming, content block formats.
"""
from __future__ import annotations

import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

URL = "/v1/messages"
_BASE_BODY = {
    "model": "claude",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 100,
}


# ---------------------------------------------------------------------------
# Local fixtures — patch at anthropic_compat call sites
# ---------------------------------------------------------------------------

@pytest.fixture
def no_guardrails_compat(monkeypatch):
    """Passthrough guardrails for the anthropic_compat module."""
    async def _passthrough(system, prompt, is_internal=False):
        return system, prompt, [], False
    monkeypatch.setattr("src.api.anthropic_compat.guardrails.scan", _passthrough)


@pytest.fixture
def no_logging_compat(monkeypatch):
    """Suppress fire-and-forget asyncio.create_task in anthropic_compat."""
    monkeypatch.setattr("src.api.anthropic_compat.asyncio.create_task", MagicMock())


# ---------------------------------------------------------------------------
# _flatten_content
# ---------------------------------------------------------------------------

class TestFlattenContent:

    def test_string_passthrough(self):
        from src.api.anthropic_compat import _flatten_content
        assert _flatten_content("hello world") == "hello world"

    def test_list_of_text_dicts(self):
        from src.api.anthropic_compat import _flatten_content
        content = [{"type": "text", "text": "foo"}, {"type": "text", "text": "bar"}]
        assert _flatten_content(content) == "foo bar"

    def test_list_of_pydantic_blocks(self):
        from src.api.anthropic_compat import _flatten_content, AnthropicContentBlock
        blocks = [
            AnthropicContentBlock(type="text", text="hello"),
            AnthropicContentBlock(type="text", text="world"),
        ]
        assert _flatten_content(blocks) == "hello world"

    def test_dict_with_no_text_yields_empty_string(self):
        from src.api.anthropic_compat import _flatten_content
        assert _flatten_content([{"type": "image"}]) == ""

    def test_empty_list_yields_empty_string(self):
        from src.api.anthropic_compat import _flatten_content
        assert _flatten_content([]) == ""


# ---------------------------------------------------------------------------
# _parse_anthropic_messages
# ---------------------------------------------------------------------------

class TestParseAnthropicMessages:

    def test_system_from_top_level_field(self):
        from src.api.anthropic_compat import _parse_anthropic_messages, AnthropicRequest
        body = AnthropicRequest(
            model="claude",
            messages=[{"role": "user", "content": "hi"}],
            system="You are helpful.",
        )
        system, prompt = _parse_anthropic_messages(body)
        assert system == "You are helpful."
        assert prompt == "hi"

    def test_no_system_field_yields_empty(self):
        from src.api.anthropic_compat import _parse_anthropic_messages, AnthropicRequest
        body = AnthropicRequest(model="claude", messages=[{"role": "user", "content": "hi"}])
        system, prompt = _parse_anthropic_messages(body)
        assert system == ""

    def test_last_user_message_used(self):
        from src.api.anthropic_compat import _parse_anthropic_messages, AnthropicRequest
        body = AnthropicRequest(
            model="claude",
            messages=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "second"},
            ],
        )
        _, prompt = _parse_anthropic_messages(body)
        assert prompt == "second"

    def test_no_user_messages_yields_empty_prompt(self):
        from src.api.anthropic_compat import _parse_anthropic_messages, AnthropicRequest
        body = AnthropicRequest(
            model="claude",
            messages=[{"role": "assistant", "content": "ok"}],
        )
        _, prompt = _parse_anthropic_messages(body)
        assert prompt == ""


# ---------------------------------------------------------------------------
# _sse_events
# ---------------------------------------------------------------------------

class TestSseEvents:

    def _parse_events(self, events):
        """Return list of (event_type, data_dict) from raw SSE chunks."""
        result = []
        for chunk in events:
            lines = chunk.splitlines()
            event_type = None
            data = None
            for line in lines:
                if line.startswith("event: "):
                    event_type = line[7:]
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
            if event_type and data is not None:
                result.append((event_type, data))
        return result

    def test_event_sequence(self):
        from src.api.anthropic_compat import _sse_events
        parsed = self._parse_events(
            _sse_events("msg_abc", "claude", "hello", {"input_tokens": 5, "output_tokens": 2})
        )
        types = [t for t, _ in parsed]
        assert types == [
            "message_start", "content_block_start", "ping",
            "content_block_delta", "content_block_stop",
            "message_delta", "message_stop",
        ]

    def test_content_block_delta_carries_full_text(self):
        from src.api.anthropic_compat import _sse_events
        parsed = self._parse_events(
            _sse_events("msg_abc", "claude", "the response", {"input_tokens": 3, "output_tokens": 3})
        )
        delta = next(d for t, d in parsed if t == "content_block_delta")
        assert delta["delta"]["text"] == "the response"

    def test_message_stop_is_last_event(self):
        from src.api.anthropic_compat import _sse_events
        parsed = self._parse_events(
            _sse_events("msg_abc", "claude", "hi", {"input_tokens": 1, "output_tokens": 1})
        )
        assert parsed[-1][0] == "message_stop"

    def test_message_start_contains_model(self):
        from src.api.anthropic_compat import _sse_events
        parsed = self._parse_events(
            _sse_events("msg_xyz", "gemini", "hi", {"input_tokens": 1, "output_tokens": 1})
        )
        _, data = parsed[0]  # message_start
        assert data["message"]["model"] == "gemini"
        assert data["message"]["id"] == "msg_xyz"


# ---------------------------------------------------------------------------
# POST /v1/messages — integration tests via TestClient
# ---------------------------------------------------------------------------

class TestMessagesEndpoint:

    def _post(self, client, body=None, headers=None):
        return client.post(URL, json=body or _BASE_BODY, headers=headers or {})

    # ── Response shape ────────────────────────────────────────────────────────

    def test_success_response_shape(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="Hello!"):
            resp = self._post(client)
        assert resp.status_code == 200
        d = resp.json()
        assert d["type"] == "message"
        assert d["role"] == "assistant"
        assert d["stop_reason"] == "end_turn"
        assert d["stop_sequence"] is None
        assert d["id"].startswith("msg_")
        assert d["model"] == "claude"

    def test_content_block_has_text(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="World"):
            resp = self._post(client)
        content = resp.json()["content"]
        assert isinstance(content, list)
        assert content[0]["type"] == "text"
        assert content[0]["text"] == "World"

    def test_usage_fields_present(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok"):
            resp = self._post(client)
        usage = resp.json()["usage"]
        assert "input_tokens" in usage
        assert "output_tokens" in usage

    # ── Backend routing ───────────────────────────────────────────────────────

    def test_model_claude_calls_claude_backend(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok") as m:
            resp = self._post(client, body={**_BASE_BODY, "model": "claude"})
        assert resp.status_code == 200
        m.assert_called_once()

    def test_named_claude_model_routes_to_claude_backend(self, client, no_guardrails_compat, no_logging_compat):
        """claude-sonnet-4-6 and other named IDs fall through to the Claude CLI."""
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok") as m:
            resp = self._post(client, body={**_BASE_BODY, "model": "claude-sonnet-4-6"})
        assert resp.status_code == 200
        m.assert_called_once()

    def test_model_auto_routes_to_claude_backend(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok") as m:
            resp = self._post(client, body={**_BASE_BODY, "model": "auto"})
        assert resp.status_code == 200
        m.assert_called_once()

    def test_model_gemini_calls_gemini_backend(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_gemini", new_callable=AsyncMock, return_value="ok") as m:
            resp = self._post(client, body={**_BASE_BODY, "model": "gemini"})
        assert resp.status_code == 200
        m.assert_called_once()

    def test_model_vision_calls_vision_backend(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_vision", new_callable=AsyncMock, return_value=("ok", None)) as m:
            resp = self._post(client, body={**_BASE_BODY, "model": "vision"})
        assert resp.status_code == 200
        m.assert_called_once()

    # ── Auth: x-api-key header ─────────────────────────────────────────────────

    def test_valid_xapikey_header_succeeds(self, client, no_guardrails_compat, no_logging_compat):
        kr = MagicMock()
        kr.id = "key-id"
        kr.daily_char_limit = None
        kr.monthly_char_limit = None
        with patch("src.api.anthropic_compat.validate_key", new_callable=AsyncMock, return_value=kr):
            with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok"):
                resp = self._post(client, headers={"x-api-key": "gw_admin_abc123"})
        assert resp.status_code == 200

    def test_invalid_xapikey_returns_401(self, client):
        with patch("src.api.anthropic_compat.validate_key", new_callable=AsyncMock, return_value=None):
            resp = self._post(client, headers={"x-api-key": "bad_key"})
        assert resp.status_code == 401
        body = resp.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "authentication_error"

    # ── Auth: Authorization: Bearer header ────────────────────────────────────

    def test_valid_bearer_header_succeeds(self, client, no_guardrails_compat, no_logging_compat):
        kr = MagicMock()
        kr.id = "key-id"
        kr.daily_char_limit = None
        kr.monthly_char_limit = None
        with patch("src.api.anthropic_compat.validate_key", new_callable=AsyncMock, return_value=kr):
            with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok"):
                resp = self._post(client, headers={"Authorization": "Bearer gw_admin_abc123"})
        assert resp.status_code == 200

    def test_invalid_bearer_returns_401(self, client):
        with patch("src.api.anthropic_compat.validate_key", new_callable=AsyncMock, return_value=None):
            resp = self._post(client, headers={"Authorization": "Bearer bad_key"})
        assert resp.status_code == 401

    def test_no_key_require_auth_false_returns_200(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.REQUIRE_AUTH", False):
            with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok"):
                resp = self._post(client)  # no auth header
        assert resp.status_code == 200

    def test_no_key_require_auth_true_returns_401(self, client):
        with patch("src.api.anthropic_compat.REQUIRE_AUTH", True):
            resp = self._post(client)  # no auth header
        assert resp.status_code == 401
        assert resp.json()["error"]["type"] == "authentication_error"

    # ── Guardrails ─────────────────────────────────────────────────────────────

    def test_guardrail_block_returns_400(self, client, no_logging_compat):
        from src.guardrails.engine import ViolationRecord
        blocked_violation = ViolationRecord(
            rule_id="1",
            rule_name="test-block-rule",
            category="secrets",
            severity="critical",
            action_taken="blocked",
            matched_text="secret",
            match_location="messages[0]:0-6",
            replacement_text=None,
        )

        async def _block(body):
            return body, [blocked_violation], True  # blocked=True

        with patch("src.api.anthropic_compat._scan_and_redact_body", _block):
            resp = self._post(client)
        assert resp.status_code == 400
        body = resp.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "invalid_request_error"
        assert "blocked" in body["error"]["message"].lower()

    # ── Backend error ──────────────────────────────────────────────────────────

    def test_backend_error_returns_502(self, client, no_guardrails_compat, no_logging_compat):
        with patch(
            "src.api.anthropic_compat.call_claude",
            new_callable=AsyncMock,
            side_effect=RuntimeError("cli crashed"),
        ):
            resp = self._post(client)
        assert resp.status_code == 502
        body = resp.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "api_error"
        assert "cli crashed" in body["error"]["message"]

    # ── Streaming ──────────────────────────────────────────────────────────────

    def test_stream_false_returns_json_content_type(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="hi"):
            resp = self._post(client, body={**_BASE_BODY, "stream": False})
        assert resp.status_code == 200
        assert "application/json" in resp.headers["content-type"]

    def test_stream_true_returns_event_stream(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="streamed"):
            with client.stream("POST", URL, json={**_BASE_BODY, "stream": True}) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers["content-type"]
                raw = b"".join(resp.iter_raw()).decode()
        for event_type in ["message_start", "content_block_delta", "message_stop"]:
            assert event_type in raw

    def test_stream_delta_contains_full_response_text(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="exact response text"):
            with client.stream("POST", URL, json={**_BASE_BODY, "stream": True}) as resp:
                raw = b"".join(resp.iter_raw()).decode()
        found = False
        for line in raw.splitlines():
            if line.startswith("data:"):
                try:
                    payload = json.loads(line[5:])
                    if payload.get("type") == "content_block_delta":
                        assert payload["delta"]["text"] == "exact response text"
                        found = True
                except json.JSONDecodeError:
                    pass
        assert found, "content_block_delta event not found in stream"

    def test_stream_response_has_cache_control_no_cache(self, client, no_guardrails_compat, no_logging_compat):
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok"):
            with client.stream("POST", URL, json={**_BASE_BODY, "stream": True}) as resp:
                assert resp.headers.get("cache-control") == "no-cache"
                assert resp.headers.get("x-accel-buffering") == "no"

    # ── Content parsing ────────────────────────────────────────────────────────

    def test_system_field_passed_to_backend(self, client, no_guardrails_compat, no_logging_compat):
        body = {**_BASE_BODY, "system": "Be concise."}
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok") as m:
            self._post(client, body=body)
        # call_claude(system, prompt) — system is first positional arg
        assert m.call_args[0][0] == "Be concise."

    def test_content_block_list_accepted(self, client, no_guardrails_compat, no_logging_compat):
        """Messages with content as a list of {type, text} dicts are handled."""
        body = {
            **_BASE_BODY,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "block content"}]}],
        }
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok") as m:
            resp = self._post(client, body=body)
        assert resp.status_code == 200
        # The flattened prompt reaches call_claude
        assert m.call_args[0][1] == "block content"

    def test_model_name_preserved_in_response(self, client, no_guardrails_compat, no_logging_compat):
        """The model name in the response echoes back what was sent, not a normalised form."""
        body = {**_BASE_BODY, "model": "claude-sonnet-4-6"}
        with patch("src.api.anthropic_compat.call_claude", new_callable=AsyncMock, return_value="ok"):
            resp = self._post(client, body=body)
        assert resp.json()["model"] == "claude-sonnet-4-6"


# ---------------------------------------------------------------------------
# Guardrails redaction — end-to-end verification
# ---------------------------------------------------------------------------

class TestGuardrailsRedactionE2E:
    """Verify that secrets present in a request never reach the Claude backend.

    Uses inject_rules + shadow_off_compat so _scan_and_redact_body actually
    applies redactions, then captures what call_claude receives.
    """

    def test_aws_key_redacted_before_reaching_backend(
        self, client, inject_rules, shadow_off_compat, no_injection, no_logging_compat
    ):
        """An AWS key in the message is replaced with [REDACTED_AWS_KEY] before
        being forwarded to call_claude — Claude can never echo it back."""
        body = {
            "model": "claude",
            "messages": [
                {"role": "user", "content": "My key is AKIAIOSFODNN7EXAMPLE, can you help?"}
            ],
            "max_tokens": 100,
        }
        with patch(
            "src.api.anthropic_compat.call_claude",
            new_callable=AsyncMock,
            return_value="Sure, how can I help?",
        ) as mock_backend:
            resp = client.post("/v1/messages", json=body)

        assert resp.status_code == 200
        # call_claude(system, prompt) — prompt is second positional arg
        prompt_received = mock_backend.call_args[0][1]
        assert "AKIAIOSFODNN7EXAMPLE" not in prompt_received, (
            "Raw AWS key must not reach the backend"
        )
        assert "[REDACTED_AWS_KEY]" in prompt_received, (
            "Redacted placeholder must be present in what Claude receives"
        )

    def test_clean_request_passes_through_unchanged(
        self, client, inject_rules, shadow_off_compat, no_injection, no_logging_compat
    ):
        """A request with no secrets is forwarded verbatim."""
        body = {
            "model": "claude",
            "messages": [{"role": "user", "content": "What is 2 + 2?"}],
            "max_tokens": 100,
        }
        with patch(
            "src.api.anthropic_compat.call_claude",
            new_callable=AsyncMock,
            return_value="4",
        ) as mock_backend:
            resp = client.post("/v1/messages", json=body)

        assert resp.status_code == 200
        prompt_received = mock_backend.call_args[0][1]
        assert prompt_received == "What is 2 + 2?"
