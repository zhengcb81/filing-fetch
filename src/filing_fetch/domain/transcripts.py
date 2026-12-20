"""Pure transcript identity and provenance across the CWP and ET public contracts."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import CWP_TRANSCRIPT_DOCUMENT_KIND, validate_iso_date
from filing_fetch.transcripts.transcript_reuse_selection import Selection


@dataclass(frozen=True)
class TranscriptScope:
    """The immutable request shared by local query, ET acquisition and CWP import."""

    entity: str
    market: str
    security_id: str
    exchange: str | None
    fiscal_year: int
    fiscal_quarter: int
    as_of_date: str
    provider: str | None

    @classmethod
    def from_request(cls, request: dict[str, Any]) -> TranscriptScope:
        identity = request["identity"]
        return cls(
            entity=identity["canonical_name"],
            market=identity["market"],
            security_id=identity["security_id"],
            exchange=identity.get("exchange"),
            fiscal_year=request["fiscal_year"],
            fiscal_quarter=request["fiscal_quarter"],
            as_of_date=request["as_of_date"],
            provider=request.get("provider"),
        )

    @property
    def fiscal_period(self) -> str:
        return f"Q{self.fiscal_quarter}"

    def source_request(self, *, allow_download: bool = False) -> dict[str, Any]:
        # The reuse scope is source-neutral: ``provider`` stays None unless the
        # caller explicitly constrained it. A deployment default for a new
        # acquisition must never narrow this existing-original lookup.
        return {
            "entity": self.entity,
            "document_kind": CWP_TRANSCRIPT_DOCUMENT_KIND,
            "as_of_date": self.as_of_date,
            "market": self.market,
            "security_id": self.security_id,
            "form_type": None,
            "fiscal_year": self.fiscal_year,
            "fiscal_period": self.fiscal_period,
            "language": None,
            "provider": self.provider,
            "provider_document_id": None,
            "mode": "exact",
            "allow_download": allow_download,
            "schema_version": "1.0",
        }

    def acquisition_request(self, request_id: str) -> dict[str, Any]:
        return {
            "request_id": request_id,
            "provider": self.provider,
            "security_id": self.security_id,
            "exchange": self.exchange,
            "fiscal_year": self.fiscal_year,
            "fiscal_quarter": self.fiscal_quarter,
            "as_of_date": self.as_of_date,
        }


def verified_reuse(
    selection: Selection,
    ref: dict[str, Any],
    scope: TranscriptScope,
) -> dict[str, Any]:
    """Project the local query's owner-verified observation for an exact reuse.

    FF-G01: the exact local query already matched this request's scope and
    returned the owner's ``SourceRef``, which pins the exact bytes by SHA.
    Re-opening those bytes to re-derive the same facts was a second, competing
    verification of one owner's original, so it is gone. The reference is what
    FF hands on: whoever reads the bytes opens this reference through
    company-wiki, which verifies them and refuses a mismatch.
    """
    provider = selection.provider
    if (
        scope.provider is not None
        and provider is not None
        and provider != scope.provider
    ):
        # The explicit constraint is a request condition, not a label: a
        # verified source from another provider cannot satisfy it.
        return {"status": "upstream_error", "reason": "transcript_provider_mismatch",
                "provider_calls": 0}
    published: Any = selection.published_date
    unknown = published is None
    if not unknown:
        try:
            published = validate_iso_date(published, "published_date", code="upstream_error")
        except FilingFetchError:
            return {"status": "upstream_error", "reason": "publication_date_invalid",
                    "as_of_cutoff_verified": False, "provider_calls": 0}
        try:
            cutoff = validate_iso_date(scope.as_of_date, "as_of_date", code="upstream_error")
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


def transcript_publication_date(result: dict[str, Any]) -> str | None:
    """FMP distinguishes its call date from a possibly unknown publication date."""
    return result.get("publication_date", result.get("published_date"))


def import_candidate(result: dict[str, Any], scope: TranscriptScope) -> dict[str, Any]:
    """Project the ET response for CWP's public import request."""
    provider = result.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("ET provider identity is missing")
    provider_document_id = result.get("provider_document_id")
    source_url = result.get("source_url")
    if not isinstance(provider_document_id, str) or not provider_document_id:
        raise ValueError("ET provider document identity is missing")
    if not isinstance(source_url, str) or not source_url.startswith("https://"):
        raise ValueError("ET provider URL is invalid")
    identity = {
        "market": scope.market,
        "security_id": scope.security_id,
        "exchange": scope.exchange,
    }
    return {
        "candidate_id": provider_document_id,
        "provider": provider,
        "provider_document_id": provider_document_id,
        "market": scope.market,
        "entity": scope.entity,
        "title": result.get("title") or provider_document_id,
        "source_url": source_url,
        "document_kind": CWP_TRANSCRIPT_DOCUMENT_KIND,
        "filing_date": transcript_publication_date(result),
        "fiscal_year": scope.fiscal_year,
        "form_type": None,
        "fiscal_period": scope.fiscal_period,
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
