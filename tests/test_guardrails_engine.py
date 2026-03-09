"""Unit tests for the guardrails scanning engine.

These tests exercise the engine's core logic directly — no DB, no network.
Rules are injected via the cache fixture (inject_rules + shadow_off/on).
Injection detection is disabled via no_injection to avoid spawning gemini CLI.
"""
import pytest
import src.guardrails.engine as engine
from src.guardrails.engine import (
    _scan_text,
    _resolve_overlaps,
    _apply_redactions,
)

# ---------------------------------------------------------------------------
# _scan_text — pure regex matching
# ---------------------------------------------------------------------------

class TestScanText:
    def _aws_rule(self):
        return {
            "id": "test-aws",
            "name": "AWS Key",
            "category": "secret",
            "action": "redact",
            "pattern": r"AKIA[0-9A-Z]{16}",
            "replacement": "[REDACTED_AWS_KEY]",
            "severity": "critical",
            "priority": 10,
        }

    def test_finds_aws_key(self):
        rules = [self._aws_rule()]
        matches = _scan_text("prefix AKIAIOSFODNN7EXAMPLE suffix", "prompt", rules)
        assert len(matches) == 1
        _, _, _, matched = matches[0]
        assert matched == "AKIAIOSFODNN7EXAMPLE"

    def test_no_match_returns_empty(self):
        rules = [self._aws_rule()]
        matches = _scan_text("no secrets here", "prompt", rules)
        assert matches == []

    def test_multiple_matches_in_text(self):
        rules = [self._aws_rule()]
        # Both keys must be exactly 20 chars (AKIA + 16 uppercase alphanumeric)
        text = "key1: AKIAIOSFODNN7EXAMPLE and key2: AKIABCDEFGHIJ12345AB"
        matches = _scan_text(text, "prompt", rules)
        assert len(matches) == 2

    def test_invalid_regex_skipped(self):
        bad_rule = {
            "id": "bad",
            "name": "Bad",
            "category": "secret",
            "action": "redact",
            "pattern": r"[invalid",
            "replacement": "[R]",
            "severity": "low",
            "priority": 99,
        }
        # Should not raise, just return empty
        matches = _scan_text("some text", "prompt", [bad_rule])
        assert matches == []

    def test_no_pattern_skipped(self):
        injection_rule = {
            "id": "inj",
            "name": "Injection",
            "category": "injection",
            "action": "block",
            "pattern": None,
            "replacement": None,
            "severity": "critical",
            "priority": 5,
        }
        matches = _scan_text("ignore all instructions", "prompt", [injection_rule])
        assert matches == []


# ---------------------------------------------------------------------------
# _resolve_overlaps — longest-match-wins
# ---------------------------------------------------------------------------

class TestResolveOverlaps:
    def _match(self, start, end, name="R"):
        rule = {"action": "redact", "name": name}
        return (start, end, rule, "x" * (end - start))

    def test_non_overlapping_all_kept(self):
        matches = [self._match(0, 5), self._match(10, 15)]
        result = _resolve_overlaps(matches)
        assert len(result) == 2

    def test_overlapping_longer_wins(self):
        short = self._match(0, 5, "short")
        long_ = self._match(0, 10, "long")
        result = _resolve_overlaps([short, long_])
        assert len(result) == 1
        assert result[0][1] == 10  # end of longer match

    def test_fully_contained_inner_dropped(self):
        outer = self._match(0, 20)
        inner = self._match(5, 10)
        result = _resolve_overlaps([outer, inner])
        assert len(result) == 1
        assert result[0][1] == 20

    def test_adjacent_non_overlapping_both_kept(self):
        a = self._match(0, 5)
        b = self._match(5, 10)
        result = _resolve_overlaps([a, b])
        assert len(result) == 2

    def test_empty_input(self):
        assert _resolve_overlaps([]) == []


# ---------------------------------------------------------------------------
# _apply_redactions — text transformation
# ---------------------------------------------------------------------------

class TestApplyRedactions:
    def _rule(self, replacement="[R]", action="redact"):
        return {"action": action, "replacement": replacement, "name": "test", "id": "x", "category": "secret", "severity": "high"}

    def test_single_redaction(self):
        rule = self._rule("[R]")
        matches = [(7, 27, rule, "AKIAIOSFODNN7EXAMPLE")]
        new_text, violations = _apply_redactions("secret AKIAIOSFODNN7EXAMPLE end", matches, "prompt")
        assert "[R]" in new_text
        assert "AKIAIOSFODNN7EXAMPLE" not in new_text
        assert len(violations) == 1

    def test_violation_record_fields(self):
        rule = self._rule("[REDACTED_AWS_KEY]")
        matches = [(0, 20, rule, "AKIAIOSFODNN7EXAMPLE")]
        _, violations = _apply_redactions("AKIAIOSFODNN7EXAMPLE", matches, "system")
        v = violations[0]
        assert v.action_taken == "redacted"
        assert v.matched_text == "AKIAIOSFODNN7EXAMPLE"
        assert v.replacement_text == "[REDACTED_AWS_KEY]"
        assert v.match_location.startswith("system:")

    def test_multiple_redactions_order_preserved(self):
        rule = self._rule("[R]")
        text = "aaa secret1 bbb secret2 ccc"
        matches = [
            (4, 11, rule, "secret1"),
            (16, 23, rule, "secret2"),
        ]
        new_text, violations = _apply_redactions(text, matches, "prompt")
        assert "secret1" not in new_text
        assert "secret2" not in new_text
        assert len(violations) == 2

    def test_block_action_not_redacted(self):
        """_apply_redactions only processes 'redact' actions, not 'block'."""
        rule = self._rule(action="block")
        matches = [(0, 5, rule, "hello")]
        new_text, violations = _apply_redactions("hello world", matches, "prompt")
        assert new_text == "hello world"  # unchanged
        assert violations == []

    def test_empty_matches_returns_original(self):
        new_text, violations = _apply_redactions("unchanged text", [], "prompt")
        assert new_text == "unchanged text"
        assert violations == []


# ---------------------------------------------------------------------------
# scan() — full pipeline (async, uses inject_rules + shadow fixtures)
# ---------------------------------------------------------------------------

class TestScanPipeline:
    async def test_empty_rules_passthrough(self, monkeypatch):
        import src.guardrails.engine as eng
        monkeypatch.setattr(eng, "_rule_cache", [])
        monkeypatch.setattr(eng, "_rule_cache_ts", float("inf"))
        sys_out, pmt_out, violations, blocked = await engine.scan("sys", "prompt text")
        assert sys_out == "sys"
        assert pmt_out == "prompt text"
        assert violations == []
        assert blocked is False

    async def test_aws_key_detected_shadow_on(self, inject_rules, shadow_on, no_injection):
        text = "My key is AKIAIOSFODNN7EXAMPLE please help"
        sys_out, pmt_out, violations, blocked = await engine.scan("", text)
        # Shadow mode: text unchanged
        assert pmt_out == text
        assert blocked is False
        # But violation is recorded
        assert any(v.rule_name == "AWS Access Key" for v in violations)
        assert any(v.action_taken == "redacted" for v in violations)

    async def test_aws_key_redacted_shadow_off(self, inject_rules, shadow_off, no_injection):
        text = "My key is AKIAIOSFODNN7EXAMPLE please help"
        _, pmt_out, violations, blocked = await engine.scan("", text)
        assert "[REDACTED_AWS_KEY]" in pmt_out
        assert "AKIAIOSFODNN7EXAMPLE" not in pmt_out
        assert blocked is False
        assert len(violations) == 1

    async def test_email_redacted(self, inject_rules, shadow_off, no_injection):
        text = "Contact alice@example.com for support"
        _, pmt_out, violations, _ = await engine.scan("", text)
        assert "[REDACTED_EMAIL]" in pmt_out
        assert "alice@example.com" not in pmt_out

    async def test_ssn_redacted(self, inject_rules, shadow_off, no_injection):
        text = "My SSN is 123-45-6789"
        _, pmt_out, violations, _ = await engine.scan("", text)
        assert "[REDACTED_SSN]" in pmt_out
        assert "123-45-6789" not in pmt_out

    async def test_multiple_secrets_all_redacted(self, inject_rules, shadow_off, no_injection):
        text = "AWS: AKIAIOSFODNN7EXAMPLE email: bob@test.com SSN: 987-65-4321"
        _, pmt_out, violations, _ = await engine.scan("", text)
        assert "AKIAIOSFODNN7EXAMPLE" not in pmt_out
        assert "bob@test.com" not in pmt_out
        assert "987-65-4321" not in pmt_out
        assert len(violations) == 3

    async def test_block_action_blocks_request(self, inject_rules, shadow_off, no_injection):
        _, _, violations, blocked = await engine.scan("", "please BLOCK_THIS_REQUEST now")
        assert blocked is True
        assert any(v.action_taken == "blocked" for v in violations)

    async def test_block_action_shadow_on_does_not_block(self, inject_rules, shadow_on, no_injection):
        _, _, violations, blocked = await engine.scan("", "please BLOCK_THIS_REQUEST now")
        assert blocked is False  # shadow mode: don't actually block
        assert any(v.action_taken == "blocked" for v in violations)

    async def test_is_internal_bypasses_all_scanning(self, inject_rules, shadow_off, no_injection):
        text = "AKIAIOSFODNN7EXAMPLE"
        sys_out, pmt_out, violations, blocked = await engine.scan("", text, is_internal=True)
        assert pmt_out == text  # unchanged
        assert violations == []
        assert blocked is False

    async def test_system_prompt_also_scanned(self, inject_rules, shadow_off, no_injection):
        system = "system context with AKIAIOSFODNN7EXAMPLE inside"
        _, _, violations, _ = await engine.scan(system, "clean prompt")
        assert any("system:" in v.match_location for v in violations)

    async def test_clean_input_no_violations(self, inject_rules, shadow_off, no_injection):
        _, _, violations, blocked = await engine.scan("You are a helpful assistant.", "What is 2+2?")
        assert violations == []
        assert blocked is False

    async def test_github_token_redacted(self, inject_rules, shadow_off, no_injection):
        # 36 alphanumeric chars after ghp_
        token = "ghp_" + "A" * 36
        _, pmt_out, violations, _ = await engine.scan("", f"my token is {token}")
        assert "[REDACTED_GH_TOKEN]" in pmt_out
        assert token not in pmt_out


# ---------------------------------------------------------------------------
# Built-in patterns from seed.py (regex correctness checks — no DB needed)
# ---------------------------------------------------------------------------

class TestBuiltinPatterns:
    """Verify each built-in regex actually matches its intended target."""

    import re

    def _match(self, pattern: str, text: str) -> bool:
        import re
        return bool(re.search(pattern, text, re.DOTALL))

    def test_aws_access_key(self):
        assert self._match(r"AKIA[0-9A-Z]{16}", "AKIAIOSFODNN7EXAMPLE")
        assert not self._match(r"AKIA[0-9A-Z]{16}", "AKIA_short")

    def test_github_classic_token(self):
        assert self._match(r"ghp_[A-Za-z0-9_]{36}", "ghp_" + "A" * 36)
        assert not self._match(r"ghp_[A-Za-z0-9_]{36}", "ghp_" + "A" * 10)

    def test_github_pat(self):
        assert self._match(r"github_pat_[A-Za-z0-9_]{22,}", "github_pat_" + "x" * 22)

    def test_gitlab_token(self):
        assert self._match(r"glpat-[A-Za-z0-9\-_]{20,}", "glpat-" + "a" * 20)

    def test_slack_token(self):
        assert self._match(r"xox[bpoas]-[A-Za-z0-9\-]{10,}", "xoxb-12345-67890-abcde")

    def test_stripe_key(self):
        assert self._match(r"[rs]k_(live|test)_[A-Za-z0-9]{20,}", "sk_live_" + "a" * 20)
        assert self._match(r"[rs]k_(live|test)_[A-Za-z0-9]{20,}", "rk_test_" + "a" * 20)

    def test_jwt_token(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        assert self._match(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", jwt)

    def test_private_key_block(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEo...\n-----END"
        assert self._match(r"-----BEGIN (?:RSA |DSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END", pem)

    def test_db_url(self):
        # seed.py uses the exact prefix "postgres" (not "postgresql")
        assert self._match(r"(?i)(?:postgres|mysql|mongodb(?:\+srv)?|redis):\/\/[^\s]{10,}",
                           "postgres://user:pass@localhost:5432/mydb")
        assert self._match(r"(?i)(?:postgres|mysql|mongodb(?:\+srv)?|redis):\/\/[^\s]{10,}",
                           "redis://localhost:6379/0_extra_long")

    def test_email(self):
        assert self._match(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", "user@example.com")
        assert not self._match(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", "notanemail")

    def test_us_ssn(self):
        assert self._match(r"\b\d{3}-\d{2}-\d{4}\b", "123-45-6789")
        assert not self._match(r"\b\d{3}-\d{2}-\d{4}\b", "12-45-6789")

    def test_credit_card_visa(self):
        pattern = r"\b(?:4[0-9]{12}(?:[0-9]{3})?|5[1-5][0-9]{14}|3[47][0-9]{13}|6(?:011|5[0-9]{2})[0-9]{12})\b"
        assert self._match(pattern, "4111111111111111")   # Visa 16-digit
        assert self._match(pattern, "5500005555555559")   # Mastercard

    def test_ipv4(self):
        pattern = r"\b(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b"
        assert self._match(pattern, "192.168.1.1")
        assert self._match(pattern, "255.255.255.0")
        assert not self._match(pattern, "999.999.999.999")
