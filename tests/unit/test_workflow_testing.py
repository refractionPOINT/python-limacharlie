"""The local test loop: pytest plugin, fakes and the stdio callback protocol.

The tool side here is tests/unit/workflow_standin.py, a small interpreter that
speaks the real tool's callback protocol. Activities run in this process.
"""

import base64
import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from limacharlie.workflow import Toolchain, toolchain
from limacharlie.workflow.contract import CATALOG, canonical, loads, sha256, validate
from limacharlie.workflow.testing import Fakes, Fault, UnfakedCall, WorkflowTestError, project, write_case
from limacharlie.workflow.testing.plugin import suite_case, suite_refs
from tests.unit.test_workflow_project import BUNDLE, fake_python, manifest_doc

STANDIN = Path(__file__).with_name("workflow_standin.py")
KEY = "ws1"
MANUAL = {"kind": "manual", "key": "m1"}


def lit(v):
    return {"literal": v}


def ref(name, ptr=""):
    return {"ref": name, "pointer": ptr}


def obj(**fields):
    args = []
    for k, v in fields.items():
        args.extend([lit(k), v])
    return {"op": "object", "args": args}


def arr(*items):
    return {"op": "array", "args": list(items)}


SCORE_PLAN = {
    "version": 2,
    "entry": "batch",
    "returns": ref("score"),
    "nodes": [
        {"id": "batch", "use": "collect", "timeout_seconds": 60,
         "with": {"max_items": lit(256), "release": lit(True)}, "next": {"next": "flags"}},
        {"id": "flags", "use": "table_read", "timeout_seconds": 10,
         "with": {"keys": arr(obj(table=lit("runtime_config"), key=lit("flags")))}, "next": {"next": "host"}},
        {"id": "host", "use": "read", "timeout_seconds": 10,
         "with": {"alias": lit("sensor"), "args": obj(sid=ref("input", "/sid"))}, "next": {"next": "score"}},
        {"id": "score", "use": "python", "activity": "score", "timeout_seconds": 30,
         "retry": {"max_attempts": 3, "backoff_s": 2, "on": ["lost", "exception"]},
         "with": {"input": obj(first=ref("input"), more=ref("batch"), flags=ref("flags"), host=ref("host"))},
         "next": {"next": "save"}},
        {"id": "save", "use": "table_write", "timeout_seconds": 10,
         "with": {"ops": arr(obj(table=lit("entity_scores"), key=ref("trigger", "/key"), op=lit("put"),
                                 value=obj(score=ref("score", "/score")), if_absent=lit(True)))},
         "next": {"next": "stored"}},
        {"id": "stored", "use": "branch", "with": {"condition": ref("save", "/ok")},
         "next": {"then": "fresh", "else": "existed"}},
        {"id": "fresh", "use": "value", "with": {"value": lit(True)}},
        {"id": "existed", "use": "value", "with": {"value": lit(False)}},
    ],
}

SCORE_PY = '''
CALLS = []


def score(ctx, inputs):
    CALLS.append(inputs)
    flags = inputs["flags"][0].get("value", {})
    if flags.get("explode"):
        raise RuntimeError("boom from the activity")
    if flags.get("flaky") and len(CALLS) < 2:
        raise ConnectionError("vendor API flaked")
    owner = ctx.read("owners", {"host": inputs["host"]["hostname"]}, key="owner")
    return {"score": 1 + len(inputs["more"]), "shadow": bool(flags.get("shadow_scoring")), "owner": owner}
'''


def package_with(plan):
    bundle = copy.deepcopy(BUNDLE)
    m = bundle["manifest"]
    raw = canonical(plan)
    digest = sha256(raw)
    bundle["blobs"][digest] = base64.b64encode(raw).decode()
    m["plan"] = {"sha256": digest, "size": len(raw), "media_type": "application/json"}
    m["activities"] = {
        "score": {
            "entry": "scoring:score", "code": m["plan"], "inputs": "schemas/event.json",
            "outputs": "schemas/event.json", "reads": ["owners"], "timeout_seconds": 30, "class": "small",
        }
    }
    m["capabilities"]["reads"] = {
        "sensor": {"operation": "sensor.get@1", "binding": "lc", "projection": ["/hostname"], "max_calls": 1},
        "owners": {"operation": "entity.resolve@1", "binding": "lc", "projection": ["/owner"], "max_calls": 1},
    }
    validate("Bundle", bundle)
    return bundle


@pytest.fixture
def standin(tmp_path, monkeypatch):
    """Install the stand-in tool exactly like a distributor binary."""
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    exe = tmp_path / "standin"
    response = canonical({"version": 1, "ok": True, "diagnostics": [], "catalog": CATALOG}).decode()
    source = STANDIN.read_text().replace("CATALOG_RESPONSE = None", f"CATALOG_RESPONSE = {response!r}")
    exe.write_text(f"#!{Path(sys.executable).resolve()} -I\n" + source)
    exe.chmod(0o700)
    (tmp_path / "py").mkdir()
    interpreter = fake_python(tmp_path / "py" / "python3.13")
    manifest = tmp_path / "manifest"
    manifest.write_bytes(canonical(manifest_doc(exe)))
    Toolchain.install(exe, manifest, sha256(manifest.read_bytes()), interpreter)
    return Toolchain()


@pytest.fixture
def wf(standin, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    module = f"scoring_{abs(hash(str(tmp_path)))}"
    (root / f"{module}.py").write_text(SCORE_PY)
    bundle = package_with(SCORE_PLAN)
    bundle["manifest"]["activities"]["score"]["entry"] = f"{module}:score"
    yield project(root, package=bundle)
    sys.modules.pop(module, None)


def fakes_for_score(**flags):
    fakes = Fakes()
    fakes.tables.define("runtime_config", {"columns": {"shadow_scoring": "boolean", "explode": "boolean",
                                                       "flaky": "boolean"}, "ttl_seconds": 0, "max_records": 8})
    fakes.tables.define("entity_scores", {"columns": {"score": "number"}, "ttl_seconds": 3600})
    fakes.tables["runtime_config"]["flags"] = flags
    fakes.reads["sensor"] = lambda args: {"hostname": "ws1." + args["sid"]}
    fakes.reads["owners"] = {"owner": "it"}
    return fakes


def test_keyed_delay_collects_events_then_scores(wf):
    fakes = fakes_for_score(shadow_scoring=True)
    fakes.events.at(60_000, {"detect_id": "d2"})
    fakes.events.at(120_000, {"detect_id": "d3"})
    fakes.events.at(2_000_000, {"detect_id": "late"})
    run = wf.run("decide", inputs={"detect_id": "d1", "sid": "s1"},
                 trigger={"kind": "dr", "key": KEY, "delay_seconds": 900}, fakes=fakes)
    assert run.state == "completed", run
    # The run was held 900 s, so both early events coalesced; the late one did not.
    assert run.step("batch").output == [{"detect_id": "d2"}, {"detect_id": "d3"}]
    assert run.step("batch").clock_ms == fakes.clock_ms + 900_000
    assert run.output == {"score": 3, "shadow": True, "owner": {"owner": "it"}}
    assert fakes.tables["entity_scores"][KEY] == {"score": 3}
    assert run.step("stored").branch == "then"
    assert run.intents == []


def test_flush_event_ends_the_delay(wf):
    fakes = fakes_for_score()
    fakes.events.at(30_000, {"detect_id": "crit"}, flush=True)
    run = wf.run(inputs={"detect_id": "d1", "sid": "s1"},
                 trigger={"kind": "dr", "key": KEY, "delay_seconds": 900}, fakes=fakes)
    assert run.step("batch").clock_ms == fakes.clock_ms + 30_000
    assert run.step("batch").output == [{"detect_id": "crit"}]


def test_unkeyed_run_collects_nothing(wf):
    fakes = fakes_for_score()
    fakes.events.at(0, {"detect_id": "ignored"})
    run = wf.run(inputs={"detect_id": "d1", "sid": "s1"}, fakes=fakes)
    assert run.step("batch").output == []


def test_flag_flip_changes_behaviour_without_a_release(wf):
    fakes = fakes_for_score(shadow_scoring=False)
    assert wf.run(inputs={"sid": "a"}, trigger={"kind": "manual", "key": "k1"}, fakes=fakes).output["shadow"] is False
    fakes.tables["runtime_config"]["flags"] = {"shadow_scoring": True}
    assert wf.run(inputs={"sid": "a"}, trigger={"kind": "manual", "key": "k2"}, fakes=fakes).output["shadow"] is True


def test_table_precondition_conflict_takes_the_other_branch(wf):
    fakes = fakes_for_score()
    fakes.tables["entity_scores"][KEY] = {"score": 99}
    run = wf.run(inputs={"sid": "a"}, trigger={"kind": "dr", "key": KEY}, fakes=fakes)
    assert run.step("save").output == {
        "ok": False, "results": [], "conflicts": [{"table": "entity_scores", "key": KEY, "reason": "exists"}]
    }
    assert run.step("stored").branch == "else"
    assert fakes.tables["entity_scores"][KEY] == {"score": 99}


def test_unfaked_read_fails_with_the_step_id(wf):
    fakes = fakes_for_score()
    del fakes.reads["sensor"]
    with pytest.raises(UnfakedCall) as err:
        wf.run(inputs={"sid": "a"}, fakes=fakes)
    assert err.value.step_id == "host" and err.value.kind == "read" and "fakes.reads['sensor']" in str(err.value)


def test_unfaked_read_inside_an_activity_fails_with_the_step_id(wf):
    fakes = fakes_for_score()
    del fakes.reads["owners"]
    with pytest.raises(UnfakedCall) as err:
        wf.run(inputs={"sid": "a"}, fakes=fakes)
    assert err.value.step_id == "score" and err.value.name == "owners"


def test_activity_exception_is_retried_with_on_exception(wf):
    fakes = fakes_for_score(flaky=True)
    run = wf.run(inputs={"sid": "a"}, trigger=MANUAL, fakes=fakes)
    assert run.state == "completed"
    assert run.step("score").attempts == 2
    assert run.step("score", attempt=1).state == "failed"
    # min(60, backoff_s * 2**0) = 2 s on the virtual clock between attempts.
    assert run.step("score", attempt=2).clock_ms - run.step("score", attempt=1).clock_ms == 2000
    assert run.failures and "vendor API flaked" in run.failures[0][1]


def test_activity_exception_fails_the_run_with_its_traceback(wf, capsys):
    run = wf.run(inputs={"sid": "a"}, fakes=fakes_for_score(explode=True))
    assert run.state == "failed"
    assert run.step("score").attempts == 3
    assert "boom from the activity" in repr(run)
    assert "boom from the activity" in capsys.readouterr().err


def test_activities_run_in_process(wf, monkeypatch):
    fakes = fakes_for_score()
    wf.run(inputs={"sid": "a"}, trigger=MANUAL, fakes=fakes)
    module = sys.modules[wf.manifest["activities"]["score"]["entry"].split(":")[0]]
    assert module.CALLS and module.CALLS[-1]["host"] == {"hostname": "ws1.a"}
    monkeypatch.setattr(module, "score", lambda ctx, inputs: {"score": 42})
    assert wf.run(inputs={"sid": "a"}, trigger=MANUAL, fakes=fakes_for_score()).output == {"score": 42}


def test_activity_fake_overrides_real_code(wf):
    fakes = fakes_for_score()
    fakes.activities["score"] = lambda inputs: {"score": len(inputs["more"]) + 100}
    assert wf.run(inputs={"sid": "a"}, trigger=MANUAL, fakes=fakes).output == {"score": 100}


def test_read_fault_fails_the_step(wf):
    fakes = fakes_for_score()

    def broken(args):
        raise Fault("failed", "not_sent")

    fakes.reads["sensor"] = broken
    run = wf.run(inputs={"sid": "a"}, fakes=fakes)
    assert run.state == "failed" and run.step("host").state == "failed"


def test_table_fault_is_injectable(wf):
    fakes = fakes_for_score()
    fakes.table_faults.add("flags")
    run = wf.run(inputs={"sid": "a"}, fakes=fakes)
    assert run.step("flags").state == "failed"


def test_to_case_promotes_the_run_into_a_v3_suite(wf, tmp_path):
    fakes = fakes_for_score(shadow_scoring=True)
    fakes.events.at(1000, {"detect_id": "d2"})
    run = wf.run(inputs={"detect_id": "d1", "sid": "s1"}, trigger={"kind": "dr", "key": KEY}, fakes=fakes)
    promoted = run.to_case("regression/keyed-batch")
    case = promoted["case"]
    assert promoted["suite_id"] == "regression" and case["id"] == "keyed-batch"
    assert case["trigger"] == {"kind": "dr", "key": KEY}
    assert case["tables"]["runtime_config"]["flags"]["value"] == {"shadow_scoring": True}
    kinds = [(o["kind"], o.get("at", {}).get("step_id")) for o in case["observations"]]
    assert ("event", None) in kinds and ("read", "host") in kinds and ("read", "score") in kinds
    assert {"kind": "output", "equals": run.output} in case["expect"]["assertions"]
    suite = tmp_path / "tests.json"
    suite.write_bytes(canonical({"format": "limacharlie.workflow-tests", "version": 3, "suites": [
        {"id": "regression", "name": "r", "cases": [dict(case, id="old")]}]}))
    write_case(suite, run, "regression/keyed-batch")
    write_case(suite, run, "regression/keyed-batch")
    doc = loads(suite.read_bytes())
    assert [c["id"] for c in doc["suites"][0]["cases"]] == ["old", "keyed-batch"]
    with pytest.raises(ValueError):
        run.to_case("no-slash")


def test_signal_fakes_and_timeouts(standin, tmp_path):
    plan = {"version": 2, "entry": "wait", "returns": ref("wait"), "nodes": [
        {"id": "wait", "use": "signal", "timeout_seconds": 600, "with": {"name": lit("go")}}]}
    wf = project(tmp_path, package=package_with(plan))
    fakes = Fakes()
    fakes.signals.at(5000, "go", {"ok": 1})
    run = wf.run(inputs={}, fakes=fakes)
    assert run.output == {"ok": 1} and run.step("wait").clock_ms == fakes.clock_ms + 5000
    assert wf.run(inputs={}, fakes=Fakes()).state == "timed_out"
    late = Fakes()
    late.signals.at(700_000, "go", 1)
    assert wf.run(inputs={}, fakes=late).state == "timed_out"


def test_effects_and_approvals_need_fakes(standin, tmp_path):
    intent = obj(operation=lit("adapter.disable@1"), connection=lit("lc"), target=lit("a1"),
                 args=obj(name=lit("a1")), operation_key=lit("k"))
    plan = {"version": 2, "entry": "propose", "returns": ref("apply"), "nodes": [
        {"id": "propose", "use": "intent", "with": {"operation": lit("adapter.disable@1"), "connection": lit("lc"),
                                                     "target": lit("a1"), "args": obj(name=lit("a1")),
                                                     "operation_key": lit("k")}, "next": {"next": "ok"}},
        {"id": "ok", "use": "approval", "timeout_seconds": 60, "with": {"intent": ref("propose")},
         "next": {"next": "apply"}},
        {"id": "apply", "use": "effect", "timeout_seconds": 10, "with": {"intent": ref("propose")}},
    ]}
    del intent
    wf = project(tmp_path, package=package_with(plan))
    with pytest.raises(UnfakedCall) as err:
        wf.run(inputs={}, fakes=Fakes())
    assert err.value.kind == "approval" and err.value.step_id == "ok"
    fakes = Fakes()
    fakes.approvals["ok"] = "approve"
    with pytest.raises(UnfakedCall) as err:
        wf.run(inputs={}, fakes=fakes)
    assert err.value.kind == "effect" and err.value.name == "adapter.disable@1"
    fakes.effects["adapter.disable@1"] = lambda i: {"disabled": i["target"]}
    run = wf.run(inputs={}, fakes=fakes)
    assert run.output == {"disabled": "a1"} and len(run.intents) == 1 and len(run.effects) == 1
    fakes.approvals["ok"] = False
    assert wf.run(inputs={}, fakes=fakes).state == "denied"
    case = run.to_case("s/c")["case"]
    effect = next(o for o in case["observations"] if o["kind"] == "effect")
    assert {"kind": "intent", "at": effect["at"], "equals": effect["request"]} in case["expect"]["assertions"]


def test_wrong_workflow_name_is_refused(wf):
    with pytest.raises(WorkflowTestError, match="not 'other'"):
        wf.run("other", inputs={}, fakes=fakes_for_score())


def test_embedded_suite_cases_run_through_the_tool(standin, tmp_path):
    wf = project(tmp_path, package=BUNDLE)
    assert suite_refs(wf) == ["decision/then", "decision/else"]
    assert suite_case(wf, "decision/then")["passed"]
    assert suite_case(wf, "decision/else")["state"] == "completed"


def test_tool_crash_and_garbage_are_errors(standin, tmp_path, monkeypatch):
    wf = project(tmp_path, package=package_with(SCORE_PLAN))

    real = toolchain._session

    def crash(executable, python, request, handler, timeout):
        return real(Path("/bin/true"), python, request, handler, timeout)

    monkeypatch.setattr(toolchain, "_session", crash)
    with pytest.raises(WorkflowTestError, match="ended without a result"):
        wf.run(inputs={}, fakes=fakes_for_score())


def test_session_refuses_non_simulation_commands(standin):
    with pytest.raises(ValueError):
        standin.session("build", lambda m: {})


def test_plugin_fixtures_and_suite_items(tmp_path, monkeypatch):
    """Run pytest itself with the plugin on a project, as `workflow test` does."""
    home = tmp_path / "home"
    monkeypatch.setattr(toolchain, "_HOME", home / ".limacharlie.d" / "workflow-tool")
    exe = tmp_path / "standin"
    response = canonical({"version": 1, "ok": True, "diagnostics": [], "catalog": CATALOG}).decode()
    exe.write_text(
        f"#!{Path(sys.executable).resolve()} -I\n"
        + STANDIN.read_text().replace("CATALOG_RESPONSE = None", f"CATALOG_RESPONSE = {response!r}")
    )
    exe.chmod(0o700)
    (tmp_path / "py").mkdir()
    manifest = tmp_path / "manifest"
    manifest.write_bytes(canonical(manifest_doc(exe)))
    Toolchain.install(exe, manifest, sha256(manifest.read_bytes()), fake_python(tmp_path / "py" / "python3.13"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / "bundle.json").write_bytes(canonical(BUNDLE))
    (root / "conftest.py").write_text(
        "import json\n"
        "from limacharlie.workflow.testing import plugin, Project\n\n\n"
        "def pytest_configure(config):\n"
        "    bundle = json.load(open(str(config.rootpath / 'bundle.json')))\n"
        "    config.stash[plugin._PROJECT] = Project(str(config.rootpath), package=bundle)\n"
    )
    (root / "test_flow.py").write_text(
        "def test_fixtures(workflow_project, workflow_fakes):\n"
        "    run = workflow_project.run(inputs={'flag': True}, fakes=workflow_fakes)\n"
        "    assert run.state == 'completed' and run.step('respond').branch == 'then'\n"
    )
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).parents[2]),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "limacharlie.workflow.testing.plugin"]
    done = subprocess.run([*args, "--workflow-suite", str(root)], cwd=root, env=env, capture_output=True, text=True)
    assert done.returncode == 0 and "3 passed" in done.stdout, done.stdout + done.stderr
    done = subprocess.run([*args, str(root)], cwd=root, env=env, capture_output=True, text=True)
    assert done.returncode == 0 and "1 passed" in done.stdout, done.stdout + done.stderr
