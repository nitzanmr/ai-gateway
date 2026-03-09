"""Seed built-in guardrail rules.

Called once at startup — uses INSERT ... ON CONFLICT DO NOTHING so re-runs are safe.
Rules are matched by name; renaming a built-in will create a duplicate.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Built-in rules (ordered: injection first, then secrets, then PII)
# ---------------------------------------------------------------------------

BUILTIN_RULES: list[dict] = [
    # ── Injection detection (priority 5, uses LLM — no regex pattern) ──────
    {
        "name":        "Prompt Injection / Jailbreak",
        "category":    "injection",
        "action":      "block",
        "pattern":     None,
        "replacement": None,
        "description": "LLM-based classifier that detects prompt injection attacks and jailbreak attempts.",
        "severity":    "critical",
        "priority":    5,
    },

    # ── Secrets (priority 10–60, redact) ────────────────────────────────────
    {
        "name":        "AWS Access Key",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"AKIA[0-9A-Z]{16}",
        "replacement": "[REDACTED_AWS_KEY]",
        "description": "AWS IAM access key ID (starts with AKIA).",
        "severity":    "critical",
        "priority":    10,
    },
    {
        "name":        "AWS Secret Key",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"(?i)aws_secret_access_key\s*[=:]\s*[A-Za-z0-9/+=]{40}",
        "replacement": "[REDACTED_AWS_SECRET]",
        "description": "AWS IAM secret access key (key=value format).",
        "severity":    "critical",
        "priority":    11,
    },
    {
        "name":        "GitHub Token (classic)",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"ghp_[A-Za-z0-9_]{36}",
        "replacement": "[REDACTED_GH_TOKEN]",
        "description": "GitHub personal access token (classic, ghp_ prefix).",
        "severity":    "critical",
        "priority":    12,
    },
    {
        "name":        "GitHub Token (fine-grained)",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"github_pat_[A-Za-z0-9_]{22,}",
        "replacement": "[REDACTED_GH_PAT]",
        "description": "GitHub fine-grained personal access token.",
        "severity":    "critical",
        "priority":    13,
    },
    {
        "name":        "GitLab Token",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"glpat-[A-Za-z0-9\-_]{20,}",
        "replacement": "[REDACTED_GL_TOKEN]",
        "description": "GitLab personal access token (glpat- prefix).",
        "severity":    "critical",
        "priority":    14,
    },
    {
        "name":        "Slack Token",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"xox[bpoas]-[A-Za-z0-9\-]{10,}",
        "replacement": "[REDACTED_SLACK_TOKEN]",
        "description": "Slack API token (xoxb-, xoxp-, etc.).",
        "severity":    "critical",
        "priority":    15,
    },
    {
        "name":        "Stripe Key",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"[rs]k_(live|test)_[A-Za-z0-9]{20,}",
        "replacement": "[REDACTED_STRIPE_KEY]",
        "description": "Stripe secret or restricted API key.",
        "severity":    "critical",
        "priority":    16,
    },
    {
        "name":        "JWT Token",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
        "replacement": "[REDACTED_JWT]",
        "description": "JSON Web Token (three base64url segments).",
        "severity":    "high",
        "priority":    17,
    },
    {
        "name":        "Private Key Block",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"-----BEGIN (?:RSA |DSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END",
        "replacement": "[REDACTED_PRIVATE_KEY]",
        "description": "PEM-encoded private key block.",
        "severity":    "critical",
        "priority":    18,
    },
    {
        "name":        "Database Connection String",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"(?i)(?:postgres|mysql|mongodb(?:\+srv)?|redis):\/\/[^\s]{10,}",
        "replacement": "[REDACTED_DB_URL]",
        "description": "Database connection string with credentials.",
        "severity":    "high",
        "priority":    19,
    },
    {
        "name":        "Generic API Key Header",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"(?i)(?:api[_-]?key|api[_-]?secret|access[_-]?token)\s*[=:]\s*['\"]?[A-Za-z0-9\-_.]{20,}['\"]?",
        "replacement": "[REDACTED_API_KEY]",
        "description": "Generic API key or secret in key=value format.",
        "severity":    "high",
        "priority":    20,
    },
    {
        "name":        "Generic High-Entropy Credential",
        "category":    "secret",
        "action":      "redact",
        "pattern":     r"(?i)(?:password|secret|token|credential)\s*[=:]\s*['\"]?[^\s'\"]{16,}['\"]?",
        "replacement": "[REDACTED_CREDENTIAL]",
        "description": "Generic password/secret/token in key=value format.",
        "severity":    "high",
        "priority":    21,
    },

    # ── PII (priority 60–80, redact) ─────────────────────────────────────────
    {
        "name":        "Email Address",
        "category":    "pii",
        "action":      "redact",
        "pattern":     r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
        "replacement": "[REDACTED_EMAIL]",
        "description": "Email address. High false-positive rate — disable if too noisy.",
        "severity":    "high",
        "priority":    60,
    },
    {
        "name":        "US Phone Number",
        "category":    "pii",
        "action":      "redact",
        "pattern":     r"(?:\+?1[-.\s]?)?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}",
        "replacement": "[REDACTED_PHONE]",
        "description": "US/Canada phone number in common formats.",
        "severity":    "high",
        "priority":    61,
    },
    {
        "name":        "US Social Security Number",
        "category":    "pii",
        "action":      "redact",
        "pattern":     r"\b\d{3}-\d{2}-\d{4}\b",
        "replacement": "[REDACTED_SSN]",
        "description": "US Social Security Number (###-##-#### format).",
        "severity":    "critical",
        "priority":    62,
    },
    {
        "name":        "Credit Card Number",
        "category":    "pii",
        "action":      "redact",
        "pattern":     r"\b(?:4[0-9]{12}(?:[0-9]{3})?|5[1-5][0-9]{14}|3[47][0-9]{13}|6(?:011|5[0-9]{2})[0-9]{12})\b",
        "replacement": "[REDACTED_CC]",
        "description": "Major credit card number (Visa, Mastercard, Amex, Discover).",
        "severity":    "critical",
        "priority":    63,
    },
    {
        "name":        "IPv4 Address",
        "category":    "pii",
        "action":      "redact",
        "pattern":     r"\b(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b",
        "replacement": "[REDACTED_IP]",
        "description": "IPv4 address. High false-positive rate — disable if too noisy.",
        "severity":    "low",
        "priority":    64,
    },
]


async def seed_builtin_rules(conn) -> None:
    """Insert built-in rules, skipping any that already exist by name."""
    inserted = 0
    for rule in BUILTIN_RULES:
        result = await conn.execute(
            """
            INSERT INTO guardrail_rules
                (name, category, action, pattern, replacement, description, severity, priority)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (name) DO NOTHING
            """,
            rule["name"], rule["category"], rule["action"],
            rule["pattern"], rule["replacement"], rule["description"],
            rule["severity"], rule["priority"],
        )
        if result.endswith("1"):
            inserted += 1

    if inserted:
        logger.info("Seeded %d built-in guardrail rules", inserted)
