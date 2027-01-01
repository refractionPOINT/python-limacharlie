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
from ..errors import ApiError, AuthenticationError, is_refusal, one_sentence, past_expiry
from ..workflow.contract import DEFS, REASON, loads, project


_MISSING = re.compile(r"unauthorized: missing permission ([a-z][a-z0-9_.]{0,63})")
# A refused record: the record store's codes for "this record is not valid".
_INVALID = re.compile(r"lc_error_code:(?:INVALID|INVALID_RECORD)\b[ :-]*")
# An earlier record store named the kind of record twice, and showed values.
_OLD_VERDICT = re.compile(r": workflow(?:_[a-z]+)?: ")
_HINTS = {
    "outcome_unknown": "Check the current state and revision before resubmitting with the original key.",
    "invalid": "Correct the request or the record and try again.",
    "unprocessable": "Correct the request or the record and try again.",
    "conflict": "Read the current state and try again.",
    "incomplete": "Read the current state and try again.",
    "not_found": "Check the name or ID and the organization.",
    "denied": "Check the policy of the workflow and the permissions of the caller.",
    "forbidden": "Check the policy of the workflow and the permissions of the caller.",
    "selection_changed": "Organizations joined or left meanwhile. Start again without a cursor.",
    "budget_exceeded": "Wait, or raise the limit in the policy of the workflow.",
}


def _verdict(text):
    """The record store's sentence about a record, or None when it may hold a value

    People paste credentials into the wrong field, and an earlier record store
    showed what it refused. A refusal quotes only the characters of a name and the word
    "input", and refers to a secret only by the form of a reference.
    """
    rest = text.replace('"_" or "-"', "").replace('"input"', "").replace("hive://secret/<name>", "")
    if _OLD_VERDICT.search(text) or '"' in rest or "hive://" in rest:
        return None
    return one_sentence(text)


class WorkflowsError(ApiError):
    """Report a closed failure without leaking server text, inputs or signed URLs

    ``message`` is the one text of the service that is kept: a sentence that
    says why a request or a record was refused, which field or limit it is
    about and what is allowed. It never holds a value that was sent. It is
    ``None`` when the service gave none. Show it to people; use
    ``error_code``, ``reason_code`` and ``field`` in code, and expect reasons
    that this version does not list.
    """

    def __init__(
        self,
        code: str,
        status: int | None = None,
        *,
        reason: str | None = None,
        field: str | None = None,
        retryable: bool = False,
        retry_after_ms: int | None = None,
        message: str | None = None,
    ):
        self.reason_code = reason
        self.field = field
        self.message = message
        self.retryable = retryable
        self.retry_after_ms = retry_after_ms
        # The release a failed rollback had chosen.
        self.release_sha256: str | None = None
        # The build whose wait this refusal ended. It may still be running.
        self.build_id: str | None = None
        # Fields of the answer that only a later version knows: names, never values.
        self.unknown_fields: list[str] = []
        # The record that is missing, for who may know it: {"kind": ..., "name": ...}.
        self.record: dict[str, str] | None = None
        # Why the caller may not decide an approval, beside DECIDER_NOT_ALLOWED: not_listed, not_yet, already_voted or
        # unnamed. What a person has to do before a refused workflow starts again, such as restore_record. None is unknown.
        self.cannot_decide: str | None = None
        self.remedy: str | None = None
        # The record that the remedy is about, by its own kind and name: {"kind": ..., "name": ...}. field may have the name
        # that the package gives it. Of a connection whose Secret cannot be used it is the Secret.
        self.stale_reference: dict[str, str] | None = None
        self.version_because: str | None = None
        self.version_expired_at_ms: int | None = None
        # Which cause of the reason_code it is, where there are several, such as connection_not_granted.
        self.detail_code: str | None = None
        # What this package adds about the operation that failed, and the CLI shows.
        self.hint: str | None = None
        self.exit_code = {401: 2, 403: 2, 404: 3, 409: 4, 400: 4, 422: 4, 429: 5}.get(
            status or 0, 1
        )
        body = {"error_code": code}
        if reason is not None:
            body["reason_code"] = reason
        if field is not None:
            body["field"] = field
        super().__init__(
            # The gateway can end its sentence with the code.
            code if message is None else message if message.endswith(f"({code})") else f"{code}: {message}",
            status_code=status,
            response_body=body,
            suggestion="Try again later."
            if retryable and code in ("invalid", "unprocessable", "conflict")
            else _HINTS.get(code),
        )


def _contract_error(data):
    """Split the sentence, a reason and the names of the unknown fields from an Error

    Raises ValueError when the rest is not an Error of the contract.
    """
    data = dict(data)
    message = one_sentence(data.pop("message", None))
    reason = data.pop("reason_code", None)
    if reason is not None and not (isinstance(reason, str) and REASON.fullmatch(reason)):
        raise ValueError("invalid reason_code")
    data, unknown = project("Error", data)
    return data, reason, message, [path[1:] for path in unknown]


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
            if (expired := past_expiry(data)) is not None:
                # Never retryable: an expiry in the past stays in the past.
                return WorkflowsError("invalid", status, message=expired)
            invalid = _INVALID.match(error)
            if invalid is not None:
                return WorkflowsError(
                    "invalid",
                    status,
                    retryable=data.get("retry") is True,
                    message=_verdict(error[invalid.end() :]),
                )
            if mutation and "retry" in data and not code.startswith("lc_error_code:"):
                # A write without a version relays any failure as a 400, also
                # one that came after the record was stored.
                return WorkflowsError("outcome_unknown", status)
    if status == 403 and op == "inspect_run" and data.get("error") == "forbidden":
        reason = data.get("reason_code")
        if reason not in ("inspection_disabled", "inspection_no_time", "inspection_expired", "authorization_revoked"):
            reason = None
        return WorkflowsError("forbidden", status, reason=reason)
    message = None
    if op == "hive" and data.get("http_status") == status:
        # The gateway decided this before it wrote anything. Its Hive answers
        # add the status and a sentence to the contract's error. Without a
        # sentence they repeat a code.
        if data.get("error") not in (data.get("error_code"), data.get("reason_code")):
            message = one_sentence(data.get("error"))
        data = {k: v for k, v in data.items() if k not in ("http_status", "error")}
    elif status == 429:
        # The gateway counts requests before the service sees them, and adds its own text to the answer.
        data = {k: v for k, v in data.items() if k != "error"}
    later = {}
    try:
        data, reason, sentence, unknown = _contract_error(data)
        code = data["error_code"]
        # The fields of every request are checked against the contract of this version before it
        # is sent, so this one came after the service. A name inside a field can be a typo.
        field = data.get("field") or ""
        if (
            reason == "REQUEST_INVALID"
            and field.isidentifier()
            and (sentence or "").startswith(f"{field} is not a known field")
        ):
            sentence = f"this region does not support {field} yet"
        if is_refusal(code, status):
            failure = WorkflowsError(
                code,
                status,
                reason=reason,
                field=data.get("field"),
                retryable=data["retryable"],
                retry_after_ms=data.get("retry_after_ms"),
                message=message or sentence,
            )
            failure.unknown_fields = unknown
            failure.record = data.get("record")
            failure.cannot_decide, failure.remedy = data.get("cannot_decide"), data.get("remedy")
            failure.stale_reference = data.get("stale_reference")
            failure.detail_code = data.get("detail_code")
            failure.version_because, failure.version_expired_at_ms = data.get("version_because"), data.get("version_expired_at_ms")
            return failure
        if code not in DEFS["Error"]["properties"]["error_code"]["enum"]:
            # A code of a later service: the status says what it means here.
            later = {
                "reason": reason,
                "field": data.get("field"),
                "message": message or sentence,
                "retryable": data["retryable"],
                "retry_after_ms": data.get("retry_after_ms"),
            }
    except ValueError:
        pass
    if status in (408, 500, 502, 503, 504) and mutation:
        return WorkflowsError("outcome_unknown", status)
    if status == 401:
        missing = _MISSING.fullmatch(str(data.get("error")))
        return WorkflowsError(
            "unauthorized",
            status,
            message=f"the caller needs the permission {missing[1]}" if missing else None,
        )
    if status == 429 and op != "hive" and not later:
        # An earlier gateway has only its own text.
        later = {"message": "the limit for requests of this kind is reached. Try again later"}
    return WorkflowsError(
        {
            400: "invalid",
            403: "denied",
            404: "not_found",
            409: "conflict",
            422: "unprocessable",
            429: "budget_exceeded",
        }.get(status, "request_failed"),
        status,
        **later,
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


def _kept_jwt(client):
    """The JWT that the caller gave and only the caller can renew, or None

    Credentials from the environment or the config file can be those of somebody
    else. A call outside of this module may have replaced the JWT with one of theirs.
    """
    if client._given_credentials or client._on_refresh_auth is not None:
        return None
    return client._given_jwt


def _refresh(client, deadline):
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise WorkflowsError("unavailable")
    try:
        if client._on_refresh_auth is not None:
            # The caller's own renewal, which bounds itself.
            client._on_refresh_auth(client)
        elif _kept_jwt(client) is not None:
            raise AuthenticationError("The given JWT was refused.")
        else:
            client.refresh_jwt(timeout=timeout)
    except AuthenticationError as exc:
        if exc.unanswered:
            # No answer about the credentials, and the request was not sent.
            raise WorkflowsError("unavailable") from None
        raise WorkflowsError("unauthorized", 401) from None
    if not client._jwt:
        raise WorkflowsError("unauthorized", 401)


def _request(
    client, op, verb, path, body, *, mutation, expected=200, limit=2 << 20, headers=None, timeout=40
):
    if headers is None:
        headers = {"Content-Type": "application/json"}
    if client is not None:
        timeout = min(timeout, client._timeout or timeout)
    url = f"{api.ROOT_URL}/{api.API_VERSION}/{path}"
    deadline = time.monotonic() + timeout
    kept = None if client is None else _kept_jwt(client)
    if client is not None and client._jwt is None and kept is None:
        _refresh(client, deadline)
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise WorkflowsError("unavailable")
    for attempt in range(2):
        attempt_headers = headers.copy()
        payload = body
        if client is not None:
            jwt = kept or client._jwt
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
        _refresh(client, deadline)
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


# The service signs every upload for one new object at this host. The URL comes
# from the authenticated API, so its bucket needs no configuration.
_STORAGE = "https://storage.googleapis.com"
_BUCKET_PATH = re.compile(r"/([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])/.+")


def _object_path(url):
    """The path of a trusted upload URL, or ValueError

    Only the host is fixed. ``WORKFLOWS_UPLOAD_ORIGIN`` and
    ``WORKFLOWS_UPLOAD_BUCKET`` can only narrow what is accepted. A local stack
    names its own origin in ``WORKFLOWS_LOCAL_UPLOAD_ORIGIN``.
    """
    try:
        parsed = urlsplit(url)
        origin = parsed.scheme + "://" + parsed.netloc
        local = os.environ.get("WORKFLOWS_LOCAL_UPLOAD_ORIGIN")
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
        else:
            bucket = _BUCKET_PATH.fullmatch(parsed.path)
            if (
                not bucket
                or origin != _STORAGE
                or origin != (os.environ.get("WORKFLOWS_UPLOAD_ORIGIN") or origin)
                or bucket[1] != (os.environ.get("WORKFLOWS_UPLOAD_BUCKET") or bucket[1])
            ):
                raise ValueError
        return parsed.path
    except ValueError:
        raise ValueError("untrusted workflow upload destination") from None


def _upload_expired():
    # The service gives no links again for the key of an upload that has expired.
    return WorkflowsError(
        "upload_expired",
        message="an upload is good for 15 minutes, which were not enough. Publish again with a new idempotency key",
    )


def _put(url, data, expires):
    _object_path(url)
    # Allow a minute for setup plus transfer at 256 KiB/s, within the lease.
    timeout = min(60 + len(data) / (256 << 10), expires / 1000 - time.time())
    if timeout <= 0:
        raise _upload_expired()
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
