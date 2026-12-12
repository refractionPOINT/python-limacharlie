"""Workflows SDK for LimaCharlie v2 (experimental).

Wraps the ``/workflows/{oid}/...`` REST routes the API gateway serves for the
regional Workflows service, and the two Hive types a workflow is made of:

- ``workflow``: one record per workflow, named by its slug, whose data is
  ``{"source": "<the definition as JSON text>"}``. The text is stored byte for
  byte, because the policy pins it by its SHA-256.
- ``workflow_policy``: one record per workflow, under the same slug: the
  digest of the source it approves (``sha256``) and what that workflow may do
  (``allow_manual``, ``dr_rules``, ``identity``, ``http_hosts``,
  ``extensions``). Everything absent is denied.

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
- ``workflow.approve`` + ``workflow.run.get``: decide a pending approval.
- ``workflow.cancel``: cancel a run.

Retries: reads (catalog, validate, simulate, story import, run reads) may be
re-sent. Writes (start, decide, cancel, record writes) are sent once: a
gateway timeout or a rate-limit answer is raised to the caller, never retried
silently. A start carries the caller's own idempotency key, so the caller can
repeat an uncertain start with the same key and get the same run.

Workflow sources, inputs, mocks and stories may hold secrets: request bodies
are kept out of the debug output.
"""

from __future__ import annotations

import functools
import hashlib
from http.client import HTTPException
import json
import re
import unicodedata
from typing import Any, Iterator, TYPE_CHECKING
from urllib.parse import quote as _quote

from ..errors import ApiError, LimaCharlieError, ValidationError
from .hive import Hive, HiveRecord, is_permission_denied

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

#: The service's refusal codes (the ``error`` of a refused call).
ERROR_CODES = ("bad_request", "forbidden", "not_found", "conflict", "unavailable")

# The gateway's id shape (run ids, approval ids).
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

# Sent as the etag of a write that must create a record: the hive refuses the
# write when a record exists (no stored etag matches it), so a record created
# between a check and the write is never overwritten.
_CREATE_ONLY_ETAG = "create-only: the record must not exist"

_POLICY_LIST_FIELDS = ("dr_rules", "http_hosts", "extensions")
_POLICY_FIELDS = ("sha256", "allow_manual", "identity") + _POLICY_LIST_FIELDS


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
    "workflow.cancel (cancel). An API key also needs a key id."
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
    "workflow_policy.set, deleting workflow_policy.del. Binding an identity also needs access to that secret."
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
    return "Read the run before acting again."


def _unknown_outcome(path: str) -> WorkflowsError:
    return WorkflowsError(
        "The workflow write outcome is unknown",
        status_code=None,
        suggestion=_run_recovery(path),
    )


def _verify_digest(result: dict[str, Any], source: Any) -> None:
    if not isinstance(source, str) or not source or result.get("sha256") != source_sha256(source):
        raise WorkflowsError("The response does not match the workflow source digest", status_code=200)


def _wrap_error(exc: LimaCharlieError, write: bool, path: str) -> LimaCharlieError:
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


def build_policy(
    sha256: str,
    *,
    allow_manual: bool = False,
    dr_rules: list[str] | None = None,
    identity: str | None = None,
    http_hosts: list[str] | None = None,
    extensions: list[str] | None = None,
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
        if not isinstance(identity, str) or not re.fullmatch(r"hive://secret/[^/\s]+", identity):
            raise ValidationError("identity must be hive://secret/<name>")
        data["identity"] = identity
    for field, values in (("dr_rules", dr_rules), ("http_hosts", http_hosts), ("extensions", extensions)):
        items = _string_list(field, values)
        if items:
            data[field] = items
    return data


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

    def _call(self, verb: str, path: str, body: dict[str, Any] | None = None, *, write: bool = False) -> Any:
        """Make one gateway call.

        A write is sent once: a 504 or 429 is raised, never replayed (the
        service may already have applied it). Bodies are never echoed in the
        debug output, since they may hold secrets.
        """
        kwargs: dict[str, Any] = {}
        if body is not None:
            kwargs["raw_body"] = _encode(body)
            kwargs["content_type"] = "application/json"
            kwargs["redact_body"] = True
        if write:
            kwargs["retry_gateway_timeout"] = False
            kwargs["retry_quota_errors"] = False
        try:
            result = self._org.client.request(verb, f"workflows/{_quote(self.oid, safe='')}/{path}", **kwargs)
        except LimaCharlieError as exc:
            wrapped = _wrap_error(exc, write, path)
            if wrapped is exc:
                raise
            raise wrapped from exc
        except (OSError, HTTPException) as exc:
            if write:
                raise _unknown_outcome(path) from exc
            raise WorkflowsError("No answer from the workflow service", status_code=None) from exc

        if write:
            run_id = result.get("run_id") if isinstance(result, dict) else None
            if (not isinstance(run_id, str) or run_id in (".", "..") or not _ID_RE.fullmatch(run_id)
                    or not isinstance(result.get("state"), str) or not result["state"]
                    or (path != "runs" and path.split("/")[1] != _quote(run_id, safe=""))):
                raise _unknown_outcome(path)
        if not isinstance(result, dict):
            raise WorkflowsError("Invalid workflow response", status_code=200)
        if path in ("validate", "simulate") and body is not None:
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
                ``source_bytes``, ``inputs_bytes``) and ``example`` (a
                workflow source as literal JSON text).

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
                approval's ``approval_id`` and ``next_action``, and ``events``.

        Raises:
            WorkflowsError: On any API failure.
        """
        return self._call("GET", f"runs/{_quote(_check_id('run_id', run_id), safe='')}")

    def list_runs(self, state: str | None = None, cursor: str | None = None) -> dict[str, Any]:
        """List runs, newest first, up to 50 per page. Needs ``workflow.run.get``.

        Args:
            state: Only runs in this state (``approval`` lists pending approvals).
            cursor: The ``cursor`` of the previous page.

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
        return self._call("POST", "runs/search", body)

    def iter_runs(self, state: str | None = None) -> Iterator[dict[str, Any]]:
        """Iterate over every run, following the cursor.

        Args:
            state: Only runs in this state.

        Yields:
            dict: One run row per iteration.

        Raises:
            WorkflowsError: On any API failure, or if the service repeats a cursor.
        """
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            page = self.list_runs(state=state, cursor=cursor)
            yield from page.get("runs") or []
            cursor = page.get("cursor") or None
            if not cursor:
                return
            if cursor in seen:
                raise WorkflowsError("the service repeated a page cursor", status_code=None)
            seen.add(cursor)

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
                ``enabled``, ``etag``, ``last_author``, ``last_modified``.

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
                digest, computed here), ``enabled``, ``etag``,
                ``last_author`` and ``last_modified``.

        Raises:
            WorkflowsError: On any API failure.
        """
        record = Hive(self._org, WORKFLOW_HIVE).get(check_name(name))
        source = (record.data or {}).get("source")
        if not isinstance(source, str):
            raise WorkflowsError(f"workflow {name!r} has no source text", status_code=None)
        return {"name": name, "source": source, "sha256": source_sha256(source), **self._meta(record)}

    @_source_errors
    def save_workflow(self, name: str, source: str, *, etag: str | None = None) -> dict[str, Any]:
        """Create a workflow source, or replace it at a known revision. Needs ``workflow.set``.

        The text is stored exactly as given (no reformatting), so its digest
        is :func:`source_sha256` of the same text. Saving never writes the
        policy: a new or changed source runs only once a policy writer pins
        its digest. Existing runs keep the definition they compiled.

        Args:
            name: The workflow name (a slug).
            source: The exact source text.
            etag: The revision to replace (from :meth:`get_workflow`). Omit to
                create: the write is refused if the record exists.

        Returns:
            dict: ``name``, ``sha256`` and ``bytes`` of what was written, and
                ``created`` (True when no etag was given).

        Raises:
            ValidationError: If the name, source or etag is invalid.
            WorkflowsError: If the record exists (create), the etag is stale,
                the Hive refuses the source, or on any API failure.
        """
        check_name(name)
        _check_source(source)
        if etag is not None and not etag:
            raise ValidationError("etag must not be empty")
        self._hive_write(WORKFLOW_HIVE, name, {"source": source}, etag if etag is not None else _CREATE_ONLY_ETAG)
        return {"name": name, "sha256": source_sha256(source), "bytes": len(source_sha256_bytes(source)), "created": etag is None}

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
        if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
            raise ValidationError("sha256 must be 64 lowercase hex characters (the digest of the exact source)")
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
