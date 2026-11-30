"""Pure retry policy for a verified CWP catalog-contention response."""

CATALOG_LOCKED_BACKOFF_SECONDS = 5.0
CATALOG_LOCKED_BACKOFF_MULTIPLIER = 2.0
CATALOG_LOCKED_BACKOFF_MAX_SECONDS = 60.0
CATALOG_LOCKED_BACKOFF_JITTER = 0.2

_CONTENTION = frozenset({"catalog_locked", "catalog_busy", "db_timeout"})


def catalog_contention(code: str) -> bool:
    """Only published contention responses can repeat an attempt."""
    return code in _CONTENTION


def catalog_retry_wait(backoff: float, jitter: float, remaining: float) -> float:
    """Bound the proposed backoff by the time remaining after the attempt."""
    return max(0.0, min(backoff * (1.0 + jitter), remaining))


def next_catalog_backoff(backoff: float) -> float:
    return min(backoff * CATALOG_LOCKED_BACKOFF_MULTIPLIER, CATALOG_LOCKED_BACKOFF_MAX_SECONDS)


def caller_may_retry_filing_error(code: str) -> bool:
    """A caller can reconsider these outcomes; only contention auto-retries."""
    return code in {"upstream_error", "worker_paused"} or catalog_contention(code)
