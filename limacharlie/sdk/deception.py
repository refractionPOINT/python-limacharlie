"""Deception SDK for LimaCharlie v2.

Wraps the ``ext-deception`` extension: decoys planted on endpoints through the
sensor, and drops (sensorless tokens: a link, a QR code, a host name, a
document) put anywhere an intruder would look.

Everything that decides what alerts lives in one record, the ``ext-deception``
record of the ``extension_config`` hive (policies, templates, reader
allowlists, declared drops). The extension serves the rest over the standard
extension request channel: plan and deploy, the decoys and hosts, coverage and
test-fire, the recorded hits and readers, the drops, and the uninstall.
:meth:`Deception.fleet_summary` reads the cross-tenant board
(``/deception/fleet/summary``): one row per organization the caller can see.

The extension validates every request and every configuration, so this client
validates nothing itself: it builds the request from the arguments given and
leaves out the ones that are not.
"""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .organization import Organization

from ..errors import ApiError, AuthenticationError, ValidationError
from .extensions import Extensions
from .hive import Hive, HiveRecord, is_record_not_found

EXTENSION_NAME = "ext-deception"
#: The configuration record: the ``extension_config`` record named after the extension.
CONFIG_HIVE = "extension_config"
CONFIG_RECORD = EXTENSION_NAME

# Sent as the etag of a write that must create the record. The hive ignores the
# etag when no record exists and refuses the write when one does (it matches no
# stored etag), so a record created between the existence check and the write
# is never overwritten.
_CREATE_ONLY_ETAG = "create-only: the record must not exist"

LAYERS = ("read", "modify", "delete", "use")
DROP_FORMS = ("url", "qr", "hostname", "document")
DOCUMENT_FORMATS = ("docx", "svg")
PLATFORMS = ("windows", "linux", "macos")
#: The fleet board's sorts, "show only" filters, states and issue types
#: (``/deception/fleet/summary``). The API refuses anything else.
FLEET_SORTS = ("name", "status", "hits24h", "hits7d", "lastHit", "paths", "rollout", "drops", "selfCheck")
FLEET_ONLY = ("partial", "rollout", "hostsMissing", "noFileEvents", "observing", "liveHits24h", "hits24h", "hits7d")
FLEET_STATUSES = (
    "uninstalling", "config_disabled", "not_configured", "broken", "needs_attention",
    "unavailable", "rolling_out", "hosts_missing", "observing", "protected",
    "pending", "site_unavailable", "no_deception",
)
FLEET_ISSUES = (
    "hosts_no_file_events", "pack_rule_broken", "hosts_not_protected", "alert_path_broken",
    "rule_edited", "rule_unverified", "rules_unchecked", "paths_partial", "nothing_deployed",
    "templates_unavailable", "source_quiet", "drop_form_broken", "alert_rule_off",
    "no_alert_path_works", "only_delete_alerts", "test_rule_off", "hosts_unknown",
    "rollout_incomplete", "rollout_unknown",
)


def _put(data: dict[str, Any], key: str, value: Any) -> None:
    """Set ``key`` when ``value`` was given: not None, not False, not an empty list."""
    if value is None or value is False:
        return
    if isinstance(value, (list, tuple)):
        if not value:
            return
        value = list(value)
    data[key] = value


def _paging(data: dict[str, Any], page_token: str | None, page_size: int | None) -> None:
    _put(data, "page_token", page_token or None)
    _put(data, "page_size", page_size)


class Deception:
    """Deception (``ext-deception``) client for LimaCharlie."""

    def __init__(self, org: Organization) -> None:
        self._org = org
        # Request-scoped thin user token for the fleet board, cached across
        # pages; the client's own token is never touched by fleet calls.
        self._fleet_jwt: str | None = None

    @property
    def oid(self) -> str:
        return self._org.oid

    def _request(self, action: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        return Extensions(self._org).request(EXTENSION_NAME, action, data=data or {}, unwrap=True)

    def _config_hive(self) -> Hive:
        return Hive(self._org, CONFIG_HIVE)

    # ------------------------------------------------------------------
    # Configuration record
    # ------------------------------------------------------------------

    def get_config(self) -> HiveRecord:
        """Read the configuration record (data, metadata and etag).

        Returns:
            HiveRecord: The ``ext-deception`` record of ``extension_config``.
        """
        return self._config_hive().get(CONFIG_RECORD)

    def set_config(
        self,
        config: dict[str, Any],
        *,
        etag: str | None = None,
        enabled: bool | None = None,
        usr_mtd: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write the configuration record.

        The extension validates the whole configuration when it is saved.

        * An existing record keeps its metadata (enabled state, tags, comment,
          expiry) unless ``enabled`` or ``usr_mtd`` is given. With
          ``enabled`` alone, the other metadata is kept and the write is
          conditional on the etag it was read with.
        * A record that does not exist yet is created enabled unless
          ``enabled`` is False (or ``usr_mtd`` says otherwise): a disabled
          record gives the extension an empty configuration. Creation is
          conditional, so a record created in the meantime is not replaced.

        Args:
            config: The configuration (the record's ``data``).
            etag: Write only if the stored record still has this etag
                (compare-and-set; from :meth:`get_config`).
            enabled: Set the record's enabled state.
            usr_mtd: A whole metadata block, as a record read with
                :meth:`get_config` carries it. It replaces the stored metadata;
                a block without ``enabled`` stores the record disabled, as the
                hive does. ``enabled`` overrides its ``enabled``.

        Returns:
            dict: The hive's answer.

        Raises:
            ValidationError: If ``etag`` is given and the record does not
                exist (it was deleted since it was read).
            ApiError: If the stored metadata cannot be read (other than
                a missing record).
            ApiError: If the hive refuses the write, for example on an etag
                mismatch.
        """
        hive = self._config_hive()
        # Reading the stored metadata takes ext.conf.get (or ext.conf.get.mtd).
        # The hive ignores an etag when no record exists, so existence is
        # checked here: a stale etag of a deleted record is refused, and a
        # new record is written create-only.
        try:
            current: HiveRecord | None = hive.get_metadata(CONFIG_RECORD)
        except ApiError as exc:
            if not is_record_not_found(exc):
                raise
            current = None
        if current is None and etag:
            raise ValidationError(
                f"the {CONFIG_RECORD} record no longer exists, so the etag cannot match: "
                "read it again, or write it without an etag to create it"
            )

        record = HiveRecord(name=CONFIG_RECORD, data=config, etag=etag)
        if current is None:
            record.etag = _CREATE_ONLY_ETAG
        if usr_mtd is not None:
            record.expiry = usr_mtd.get("expiry")
            record.enabled = bool(usr_mtd.get("enabled", False))
            record.tags = usr_mtd.get("tags")
            record.comment = usr_mtd.get("comment")
            record.ui_actions = usr_mtd.get("ui_actions")
            if enabled is not None:
                record.enabled = enabled
        elif current is None:
            record.enabled = True if enabled is None else enabled
        elif enabled is not None:
            # A metadata block replaces the stored one: start from it, and
            # make the write conditional on the etag read with it, so a
            # concurrent change to the tags or comment is not lost.
            record.enabled = enabled
            record.tags = current.tags
            record.comment = current.comment
            record.expiry = current.expiry
            record.ui_actions = current.ui_actions
            if not record.etag:
                record.etag = current.etag
        # Otherwise data only: the hive keeps the stored metadata as it is.
        return hive.set(record)

    def enable_config(self) -> dict[str, Any]:
        """Enable the configuration record (a disabled record reads as empty).

        Returns:
            dict: The hive's answer.
        """
        hive = self._config_hive()
        record = hive.get_metadata(CONFIG_RECORD)
        record.enabled = True
        return hive.set(record)

    # ------------------------------------------------------------------
    # Plan, deploy and rollout
    # ------------------------------------------------------------------

    def plan(
        self,
        *,
        policy: str | None = None,
        sid: str | None = None,
        draft_policy: dict[str, Any] | None = None,
        draft_templates: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Show what deploy would do (read-only).

        Args:
            policy: Limit to one policy.
            sid: Limit to one sensor.
            draft_policy: Plan an unsaved policy record instead (not with
                ``policy`` or ``sid``).
            draft_templates: With ``draft_policy``: template records the save
                would add.

        Returns:
            dict: ``plan``, ``pack``, ``watch_budget``, ``sources``,
                ``reader_lookups``, ``warnings``, ``drops`` and, with a draft,
                ``draft``.
        """
        data: dict[str, Any] = {}
        _put(data, "policy", policy)
        _put(data, "sid", sid)
        _put(data, "draft_policy", draft_policy)
        _put(data, "draft_templates", draft_templates)
        return self._request("plan", data)

    def deploy(
        self,
        *,
        policy: str | None = None,
        sid: str | None = None,
        apply_pack: list[str] | None = None,
        apply_all_pack: bool = False,
    ) -> dict[str, Any]:
        """Apply the configuration: rules, other extensions' entries, decoys.

        Args:
            policy: Limit to one policy.
            sid: Limit to one sensor.
            apply_pack: Shipped detection rules to overwrite with the current
                shipped version.
            apply_all_pack: Overwrite every shipped rule.

        Returns:
            dict: ``ops`` and what the deploy wrote.
        """
        data: dict[str, Any] = {}
        _put(data, "policy", policy)
        _put(data, "sid", sid)
        _put(data, "apply_pack", apply_pack)
        _put(data, "apply_all_pack", apply_all_pack)
        return self._request("deploy", data)

    def rollout_status(self) -> dict[str, Any]:
        """Where the rollout to the sensors stands; cheap enough to poll."""
        return self._request("rollout_status")

    def restore_rules(self, rules: list[str]) -> dict[str, Any]:
        """Put shipped detection rules back as shipped, enabled, without a rollout.

        Args:
            rules: Shipped rule names, for example ``deception-alert``.

        Returns:
            dict: ``rules``: one result per rule (``name``, ``restored``,
                ``enabled``, ``error`` and ``code``).
        """
        return self._request("restore_rules", {"rules": list(rules)})

    def list_kinds(self) -> dict[str, Any]:
        """Decoy kinds with their spec schemas, the template library and the benign readers."""
        return self._request("list_kinds")

    # ------------------------------------------------------------------
    # Decoys and hosts
    # ------------------------------------------------------------------

    def list_decoys(
        self,
        *,
        policy: str | None = None,
        sid: str | None = None,
        states: list[str] | None = None,
        include_test: bool = False,
        template: str | None = None,
        kind: str | None = None,
        text: str | None = None,
        cause: str | None = None,
        summary: bool = False,
        include_superseded: bool = False,
        exclude_skipped: bool = False,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of decoys (no secret value is ever returned).

        Args:
            policy: Only this policy's decoys.
            sid: Only this sensor's decoys.
            states: Any of planned, placed, verified, retired, gone, failed.
            include_test: Also list test-fire decoys.
            template: Only this template's decoys.
            kind: Only this kind's decoys.
            text: Substring of path, template, policy, hostname or sensor id.
            cause: Only failed decoys of this failure cause.
            summary: Also count every match before paging.
            include_superseded: Also list earlier failed attempts.
            exclude_skipped: Leave out decoys skipped on purpose.
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``instances``, ``next_page_token`` and, with ``summary``, ``summary``.
        """
        data: dict[str, Any] = {}
        for key, value in (
            ("policy", policy), ("sid", sid), ("states", states), ("include_test", include_test),
            ("template", template), ("kind", kind), ("text", text), ("cause", cause),
            ("summary", summary), ("include_superseded", include_superseded),
            ("exclude_skipped", exclude_skipped),
        ):
            _put(data, key, value)
        _paging(data, page_token, page_size)
        return self._request("list", data)

    def list_hosts(
        self,
        *,
        policy: str | None = None,
        template: str | None = None,
        text: str | None = None,
        states: list[str] | None = None,
        include_test: bool = False,
        status: str | None = None,
        include_superseded: bool = False,
        sid: str | None = None,
        summary: bool = False,
        sort: str | None = None,
        include_deleted: bool = False,
        file_events_unavailable: bool = False,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of targeted sensors and sensors with decoys, with their status.

        Args:
            policy: Only this policy.
            template: Only sensors holding this template's decoy.
            text: Substring of hostname, sensor id, path, template or policy.
            states: Decoy states that count (default planned, placed, verified, failed).
            include_test: Also count test-fire decoys.
            status: Only sensors of this status (protected, partial, pending,
                failed, skipped, none, no_decoy, not_reached, restricted).
            include_superseded: Also count earlier failed attempts.
            sid: Only this sensor.
            summary: Also count every matching host by status.
            sort: ``sid`` (default) or ``problems``.
            include_deleted: Also list sensors removed from the platform.
            file_events_unavailable: Only the targeted hosts whose sensor
                cannot report file reads or changes (no kernel monitoring, or
                an old Windows sensor): they alert on credential use only.
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``hosts``, ``next_page_token``, ``targets`` and, with
                ``summary``, ``summary``.
        """
        data: dict[str, Any] = {}
        for key, value in (
            ("policy", policy), ("template", template), ("text", text), ("states", states),
            ("include_test", include_test), ("status", status),
            ("include_superseded", include_superseded), ("sid", sid), ("summary", summary),
            ("sort", sort), ("include_deleted", include_deleted),
            ("file_events_unavailable", file_events_unavailable),
        ):
            _put(data, key, value)
        _paging(data, page_token, page_size)
        return self._request("list_hosts", data)

    def _decoy_op(
        self,
        action: str,
        policy: str | None,
        sid: str | None,
        instance_ids: list[str] | None,
        template: str | None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {}
        _put(data, "policy", policy)
        _put(data, "sid", sid)
        _put(data, "instance_ids", instance_ids)
        _put(data, "template", template)
        return self._request(action, data)

    def verify(
        self,
        *,
        policy: str | None = None,
        sid: str | None = None,
        instance_ids: list[str] | None = None,
        template: str | None = None,
    ) -> dict[str, Any]:
        """Re-check that decoys are still in place (scopes combine).

        Args:
            policy: The live decoys of this policy.
            sid: The live decoys of this sensor.
            instance_ids: These decoys.
            template: The live decoys of this template.

        Returns:
            dict: ``started``, ``skipped``, ``operations``, ``issues`` and
                ``more`` (true: call again to continue).
        """
        return self._decoy_op("verify", policy, sid, instance_ids, template)

    def rotate(
        self,
        *,
        policy: str | None = None,
        sid: str | None = None,
        instance_ids: list[str] | None = None,
        template: str | None = None,
    ) -> dict[str, Any]:
        """Retire decoys and plant replacements with new secrets at new paths.

        Args:
            policy: The decoys of this policy.
            sid: The decoys of this sensor.
            instance_ids: These decoys.
            template: The decoys of this template.

        Returns:
            dict: As :meth:`verify`.
        """
        return self._decoy_op("rotate", policy, sid, instance_ids, template)

    def remove(
        self,
        *,
        policy: str | None = None,
        sid: str | None = None,
        instance_ids: list[str] | None = None,
        template: str | None = None,
    ) -> dict[str, Any]:
        """Remove decoys from their hosts, after checking each file is still the one planted.

        Args:
            policy: The decoys of this policy.
            sid: The decoys of this sensor.
            instance_ids: These decoys.
            template: The decoys of this template.

        Returns:
            dict: As :meth:`verify`.
        """
        return self._decoy_op("remove", policy, sid, instance_ids, template)

    # ------------------------------------------------------------------
    # Coverage and test-fire
    # ------------------------------------------------------------------

    def coverage(self, policy: str | None = None) -> dict[str, Any]:
        """What is covered, unavailable, blind or broken.

        Args:
            policy: Limit to one policy.

        Returns:
            dict: ``coverage``, ``sources``, ``metering``, ``drops`` and, for
                the whole org, ``sensors`` and ``alert_paths``.
        """
        data: dict[str, Any] = {}
        _put(data, "policy", policy)
        return self._request("coverage", data)

    def test_fire(self, *, policy: str | None = None, drop_id: str | None = None) -> dict[str, Any]:
        """Fire the test-only decoys, one run per alert path, or one drop.

        Args:
            policy: Only this policy's alert paths.
            drop_id: Fire this drop instead (not with ``policy``).

        Returns:
            dict: ``runs`` and ``issues``.
        """
        data: dict[str, Any] = {}
        _put(data, "policy", policy)
        _put(data, "drop_id", drop_id)
        return self._request("test_fire", data)

    def list_test_runs(
        self,
        *,
        policy: str | None = None,
        template: str | None = None,
        layer: str | None = None,
        state: str | None = None,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of recent test-fire runs, newest first.

        Args:
            policy: Only this policy's runs.
            template: Only this template's runs.
            layer: read, modify, delete or use.
            state: pending or finished.
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``runs`` and ``next_page_token``.
        """
        data: dict[str, Any] = {}
        for key, value in (("policy", policy), ("template", template), ("layer", layer), ("state", state)):
            _put(data, key, value)
        _paging(data, page_token, page_size)
        return self._request("list_test_runs", data)

    def list_test_paths(
        self,
        *,
        policy: str | None = None,
        template: str | None = None,
        state: str | None = None,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of alert paths with their latest test result.

        Args:
            policy: Only this policy's paths.
            template: Only this template's paths.
            state: passed, rule_off, test_rule_off, failed, untested,
                not_testable or testable.
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``paths``, ``next_page_token``, ``counts``, ``proven`` and
                ``not_proven``.
        """
        data: dict[str, Any] = {}
        for key, value in (("policy", policy), ("template", template), ("state", state)):
            _put(data, key, value)
        _paging(data, page_token, page_size)
        return self._request("list_test_paths", data)

    # ------------------------------------------------------------------
    # Hits and readers
    # ------------------------------------------------------------------

    def list_hits(
        self,
        *,
        since: int | None = None,
        until: int | None = None,
        layer: str | None = None,
        template: str | None = None,
        policy: str | None = None,
        sid: str | None = None,
        classification: str | None = None,
        event_types: list[str] | None = None,
        drop_id: str | None = None,
        include_test: bool = False,
        mode: str | None = None,
        group: bool = False,
        group_id: str | None = None,
        case_group_key: str | None = None,
        hit_id: str | None = None,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of recorded hits (or hit groups), newest first.

        Args:
            since: Only hits at or after this time (Unix seconds).
            until: Only hits before this time (Unix seconds).
            layer: read, modify, delete or use.
            template: Only hits on this template's decoys.
            policy: Only this policy's hits.
            sid: Only this sensor's hits.
            classification: For example ai-agent-likely or link-preview-likely.
            event_types: Any of deception_hit, deception_drop_hit,
                deception_coverage_warning (default: every type).
            drop_id: Only this drop's hits.
            include_test: Also list synthetic test-fire hits.
            mode: observe, live or context.
            group: List hit groups instead of hits.
            group_id: Only the hits of this group.
            case_group_key: Only the hits of this incident.
            hit_id: Only this hit (the other filters are not applied).
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``hits`` (or ``groups``), ``next_page_token`` and, on the
                first page, ``total`` and ``total_capped``.
        """
        data: dict[str, Any] = {}
        for key, value in (
            ("since", since), ("until", until), ("layer", layer), ("template", template),
            ("policy", policy), ("sid", sid), ("classification", classification),
            ("drop_id", drop_id), ("include_test", include_test), ("mode", mode),
            ("group", group), ("group_id", group_id), ("case_group_key", case_group_key),
            ("hit_id", hit_id),
        ):
            _put(data, key, value)
        if event_types:
            if len(event_types) == 1:
                data["event_type"] = event_types[0]
            else:
                data["event_types"] = list(event_types)
        _paging(data, page_token, page_size)
        return self._request("list_hits", data)

    def list_readers(
        self,
        *,
        days: int | None = None,
        policy: str | None = None,
        template: str | None = None,
        platform: str | None = None,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """Who reads the decoys, and the allowlist entry that would approve each reader.

        Args:
            days: The window, ending now (default 30, at most 90).
            policy: Only this policy's decoys.
            template: Only this template's decoys.
            platform: windows, linux or macos.
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``readers``, ``unknown_process``, ``window``, ``lookups`` and
                ``next_page_token``.
        """
        data: dict[str, Any] = {}
        for key, value in (("days", days), ("policy", policy), ("template", template), ("platform", platform)):
            _put(data, key, value)
        _paging(data, page_token, page_size)
        return self._request("list_readers", data)

    # ------------------------------------------------------------------
    # Drops
    # ------------------------------------------------------------------

    def create_drop(
        self,
        form: str,
        label: str,
        *,
        memo: str | None = None,
        format: str | None = None,
        domain: str | None = None,
        mode: str | None = None,
        redirect_url: str | None = None,
        document: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Make a drop: a token with no sensor behind it.

        Args:
            form: url, qr, hostname or document.
            label: Where the drop is put (shown as the case's host).
            memo: Notes for the analyst.
            format: Document drops: docx or svg.
            domain: One of the deployment's decoy domains.
            mode: live (default) or observe. A drop in observe stays in
                observe until its mode is set to live.
            redirect_url: url and qr drops: where a visitor is sent after the hit.
            document: Document drops: file_name, title, lines, link_text, author.

        Returns:
            dict: ``drop`` and ``paste`` (what to put where it goes: the one
                answer that carries a secret value).
        """
        data: dict[str, Any] = {"form": form, "label": label}
        for key, value in (
            ("memo", memo), ("format", format), ("domain", domain), ("mode", mode),
            ("redirect_url", redirect_url),
        ):
            _put(data, key, value)
        if document is not None:
            data["document"] = document
        return self._request("create_drop", data)

    def list_drops(
        self,
        *,
        forms: list[str] | None = None,
        states: list[str] | None = None,
        text: str | None = None,
        include_test: bool = False,
        name: str | None = None,
        managed_by: str | None = None,
        last_hit: str | None = None,
        last_hit_since: str | None = None,
        sort: str | None = None,
        page_token: str | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of drops, without their secret values.

        Args:
            forms: Any of url, qr, hostname, document.
            states: Any of active, disabled, deleted (default active and disabled).
            text: Substring of the label or memo.
            include_test: Also list the hidden test drops.
            name: Only the drop of this configuration name.
            managed_by: config or api.
            last_hit: never, since or not_since.
            last_hit_since: RFC 3339 time, for ``last_hit`` since and not_since.
            sort: created (default) or last_hit.
            page_token: From the previous page.
            page_size: Up to 500 (default 100).

        Returns:
            dict: ``drops``, ``next_page_token`` and, on the first page,
                ``total`` and ``total_capped``.
        """
        data: dict[str, Any] = {}
        for key, value in (
            ("forms", forms), ("states", states), ("text", text), ("include_test", include_test),
            ("name", name), ("managed_by", managed_by), ("last_hit", last_hit),
            ("last_hit_since", last_hit_since), ("sort", sort),
        ):
            _put(data, key, value)
        _paging(data, page_token, page_size)
        return self._request("list_drops", data)

    def get_drop(self, *, drop_id: str | None = None, name: str | None = None) -> dict[str, Any]:
        """One drop, with what to paste.

        Args:
            drop_id: The drop's id.
            name: Or the configuration name of a declared drop.

        Returns:
            dict: ``drop`` and ``paste`` (a deleted drop has none).

        Raises:
            ValidationError: Unless exactly one of ``drop_id`` and ``name`` is given.
        """
        if bool(drop_id) == bool(name):
            raise ValidationError("give exactly one of drop_id and name")
        return self._request("get_drop", {"drop_id": drop_id} if drop_id else {"name": name})

    def _drop_version(self, drop_id: str, version: int | None) -> int:
        if version is not None:
            return version
        current = self.get_drop(drop_id=drop_id).get("drop") or {}
        if not isinstance(current.get("version"), int):
            raise ValidationError(f"the extension returned no version for drop {drop_id}")
        return current["version"]

    def update_drop(
        self,
        drop_id: str,
        version: int | None = None,
        *,
        label: str | None = None,
        memo: str | None = None,
        state: str | None = None,
        mode: str | None = None,
        redirect_url: str | None = None,
        document: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Change a drop made with :meth:`create_drop` (compare-and-set on version).

        A field left as None is unchanged. An empty ``redirect_url`` removes
        the redirect. A ``document``
        replaces the content (``{}`` makes it all generated again).

        Args:
            drop_id: The drop's id.
            version: The version read with the drop. None: read the drop now
                and use its current version.
            label: As in :meth:`create_drop`.
            memo: As in :meth:`create_drop`.
            state: active or disabled.
            mode: live or observe.
            redirect_url: A public https URL, or "" to remove the redirect.
            document: Document drops: the new content.

        Returns:
            dict: ``drop``.
        """
        data: dict[str, Any] = {"drop_id": drop_id, "version": self._drop_version(drop_id, version)}
        for key, value in (
            ("label", label), ("memo", memo), ("state", state), ("mode", mode),
            ("redirect_url", redirect_url), ("document", document),
        ):
            if value is not None:
                data[key] = value
        return self._request("update_drop", data)

    def rotate_drop(self, drop_id: str, version: int | None = None) -> dict[str, Any]:
        """Give a drop a new secret; the old one keeps alerting for 90 days.

        Args:
            drop_id: The drop's id.
            version: The version read with the drop. None: read the drop now
                and use its current version.

        Returns:
            dict: ``drop`` and ``paste`` (the new value).
        """
        return self._request(
            "rotate_drop", {"drop_id": drop_id, "version": self._drop_version(drop_id, version)},
        )

    def delete_drop(self, drop_id: str) -> dict[str, Any]:
        """Stop a drop's alerts for good (not reversible).

        Args:
            drop_id: The drop's id.

        Returns:
            dict: ``drop``.
        """
        return self._request("delete_drop", {"drop_id": drop_id})

    def draft_drop_document(self, format: str, document: dict[str, Any] | None = None) -> dict[str, Any]:
        """The content a document drop would be generated with (read-only).

        Args:
            format: docx or svg.
            document: Fields to keep as given.

        Returns:
            dict: ``document``: file_name, title, lines, link_text, author.
        """
        data: dict[str, Any] = {"format": format}
        if document:
            data["document"] = document
        return self._request("draft_drop_document", data)

    # ------------------------------------------------------------------
    # Fleet (multi-org)
    # ------------------------------------------------------------------

    def fleet_summary(
        self,
        *,
        group: str | None = None,
        sort: str | None = None,
        direction: str | None = None,
        statuses: list[str] | None = None,
        only: list[str] | None = None,
        sites: list[str] | None = None,
        include_no_deception: bool = False,
        query: str | None = None,
        issue: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        all_orgs: bool = True,
    ) -> dict[str, Any]:
        """Read the cross-tenant Deception board: one row per organization.

        The organizations are every one the caller can access (or an org
        group's members), keeping those where the caller holds
        ``ext.request``; any other is left out, never an error. Rows are
        keyset-paged by organization; the first page also carries the
        rollups over the whole scope. Not scoped to this client's
        organization.

        Args:
            group: An org-group id: only the group's member organizations
                (the caller must be a member or owner of the group).
            sort: Board mode: name, status, hits24h, hits7d, lastHit, paths,
                rollout, drops or selfCheck (the whole scope is ordered and
                filtered by the API, then paged in that order). Any other
                board-mode argument given without a sort sorts by hits24h, as
                the console does: the API applies filters only in board mode.
            direction: Board mode: asc or desc (default desc).
            statuses: Board mode: only organizations in any of these states.
            only: Board mode: "show only" filters, all of which must match.
            sites: Board mode: only these datacenter aliases.
            include_no_deception: Board mode: also list organizations without
                Deception.
            query: Board mode: part of the organization's name, id or
                datacenter alias (case-insensitive).
            issue: Board mode: only organizations having this issue.
            cursor: The ``next_cursor`` of the previous page.
            limit: Organizations per page (default 200, at most 500).
            all_orgs: With user credentials, mint a thin user token for this
                call so the API resolves the user's current organizations
                (the client's own token is scoped to one organization). It is
                cached across pages and minted again once on a 401. Ignored
                for an organization API key.

        Returns:
            dict: ``orgs``, ``pending``, ``pending_failed``,
                ``not_subscribed``, ``unavailable_sites``, ``next_cursor``,
                ``total_orgs``, ``skipped``, ``partial`` and, on the first
                page, ``rollups``. In board mode also ``sorted`` (always true
                here), ``order``, ``matched``, ``issue_filter_supported`` and,
                on the first page, ``sites``.

        Raises:
            AuthenticationError: If the thin user token is refused twice.
            ApiError: In board mode, if a datacenter cannot sort or filter
                the board (its extension predates board mode), or the answer
                does not say it applied ``issue``: the board is never
                returned unfiltered in place of the filtered one.
        """
        board = bool(
            sort or direction or statuses or only or sites or include_no_deception
            or query or issue
        )
        if board and not sort:
            sort = "hits24h"
        qp: list[tuple[str, str]] = []
        for key, value in (
            ("group", group), ("sort", sort), ("dir", direction),
            ("status", ",".join(statuses) if statuses else None),
            ("only", ",".join(only) if only else None),
            ("site", ",".join(sites) if sites else None),
            ("nodec", "1" if include_no_deception else None),
            ("q", query), ("issue", issue), ("cursor", cursor or None),
            ("limit", str(limit) if limit is not None else None),
        ):
            if value is not None:
                qp.append((key, value))

        page = self._fleet_get(qp, all_orgs)
        if board and isinstance(page, dict):
            if page.get("sorted") is not True:
                unsupported = page.get("sort_unsupported_sites") or []
                where = f" ({', '.join(str(x) for x in unsupported)})" if unsupported else ""
                raise ApiError(
                    "the board's filters and sort could not be applied: a datacenter's "
                    f"Deception extension predates board mode{where}. Nothing filtered was "
                    "returned; list without a sort or filter to page every organization",
                    response_body=page,
                )
            if issue and page.get("issue_filter_supported") is not True:
                raise ApiError(
                    "the issue filter was not applied by every datacenter: its rows would be "
                    "the whole scope's, not the filtered list",
                    response_body=page,
                )
        return page

    def _fleet_get(self, qp: list[tuple[str, str]], all_orgs: bool) -> Any:
        client = self._org.client
        path = "deception/fleet/summary"
        is_user_scoped = (
            getattr(client, "_uid", None) is not None
            or getattr(client, "_oauth_creds", None) is not None
        )
        if not (all_orgs and is_user_scoped):
            return client.request("GET", path, query_params=qp or None)

        # Sent as an explicit Authorization header with is_no_auth, so the
        # client's own (organization-scoped) token and its refresh on a 401
        # stay out of the call: that refresh would mint an organization token
        # and silently narrow the board to one organization.
        if self._fleet_jwt is None:
            self._fleet_jwt = client.mint_jwt(oid="-")
        for attempt in range(2):
            try:
                return client.request(
                    "GET", path, query_params=qp or None, is_no_auth=True,
                    extra_headers={"Authorization": f"Bearer {self._fleet_jwt}"},
                )
            except AuthenticationError:
                self._fleet_jwt = None
                if attempt == 1:
                    raise
                self._fleet_jwt = client.mint_jwt(oid="-")
        raise AssertionError("unreachable")

    # ------------------------------------------------------------------
    # Uninstall
    # ------------------------------------------------------------------

    def uninstall(self, *, force: bool = False, cancel: bool = False) -> dict[str, Any]:
        """Start or advance the uninstall, and return its status.

        Args:
            force: Finish although decoys remain on offline sensors.
            cancel: Abandon the uninstall.

        Returns:
            dict: ``state``, ``safe_to_unsubscribe``, ``message``, ``decoys``,
                ``rules_kept`` and ``issues``.
        """
        data: dict[str, Any] = {}
        _put(data, "force", force)
        _put(data, "cancel", cancel)
        return self._request("uninstall", data)

    def uninstall_status(self) -> dict[str, Any]:
        """Where an uninstall stands, without changing anything."""
        return self._request("uninstall_status")
