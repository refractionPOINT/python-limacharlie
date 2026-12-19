"""Spout (streaming pull) SDK for LimaCharlie v2."""

from __future__ import annotations

import email.utils
from datetime import timezone
import json
import random
import threading
import time
from queue import Queue, Empty
from typing import Any, TYPE_CHECKING

import requests

from ..errors import ValidationError, ApiError, SpoutLimitError

if TYPE_CHECKING:
    from .organization import Organization

_CLOUD_KEEP_ALIVES = 60
_TIMEOUT_SEC = (_CLOUD_KEEP_ALIVES * 2) + 1
_STREAM_URL = "https://stream-tmp.limacharlie.io"
_VALID_DATA_TYPES = ("event", "detect", "audit", "deployment", "billing")

# Reconnect pacing. A session that ends before it was healthy, or a
# reconnect that fails, waits before the next attempt: the wait doubles from
# the initial value up to the maximum, with jitter. A session is healthy once
# the server confirmed the subscription ("connected") and the stream then
# stayed up for _HEALTHY_SESSION_SEC. When a healthy session ends (the server
# closes long-lived streams) the backoff resets and the Spout reconnects right
# away. A server that confirms and then drops the stream at once is paced
# like any other failure, so it cannot cause a tight reconnect loop.
_RECONNECT_BACKOFF_INITIAL_SEC = 1.0
_RECONNECT_BACKOFF_MAX_SEC = 60.0
_HEALTHY_SESSION_SEC = 30.0
# Upper bound on how long a Retry-After header can make the Spout wait.
_RETRY_AFTER_MAX_SEC = 300.0
# A reconnect gets a new JWT when the one it holds expires within this window.
_JWT_MIN_REMAINING_SEC = 300.0
# Most bytes read from the body of a refused stream request.
_ERROR_BODY_MAX_BYTES = 4096
# Error text the stream service uses when an organization is at a limit.
_LIMIT_ERROR_MARKERS = ("too many outputs", "too many live streams")


def _is_limit_error(text: str | None) -> bool:
    """Return True if an error message from the stream service names a limit."""
    if not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _LIMIT_ERROR_MARKERS)


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            # RFC 7231 dates are always GMT.
            when = when.replace(tzinfo=timezone.utc)
        seconds = when.timestamp() - time.time()
    if seconds != seconds:  # NaN
        return None
    return max(0.0, min(seconds, _RETRY_AFTER_MAX_SEC))


class Spout:
    """Pull-mode streaming listener for events, detections, or audit logs.

    Connects to stream.limacharlie.io via HTTP POST and receives a
    continuous stream of newline-delimited JSON records.

    Each Spout holds a temporary output in the organization for as long as
    it runs, and organizations have a limit on outputs and live streams.
    Reuse one long-lived Spout per process (for example, one Spout with a
    fixed ``inv_id`` that receives the responses to every task you send)
    rather than opening a new Spout per command, and call ``shutdown()``
    when you are done with it.

    If the stream ends, the Spout reconnects on its own. A stream that was
    up for at least 30 seconds reconnects right away; a failed, empty or
    short-lived one waits first, doubling the wait from 1 s up to 60 s, and
    waits at least as long as the server's ``Retry-After`` asks.

    Usage:
        spout = Spout(org, "event", tag="my-tag")
        try:
            while True:
                data = spout.get(timeout=5)
                if data is not None:
                    process(data)
        finally:
            spout.shutdown()
    """

    def __init__(self, org: Organization, data_type: str, is_parse: bool = True,
                 max_buffer: int = 1024, inv_id: str | None = None, tag: str | None = None,
                 cat: str | None = None, sid: str | None = None,
                 extra_params: dict[str, str] | None = None) -> None:
        """Connect to limacharlie.io to start receiving streaming data.

        Args:
            org: Organization SDK object (has oid, client with api_key/jwt).
            data_type: Type of data to stream: event, detect, audit, deployment, billing.
            is_parse: If True (default), parse each line as JSON.
            max_buffer: Maximum number of messages to buffer in queue.
            inv_id: Only receive events with this investigation ID.
            tag: Only receive events from sensors with this tag.
            cat: Only receive detections of this category.
            sid: Only receive events/detections from this sensor.
            extra_params: Additional parameters for the spout request.

        Raises:
            ValidationError: If ``data_type`` is not a valid stream type.
            SpoutLimitError: If the stream service refused the stream because
                a limit was hit (HTTP 429, too many outputs or live streams).
            ApiError: If the stream service refused the stream for another reason.
        """
        if data_type not in _VALID_DATA_TYPES:
            raise ValidationError(f"Invalid data type: {data_type}. Must be one of {_VALID_DATA_TYPES}")

        self._org = org
        self._oid = org.oid
        self._data_type = data_type
        self._is_parse = is_parse
        self._max_buffer = max_buffer
        self._dropped = 0
        self._is_stop = False
        self._stop_evt = threading.Event()
        self._connected = threading.Event()
        self._error: str | None = None
        self._backoff = _RECONNECT_BACKOFF_INITIAL_SEC
        # monotonic time the server confirmed the current session, or None.
        self._session_connected_at: float | None = None
        # Guards _is_stop and _conn between shutdown() and the reader thread.
        self._lock = threading.Lock()

        # Build spout parameters.
        # Prefer JWT over raw API key: when OAuth is active the Client
        # generates JWTs from the OAuth token, while a stale api_key may
        # still be present in the config.  Using the JWT keeps auth
        # consistent with what Client.request() does.
        self._spout_params: dict[str, str] = {"type": self._data_type}
        if hasattr(org, 'client') and org.client._jwt:
            self._spout_params["jwt"] = org.client._jwt
        elif hasattr(org, 'client') and org.client._api_key:
            self._spout_params["api_key"] = org.client._api_key
        if inv_id is not None:
            self._spout_params["inv_id"] = inv_id
        if tag is not None:
            self._spout_params["tag"] = tag
        if cat is not None:
            self._spout_params["cat"] = cat
        if sid is not None:
            self._spout_params["sid"] = sid
        if hasattr(org, 'client') and org.client._uid:
            self._spout_params["uid"] = org.client._uid
        if extra_params:
            self._spout_params.update(extra_params)

        self.queue: Queue[Any] = Queue(maxsize=self._max_buffer)
        self._threads: list[threading.Thread] = []

        # Connect to stream.
        self._conn = self._get_stream()
        if self._conn.status_code != 200:
            conn = self._conn
            self._conn = None
            body = self._response_text(conn)
            self._close_response(conn)
            if conn.status_code == 429 or _is_limit_error(body):
                raise SpoutLimitError(
                    f"Failed to open spout ({conn.status_code}): {body}",
                    retry_after=_parse_retry_after(conn.headers.get("Retry-After")),
                    status_code=conn.status_code,
                    response_body=body,
                )
            raise ApiError(f"Failed to open spout ({conn.status_code}): {body}")

        t = threading.Thread(target=self._handle_connection, daemon=True)
        self._threads.append(t)
        t.start()

    def _get_stream(self) -> requests.Response:
        return requests.post(
            f"{_STREAM_URL}/{self._oid}",
            data=self._spout_params,
            stream=True,
            allow_redirects=False,
            timeout=_TIMEOUT_SEC,
        )

    @staticmethod
    def _response_text(conn: requests.Response) -> str:
        """Return the start of a refused request's body, for the error message.

        Reads at most ``_ERROR_BODY_MAX_BYTES`` so a large or slow error body
        cannot hold the reconnect thread.
        """
        try:
            chunk = next(conn.iter_content(chunk_size=_ERROR_BODY_MAX_BYTES), b"")
        except StopIteration:
            return ""
        except Exception:
            return ""
        if isinstance(chunk, bytes):
            return chunk.decode("utf-8", errors="replace").strip()
        return chunk.strip() if isinstance(chunk, str) else ""

    def _refresh_jwt(self) -> None:
        """Give the next reconnect a JWT that is not about to expire.

        A long-lived Spout outlives the JWT it was opened with, and the
        stream service refuses an expired one. Spouts opened with an API key
        need nothing: the service exchanges the key on every connection.
        """
        if "jwt" not in self._spout_params:
            return
        client = getattr(self._org, "client", None)
        if client is None:
            return
        from ..jwt_cache import _decode_jwt_exp

        def fresh(token: str | None) -> bool:
            if not token:
                return False
            exp = _decode_jwt_exp(token)
            # A token we cannot read is used as it is.
            return exp is None or exp - time.time() > _JWT_MIN_REMAINING_SEC

        if fresh(self._spout_params["jwt"]):
            return
        try:
            if not fresh(client._jwt):
                client.refresh_jwt()
        except Exception:
            # Try with the token we have; the server's answer says what failed.
            return
        if client._jwt:
            self._spout_params["jwt"] = client._jwt

    @staticmethod
    def _close_response(conn: requests.Response | None) -> None:
        """Close a response without draining it (see shutdown())."""
        if conn is None:
            return
        try:
            conn.raw._fp.fp.raw.close()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    def shutdown(self) -> None:
        """Stop receiving data and clean up."""
        with self._lock:
            if self._is_stop:
                return
            self._is_stop = True
            conn = self._conn
            self._conn = None
        self._stop_evt.set()
        if conn is not None:
            # We must force-close the underlying socket.  The normal
            # Response.close() path drains remaining body data for
            # connection reuse, which blocks indefinitely on a streaming
            # connection that keeps sending keepalives.  Closing the fd
            # directly is the only reliable way to unblock iter_lines().
            try:
                conn.raw._fp.fp.raw.close()
            except Exception:
                pass
            # Close the Response object itself so the iter_lines/iter_content
            # generator is torn down cleanly.  Without this, GC finalization
            # of the generator triggers urllib3's _error_catcher which tries
            # to flush an already-closed socket, causing a ValueError warning
            # on Python 3.14+.
            try:
                conn.close()
            except Exception:
                pass
        for t in self._threads:
            t.join(timeout=2)

    def wait_connected(self, timeout: float = 10) -> bool:
        """Block until the server confirms the subscription is active.

        The stream-tmp endpoint sends a ``{"__trace":"connected"}`` message
        once the output subscription has been created and propagated.
        Callers should wait for this before sending tasks to avoid a race
        where the task response arrives before the subscription is ready.

        Args:
            timeout: Seconds to wait for the connected signal.

        Returns:
            True if connected, False if timeout expired.

        Raises:
            SpoutLimitError: If the server refused the stream because a limit
                was hit (too many outputs or live streams).
            ApiError: If the server sent another error (auth failure, etc.).
        """
        self._connected.wait(timeout=timeout)
        if self._error is not None:
            if _is_limit_error(self._error):
                raise SpoutLimitError(
                    f"Spout connection failed: {self._error}",
                    response_body=self._error,
                )
            raise ApiError(f"Spout connection failed: {self._error}")
        return self._connected.is_set()

    def get(self, timeout: int = 1) -> Any | None:
        """Get next message from the queue.

        Args:
            timeout: Seconds to wait for a message.

        Returns:
            The next message, or None if timeout expired.
        """
        try:
            return self.queue.get(timeout=timeout)
        except Empty:
            return None

    @property
    def dropped(self) -> int:
        """Number of messages dropped because the queue was full."""
        return self._dropped

    def reset_dropped(self) -> None:
        """Reset the dropped message counter."""
        self._dropped = 0

    @property
    def is_running(self) -> bool:
        """Whether the spout is still running.

        False after ``shutdown()``, and also once the stream stopped on an
        error (see ``error``): the Spout does not reconnect after that.
        """
        return not self._is_stop and self._error is None

    @property
    def error(self) -> str | None:
        """The error that stopped the stream, as sent by the server, or None."""
        return self._error

    def _wait(self, seconds: float) -> None:
        """Wait before reconnecting; return early if the spout is shut down."""
        if seconds > 0:
            self._stop_evt.wait(seconds)

    def _next_backoff(self) -> float:
        """Return the jittered wait for this failure and double the next one."""
        current = self._backoff
        self._backoff = min(current * 2, _RECONNECT_BACKOFF_MAX_SEC)
        return current / 2 + random.uniform(0, current / 2)

    def _read_session(self, conn: requests.Response) -> bool:
        """Read one streaming session until it ends.

        Sets ``self._session_connected_at`` once the server confirms the
        subscription during this session.

        Returns:
            bool: True if the server sent an error and the spout must stop.
        """
        for line in conn.iter_lines(chunk_size=1024 * 1024 * 10):
            if self._is_stop:
                break
            try:
                if self._is_parse:
                    parsed = json.loads(line.decode())
                    if "__trace" in parsed:
                        if parsed["__trace"] == "connected":
                            self._mark_connected()
                        elif parsed["__trace"] == "dropped":
                            self._dropped += int(parsed.get("n", 0))
                        continue
                    self.queue.put_nowait(parsed)
                else:
                    # Raw mode hands every line to the caller unchanged, but
                    # still notes the server's "connected" confirmation so
                    # reconnect pacing works the same way.
                    if isinstance(line, bytes) and line.startswith(b'{"__trace"'):
                        try:
                            trace = json.loads(line.decode()).get("__trace")
                        except (ValueError, UnicodeDecodeError, AttributeError):
                            trace = None
                        if trace == "connected":
                            self._mark_connected()
                    self.queue.put_nowait(line)
            except (ValueError, UnicodeDecodeError):
                # The stream-tmp server writes plain-text error
                # messages (e.g. "error: unauthorized") when auth
                # or output creation fails.  Surface these instead
                # of silently dropping them.
                text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
                if text.startswith("error:"):
                    self._fail(text)
                    return True
                self._dropped += 1
            except Exception:
                self._dropped += 1
        return False

    def _mark_connected(self) -> None:
        """Note the server's confirmation that this session is subscribed."""
        if self._session_connected_at is None:
            self._session_connected_at = time.monotonic()
        self._connected.set()

    def _session_was_healthy(self) -> bool:
        """Whether the session that just ended was confirmed and stayed up."""
        started = self._session_connected_at
        return started is not None and time.monotonic() - started >= _HEALTHY_SESSION_SEC

    def _fail(self, text: str) -> None:
        """Record the error that stops the spout and unblock wait_connected()."""
        self._error = text
        self._connected.set()

    def _reconnect(self) -> tuple[requests.Response | None, bool]:
        """Try once to open a new streaming session.

        Waits before returning when the attempt failed: the backoff, or the
        server's ``Retry-After`` when that is longer.

        Returns:
            tuple: ``(conn, fatal)``. ``conn`` is the new session, or None if
            this attempt failed. ``fatal`` is True if the server refused the
            stream for good (an HTTP 4xx other than 408 or 429 that does not
            name a limit) and the spout must stop.
        """
        self._refresh_jwt()
        try:
            conn = self._get_stream()
        except Exception:
            self._wait(self._next_backoff())
            return None, False
        if conn.status_code == 200:
            return conn, False
        status = conn.status_code
        body = self._response_text(conn)
        retry_after = _parse_retry_after(conn.headers.get("Retry-After"))
        self._close_response(conn)
        if status != 429 and not _is_limit_error(body) and 400 <= status < 500 and status != 408:
            if not body.startswith("error:"):
                body = f"error: HTTP {status}" + (f": {body}" if body else "")
            self._fail(body)
            return None, True
        # A limit (429), a timeout or a server error (5xx, for example 503
        # while the stream service restarts): wait as long as the server
        # asked, and never less than the backoff.
        delay = self._next_backoff()
        if retry_after is not None:
            delay = max(delay, retry_after)
        self._wait(delay)
        return None, False

    def _handle_connection(self) -> None:
        conn = self._conn
        while not self._is_stop:
            if conn is not None:
                self._session_connected_at = None
                try:
                    fatal = self._read_session(conn)
                except Exception:
                    fatal = False
                self._close_response(conn)
                if fatal or self._is_stop:
                    return
                if self._session_was_healthy():
                    self._backoff = _RECONNECT_BACKOFF_INITIAL_SEC
                else:
                    # The session ended before the server confirmed it, or
                    # soon after: wait before trying again.
                    self._wait(self._next_backoff())

            # Reconnect if not stopped.
            conn = None
            while conn is None and not self._is_stop:
                conn, fatal = self._reconnect()
                if fatal:
                    return
            with self._lock:
                if not self._is_stop:
                    self._conn = conn
                    continue
            # shutdown() ran while this connection was being opened.
            self._close_response(conn)
            return
