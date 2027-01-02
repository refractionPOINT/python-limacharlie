"""What a run is about, what it changed, and why an approval is asked. Offline only."""

import json
import re
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from limacharlie import output
from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.sdk.workflows import WorkflowsError, rollback_policy_document
from limacharlie.workflow.contract import DEFS, canonical, sha256
from tests.unit.test_workflow_failed_step import LIVE, update  # noqa: F401
from tests.unit.test_workflow_later_service import HEALTH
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


def test_a_run_that_begins_later_and_one_that_handled_failures(cli_sdk, send):  # noqa: F811
    later = {**RUN, "state": "active", "not_before_ms": 4102444800000}
    begun = {**RUN, "state": "active", "not_before_ms": 1000}
    handled = {**RUN, "handled_failures": {
        "count": 2, "step_id": "enrich", "use": "http.send@1", "reason": "unknown", "status": 503, "detail_code": "service_error",
    }}
    send.side_effect = pages(later)
    assert "The run was accepted, and begins at 2100-01-01 00:00:00 UTC." in invoke("run", "get", "--run-id", ID).stderr
    send.side_effect = pages(begun)
    assert "begins at" not in invoke("run", "get", "--run-id", ID).stderr
    send.side_effect = pages(handled)
    assert "Failures that the flow handled: 2. The first: step enrich (unknown, status 503, service_error)" in invoke(
        "run", "get", "--run-id", ID
    ).stderr
    send.side_effect = pages({"items": [later, begun]})
    shown = CliRunner().invoke(cli, ["-W", "--output", "table", "workflow", "run", "list"]).stdout
    assert shown.count("begins") == 1 and "begins 2100-01-01" in shown


@pytest.mark.parametrize("reason, why", [
    ("start_pace", " It waits because the organization asks for more starts now than its part of the region, and begins sooner when there is room."),
    ("delayed", " Whoever started it asked for this delay."),
    (None, ""),
])
def test_a_run_that_begins_later_says_why(cli_sdk, send, reason, why):  # noqa: F811
    later = {**RUN, "state": "active", "not_before_ms": 4102444800000, **({"reason": reason} if reason else {})}
    send.side_effect = pages(later)
    assert f"The run was accepted, and begins at 2100-01-01 00:00:00 UTC.{why}\n" in invoke("run", "get", "--run-id", ID).stderr


# ---- what is wrong with a workflow ----


def test_every_cause_that_holds_alerts_has_words_and_advice():
    entry = DEFS["StartsWaitingForLimit"]["properties"]
    assert {cause for cause in workflow._START_LIMITS if isinstance(cause, str)} == set(entry["limit"]["enum"])
    scoped = [cause for cause in workflow._START_LIMITS if not isinstance(cause, str)]
    assert set(scoped) == {(limit, scope) for limit in ("max_starts_per_hour", "run_budget") for scope in entry["scope"]["enum"]}


def test_starts_that_wait_for_a_review():
    for waiting, shown in ((3, "3 waiting"), (10000, "10000+ waiting")):
        said = workflow._limit_lines([{"limit": "review", "waiting": waiting, "since_ms": 1000}])
        assert said.startswith(f"{shown} since 1970-01-01 00:00:01 UTC, because only an update of the policy allows them")
        assert said.endswith("(limacharlie workflow review list --state awaiting_review).")
    # The command reads the organization whose health it is.
    health = {"workflow": "triage", "starts_waiting_for_limit": [{"limit": "review", "waiting": 3}]}
    for environment, named in ((None, ""), ("exp", "--env exp ")):
        line, = workflow._health_lines(health, "an-org", environment)
        assert f"(limacharlie {named}--oid an-org workflow review list --state awaiting_review)" in line
    # The other limits are counted whole.
    assert "10000 waiting" in workflow._limit_lines([{"limit": "max_active", "waiting": 10000}])


def test_a_limit_of_the_organization_has_its_own_advice():
    both = [{"limit": "max_starts_per_hour", "scope": scope, "waiting": 1} for scope in ("workflow", "organization")]
    own, shared = (workflow._limit_lines([entry]) for entry in both)
    assert "of the hourly limit of the workflow" in own and "Raise it in the policy" in own
    assert "used up the starts that they share" in shared and "its own max_starts_per_hour" in shared
    assert workflow._limit_lines(both) == f"{own} {shared}"
    budgets = [{"limit": "run_budget", "scope": scope, "expired_last_hour": 1, "waiting": 0} for scope in ("workflow", "organization")]
    own, shared = (workflow._limit_lines([entry]) for entry in budgets)
    assert "budget set --workflow" in own and "budget of the organization" in shared
    # A scope that this version does not know has the words of the limit.
    assert "the runs of the month were used up" in workflow._limit_lines([{**budgets[0], "scope": "moon"}])


def stop(n, at, **more):
    return {"stop_id": f"00000000-0000-4000-8000-00000000000{n}", "scope": "workflow", "workflow": "contain", "at_ms": at, **more}


def test_every_stop_that_holds_a_workflow_is_told(cli_sdk, send):  # noqa: F811
    status = {
        "workflow": "contain", "state": "blocked", "reason": "STOPPED", "stop": stop(1, 3000, by_label="ana@provider.example"),
        "other_stops": [stop(2, 2000, scope="everything", reason="bad\x9b2J release"), stop(3, 1000, via_child="isolate")],
    }
    send.return_value = 200, canonical({**status, "other_stops_more": 1})
    result = invoke("status", "get", "contain")
    assert json.loads(result.stdout)["other_stops"] == status["other_stops"]
    said = result.stderr
    assert "contain is stopped since 1970-01-01 00:00:03 UTC by ana@provider.example." in said
    assert "Every workflow is stopped since 1970-01-01 00:00:02 UTC: bad\\x9b2J release" in said
    assert "isolate, a child workflow of contain, is stopped since 1970-01-01 00:00:01 UTC." in said
    for n in (1, 2, 3):
        assert said.count(f"fleet lift --stop-id {stop(n, 0)['stop_id']} ") == 1
    assert "1 more stop holds it." in said
    send.return_value = 200, canonical(status)
    assert "more stop" not in invoke("status", "get", "contain").stderr


def test_what_earlier_stops_left_behind_can_be_looked_up(cli_sdk, send):  # noqa: F811
    lifted = {"stop": stop(1, 3000), "lifted": {"at_ms": 4000, "by_label": "ana\x9b2J", "reason": "fixed"}}
    earlier = [lifted, {"stop": stop(2, 2000), "lifted": {"at_ms": 2500}}, {"stop": stop(3, 1000)}, {"stop": stop(4, 500)}]
    status = {"workflow": "contain", "state": "ready", "earlier_stops": earlier[:3]}
    send.return_value = 200, canonical(status)
    result = invoke("status", "get", "contain")
    assert result.exit_code == 0 and json.loads(result.stdout) == status
    first, _, second, _, third, last = result.stderr.splitlines()
    assert first == (
        "A stop of 1970-01-01 00:00:03 UTC ended runs of contain, and was lifted at 1970-01-01 00:00:04 UTC by ana\\x9b2J"
    )
    assert second.endswith("was lifted at 1970-01-01 00:00:02 UTC") and "is still in force" in third
    assert f"fleet stop-changes --stop-id {stop(3, 0)['stop_id']}" in last and "is stopped" not in result.stderr
    # stderr names a few. The document has the others, or says that it does not have all.
    send.return_value = 200, canonical({**status, "earlier_stops": earlier})
    assert invoke("status", "get", "contain").stderr.endswith("There are more of these stops than stderr shows: see earlier_stops\n")
    send.return_value = 200, canonical({**status, "earlier_stops_more": True})
    assert invoke("status", "get", "contain").stderr.endswith("see earlier_stops, which does not have all of them either\n")


@pytest.mark.parametrize("unclear, said", [(3, "3"), (1000, "at least 1000"), (0, None), (None, None)])
def test_health_counts_the_runs_that_need_somebody_to_settle_an_action(cli_sdk, send, unclear, said):  # noqa: F811
    health = {**HEALTH, **({} if unclear is None else {"needs_resolution": unclear})}
    send.return_value = 200, canonical(health)
    result = invoke("health", "get", "triage")
    assert result.exit_code == 0 and json.loads(result.stdout) == health
    # fleet attention reads every organization without --oid, and the number is of this one.
    look = f"workflow fleet attention --oid {cli_sdk.oid} --kind unclear --workflow triage"
    line = f"nobody knows whether it was done: {said}. To see them: limacharlie {look}"
    assert (line in result.stderr) if said else "nobody knows" not in result.stderr
    if said:
        assert f"limacharlie --env exp {look}" in workflow._health_lines(health, cli_sdk.oid, "exp")[0]


@pytest.mark.parametrize("reason", ["start_pace", "delayed"])
def test_a_start_says_until_when_the_run_waits_and_why(cli_sdk, send, tmp_path, reason):  # noqa: F811
    inputs = tmp_path / "inputs.json"
    inputs.write_text("{}")
    receipt = {"state": "active", "revision": "1", "run_id": ID, "outcome": "started"}
    start = ["run", "start", RUN["workflow"], "--input-file", str(inputs), "--idempotency-key", "k1"]
    later = {**receipt, "not_before_ms": 4102444800000, "reason": reason}
    send.return_value = 202, canonical(later)
    result = invoke(*start)
    assert result.exit_code == 0 and json.loads(result.stdout) == later
    assert f"begins at 2100-01-01 00:00:00 UTC.{workflow._BEGINS_LATER[reason]}\n" in result.stderr
    send.return_value = 202, canonical(receipt)
    assert "begins at" not in invoke(*start).stderr


def test_health_says_what_waited_and_which_channel_gets_nothing(cli_sdk, send):  # noqa: F811
    warning = {"code": "channel_not_found", "field": "monitor.channel", "message": "monitor.channel: there is no channel soc"}
    more = {"starts_held_last_hour": "12", "slow_handoffs_last_hour": "3", "monitor_warnings": [warning]}
    send.return_value = 200, canonical({**HEALTH, **more})
    result = invoke("health", "get", "triage")
    assert result.exit_code == 0 and json.loads(result.stdout) == {**HEALTH, **more}
    assert "In the last hour 12 waited, and 0 were dropped" in result.stderr
    assert "slow to send their request: 3" in result.stderr and f"Warning: {warning['message']}" in result.stderr
    send.return_value = 200, canonical({"items": [HEALTH, {**HEALTH, "workflow": "zeta", "starts_dropped_last_hour": "2"}]})
    said = invoke("health", "list").stderr
    assert said.startswith("zeta: ") and "In the last hour 0 waited, and 2 were dropped" in said
    send.return_value = 200, canonical({**HEALTH, "sandbox_waits": {"runs": 3, "since_ms": 1_800_000_000_000, "at_least": True}})
    said = invoke("health", "get", "triage").stderr
    assert "for more than 5 minutes: at least 3, the first since 2027-01-15 08:00:00 UTC. They go on by themselves" in said
    limits = [
        {"limit": "max_starts_per_hour", "waiting": 7, "since_ms": 1_800_000_000_000, "expired_last_hour": 2,
         "last_lost_ms": 1_800_000_001_000},
        {"limit": "max_events_per_source_hour", "waiting": 0, "sources": 1000},
    ]
    send.return_value = 200, canonical({**HEALTH, "starts_waiting_for_limit": limits})
    result = invoke("health", "get", "triage")
    assert json.loads(result.stdout)["starts_waiting_for_limit"] == limits
    assert result.stderr == (
        "Starts by D&R rules, webhooks or schedules wait, or were lost in this clock hour or the one before. 7 waiting since 2027-01-15 "
        "08:00:00 UTC, 2 lost (the last at 2027-01-15 08:00:01 UTC), because of an hourly limit of the policy (max_starts_per_hour). Raise the limit, or make the rule "
        "more exact. 0 waiting (max_events_per_source_hour), 1000+ source organizations over it. Raise the limit, or make the "
        "rule more exact.\n"
    )
    # A cause that this version does not know is shown by its name.
    assert workflow._limit_lines([{"limit": "moon", "waiting": 0, "expired_last_hour": 4}]) == "4 lost, because of moon."
    faults = [
        {"reason": "input_missing", "last_hour": "41", "last_ms": 1_800_000_000_000, "rule": "general.to-triage",
         "inputs": ["host", "by\x1b[2J.id"]},
        {"reason": "key_missing", "last_hour": "2", "last_ms": 1_800_000_000_000, "rule": "general.to-triage"},
        {"reason": "input_invalid", "last_hour": "1", "last_ms": 1_800_000_000_000},
    ]
    send.return_value = 200, canonical({**HEALTH, "state": "alerting", "rule_faults": faults})
    result = invoke("health", "get", "triage")
    assert json.loads(result.stdout)["rule_faults"] == faults
    assert result.stderr == (
        "D&R rules matched, and what they handed over does not fit the workflow, in this clock hour and the one before. No run "
        "began for these. Change the rule or the input schema. 41 because there was no value for inputs that the workflow "
        f"requires: {output.format_line_for_reading(', '.join(faults[0]['inputs']))} (input_missing), the last at 2027-01-15 "
        "08:00:00 UTC by rule general.to-triage; 2 because the event had no value for the key (key_missing), the last at "
        "2027-01-15 08:00:00 UTC by rule general.to-triage; 1 because the inputs were too large, or the workflow does not take "
        "them (input_invalid), the last at 2027-01-15 08:00:00 UTC by a rule of another organization\n"
    )
    assert "\x1b" not in result.stderr
    # An older service says none of it.
    send.return_value = 200, canonical(HEALTH)
    assert not invoke("health", "get", "triage").stderr


def test_a_run_says_which_inputs_the_event_had_no_value_for(cli_sdk, send):  # noqa: F811
    for missing in (["host", "hosts[1].name"], None):
        run = {**RUN, **({"inputs_missing": missing} if missing else {})}
        send.side_effect = lambda *a, run=run, **k: (200, canonical(run))
        result = invoke("run", "get", "--run-id", ID)
        assert json.loads(result.stdout) == run
        said = "The event had no value for these inputs that the rule names, so the run began without them: host, hosts[1].name\n"
        assert (said in result.stderr) is bool(missing)


@pytest.mark.parametrize("count, code, said", [
    (1, "token_refused", "1 connection cannot sign in: its token service refused the client (token_refused)"),
    (1, "token_refused.invalid_client",
     "1 connection cannot sign in: its token service refused the client (token_refused.invalid_client)"),
    (2, "credential_incomplete", "2 connections cannot sign in. One of them: its secret is not what the connection needs (credential_incomplete)"),
    (3, "a_later_code", "3 connections cannot sign in. One of them: a_later_code"),
])
def test_health_says_that_connections_cannot_sign_in(cli_sdk, send, count, code, said):  # noqa: F811
    health = {**HEALTH, "connection_problems": {"count": count, "code": code}}
    send.return_value = 200, canonical(health)
    result = invoke("health", "get", "triage")
    assert result.exit_code == 0 and json.loads(result.stdout) == health
    assert result.stderr == said + "\n"
    send.return_value = 200, canonical({"items": [HEALTH, {**health, "workflow": "zeta"}]})
    assert invoke("health", "list").stderr == f"zeta: {said}. workflow health get zeta says which\n"
    for bad in ({"count": 0, "code": code}, {"count": count}, {"count": count, "code": "Not a code"}):
        send.return_value = 200, canonical({**HEALTH, "connection_problems": bad})
        assert "invalid_response" in invoke("health", "get", "triage").stderr


def test_an_alert_says_how_it_ended_and_why_nobody_got_it(cli_sdk, send):  # noqa: F811
    alert = {"workflow": "contain", "reason": "approval", "raised_ms": 1000, "changed_ms": 2000}
    lost = {"message": "not_sent", "detail_code": "channel_not_found", "detail": "nobody got the message"}
    page = {"items": [{**alert, "state": "settled", "outcome": "denied"}, {**alert, **lost, "state": "waiting"}], "incomplete": True}
    send.side_effect = lambda *a, **k: (200, canonical(page))
    shown = CliRunner().invoke(cli, ["-W", "--output", "table", "workflow", "monitors"]).stdout
    assert "settled (approval), denied" in shown and "not_sent (channel_not_found)" in shown
    result = invoke("monitors")
    assert "contain: nobody got the message" in result.stderr and "The list is not complete" in result.stderr
    assert json.loads(result.stdout) == page


def test_a_start_that_the_service_had_no_room_for(cli_sdk, send, tmp_path):  # noqa: F811
    (tmp_path / "in.json").write_text("{}")
    send.return_value = 503, canonical({
        "error_code": "unavailable", "reason_code": "CAPACITY_BUSY", "retryable": True, "retry_after_ms": 30000,
    })
    result = invoke("run", "start", "triage", "--input-file", str(tmp_path / "in.json"), "--idempotency-key", "k1")
    error = json.loads(result.stderr)
    assert result.exit_code != 0 and error["retry_after_ms"] == 30000 and send.call_count == 1
    assert error["hint"] == "Nothing happened. Send the same command again after that time, with the same --idempotency-key."


@pytest.mark.parametrize("reason, said", [("not_recorded", "records nothing"), ("expired", "past its retention"), (None, "")])
def test_a_run_without_a_recording_says_why(cli_sdk, send, reason, said):  # noqa: F811
    page = {"items": [], **({"reason": reason} if reason else {})}
    send.return_value = 200, canonical(page)
    result = invoke("evidence", "search", "--run-id", ID)
    assert result.exit_code == 0 and json.loads(result.stdout) == page
    assert said in result.stderr if said else not result.stderr


# ---- find a run ----


def test_find_goes_out_with_the_other_filters(cli_sdk, send):  # noqa: F811
    send.side_effect = pages(
        {"items": [], "cursor": "c1"}, {"items": [], "cursor": "c2"},
        {"items": [{**RUN, "about": ABOUT}]},
    )
    result = invoke("run", "list", "--find", "WS-14", "--find-in", "sensor", "--workflow", "contain", "--all")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert shown["items"][0]["about"] == ABOUT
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
    call = change(operation="extension.request@1", extension="ext-okta", action="suspend_user", target_label="ana")
    send.side_effect = pages(changes(first, second, change(targets_withheld="permission", by_person=True), into_case, call))
    table = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", *CHANGES])
    assert table.exit_code == 0 and "‮" not in table.stdout
    assert f"sensor {SID} (ws-14\\U0000202E)" in table.stdout and "needs workflow.approve" in table.stdout
    assert re.search(r"cases\.update@2 +applied +case 7 ", table.stdout)
    assert re.search(r"ext-okta/suspend_user +applied +ana ", table.stdout) and "extension.request" not in table.stdout
    assert "owed at 1970-01-01 00:00:03 UTC" in table.stdout and "applied, says a person" in table.stdout
    assert "maybe not made" not in table.stdout
    send.side_effect = pages(changes(change(operation="cases.merge@2", target_label="7", maker_unknown=True)))
    table = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", *CHANGES])
    assert re.search(r"cases\.merge@2 +applied, maybe not made by this run +case 7 ", table.stdout), table.stdout


@pytest.mark.parametrize("why, said", [
    ("permission", "needs workflow.approve"), ("restricted_run", "hidden: an access tag (acl:) restricts the run"),
])
def test_why_a_target_is_not_shown(cli_sdk, send, why, said):  # noqa: F811
    send.side_effect = pages(changes(change(targets_withheld=why)))
    table = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", *CHANGES])
    assert table.exit_code == 0 and said in table.stdout


def test_a_cause_of_a_later_service_is_shown_as_it_is():
    from limacharlie.commands import workflow

    assert workflow._target_shown(change(targets_withheld="a_later_cause")) == "hidden (a_later_cause)"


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
    "deciders": {"entries": ["ana@provider.example"]}, "may_decide": False, "cannot_decide": "not_listed",
}


def test_why_an_approval_is_asked_and_who_may_decide(cli_sdk, send, tmp_path):  # noqa: F811
    ask = ("run", "approval", "--run-id", ID, "--approval-id", OLD)
    send.return_value = pages(APPROVAL)[0]
    result = invoke(*ask)
    assert result.exit_code == 0 and json.loads(result.stdout) == APPROVAL
    shown = invoke(*ask, output="table").stdout
    assert '\nreason:\n  The AI says "malicious\\U0000202E"\n' in shown
    assert "who may decide:\n  entries:\n  - ana@provider.example\n" in shown
    assert "headers" not in shown
    send.return_value = pages({**APPROVAL, "filled_headers": ["X-Case", "X-Team"]})[0]
    assert "\nheaders whose value the run fills:\n  X-Case, X-Team\n" in invoke(*ask, output="table").stdout
    send.return_value = pages(APPROVAL)[0]
    # Saved to a private file, the text is not repeated on the screen.
    saved = invoke(*ask, "--out", str(tmp_path / "approval.json"))
    assert saved.exit_code == 0 and json.loads(saved.stdout) == {"saved": True}
    assert json.loads((tmp_path / "approval.json").read_bytes()) == APPROVAL


def test_the_reason_of_a_waiting_approval_in_a_list(cli_sdk, send):  # noqa: F811
    waiting = {"approval_id": OLD, "operation": "sensor.tag@1", "expires_at_ms": 5, "reason": "Tag‮ it"}
    send.return_value = pages({"items": [{**RUN, "pending_approvals": [waiting]}]})[0]
    result = invoke("run", "list")
    assert result.exit_code == 0 and f"Approval {OLD}: sensor.tag@1, reason: Tag\\U0000202E it\n" in result.stderr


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
