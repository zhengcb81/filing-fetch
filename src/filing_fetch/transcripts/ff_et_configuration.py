"""Configuration and credential scope for a selected earnings-call tool."""

from __future__ import annotations

import os
from functools import cached_property
from pathlib import Path
from typing import Any

from filing_fetch.transport.ff_deployment_files import expand_config_path, read_json_object
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_request import validate_companion_provider
from filing_fetch.domain.settings import (
    TRANSCRIPT_TOOL_ENV,
    env_transcript_tool,
)
from filing_fetch.transport.ff_owner_paths import config_owner_base
from filing_fetch.transport.ff_runtime_feedback import owner_child_environment


class TranscriptToolSettings:
    """Resolve one acquisition's tool and credential input only when needed."""

    def __init__(
        self, *, tool: Path | None, config_path: Path | None, fmp_api_key_file: Path | None,
    ) -> None:
        self._explicit_tool: Path | None = tool
        self._env_tool_raw: str | None = None
        if tool is None:
            raw = env_transcript_tool()
            if raw is not None:
                if TRANSCRIPT_TOOL_ENV in os.environ:
                    self._env_tool_raw = raw
                else:
                    self._explicit_tool = Path(raw)
        self.config_path = config_path
        self.fmp_api_key_file = fmp_api_key_file
        self._launch_config_cache: tuple[Path, dict[str, Any]] | None = None

    @cached_property
    def location(self) -> tuple[Path | None, str]:
        explicit = self._explicit_tool
        try:
            if explicit is not None:
                raw_explicit = str(explicit)
                if "${" in raw_explicit:
                    path = self._launch_path(raw_explicit).resolve(strict=True)
                else:
                    path = explicit.expanduser().resolve(strict=True)
            elif self._env_tool_raw is not None:
                path = self._launch_path(self._env_tool_raw).resolve(strict=True)
            elif self.config_path is not None:
                launch_config = self._selected_launch_config()
                if "earnings_transcripts_tool" not in launch_config:
                    return None, "transcript_tool_not_configured"
                path = self._launch_path(launch_config["earnings_transcripts_tool"]).resolve(strict=True)
            else:
                return None, "transcript_tool_not_configured"
            if path.is_file():
                return path, "transcript_tool_unavailable"
        except ValueError:
            return None, "transcript_tool_config_invalid"
        except (OSError, RuntimeError):
            return None, "transcript_tool_unavailable"
        return None, "transcript_tool_unavailable"

    @cached_property
    def selected_location(self) -> tuple[Path | None, str]:
        """An explicitly wired ET accepting the opt-in selected-record protocol."""
        reason = "transcript_selection_tool_unavailable"
        try:
            path = self._selected_launch_config().get("earnings_transcripts_selected_tool")
            if path is not None:
                tool = self._launch_path(path).resolve(strict=True)
                if tool.is_file():
                    return tool, reason
        except (OSError, RuntimeError, ValueError):
            pass
        return None, reason

    def _selected_launch_config(self) -> dict[str, Any]:
        """One bounded configuration snapshot per selected file and transport."""
        if self.config_path is None:
            return {}
        try:
            selected = self.config_path.expanduser().resolve(strict=True)
            if self._launch_config_cache and self._launch_config_cache[0] == selected:
                return self._launch_config_cache[1]
            config = read_json_object(selected, label="ET launch config")
        except (OSError, ValueError, FilingFetchError) as error:
            raise ValueError("provider_credentials_config_invalid") from error
        self._launch_config_cache = selected, config
        return config

    def _launch_path(self, value: object) -> Path:
        try:
            return expand_config_path(value, field="ET launch path",
                skill_root=config_owner_base(self.config_path), config_path=self.config_path)
        except (FilingFetchError, OSError, ValueError) as error:
            raise ValueError("provider_credentials_config_invalid") from error

    def _credential_file(self) -> Path | None:
        """Explicit source wins; otherwise reuse the selected config's known file."""
        if self.fmp_api_key_file is not None:
            return self.fmp_api_key_file
        if "FMP_API_KEY_FILE" in os.environ:
            value = os.environ["FMP_API_KEY_FILE"]
            if not value.strip():
                raise ValueError("provider_credentials_file_unavailable")
            return Path(value)
        if "FMP_API_KEY" in os.environ or self.config_path is None:
            return None
        config = self._selected_launch_config()
        if "fmp_api_key_file" in config:
            configured = config["fmp_api_key_file"]
            if not isinstance(configured, str) or not configured.strip():
                raise ValueError("provider_credentials_file_unavailable")
            return self._launch_path(configured)
        # Reuse the user's existing known source; no recursive/key-pattern scan.
        known = self.config_path.expanduser().resolve(strict=True).parent / "FMP_API_KEY.txt"
        return known if known.exists() else None

    def acquisition_provider(self, requested: str | None) -> str:
        if requested is not None:
            return requested
        provider = self._selected_launch_config().get("transcript_provider", "fmp")
        if not isinstance(provider, str):
            raise ValueError("transcript_provider_config_invalid")
        try:
            validate_companion_provider(provider)
        except FilingFetchError as exc:
            raise ValueError("transcript_provider_config_invalid") from exc
        return provider

    def environment(self, provider: str = "fmp") -> tuple[dict[str, str], str | None]:
        env = owner_child_environment()
        env.pop("FMP_API_KEY_FILE", None)
        if provider != "fmp":
            env.pop("FMP_API_KEY", None)
            return env, None
        credential_file = self._credential_file()
        if credential_file is not None:
            try:
                with credential_file.open("rb") as stream:
                    raw = stream.read(4097)
            except OSError as error:
                raise ValueError("provider_credentials_file_unavailable") from error
            if len(raw) > 4096:
                raise ValueError("provider_credentials_file_invalid")
            try:
                value = raw.decode("utf-8-sig").strip()
            except UnicodeError as error:
                raise ValueError("provider_credentials_file_invalid") from error
            if not value:
                raise ValueError("provider_credentials_file_empty")
            if any(not 33 <= ord(char) <= 126 for char in value):
                raise ValueError("provider_credentials_file_invalid")
            env["FMP_API_KEY"] = value
        key = env.get("FMP_API_KEY")
        return env, key.strip() if key and key.strip() else None
