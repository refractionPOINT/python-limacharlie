"""One-shot authenticated gateway requests and isolated signed object PUTs."""

from __future__ import annotations

import http.client
import os
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from .. import client as api
from ..errors import ApiError, AuthenticationError
from ..workflow.contract import loads, validate


class WorkflowsError(ApiError):
    """Report a closed failure without leaking server text, inputs or signed URLs"""

    def __init__(
        self,
        code: str,
        status: int | None = None,
        *,
        reason: str | None = None,
        field: str | None = None,
        retryable: bool = False,
        retry_after_ms: int | None = None,
    ):
        self.reason_code = reason
        self.field = field
        self.retryable = retryable
        self.retry_after_ms = retry_after_ms
        # The release a failed rollback had chosen.
        self.release_sha256: str | None = None
        self.exit_code = {401: 2, 403: 2, 404: 3, 409: 4, 400: 4, 422: 4, 429: 5}.get(
            status or 0, 1
        )
        hint = (
            "Check the current state and revision before resubmitting with the original key."
            if code == "outcome_unknown"
            else None
        )
        body = {"error_code": code}
        if reason is not None:
            body["reason_code"] = reason
        if field is not None:
            body["field"] = field
        super().__init__(code, status_code=status, response_body=body, suggestion=hint)


def _error(op, status, data, mutation):
    if op == "hive":
        codes = {
            "WRITE_VERSION_MISMATCH": (409, "write_version_mismatch"),
            "WRITE_VERSION_UNSUPPORTED": (400, "write_version_unsupported"),
            "WRITE_OUTCOME_UNKNOWN": (502, "outcome_unknown"),
        }
        known = (
            codes.get(data.get("error_code")) if isinstance(data.get("error_code"), str) else None
        )
        if known is not None and status == known[0] and data.get("retryable") is False:
            return WorkflowsError(known[1], status)
    if op == "hive" and status == 400:
        error = data.get("error")
        if isinstance(error, str):
            code = error.partition(" ")[0]
            if code == "lc_error_code:ETAG_MISMATCH":
                return WorkflowsError("conflict", 409)
            if code == "lc_error_code:RECORD_NOT_FOUND":
                return WorkflowsError("not_found", 404)
            if code == "lc_error_code:UNAUTHORIZED":
                return WorkflowsError("denied", 403)
            if mutation and "retry" in data and not code.startswith("lc_error_code:"):
                # A write without a version relays any failure as a 400, also
                # one that came after the record was stored.
                return WorkflowsError("outcome_unknown", status)
    if status == 403 and op == "inspect_run" and data.get("error") == "forbidden":
        reason = data.get("reason_code")
        if reason not in ("inspection_disabled", "inspection_expired", "authorization_revoked"):
            reason = None
        return WorkflowsError("forbidden", status, reason=reason)
    if op == "hive" and data.get("http_status") == status:
        # The gateway decided this before it wrote anything. Its Hive answers
        # add the status and the text older callers read to the contract's error.
        data = {k: v for k, v in data.items() if k not in ("http_status", "error")}
    try:
        validate("Error", data)
        code = data["error_code"]
        expected = {
            "invalid": 400,
            "unprocessable": 422,
            "denied": 403,
            "not_found": 404,
            "conflict": 409,
            "incomplete": 409,
            "outcome_unknown": 409,
            "budget_exceeded": 429,
            "unavailable": 503,
        }
        if status == expected[code] or (
            status in (502, 504) and code in ("unavailable", "outcome_unknown")
        ):
            return WorkflowsError(
                code,
                status,
                reason=data.get("reason_code"),
                field=data.get("field"),
                retryable=data["retryable"],
                retry_after_ms=data.get("retry_after_ms"),
            )
    except ValueError:
        pass
    if status in (408, 500, 502, 503, 504) and mutation:
        return WorkflowsError("outcome_unknown", status)
    return WorkflowsError(
        {
            400: "invalid",
            401: "unauthorized",
            403: "denied",
            404: "not_found",
            409: "conflict",
            422: "unprocessable",
            429: "budget_exceeded",
        }.get(status, "request_failed"),
        status,
    )


def _http(url, verb, body, headers, limit, timeout, context=None):
    # http.client has no redirect, ambient proxy, netrc, cookie or retry
    # behavior. Keep even a slow trickle bounded after connect.
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username is not None or parsed.scheme not in ("http", "https"):
        raise ValueError("invalid origin")
    conn: http.client.HTTPConnection
    if parsed.scheme == "https":
        conn = http.client.HTTPSConnection(
            parsed.hostname, parsed.port, timeout=timeout, context=context
        )
    else:
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    conn.set_debuglevel(0)
    deadline = time.monotonic() + timeout
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            # The request has not reached the socket, even for a mutation.
            raise WorkflowsError("unavailable") from None
        sock = conn.sock

        def interrupt():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkflowsError("unavailable")
        timer = threading.Timer(remaining, interrupt)
        timer.daemon = True
        timer.start()
        try:
            target = parsed.path + ("?" + parsed.query if parsed.query else "")
            conn.request(verb, target, body=body, headers=headers)
            with conn.getresponse() as response:
                if response.getheader("Content-Encoding", "identity") != "identity":
                    raise ValueError("unexpected compressed response")
                length = response.length
                raw = response.read(limit + 1)
                if (
                    len(raw) > limit
                    or length is not None
                    and length != len(raw)
                    or time.monotonic() >= deadline
                ):
                    raise ValueError("oversized, late or incomplete response")
                return response.status, raw
        finally:
            timer.cancel()
    finally:
        conn.close()


def _refresh(client):
    try:
        if client._on_refresh_auth is not None:
            client._on_refresh_auth(client)
        else:
            client.refresh_jwt()
    except AuthenticationError:
        raise WorkflowsError("unauthorized", 401) from None
    if not client._jwt:
        raise WorkflowsError("unauthorized", 401)


def _request(
    client, op, verb, path, body, *, mutation, expected=200, limit=2 << 20, headers=None, timeout=40
):
    if headers is None:
        headers = {"Content-Type": "application/json"}
    if client is not None:
        if client._jwt is None:
            _refresh(client)
        timeout = min(timeout, client._timeout or timeout)
    url = f"{api.ROOT_URL}/{api.API_VERSION}/{path}"
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        attempt_headers = headers.copy()
        payload = body
        if client is not None:
            jwt = client._jwt
            if not jwt:
                raise WorkflowsError("unauthorized", 401)
            attempt_headers["Authorization"] = "Bearer " + jwt
            attempt_headers["User-Agent"] = client._user_agent
            # Impersonated extension calls must carry this same JWT in the form.
            if callable(body):
                payload = body(jwt)
        try:
            status, raw = _http(
                url,
                verb,
                payload,
                attempt_headers,
                limit,
                timeout,
                getattr(client, "_ssl_context", None),
            )
        except (OSError, ValueError, http.client.HTTPException):
            raise WorkflowsError("outcome_unknown" if mutation else "unavailable") from None
        # Only a proven authentication rejection permits another attempt.
        if status != 401 or client is None or attempt:
            break
        _refresh(client)
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise WorkflowsError("unavailable")
    try:
        data = loads(raw)
    except ValueError:
        data = None
    if status != expected:
        if 200 <= status < 300:
            raise WorkflowsError("outcome_unknown" if mutation else "invalid_response", status)
        raise _error(op, status, data if isinstance(data, dict) else {}, mutation)
    if not isinstance(data, dict):
        raise WorkflowsError("outcome_unknown" if mutation else "invalid_response", status)
    return data


def _object_path(url):
    try:
        parsed = urlsplit(url)
        origin = parsed.scheme + "://" + parsed.netloc
        local = os.environ.get("WORKFLOWS_LOCAL_UPLOAD_ORIGIN")
        bucket = os.environ.get("WORKFLOWS_UPLOAD_BUCKET", "")
        if (
            not parsed.hostname
            or parsed.username is not None
            or "#" in url
            or "\\" in url
            or "%" in parsed.path
            or not re.fullmatch(r"[!-~]+", url)
            or any(part in ("", ".", "..") for part in parsed.path.split("/")[1:])
        ):
            raise ValueError
        if local:
            if origin != local or parsed.scheme not in ("http", "https") or not parsed.port:
                raise ValueError
        elif (
            parsed.scheme != "https"
            or origin != os.environ.get("WORKFLOWS_UPLOAD_ORIGIN")
            or not re.fullmatch(r"[a-zA-Z0-9._-]+", bucket)
            or not parsed.path.startswith("/" + bucket + "/")
        ):
            raise ValueError
        return parsed.path
    except ValueError:
        raise ValueError("untrusted workflow upload destination") from None


def _put(url, data, expires):
    _object_path(url)
    # Allow a minute for setup plus transfer at 256 KiB/s, within the lease.
    timeout = min(60 + len(data) / (256 << 10), expires / 1000 - time.time())
    if timeout <= 0:
        raise WorkflowsError("upload_expired")
    try:
        status, _ = _http(
            url,
            "PUT",
            data,
            {"Content-Length": str(len(data)), "x-goog-if-generation-match": "0"},
            65536,
            timeout,
        )
    except (ValueError, OSError, http.client.HTTPException):
        raise WorkflowsError("upload_outcome_unknown") from None
    # Only validated, create-only upload slots reach this function. On resume
    # a 412 means the slot exists. The build service must still seal and verify it.
    if status not in (200, 201, 204, 412) or time.time() * 1000 >= expires:
        raise WorkflowsError("upload_refused", status)
