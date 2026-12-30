#!/usr/bin/env python
"""Fetch historical financial statements (income/balance/cash flow).

Thin filing-fetch CLI over the company-wiki financial statements service:
the request travels on stdin (or --request-file) and one validated
``financial-statements-response/1`` JSON is written to stdout. Business
statuses (complete/partial/not_found/unavailable) exit 0; request/config
errors exit 2 with an error envelope; unexpected failures exit 1.

Markets: ``CN`` (Sina public provider), ``US`` (SEC EDGAR XBRL companyfacts)
and ``HK`` (East Money HK F10, SEHK-listed issuers, zero cost) — see SKILL.md
for the per-market read face.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path

from filing_fetch.statements.ff_financial_statements import fetch_statements
from filing_fetch.transport.ff_owner_paths import DEFAULT_JOBS_DIR
from filing_fetch.transcripts.ff_run_input import read_request_bytes, replay_input
from filing_fetch.transport.ff_runtime_feedback import OwnerArgumentParser, cli_exit, observed_cli
from filing_fetch.transport.ff_runtime_log import redact_text
from filing_fetch.statements.ff_statement_feedback import begin_statement_run, publish_statement_response
from filing_fetch.transport.ff_errors import FilingFetchError

from filing_fetch.statements.ff_statement_usecase import STATEMENTS_RESPONSE_SCHEMA_VERSION
from filing_fetch.domain.settings import DEFAULT_SETTINGS, FFSettings


@observed_cli("fetch-statements")
def main(argv: list[str] | None = None, *, diagnostics) -> int:
    parser = OwnerArgumentParser(
        prog="fetch-statements",
        description=(
            "Fetch or reuse historical financial statements through "
            "company-wiki (CN: Sina public provider; US: SEC EDGAR XBRL "
            "companyfacts; HK: East Money HK F10; zero cost)."
        ),
    )
    parser.add_argument(
        "--config", type=Path, default=None,
        help="path to company_wiki.json config (default: config/company_wiki.json)",
    )
    parser.add_argument(
        "--request-file", type=Path, default=None,
        help="read JSON request from file instead of stdin",
    )
    parser.add_argument(
        "--timeout-seconds", type=float, default=None,
        help=f"overall deadline for the entire request (default: {int(DEFAULT_SETTINGS.statements_timeout_seconds)})",
    )
    parser.add_argument("--pretty", action="store_true", help="indent the output")
    parser.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS_DIR,
                        help="owner directory for this request and retained receipts")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code:
            diagnostics.note(exc)
            # SystemExit.code is int | str | None; a non-int status is reported
            # by the interpreter as exit 1, so that is the status to record.
            status = exc.code if isinstance(exc.code, int) else 1
            publish_statement_response(
                begin_statement_run(diagnostics=diagnostics), "argument_error", status, error=exc,
            )
        raise

    run = begin_statement_run(jobs_dir=args.jobs_dir, diagnostics=diagnostics)
    try:
        settings = FFSettings.from_env(include_paths=False)
    except ValueError as exc:
        publish_statement_response(run, "invalid_timeout", 2, error=exc)
        print(f"error: {redact_text(str(exc))}", file=sys.stderr)
        return 2
    timeout_seconds = (
        settings.statements_timeout_seconds
        if args.timeout_seconds is None
        else args.timeout_seconds
    )
    if timeout_seconds <= 0 or not math.isfinite(timeout_seconds):
        publish_statement_response(run, "invalid_timeout", 2)
        print("error: timeout-seconds must be positive and finite", file=sys.stderr)
        return 2
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="strict")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="strict")
        raw = read_request_bytes(args.request_file)
        request_sha256 = hashlib.sha256(raw).hexdigest()
        try:
            request = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeError, json.JSONDecodeError):
            run.mark("request_read", request_sha256=request_sha256)
            raise
        run.mark("request_read", request_sha256=request_sha256,
                 input=replay_input(request, request_file=args.request_file))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        publish_statement_response(run, "request_error", 2, error=exc)
        json.dump(
            {
                "schema_version": STATEMENTS_RESPONSE_SCHEMA_VERSION,
                "status": "request_error",
                "error": redact_text(f"invalid request: {exc}"),
            },
            sys.stdout,
            ensure_ascii=False,
            indent=2 if args.pretty else None,
        )
        sys.stdout.write("\n")
        return 2
    try:
        envelope = fetch_statements(
            config_path=args.config,
            request=request,
            timeout_seconds=timeout_seconds,
            before_dispatch=lambda: run.mark("dispatching", external_effect="possible", cost_state="unknown"),
            on_child_exit=run.child_exited,
            settings=settings,
        )
    except FilingFetchError as exc:
        exit_code = 2 if exc.code != "fatal" else 1
        publish_statement_response(run, exc.code, exit_code, error=exc)
        error_envelope = {
            "schema_version": STATEMENTS_RESPONSE_SCHEMA_VERSION,
            "status": exc.code,
            "error": redact_text(str(exc)),
            "retryable": exc.retryable,
        }
        if exc.producer_exit_code is not None:
            error_envelope["producer_exit_code"] = exc.producer_exit_code
        json.dump(
            error_envelope,
            sys.stdout,
            ensure_ascii=False,
            indent=2 if args.pretty else None,
        )
        sys.stdout.write("\n")
        return exit_code
    except Exception as exc:  # noqa: BLE001 - surfaced as an honest envelope
        publish_statement_response(run, "fatal", 1, error=exc)
        json.dump(
            {
                "schema_version": STATEMENTS_RESPONSE_SCHEMA_VERSION,
                "status": "fatal",
                "error": redact_text(f"{type(exc).__name__}: {exc}"),
                "retryable": False,
            },
            sys.stdout,
            ensure_ascii=False,
            indent=2 if args.pretty else None,
        )
        sys.stdout.write("\n")
        return 1
    # W19-R3: a structured CWP error status maps to its own exit code.
    status = envelope["status"]
    exit_code = 2 if status in ("request_error", "config_error") else 1 if status == "fatal" else 0
    publish_statement_response(run, status, exit_code, envelope=envelope)
    json.dump(envelope, sys.stdout, ensure_ascii=False, indent=2 if args.pretty else None)
    sys.stdout.write("\n")
    return exit_code


def console_main() -> int:
    return cli_exit(main)


if __name__ == "__main__":
    raise SystemExit(console_main())
