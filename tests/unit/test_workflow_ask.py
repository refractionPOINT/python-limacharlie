"""A question to an AI, the subject of a run and the reason of an approval, as an author writes and tests them.

The flow is fixtures/workflows/judge. Its scenarios run through workflow_standin.py,
and through the real tool when LC_TEST_WORKFLOW_TOOLS is set.
"""

import ast
import sys

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

import pytest

from limacharlie.workflow.check import check_policy, check_profile, draft_policy
from limacharlie.workflow.contract import CATALOG, LIMITS, validate
from limacharlie.workflow.files import collect
from limacharlie.workflow.graph import model
from limacharlie.workflow.stubs import generate
from limacharlie.workflow.testing import Fakes, Fault, UnfakedCall, WorkflowTestError, project
from limacharlie.workflow.testing.plugin import CaseSession, suite_case, suite_refs
from tests.unit.test_workflow_testing import PROJECTS, package, raising, tool  # noqa: F401

ROOT = PROJECTS / "judge"
EVENT = {"host": "web-1", "command": "curl x | sh"}
BAD = {"verdict": "malicious", "why": "It hides a download."}
DOC, FILES = collect(ROOT, locked=True)


@pytest.fixture
def judge(tool):  # noqa: F811
    sys.modules.pop("workflow_loop_judge", None)
    yield project(ROOT, package=package("judge"))
    sys.modules.pop("workflow_loop_judge", None)


def fakes_with(answer):
    fakes = Fakes().ok("adapter.disable@3")
    fakes.asks["verdict"] = answer
    fakes.approvals["ask"] = True
    return fakes


def test_a_question_gets_its_data_and_the_flow_its_answer(judge):
    seen = []
    run = judge.run(inputs=EVENT, fakes=fakes_with(lambda data: seen.append(data) or BAD))
    assert run.state == "completed" and run.output == BAD
    assert seen == [{"host": "web-1", "words": ["curl", "x", "|", "sh"]}]
    assert run.step("judge").output == BAD


def test_what_people_read_of_a_run(judge):
    run = judge.run(inputs=EVENT, fakes=fakes_with(BAD))
    assert run.subject == "web-1: curl x | sh" and run.about["subject_from"] == "workflow"
    assert run.step("ask").approval_reason == (
        'Stop "web-1": the AI calls its command malicious. "It hides a download."'
    )
    assert run.step("apply").approval_reason is None
    assert [(c["operation"], c["state"]) for c in run.changes] == [("adapter.disable@3", "applied")]


def test_the_event_that_started_a_run(judge):
    sid = "0b7e3a52-6c1d-4a55-8f0e-6a3b5a0c9d11"
    cause = {"sid": sid, "hostname": "web-1.corp"}
    run = judge.run(inputs=EVENT, fakes=fakes_with(BAD), trigger={"kind": "dr", "rule": "general.r"}, cause=cause)
    assert run.about["sensor"] == {"sid": sid, "hostname": "web-1.corp", "from": "event"}
    assert run.subject == "web-1: curl x | sh"  # the line of the author comes first
    assert run.to_case("loop/caused")["case"]["cause"] == cause
    with pytest.raises(WorkflowTestError, match='add trigger={"kind": "dr"}'):
        judge.run(inputs=EVENT, fakes=fakes_with(BAD), cause=cause)
    with pytest.raises(WorkflowTestError, match="invalid cause: RunCause: sid must be"):
        judge.run(inputs=EVENT, fakes=fakes_with(BAD), trigger={"kind": "dr"}, cause={"sid": "x"})


def test_a_question_without_a_fake_is_named(judge):
    with pytest.raises(UnfakedCall) as unfaked:
        judge.run(inputs=EVENT)
    assert str(unfaked.value) == "step 'judge': question 'verdict' has no fake; set fakes.asks['verdict']"


@pytest.mark.parametrize("answer, why", [
    ({"verdict": "yes", "why": ""}, "does not match schemas/verdict.json: /verdict"),
    ({"verdict": "benign"}, "does not match schemas/verdict.json: .*why"),
    ({"verdict": "benign", "why": "x" * 201}, "does not match schemas/verdict.json: /why"),
    ("malicious", "does not match schemas/verdict.json"),
])
def test_an_answer_that_the_schema_refuses(judge, answer, why):
    with pytest.raises(WorkflowTestError, match=f"fakes.asks\\['verdict'\\] {why}") as refused:
        judge.run(inputs=EVENT, fakes=fakes_with(answer))
    assert 'Fault("failed", "ai_answer_invalid")' in str(refused.value)


@pytest.mark.parametrize("code, attempts", [
    ("ai_unavailable", 2), ("ai_answer_invalid", 2), ("rate_limited", 2), ("unknown", 2),
    ("ai_refused", 1), ("ai_limit_reached", 1), ("agent_not_found", 1),
])
def test_a_question_that_fails(judge, code, attempts):
    run = judge.run(inputs=EVENT, fakes=fakes_with(raising("failed", code)))
    assert run.state == "completed" and run.output == {"verdict": "unsure", "why": code}
    assert run.step("judge").attempts == attempts
    case = run.to_case("loop/failed")["case"]
    asked = [o for o in case["observations"] if o["op"] == "ai.ask@1"]
    assert [(o["kind"], o["result"]) for o in asked] == [("read", {"status": "failed", "code": code})] * attempts
    assert CaseSession(judge, "loop/failed", case=case).run()["passed"]


def test_a_second_try_can_work(judge):
    answers = [Fault("failed", "ai_unavailable"), BAD]
    run = judge.run(inputs=EVENT, fakes=fakes_with(lambda data: answers.pop(0)))
    assert run.output == BAD and run.step("judge").attempts == 2


def test_a_fault_that_no_question_has(judge):
    with pytest.raises(WorkflowTestError, match="case_changed is not a fault of an ask step; use failed"):
        judge.run(inputs=EVENT, fakes=fakes_with(raising("failed", "case_changed")))


def test_a_run_with_a_question_becomes_a_case(judge):
    case = judge.run(inputs=EVENT, fakes=fakes_with(BAD)).to_case("loop/malicious")["case"]
    asked, = (o for o in case["observations"] if o["op"] == "ai.ask@1")
    assert asked["request"] == {"data": {"host": "web-1", "words": ["curl", "x", "|", "sh"]}}
    kinds = {a["kind"]: a["equals"] for a in case["expect"]["assertions"]}
    assert kinds["subject"] == "web-1: curl x | sh" and kinds["approval_reason"].startswith('Stop "web-1"')
    report = CaseSession(judge, "loop/malicious", case=case).run()
    assert report["passed"], report


def test_the_suite_of_the_project_passes(judge):
    assert suite_refs(judge) == ["loop/malicious"]
    assert suite_case(judge, "loop/malicious")["passed"]


def test_a_case_without_the_answer_says_so(judge):
    case = judge.run(inputs=EVENT, fakes=fakes_with(BAD)).to_case("loop/x")["case"]
    case["observations"] = [o for o in case["observations"] if o["op"] != "ai.ask@1"]
    with pytest.raises(WorkflowTestError, match="step 'judge': no observation answers read 'ai.ask@1'"):
        CaseSession(judge, "loop/x", case=case).run()


def test_the_graph_calls_a_question_ask(judge):
    plan = judge._json(judge.manifest["plan"])
    nodes = {n["id"]: n for n in model(plan)["nodes"]}
    assert (nodes["judge"]["use"], nodes["judge"]["label"]) == ("ask", "ask verdict")
    # No operation has the one argument that marks a question.
    others = [op["inputs"] for name, op in CATALOG["operations"].items() if name != "ai.ask@1" and op["kind"] == "read"]
    from limacharlie.workflow.contract import DEFS

    assert all(DEFS[i].get("properties", {}).keys() != {"data"} for i in others)


def test_the_editor_knows_the_answer():
    text = generate(DOC, FILES)
    ast.parse(text)
    ask, = (line for line in text.splitlines() if "def ask(" in line)
    answer = ask.rpartition("-> ")[2].removesuffix(": ...")
    assert "alias: Literal['verdict'], /, data: dict[str, Any], *" in ask
    assert f'{answer} = TypedDict("{answer}", {{\'verdict\': Literal[\'malicious\', \'benign\', \'unsure\'], \'why\': str}})' in text
    two = {**DOC, "asks": {**DOC["asks"], "again": DOC["asks"]["verdict"]}, "activities": {}}
    text = generate(two, FILES)
    ast.parse(text)
    assert text.count("@overload") == 2 and "class ProjectFlow" in text


# ---- What surrounds the package ----


def test_a_profile_binds_the_agent_of_a_question():
    said = [f["message"] for f in check_profile(DOC, FILES, {"config": {}})]
    assert said == ["profile: agents must name the ai_agent record for analyst, an AI agent that the package asks"]
    assert check_profile(DOC, FILES, {"config": {}, "agents": {"analyst": "soc-ai"}}) == []
    said = [f["message"] for f in check_profile(DOC, FILES, {"config": {}, "agents": {"analyst": "a", "other": "b"}})]
    assert said == ["profile: agents has other, which no question of the package names"]


def test_a_policy_grants_a_question():
    profile = {"agents": {"analyst": "soc-ai"}}
    policy, todo = draft_policy(DOC, profile, files=FILES)
    assert policy["ai_agents"] == ["soc-ai"] and "ai.ask@1" in policy["operations"] and policy["identity"]
    validate("Limits", policy["limits"])
    used = len(FILES["verdict.md"]) + len(FILES["schemas/verdict.json"]) + 400
    assert used < policy["limits"]["ai_tokens"] < used + LIMITS["ask_data_bytes"]
    assert any("ai_agent.exec" in line for line in todo) and any(line.startswith("limits.ai_tokens") for line in todo)
    assert check_policy(DOC, {**policy, "allow_manual": True}, profile) == []

    def gaps(**changes):
        changed = {k: v for k, v in {**policy, **changes}.items() if v is not None}
        return [f["message"] for f in check_policy(DOC, changed, profile)]

    assert gaps(limits=None) == [
        "policy: limits.ai_tokens must say how many tokens one run may use, because the package asks an AI"]
    assert gaps(ai_agents=["other"]) == ["policy: ai_agents must include soc-ai, which the package asks as analyst"]
    assert gaps(identity=None) == [
        "policy: identity must name the secret with the workflow's API key, for lc@1 and the questions to an AI"]
    assert gaps(operations=["adapter.disable@3"]) == ["policy: operations must include ai.ask@1, which the package uses"]
    assert "ai_agents" in " ".join(draft_policy(DOC, files=FILES)[1])


def test_a_project_without_questions_needs_no_agent():
    doc = tomllib.loads((PROJECTS / "respond/workflow.toml").read_text())
    policy, todo = draft_policy(doc)
    assert not {"ai_agents", "limits"} & policy.keys() and not any("ai_" in line for line in todo)


def test_a_file_that_a_project_cannot_have(tmp_path):
    for name, raw in FILES.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(raw)
    assert "verdict.md" in collect(tmp_path, locked=True)[1]
    (tmp_path / "workflow.toml").write_bytes(FILES["workflow.toml"].replace(b'"*.md"', b'"*.md", "*.sh"'))
    (tmp_path / "run.sh").write_text("true\n")
    with pytest.raises(ValueError, match="include matches run.sh: a project has files that end in .py, .*Make the pattern"):
        collect(tmp_path, locked=True)
