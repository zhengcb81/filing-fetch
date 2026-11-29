"""Adapter package: the only CWP-facing boundary of the package (transport + catalog)."""

from filing_fetch.adapters.catalog import (  # noqa: F401
    CatalogPort,
    WikiCatalogAdapter,
    _run_legacy_filing_command,
    _run_source_query,
    load_company_wiki_root,
    validate_company_wiki_root as _validate_company_wiki_root,
)
