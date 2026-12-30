"""Standalone CLI for exact-period company earnings-call transcript reuse/fetch.

Completely decoupled from any filing fetch: accepts a lightweight transcript
request on stdin, via ``--request-file``, or via direct CLI flags, checks the
local company-wiki catalog first ($0), and returns one pathless
``ff-transcript-response/1`` JSON envelope on stdout.

Exit codes:
- 0: business outcome (reused, downloaded, not_found, unknown_publication,
     provider_unavailable, provider_timeout, ambiguous, contract_pending,
     selection_unresolved, provider_outcome_unknown)
- 2: request_error / config_error / identity_error / upstream_error
- 1: unexpected fatal error
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

from filing_fetch.domain.settings import DEFAULT_SETTINGS, FFSettings
from filing_fetch.jobs.ff_source_candidate import ERROR_CANDIDATE_CODES, projected_error_candidates
from filing_fetch.transcripts.ff_run_input import read_request_bytes
from filing_fetch.transcripts.ff_transcript_entrypoint import (
    TRANSCRIPT_RESPONSE_SCHEMA_VERSION,
    fetch_company_transcript,
    fetch_standalone_transcript,
)
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_runtime_feedback import OwnerArgumentParser, cli_exit
from filing_fetch.transport.ff_runtime_log import redact_text

_BUSINESS_STATUSES = frozenset({
    "reused",
    "downloaded",
    "unknown_publication",
    "not_found",
    "provider_unavailable",
    "provider_timeout",
    "ambiguous",
    "contract_pending",
    "selection_unresolved",
    "provider_outcome_unknown",
})

_DISAMBIGUATION_HINTS = {
    "identity_error": (
        "identity is ambiguous; disambiguate by adding market/exchange "
        "or by using a specific ticker in company_query"
    ),
    "ambiguous": "select one candidate from candidates and resubmit with disambiguation fields",
}


def _build_parser() -> OwnerArgumentParser:
    parser = OwnerArgumentParser(
        prog="fetch-transcript",
        description=(
            "Query or reuse a company earnings-call transcript from local "
            "company-wiki first ($0), decoupled from any filing fetch."
        ),
    )
    parser.add_argument(
        "--config", type=Path, default=None,
        help="path to company_wiki.json config (default: config/company_wiki.json)",
    )
    parser.add_argument(
        "--request-file", type=Path, default=None,
        help="read JSON transcript request from file instead of stdin",
    )
    parser.add_argument(
        "--timeout-seconds", type=float, default=None,
        help=(
            "overall deadline for the entire request "
            f"(default: {int(DEFAULT_SETTINGS.filing_timeout_seconds)})"
        ),
    )
    parser.add_argument("--company-query", default=None, help="company ticker, name or query")
    parser.add_argument("--market", default=None, help="ISO 3166-1 alpha-2 market code (e.g. US, CN, HK)")
    parser.add_argument("--exchange", default=None, help="optional listing exchange hint")
    parser.add_argument("--fiscal-year", type=int, default=None, help="exact fiscal year (e.g. 2026)")
    parser.add_argument("--fiscal-quarter", type=int, default=None, help="exact fiscal quarter (1-4)")
    parser.add_argument("--as-of-date", default=None, help="information cutoff date (YYYY-MM-DD)")
    parser.add_argument(
        "--intent",
        choices=("reuse_only", "fetch_if_missing"),
        default=None,
        help="transcript intent (default: reuse_only)",
    )
    parser.add_argument("--provider", default=None, help="optional transcript provider filter (e.g. fmp)")
    parser.add_argument(
        "--max-bytes", type=int, default=None,
        help="acquisition_limits.max_bytes (required only when --intent fetch_if_missing)",
    )
    parser.add_argument(
        "--acquisition-timeout-seconds", type=float, default=None,
        help="acquisition_limits.timeout_seconds (required only when --intent fetch_if_missing)",
    )
    parser.add_argument(
        "--max-cost-usd", default=None,
        help="acquisition_limits.max_cost_usd decimal string (required only when --intent fetch_if_missing)",
    )
    parser.add_argument("--pretty", action="store_true", help="indent the JSON output (default: indented)")
    return parser


def _request_from_cli_flags(args: Any) -> dict[str, Any]:
    request: dict[str, Any] = {
        "company_query": args.company_query,
        "fiscal_year": args.fiscal_year,
        "fiscal_quarter": args.fiscal_quarter,
        "as_of_date": args.as_of_date,
        "intent": args.intent or "reuse_only",
    }
    if args.market is not None:
        request["market"] = args.market
    if args.exchange is not None:
        request["exchange"] = args.exchange
    if args.provider is not None:
        request["provider"] = args.provider
    if any(
        value is not None
        for value in (args.max_bytes, args.acquisition_timeout_seconds, args.max_cost_usd)
    ):
        limits: dict[str, Any] = {}
        if args.max_bytes is not None:
            limits["max_bytes"] = args.max_bytes
        if args.acquisition_timeout_seconds is not None:
            limits["timeout_seconds"] = args.acquisition_timeout_seconds
        if args.max_cost_usd is not None:
            limits["max_cost_usd"] = args.max_cost_usd
        request["acquisition_limits"] = limits
    return request


def _has_flag_request(args: Any) -> bool:
    return any(
        value is not None
        for value in (
            args.company_query,
            args.market,
            args.exchange,
            args.fiscal_year,
            args.fiscal_quarter,
            args.as_of_date,
            args.intent,
            args.provider,
            args.max_bytes,
            args.acquisition_timeout_seconds,
            args.max_cost_usd,
        )
    )


def _wrap_standalone_result(
    request: dict[str, Any], result: dict[str, Any], stats: dict[str, int],
) -> dict[str, Any]:
    raw_identity = request.get("identity")
    identity: dict[str, Any] = raw_identity if isinstance(raw_identity, dict) else {}
    envelope: dict[str, Any] = {
        "schema_version": TRANSCRIPT_RESPONSE_SCHEMA_VERSION,
        "status": result["status"],
        "company_identity": {
            key: identity[key]
            for key in ("ticker", "market", "exchange", "entity_id", "listing_id")
            if key in identity and identity[key] is not None
        },
        "request_period": {
            "fiscal_year": request.get("fiscal_year"),
            "fiscal_quarter": request.get("fiscal_quarter"),
            "as_of_date": request.get("as_of_date"),
        },
        "intent": request.get("intent", "reuse_only"),
        "transcript": result,
        "calls": stats["calls"],
        "downloads": stats["downloads"],
    }
    if "reason" in result:
        envelope["reason"] = result["reason"]
    if "hint" in result:
        envelope["hint"] = result["hint"]
    if "source_ref" in result:
        envelope["source_ref"] = result["source_ref"]
    return envelope


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    stats: dict[str, int] = {"calls": 0, "downloads": 0}

    def emit(payload: dict[str, Any], exit_code: int) -> int:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return exit_code

    try:
        settings = FFSettings.from_env(include_paths=False)
    except ValueError as exc:
        print(f"error: {redact_text(str(exc))}", file=sys.stderr)
        return 2
    timeout_seconds = (
        settings.filing_timeout_seconds
        if args.timeout_seconds is None
        else args.timeout_seconds
    )
    if timeout_seconds <= 0 or not math.isfinite(timeout_seconds):
        print("error: timeout-seconds must be positive and finite", file=sys.stderr)
        return 2

    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="strict")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="strict")

        flag_mode = _has_flag_request(args)
        if args.request_file is not None and flag_mode:
            raise FilingFetchError(
                "cannot combine --request-file with direct transcript request flags",
                code="request_error",
            )
        if flag_mode:
            request = _request_from_cli_flags(args)
        else:
            try:
                raw = read_request_bytes(args.request_file)
                parsed = json.loads(raw.decode("utf-8-sig"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise FilingFetchError(f"invalid request: {exc}", code="request_error") from exc
            if not isinstance(parsed, dict):
                raise FilingFetchError("request must be a JSON object", code="request_error")
            request = parsed

        if (
            request.get("schema_version") == "ff-transcript-request/1"
            and "identity" in request
            and "company_query" not in request
        ):
            raw_result = fetch_standalone_transcript(
                request,
                config_path=args.config,
                timeout_seconds=timeout_seconds,
                stats=stats,
            )
            envelope = _wrap_standalone_result(request, raw_result, stats)
        else:
            envelope = fetch_company_transcript(
                request,
                config_path=args.config,
                timeout_seconds=timeout_seconds,
                stats=stats,
                settings=settings,
            )
        status = envelope.get("status")
        exit_code = 0 if status in _BUSINESS_STATUSES else (1 if status == "fatal" else 2)
        return emit(envelope, exit_code)
    except FilingFetchError as exc:
        error_payload: dict[str, Any] = {
            "schema_version": TRANSCRIPT_RESPONSE_SCHEMA_VERSION,
            "status": exc.code,
            "error": redact_text(str(exc)),
            "error_code": exc.code,
            "retryable": exc.retryable,
            "calls": stats["calls"],
            "downloads": stats["downloads"],
        }
        safe_candidates = projected_error_candidates(exc.candidates)
        if safe_candidates is not None and exc.code in ERROR_CANDIDATE_CODES:
            error_payload["candidates"] = safe_candidates
            hint = _DISAMBIGUATION_HINTS.get(exc.code)
            if hint is not None:
                error_payload["hint"] = hint
        return emit(error_payload, 1 if exc.code == "fatal" else 2)
    except Exception as exc:  # noqa: BLE001 - surface honest redacted envelope
        return emit(
            {
                "schema_version": TRANSCRIPT_RESPONSE_SCHEMA_VERSION,
                "status": "fatal",
                "error": redact_text(f"{type(exc).__name__}: {exc}"),
                "error_code": "fatal",
                "retryable": False,
                "calls": stats["calls"],
                "downloads": stats["downloads"],
            },
            1,
        )


def console_main() -> int:
    return cli_exit(main)


if __name__ == "__main__":
    raise SystemExit(console_main())
