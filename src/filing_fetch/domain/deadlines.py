"""The single budget every subprocess of one request shares (pure rule)."""

from __future__ import annotations

from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch import clock


def filing_operation_deadline(
    request: dict[str, Any], *, timeout_seconds: float, deadline: float | None = None,
) -> float:
    """The single budget every subprocess of this request shares.

    It is the smallest of what remains of the caller's global deadline, the
    configured ``--timeout-seconds`` budget, and - when the request declares
    one - its own ``acquisition_limits.timeout_seconds``.  One monotonic
    sample feeds all three so the three candidates are measured together.
    """
    now = clock.time.monotonic()
    if deadline is None:
        deadline = now + timeout_seconds
    elif deadline <= now:
        raise FilingFetchError("overall deadline expired", code="upstream_error")
    budget = min(deadline, now + timeout_seconds)
    limits = request.get("acquisition_limits")
    if isinstance(limits, dict):
        budget = min(budget, now + float(limits["timeout_seconds"]))
    return budget
