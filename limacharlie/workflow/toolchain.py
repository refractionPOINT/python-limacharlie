"""Explicit offline installation and bounded invocation of workflow-tool."""

from __future__ import annotations

import os
import platform
import selectors
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from ..file_utils import secure_makedirs
from .contract import CATALOG, canonical, loads, sha256, validate

# compiler/lower.py embedded by the pinned engine. The compiler's host Python
# and workflow-tool executable are independently pinned in the install receipt.
COMPILER = {
    "version": "1.0.0",
    "blob": {
        "sha256": "ae5eee89acee8296e4f64f3b5c21eced516156ca4683939939edc7368da4adfe",
        "media_type": "text/x-python",
        "size": 13869,
    },
}
MAX_REQUEST = 48 << 20
MAX_RESPONSE = 64 << 20
_HOME = Path.home() / ".limacharlie.d" / "workflow-tool"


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


def _verify(receipt: dict, executable: Path) -> bytes:
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"platform", "version", "sha256", "python", "python_sha256", "pins"}
        or receipt["platform"] != host_platform()
        or receipt["version"] != COMPILER["version"]
        or not isinstance(receipt["python"], str)
        or not Path(receipt["python"]).is_absolute()
    ):
        raise ValueError("invalid toolchain version, platform or compiler path")
    if os.name != "posix":
        raise ValueError("workflow-tool requires a POSIX host")
    validate("Lock", receipt["pins"])
    lock = receipt["pins"]
    if lock["compiler"] != COMPILER or lock["catalog"] != catalog_blob():
        raise ValueError("compiler or catalog pin mismatch")
    binary = read_file(executable, 128 << 20)
    if (
        sha256(binary) != receipt["sha256"]
        or sha256(read_file(Path(receipt["python"]), 128 << 20)) != receipt["python_sha256"]
    ):
        raise ValueError("workflow-tool or compiler Python digest mismatch")
    return binary


def catalog_blob() -> dict:
    """Identify the exact canonical engine catalog"""
    data = canonical(CATALOG)
    return {"sha256": sha256(data), "size": len(data), "media_type": "application/json"}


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
    # A private cwd and a file for stdin prevent module lookup in the
    # project and a deadlock when a bad tool writes before reading.
    with tempfile.TemporaryDirectory(dir=_HOME) as work, tempfile.TemporaryFile(dir=work) as stdin:
        stdin.write(raw)
        stdin.seek(0)
        deadline = time.monotonic() + timeout
        with subprocess.Popen(
            [executable],
            cwd=work,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={"WORKFLOW_COMPILER_PYTHON": python, "LC_ALL": "C", "TZ": "UTC"},
        ) as proc:
            assert proc.stdout is not None
            data = bytearray()
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise ValueError("workflow-tool timed out")
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > MAX_RESPONSE:
                            raise ValueError("workflow-tool output exceeds limit")
                return proc.wait(timeout=deadline - time.monotonic()), bytes(data)
            except subprocess.TimeoutExpired:
                raise ValueError("workflow-tool timed out") from None
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


class Toolchain:
    """Use only the explicitly installed and verified offline compiler"""

    @staticmethod
    def install(executable: Path, manifest: Path, digest: str) -> dict:
        """Install a binary using an independently trusted SHA-256 of its platform manifest"""
        raw = read_file(manifest, 1 << 20)
        if sha256(raw) != digest:
            raise ValueError("toolchain manifest digest mismatch")
        receipt = loads(raw)
        binary = _verify(receipt, executable)
        _private_home()
        # Verify a staged tool before publishing the active receipt. A rejected
        # catalog must leave a previous working installation untouched.
        with tempfile.TemporaryDirectory(dir=_HOME) as stage:
            candidate = Toolchain.__new__(Toolchain)
            candidate._raw = raw
            candidate._binary = Path(stage) / receipt["sha256"]
            candidate.pins = receipt["pins"]
            write_file(candidate._binary, binary, 0o700)
            result = candidate.verify()
        write_file(_HOME / receipt["sha256"], binary, 0o700)
        write_file(_HOME / "installed.json", raw)
        return result

    def __init__(self):
        try:
            _private_home()
            self._raw = read_file(_HOME / "installed.json", 1 << 20)
        except FileNotFoundError:
            raise ValueError(
                "missing workflow-tool, run workflow tool install with trusted offline pins"
            ) from None
        receipt = loads(self._raw)
        if not isinstance(receipt, dict):
            raise ValueError("invalid toolchain receipt")
        validate("hash", receipt.get("sha256"))
        self._binary = _HOME / receipt["sha256"]
        _verify(receipt, self._binary)
        self.pins = receipt["pins"]

    def verify(self) -> dict:
        """Verify the installed tool can supply the pinned catalog"""
        if self.run("catalog").get("catalog") != CATALOG:
            raise ValueError("wrong workflow-tool catalog")
        return {
            "platform": host_platform(),
            "version": COMPILER["version"],
            "sha256": self._binary.name,
            "manifest_sha256": sha256(self._raw),
        }

    def run(self, command: str, *, timeout: float = 60, **fields: Any) -> dict:
        """Invoke one command, preserving refusal diagnostics and case reports"""
        request = {"command": command, "version": 1, **fields}
        validate("ToolRequest", request)
        raw = canonical(request)
        if len(raw) > MAX_REQUEST or not 0 < timeout <= 600:
            raise ValueError("workflow-tool input or timeout out of bounds")
        receipt = loads(self._raw)
        _verify(receipt, self._binary)
        status, output = _exchange(self._binary, receipt["python"], raw, timeout)
        result = loads(output)
        validate("ToolResponse", result)
        if status != (0 if result["ok"] else 4) or (not result["ok"] and not result["diagnostics"]):
            raise ValueError("inconsistent workflow-tool verdict")
        return result
