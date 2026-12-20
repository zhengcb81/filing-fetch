"""Check physical files when an explicitly legacy CWP handle is supplied."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Sequence

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.domain.filing_protocol import validate_iso_date
from filing_fetch.domain.filing_resolution import FILING_HANDLE_FIELDS


def _policy_document_hash(policy_snapshot: dict[str, Any]) -> str:
    """ZR-405: the canonical hash of the policy DOCUMENT — the
    ``policy_hash`` envelope key is excluded from the hashed bytes so the
    wiki's export payload (document + hash) verifies itself."""
    canonical_document = {
        key: value for key, value in policy_snapshot.items() if key != "policy_hash"
    }
    payload = json.dumps(canonical_document, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_handle(
    handle: dict[str, Any],
    request: dict[str, Any],
    wiki_root: Path,
    allowed_roots: Sequence[Path] | None = None,
    policy_snapshot: dict[str, Any] | None = None,
    expected_policy_hash: str | None = None,
) -> None:
    """Deep-validate a capture-ready handle returned by company-wiki.

    FC-501: containment is verified against the RootPolicySnapshot from
    company-wiki — a handle's canonical_path must live under a root the
    snapshot marks ``reusable_for_filing``, and the snapshot's hash must
    match the pinned ``expected_policy_hash``.  The legacy
    ``allowed_roots`` allowance is DEPRECATED (kept only for N/N-1
    compat); a policy snapshot, when supplied, takes precedence and no
    independent allowlist is consulted.
    """
    missing = FILING_HANDLE_FIELDS - set(handle)
    if missing:
        raise FilingFetchError(
            f"handle missing required field(s): {', '.join(sorted(missing))}", code="upstream_error"
        )
    request_id = handle.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or request_id != request_id.strip()
    ):
        raise FilingFetchError(
            "handle request_id must be non-empty trimmed text", code="upstream_error"
        )
    if handle.get("capture_ready") is not True:
        raise FilingFetchError("handle capture_ready is not True", code="upstream_error")
    canonical = Path(handle["canonical_path"])
    if not canonical.is_absolute():
        canonical = wiki_root / canonical
    try:
        canonical.resolve(strict=False)
    except (OSError, ValueError) as exc:
        raise FilingFetchError(
            f"handle canonical_path is invalid: {canonical}", code="upstream_error"
        ) from exc
    if policy_snapshot is not None:
        # FC-501: policy snapshot is the single containment source.
        if expected_policy_hash is None:
            raise FilingFetchError(
                "policy_snapshot supplied without expected_policy_hash",
                code="upstream_error",
            )
        # ZR-405: the canonical hash is computed over the policy DOCUMENT —
        # the ``policy_hash`` key itself is envelope metadata (like the
        # canonical_hash discipline in uc receipts) and must not be part of
        # the hashed bytes.  The wiki policy-export payload carries both
        # the document and its hash; consumers verify document==hash.
        actual = _policy_document_hash(policy_snapshot)
        if actual != expected_policy_hash:
            raise FilingFetchError(
                f"policy snapshot hash mismatch: {actual[:12]}... != "
                f"{expected_policy_hash[:12]}...",
                code="upstream_error",
            )

        def _expand_path_ref(ref: str) -> Path:
            expanded = re.sub(
                r"\$\{PROJECT_ROOT\}",
                lambda _match: str(wiki_root).replace("\\", "/"),
                ref,
            )
            path = Path(expanded).expanduser()
            if not path.is_absolute():
                path = wiki_root / path
            return path.resolve(strict=False)

        allowance = tuple(
            _expand_path_ref(str(root.get("path_ref", "")))
            for root in policy_snapshot.get("roots", [])
            if root.get("reusable_for_filing") is True
        )
    elif allowed_roots is None:
        allowance = ((wiki_root / "companies").resolve(),)
    else:
        allowance = tuple(Path(item).resolve() for item in allowed_roots)
    resolved = canonical.resolve()
    if not any(
        str(resolved) == str(root) or str(resolved).startswith(str(root) + os.sep)
        for root in allowance
    ):
        raise FilingFetchError(
            "handle canonical_path is outside the policy snapshot's reusable roots",
            code="upstream_error",
        )
    digest = handle.get("snapshot_sha256", "")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise FilingFetchError(
            "handle snapshot_sha256 is not a valid lowercase SHA-256", code="upstream_error"
        )
    url = handle.get("https_url", "")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise FilingFetchError("handle https_url must use HTTPS", code="upstream_error")
    if not canonical.is_file():
        raise FilingFetchError("handle canonical_path is not a regular file", code="upstream_error")
    size = handle.get("byte_size")
    if isinstance(size, bool) or not isinstance(size, int) or size != canonical.stat().st_size:
        raise FilingFetchError(
            "handle byte_size does not match the canonical file", code="upstream_error"
        )
    content = canonical.read_bytes()
    content_digest = hashlib.sha256(content).hexdigest()
    if content_digest != digest:
        raise FilingFetchError(
            "handle snapshot_sha256 does not match the canonical file bytes", code="upstream_error"
        )
    published = handle.get("published_date", "")
    published = validate_iso_date(published, "handle published_date", code="upstream_error")
    as_of = request.get("as_of_date", "")
    if isinstance(as_of, str) and as_of and published > as_of:
        raise FilingFetchError(
            "handle published_date is after the request as_of_date", code="upstream_error"
        )
