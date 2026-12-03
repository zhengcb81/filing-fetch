"""Subprocess transport from filing-fetch to ET and company-wiki."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any

from ff_et_configuration import TranscriptToolSettings
from ff_et_process import TranscriptProcess, parse_provider_usage as _provider_usage
from ff_company_wiki_connection import WikiEndpoint, command_for, connection_cwd, connection_environment
from ff_errors import FilingFetchError
from ff_source_ref import validate_source_ref
from filing_fetch.domain.transcript_view import TranscriptViewRequest, valid_view_coordinate, verified_view
from filing_fetch.domain.transcripts import (
    TranscriptScope, import_candidate, manifest_provider, transcript_publication_date, verified_reuse,
)
from transcript_reuse_selection import (
    LocalQueryContractError,
    Selection,
    select_local_outcome,
)


_LOOKUP_SCHEMA = "company-wiki-transcript-import-lookup-request/1"
_IMPORT_SCHEMA = "company-wiki-transcript-import-request/2"
_IMPORT_RESPONSE_SCHEMA = "company-wiki-transcript-import-response/3"
_SELECTED_IMPORT_SCHEMA = "company-wiki-transcript-import-response/4"
_VIEW_READ_SCHEMA = "company-wiki-transcript-view-read/1"
_VIEW_LOOKUP_REQUEST = "company-wiki-transcript-view-lookup-request/1"
_VIEW_LOOKUP_RESPONSE = "company-wiki-transcript-view-lookup-response/1"
# One ceiling for every JSON subprocess this repo spawns; the shared bounded
# transport enforces it DURING read, so no transport buffers an unbounded child.
from ff_process_transport import (  # noqa: E402
    MAX_JSON_OUTPUT_BYTES,
    TransportError,
    run_bounded_json as _run_bounded_json,
)

@dataclass(frozen=True)
class _LocalMiss:
    scope: TranscriptScope
    request_id: str | None
    view: TranscriptViewRequest | None = None


class EarningsTranscriptsTransport:
    """Call the configured ET tool, then let CWP own and verify original bytes."""

    def __init__(
        self,
        *,
        wiki_root: WikiEndpoint,
        transcript_tool: Path | None = None,
        config_path: Path | None = None,
        fmp_api_key_file: Path | None = None,
        deadline: float,
    ) -> None:
        self.wiki_root = wiki_root
        self._tool_settings = TranscriptToolSettings(
            tool=transcript_tool, config_path=config_path, fmp_api_key_file=fmp_api_key_file,
        )
        self.deadline = deadline
        self.company_wiki_calls = 0
        self._pending: _LocalMiss | None = None
        self._last_provider_usage: dict[str, Any] = {}

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _wiki_env(self) -> dict[str, str]:
        env = connection_environment(self.wiki_root)
        env.pop("FMP_API_KEY", None)
        env.pop("FMP_API_KEY_FILE", None)
        return env

    @property
    def config_path(self) -> Path | None:
        return self._tool_settings.config_path

    @config_path.setter
    def config_path(self, value: Path | None) -> None:
        self._tool_settings.config_path = value

    @property
    def fmp_api_key_file(self) -> Path | None:
        return self._tool_settings.fmp_api_key_file

    @fmp_api_key_file.setter
    def fmp_api_key_file(self, value: Path | None) -> None:
        self._tool_settings.fmp_api_key_file = value

    @property
    def transcript_tool(self) -> Path | None:
        """The selected acquisition tool, if explicitly inspected or used."""
        return self._tool_settings.location[0]

    def _et_environment(self, provider: str = "fmp") -> tuple[dict[str, str], str | None]:
        return self._tool_settings.environment(provider)


    @staticmethod
    def _creationflags() -> int:
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0

    def _run_json(
        self,
        command: list[str],
        payload: dict[str, Any] | None,
        *,
        cwd: Path,
        env: dict[str, str],
        maximum: int = MAX_JSON_OUTPUT_BYTES,
    ) -> tuple[dict[str, Any], int]:
        self.company_wiki_calls += 1
        stdout, stderr, code = _run_bounded_json(
            command,
            timeout_seconds=self._remaining(),
            input_bytes=(None if payload is None else
                         json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
            cwd=str(cwd),
            env=env,
            stdout_cap_bytes=maximum,
            allow_nonzero_exit=True,
        )
        try:
            result = json.loads(stdout.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("child output was not bounded UTF-8 JSON") from exc
        if not isinstance(result, dict):
            raise ValueError("child JSON result was not an object")
        if code != 0:
            _ = stderr  # bounded; classification stays the caller's job
        return result, code

    def _run_source_query(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One bounded call to the public local source-query CLI."""
        command = command_for(self.wiki_root, "query")
        result, code = self._run_json(
            command,
            payload,
            cwd=connection_cwd(self.wiki_root),
            env=self._wiki_env(),
        )
        if result.get("schema_version") != "2.0":
            raise ValueError("company-wiki source query schema is unsupported")
        if code not in (0, 2):
            raise ValueError("company-wiki source query failed")
        return result

    def _query(self, source_request: dict[str, Any]) -> dict[str, Any]:
        """Provider-scoped duplicate-suppression lookup through its own envelope.

        This entry exists for the explicit-provider import-dedup path and keeps
        requiring a concrete provider; it is not a cross-source query.
        """
        return self._run_source_query(
            {"schema_version": _LOOKUP_SCHEMA, "source_request": source_request}
        )

    def _query_local(self, source_request: dict[str, Any]) -> dict[str, Any]:
        """Source-neutral exact local query: a plain ``SourceRequest`` object.

        The CLI constructs ``SourceRequest`` directly and calls
        ``SourceVersionReader.query_local``; no lookup envelope is wrapped.
        """
        return self._run_source_query(dict(source_request))

    @staticmethod
    def _valid_ref(value: object) -> dict[str, Any]:
        """Use the same logical reference contract as filing result serialization."""
        try:
            return validate_source_ref(value)
        except FilingFetchError as exc:
            raise ValueError(str(exc)) from exc

    def _verified_open(self, ref: dict[str, Any]) -> dict[str, Any]:
        """Read verified bytes; return the public receipt that names their source."""
        command = [
            *command_for(self.wiki_root, "open"),
            "--document-id",
            ref["document_id"],
            "--source-id",
            ref["source_id"],
            "--content-sha256",
            ref["content_sha256"],
            "--purpose",
            "preview",
            "--include-canonical-identity",
        ]
        self.company_wiki_calls += 1
        stdout, stderr, code = _run_bounded_json(
            command,
            timeout_seconds=self._remaining(),
            input_bytes=None,
            # The source reference already names its exact bytes. Metadata
            # receipts scale independently; no generic fixed-size veto applies.
            stdout_cap_bytes=ref["byte_size"],
            stderr_cap_bytes=None,
            cwd=str(connection_cwd(self.wiki_root)),
            env=self._wiki_env(),
        )
        if code != 0 or len(stdout) != ref["byte_size"]:
            raise ValueError("company-wiki verified open failed")
        if hashlib.sha256(stdout).hexdigest() != ref["content_sha256"]:
            raise ValueError("company-wiki verified bytes do not match SourceRef")
        try:
            receipt = json.loads(stderr.decode("utf-8", errors="strict"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("company-wiki verified-open receipt is invalid") from exc
        expected = {
            "status": "ok",
            "document_id": ref["document_id"],
            "source_id": ref["source_id"],
            "content_sha256": ref["content_sha256"],
            "byte_size": ref["byte_size"],
        }
        if not isinstance(receipt, dict) or any(
            receipt.get(key) != value for key, value in expected.items()
        ):
            raise ValueError("company-wiki verified-open receipt mismatches SourceRef")
        manifest = receipt.get("manifest")
        if manifest is not None and not isinstance(manifest, dict):
            raise ValueError("company-wiki verified-open manifest is invalid")
        return receipt

    def _verified_lookup(self, selection: Selection, scope: TranscriptScope) -> dict[str, Any]:
        if selection.source_ref is None:
            return {"status": "upstream_error", "reason": "transcript_lookup_contract"}
        try:
            ref = self._valid_ref(selection.source_ref.to_dict())
        except (FilingFetchError, ValueError):
            return {"status": "upstream_error", "reason": "transcript_lookup_source_ref"}
        return verified_reuse(selection, self._verified_open(ref), ref, scope)

    def _read_lookup(
        self,
        selection: Selection,
        scope: TranscriptScope,
    ) -> dict[str, Any]:
        """Project a known local observation without inventing a source or provider."""
        if selection.kind == "status":
            return {
                "status": (
                    selection.provider_status
                    if selection.provider_status in {"ambiguous", "blocked", "unavailable"}
                    else "upstream_error"
                ),
                "reason": selection.reason or "transcript_lookup_unavailable",
            }
        if selection.kind == "gap":
            return {
                "status": "upstream_error",
                "reason": selection.reason or "transcript_lookup_unavailable",
                "provider_calls": 0,
                **selection.exclusions(),
            }
        if (
            selection.kind == "unknown_publication"
            and scope.provider is None
            and selection.qualification is not None
            and selection.source_ref is not None
        ):
            try:
                ref = self._valid_ref(selection.source_ref.to_dict())
            except (FilingFetchError, ValueError):
                return {"status": "upstream_error", "reason": "transcript_lookup_source_ref"}
            # A query observation, not a byte proof: no reader call, so no GET.
            return {
                "status": "unknown_publication",
                "source_ref": ref,
                "publication_date": None,
                "as_of_cutoff_verified": False,
                "qualification": selection.qualification,
                "provider_calls": 0,
            }
        return self._verified_lookup(selection, scope)

    def _observe(self, scope: TranscriptScope) -> tuple[Selection, str | None]:
        request = scope.source_request()
        # Omitted provider queries cross-source reuse. An explicit provider uses
        # the existing provider-scoped import-dedup envelope.
        query = self._query_local(request) if scope.provider is None else self._query(request)
        selection = select_local_outcome(query)
        request_id = query.get("request_id")
        return selection, request_id if isinstance(request_id, str) else None


    def _locate_selected_view(
        self, scope: TranscriptScope, wanted: TranscriptViewRequest,
    ) -> dict[str, Any] | None:
        """Only the persisted owner scope can prove absence of a selected capture."""
        try:
            command = command_for(self.wiki_root, "transcript_view_read")
        except ValueError:
            return self._view_unavailable("transcript_view_read_unavailable", pending=True)
        payload = {"schema_version": _VIEW_LOOKUP_REQUEST, "source_request": scope.source_request(),
                   "exchange": scope.exchange, "record_key": wanted.record_key}
        try:
            observed, code = self._run_json(
                [*command, "--lookup-view"], payload,
                cwd=connection_cwd(self.wiki_root), env=self._wiki_env(),
            )
        except (TransportError, ValueError, OSError, subprocess.TimeoutExpired):
            return self._view_unavailable("transcript_view_lookup_failed")
        if code != 0 or observed.get("schema_version") != _VIEW_LOOKUP_RESPONSE:
            return self._view_unavailable("transcript_view_lookup_failed")
        status = observed.get("status")
        if status == "not_found":
            return None
        projection = observed.get("projection_id")
        if status == "found" and valid_view_coordinate("projection_id", projection):
            return self._read_selected_view(scope, TranscriptViewRequest(projection, wanted.record_key))
        reasons = {"pending": "transcript_view_publication_pending", "ambiguous": "transcript_view_ambiguous",
                   "scope_present": "transcript_view_id_needed_for_local_parent"}
        reason = reasons.get(status, "transcript_view_lookup_failed") if isinstance(status, str) else "transcript_view_lookup_failed"
        return self._view_unavailable(reason, pending=True)

    @staticmethod
    def _project_view(
        view: Any, scope: TranscriptScope, wanted: TranscriptViewRequest,
        parent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return verified_view(
            view, wanted=wanted, listing={"entity": scope.entity, "market": scope.market,
                                          "security_id": scope.security_id, "provider": scope.provider,
                                          "exchange": scope.exchange.upper() if scope.exchange else None},
            year=scope.fiscal_year, quarter=scope.fiscal_quarter,
            as_of_date=scope.as_of_date, expected_parent=parent,
        )

    @staticmethod
    def _view_unavailable(reason: str, *, pending: bool = False) -> dict[str, Any]:
        return {"status": "contract_pending" if pending else "upstream_error", "reason": reason,
                "retryable": False, "provider_calls": 0, "provider_started": False,
                "provider_requests": 0, "provider_response_bytes": 0, "provider_usage_complete": True}

    def _read_selected_view(self, scope: TranscriptScope, wanted: TranscriptViewRequest) -> dict[str, Any]:
        try:
            command = command_for(self.wiki_root, "transcript_view_read")
        except ValueError:
            return self._view_unavailable("transcript_view_read_unavailable", pending=True)
        try:
            assert wanted.projection_id is not None
            result, code = self._run_json(
                [*command, "--read-view", wanted.projection_id, "--reference-only"],
                None, cwd=connection_cwd(self.wiki_root), env=self._wiki_env(),
            )
            views = result.get("views")
            if (code != 0 or result.get("schema_version") != _VIEW_READ_SCHEMA
                or result.get("status") != "read" or not isinstance(views, list) or len(views) != 1
                or not isinstance(views[0], dict)):
                return self._view_unavailable("transcript_view_read_failed")
            view = views[0].get("view")
            if isinstance(view, dict) and view.get("schema_version") == "fmp-transcript-view/1":
                return self._view_unavailable("transcript_view_listing_unverified")
            return self._project_view(view, scope, wanted)
        except (TransportError, FilingFetchError, TypeError, ValueError, OSError, subprocess.TimeoutExpired):
            return self._view_unavailable("transcript_view_read_failed")

    def _selected_tool_available(self) -> bool:
        try:
            command_for(self.wiki_root, "transcript_view_import")
        except ValueError:
            return False
        return self._tool_settings.selected_location[0] is not None

    def lookup_exact(self, **kwargs: Any) -> dict[str, Any] | None:
        self._pending = None
        scope = TranscriptScope.from_request(kwargs)
        view = kwargs.get("transcript_view")
        if view is not None:
            if view.projection_id is not None:
                return self._read_selected_view(scope, view)
            located = self._locate_selected_view(scope, view)
            if located is not None:
                return located
        try:
            selection, request_id = self._observe(scope)
        except LocalQueryContractError:
            return {"status": "upstream_error", "reason": "transcript_lookup_contract"}
        if selection.kind == "missing":
            self._pending = _LocalMiss(scope, request_id, view)
            return None
        if view is not None:
            return self._view_unavailable("transcript_view_id_needed_for_local_parent", pending=True)
        return self._read_lookup(selection, scope)

    def _et_result(
        self, *, request: dict[str, Any], limits: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            provider = self._tool_settings.acquisition_provider(request.get("provider"))
        except (OSError, ValueError):
            return {"status": "provider_unavailable", "reason": "transcript_provider_config_invalid",
                    "provider_calls": 0, "provider_started": False, "provider_requests": 0,
                    "provider_response_bytes": 0, "provider_usage_complete": True}
        process = TranscriptProcess(
            tool_location=(self._tool_settings.selected_location
                           if "selected_record_key" in request else self._tool_settings.location),
            remaining=self._remaining,
            environment=lambda: self._et_environment(provider),
            execute=_run_bounded_json,
        )
        try:
            return process.fetch(request={**request, "provider": provider}, limits=limits)
        finally:
            self._last_provider_usage = process.usage

    def acquire_exact(self, **kwargs: Any) -> dict[str, Any]:
        limits = kwargs.pop("acquisition_limits")
        self._last_provider_usage = {}
        pending = self._pending
        self._pending = None
        scope = TranscriptScope.from_request(kwargs)
        view: TranscriptViewRequest | None = kwargs.get("transcript_view")
        if view is not None and (view.projection_id is not None or not self._selected_tool_available()):
            return self._view_unavailable("transcript_selection_tool_unavailable", pending=True)
        if pending is not None and pending.scope == scope and pending.view == view:
            request_id = pending.request_id
        else:
            if view is not None:
                located = self._locate_selected_view(scope, view)
                if located is not None:
                    return {**located, "status": "upstream_error", "reason": "transcript_lookup_changed"}
            try:
                selection, request_id = self._observe(scope)
            except LocalQueryContractError:
                return {
                    "status": "upstream_error",
                    "reason": "transcript_lookup_contract",
                    "retryable": False,
                    "provider_calls": 0,
                }
            if selection.kind != "missing":
                # A concurrent write, an as-of-restricted local observation or an
                # ambiguous catalog is a change of answer, never a download
                # trigger; the bytes are deliberately not opened again here.
                changed_answer: dict[str, Any] = {
                    "status": "upstream_error",
                    "reason": "transcript_lookup_changed",
                    "retryable": False,
                    "provider_calls": 0,
                }
                # Keep the pathless local duplicate-suppression evidence that
                # turned the answer into a named gap instead of a download.
                if selection.qualification is not None:
                    changed_answer["qualification"] = selection.qualification
                changed_answer.update(selection.exclusions())
                return changed_answer
        if request_id is None:
            return {
                "status": "upstream_error",
                "reason": "source_request_id_missing",
                "retryable": False,
                "provider_calls": 0,
            }
        et_request = scope.acquisition_request(request_id)
        if view is not None:
            et_request["selected_record_key"] = view.record_key
        try:
            fetched = self._et_result(request=et_request, limits=limits)
        except subprocess.TimeoutExpired:
            return {
                "status": "provider_outcome_unknown" if view is not None else "provider_unavailable",
                "reason": "provider_deadline",
                "retryable": False,
                "provider_calls": 1,
                **_provider_usage(b"", request_id),
            }
        except OSError:
            return {
                "status": "provider_unavailable",
                "reason": "transcript_tool_unavailable",
                "retryable": False,
                "provider_calls": 0,
            }
        if view is not None:
            if fetched.get("status") != "fetched":
                if fetched.get("provider_calls") == 1 and fetched.get("provider_usage_complete") is not True:
                    fetched.update(status="provider_outcome_unknown", retryable=False)
                return fetched
            count = self._last_provider_usage.get("provider_requests")
            self._last_provider_usage["provider_started"] = count > 0 if type(count) is int else None
            record = fetched.get("selected_record")
            if not isinstance(record, dict) or record.get("key") != view.record_key or fetched.get("provider") != "fmp":
                return {"status": "selection_unresolved", "reason": "provider_selection_not_confirmed",
                        "retryable": False, "provider_calls": 1, **self._last_provider_usage}
        elif fetched.get("status") != "fetched":
            return fetched
        if fetched.get("request_id") != request_id:
            return {
                "status": "upstream_error",
                "reason": "provider_request_id_mismatch",
                "retryable": False,
                "provider_calls": 1,
                **self._last_provider_usage,
            }
        try:
            result = self._import_fetched(fetched, scope, max_original_bytes=limits["max_bytes"], view=view)
        except (TransportError, FilingFetchError, ValueError, OSError, subprocess.TimeoutExpired):
            result = {
                "status": "upstream_error",
                "reason": "transcript_view_publish_unconfirmed" if view is not None else "transcript_import_failed",
                "retryable": False,
                "provider_calls": 1,
            }
        # ET has already finished and supplied one measured receipt. Import or
        # verified-open failures cannot erase it or invite another download.
        result.update(self._last_provider_usage)
        return result

    def _import_fetched(
        self,
        fetched: dict[str, Any],
        scope: TranscriptScope,
        *,
        max_original_bytes: int,
        view: TranscriptViewRequest | None = None,
    ) -> dict[str, Any]:
        candidate = import_candidate(fetched, scope)
        max_envelope_bytes = 18 * max_original_bytes + 2 * 1024 * 1024
        envelope = {
            "schema_version": _IMPORT_SCHEMA,
            "source_request": scope.source_request(allow_download=True),
            "candidate": candidate,
            "transcript_result": fetched,
        }
        operation = "transcript_view_import" if view is not None else "transcript_import"
        command = [*command_for(self.wiki_root, operation),
            "--max-original-bytes", str(max_original_bytes),
            "--max-envelope-bytes", str(max_envelope_bytes)]
        imported, code = self._run_json(
            command,
            envelope,
            cwd=connection_cwd(self.wiki_root),
            env=self._wiki_env(),
            maximum=max_envelope_bytes,
        )
        if view is not None:
            if (code != 0 or imported.get("schema_version") != _SELECTED_IMPORT_SCHEMA
                or imported.get("status") != "imported" or imported.get("request_id") != fetched.get("request_id")):
                raise ValueError("selected view publication is unconfirmed")
            ref = self._valid_ref(imported.get("source_ref"))
            if ref["content_sha256"] != fetched.get("provider_payload_sha256"):
                raise ValueError("selected view parent SHA differs")
            return {**self._project_view(imported.get("selected_view"), scope, view, ref),
                    "status": "downloaded", "provider_calls": fetched.get("provider_calls", 1),
                    "provider_document_id": fetched.get("provider_document_id")}
        if code != 0 or imported.get("schema_version") != _IMPORT_RESPONSE_SCHEMA:
            return {
                "status": "upstream_error",
                "reason": "transcript_import_failed",
                "retryable": False,
                "provider_calls": 1,
            }
        if imported.get("status") != "imported":
            return {
                "status": "upstream_error",
                "reason": "transcript_import_rejected",
                "retryable": False,
                "provider_calls": 1,
            }
        ref = self._valid_ref(imported.get("source_ref"))
        if ref["content_sha256"] != fetched.get("provider_payload_sha256"):
            return {
                "status": "upstream_error",
                "reason": "transcript_import_hash_mismatch",
                "retryable": False,
                "provider_calls": 1,
            }
        receipt = self._verified_open(ref)
        # The verified manifest names the committed provenance. Only when it
        # does not is the tool result's own declaration used, and that is still
        # a CWP-validated fact rather than a request default: the import
        # contract requires tool_result.provider == candidate.provider, and FF
        # builds the candidate from this same fetched result. If neither
        # exists the provider stays unknown (the key is omitted).
        provider = manifest_provider(receipt)
        if provider is None:
            declared = fetched.get("provider")
            provider = declared if isinstance(declared, str) and declared.strip() else None
        result: dict[str, Any] = {
            "status": "downloaded",
            "source_ref": ref,
            "fiscal_year": scope.fiscal_year,
            "fiscal_quarter": scope.fiscal_quarter,
            "provider_document_id": fetched.get("provider_document_id"),
            "call_date": fetched.get("call_date"),
            "publication_date": transcript_publication_date(fetched),
            # A successful CWP original import verifies the HTML contract's published_date.
            # The FMP contract expresses a separate, potentially unknown cutoff verdict.
            "as_of_cutoff_verified": fetched.get(
                "as_of_cutoff_verified", "publication_date" not in fetched and bool(fetched.get("published_date"))
            ) is True,
            "provider_calls": fetched.get("provider_calls", 1),
            **self._last_provider_usage,
        }
        if provider is not None:
            result["provider"] = provider
        return result
