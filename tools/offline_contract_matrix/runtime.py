"""Owned scratch, synthetic startup environment and absolute process deadlines."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import site
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import cast


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SRC = Path(__file__).resolve().parents[2] / "src"
if importlib.util.find_spec("filing_fetch") is None and SRC.is_dir():
    site.addsitedir(str(SRC))
import filing_fetch.transport.ff_process_transport as process_transport  # noqa: E402
from filing_fetch.transport.ff_redaction import redact_text as redact_text  # noqa: E402

_LOGGER = logging.getLogger("filing_fetch.offline_matrix.runtime")


class DeadlineExceeded(TimeoutError):
    pass


class Deadline:
    def __init__(self, seconds: float = 180, *, end: float | None = None):
        self.end = time.monotonic() + seconds if end is None else end

    def remaining(self) -> float:
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise DeadlineExceeded("absolute deadline exhausted")
        return remaining

    def case(self, seconds: float = 30) -> Deadline:
        self.remaining()
        return Deadline(end=min(self.end, time.monotonic() + seconds))


def _reparse(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _checked_parent(path: Path, protected: tuple[Path, ...]) -> Path:
    absolute = path.absolute()
    for ancestor in (absolute, *absolute.parents):
        if ancestor.exists() and _reparse(ancestor):
            raise ValueError(f"owned parent contains a link/reparse point: {ancestor}")
    resolved = absolute.resolve()
    if resolved == Path(resolved.anchor):
        raise ValueError("owned parent cannot be a drive/filesystem root")
    for root in protected:
        root = root.resolve()
        if resolved.is_relative_to(root) or root.is_relative_to(resolved):
            raise ValueError(f"owned parent overlaps protected data/code: {root}")
    return resolved


def _children_metadata(path: Path) -> dict:
    if not path.exists():
        return {}
    # Metadata only. No old file contents or production credentials are read.
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns, p.is_dir())
            for p in path.iterdir()}


# A producer side worker can hold a Windows sharing lock on an owned scratch
# file for a moment after the batch's children exit. Deletion is retried a
# bounded number of times; exhaustion keeps the honest failure instead of
# pretending the scratch was restored.
RMTREE_ATTEMPTS = 20
RMTREE_BACKOFF_SECONDS = 1.0


def _rmtree_bounded(path: Path) -> bool:
    last_error: OSError | None = None
    for attempt in range(RMTREE_ATTEMPTS):
        if not path.exists():
            return True
        try:
            shutil.rmtree(path)
            return not path.exists()
        except OSError as exc:
            last_error = exc
            if attempt + 1 < RMTREE_ATTEMPTS:
                time.sleep(RMTREE_BACKOFF_SECONDS)
    raise last_error if last_error is not None else OSError(f"rmtree failed: {path}")


@dataclass
class OwnedAttempt:
    scratch: Path
    output: Path
    owned_parent: Path
    out_parent: Path
    before_owned: dict
    before_out: dict
    owned_existed: bool
    out_existed: bool
    created_owned_dirs: list[Path]
    cache: Path | None = None
    cache_created: bool = False

    @classmethod
    def create(cls, owned_parent: Path, out_parent: Path, protected: tuple[Path, ...] = ()):
        owned_parent = _checked_parent(owned_parent, protected)
        out_parent = _checked_parent(out_parent, protected)
        if owned_parent == out_parent:
            raise ValueError("scratch and retained output parents must differ")
        owned_existed, out_existed = owned_parent.exists(), out_parent.exists()
        before_owned, before_out = _children_metadata(owned_parent), _children_metadata(out_parent)
        created_owned_dirs: list[Path] = []
        created_out_dirs: list[Path] = []
        def mkdir_chain(parent, record):
            missing = []
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for item in reversed(missing):
                item.mkdir()
                record.append(item)
        token = "attempt-" + uuid.uuid4().hex
        scratch, output = owned_parent / token, out_parent / token
        # Short shared bytecode-cache root (sibling of the attempt dir). Python's
        # PYTHONPYCACHEPREFIX mirrors full source paths under the prefix; nested
        # under the attempt scratch those mirror paths exceed Windows MAX_PATH
        # and the producer tree silently recompiles on every child launch.
        cache = owned_parent / "pc"
        cache_created = True
        created = []
        try:
            mkdir_chain(owned_parent, created_owned_dirs)
            mkdir_chain(out_parent, created_out_dirs)
            scratch.mkdir()
            created.append(scratch)
            output.mkdir()
            created.append(output)
            # Cache is always newly owned. Never import/write into a previous
            # attempt's cache; independent batches must not delete each other's.
            for name in ["pc", *(f"p{i:02x}" for i in range(256))]:
                candidate = owned_parent / name
                try:
                    candidate.mkdir()
                except FileExistsError:
                    continue
                cache = candidate
                created.append(cache)
                break
            else:
                raise FileExistsError("no free compact cache child under owned root")
            return cls(scratch, output, owned_parent, out_parent, before_owned, before_out,
                       owned_existed, out_existed, created_owned_dirs, cache, cache_created)
        except Exception:
            for path in reversed(created):
                if path.parent in {owned_parent, out_parent} and not _reparse(path):
                    shutil.rmtree(path)
            for item in reversed(created_out_dirs + created_owned_dirs):
                if item.exists() and not any(item.iterdir()):
                    item.rmdir()
            raise

    def cleanup(self) -> dict:
        # Only the exact unique child created above is eligible for deletion.
        safe = (self.scratch.parent == self.owned_parent and
                self.scratch.name == self.output.name and
                self.scratch.name.startswith("attempt-") and
                not _reparse(self.scratch))
        if not safe:
            raise ValueError("owned scratch identity changed; refusing cleanup")
        scratch_torn_down = _rmtree_bounded(self.scratch)
        # Only the exclusive cache created by this attempt is removed.
        # Pre-existing caches are never used and remain untouched.
        cache_torn_down = True
        if self.cache_created and self.cache is not None and self.cache.exists() and not _reparse(self.cache):
            cache_torn_down = _rmtree_bounded(self.cache)
        if self.cache_created:
            cache_torn_down = self.cache is not None and not self.cache.exists()
        owned_after, out_after = _children_metadata(self.owned_parent), _children_metadata(self.out_parent)
        preserved = all(owned_after.get(k) == v for k, v in self.before_owned.items())
        preserved &= all(out_after.get(k) == v for k, v in self.before_out.items())
        for item in reversed(self.created_owned_dirs):
            if item.exists() and not any(item.iterdir()):
                item.rmdir()
        shape_preserved = self.owned_parent.exists() == self.owned_existed
        return {"owned_parent_shape_preserved":shape_preserved,
                "output_parent_initially_existed":self.out_existed,
                "retained_output_is_explicit_evidence":True,
                "scratch_torn_down": scratch_torn_down,
                "bytecode_cache_torn_down": cache_torn_down,
                "preexisting_parent_entries_preserved": preserved,
                "restored": preserved and shape_preserved and scratch_torn_down and cache_torn_down,
                "output": str(self.output)}


GUARD_SOURCE = r'''import atexit, builtins, json, os, socket, sys, time
_log = os.environ["W06_GUARD_LOG"]
_launch_log = os.environ.get("W06_LAUNCH_LOG")
def _event(op):
    with open(_log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"op":op,"pid":os.getpid()})+"\n")
def _launch(event):
    if not _launch_log:
        return
    with open(_launch_log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"event":event,"at":time.time(),"pid":os.getpid(),"argv":sys.argv[:4]})+"\n")
def _deny(*a, **kw):
    _event("network_denied")
    raise RuntimeError("W06 offline test: network is forbidden")
socket.socket.connect = _deny
socket.socket.connect_ex = _deny
socket.create_connection = _deny
socket.getaddrinfo = _deny
_original_import = builtins.__import__
def _import(*a, **kw):
    result = _original_import(*a, **kw)
    mod = sys.modules.get("translator")
    factory = getattr(mod, "TranslatorFactory", None)
    if factory is not None and not getattr(factory, "_w06_guarded", False):
        def denied(*a, **kw):
            _event("translation_attempt")
            raise RuntimeError("W06 offline test: translation is forbidden")
        factory.create = staticmethod(denied)
        factory._w06_guarded = True
    return result
builtins.__import__ = _import
_event("guard_boot")
atexit.register(_launch, "exit")
_launch("boot")
'''


def prepare_guard(scratch: Path) -> Path:
    guard = scratch / "startup_guard"
    guard.mkdir(parents=True, exist_ok=True)
    site = guard / "sitecustomize.py"
    if not site.exists():
        site.write_text(GUARD_SOURCE, encoding="utf-8")
    return guard


def _short_path(path: Path) -> Path:
    """Best-effort 8.3 short form on Windows (pure display/mirror shortening)."""
    if os.name != "nt":
        return path
    try:
        import ctypes
        from ctypes import wintypes
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return path
        fn = windll.kernel32.GetShortPathNameW
        fn.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        fn.restype = wintypes.DWORD
        buf = ctypes.create_unicode_buffer(1024)
        if fn(str(path), buf, 1024):
            return Path(buf.value)
    except Exception as exc:
        _LOGGER.debug("Windows 8.3 short path lookup skipped: %s", type(exc).__name__, exc_info=True)
    return path


def synthetic_env(scratch: Path, cwp_root: Path, et_root: Path, *, with_fmp_key: bool = True,
                  pycache_root: Path | None = None) -> dict[str, str]:
    # Explicit launch allowlist, never copy the host environment wholesale.
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATH", "PATHEXT") if key in os.environ}
    home, temp = scratch / "home", scratch / "tmp"
    # Bytecode cache root must be SHORT: PYTHONPYCACHEPREFIX mirrors the source
    # path (as loaded) under the prefix, and mirrored paths near Windows MAX_PATH
    # (260) are silently not written (the atomic write temp name overflows), which
    # recompiles the whole producer tree on every child launch. Both the prefix
    # and the module search paths are therefore used in 8.3 short form.
    pycache = Path(pycache_root) if pycache_root is not None else scratch / "pycache"
    for path in (home, temp, home / "AppData/Roaming", home / "AppData/Local", pycache):
        path.mkdir(parents=True, exist_ok=True)
    code_roots = [_short_path(Path(cwp_root) / "src"), _short_path(Path(et_root))]
    fixture_root = _short_path(Path(__file__).resolve().parent)
    pycache = _short_path(pycache)
    guard = prepare_guard(scratch)
    env.update({"HOME":str(home), "USERPROFILE":str(home), "APPDATA":str(home / "AppData/Roaming"),
                "LOCALAPPDATA":str(home / "AppData/Local"), "TEMP":str(temp), "TMP":str(temp),
                "PYTHONUTF8":"1", "PYTHONIOENCODING":"utf-8",
                # Bytecode cache lives in owned scratch only: producer code roots
                # stay pristine while repeated child imports stop recompiling the
                # full company_wiki/ET trees on every launch.
                "PYTHONPYCACHEPREFIX":str(pycache),
                "PYTHONPATH":os.pathsep.join(str(p) for p in (guard, *code_roots, fixture_root)),
                "W06_ET_ROOT":str(code_roots[1]), "W06_MATRIX_SCRATCH":str(scratch),
                "W06_MATRIX_STATE":str(scratch / "proxy/state.json"), "W06_GUARD_LOG":str(scratch / "guard.jsonl"),
                "W06_LAUNCH_LOG":str(scratch / "launches.jsonl")})
    if with_fmp_key:
        env["FMP_API_KEY"] = "offline-w06-not-a-real-fmp-key"
    return env


def run_process(command: list[str], *, env: dict[str, str], cwd: Path,
                deadline: Deadline, input: bytes | None = None) -> subprocess.CompletedProcess:
    """Adapt the public bounded transport without renewing the matrix deadline."""
    remaining = deadline.remaining()  # Expired requests must not enter the transport.
    try:
        result = process_transport.run_bounded(
            command, timeout_seconds=remaining, input_bytes=input, cwd=str(cwd), env=env,
        )
    except process_transport.ChildTimeout as exc:
        raise DeadlineExceeded(
            f"child absolute deadline expired: {Path(command[0]).name}"
        ) from exc
    except process_transport.ChildFailed as exc:
        # The matrix classifies nonzero exits itself; preserve its existing
        # CompletedProcess contract, including un-decoded stdout/stderr bytes.
        return subprocess.CompletedProcess(command, exc.returncode, exc.stdout, exc.stderr)
    return subprocess.CompletedProcess(
        command,
        cast(int, result["returncode"]),
        cast(bytes, result["stdout"]),
        cast(bytes, result["stderr"]),
    )


def guard_events(scratch: Path) -> list[dict]:
    path = scratch / "guard.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
