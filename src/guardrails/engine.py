"""Guardrails scanning engine.

Pipeline (per request):
  1. Skip if X-Gateway-Internal: true header present (internal classification requests)
  2. Load enabled rules from DB (cached, refreshes every GUARDRAIL_RULE_CACHE_TTL_S seconds)
  3. Injection detection (LLM-based, if enabled) — blocks on UNSAFE
  4. Regex scanning — collects matches across system + prompt strings
  5. Resolve overlapping matches (longest wins)
  6. Apply redactions (or not, if SHADOW_MODE=true)
  7. Return (system_out, prompt_out, violations, blocked)

In shadow mode: violations are collected and logged but messages are NOT modified
and blocked requests are NOT rejected. Allows reviewing false positives before going live.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

from src.config import (
    SHADOW_MODE,
    INJECTION_DETECTION_ENABLED,
    INJECTION_DETECTION_TIMEOUT_MS,
    GUARDRAIL_RULE_CACHE_TTL_S,
)
from src.db.pool import get_pool

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rule cache
# ---------------------------------------------------------------------------
_rule_cache: list[dict] = []
_rule_cache_ts: float = 0.0
_compiled_patterns: dict[str, re.Pattern] = {}


async def _get_rules() -> list[dict]:
    global _rule_cache, _rule_cache_ts
    now = time.monotonic()
    if now - _rule_cache_ts < GUARDRAIL_RULE_CACHE_TTL_S:
        return _rule_cache

    pool = get_pool()
    if not pool:
        _rule_cache = []
        _rule_cache_ts = now
        return _rule_cache

    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id::text, name, category, action, pattern, replacement, severity, priority "
                "FROM guardrail_rules WHERE enabled = true ORDER BY priority ASC"
            )
            _rule_cache = [dict(r) for r in rows]
            _rule_cache_ts = now
    except Exception as exc:
        logger.error("[guardrails] rule cache refresh failed: %s", exc)

    return _rule_cache


def invalidate_cache() -> None:
    """Force rule reload on next request (call after CRUD operations)."""
    global _rule_cache_ts
    _rule_cache_ts = 0.0
    _compiled_patterns.clear()


# ---------------------------------------------------------------------------
# Violation record
# ---------------------------------------------------------------------------
@dataclass
class ViolationRecord:
    rule_id: str
    rule_name: str
    category: str
    severity: str
    action_taken: str        # 'redacted' or 'blocked'
    matched_text: str
    match_location: str      # e.g. 'system:10-45' or 'prompt:200-230'
    replacement_text: Optional[str]

    def to_dict(self) -> dict:
        return {
            "rule_id":          self.rule_id,
            "rule_name":        self.rule_name,
            "category":         self.category,
            "severity":         self.severity,
            "action_taken":     self.action_taken,
            "matched_text":     self.matched_text,
            "match_location":   self.match_location,
            "replacement_text": self.replacement_text,
        }


# ---------------------------------------------------------------------------
# Injection detection
# ---------------------------------------------------------------------------
async def _check_injection(text: str) -> bool:
    """Returns True if the text is classified as an injection attack.

    Uses the local DeBERTa ONNX classifier — no external calls, ~10-30 ms.
    Fail-open on error or if the model is not loaded.
    """
    from src.guardrails.classifier import classify
    try:
        return await asyncio.wait_for(
            classify(text[:2000]),
            timeout=INJECTION_DETECTION_TIMEOUT_MS / 1000.0,
        )
    except asyncio.TimeoutError:
        logger.warning("[guardrails/injection] classifier timed out — allowing request (fail-open)")
        return False
    except Exception as exc:
        logger.warning("[guardrails/injection] classifier error (%s) — allowing request (fail-open)", exc)
        return False


# ---------------------------------------------------------------------------
# Regex scanning helpers
# ---------------------------------------------------------------------------
def _scan_text(text: str, location_prefix: str, rules: list[dict]) -> list[tuple]:
    """
    Scan `text` with all regex rules.
    Returns list of (start, end, rule, matched_text) tuples.
    """
    matches: list[tuple] = []
    for rule in rules:
        pattern = rule.get("pattern")
        if not pattern:
            continue
        try:
            if pattern not in _compiled_patterns:
                _compiled_patterns[pattern] = re.compile(pattern, re.DOTALL)
            compiled = _compiled_patterns[pattern]
            for m in compiled.finditer(text):
                matches.append((m.start(), m.end(), rule, m.group(0)))
        except re.error as exc:
            logger.warning("[guardrails] bad regex for rule %r: %s", rule.get("name"), exc)
    return matches


def _resolve_overlaps(matches: list[tuple]) -> list[tuple]:
    """
    Given a list of (start, end, rule, matched_text), return a non-overlapping
    subset where overlapping matches are resolved by taking the longest match.
    """
    # Sort by start position, then by length descending (longer match wins)
    sorted_matches = sorted(matches, key=lambda x: (x[0], -(x[1] - x[0])))
    selected: list[tuple] = []
    last_end = -1
    for m in sorted_matches:
        start, end = m[0], m[1]
        if start >= last_end:
            selected.append(m)
            last_end = end
    return selected


def _apply_redactions(text: str, matches: list[tuple], location_prefix: str) -> tuple[str, list[ViolationRecord]]:
    """
    Apply redactions right-to-left to preserve offsets.
    Returns (redacted_text, list_of_violations).
    """
    violations: list[ViolationRecord] = []
    redact_matches = [(s, e, r, t) for s, e, r, t in matches if r["action"] == "redact"]

    new_text = text
    for start, end, rule, matched_text in reversed(redact_matches):
        replacement = rule.get("replacement") or "[REDACTED]"
        new_text = new_text[:start] + replacement + new_text[end:]
        violations.append(ViolationRecord(
            rule_id=str(rule["id"]),
            rule_name=rule["name"],
            category=rule["category"],
            severity=rule["severity"],
            action_taken="redacted",
            matched_text=matched_text,
            match_location=f"{location_prefix}:{start}-{end}",
            replacement_text=replacement,
        ))

    return new_text, violations


# ---------------------------------------------------------------------------
# Main scan entry point
# ---------------------------------------------------------------------------
async def scan(
    system: str,
    prompt: str,
    is_internal: bool = False,
) -> tuple[str, str, list[ViolationRecord], bool]:
    """
    Scan system + prompt strings for secrets, PII, and prompt injection.

    Returns:
        (system_out, prompt_out, violations, blocked)

    - system_out / prompt_out: redacted strings (same as input in shadow mode)
    - violations: all matches found (whether or not redaction was applied)
    - blocked: True only when a block-action rule fired AND shadow mode is off
    """
    if is_internal:
        return system, prompt, [], False

    rules = await _get_rules()
    if not rules:
        return system, prompt, [], False

    all_violations: list[ViolationRecord] = []
    blocked = False

    # ── Step 1: Injection detection ─────────────────────────────────────────
    injection_rules = [r for r in rules if r["category"] == "injection"]
    if INJECTION_DETECTION_ENABLED and injection_rules and prompt.strip() and len(prompt.split()) >= 15:
        is_unsafe = await _check_injection(prompt)
        if is_unsafe:
            rule = injection_rules[0]
            v = ViolationRecord(
                rule_id=str(rule["id"]),
                rule_name=rule["name"],
                category="injection",
                severity=rule["severity"],
                action_taken="blocked",
                matched_text=prompt[:500],
                match_location="prompt:0-*",
                replacement_text=None,
            )
            all_violations.append(v)
            if not SHADOW_MODE:
                logger.warning("[guardrails] injection detected — blocking request")
                return system, prompt, all_violations, True
            else:
                logger.info("[guardrails/shadow] injection detected — logging only (shadow mode)")

    # ── Step 2: Regex scanning ───────────────────────────────────────────────
    regex_rules = [r for r in rules if r["category"] != "injection" and r.get("pattern")]

    # Scan system string
    sys_matches = _scan_text(system, "system", regex_rules)
    sys_matches = _resolve_overlaps(sys_matches)

    # Scan prompt string
    pmt_matches = _scan_text(prompt, "prompt", regex_rules)
    pmt_matches = _resolve_overlaps(pmt_matches)

    # ── Step 3: Check for block-action matches ────────────────────────────────
    all_matches = [("system", sys_matches), ("prompt", pmt_matches)]
    for loc, matches in all_matches:
        for start, end, rule, matched_text in matches:
            if rule["action"] == "block":
                v = ViolationRecord(
                    rule_id=str(rule["id"]),
                    rule_name=rule["name"],
                    category=rule["category"],
                    severity=rule["severity"],
                    action_taken="blocked",
                    matched_text=matched_text,
                    match_location=f"{loc}:{start}-{end}",
                    replacement_text=None,
                )
                all_violations.append(v)
                if not SHADOW_MODE:
                    blocked = True

    if blocked:
        logger.warning("[guardrails] block-action rule fired — rejecting request")
        return system, prompt, all_violations, True

    # ── Step 4: Apply redactions ──────────────────────────────────────────────
    system_out, sys_violations = _apply_redactions(system, sys_matches, "system")
    prompt_out, pmt_violations = _apply_redactions(prompt, pmt_matches, "prompt")
    all_violations.extend(sys_violations)
    all_violations.extend(pmt_violations)

    if all_violations:
        mode = "shadow — no changes applied" if SHADOW_MODE else "redactions applied"
        logger.info("[guardrails] %d violation(s) found (%s)", len(all_violations), mode)

    if SHADOW_MODE:
        return system, prompt, all_violations, False

    return system_out, prompt_out, all_violations, False
