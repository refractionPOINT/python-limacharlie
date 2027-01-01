"""What the `workflow held` commands do after a restore. Offline only, with a small stand-in for the gateway."""

import json

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import _workflow_fleet as fleet
from limacharlie.sdk import _workflow_http as http
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_workflow_fleet import GROUP, Gateway, document, every, org, outcomes, reach, refused, terminal  # noqa: F401
from tests.unit.test_workflow_wave2 import ID, OID, OLD, cli_sdk, sdk  # noqa: F401

DECISION = "00000000-0000-4000-8000-0000000000dd"
RESTORED = {"data_until_ms": 1_000_000, "opened_ms": 8_000_000}
REJOIN, TICKET = "sensor.rejoin@1", "http.send@1"


def held(n, operation=REJOIN, job=ID, **more):
    """An action of organization n that waits"""
    host = operation == REJOIN
    about = {"target_sensor": {"sid": org(90 + n), "hostname": f"ws-{n}"}} if host else {"target_label": f"ticket-{n}"}
    return {
        "oid": org(n), "name": f"Tenant {n}", "workflow": "contain", "top_run_id": OLD, "run_id": ID, "job_id": job,
        "at": {"step_id": "act", "path": [], "attempt": 1}, "effect_id": OLD if host or job != ID else ID, "job_revision": "4", "operation": operation,
        "host_isolated": host, "restore_hold": {"since_ms": 8_000_000, "ends_ms": 612_800_000}, "place": "p", **about, **more,
    }


def waiting(*items, later=False, unknown=(), not_allowed=(), at_least=False, **more):
    """A page of what waits"""
    def counts(rows):
        return {
            "actions": len(rows), "hosts_isolated": sum(row["host_isolated"] for row in rows),
            "asks_approval": sum(row["restore_hold"].get("asks_approval", False) for row in rows),
        }

    few = {"at_least": True} if at_least else {}
    first = {} if later else {
        "totals": {**counts(items), "at_least": at_least},
        "orgs": [
            {"oid": oid, "name": "Tenant", **counts([row for row in items if row["oid"] == oid]), "restored": RESTORED, **few}
            for oid in sorted({row["oid"] for row in items})
        ],
        **reach(not_allowed=not_allowed),
    }
    return 200, {
        **first, "items": list(items), "unknown": [{"oid": org(n), "reason": reason} for n, reason in unknown], **more,
    }


class Restored(Gateway):
    """Organizations 1 to 5 after a restore, with one rejoin and two tickets waiting in each"""

    def __init__(self):
        super().__init__()
        self.waiting, self.decided, self.jobs, self.isolated = [], {}, [], {}
        self.outcome = {"outcome": "sends", "state": "running", "revision": "5"}

    def answer(self, path, form):
        if path == "workflows-fleet/held-actions":
            return self.waiting.pop(0) if self.waiting else waiting()
        if path == "workflows-fleet/held-actions/decide":
            named = sorted({*form.get("oids", ()), *(self.orgs if "group_id" in form else ())})
            after = form.get("cursor", "")
            page = [oid for oid in named if oid > after][:self.page]
            out = {"decision_id": form["decision_id"], "results": [self.decide(oid, form) for oid in page]}
            return 200, {**out, "cursor": page[-1]} if page and page[-1] != named[-1] else out
        if path.endswith("/jobs"):
            return 200, {"items": self.jobs}
        if path.endswith("/held-decision"):
            return 200, {"run_id": ID, "job_id": ID, "workflow": "contain", "operation": "sensor.isolate@1", **self.outcome}
        return super().answer(path, form)

    def decide(self, oid, form):
        row = {"oid": oid, "name": self.orgs[oid]}
        if oid in self.denied:
            return {"oid": oid, "result": "not_allowed"}
        if reason := self.reasons.get(oid):
            return {**row, "result": "not_restored"} if reason == "not_restored" else {**row, "result": "unknown", "reason": reason}
        if self._quiet(oid):
            return {**row, "result": "unknown", "reason": "SITE_UNAVAILABLE"}
        if form.get("dry_run"):
            # The numbers are about what the list is going to say.
            rows = {row["target_sensor"]["sid"] for _, page in self.waiting for row in page.get("items", ()) if (
                row["oid"], row["host_isolated"]) == (oid, True)}
            self.isolated[oid] = len(rows)
        numbers = {"actions": 3, "hosts_isolated": self.isolated.get(oid, 0), "asks_approval": 1}
        if self.decided.get(oid) == form["decision_id"]:
            return {**row, "result": "already_decided", **numbers}
        if not form.get("dry_run"):
            self.decided[oid] = form["decision_id"]
        return {**row, "result": "decided", **numbers}


@pytest.fixture
def gateway(monkeypatch, cli_sdk):  # noqa: F811
    made = Restored()
    monkeypatch.setattr(http, "_http", made)
    made.waits = []
    monkeypatch.setattr("time.sleep", made.waits.append)
    return made


def run(*args, output="json", input=None):
    return CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", output, "workflow", "held", *args], input=input)


ALL = ("--everything", "--reason", "checked with the customer")


# ---- list ----


def test_a_call_of_an_extension_has_the_name_of_its_action(gateway):
    call = held(1, "extension.request@1", extension="ext-okta", action="suspend_user")
    gateway.waiting = [waiting(call)]
    shown = run("list", "--group", GROUP, output="table")
    assert shown.exit_code == 0 and "ext-okta/suspend_user" in shown.stdout and "extension.request" not in shown.stdout
    gateway.waiting = [waiting(call)]
    asked = run("send", *ALL, "--group", GROUP, "--dry-run")
    assert f"  ext-okta/suspend_user: ticket-1, in Tenant 1 ({org(1)}), run {ID}" in asked.stderr


def test_the_list_shows_isolated_hosts_first_and_in_a_table_of_their_own(gateway):
    asks = {"since_ms": 8_000_000, "ends_ms": 612_800_000, "asks_approval": True}
    gateway.waiting = [waiting(held(1), held(2), held(1, TICKET, restore_hold=asks))]
    result = run("list", "--group", GROUP, output="table")
    assert result.exit_code == 0, result.output
    hosts, others = result.stdout.split("Other actions that wait:")
    assert hosts.startswith("Hosts that are isolated until somebody decides:")
    assert "ws-1" in hosts and "ws-2" in hosts and "ticket-1" not in hosts
    assert "ticket-1" in others and "ws-" not in others
    assert "3 actions waiting since a restore, of which at least 1 would ask for an approval again." in result.stderr
    assert "Hosts that stay isolated meanwhile: 2." in result.stderr
    assert "between 1970-01-01 00:16:40 UTC and 1970-01-01 02:13:20 UTC is not in the backup" in result.stderr
    assert "not sent" not in result.stderr


def test_the_list_is_about_your_own_organization_unless_you_name_others(gateway):
    result = run("list", "--workflow", "contain")
    assert result.exit_code == 0 and "No action waits since a restore." in result.stderr
    assert gateway.sent("held-actions") == [{"oids": [OID], "workflow": "contain"}]


def test_the_list_says_where_nobody_looked(gateway):
    gateway.waiting = [waiting(unknown=[(2, "NOT_SUPPORTED"), (3, "NOT_OPEN")], not_allowed=[4])]
    result = run("list", "--group", GROUP)
    assert result.exit_code == 3
    assert "At least 0 actions waiting since a restore. " in result.stderr and "at least 0. Not counted: 2" in result.stderr
    assert "Nothing is known of 1 organization" in result.stderr and org(4) in result.stderr
    gateway.waiting = [waiting(not_allowed=[4])]
    assert run("list", "--group", GROUP).exit_code == 4


def test_the_list_follows_short_and_empty_pages(gateway):
    gateway.waiting = [waiting(held(1), cursor="a"), waiting(later=True, cursor="b"), waiting(held(2, TICKET), later=True)]
    result = run("list", "--group", GROUP, "--all")
    assert result.exit_code == 0 and [row["oid"] for row in document(result)["items"]] == [org(1), org(2)]
    gateway.waiting = [waiting(held(1), cursor="a")]
    result = run("list", "--group", GROUP)
    assert document(result)["cursor"] == "a" and "--cursor=a" in result.stderr


# ---- many ----


def test_send_shows_the_hosts_first_says_that_it_may_happen_twice_and_asks(gateway, terminal):  # noqa: F811
    gateway.waiting = [waiting(held(1), held(1, TICKET))]
    result = run("send", *ALL, "--group", GROUP, input="y\n")
    assert result.exit_code == 0, result.output
    assert outcomes(result) == every("decided")
    before, after = result.stderr.split("The decision ID is ")
    assert "This sends 15 actions in 5 organizations. Each of them may happen a second time" in before
    assert "At least 5 of them ask for an approval again first" in before
    assert before.index("Hosts that this reconnects:") < before.index("ws-1") < before.index("Other actions:") < before.index("ticket-1")
    sent = gateway.sent("held-actions/decide")
    assert [form.get("dry_run", False) for form in sent] == [True] * 3 + [False] * 3
    decision = document(result)["decision_id"]
    assert after.startswith(decision) and {form["decision_id"] for form in sent} == {decision}
    assert f"limacharlie workflow held send --decision-id {decision} --everything --reason 'checked with the customer'" in after
    # The group can have another member by then, so the same command asks again.
    assert "--yes" not in after
    assert "may happen a second time. Send?" in before


def test_nothing_is_decided_without_an_answer_or_in_a_dry_run(gateway, monkeypatch):
    assert run("send", *ALL, "--group", GROUP).exit_code == 4
    monkeypatch.setattr(fleet, "_terminal", lambda: True)
    assert run("drop", *ALL, "--group", GROUP, input="n\n").exit_code == 4
    result = run("send", *ALL, "--group", GROUP, "--dry-run")
    assert result.exit_code == 0 and document(result)["dry_run"] is True and outcomes(result) == every("decided")
    assert not gateway.decided


def test_yes_still_looks_first(gateway):
    assert run("send", *ALL, "--group", GROUP, "--yes").exit_code == 0
    assert [form.get("dry_run", False) for form in gateway.sent("held-actions/decide")] == [True] * 3 + [False] * 3
    # A look that fails is no reason to send what nobody saw.
    gateway.decided.clear()
    gateway.failures = [(502, {"error": "x"})] * 4
    assert run("send", *ALL, "--group", GROUP, "--yes").exit_code != 0 and not gateway.decided


def test_a_partial_failure_can_be_sent_again(gateway):
    # What nobody could look at gets nothing, also with --yes.
    gateway.silent = {org(2): 99}
    first = run("send", *ALL, "--group", GROUP, "--decision-id", DECISION, "--yes")
    assert first.exit_code == 3 and outcomes(first) == every("decided", (org(2), "unknown"))
    assert "Nobody could read what waits in 1 organization, so nothing was sent there: Tenant 2" in first.stderr
    assert "This sends 12 actions in 4 organizations" in first.stderr and "Nobody knows whether it worked" not in first.stderr
    assert not any(org(2) in form["oids"] for form in gateway.sent("held-actions/decide") if not form.get("dry_run"))
    gateway.silent = {}
    again = run("send", *ALL, "--group", GROUP, "--decision-id", DECISION, "--yes")
    assert again.exit_code == 0 and outcomes(again) == every("already_decided", (org(2), "decided"))


def test_each_reason_says_what_to_do(gateway):
    gateway.denied = {org(1)}
    gateway.reasons = {org(2): "KEY_REUSED", org(3): "NOT_SUPPORTED", org(4): "not_restored"}
    result = run("send", *ALL, "--group", GROUP, "--decision-id", DECISION, "--yes")
    assert result.exit_code == 4
    assert outcomes(result) == {
        org(1): "not_allowed", org(2): "unknown", org(3): "unknown", org(4): "not_restored", org(5): "decided",
    }
    assert "where you lack workflow.run.get or workflow.approve" in result.stderr
    assert "look at what still waits before you use a new one: Tenant 2" in result.stderr and "cannot do this yet: Tenant 3" in result.stderr


def test_a_decision_that_is_not_in_the_audit_log_can_be_sent_again(gateway):
    decide = gateway.decide
    gateway.decide = lambda oid, form: {
        **decide(oid, form), **({"audit_missing": True} if oid == org(2) and not form.get("dry_run") else {}),
    }
    result = run("send", *ALL, "--group", GROUP, "--decision-id", DECISION, "--yes")
    assert result.exit_code == 0 and outcomes(result) == every("decided")
    assert "The audit log of 1 organization may not have the entry about this decision: Tenant 2" in result.stderr
    assert f"nothing is decided twice: limacharlie workflow held send --decision-id {DECISION}" in result.stderr
    # The preview cannot tell what is missing there, so the same command reaches the service again and writes it.
    gateway.decide, gateway.calls = decide, []
    gateway.waiting = [waiting(held(1))]
    again = run("send", *ALL, "--group", GROUP, "--decision-id", DECISION, "--yes")
    assert again.exit_code == 0 and outcomes(again) == every("already_decided") and "audit log of" not in again.stderr
    assert [form.get("dry_run", False) for form in gateway.sent("held-actions/decide")] == [True] * 3 + [False] * 3
    assert "made before in 5 organizations. To send it again decides nothing new." in again.stderr
    assert "second time" not in again.stderr and "ws-1" not in again.stderr


def test_quiet_hides_nothing_before_a_question(gateway, terminal):  # noqa: F811
    def quietly(*args, **more):
        return CliRunner(mix_stderr=False).invoke(cli, ["-W", "--quiet", "workflow", "held", *args], **more).stderr

    gateway.waiting = [waiting(held(1))] * 2
    asked = quietly("send", *ALL, "--group", GROUP, input="n\n")
    assert "This sends 15 actions in 5 organizations" in asked and "ws-1" in asked and not gateway.decided
    assert "This sends" not in quietly("send", *ALL, "--group", GROUP, "--yes")
    one(gateway, held(1))
    assert "This drops sensor.rejoin@1 on sensor" in quietly("drop", "--run-id", ID, input="n\n")


@pytest.mark.parametrize("decision", ["send", "drop"])
def test_every_page_is_read_before_a_decision(gateway, decision):
    # The hosts end on the first page. Only the second one says that nobody looked in organization 2.
    gateway.waiting = [
        waiting(held(1), held(1, TICKET), cursor="c1"), waiting(later=True, unknown=[(2, "NOT_SUPPORTED")]),
    ]
    result = run(decision, *ALL, "--oid", org(1), "--oid", org(2), "--yes")
    assert result.exit_code == 3 and set(gateway.decided) == {org(1)}


# One of a later service, and one that answers something else.
@pytest.mark.parametrize("result", ["postponed", "stopped"])
def test_a_result_that_is_not_known_here_is_no_success(gateway, tmp_path, result):
    decide, path = gateway.decide, tmp_path / "reconnect.sh"
    gateway.decide = lambda oid, form: decide(oid, form) if form.get("dry_run") else {"oid": oid, "result": result}
    gateway.waiting = [waiting(held(1))]
    result = run("drop", *ALL, "--oid", org(1), "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 3 and "Nobody knows whether it worked in 1 organization" in result.stderr
    assert f"--sid {org(91)}" in path.read_text() and "nobody knows whether it was dropped here" in path.read_text()


@pytest.mark.parametrize("reason", ["NOT_SENT", "NOT_SEEN"])
def test_a_reason_of_this_command_says_nothing_when_the_service_sends_it(gateway, tmp_path, reason):
    decide, path = gateway.decide, tmp_path / "reconnect.sh"
    gateway.decide = lambda oid, form: (
        decide(oid, form) if form.get("dry_run") else {"oid": oid, "result": "unknown", "reason": reason}
    )
    gateway.waiting = [waiting(held(1))]
    result = run("drop", *ALL, "--oid", org(1), "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 3 and f"--sid {org(91)}" in path.read_text()


def test_a_page_that_goes_back_ends_the_command_and_changes_no_result(gateway):
    answer = gateway.answer

    def page(path, form):
        if not path.endswith("/decide") or form.get("dry_run"):
            return answer(path, form)
        rows = [("not_restored", 2), ("decided", 3)] if "cursor" in form else [("decided", 1), ("decided", 2)]
        results = [{"oid": org(n), "result": result} for result, n in rows]
        return 200, {"decision_id": form["decision_id"], "results": results, "cursor": "b" if "cursor" in form else "a"}

    gateway.answer = page
    gateway.waiting = [waiting(held(1), held(2))]
    result = run("drop", *ALL, "--group", GROUP, "--yes")
    assert result.exit_code == 3
    assert outcomes(result) == every("unknown", (org(1), "decided"), (org(2), "decided"))
    assert f"--sid {org(91)}" in result.stderr and f"--sid {org(92)}" in result.stderr


def test_cursors_that_go_round_end():
    asked = []

    def send(cursor=None):
        asked.append(cursor)
        return {"results": [], "cursor": {None: "a", "a": "b", "b": "a"}[cursor]}

    results, failure, maybe = fleet._walk(send)
    assert (results, failure.error_code, maybe, asked) == ({}, "invalid_response", True, [None, "a", "b"])


def test_a_number_that_is_missing_is_not_zero(gateway):
    gateway.decide = lambda oid, form: {"oid": oid, "result": "decided"}
    gateway.waiting = [waiting(held(1))]
    result = run("send", *ALL, "--oid", org(1), "--dry-run")
    assert "This sends at least 0 actions" in result.stderr and "ws-1" in result.stderr


def dropped_before(gateway, **by_org):
    """A service that counts what a send leaves out, in the organizations n1, n2 and so on"""
    decide = gateway.decide

    def counting(oid, form):
        row = decide(oid, form)
        n = by_org.get(f"n{int(oid[-12:], 16)}")
        if row["result"] != "decided" or n is None:
            return row
        return {**row, **({"actions": 0, "asks_approval": 0} if n > 9 else {}), "already_dropped": n}

    gateway.decide = counting


def test_a_send_says_how_many_stay_dropped_before_and_after(gateway, terminal):  # noqa: F811
    gateway.waiting = [waiting(held(1), held(1, TICKET))]
    dropped_before(gateway, n1=2, n2=0, n3=1, n4=0, n5=0)
    result = run("send", *ALL, "--group", GROUP, input="y\n")
    assert result.exit_code == 0, result.output
    said = "3 more actions stay dropped, because an earlier drop covers them. No send brings back what was dropped."
    before, after = result.stderr.split("The decision ID is ")
    assert "This sends 15 actions in 5 organizations." in before and f"\n{said}" in before and f"\n{said}" in after
    # The list has them as well until their steps have ended, so it does not promise that this reconnects each host.
    assert "can still have actions that stay dropped" in before and "Hosts that this reconnects" not in before
    assert [row["already_dropped"] for row in document(result)["results"]] == [2, 0, 1, 0, 0]


def test_what_nobody_counted_is_not_said_to_be_nothing(gateway):
    gateway.waiting = [waiting(held(1))]
    result = run("send", *ALL, "--group", GROUP, "--dry-run", output="table")
    assert result.exit_code == 0 and "dropped" not in result.stderr + result.stdout
    # One region has the older service.
    gateway.waiting = [waiting(held(1))]
    dropped_before(gateway, n1=1, n2=0)
    result = run("send", *ALL, "--group", GROUP, "--dry-run", output="table")
    assert "At least 1 more action stays dropped, because an earlier drop covers it." in result.stderr
    assert "stay dropped" in result.stdout


def test_a_send_of_nothing_but_dropped_actions_says_so(gateway, terminal):  # noqa: F811
    dropped_before(gateway, n1=10)
    result = run("send", *ALL, "--oid", org(1), input="n\n")
    assert "This sends nothing now in 1 organization." in result.stderr and "10 more actions stay dropped" in result.stderr
    assert "second time" not in result.stderr + result.stdout
    assert [form.get("dry_run") for form in gateway.sent("held-actions/decide")] == [True]


def test_a_drop_says_that_it_is_final(gateway):
    result = run("drop", *ALL, "--group", GROUP, "--dry-run")
    assert "This is final: a later send does not bring them back." in result.stderr


def test_what_waits_must_be_read_before_anything_is_sent(gateway):
    for decision in ("send", "drop"):
        gateway.waiting = [refused(403, "denied")] * 2
        looked = run(decision, *ALL, "--group", GROUP, "--dry-run")
        assert looked.exit_code == 4 and document(looked)["ok"] is False and "The list is incomplete (denied)" in looked.stderr
        result = run(decision, *ALL, "--group", GROUP, "--yes")
        assert result.exit_code == 2 and not gateway.decided
        assert "Nothing was sent, because what waits could not be read" in result.stderr


def test_nothing_is_sent_where_the_list_could_not_be_read(gateway):
    # The preview has its numbers, and the list does not say what they are about.
    for args, code in ((("--dry-run",), 3), (("--yes",), 3)):
        gateway.waiting = [waiting(held(1), unknown=[(2, "SITE_UNAVAILABLE")])] * 4
        result = run("drop", *ALL, "--group", GROUP, *args)
        assert result.exit_code == code and outcomes(result)[org(2)] == "unknown" and org(2) not in gateway.decided
        assert "Nobody could read what waits in 1 organization" in result.stderr
    assert set(gateway.decided) == {org(n) for n in (1, 3, 4, 5)}
    gateway.waiting = [waiting(unknown=[(1, "SITE_UNAVAILABLE")])] * 4
    alone = run("send", *ALL, "--oid", org(1), "--yes")
    assert alone.exit_code == 3 and "Nothing was sent" in alone.stderr and "no action waits" not in alone.stderr


@pytest.mark.parametrize("refused_ones", [{"not_allowed": [2]}, {"unknown": [(2, "NOT_OPEN")]}, {"not_allowed": [3], "count": 2}])
def test_nothing_is_sent_where_the_list_says_that_nobody_looked(gateway, refused_ones):
    count = refused_ones.pop("count", None)
    status, page = waiting(held(1), **refused_ones)
    if count:
        # The list of them ends somewhere, so it can be any but the one that has a row.
        page["not_allowed_count"] = count
    gateway.waiting = [(status, page)]
    selected = [word for n in (1, 2, 3) for word in ("--oid", org(n))]
    result = run("drop", *ALL, *selected, "--yes")
    kept = {org(1)} if count else {org(1), org(3)}
    assert result.exit_code == 3 and set(gateway.decided) == kept
    assert "Nobody could read what waits in" in result.stderr


def test_a_later_page_can_say_that_nobody_looked(gateway):
    status, first = waiting(held(1), cursor="c1", not_allowed=[3])
    first["not_allowed_count"] = 2
    gateway.waiting = [(status, first), waiting(later=True, unknown=[(1, "NOT_OPEN")])]
    result = run("drop", *ALL, *(word for n in (1, 2, 3) for word in ("--oid", org(n))), "--yes")
    assert result.exit_code == 3 and not gateway.decided


def test_the_list_is_about_the_organizations_of_the_preview(gateway):
    # The members of the group can change between the two.
    gateway.denied = {org(4)}
    assert run("send", *ALL, "--group", GROUP, "--yes").exit_code == 4
    looked = [form for form in gateway.sent("held-actions") if "decision_id" not in form]
    assert [form["oids"] for form in looked] == [[org(n) for n in (1, 2, 3, 5)]]


def test_only_what_the_preview_showed_is_sent(gateway):
    assert run("send", *ALL, "--oid", org(1), "--decision-id", DECISION, "--yes").exit_code == 0
    decide = gateway.decide

    def later(oid, form):
        # The second one is there once the preview is over.
        if oid == org(2) and form.get("dry_run"):
            return {"oid": oid, "result": "unknown", "reason": "ORG_NOT_IN_REGION"}
        return decide(oid, form)

    gateway.decide = later
    result = run("send", *ALL, "--oid", org(1), "--oid", org(2), "--decision-id", DECISION, "--yes")
    assert "decides nothing new" in result.stderr and set(gateway.decided) == {org(1)}
    assert result.exit_code == 4 and outcomes(result) == {org(1): "already_decided", org(2): "unknown"}


def test_a_preview_whose_pages_skip_an_organization_does_not_decide_there(gateway, monkeypatch):
    gateway.page = 1
    answer = gateway.answer

    def skip(path, form):
        if form.get("cursor") == org(1) and form.get("dry_run"):
            form = {**form, "cursor": org(2)}
        return answer(path, form)

    monkeypatch.setattr(gateway, "answer", skip)
    result = run("send", *ALL, *(word for n in (1, 2, 3) for word in ("--oid", org(n))), "--yes")
    assert result.exit_code == 3 and set(gateway.decided) == {org(1), org(3)}
    assert f"so nothing was sent there: {org(2)}" in result.stderr


@pytest.mark.parametrize("reason, code, said", [
    ("SOMETHING_NEW", 3, "Nobody knows whether it worked in 1 organization: Tenant 2"),
    ("REGION_PAUSED", 4, "Not done yet in 1 organization, whose region takes no work at the moment: Tenant 2"),
])
def test_a_reason_says_whether_anything_was_done(gateway, reason, code, said):
    decide = gateway.decide
    gateway.decide = lambda oid, form: (
        {"oid": oid, "name": "Tenant 2", "result": "unknown", "reason": reason} if oid == org(2) and not form.get("dry_run")
        else decide(oid, form)
    )
    result = run("send", *ALL, "--group", GROUP, "--decision-id", DECISION, "--yes")
    before, after = result.stderr.split(said)
    assert result.exit_code == code and f"--decision-id {DECISION}" in after and "Nobody knows whether it worked" not in before
    assert len(gateway.sent("held-actions/decide")) == 3 + 3 + len(fleet._WAITS)


@pytest.mark.parametrize("later", ["not_allowed", "not_restored"])
def test_an_audit_entry_that_may_be_missing_is_not_forgotten(gateway, later):
    answers = [{"result": "unknown", "audit_missing": True}, {"result": later}]
    decide = gateway.decide
    gateway.decide = lambda oid, form: decide(oid, form) if form.get("dry_run") else {"oid": oid, **answers.pop(0)}
    result = run("send", *ALL, "--oid", org(1), "--yes")
    assert outcomes(result) == {org(1): "unknown"}
    assert result.exit_code == 3 and "may not have the entry about this decision" in result.stderr


def test_each_refusal_is_said_of_its_own_organizations(gateway):
    gateway.reasons = {org(1): "LIMIT_REACHED", org(2): "ORG_NOT_IN_REGION"}
    said = run("send", *ALL, "--group", GROUP, "--yes").stderr
    assert "only a drop works, of everything or with --run-id: Tenant 1" in said and "(ORG_NOT_IN_REGION): Tenant 2" in said


def test_an_answer_that_skips_an_organization_is_no_decision(gateway, sdk):  # noqa: F811
    decide = gateway.answer

    def short(path, form):
        status, out = decide(path, form)
        return (status, {**out, "results": out["results"][1:]}) if path.endswith("/decide") else (status, out)

    gateway.answer = short
    for dry, error in ((True, "invalid_response"), (False, "outcome_unknown")):
        with pytest.raises(WorkflowsError, match=error):
            sdk.fleet_decide_held(DECISION, "send", "why", everything=True, oids=[org(2), org(1)], dry_run=dry)


def test_nothing_is_sent_where_nothing_waits(gateway):
    gateway.reasons = {org(n): "not_restored" for n in range(1, 6)}
    result = run("drop", *ALL, "--group", GROUP, "--yes")
    assert result.exit_code == 0 and "Nothing was sent, because no action waits there." in result.stderr
    assert all(form["dry_run"] for form in gateway.sent("held-actions/decide"))
    gateway.reasons, gateway.denied = {org(1): "NOT_SUPPORTED", org(2): "not_restored"}, {org(3), org(4), org(5)}
    result = run("drop", *ALL, "--group", GROUP, "--yes")
    assert result.exit_code == 4 and "no action waits there" not in result.stderr
    assert "the decision cannot be made in any of these organizations" in result.stderr
    assert "It cannot be done in 1 organization, because their region" in result.stderr and "Not done" not in result.stderr


def test_a_drop_names_the_hosts_that_stay_isolated(gateway, tmp_path):
    gateway.waiting = [waiting(held(1), held(2), held(1, TICKET))]
    decide, path = gateway.decide, tmp_path / "reconnect.sh"
    gateway.decide = lambda oid, form: (
        {"oid": oid, "result": "unknown", "reason": "SITE_UNAVAILABLE"} if oid == org(2) and not form.get("dry_run")
        else decide(oid, form)
    )
    result = run("drop", *ALL, "--group", GROUP, "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 3
    assert "whether the actions were done before the restore stays unknown" in result.stderr
    after = result.stderr.split("The decision ID is ")[1]
    assert "Hosts that stay isolated until you reconnect them yourself: 2" in after
    written = path.read_text()
    assert f"--oid {org(1)} endpoint-policy rejoin --sid {org(91)}" in written
    # Nobody knows whether the second one was dropped. If it was, nothing lists its host again.
    assert f"--sid {org(92)}" in written and "ticket" not in written
    assert "# NOT COMPLETE: more hosts may be isolated." in written
    assert f"# {org(2)}: nobody knows whether it was dropped here (SITE_UNAVAILABLE), its hosts are in this file" in written
    # Sent again, the first one does not wait any more, and nobody asks what waits there now: it is something else.
    gateway.waiting, gateway.decide, gateway.denied = [waiting(held(2))], decide, {org(3)}
    again = ("drop", *ALL, "--group", GROUP, "--yes", "--decision-id", document(result)["decision_id"], "--reconnect-file")
    gateway.calls = []
    result = run(*again, str(path))
    assert result.exit_code == 4 and "is there already" in result.stderr and not gateway.calls and path.read_text() == written
    result = run(*again, str(tmp_path / "second.sh"))
    written = (tmp_path / "second.sh").read_text()
    assert org(91) not in result.stderr and org(91) not in written
    assert result.exit_code == 4 and "Not in this list: hosts that the same decision left isolated before" in result.stderr
    assert f"--sid {org(92)}" in written and "# NOT COMPLETE" in written
    assert f"# {org(1)}: dropped here before, hosts of that time are not in this file" in written
    assert f"# {org(3)}: not dropped here (not_allowed), hosts may be isolated" in written


def test_the_hosts_are_in_the_file_before_anything_is_dropped(gateway, tmp_path, monkeypatch):
    path, whole, wrote = tmp_path / "reconnect.sh", fleet.write_file, []
    drop = ("drop", *ALL, "--group", GROUP, "--yes", "--reconnect-file", str(path))

    def write(path, data, *, new=False):
        wrote.append(new)
        if new is not works:
            raise OSError(28, "No space left on device")
        whole(path, data, new=new)

    monkeypatch.setattr(fleet, "write_file", write)
    gateway.waiting, works = [waiting(held(1), held(2))], False
    result = run(*drop)
    assert result.exit_code == 4 and "(No space left on device). Nothing was dropped" in result.stderr
    assert not gateway.decided and wrote == [True] and not path.exists()
    # The second time only what is written after the drop fails.
    gateway.waiting, works = [waiting(held(1), held(2))], True
    result = run(*drop)
    assert result.exit_code == 4 and outcomes(result) == every("decided")
    assert "could not be written again after the drop. It has every host from before it" in result.stderr
    assert path.read_text().count("endpoint-policy rejoin --sid") == 2 and "# Written before the drop." in path.read_text()


def test_a_file_that_another_drop_writes_meanwhile_is_kept(gateway, tmp_path):
    path, decide = tmp_path / "reconnect.sh", gateway.decide

    def other(oid, form):
        path.write_text("hosts of another drop")
        return decide(oid, form)

    gateway.decide = other
    gateway.waiting = [waiting(held(1))]
    result = run("drop", *ALL, "--group", GROUP, "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 4 and "is there already" in result.stderr and "Nothing was dropped" in result.stderr
    assert path.read_text() == "hosts of another drop" and not gateway.decided


def test_a_drop_that_the_service_refuses_leaves_no_file(gateway, tmp_path):
    path, answer = tmp_path / "reconnect.sh", gateway.answer
    gateway.answer = lambda path, form: (
        refused(403, "denied") if path.endswith("/decide") and not form.get("dry_run") else answer(path, form)
    )
    gateway.waiting = [waiting(held(1))]
    result = run("drop", *ALL, "--group", GROUP, "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 2 and not path.exists()


def test_many_hosts_need_a_file(gateway, tmp_path, monkeypatch):
    monkeypatch.setattr(fleet, "_LINES", 1)
    drop = ("drop", *ALL, "--group", GROUP)
    gateway.waiting = [waiting(held(1), held(2))] * 3
    result = run(*drop, "--yes")
    assert result.exit_code == 4 and "2 hosts would stay isolated" in result.stderr and not gateway.decided
    looked = run(*drop, "--dry-run")
    assert looked.exit_code == 0 and "add --reconnect-file FILE" in looked.stderr
    path = tmp_path / "reconnect.sh"
    assert run(*drop, "--yes", "--reconnect-file", str(path)).exit_code == 0
    assert path.read_text().count("endpoint-policy rejoin") == 2


@pytest.mark.parametrize("words", [("drop", *ALL, "--group", GROUP), ("drop", "--run-id", ID)])
def test_quiet_does_not_hide_a_host_that_stays_isolated(gateway, words):
    one(gateway, held(1))
    gateway.outcome = {"outcome": "dropped", "state": "failed", "revision": "5"}
    result = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--quiet", "workflow", "held", *words, "--yes"])
    assert result.exit_code == 0 and f"endpoint-policy rejoin --sid {org(91)}" in result.stderr


def test_hosts_that_came_after_the_list_are_not_forgotten(gateway, tmp_path):
    decide, path = gateway.decide, tmp_path / "reconnect.sh"
    gateway.decide = lambda oid, form: {
        **decide(oid, form), **({"hosts_isolated": 2} if oid == org(3) and not form.get("dry_run") else {}),
    }
    gateway.waiting = [waiting(held(1))]
    result = run("drop", *ALL, "--group", GROUP, "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 4 and "More hosts stay isolated than the list had, in 1 organization: Tenant 3" in result.stderr
    assert "NOT COMPLETE" in path.read_text() and f"# {org(3)}: more hosts stay isolated" in path.read_text()


@pytest.mark.parametrize("counted, pages", [
    (2, [waiting(held(1))]),
    # The same action on two pages is one host, not two.
    (2, [waiting(held(1), cursor="c1"), waiting(held(1), later=True)]),
    # The list counts two and has one.
    (1, [waiting(held(1), totals={"actions": 2, "hosts_isolated": 2, "asks_approval": 0, "at_least": False}, orgs=[
        {"oid": org(1), "actions": 2, "hosts_isolated": 2, "asks_approval": 0},
    ])]),
    # The list has both, and does not say which hosts they are.
    (2, [waiting(*(held(1, effect_id=effect, target_sensor=None, targets_withheld="permission") for effect in (ID, OLD)))]),
])
def test_a_drop_does_not_begin_without_the_name_of_every_host(gateway, tmp_path, counted, pages):
    for _, page in pages:
        for row in page["items"]:
            if row["target_sensor"] is None:
                del row["target_sensor"]
    path = tmp_path / "reconnect.sh"
    gateway.decide = lambda oid, form: {"oid": oid, "result": "decided", "actions": 2, "hosts_isolated": counted, "asks_approval": 0}
    drop = ("drop", *ALL, "--oid", org(1))
    gateway.waiting = [*pages, *pages]
    looked = run(*drop, "--dry-run")
    assert looked.exit_code == 4 and "so the drop would be refused" in looked.stderr
    result = run(*drop, "--yes", "--reconnect-file", str(path))
    assert result.exit_code == 4 and "so nothing was dropped" in result.stderr and "--run-id" in result.stderr
    assert all(form["dry_run"] for form in gateway.sent("held-actions/decide")) and not path.exists()
    # Nothing is lost when they are sent.
    gateway.waiting = [*pages]
    assert run("send", *ALL, "--oid", org(1), "--yes").exit_code == 0


@pytest.mark.parametrize("answer", [{"result": "not_restored"}, {"result": "unknown", "reason": "NOT_OPEN"}])
def test_the_file_names_each_organization_that_was_not_dropped_after_all(gateway, tmp_path, answer):
    decide, path = gateway.decide, tmp_path / "reconnect.sh"
    gateway.decide = lambda oid, form: decide(oid, form) if form.get("dry_run") else {"oid": oid, **answer}
    gateway.waiting = [waiting(held(1))]
    run("drop", *ALL, "--oid", org(1), "--yes", "--reconnect-file", str(path))
    assert "NOT COMPLETE" in path.read_text() and f"# {org(1)}: not dropped here" in path.read_text()


def test_one_drop_whose_answers_are_lost_names_its_host(gateway):
    one(gateway, held(1))
    gateway.failures = [None, None, *[(502, {"error": "x"})] * 4]
    result = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--quiet", "workflow", "held", "drop", "--run-id", ID, "--yes"])
    assert result.exit_code == 3 and "If it was dropped, its host stays isolated." in result.stderr
    assert f"endpoint-policy rejoin --sid {org(91)}" in result.stderr


def test_the_file_of_a_whole_drop_is_complete(gateway, tmp_path):
    gateway.waiting, path = [waiting(held(1), held(2))], tmp_path / "reconnect.sh"
    assert run("drop", *ALL, "--group", GROUP, "--yes", "--reconnect-file", str(path)).exit_code == 0
    assert path.read_text().count("endpoint-policy rejoin") == 2 and "NOT COMPLETE" not in path.read_text()


# ---- one ----


def one(gateway, *rows, **hold):
    gateway.waiting = [waiting(*rows)]
    gateway.jobs = [
        {
            "job_id": row["job_id"], "at": row["at"], "state": "needs_resolution", "reason": "restored", "revision": "4",
            "effect_id": row["effect_id"], "restore_hold": {**row["restore_hold"], **hold},
        }
        for row in rows
    ]


def test_one_action_is_sent_after_a_question(gateway, terminal):  # noqa: F811
    one(gateway, held(1))
    result = run("send", "--run-id", ID, "--reason", "the host is clean", input="y\n")
    assert result.exit_code == 0, result.output
    assert "This sends sensor.rejoin@1 on sensor" in result.stderr and "may happen a second time" in result.stderr
    form = gateway.sent("held-decision")[0]
    assert (form["decision"], form["expected_revision"], form["note"]) == ("send", "4", "the host is clean")
    assert document(result)["outcome"] == "sends"


@pytest.mark.parametrize("change", [
    {"job_revision": "5"}, {"at": {"step_id": "other", "path": [], "attempt": 1}}, {"restore_hold": {"since_ms": 9, "ends_ms": 10}},
])
def test_one_action_is_decided_only_as_it_was_shown(gateway, change):
    one(gateway, held(1))
    gateway.waiting = [waiting(held(1, **change))]
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code == 4 and "the action changed while this looked at it" in result.stderr
    assert not gateway.sent("held-decision")


@pytest.mark.parametrize("missing, said", [
    ({"unknown": [(1, "NOT_SUPPORTED")]}, '"reason_code": "NOT_SUPPORTED"'), ({"not_allowed": [1]}, '"error_code": "denied"'),
])
def test_a_list_that_nobody_could_read_does_not_say_that_an_action_is_gone(gateway, sdk, monkeypatch, missing, said):  # noqa: F811
    monkeypatch.setattr("limacharlie.sdk.workflows.Workflows.oid", org(1), raising=False)
    one(gateway, held(1))
    gateway.waiting = [waiting(**missing)]
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code != 0 and said in result.stderr and "any more" not in result.stderr


def test_an_outcome_that_is_not_known_here_is_no_success(gateway):
    one(gateway, held(1))
    gateway.outcome = {"outcome": "postponed", "state": "running", "revision": "5"}
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code == 3 and "Nobody knows whether this worked" in result.stderr


def test_the_commands_of_a_lost_drop_are_lines_of_their_own_at_a_terminal(gateway, monkeypatch):
    monkeypatch.setattr("limacharlie.commands.workflow._at_a_terminal", lambda: True)
    one(gateway, held(1))
    gateway.failures = [None, None, *[(502, {"error": "x"})] * 4]
    result = run("drop", "--run-id", ID, "--yes", output="table")
    rejoin = f"limacharlie --oid {org(1)} endpoint-policy rejoin --sid {org(91)}"
    assert result.exit_code == 3 and rejoin in [line.strip() for line in result.stderr.splitlines()]


def test_an_expired_approval_is_asked_for_again(gateway):
    one(gateway, held(1, restore_hold={"since_ms": 1, "ends_ms": 2, "asks_approval": True}))
    gateway.outcome = {"outcome": "asks_approval", "approval_id": OLD, "state": "approval", "revision": "5"}
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code == 0 and "Its approval has expired" in result.stderr
    assert f"The run waits for the approval {OLD}" in result.stderr


def test_one_dropped_rejoin_leaves_its_host_isolated(gateway):
    one(gateway, held(1))
    gateway.outcome = {"outcome": "dropped", "state": "failed", "revision": "5"}
    result = run("drop", "--run-id", ID, "--yes")
    # The step has failed, as it was asked to.
    assert result.exit_code == 0, result.output
    assert f"endpoint-policy rejoin --sid {org(91)}" in result.stderr


def test_one_drop_says_first_that_nobody_can_name_its_host(gateway, terminal):  # noqa: F811
    row = held(1)
    del row["target_sensor"]
    one(gateway, row)
    find = f"To find the host: limacharlie workflow run changes --run-id {OLD} --hosts-isolated"
    asked = run("drop", "--run-id", ID, input="n\n")
    assert find in asked.stderr and not gateway.sent("held-decision")
    one(gateway, row)
    gateway.outcome = {"outcome": "dropped", "state": "failed", "revision": "5"}
    done = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--quiet", "workflow", "held", "drop", "--run-id", ID, "--yes"])
    assert done.exit_code == 0 and find in done.stderr


def test_an_answer_that_is_lost_is_asked_for_again_with_the_same_key(gateway):
    one(gateway, held(1))
    gateway.failures = [None, None, (502, {"error": "x"})]
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code == 0, result.output
    keys = [form["idempotency_key"] for form in gateway.sent("held-decision")]
    assert len(keys) == 2 and len(set(keys)) == 1


def test_an_action_whose_answers_are_lost_can_be_sent_again_and_no_other(gateway):
    lost = (502, {"error": "x"})
    one(gateway, held(1), held(1, TICKET, job=OLD))
    gateway.failures = [None, None, *[lost] * 4]
    result = run("send", "--run-id", ID, "--job-id", ID, "--reason", "it is clean", "--yes")
    pinned = f"held send --run-id {ID} --job-id {ID} --effect-id {OLD} --reason 'it is clean'"
    assert result.exit_code == 3 and "Nobody knows whether this worked" in result.stderr and pinned in result.stderr
    # It did not work: the printed command sends the same request, with the same key.
    pinned_again = ("send", "--run-id", ID, "--job-id", ID, "--effect-id", OLD, "--reason", "it is clean", "--yes")
    one(gateway, held(1))
    assert run(*pinned_again).exit_code == 0
    assert len({canonical(form) for form in gateway.sent("held-decision")}) == 1
    # After another restore it waits anew. The old answer would not be about that.
    one(gateway, held(1, restore_hold={"since_ms": 5, "ends_ms": 6}))
    assert run(*pinned_again).exit_code == 0
    assert len({form["idempotency_key"] for form in gateway.sent("held-decision")}) == 2
    # It worked, and the next action of the same job waits now.
    one(gateway, held(1, effect_id=ID))
    gateway.calls = []
    result = run("send", "--run-id", ID, "--job-id", ID, "--effect-id", OLD, "--yes")
    assert result.exit_code == 4 and "this action does not wait any more" in result.stderr
    assert not gateway.sent("held-decision")


@pytest.mark.parametrize("answers, code, said", [
    # The refusal of a later try says nothing about the first one.
    ([(502, {"error": "x"}), refused(403, "denied")], 3, "Nobody knows whether this worked"),
    ([refused(503, "unavailable", reason_code="CAPACITY_BUSY")] * 4, 1, "Nothing was done. Send it again in some minutes"),
    ([refused(409, "conflict", reason_code="CAPACITY_BUSY")] * 4, 4, "Nothing was done. Send it again in some minutes"),
    ([(502, {"error": "x"}), *[refused(503, "unavailable", reason_code="CAPACITY_BUSY")] * 3], 3, "Nobody knows"),
])
def test_what_one_decision_says_when_it_was_not_answered(gateway, answers, code, said):
    one(gateway, held(1))
    gateway.failures = [None, None, *answers]
    result = run("drop", "--run-id", ID, "--yes")
    assert result.exit_code == code and said in result.stderr and "held drop --run-id" in result.stderr


def test_who_may_not_decide_is_told_so(gateway):
    one(gateway, held(1))
    gateway.failures = [None, None, refused(403, "denied", reason_code="DECIDER_NOT_ALLOWED")]
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code != 0 and "one of them has to send or drop" in result.stderr
    assert "You cannot decide it" not in result.stderr

    one(gateway, held(1))
    gateway.failures = [None, None, refused(403, "denied", reason_code="DECIDER_NOT_ALLOWED", cannot_decide="unnamed")]
    result = run("send", "--run-id", ID, "--yes")
    assert "You cannot decide it: the service cannot tell who you are. When the policy names" in result.stderr


def test_several_actions_of_a_run_need_a_step(gateway):
    other = held(1, TICKET, job=OLD, at={"step_id": "tell", "path": [], "attempt": 1})
    one(gateway, held(1), other)
    result = run("send", "--run-id", ID, "--yes")
    assert result.exit_code != 0 and "2 actions wait (steps: act, tell). Choose a step" in result.stderr
    one(gateway, held(1), other)
    assert run("send", "--run-id", ID, "--step", "act", "--yes").exit_code == 0


@pytest.mark.parametrize("args, said", [
    (("send",), "say which actions"),
    (("send", "--run-id", ID, "--everything"), "say which actions"),
    (("send", "--workflow", "contain"), "say why with --reason"),
    (("send", *ALL, "--step", "act"), "go with --run-id"), (("send", *ALL, "--effect-id", OLD), "go with --run-id"),
    (("drop", "--run-id", ID, "--group", GROUP), "leave out"),
    (("drop", *ALL, "--decision-id", "x"), "--decision-id is"),
])
def test_a_request_that_makes_no_sense_reaches_nobody(gateway, args, said):
    result = run(*args)
    assert result.exit_code != 0 and said in result.stderr and not gateway.calls


# ---- the answers of the service ----


def test_the_sdk_refuses_an_answer_that_does_not_fit_the_request(gateway, sdk):  # noqa: F811
    one(gateway, held(1))
    request = {"run_id": ID, "decision": "drop", "idempotency_key": "k", **sdk.held_action(ID)}
    for outcome in ("sends", "asks_approval"):
        gateway.outcome = {"outcome": outcome, "state": "running", "revision": "5"}
        with pytest.raises(WorkflowsError):
            sdk.decide_held_action(**request)
    for rows in ((held(1, TICKET), held(2)), (held(2), held(1)), (held(3),)):
        gateway.waiting = [waiting(*rows)]
        with pytest.raises(WorkflowsError):
            sdk.fleet_held_actions(oids=[org(1), org(2)])


@pytest.mark.parametrize("wrong", [
    {"totals": {"actions": 3, "hosts_isolated": 1, "asks_approval": 0, "at_least": False}},
    {"totals": {"actions": 2, "hosts_isolated": 1, "asks_approval": 0, "at_least": True}}, {"orgs": []},
    # An organization that has a row was asked, so more of them have rows than were asked. And who was asked is always said.
    {"asked": 0, "not_allowed": [org(3)], "not_allowed_count": 9}, {"asked": None}, {"not_allowed_count": None},
    {"asked": None, "not_allowed_count": None},
])
def test_the_totals_are_those_of_the_organizations(gateway, sdk, wrong):  # noqa: F811
    good = waiting(held(1), held(1, TICKET))[1]
    gateway.waiting = [(200, good), (200, {k: v for k, v in {**good, **wrong}.items() if v is not None})]
    assert sdk.fleet_held_actions()["totals"]["actions"] == 2
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_held_actions()


@pytest.mark.parametrize("asked, refused_one, late", [(1, 2, 2), (1, 9, 2), (2, 9, None)])
def test_the_pages_are_about_the_organizations_of_the_first(gateway, sdk, asked, refused_one, late):  # noqa: F811
    status, first = waiting(held(1), cursor="c1", not_allowed=[refused_one])
    first["asked"] = asked
    gateway.waiting = [(status, first), waiting(held(2), later=True)] * 2
    pages = sdk.fleet_held_actions_pages(group_id=GROUP)
    assert [next(pages)["items"], next(pages)["items"]] == [[held(1)], [held(2)]]
    if late is None:
        assert not list(pages)
    else:
        with pytest.raises(WorkflowsError, match="selection_changed"):
            next(pages)
        result = run("list", "--group", GROUP, "--all")
        assert result.exit_code == 4 and "The list is incomplete (selection_changed)" in result.stderr
    # Who goes on from a cursor does not know who was asked.
    gateway.waiting = [waiting(held(2), later=True)]
    assert len(list(sdk.fleet_held_actions_pages(group_id=GROUP, cursor="c1"))) == 1


def test_parts_are_put_together_with_the_hosts_first(gateway, monkeypatch):
    monkeypatch.setattr(fleet, "_PART", 2)
    gateway.waiting = [
        waiting(held(1), held(1, TICKET)), waiting(held(3), at_least=True), (502, {"error": "x"}), (502, {"error": "x"}),
        (502, {"error": "x"}), (502, {"error": "x"}),
    ]
    result = run("list", "--group", GROUP)
    shown = document(result)
    assert result.exit_code == 3
    assert [row["host_isolated"] for row in shown["items"]] == [True, True, False]
    assert shown["totals"] == {"actions": 3, "hosts_isolated": 2, "asks_approval": 0, "at_least": True}
    assert shown["unknown"] == [{"oid": org(5), "reason": "NOT_READ"}]
    assert json.loads(canonical(shown)) == shown


# ---- what else says that a restore left something open ----


def flow(*args, output="table"):
    return CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", output, "workflow", "run", *args])


def test_the_jobs_say_until_when_an_action_waits_and_what_was_not_sent_again(gateway):
    asks = {"since_ms": 1, "ends_ms": 612_800_000, "asks_approval": True}
    one(gateway, held(1, restore_hold=asks))
    gateway.jobs.append({
        "job_id": OLD, "at": {"step_id": "tell", "path": [], "attempt": 1}, "state": "needs_resolution",
        "reason": "restored_unclear", "revision": "4", "can_check_again": True,
    })
    shown = flow("jobs", "--run-id", ID).stdout
    assert "(run reconcile --outcome lookup --evidence-ref TICKET):" in shown
    assert f"tell  --job-id {OLD}" in shown and "act  --job-id" not in shown
    assert "Waits for workflow held send or held drop until" in shown
    assert "act  1970-01-08 02:13:20 UTC, send asks for its approval again" in shown
    assert "Unclear since a restore: the action may have been done" in shown


def test_the_changes_say_what_to_do_about_a_restore(gateway, monkeypatch):
    change = {
        "run_id": ID, "workflow": "contain", "at": {"step_id": "act", "path": [], "attempt": 1}, "operation": TICKET,
        "state": "unclear", "sent_ms": 1000,
    }
    counts = {"applied": 0, "not_applied": 0, "unclear": 2, "in_progress": 0, "already_done": 0, "hosts_isolated": 0}
    gateway.failures = [(200, {
        "items": [{**change, "change_id": "c1", "reason": "restored"}, {**change, "change_id": "c2", "reason": "restored_unclear"}],
        "counts": counts, "complete": True,
    })]
    said = flow("changes", "--run-id", ID).stderr
    assert "To decide: workflow held send or workflow held drop" in said
    assert "With the reason restored_unclear nobody knows, since a restore, whether an action was done." in said
