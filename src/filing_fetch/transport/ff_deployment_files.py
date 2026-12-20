"""Read explicit deployment JSON and expand the same declared local path tokens."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError


_TOKEN = re.compile(r"\$\{([^}]+)\}")


def read_json_object(path: Path, *, label: str = "company-wiki config") -> dict[str, Any]:
    """Read the explicit local configuration completely; preserve decoding errors."""
    try:
        selected = path.expanduser().resolve(strict=True)
        if not selected.is_file():
            raise FilingFetchError(f"{label} must be a file", code="config_error")
        with selected.open("rb") as stream:
            raw = stream.read()
    except (OSError, ValueError) as exc:
        raise FilingFetchError(
            f"{label} does not exist or is unreadable: {path}", code="config_error"
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, ValueError) as exc:
        raise FilingFetchError(
            f"invalid {label}: {type(exc).__name__}", code="config_error"
        ) from exc
    if not isinstance(payload, dict):
        raise FilingFetchError(f"{label} must be an object", code="config_error")
    return payload


def expand_config_path(
    value: object,
    *,
    field: str,
    skill_root: Path | None,
    config_path: Path | None = None,
    absolute: bool = False,
) -> Path:
    """Expand only existing tokens, never cwd-based relative deployment paths."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise FilingFetchError(f"{field} must be non-empty trimmed text", code="config_error")
    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token == "SKILL_ROOT" and skill_root is not None:
            return str(skill_root)
        if token == "USER_PROFILE":
            try:
                return os.environ.get("USERPROFILE") or str(Path.home())
            except RuntimeError as exc:
                raise FilingFetchError(f"no user profile available for {field}", code="config_error") from exc
        raise FilingFetchError(f"unsupported token in {field}: {token}", code="config_error")

    expanded = _TOKEN.sub(replace, value)
    if "${" in expanded:
        raise FilingFetchError(f"unsupported or incomplete token in {field}", code="config_error")
    path = Path(expanded).expanduser()
    if path.is_absolute():
        return path
    if absolute or config_path is None:
        raise FilingFetchError(
            f"{field} must be absolute after token expansion", code="config_error"
        )
    return config_path.expanduser().resolve(strict=True).parent / path
