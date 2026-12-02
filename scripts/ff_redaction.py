"""Credential-safe projection of text and JSON values."""

from __future__ import annotations

import re


_AUTHORIZATION = re.compile(
    r"(?im)\bauthorization[\"']?[ \t]*[:=](?:[ \t]|\r?\n[ \t]+)*[\"']?(?:bearer|basic)\b[^\r\n,;]*"
    r"(?:\r?\n[ \t]+[^\r\n]*)*"
)
_CREDENTIAL_URL = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@")
_CREDENTIAL_PREFIX = re.compile(r"(?i)(?:sk-|tvly-|gh[pousr]_|AIza)[a-z0-9_-]{8,}")
_API_CREDENTIAL = re.compile(
    r"(?i)(\b(?:access[_-]?token|api[_-]?key|client[_-]?secret|password)"
    r"[\"']?\s*[:=]\s*[\"']?)[^\s,\"';&]+"
)


def redact_text(value: str) -> str:
    """Remove credential shapes from human-facing text before writing any stream."""
    value = _AUTHORIZATION.sub("Authorization: <redacted>", value)
    value = _CREDENTIAL_URL.sub(r"\1<redacted>@", value)
    value = _CREDENTIAL_PREFIX.sub("<redacted>", value)
    return _API_CREDENTIAL.sub(r"\1<redacted>", value)


def redact_diagnostic(value):
    """Project a JSON-compatible diagnostic without retaining credential headers."""
    if isinstance(value, dict):
        return {
            redact_text(key): "<redacted>" if key.lower().replace("-", "_") in {
                "authorization", "proxy_authorization", "api_key", "access_token", "password", "client_secret",
            } else redact_diagnostic(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_diagnostic(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value
