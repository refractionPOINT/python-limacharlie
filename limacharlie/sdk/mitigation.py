"""Mitigation SDK for LimaCharlie v2.

Wraps the ``ext-mitigation`` extension: when a host has a known-exploited CVE
and cannot be patched yet, the sensor applies one small reversible mitigation,
reads the host back to confirm it, and removes it when the host is patched,
the mitigation expires, or a person removes it.

The records themselves live in the ``mitigation`` hive (``mitigation record``
commands, or :class:`limacharlie.sdk.hive.Hive`). :meth:`Mitigation.install_catalog_record`
and :meth:`Mitigation.set_record_status` write that hive the way the console
does (create-only, or conditional on the record's etag). Everything else is served over the extension request channel: exposure, the
board, proposals and per-host status, audit, propose, approve or reject,
monitor tests and promotion, and removal.

Every action is impersonated: it runs with the caller's own credential, and
the extension checks the caller's ``mitigation.*`` permissions with it. The
extension validates every request, so this client validates nothing itself: it
builds the request from the arguments given and leaves out the ones that are
not.

Only customer-facing actions are wrapped. The AI agent's reports
(``draft_outcome``, ``review_outcome``, ``precheck_outcome``,
``activate_own_draft``) and the engine's internal rule callbacks are not.
"""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .organization import Organization

from ..errors import ApiError, ValidationError
from .extensions import Extensions
from .hive import Hive, HiveRecord, is_record_not_found

EXTENSION_NAME = "ext-mitigation"
#: The hive holding the org's mitigation records (the record name is the mitigation id).
RECORD_HIVE = "mitigation"
#: Catalog records are installed with a tag naming their hash; an install
#: replaces any earlier catalog tag.
CATALOG_TAG_PREFIX = "lc:catalog-sha256:"
RECORD_STATUSES = ("draft", "active")

# Sent as the etag of a write that must create the record. The hive ignores the
# etag when no record exists and refuses the write when one does (it matches no
# stored etag), so a record created between the read and the write is never
# overwritten.
_CREATE_ONLY_ETAG = "create-only: the record must not exist"


def _is_etag_mismatch(exc: Exception) -> bool:
    return isinstance(exc, ApiError) and (exc.status_code == 409 or "ETAG_MISMATCH" in str(exc))

ENFORCEMENTS = ("monitor", "enforce")
PLATFORMS = ("linux", "windows", "macos")
PIPELINE_STAGES = ("proposed", "monitoring", "canary", "rolling_out", "enforced", "held")
PIPELINE_FILTERS = ("kev", "needs_you")
PROPOSAL_STATES = (
    "planned", "awaiting_approval", "approved", "monitoring", "halted",
    "rejected", "expired", "superseded", "done",
)
EXPOSURE_FILTERS = ("all", "covered", "uncovered")
STATUS_BUCKETS = ("held", "failed")
PROMOTE_INCLUDES = ("clean", "all")


def _put(data: dict[str, Any], key: str, value: Any) -> None:
    """Set ``key`` when ``value`` was given: not None, not False, not an empty list."""
    if value is None or value is False:
        return
    if isinstance(value, (list, tuple)):
        if not value:
            return
        value = list(value)
    data[key] = value


def _paging(data: dict[str, Any], cursor: str | None, limit: int | None) -> None:
    _put(data, "cursor", cursor or None)
    _put(data, "limit", limit)


class Mitigation:
    """Mitigation (``ext-mitigation``) client for LimaCharlie."""

    def __init__(self, org: Organization) -> None:
        self._org = org

    @property
    def oid(self) -> str:
        return self._org.oid

    def _request(self, action: str, data: dict[str, Any] | None = None) -> Any:
        return Extensions(self._org).request(
            EXTENSION_NAME, action, data=data or {}, is_impersonated=True, unwrap=True,
        )

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def status(
        self,
        *,
        proposal_id: str | None = None,
        audit_id: str | None = None,
        mitigation_id: str | None = None,
        state: str | None = None,
        states: list[str] | None = None,
        monitor: str | None = None,
        hostname_prefix: str | None = None,
        order: str | None = None,
        bucket: str | None = None,
        auto_excluded: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read proposals, per-host states, unusable records and unreachable hosts.

        With no argument: the org-wide view (the newest 50 proposals; use
        :meth:`proposals` for all of them).

        Args:
            proposal_id: One proposal, with its waves, hash and digest.
            audit_id: One audit's results.
            mitigation_id: Hosts of one mitigation.
            state: Hosts in one state.
            states: Hosts in any of these states (not with ``state`` or ``monitor``).
            monitor: With state ``monitoring``: one monitor class (in_window,
                clean, would_block, incomplete, promoting, promotion_refused).
            hostname_prefix: Hosts whose name starts with this.
            order: ``updated`` for the newest change first.
            bucket: With ``mitigation_id``: the Pipeline's ``held`` or ``failed`` hosts.
            auto_excluded: With ``mitigation_id``: the hosts automatic proposals
                will not propose again for the record's current version.
            cursor: From the previous page.
            limit: Page size (at most 500).

        Returns:
            dict: The extension's status answer.
        """
        data: dict[str, Any] = {}
        _put(data, "proposal_id", proposal_id)
        _put(data, "audit_id", audit_id)
        _put(data, "id", mitigation_id)
        _put(data, "state", state)
        _put(data, "states", states)
        _put(data, "monitor", monitor)
        _put(data, "hostname_prefix", hostname_prefix)
        _put(data, "order", order)
        _put(data, "bucket", bucket)
        _put(data, "auto_excluded", auto_excluded)
        _paging(data, cursor, limit)
        return self._request("status", data)

    def pipeline(
        self,
        *,
        stage: str | None = None,
        filter: str | None = None,
        mitigation_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read the org's mitigations as a board (proposed, monitoring, canary, rolling out, enforced, held).

        Args:
            stage: One column's cards, paged.
            filter: ``kev`` or ``needs_you``.
            mitigation_id: One mitigation's card alone (not with the others).
            cursor: From the previous page (same stage and filter).
            limit: Page size, 1 to 100.

        Returns:
            dict: The board, one column, or one card.
        """
        data: dict[str, Any] = {}
        _put(data, "stage", stage)
        _put(data, "filter", filter)
        _put(data, "id", mitigation_id)
        _paging(data, cursor, limit)
        return self._request("pipeline", data)

    def proposals(
        self,
        *,
        mitigation_id: str | None = None,
        state: str | None = None,
        auto_batch_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List the org's proposals, newest first, one page at a time.

        Args:
            mitigation_id: Only proposals of this mitigation id.
            state: Only proposals in this state.
            auto_batch_id: Only the proposals of this automatic batch (not with
                ``mitigation_id`` or ``state``).
            cursor: From the previous page (same filters).
            limit: Page size, 1 to 200.

        Returns:
            dict: ``proposals`` and, when more match, ``cursor``.
        """
        data: dict[str, Any] = {}
        _put(data, "id", mitigation_id)
        _put(data, "state", state)
        _put(data, "auto_batch_id", auto_batch_id)
        _paging(data, cursor, limit)
        return self._request("proposals", data)

    def catalog(self) -> list[dict[str, Any]]:
        """List the mitigation records LimaCharlie ships.

        Returns:
            list: One entry per record: id, platform, title, cves, breakage,
            hash, the install tag, and the record as data and YAML.
        """
        return self._request("catalog")

    def catalog_status(self) -> list[dict[str, Any]]:
        """Compare catalog records with the org's.

        Returns:
            list: One entry per catalog record: id, state (new,
            update_available, current, edited), hash and the installed hash.
        """
        return self._request("catalog_status")

    def _catalog_state(self, record_id: str, rows: list[Any] | None = None) -> str | None:
        for row in (self.catalog_status() if rows is None else rows) or []:
            if isinstance(row, dict) and row.get("id") == record_id:
                return row.get("state")
        return None

    def install_catalog_record(
        self,
        record_id: str,
        *,
        replace_edited: bool = False,
        catalog: list[Any] | None = None,
        catalog_states: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Install or update one catalog record in the org's ``mitigation`` hive.

        Written with the caller's own credential, exactly as the catalog gives
        it plus its catalog tag. Nothing reaches a host until the record is
        active and a proposal is approved.

        * ``new``: created as a draft, create-only (a record that appeared
          meanwhile is left alone: ``exists``).
        * ``update_available``: replaced by the catalog version, conditional on
          the etag read, keeping the record's status (an active record stays
          active; the new version moves no host until it is proposed and
          approved) and its metadata.
        * ``edited``: the org changed the record; replaced like an update only
          with ``replace_edited``.
        * ``current``: nothing to do.

        A record whose catalog state changed between the read and the write is
        not written (``changed``).

        Args:
            record_id: The catalog record id (the record name in the hive).
            replace_edited: Replace a record the org edited.
            catalog: The :meth:`catalog` answer, when the caller already read
                it (installing several records); read here otherwise.
            catalog_states: The :meth:`catalog_status` answer the decision is
                made on, likewise. An update still asks for the record's
                state again after reading the record.

        Returns:
            dict: ``id``, ``state`` (the catalog state it was in) and
                ``outcome``: installed, updated, current, exists or changed.

        Raises:
            ValidationError: If the catalog has no such record, or the record
                was edited and ``replace_edited`` is not set.
        """
        entry = next(
            (e for e in ((self.catalog() if catalog is None else catalog) or [])
             if isinstance(e, dict) and e.get("id") == record_id),
            None,
        )
        if entry is None:
            raise ValidationError(f"the catalog has no record {record_id!r}: see 'mitigation catalog'")
        state = self._catalog_state(record_id, catalog_states)
        result: dict[str, Any] = {"id": record_id, "state": state}
        if state == "current":
            return {**result, "outcome": "current"}
        if state == "edited" and not replace_edited:
            raise ValidationError(
                f"the org's record {record_id!r} was edited since it was installed: replacing it "
                "discards those edits (pass replace_edited / --replace-edited to replace it)"
            )
        data = dict(entry.get("data") or {})
        tag = entry.get("tag")
        hive = Hive(self._org, RECORD_HIVE)
        if state == "new":
            # Always a draft, whatever the catalog entry says: activating is a separate step.
            record = HiveRecord(
                name=record_id, data={**data, "status": "draft"}, enabled=True, expiry=0,
                tags=[tag] if tag else None, comment="", etag=_CREATE_ONLY_ETAG,
            )
            try:
                hive.set(record)
            except ApiError as exc:
                if _is_etag_mismatch(exc):
                    return {**result, "outcome": "exists"}
                raise
            return {**result, "outcome": "installed"}
        if state not in ("update_available", "edited"):
            raise ValidationError(f"catalog record {record_id!r} is in an unknown state {state!r}")
        try:
            current = hive.get(record_id)
        except ApiError as exc:
            if is_record_not_found(exc):
                return {**result, "outcome": "changed"}
            raise
        # Asked again after the read: the write goes ahead only if the record is
        # still in the state that was decided on, and only over that read.
        if self._catalog_state(record_id) != state or not current.etag:
            return {**result, "outcome": "changed"}
        status = "active" if (current.data or {}).get("status") == "active" else "draft"
        tags = [t for t in (current.tags or []) if not str(t).lower().startswith(CATALOG_TAG_PREFIX)]
        if tag:
            tags.append(tag)
        record = HiveRecord(
            name=record_id, data={**data, "status": status},
            enabled=True if current.enabled is None else current.enabled,
            expiry=current.expiry if current.expiry is not None else 0,
            tags=tags, comment=current.comment if current.comment is not None else "",
            ui_actions=current.ui_actions, etag=current.etag,
        )
        try:
            hive.set(record)
        except ApiError as exc:
            if _is_etag_mismatch(exc):
                return {**result, "outcome": "changed"}
            raise
        return {**result, "outcome": "updated"}

    def set_record_status(self, record_id: str, status: str) -> dict[str, Any]:
        """Activate a draft record, or put an active record back to draft.

        Reads the record and writes it back with only ``status`` changed,
        conditional on the etag read, so a change made meanwhile (a person, a
        Git Sync push) is refused instead of lost. Putting a record back to
        draft makes the engine remove it from every host. Activating needs
        ``mitigation.activate`` (draft to active, nothing else changed) or
        ``mitigation.set`` and ``sensor.task``.

        Args:
            record_id: The mitigation id.
            status: active or draft.

        A disabled record is never activated (the engine treats it as a
        draft whatever its status says, and enabling it later would arm it
        unnoticed): it is left as it is, outcome ``disabled``, as the console
        does. Enable it first.

        Returns:
            dict: ``id``, ``status``, ``outcome`` (changed; unchanged when
                the record already had that status; disabled when activating a
                disabled record, nothing written) and, for a disabled record,
                ``warning``.

        Raises:
            ValidationError: If ``status`` is not active or draft.
            ApiError: If the record does not exist, or the hive refuses the
                write (an etag mismatch when it changed meanwhile).
        """
        if status not in RECORD_STATUSES:
            raise ValidationError(f"status must be one of {', '.join(RECORD_STATUSES)}")
        hive = Hive(self._org, RECORD_HIVE)
        current = hive.get(record_id)
        data = dict(current.data or {})
        disabled_warning = (
            "the record is disabled: the engine treats it as a draft until it is enabled "
            "('mitigation record enable')"
        )
        if status == "active" and current.enabled is False:
            return {
                "id": record_id, "status": data.get("status"), "outcome": "disabled",
                "warning": disabled_warning + "; enable it, then activate it",
            }
        if data.get("status") == status:
            out = {"id": record_id, "status": status, "outcome": "unchanged"}
            if current.enabled is False:
                out["warning"] = disabled_warning
            return out
        if not current.etag:
            raise ValidationError(f"the hive returned no etag for record {record_id!r}: read it again")
        data["status"] = status
        # Data only: the hive keeps the stored metadata (enabled, tags, comment,
        # expiry) as it is, so nothing but the status changes.
        hive.set(HiveRecord(name=record_id, data=data, etag=current.etag))
        return {"id": record_id, "status": status, "outcome": "changed"}

    def exposure(
        self,
        *,
        cve: str | None = None,
        mitigation_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List hosts exposed to a CVE, or to a mitigation's CVEs, with the engine's state.

        Args:
            cve: A CVE id.
            mitigation_id: A mitigation id.
            cursor: From the previous page.
            limit: Page size (at most 500).

        Returns:
            dict: The exposed hosts page.
        """
        data: dict[str, Any] = {}
        _put(data, "cve", cve)
        _put(data, "id", mitigation_id)
        _paging(data, cursor, limit)
        return self._request("exposure", data)

    def exposure_summary(
        self,
        *,
        filter: str | None = None,
        cve_prefix: str | None = None,
        platform: str | None = None,
        cves: list[str] | None = None,
        ai_states: list[str] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List the org's known-exploited CVEs, what covers each and how many hosts are not covered.

        Args:
            filter: ``all``, ``covered`` or ``uncovered``.
            cve_prefix: Only CVEs whose id starts with this.
            platform: Only CVEs with hosts on this platform.
            cves: Only these CVEs (at most 200).
            ai_states: Only CVEs in one of these AI states.
            cursor: From the previous page (same filters).
            limit: Page size, 1 to 200.

        Returns:
            dict: The ranked CVEs and the org's totals.
        """
        data: dict[str, Any] = {}
        _put(data, "filter", filter)
        _put(data, "cve_prefix", cve_prefix)
        _put(data, "platform", platform)
        _put(data, "cves", cves)
        _put(data, "ai_state", ai_states)
        _paging(data, cursor, limit)
        return self._request("exposure_summary", data)

    def authoring_kit(self, *, platform: str | None = None) -> dict[str, Any]:
        """Describe the record language: action types, arguments, limits, problem codes and examples.

        Args:
            platform: Only the action types served on this platform.

        Returns:
            dict: The authoring kit.
        """
        data: dict[str, Any] = {}
        _put(data, "platform", platform)
        return self._request("authoring_kit", data)

    def validate(self, record: dict[str, Any], *, mitigation_id: str | None = None) -> dict[str, Any]:
        """Check a record without writing it.

        Args:
            record: The record's data, as the ``mitigation`` hive stores it.
            mitigation_id: The record key; empty checks only the data.

        Returns:
            dict: ``ok``, ``hash``, ``problems``, ``warnings`` and the sensor ``request``.
        """
        data: dict[str, Any] = {"record": record}
        _put(data, "id", mitigation_id)
        return self._request("validate", data)

    # ------------------------------------------------------------------
    # Acting
    # ------------------------------------------------------------------

    def audit(
        self, mitigation_id: str, sids: list[str], *, enforcement: str | None = None,
    ) -> dict[str, Any]:
        """Ask up to 50 hosts what applying a mitigation would change (changes nothing).

        Args:
            mitigation_id: An active mitigation id.
            sids: Sensor ids, at most 50.
            enforcement: ``monitor`` to predict a monitor apply.

        Returns:
            dict: Results by status, with the ``audit_id``.
        """
        data: dict[str, Any] = {"id": mitigation_id, "sids": list(sids)}
        _put(data, "enforcement", enforcement)
        return self._request("audit", data)

    def propose(
        self,
        mitigation_id: str,
        *,
        sids: list[str] | None = None,
        canaries: list[str] | None = None,
        note: str | None = None,
        enforcement: str | None = None,
        monitor_for: str | None = None,
        replaces: str | None = None,
        exclude_sids: list[str] | None = None,
        auto_excluded: bool = False,
        in_scope: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Propose a mitigation for hosts (canaries first).

        Nothing is applied until the proposal is approved; in the org's
        ``auto`` mode the engine may approve it by itself.

        Args:
            mitigation_id: An active mitigation id.
            sids: The hosts; empty proposes every eligible exposed host.
            canaries: Canary hosts; empty uses rollout.canary_tag, else a 5% sample.
            note: Why.
            enforcement: ``monitor`` or ``enforce``; empty uses the record's.
            monitor_for: The monitor window (``<n>m``, ``<n>h`` or ``<n>d``).
            replaces: A proposal of the same mitigation waiting for approval to supersede.
            exclude_sids: With ``replaces``: hosts of the replaced proposal to leave out.
            auto_excluded: Propose the hosts automatic proposals will not
                propose again (not with ``sids`` or ``replaces``).
            in_scope: Propose every host the extension's ``scope`` selects,
                with no exposure check. Only in an org that is not subscribed
                to ext-vulnerability-reporting, where an empty ``sids`` is
                refused (not with ``sids``, ``replaces`` or ``auto_excluded``).
                Also needs ``sensor.list``.
            dry_run: Create nothing: answer what the proposal would hold.

        Returns:
            dict: The proposal (or, with ``dry_run``, what it would be).
        """
        data: dict[str, Any] = {"id": mitigation_id}
        _put(data, "sids", sids)
        _put(data, "canaries", canaries)
        _put(data, "note", note)
        _put(data, "enforcement", enforcement)
        _put(data, "monitor_for", monitor_for)
        _put(data, "replaces", replaces)
        _put(data, "exclude_sids", exclude_sids)
        _put(data, "auto_excluded", auto_excluded)
        _put(data, "in_scope", in_scope)
        _put(data, "dry_run", dry_run)
        return self._request("propose", data)

    def approve(
        self,
        proposal_id: str,
        hash: str,
        digest: str,
        *,
        note: str | None = None,
        enforcement: str | None = None,
    ) -> dict[str, Any]:
        """Approve a proposal: the hosts are tasked, canaries first.

        ``hash`` and ``digest`` must be the proposal's (from :meth:`status`
        with ``proposal_id`` or :meth:`proposals`): an approval names exactly
        what it approves, and the extension refuses any other.

        Args:
            proposal_id: The proposal.
            hash: The mitigation hash the proposal names.
            digest: The proposal's digest.
            note: Why (kept as the decision note).
            enforcement: ``monitor`` approves an enforce proposal as a monitor rollout.

        Returns:
            dict: The decision.
        """
        data: dict[str, Any] = {"proposal_id": proposal_id, "hash": hash, "digest": digest}
        _put(data, "note", note)
        _put(data, "enforcement", enforcement)
        return self._request("approve", data)

    def reject(self, proposal_id: str, hash: str, digest: str, *, note: str | None = None) -> dict[str, Any]:
        """Reject a proposal: nothing of it is applied.

        Args:
            proposal_id: The proposal.
            hash: The mitigation hash the proposal names.
            digest: The proposal's digest.
            note: Why.

        Returns:
            dict: The decision.
        """
        data: dict[str, Any] = {"proposal_id": proposal_id, "hash": hash, "digest": digest}
        _put(data, "note", note)
        return self._request("reject", data)

    def test_monitor(self, mitigation_id: str, sids: list[str]) -> dict[str, Any]:
        """Check that monitoring hosts report what they would block (a harmless probe).

        Args:
            mitigation_id: The mitigation id the hosts monitor.
            sids: The monitoring hosts to test, 1 to 20.

        Returns:
            dict: The per-host test results.
        """
        return self._request("test_monitor", {"id": mitigation_id, "sids": list(sids)})

    def promote(
        self,
        proposal_id: str,
        hash: str,
        *,
        include: str | None = None,
        sids: list[str] | None = None,
        note: str | None = None,
        expect_holds: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Promote hosts of a monitor proposal to enforce.

        Args:
            proposal_id: The monitor proposal.
            hash: The mitigation hash the proposal names.
            include: ``clean`` or ``all``, through the canary gate.
            sids: Exactly these monitoring hosts (at most 500), without the canary gate.
            note: Why.
            expect_holds: The proposal's holds the caller confirmed, as status
                lists them; ``[]`` confirms there is none; ``None`` sends no
                comparison.

        Returns:
            dict: The promotion.
        """
        data: dict[str, Any] = {"proposal_id": proposal_id, "hash": hash}
        _put(data, "include", include)
        _put(data, "sids", sids)
        _put(data, "note", note)
        if expect_holds is not None:
            data["expect_holds"] = list(expect_holds)
        return self._request("promote", data)

    def remove(
        self,
        mitigation_id: str,
        *,
        sids: list[str] | None = None,
        all_hosts: bool = False,
        accept_unconfirmed: bool = False,
    ) -> dict[str, Any]:
        """Remove a mitigation from hosts.

        Args:
            mitigation_id: The mitigation id.
            sids: The hosts.
            all_hosts: Every host holding it.
            accept_unconfirmed: Also end the wait of hosts whose removal is
                pending a reboot (shown removed, unconfirmed).

        Returns:
            dict: The removal.
        """
        data: dict[str, Any] = {"id": mitigation_id}
        _put(data, "sids", sids)
        _put(data, "all", all_hosts)
        _put(data, "accept_unconfirmed", accept_unconfirmed)
        return self._request("remove", data)

    def request_precheck(self, proposal_id: str) -> dict[str, Any]:
        """Ask the org's AI agent to check a proposal waiting for approval (again).

        Args:
            proposal_id: A proposal waiting for approval.

        Returns:
            dict: The request's answer.
        """
        return self._request("request_precheck", {"proposal_id": proposal_id})

    def request_draft(self, cve: str) -> dict[str, Any]:
        """Ask the org's drafting agent to draft a record for an uncovered CVE now.

        Args:
            cve: A known-exploited CVE no record lists.

        Returns:
            dict: ``cve``, ``round`` and ``requested`` (or ``rate_limited``).
        """
        return self._request("request_draft", {"cve": cve})

    def tick(self) -> dict[str, Any]:
        """Run the org's periodic engine passes now (at most once a minute per org)."""
        return self._request("tick")
