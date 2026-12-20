"""Public control surface and bounded tick for scheduled company documents."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.refresh.ff_refresh_feedback import NativeRefreshFeedback, redeliver_refresh
from filing_fetch.transport.ff_owner_paths import DEFAULT_CONFIG, configured_wiki_path, require_owner_path
from filing_fetch.transport.ff_persistence import LockBusy
from filing_fetch.refresh.ff_refresh_deployment import load_deployment
from filing_fetch.refresh.ff_refresh_owners import OwnerPorts
from filing_fetch.refresh.ff_refresh_policy import (
    RUNS_SCHEMA,
    STATUS_SCHEMA,
    due_slot,
    parse_config_request,
    slot_consumed,
    utc_text,
)
from filing_fetch.refresh.ff_refresh_store import ConfigConflict, RefreshStateError, RefreshStore, summarize_run
from filing_fetch.transport.ff_runtime_feedback import (
    DEFAULT_JOBS_DIR,
    OwnerArgumentParser,
    cli_exit,
    cli_failure,
    observed_cli,
)

from filing_fetch.usecases.scheduled_refresh import run_tick


def _status(store: RefreshStore, deployment_path: Path | None, now: datetime) -> dict:
    state = store.load()
    settings = state["settings"]
    configured = deployment_path is not None and deployment_path.is_file()
    enabled = settings["enabled"]
    host_state = "disabled" if not enabled else "not_configured"
    reasons = []
    limits = None
    next_due = None
    host = store.host_receipt() or {}
    registered = host.get("registered") is True
    task_name = host.get("task_name")
    next_check = None
    if registered and isinstance(task_name, str) and os.name == "nt":
        from filing_fetch.refresh.ff_scheduled_windows import query_next_check_at

        next_check = query_next_check_at(task_name)
    if enabled:
        slot = due_slot(settings["cadence"], now)
        last = state["last_slot"]
        next_due = utc_text(slot.next_at if slot_consumed(last, slot, settings) else slot.due_at)
        if not configured:
            reasons.append("schedule_deployment_missing")
    if configured and deployment_path is not None:
        try:
            limits = load_deployment(deployment_path).status_limits()
            host_state = ("registered" if registered else "manual") if enabled else "disabled"
            if enabled and not registered:
                reasons.append("scheduler_installation_not_observed")
        except ValueError:
            reasons.append("schedule_deployment_invalid")
    return {
        "schema_version": STATUS_SCHEMA, "settings": settings, "revision": state["revision"],
        "scheduler": {"state": host_state, "registered": registered,
                      "task_name": task_name, "next_check_at": next_check}, "next_due_at": next_due,
        "current_run": summarize_run(state["current"]) if state["current"] is not None else None,
        "last_run": state["last_run"], "effective_limits": limits, "reason_codes": reasons,
    }


def _parser() -> argparse.ArgumentParser:
    parser = OwnerArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--refresh-config", type=Path, help="default: scheduled_refresh.json next to --config")
    parser.add_argument("--jobs-dir", type=Path, default=DEFAULT_JOBS_DIR)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    configure = sub.add_parser("configure")
    configure.add_argument("--request-stdin", action="store_true", required=True)
    runs = sub.add_parser("runs")
    runs.add_argument("--cursor")
    runs.add_argument("--limit", type=int, default=50)
    sub.add_parser("tick")
    return parser


def run_command(args: argparse.Namespace, *, diagnostics=None) -> dict:
    store = RefreshStore(args.jobs_dir.resolve())
    config_path = args.config.resolve() if args.config is not None else None
    deployment = args.refresh_config
    if deployment is None and config_path is not None:
        deployment = config_path.with_name("scheduled_refresh.json")
    if deployment is not None:
        deployment = deployment.resolve()
    if args.command == "runs":
        if args.limit < 1:
            raise ValueError("limit must be positive")
        rows, cursor = store.history(args.cursor, args.limit)
        return {"schema_version": RUNS_SCHEMA, "items": rows, "next_cursor": cursor}
    if args.command == "configure":
        settings, revision = parse_config_request(json.load(sys.stdin))
        store.configure(settings, revision)
    if args.command == "tick":
        redeliver_refresh(store)
    if (args.command == "tick" and store.load()["settings"]["enabled"]
            and deployment is not None and deployment.is_file()):
        config_path = configured_wiki_path(config_path)
        options = load_deployment(deployment)
        try:
            owners = OwnerPorts(config_path, args.jobs_dir.resolve(), options)
            run_tick(
                store, owners, options, now=datetime.now(timezone.utc),
                feedback=NativeRefreshFeedback(store), resume_read=owners.resume_read,
            )
        except LockBusy:
            return {
                **_status(store, deployment, datetime.now(timezone.utc)),
                "tick_result": "already_running",
            }
    result = _status(store, deployment, datetime.now(timezone.utc))
    if args.command == "tick" and "schedule_deployment_missing" in result.get("reason_codes", ()):
        cli_failure("refresh-tick", "schedule_deployment_missing", jobs_dir=args.jobs_dir, no_dispatch=True,
                    diagnostics=diagnostics)
    return result


@observed_cli("scheduled-refresh")
def main(argv: list[str] | None = None, *, diagnostics) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    args.jobs_dir = require_owner_path(parser, args.jobs_dir, "--jobs-dir")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    code = 0
    try:
        result = run_command(args, diagnostics=diagnostics)
    except (FilingFetchError, ValueError, LockBusy, RefreshStateError, OSError) as exc:
        if isinstance(exc, FilingFetchError):
            reason = exc.code
        elif isinstance(exc, ConfigConflict):
            reason = "config_conflict"
        elif isinstance(exc, LockBusy):
            reason = "schedule_state_busy"
        elif isinstance(exc, (RefreshStateError, OSError)):
            reason = "schedule_state_unavailable"
        else:
            reason = "request_error"
        cli_failure("refresh-" + args.command, reason, exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
        result = {"schema_version": STATUS_SCHEMA, "error": {"code": reason, "owner": "filing-fetch"}}
        code = 2
    except Exception as exc:
        cli_failure("refresh-" + args.command, "fatal", exc, jobs_dir=args.jobs_dir, diagnostics=diagnostics)
        raise
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return code


def console_main() -> int:
    return cli_exit(main)


if __name__ == "__main__":
    raise SystemExit(console_main())
