"""What the `workflow fleet` commands do in many organizations. Offline only, with a small stand-in for the gateway."""

import csv
import json
import os
import re
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import _workflow_fleet as fleet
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


class Gateway:
    """Organizations 1 to 5 of one group, behind the API calls that these commands make"""

    def __init__(self):
        self.orgs = {org(n): f"Tenant {n}" for n in range(1, 6)}
        self.denied, self.reasons, self.silent = set(), {}, {}
        self.stops, self.lifted, self.others = {}, set(), set()
        self.secrets, self.enabled = dict.fromkeys(self.orgs, "old"), {}
        self.policies = {}
        self.calls, self.failures, self.page = [], [], 2
        self.attention = []

    def __call__(self, url, verb, body, headers, *rest):
        path = urlsplit(url).path.removeprefix("/v1/")
        form = {}
        if body:
            form = json.loads(body) if body[:1] == b"{" else {k: v[0] for k, v in parse_qs(body.decode()).items()}
        self.calls.append((verb, path, form))
        if self.failures and (failure := self.failures.pop(0)) is not None:
            if isinstance(failure, Exception):
                raise failure
            return failure[0], canonical(failure[1])
        status, answer = self.answer(path, form)
        return status, canonical(answer)

    def answer(self, path, form):
        if path == "workflows-fleet/stops":
            return 200, self.stop(form)
        if path == "workflows-fleet/attention":
            return self.attention.pop(0)
        if path == f"groups/{GROUP}":
            return 200, {"group": {"orgs": [{"org_id": oid, "org_name": name} for oid, name in self.orgs.items()]}}
        _, hive, oid, *record = path.split("/")
        return (self.secret if hive == "secret" else self.policy)(hive, oid, [unquote(r) for r in record], form)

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
    gateway.silent = {org(3): 2}  # the preview and the first request
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")


def test_an_answer_that_is_lost_is_asked_for_again(gateway):
    gateway.failures = [None, None, None, (502, {"error": "x"}), WorkflowsError("unavailable")]
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0, result.stderr
    assert outcomes(result) == every("stopped")


def test_a_stop_that_ends_early_names_what_it_did_not_reach(gateway):
    gateway.failures = [None, None, None, None, *[(502, {"error": "x"})] * 4]
    result = run(*STOP_IT, "--group", GROUP, "--stop-id", STOP, "--yes")
    shown = json.loads(result.stdout)
    assert result.exit_code == 3 and shown["ok"] is False and shown["error_code"] == "outcome_unknown"
    assert outcomes(result) == every("unknown", (org(1), "stopped"), (org(2), "stopped"))
    assert "The command ended early" in result.stderr and f"--stop-id {STOP}" in result.stderr


def test_an_emergency_does_not_wait_for_a_preview_that_fails(gateway):
    down = [(502, {"error": "x"})] * 4
    gateway.failures = [*down]
    assert run(*STOP_IT, "--group", GROUP).exit_code != 0 and not gateway.stops
    gateway.failures = [*down]
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("stopped")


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
    ("NOT_SUPPORTED", "cannot do this yet"), ("KEY_REUSED", "use a new one"), ("LIMIT_REACHED", "lift some"),
    ("SOMETHING_NEW", "SOMETHING_NEW"),
])
def test_what_does_not_go_away_is_not_sent_again(gateway, reason, said):
    gateway.reasons = {org(5): reason}
    result = run(*STOP_IT, "--group", GROUP, "--yes")
    assert result.exit_code == 4 and said in result.stderr and "Send the same again" not in result.stderr
    assert not gateway.waits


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


# ---- what needs a person ----


def needs(kind, at, n, **more):
    return {
        "oid": org(n), "name": f"Tenant {n}", "kind": kind, "workflow": "contain", "run_id": ID, "release_sha256": OLD,
        "state": "needs_person" if kind == "waiting" else kind, "at_ms": at, **more,
    }


def look(*items, unknown=(), **more):
    totals = {} if more.pop("later", False) else {
        "totals": {"failed": 1, "waiting": 1, "unclear": 0},
        "orgs": [{"oid": org(1), "failed": 1, "waiting": 1, "unclear": 0}],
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
    assert shown["totals"] == {"failed": 1, "waiting": 1, "unclear": 0} and shown["unknown"] == []
    assert "1 failed since 1970-01-01 00:00:01 UTC, 1 waiting for a person" in result.stderr
    asked = {"since_ms": 1000, "group_id": GROUP}
    assert gateway.sent("attention") == [asked, {**asked, "cursor": "c1"}, {**asked, "cursor": "c2"}]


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


def test_going_on_with_a_list(gateway, monkeypatch):
    monkeypatch.setattr("time.time", lambda: 10 * 86400)
    gateway.attention = [look(needs("failed", 1500, 1), cursor="c 1")]
    result = run("attention", "--since", "7d", "--kind", "failed", "--workflow", "contain")
    since = 3 * 86400 * 1000
    assert result.exit_code == 0
    assert f"There is more: add --all, or repeat the command with --since-ms {since} --cursor='c 1'" in result.stderr
    assert gateway.sent("attention") == [{"since_ms": since, "kinds": ["failed"], "workflow": "contain"}]
    for args, said in (
        (("--since", "91d"), "at most 90 days"), (("--cursor", "c"), "goes with the --since-ms"),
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


@pytest.mark.parametrize("page", [
    look(needs("waiting", 5, 1)), look(needs("failed", 5, 1), needs("failed", 9, 1)), look(needs("failed", 5, 4)),
    look(needs("failed", 5, 1), cursor="c0"), look(needs("failed", 5, 1, workflow="other")),
])
def test_an_attention_page_is_bound_to_its_request(gateway, sdk, page):  # noqa: F811
    gateway.attention = [page]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_attention(kinds=["failed"], workflow="contain", oids=[org(1)], cursor="c0", since_ms=1)


# ---- the state of the fleet ----


def test_the_last_run_and_the_stop_of_every_organization(gateway, monkeypatch, sdk):  # noqa: F811
    stop = {"stop_id": STOP, "scope": "workflow", "by": "u1", "by_label": "ana@provider.example", "reason": "wrong‮", "at_ms": 1000}
    ready = {"workflow": "contain", "package_sha256": ID, "state": "ready"}
    items = [
        {**ready, "oid": org(1), "name": "Tenant 1", "last_run_ms": 1000, "last_state": "failed", "open_alerts": 2, "stop": stop},
        {**ready, "oid": org(2), "health_withheld": True, "stop": stop}, {**ready, "oid": org(3), "health_unsupported": True},
        {**ready, "oid": org(4), "open_alerts": 0},
    ]
    monkeypatch.setattr(gateway, "answer", lambda path, form: (200, {"items": items}))
    result = run("status", "--workflow", "contain", "--health", output="table")
    assert result.exit_code == 0, result.stderr
    assert gateway.calls[0][2] == {"workflow": "contain", "health": True}
    rows = [re.split(r" {2,}", line) for line in result.stdout.splitlines()]
    assert ["Tenant 1", "contain", "ready", "1970-01-01 00:00:01 failed", "2"] == rows[2][:5]
    assert [row[3] for row in rows[3:6]] == ["needs workflow.run.get", "not known", "-"]
    assert result.stderr.count("is stopped") == 1
    assert "contain is stopped in 2 organizations since 1970-01-01 00:00:01 UTC by ana@provider.example: wrong\\U0000202E" in result.stderr
    assert "‮" not in result.output and f"fleet lift --stop-id {STOP}" in result.stderr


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


def test_a_secret_from_stdin_and_a_dry_run(gateway, tmp_path):
    result = secret("--value-file", "-", "--oid", org(1), "--dry-run", input="a\nb\r\n")
    assert result.exit_code == 0 and outcomes(result) == {org(1): "ready"} and gateway.secrets[org(1)] == "old"
    assert "--yes" in secret("--value-file", "-", "--oid", org(1), input=VALUE).stderr
    assert secret("--value-file", "-", "--oid", org(1), "--yes", input="a\nb\r\n").exit_code == 0
    assert gateway.secrets[org(1)] == "a\nb"
    assert "empty value" in secret("--value-file", "-", "--oid", org(1), "--yes", input="\n").stderr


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


def test_a_name_is_no_formula_in_a_spreadsheet(gateway, tmp_path):
    gateway.orgs = {org(1): '=HYPERLINK("http://x")'}
    gateway.policies = {org(1): policies("contain")}
    done = tmp_path / "done.csv"
    assert run("save-policies", "--workflow", "contain", "--group", GROUP, "--results", str(done), "--yes").exit_code == 0
    assert next(csv.DictReader(done.open(newline="")))["name"] == "'=HYPERLINK(\"http://x\")"
