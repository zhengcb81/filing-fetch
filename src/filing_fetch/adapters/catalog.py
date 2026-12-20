"""The typed CWP catalog port and its process-backed implementation.

Adapter layer. FF consumes only the published company-wiki request/result
boundary: typed commands built from the deployment connection, run through
the bounded transport, answered by JSON payloads. This module never touches
CWP's SQLite, internal implementation or deployment layout directly - the
connection object (ff_company_wiki_connection) is the single place that
knows it, and it stays owned by the host repo.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any


from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_company_wiki_connection import (
    WikiEndpoint,
    acquisition_arguments,
    command_for,
)
from filing_fetch.transport.ff_configuration import (
    load_connection_root,
    load_env_company_wiki_root,
    validate_company_wiki_root as validate_company_wiki_root,
)
from filing_fetch import clock
from filing_fetch.transport.ff_owner_paths import OWNER_ROOT, config_owner_base, configured_wiki_path
from filing_fetch.adapters import transport
from filing_fetch.adapters.legacy_resolution import handle_from_resolution
from filing_fetch.usecases.catalog_port import CatalogPort as CatalogPort
from filing_fetch.domain.requests import has_acquisition_identity
from .catalog_wire import identity_arguments, legacy_download_options, query_request, source_arguments


def load_company_wiki_root(*, config_path: Path | None = None) -> WikiEndpoint:
    """Load the persistent connection using the shared bounded config parser."""
    if config_path is not None and not isinstance(config_path, Path):
        raise TypeError("config_path must be pathlib.Path or None")
    if config_path is None:
        override = load_env_company_wiki_root(skill_root=OWNER_ROOT)
        if override is not None:
            return override
    selected = configured_wiki_path(config_path)
    return load_connection_root(selected, skill_root=config_owner_base(selected))


class WikiCatalogAdapter:
    """Process-backed CatalogPort over one resolved company-wiki connection."""

    def __init__(self, root: WikiEndpoint) -> None:
        self.root = root

    def catalog_command(self) -> list[str]:
        return command_for(self.root, "catalog")

    def acquisition_arguments(self) -> list[str]:
        return acquisition_arguments(self.root)

    def run_json_retry(
        self, command: list[str], *, action: str, deadline: float,
        stats: dict[str, int] | None = None,
        source_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return transport.run_catalog_request(
            command=command, root=self.root, action=action, deadline=deadline, stats=stats,
            # The request binding rides only the operations that carry one, so
            # identify and the legacy commands keep their exact call shape.
            **({"source_request": source_request} if source_request is not None else {}),
        )

    def identify(
        self, request: dict[str, Any], *, deadline: float, stats: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        return self.run_json_retry(
            command=[*self.catalog_command(), "identify", *identity_arguments(request)],
            action="identify", deadline=deadline, stats=stats,
        )

    def ensure(
        self, normalized_request: dict[str, Any], *, deadline: float,
        allow_download: bool, stats: dict[str, int],
    ) -> dict[str, Any]:
        return self._filing_operation("ensure", normalized_request, deadline=deadline, stats=stats,
                                      allow_download=allow_download, source_ref_v2=True)

    def legacy_handle(
        self, resolution: dict[str, Any], request: dict[str, Any],
    ) -> dict[str, Any]:
        return handle_from_resolution(resolution, request, self.root)

    def source_query(
        self, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int],
    ) -> dict[str, Any]:
        return transport.run_catalog_query(
            root=self.root, query=query_request(normalized_request), deadline=deadline, stats=stats,
        )

    def legacy_operation(
        self, action: str, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int], allow_download: bool, command_prefix: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._filing_operation(action, normalized_request, deadline=deadline, stats=stats,
                                      allow_download=allow_download, command_prefix=command_prefix)

    def _filing_operation(
        self, action: str, normalized_request: dict[str, Any], *, deadline: float,
        stats: dict[str, int], allow_download: bool, source_ref_v2: bool = False,
        command_prefix: list[str] | None = None,
    ) -> dict[str, Any]:
        """Use one acquisition scope for both CWP response formats."""
        effective_request, scope = (legacy_download_options(normalized_request, deadline - clock.time.monotonic())
                                    if allow_download else (normalized_request, None))
        prefix = self.catalog_command() if command_prefix is None else command_prefix
        command = [*prefix, action, *source_arguments(effective_request, include_limits=action != "resolve")]
        if source_ref_v2:
            command.append("--source-ref-v2")
        if allow_download:
            if not has_acquisition_identity(normalized_request):
                raise FilingFetchError(
                    "explicit download requires a market-qualified listing or verified issuer link"
                )
            command.extend(self.acquisition_arguments())
        scope_path = None
        try:
            if scope is not None:
                with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False,
                                                 encoding="utf-8") as scope_file:
                    scope_path = Path(scope_file.name)
                    json.dump(scope, scope_file)
                command.extend(("--binding-file", str(scope_path)))
            return self.run_json_retry(
                command=command, action=action, deadline=deadline, stats=stats,
                source_request=effective_request if source_ref_v2 else None,
            )
        finally:
            if scope_path is not None:
                scope_path.unlink(missing_ok=True)

    def prepare_local_source(
        self, source_request: dict[str, Any], *, deadline: float, stats: dict[str, int],
    ) -> None:
        transport.run_local_preparation(
            root=self.root, source_request=query_request(source_request), deadline=deadline, stats=stats,
        )


def run_source_query(
    *,
    root: WikiEndpoint,
    normalized_request: dict[str, Any],
    deadline: float,
    stats: dict[str, int],
) -> dict[str, Any]:
    """Compatibility entry: the pre-layering module-level source query."""
    return WikiCatalogAdapter(root).source_query(
        normalized_request=normalized_request, deadline=deadline, stats=stats,
    )


def run_legacy_filing_command(
    *, action: str, command_prefix: list[str], normalized_request: dict[str, Any],
    root: WikiEndpoint, deadline: float, allow_download: bool, stats: dict[str, int],
) -> dict[str, Any]:
    """Compatibility entry: the pre-layering module-level legacy request."""
    return WikiCatalogAdapter(root).legacy_operation(
        action, normalized_request, deadline=deadline, stats=stats,
        allow_download=allow_download, command_prefix=command_prefix,
    )
