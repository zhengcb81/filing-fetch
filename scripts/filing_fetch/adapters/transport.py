"""Bounded process transport to company-wiki and its diagnostics classification.

Adapter layer: this is the only place that starts producer processes. stdout
is capped DURING read at MAX_JSON_OUTPUT_BYTES, all subprocesses share one
request deadline, each call reaps the process tree it created, transient
catalog contention is retried with jittered exponential backoff bounded by
the deadline, and every failure is classified through the shared closed
vocabulary (ff_provider_cause) so codes and causes cannot drift.
"""

from __future__ import annotations

import json
import random
import sys
from typing import Any

# The shared bounded process layer both JSON runners call.
import ff_process_transport
from ff_process_transport import (
    ChildFailed as _ProcessChildFailed,
    ChildStartFailed as _ProcessChildStartFailed,
    ChildTimeout as _ProcessChildTimeout,
    OutputLimitExceeded as _ProcessOutputLimitExceeded,
    run_bounded_json as _run_bounded_json,
)
from ff_company_wiki_connection import WikiEndpoint, command_for, connection_cwd, connection_environment
from ff_local_source_prepare import prepare_existing_local_source
from ff_pathless_payload import contains_physical_field
from ff_provider_cause import (
    classify_stderr,
    condition_cause,
    diagnose_stderr_observation,
    source_condition,
)
from ff_runtime_log import redact_text
from ff_errors import FilingFetchError
from ff_source_failure import (
    decode_failure, decode_local_source_reply, invalid_result, source_request_id, validate_query_failure,
)
from filing_fetch import _clock
from filing_fetch.domain.operations import (
    _pathless_operation_handle,
    _validated_operation,
)

# Exponential backoff for transient catalog lock contention (Phase 15.2,
# ZR-205: jitter + cap + deadline bound, no sleep past the deadline).
CATALOG_LOCKED_BACKOFF_SECONDS = 5.0
CATALOG_LOCKED_BACKOFF_MULTIPLIER = 2.0
CATALOG_LOCKED_BACKOFF_MAX_SECONDS = 60.0
CATALOG_LOCKED_BACKOFF_JITTER = 0.2  # ±20% uniform jitter around the backoff

# ZR-205: canonical error codes emitted by company-wiki's error taxonomy
# (ZR-204).  These are the only codes the deadline-aware auto-retry loop
# spins on; everything else (worker_paused, fatal, ...) is fail-closed.
_CATALOG_RETRY_CODES = frozenset({"catalog_locked", "catalog_busy", "db_timeout"})


def run_catalog_query(
    *, root: WikiEndpoint, query: dict[str, Any], deadline: float, stats: dict[str, int],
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
    command = command_for(root, "query")
    environment = connection_environment(root)
    stats["calls"] += 1
    child_failure: _ProcessChildFailed | None = None
    try:
        stdout, _, returncode = _run_bounded_json(
            command,
            timeout_seconds=remaining,
            input_bytes=json.dumps(query, ensure_ascii=False).encode("utf-8"),
            cwd=str(connection_cwd(root)),
            env=environment,
        )
    except _ProcessChildTimeout as exc:
        code, cause = condition_cause(
            "query", "producer_deadline_exceeded"
        )
        raise FilingFetchError(
            "company-wiki source query exceeded its deadline budget",
            code=code,
            upstream_cause=cause,
        ) from exc
    except _ProcessOutputLimitExceeded as exc:
        code, cause = condition_cause(
            "query", "producer_output_exceeded"
        )
        raise FilingFetchError(
            "company-wiki source query exceeded the output byte cap",
            code=code,
            upstream_cause=cause,
        ) from exc
    except _ProcessChildFailed as exc:
        child_failure = exc
        stdout, returncode = exc.stdout, exc.returncode
    except _ProcessChildStartFailed as exc:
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

def run_local_preparation(
    *, root: WikiEndpoint, source_request: dict[str, Any], deadline: float, stats: dict[str, int],
) -> None:
    """Hand the no-download intake request to the same bounded process owner."""
    prepare_existing_local_source(
        root=root, source_request=source_request, deadline=deadline, stats=stats,
        transport=_run_bounded_json, physical_fields=contains_physical_field,
    )


def _run_company_wiki_json(
    *,
    command: list[str],
    root: WikiEndpoint,
    timeout_seconds: float,
    action: str,
    stats: dict[str, int] | None = None,
    source_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One company-wiki CLI call through the shared bounded process layer.

    stdout is capped DURING read at ``MAX_JSON_OUTPUT_BYTES`` (actual bytes);
    stderr is concurrently read with its own finite cap and only used for
    structured error classification. The timeout is the caller's remaining
    shared deadline — the layer never renews it. The layer reaps exactly the
    process tree this call created (no other processes are touched).
    """
    environment = connection_environment(root)
    if stats is not None:
        stats["calls"] += 1
    try:
        stdout, stderr, returncode = _run_bounded_json(
            command,
            timeout_seconds=timeout_seconds,
            input_bytes=None,
            cwd=str(connection_cwd(root)),
            env=environment,
        )
    except _ProcessChildTimeout as exc:
        code, cause = condition_cause(
            action, "producer_deadline_exceeded"
        )
        raise FilingFetchError(
            f"company-wiki {action} exceeded its deadline budget",
            code=code,
            upstream_cause=cause,
        ) from exc
    except _ProcessOutputLimitExceeded as exc:
        code, cause = condition_cause(
            action, "producer_output_exceeded"
        )
        raise FilingFetchError(
            f"company-wiki {action} exceeded the output byte cap",
            code=code,
            stage=action,
            attempts=1,
            upstream_cause=cause,
        ) from exc
    except _ProcessChildFailed as exc:
        if source_request is not None and action in {"ensure", "close-gap"} and exc.stdout:
            _raise_operation_business_failure(exc.stdout, action=action,
                returncode=exc.returncode, source_request=source_request)
        # Static child failure: report the exit status and the classified
        # stderr code + safe cause only. The raw stderr body is consumed for
        # classification but never echoed - it routinely carries absolute
        # paths and provider credentials.
        code, cause, receipt, observation = diagnose_stderr_observation(
            action, exc.stderr.decode("utf-8", errors="replace").strip()
        )
        raise FilingFetchError(
            f"company-wiki {action} exited {exc.returncode}",
            code=code,
            stage=action,
            attempts=1,
            upstream_cause=cause,
            acquisition_failure=receipt,
            acquisition_observation=observation,
        ) from exc
    except _ProcessChildStartFailed as exc:
        code, cause = condition_cause(action, "producer_start_failed")
        raise FilingFetchError(
            f"company-wiki {action} failed to start", code=code, upstream_cause=cause,
        ) from exc
    except ff_process_transport.TransportError as exc:
        # Broken pipe / encoding failure during bounded read; message stays
        # free of the command line so no root path leaks.
        code, cause = condition_cause(
            action, "producer_transport_failure"
        )
        raise FilingFetchError(
            f"company-wiki {action} transport failure",
            code=code,
            upstream_cause=cause,
        ) from exc
    except OSError as exc:
        # May be cleanup after target execution. Only typed ChildStartFailed
        # proves no start; preserve legacy fatal retry semantics and unknown usage.
        _, cause = condition_cause(action, "producer_transport_failure")
        cause["retry_scope"] = "none"
        raise FilingFetchError(
            f"company-wiki {action} transport failed", code="fatal", upstream_cause=cause,
        ) from exc
    if returncode != 0:
        if source_request is not None and action in {"ensure", "close-gap"} and stdout:
            _raise_operation_business_failure(stdout, action=action,
                returncode=returncode, source_request=source_request)
        # Static failure: report the exit status and the classified code +
        # safe cause only. The raw stderr body is consumed for classification
        # but never echoed - it routinely carries absolute paths and provider
        # credentials.
        code, cause, receipt, observation = diagnose_stderr_observation(
            action, stderr.decode("utf-8", errors="replace").strip()
        )
        raise FilingFetchError(
            f"company-wiki {action} exited {returncode}",
            code=code,
            stage=action,
            attempts=1,
            upstream_cause=cause,
            acquisition_failure=receipt,
            acquisition_observation=observation,
        )
    try:
        payload = json.loads(stdout.decode("utf-8", errors="strict"))
    except UnicodeError as exc:
        raise FilingFetchError(f"company-wiki {action} stdout is not valid UTF-8", stage=action,
            upstream_cause=source_condition(action, "invalid_producer_schema")) from exc
    except json.JSONDecodeError as exc:
        raise FilingFetchError(f"company-wiki {action} stdout is not JSON", stage=action,
            upstream_cause=source_condition(action, "invalid_producer_schema")) from exc
    if not isinstance(payload, dict):
        raise FilingFetchError(f"company-wiki {action} response must be an object", stage=action,
            upstream_cause=source_condition(action, "invalid_producer_schema"))
    return payload


def _classify_wiki_error(stderr_text: str) -> str:
    """Map a company-wiki structured stderr payload to a filing error code.

    ZR-205: consume the canonical ZR-204 error-taxonomy codes emitted by the
    wiki CLI (``catalog_locked`` / ``catalog_busy`` / ``db_timeout`` /
    ``worker_paused`` / ``fatal``) directly; keep N-1 fallbacks for the
    legacy class-name emission shape (``CatalogOperationLockedError``,
    ``RuntimeError`` + paused text).  Unknown / malformed payloads fail
    closed to ``fatal`` (never retryable).

    R6-FF-CAUSE: the single parse now lives in ff_provider_cause so the
    error code and the optional upstream_cause diagnostic cannot drift apart.
    """
    return classify_stderr(stderr_text)


def run_catalog_request(
    *,
    command: list[str],
    root: WikiEndpoint,
    action: str,
    deadline: float,
    stats: dict[str, int] | None = None,
    source_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a company-wiki CLI call, retrying transient catalog lock
    contention with jittered exponential backoff (5s, 10s, ... capped at
    ``CATALOG_LOCKED_BACKOFF_MAX_SECONDS``) bounded by the overall deadline.

    ZR-205: the retry set is the canonical catalog-contention codes
    (catalog_locked / catalog_busy / db_timeout); ``worker_paused`` and
    ``fatal`` are NOT auto-retried (fail closed).  Jitter is ±20% uniform;
    the wait is clamped to the remaining deadline so a sleep never exceeds
    it.  Every company-wiki subprocess invocation is counted in
    ``stats["calls"]`` for final envelope reconciliation (READ-09).
    """
    attempt = 1
    backoff = CATALOG_LOCKED_BACKOFF_SECONDS
    # R6-FF-CAUSE: the last contention attempt's machine cause survives the
    # deadline exhaustion so the envelope still names what was retried.
    last_cause: dict[str, Any] | None = None
    while True:
        remaining = deadline - _clock.time.monotonic()
        if remaining <= 0:
            raise FilingFetchError(
                f"overall deadline exceeded before {action}",
                code="upstream_error",
                stage=action,
                attempts=attempt - 1,
                upstream_cause=(
                    last_cause
                    if last_cause is not None
                    else condition_cause(
                        action,
                        "producer_deadline_exceeded",
                        provider_started=False,
                        usage_complete=True,
                    )[1]
                ),
            )
        try:
            return _run_company_wiki_json(
                command=command,
                root=root,
                timeout_seconds=remaining,
                action=action,
                stats=stats,
                **({"source_request": source_request} if source_request is not None else {}),
            )
        except FilingFetchError as exc:
            if exc.code not in _CATALOG_RETRY_CODES:
                raise
            last_cause = exc.upstream_cause
            jittered = backoff * (
                1.0 + random.uniform(-CATALOG_LOCKED_BACKOFF_JITTER, CATALOG_LOCKED_BACKOFF_JITTER)
            )
            wait = min(jittered, remaining)
            if wait <= 0:
                raise FilingFetchError(
                    f"overall deadline exceeded retrying {action}: {exc}",
                    code="upstream_error",
                    stage=action,
                    attempts=attempt,
                    upstream_cause=(
                        last_cause
                        if last_cause is not None
                        else condition_cause(
                            action, "producer_deadline_exceeded"
                        )[1]
                    ),
                ) from exc
            print(
                redact_text(
                    f"[filing-fetch] {action} blocked by a running catalog operation "
                    f"(attempt {attempt}); retrying in {wait:.1f}s: {exc}"
                ),
                file=sys.stderr,
            )
            _clock.time.sleep(wait)
            attempt += 1
            backoff = min(
                backoff * CATALOG_LOCKED_BACKOFF_MULTIPLIER,
                CATALOG_LOCKED_BACKOFF_MAX_SECONDS,
            )


def _raise_operation_business_failure(
    stdout: bytes, *, action: str, returncode: int, source_request: dict[str, Any],
) -> None:
    payload = decode_failure(stdout, action=action, returncode=returncode)
    try:
        result = _validated_operation(payload, action)
        if (result.get("status") not in {"blocked", "unavailable", "ambiguous", "not_found"}
                or result["request_id"] != source_request_id(source_request)
                or result.get("source_ref") is not None or result.get("candidate") is not None
                or type(result.get("download_events")) is not int
                or result["download_events"] != 0 or result.get("outcome") is not None):
            raise invalid_result(action, returncode)
        _pathless_operation_handle(result, operation=action, request=source_request,
                                    company_identity={}, stats=None)
    except FilingFetchError as exc:
        exc.producer_exit_code = returncode
        raise
