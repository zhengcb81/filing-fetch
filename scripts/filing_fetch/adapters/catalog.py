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
import tempfile
from pathlib import Path
from typing import Any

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
from ff_local_source_prepare import prepare_existing_local_source
from ff_pathless_payload import contains_physical_field as _contains_physical_field
from ff_provider_cause import condition_cause, source_condition
from ff_source_failure import decode_local_source_reply, validate_query_failure
from filing_fetch import _clock
from ff_owner_paths import config_owner_base, configured_wiki_path
from filing_fetch.adapters import transport
from filing_fetch.adapters.legacy_resolution import _handle_from_resolution
from filing_fetch.usecases.catalog_port import CatalogPort as CatalogPort
from filing_fetch.domain.requests import (
    _command_arguments,
    _has_acquisition_identity,
    _identity_arguments,
    _source_query_request,
)


def _validate_company_wiki_root(root: Path) -> Path:
    """Compatibility alias; physical-root validation has one implementation."""
    return validate_company_wiki_root(root)


def load_company_wiki_root(*, config_path: Path | None = None) -> WikiEndpoint:
    """Load the persistent connection using the shared bounded config parser."""
    if config_path is not None and not isinstance(config_path, Path):
        raise TypeError("config_path must be pathlib.Path or None")
    selected = configured_wiki_path(config_path)
    return load_connection_root(selected, skill_root=config_owner_base(selected))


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

    def identify(
        self, request: dict[str, Any], *, deadline: float, stats: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        return self.run_json_retry(
            command=[*self.catalog_command(), "identify", *_identity_arguments(request)],
            action="identify", deadline=deadline, stats=stats,
        )

    def ensure(
        self, normalized_request: dict[str, Any], *, deadline: float,
        allow_download: bool, stats: dict[str, int],
    ) -> dict[str, Any]:
        command = [*self.catalog_command(), "ensure", *_command_arguments(normalized_request), "--source-ref-v2"]
        if allow_download:
            command.extend(self.acquisition_arguments())
        return self.run_json_retry(
            command=command, action="ensure", deadline=deadline, stats=stats,
            source_request=normalized_request,
        )

    def legacy_handle(
        self, resolution: dict[str, Any], request: dict[str, Any],
    ) -> dict[str, Any]:
        return _handle_from_resolution(resolution, request, self.root)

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
        child_failure: transport._ProcessChildFailed | None = None
        try:
            stdout, _, returncode = transport._run_bounded_json(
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
            child_failure = exc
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
        input_incomplete = child_failure is not None and child_failure.input_incomplete
        try:
            payload = decode_local_source_reply(
                stdout, action="query", returncode=returncode, input_incomplete=input_incomplete,
            )
            if not isinstance(payload, dict) or payload.get("schema_version") != "2.0":
                raise FilingFetchError(
                    "company-wiki source query schema is unsupported",
                    code="upstream_error",
                    stage="source_query",
                    producer_exit_code=returncode,
                    upstream_cause=source_condition("query", "invalid_producer_schema"),
                )
            if returncode != 0:
                validate_query_failure(payload, query, returncode=returncode)
        except FilingFetchError as exc:
            if input_incomplete:
                raise exc from child_failure
            raise
        status = payload.get("status")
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
            ) from child_failure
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
