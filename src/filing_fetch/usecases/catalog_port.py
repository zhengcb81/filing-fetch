"""Semantic company-wiki capabilities required by the filing use case."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class CatalogPort(Protocol):
    """Identify, read and acquire filings through the source owner's public contract."""

    def identify(
        self, request: dict[str, Any], *, deadline: float, stats: dict[str, int] | None = None,
    ) -> dict[str, Any]: ...

    def source_query(
        self, normalized_request: dict[str, Any], *, deadline: float, stats: dict[str, int],
    ) -> dict[str, Any]: ...

    def prepare_local_source(
        self, source_request: dict[str, Any], *, deadline: float, stats: dict[str, int],
    ) -> None:
        """Prepare a local original in the same semantic scope as source_query."""
        ...

    def ensure(
        self, normalized_request: dict[str, Any], *, deadline: float,
        allow_download: bool, stats: dict[str, int],
    ) -> dict[str, Any]: ...

    def legacy_operation(
        self, action: str, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int], allow_download: bool,
    ) -> dict[str, Any]: ...

    def legacy_handle(
        self, resolution: dict[str, Any], request: dict[str, Any],
    ) -> dict[str, Any]: ...
