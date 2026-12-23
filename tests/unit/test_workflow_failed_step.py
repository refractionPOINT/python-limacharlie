"""Handlers of a failed step (``except Failed``) in runs, suites and the CLI. Offline only."""

import base64
import json
import sys

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import render
from limacharlie.workflow import WorkflowProject, graph, package_sha256
from limacharlie.workflow.contract import canonical, loads, validate
from limacharlie.workflow.project import GRANTS
from limacharlie.workflow.testing import Applied, Fakes, Fault, WorkflowTestError, project
from limacharlie.workflow.testing.plugin import suite_case, suite_refs
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401
from tests.unit.test_workflow_testing import OWNER, PROJECTS, package, raising, replayed, tool  # noqa: F401
from tests.unit.test_workflow_wave2 import cli_sdk, invoke, sdk, send  # noqa: F401

EVENT = {"id": "d1", "host": "ws1", "title": "Odd login"}
REFUSED = {"status": 422, "json": {"error": "no such queue"}}
REFUSAL = Fault("failed", "http_refused", response=REFUSED)


@pytest.fixture
def tickets(tool):  # noqa: F811
    sys.modules.pop("workflow_loop_tickets", None)
    yield project(PROJECTS / "tickets", package=package("tickets"))
    sys.modules.pop("workflow_loop_tickets", None)


def answers(ticket=None, page=None, owner=None):
    """Every call works, but for the faults that are given"""
    fakes = Fakes()

    def answer(request):
        fault = {"tickets": ticket, "pager": page}[request["connection"]]
        if fault:
            raise fault
        return {"status": 201}

    fakes.effects["http.send@1"] = answer
    fakes.reads["owner"] = owner or (lambda args: {**OWNER, "input": args})
    return fakes


def test_the_suite_of_the_project_passes(tickets):
    refs = suite_refs(tickets)
    assert sorted(refs) == ["loop/found", "loop/nobody", "loop/opened", "loop/paged", "loop/stale"]
    for name in refs:
        assert suite_case(tickets, name)["passed"], name


def test_the_flow_goes_on_after_a_refusal(tickets):
    run = tickets.run(inputs=EVENT, fakes=answers(REFUSAL))
    assert run.state == "completed"
    assert run.output == {"tracked_in": "pager", "why": "http_refused", "status": 422}
    step = run.step("send_ticket")
    assert (step.state, step.reason, step.branch, step.failure) == ("failed", "http_refused", "error", "http_refused")
    record = run.handled("send_ticket")
    validate("CaughtFailure", record)
    assert (record["step"], record["reason"], record["status"], record["attempts"]) == ("send_ticket", "http_refused", 422, 1)
    assert record["response"] == REFUSED
    assert run.intents[1]["args"]["json"] == {"why": record["detail"]}
    promoted = run.to_case("loop/promoted")["case"]
    handled = [a for a in promoted["expect"]["assertions"] if a["kind"] == "handled"]
    assert handled == [
        {"kind": "handled", "at": {"step_id": "send_ticket", "path": [], "attempt": 1}, "equals": "http_refused"}
    ]
    assert replayed(tickets, run)["passed"]


def test_a_read_without_an_answer_in_time_is_caught(tickets):
    run = tickets.run(inputs=EVENT, fakes=answers(owner=raising("timed_out")))
    assert run.output == {"tracked_in": "tickets", "why": "", "status": 201} and run.ran("no_owner")
    step = run.step("owner")
    assert (step.state, step.reason, step.branch, step.failure) == ("timed_out", "deadline", "timed_out", "deadline")
    assert run.handled("owner")["reason"] == "deadline"
    assert replayed(tickets, run)["passed"]


def test_a_handler_that_raises_took_over_too(tickets):
    run = tickets.run(inputs=EVENT, fakes=answers(Fault("failed", "not_sent"), Fault("failed", "rate_limited")))
    assert run.state == "failed" and run.output is None
    assert run.handled("send_ticket")["reason"] == "not_sent" and run.handled("send_ticket")["status"] == 0
    assert run.handled("page")["reason"] == "rate_limited"
    assert replayed(tickets, run)["passed"]


def test_no_handler_took_over(tickets):
    good = tickets.run(inputs=EVENT, fakes=answers())
    assert good.state == "completed" and good.step("send_ticket").failure is None
    assert good.handled("send_ticket") is None and good.handled("owner") is None
    assert not [a for a in good.to_case("loop/good")["case"]["expect"]["assertions"] if a["kind"] == "handled"]
    # The ticket may exist: no handler decides that.
    lost = tickets.run(inputs=EVENT, fakes=answers(Fault("unknown")))
    assert lost.state == "needs_resolution" and lost.handled("send_ticket") is None
    assert lost.step("send_ticket").failure is None and not lost.ran("page")
    with pytest.raises(KeyError):
        good.handled("send_tickets")


def test_a_person_settles_an_unknown_outcome(tickets):
    # The ticket was there: the run goes on with the fields that the person entered.
    run = tickets.run(inputs=EVENT, fakes=answers(Applied({"status": 201})))
    assert run.state == "completed" and run.output == {"tracked_in": "tickets", "why": "", "status": 201}
    assert run.step("send_ticket").state == "completed" and run.handled("send_ticket") is None
    sent = [o for o in run.to_case("loop/found")["case"]["observations"] if o["kind"] == "effect"]
    assert [o["result"] for o in sent] == [{"status": "ok", "by_person": True, "value": {"status": 201}}]
    assert replayed(tickets, run)["passed"]
    # It was not: the step failed, and its handler goes on another way.
    run = tickets.run(inputs=EVENT, fakes=answers(Fault("failed", "not_applied")))
    assert run.handled("send_ticket")["reason"] == "not_applied" and run.output["tracked_in"] == "pager"
    assert replayed(tickets, run)["passed"]


def test_an_answer_of_a_person_that_does_not_fit(tickets):
    for fakes, why in (
        (answers(owner=lambda args: Applied({})), "only of an effect"),
        (answers(Applied({"status": float("nan")})), "not JSON"),
        (answers(Applied({"text": "x" * (64 << 10)})), "over the limit of 65536"),
    ):
        with pytest.raises(WorkflowTestError, match=why):
            tickets.run(inputs=EVENT, fakes=fakes)


@pytest.mark.parametrize("trigger, tracked_in", [
    ({"kind": "manual"}, "pager"),
    ({"kind": "manual", "late_ms": 0}, "pager"),
    ({"kind": "dr", "late_ms": 3_600_000}, "pager"),
    ({"kind": "dr", "late_ms": 3_600_001}, "nobody"),
])
def test_a_flow_reads_how_late_it_started(tickets, trigger, tracked_in):
    run = tickets.run(inputs=EVENT, trigger=trigger, fakes=answers(Fault("failed", "not_sent")))
    assert run.output["tracked_in"] == tracked_in
    late = {k: v for k, v in trigger.items() if v}
    assert run.to_case("loop/late")["case"]["trigger"] == late
    assert replayed(tickets, run)["passed"]


def test_handlers_that_nothing_ran(tickets):
    assert tickets.untried_handlers() == []  # nothing ran at all
    tickets.run(inputs=EVENT, fakes=answers())
    assert tickets.untried_handlers() == ["owner", "page", "send_ticket"]
    assert suite_case(tickets, "loop/paged")["passed"]
    assert tickets.untried_handlers() == ["page"]
    tickets.run(inputs=EVENT, fakes=answers(REFUSAL, Fault("failed", "not_sent")))
    assert tickets.untried_handlers() == []


class Reporter:
    def __init__(self, stash, case=None):
        self.config, self.text, self.stats = self, "", {}
        self.stash, self.case = stash, case

    def getoption(self, name):
        return self.case

    def section(self, title):
        self.text += title + "\n"

    line = section


def test_the_note_about_handlers(tickets):
    from limacharlie.workflow.testing import plugin

    tickets.run(inputs=EVENT, fakes=answers(REFUSAL))
    for given, case, noted in ((tickets, None, True), (tickets, "loop/opened", False), (None, None, False)):
        reporter = Reporter({plugin._SUITE: plugin._Suite(), **({plugin._PROJECT: given} if given else {})}, case)
        plugin.pytest_terminal_summary(reporter, reporter)
        assert ("ran the `except Failed` of: owner, page" in reporter.text) == noted


def test_graph_of_a_handler():
    bundle = package("tickets")
    plan = loads(base64.b64decode(bundle["blobs"][bundle["manifest"]["plan"]["sha256"]]))
    text = graph.mermaid(graph.model(plan))
    assert "-- error -->" in text and "-- timed_out -->" in text and "page_raise" in text


# ---- who hears about a failed run ----


def test_init_writes_who_hears_about_a_run(local_project):  # noqa: F811
    root = local_project.root
    grants = json.loads((root / GRANTS).read_bytes())
    assert grants == {
        "allow_manual": True, "identity": "hive://secret/change-me", "extensions": ["ext-feedback/send_notification"],
        "monitor": {"failures": True, "approvals": True, "channel": "change-me"},
    }
    before = package_sha256(root)
    for ready in ({"identity": "hive://secret/key"}, {"monitor": {"failures": True, "channel": "soc"}}):
        with pytest.raises(ValueError, match="placeholders of workflow init"):
            render(root, "demo", {}, policy={**grants, **ready})
    policy = {**grants, "identity": "hive://secret/key", "monitor": {"failures": True, "approvals": True, "channel": "soc"}}
    given = render(root, "demo", {}, policy=policy)["hives"]["workflow_policy"]["demo"]["data"]
    assert given["monitor"] == {"failures": True, "approvals": True, "channel": "soc"}
    render(root, "demo", {}, policy={"allow_manual": True})
    (root / GRANTS).unlink()
    assert package_sha256(root) == before  # no part of the package


def test_init_of_a_project_that_nobody_starts_by_hand(local_project, tmp_path):  # noqa: F811
    from tests.unit.test_workflow_project import _starter

    text = (local_project.root / "workflow.toml").read_bytes().replace(b'triggers = ["manual"]', b'triggers = ["dr"]')
    starter = _starter(local_project, **{"workflow.toml": text})
    WorkflowProject(tmp_path / "new").init(template="nightly-export", starters=[starter])
    assert "allow_manual" not in json.loads((tmp_path / "new" / GRANTS).read_bytes())


# ---- the run list ----


def test_cli_lists_runs_with_a_handled_failure(cli_sdk, send):  # noqa: F811
    send.return_value = 200, canonical({"items": []})
    result = invoke("run", "list", "--handled-failures")
    assert result.exit_code == 0, result.output
    assert json.loads(send.call_args.args[2])["handled_failures"] is True


# ---- a person says what happened ----

JOB = {
    "job_id": "a" * 64, "at": {"step_id": "send_ticket", "path": [], "attempt": 1}, "state": "needs_resolution",
    "reason": "outcome_unknown", "revision": "4", "effect_id": "b" * 64,
    "answer_fields": [
        {"pointer": "/json/id", "required": True, "schema": {"type": "string"}},
        {"pointer": "/status", "required": False, "schema": {"type": "integer"}},
    ],
}


def reconcile(*more, **kwargs):
    return invoke(
        "run", "reconcile", "--run-id", "c" * 64, "--job-id", JOB["job_id"], "--effect-id", JOB["effect_id"],
        "--expected-revision", "4", "--idempotency-key", "k1", "--evidence-ref", "SEC-42", *more, **kwargs,
    )


def test_cli_shows_what_to_enter(cli_sdk, send):  # noqa: F811
    send.return_value = 200, canonical({"items": [JOB, {**JOB, "job_id": "d" * 64, "answer_fields": []}]})
    shown = CliRunner().invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", "c" * 64])
    assert shown.exit_code == 0, shown.output
    assert "--answer-file" in shown.output
    assert shown.output.count("send_ticket  /json/id (required)") == 1
    assert shown.output.count("send_ticket  /status (optional)") == 1


def test_cli_sends_what_a_person_found(cli_sdk, send, tmp_path):  # noqa: F811
    at, answer = tmp_path / "at.json", {"json": {"id": "secret-7"}}
    at.write_bytes(canonical(JOB["at"]))
    given = ("--at-file", str(at), "--outcome", "applied")
    send.return_value = 200, canonical({"state": "applied", "revision": "5"})
    sent = reconcile(*given, "--answer-file", "-", "--note", "Found the ticket", input=canonical(answer))
    assert sent.exit_code == 0 and "secret-7" not in sent.output, sent.output
    request = json.loads(send.call_args.args[2])
    assert (request["answer"], request["note"], request["outcome"]) == (answer, "Found the ticket", "applied")
    send.reset_mock()
    for bad in (("--note", ""), ("--note", "x" * 513), ("--note", "a\x07b")):
        assert reconcile(*given, *bad).exit_code == 4
    broken = reconcile(*given, "--answer-file", "-", input=b'{"json": secret-7')
    assert broken.exit_code == 4 and "secret-7" not in broken.output
    assert not send.called
