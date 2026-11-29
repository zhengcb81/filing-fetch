"""Public CLI composition for the on-demand filing fetch entry.

Application/composition layer. Parses the published command line, derives
the single download intent, drives the resolve use case, and maps typed
failures onto the frozen v1/v2 response envelopes and exit codes
(0 = capture-ready found/reused, 1 = fatal, 2 = not reusable/config/identity).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any

from ff_direct_run import SHORT
from ff_owner_paths import require_jobs_for_dispatch
from ff_errors import FilingFetchError
from ff_provider_cause import validated_request_diagnostic
from ff_request_context import RequestContext
from ff_runtime_feedback import OwnerArgumentParser, cli_failure, observed_cli
from ff_run_input import read_request_bytes
from ff_runtime_log import redact_text
import ff_short_feedback
from filing_contracts import (
    FILING_RESPONSE_SCHEMA_VERSION,
    FILING_V2_REQUEST_SCHEMA_VERSION,
    validate_request,
)
from filing_fetch import _clock
from filing_fetch.domain.deadlines import filing_operation_deadline
from filing_fetch.domain.requests import _download_intent
from filing_fetch.usecases.complete import complete_filing_v2
from filing_fetch.composition import resolve_filing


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
        default=900.0,
        help="overall deadline for the entire request (default: 900)",
    )
    parser.add_argument(
        "--no-pause-worker",
        action="store_true",
        help=(
            "accepted for compatibility; inert since the company-wiki worker "
            "pause-around was retired upstream (no worker-status probe, no "
            "pause files, no resume)"
        ),
    )
    parser.add_argument(
        "--worker-graceful-timeout-seconds",
        type=float,
        default=5.0,
        help="accepted for compatibility; inert (see --no-pause-worker)",
    )
    parser.add_argument(
        "--worker-resume-wait-seconds",
        type=float,
        default=5.0,
        help="accepted for compatibility; inert (see --no-pause-worker)",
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
    observation: ff_short_feedback.ShortObservation | None = None

    def emit(output: Any, exit_code: int, error: BaseException | None = None) -> int:
        if observation is not None:
            observation.finished(output=output, error=error, stats=stats, request=request,
                                 allow_download=allow_download, exit_code=exit_code)
        json.dump(output, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return exit_code

    if args.timeout_seconds <= 0 or not math.isfinite(args.timeout_seconds):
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
        except Exception:  # noqa: BLE001 - the sidecar is never business-critical
            observation = None
        parsed: Any = None
        try:
            raw = read_request_bytes(args.request_file)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            finally:
                if observation is not None:
                    observation.request_read(raw, parsed, args.request_file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise FilingFetchError(f"invalid request: {exc}", code="request_error") from exc
        if not isinstance(parsed, dict):
            raise FilingFetchError("request must be a JSON object", code="request_error")
        request = parsed
        v2_response = request.get("schema_version") == FILING_V2_REQUEST_SCHEMA_VERSION
        if v2_response:
            validate_request(request)
        stats = {"calls": 0, "downloads": 0}
        deadline = (filing_operation_deadline(request, timeout_seconds=args.timeout_seconds)
                    if v2_response else _clock.time.monotonic() + args.timeout_seconds)
        # One derivation point: v2 declares the intent in the request itself
        # (the --allow-download flag only ever applies to v1 requests).
        allow_download = _download_intent(request, None if v2_response else args.allow_download)
        if allow_download:
            require_jobs_for_dispatch(args.jobs_dir)
        resolved_context: dict[str, RequestContext] = {}
        if observation is not None:
            observation.dispatching()
        handle = resolve_filing(
            request=request,
            config_path=args.config,
            context_out=resolved_context,
            allow_download=allow_download,
            timeout_seconds=args.timeout_seconds,
            pause_worker=not args.no_pause_worker,
            worker_graceful_timeout_seconds=args.worker_graceful_timeout_seconds,
            worker_resume_wait_seconds=args.worker_resume_wait_seconds,
            stats=stats,
            source_ref_v2=(args.source_ref_v2 or v2_response),
            deadline=deadline,
        )
        if v2_response:
            output = complete_filing_v2(
                request=request, handle=handle, config_path=args.config, deadline=deadline,
                stats=stats, request_context=resolved_context.get("context"),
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
            from ff_v2_envelope import error_envelope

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
        if v2_response:
            from ff_v2_envelope import error_envelope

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
