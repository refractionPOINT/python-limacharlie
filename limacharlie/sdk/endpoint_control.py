"""Endpoint Control SDK for LimaCharlie v2.

Endpoint Control decides which programs may run on a machine and what the
network allows. This module wraps the user-facing requests of the extension
that delivers it, ``ext-app-control``:

* ``check`` -- what happens when a program starts or connects on a machine,
  and which policy and rule decide it.
* ``impact`` -- how many machines a change to a policy touches, before it is
  saved.
* ``get_status`` -- whether the org's sensors send the ``APP_CONTROL_*``
  events that Observations, the alerts and the policy replies depend on.
* Observations -- the applications sensors reported as blocked or
  would-block, or found already running when a policy landed: list, one
  application, its hosts, counts, enforcement readiness per policy, the
  observed signers, triage status and allow rules written from them.

Policies and rules are hive records, not extension requests:
``endpoint_control_policy`` and ``endpoint_control_rule``
(``limacharlie endpoint-control policy`` / ``rule``, or
:class:`limacharlie.sdk.hive.Hive`). Deleting or disabling a policy stops it
on the machines that no other policy covers, so call ``impact`` first.

``check``, ``impact`` and the observation requests are impersonated: they run
with the caller's own credential, and the extension checks ``app_control.get``
(reads) or ``app_control.set`` (triage and allow) with it. ``get_status`` runs with the
extension's own key. Observations need the extension's observations store;
where it is not configured the extension answers that the action is unknown.
The extension validates every request, so this client validates nothing
itself: it sends the arguments given and leaves out the ones that are not.
"""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .organization import Organization

from ..errors import ApiError
from .extensions import Extensions

EXTENSION_NAME = "ext-app-control"
POLICY_HIVE = "endpoint_control_policy"
RULE_HIVE = "endpoint_control_rule"

PLATFORMS = ("windows", "macos", "linux")
# What a policy covers. Each area is settled by its own policy.
AREAS = ("programs", "network")
PROTOCOLS = ("tcp", "udp", "icmp")
DIRECTIONS = ("outbound", "inbound")
POLICY_CHANGES = ("delete", "disable", "update")
IMPACT_COUNTS = ("losing", "changing_policy", "gaining")
# Triage statuses a caller may set; "allowed" is set only by allow_observations.
TRIAGE_STATUSES = ("new", "ignored", "pending")
OBSERVATION_STATUSES = ("new", "ignored", "pending", "allowed")
DISPOSITIONS = ("would_block", "enforced", "resident", "terminated")
SORT_FIELDS = ("last_seen", "first_seen", "hosts", "executions", "name")
ALLOW_SCOPES = ("observed", "all", "policies")
RULE_KINDS = ("path", "signer", "signing_id", "signer_root", "sha256")
INSTALLER_KINDS = ("path", "signer", "signing_id", "signer_root")


def _put(data: dict[str, Any], key: str, value: Any) -> None:
    """Set ``key`` when ``value`` was given: not None and not an empty list or dict."""
    if value is None:
        return
    if isinstance(value, (list, tuple)):
        if not value:
            return
        value = list(value)
    if isinstance(value, dict) and not value:
        return
    data[key] = value


def build_filters(
    *,
    status: list[str] | None = None,
    disposition: list[str] | None = None,
    platform: list[str] | None = None,
    policy: str | None = None,
    signer: str | None = None,
    signature_status: list[int] | None = None,
    vendor_trusted: int | None = None,
    denied_by_rule: bool | None = None,
    first_seen_from: int | None = None,
    first_seen_to: int | None = None,
    last_seen_from: int | None = None,
    last_seen_to: int | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Build an observation filter (the ``filters`` of a list, or a selection's ``filter``).

    Filters are ANDed by the extension; a list filter matches any of its values.

    Args:
        status: Triage statuses: new, ignored, pending, allowed.
        disposition: would_block, enforced, resident, terminated.
        platform: windows, macos, linux.
        policy: Only applications seen under this policy.
        signer: Only applications of this signer (as ``list_signers`` spells it).
        signature_status: Sensor signature-status codes.
        vendor_trusted: 1 for OS-vendor-trusted applications, 0 for the others.
        denied_by_rule: True: only applications a block rule matched; False: only the others.
        first_seen_from: Epoch milliseconds.
        first_seen_to: Epoch milliseconds.
        last_seen_from: Epoch milliseconds.
        last_seen_to: Epoch milliseconds.
        search: Text searched in the application's name, path, hash and signer.

    Returns:
        dict: The filter, holding only the fields given.
    """
    out: dict[str, Any] = {}
    for key, value in (
        ("status", status), ("disposition", disposition), ("platform", platform),
        ("policy", policy), ("signer", signer), ("signature_status", signature_status),
        ("vendor_trusted", vendor_trusted), ("denied_by_rule", denied_by_rule),
        ("first_seen_from", first_seen_from), ("first_seen_to", first_seen_to),
        ("last_seen_from", last_seen_from), ("last_seen_to", last_seen_to),
        ("search", search),
    ):
        _put(out, key, value)
    return out


def build_selection(
    *,
    app_ids: list[str] | None = None,
    filter: dict[str, Any] | None = None,
    exclude_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build a selection of observed applications for triage or allow.

    A selection names applications either explicitly (at most 500 ids) or by
    a filter that the extension resolves itself, so "everything matching" is
    exact at any size. The extension refuses a selection with both.

    Args:
        app_ids: Application ids.
        filter: A filter from :func:`build_filters`; ``{}`` selects every application.
        exclude_ids: Application ids to leave out of the selection.

    Returns:
        dict: The selection.
    """
    out: dict[str, Any] = {}
    _put(out, "app_ids", app_ids)
    if filter is not None:
        out["filter"] = filter
    _put(out, "exclude_ids", exclude_ids)
    return out


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class EndpointControl:
    """Endpoint Control (``ext-app-control``) client for LimaCharlie."""

    def __init__(self, org: Organization) -> None:
        self._org = org

    @property
    def oid(self) -> str:
        return self._org.oid

    def _request(self, action: str, data: dict[str, Any] | None = None, *, impersonated: bool = True) -> Any:
        return Extensions(self._org).request(
            EXTENSION_NAME, action, data=data or {}, is_impersonated=impersonated, unwrap=True,
        )

    def check(
        self,
        area: str,
        *,
        sid: str | None = None,
        platform: str | None = None,
        tags: list[str] | None = None,
        app: dict[str, str] | None = None,
        connection: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Say what Endpoint Control does on a machine, and why. Changes nothing.

        The machine is a sensor (``sid``), or one described by its platform
        and tags.

        Args:
            area: programs (may this program run) or network (may this
                connection happen).
            sid: A sensor ID.
            platform: windows, macos or linux, for a described machine.
            tags: The tags of a described machine.
            app: What is known about the program: any of ``path``,
                ``signer``, ``signing_id``, ``signer_root`` and ``sha256``.
            connection: For the network area: any of ``remote`` (an address),
                ``domain``, ``port``, ``protocol`` (tcp, udp or icmp),
                ``direction`` (outbound or inbound) and ``user``.

        Returns:
            dict: ``policy``, ``mode``, ``decision`` (allow, block, report or
                none), ``enforced``, ``step`` (what settled it), ``rule``,
                ``reason`` and ``warnings``.
        """
        data: dict[str, Any] = {"area": area}
        _put(data, "sid", sid)
        _put(data, "platform", platform)
        _put(data, "tags", tags)
        _put(data, "app", app)
        _put(data, "connection", connection)
        return self._request("check", data)

    def impact(self, policy: str, change: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Count the machines that a change to a policy touches, before it is saved.

        The extension counts every sensor of the organization.

        Args:
            policy: The policy name.
            change: delete, disable or update.
            data: For an update, the policy as it would be after the change.

        Returns:
            dict: ``total_sensors``, and for ``programs`` and ``network`` how
                many sensors are ``losing`` their policy, ``changing_policy``
                or ``gaining`` one.

        Raises:
            ApiError: When the extension does not answer with every count. A
                count that is missing is never read as zero.
        """
        request: dict[str, Any] = {"policy": policy, "change": change}
        _put(request, "data", data)
        answer = self._request("impact", request)
        if not (
            isinstance(answer, dict) and _is_count(answer.get("total_sensors"))
            and all(isinstance(answer.get(area), dict) and all(_is_count(answer[area].get(c)) for c in IMPACT_COUNTS)
                    for area in AREAS)
        ):
            raise ApiError(f"{EXTENSION_NAME} did not say how many machines this change touches.")
        return answer

    def get_status(self) -> dict[str, Any]:
        """Report whether the org's sensors send the ``APP_CONTROL_*`` events.

        Returns:
            dict: ``event_collection``: ``state``, ``ok``, ``detail`` and, when
                the org's exfil config was read, ``rules`` and ``missing``.
        """
        return self._request("get_status", impersonated=False)

    # ------------------------------------------------------------------
    # Observations
    # ------------------------------------------------------------------

    def list_observations(
        self,
        *,
        filters: dict[str, Any] | None = None,
        sort_by: str | None = None,
        sort_asc: bool | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List one page of observed applications.

        Args:
            filters: A filter from :func:`build_filters`.
            sort_by: last_seen (default), first_seen, hosts, executions or name.
            sort_asc: Ascending order; None keeps the field's default order.
            cursor: The ``next_cursor`` of the previous page.
            limit: Page size (default 50, at most 200).

        Returns:
            dict: ``observations``, ``next_cursor`` while more match, and
                ``total`` (``total_estimated`` when it is an estimate).
        """
        data: dict[str, Any] = {}
        _put(data, "filters", filters)
        _put(data, "sort_by", sort_by)
        _put(data, "sort_asc", sort_asc)
        _put(data, "cursor", cursor or None)
        _put(data, "limit", limit)
        return self._request("list_observations", data)

    def get_observation(self, app_id: str) -> dict[str, Any]:
        """Get one observed application.

        Args:
            app_id: The application id.

        Returns:
            dict: Its identity, per-policy totals, triage record and ``top_hosts``.
        """
        return self._request("get_observation", {"app_id": app_id})

    def list_observation_hosts(
        self,
        app_id: str,
        *,
        policy: str | None = None,
        hostname_prefix: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List the hosts that reported an application, most recently seen first.

        Args:
            app_id: The application id.
            policy: Only hosts that hit this policy.
            hostname_prefix: Case-insensitive hostname prefix.
            cursor: The ``next_cursor`` of the previous page.
            limit: Page size (default 50, at most 200).

        Returns:
            dict: ``hosts`` and ``next_cursor`` while more remain.
        """
        data: dict[str, Any] = {"app_id": app_id}
        _put(data, "policy", policy)
        _put(data, "hostname_prefix", hostname_prefix)
        _put(data, "cursor", cursor or None)
        _put(data, "limit", limit)
        return self._request("list_observation_hosts", data)

    def get_observation_summary(self) -> dict[str, Any]:
        """Get observation counts and ingest health.

        Returns:
            dict: ``by_status``, ``by_disposition``, ``last_ingest_at``,
                ``rules_installed_at`` and the store's health fields.
        """
        return self._request("get_observation_summary")

    def get_readiness(self, policy: str | None = None) -> list[dict[str, Any]]:
        """Estimate what enforcing a policy now would block.

        Args:
            policy: The policy name; None for every policy.

        Returns:
            list: One entry per policy: ``policy``, applications needing
                attention, accepted and covered, ``hosts`` and
                ``est_blocks_per_day_lb``.
        """
        data: dict[str, Any] = {}
        _put(data, "policy", policy)
        return self._request("get_readiness", data)

    def list_signers(
        self,
        *,
        prefix: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List the distinct signers observed in the org, with their application counts.

        Args:
            prefix: Case-insensitive signer prefix; None for every signer.
            cursor: The ``next_cursor`` of the previous page.
            limit: Page size (default 50, at most 200).

        Returns:
            dict: ``signers`` (``signer``, ``apps``) and ``next_cursor`` while more remain.
        """
        data: dict[str, Any] = {}
        _put(data, "prefix", prefix)
        _put(data, "cursor", cursor or None)
        _put(data, "limit", limit)
        return self._request("list_signers", data)

    def set_observation_status(
        self,
        selection: dict[str, Any],
        status: str,
        *,
        note: str | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Set the triage status of observed applications (one bounded call).

        A filter selection larger than one call's bound answers ``done: false``
        with ``next_cursor``: call again with it until ``done``.

        Args:
            selection: From :func:`build_selection`.
            status: new, ignored or pending (``allowed`` is set only by
                :meth:`allow_observations`).
            note: Optional note kept with the triage record.
            cursor: The ``next_cursor`` of the previous call.

        Returns:
            dict: ``processed``, ``not_found``, ``done`` and ``next_cursor``.
        """
        data: dict[str, Any] = {"selection": selection, "status": status}
        _put(data, "note", note)
        _put(data, "cursor", cursor or None)
        return self._request("set_observation_status", data)

    def allow_observations(
        self,
        selection: dict[str, Any],
        *,
        scope: str | None = None,
        policies: list[str] | None = None,
        dry_run: bool = False,
        confirm_broad: bool = False,
        overrides: dict[str, str] | None = None,
        installers: dict[str, str] | None = None,
        plan_digest: str | None = None,
    ) -> dict[str, Any]:
        """Write ``endpoint_control_rule`` allow rules for observed applications.

        The extension picks how each rule names its application (signer, signing id, signer root,
        sha256 or path, in that order of preference; on Linux the exact path
        when only root can write there, else sha256) and refuses user-writable
        paths and invalid signatures. Review the plan with ``dry_run`` first,
        then apply with its ``plan_digest`` so a plan that changed meanwhile is
        refused instead of written.

        Args:
            selection: From :func:`build_selection`.
            scope: observed (default: the policies the application was seen
                under), all (every policy) or policies (the ``policies`` named).
            policies: With scope policies: the policy names.
            dry_run: Return the plan without writing.
            confirm_broad: Confirm rules that trust everything a signer or
                certificate root signs, and every installer rule.
            overrides: app_id to rule kind, overriding the automatic choice.
            installers: app_id to installer kind (signer, signing_id,
                signer_root or path) to also write an installer rule; needs
                ``confirm_broad``.
            plan_digest: The ``plan_digest`` of the reviewed dry run.

        Returns:
            dict: ``dry_run``, ``plan``, ``plan_digest`` and, when applied,
                ``outcomes`` and ``rules_created``.
        """
        data: dict[str, Any] = {"selection": selection}
        if scope is not None or policies:
            sc: dict[str, Any] = {"mode": scope or "policies"}
            _put(sc, "policies", policies)
            data["scope"] = sc
        if dry_run:
            data["dry_run"] = True
        if confirm_broad:
            data["confirm_broad"] = True
        _put(data, "overrides", overrides)
        _put(data, "installers", installers)
        _put(data, "plan_digest", plan_digest)
        return self._request("allow_observations", data)
