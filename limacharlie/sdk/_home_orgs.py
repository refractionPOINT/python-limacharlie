"""The token for a save of D&R rules that start a workflow in another organization.

A rule with ``org`` in its ``start workflow`` action runs a workflow of that home
organization. The API takes the rule only with a token that has workflow.exec in
both organizations, and the usual token covers one.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from ..errors import AuthenticationError, LimaCharlieError
from ..jwt_cache import _EXPIRY_BUFFER_SECONDS, _decode_jwt_claims, _decode_jwt_exp

if TYPE_CHECKING:
    from ..client import Client

# The hives in which a rule can start a workflow.
RULE_HIVES = ("dr-general", "dr-managed", "dr-service")
_EXEC = "workflow.exec"
# The only form of `org` that the API takes.
_OID = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The token service covers 16 organizations with one token: the one that is written, and these.
_MAX_HOMES = 15
# All that a save of a D&R rule can need. A token has a limit in bytes too, which the
# permissions of an owner reach with four organizations.
_RULE_PERMISSIONS = ",".join((
    "org.get", "acl.get", "acl.set", "cloudsec.get", "insight.evt.get", _EXEC,
    *(f"dr.{verb}{kind}" for verb in ("list", "set", "del") for kind in ("", ".managed", ".replicant", ".service")),
))


class TokenTooLarge(LimaCharlieError):
    """All permissions of the caller in these organizations do not fit in one token."""


def home_orgs(oid: str | None, rules: Iterable[Any]) -> tuple[str, ...]:
    """The other organizations in which these rules start workflows, sorted"""
    homes = set()
    for rule in rules:
        actions = rule.get("respond") if isinstance(rule, dict) else None
        for action in actions if isinstance(actions, list) else ():
            if isinstance(action, dict) and action.get("action") == "start workflow":
                home = action.get("org")
                if isinstance(home, str) and _OID.fullmatch(home) and home != oid:
                    homes.add(home)
    return tuple(sorted(homes))


def config_rules(config: Any, hives: dict[str, bool]) -> list[Any]:
    """The D&R rules in a sync configuration that a push of these hives writes"""
    found = config.get("hives") if isinstance(config, dict) else None
    records = [found.get(name) for name in RULE_HIVES if hives.get(name)] if isinstance(found, dict) else []
    return [record.get("data") for each in records if isinstance(each, dict)
            for record in each.values() if isinstance(record, dict)]


def home_token(
    client: Client, oid: str, homes: tuple[str, ...], *, only_rules: bool
) -> tuple[str | None, str | None]:
    """Get a token for an organization and the home organizations of its rules

    It covers no other organization. The API decides about the save, so a missing
    right is no error here: a push does not write a rule that has not changed.

    Args:
        client: The credentials.
        oid: The organization whose rules are saved.
        homes: The home organizations, from home_orgs.
        only_rules: Whether the token is for D&R rules alone. It then gets by with
            fewer permissions when all of them do not fit.

    Returns:
        tuple: The token, or None for the client's own one, and what to tell the
            person when the API refuses a rule for lack of workflow.exec.

    Raises:
        TokenTooLarge: The permissions do not fit, and only_rules is false.
        AuthenticationError: The token service gave no answer.
    """
    if client._given_jwt is not None or (client._on_refresh_auth is not None and not client._given_credentials):
        return None, None  # the caller chose the token, and the credentials may be somebody else's
    if client._oauth_creds is None:
        if client._api_key is None:
            return None, None
        if client._uid is None:
            return None, (
                "The API key of an organization works in that organization only, so it cannot save a rule that "
                "starts a workflow in another one. Use a user API key, or 'limacharlie auth login', of somebody "
                f"with {_EXEC} in {', '.join((oid, *homes))}."
            )
    if len(homes) > _MAX_HOMES:
        return None, (
            f"These rules start workflows in {len(homes)} other organizations, and one request can cover "
            f"{_MAX_HOMES}. Save them in several parts."
        )
    known = client._home_tokens.get((oid, homes, only_rules))
    if known is not None and (_decode_jwt_exp(known) or 0) > time.time() + _EXPIRY_BUFFER_SECONDS:
        return known, None

    def mint(*oids: str) -> str | None:
        """A token, or None when the caller is not in all of these organizations"""
        try:
            try:
                return client.mint_jwt(oids=oids)
            except AuthenticationError as err:
                if "cohort_capacity" not in str(err):
                    raise
                if not only_rules:
                    raise TokenTooLarge("The permissions do not fit in one token.") from err
                return client.mint_jwt(oids=oids, perms=_RULE_PERMISSIONS)
        except AuthenticationError as err:
            if err.status_code == 401:
                return None
            raise

    missing: list[str] = []
    token = mint(oid, *homes)
    if token is None:
        # The refusal does not say which organization it is about.
        missing = [home for home in homes if mint(home) is None]
        left = [home for home in homes if home not in missing]
        token = mint(oid, *left) if left and missing else None
    if token is not None:
        held = _decode_jwt_claims(token).get("oid")
        if isinstance(held, dict):
            missing += [each for each in (oid, *homes) if each not in missing and _EXEC not in (held.get(each) or ())]
    if missing:
        return token, (
            f"You do not have {_EXEC} in {', '.join(missing)}. A rule that starts a workflow in another "
            "organization needs it in both. Somebody who manages the users there can grant it: "
            f"limacharlie --oid {missing[0]} user permissions add --email YOU --permission {_EXEC}"
        )
    if token is not None:
        client._home_tokens[(oid, homes, only_rules)] = token
    return token, None


@contextmanager
def explaining(note: str | None) -> Iterator[None]:
    """Put the note of home_token in an error of the API that is about workflow.exec"""
    try:
        yield
    except LimaCharlieError as err:
        if note is not None and _EXEC in str(err):
            err.args = (f"{err.raw_message}\nSuggestion: {note}",)
            err.suggestion = note
        raise
