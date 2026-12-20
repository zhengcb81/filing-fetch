"""Thin bounded transport for CWP-owned local intake after an explicit reuse miss."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
import time
from typing import Any

import filing_fetch.transport.ff_process_transport as ff_process_transport
from filing_fetch.transport.ff_provider_cause import condition_cause, source_condition
from filing_fetch.transport.ff_source_ref import validate_source_ref
from filing_fetch.transport.ff_source_failure import decode_local_source_reply
from filing_fetch.jobs.ff_local_preparation_observation import local_preparation_observation
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_company_wiki_connection import WikiEndpoint, command_for, connection_cwd, connection_environment

_RESULT_FIELDS = frozenset({
    "schema_version", "status", "reason", "source_ref", "blocks_download",
    "operations", "diagnostics", "download_events",
})
# FF-G05: these are representation defaults, not business rules. An operator
# whose local library legitimately needs a wider intake raises them through the
# environment instead of editing this consumer.
_DEFAULT_MAX_CANDIDATES = 64
_DEFAULT_MAX_BYTES = 128 * 1024 * 1024


def _configured(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _limits(remaining: float) -> dict[str, Any]:
    return {
        "max_candidates": _configured("FF_LOCAL_PREPARE_MAX_CANDIDATES", _DEFAULT_MAX_CANDIDATES),
        "max_bytes": _configured("FF_LOCAL_PREPARE_MAX_BYTES", _DEFAULT_MAX_BYTES),
        "timeout_seconds": min(remaining, 600),
    }


def _validated(payload: Any, physical_fields: Callable[[object], bool], *, limits: dict) -> bool:
    if (not isinstance(payload, dict) or not _RESULT_FIELDS <= set(payload)
            or payload.get("schema_version") != "local-source-prepare/1"
            or type(payload.get("download_events")) is not int or payload["download_events"] != 0
            or type(payload.get("blocks_download")) is not bool
            or not isinstance(payload.get("operations"), list)
            or not isinstance(payload.get("diagnostics"), list)
            or not isinstance(payload.get("reason"), str)
            or physical_fields(payload)):
        raise FilingFetchError("invalid local preparation receipt", code="upstream_error",
                               stage="local_prepare", upstream_cause=source_condition("local_prepare", "invalid_producer_schema"))
    status = payload["status"]
    if status == "ready":
        validate_source_ref(payload["source_ref"])
        if payload["blocks_download"]:
            raise FilingFetchError("contradictory local preparation result",
                                   code="upstream_error", stage="local_prepare")
        return True
    errors = {"not_found": "not_found", "blocked": "source_blocked",
              "unavailable": "upstream_error", "ambiguous": "ambiguous"}
    if status not in errors or payload["source_ref"] is not None:
        raise FilingFetchError("invalid local preparation status", code="upstream_error",
                               stage="local_prepare")
    cause = source_condition("local_prepare", payload["reason"])
    raise FilingFetchError(f"local source preparation {status}: {cause['code']}",
                           code=errors[status], stage="local_prepare",
                           upstream_cause=cause,
                           local_preparation_observation=local_preparation_observation(payload, limits))


def prepare_existing_local_source(
    *, root: WikiEndpoint, source_request: dict[str, Any], deadline: float,
    stats: dict[str, int], transport: Callable[..., tuple[bytes, bytes, int]],
    physical_fields: Callable[[object], bool],
) -> None:
    """No filesystem interpretation or provider fallback lives in this consumer."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FilingFetchError("deadline exceeded before local preparation",
                               code="upstream_error", stage="local_prepare")
    request: dict[str, Any] = {
        "schema_version": "local-source-prepare-request/1",
        "source_request": source_request,
        "limits": _limits(remaining),
    }
    command = [*command_for(root, "local_prepare"), "--request", "-"]
    environment = connection_environment(root)
    stats["calls"] += 1
    child_failure: ff_process_transport.ChildFailed | None = None
    try:
        stdout, _, returncode = transport(
            command, timeout_seconds=remaining,
            input_bytes=json.dumps(request, ensure_ascii=False).encode("utf-8"),
            cwd=str(connection_cwd(root)), env=environment,
        )
    except ff_process_transport.ChildFailed as exc:
        child_failure = exc
        stdout, returncode = exc.stdout, exc.returncode
    except ff_process_transport.ChildTimeout as exc:
        raise FilingFetchError("local preparation exceeded deadline", code="upstream_error", stage="local_prepare",
                               upstream_cause=condition_cause("local_prepare", "producer_deadline_exceeded")[1]) from exc
    except ff_process_transport.OutputLimitExceeded as exc:
        raise FilingFetchError("local preparation exceeded output limit", code="upstream_error", stage="local_prepare",
                               upstream_cause=condition_cause("local_prepare", "producer_output_exceeded")[1]) from exc
    except ff_process_transport.ChildStartFailed as exc:
        raise FilingFetchError("local preparation failed to start", code="upstream_error", stage="local_prepare",
                               upstream_cause=condition_cause("local_prepare", "producer_start_failed")[1]) from exc
    except (ff_process_transport.TransportError, OSError) as exc:
        raise FilingFetchError("local preparation transport failed", code="upstream_error",
                               stage="local_prepare", upstream_cause=condition_cause("local_prepare", "producer_transport_failure")[1]) from exc
    input_incomplete = child_failure is not None and child_failure.input_incomplete
    try:
        payload = decode_local_source_reply(
            stdout, action="local_prepare", returncode=returncode, input_incomplete=input_incomplete,
        )
    except FilingFetchError as exc:
        if input_incomplete:
            raise exc from child_failure
        raise
    try:
        _validated(payload, physical_fields, limits=request["limits"])
    except FilingFetchError as exc:
        exc.producer_exit_code = returncode
        if child_failure is not None:
            raise exc from child_failure
        raise
    if returncode != 0:
        raise FilingFetchError("ready local preparation returned nonzero exit",
                               code="upstream_error", stage="local_prepare")
