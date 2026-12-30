"""What an ``http.get@1``, ``http.query@1`` or ``http.send@1`` may ask, and how its answer arrives. The rules are the platform's."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, unquote_to_bytes

from ..contract import MAX_SAFE

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,63})\}")
_ESCAPED = re.compile(r"(?:[^%]|%[0-9A-Fa-f]{2})*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TARGET_BYTES = 32 << 10

# Set by the HTTP client, or they say how a request is routed, read or answered, or who calls.
_CONTROL_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection", "keep-alive", "te", "trailer", "upgrade",
    "proxy-connection", "expect", "accept", "user-agent", "range", "date", "via", "forwarded", "origin", "referer",
    "cache-control", "pragma", "http2-settings", "alt-used", "x-http-method", "x-http-method-override",
    "x-method-override", "x-original-url", "x-rewrite-url", "x-real-ip", "idempotency-key",
    "proxy", "remote-user", "x-forwarded",
}
_CONTROL_PREFIXES = ("proxy-", "content-", "accept-", "if-", "sec-", "x-forwarded-", "x-lc-", "x-remote-", "impersonate-")
_CREDENTIAL_PARTS = (
    "auth", "password", "passwd", "passphrase", "secret", "token", "api-key", "apikey", "cookie", "credential",
    "private-key", "privatekey", "signature", "session", "jwt", "dpop", "d-pop",
)


def as_answered(response: Any) -> Any:
    """A service's response as a workflow gets it. A number in its ``json`` that a workflow cannot hold is text"""
    if type(response) is not dict or "json" not in response:
        return response
    return {**response, "json": _held(response["json"])}


def _held(value: Any) -> Any:
    kind = type(value)
    if kind is dict:
        return {_held(k) if type(k) is str else k: _held(v) for k, v in value.items()}
    if kind is list:
        return [_held(v) for v in value]
    if kind is str:
        # Half of a surrogate pair is no character.
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if kind is int and abs(value) > MAX_SAFE or kind is float and MAX_SAFE < abs(value) < float("inf"):
        return json.dumps(value)
    return value


def _same_name(name: str) -> str:
    """A header name as a service may read it, which can take ``_`` for ``-``"""
    return name.lower().replace("_", "-")


def wrong_header(name: str) -> bool:
    """Whether the code of a workflow may not set this header"""
    lower = _same_name(name)
    if lower in _CONTROL_HEADERS or lower.startswith(_CONTROL_PREFIXES):
        return True
    return "idempoten" not in lower and any(part in lower for part in _CREDENTIAL_PARTS)


def _walks(segment: str) -> bool:
    """Whether a server that decodes a segment first could take a part of it for a step in the path"""
    parts = re.split(rb"[/\\]", unquote_to_bytes(segment))
    # Some servers cut off what follows a semicolon: "..;x".
    return any(part.partition(b";")[0] in (b".", b"..") for part in parts)


def wrong_template(args: dict[str, Any]) -> str | None:
    """Say what is wrong with the fixed part of a request that fits its schema, or None"""
    if "entry" in args:
        # http.query@1: the path is in the connection's record, which a test doesn't know.
        if "json" in args and "form" in args:
            return "the body is json or form, not both"
        return _wrong_headers(args)
    path, params = args["path"], args.get("params", {})
    names = set(_PLACEHOLDER.findall(path))
    rest = _PLACEHOLDER.sub("", path)
    if path.startswith("//") or "{" in rest or "}" in rest or not _ESCAPED.fullmatch(rest):
        return f"{path!r} is not a path template"
    if names != params.keys():
        odd = ", ".join(sorted(names ^ params.keys()))
        return f"params has one value for each placeholder of the path: {odd}"
    return _wrong_headers(args)


def _wrong_headers(args: dict[str, Any]) -> str | None:
    same = [_same_name(name) for name in args.get("headers", {})]
    for name in args.get("headers", {}):
        if wrong_header(name) or same.count(_same_name(name)) > 1:
            return f"the code cannot set the header {name!r}"
    return None


def wrong_values(args: dict[str, Any]) -> str | None:
    """Say which value makes no request, or None. The platform sends nothing then: ``invalid_request``"""
    params = args.get("params", {})
    for name, value in params.items():
        if not value or _CONTROL.search(value) or len(value.encode()) > 1024:
            return f"params[{name!r}] cannot be a part of a path"
        # Many servers read %2F as a slash, so the value could name another path.
        if "/" in value or "\\" in value:
            return f"params[{name!r}] has a slash: write a fixed one as %2F in the path"
    path = _PLACEHOLDER.sub(lambda m: quote(params[m[1]], safe="$&+=:@"), args.get("path") or "/".join(f"{{{k}}}" for k in params))
    if any(map(_walks, path.split("/"))):
        return "the path has a part that is . or .."
    query = args.get("query", {})
    for name, value in query.items():
        if _CONTROL.search(value) or len(value.encode()) > 1024:
            return f"query[{name!r}] has a control character or more than 1024 bytes"
    size = len(path.encode()) + sum(len(quote(k)) + len(quote(v)) + 2 for k, v in query.items())
    if size > _TARGET_BYTES:
        return f"the path and query are over the limit of {_TARGET_BYTES} bytes"
    return None
