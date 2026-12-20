"""Credential-safe projection of text and JSON values."""

from __future__ import annotations

import re


_AUTH_HEADER = re.compile(
    r"(?im)\b(?:proxy[-_])?authorization[\"']?[ \t]*[:=]"
    r"(?:[ \t]|(?:\r?\n|\\r\\n|\\n|\\r)(?:[ \t]|\\t)+)*"
    r"(?:[\"']?(?:bearer|basic|token|digest|apikey|api-key)\b"
    r"(?:[ \t]|(?:\r?\n|\\r\\n|\\n|\\r)(?:[ \t]|\\t)+)*)?"
    r"[^\"'\r\n,;}\]]+"
    r"(?:(?:\r?\n|\\r\\n|\\n|\\r)(?:[ \t]|\\t)+[^\"'\r\n,;}\]]*)*"
)
_COOKIE_HEADER = re.compile(
    r"(?im)\b((?:set[-_])?cookie[\"']?[ \t]*:[ \t]*)"
    r"[^\"'\r\n}]+"
    r"(?:(?:\r?\n|\\r\\n|\\n|\\r)(?:[ \t]|\\t)+[^\"'\r\n}]*)*"
)
_BARE_BEARER = re.compile(
    r"(?i)\b(bearer)(?:[ \t]+|(?:(?:\r?\n|\\r\\n|\\n|\\r)(?:[ \t]|\\t)+))"
    r"(?!<redacted>)[A-Za-z0-9._~+/=-]{6,}"
)
_BARE_BASIC = re.compile(
    r"(?i)\b(basic)(?:[ \t]+|(?:(?:\r?\n|\\r\\n|\\n|\\r)(?:[ \t]|\\t)+))"
    r"(?!<redacted>)"
    r"(?=[A-Za-z0-9+/=_-]*(?:[0-9+/=]|[a-z](?-i:[A-Z])|(?-i:[A-Z]{2})))"
    r"[A-Za-z0-9+/=_-]{8,}"
)
_CREDENTIAL_URL = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@")
_CREDENTIAL_PREFIX = re.compile(r"(?i)(?:sk-|tvly-|gh[pousr]_|AIza)[a-z0-9_-]{8,}")
_API_CREDENTIAL = re.compile(
    r"(?i)((?:^|(?<=[\s,{?&;\"'\[(]))"
    r"(?:[a-z0-9_.-]*?[_-])?"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|"
    r"client[_-]?secret|api[_-]?secret|app[_-]?secret|password|passwd|secret|token)"
    r"[\"']?[ \t]*[:=][ \t]*[\"']?)"
    r"(?!<redacted>)[^\s,\"';&}\]]+"
)
_SENSITIVE_KEYS = frozenset({
    "authorization",
    "proxy_authorization",
    "cookie",
    "set_cookie",
    "x_api_key",
    "api_key",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "token",
    "password",
    "passwd",
    "client_secret",
    "api_secret",
    "app_secret",
    "secret",
})


def redact_text(value: str) -> str:
    """Remove credential shapes from human-facing text before writing any stream."""
    value = _AUTH_HEADER.sub("Authorization: <redacted>", value)
    value = _COOKIE_HEADER.sub(r"\1<redacted>", value)
    value = _BARE_BEARER.sub(r"\1 <redacted>", value)
    value = _BARE_BASIC.sub(r"\1 <redacted>", value)
    value = _CREDENTIAL_URL.sub(r"\1<redacted>@", value)
    value = _CREDENTIAL_PREFIX.sub("<redacted>", value)
    return _API_CREDENTIAL.sub(r"\1<redacted>", value)


def redact_diagnostic(value):
    """Project a JSON-compatible diagnostic without retaining credential headers."""
    if isinstance(value, dict):
        return {
            redact_text(key): "<redacted>" if key.lower().replace("-", "_") in _SENSITIVE_KEYS
            else redact_diagnostic(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_diagnostic(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value
