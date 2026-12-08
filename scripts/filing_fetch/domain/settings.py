"""Typed, validated runtime defaults and environment override keys for filing-fetch.

Pure domain module: uses only the Python standard library and never imports
adapters, transport, configuration readers, or CLI entrypoints.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re

COMPANY_WIKI_ROOT_ENV = "FF_COMPANY_WIKI_ROOT"
TRANSCRIPT_TOOL_ENV = "FF_TRANSCRIPT_TOOL"
LEGACY_TRANSCRIPT_TOOL_ENV = "EARNINGS_TRANSCRIPTS_TOOL"
MAX_STDOUT_BYTES_ENV = "FF_MAX_STDOUT_BYTES"
LEGACY_MAX_JSON_OUTPUT_BYTES_ENV = "FF_MAX_JSON_OUTPUT_BYTES"
MAX_STDERR_BYTES_ENV = "FF_MAX_STDERR_BYTES"
CLEANUP_GRACE_SECONDS_ENV = "FF_CLEANUP_GRACE_SECONDS"

_ASCII_POS_INT_RE = re.compile(r"\A\+?[0-9]+\Z")
_ASCII_FLOAT_RE = re.compile(
    r"\A[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z"
)
_PATH_TOKEN_RE = re.compile(r"\$\{([^}]+)\}")


def _require_positive_finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a positive finite number") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return number


def _require_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _require_optional_path(name: str, value: object) -> Path | None:
    if value is None:
        return None
    if not isinstance(value, Path):
        raise TypeError(f"{name} must be pathlib.Path or None")
    return value


def _parse_float_env(source: Mapping[str, object], key: str, default: float) -> float:
    if key not in source:
        return default
    raw = source[key]
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be a positive finite number")
    stripped = raw.strip()
    if not stripped:
        return default
    if not _ASCII_FLOAT_RE.fullmatch(stripped):
        raise ValueError(f"{key} must be a positive finite number")
    try:
        parsed = float(stripped)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{key} must be a positive finite number") from exc
    return _require_positive_finite(key, parsed)


def _parse_int_env(
    source: Mapping[str, object], keys: tuple[str, ...], default: int
) -> int:
    for key in keys:
        if key not in source:
            continue
        raw = source[key]
        if not isinstance(raw, str):
            raise ValueError(f"{key} must be a positive integer")
        stripped = raw.strip()
        if not stripped:
            continue
        if not _ASCII_POS_INT_RE.fullmatch(stripped):
            raise ValueError(f"{key} must be a positive integer")
        try:
            parsed = int(stripped)
        except ValueError as exc:
            raise ValueError(f"{key} must be a positive integer") from exc
        return _require_positive_int(key, parsed)
    return default


def _expand_env_path(
    raw: object,
    *,
    field: str,
    source: Mapping[str, object],
    skill_root: Path | None = None,
) -> Path:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise ValueError(f"{field} must be non-empty trimmed text")

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token == "SKILL_ROOT" and skill_root is not None:
            return str(skill_root)
        if token == "USER_PROFILE":
            profile = source.get("USERPROFILE")
            if isinstance(profile, str) and profile:
                return profile
            env_profile = os.environ.get("USERPROFILE")
            if env_profile:
                return env_profile
            try:
                return str(Path.home())
            except RuntimeError as exc:
                raise ValueError(f"no user profile available for {field}") from exc
        raise ValueError(f"unsupported token in {field}: {token}")

    expanded = _PATH_TOKEN_RE.sub(replace, raw)
    if "${" in expanded:
        raise ValueError(f"unsupported or incomplete token in {field}")
    return Path(expanded).expanduser()


def env_company_wiki_root(env: Mapping[str, object] | None = None) -> str | None:
    """Return the raw ``FF_COMPANY_WIKI_ROOT`` env value if present in *env*."""
    source: Mapping[str, object] = os.environ if env is None else env
    if COMPANY_WIKI_ROOT_ENV not in source:
        return None
    value = source[COMPANY_WIKI_ROOT_ENV]
    if not isinstance(value, str):
        raise ValueError(f"{COMPANY_WIKI_ROOT_ENV} must be non-empty trimmed text")
    return value


def env_transcript_tool(env: Mapping[str, object] | None = None) -> str | None:
    """Return the raw transcript tool env override (``FF_TRANSCRIPT_TOOL`` first).

    An explicit ``FF_TRANSCRIPT_TOOL`` entry (even empty or whitespace-only)
    never falls through to ``EARNINGS_TRANSCRIPTS_TOOL``.
    """
    source: Mapping[str, object] = os.environ if env is None else env
    if TRANSCRIPT_TOOL_ENV in source:
        value = source[TRANSCRIPT_TOOL_ENV]
        if not isinstance(value, str):
            raise ValueError(f"{TRANSCRIPT_TOOL_ENV} must be non-empty trimmed text")
        return value
    if LEGACY_TRANSCRIPT_TOOL_ENV in source:
        value = source[LEGACY_TRANSCRIPT_TOOL_ENV]
        if not isinstance(value, str):
            raise ValueError(f"{LEGACY_TRANSCRIPT_TOOL_ENV} must be non-empty trimmed text")
        if value:
            return value
    return None


@dataclass(frozen=True, slots=True)
class FFSettings:
    """Centralized, validated defaults for timeouts, byte caps, and env overrides."""

    filing_timeout_seconds: float = 900.0
    statements_timeout_seconds: float = 300.0
    job_action_timeout_seconds: float = 300.0
    job_action_lock_timeout_seconds: float = 5.0
    job_reconcile_lock_timeout_seconds: float = 10.0
    job_run_lock_timeout_seconds: float = 10.0
    max_stdout_bytes: int = 32 * 1024 * 1024
    max_stderr_bytes: int = 64 * 1024
    cleanup_grace_seconds: float = 2.5
    company_wiki_root: Path | None = None
    transcript_tool: Path | None = None

    def __post_init__(self) -> None:
        _require_positive_finite("filing_timeout_seconds", self.filing_timeout_seconds)
        _require_positive_finite("statements_timeout_seconds", self.statements_timeout_seconds)
        _require_positive_finite("job_action_timeout_seconds", self.job_action_timeout_seconds)
        _require_positive_finite(
            "job_action_lock_timeout_seconds", self.job_action_lock_timeout_seconds
        )
        _require_positive_finite(
            "job_reconcile_lock_timeout_seconds", self.job_reconcile_lock_timeout_seconds
        )
        _require_positive_finite("job_run_lock_timeout_seconds", self.job_run_lock_timeout_seconds)
        _require_positive_int("max_stdout_bytes", self.max_stdout_bytes)
        _require_positive_int("max_stderr_bytes", self.max_stderr_bytes)
        _require_positive_finite("cleanup_grace_seconds", self.cleanup_grace_seconds)
        _require_optional_path("company_wiki_root", self.company_wiki_root)
        _require_optional_path("transcript_tool", self.transcript_tool)

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, object] | None = None,
        *,
        include_paths: bool = True,
        skill_root: Path | None = None,
    ) -> FFSettings:
        """Build validated settings with optional operator environment overrides."""
        source: Mapping[str, object] = os.environ if env is None else env
        defaults = cls()
        wiki_root: Path | None = None
        tool_path: Path | None = None
        if include_paths:
            raw_wiki = env_company_wiki_root(source)
            if raw_wiki is not None:
                wiki_root = _expand_env_path(
                    raw_wiki,
                    field=COMPANY_WIKI_ROOT_ENV,
                    source=source,
                    skill_root=skill_root,
                )
            raw_tool = env_transcript_tool(source)
            if raw_tool is not None:
                tool_field = (
                    TRANSCRIPT_TOOL_ENV
                    if TRANSCRIPT_TOOL_ENV in source
                    else LEGACY_TRANSCRIPT_TOOL_ENV
                )
                tool_path = _expand_env_path(
                    raw_tool,
                    field=tool_field,
                    source=source,
                    skill_root=skill_root,
                )
        return cls(
            filing_timeout_seconds=_parse_float_env(
                source, "FF_FILING_TIMEOUT_SECONDS", defaults.filing_timeout_seconds
            ),
            statements_timeout_seconds=_parse_float_env(
                source, "FF_STATEMENTS_TIMEOUT_SECONDS", defaults.statements_timeout_seconds
            ),
            job_action_timeout_seconds=_parse_float_env(
                source, "FF_JOB_ACTION_TIMEOUT_SECONDS", defaults.job_action_timeout_seconds
            ),
            job_action_lock_timeout_seconds=_parse_float_env(
                source,
                "FF_JOB_ACTION_LOCK_TIMEOUT_SECONDS",
                defaults.job_action_lock_timeout_seconds,
            ),
            job_reconcile_lock_timeout_seconds=_parse_float_env(
                source,
                "FF_JOB_RECONCILE_LOCK_TIMEOUT_SECONDS",
                defaults.job_reconcile_lock_timeout_seconds,
            ),
            job_run_lock_timeout_seconds=_parse_float_env(
                source,
                "FF_JOB_RUN_LOCK_TIMEOUT_SECONDS",
                defaults.job_run_lock_timeout_seconds,
            ),
            max_stdout_bytes=_parse_int_env(
                source,
                (MAX_STDOUT_BYTES_ENV, LEGACY_MAX_JSON_OUTPUT_BYTES_ENV),
                defaults.max_stdout_bytes,
            ),
            max_stderr_bytes=_parse_int_env(
                source, (MAX_STDERR_BYTES_ENV,), defaults.max_stderr_bytes
            ),
            cleanup_grace_seconds=_parse_float_env(
                source, CLEANUP_GRACE_SECONDS_ENV, defaults.cleanup_grace_seconds
            ),
            company_wiki_root=wiki_root,
            transcript_tool=tool_path,
        )


DEFAULT_SETTINGS = FFSettings()

__all__ = [
    "CLEANUP_GRACE_SECONDS_ENV",
    "COMPANY_WIKI_ROOT_ENV",
    "DEFAULT_SETTINGS",
    "FFSettings",
    "LEGACY_MAX_JSON_OUTPUT_BYTES_ENV",
    "LEGACY_TRANSCRIPT_TOOL_ENV",
    "MAX_STDERR_BYTES_ENV",
    "MAX_STDOUT_BYTES_ENV",
    "TRANSCRIPT_TOOL_ENV",
    "env_company_wiki_root",
    "env_transcript_tool",
]
