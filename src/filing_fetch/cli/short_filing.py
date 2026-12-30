"""Public CLI composition for the on-demand filing fetch entry.

Application/composition layer. Parses the published command line, derives
the single download intent, drives the resolve use case, and maps typed
failures onto the frozen v1/v2 response envelopes and exit codes
(0 = capture-ready found/reused, 1 = fatal, 2 = not reusable/config/identity).
"""

from __future__ import annotations

import json
import logging
import math
import sys
from pathlib import Path
from typing import Any

import filing_fetch.transport.ff_short_feedback as ff_short_feedback
from filing_fetch.jobs.ff_direct_run import SHORT
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_request_diagnostic_contract import validated_request_diagnostic
from filing_fetch.transport.ff_request_context import RequestContext
from filing_fetch.transcripts.ff_run_input import read_request_bytes
from filing_fetch.transport.ff_runtime_feedback import (
    OwnerArgumentParser,
    cli_failure,
    observed_cli,
    warn_diagnostic_unavailable,
)
from filing_fetch.transport.ff_runtime_log import redact_text
from filing_fetch.transport.ff_v2_envelope import error_envelope
from filing_fetch.composition import (
    complete_companion_reuse_v2,
    complete_filing_v2,
    resolve_prepared_filing,
)
from filing_fetch.domain.filing_protocol import (
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
)
from filing_fetch.domain.settings import DEFAULT_SETTINGS, FFSettings
from filing_fetch.usecases.resolve import FilingExecution, prepare_filing_execution

_LOGGER = logging.getLogger("filing_fetch.cli.short_filing")


@observed_cli("short-filing", version=SHORT.fingerprint)
def main(argv: list[str] | None = None, *, diagnostics) -> int:
    """CLI entry point for on-demand filing fetch.

    Exit codes: 0 = capture-ready filing found/reused, 1 = fatal error,
    2 = filing not reusable / not found (or config/identity problem).
    """
    parser = OwnerArgumentParser(
        prog="filing-fetch",
        description="Resolve or download a company filing into company-wiki.",
    )
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="allow a market-routed download if the filing is missing (default: read-only reuse)",
    )
    parser.add_argument(
        "--config", type=Path, default=None, help="path to company_wiki.json config"
    )
    parser.add_argument(
        "--request-file",
        type=Path,
        default=None,
        help="read JSON request from file instead of stdin",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=None,
        help=f"overall deadline for the entire request (default: {int(DEFAULT_SETTINGS.filing_timeout_seconds)})",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="include the per-candidate exclusion trace in the error response",
    )
    parser.add_argument(
        "--source-ref-v2",
        action="store_true",
        help="return a pathless source reference for a later company-wiki read",
    )
    parser.add_argument("--jobs-dir", type=Path, help="owner directory for this request and its diagnostics")
    args = parser.parse_args(argv)
    v2_response = False
    request: dict[str, Any] | None = None
    stats: dict[str, int] | None = None
    allow_download: bool | None = None
    execution: FilingExecution | None = None
    resolved_context: dict[str, RequestContext] = {}
    observation: ff_short_feedback.ShortObservation | None = None

    def emit(output: Any, exit_code: int, error: BaseException | None = None) -> int:
        if observation is not None:
            observation.finished(output=output, error=error, stats=stats, request=request,
                                 allow_download=allow_download, exit_code=exit_code)
        json.dump(output, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return exit_code

    try:
        settings = FFSettings.from_env(include_paths=False)
    except ValueError as exc:
        cli_failure("short-filing", "invalid_timeout", exc, jobs_dir=args.jobs_dir, no_dispatch=True, diagnostics=diagnostics)
        print(f"error: {redact_text(str(exc))}", file=sys.stderr)
        return 2
    timeout_seconds = (
        settings.filing_timeout_seconds if args.timeout_seconds is None else args.timeout_seconds
    )
    if timeout_seconds <= 0 or not math.isfinite(timeout_seconds):
        cli_failure("short-filing", "invalid_timeout", jobs_dir=args.jobs_dir, no_dispatch=True, diagnostics=diagnostics)
        print("error: timeout-seconds must be positive and finite", file=sys.stderr)
        return 2

    try:
        if hasattr(sys.stdin, "reconfigure"):
            # Phase 16.4: Windows pipes decode stdin with the locale codepage
            # (GBK), corrupting UTF-8 Chinese queries. Force UTF-8 so piped
            # requests behave like --request-file.
            sys.stdin.reconfigure(encoding="utf-8", errors="strict")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="strict")
        # The optional sidecar starts at the business-request boundary. It
        # reads the inherited run context and clears it before any producer is
        # launched, so one file keeps exactly one writer. A diagnostic failure
        # here must never change the business path.
        try:
            observation = ff_short_feedback.begin_observation(jobs_dir=args.jobs_dir, diagnostics=diagnostics)
        except Exception as exc:  # noqa: BLE001 - the sidecar is never business-critical
            warn_diagnostic_unavailable("short observation", exc, diagnostics=diagnostics)
            observation = None
        parsed: Any = None
        try:
            raw = read_request_bytes(args.request_file)
            try:
                parsed = json.loads(raw.decode("utf-8-sig"))
            finally:
                if observation is not None:
                    observation.request_read(raw, parsed, args.request_file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise FilingFetchError(f"invalid request: {exc}", code="request_error") from exc
        if not isinstance(parsed, dict):
            raise FilingFetchError("request must be a JSON object", code="request_error")
        request = parsed
        v2_response = request.get("schema_version") == FILING_V2_REQUEST_SCHEMA_VERSION
        if not v2_response:
            stats = {"calls": 0, "downloads": 0}
        execution = prepare_filing_execution(
            request,
            allow_download=None if v2_response else args.allow_download,
            timeout_seconds=timeout_seconds,
            source_ref_v2=args.source_ref_v2 or v2_response,
            settings=settings,
        )
        allow_download = execution.allow_download
        if stats is None:
            stats = {"calls": 0, "downloads": 0}
        if observation is not None:
            observation.dispatching()
        handle = resolve_prepared_filing(
            request=request,
            execution=execution,
            config_path=args.config,
            context_out=resolved_context,
            stats=stats,
        )
        if v2_response:
            output = complete_filing_v2(
                request=request, handle=handle, config_path=args.config, deadline=execution.deadline,
                stats=stats, request_context=resolved_context.get("context"), settings=settings,
            )
        elif isinstance(handle, dict) and handle.get("status") == "gap":
            # FC-802: a structured gap passes through unwrapped — it is NOT
            # a capture-ready handle and must never be wrapped as one.
            output = handle
        else:
            output = {
                "schema_version": FILING_RESPONSE_SCHEMA_VERSION,
                "status": "capture_ready",
                "handle": handle,
                # ZR-205: preserve the call/download counts in the final
                # success envelope for reconciliation (READ-09/READ-10).
                "calls": stats["calls"],
                "downloads": stats["downloads"],
            }
        return emit(output, 0)
    except FilingFetchError as exc:
        if v2_response:
            companion_result: dict[str, Any] | None = None
            if (
                exc.code in {"not_found", "ambiguous"}
                and request is not None
                and execution is not None
                and isinstance(request.get("companion_transcript"), dict)
                and request["companion_transcript"].get("intent") == "reuse_only"
                and isinstance(exc.company_identity, dict)
                and exc.company_identity.get("verified") is True
                and exc.company_identity.get("active") is True
            ):
                if stats is None:
                    stats = {"calls": 0, "downloads": 0}
                companion_result = complete_companion_reuse_v2(
                    request=request,
                    company_identity=exc.company_identity,
                    config_path=args.config,
                    deadline=execution.deadline,
                    stats=stats,
                    request_context=resolved_context.get("context"),
                    settings=settings,
                )
            output = error_envelope(
                exc.code,
                redact_text(str(exc)),
                retryable=exc.retryable,
                stats=stats,
                request=request,
                upstream_cause=exc.upstream_cause,
                acquisition_failure=exc.acquisition_failure,
                stage=exc.stage,
                attempts=exc.attempts,
                acquisition_observation=exc.acquisition_observation,
                request_diagnostic=exc.request_diagnostic,
                producer_exit_code=exc.producer_exit_code,
                local_preparation_observation=exc.local_preparation_observation,
                candidates=exc.candidates,
                transcript=companion_result,
            )
            return emit(output, 2, exc)
        error_response: dict[str, Any] = {
            "schema_version": FILING_RESPONSE_SCHEMA_VERSION,
            "status": exc.code,
            "error": redact_text(str(exc)),
            "error_code": exc.code,
            "retryable": exc.retryable,
        }
        if exc.candidates:
            error_response["candidates"] = exc.candidates
            error_response["hint"] = (
                "identity is ambiguous; disambiguate by adding market/exchange "
                "or by using a specific ticker in company_query"
            )
        if args.debug and exc.debug_trace:
            error_response["debug_trace"] = exc.debug_trace
        # ZR-205 stage-error transparency: the failing stage and attempt
        # count ride on the error envelope when known (READ-09), and the
        # call/download counts stay visible on failure too (READ-10).
        if exc.stage is not None:
            error_response["stage"] = exc.stage
        if exc.attempts is not None:
            error_response["attempts"] = exc.attempts
        # ZR-307: the upstream resolution trace survives downstream
        # handle/validation failures — the error envelope never swallows
        # the exact-reuse / download=0 evidence.
        if exc.resolution_trace is not None:
            error_response["resolution_trace"] = exc.resolution_trace
        # R6-FF-CAUSE: the optional safe machine diagnostic for the failed
        # producer call (v1 keeps it top-level; absent when no operation ran).
        if exc.upstream_cause is not None:
            error_response["upstream_cause"] = exc.upstream_cause
        if exc.acquisition_failure is not None:
            error_response["acquisition_failure"] = exc.acquisition_failure
        diagnostic = validated_request_diagnostic(exc.request_diagnostic)
        if diagnostic is not None:
            error_response["request_diagnostic"] = diagnostic
        if stats is not None:
            error_response["calls"] = stats["calls"]
            error_response["downloads"] = stats["downloads"]
        return emit(error_response, 2, exc)
    except Exception as exc:
        _LOGGER.debug("short-filing fatal error: %s", type(exc).__name__, exc_info=True)
        if observation is None:
            cli_failure("short-filing", "fatal", exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
        if v2_response:
            output = error_envelope(
                "fatal",
                redact_text(str(exc)),
                retryable=False,
                stats=stats,
                request=request,
            )
            return emit(output, 1, exc)
        output = {
            "schema_version": FILING_RESPONSE_SCHEMA_VERSION,
            "status": "fatal",
            "error": redact_text(str(exc)),
            "error_code": "fatal",
            "retryable": False,
        }
        return emit(output, 1, exc)
