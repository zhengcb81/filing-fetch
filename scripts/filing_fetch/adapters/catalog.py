"""The typed CWP catalog port and its process-backed implementation.

Adapter layer. FF consumes only the published company-wiki request/result
boundary: typed commands built from the deployment connection, run through
the bounded transport, answered by JSON payloads. This module never touches
CWP's SQLite, internal implementation or deployment layout directly - the
connection object (ff_company_wiki_connection) is the single place that
knows it, and it stays owned by the host repo.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import ff_process_transport

from ff_errors import FilingFetchError
from ff_company_wiki_connection import (
    WikiEndpoint,
    acquisition_arguments,
    command_for,
    connection_cwd,
    connection_environment,
)
from ff_configuration import load_connection_root, validate_company_wiki_root
from ff_pathless_payload import contains_physical_field as _contains_physical_field
from ff_provider_cause import condition_cause, source_condition
from ff_source_failure import validate_query_failure
from filing_fetch import _clock
from filing_fetch._host import DEFAULT_COMPANY_WIKI_CONFIG, SKILL_ROOT
from filing_fetch.adapters import transport
from filing_fetch.domain.requests import (
    _command_arguments,
    _has_acquisition_identity,
    _source_query_request,
)


def _validate_company_wiki_root(root: Path) -> Path:
    """Compatibility alias; physical-root validation has one implementation."""
    return validate_company_wiki_root(root)


def load_company_wiki_root(*, config_path: Path | None = None) -> WikiEndpoint:
    """Load the persistent connection using the shared bounded config parser."""
    if config_path is not None and not isinstance(config_path, Path):
        raise TypeError("config_path must be pathlib.Path or None")
    return load_connection_root(config_path or DEFAULT_COMPANY_WIKI_CONFIG, skill_root=SKILL_ROOT)


@runtime_checkable
class CatalogPort(Protocol):
    """The published company-wiki capability FF consumes: typed commands in,
    JSON payloads out. Implementations own process transport and diagnostics;
    orchestration code consumes this port without knowing how or where the
    producer process runs."""

    def catalog_command(self) -> list[str]:
        """The deployment's catalog CLI prefix."""
        ...

    def acquisition_arguments(self) -> list[str]:
        """The deployment's download authorization arguments."""
        ...

    def run_json_retry(
        self, command: list[str], *, action: str, deadline: float,
        stats: dict[str, int] | None = None,
        source_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one catalog CLI command with deadline-bounded retry."""
        ...

    def source_query(
        self, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int],
    ) -> dict[str, Any]:
        """Run one DB-only source query and classify its result."""
        ...

    def legacy_operation(
        self, action: str, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int], allow_download: bool,
    ) -> dict[str, Any]:
        """Send one legacy v1 request; old authorization only narrows targets."""
        ...

    def prepare_local_source(
        self, source_request: dict[str, Any], *, deadline: float, stats: dict[str, int],
    ) -> None:
        """Ask the owner's local_prepare operation to index an existing local source."""
        ...


class WikiCatalogAdapter:
    """Process-backed CatalogPort over one resolved company-wiki connection."""

    def __init__(self, root: WikiEndpoint) -> None:
        self.root = root

    def catalog_command(self) -> list[str]:
        return command_for(self.root, "catalog")

    def acquisition_arguments(self) -> list[str]:
        return acquisition_arguments(self.root)

    def run_json_retry(
        self, command: list[str], *, action: str, deadline: float,
        stats: dict[str, int] | None = None,
        source_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return transport._run_company_wiki_json_retry(
            command=command, root=self.root, action=action, deadline=deadline, stats=stats,
            # The request binding rides only the operations that carry one, so
            # identify and the legacy commands keep their exact call shape.
            **({"source_request": source_request} if source_request is not None else {}),
        )

    def source_query(
        self, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int],
    ) -> dict[str, Any]:
        """Transport one DB-only query and classify its result."""
        remaining = deadline - _clock.time.monotonic()
        if remaining <= 0:
            raise FilingFetchError(
                "overall deadline exceeded before source query",
                code="upstream_error",
                upstream_cause=condition_cause(
                    "query",
                    "producer_deadline_exceeded",
                    provider_started=False,
                    usage_complete=True,
                )[1],
            )
        query = _source_query_request(normalized_request)
        command = command_for(self.root, "query")
        environment = connection_environment(self.root)
        stats["calls"] += 1
        try:
            stdout, stderr, returncode = transport._run_bounded_json(
                command,
                timeout_seconds=remaining,
                input_bytes=json.dumps(query, ensure_ascii=False).encode("utf-8"),
                cwd=str(connection_cwd(self.root)),
                env=environment,
            )
        except transport._ProcessChildTimeout as exc:
            code, cause = condition_cause(
                "query", "producer_deadline_exceeded"
            )
            raise FilingFetchError(
                "company-wiki source query exceeded its deadline budget",
                code=code,
                upstream_cause=cause,
            ) from exc
        except transport._ProcessOutputLimitExceeded as exc:
            code, cause = condition_cause(
                "query", "producer_output_exceeded"
            )
            raise FilingFetchError(
                "company-wiki source query exceeded the output byte cap",
                code=code,
                upstream_cause=cause,
            ) from exc
        except transport._ProcessChildFailed as exc:
            stdout, returncode = exc.stdout, exc.returncode
        except transport._ProcessChildStartFailed as exc:
            _, cause = condition_cause("query", "producer_start_failed")
            raise FilingFetchError(
                "company-wiki source query could not be started",
                code="upstream_error", upstream_cause=cause,
            ) from exc
        except ff_process_transport.TransportError as exc:
            code, cause = condition_cause(
                "query", "producer_transport_failure"
            )
            raise FilingFetchError(
                "company-wiki source query transport failure",
                code=code,
                upstream_cause=cause,
            ) from exc
        except OSError as exc:
            # A plain OSError may occur after execution; no usage/start guess.
            _, cause = condition_cause("query", "producer_transport_failure")
            raise FilingFetchError(
                "company-wiki source query transport failed",
                code="upstream_error", upstream_cause=cause,
            ) from exc
        try:
            payload = json.loads(stdout.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise FilingFetchError(
                "company-wiki source query stdout is not JSON",
                code="upstream_error",
                stage="source_query",
                producer_exit_code=returncode,
                upstream_cause=source_condition("query", "invalid_producer_schema"),
            ) from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != "2.0":
            raise FilingFetchError(
                "company-wiki source query schema is unsupported",
                code="upstream_error",
                stage="source_query",
                producer_exit_code=returncode,
                upstream_cause=source_condition("query", "invalid_producer_schema"),
            )
        status = payload.get("status")
        if returncode != 0:
            validate_query_failure(payload, query, returncode=returncode)
        if status != "found":
            errors = {
                "not_found": "not_found",
                "ambiguous": "ambiguous",
                "blocked": "source_blocked",
                "unavailable": "upstream_error",
            }
            if status not in errors:
                raise FilingFetchError(
                    "company-wiki source query status is invalid", code="upstream_error"
                )
            raise FilingFetchError(
                f"company-wiki source query {status}",
                code=errors[status],
                stage="source_query",
                upstream_cause=source_condition("query", payload.get("reason")),
                producer_exit_code=returncode,
            )
        if returncode != 0:
            raise FilingFetchError(
                "company-wiki source query returned found with nonzero exit",
                code="upstream_error",
            )
        return payload

    def legacy_operation(
        self, action: str, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int], allow_download: bool, command_prefix: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send one legacy request; old authorization only narrows target/caps."""
        scope = normalized_request.get("authorization") if allow_download else None
        effective_request = normalized_request
        if scope is not None and "acquisition_limits" not in effective_request:
            # The old request supplied bytes but no separate provider deadline.
            # Share the existing request deadline, and allow no provider fees.
            effective_request = dict(normalized_request, acquisition_limits={
                "max_bytes": scope["max_bytes"],
                "timeout_seconds": max(0, deadline - _clock.time.monotonic()),
                "max_cost_usd": "0",
            })
        prefix = self.catalog_command() if command_prefix is None else command_prefix
        command = [*prefix, action, *_command_arguments(effective_request)]
        if allow_download:
            if not _has_acquisition_identity(normalized_request):
                raise FilingFetchError(
                    "explicit download requires a market-qualified listing or verified issuer link"
                )
            command.extend(acquisition_arguments(self.root))
        scope_path = None
        try:
            if scope is not None:
                import tempfile

                with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False,
                                                 encoding="utf-8") as scope_file:
                    scope_path = Path(scope_file.name)
                    json.dump({key: scope[key] for key in
                               ("provider", "allowed_accessions", "max_items", "max_bytes")},
                              scope_file)
                command.extend(("--binding-file", str(scope_path)))
            return transport._run_company_wiki_json_retry(
                command=command, root=self.root, action=action, deadline=deadline,
                stats=stats,
            )
        finally:
            if scope_path is not None:
                scope_path.unlink(missing_ok=True)

    def prepare_local_source(
        self, source_request: dict[str, Any], *, deadline: float, stats: dict[str, int],
    ) -> None:
        from ff_local_source_prepare import prepare_existing_local_source

        prepare_existing_local_source(
            root=self.root,
            source_request=source_request,
            deadline=deadline, stats=stats,
            transport=transport._run_bounded_json,
            physical_fields=_contains_physical_field,
        )


def _run_source_query(
    *,
    root: WikiEndpoint,
    normalized_request: dict[str, Any],
    deadline: float,
    stats: dict[str, int],
) -> dict[str, Any]:
    """Compatibility entry: the pre-layering module-level source query."""
    return WikiCatalogAdapter(root).source_query(
        normalized_request=normalized_request, deadline=deadline, stats=stats,
    )


def _run_legacy_filing_command(
    *, action: str, command_prefix: list[str], normalized_request: dict[str, Any],
    root: WikiEndpoint, deadline: float, allow_download: bool, stats: dict[str, int],
) -> dict[str, Any]:
    """Compatibility entry: the pre-layering module-level legacy request."""
    return WikiCatalogAdapter(root).legacy_operation(
        action, normalized_request, deadline=deadline, stats=stats,
        allow_download=allow_download, command_prefix=command_prefix,
    )
