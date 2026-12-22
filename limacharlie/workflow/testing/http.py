"""What an ``http.get@1`` or ``http.send@1`` may ask. The rules are the platform's."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, unquote_to_bytes

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,63})\}")
_ESCAPED = re.compile(r"(?:[^%]|%[0-9A-Fa-f]{2})*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TARGET_BYTES = 32 << 10

# Set by the HTTP client, or they say how a request is routed, read or answered.
_CONTROL_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection", "keep-alive", "te", "trailer", "upgrade",
    "proxy-connection", "expect", "accept", "user-agent", "range", "date", "via", "forwarded", "origin", "referer",
    "cache-control", "pragma", "http2-settings", "alt-used", "x-http-method", "x-http-method-override",
    "x-method-override", "x-original-url", "x-rewrite-url", "x-real-ip", "idempotency-key",
}
_CONTROL_PREFIXES = ("proxy-", "content-", "accept-", "if-", "sec-", "x-forwarded-", "x-lc-")
_CREDENTIAL_PARTS = (
    "auth", "password", "passwd", "passphrase", "secret", "token", "api-key", "apikey", "cookie", "credential",
    "private-key", "privatekey", "signature", "session", "jwt",
)


def wrong_header(name: str) -> bool:
    """Whether the code of a workflow may not set this header"""
    lower = name.lower().replace("_", "-")
    if lower in _CONTROL_HEADERS or lower.startswith(_CONTROL_PREFIXES):
        return True
    return "idempoten" not in lower and any(part in lower for part in _CREDENTIAL_PARTS)


def _path_value(value: str) -> bool:
    if not value or _CONTROL.search(value) or len(value.encode()) > 1024:
        return False
    return not {".", ".."} & set(re.split(r"[/\\]", value))


def wrong_template(args: dict[str, Any]) -> str | None:
    """Say what is wrong with the fixed part of a request that fits its schema, or None"""
    path, params = args["path"], args.get("params", {})
    names = set(_PLACEHOLDER.findall(path))
    rest = _PLACEHOLDER.sub("", path)
    if path.startswith("//") or "{" in rest or "}" in rest or not _ESCAPED.fullmatch(rest):
        return f"{path!r} is not a path template"
    if names != params.keys():
        odd = ", ".join(sorted(names ^ params.keys()))
        return f"params has one value for each placeholder of the path: {odd}"
    lowered = [name.lower() for name in args.get("headers", {})]
    for name in args.get("headers", {}):
        if wrong_header(name) or lowered.count(name.lower()) > 1:
            return f"the code cannot set the header {name!r}"
    return None


def wrong_values(args: dict[str, Any]) -> str | None:
    """Say which value makes no request, or None. The platform sends nothing then: ``invalid_request``"""
    params = args.get("params", {})
    for name, value in params.items():
        if not _path_value(value):
            return f"params[{name!r}] cannot be a part of a path"
    path = _PLACEHOLDER.sub(lambda m: quote(params[m[1]], safe="$&+=:@"), args["path"])
    if any(unquote_to_bytes(part) in (b".", b"..") for part in path.split("/")):
        return "the path has a part that is . or .."
    query = args.get("query", {})
    for name, value in query.items():
        if _CONTROL.search(value) or len(value.encode()) > 1024:
            return f"query[{name!r}] has a control character or more than 1024 bytes"
    size = len(path.encode()) + sum(len(quote(k)) + len(quote(v)) + 2 for k, v in query.items())
    if size > _TARGET_BYTES:
        return f"the path and query are over the limit of {_TARGET_BYTES} bytes"
    return None
