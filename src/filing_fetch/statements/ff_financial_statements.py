"""Thin client for historical financial statements (CN/US/HK) through company-wiki.

The single bounded subprocess implementation from ``ff_process_transport`` and
the single config resolution from ``ff_configuration`` are reused. This module
composes the CWP CLI adapter and the existing public filing-fetch entry.

Transport is byte-honest: the owner's ``financial-statements-response/1``
envelope — including every row's canonical annotations
(``canonical_metric_id`` / ``canonical_unit`` / ``canonical_preference`` /
``canonical_period_kind`` / ``canonical_fiscal_year`` / ``mapping_version``,
``cwp-canonical-statements/1``) and any future keys — is forwarded verbatim.
Nothing here projects, strips or re-shapes owner rows; consumers read the
canonical slots straight off the passthrough wire.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
from typing import Any

from filing_fetch.transport.ff_company_wiki_connection import WikiEndpoint, command_for, connection_cwd, connection_environment
from filing_fetch.transport.ff_configuration import (
    expand_config_path,
    load_connection_root,
    load_env_company_wiki_root,
    validate_company_wiki_root,
)
from filing_fetch.transport.ff_process_transport import (
    ChildFailed,
    ChildStartFailed,
    ChildTimeout,
    OutputLimitExceeded,
    TransportError,
    run_bounded_json as _run_bounded_json,
)
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_owner_paths import OWNER_ROOT, config_owner_base, configured_wiki_path
from filing_fetch.statements.ff_statement_usecase import (
    DEFAULT_INTENT,
    ERROR_STATUSES,
    INTENTS,
    KNOWLEDGE_MODES,
    REPORT_TYPES,
    REPORT_TYPE_ALIASES,
    RESPONSE_STATUSES,
    STATEMENTS_REQUEST_SCHEMA_VERSION,
    STATEMENTS_RESPONSE_SCHEMA_VERSION,
    STATEMENT_TYPES,
    SUPPORTED_MARKETS,
    read_statements,
    validate_request,
)
from filing_fetch.domain.settings import (
    COMPANY_WIKI_ROOT_ENV,
    DEFAULT_SETTINGS,
    FFSettings,
    LEGACY_MAX_JSON_OUTPUT_BYTES_ENV,
    MAX_STDOUT_BYTES_ENV,
)

CWP_MODULE = "company_wiki.source_catalog.financial_statements.cli"

MAX_STDOUT_BYTES = DEFAULT_SETTINGS.max_stdout_bytes


def build_cwp_command(root: WikiEndpoint) -> list[str]:
    return command_for(root, "financial_statements")


def _valid_error_envelope(stdout: bytes) -> dict[str, Any] | None:
    """Parse a child stdout that carries a structured error envelope."""
    try:
        envelope = json.loads(stdout.decode("utf-8", errors="strict"))
    except (UnicodeError, json.JSONDecodeError, AttributeError, RecursionError):
        return None
    if not isinstance(envelope, dict):
        return None
    if envelope.get("schema_version") != STATEMENTS_RESPONSE_SCHEMA_VERSION:
        return None
    if envelope.get("status") not in ERROR_STATUSES:
        return None
    return envelope


def fetch_statements(
    *, config_path: Path | None, request: dict[str, Any],
    timeout_seconds: float | None = None,
    before_dispatch: Callable[[], None] | None = None,
    on_child_exit: Callable[[int, bool], None] | None = None,
    settings: FFSettings | None = None,
) -> dict[str, Any]:
    """Use the public CWP transport behind the statement service."""
    effective_settings = (
        FFSettings.from_env(include_paths=False) if settings is None else settings
    )
    effective_timeout = (
        effective_settings.statements_timeout_seconds
        if timeout_seconds is None
        else timeout_seconds
    )
    has_env_stdout_cap = bool(
        os.environ.get(MAX_STDOUT_BYTES_ENV, "").strip()
        or os.environ.get(LEGACY_MAX_JSON_OUTPUT_BYTES_ENV, "").strip()
    )
    if settings is not None:
        stdout_cap = settings.max_stdout_bytes
    elif has_env_stdout_cap:
        stdout_cap = effective_settings.max_stdout_bytes
    else:
        stdout_cap = MAX_STDOUT_BYTES
    return read_statements(
        request=request,
        port=_StatementsTransport(
            config_path,
            stdout_cap_bytes=stdout_cap,
            company_wiki_root=effective_settings.company_wiki_root,
        ),
        timeout_seconds=effective_timeout,
        before_dispatch=before_dispatch,
        on_child_exit=on_child_exit,
    )


class _StatementsTransport:
    def __init__(
        self,
        config_path: Path | None,
        *,
        stdout_cap_bytes: int | None = None,
        company_wiki_root: Path | None = None,
    ) -> None:
        self._config_path = config_path
        self._stdout_cap_bytes = stdout_cap_bytes
        self._company_wiki_root = company_wiki_root

    def retrieve(
        self, request: dict[str, Any], *, timeout_seconds: float,
        before_dispatch: Callable[[], None] | None,
        on_child_exit: Callable[[int, bool], None] | None,
    ) -> object:
        root: WikiEndpoint
        if self._config_path is None:
            if self._company_wiki_root is not None:
                raw_root = str(self._company_wiki_root)
                expanded = (
                    expand_config_path(
                        raw_root,
                        field=COMPANY_WIKI_ROOT_ENV,
                        skill_root=OWNER_ROOT,
                        absolute=True,
                    )
                    if "${" in raw_root
                    else self._company_wiki_root
                )
                root = validate_company_wiki_root(expanded)
            else:
                override = load_env_company_wiki_root(skill_root=OWNER_ROOT)
                if override is not None:
                    root = override
                else:
                    config_path = configured_wiki_path(None)
                    root = load_connection_root(
                        config_path, skill_root=config_owner_base(config_path)
                    )
        else:
            config_path = configured_wiki_path(self._config_path)
            root = load_connection_root(config_path, skill_root=config_owner_base(config_path))
        command = build_cwp_command(root)
        environment = connection_environment(root)
        # Serialize before announcing dispatch. Invalid bytes cannot start a child.
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
        if before_dispatch is not None:
            before_dispatch()
        try:
            stdout, stderr, returncode = _run_bounded_json(
                command,
                timeout_seconds=timeout_seconds,
                input_bytes=payload,
                cwd=str(connection_cwd(root)),
                env=environment,
                stdout_cap_bytes=(
                    MAX_STDOUT_BYTES if self._stdout_cap_bytes is None else self._stdout_cap_bytes
                ),
            )
        except ChildFailed as exc:
            # A named producer refusal may accompany a closed input pipe.
            # Only an actual nonzero exit can make that refusal admissible.
            passthrough = (
                _valid_error_envelope(exc.stdout)
                if exc.permits_nonzero_reply(early_refusal=True)
                else None
            )
            if on_child_exit is not None:
                received = bool(exc.stdout) and (not exc.input_incomplete or passthrough is not None)
                on_child_exit(exc.returncode, received)
            if passthrough is not None:
                return passthrough
            raise FilingFetchError(
                "company-wiki financial statements child closed request input early"
                if exc.input_incomplete else "company-wiki financial statements child exited nonzero",
                code="upstream_error",
                producer_exit_code=exc.returncode,
            ) from exc
        except (ChildTimeout, OutputLimitExceeded, ChildStartFailed, TransportError) as exc:
            raise FilingFetchError(
                f"company-wiki financial statements child failed: {type(exc).__name__}",
                code="upstream_error",
            ) from exc
        if on_child_exit is not None:
            on_child_exit(returncode, bool(stdout))
        try:
            envelope = json.loads(stdout.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise FilingFetchError(
                "company-wiki financial statements response was not valid JSON",
                code="upstream_error",
            ) from exc
        return envelope


__all__ = [
    "CWP_MODULE",
    "DEFAULT_INTENT",
    "INTENTS",
    "KNOWLEDGE_MODES",
    "REPORT_TYPES",
    "REPORT_TYPE_ALIASES",
    "RESPONSE_STATUSES",
    "STATEMENT_TYPES",
    "STATEMENTS_REQUEST_SCHEMA_VERSION",
    "STATEMENTS_RESPONSE_SCHEMA_VERSION",
    "SUPPORTED_MARKETS",
    "build_cwp_command",
    "fetch_statements",
    "validate_request",
]
