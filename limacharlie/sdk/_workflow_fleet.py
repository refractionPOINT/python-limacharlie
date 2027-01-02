"""Workflows over many organizations: what needs a person, stop, what it leaves behind, what waits after a restore, secrets and policies."""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from hashlib import sha256
from typing import Any
from urllib.parse import quote, urlencode

from ..errors import AuthenticationError
from ..workflow.contract import canonical, project, validate
from ._workflow_http import WorkflowsError, _request
from ._workflow_wire import _oid, _require, _text
from .organization import Organization

ATTENTION_KINDS = ("failed", "waiting", "unclear", "waiting_for_sandbox", "start_limit", "rule_fault")
# The kinds whose rows are workflows and not runs, each with the field that says why.
_WHY = {"start_limit": "limits", "rule_fault": "rule_faults"}
# Those of a request that names none.
ATTENTION_DEFAULT = ATTENTION_KINDS[:3]
FLEET_ORGS = 10_000
# Why nothing was done in an organization, for certain: the same call does not help, or it works later. With any other
# reason, also one that only a later service has, nobody knows.
NOTHING_DONE = ("NOT_OPEN", "NOT_SUPPORTED", "KEY_REUSED", "LIMIT_REACHED", "ORG_NOT_IN_REGION")
NOTHING_DONE_YET = ("CAPACITY_BUSY", "REGION_PAUSED")
# The results that say for certain what became of a request, by what was asked. A later service may have others.
RESULTS = {
    "stop": ("stopped", "already_stopped", "lifted", "not_allowed"),
    "lift": ("lifted", "not_stopped", "other_stop", "not_allowed"),
    "held": ("decided", "already_decided", "not_restored", "not_allowed"),
}
# Seconds before each new request for a page that a region did not answer for.
_RETRY_WAITS = (1, 2, 4)
_CREATE_ONLY = "create-only: the record must not exist"


class _OrgAuth:
    """The client's credentials, with a token for another organization."""

    _on_refresh_auth = None

    def __init__(self, client, oid):
        self._client = client
        self.oid = oid
        # The caller chose this identity: it covers the organizations that it names, and is never replaced.
        self._jwt = client._given_jwt

    def __getattr__(self, name):
        return getattr(self._client, name)

    def refresh_jwt(self, timeout=None):
        if self._client._given_jwt is not None:
            raise AuthenticationError("The given JWT was refused.")
        self._jwt = self._client.mint_jwt(oid=self.oid, timeout=timeout)


def _selection(group_id, oids):
    body: dict[str, Any] = {}
    if group_id is not None:
        body["group_id"] = _oid(group_id)
    if oids is not None:
        _require(0 < len(oids) <= FLEET_ORGS and len(set(oids)) == len(oids), "1-10000 unique oids")
        body["oids"] = [_oid(oid) for oid in oids]
    return body


def _cursor(out, sent):
    """The cursor of a reply, or None at the end"""
    following = out.get("cursor") or None
    _require(following is None or isinstance(following, str) and len(following) <= 4096 and following != sent)
    return following


def _code(value):
    """Whether a value has the form of a reason. A later service may have one that this version does not know"""
    return isinstance(value, str) and re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,63}", value) is not None


def _named(row, model):
    """Check a row that the gateway gave the name of its organization"""
    _require(isinstance(row, dict) and isinstance(row.get("name", ""), str))
    project(model, {k: v for k, v in row.items() if k != "name"})
    _oid(row["oid"])
    return row


_REACH = ("asked", "not_allowed", "not_allowed_count")


def _reached(page, oids, group_id, *rows, first=None):
    """Check of which organizations a page is, and what the first one says of those that were left out

    An older service does not say how many were asked. rows are the lists of the page that name an organization. first
    says whether this is the first page, for a list whose service always says it there and nowhere else.
    """
    _require(first is None or all((key in page) is first for key in _REACH))
    refused = [_oid(oid) for oid in page.get("not_allowed", ())]
    answered = {row["oid"] for some in rows for row in some}
    _require(len(set(refused)) == len(refused) and answered.isdisjoint(refused))
    if oids is not None and group_id is None:
        _require(answered.union(refused).issubset(oids))
    if "asked" in page or "not_allowed_count" in page:
        _require("not_allowed" in page and all(type(page.get(k)) is int for k in ("asked", "not_allowed_count")))
        # The list of them ends somewhere, but it is never empty when there are some.
        _require(page["asked"] >= 0 and page["not_allowed_count"] >= len(refused) >= min(page["not_allowed_count"], 1))
        # An organization that was named is asked or refused, whether it exists or not, and so is each that has a row.
        count = page["asked"] + page["not_allowed_count"]
        _require(count >= len(answered.union(refused, oids or ())) and page["asked"] >= len(answered))
        _require(oids is None or group_id is not None or count == len(oids))


def _stop_count(page):
    """Of how many organizations a page about one stop is"""
    return len(page["items"]) + len(page["unknown"]) + page["not_stopped"]


def _silent(page, given_up=()):
    """The organizations of a page whose region may answer when it is asked again"""
    return {row["oid"] for row in page["unknown"] if row["reason"] == "SITE_UNAVAILABLE"}.difference(given_up)


def _followed(ask, query, max_pages):
    """Follow the cursor, and ask again for a page that misses organizations: the next one starts after their rows"""
    given_up: set[str] = set()
    for _ in range(max_pages):
        page = ask(**query)
        for wait in _RETRY_WAITS:
            if not _silent(page, given_up):
                break
            time.sleep(wait)
            try:
                again = ask(**query)
            except WorkflowsError:
                break  # the page that is there says what is missing
            if len(_silent(again)) <= len(_silent(page)):
                page = again
        given_up |= _silent(page)
        yield page
        if "cursor" not in page:
            return
        query["cursor"] = page["cursor"]
    raise WorkflowsError("page_limit_reached")


def _target(package_sha256, workflow, everything):
    """What a stop is about, as the fields of a request"""
    named = [package_sha256 is not None, workflow is not None, bool(everything)]
    _require(sum(named) == 1, "say what to stop: one of package_sha256, workflow or everything")
    if package_sha256 is not None:
        validate("hash", package_sha256)
        return {"package_sha256": package_sha256}
    if workflow is not None:
        validate("id", workflow)
        return {"workflow": workflow}
    return {"scope": "everything"}


class Fleet:
    """Read and act on many organizations. Every one is checked for the caller's permission."""

    def fleet_attention(
        self,
        *,
        kinds: list[str] | None = None,
        workflow: str | None = None,
        since_ms: int | None = None,
        group_id: str | None = None,
        oids: list[str] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        order: str = "newest",
        by_workflow: bool = False,
        count_kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        """List the runs that need attention across organizations, with workflow.run.get in each.

        One kind follows the other: ``failed``, then ``waiting`` (for an
        approval or an answer), then ``unclear`` (a change whose outcome a
        person must settle), then ``waiting_for_sandbox`` (a Python step has
        waited for a sandbox for more than 5 minutes), then ``start_limit``,
        then ``rule_fault``, each with the newest first. The last three are
        listed and counted only when you name them. A run that waits for a sandbox goes on by itself.
        It can be waiting or unclear too, and then has a row in both. A row of
        ``start_limit`` is about a workflow and not a run: starts by D&R rules,
        webhooks or schedules wait for a limit, or were lost in this clock
        hour or the one before. ``start_limit_lost`` in ``totals`` says how
        many of these workflows lost some. It has ``limits``, and no
        ``run_id``, ``release_sha256`` or ``state``. A row of ``rule_fault`` is
        about a workflow too, with ``rule_faults`` instead: a D&R rule matched,
        and what it handed over does not fit the workflow, in the same time. No
        run began. The rule or the input schema has to change. ``at_ms`` is
        when the first of these starts came, and ``last_ms`` in ``rule_faults``
        when the last one of a reason did. Organizations without
        the permission are left out, and the first page says how many: with
        ``asked`` 0 an empty list says nothing about any organization.

        The ``reason`` of an organization in ``unknown`` says what its missing
        rows and numbers mean. SITE_UNAVAILABLE: its region gave no
        answer that could be used, so ask again. NOT_SUPPORTED: its region cannot answer this yet. It may
        have runs that need a person, and nobody read them. ORG_NOT_IN_REGION:
        its region does not have it. NOT_OPEN: Workflows is not open in its
        region, so nothing is missing.

        ``order`` and ``by_workflow`` put the most urgent rows first. A region
        reads a bounded number of runs for such a list. The organizations that
        have more are in ``incomplete``: their rows are right, but others may
        be missing, also one that belongs at the top. The same holds for the
        kinds ``waiting_for_sandbox``, ``start_limit`` and ``rule_fault``. Add
        up ``incomplete`` over all pages, as ``unknown``.

        Args:
            kinds: Only these of failed, waiting, unclear,
                waiting_for_sandbox, start_limit and rule_fault. By default the
                first three. A region with an older service refuses a kind that it
                does not know, and its organizations are then in unknown.
            workflow: Only this workflow name.
            since_ms: Runs that failed since this time, by default in the last
                24 hours. A run is kept for 30 days after its end. What waits
                or is unclear is listed however old it is.
            group_id: Add the members of this organization group.
            oids: Explicit organization IDs, at most 10000. Without group_id
                and oids, every organization that the caller can read.
            cursor: Previous page's opaque cursor, sent with the same
                arguments. Leave since_ms out when the first page had none: the
                cursor keeps its time.
            limit: Rows per page, up to 500.
            order: ``newest``, or ``ends_first`` for the wait that ends first,
                only with kinds ["waiting"]. When the wait of a run ends
                between two pages, the run can come again with the end of its
                next wait: the later row is the right one. Or ``longest_wait``
                for the run that has waited longest at the top, only with kinds
                ["waiting_for_sandbox"].
            by_workflow: One row for each organization and workflow, its
                newest failed run, only with kinds ["failed"]. ``runs`` says
                how many failed since since_ms, up to 100, and
                ``runs_at_least`` that there may be more. The ``totals`` of
                the first page then have ``workflows``, the number of rows of
                the whole list, and ``workflows_at_least``.
            count_kinds: The kinds whose numbers the first page has, whatever
                ``kinds`` is. By default failed, waiting and unclear, and
                none with an empty list. Counting takes the regions time, so leave out what you
                do not show. It needs a service that knows it.

        Returns:
            dict: ``items``, ``unknown``, ``since_ms``, ``as_of_ms`` and a
                ``cursor`` when more may follow, even after an empty page. The
                first page also has ``totals`` and ``orgs`` with the numbers of
                each organization. A kind without a number was not counted:
                that is not 0. ``at_least`` says that there are more than were
                counted. And it has ``asked``, how many
                organizations the list is about, also those in ``unknown``,
                ``not_allowed``, those without the permission, at most 1000,
                and ``not_allowed_count``, the number of all of them. An older
                service has none of the three, so it cannot tell. Members of
                the group that you cannot access at all are not mentioned.

        Raises:
            ValueError: Invalid filter.
            WorkflowsError: Access refused or invalid response.
        """
        body = _selection(group_id, oids)
        if kinds is not None:
            _require(
                0 < len(kinds) == len(set(kinds)) and set(kinds) <= set(ATTENTION_KINDS),
                "kinds are failed, waiting, unclear, waiting_for_sandbox, start_limit and rule_fault, each at most once",
            )
            body["kinds"] = list(kinds)
        if workflow is not None:
            validate("id", workflow)
            body["workflow"] = workflow
        if since_ms is not None:
            _require(type(since_ms) is int and since_ms > 0, "since_ms is a time in milliseconds since 1970")
            body["since_ms"] = since_ms
        if cursor is not None:
            _text(cursor, 4096)
            body["cursor"] = cursor
        if limit is not None:
            _require(type(limit) is int and 1 <= limit <= 500, "limit is 1-500")
            body["limit"] = limit
        _require(order in ("newest", "ends_first", "longest_wait"), "order is newest, ends_first or longest_wait")
        ends_first, longest = order == "ends_first", order == "longest_wait"
        _require(
            not longest or body.get("kinds") == ["waiting_for_sandbox"],
            'order longest_wait needs kinds ["waiting_for_sandbox"]',
        )
        _require(not ends_first or body.get("kinds") == ["waiting"], 'order ends_first needs kinds ["waiting"]')
        _require(not by_workflow or body.get("kinds") == ["failed"], 'by_workflow needs kinds ["failed"]')
        # An older service refuses a field that it does not know, so a plain list has neither.
        if count_kinds is not None:
            _require(
                len(count_kinds) == len(set(count_kinds)) and set(count_kinds) <= set(ATTENTION_KINDS),
                "count_kinds are failed, waiting, unclear, waiting_for_sandbox, start_limit and rule_fault, each at most once",
            )
            body["count_kinds"] = list(count_kinds)
        if ends_first or longest:
            body["order"] = order
        if by_workflow:
            body["by_workflow"] = True
        out = _request(
            self._fleet_client(), "fleet_attention", "POST", "workflows-fleet/attention", canonical(body),
            mutation=False, limit=8 << 20,
        )
        try:
            _require(isinstance(out, dict) and isinstance(out.get("items"), list) and isinstance(out.get("unknown"), list))
            _require(len(out["items"]) <= (limit or 500))
            wanted = [k for k in ATTENTION_KINDS if k in (kinds or ATTENTION_DEFAULT)]
            previous, groups = None, set()
            for row in out["items"]:
                _named(row, "AttentionItem")
                _require(row["kind"] in wanted and (workflow is None or row["workflow"] == workflow))
                if (why := _WHY.get(row["kind"])) is not None:
                    # The row has no run. In the order, the hash of the workflow's name stands for it.
                    _require(row[why] and not {"run_id", "release_sha256", "state"} & row.keys())
                    last = sha256(row["workflow"].encode()).hexdigest()
                else:
                    _require(row["release_sha256"] and row["state"])
                    last = row["run_id"]
                at = row["expires_at_ms"] if ends_first else row["at_ms"] if longest else -row["at_ms"]
                position = (wanted.index(row["kind"]), at, row["oid"], last)
                if by_workflow:
                    _require(row["runs"] > 0 and (row["oid"], row["workflow"]) not in groups)
                    groups.add((row["oid"], row["workflow"]))
                _require(previous is None or previous < position)
                previous = position
            for row in out["unknown"]:
                _require(isinstance(row, dict) and _code(row.get("reason")) and _oid(row.get("oid")))
            counted = ATTENTION_DEFAULT if count_kinds is None else count_kinds
            for row in out.get("orgs", []):
                _named(row, "AttentionCounts")
                _require(all(kind in row for kind in counted))
            for row in out.get("incomplete", []):
                _require(isinstance(row, dict) and isinstance(row.get("name", ""), str) and _oid(row.get("oid")))
            _reached(out, oids, group_id, out["items"], out["unknown"], out.get("orgs", ()), out.get("incomplete", ()))
            _require(all(type(out[k]) is int for k in ("since_ms", "as_of_ms")))
            if cursor is None:
                totals = out["totals"] if counted else out.get("totals", {"at_least": False})
                _require(all(type(totals[k]) is int for k in counted))
                _require(all(type(totals.get(k, 0)) is int for k in (*ATTENTION_KINDS, "workflows")))
                _require(type(totals["at_least"]) is bool)
            following = _cursor(out, cursor)
        except (KeyError, TypeError, ValueError):
            raise WorkflowsError("invalid_response") from None
        page = {k: v for k, v in out.items() if k != "cursor"}
        return page if following is None else {**page, "cursor": following}

    def fleet_attention_pages(self, *, max_pages: int = 1000, **query: Any) -> Iterator[dict[str, Any]]:
        """Follow the cursor of fleet_attention to the last page, with workflow.run.get in each organization.

        When the region of an organization does not answer, the page is asked
        for again after 1, 2 and 4 seconds, because the next one starts after
        the rows that it may still have. An organization that stays silent is
        in ``unknown`` of that page, and can answer on the next: add up
        ``unknown`` over all pages before you call the list complete, and
        ``incomplete`` as well.

        Args:
            max_pages: The most pages to yield.
            **query: The arguments of fleet_attention.

        Yields:
            dict: One page of fleet_attention.

        Raises:
            ValueError: Invalid filter.
            WorkflowsError: ``page_limit_reached`` or a failed request. The
                last page's cursor resumes the walk.
        """
        yield from _followed(self.fleet_attention, query, max_pages)

    def fleet_stop(
        self,
        stop_id: str,
        reason: str,
        *,
        package_sha256: str | None = None,
        workflow: str | None = None,
        everything: bool = False,
        group_id: str | None = None,
        oids: list[str] | None = None,
        dry_run: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Stop a package, a workflow or everything in many organizations, with workflow.revoke in each.

        A stop ends the open runs and refuses new ones until fleet_lift. It
        takes nothing back: what the workflow already did stays done, and hosts
        that it isolated stay isolated until someone reconnects them.
        fleet_stop_changes lists that, before the stop and after it.

        Each organization is one step of its own: read every result.
        ``unknown`` means that nobody knows, also with a reason that is not
        named here, and so does a result that is not named below. Send the
        same call with the same stop_id again: nothing is done twice. With one
        of these reasons nothing was done there. With CAPACITY_BUSY and
        REGION_PAUSED the same call works later. With the others it does not
        help: NOT_SUPPORTED (the region cannot do this yet,
        and what runs there goes on), NOT_OPEN (Workflows is not open there),
        KEY_REUSED (the stop_id belongs to a stop of something else),
        LIMIT_REACHED (too many stops are in force there) and ORG_NOT_IN_REGION.

        Args:
            stop_id: A UUID that you choose for a new stop.
            reason: Why. Everybody who can see the status of the workflow sees it.
            package_sha256: Stop every workflow made from this package.
            workflow: Stop all versions of this workflow.
            everything: Stop every workflow.
            group_id: The members of this organization group. One that joins the
                group later is not covered.
            oids: Explicit organization IDs, at most 10000.
            dry_run: Change nothing. Each result is what it would be, and
                ``runs`` is how many runs would end.
            cursor: Previous page's opaque cursor, sent with the same arguments.
                Nothing was done yet in the organizations that follow it.
            limit: Organizations per call, up to 2048.

        Returns:
            dict: ``stop_id``, ``results`` with one entry for each organization
                (``stopped``, ``already_stopped``, ``lifted``, ``not_allowed``
                or ``unknown``) and a ``cursor`` when more organizations
                follow. ``already_stopped`` can be an earlier stop: ``stop``
                says which one holds, and only its ID lifts it. ``lifted``
                means that this stop_id was used and lifted before: take a new
                one.

        Raises:
            ValueError: Invalid or missing selection.
            WorkflowsError: Request refused. After ``outcome_unknown`` send the
                same call again.
        """
        body = {"action": "stop", **_target(package_sha256, workflow, everything)}
        return self._stops(body, stop_id, reason, group_id, oids, dry_run, cursor, limit)

    def fleet_lift(
        self,
        stop_id: str,
        reason: str,
        *,
        group_id: str | None = None,
        oids: list[str] | None = None,
        dry_run: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Lift one stop in many organizations, with workflow.revoke in each.

        New runs start at once, on the same release. Runs that the stop ended
        do not come back. No other stop is lifted.

        Args:
            stop_id: The stop to lift.
            reason: Why.
            group_id: The members of this organization group.
            oids: Explicit organization IDs, at most 10000.
            dry_run: Change nothing. Each result is what it would be.
            cursor: Previous page's opaque cursor, sent with the same arguments.
            limit: Organizations per call, up to 2048.

        Returns:
            dict: ``stop_id``, ``results`` with one entry for each organization
                (``lifted``, ``not_stopped``, ``other_stop`` when another stop
                still holds, ``not_allowed`` or ``unknown``) and a ``cursor``
                when more organizations follow.

        Raises:
            ValueError: Invalid or missing selection.
            WorkflowsError: Request refused. After ``outcome_unknown`` send the
                same call again.
        """
        return self._stops({"action": "lift"}, stop_id, reason, group_id, oids, dry_run, cursor, limit)

    def _stops(self, body, stop_id, reason, group_id, oids, dry_run, cursor, limit):
        this, other = ("stop", "lift") if body["action"] == "stop" else ("lift", "stop")
        return self._each_result(
            "fleet_stop", "workflows-fleet/stops", "FleetStopResult", "stop_id", stop_id, body, reason, group_id, oids,
            dry_run, cursor, limit, other=set(RESULTS[other]) - set(RESULTS[this]),
        )

    def _each_result(
        self, operation, path, model, key, value, body, reason, group_id, oids, dry_run, cursor, limit, other=(),
    ):
        """Send a change to many organizations, under an ID (key, value) that makes it safe to send again

        other has the results that only the opposite change can have. They are no answer to this one.
        """
        validate("oid", value)
        try:
            validate("stop_reason", reason)
            _text(reason, 1000)
        except ValueError:
            raise ValueError("the reason is one line of 1 to 1000 bytes") from None
        _require(group_id is not None or oids is not None, "name the organizations: group_id, oids or both")
        body = {**body, key: value, "reason": reason, **_selection(group_id, oids)}
        if dry_run:
            body["dry_run"] = True
        if cursor is not None:
            _text(cursor, 4096)
            body["cursor"] = cursor
        if limit is not None:
            _require(type(limit) is int and 1 <= limit <= 2048, "limit is 1-2048")
            body["limit"] = limit
        out = _request(
            self._fleet_client(), operation, "POST", path, canonical(body), mutation=not dry_run, limit=8 << 20,
        )
        try:
            _require(isinstance(out, dict) and out.get(key) == value and isinstance(out.get("results"), list))
            answered = [_named(row, model)["oid"] for row in out["results"]]
            _require(all(row["result"] not in other for row in out["results"]))
            _require(all(a < b for a, b in zip(answered, answered[1:])) and len(answered) <= (limit or 2048))
            following = _cursor(out, cursor)
            if oids is not None:
                # Every organization that was named has a result. One that is missing would look as if it was done.
                _require(bool(answered))
                first, last = "" if cursor is None else answered[0], answered[-1] if following else "~"
                _require({oid for oid in oids if first <= oid <= last}.issubset(answered))
                if group_id is None:
                    _require(set(answered).issubset(oids) and (cursor is None or min(oids) < answered[0]))
                    _require(following is None or answered[-1] < max(oids))
        except (KeyError, TypeError, ValueError):
            raise WorkflowsError("invalid_response" if dry_run else "outcome_unknown") from None
        page = {k: v for k, v in out.items() if k != "cursor"}
        return page if following is None else {**page, "cursor": following}

    def fleet_stop_changes(
        self,
        *,
        stop_id: str | None = None,
        package_sha256: str | None = None,
        workflow: str | None = None,
        everything: bool = False,
        group_id: str | None = None,
        oids: list[str] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List what a stop leaves behind in many organizations, with workflow.run.get in each.

        A stop takes nothing back. With stop_id this is what the runs changed
        that the stop ended, also after its lift. With a target it is what the
        open runs changed so far that such a stop would end now. The hosts that
        stay isolated until someone reconnects them come first, over all
        organizations, then every other change.

        Hosts can also be isolated in the organizations in ``not_allowed``, and
        in those in ``unknown`` with another ``reason`` than NOT_OPEN, which
        means that Workflows is not open there.

        Args:
            stop_id: A stop that was made. Give this or a target.
            package_sha256: As for a stop of this package.
            workflow: As for a stop of this workflow.
            everything: As for a stop of every workflow.
            group_id: The members of this organization group.
            oids: Explicit organization IDs, at most 10000.
            cursor: Previous page's opaque cursor, sent with the same arguments.
            limit: Rows per page, up to 500.

        Returns:
            dict: ``items`` with ``oid``, ``top_run_id`` (the run to open) and
                ``change``, ``unknown`` and a ``cursor`` when more may follow,
                even after an empty page. The first page also has ``totals``,
                ``orgs`` with the numbers of each organization, and
                ``asked``, ``not_allowed`` and ``not_allowed_count`` as in
                fleet_attention: ``not_allowed`` ends at 1000. An older service
                has only ``not_allowed``, with all of them. ``at_least`` says
                that there are more than were counted, and ``ending`` that the
                stop is still ending runs: ask again. ``unclear`` of an
                organization is how many of its ``changes`` are actions of which
                nobody knows whether they were done. Without workflow.approve
                in an organization its changes have ``targets_withheld``.

        Raises:
            ValueError: Invalid or missing selection.
            WorkflowsError: Access refused or invalid response.
        """
        if stop_id is not None:
            validate("oid", stop_id)
            _require(
                package_sha256 is None and workflow is None and not everything,
                "give stop_id for a stop that was made, or what to stop, not both",
            )
            body = {"stop_id": stop_id}
        else:
            body = _target(package_sha256, workflow, everything)
        _require(group_id is not None or oids is not None, "name the organizations: group_id, oids or both")
        body.update(_selection(group_id, oids))
        if cursor is not None:
            _text(cursor, 4096)
            body["cursor"] = cursor
        if limit is not None:
            _require(type(limit) is int and 1 <= limit <= 500, "limit is 1-500")
            body["limit"] = limit
        out = _request(
            self._fleet_client(), "fleet_stop_changes", "POST", "workflows-fleet/stop-changes", canonical(body),
            mutation=False, limit=8 << 20,
        )
        try:
            _require(isinstance(out, dict) and isinstance(out.get("items"), list) and isinstance(out.get("unknown"), list))
            _require(len(out["items"]) <= (limit or 500))
            previous = None
            for row in out["items"]:
                _require(isinstance(row, dict) and isinstance(row.get("name", ""), str))
                validate("hash", row["top_run_id"])
                project("RunChange", row["change"])
                position = (not row["change"].get("host_isolated", False), _oid(row["oid"]))
                _require(previous is None or previous <= position)
                previous = position
            for row in out["unknown"]:
                _require(isinstance(row, dict) and _code(row.get("reason")) and _oid(row.get("oid")))
            for row in out.get("orgs", []):
                _named(row, "StopChangeCounts")
            _reached(out, oids, group_id, out["items"], out["unknown"], out.get("orgs", ()))
            if cursor is None:
                _require("orgs" in out and "not_allowed" in out)
                _require(all(type(out["totals"][k]) is int for k in ("runs", "hosts_isolated", "changes")))
                _require(all(type(out["totals"][k]) is bool for k in ("at_least", "ending")))
            following = _cursor(out, cursor)
        except (KeyError, TypeError, ValueError):
            raise WorkflowsError("invalid_response") from None
        page = {k: v for k, v in out.items() if k != "cursor"}
        return page if following is None else {**page, "cursor": following}

    def fleet_stop_changes_pages(self, *, max_pages: int = 1000, **query: Any) -> Iterator[dict[str, Any]]:
        """Follow the cursor of fleet_stop_changes to the last page, with workflow.run.get in each organization.

        A page is asked for again when the region of an organization does not
        answer, as in fleet_attention_pages. Add up ``unknown`` over all pages
        before you call the list complete.

        All pages show the moment of the first, for less than an hour. After
        that the cursor is refused as ``invalid`` with field ``cursor``. Start
        again without it, and drop the rows you have: they are from another
        moment.

        Args:
            max_pages: The most pages to yield.
            **query: The arguments of fleet_stop_changes.

        Yields:
            dict: One page of fleet_stop_changes.

        Raises:
            ValueError: Invalid or missing selection.
            WorkflowsError: ``page_limit_reached`` or a failed request. The
                last page's cursor resumes the walk.
        """
        yield from _followed(self.fleet_stop_changes, query, max_pages)

    def fleet_stop_status(
        self,
        *,
        stop_id: str,
        group_id: str | None = None,
        oids: list[str] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Say where one stop holds or was lifted, what it stops, and who made and lifted it, with workflow_policy.get in each organization.

        Without group_id and oids it is about every organization that the caller
        can access. Only those that have the stop are listed. An organization in
        ``unknown`` or ``not_allowed`` may have it too.

        Args:
            stop_id: The stop, as fleet_stop took it.
            group_id: The members of this organization group.
            oids: Explicit organization IDs, at most 10000.
            cursor: Previous page's opaque cursor, sent with the same arguments.
            limit: Organizations per page, up to 2048.

        Returns:
            dict: ``items`` by organization ID, with ``oid``, ``state``
                (``stopped`` or ``lifted``), ``stop``, ``lifted`` when it was
                lifted, and ``ending`` while it is still ending runs. The
                ``stop_id`` of ``stop`` is another one than you asked for where
                an earlier stop of the same target held already: only that ID
                lifts it. ``by`` and ``reason`` are absent from 30 days after
                the lift on. ``not_stopped`` is how many organizations of the page
                were asked and do not have the stop: a lift is known for at least
                400 days, and after that its organization can be counted here.
                Then ``unknown``, and a ``cursor`` when more follow, even after an
                empty page. The first page also has ``asked``, ``not_allowed``
                and ``not_allowed_count`` as in fleet_attention. Over all pages
                the items, ``not_stopped`` and ``unknown`` add up to ``asked``.
                When they do not, the organizations changed meanwhile: ask again.

        Raises:
            ValueError: Invalid selection.
            WorkflowsError: Access refused or invalid response. A service from
                before this call answers with the status 404.
        """
        validate("oid", stop_id)
        body: dict[str, Any] = {"stop_id": stop_id, **_selection(group_id, oids)}
        if cursor is not None:
            _text(cursor, 4096)
            body["cursor"] = cursor
        if limit is not None:
            _require(type(limit) is int and 1 <= limit <= 2048, "limit is 1-2048")
            body["limit"] = limit
        out = _request(
            self._fleet_client(), "fleet_stop_status", "POST", "workflows-fleet/stops/status", canonical(body),
            mutation=False, limit=8 << 20,
        )
        try:
            _require(isinstance(out, dict) and isinstance(out.get("items"), list) and isinstance(out.get("unknown"), list))
            _require(len(out["items"]) <= (limit or 2048))
            _require(type(out.get("not_stopped")) is int and out["not_stopped"] >= 0)
            previous = ""
            for row in out["items"]:
                _named(row, "StopStatus")
                _require(row["state"] in ("stopped", "lifted") and "stop" in row)
                _require((row["state"] == "lifted") == ("lifted" in row) and previous < row["oid"])
                previous = row["oid"]
            for row in out["unknown"]:
                _require(isinstance(row, dict) and _code(row.get("reason")) and _oid(row.get("oid")))
            _reached(out, oids, group_id, out["items"], out["unknown"], first=cursor is None)
            count = _stop_count(out)
            _require(len({row["oid"] for row in (*out["items"], *out["unknown"])}) + out["not_stopped"] == count <= (limit or 2048))
            following = _cursor(out, cursor)
            if cursor is None:
                _require(count <= out["asked"] if following else count == out["asked"])
        except (KeyError, TypeError, ValueError):
            raise WorkflowsError("invalid_response") from None
        page = {k: v for k, v in out.items() if k != "cursor"}
        return page if following is None else {**page, "cursor": following}

    def fleet_stop_status_pages(self, *, max_pages: int = 1000, **query: Any) -> Iterator[dict[str, Any]]:
        """Follow the cursor of fleet_stop_status to the last page, with workflow_policy.get in each organization.

        A page is asked for again when the region of an organization does not
        answer, as in fleet_attention_pages. Add up ``not_stopped`` and
        ``unknown`` over all pages. The walk fails at its end when the pages
        are not about as many organizations as the first one says, or have
        one twice.

        Args:
            max_pages: The most pages to yield.
            **query: The arguments of fleet_stop_status.

        Yields:
            dict: One page of fleet_stop_status.

        Raises:
            ValueError: Invalid selection.
            WorkflowsError: ``page_limit_reached`` or a failed request. The
                last page's cursor resumes the walk. ``selection_changed``
                after the last page: organizations joined or left between two
                pages, so one may be missing. Start again.
        """
        whole = query.get("cursor") is None
        asked, count, total, twice = 0, 0, 0, False
        had: set[str] = set()
        for page in _followed(self.fleet_stop_status, query, max_pages):
            asked, count = page.get("asked", asked), count + _stop_count(page)
            total += page.get("asked", 0) + page.get("not_allowed_count", 0)
            # One that comes a second time, or was refused before, takes the place of one that is missing.
            named = {row["oid"] for row in (*page["items"], *page["unknown"])}
            twice = twice or not had.isdisjoint(named)
            had |= named.union(page.get("not_allowed", ()))
            yield page
        # A walk that goes on from a cursor does not know how many were asked. In a whole one, those that were named or
        # have a row are never more than were asked or refused.
        if twice or whole and (count != asked or len(had.union(query.get("oids") or ())) > total):
            raise WorkflowsError("selection_changed")

    def fleet_held_actions(
        self,
        *,
        workflow: str | None = None,
        group_id: str | None = None,
        oids: list[str] | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """List the actions that wait since the service was restored from a backup, with workflow.run.get in each organization.

        Most writes of a run from before a restore wait, because they may have
        been done already in the time that the backup does not have. Each waits
        until somebody sends or drops it, with fleet_decide_held or
        decide_held_action, at most until its ``restore_hold.ends_ms``. The
        actions that would reconnect an isolated host come first, over all
        organizations: the host stays isolated meanwhile.

        An empty list does not say that nothing happened in that time, or that
        nothing goes out again. A run whose time was over at the restore ended
        without anything here, and its last action may have gone out. These go
        out without a decision: ``cases.create@2`` and ``cases.note@2``, which
        Cases takes once, a write whose approval was given after the restore,
        what a run undoes of its own changes, and an ``http.send@1`` that was
        being checked, on a connection with ``idempotency_header``.

        Every page shows what waits now: what was decided since the first page
        is not on the next one.

        Args:
            workflow: Only the runs of this workflow and those below them.
            group_id: The members of this organization group.
            oids: Explicit organization IDs, at most 10000. Without group_id
                and oids, every organization that the caller can read.
            cursor: Previous page's opaque cursor, sent with the same arguments.
            limit: Rows per page, up to 500.

        Returns:
            dict: ``items``, ``unknown`` and a ``cursor`` when more may follow,
                even after an empty page. The ``workflow`` of an item is that of
                ``top_run_id``, the run to open. ``job_revision`` is the
                expected_revision of decide_held_action. The first page also
                has ``totals``, ``orgs`` with the numbers of each organization
                that has some and the ``restored`` times of its region, and
                ``asked``, ``not_allowed`` and ``not_allowed_count`` as in
                fleet_attention. ``at_least`` says that there are more than were
                counted. Without workflow.approve in an organization its rows
                have ``targets_withheld``. ``unknown`` is as in
                fleet_stop_changes: hosts can be isolated there too.

        Raises:
            ValueError: Invalid filter.
            WorkflowsError: Access refused or invalid response.
        """
        body = _selection(group_id, oids)
        if workflow is not None:
            validate("id", workflow)
            body["workflow"] = workflow
        if cursor is not None:
            _text(cursor, 4096)
            body["cursor"] = cursor
        if limit is not None:
            _require(type(limit) is int and 1 <= limit <= 500, "limit is 1-500")
            body["limit"] = limit
        out = _request(
            self._fleet_client(), "fleet_held_actions", "POST", "workflows-fleet/held-actions", canonical(body),
            mutation=False, limit=8 << 20,
        )
        try:
            _require(isinstance(out, dict) and isinstance(out.get("items"), list) and isinstance(out.get("unknown"), list))
            _require(len(out["items"]) <= (limit or 500))
            previous = None
            for row in out["items"]:
                _named(row, "HeldAction")
                _require(workflow is None or row["workflow"] == workflow)
                position = (not row["host_isolated"], row["oid"])
                _require(previous is None or previous <= position)
                previous = position
            for row in out["unknown"]:
                _require(isinstance(row, dict) and _code(row.get("reason")) and _oid(row.get("oid")))
            numbers = ("actions", "hosts_isolated", "asks_approval")
            for row in out.get("orgs", []):
                _named(row, "HeldActionCounts")
                if "restored" in row:
                    project("Restored", row["restored"])
            _reached(out, oids, group_id, out["items"], out["unknown"], out.get("orgs", ()), first=cursor is None)
            if cursor is None:
                totals, orgs = out["totals"], out["orgs"]
                _require(all(type(totals[k]) is int and totals[k] == sum(row[k] for row in orgs) for k in numbers))
                _require(totals["at_least"] is any(row.get("at_least", False) for row in orgs))
                _require(len({row["oid"] for row in orgs}) == len(orgs))
            following = _cursor(out, cursor)
        except (KeyError, TypeError, ValueError):
            raise WorkflowsError("invalid_response") from None
        page = {k: v for k, v in out.items() if k != "cursor"}
        return page if following is None else {**page, "cursor": following}

    def fleet_held_actions_pages(self, *, max_pages: int = 1000, **query: Any) -> Iterator[dict[str, Any]]:
        """Follow the cursor of fleet_held_actions to the last page, with workflow.run.get in each organization.

        A page is asked for again when the region of an organization does not
        answer, as in fleet_attention_pages. Add up ``unknown`` over all pages
        before you call the list complete.

        Args:
            max_pages: The most pages to yield.
            **query: The arguments of fleet_held_actions.

        Yields:
            dict: One page of fleet_held_actions.

        Raises:
            ValueError: Invalid filter.
            WorkflowsError: ``page_limit_reached`` or a failed request. The
                last page's cursor resumes the walk. ``selection_changed``
                after the last page: a page is about an organization that the
                first one did not count or named as refused. Start again.
        """
        asked, refused, answered = None, set(), set()
        for page in _followed(self.fleet_held_actions, query, max_pages):
            asked = page.get("asked", asked)
            refused.update(page.get("not_allowed", ()))
            answered.update(row["oid"] for key in ("items", "unknown", "orgs") for row in page.get(key, ()))
            yield page
        if not answered.isdisjoint(refused) or asked is not None and len(answered) > asked:
            raise WorkflowsError("selection_changed")

    def fleet_decide_held(
        self,
        decision_id: str,
        decision: str,
        reason: str,
        *,
        workflow: str | None = None,
        everything: bool = False,
        group_id: str | None = None,
        oids: list[str] | None = None,
        dry_run: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Send or drop what waits since a restore in many organizations, with workflow.run.get and workflow.approve in each.

        ``send`` lets the actions go out. Each of them may happen a second time:
        it may have been done after the backup was made. Look at the list of
        fleet_held_actions before. An action asks for its approval again when
        that has expired, when you could not decide it, or when the policy lists
        approvers. ``drop`` ends the steps without sending. Whether their
        actions happened before the restore stays unknown, and a host that such
        a step would have reconnected stays isolated until somebody reconnects
        it. Both also count for what the same runs would do later.

        A ``drop`` is final for every held action that it covers. A later
        ``send`` is only about what is held after the drop, and a ``send`` of
        everything leaves out a workflow that was dropped by its name, until a
        ``send`` names that workflow.

        Each organization is one step of its own: read every result.
        ``unknown`` means that nobody knows, also with a reason that is not
        named here, and so does a result that is not named below. Send the
        same call with the same decision_id again: nothing is done twice. With
        one of these reasons nothing was done there. With CAPACITY_BUSY and
        REGION_PAUSED the same call works later. With the others it does not
        help: NOT_SUPPORTED, NOT_OPEN, LIMIT_REACHED (too many decisions are in
        force there, or nobody can read them: then only a ``drop`` works, of
        everything or of one action), ORG_NOT_IN_REGION and KEY_REUSED
        (the ID belongs to a decision about something else, or to one from
        before another restore, so choose a new one. Or nobody can read what it
        was for, and that decision may be in force: look at what is still held
        first).

        An action that was sent can still be refused by its service. Its outcome
        is unclear then, because it may have been done before the restore. A
        later ``drop`` also ends steps that an earlier ``send`` let go, or that
        somebody approved after the restore, and whose action did not go out
        yet. The numbers do not have these. A request that is on its way is not
        taken back.

        Args:
            decision_id: A UUID that you choose for a new decision.
            decision: ``send`` or ``drop``.
            reason: Why. It is in the audit log of each organization.
            workflow: The runs of this workflow and those below them.
            everything: The runs of every workflow.
            group_id: The members of this organization group.
            oids: Explicit organization IDs, at most 10000.
            dry_run: Change nothing. Each result is what it would be.
            cursor: Previous page's opaque cursor, sent with the same arguments.
                Nothing was done yet in the organizations that follow it.
            limit: Organizations per call, up to 2048.

        Returns:
            dict: ``decision_id``, ``results`` with one entry for each
                organization (``decided``, ``already_decided`` by an earlier
                call with this ID, ``not_restored`` where nothing waits because
                there was no restore, ``not_allowed`` or ``unknown``) and a
                ``cursor`` when more organizations follow. ``actions`` is how
                many waited, and ``hosts_isolated`` how many of those would
                reconnect a host. ``asks_approval`` is how many ask for their
                approval again because it has expired: others can ask as well,
                so it is a lower bound. ``already_dropped`` is how many more a
                ``send`` leaves out, because an earlier ``drop`` covers them. It
                comes with ``decided`` only, and when it is missing nobody
                counted them: that is not 0. ``at_least`` says that the numbers
                can be higher. ``audit_missing`` says that the audit log of the
                organization may not have the entry about this decision: the
                same call writes what is missing. It says nothing about the
                decision itself: that is ``result``.

        Raises:
            ValueError: Invalid or missing selection.
            WorkflowsError: Request refused. After ``outcome_unknown`` send the
                same call again.
        """
        _require(decision in ("send", "drop"), "decision is send or drop")
        _require((workflow is not None) != bool(everything), "say which actions: one of workflow or everything")
        body = {"decision": decision, **_target(None, workflow, everything)}
        return self._each_result(
            "fleet_decide_held", "workflows-fleet/held-actions/decide", "HeldDecisionResult", "decision_id", decision_id,
            body, reason, group_id, oids, dry_run, cursor, limit,
        )

    def group_orgs(self, group_id: str) -> dict[str, str]:
        """Read the organizations of a group, as a member or owner of the group.

        Args:
            group_id: Organization group ID.

        Returns:
            dict: The name of each organization by its ID.

        Raises:
            WorkflowsError: Access refused or invalid response.
        """
        out = _request(
            self._fleet_client(), "group", "GET", f"groups/{_oid(group_id)}", None, mutation=False, limit=8 << 20
        )
        try:
            return {_oid(org["org_id"]): str(org.get("org_name", "")) for org in out["group"]["orgs"] or []}
        except (AttributeError, KeyError, TypeError, ValueError):
            raise WorkflowsError("invalid_response") from None

    def accessible_orgs(self) -> dict[str, str]:
        """Read every organization that you can access, complete or not at all.

        It needs a login or a user API key. Organizations that are being
        deleted or are not active are not in it.

        Returns:
            dict: The name of each organization by its ID.

        Raises:
            ValueError: The credentials are for one organization.
            WorkflowsError: Request refused, or the list could not be read to
                its end. No part of a list is ever returned.
        """
        client = self._fleet_client()
        inner = self._org.client
        _require(
            inner._given_jwt is not None or inner._oauth_creds is not None or inner._uid is not None,
            "an API key of an organization works in that organization only: use a user API key or log in",
        )
        # Pages are cut from a list that can change in between: then their number is not that of the last page.
        for _ in range(3):
            found: dict[str, str] = {}
            while True:
                query = urlencode({"fields": "oid,name", "limit": 500, "offset": len(found)})
                out = _request(client, "orgs", "GET", f"user/orgs?{query}", None, mutation=False, limit=8 << 20)
                try:
                    page = {_oid(row["oid"]): str(row.get("name") or "") for row in out["orgs"] or []}
                    total = out["filtered_total"] if "filtered_total" in out else out["total"]
                    _require(type(total) is int and total >= 0)
                except (AttributeError, KeyError, TypeError, ValueError):
                    raise WorkflowsError("invalid_response") from None
                more = page.keys() - found.keys()
                found.update(page)
                if len(found) >= total or not more:
                    break
            if len(found) == total:
                return dict(sorted(found.items()))
        raise WorkflowsError("unavailable")

    def for_org(self, oid: str) -> Any:
        """Use the same credentials for another organization.

        A user API key or a login works for every organization of the user, and
        a given JWT for those that it names. An organization API key works for
        its own organization only.

        Args:
            oid: Organization ID.

        Returns:
            Workflows: Bound to that organization.

        Raises:
            ValueError: The credentials are for one other organization.
        """
        if _oid(oid) == self._oid:
            return self
        client = self._org.client
        _require(
            client._given_jwt is not None or client._oauth_creds is not None or client._uid is not None,
            "an API key of an organization works in that organization only: use a user API key or log in",
        )
        return type(self)(Organization(_OrgAuth(client, oid)))

    def _secret_path(self, name):
        _text(name, 512)
        return f"hive/secret/{self.oid}/{quote(name, safe='')}"

    def secret_etag(self, name: str) -> str | None:
        """Read the etag of a Secret, with secret.get.mtd. The value is not read.

        Args:
            name: Name of the Secret.

        Returns:
            str | None: The etag, or None when there is no such Secret.

        Raises:
            WorkflowsError: Access refused or invalid response.
        """
        try:
            out = _request(
                self._org.client, "hive", "GET", self._secret_path(name) + "/mtd", None, mutation=False
            )
        except WorkflowsError as exc:
            if exc.error_code == "not_found":
                return None
            raise
        system = out.get("sys_mtd")
        etag = system.get("etag") if isinstance(system, dict) else None
        if not isinstance(etag, str) or not etag:
            raise WorkflowsError("invalid_response")
        return etag

    def set_secret(self, name: str, value: str, *, etag: str | None) -> None:
        """Write the value of a Secret, with secret.set. Its tags, comment and expiry stay.

        A workflow uses the new value from its next request on, without a new
        release.

        Args:
            name: Name of the Secret.
            value: New value. It is in no error.
            etag: Etag that secret_etag read, or None to create the Secret.

        Raises:
            ValueError: Empty value.
            WorkflowsError: ``conflict`` when the Secret changed since the etag
                was read, access refused or uncertain outcome.
        """
        _require(isinstance(value, str) and value != "", "the value of the secret is empty")
        fields = {"data": canonical({"secret": value}), "etag": _CREATE_ONLY if etag is None else etag}
        if etag is None:
            # A Secret that is created without this is turned off.
            fields["usr_mtd"] = canonical({"enabled": True})
        try:
            _request(
                self._org.client, "hive", "POST", self._secret_path(name) + "/data", urlencode(fields).encode(),
                mutation=True,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except WorkflowsError as exc:
            # Whatever the service said about the record stays out: it can quote what was sent.
            raise WorkflowsError(exc.error_code, exc.status_code, retryable=exc.retryable) from None

    def policies_above(self, workflow: str) -> list[dict[str, Any]]:
        """List the policy of a workflow and those of the workflows that start it, children first.

        This is the order in which to save them again after a shared record
        changed. Needs workflow.get and workflow_policy.get.

        Args:
            workflow: Workflow name.

        Returns:
            list: ``name``, ``etag``, ``write_version`` and ``enabled`` of each
                policy. Empty when the workflow has none.

        Raises:
            WorkflowsError: Access refused or invalid response.
        """
        validate("id", workflow)
        policies, sources = self._all_records("workflow_policy"), self._all_records("workflow")
        if workflow not in policies:
            return []

        def children(name):
            data = policies[name]["data"] or {}
            source = (sources.get(name) or {}).get("data") or {}
            packages = set(source.get("profiles", {}).get(data.get("profile"), {}).get("children", {}).values())
            return {n for n, p in policies.items() if n != name and (p["data"] or {}).get("package_sha256") in packages}

        below = {name: children(name) for name in policies}
        order, waiting = [workflow], {workflow}
        # Each round adds what starts something that is in the list.
        while True:
            more = {n for n, kids in below.items() if n not in waiting and kids & waiting}
            if not more:
                break
            waiting |= more
        rest = waiting - {workflow}
        while rest:
            ready = sorted(n for n in rest if not below[n] & rest)
            _require(bool(ready), "workflows that start each other")
            order += ready
            rest -= set(ready)
        return [
            {
                "name": name,
                "etag": policies[name]["sys_mtd"].get("etag"),
                "write_version": policies[name]["sys_mtd"].get("write_version"),
                "enabled": policies[name]["usr_mtd"].get("enabled") is True,
            }
            for name in order
        ]

    def _all_records(self, hive):
        records: dict[str, Any] = {}
        cursor = None
        for _ in range(1000):
            page = self.list_records(hive, cursor=cursor)
            records.update(page["records"])
            cursor = page.get("cursor")
            if not cursor:
                return records
        raise WorkflowsError("page_limit_reached")

    def save_policy_again(self, name: str, *, etag: str, expected_version: str) -> dict[str, Any]:
        """Write a policy back as it is, with workflow_policy.get and workflow_policy.set.

        That accepts what changed in the records that the policy uses, such as
        the host of a shared connection. Its content, tags and comment stay.

        Args:
            name: Workflow name.
            etag: Etag of the policy as it was read before.
            expected_version: Write version that was read with it.

        Returns:
            dict: Committed record identity, etag and write_version.

        Raises:
            WorkflowsError: ``conflict`` when the policy changed since it was
                read, write refused or uncertain outcome.
        """
        record = self.get_record("workflow_policy", name)
        if (record["sys_mtd"].get("etag"), record["sys_mtd"].get("write_version")) != (etag, expected_version):
            raise WorkflowsError("conflict", 409)
        return self._write("workflow_policy", name, record["data"], etag, expected_version)
