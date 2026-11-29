"""Subprocess transport from filing-fetch to ET and company-wiki."""

from __future__ import annotations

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
from filing_contracts import CWP_TRANSCRIPT_DOCUMENT_KIND, validate_iso_date
from ff_source_ref import validate_source_ref
from transcript_reuse_selection import (
    LocalQueryContractError,
    Selection,
    select_local_outcome,
)


_LOOKUP_SCHEMA = "company-wiki-transcript-import-lookup-request/1"
_IMPORT_SCHEMA = "company-wiki-transcript-import-request/2"
_IMPORT_RESPONSE_SCHEMA = "company-wiki-transcript-import-response/3"
_SOURCE_REQUEST_SCHEMA = "1.0"
# One ceiling for every JSON subprocess this repo spawns; the shared bounded
# transport enforces it DURING read, so no transport buffers an unbounded child.
from ff_process_transport import (  # noqa: E402
    MAX_JSON_OUTPUT_BYTES,
    TransportError,
    run_bounded_json as _run_bounded_json,
)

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
        self._pending: dict[str, Any] | None = None
        self._last_provider_usage: dict[str, Any] = {}

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _source_request(
        self,
        *,
        identity: dict[str, Any],
        fiscal_year: int,
        fiscal_quarter: int,
        as_of_date: str,
        allow_download: bool,
        provider: str | None,
    ) -> dict[str, Any]:
        # The reuse scope is source-neutral: ``provider`` stays None unless the
        # caller explicitly constrained it. The acquisition provider is decided
        # separately (FMP only) and is never written back into this request.
        return {
            "entity": identity["canonical_name"],
            "document_kind": CWP_TRANSCRIPT_DOCUMENT_KIND,
            "as_of_date": as_of_date,
            "market": identity["market"],
            "security_id": identity["security_id"],
            "form_type": None,
            "fiscal_year": fiscal_year,
            "fiscal_period": f"Q{fiscal_quarter}",
            "language": None,
            "provider": provider,
            "provider_document_id": None,
            "mode": "exact",
            "allow_download": allow_download,
            "schema_version": _SOURCE_REQUEST_SCHEMA,
        }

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

    def _et_environment(self) -> tuple[dict[str, str], str | None]:
        return self._tool_settings.environment()


    @staticmethod
    def _creationflags() -> int:
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0

    def _run_json(
        self,
        command: list[str],
        payload: dict[str, Any],
        *,
        cwd: Path,
        env: dict[str, str],
        maximum: int = MAX_JSON_OUTPUT_BYTES,
    ) -> tuple[dict[str, Any], int]:
        self.company_wiki_calls += 1
        stdout, stderr, code = _run_bounded_json(
            command,
            timeout_seconds=self._remaining(),
            input_bytes=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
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

    @staticmethod
    def _manifest_provider(receipt: object) -> str | None:
        """Real provider of the verified bytes; unknown stays unknown, never a default."""
        if not isinstance(receipt, dict):
            return None
        manifest = receipt.get("manifest")
        if not isinstance(manifest, dict):
            return None
        value = manifest.get("provider")
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("company-wiki manifest provider is invalid")
        return value.strip() or None

    @staticmethod
    def _manifest_published_date(
        receipt: object, observed: str | None,
    ) -> object:
        """Current manifest value wins, including an explicit unknown date.

        Legacy readers without a manifest can only supply the observed date;
        the caller still validates that value and recomputes the cutoff.
        """
        if not isinstance(receipt, dict):
            return observed
        manifest = receipt.get("manifest")
        if not isinstance(manifest, dict):
            return observed
        return manifest.get("published_date")

    @staticmethod
    def _manifest_conflicts(receipt: object, expected: dict[str, Any]) -> bool:
        """A verified manifest that contradicts the exact request cannot be reused."""
        if not isinstance(receipt, dict):
            return False
        canonical = None
        if "canonical_identity" in receipt:
            canonical = receipt["canonical_identity"]
            if (not isinstance(canonical, dict)
                    or canonical.get("schema_version") != "source-canonical-identity/1"
                    or any(not isinstance(canonical.get(key), str)
                           or not canonical[key] or canonical[key] != canonical[key].strip()
                           for key in ("market", "security_id"))):
                return True
            # The reader and identify endpoint share CWP's one canonicalizer.
            # FF compares their outputs; it does not implement market padding.
            if any(canonical[key] != expected.get(key) for key in ("market", "security_id")):
                return True
        manifest = receipt.get("manifest")
        if not isinstance(manifest, dict):
            return False

        def text(name: str) -> str | None:
            value = manifest.get(name)
            return value.strip() if isinstance(value, str) and value.strip() else None

        period = text("fiscal_period")
        if period is not None and str(expected.get("fiscal_period") or "").strip():
            if period.casefold() != str(expected["fiscal_period"]).strip().casefold():
                return True
        year = manifest.get("fiscal_year")
        if type(year) is int and expected.get("fiscal_year") is not None:
            if year != expected["fiscal_year"]:
                return True
        market = text("market")
        if market is not None and expected.get("market"):
            if market.casefold() != str(expected["market"]).strip().casefold():
                return True
        security = text("security_id")
        if canonical is None and security is not None and expected.get("security_id"):
            # Identity is owned by company-wiki. In particular, removing zeroes
            # globally would equate distinct US symbols or CN security codes.
            if security.casefold() != str(expected["security_id"]).strip().casefold():
                return True
        return False

    def _verified_lookup(
        self,
        selection: Selection,
        *,
        provider_constraint: str | None,
        expected: dict[str, Any],
    ) -> dict[str, Any]:
        """Reuse one local candidate only after its bytes are read and verified."""
        if selection.source_ref is None:
            return {"status": "upstream_error", "reason": "transcript_lookup_contract"}
        try:
            ref = self._valid_ref(selection.source_ref.to_dict())
        except (FilingFetchError, ValueError):
            return {"status": "upstream_error", "reason": "transcript_lookup_source_ref"}
        receipt = self._verified_open(ref)
        if self._manifest_conflicts(receipt, expected):
            # Verified bytes for another period/security are not this request.
            return {"status": "upstream_error", "reason": "transcript_lookup_identity_mismatch",
                    "provider_calls": 0}
        provider = self._manifest_provider(receipt)
        if (
            provider_constraint is not None
            and provider != provider_constraint
        ):
            # The explicit constraint is a request condition, not a label: a
            # verified source from another provider cannot satisfy it.
            return {"status": "upstream_error", "reason": "transcript_provider_mismatch",
                    "provider_calls": 0}
        published = self._manifest_published_date(receipt, selection.published_date)
        unknown = published is None
        if not unknown:
            try:
                published = validate_iso_date(published, "published_date", code="upstream_error")
            except FilingFetchError:
                return {"status": "upstream_error", "reason": "publication_date_invalid",
                        "as_of_cutoff_verified": False, "provider_calls": 0}
            try:
                cutoff = validate_iso_date(expected.get("as_of_date"), "as_of_date", code="upstream_error")
            except FilingFetchError:
                return {"status": "upstream_error", "reason": "transcript_lookup_contract",
                        "as_of_cutoff_verified": False, "provider_calls": 0}
            if published > cutoff:
                return {"status": "upstream_error", "reason": "publication_after_as_of",
                        "publication_date": published, "as_of_cutoff_verified": False,
                        "provider_calls": 0}
        result: dict[str, Any] = {
            "status": "unknown_publication" if unknown else "found",
            "source_ref": ref,
            "publication_date": published,
            "as_of_cutoff_verified": not unknown,
            "provider_calls": 0,
        }
        if provider is not None:
            result["provider"] = provider
        return result

    def _read_lookup(
        self,
        result: dict[str, Any],
        *,
        provider_constraint: str | None,
        unknown_publication_is_excluded: bool,
        expected: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Read one public query result without inventing a source or a provider."""
        try:
            selection = select_local_outcome(result)
        except LocalQueryContractError:
            return {"status": "upstream_error", "reason": "transcript_lookup_contract"}
        if selection.kind == "missing":
            return None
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
            and unknown_publication_is_excluded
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
        return self._verified_lookup(
            selection,
            provider_constraint=provider_constraint,
            expected=expected,
        )

    def lookup_exact(self, **kwargs: Any) -> dict[str, Any] | None:
        provider = kwargs.get("provider")
        if provider not in (None, "fmp"):
            return {
                "status": "upstream_error",
                "reason": "unsupported_transcript_provider",
                "provider_calls": 0,
            }
        identity = kwargs["identity"]
        source_request = self._source_request(
            identity=identity,
            fiscal_year=kwargs["fiscal_year"],
            fiscal_quarter=kwargs["fiscal_quarter"],
            as_of_date=kwargs["as_of_date"],
            allow_download=False,
            provider=provider,
        )
        expected = {
            "fiscal_year": kwargs["fiscal_year"],
            "fiscal_period": f"Q{kwargs['fiscal_quarter']}",
            "market": identity.get("market"),
            "security_id": identity.get("security_id"),
            "as_of_date": kwargs["as_of_date"],
        }
        # Omitted provider: cross-source local reuse first. Explicit provider:
        # the existing provider-scoped import-dedup envelope.
        result = (
            self._query_local(source_request)
            if provider is None
            else self._query(source_request)
        )
        self._pending = {
            "source_request": source_request,
            "request_id": result.get("request_id"),
            "kwargs": kwargs,
        }
        return self._read_lookup(
            result,
            provider_constraint=provider,
            unknown_publication_is_excluded=provider is None,
            expected=expected,
        )

    def _et_result(
        self, *, request: dict[str, Any], limits: dict[str, Any],
    ) -> dict[str, Any]:
        process = TranscriptProcess(
            tool_location=self._tool_settings.location,
            remaining=self._remaining,
            environment=self._et_environment,
            execute=_run_bounded_json,
        )
        try:
            return process.fetch(request=request, limits=limits)
        finally:
            self._last_provider_usage = process.usage

    def _candidate(
        self, result: dict[str, Any], request: dict[str, Any], company_identity: dict[str, Any]
    ) -> dict[str, Any]:
        provider_document_id = result.get("provider_document_id")
        source_url = result.get("source_url")
        if not isinstance(provider_document_id, str) or not provider_document_id:
            raise ValueError("ET provider document identity is missing")
        if not isinstance(source_url, str) or not source_url.startswith("https://"):
            raise ValueError("ET provider URL is invalid")
        identity = {
            "market": company_identity["market"],
            "security_id": company_identity["security_id"],
            "exchange": company_identity["exchange"],
        }
        return {
            "candidate_id": provider_document_id,
            "provider": "fmp",
            "provider_document_id": provider_document_id,
            "market": company_identity["market"],
            "entity": request["entity"],
            "title": result.get("title") or provider_document_id,
            "source_url": source_url,
            "document_kind": CWP_TRANSCRIPT_DOCUMENT_KIND,
            "filing_date": result.get("publication_date"),
            "fiscal_year": request["fiscal_year"],
            "form_type": None,
            "fiscal_period": request["fiscal_period"],
            "language": result.get("language") if isinstance(result.get("language"), str) else None,
            "amended": False,
            "etag": None,
            "last_modified": None,
            "remote_size": None,
            "adapter_payload_json": json.dumps(
                identity,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
            "schema_version": "1.0",
        }

    def acquire_exact(self, **kwargs: Any) -> dict[str, Any]:
        limits = kwargs.pop("acquisition_limits")
        self._last_provider_usage = {}
        pending = self._pending
        if pending is None or pending.get("kwargs") != kwargs:
            provider = kwargs.get("provider")
            identity = kwargs["identity"]
            source_request = self._source_request(
                identity=identity,
                fiscal_year=kwargs["fiscal_year"],
                fiscal_quarter=kwargs["fiscal_quarter"],
                as_of_date=kwargs["as_of_date"],
                allow_download=False,
                provider=provider,
            )
            query = (
                self._query_local(source_request)
                if provider is None
                else self._query(source_request)
            )
            try:
                selection = select_local_outcome(query)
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
            pending = {
                "source_request": source_request,
                "request_id": query.get("request_id"),
                "kwargs": kwargs,
            }
        request = dict(pending["source_request"])
        request["allow_download"] = True
        identity = kwargs["identity"]
        request.update(
            {
                "entity": identity["canonical_name"],
                "market": identity["market"],
                "security_id": identity["security_id"],
                "as_of_date": kwargs["as_of_date"],
            }
        )
        if not isinstance(pending.get("request_id"), str):
            return {
                "status": "upstream_error",
                "reason": "source_request_id_missing",
                "retryable": False,
                "provider_calls": 0,
            }
        et_request = {
            "request_id": pending["request_id"],
            "security_id": identity["security_id"],
            "exchange": identity["exchange"],
            "fiscal_year": kwargs["fiscal_year"],
            "fiscal_quarter": kwargs["fiscal_quarter"],
            "as_of_date": kwargs["as_of_date"],
        }
        try:
            fetched = self._et_result(request=et_request, limits=limits)
        except subprocess.TimeoutExpired:
            return {
                "status": "provider_unavailable",
                "reason": "provider_deadline",
                "retryable": False,
                "provider_calls": 1,
                **_provider_usage(b"", pending["request_id"]),
            }
        except OSError:
            return {
                "status": "provider_unavailable",
                "reason": "transcript_tool_unavailable",
                "retryable": False,
                "provider_calls": 0,
            }
        if fetched.get("status") != "fetched":
            return fetched
        if fetched.get("request_id") != pending["request_id"]:
            return {
                "status": "upstream_error",
                "reason": "provider_request_id_mismatch",
                "retryable": False,
                "provider_calls": 1,
                **self._last_provider_usage,
            }
        try:
            result = self._import_fetched(fetched, request, identity, {**kwargs, "import_max_original_bytes": limits["max_bytes"]})
        except (TransportError, ValueError, OSError, subprocess.TimeoutExpired):
            result = {
                "status": "upstream_error",
                "reason": "transcript_import_failed",
                "retryable": False,
                "provider_calls": 1,
            }
        # ET has already finished and supplied one measured receipt. Import or
        # verified-open failures cannot erase it or invite another download.
        result.update(self._last_provider_usage)
        return result

    def _import_fetched(
        self, fetched: dict[str, Any], request: dict[str, Any],
        identity: dict[str, Any], kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        candidate = self._candidate(fetched, request, identity)
        envelope = {
            "schema_version": _IMPORT_SCHEMA,
            "source_request": request,
            "candidate": candidate,
            "transcript_result": fetched,
        }
        command = [*command_for(self.wiki_root, "transcript_import"),
            "--max-original-bytes", str(kwargs.get("import_max_original_bytes", 16 * 1024 * 1024)),
            "--max-envelope-bytes", str(18 * kwargs.get("import_max_original_bytes", 16 * 1024 * 1024) + 2 * 1024 * 1024)]
        imported, code = self._run_json(
            command,
            envelope,
            cwd=connection_cwd(self.wiki_root),
            env=self._wiki_env(),
            maximum=18 * kwargs.get("import_max_original_bytes", 16 * 1024 * 1024) + 2 * 1024 * 1024,
        )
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
        provider = self._manifest_provider(receipt)
        if provider is None:
            declared = fetched.get("provider")
            provider = declared if isinstance(declared, str) and declared.strip() else None
        result: dict[str, Any] = {
            "status": "downloaded",
            "source_ref": ref,
            "fiscal_year": kwargs["fiscal_year"],
            "fiscal_quarter": kwargs["fiscal_quarter"],
            "provider_document_id": fetched.get("provider_document_id"),
            "call_date": fetched.get("call_date"),
            "publication_date": fetched.get("publication_date"),
            "as_of_cutoff_verified": fetched.get("as_of_cutoff_verified") is True,
            "provider_calls": fetched.get("provider_calls", 1),
            **self._last_provider_usage,
        }
        if provider is not None:
            result["provider"] = provider
        return result
