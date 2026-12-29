"""ff-job/1 spend and retry rules: who may spend, and when a re-run is safe.

This module owns the money half of the durable job facade (G-m8-FF-03 /
G-m8-COMMON-03):

- the closed intent vocabulary that decides whether a request can reach a
  provider at all,
- the declared fee ceilings a recorded job carries,
- the retry-eligibility rule that must never authorize a re-run that could
  double-spend, and
- the cost projection that turns a stored attempt into the Dashboard cost
  block (``known`` / ``unknown`` / ``not_applicable``).

It imports only ``ff_job_errors`` plus the pure spend vocabulary in
``filing_fetch.domain.job_spend``; the request/response vocabulary stays in
``ff_job_contracts``, which imports this module one way.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from filing_fetch.jobs.ff_job_errors import FFJobError
from filing_fetch.domain.job_spend import COST_FIELDS, confirmed_no_provider_spend

# Cost states (G-m8-FF-03 / G-m8-COMMON-03).
COST_STATES = ("known", "unknown", "not_applicable")
FILING_SPEND_CONTRACT = "ff-filing-provider/1"


def job_intent(kind: str, request: dict[str, Any]) -> str:
    """The spend-driving intent of a submitted job (closed vocabulary)."""
    if kind == "filing.acquire":
        return request["filing_intent"]
    if kind in ("statements.acquire", "transcript.acquire"):
        return request.get("intent", "reuse_only")
    return request.get("intent", "fetch_if_missing")


def companion_may_acquire(request: dict[str, Any]) -> bool:
    option = request.get("companion_transcript")
    return isinstance(option, dict) and option.get("intent") == "fetch_if_missing"


def filing_may_contact_provider(request: dict[str, Any]) -> bool:
    """Even metadata lookup for latest_as_of requires a provider allocation."""
    return request["filing_intent"] == "fetch_if_missing" or request.get("mode") == "latest_as_of"


def job_spend_intent(kind: str, request: dict[str, Any]) -> str:
    """Include all acquiring phases while preserving the submitted filing intent."""
    if kind == "filing.acquire" and (filing_may_contact_provider(request) or companion_may_acquire(request)):
        return "fetch_if_missing"
    return job_intent(kind, request)


def _legacy_unaccounted_provider(record: dict[str, Any]) -> bool:
    request = record.get("request")
    if record.get("attempts", 0) <= 0 or record.get("kind") != "filing.acquire" or not isinstance(request, dict):
        return False
    if record.get("cost_state") == "not_applicable":
        return job_spend_intent("filing.acquire", request) != "reuse_only"
    evidence = record.get("spend_evidence") or {}
    # Older latest/reuse jobs could be marked known zero if a companion
    # enabled spending, even though the filing made a metadata query.
    return (request.get("mode") == "latest_as_of" and request.get("filing_intent") == "reuse_only"
            and evidence.get("contract") != FILING_SPEND_CONTRACT and confirmed_no_provider_spend(evidence))


def _fee_ceiling(block: Any) -> Decimal | None:
    """Parse one acquisition_limits block's max_cost_usd ceiling, or None."""
    if not isinstance(block, dict):
        return None
    cost = block.get("max_cost_usd")
    if not isinstance(cost, str):
        return None
    try:
        amount = Decimal(cost)
    except (ArithmeticError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _declared_fee_ceilings(record: dict[str, Any]) -> list[Decimal]:
    """Every fee ceiling the recorded request itself declares.

    FF-G07 uses this to separate a free source from a paid one. A ceiling that
    cannot be read contributes nothing: an unreadable ceiling is never evidence
    that re-running is free.
    """
    request = record.get("request")
    if not isinstance(request, dict):
        return []
    blocks = [request.get("acquisition_limits")]
    companion = request.get("companion_transcript")
    if isinstance(companion, dict):
        blocks.append(companion.get("acquisition_limits"))
    ceilings: list[Decimal] = []
    for block in blocks:
        amount = _fee_ceiling(block)
        if amount is not None:
            ceilings.append(amount)
    return ceilings


def declared_free_source(record: dict[str, Any]) -> bool:
    """True when every acquiring phase declares a zero fee ceiling.

    FF-G07: a free source cannot have spent money, so the unknown-fee guard
    that protects a paid re-dispatch has nothing to protect. A paid ceiling
    (>0) or no declared ceiling at all keeps that guard (FF-G09).
    """
    request = record.get("request")
    if not isinstance(request, dict):
        return False
    kind = record.get("kind")
    if kind == "filing.acquire":
        filing_contacts = (
            request.get("filing_intent") == "fetch_if_missing"
            or request.get("mode") == "latest_as_of"
            or ("filing_intent" not in request and request.get("intent") == "fetch_if_missing")
        )
        if filing_contacts and _fee_ceiling(request.get("acquisition_limits")) != 0:
            return False
        if companion_may_acquire(request):
            companion = request.get("companion_transcript")
            if not isinstance(companion, dict) or _fee_ceiling(companion.get("acquisition_limits")) != 0:
                return False
    elif kind in ("statements.acquire", "transcript.acquire"):
        if job_intent(kind, request) != "reuse_only" and _fee_ceiling(request.get("acquisition_limits")) != 0:
            return False
    ceilings = _declared_fee_ceilings(record)
    return bool(ceilings) and all(ceiling == 0 for ceiling in ceilings)


def retry_eligible(record: dict[str, Any]) -> bool:
    """True when re-running the job cannot double-spend.

    A queued cancellation before an attempt can be retried. Once an attempt
    exists, a declared free source may be retried directly; otherwise only the
    attempt's complete zero-spend evidence authorizes another run.
    """
    return (record.get("attempts", 0) == 0
            or declared_free_source(record)
            or (not _legacy_unaccounted_provider(record)
                and confirmed_no_provider_spend(record.get("spend_evidence") or {})))


def allowed_actions_for(record: dict[str, Any]) -> list[str]:
    """Dashboard-facing allowed_actions.

    ``unknown`` strictly allows reconcile; ``running`` advertises nothing
    (the engine is one bounded subprocess call with no interruption point —
    an honest facade does not sell a cancel it cannot deliver); terminal
    failed/cancelled jobs offer retry only when the recorded spend evidence
    proves a re-run cannot double-spend.
    """
    status = record.get("status")
    if status == "unknown":
        return ["reconcile"]
    if status in {"queued"}:
        return ["cancel"]
    if status in {"failed", "cancelled"}:
        return ["retry"] if retry_eligible(record) else []
    return []


def project_job_cost(record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Return the cost of this attempt after applying the native legacy rules."""
    cost = record.get("cost")
    state = record.get("cost_state")
    if cost is not None and not COST_FIELDS <= set(cost):
        raise FFJobError("stored cost shape is invalid", code="fatal")
    if record.get("attempts", 0) > 0:
        evidence = record.get("spend_evidence") or {}
        legacy_zero_without_evidence = (
            isinstance(cost, dict) and cost.get("basis") == "engine_zero_evidence"
            and not confirmed_no_provider_spend(evidence)
        )
        if legacy_zero_without_evidence or (record.get("status") in {"succeeded", "failed", "unknown"}
                                            and _legacy_unaccounted_provider(record)):
            return None, "unknown"
    return cost, state
