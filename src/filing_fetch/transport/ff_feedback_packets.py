"""Read and publish native feedback packets through their owning file protocol."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from filing_fetch.transport.ff_persistence import (
    acquire_file_lock,
    atomic_write_json,
    atomic_write_text,
    owner_io_path,
    separate_partial_line,
)
from filing_fetch.transport.ff_runtime_log import caller_coordinates, redact_diagnostic


FEEDBACK_FIELDS = ("owner", "run_id", "attempt_id", "step_id")


def feedback_value_digest(value: object) -> str:
    """Hash a deterministic native feedback request or operation coordinate."""
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def feedback_wire(row):
    """Project safe coordinates for newly emitted evidence or a public diagnostic reply."""
    run_id, attempt_id = caller_coordinates(row["run_id"], row["attempt_id"])
    return dict(row, run_id=run_id, attempt_id=attempt_id)


def _text(rows):
    return "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in rows)


def write_explicit(file, rows):
    """Append to the caller's sidecar once, allowing its owner to diagnose an I/O failure."""
    with owner_io_path(Path(file)).open("ab+") as stream:
        separate_partial_line(stream)
        stream.write(_text(rows).encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())


def offer_explicit(file, rows):
    """Preserve the published boolean acknowledgment."""
    try:
        write_explicit(file, rows)
        return True
    except OSError:
        return False


def _packet_name(marker_key, phase):
    key = json.dumps([*marker_key, phase], separators=(",", ":"), ensure_ascii=True)
    return "feedback-" + uuid.uuid5(uuid.NAMESPACE_URL, key).hex


def read_native_diagnostic(name, directories):
    """Return the first readable diagnostic bound to this occurrence."""
    unreadable = None
    for root in directories:
        try:
            value = json.loads(owner_io_path(root / (name + ".cause.json")).read_bytes())
            if not isinstance(value, dict) or value.get("schema_version") != "ff-failure-detail/1":
                raise ValueError("invalid diagnostic schema")
            key = tuple(value.get(field) for field in FEEDBACK_FIELDS)
            if key[0] != "filing-fetch" or not all(isinstance(part, str) and part for part in key):
                raise ValueError("diagnostic occurrence does not match reference")
            if name not in {_packet_name(key, "started"), _packet_name(key, "complete")}:
                packet = _read_packet(root, name)
                if (packet is None or packet.started or not _packet_links_detail(packet)
                        or feedback_wire(dict(zip(FEEDBACK_FIELDS, packet.header))) != dict(zip(FEEDBACK_FIELDS, key))):
                    raise ValueError("diagnostic occurrence does not match reference")
            return value, None
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as error:
            unreadable = error
    return None, unreadable


def read_cli_failure(observation, directories):
    """Project only the occurrence and usage that the original CLI left at its owner."""
    operation, _, invocation = observation["step_id"].partition("/")
    if (not invocation or observation.get("evidence_ref") != f"ff-cli/1/{invocation}"
            or observation.get("check_id") != "execution-outcome"):
        return None
    header = tuple(observation[field] for field in FEEDBACK_FIELDS)
    canonical = _packet_name(header, "complete")
    reference = observation.get("details_ref")
    if not isinstance(reference, str) or not re.fullmatch(r"ff-diagnostic/1/feedback-[a-f0-9]{32}", reference):
        return None
    name = reference.rsplit("/", 1)[-1]
    for root in directories:
        if name != canonical:
            packet = _read_packet(root, name)
            if (packet is None or packet.header != header or not _matches_phase(packet, observation, started=False)):
                continue
        detail, _ = read_native_diagnostic(name, [root])
        if detail is None or detail.get("reason") != observation.get("actual"):
            continue
        known = _recorded_no_dispatch(root, name, observation)
        return {
            "operation": operation, "outcome": detail["reason"], "diagnostic_ref": reference,
            "invocation_usage": {"provider_started": False if known else None,
                                 "cost_state": "not_applicable" if known else "unknown"},
            "target_job_cost_state": "unknown",
        }
    return None


def _recorded_no_dispatch(root, name, observation):
    pairs = {"provider-start": set(), "provider-usage": set()}
    scope = (*FEEDBACK_FIELDS, "evidence_ref")
    packet = _read_packet(root, name)
    if packet is None or not _matches_phase(packet, observation, started=False):
        return False
    for row in packet.rows:
        check = row["check_id"]
        if check in pairs and all(row.get(field) == observation[field] for field in scope):
            pairs[check].add(row["actual"])
    return pairs == {"provider-start": {"not_started"}, "provider-usage": {"not_applicable"}}


@dataclass(frozen=True)
class _DeliveredPacket:
    root: Path
    name: str
    header: tuple
    rows: list[dict]
    started: bool


_OBSERVATION_REQUIRED = (*FEEDBACK_FIELDS, "check_id", "expected", "actual")
_OBSERVATION_OPTIONAL = (
    "origin_owner", "issue_key", "version", "evidence_ref", "details_ref", "parent_step_id",
    "disposition", "original_occurrence_id", "terminal_check_id",
)
_DISPOSITIONS = {"expected", "unknown", "deviation"}
_REFUSAL_CODE = re.compile(r"[a-z][a-z0-9_-]{0,80}")


def _unique_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate observation field")
        result[name] = value
    return result


def _observed_row(line):
    value = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(value, dict) or value.get("schema_version") != "feedback-observation/1":
        raise ValueError("unsupported observation")
    row = {}
    for key in (*_OBSERVATION_REQUIRED, *_OBSERVATION_OPTIONAL):
        item = value.get(key)
        if key in _OBSERVATION_OPTIONAL and item is None:
            continue
        if not isinstance(item, str) or not item.strip():
            raise ValueError("invalid observation field")
        row[key] = item
    row.setdefault("origin_owner", row["owner"])
    if "disposition" not in row:
        row["disposition"] = ("unknown" if "unknown" in (row["expected"], row["actual"]) else
                              "expected" if row["expected"] == row["actual"] else "deviation")
    if row["disposition"] not in _DISPOSITIONS:
        raise ValueError("invalid observation disposition")
    code = value.get("refusal_code")
    if isinstance(code, str) and _REFUSAL_CODE.fullmatch(code):
        row["refusal_code"] = code
    return row


def _declared_details_match(marker, packet, rows):
    references = {row["details_ref"] for row in rows if "details_ref" in row}
    declared = marker.get("details")
    if type(declared) is not int or declared < len(references):
        return False
    if not declared and "details_sha256" not in marker:
        return True

    identities = set()
    digest = hashlib.sha256()
    sidecar = packet.with_name(packet.name + ".details.jsonl")
    with sidecar.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                return False
            detail = json.loads(line, object_pairs_hook=_unique_fields)
            identity = detail.get("details_id") if isinstance(detail, dict) else None
            if not isinstance(identity, str) or not identity or identity in identities:
                return False
            identities.add(identity)
            digest.update(line)
    return (len(identities) == declared and references <= identities
            and ("details_sha256" not in marker or digest.hexdigest() == marker["details_sha256"]))


def _declared_bundle_matches(marker, packet, body, rows):
    """Check the declarations consumed by feedback-delivery-ready/1."""
    return (marker.get("observations") == len(rows)
            and marker.get("step_ids") == sorted({row["step_id"] for row in rows})
            and ("observations_sha256" not in marker
                 or hashlib.sha256(body).hexdigest() == marker["observations_sha256"])
            and _declared_details_match(marker, packet, rows))


def _marker_matches(content, packet, body, rows):
    marker = json.loads(content, object_pairs_hook=_unique_fields)
    if not isinstance(marker, dict):
        return False
    identity_fields = ("owner", "origin_owner", "run_id", "attempt_id", "step_id", "check_id")
    if any(marker.get(field, row[field]) != row[field] for row in rows for field in identity_fields):
        return False
    if "occurrence_id" in marker:
        identities = {
            hashlib.sha256(json.dumps([row[field] for field in identity_fields], ensure_ascii=True,
                                      separators=(",", ":")).encode("ascii")).hexdigest()
            for row in rows
        }
        occurrence = marker["occurrence_id"]
        if not isinstance(occurrence, str) or identities != {occurrence}:
            return False
    # Legacy and consumed ready markers have no bundle declaration.
    return (marker.get("schema_version") != "feedback-delivery-ready/1"
            or _declared_bundle_matches(marker, packet, body, rows))


def _read_packet(root, name):
    try:
        packet = owner_io_path(root / (name + ".jsonl"))
        body = packet.read_bytes()
        if not body.endswith(b"\n"):
            return None
        rows = [_observed_row(line) for line in body.splitlines() if line.strip()]
        if not rows or rows[0]["owner"] != "filing-fetch":
            return None
        header = tuple(rows[0][key] for key in FEEDBACK_FIELDS)
        observed = {}
        for row in rows:
            if tuple(row[key] for key in FEEDBACK_FIELDS) != header:
                return None
            occurrence = row["origin_owner"], row["check_id"]
            prior = observed.setdefault(occurrence, row)
            if row != prior:
                return None
        ready = packet.with_suffix(".ready")
        try:
            content = ready.read_bytes()
        except FileNotFoundError:
            content = b""
        if content and not _marker_matches(content, packet, body, list(observed.values())):
            return None
    except (OSError, ValueError, RecursionError):
        return None
    started = all(row["check_id"] == "action-started" for row in rows)
    return _DeliveredPacket(root, name, header, rows, started)


def _matches_phase(packet, source, *, started):
    if packet is None or packet.started != started:
        return False
    evidence = source.get("evidence_ref")
    origin = source.get("origin_owner", source["owner"])
    if not evidence or any(row.get("evidence_ref") != evidence or row["origin_owner"] != origin for row in packet.rows):
        return False
    check_id = source["check_id"]
    if started:
        return any(
            row["check_id"] == "action-started" and row["expected"] == row["actual"] == "started"
            and row["disposition"] == "expected" and "refusal_code" not in row
            and row.get("terminal_check_id") == source.get("terminal_check_id")
            for row in packet.rows
        )
    if check_id == "action-started":
        return any(
            row["check_id"] == source.get("terminal_check_id") and row["expected"] in {"completed", "terminal"}
            and row["actual"] not in {"started", "pending", "running", "unconfirmed"}
            for row in packet.rows
        )
    return any(
        (row["check_id"], row["expected"], row["actual"]) ==
        (check_id, source["expected"], source["actual"])
        for row in packet.rows
    )


def _occupied(root, name, header):
    for extension in (".jsonl", ".pending", ".process"):
        try:
            owner_io_path(root / (name + extension)).lstat()
        except FileNotFoundError:
            continue
        return True
    # A same-scope FF marker can survive loss of its packet. Reopen its
    # original slot while leaving genuinely conflicting history untouched.
    try:
        marker = owner_io_path(root / (name + ".ready")).read_bytes()
        return bool(marker) and json.loads(marker, object_pairs_hook=_unique_fields) != dict(zip(FEEDBACK_FIELDS, header))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        return True


def _packet_slot(root, header, source, *, started):
    phase = "started" if started else "complete"
    number = 0
    while True:
        name = _packet_name(header, phase if not number else f"{phase}/recovery/{number}")
        packet = _read_packet(root, name)
        if packet is not None and packet.header == header and _matches_phase(packet, source, started=started):
            return name, packet
        if not _occupied(root, name, header):
            return name, None
        number += 1


def find_packet(row, directories, *, started):
    original = tuple(row[key] for key in FEEDBACK_FIELDS)
    normalized = feedback_wire(row)
    current = tuple(normalized[key] for key in FEEDBACK_FIELDS)
    for header in dict.fromkeys((original, current)):
        for root in directories:
            try:
                _, packet = _packet_slot(root, header, row, started=started)
            except OSError:
                continue
            if packet is not None:
                return packet
    return None


def _packet_links_detail(packet):
    return any(row.get("details_ref") == "ff-diagnostic/1/" + packet.name for row in packet.rows)


def restore_native_detail(packet, detail):
    # A detail is optional. It can be restored at its existing locator, but
    # neither an unavailable detail nor a failed repair reopens the event.
    if not isinstance(detail, dict) or not _packet_links_detail(packet):
        return
    marker = feedback_wire(dict(zip(FEEDBACK_FIELDS, packet.header)))
    root = owner_io_path(packet.root)
    destination = root / (packet.name + ".cause.json")
    with acquire_file_lock(root / ".delivery.lock", 0.7):
        try:
            destination.lstat()
        except FileNotFoundError:
            atomic_write_json(destination, {**redact_diagnostic(detail), **marker})


def _with_detail(rows, name, *, detail_for_all):
    return [
        dict(row, details_ref="ff-diagnostic/1/" + name)
        if detail_for_all or row.get("disposition") == "deviation" or "refusal_code" in row else row
        for row in rows
    ]


def _save_detail(root, name, marker, detail):
    destination = owner_io_path(root / (name + ".cause.json"))
    value = {**redact_diagnostic(detail), **marker}
    try:
        original = json.loads(destination.read_bytes(), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        atomic_write_json(destination, value)
        return True
    except (ValueError, RecursionError):
        return False
    return original == value


class DetailUnavailable(OSError):
    """A new terminal may retry a different diagnostics destination."""


def write_packet(root, marker_key, marker, group, prefix, frozen, *, detail, detail_for_all, started):
    root = owner_io_path(root)
    root.mkdir(parents=True, exist_ok=True)
    # The lock covers classification and the name choice. A corrupt file reserves
    # its historical name but cannot acknowledge a different phase or outcome.
    with acquire_file_lock(root / ".delivery.lock", 0.7):
        if started and _packet_slot(root, marker_key, group[0], started=False)[1] is not None:
            return
        name, previous = _packet_slot(root, marker_key, group[0], started=started)
        if previous is not None:
            return
        packet = root / (name + ".jsonl")
        if detail is not None:
            try:
                saved = _save_detail(root, name, marker, detail)
            except OSError as error:
                raise DetailUnavailable("native diagnostic could not be saved") from error
            if not saved:
                raise DetailUnavailable("native diagnostic slot already contains history")
            group = _with_detail(group, name, detail_for_all=detail_for_all)
        atomic_write_text(packet, _text([*prefix, *group]))
        ready = packet.with_suffix(".ready")
        if not ready.exists():
            atomic_write_json(ready, marker)
        sent = packet.with_suffix(".sent")
        if frozen and not sent.exists():
            atomic_write_text(sent, "")
        if prefix:
            _, initial = _packet_slot(root, marker_key, prefix[0], started=True)
            if initial is not None:
                start = root / initial.name
                start.with_suffix(".ready").unlink(missing_ok=True)
                start.with_suffix(".jsonl").unlink(missing_ok=True)



def stage_explicit_detail(root, marker_key, marker, group, detail, *, detail_for_all, started):
    """Stage an optional detail before an explicit sidecar is offered."""
    name = _packet_name(marker_key, "started" if started else "complete")
    root = owner_io_path(root)
    root.mkdir(parents=True, exist_ok=True)
    with acquire_file_lock(root / ".delivery.lock", 0.7):
        if _occupied(root, name, marker_key) or not _save_detail(root, name, marker, detail):
            return None
        return _with_detail(group, name, detail_for_all=detail_for_all)
