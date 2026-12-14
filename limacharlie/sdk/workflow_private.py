"""Private read-only integration runner for Workflows (experimental).

A customer runs this on a host inside their own network to answer workflow
``signal`` steps that name a ``private_action``. It pulls; nothing in the
cloud can reach it, and nothing the cloud sends decides where it connects:

- It polls ``runs/search`` (``state: waiting``) for the workflows its local
  config names, reads each run, and acts only on a run whose workflow, pinned
  source digest, step and ``private_action`` all match one configured action.
- For that action it sends one fixed HTTPS ``GET`` to one fixed private
  address, with the CA, server name, path and credential the local
  administrator configured. No URL, host, header, method or body ever comes
  from a run.
- It returns only the scalar fields the config maps, as the signal's data.
  It never writes to the private service.

The API key is a dedicated org key holding exactly ``workflow.run.get`` and
``workflow.exec``; the runner refuses to start (and stops) when its token
carries any other permission, another organization, or a user. Its key id
(``kid`` in the token) is the ``apikey:<id>`` responder a signal step names.

Secrets (the API key and the private service credential) are read from files
the runner's user alone can read. They are never taken from arguments or the
environment, never written to a token cache, and never logged; neither is any
response body or signal data. Logs carry run ids, names, codes and counts.

Network rules for the private service: the configured address must be an
IP literal in a private range (10/8, 172.16/12, 192.168/16, fc00::/7); loopback,
link-local, metadata, multicast, unspecified and IPv4-mapped addresses are
refused. No DNS lookup is made (so DNS cannot redirect it), no proxy is used,
redirects are refused, TLS 1.2+ is verified against the configured CA alone
and the configured server name.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import logging
import math
import os
import random
import re
import socket
import ssl
import stat
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Iterable

from ._workflow_json import load_json
from ..errors import LimaCharlieError, ValidationError
from .workflows import Workflows, check_name

log = logging.getLogger("limacharlie.workflow_private")

CONFIG_VERSION = 1
#: Exactly the permissions the runner's key holds.
REQUIRED_PERMISSIONS = frozenset({"workflow.run.get", "workflow.exec"})
#: Private ranges an endpoint address must be in.
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
#: Addresses refused even inside a private range (cloud metadata services).
DENIED_ADDRESSES = frozenset(ipaddress.ip_address(a) for a in (
    "169.254.169.254", "169.254.170.2", "fd00:ec2::254", "fd00:ec2::23"))
MAX_ACTIONS = 16
MAX_FIELDS = 32
MAX_FIELD_PATH_PARTS = 16
MAX_STRING_FIELD_BYTES = 1024
MAX_SECRET_BYTES = 4096
DEFAULT_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 30
DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MIN_POLL_SECONDS = 10
MAX_POLL_SECONDS = 3600
DEFAULT_POLL_SECONDS = 30
#: Pages of waiting runs read per workflow per cycle (50 runs each).
MAX_PAGES_PER_CYCLE = 4
#: Runs answered per cycle across every workflow.
MAX_RUNS_PER_CYCLE = 50
#: Attempts at one waiting signal before it is left to time out.
MAX_ATTEMPTS = 3
_SEEN_LIMIT = 10000

_RUN_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_SIGNAL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*(\?[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*)?$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
_FIELD_PART_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DENIED_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection", "upgrade", "te", "trailer",
    "proxy-authorization", "proxy-connection", "keep-alive", "cookie", "expect", "accept",
    "user-agent", "forwarded", "x-forwarded-for", "x-forwarded-host",
})
_CONFIG_KEYS = {"version", "oid", "api_key_file", "poll_seconds", "actions"}
_ACTION_KEYS = {"workflow", "sha256", "step", "action", "endpoint", "fields"}
_ENDPOINT_KEYS = {
    "address", "port", "server_name", "ca_file", "path", "credential_file", "credential_header",
    "credential_prefix", "timeout_seconds", "max_response_bytes",
}


class PrivateRunnerError(LimaCharlieError):
    """The private runner cannot start or must stop (bad config, files or key)."""

    def __init__(self, message: str, suggestion: str = "") -> None:
        super().__init__(message, suggestion=suggestion)
        self.exit_code = 4


class PrivateRequestError(Exception):
    """A private request failed; ``code`` is a fixed reason, never a body or value."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _strict_json(raw: bytes) -> Any:
    return load_json(raw.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)


def _int(field: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValidationError(f"{field} must be an integer from {low} to {high}")
    return value


def _abs_path(field: str, value: Any) -> str:
    if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
        raise ValidationError(f"{field} must be an absolute file path")
    return value


def check_address(value: Any) -> str:
    """Check a private endpoint address: an IP literal in a private range, never a special one.

    Args:
        value: The address text.

    Returns:
        str: The address in canonical form.

    Raises:
        ValidationError: If it is not an allowed private IP literal.
    """
    if not isinstance(value, str):
        raise ValidationError("endpoint.address must be an IP literal (no DNS name)")
    try:
        addr = ipaddress.ip_address(value)
    except ValueError as exc:
        raise ValidationError("endpoint.address must be an IP literal (no DNS name)") from exc
    if isinstance(addr, ipaddress.IPv6Address) and (addr.ipv4_mapped or addr.sixtofour or addr.teredo):
        raise ValidationError("endpoint.address must not be an IPv4-mapped, 6to4 or Teredo address")
    if (addr in DENIED_ADDRESSES or addr.is_loopback or addr.is_link_local or addr.is_multicast
            or addr.is_unspecified or addr.is_reserved):
        raise ValidationError("endpoint.address must not be loopback, link-local, metadata, multicast, "
                              "unspecified or reserved")
    if not any(addr in net for net in PRIVATE_NETWORKS):
        raise ValidationError("endpoint.address must be in 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 or fc00::/7")
    return str(addr)


def _server_name(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValidationError("endpoint.server_name must be the service's DNS name (its TLS certificate name)")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        raise ValidationError("endpoint.server_name must be a DNS name, not an IP")
    labels = value.split(".")
    if not all(_LABEL_RE.fullmatch(label) for label in labels) or labels[-1].isdigit():
        raise ValidationError("endpoint.server_name must be a lowercase DNS name")
    return value


def _request_path(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 1024 or not _PATH_RE.fullmatch(value) or value.startswith("//"):
        raise ValidationError("endpoint.path must be a fixed absolute path (optionally a fixed query), "
                              "URL-encoded, at most 1024 characters")
    path = value.split("?", 1)[0]
    if any(seg in (".", "..") for seg in path.split("/")) or "%2e" in path.lower() or "%2f" in path.lower():
        raise ValidationError("endpoint.path must not hold dot segments or encoded separators")
    return value


def _field_path(name: str, value: Any) -> list[str]:
    if not isinstance(value, str) or not value:
        raise ValidationError(f"fields[{name!r}] must be a dotted path in the response JSON")
    parts = value.split(".")
    if len(parts) > MAX_FIELD_PATH_PARTS or not all(_FIELD_PART_RE.fullmatch(p) for p in parts):
        raise ValidationError(f"fields[{name!r}] must have at most {MAX_FIELD_PATH_PARTS} parts of "
                              "letters, digits, '_' or '-' (array indexes as digits)")
    return parts


def _check_endpoint(endpoint: Any, field: str) -> dict[str, Any]:
    if not isinstance(endpoint, dict):
        raise ValidationError(f"{field} must be an object")
    unknown = sorted(set(endpoint) - _ENDPOINT_KEYS)
    if unknown:
        raise ValidationError(f"{field}: unknown field(s): {', '.join(unknown)}")
    out: dict[str, Any] = {
        "address": check_address(endpoint.get("address")),
        "port": _int(f"{field}.port", endpoint.get("port", 443), 1, 65535),
        "server_name": _server_name(endpoint.get("server_name")),
        "ca_file": _abs_path(f"{field}.ca_file", endpoint.get("ca_file")),
        "path": _request_path(endpoint.get("path")),
        "timeout_seconds": _int(f"{field}.timeout_seconds",
                                endpoint.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS), 1, MAX_TIMEOUT_SECONDS),
        "max_response_bytes": _int(f"{field}.max_response_bytes",
                                   endpoint.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES),
                                   1, MAX_RESPONSE_BYTES),
    }
    cred = endpoint.get("credential_file")
    header = endpoint.get("credential_header")
    prefix = endpoint.get("credential_prefix")
    if cred is None:
        if header is not None or prefix is not None:
            raise ValidationError(f"{field}.credential_header and credential_prefix go with credential_file")
    else:
        out["credential_file"] = _abs_path(f"{field}.credential_file", cred)
        if not isinstance(header, str) or not _HEADER_RE.fullmatch(header) or header.lower() in _DENIED_HEADERS:
            raise ValidationError(f"{field}.credential_header must be an HTTP header name (e.g. Authorization)")
        out["credential_header"] = header
        if prefix is not None:
            if not isinstance(prefix, str) or len(prefix) > 32 or not all(" " <= c <= "~" for c in prefix):
                raise ValidationError(f"{field}.credential_prefix must be at most 32 printable ASCII characters")
            out["credential_prefix"] = prefix
    return out


def check_config(doc: Any) -> dict[str, Any]:
    """Check a runner config document (no file or network access).

    Args:
        doc: The parsed config.

    Returns:
        dict: The checked config, with defaults filled in.

    Raises:
        ValidationError: If anything has the wrong shape.
    """
    if not isinstance(doc, dict):
        raise ValidationError("the config must be a JSON object")
    unknown = sorted(set(doc) - _CONFIG_KEYS)
    if unknown:
        raise ValidationError(f"config: unknown field(s): {', '.join(unknown)}")
    if doc.get("version") != CONFIG_VERSION or isinstance(doc.get("version"), bool):
        raise ValidationError(f"config version must be {CONFIG_VERSION}")
    oid = doc.get("oid")
    if not isinstance(oid, str) or not _UUID_RE.fullmatch(oid):
        raise ValidationError("oid must be the organization ID (a lowercase UUID)")
    actions = doc.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_ACTIONS:
        raise ValidationError(f"actions must list 1 to {MAX_ACTIONS} actions")
    checked: list[dict[str, Any]] = []
    keys: set[tuple[str, str]] = set()
    for i, action in enumerate(actions):
        field = f"actions[{i}]"
        if not isinstance(action, dict):
            raise ValidationError(f"{field} must be an object")
        unknown = sorted(set(action) - _ACTION_KEYS)
        if unknown:
            raise ValidationError(f"{field}: unknown field(s): {', '.join(unknown)}")
        sha = action.get("sha256")
        if not isinstance(sha, str) or not _RUN_ID_RE.fullmatch(sha):
            raise ValidationError(f"{field}.sha256 must be the approved source digest (64 lowercase hex)")
        step = action.get("step")
        if not isinstance(step, str) or not re.fullmatch(r"^[A-Za-z0-9_-]{1,64}$", step):
            raise ValidationError(f"{field}.step must be the signal step's id")
        entry = {
            "workflow": check_name(action.get("workflow")),  # type: ignore[arg-type]
            "sha256": sha,
            "step": step,
            "action": check_name(action.get("action")),  # type: ignore[arg-type]
            "endpoint": _check_endpoint(action.get("endpoint"), f"{field}.endpoint"),
        }
        key = (entry["workflow"], entry["step"])
        if key in keys:
            raise ValidationError(f"{field}: workflow {key[0]!r} step {key[1]!r} is configured twice")
        keys.add(key)
        fields = action.get("fields")
        if not isinstance(fields, dict) or not 1 <= len(fields) <= MAX_FIELDS:
            raise ValidationError(f"{field}.fields must map 1 to {MAX_FIELDS} output names to response paths")
        entry["fields"] = {check_name(name): _field_path(name, path) for name, path in fields.items()}
        checked.append(entry)
    return {
        "version": CONFIG_VERSION,
        "oid": oid,
        "api_key_file": _abs_path("api_key_file", doc.get("api_key_file")),
        "poll_seconds": _int("poll_seconds", doc.get("poll_seconds", DEFAULT_POLL_SECONDS),
                             MIN_POLL_SECONDS, MAX_POLL_SECONDS),
        "actions": checked,
    }


def _check_file_mode(path: str, *, secret: bool, fd: int | None = None) -> os.stat_result:
    """Refuse a file others can write to, or (for a secret) read."""
    try:
        st = os.fstat(fd) if fd is not None else os.lstat(path)
    except OSError as exc:
        raise PrivateRunnerError(f"cannot read {path}: {exc.strerror}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise PrivateRunnerError(f"{path} is not a regular file")
    if os.name == "posix":
        if st.st_mode & 0o022:
            raise PrivateRunnerError(f"{path} is writable by group or others", "chmod go-w it.")
        if secret and st.st_mode & 0o077:
            raise PrivateRunnerError(f"{path} holds a secret and is readable by group or others", "chmod 600 it.")
        if secret and st.st_uid != os.getuid():
            raise PrivateRunnerError(f"{path} holds a secret and is owned by another user")
    return st


def _read_checked(path: str, limit: int, *, secret: bool) -> bytes:
    # Refuse symlinks and inspect the open descriptor, including on re-reads.
    # O_NONBLOCK prevents a substituted FIFO from hanging the runner.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as f:
            _check_file_mode(path, secret=secret, fd=f.fileno())
            return f.read(limit)
    except OSError as exc:
        raise PrivateRunnerError(f"cannot read {path}: {exc.strerror}") from exc


def read_secret_file(path: str) -> str:
    """Read one secret from a file only its owner can read (one final newline is dropped).

    Args:
        path: The file.

    Returns:
        str: The secret.

    Raises:
        PrivateRunnerError: If the file is unsafe, empty, too large or not printable ASCII.
    """
    raw = _read_checked(path, MAX_SECRET_BYTES + 2, secret=True)
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    if not raw or len(raw) > MAX_SECRET_BYTES or not all(0x20 < b < 0x7f for b in raw):
        raise PrivateRunnerError(f"{path} must hold one secret: 1 to {MAX_SECRET_BYTES} printable ASCII "
                                 "characters with no spaces")
    return raw.decode("ascii")


def load_config(path: str) -> dict[str, Any]:
    """Read and check a runner config file and the files it names (no network).

    Args:
        path: The config file (JSON; no secret goes in it).

    Returns:
        dict: The checked config.

    Raises:
        ValidationError: If the config has the wrong shape.
        PrivateRunnerError: If a file is missing or unsafe, or a CA file is invalid.
    """
    raw = _read_checked(path, 1024 * 1024 + 1, secret=False)
    if len(raw) > 1024 * 1024:
        raise ValidationError("the config is over 1 MiB")
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise ValidationError(f"the config is not valid JSON: {exc}") from exc
    config = check_config(doc)
    _check_file_mode(config["api_key_file"], secret=True)
    for action in config["actions"]:
        endpoint = action["endpoint"]
        _check_file_mode(endpoint["ca_file"], secret=False)
        tls_context(endpoint["ca_file"])
        if "credential_file" in endpoint:
            _check_file_mode(endpoint["credential_file"], secret=True)
    return config


def tls_context(ca_file: str) -> ssl.SSLContext:
    """Build a TLS 1.2+ client context that trusts only ``ca_file``.

    Args:
        ca_file: The PEM CA bundle of the private service.

    Returns:
        ssl.SSLContext: Hostname-checking, certificate-requiring context.

    Raises:
        PrivateRunnerError: If the CA file cannot be loaded.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        pem = _read_checked(ca_file, 4 * 1024 * 1024 + 1, secret=False)
        if len(pem) > 4 * 1024 * 1024:
            raise PrivateRunnerError("CA file exceeds 4 MiB")
        # Ignore labels and comments outside PEM blocks, including UTF-8 issuer names.
        blocks = re.findall(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem, re.DOTALL)
        # Never silently discard an unsupported or malformed block from a mixed bundle.
        if not blocks or len(blocks) != pem.count(b"-----BEGIN ") or len(blocks) != pem.count(b"-----END "):
            raise ValueError("expected standard PEM certificate blocks")
        context.load_verify_locations(cadata=b"\n".join(blocks).decode("ascii"))
    except (OSError, ssl.SSLError, ValueError) as exc:
        raise PrivateRunnerError(f"cannot load the CA file {ca_file}") from exc
    return context


# ---------------------------------------------------------------------------
# The fixed private request
# ---------------------------------------------------------------------------

class _PinnedConnection(http.client.HTTPConnection):
    """HTTPS to one fixed IP, verified against the configured server name; no DNS, no proxy."""

    default_port = 443

    def __init__(self, address: str, port: int, server_name: str, context: ssl.SSLContext, timeout: float) -> None:
        super().__init__(server_name, port, timeout=timeout)
        self._address = address
        self._context = context

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), timeout=self.timeout)
        try:
            peer = ipaddress.ip_address(sock.getpeername()[0])
            if peer != ipaddress.ip_address(self._address):
                raise PrivateRequestError("peer_mismatch")
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _open_connection(endpoint: dict[str, Any], context: ssl.SSLContext) -> http.client.HTTPConnection:
    return _PinnedConnection(endpoint["address"], endpoint["port"], endpoint["server_name"], context,
                             endpoint["timeout_seconds"])


def fetch(endpoint: dict[str, Any], context: ssl.SSLContext, credential: str | None,
          *, opener: Callable[[dict[str, Any], ssl.SSLContext], http.client.HTTPConnection] = _open_connection) -> Any:
    """Send the endpoint's one fixed GET and return the parsed JSON answer.

    Args:
        endpoint: A checked endpoint from the config.
        context: From :func:`tls_context`.
        credential: The credential header value, or None.
        opener: Opens the connection (tests replace it).

    Returns:
        Any: The parsed JSON (duplicate keys refused).

    Raises:
        PrivateRequestError: With a fixed code on any failure.
    """
    deadline = time.monotonic() + endpoint["timeout_seconds"]
    headers = {"Accept": "application/json", "User-Agent": "limacharlie-private-runner", "Connection": "close"}
    if credential is not None:
        headers[endpoint["credential_header"]] = endpoint.get("credential_prefix", "") + credential
    conn = opener(endpoint, context)
    try:
        try:
            conn.request("GET", endpoint["path"], headers=headers)
            resp = conn.getresponse()
        except PrivateRequestError:
            raise
        except ssl.SSLError as exc:
            raise PrivateRequestError("tls_error") from exc
        except socket.timeout as exc:
            raise PrivateRequestError("timeout") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise PrivateRequestError("connect_error") from exc
        if 300 <= resp.status < 400:
            raise PrivateRequestError("redirect_refused")
        if resp.status != 200:
            raise PrivateRequestError(f"http_{resp.status}" if 100 <= resp.status <= 599 else "http_error")
        ctype = (resp.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise PrivateRequestError("not_json")
        length = resp.getheader("Content-Length")
        if length is not None and (not length.isdigit() or int(length) > endpoint["max_response_bytes"]):
            raise PrivateRequestError("too_large")
        chunks: list[bytes] = []
        size = 0
        try:
            while True:
                if time.monotonic() > deadline:
                    raise PrivateRequestError("timeout")
                chunk = resp.read(8192)
                if not chunk:
                    break
                size += len(chunk)
                if size > endpoint["max_response_bytes"]:
                    raise PrivateRequestError("too_large")
                chunks.append(chunk)
        except PrivateRequestError:
            raise
        except socket.timeout as exc:
            raise PrivateRequestError("timeout") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise PrivateRequestError("read_error") from exc
        try:
            return _strict_json(b"".join(chunks))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise PrivateRequestError("bad_json") from exc
    finally:
        conn.close()


def map_fields(answer: Any, fields: dict[str, list[str]]) -> tuple[dict[str, Any], int]:
    """Take the mapped scalar fields from an answer.

    A missing path, an object or array, a non-finite number or a string over
    :data:`MAX_STRING_FIELD_BYTES` is left out.

    Args:
        answer: The parsed JSON answer.
        fields: Output name -> path parts.

    Returns:
        tuple: ``(data, omitted)``: the signal data and how many fields were left out.
    """
    data: dict[str, Any] = {}
    omitted = 0
    for name, parts in fields.items():
        value: Any = answer
        found = True
        for part in parts:
            if isinstance(value, dict) and part in value:
                value = value[part]
            elif isinstance(value, list) and part.isdigit() and (part == "0" or not part.startswith("0")) \
                    and int(part) < len(value):
                value = value[int(part)]
            else:
                found = False
                break
        ok = found and (
            value is None or isinstance(value, bool)
            or (isinstance(value, int) and abs(value) < 2 ** 53)
            or (isinstance(value, float) and math.isfinite(value))
            or (isinstance(value, str) and len(value.encode("utf-8", "replace")) <= MAX_STRING_FIELD_BYTES))
        if ok:
            data[name] = value
        else:
            omitted += 1
    return data, omitted


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

def token_claims(jwt: str) -> dict[str, Any]:
    """Decode a token's claims (no signature check: the token is the runner's own, fetched over TLS).

    Args:
        jwt: The token.

    Returns:
        dict: The claims.

    Raises:
        PrivateRunnerError: If the token cannot be decoded.
    """
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = load_json(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, TypeError) as exc:
        raise PrivateRunnerError("the API token cannot be decoded") from exc
    if not isinstance(claims, dict):
        raise PrivateRunnerError("the API token cannot be decoded")
    return claims


def check_identity(claims: dict[str, Any], oid: str) -> str:
    """Check the token is a dedicated org key for ``oid`` and return its responder id.

    Args:
        claims: From :func:`token_claims`.
        oid: The configured organization.

    Returns:
        str: ``apikey:<key id>``.

    Raises:
        PrivateRunnerError: If the key is a user's, is for another org, has
            no key id, or holds any permission other than
            :data:`REQUIRED_PERMISSIONS`.
    """
    if claims.get("uid"):
        raise PrivateRunnerError("the runner's key is a user API key", "Use an org API key made for the runner.")
    if claims.get("oid") != [oid]:
        raise PrivateRunnerError("the runner's key is not for exactly the configured organization")
    perms = claims.get("perms")
    if not isinstance(perms, list) or set(perms) != REQUIRED_PERMISSIONS:
        raise PrivateRunnerError(
            "the runner's key must hold exactly workflow.run.get and workflow.exec",
            "Make a dedicated org API key with only those two permissions.")
    kid = claims.get("kid")
    if not isinstance(kid, str) or not _SIGNAL_ID_RE.fullmatch(kid):
        raise PrivateRunnerError("the runner's token carries no API key id")
    return f"apikey:{kid}"


def connect(config: dict[str, Any]) -> tuple[Workflows, Callable[[], str]]:
    """Open the runner's own API session from its key file and check the key.

    The token is minted with an explicit lifetime, which keeps it out of the
    shared token cache, and no debug callback is set, so no request is logged.

    Args:
        config: From :func:`load_config`.

    Returns:
        tuple: ``(workflows, identity)``; ``identity()`` re-checks the current
            token and returns the responder id.

    Raises:
        PrivateRunnerError: If the key is not a dedicated runner key.
    """
    from ..client import Client
    from .organization import Organization

    class _RunnerClient(Client):
        def refresh_jwt(self, expiry: int | None = None, oid_override: str | None = None) -> None:
            super().refresh_jwt(expiry=expiry or 3600, oid_override=oid_override)

    client = _RunnerClient(oid=config["oid"], api_key=read_secret_file(config["api_key_file"]), jwt="")
    client._jwt = None  # never reuse a cached token
    client.refresh_jwt()

    def identity() -> str:
        return check_identity(token_claims(client._jwt or ""), config["oid"])

    identity()
    return Workflows(Organization(client)), identity


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------

class PrivateRunner:
    """Answers private signal steps for the configured workflows. One instance per config."""

    def __init__(self, config: dict[str, Any], workflows: Workflows, identity: Callable[[], str], *,
                 fetcher: Callable[..., Any] = fetch,
                 contexts: dict[str, ssl.SSLContext] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._wf = workflows
        self._identity = identity
        self._fetch = fetcher
        self._clock = clock
        self._contexts = contexts if contexts is not None else {
            a["endpoint"]["ca_file"]: tls_context(a["endpoint"]["ca_file"]) for a in config["actions"]}
        self._credentials = {
            a["endpoint"]["credential_file"]: read_secret_file(a["endpoint"]["credential_file"])
            for a in config["actions"] if "credential_file" in a["endpoint"]}
        self._by_step = {(a["workflow"], a["step"]): a for a in config["actions"]}
        # (run_id, signal_id) -> (attempts, retry_after). Bounded; the oldest entry goes first.
        self._seen: OrderedDict[tuple[str, str], tuple[int, float]] = OrderedDict()

        self._cursors: dict[str, str | None] = {}
        self._recheck: OrderedDict[str, float] = OrderedDict()

    def _workflows(self) -> list[str]:
        return sorted({a["workflow"] for a in self._config["actions"]})

    def _waiting(self, workflow: str) -> Iterable[str]:
        cursor = self._cursors.get(workflow)
        for _ in range(MAX_PAGES_PER_CYCLE):
            try:
                page = self._wf.list_runs(state="waiting", workflow=workflow, cursor=cursor)
            except LimaCharlieError:
                self._cursors.pop(workflow, None)
                raise
            for row in page.get("runs") or []:
                run_id = row.get("run_id") if isinstance(row, dict) else None
                if isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id) and row.get("workflow") in (None, workflow):
                    yield run_id
            cursor = page.get("cursor") or None
            # Only advance after consuming the whole page. A cycle budget
            # reached mid-page must leave the other rows for the next pass.
            self._cursors[workflow] = cursor
            if not cursor:
                return

    def _match(self, run: Any, run_id: str, workflow: str, responder: str) -> dict[str, Any] | None:
        """The configured action this run waits on, or None when anything differs."""
        if not isinstance(run, dict) or run.get("run_id") != run_id or run.get("workflow") != workflow \
                or run.get("state") != "waiting":
            return None
        action = self._by_step.get((workflow, run.get("step")))  # type: ignore[arg-type]
        if action is None or run.get("sha256") != action["sha256"] or run.get("private_action") != action["action"]:
            return None
        if "responder" in run and run["responder"] != responder:
            return None
        signal_id = run.get("signal_id")
        if not isinstance(signal_id, str) or not _SIGNAL_ID_RE.fullmatch(signal_id):
            return None
        return action

    def _due(self, key: tuple[str, str], now: float) -> bool:
        entry = self._seen.get(key)
        if entry is None:
            return True
        attempts, retry_after = entry
        return attempts < MAX_ATTEMPTS and now >= retry_after

    def _remember(self, key: tuple[str, str], now: float, *, final: bool) -> None:
        attempts, _ = self._seen.pop(key, (0, 0.0))
        attempts = MAX_ATTEMPTS if final else attempts + 1
        self._seen[key] = (attempts, now + min(600.0, 30.0 * 2 ** attempts))
        while len(self._seen) > _SEEN_LIMIT:
            self._seen.popitem(last=False)

    def run_once(self) -> dict[str, int]:
        """Poll once and answer what is due.

        Returns:
            dict: Counts: ``signalled``, ``skipped``, ``failed``.

        Raises:
            PrivateRunnerError: If the key no longer passes the identity check.
            LimaCharlieError: If listing runs fails for a single configured workflow.
        """
        responder = self._identity()
        counts = {"signalled": 0, "skipped": 0, "failed": 0}
        handled = 0
        for workflow in self._workflows():
            # A failure listing one workflow must not starve the others.
            waiting = iter(self._waiting(workflow))
            while True:
                try:
                    run_id = next(waiting)
                except StopIteration:
                    break
                except PrivateRunnerError:
                    raise
                except LimaCharlieError as exc:
                    if len(self._workflows()) == 1:
                        raise
                    log.warning("workflow %s: listing failed (%s)", workflow, type(exc).__name__)
                    counts["failed"] += 1
                    break
                if handled >= MAX_RUNS_PER_CYCLE:
                    return counts
                now = self._clock()
                if self._recheck.get(run_id, 0) > now:
                    counts["skipped"] += 1
                    continue
                self._recheck.pop(run_id, None)
                try:
                    run = self._wf.get_run(run_id)
                except PrivateRunnerError:
                    raise
                except LimaCharlieError as exc:
                    log.warning("run %s: read failed (%s)", run_id, type(exc).__name__)
                    counts["failed"] += 1
                    continue
                action = self._match(run, run_id, workflow, responder)
                if action is None:
                    self._defer_read(run_id, now)
                    counts["skipped"] += 1
                    continue
                key = (run_id, run["signal_id"])
                now = self._clock()
                if not self._due(key, now):
                    counts["skipped"] += 1
                    continue
                handled += 1
                self._defer_read(run_id, now)
                counts[self._answer(run_id, run["signal_id"], action, key, now)] += 1
        return counts

    def _defer_read(self, run_id: str, now: float) -> None:
        # A run can move to a different signal, so never cache a run ID
        # permanently. The signal-specific dispatch guard is independent.
        self._recheck[run_id] = now + min(60, 2 * self._config["poll_seconds"])
        if len(self._recheck) > _SEEN_LIMIT:
            self._recheck.popitem(last=False)

    def _answer(self, run_id: str, signal_id: str, action: dict[str, Any], key: tuple[str, str], now: float) -> str:
        endpoint = action["endpoint"]
        try:
            answer = self._fetch(endpoint, self._contexts[endpoint["ca_file"]],
                                 self._credentials.get(endpoint.get("credential_file", "")))
        except PrivateRequestError as exc:
            log.warning("run %s: %s/%s private request failed (%s)", run_id, action["workflow"], action["action"],
                        exc.code)
            self._remember(key, now, final=False)
            return "failed"
        data, omitted = map_fields(answer, action["fields"])
        # A signal is a write: it is sent once and never repeated for this signal id.
        self._remember(key, now, final=True)
        try:
            self._wf.signal_run(run_id, action["step"], signal_id, data)
        except PrivateRunnerError:
            raise
        except LimaCharlieError as exc:
            log.warning("run %s: signal failed (%s)", run_id, type(exc).__name__)
            return "failed"
        log.info("run %s: %s/%s answered (%d fields, %d left out)", run_id, action["workflow"], action["action"],
                 len(data), omitted)
        return "signalled"

    def run_forever(self, stop: threading.Event) -> None:
        """Poll until ``stop`` is set. A listing failure waits for the next cycle.

        Args:
            stop: Set it to stop after the current cycle.

        Raises:
            PrivateRunnerError: If the key stops passing the identity check.
        """
        while not stop.is_set():
            try:
                counts = self.run_once()
                if any(counts.values()):
                    log.info("cycle: %(signalled)d signalled, %(skipped)d skipped, %(failed)d failed", counts)
            except PrivateRunnerError:
                raise
            except LimaCharlieError as exc:
                log.warning("cycle failed (%s)", type(exc).__name__)
            period = self._config["poll_seconds"]
            stop.wait(period * (0.9 + 0.2 * random.random()))  # noqa: S311 - jitter only
