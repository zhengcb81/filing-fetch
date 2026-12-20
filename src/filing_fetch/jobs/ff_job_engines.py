"""Configured adapters for the durable job's existing source operations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import filing_fetch.statements.ff_financial_statements as ff_financial_statements
import filing_fetch.transport.ff_v2_envelope as ff_v2_envelope
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_request_context import RequestContext
from filing_fetch.transcripts.ff_transcript_entrypoint import fetch_standalone_transcript
from filing_fetch import composition
from filing_fetch.domain.deadlines import filing_operation_deadline


def run_filing(
    request: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_seconds: float,
    stats: dict[str, int],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Resolve once and give the companion the same connection and deadline."""
    deadline = filing_operation_deadline(request, timeout_seconds=timeout_seconds)
    resolved_context: dict[str, RequestContext] = {}
    handle = composition.resolve_filing(
        request=request,
        config_path=config_path,
        context_out=resolved_context,
        timeout_seconds=timeout_seconds,
        stats=stats,
        source_ref_v2=True,
        deadline=deadline,
    )
    envelope = composition.complete_filing_v2(
        request=request, handle=handle, config_path=config_path, deadline=deadline, stats=stats,
        request_context=resolved_context.get("context"),
    )
    stats["downloads"] = envelope.get("downloads", stats["downloads"])
    return envelope, stats


def run_statements(
    request: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_seconds: float,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Count the owner subprocess here. Its usage block accounts for provider traffic."""
    envelope = ff_financial_statements.fetch_statements(
        config_path=config_path, request=request, timeout_seconds=timeout_seconds,
    )
    return envelope, {"calls": 1, "downloads": 0}


@dataclass(frozen=True, slots=True)
class ConfiguredJobExecutor:
    """Send the declared job only through its configured acquisition engine."""

    config_path: Path | None

    def execute(
        self, kind: str, request: dict[str, Any], *, timeout_seconds: float, stats: dict[str, int],
    ) -> tuple[dict[str, Any], dict[str, int]]:
        if kind == "filing.acquire":
            return run_filing(
                request, config_path=self.config_path, timeout_seconds=timeout_seconds, stats=stats,
            )
        if kind == "statements.acquire":
            return run_statements(request, config_path=self.config_path, timeout_seconds=timeout_seconds)
        envelope = fetch_standalone_transcript(
            request, config_path=self.config_path, timeout_seconds=timeout_seconds, stats=stats,
        )
        return envelope, stats


@dataclass(frozen=True, slots=True)
class OwnerRecoverySources:
    """Bind only reuse operations to a configured source owner."""

    config_path: Path | None
    timeout_seconds: float

    def lookup_filing(self, request: dict[str, Any], *, stats: dict[str, int]) -> dict[str, Any]:
        try:
            handle = composition.resolve_filing(
                request=request, config_path=self.config_path, timeout_seconds=self.timeout_seconds,
                stats=stats, source_ref_v2=True, catalog_only=True,
            )
        except FilingFetchError as exc:
            if exc.code != "not_found" or (exc.upstream_cause or {}).get("operation") != "query":
                raise
            return {"status": "gap", "filing": {"status": "gap", "reason": "local_catalog_not_found"}}
        return ff_v2_envelope.success_envelope(
            request, handle, {"status": "not_requested", "retryable": False}, stats,
        )

    def lookup_statements(self, request: dict[str, Any], *, stats: dict[str, int]) -> dict[str, Any]:
        envelope, observed = run_statements(
            request, config_path=self.config_path, timeout_seconds=self.timeout_seconds,
        )
        stats.update(observed)
        return envelope

    def lookup_transcript(self, request: dict[str, Any], *, stats: dict[str, int]) -> dict[str, Any]:
        return fetch_standalone_transcript(
            request, config_path=self.config_path, timeout_seconds=self.timeout_seconds, stats=stats,
        )
