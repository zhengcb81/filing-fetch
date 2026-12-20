"""filing-fetch contracts: identify -> resolve (reuse) / ensure (download)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess
import sys
import time
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from pytest import MonkeyPatch


SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT / "tests"))

from filing_fetch.jobs.fetch_filing import FilingFetchError, load_company_wiki_root, main, resolve_filing  # noqa: E402
from filing_fetch.adapters.transport import _classify_wiki_error, _run_company_wiki_json  # noqa: E402
from filing_fetch.adapters.catalog_wire import source_arguments  # noqa: E402
from filing_fetch.domain.requests import has_acquisition_identity  # noqa: E402
from filing_fetch.domain.filing_request import validate_request  # noqa: E402
from filing_fetch.domain.resolutions import resolution_trace  # noqa: E402
from filing_fetch.adapters.catalog import run_source_query  # noqa: E402
from support import bounded_response, bounded_side_effect, patch_filing_clock  # noqa: E402


class FilingFetchTests(unittest.TestCase):
    @staticmethod
    def _wiki_root(parent: Path, name: str) -> Path:
        root = parent / name
        config = root / "config"
        config.mkdir(parents=True)
        (config / "source_catalog.yaml").write_text("schema_version: '1.0'\n", encoding="utf-8")
        (config / "source_acquisition.yaml").write_text("schema_version: '1.1'\n", encoding="utf-8")
        return root

    @staticmethod
    def _request() -> dict:
        return {
            "schema_version": "1.1",
            "company_query": "AMD",
            "market": "US",
            "document_kind": "annual_report",
            "fiscal_year": 2025,
            "as_of_date": "2026-07-18",
        }

    def _handle(self, root: Path) -> dict:
        companies = root / "companies"
        companies.mkdir(exist_ok=True)
        source = companies / "report.pdf"
        source.write_bytes(b"%PDF-1.7\nrevenue source bytes")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        return {
            "request_id": "urn:company-wiki:source-request:sha256:" + "1" * 64,
            "document_id": "urn:company-wiki:document:sha256:" + digest,
            "source_id": "urn:company-wiki:source:sha256:" + digest,
            "title": "ACME 2025 Annual Report",
            "published_date": "2026-03-20",
            "https_url": "https://www.sec.gov/Archives/edgar/data/1/report.htm",
            "canonical_location_id": "urn:company-wiki:location:sha256:" + "2" * 64,
            "canonical_path": str(source),
            "snapshot_sha256": digest,
            "retrieved_at": "2026-07-18T12:00:00Z",
            "provider": "sec",
            "provider_document_id": "0000000001-26-000001",
            "collector_name": "dayu-sec",
            "collector_version": "1.0.0",
            "byte_size": source.stat().st_size,
            "mime_type": "application/pdf",
            "capture_ready": True,
        }

    @staticmethod
    def _identity_response() -> dict:
        return {
            "schema_version": "1.0",
            "query": "Advanced Micro Device",
            "normalized_query": "advancedmicrodevice",
            "market_hint": "US",
            "exchange_hint": None,
            "status": "resolved",
            "reason": "unique strong fuzzy match",
            "resolved": {
                "canonical_name": "Advanced Micro Devices, Inc.",
                "market": "US",
                "exchange": "NASDAQ",
                "ticker": "AMD",
                "security_id": "AMD",
                "match_basis": "strong_fuzzy",
                "matched_value": "Advanced Micro Devices",
                "score": 0.97,
                "verified": True,
                "active": True,
                "source_name": "SEC company tickers + Nasdaq symbol directory",
                "source_url": "https://www.sec.gov/files/company_tickers.json",
                "source_record_id": "urn:company-wiki:security:US:AMD",
                "identifiers": {"cik": "0000002488"},
            },
            "candidates": [],
        }

    def test_default_config_resolves_an_existing_company_wiki_root(self) -> None:
        # Exercise the shipped token expansion without relying on the host lake.
        with TemporaryDirectory() as temporary:
            expected = Path(temporary).resolve() / "Projects" / "company-wiki"
            expected.mkdir(parents=True)
            with MonkeyPatch.context() as environment:
                environment.setenv("USERPROFILE", temporary)
                self.assertEqual(load_company_wiki_root(), expected)


    def test_editing_config_moves_root_without_code_changes(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first = self._wiki_root(parent, "wiki-one")
            second = self._wiki_root(parent, "wiki-two")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(first)}),
                encoding="utf-8",
            )
            self.assertTrue(load_company_wiki_root(config_path=config_path).samefile(first))

            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(second)}),
                encoding="utf-8",
            )
            self.assertTrue(load_company_wiki_root(config_path=config_path).samefile(second))

    def test_relative_company_wiki_root_is_rejected(self) -> None:
        # FC-1202: a relative root resolved against the config file's parent
        # directory is implicit location — only absolute roots are valid.
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            self._wiki_root(parent, "wiki-one")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": "wiki-one"}),
                encoding="utf-8",
            )
            with self.assertRaises(FilingFetchError) as ctx:
                load_company_wiki_root(config_path=config_path)
        self.assertEqual(ctx.exception.code, "config_error")
        self.assertIn("absolute", str(ctx.exception))

    def test_resolve_uses_configured_root_when_root_is_omitted(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "moved-company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "company_wiki_root": str(root),
                    }
                ),
                encoding="utf-8",
            )
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:1",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                handle = resolve_filing(
                    request=self._request(),
                    config_path=config_path,
                )

            self.assertEqual(run.call_count, 2)
            source_command = run.call_args_list[1].args[0]
            self.assertTrue(Path(run.call_args_list[1].kwargs["cwd"]).samefile(root))
            supplied_config = Path(source_command[source_command.index("--config") + 1])
            self.assertTrue(supplied_config.samefile(root / "config" / "source_catalog.yaml"))
            self.assertEqual(handle["request_id"], source_response["request_id"])

    def test_company_query_is_identified_before_read_only_resolve(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            request = {
                "schema_version": "1.1",
                "company_query": "Advanced Micro Device",
                "market": "US",
                "document_kind": "annual_report",
                "fiscal_year": 2025,
                "as_of_date": "2026-07-18",
            }
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:query",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(self._identity_response()),
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(source_response),
                    stderr="",
                ),
            ]

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                handle = resolve_filing(
                    request=request,
                    company_wiki_root=root,
                )

            self.assertEqual(run.call_count, 2)
            identify_command = run.call_args_list[0].args[0]
            resolve_command = run.call_args_list[1].args[0]
            self.assertEqual(
                identify_command[identify_command.index("--query") + 1],
                "Advanced Micro Device",
            )
            self.assertIn("--market", identify_command)
            self.assertIn("resolve", resolve_command)
            self.assertEqual(
                resolve_command[resolve_command.index("--entity") + 1],
                "Advanced Micro Devices, Inc.",
            )
            self.assertEqual(resolve_command[resolve_command.index("--security-id") + 1], "AMD")
            self.assertNotIn("Advanced Micro Device", resolve_command)
            self.assertEqual(handle["company_identity"]["security_id"], "AMD")

    def test_cross_market_source_uses_verified_issuer_scope_and_preserves_period(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            issuer_link_id = "issuer-link-v1:" + "a" * 64
            us = {
                **self._identity_response()["resolved"],
                "canonical_name": "Alibaba Group Holding Limited",
                "market": "US", "exchange": "NYSE", "ticker": "BABA",
                "security_id": "BABA", "source_record_id": "0001577552",
                "issuer_link_id": issuer_link_id,
                "identifiers": {"cik": "0001577552"},
            }
            hk_common = {
                **us,
                "market": "HK", "exchange": "HKEX", "source_name": "hkex",
                "source_url": "https://www1.hkexnews.hk/ncms/script/eds/activestock_sehk_c.json",
                "identifiers": {}, "match_basis": "issuer_link_exact",
            }
            hk_candidates = [
                {**hk_common, "ticker": ticker, "security_id": security_id,
                 "source_record_id": source_record_id}
                for ticker, security_id, source_record_id in (
                    ("09988", "09988", "7353"), ("89988", "89988", "7353-rmb"),
                )
            ]
            identity_us = {
                "schema_version": "1.1", "status": "resolved", "reason": "exact",
                "resolved": us, "candidates": [us],
            }
            identity_hk = {
                "schema_version": "1.1", "status": "ambiguous",
                "reason": "multiple_linked_exact_market_listings",
                "resolved": None, "candidates": hk_candidates,
            }
            completed = [
                subprocess.CompletedProcess(args=[], returncode=0,
                                            stdout=json.dumps(identity_us), stderr=""),
                subprocess.CompletedProcess(args=[], returncode=0,
                                            stdout=json.dumps(identity_hk), stderr=""),
            ]
            request = {
                "schema_version": "2.0", "company_query": "BABA", "market": "US",
                "source_market": "HK", "document_kind": "annual_report",
                "fiscal_year": 2025, "fiscal_period": "FY", "mode": "exact",
                "filing_intent": "reuse_only", "as_of_date": "2026-11-10",
            }

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch(
                    "filing_fetch.usecases.resolve._source_query_candidate",
                    side_effect=lambda **kwargs: kwargs["normalized_request"],
                ) as source_query:
                    resolved = resolve_filing(
                        request=request, company_wiki_root=root, source_ref_v2=True,
                    )

            self.assertEqual(run.call_count, 2)
            identify_hk = run.call_args_list[1].args[0]
            self.assertIn("--query", identify_hk)
            self.assertEqual(identify_hk[identify_hk.index("--query") + 1], "BABA")
            self.assertEqual(identify_hk[identify_hk.index("--market") + 1], "HK")
            source_request = source_query.call_args.kwargs["normalized_request"]
            self.assertEqual(source_request["market"], "HK")
            self.assertEqual(source_request["entity"], "Alibaba Group Holding Limited")
            self.assertNotIn("security_id", source_request)
            self.assertEqual(source_request["identity_scope"], "issuer")
            self.assertEqual(source_request["issuer_link_id"], issuer_link_id)
            self.assertEqual(source_request["fiscal_year"], 2025)
            self.assertEqual(source_request["fiscal_period"], "FY")
            self.assertEqual(resolved, source_request)

    def test_cross_market_fetch_if_missing_uses_public_ensure_and_reuses(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            issuer_link_id = "issuer-link-v1:" + "b" * 64
            identity_us = {
                **self._identity_response()["resolved"],
                "canonical_name": "Bilibili Inc.",
                "market": "US",
                "exchange": "NASDAQ",
                "ticker": "BILI",
                "security_id": "BILI",
                "match_basis": "ticker_exact",
                "matched_value": "BILI",
                "source_record_id": "urn:company-wiki:security:US:BILI",
                "issuer_link_id": issuer_link_id,
            }
            identity_hk = {
                **identity_us,
                "market": "HK",
                "exchange": "HKEX",
                "ticker": "09626",
                "security_id": "09626",
                "match_basis": "issuer_link_exact",
                "matched_value": "09626",
                "source_name": "hkex",
                "source_url": "https://www1.hkexnews.hk/ncms/script/eds/activestock_sehk_c.json",
                "source_record_id": "urn:company-wiki:security:HK:09626",
            }
            identity_payloads = {
                "US": {
                    "schema_version": "1.1", "status": "resolved", "reason": "exact_listing",
                    "resolved": identity_us, "candidates": [identity_us],
                },
                "HK": {
                    "schema_version": "1.1", "status": "resolved", "reason": "verified_issuer_link",
                    "resolved": identity_hk, "candidates": [identity_hk],
                },
            }

            digest = hashlib.sha256(b"offline HKEX annual report bytes").hexdigest()
            document_id = "urn:company-wiki:document:sha256:" + digest
            source_id = "urn:company-wiki:source:sha256:" + digest
            source_ref = {
                "schema_version": "2.0",
                "document_id": document_id,
                "source_id": source_id,
                "content_sha256": digest,
                "byte_size": len(b"offline HKEX annual report bytes"),
                "mime_type": "application/pdf",
            }
            candidate = {
                "source_ref": source_ref,
                "document_id": document_id,
                "source_id": source_id,
                "title": "Bilibili 2022 Annual Report",
                "document_kind": "annual_report",
                "fiscal_year": 2022,
                "fiscal_period": "FY",
                "period_end": "2022-12-31",
                "form_type": "annual_report",
                "market": "HK",
                "security_id": "09626",
                "issuer_link_id": issuer_link_id,
                "published_date": "2023-04-27",
                "https_url": "https://www1.hkexnews.hk/example/09626-2022",
                "snapshot_sha256": digest,
                "byte_size": len(b"offline HKEX annual report bytes"),
                "mime_type": "application/pdf",
                "retrieved_at": "2026-11-10T00:00:00Z",
                "provider": "hkex",
                "provider_document_id": "hkex-09626-2022-annual-report",
                "collector_name": "offline-fake-provider",
                "collector_version": "1.0.0",
                "capture_ready": True,
            }

            def operation(outcome: str, download_events: int, suffix: str) -> dict:
                return {
                    "operation_schema_version": "1.0",
                    "operation": "ensure",
                    "status": "completed",
                    "request_id": "urn:company-wiki:source-request:" + suffix,
                    "outcome": outcome,
                    "download_events": download_events,
                    "policy_hash": "c" * 64,
                    "source_ref": source_ref,
                    "candidate": candidate,
                    "gap_plan": None,
                }

            ensure_commands: list[list[str]] = []
            provider_fetches = 0

            def fake_public_cwp(argv: list[str], **kwargs: object) -> tuple[bytes, bytes, int]:
                nonlocal provider_fetches
                if "identify" in argv:
                    market = argv[argv.index("--market") + 1]
                    return json.dumps(identity_payloads[market]).encode("utf-8"), b"", 0
                if "ensure" in argv:
                    ensure_commands.append(list(argv))
                    if len(ensure_commands) == 1:
                        provider_fetches += 1
                        payload = operation("downloaded_new", 1, "first-import")
                    else:
                        payload = operation("reused_existing", 0, "idempotent-retry")
                    return json.dumps(payload).encode("utf-8"), b"", 0
                raise AssertionError(f"unexpected company-wiki public command: {argv!r}")

            request = {
                "schema_version": "2.0",
                "company_query": "BILI",
                "market": "US",
                "source_market": "HK",
                "document_kind": "annual_report",
                "form_type": "annual_report",
                "fiscal_year": 2022,
                "fiscal_period": "FY",
                "mode": "exact",
                "filing_intent": "fetch_if_missing",
                "as_of_date": "2026-11-10",
                "acquisition_limits": {
                    "max_bytes": 1_000_000,
                    "timeout_seconds": 30,
                    "max_cost_usd": "0.00",
                },
            }
            first_stats = {"calls": 0, "downloads": 0}
            second_stats = {"calls": 0, "downloads": 0}

            with patch("filing_fetch.adapters.transport._run_bounded_json", side_effect=fake_public_cwp):
                first = resolve_filing(
                    request=request, company_wiki_root=root, source_ref_v2=True, stats=first_stats,
                )
                second = resolve_filing(
                    request=request, company_wiki_root=root, source_ref_v2=True, stats=second_stats,
                )

            self.assertEqual(len(ensure_commands), 2)
            for command in ensure_commands:
                self.assertIn("--source-ref-v2", command)
                self.assertIn("--allow-download", command)
                self.assertEqual(command[command.index("--market") + 1], "HK")
                self.assertEqual(command[command.index("--security-id") + 1], "09626")
                self.assertEqual(command[command.index("--identity-scope") + 1], "listing")
                self.assertEqual(command[command.index("--issuer-link-id") + 1], issuer_link_id)
                self.assertEqual(command[command.index("--fiscal-year") + 1], "2022")
                self.assertEqual(command[command.index("--fiscal-period") + 1], "FY")
                self.assertEqual(command[command.index("--form-type") + 1], "annual_report")

            self.assertEqual(provider_fetches, 1)
            self.assertEqual(first["market"], "HK")
            self.assertEqual(first["security_id"], "09626")
            self.assertEqual(first["fiscal_year"], 2022)
            self.assertEqual(first["fiscal_period"], "FY")
            self.assertEqual(first["issuer_link_id"], issuer_link_id)
            self.assertEqual(first["operation_receipt"]["outcome"], "downloaded_new")
            self.assertEqual(first_stats["downloads"], 1)
            self.assertEqual(second["operation_receipt"]["outcome"], "reused_existing")
            self.assertEqual(second_stats["downloads"], 0)

    def test_cross_market_issuer_ensure_preserves_target_market_ambiguity(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            issuer_link_id = "issuer-link-v1:" + "a" * 64
            us = {
                **self._identity_response()["resolved"],
                "canonical_name": "Alibaba Group Holding Limited",
                "market": "US", "exchange": "NYSE", "ticker": "BABA",
                "security_id": "BABA", "match_basis": "ticker_exact",
                "matched_value": "BABA", "source_record_id": "0001577552",
                "issuer_link_id": issuer_link_id,
            }
            hk_common = {
                **us,
                "market": "HK", "exchange": "HKEX", "source_name": "hkex",
                "source_url": "https://www1.hkexnews.hk/ncms/script/eds/activestock_sehk_c.json",
                "match_basis": "issuer_link_exact", "matched_value": "BABA",
                "identifiers": {},
            }
            hk_candidates = [
                {**hk_common, "ticker": ticker, "security_id": security_id,
                 "source_record_id": record_id}
                for ticker, security_id, record_id in (
                    ("09988", "09988", "7353"), ("89988", "89988", "7353-rmb"),
                )
            ]
            identity_payloads = [
                {"schema_version": "1.1", "status": "resolved", "reason": "exact",
                 "resolved": us, "candidates": [us]},
                {"schema_version": "1.1", "status": "ambiguous",
                 "reason": "multiple_linked_exact_market_listings",
                 "resolved": None, "candidates": hk_candidates},
                {"operation_schema_version": "1.0", "operation": "ensure",
                 "status": "ambiguous", "request_id": "urn:request:ambiguous", "outcome": None,
                 "download_events": 0, "policy_hash": None, "source_ref": None,
                 "candidate": None, "gap_plan": None},
            ]
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(payload), stderr="",
                )
                for payload in identity_payloads
            ]
            request = {
                "schema_version": "2.0", "company_query": "BABA", "market": "US",
                "source_market": "HK", "document_kind": "annual_report",
                "fiscal_year": 2025, "fiscal_period": "FY", "mode": "exact",
                "filing_intent": "fetch_if_missing", "as_of_date": "2026-11-10",
                "acquisition_limits": {
                    "max_bytes": 1_000_000, "timeout_seconds": 30, "max_cost_usd": "0.00",
                },
            }
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=request, company_wiki_root=root, source_ref_v2=True)

            self.assertEqual(ctx.exception.code, "ambiguous")
            self.assertEqual(run.call_count, 3)
            ensure_command = run.call_args_list[2].args[0]
            self.assertIn("--identity-scope", ensure_command)
            self.assertEqual(ensure_command[ensure_command.index("--identity-scope") + 1], "issuer")
            self.assertEqual(ensure_command[ensure_command.index("--issuer-link-id") + 1], issuer_link_id)
            self.assertEqual(ensure_command[ensure_command.index("--market") + 1], "HK")
            self.assertNotIn("--security-id", ensure_command)
            self.assertEqual(ensure_command[ensure_command.index("--fiscal-year") + 1], "2025")
            self.assertEqual(ensure_command[ensure_command.index("--fiscal-period") + 1], "FY")

    def test_cross_market_query_uses_versioned_issuer_scope_contract(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            link_id = "issuer-link-v1:" + "a" * 64
            request = {
                "entity": "Alibaba Group Holding Limited", "market": "HK",
                "identity_scope": "issuer", "issuer_link_id": link_id,
                "document_kind": "annual_report", "fiscal_year": 2025,
                "fiscal_period": "FY", "as_of_date": "2026-11-10",
            }
            response = (b'{"schema_version":"2.0","status":"found"}', b"", 0)
            with patch("filing_fetch.adapters.transport._run_bounded_json", return_value=response) as run:
                payload = run_source_query(
                    root=root, normalized_request=request,
                    deadline=time.monotonic() + 30, stats={"calls": 0},
                )
            sent = json.loads(run.call_args.kwargs["input_bytes"].decode("utf-8"))
            self.assertEqual(payload["status"], "found")
            self.assertEqual(sent["schema_version"], "1.1")
            self.assertEqual(sent["identity_scope"], "issuer")
            self.assertEqual(sent["issuer_link_id"], link_id)
            self.assertEqual(sent["market"], "HK")
            self.assertEqual(sent["fiscal_year"], 2025)
            self.assertEqual(sent["fiscal_period"], "FY")
            self.assertFalse(sent["allow_download"])
            argv = source_arguments(request)
            self.assertEqual(argv[argv.index("--identity-scope") + 1], "issuer")
            self.assertEqual(argv[argv.index("--issuer-link-id") + 1], link_id)
            self.assertTrue(has_acquisition_identity(request))
            self.assertFalse(has_acquisition_identity({"market": "HK"}))

    def test_cross_market_source_rejects_candidates_from_different_issuers(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            us = {
                **self._identity_response()["resolved"],
                "canonical_name": "Alibaba Group Holding Limited",
                "ticker": "BABA", "security_id": "BABA", "issuer_link_id": "issuer-link-v1:" + "a" * 64,
            }
            hk = {
                **us, "market": "HK", "exchange": "HKEX", "ticker": "09988",
                "security_id": "09988", "source_name": "hkex", "source_record_id": "7353",
                "source_url": "https://www1.hkexnews.hk/ncms/script/eds/activestock_sehk_c.json",
                "identifiers": {}, "match_basis": "issuer_link_exact",
                "issuer_link_id": "issuer-link-v1:" + "b" * 64,
            }
            responses = [
                {"schema_version": "1.1", "status": "resolved", "reason": "exact",
                 "resolved": us, "candidates": [us]},
                {"schema_version": "1.1", "status": "ambiguous", "reason": "ambiguous",
                 "resolved": None, "candidates": [hk]},
            ]
            completed = [
                subprocess.CompletedProcess(args=[], returncode=0,
                                            stdout=json.dumps(item), stderr="")
                for item in responses
            ]
            request = {
                "schema_version": "2.0", "company_query": "BABA", "market": "US",
                "source_market": "HK", "document_kind": "annual_report",
                "fiscal_year": 2025, "mode": "exact", "filing_intent": "reuse_only",
                "as_of_date": "2026-11-10",
            }
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch("filing_fetch.usecases.resolve._source_query_candidate") as source_query:
                    with self.assertRaises(FilingFetchError) as ctx:
                        resolve_filing(
                            request=request, company_wiki_root=root, source_ref_v2=True,
                        )
            self.assertEqual(ctx.exception.code, "identity_error")
            self.assertEqual(ctx.exception.stage, "source_identify")
            self.assertEqual(run.call_count, 2)
            source_query.assert_not_called()

    @staticmethod
    def _envelope(**overrides: object) -> dict:
        envelope = {
            "envelope_schema_version": "1.0",
            "outcome": "reused_existing",
            "download_events": 0,
            "policy_hash": "a" * 64,
            "activation_epoch": "epoch-1",
            "bundle_status": "unavailable",
            # FC-905-b: trusted capture/safety evidence (N envelope shape)
            "prompt_injection_status": "not_detected",
            "parser_calls": 0,
            "llm_calls": 0,
        }
        envelope.update(overrides)
        return envelope

    def test_resolve_forwards_validated_resolution_envelope(self) -> None:
        """FC-704: the resolution envelope rides the handle — deep-validated
        by filing-fetch, forwarded verbatim (no independent re-derivation of
        download evidence)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:1",
                "matches": [self._handle(root)],
                "resolution_envelope": self._envelope(),
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                handle = resolve_filing(
                    request=self._request(),
                    company_wiki_root=root,
                )
            self.assertEqual(run.call_count, 2)
            self.assertEqual(handle["resolution_envelope"], source_response["resolution_envelope"])

    def test_resolve_rejects_invalid_resolution_envelope(self) -> None:
        """FC-704: an envelope with an impossible download_events count is an
        upstream error — the consumer must never see fabricated evidence."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:1",
                "matches": [self._handle(root)],
                "resolution_envelope": self._envelope(download_events=2),
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "download_events"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_resolve_without_envelope_is_n_minus_one_compatible(self) -> None:
        """FC-704 N/N-1: an old company-wiki without an envelope still
        resolves; the handle simply carries no envelope (revenue then fails
        closed instead of fabricating download evidence)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:1",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                handle = resolve_filing(
                    request=self._request(),
                    company_wiki_root=root,
                )
            self.assertNotIn("resolution_envelope", handle)

    def test_company_query_builds_an_explicit_canonical_ensure_request(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            request = {
                "schema_version": "1.1",
                "company_query": "AMD",
                "document_kind": "annual_report",
                "fiscal_year": 2025,
                "as_of_date": "2026-07-18",
            }
            ensured = {
                "resolution": {
                    "schema_version": "1.0",
                    "status": "reused_equivalent",
                    "request_id": "urn:company-wiki:request:ensure-query",
                    "matches": [self._handle(root)],
                }
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(self._identity_response()),
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(ensured),
                    stderr="",
                ),
            ]

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                resolve_filing(
                    request=request,
                    company_wiki_root=root,
                    allow_download=True,
                )

            ensure_command = run.call_args_list[1].args[0]
            self.assertIn("ensure", ensure_command)
            self.assertIn("--allow-download", ensure_command)
            self.assertEqual(ensure_command[ensure_command.index("--market") + 1], "US")
            self.assertEqual(ensure_command[ensure_command.index("--security-id") + 1], "AMD")

    def test_verified_cn_and_hk_queries_build_canonical_source_requests(self) -> None:
        cases = (
            (
                "中微公司",
                "CN",
                "中微半导体设备（上海）股份有限公司",
                "688012",
                "SSE",
            ),
            ("小米", "HK", "小米集團－Ｗ", "01810", "HKEX"),
        )
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            for query, market, canonical_name, security_id, exchange in cases:
                with self.subTest(query=query):
                    identity = self._identity_response()
                    identity.update(
                        {
                            "query": query,
                            "normalized_query": query,
                            "market_hint": market,
                        }
                    )
                    identity["resolved"].update(
                        {
                            "canonical_name": canonical_name,
                            "market": market,
                            "exchange": exchange,
                            "ticker": security_id,
                            "security_id": security_id,
                            "matched_value": query,
                        }
                    )
                    source_response = {
                        "schema_version": "1.0",
                        "status": "reused_exact",
                        "request_id": f"urn:company-wiki:request:{market}",
                        "matches": [self._handle(root)],
                    }
                    completed = [
                        subprocess.CompletedProcess(
                            args=[],
                            returncode=0,
                            stdout=json.dumps(identity),
                            stderr="",
                        ),
                        subprocess.CompletedProcess(
                            args=[],
                            returncode=0,
                            stdout=json.dumps(source_response),
                            stderr="",
                        ),
                    ]

                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                    ) as run:
                        handle = resolve_filing(
                            request={
                                "schema_version": "1.1",
                                "company_query": query,
                                "market": market,
                                "document_kind": "annual_report",
                                "as_of_date": "2026-07-18",
                            },
                            company_wiki_root=root,
                        )

                    source_command = run.call_args_list[1].args[0]
                    self.assertEqual(
                        source_command[source_command.index("--entity") + 1],
                        canonical_name,
                    )
                    self.assertEqual(source_command[source_command.index("--market") + 1], market)
                    self.assertEqual(
                        source_command[source_command.index("--security-id") + 1],
                        security_id,
                    )
                    self.assertEqual(handle["company_identity"]["exchange"], exchange)

    def test_ambiguous_company_query_stops_before_source_resolution(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            ambiguous = self._identity_response()
            ambiguous.update(
                {
                    "status": "ambiguous",
                    "reason": "multiple exact candidates",
                    "resolved": None,
                    "candidates": [ambiguous["resolved"]],
                }
            )
            completed = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(ambiguous),
                stderr="",
            )

            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)
            ) as run:
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(
                        request={
                            "schema_version": "1.1",
                            "company_query": "万科",
                            "document_kind": "annual_report",
                            "as_of_date": "2026-07-18",
                        },
                        company_wiki_root=root,
                    )

            self.assertEqual(run.call_count, 1)
            self.assertIn("not uniquely resolved: ambiguous", str(ctx.exception))
            self.assertEqual(ctx.exception.code, "identity_error")

    def test_ambiguous_identity_surfaces_candidates_on_exception(self) -> None:
        # G7: when identify returns multiple candidates, filing-fetch must
        # forward them on the error so callers can disambiguate. Today the
        # candidates field is dropped and only a bare identity_error is raised.
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            base = self._identity_response()
            candidate_a = dict(base["resolved"])
            candidate_a.update(
                {"ticker": "GOOGL", "security_id": "GOOGL", "canonical_name": "Alphabet Inc."}
            )
            candidate_b = dict(base["resolved"])
            candidate_b.update(
                {"ticker": "GOOG", "security_id": "GOOG", "canonical_name": "Alphabet Inc."}
            )
            ambiguous = dict(base)
            ambiguous.update(
                {
                    "status": "ambiguous",
                    "reason": "multiple exact candidates",
                    "resolved": None,
                    "candidates": [candidate_a, candidate_b],
                }
            )
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(ambiguous), stderr=""
            )
            with patch("filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(
                        request={
                            "schema_version": "1.1",
                            "company_query": "Alphabet",
                            "document_kind": "annual_report",
                            "as_of_date": "2026-07-18",
                        },
                        company_wiki_root=root,
                    )
            candidates = ctx.exception.candidates
            self.assertIsInstance(candidates, list)
            self.assertEqual(len(candidates), 2)
            self.assertEqual([c["ticker"] for c in candidates], ["GOOGL", "GOOG"])

    def test_main_emits_candidates_and_hint_on_ambiguous_identity(self) -> None:
        # The CLI error response must carry candidates plus a disambiguation
        # hint so a user can resolve the ambiguity from the response alone.
        candidates = [
            {
                "ticker": "GOOGL",
                "canonical_name": "Alphabet Inc.",
                "market": "US",
                "exchange": "NASDAQ",
            },
            {
                "ticker": "GOOG",
                "canonical_name": "Alphabet Inc.",
                "market": "US",
                "exchange": "NASDAQ",
            },
        ]
        with TemporaryDirectory() as temporary:
            request_path = Path(temporary) / "request.json"
            request_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.1",
                        "company_query": "Alphabet",
                        "document_kind": "annual_report",
                        "as_of_date": "2026-07-18",
                    }
                ),
                encoding="utf-8",
            )

            def _raise(**_kwargs):
                raise FilingFetchError(
                    "company identity is not uniquely resolved: ambiguous",
                    code="identity_error",
                    candidates=candidates,
                )

            buffer = StringIO()
            with patch("filing_fetch.cli.short_filing.resolve_prepared_filing", side_effect=_raise):
                with contextlib.redirect_stdout(buffer):
                    rc = main(["--request-file", str(request_path)])
            self.assertEqual(rc, 2)
            response = json.loads(buffer.getvalue())
            self.assertEqual(response["error_code"], "identity_error")
            self.assertEqual(response["candidates"], candidates)
            self.assertIn("hint", response)
            self.assertTrue(response["hint"].strip())

    def test_resolve_not_found_carries_debug_trace_on_error(self) -> None:
        # Phase 19.6: when company-wiki resolve returns not_found, the
        # per-candidate exclusion trace must ride on the FilingFetchError so
        # the caller can explain the miss (today the trace is dropped).
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            trace = [
                "entity_gate_rejected: 12",
                "Alphabet 2025 Annual Report: identity_conflict_market_or_security_id",
            ]
            response = {
                "schema_version": "1.0",
                "status": "not_found",
                "reason": "no_existing_source_satisfies_request",
                "debug_trace": trace,
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "not_found")
            self.assertEqual(ctx.exception.debug_trace, trace)

    def test_main_debug_flag_emits_debug_trace(self) -> None:
        # Phase 19.6: with --debug, the CLI error response carries the
        # per-candidate exclusion trace from the resolve step.
        trace = [
            "entity_gate_rejected: 12",
            "Alphabet 2025 Annual Report: identity_conflict_market_or_security_id",
        ]
        with TemporaryDirectory() as temporary:
            request_path = Path(temporary) / "request.json"
            request_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.1",
                        "company_query": "Alphabet",
                        "document_kind": "annual_report",
                        "as_of_date": "2026-07-18",
                    }
                ),
                encoding="utf-8",
            )

            def _raise(**_kwargs):
                raise FilingFetchError(
                    "source is not reusable: not_found",
                    code="not_found",
                    debug_trace=trace,
                )

            buffer = StringIO()
            with patch("filing_fetch.cli.short_filing.resolve_prepared_filing", side_effect=_raise):
                with contextlib.redirect_stdout(buffer):
                    rc = main(["--debug", "--request-file", str(request_path)])
            self.assertEqual(rc, 2)
            response = json.loads(buffer.getvalue())
            self.assertEqual(response["debug_trace"], trace)

    def test_unverified_or_inactive_identity_stops_before_source_resolution(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            for field in ("verified", "active"):
                with self.subTest(field=field):
                    identity = self._identity_response()
                    identity["resolved"][field] = False
                    completed = subprocess.CompletedProcess(
                        args=[],
                        returncode=0,
                        stdout=json.dumps(identity),
                        stderr="",
                    )
                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)
                    ) as run:
                        with self.assertRaisesRegex(FilingFetchError, "verified and active"):
                            resolve_filing(
                                request={
                                    "schema_version": "1.1",
                                    "company_query": "AMD",
                                    "document_kind": "annual_report",
                                    "as_of_date": "2026-07-18",
                                },
                                company_wiki_root=root,
                            )
                    self.assertEqual(run.call_count, 1)

    def test_unknown_conflicting_or_low_confidence_query_never_reaches_ensure(self) -> None:
        cases = (
            ("unknown company", "missing", "no matching security"),
            ("AMD", "conflict", "market hint conflicts with verified candidates"),
            ("微米公司", "ambiguous", "best candidate is below the resolve threshold"),
        )
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            for query, status, reason in cases:
                with self.subTest(query=query):
                    identity = self._identity_response()
                    candidate = identity["resolved"]
                    identity.update(
                        {
                            "query": query,
                            "status": status,
                            "reason": reason,
                            "resolved": None,
                            "candidates": [candidate],
                        }
                    )
                    completed = subprocess.CompletedProcess(
                        args=[],
                        returncode=0,
                        stdout=json.dumps(identity),
                        stderr="",
                    )
                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)
                    ) as run:
                        with self.assertRaisesRegex(FilingFetchError, "not uniquely resolved"):
                            resolve_filing(
                                request={
                                    "schema_version": "1.1",
                                    "company_query": query,
                                    "document_kind": "annual_report",
                                    "as_of_date": "2026-07-18",
                                },
                                company_wiki_root=root,
                                allow_download=True,
                            )
                    self.assertEqual(run.call_count, 1)

    def test_company_query_ignores_preselected_entity_or_security_id(self) -> None:
        """FF-G04: an extra field is tolerated, and the owner's verified identity
        still decides the scope — a caller cannot pre-select it."""
        from filing_fetch.domain.requests import bind_source_scope

        identity = {
            "canonical_name": "Advanced Micro Devices, Inc.", "market": "US",
            "security_id": "AMD", "issuer_link_id": None,
        }
        for conflicting, field_name, expected in (
            ({"entity": "guessed entity"}, "entity", identity["canonical_name"]),
            ({"security_id": "guessed ticker"}, "security_id", identity["security_id"]),
        ):
            with self.subTest(conflicting=conflicting):
                request = {
                    "schema_version": "1.1",
                    "company_query": "AMD",
                    "document_kind": "annual_report",
                    "as_of_date": "2026-07-18",
                    **conflicting,
                }
                validate_request(request)
                bound = bind_source_scope(request, source_identity=identity,
                                          source_market="US")
                self.assertEqual(bound[field_name], expected)

    def test_explicit_root_is_compatible_but_cannot_conflict_with_config(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "explicit-company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                resolve_filing(
                    company_wiki_root=root,
                    config_path=config_path,
                    request=self._request(),
                )

    def test_unknown_config_token_fails_closed(self) -> None:
        with TemporaryDirectory() as temporary:
            config_path = Path(temporary) / "company_wiki.json"
            config_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "company_wiki_root": "${UNKNOWN_ROOT}/company-wiki",
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(FilingFetchError, "unsupported token"):
                load_company_wiki_root(config_path=config_path)

    def test_cli_main_guard_runs_and_resolves(self) -> None:
        """The __main__ guard is present: `python fetch_filing.py` actually executes main."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:cli",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]
            request = json.dumps(self._request())
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                argv = ["--config", str(config_path)]
                import io

                original_stdin, original_stdout = sys.stdin, sys.stdout
                sys.stdin = io.StringIO(request)
                sys.stdout = io.StringIO()
                try:
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(argv)
                    output = sys.stdout.getvalue()
                finally:
                    sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 0)
            payload = json.loads(output)
            self.assertEqual(payload["status"], "capture_ready")
            self.assertEqual(payload["handle"]["request_id"], "urn:company-wiki:request:cli")

    def test_unknown_request_field_is_ignored(self) -> None:
        """FF-G04: an extension field is tolerated and never reaches the CWP wire."""
        from filing_fetch.adapters.catalog_wire import query_request

        request = {
            "schema_version": "1.1",
            "company_query": "AMD",
            "document_kind": "annual_report",
            "as_of_date": "2026-07-18",
            "extra_field": "kept for the caller, not interpreted here",
        }
        validate_request(request)
        self.assertNotIn("extra_field", query_request({
            **request, "entity": "Advanced Micro Devices, Inc.",
        }))

    def test_legacy_explicit_identity_is_rejected(self) -> None:
        """A legacy request without company_query is still refused: the required
        target stays required even though extra fields are now tolerated."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(FilingFetchError, "company_query"):
                resolve_filing(
                    request={
                        "schema_version": "1.1",
                        "entity": "ACME",
                        "market": "US",
                        "security_id": "ACME",
                        "document_kind": "annual_report",
                        "as_of_date": "2026-07-18",
                    },
                    company_wiki_root=root,
                )

    def test_invalid_fiscal_year_is_rejected(self) -> None:
        """A boolean fiscal_year must be rejected before any subprocess runs."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(FilingFetchError, "fiscal_year"):
                resolve_filing(
                    request={
                        "schema_version": "1.1",
                        "company_query": "AMD",
                        "document_kind": "annual_report",
                        "fiscal_year": True,
                        "as_of_date": "2026-07-18",
                    },
                    company_wiki_root=root,
                )

    def test_capture_ready_without_required_fields_is_rejected(self) -> None:
        """A handle that claims capture_ready=True but is missing required
        fields (e.g. canonical_path, snapshot_sha256) must be rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bare_handle = {"capture_ready": True, "missing_capture_fields": []}
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:bare",
                "matches": [bare_handle],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "required"):
                    resolve_filing(
                        request=self._request(),
                        company_wiki_root=root,
                    )

    def test_handle_path_outside_wiki_root_is_rejected(self) -> None:
        """A handle whose canonical_path escapes the wiki companies/ subtree
        must be rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            escaped = self._handle(root)
            escaped["canonical_path"] = str(parent / "outside.pdf")
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:outside",
                "matches": [escaped],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "outside"):
                    resolve_filing(
                        request=self._request(),
                        company_wiki_root=root,
                    )

    def test_handle_hash_mismatch_is_rejected(self) -> None:
        """A handle whose snapshot_sha256 does not match the file bytes is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            bad["snapshot_sha256"] = "a" * 64
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:bad-hash",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "not match"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_handle_invalid_sha256_is_rejected(self) -> None:
        """A handle with a non-hex snapshot_sha256 is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            bad["snapshot_sha256"] = "NOT-A-HEX-DIGEST!@#$%^&*()"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:bad-digest",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "valid lowercase SHA"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_handle_non_https_url_is_rejected(self) -> None:
        """A handle without an HTTPS source URL is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            bad["https_url"] = "http://insecure.example/report.pdf"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:bad-url",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "HTTPS"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_upstream_subprocess_nonzero_is_contract_error(self) -> None:
        """A nonzero subprocess exit from company-wiki must raise FilingFetchError."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            completed = subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="source_catalog: missing"
            )
            with patch("filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)):
                with self.assertRaisesRegex(FilingFetchError, "exited 1"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_upstream_invalid_json_is_contract_error(self) -> None:
        """Non-JSON stdout from company-wiki must raise FilingFetchError."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="not json", stderr=""
            )
            with patch("filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)):
                with self.assertRaisesRegex(FilingFetchError, "not JSON"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_bad_request_schema_version_is_rejected(self) -> None:
        """A request with an unsupported schema_version must be rejected immediately."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(FilingFetchError, "unsupported request schema"):
                resolve_filing(
                    request={
                        "schema_version": "9.9",
                        "company_query": "AMD",
                        "document_kind": "annual_report",
                        "as_of_date": "2026-07-18",
                    },
                    company_wiki_root=root,
                )

    def test_missing_as_of_date_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(FilingFetchError, "as_of_date"):
                resolve_filing(
                    request={
                        "schema_version": "1.1",
                        "company_query": "AMD",
                        "document_kind": "annual_report",
                    },
                    company_wiki_root=root,
                )

    def test_bad_as_of_date_format_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(FilingFetchError, "YYYY-MM-DD"):
                resolve_filing(
                    request={
                        "schema_version": "1.1",
                        "company_query": "AMD",
                        "document_kind": "annual_report",
                        "as_of_date": "not-a-date",
                    },
                    company_wiki_root=root,
                )

    def test_config_file_not_found_is_rejected(self) -> None:
        with self.assertRaisesRegex(FilingFetchError, "does not exist"):
            load_company_wiki_root(config_path=Path("/nonexistent/config.json"))

    def test_timeout_seconds_must_be_positive(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(ValueError, "positive"):
                resolve_filing(request=self._request(), company_wiki_root=root, timeout_seconds=0)

    def test_out_of_range_fiscal_year_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with self.assertRaisesRegex(FilingFetchError, "out of range"):
                resolve_filing(
                    request={
                        "schema_version": "1.1",
                        "company_query": "AMD",
                        "document_kind": "annual_report",
                        "fiscal_year": 1800,
                        "as_of_date": "2026-07-18",
                    },
                    company_wiki_root=root,
                )

    def test_config_invalid_json_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "bad.json"
            config.write_text("not json", encoding="utf-8")
            with self.assertRaisesRegex(FilingFetchError, "invalid"):
                load_company_wiki_root(config_path=config)

    def test_config_non_object_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "bad.json"
            config.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(FilingFetchError, "must be an object"):
                load_company_wiki_root(config_path=config)

    def test_config_wrong_fields_is_rejected(self) -> None:
        """A config dict with extra/missing fields must be rejected."""
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "bad.json"
            config.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": "/tmp", "extra": "nope"}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(FilingFetchError, "schema_version/company_wiki_root"):
                load_company_wiki_root(config_path=config)

    def test_config_bad_schema_version_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "bad.json"
            config.write_text(
                json.dumps({"schema_version": "9.9", "company_wiki_root": "/tmp"}), encoding="utf-8"
            )
            with self.assertRaisesRegex(FilingFetchError, "schema_version must be"):
                load_company_wiki_root(config_path=config)

    def test_config_root_not_exist_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "cfg.json"
            config.write_text(
                json.dumps(
                    {"schema_version": "1.0", "company_wiki_root": temporary + "/no-such-dir"}
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(FilingFetchError, "does not exist"):
                load_company_wiki_root(config_path=config)

    def test_config_root_not_directory_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            (tmp / "not-a-dir").write_text("x", encoding="utf-8")
            config = tmp / "cfg.json"
            config.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(tmp / "not-a-dir")}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(FilingFetchError, "must be a directory"):
                load_company_wiki_root(config_path=config)

    def test_connection_does_not_inspect_producer_catalog_layout(self) -> None:
        with TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            (tmp / "empty").mkdir()
            config = tmp / "cfg.json"
            config.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(tmp / "empty")}),
                encoding="utf-8",
            )
            self.assertTrue(load_company_wiki_root(config_path=config).samefile(tmp / "empty"))

    def test_config_empty_root_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "cfg.json"
            config.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": "  "}), encoding="utf-8"
            )
            with self.assertRaisesRegex(FilingFetchError, "non-empty"):
                load_company_wiki_root(config_path=config)

    def test_source_not_reusable_is_rejected(self) -> None:
        """A response whose status is not 'reused_exact'/'reused_equivalent' is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            response = {
                "schema_version": "1.0",
                "status": "not_found",
                "reason": "no matching filing",
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "not reusable"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_upstream_non_object_json_is_contract_error(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr="")
            with patch("filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)):
                with self.assertRaisesRegex(FilingFetchError, "must be an object"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_identity_response_bad_schema_is_rejected(self) -> None:
        """An identity response with an unsupported schema_version must be rejected."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            bad = self._identity_response()
            bad["schema_version"] = "9.9"
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json",
                return_value=bounded_response(
                    subprocess.CompletedProcess(
                        args=[], returncode=0, stdout=json.dumps(bad), stderr=""
                    )
                ),
            ):
                with self.assertRaisesRegex(FilingFetchError, "schema_version"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_identity_response_missing_resolved_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            bad = self._identity_response()
            bad.pop("resolved")
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json",
                return_value=bounded_response(
                    subprocess.CompletedProcess(
                        args=[], returncode=0, stdout=json.dumps(bad), stderr=""
                    )
                ),
            ):
                with self.assertRaisesRegex(FilingFetchError, "identity is missing"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_explicit_download_requires_market_and_security_id(self) -> None:
        """allow_download=True without market/security_id must raise."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            identity = self._identity_response()
            identity["resolved"]["market"] = "ZZ"  # unsupported market
            identity["resolved"]["security_id"] = ""  # empty
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json",
                return_value=bounded_response(
                    subprocess.CompletedProcess(
                        args=[], returncode=0, stdout=json.dumps(identity), stderr=""
                    )
                ),
            ):
                with self.assertRaisesRegex(FilingFetchError, "non-empty"):
                    resolve_filing(
                        request=self._request(), company_wiki_root=root, allow_download=True
                    )

    def test_handle_future_published_date_is_rejected(self) -> None:
        """A handle dated after the request as_of_date must be rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            future = self._handle(root)
            future["published_date"] = "2027-01-01"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:future",
                "matches": [future],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "after"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_main_cli_accepts_fractional_timeout(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:cli",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]
            request = json.dumps(self._request())
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                import io

                argv = ["--config", str(config_path), "--timeout-seconds", "0.5"]
                original_stdin, original_stdout = sys.stdin, sys.stdout
                sys.stdin = io.StringIO(request)
                sys.stdout = io.StringIO()
                try:
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(argv)
                finally:
                    sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 0)  # should succeed with valid timeout

    def test_handle_resolve_error_is_rejected(self) -> None:
        """A handle with a non-resolvable canonical_path must be rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            bad["canonical_path"] = str(parent / "subdir" / "report.pdf")
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:badpath",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "outside"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_handle_byte_size_mismatch_is_rejected(self) -> None:
        """A handle whose byte_size does not match the canonical file is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            bad["byte_size"] = 99999
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:bad-size",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "byte_size"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_handle_bad_published_date_format_is_rejected(self) -> None:
        """A handle whose published_date is not YYYY-MM-DD is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            bad["published_date"] = "not-a-date"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:bad-date",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "YYYY-MM-DD"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_handle_missing_file_is_rejected(self) -> None:
        """A handle whose canonical_path does not point to a regular file is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            bad = self._handle(root)
            import os as _os

            _os.remove(bad["canonical_path"])
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:no-file",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "not a regular file"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_main_bad_request_non_dict(self) -> None:
        """main() must reject a non-dict JSON request."""
        import io as _io

        argv: list[str] = []
        original_stdin, original_stdout = sys.stdin, sys.stdout
        sys.stdin = _io.StringIO("[]")
        sys.stdout = _io.StringIO()
        try:
            exit_code = __import__("filing_fetch.jobs.fetch_filing").main(argv)
            self.assertNotEqual(exit_code, 0)
        finally:
            sys.stdin, sys.stdout = original_stdin, original_stdout

    def test_main_bad_timeout_is_rejected_by_cli(self) -> None:
        """CLI rejects non-positive timeout-seconds."""
        import io as _io

        request = json.dumps(self._request())
        argv = ["--timeout-seconds", "0"]
        original_stdin, original_stdout = sys.stdin, sys.stdout
        sys.stdin = _io.StringIO(request)
        sys.stdout = _io.StringIO()
        try:
            exit_code = __import__("filing_fetch.jobs.fetch_filing").main(argv)
            self.assertNotEqual(exit_code, 0)
        finally:
            sys.stdin, sys.stdout = original_stdin, original_stdout

    def test_main_fatal_path_catches_unexpected_errors(self) -> None:
        """Unexpected exceptions in main() must yield exit code 1."""
        with patch("filing_fetch.cli.short_filing.resolve_prepared_filing", side_effect=RuntimeError("boom")):
            import io as _io

            request = json.dumps(self._request())
            argv: list[str] = []
            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO(request)
            sys.stdout = _io.StringIO()
            try:
                exit_code = __import__("filing_fetch.jobs.fetch_filing").main(argv)
                self.assertEqual(exit_code, 1)
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout

    # --- conformance: upstream contract hardening (Phase 9.10) ---

    def test_ensure_response_missing_resolution_key_fails(self) -> None:
        """An ensure response without a 'resolution' key must be rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            identity = self._identity_response()
            bad_ensure = {"status": "reused_exact", "matches": [self._handle(root)]}
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(identity), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(bad_ensure), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "resolution"):
                    resolve_filing(
                        request=self._request(), company_wiki_root=root, allow_download=True
                    )

    def test_upstream_subprocess_oserror_fails(self) -> None:
        """A subprocess OSError must be wrapped in FilingFetchError."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            with patch("filing_fetch.adapters.transport._run_bounded_json", side_effect=OSError("spawn failed")):
                with self.assertRaisesRegex(FilingFetchError, "failed"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_resolve_non_dict_response_fails(self) -> None:
        """A resolve response that is not a dict must be rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            identity = self._identity_response()
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(identity), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout='"just a string"', stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "must be an object"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_ensure_status_not_reusable_is_rejected(self) -> None:
        """An ensure response with status not in {reused_exact, reused_equivalent} is rejected."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            identity = self._identity_response()
            ensure = {
                "resolution": {"schema_version": "1.0", "status": "not_found", "reason": "no match"}
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(identity), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(ensure), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "not reusable"):
                    resolve_filing(
                        request=self._request(), company_wiki_root=root, allow_download=True
                    )

    def test_resolve_multi_match_with_different_hashes_fails(self) -> None:
        """Multiple non-identical matches must be rejected (no silent pick)."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            identity = self._identity_response()
            a = self._handle(root)
            a["snapshot_sha256"] = "a" * 64
            b = self._handle(root)
            b["snapshot_sha256"] = "b" * 64
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:multi",
                "matches": [a, b],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(identity), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "exactly one"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    # --- Phase 16.4: stdin accepts UTF-8 Chinese queries ---

    def test_cli_stdin_accepts_utf8_chinese_query(self):
        """Decode explicitly UTF-8 stdin even without PYTHONUTF8."""
        from e2e_support.cwp_runtime import isolated_environment, run_quiet
        from e2e_support.isolated_wiki import IsolatedWiki

        with TemporaryDirectory(prefix="ff-utf8-") as temporary:
            wiki = IsolatedWiki(Path(temporary))
            wiki.seed_market("CN")
            wiki.scan()
            environment = isolated_environment(wiki.root, wiki.src)
            environment.pop("PYTHONUTF8")
            reply = run_quiet(
                [sys.executable, "-B", str(SKILL_ROOT / "scripts/fetch_filing.py"),
                 "--config", str(wiki.root / "company_wiki.json"), "--jobs-dir",
                 str(wiki.root / "ff-jobs")],
                cwd=wiki.root, env=environment,
                input=json.dumps({
                    "schema_version": "2.0", "company_query": "宁德时代", "market": "CN",
                    "document_kind": "annual_report", "fiscal_year": 2024,
                    "as_of_date": "2026-07-31", "filing_intent": "reuse_only",
                }, ensure_ascii=False).encode("utf-8"),
            )
            result = json.loads(reply.stdout)
            assert reply.returncode == 0, result
            assert result["status"] == "source_candidate"
            assert result["downloads"] == 0

    # --- Phase 15.2: catalog lock contention is retryable ---

    def test_catalog_lock_error_is_classified_retryable(self) -> None:
        """A company-wiki catalog-contention failure must be classified with
        its canonical ZR-204 taxonomy code (catalog_locked / catalog_busy /
        db_timeout / worker_paused), each retryable; unknown or malformed
        upstream errors must stay fail-closed (fatal / not retryable)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            for error_type, error_text, expected_code, expected_retryable in (
                (
                    "CatalogOperationLockedError",
                    "catalog operation already running: pid=15536",
                    "catalog_locked",
                    True,
                ),
                # ZR-204 canonical codes pass through verbatim.
                (
                    "catalog_locked",
                    "catalog operation already running: pid=15536",
                    "catalog_locked",
                    True,
                ),
                ("catalog_busy", "database is locked", "catalog_busy", True),
                ("db_timeout", "database is locked", "db_timeout", True),
                ("worker_paused", "source acquisition is paused", "worker_paused", True),
                ("fatal", "boom", "fatal", False),
                # N-1 legacy raw emission (pre-taxonomy) still maps.
                (
                    "RuntimeError",
                    "source acquisition is paused; start the worker",
                    "worker_paused",
                    True,
                ),
                ("SomeOtherUpstreamError", "boom", "fatal", False),
            ):
                with self.subTest(error_type=error_type):
                    failed = subprocess.CompletedProcess(
                        args=[],
                        returncode=1,
                        stdout="",
                        stderr=json.dumps(
                            {
                                "status": "failed",
                                "error_type": error_type,
                                "error": error_text,
                            }
                        ),
                    )
                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(failed)
                    ):
                        with self.assertRaises(FilingFetchError) as ctx:
                            _run_company_wiki_json(
                                command=["company_wiki.source_catalog.cli"],
                                root=root,
                                timeout_seconds=30,
                                action="resolve",
                            )
                    self.assertEqual(ctx.exception.code, expected_code)
                    self.assertEqual(ctx.exception.retryable, expected_retryable)
                    self.assertEqual(ctx.exception.stage, "resolve")

    def test_classify_wiki_error_fails_closed_on_malformed_stderr(self) -> None:
        """Non-JSON or non-object stderr payloads must fail closed to fatal."""
        for payload in ("not json at all", "[]", "", "[1, 2]"):
            with self.subTest(payload=payload[:12]):
                self.assertEqual(_classify_wiki_error(payload), "fatal")

    def test_catalog_lock_retries_with_backoff_then_succeeds(self) -> None:
        """Lock contention is retried with jittered exponential backoff
        (5s, 10s) and recovers once the catalog is free, within the overall
        deadline.  Jitter is pinned to 0 here so the exact waits are
        deterministic; jitter range is covered by a dedicated test."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            locked = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "catalog_locked",
                        "error": "catalog operation already running: pid=15536",
                    }
                ),
            )
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:after-lock",
                "matches": [self._handle(root)],
            }
            ok_source = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
            )
            completed = [ok_identity, locked, locked, ok_source]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch("filing_fetch.clock.time.sleep") as sleep:
                    with patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0):
                        handle = resolve_filing(
                            request=self._request(),
                            company_wiki_root=root,
                        )
            self.assertEqual(run.call_count, 4)  # identify + 3 resolve attempts
            self.assertEqual(sleep.call_args_list, [call(5.0), call(10.0)])
            self.assertEqual(handle["request_id"], source_response["request_id"])

    def test_catalog_busy_retries_with_backoff_then_succeeds(self) -> None:
        """A raw SQLite busy/locked form (catalog_busy — ZR102-F2) is
        auto-retried like catalog_locked, not treated as fatal."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            busy = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "catalog_busy",
                        "error": "database is locked",
                    }
                ),
            )
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:after-busy",
                "matches": [self._handle(root)],
            }
            ok_source = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
            )
            completed = [ok_identity, busy, busy, ok_source]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch("filing_fetch.clock.time.sleep") as sleep:
                    with patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0):
                        handle = resolve_filing(
                            request=self._request(),
                            company_wiki_root=root,
                        )
            self.assertEqual(run.call_count, 4)  # identify + 3 resolve attempts
            self.assertEqual(sleep.call_args_list, [call(5.0), call(10.0)])
            self.assertEqual(handle["request_id"], source_response["request_id"])

    def test_db_timeout_retries_with_backoff_then_succeeds(self) -> None:
        """A sqlite timeout (db_timeout) is auto-retried with backoff too."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            timed_out = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "db_timeout",
                        "error": "database is locked",
                    }
                ),
            )
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:company-wiki:request:after-timeout",
                "matches": [self._handle(root)],
            }
            ok_source = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
            )
            completed = [ok_identity, timed_out, timed_out, ok_source]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch("filing_fetch.clock.time.sleep") as sleep:
                    with patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0):
                        handle = resolve_filing(
                            request=self._request(),
                            company_wiki_root=root,
                        )
            self.assertEqual(run.call_count, 4)  # identify + 3 resolve attempts
            self.assertEqual(sleep.call_args_list, [call(5.0), call(10.0)])
            self.assertEqual(handle["request_id"], source_response["request_id"])

    def test_backoff_jitter_stays_within_bounds(self) -> None:
        """The jittered wait must stay within the ±20% jitter band of the
        scheduled backoff and never exceed the remaining deadline."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            locked = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "catalog_locked",
                        "error": "catalog operation already running: pid=15536",
                    }
                ),
            )
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            ok_source = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "schema_version": "1.0",
                        "status": "reused_exact",
                        "request_id": "urn:company-wiki:request:after-jitter",
                        "matches": [self._handle(root)],
                    }
                ),
                stderr="",
            )
            completed = [ok_identity, locked, ok_source]
            for jitter_value in (0.2, -0.2):
                with self.subTest(jitter=jitter_value):
                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                    ):
                        with patch("filing_fetch.clock.time.sleep") as sleep:
                            with patch("filing_fetch.adapters.transport.random.uniform", return_value=jitter_value):
                                resolve_filing(
                                    request=self._request(),
                                    company_wiki_root=root,
                                    timeout_seconds=30,
                                )
                    waited = sleep.call_args.args[0]
                    self.assertAlmostEqual(waited, 5.0 * (1.0 + jitter_value), delta=1e-9)

    def test_backoff_capped_at_max(self) -> None:
        """Exponential backoff must never exceed the configured cap, even
        when the deadline would allow a longer wait."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            locked = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "catalog_locked",
                        "error": "catalog operation already running: pid=15536",
                    }
                ),
            )
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            ok_source = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "schema_version": "1.0",
                        "status": "reused_exact",
                        "request_id": "urn:company-wiki:request:after-cap",
                        "matches": [self._handle(root)],
                    }
                ),
                stderr="",
            )
            # 5, 10, 20, 40, 60(cap), 60(cap), then success: 7 resolve attempts.
            completed = [ok_identity, locked, locked, locked, locked, locked, locked, ok_source]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch("filing_fetch.clock.time.sleep") as sleep:
                    with patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0):
                        with patch_filing_clock(return_value=100.0):
                            resolve_filing(
                                request=self._request(),
                                company_wiki_root=root,
                                timeout_seconds=200,
                            )
            self.assertEqual(run.call_count, 8)
            self.assertEqual(
                sleep.call_args_list,
                [call(5.0), call(10.0), call(20.0), call(40.0), call(60.0), call(60.0)],
            )

    # --- Phase 2: request validation boundaries ---

    def test_missing_company_query_is_request_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            request = self._request()
            del request["company_query"]
            with self.assertRaises(FilingFetchError) as ctx:
                resolve_filing(request=request, company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "request_error")
            self.assertIn("company_query", str(ctx.exception))

    def test_blank_company_query_is_request_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            for query in ("  ", " AMD "):
                with self.subTest(query=query):
                    request = self._request()
                    request["company_query"] = query
                    with self.assertRaises(FilingFetchError) as ctx:
                        resolve_filing(request=request, company_wiki_root=root)
                    self.assertEqual(ctx.exception.code, "request_error")

    def test_invalid_market_hint_is_request_error(self) -> None:
        """FF-G04: markets are ISO 3166-1 alpha-2 codes. A malformed hint is
        still a request error; a well-formed code the owner cannot serve is
        the owner's named refusal, not an unreadable request."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            request = self._request()
            request["market"] = "USA"
            with self.assertRaises(FilingFetchError) as ctx:
                resolve_filing(request=request, company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "request_error")
            self.assertIn("market", str(ctx.exception))

    def test_float_fiscal_year_is_request_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            request = self._request()
            request["fiscal_year"] = 2026.0
            with self.assertRaises(FilingFetchError) as ctx:
                resolve_filing(request=request, company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "request_error")

    def test_non_padded_as_of_date_is_request_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            request = self._request()
            request["as_of_date"] = "2026-7-18"
            with self.assertRaises(FilingFetchError) as ctx:
                resolve_filing(request=request, company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "request_error")

    # --- Phase 2: error classification codes ---

    def test_config_errors_carry_config_error_code(self) -> None:
        with TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            cases = []
            missing = tmp / "missing.json"
            cases.append((missing, "does not exist"))
            bad_json = tmp / "bad.json"
            bad_json.write_text("not json", encoding="utf-8")
            cases.append((bad_json, "invalid"))
            empty = tmp / "empty"
            empty.mkdir()
            no_catalog = tmp / "no-catalog.json"
            no_catalog.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(empty)}),
                encoding="utf-8",
            )
            self.assertTrue(load_company_wiki_root(config_path=no_catalog).samefile(empty))
            not_dir = tmp / "not-a-dir"
            not_dir.write_text("x", encoding="utf-8")
            not_dir_cfg = tmp / "not-dir.json"
            not_dir_cfg.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(not_dir)}),
                encoding="utf-8",
            )
            cases.append((not_dir_cfg, "must be a directory"))
            for config_path, needle in cases:
                with self.subTest(config=config_path.name):
                    with self.assertRaises(FilingFetchError) as ctx:
                        load_company_wiki_root(config_path=config_path)
                    self.assertEqual(ctx.exception.code, "config_error")
                    self.assertIn(needle, str(ctx.exception))

    def test_identity_failures_carry_identity_error_code(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            ambiguous = self._identity_response()
            ambiguous["status"] = "ambiguous"
            ambiguous["reason"] = "multiple exact candidates"
            ambiguous["resolved"] = None
            unverified = self._identity_response()
            unverified["resolved"]["verified"] = False
            inactive = self._identity_response()
            inactive["resolved"]["active"] = False
            bad_schema = self._identity_response()
            bad_schema["schema_version"] = "9.9"
            unsupported_market = self._identity_response()
            unsupported_market["resolved"]["market"] = "ZZ"
            for identity in (ambiguous, unverified, inactive, bad_schema, unsupported_market):
                with self.subTest(status=identity["status"]):
                    completed = subprocess.CompletedProcess(
                        args=[], returncode=0, stdout=json.dumps(identity), stderr=""
                    )
                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(completed)
                    ):
                        with self.assertRaises(FilingFetchError) as ctx:
                            resolve_filing(request=self._request(), company_wiki_root=root)
                    self.assertEqual(ctx.exception.code, "identity_error")

    def test_missing_source_carries_not_found_code(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            for status in ("missing", "ambiguous", "identity_conflict"):
                with self.subTest(status=status):
                    response = {
                        "schema_version": "1.0",
                        "status": status,
                        "reason": f"why-{status}",
                    }
                    completed = [
                        subprocess.CompletedProcess(
                            args=[],
                            returncode=0,
                            stdout=json.dumps(self._identity_response()),
                            stderr="",
                        ),
                        subprocess.CompletedProcess(
                            args=[], returncode=0, stdout=json.dumps(response), stderr=""
                        ),
                    ]
                    with patch(
                        "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                    ):
                        with self.assertRaises(FilingFetchError) as ctx:
                            resolve_filing(request=self._request(), company_wiki_root=root)
                    self.assertEqual(ctx.exception.code, "not_found")

    def test_ensure_missing_carries_not_found_code(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            ensure = {
                "resolution": {"schema_version": "1.0", "status": "missing", "reason": "no filing"}
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(ensure), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(
                        request=self._request(), company_wiki_root=root, allow_download=True
                    )
            self.assertEqual(ctx.exception.code, "not_found")

    def test_capture_not_ready_carries_not_found_code(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            not_ready = self._handle(root)
            not_ready["capture_ready"] = False
            not_ready["missing_capture_fields"] = ["https_url", "capture_trace"]
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:not-ready",
                "matches": [not_ready],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "not_found")
            self.assertIn("https_url", str(ctx.exception))
            self.assertIn("capture_trace", str(ctx.exception))

    def test_multi_match_carries_upstream_error_code(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:multi",
                "matches": [self._handle(root), self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "upstream_error")

    def test_worker_paused_maps_to_retryable_worker_paused(self) -> None:
        """A paused-worker upstream failure maps to worker_paused (retryable)
        and is NOT auto-retried like catalog_locked; exit code stays 2."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            paused = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "RuntimeError",
                        "error": "source acquisition is paused; start the worker to resume",
                    }
                ),
            )
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                paused,
            ]
            import io as _io

            request = json.dumps(self._request())
            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO(request)
            sys.stdout = _io.StringIO()
            try:
                with patch(
                    "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                ) as run:
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(["--config", str(config_path)])
                output = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 2)
            payload = json.loads(output)
            self.assertEqual(payload["status"], "worker_paused")
            self.assertEqual(payload["error_code"], "worker_paused")
            self.assertTrue(payload["retryable"])
            self.assertEqual(run.call_count, 2)  # identify + one resolve: no retry

    def test_resolve_schema_version_mismatch_is_upstream_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            response = {
                "schema_version": "9.9",
                "status": "reused_exact",
                "request_id": "urn:schema",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "upstream_error")
            self.assertIn("schema_version", str(ctx.exception))

    def test_ensure_resolution_schema_version_mismatch_is_upstream_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            ensure = {
                "resolution": {
                    "schema_version": "9.9",
                    "status": "reused_exact",
                    "request_id": "urn:schema",
                    "matches": [self._handle(root)],
                }
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(ensure), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(
                        request=self._request(), company_wiki_root=root, allow_download=True
                    )
            self.assertEqual(ctx.exception.code, "upstream_error")
            self.assertIn("schema_version", str(ctx.exception))

    # --- Phase 2: deadline and timeout propagation ---

    def test_timeout_seconds_must_be_finite(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            for bad in (float("inf"), float("nan")):
                with self.subTest(timeout=bad):
                    with self.assertRaisesRegex(ValueError, "finite"):
                        resolve_filing(
                            request=self._request(), company_wiki_root=root, timeout_seconds=bad
                        )

    def test_subprocess_receives_remaining_deadline(self) -> None:
        """The deadline budget, not the full timeout, is passed to each
        bounded subprocess as its timeout_seconds kwarg."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:deadline",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch_filing_clock(side_effect=[100.0, 100.0, 100.0]):
                    resolve_filing(
                        request=self._request(), company_wiki_root=root, timeout_seconds=30
                    )
            self.assertEqual(run.call_count, 2)
            for call_args in run.call_args_list:
                self.assertEqual(call_args.kwargs["timeout_seconds"], 30.0)

    def test_deadline_exhausted_before_resolve_is_upstream_error(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with patch("filing_fetch.adapters.transport._run_bounded_json") as run:
                with patch_filing_clock(side_effect=[100.0, 131.0]):
                    with self.assertRaises(FilingFetchError) as ctx:
                        resolve_filing(
                            request=self._request(), company_wiki_root=root, timeout_seconds=30
                        )
            self.assertEqual(ctx.exception.code, "upstream_error")
            run.assert_not_called()

    def test_catalog_locked_until_deadline_is_upstream_error(self) -> None:
        """Constantly locked catalog: backoff retries exhaust the deadline and
        the failure surfaces as upstream_error (not a hang), with the stage
        and attempt count attached for reconciliation."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            locked = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "catalog_locked",
                        "error": "catalog operation already running: pid=15536",
                    }
                ),
            )
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(locked)
            ) as run:
                with patch("filing_fetch.clock.time.sleep") as sleep:
                    with patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0):
                        with patch_filing_clock(side_effect=[100.0, 100.0, 100.0, 105.0, 105.0, 108.0]
                        ):
                            with self.assertRaises(FilingFetchError) as ctx:
                                resolve_filing(
                                    request=self._request(),
                                    company_wiki_root=root,
                                    timeout_seconds=8,
                                )
            self.assertEqual(ctx.exception.code, "upstream_error")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(sleep.call_args_list, [call(5.0), call(3.0)])
            self.assertEqual(ctx.exception.stage, "identify")
            self.assertEqual(ctx.exception.attempts, 2)

    def test_upstream_subprocess_timeout_is_upstream_error(self) -> None:
        """A bounded-subprocess timeout (attempt outlived the deadline budget)
        must classify as upstream_error, not fatal (Phase 3 E2E scenario 12)."""
        from filing_fetch.transport.ff_process_transport import ChildTimeout

        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json",
                side_effect=ChildTimeout("child exceeded the shared deadline"),
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "upstream_error")

    def test_worker_paused_is_not_auto_retried(self) -> None:
        """worker_paused is retryable by the caller but filing-fetch itself
        must not spin on it (unlike catalog_locked backoff)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            paused = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "worker_paused",
                        "error": "source acquisition is paused; ...",
                    }
                ),
            )
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                paused,
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with patch("filing_fetch.clock.time.sleep") as sleep:
                    with self.assertRaises(FilingFetchError) as ctx:
                        resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "worker_paused")
            self.assertEqual(run.call_count, 2)  # identify + one resolve, no retry
            sleep.assert_not_called()

    def test_worker_paused_legacy_runtime_error_still_maps(self) -> None:
        """N-1: the legacy RuntimeError + paused text emission still maps to
        worker_paused (retryable, not auto-retried)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            paused = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "RuntimeError",
                        "error": "source acquisition is paused; start the worker to resume",
                    }
                ),
            )
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                paused,
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ) as run:
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "worker_paused")
            self.assertTrue(ctx.exception.retryable)
            self.assertEqual(run.call_count, 2)

    def test_success_envelope_preserves_calls_and_downloads(self) -> None:
        """ZR-205 READ-09: the final success envelope carries the call count
        and the zero-download evidence."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            locked = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "catalog_busy",
                        "error": "database is locked",
                    }
                ),
            )
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            ok_source = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "schema_version": "1.0",
                        "status": "reused_exact",
                        "request_id": "urn:company-wiki:request:envelope",
                        "matches": [self._handle(root)],
                    }
                ),
                stderr="",
            )
            completed = [ok_identity, locked, ok_source]
            import io as _io

            request = json.dumps(self._request())
            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO(request)
            sys.stdout = _io.StringIO()
            try:
                with patch(
                    "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                ):
                    with patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0):
                        exit_code = __import__("filing_fetch.jobs.fetch_filing").main(["--config", str(config_path)])
                output = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 0)
            payload = json.loads(output)
            self.assertEqual(payload["status"], "capture_ready")
            self.assertEqual(payload["calls"], 3)  # identify + 2 resolve attempts
            self.assertEqual(payload["downloads"], 0)

    def test_failure_envelope_preserves_stage_attempts_calls_downloads(self) -> None:
        """ZR-205 READ-10: after a deadline exhaustion the failure envelope
        keeps the stage, attempt count, call count and zero-download
        evidence."""
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            locked = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "status": "failed",
                        "error_type": "db_timeout",
                        "error": "database is locked",
                    }
                ),
            )
            import io as _io

            request = json.dumps(self._request())
            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO(request)
            sys.stdout = _io.StringIO()
            now = 100.0

            def advance(seconds):
                nonlocal now
                now += seconds

            try:
                with (
                    patch("filing_fetch.adapters.transport._run_bounded_json", return_value=bounded_response(locked)),
                    patch("filing_fetch.adapters.transport.random.uniform", return_value=0.0),
                    patch("filing_fetch.clock.time.sleep", side_effect=advance) as sleep,
                    patch_filing_clock(side_effect=lambda: now),
                ):
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(
                        ["--config", str(config_path), "--timeout-seconds", "8"]
                    )
                self.assertEqual(sleep.call_args_list, [call(5.0), call(3.0)])
                output = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 2)
            payload = json.loads(output)
            self.assertEqual(payload["status"], "upstream_error")
            self.assertEqual(payload["stage"], "identify")
            self.assertEqual(payload["attempts"], 2)
            self.assertEqual(payload["calls"], 2)
            self.assertEqual(payload["downloads"], 0)

    # --- ZR-307: staged evidence survives downstream failures ---

    def test_resolution_trace_returns_none_for_none_resolution(self) -> None:
        """resolution_trace returns None for non-dict resolution."""
        self.assertIsNone(resolution_trace(None))
        self.assertIsNone(resolution_trace("not-a-dict"))

    def test_resolution_trace_extracts_request_status_reason(self) -> None:
        trace = resolution_trace(
            {
                "request_id": "urn:req:1",
                "status": "missing",
                "reason": "gap",
                "other_field": "ignored",
            }
        )
        self.assertEqual(
            trace,
            {
                "request_id": "urn:req:1",
                "status": "missing",
                "reason": "gap",
            },
        )

    def test_not_found_error_carries_resolution_trace(self) -> None:
        """The not_found error envelope includes resolution_trace with
        request_id/status/reason (ZR-307: error never swallows upstream
        evidence)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            not_reusable = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "schema_version": "1.0",
                        "status": "missing",
                        "reason": "no existing source satisfies request",
                        "request_id": "urn:wiki:missing",
                    }
                ),
                stderr="",
            )
            with patch("filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect([ok_identity, not_reusable])):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(
                        request=self._request(),
                        company_wiki_root=root,
                    )
            self.assertEqual(ctx.exception.code, "not_found")
            self.assertIsNotNone(ctx.exception.resolution_trace)
            self.assertEqual(ctx.exception.resolution_trace["request_id"], "urn:wiki:missing")
            self.assertEqual(ctx.exception.resolution_trace["status"], "missing")

    def test_handle_validation_failure_carries_resolution_trace(self) -> None:
        """When validate_handle raises, the FilingFetchError carries
        the upstream resolution trace (request_id/status) so the error
        envelope never swallows the exact-reuse evidence (ZR-307)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            ok_identity = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
            )
            bad_handle = self._handle(root)
            bad_handle["capture_ready"] = False
            bad_handle["missing_capture_fields"] = ["content_hash"]
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:wiki:reuse",
                "matches": [bad_handle],
            }
            ok_source = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(response), stderr=""
            )
            with patch("filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect([ok_identity, ok_source])):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(
                        request=self._request(),
                        company_wiki_root=root,
                    )
            self.assertEqual(ctx.exception.code, "not_found")
            self.assertIsNotNone(ctx.exception.resolution_trace)
            self.assertEqual(ctx.exception.resolution_trace["request_id"], "urn:wiki:reuse")
            self.assertEqual(ctx.exception.resolution_trace["status"], "reused_exact")

    def test_envelope_failure_includes_resolution_trace_in_output(self) -> None:
        """main() error envelope includes resolution_trace unconditionally
        when available (ZR-307)."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            config_path = Path(temporary) / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            import io as _io

            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO(json.dumps(self._request()))
            sys.stdout = _io.StringIO()
            try:
                ok_identity = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                )
                not_found = subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "schema_version": "1.0",
                            "status": "missing",
                            "reason": "gap",
                            "request_id": "urn:trace-test",
                        }
                    ),
                    stderr="",
                )
                with patch("filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect([ok_identity, not_found])):
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(["--config", str(config_path)])
                output = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 2)
            payload = json.loads(output)
            self.assertIn("resolution_trace", payload)
            self.assertEqual(payload["resolution_trace"]["request_id"], "urn:trace-test")
            self.assertEqual(payload["resolution_trace"]["status"], "missing")
            self.assertEqual(payload["downloads"], 0)

    # --- Phase 2: handle boundaries ---

    def test_published_date_equal_as_of_date_is_accepted(self) -> None:
        """published_date == as_of_date is the inclusive boundary and must pass."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            handle = self._handle(root)
            handle["published_date"] = "2026-07-18"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:edge",
                "matches": [handle],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                result = resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(result["published_date"], "2026-07-18")

    def test_relative_canonical_path_is_resolved_against_wiki_root(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            handle = self._handle(root)
            handle["canonical_path"] = "companies/report.pdf"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:relative",
                "matches": [handle],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                result = resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(result["canonical_path"], "companies/report.pdf")

    def test_bool_byte_size_is_rejected(self) -> None:
        """bool is an int subclass and must not pass as byte_size."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            bad = self._handle(root)
            bad["byte_size"] = True
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:bool-size",
                "matches": [bad],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaisesRegex(FilingFetchError, "byte_size"):
                    resolve_filing(request=self._request(), company_wiki_root=root)

    def test_single_non_dict_match_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:non-dict",
                "matches": ["x"],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "upstream_error")
            self.assertIn("exactly one", str(ctx.exception))

    def test_missing_request_id_in_resolution_is_rejected(self) -> None:
        """A resolution without request_id injects None into the handle and
        must be rejected by the new non-empty check."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                with self.assertRaises(FilingFetchError) as ctx:
                    resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(ctx.exception.code, "upstream_error")
            self.assertIn("request_id", str(ctx.exception))

    def test_handle_extra_fields_are_tolerated(self) -> None:
        """Forward compatibility: unknown handle fields must not be rejected."""
        with TemporaryDirectory() as temporary:
            root = self._wiki_root(Path(temporary), "company-wiki")
            handle = self._handle(root)
            handle["future_field"] = "future value"
            response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:extra",
                "matches": [handle],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(response), stderr=""
                ),
            ]
            with patch(
                "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
            ):
                result = resolve_filing(request=self._request(), company_wiki_root=root)
            self.assertEqual(result["future_field"], "future value")

    # --- Phase 2: CLI main() boundaries ---

    def test_main_request_file_happy_path(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            request_file = parent / "request.json"
            request_file.write_text(json.dumps(self._request()), encoding="utf-8")
            source_response = {
                "schema_version": "1.0",
                "status": "reused_exact",
                "request_id": "urn:file",
                "matches": [self._handle(root)],
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(source_response), stderr=""
                ),
            ]
            import io as _io

            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO("")  # must be ignored when --request-file is given
            sys.stdout = _io.StringIO()
            try:
                with patch(
                    "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                ):
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(
                        ["--config", str(config_path), "--request-file", str(request_file)]
                    )
                output = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 0)
            self.assertEqual(json.loads(output)["handle"]["request_id"], "urn:file")

    def test_main_request_file_invalid_json_is_request_error_exit_2(self) -> None:
        with TemporaryDirectory() as temporary:
            request_file = Path(temporary) / "request.json"
            request_file.write_text("not json", encoding="utf-8")
            import io as _io

            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO("")
            sys.stdout = _io.StringIO()
            try:
                exit_code = __import__("filing_fetch.jobs.fetch_filing").main(["--request-file", str(request_file)])
                output = sys.stdout.getvalue()
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 2)
            payload = json.loads(output)
            self.assertEqual(payload["status"], "request_error")
            self.assertFalse(payload["retryable"])

    def test_main_empty_stdin_is_request_error_exit_2(self) -> None:
        import io as _io

        original_stdin, original_stdout = sys.stdin, sys.stdout
        sys.stdin = _io.StringIO("")
        sys.stdout = _io.StringIO()
        try:
            exit_code = __import__("filing_fetch.jobs.fetch_filing").main([])
            output = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = original_stdin, original_stdout
        self.assertEqual(exit_code, 2)
        self.assertEqual(json.loads(output)["status"], "request_error")

    def test_main_allow_download_flag_builds_ensure_command(self) -> None:
        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            config_path = parent / "company_wiki.json"
            config_path.write_text(
                json.dumps({"schema_version": "1.0", "company_wiki_root": str(root)}),
                encoding="utf-8",
            )
            ensure = {
                "resolution": {
                    "schema_version": "1.0",
                    "status": "reused_exact",
                    "request_id": "urn:ensure",
                    "matches": [self._handle(root)],
                }
            }
            completed = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(self._identity_response()), stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(ensure), stderr=""
                ),
            ]
            import io as _io

            original_stdin, original_stdout = sys.stdin, sys.stdout
            sys.stdin = _io.StringIO(json.dumps(self._request()))
            sys.stdout = _io.StringIO()
            try:
                with patch(
                    "filing_fetch.adapters.transport._run_bounded_json", side_effect=bounded_side_effect(completed)
                ) as run:
                    exit_code = __import__("filing_fetch.jobs.fetch_filing").main(
                        ["--config", str(config_path), "--allow-download"]
                    )
            finally:
                sys.stdin, sys.stdout = original_stdin, original_stdout
            self.assertEqual(exit_code, 0)
            ensure_command = run.call_args_list[1].args[0]
            self.assertIn("ensure", ensure_command)
            self.assertIn("--allow-download", ensure_command)

    # --- Config-driven handle path allowance (ADR-008 Strategy B) ---

    def test_validate_handle_accepts_configured_allowed_root(self) -> None:
        """A handle inside a configured allowed root (e.g. the dayu portfolio)
        passes the path fence."""
        from filing_fetch.transport.filing_contracts import validate_handle

        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            portfolio = parent / "portfolio"
            portfolio.mkdir(parents=True)
            payload = b"portfolio filing bytes"
            target = portfolio / "6082" / "annual.pdf"
            target.parent.mkdir(parents=True)
            target.write_bytes(payload)
            handle = self._handle(root)
            handle["canonical_path"] = str(target)
            handle["snapshot_sha256"] = hashlib.sha256(payload).hexdigest()
            handle["byte_size"] = len(payload)

            validate_handle(
                handle,
                self._request(),
                root,
                allowed_roots=[portfolio],
            )  # must not raise

    def test_validate_handle_rejects_outside_configured_allowance(self) -> None:
        """A handle outside every configured allowed root is rejected."""
        from filing_fetch.transport.filing_contracts import validate_handle

        with TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self._wiki_root(parent, "company-wiki")
            portfolio = parent / "portfolio"
            portfolio.mkdir(parents=True)
            payload = b"portfolio filing bytes"
            target = portfolio / "6082" / "annual.pdf"
            target.parent.mkdir(parents=True)
            target.write_bytes(payload)
            handle = self._handle(root)
            handle["canonical_path"] = str(target)
            handle["snapshot_sha256"] = hashlib.sha256(payload).hexdigest()
            handle["byte_size"] = len(payload)

            with self.assertRaisesRegex(FilingFetchError, "outside"):
                validate_handle(
                    handle,
                    self._request(),
                    root,
                    allowed_roots=[root / "companies"],
                )


if __name__ == "__main__":
    unittest.main()
