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

COMPANY_WIKI_ROOT_ENV = "FF_COMPANY_WIKI_ROOT"
TRANSCRIPT_TOOL_ENV = "FF_TRANSCRIPT_TOOL"
LEGACY_TRANSCRIPT_TOOL_ENV = "EARNINGS_TRANSCRIPTS_TOOL"
MAX_STDOUT_BYTES_ENV = "FF_MAX_STDOUT_BYTES"
LEGACY_MAX_JSON_OUTPUT_BYTES_ENV = "FF_MAX_JSON_OUTPUT_BYTES"


def _require_positive_finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    number = float(value)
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


def _parse_float_env(source: Mapping[str, str], key: str, default: float) -> float:
    raw = source.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{key} must be a positive finite number") from exc
    return _require_positive_finite(key, parsed)


def _parse_int_env(
    source: Mapping[str, str], keys: tuple[str, ...], default: int
) -> int:
    for key in keys:
        raw = source.get(key)
        if raw is None or not raw.strip():
            continue
        try:
            parsed = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{key} must be a positive integer") from exc
        return _require_positive_int(key, parsed)
    return default


def env_company_wiki_root(env: Mapping[str, str] | None = None) -> str | None:
    """Return the raw ``FF_COMPANY_WIKI_ROOT`` env value if present in *env*."""
    source = os.environ if env is None else env
    if COMPANY_WIKI_ROOT_ENV not in source:
        return None
    return source[COMPANY_WIKI_ROOT_ENV]


def env_transcript_tool(env: Mapping[str, str] | None = None) -> str | None:
    """Return the configured transcript tool env override (``FF_TRANSCRIPT_TOOL`` first)."""
    source = os.environ if env is None else env
    for key in (TRANSCRIPT_TOOL_ENV, LEGACY_TRANSCRIPT_TOOL_ENV):
        if key in source:
            value = source[key]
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
    def from_env(cls, env: Mapping[str, str] | None = None) -> FFSettings:
        """Build validated settings with optional operator environment overrides."""
        source = os.environ if env is None else env
        defaults = cls()
        raw_wiki = env_company_wiki_root(source)
        wiki_root: Path | None = None
        if raw_wiki is not None:
            if not raw_wiki.strip() or raw_wiki != raw_wiki.strip():
                raise ValueError(f"{COMPANY_WIKI_ROOT_ENV} must be non-empty trimmed text")
            wiki_root = Path(raw_wiki).expanduser()
        raw_tool = env_transcript_tool(source)
        tool_path = Path(raw_tool).expanduser() if raw_tool else None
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
                source, ("FF_MAX_STDERR_BYTES",), defaults.max_stderr_bytes
            ),
            cleanup_grace_seconds=_parse_float_env(
                source, "FF_CLEANUP_GRACE_SECONDS", defaults.cleanup_grace_seconds
            ),
            company_wiki_root=wiki_root,
            transcript_tool=tool_path,
        )


DEFAULT_SETTINGS = FFSettings()

__all__ = [
    "COMPANY_WIKI_ROOT_ENV",
    "DEFAULT_SETTINGS",
    "FFSettings",
    "LEGACY_MAX_JSON_OUTPUT_BYTES_ENV",
    "LEGACY_TRANSCRIPT_TOOL_ENV",
    "MAX_STDOUT_BYTES_ENV",
    "TRANSCRIPT_TOOL_ENV",
    "env_company_wiki_root",
    "env_transcript_tool",
]
