"""Workflows packages, releases, durable runs and evidence.

Every generated method documents its complete gateway grants. Only a rejected
JWT permits one resend. A 202 receipt means accepted. Use the returned ID to
inspect progress. After a conflict refresh and review the proposal again.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus, urlencode

from ..workflow.contract import DEFS, ROUTES, canonical, loads, project, unknown_fields, validate
from ..workflow.project import CHANNEL_PLACEHOLDER, IDENTITY_PLACEHOLDER
from ..workflow.reads import not_text
from ..workflow.source import package_sha256, profile_sha256
from ._workflow_fleet import _CREATE_ONLY, Fleet, _reached
from ._workflow_http import WorkflowsError, _request
from ._workflow_packages import Packages
from ._workflow_wire import (
    USAGE_SOURCES,
    _all_known,
    _key_header,
    _keyed_inputs,
    _oid,
    _prepare,
    _policy,
    _require,
    _response_limit,
    _secret_ref,
    _settings,
    _text,
    _drop_expired,
    _verify,
    _webhook_key,
)
from ..errors import AuthenticationError, policy_warnings
from .hive import _split_listing
from .organization import Organization

_HIVES = {
    "workflow",
    "workflow_policy",
    "workflow_connection",
    "workflow_library",
    "workflow_table",
}
# Seconds before each new try of an org whose site did not answer. The service
# moves on after its third retry. When that page lists only the org, it looks
# like another retry, and one more request, without a wait, tells them apart.
_FLEET_RETRY_WAITS = (1, 2, 4, 0)


class _FleetAuth:
    """The client's user credentials with a token that names no organization.

    The client's own token names one organization, which would narrow the fleet
    to it. The gateway looks up every org of the user behind this one.
    """

    _on_refresh_auth = None

    def __init__(self, client):
        self._client = client
        self._jwt = None

    def __getattr__(self, name):
        return getattr(self._client, name)

    def refresh_jwt(self, timeout=None):
        self._jwt = self._client.mint_jwt(oid="-", timeout=timeout)


class _GivenAuth(_FleetAuth):
    """The JWT the caller gave the client, and never another one.

    The client may also hold credentials from the environment, of someone else.
    A token minted from them would list other orgs, or only one.
    """

    def __init__(self, client):
        super().__init__(client)
        self._jwt = client._given_jwt

    def refresh_jwt(self, timeout=None):
        raise AuthenticationError("The given JWT was refused.")


def _fleet_retries(query, page):
    """Return the org whose policies the page's cursor asks for again, or None.

    Such a page holds only that org, as unknown. With a workflow filter an org
    has one item, so a page never ends inside one. A page that lists one
    unreachable org and moves on looks the same: following its cursor tells
    them apart.
    """
    items = page["items"]
    if query.get("workflow") is not None or query.get("cursor") is None or "cursor" not in page or len(items) != 1:
        return None
    item = items[0]
    return item["oid"] if (item["state"], item.get("reason")) == ("unknown", "SITE_UNAVAILABLE") else None


# What an org whose region did not answer never has.
_FLEET_KNOWN = frozenset({
    "package_sha256", "release_sha256", "profile", "profile_sha256", "policy_sha256", "blocking_child", "waiting_since_ms",
    "standing", "connection_problems", "description", "tags", "tags_more",
})


def _fleet_cursor(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,4096}", value) is not None


def _hive_record(raw):
    # Preserve authoritative metadata, especially GUID and write_version.
    # HiveRecord.to_dict is a write projection and drops those read fields.
    _require(isinstance(raw, dict), "invalid Hive record")
    data = raw.get("data")
    if isinstance(data, str):
        data = loads(data)
    _require(data is None or isinstance(data, dict), "invalid Hive record data")
    usr, system = raw.get("usr_mtd", {}), raw.get("sys_mtd", {})
    _require(isinstance(usr, dict) and isinstance(system, dict), "invalid Hive metadata")
    return {"data": data, "usr_mtd": usr, "sys_mtd": system}


def _version_precondition(etag, version, *, create=True):
    _require(isinstance(etag, str) and etag and len(etag.encode()) <= 1024)
    _require(isinstance(version, str) and len(version.encode()) <= 128)
    _require(etag != _CREATE_ONLY, "use 0 explicitly for create only")
    if etag == "0":
        _require(create and version == "", "creation requires an explicitly empty version")
    else:
        _require(bool(version), "update requires the observed write version")


def _known(value, *keys):
    """The named fields, all required. A later service may send more"""
    _require(isinstance(value, dict) and all(key in value for key in keys))
    return {key: value[key] for key in keys}


def _write_receipt(receipt, hive, oid, name, previous):
    """Check the receipt of a versioned write and return its known fields"""
    def opaque(value):
        return isinstance(value, str) and 0 < len(value.encode()) <= 128 and value.strip() == value

    receipt = _known(receipt, "record_id", "etag", "write_version")
    _require(opaque(receipt["etag"]) and receipt["etag"] != _CREATE_ONLY)
    _require(opaque(receipt["write_version"]) and receipt["write_version"] != previous)
    identity = receipt["record_id"] = _known(receipt["record_id"], "hive", "name", "guid")
    identity["hive"] = _known(identity["hive"], "name", "partition")
    _require(identity["name"] == name and opaque(identity["guid"]))
    _require(identity["hive"] == {"name": hive, "partition": oid})
    return receipt


_RESERVED = set(DEFS["Policy"]["properties"]) - {"version", "webhook_secret"} | {
    "headers",
    "mode",
    "sha256",
    "organization_keys",
    "workflow_policy",
    "policy",
    "fleet",
    "delegation",
    "source",
    "revisions",
}
# Mirror the Hive service's credential checks. Conservative name matching protects
# strings throughout the subtree. Only typed metadata gets scalar exceptions.
_SENSITIVE = re.compile(
    r"authorization|password|passwd|passphrase|secret|token|api[_-]?key|cookie|credential"
    r"|private_?key|^(jwt|auth|oauth|session|signature|private-key)\Z"
)
_CREDENTIAL_NOUNS = frozenset(
    "password passwords passwd passphrase secret secrets token tokens credential credentials "
    "cookie cookies session jwt authorization auth oauth signature apikey privatekey".split()
)
# RE2's whitespace class excludes vertical tab and Unicode separators.
# Anchor each scheme scan at a segment boundary to keep long labels linear.
_URL_USERINFO = re.compile(
    r"(?<![a-z0-9+.-])[0-9+.-]*[a-z][a-z0-9+.-]*://[^/ \t\n\f\r@]+@", re.I | re.ASCII
)
_PREDICATES = {"is", "has", "requires", "require", "use", "enable", "disable"}


def _lower(name):
    # Go applies simple Unicode lowercase mappings, including dotted I.
    return name.replace("İ", "i").lower()


def _words(name):
    # Hive separates segments except for Unicode letters and decimal digits.
    name = "".join(c if c.isalpha() or c.isdecimal() else " " for c in name)
    for part in name.split():
        if _lower(part) in _CREDENTIAL_NOUNS:
            yield _lower(part)
            continue
        start = 0
        for i, char in enumerate(part):
            if (
                i
                and unicodedata.category(char) == "Lu"
                and (
                    unicodedata.category(part[i - 1]) == "Ll"
                    or part[i - 1].isdecimal()
                    or (
                        unicodedata.category(part[i - 1]) == "Lu"
                        and i + 1 < len(part)
                        and unicodedata.category(part[i + 1]) == "Ll"
                    )
                )
            ):
                yield _lower(part[start:i])
                start = i
        yield _lower(part[start:])


def _field(name, value):
    words = list(_words(name))
    sensitive = terminal = False
    for i, word in enumerate(words):
        terminal = word in _CREDENTIAL_NOUNS or (
            word in ("key", "keys") and i > 0 and words[i - 1] in ("api", "private")
        )
        sensitive |= terminal
    if not words or not (sensitive or _SENSITIVE.search(_lower(name))):
        return False, False
    if type(value) in (int, float):
        metadata = words[-1] in {
            "tokens",
            "count",
            "counts",
            "limit",
            "limits",
            "timeout",
            "ttl",
            "length",
        }
        return True, not (metadata or words[-2:] == ["expires", "in"])
    if isinstance(value, bool):
        metadata = len(words) > 1 and (
            words[0] in _PREDICATES or words[-1] in {"enabled", "disabled", "required", "consent"}
        )
        return True, not metadata
    return True, terminal or len(words) == 1


def _check_string(text, *, candidate_value=False):
    lower = _lower(text)
    auth = re.fullmatch(r"(?:bearer|basic)[ \t\n\f\r]+([a-z0-9._~+/=-]+)", text.strip(), re.I)
    has_auth = auth is not None and (
        len(auth[1].encode()) >= 16 or not re.fullmatch(r"[A-Z]?[a-z]+(-[A-Z]?[a-z]+)*", auth[1])
    )
    if candidate_value and re.search(
        r"(?:^|[ \t\n\f\r])(?:bearer|basic)[ \t\n\f\r]+[^ \t\n\f\r]", text, re.I
    ):
        has_auth = True
    _require(
        not has_auth
        and "hive://secret/" not in lower
        and not ("-----begin" in lower and "private key" in lower)
        and not _URL_USERINFO.search(text),
        "credential in workflow content",
    )
    for match in re.finditer(r"[?&;]([^?&;=]*)=", text):
        if re.search(r"%(?![a-fA-F0-9]{2})", match[1]):
            continue
        name = _lower(unquote_plus(match[1]))
        _require(name.casefold() != "sig" and not _SENSITIVE.search(name), "credential in URL")


def _retired_document(value, root):
    # A canvas edge may have a source and target. Encoded workflow sources,
    # legacy plans and unbound organization keys are never library content.
    fields = {(_lower(k), type(v)) for k, v in value.items()}
    return (
        ("organization_keys", list) in fields
        or (("schema", int) in fields or ("schema", float) in fields)
        and ("steps", list) in fields
        or ("source", str) in fields
        and (
            ("revisions", list) in fields
            or root
            and ("target", str) not in fields
            or any(
                _lower(k) == "source" and isinstance(v, str) and v.lstrip().startswith("{")
                for k, v in value.items()
            )
        )
    )


def _config(value, *, library=False, sensitive=False, root=True):
    # Return whether the subtree contains a value. Zero and false count, while
    # an empty string or a container of empty placeholders does not.
    nonempty = False
    if isinstance(value, dict):
        if library:
            _require(not _retired_document(value, root), "retired workflow document")
        for key, child in value.items():
            _require(
                library or _lower(key) not in _RESERVED,
                f"config field {key!r} has the name of a policy setting, so no profile can hold it: rename it",
            )
            _check_string(key)
            protected, terminal = _field(key, child)
            present = _config(
                child, library=library, sensitive=sensitive or protected, root=not key
            )
            _require(not (terminal and present), "credential field in workflow content")
            nonempty |= present
    elif isinstance(value, list):
        for item in value:
            nonempty |= _config(item, library=library, sensitive=sensitive, root=root)
    elif isinstance(value, str):
        _require(not (sensitive and value), "credential in workflow content")
        _check_string(value, candidate_value=not library)
        nonempty = bool(value)
    elif value is None:
        raise ValueError("null in workflow content")
    else:
        nonempty = True
    return nonempty


def check_config(config: dict[str, Any]) -> None:
    """Refuse a profile config that a workflow record cannot hold.

    Args:
        config: The ``config`` of a profile.

    Raises:
        ValueError: A field has the name of a policy setting, or a value looks
            like a credential.
    """
    _config(config)


def _library(name, data):
    _require(isinstance(data.get("content"), str), "content must be a JSON object written as text")
    _require(len(data["content"].encode()) <= 256 << 10, "content must be at most 262144 bytes")
    content = loads(data["content"])
    _require(isinstance(content, dict), "content must be a JSON object written as text")
    _config(content, library=True)
    if data.get("kind") == "tests":
        _require(
            set(content) == {"version", "artifact_sha256", "suite_sha256"}
            and data.get("workflow") == name,
            "content of a tests item must hold version, artifact_sha256 and suite_sha256, and workflow must be the item's name",
        )
        validate("two", content["version"], "content.version")
        validate("hash", content["artifact_sha256"], "content.artifact_sha256")
        validate("hash", content["suite_sha256"], "content.suite_sha256")


def _candidate(data, oid=None):
    validate("WorkflowRecord", data)
    for profile in data["profiles"].values():
        _require(len(canonical(profile)) <= 65536, "invalid profile")
        for kind, values in profile.items():
            if kind == "config":
                _config(values)
                continue
            for alias, value in values.items():
                validate("id", alias)
                if kind == "targets":
                    _require(_oid(value) != oid, "target cannot be this organization")
                else:
                    validate({"children": "hash", "agents": "agent_name"}.get(kind, "id"), value)


def render(
    directory: str | Path,
    name: str,
    profile: dict,
    *,
    profile_name: str = "default",
    policy: dict | None = None,
    wheels_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Render a sync document containing two enabled Hive records offline.

    Args:
        directory: Locked project root.
        name: Shared workflow and policy record name.
        profile: Non-secret profile to include and select.
        profile_name: Name of the selected profile.
        policy: Explicit grants and live controls. No grants are inferred.
        wheels_dir: Local directory with the locked wheels.

    Returns:
        dict: Version 3 sync document. Writing the enabled policy activates it.

    Raises:
        ValueError: Invalid inputs, an attempt to override generated fields, or
            a policy that still has the placeholders of ``workflow init``.
        OSError: Project files could not be read.
    """
    validate("id", name)
    validate("id", profile_name)
    return _records(package_sha256(directory, wheels_dir=wheels_dir), name, profile, profile_name, policy)


def _placeholder(policy):
    """The first field of a policy that still has the text of workflow init or of workflow policy draft, or None"""
    targets, monitor = policy.get("targets"), policy.get("monitor")
    if policy.get("identity") == IDENTITY_PLACEHOLDER:
        return "identity", "the secret with the workflow's API key, or remove it and the extensions that you do not need"
    if isinstance(monitor, dict) and monitor.get("channel") == CHANNEL_PLACEHOLDER:
        return "monitor.channel", (
            "a feedback channel, or remove monitor: then nobody is told when a run fails or waits for an approval"
        )
    if policy.get("webhook_secret") == IDENTITY_PLACEHOLDER:
        return "webhook_secret", "the secret that signs the webhook"
    for name, target in targets.items() if isinstance(targets, dict) else ():
        if isinstance(target, dict) and target.get("api_key") == IDENTITY_PLACEHOLDER:
            return f"targets.{name}.api_key", "the secret with the API key of that organization"
    return None


def _records(digest, name, profile, profile_name, policy):
    """The sync document of a package whose digest is known"""
    draft = {"version": 3, "package_sha256": digest, "profiles": {profile_name: profile}}
    _candidate(draft)
    grant = {
        "version": 3,
        "package_sha256": digest,
        "profile": profile_name,
        "profile_sha256": profile_sha256(profile),
    }
    if policy is not None:
        _require(
            isinstance(policy, dict) and not grant.keys() & policy.keys(),
            "expected policy grants and controls only",
        )
        if left := _placeholder(policy):
            raise ValueError(f"policy: {left[0]} is still a placeholder: set it to {left[1]}")
        grant.update(policy)
    try:
        validate("Policy", grant)
        _policy(grant)
        _settings(grant)
    except ValueError as exc:
        raise ValueError(f"policy: {exc}") from None
    return {
        "version": 3,
        "hives": {
            hive: {name: {"data": data, "usr_mtd": {"enabled": True}}}
            for hive, data in (("workflow", draft), ("workflow_policy", grant))
        },
    }


def webhook_signed_bytes(
    timestamp: int,
    oid: str,
    workflow: str,
    delivery_id: str,
    body: bytes,
    *,
    key: str | None = None,
    delay_seconds: int | None = None,
    flush: bool = False,
) -> bytes:
    """Return the exact text webhook signature v2 signs.

    ``v2.<ts>.<oid>.<len(workflow)>:<workflow>.<len(id)>:<id>.<len(key)>:<key>.<delay>.<flush>.<body>``
    where ``len`` is the UTF-8 byte length in decimal (an absent key is
    ``0:``), ``delay`` is decimal seconds (``0`` when absent), ``flush`` is
    ``1`` or ``0`` and the body is the exact request bytes. Every variable
    field before the body is length-prefixed, so two different requests never
    sign the same text. No input is validated here; :func:`webhook_headers`
    validates before signing.
    """

    def field(value: str) -> bytes:
        raw = value.encode()
        return str(len(raw)).encode() + b":" + raw

    parts = [
        b"v2",
        str(timestamp).encode(),
        oid.encode(),
        field(workflow),
        field(delivery_id),
        field(key or ""),
        str(delay_seconds or 0).encode(),
        b"1" if flush else b"0",
        body,
    ]
    return b".".join(parts)


def webhook_headers(
    secret: bytes,
    oid: str,
    workflow: str,
    delivery_id: str,
    body: bytes,
    *,
    key: str | None = None,
    delay_seconds: int | None = None,
    flush: bool = False,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Sign the exact webhook input with signature v2 without sending it.

    The v2 signature is the lowercase hex HMAC-SHA256 of
    ``v2.<ts>.<oid>.<len(workflow)>:<workflow>.<len(id)>:<id>.<len(key)>:<key>.<delay>.<flush>.<body>``
    (see :func:`webhook_signed_bytes`), so the signature also covers how the
    event is batched.

    Args:
        secret: Raw secret bytes, at least 32 bytes.
        oid: Canonical organization ID.
        workflow: Workflow slug.
        delivery_id: Stable unique delivery ID.
        body: UTF-8 JSON object bytes.
        key: Optional batching key (1-256 bytes, no control characters, no
            leading or trailing space or tab). A keyed body is at most 16 KiB
            of canonical JSON.
        delay_seconds: Optional delay before a new keyed run starts, 0-604800.
        flush: Start the keyed run now, waking an owner that waits.
        timestamp: Unix seconds, defaulting to now.

    Returns:
        dict: Headers for this exact body, destination and batching. The key
            header holds the key's UTF-8 bytes as Latin-1 text, which
            http.client, urllib3 and requests send unchanged. With a library
            that encodes headers as UTF-8, send the key itself.

    Raises:
        ValueError: Invalid input, timestamp, identifier or key.
    """
    _oid(oid)
    validate("id", workflow)
    if key is not None:
        validate("runkey", key)
        _webhook_key(key)
        _keyed_inputs(loads(body))
    if delay_seconds is not None:
        validate("delay", delay_seconds)
    ts = int(time.time()) if timestamp is None else timestamp
    _require(
        type(ts) is int
        and 0 < ts < 10**12
        and len(secret) >= 32
        and re.fullmatch("[A-Za-z0-9_-]{1,128}", delivery_id)
        and len(body) <= 65536
        and isinstance(loads(body), dict)
        and type(flush) is bool,
        "invalid webhook parameters",
    )
    signed = webhook_signed_bytes(ts, oid, workflow, delivery_id, body, key=key, delay_seconds=delay_seconds, flush=flush)
    signature = hmac.new(secret, signed, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Workflow-Id": delivery_id,
        "X-Workflow-Timestamp": str(ts),
        "X-Workflow-Signature": signature,
    }
    if key is not None:
        headers["X-Workflow-Key"] = _key_header(key)
    if delay_seconds:
        headers["X-Workflow-Delay"] = str(delay_seconds)
    if flush:
        headers["X-Workflow-Flush"] = "1"
    return headers


def answer_signed_bytes(
    timestamp: int, oid: str, workflow: str, delivery_id: str, kind: str, reference: str, name: str, body: bytes
) -> bytes:
    """Return the exact text that the signature of a signed answer covers.

    ``a1.<ts>.<oid>.<len(workflow)>:<workflow>.<len(id)>:<id>.<len(kind)>:<kind>.<len(reference)>:<reference>.<len(name)>:<name>.<body>``
    where ``len`` is the UTF-8 byte length in decimal and the body is the
    exact request bytes. No input is validated here; :func:`answer_headers`
    validates before signing.
    """
    fields = [value.encode() for value in (workflow, delivery_id, kind, reference, name)]
    lengths = [str(len(raw)).encode() + b":" + raw for raw in fields]
    return b".".join([b"a1", str(timestamp).encode(), oid.encode(), *lengths, body])


def answer_headers(
    secret: bytes,
    oid: str,
    workflow: str,
    delivery_id: str,
    kind: str,
    reference: str,
    name: str,
    body: bytes,
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Sign an answer to a waiting run without sending it, for a service that has no LimaCharlie key.

    POST the body with these headers to ``/v1/workflows/<oid>/answers/webhook``
    within 5 minutes. Inside LimaCharlie use ``Workflows.answer``.

    Args:
        secret: Raw bytes of the policy's webhook secret, at least 32 bytes.
        oid: Canonical organization ID.
        workflow: Workflow slug.
        delivery_id: Unique ID of this answer, 1-128 letters, digits, ``_`` or
            ``-``. The same ID with the same answer is taken once.
        kind: The kind that the flow bound with ``w.reference``.
        reference: The value that the flow bound, 1-256 bytes with no control
            character and no leading or trailing space or tab.
        name: The name of the ``w.signal`` that gets the answer.
        body: The answer: the bytes of one JSON value, at most 64 KiB.
        timestamp: Unix seconds, defaulting to now.

    Returns:
        dict: Headers for this exact body and destination. The reference header
            holds its UTF-8 bytes as Latin-1 text, which http.client, urllib3
            and requests send unchanged. With a library that encodes headers as
            UTF-8, send the reference itself.

    Raises:
        ValueError: Invalid input, timestamp or identifier.
    """
    _oid(oid)
    for value in (workflow, kind, name):
        validate("id", value)
    _webhook_key(reference, "a reference")
    ts = int(time.time()) if timestamp is None else timestamp
    _require(
        type(ts) is int
        and 0 < ts < 10**12
        and len(secret) >= 32
        and re.fullmatch("[A-Za-z0-9_-]{1,128}", delivery_id)
        and len(body) <= 65536,
        "invalid webhook parameters",
    )
    loads(body)
    signed = answer_signed_bytes(ts, oid, workflow, delivery_id, kind, reference, name, body)
    return {
        "Content-Type": "application/json",
        "X-Workflow-Id": delivery_id,
        "X-Workflow-Timestamp": str(ts),
        "X-Workflow-Signature": hmac.new(secret, signed, hashlib.sha256).hexdigest(),
        "X-Workflow-Slug": workflow,
        "X-Workflow-Kind": kind,
        "X-Workflow-Reference": _key_header(reference),
        "X-Workflow-Signal": name,
    }


# Routes that a signature protects, so they get no token.
_SIGNED = frozenset({"start_webhook_run", "answer_webhook"})


class Workflows(Fleet, Packages):
    """Use an organization's explicit grants for the public Workflows APIs"""

    def __init__(self, org: Organization):
        self._org = org
        # Without one only the calls about many organizations work.
        self._oid = _oid(org.oid) if org.oid else None
        self._fleet_auth: _FleetAuth | None = None
        # The last upload whose build needed the token of a fleet call.
        self._wider_upload: str | None = None

    @property
    def oid(self) -> str:
        """Return the immutable organization scope, or raise ValueError when the client has none"""
        if self._oid is None:
            raise ValueError(
                "name an organization of yours: limacharlie --oid ID workflow ..., or once limacharlie auth use-org ID. "
                "In Python give the Client its oid"
            )
        return self._oid

    def _invoke(self, operation: str, request: dict[str, Any], *, timeout: float = 40) -> Any:
        route = ROUTES[operation]
        _require(self._org.oid == self.oid, "organization changed")
        if operation == "run_usage" and "by" in request:
            request = {"limit": USAGE_SOURCES, **request}
        path, body, headers = _prepare(operation, self.oid, request)
        client = None if operation in _SIGNED else self._org.client

        def ask(client):
            return _request(
                client,
                operation,
                route["method"],
                path,
                body,
                headers=headers,
                timeout=timeout,
                mutation=route["mutation"],
                expected=route["success_status"],
                limit=_response_limit(route["response"]),
            )

        # A package for other organizations needs a permission in each of them, and the client's
        # own token names one. The gateway looks up the others behind the token of a fleet call.
        if operation == "create_upload" and any(oid != self.oid for oid in request.get("targets") or ()):
            client = self._fleet_client()
        if operation == "compile_project" and request["upload_id"] == self._wider_upload:
            client = self._fleet_client()  # A repeat while the service has no room.
        try:
            out = ask(client)
        except WorkflowsError as exc:
            # Only the service knows whom an upload is for. This refusal says that nothing was built.
            refusal = exc.status_code, exc.error_code, exc.reason_code, exc.field
            if operation != "compile_project" or refusal != (403, "denied", "NOT_ALLOWED", "targets"):
                raise
            wider = self._fleet_client()
            if wider is client or isinstance(wider, _GivenAuth):
                raise  # There is no other token to get.
            self._wider_upload = request["upload_id"]
            out = ask(wider)
        try:
            # A later service may send fields that this version does not know.
            # They are not checked, and the caller still gets them.
            known, _ = project(route["response"], out)
            now_ms = time.time() * 1000
            for reply in (out,) if known is out else (out, known):
                _drop_expired(operation, reply, now_ms)
            _verify(operation, self.oid, request, known)
        except ValueError:
            raise WorkflowsError(
                "outcome_unknown" if route["mutation"] else "invalid_response"
            ) from None
        return out

    def pages(
        self, operation: str, *, max_pages: int = 100, **query: Any
    ) -> Iterator[dict[str, Any]]:
        """Follow opaque result cursors without inferring completeness from page length.

        With ``wait_counts`` of ``list_runs``, only the first page has the counts: they are the same for every page.
        ``not_kept`` of ``list_runs`` is about its own page: add up those of all pages. With ``parent_run_id``, the
        reason ``HISTORY_GONE`` can come on a later page. The runs before it are not the whole list then, and no
        cursor has the rest.

        Args:
            operation: A paginated read method name. Requires its documented grants.
            max_pages: Safety limit before raising an incomplete result.
            **query: Original filters, optional cursor and page size.

        Yields:
            dict: One validated page including its resume cursor.

        Raises:
            ValueError: Unrecognized operation or invalid query.
            WorkflowsError: Incomplete results, repeated cursor or failed request.
        """
        if (
            operation not in ROUTES
            or "cursor" not in DEFS[ROUTES[operation]["request"]]["properties"]
        ):
            raise ValueError("expected paginated workflow read")
        seen = set()
        report_identity = None
        health_snapshot = None
        health_runs = set()
        for _ in range(max_pages):
            cursor = query.get("cursor")
            if cursor in seen:
                raise WorkflowsError("repeated_cursor")
            seen.add(cursor)
            result = self._invoke(operation, query)
            if operation == "get_build_report":
                identity = (result["build_id"], result["artifact_sha256"], result["revision"])
                if report_identity is not None and identity != report_identity:
                    raise WorkflowsError("invalid_response")
                report_identity = identity
            if operation == "observe_runs":
                snapshot = result["snapshot_at"]
                ids = {row["run_id"] for row in result["items"]}
                if health_snapshot is not None and snapshot != health_snapshot or health_runs & ids:
                    raise WorkflowsError("invalid_response")
                health_snapshot = snapshot
                health_runs.update(ids)
            cursor = result.get("cursor")
            yield result
            if not cursor:
                return
            query["cursor"] = cursor
            # The service counts all runs again for each request that asks.
            query.pop("wait_counts", None)
        raise WorkflowsError("page_limit_reached")

    def _hive_path(self, hive):
        _require(
            hive in _HIVES and self._org.oid == self.oid, "invalid workflow hive or organization"
        )
        return f"hive/{hive}/{self.oid}"

    def _record_path(self, hive, name):
        validate("id", name)
        return f"{self._hive_path(hive)}/{name}"

    def list_records(
        self, hive: str, *, cursor: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        """List one page with workflow.get or workflow_policy.get for protected records.

        Args:
            hive: One of the five Workflows hives.
            cursor: Previous opaque page token.
            limit: Page size up to 100.

        Returns:
            dict: Named records and the next cursor.

        Raises:
            ApiError: Hive access or paging failed.
        """
        validate("page", limit)
        query = urlencode({"limit": limit, **({"cursor": cursor} if cursor else {})})
        path = f"{self._hive_path(hive)}?{query}"
        result = _request(
            self._org.client, "hive", "GET", path, None, mutation=False, limit=64 << 20
        )
        records, after, _ = _split_listing(result)
        return {
            "records": {name: _hive_record(raw) for name, raw in records.items()},
            "cursor": after,
        }

    def get_record(self, hive: str, name: str) -> dict[str, Any]:
        """Read data and metadata with workflow.get or workflow_policy.get.

        Args:
            hive: Workflows hive name.
            name: Record slug.

        Returns:
            dict: Data, user metadata and complete system metadata, including write_version.

        Raises:
            ApiError: Hive access failed or record absent.
        """
        path = self._record_path(hive, name) + "/data"
        result = _request(
            self._org.client, "hive", "GET", path, None, mutation=False, limit=64 << 20
        )
        return _hive_record(result)

    def _write(self, hive, name, data, etag, expected_version=None):
        path = self._record_path(hive, name)
        _text(etag)
        _require(etag != _CREATE_ONLY, "use 0 explicitly for create only")
        fields = {"data": canonical(data), "etag": _CREATE_ONLY if etag == "0" else etag}
        versioned = hive in {"workflow", "workflow_policy"}
        if versioned:
            _version_precondition(etag, expected_version)
            fields["expected_version"] = expected_version
        form = urlencode(fields).encode()
        receipt = _request(
            self._org.client,
            "hive",
            "POST",
            path + "/data",
            form,
            mutation=True,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if versioned:
            warnings = policy_warnings(receipt)
            try:
                receipt = _write_receipt(receipt, hive, self.oid, name, expected_version)
            except ValueError:
                raise WorkflowsError("outcome_unknown") from None
            if warnings:
                receipt["warnings"] = warnings
        return receipt

    def save_workflow(
        self,
        name: str,
        package_sha256: str,
        profiles: dict[str, dict],
        *,
        etag: str,
        expected_version: str,
    ) -> dict[str, Any]:
        """Save only the candidate with workflow.get and workflow.set. Leave existing grants and metadata untouched.

        An existing record is read first. When it has a field that this version
        does not know, nothing is written: the new record would not have it.

        Args:
            name: Workflow slug.
            package_sha256: Portable source package digest.
            profiles: Requested non-secret tenant bindings by profile.
            etag: Observed source etag or 0 for create only.
            expected_version: Observed sys_mtd.write_version, or an empty string for creation.

        Returns:
            dict: Committed record identity, etag and new write_version.

        Raises:
            ValueError: Invalid candidate or precondition, or a stored field
                that this version does not know.
            WorkflowsError: Authorization failure, conflict or uncertain result.
        """
        data = {"version": 3, "package_sha256": package_sha256, "profiles": profiles}
        _candidate(data, self.oid)
        _version_precondition(etag, expected_version)
        if etag != "0":
            _all_known("WorkflowRecord", self.get_record("workflow", name)["data"] or {}, "workflow")
        return self._write("workflow", name, data, etag, expected_version)

    def save_policy(
        self, name: str, policy: dict, *, etag: str, expected_version: str
    ) -> dict[str, Any]:
        """Write a policy with workflow_policy.set, activating it when enabled.

        Args:
            name: Workflow slug.
            policy: Complete version 3 policy including package and profile digests.
            etag: Observed policy etag or 0 for create only.
            expected_version: Matching write version or an empty string for creation.

        Returns:
            dict: Committed record identity, etag and write_version. Also
                ``warnings`` when the policy is written and something in it
                has no effect, such as a channel that does not exist: a list
                of ``{"code", "field", "message"}``. Codes may be added.

        Raises:
            ValueError: Invalid policy or precondition, or a field that this
                version does not know.
            WorkflowsError: Write refused or outcome uncertain.
        """
        if isinstance(policy, dict) and (later := unknown_fields("Policy", policy)):
            raise ValueError(
                f"this version does not know these fields of a policy: {', '.join(later)}. Nothing was written. Check "
                "the names. If they are right, update first: pip install --upgrade limacharlie"
            )
        validate("Policy", policy)
        _policy(policy)
        _settings(policy)
        return self._write("workflow_policy", name, policy, etag, expected_version)

    def set_resource(self, hive: str, name: str, data: dict, *, etag: str) -> dict[str, Any]:
        """Save a library item with workflow.set or a connection or table with workflow_policy.set.

        Args:
            hive: workflow_library, workflow_connection or workflow_table.
            name: Record slug.
            data: Explicit resource data. Connection Secrets require separate access.
            etag: Observed etag or 0 for create only.

        Returns:
            dict: Hive write result.

        Raises:
            ValueError: Unsupported resource or malformed reference.
            WorkflowsError: Authorization failure, conflict or uncertain outcome.
        """
        _require(
            hive in {"workflow_library", "workflow_connection", "workflow_table"}
            and isinstance(data, dict),
            "expected a library, connection or table",
        )
        if hive == "workflow_library":
            _library(name, data)
        if hive == "workflow_connection":
            for field in ("secret", "test_secret"):
                if field in data:
                    _secret_ref(field, data[field])
            _require((wrong := not_text(data)) is None, wrong)
        return self._write(hive, name, data, etag)

    def delete_record(
        self, hive: str, name: str, *, etag: str | None = None, expected_version: str | None = None
    ) -> dict[str, Any]:
        """Explicitly delete a named record with workflow.del or workflow_policy.del.

        Args:
            hive: Workflows hive.
            name: Record slug.
            etag: Current etag, required for workflow and workflow_policy only.
            expected_version: Matching write version, required for those two hives only.

        Returns:
            dict: Hive delete result.

        Raises:
            ValueError: Missing preconditions or unsupported resource preconditions.
            WorkflowsError: Access denied, record absent or deletion outcome uncertain.
        """
        path = self._record_path(hive, name)
        versioned = hive in {"workflow", "workflow_policy"}
        if versioned:
            _version_precondition(etag, expected_version, create=False)
            path += "?" + urlencode({"etag": etag, "expected_version": expected_version})
        else:
            _require(
                etag is None and expected_version is None, "resource delete has no version CAS"
            )
        result = _request(self._org.client, "hive", "DELETE", path, None, mutation=True)
        if versioned and result != {}:
            raise WorkflowsError("outcome_unknown")
        return result

    # ---- Wave 2 helpers: keyed starts, tables, rollback, fleet, reviews ----

    def release_history(self, workflow: str, *, max_pages: int = 10) -> list[dict[str, Any]]:
        """Return every retained release of one policy, newest first, with workflow_policy.get.

        Args:
            workflow: Policy (workflow) name.
            max_pages: Safety bound on pages followed.

        Returns:
            list: ReleaseHistoryEntry objects. The live one has live true.

        Raises:
            WorkflowsError: Access refused or incomplete listing.
        """
        items: list[dict[str, Any]] = []
        for page in self.pages("list_release_history", max_pages=max_pages, workflow=workflow):
            items.extend(page["items"])
        return items

    def usage_by_source(
        self, period: str, *, workflow: str | None = None, max_pages: int = 1000
    ) -> dict[str, Any]:
        """Return one month's usage with every source organization, with workflow_policy.get.

        For one day, or without the sources, use :meth:`run_usage`.

        Follows the cursor to the last page. All pages come from the same
        snapshot, so the totals and the sources always agree. Use
        ``pages("run_usage", by="source", period=...)`` to handle the
        sources one page at a time.

        Args:
            period: UTC calendar month, YYYY-MM.
            workflow: Only this workflow. Default: the whole organization.
            max_pages: Safety bound on pages of 100 sources.

        Returns:
            dict: Usage. ``sources`` has the runs and events of each source
                organization, ordered by source_oid. There is no cursor.

        Raises:
            ValueError: Invalid period or workflow name.
            WorkflowsError: Access refused, or an incomplete listing. A
                partial list is never returned.
        """
        query = {"by": "source", "period": period}
        if workflow is not None:
            query["workflow"] = workflow
        totals: dict[str, Any] | None = None
        first: dict[str, Any] | None = None
        sources: list[dict[str, Any]] = []
        for page in self.pages("run_usage", max_pages=max_pages, **query):
            rows = page.get("sources", [])
            month = {k: v for k, v in page.items() if k not in ("sources", "cursor")}
            # A field that only a later service knows may differ between pages.
            known = {k: v for k, v in month.items() if k in DEFS["Usage"]["properties"]}
            if first is not None and known != first:
                raise WorkflowsError("invalid_response")
            first = known
            if sources and rows and rows[0]["source_oid"] <= sources[-1]["source_oid"]:
                raise WorkflowsError("invalid_response")
            totals = month
            sources.extend(rows)
        return {**(totals or {}), "sources": sources}

    def waiting_signal(
        self, run_id: str, *, step_id: str | None = None, job_id: str | None = None
    ) -> dict[str, Any]:
        """Find the step of a run that waits for a signal now, with workflow.run.get.

        Usually you do not need it: signal_run with only ``run_id``, ``name`` and
        ``value`` goes to the next wait of that name, also one that opens later.
        Use it to choose one of several waits. The result completes the call::

            service.signal_run(
                run_id=run_id, name="answer", value={"ok": True},
                idempotency_key=key, **service.waiting_signal(run_id),
            )

        Keep the result. After an uncertain outcome send the same request
        again, with the same key: the service answers with the first receipt.
        Another call of this method could find the next wait of the run.

        Args:
            run_id: The run.
            step_id: Only this step. Needed when several steps wait at once.
            job_id: Only this job, for one item of a ``w.map``.

        Returns:
            dict: ``job_id``, ``at`` and ``expected_revision``.

        Raises:
            ValueError: No step waits, or more than one does.
            WorkflowsError: Access refused, or an incomplete listing.
        """
        waiting = self._jobs_in(run_id, "signal", step_id, job_id)
        named = "job" if job_id is not None else "step"
        what = "no step of this run waits" if step_id is job_id is None else f"that {named} does not wait"
        _require(
            bool(waiting),
            f"{what} for a signal now: see run jobs. Without a step or a job, the run keeps a signal for its next "
            "wait of that name",
        )
        steps = sorted({job["at"]["step_id"] for job in waiting})
        _require(
            len(waiting) == 1,
            f"{len(waiting)} jobs wait for a signal (steps: {', '.join(steps)}). "
            + ("Choose a step" if len(steps) > 1 else "Choose a job ID from run jobs --state signal"),
        )
        return _job_ref(waiting[0])

    def _jobs_in(self, run_id, state, step_id, job_id):
        return [
            job
            for page in self.pages("list_jobs", max_pages=1000, run_id=run_id, state=state, limit=100)
            for job in page["items"]
            if step_id in (None, job["at"]["step_id"]) and job_id in (None, job["job_id"])
        ]

    def unsettled_action(
        self, run_id: str, *, step_id: str | None = None, job_id: str | None = None
    ) -> dict[str, Any]:
        """Find the action of a run whose outcome nobody knows, with workflow.run.get.

        The result completes a call of reconcile_run, after you looked at the
        destination yourself::

            service.reconcile_run(
                run_id=run_id, outcome="not_applied", evidence_ref="SEC-42",
                idempotency_key=key, **service.unsettled_action(run_id),
            )

        Keep the result, and send the same request again after an uncertain
        outcome. An action of a child run is settled with the ID of that run.

        Args:
            run_id: The run that sent the action.
            step_id: Only this step. Needed when several actions are open.
            job_id: Only this job, for one item of a ``w.map``.

        Returns:
            dict: ``job_id``, ``at``, ``expected_revision`` and ``effect_id``.

        Raises:
            ValueError: No action is open, or more than one is.
            WorkflowsError: Access refused, or an incomplete listing.
        """
        found = [job for job in self._jobs_in(run_id, "needs_resolution", step_id, job_id) if "effect_id" in job]
        _require(
            bool(found),
            "no action of this run needs an answer there: see run jobs --state needs_resolution, and run jobs --state "
            "subflow for a child run that may have it",
        )
        steps = sorted({job["at"]["step_id"] for job in found})
        _require(
            len(found) == 1,
            f"{len(found)} actions need an answer (steps: {', '.join(steps)}). "
            + ("Choose a step" if len(steps) > 1 else "Choose a job ID from run jobs --state needs_resolution"),
        )
        return {**_job_ref(found[0]), "effect_id": found[0]["effect_id"]}

    def recoverable_job(self, run_id: str, *, job_id: str | None = None) -> dict[str, Any]:
        """Find the step at which a run ended and that can be tried once more, with workflow.run.get.

        The result completes a call of recover_run, after which the run goes
        on from that step::

            service.recover_run(run_id=run_id, idempotency_key=key, **service.recoverable_job(run_id))

        Keep the result, and send the same request again after an uncertain
        outcome.

        Args:
            run_id: The run that ended at the step.
            job_id: This job, also when the service does not say that it can
                be tried again: it says so only when it could find out in time.

        Returns:
            dict: ``job_id``, ``at`` and ``expected_revision``.

        Raises:
            ValueError: No step can be tried again, or the job did not fail.
            WorkflowsError: Access refused, or an incomplete listing.
        """
        found = [
            job for state in ("failed", "blocked") for job in self._jobs_in(run_id, state, None, job_id)
            if job_id is not None or job.get("can_recover")
        ]
        _require(
            bool(found),
            "no step of this run can be tried again now, or the service had no time to find out: see can_recover in run jobs. "
            "To try a step all the same, name its job ID" if job_id is None
            else "this job is not among the failed and blocked ones of the run: see run jobs",
        )
        return _job_ref(found[0])

    def waiting_approval(self, run_id: str, approval_id: str) -> dict[str, Any]:
        """Find the step of a run that waits for one approval now, with workflow.run.get.

        The result completes a call of decide. Look at the approval first: its
        ``operation`` and ``fields`` say what is sent, such as the action of an
        extension or the host of a request. Then decide about that action, and
        not about whatever waits now::

            shown = service.get_approval(run_id=run_id, approval_id=approval_id)
            ...  # A person reads shown["operation"] and shown["fields"].
            found = service.waiting_approval(run_id, approval_id)
            service.decide(
                run_id=run_id, decision="approve", idempotency_key=key,
                **{**found, "intent_sha256": shown["intent_sha256"]},
            )

        Keep the result, and send the same request again after an uncertain
        outcome. An approval of a child run is decided with the ID of that run.

        Args:
            run_id: The run whose step waits.
            approval_id: The approval that you looked at.

        Returns:
            dict: ``job_id``, ``at``, ``expected_revision``, ``approval_id`` and
                ``intent_sha256``.

        Raises:
            ValueError: No step of this run waits for that approval.
            WorkflowsError: Access refused, or an incomplete listing.
        """
        found = [job for job in self._jobs_in(run_id, "approval", None, None) if job.get("approval_id") == approval_id]
        _require(
            len(found) == 1 and "intent_sha256" in found[0],
            "no step of this run waits for that approval now: it was decided, it expired, the run ended, or it is of a "
            "child run. See run get, and run jobs --state approval",
        )
        return {**_job_ref(found[0]), "approval_id": approval_id, "intent_sha256": found[0]["intent_sha256"]}

    def held_action(
        self, run_id: str, *, step_id: str | None = None, job_id: str | None = None, effect_id: str | None = None
    ) -> dict[str, Any]:
        """Find the action of a run that waits since a restore, with workflow.run.get.

        The result completes a call of decide_held_action::

            service.decide_held_action(
                run_id=run_id, decision="drop", idempotency_key=key,
                **service.held_action(run_id),
            )

        Keep the result, and send the same request again after an uncertain
        outcome. Do not look for the action again then without its effect_id:
        once it was decided, another action of the run can be the only one that
        waits. An action of a child run is decided with the ID of that run.

        Args:
            run_id: The run that would send the action.
            step_id: Only this step. Needed when several actions wait.
            job_id: Only this job, for one item of a ``w.map``.
            effect_id: Only this action, and never one that comes after it.

        Returns:
            dict: ``job_id``, ``at``, ``expected_revision`` and ``effect_id``.

        Raises:
            ValueError: No action waits, or more than one does.
            WorkflowsError: Access refused, or an incomplete listing.
        """
        job = self._held_job(run_id, step_id, job_id, effect_id)
        return {**_job_ref(job), "effect_id": job["effect_id"]}

    def _held_one(self, run_id, step_id, job_id, effect_id):
        """The request of decide_held_action for one action, and its row in fleet_held_actions"""
        job = self._held_job(run_id, step_id, job_id, effect_id)
        # Only that list says what the action is about and whether its host is isolated.
        silent = None
        for page in self.fleet_held_actions_pages(oids=[self.oid], limit=500):
            for row in page["items"]:
                if (row["run_id"], row["job_id"], row["effect_id"]) == (run_id, job["job_id"], job["effect_id"]):
                    request = _job_ref(job)
                    # What is shown and what is decided must be the same.
                    _require(
                        (project("Occurrence", row["at"])[0], row["job_revision"], row["restore_hold"]["since_ms"])
                        == (request["at"], request["expected_revision"], job["restore_hold"]["since_ms"]),
                        "the action changed while this looked at it: look again",
                    )
                    return {**request, "effect_id": job["effect_id"]}, row
            if page.get("not_allowed"):
                raise WorkflowsError("denied", 403)
            silent = next((row["reason"] for row in page["unknown"]), silent)
        if silent is not None:
            raise WorkflowsError("unavailable", reason=silent)
        raise ValueError(f"the action of the step {job['at']['step_id']} is not in the list of what waits any more")

    def _held_job(self, run_id, step_id, job_id, effect_id):
        if effect_id is not None:
            validate("hash", effect_id)
        found = [
            job for job in self._jobs_in(run_id, "needs_resolution", step_id, job_id)
            if "restore_hold" in job and "effect_id" in job and effect_id in (None, job["effect_id"])
        ]
        _require(bool(found) or effect_id is None, "this action does not wait any more")
        _require(
            bool(found),
            "no action of this run waits there since a restore: see run jobs --state needs_resolution, and run jobs "
            "--state subflow for a child run that may have it",
        )
        steps = sorted({job["at"]["step_id"] for job in found})
        _require(
            len(found) == 1,
            f"{len(found)} actions wait (steps: {', '.join(steps)}). "
            + ("Choose a step" if len(steps) > 1 else "Choose a job ID from run jobs --state needs_resolution"),
        )
        return found[0]

    def update_controls(self, workflow: str, controls: dict[str, Any]) -> dict[str, Any]:
        """Change live controls of a policy, with workflow_policy.get and workflow_policy.set.

        Everything else of the policy stays as it is, so the release does not
        change and needs no new review. The write is conditional on the record
        that was read: a change by somebody else in between is a conflict, and
        nothing is written. When a file is the source of the policy (Git Sync,
        ``sync push``), change it there: the next push writes its values again.

        Args:
            workflow: Policy name.
            controls: The controls to change, by name (see LIVE_CONTROLS). None
                removes one, which brings its default back. ``monitor`` and
                ``queue`` change only the fields that are given.

        Returns:
            dict: ``controls``, all the live controls as they are now, and
                ``write``, the receipt. Without a change nothing is written,
                and ``write`` is None.

        Raises:
            ValueError: Not a live control, or a value that the policy cannot have.
            WorkflowsError: Write refused, conflict or uncertain outcome.
        """
        _require(isinstance(controls, dict) and bool(controls), "give at least one control")
        for key in controls:
            _require(key in LIVE_CONTROLS, f"not a live control. They are: {', '.join(LIVE_CONTROLS)}")
        current = self.get_record("workflow_policy", workflow)
        before = current["data"] or {}
        policy = dict(before)
        for key, value in controls.items():
            if key in ("monitor", "queue") and isinstance(value, dict):
                merged = {**(before.get(key) or {}), **value}
                value = {k: v for k, v in merged.items() if v is not None} or None
            if value is None:
                policy.pop(key, None)
            else:
                policy[key] = value
        write = None
        if canonical(policy) != canonical(before):
            _all_known("Policy", before, "policy")
            system = current["sys_mtd"]
            write = self.save_policy(
                workflow, policy, etag=system.get("etag", ""), expected_version=system.get("write_version", "")
            )
        return {"controls": {k: policy[k] for k in LIVE_CONTROLS if k in policy}, "write": write}

    def rollback_policy(
        self,
        workflow: str,
        *,
        to: str | None = None,
        back: int | None = None,
    ) -> dict[str, Any]:
        """Select a retained release again with one policy write, with workflow_policy.get and workflow_policy.set.

        The new policy is the chosen release's executable fields (package,
        profile, grants, require_review) plus the current live controls
        (paused, the max_* limits, queue, source_orgs, keep_releases,
        max_start_delay_seconds, owner, monitor, approvers),
        written conditionally on the live record's etag and write version.
        Nothing is uploaded or rebuilt: the engine accepts an intent whose
        release is still in the policy's retained history. A release outside
        it is refused with PACKAGE_MISMATCH; re-publish that commit instead.

        Args:
            workflow: Policy name.
            to: Exact release_sha256 from release_history.
            back: Go back this many releases from the live one (1 = previous).
                Without a live release there is nothing to count from: use to.

        Returns:
            dict: ``{"release": entry, "write": receipt, "status": ActivationStatus}``.
                When the write is done but the status cannot be read, status
                is ``{"workflow", "state": "unknown", "reason": error code}``.

        Raises:
            ValueError: Neither or both of to/back, or no such retained release.
            WorkflowsError: Write refused, conflict or uncertain outcome. Its
                ``release_sha256`` is the release that was chosen: to try
                again pass it as to. back counts from the live release, so
                after a write that did land it would choose another one.
        """
        _require((to is None) != (back is None), "give exactly one of to or back")
        # Read the record first: the conditional write then also covers any
        # change made while the history is read.
        current = self.get_record("workflow_policy", workflow)
        _known_controls(current["data"] or {})
        history = self.release_history(workflow)
        if to is not None:
            validate("hash", to)
            matches = [e for e in history if e["release_sha256"] == to]
            _require(bool(matches), "release is not in the retained history; re-publish it")
            entry = matches[0]
        else:
            _require(type(back) is int and back >= 1, "back must be at least 1")
            live = next((i for i, e in enumerate(history) if e["live"]), -1)
            _require(live >= 0, "no release is live; name the one to select with its release_sha256")
            _require(live + back < len(history), "not that many retained releases")
            entry = history[live + back]
        _require(not entry["live"], "that release is already live")
        system = current["sys_mtd"]
        policy = rollback_policy_document(entry["policy"], current["data"] or {})
        try:
            write = self.save_policy(
                workflow,
                policy,
                etag=system.get("etag", ""),
                expected_version=system.get("write_version", ""),
            )
        except WorkflowsError as exc:
            exc.release_sha256 = entry["release_sha256"]
            raise
        try:
            status = self.get_activation_status(workflow=workflow)
        except WorkflowsError as exc:
            status = {"workflow": workflow, "state": "unknown", "reason": exc.error_code}
        return {"release": entry, "write": write, "status": status}

    def list_reviews(
        self, *, workflow: str | None = None, cursor: str | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """List releases awaiting review with workflow.get and workflow_policy.get.

        This is list_releases with state awaiting_review: the review queue.
        can_review and blockers are evaluated for the caller.

        Args:
            workflow: Optional workflow filter.
            cursor: Previous page token.
            limit: Page size up to 100.

        Returns:
            dict: ReleasePage.

        Raises:
            WorkflowsError: Access refused.
        """
        return self.list_releases(
            state="awaiting_review", workflow=workflow, cursor=cursor, limit=limit
        )

    def fleet_activations(
        self,
        *,
        workflow: str | None = None,
        package_sha256: str | None = None,
        group_id: str | None = None,
        oids: list[str] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        health: bool = False,
        tag: str | None = None,
    ) -> dict[str, Any]:
        """List activation status across every org the caller can read, with workflow_policy.get in each.

        The service resolves the org set (explicit oids, a group's members,
        or every org the caller holds workflow_policy.get in) and filters by
        workflow, package and tag. Items are sorted by org, then workflow. An org
        whose region gave no usable answer comes back as state unknown with reason
        SITE_UNAVAILABLE, never silently omitted. With the other reasons asking
        again does not help. NOT_OPEN means that Workflows is not open in its
        region, NOT_SUPPORTED that its region cannot answer this yet (the org
        may have workflows, and nobody read them), and ORG_NOT_IN_REGION that
        the region does not have the org.

        A page may end inside an org's policies, and may be empty while still
        carrying a cursor: only a page without one is the last. When the rest
        of such an org cannot be read now, the page holds only that org, as
        unknown, and its cursor asks for the rest of that org again.
        :meth:`fleet_pages` handles both.

        With a user API key or an OAuth login this covers every org of the
        user, not only the client's org. An organization API key or a JWT
        covers the orgs it names. A ``jwt`` given to the client is never
        replaced here: when it expires the call fails as ``unauthorized``,
        unless the client has an ``on_refresh_auth`` that renews it.

        Args:
            workflow: Only this workflow name.
            package_sha256: Only policies on this package.
            group_id: Add the members of this org group.
            oids: Explicit org IDs (at most 10000).
            cursor: Previous page's opaque cursor, sent with the same filters.
            limit: Orgs per page, up to 2048.
            health: Add ``last_run_ms``, ``last_state``, ``open_alerts`` and
                ``connection_problems`` (absent when every connection can
                sign in) to each item. This also needs workflow.run.get in the org: without
                it the item has ``health_withheld``.
            tag: Only workflows whose record has this tag. An item has at most 16
                of its ``tags``, and ``tags_more`` when there are others: the
                filter looks at all of them.

        Returns:
            dict: ``{"items": [FleetActivation + optional name], "cursor"?}``.
                An unknown item has no workflow unless one was requested. The
                first page also has ``asked``, how many orgs the list is about,
                ``not_allowed``, the orgs that were left out because the caller
                lacks workflow_policy.get there, at most 1000, and
                ``not_allowed_count``, the number of all of them. An older
                service has none of the three, so it cannot tell.

        Raises:
            ValueError: Invalid filter.
            WorkflowsError: Access refused or invalid response.
        """
        body: dict[str, Any] = {}
        if workflow is not None:
            validate("id", workflow)
            body["workflow"] = workflow
        if package_sha256 is not None:
            validate("hash", package_sha256)
            body["package_sha256"] = package_sha256
        if tag is not None:
            validate("find_text", tag)
            body["tag"] = tag
        if group_id is not None:
            body["group_id"] = _oid(group_id)
        if oids is not None:
            _require(0 < len(oids) <= 10000 and len(set(oids)) == len(oids), "1-10000 unique oids")
            body["oids"] = [_oid(o) for o in oids]
        if cursor is not None:
            _require(_fleet_cursor(cursor), "invalid fleet cursor")
            body["cursor"] = cursor
        if limit is not None:
            _require(type(limit) is int and 1 <= limit <= 2048, "limit is 1-2048")
            body["limit"] = limit
        if health:
            body["health"] = True
        out = _request(
            self._fleet_client(),
            "fleet_activations",
            "POST",
            "workflows-fleet/activations",
            canonical(body),
            mutation=False,
            limit=8 << 20,
        )
        try:
            _require(isinstance(out, dict) and isinstance(out.get("items"), list))
            previous = ("", "")
            items = []
            for row in out["items"]:
                _require(isinstance(row, dict) and isinstance(row.get("name", ""), str))
                item = {k: v for k, v in row.items() if k != "name"}
                unknown = row.get("state") == "unknown"
                if unknown:
                    # The org's status is unknown: it names a workflow only
                    # when the request did, and never a package or release.
                    _require(row.get("workflow") == workflow)
                    _require(not _FLEET_KNOWN & row.keys())
                    item.setdefault("workflow", "unknown")
                project("FleetActivation", item)
                items.append(row)
                _oid(row["oid"])
                position = (row["oid"], row.get("workflow", ""))
                _require(previous < position)
                previous = position
                _require(workflow is None or row["workflow"] == workflow)
                _require(package_sha256 is None or unknown or row.get("package_sha256") == package_sha256)
            _reached(out, oids, group_id, items)
            page = {**{k: v for k, v in out.items() if k != "cursor"}, "items": items}
            following = out.get("cursor") or None
            if following is not None:
                _require(_fleet_cursor(following))
                _require(following != cursor)
                page["cursor"] = following
        except (TypeError, ValueError):
            raise WorkflowsError("invalid_response") from None
        return page

    def _fleet_client(self):
        client = self._org.client
        if client._given_jwt is not None:
            # The caller chose this identity, and only the caller can renew it.
            return client if client._on_refresh_auth is not None else _GivenAuth(client)
        if client._oauth_creds is None and (client._uid is None or client._api_key is None):
            return client
        if self._fleet_auth is None:
            self._fleet_auth = _FleetAuth(client)
        return self._fleet_auth

    def fleet_pages(self, *, max_pages: int = 1000, **query: Any) -> Iterator[dict[str, Any]]:
        """Follow the fleet cursor to the last page, with workflow_policy.get in each org.

        When the site of an org that a page ended inside does not answer, the
        rest of that org is asked for again, after waits of 1, 2 and 4 seconds.
        If it answers, no page lists the org as unknown for this. If it does
        not, the service moves on to the other orgs. The org is then asked for
        once more from where it stopped, and a page lists it as unknown unless
        that request shows that it answered. When max_pages or a failed request
        ends the walk before that, the last page lists the org as unknown, and
        its cursor resumes the walk from there. If the service does not move
        on, a last page lists the org as unknown and the walk stops with a
        retryable error: resume later from that page's cursor. An org can be
        listed as unknown more than once.

        The walk raises after the last page: keep the items and the cursor of
        each page as it comes. ``list()`` loses them all when a request fails.

        Each unreachable org can cost a wait and extra requests. For a walk of
        many orgs leave ``limit`` at its default: a small limit spreads the
        unreachable orgs over many pages, which is slow and uses up the API's
        request quota.

        Args:
            max_pages: The most pages to yield. When more remain, the walk
                stops with ``page_limit_reached``, and the last page's cursor
                resumes it.
            **query: The arguments of fleet_activations.

        Yields:
            dict: One page of fleet_activations.

        Raises:
            ValueError: Invalid filter.
            WorkflowsError: ``unavailable`` when a site does not answer,
                ``page_limit_reached`` or a failed request.
        """
        # An unknown org that was not yielded, and the cursor that asks for
        # the rest of it from the start.
        held: dict[str, Any] | None = None
        resume = None
        # The pages of the walk, without those that are asked for again.
        pages = tries = 0
        # A page of the walk takes a few requests at most. More means that the
        # service never moves on.
        for _ in range(10 * (max_pages + 1)):
            if pages >= max_pages:
                break
            cursor = query.get("cursor")
            try:
                page = self.fleet_activations(**query)
            except WorkflowsError:
                if held is not None:
                    yield {"items": [held], "cursor": cursor}
                raise
            if held is not None and not page["items"] and "cursor" in page:
                # The rest of the held org may still follow. The service counts
                # its retries anew from here.
                pages += 1
                tries = 0
                query["cursor"] = page["cursor"]
                continue
            if held is not None and (not page["items"] or page["items"][0]["oid"] != held["oid"]):
                # The walk moved past the held org. Either it has nothing more,
                # or it still did not answer: only asking again tells.
                again = {**query, "cursor": resume}
                try:
                    answer = self.fleet_activations(**again)
                except WorkflowsError:
                    yield {"items": [held], "cursor": cursor}
                    raise
                oid = _fleet_retries(again, answer)
                if oid is None:
                    # The answer covers everything after the held org's cursor,
                    # so it replaces the page. It may lead to a cursor used
                    # before.
                    page = answer
                elif oid <= held["oid"]:
                    # The org itself, or one before it when the cursor points
                    # there: nothing says that the held org has answered.
                    pages += 1
                    yield {"items": [held], "cursor": cursor}
                    if pages == max_pages:
                        held = None
                        break
                held = None
            if _fleet_retries(query, page) is not None:
                if held is None:
                    held, resume, tries = page["items"][0], cursor, 0
                if tries == len(_FLEET_RETRY_WAITS):
                    yield {"items": [held], "cursor": resume}
                    raise WorkflowsError("unavailable", reason="SITE_UNAVAILABLE", retryable=True)
                time.sleep(_FLEET_RETRY_WAITS[tries])
                tries += 1
                query["cursor"] = page["cursor"]
                continue
            held = None  # it answered, or this page says it did not
            pages += 1
            yield page
            if "cursor" not in page:
                return
            query["cursor"] = page["cursor"]
        if held is not None:
            # The budget ended before the org answered. The cursor is the
            # position that the walk reached, so that resuming always makes
            # progress.
            yield {"items": [held], "cursor": query["cursor"]}
        raise WorkflowsError("page_limit_reached")


def _job_ref(job):
    # A request may hold known fields only.
    at, _ = project("Occurrence", job["at"])
    return {"job_id": job["job_id"], "at": at, "expected_revision": job["revision"]}


# The policy fields that never change a release.
LIVE_CONTROLS = (
    "paused",
    "max_active",
    "max_starts_per_hour",
    "max_events_per_hour",
    "max_events_per_source_hour",
    "queue",
    "source_orgs",
    "keep_releases",
    "max_start_delay_seconds",
    "owner",
    "monitor",
    "approvers",
)


def _known_controls(live_policy):
    """Refuse a rollback from a policy with a field that can be a live control of a later version

    An unknown field inside one that comes from the release anyway is no loss.
    """
    released = DEFS["Policy"]["properties"].keys() - set(LIVE_CONTROLS)
    _all_known("Policy", {k: v for k, v in live_policy.items() if k not in released}, "policy")


def rollback_policy_document(release_policy: dict, live_policy: dict) -> dict[str, Any]:
    """Combine a retained release's executable fields with today's live controls.

    Args:
        release_policy: The ``policy`` of a ReleaseHistoryEntry.
        live_policy: The current workflow_policy record data.

    Returns:
        dict: A complete version 3 policy ready for save_policy.

    Raises:
        ValueError: The result is not a valid policy, or the current one has
            a field that this version does not know. It may be a live control,
            such as who may decide, that the rollback would lose.
    """
    _require(isinstance(release_policy, dict) and isinstance(live_policy, dict), "invalid policy")
    _known_controls(live_policy)
    policy = {k: v for k, v in release_policy.items() if k not in LIVE_CONTROLS}
    policy.update({k: live_policy[k] for k in LIVE_CONTROLS if k in live_policy})
    policy.setdefault("version", 3)
    validate("Policy", policy)
    _policy(policy)
    _settings(policy)
    return policy
