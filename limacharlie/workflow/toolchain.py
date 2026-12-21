"""Explicit offline installation and bounded invocation of workflow-tool.

Two separate sources of trust meet here:

- The distributor publishes a platform manifest, the canonical JSON object
  ``{platform, version, sha256, pins}``. The user supplies its SHA-256 from an
  independent trusted source. That digest covers the native executable, the
  platform, the compiler and catalog pins and the runtime and adapter pins.
- The user chooses a local CPython 3.13 interpreter for the compiler. Its
  resolved path, digest and version are recorded in the private install
  receipt. The distributor's digest says nothing about it, and nothing from a
  downloaded manifest is ever executed or used as a path.
"""

from __future__ import annotations

import os
import platform
import selectors
import signal
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..file_utils import secure_makedirs
from .contract import CATALOG, canonical, loads, sha256, validate

# compiler/lower.py embedded by the pinned engine. The workflow-tool executable
# is pinned by the distributor manifest; the compiler's host Python is the
# user's local choice, pinned in the private install receipt.
COMPILER = {
    "version": "1.0.0",
    "blob": {
        "sha256": "a41793cc8a7c6a9eb81c4bab2009f41083db386f74d6c932e30d92a3e78005c3",
        "media_type": "text/x-python",
        "size": 46312,
    },
}
MAX_REQUEST = 48 << 20
MAX_RESPONSE = 64 << 20
MAX_EXECUTABLE = 128 << 20
MANIFEST_KEYS = frozenset({"platform", "version", "sha256", "pins"})
RECEIPT_KEYS = frozenset({"manifest", "manifest_sha256", "python", "python_sha256", "python_version"})
PYTHON_TIMEOUT = 10
_PYTHON_PROBE = "import sys;print(sys.implementation.name,*sys.version_info[:3])"
_HOME = Path.home() / ".limacharlie.d" / "workflow-tool"
_RECEIPT = "installed.json"
_TRUST = {
    "distributor": "manifest_sha256 matched the digest you supplied; the manifest pins the "
    "executable sha256, platform, compiler, catalog and runtime pins",
    "local": "You selected the local Python installation. The private receipt pins only "
    "the Python executable. It does not cover libpython or the standard library.",
}


def read_file(path: Path, limit: int) -> bytes:
    """Read a bounded regular file without following a final symlink"""
    if path.is_symlink():
        raise ValueError("symlink not permitted")
    fd = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("expected bounded regular file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("file size changed")
        return data


def write_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically replace an output with private permissions"""
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def host_platform() -> str:
    """Return the normalized native tool platform"""
    cpu = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(cpu, cpu)
    return f"{platform.system().lower()}-{arch}"


def catalog_blob() -> dict:
    """Identify the exact canonical engine catalog"""
    data = canonical(CATALOG)
    return {"sha256": sha256(data), "size": len(data), "media_type": "application/json"}


def _check_manifest(manifest: Any) -> None:
    # Everything here comes from the distributor and is checked against
    # constants embedded in this SDK before anything is executed.
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_KEYS:
        raise ValueError("toolchain manifest must have exactly platform, version, sha256 and pins")
    if manifest["platform"] != host_platform():
        raise ValueError("toolchain manifest is for another platform")
    if manifest["version"] != COMPILER["version"]:
        raise ValueError("unsupported toolchain manifest version")
    validate("hash", manifest["sha256"])
    validate("Lock", manifest["pins"])
    if manifest["pins"]["compiler"] != COMPILER or manifest["pins"]["catalog"] != catalog_blob():
        raise ValueError("compiler or catalog pin mismatch")


def _check_tool(manifest: dict, executable: Path) -> bytes:
    binary = read_file(executable, MAX_EXECUTABLE)
    if sha256(binary) != manifest["sha256"]:
        raise ValueError("workflow-tool digest mismatch")
    return binary


def _check_python(receipt: dict) -> None:
    interpreter = Path(receipt["python"])
    if resolve_python(interpreter) != interpreter:
        raise ValueError("compiler Python path changed, reinstall with a trusted local --python")
    if sha256(read_file(interpreter, MAX_EXECUTABLE)) != receipt["python_sha256"]:
        raise ValueError("compiler Python digest mismatch, reinstall with a trusted local --python")


def _bounded(label, argv, env, raw, timeout, limit, cwd):
    # A file for stdin prevents a deadlock when a bad peer writes before
    # reading. The process group is killed whatever the outcome.
    with tempfile.TemporaryFile(dir=cwd) as stdin:
        stdin.write(raw)
        stdin.seek(0)
        deadline = time.monotonic() + timeout
        with subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        ) as proc:
            assert proc.stdout is not None
            data = bytearray()
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise ValueError(f"{label} timed out")
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > limit:
                            raise ValueError(f"{label} output exceeds limit")
                return proc.wait(timeout=deadline - time.monotonic()), bytes(data)
            except subprocess.TimeoutExpired:
                raise ValueError(f"{label} timed out") from None
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def resolve_python(python: str | Path) -> Path:
    """Resolve an explicit absolute interpreter path to its regular executable"""
    python = Path(python)
    if not python.is_absolute():
        raise ValueError("--python must be the absolute path of a trusted local CPython 3.13")
    try:
        resolved = Path(os.path.realpath(python, strict=True))
        # Check from the root down so each directory protects the next name.
        # A sticky shared directory (e.g. /tmp) protects an existing child
        # owned by us or root. All children are checked independently.
        owners = (0, os.getuid())
        for parent in reversed(resolved.parents):
            directory = parent.lstat()
            mode = directory.st_mode
            if (
                not stat.S_ISDIR(mode)
                or directory.st_uid not in owners
                or (mode & 0o022 and not mode & stat.S_ISVTX)
            ):
                raise ValueError("--python has an unsafe parent directory")
        info = resolved.lstat()
    except OSError:
        raise ValueError("--python does not exist or cannot be resolved") from None
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise ValueError("--python is not an executable regular file")
    if info.st_mode & 0o022 or info.st_uid not in owners:
        raise ValueError("--python is writable by group or others, or owned by another user")
    return resolved


def probe_python(python: Path) -> str:
    """Return the CPython 3.13 version of an interpreter run in isolation"""
    # -I ignores PYTHON* variables and the user site, -S skips site imports,
    # and a fresh private cwd with no environment keeps project modules out.
    with tempfile.TemporaryDirectory(dir=_HOME) as work:
        status, out = _bounded(
            "compiler Python",
            [str(python), "-I", "-S", "-c", _PYTHON_PROBE],
            {"LC_ALL": "C"},
            b"",
            PYTHON_TIMEOUT,
            256,
            work,
        )
    fields = out.decode("ascii", "replace").split()
    if status != 0 or len(fields) != 4 or fields[:3] != ["cpython", "3", "13"] or not fields[3].isdigit():
        raise ValueError("--python must be CPython 3.13")
    return "3.13." + fields[3]


def _private_home():
    if not _HOME.is_absolute():
        raise ValueError("absolute toolchain directory required")

    def check(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022 or info.st_uid != os.getuid():
            raise ValueError("unsafe workflow-tool installation directory")

    # Check both existing components before the helper can chmod through a link.
    for path in (_HOME.parent, _HOME):
        try:
            check(path)
        except FileNotFoundError:
            pass
    secure_makedirs(str(_HOME))
    for path in (_HOME.parent, _HOME):
        check(path)


def _exchange(executable, python, raw, timeout):
    # A private cwd prevents module lookup in the project.
    with tempfile.TemporaryDirectory(dir=_HOME) as work:
        return _bounded(
            "workflow-tool",
            [executable],
            {"WORKFLOW_COMPILER_PYTHON": str(python), "LC_ALL": "C", "TZ": "UTC"},
            raw,
            timeout,
            MAX_RESPONSE,
            work,
        )


def _load_receipt(raw: bytes) -> dict:
    receipt = loads(raw)
    if (
        not isinstance(receipt, dict)
        or set(receipt) != RECEIPT_KEYS
        or not isinstance(receipt["python"], str)
        or not isinstance(receipt["python_version"], str)
    ):
        raise ValueError("invalid or outdated workflow-tool receipt, run workflow tool install again")
    validate("hash", receipt["manifest_sha256"])
    validate("hash", receipt["python_sha256"])
    if sha256(canonical(receipt["manifest"])) != receipt["manifest_sha256"]:
        raise ValueError("workflow-tool receipt was modified, run workflow tool install again")
    _check_manifest(receipt["manifest"])
    if not Path(receipt["python"]).is_absolute():
        raise ValueError("workflow-tool receipt was modified, run workflow tool install again")
    return receipt


# Callback mode: one JSON object per line in each direction.
#   -> line 1: the ToolRequest.
#   <- {"call": KIND, "case": ..., "now_ms": N, ...}   the simulator asks
#   -> exactly one of {"result": JSON}, {"fault": {"status", "code"?}} (either
#      may carry "offset_ms", counted from the case's clock) or {"missing": true}
#   <- {"response": ToolResponse}                      last line
CALLBACK_ARGS = ("--host", "callback")
MAX_LINE = 48 << 20


def _session(executable, python, request, handler, timeout):
    # Private cwd, no inherited environment, killed as a group whatever happens.
    with tempfile.TemporaryDirectory(dir=_HOME) as work:
        deadline = time.monotonic() + timeout
        with subprocess.Popen(
            [str(executable), *CALLBACK_ARGS],
            cwd=work,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={"WORKFLOW_COMPILER_PYTHON": str(python), "LC_ALL": "C", "TZ": "UTC"},
        ) as proc:
            assert proc.stdin is not None and proc.stdout is not None

            def kill():
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            def ended():
                why = "timed out" if time.monotonic() >= deadline else "ended without a result"
                return ValueError("workflow-tool " + why)

            # Killing the tool unblocks a read and also a write it stopped reading.
            timer = threading.Timer(timeout, kill)
            timer.daemon = True
            timer.start()
            try:
                try:
                    proc.stdin.write(canonical(request) + b"\n")
                    proc.stdin.flush()
                except BrokenPipeError:
                    raise ended() from None
                buffer = bytearray()
                scanned = 0
                while True:
                    while (end := buffer.find(b"\n", scanned)) < 0:
                        scanned = len(buffer)
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            raise ended()
                        buffer.extend(chunk)
                        if len(buffer) > MAX_LINE:
                            raise ValueError("workflow-tool line exceeds limit")
                    message = loads(bytes(buffer[:end]))
                    del buffer[: end + 1]
                    scanned = 0
                    if not isinstance(message, dict):
                        raise ValueError("invalid workflow-tool message")
                    if "response" in message:
                        if set(message) != {"response"}:
                            raise ValueError("invalid workflow-tool message")
                        return message["response"]
                    if not isinstance(message.get("call"), str):
                        raise ValueError("invalid workflow-tool callback")
                    reply = canonical(handler(message)) + b"\n"
                    try:
                        proc.stdin.write(reply)
                        proc.stdin.flush()
                    except BrokenPipeError:
                        raise ended() from None
            finally:
                # Before the process is reaped, so the timer never signals a reused PID.
                timer.cancel()
                timer.join()
                kill()
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    # Bytes the dead tool never read; Popen would raise this over the real error.
                    pass


class Toolchain:
    """Use only the explicitly installed and verified offline compiler"""

    @staticmethod
    def install(executable: Path, manifest: Path, digest: str, python: str | Path) -> dict:
        """Install a distributor binary and a locally chosen CPython 3.13 compiler host.

        ``digest`` is the independently trusted SHA-256 of the canonical
        platform manifest. ``python`` is an absolute path chosen by the user;
        it is resolved, checked and pinned in the private receipt.
        """
        if os.name != "posix":
            raise ValueError("workflow-tool requires a POSIX host")
        raw = read_file(manifest, 1 << 20)
        if sha256(raw) != digest:
            raise ValueError("toolchain manifest digest mismatch")
        document = loads(raw)
        if canonical(document) != raw:
            raise ValueError("toolchain manifest must be canonical JSON")
        _check_manifest(document)
        binary = _check_tool(document, executable)
        # Only now, with the distributor's pins verified, run the local
        # interpreter the user named.
        interpreter = resolve_python(python)
        _private_home()
        python_sha256 = sha256(read_file(interpreter, MAX_EXECUTABLE))
        version = probe_python(interpreter)
        receipt = {
            "manifest": document,
            "manifest_sha256": digest,
            "python": str(interpreter),
            "python_sha256": python_sha256,
            "python_version": version,
        }
        _check_python(receipt)
        receipt_raw = canonical(receipt)
        # Verify a staged tool before publishing the active receipt. Any
        # failure leaves a previous working installation untouched.
        with tempfile.TemporaryDirectory(dir=_HOME) as stage:
            candidate = Toolchain.__new__(Toolchain)
            candidate._raw = receipt_raw
            candidate._binary = Path(stage) / document["sha256"]
            candidate.pins = document["pins"]
            write_file(candidate._binary, binary, 0o700)
            result = candidate.verify()
        write_file(_HOME / document["sha256"], binary, 0o700)
        write_file(_HOME / _RECEIPT, receipt_raw)
        return result

    def __init__(self):
        if os.name != "posix":
            raise ValueError("workflow-tool requires a POSIX host")
        try:
            _private_home()
            path = _HOME / _RECEIPT
            info = path.lstat()
            self._raw = read_file(path, 2 << 20)
        except FileNotFoundError:
            raise ValueError(
                "missing workflow-tool, run workflow tool install with a trusted manifest digest "
                "and a local --python"
            ) from None
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe workflow-tool receipt permissions, run workflow tool install again")
        receipt = _load_receipt(self._raw)
        self._binary = _HOME / receipt["manifest"]["sha256"]
        _check_tool(receipt["manifest"], self._binary)
        _check_python(receipt)
        self.pins = receipt["manifest"]["pins"]

    def _receipt(self) -> dict:
        receipt = _load_receipt(self._raw)
        _check_tool(receipt["manifest"], self._binary)
        _check_python(receipt)
        return receipt

    def verify(self) -> dict:
        """Recheck both trust sources and that the tool supplies the pinned catalog"""
        receipt = self._receipt()
        if probe_python(Path(receipt["python"])) != receipt["python_version"]:
            raise ValueError("compiler Python version changed, run workflow tool install again")
        if self.run("catalog").get("catalog") != CATALOG:
            raise ValueError("wrong workflow-tool catalog")
        manifest = receipt["manifest"]
        return {
            "platform": manifest["platform"],
            "version": manifest["version"],
            "sha256": manifest["sha256"],
            "manifest_sha256": receipt["manifest_sha256"],
            "compiler_sha256": manifest["pins"]["compiler"]["blob"]["sha256"],
            "catalog_sha256": manifest["pins"]["catalog"]["sha256"],
            "python": {
                "path": receipt["python"],
                "sha256": receipt["python_sha256"],
                "version": receipt["python_version"],
            },
            "trust": _TRUST,
        }

    def session(self, command: str, handler, *, timeout: float = 300, **fields: Any) -> dict:
        """Simulate with live callbacks answered by ``handler`` (the local test loop).

        The tool runs the plan in the same deterministic simulator as the
        regional build. The keyed events and each activity, read, effect,
        approval, signal and table operation are asked of ``handler(message)
        -> reply`` instead of being matched against the case's observations.
        Nothing leaves this machine.
        """
        if command not in {"simulate", "test"}:
            raise ValueError("callbacks are only available to simulate and test")
        request = {"command": command, "version": 1, **fields}
        validate("ToolRequest", request)
        if len(canonical(request)) > MAX_REQUEST or not 0 < timeout <= 3600:
            raise ValueError("workflow-tool input or timeout out of bounds")
        receipt = self._receipt()
        result = _session(self._binary, receipt["python"], request, handler, timeout)
        validate("ToolResponse", result)
        if not result["ok"] and not result["diagnostics"]:
            raise ValueError("inconsistent workflow-tool verdict")
        return result

    def run(self, command: str, *, timeout: float = 60, **fields: Any) -> dict:
        """Invoke one command, preserving refusal diagnostics and case reports"""
        request = {"command": command, "version": 1, **fields}
        validate("ToolRequest", request)
        raw = canonical(request)
        if len(raw) > MAX_REQUEST or not 0 < timeout <= 600:
            raise ValueError("workflow-tool input or timeout out of bounds")
        receipt = self._receipt()
        status, output = _exchange(self._binary, receipt["python"], raw, timeout)
        result = loads(output)
        validate("ToolResponse", result)
        if status != (0 if result["ok"] else 4) or (not result["ok"] and not result["diagnostics"]):
            raise ValueError("inconsistent workflow-tool verdict")
        return result
