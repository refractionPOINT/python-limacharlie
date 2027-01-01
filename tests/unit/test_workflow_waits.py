"""What runs wait for a person with: the filter, the counts and an older service. Offline only."""

import json

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_workflow_wave2 import cli_sdk, sdk, send  # noqa: F401
from tests.unit.test_workflow_wave3 import RUN

WAITING = {**RUN, "waits_for": ["approval", "unknown"]}
COUNTS = {
    "approval": {"runs": 3}, "signal": {"runs": 2, "incomplete": True}, "outcome": {"runs": 1},
    "approval_or_outcome": {"runs": 4}, "unknown": {"runs": 1},
    "on_caller": {"runs": 2}, "on_others": {"runs": 1, "incomplete": True}, "on_caller_or_outcome": {"runs": 3},
    "on_others_or_outcome": {"runs": 2, "incomplete": True},
}


def invoke(*args, output="json"):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", output, "workflow", *args])


def pages(*documents):
    return [(200, canonical(d)) for d in documents]


def asked(send):  # noqa: F811
    return [json.loads(call.args[2]) for call in send.call_args_list]


def test_the_kinds_are_words_and_repeat(cli_sdk, send):  # noqa: F811
    send.return_value = pages({"items": [WAITING]})[0]
    result = invoke("run", "list", "--waits-for", "approval", "--waits-for", "outcome", "--waits-for", "approval")
    assert result.exit_code == 0, result.output
    assert asked(send) == [{"waits_for": ["approval", "outcome"], "state": "needs_person", "top_level": True}]
    assert json.loads(result.stdout)["items"][0]["waits_for"] == ["approval", "unknown"]

    send.reset_mock()
    assert invoke("run", "list").exit_code == 0
    assert asked(send) == [{}]
    # The kind that only an answer has is no filter.
    for wrong in ("aproval", "unknown"):
        send.reset_mock()
        refused = invoke("run", "list", "--waits-for", wrong)
        assert refused.exit_code == 2 and not send.called
        assert f"'{wrong}' is not one of 'approval', 'signal', 'outcome'" in refused.stderr


def test_a_state_that_was_given_stays(cli_sdk, send):  # noqa: F811
    send.return_value = pages({"items": []})[0]
    assert invoke("run", "list", "--waits-for", "signal", "--state", "failed_any").exit_code == 0
    assert asked(send)[0]["state"] == "failed_any"  # The service says why it refuses that.


def test_all_pages_keep_the_counts_of_the_first(cli_sdk, send):  # noqa: F811
    first = {"items": [], "cursor": "c1", "wait_counts": COUNTS, "of_a_later_service": 7}
    send.side_effect = pages(first, {"items": [WAITING], "cursor": "c2"}, {"items": [RUN]})
    result = invoke("run", "list", "--wait-counts", "--waits-for", "approval", "--all")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert shown["wait_counts"] == COUNTS and shown["of_a_later_service"] == 7
    assert len(shown["items"]) == 2 and "cursor" not in shown
    # Every page has the filter. Only the first one asks to count.
    requests = asked(send)
    assert [r.get("wait_counts") for r in requests] == [True, None, None]
    assert [r.get("cursor") for r in requests] == [None, "c1", "c2"]
    assert all(r["waits_for"] == ["approval"] and r["state"] == "needs_person" for r in requests)


def test_an_incomplete_list_keeps_the_counts_too(cli_sdk, send):  # noqa: F811
    refusal = 400, canonical({"error_code": "invalid", "retryable": False})
    send.side_effect = [*pages({"items": [WAITING], "cursor": "c1", "wait_counts": COUNTS}), refusal]
    result = invoke("run", "list", "--wait-counts", "--all")
    assert result.exit_code == 4
    shown = json.loads(result.stdout)
    assert (shown["ok"], shown["wait_counts"], shown["cursor"], len(shown["items"])) == (False, COUNTS, "c1", 1)
    assert "resume with --cursor=c1" in result.stderr


@pytest.mark.parametrize("more", [(), ("--all",)])
def test_the_counts_in_words(cli_sdk, send, more):  # noqa: F811
    send.return_value = pages({"items": [], "wait_counts": COUNTS})[0]
    shown = invoke("run", "list", "--wait-counts", *more, output="table")
    assert shown.exit_code == 0, shown.output
    assert "3 for an approval, at least 2 for a signal, 1 for the outcome of an action. 4 for an approval or an" in shown.stderr
    assert "1 of them wait for an approval or a signal" in shown.stderr
    assert "2 wait for one that you may decide or of which the service cannot tell, and at least 1 only for others." in shown.stderr


@pytest.mark.parametrize("more", [(), ("--all",)])
def test_counts_that_the_service_could_not_make(cli_sdk, send, more):  # noqa: F811
    send.return_value = pages({"items": [WAITING]})[0]
    shown = invoke("run", "list", "--wait-counts", *more)
    assert shown.exit_code == 0 and len(json.loads(shown.stdout)["items"]) == 1
    assert "could not count" in shown.stderr
    assert "could not count" not in invoke("run", "list", "--waits-for", "approval", *more).stderr

    nobody = {"runs": 0, "incomplete": True}
    nothing = {kind: {"runs": 0} for kind in COUNTS}
    send.return_value = pages({"items": [], "wait_counts": nothing})[0]
    assert "Of those for an approval" not in invoke("run", "list", "--wait-counts", *more).stderr

    send.return_value = pages({"items": [], "wait_counts": {**COUNTS, "approval": nobody}})[0]
    assert "at least 0 for an approval" in invoke("run", "list", "--wait-counts", *more).stderr


@pytest.mark.parametrize("more, said, row", [
    ({"waits_for": ["approval", "unknown"], "waiting_since_ms": 1000},
     "The run waits for an approval, an approval or a signal, since 1970-01-01 00:00:01 UTC.", ", for an approval, an approval or a signal"),
    ({"waits_for": ["outcome"]}, "The run waits for somebody who says what became of an action.", ", for somebody who says"),
    ({"waits_for": []}, "The run waits for no person.", ""),
    # Nobody could read it: that is not the same as none.
    ({}, "The service could not tell whether the run waits for a person.", ""),
])
@pytest.mark.parametrize("state", ["waiting"])
def test_what_a_run_waits_for(cli_sdk, send, state, more, said, row):  # noqa: F811
    run = {**RUN, "state": state, **more}
    send.side_effect = [*pages(run), (503, b""), (503, b"")]
    shown = invoke("run", "get", "--run-id", RUN["run_id"])
    assert json.loads(shown.stdout) == run and said + "\n" in shown.stderr
    send.side_effect = pages({"items": [run]})
    listed = CliRunner(mix_stderr=False).invoke(cli, ["-W", "--output", "table", "workflow", "run", "list"])
    assert f"{state}{row}" in listed.stdout and ("could not tell" in listed.stderr) is ("waits_for" not in more)
    if not row:
        assert f"{state}, for" not in listed.stdout


@pytest.mark.parametrize("more, said", [
    ({"state": "active"}, ""), ({"state": "active", "waits_for": []}, ""), ({"state": "waiting", "content_withheld": True}, ""),
    # One part of it can wait while another goes on.
    ({"state": "active", "waits_for": ["approval"]}, "The run waits for an approval."),
    ({"state": "needs_resolution", "waits_for": ["outcome"]}, "The run waits for somebody who says what became of an action."),
    ({"state": "needs_resolution"}, "The service could not tell whether the run waits for a person."),
])
def test_a_run_says_only_what_is_known_of_its_waits(cli_sdk, send, more, said):  # noqa: F811
    send.side_effect = [*pages({**RUN, **more}), (503, b""), (503, b"")]
    shown = invoke("run", "get", "--run-id", RUN["run_id"]).stderr
    assert said in shown if said else "person" not in shown and "The run waits" not in shown


def older(message, field="waits_for"):
    return 400, canonical({
        "error_code": "invalid", "retryable": False, "reason_code": "REQUEST_INVALID", "message": message,
        **({"field": field} if field else {}),
    })


@pytest.mark.parametrize("more", [(), ("--all",)])
def test_a_region_with_an_older_service(cli_sdk, send, more):  # noqa: F811
    for field, option in (("waits_for", ("--waits-for", "approval")), ("wait_counts", ("--wait-counts",))):
        send.return_value = older(f"{field} is not a known field; the known fields are state and workflow", field)
        result = invoke("run", "list", *option, *more)
        assert result.exit_code == 4 and not result.stdout
        said = json.loads(result.stderr)
        assert said["message"] == f"this region does not support {field} yet"
        assert (said["error_code"], said["reason_code"], said["field"]) == ("invalid", "REQUEST_INVALID", field)


@pytest.mark.parametrize("field, sentence", [
    ("waits_for", "waits_for needs state needs_person"),
    ("waits_for", "another is not a known field"),
    (None, "a field whose name is not shown is not a known field"),
    ("input.hots", "input.hots is not a known field; did you mean host?"),
])
def test_another_refusal_stays(sdk, send, field, sentence):  # noqa: F811
    send.return_value = older(sentence, field)
    with pytest.raises(WorkflowsError) as refused:
        sdk.list_runs(waits_for=["signal"])
    assert refused.value.message == sentence


def test_the_child_that_blocks_a_release(cli_sdk, send):  # noqa: F811
    health = {
        "workflow": "parent", "active": "0", "waiting": "0", "pending_keys": "0", "queued_events": "0", "lag_ms": 0,
        "starts_last_hour": "0", "events_last_hour": "0", "failures_last_hour": "0", "refusals_last_hour": {},
        "thresholds": {}, "state": "ok", "alerts": [], "blocking_child": "notify",
    }
    send.return_value = pages(health)[0]
    result = invoke("health", "get", "parent")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["blocking_child"] == "notify"
