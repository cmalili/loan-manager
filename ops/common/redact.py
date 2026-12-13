"""Remove secrets and personal data from text before an agent or a log sees it.

Lesson: Security and Access Control in MCP, "Privacy and Sensitive Data"
(sanitize passwords, keys and personal data; mask while keeping the record
useful). Design, section 7: logs are redacted before an agent sees them.
GitHub already hides the repository's own secrets in job logs (`***`); this
catches what it doesn't know about: tokens printed by tools, credentials in
URLs, secret assignments, private keys and email addresses.

It is defense in depth, not a guarantee: a secret in an unknown format can
still get through, which is why staging holds fake data only.
"""

from __future__ import annotations

import re

# API_KEY = "...", "token": "..." (a quoted literal of 8 characters or more)
_QUOTED_ASSIGNMENT = (
    re.compile(
        r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_KEY)[A-Z0-9_]*"
        r"['\"]?\s*[=:]\s*)(['\"])(?!\*{3}|\[REDACTED)([^'\"\s]{8,})\2"
    ),
    r"\1\2[REDACTED]\2",
)

_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
            re.S,
        ),
        "[REDACTED private key]",
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
        "[REDACTED github token]",
    ),
    (re.compile(r"\blmops_[A-Za-z0-9_-]{20,}"), "[REDACTED lm-ops key]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[REDACTED aws key]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "[REDACTED jwt]",
    ),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[REDACTED]"),
    # scheme://user:password@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+@"), r"\1[REDACTED]@"),
    _QUOTED_ASSIGNMENT,
    # PASSWORD=..., API_KEY: ..., AUTH_SECRET_KEY=... (unquoted: logs and env files)
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_KEY)[A-Z0-9_]*)"
            r"(\s*[=:]\s*)(?!\*{3}|\[REDACTED)([^\s'\",]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"
        ),
        "[REDACTED email]",
    ),
]


# For source code (diffs, files), the unquoted rule above would hide code such
# as `password_hash = hash_password(password)`, which a reviewer must see. In
# code, an unquoted value is redacted only if it looks like a secret literal: 12
# or more token characters with letters and digits, not followed by a call,
# attribute or index (`.env` files, YAML).
_CODE_UNQUOTED = (
    re.compile(
        r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_KEY)[A-Z0-9_]*)"
        r"(\s*[=:]\s*)(?!\*{3}|\[REDACTED)(?=[A-Z0-9_+/=-]*[0-9])(?=[A-Z0-9_+/=-]*[A-Z])"
        r"([A-Z0-9_+/=-]{12,})(?![\w(.\[])"
    ),
    r"\1\2[REDACTED]",
)
_UNQUOTED = _RULES[_RULES.index(_QUOTED_ASSIGNMENT) + 1]
_CODE_RULES = [_CODE_UNQUOTED if rule is _UNQUOTED else rule for rule in _RULES]


def redact(text: str, *, code: bool = False) -> tuple[str, int]:
    """The text with secrets replaced, and how many replacements were made.

    code=True for source code: unquoted `name = value` assignments stay visible.
    """
    total = 0
    for pattern, replacement in _CODE_RULES if code else _RULES:
        text, count = pattern.subn(replacement, text)
        total += count
    return text, total


def redact_lines(lines: list[str], *, code: bool = False) -> tuple[list[str], int]:
    total = 0
    cleaned = []
    for line in lines:
        line, count = redact(line, code=code)
        cleaned.append(line)
        total += count
    return cleaned, total
