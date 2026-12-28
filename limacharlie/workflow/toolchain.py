"""Installation and bounded invocation of workflow-tool.

Two separate sources of trust meet here:

- The distributor publishes a platform manifest, the canonical JSON object
  ``{platform, version, sha256, pins}``. Its SHA-256 comes with this package
  (release.py), or from the user, who has it from an independent trusted
  source. That digest covers the native executable, the platform, the compiler
  and catalog pins and the runtime and adapter pins.
- The compiler runs in a local CPython 3.13 interpreter, which the user names
  or which is found on this machine. Its resolved path, digest and version are
  recorded in the private install receipt. The distributor's digest says
  nothing about it, and nothing from a downloaded manifest is ever executed or
  used as a path.

Each generation has a tool of its own (generation.py), and all of them can be
installed side by side. An installation from files has a receipt named after its
generation, ``installed-ID.json``, and comes first. The toolchain of a release
has a receipt named after its manifest, so versions of this package that use
different toolchains do not replace each other's.
"""

from __future__ import annotations

import contextlib
import functools
import os
import platform
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..file_utils import secure_makedirs
from . import release
from .contract import canonical, loads, sha256, validate
from .generation import Generation, find, generations, newest

MAX_REQUEST = 48 << 20
MAX_RESPONSE = 64 << 20
MAX_EXECUTABLE = 128 << 20
MANIFEST_KEYS = frozenset({"platform", "version", "sha256", "pins"})
RECEIPT_KEYS = frozenset({"manifest", "manifest_sha256", "python", "python_sha256", "python_version"})
PYTHON_TIMEOUT = 10
_PYTHON_PROBE = "import sys;print(sys.implementation.name,*sys.version_info[:3])"
_HOME = Path.home() / ".limacharlie.d" / "workflow-tool"
# Of an installation from files by limacharlie 5.26.0 or older, which had room for one.
_OLD_RECEIPT = "installed.json"
_PINNED = "the manifest pins the executable sha256, platform, compiler, catalog and runtime pins"
_PYTHON_PINNED = (
    "The private receipt pins only the Python executable. It does not cover libpython or the standard library."
)
_TRUST = {
    "distributor": "manifest_sha256 matched the digest you supplied; " + _PINNED,
    "local": "You selected the local Python installation. " + _PYTHON_PINNED,
}
_RELEASE_TRUST = {
    "distributor": "manifest_sha256 matched the digest in this version of limacharlie; " + _PINNED,
    "local": "The Python installation is on this machine. " + _PYTHON_PINNED,
}


def read_file(path: Path, limit: int) -> bytes:
    """Read a bounded regular file without following a final symlink"""
    if path.is_symlink():
        raise ValueError("symlink not permitted")
    if path.is_dir():
        raise ValueError(f"{path} is a folder, and a file is needed here")
    fd = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path} is a pipe or a device, and a regular file is needed here")
        if info.st_size > limit:
            raise ValueError(f"{path} is larger than the {limit} bytes that are read here")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("file size changed")
        return data


def write_file(path: Path, data: bytes, mode: int = 0o600, *, new: bool = False) -> None:
    """Atomically replace an output with private permissions. new fails when the file is there, also a moment ago"""
    if new:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode), "wb") as stream:
            try:
                stream.write(data)
                stream.flush()
                # What the caller does next may be impossible to repeat.
                os.fsync(stream.fileno())
            except OSError:
                path.unlink(missing_ok=True)
                raise
        return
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


def _receipt_name(generation: Generation) -> str:
    """The receipt of an installation from files"""
    return f"installed-{generation.id}.json"


def _release_name(files: dict) -> str:
    """The receipt of a published toolchain"""
    return f"release-{files['manifest']['sha256']}.json"


def _check_manifest(manifest: Any, host: str | None = None, generation: Generation | None = None) -> Generation:
    """Return the generation of a manifest, which must be ``generation`` when that is given"""
    # Everything here comes from the distributor and is checked against
    # constants embedded in this SDK before anything is executed.
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_KEYS:
        raise ValueError("toolchain manifest must have exactly platform, version, sha256 and pins")
    if manifest["platform"] != (host or host_platform()):
        raise ValueError("toolchain manifest is for another platform")
    validate("hash", manifest["sha256"])
    validate("Lock", manifest["pins"])
    if manifest["version"] != manifest["pins"]["compiler"]["version"]:
        raise ValueError("unsupported toolchain manifest version")
    if generation is None:
        generation = find(manifest["pins"])
    if generation is None or not generation.has(manifest["pins"]):
        raise ValueError("the runtime, compiler and catalog of the toolchain are of no generation that is expected here")
    return generation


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


def _start(argv, **kwargs) -> subprocess.Popen:
    try:
        return subprocess.Popen(argv, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kwargs)
    except OSError as exc:
        # An interpreter for another processor, or a file system mounted noexec.
        raise ValueError(f"cannot run {argv[0]}: {exc.strerror or exc}") from None


def _explained(fn):
    """Say which file a failed read or installation was about, for example with a full disk"""

    @functools.wraps(fn)
    def explained(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            raise ValueError(f"cannot use or install the Workflows toolchain in {_HOME}: {exc}") from exc

    return explained


def _bounded(label, argv, env, raw, timeout, limit, cwd):
    # A file for stdin prevents a deadlock when a bad peer writes before
    # reading. The process group is killed whatever the outcome.
    with tempfile.TemporaryFile(dir=cwd) as stdin:
        stdin.write(raw)
        stdin.seek(0)
        deadline = time.monotonic() + timeout
        with _start(argv, cwd=cwd, stdin=stdin, env=env) as proc:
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


def _private_group(gid: int) -> bool:
    """Whether a group has no other known user, or only people who can already become root.

    Distributions that give each user a group of their own create group-writable
    directories by default. On macOS the group admin owns the directories of
    Homebrew and python.org, and its members can use sudo.
    """
    import grp
    import pwd

    if sys.platform == "darwin" and gid == 80:
        return True
    try:
        group, user = grp.getgrgid(gid), pwd.getpwuid(os.getuid())
    except KeyError:
        return False
    return (
        gid == user.pw_gid
        and group.gr_name == user.pw_name
        and set(group.gr_mem) <= {user.pw_name}
        # The members do not include a user who has it as the primary group.
        and all(other.pw_uid == user.pw_uid for other in pwd.getpwall() if other.pw_gid == gid)
    )


def _others_can_write(info: os.stat_result) -> bool:
    return bool(info.st_mode & 0o002 or (info.st_mode & 0o020 and not _private_group(info.st_gid)))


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
                or (_others_can_write(directory) and not mode & stat.S_ISVTX)
            ):
                raise ValueError("--python has an unsafe parent directory")
        info = resolved.lstat()
    except OSError:
        raise ValueError("--python does not exist or cannot be resolved") from None
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.R_OK | os.X_OK):
        raise ValueError("--python is not a readable and executable regular file")
    if _others_can_write(info) or info.st_uid not in owners:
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


def _find_python(preferred: str | None = None) -> Path:
    """The first safe CPython 3.13 of this machine"""
    refused = ""
    for candidate in release.python_candidates(preferred):
        try:
            python = resolve_python(candidate)
            probe_python(python)
            return python
        except ValueError as exc:
            refused = refused or f" {candidate} was refused: {str(exc).removeprefix('--python ')}."
    raise ValueError(
        "the Workflows compiler needs CPython 3.13 on this machine, and none was found."
        + refused
        + " Install it, for example with your package manager or with: uv python install 3.13. "
        "To name one yourself: limacharlie workflow tool install --python /path/to/python3.13"
    )


def _require_posix():
    if os.name != "posix":
        raise ValueError(
            "the Workflows toolchain runs on Linux and macOS, not on Windows. Install limacharlie in WSL (Windows "
            "Subsystem for Linux) with a CPython 3.13, and run this command there"
        )


def _private_home():
    if not _HOME.is_absolute():
        raise ValueError("absolute toolchain directory required")

    def check(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022 or info.st_uid != os.getuid():
            raise ValueError(
                f"unsafe workflow-tool installation directory {path}: it must be a real directory that belongs to you "
                f"and that only you can write. For its permissions run: chmod go-w {shlex.quote(str(path))}"
            )

    # Check both existing components before the helper can chmod through a link.
    for path in (_HOME.parent, _HOME):
        try:
            check(path)
        except FileNotFoundError:
            pass
    secure_makedirs(str(_HOME))
    for path in (_HOME.parent, _HOME):
        check(path)


@contextlib.contextmanager
def _install_lock():
    """Let one process of this user install at a time; the others then find it done"""
    import fcntl

    with open(os.open(_HOME / ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600), "rb") as lock:
        # Not every network file system has locks. Without one two downloads
        # can happen, and each still installs atomically.
        with contextlib.suppress(OSError):
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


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


def _load_receipt(raw: bytes, generation: Generation) -> dict:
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
    _check_manifest(receipt["manifest"], generation=generation)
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
    __tracebackhide__ = True  # in a failure of a pytest test, whose cause handler found
    # Private cwd, no inherited environment, killed as a group whatever happens.
    with tempfile.TemporaryDirectory(dir=_HOME) as work:
        deadline = time.monotonic() + timeout
        with _start(
            [str(executable), *CALLBACK_ARGS],
            cwd=work,
            stdin=subprocess.PIPE,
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
    """Use only an installed compiler whose digests were verified. It is the tool of one generation"""

    @staticmethod
    @_explained
    def install(executable: Path, manifest: Path, digest: str, python: str | Path) -> dict:
        """Install a distributor binary and a locally chosen CPython 3.13 compiler host.

        It is the tool of the generation that its manifest names, beside those
        of the others. ``digest`` is the independently trusted SHA-256 of the canonical
        platform manifest. ``python`` is an absolute path chosen by the user;
        it is resolved, checked and pinned in the private receipt.
        """
        _require_posix()
        return Toolchain._install(
            read_file(manifest, 1 << 20), digest, lambda document: read_file(executable, MAX_EXECUTABLE), python
        )

    @staticmethod
    def _install(raw: bytes, digest: str, fetch, python: str | Path, name: str | None = None) -> dict:
        # ``name`` is the receipt of a release. Without it this is an installation from files.
        if sha256(raw) != digest:
            raise ValueError("toolchain manifest digest mismatch")
        document = loads(raw)
        if canonical(document) != raw:
            raise ValueError("toolchain manifest must be canonical JSON")
        generation = _check_manifest(document)
        binary = fetch(document)
        if sha256(binary) != document["sha256"]:
            raise ValueError("workflow-tool digest mismatch")
        # Only now, with the distributor's pins verified, run the local
        # interpreter.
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
            candidate.generation = generation
            candidate._raw = receipt_raw
            candidate._trust = _RELEASE_TRUST if name else _TRUST
            candidate._binary = Path(stage) / document["sha256"]
            candidate.pins = document["pins"]
            write_file(candidate._binary, binary, 0o700)
            result = candidate.verify()
        write_file(_HOME / document["sha256"], binary, 0o700)
        # The receipt of an older limacharlie stays: it can be in use beside this one.
        write_file(_HOME / (name or _receipt_name(generation)), receipt_raw)
        return result

    @staticmethod
    def _forget_old(generation: Generation) -> None:
        """Remove the receipt of an older limacharlie for the same generation, which would come first"""
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            if generation.has(loads(read_file(_HOME / _OLD_RECEIPT, 2 << 20))["manifest"]["pins"]):
                (_HOME / _OLD_RECEIPT).unlink()

    @staticmethod
    @_explained
    def install_release(python: str | Path | None = None) -> list[dict]:
        """Install the toolchain of every generation of this version of limacharlie, downloading what is missing.

        So a machine can go offline, whatever the locks of its projects are for.
        It replaces the installations from files. ``python`` is the absolute path
        of a CPython 3.13. Without it the first safe one of this machine is used.
        The answer has the facts of :meth:`verify` for each, newest first.
        """
        _require_posix()
        _private_home()
        result = []
        for generation in generations():
            tool = Toolchain.__new__(Toolchain)
            tool.generation = generation
            tool._load_release(release.downloads_allowed(), python, probe=True)
            result.append(tool.verify())
            # An installation from files would come first.
            (_HOME / _receipt_name(generation)).unlink(missing_ok=True)
            Toolchain._forget_old(generation)
        return result

    @staticmethod
    @_explained
    def verify_all() -> tuple[list[dict], list[int]]:
        """Recheck every installed toolchain, downloading nothing.

        Returns the facts of :meth:`verify` for each, newest first, and the
        generations that are not installed.

        Raises:
            ValueError: One of them is not in order, or none is installed.
        """
        _require_posix()
        _private_home()
        verified, missing = [], []
        for generation in generations():
            if Toolchain._is_there(generation):
                verified.append(Toolchain(generation, download=False).verify())
            else:
                missing.append(generation.epoch)
        if not verified:
            Toolchain(download=False)
        return verified, missing

    @staticmethod
    def _is_there(generation: Generation) -> bool:
        files = generation.platforms.get(host_platform())
        if (_HOME / _receipt_name(generation)).exists() or files and (_HOME / _release_name(files)).exists():
            return True
        try:
            old = loads(read_file(_HOME / _OLD_RECEIPT, 2 << 20))
        except FileNotFoundError:
            return False
        try:
            return generation.has(old["manifest"]["pins"])
        except (KeyError, TypeError):
            return True  # Damaged: using it says so.

    @_explained
    def __init__(self, generation: Generation | None = None, *, download: bool = True):
        """Use the installed toolchain of a generation, or of the newest.

        Without one, that toolchain is downloaded, verified and installed, and
        one line on stderr says so. With ``download`` false, or the environment
        variable LC_NO_TOOLCHAIN_DOWNLOAD set, nothing is ever downloaded.
        """
        _require_posix()
        _private_home()
        self.generation = generation or newest()
        for name in (_receipt_name(self.generation), _OLD_RECEIPT):
            with contextlib.suppress(FileNotFoundError):
                return self._load(name)
        self._load_release(download and release.downloads_allowed())

    def _load(self, name: str, digest: str | None = None) -> None:
        """Use an installation. ``digest`` is the manifest that this version of limacharlie names."""
        path = _HOME / name
        info = path.lstat()
        raw = read_file(path, 2 << 20)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe workflow-tool receipt permissions, run workflow tool install again")
        document = loads(raw)
        if (
            isinstance(document, dict)
            and set(document) == RECEIPT_KEYS
            and isinstance(document["manifest"], dict)
            and sha256(canonical(document["manifest"])) == document["manifest_sha256"]
            and not self.generation.has(document["manifest"].get("pins"))
        ):
            # It is of another generation. A changed one is refused below.
            raise FileNotFoundError(path)
        receipt = _load_receipt(raw, self.generation)
        if digest is not None and receipt["manifest_sha256"] != digest:
            raise ValueError("workflow-tool receipt was modified, run workflow tool install again")
        binary = _HOME / receipt["manifest"]["sha256"]
        try:
            _check_tool(receipt["manifest"], binary)
        except FileNotFoundError:
            raise ValueError("the installed workflow-tool is gone, run workflow tool install again") from None
        _check_python(receipt)
        self._raw, self._binary, self.pins = raw, binary, receipt["manifest"]["pins"]
        self._trust = _RELEASE_TRUST if digest else _TRUST

    def _load_probed(self, name: str, digest: str, probe: bool) -> None:
        self._load(name, digest)
        receipt = loads(self._raw)
        # A launcher can start another Python than before without changing itself.
        if probe and probe_python(Path(receipt["python"])) != receipt["python_version"]:
            raise ValueError("compiler Python version changed")

    def _load_release(self, download: bool, python: str | Path | None = None, *, probe: bool = False) -> None:
        """Use the published toolchain, installing or repairing it when needed

        ``probe`` also runs the Python to compare its version.
        """
        platforms, host = self.generation.platforms, host_platform()
        files = platforms.get(host)
        if files is None:
            has = ", ".join(sorted(platforms))
            raise ValueError(
                f"missing workflow-tool of generation {self.generation.epoch}, and this version of limacharlie has none "
                "to download"
                + (f" for {host}, only for {has}" if has else "")
                + f". Install it from its files: {release.FROM_FILES}"
            )
        digest = files["manifest"]["sha256"]
        name = _release_name(files)
        if python is None:
            with contextlib.suppress(FileNotFoundError, ValueError):
                return self._load_probed(name, digest, probe)
        with _install_lock():
            if python is None:
                # Another process may have just installed it.
                with contextlib.suppress(FileNotFoundError, ValueError):
                    return self._load_probed(name, digest, probe)
            self._install_files(files, name, download, python)
            self._load(name, digest)

    def _install_files(self, files: dict, name: str, download: bool, python: str | Path | None) -> None:
        # What is already here is used when its digest is right: a changed
        # Python needs a new receipt, not a new download.
        digest = files["manifest"]["sha256"]
        raw, preferred, fetched = b"", None, 0
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            old = loads(read_file(_HOME / name, 2 << 20))
            raw, preferred = canonical(old["manifest"]), str(old["python"])
        interpreter = resolve_python(python) if python is not None else _find_python(preferred)

        def get(file: dict) -> bytes:
            nonlocal fetched
            if not download:
                off = "" if release.downloads_allowed() else f", and {release.NO_DOWNLOAD} turns downloads off"
                fetch = "download it with limacharlie workflow tool install, or " if not off else ""
                raise ValueError(
                    f"missing workflow-tool of generation {self.generation.epoch}{off}: "
                    f"{fetch}install it from its files: {release.FROM_FILES}"
                )
            data = release.download(file["url"], file["size"])
            fetched += len(data)
            return data

        def binary(document: dict) -> bytes:
            with contextlib.suppress(OSError, ValueError):
                return _check_tool(document, _HOME / document["sha256"])
            return get(files["binary"])

        if sha256(raw) != digest:
            raw = get(files["manifest"])
        Toolchain._install(raw, digest, binary, interpreter, name)
        source = files["binary"]["url"].split("/")[2]
        did = f"downloaded {fetched / 1e6:.1f} MB from {source}, verified and installed" if fetched else "refreshed"
        print(
            f"limacharlie: {did} the Workflows toolchain {self.generation.version} ({host_platform()}) in {_HOME}. "
            f"Its compiler uses {interpreter}.",
            file=sys.stderr,
            flush=True,
        )

    def _receipt(self) -> dict:
        receipt = _load_receipt(self._raw, self.generation)
        _check_tool(receipt["manifest"], self._binary)
        _check_python(receipt)
        return receipt

    @_explained
    def verify(self) -> dict:
        """Recheck both trust sources and that the tool supplies the pinned catalog"""
        receipt = self._receipt()
        if probe_python(Path(receipt["python"])) != receipt["python_version"]:
            raise ValueError("compiler Python version changed, run workflow tool install again")
        if self.run("catalog").get("catalog") != self.generation.catalog:
            raise ValueError("wrong workflow-tool catalog")
        manifest = receipt["manifest"]
        return {
            "generation": self.generation.epoch,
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
            "trust": self._trust,
        }

    def session(self, command: str, handler, *, timeout: float = 300, **fields: Any) -> dict:
        """Simulate with live callbacks answered by ``handler`` (the local test loop).

        The tool runs the plan in the same deterministic simulator as the
        regional build. The keyed events and each activity, read, effect,
        approval, signal and table operation are asked of ``handler(message)
        -> reply`` instead of being matched against the case's observations.
        Nothing leaves this machine.
        """
        __tracebackhide__ = True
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

    @_explained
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
