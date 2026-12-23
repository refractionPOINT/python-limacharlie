"""Child runs, the order of the waits, and why something is blocked, disabled or closed. Offline only."""

import json

import pytest

from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_workflow_waits import asked, invoke, older, pages
from tests.unit.test_workflow_wave2 import CHILD, ID, JOB, OLD, cli_sdk, sdk, send  # noqa: F401
from tests.unit.test_workflow_wave3 import RUN

FIRST, SECOND = ({**RUN, "run_id": run_id, "trigger": "subflow", "parent_run_id": ID} for run_id in (OLD, CHILD))
CHILDREN = ("run", "list", "--parent-run-id", ID)
APPROVAL = ("run", "approval", "--run-id", ID, "--approval-id", OLD)


def refusal(status, code, reason=None, field=None, message=None):
    given = {"reason_code": reason, "field": field, "message": message}
    return status, canonical({"error_code": code, "retryable": False, **{k: v for k, v in given.items() if v}})


# ---- the runs that one run started ----


def test_every_child_run_is_listed(cli_sdk, send):  # noqa: F811
    """An empty page with a cursor is not the end, and what each page no longer has is added up"""
    send.side_effect = pages(
        {"items": [], "cursor": "c1", "not_kept": 2},
        {"items": [FIRST], "cursor": "c2"},
        {"items": [], "cursor": "c3", "not_kept": 1},
        {"items": [SECOND]},
    )
    result = invoke(*CHILDREN, "--all")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert [r["run_id"] for r in shown["items"]] == [OLD, CHILD]
    assert shown["not_kept"] == 3 and "cursor" not in shown
    assert "their record is no longer kept: 3" in result.stderr
    # It goes with no other filter.
    assert asked(send) == [{"parent_run_id": ID, "limit": 100, **c} for c in (
        {}, {"cursor": "c1"}, {"cursor": "c2"}, {"cursor": "c3"}
    )]


def test_one_empty_page_says_that_there_is_more(cli_sdk, send):  # noqa: F811
    send.return_value = pages({"items": [], "cursor": "c1"})[0]
    result = invoke(*CHILDREN)
    assert result.exit_code == 0 and asked(send) == [{"parent_run_id": ID}]
    assert "There is more: add --all" in result.stderr and "--cursor=c1" in result.stderr


def test_a_list_whose_history_is_gone_is_not_shown_in_part(cli_sdk, send):  # noqa: F811
    gone = refusal(404, "not_found", "HISTORY_GONE", "parent_run_id")
    for before in ([], pages({"items": [FIRST], "cursor": "c1"})):
        send.side_effect = [*before, gone]
        result = invoke(*CHILDREN, "--all")
        assert result.exit_code == 3 and not result.stdout
        said = json.loads(result.stderr)
        assert said["reason_code"] == "HISTORY_GONE" and "no longer available" in said["hint"]
    # A run that is not there is another thing.
    send.side_effect = [refusal(404, "not_found")]
    assert "hint" not in json.loads(invoke(*CHILDREN).stderr)


def test_any_other_failure_keeps_the_pages_before_it(cli_sdk, send):  # noqa: F811
    send.side_effect = [*pages({"items": [FIRST], "cursor": "c1", "not_kept": 1}), refusal(400, "invalid")]
    result = invoke(*CHILDREN, "--all")
    shown = json.loads(result.stdout)
    assert result.exit_code == 4 and (len(shown["items"]), shown["not_kept"], shown["cursor"]) == (1, 1, "c1")


def test_a_run_of_another_parent_is_refused(sdk, send):  # noqa: F811
    send.return_value = pages({"items": [{**FIRST, "parent_run_id": CHILD}]})[0]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.list_runs(parent_run_id=ID)


# ---- the order of the waits ----


@pytest.mark.parametrize("order", ["wait_oldest", "wait_newest"])
def test_the_order_of_the_waits(cli_sdk, send, order):  # noqa: F811
    waiting = {**RUN, "waits_for": ["approval"], "waiting_since_ms": 5}
    send.side_effect = pages({"items": [waiting], "cursor": "c1"}, {"items": [], "incomplete": True})
    result = invoke("run", "list", "--order", order, "--all")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert shown["items"] == [waiting] and shown["incomplete"] is True
    assert "are not in the list" in result.stderr
    assert all((r["order"], r["state"], r["top_level"]) == (order, "needs_person", True) for r in asked(send))


def test_the_usual_order_needs_no_state(cli_sdk, send):  # noqa: F811
    send.return_value = pages({"items": [RUN]})[0]
    result = invoke("run", "list", "--order", "created")
    assert result.exit_code == 0 and asked(send) == [{"order": "created"}] and not result.stderr
    assert "'oldest' is not one of" in invoke("run", "list", "--order", "oldest").stderr


@pytest.mark.parametrize("field, option", [("order", ("--order", "wait_oldest")), ("parent_run_id", CHILDREN[2:])])
def test_a_region_with_an_older_service(cli_sdk, send, field, option):  # noqa: F811
    send.return_value = older(f"{field} is not a known field; the known fields are state and workflow", field)
    result = invoke("run", "list", *option)
    assert result.exit_code == 4
    assert json.loads(result.stderr)["message"] == f"this region does not support {field} yet"


# ---- an approval that no longer waits ----


@pytest.mark.parametrize("reason, field, hint", [
    ("APPROVAL_DECIDED", "approval_id", "To see how"),
    ("APPROVAL_EXPIRED", "approval_id", "Nobody can decide it any more"),
    ("RUN_CANCELLED", "run_id", "nothing to decide any more"),
    ("RUN_ENDED", "run_id", "nothing to decide any more"),
])
def test_why_an_approval_no_longer_waits(cli_sdk, send, reason, field, hint):  # noqa: F811
    send.return_value = refusal(403, "denied", reason, field, "the service says why")
    result = invoke(*APPROVAL)
    said = json.loads(result.stderr)
    assert result.exit_code == 2 and (said["reason_code"], said["field"]) == (reason, field)
    assert said["message"] == "the service says why" and hint in said["hint"]


def test_a_refusal_without_a_reason_leaves_it_open(cli_sdk, send):  # noqa: F811
    send.return_value = refusal(403, "denied")
    said = json.loads(invoke(*APPROVAL).stderr)
    assert said["reason_code"] is None
    assert said["hint"].startswith("Possible causes: the approval no longer waits, or you may not see it.")
    # A reason that this version has no words for is the cause: nothing else is guessed.
    send.return_value = refusal(403, "denied", "OF_A_LATER_SERVICE")
    assert "hint" not in json.loads(invoke(*APPROVAL).stderr)


# ---- what tables show ----


def test_the_address_of_a_request_with_an_unknown_outcome(cli_sdk, send):  # noqa: F811
    parts = [
        {"text": "/tickets/"}, {"text": "7\x1b[2J‮", "filled": True}, {"text": "?key="},
        {"text": "[REDACTED]", "hidden": True},
    ]
    job = {**JOB, "state": "needs_resolution", "reason": "outcome_unknown", "ended_ms": 5}
    jobs = [{**job, "address": parts}, {**job, "address_withheld": True}, {**job, "address_omitted": True}]
    send.return_value = pages({"items": jobs})[0]
    shown = invoke("run", "jobs", "--run-id", ID, output="table")
    assert shown.exit_code == 0, shown.output
    below = shown.stdout.split("Address of the request whose outcome is not known:\n")[1]
    assert below == (
        "  enrich  /tickets/7\\x1b[2J\\U0000202E?key=[REDACTED]\n"
        "  enrich  not shown: it needs the permission workflow.approve\n"
        "  enrich  too large to show here: add --all --limit 1\n"
    )
    assert json.loads(invoke("run", "jobs", "--run-id", ID).stdout)["items"] == jobs
    send.return_value = pages({"items": [JOB]})[0]
    assert "Address" not in invoke("run", "jobs", "--run-id", ID, output="table").stdout


def test_how_many_runs_a_step_started(cli_sdk, send):  # noqa: F811
    node = {"step_id": "enrich", "scope": [], "use": "lc/subflow", "states": {"completed": 7}, "attempts": 7,
            "job_ids": [], "child_run_ids": [CHILD, OLD], "child_runs": 7, "values_available": False}
    send.return_value = pages({"run_id": ID, "items": [node]})[0]
    shown = invoke("run", "graph", "--run-id", ID, output="table")
    assert f"  enrich  7 in all: limacharlie workflow run list --parent-run-id {ID} --all\n" in shown.stdout
    assert not shown.stderr

    # The oldest history is gone, and so is the list.
    send.return_value = pages({"run_id": ID, "items": [node], "incomplete": True})[0]
    shown = invoke("run", "graph", "--run-id", ID, output="table")
    assert "  enrich  at least 7 in all\n" in shown.stdout and "--parent-run-id" not in shown.stdout
    assert "every count is at least what it says" in shown.stderr

    send.return_value = pages({"run_id": ID, "items": [{**node, "child_runs": 2}]})[0]
    assert "in all" not in invoke("run", "graph", "--run-id", ID, output="table").stdout


def test_why_a_workflow_does_not_run(cli_sdk, send):  # noqa: F811
    for status in (
        {"workflow": "demo", "state": "blocked", "reason": "STALE_REFERENCES",
         "stale_reference": {"kind": "table", "name": "notes"}},
        {"workflow": "demo", "state": "disabled", "reason": "POLICY_DISABLED", "disabled_because": "expired",
         "expired_at_ms": 5},
    ):
        send.return_value = pages(status)[0]
        assert json.loads(invoke("status", "get", "demo").stdout) == status
