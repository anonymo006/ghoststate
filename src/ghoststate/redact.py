"""Secret redaction utilities for GhostState CLI, receipts, and MCP outputs."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

SENSITIVE_ENV_NAME_TOKENS: tuple[str, ...] = ("KEY", "TOKEN", "SECRET", "PASSWORD")

_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{4,}"),
    re.compile(r"\bAKIA[0-9A-Z]{8,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-+=]{4,}", re.IGNORECASE),
)


def is_sensitive_env_name(name: str) -> bool:
    """Return True if an environment variable name contains KEY, TOKEN, SECRET, or PASSWORD."""
    upper = name.upper()
    return any(token in upper for token in SENSITIVE_ENV_NAME_TOKENS)


def split_env_secrets(
    pairs: Iterable[tuple[str, str]],
) -> tuple[list[str], list[str]]:
    """Split (name, value) pairs into (standard_secrets >= 8 chars, short_sensitive_secrets < 8 chars)."""
    standard: list[str] = []
    short_sensitive: list[str] = []
    for name, value in pairs:
        if not value:
            continue
        if len(value) >= 8:
            standard.append(value)
        elif is_sensitive_env_name(name):
            short_sensitive.append(value)
    return standard, short_sensitive


def _replace_short_secret(text: str, secret: str) -> str:
    """Mask a short (<4 char) sensitive value without corrupting unrelated words or exit codes."""
    if len(secret) == 1:
        pattern = re.compile(rf"(?<=[=:'\"]){re.escape(secret)}(?=['\"\s,;)]|$)")
    else:
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(secret)}(?![A-Za-z0-9_])")
    return pattern.sub("[REDACTED]", text)


def redact_secrets(
    text: str,
    secret_values: Iterable[str] = (),
    *,
    short_secret_values: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    """Mask captured secret values, short sensitive env vars, and common token patterns."""
    if not text:
        return text

    # Only mask generic values >= 8 chars so short ambient CI values (e.g. "root", "true")
    # do not corrupt ordinary error text; short values from sensitive var names still mask.
    standard_pool = {val for val in secret_values if len(val) >= 8}
    short_pool = {val for val in short_secret_values if 1 <= len(val) < 8}

    if env is not None:
        env_standard, env_short = split_env_secrets(env.items())
        standard_pool.update(env_standard)
        short_pool.update(env_short)

    masked = text
    for secret in sorted(standard_pool, key=len, reverse=True):
        if secret in masked:
            masked = masked.replace(secret, "[REDACTED]")

    for short_secret in sorted(short_pool, key=len, reverse=True):
        if 4 <= len(short_secret) < 8:
            if short_secret in masked:
                masked = masked.replace(short_secret, "[REDACTED]")
        elif short_secret in masked:
            masked = _replace_short_secret(masked, short_secret)

    for pattern in _TOKEN_PATTERNS:
        masked = pattern.sub(
            lambda m: "Bearer [REDACTED]" if m.group(0).lower().startswith("bearer ") else "[REDACTED]",
            masked,
        )
    return masked
