"""ff-job/1 contracts: the durable job façade over the existing short-request engine.

This module owns the request/response vocabulary of the public job layer
(OWNERPKG-FILING-FETCH-01, G-m8-FF-01..04 + G-m8-COMMON-01/02/03). It is purely
additive: the engine requests carried inside ``ff-job/1`` submissions are
validated by the *existing* request validators (``filing_contracts.validate_request``
for v2 filing requests, ``ff_statement_usecase.validate_request`` for
financial-statements requests), so job submissions can never drift from the
semantics Dashboard already depends on.

Owner-native declarations (honest vocabulary, not aspirational):

- Execution is a two-step model: ``submit`` persists a queued job and never
  runs the engine; ``run --owner-job-id`` executes one queued job with the
  bounded engine under the caller's config/deployment knobs.
- Supported actions are exactly ``cancel`` / ``retry`` / ``reconcile``.
  ``cancel`` is offered only while a job is queued: the engine is a single
  bounded subprocess call with no interruption point, so a running job cannot
  be cancelled mid-flight and honestly advertises no actions at all.
  ``resume`` is NOT offered for the same reason.
- ``recovery_capability`` is ``durable_owner_job`` for both acquire kinds,
  backed by the durable store, the retry guard, and reconcile's read-only
  owner queries against the CWP durable catalog. The legacy single-shot CLIs
  (``fetch_filing.py`` / ``fetch_statements.py``) remain ``short_request_only``
  and are untouched by this layer.
- A job whose status is ``unknown`` (owning run process died or stalled past
  its declared deadline) allows exactly one action: ``reconcile``. Reconcile
  re-checks the owner's actual state through read-only queries; it never
  re-sends a download.

No request field may carry a filesystem path, command string, or credential
(COMMON-01). Engine configuration arrives only through the operator's CLI
deployment knobs (``--config``, ``--jobs-dir``), which Dashboard registers as
ff_config/ff_root — never through job payloads.
"""

from __future__ import annotations

from decimal import Decimal
import re
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.job_spend import (
    build_cost_view,
    cost_for_pending,
)
from filing_fetch.domain.filing_protocol import FILING_V2_REQUEST_SCHEMA_VERSION
from filing_fetch.domain.filing_request import validate_request
from filing_fetch.jobs.ff_job_errors import FFJobError as FFJobError
from filing_fetch.jobs.ff_job_spend_contract import (
    COST_STATES as COST_STATES,
    FILING_SPEND_CONTRACT as FILING_SPEND_CONTRACT,
    allowed_actions_for as allowed_actions_for,
    companion_may_acquire as companion_may_acquire,
    declared_free_source as declared_free_source,
    filing_may_contact_provider as filing_may_contact_provider,
    job_intent as job_intent,
    job_spend_intent as job_spend_intent,
    project_job_cost as project_job_cost,
    retry_eligible as retry_eligible,
)
from filing_fetch.statements.ff_statement_usecase import (
    DEFAULT_INTENT as DEFAULT_STATEMENTS_INTENT,
    validate_request as validate_statements_request,
)
from filing_fetch.transcripts.transcript_companion import validate_standalone_transcript_request
from filing_fetch.transport.ff_pathless_payload import contains_physical_field as _contains_physical_field
from filing_fetch.jobs.ff_source_candidate import (
    ERROR_CANDIDATE_CODES,
    projected_error_candidates as _projected_error_candidates,
)

FF_JOB_SCHEMA_VERSION = "ff-job/1"
JOB_OWNER_NAME = "filing-fetch"

JOB_KINDS = ("filing.acquire", "statements.acquire", "transcript.acquire")
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled", "unknown")
JOB_ACTIONS = ("cancel", "retry", "reconcile")
# resume is deliberately absent; see module docstring.
RECOVERY_CAPABILITY = "durable_owner_job"

# A run that has gone silent past its own declared deadline plus this grace
# is reported as unknown by the store's lazily-evaluated liveness check.
RUN_STALENESS_GRACE_SECONDS = 120.0

_MAX_TEXT = 256
_IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._:~/-]{1,256}")
_OWNER_JOB_ID_RE = re.compile(r"ffjob-[0-9a-f]{12}")

# FF-1: the optional "candidates" key rides only disambiguation errors
# (ambiguous/identity_error/not_found). FF-G05: a stored record read back for
# ``ff-job get`` is a historical fact, so its blocks are read as required
# subsets and any field a later owner added is preserved rather than fatal.
_ERROR_BASE_FIELDS = frozenset(
    {"code", "message", "owner", "retryable", "next_actions", "correlation_id"}
)
_RESULT_KIND_FIELDS = {
    "filing.acquire": frozenset(
        {"kind", "status", "resolution_outcome", "download_events", "source_ref", "gap_hash",
         "reason", "calls", "downloads", "derived_by"}
    ),
    "statements.acquire": frozenset(
        {"kind", "status", "statement_count", "usage", "calls"}
    ),
    "transcript.acquire": frozenset({
        "kind", "status", "source_ref", "reason", "hint", "fiscal_year", "fiscal_quarter",
        "provider", "provider_requests", "provider_response_bytes", "provider_usage_complete",
        "publication_date", "calls", "downloads",
    }),
}
# The statements envelope carries its usage account as one nested block.
_STATEMENTS_USAGE_FIELDS = ("http_requests", "response_bytes", "cost_usd")
# Closed next-action hints per error code; never free text.
_NEXT_ACTIONS = {
    "not_found": ["correct_scope_and_resubmit"],
    "ambiguous": ["resubmit_with_disambiguation"],
    "identity_error": ["resubmit_with_market_or_ticker"],
    "request_error": ["fix_request_and_resubmit"],
    "config_error": ["check_ff_config_registration"],
    "upstream_error": ["retry_then_reconcile"],
    "source_blocked": ["reconcile"],
    "fatal": ["reconcile"],
}


def _job_required_text(value: Any, field: str, *, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise FFJobError(f"{field} must be non-empty trimmed text", code="request_error")
    if len(value) > _MAX_TEXT:
        raise FFJobError(f"{field} must be at most {_MAX_TEXT} characters", code="request_error")
    if any(ord(ch) < 0x20 for ch in value):
        raise FFJobError(f"{field} must not contain control characters", code="request_error")
    if pattern is not None and not pattern.fullmatch(value):
        raise FFJobError(f"{field} has an unsupported shape", code="request_error")
    return value


def validate_idempotency_key(value: Any) -> str:
    return _job_required_text(value, "idempotency_key", pattern=_IDEMPOTENCY_KEY_RE)


def validate_owner_job_id(value: Any) -> str:
    return _job_required_text(value, "owner_job_id", pattern=_OWNER_JOB_ID_RE)


def validate_action(value: Any) -> str:
    if value not in JOB_ACTIONS:
        raise FFJobError(
            f"action must be one of {', '.join(JOB_ACTIONS)} (resume is not offered)",
            code="request_error",
        )
    return value


def validate_submit_body(payload: Any) -> dict[str, Any]:
    """Validate one ff-job/1 submission and return the canonical body.

    The inner ``request`` is validated by the *existing* engine validators so
    job submissions cannot drift from the short-request contracts (red line
    §3-1). Filing jobs must be v2 (``schema_version`` ``2.0``); the job layer
    does not carry legacy v1 requests. Financial-statements jobs carry the
    unchanged ``financial-statements-request/1`` payload, plus the same
    decimal-fee discipline the filing contract already enforces.
    """
    if not isinstance(payload, dict):
        raise FFJobError("submit body must be a JSON object", code="request_error")
    # FF-G04: the submission envelope reads the fields it needs; a caller
    # extension field is not a reason to refuse the whole submission.
    if payload.get("schema_version") != FF_JOB_SCHEMA_VERSION:
        raise FFJobError(f"schema_version must be {FF_JOB_SCHEMA_VERSION}", code="request_error")
    command_id = _job_required_text(payload.get("command_id"), "command_id")
    kind = payload.get("kind")
    if kind not in JOB_KINDS:
        raise FFJobError(f"kind must be one of {', '.join(JOB_KINDS)}", code="request_error")
    idempotency_key = validate_idempotency_key(payload.get("idempotency_key"))
    request = payload.get("request")
    if not isinstance(request, dict):
        raise FFJobError("request must be a JSON object", code="request_error")
    # FF-G04 tolerates caller extension fields, but COMMON-01 still holds: a
    # business request never carries a storage location. The durable record is
    # not a place to smuggle one, and the check is by field name only so an
    # ordinary extension value is unaffected.
    if _contains_physical_field(request):
        raise FFJobError("request leaked a physical location", code="request_error")
    if kind == "filing.acquire":
        if request.get("schema_version") != FILING_V2_REQUEST_SCHEMA_VERSION:
            raise FFJobError(
                "filing.acquire jobs carry v2 requests "
                f"(schema_version {FILING_V2_REQUEST_SCHEMA_VERSION})",
                code="request_error",
            )
        try:
            validate_request(request)
        except FilingFetchError as exc:
            raise FFJobError(str(exc), code=exc.code) from exc
    elif kind == "statements.acquire":
        try:
            validate_statements_request(request)
        except FilingFetchError as exc:
            raise FFJobError(str(exc), code=exc.code) from exc
        _validate_statements_fee_ceiling(request)
    else:
        try:
            validate_standalone_transcript_request(request)
        except FilingFetchError as exc:
            raise FFJobError(str(exc), code=exc.code) from exc
    return {
        "schema_version": FF_JOB_SCHEMA_VERSION,
        "command_id": command_id,
        "kind": kind,
        "idempotency_key": idempotency_key,
        "request": request,
    }


def _validate_statements_fee_ceiling(request: dict[str, Any]) -> None:
    """G-m8-FF-01: fetching statements jobs declare a real decimal ceiling.

    FF-G04: the ceiling is any non-negative decimal string, so a sub-cent
    provider price ("0.005") is expressible instead of being rounded away.
    """
    intent = request.get("intent", DEFAULT_STATEMENTS_INTENT)
    limits = request.get("acquisition_limits")
    if intent == "reuse_only" or not isinstance(limits, dict):
        return
    cost = limits.get("max_cost_usd")
    if not isinstance(cost, str):
        raise FFJobError(
            "acquisition_limits.max_cost_usd must be a decimal string",
            code="request_error",
        )
    try:
        amount = Decimal(cost)
    except (ArithmeticError, ValueError):
        amount = None
    if amount is None or not amount.is_finite() or amount < 0:
        raise FFJobError(
            "acquisition_limits.max_cost_usd must be a non-negative decimal string",
            code="request_error",
        )


def _error_view(code: str, message: str, retryable: bool, correlation_id: str) -> dict[str, Any]:
    """Project a failure in the Dashboard ApiError shape (owner-native fill)."""
    return {
        "code": code,
        "message": message,
        "owner": JOB_OWNER_NAME,
        "retryable": retryable,
        "next_actions": list(_NEXT_ACTIONS.get(code, ["reconcile"])),
        "correlation_id": correlation_id,
    }


def error_view_from_exception(exc: FilingFetchError, correlation_id: str) -> dict[str, Any]:
    view = _error_view(exc.code, str(exc), exc.retryable, correlation_id)
    # FF-1: validated candidate details ride only the disambiguation codes,
    # mirroring the v2 error envelope so both faces answer alike.
    candidates = _projected_error_candidates(exc.candidates)
    if candidates is not None and exc.code in ERROR_CANDIDATE_CODES:
        view["candidates"] = candidates
    return view


def build_job_view(record: dict[str, Any], *, fresh_actions: list[str] | None = None) -> dict[str, Any]:
    """Project the durable record into the Dashboard JobView field set.

    Required contract fields first (owner_job_id/status/status_known/
    allowed_actions/cost/cost_state/recovery_capability/error plus command
    identity and timestamps), then owner-native extensions (kind/intent/
    idempotency_key/attempts/execution_count/result). ``fresh_actions`` lets
    the store pass an already-liveness-checked action list so the view never
    contradicts the state the store just fixed.
    """
    actions = allowed_actions_for(record) if fresh_actions is None else fresh_actions
    view = {
        "command_id": record.get("command_id"),
        "owner": JOB_OWNER_NAME,
        "owner_job_id": record.get("owner_job_id"),
        "status": record.get("status"),
        "status_known": record.get("status_known", True),
        "allowed_actions": actions,
        "started_at": record.get("started_at"),
        "updated_at": record.get("updated_at"),
        "cost": record.get("cost"),
        "cost_state": record.get("cost_state"),
        "error": record.get("error"),
        "recovery_capability": record.get("recovery_capability", RECOVERY_CAPABILITY),
        "kind": record.get("kind"),
        "intent": record.get("intent"),
        "idempotency_key": record.get("idempotency_key"),
        "attempts": record.get("attempts", 0),
        "execution_count": record.get("execution_count", 0),
        "result": record.get("result"),
    }
    if record.get("derived_by") is not None:
        view["derived_by"] = record["derived_by"]
    result = view.get("result")
    if result is not None:
        _assert_pathless(result, "result")
    view["cost"], view["cost_state"] = project_job_cost(record)
    error = view.get("error")
    if error is not None:
        # FF-1: a stored error carries at least its required block. FF-G05: it
        # is a historical fact, so an extension field a later owner added is
        # preserved instead of turning this read into ``fatal``.
        if not _ERROR_BASE_FIELDS <= set(error):
            raise FFJobError("stored error shape is invalid", code="fatal")
        # The error block rides the view like any other projection, so it
        # inherits the same physical-location guard (candidates included).
        _assert_pathless(error, "error")
        # Review F2: validate and emit the same object — the view carries the
        # projected candidate copy, so unknown stored keys (credentials,
        # commands) are stripped exactly like the v2 envelope face strips
        # them; an unprojectable stored list stays fatal.
        stored_candidates = error.get("candidates")
        if stored_candidates is not None:
            projected = _projected_error_candidates(stored_candidates)
            if projected is None:
                raise FFJobError("stored error candidates are invalid", code="fatal")
            view["error"] = {**error, "candidates": projected}
    return view


def build_result_view(kind: str, envelope: dict[str, Any], stats: dict[str, int]) -> dict[str, Any]:
    """Project the engine envelope into the job's pathless result context.

    The projection is a closed-field whitelist that additionally must pass the
    engine's own physical-location guard — a leaked path fails the terminal
    transition instead of reaching Dashboard (fail closed).

    The two engines report different shapes, and the projection reads what
    each actually publishes:

    - filing.acquire: the v2 envelope keeps the filing facts in a nested
      ``filing`` block (status / resolution_outcome / download_events /
      source_ref / gap_hash), while calls/downloads stay at the top level.
    - statements.acquire: the envelope keeps its usage account in a nested
      ``usage`` block (http_requests / response_bytes / cost_usd) next to a
      ``statements`` list.
    """
    fields = _RESULT_KIND_FIELDS[kind]
    source: dict[str, Any] = envelope
    if kind == "filing.acquire":
        nested = envelope.get("filing")
        if isinstance(nested, dict):
            source = {**envelope, **nested}
    projected: dict[str, Any] = {"kind": kind}
    for name in fields - {"kind"}:
        value = source.get(name)
        if value is not None:
            projected[name] = value
    if kind == "statements.acquire":
        statements = envelope.get("statements")
        projected["statement_count"] = len(statements) if isinstance(statements, list) else 0
        usage = envelope.get("usage")
        if isinstance(usage, dict):
            projected["usage"] = {
                name: usage[name] for name in _STATEMENTS_USAGE_FIELDS if name in usage
            }
    if kind == "transcript.acquire" and "selected_view" in source:
        projected.update({name: source[name] for name in
                          ("selected_view", "call_date", "publication_date", "as_of_cutoff_verified")
                          if name in source})
    if kind == "filing.acquire":
        companion = envelope.get("transcript")
        if isinstance(companion, dict) and "selected_view" in companion:
            selected = build_result_view("transcript.acquire", companion, {})
            projected["transcript"] = {key: value for key, value in selected.items()
                                       if key not in {"kind", "calls", "downloads"}}
    projected["calls"] = stats.get("calls", 0)
    projected["downloads"] = stats.get("downloads", 0)
    _assert_pathless(projected, "result")
    return projected


def _assert_pathless(payload: dict[str, Any], label: str) -> None:
    if _contains_physical_field(payload):
        raise FFJobError(f"job {label} leaked a physical location", code="fatal")


__all__ = [
    "FF_JOB_SCHEMA_VERSION",
    "FFJobError",
    "JOB_ACTIONS",
    "JOB_KINDS",
    "JOB_OWNER_NAME",
    "JOB_STATUSES",
    "RECOVERY_CAPABILITY",
    "RUN_STALENESS_GRACE_SECONDS",
    "allowed_actions_for",
    "build_cost_view",
    "build_job_view",
    "build_result_view",
    "cost_for_pending",
    "declared_free_source",
    "error_view_from_exception",
    "job_intent",
    "project_job_cost",
    "retry_eligible",
    "validate_action",
    "validate_idempotency_key",
    "validate_owner_job_id",
    "validate_submit_body",
]
