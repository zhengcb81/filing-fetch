"""Configured public CWP commands; only this deployment adapter knows legacy layout."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Mapping

from ff_runtime_feedback import owner_child_environment


OPERATIONS = frozenset({
    "catalog", "query", "local_prepare", "open", "transcript_import", "financial_statements",
    "incremental_discover", "incremental_backlog", "incremental_read", "incremental_read_status",
    "t3_workspace",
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
    inherit_pythonpath: bool = True
    legacy_data_root: Path | None = None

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


def bind_catalog_root(endpoint: Path) -> WikiConnection:
    """Resolve the legacy configured root once at the deployment boundary."""
    root = endpoint.resolve(strict=True)
    source = root / "src"
    checkout = (source / "company_wiki").is_dir()
    # A checkout runs its own module from its source directory. A data-only
    # root uses the CWP package installed for the selected interpreter.
    cwd = source if checkout else root
    executable = (sys.executable, "-B", "-X", "utf8", "-E" if checkout else "-I")
    commands: dict[str, tuple[str, ...]] = {}
    for name, module in _MODULES.items():
        prefix = (*executable, "-m", "company_wiki.source_catalog." + module)
        if name in {"transcript_import", "financial_statements"}:
            commands[name] = (*prefix, "--wiki-root", str(root))
        else:
            commands[name] = (*prefix, "--config", str(root / "config/source_catalog.yaml"))
    for operation in _CATALOG_REQUESTS:
        commands[operation] = (*commands["catalog"], *_incremental_args(operation))
    return WikiConnection(
        cwd, commands, root / "config/source_acquisition.yaml",
        inherit_pythonpath=False, legacy_data_root=root,
    )


def connection_cwd(endpoint: Path | WikiConnection) -> Path:
    return endpoint.workdir if isinstance(endpoint, WikiConnection) else bind_catalog_root(endpoint).workdir


def legacy_handle_root(endpoint: Path | WikiConnection) -> Path:
    """Base for legacy path-bearing replies, separate from the CLI launch directory."""
    if isinstance(endpoint, Path):
        return endpoint
    return endpoint.legacy_data_root or endpoint.workdir


def _incremental_args(operation: str, acquisition_config: Path | None = None) -> list[str]:
    command = [_CATALOG_REQUESTS[operation], "--request-stdin"]
    if operation == "incremental_discover" and acquisition_config is not None:
        command.extend(("--acquisition-config", str(acquisition_config)))
    return command


def command_for(endpoint: Path | WikiConnection, operation: str) -> list[str]:
    if operation not in OPERATIONS:
        raise ValueError("unknown connection operation")
    if isinstance(endpoint, Path):
        if operation == "t3_workspace":
            raise ValueError("t3_workspace requires an explicit owner connection")
        endpoint = bind_catalog_root(endpoint)
    if operation in endpoint.commands:
        return list(endpoint.commands[operation])
    if operation in _CATALOG_REQUESTS and "catalog" in endpoint.commands:
        return [*endpoint.commands["catalog"], *_incremental_args(operation, endpoint.acquisition_config)]
    raise ValueError("connection operation is not configured: " + operation)


def acquisition_arguments(endpoint: Path | WikiConnection) -> list[str]:
    path = endpoint.acquisition_config if isinstance(endpoint, WikiConnection) else endpoint / "config/source_acquisition.yaml"
    return ["--allow-download", *(["--acquisition-config", str(path)] if path is not None else [])]


def connection_environment(endpoint: Path | WikiConnection) -> dict[str, str]:
    environment = owner_child_environment()
    environment["PYTHONUTF8"] = "1"
    if isinstance(endpoint, Path) or not endpoint.inherit_pythonpath:
        environment.pop("PYTHONPATH", None)
    return environment

WikiEndpoint = Path | WikiConnection
