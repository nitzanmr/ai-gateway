"""Tests for POST /v1/chat/completions.

Backend calls are mocked so no CLI processes are spawned.
Guardrails engine is bypassed via inject_rules + shadow_off + no_injection
where needed, or disabled entirely for routing tests.
"""
import pytest
from unittest.mock import AsyncMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _simple_body(model="claude", text="Hello"):
    return {
        "model": model,
        "messages": [{"role": "user", "content": text}],
    }


def _system_body(model="claude", system="You are helpful.", text="Hi"):
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
    }


def _image_body(model="vision"):
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is this?"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                ],
            }
        ],
    }


# ---------------------------------------------------------------------------
# Basic routing
# ---------------------------------------------------------------------------

class TestRouting:
    def test_claude_model_calls_claude(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body(model="claude"))
        assert r.status_code == 200
        mock_claude.assert_called_once()
        assert r.json()["x_backend"] == "claude-cli"

    def test_gemini_model_calls_gemini(self, client, mock_gemini, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body(model="gemini"))
        assert r.status_code == 200
        mock_gemini.assert_called_once()
        assert r.json()["x_backend"] == "gemini-cli"

    def test_vision_model_calls_vision(self, client, mock_vision, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_image_body(model="vision"))
        assert r.status_code == 200
        mock_vision.assert_called_once()
        assert r.json()["x_backend"] == "github-vision"

    def test_auto_uses_claude_first(self, client, mock_claude, mock_gemini, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body(model="auto"))
        assert r.status_code == 200
        mock_claude.assert_called_once()
        mock_gemini.assert_not_called()
        assert r.json()["x_backend"] == "claude-cli"

    def test_auto_with_image_uses_vision(self, client, mock_vision, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_image_body(model="auto"))
        assert r.status_code == 200
        mock_vision.assert_called_once()
        assert r.json()["x_backend"] == "github-vision"

    def test_auto_fallback_to_gemini_when_claude_fails(self, client, mock_claude, mock_gemini, no_logging, no_guardrails):
        mock_claude.side_effect = RuntimeError("claude unavailable")
        r = client.post("/v1/chat/completions", json=_simple_body(model="auto"))
        assert r.status_code == 200
        assert r.json()["x_backend"] == "gemini-cli-fallback"

    def test_unknown_model_returns_400(self, client, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body(model="gpt-4"))
        assert r.status_code == 400
        assert "Unknown model" in r.json()["detail"]

    def test_backend_error_returns_502(self, client, mock_claude, no_logging, no_guardrails):
        mock_claude.side_effect = RuntimeError("unexpected crash")
        r = client.post("/v1/chat/completions", json=_simple_body(model="claude"))
        assert r.status_code == 502


# ---------------------------------------------------------------------------
# Response shape (OpenAI-compatible)
# ---------------------------------------------------------------------------

class TestResponseShape:
    def test_response_has_id(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body())
        assert "id" in r.json()
        assert r.json()["id"].startswith("chatcmpl-")

    def test_response_object_type(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body())
        assert r.json()["object"] == "chat.completion"

    def test_response_has_choices(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body())
        choices = r.json()["choices"]
        assert len(choices) == 1
        assert choices[0]["message"]["role"] == "assistant"
        assert choices[0]["message"]["content"] == "Claude response text"

    def test_response_model_echoed(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body(model="claude"))
        assert r.json()["model"] == "claude"

    def test_response_has_usage(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_simple_body())
        usage = r.json()["usage"]
        assert "prompt_tokens" in usage
        assert "completion_tokens" in usage
        assert "total_tokens" in usage

    def test_vision_usage_tokens(self, client, mock_vision, no_logging, no_guardrails):
        """Vision backend returns real usage; verify it's propagated."""
        r = client.post("/v1/chat/completions", json=_image_body())
        usage = r.json()["usage"]
        assert usage["prompt_tokens"] == 10
        assert usage["completion_tokens"] == 20
        assert usage["total_tokens"] == 30


# ---------------------------------------------------------------------------
# Guardrails integration (uses inject_rules fixtures)
# ---------------------------------------------------------------------------

class TestGuardrailsIntegration:
    def test_clean_prompt_passes_through(self, client, mock_claude, no_logging,
                                          inject_rules, shadow_off, no_injection):
        r = client.post("/v1/chat/completions", json=_simple_body(text="What is 2+2?"))
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "Claude response text"

    def test_block_rule_returns_400(self, client, no_logging,
                                     inject_rules, shadow_off, no_injection):
        r = client.post("/v1/chat/completions",
                        json=_simple_body(text="please BLOCK_THIS_REQUEST now"))
        assert r.status_code == 400
        body = r.json()
        assert body["error"]["type"] == "guardrail_error"
        assert "blocked" in body["error"]["message"].lower()

    def test_shadow_mode_block_passes_through(self, client, mock_claude, no_logging,
                                               inject_rules, shadow_on, no_injection):
        """In shadow mode, a block rule is logged but the request still goes through."""
        r = client.post("/v1/chat/completions",
                        json=_simple_body(text="please BLOCK_THIS_REQUEST now"))
        assert r.status_code == 200

    def test_aws_key_redacted_before_backend_called(self, client, mock_claude, no_logging,
                                                      inject_rules, shadow_off, no_injection):
        """With shadow_off the AWS key should be redacted; backend receives clean text."""
        r = client.post("/v1/chat/completions",
                        json=_simple_body(text="key: AKIAIOSFODNN7EXAMPLE help"))
        assert r.status_code == 200
        # Verify the backend was called (redacted, not blocked)
        mock_claude.assert_called_once()
        # The prompt passed to claude should have the key redacted
        call_args = mock_claude.call_args
        prompt_arg = call_args[0][1]  # positional: (system, prompt)
        assert "AKIAIOSFODNN7EXAMPLE" not in prompt_arg
        assert "[REDACTED_AWS_KEY]" in prompt_arg

    def test_internal_header_bypasses_guardrails(self, client, mock_claude, no_logging,
                                                   inject_rules, shadow_off, no_injection):
        """X-Gateway-Internal: true skips scanning entirely."""
        r = client.post(
            "/v1/chat/completions",
            json=_simple_body(text="BLOCK_THIS_REQUEST"),
            headers={"X-Gateway-Internal": "true"},
        )
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# System prompt parsing
# ---------------------------------------------------------------------------

class TestMessageParsing:
    def test_system_prompt_extracted(self, client, mock_claude, no_logging, no_guardrails):
        r = client.post("/v1/chat/completions", json=_system_body())
        assert r.status_code == 200
        # Verify claude was called with system prompt
        call_args = mock_claude.call_args
        system_arg = call_args[0][0]
        assert "You are helpful." in system_arg

    def test_multi_turn_conversation(self, client, mock_claude, no_logging, no_guardrails):
        body = {
            "model": "claude",
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there!"},
                {"role": "user", "content": "How are you?"},
            ],
        }
        r = client.post("/v1/chat/completions", json=body)
        assert r.status_code == 200
        # The assistant turn should be prepended with [assistant]:
        call_args = mock_claude.call_args
        prompt_arg = call_args[0][1]
        assert "[assistant]: Hi there!" in prompt_arg

    def test_empty_messages_allowed(self, client, mock_claude, no_logging, no_guardrails):
        """Empty message list is technically valid (no content to parse)."""
        body = {"model": "claude", "messages": [{"role": "user", "content": ""}]}
        r = client.post("/v1/chat/completions", json=body)
        assert r.status_code == 200
