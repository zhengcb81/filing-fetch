"""The financial statements service consumes a domain port in a fresh process."""

from pathlib import Path
import subprocess
import sys


def test_statement_usecase_calls_a_protocol_without_loading_transport(tmp_path):
    src = Path(__file__).resolve().parents[2] / "src"
    program = """
from importlib.abc import MetaPathFinder
import sys

sys.path.insert(0, sys.argv[1])
class ExcludeAdapters(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"filing_fetch.statements.ff_financial_statements", "filing_fetch.transport.ff_process_transport", "filing_fetch.transport.ff_configuration"}:
            raise ImportError("blocked adapter: " + fullname)

sys.meta_path.insert(0, ExcludeAdapters())
try:
    import filing_fetch.transport.ff_process_transport as ff_process_transport
except ImportError as error:
    assert str(error) == "blocked adapter: filing_fetch.transport.ff_process_transport"
else:
    raise AssertionError("negative adapter control did not run")

from filing_fetch.transport.ff_errors import FilingFetchError
from filing_fetch.statements.ff_statement_usecase import read_statements

class PublicPort:
    __slots__ = ("calls",)
    def __init__(self):
        self.calls = []
    def retrieve(self, request, *, timeout_seconds, before_dispatch, on_child_exit):
        self.calls.append((request, timeout_seconds))
        if before_dispatch is not None:
            before_dispatch()
        if on_child_exit is not None:
            on_child_exit(0, True)
        return {"schema_version": "financial-statements-response/1", "status": "partial",
                "statements": [{"statement_type": "cash_flow", "status": "complete"}]}

port = PublicPort()
request = {"schema_version": "financial-statements-request/1", "company_query": "Synthetic issuer",
           "intent": "reuse_only", "statements": ["cash_flow"]}
events = []
actual = read_statements(
    request=request, port=port, timeout_seconds=17,
    before_dispatch=lambda: events.append("dispatch"),
    on_child_exit=lambda *args: events.append(args),
)
assert actual["status"] == "partial" and actual["statements"][0]["statement_type"] == "cash_flow"
assert port.calls == [(request, 17)] and events == ["dispatch", (0, True)]
try:
    read_statements(request={**request, "statements": ["invalid"]}, port=port)
except FilingFetchError as error:
    assert error.code == "request_error"
else:
    raise AssertionError("expected request refusal")
assert len(port.calls) == 1
for seconds in (float("nan"), float("inf"), 10 ** 400):
    unsafe = {
        **request, "intent": "fetch_if_missing",
        "acquisition_limits": {"max_bytes": 256, "timeout_seconds": seconds, "max_cost_usd": "0.00"},
    }
    try:
        read_statements(request=unsafe, port=port)
    except FilingFetchError as error:
        assert error.code == "request_error" and "acquisition_limits.timeout_seconds" in str(error)
    else:
        raise AssertionError("a nonrepresentable time limit reached the owner")
assert len(port.calls) == 1
"""
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(src)], cwd=tmp_path,
        capture_output=True, text=True, check=False, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert child.returncode == 0, child.stderr
