"""What a run is about, what it changed, and why an approval is asked. Offline only."""

import json
import re
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import WorkflowsError, rollback_policy_document
from limacharlie.workflow.contract import canonical, sha256
from tests.unit.test_workflow_failed_step import LIVE, update  # noqa: F401
from tests.unit.test_workflow_testing import PROJECTS
from tests.unit.test_workflow_waits import asked, invoke, older, pages
from tests.unit.test_workflow_wave2 import CHILD, ID, OLD, cli_sdk, sdk, send  # noqa: F401
from tests.unit.test_workflow_wave3 import RUN

SID = "11111111-2222-4333-8444-555555555555"
ABOUT = {
    "subject": "Isolate ws-14", "subject_from": "workflow",
    "sensor": {"sid": SID, "hostname": "ws-14", "from": "event"}, "case": {"number": 4411, "from": "workflow"},
}
CHANGES = ("run", "changes", "--run-id", ID)
COUNTS = {"applied": 1, "not_applied": 0, "unclear": 1, "in_progress": 0, "already_done": 0, "hosts_isolated": 0}


def change(run_id=ID, **more):
    return {
        "change_id": "c1", "run_id": run_id, "workflow": "contain", "at": {"step_id": "isolate", "path": [], "attempt": 1},
        "operation": "sensor.isolate@1", "state": "applied", "sent_ms": 1000, **more,
    }


def changes(*items, complete=True, **more):
    return {"complete": complete, "counts": COUNTS, "items": list(items), **more}


# ---- find a run ----


def test_find_goes_out_with_the_other_filters(cli_sdk, send):  # noqa: F811
    send.side_effect = pages(
        {"items": [], "cursor": "c1"}, {"items": [], "cursor": "c2", "find_from_ms": 5},
        {"items": [{**RUN, "about": ABOUT}], "find_from_ms": 4},
    )
    result = invoke("run", "list", "--find", "WS-14", "--find-in", "sensor", "--workflow", "contain", "--all")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert shown["items"][0]["about"] == ABOUT and shown["find_from_ms"] == 5
    assert "Runs created before 1970-01-01 00:00:00 UTC may be missing" in result.stderr
    wanted = {"find": "WS-14", "find_in": "sensor", "workflow": "contain", "limit": 100}
    assert asked(send) == [wanted, {**wanted, "cursor": "c1"}, {**wanted, "cursor": "c2"}]


def test_a_page_of_a_search_does_not_promise_more_hits(cli_sdk, send):  # noqa: F811
    send.side_effect = pages({"items": [RUN], "cursor": "c1"}, {"items": [RUN], "cursor": "c1"})
    said = invoke("run", "list", "--find", "ws-14").stderr
    assert "The search has not read all runs yet: add --all, or repeat the command with --cursor=c1" in said
    assert "There is more" not in said
    assert "There is more: add --all" in invoke("run", "list").stderr


def test_a_record_is_shown_whole_in_a_terminal(cli_sdk, send):  # noqa: F811
    record = {
        "data": {"version": 3, "approvers": ["ana@example.com", "bo\u202e@example.com"], "monitor": {"channel": "soc"}},
        "usr_mtd": {"enabled": True, "tags": []}, "sys_mtd": {"etag": "e1", "write_version": "w1"},
    }
    send.side_effect = lambda *a, **k: (200, canonical(record))
    shown = invoke("policy", "get", "demo", output="table").stdout
    assert "  approvers:\n" in shown and "- ana@example.com\n" in shown and "    channel: soc\n" in shown
    # A character that turns the text around it is not printed as it is.
    assert "\\U0000202E" in shown and "\u202e" not in shown
    assert json.loads(invoke("policy", "get", "demo").stdout) == record


@pytest.mark.parametrize("more", [(), ("--all",)])
def test_a_search_that_did_not_look_at_changes_says_so(cli_sdk, send, more):  # noqa: F811
    said = "This search did not look at what the runs changed: that needs workflow.approve."
    page = {"items": [], "changes_not_searched": True}
    send.side_effect = pages({**page, "cursor": "c1"}, page) if more else pages(page)
    result = invoke("run", "list", "--find", "ws-14", *more)
    assert result.exit_code == 0 and result.stderr.count(said) == 1
    assert json.loads(result.stdout) == page
    # Without the field nobody knows whether changes were searched, so nothing is said.
    send.side_effect = pages({"items": []})
    assert "what the runs changed" not in invoke("run", "list", "--find", "ws-14", *more).stderr


def test_an_alert_names_the_run_and_the_step_to_open(cli_sdk, send):  # noqa: F811
    alert = {"workflow": "contain", "state": "open", "changed_ms": 1000}
    page = {"items": [
        {**alert, "reason": "approval", "message": "sent", "run_id": ID, "step_id": "isolate"}, {**alert, "reason": "silence"},
    ]}
    send.side_effect = pages(page, page)
    assert json.loads(invoke("monitors", output="json").stdout) == page
    shown = CliRunner().invoke(cli, ["-W", "--output", "table", "workflow", "monitors"]).stdout
    lines = [re.split(r" {2,}", line.strip()) for line in shown.splitlines()]
    assert ["contain", "open (approval)", "1970-01-01 00:00:01 UTC", "sent", "isolate", ID] in lines
    assert ["contain", "open (silence)", "1970-01-01 00:00:01 UTC", "-", "-", "-"] in lines


@pytest.mark.parametrize("option", [("--find", ""), ("--find", "a\nb"), ("--find", "x" * 257), ("--find-in", "host")])
def test_a_text_that_no_run_can_have_is_not_sent(cli_sdk, send, option):  # noqa: F811
    result = invoke("run", "list", *option)
    assert result.exit_code != 0 and not send.called


def test_find_in_an_older_region(cli_sdk, send):  # noqa: F811
    send.return_value = older("find is not a known field; the known fields are state and workflow", "find")
    result = invoke("run", "list", "--find", "ws-14")
    assert result.exit_code == 4 and json.loads(result.stderr)["message"] == "this region does not support find yet"


def test_a_subject_cannot_leave_its_cell(cli_sdk, send):  # noqa: F811
    # The schema refuses the usual control characters, and lets these two through.
    subject = "Tag ‮gnp\u009b2J"
    send.return_value = pages({"items": [{**RUN, "about": {"subject": subject}}, RUN]})[0]
    shown = invoke("run", "list", output="table")
    assert shown.exit_code == 0, shown.output
    assert "Tag \\U0000202Egnp\\x9b2J" in shown.stdout
    assert "‮" not in shown.stdout and "\u009b" not in shown.stdout


# ---- what a run changed ----


def test_the_changes_of_a_run_and_of_the_runs_below_it(cli_sdk, send):  # noqa: F811
    owed = {"state": "owed", "due_ms": 3000, "obligation_id": "o1"}
    first = change(target_sensor={"sid": SID, "hostname": "ws-14‮"}, undo=owed, ai_asks=["verdict"])
    second = change(CHILD, workflow="tell", operation="http.send@1", connection="tickets", state="unclear")
    send.side_effect = pages(changes(first, cursor="c1"), changes(second))
    result = invoke(*CHANGES, "--all")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == changes(first, second)
    assert "What the whole run changed: 1 applied, 1 unclear." in result.stderr and "run reconcile" in result.stderr
    assert asked(send) == [{"limit": 100}, {"limit": 100, "cursor": "c1"}]
    assert send.call_args_list[0].args[0].endswith(f"/runs/{ID}/changes")

    into_case = change(operation="cases.update@2", target_label="7")
    send.side_effect = pages(changes(first, second, change(targets_withheld=True, by_person=True), into_case))
    table = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", *CHANGES])
    assert table.exit_code == 0 and "‮" not in table.stdout
    assert f"sensor {SID} (ws-14\\U0000202E)" in table.stdout and "needs workflow.approve" in table.stdout
    assert re.search(r"cases\.update@2 +applied +case 7 ", table.stdout)
    assert "owed at 1970-01-01 00:00:03 UTC" in table.stdout and "applied, says a person" in table.stdout
    assert "maybe not made" not in table.stdout
    send.side_effect = pages(changes(change(operation="cases.merge@1", target_label="7", maker_unknown=True)))
    table = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", *CHANGES])
    assert re.search(r"cases\.merge@1 +applied, maybe not made by this run +case 7 ", table.stdout), table.stdout


def test_a_list_that_may_miss_changes_says_so(cli_sdk, send):  # noqa: F811
    none = dict.fromkeys(COUNTS, 0)
    send.return_value = pages({**changes(complete=False), "counts": none})[0]
    result = invoke(*CHANGES)
    assert result.exit_code == 0 and "No action went out that is in this list." in result.stderr
    assert "there may be more" in result.stderr


def test_counts_that_stopped_early_are_no_all_clear(cli_sdk, send):  # noqa: F811
    none = {**dict.fromkeys(COUNTS, 0), "at_least": True}
    send.return_value = pages({**changes(), "counts": none})[0]
    result = invoke(*CHANGES)
    assert result.exit_code == 0 and "No action went out" not in result.stderr
    assert "there may be more of every kind" in result.stderr
    assert "Hosts may stay isolated that were not counted" in result.stderr
    send.return_value = pages({**changes(change()), "counts": {**COUNTS, "hosts_isolated": 1, "at_least": True}})[0]
    result = invoke(*CHANGES)
    assert "What the whole run changed: at least 1 applied, at least 1 unclear." in result.stderr
    assert "At least 1 host stays isolated until someone reconnects it." in result.stderr

    # A page of the isolated hosts can be empty and still not be the last.
    look = f"workflow run changes --run-id {RUN['run_id']} --hosts-isolated --all"
    for hosts, said in ((0, "it may have left hosts isolated."), (3, "until someone reconnects them: at least 3")):
        counts = {**none, "hosts_isolated": hosts}
        send.side_effect = pages({**RUN, "state": "cancelled"}, {**changes(cursor="c1"), "counts": counts})
        result = invoke("run", "get", "--run-id", ID)
        assert result.exit_code == 0 and said in result.stderr and look in result.stderr, result.stderr


def test_the_hosts_that_a_run_left_isolated(cli_sdk, send):  # noqa: F811
    lost = change(CHILD, state="unclear", target_sensor={"sid": SID, "hostname": "ws-14‮"}, host_isolated=True)
    only = {**changes(lost), "counts": {**COUNTS, "hosts_isolated": 1}}
    send.side_effect = pages(only)
    result = invoke(*CHANGES, "--hosts-isolated", output="table")
    assert result.exit_code == 0 and asked(send) == [{"hosts_isolated": True}]
    assert "stays isolated" in result.stdout
    assert "1 host stays isolated until someone reconnects it. To list only that: --hosts-isolated" in result.stderr

    # A run that was cut short says it by itself. The run on stdout stays as the service sent it.
    for state, hosts in (("cancelled", True), ("completed", False), ("executing", False)):
        send.reset_mock()
        send.side_effect = pages({**RUN, "state": state}, {**only, "counts": {**COUNTS, "hosts_isolated": 30}})
        result = invoke("run", "get", "--run-id", ID)
        assert result.exit_code == 0 and json.loads(result.stdout) == {**RUN, "state": state}
        assert ("Hosts that the run left isolated, until someone reconnects them: 30\n"
                f"  sensor {SID} (ws-14\\U0000202E) (nobody knows whether it was isolated)\n"
                f"  All of them: workflow run changes --run-id {RUN['run_id']} --hosts-isolated --all" in result.stderr) is hosts
        assert send.call_count == 1 + hosts


@pytest.mark.parametrize("answer, said", [
    ((403, {"error_code": "denied", "retryable": False}), True),
    ((400, {"error_code": "invalid", "retryable": False, "reason_code": "NOT_SUPPORTED"}), False),
])
def test_a_run_is_shown_also_when_its_changes_are_not(cli_sdk, send, answer, said):  # noqa: F811
    run = {**RUN, "state": "cancelled"}
    send.side_effect = [*pages(run), (answer[0], canonical(answer[1]))]
    result = invoke("run", "get", "--run-id", ID)
    assert result.exit_code == 0 and json.loads(result.stdout) == run
    assert ("To see which hosts it left isolated" in result.stderr) is said


@pytest.mark.parametrize("command", [
    ("run", "cancel", "--run-id", ID, "--expected-revision", "1", "--idempotency-key", "k1"),
    ("policy", "revoke", "--selector", "workflow", "--value", "contain", "--expected-generation", "0",
     "--idempotency-key", "k1", "--reason", "wrong host"),
])
def test_a_cancel_and_a_revocation_say_that_they_take_nothing_back(cli_sdk, send, command):  # noqa: F811
    # Known before the answer comes, whatever it is.
    send.return_value = 503, canonical({"error_code": "unavailable", "retryable": True})
    result = invoke(*command)
    assert result.exit_code != 0 and send.called
    assert result.stderr.startswith("What the workflow already did stays done. Hosts it isolated stay isolated until")


def test_a_region_without_the_list_of_changes(cli_sdk, send):  # noqa: F811
    send.return_value = 400, canonical({"error_code": "invalid", "retryable": False, "reason_code": "NOT_SUPPORTED"})
    result = invoke(*CHANGES)
    assert result.exit_code == 4 and "does not have the list of changes yet" in json.loads(result.stderr)["hint"]


# ---- an approval ----


APPROVAL = {
    "approval_id": OLD, "intent_sha256": ID, "operation": "sensor.isolate@1", "binding": "b", "target_ref": ID,
    "arguments_sha256": ID, "fields": {"sid": SID}, "quorum": 1, "votes": 0, "expires_at_ms": 9999999999999,
    "about": ABOUT,
    "reason": {
        "text": 'The AI says "malicious‮"', "parts": [{"text": "The AI says "}, {"text": "malicious‮", "name": "verdict"}],
    },
    "deciders": {"entries": ["ana@provider.example"], "may_decide": False},
}


def test_why_an_approval_is_asked_and_who_may_decide(cli_sdk, send, tmp_path):  # noqa: F811
    ask = ("run", "approval", "--run-id", ID, "--approval-id", OLD)
    send.return_value = pages(APPROVAL)[0]
    result = invoke(*ask)
    assert result.exit_code == 0 and json.loads(result.stdout) == APPROVAL
    shown = invoke(*ask, output="table").stdout
    assert '\nreason:\n  The AI says "malicious\\U0000202E"\n' in shown
    assert "who may decide:\n  entries:\n  - ana@provider.example\n  may_decide: false\n" in shown
    # Saved to a private file, the text is not repeated on the screen.
    saved = invoke(*ask, "--out", str(tmp_path / "approval.json"))
    assert saved.exit_code == 0 and json.loads(saved.stdout) == {"saved": True}
    assert json.loads((tmp_path / "approval.json").read_bytes()) == APPROVAL


def test_the_reason_of_a_waiting_approval_in_a_list(cli_sdk, send):  # noqa: F811
    waiting = {"approval_id": OLD, "operation": "sensor.tag@1", "expires_at_ms": 5, "reason": "Tag‮ it"}
    send.return_value = pages({"items": [{**RUN, "pending_approvals": [waiting]}]})[0]
    result = invoke("run", "list")
    assert result.exit_code == 0 and f"Approval {OLD}: reason: Tag\\U0000202E it\n" in result.stderr


# ---- the policy and the profile ----


def test_who_may_decide_is_a_live_control(update):  # noqa: F811
    result, written = update(
        "--approver", "ana@provider.example", "--approver", "key:k-1", "--approver", "ana@provider.example",
        "--monitor-approvals", "--monitor-approval-channel", "leads",
    )
    assert result.exit_code == 0, result.output
    assert written[0][2]["approvers"] == ["ana@provider.example", "key:k-1"]
    assert written[0][2]["monitor"] == {**LIVE["monitor"], "approvals": True, "approval_channel": "leads"}
    result, written = update("--monitor-approval-channel", "leads")
    assert result.exit_code == 4 and not written and "monitor.approval_channel needs monitor.approvals" in result.output
    for wrong in ("ana", "key:", "a b@c"):
        result, written = update("--approver", wrong)
        assert result.exit_code == 4 and not written
    result, written = update("--approver", "ana@provider.example", "--unset", "approvers")
    assert result.exit_code == 4 and not written

    escalated = {"approvals": True, "approval_escalation": {"after_seconds": 3600, "channel": "leads", "approvers": ["key:k-1"]}}
    result, written = update("--file", "-", input=json.dumps({"monitor": escalated}))
    assert result.exit_code == 4 and not written and "monitor.approval_escalation.approvers needs approvers" in result.output
    result, written = update(
        "--file", "-", input=json.dumps({"monitor": escalated, "approvers": ["ana@provider.example"]})
    )
    assert result.exit_code == 0 and written[0][2]["monitor"] == {**LIVE["monitor"], **escalated}

    base = {k: v for k, v in LIVE.items() if k in ("version", "package_sha256", "profile", "profile_sha256")}
    # A rollback never brings an old list of approvers back.
    old, now = {**base, "approvers": ["old@provider.example"]}, {"approvers": ["ana@provider.example"]}
    assert rollback_policy_document(old, now) == {**base, **now}
    assert rollback_policy_document(old, {}) == base


def test_a_setting_that_could_have_no_effect_is_refused_before_it_is_sent(sdk):  # noqa: F811
    """policy_settings.json is the same file in the Go SDK, and the service gives the same answers to it"""
    raw = (PROJECTS / "policy_settings.json").read_bytes()
    # A change belongs in the other copy too.
    assert sha256(raw) == "24e99ad659c5f1d341e199207a355c67b8f9befd9869d1e7a88de4cc3d3774eb"
    cases = json.loads(raw)
    base = {k: v for k, v in LIVE.items() if k in ("version", "package_sha256", "profile", "profile_sha256")}
    assert len(cases["accepted"]) == 17 and len(cases["refused"]) == 52
    with patch.object(sdk, "_write", return_value={"etag": "e"}) as write:
        for case in cases["accepted"]:
            policy = {**base, **case["policy"]}
            sdk.save_policy("contain", policy, etag="0", expected_version="")
            assert write.call_args.args[2] == policy, case["name"]
        write.reset_mock()
        for case in cases["refused"]:
            with pytest.raises(ValueError) as refused:
                sdk.save_policy("contain", {**base, **case["policy"]}, etag="0", expected_version="")
            assert case.get("says", "") in str(refused.value), case["name"]
            with pytest.raises(ValueError):
                rollback_policy_document({**base, **case["policy"]}, case["policy"])
        write.assert_not_called()


def test_a_release_of_before_a_rule_can_be_read(sdk, send):  # noqa: F811
    old = {"ai_agents": ["a"], "ai_max_budget_usd": 1, "ai_max_steps": 2, "monitor": {"failures": True, "approval_channel": "x"}}
    policy = {k: v for k, v in LIVE.items() if k in ("version", "package_sha256", "profile", "profile_sha256")} | old
    entry = {
        "release_sha256": ID, "package_sha256": policy["package_sha256"], "profile": policy["profile"], "policy": policy,
        "selected_ms": 1, "live": False, "author": "user:a",
    }
    send.return_value = 200, canonical({"workflow": "contain", "items": [entry]})
    assert sdk.release_history("contain")[0]["policy"] == policy
    with pytest.raises(ValueError, match="monitor.approval_channel needs"):
        rollback_policy_document(policy, policy)


def test_a_profile_names_the_records_of_its_agents(cli_sdk, send):  # noqa: F811
    send.return_value = 200, b"{}"
    for name, taken in (("SOC triage", True), ("a/b", False), ("", False)):
        send.reset_mock()
        with pytest.raises((ValueError, WorkflowsError)) as refused:
            cli_sdk.save_workflow("demo", ID, {"default": {"agents": {"triage": name}}}, etag="0", expected_version="")
        # The one that is taken goes out, and only the empty receipt is refused.
        assert isinstance(refused.value, WorkflowsError) == taken == send.called
