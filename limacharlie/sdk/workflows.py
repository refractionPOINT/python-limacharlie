"""Workflows SDK for LimaCharlie v2 (experimental).

Wraps the ``/workflows/{oid}/...`` REST routes the API gateway serves for the
regional Workflows service, and the two Hive types a workflow is made of:

- ``workflow``: one record per workflow, named by its slug, whose data is
  ``{"source": "<the definition as JSON text>", "revisions": [...]}``. The
  text is stored byte for byte, because the policy pins it by its SHA-256.
  ``revisions`` (optional) keeps up to :data:`MAX_REVISIONS` earlier exact
  sources, newest first, so the source the policy approves keeps running
  while a new draft waits for review, and an earlier source can be restored.
- ``workflow_policy``: one record per workflow, under the same slug: the
  digest of the source it approves (``sha256``) and what that workflow may do
  (``allow_manual``, ``dr_rules``, ``identity``, ``http_hosts``,
  ``extensions``, ``connections``, ``webhook_secret``, ``allow_schedule``,
  ``allow_subflow``). Everything absent is denied.

The runtime runs exactly the source whose digest is ``policy.sha256``, taken
from ``source`` or from ``revisions``. Saving a draft never approves it and
restoring an earlier source (:meth:`Workflows.rollback_workflow`) stores it as
the draft: a policy writer still decides which digest runs.

The two hives have separate permissions on purpose: whoever writes a source
does not, by that, decide what it may reach or which key it runs with, and a
changed source never runs until a policy writer pins its new digest. This
module never writes a policy as a side effect of writing a source, never
derives a digest from what is stored in the org, and never starts or decides
anything the caller did not ask for by name.

The feature is experimental and enabled per region. Where it is off, every
``/workflows`` route is an unknown path (HTTP 404 that is not the service's
``not_found``) and the hives are unknown; :class:`WorkflowsError` says which
of those happened.

Permissions (explicit grants; no default role has them):

- ``workflow.set``: write a source; validate, simulate, the catalog and story
  import (none of these four store or run anything).
- ``workflow.get`` / ``workflow.del``: read / delete a source record.
- ``workflow_policy.get`` / ``.set`` / ``.del``: read / write / delete a
  policy. Binding an ``identity`` also needs access to that secret.
- ``workflow.exec``: start a run. ``workflow.run.get``: read and list runs.
- ``workflow.run.get`` + ``workflow.set``: replay a run offline.
- ``workflow.approve`` + ``workflow.run.get``: decide a pending approval.
- ``workflow.cancel``: cancel a run.
- ``workflow.run.get`` + ``workflow.exec`` + ``workflow.approve``: recover a
  failed run. ``workflow.run.get`` + ``workflow.exec``: signal a run.
- ``workflow.set``: impact (a batch simulation over up to 32 samples).
- ``workflow.run.get``: the operations summary.
- ``workflow.get``: read a revision's reviews; with ``workflow.set``: request,
  comment, resolve or withdraw one; with ``workflow_policy.set``: approve it or
  ask for changes (a review decision never writes a policy).
- ``workflow_policy.get`` + ``workflow_policy.set`` + ``secret.get``: check a
  connection the approved policy grants.

Retries: reads (catalog, validate, simulate, replay, story import, run reads,
operations, review lists) may be re-sent. Writes (start, decide, cancel,
recover, signal, review writes, record writes) are sent once: a gateway
timeout or a rate-limit answer is raised to the caller, never retried
silently. Impact and connection checks change nothing but count against the
run quota, so they are sent once too. A start carries the caller's own
idempotency key, so the caller can repeat an uncertain start with the same key
and get the same run.

Workflow sources, inputs, mocks and stories may hold secrets: request bodies
are kept out of the debug output.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
from http.client import HTTPException
import json
import re
import time
import unicodedata
from typing import Any, Iterator, TYPE_CHECKING
from urllib.parse import quote as _quote, urlsplit as _urlsplit

from ..errors import ApiError, LimaCharlieError, ValidationError
from .hive import Hive, HiveRecord, is_permission_denied, is_record_not_found

if TYPE_CHECKING:
    from .organization import Organization


WORKFLOW_HIVE = "workflow"
POLICY_HIVE = "workflow_policy"

#: The slug a workflow (and its policy record) must be named with.
WORKFLOW_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
#: A SHA-256 digest in lowercase hex, as a policy pins it.
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: Limits the service enforces (the catalog reports the live values).
MAX_SOURCE_BYTES = 128 * 1024
#: Earlier sources a workflow record keeps in ``revisions``.
MAX_REVISIONS = 10
#: The sum of the bytes of ``source`` and every ``revisions`` entry.
MAX_RECORD_SOURCE_BYTES = 512 * 1024
#: Named connections a policy may declare.
MAX_CONNECTIONS = 16
#: Connection kinds (what the named secret holds).
CONNECTION_KINDS = ("bearer", "basic", "api_key", "oauth2")
#: A webhook body: a JSON object of at most this many raw bytes.
MAX_WEBHOOK_BODY_BYTES = 64 * 1024
#: How far a webhook's timestamp may be from the service's clock.
WEBHOOK_TIMESTAMP_SKEW_SECONDS = 300
MAX_INPUTS_BYTES = 64 * 1024
#: The gateway refuses a larger request body.
MAX_REQUEST_BYTES = 1 << 20
#: Identifiers, states, cursors and idempotency keys: at most 128 UTF-8 bytes.
MAX_SHORT_STRING_BYTES = 128

#: Decisions on a pending approval.
DECISIONS = ("approve", "deny")
#: Run states after which a run no longer changes.
TERMINAL_RUN_STATES = ("completed", "denied", "cancelled", "failed", "expired", "unknown")
#: Outcomes of a simulation.
SIMULATION_STATES = ("completed", "blocked", "denied", "invalid")

#: Features a catalog can announce in ``capabilities``. Check
#: :meth:`Workflows.capabilities` before relying on one: a service that
#: predates a feature does not list it.
CAPABILITIES = (
    "impact", "operations", "reviews", "recovery", "signals", "tables", "approval_quorum", "connection_check",
)
#: Sample inputs one impact call takes, keyed ``"0"`` to ``"31"``.
MAX_IMPACT_SAMPLES = 32
#: Windows the operations summary covers (``24h`` by default).
OPERATIONS_WINDOWS = ("1h", "24h", "7d", "30d")
#: What a review entry does.
REVIEW_ACTIONS = ("request", "comment", "resolve", "withdraw")
#: A reviewer's decision on a revision.
REVIEW_DECISIONS = ("approve", "changes")
#: A review comment's limit, in UTF-8 bytes.
MAX_REVIEW_MESSAGE_BYTES = 2 * 1024
#: The answers of a connection check.
CONNECTION_CHECK_STATUSES = ("ok", "unsupported", "denied", "unavailable")
#: The types a source can declare for an input.
INPUT_TYPES = ("string", "number", "boolean", "object", "array")

#: The service's refusal codes (the ``error`` of a refused call).
ERROR_CODES = ("bad_request", "forbidden", "not_found", "conflict", "unavailable")

# The gateway's id shape (run ids, approval ids).
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# A run's sequence version: a positive int64 in decimal.
_SEQ_RE = re.compile(r"^[1-9][0-9]{0,18}$")
_SAMPLE_KEY_RE = re.compile(r"^(0|[1-9]|[12][0-9]|3[01])$")

# Sent as the etag of a write that must create a record: the hive refuses the
# write when a record exists (no stored etag matches it), so a record created
# between a check and the write is never overwritten.
_CREATE_ONLY_ETAG = "create-only: the record must not exist"

_POLICY_LIST_FIELDS = ("dr_rules", "http_hosts", "extensions")
_POLICY_FIELDS = (
    ("sha256", "allow_manual", "identity") + _POLICY_LIST_FIELDS
    + ("connections", "webhook_secret", "allow_schedule", "allow_subflow")
)
_SECRET_REF_RE = re.compile(r"^hive://secret/[^/\s]+$")
_CONNECTION_NAME_RE = WORKFLOW_NAME_RE
_HOST_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_WEBHOOK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class WorkflowsError(ApiError):
    """A Workflows call failed.

    ``error_code`` (inherited) is the service's refusal code (one of
    :data:`ERROR_CODES`), or the Hive's code for a record operation, or None
    when the answer came from neither (for example the gateway's 404 for a
    region where Workflows are off).

    Attributes:
        issues: Coded issues (``{path, code, message}``) the answer carried.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None,
        response_body: Any = None,
        suggestion: str | None = None,
        issues: list[dict[str, Any]] | None = None,
        exit_code: int = 1,
    ) -> None:
        self.issues = issues or []
        super().__init__(message, status_code=status_code, response_body=response_body, suggestion=suggestion)
        self.exit_code = exit_code

    @property
    def error_code(self) -> str | None:
        """The service's refusal code, or the Hive's error code, if the answer carried one."""
        body = self.response_body
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, str) and error in ERROR_CODES:
                return error
        return super().error_code

    def to_dict(self) -> dict[str, Any]:
        """Render the failure as a machine-readable document.

        Returns:
            dict: ``error`` (message), ``status`` (HTTP), ``error_code`` when
                there is one, ``issues`` and ``suggestion`` when present.
        """
        out: dict[str, Any] = {"error": self.raw_message, "status": self.status_code}
        if self.error_code:
            out["error_code"] = self.error_code
        if self.issues:
            out["issues"] = self.issues
        if self.suggestion:
            out["suggestion"] = self.suggestion
        return out


_PERMISSION_HINT = (
    "Workflows need explicit grants: workflow.set (write a source, validate, simulate, catalog, story import), "
    "workflow.exec (start), workflow.run.get (read runs), workflow.approve + workflow.run.get (decide), "
    "workflow.cancel (cancel), workflow.run.get + workflow.exec + workflow.approve (recover), "
    "workflow.run.get + workflow.exec (signal), workflow.run.get (operations), workflow.get (reviews; "
    "+ workflow.set to comment, + workflow_policy.set to decide), workflow_policy.get + workflow_policy.set "
    "+ secret.get (connection check). An API key also needs a key id."
)

_DISABLED_HINT = (
    "Workflows are experimental and enabled per region: this API does not serve /workflows for this "
    "organization. Check you target the right environment, or ask for the feature to be enabled."
)

_SOURCE_RECORD_HINT = (
    "Workflow sources are the hive 'workflow': reading needs workflow.get, writing workflow.set, deleting "
    "workflow.del. Where Workflows are off for the region, the hive is unknown."
)

_POLICY_RECORD_HINT = (
    "Workflow policies are the hive 'workflow_policy': reading needs workflow_policy.get, writing "
    "workflow_policy.set, deleting workflow_policy.del. Binding an identity, a connection's secret or a "
    "webhook_secret also needs access to that secret."
)

_MEANINGS = {
    "bad_request": "The service refused the request as invalid.",
    "forbidden": "The service refused the caller or the workflow's policy does not allow it.",
    "not_found": "No such workflow, run or pending approval.",
    "conflict": "The request conflicts with the current state (for example an idempotency key reused with other inputs, or an approval already decided).",
    "unavailable": "The Workflows service is unavailable.",
}


def _run_recovery(path: str) -> str:
    if path == "runs":
        return "Repeat a start only with the same idempotency key and inputs."
    if path.startswith("reviews"):
        return "List the revision's reviews before acting again."
    if path.endswith("/recover"):
        return "Read the run (its state and seq) before acting again."
    return "Read the run before acting again."


def _is_run_write(path: str) -> bool:
    """Whether a write answers with a run receipt (``run_id``, ``state``, ``sha256``)."""
    return path == "runs" or path.startswith("runs/")


def _unknown_outcome(path: str) -> WorkflowsError:
    return WorkflowsError(
        "The workflow write outcome is unknown",
        status_code=None,
        suggestion=_run_recovery(path),
    )


def _verify_digest(result: dict[str, Any], source: Any) -> None:
    if not isinstance(source, str) or not source or result.get("sha256") != source_sha256(source):
        raise WorkflowsError("The response does not match the workflow source digest", status_code=200)


def _wrap_error(exc: LimaCharlieError, write: bool, path: str, once: bool = False) -> LimaCharlieError:
    """Turn a transport error into a :class:`WorkflowsError` that says what to do."""
    status = exc.status_code
    if status is None or status == 401 or status < 400:
        return exc
    body = getattr(exc, "response_body", None)
    error = body.get("error") if isinstance(body, dict) else None
    code = error if isinstance(error, str) and error in ERROR_CODES else None
    # Only relay the public diagnostic fields. An issue may include unrelated
    # values such as the source or inputs that should not appear on stderr.
    issues = []
    if isinstance(body, dict) and isinstance(body.get("issues"), list):
        fields = ("path", "code", "message")
        for issue in body["issues"]:
            if isinstance(issue, dict) and all(isinstance(issue.get(k), str) for k in fields):
                issues.append({k: issue[k] for k in fields})
    if code:
        message = f"{code}: {_MEANINGS[code]}"
        detail = body.get("message")
        if isinstance(detail, str) and detail.strip():
            message += " " + detail.strip()
    elif isinstance(error, str) and error:
        message = error
    elif isinstance(body, str) and body.strip():
        message = body.strip()
    else:
        message = exc.raw_message

    suggestion: str | None = None
    if status == 404 and code is None:
        suggestion = _DISABLED_HINT
    elif status == 403 and code is None:
        suggestion = _PERMISSION_HINT
    elif status == 408 or status >= 500:
        if write:
            suggestion = "The service may or may not have applied this request. " + _run_recovery(path)
        elif once:
            suggestion = ("The service did not answer in time. It changed nothing, but the call counts against "
                          "the run quota, so it was not repeated: send it again yourself if you still need it.")
        else:
            suggestion = "The service did not answer in time; this read can be retried."
    elif status == 429:
        suggestion = "Wait for the quota to reset."
        if write:
            suggestion += " " + _run_recovery(path)
    elif path == "validate" and code == "bad_request" and not issues:
        suggestion = "Use workflow simulate with the same source to check for step-level issues."
    return WorkflowsError(
        message,
        status_code=status,
        response_body=body,
        suggestion=suggestion or "",
        issues=issues,
        exit_code=exc.exit_code,
    )


def _record_errors(hint: str) -> Any:
    """Report a failed hive-record operation as a :class:`WorkflowsError` naming the permission it needs."""
    def decorate(fn: Any) -> Any:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except WorkflowsError:
                raise
            except LimaCharlieError as exc:
                denied = is_permission_denied(exc)
                if not denied and not isinstance(exc, ApiError):
                    raise
                raise WorkflowsError(
                    exc.raw_message,
                    status_code=403 if denied else exc.status_code,
                    response_body=getattr(exc, "response_body", None),
                    suggestion=hint if denied else (exc.suggestion or ""),
                    exit_code=2 if denied else exc.exit_code,
                ) from exc
        return wrapper
    return decorate


_source_errors = _record_errors(_SOURCE_RECORD_HINT)
_policy_errors = _record_errors(_POLICY_RECORD_HINT)


def source_sha256(source: str | bytes) -> str:
    """Compute the digest a policy pins for a workflow source.

    The digest is over the exact UTF-8 bytes of the source, including any
    final newline: re-indenting or re-serializing the JSON changes it.

    Args:
        source: The source text, or its raw bytes.

    Returns:
        str: The lowercase hex SHA-256.

    Raises:
        ValidationError: If the text cannot be encoded as UTF-8.
    """
    if isinstance(source, str):
        try:
            source = source.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValidationError(f"the workflow source is not valid UTF-8: {exc}") from exc
    return hashlib.sha256(source).hexdigest()


def decode_source(raw: bytes) -> str:
    """Decode a workflow source read from a file, keeping every byte.

    No newline translation, no BOM stripping and no re-serialization: the
    returned text encodes back to exactly ``raw``.

    Args:
        raw: The file's bytes.

    Returns:
        str: The source text.

    Raises:
        ValidationError: If the bytes are not valid UTF-8.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"the workflow source is not valid UTF-8: {exc}") from exc


def check_name(name: str) -> str:
    """Check a workflow slug.

    Args:
        name: The workflow (and policy record) name.

    Returns:
        str: The name.

    Raises:
        ValidationError: If it is not a slug matching ``^[a-z][a-z0-9_-]{0,63}$``.
    """
    if not isinstance(name, str) or not WORKFLOW_NAME_RE.fullmatch(name):
        raise ValidationError(
            f"invalid workflow name {name!r}: start with a lowercase letter, then lowercase letters, "
            "digits, '_' or '-' (at most 64 characters)"
        )
    return name


def _check_source(source: str) -> str:
    if not isinstance(source, str) or not source.strip():
        raise ValidationError("the workflow source must be a non-empty string")
    size = len(source_sha256_bytes(source))
    if size > MAX_SOURCE_BYTES:
        raise ValidationError(f"the workflow source is {size} bytes; the limit is {MAX_SOURCE_BYTES}")
    return source


def source_sha256_bytes(source: str) -> bytes:
    """Encode a source as the UTF-8 bytes its digest covers.

    Args:
        source: The source text.

    Returns:
        bytes: The UTF-8 encoding.

    Raises:
        ValidationError: If the text cannot be encoded as UTF-8.
    """
    try:
        return source.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(f"the workflow source is not valid UTF-8: {exc}") from exc


def _check_short(field: str, value: str) -> str:
    """Check an identifier the gateway bounds: 1..128 UTF-8 bytes, no control or format characters."""
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{field} must be a non-empty string")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValidationError(f"{field} is not valid UTF-8") from exc
    if size > MAX_SHORT_STRING_BYTES:
        raise ValidationError(f"{field} is {size} bytes; the limit is {MAX_SHORT_STRING_BYTES} UTF-8 bytes")
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in value):
        raise ValidationError(f"{field} must not contain control or format characters")
    return value


def _check_id(field: str, value: str) -> str:
    if not isinstance(value, str) or value in (".", "..") or not _ID_RE.fullmatch(value):
        raise ValidationError(f"invalid {field} {value!r}: use letters, digits and . _ : - (at most 128 characters)")
    return value


def _check_object(field: str, value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{field} must be a JSON object")
    return value


def _encode(body: dict[str, Any]) -> bytes:
    try:
        raw = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"the request holds a value JSON cannot carry: {exc}") from exc
    if len(raw) > MAX_REQUEST_BYTES:
        raise ValidationError(f"the request is {len(raw)} bytes; the limit is {MAX_REQUEST_BYTES}")
    return raw


def _check_mocks(mocks: dict[str, Any]) -> dict[str, Any]:
    _check_object("mocks", mocks)
    for step, mock in mocks.items():
        if not isinstance(mock, dict):
            raise ValidationError(f"mocks[{step!r}] must be a JSON object (an action's output, or {{\"decision\": \"approve\"|\"deny\"}})")
    return mocks


def _string_list(field: str, values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise ValidationError(f"{field} must be a list of strings")
    out: list[str] = []
    for v in values:
        if not isinstance(v, str) or not v:
            raise ValidationError(f"{field} entries must be non-empty strings")
        if v in out:
            raise ValidationError(f"{field} lists {v!r} twice")
        out.append(v)
    return out


def _check_secret_ref(field: str, value: Any) -> str:
    if not isinstance(value, str) or not _SECRET_REF_RE.fullmatch(value):
        raise ValidationError(f"{field} must be hive://secret/<name>")
    return value


def _check_host(field: str, host: Any) -> str:
    """Check a literal public DNS name's shape (the Hive checks it in full)."""
    if not isinstance(host, str) or not host or len(host) > 253 or "." not in host:
        raise ValidationError(f"{field} must be a fully qualified DNS name (no scheme, port, path or IP)")
    labels = host.split(".")
    if not all(_HOST_LABEL_RE.fullmatch(label) for label in labels) or labels[-1].isdigit():
        raise ValidationError(f"{field} {host!r} must be a lowercase DNS name (no scheme, port, path, IP or wildcard)")
    return host


def _check_connection(name: Any, conn: Any, http_hosts: list[str]) -> dict[str, Any]:
    if not isinstance(name, str) or not _CONNECTION_NAME_RE.fullmatch(name):
        raise ValidationError(f"connection name {name!r} must be a slug matching ^[a-z][a-z0-9_-]{{0,63}}$")
    field = f"connections[{name!r}]"
    if not isinstance(conn, dict):
        raise ValidationError(f"{field} must be an object")
    unknown = sorted(set(conn) - {"host", "secret", "kind", "header", "token_url"})
    if unknown:
        raise ValidationError(f"{field}: unknown field(s): {', '.join(unknown)}")
    out: dict[str, Any] = {
        "host": _check_host(f"{field}.host", conn.get("host")),
        "secret": _check_secret_ref(f"{field}.secret", conn.get("secret")),
    }
    kind = conn.get("kind")
    if kind not in CONNECTION_KINDS:
        raise ValidationError(f"{field}.kind must be one of {', '.join(CONNECTION_KINDS)}")
    out["kind"] = kind
    if out["host"] not in http_hosts:
        raise ValidationError(f"{field}.host {out['host']!r} must also be in http_hosts")
    header = conn.get("header")
    if kind == "api_key":
        if not isinstance(header, str) or not _HEADER_NAME_RE.fullmatch(header):
            raise ValidationError(f"{field}.header is required for an api_key connection (an HTTP header name)")
        out["header"] = header
    elif header is not None:
        raise ValidationError(f"{field}.header is only for an api_key connection")
    token_url = conn.get("token_url")
    if kind == "oauth2":
        if not isinstance(token_url, str):
            raise ValidationError(f"{field}.token_url is required for an oauth2 connection (an absolute https URL)")
        parsed = _urlsplit(token_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password \
                or parsed.port is not None or parsed.fragment:
            raise ValidationError(f"{field}.token_url must be an absolute https URL with no port, user or fragment")
        token_host = _check_host(f"{field}.token_url host", parsed.hostname)
        if parsed.netloc != token_host:
            raise ValidationError(f"{field}.token_url host must be a lowercase DNS name")
        if token_host not in http_hosts:
            raise ValidationError(f"{field}.token_url host {token_host!r} must also be in http_hosts")
        out["token_url"] = token_url
    elif token_url is not None:
        raise ValidationError(f"{field}.token_url is only for an oauth2 connection")
    return out


def build_policy(
    sha256: str,
    *,
    allow_manual: bool = False,
    dr_rules: list[str] | None = None,
    identity: str | None = None,
    http_hosts: list[str] | None = None,
    extensions: list[str] | None = None,
    connections: dict[str, dict[str, Any]] | None = None,
    webhook_secret: str | None = None,
    allow_schedule: bool = False,
    allow_subflow: bool = False,
) -> dict[str, Any]:
    """Build the data of a ``workflow_policy`` record.

    Everything left out is denied. The Hive validates the record in full
    (host names, extension pairs, the secret reference); this only checks
    the shape.

    Args:
        sha256: The lowercase hex SHA-256 of the exact source approved.
        allow_manual: Let a person or API key holding ``workflow.exec`` start it.
        dr_rules: D&R rule names whose ``start workflow`` action may start it.
        identity: ``hive://secret/<name>``: the key the workflow runs with.
        http_hosts: Literal DNS host names the workflow may reach.
        extensions: ``<extension>/<action>`` pairs the workflow may call.
        connections: Connection name -> ``{host, secret, kind, header?,
            token_url?}``: credentials an HTTP or connector step may use by
            name (at most :data:`MAX_CONNECTIONS`). ``kind`` is one of
            :data:`CONNECTION_KINDS`; ``header`` is required for (and only
            for) ``api_key``, ``token_url`` (absolute https) for ``oauth2``.
            ``host`` and the ``token_url`` host must be in ``http_hosts``.
            The secret holds a raw token (bearer), ``user:password``
            (basic), a raw key (api_key) or JSON ``{client_id,
            client_secret, refresh_token}`` (oauth2). A source can never
            declare a connection: only the policy does.
        webhook_secret: ``hive://secret/<name>``: the HMAC key a signed
            webhook must use. A source's ``triggers.webhook`` starts runs
            only with it.
        allow_schedule: Let the source's ``triggers.schedule`` start runs.
        allow_subflow: Let another workflow start this one as a subflow.

    Returns:
        dict: The record data.

    Raises:
        ValidationError: If a field has the wrong shape.
    """
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise ValidationError("sha256 must be 64 lowercase hex characters (the digest of the exact source)")
    data: dict[str, Any] = {"sha256": sha256}
    if not isinstance(allow_manual, bool):
        raise ValidationError("allow_manual must be a boolean")
    if allow_manual:
        data["allow_manual"] = True
    if identity is not None:
        data["identity"] = _check_secret_ref("identity", identity)
    for field, values in (("dr_rules", dr_rules), ("http_hosts", http_hosts), ("extensions", extensions)):
        items = _string_list(field, values)
        if items:
            data[field] = items
    if connections is not None:
        if not isinstance(connections, dict):
            raise ValidationError("connections must be an object: connection name -> {host, secret, kind}")
        if len(connections) > MAX_CONNECTIONS:
            raise ValidationError(f"connections lists {len(connections)}; the limit is {MAX_CONNECTIONS}")
        hosts = data.get("http_hosts", [])
        checked = {name: _check_connection(name, conn, hosts) for name, conn in sorted(connections.items())}
        if checked:
            data["connections"] = checked
    if webhook_secret is not None:
        data["webhook_secret"] = _check_secret_ref("webhook_secret", webhook_secret)
    for field, flag in (("allow_schedule", allow_schedule), ("allow_subflow", allow_subflow)):
        if not isinstance(flag, bool):
            raise ValidationError(f"{field} must be a boolean")
        if flag:
            data[field] = True
    return data


def source_revisions(data: Any) -> list[str]:
    """Read the earlier sources a ``workflow`` record keeps, newest first.

    Args:
        data: The record data.

    Returns:
        list: The exact earlier source texts (empty when the record has none).

    Raises:
        WorkflowsError: If ``revisions`` is present but is not a list of strings.
    """
    revisions = data.get("revisions") if isinstance(data, dict) else None
    if revisions is None:
        return []
    if not isinstance(revisions, list) or not all(isinstance(r, str) and r for r in revisions):
        raise WorkflowsError("the workflow record's revisions are not a list of source texts", status_code=None)
    return list(revisions)


def plan_revisions(
    new_source: str,
    previous: list[str],
    *,
    approved_sha256: str | None = None,
) -> tuple[list[str], list[str]]:
    """Choose the earlier sources a record keeps when ``new_source`` becomes its source.

    ``previous`` is every earlier source, newest first (the record's current
    source, then its ``revisions``). Entries are deduplicated by digest and the
    new source is never also kept as a revision. The oldest entries are dropped
    until at most :data:`MAX_REVISIONS` remain and every source together is at
    most :data:`MAX_RECORD_SOURCE_BYTES`; the approved source is never dropped.

    Args:
        new_source: The source being written.
        previous: Earlier sources, newest first.
        approved_sha256: The digest the policy approves, if known.

    Returns:
        tuple: ``(kept, dropped_digests)``.

    Raises:
        WorkflowsError: If keeping the approved source does not fit.
    """
    new_sha = source_sha256(new_source)
    seen = {new_sha}
    candidates: list[tuple[str, str, int]] = []
    for text in previous:
        sha = source_sha256(text)
        if sha in seen:
            continue
        seen.add(sha)
        candidates.append((text, sha, len(source_sha256_bytes(text))))
    budget = MAX_RECORD_SOURCE_BYTES - len(source_sha256_bytes(new_source))
    dropped: list[str] = []
    # Drop from the oldest end until the count and the bytes fit.
    while candidates and (len(candidates) > MAX_REVISIONS or sum(c[2] for c in candidates) > budget):
        for i in range(len(candidates) - 1, -1, -1):
            if candidates[i][1] != approved_sha256:
                dropped.append(candidates.pop(i)[1])
                break
        else:
            raise WorkflowsError(
                "the approved source does not fit beside the new source", status_code=None,
                suggestion="Pin the new digest first, or save a smaller source.")
    return [c[0] for c in candidates], dropped


def webhook_signature(secret: str | bytes, timestamp: int | str, oid: str, workflow: str,
                      delivery_id: str, body: bytes) -> str:
    """Compute a workflow webhook's ``X-Workflow-Signature``.

    The HMAC-SHA256, keyed with the raw content of the policy's
    ``webhook_secret``, of ``timestamp.oid.workflow.id.body`` (the exact
    body bytes).

    Args:
        secret: The webhook secret's raw content.
        timestamp: Unix seconds, as sent in ``X-Workflow-Timestamp``.
        oid: The organization ID.
        workflow: The workflow slug.
        delivery_id: ``X-Workflow-Id``: the sender's id for this delivery.
        body: The exact request body.

    Returns:
        str: 64 lowercase hex characters.
    """
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    message = f"{timestamp}.{oid}.{workflow}.{delivery_id}.".encode("utf-8") + body
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def webhook_headers(secret: str | bytes, oid: str, workflow: str, delivery_id: str, body: bytes,
                    *, timestamp: int | None = None) -> dict[str, str]:
    """Build the headers of a signed workflow webhook.

    Args:
        secret: The webhook secret's raw content.
        oid: The organization ID.
        workflow: The workflow slug.
        delivery_id: The sender's id for this delivery (a slug or UUID,
            1-128 characters).
        body: The exact request body: a JSON object of at most
            :data:`MAX_WEBHOOK_BODY_BYTES`.
        timestamp: Unix seconds (default: now). The service refuses one more
            than :data:`WEBHOOK_TIMESTAMP_SKEW_SECONDS` away from its clock.

    Returns:
        dict: ``Content-Type``, ``X-Workflow-Timestamp``, ``X-Workflow-Id``
            and ``X-Workflow-Signature``.

    Raises:
        ValidationError: If an argument has the wrong shape or size.
    """
    check_name(workflow)
    if not isinstance(delivery_id, str) or not _WEBHOOK_ID_RE.fullmatch(delivery_id):
        raise ValidationError("the delivery id must be 1-128 letters, digits, underscores or hyphens")
    if not secret:
        raise ValidationError("the webhook secret is empty")
    _check_webhook_body(body)
    ts = int(time.time()) if timestamp is None else timestamp
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        raise ValidationError("timestamp must be positive unix seconds")
    return {
        "Content-Type": "application/json",
        "X-Workflow-Timestamp": str(ts),
        "X-Workflow-Id": delivery_id,
        "X-Workflow-Signature": webhook_signature(secret, ts, oid, workflow, delivery_id, body),
    }


def _check_webhook_body(body: bytes) -> None:
    if not isinstance(body, (bytes, bytearray)):
        raise ValidationError("the webhook body must be bytes")
    if len(body) > MAX_WEBHOOK_BODY_BYTES:
        raise ValidationError(f"the webhook body is {len(body)} bytes; the limit is {MAX_WEBHOOK_BODY_BYTES}")
    try:
        value = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(f"the webhook body must be a JSON object: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError("the webhook body must be a JSON object (the run inputs)")


class Workflows:
    """Workflows client for LimaCharlie (experimental)."""

    def __init__(self, org: Organization) -> None:
        self._org = org

    @property
    def oid(self) -> str:
        """The organization ID every call is made for."""
        return self._org.oid

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    def _call(self, verb: str, path: str, body: dict[str, Any] | None = None, *,
              write: bool = False, once: bool = False) -> Any:
        """Make one gateway call.

        A write is sent once: a 504 or 429 is raised, never replayed (the
        service may already have applied it). ``once`` sends a call that
        changes nothing but is costly (it counts against the run quota) once
        as well. Bodies are never echoed in the debug output, since they may
        hold secrets.
        """
        kwargs: dict[str, Any] = {}
        if body is not None:
            kwargs["raw_body"] = _encode(body)
            kwargs["content_type"] = "application/json"
            kwargs["redact_body"] = True
        if write or once:
            kwargs["retry_gateway_timeout"] = False
            kwargs["retry_quota_errors"] = False
        try:
            result = self._org.client.request(verb, f"workflows/{_quote(self.oid, safe='')}/{path}", **kwargs)
        except LimaCharlieError as exc:
            wrapped = _wrap_error(exc, write, path, once)
            if wrapped is exc:
                raise
            raise wrapped from exc
        except (OSError, HTTPException) as exc:
            if write:
                raise _unknown_outcome(path) from exc
            raise WorkflowsError("No answer from the workflow service", status_code=None) from exc

        if path in ("reviews", "reviews/decide", "reviews/search"):
            return _check_reviews(result, write=write)
        if write and _is_run_write(path):
            run_id = result.get("run_id") if isinstance(result, dict) else None
            if (not isinstance(run_id, str) or run_id in (".", "..") or not _ID_RE.fullmatch(run_id)
                    or not isinstance(result.get("state"), str) or not result["state"]
                    or (path != "runs" and path.split("/")[1] != _quote(run_id, safe=""))):
                raise _unknown_outcome(path)
        if not isinstance(result, dict):
            raise WorkflowsError("Invalid workflow response", status_code=200)
        if path in ("validate", "simulate", "impact") and body is not None:
            _verify_digest(result, body["source"])
        if path.endswith("/replay") and body is not None and "source" in body:
            _verify_digest(result, body["source"])
        if path == "import/tines":
            if result.get("compatible") is False:
                return {"compatible": False, "issues": result.get("issues", [])}
            if result.get("compatible") is not True:
                raise WorkflowsError("Missing story compatibility result", status_code=200)
            _verify_digest(result, result.get("source"))
        return result

    # ------------------------------------------------------------------
    # Authoring (pure: no Hive lookups, no effects, nothing stored)
    # ------------------------------------------------------------------

    def get_catalog(self) -> dict[str, Any]:
        """Read the authoring catalog. Needs ``workflow.set``.

        Returns:
            dict: ``schema``, ``inputs`` (input types), ``actions`` (each with
                ``use``, ``kind`` ``control``/``read``/``write``,
                ``description`` and ``fields``), ``limits`` (``steps``,
                ``source_bytes``, ``inputs_bytes``), ``example`` (a
                workflow source as literal JSON text) and, where the service
                has them, ``connectors`` (each ``action``, ``description``,
                ``fields``, ``write`` and ``host``) and ``capabilities``
                (for example ``expressions``, ``revisions``, ``triggers``,
                ``foreach``, ``subflow``, ``on_error``, ``http_options``,
                ``connectors``).

        Raises:
            WorkflowsError: On any API failure.
        """
        return self._call("GET", "catalog")

    def validate(self, source: str) -> dict[str, Any]:
        """Compile a source without storing it. Needs ``workflow.set``.

        Args:
            source: The exact workflow source text.

        Returns:
            dict: ``sha256`` (the digest a policy must pin) and ``steps``.

        Raises:
            ValidationError: If the source is empty or too large.
            WorkflowsError: If the service refuses it (``bad_request``) or on
                any API failure.
        """
        return self._call("POST", "validate", {"source": _check_source(source)})

    def simulate(
        self,
        source: str,
        inputs: dict[str, Any] | None = None,
        mocks: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dry-run a source against mocked outputs. Needs ``workflow.set``.

        Nothing real happens: no action is sent, no secret is resolved, no
        wait sleeps and no run is stored. A step that would call a remote
        action uses its mock; a step with no mock blocks the simulation.

        Args:
            source: The exact workflow source text.
            inputs: The run inputs (default ``{}``).
            mocks: Step id -> the mocked output object of a remote action, or
                ``{"decision": "approve"|"deny"}`` for an approval step
                (default ``{}``).

        Returns:
            dict: ``state`` (one of :data:`SIMULATION_STATES`), ``sha256``,
                ``steps`` (each ``step``, ``use``, ``state`` and optional
                ``reason`` and ``output``) and ``issues`` (each ``path``,
                ``code``, ``message``). An invalid source answers
                ``state: invalid`` with its issues, not an error.

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure.
        """
        body: dict[str, Any] = {"source": _check_source(source)}
        if inputs is not None:
            body["inputs"] = _check_object("inputs", inputs)
            _check_inputs_size(inputs)
        if mocks is not None:
            body["mocks"] = _check_mocks(mocks)
        return self._call("POST", "simulate", body)

    def import_story(self, story: str) -> dict[str, Any]:
        """Convert an exported story (raw JSON text) to a draft workflow source. Needs ``workflow.set``.

        Returns a draft only: nothing is stored, published or run. A story
        with any semantics the service cannot carry over returns
        ``compatible: false`` and no source.

        Args:
            story: The story export, as the exact JSON text.

        Returns:
            dict: ``compatible``, and when it is true ``source`` (the draft
                workflow text) and ``sha256``; ``issues`` (each ``path``,
                ``code``, ``message``) in every case.

        Raises:
            ValidationError: If the story is empty or the request exceeds 1 MiB.
            WorkflowsError: On any API failure.
        """
        if not isinstance(story, str) or not story.strip():
            raise ValidationError("the story must be non-empty JSON text")
        return self._call("POST", "import/tines", {"story": story})

    # ------------------------------------------------------------------
    # Runs
    # ------------------------------------------------------------------

    def start_run(self, workflow: str, idempotency_key: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Start a run of a published workflow. Needs ``workflow.exec``.

        Sent once. If the answer is lost (timeout), call again with the same
        ``idempotency_key`` and inputs: the service returns the same run.
        The same key with other inputs or another workflow is a
        ``conflict``.

        Args:
            workflow: The workflow name.
            idempotency_key: The caller's own key for this start (required).
            inputs: The run inputs, every declared input (default ``{}``).

        Returns:
            dict: The receipt: ``run_id``, ``state`` and ``sha256``.

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure.
        """
        body: dict[str, Any] = {
            "workflow": check_name(workflow),
            "idempotency_key": _check_short("idempotency_key", idempotency_key),
        }
        if inputs is not None:
            body["inputs"] = _check_object("inputs", inputs)
            _check_inputs_size(inputs)
        return self._call("POST", "runs", body, write=True)

    def get_run(self, run_id: str) -> dict[str, Any]:
        """Read a run with its ordered events. Needs ``workflow.run.get``.

        Args:
            run_id: The run id.

        Returns:
            dict: ``run_id``, ``workflow``, ``sha256``, ``state``, ``step``,
                ``seq``, ``reason``, ``created``, ``due`` when set, a pending
                approval's ``approval_id``, ``next_action`` and, where the
                service has them, ``approvals_required`` and
                ``approvals_received``; a signal step's ``signal_id`` while it
                waits for an event; ``events``,
                and where the service has it ``trace``: one entry per step
                (``step``, ``use``, ``state`` and optional ``reason``,
                ``duration_ms`` and ``fields``, the names of the output
                fields). The trace carries no values.

        Raises:
            WorkflowsError: On any API failure.
        """
        return self._call("GET", f"runs/{_quote(_check_id('run_id', run_id), safe='')}")

    def list_runs(
        self,
        state: str | None = None,
        cursor: str | None = None,
        *,
        workflow: str | None = None,
        step: str | None = None,
    ) -> dict[str, Any]:
        """List runs, newest first, up to 50 per page. Needs ``workflow.run.get``.

        Args:
            state: Only runs in this state (``approval`` lists pending approvals).
            cursor: The ``cursor`` of the previous page.
            workflow: Only runs of this workflow.
            step: Only runs whose current step is this step id.

        Returns:
            dict: ``runs`` (each ``run_id``, ``state``, ``workflow``,
                ``created``) and ``cursor`` (empty on the last page).

        Raises:
            WorkflowsError: On any API failure.
        """
        body: dict[str, Any] = {}
        if state:
            body["state"] = _check_short("state", state)
        if cursor:
            body["cursor"] = _check_short("cursor", cursor)
        if workflow:
            body["workflow"] = check_name(workflow)
        if step:
            body["step"] = _check_short("step", step)
        return self._call("POST", "runs/search", body)

    def iter_runs(
        self, state: str | None = None, *, workflow: str | None = None, step: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Iterate over every run, following the cursor.

        Args:
            state: Only runs in this state.
            workflow: Only runs of this workflow.
            step: Only runs whose current step is this step id.

        Yields:
            dict: One run row per iteration.

        Raises:
            WorkflowsError: On any API failure, or if the service repeats a cursor.
        """
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            page = self.list_runs(state=state, cursor=cursor, workflow=workflow, step=step)
            yield from page.get("runs") or []
            cursor = page.get("cursor") or None
            if not cursor:
                return
            if cursor in seen:
                raise WorkflowsError("the service repeated a page cursor", status_code=None)
            seen.add(cursor)

    def replay_run(
        self, run_id: str, *, source: str | None = None,
    ) -> dict[str, Any]:
        """Replay a run offline. Needs ``workflow.run.get`` and ``workflow.set``.

        Shows the recorded path on the original plan. No private inputs are
        evaluated and no external actions run. Use simulate for custom mocks.

        Args:
            run_id: The run to replay.
            source: The exact approved bytes for a run without a source snapshot.

        Returns:
            dict: A simulation (as :meth:`simulate` returns), with the
                trace redacted.

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure, or if the answer's digest is
                not that of ``source``.
        """
        body: dict[str, Any] = {}
        if source is not None:
            body["source"] = _check_source(source)
        return self._call("POST", f"runs/{_quote(_check_id('run_id', run_id), safe='')}/replay", body)

    def decide(self, run_id: str, step: str, approval_id: str, decision: str) -> dict[str, Any]:
        """Approve or deny a run's pending approval. Needs ``workflow.approve`` and ``workflow.run.get``.

        Sent once. Approval ids are single use; read the run to see whether
        an uncertain decision was recorded.

        Args:
            run_id: The run id.
            step: The approval step's id.
            approval_id: The pending approval's id (from :meth:`get_run`).
            decision: ``approve`` or ``deny``.

        Returns:
            dict: The receipt: ``run_id``, ``state`` and ``sha256``.

        Raises:
            ValidationError: If an argument has the wrong shape.
            WorkflowsError: On any API failure.
        """
        if decision not in DECISIONS:
            raise ValidationError("decision must be approve or deny")
        body = {
            "step": _check_short("step", step),
            "approval_id": _check_id("approval_id", approval_id),
            "decision": decision,
        }
        return self._call("POST", f"runs/{_quote(_check_id('run_id', run_id), safe='')}/decision", body, write=True)

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Cancel a run. Needs ``workflow.cancel``.

        A write already dispatched cannot be recalled: a run cancelled during
        a write ends ``unknown``; reconcile it externally.

        Args:
            run_id: The run id.

        Returns:
            dict: The receipt: ``run_id``, ``state`` and ``sha256``.

        Raises:
            WorkflowsError: On any API failure.
        """
        return self._call("POST", f"runs/{_quote(_check_id('run_id', run_id), safe='')}/cancel", {}, write=True)

    # ------------------------------------------------------------------
    # Studio: recovery, signals, impact, operations, reviews, connections
    # ------------------------------------------------------------------

    def capabilities(self) -> list[str]:
        """List the studio features the service announces in its catalog. Needs ``workflow.set``.

        Returns:
            list: The catalog's ``capabilities`` strings (see
                :data:`CAPABILITIES`); empty when the service announces none.

        Raises:
            WorkflowsError: On any API failure.
        """
        caps = self.get_catalog().get("capabilities")
        if not isinstance(caps, list):
            return []
        return [c for c in caps if isinstance(c, str)]

    def recover_run(self, run_id: str, step: str, expected_seq: int | str) -> dict[str, Any]:
        """Resume a failed run from its failed step. Needs ``workflow.run.get``, ``workflow.exec`` and ``workflow.approve``.

        Only a failed read or transform step, under the same pinned policy, is
        recovered; a write, an unknown outcome or an expired run is refused.
        ``expected_seq`` fences the request: the run's ``seq`` from
        :meth:`get_run`, so a run that moved on since it was read is not
        touched. Sent once and never retried; counts against the run quota.

        Args:
            run_id: The run id.
            step: The failed step's id.
            expected_seq: The run's current ``seq`` (a positive integer).

        Returns:
            dict: The receipt: ``run_id``, ``state`` and ``sha256``.

        Raises:
            ValidationError: If an argument has the wrong shape.
            WorkflowsError: On any API failure, or if the outcome is unknown.
        """
        body = {"step": _check_short("step", step), "expected_seq": _check_seq(expected_seq)}
        return self._call("POST", f"runs/{_quote(_check_id('run_id', run_id), safe='')}/recover", body, write=True)

    def signal_run(self, run_id: str, step: str, signal_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """Deliver data to a run waiting on a signal step. Needs ``workflow.run.get`` and ``workflow.exec``.

        Only a ``signal`` step waiting for an event accepts it (:meth:`get_run`
        shows its ``signal_id``); a signal never fulfils an approval. ``data``
        becomes the step's output. Sent once and never retried; counts
        against the run quota.

        Args:
            run_id: The run id.
            step: The signal step's id.
            signal_id: The id the run is waiting on (from :meth:`get_run`).
            data: The object to deliver.

        Returns:
            dict: The receipt: ``run_id``, ``state`` and ``sha256``.

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure, or if the outcome is unknown.
        """
        body = {
            "step": _check_short("step", step),
            "signal_id": _check_id("signal_id", signal_id),
            "data": _check_object("data", data),
        }
        return self._call("POST", f"runs/{_quote(_check_id('run_id', run_id), safe='')}/signal", body, write=True)

    def impact(
        self,
        source: str,
        samples: list[dict[str, Any]] | dict[str, dict[str, Any]],
        mocks: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Simulate a source against up to 32 sample inputs at once. Needs ``workflow.set``.

        Side-effect free like :meth:`simulate`: no action runs, nothing is
        written and no external service is called. It is costly, so it counts
        against the run quota and is sent once. The answer holds counts and
        states only, never inputs, mocks, arguments or outputs; each result's
        ``id`` is the sample's index.

        Args:
            source: The exact workflow source text.
            samples: 1 to :data:`MAX_IMPACT_SAMPLES` input objects: a list
                (indexed from 0), or a dict keyed ``"0"`` to ``"31"``.
            mocks: As for :meth:`simulate`, shared by every sample.

        Returns:
            dict: ``sha256``, ``total``, ``states`` (state -> count),
                ``steps`` (each ``step``, ``use``, ``visited``, ``skipped``,
                ``blocked`` and, for a branch, ``branches`` ``{yes, no}``) and
                ``results`` (each ``id``, ``state`` and optional ``reason``
                and ``step``).

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure, or if the answer's digest is
                not that of ``source`` or names a sample that was not sent.
        """
        body: dict[str, Any] = {"source": _check_source(source), "samples": _check_samples(samples)}
        if mocks is not None:
            body["mocks"] = _check_mocks(mocks)
        result = self._call("POST", "impact", body, once=True)
        results = result.get("results")
        if not isinstance(results, list) or any(
                not isinstance(r, dict) or r.get("id") not in body["samples"] for r in results):
            raise WorkflowsError("The impact answer names a sample that was not sent", status_code=200)
        return result

    def operations(self, workflow: str | None = None, window: str | None = None) -> dict[str, Any]:
        """Count recent runs by workflow and state. Needs ``workflow.run.get``.

        At most the 5000 most recent runs are counted: ``partial`` is true
        when the window holds more. No run payload is returned.

        Args:
            workflow: Only this workflow.
            window: One of :data:`OPERATIONS_WINDOWS` (the service's default
                is ``24h``).

        Returns:
            dict: ``window``, ``as_of``, ``partial``, ``total``, ``states``
                (state -> count) and ``workflows`` (each ``workflow``,
                ``total``, ``states``, ``last_run`` and optional ``p50_ms``
                and ``p95_ms``).

        Raises:
            ValidationError: If an argument has the wrong shape.
            WorkflowsError: On any API failure.
        """
        body: dict[str, Any] = {}
        if workflow is not None:
            body["workflow"] = check_name(workflow)
        if window is not None:
            if window not in OPERATIONS_WINDOWS:
                raise ValidationError(f"window must be one of {', '.join(OPERATIONS_WINDOWS)}")
            body["window"] = window
        return self._call("POST", "operations", body)

    def list_reviews(self, workflow: str, sha256: str) -> dict[str, Any]:
        """Read the review discussion of one revision. Needs ``workflow.get``.

        Args:
            workflow: The workflow name.
            sha256: The revision's digest.

        Returns:
            dict: ``events`` (each ``id``, ``at``, ``actor``, ``action`` and
                optional ``message`` and ``thread``), oldest first, and
                ``partial``.

        Raises:
            ValidationError: If an argument has the wrong shape.
            WorkflowsError: On any API failure.
        """
        return self._call("POST", "reviews/search", _review_ref(workflow, sha256))

    def add_review(
        self, workflow: str, sha256: str, action: str, *, message: str | None = None, thread: str | None = None,
    ) -> dict[str, Any]:
        """Request, comment on, resolve or withdraw a revision's review. Needs ``workflow.get`` and ``workflow.set``.

        Discussion only: a review never changes a workflow or a policy. Never
        put a secret in a comment. Sent once and never retried.

        Args:
            workflow: The workflow name.
            sha256: The revision's digest.
            action: One of :data:`REVIEW_ACTIONS`.
            message: The comment (at most :data:`MAX_REVIEW_MESSAGE_BYTES`
                UTF-8 bytes; newlines and tabs allowed).
            thread: The id of the entry this one answers or resolves.

        Returns:
            dict: The discussion after the write, as :meth:`list_reviews`.

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure, or if the outcome is unknown.
        """
        if action not in REVIEW_ACTIONS:
            raise ValidationError(f"action must be one of {', '.join(REVIEW_ACTIONS)}")
        body = {**_review_ref(workflow, sha256), "action": action}
        if message is not None:
            body["message"] = _check_message(message)
        if thread is not None:
            body["thread"] = _check_id("thread", thread)
        return self._call("POST", "reviews", body, write=True)

    def decide_review(self, workflow: str, sha256: str, decision: str, *, message: str | None = None) -> dict[str, Any]:
        """Approve a revision or ask for changes. Needs ``workflow.get`` and ``workflow_policy.set``.

        Records the decision only: it never writes the policy, so the
        revision runs only once a policy writer pins it. The service refuses
        an approval by the review's requester. Sent once and never retried.

        Args:
            workflow: The workflow name.
            sha256: The revision's digest.
            decision: One of :data:`REVIEW_DECISIONS`.
            message: An optional comment (as for :meth:`add_review`).

        Returns:
            dict: The discussion after the write, as :meth:`list_reviews`.

        Raises:
            ValidationError: If an argument has the wrong shape or size.
            WorkflowsError: On any API failure, or if the outcome is unknown.
        """
        if decision not in REVIEW_DECISIONS:
            raise ValidationError(f"decision must be one of {', '.join(REVIEW_DECISIONS)}")
        body = {**_review_ref(workflow, sha256), "decision": decision}
        if message is not None:
            body["message"] = _check_message(message)
        return self._call("POST", "reviews/decide", body, write=True)

    def check_connection(self, workflow: str, connection: str, action: str) -> dict[str, Any]:
        """Run a provider's fixed read-only check through a connection the approved policy grants.

        Needs ``workflow_policy.get``, ``workflow_policy.set`` and
        ``secret.get``. No URL, header or credential can be supplied and none
        is returned: only the outcome. Counts against the run quota and is
        sent once.

        Args:
            workflow: The workflow name.
            connection: The connection's name in the policy.
            action: The connector action whose provider is checked.

        Returns:
            dict: ``status``: one of :data:`CONNECTION_CHECK_STATUSES`.

        Raises:
            ValidationError: If an argument has the wrong shape.
            WorkflowsError: On any API failure.
        """
        body = {
            "workflow": check_name(workflow),
            "connection": _check_short("connection", connection),
            "action": _check_short("action", action),
        }
        result = self._call("POST", "connections/check", body, once=True)
        if not isinstance(result.get("status"), str) or not result["status"]:
            raise WorkflowsError("Missing connection check status", status_code=200)
        return {"status": result["status"]}

    # ------------------------------------------------------------------
    # Hive records: the source (workflow) and the policy (workflow_policy)
    # ------------------------------------------------------------------

    def _mutate_record(self, verb: str, path: str, **kwargs: Any) -> dict[str, Any]:
        # A retry could overwrite or delete a record created after the first attempt.
        try:
            return self._org.client.request(
                verb, path, retry_gateway_timeout=False, retry_quota_errors=False,
                redact_body=True, **kwargs,
            )
        except (LimaCharlieError, OSError, HTTPException) as exc:
            status = exc.status_code if isinstance(exc, LimaCharlieError) else None
            if isinstance(exc, LimaCharlieError) and (status is None or (status != 408 and status < 500)):
                raise
            raise WorkflowsError(
                "The workflow record write outcome is unknown",
                status_code=status,
                suggestion="Read the record and check its etag before trying again.",
            ) from exc

    def _hive_delete(self, hive: str, name: str) -> dict[str, Any]:
        return self._mutate_record(
            "DELETE", f"hive/{hive}/{_quote(self.oid, safe='')}/{check_name(name)}",
        )

    def _hive_write(self, hive: str, name: str, data: dict[str, Any], etag: str) -> dict[str, Any]:
        """Write one record's data, fenced by ``etag``, sent once (no replay after a timeout).

        No metadata is sent: an existing record keeps its own, and a new one
        gets the hive's default (both workflow hives create records enabled),
        so a write needs only the hive's ``.set`` permission.
        """
        req: dict[str, Any] = {"etag": etag, "data": json.dumps(data)}
        return self._mutate_record(
            "POST", f"hive/{hive}/{_quote(self.oid, safe='')}/{_quote(name, safe='')}/data", params=req,
        )

    @staticmethod
    def _meta(record: HiveRecord) -> dict[str, Any]:
        return {
            "enabled": record.enabled,
            "etag": record.etag,
            "last_author": record.last_author,
            "last_modified": record.last_modified,
        }

    @_source_errors
    def list_workflows(self) -> list[dict[str, Any]]:
        """List the org's workflow sources with their digests. Needs ``workflow.get``.

        Returns:
            list: One entry per record: ``name``, ``sha256``, ``bytes``,
                ``revisions`` (the digests of the earlier sources kept,
                newest first), ``enabled``, ``etag``, ``last_author``,
                ``last_modified``.

        Raises:
            WorkflowsError: On any API failure.
        """
        out = []
        for name, record in sorted(Hive(self._org, WORKFLOW_HIVE).list().items()):
            source = (record.data or {}).get("source")
            entry: dict[str, Any] = {"name": name}
            if isinstance(source, str):
                entry["sha256"] = source_sha256(source)
                entry["bytes"] = len(source_sha256_bytes(source))
            revisions = (record.data or {}).get("revisions")
            if isinstance(revisions, list):
                entry["revisions"] = [source_sha256(r) for r in revisions if isinstance(r, str)]
            entry.update(self._meta(record))
            out.append(entry)
        return out

    @_source_errors
    def get_workflow(self, name: str) -> dict[str, Any]:
        """Read a workflow source record exactly as stored. Needs ``workflow.get``.

        Args:
            name: The workflow name.

        Returns:
            dict: ``name``, ``source`` (the exact text), ``sha256`` (its
                digest, computed here), ``revisions`` (the earlier sources
                kept, newest first, each ``sha256``, ``bytes`` and the exact
                ``source``), ``enabled``, ``etag``, ``last_author`` and
                ``last_modified``.

        Raises:
            WorkflowsError: On any API failure.
        """
        record = Hive(self._org, WORKFLOW_HIVE).get(check_name(name))
        source = (record.data or {}).get("source")
        if not isinstance(source, str):
            raise WorkflowsError(f"workflow {name!r} has no source text", status_code=None)
        revisions = [
            {"sha256": source_sha256(r), "bytes": len(source_sha256_bytes(r)), "source": r}
            for r in source_revisions(record.data)
        ]
        return {
            "name": name, "source": source, "sha256": source_sha256(source),
            "revisions": revisions, **self._meta(record),
        }

    @_source_errors
    def get_revision(self, name: str, sha256: str) -> dict[str, Any]:
        """Read one source a workflow record holds, by its digest. Needs ``workflow.get``.

        Args:
            name: The workflow name.
            sha256: The digest of the source (the current one or an earlier one).

        Returns:
            dict: ``name``, ``sha256``, ``bytes``, ``source`` (the exact
                text), ``current`` (True when it is the record's source) and
                ``etag``.

        Raises:
            ValidationError: If the digest is malformed.
            WorkflowsError: If the record holds no source with that digest,
                or on any API failure.
        """
        _check_sha(sha256)
        record = self.get_workflow(name)
        texts = [(record["source"], True)] + [(r["source"], False) for r in record["revisions"]]
        for text, current in texts:
            if source_sha256(text) == sha256:
                return {
                    "name": name, "sha256": sha256, "bytes": len(source_sha256_bytes(text)),
                    "source": text, "current": current, "etag": record["etag"],
                }
        raise WorkflowsError(f"workflow {name!r} holds no source with digest {sha256}", status_code=404)

    @_source_errors
    def save_workflow(
        self,
        name: str,
        source: str,
        *,
        etag: str | None = None,
        keep_revisions: bool = True,
        approved_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Create a workflow source, or replace it at a known revision. Needs ``workflow.set``.

        The text is stored exactly as given (no reformatting), so its digest
        is :func:`source_sha256` of the same text. Saving never writes the
        policy: a new or changed source runs only once a policy writer pins
        its digest. Existing runs keep the definition they compiled.

        On a replace, the record's current source and its earlier sources are
        kept in ``revisions`` (see :func:`plan_revisions`), so the approved
        source keeps running until the new digest is pinned. When an earlier
        source has to be dropped (more than :data:`MAX_REVISIONS`, or over
        :data:`MAX_RECORD_SOURCE_BYTES`), the approved digest is read from
        the policy (``workflow_policy.get``) or taken from
        ``approved_sha256``, and that source is never dropped.

        Args:
            name: The workflow name (a slug).
            source: The exact source text.
            etag: The revision to replace (from :meth:`get_workflow`). Omit to
                create: the write is refused if the record exists.
            keep_revisions: False writes the source alone and drops every
                earlier source; refused while the policy approves one of them,
                since the workflow would stop starting.
            approved_sha256: The digest the policy approves, when the caller
                knows it and cannot read the policy.

        Returns:
            dict: ``name``, ``sha256`` and ``bytes`` of what was written,
                ``created`` (True when no etag was given), ``revisions`` (the
                digests kept, newest first) and ``dropped`` (the digests no
                longer kept).

        Raises:
            ValidationError: If the name, source or etag is invalid.
            WorkflowsError: If the record exists (create), the etag is stale,
                the approved source would be dropped, the Hive refuses the
                source, or on any API failure.
        """
        check_name(name)
        _check_source(source)
        if etag is not None and not etag:
            raise ValidationError("etag must not be empty")
        if approved_sha256 is not None:
            _check_sha(approved_sha256)
        if etag is None:
            self._hive_write(WORKFLOW_HIVE, name, {"source": source}, _CREATE_ONLY_ETAG)
            return {**_saved(name, source, []), "created": True, "dropped": []}
        record = Hive(self._org, WORKFLOW_HIVE).get(name)
        if etag != record.etag:
            raise WorkflowsError(
                f"the workflow {name!r} changed since revision {etag}; read it again", status_code=409,
                suggestion="Read the record again and repeat with its etag.")
        data = record.data or {}
        current = data.get("source")
        previous = ([current] if isinstance(current, str) and current else []) + source_revisions(data)
        kept, dropped = self._plan(name, source, previous, keep_revisions, approved_sha256)
        payload: dict[str, Any] = {"source": source}
        if kept:
            payload["revisions"] = kept
        self._hive_write(WORKFLOW_HIVE, name, payload, etag)
        return {**_saved(name, source, kept), "created": False, "dropped": dropped}

    def _plan(self, name: str, source: str, previous: list[str], keep_revisions: bool,
              approved_sha256: str | None) -> tuple[list[str], list[str]]:
        """Plan the revisions to keep, reading the approved digest only when something would be dropped."""
        if keep_revisions:
            kept, dropped = plan_revisions(source, previous, approved_sha256=approved_sha256)
            if not dropped or approved_sha256 is not None:
                return kept, dropped
        else:
            new_sha = source_sha256(source)
            dropped = [d for d in dict.fromkeys(source_sha256(p) for p in previous) if d != new_sha]
            kept = []
            if not dropped:
                return kept, dropped
        approved = approved_sha256 if approved_sha256 is not None else self._approved_sha256(name)
        if keep_revisions:
            return plan_revisions(source, previous, approved_sha256=approved)
        if approved in dropped:
            raise WorkflowsError(
                f"saving without revisions would drop the approved source {approved}: the workflow "
                "would stop starting", status_code=409,
                suggestion="Keep revisions, or pin the new digest first.")
        return kept, dropped

    def _approved_sha256(self, name: str) -> str | None:
        """Read the digest the policy approves (None when there is no policy)."""
        try:
            record = Hive(self._org, POLICY_HIVE).get(name)
        except LimaCharlieError as exc:
            if is_record_not_found(exc):
                return None
            if is_permission_denied(exc):
                raise WorkflowsError(
                    "saving would drop an earlier source, and the policy that says which source is "
                    "approved cannot be read", status_code=403, exit_code=2,
                    suggestion="Grant workflow_policy.get, or pass the approved digest "
                               "(--approved-sha256 / approved_sha256).") from exc
            raise
        sha = (record.data or {}).get("sha256")
        return sha if isinstance(sha, str) and sha else None

    @_source_errors
    def rollback_workflow(self, name: str, sha256: str, *, etag: str | None = None,
                          approved_sha256: str | None = None) -> dict[str, Any]:
        """Restore an earlier source as the workflow's draft. Needs ``workflow.get`` and ``workflow.set``.

        The earlier source becomes the record's ``source`` byte for byte and
        the current one moves into ``revisions``. The policy is not changed:
        if the restored digest is not the approved one, a policy writer must
        review it and pin it (:meth:`pin_policy`) before it runs.

        Args:
            name: The workflow name.
            sha256: The digest of the earlier source to restore.
            etag: The record revision the caller reviewed; refused if stale.
            approved_sha256: As for :meth:`save_workflow`.

        Returns:
            dict: As :meth:`save_workflow`, plus ``previous_sha256`` (the
                digest that was the source).

        Raises:
            ValidationError: If the digest or etag is malformed.
            WorkflowsError: If the record holds no such source, the etag is
                stale, or on any API failure.
        """
        _check_sha(sha256)
        if etag is not None and not etag:
            raise ValidationError("etag must not be empty")
        record = self.get_workflow(name)
        if etag is not None and etag != record["etag"]:
            raise WorkflowsError(
                f"the workflow {name!r} changed since revision {etag}; read it again", status_code=409,
                suggestion="Read the record again and repeat with its etag.")
        if record["sha256"] == sha256:
            raise WorkflowsError(f"{sha256} is already the source of workflow {name!r}", status_code=409,
                                 suggestion="Nothing to restore.")
        restored = next((r["source"] for r in record["revisions"] if r["sha256"] == sha256), None)
        if restored is None:
            raise WorkflowsError(f"workflow {name!r} holds no source with digest {sha256}", status_code=404,
                                 suggestion="List the kept digests with `workflow revisions`.")
        # save_workflow re-reads the record and refuses the write if it moved past this etag.
        out = self.save_workflow(name, restored, etag=record["etag"], approved_sha256=approved_sha256)
        out["previous_sha256"] = record["sha256"]
        return out

    @_source_errors
    def delete_workflow(self, name: str) -> dict[str, Any]:
        """Delete a workflow source. Needs ``workflow.del``. The policy record is left as is.

        Args:
            name: The workflow name.

        Returns:
            dict: The Hive's answer.

        Raises:
            WorkflowsError: On any API failure.
        """
        return self._hive_delete(WORKFLOW_HIVE, name)

    @_policy_errors
    def list_policies(self) -> list[dict[str, Any]]:
        """List the org's workflow policies. Needs ``workflow_policy.get``.

        Returns:
            list: One entry per record: ``name``, ``policy`` (the record
                data), ``enabled``, ``etag``, ``last_author``, ``last_modified``.

        Raises:
            WorkflowsError: On any API failure.
        """
        return [
            {"name": name, "policy": record.data or {}, **self._meta(record)}
            for name, record in sorted(Hive(self._org, POLICY_HIVE).list().items())
        ]

    @_policy_errors
    def get_policy(self, name: str) -> dict[str, Any]:
        """Read a workflow's policy. Needs ``workflow_policy.get``.

        Args:
            name: The workflow name.

        Returns:
            dict: ``name``, ``policy`` (the record data), ``enabled``,
                ``etag``, ``last_author`` and ``last_modified``.

        Raises:
            WorkflowsError: On any API failure.
        """
        record = Hive(self._org, POLICY_HIVE).get(check_name(name))
        return {"name": name, "policy": record.data or {}, **self._meta(record)}

    @_policy_errors
    def set_policy(self, name: str, policy: dict[str, Any], *, etag: str | None = None) -> dict[str, Any]:
        """Create a workflow's policy, or replace it whole at a known revision. Needs ``workflow_policy.set``.

        The record is replaced, not merged: a field left out is denied. Build
        ``policy`` with :func:`build_policy`.

        Args:
            name: The workflow name.
            policy: The record data (``sha256`` required).
            etag: The revision to replace (from :meth:`get_policy`). Omit to
                create: the write is refused if the record exists.

        Returns:
            dict: ``name``, ``policy`` (what was written) and ``created``.

        Raises:
            ValidationError: If the name, policy or etag is invalid.
            WorkflowsError: If the record exists (create), the etag is stale,
                the Hive refuses the policy, or on any API failure.
        """
        check_name(name)
        if not isinstance(policy, dict):
            raise ValidationError("policy must be a dict")
        unknown = sorted(set(policy) - set(_POLICY_FIELDS))
        if unknown:
            raise ValidationError(f"unknown policy field(s): {', '.join(unknown)}")
        data = build_policy(
            policy.get("sha256"),  # type: ignore[arg-type]
            allow_manual=policy.get("allow_manual", False),
            dr_rules=policy.get("dr_rules"),
            identity=policy.get("identity"),
            http_hosts=policy.get("http_hosts"),
            extensions=policy.get("extensions"),
            connections=policy.get("connections"),
            webhook_secret=policy.get("webhook_secret"),
            allow_schedule=policy.get("allow_schedule", False),
            allow_subflow=policy.get("allow_subflow", False),
        )
        if etag is not None and not etag:
            raise ValidationError("etag must not be empty")
        self._hive_write(POLICY_HIVE, name, data, etag if etag is not None else _CREATE_ONLY_ETAG)
        return {"name": name, "policy": data, "created": etag is None}

    @_policy_errors
    def pin_policy(self, name: str, sha256: str, *, etag: str | None = None) -> dict[str, Any]:
        """Change only the digest an existing policy approves. Needs ``workflow_policy.get`` and ``.set``.

        Everything else in the policy is kept. The write is fenced by the
        revision read here (or by ``etag`` when given, which must be the
        current one), so a concurrent policy change is never overwritten.

        Args:
            name: The workflow name.
            sha256: The digest of the exact source to approve.
            etag: The revision the caller reviewed; refused if it is stale.

        Returns:
            dict: ``name``, ``policy`` (what was written) and ``previous_sha256``.

        Raises:
            ValidationError: If the digest or etag is invalid.
            WorkflowsError: If there is no policy, the etag is stale, or on
                any API failure.
        """
        check_name(name)
        _check_sha(sha256)
        if etag is not None and not etag:
            raise ValidationError("etag must not be empty")
        record = Hive(self._org, POLICY_HIVE).get(name)
        current = dict(record.data or {})
        if etag is not None and etag != record.etag:
            raise WorkflowsError(
                f"the policy {name!r} changed since revision {etag}; read it again", status_code=409, exit_code=1)
        previous = current.get("sha256")
        current["sha256"] = sha256
        self._hive_write(POLICY_HIVE, name, current, record.etag or _CREATE_ONLY_ETAG)
        return {"name": name, "policy": current, "previous_sha256": previous}

    @_policy_errors
    def delete_policy(self, name: str) -> dict[str, Any]:
        """Delete a workflow's policy. Needs ``workflow_policy.del``. The workflow then cannot start.

        Args:
            name: The workflow name.

        Returns:
            dict: The Hive's answer.

        Raises:
            WorkflowsError: On any API failure.
        """
        return self._hive_delete(POLICY_HIVE, name)


def _check_inputs_size(inputs: dict[str, Any]) -> None:
    size = len(_encode(inputs))
    if size > MAX_INPUTS_BYTES:
        raise ValidationError(f"inputs are {size} bytes; the limit is {MAX_INPUTS_BYTES}")


def _check_sha(sha256: Any) -> str:
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise ValidationError("sha256 must be 64 lowercase hex characters (the digest of the exact source)")
    return sha256


def _check_seq(value: Any) -> str:
    """Check a run's sequence version: a positive int64, sent as decimal text."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValidationError("expected_seq must be the run's seq: a positive integer")
    text = str(value)
    if not _SEQ_RE.fullmatch(text) or int(text) > (1 << 63) - 1:
        raise ValidationError("expected_seq must be the run's seq: a positive integer")
    return text


def _check_samples(samples: Any) -> dict[str, dict[str, Any]]:
    """Key impact samples ``"0"``..``"31"``: a list is indexed in order."""
    if isinstance(samples, (list, tuple)):
        samples = {str(i): s for i, s in enumerate(samples)}
    if not isinstance(samples, dict):
        raise ValidationError("samples must be a list of input objects, or a dict keyed \"0\" to \"31\"")
    if not 1 <= len(samples) <= MAX_IMPACT_SAMPLES:
        raise ValidationError(f"samples holds {len(samples)}; give 1 to {MAX_IMPACT_SAMPLES}")
    for key, value in samples.items():
        if not isinstance(key, str) or not _SAMPLE_KEY_RE.fullmatch(key):
            raise ValidationError("sample keys must be indexes from \"0\" to \"31\"")
        if not isinstance(value, dict):
            raise ValidationError(f"sample {key} must be a JSON object (the run inputs)")
        _check_inputs_size(value)
    return dict(samples)


def _review_ref(workflow: str, sha256: str) -> dict[str, Any]:
    return {"workflow": check_name(workflow), "sha256": _check_sha(sha256)}


def _check_message(message: Any) -> str:
    if not isinstance(message, str) or not message.strip():
        raise ValidationError("message must be a non-empty string")
    try:
        size = len(message.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValidationError("message is not valid UTF-8") from exc
    if size > MAX_REVIEW_MESSAGE_BYTES:
        raise ValidationError(f"message is {size} bytes; the limit is {MAX_REVIEW_MESSAGE_BYTES} UTF-8 bytes")
    if any(unicodedata.category(c) in ("Cc", "Cf") and c not in "\n\t" for c in message):
        raise ValidationError("message must not contain control or format characters other than newlines and tabs")
    return message


def _check_reviews(result: Any, *, write: bool) -> dict[str, Any]:
    if (not isinstance(result, dict) or not isinstance(result.get("events"), list)
            or not isinstance(result.get("partial"), bool)):
        if write:
            raise _unknown_outcome("reviews")
        raise WorkflowsError("Invalid review discussion", status_code=200)
    return result


def _saved(name: str, source: str, kept: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "sha256": source_sha256(source),
        "bytes": len(source_sha256_bytes(source)),
        "revisions": [source_sha256(r) for r in kept],
    }


def send_webhook(
    oid: str,
    workflow: str,
    body: bytes,
    secret: str | bytes,
    delivery_id: str,
    *,
    timestamp: int | None = None,
    api_root: str | None = None,
    timeout: float = 30,
) -> dict[str, Any]:
    """Send a signed webhook that starts a workflow run.

    The request carries no LimaCharlie credential: the signature is the only
    proof. It is sent once and never retried; repeat it with the same
    ``delivery_id`` to learn the outcome of an uncertain delivery. The body
    is never logged.

    Args:
        oid: The organization ID.
        workflow: The workflow slug (its source must declare
            ``triggers.webhook`` and its policy a ``webhook_secret``).
        body: The exact request body: the run inputs as a JSON object.
        secret: The webhook secret's raw content.
        delivery_id: The sender's id for this delivery.
        timestamp: Unix seconds (default: now).
        api_root: The API root (default: the client's ``LC_API_URL``).
        timeout: Seconds to wait for the answer.

    Returns:
        dict: The run receipt: ``run_id``, ``state`` and ``sha256``.

    Raises:
        ValidationError: If an argument has the wrong shape or size.
        WorkflowsError: If the service refuses the webhook, or the outcome
            is unknown.
    """
    from urllib.error import HTTPError
    from urllib.parse import urlsplit
    from urllib.request import Request, HTTPRedirectHandler, build_opener

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    from ..client import API_VERSION, ROOT_URL

    headers = webhook_headers(secret, oid, workflow, delivery_id, body, timestamp=timestamp)
    root = (api_root or ROOT_URL).rstrip("/")
    url = f"{root}/{API_VERSION}/workflows/{_quote(oid, safe='')}/hooks/{_quote(workflow, safe='')}"
    try:
        target = urlsplit(root)
        local = target.scheme == "http" and target.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not target.hostname or target.username is not None or target.query or target.fragment
                or "?" in root or "#" in root or (target.scheme != "https" and not local)):
            raise ValueError
    except ValueError:
        raise ValidationError("the webhook is sent over https only")
    request = Request(url, data=bytes(body), headers=headers, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as answer:  # noqa: S310 - https enforced above
            raw = answer.read(65537)
    except HTTPError as exc:
        try:
            parsed = json.loads(exc.read(65537).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, OSError):
            parsed = None
        error = parsed.get("error") if isinstance(parsed, dict) else None
        code = error if isinstance(error, str) and error in ERROR_CODES else None
        uncertain = exc.code == 408 or exc.code >= 500
        raise WorkflowsError(
            f"{code}: {_MEANINGS[code]}" if code else f"the webhook was refused (HTTP {exc.code})",
            status_code=exc.code,
            response_body={"error": code} if code else None,
            suggestion=("The run may or may not have started. Send it again with the same delivery id."
                        if uncertain else ""),
        ) from exc
    except (OSError, HTTPException) as exc:
        raise WorkflowsError(
            "The webhook outcome is unknown", status_code=None,
            suggestion="Send it again with the same delivery id.") from exc
    try:
        result = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise WorkflowsError("The webhook outcome is unknown", status_code=200,
                             suggestion="Send it again with the same delivery id.") from exc
    run_id = result.get("run_id") if isinstance(result, dict) else None
    if not isinstance(run_id, str) or not _ID_RE.fullmatch(run_id) or run_id in (".", "..") \
            or not isinstance(result.get("state"), str) or not result["state"]:
        raise WorkflowsError("The webhook outcome is unknown", status_code=200,
                             suggestion="Send it again with the same delivery id.")
    return result
