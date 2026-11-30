"""Normalize one validated CWP operation's original usage for owner receipts."""

from __future__ import annotations

from typing import Any


def original_operation_usage(
    observation: dict[str, Any] | None, legacy_receipt: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Prefer the modern observation, including its explicit unknown fee.

    A legacy operation receipt has the same start/completeness indicators,
    with its reported fee inside acquisition_usage. Neither representation
    is a new accounting event or evidence from a different stage.
    """
    if observation is None:
        if legacy_receipt is None:
            return None
        usage = legacy_receipt.get("acquisition_usage")
        return {
            "provider_started": legacy_receipt.get("provider_started"),
            "usage_complete": legacy_receipt.get("usage_complete"),
            "cost_usd": usage.get("cost_usd") if usage is not None else None,
        }
    return {key: observation.get(key) for key in ("provider_started", "usage_complete", "cost_usd")}
