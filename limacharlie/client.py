"""HTTP client for LimaCharlie API v2.

Handles JWT generation/refresh, retry with exponential backoff,
rate limit awareness, and request debugging.

When ``print_debug_fn`` is supplied, every HTTP request/response is
logged to stderr in a format similar to Apache libcloud's debug output:
method, URL, request headers (Authorization value masked), request body,
response status, response headers, and response body (truncated to
DEBUG_RESPONSE_BODY_LIMIT chars unless ``debug_full_response=True``).
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import sys
import threading
import time
import uuid
import zlib
from http.client import HTTPException
from typing import Any, Callable, Sequence
from urllib.error import HTTPError
from urllib.parse import quote as urlescape
from urllib.parse import urlencode
from urllib.request import Request as URLRequest
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener, urlopen

from . import _http_compression
from .config import resolve_credentials
from .errors import (
    ApiError,
    AuthenticationError,
    LimaCharlieError,
    RateLimitError,
    ResponseDecodeError,
    ValidationError,
    error_from_status_code,
)
from .user_agent_utils import build_user_agent

try:
    from ._version import version as __version__
except ImportError:
    __version__ = "0.0.0.dev0"



class _NoSyncRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _is_sync(url, params):
    return (url.lstrip("/") == "extension/request/ext-infrastructure"
            and params is not None and params.get("action") in ("fetch", "push"))


def _root_from_env(name: str, default: str) -> str:
    """Return the service root named by environment variable *name*, or *default*.

    ``LC_API_URL`` and ``LC_JWT_URL`` point the SDK and CLI at a LimaCharlie
    deployment other than the public one, such as a local development stack
    (``LC_API_URL=http://127.0.0.1:9090 LC_JWT_URL=http://127.0.0.1:8135``).
    Unset or empty keeps the public roots. A value that is not an absolute
    http(s) URL is refused rather than ignored: silently falling back to the
    public API would send the caller's credentials somewhere they did not ask
    for.
    """
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    if not (value.startswith("https://") or value.startswith("http://")):
        raise ValueError(f"{name}={value!r}: want an absolute http:// or https:// URL")
    return value.rstrip("/")


ROOT_URL = _root_from_env("LC_API_URL", "https://api.limacharlie.io")
API_VERSION = "v1"
JWT_URL = _root_from_env("LC_JWT_URL", "https://jwt.limacharlie.io")

# Bounds a token request without a timeout of its own: a silent service must not hang the caller.
_JWT_TIMEOUT_SECONDS = 60
_OAUTH_REFRESH = threading.Lock()

HTTP_OK = 200
HTTP_UNAUTHORIZED = 401
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503
HTTP_GATEWAY_TIMEOUT = 504


def parse_retry_after(value: str | None, now: float | None = None) -> int | None:
    """Parse an HTTP ``Retry-After`` header into whole seconds from now.

    Both forms RFC 9110 allows are read: delay-seconds (``"30"``) and an
    HTTP-date. A date in the past is 0. Anything else — absent, empty,
    negative, garbage — is ``None``, meaning "the server did not say", which
    is different from "retry now".
    """
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        # Clamped here so a hostile or broken header can neither overflow the int
        # parser (Python refuses very long digit strings) nor mean "forever".
        if len(value) > 9:
            return 999_999_999
        return int(value)
    try:
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None or when.tzinfo is None:
        return None
    current = time.time() if now is None else now
    return max(0, int(when.timestamp() - current + 0.999))


# Default limit for response body in debug output. Bodies longer than
# this are truncated with a "[truncated]" marker. Use debug_full_response=True
# on the Client (or --debug-full on the CLI) to disable truncation.
DEBUG_RESPONSE_BODY_LIMIT = 2048

# What the debug output shows instead of a request body that carries a one-time secret.
_REDACTED_BODY = b"<request body redacted: it carries a secret>"

# Set to a non-empty value other than 0/false/no/off to stop the client from
# asking for compressed responses. See Client(compressed_responses=...).
ENV_NO_RESPONSE_COMPRESSION = "LC_NO_RESPONSE_COMPRESSION"


def _response_compression_disabled_by_env() -> bool:
    """Return True when ``LC_NO_RESPONSE_COMPRESSION`` turns compression off.

    Any non-empty value turns it off except ``0``, ``false``, ``no`` and
    ``off`` (case-insensitive), which read as "not set" so that
    ``LC_NO_RESPONSE_COMPRESSION=0`` does what it says.
    """
    value = os.environ.get(ENV_NO_RESPONSE_COMPRESSION, "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


# Headers whose values are masked in debug output to avoid leaking secrets.
_SENSITIVE_HEADERS = frozenset({"authorization", "x-api-key", "cookie", "set-cookie"})


def _create_ssl_context() -> ssl.SSLContext | None:
    """Create an SSL context with OpenSSL 3.0+ compatibility."""
    try:
        ctx = ssl.create_default_context()
        if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
            ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        return ctx
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            return None


def _build_user_agent() -> str:
    return build_user_agent("lc-cli", __version__)


class Client:
    """HTTP client for LimaCharlie API.

    Handles authentication (JWT generation/refresh), retry logic with
    exponential backoff, and rate limit awareness.

    Usage:
        client = Client(oid="...", api_key="...")
        data = client.request("GET", "sensors")

    Or as context manager:
        with Client(oid="...", api_key="...") as client:
            data = client.request("GET", "sensors")

    Responses are requested compressed and decoded transparently; see the
    ``compressed_responses`` argument.

    Credential resolution order:
        explicit params > env vars > config file
    """

    # Whether requests carry Accept-Encoding, and the most bytes a compressed
    # response may decode to (None: no limit). Set per instance by __init__;
    # these class defaults cover instances built without it (Client.__new__).
    _compressed_responses: bool = True
    _max_decoded_bytes: int | None = _http_compression.DEFAULT_MAX_DECODED_BYTES

    def __init__(
        self,
        oid: str | None = None,
        api_key: str | None = None,
        uid: str | None = None,
        environment: str | None = None,
        jwt: str | None = None,
        is_retry_quota_errors: bool = False,
        print_debug_fn: Callable[[str], None] | None = None,
        on_refresh_auth: Callable[[Client], None] | None = None,
        inv_id: str | None = None,
        timeout: int = 600,
        debug_full_response: bool = False,
        debug_curl: bool = False,
        debug_verbose: bool = True,
        compressed_responses: bool | None = None,
        max_decoded_response_bytes: int | None = None,
    ) -> None:
        """Initialize the client.

        Args:
            oid: Organization ID (UUID string).
            api_key: API key (UUID string).
            uid: User ID for user-scoped API keys.
            environment: Named environment from config file.
            jwt: Pre-generated JWT (skips generation).
            is_retry_quota_errors: Auto-retry on 429 rate limit errors.
            print_debug_fn: Callback for debug messages. When set, every
                HTTP request/response is logged with headers and body.
            on_refresh_auth: Callback invoked when JWT is refreshed.
            inv_id: Investigation ID for tracking.
            timeout: Default request timeout in seconds.
            debug_full_response: When True, do not truncate response bodies
                in debug output. Default False (truncate to
                DEBUG_RESPONSE_BODY_LIMIT chars).
            debug_curl: When True, print a reproducible curl command for
                each request to stderr. Sensitive header values use environment-variable placeholders
                (LC_TOKEN is the complete Authorization header). URLs and
                bodies are not redacted; inspect output before sharing.
            debug_verbose: When True (default), print verbose request/response
                details. Set to False when only curl output is desired
                (--debug-curl without --debug).
            compressed_responses: Ask the server for compressed response
                bodies (``Accept-Encoding: zstd, gzip`` when a Zstandard
                decoder is importable, else ``gzip``) and decode them
                transparently.
                Return values are identical either way; only the bytes on
                the wire change. ``None`` (default) turns it on unless the
                ``LC_NO_RESPONSE_COMPRESSION`` environment variable is set.
                A compressed response is decoded even when this is off.
            max_decoded_response_bytes: The most bytes a compressed response
                may decode to; a larger one raises ResponseDecodeError instead
                of being inflated in memory. ``None`` (default) reads the
                ``LC_MAX_DECODED_RESPONSE_BYTES`` environment variable, or
                uses 1 GiB. 0 or a negative number removes the limit.
                Uncompressed responses are never limited.
        """
        creds = resolve_credentials(
            oid=oid,
            api_key=api_key,
            uid=uid,
            environment=environment,
        )

        self._oid = creds["oid"]
        self._uid = creds["uid"]
        self._api_key = creds["api_key"]
        self._oauth_creds = creds["oauth"]
        self._environment = environment
        self._debug_fn = print_debug_fn
        self._jwt = jwt
        # The credentials above may come from the environment or the config
        # file, so they need not belong to the identity of a given JWT.
        self._given_jwt = jwt
        # Whether the caller chose the credentials too, so that they may renew that JWT.
        self._given_credentials = api_key is not None or environment is not None
        # Tokens that cover the home organizations of D&R rules too. See sdk/_home_orgs.py.
        self._home_tokens: dict[tuple[str, tuple[str, ...], bool], str] = {}
        if self._jwt is None:
            from .jwt_cache import get_cached_jwt, _get_cache_path, _decode_jwt_exp

            # Mirror the auth path selection in refresh_jwt: if oauth_creds
            # is set, OAuth path is used regardless of api_key. Pass
            # credentials accordingly so the cache key matches what
            # _refresh_jwt_oauth / refresh_jwt will write.
            if self._oauth_creds is not None:
                cache_api_key = None
                cache_oauth = self._oauth_creds
            else:
                cache_api_key = self._api_key
                cache_oauth = None
            self._debug(f"JWT cache: checking {_get_cache_path()}")
            self._jwt = get_cached_jwt(
                self._oid, cache_api_key, cache_oauth, self._uid,
            )
            if self._jwt is not None:
                exp = _decode_jwt_exp(self._jwt)
                remaining = int(exp - time.time()) if exp else 0
                self._debug(
                    f"JWT cache: hit, reusing cached token "
                    f"(expires in {remaining}s, {remaining // 60}m)"
                )
            else:
                self._debug("JWT cache: miss, will fetch fresh token on first request")
        else:
            self._debug("JWT: using pre-generated token, skipping cache")
        self._is_retry_quota_errors = is_retry_quota_errors
        self._debug_full_response = debug_full_response
        self._debug_curl = debug_curl
        self._debug_curl_only = debug_curl and not debug_verbose
        self._on_refresh_auth = on_refresh_auth
        self._inv_id = inv_id
        self._timeout = timeout
        self._ssl_context = _create_ssl_context()
        self._user_agent = _build_user_agent()
        if compressed_responses is None:
            compressed_responses = not _response_compression_disabled_by_env()
        self._compressed_responses = bool(compressed_responses)
        if max_decoded_response_bytes is None:
            self._max_decoded_bytes = _http_compression.max_decoded_bytes_from_env()
        else:
            self._max_decoded_bytes = max_decoded_response_bytes if max_decoded_response_bytes > 0 else None

    @property
    def oid(self) -> str | None:
        """The organization ID this client is authenticated to."""
        return self._oid

    @property
    def uid(self) -> str | None:
        """The user ID for user-scoped API keys, or None."""
        return self._uid

    def __enter__(self) -> Client:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: Any) -> bool:
        return False

    def _debug(self, msg: str) -> None:
        if self._debug_fn is not None:
            from datetime import datetime, timezone

            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
            self._debug_fn(f"{ts}: {msg}")

    def _read_body(self, fp: Any, resp_headers: list[tuple[str, str]]) -> bytes:
        """Read a response body, removing the content coding it arrived in.

        Raises:
            ResponseDecodeError: The body is in an unsupported coding, or its
                compressed stream is truncated or corrupt.
        """
        decoded = _http_compression.read_body(
            fp, _http_compression.content_codings(resp_headers), self._max_decoded_bytes,
        )
        if decoded.wire_bytes is not None and self._debug_fn is not None and not self._debug_curl_only:
            self._debug(
                f"Response body: {decoded.wire_bytes} bytes {decoded.encoding} "
                f"on the wire, {len(decoded.body)} bytes decoded"
            )
        return decoded.body

    def _read_error_body(self, e: HTTPError, resp_headers: list[tuple[str, str]] | None = None) -> bytes:
        """Read an HTTP error response's body, decoded like a success body.

        A body that fails to decode is replaced by a short description of the
        failure, so the status code still reaches the caller's error handling
        (auth refresh, rate-limit backoff, the error message) instead of being
        masked by a decode error.
        """
        if resp_headers is None:
            resp_headers = list(e.headers.items()) if getattr(e, "headers", None) is not None else []
        try:
            return self._read_body(e, resp_headers)
        except ResponseDecodeError as exc:
            self._debug(f"Error response body not decodable: {exc.raw_message}")
            return f"<undecodable {exc.encoding} error response body: {exc.raw_message}>".encode()

    def _add_accept_encoding(self, request: URLRequest) -> None:
        """Ask for a compressed response unless turned off or set by the caller.

        The value names only codings this process can decode: ``zstd, gzip``
        with a Zstandard decoder available, else ``gzip``.
        """
        if self._compressed_responses and not request.has_header("Accept-encoding"):
            request.add_header("Accept-Encoding", _http_compression.ACCEPT_ENCODING)

    @staticmethod
    def _mask_headers(headers: dict[str, str] | list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Return headers with sensitive values masked for debug output."""
        items = headers.items() if isinstance(headers, dict) else headers
        masked = []
        for name, value in items:
            if name.lower() in _SENSITIVE_HEADERS:
                # Show first 12 chars so you can identify which token it is.
                visible = value[:12] if len(value) > 12 else value
                masked.append((name, f"{visible}...REDACTED"))
            else:
                masked.append((name, value))
        return masked

    def _debug_request(self, verb: str, url: str, headers: dict[str, str], body: bytes | None,
                       redact_body: bool = False) -> None:
        """Log full request details in libcloud-style debug format."""
        if self._debug_fn is None or self._debug_curl_only:
            return
        if redact_body and body:
            body = _REDACTED_BODY
        lines = [f"--- request {verb} {url} ---"]
        for name, value in self._mask_headers(headers):
            lines.append(f"  {name}: {value}")
        if body and verb in ("POST", "PUT", "PATCH"):
            try:
                body_str = body.decode("utf-8", errors="replace")
            except Exception:
                body_str = f"<binary {len(body)} bytes>"
            # Truncate request body too if very large.
            if not self._debug_full_response and len(body_str) > DEBUG_RESPONSE_BODY_LIMIT:
                body_str = body_str[:DEBUG_RESPONSE_BODY_LIMIT] + f"... [truncated, {len(body)} bytes total]"
            lines.append(f"  body: {body_str}")
        self._debug("\n".join(lines))

    def _debug_response(self, status: int, resp_headers: list[tuple[str, str]], body_str: str) -> None:
        """Log full response details in libcloud-style debug format."""
        if self._debug_fn is None or self._debug_curl_only:
            return

        lines = [f"--- response {status} ---"]
        for name, value in self._mask_headers(resp_headers):
            lines.append(f"  {name}: {value}")
        if body_str:
            if not self._debug_full_response and len(body_str) > DEBUG_RESPONSE_BODY_LIMIT:
                lines.append(f"  body: {body_str[:DEBUG_RESPONSE_BODY_LIMIT]}... [truncated, {len(body_str)} chars total, use --debug-full to see all]")
            else:
                lines.append(f"  body: {body_str}")
        self._debug("\n".join(lines))

    def _debug_curl_cmd(self, verb: str, url: str, headers: dict[str, str], body: bytes | None,
                        redact_body: bool = False) -> None:
        """Print a reproducible curl command for the request.

        Sensitive header values are replaced with required environment variables.
        LC_TOKEN contains the complete Authorization header value, including its
        scheme. URLs, bodies and other headers remain verbatim: inspect output
        before sharing. All literal arguments remain shell-quoted.

        Inspired by Apache libcloud's LoggingConnection._log_curl()
        (Apache 2.0 license).
        """
        import shlex

        if self._debug_fn is None or not self._debug_curl:
            return
        if redact_body and body:
            body = _REDACTED_BODY

        parts = ["curl -i --compressed"]

        if verb == "HEAD":
            parts.append("--head")
        elif verb != "GET":
            parts.append(f"-X {verb}")

        secret_vars = {
            "authorization": "LC_TOKEN",
            "x-api-key": "LC_API_KEY",
            "cookie": "LC_COOKIE",
            "set-cookie": "LC_SET_COOKIE",
        }
        for name, value in headers.items():
            secret_var = secret_vars.get(name.lower())
            if secret_var:
                # Quote the literal prefix separately from the deliberately
                # expanded variable. Shell expansion does not re-evaluate the
                # variable's contents as commands, and an unset value fails closed.
                prefix = shlex.quote(f"{name}: ")
                placeholder = '${' + secret_var + ':?Set ' + secret_var + ' to the full header value}'
                parts.append(f'-H {prefix}"{placeholder}"')
            else:
                parts.append(f"-H {shlex.quote(f'{name}: {value}')}")

        if body and verb in ("POST", "PUT", "PATCH"):
            try:
                body_str = body.decode("utf-8", errors="replace")
                parts.append(f"--data-binary {shlex.quote(body_str)}")
            except Exception:
                parts.append(f"--data-binary '<binary {len(body)} bytes>'")

        parts.append(shlex.quote(url))
        self._debug(" \\\n  ".join(parts))

    @staticmethod
    def unwrap(data: str, is_raw: bool = False) -> Any:
        """Decompress gzip+base64 encoded data from the API.

        Used when is_compressed=true is set on requests. The API returns
        data as base64-encoded gzip-compressed JSON.

        Args:
            data: Base64-encoded gzip-compressed string.
            is_raw: If True, return raw bytes instead of parsed JSON.

        Returns:
            Parsed JSON object or raw bytes.
        """
        if is_raw:
            return zlib.decompress(base64.b64decode(data), 16 + zlib.MAX_WBITS)
        else:
            return json.loads(zlib.decompress(base64.b64decode(data), 16 + zlib.MAX_WBITS).decode())

    def get_jwt(self, expiry_hours: float | None = None) -> str:
        """Generate a JWT token with optional custom expiry.

        Useful for long-running operations like search queries that may
        run for several hours. By default, JWTs expire after ~1 hour.
        For operations that take longer, specify a custom expiry in hours.

        If the currently cached JWT already has enough remaining TTL to
        cover the requested expiry_hours, it is reused instead of
        generating a new one. This avoids unnecessary JWT requests when
        running multiple search commands in sequence.

        Args:
            expiry_hours: Token validity duration in hours. If None, uses
                the default expiry (~1 hour). For long-running search
                queries, use 4-8 hours depending on expected duration.

        Returns:
            The JWT token string.

        Raises:
            AuthenticationError: If token generation fails.
            ValidationError: If expiry_hours is not positive.
        """
        import time as time_module
        from .errors import ValidationError

        # jwt.limacharlie.io reads "expiry" as a lifetime in seconds, not as
        # an absolute timestamp.
        expiry_seconds: int | None = None
        if expiry_hours is not None:
            if expiry_hours <= 0:
                raise ValidationError(
                    f"Token expiry must be positive, got {expiry_hours} hours.",
                    suggestion="Use a positive number of hours (e.g. --token-expiry 8).",
                )
            expiry_seconds = max(1, int(expiry_hours * 3600))

        # If we already have a JWT (from cache or prior call), check if it
        # has enough remaining TTL for the requested expiry. If so, reuse it.
        if self._jwt is not None and expiry_hours is not None:
            from .jwt_cache import _decode_jwt_exp

            current_exp = _decode_jwt_exp(self._jwt)
            if current_exp is not None:
                remaining_hours = (current_exp - time_module.time()) / 3600
                if remaining_hours >= expiry_hours:
                    self._debug(
                        f"JWT: reusing current token "
                        f"({remaining_hours:.1f}h remaining >= {expiry_hours}h requested)"
                    )
                    return self._jwt
                self._debug(
                    f"JWT: current token has {remaining_hours:.1f}h remaining, "
                    f"need {expiry_hours}h, fetching new one"
                )

        self.refresh_jwt(expiry=expiry_seconds)

        if self._jwt is None:
            from .errors import AuthenticationError
            raise AuthenticationError("Failed to generate JWT token.")

        # Cache the long-lived JWT so subsequent CLI invocations reuse it.
        # Mirror auth path selection: OAuth takes priority over api_key.
        if expiry_seconds is not None:
            from .jwt_cache import put_cached_jwt

            self._debug(
                f"JWT cache: writing long-lived token to disk "
                f"(requested {expiry_hours}h expiry)"
            )
            if self._oauth_creds is not None:
                put_cached_jwt(
                    self._jwt, self._oid, None, self._oauth_creds, self._uid
                )
            else:
                put_cached_jwt(
                    self._jwt, self._oid, self._api_key, None, self._uid
                )

        return self._jwt

    def refresh_jwt(
        self, expiry: int | None = None, oid_override: str | None = None, timeout: float | None = None
    ) -> None:
        """Generate or refresh a JWT token.

        Args:
            expiry: Optional JWT lifetime in seconds from now (not an
                absolute timestamp). None uses the server default (1 hour).
            oid_override: Optional OID override. Pass '-' for minimal JWT
                         (UID only, no org permissions).
            timeout: Seconds to wait for the token service. None waits up to
                a minute.
        """
        effective_oid = oid_override if oid_override is not None else self._oid

        # Early check: if no OID is available and this isn't a user-scoped
        # operation (oid_override="-"), provide a clear error message instead
        # of letting the JWT endpoint return a confusing "unknown api key".
        if effective_oid is None:
            raise AuthenticationError(
                "No organization ID (OID) configured.",
                suggestion=(
                    "Set a default org with 'limacharlie auth use-org <OID>',\n"
                    "pass '--oid <OID>' as a global flag (e.g. 'limacharlie --oid <OID> <command>'),\n"
                    "or set the LC_OID environment variable.\n"
                    "To find your OID, run 'limacharlie auth list-orgs'."
                ),
            )

        # Check if we're using OAuth
        if self._oauth_creds is not None:
            self._refresh_jwt_oauth(effective_oid, expiry, oid_override, timeout)
            return

        # Traditional API key flow
        if self._api_key is None:
            raise AuthenticationError("No API key or OAuth credentials set.")

        auth_data = {"secret": self._api_key}
        if self._uid is not None:
            auth_data["uid"] = self._uid
        if effective_oid is not None:
            auth_data["oid"] = effective_oid
        if expiry is not None:
            auth_data["expiry"] = int(expiry)

        self._debug(
            f"JWT request: oid={effective_oid}, uid={'set' if self._uid else 'not set'}, "
            f"key={self._api_key[:8]}..."
        )

        self._jwt = self._call_jwt_endpoint(auth_data, timeout)
        self._debug("JWT: fetched fresh token from jwt.limacharlie.io")

        if expiry is None and oid_override is None:
            from .jwt_cache import put_cached_jwt, _decode_jwt_exp

            exp = _decode_jwt_exp(self._jwt)
            remaining = int(exp - time.time()) if exp else 0
            self._debug(
                f"JWT cache: writing token to disk "
                f"(expires in {remaining}s, {remaining // 60}m)"
            )
            put_cached_jwt(
                self._jwt, effective_oid, self._api_key, self._oauth_creds, self._uid
            )
        else:
            self._debug(
                f"JWT cache: skipping cache write "
                f"(expiry={'set' if expiry else 'None'}, "
                f"oid_override={'set' if oid_override else 'None'})"
            )

        if self._on_refresh_auth is not None:
            self._on_refresh_auth(self)

    def _refresh_jwt_oauth(
        self, effective_oid: str | None, expiry: int | None, oid_override: str | None = None,
        timeout: float | None = None,
    ) -> None:
        """Refresh JWT using OAuth credentials."""
        started = time.monotonic()
        auth_data = {"fb_auth": self._refreshed_oauth_id_token(timeout)}
        if timeout is not None:
            timeout = max(0.001, timeout - (time.monotonic() - started))
        if effective_oid is not None:
            auth_data["oid"] = effective_oid
        if expiry is not None:
            auth_data["expiry"] = int(expiry)

        self._jwt = self._call_jwt_endpoint(auth_data, timeout)
        self._debug("JWT: fetched fresh OAuth token from jwt.limacharlie.io")

        if expiry is None and oid_override is None:
            from .jwt_cache import put_cached_jwt, _decode_jwt_exp

            exp = _decode_jwt_exp(self._jwt)
            remaining = int(exp - time.time()) if exp else 0
            self._debug(
                f"JWT cache: writing OAuth token to disk "
                f"(expires in {remaining}s, {remaining // 60}m)"
            )
            put_cached_jwt(
                self._jwt, effective_oid, None, self._oauth_creds, self._uid
            )
        else:
            self._debug(
                f"JWT cache: skipping cache write "
                f"(expiry={'set' if expiry else 'None'}, "
                f"oid_override={'set' if oid_override else 'None'})"
            )

        if self._on_refresh_auth is not None:
            self._on_refresh_auth(self)

    def _refreshed_oauth_id_token(self, timeout: float | None = None) -> str:
        """Return a valid OAuth id_token, refreshing (and persisting) the
        stored OAuth credentials when needed."""
        from .oauth_simple import SimpleOAuthManager

        # A login has one refresh token, and threads may work in many organizations at the same time.
        with _OAUTH_REFRESH:
            oauth_manager = SimpleOAuthManager()
            updated_creds = oauth_manager.ensure_valid_token(dict(self._oauth_creds), timeout=min(10, timeout or 10))
            if updated_creds is None:
                error = AuthenticationError("Failed to refresh OAuth token.")
                error.unanswered = oauth_manager.unanswered
                raise error

            if updated_creds != self._oauth_creds:
                self._oauth_creds = updated_creds
                # Persist updated OAuth tokens to config file.
                try:
                    from .config import write_credentials, is_ephemeral
                    if not is_ephemeral():
                        write_credentials(
                            self._environment or "default",
                            oid=None,
                            api_key=None,
                            oauth_creds=updated_creds,
                        )
                except Exception:
                    pass  # Best-effort persistence

            return self._oauth_creds["id_token"]

    def mint_jwt(self, *, oid: str | None = None, expiry: int | None = None, timeout: float | None = None,
                 oids: Sequence[str] | None = None, perms: str | None = None) -> str:
        """Mint and return a JWT without touching the client's own token.

        Unlike :meth:`refresh_jwt`, this is a pure mint: it does not set
        ``self._jwt``, does not fire the on-refresh callback, and does not
        write the JWT cache — for request-scoped tokens whose scope differs
        from the client's own (e.g. a multi-org token for a fleet call).

        Args:
            oid: The org to scope the JWT to; ``'-'`` for a minimal
                (UID-only) token; ``None`` to omit the field — with
                user-scoped credentials (uid API key / OAuth) that mints a
                multi-org JWT carrying the permissions of every org the
                user can access.
            expiry: Optional JWT lifetime in seconds from now (not an
                absolute timestamp). None uses the server default (1 hour).
            timeout: Seconds to wait for the token service. None waits up to
                a minute.
            oids: The orgs to scope the JWT to, instead of ``oid``: 1 to 16
                different ones, with user-scoped credentials. The JWT covers
                exactly these, or none is made.
            perms: Comma-separated permissions. The JWT has only those of them
                that the caller holds. None gives all that the caller holds.

        Returns:
            The signed JWT string.

        Raises:
            AuthenticationError: The credentials are refused, also for only
                one of ``oids``, or the token service did not answer.
            ValidationError: Both ``oid`` and ``oids`` are given.
        """
        if oid is not None and oids is not None:
            raise ValidationError("Pass oid or oids, not both.")
        started = time.monotonic()
        if self._oauth_creds is not None:
            auth_data: dict[str, Any] = {"fb_auth": self._refreshed_oauth_id_token(timeout)}
        elif self._api_key is not None:
            auth_data = {"secret": self._api_key}
            if self._uid is not None:
                auth_data["uid"] = self._uid
        else:
            raise AuthenticationError("No API key or OAuth credentials set.")
        if oid is not None:
            auth_data["oid"] = oid
        if oids is not None:
            auth_data["oids"] = json.dumps(list(oids))
        if perms is not None:
            auth_data["perms"] = perms
        if expiry is not None:
            auth_data["expiry"] = int(expiry)
        if timeout is not None:
            timeout = max(0.001, timeout - (time.monotonic() - started))
        return self._call_jwt_endpoint(auth_data, timeout)

    def _call_jwt_endpoint(self, auth_data: dict[str, Any], timeout: float | None = None) -> str:
        """Call the JWT endpoint and return the JWT string.

        Raises:
            AuthenticationError: ``unanswered`` is true when the endpoint gave
                no usable answer, and false when it refused the credentials.
        """
        if timeout is None:
            timeout = _JWT_TIMEOUT_SECONDS
        try:
            request = URLRequest(
                JWT_URL,
                urlencode(auth_data).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            request.get_method = lambda: "POST"
            self._add_accept_encoding(request)

            if self._ssl_context is not None:
                u = urlopen(request, timeout=timeout, context=self._ssl_context)
            else:
                u = urlopen(request, timeout=timeout)

            try:
                resp_headers = u.getheaders() if hasattr(u, "getheaders") else []
                data = json.loads(self._read_body(u, resp_headers).decode())
                return data["jwt"]
            finally:
                u.close()
        except HTTPError as e:
            code = e.code
            try:
                error_body = self._read_error_body(e).decode(errors="replace") if hasattr(e, "read") else str(e)
            except (OSError, HTTPException):
                # The body broke off. The status is the answer.
                error_body = str(e)
            error = AuthenticationError(
                f"Failed to get JWT: {error_body}",
                code=code,
            )
            error.unanswered = code in (408, 429) or code >= 500
            raise error
        except Exception as e:
            error = AuthenticationError(f"Failed to get JWT: {e}")
            error.unanswered = True
            raise error

    def _rest_call(self, url: str, verb: str, params: dict[str, Any] | None = None, alt_root: str | None = None, query_params: dict[str, Any] | list[tuple[str, str]] | None = None,
                   raw_body: bytes | None = None, content_type: str | None = None, is_no_auth: bool = False, timeout: int | None = None,
                   extra_headers: dict[str, str] | None = None, raw_response: bool = False,
                   response_headers: dict[str, str] | None = None, redact_body: bool = False) -> tuple[int, Any]:
        """Make a single HTTP request to the API.

        Args:
            raw_response: Return the response body as decoded text instead of
                parsed JSON (for non-JSON endpoints like CSV exports). Error
                (non-2xx) bodies are still parsed as JSON when possible.
            response_headers: When given, filled with the headers of an error
                (non-2xx) response, so the caller can read e.g. ``Retry-After``.
            redact_body: Keep the request body out of the debug output (a
                body that carries a one-time secret).

        Returns:
            tuple: (status_code, response_data)
        """
        params = params or {}
        headers = {}
        if extra_headers:
            headers.update(extra_headers)

        if not is_no_auth and self._jwt:
            headers["Authorization"] = f"Bearer {self._jwt}"

        # Build URL
        if alt_root is None:
            full_url = f"{ROOT_URL}/{API_VERSION}/{url}"
        else:
            full_url = f"{alt_root}/{url}" if url else alt_root

        if query_params:
            # doseq so sequence values expand to repeated keys
            # (?severity=HIGH&severity=LOW) instead of a Python list repr.
            full_url = f"{full_url}?{urlencode(query_params, doseq=True)}"

        # Build request body
        if raw_body is not None:
            body = raw_body
        else:
            body = urlencode(params, doseq=True).encode()

        request = URLRequest(full_url, body, headers=headers)
        request.get_method = lambda: verb
        request.add_header("User-Agent", self._user_agent)
        self._add_accept_encoding(request)
        if content_type is not None:
            request.add_header("Content-Type", content_type)

        effective_timeout = timeout or self._timeout

        # Log request details (headers include User-Agent added above).
        all_headers = dict(request.headers)
        all_headers.update(request.unredirected_hdrs)
        # Workflow responses (including Hive reads and simulations) can echo
        # sources, inputs and mocked data. Protect both sides even in full debug.
        # Infrastructure sync carries the whole config on push, even when
        # only some hives are selected, plus an impersonation token both ways.
        path = url.lstrip("/")
        sync = _is_sync(path, params)
        sensitive_payload = sync or path.startswith((
            "workflows/", "hive/workflow/", "hive/workflow_policy/", "hive/workflow_connection/",
            "hive/workflow_library/", "hive/workflow_table/"))
        redact_body = redact_body or sensitive_payload
        self._debug_request(verb, full_url, all_headers, body, redact_body)
        self._debug_curl_cmd(verb, full_url, all_headers, body, redact_body)

        try:
            if sync:
                # Never forward a configuration or its credentials to another URL.
                opener = build_opener(_NoSyncRedirect(), HTTPSHandler(context=self._ssl_context))
                u = opener.open(request, timeout=effective_timeout)
            elif self._ssl_context is not None and full_url.startswith("https"):
                u = urlopen(request, timeout=effective_timeout, context=self._ssl_context)
            else:
                u = urlopen(request, timeout=effective_timeout)

            data = None
            data_str = ""
            resp_headers = u.getheaders() if hasattr(u, "getheaders") else []
            try:
                data = self._read_body(u, resp_headers)
                data_str = data.decode() if data else ""
                if raw_response:
                    resp = data_str
                else:
                    resp = json.loads(data_str) if data_str else {}
            except ValueError:
                resp = {}
            finally:
                # Check rate limit headers
                quota_limit = None
                quota_period = None
                for h_name, h_val in resp_headers:
                    if h_name == "X-RateLimit-Quota":
                        quota_limit = int(h_val)
                    elif h_name == "X-RateLimit-Period":
                        quota_period = int(h_val)
                if quota_limit is not None or quota_period is not None:
                    self._debug(
                        f"Rate limit warning: quota={quota_limit}, period={quota_period}s"
                    )
                self._debug_response(HTTP_OK, resp_headers, "[redacted]" if sensitive_payload else data_str)
                u.close()

            return (HTTP_OK, resp)

        except HTTPError as e:
            resp_headers = list(e.headers.items()) if getattr(e, "headers", None) is not None else []
            error_body = self._read_error_body(e, resp_headers)
            error_str = error_body.decode() if error_body else ""
            try:
                resp = json.loads(error_str)
            except Exception:
                resp = error_str
            if response_headers is not None:
                for h_name, h_val in resp_headers:
                    response_headers[h_name.lower()] = h_val
            self._debug_response(e.code, resp_headers, "[redacted]" if sensitive_payload else error_str)
            return (e.code, resp)

        except ssl.SSLError as e:
            self._debug(f"SSL error: {e}")
            return (HTTP_GATEWAY_TIMEOUT, {"error": f"SSL error: {e}"})

    def request(self, verb: str, url: str, params: dict[str, Any] | None = None, alt_root: str | None = None, query_params: dict[str, Any] | list[tuple[str, str]] | None = None,
                raw_body: bytes | None = None, content_type: str | None = None, is_no_auth: bool = False,
                max_retries: int = 3, timeout: int | None = None, extra_headers: dict[str, str] | None = None,
                raw_response: bool = False, retry_quota_errors: bool | None = None,
                retry_service_unavailable: bool = False, retry_gateway_timeout: bool = True,
                redact_body: bool = False) -> Any:
        """Make an API request with retry logic and JWT management.

        Args:
            verb: HTTP method (GET, POST, DELETE, etc.).
            url: API endpoint path (relative to ROOT_URL/v1/).
            params: Form-encoded body parameters.
            alt_root: Override the base URL entirely.
            query_params: URL query parameters.
            raw_body: Raw body bytes (overrides params).
            content_type: Content-Type header override.
            is_no_auth: Skip authorization header.
            max_retries: Maximum total HTTP attempts, including the initial request.
            timeout: Request timeout in seconds.
            extra_headers: Additional HTTP headers to include.
            raw_response: Return the response body as decoded text instead
                of parsed JSON (for non-JSON endpoints like CSV exports).
            retry_quota_errors: Override the client's ``is_retry_quota_errors``
                for this call. ``False`` raises :class:`RateLimitError` on the
                first 429, for a caller that runs its own backoff.
            retry_service_unavailable: Retry one 503 after one second, within
                ``max_retries``. Only enable for replay-safe operations; the
                server may have applied a request before returning 503.
            retry_gateway_timeout: Retry a 504 with backoff, within
                ``max_retries``. Turn off for heavy requests that must not
                be replayed against the backend after it timed out.
            redact_body: Keep the request body out of the debug output
                (``--debug``, ``--debug-curl``): for a body that carries a
                one-time secret.

        Returns:
            dict: Parsed JSON response (or str when raw_response is set).

        Raises:
            AuthenticationError: on 401 after JWT refresh.
            RateLimitError: on 429 when retry is not enabled. Its
                ``retry_after`` carries the response's ``Retry-After`` in
                seconds, or ``None`` when the response had none.
            ApiError: on other non-200 responses after retries.
        """
        has_auth_refreshed = False
        has_unavailable_retried = False

        # Prime JWT if needed
        if not is_no_auth and self._jwt is None:
            if self._on_refresh_auth is not None:
                self._on_refresh_auth(self)
            else:
                self.refresh_jwt()

        if retry_quota_errors is None:
            retry_quota_errors = self._is_retry_quota_errors

        sync = _is_sync(url, params)
        if sync and params["action"] == "push":
            # A 503 or 504 configuration write may already have committed, so
            # it is not replayed. A 429 was refused before it ran: retry_quota_errors
            # still applies.
            retry_gateway_timeout = retry_service_unavailable = False
        retries = 0
        while retries < max_retries:
            retries += 1

            error_headers: dict[str, str] = {}
            code, data = self._rest_call(
                url, verb, params=params, alt_root=alt_root,
                query_params=query_params, raw_body=raw_body,
                content_type=content_type, is_no_auth=is_no_auth,
                timeout=timeout, extra_headers=extra_headers,
                raw_response=raw_response, response_headers=error_headers,
                redact_body=redact_body,
            )

            if code == HTTP_OK:
                return data

            if code == HTTP_UNAUTHORIZED:
                if has_auth_refreshed:
                    break
                if not is_no_auth:
                    has_auth_refreshed = True
                    refused = self._jwt
                    self._debug("JWT cache: 401 received, invalidating cached token")
                    from .jwt_cache import invalidate_cached_jwt

                    # Mirror auth path selection: OAuth takes priority
                    if self._oauth_creds is not None:
                        invalidate_cached_jwt(
                            self._oid, None, self._oauth_creds, self._uid
                        )
                    else:
                        invalidate_cached_jwt(
                            self._oid, self._api_key, None, self._uid
                        )
                    if self._on_refresh_auth is not None:
                        self._on_refresh_auth(self)
                    else:
                        if self._jwt is not None and self._api_key is None and self._oauth_creds is None:
                            raise AuthenticationError(
                                "Auth error and no API key available to refresh JWT.",
                                code=code,
                            )
                        self.refresh_jwt()
                    # A token for more organizations than the client's own one stays.
                    if sync and "impersonator_jwt" in params and params["impersonator_jwt"] == refused:
                        params = {**params, "impersonator_jwt": self._jwt}
                    continue
                break

            if code == HTTP_TOO_MANY_REQUESTS:
                if retry_quota_errors:
                    wait = min(10 * (2 ** (retries - 1)), 60)
                    self._debug(f"Rate limited, waiting {wait}s before retry...")
                    time.sleep(wait)
                    continue
                rate_err = RateLimitError(
                    f"Rate limit exceeded: {data}",
                    retry_after=parse_retry_after(error_headers.get("retry-after")),
                    code=code,
                )
                rate_err.response_body = data
                raise rate_err

            if code == HTTP_SERVICE_UNAVAILABLE:
                if retry_service_unavailable and not has_unavailable_retried and retries < max_retries:
                    has_unavailable_retried = True
                    self._debug("Service unavailable, retrying once in 1s...")
                    time.sleep(1)
                    continue
                break

            if code == HTTP_GATEWAY_TIMEOUT:
                if retry_gateway_timeout and retries < max_retries:
                    wait = 2 ** (retries - 1)
                    self._debug(f"Gateway timeout, retrying in {wait}s...")
                    time.sleep(wait)
                    continue
                break

            # Non-retriable error
            break

        # If we got here, we exhausted retries or hit a non-retriable error
        if code != HTTP_OK:
            raise error_from_status_code(code, data)

        return data

    def raw_request(self, verb: str, url: str, params: dict[str, Any] | None = None, alt_root: str | None = None,
                    query_params: dict[str, Any] | list[tuple[str, str]] | None = None, raw_body: bytes | None = None,
                    content_type: str | None = None, is_no_auth: bool = False,
                    extra_headers: dict[str, str] | None = None) -> tuple[int, Any]:
        """Make a raw API request, returning (status_code, response_data).

        Unlike ``request()``, this method does not raise on non-200 responses.
        It handles JWT priming and a single 401 retry, but otherwise returns
        whatever the server sent.

        Args:
            verb: HTTP method (GET, POST, DELETE, etc.).
            url: API endpoint path (relative to ROOT_URL/v1/).
            params: Form-encoded body parameters.
            alt_root: Override the base URL entirely.
            query_params: URL query parameters.
            raw_body: Raw body bytes (overrides params).
            content_type: Content-Type header override.
            is_no_auth: Skip authorization header.
            extra_headers: Additional HTTP headers to include.

        Returns:
            tuple: (status_code, response_data).
        """
        # Prime JWT if needed.
        if not is_no_auth and self._jwt is None:
            if self._on_refresh_auth is not None:
                self._on_refresh_auth(self)
            else:
                self.refresh_jwt()

        code, data = self._rest_call(
            url, verb, params=params, alt_root=alt_root,
            query_params=query_params, raw_body=raw_body,
            content_type=content_type, is_no_auth=is_no_auth,
            extra_headers=extra_headers,
        )

        # Single 401 retry with JWT refresh.
        if code == HTTP_UNAUTHORIZED and not is_no_auth:
            self._debug("JWT cache: 401 received (raw_request), invalidating cached token")
            from .jwt_cache import invalidate_cached_jwt

            # Mirror auth path selection: OAuth takes priority
            if self._oauth_creds is not None:
                invalidate_cached_jwt(
                    self._oid, None, self._oauth_creds, self._uid
                )
            else:
                invalidate_cached_jwt(
                    self._oid, self._api_key, None, self._uid
                )
            if self._on_refresh_auth is not None:
                self._on_refresh_auth(self)
            else:
                if self._api_key is not None or self._oauth_creds is not None:
                    self.refresh_jwt()
            code, data = self._rest_call(
                url, verb, params=params, alt_root=alt_root,
                query_params=query_params, raw_body=raw_body,
                content_type=content_type, is_no_auth=is_no_auth,
                extra_headers=extra_headers,
            )

        return (code, data)
