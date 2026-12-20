"""Selected-capture read protocol for the ET transport.

``EarningsTranscriptsTransport`` used to own both the acquisition handshake and
the "read one already-published capture back" protocol, which is a different
question: acquisition asks the owner for new bytes, while a selected-view read
must prove that the bytes already stored under one projection are the bytes the
caller asked for.  Keeping both in one 550-line module made the read protocol
invisible in review, so it lives here as a mixin the transport composes.

The mixin is deliberately *not* a collaborator object: the concrete transport
binds ``_run_json``/``_wiki_env`` per instance and tests replace them per
instance, so the read protocol has to resolve them on ``self`` at call time.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any, Protocol

from filing_fetch.transport.ff_company_wiki_connection import WikiEndpoint, command_for, connection_cwd
from filing_fetch.transcripts.ff_et_configuration import TranscriptToolSettings
from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.transport.ff_process_transport import TransportError
from filing_fetch.domain.transcript_view import (
    TranscriptViewRequest,
    valid_view_coordinate,
    verified_view,
)
from filing_fetch.domain.transcripts import TranscriptScope

_VIEW_READ_SCHEMA = "company-wiki-transcript-view-read/1"
_VIEW_LOOKUP_REQUEST = "company-wiki-transcript-view-lookup-request/1"
_VIEW_LOOKUP_RESPONSE = "company-wiki-transcript-view-lookup-response/1"


class ViewReadHost(Protocol):
    """The surface the concrete transport supplies to the read protocol.

    The first four members come from ``EarningsTranscriptsTransport``; the
    remaining four are the read protocol itself, which this mixin implements.
    Declaring all of them in one place is what lets the mixin resolve every
    other member through ``self`` without a runtime abstract base class.
    """

    wiki_root: WikiEndpoint
    _tool_settings: TranscriptToolSettings

    def _run_json(
        self,
        command: list[str],
        payload: dict[str, Any] | None,
        *,
        cwd: Path,
        env: dict[str, str],
        maximum: int = ...,
    ) -> tuple[dict[str, Any], int]: ...

    def _wiki_env(self) -> dict[str, str]: ...

    def _locate_selected_view(
        self, scope: TranscriptScope, wanted: TranscriptViewRequest,
    ) -> dict[str, Any] | None: ...

    def _read_selected_view(
        self, scope: TranscriptScope, wanted: TranscriptViewRequest,
    ) -> dict[str, Any]: ...

    def _project_view(
        self, view: Any, scope: TranscriptScope, wanted: TranscriptViewRequest,
        parent: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def _view_unavailable(
        self, reason: str, *, pending: bool = False,
    ) -> dict[str, Any]: ...

    def _selected_tool_available(self) -> bool: ...


class TranscriptViewReadMixin:
    """Read the selected capture through the public CWP view protocol."""

    def _locate_selected_view(
        self: ViewReadHost, scope: TranscriptScope, wanted: TranscriptViewRequest,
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

    def _read_selected_view(
        self: ViewReadHost, scope: TranscriptScope, wanted: TranscriptViewRequest,
    ) -> dict[str, Any]:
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

    def _selected_tool_available(self: ViewReadHost) -> bool:
        try:
            command_for(self.wiki_root, "transcript_view_import")
        except ValueError:
            return False
        return self._tool_settings.selected_location[0] is not None
