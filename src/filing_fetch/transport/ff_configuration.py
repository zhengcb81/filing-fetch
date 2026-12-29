"""One bounded configuration/path implementation for FF runtime and diagnostics.

Connection roots remain explicit absolute paths. Optional ET/key locations may
be relative to their selected config. This module only resolves locations;
credential bytes and source policy belong to their existing responsible layers.
"""

from __future__ import annotations

from pathlib import Path

from filing_fetch.transport.ff_deployment_files import expand_config_path as expand_config_path
from filing_fetch.transport.ff_deployment_files import read_json_object as read_json_object
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import COMPANY_WIKI_CONFIG_SCHEMA_VERSION
from filing_fetch.domain.settings import COMPANY_WIKI_ROOT_ENV, env_company_wiki_root
from filing_fetch.transport.ff_company_wiki_connection import WikiConnection, WikiEndpoint


def load_env_company_wiki_root(*, skill_root: Path | None) -> Path | None:
    """Resolve and validate ``FF_COMPANY_WIKI_ROOT`` when explicitly set in env."""
    raw = env_company_wiki_root()
    if raw is None:
        return None
    expanded = expand_config_path(
        raw,
        field=COMPANY_WIKI_ROOT_ENV,
        skill_root=skill_root,
        absolute=True,
    )
    return validate_company_wiki_root(expanded)

def validate_company_wiki_root(root: Path) -> Path:
    if not isinstance(root, Path):
        raise TypeError("company_wiki_root must be pathlib.Path")
    try:
        resolved = root.expanduser().resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise FilingFetchError(
            f"configured company_wiki_root does not exist: {root}", code="config_error"
        ) from exc
    if not resolved.is_dir():
        raise FilingFetchError(
            "configured company_wiki_root must be a directory", code="config_error"
        )
    return resolved


def load_connection_root(config_path: Path, *, skill_root: Path | None) -> WikiEndpoint:
    payload = read_json_object(config_path)
    et_fields = {
        "fmp_api_key_file",
        "earnings_transcripts_tool",
        "earnings_transcripts_selected_tool",
        "transcript_provider",
    }
    for field in (et_fields - {"earnings_transcripts_selected_tool"}) & set(payload):
        value = payload[field]
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise FilingFetchError(
                f"company-wiki config {field} must be non-empty trimmed text", code="config_error"
            )
    if "connection" in payload:
        allowed = {"schema_version", "connection"} | et_fields
        if set(payload) - allowed or payload.get("schema_version") != COMPANY_WIKI_CONFIG_SCHEMA_VERSION:
            raise FilingFetchError("invalid connection configuration", code="config_error")
        connection = payload["connection"]
        if not isinstance(connection, dict) or set(connection) - {"cwd", "commands", "acquisition_config"}:
            raise FilingFetchError("invalid connection fields", code="config_error")
        cwd = expand_config_path(connection.get("cwd", str(config_path.resolve().parent)),
            field="connection cwd", skill_root=skill_root, config_path=config_path)
        acquisition = connection.get("acquisition_config")
        try:
            return WikiConnection(cwd, connection.get("commands", {}),
                expand_config_path(acquisition, field="acquisition config", skill_root=skill_root,
                    config_path=config_path) if acquisition is not None else None)
        except (TypeError, ValueError, OSError) as exc:
            raise FilingFetchError("invalid configured connection", code="config_error") from exc
    required = {"schema_version", "company_wiki_root"}
    optional = et_fields
    if not required <= set(payload) or not set(payload) <= required | optional:
        raise FilingFetchError(
            "company-wiki config must contain schema_version/company_wiki_root and only optional "
            "fmp_api_key_file/earnings_transcripts_tool/transcript_provider "
            "(no independent allowed_handle_roots)",
            code="config_error",
        )
    if payload["schema_version"] != COMPANY_WIKI_CONFIG_SCHEMA_VERSION:
        raise FilingFetchError(
            f"company-wiki config schema_version must be {COMPANY_WIKI_CONFIG_SCHEMA_VERSION}",
            code="config_error",
        )
    return validate_company_wiki_root(
        expand_config_path(
            payload["company_wiki_root"],
            field="company-wiki config company_wiki_root",
            skill_root=skill_root,
            absolute=True,
        )
    )
