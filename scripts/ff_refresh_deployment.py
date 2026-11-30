"""Load scheduled refresh deployment and limits at the host boundary."""

from __future__ import annotations

import math
from pathlib import Path
import sys
from typing import Literal, overload
from urllib.parse import urlsplit

from ff_deployment_files import expand_config_path, read_json_object
from ff_errors import FilingFetchError
from ff_owner_paths import config_owner_base
from ff_refresh_contracts import Deployment, IdentityDeployment
from filing_fetch.domain.filing_request import validate_acquisition_limits


@overload
def _positive(value: object, name: str, *, integer: Literal[True] = True) -> int: ...


@overload
def _positive(value: object, name: str, *, integer: Literal[False]) -> int | float: ...


def _positive(value: object, name: str, *, integer: bool = True) -> int | float:
    if (type(value) is int or (not integer and type(value) is float and math.isfinite(value))) and value > 0:
        return value
    raise ValueError(f"{name} must be positive and finite")


def _limits(value: object, defaults: dict) -> dict:
    if not isinstance(value, dict):
        raise ValueError("schedule limits must be an object")
    result = {**defaults, **value}
    _positive(result["timeout_seconds"], "timeout_seconds", integer=False)
    if "max_requests" in result:
        _positive(result["max_requests"], "max_requests")
    if "max_sources" in result:
        _positive(result["max_sources"], "max_sources")
    if "max_cost_usd" in defaults:
        native = {field: result[field] for field in ("max_bytes", "timeout_seconds", "max_cost_usd")}
        try:
            validate_acquisition_limits("fetch_if_missing", native, request_diagnostics=False)
        except FilingFetchError as exc:
            raise ValueError("invalid configured source limits") from exc
        if "max_requests" not in defaults:
            return native
    return result


def _local_origin(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("universe_origin must be a loopback origin")
    parts = urlsplit(value)
    if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "::1", "localhost")
            or parts.username or parts.password or parts.path not in ("", "/")
            or parts.query or parts.fragment or parts.port is None):
        raise ValueError("universe_origin must be a loopback HTTP origin with a port")
    return value.rstrip("/")


def load_deployment(path: Path) -> Deployment:
    try:
        config = read_json_object(path, label="scheduled refresh deployment")
    except FilingFetchError as exc:
        raise ValueError("scheduled refresh deployment is unreadable") from exc
    if config.get("schema_version") != "ff-scheduled-refresh-deployment/1":
        raise ValueError("unsupported scheduled refresh deployment")
    base = Deployment()
    limits = config.get("limits", {})
    if not isinstance(limits, dict):
        raise ValueError("schedule deployment limits must be an object")
    def location(value, label):
        try:
            return expand_config_path(value, field=label, skill_root=config_owner_base(path),
                                      config_path=path)
        except FilingFetchError as exc:
            raise ValueError(f"invalid schedule location: {label}") from exc

    roster_path = location(config["pinned_rosters"], "pinned rosters") if "pinned_rosters" in config else None
    identity = None
    if "stockwiki_identity" in config:
        registered = config["stockwiki_identity"]
        if not isinstance(registered, dict) or not {"root", "workspace"} <= set(registered):
            raise ValueError("stockwiki_identity needs a code root and owner workspace")
        identity = IdentityDeployment(
            root=location(registered["root"], "StockWiki root"),
            workspace=location(registered["workspace"], "StockWiki workspace"),
            python=str(location(registered["python"], "StockWiki interpreter"))
            if "python" in registered else sys.executable,
        )
    return Deployment(
        universe_origin=_local_origin(config["universe_origin"]) if "universe_origin" in config else None,
        pinned_rosters=roster_path,
        identity=identity,
        tick_seconds=_positive(limits.get("tick_seconds", base.tick_seconds),
                               "tick_seconds", integer=False),
        metadata_pages=_positive(limits.get("metadata_pages", base.metadata_pages), "metadata_pages"),
        acquisitions=_positive(limits.get("acquisitions", base.acquisitions), "acquisitions"),
        reading_documents=_positive(limits.get("reading_documents", base.reading_documents),
                                    "reading_documents"),
        lookback_days=_positive(config.get("lookback_days", base.lookback_days), "lookback_days"),
        overlap_days=_positive(config.get("overlap_days", base.overlap_days), "overlap_days"),
        discovery=_limits(limits.get("discovery", {}), base.discovery),
        acquisition=_limits(limits.get("acquisition", {}), base.acquisition),
        reading=_limits(limits.get("reading", {}), base.reading),
    )
