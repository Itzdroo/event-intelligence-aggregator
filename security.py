"""Security helpers for redacting secrets from logs and UI messages."""

from __future__ import annotations

import os
import re

REDACTION_TOKEN = "[REDACTED]"
SENSITIVE_ENV_NAME_HINTS = (
    "PASSWORD",
    "PASS",
    "TOKEN",
    "SECRET",
    "API_KEY",
    "KEY",
    "COOKIE",
    "SESSION",
    "AUTH",
    "EMAIL",
    "USERNAME",
)
SKIP_SHORT_VALUES = {"", "none", "null", "true", "false"}


def _sensitive_env_values() -> list[str]:
    values: set[str] = set()
    for name, raw_value in os.environ.items():
        if not raw_value:
            continue
        upper_name = name.upper()
        if not any(hint in upper_name for hint in SENSITIVE_ENV_NAME_HINTS):
            continue
        value = str(raw_value).strip()
        if len(value) < 4 or value.lower() in SKIP_SHORT_VALUES:
            continue
        values.add(value)
    return sorted(values, key=len, reverse=True)


def redact_sensitive_text(value: object) -> str:
    """Redact known secret-like values from arbitrary text."""
    text = "" if value is None else str(value)
    if not text:
        return ""

    redacted = text
    for secret in _sensitive_env_values():
        redacted = redacted.replace(secret, REDACTION_TOKEN)

    # Generic key/value style redaction for defensive logging.
    redacted = re.sub(
        r"(?i)\b(password|passwd|token|api[_-]?key|secret)\b\s*[:=]\s*[^\s,;]+",
        lambda match: f"{match.group(1)}={REDACTION_TOKEN}",
        redacted,
    )
    redacted = re.sub(
        r"(?i)\b(bearer)\s+[a-z0-9._~+/=-]+",
        lambda match: f"{match.group(1)} {REDACTION_TOKEN}",
        redacted,
    )

    return redacted
