"""Host Posture SDK for LimaCharlie v2.

Wraps the ``ext-host-posture`` extension and the ``host_posture_rule`` hive.

The rules live in the organization's ``host_posture_rule`` hive, one record
per rule (record name = rule id, data = ``{"rule": ..., "scope": ...}``). The
extension serves LimaCharlie's default pack of rules, the per-host results
and the scan and sweep actions over the standard extension request channel.
"""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .organization import Organization

from ..errors import ApiError, LimaCharlieError, ValidationError
from .extensions import Extensions
from .hive import Hive, HiveRecord, is_record_not_found

EXTENSION_NAME = "ext-host-posture"
HIVE_NAME = "host_posture_rule"

#: Tag on every record written by :meth:`HostPosture.install_default_pack`.
DEFAULT_PACK_TAG = "lc:default-pack"
#: Prefix of the tag holding the digest of the data the pack wrote. The
#: extension computes the digest and hands it out with the pack; clients write
#: it as given and never compute one. The extension compares it with the
#: record to tell an edited rule from an unedited one.
PACK_DIGEST_TAG_PREFIX = "lc:pack-sha256:"
#: Start of the comment of a record the pack wrote.
PACK_COMMENT_PREFIX = "LimaCharlie default pack"

# Sent as the etag of a write that must create a record. The hive ignores the
# etag when no record exists and refuses the write when one does (it matches no
# stored etag), so a record created between our check and the write is never
# overwritten.
_CREATE_ONLY_ETAG = "create-only: the record must not exist"

STATUSES = ("pass", "fail", "error", "not_applicable", "unsupported")
SEVERITIES = ("critical", "high", "medium", "low", "info")
#: Frameworks listed by ``query_standards`` (``cce`` is a cross-reference registry, not a standard).
STANDARD_FRAMEWORKS = ("cis", "stig", "nist", "pcidss")
#: Status of a control.
STANDARD_STATUSES = ("fail", "error", "pass", "not_assessed")
#: Host statuses ``query_standard`` can list.
STANDARD_HOST_STATUSES = ("fail", "error", "pass")


def _is_conflict(exc: Exception) -> bool:
    return isinstance(exc, ApiError) and (exc.status_code == 409 or "ETAG_MISMATCH" in str(exc))


def _is_cursor_expired(exc: Exception) -> bool:
    """True for the extension's "request the first page again" error (stale paging cursor)."""
    return "request the first page again" in str(exc) or "request the first page again" in str(
        getattr(exc, "response_body", "") or "")


def _paging(data: dict[str, Any], cursor: str | None, limit: int | None) -> None:
    if cursor:
        data["cursor"] = cursor
    if limit is not None:
        data["limit"] = limit


class HostPosture:
    """Host Posture client for LimaCharlie."""

    def __init__(self, org: Organization) -> None:
        self._org = org

    @property
    def oid(self) -> str:
        return self._org.oid

    def _request(self, action: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        return Extensions(self._org).request(EXTENSION_NAME, action, data=data or {}, unwrap=True)

    def _rules(self) -> Hive:
        return Hive(self._org, HIVE_NAME)

    # ------------------------------------------------------------------
    # Extension requests
    # ------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """Build identity, pack version and rule counts of the extension."""
        return self._request("status")

    def default_pack(self) -> dict[str, Any]:
        """LimaCharlie's default pack.

        Returns:
            dict: ``{pack_version, rules: [{id, version, title, severity,
                platforms, digest, record: {rule, scope}}]}``.
        """
        return self._request("default_pack")

    def pack_status(self) -> dict[str, Any]:
        """How each rule of the org's hive compares with the default pack.

        Returns:
            dict: ``{pack_version, rules: [{id, pack_version_of_rule,
                installed_version, state}]}`` with ``state`` one of ``new``,
                ``update_available``, ``current``, ``edited``, ``org_newer``.
        """
        return self._request("pack_status")

    def query_summary(self) -> dict[str, Any]:
        """Org-wide counts: hosts assessed and failing, results by status, and so on."""
        return self._request("query_summary")

    def query_hosts(
        self,
        *,
        platform: str | None = None,
        severity: str | None = None,
        status: str | None = None,
        search: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """One page of hosts with their failing counts (server-side filters)."""
        data: dict[str, Any] = {}
        for key, value in (("platform", platform), ("severity", severity), ("status", status), ("search", search)):
            if value:
                data[key] = value
        _paging(data, cursor, limit)
        return self._request("query_hosts", data)

    def query_host(self, sid: str) -> dict[str, Any]:
        """Every rule result of one host, with evidence."""
        return self._request("query_host", {"sid": sid})

    def query_rules(
        self,
        *,
        severity: str | None = None,
        platform: str | None = None,
        search: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """One page of rules with their assessed, failing and error host counts."""
        data: dict[str, Any] = {}
        for key, value in (("severity", severity), ("platform", platform), ("search", search)):
            if value:
                data[key] = value
        _paging(data, cursor, limit)
        return self._request("query_rules", data)

    def query_rule_hosts(
        self,
        rule_id: str,
        status: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """One page of the hosts that have ``status`` for a rule."""
        if status not in ("fail", "error", "pass", "not_applicable"):
            raise ValidationError("status must be one of fail, error, pass, not_applicable")
        data: dict[str, Any] = {"rule_id": rule_id, "status": status}
        _paging(data, cursor, limit)
        return self._request("query_rule_hosts", data)

    def query_standards(
        self,
        framework: str | None = None,
        benchmark: str | None = None,
        status: str | None = None,
        search: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """One page of standard controls with their status and exact host counts.

        A control is identified by ``<framework>/<benchmark>/<control>``. Filtering,
        sorting and paging are server-side; ``summary`` and ``benchmarks`` describe the
        whole filtered set, not just this page. Coverage is partial: only controls
        that an enabled rule maps to are listed. For OS-specific benchmarks only
        hosts running a matching OS are counted; each benchmark's
        ``hosts_os_unknown`` is the number of hosts not yet identified.

        Args:
            framework: Only this framework (``cis``, ``stig``, ``nist``, ``pcidss``).
            benchmark: Only this benchmark (e.g. ``rhel-9``, ``kubernetes``).
            status: Only controls with this status.
            search: Case-insensitive substring of a control id, title, benchmark name
                or the id or title of a mapped rule.
            cursor: ``next_cursor`` of the previous page.
            limit: Page size (the server defaults to 200 and allows at most 1000).

        Returns:
            dict: ``{summary, benchmarks, standards, next_cursor, complete}``;
                ``complete`` is false while hosts are still being re-counted after a
                change to the rules' standards mappings. Each standard has
                ``key``, ``framework``, ``benchmark``, ``control``, ``benchmark_name``,
                ``title``, ``url``, ``status``, ``worst_severity``, ``hosts``
                (``assessed``, ``failing``, ``error``, ``passing``) and ``rules``.

        Raises:
            ValidationError: If ``status`` is not a standard status.
        """
        if status and status not in STANDARD_STATUSES:
            raise ValidationError("status must be one of " + ", ".join(STANDARD_STATUSES))
        data: dict[str, Any] = {}
        for key, value in (("framework", framework), ("benchmark", benchmark),
                           ("status", status), ("search", search)):
            if value:
                data[key] = value
        _paging(data, cursor, limit)
        return self._request("query_standards", data)

    def query_all_standards(
        self,
        framework: str | None = None,
        benchmark: str | None = None,
        status: str | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Follow every page of :meth:`query_standards` and return them as one response.

        A paging cursor expires (after 50 minutes, or when the enabled rules change
        after the first page); the extension then answers "request the first page
        again". The listing restarts from the first page once; if that happens
        again the error is raised.

        Args:
            framework: Only this framework.
            benchmark: Only this benchmark.
            status: Only controls with this status.
            search: Case-insensitive substring filter.
            limit: Page size used for each request.

        Returns:
            dict: ``summary``, ``benchmarks`` and ``as_of`` of the first page (every
                page shares them), every control in ``standards``, an empty
                ``next_cursor``, and ``complete`` true only when every page was
                complete (``complete_detail`` is kept from the first incomplete page).

        Raises:
            ValidationError: If ``status`` is not a standard status.
            ApiError: If the cursor expires twice in a row, or on any other API error.
        """
        try:
            return self._collect_standards(framework, benchmark, status, search, limit)
        except ApiError as exc:
            if not _is_cursor_expired(exc):
                raise
        return self._collect_standards(framework, benchmark, status, search, limit)

    def _collect_standards(
        self,
        framework: str | None,
        benchmark: str | None,
        status: str | None,
        search: str | None,
        limit: int | None,
    ) -> dict[str, Any]:
        result: dict[str, Any] | None = None
        complete = True
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            page = self.query_standards(framework, benchmark, status, search, cursor=cursor, limit=limit)
            if result is None:
                result = dict(page)
                result["standards"] = list(page.get("standards") or [])
            else:
                result["standards"].extend(page.get("standards") or [])
            # A missing flag counts as complete: only an explicit false marks a page incomplete.
            if page.get("complete") is False:
                if complete and page.get("complete_detail"):
                    result["complete_detail"] = page["complete_detail"]
                complete = False
            next_cursor = page.get("next_cursor") or None
            if not next_cursor or next_cursor in seen:
                break
            seen.add(next_cursor)
            cursor = next_cursor
        result["next_cursor"] = ""
        if "complete" in result or not complete:
            result["complete"] = complete
        return result

    def query_standard(
        self,
        key: str,
        host_status: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """One control with its rules and one page of the hosts that have ``host_status``.

        Args:
            key: Control key ``<framework>/<benchmark>/<control>``; the benchmark may
                be empty (``cis//5.2.1``).
            host_status: Which hosts to list: ``fail`` (the server default), ``error``
                or ``pass``.
            cursor: ``next_cursor`` of the previous page of hosts.
            limit: Page size (the server defaults to 100 and allows at most 500).

        Returns:
            dict: ``{control, hosts, next_cursor}``. ``control`` is the control row of
                :meth:`query_standards` with ``description`` and ``remediation`` added
                to each rule; ``hosts`` is one page of host rows (``sid``,
                ``hostname``, ``platform``, ``status``, ``failing_rules``,
                ``error_rules``, ``last_seen``). ``os`` is a display string such as
                ``Ubuntu 22.04`` ("" when unknown); for an OS-specific benchmark only
                hosts running a matching OS are listed.

        Raises:
            ValidationError: If ``key`` is empty or ``host_status`` is not allowed.
        """
        if not key:
            raise ValidationError("key is required")
        if host_status and host_status not in STANDARD_HOST_STATUSES:
            raise ValidationError("host_status must be one of " + ", ".join(STANDARD_HOST_STATUSES))
        data: dict[str, Any] = {"key": key}
        if host_status:
            data["host_status"] = host_status
        _paging(data, cursor, limit)
        return self._request("query_standard", data)

    def scan(self, sid: str) -> dict[str, Any]:
        """Scan one online sensor now.

        Returns:
            dict: ``{job_id, sid, platform, tasks_issued}``.
        """
        return self._request("scan", {"sid": sid})

    def sweep(self, tags: list[str] | None = None) -> dict[str, Any]:
        """Sweep sensors now with reliable tasking, which reaches offline sensors.

        Args:
            tags: Only sensors carrying at least one of these tags. Default: all.

        Returns:
            dict: ``{job_id, sensors_tasked}``.
        """
        return self._request("sweep", {"tags": list(tags)} if tags else {})

    # ------------------------------------------------------------------
    # Default pack installation
    # ------------------------------------------------------------------

    def install_default_pack(
        self,
        ids: list[str] | None = None,
        *,
        update: bool = False,
        force: bool = False,
        enabled: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Write LimaCharlie's default pack into the org's ``host_posture_rule`` hive.

        Records are written with the caller's own permissions. Every decision
        comes from the extension's ``pack_status``; this client computes no
        digest. Nothing is overwritten silently:

        * ``new``: the record is created (create-only: a record created in the
          meantime is not replaced; on that conflict ``pack_status`` is read
          again and the rule's new state is reported as ``state_now``), with the tags ``lc:default-pack`` and
          ``lc:pack-sha256:<digest>``, the digest as ``default_pack`` returned it.
        * ``update_available``: replaced only with ``update`` (or ``force``).
          The state is checked again after the record is read, and the
          replacement is conditional on the etag of that read; it keeps
          the record's enabled state, expiry, other tags, ``ui_actions`` and
          own comment.
        * ``edited`` (including a record with no digest tag) and ``org_newer``
          (unedited, with a higher version than the pack's): replaced only
          with ``force``.
        * ``current``: nothing to do.

        Args:
            ids: Install only these rule ids (default: the whole pack).
            update: Replace unedited rules with a newer pack version.
            force: Also replace ``edited`` and ``org_newer`` rules (implies ``update``).
            enabled: State of rules that are created.
            dry_run: Report what would happen and write nothing.

        Returns:
            dict: ``pack_version``, ``dry_run`` and the lists ``created``,
                ``updated``, ``skipped`` (each with a ``reason``) and ``failed``.

        Raises:
            ValidationError: If a requested id is not in the pack or the
                extension returned no pack.
        """
        update = update or force
        pack = self.default_pack()
        entries = pack.get("rules")
        if not isinstance(entries, list) or not entries:
            raise ValidationError("the extension returned no default pack")
        pack_version = pack.get("pack_version")
        by_id = {str(e.get("id")): e for e in entries if isinstance(e, dict) and e.get("record")}
        if ids:
            missing = [i for i in ids if i not in by_id]
            if missing:
                raise ValidationError(
                    f"not in the default pack: {', '.join(missing)}. Available: {', '.join(sorted(by_id))}"
                )
            selected = list(dict.fromkeys(ids))
        else:
            selected = sorted(by_id)
        states = {
            str(r.get("id")): r
            for r in (self.pack_status().get("rules") or []) if isinstance(r, dict)
        }

        hive = self._rules()
        comment = f"{PACK_COMMENT_PREFIX} {pack_version}"
        result: dict[str, Any] = {
            "pack_version": pack_version, "dry_run": dry_run,
            "created": [], "updated": [], "skipped": [], "failed": [],
        }
        for rule_id in selected:
            try:
                self._install_one(
                    hive, result, by_id[rule_id], states.get(rule_id), comment,
                    update=update, force=force, enabled=enabled, dry_run=dry_run,
                )
            except LimaCharlieError as exc:
                result["failed"].append({"id": rule_id, "error": exc.raw_message})
        return result

    def _state_now(self, rule_id: str) -> str | None:
        """Re-read ``pack_status`` after a write conflict and return the rule's new state.

        Returns:
            str | None: The state the extension reports now, or None when it
                could not be read.
        """
        try:
            for item in self.pack_status().get("rules") or []:
                if isinstance(item, dict) and str(item.get("id")) == rule_id:
                    return item.get("state")
        except LimaCharlieError:
            return None
        return None

    def _install_one(
        self,
        hive: Hive,
        result: dict[str, Any],
        entry: dict[str, Any],
        status: dict[str, Any] | None,
        comment: str,
        *,
        update: bool,
        force: bool,
        enabled: bool,
        dry_run: bool,
    ) -> None:
        rule_id = str(entry["id"])
        data = entry["record"]
        digest = entry.get("digest")
        if not isinstance(digest, str) or not digest:
            raise ValidationError("the pack entry carries no digest")
        digest_tag = PACK_DIGEST_TAG_PREFIX + digest
        pack_rule_version = entry.get("version")
        if status is None:
            raise ValidationError("the extension reported no status for this rule")
        state = status.get("state")
        skip = {
            "id": rule_id, "state": state,
            "installed_version": status.get("installed_version"), "pack_version": pack_rule_version,
        }

        if state == "new":
            record = HiveRecord(
                name=rule_id, data=data, etag=_CREATE_ONLY_ETAG,
                enabled=enabled, tags=[DEFAULT_PACK_TAG, digest_tag], comment=comment,
            )
            item = {"id": rule_id, "version": pack_rule_version, "enabled": enabled}
            if dry_run:
                result["created"].append(item)
                return
            try:
                hive.set(record)
            except ApiError as exc:
                if _is_conflict(exc):
                    result["skipped"].append({
                        **skip, "state_now": self._state_now(rule_id),
                        "reason": "the record was created while installing, so it was not written: "
                                  "see state_now, and run the command again",
                    })
                    return
                raise
            result["created"].append(item)
            return

        if state == "current":
            result["skipped"].append({**skip, "reason": "already up to date"})
            return
        if state == "update_available":
            if not update:
                result["skipped"].append({
                    **skip, "update_available": True,
                    "reason": "a newer version is in the pack: pass --update to replace the unedited rule",
                })
                return
        elif state in ("edited", "org_newer"):
            if not force:
                why = ("the rule was edited" if state == "edited"
                       else "the rule is newer than the pack's")
                result["skipped"].append({**skip, "reason": f"{why}: pass --force to replace it"})
                return
        else:
            raise ValidationError(f"unknown pack state {state!r}")

        try:
            existing = hive.get(rule_id)
        except ApiError as exc:
            if is_record_not_found(exc):
                result["skipped"].append({**skip, "reason": "the record was deleted while installing: run the command again"})
                return
            raise
        # The state was read before this record was. Read it again now that the
        # etag is in hand: the write below is conditional on that etag, so an
        # edit after this point fails it, and an edit before this point shows
        # in the fresh state. Without this an edit between the two reads would
        # be overwritten by a plain --update.
        now = self._state_now(rule_id)
        if now != state:
            result["skipped"].append({
                **skip, "state_now": now,
                "reason": "the record changed while installing, so it was not replaced: "
                          "see state_now, and run the command again",
            })
            return
        tags = [t for t in (existing.tags or []) if not t.startswith(PACK_DIGEST_TAG_PREFIX)]
        if DEFAULT_PACK_TAG not in tags:
            tags.append(DEFAULT_PACK_TAG)
        tags.append(digest_tag)
        keep_comment = existing.comment and not existing.comment.startswith(PACK_COMMENT_PREFIX)
        record = HiveRecord(
            name=rule_id, data=data, etag=existing.etag,
            enabled=bool(existing.enabled), expiry=existing.expiry, tags=tags,
            comment=existing.comment if keep_comment else comment, ui_actions=existing.ui_actions,
        )
        item = {
            "id": rule_id, "state": state,
            "from_version": status.get("installed_version"), "to_version": pack_rule_version,
        }
        if dry_run:
            result["updated"].append(item)
            return
        try:
            hive.set(record)
        except ApiError as exc:
            if _is_conflict(exc):
                result["skipped"].append({
                    **skip, "state_now": self._state_now(rule_id),
                    "reason": "the record changed while updating, so it was not replaced: "
                              "see state_now, and run the command again",
                })
                return
            raise
        result["updated"].append(item)
