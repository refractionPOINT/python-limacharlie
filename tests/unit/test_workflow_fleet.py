"""What the `workflow fleet` commands do in many organizations. Offline only, with a small stand-in for the gateway."""

import csv
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, unquote, urlsplit

import click
import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import _workflow_fleet as fleet
from limacharlie.config import _reset_config_cache
from limacharlie.oauth_simple import SimpleOAuthManager
from limacharlie.paths import _reset_path_cache
from limacharlie.sdk import _workflow_http as http
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import Workflows, WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_workflow_wave2 import ID, OID, OLD, cli_sdk, sdk  # noqa: F401

GROUP = "00000000-0000-4000-8000-0000000000aa"
STOP = "00000000-0000-4000-8000-0000000000bb"
EARLIER = "00000000-0000-4000-8000-0000000000cc"
VALUE = "s3cret-Value"


def org(n):
    return f"00000000-0000-4000-8000-{n:012d}"


def refused(status, code, **more):
    return status, {"error_code": code, "retryable": False, **more}


def changed(n, operation="sensor.isolate@1", isolated=True, state="applied", **more):
    """A row of what a stop leaves behind in organization n"""
    sensor = {"target_sensor": {"sid": org(90 + n), "hostname": f"ws-{n}"}} if operation.startswith("sensor.") else {}
    return {
        "oid": org(n), "name": f"Tenant {n}", "top_run_id": ID,
        "change": {
            "change_id": "c1", "run_id": ID, "workflow": "contain", "at": {"step_id": "act", "path": [], "attempt": 1},
            "operation": operation, "state": state, "sent_ms": 1000, **sensor, **({"host_isolated": True} if isolated else {}),
            **more,
        },
    }


class Everyone(int):
    """The number of organizations of a page that is about all that were asked for"""


def reach(asked=Everyone(5), not_allowed=(), count=None):
    """What a first page says of the organizations that it is about"""
    return {
        "asked": asked, "not_allowed": [org(n) for n in not_allowed],
        "not_allowed_count": len(not_allowed) if count is None else count,
    }


def left(*items, later=False, unknown=(), not_allowed=(), ending=False, at_least=False, **more):
    """A page of what a stop leaves behind"""
    hosts = sum(row["change"].get("host_isolated", False) for row in items)
    totals = {"runs": len(items), "hosts_isolated": hosts, "changes": len(items)}
    first = {} if later else {
        "totals": {**totals, "at_least": at_least, "ending": ending},
        "orgs": [{
            "oid": items[0]["oid"], "name": "Tenant", **totals, "unclear": sum(row["change"]["state"] == "unclear" for row in items),
        }] if items else [],
        **reach(not_allowed=not_allowed),
    }
    return 200, {
        **first, "items": list(items), "unknown": [{"oid": org(n), "reason": reason} for n, reason in unknown], **more,
    }


class Gateway:
    """Organizations 1 to 5 of one group, behind the API calls that these commands make"""

    def __init__(self):
        self.orgs = {org(n): f"Tenant {n}" for n in range(1, 6)}
        self.denied, self.reasons, self.silent = set(), {}, {}
        self.stops, self.lifted, self.others = {}, set(), set()
        self.secrets, self.enabled = dict.fromkeys(self.orgs, "old"), {}
        self.policies = {}
        self.calls, self.failures, self.page = [], [], 2
        self.attention, self.left = [], []

    def __call__(self, url, verb, body, headers, *rest):
        path = urlsplit(url).path.removeprefix("/v1/")
        if path == "user/orgs":
            path += "?" + urlsplit(url).query
        form = {}
        if body:
            form = json.loads(body) if body[:1] == b"{" else {k: v[0] for k, v in parse_qs(body.decode()).items()}
        self.calls.append((verb, path, form))
        if self.failures and (failure := self.failures.pop(0)) is not None:
            if isinstance(failure, Exception):
                raise failure
            return failure[0], canonical(failure[1])
        status, answer = self.answer(path, form)
        if isinstance(answer.get("asked"), Everyone):
            named = len(form["oids"]) - answer["not_allowed_count"] if "oids" in form and "group_id" not in form else answer["asked"]
            answer = {**answer, "asked": int(named)}
        return status, canonical(answer)

    def answer(self, path, form):
        if path == "workflows-fleet/stops":
            return 200, self.stop(form)
        if path == "workflows-fleet/attention":
            return self.attention.pop(0)
        if path == "workflows-fleet/stop-changes":
            return self.left.pop(0) if self.left else left()
        if path == f"groups/{GROUP}":
            return 200, {"group": {"orgs": [{"org_id": oid, "org_name": name} for oid, name in self.orgs.items()]}}
        if path.startswith("user/orgs?"):
            return 200, self.mine(parse_qs(path.partition("?")[2]))
        _, hive, oid, *record = path.split("/")
        return (self.secret if hive == "secret" else self.policy)(hive, oid, [unquote(r) for r in record], form)

    def mine(self, query):
        """One page of the organizations that the user can access"""
        rows = [{"oid": oid, "name": name} for oid, name in self.orgs.items()]
        at = int(query["offset"][0])
        return {"orgs": rows[at:at + self.page] or None, "total": len(rows), "filtered_total": len(rows)}

    def _quiet(self, oid):
        self.silent[oid] = self.silent.get(oid, 0) - 1
        return self.silent[oid] >= 0

    def stop(self, form):
        named = sorted({*form.get("oids", ()), *(self.orgs if "group_id" in form else ())})
        after = form.get("cursor", "")
        page = [oid for oid in named if oid > after][:self.page]
        out = {"stop_id": form["stop_id"], "results": [self.stop_one(oid, form) for oid in page]}
        return {**out, "cursor": page[-1]} if page and page[-1] != named[-1] else out

    def stop_one(self, oid, form):
        row = {"oid": oid, **({"name": self.orgs[oid]} if oid in self.orgs else {})}
        if oid in self.denied:
            return {"oid": oid, "result": "not_allowed"}
        if reason := self.reasons.get(oid):
            return {**row, "result": "unknown", "reason": reason}
        if self._quiet(oid):
            return {**row, "result": "unknown", "reason": "SITE_UNAVAILABLE"}
        dry, held = form.get("dry_run"), self.stops.get(oid)
        if form["action"] == "lift":
            if held is None or held["stop_id"] != form["stop_id"]:
                return {**row, "result": "not_stopped"}
            if not dry:
                del self.stops[oid]
            return {**row, "result": "other_stop" if oid in self.others else "lifted"}
        if form["stop_id"] in self.lifted:
            return {**row, "result": "lifted"}
        if held is not None:
            return {**row, "result": "already_stopped", "stop": held}
        new = {"stop_id": form["stop_id"], "scope": "workflow", "by": "u1", "reason": form["reason"], "at_ms": 1000}
        if dry:
            return {**row, "result": "stopped", "runs": 3}
        self.stops[oid] = new
        return {**row, "result": "stopped", "stop": new}

    def secret(self, hive, oid, record, form):
        if oid in self.denied:
            return 401, {"error": "unauthorized: missing permission secret.get.mtd"}
        now = self.secrets.get(oid)
        if record[-1] == "mtd":
            if now is None:
                return 400, {"error": "lc_error_code:RECORD_NOT_FOUND"}
            return 200, {"sys_mtd": {"etag": f"etag-{now}"}, "usr_mtd": {}}
        if form["etag"] != ("create-only: the record must not exist" if now is None else f"etag-{now}"):
            return 400, {"error": "lc_error_code:ETAG_MISMATCH"}
        self.secrets[oid] = json.loads(form["data"])["secret"]
        self.enabled[oid] = json.loads(form.get("usr_mtd", "{}")).get("enabled")
        return 200, {"etag": "e2"}

    def policy(self, hive, oid, record, form):
        records = self.policies.get(oid, {}).get(hive, {})
        if not record:
            return 200, {"records": records, "next_cursor": ""}
        name = record[0]
        if not form:
            return 200, records[name]
        if child := records[name].get("waits_for"):
            return refused(422, "unprocessable", reason_code="CHILD_NOT_READY", field=f"children.{child}")
        assert json.loads(form["data"]) == records[name]["data"]
        assert "usr_mtd" not in form and form["expected_version"] == "v1"
        records[name]["saved"] = True
        return 200, {
            "record_id": {"hive": {"name": hive, "partition": oid}, "name": name, "guid": "g"},
            "etag": "e2", "write_version": "v2",
            **({"warnings": [{"code": "c", "field": "f", "message": warns}]} if (warns := records[name].get("warns")) else {}),
        }

    def sent(self, path):
        return [form for _, asked, form in self.calls if path in asked]


@pytest.fixture
def gateway(monkeypatch, cli_sdk):  # noqa: F811
    made = Gateway()
    monkeypatch.setattr(http, "_http", made)
    made.waits = []
    monkeypatch.setattr("time.sleep", made.waits.append)
    return made


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setattr(fleet, "_terminal", lambda: True)


def run(*args, output="json", input=None):
    return CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", output, "workflow", "fleet", *args], input=input)


def document(result):
    # The runner echoes what was typed. A terminal does that itself.
    return json.loads(result.stdout[result.stdout.index("{"):])


def outcomes(result):
    return {row["oid"]: row["result"] for row in document(result)["results"]}


def every(result, *but):
    return {org(n): result for n in range(1, 6)} | dict(but)


STOP_IT = ("stop", "--workflow", "contain", "--reason", "isolates the wrong hosts")


# ---- stop and lift ----


def test_a_stop_shows_what_it_does_asks_and_reports_every_organization(gateway, terminal):
    result = run(*STOP_IT, "--group", GROUP, input="y\n")
    assert result.exit_code == 0, result.output
    assert outcomes(result) == every("stopped")
    assert "This stops the workflow contain in 5 organizations and ends 15 runs." in result.stderr
    sent = gateway.sent("stops")
    assert [form.get("dry_run", False) for form in sent] == [True] * 3 + [False] * 3
    stop_id = document(result)["stop_id"]
    assert {form["stop_id"] for form in sent} == {stop_id}
    # What sends it again, and what lifts it, are known before anything is sent and after it.
    assert f"The stop ID is {stop_id}. To send this again: limacharlie workflow fleet stop --stop-id {stop_id}" in result.stderr
    assert "--reason 'isolates the wrong hosts' --group" in result.stderr
    assert f"workflow fleet lift --stop-id {stop_id}" in result.stderr


def test_no_answer_and_no_terminal_change_nothing(gateway, monkeypatch):
    for more in ("", "n\n"):
        result = run(*STOP_IT, "--group", GROUP, input=more)
        assert result.exit_code == 4 and "nothing was changed" in result.stderr
        monkeypatch.setattr(fleet, "_terminal", lambda: True)
    assert not gateway.stops and all(form["dry_run"] for form in gateway.sent("stops"))


def test_a_dry_run_only_looks(gateway):
    gateway.denied = {org(4)}
    result = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert outcomes(result) == every("stopped", (org(4), "not_allowed")) and not gateway.stops
    assert result.exit_code == 4 and json.loads(result.stdout)["dry_run"] is True
    assert f"where you lack workflow.revoke: {org(4)}" in result.stderr


def test_a_stop_goes_on_after_a_partial_failure_and_does_nothing_twice(gateway):
    gateway.silent = {org(2): 99}
    first = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert first.exit_code == 3
    assert outcomes(first) == every("stopped", (org(2), "unknown"))
    assert f"Nobody knows whether it worked in 1 organization: Tenant 2 ({org(2)})" in first.stderr
    # Only the one that did not answer was asked again, after waits.
    assert [form["oids"] for form in gateway.sent("stops") if "oids" in form] == [[org(2)]] * 3
    assert gateway.waits == [2, 4, 8]

    gateway.silent = {}
    again = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert again.exit_code == 0 and outcomes(again) == every("already_stopped", (org(2), "stopped"))
    assert "earlier stop" not in again.stderr


def test_a_region_that_answers_late_is_stopped_in_one_command(gateway):
    gateway.silent = {org(3): 2}  # the first two requests
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")


def test_an_answer_that_is_lost_is_asked_for_again(gateway):
    gateway.failures = [(502, {"error": "x"}), WorkflowsError("unavailable")]
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0, result.stderr
    assert outcomes(result) == every("stopped")


def test_a_stop_that_ends_early_names_what_it_did_not_reach(gateway):
    gateway.failures = [None, *[(502, {"error": "x"})] * 4]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    shown = json.loads(result.stdout)
    assert result.exit_code == 3 and shown["ok"] is False and shown["error_code"] == "outcome_unknown"
    assert outcomes(result) == every("unknown", (org(1), "stopped"), (org(2), "stopped"))
    assert "The command ended early" in result.stderr and f"--stop-id {STOP}" in result.stderr


def test_a_request_that_the_service_refuses_stops_nothing(gateway):
    gateway.failures = [None, *[refused(429, "budget_exceeded")] * 4]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert result.exit_code == 4 and gateway.waits[:3] == [2, 4, 8]
    rows = {row["oid"]: row for row in json.loads(result.stdout)["results"]}
    assert outcomes(result) == every("unknown", (org(1), "stopped"), (org(2), "stopped"))
    assert {rows[org(n)]["reason"] for n in (3, 4, 5)} == {"NOT_SENT"} and set(gateway.stops) == {org(1), org(2)}
    assert "Nobody knows" not in result.stderr
    assert "Not done in 3 organizations, because the request was not taken: Tenant 3" in result.stderr
    assert f"--stop-id {STOP}" in result.stderr

    # The first try may have worked, whatever became of the second.
    gateway.stops.clear()
    gateway.failures = [None, (502, {"error": "x"}), refused(403, "denied")]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert result.exit_code == 3 and "Nobody knows whether it worked in 3 organizations" in result.stderr


def test_an_emergency_has_no_preview(gateway):
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")
    assert not any("dry_run" in form for form in gateway.sent("stops"))
    # The stop is the first request, and what it leaves behind is read after it.
    assert gateway.calls[0][1] == "workflows-fleet/stops" and gateway.calls[-1][1] == "workflows-fleet/stop-changes"
    assert "Stopping the workflow contain, without a preview." in result.stderr


def test_a_preview_that_fails_does_not_block_the_stop(gateway, terminal):
    gateway.failures = [(502, {"error": "x"})] * 4
    result = run(*STOP_IT, "--group", GROUP, input="y\n")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")
    before = result.stderr.split("Go on?")[0]
    assert "The preview is not complete (request_failed): more may change than it says." in before
    assert "Nobody knows how many runs this ends. You can stop all the same." in before and " 0 " not in before

    # A preview that ends early has lower bounds and no number that reads as final.
    gateway.stops.clear()
    gateway.failures = [None, *[(502, {"error": "x"})] * 4]
    result = run(*STOP_IT, "--group", GROUP, input="y\n")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")
    assert "This stops the workflow contain in at least 2 organizations and ends at least 6 runs." in result.stderr

    # What the service refuses in the preview it would refuse in the stop.
    gateway.stops.clear()
    gateway.failures = [refused(403, "denied")]
    result = run(*STOP_IT, "--group", GROUP, input="y\n")
    assert result.exit_code == 2 and "Go on?" not in result.stderr and not gateway.stops


@pytest.mark.parametrize("slow", ["stops", "stop-changes"])
def test_a_preview_that_is_slow_does_not_block_the_stop(gateway, terminal, monkeypatch, slow):
    """Only the part that never answers has a short limit: the other one must end however slow the machine is"""
    answer, go_on, waits, in_time = gateway.answer, threading.Event(), iter(("stops", "stop-changes")), fleet._in_time

    def limited(work):
        monkeypatch.setattr(fleet, "_PREVIEW_SECONDS", 0.05 if next(waits) == slow else 30)
        return in_time(work)

    monkeypatch.setattr(fleet, "_in_time", limited)
    before = set(threading.enumerate())

    def late(path, form):
        preview = form.get("dry_run") or path.endswith("stop-changes") and "stop_id" not in form
        if path.endswith(slow) and preview:
            assert go_on.wait(30)
        return answer(path, form)

    monkeypatch.setattr(gateway, "answer", late)
    try:
        result = run(*STOP_IT, "--group", GROUP, input="y\n")
    finally:
        go_on.set()
        for thread in set(threading.enumerate()) - before:
            thread.join(30)
    assert result.exit_code == 0, result.stderr
    assert outcomes(result) == every("stopped")
    shown = result.stderr.split("Go on?")[0]
    if slow == "stops":
        assert "The preview is not complete (not read in 0.05 seconds)" in shown
    else:
        assert "in 5 organizations and ends 15 runs." in shown
        assert "What stays behind was not read in 0.05 seconds, so there may be more." in shown


def test_the_numbers_of_a_preview_are_lower_bounds_when_somebody_is_not_counted(gateway, monkeypatch):
    gateway.reasons = {org(4): "NOT_SUPPORTED", org(5): "NOT_OPEN"}
    result = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert "in 3 organizations and ends at least 9 runs. Not counted: 1 organization. New runs" in result.stderr
    gateway.silent = {org(1): 99}
    result = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert "in at least 2 organizations and ends at least 6 runs. Not counted: 2 organizations." in result.stderr

    # Counting that stopped before the first run is not none.
    gateway.reasons, gateway.silent, one = {}, {}, gateway.stop_one
    monkeypatch.setattr(gateway, "stop_one", lambda oid, form: {
        k: v for k, v in one(oid, form).items() if k != "runs"
    } | {"runs_at_least": True})
    result = run(*STOP_IT, "--group", GROUP, "--dry-run", output="table")
    assert "ends at least 0 runs" in result.stderr and result.stdout.count("at least 0") == 5


def test_a_stop_and_its_report_go_in_parts(gateway, monkeypatch):
    monkeypatch.setattr(fleet, "_PART", 2)
    gateway.page = 9
    answer = gateway.answer

    def cut(path, form):
        if path.endswith("stops"):
            gateway.page = form["limit"]
        return answer(path, form)

    monkeypatch.setattr(gateway, "answer", cut)
    gateway.left = [
        left(changed(2, "http.send@1", False)), left(changed(3), changed(4, "http.send@1", False), unknown=[(4, "NOT_OPEN")]),
        left(changed(5), cursor="c5"), left(changed(5, "http.send@1", False), later=True),
    ]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")
    assert [form["limit"] for form in gateway.sent("stops")] == [2, 2, 2]
    asked = [form["oids"] for form in gateway.sent("stop-changes")]
    assert asked == [[org(1), org(2)], [org(3), org(4)], [org(5)], [org(5)]]
    behind = document(result)["left_behind"]
    # The isolated hosts of all parts come first, and the numbers are the sums.
    assert [(row["oid"], row["change"]["host_isolated"] if "host_isolated" in row["change"] else False) for row in behind["items"]] == [
        (org(3), True), (org(5), True), (org(2), False), (org(4), False), (org(5), False),
    ]
    assert behind["totals"] == {"runs": 4, "hosts_isolated": 2, "changes": 4, "at_least": False, "ending": False}
    assert behind["asked"] == 5 and "cursor" not in behind and "more" not in behind
    assert "What stays behind: 4 changes by 4 runs. Hosts that stay isolated: 2." in result.stderr


def test_a_part_that_is_not_read_is_named_and_not_none(gateway, monkeypatch):
    monkeypatch.setattr(fleet, "_PART", 2)
    down = (502, {"error": "x"})
    for failed, unread in ((down, [org(3), org(4)]), (refused(429, "budget_exceeded"), [org(3), org(4), org(5)])):
        gateway.left = [left(changed(1)), failed, left()]
        result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
        shown = json.loads(result.stdout)
        assert result.exit_code == 3 and shown["ok"] is False
        assert shown["unknown"] == [{"oid": oid, "reason": "NOT_READ"} for oid in unread]
        assert f"by at least 1 run. Hosts that stay isolated: at least 1. Not counted: {len(unread)} organizations." in result.stderr
        assert f"Hosts may be isolated there: {unread[0]}" in result.stderr
    # A group that cannot be read here is asked about as a whole.
    monkeypatch.setattr(Workflows, "group_orgs", lambda self, group: (_ for _ in ()).throw(WorkflowsError("denied", 403)))
    gateway.left = [left(changed(1))]
    assert run("stop-changes", "--stop-id", STOP, "--group", GROUP).exit_code == 0
    assert gateway.sent("stop-changes")[-1] == {"stop_id": STOP, "group_id": GROUP}


def test_a_refusal_is_an_error_and_not_an_unknown_result(gateway):
    gateway.failures = [refused(403, "denied"), refused(403, "denied")]
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 2 and not result.stdout and not gateway.stops


def test_an_earlier_stop_is_named_because_only_its_id_lifts_it(gateway, terminal):
    held = {"stop_id": EARLIER, "scope": "everything", "by": "u2", "reason": "audit", "at_ms": 5}
    gateway.stops = {org(1): held}
    result = run(*STOP_IT, "--oid", org(1))
    assert result.exit_code == 0 and outcomes(result) == {org(1): "already_stopped"}
    assert f"Only its own ID lifts it: {EARLIER}" in result.stderr
    # Nothing to do, so it neither asked nor sent anything.
    assert "Nothing was sent" in result.stderr and len(gateway.sent("stops")) == 1

    assert outcomes(run("lift", "--stop-id", STOP, "--reason", "ok", "--oid", org(1), "--yes")) == {org(1): "not_stopped"}
    assert gateway.stops
    lifted = run("lift", "--stop-id", EARLIER, "--reason", "ok", "--oid", org(1), "--yes")
    assert lifted.exit_code == 0 and outcomes(lifted) == {org(1): "lifted"} and not gateway.stops
    assert all({"scope", "workflow", "package_sha256"}.isdisjoint(f) for f in gateway.sent("stops") if f["action"] == "lift")


def test_a_stop_that_was_lifted_does_not_stop_again(gateway):
    gateway.lifted = {STOP}
    result = run(*STOP_IT, "--oid", org(1), "--stop-id", STOP, "--yes")
    assert result.exit_code == 4 and outcomes(result) == {org(1): "lifted"} and not gateway.stops
    assert "Not stopped in 1 organization: this stop was lifted there before. Use a new stop ID" in result.stderr


def test_a_lift_says_where_another_stop_still_holds(gateway):
    gateway.others = {org(2)}
    assert run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes").exit_code == 0
    result = run("lift", "--stop-id", STOP, "--reason", "fixed", "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("lifted", (org(2), "other_stop"))
    assert f"Another stop still holds in 1 organization: see workflow fleet status. Tenant 2 ({org(2)})" in result.stderr


@pytest.mark.parametrize("reason, said", [
    ("NOT_SUPPORTED", "cannot do this yet, so what runs there goes on"), ("KEY_REUSED", "use a new one"), ("LIMIT_REACHED", "lift some"),
    ("ORG_NOT_IN_REGION", "ORG_NOT_IN_REGION"),
])
def test_what_does_not_go_away_is_not_sent_again(gateway, reason, said):
    gateway.reasons = {org(5): reason}
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 4 and said in result.stderr and "Send the same again" not in result.stderr
    assert not gateway.waits


@pytest.mark.parametrize("reason, code, said", [
    # A reason that this version does not know says nothing about what was done.
    ("SOMETHING_NEW", 3, "Nobody knows whether it worked in 1 organization: Tenant 5"),
    ("CAPACITY_BUSY", 4, "Not done yet in 1 organization, whose region takes no work at the moment: Tenant 5"),
    ("REGION_PAUSED", 4, "Not done yet in 1 organization"),
])
def test_what_can_still_work_is_sent_again(gateway, reason, code, said):
    gateway.reasons = {org(5): reason}
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert result.exit_code == code and said in result.stderr and f"--stop-id {STOP}" in result.stderr.split(said)[1]
    assert "cannot be done" not in result.stderr and len(gateway.sent("fleet/stops")) == 3 + len(fleet._WAITS)
    looked = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert looked.exit_code == code and "Nobody knows whether it worked" not in looked.stderr


def test_a_stop_that_no_region_can_do_fails(gateway):
    gateway.reasons = {org(5): "NOT_SUPPORTED"}
    for more in (("--yes",), ("--dry-run",), ()):
        result = run(*STOP_IT, "--oid", org(5), *more)
        assert result.exit_code == 4 and outcomes(result) == {org(5): "unknown"} and not gateway.stops
        # Without --yes nothing was sent, so nothing can have failed.
        no = "Not done in" if more == ("--yes",) else "It cannot be done in"
        assert f"{no} 1 organization, because their region cannot do this yet, so what runs there goes on" in result.stderr


def test_a_lift_that_a_region_cannot_do_says_nothing_of_runs(gateway):
    gateway.reasons = {org(5): "NOT_SUPPORTED"}
    result = run("lift", "--stop-id", STOP, "--reason", "fixed", "--group", GROUP, "--yes")
    assert result.exit_code == 4 and "because their region cannot do this yet: Tenant 5" in result.stderr


def test_where_workflows_is_not_open_there_is_nothing_to_stop(gateway):
    gateway.reasons = {org(5): "NOT_OPEN"}
    said = f"Nothing to do in 1 organization, because Workflows is not open in their region: Tenant 5 ({org(5)})"
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped", (org(5), "unknown"))
    assert said in result.stderr and "Not done" not in result.stderr and "Send the same again" not in result.stderr
    assert not gateway.waits
    result = run("lift", "--stop-id", STOP, "--reason", "fixed", "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("lifted", (org(5), "unknown"))
    assert said in result.stderr and "Not done" not in result.stderr
    # What else went wrong still counts.
    gateway.denied = {org(4)}
    assert run(*STOP_IT, "--group", GROUP, "--dry-run").exit_code == 4
    # Nothing is sent to organizations that are all closed.
    gateway.calls.clear()
    result = run(*STOP_IT, "--oid", org(5), "--yes")
    assert result.exit_code == 0 and said in result.stderr and not gateway.sent("stop-changes")
    gateway.calls.clear()
    result = run(*STOP_IT, "--oid", org(5))
    assert result.exit_code == 0 and said in result.stderr and "Nothing was sent" in result.stderr
    assert all(form["dry_run"] for form in gateway.sent("stops"))


def test_a_file_of_organizations(gateway, tmp_path):
    names = tmp_path / "orgs.txt"
    names.write_text(f"﻿# customers\n{org(1)}  # first\n\n{org(2)}\n{org(1)}\n", encoding="utf-8")
    result = run(*STOP_IT, "--oids", str(names), "--yes")
    assert outcomes(result) == {org(1): "stopped", org(2): "stopped"}
    assert f"--oids {names} --yes" in result.stderr
    names.write_text(f"{org(1)}\nTenant 2\n")
    bad = run(*STOP_IT, "--oids", str(names), "--yes")
    assert bad.exit_code == 4 and f"line 2 of {names} is not an organization ID" in bad.stderr


@pytest.mark.parametrize("args, said", [
    (("stop", "--reason", "x", "--group", GROUP), "say what to stop"),
    (("stop", "--reason", "x", "--everything", "--workflow", "a", "--group", GROUP), "say what to stop"),
    ((*STOP_IT,), "name the organizations"),
    (("stop", "--reason", "a\nb", "--everything", "--group", GROUP), "one line of 1 to 1000 bytes"),
    ((*STOP_IT, "--oid", "x"), "--oid is an organization ID"),
])
def test_an_incomplete_stop_is_not_sent(gateway, args, said):
    result = run(*args, "--yes")
    assert result.exit_code == 4 and said in result.stderr and not gateway.calls


def test_a_stop_as_a_table(gateway):
    gateway.orgs[org(1)] = "Evil‮\x1b[2J"
    result = run(*STOP_IT, "--group", GROUP, "--dry-run", output="table")
    assert "‮" not in result.stdout and "\x1b" not in result.stdout and "Evil" in result.stdout
    assert re.search(r"Tenant 2 +stopped +3 ", result.stdout)


# ---- what a stop leaves behind ----


STAYS = "What the workflow already did stays done. Hosts it isolated stay isolated until someone reconnects them."
HOST_1 = f"  isolated: sensor {org(91)} (ws-1), in Tenant 1 ({org(1)}), run {ID}"


def test_a_dry_run_lists_what_stays_behind_the_hosts_first(gateway):
    gateway.left = [
        left(
            changed(1), changed(3, state="unclear"), changed(2, "http.send@1", False, target_label="ticket 7‮"),
            changed(4, "extension.request@1", False, extension="ext-okta", action="suspend_user", target_label="ana"),
        ),
    ]
    result = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert result.exit_code == 0, result.stderr
    assert gateway.sent("stop-changes") == [{"workflow": "contain", "group_id": GROUP, "limit": 500}]
    shown = json.loads(result.stdout)["left_behind"]
    assert [row["oid"] for row in shown["items"]] == [org(1), org(3), org(2), org(4)] and shown["totals"]["hosts_isolated"] == 2
    said = result.stderr.splitlines()
    at = said.index(STAYS)
    assert said[at + 1:at + 6] == [
        "What stays behind: 4 changes by 4 runs, 1 of them with an outcome that nobody knows. Hosts that stay isolated: 2.", HOST_1,
        f"  isolated: sensor {org(93)} (ws-3) (nobody knows whether it was), in Tenant 3 ({org(3)}), run {ID}",
        f"  http.send@1 applied: ticket 7\\U0000202E, in Tenant 2 ({org(2)}), run {ID}",
        f"  ext-okta/suspend_user applied: ana, in Tenant 4 ({org(4)}), run {ID}",
    ]


def test_a_stop_lists_what_stays_behind_before_the_question_and_after_the_stop(gateway, terminal):
    # The stop reaches the runs one after the other: the list is asked for again until it is complete.
    gateway.left = [left(changed(1)), left(ending=True), left(changed(1), ending=True), left(changed(1), changed(2))]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, input="y\n")
    assert result.exit_code == 0, result.stderr
    before, after = result.stderr.split("Go on?")
    assert STAYS in before and HOST_1 in before and "(ws-2)" not in before
    assert STAYS not in after and HOST_1 in after and "(ws-2)" in after and "still ending" not in after
    target, *made = gateway.sent("stop-changes")
    assert target["workflow"] == "contain" and "stop_id" not in target
    assert [(form["stop_id"], "workflow" in form) for form in made] == [(STOP, False)] * 3
    assert gateway.waits == [2, 4]
    assert document(result)["left_behind"]["totals"]["hosts_isolated"] == 2


def test_an_emergency_does_not_wait_for_the_list_before_the_stop(gateway):
    gateway.left = [left(changed(1))]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert [form.get("stop_id") for form in gateway.sent("stop-changes")] == [STOP]
    assert result.exit_code == 0 and result.stderr.index(STAYS) < result.stderr.index(HOST_1)


def test_a_stop_that_goes_on_ending_runs_says_how_to_look_again(gateway):
    gateway.left = [left(ending=True)] * 4
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    assert result.exit_code == 0 and gateway.waits == [2, 4, 8]
    assert "The stop is still ending runs, so more may follow" in result.stderr and "Nothing stays behind" not in result.stderr
    assert f"To see all of it: limacharlie workflow fleet stop-changes --stop-id {STOP} --group {GROUP} --all" in result.stderr


def test_a_list_that_cannot_be_read_does_not_change_the_result_of_the_stop(gateway):
    gateway.left = [refused(403, "denied")]
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped") and "left_behind" not in document(result)
    assert "What stays behind could not be read (denied)." in result.stderr
    assert "Nothing stays behind" not in result.stderr and "workflow fleet stop-changes --stop-id" in result.stderr


def test_a_report_reads_the_hosts_and_not_every_other_change(gateway):
    many = [changed(1, "http.send@1", False)] * 60
    gateway.left = [
        left(changed(1), cursor="c1"), left(changed(2), *many, later=True, cursor="c2"), left(changed(4), later=True),
    ]
    result = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert len(gateway.sent("stop-changes")) == 2 and json.loads(result.stdout)["left_behind"]["cursor"] == "c2"
    assert result.stderr.count(" http.send@1 applied") == 48 and "To see all of it: " in result.stderr
    assert "stop-changes --workflow contain --group" in result.stderr


def test_a_lift_leaves_nothing_behind_to_list(gateway):
    run("lift", "--stop-id", STOP, "--reason", "ok", "--group", GROUP, "--yes")
    assert not gateway.sent("stop-changes")


def test_what_an_earlier_stop_left_behind(gateway):
    gateway.left = [left(changed(1), cursor="c1"), left(changed(2, "sensor.tag@1", False), later=True)]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--all", output="table")
    assert result.exit_code == 0, result.stderr
    assert gateway.sent("stop-changes") == [
        {"stop_id": STOP, "group_id": GROUP}, {"stop_id": STOP, "group_id": GROUP, "cursor": "c1"},
    ]
    assert "applied, stays isolated" in result.stdout and "ws-2" in result.stdout
    assert "Hosts that stay isolated: 1." in result.stderr

    gateway.left = [left(changed(1), cursor="c 1")]
    one = run("stop-changes", "--everything", "--oid", org(1), "--limit", "1")
    assert gateway.sent("stop-changes")[-1] == {"scope": "everything", "oids": [org(1)], "limit": 1}
    assert one.exit_code == 0 and "There is more: add --all, or repeat the command with --cursor='c 1'" in one.stderr

    assert "Nothing stays behind: the runs that it ended changed nothing." in run(
        "stop-changes", "--stop-id", STOP, "--oid", org(1)
    ).stderr


@pytest.mark.parametrize("missing, code, said", [
    ({"unknown": [(2, "NOT_SUPPORTED")]}, 3, f"Nothing is known of what stays behind in 1 organization, whose region did not "
     f"answer or cannot tell. Hosts may be isolated there: {org(2)}"),
    ({"not_allowed": [4]}, 4, f"in 1 organization, where you lack workflow.run.get. Hosts may be isolated there: {org(4)}"),
])
def test_where_nobody_looked_hosts_may_be_isolated(gateway, missing, code, said):
    gateway.left = [left(**missing)]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == code and said in result.stderr and "Nothing stays behind" not in result.stderr
    gateway.left = [left(**missing)]
    assert said in run(*STOP_IT, "--group", GROUP, "--dry-run").stderr


def test_where_workflows_is_not_open_nothing_stays_behind(gateway):
    gateway.left = [left(unknown=[(2, "NOT_OPEN")])]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == 0 and "Nothing stays behind" in result.stderr and "may be isolated" not in result.stderr
    assert f"Workflows is not open in the region of 1 organization: {org(2)}" in result.stderr
    assert json.loads(result.stdout)["unknown"] == [{"oid": org(2), "reason": "NOT_OPEN"}]
    # Next to a region that cannot tell, only that one is missing.
    gateway.left = [left(unknown=[(2, "NOT_OPEN"), (3, "NOT_SUPPORTED")])]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == 3 and "Nothing stays behind" not in result.stderr
    assert f"what stays behind in 1 organization, whose region did not answer or cannot tell. Hosts may be isolated there: {org(3)}" in result.stderr
    # Next to one where you may not look, the exit status is about that one.
    gateway.left = [left(unknown=[(2, "NOT_OPEN")], not_allowed=[4])]
    assert run("stop-changes", "--stop-id", STOP, "--group", GROUP).exit_code == 4


def test_what_stays_behind_where_too_many_organizations_refuse_to_name_them_all(gateway):
    many = 200, {**left()[1], **reach(2, range(10, 1010), 1298)}
    gateway.left = [many, many, many]
    said = "You cannot see what stays behind in 1298 organizations, where you lack workflow.run.get."
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == 4 and said in result.stderr and f"{org(14)} and 1293 more" in result.stderr
    assert json.loads(result.stdout)["not_allowed_count"] == 1298
    assert said in run(*STOP_IT, "--group", GROUP, "--dry-run").stderr
    # A gateway from before the limit names all of them and has no number.
    older = left(not_allowed=[4, 5])
    del older[1]["asked"], older[1]["not_allowed_count"]
    gateway.left = [older]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == 4 and "in 2 organizations, where you lack workflow.run.get" in result.stderr


def test_nothing_stays_behind_is_not_said_when_nobody_was_asked(gateway):
    gateway.left = [left(**reach(0)), left(**reach(0))]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == 4 and "Nothing was asked" in result.stderr and "Nothing stays behind" not in result.stderr
    dry = run(*STOP_IT, "--group", GROUP, "--dry-run")
    assert "Nothing was asked" in dry.stderr and "Nothing stays behind" not in dry.stderr


def test_what_stays_behind_as_csv(gateway):
    pages = [
        left(changed(1), cursor="c1", unknown=[(2, "NOT_SUPPORTED"), (3, "NOT_OPEN")], not_allowed=[4]),
        left(
            changed(5, target_sensor={"sid": org(95), "hostname": "=ws,\u202e5"}),
            changed(1, "http.send@1", False, "unclear", connection="@vendor", reason="timeout"),
            changed(1, "extension.request@1", False, extension="ext-okta", action="wipe", targets_withheld="permission"), later=True,
        ),
    ]
    gateway.left = list(pages)
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--all", output="csv")
    assert result.exit_code == 3 and "What stays behind" in result.stderr
    rows = list(csv.DictReader(result.stdout.splitlines()))
    assert [(row["oid"], row["organization"], row["host_isolated"], row["state"], row["reason"]) for row in rows] == [
        (org(1), "Tenant 1", "yes", "applied", ""), (org(5), "Tenant 5", "yes", "applied", ""),
        (org(1), "Tenant 1", "no", "unclear", "timeout"), (org(1), "Tenant 1", "no", "applied", ""),
        (org(2), "", "unknown", "not_read", "NOT_SUPPORTED"), (org(4), "", "unknown", "not_read", "NOT_ALLOWED"),
    ]
    first = rows[0]
    assert (first["operation"], first["sensor_id"], first["hostname"]) == ("sensor.isolate@1", org(91), "ws-1")
    assert (first["workflow"], first["step"], first["sent"], first["top_run_id"]) == ("contain", "act", "1970-01-01 00:00:01 UTC", ID)
    # No spreadsheet runs what an event chose, and no terminal does.
    assert rows[1]["hostname"] == "'=ws,\\U0000202E5" and rows[2]["target"] == "'@vendor"
    # The author fixed the extension and its action, so they are no target.
    assert (rows[3]["operation"], rows[3]["target"]) == ("ext-okta/wipe", "needs workflow.approve")

    # Nothing left behind is a header without lines.
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, output="csv")
    assert result.exit_code == 0 and result.stdout.startswith("oid,organization,host_isolated,") and result.stdout.count("\n") == 1


def test_a_silent_region_is_waited_for_once_and_not_on_every_page(gateway):
    down = [(2, "SITE_UNAVAILABLE")]
    gateway.left = [
        *[left(changed(1), unknown=down, cursor="c1")] * 4, left(unknown=down, later=True, cursor="c2"), left(later=True),
    ]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--all")
    assert result.exit_code == 3 and gateway.waits == [1, 2, 4]
    assert [row["oid"] for row in json.loads(result.stdout)["unknown"]] == [org(2)]


def test_a_list_of_what_stays_behind_that_breaks_off(gateway):
    gateway.left = [left(changed(1), cursor="c1"), refused(429, "budget_exceeded")]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--all")
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and shown["ok"] is False and shown["cursor"] == "c1" and len(shown["items"]) == 1
    assert "The list is incomplete (budget_exceeded)" in result.stderr and "--cursor=c1" in result.stderr


def test_a_list_of_what_stays_behind_that_is_too_old_starts_again(gateway):
    old = refused(400, "invalid", field="cursor")
    gateway.left = [left(changed(1), cursor="c1"), old]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--all")
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and shown["ok"] is False and "cursor" not in shown and len(shown["items"]) == 1
    assert "Read it again from the start, without --cursor" in result.stderr and "--cursor=" not in result.stderr
    gateway.left = [old]
    result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--cursor", "c1")
    assert result.exit_code == 4 and "Read it again from the start, without --cursor" in json.loads(result.stderr)["hint"]


@pytest.mark.parametrize("args, said", [
    (("--group", GROUP), "name the stop with --stop-id, or what you would stop with"), (("--stop-id", STOP), "name the organizations"),
    (("--stop-id", STOP, "--workflow", "a", "--group", GROUP), "not both"),
])
def test_an_incomplete_question_is_not_sent(gateway, args, said):
    result = run("stop-changes", *args)
    assert result.exit_code == 4 and said in result.stderr and not gateway.calls


@pytest.mark.parametrize("page", [
    left(changed(4)), left(changed(1, isolated=False), changed(1)), left(changed(2), changed(1)),
    left(changed(1), cursor="c0"), left(not_allowed=[4]), left(changed(1, state=None)), (200, {"items": []}),
])
def test_a_page_of_what_stays_behind_is_bound_to_its_request(gateway, sdk, page):  # noqa: F811
    gateway.left = [page]
    with pytest.raises(WorkflowsError) as caught:
        sdk.fleet_stop_changes(stop_id=STOP, oids=[org(1), org(2)], cursor="c0")
    assert caught.value.error_code == "invalid_response"


# ---- one stop by its ID ----


def has(n, lifted=False, **more):
    """An organization that has the stop"""
    who = {"by": "u1", "by_label": "ana@provider.example"}
    return {
        "oid": org(n), "name": f"Tenant {n}", "state": "lifted" if lifted else "stopped",
        "stop": {"stop_id": STOP, "scope": "workflow", "workflow": "contain", "at_ms": 1000, "reason": "wrong hosts", **who},
        **({"lifted": {"at_ms": 2000, "reason": "fixed", **who}} if lifted else {}), **more,
    }


def status(*items, not_stopped=0, unknown=(), not_allowed=(), later=False, asked=None, **more):
    asked = len(items) + (not_stopped or 0) + len(unknown) if asked is None else asked
    first = {} if later else reach(asked, not_allowed)
    return 200, {
        **first, "items": list(items), "not_stopped": not_stopped,
        "unknown": [{"oid": org(n), "reason": reason} for n, reason in unknown], **more,
    }


@pytest.fixture
def statuses(gateway, monkeypatch):
    waiting = []
    monkeypatch.setattr(gateway, "answer", lambda path, form: waiting.pop(0))
    return waiting


def test_where_a_stop_holds_and_who_lifted_it(gateway, statuses):
    statuses += [status(has(1), not_stopped=1, asked=4, cursor="c1"), status(has(2, True), not_stopped=1, later=True)]
    result = run("stop-status", "--stop-id", STOP, "--group", GROUP, "--all", output="table")
    assert result.exit_code == 0, result.stderr
    assert gateway.sent("stops/status") == [
        {"stop_id": STOP, "group_id": GROUP}, {"stop_id": STOP, "group_id": GROUP, "cursor": "c1"},
    ]
    assert "The stop holds in 1 organization and was lifted in 1. 2 organizations that were asked do not have it." in result.stderr
    assert "ana@provider.example: wrong hosts" in result.stdout and "ana@provider.example: fixed" in result.stdout
    # Without a selection it is about everything that you can read.
    statuses.append(status(has(1), cursor="c 1"))
    one = run("stop-status", "--stop-id", STOP, "--limit", "1")
    assert gateway.sent("stops/status")[-1] == {"stop_id": STOP, "limit": 1} and one.exit_code == 0
    assert "holds in at least 1 organization" in one.stderr and "with --cursor='c 1'" in one.stderr
    statuses.append(status(not_stopped=5))
    assert "None of the 5 organizations that were asked has this stop." in run("stop-status", "--stop-id", STOP).stderr
    statuses.append(status(asked=1, not_stopped=1))
    alone = run("stop-status", "--stop-id", STOP, "--oid", org(1)).stderr
    assert "The organization that was asked does not have this stop." in alone


def test_pages_that_miss_an_organization_are_no_all_clear(statuses):
    statuses += [status(not_stopped=2, asked=5, cursor="c1"), status(not_stopped=2, later=True)]
    result = run("stop-status", "--stop-id", STOP, "--all")
    assert result.exit_code == 4 and "None of the" not in result.stderr
    assert "the pages are not about all that were to be asked" in result.stderr


def test_a_walk_that_misses_an_organization_fails_at_its_end(statuses, sdk):  # noqa: F811
    pages = [status(not_stopped=1, asked=2, cursor="c1"), status(later=True)]
    statuses += [*pages, status(later=True), pages[0], status(not_stopped=1, later=True)]
    walk = sdk.fleet_stop_status_pages(stop_id=STOP)
    assert [page["not_stopped"] for page in (next(walk), next(walk))] == [1, 0]
    with pytest.raises(WorkflowsError, match="selection_changed"):
        next(walk)
    # From a cursor nobody knows how many were to be asked.
    assert len(list(sdk.fleet_stop_status_pages(stop_id=STOP, cursor="c1"))) == 1
    assert len(list(sdk.fleet_stop_status_pages(stop_id=STOP))) == 2


@pytest.mark.parametrize("first, later", [
    ({"asked": 2}, 1),  # the same one again
    ({"asked": 2, "not_allowed": [3]}, 3),  # one that was refused
])
def test_a_walk_counts_no_organization_for_another(statuses, sdk, first, later):  # noqa: F811
    statuses += [status(has(1), cursor="c1", **first), status(has(later), later=True)]
    with pytest.raises(WorkflowsError, match="selection_changed"):
        list(sdk.fleet_stop_status_pages(stop_id=STOP))


def test_a_later_page_does_not_hide_that_a_named_organization_is_missing(statuses, sdk):  # noqa: F811
    pages = [status(has(1), asked=2, cursor="c1"), status(has(2), later=True)]
    statuses += pages * 2
    with pytest.raises(WorkflowsError, match="selection_changed"):
        list(sdk.fleet_stop_status_pages(stop_id=STOP, group_id=GROUP, oids=[org(3)]))
    assert len(list(sdk.fleet_stop_status_pages(stop_id=STOP, group_id=GROUP, oids=[org(2)]))) == 2


def test_a_walk_from_a_cursor_says_that_the_selection_changed(statuses):
    statuses += [status(has(1), later=True, cursor="c2"), status(has(1), later=True)]
    result = run("stop-status", "--stop-id", STOP, "--cursor", "c1", "--all")
    assert result.exit_code == 4 and "Run the command again without --cursor." in result.stderr
    assert len(json.loads(result.stdout)["items"]) == 2


def test_a_named_organization_counts_beside_a_group(statuses, sdk):  # noqa: F811
    statuses += [status(has(2), asked=1), status(has(2), asked=2, not_stopped=1)]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_stop_status(stop_id=STOP, group_id=GROUP, oids=[org(1)])
    assert sdk.fleet_stop_status(stop_id=STOP, group_id=GROUP, oids=[org(1)])["asked"] == 2


def test_an_organization_is_not_refused_and_answered(statuses, sdk):  # noqa: F811
    statuses.append(status(has(1), asked=1, not_allowed=[1]))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_stop_status(stop_id=STOP, oids=[org(1), org(2)])


def test_a_stop_whose_maker_is_not_known_any_more(statuses):
    old = {**has(1, True), "stop": {"stop_id": STOP, "scope": "package", "at_ms": 1000}, "lifted": {"at_ms": 2000}}
    statuses += [status(old)] * 2
    assert json.loads(run("stop-status", "--stop-id", STOP).stdout)["items"] == [old]
    shown = run("stop-status", "--stop-id", STOP, output="table").stdout
    assert "one version of a workflow" in shown and " by " not in shown


def test_an_earlier_stop_of_the_same_target(statuses):
    earlier = has(2, ending=True)
    earlier["stop"]["stop_id"] = EARLIER
    statuses.append(status(has(1), earlier))
    said = run("stop-status", "--stop-id", STOP).stderr
    assert f"In 1 organization an earlier stop of the same target held already, and only its own ID lifts it: {EARLIER}" in said
    assert "still ending runs in 1 organization" in said


@pytest.mark.parametrize("missing, code, said", [
    ({"unknown": [(2, "ORG_NOT_IN_REGION")]}, 3, f"Nothing is known of 1 organization, whose region did not answer or cannot tell. "
     f"The stop may hold there: {org(2)}"),
    ({"unknown": [(2, "NOT_OPEN")]}, 0, f"Workflows is not open in the region of 1 organization: {org(2)}"),
    ({"not_allowed": [4]}, 4, f"The list says nothing about 1 organization, where you lack workflow_policy.get: {org(4)}"),
])
def test_where_nobody_knows_of_a_stop(statuses, missing, code, said):
    statuses.append(status(not_stopped=4, **missing))
    result = run("stop-status", "--stop-id", STOP, "--group", GROUP)
    assert result.exit_code == code and said in result.stderr
    assert ("None of the 4 organizations" in result.stderr) == (code == 0)


@pytest.mark.parametrize("action, result", [("stop", "not_stopped"), ("lift", "stopped"), ("stop", "decided"), ("lift", "later")])
def test_the_result_of_another_request_is_no_success(gateway, monkeypatch, action, result):
    monkeypatch.setattr(gateway, "stop_one", lambda oid, form: {"oid": oid, "result": result})
    words = ("--workflow", "contain") if action == "stop" else ("--stop-id", STOP)
    said = run(action, *words, "--reason", "why", "--oid", org(1), "--yes")
    assert said.exit_code != 0 and "lifted" not in said.stdout and "stopped" not in said.stdout


def test_a_walk_sends_no_page_more_than_it_may(monkeypatch):
    monkeypatch.setattr(fleet, "_WALK_PAGES", 1)
    asked = []

    def send(cursor=None):
        asked.append(cursor)
        return {"results": [{"oid": org(1), "result": "stopped"}], "cursor": "a"}

    results, failure, maybe = fleet._walk(send)
    assert (list(results), failure.error_code, maybe, asked) == ([org(1)], "page_limit_reached", False, [None])


def test_a_later_page_of_a_stop_that_fails(statuses):
    statuses += [status(has(1), cursor="c1"), refused(403, "denied")]
    result = run("stop-status", "--stop-id", STOP, "--all")
    page = json.loads(result.stdout)
    assert result.exit_code == 4 and page["items"] == [has(1)] and page["ok"] is False and page["cursor"] == "c1"
    assert "The list is incomplete (denied): repeat the command with --cursor=c1" in result.stderr


@pytest.mark.parametrize("page", [
    status(has(4)), status(has(2), has(1)), status(has(1), cursor="c0"), status(not_allowed=[4]), status(has(1, state="lifted")),
    status(has(1, state="not_stopped")), status({**has(1), "lifted": {"at_ms": 1}}), status(not_stopped=-1), status(not_stopped=None),
    status(unknown=[(4, "NOT_OPEN")]), status(has(1), has(1)), (200, {"items": [], "unknown": []}),
])
def test_a_page_about_one_stop_is_bound_to_its_request(statuses, sdk, page):  # noqa: F811
    code, body = page
    if not body.get("not_allowed"):
        # Only the first page says who was asked, so a later one that does is refused for that alone.
        body = {k: v for k, v in body.items() if k not in ("asked", "not_allowed", "not_allowed_count")}
    statuses += [(code, body), status(has(1), asked=2), status(has(1), later=True)]
    for _ in range(2):
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.fleet_stop_status(stop_id=STOP, oids=[org(1), org(2)], cursor="c0")
    assert sdk.fleet_stop_status(stop_id=STOP, oids=[org(1), org(2)], cursor="c0")["items"]
    statuses.append(page)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_stop_status(stop_id=STOP, oids=[org(1), org(2)], cursor="c0")


@pytest.mark.parametrize("page", [
    status(has(1), asked=2), status(has(1), not_stopped=2, asked=2), status(has(1), unknown=[(1, "NOT_OPEN")]),
    status(unknown=[(1, "NOT_OPEN"), (1, "NOT_OPEN")]), status(has(1), not_stopped=1, asked=1, cursor="c1"),
    status(has(1), later=True), status(has(1), not_stopped=2, asked=4, cursor="c1"),
])
def test_a_first_page_accounts_for_every_organization_that_it_asked(statuses, sdk, page):  # noqa: F811
    statuses += [page, status(has(1), not_stopped=1, asked=3, cursor="c1")]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_stop_status(stop_id=STOP, oids=[org(1), org(2), org(3)], limit=2)
    assert sdk.fleet_stop_status(stop_id=STOP, oids=[org(1), org(2), org(3)], limit=2)["not_stopped"] == 1


@pytest.mark.parametrize("rows, cursor, code", [
    ([], None, 3), ([1], None, 3), ([2], None, 3), ([1, 3], None, 3), ([2, 3], None, 3), ([1, 2, 3], "c", 3), ([1, 2, 3], None, 0),
])
def test_a_stop_that_skips_an_organization_is_not_done(gateway, sdk, monkeypatch, rows, cursor, code):  # noqa: F811
    page = {"stop_id": STOP, "results": [{"oid": org(n), "result": "stopped"} for n in rows], **({"cursor": cursor} if cursor else {})}
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, page if path.endswith("/stops") else left()[1]))
    result = run(*STOP_IT, *(word for n in (3, 1, 2) for word in ("--oid", org(n))), "--stop-id", STOP, "--yes")
    assert result.exit_code == code, result.output
    if code:
        for dry, error in ((True, "invalid_response"), (False, "outcome_unknown")):
            with pytest.raises(WorkflowsError, match=error):
                sdk.fleet_stop(STOP, "why", everything=True, oids=[org(1), org(2), org(3)], dry_run=dry)


def test_an_organization_that_was_named_beside_a_group_has_a_result(gateway, sdk, monkeypatch):  # noqa: F811
    def ask(*rows, sent=None, cursor=None):
        page = {"stop_id": STOP, "results": [{"oid": org(n), "result": "stopped"} for n in rows], **({"cursor": cursor} if cursor else {})}
        monkeypatch.setattr(gateway, "answer", lambda path, form: (200, page))
        return sdk.fleet_stop(STOP, "why", everything=True, group_id=GROUP, oids=[org(3)], cursor=sent)["results"]

    assert len(ask(1, 3)) == len(ask(1, 2, cursor="c")) == len(ask(4, 5, sent="c")) == 2
    for wrong in ({"rows": (1, 2)}, {"rows": (1, 4), "cursor": "c"}, {"rows": (2,), "sent": "c"}, {"rows": ()}):
        with pytest.raises(WorkflowsError, match="outcome_unknown"):
            ask(*wrong.pop("rows"), **wrong)


LOST = (502, {"error": "x"})


@pytest.mark.parametrize("first, then, code", [
    # An answer to a later request says nothing about one that was lost before it, unless the stop is there.
    ("SOMETHING_NEW", "denied", 3), ("SOMETHING_NEW", "NOT_OPEN", 3), (LOST, "NOT_OPEN", 3), (LOST, "denied", 3), (LOST, None, 0),
    ("SOMETHING_NEW", None, 0), ("CAPACITY_BUSY", LOST, 3), ("CAPACITY_BUSY", "denied", 4), ("CAPACITY_BUSY", "NOT_OPEN", 0),
    ("CAPACITY_BUSY", None, 0),
])
def test_a_later_answer_does_not_settle_an_earlier_request(gateway, first, then, code):
    asked, answer = [], gateway.stop_one

    def now(oid, form):
        asked.append(oid)
        state = first if len(asked) == 1 and first != LOST else then
        gateway.denied, gateway.reasons = {oid} if state == "denied" else set(), {oid: state} if isinstance(state, str) and state != "denied" else {}
        return answer(oid, form)

    gateway.stop_one = now
    gateway.failures = [LOST] if first == LOST else [None, *[LOST] * 99] if then == LOST else []
    result = run(*STOP_IT, "--oid", org(1), "--stop-id", STOP, "--yes")
    assert result.exit_code == code, result.output
    assert ("Nobody knows whether it worked in 1 organization" in result.stderr) == (code == 3)


# ---- what needs a person ----


def needs(kind, at, n, **more):
    return {
        "oid": org(n), "name": f"Tenant {n}", "kind": kind, "workflow": "contain", "run_id": ID, "release_sha256": OLD,
        "state": "needs_person" if kind == "waiting" else kind, "at_ms": at, **more,
    }


def look(*items, unknown=(), **more):
    totals = {} if more.pop("later", False) else {
        "totals": {"failed": 1, "waiting": 1, "unclear": 0, "at_least": False},
        "orgs": [{"oid": org(1), "failed": 1, "waiting": 1, "unclear": 0}], **reach(),
    }
    return 200, {
        "items": list(items), "unknown": [{"oid": org(n), "reason": reason} for n, reason in unknown],
        "since_ms": 1000, "as_of_ms": 2000, **totals, **more,
    }


def test_what_needs_a_person_over_all_pages(gateway):
    gateway.attention = [
        look(needs("failed", 1500, 1), cursor="c1"), look(cursor="c2", later=True),
        look(needs("waiting", 1200, 1, expires_at_ms=9000), later=True),
    ]
    result = run("attention", "--since-ms", "1000", "--group", GROUP, "--all")
    assert result.exit_code == 0, result.stderr
    shown = json.loads(result.stdout)
    assert [row["kind"] for row in shown["items"]] == ["failed", "waiting"] and "cursor" not in shown
    assert shown["totals"] == {"failed": 1, "waiting": 1, "unclear": 0, "at_least": False} and shown["unknown"] == []
    assert "1 failed since 1970-01-01 00:00:01 UTC, 1 waiting for a person" in result.stderr
    asked = {"since_ms": 1000, "group_id": GROUP}
    assert gateway.sent("attention") == [asked, {**asked, "cursor": "c1"}, {**asked, "cursor": "c2"}]


ATTENTION = ("attention", "--since-ms", "1000")
OLDER = "This service does not say where you lack "


@pytest.mark.parametrize("command, permission", [(ATTENTION, "workflow.run.get"), (("status",), "workflow_policy.get")])
def test_a_list_says_which_organizations_nobody_asked(gateway, monkeypatch, command, permission):
    none = {"failed": 0, "waiting": 0, "unclear": 0, "at_least": False}

    def shown(first, *args):
        page = look(cursor="c1", totals=none, orgs=[])[1] if command == ATTENTION else {"items": [], "cursor": "c1"}
        last = look(later=True)[1] if command == ATTENTION else {"items": []}
        pages = [{**{k: v for k, v in page.items() if k not in reach()}, **first}, last]
        monkeypatch.setattr(gateway, "answer", lambda path, form: (200, pages.pop(0)))
        result = run(*command, *args)
        assert not pages or "--all" not in args
        return result, json.loads(result.stdout)

    # Later pages do not have the numbers: those of the first page stay.
    named = [word for n in (1, 2, 3, 4) for word in ("--oid", org(n))]
    for args, code in (((), 0), (("--group", GROUP), 4), (named, 4)):
        refused = reach(3, [4])
        result, page = shown(refused, "--all", *args)
        assert result.exit_code == code, result.stderr
        assert {k: page[k] for k in refused} == refused and "cursor" not in page
        assert f"The list says nothing about 1 organization, where you lack {permission}: {org(4)}" in result.stderr
        assert OLDER not in result.stderr
    result, page = shown(reach(2, range(10, 1010), 1298), "--all")
    assert result.exit_code == 0 and len(page["not_allowed"]) == 1000
    assert "nothing about 1298 organizations" in result.stderr and f"{org(14)} and 1293 more" in result.stderr

    # Nobody was asked: no number reads as an all-clear.
    result, _ = shown(reach(0, [1, 2]), "--all")
    assert result.exit_code == 4 and " 0 " not in result.stderr
    assert f"Nothing was asked, because you lack {permission} in 2 organizations: {org(1)}, {org(2)}" in result.stderr
    result, _ = shown(reach(0), "--all")
    assert result.exit_code == 4 and " 0 " not in result.stderr
    assert "Nothing was asked: there is no organization that you can access." in result.stderr

    # Everybody was asked, a gateway that cannot tell, and a page that is not the first.
    result, _ = shown(reach(5), "--all")
    assert result.exit_code == 0 and "nothing" not in result.stderr.lower() and OLDER not in result.stderr
    result, page = shown({}, "--all")
    assert result.exit_code == 0 and f"{OLDER}{permission}." in result.stderr and "asked" not in page
    monkeypatch.setattr(gateway, "answer", lambda path, form: look(later=True) if command == ATTENTION else (200, {"items": []}))
    assert OLDER not in run(*command, "--cursor", "c1").stderr


@pytest.mark.parametrize("bad", [
    {"asked": -1}, {"asked": True}, {"asked": None}, {"not_allowed": None}, {"not_allowed": ["x"]}, {"not_allowed": [org(3)]},
    {"not_allowed": [org(2)] * 2}, {"not_allowed_count": 0}, {"not_allowed_count": "1"}, {"not_allowed": []}, {"asked": 0}, {"asked": 2},
])
def test_what_a_page_says_of_its_organizations_is_checked(gateway, sdk, monkeypatch, bad):  # noqa: F811
    named, good = [org(1), org(2)], reach(1, [2])
    calls = {
        sdk.fleet_attention: look()[1], sdk.fleet_activations: {"items": []},
        lambda oids: sdk.fleet_stop_changes(stop_id=STOP, oids=oids): left()[1],
        lambda oids: sdk.fleet_stop_status(stop_id=STOP, oids=oids): status(not_stopped=1)[1],
    }
    for call, page in calls.items():
        monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {**page, **good}))
        assert call(oids=named)["not_allowed"] == [org(2)]
        monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {**page, **good, **bad}))
        with pytest.raises(WorkflowsError, match="invalid_response"):
            call(oids=named)


def test_since_when_and_for_what_a_run_waits(gateway):
    waits = {"approval": 1, "approval_on_caller": 1, "approval_on_others": 0, "answer": 2, "signal": 0}
    orgs = [{"oid": org(1), "failed": 1, "waiting": 3, "unclear": 0, "waiting_for": {**waits, "unknown": 1}}]
    totals = {"failed": 1, "waiting": 3, "unclear": 0, "at_least": False}
    rows = [needs("failed", 1_500_000, 1), needs("waiting", 1_200_000, 1, waiting_since_ms=3_600_000), needs("waiting", 1_100_000, 2)]
    gateway.attention = [look(*rows, orgs=orgs, totals=totals)]
    result = run("attention", "--since-ms", "1000", output="table")
    assert result.exit_code == 0, result.stderr
    failed, known, untold = [line for line in result.stdout.splitlines() if "contain" in line]
    assert "00:25:00" in failed and "01:00:00" in known and "00:20:00" not in known and "00:18:20" not in untold
    said = "1 for an approval, 2 for an answer, 1 for something that nobody can tell, which may need a person."
    assert f"They wait: {said}" in result.stderr
    # A region that does not say it yet has waits that are in none of the numbers.
    orgs.append({"oid": org(2), "failed": 0, "waiting": 1, "unclear": 0})
    gateway.attention = [look(orgs=orgs, totals={**totals, "waiting": 4}), look()]
    assert f"They wait, at least: {said}" in run("attention", "--since-ms", "1000").stderr
    assert "They wait" not in run("attention", "--since-ms", "1000").stderr


@pytest.mark.parametrize("more, said", [
    ({"waits_for": ["approval_on_caller", "outcome"], "deciders": ["ana@provider.example"]},
     "an approval that you can decide, somebody who says what became of an action"),
    ({"waits_for": ["approval_on_others"], "deciders": ["ana@provider.example", "key:k1"], "deciders_more": 3},
     "an approval of ana@provider.example or key:k1 and 3 more"),
    ({"waits_for": ["approval_on_others", "answer", "unknown"]}, "an approval of others, an answer, an approval or a signal"),
    # Who decides the one of others, nobody can tell apart from the caller's own.
    ({"waits_for": ["approval_on_caller", "approval_on_others"], "deciders": ["ana@provider.example"]},
     "an approval that you can decide, an approval of others"),
    ({"waits_for": ["approval"]}, "an approval (nobody can tell whether you can decide it)"),
    ({}, None),
])
def test_what_each_run_waits_for(gateway, more, said):
    gateway.attention = [look(needs("waiting", 1500, 1, state="waiting", **more))]
    result = run("attention", "--since-ms", "1000", output="table")
    assert result.exit_code == 0, result.stderr
    assert (f"waiting, for {said}" if said else "waiting  ") in result.stdout and ("for" in result.stdout.split("\n")[2]) is bool(said)


def test_the_saved_versions_that_cannot_be_used_by_organization(gateway, monkeypatch):
    row = {"workflow": "contain", "state": "blocked", "reason": "CANDIDATE_NOT_FOUND", "package_sha256": ID}
    items = [
        {**row, "oid": org(1), "name": "Tenant\u202e 1", "version_because": "turned_off"},
        {**row, "oid": org(2), "version_because": "expired", "version_expired_at_ms": 1000},
    ]
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": items}))
    result = run("status", "--workflow", "contain")
    assert json.loads(result.stdout)["items"] == items
    assert "contain in Tenant\\U0000202E 1: its saved version is turned off, so nothing starts. Enable the workflow record.\n" in result.stderr
    assert (
        f"contain in {org(2)}: its saved version expired at 1970-01-01 00:00:01 UTC, so nothing starts. "
        "Save it again with a later expiry, or with none.\n"
    ) in result.stderr


def test_a_count_that_stopped_is_never_none(gateway):
    # Counting stopped in an organization before it found anything: there may be more of each kind.
    numbers = {"failed": 0, "waiting": 0, "unclear": 0, "at_least": True}
    gateway.attention = [look(totals=numbers, orgs=[{"oid": org(1), **numbers}], unknown=[(2, "ORG_NOT_IN_REGION")])]
    result = run("attention", "--since-ms", "1000")
    assert "at least 0 failed since" in result.stderr and "UTC, at least 0 waiting for a person" in result.stderr
    assert "at least 0 with an outcome that nobody knows" in result.stderr
    assert result.exit_code == 3 and f"Nothing is known of 1 organization" in result.stderr and org(2) in result.stderr

    gateway.left = [left(at_least=True)]
    result = run("stop-changes", "--stop-id", STOP, "--oid", org(1))
    assert "What stays behind: at least 0 changes by at least 0 runs. Hosts that stay isolated: at least 0." in result.stderr
    assert "Nothing stays behind" not in result.stderr


def test_each_run_that_needs_a_person_says_what_it_is_about(gateway):
    host = {"sid": org(91), "from": "event"}
    gateway.attention = [look(
        needs("failed", 1500, 1, about={"subject": "Isolate \u202egnp\u009b2J", "subject_from": "workflow", "sensor": host}),
        needs("failed", 1400, 1, about={"sensor": {**host, "hostname": "ws-14\u202e"}}),
        needs("failed", 1300, 1, about={"sensor": host}), needs("failed", 1200, 1),
    )]
    result = run("attention", "--since-ms", "1000", output="table")
    assert result.exit_code == 0, result.stderr
    assert "\u202e" not in result.stdout and "\u009b" not in result.stdout
    shown = [re.search(r"1970-01-01 00:00:01 +(.+?)  +contain ", line) for line in result.stdout.splitlines()]
    assert [found[1] for found in shown if found] == [
        "Isolate \\U0000202Egnp\\x9b2J", "ws-14\\U0000202E", org(91), "-",
    ]


def test_the_other_pages_are_asked_for_as_the_first_was(sdk, gateway):  # noqa: F811
    """The cursor belongs to the arguments as they were sent, and keeps the time that the service chose"""
    gateway.attention = [look(needs("failed", 1500, 1), cursor="c1"), look(later=True)]
    assert len(list(sdk.fleet_attention_pages(workflow="contain"))) == 2
    assert gateway.sent("attention") == [{"workflow": "contain"}, {"workflow": "contain", "cursor": "c1"}]


@pytest.mark.parametrize("counted, totals, said", [
    (["waiting"], {"waiting": 3, "at_least": False}, "3 waiting for a person."),
    (["failed", "unclear"], {"failed": 0, "unclear": 2, "at_least": True},
     "at least 0 failed since 1970-01-01 00:00:01 UTC, at least 2 with an outcome that nobody knows."),
])
def test_a_kind_that_was_not_counted_has_no_number(gateway, sdk, counted, totals, said):  # noqa: F811
    page = look(totals=totals, orgs=[{"oid": org(1), **totals}])
    gateway.attention = [page, page]
    assert sdk.fleet_attention(count_kinds=counted)["totals"] == totals
    assert gateway.sent("attention") == [{"count_kinds": counted}]
    # An answer without a number that was asked for is not one.
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention()
    # Nor is one where only an organization lacks it.
    gateway.attention = [look(orgs=[{"oid": org(1), **totals}])]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention()
    assert fleet._attention_lines(page[1], 0) == [said]


def test_nothing_is_counted_on_request(gateway, sdk):  # noqa: F811
    page = look(needs("failed", 1500, 1))[1]
    plain = {k: v for k, v in page.items() if k not in ("totals", "orgs")}
    gateway.attention = [(200, plain)]
    assert sdk.fleet_attention(count_kinds=[]) == plain and gateway.sent("attention") == [{"count_kinds": []}]
    assert fleet._attention_lines(plain, 0) == []
    for wrong in (["other"], ["failed", "failed"]):
        with pytest.raises(ValueError, match="count_kinds are failed, waiting, unclear, waiting_for_sandbox, start_limit and rule_fault"):
            sdk.fleet_attention(count_kinds=wrong)


def test_a_walk_that_took_too_long_starts_again(gateway):
    stale = refused(400, "invalid", reason_code="REQUEST_INVALID", field="cursor")
    gateway.attention = [look(needs("failed", 1500, 1), cursor="c1"), stale]
    result = run("attention", "--since-ms", "1000", "--all")
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and len(shown["items"]) == 1 and "cursor" not in shown and shown["ok"] is False
    assert "Read it again from the start, without --cursor." in result.stderr and "--cursor=" not in result.stderr


def test_a_page_that_a_region_did_not_answer_for_is_asked_for_again(gateway):
    down = [(2, "SITE_UNAVAILABLE")]
    gateway.attention = [
        look(needs("failed", 1500, 1), cursor="c1"),
        # The rows of organization 2 are only in this page: the next one starts after them.
        look(unknown=down, cursor="c2", later=True), look(needs("waiting", 1100, 2), cursor="c3", later=True), look(later=True),
    ]
    result = run("attention", "--since-ms", "1000", "--all")
    assert result.exit_code == 0 and len(json.loads(result.stdout)["items"]) == 2
    assert [form.get("cursor") for form in gateway.sent("attention")] == [None, "c1", "c1", "c3"]
    assert gateway.waits == [1]


def test_what_nobody_knows_is_named_and_fails(gateway):
    gateway.attention = [
        *[look(unknown=[(2, "SITE_UNAVAILABLE"), (3, "NOT_SUPPORTED")], cursor="c1")] * 4, look(later=True),
    ]
    result = run("attention", "--since-ms", "1000", "--all")
    assert result.exit_code == 3 and gateway.waits == [1, 2, 4]
    assert [row["oid"] for row in json.loads(result.stdout)["unknown"]] == [org(2), org(3)]
    assert f"Nothing is known of 2 organizations, whose region did not answer or cannot tell: {org(2)}, {org(3)}" in result.stderr
    assert "at least 1 failed since" in result.stderr and "nobody knows. Not counted: 2 organizations." in result.stderr


def test_where_workflows_is_not_open_no_run_needs_a_person(gateway):
    gateway.attention = [look(unknown=[(2, "NOT_OPEN")])]
    result = run("attention", "--since-ms", "1000", "--group", GROUP)
    assert result.exit_code == 0 and "Nothing is known" not in result.stderr and not gateway.waits
    assert f"Workflows is not open in the region of 1 organization: {org(2)}" in result.stderr
    gateway.attention = [look(unknown=[(2, "NOT_OPEN"), (3, "NOT_SUPPORTED")])]
    result = run("attention", "--since-ms", "1000", "--group", GROUP)
    assert result.exit_code == 3 and f"Nothing is known of 1 organization, whose region did not answer or cannot tell: {org(3)}" in result.stderr


@pytest.mark.parametrize("bad", [{}, {"at_least": None}, {"at_least": 1}])
def test_the_numbers_of_a_list_say_whether_counting_stopped(sdk, gateway, bad):  # noqa: F811
    gateway.attention = [look(totals={"failed": 0, "waiting": 0, "unclear": 0, **bad})]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention()


def test_going_on_with_a_list(gateway, monkeypatch):
    monkeypatch.setattr("time.time", lambda: 10 * 86400)
    gateway.attention = [look(needs("failed", 1500, 1), cursor="c 1")]
    result = run("attention", "--since", "7d", "--kind", "failed", "--workflow", "contain")
    since = 3 * 86400 * 1000
    assert result.exit_code == 0
    assert f"There is more: add --all, or repeat the command with --since-ms {since} --cursor='c 1'" in result.stderr
    assert gateway.sent("attention") == [{"since_ms": since, "kinds": ["failed"], "workflow": "contain"}]
    for args, said in (
        (("--since", "31d"), "at most 30 days"), (("--cursor", "c"), "goes with the --since-ms"),
        (("--since", "1h", "--since-ms", "5"), "give --since or --since-ms"),
    ):
        bad = run("attention", *args)
        assert bad.exit_code == 4 and said in bad.stderr
    assert len(gateway.sent("attention")) == 1


def test_a_list_that_breaks_off_keeps_what_it_has(gateway):
    gateway.attention = [look(needs("failed", 1500, 1), cursor="c1"), refused(429, "budget_exceeded")]
    result = run("attention", "--since-ms", "1000", "--all")
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and shown["ok"] is False and len(shown["items"]) == 1
    assert "repeat the command with --since-ms 1000 --cursor=c1" in result.stderr


OTHER = "b" * 64


def test_the_wait_that_ends_first_is_at_the_top(gateway):
    first = needs("waiting", 1200, 1, expires_at_ms=9000)
    gateway.attention = [
        look(first, needs("waiting", 1900, 2, expires_at_ms=9500), cursor="c1"), look(later=True, cursor="c2"),
        # The first wait of this run was answered meanwhile: it comes again with the end of the next one.
        look(needs("waiting", 1100, 3, expires_at_ms=9900), {**first, "expires_at_ms": 86400000}, later=True),
    ]
    result = run("attention", "--since-ms", "1000", "--ends-first", "--all", output="table")
    assert result.exit_code == 0, result.stderr
    asked = {"since_ms": 1000, "kinds": ["waiting"], "order": "ends_first"}
    assert gateway.sent("attention") == [asked, {**asked, "cursor": "c1"}, {**asked, "cursor": "c2"}]
    rows = [line for line in result.stdout.splitlines() if "Tenant" in line]
    assert [re.search(r"Tenant \d", line)[0] for line in rows] == ["Tenant 2", "Tenant 3", "Tenant 1"]
    assert "ends (UTC)" in result.stdout and "1970-01-02 00:00:00" in rows[2] and "until" not in result.stdout


def test_the_longest_wait_for_a_sandbox_is_at_the_top(gateway, sdk):  # noqa: F811
    kind = "waiting_for_sandbox"
    first = needs(kind, 1200, 1)
    counts = {"failed": 0, "waiting": 0, "unclear": 0, kind: 3}
    gateway.attention = [
        look(first, needs(kind, 1900, 2), cursor="c1", orgs=[{"oid": org(1), **counts}], totals={**counts, "at_least": False}),
        # Its first wait ended meanwhile, and the run waits for the next sandbox.
        look(needs(kind, 2100, 3), {**first, "at_ms": 86400000}, later=True, incomplete=[{"oid": org(3)}]),
    ]
    result = run("attention", "--since-ms", "1000", "--longest-wait", "--all", output="table")
    asked = {
        "since_ms": 1000, "kinds": [kind], "order": "longest_wait", "count_kinds": ["failed", "waiting", "unclear", kind],
    }
    assert gateway.sent("attention") == [asked, {**asked, "cursor": "c1"}]
    rows = [line for line in result.stdout.splitlines() if "Tenant" in line]
    assert [re.search(r"Tenant \d", line)[0] for line in rows] == ["Tenant 2", "Tenant 3", "Tenant 1"]
    # The usual order reads the same steps, so it is no way to see more of them.
    assert result.exit_code == 4 and "1 organization has more waiting steps than one list reads" in result.stderr
    assert "without --longest-wait" not in result.stderr
    gateway.attention = [look(needs(kind, 1900, 1), needs(kind, 1200, 2))]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention(kinds=[kind], order="longest_wait", count_kinds=[])


def test_the_approvals_that_only_others_can_decide(gateway):
    waits = {"approval": 5, "approval_on_caller": 2, "approval_on_others": 3, "answer": 0, "signal": 0}
    counts = {"failed": 0, "waiting": 5, "unclear": 0}
    gateway.attention = [look(orgs=[{"oid": org(1), **counts, "waiting_for": waits}], totals={**counts, "at_least": False})]
    said = run("attention", "--since-ms", "1000").stderr
    assert "They wait: 5 for an approval (3 of them only others can decide)." in said


def test_the_runs_with_an_unknown_outcome_can_wait_for_an_approval_too(gateway):
    waits = {"approval": 1, "approval_on_caller": 1, "approval_on_others": 0, "answer": 0, "signal": 0}
    counts = {"failed": 0, "waiting": 0, "unclear": 2}
    orgs = [{"oid": org(1), **counts, "unclear_waiting_for": waits}]
    gateway.attention = [look(orgs=orgs, totals={**counts, "at_least": False})]
    said = run("attention", "--since-ms", "1000").stderr
    assert "Those with an outcome that nobody knows wait too: 1 for an approval. A run can" in said and "They wait" not in said
    # A region that does not say it yet.
    orgs.append({"oid": org(2), **counts})
    gateway.attention = [look(orgs=orgs, totals={**counts, "unclear": 4, "at_least": False})]
    assert "nobody knows wait too, at least: 1 for an approval." in run("attention", "--since-ms", "1000").stderr


@pytest.mark.parametrize("lost, said", [
    ((1, 0), "Of the workflows with starts that wait or were lost, 1 lost some. The others only have some that wait."),
    ((0, 0), "were lost, 0 lost some."), ((2, None), "were lost, at least 2 lost some."), ((None, None), None),
])
def test_how_many_workflows_lost_starts(gateway, lost, said):
    counts = {"failed": 0, "waiting": 0, "unclear": 0, "start_limit": 2}
    orgs = [{"oid": org(n), **counts, **({} if k is None else {"start_limit_lost": k})} for n, k in enumerate(lost, 1)]
    gateway.attention = [look(orgs=orgs, totals={**counts, "start_limit": 4, "at_least": False})]
    shown = run("attention", "--since-ms", "1000", "--kind", "start_limit").stderr
    assert said in shown if said else "lost some" not in shown


def test_a_list_says_at_which_step_a_run_failed(gateway, monkeypatch):
    at = {"step_id": "isolate", "use": "extension.call@1"}
    gateway.attention = [look(needs("failed", 1500, 1, reason="extension_refused", failed_at=at))]
    assert "failed (extension_refused) at isolate" in run("attention", "--since-ms", "1000", output="table").stdout
    row = {"oid": org(1), "workflow": "contain", "package_sha256": ID, "state": "ready", "last_run_ms": 1000, "last_state": "failed"}
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": [{**row, "last_failed_at": at}]}))
    assert "00:00:01 failed at isolate" in run("status", "--workflow", "contain", "--health", output="table").stdout


def test_one_row_for_each_workflow_that_fails(gateway):
    totals = {"failed": 130, "waiting": 0, "unclear": 0, "at_least": False, "workflows": 2}
    gateway.attention = [
        look(needs("failed", 1500, 1, runs=100, runs_at_least=True), cursor="c1", totals=totals),
        look(needs("failed", 1400, 1, workflow="triage", run_id=OTHER, runs=3), later=True),
    ]
    pages = list(gateway.attention)
    result = run("attention", "--since-ms", "1000", "--by-workflow", "--kind", "failed", "--all", output="table")
    assert result.exit_code == 0, result.stderr
    assert gateway.sent("attention")[0] == {"since_ms": 1000, "kinds": ["failed"], "by_workflow": True}
    assert re.search(r"failed +100\+ .+contain ", result.stdout) and re.search(r"failed +3 .+triage ", result.stdout)
    assert "The failed runs are of 2 workflows" in result.stderr
    totals["workflows_at_least"] = True
    gateway.attention = pages
    assert "of at least 2 workflows" in run("attention", "--since-ms", "1000", "--by-workflow").stderr


@pytest.mark.parametrize("flag, kind, missing", [
    ("--ends-first", "waiting", "a wait that ends sooner"), ("--by-workflow", "failed", "a workflow that fails"),
])
def test_a_list_that_may_miss_the_top_says_where(gateway, flag, kind, missing):
    more = {"incomplete": [{"oid": org(1), "name": "Tenant 1"}]}
    late = {"incomplete": [{"oid": org(3)}]}
    gateway.attention = [look(cursor="c1", **more), look(later=True, **late)]
    result = run("attention", "--since-ms", "1000", flag, "--all")
    assert result.exit_code == 4 and json.loads(result.stdout)["incomplete"] == [*more["incomplete"], *late["incomplete"]]
    assert f"2 organizations have more runs than one list reads, and {missing} may be missing" in result.stderr
    assert f"Tenant 1 ({org(1)}), {org(3)}" in result.stderr and f"--kind {kind} --all without {flag}" in result.stderr

    # And a region that cannot tell.
    unknown = [{"oid": org(2), "reason": "NOT_SUPPORTED"}]
    status, page = look(**late)
    gateway.attention = [(status, {**page, "unknown": unknown})]
    result = run("attention", "--since-ms", "1000", flag)
    assert result.exit_code == 3 and json.loads(result.stdout)["unknown"] == unknown
    assert f"Nothing is known of 1 organization, whose region did not answer or cannot tell: {org(2)}" in result.stderr


@pytest.mark.parametrize("answer", [
    (400, {"error": "invalid fleet request: unknown or mistyped field"}),
    refused(400, "invalid", field="order", reason_code="REQUEST_INVALID"),
])
def test_an_older_service_does_not_know_the_order(gateway, answer):
    gateway.attention = [answer]
    result = run("attention", "--since-ms", "1000", "--ends-first")
    said = json.loads(result.stderr)
    assert result.exit_code == 4 and said["error_code"] == "invalid"
    assert said["hint"] == "This service may not know --ends-first yet. Use --kind waiting without it."


def test_an_order_is_for_one_kind(gateway, sdk):  # noqa: F811
    for args, said in (
        (("--ends-first", "--by-workflow"), "give one of --ends-first, --longest-wait and --by-workflow"),
        (("--ends-first", "--longest-wait"), "give one of --ends-first, --longest-wait and --by-workflow"),
        (("--longest-wait", "--kind", "waiting"), "--longest-wait is only for --kind waiting_for_sandbox"),
        (("--ends-first", "--kind", "failed"), "--ends-first is only for --kind waiting"),
        (("--by-workflow", "--kind", "failed", "--kind", "waiting"), "--by-workflow is only for --kind failed"),
    ):
        result = run("attention", *args)
        assert result.exit_code == 4 and said in result.stderr
    for query in (
        {"order": "ends_first"}, {"order": "ends_first", "kinds": ["waiting", "failed"]}, {"order": "oldest"},
        {"order": "longest_wait"}, {"order": "longest_wait", "kinds": ["waiting"]},
        {"by_workflow": True}, {"by_workflow": True, "kinds": ["waiting"]},
    ):
        with pytest.raises(ValueError):
            sdk.fleet_attention(**query)
    assert not gateway.calls


@pytest.mark.parametrize("query, items", [
    ({"kinds": ["waiting"], "order": "ends_first"}, [needs("waiting", 5, 1)]),
    ({"kinds": ["waiting"], "order": "ends_first"}, [
        needs("waiting", 9, 1, expires_at_ms=20), needs("waiting", 5, 1, expires_at_ms=10),
    ]),
    ({"kinds": ["failed"], "by_workflow": True}, [needs("failed", 5, 1)]),
    ({"kinds": ["failed"], "by_workflow": True}, [needs("failed", 5, 1, runs=0)]),
    ({"kinds": ["failed"], "by_workflow": True}, [
        needs("failed", 9, 1, runs=2), needs("failed", 5, 1, runs=2, run_id=OTHER),
    ]),
])
def test_a_page_in_another_order_is_refused(gateway, sdk, query, items):  # noqa: F811
    gateway.attention = [look(*items)]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention(**query)


def test_waits_for_a_sandbox_come_only_when_they_are_asked_for(gateway, sdk):  # noqa: F811
    kind = "waiting_for_sandbox"
    counts = {"failed": 1, "waiting": 0, "unclear": 0, kind: 2}
    page = look(
        needs(kind, 9000, 1), needs(kind, 5000, 2), orgs=[{"oid": org(1), **counts}], totals={**counts, "at_least": True},
        incomplete=[{"oid": org(2)}],
    )
    gateway.attention = [page, page]
    result = run("attention", "--since-ms", "1000", "--kind", kind)
    # The numbers have the usual kinds too, as they have with any other --kind.
    counted = ["failed", "waiting", "unclear", kind]
    assert gateway.sent("attention") == [{"since_ms": 1000, "kinds": [kind], "count_kinds": counted}]
    assert result.exit_code == 4 and json.loads(result.stdout)["items"] == page[1]["items"]
    assert "at least 1 failed since" in result.stderr
    assert "at least 2 waiting for a sandbox for more than 5 minutes." in result.stderr
    assert "1 organization has more waiting steps than one list reads" in result.stderr and org(2) in result.stderr
    mixed = run("attention", "--since-ms", "1000", "--kind", "failed", "--kind", kind)
    assert gateway.sent("attention")[-1] == {
        "since_ms": 1000, "kinds": ["failed", kind], "count_kinds": counted,
    }
    assert mixed.exit_code == 4 and mixed.stderr == result.stderr
    # The older kinds are first, and a service gives this one to nobody who did not name it.
    gateway.attention = [look(needs("unclear", 1, 1), needs(kind, 9000, 1)), look(needs(kind, 9000, 1))]
    assert len(sdk.fleet_attention(kinds=[kind, "unclear"])["items"]) == 2
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention()


LIMITS = [{"limit": "max_starts_per_hour", "waiting": 7, "since_ms": 5000, "expired_last_hour": 2}]


def over(at, n, workflow="contain"):
    """A workflow whose alerts wait to start a run"""
    return {"oid": org(n), "name": f"Tenant {n}", "kind": "start_limit", "workflow": workflow, "at_ms": at, "limits": LIMITS}


def test_workflows_whose_alerts_wait_for_a_limit_have_no_run(gateway, sdk):  # noqa: F811
    kind = "start_limit"
    counts = {"failed": 1, "waiting": 0, "unclear": 0, kind: 1}
    page = look(
        over(9000, 1), orgs=[{"oid": org(1), **counts}], totals={**counts, "at_least": False}, incomplete=[{"oid": org(2)}],
    )
    gateway.attention = [page, page]
    result = run("attention", "--since-ms", "1000", "--kind", kind)
    assert gateway.sent("attention") == [
        {"since_ms": 1000, "kinds": [kind], "count_kinds": ["failed", "waiting", "unclear", kind]}
    ]
    assert result.exit_code == 4 and json.loads(result.stdout)["items"] == [over(9000, 1)]
    assert "1 workflow with starts that wait or were lost." in result.stderr
    assert "1 organization has more workflows with starts that wait or were lost than one list reads, and one of them may be missing" in result.stderr
    table = run("attention", "--since-ms", "1000", "--kind", kind, output="table")
    assert "7 waiting since 1970-01-01 00:00:05 UTC, 2 lost" in " ".join(table.stdout.split())
    more = look(over(8000, 1), over(8000, 2), later=True)
    gateway.attention = [look(over(9000, 2), orgs=[{"oid": org(1), **counts}], totals={**counts, "at_least": False}, cursor="c1"), more]
    walk = run("attention", "--since-ms", "1000", "--kind", kind, "--all")
    assert walk.exit_code == 0 and json.loads(walk.stdout)["items"] == [over(9000, 2), over(8000, 1), over(8000, 2)]
    counts["waiting_for_sandbox"] = 0
    gateway.attention = [look(
        orgs=[{"oid": org(1), **counts}], totals={**counts, "at_least": False}, incomplete=[{"oid": org(2)}],
    )]
    both = run("attention", "--since-ms", "1000", "--kind", kind, "--kind", "waiting_for_sandbox")
    assert gateway.sent("attention")[-1]["count_kinds"] == ["failed", "waiting", "unclear", "waiting_for_sandbox", kind]
    assert "has more waiting steps or workflows with starts that wait or were lost than one list reads" in both.stderr


FAULTS = [
    {"reason": "input_invalid", "last_hour": "12", "last_ms": 9000, "rule": "general.to-contain", "inputs": ["host"]},
    {"reason": "a_later_reason", "last_hour": "1", "last_ms": 8000, "inputs": ["user"]},
]


def fault(at, n, workflow="contain"):
    """A workflow that a D&R rule could not start"""
    row = {k: v for k, v in over(at, n, workflow).items() if k != "limits"}
    return {**row, "kind": "rule_fault", "rule_faults": FAULTS}


def test_workflows_that_a_rule_could_not_start_have_no_run(gateway, sdk):  # noqa: F811
    kind = "rule_fault"
    counts = {"failed": 0, "waiting": 0, "unclear": 0, "start_limit": 1, kind: 2}
    page = look(
        over(5000, 1), fault(9000, 1), fault(9000, 2), orgs=[{"oid": org(1), **counts}],
        totals={**counts, "at_least": False}, incomplete=[{"oid": org(2)}],
    )
    gateway.attention = [page, page]
    named = ("--since-ms", "1000", "--kind", kind, "--kind", "start_limit")
    result = run("attention", *named)
    # The service lists the kinds in its own order, whatever the order of the options.
    assert result.exit_code == 4 and json.loads(result.stdout)["items"] == page[1]["items"]
    assert gateway.sent("attention")[0]["count_kinds"] == ["failed", "waiting", "unclear", "start_limit", kind]
    assert "1 workflow with starts that wait or were lost, 2 workflows that a D&R rule could not start." in result.stderr
    assert (
        "has more workflows with starts that wait or were lost or workflows that a rule could not start than one list reads, and one of them "
        "may be missing"
    ) in result.stderr
    table = " ".join(run("attention", *named, output="table").stdout.split())
    assert (
        "12 because the workflow does not take the value of these inputs: host (input_invalid), the last at 1970-01-01 00:00:09 "
        "UTC by rule general.to-contain"
    ) in table
    assert "1 because a_later_reason: user, the last at 1970-01-01 00:00:08 UTC by a rule of another organization" in table
    without = {k: v for k, v in fault(9000, 1).items() if k != "rule_faults"}
    for row in ({**fault(9000, 1), "run_id": ID}, without, {**without, "limits": LIMITS}, {**without, "rule_faults": []}):
        gateway.attention = [look(row)]
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.fleet_attention(kinds=[kind])


def test_the_order_of_workflows_at_a_limit_is_by_the_hash_of_their_name(gateway, sdk):  # noqa: F811
    names = sorted(("contain", "triage", "close"), key=lambda name: hashlib.sha256(name.encode()).hexdigest())
    assert names != sorted(names)
    rows = [over(5000, 1, name) for name in names]
    gateway.attention = [look(*rows)]
    assert sdk.fleet_attention(kinds=["start_limit"])["items"] == rows
    run_id = {**over(5000, 1), "run_id": ID}
    without = {k: v for k, v in needs("failed", 5000, 1).items() if k != "run_id"}
    for kinds, items in ((["start_limit"], rows[::-1]), (["start_limit"], [run_id]), (["failed"], [without]), (None, rows)):
        gateway.attention = [look(*items)]
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.fleet_attention(kinds=kinds)


def test_a_page_names_only_organizations_that_were_asked_for(gateway, sdk):  # noqa: F811
    gateway.attention = [look(incomplete=[{"oid": org(3)}])]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention(kinds=["failed"], by_workflow=True, oids=[org(1)])


@pytest.mark.parametrize("page", [
    look(needs("waiting", 5, 1)), look(needs("failed", 5, 1), needs("failed", 9, 1)), look(needs("failed", 5, 4)),
    look(needs("failed", 5, 1), cursor="c0"), look(needs("failed", 5, 1, workflow="other")),
])
def test_an_attention_page_is_bound_to_its_request(gateway, sdk, page):  # noqa: F811
    gateway.attention = [page]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention(kinds=["failed"], workflow="contain", oids=[org(1)], cursor="c0", since_ms=1)


# ---- the state of the fleet ----


@pytest.mark.parametrize("all_pages", [(), ("--all",)])
@pytest.mark.parametrize("reasons, code, unread", [
    (("NOT_OPEN",), 0, 0), (("NOT_SUPPORTED",), 3, 1), (("SITE_UNAVAILABLE",), 3, 1), (("ORG_NOT_IN_REGION",), 3, 1),
    (("SOMETHING_NEW",), 3, 1), (("NOT_OPEN", "NOT_SUPPORTED"), 3, 1),
])
def test_a_status_that_nobody_read_is_not_complete(gateway, monkeypatch, reasons, code, unread, all_pages):
    rows = [{"oid": org(n), "workflow": "contain", "state": "unknown", "reason": reason} for n, reason in enumerate(reasons, 2)]
    ready = {"oid": org(1), "workflow": "contain", "package_sha256": ID, "state": "ready"}
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": [ready, *rows], **reach()}))
    result = run("status", "--workflow", "contain", "--group", GROUP, *all_pages)
    assert result.exit_code == code and json.loads(result.stdout)["items"] == [ready, *rows]
    said = f"The list is not complete for 1 organization, whose region did not answer or cannot tell: {rows[-1]['oid']}"
    assert (said in result.stderr) == bool(unread)
    closed = f"Workflows is not open in the region of 1 organization: {org(2)}"
    assert (closed in result.stderr) == ("NOT_OPEN" in reasons)


def test_the_last_run_and_the_stop_of_every_organization(gateway, monkeypatch, sdk):  # noqa: F811
    stop = {"stop_id": STOP, "scope": "workflow", "by": "u1", "by_label": "ana@provider.example", "reason": "wrong‮", "at_ms": 1000}
    ready = {"workflow": "contain", "package_sha256": ID, "state": "ready"}
    items = [
        {**ready, "oid": org(1), "name": "Tenant 1", "last_run_ms": 1000, "last_state": "failed", "open_alerts": 2, "stop": stop,
         "day_counted_since_ms": 1000, "starts_last_day": 41, "failures_last_day": 1},
        {**ready, "oid": org(2), "health_withheld": True, "stop": stop}, {"oid": org(3), "workflow": "contain", "state": "unknown", "reason": "SITE_UNAVAILABLE"},
        {**ready, "oid": org(4), "open_alerts": 0, "day_counted_since_ms": 1000, "starts_last_day": 1, "failures_last_day": 0},
        {**ready, "oid": org(5), "day_counted_since_ms": 1000, "starts_last_day": 1200, "failures_last_day": 0, "last_day_at_least": True},
    ]
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": items}))
    result = run("status", "--workflow", "contain", "--health", output="table")
    assert result.exit_code == 3, result.stderr
    assert gateway.calls[0][2] == {"workflow": "contain", "health": True}
    rows = [re.split(r" {2,}", line) for line in result.stdout.splitlines()]
    assert ["Tenant 1", "contain", "ready", "1970-01-01 00:00:01 failed", "41 starts, 1 failed", "2"] == rows[2][:6]
    assert [row[4] for row in rows[3:7]] == ["-", "-", "1 start, 0 failed", "1200+ starts, 0+ failed"]
    assert [row[3] for row in rows[3:6]] == ["needs workflow.run.get", "not known", "-"]
    assert result.stderr.count("is stopped") == 1
    assert "contain is stopped in 2 organizations since 1970-01-01 00:00:01 UTC by ana@provider.example: wrong\\U0000202E" in result.stderr
    assert "‮" not in result.output and f"fleet lift --stop-id {STOP}" in result.stderr


def test_the_workflows_with_a_tag(gateway, monkeypatch, sdk):  # noqa: F811
    row = {
        "oid": org(1), "workflow": "contain", "package_sha256": ID, "state": "ready", "description": "Contains a host",
        "tags": ["tier-1", "soc"], "tags_more": True,
    }
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": [row]}))
    result = run("status", "--tag", "tier-1")
    assert result.exit_code == 0 and json.loads(result.stdout)["items"] == [row], result.stderr
    assert gateway.calls[0][2] == {"tag": "tier-1"}
    calls = len(gateway.calls)
    with pytest.raises(ValueError):
        sdk.fleet_activations(tag="")
    assert len(gateway.calls) == calls


def test_the_connections_that_cannot_sign_in_of_every_organization(gateway, monkeypatch):
    ready = {"workflow": "contain", "package_sha256": ID, "state": "ready", "open_alerts": 0}
    items = [
        {**ready, "oid": org(1), "name": "Tenant\u202e 1", "connection_problems": {"count": 2, "code": "token_refused"}},
        {**ready, "oid": org(2)},
        {**ready, "oid": org(3), "connection_problems": {"count": 1, "code": "a_later_code"}},
    ]
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": items}))
    result = run("status", "--health")
    assert result.exit_code == 0 and json.loads(result.stdout)["items"] == items
    assert (
        f"contain in Tenant\\U0000202E 1 ({org(1)}): 2 connections cannot sign in. "
        "One of them: its token service refused the client (token_refused)\n"
        f"contain in {org(3)}: 1 connection cannot sign in: a_later_code\n"
        "limacharlie --oid OID workflow health get NAME says which connections."
    ) in result.stderr
    rows = [re.split(r" {2,}", line) for line in run("status", "--health", output="table").stdout.splitlines()]
    at = rows[0].index("cannot sign in")
    assert [row[at] for row in rows[2:5]] == ["2 (token_refused)", "-", "1 (a_later_code)"]
    # Nobody read an unknown organization, so it has none.
    unread = {"oid": org(1), "workflow": "contain", "state": "unknown", "reason": "SITE_UNAVAILABLE"}
    items[:] = [{**unread, "connection_problems": {"count": 1, "code": "token_refused"}}]
    assert "invalid_response" in run("status", "--workflow", "contain", "--health").stderr
    # The column is not there when no organization has one, and many are counted.
    items[:] = [{**ready, "oid": org(1)}]
    result = run("status", "--health", output="table")
    assert "sign in" not in result.output
    items[:] = [{**ready, "oid": org(n), "connection_problems": {"count": 1, "code": "token_refused"}} for n in range(1, 8)]
    result = run("status", "--health")
    assert result.stderr.count("1 connection cannot sign in") == 5
    assert "2 more workflows have connections that cannot sign in: see connection_problems" in result.stderr


def test_an_organization_on_another_release_is_behind(gateway, monkeypatch):
    rows = [
        {"oid": org(n), "name": f"Tenant {n}", "workflow": "contain", "package_sha256": package, "state": "ready"}
        for n, package in ((1, ID), (2, OLD), (3, ID))
    ]
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": rows, **reach()}))
    # Two releases at once say so, also to somebody who does not ask.
    noted = run("status", "--workflow", "contain", "--group", GROUP)
    assert noted.exit_code == 0 and "contain runs from 2 packages here: --expect PACKAGE_SHA256 names who is not on it" in noted.stderr
    asked = ("status", "--workflow", "contain", "--group", GROUP, "--expect", ID)
    result = run(*asked)
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and shown["behind_count"] == 1
    assert [row.get("behind", False) for row in shown["items"]] == [False, True, False]
    assert f"1 organization on another package than {ID[:12]}: Tenant 2 ({org(2)})" in result.stderr
    assert f"{OLD[:12]} (behind)" in run(*asked, output="table").stdout
    rows.pop(1)
    # Nobody is behind, and the organizations without the workflow are not hidden.
    result = run(*asked)
    assert result.exit_code == 0 and json.loads(result.stdout)["behind_count"] == 0
    assert "contain is not in 3 of the 5 organizations that were asked" in result.stderr
    # A policy that is off still names its last package, and nothing runs from that.
    rows.append({
        "oid": org(4), "workflow": "contain", "package_sha256": OLD, "state": "disabled", "disabled_because": "turned_off",
    })
    assert run(*asked).exit_code == 0 and "2 packages" not in run("status", "--workflow", "contain", "--group", GROUP).stderr


def test_an_organization_whose_update_waits_still_runs_the_package_before(gateway, monkeypatch):
    before = {"release_sha256": OLD, "package_sha256": OLD, "since_ms": 5000, "state": "ready"}
    row = {"workflow": "contain", "package_sha256": ID, "state": "ready"}
    waits = {**row, "state": "awaiting_review", "waiting_since_ms": 7000}
    rows = [
        {**row, "oid": org(1)}, {**waits, "oid": org(2), "name": "Tenant 2", "standing": before},
        # Only the policy changed here: the package that goes on is the expected one.
        {**waits, "oid": org(3), "standing": {**before, "package_sha256": ID}},
        {**waits, "oid": org(4)},
    ]
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": rows, **reach()}))
    asked = ("status", "--workflow", "contain", "--group", GROUP, "--expect", ID)
    result = run(*asked)
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and shown["behind_count"] == 1
    assert [row.get("behind", False) for row in shown["items"]] == [False, True, False, False]
    assert (
        f"1 organization still on the package before {ID[:12]}, because nobody approved the update: Tenant 2 ({org(2)})"
        in result.stderr
    )
    assert "on another package" not in result.stderr and "2 of these are updates that nobody approved" in result.stderr
    table = run(*asked, output="table").stdout
    assert table.count(f"{ID[:12]} (not approved, behind)") == table.count(f"{ID[:12]} (not approved)") == 1
    assert next(line for line in table.splitlines() if "behind)" in line).count("Tenant 2") == 1
    assert "contain runs from 2 packages here" in run("status", "--workflow", "contain").stderr


@pytest.mark.parametrize("known", [{"waiting_since_ms": 7000}, {"standing": {
    "release_sha256": OLD, "package_sha256": OLD, "since_ms": 5000, "state": "ready",
}}])
def test_an_organization_that_nobody_read_has_no_update_that_waits(gateway, monkeypatch, known):
    row = {"oid": org(1), "workflow": "contain", "state": "unknown", "reason": "SITE_UNAVAILABLE", **known}
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": [row]}))
    result = run("status", "--workflow", "contain")
    assert result.exit_code == 1 and "invalid_response" in result.stderr


def test_a_named_organization_without_the_workflow_is_behind_too(gateway, monkeypatch):
    rows = [{"oid": org(1), "name": "Tenant 1", "workflow": "contain", "package_sha256": ID, "state": "ready"}]
    answer = {"items": rows, **reach(3, (4,))}
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, answer))
    asked = ("status", "--workflow", "contain", "--expect", ID, *(a for n in (1, 2, 3, 4) for a in ("--oid", org(n))))
    result = run(*asked)
    shown = json.loads(result.stdout)
    # The one that nobody asked, for lack of the permission, is said to be that and not to lack the workflow.
    assert result.exit_code == 4 and shown["behind_count"] == 0 and shown["missing"] == [org(2), org(3)]
    assert f"2 organizations without contain: {org(2)}, {org(3)}" in result.stderr
    # Not when the service names only some of those that it left out, and not before the last page.
    for more in ({"asked": 2, "not_allowed_count": 2}, {"cursor": "next"}):
        monkeypatch.setattr(gateway, "answer", lambda path, form, more=more: (200, {**answer, **more}))
        result = run(*asked)
        assert "missing" not in json.loads(result.stdout) and "without contain" not in result.stderr
    # In a group nobody knows whether each one should have it.
    answer.update(reach(5))
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, answer))
    result = run("status", "--workflow", "contain", "--expect", ID, "--group", GROUP, "--oid", org(2))
    assert result.exit_code == 0 and "contain is not in 4 of the 5 organizations" in result.stderr


@pytest.mark.parametrize("args, said", [
    (("--expect", ID), "--expect goes with --workflow"),
    (("--expect", ID, "--workflow", "contain", "--package", ID), "without --package"),
    (("--expect", ID, "--workflow", "contain", "--tag", "tier-1"), "without --package and --tag"),
    (("--expect", "v2", "--workflow", "contain"), "hash must be a string of 64"),
])
def test_an_expectation_without_effect_is_refused(gateway, args, said):
    result = run("status", *args)
    assert result.exit_code == 4 and said in result.stderr and not gateway.calls


# ---- every organization that you can access ----


def test_a_stop_in_all_organizations_counts_them_shows_the_preview_and_asks(gateway, terminal):
    result = run(*STOP_IT, "--all-orgs", input="n\n")
    assert result.exit_code == 4 and not gateway.stops
    assert "You can access 5 organizations." in result.stderr
    assert "This stops the workflow contain in 5 organizations and ends 15 runs." in result.stderr
    result = run(*STOP_IT, "--all-orgs", input="y\n")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")
    # They are named, so that one that is new meanwhile is not in it by surprise, and the next command is the same.
    assert gateway.sent("stops")[-1]["oids"] == [org(n) for n in range(1, 6)] and "--all-orgs" in result.stderr
    stop_id = document(result)["stop_id"]
    lifted = run("lift", "--stop-id", stop_id, "--reason", "fixed", "--all-orgs", input="y\n")
    assert lifted.exit_code == 0 and outcomes(lifted) == every("lifted")


def test_a_stop_in_all_organizations_never_hides_who_was_left_out(gateway):
    gateway.denied, gateway.reasons = {org(4)}, {org(5): "NOT_SUPPORTED"}
    result = run(*STOP_IT, "--all-orgs", "--yes")
    assert result.exit_code == 4 and outcomes(result) == every("stopped", (org(4), "not_allowed"), (org(5), "unknown"))
    assert f"Tenant 4 ({org(4)})" in result.stderr and f"Tenant 5 ({org(5)})" in result.stderr


@pytest.mark.parametrize("answers", [
    [(502, {"error": "x"})] * 4,
    [None, *[(502, {"error": "x"})] * 4],
    [(200, {"orgs": [{"oid": org(1), "name": "a"}], "total": 9}), (200, {"orgs": None, "total": 9})] * 12,
])
def test_a_part_of_the_organizations_stops_nothing(gateway, answers):
    gateway.failures = answers
    result = run(*STOP_IT, "--all-orgs", "--yes")
    assert result.exit_code == 1 and not gateway.sent("stops") and not gateway.stops
    assert "so nothing was asked or changed in any of them" in result.stderr


def test_all_organizations_and_some_of_them_do_not_go_together(gateway):
    for more in (("--group", GROUP), ("--oid", org(1))):
        result = run(*STOP_IT, "--all-orgs", *more, "--yes")
        assert result.exit_code == 4 and "--all-orgs goes without" in result.stderr and not gateway.calls


# ---- the credentials and the organization of the command itself ----


@pytest.fixture
def account(monkeypatch, tmp_path):
    """The real client and its environment. Only the token service and the gateway are not there"""
    made, minted = Gateway(), []
    monkeypatch.setattr(http, "_http", made)
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    for name in ("LC_OID", "LC_UID", "LC_API_KEY", "LC_CURRENT_ENV", "LC_EPHEMERAL_CREDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LC_CREDS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("LC_NO_JWT_CACHE", "1")
    monkeypatch.setattr(Client, "mint_jwt", lambda self, *, oid=None, **_: minted.append(oid) or "test-only")
    monkeypatch.setattr(Client, "refresh_jwt", lambda self, **_: minted.append(self.oid) or setattr(self, "_jwt", "test-only"))
    made.minted = minted
    # An earlier test may have read the login of the person who runs the tests.
    for forget in (_reset_path_cache, _reset_config_cache):
        forget()
    yield made
    for forget in (_reset_path_cache, _reset_config_cache):
        forget()


NO_ORG = "name an organization of yours: limacharlie --oid ID workflow"


def test_a_fleet_command_needs_no_organization_of_its_own(account, monkeypatch):
    monkeypatch.setenv("LC_API_KEY", "key")
    monkeypatch.setenv("LC_UID", "user")
    result = run(*STOP_IT, "--all-orgs", "--yes")
    assert result.exit_code == 0, result.stderr
    assert outcomes(result) == every("stopped") and set(account.minted) == {"-"}
    account.attention = [look(needs("failed", 1500, 1))]
    assert run("attention").exit_code == 0

    # Every other command does, and says so before it asks for anything.
    account.calls.clear()
    for args in (("status", "get", "contain"), ("run", "list"), ("records", "list", "--table", "t")):
        result = CliRunner(mix_stderr=False).invoke(cli, ["workflow", *args])
        assert result.exit_code == 4 and NO_ORG in result.stderr and not account.calls
    status = {"workflow": "contain", "state": "ready"}
    monkeypatch.setattr(account, "answer", lambda path, form: (200, status))
    result = CliRunner(mix_stderr=False).invoke(cli, ["--oid", org(1), "--output", "json", "workflow", "status", "get", "contain"])
    assert result.exit_code == 0 and json.loads(result.stdout) == status and account.minted[-1] == org(1)


def test_what_is_missing_of_the_credentials_is_said_before_a_request(account, monkeypatch):
    for args in ((*STOP_IT, "--group", GROUP), ("attention",)):
        result = run(*args)
        assert result.exit_code == 4 and "not logged in: run limacharlie auth login" in result.stderr
    # The API key of an organization works in that one only, and does not say which it is.
    monkeypatch.setenv("LC_API_KEY", "key")
    result = run("attention")
    assert result.exit_code == 4 and NO_ORG in result.stderr
    assert not account.calls and not account.minted


def test_a_signed_webhook_needs_no_login(account, monkeypatch, tmp_path):
    for name, data in (("secret", "s" * 32), ("event.json", "{}")):
        (tmp_path / name).write_text(data)

    def webhook(*args):
        return CliRunner(mix_stderr=False).invoke(cli, ["--oid", org(1), "--output", "json", "workflow", "webhook", *args])

    signed = webhook(
        "sign", "contain", "--secret-file", str(tmp_path / "secret"), "--delivery-id", "d1", "--file", str(tmp_path / "event.json"),
    )
    assert signed.exit_code == 0, signed.stderr
    (tmp_path / "signed.json").write_text(signed.stdout)
    receipt = {"state": "accepted", "run_id": ID}
    monkeypatch.setattr(account, "answer", lambda path, form: (202, receipt))
    sent = webhook("send", "--file", str(tmp_path / "signed.json"))
    assert sent.exit_code == 0 and json.loads(sent.stdout) == receipt and not account.minted


# ---- how to reconnect what a stop left isolated ----


def test_a_stop_prints_and_writes_how_to_reconnect_every_host(gateway, tmp_path):
    odd = changed(3, state="unclear")
    odd["change"]["target_sensor"]["hostname"] = "ws\nrm -rf /"
    gateway.left = [left(changed(1), odd, changed(2, isolated=False))]
    path = tmp_path / "reconnect.sh"
    result = run(*STOP_IT, "--group", GROUP, "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 0, result.stderr
    commands = [f"limacharlie --oid {org(n)} endpoint-policy rejoin --sid {org(90 + n)}" for n in (1, 3)]
    assert all(f"  {command}\n" in result.stderr for command in commands)
    assert f"{path} has the commands of all 2 hosts. Nothing was reconnected." in result.stderr
    lines = path.read_text().splitlines()
    assert [line for line in lines if line and not line.startswith("#")] == commands
    assert "NOT COMPLETE" not in path.read_text() and "nobody knows whether it was isolated" in path.read_text()
    assert not any("rejoin" in asked for _, asked, _ in gateway.calls)


def test_a_reason_is_a_code_and_never_a_line_of_the_file(gateway, tmp_path):
    path = tmp_path / "reconnect.sh"
    for args in (("--reconnect-file", str(path)), ()):
        gateway.left = [left(changed(1), unknown=[(2, "x\nrm -rf /")])]
        result = run("stop-changes", "--stop-id", STOP, "--group", GROUP, *args)
        assert result.exit_code == 1 and "invalid_response" in result.stderr and "rm -rf" not in result.stderr + result.stdout
    assert not path.exists()
    # The file escapes it all the same.
    fleet._write_reconnect(click.Context(cli), path, {"unknown": [{"oid": org(2), "reason": "x\nrm -rf /"}]}, True, STOP)
    assert [line for line in path.read_text().splitlines() if line and not line.startswith("#")] == []


@pytest.mark.parametrize("missing, said", [
    ({"unknown": [(2, "SITE_UNAVAILABLE")]}, f"# {org(2)}: not read (SITE_UNAVAILABLE), hosts may be isolated"),
    ({"not_allowed": [4]}, f"# {org(4)}: not read, because you lack workflow.run.get"),
])
def test_a_file_that_may_lack_hosts_says_so(gateway, tmp_path, missing, said):
    gateway.left = [left(changed(1), **missing)] * 5  # a region without an answer is asked again
    path = tmp_path / "reconnect.sh"
    run("stop-changes", "--stop-id", STOP, "--group", GROUP, "--reconnect-file", str(path))
    assert "# NOT COMPLETE: more hosts may be isolated." in path.read_text() and said in path.read_text()


def test_a_reconnect_file_that_fails_later_loses_no_command(gateway, tmp_path, monkeypatch):
    monkeypatch.setattr(fleet, "_LINES", 1)
    monkeypatch.setattr(fleet, "write_file", lambda path, data, **_: (_ for _ in ()).throw(OSError("full")))
    gateway.left = [left(changed(1), changed(2))]
    path = tmp_path / "reconnect.sh"
    result = run(*STOP_IT, "--group", GROUP, "--yes", "--reconnect-file", str(path))
    said = result.stderr
    assert result.exit_code == 4 and set(outcomes(result).values()) == {"stopped"}
    assert f"{path} could not be written. The stop is made all the same." in said and "has the commands of all" not in said
    assert said.count("endpoint-policy rejoin --sid") == 2


def test_a_reconnect_file_that_cannot_be_written_stops_nothing(gateway, tmp_path):
    for path in (tmp_path / "missing" / "a.sh", "-"):
        result = run(*STOP_IT, "--group", GROUP, "--yes", "--reconnect-file", str(path))
        assert result.exit_code == 4 and "--reconnect-file: there is no folder" in result.stderr and not gateway.calls


# ---- secrets ----


def secret(*args, **kw):
    return run("set-secret", "--name", "vendor-key", *args, **kw)


@pytest.fixture
def value(tmp_path):
    path = tmp_path / "value"
    path.write_text(VALUE + "\n")
    return str(path)


def test_a_secret_is_written_everywhere_and_shown_nowhere(gateway, terminal, value, tmp_path):
    done = tmp_path / "done.csv"
    result = secret("--value-file", value, "--group", GROUP, "--results", str(done), input="y\n")
    assert result.exit_code == 0, result.output
    assert outcomes(result) == every("done") and gateway.secrets == every(VALUE)
    assert "This writes the Secret vendor-key in 5 organizations." in result.stderr
    assert VALUE not in result.stdout + result.stderr + done.read_text()
    # What is there keeps its tags, comment and expiry.
    assert set(gateway.enabled.values()) == {None}
    rows = list(csv.DictReader(done.open(newline="")))
    assert [(row["oid"], row["name"], row["result"]) for row in rows] == [(org(n), f"Tenant {n}", "done") for n in range(1, 6)]
    again = secret("--value-file", value, "--group", GROUP, "--results", str(done), "--yes")
    assert again.exit_code == 4 and "every organization is done" in again.stderr


def test_a_value_per_organization(gateway, tmp_path):
    keys = tmp_path / "keys.csv"
    keys.write_text(f'﻿oid,value\r\n{org(1)},one\r\n{org(2)},"two, with ""quotes"""\r\n', encoding="utf-8", newline="")
    result = secret("--values", str(keys), "--yes")
    assert result.exit_code == 0, result.stderr
    assert gateway.secrets[org(1)] == "one" and gateway.secrets[org(2)] == 'two, with "quotes"' and gateway.secrets[org(3)] == "old"
    for text, said in (
        (f"{org(1)},{VALUE},x\n", "line 1 of .* must have two columns"), (f"{org(1)}\n", "line 1 of .* must have two columns"),
        (f"{org(1)},a\n{VALUE},b\n", "first column of line 2 of"), (f"{org(1)},{VALUE}\n{org(1)},b\n", "line 2 of .* a second time"),
        (f"{org(1)},\n", "line 1 of .* empty value"), (f'{org(1)},"{VALUE}\n', "is not a CSV file"), ("", "names no organization"),
    ):
        keys.write_text(text)
        gateway.calls.clear()
        bad = secret("--values", str(keys), "--yes")
        assert bad.exit_code == 4 and re.search(said, bad.stderr) and not gateway.calls
        assert VALUE not in bad.output


def test_a_partial_failure_goes_on_with_the_rest(gateway, value, tmp_path):
    done = str(tmp_path / "done.csv")
    gateway.denied, gateway.secrets[org(4)] = {org(2)}, None
    args = ("--value-file", value, "--group", GROUP, "--results", done, "--yes")
    first = secret(*args)
    assert first.exit_code == 4
    assert outcomes(first) == every("done", (org(2), "not_allowed"), (org(4), "not_found"))
    assert "add --create" in first.stdout and f"Not done in 2 organizations: Tenant 2 ({org(2)}), Tenant 4" in first.stderr

    gateway.denied = set()
    with open(done, "a") as f:
        f.write(f"{org(5)},Ten")  # the machine stopped in the middle of a line
    gateway.calls.clear()
    second = secret(*args, "--create")
    assert second.exit_code == 0 and "3 organizations are done already" in second.stderr
    assert outcomes(second) == {org(2): "done", org(4): "done"}
    assert gateway.secrets == every(VALUE) and gateway.enabled[org(4)] is True
    assert not [path for _, path, _ in gateway.calls if org(1) in path]
    rows = list(csv.DictReader(open(done, newline="")))
    assert len(rows) == 5 and {row["result"] for row in rows} == {"done"}


def test_a_results_file_belongs_to_one_set_of_values(gateway, value, tmp_path):
    done = tmp_path / "done.csv"
    gateway.denied = {org(2)}
    args = ("--value-file", value, "--group", GROUP, "--results", str(done), "--yes")
    assert secret(*args).exit_code == 4
    before = done.read_bytes()
    os.utime(value, ns=(5, 5))  # another version of the file
    assert "other values" in (other := secret(*args)).stderr and other.exit_code == 4
    assert "another command" in run("save-policies", "--workflow", "contain", "--group", GROUP, "--results", str(done), "--yes").stderr
    assert done.read_bytes() == before
    done.write_text("my,own,notes\n")
    assert "is not a results file" in secret(*args).stderr and done.read_text() == "my,own,notes\n"
    assert "would overwrite" in secret(*args[:-2], value, "--yes").stderr


def test_a_secret_that_changed_since_it_was_shown_is_left_alone(gateway, terminal, value, monkeypatch):
    def confirm(*args, **kw):
        gateway.secrets[org(3)] = "newer"
        return True

    monkeypatch.setattr("click.confirm", confirm)
    result = secret("--value-file", value, "--group", GROUP)
    assert result.exit_code == 4 and outcomes(result) == every("done", (org(3), "conflict"))
    assert gateway.secrets[org(3)] == "newer"


def test_a_write_that_nobody_knows_of(gateway, value, monkeypatch):
    answer = gateway.answer

    def lost(path, form):
        if form and org(3) in path:
            return 502, {"error": VALUE}
        return answer(path, form)

    monkeypatch.setattr(gateway, "answer", lost)
    result = secret("--value-file", value, "--group", GROUP, "--yes")
    assert result.exit_code == 3 and outcomes(result) == every("done", (org(3), "unknown"))
    assert VALUE not in result.output


def test_an_organization_that_cannot_be_looked_at_has_no_new_value(gateway, value, monkeypatch):
    answer = gateway.answer
    monkeypatch.setattr(
        gateway, "answer", lambda path, form: (502, {"error": "x"}) if org(3) in path else answer(path, form)
    )
    result = secret("--value-file", value, "--group", GROUP, "--yes")
    assert result.exit_code == 4 and outcomes(result) == every("done", (org(3), "failed"))
    assert gateway.secrets[org(3)] == "old"


def test_a_secret_from_stdin_and_a_dry_run(gateway, tmp_path):
    result = secret("--value-file", "-", "--oid", org(1), "--dry-run", input="a\nb\r\n")
    assert result.exit_code == 0 and outcomes(result) == {org(1): "ready"} and gateway.secrets[org(1)] == "old"
    assert "--yes" in secret("--value-file", "-", "--oid", org(1), input=VALUE).stderr
    assert secret("--value-file", "-", "--oid", org(1), "--yes", input="a\nb\r\n").exit_code == 0
    assert gateway.secrets[org(1)] == "a\nb"
    assert "empty value" in secret("--value-file", "-", "--oid", org(1), "--yes", input="\n").stderr
    # A repeated command could not tell that it is the same value.
    kept = secret("--value-file", "-", "--oid", org(1), "--results", str(tmp_path / "done.csv"), "--yes", input="c\n")
    assert kept.exit_code == 4 and "--results needs a file with the values" in kept.stderr
    assert gateway.secrets[org(1)] == "a\nb" and not (tmp_path / "done.csv").exists()


def test_a_busy_service_is_waited_for(gateway, value):
    gateway.failures = [None, refused(429, "budget_exceeded"), None, None, None, None, None, refused(429, "budget_exceeded")]
    assert secret("--value-file", value, "--group", GROUP, "--yes").exit_code == 0
    assert gateway.secrets == every(VALUE) and gateway.waits == [2, 2]


def test_a_key_of_one_organization_cannot_write_to_another():
    service = Workflows(Organization(Client(oid=OID, api_key="0" * 8 + "-0000-4000-8000-" + "0" * 12)))
    assert service.for_org(OID) is service
    with pytest.raises(ValueError, match="works in that organization only"):
        service.for_org(org(2))


def test_the_token_of_another_organization(monkeypatch):
    client = Client(oid=OID, uid="u1", api_key="0" * 8 + "-0000-4000-8000-" + "0" * 12, jwt=None)
    minted = []
    monkeypatch.setattr(client, "mint_jwt", lambda *, oid, timeout: minted.append(oid) or f"token-{oid}")
    used = []
    monkeypatch.setattr(http, "_http", lambda url, verb, body, headers, *rest: used.append(headers["Authorization"]) or (
        200, canonical({"sys_mtd": {"etag": "e"}})
    ))
    other = Workflows(Organization(client)).for_org(org(2))
    assert other.oid == org(2) and other.secret_etag("x") == "e" and other.secret_etag("x") == "e"
    assert minted == [org(2)] and used == [f"Bearer token-{org(2)}"] * 2


def test_a_login_refreshes_its_one_token_once_at_a_time(monkeypatch):
    client = Client(oid=OID, api_key="0" * 8 + "-0000-4000-8000-" + "0" * 12)
    client._api_key, client._oauth_creds = None, {"id_token": "t", "refresh_token": "r"}
    inside, most, asked = [], [], []

    def refreshed(self, creds, timeout=None):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.01)  # so that a second one would come in between
        inside.pop()
        return creds

    monkeypatch.setattr(SimpleOAuthManager, "ensure_valid_token", refreshed)
    monkeypatch.setattr(client, "_call_jwt_endpoint", lambda data, timeout=None: asked.append(data) or f"token-{data['oid']}")
    used = []
    monkeypatch.setattr(http, "_http", lambda url, verb, body, headers, *rest: used.append(headers["Authorization"]) or (
        200, canonical({"sys_mtd": {"etag": "e"}})
    ))
    service = Workflows(Organization(client))
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda n: service.for_org(org(n)).secret_etag("x"), range(1, 9))) == ["e"] * 8
    assert most == [1] * 8  # one refresh for each organization, and never two at the same time
    assert sorted(asked, key=lambda d: d["oid"]) == [{"fb_auth": "t", "oid": org(n)} for n in range(1, 9)]
    assert sorted(used) == [f"Bearer token-{org(n)}" for n in range(1, 9)]


def test_a_given_token_that_is_refused_is_not_replaced(monkeypatch):
    client = Client(oid=OID, jwt="given")
    monkeypatch.setattr(client, "mint_jwt", lambda **kw: pytest.fail("the caller chose this identity"))
    sent = []
    monkeypatch.setattr(http, "_http", lambda url, verb, body, headers, *rest: sent.append(headers["Authorization"]) or (401, b"{}"))
    with pytest.raises(WorkflowsError) as refusal:
        Workflows(Organization(client)).for_org(org(2)).secret_etag("x")
    assert refusal.value.error_code == "unauthorized" and set(sent) == {"Bearer given"}


# ---- policies ----


def policies(*names, off=(), waits=None):
    """contain is started by desk, and desk by night"""
    children = {"contain": {}, "desk": {"c": "1" * 64}, "night": {"d": "2" * 64}}
    packages = {"contain": "1" * 64, "desk": "2" * 64, "night": "3" * 64}

    def record(name, data):
        return {
            "data": data, "usr_mtd": {"enabled": name not in off, "tags": ["keep"]},
            "sys_mtd": {"etag": f"e-{name}", "write_version": "v1"},
            **({"waits_for": waits[name]} if name in (waits or {}) else {}),
        }

    return {
        "workflow_policy": {n: record(n, {"package_sha256": packages[n], "profile": "default"}) for n in names},
        "workflow": {n: record(n, {"package_sha256": packages[n], "profiles": {"default": {"children": children[n]}}}) for n in names},
    }


def test_policies_are_saved_again_children_first(gateway):
    gateway.policies = {
        org(1): policies("night", "desk", "contain"), org(2): policies("contain", "desk", off=("desk",)),
        org(3): policies("desk"), org(4): policies("contain", off=("contain",)),
        org(5): policies("contain", "desk", waits={"desk": "contain"}),
    }
    args = ("save-policies", "--workflow", "contain", "--group", GROUP)
    result = run(*args, "--dry-run")
    assert "This saves 6 policies again in 3 organizations." in result.stderr
    assert result.exit_code == 0 and not [verb for verb, *_ in gateway.calls if verb == "POST"]

    result = run(*args, "--yes")
    assert result.exit_code == 4
    assert outcomes(result) == {
        org(1): "done", org(2): "done", org(3): "no_policy", org(4): "disabled", org(5): "failed",
    }
    saved = [path.split("/")[2:4] for verb, path, _ in gateway.calls if verb == "POST"]
    assert [name for oid, name in saved if oid == org(1)] == ["contain", "desk", "night"]
    assert [name for oid, name in saved if oid == org(2)] == ["contain"]
    failed = json.loads(result.stdout)["results"][4]
    assert failed["reason"] == "CHILD_NOT_READY"
    assert failed["detail"] == "desk: its child workflow contain is not ready: approve its release, then send this again"


def test_a_saved_policy_that_the_service_warned_about_is_done(gateway):
    gateway.policies = {org(1): policies("contain", "desk")}
    gateway.policies[org(1)]["workflow_policy"]["contain"]["warns"] = "monitor.channel: no channel ops"
    result = run("save-policies", "--workflow", "contain", "--oid", org(1), "--yes")
    assert result.exit_code == 0, result.stderr
    [saved] = json.loads(result.stdout)["results"]
    assert (saved["result"], saved["detail"]) == ("done", "contain (warning: monitor.channel: no channel ops), desk")


def test_a_name_is_no_formula_in_a_spreadsheet(gateway, tmp_path):
    gateway.orgs = {org(1): '=HYPERLINK("http://x")'}
    gateway.policies = {org(1): policies("contain")}
    done = tmp_path / "done.csv"
    assert run("save-policies", "--workflow", "contain", "--group", GROUP, "--results", str(done), "--yes").exit_code == 0
    assert next(csv.DictReader(done.open(newline="")))["name"] == "'=HYPERLINK(\"http://x\")"
