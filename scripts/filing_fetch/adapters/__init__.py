"""Adapter package: the only CWP-facing boundary of the package (transport + catalog).

The published adapter names stay reachable through this namespace, but they are
resolved on first use instead of at import time.  ``adapters.catalog`` imports
``filing_fetch.adapters.transport``; an eager re-export here would make every
``from filing_fetch.adapters import transport`` load the catalog adapter first
and rebuild the adapter-internal cycle the layering exists to remove.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "CatalogPort": "filing_fetch.adapters.catalog",
    "WikiCatalogAdapter": "filing_fetch.adapters.catalog",
    "load_company_wiki_root": "filing_fetch.adapters.catalog",
    "run_legacy_filing_command": "filing_fetch.adapters.catalog",
    "run_source_query": "filing_fetch.adapters.catalog",
    "validate_company_wiki_root": "filing_fetch.adapters.catalog",
}


def __getattr__(name: str) -> Any:
    """Load the concrete adapter module only when a published name is requested."""
    owner = _EXPORTS.get(name)
    if owner is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(owner), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | _EXPORTS.keys())


__all__ = sorted(_EXPORTS)
