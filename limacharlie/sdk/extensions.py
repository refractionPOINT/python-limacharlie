"""Extensions SDK for LimaCharlie v2."""

from __future__ import annotations

import base64
import gzip
import json
from typing import Any, TYPE_CHECKING
from urllib.parse import urlencode

if TYPE_CHECKING:
    from .organization import Organization


class Extensions:
    """Extension subscription and request management."""

    def __init__(self, org: Organization) -> None:
        self._org = org

    def list_subscribed(self) -> dict[str, Any]:
        """List all extensions the organization is subscribed to."""
        return self._org.client.request("GET", f"orgs/{self._org.oid}/subscriptions")

    def subscribe(self, name: str) -> dict[str, Any]:
        """Subscribe the organization to an extension.

        Args:
            name: Extension name.

        Returns:
            dict: API response.
        """
        return self._org.client.request(
            "POST", f"orgs/{self._org.oid}/subscription/extension/{name}", params={}
        )

    def unsubscribe(self, name: str) -> dict[str, Any]:
        """Unsubscribe the organization from an extension.

        Args:
            name: Extension name.

        Returns:
            dict: API response.
        """
        return self._org.client.request(
            "DELETE", f"orgs/{self._org.oid}/subscription/extension/{name}", params={}
        )

    def rekey(self, name: str) -> dict[str, Any]:
        """Rotate the API key for an extension subscription.

        Args:
            name: Extension name.

        Returns:
            dict: API response.
        """
        return self._org.client.request(
            "PATCH", f"orgs/{self._org.oid}/subscription/extension/{name}", params={}
        )

    def get_all(self) -> dict[str, Any]:
        """List all available extensions."""
        return self._org.client.request("GET", "extension/definition", params={})

    def get(self, name: str) -> dict[str, Any]:
        """Get extension details."""
        return self._org.client.request("GET", f"extension/definition/{name}")

    def get_schema(self, name: str) -> dict[str, Any]:
        """Get extension schema."""
        return self._org.client.request(
            "GET", f"extension/schema/{name}",
            query_params={"oid": self._org.oid},
        )

    def create(self, ext_obj: dict[str, Any]) -> dict[str, Any]:
        """Create an extension."""
        return self._org.client.request(
            "POST", "extension/definition", params={},
            raw_body=json.dumps(ext_obj).encode(),
            content_type="application/json",
        )

    def update(self, ext_obj: dict[str, Any]) -> dict[str, Any]:
        """Update an extension."""
        return self._org.client.request(
            "PUT", "extension/definition", params={},
            raw_body=json.dumps(ext_obj).encode(),
            content_type="application/json",
        )

    def delete(self, name: str) -> dict[str, Any]:
        """Delete an extension."""
        return self._org.client.request("DELETE", f"extension/definition/{name}")

    def request(self, extension_name: str, action: str, data: dict[str, Any] | None = None,
                is_impersonated: bool = False, unwrap: bool = False, *, single_attempt: bool = False,
                impersonator_jwt: str | None = None) -> dict[str, Any]:
        """Call an extension.

        Args:
            extension_name: Extension name.
            action: Action to invoke.
            data: Request data dict.
            is_impersonated: If True, impersonate the caller.
            single_attempt: Use direct transport. Only a rejected JWT permits one resend.
            unwrap: If True, return just the ``data`` field of the
                extension's ``common.Response`` envelope (``{data, error,
                retry}``) instead of the whole envelope. Application-level
                errors (non-empty ``error``) are surfaced as a non-200 by
                the API gateway and therefore raise before reaching here,
                so unwrap is safe on the success path. Defaults to
                ``False`` to preserve byte-compatibility with existing
                callers; new typed SDK wrappers should opt in.
            impersonator_jwt: With is_impersonated, the token that the
                extension acts with, such as one for several organizations.
                None is the client's own token. Not for single_attempt.

        Returns:
            dict: Extension response (envelope or unwrapped ``data``).
        """
        if impersonator_jwt is not None and (single_attempt or not is_impersonated):
            raise ValueError("impersonator_jwt needs is_impersonated, and does not go with single_attempt")
        if data is None:
            data = {}
        params: dict[str, Any] = {
            "oid": self._org.oid,
            "action": action,
            "gzdata": base64.b64encode(gzip.compress(json.dumps(data).encode())),
        }
        client = self._org.client
        path = f"extension/request/{extension_name}"
        if single_attempt:
            from ._workflow_http import _request

            def form(jwt):
                fields = dict(params, impersonator_jwt=jwt) if is_impersonated else params
                return urlencode(fields).encode()

            resp = _request(
                client, "extension", "POST", path, form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                mutation=(extension_name, action) != ("ext-infrastructure", "fetch"),
                limit=64 << 20, timeout=client._timeout or 40,
            )
        else:
            if impersonator_jwt is not None:
                params["impersonator_jwt"] = impersonator_jwt
            elif is_impersonated:
                if client._jwt is None:
                    client.refresh_jwt()
                params["impersonator_jwt"] = client._jwt
            resp = client.request("POST", path, params=params)
        if unwrap and isinstance(resp, dict) and "data" in resp:
            return resp["data"]
        return resp
