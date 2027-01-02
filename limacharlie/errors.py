from __future__ import annotations

"""Custom exception hierarchy for LimaCharlie SDK & CLI v2.

Every exception includes a suggestion message to guide users toward resolution.
Exit codes:
    0 = success
    1 = general error
    2 = auth error
    3 = not found
    4 = validation error
    5 = rate limit error
"""

import re
from typing import Any


class LimaCharlieError(Exception):
    """Base exception for all LimaCharlie SDK errors."""

    exit_code = 1

    def __init__(self, message: str, suggestion: str | None = None, code: int | None = None) -> None:
        self.suggestion = suggestion
        self.status_code = code
        if suggestion:
            full = f"{message}\nSuggestion: {suggestion}"
        else:
            full = message
        super().__init__(full)

    @property
    def raw_message(self) -> str:
        msg = str(self)
        if self.suggestion and msg.endswith(f"\nSuggestion: {self.suggestion}"):
            return msg[: -len(f"\nSuggestion: {self.suggestion}")]
        return msg


class AuthenticationError(LimaCharlieError):
    """Raised when authentication fails (invalid key, expired JWT, missing creds)."""

    exit_code = 2
    # True when the token service gave no usable answer: nothing is known about the credentials.
    unanswered = False

    def __init__(self, message: str, suggestion: str | None = None, code: int | None = None) -> None:
        if suggestion is None:
            suggestion = (
                "Run 'limacharlie auth login' to configure credentials, "
                "or set LC_OID and LC_API_KEY environment variables."
            )
        super().__init__(message, suggestion=suggestion, code=code)


class NotFoundError(LimaCharlieError):
    """Raised when a requested resource is not found (404)."""

    exit_code = 3

    def __init__(self, message: str, suggestion: str | None = None, code: int | None = None) -> None:
        if suggestion is None:
            suggestion = "Verify the resource name/ID is correct. Use the 'list' command to see available resources."
        super().__init__(message, suggestion=suggestion, code=code or 404)


class ValidationError(LimaCharlieError):
    """Raised when input validation fails."""

    exit_code = 4

    def __init__(self, message: str, suggestion: str | None = None, code: int | None = None) -> None:
        if suggestion is None:
            suggestion = "Check the command help with --help or --explain for parameter requirements."
        super().__init__(message, suggestion=suggestion, code=code)


class RateLimitError(LimaCharlieError):
    """Raised when the API rate limit is hit (429)."""

    exit_code = 5

    def __init__(self, message: str | None = None, retry_after: int | None = None, suggestion: str | None = None, code: int | None = None) -> None:
        self.retry_after = retry_after
        if message is None:
            message = "API rate limit exceeded."
        if suggestion is None:
            if retry_after:
                suggestion = f"Wait {retry_after} seconds and retry, or use --retry for automatic backoff."
            else:
                suggestion = "Wait a moment and retry, or use --retry for automatic backoff."
        super().__init__(message, suggestion=suggestion, code=code or 429)


class PermissionDeniedError(LimaCharlieError):
    """Raised when the user lacks required permissions."""

    exit_code = 2

    def __init__(self, message: str, missing_permissions: list[str] | None = None, suggestion: str | None = None, code: int | None = None) -> None:
        self.missing_permissions = missing_permissions or []
        if suggestion is None:
            if missing_permissions:
                perms = ", ".join(missing_permissions)
                suggestion = (
                    f"Ask your org admin to grant '{perms}' permission, "
                    "or create a new API key with 'limacharlie api-key create'."
                )
            else:
                suggestion = "Ensure your API key has the required permissions."
        super().__init__(message, suggestion=suggestion, code=code or 403)


class ApiError(LimaCharlieError):
    """Raised for general API errors not covered by more specific exceptions."""

    def __init__(self, message: str, status_code: int | None = None, response_body: Any = None, suggestion: str | None = None, code: int | None = None) -> None:
        self.response_body = response_body
        effective_code = code or status_code
        if suggestion is None:
            suggestion = "If this persists, check https://status.limacharlie.io or contact support."
        super().__init__(message, suggestion=suggestion, code=effective_code)

    @property
    def error_code(self) -> str | None:
        """The API's error code (e.g. ``HIVE_LISTING_TOO_LARGE``), if the answer carried one."""
        return api_error_code(self.response_body)

    @property
    def skipped_hives(self) -> dict[str, str]:
        """Hives left out of an ``INCOMPLETE_RESULT`` answer, as hive name -> reason code."""
        if isinstance(self.response_body, dict) and isinstance(self.response_body.get("skipped_hives"), dict):
            return {str(k): str(v) for k, v in self.response_body["skipped_hives"].items()}
        return {}


class ResponseDecodeError(ApiError):
    """Raised when a compressed response body cannot be decoded.

    The response named a content coding the client cannot decode, or its
    compressed stream was truncated or corrupt. ``encoding`` is the
    ``Content-Encoding`` value involved. A partially decoded body is never
    returned in place of this error.
    """

    def __init__(self, message: str, encoding: str = "", suggestion: str | None = None) -> None:
        self.encoding = encoding
        if suggestion is None:
            suggestion = (
                "Retry the request. If it keeps failing, request uncompressed "
                "responses with LC_NO_RESPONSE_COMPRESSION=1 (or "
                "Client(compressed_responses=False)) and report the problem."
            )
        super().__init__(message, suggestion=suggestion)


class SpoutLimitError(ApiError):
    """Raised when the stream service refuses a Spout because a limit was hit.

    The stream service answered HTTP 429, or reported that the organization
    has too many outputs or live streams. Opening more streams right away
    fails the same way, so stop or wait instead of retrying in a loop.
    ``retry_after`` is the number of seconds the service asked the client to
    wait, or ``None`` when it did not say.
    """

    exit_code = 5

    def __init__(self, message: str, status_code: int | None = None, response_body: Any = None,
                 suggestion: str | None = None, code: int | None = None, *,
                 retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        if suggestion is None:
            wait = f"Wait {retry_after:g} seconds, then" if retry_after else "Wait, then"
            suggestion = (
                f"{wait} retry with fewer concurrent streams. Reuse one Spout per "
                "process (filter by investigation ID) instead of opening one per "
                "command, and shut down Spouts you no longer need."
            )
        super().__init__(message, status_code=status_code, response_body=response_body,
                         suggestion=suggestion, code=code)


class SearchError(LimaCharlieError):
    """Raised when a search query fails.

    Includes query_id, region, and oid for troubleshooting. These fields
    are essential when filing support tickets - they allow backend engineers
    to locate the exact query in orchestrator and worker logs.
    """

    exit_code = 1

    def __init__(
        self,
        message: str,
        query_id: str | None = None,
        region: str | None = None,
        oid: str | None = None,
        query: str | None = None,
        suggestion: str | None = None,
        code: int | None = None,
    ) -> None:
        self.query_id = query_id
        self.region = region
        self.oid = oid
        self.query = query

        # Build context suffix for the error message so query_id, region,
        # and oid are always visible in logs and CLI output.
        context_parts: list[str] = []
        if query_id:
            context_parts.append(f"query_id={query_id}")
        if region:
            context_parts.append(f"region={region}")
        if oid:
            context_parts.append(f"oid={oid}")
        if query:
            # Truncate long queries to keep error messages readable.
            display_query = query if len(query) <= 120 else query[:117] + "..."
            context_parts.append(f"query={display_query}")
        context = f" [{', '.join(context_parts)}]" if context_parts else ""

        if suggestion is None:
            suggestion = _search_suggestion(message)
        super().__init__(f"{message}{context}", suggestion=suggestion, code=code)


# Keywords that indicate the search failed due to an expired auth token.
_TOKEN_EXPIRY_KEYWORDS = ("401", "unauthorized", "token expired", "authentication failed", "jwt expired")

_TOKEN_EXPIRY_SUGGESTION = (
    "Your authentication token likely expired during this long-running query.\n"
    "To avoid this, use --token-expiry to set a longer token validity "
    "(e.g. --token-expiry 8 for 8 hours),\n"
    "or set 'search_token_expiry_hours' in ~/.limacharlie."
)

# Keywords that indicate a self-explanatory error where adding a generic
# "if this persists, contact support" suggestion would just be noise.
_SELF_EXPLANATORY_KEYWORDS = (
    "transcode", "syntax", "parse", "no match found", "expected",
    "invalid query", "validation", "quota exceeded", "permission",
)

_SUPPORT_SUGGESTION = (
    "Contact support and include the query_id shown above for faster troubleshooting."
)


def _search_suggestion(message: str) -> str:
    """Pick the most helpful suggestion based on the error message.

    Returns None for self-explanatory errors (syntax, validation) to avoid
    adding noise. Returns a specific suggestion for token expiry errors.
    Returns a generic support suggestion for unexpected server-side failures.
    """
    lower = message.lower()
    if any(kw in lower for kw in _TOKEN_EXPIRY_KEYWORDS):
        return _TOKEN_EXPIRY_SUGGESTION
    if any(kw in lower for kw in _SELF_EXPLANATORY_KEYWORDS):
        return None
    return _SUPPORT_SUGGESTION


class ConfigError(LimaCharlieError):
    """Raised for configuration file errors."""

    def __init__(self, message: str, suggestion: str | None = None, code: int | None = None) -> None:
        if suggestion is None:
            suggestion = "Run 'limacharlie auth login' to set up credentials."
        super().__init__(message, suggestion=suggestion, code=code)


# Where the user-facing explanation of the "too large" and "incomplete" answers lives.
SIZE_LIMITS_DOC_URL = "https://docs.limacharlie.io/8-reference/faq/large-and-incomplete-results/"

HIVE_LISTING_TOO_LARGE = "HIVE_LISTING_TOO_LARGE"
INVALID_CURSOR = "INVALID_CURSOR"
INCOMPLETE_RESULT = "INCOMPLETE_RESULT"
FP_LISTING_TOO_LARGE = "FP_LISTING_TOO_LARGE"


def api_error_code(body: Any) -> str | None:
    """Return the error code of an API answer body, if it carries one.

    The gateway reports it as ``error_code`` or, for errors raised by a
    backend, as the ``lc_error_code:<CODE> - <detail>`` prefix of ``error``.

    Args:
        body: The parsed response body.

    Returns:
        str | None: The code, or None when the body has none.
    """
    if not isinstance(body, dict):
        return None
    code = body.get("error_code")
    if isinstance(code, str) and code:
        return code
    error = body.get("error")
    prefix = "lc_error_code:"
    if isinstance(error, str) and error.startswith(prefix):
        return error[len(prefix):].split(" ", 1)[0] or None
    return None


def _hive_names(skipped: dict[str, str]) -> str:
    return ", ".join(sorted(skipped))


def size_limit_suggestion(status_code: int, body: Any) -> str | None:
    """Say what to do about a "too large" or "incomplete" answer.

    Args:
        status_code: HTTP status code of the answer.
        body: The parsed response body.

    Returns:
        str | None: The advice, with the flag, SDK call or API parameter to use
            and a link to the explanation; None for any other error.
    """
    code = api_error_code(body)
    if code == HIVE_LISTING_TOO_LARGE:
        return (
            "This hive is too big to return in one response, and retrying will not help. "
            "Read it page by page: CLI '--limit 100' (continue with '--cursor <next_cursor>'), "
            "SDK Hive.iter_pages(), API 'limit=100&cursor=<next_cursor>'. "
            "For names and metadata only, use '--metadata-only' (CLI) or 'mtd_only=true' (API). "
            f"See {SIZE_LIMITS_DOC_URL}#hive_listing_too_large"
        )
    if code == INVALID_CURSOR:
        return (
            "The cursor was not accepted: it is not one this listing returned, or it was changed. "
            "Pass the 'next_cursor' of the previous page unchanged, or drop '--cursor' (API 'cursor') "
            "to start again from the first page. "
            f"See {SIZE_LIMITS_DOC_URL}#invalid_cursor"
        )
    if code == INCOMPLETE_RESULT:
        skipped: dict[str, str] = {}
        if isinstance(body, dict) and isinstance(body.get("skipped_hives"), dict):
            skipped = {str(k): str(v) for k, v in body["skipped_hives"].items()}
        which = f" (hives not read: {_hive_names(skipped)})" if skipped else ""
        if status_code == 503:
            return (
                f"Some hives could not be read right now{which}, so the result would be missing records. "
                "Retry in a moment (a hive reported as HIVE_LISTING_TOO_LARGE stays skipped on every retry). To accept what could be read instead, pass 'allow_partial=true' (API); "
                "the result is then flagged 'partial: true' and lists 'skipped_hives'. "
                f"See {SIZE_LIMITS_DOC_URL}#incomplete_result"
            )
        return (
            f"Some hives hold more matching records than one answer can carry{which}, so the result "
            "would be missing records. Retrying will not help: reduce the number of records in those "
            "hives, or pass 'allow_partial=true' (API) to accept a partial result. "
            f"See {SIZE_LIMITS_DOC_URL}#incomplete_result"
        )
    if code == FP_LISTING_TOO_LARGE:
        return (
            "The false positive rules of this organization are too many for the legacy "
            "'GET /v1/fp/{oid}' listing. Page through the fp hive instead: CLI "
            "'limacharlie fp list --limit 100', SDK Hive(org, 'fp').iter_pages(), "
            "API 'GET /v1/hive/fp/{oid}?limit=100'. "
            f"See {SIZE_LIMITS_DOC_URL}#fp_listing_too_large"
        )
    return None


_REFUSED_RECORD = "Nothing was written. Correct the record and write it again."


_REFUSAL_STATUS = {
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
_REFUSAL_MEMBERS = frozenset((
    "error", "error_code", "http_status", "retryable", "reason_code", "field", "retry_after_ms",
))
_MAX_SENTENCE = 1024


def is_refusal(code: Any, status: int | None) -> bool:
    """Whether a status fits an error code of the Workflows service"""
    if not isinstance(code, str) or code not in _REFUSAL_STATUS:
        return False
    return (
        status == _REFUSAL_STATUS[code]
        or (status in (502, 504) and code in ("unavailable", "outcome_unknown"))
        or (status in (413, 415) and code == "invalid")
    )


def one_sentence(text: Any) -> str | None:
    """Bound the service's sentence about a refusal and keep it on one line"""
    if not isinstance(text, str):
        return None
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if len(text) > _MAX_SENTENCE:
        text = text[:_MAX_SENTENCE] + "..."
    return text or None


def policy_warnings(answer: Any) -> list[dict[str, str]]:
    """What the service says about a workflow policy that it accepted all the same

    Each has ``message``, a sentence that starts with the field, and ``code``
    and ``field`` when the service names them. Those of a sync also have the
    ``hive``, ``key`` and ``operation`` of the record. The policy is written, so a
    warning that cannot be read is left out and never an error.
    """
    out = []
    found = answer.get("warnings") if isinstance(answer, dict) else None
    for warning in found if isinstance(found, list) else []:
        if isinstance(warning, dict) and (message := one_sentence(warning.get("message"))):
            named = {key: text for key in ("hive", "key", "operation", "code", "field") if (text := one_sentence(warning.get(key)))}
            out.append({**named, "message": message})
    return out


# The record store wraps this code in the code INVALID, without a sentence.
_PAST_EXPIRY = re.compile(r"lc_error_code:(?:INVALID - lc_error_code:)?INVALID_EXPIRY_TIME\b")


def past_expiry(body: Any) -> str | None:
    """The sentence for a record refused because its expiry is in the past"""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, str) or not _PAST_EXPIRY.match(error):
        return None
    return (
        "the expiry of the record is in the past: it must be a later time, "
        "in milliseconds since 1970, or 0 for no expiry"
    )


def _refusal_text(status_code: int, body: Any) -> str | None:
    """The sentence of an answer that refuses one record, with its codes.

    The gateway repeats the HTTP status in such an answer, next to a sentence
    that names the field and what is allowed there. Any other answer is None,
    also one of another service that repeats its status: it is shown whole.
    """
    if not isinstance(body, dict) or body.get("http_status") != status_code or not _REFUSAL_MEMBERS.issuperset(body):
        return None
    text, code = one_sentence(body.get("error")), body.get("error_code")
    if text is None or not is_refusal(code, status_code) or not isinstance(body.get("retryable"), bool):
        return None
    details = [] if text.endswith(f"({code})") else [str(code)]
    reason, field = body.get("reason_code"), body.get("field")
    if isinstance(reason, str) and re.fullmatch("[A-Za-z][A-Za-z_]{0,63}", reason) and reason not in text:
        details.append(reason)
    if isinstance(field, str) and re.fullmatch(r"[A-Za-z0-9_./\[\]-]{1,256}", field):
        details.append(f"field {field}")
    return f"{text} ({', '.join(details)})" if details else text


# "unauthorized: missing permission audit.get" of the gateway, and "lc_error_code:UNAUTHORIZED - access to OID requires
# secret.set" of the record store, which comes with the status 400.
_LACKS = re.compile(r"(?:unauthorized: )?missing (?:permission|one of permissions) ([^()]+)|"
                    r"lc_error_code:UNAUTHORIZED - [^()]*? requires ([^()]+)")
_PERMISSION = re.compile(r"\b[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+")


def permission_suggestion(body: Any) -> str | None:
    """Say how to get the permission that an answer names as missing; None when it names none"""
    error = body.get("error") if isinstance(body, dict) else None
    found = _LACKS.match(error) if isinstance(error, str) else None
    names = _PERMISSION.findall(found[1] or found[2]) if found else []
    if not names:
        return None
    one_of = " or " in error or "missing one of" in error
    named = f"the permission {names[0]}" if len(names) == 1 else (
        f"{'one of ' if one_of else ''}the permissions {', '.join(names)}"
    )
    return (
        f"The API key or user needs {named}. An API key keeps the permissions it was created with, so create one that has "
        "more with 'limacharlie api-key create'. A user gets a permission from an administrator of the organization, "
        "with 'limacharlie user permissions add'."
    )


def error_from_status_code(status_code: int, body: Any = None) -> LimaCharlieError:
    """Create the appropriate exception from an HTTP status code.

    Every returned exception carries the parsed answer as ``response_body``
    (``ApiError`` always did; the typed 401/403/404/422/429 errors now do
    too), so a caller that knows the route can read the API's own error code
    and detail instead of parsing the message.

    Args:
        status_code: HTTP status code.
        body: Response body (str or dict).

    Returns:
        A LimaCharlieError subclass instance.
    """
    refusal = _refusal_text(status_code, body) or (past_expiry(body) if status_code == 400 else None)
    body_str = refusal or (str(body) if body else "No response body")

    lacks = permission_suggestion(body) if status_code in (400, 401, 403) else None

    err: LimaCharlieError
    if status_code == 401:
        err = AuthenticationError(
            f"Authentication failed: {body_str}",
            code=status_code,
            suggestion=lacks,
        )
    elif status_code == 403:
        err = PermissionDeniedError(
            f"Permission denied: {body_str}",
            code=status_code,
            suggestion=lacks,
        )
    elif status_code == 404:
        err = NotFoundError(
            f"Resource not found: {body_str}",
            code=status_code,
        )
    elif status_code == 422:
        err = ValidationError(
            f"Validation error: {body_str}",
            code=status_code,
            suggestion=_REFUSED_RECORD if refusal else None,
        )
    elif status_code == 429:
        err = RateLimitError(
            f"Rate limit exceeded: {body_str}",
            code=status_code,
        )
    else:
        return ApiError(
            f"API error ({status_code}): {body_str}",
            status_code=status_code,
            response_body=body,
            suggestion=lacks or (
                _REFUSED_RECORD if refusal and status_code == 400 else size_limit_suggestion(status_code, body)
            ),
        )
    err.response_body = body
    return err
