"""Configured public CWP commands; only this deployment adapter knows legacy layout."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Mapping

from filing_fetch.transport.ff_feedback_context import owner_child_environment


OPERATIONS = frozenset({
    "catalog", "query", "local_prepare", "open", "transcript_import", "financial_statements",
    "incremental_discover", "incremental_backlog", "incremental_read", "incremental_read_status",
    "incremental_read_resume",
    "t3_workspace", "transcript_view_read", "transcript_view_import",
})
_MODULES = {"catalog": "cli", "query": "source_query_cli", "local_prepare": "local_prepare_cli",
            "open": "source_reader_cli", "transcript_import": "transcript_import_cli",
            "financial_statements": "financial_statements.cli"}
_CATALOG_REQUESTS = {
    "incremental_discover": "discover-incremental",
    "incremental_backlog": "incremental-backlog",
    "incremental_read": "read-incremental",
    "incremental_read_status": "read-incremental-status",
}


@dataclass(frozen=True)
class WikiConnection:
    workdir: Path
    commands: Mapping[str, tuple[str, ...]]
    acquisition_config: Path | None = None

    def __post_init__(self):
        directory = self.workdir.resolve(strict=True)
        if not directory.is_dir():
            raise ValueError("connection cwd must be a directory")
        if not isinstance(self.commands, Mapping):
            raise TypeError("connection commands must be a mapping")
        commands = {}
        for operation, command in self.commands.items():
            if operation not in OPERATIONS or not isinstance(command, (tuple, list)) or not command:
                raise ValueError("invalid connection operation/command")
            if any(not isinstance(arg, str) or not arg.strip() for arg in command):
                raise ValueError("invalid connection command argument")
            commands[operation] = tuple(command)
        object.__setattr__(self, "workdir", directory)
        object.__setattr__(self, "commands", MappingProxyType(commands))


def _checkout_source(root: Path) -> Path | None:
    for source in (root / "src", root):
        if (source / "company_wiki" / "source_catalog").is_dir():
            return source
    return None


def legacy_handle_root(endpoint: Path | WikiConnection) -> Path:
    """Base for path-bearing replies, independent of the process work directory."""
    return endpoint.workdir if isinstance(endpoint, WikiConnection) else endpoint


def connection_cwd(endpoint: Path | WikiConnection) -> Path:
    if isinstance(endpoint, WikiConnection):
        return endpoint.workdir
    return _checkout_source(endpoint) or endpoint


def _incremental_args(operation: str, acquisition_config: Path | None = None) -> list[str]:
    command = [_CATALOG_REQUESTS[operation], "--request-stdin"]
    if operation == "incremental_discover" and acquisition_config is not None:
        command.extend(("--acquisition-config", str(acquisition_config)))
    return command


def command_for(endpoint: Path | WikiConnection, operation: str) -> list[str]:
    if operation not in OPERATIONS:
        raise ValueError("unknown connection operation")
    if isinstance(endpoint, WikiConnection):
        if operation in endpoint.commands:
            return list(endpoint.commands[operation])
        if operation in _CATALOG_REQUESTS and "catalog" in endpoint.commands:
            return [*endpoint.commands["catalog"], *_incremental_args(operation, endpoint.acquisition_config)]
        raise ValueError("connection operation is not configured: " + operation)
    if operation in {"t3_workspace", "incremental_read_resume", "transcript_view_read", "transcript_view_import"}:
        raise ValueError(f"{operation} requires an explicit owner connection")
    module = "cli" if operation in _CATALOG_REQUESTS else _MODULES[operation]
    # A checkout owns its imports. A data root keeps the selected Python install.
    import_mode = "-E" if _checkout_source(endpoint) is not None else "-P"
    command = [sys.executable, import_mode, "-B", "-X", "utf8", "-m", "company_wiki.source_catalog." + module]
    if operation in {"transcript_import", "financial_statements"}:
        return [*command, "--wiki-root", str(endpoint)]
    command.extend(["--config", str(endpoint / "config/source_catalog.yaml")])
    if operation in _CATALOG_REQUESTS:
        command.extend(_incremental_args(operation))
    return command


def acquisition_arguments(endpoint: Path | WikiConnection) -> list[str]:
    path = endpoint.acquisition_config if isinstance(endpoint, WikiConnection) else endpoint / "config/source_acquisition.yaml"
    return ["--allow-download", *(["--acquisition-config", str(path)] if path is not None else [])]


def connection_environment(endpoint: Path | WikiConnection) -> dict[str, str]:
    environment = owner_child_environment()
    environment["PYTHONUTF8"] = "1"
    if isinstance(endpoint, Path) and _checkout_source(endpoint) is not None:
        environment.pop("PYTHONPATH", None)
    return environment

WikiEndpoint = Path | WikiConnection
