"""The Workflows toolchains that belong to this version of limacharlie.

``toolchain.json`` is part of the package, with one entry for each generation
(generation.py). For each platform it says where the toolchain's manifest and
executable are, and gives the SHA-256 of the manifest, which itself gives the
SHA-256 of the executable. So whoever serves the files can refuse to serve them,
but cannot change what gets installed: nothing runs before both digests match.
``tools/workflow_toolchain.py`` adds an entry when a toolchain is released.
Without files for a platform, it is installed from its files.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import time
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

NO_DOWNLOAD = "LC_NO_TOOLCHAIN_DOWNLOAD"
FROM_FILES = (
    "limacharlie workflow tool install --binary FILE --manifest FILE --sha256 DIGEST "
    "--python /path/to/python3.13"
)
# Where an installed CPython 3.13 usually is, after the directories of PATH.
_PYTHON_DIRS = (
    "/usr/bin",
    "/usr/local/bin",
    "/opt/homebrew/bin",
    "/Library/Frameworks/Python.framework/Versions/3.13/bin",
    "~/.local/bin",
)
_IDLE_SECONDS = 30
_BASE_SECONDS = 60
_MIN_BYTES_PER_SECOND = 32 << 10


def table() -> list[dict[str, Any]]:
    """The release table of this version, one entry for each generation"""
    return json.loads(files("limacharlie.workflow").joinpath("toolchain.json").read_bytes())


def downloads_allowed() -> bool:
    """False when LC_NO_TOOLCHAIN_DOWNLOAD is set to anything"""
    return not os.environ.get(NO_DOWNLOAD)


class _HttpsOnly(HTTPRedirectHandler):
    """Follow a redirect, which file hosts use, only to another https URL"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The base class reads the whole body of the redirect, whatever its
        # size. Reading a closed response gives nothing.
        fp.close()
        if not newurl.lower().startswith("https://"):
            raise URLError("redirected to a URL that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _Connection(http.client.HTTPSConnection):
    """A connection that another thread can end, and that never starts or continues late"""

    deadline = 0.0
    live: socket.socket | None = None

    def connect(self):
        self._check()
        super().connect()
        self.live = self.sock
        # abort() may have run before there was a socket to end.
        self._check()

    def _check(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("too slow")

    def abort(self):
        self.deadline = 0.0
        # The plain shutdown leaves the TLS state to the thread that uses it.
        # During a TLS handshake there is no socket to end: the idle timeout
        # ends it, and connect() then stops at the deadline.
        with contextlib.suppress(OSError):
            if sock := self.live or self.sock:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)


class _Https(HTTPSHandler):
    def __init__(self, deadline: float):
        super().__init__()
        self.deadline = deadline
        self.connections: list[_Connection] = []

    def https_open(self, req):
        def connect(host, **kwargs):
            connection = _Connection(host, context=ssl.create_default_context(), **kwargs)
            connection.deadline = self.deadline
            self.connections.append(connection)
            return connection

        return self.do_open(connect, req)


def _fetch(url: str, size: int, https: _Https) -> bytes:
    """Read at most one byte more than ``size``, which shows that the file is too long"""
    request = Request(url, headers={"User-Agent": "limacharlie", "Accept-Encoding": "identity"})
    data = bytearray()
    with build_opener(_HttpsOnly(), https).open(request, timeout=_IDLE_SECONDS) as response:
        while len(data) <= size and (chunk := response.read1(min(1 << 16, size + 1 - len(data)))):
            data.extend(chunk)
            if time.monotonic() >= https.deadline:
                raise TimeoutError("too slow")
    return bytes(data)


def download(url: str, size: int) -> bytes:
    """Read exactly ``size`` bytes over https, with no credentials.

    The caller checks the digest. The proxy settings of the environment apply,
    as for other requests of this package.
    """
    if not url.startswith("https://"):
        raise ValueError("the toolchain table has a URL that is not https")
    seconds = _BASE_SECONDS + size / _MIN_BYTES_PER_SECOND
    https = _Https(time.monotonic() + seconds)
    result: list[bytes | Exception] = []

    def work():
        try:
            result.append(_fetch(url, size, https))
        except Exception as exc:
            result.append(exc)

    # The other side chooses how long each step takes and how many there are:
    # names, addresses, a proxy, interim answers, redirects. So the deadline is
    # kept from outside, over all of them.
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    try:
        thread.join(seconds)
    finally:
        # Also after Ctrl-C: the process may go on, and the download must not.
        got = result[0] if result else TimeoutError("too slow")
        if not result:
            https.deadline = 0.0
            for connection in list(https.connections):
                connection.abort()
    if isinstance(got, bytes):
        if len(got) == size:
            return got
        why = "the file does not have the expected size"
    elif isinstance(got, HTTPError):
        got.close()
        why = f"HTTP {got.code}"
    elif isinstance(got, (OSError, http.client.HTTPException, ValueError)):
        # A ValueError is a redirect to something that is not a URL.
        why = str(getattr(got, "reason", None) or got) or type(got).__name__
    else:
        raise got
    raise ValueError(
        f"cannot download {url}: {why}. Try again, or install the toolchain from its files: {FROM_FILES}"
    )


def python_candidates(preferred: str | None = None) -> list[Path]:
    """Absolute paths where a CPython 3.13 may be, best first.

    This interpreter comes before the directories of PATH. A relative entry of
    PATH is left out: it would name a file of the current directory.
    """
    found = [preferred] if preferred else []
    if sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 13) and sys.executable:
        found.append(sys.executable)
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(d)]
    found += [os.path.join(os.path.expanduser(d), "python3.13") for d in (*dirs, *_PYTHON_DIRS)]
    return [Path(p) for p in dict.fromkeys(found) if os.path.isabs(p) and os.path.exists(p)]
