"""Load scheduled refresh deployment and limits at the host boundary."""

from __future__ import annotations

import ipaddress
import math
import os
from pathlib import Path
import re
import sys
from typing import Literal, overload
from urllib.parse import urlsplit

from filing_fetch.transport.ff_deployment_files import expand_config_path, read_json_object
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_owner_paths import config_owner_base
from filing_fetch.refresh.ff_refresh_contracts import Deployment, IdentityDeployment
from filing_fetch.domain.filing_request import validate_acquisition_limits


@overload
def _positive(value: object, name: str, *, integer: Literal[True] = True) -> int: ...


@overload
def _positive(value: object, name: str, *, integer: Literal[False]) -> int | float: ...


def _positive(value: object, name: str, *, integer: bool = True) -> int | float:
    if (type(value) is int or (not integer and type(value) is float and math.isfinite(value))) and value > 0:
        return value
    raise ValueError(f"{name} must be positive and finite")


def _non_negative(value: object, name: str) -> float:
    if (type(value) is int or (type(value) is float and math.isfinite(value))) and value >= 0:
        return float(value)
    raise ValueError(f"{name} must be non-negative and finite")


_KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_LOOKBACK_DAYS = 36500


def _bounded_days(value: object, name: str) -> int:
    days = _positive(value, name, integer=True)
    if days > MAX_LOOKBACK_DAYS:
        raise ValueError(f"{name} must be at most {MAX_LOOKBACK_DAYS}")
    return days


def _lookback_days_by_kind(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ValueError("lookback_days_by_kind must be an object")
    result: dict[str, int] = {}
    for kind, days in value.items():
        if not isinstance(kind, str) or not _KIND.fullmatch(kind):
            raise ValueError(f"lookback_days_by_kind has invalid document kind: {kind!r}")
        result[kind] = _bounded_days(days, f"lookback_days_by_kind.{kind}")
    return result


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


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_INTRANET_SUFFIXES = (".internal", ".local", ".lan", ".home.arpa", ".localdomain")


def _configured_trusted_hosts() -> frozenset[str]:
    """Extra hosts an operator has explicitly allowlisted for plain HTTP."""
    raw = os.environ.get("FF_TRUSTED_ORIGIN_HOSTS", "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def _trusted_intranet_host(host: str) -> bool:
    """True for an address or name that only exists on a trusted network."""
    lowered = host.lower()
    if lowered in _LOOPBACK_HOSTS or lowered in _configured_trusted_hosts():
        return True
    if lowered.endswith(_INTRANET_SUFFIXES):
        return True
    try:
        return ipaddress.ip_address(lowered).is_private
    except ValueError:
        return False


def trusted_origin(value: object) -> str:
    """Normalize one configured universe origin.

    FF-G08: an HTTPS origin is accepted as configured (the operator names the
    host, and TLS authenticates it). Plain HTTP is only a trusted-network
    convenience, so it stays restricted to loopback, private addresses, private
    name suffixes, or a host an operator explicitly allowlisted.
    """
    if not isinstance(value, str):
        raise ValueError("universe_origin must be an origin URL")
    parts = urlsplit(value)
    host = parts.hostname
    if (parts.scheme not in ("http", "https")
            or not host
            or parts.username or parts.password
            or parts.path not in ("", "/")
            or parts.query or parts.fragment):
        raise ValueError("universe_origin must be an HTTP(S) origin URL")
    if parts.scheme == "http":
        if not _trusted_intranet_host(host) or parts.port is None:
            raise ValueError(
                "universe_origin over plain HTTP must be a trusted intranet origin with a port"
            )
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
        universe_origin=trusted_origin(config["universe_origin"]) if "universe_origin" in config else None,
        pinned_rosters=roster_path,
        identity=identity,
        tick_seconds=_positive(limits.get("tick_seconds", base.tick_seconds),
                               "tick_seconds", integer=False),
        metadata_pages=_positive(limits.get("metadata_pages", base.metadata_pages), "metadata_pages"),
        acquisitions=_positive(limits.get("acquisitions", base.acquisitions), "acquisitions"),
        reading_documents=_positive(limits.get("reading_documents", base.reading_documents),
                                    "reading_documents"),
        max_item_attempts=_positive(
            limits.get("max_item_attempts", base.max_item_attempts), "max_item_attempts",
        ),
        retry_cooldown_seconds=_non_negative(
            limits.get("retry_cooldown_seconds", base.retry_cooldown_seconds),
            "retry_cooldown_seconds",
        ),
        lookback_days=_bounded_days(config.get("lookback_days", base.lookback_days), "lookback_days"),
        lookback_days_by_kind=(
            _lookback_days_by_kind(config["lookback_days_by_kind"])
            if "lookback_days_by_kind" in config
            else dict(base.lookback_days_by_kind)
        ),
        overlap_days=_bounded_days(config.get("overlap_days", base.overlap_days), "overlap_days"),
        discovery=_limits(limits.get("discovery", {}), base.discovery),
        acquisition=_limits(limits.get("acquisition", {}), base.acquisition),
        reading=_limits(limits.get("reading", {}), base.reading),
    )
