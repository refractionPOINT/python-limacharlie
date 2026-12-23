"""``w.poll`` in runs, suites, types and the CLI. Offline only."""

import ast
import base64
import sys

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.workflow import graph
from limacharlie.workflow.contract import CATALOG, canonical, loads
from limacharlie.workflow.project import collect
from limacharlie.workflow.stubs import generate
from limacharlie.workflow.testing import Fakes, Fault, WorkflowTestError, project
from limacharlie.workflow.testing.plugin import CaseSession, suite_case, suite_refs
from limacharlie.workflow.testing.run import suite_of
from tests.unit.test_workflow_testing import PROJECTS, package, replayed, tool  # noqa: F401
from tests.unit.test_workflow_wave2 import cli_sdk, sdk, send  # noqa: F401

RUNNING, DONE = {"state": "running"}, {"state": "done", "verdict": "clean"}
LOST, NONE = Fault("failed", "unknown"), {"verdict": "none in 5 minutes"}


@pytest.fixture
def verdict(tool):  # noqa: F811
    sys.modules.pop("workflow_loop_verdict", None)
    yield project(PROJECTS / "verdict", package=package("verdict"))
    sys.modules.pop("workflow_loop_verdict", None)


def says(*answers):
    """A sandbox that gives these answers in turn, and then the last one for ever"""
    left = list(answers)

    def ask(request):
        assert request == {"path": "/jobs/{id}", "params": {"id": "j1"}}
        said = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(said, Fault):
            raise said
        return {"status": 200, "json": said}

    fakes = Fakes()
    fakes.reads["sandbox_job"] = ask
    return fakes


def seen(wf, run):
    """The observations of the promoted case, which passes as the run did"""
    assert replayed(wf, run)["passed"]
    observations = run.to_case("loop/promoted")["case"]["observations"]
    return [(o["at"]["attempt"], o["offset_ms"], o["result"].get("code", o["result"]["status"])) for o in observations]


def test_the_suite_of_the_project_passes(verdict):
    refs = suite_refs(verdict)
    assert refs == [f"loop/{name}" for name in ("done", "third", "lost", "silent", "never", "refused", "late")]
    for ref in refs:
        assert suite_case(verdict, ref)["passed"], ref


@pytest.mark.parametrize("answers, output, state, reason, checks, seconds, kept", [
    ([DONE], {"verdict": "clean"}, "completed", None, 1, 0, [(1, 0, "ok")]),
    ([RUNNING, RUNNING, DONE], {"verdict": "clean"}, "completed", None, 3, 60, [(1, 0, "ok"), (3, 60000, "ok")]),
    ([{}, LOST, LOST, DONE], {"verdict": "clean"}, "completed", None, 4, 90, [(1, 0, "ok"), (2, 30000, "unknown"), (4, 90000, "ok")]),
    ([RUNNING], NONE, "timed_out", "not_ready", 10, 270, [(1, 0, "ok")]),
    ([LOST], NONE, "timed_out", "unknown", 10, 270, [(10, 270000, "unknown")]),
    ([LOST, RUNNING, LOST], NONE, "timed_out", "not_ready", 10, 270, [(1, 0, "unknown"), (2, 30000, "ok"), (3, 60000, "unknown")]),
    ([RUNNING, Fault("timed_out")], NONE, "timed_out", "not_ready", 2, 300, [(1, 0, "ok"), (2, 2592000000, "not_ready")]),
    ([RUNNING, Fault("failed", "conflict")], {"verdict": "conflict"}, "failed", "conflict", 2, 30, [(1, 0, "ok"), (2, 30000, "conflict")]),
], ids=["at once", "third check", "lost checks", "never", "no answer", "one answer", "ended", "refused"])
def test_a_poll_asks_until_it_is_ready(verdict, answers, output, state, reason, checks, seconds, kept):
    fakes = says(*answers)
    run = verdict.run(inputs={"job": "j1"}, fakes=fakes)
    step = run.step("report")
    assert run.output == output and [s["at"]["step_id"] for s in run.steps].count("report") == 1
    assert (step.state, step.reason, step.attempts, step.clock_ms - fakes.clock_ms) == (state, reason, checks, seconds * 1000)
    assert seen(verdict, run) == kept


@pytest.mark.parametrize("checks, reason, attempts", [
    ({3: DONE}, None, 3),
    ({2: LOST}, "not_ready", 10),
    ({1: LOST}, "not_ready", 10),
    ({9: LOST, 10: LOST}, "not_ready", 10),
    ({k: LOST for k in range(1, 11)}, "unknown", 10),
    ({4: Fault("timed_out", "unknown")}, "unknown", 4),
    ({4: Fault("failed", "conflict")}, "conflict", 4),
])
def test_a_suite_leaves_out_checks_that_were_not_ready(verdict, checks, reason, attempts):
    case = verdict.run(inputs={"job": "j1"}, fakes=says(DONE)).to_case("loop/checks")["case"]
    [seen] = case["observations"]
    case["observations"] = [
        {**seen, "at": {**seen["at"], "attempt": k}, "offset_ms": 30_000 * (k - 1),
         "result": said.result("poll", "http.get@1") if isinstance(said, Fault) else seen["result"]}
        for k, said in checks.items()
    ]
    case["expect"] = {"state": "completed", "assertions": []}
    response = verdict._tool.run("simulate", package=verdict.package, suite=suite_of("loop", case), case="loop/checks")
    for report in (response["reports"][0], CaseSession(verdict, "loop/checks", case=case).run()):  # the build, and here
        assert report["passed"], report
        [step] = [s for s in report["steps"] if s["at"]["step_id"] == "report"]
        assert (step.get("reason"), step["at"]["attempt"]) == (reason, attempts)


def test_a_suite_answers_the_request_of_the_poll(verdict):
    case = verdict.run(inputs={"job": "j1"}, fakes=says(DONE)).to_case("loop/checks")["case"]
    case["observations"][0]["request"] = {"path": "/jobs/{id}", "params": {"id": "j2"}}
    with pytest.raises(WorkflowTestError, match="no observation answers read"):
        CaseSession(verdict, "loop/checks", case=case).run()


def test_a_fake_sees_the_time_of_each_check(verdict):
    fakes = says(RUNNING)
    fakes.reads["sandbox_job"] = lambda args: {
        "status": 200, "json": DONE if fakes.now_ms >= fakes.clock_ms + 45_000 else RUNNING,
    }
    assert verdict.run(inputs={"job": "j1"}, fakes=fakes).step("report").attempts == 3


def test_a_poll_never_ends_at_a_deadline(verdict):
    with pytest.raises(WorkflowTestError, match=r"timed_out \(not_ready, unknown\)"):
        verdict.run(inputs={"job": "j1"}, fakes=says(Fault("timed_out", "deadline")))
    with pytest.raises(ValueError, match=r"timed_out \(deadline\)"):
        Fault("timed_out", "not_ready").result("read", "http.get@1")


def test_the_types_of_a_poll():
    doc, files = collect(PROJECTS / "verdict", locked=True)
    text = generate(doc, files)
    ast.parse(text)
    line = next(x for x in text.splitlines() if "def poll" in x)
    assert "alias: Literal['sandbox_job'], /, *, args: m.HttpGetInput, until: Callable[[" in line
    assert "every_s: int, timeout_s: int) -> " in line and "retry" not in line
    assert CATALOG["operations"]["http.get@1"]["kind"] == "read"
    # Two reads are two overloads of each method.
    doc["reads"]["other"] = doc["reads"]["sandbox_job"]
    text = generate(doc, files)
    ast.parse(text)
    assert text.count("    @overload\n    async def poll") == text.count("    @overload\n    async def read") == 2


def test_graph_of_a_poll():
    bundle = package("verdict")
    plan = loads(base64.b64decode(bundle["blobs"][bundle["manifest"]["plan"]["sha256"]]))
    assert "poll sandbox_job every 30s" in graph.mermaid(graph.model(plan))


def test_cli_shows_when_a_poll_asks_again(cli_sdk, send):  # noqa: F811
    job = {
        "job_id": "a" * 64, "at": {"step_id": "report", "path": [], "attempt": 4}, "state": "ready",
        "reason": "not_ready", "revision": "4", "next_check_ms": 1_800_000_060_000,
    }
    settled = {**job, "job_id": "b" * 64, "reason": "outcome_unknown"}
    send.return_value = 200, canonical({"items": [job, settled]})
    shown = CliRunner().invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", "c" * 64])
    assert shown.exit_code == 0, shown.output
    assert shown.output.count("report  2027-01-15 08:01:00 UTC (check 4)") == 1
