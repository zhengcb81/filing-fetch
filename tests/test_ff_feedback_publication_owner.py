"""Runtime feedback delivery keeps every distinct failure visible and recoverable.

Each case uses one real feedback call against real filesystem faults (a file or
occupied slot where a writable slot is required). No mocks, no business writes.
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from feedback_sink_faults import assert_sink_failures, mkdir_fault
from filing_fetch.transport.ff_feedback_packets import FEEDBACK_FIELDS
from filing_fetch.transport.ff_runtime_feedback import (
    CliDiagnostics,
    FeedbackRouting,
    cause_details,
    identity,
    publish,
    warn_diagnostic_unavailable,
)

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def deviation_row(run_id="publication-owner", check_id="job-outcome"):
    base = identity(run_id, 1, "probe/step", "ff-probe/1", "ff-cli/1", labels={})
    return dict(base, check_id=check_id, expected="completed", actual="owner_failure",
                disposition="deviation", issue_key="owner_failure")


def marker_key(row):
    return tuple(row[field] for field in FEEDBACK_FIELDS)


def packet_name(key, phase):
    label = json.dumps([*key, phase], separators=(",", ":"), ensure_ascii=True)
    return "feedback-" + uuid.uuid5(uuid.NAMESPACE_URL, label).hex


def real_detail(root):
    """A diagnostic built from a real failing write inside the case root."""
    (root / "selfcheck").write_bytes(b"blocked")
    try:
        (root / "selfcheck" / "deeper").mkdir(parents=True)
    except OSError as error:
        return cause_details(error, reason="owner_failure")
    raise AssertionError("the selfcheck write was expected to fail")


def block_as_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"blocked-destination")
    return path


def alarms(stderr):
    return [line for line in stderr.splitlines() if line.startswith("warning: filing-fetch ")]


def alarm_components(stderr):
    return [line.split(" unavailable", 1)[0].removeprefix("warning: filing-fetch ").strip()
            for line in alarms(stderr)]


def delivered_names(root):
    return sorted(path.name for path in root.rglob("*"))


def test_simultaneous_runtime_log_and_delivery_failures_are_both_visible(tmp_path, capsys):
    native = block_as_file(tmp_path / "native")
    override = block_as_file(tmp_path / "override")
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    offered = publish([deviation_row()], jobs_dir=native, detail=real_detail(tmp_path),
                      diagnostics=diagnostics, routing=FeedbackRouting(override=override))

    stderr = capsys.readouterr().err
    assert offered is False
    # Fault order: the journal is attempted before the packet destinations.
    assert_sink_failures(stderr, [
        ("runtime log", mkdir_fault(override / "logs")),
        ("runtime log", mkdir_fault(native / "logs")),
        ("feedback publication", mkdir_fault(override)),
        ("feedback publication", mkdir_fault(native / "observations")),
    ])
    assert native.read_bytes() == b"blocked-destination"
    assert override.read_bytes() == b"blocked-destination"
    assert list(tmp_path.rglob("*.jsonl")) == [] and not (native / "logs").exists()


def test_distinct_causes_within_one_failed_delivery_are_both_visible(tmp_path, capsys):
    native = tmp_path / "native"
    observations = native / "observations"
    observations.mkdir(parents=True)
    row = deviation_row()
    occupied = observations / (packet_name(marker_key(row), "complete") + ".cause.json")
    occupied.mkdir()
    override = block_as_file(tmp_path / "override")
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    offered = publish([row], jobs_dir=native, detail=real_detail(tmp_path),
                      diagnostics=diagnostics, routing=FeedbackRouting(override=override))

    assert offered is False
    stderr = capsys.readouterr().err
    assert alarm_components(stderr) == ["feedback publication", "feedback detail"], stderr
    assert "(FileExistsError)" in alarms(stderr)[0]
    with pytest.raises(OSError) as original:
        occupied.read_bytes()
    assert f"({type(original.value).__name__})" in alarms(stderr)[1]
    assert occupied.is_dir() and not list(occupied.iterdir())
    assert override.read_bytes() == b"blocked-destination"


def test_single_destination_failure_reports_the_original_cause(tmp_path, capsys):
    native = tmp_path / "native"
    native.mkdir()
    block_as_file(native / "logs")
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    offered = publish([deviation_row()], jobs_dir=native, detail=real_detail(tmp_path),
                      diagnostics=diagnostics, routing=FeedbackRouting())

    stderr = capsys.readouterr().err
    assert offered is True
    assert alarm_components(stderr) == ["runtime log"]
    assert "(FileExistsError)" in alarms(stderr)[0]
    family = sorted(path.name for path in (native / "observations").glob("feedback-*"))
    assert [name.split(".", 1)[1] for name in family] == [
        "cause.json", "jsonl", "ready", "sent",
    ]
    assert not (native / "logs" / "runtime-errors.jsonl").exists()


def test_fallback_delivery_stays_silent_and_never_redelivers(tmp_path, capsys):
    override = block_as_file(tmp_path / "override")
    native = tmp_path / "native"
    native.mkdir()
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    first = publish([deviation_row()], jobs_dir=native, detail=real_detail(tmp_path),
                    diagnostics=diagnostics, routing=FeedbackRouting(override=override))
    after_first = delivered_names(native)
    second = publish([deviation_row()], jobs_dir=native, detail=real_detail(tmp_path),
                     diagnostics=diagnostics, routing=FeedbackRouting(override=override))

    assert (first, second) == (True, True)
    assert capsys.readouterr().err == ""  # fallback success keeps the business surface silent
    assert delivered_names(native) == after_first  # zero redelivery
    assert override.read_bytes() == b"blocked-destination"
    assert any(name.endswith(".jsonl") for name in after_first)
    assert (native / "logs" / "runtime-errors.jsonl").is_file()


def test_cold_read_returns_the_original_end_state(tmp_path, capsys):
    override = block_as_file(tmp_path / "override")
    native = tmp_path / "native"
    native.mkdir()
    row = deviation_row(run_id="cold-original")
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    assert publish([row], jobs_dir=native, detail=real_detail(tmp_path),
                   diagnostics=diagnostics, routing=FeedbackRouting(override=override))
    capsys.readouterr()
    observations = native / "observations"
    packet, = observations.glob("feedback-*.jsonl")
    rows = [json.loads(line) for line in packet.read_text(encoding="ascii").splitlines()]
    assert rows[0]["run_id"] == "cold-original" and rows[0]["disposition"] == "deviation"
    clean = {key: value for key, value in os.environ.items() if not key.startswith("RESEARCH_FEEDBACK_")}
    cold = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "ff_job_feedback.py"),
         "get-diagnostic", rows[0]["details_ref"], "--observations-dir", str(observations)],
        capture_output=True, text=True, encoding="utf-8", cwd=tmp_path, timeout=60, env=clean,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert cold.returncode == 0, cold.stderr
    detail = json.loads(cold.stdout)
    assert detail["reason"] == "owner_failure"
    assert (detail["owner"], detail["run_id"]) == ("filing-fetch", "cold-original")


def test_same_failure_across_destinations_is_deduped(tmp_path, capsys):
    native = tmp_path / "native"
    native.mkdir()
    block_as_file(native / "observations")
    override = block_as_file(tmp_path / "override")
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    offered = publish([deviation_row()], jobs_dir=native, detail=real_detail(tmp_path),
                      diagnostics=diagnostics, routing=FeedbackRouting(override=override))

    stderr = capsys.readouterr().err
    assert offered is False
    assert alarm_components(stderr) == ["feedback publication"]  # same class on both legs: one line
    rows = (native / "logs" / "runtime-errors.jsonl").read_text(encoding="ascii").splitlines()
    assert json.loads(rows[-1])["checks"][0]["actual"] == "owner_failure"


def test_detail_loss_after_fallback_delivery_alarms_once_and_business_continues(tmp_path, capsys):
    observations = tmp_path / "native" / "observations"
    observations.mkdir(parents=True)
    row = deviation_row(check_id="execution-outcome")
    occupied = observations / (packet_name(marker_key(row), "complete") + ".cause.json")
    occupied.mkdir()
    override = block_as_file(tmp_path / "override")
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")

    offered = publish([row], jobs_dir=tmp_path / "native", detail=real_detail(tmp_path),
                      diagnostics=diagnostics, routing=FeedbackRouting(override=override))

    stderr = capsys.readouterr().err
    assert offered is True
    assert alarm_components(stderr) == ["feedback detail"]
    packet, = observations.glob("feedback-*.jsonl")
    assert "details_ref" not in packet.read_text(encoding="ascii")
    assert occupied.is_dir() and not list(occupied.iterdir())
    assert override.read_bytes() == b"blocked-destination"


def test_each_destination_holds_its_own_independent_content(tmp_path, capsys):
    override = tmp_path / "override"
    override.mkdir()
    native = tmp_path / "native"
    native.mkdir()

    assert publish([deviation_row(run_id="first-original")], jobs_dir=native, detail=real_detail(tmp_path),
                   diagnostics=CliDiagnostics("probe", (), "ff-cli/1"),
                   routing=FeedbackRouting(override=override))
    assert capsys.readouterr().err == ""
    # The primary inbox holds packet and journal; the native root stays untouched.
    override_packet, = override.glob("feedback-*.jsonl")
    assert [json.loads(line)["run_id"] for line in override_packet.read_text(encoding="ascii").splitlines()] == [
        "first-original",
    ]
    override_row, = [json.loads(line) for line in
                     (override / "logs" / "runtime-errors.jsonl").read_text(encoding="ascii").splitlines()]
    assert override_row["run_id"] == "first-original"
    assert not list(native.glob("observations/feedback-*")) and not (native / "logs").exists()

    # Without a configured primary inbox the native root takes its own delivery.
    assert publish([deviation_row(run_id="second-original")], jobs_dir=native, detail=real_detail(tmp_path),
                   diagnostics=CliDiagnostics("probe", (), "ff-cli/1"),
                   routing=FeedbackRouting())
    assert capsys.readouterr().err == ""
    native_packet, = (native / "observations").glob("feedback-*.jsonl")
    assert [json.loads(line)["run_id"] for line in native_packet.read_text(encoding="ascii").splitlines()] == [
        "second-original",
    ]
    native_row, = [json.loads(line) for line in
                   (native / "logs" / "runtime-errors.jsonl").read_text(encoding="ascii").splitlines()]
    assert native_row["run_id"] == "second-original"
    # The two destinations never mix content: the primary keeps only the first
    # occurrence, the native root only the second.
    assert override_packet.read_text(encoding="ascii").count('"first-original"') >= 1
    assert "second-original" not in override_packet.read_text(encoding="ascii")
    assert native_packet.read_text(encoding="ascii").count('"second-original"') >= 1
    assert "first-original" not in native_packet.read_text(encoding="ascii")


def test_public_command_reports_both_sink_failures_at_the_public_entry(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    block_as_file(jobs / "logs")
    block_as_file(jobs / "observations")
    override = block_as_file(tmp_path / "override")
    clean = {key: value for key, value in os.environ.items() if not key.startswith("RESEARCH_FEEDBACK_")}

    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "ff_job.py"), "--jobs-dir", str(jobs), "submit"],
        input="[]", capture_output=True, text=True, encoding="utf-8", cwd=tmp_path, timeout=60,
        env={**clean, "RESEARCH_FEEDBACK_DIR": str(override)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "request_error"
    # Fault order through the public entry: journal first, then packet delivery.
    assert_sink_failures(result.stderr, [
        ("runtime log", mkdir_fault(override / "logs")),
        ("runtime log", mkdir_fault(jobs / "logs")),
        ("feedback publication", mkdir_fault(override)),
        ("feedback publication", mkdir_fault(jobs / "observations")),
    ])
    assert str(tmp_path) not in result.stderr and "blocked-destination" not in result.stderr
    assert override.read_bytes() == b"blocked-destination"
    assert (jobs / "observations").read_bytes() == b"blocked-destination"
    assert not (jobs / "jobs").exists()  # No F4 work is created by the optional layer.


def test_same_failure_is_deduped_but_each_new_class_stays_visible(tmp_path, capsys):
    diagnostics = CliDiagnostics("probe", (), "ff-cli/1")
    scope = {"run_id": "dedup-scope", "attempt_id": "1", "step_id": "probe/step"}
    blocked = block_as_file(tmp_path / "blocked")
    for _ in range(2):
        try:
            blocked.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            warn_diagnostic_unavailable("runtime log", error, scope=scope, diagnostics=diagnostics)
    third_class = None
    try:
        (blocked / "under").read_bytes()
    except OSError as error:
        third_class = type(error).__name__
        warn_diagnostic_unavailable("runtime log", error, scope=scope, diagnostics=diagnostics)

    lines = alarms(capsys.readouterr().err)
    assert len(lines) == 2  # same class once, the new class once
    assert "(FileExistsError)" in lines[0]
    assert third_class is not None and third_class != "FileExistsError"
    assert f"({third_class})" in lines[1]


def test_two_unwritable_detail_slots_report_both_causes_in_order(tmp_path, capsys):
    primary = tmp_path / "override"
    native = tmp_path / "native"
    native_inbox = native / "observations"
    primary.mkdir()
    native_inbox.mkdir(parents=True)
    row = deviation_row()
    name = packet_name(marker_key(row), "complete") + ".cause.json"
    (primary / name).mkdir()
    (native_inbox / name).write_text("{}", encoding="ascii")
    with pytest.raises(OSError) as first:
        (primary / name).read_bytes()

    assert not publish([row], jobs_dir=native, detail=real_detail(tmp_path),
                       routing=FeedbackRouting(override=primary))
    stderr = capsys.readouterr().err
    assert alarm_components(stderr) == ["feedback detail", "feedback detail"]
    assert f"({type(first.value).__name__})" in alarms(stderr)[0]
    assert "(DetailUnavailable)" in alarms(stderr)[1]
    assert (native_inbox / name).read_bytes() == b"{}"
    assert not list(tmp_path.rglob("*.ready"))


def test_explicit_sidecar_with_a_healthy_fallback_keeps_its_detail(tmp_path, capsys):
    primary = block_as_file(tmp_path / "blocked-override")
    native = tmp_path / "native"
    sidecar = tmp_path / "sidecar.jsonl"
    assert publish([deviation_row()], jobs_dir=native, file=sidecar, detail=real_detail(tmp_path),
                   routing=FeedbackRouting(override=primary))
    assert capsys.readouterr().err == ""
    row = json.loads(sidecar.read_text(encoding="ascii"))
    name = row["details_ref"].rsplit("/", 1)[1] + ".cause.json"
    assert json.loads((native / "observations" / name).read_text(encoding="ascii"))["reason"] == "owner_failure"
    assert not list(tmp_path.rglob("*.ready"))


@pytest.mark.parametrize("block_native", [True, False])
def test_explicit_write_reason_depends_on_final_delivery(tmp_path, capsys, block_native):
    sidecar = tmp_path / "sidecar"
    sidecar.mkdir()
    native = tmp_path / "native"
    observations = native / "observations"
    if block_native:
        block_as_file(observations)
    with pytest.raises(OSError) as sidecar_error:
        with sidecar.open("ab+"):
            pass

    result = publish([deviation_row()], jobs_dir=native, file=sidecar,
                     routing=FeedbackRouting())
    stderr = capsys.readouterr().err
    if block_native:
        with pytest.raises(OSError) as native_error:
            observations.mkdir(exist_ok=True)
        assert result is False
        assert alarm_components(stderr) == ["feedback publication", "feedback publication"]
        assert f"({type(sidecar_error.value).__name__})" in alarms(stderr)[0]
        assert f"({type(native_error.value).__name__})" in alarms(stderr)[1]
        assert not list(tmp_path.rglob("*.ready"))
    else:
        assert result is True
        assert stderr == ""
        assert len(list(observations.glob("*.ready"))) == 1
    assert list(sidecar.iterdir()) == []
