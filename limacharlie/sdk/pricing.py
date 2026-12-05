"""Pricing SDK for LimaCharlie.

Wraps the Pricing API, which reports what LimaCharlie costs for a given
audience:

* **public**: list prices, no credentials needed.
* **user**: the prices that apply to the signed-in user (for example a
  Builder Program tier or a custom plan tied to their email domain), i.e.
  what a new organization they create would pay.
* **org**: the prices an organization actually pays today, with its active
  discounts. Needs ``org.get`` and ``billing.ctrl`` on the organization.

Every audience can also turn a set of product quantities into a monthly
estimate. Money values in responses are decimal strings in dollars; keep them
as strings and use ``decimal.Decimal`` for arithmetic.
"""

from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

from ..errors import ApiError, ValidationError

if TYPE_CHECKING:
    from ..client import Client
    from .organization import Organization


_BAD_REQUEST_HINT = "List product keys with 'limacharlie pricing show'. Regions: usa, europe, canada, india, uk, australia."


class Pricing:
    """Read prices and estimate monthly cost through the Pricing API.

    Usage:
        # Anonymous list prices, no credentials needed.
        prices = Pricing.anonymous().get_public(region="europe")

        # The signed-in user's prices, and the org's prices.
        pricing = Pricing(client)
        mine = pricing.get_user()
        paid = pricing.get_org()
        quote = pricing.estimate_org({"edr": 500, "telemetry": 200})
    """

    def __init__(self, client: Client, oid: str | None = None) -> None:
        """Create a pricing helper.

        Args:
            client: API client. For the ``public`` calls it may carry no
                credentials; ``get_user`` needs user credentials (a user API
                key with a uid, or OAuth); the ``org`` calls need an
                organization.
            oid: Organization ID for the ``org`` calls. Defaults to the
                client's own organization.
        """
        self._client = client
        self._oid = oid

    @classmethod
    def anonymous(cls, **client_kwargs: Any) -> Pricing:
        """Create a helper that needs no credentials.

        The public calls never send an ``Authorization`` header, so this
        works with nothing configured.

        Args:
            **client_kwargs: Extra keyword arguments for ``Client`` (for
                example ``print_debug_fn`` or ``timeout``).

        Returns:
            Pricing: A helper for ``get_public`` and ``estimate_public``.
        """
        from ..client import Client

        return cls(Client(**client_kwargs))

    @classmethod
    def from_org(cls, org: Organization) -> Pricing:
        """Create a helper for an organization.

        Args:
            org: The organization whose client and OID are used.

        Returns:
            Pricing: A helper for all calls.
        """
        return cls(org.client, oid=org.oid)

    @property
    def client(self) -> Client:
        """The underlying API client."""
        return self._client

    @property
    def oid(self) -> str | None:
        """The organization the ``org`` calls target."""
        return self._oid or self._client.oid

    def _org_oid(self) -> str:
        oid = self.oid
        if not oid or oid == "-":
            raise ValidationError(
                "An organization ID is required for organization pricing.",
                suggestion=(
                    "Pass --oid <OID>, set LC_OID, or run 'limacharlie auth use-org <OID>'. "
                    "Use the public or user view for pricing that needs no organization."
                ),
            )
        return oid

    # -- GET /pricing -------------------------------------------------------

    def get_public(self, region: str | None = None) -> dict[str, Any]:
        """Get public list prices without sending credentials.

        Args:
            region: Datacenter region (``usa``, ``europe``, ``canada``,
                ``india``, ``uk`` or ``australia``). The API defaults to
                ``usa``.

        Returns:
            dict: ``context``, ``currency``, ``generated_at``, ``products``,
            ``programs``, ``discounts`` and ``billing_model``.

        Raises:
            ValidationError: If the region is unknown (the message lists the
                valid values).
            ApiError: If the catalog is unavailable (503).
        """
        return self._call("GET", "pricing", query_params=self._region_qp(region), is_no_auth=True)

    def get_user(self, region: str | None = None) -> dict[str, Any]:
        """Get the prices that apply to the signed-in user.

        Sends a minimal user token (no organization). An organization API key
        is not a user token: the API answers with public prices
        (``context.kind`` is ``public``) for it.

        Args:
            region: Datacenter region. The API defaults to ``usa``.

        Returns:
            dict: Same shape as ``get_public``; ``context.kind`` is ``user``.

        Raises:
            AuthenticationError: If the credentials are invalid or expired.
            ValidationError: If the region is unknown.
            ApiError: If the catalog is unavailable (503).
        """
        return self._call(
            "GET", "pricing", query_params=self._region_qp(region),
            is_no_auth=True, extra_headers=self._user_auth_header(),
        )

    def get_org(self) -> dict[str, Any]:
        """Get the prices the organization pays today.

        Needs ``org.get`` and ``billing.ctrl``. Active discounts are listed in
        ``discounts`` and are not taken off the product prices.

        Returns:
            dict: Same shape as ``get_public``; ``context.kind`` is ``org``.

        Raises:
            ValidationError: If no organization ID is available.
            PermissionDeniedError: If the caller lacks the permissions.
        """
        return self._call("GET", f"orgs/{self._org_oid()}/pricing")

    # -- POST /pricing/estimate --------------------------------------------

    def estimate_public(self, quantities: dict[str, float | int], region: str | None = None) -> dict[str, Any]:
        """Estimate a monthly cost at public list prices.

        Args:
            quantities: Product key to monthly quantity (keys come from
                ``get_public``).
            region: Datacenter region. The API defaults to ``usa``.

        Returns:
            dict: ``lines``, ``subtotal``, ``discounts``, ``total``,
            ``monthly_minimum`` and ``disclaimer``.

        Raises:
            ValidationError: If a product key or the region is unknown (the
                message lists the valid values).
        """
        return self._call(
            "POST", "pricing/estimate", raw_body=self._estimate_body(quantities, region),
            content_type="application/json", is_no_auth=True,
        )

    def estimate_user(self, quantities: dict[str, float | int], region: str | None = None) -> dict[str, Any]:
        """Estimate a monthly cost at the signed-in user's prices.

        Args:
            quantities: Product key to monthly quantity.
            region: Datacenter region. The API defaults to ``usa``.

        Returns:
            dict: Same shape as ``estimate_public``; ``context.kind`` is ``user``.

        Raises:
            AuthenticationError: If the credentials are invalid or expired.
            ValidationError: If a product key or the region is unknown.
        """
        return self._call(
            "POST", "pricing/estimate", raw_body=self._estimate_body(quantities, region),
            content_type="application/json", is_no_auth=True,
            extra_headers=self._user_auth_header(),
        )

    def estimate_org(self, quantities: dict[str, float | int], region: str | None = None) -> dict[str, Any]:
        """Estimate a monthly cost at the organization's prices.

        Needs ``org.get`` and ``billing.ctrl``. Active discounts and the
        organization's actual sensor quota are applied.

        Args:
            quantities: Product key to monthly quantity.
            region: Optional datacenter region, sent as given.

        Returns:
            dict: Same shape as ``estimate_public``; ``context.kind`` is ``org``.

        Raises:
            ValidationError: If no organization ID is available.
            PermissionDeniedError: If the caller lacks the permissions.
            ValidationError: If a product key is unknown.
        """
        return self._call(
            "POST", f"orgs/{self._org_oid()}/pricing/estimate",
            raw_body=self._estimate_body(quantities, region), content_type="application/json",
        )

    # -- helpers -------------------------------------------------------------

    def _call(self, verb: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """Send a request, turning the API's 400 answers into ValidationError.

        The API answers 400 for an unknown region or product key and puts the
        valid values in the message, so that message is shown as is.
        """
        try:
            return self._client.request(verb, url, **kwargs)
        except ApiError as e:
            if e.status_code == 400:
                body = e.response_body
                message = body.get("error") if isinstance(body, dict) else None
                err = ValidationError(str(message or body or "Bad request."), suggestion=_BAD_REQUEST_HINT, code=400)
                err.response_body = body
                raise err from e
            raise

    @staticmethod
    def _region_qp(region: str | None) -> dict[str, str] | None:
        return {"region": region} if region else None

    @staticmethod
    def _estimate_body(quantities: dict[str, float | int], region: str | None) -> bytes:
        if not isinstance(quantities, dict) or not quantities:
            raise ValidationError(
                "At least one product quantity is required.",
                suggestion="Pass quantities like {'edr': 500, 'telemetry': 200}; list keys with 'limacharlie pricing show'.",
            )
        body: dict[str, Any] = {"quantities": quantities}
        if region:
            body["region"] = region
        return json.dumps(body).encode()

    def _user_auth_header(self) -> dict[str, str]:
        """Mint a minimal user token for one call, leaving the client's own token alone."""
        return {"Authorization": f"Bearer {self._client.mint_jwt(oid='-')}"}
