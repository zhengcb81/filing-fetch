"""Reconciliation stats helpers (ZR-205): calls and download counters."""

from __future__ import annotations


def _normalize_stats(stats: dict[str, int] | None) -> dict[str, int]:
    """Return a mutable reconciliation stats dict (ZR-205)."""
    if stats is None:
        stats = {}
    stats.setdefault("calls", 0)
    stats.setdefault("downloads", 0)
    return stats


def _record_download_events(stats: dict[str, int] | None, handle: dict) -> None:
    """Mirror the final resolution envelope's download_events count into the
    reconciliation stats so the response preserves zero-download evidence."""
    if stats is None:
        return
    events = handle.get("download_events")
    if events is None:
        events = (handle.get("resolution_envelope") or {}).get("download_events")
    if isinstance(events, int) and not isinstance(events, bool):
        stats["downloads"] = events
