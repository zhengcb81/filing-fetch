"""Project the original acquisition evidence into durable job cost and retry decisions."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


# The Dashboard DecimalValue contract, field for field.
COST_FIELDS = frozenset(
    {"value", "currency", "unit", "scale", "period_start", "period_end", "period_kind",
     "fiscal_year", "basis", "scenario", "actual_or_forecast", "analysis_subject_id"}
)


def cost_for_pending(intent: str, status: str) -> tuple[dict[str, Any] | None, str]:
    """Cost projection before a terminal receipt exists.

    Queued jobs have not spent and may still spend: no cost dimension yet.
    Running jobs may be spending right now: unknown until the engine lands.
    reuse_only jobs have no cost dimension in any state.
    """
    if intent == "reuse_only":
        return None, "not_applicable"
    if status == "queued":
        return None, "not_applicable"
    return None, "unknown"


def conflicts_with_no_provider_start(cost_usd: Any, *activity_counts: Any) -> bool:
    """A reported fee or measurable activity prevents certification of zero spend."""
    if any(count is not None and (type(count) is not int or count != 0)
           for count in activity_counts):
        return True
    if cost_usd is None:
        return False
    if not isinstance(cost_usd, str):
        return True
    try:
        amount = Decimal(cost_usd)
    except InvalidOperation:
        return True
    return not amount.is_finite() or amount != 0


def confirmed_no_provider_spend(evidence: dict[str, Any]) -> bool:
    downloads = evidence.get("download_events")
    return (
        evidence.get("provider_started") is False
        and evidence.get("usage_complete") is True
        and type(downloads) is int
        and not conflicts_with_no_provider_start(evidence.get("cost_usd"), downloads)
    )


def build_cost_view(intent: str, evidence: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Project recorded spend evidence into the terminal (cost, cost_state).

    A complete no-start observation proves zero. A complete provider
    observation with a reported fee proves the actual cost. Partial or
    missing observations cannot certify an acquiring job's cost.
    """
    if intent == "reuse_only":
        return None, "not_applicable"
    if confirmed_no_provider_spend(evidence):
        return _known_cost("0.00", "engine_zero_evidence")
    if evidence.get("provider_started") is True and evidence.get("usage_complete") is True:
        cost_usd = evidence.get("cost_usd")
        if isinstance(cost_usd, str) and cost_usd:
            return _known_cost(cost_usd, "provider_reported")
    return None, "unknown"


def _known_cost(value: str, basis: str) -> tuple[dict[str, Any], str]:
    cost = {
        "value": value,
        "currency": "USD",
        "unit": "USD",
        "scale": None,
        "period_start": None,
        "period_end": None,
        "period_kind": None,
        "fiscal_year": None,
        "basis": basis,
        "scenario": None,
        # A job's cost is money actually spent by this acquisition, never a
        # projection; the contract enum needs the explicit word.
        "actual_or_forecast": "actual",
        "analysis_subject_id": None,
    }

    return cost, "known"
