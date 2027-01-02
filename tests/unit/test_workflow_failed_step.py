"""Handlers of a failed step (``except Failed``) in runs, suites and the CLI. Offline only."""

import base64
import json
import sys

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import render, rollback_policy_document
from limacharlie.workflow import WorkflowProject, graph, package_sha256
from limacharlie.workflow.contract import canonical, loads, validate
from limacharlie.workflow.project import GRANTS, collect
from limacharlie.workflow.stubs import generate
from limacharlie.workflow.testing import Applied, Fakes, Fault, WorkflowTestError, project
from limacharlie.workflow.testing.plugin import suite_case, suite_refs
from limacharlie.workflow.testing.run import _ISOLATED, _TRIED, _mismatch
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401
from tests.unit.test_workflow_testing import OWNER, PROJECTS, package, raising, replayed, tool  # noqa: F401
from tests.unit.test_workflow_wave2 import cli_sdk, invoke, sdk, send  # noqa: F401
from tests.unit.test_workflow_wave3 import RUN

EVENT = {"id": "d1", "host": "ws1", "title": "Odd login"}
REFUSED = {"status": 422, "json": {"error": "no such queue"}}  # The members that send_ticket names.
REFUSAL = Fault("failed", "http_refused", response=REFUSED)


@pytest.fixture
def tickets(tool):  # noqa: F811
    sys.modules.pop("workflow_loop_tickets", None)
    _TRIED.clear()
    _ISOLATED.clear()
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
    fakes.reads["owner"] = owner or (lambda args: OWNER)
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
    ({"kind": "schedule", "late_ms": 3_600_001}, "nobody"),
])
def test_a_flow_reads_how_late_it_started(tickets, trigger, tracked_in):
    run = tickets.run(inputs=EVENT, trigger=trigger, fakes=answers(Fault("failed", "not_sent")))
    assert run.output["tracked_in"] == tracked_in
    late = {k: v for k, v in trigger.items() if v}
    assert run.to_case("loop/late")["case"]["trigger"] == late
    assert replayed(tickets, run)["passed"]


def test_a_trigger_that_the_workflow_does_not_have_is_named(tickets):
    with pytest.raises(WorkflowTestError, match="'webhook' is not one of this workflow: give the run one of dr, manual, schedule"):
        tickets.run(inputs=EVENT, trigger={"kind": "webhook"}, fakes=answers())


def test_handlers_that_nothing_ran(tickets):
    assert tickets.untried_handlers() == []  # nothing ran at all
    tickets.run(inputs=EVENT, fakes=answers())
    assert tickets.untried_handlers() == ["owner", "page", "send_ticket"]
    assert suite_case(tickets, "loop/paged")["passed"]
    assert tickets.untried_handlers() == ["page"]
    tickets.run(inputs=EVENT, fakes=answers(REFUSAL, Fault("failed", "not_sent")))
    assert tickets.untried_handlers() == []
    # A test may open the project itself: what it ran counts for the note too.
    assert project(PROJECTS / "tickets", package=package("tickets")).untried_handlers() == []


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


def test_the_note_about_hosts_that_stay_isolated(tickets):
    from limacharlie.workflow.testing import plugin

    def note():
        reporter = Reporter({plugin._SUITE: plugin._Suite()})
        plugin.pytest_terminal_summary(reporter, reporter)
        return reporter.text

    def ended(*changes):
        tickets._note_handled({"steps": [], "changes": [{"at": {"step_id": s, "path": []}, **more} for s, more in changes]})

    tickets._note_handled({"steps": []})
    ended(("tag", {}), ("rejoined", {"host_isolated": False}))
    assert note() == ""
    ended(("cut_off", {"host_isolated": True}), ("again", {"host_isolated": True}))
    assert "A run here ended with a host still isolated by: again, cut_off\n" in note()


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
    for ready, field in (
        ({"identity": "hive://secret/key"}, "monitor.channel"),
        ({"monitor": {"failures": True, "channel": "soc"}}, "identity"),
    ):
        with pytest.raises(ValueError, match=f"^policy: {field} is still a placeholder: "):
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
    WorkflowProject(tmp_path / "new").init(template="nightly-export", starter=starter)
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
        {"pointer": "/json/url", "required": False, "some_paths": True, "schema": {"type": "string"}},
        {"pointer": "/status", "required": False, "schema": {"type": "integer"}},
        {"pointer": "/headers", "required": True, "members": ["/headers/etag", "/headers/x\x1b"], "schema": {}},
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
    some = "send_ticket  /json/url (only some paths read it; without it a run that takes such a path fails there)"
    assert shown.output.count(some) == 1
    assert shown.output.count("send_ticket  /status (optional: the flow has a default for it)") == 1
    members = "send_ticket  /headers (required. The answer also needs /headers/etag, /headers/x\\x1b, or the service refuses it)"
    assert shown.output.count(members) == 1, shown.output


def test_cli_says_what_an_answer_lacks(cli_sdk, send, tmp_path):  # noqa: F811
    at = tmp_path / "at.json"
    at.write_text(json.dumps(JOB["at"]))
    # The command asks for nothing: the service took the answer without the field.
    for lacks, told in ((["/json/url"], "/json/url"), ([""], "a value"), (None, None)):
        receipt = {"run_id": "c" * 64, "state": "applied", "revision": "5", **({"answer_missing": lacks} if lacks else {})}
        send.return_value = 200, canonical(receipt)
        done = reconcile("--at-file", str(at), "--outcome", "applied", "--answer", '{"json": {"id": "7"}}')
        assert done.exit_code == 0, done.output
        assert json.loads(done.output[:done.output.index("\n}") + 2]) == receipt
        assert (f"The answer lacks {told}. Only some paths" in done.output) == bool(lacks)


def test_cli_shows_when_a_refused_write_goes_out_again(cli_sdk, send):  # noqa: F811
    waits = {**JOB, "state": "ready", "reason": "rate_limited", "answer_fields": [], "resend": {
        "reason": "rate_limited", "sent_ms": 1_800_000_000_000, "again_ms": 1_800_000_060_000, "sends": 3}}
    send.return_value = 200, canonical({"items": [waits]})
    shown = CliRunner().invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", "c" * 64])
    assert shown.exit_code == 0, shown.output
    assert "send_ticket  2027-01-15 08:01:00 UTC (rate_limited, tries so far: 3)" in shown.output


def test_cli_shows_since_when_a_step_waits_for_a_sandbox(cli_sdk, send):  # noqa: F811
    waits = {**JOB, "state": "runner", "reason": "waiting_for_sandbox", "answer_fields": [], "sandbox_wait_since_ms": 1_800_000_000_000}
    send.return_value = 200, canonical({"items": [waits]})
    shown = CliRunner().invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", "c" * 64])
    assert shown.exit_code == 0, shown.output
    assert "goes on by itself, since:\n  send_ticket  2027-01-15 08:00:00 UTC" in shown.output


def test_cli_shows_for_which_limit_a_step_waits(cli_sdk, send):  # noqa: F811
    waits = {**JOB, "state": "ready", "reason": "capacity", "answer_fields": []}
    for more, shows in (({"detail_code": "cases_busy"}, True), ({}, False)):
        send.return_value = 200, canonical({"items": [{**waits, **more}]})
        shown = CliRunner().invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", "c" * 64])
        assert shown.exit_code == 0, shown.output
        assert ("because of the limit:\n  send_ticket  cases_busy\n" in shown.output) is shows


def test_cli_lists_the_runs_behind_the_failure_counts(cli_sdk, send):  # noqa: F811
    send.return_value = 200, canonical({"items": []})
    result = invoke("run", "list", "--state", "failed_any", "--top-level", "--failed-from-ms", "5", "--failed-until-ms", "9")
    assert result.exit_code == 0, result.output
    request = json.loads(send.call_args.args[2])
    assert request.items() >= {"state": "failed_any", "top_level": True, "failed_from_ms": 5, "failed_until_ms": 9}.items()


OPEN = {"type": "object", "additionalProperties": True, "required": ["status"], "properties": {"status": {"type": "integer"}}}


def test_an_activity_takes_an_open_object():
    schema = {"type": "object", "additionalProperties": False, "required": ["said"],
              "properties": {"said": OPEN, "all": {"type": "array", "items": {"type": "object", "additionalProperties": True}}}}
    assert _mismatch(schema, {"said": {"status": 409, "json": {"error": "x"}}, "all": [{"state": "failed"}]}) is None
    assert _mismatch(schema, {"said": {"json": {}}}) == "/said/status is missing"
    assert _mismatch(schema, {"said": {"status": "409"}}) == "/said/status is not of type integer"
    assert _mismatch(schema, {"said": {"status": 1}, "more": 1}) == "/more is not a declared property"


def test_the_types_of_an_open_object(local_project):  # noqa: F811
    doc, files = collect(local_project.root, locked=True)
    schema = {"type": "object", "additionalProperties": False, "required": ["said"], "properties": {"said": OPEN}}
    result = {"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    files = {**files, "schemas/said.json": canonical(schema), "schemas/ok.json": canonical(result)}
    doc["activities"] = {"read_it": {"inputs": "schemas/said.json", "outputs": "schemas/ok.json"}}
    assert "'said': dict[str, Any]" in generate(doc, files)
    for bad in ({"inputs": "schemas/ok.json", "outputs": "schemas/said.json"}, {"inputs": "open", "outputs": "schemas/ok.json"}):
        doc["activities"] = {"read_it": bad}
        with pytest.raises(ValueError, match="closed object"):
            generate(doc, {**files, "open": canonical(OPEN)})


def test_a_handler_gets_the_named_members_of_a_refusal(tickets):
    more = Fault("failed", "http_refused", response={"status": 422, "json": {"error": "no such queue", "trace": "t1"}})
    run = tickets.run(inputs=EVENT, fakes=answers(more))
    assert run.handled("send_ticket")["response"] == REFUSED
    assert replayed(tickets, run)["passed"]


def test_a_fake_gives_the_whole_answer(tickets):
    whole = {"status": 201, "content_type": "application/json", "json": {"id": "7", "owner": "it"}}
    fakes = answers()
    fakes.effects["http.send@1"] = lambda request: whole
    run = tickets.run(inputs=EVENT, fakes=fakes)
    assert run.output == {"tracked_in": "tickets", "why": "", "status": 201}
    sent = [o for o in run.to_case("loop/part")["case"]["observations"] if o["kind"] == "effect"]
    assert [o["result"]["value"] for o in sent] == [whole]  # The projection of the step cuts it.
    assert replayed(tickets, run)["passed"]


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
    for broken in (
        reconcile(*given, "--answer-file", "-", input=b'{"json": secret-7'),
        reconcile(*given, "--answer", '{"json": secret-7'),
        reconcile(*given, "--answer", '{"json": 1}', "--answer-file", "-", input=b'{"json": 1}'),
    ):
        assert broken.exit_code == 4 and "secret-7" not in broken.output
    assert not send.called


def settle(*more):
    return invoke("run", "reconcile", "--run-id", "c" * 64, "--evidence-ref", "SEC-42", *more)


def test_cli_reads_from_the_run_what_a_person_settles(cli_sdk, send):  # noqa: F811
    other = {**JOB, "job_id": "d" * 64, "effect_id": "e" * 64, "at": {**JOB["at"], "step_id": "tell"}, "revision": "9"}
    no_action = {**other, "job_id": "f" * 64}
    del no_action["effect_id"]
    listed, receipt = (200, canonical({"items": [JOB, other, no_action]})), (200, canonical({"state": "applied"}))

    send.side_effect = [listed, receipt]
    sent = settle("--step", "send_ticket", "--outcome", "applied", "--answer", '{"json": {"id": "secret-7"}}')
    assert sent.exit_code == 0 and "secret-7" not in sent.output, sent.output
    assert json.loads(send.call_args_list[0].args[2])["state"] == "needs_resolution"
    request = json.loads(send.call_args.args[2])
    assert request["answer"] == {"json": {"id": "secret-7"}} and request["expected_revision"] == "4"
    # What was printed sends the same request again, without another look at the run.
    again = next(line for line in sent.output.splitlines() if line.startswith('{"at"'))
    path = "/effects/" + JOB["effect_id"] + "/reconcile"
    assert path in send.call_args.args[0]
    send.reset_mock(side_effect=True)
    send.side_effect = [receipt]
    repeated = CliRunner().invoke(
        cli, ["workflow", "run", "reconcile", "--run-id", "c" * 64, "--evidence-ref", "SEC-42", "--outcome", "applied",
              "--answer", '{"json": {"id": "secret-7"}}', "--file", "-"], input=again)
    assert repeated.exit_code == 0, repeated.output
    assert path in send.call_args.args[0] and json.loads(send.call_args.args[2]) == request

    for more, why in (
        ((), "2 actions need an answer (steps: send_ticket, tell). Choose a step"),
        (("--step", "gone"), "no action of this run needs an answer there"),
        (("--job-id", "f" * 64), "no action of this run needs an answer there"),
    ):
        send.reset_mock(side_effect=True)
        send.side_effect = [listed]
        refused = settle("--outcome", "not_applied", *more)
        assert refused.exit_code == 4 and why in refused.output, refused.output
    send.reset_mock(side_effect=True)
    assert settle("--outcome", "not_applied", "--effect-id", "e" * 64).exit_code == 4
    assert not send.called


def test_cli_lists_the_runs_that_wait_for_a_person(cli_sdk, send):  # noqa: F811
    # An empty page is not the last one.
    send.side_effect = [(200, canonical(p)) for p in ({"items": [], "cursor": "c1"}, {"items": [RUN]})]
    result = invoke("run", "list", "--state", "needs_person", "--workflow", RUN["workflow"], "--all")
    assert result.exit_code == 0, result.output
    assert [r["run_id"] for r in json.loads(result.output)["items"]] == [RUN["run_id"]]
    asked = [json.loads(call.args[2]) for call in send.call_args_list]
    assert all(a["top_level"] is True and a["state"] == "needs_person" and a["workflow"] == RUN["workflow"] for a in asked)
    assert asked[1]["cursor"] == "c1"
    send.reset_mock(side_effect=True)
    send.return_value = 200, canonical({"items": [], "cursor": "c1"})
    assert "add --all" in invoke("run", "list", "--state", "needs_person").output
    send.return_value = 200, canonical({"items": [RUN]})
    # The runs behind the failure counts are in states of their own too. A real state is checked.
    assert invoke("run", "list", "--state", "failed_any").exit_code == 0
    assert json.loads(send.call_args.args[2])["top_level"] is True
    assert invoke("run", "list", "--state", "failed").exit_code == 1
    assert "top_level" not in json.loads(send.call_args.args[2])


def test_cli_shows_how_long_an_approval_waits_and_whose_child_it_is(cli_sdk, send):  # noqa: F811
    def job(step, **more):
        return {"job_id": "a" * 64, "at": {"step_id": step, "path": [], "attempt": 1}, "revision": "1", **more}

    asks = {"state": "approval", "approval_expires_at_ms": 1_800_000_000_000}
    send.return_value = 200, canonical({"items": [
        job("mine", **asks, voted=True), job("open", **asks, voted=False), job("not_said", **asks),
        job("child", state="subflow", child_run_id="b" * 64, child_workflow="notify"),
    ]})
    shown = CliRunner().invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", "c" * 64])
    assert shown.exit_code == 0, shown.output
    lines = shown.output.splitlines()
    assert "  mine  2027-01-15 08:00:00 UTC, you voted" in lines
    assert "  open  2027-01-15 08:00:00 UTC, you have not voted" in lines
    assert "  not_said  2027-01-15 08:00:00 UTC" in lines
    assert f"  child  {'b' * 64} (notify)" in lines


# ---- the settings of a live policy ----

LIVE = {
    "version": 3, "package_sha256": "a" * 64, "profile": "default", "profile_sha256": "b" * 64, "allow_manual": True,
    "max_active": 5, "monitor": {"channel": "ops", "failures": True, "silence_seconds": 600},
}


@pytest.fixture
def update(cli_sdk, monkeypatch):  # noqa: F811
    def run(*args, **kwargs):
        written = []
        record = {"data": LIVE, "sys_mtd": {"etag": "e1", "write_version": "w1"}}
        monkeypatch.setattr(cli_sdk, "get_record", lambda hive, name: record)
        monkeypatch.setattr(cli_sdk, "_write", lambda *a: written.append(a) or {"name": a[1]})
        result = invoke("policy", "update", "score", *args, **kwargs)
        return result, written

    return run


def test_policy_update_changes_only_what_it_names(update):
    result, written = update(
        "--monitor-approvals", "--no-monitor-failures", "--monitor-channel", "soc", "--max-start-delay", "30m", "--paused",
        "--unset", "max-active", "--unset", "monitor-silence",
    )
    assert result.exit_code == 0, result.output
    want = {k: v for k, v in LIVE.items() if k != "max_active"} | {
        "monitor": {"channel": "soc", "failures": False, "approvals": True}, "max_start_delay_seconds": 1800, "paused": True,
    }
    assert written == [("workflow_policy", "score", want, "e1", "w1")]
    assert json.loads(result.output) == {
        "controls": {k: want[k] for k in ("paused", "max_start_delay_seconds", "monitor")}, "write": {"name": "score"}}


def test_policy_update_with_other_values(update):
    for args, stdin, want in (
        (("--max-start-delay", "0"), None, {"max_start_delay_seconds": 0}),
        (("--monitor-silence", "30d"), None, {"monitor": {**LIVE["monitor"], "silence_seconds": 2592000}}),
        (("--queue-ttl", "1h", "--file", "-"), '{"source_orgs": ["00000000-0000-4000-8000-000000000001"]}',
         {"queue": {"ttl_seconds": 3600}, "source_orgs": ["00000000-0000-4000-8000-000000000001"]}),
    ):
        result, written = update(*args, input=stdin)
        assert result.exit_code == 0, result.output
        assert written[0][2] == {**LIVE, **want}
    result, written = update("--unset", "monitor")
    assert result.exit_code == 0 and "monitor" not in written[0][2]
    result, written = update("--max-active", "5", "--unset", "queue", "--unset", "owner")
    assert result.exit_code == 0 and not written and json.loads(result.output)["write"] is None


def test_a_policy_goes_out_when_the_service_accepts_it(sdk, monkeypatch):  # noqa: F811
    # The service's own cases, unchanged. The SDK must not refuse a name that the service takes; what the service
    # refuses, it says itself.
    accepted = json.loads((PROJECTS / "capture_fields.json").read_bytes())["accepted"]
    assert "create.json.webUrl" in accepted
    written = []
    monkeypatch.setattr(sdk, "_write", lambda *a: written.append(a) or {"name": a[1]})
    base = {k: v for k, v in LIVE.items() if k not in ("max_active", "monitor")}
    for extra in (
        {"capture": {"fields": accepted, "retention_seconds": 60, "required": False}},
        {"monitor": {"approvals": True}}, {"monitor": {"lag_seconds": 10}}, {"monitor": {"volume_per_hour": 1000000}},
        {"max_active": 50000, "max_starts_per_hour": 1000000}, {"inspect_seconds": 60, "inspect_step_values": True},
        {"max_start_delay_seconds": 0}, {"max_start_delay_seconds": 21600},
    ):
        policy = {**base, **extra}
        assert rollback_policy_document(policy, policy) == policy
        sdk.save_policy("score", policy, etag="e1", expected_version="w1")
        assert written.pop() == ("workflow_policy", "score", policy, "e1", "w1")
    for delay in (-1, 21601, 1.5, None, "0", False):
        with pytest.raises(ValueError):
            validate("Policy", {**base, "max_start_delay_seconds": delay})
    # 0 is never late, and absent the default: a rollback turns neither into the other.
    assert rollback_policy_document({**base, "max_start_delay_seconds": 60}, {"max_start_delay_seconds": 0}) == {
        **base, "max_start_delay_seconds": 0}
    assert rollback_policy_document({**base, "max_start_delay_seconds": 0}, {}) == base


def test_policy_update_refuses(update):
    for args, stdin in (
        ((), None),
        (("--max-start-delay", "7h"), None),
        (("--max-start-delay", "soon"), None),
        (("--max-active", "0"), None),
        (("--monitor-channel", "a", "--unset", "monitor"), None),
        (("--monitor-channel", "a", "--unset", "monitor-channel"), None),
        (("--paused", "--file", "-"), '{"paused": false}'),
        (("--file", "-"), '{"allow_manual": false}'),
        (("--file", "-"), "[]"),
    ):
        result, written = update(*args, input=stdin)
        assert result.exit_code == 4 and not written, (args, result.output)


def test_policy_update_has_every_live_control():
    from limacharlie.commands.workflow import _CONTROLS
    from limacharlie.sdk.workflows import LIVE_CONTROLS

    # The two lists: one goes in with --file, the other with --approver.
    assert {key for _, key, *_ in _CONTROLS.values()} == set(LIVE_CONTROLS) - {"source_orgs", "approvers"}
