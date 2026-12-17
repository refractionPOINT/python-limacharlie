"""Workflows v2 packages, releases, durable runs and evidence.

Every generated method documents its complete gateway grants. All mutations
are single attempts. A 202 receipt means accepted. Use the returned ID to
inspect progress. After a conflict refresh and review the proposal again.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode

from ..workflow.contract import DEFS, ROUTES, canonical, loads, validate
from ._workflow_http import WorkflowsError, _request
from ._workflow_packages import Packages
from ._workflow_wire import _oid, _prepare, _release, _require, _response_limit, _text, _verify
from .hive import Hive
from .organization import Organization

_HIVES = {"workflow", "workflow_policy", "workflow_connection", "workflow_library", "workflow_table"}
_CREATE_ONLY = "create-only: the record must not exist"
_RESERVED = set(DEFS["Policy"]["properties"]) - {"version"} | {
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
_SENSITIVE = re.compile(
    r"authorization|password|passwd|passphrase|secret|token|api[_-]?key|cookie|credential|private[_-]?key|^(jwt|auth|oauth|session|signature)$",
    re.I,
)


def _config(value):
    if isinstance(value, dict):
        for key, child in value.items():
            _require(
                key.lower() not in _RESERVED and not _SENSITIVE.search(key),
                "credential or policy field in config",
            )
            _config(key)
            _config(child)
    elif isinstance(value, list):
        for item in value:
            _config(item)
    elif isinstance(value, str):
        _require(
            not re.search(
                r"hive://secret/|(?:^|\s)(?:bearer|basic)\s+\S|-----BEGIN .*PRIVATE KEY|://[^/\s]+@",
                value,
                re.I,
            ),
            "credential in candidate config",
        )
    elif value is None:
        raise ValueError("null in candidate config")


def _candidate(data, oid):
    _require(
        isinstance(data, dict) and set(data) == {"version", "candidate_artifact_sha256", "profiles"},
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
    secret: bytes, oid: str, workflow: str, delivery_id: str, body: bytes, *, timestamp: int | None = None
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
            raise WorkflowsError("outcome_unknown" if route["mutation"] else "invalid_response") from None
        return out

    def pages(self, operation: str, *, max_pages: int = 100, **query: Any) -> Iterator[dict[str, Any]]:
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
        if operation not in ROUTES or "cursor" not in DEFS[ROUTES[operation]["request"]]["properties"]:
            raise ValueError("expected paginated workflow read")
        seen = set()
        for _ in range(max_pages):
            cursor = query.get("cursor")
            if cursor in seen:
                raise WorkflowsError("repeated_cursor")
            seen.add(cursor)
            result = self._invoke(operation, query)
            cursor = result.get("cursor")
            yield result
            if not cursor:
                return
            query["cursor"] = cursor
        raise WorkflowsError("page_limit_reached")

    def _hive(self, hive, name=None):
        _require(hive in _HIVES and self._org.oid == self.oid, "invalid workflow hive or organization")
        if name is not None:
            validate("id", name)
        return Hive(self._org, hive)

    def list_records(self, hive: str, *, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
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
        records, after = self._hive(hive).list_page(limit=limit, cursor=cursor)
        return {"records": {name: record.to_dict() for name, record in records.items()}, "cursor": after}

    def get_record(self, hive: str, name: str) -> dict[str, Any]:
        """Read data and metadata with workflow.get or workflow_policy.get.

        Args:
            hive: Workflows hive name.
            name: Record slug.

        Returns:
            dict: Data, user metadata and system metadata with etag.

        Raises:
            ApiError: Hive access failed or record absent.
        """
        return self._hive(hive, name).get(name).to_dict()

    def _write(self, hive, name, data, etag):
        self._hive(hive, name)
        _text(etag)
        _require(etag != _CREATE_ONLY, "use 0 explicitly for create only")
        form = urlencode({"data": canonical(data), "etag": _CREATE_ONLY if etag == "0" else etag}).encode()
        return _request(
            self._org.client,
            "hive",
            "POST",
            f"hive/{hive}/{self.oid}/{name}/data",
            form,
            mutation=True,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    def save_workflow(
        self, name: str, artifact_sha256: str, profiles: dict[str, dict], *, etag: str
    ) -> dict[str, Any]:
        """Save only the candidate with workflow.set. Leave existing grants and metadata untouched.

        Args:
            name: Workflow slug.
            artifact_sha256: Exact candidate digest.
            profiles: Requested non-secret tenant bindings by profile.
            etag: Observed source etag or 0 for create only.

        Returns:
            dict: Hive write result.

        Raises:
            ValueError: Invalid candidate or precondition.
            WorkflowsError: Authorization failure, conflict or uncertain result.
        """
        data = {"version": 2, "candidate_artifact_sha256": artifact_sha256, "profiles": profiles}
        _candidate(data, self.oid)
        return self._write("workflow", name, data, etag)

    def pin_policy(self, release: dict, *, etag: str) -> dict[str, Any]:
        """Apply the complete prepared policy once under its original CAS.

        Requires workflow_policy.get, workflow_policy.set and secret.get on
        affected Secrets. Re-prepare after review or an intervening edit.

        Args:
            release: Fresh prepare_release result with the reviewed proof and revision.
            etag: Independently observed policy etag used in preparation, or 0 for creation.

        Returns:
            dict: Hive result. Reconcile scheduling separately with the new etag.

        Raises:
            ValueError: Missing, blocked or inconsistent preparation.
            WorkflowsError: Gate, authorization or CAS conflict. No automatic retry.
        """
        validate("Release", release)
        _release(self.oid, release)
        _require(
            release["state"] == "prepared" and not release["blockers"] and release["policy_etag"] == etag,
            "need a fresh, unblocked preparation with matching etag",
        )
        live = self.get_release(release_sha256=release["release_sha256"])
        # get_release reports the historical etag. Only the independent CAS
        # base supplied to prepare_release is authoritative for this write.
        if (
            live["state"] != "ready"
            or live["blockers"]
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
        return self._write("workflow_policy", release["workflow"], release["policy"], etag)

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
            hive in {"workflow_library", "workflow_connection", "workflow_table"} and isinstance(data, dict),
            "expected a library, connection or table",
        )
        if hive == "workflow_library":
            _require(isinstance(data.get("content"), str), "expected JSON library content")
            content = loads(data["content"])
            _require(isinstance(content, dict), "expected library object")
            if data.get("kind") == "tests":
                _require(
                    set(content) == {"version", "artifact_sha256", "suite_sha256"}
                    and data.get("workflow") == name,
                    "expected a package suite reference",
                )
                validate("two", content["version"])
                validate("hash", content["artifact_sha256"])
                validate("hash", content["suite_sha256"])
        if hive == "workflow_connection":
            for field in ("secret", "test_secret"):
                if field in data:
                    _require(
                        isinstance(data[field], str)
                        and re.fullmatch(r"hive://secret/[^/?#\s]+", data[field]),
                        "expected a Hive Secret reference",
                    )
        return self._write(hive, name, data, etag)

    def delete_record(self, hive: str, name: str) -> dict[str, Any]:
        """Explicitly delete a named record with workflow.del or workflow_policy.del.

        Args:
            hive: Workflows hive.
            name: Record slug. Hive deletes have no CAS precondition.

        Returns:
            dict: Hive delete result.

        Raises:
            WorkflowsError: Access denied, record absent or deletion outcome uncertain.
        """
        self._hive(hive, name)
        return _request(
            self._org.client, "hive", "DELETE", f"hive/{hive}/{self.oid}/{name}", None, mutation=True
        )
