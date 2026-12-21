"""The Workflows toolchain that belongs to this version of limacharlie.

``toolchain.json`` is part of the package. For each platform it says where the
toolchain's manifest and executable are, and gives the SHA-256 of the manifest,
which itself gives the SHA-256 of the executable. So whoever serves the files
can refuse to serve them, but cannot change what gets installed: nothing runs
before both digests match. ``tools/workflow_toolchain.py`` fills the table when
the toolchain is released. While it is empty nothing can be downloaded, and the
toolchain is installed from its files.
"""

from __future__ import annotations

import http.client
import json
import os
import ssl
import sys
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
_MIN_BYTES_PER_SECOND = 32 << 10


def table() -> dict[str, Any]:
    """The release table of this version"""
    return json.loads(files("limacharlie.workflow").joinpath("toolchain.json").read_bytes())


def downloads_allowed() -> bool:
    """False when LC_NO_TOOLCHAIN_DOWNLOAD is set to anything"""
    return not os.environ.get(NO_DOWNLOAD)


class _HttpsOnly(HTTPRedirectHandler):
    """Follow a redirect, which file hosts use, only to another https URL"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise URLError("redirected to a URL that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, size: int) -> bytes:
    """Read exactly ``size`` bytes over https, with no credentials.

    The caller checks the digest. The proxy settings of the environment apply,
    as for other requests of this package.
    """
    if not url.startswith("https://"):
        raise ValueError("the toolchain table has a URL that is not https")
    opener = build_opener(_HttpsOnly(), HTTPSHandler(context=ssl.create_default_context()))
    request = Request(url, headers={"User-Agent": "limacharlie", "Accept-Encoding": "identity"})
    deadline = time.monotonic() + 60 + size / _MIN_BYTES_PER_SECOND
    data = bytearray()
    try:
        with opener.open(request, timeout=_IDLE_SECONDS) as response:
            # One byte more than expected shows that the file is too long.
            while len(data) <= size and (chunk := response.read1(min(1 << 16, size + 1 - len(data)))):
                data.extend(chunk)
                if time.monotonic() > deadline:
                    raise TimeoutError("too slow")
    except HTTPError as exc:
        why = f"HTTP {exc.code}"
    except URLError as exc:
        why = str(exc.reason)
    except (OSError, http.client.HTTPException) as exc:
        why = str(exc) or type(exc).__name__
    else:
        if len(data) == size:
            return bytes(data)
        why = "the file does not have the expected size"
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
