"""Normalize one validated CWP operation's original usage for owner receipts."""

from __future__ import annotations

from typing import Any

from filing_fetch.domain.job_spend import conflicts_with_no_provider_start


def contradicts_no_provider_start(
    observation: dict[str, Any] | None, legacy_receipt: dict[str, Any] | None,
) -> bool:
    """Retain evidence of activity from either representation of one operation."""
    if any(result.get("provider_started") is True for result in (observation, legacy_receipt) if result):
        return True
    if observation and (
        observation.get("http_observation") is not None
        or conflicts_with_no_provider_start(
            observation.get("cost_usd"),
            observation.get("wire_body_bytes"),
            observation.get("entity_body_bytes"),
            observation.get("http_exchanges"),
        )
    ):
        return True
    usage = legacy_receipt.get("acquisition_usage") if legacy_receipt else None
    return bool(usage and conflicts_with_no_provider_start(
        usage.get("cost_usd"), usage.get("response_bytes"),
    ))


def original_operation_usage(
    observation: dict[str, Any] | None, legacy_receipt: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Prefer the modern observation, including its explicit unknown fee.

    A legacy operation receipt has the same start/completeness indicators,
    with its reported fee inside acquisition_usage. Neither representation
    is a new accounting event or evidence from a different stage.
    """
    if observation is not None:
        source = usage = observation
    elif legacy_receipt is not None:
        source = legacy_receipt
        usage = legacy_receipt.get("acquisition_usage") or {}
    else:
        return None
    started = source.get("provider_started")
    complete = source.get("usage_complete")
    if started is False and contradicts_no_provider_start(observation, legacy_receipt):
        started = None
        complete = False
    return {"provider_started": started, "usage_complete": complete, "cost_usd": usage.get("cost_usd")}
