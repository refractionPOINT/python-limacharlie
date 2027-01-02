"""What the CLI says to do next: about an approval, a run that went wrong, an error, a project. Offline only."""

import json

import pytest
from click.testing import CliRunner

from limacharlie import output
from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.workflow import WorkflowProject, files
from limacharlie.workflow.contract import canonical
from limacharlie.workflow.files import collect
from limacharlie.workflow.toolchain import read_file
from tests.unit.test_sdk_workflows import pauses  # noqa: F401
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401
from tests.unit.test_workflow_waits import asked, invoke, pages
from tests.unit.test_workflow_wave2 import ID, OLD, cli_sdk, sdk, send  # noqa: F401
from tests.unit.test_workflow_wave3 import RUN, WAITING

AT = {"step_id": "ask", "path": [], "attempt": 1}
JOB = {"job_id": "a" * 64, "at": AT, "state": "approval", "revision": "3", "approval_id": OLD, "intent_sha256": "b" * 64}
OTHER = {**JOB, "job_id": "c" * 64, "approval_id": "d" * 64, "intent_sha256": "e" * 64}
EMPTY = {"format": "limacharlie.workflow-tests", "version": 3, "suites": []}


LOOKED = ("--approval-id", OLD, "--intent-sha256", JOB["intent_sha256"])


def decide(*more):
    return invoke("run", "decide", "--run-id", ID, "--decision", "approve", *more)


# ---- decide ----


def test_a_decision_reads_the_job_of_the_approval(cli_sdk, send):  # noqa: F811
    receipt = [(202, canonical({"state": "accepted", "revision": "4"}))]
    send.side_effect = pages({"items": [OTHER, JOB]}) + receipt
    sent = decide(*LOOKED)
    assert sent.exit_code == 0, sent.output
    assert "give this with --file in place of --intent-sha256:" in sent.stderr
    looked, request = asked(send)
    assert looked["state"] == "approval"
    assert {k: request[k] for k in ("job_id", "at", "expected_revision", "approval_id", "intent_sha256", "decision")} == {
        "job_id": JOB["job_id"], "at": AT, "expected_revision": "3", "approval_id": OLD, "intent_sha256": "b" * 64,
        "decision": "approve",
    }
    # What was printed sends the same request again, without another look at the run.
    again = next(line for line in sent.stderr.splitlines() if line.startswith("{"))
    path = send.call_args.args[0]
    send.reset_mock(side_effect=True)
    send.side_effect = receipt
    repeated = CliRunner().invoke(
        cli, ["workflow", "run", "decide", "--run-id", ID, "--approval-id", OLD, "--decision", "approve", "--file", "-"],
        input=again,
    )
    assert repeated.exit_code == 0, repeated.output
    assert asked(send) == [request] and send.call_args.args[0] == path


def test_what_is_printed_for_a_repeat_is_plain_text(cli_sdk, send):  # noqa: F811
    """The key of an item can come from an event, and a terminal would act on it"""
    at = {**AT, "path": [{"scope": "each", "key": "\x9b2J\x7f‮é"}]}
    send.side_effect = pages({"items": [{**JOB, "at": at}]}) + [(202, canonical({"state": "accepted", "revision": "4"}))]
    sent = decide(*LOOKED)
    assert sent.exit_code == 0
    line = next(line for line in sent.stderr.splitlines() if line.startswith("{"))
    assert line.isascii() and line.isprintable() and json.loads(line)["at"] == at == asked(send)[-1]["at"]


@pytest.mark.parametrize("more, why", [
    # Never whatever happens to wait: a person decides what they looked at.
    ((), "--approval-id is required"),
    ((*LOOKED, "--expected-revision", "3"), "give --job-id, --at-file, --intent-sha256 and --expected-revision"),
    ((*LOOKED, "--job-id", JOB["job_id"]), "together, or let them be read from the run"),
])
def test_a_decision_needs_its_approval(cli_sdk, send, more, why):  # noqa: F811
    refused = decide(*more)
    assert refused.exit_code == 4 and why in refused.stderr and not send.called


def test_a_decision_on_an_approval_that_does_not_wait(cli_sdk, send):  # noqa: F811
    send.side_effect = pages({"items": [OTHER]}, {"items": []})
    refused = decide(*LOOKED)
    assert refused.exit_code == 4 and "no step of this run waits for that approval now" in refused.stderr
    assert "may have arrived" not in refused.stderr
    assert "may have arrived" in decide(*LOOKED, "--idempotency-key", "k1").stderr
    assert send.call_count == 2  # Nothing but the two lists.


def test_a_decision_says_which_action_it_is_about(cli_sdk, send):  # noqa: F811
    detail = {
        **WAITING, "approval_id": OLD, "intent_sha256": JOB["intent_sha256"], "binding": "lc", "target_ref": ID, "arguments_sha256": ID,
        "fields": {}, "quorum": 1, "votes": 0,
    }
    send.side_effect = pages(detail)
    shown = f"--approval-id {OLD} --intent-sha256 {JOB['intent_sha256']} --decision approve"
    assert shown in invoke("run", "approval", "--run-id", ID, "--approval-id", OLD).stderr

    receipt = [(202, canonical({"state": "accepted", "revision": "4"}))]
    send.side_effect = pages({"items": [JOB]}) + receipt
    assert decide("--approval-id", OLD, "--intent-sha256", JOB["intent_sha256"]).exit_code == 0
    send.reset_mock(side_effect=True)
    send.side_effect = pages({"items": [JOB]})
    refused = decide("--approval-id", OLD, "--intent-sha256", "e" * 64)
    assert refused.exit_code == 4 and "about another action than --intent-sha256" in refused.stderr
    assert send.call_count == 1  # Nothing but the list.


@pytest.mark.parametrize("known", [{}, {"job_id": JOB["job_id"], "at": AT, "expected_revision": "3", "idempotency_key": "k1"}])
def test_nobody_approves_what_they_did_not_look_at(cli_sdk, send, tmp_path, known):  # noqa: F811
    """A list shows the ID of an approval, and not which action of an extension or which host it is about"""
    look = f"limacharlie workflow run approval --run-id {ID} --approval-id {OLD}"
    refused = decide("--approval-id", OLD)
    assert refused.exit_code == 4 and "--intent-sha256 is required to approve" in refused.stderr and look in refused.stderr
    path = tmp_path / "decision.json"
    path.write_text(json.dumps({"run_id": ID, "approval_id": OLD, "decision": "approve", **known}))
    refused = invoke("run", "decide", "--file", str(path))
    assert refused.exit_code == 4 and "--intent-sha256 is required to approve" in refused.stderr and look in refused.stderr
    assert not send.called
    path.write_text(json.dumps({"run_id": ID, "approval_id": OLD, "decision": "approve", "intent_sha256": JOB["intent_sha256"]}))
    send.side_effect = pages({"items": [JOB]}) + [(202, canonical({"state": "accepted", "revision": "4"}))]
    assert invoke("run", "decide", "--file", str(path)).exit_code == 0
    assert asked(send)[-1]["intent_sha256"] == JOB["intent_sha256"]


def test_a_denial_sends_nothing_out_and_needs_only_the_approval(cli_sdk, send):  # noqa: F811
    send.side_effect = pages({"items": [JOB]}) + [(202, canonical({"state": "accepted", "revision": "4"}))]
    denied = invoke("run", "decide", "--run-id", ID, "--approval-id", OLD, "--decision", "deny")
    assert denied.exit_code == 0, denied.output
    assert asked(send)[-1]["decision"] == "deny" and asked(send)[-1]["intent_sha256"] == JOB["intent_sha256"]


@pytest.mark.parametrize("shown_as", ["json", "yaml", "table"])
def test_an_approval_shows_the_action_of_an_extension(cli_sdk, send, shown_as):  # noqa: F811
    detail = {
        **WAITING, "operation": "extension.request@1", "approval_id": OLD, "intent_sha256": JOB["intent_sha256"], "binding": "lc",
        "target_ref": ID, "arguments_sha256": ID, "quorum": 1, "votes": 0,
        "fields": {"extension": "ext-okta", "action": "suspend_user", "data": {"user": "ana@example.com"}},
    }
    detail.pop("target_sensor", None)
    send.side_effect = pages(detail)
    looked = invoke("run", "approval", "--run-id", ID, "--approval-id", OLD, output=shown_as)
    assert looked.exit_code == 0, looked.output
    for said in ("extension.request@1", "extension", "ext-okta", "action", "suspend_user", "ana@example.com"):
        assert said in looked.stdout
    assert f"Approval {OLD}: extension.request@1" in looked.stderr
    command = f"--run-id {ID} --approval-id {OLD} --intent-sha256 {JOB['intent_sha256']} --decision approve"
    assert f"limacharlie workflow run decide {command}" in looked.stderr


def test_a_list_names_the_operation_of_every_approval(cli_sdk, send):  # noqa: F811
    waits = {k: v for k, v in WAITING.items() if k != "target_sensor"}
    waiting = [
        {**waits, "approval_id": OLD, "operation": "extension.request@1", "reason": "Suspend the user"},
        {**waits, "approval_id": "c" * 64, "operation": "http.send@1"},
    ]
    waiting[0].update(extension="ext-okta", action="suspend_user")
    send.side_effect = pages({"items": [{**RUN, "pending_approvals": waiting}]})
    said = invoke("run", "list", "--waits-for", "approval").stderr
    assert f"Approval {OLD}: ext-okta/suspend_user, reason: Suspend the user\n" in said and "extension.request" not in said
    assert f"Approval {'c' * 64}: http.send@1\n" in said


def test_a_waiting_run_names_the_next_command(cli_sdk, send):  # noqa: F811
    child = {**WAITING, "approval_id": OLD, "run_id": "f" * 64}
    send.side_effect = pages({**RUN, "pending_approvals": [WAITING, child]})
    said = invoke("run", "get", "--run-id", ID).stderr
    assert f"workflow run approval --run-id {ID} --approval-id {WAITING['approval_id']}\n" in said
    assert f"workflow run approval --run-id {'f' * 64} --approval-id {OLD}\n" in said


@pytest.mark.parametrize("more, where", [
    ({}, f"list --waits-for approval --workflow {RUN['workflow']}"),
    ({"parent_run_id": "f" * 64}, f"jobs --run-id {ID} --state approval"),
])
def test_a_waiting_run_says_where_its_approval_is(cli_sdk, send, more, where):  # noqa: F811
    """The service gives the approvals in the list of runs, not with one run"""
    send.side_effect = pages({**RUN, "state": "waiting", "waits_for": ["approval", "signal"], **more})
    assert f"limacharlie workflow run {where}\n" in invoke("run", "get", "--run-id", ID).stderr
    send.side_effect = pages({**RUN, "state": "waiting", "waits_for": ["signal"], **more})
    assert "waits for approval" not in invoke("run", "get", "--run-id", ID).stderr


# ---- which run, and what it is about ----


def test_a_run_id_needs_no_option(cli_sdk, send):  # noqa: F811
    send.side_effect = lambda *args: (200, canonical(RUN))
    for given in ([ID], ["--run-id", ID], [ID, "--run-id", ID]):
        assert invoke("run", "get", *given).exit_code == 0
        assert send.call_args.args[0].endswith(f"/runs/{ID}")
    send.reset_mock()
    twice = invoke("run", "get", ID, "--run-id", OLD)
    assert twice.exit_code == 4 and "run_id given twice" in twice.stderr
    assert send.call_count == 0


def test_a_signal_takes_its_run_and_its_name(cli_sdk, send, tmp_path):  # noqa: F811
    (tmp_path / "value.json").write_text("true")
    send.side_effect = [(202, canonical({"state": "accepted", "revision": "4"}))]
    sent = invoke("run", "signal", ID, "--name", "answer", "--value-file", str(tmp_path / "value.json"))
    assert sent.exit_code == 0, sent.stderr
    assert f"/runs/{ID}/" in send.call_args.args[0]
    assert {k: asked(send)[0][k] for k in ("name", "value")} == {"name": "answer", "value": True}


def test_a_run_says_what_it_is_about(cli_sdk, send):  # noqa: F811
    sid, detection = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    about = {
        "subject": "Login from ‮a new place", "subject_from": "workflow",
        "sensor": {"sid": sid, "hostname": "web-1", "from": "event"},
        "case": {"number": 12, "from": "workflow"},
        "detection": {"id": detection, "from": "rule"},
    }
    send.side_effect = pages({**RUN, "state": "active", "reason": "unknown", "about": about})
    said = invoke("run", "get", ID).stderr
    assert "‮" not in said and "a new place, " in said
    assert f"sensor {sid} (web-1), case 12, detection {detection}\n" in said
    assert "The service goes on with that step by itself." in said
    send.side_effect = pages({**RUN, "state": "active"})
    assert invoke("run", "get", ID).stderr == ""


# ---- a run that went wrong ----


def test_a_failed_run_says_why(cli_sdk, send):  # noqa: F811
    job = {
        "job_id": "a" * 64, "at": {**AT, "step_id": "each"}, "state": "failed", "revision": "4", "reason": "invalid_fanout",
        "detail": "The key `/name` of item 1 is\x1b[2J taken.",
        "failure": {
            "summary": "The items cannot be used.", "step": {"path": "flow.py", "line": 16},
            "hint": "Give each item\x1b[2J another name.",
        },
    }
    none = {"complete": True, "items": [], "counts": dict.fromkeys(
        ("applied", "not_applied", "unclear", "in_progress", "already_done", "hosts_isolated"), 0)}
    run = {**RUN, "state": "failed", "failed_at": {"step_id": "each", "use": "python"}}
    send.side_effect = pages(run, {"items": [job], "cursor": "c1"}, none)
    result = invoke("run", "get", "--run-id", ID)
    assert result.exit_code == 4 and json.loads(result.stdout) == run
    assert "Step each (flow.py:16) failed: invalid_fanout. The items cannot be used. The key `/name` of item 1 is" in result.stderr
    assert "\n  Give each item" in result.stderr and " another name.\n" in result.stderr
    assert "\x1b" not in result.stderr
    assert f"There can be more: limacharlie workflow run jobs --run-id {ID} --state failed --all" in result.stderr

    send.side_effect = pages(run, {"items": []}, none)
    assert f"To see all steps: limacharlie workflow run jobs --run-id {ID} --all" in invoke("run", "get", "--run-id", ID).stderr
    # The run itself was read.
    refused = 403, canonical({"error_code": "denied", "retryable": False})
    send.side_effect = [*pages(run), refused, refused]
    result = invoke("run", "get", "--run-id", ID)
    assert json.loads(result.stdout) == run and f"To see why: limacharlie workflow run jobs --run-id {ID}" in result.stderr


def recover(*more):
    return invoke("run", "recover", "--run-id", ID, *more)


def test_a_step_that_can_be_tried_once_more(cli_sdk, send):  # noqa: F811
    at = {**AT, "step_id": "enrich"}
    job = {"job_id": "a" * 64, "at": at, "state": "failed", "revision": "4", "reason": "http_refused"}
    other = {**job, "job_id": "c" * 64, "at": {**AT, "step_id": "earlier"}}
    run = {**RUN, "state": "failed"}
    refused = 403, canonical({"error_code": "denied", "retryable": False})
    command = f"limacharlie workflow run recover --run-id {ID}"
    for more in ({"can_recover": True}, {}):
        send.side_effect = [*pages(run, {"items": [{**job, **more}]}), refused]
        assert (f"To try the step enrich once more, and let the run go on from it: {command}" in invoke("run", "get", "--run-id", ID).stderr) is bool(more)
        # The step that ended the run can be behind the few that are shown.
        send.side_effect = [*pages(run, {"items": [other, {**job, **more}], "cursor": "next"}), refused]
        said = invoke("run", "get", "--run-id", ID).stderr
        assert command in said and ("this finds it" in said) is (not more) and ("the step enrich" in said) is bool(more)
        send.side_effect = pages({"items": [{**job, **more}]})
        shown = invoke("run", "jobs", "--run-id", ID, output="table").stdout
        assert ("The step can be tried once more now" in shown and f"enrich  --job-id {'a' * 64}" in shown) is bool(more)

    # The command finds the step by itself, also in the second list, and says what it sends.
    receipt = [(202, canonical({"state": "accepted", "revision": "5"}))]
    send.reset_mock(side_effect=True)
    send.side_effect = pages({"items": [other]}, {"items": [{**job, "state": "blocked", "can_recover": True}]}) + receipt
    sent = recover()
    assert sent.exit_code == 0, sent.output
    failed, blocked, request = asked(send)
    assert (failed["state"], blocked["state"]) == ("failed", "blocked")
    assert {k: request[k] for k in ("job_id", "at", "expected_revision")} == {"job_id": "a" * 64, "at": at, "expected_revision": "4"}
    assert "Sending to the step enrich. To send it again, give this with --file in place of --job-id and --idempotency-key:" in sent.stderr
    again = next(line for line in sent.stderr.splitlines() if line.startswith("{"))
    assert json.loads(again) == {k: v for k, v in request.items() if k != "run_id"}


def test_a_step_that_cannot_be_tried_again_is_not_sent(cli_sdk, send):  # noqa: F811
    job = {"job_id": "a" * 64, "at": AT, "state": "failed", "revision": "4"}
    send.side_effect = pages({"items": [job]}, {"items": []})
    result = recover()
    assert result.exit_code != 0 and "no step of this run can be tried again now" in result.stderr and send.call_count == 2
    send.side_effect = pages({"items": [job]}, {"items": []})
    result = recover("--job-id", "c" * 64)
    assert result.exit_code != 0 and "not among the failed and blocked ones" in result.stderr and send.call_count == 4
    # The service could have had no time to find out: whoever names the job gets its answer.
    send.side_effect = [*pages({"items": [job]}, {"items": []}), (202, canonical({"state": "accepted", "revision": "5"}))]
    assert recover("--job-id", "a" * 64).exit_code == 0 and asked(send)[-1]["job_id"] == "a" * 64


@pytest.mark.parametrize("reason, who", [("http_refused", "service"), ("extension_refused", "extension"), ("invalid_output", None)])
def test_a_refused_step_names_the_command_that_shows_the_answer(cli_sdk, send, reason, who):  # noqa: F811
    job = {"job_id": "a" * 64, "state": "failed", "revision": "4", "reason": reason}
    # A handler raised the failure of `send` again, so the main line ended at its `raise`. An item has a job of its own.
    raised = {**job, "at": {**AT, "step_id": "send_raise"}}
    path = [{"scope": "each", "key": "k"}]
    item = {**job, "job_id": "b" * 64, "parent_id": "a" * 64, "at": {**AT, "step_id": "close", "path": path}}
    again = {**item, "job_id": "c" * 64, "at": {**item["at"], "step_id": "post_raise"}}
    handled = {"seq": "1", "job_id": "c" * 64, "at": {**item["at"], "step_id": "post"}, "state": "completed", "failure": reason,
               "committed_at": "2026-12-30T15:00:00.5Z"}
    refused = 403, canonical({"error_code": "denied", "retryable": False})
    replies = [{**RUN, "state": "failed", "failed_at": {"step_id": "send", "use": "http.send@1"}}, {"items": [raised, item, again]}, *([{"items": [handled]}] if who else [])]
    send.side_effect = [*pages(*replies), refused]
    shown = invoke("run", "get", "--run-id", ID).stderr
    for job_id, step in (("a" * 64, "send"), ("b" * 64, "close"), ("c" * 64, "post")):
        command = f"limacharlie workflow run io --run-id {ID} --job-id {job_id} --step-id {step}\n"
        assert (f"To see what the {who} said (response): {command}" in shown) is bool(who), shown
        assert (command in shown) is bool(who)
    if who:
        # A step that the author named so, or a history that nobody can read: the job's own step.
        nameless = {k: v for k, v in replies[0].items() if k != "failed_at"}
        send.side_effect = [*pages(nameless, {"items": [raised]}), refused]
        assert f"--job-id {'a' * 64} --step-id send_raise\n" in invoke("run", "get", "--run-id", ID).stderr
        for history in (pages({"items": []})[0], refused):
            send.side_effect = [*pages(replies[0], {"items": [again]}), history, refused]
            assert f"--job-id {'c' * 64} --step-id post_raise\n" in invoke("run", "get", "--run-id", ID).stderr
        # A long history has pages. Reading stops where the step is found, and after a few pages.
        others = [{"items": [{**handled, "at": item["at"]}], "cursor": f"c{n}"} for n in range(1, 6)]
        for history, step in (([others[0], {"items": [handled], "cursor": "c2"}], "post"), (others, "post_raise")):
            send.reset_mock()
            send.side_effect = [*pages(replies[0], {"items": [again]}, *history), refused]
            assert f"--job-id {'c' * 64} --step-id {step}\n" in invoke("run", "get", "--run-id", ID).stderr
            read = [json.loads(c.args[2]).get("cursor") for c in send.call_args_list if c.args[0].endswith("/events")]
            assert read == [None, *(page["cursor"] for page in history[:-1])]


def test_a_run_that_a_person_denied_is_no_failure(cli_sdk, send):  # noqa: F811
    none = {"complete": True, "items": [], "counts": dict.fromkeys(
        ("applied", "not_applied", "unclear", "in_progress", "already_done", "hosts_isolated"), 0)}
    for reason, code, shown in (("denied", 0, "denied (blocked)"), ("authorization_revoked", 4, "blocked (authorization_revoked)")):
        job = {"job_id": "a" * 64, "at": AT, "state": "blocked", "revision": "4", "reason": reason}
        run = {**RUN, "state": "blocked", "reason": reason}
        send.side_effect = pages(run, {"items": [job]}, none)
        result = invoke("run", "get", "--run-id", ID)
        # A program reads the state and the reason that the service gave.
        assert result.exit_code == code and json.loads(result.stdout) == run, result.output
        assert ("A person denied this run. That is no failure" in result.stderr) is (code == 0)
        assert f"Step ask blocked: {reason}" in result.stderr
        assert workflow._run_row(run)["state"] == shown  # A narrow table cuts a long one.
        event = {"event_id": "1", "job_id": "a" * 64, "at": AT, "state": "blocked", "reason": reason,
                 "committed_at": "2026-12-30T15:00:00.5Z"}
        assert workflow._event_row(event)["state"] == shown and "use" not in workflow._event_row(event)
        assert workflow._event_row({**event, "use": "http.send@1"})["use"] == "http.send@1"
    # The step that waited is one of the run, and the one that was denied can be in a child run.
    for more, said in (
        ({}, "at step isolate"), ({"use": "extension.call@1"}, "at step isolate (extension.call@1)"),
        ({"use": "extension.call@1", "workflow": "contain"}, "at step isolate (extension.call@1) of its child workflow contain"),
    ):
        run = {**RUN, "state": "blocked", "reason": "denied", "denied_step": {"step_id": "isolate", **more}}
        send.side_effect = pages(run, {"items": []}, none)
        assert f"A person denied this run, {said}. That is no failure" in invoke("run", "get", "--run-id", ID).stderr
    # The run itself was read.
    refused = 403, canonical({"error_code": "denied", "retryable": False})
    send.side_effect = [*pages({**RUN, "state": "blocked", "reason": "denied"}), refused, refused]
    assert "A person denied this run." in invoke("run", "get", "--run-id", ID).stderr


def test_an_unclear_action_names_the_command_that_settles_it(cli_sdk, send):  # noqa: F811
    job = {"job_id": "a" * 64, "at": AT, "state": "needs_resolution", "revision": "4", "reason": "outcome_unknown"}
    run = {**RUN, "state": "needs_resolution"}
    refused = 403, canonical({"error_code": "denied", "retryable": False})
    ours = {"effect_id": "b" * 64}
    for more, said in ((ours, True), ({}, False), ({**ours, "can_check_again": True}, True), ({**ours, "can_go_on": True}, True)):
        send.side_effect = [*pages(run, {"items": [{**job, **more}]}), refused]
        shown = invoke("run", "get", "--run-id", ID).stderr
        assert ("the same command with --outcome lookup" in shown) is ("can_check_again" in more)
        assert ("what you say is only recorded" in shown) is (said and "can_go_on" not in more)
        assert "Step ask needs_resolution: outcome_unknown" in shown
        assert (f"workflow run reconcile --run-id {ID} --outcome applied" in shown) is said


@pytest.mark.parametrize("columns", [80, 150, 240])
def test_a_list_of_runs_shows_whole_ids(cli_sdk, send, monkeypatch, columns):  # noqa: F811
    monkeypatch.setattr(output, "_term_width", lambda: columns)
    # A wide enough terminal still cuts a cell at 60, and an ID has 64 characters.
    send.side_effect = pages({"items": [RUN]}, {"items": [RUN]})
    shown = invoke("run", "list", output="table").stdout
    assert f"  {ID}\n" in shown and "Run IDs:" in shown
    monkeypatch.setattr(output, "_wide_mode", True)
    wide = CliRunner(mix_stderr=False).invoke(cli, ["--output", "table", "--wide", "workflow", "run", "list"]).stdout
    assert ID in wide and "Run IDs:" not in wide


# ---- errors ----


def test_a_person_gets_an_error_as_text(cli_sdk, send, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "_at_a_terminal", lambda: True)
    answer = {"error_code": "conflict", "reason_code": "STATE_CHANGED", "field": "approval_id", "retryable": True,
              "message": "it was\x1b[2J decided"}
    send.return_value = 409, canonical(answer)
    ask = ("workflow", "run", "approval", "--run-id", ID, "--approval-id", ID)
    said = CliRunner(mix_stderr=False).invoke(cli, ["--output", "table", *ask])
    assert said.exit_code == 4 and said.stderr.startswith("Error: it was") and "\x1b" not in said.stderr
    assert "\n  Code: conflict/STATE_CHANGED\n  Field: approval_id\n  You can try again" in said.stderr
    # A program that asked for JSON gets it, at a terminal too.
    assert json.loads(CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", *ask]).stderr)["field"] == "approval_id"


# ---- a build in the region ----


@pytest.mark.parametrize("terminal, options, shown", [(True, [], True), (True, ["--quiet"], False), (False, [], False)])
def test_a_terminal_shows_that_a_build_still_runs(cli_sdk, send, monkeypatch, terminal, options, shown):  # noqa: F811
    monkeypatch.setattr(workflow, "_at_a_terminal", lambda: terminal)
    monkeypatch.setattr("limacharlie.sdk._workflow_packages.time.sleep", lambda delay: None)
    build = {"build_id": "one", "revision": "1", "package_sha256": ID}
    send.side_effect = pages(
        *({**build, "state": state} for state in ("queued", "building", "building")),
        {**build, "state": "completed", "artifact_sha256": ID},
    )
    said = CliRunner(mix_stderr=False).invoke(
        cli, [*options, "--output", "json", "workflow", "builds", "get", "--build-id", "one", "--wait", "60"]
    )
    assert said.exit_code == 0
    # --quiet leaves out the result too.
    assert said.stdout == "" if options else json.loads(said.stdout)["state"] == "completed"
    if shown:
        lines = said.stderr.split("\r")
        assert [line.split(",")[0] for line in lines[1:4]] == [
            "The build is queued", "The build is building", "The build is building"
        ]
        # The line goes away before the result.
        assert lines[4].strip() == "" and len(lines[4]) >= len(lines[3]) and lines[5:] == [""]
    else:
        assert said.stderr == ""


# ---- a project ----


def test_a_file_that_is_too_large_is_named_with_its_folder(local_project, monkeypatch):  # noqa: F811
    root = local_project.root
    sources = sum(len(raw) for name, raw in collect(root, locked=True)[1].items() if name not in {
        "tests/workflow.json", "pylock.toml", "workflow.lock"})
    monkeypatch.setitem(files.LIMITS, "source_bytes", sources)
    collect(root, locked=True)
    # All sources share one limit, which the message gives whole and not what is left of it.
    monkeypatch.setitem(files.LIMITS, "source_bytes", sources - 1)
    with pytest.raises(ValueError, match=rf"has \d+ bytes: the sources of a project have at most {sources - 1} bytes in all"):
        collect(root, locked=True)
    monkeypatch.undo()
    monkeypatch.setitem(files.LIMITS, "suite_bytes", 10)
    with pytest.raises(ValueError, match=r"^tests/workflow.json has \d+ bytes, and may have at most 10$"):
        collect(root, locked=True)


@pytest.mark.parametrize("command", ["lock", "validate", "test"])
def test_a_folder_that_is_no_project(command, tmp_path, local_project):  # noqa: F811
    said = invoke(command, "--project", str(tmp_path))
    assert said.exit_code == 4 and "limacharlie workflow init" in said.stderr


def test_init_says_what_comes_next(tmp_path, local_project):  # noqa: F811
    made = invoke("init", str(tmp_path / "my flow"))
    assert made.exit_code == 0, made.stderr
    said = json.loads(made.stdout)
    assert set(said) == {"project", "project_sha256"} and said["project"] == str(tmp_path / "my flow")
    assert f"Next: cd '{tmp_path}/my flow', then limacharlie workflow lock" in made.stderr


def test_a_file_that_cannot_be_read_is_named(tmp_path):
    with pytest.raises(ValueError, match="is a folder") as refused:
        read_file(tmp_path, 10)
    assert str(tmp_path) in str(refused.value)
    (tmp_path / "big").write_bytes(b"x" * 11)
    with pytest.raises(ValueError, match="big is larger than the 10 bytes"):
        read_file(tmp_path / "big", 10)


def test_a_flow_is_checked_before_it_has_a_case(local_project, monkeypatch, tmp_path):  # noqa: F811
    suite = local_project.root / "tests/workflow.json"
    suite.write_bytes(canonical(EMPTY))
    broken = {"code": "unknown_operation", "severity": "error", "message": "`w.reed` is not a Flow operation."}
    unfit = {"code": "invalid_suite", "severity": "error", "message": "Case none/none: /flag is missing."}
    # Whatever a compiler says about the made-up case, now or later, is not about something the user wrote.
    failed = {"code": "test_failed", "severity": "error", "message": "Case none/none failed.", "pointer": "/suites/0/cases/0"}
    for found, codes in (
        ([unfit], ["no_case"]), ([], ["no_case"]), ([failed], ["no_case"]), ([broken, unfit, failed], ["unknown_operation"]),
    ):
        monkeypatch.setattr(WorkflowProject, "_compile", lambda self, command, suite=None, f=found: {"diagnostics": f})
        checked = local_project.validate()
        assert not checked["ok"] and [d["code"] for d in checked["diagnostics"]] == codes
    monkeypatch.undo()
    local_project.stubs(tmp_path / "s.pyi", locked=False)
    with pytest.raises(ValueError, match="tests/workflow.json has no case yet: .*write_case"):
        local_project.build()


# ---- a run that somebody waits for ----


STARTED = {"state": "active", "revision": "1", "run_id": ID, "outcome": "started"}
RUNS_ON = {**{key: value for key, value in RUN.items() if key != "ended_ms"}, "state": "waiting", "reason": "redeemed"}
ENDED = {**RUN, "state": "completed", "ended_ms": 9}


def start(tmp_path, *more):
    inputs = tmp_path / "inputs.json"
    inputs.write_text("{}")
    done = invoke("run", "start", RUN["workflow"], "--input-file", str(inputs), "--idempotency-key", "k1", *more)
    return done, json.loads(done.stdout)


def test_a_start_can_wait_for_the_end(cli_sdk, send, pauses, tmp_path):  # noqa: F811
    # The code of a step runs: that is waiting too, and nobody has to do anything.
    send.side_effect = [(202, canonical(STARTED)), (200, canonical(RUNS_ON)), (503, b""), *pages(ENDED)]
    done, answer = start(tmp_path, "--wait", "60")
    assert done.exit_code == 0 and answer == {**ENDED, "ok": True} and len(pauses) == 2
    assert "waits for a person" not in done.stderr
    assert f"limacharlie workflow run io --run-id {ID} --job-id JOB" in done.stderr
    assert "workflow.evidence.get" in done.stderr and "inspect_step_values" in done.stderr
    send.side_effect = [(202, canonical(STARTED))]
    assert start(tmp_path)[1] == STARTED


def test_a_start_whose_run_fails(cli_sdk, send, pauses, tmp_path):  # noqa: F811
    job = {**JOB, "state": "failed", "reason": "user_error"}
    send.side_effect = [(202, canonical(STARTED)), *pages({**ENDED, "state": "failed"}, {"items": [job]}), (404, b"{}")]
    done, answer = start(tmp_path, "--wait", "60")
    assert done.exit_code == 4 and answer["ok"] is False and answer["state"] == "failed" and "wait" not in answer
    assert "Step ask failed: user_error" in done.stderr


def test_a_wait_that_ends_before_the_run_begins_says_once_when_it_does(cli_sdk, send, pauses, tmp_path):  # noqa: F811
    later = {"state": "active", "reason": "start_pace", "not_before_ms": 4102444800000}
    accepted = {**{key: value for key, value in RUN.items() if key != "ended_ms"}, **later}
    send.side_effect = lambda *args, **kwargs: (200, canonical(accepted)) if send.call_count > 1 else (202, canonical({**STARTED, **later}))
    done, answer = start(tmp_path, "--wait", "60")
    assert done.exit_code == 4 and answer["wait"] == "wait_timeout"
    assert done.stderr.count("begins at 2100-01-01 00:00:00 UTC") == 1


def test_a_wait_goes_on_while_a_person_decides(cli_sdk, send, pauses, tmp_path):  # noqa: F811
    asks = {**RUNS_ON, "reason": "approval", "waits_for": ["approval"], "pending_approvals": [WAITING]}
    send.side_effect = [(202, canonical(STARTED)), *pages(asks, asks, ENDED)]
    done, answer = start(tmp_path, "--wait", "60")
    assert done.exit_code == 0 and answer["ok"] is True
    assert done.stderr.count("The run waits for an approval") == 1
    assert f"--approval-id {WAITING['approval_id']}" in done.stderr


@pytest.mark.parametrize("answers, wait, state, said", [
    (lambda: (200, canonical(RUNS_ON)), "wait_timeout", "waiting", "The time is up."),
    (lambda: (503, b""), "unavailable", "active", "The service did not answer."),
    (lambda: (429, canonical({"error_code": "budget_exceeded", "message": "too many"})), "limit_reached", "active", "too many"),
    (lambda: (401, canonical({"error_code": "unauthorized", "message": "the caller needs workflow.run.get"})), "refused", "active",
     "reading it was refused: "),
])
def test_a_wait_that_ends_before_the_run(cli_sdk, send, pauses, tmp_path, answers, wait, state, said):  # noqa: F811
    first = [(202, canonical(STARTED))]
    send.side_effect = lambda *args: first.pop() if first else answers()
    done, answer = start(tmp_path, "--wait", "30")
    # The run goes on, so its ID is there whatever happened.
    assert done.exit_code == 4 and answer["run_id"] == ID and answer["state"] == state
    assert answer["ok"] is False and answer["wait"] == wait
    assert said in done.stderr and f"The run goes on by itself: limacharlie workflow run get --run-id {ID}" in done.stderr


def test_a_start_that_has_no_run_yet(cli_sdk, send, pauses, tmp_path):  # noqa: F811
    send.side_effect = [(202, canonical({"state": "accepted", "outcome": "pending"}))]
    done, answer = start(tmp_path, "--wait", "60")
    assert done.exit_code == 4 and answer == {"state": "accepted", "outcome": "pending"}
    assert "max_active of the policy is full" in done.stderr and send.call_count == 1


@pytest.mark.parametrize("reason, said", [
    ("inspection_disabled", "Set inspect_step_values: true and inspect_seconds"),
    ("inspection_no_time", "its inspect_seconds was 0"), ("inspection_expired", "that is over"), ("not_evaluated", None),
])
def test_values_that_are_not_there(cli_sdk, send, reason, said):  # noqa: F811
    send.side_effect = pages({
        "run_id": ID, "job_id": "a" * 64, "available": False, "reason": reason, "input_truncated": False, "output_truncated": False,
    })
    shown = invoke("run", "io", "--run-id", ID, "--job-id", "a" * 64)
    assert shown.exit_code == 0
    assert said in shown.stderr if said else shown.stderr == ""


def test_a_refused_step_shows_what_the_service_said(cli_sdk, send):  # noqa: F811
    said = {"status": 409, "json": {"error": "The ticket is closed"}}
    reply = {"run_id": ID, "job_id": "a" * 64, "available": True, "input": {"a": 1}, "response": said, "input_truncated": False,
             "output_truncated": False}
    send.return_value = 200, canonical(reply)
    assert json.loads(invoke("run", "io", "--run-id", ID, "--job-id", "a" * 64).stdout) == reply
    table = CliRunner(mix_stderr=False).invoke(
        cli, ["-W", "--output", "table", "workflow", "run", "io", "--run-id", ID, "--job-id", "a" * 64])
    assert table.exit_code == 0 and "response" in table.stdout and "The ticket is closed" in table.stdout


def test_a_draft_of_a_policy_names_the_setting_for_values(local_project):  # noqa: F811
    drafted = invoke("policy", "draft", "--project", str(local_project.root))
    assert "inspect_step_values: true" in drafted.stderr and "inspect_step_values" not in json.loads(drafted.stdout)


# ---- a value that a step lacked, and the next try ----


@pytest.mark.parametrize("value, said", [
    ({"step_id": "lookup", "pointer": "/json/id"}, "It needs /json/id of the value of step lookup"),
    ({"pointer": "/host"}, "It needs /host of a value from outside the steps, such as the run's input"),
    ({"step_id": "lookup", "pointer": ""}, "It needs all of the value of step lookup"),
])
def test_the_value_that_a_step_lacked(cli_sdk, send, value, said):  # noqa: F811
    run = {**RUN, "state": "failed", "reason": "invalid_input", "failed_at": {"step_id": "send", "use": "http.send@1"}, "detail_code": "value_missing"}
    job = {
        "job_id": "a" * 64, "at": {"step_id": "send", "path": [], "attempt": 1}, "state": "failed", "revision": "3",
        "reason": "invalid_input", "detail_code": "value_missing", "missing_value": value,
    }
    left = {
        "items": [], "complete": True,
        "counts": dict.fromkeys(("applied", "not_applied", "unclear", "in_progress", "already_done", "hosts_isolated"), 0),
    }
    send.side_effect = pages(run, {"items": [job]}, left)
    result = invoke("run", "get", "--run-id", ID)
    assert json.loads(result.stdout) == run
    assert f"Step send failed: invalid_input. {said}\n" in result.stderr


def test_when_a_failed_step_is_tried_again(cli_sdk, send):  # noqa: F811
    run = {**RUN, "state": "active", "next_try_ms": 1798617600000, "sandbox_wait_ms": 90000, "step_data": {"kept": "all"}}
    send.side_effect = pages(run)
    result = invoke("run", "get", "--run-id", ID)
    assert result.exit_code == 0 and json.loads(result.stdout) == run
    assert "A step did not work, and the service tries it again at 2026-12-30 08:00:00 UTC.\n" in result.stderr
