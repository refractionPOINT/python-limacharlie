"""Users SDK for LimaCharlie v2."""

from __future__ import annotations

import time
import uuid
from http.client import HTTPException
from json import loads as _json_loads
from typing import Any, Callable, TYPE_CHECKING

from ..errors import ApiError, AuthenticationError, LimaCharlieError, ValidationError

if TYPE_CHECKING:
    from .organization import Organization

# A minted user token lives an hour; renew well before that in a long batch.
_USER_JWT_TTL_SECONDS = 1800

#: Roles the API accepts when adding a user to an organization.
ROLES = ("Owner", "Administrator", "Operator", "Viewer", "Basic")


def is_email_address(value: str) -> bool:
    """Return whether a value looks like an email address (one ``@``, text on both sides, no whitespace)."""
    local, sep, domain = value.partition("@")
    return bool(sep and local and domain and "@" not in domain and not any(c.isspace() for c in value))


class Users:
    """User management for a LimaCharlie organization."""

    def __init__(self, org: Organization) -> None:
        self._org = org
        # One user token is reused for a batch of invites, and so is a
        # refusal to mint one (the credentials will not change mid-batch).
        self._user_jwt: str | None = None
        self._user_jwt_error: LimaCharlieError | None = None
        self._user_jwt_at = 0.0

    def list(self) -> dict[str, Any]:
        """List all users in the organization."""
        return self._org.get_users()

    def create_account(self, email: str) -> dict[str, Any]:
        """Create a LimaCharlie account for an email and send a set-password link.

        This is a user-level call (``POST /invite/user``, no organization),
        sent with a minimal user token minted from the client's credentials.
        It needs user credentials (``limacharlie auth login`` or a user API
        key); an organization API key is refused with a 401. It is
        idempotent and sends nothing when the account already exists.

        Args:
            email: Email address of the person to create an account for.

        Returns:
            dict: ``{}`` when the account was created and the email sent,
            ``{"exists": True}`` when the account already existed, and
            ``{"sso_required": True}`` when the email domain enforces SSO,
            in which case nothing is created or sent.

        Raises:
            AuthenticationError: If the credentials are not user credentials.
            PermissionDeniedError: If the email domain was registered too
                recently to be invited.
            OSError: On a network failure (connection error, timeout).
            http.client.HTTPException: On a truncated or invalid response.
        """
        if self._user_jwt is not None and time.monotonic() - self._user_jwt_at > _USER_JWT_TTL_SECONDS:
            self._user_jwt = None
        if self._user_jwt is None and self._user_jwt_error is None:
            try:
                self._user_jwt = self._org.client.mint_jwt(oid="-")
                self._user_jwt_at = time.monotonic()
            except LimaCharlieError as e:
                # Only an answer from the JWT service (a refusal) is final;
                # a network error, 429 or 5xx is retried on the next email.
                if e.status_code in (400, 401, 403):
                    self._user_jwt_error = e
                raise
        if self._user_jwt_error is not None:
            raise self._user_jwt_error
        text = self._org.client.request(
            "POST", "invite/user", params={"user_email": email},
            is_no_auth=True, extra_headers={"Authorization": f"Bearer {self._user_jwt}"},
            # The email may already be sent when a 504 comes back; do not replay it.
            retry_gateway_timeout=False,
            # A 200 that is not JSON must not read as the "{}" of a created account.
            raw_response=True,
        )
        try:
            return _json_loads(text)
        except (TypeError, ValueError):
            raise ApiError(f"Unexpected answer that is not JSON: {str(text)[:200]!r}")

    def invite(self, email: str, role: str | None = None) -> dict[str, Any]:
        """Invite a person to the organization, creating their account if needed.

        Step 1 creates the LimaCharlie account (``create_account``); a
        failure there does not stop step 2, and shows in the result only
        as the ``note`` of an ``invite_sent`` outcome. Step 2 adds the
        email to the organization with ``invite_missing`` set, so a person
        whose account could not be created is emailed a sign-up request
        instead of causing an error.

        Args:
            email: Email address of the person to invite.
            role: Role to grant (see ``ROLES``). The API defaults to ``Basic``.
                It is applied only to a newly added member.

        Returns:
            dict: ``email``, ``outcome`` (``added``, ``already_member`` or
            ``invite_sent``), ``account_created``, ``sso_required``, ``role``
            (the role granted, or ``None``) and, when useful, ``note``.

        Raises:
            ValidationError: If the role is unknown or no organization is
                selected (checked before the account is created).
            AuthenticationError: If the caller may not add users.
            PermissionDeniedError: If the caller may not add users.
            RateLimitError: If the API rate limit is hit.
            ApiError: If adding the user to the organization fails or
                answers with something other than an object.
            OSError: On a network failure (connection error, timeout).
            http.client.HTTPException: On a truncated or invalid response.
            A failure of step 2 carries an ``account_created`` attribute
            saying whether step 1 created the account.
        """
        if role:
            canonical = {r.lower(): r for r in ROLES}.get(role.lower())
            if canonical is None:
                raise ValidationError(
                    f"Unknown role '{role}'.", suggestion=f"Use one of: {', '.join(ROLES)}.",
                )
            role = canonical
        oid = self._org.oid
        try:
            if not oid or oid == "-":
                raise ValueError
            uuid.UUID(str(oid))
        except ValueError:
            raise ValidationError(
                f"A valid organization ID is required to invite a user (got {oid!r}).",
                suggestion="Pass --oid <OID>, set LC_OID, or run 'limacharlie auth use-org <OID>'.",
            )
        return self._invite(email, role, lambda: self._org.add_user(email, role=role, invite_missing=True), "org")

    def invite_to_group(self, group_id: str, email: str) -> dict[str, Any]:
        """Add a person to a group as a member, creating their account if needed.

        Works like ``invite``, with the group member add as step 2. The API
        does not tell a new group member from an existing one, so the
        outcome is ``added`` or ``invite_sent``.

        Args:
            group_id: Group ID.
            email: Email address of the person to add.

        Returns:
            dict: Same shape as ``invite``; ``role`` is always ``None``.

        Raises:
            ValidationError: If the group ID is empty (checked before the
                account is created).
            AuthenticationError: If the caller may not add members.
            PermissionDeniedError: If the caller may not add members.
            RateLimitError: If the API rate limit is hit.
            ApiError: If adding the member fails or answers with something
                other than an object.
            OSError: On a network failure (connection error, timeout).
            http.client.HTTPException: On a truncated or invalid response.
            A failure of the add carries an ``account_created`` attribute
            saying whether the account was created.
        """
        if not group_id:
            raise ValidationError("A group ID is required.")
        return self._invite(
            email, None, lambda: self._org.add_group_member(group_id, email, invite_missing=True), "group",
        )

    def _invite(self, email: str, role: str | None, add: Callable[[], dict[str, Any]], kind: str) -> dict[str, Any]:
        if not is_email_address(email):
            raise ValidationError(f"Not an email address: {email!r}.")
        account_created = False
        sso_required = False
        step1_error: Exception | None = None
        try:
            created = self.create_account(email)
            if not isinstance(created, dict):
                raise ApiError(f"Unexpected answer to the account creation: {created!r}")
            sso_required = bool(created.get("sso_required"))
            account_created = not sso_required and not created.get("exists")
        except (LimaCharlieError, OSError, HTTPException) as e:
            step1_error = e

        try:
            resp = add()
            if not isinstance(resp, dict):
                raise ApiError(f"Unexpected answer to the add: {resp!r}")
        except (LimaCharlieError, OSError, HTTPException) as e:
            # Lets the caller say that an account and an email already exist.
            e.account_created = account_created  # type: ignore[attr-defined]
            raise
        if isinstance(resp.get("data"), dict):
            resp = {**resp, **resp["data"]}

        result: dict[str, Any] = {
            "email": email,
            "outcome": "added",
            "account_created": account_created,
            "sso_required": sso_required,
            "role": None,
        }
        if resp.get("invite_sent"):
            result["outcome"] = "invite_sent"
            result["note"] = self._invite_sent_note(sso_required, step1_error)
        elif kind == "org" and not resp.get("role"):
            result["outcome"] = "already_member"
            result["note"] = (
                "Already a member; the requested role was not applied. "
                "Use 'limacharlie user permissions set-role' to change it."
                if role else "Already a member; nothing was changed."
            )
        elif kind == "org":
            result["role"] = resp["role"]
        return result

    @staticmethod
    def _invite_sent_note(sso_required: bool, step1_error: Exception | None) -> str:
        if sso_required:
            return (
                "The email domain requires SSO, so no account was created and the person was emailed to sign up. "
                "They must sign in with their company SSO once, then run the invite again."
            )
        if isinstance(step1_error, AuthenticationError):
            return (
                "Creating accounts needs user credentials ('limacharlie auth login' or a user API key), "
                "and these credentials are not. The person was emailed a request to sign up; "
                "run the invite again once they have."
            )
        if step1_error is not None:
            return (
                f"The account could not be created ({getattr(step1_error, 'raw_message', step1_error)}); "
                "the person was emailed a request to sign up. Run the invite again once they have."
            )
        return (
            "No account could be found for this email, so the person was emailed a request to sign up. "
            "Run the invite again once they have."
        )

    def remove(self, email: str) -> dict[str, Any]:
        """Remove a user from the organization.

        Args:
            email: Email address of the user to remove.

        Returns:
            dict: API response.
        """
        return self._org.remove_user(email)

    def list_permissions(self) -> dict[str, Any]:
        """List permissions for all users in the organization."""
        return self._org.get_user_permissions()

    def add_permission(self, email: str, permission: str) -> dict[str, Any]:
        """Grant a permission to a user.

        Args:
            email: User email address.
            permission: Permission string to grant.

        Returns:
            dict: API response.
        """
        return self._org.add_user_permission(email, permission)

    def remove_permission(self, email: str, permission: str) -> dict[str, Any]:
        """Revoke a permission from a user.

        Args:
            email: User email address.
            permission: Permission string to revoke.

        Returns:
            dict: API response.
        """
        return self._org.remove_user_permission(email, permission)

    def set_role(self, email: str, role: str) -> dict[str, Any]:
        """Set the role for a user.

        Args:
            email: User email address.
            role: Role name to assign.

        Returns:
            dict: API response.
        """
        return self._org.set_user_role(email, role)
