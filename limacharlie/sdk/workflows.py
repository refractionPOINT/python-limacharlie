"""Workflows v2 packages, releases, durable runs and evidence.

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
from typing import Any
from urllib.parse import unquote_plus, urlencode

from ..workflow.contract import DEFS, ROUTES, canonical, loads, validate
from ._workflow_http import WorkflowsError, _request
from ._workflow_packages import Packages
from ._workflow_wire import (
    _oid,
    _prepare,
    _release,
    _require,
    _response_limit,
    _reviewed_policy,
    _text,
    _verify,
)
from .hive import _split_listing
from .organization import Organization

_HIVES = {
    "workflow",
    "workflow_policy",
    "workflow_connection",
    "workflow_library",
    "workflow_table",
}
_CREATE_ONLY = "create-only: the record must not exist"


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


def _write_receipt(receipt, hive, oid, name, previous):
    def opaque(value):
        return isinstance(value, str) and 0 < len(value.encode()) <= 128 and value.strip() == value

    _require(set(receipt) == {"record_id", "etag", "write_version"})
    _require(opaque(receipt["etag"]) and receipt["etag"] != _CREATE_ONLY)
    _require(opaque(receipt["write_version"]) and receipt["write_version"] != previous)
    identity = receipt["record_id"]
    _require(isinstance(identity, dict) and set(identity) == {"hive", "name", "guid"})
    _require(identity["name"] == name and opaque(identity["guid"]))
    _require(identity["hive"] == {"name": hive, "partition": oid})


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
# Mirror legion_config_hive ec202377. Conservative name matching protects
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
            _require(library or _lower(key) not in _RESERVED, "policy field in config")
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


def _library(name, data):
    _require(isinstance(data.get("content"), str), "expected JSON library content")
    _require(len(data["content"].encode()) <= 256 << 10, "library content too large")
    content = loads(data["content"])
    _require(isinstance(content, dict), "expected library object")
    _config(content, library=True)
    if data.get("kind") == "tests":
        _require(
            set(content) == {"version", "artifact_sha256", "suite_sha256"}
            and data.get("workflow") == name,
            "expected a package suite reference",
        )
        validate("two", content["version"])
        validate("hash", content["artifact_sha256"])
        validate("hash", content["suite_sha256"])


def _candidate(data, oid):
    _require(
        isinstance(data, dict)
        and set(data) == {"version", "candidate_artifact_sha256", "profiles"},
        "expected a v2 workflow candidate",
    )
    validate("two", data["version"])
    validate("hash", data["candidate_artifact_sha256"])
    profiles = data["profiles"]
    _require(isinstance(profiles, dict) and len(profiles) <= 32, "expected at most 32 profiles")
    for name, profile in profiles.items():
        validate("id", name)
        _require(
            isinstance(profile, dict)
            and len(canonical(profile)) <= 65536
            and profile.keys() <= {"config", "connections", "tables", "children", "targets"},
            "invalid profile",
        )
        for kind, values in profile.items():
            _require(isinstance(values, dict), "expected a profile map")
            if kind == "config":
                _config(values)
                continue
            for alias, value in values.items():
                validate("id", alias)
                if kind == "targets":
                    _require(_oid(value) != oid, "target cannot be this organization")
                else:
                    validate("hash" if kind == "children" else "id", value)


def webhook_headers(
    secret: bytes,
    oid: str,
    workflow: str,
    delivery_id: str,
    body: bytes,
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Sign the exact webhook input without sending it.

    Args:
        secret: Raw secret bytes, at least 32 bytes.
        oid: Canonical organization ID.
        workflow: Workflow slug.
        delivery_id: Stable unique delivery ID.
        body: UTF-8 JSON object bytes.
        timestamp: Unix seconds, defaulting to now.

    Returns:
        dict: Headers for this exact body and destination.

    Raises:
        ValueError: Invalid input, timestamp, identifier or key.
    """
    _oid(oid)
    validate("id", workflow)
    ts = int(time.time()) if timestamp is None else timestamp
    _require(
        type(ts) is int
        and 0 < ts < 10**12
        and len(secret) >= 32
        and re.fullmatch("[A-Za-z0-9_-]{1,128}", delivery_id)
        and len(body) <= 65536
        and isinstance(loads(body), dict),
        "invalid webhook parameters",
    )
    signature = hmac.new(
        secret, f"{ts}.{oid}.{workflow}.{delivery_id}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Workflow-Id": delivery_id,
        "X-Workflow-Timestamp": str(ts),
        "X-Workflow-Signature": signature,
    }


class Workflows(Packages):
    """Use an organization's explicit grants for the public Workflows v2 APIs"""

    def __init__(self, org: Organization):
        self._org = org
        self._oid = _oid(org.oid)

    @property
    def oid(self) -> str:
        """Return the immutable organization scope"""
        return self._oid

    def _invoke(self, operation: str, request: dict[str, Any], *, timeout: float = 40) -> Any:
        route = ROUTES[operation]
        _require(self._org.oid == self.oid, "organization changed")
        path, body, headers = _prepare(operation, self.oid, request)
        client = None if operation == "start_webhook_run" else self._org.client
        out = _request(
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
        try:
            _verify(operation, self.oid, request, out)
        except ValueError:
            raise WorkflowsError(
                "outcome_unknown" if route["mutation"] else "invalid_response"
            ) from None
        return out

    def pages(
        self, operation: str, *, max_pages: int = 100, **query: Any
    ) -> Iterator[dict[str, Any]]:
        """Follow opaque result cursors without inferring completeness from page length.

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
                if (
                    health_snapshot is not None and snapshot != health_snapshot
                    or health_runs & ids
                ):
                    raise WorkflowsError("invalid_response")
                health_snapshot = snapshot
                health_runs.update(ids)
            cursor = result.get("cursor")
            yield result
            if not cursor:
                return
            query["cursor"] = cursor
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
            try:
                _write_receipt(receipt, hive, self.oid, name, expected_version)
            except ValueError:
                raise WorkflowsError("outcome_unknown") from None
        return receipt

    def save_workflow(
        self,
        name: str,
        artifact_sha256: str,
        profiles: dict[str, dict],
        *,
        etag: str,
        expected_version: str,
    ) -> dict[str, Any]:
        """Save only the candidate with workflow.set. Leave existing grants and metadata untouched.

        Args:
            name: Workflow slug.
            artifact_sha256: Exact candidate digest.
            profiles: Requested non-secret tenant bindings by profile.
            etag: Observed source etag or 0 for create only.
            expected_version: Observed sys_mtd.write_version, or an empty string for creation.

        Returns:
            dict: Committed record identity, etag and new write_version.

        Raises:
            ValueError: Invalid candidate or precondition.
            WorkflowsError: Authorization failure, conflict or uncertain result.
        """
        data = {"version": 2, "candidate_artifact_sha256": artifact_sha256, "profiles": profiles}
        _candidate(data, self.oid)
        return self._write("workflow", name, data, etag, expected_version)

    def pin_policy(self, release: dict, *, etag: str, expected_version: str) -> dict[str, Any]:
        """Apply the complete prepared policy once under its original CAS.

        Requires workflow_policy.get, workflow_policy.set and secret.get on
        affected Secrets. Re-prepare after review or an intervening edit.

        Args:
            release: Fresh prepare_release result with the reviewed proof and revision.
            etag: Independently observed policy etag used in preparation, or 0 for creation.
            expected_version: Version from that same Hive read, or an empty string for creation.

        Returns:
            dict: Committed record identity, etag and write_version. Reconcile separately.

        Raises:
            ValueError: Missing, blocked or inconsistent preparation.
            WorkflowsError: Gate, authorization or CAS conflict. No automatic retry.
        """
        _version_precondition(etag, expected_version)
        validate("Release", release)
        _release(release)
        _require(
            release["state"] == "prepared"
            and not release["blockers"]
            and release["policy_etag"] == etag,
            "need a fresh, unblocked preparation with matching etag",
        )
        live = self.get_release(release_sha256=release["release_sha256"])
        # get_release reports the historical etag. Only the independent CAS
        # base supplied to prepare_release is authoritative for this write.
        # Staged releases cannot become active until this CAS. No other
        # blocker (especially review_required) authorizes a policy write.
        eligible = (live["state"] == "ready" and not live["blockers"]) or (
            live["state"] == "blocked" and live["blockers"] == ["not_active"]
        )
        if (
            not eligible
            or _reviewed_policy(live["policy"]) != _reviewed_policy(release["policy"])
            or any(
                live[k] != release[k]
                for k in (
                    "revision",
                    "proof_sha256",
                    "workflow",
                    "artifact_sha256",
                    "bindings_sha256",
                    "grant_ceiling_sha256",
                    "gate_policy_sha256",
                )
            )
        ):
            raise WorkflowsError("release_conflict", 409)
        return self._write(
            "workflow_policy", release["workflow"], release["policy"], etag, expected_version
        )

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
                    _require(
                        isinstance(data[field], str)
                        and re.fullmatch(r"hive://secret/[^/?#\s]+", data[field]),
                        "expected a Hive Secret reference",
                    )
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
