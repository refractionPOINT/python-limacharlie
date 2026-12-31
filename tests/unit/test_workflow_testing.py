"""The local test loop: pytest plugin, fakes and the stdio callback protocol.

The flows are the projects in fixtures/workflows (scoring, respond, enrich, its child owner, and layout),
compiled by the real compiler. CI has no native tool, so the tool side is
workflow_standin.py, which speaks the same protocol. With LC_TEST_WORKFLOW_TOOLS
set, every scenario also runs through the real tool.
"""

import copy
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.workflow import Toolchain, WorkflowProject, skills, toolchain
from limacharlie.workflow.check import draft_policy
from limacharlie.workflow.contract import CATALOG, SCHEMA, canonical, loads, sha256, validate
from limacharlie.workflow.dependencies import other_versions
from limacharlie.workflow.diagnostics import render
from limacharlie.workflow.files import collect
from limacharlie.workflow.generation import newest
from limacharlie.workflow.testing import (
    Answered, Fakes, Fault, NotDecidedLocally, UnfakedCall, WorkflowTestError, project, write_case,
)
from limacharlie.workflow.testing import plugin
from limacharlie.workflow.testing.explain import why_failed
from limacharlie.workflow.testing.fakes import _FAULTS
from limacharlie.workflow.testing.plugin import NOT_DECIDED_EXIT, CaseSession, SuiteCase, suite_case, suite_refs
from limacharlie.workflow.testing.run import Run, _projected, _Session, _wrong_request, suite_of
from tests.unit.test_workflow_project import BUNDLE, fake_python, manifest_doc, native_install

STANDIN = Path(__file__).with_name("workflow_standin.py")
PROJECTS = Path(__file__).parent / "fixtures/workflows"
NATIVE = "LC_TEST_WORKFLOW_TOOLS" in os.environ
SID = "0b7e3a52-6c1d-4a55-8f0e-6a3b5a0c9d11"
START = {"id": "d1", "sid": SID}
SENSOR_READ = {
    "architecture": "x64", "found": True, "hostname": "ws1.s1", "isolated": False, "isolation_requested": False,
    "last_seen_ms": 1, "online": True, "platform": "windows", "tags": [], "tags_complete": True,
}
KEYED = {"kind": "dr", "key": "ws1", "delay_seconds": 900}
TARGET = {"name": "a1"}
RECEIPT = {"changed": True, "enabled": False, "name": "a1"}
HOST = {"approximate": False, "confidence": "authoritative", "entity_id": "eh_abc", "kind": "host"}
OWNER = {
    **HOST, "outcome": "matched", "candidates": [{**HOST, "via_type": "hostname"}], "confirmed_count": 1,
    "possible_count": 0, "logons_status": "ok", "observed_at_ms": 1, "freshness": [],
}


def package(name):
    return loads((PROJECTS / f"{name}.json").read_bytes())


def install_standin(tmp_path):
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


@pytest.fixture
def standin(tmp_path, monkeypatch):
    """Install the stand-in tool exactly like a distributor binary."""
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    install_standin(tmp_path)


@pytest.fixture(params=["standin", "native"] if NATIVE else ["standin"])
def tool(request, tmp_path, monkeypatch):
    """The tool side of the loop: the stand-in, and the real tool when one is given."""
    if request.param == "native":
        native_install(tmp_path, monkeypatch)
    else:
        monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
        install_standin(tmp_path)


@pytest.fixture
def scoring(tool):
    sys.modules.pop("workflow_loop_scoring", None)
    yield project(PROJECTS / "scoring", package=package("scoring"))
    sys.modules.pop("workflow_loop_scoring", None)


@pytest.fixture
def respond(tool):
    return project(PROJECTS / "respond", package=package("respond"))


@pytest.fixture
def enrich(tool):
    sys.modules.pop("workflow_loop_enrich", None)
    yield project(PROJECTS / "enrich", package=package("enrich"))
    sys.modules.pop("workflow_loop_enrich", None)


def raising(*fault):
    def fake(_):
        raise Fault(*fault)

    return fake


@pytest.fixture
def owner(tool):
    return project(PROJECTS / "owner", package=package("owner"))


@pytest.fixture
def family(tool, owner):
    """enrich with its real child"""
    yield project(PROJECTS / "enrich", package=package("enrich"), children=[owner])
    sys.modules.pop("workflow_loop_enrich", None)


def scoring_fakes(mode=None):
    fakes = Fakes()
    fakes.tables.define("runtime_config", {"columns": {"mode": "string"}, "ttl_seconds": 0, "max_records": 8})
    fakes.tables.define("entity_scores", {"columns": {"score": "number"}, "ttl_seconds": 3600})
    if mode:
        fakes.tables["runtime_config"]["flags"] = {"mode": mode}
    fakes.reads["sensor"] = lambda args: {**SENSOR_READ, "sid": args["sid"]}
    fakes.reads["owner"] = lambda args: OWNER
    return fakes


def respond_fakes(approval=True, receipt=RECEIPT):
    fakes = Fakes()
    fakes.signals.at(5000, "go", {"note": "isolate"})
    fakes.approvals["ask"] = approval
    fakes.effects["adapter.disable@3"] = receipt
    return fakes


def replayed(wf, run):
    """Promote a run and evaluate it as `workflow test` evaluates the project's own suite."""
    promoted = run.to_case("loop/promoted")
    session = CaseSession(wf, "loop/promoted", case=promoted["case"])
    return session.run()


def test_keyed_delay_collects_events_then_scores(scoring):
    fakes = scoring_fakes("shadow")
    fakes.events.at(60_000, {"id": "d2", "sid": SID})
    fakes.events.at(120_000, {"id": "d3", "sid": SID})
    fakes.events.at(2_000_000, {"id": "late", "sid": SID})
    run = scoring.run("scoring", inputs=START, trigger=KEYED, fakes=fakes)
    assert run.state == "completed", run
    # The run was held 900 s, so both early events coalesced; the late one did not.
    assert [e["id"] for e in run.step("batch").output] == ["d2", "d3"]
    assert run.step("batch").clock_ms == fakes.clock_ms + 900_000
    assert run.output == {"mode": "shadow", "owner": "eh_abc", "score": 3}
    assert run.step("host").output == {"hostname": "ws1.s1"}
    assert fakes.tables["entity_scores"][SID] == {"score": 3}
    assert run.step("stored").branch == "then"
    assert run.intents == [] and run.logs[0]["fields"] == {"mode": "shadow"}
    assert replayed(scoring, run)["passed"]


def test_a_step_that_did_not_run(scoring):
    run = scoring.run(inputs=START, fakes=scoring_fakes())
    assert run.ran("fresh") and not run.ran("existed")
    with pytest.raises(KeyError, match="'existed' did not run"):
        run.step("existed")
    # A misspelled ID must not pass as a step that did not run.
    for ask in (run.ran, run.step):
        with pytest.raises(KeyError, match="the flow has no step 'exsited'"):
            ask("exsited")
        with pytest.raises(KeyError, match="the flow has no step 'fresh' at"):
            ask("fresh", path=[{"scope": "each", "key": "a"}])
    assert run.ran("fresh", path=[])
    for path in ([{"key": "a"}], ({"scope": "each", "key": "a"},), (), {}, ""):
        with pytest.raises(ValueError, match="path is a list such as"):
            run.ran("fresh", path=path)
    fakes = scoring_fakes()
    fakes.activities["score"] = raising("failed", "user_error")
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.state == "failed" and run.ran("score") and not run.ran("save")


def test_flush_event_ends_the_delay(scoring):
    fakes = scoring_fakes()
    fakes.events.at(30_000, {"id": "crit", "sid": SID}, flush=True)
    run = scoring.run(inputs=START, trigger=KEYED, fakes=fakes)
    assert run.step("batch").clock_ms == fakes.clock_ms + 30_000
    assert [e["id"] for e in run.step("batch").output] == ["crit"]


def test_unkeyed_run_collects_nothing(scoring):
    fakes = scoring_fakes()
    fakes.events.at(0, {"id": "ignored", "sid": SID})
    assert scoring.run(inputs=START, fakes=fakes).step("batch").output == []


def test_flag_flip_changes_behaviour_without_a_release(scoring):
    fakes = scoring_fakes()
    assert scoring.run(inputs=START, fakes=fakes).output["mode"] == "live"
    fakes.tables["runtime_config"]["flags"] = {"mode": "shadow"}
    assert scoring.run(inputs=START, fakes=fakes).output["mode"] == "shadow"


def test_table_precondition_conflict_takes_the_other_branch(scoring):
    fakes = scoring_fakes()
    fakes.tables["entity_scores"][SID] = {"score": 99}
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.step("save").output == {
        "ok": False, "results": [], "conflicts": [{"table": "entity_scores", "key": SID, "reason": "exists"}]
    }
    assert run.step("stored").branch == "else"
    assert fakes.tables["entity_scores"][SID] == {"score": 99}
    assert replayed(scoring, run)["passed"]


@pytest.mark.parametrize("trigger, held_ms", [
    ({"delay_seconds": 900}, 900_000),
    ({"start_at_ms": 900_000}, 900_000),  # relative to fakes.clock_ms, see below
    ({"start_at_ms": -900_000}, 0),
    ({"delay_seconds": 900, "flush": True}, 0),
    ({"start_at_ms": 900_000, "flush": True}, 0),
    ({"flush": False, "delay_seconds": 0}, 0),
])
def test_a_start_is_held_as_the_service_holds_it(scoring, trigger, held_ms):
    fakes = scoring_fakes()
    trigger = {"kind": "dr", "key": "ws1", **trigger}
    if "start_at_ms" in trigger:
        trigger["start_at_ms"] += fakes.clock_ms
    run = scoring.run(inputs=START, trigger=trigger, fakes=fakes)
    assert run.step("flags").clock_ms == fakes.clock_ms + held_ms


@pytest.mark.parametrize("trigger, why", [
    ({"kind": "manual", "rule": "r1"}, "trigger.rule is the D&R rule"),
    ({"kind": "manual", "late_ms": 5}, "trigger.late_ms is how late"),
    ({"kind": "schedule", "rule": "r1"}, "trigger.rule is the D&R rule"),
    ({"kind": "dr", "late_ms": -1}, "invalid trigger"),
    ({"kind": "dr", "late_ms": True}, "invalid trigger"),
    ({"kind": "dr", "delay": 5}, r"unknown trigger fields \['delay'\]"),
    ({"kind": "sideways"}, "invalid trigger"),
    ({"kind": "dr", "delay_seconds": 604_801}, "from 0 to 604800"),
    ({"kind": "dr", "delay_seconds": -1}, "from 0 to 604800"),
    ({"kind": "dr", "delay_seconds": "90"}, "from 0 to 604800"),
    ({"kind": "dr", "delay_seconds": 1, "start_at_ms": 1}, "not both"),
    ({"kind": "dr", "start_at_ms": 1 << 52}, "at most 7 days"),
    ({"kind": "dr", "flush": 1}, "true or false"),
])
def test_a_trigger_the_service_refuses_is_refused(scoring, trigger, why):
    with pytest.raises(WorkflowTestError, match=why):
        scoring.run(inputs=START, trigger=trigger, fakes=scoring_fakes())


def test_undeclared_table_is_refused(scoring):
    fakes = scoring_fakes()
    fakes.tables["other"]["k"] = {"a": 1}
    with pytest.raises(WorkflowTestError, match=r"\['other'\] are not declared"):
        scoring.run(inputs=START, fakes=fakes)


@pytest.mark.parametrize("alias,step_id", [("sensor", "host"), ("owner", "score")])
def test_unfaked_read_fails_with_the_step_id(scoring, alias, step_id):
    fakes = scoring_fakes()
    del fakes.reads[alias]
    with pytest.raises(UnfakedCall) as err:
        scoring.run(inputs=START, fakes=fakes)
    assert (err.value.step_id, err.value.kind) == (step_id, "read")
    assert f"fakes.reads['{alias}']" in str(err.value)


def test_a_fake_must_be_the_whole_result(scoring):
    for alias, step_id in (("sensor", "host"), ("owner", "score")):
        fakes = scoring_fakes()
        fakes.reads[alias] = {"hostname": "ws1"}
        with pytest.raises(WorkflowTestError, match=f"step '{step_id}': fakes.reads"):
            scoring.run(inputs=START, fakes=fakes)


def test_activity_exception_is_retried_with_on_exception(scoring):
    run = scoring.run(inputs=START, fakes=scoring_fakes("flaky"))
    assert run.state == "completed"
    assert run.step("score").attempts == 2
    assert run.step("score", attempt=1).state == "failed"
    # min(60, backoff_s * 2**0) = 2 s on the virtual clock between attempts.
    assert run.step("score", attempt=2).clock_ms - run.step("score", attempt=1).clock_ms == 2000
    assert "boom from the activity" in run.failures[0][1]
    # The retry reused the first attempt's read.
    assert sum(c["call"] == "read" and c.get("key") == "owner" for c in run.calls) == 1
    assert replayed(scoring, run)["passed"]


def test_activity_exception_fails_the_run_with_its_traceback(scoring, capsys):
    run = scoring.run(inputs=START, fakes=scoring_fakes("explode"))
    assert run.state == "failed" and run.step("score").reason == "user_error"
    assert run.step("score").attempts == 3
    assert "boom from the activity" in repr(run)
    assert "boom from the activity" in capsys.readouterr().err
    assert replayed(scoring, run)["passed"]


def test_a_case_does_not_hide_a_failure_of_the_code(scoring, monkeypatch):
    run = scoring.run(inputs=START, fakes=scoring_fakes("explode"))
    case = run.to_case("loop/promoted")["case"]
    # The code runs in the build, with the one read that it made. Its failure is not given.
    assert [o["kind"] for o in case["observations"]] == ["read", "read"]
    assert [o.get("key") for o in case["observations"]] == [None, "owner"]
    assert CaseSession(scoring, "loop/promoted", case=case).run()["passed"]
    with scoring.importable():
        import workflow_loop_scoring
    repaired = {"mode": "explode", "owner": "", "score": 1}
    monkeypatch.setattr(workflow_loop_scoring, "score", lambda ctx, inputs: repaired)
    report = CaseSession(scoring, "loop/promoted", case=case).run()
    assert not report["passed"] and report["state"] == "completed"


def test_a_case_keeps_the_failure_that_a_fake_made(scoring):
    fakes = scoring_fakes()
    fakes.reads["owner"] = raising("denied", "denied")
    for kind in ("read", "activity"):
        run = scoring.run(inputs=START, fakes=fakes)
        faults = [o for o in run.to_case("loop/promoted")["case"]["observations"] if o["kind"] == "fault"]
        assert run.state == "failed" and {(f["op"], f["result"]["code"]) for f in faults} == {("python", "user_error")}
        assert replayed(scoring, run)["passed"]
        fakes = scoring_fakes()
        fakes.activities["score"] = raising("failed", "user_error")


def test_a_case_checks_the_records_that_the_run_wrote(scoring):
    run = scoring.run(inputs=START, fakes=scoring_fakes())
    case = run.to_case("loop/promoted")["case"]
    tables = [a for a in case["expect"]["assertions"] if a["kind"] == "table"]
    assert tables == [{"kind": "table", "pointer": f"/entity_scores/{SID}", "equals": {"score": 1}}]
    assert replayed(scoring, run)["passed"]
    tables[0]["equals"]["score"] = 2
    assert CaseSession(scoring, "loop/promoted", case=case).run()["issues"] == ["assertion_table"]
    # What another run saved is not a result of this one.
    fakes = scoring_fakes()
    fakes.tables["entity_scores"][SID] = {"score": 9}
    case = scoring.run(inputs=START, fakes=fakes).to_case("loop/promoted")["case"]
    assert not [a for a in case["expect"]["assertions"] if a["kind"] == "table"]


def test_a_refused_value_names_its_field_and_schema(scoring, respond):
    with pytest.raises(WorkflowTestError, match=r"(?s)(inputs|event\.json).*sid"):
        scoring.run(inputs={"id": "d1"}, fakes=scoring_fakes())
    with pytest.raises(WorkflowTestError, match=r"(?s)config.*/nothing"):
        respond.run(inputs=TARGET, config={"nothing": 1}, fakes=respond_fakes())


def _locks(root, **versions):
    """A project that locks these packages"""
    root.mkdir()
    (root / "workflow.toml").touch()
    (root / "pylock.toml").write_text("\n".join(
        f'[[packages]]\nname = "{name}"\nversion = "{version}"\nwheels = [{{name = "x.whl", hashes = {{sha256 = "{"0" * 64}"}}}}]'
        for name, version in versions.items()
    ))
    return root


def test_a_test_runs_with_the_packages_of_the_lock_only(tool, tmp_path):
    here = importlib.metadata.version("pytest")
    root = tmp_path / "scoring"
    shutil.copytree(PROJECTS / "scoring", root)
    _locks(tmp_path / "other", pytest="1.0", **{"not-here": "3.1"})
    shutil.copy(tmp_path / "other/pylock.toml", root)
    wf = project(root, package=package("scoring"))
    for _ in range(2):
        with pytest.raises(WorkflowTestError) as refused:
            wf.run(inputs=START, fakes=scoring_fakes())
        assert f"other versions than the lock: pytest {here} (the lock has 1.0)." in str(refused.value)
        assert "limacharlie workflow test gets what the lock has" in str(refused.value)


def test_which_packages_a_test_may_run_with(tmp_path):
    here = importlib.metadata.version("pytest")
    good = _locks(tmp_path / "good", pytest=here, **{"not-here": "3.1"})
    old, new = _locks(tmp_path / "old", **{"not-here": "3.0"}), _locks(tmp_path / "new", pytest="1.0")
    # A package that is not here fails at its import, or nothing in this test needs it.
    assert other_versions([good, good, tmp_path]) is None
    assert f"{good} locks not-here 3.1 and {old} locks not-here 3.0" in other_versions([good, old])
    assert "or fake the child in this test" in other_versions([good, old])
    said = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", "test", "--project", str(new)])
    assert said.exit_code != 0 and "python -m pip install pytest==1.0" in said.stderr


def test_a_run_without_enough_time_says_how_to_give_it_more(scoring):
    with pytest.raises(WorkflowTestError, match=r"timed out.*run\(\.\.\., timeout=SECONDS\), at most 3600"):
        scoring.run(inputs=START, fakes=scoring_fakes(), timeout=0.001)


@pytest.mark.parametrize("write", [
    lambda path: path.write_text("x"),
    lambda path: open(path, "a"),
    lambda path: os.open(path, os.O_RDWR),
    lambda path: tempfile.NamedTemporaryFile(dir=path.parent),
], ids=["create", "append", "update", "library"])
def test_an_activity_cannot_write_files(scoring, monkeypatch, tmp_path, write):
    """As in the sandbox, only its own code: the fakes that answer it and the test still can"""
    kept, answered = tmp_path / "kept.txt", tmp_path / "answered.txt"
    kept.write_text("old")

    def score(ctx, inputs):
        ctx.read("owner", {"type": "hostname", "value": inputs["hostname"]}, key="owner")
        assert kept.read_text() == "old"
        write(kept)

    def owner(args):
        answered.write_text("new")
        return OWNER

    scoring.run(inputs=START, fakes=scoring_fakes())
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", score)
    fakes = scoring_fakes()
    fakes.reads["owner"] = owner
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.state == "failed" and run.step("score").reason == "user_error"
    why = run.failures[0][1]
    assert "PermissionError: [Errno 1] Operation not permitted" in why
    assert "An activity cannot write files, also not in /tmp" in why and str(tmp_path) in why
    assert kept.read_text() == "old" and answered.read_text() == "new"
    assert sorted(p.name for p in tmp_path.glob("*.txt")) == ["answered.txt", "kept.txt"]
    kept.write_text("the test writes")


def _through_a_library():
    # As requests and boto3: an error of their own, with the real one behind it.
    try:
        urllib.request.urlopen("http://service.example.test/")
    except OSError as exc:
        raise RuntimeError("could not reach the service") from exc


@pytest.mark.parametrize("call, said, hint", [
    (lambda: socket.create_connection(("192.0.2.1", 443)), "Temporary failure in name resolution", "no network"),
    (lambda: socket.gethostbyname("service.example.test"), "Temporary failure in name resolution", "no network"),
    (lambda: socket.socket(), "PermissionError: [Errno 1] Operation not permitted", "no network"),
    (_through_a_library, "could not reach the service", "no network"),
    (lambda: threading.Thread(target=print).start(), "can't start new thread", "one thread"),
    (lambda: subprocess.run([sys.executable, "-V"]), "Operation not permitted", "one thread"),
    (lambda: os.system("true"), "Operation not permitted", "one thread"),
], ids=["connect", "name", "socket", "library", "thread", "program", "shell"])
def test_an_activity_reaches_nothing_outside(scoring, monkeypatch, call, said, hint):
    """As in the sandbox, only its own code: the fakes that answer it and the test still can"""
    def score(ctx, inputs):
        ctx.read("owner", {"type": "hostname", "value": inputs["hostname"]}, key="owner")
        call()

    def owner(args):
        socket.socket().close()
        return OWNER

    scoring.run(inputs=START, fakes=scoring_fakes())
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", score)
    fakes = scoring_fakes()
    fakes.reads["owner"] = owner
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.state == "failed" and run.step("score").reason == "user_error"
    why = run.failures[0][1]
    assert said in why
    assert ("use http.get@1, http.query@1 or http.send@1 with a connection" in why) == (hint == "no network")
    assert ("cannot start another one or another program" in why) == (hint == "one thread")
    socket.socket().close()


def test_a_refused_connection_that_the_code_expects_is_not_why_it_failed(scoring, monkeypatch):
    def score(ctx, inputs):
        # A library looks at its import whether there is IPv6.
        with pytest.raises(OSError):
            socket.socket(socket.AF_INET6)
        raise ValueError("no score")

    scoring.run(inputs=START, fakes=scoring_fakes())
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", score)
    why = scoring.run(inputs=START, fakes=scoring_fakes()).failures[0][1]
    assert "ValueError: no score" in why and "network" not in why


def test_python_keeps_what_it_compiles_and_an_activity_nothing(scoring, monkeypatch, tmp_path):
    (tmp_path / "late_helper.py").write_text("VALUE = 1\n")
    compiled = Path(importlib.util.cache_from_source(str(tmp_path / "late_helper.py")))

    def score(ctx, inputs):
        assert importlib.import_module("late_helper").VALUE == 1
        assert compiled.exists()
        # The name of such a file is not enough.
        compiled.with_name("other.pyc").write_bytes(b"x")

    scoring.run(inputs=START, fakes=scoring_fakes())
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", score)
    run = scoring.run(inputs=START, fakes=scoring_fakes())
    sys.modules.pop("late_helper")
    assert "An activity cannot write files" in run.failures[0][1] and "other.pyc" in run.failures[0][1]
    assert compiled.exists() and not compiled.with_name("other.pyc").exists()


def test_an_activity_cannot_catch_a_failed_read(scoring):
    fakes = scoring_fakes("swallow")
    assert scoring.run(inputs=START, fakes=fakes).output["mode"] == "swallow"

    def owner(args):
        if args["value"] == "other":
            raise Fault("denied")
        return OWNER

    fakes.reads["owner"] = owner
    run = scoring.run(inputs=START, fakes=fakes)
    # Every retry makes the same refused read again.
    assert run.state == "failed" and run.step("score").reason == "user_error" and run.step("score").attempts == 3
    fakes.reads["owner"] = raising("failed", "not_sent")
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.step("score").reason == "infrastructure"
    assert replayed(scoring, run)["passed"]


def test_activities_run_in_process(scoring, monkeypatch):
    scoring.run(inputs=START, fakes=scoring_fakes())
    module = sys.modules["workflow_loop_scoring"]
    assert module.CALLS[-1]["hostname"] == "ws1.s1"
    monkeypatch.setattr(module, "score", lambda ctx, inputs: {"mode": "patched", "owner": "", "score": 42})
    assert scoring.run(inputs=START, fakes=scoring_fakes()).output["score"] == 42


@pytest.mark.parametrize(
    "read,why",
    [
        (lambda ctx: ctx.read("sensor", {"sid": SID}, key="k"), "list the alias"),
        (lambda ctx: ctx.read("owner", {"type": "hostname", "value": "h"}, key=""), "key is a string"),
        (lambda ctx: ctx.read("owner", {"type": "name", "value": "h"}, key="k"), "arguments are not"),
        (lambda ctx: [ctx.read("owner", {"type": "hostname", "value": v}, key="k") for v in "ab"], "already used"),
        (lambda ctx: [ctx.read("owner", {"type": "hostname", "value": v}, key=v) for v in "abc"], "allows 2 calls"),
    ],
)
def test_ctx_read_rules(scoring, monkeypatch, read, why):
    scoring.run(inputs=START, fakes=scoring_fakes())
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", lambda ctx, inputs: read(ctx))
    with pytest.raises(WorkflowTestError, match=why):
        scoring.run(inputs=START, fakes=scoring_fakes())


def _exits(ctx, inputs):
    raise SystemExit(3)


@pytest.mark.parametrize("score, reason, attempts", [
    (None, "import_error", 1),  # no such function in the module
    (_exits, "user_error", 3),
    (lambda ctx, inputs: {"mode": "x" * 131_072, "owner": "", "score": 1}, "output_too_large", 1),
])
def test_activity_failures_have_the_sandbox_code(scoring, monkeypatch, score, reason, attempts):
    scoring.run(inputs=START, fakes=scoring_fakes())
    module = sys.modules["workflow_loop_scoring"]
    if score is None:
        monkeypatch.delattr(module, "score")
    else:
        monkeypatch.setattr(module, "score", score)
    run = scoring.run(inputs=START, fakes=scoring_fakes())
    assert (run.state, run.step("score").reason, run.step("score").attempts) == ("failed", reason, attempts)
    assert run.failures


def test_a_faked_activity_output_has_the_size_limit_of_a_real_one(scoring):
    fakes = scoring_fakes()
    fakes.activities["score"] = lambda inputs: {"mode": "x" * 131_072, "owner": "", "score": 1}
    with pytest.raises(WorkflowTestError, match=r"step 'score': fakes.activities\['score'\] is 13\d+ bytes, over"):
        scoring.run(inputs=START, fakes=fakes)


def test_activity_output_is_read_as_the_sandbox_reads_it(scoring, monkeypatch):
    scoring.run(inputs=START, fakes=scoring_fakes())
    output = OrderedDict(mode="m", owner="", score=1)
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", lambda ctx, inputs: output)
    assert scoring.run(inputs=START, fakes=scoring_fakes()).output["mode"] == "m"
    fakes = scoring_fakes()
    fakes.activities["score"] = lambda inputs: output
    assert scoring.run(inputs=START, fakes=fakes).output["mode"] == "m"
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    for bad in ({"score": float("nan")}, {"score": 2**60}, {"mode": "\ud800"}, {"mode": deep}):
        for fake in ({**output, **bad}, lambda inputs: {**output, **bad}):
            fakes.activities["score"] = fake
            with pytest.raises(WorkflowTestError, match=r"step 'score': fakes.activities\['score'\] is not JSON"):
                scoring.run(inputs=START, fakes=fakes)


@pytest.mark.parametrize("alias", ["sensor", "owner"])
def test_a_faked_read_is_json(scoring, alias):
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    for fake in (deep, lambda args: deep):
        fakes = scoring_fakes()
        fakes.reads[alias] = fake
        with pytest.raises(WorkflowTestError, match=rf"step '\w+': fakes.reads\['{alias}'\] is not JSON"):
            scoring.run(inputs=START, fakes=fakes)


@pytest.mark.parametrize("end", [pytest.fail, pytest.skip, pytest.xfail, pytest.exit])
def test_an_activity_can_end_the_test(scoring, monkeypatch, end):
    """pytest.fail() in a patched activity, or a test timeout, is not an activity failure."""
    scoring.run(inputs=START, fakes=scoring_fakes())
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", lambda ctx, inputs: end("from the test"))
    with pytest.raises(BaseException, match="from the test") as caught:
        scoring.run(inputs=START, fakes=scoring_fakes())
    assert isinstance(caught.value, end.Exception)


@pytest.mark.parametrize("output, why", [
    ({"mode": "m", "owner": ""}, "/score is missing"),
    ({"mode": "m", "owner": "", "score": 1.5}, "/score is not of type integer"),
    ({"mode": "m", "owner": "", "score": 1, "extra": 1}, "/extra is not a declared property"),
    (None, "the value is not of type object"),
])
def test_activity_output_must_match_its_schema(scoring, monkeypatch, output, why):
    scoring.run(inputs=START, fakes=scoring_fakes())
    fakes = scoring_fakes()
    fakes.activities["score"] = lambda inputs: output
    with pytest.raises(WorkflowTestError, match=f"step 'score': fakes.activities.*schemas/result.json: {why}"):
        scoring.run(inputs=START, fakes=fakes)
    monkeypatch.setattr(sys.modules["workflow_loop_scoring"], "score", lambda ctx, inputs: output)
    with pytest.raises(WorkflowTestError, match=f"output of activity 'score' does not match .*{why}"):
        scoring.run(inputs=START, fakes=scoring_fakes())


def test_activity_fake_overrides_real_code(scoring):
    fakes = scoring_fakes()
    fakes.activities["score"] = lambda inputs: {"mode": "faked", "owner": "", "score": len(inputs["batch"]) + 100}
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.output["score"] == 100
    # The build runs the real code: such a run proves nothing there.
    with pytest.raises(ValueError, match="the build runs the real code"):
        run.to_case("loop/faked")


@pytest.mark.parametrize("code,attempts", [("infrastructure", 3), ("lease_expired", 3), ("oom", 1), ("timeout", 1)])
def test_activity_faults(scoring, code, attempts):
    fakes = scoring_fakes()
    fakes.activities["score"] = raising("failed", code)
    run = scoring.run(inputs=START, fakes=fakes)
    assert (run.state, run.step("score").reason, run.step("score").attempts) == ("failed", code, attempts)
    assert replayed(scoring, run)["passed"]


@pytest.mark.parametrize(
    "fault,state", [(("failed", "not_sent"), "failed"), (("denied",), "blocked"), (("timed_out",), "timed_out")]
)
def test_read_faults_end_the_run(scoring, fault, state):
    fakes = scoring_fakes()
    fakes.reads["sensor"] = raising(*fault)
    run = scoring.run(inputs=START, fakes=fakes)
    assert (run.state, run.step("host").state) == (state, state)
    assert replayed(scoring, run)["passed"]


@pytest.mark.parametrize("kind,status,code", [
    (kind, status, code) for kind in ("read", "effect", "approval", "table")
    for status, codes in _FAULTS[kind].items() for code in codes
])
def test_the_reason_of_a_faulted_step_is_what_the_skill_says(scoring, respond, kind, status, code):
    """That code, but authorization_revoked for a denied read or effect."""
    if kind in ("read", "table"):
        wf, inputs, fakes, step_id = scoring, START, scoring_fakes(), "host"
        if kind == "read":
            fakes.reads["sensor"] = raising(status, code)
        else:
            step_id = "save"
            fakes.table_faults[step_id] = Fault(status, code)
    else:
        wf, inputs, step_id = respond, TARGET, "apply" if kind == "effect" else "ask"
        fakes = respond_fakes(**{"receipt" if kind == "effect" else "approval": raising(status, code)})
    if kind == "effect" and status == "timed_out":
        code = "outcome_unknown"
    elif kind != "approval" and status == "denied":
        code = "authorization_revoked"
    run = wf.run(inputs=inputs, fakes=fakes)
    assert run.step(step_id).reason == code
    assert replayed(wf, run)["passed"]


@pytest.mark.parametrize("step_id", ["flags", "save"])
@pytest.mark.parametrize("fault,state", [(("failed", "reference_invalid"), "failed"), (("denied",), "blocked")])
def test_table_faults_are_injectable(scoring, step_id, fault, state):
    fakes = scoring_fakes()
    fakes.table_faults[step_id] = Fault(*fault)
    run = scoring.run(inputs=START, fakes=fakes)
    assert (run.state, run.step(step_id).state) == (state, state)
    assert replayed(scoring, run)["passed"]


def test_a_fault_the_step_cannot_have_is_refused(scoring, respond):
    fakes = scoring_fakes()
    fakes.table_faults["save"] = Fault("timed_out")
    with pytest.raises(WorkflowTestError, match="step 'save': timed_out is not a fault of a table step"):
        scoring.run(inputs=START, fakes=fakes)
    with pytest.raises(WorkflowTestError, match="step 'ask': failed is not a fault of an approval step"):
        respond.run(inputs=TARGET, fakes=respond_fakes(approval=raising("failed")))


def test_a_fake_can_change_a_record_as_another_run_would(scoring):
    fakes = scoring_fakes()
    sensor = fakes.reads["sensor"]

    def meanwhile(args):
        fakes.tables["entity_scores"][SID] = {"score": 9}
        return sensor(args)

    fakes.reads["sensor"] = meanwhile
    run = scoring.run(inputs=START, fakes=fakes)
    assert run.state == "completed" and run.step("stored").branch == "else"
    assert fakes.tables["entity_scores"][SID] == {"score": 9}


def test_signal_fakes_and_timeouts(respond):
    fakes = respond_fakes()
    run = respond.run(inputs=TARGET, fakes=fakes)
    assert run.output == {"changed": True, "note": "isolate"}
    assert run.step("wait").clock_ms == fakes.clock_ms + 5000
    unanswered = respond.run(inputs=TARGET, fakes=Fakes())
    assert unanswered.state == "timed_out" and unanswered.step("wait").clock_ms == fakes.clock_ms + 600_000
    late = Fakes()
    late.signals.at(700_000, "go", {"note": "late"})
    assert respond.run(inputs=TARGET, fakes=late).state == "timed_out"
    assert replayed(respond, unanswered)["passed"]


def test_a_signal_after_the_deadline_answers_the_next_wait():
    wait = {"timeout_seconds": 60, "use": "signal"}
    steps = {"first": [{**wait, "scope": ["ask"]}], "second": [{**wait, "scope": []}]}
    fakes = Fakes()
    fakes.signals.at(90_000, "go", {"note": "late"})
    session = _Session(SimpleNamespace(steps=steps), fakes, fakes.clock_ms)

    def wait_at(step, offset_ms, scopes=()):
        path = [{"scope": s, "key": "a"} for s in scopes]
        at = {"step_id": step, "path": path, "attempt": 1}
        return session({"call": "signal", "at": at, "now_ms": fakes.clock_ms + offset_ms, "name": "go"})

    assert wait_at("first", 0, ["ask"])["fault"]["status"] == "timed_out"
    assert wait_at("second", 60_000) == {"result": {"note": "late"}, "offset_ms": 90_000}


def test_a_signal_before_its_wait_is_kept():
    fakes = Fakes()
    fakes.signals.at(5000, "go", {"n": 1}).at(20_000, "go", {"n": 3}).at(10_000, "go", {"n": 2})
    fakes.signals["go"] = {"n": 0}
    node = {"use": "signal", "timeout_seconds": 60, "with": {"name": {"literal": "go"}}}
    session = _Session(SimpleNamespace(steps={"wait": [node]}, children={}), fakes, fakes.clock_ms)

    def wait_at(offset_ms):
        at = {"step_id": "wait", "path": [], "attempt": 1}
        return session({"call": "signal", "at": at, "now_ms": fakes.clock_ms + offset_ms, "name": "go"})

    # The run kept the one that came at 5000 ms. The one without a time comes when a wait opens.
    assert wait_at(9000) == {"result": {"n": 1}, "offset_ms": 5000}
    assert wait_at(9000) == {"result": {"n": 0}}
    assert wait_at(9000) == {"result": {"n": 2}, "offset_ms": 10_000}
    assert wait_at(20_001) == {"result": {"n": 3}, "offset_ms": 20_000}
    assert wait_at(20_001)["fault"]["status"] == "timed_out"


def test_a_signal_that_is_set_again_replaces_the_first():
    # A test changes the answer of its fixture. Two would make it pass on the wrong one.
    signals = Fakes().signals
    signals["go"] = {"n": 1}
    signals["go"] = {"n": 2}
    signals.at(500, "go", {"n": 3})
    assert signals.take("go", 0, 1000) == (None, {"n": 2})
    assert signals.take("go", 0, 1000) == (500, {"n": 3})
    assert signals.take("go", 0, 1000) is None
    signals["go"] = {"n": 1}
    del signals["go"]
    assert signals.take("go", 0, 1000) is None
    with pytest.raises(KeyError):
        del signals["go"]


def test_a_case_names_the_run_that_the_flow_reads(layout, enrich):
    run = layout.run(inputs=TARGET)
    assert run.output == {"site": 7, "run": run.run_id} and run.run_id == sha256(b"local/run")
    case = run.to_case("loop/promoted")["case"]
    assert case["run"] == {"run_id": run.run_id, "org": "00000000-0000-0000-0000-000000000000"}
    assert {"kind": "output", "equals": run.output} in case["expect"]["assertions"]
    assert replayed(layout, run)["passed"]
    # A case that does not name its run has an ID of its own.
    del case["run"]
    report = CaseSession(layout, "loop/promoted", case=case).run()
    assert report["output"]["run"] == sha256(b"loop/promoted") and report["issues"] == ["assertion_output"]
    # Each further run with the same fakes is another one, as in the region, and so is its case.
    fakes = Fakes()
    with pytest.raises(WorkflowTestError, match="/nothing"):  # One that was refused does not count.
        layout.run(inputs=TARGET, config={"nothing": 1}, fakes=fakes)
    ids = [layout.run(inputs=TARGET, fakes=fakes) for _ in range(3)]
    assert len({r.run_id for r in ids}) == 3 and ids[0].run_id == run.run_id
    assert all(r.output["run"] == r.run_id and replayed(layout, r)["passed"] for r in ids)
    # A flow that does not read them needs no name.
    fakes = Fakes()
    fakes.children["host-owner"] = {"owner": "x"}
    assert "run" not in enrich.run(inputs=TARGET, fakes=fakes).to_case("loop/promoted")["case"]


def test_a_run_builds_with_its_own_case(tool, monkeypatch):
    """The JSON suite may be out of date while the flow is rewritten: only its own cases need it"""
    built, asked = package("respond"), []

    def build(self, out=None, *, suite=None):
        asked.append(suite)
        return {"ok": True, "diagnostics": [], "package": built}

    monkeypatch.setattr(WorkflowProject, "build", build)
    here = project(PROJECTS / "respond")
    for _ in range(2):
        assert here.run(inputs=TARGET, fakes=respond_fakes()).state == "completed"
    (suite,) = asked
    (case,) = suite["suites"][0]["cases"]
    assert (suite["suites"][0]["id"], case["id"], case["inputs"]) == ("local", "run", TARGET)
    # The saved suite's cases, and what is published, still take the saved one.
    assert suite_refs(here) and here.package == built
    assert asked == [suite, None]
    # A project that is compiled already runs as it is.
    asked.clear()
    here = project(PROJECTS / "respond")
    assert here.build() and here.run(inputs=TARGET, fakes=respond_fakes()).state == "completed"
    assert asked == [None]


def test_a_run_that_does_not_fit_the_flow_is_not_a_compile_error(tool, monkeypatch):
    span = {"path": "tests/workflow.json", "file_sha256": "0" * 64, "start_byte": 0, "end_byte": 1}
    wrong = {"code": "invalid_suite", "severity": "error", "message": "the inputs do not fit event.json", "span": span,
             "pointer": "/suites/0/cases/0/inputs"}
    diagnostics = [wrong]
    monkeypatch.setattr(
        WorkflowProject, "build", lambda self, out=None, *, suite=None: {"ok": False, "diagnostics": diagnostics}
    )
    with pytest.raises(WorkflowTestError, match="the run does not fit the workflow:") as refused:
        project(PROJECTS / "respond").run(inputs={}, fakes=respond_fakes())
    assert "the inputs do not fit event.json" in str(refused.value) and "workflow.json" not in str(refused.value)
    diagnostics = [wrong, {"code": "invalid_plan", "severity": "error", "message": "no"}]
    with pytest.raises(WorkflowTestError, match="workflow does not compile:"):
        project(PROJECTS / "respond").run(inputs={}, fakes=respond_fakes())


@pytest.mark.parametrize("code, response, kind, operation", [
    ("http_refused", {"status": 409}, "effect", "http.send@1"), ("unknown", {"status": 500}, "read", "http.get@1"),
])
def test_a_fault_has_one_answer(code, response, kind, operation):
    assert Fault("failed", code, response=response).result(kind, operation)["value"] == response
    with pytest.raises(ValueError, match="use response or merged_into, not both"):
        Fault("failed", code, response=response, merged_into=9).result(kind, operation)


@pytest.mark.parametrize("more", [{"response": {"status": 500}}, {"merged_into": 9}])
def test_a_child_workflow_answers_with_no_value(more):
    assert Fault("failed").result("child") == {"status": "failed"}
    with pytest.raises(ValueError, match="no response and no merged_into"):
        Fault("failed", **more).result("child")


def test_a_refused_effect_names_the_case_it_was_merged_into():
    refused = Fault("failed", "case_merged", merged_into=9)
    result = {"status": "failed", "code": "case_merged", "value": {"merged_into": 9}}
    assert refused.result("effect", "cases.update@2") == result
    validate("Result", result)
    assert Fault("failed", "case_merged").result("effect", "cases.update@2") == {"status": "failed", "code": "case_merged"}
    for fault in (Fault("failed", "conflict", merged_into=9), Fault("denied", merged_into=9)):
        with pytest.raises(ValueError, match="only an effect that fails with case_merged has merged_into"):
            fault.result("effect", "cases.update@2")
    for number in (0, -1, True, 1.0, "9", 1 << 53):
        with pytest.raises(ValueError, match="merged_into is the number of a case"):
            Fault("failed", "case_merged", merged_into=number).result("effect", "cases.update@2")


def test_a_merged_case_goes_through_a_run_and_its_case(respond):
    message = {
        "call": "effect", "at": {"step_id": "apply", "path": [], "attempt": 1}, "now_ms": Fakes().clock_ms,
        "alias": "cases", "op": "cases.update@2", "request": {"operation": "cases.update@2"},
    }
    fakes = Fakes()
    fakes.effects["cases.update@2"] = Mock(side_effect=Fault("failed", "case_merged", merged_into=9))
    session = _Session(respond, fakes, fakes.clock_ms)
    fault = {"status": "failed", "code": "case_merged", "value": {"merged_into": 9}}
    assert session(message) == {"fault": fault}
    (observed,) = Run._observed(SimpleNamespace(_start_ms=fakes.clock_ms, _refused={}), session.calls[0], set())
    assert observed["result"] == fault
    base = CaseSession(respond, "loop/approved").case
    replay = CaseSession(respond, "loop/approved", case={**base, "observations": [observed]})
    assert replay(message) == {"fault": fault, "offset_ms": 0}


def test_a_case_changes_records_while_the_run_goes_on(scoring):
    base = CaseSession(scoring, "loop/batch").case
    start = base["clock_ms"]
    changes = [
        {"kind": "table_change", "offset_ms": 2000, "op": "scores", "key": "a"},
        {"kind": "table_change", "offset_ms": 1000, "op": "scores", "key": "a", "value": {"value": {"score": 2}}},
        {"kind": "table_change", "offset_ms": 1000, "op": "scores", "key": "b",
         "value": {"value": {"score": 3}, "expires_at_ms": start + 1500}},
        {"kind": "table_change", "offset_ms": 9000, "op": "scores", "key": "late", "value": {"value": {"score": 9}}},
    ]
    tables = {"scores": {"a": {"value": {"score": 1}}}}
    session = CaseSession(scoring, "loop/batch", case={**base, "tables": tables, "observations": changes})
    at = {"step_id": "read", "path": [], "attempt": 1}

    def scores(offset_ms):
        keys = [{"table": "scores", "key": key} for key in ("a", "b", "late")]
        reply = session({"call": "table_read", "at": at, "now_ms": start + offset_ms, "keys": keys})
        return [row.get("value", {}).get("score") for row in reply["result"]]

    assert scores(999) == [1, None, None]
    assert scores(1000) == [2, 3, None]
    assert scores(1500) == [2, None, None]
    assert scores(2000) == [None, None, None]
    assert session.used == {0, 1, 2}


def test_a_record_does_not_change_after_the_run_ended(scoring):
    base = CaseSession(scoring, "loop/batch").case
    late = {"kind": "table_change", "offset_ms": 2_000_000, "op": "entity_scores", "key": "s9",
            "value": {"value": {"score": 9}}}
    observations = [*base["observations"], late]
    with pytest.raises(
        WorkflowTestError, match="the change of 'entity_scores' key 's9' at offset_ms 2000000 comes after the run ended"
    ):
        CaseSession(scoring, "loop/batch", case={**base, "observations": observations}).run()


@pytest.mark.parametrize("name", ["targets", "mode", "Limits"])
def test_a_config_field_that_no_profile_can_hold_is_named(respond, name):
    with pytest.raises(WorkflowTestError, match=f"config field '{name}' has the name of a policy setting"):
        respond.run(inputs=TARGET, config={name: 1}, fakes=respond_fakes())


@pytest.mark.parametrize("config,why", [({"api_key": "x"}, "credential"), ({"a": {"b": None}}, "null")])
def test_a_config_value_that_no_profile_can_hold_is_refused(respond, config, why):
    with pytest.raises(WorkflowTestError, match=why):
        respond.run(inputs=TARGET, config=config, fakes=respond_fakes())


@pytest.mark.parametrize("queue", [lambda s, v: s.__setitem__("go", v), lambda s, v: s.at(5, "go", v)])
def test_a_faked_signal_is_json(respond, queue):
    fakes = respond_fakes()
    fakes.signals = type(fakes.signals)()
    queue(fakes.signals, {"note": {1, 2}})
    with pytest.raises(WorkflowTestError, match=r"step 'wait': fakes.signals\['go'\] is not JSON"):
        respond.run(inputs=TARGET, fakes=fakes)


def test_a_child_is_faked_by_alias(enrich):
    fakes = Fakes()
    asked = []
    fakes.children["host-owner"] = lambda inputs: asked.append(inputs) or {"owner": "it"}
    run = enrich.run(inputs=TARGET, trigger={"kind": "dr", "rule": "r1"}, fakes=fakes)
    assert run.state == "completed" and run.output == {"owner": "team-it", "rule": "r1"}
    assert asked == [TARGET]
    assert replayed(enrich, run)["passed"]
    case = run.to_case("loop/promoted")["case"]
    assert case["trigger"] == {"kind": "dr", "rule": "r1"}
    assert [(o["kind"], o["op"], o["request"]) for o in case["observations"]] == [("subflow", "host-owner", TARGET)]


def test_a_path_into_a_child_that_did_not_run_here(enrich):
    fakes = Fakes()
    fakes.children["host-owner"] = {"owner": "it"}
    run = enrich.run(inputs=TARGET, fakes=fakes)
    path = [{"scope": "lookup", "key": "host-owner"}]
    for ask in (run.ran, run.step):
        with pytest.raises(KeyError, match="the child 'host-owner' of step 'lookup' did not run here: it is faked"):
            ask("own", path=path)
        with pytest.raises(KeyError, match="step 'lookup' calls the child 'host-owner', not 'owner'"):
            ask("own", path=[{"scope": "lookup", "key": "owner"}])


@pytest.mark.parametrize("status,state,reason", [
    ("failed", "failed", "child_outcome"),
    ("denied", "blocked", "denied"),
    ("timed_out", "timed_out", "child_timeout"),
    ("unknown", "needs_resolution", "child_needs_resolution"),
])
def test_a_child_that_does_not_complete(enrich, status, state, reason):
    fakes = Fakes()
    fakes.children["host-owner"] = raising(status)
    run = enrich.run(inputs=TARGET, fakes=fakes)
    assert run.state == state and run.step("lookup").reason == reason
    assert replayed(enrich, run)["passed"]


def test_an_optional_field_of_a_whole_value_stays_absent(enrich):
    for child, owner in (({"owner": "it"}, "team-it"), ({"owner": "it", "site": "b2"}, "team-it-b2")):
        fakes = Fakes()
        fakes.children["host-owner"] = child
        run = enrich.run(inputs=TARGET, fakes=fakes)
        assert run.state == "completed" and run.output["owner"] == owner and run.detail == ""
        assert [c["input"] for c in run.calls if c["call"] == "activity"] == [child]
        assert replayed(enrich, run)["passed"]


def test_a_missing_required_field_is_named(enrich, monkeypatch):
    fakes = Fakes()
    fakes.children["host-owner"] = {"site": "b2"}
    run = enrich.run(inputs=TARGET, fakes=fakes)
    assert run.state == "failed" and not [c for c in run.calls if c["call"] == "activity"]
    assert run.detail == "Step `label`: `/owner` of `lookup` is missing." and run.detail in repr(run)
    with pytest.raises(KeyError, match="step 'label' did not run. Step `label`: `/owner`"):
        run.step("label")
    # `workflow test` says it for a case of the suite too.
    case = copy.deepcopy(CaseSession(enrich, "loop/faked").case)
    case["observations"][0]["result"]["value"] = {}
    report = CaseSession(enrich, "loop/faked", case=case).run()
    monkeypatch.setattr(plugin, "_project", lambda config: enrich)
    monkeypatch.setattr(plugin, "suite_case", lambda project, ref: report)
    with pytest.raises(WorkflowTestError, match="loop/faked failed: .*\nStep `label`: `/owner` of `lookup` is missing."):
        SuiteCase.runtest(SimpleNamespace(config=None, ref="loop/faked"))


@pytest.fixture
def layout(tool):
    sys.modules.pop("steps.workflow_loop_layout", None)
    yield project(PROJECTS / "layout", package=package("layout"))
    sys.modules.pop("steps.workflow_loop_layout", None)


def test_schemas_may_be_anywhere_in_the_project(layout):
    """The compiler takes a schema from any path that include matches: so does a local run."""
    outputs = {alias: a["outputs"] for alias, a in layout.manifest["activities"].items()}
    assert outputs == {"owner": "owner.json", "site": "models/out/site.json"}
    run = layout.run(inputs={"name": "a1"})
    assert run.state == "completed" and run.output == {"site": 7, "run": run.run_id}, run
    assert CaseSession(layout, "loop/runs").run()["passed"]
    # The schema found there is really applied.
    for alias, path in outputs.items():
        fakes = Fakes()
        fakes.activities[alias] = {"other": 1}
        with pytest.raises(WorkflowTestError, match=f"does not match {path}: "):
            layout.run(inputs={"name": "a1"}, fakes=fakes)


def test_an_unfaked_child_names_its_fake(enrich):
    with pytest.raises(UnfakedCall, match=r"step 'lookup': child 'host-owner' has no fake; set fakes.children\['host-owner'\]"):
        enrich.run(inputs=TARGET)
    fakes = Fakes()
    fakes.children["host-owner"] = raising("failed", "user_error")
    with pytest.raises(WorkflowTestError, match="is not a fault of a child step; use failed; timed_out; denied; unknown"):
        enrich.run(inputs=TARGET, fakes=fakes)
    fakes.children["host-owner"] = {"owner": "x" * CATALOG["limits"]["result_bytes"]}
    with pytest.raises(WorkflowTestError, match=r"fakes.children\['host-owner'\] is \d+ bytes, over the limit of 65536"):
        enrich.run(inputs=TARGET, fakes=fakes)


def test_a_suite_case_that_needs_the_real_child_is_not_decided(enrich):
    assert suite_refs(enrich) == ["loop/faked", "loop/child-fails", "loop/real-child"]
    for ref in ("loop/faked", "loop/child-fails"):
        assert suite_case(enrich, ref)["passed"], ref
        assert CaseSession(enrich, ref).run()["passed"], ref
    with pytest.raises(NotDecidedLocally, match="not_decided_locally"):
        suite_case(enrich, "loop/real-child")
    with pytest.raises(NotDecidedLocally, match="not_decided_locally"):
        CaseSession(enrich, "loop/real-child").run()


IN_CHILD = [{"scope": "lookup", "key": "host-owner"}]


def family_fakes():
    fakes = Fakes()
    fakes.signals.at(1000, "go", {"team": "it"})
    fakes.reads["entity"] = lambda args: OWNER
    return fakes


def test_a_suite_case_runs_the_real_child(family, enrich):
    """Its activity has the alias, step ID and module name of the parent's: each project runs its own."""
    for ref in suite_refs(family):
        report = suite_case(family, ref)
        assert report["passed"], report
    steps = [(s["at"]["path"], s["at"]["step_id"]) for s in report["steps"]]
    assert (IN_CHILD, "label") in steps and ([], "label") in steps
    # The parent alone still says that it cannot decide.
    with pytest.raises(NotDecidedLocally):
        suite_case(enrich, "loop/real-child")


def test_a_run_with_the_real_child(family):
    fakes = family_fakes()
    run = family.run(inputs=TARGET, fakes=fakes)
    assert run.state == "completed" and run.output == {"owner": "team-it-eh_abc", "rule": ""}, run
    assert run.step("lookup").output == {"owner": "it", "site": "eh_abc"}
    assert run.step("label", path=IN_CHILD).output == {"owner": "it", "site": "eh_abc"}
    assert run.step("label", path=[]).output == {"owner": "team-it-eh_abc"}
    assert run.ran("go") and run.ran("keep", path=IN_CHILD)
    with pytest.raises(KeyError, match="the flow has no step 'keep' at"):
        run.ran("keep", path=[])
    assert fakes.store.live(fakes.now_ms)["owners"]["a1"]["value"] == {"owner": "it"}
    # The case of this run has the answers for the steps of the child, and no fake for the call.
    case = run.to_case("loop/promoted")["case"]
    assert [(o["kind"], o["at"]["path"]) for o in case["observations"]] == [("signal", IN_CHILD), ("read", IN_CHILD)]
    assert CaseSession(family, "loop/promoted", case=case).run()["passed"]


def test_a_fake_wins_over_the_real_child(family):
    fakes = Fakes()
    fakes.children["host-owner"] = {"owner": "ops"}
    run = family.run(inputs=TARGET, fakes=fakes)
    assert run.output["owner"] == "team-ops" and not run.ran("go")


def test_a_fake_that_lacks_fields_names_all_of_them(family):
    fakes = family_fakes()
    fakes.reads["entity"] = lambda args: {k: v for k, v in OWNER.items() if k not in ("outcome", "freshness")}
    with pytest.raises(WorkflowTestError, match=" is required and must be (?s:.*)it lacks (freshness, outcome|outcome, freshness)$"):
        family.run(inputs=TARGET, fakes=fakes)


def test_a_step_of_the_real_child_fails_as_its_own(family):
    fakes = family_fakes()
    fakes.reads["entity"] = lambda args: {**OWNER, "entity_id": 7}
    with pytest.raises(WorkflowTestError, match="fakes.reads\\['entity'\\] is not a"):
        family.run(inputs=TARGET, fakes=fakes)
    fakes = family_fakes()
    fakes.reads["entity"] = raising("denied")
    run = family.run(inputs=TARGET, fakes=fakes)
    assert run.state == "failed" and run.step("lookup").reason == "child_outcome", run
    assert run.step("label", path=IN_CHILD).state == "failed" and not run.ran("label", path=[])


def test_only_the_pinned_child_is_run(family, owner, respond):
    pinned = sha256(canonical(owner.manifest))
    for other in (respond, project(PROJECTS / "layout", package=package("layout"))):
        parent = project(PROJECTS / "enrich", package=package("enrich"), children=[owner, other])
        with pytest.raises(WorkflowTestError, match=f"nothing here pins .enrich pins host-owner = {pinned}"):
            parent.children
    with pytest.raises(WorkflowTestError, match="there are no children"):
        project(PROJECTS / "respond", package=package("respond"), children=[owner]).children


def test_a_child_observation_with_other_inputs_is_refused(enrich):
    case = copy.deepcopy(CaseSession(enrich, "loop/faked").case)
    case["observations"][0]["request"] = {"name": "other"}
    with pytest.raises(WorkflowTestError, match="with other inputs than the `request`"):
        CaseSession(enrich, "loop/faked", case=case).run()
    # The tool refuses it too, before any activity runs.
    response = enrich._tool.run("simulate", package=enrich.package, suite=suite_of("loop", case), case="loop/faked")
    assert [d["code"] for d in response["diagnostics"]] == ["invalid_suite"]
    del case["observations"][0]["request"]
    assert CaseSession(enrich, "loop/faked", case=case).run()["passed"]


def test_effects_and_approvals_need_fakes(respond):
    fakes = respond_fakes()
    del fakes.approvals["ask"]
    with pytest.raises(UnfakedCall) as err:
        respond.run(inputs=TARGET, fakes=fakes)
    assert err.value.kind == "approval" and err.value.step_id == "ask"
    fakes = respond_fakes()
    del fakes.effects["adapter.disable@3"]
    with pytest.raises(UnfakedCall) as err:
        respond.run(inputs=TARGET, fakes=fakes)
    assert err.value.kind == "effect" and err.value.name == "adapter.disable@3"


def test_effects_and_denied_approvals(respond):
    run = respond.run(inputs=TARGET, fakes=respond_fakes("approve", lambda intent: {**RECEIPT, "name": intent["target"]}))
    assert run.state == "completed" and len(run.intents) == len(run.effects) == 1
    case = run.to_case("loop/approved")["case"]
    effect = next(o for o in case["observations"] if o["kind"] == "effect")
    assert {"kind": "intent", "at": effect["at"], "equals": effect["request"]} in case["expect"]["assertions"]
    denied = respond.run(inputs=TARGET, fakes=respond_fakes(approval=False))
    assert denied.state == "blocked" and denied.effects == []
    assert replayed(respond, denied)["passed"]


def test_who_answered_and_who_approved(respond):
    """The flow reads the names that the test gives, and so does the case that a run becomes"""
    fakes = respond_fakes(Answered(True, by=["apikey:soc"]))
    fakes.signals = type(fakes.signals)().at(5000, "go", {"note": "isolate"}, by="user:ana")
    run = respond.run(inputs=TARGET, fakes=fakes)
    assert run.step("wait").output == {"value": {"note": "isolate"}, "answered_by": "user:ana"}
    assert run.step("ask").output["approved_by"] == ["apikey:soc"] and len(run.effects) == 1
    results = {o["kind"]: o["result"] for o in run.to_case("loop/approved")["case"]["observations"]}
    assert results["signal"]["by"] == ["user:ana"] and results["approval"]["by"] == ["apikey:soc"]
    assert replayed(respond, run)["passed"]

    # Without names: the webhook sent the answer, and somebody approved.
    run = respond.run(inputs=TARGET, fakes=respond_fakes())
    assert run.step("wait").output == {"value": {"note": "isolate"}, "answered_by": None}
    assert run.step("ask").output["approved_by"] == ["user:approver-1"]
    results = {o["kind"]: o["result"] for o in run.to_case("loop/approved")["case"]["observations"]}
    assert "by" not in results["signal"] and results["approval"]["by"] == ["user:approver-1"]


@pytest.mark.parametrize("by", ["ana@example.com", "ana","user:", ["user:ana", "bo"]])
def test_only_a_user_or_a_key_answers(by):
    with pytest.raises(ValueError, match="is not a name: use 'user:<user ID>' or 'apikey:<key ID>', never an email address"):
        Answered(True, by=by)


def test_as_many_decide_as_the_step_asks_for(respond):
    for decision, by in ((True, ["user:ana", "user:bo"]), (False, ["user:ana", "user:bo"]), (True, ["user:ana", "user:ana"])):
        with pytest.raises(WorkflowTestError, match=r"step 'ask': .* is decided by user:ana, user:.*, and the approval has a quorum of 1"):
            respond.run(inputs=TARGET, fakes=respond_fakes(Answered(decision, by=by)))
    fakes = respond_fakes()
    fakes.signals = type(fakes.signals)()
    fakes.signals["go"] = Answered({"note": "n"}, by=["user:ana", "user:bo"])
    with pytest.raises(WorkflowTestError, match="step 'wait': .* is sent by user:ana, user:bo. One person or key sends an answer"):
        respond.run(inputs=TARGET, fakes=fakes)
    with pytest.raises(ValueError, match="Answered needs who answered"):
        Answered(True, by=[])


@pytest.mark.parametrize(
    "fault,state",
    [
        (("failed",), "failed"),
        (("failed", "conflict"), "failed"),
        (("denied", "authorization_revoked"), "blocked"),
        (("timed_out",), "needs_resolution"),
        (("unknown",), "needs_resolution"),
    ],
)
def test_effect_faults(respond, fault, state):
    run = respond.run(inputs=TARGET, fakes=respond_fakes(receipt=raising(*fault)))
    assert run.state == state and run.step("apply").state == state
    assert replayed(respond, run)["passed"]


def test_to_case_promotes_the_run_into_a_v3_suite(scoring, tmp_path):
    fakes = scoring_fakes("shadow")
    fakes.events.at(1000, {"id": "d2", "sid": SID})
    run = scoring.run(inputs=START, trigger={"kind": "dr", "key": "ws1"}, fakes=fakes)
    promoted = run.to_case("regression/keyed-batch")
    case = promoted["case"]
    assert promoted["suite_id"] == "regression" and case["id"] == "keyed-batch"
    assert case["trigger"] == {"kind": "dr", "key": "ws1"}
    assert case["tables"]["runtime_config"]["flags"]["value"] == {"mode": "shadow"}
    kinds = [(o["kind"], o.get("at", {}).get("step_id")) for o in case["observations"]]
    assert kinds == [("read", "host"), ("read", "score"), ("event", None)]
    assert {"kind": "output", "equals": run.output} in case["expect"]["assertions"]
    suite = tmp_path / "tests.json"
    suite.write_text(json.dumps({"version": 3, "format": "limacharlie.workflow-tests", "suites": [
        {"id": "regression", "name": "r", "cases": [dict(case, id="old")]}]}))
    suite.chmod(0o640)
    write_case(suite, run, "regression/keyed-batch")
    write_case(suite, run, "regression/keyed-batch")
    doc = loads(suite.read_bytes())
    assert [c["id"] for c in doc["suites"][0]["cases"]] == ["old", "keyed-batch"]
    # People review this file: it stays indented, in its own key order, with its own mode.
    assert suite.read_text().startswith('{\n  "version": 3,\n  "format"')
    assert suite.stat().st_mode & 0o777 == 0o640
    with pytest.raises(ValueError):
        run.to_case("no-slash")


def test_wrong_workflow_name_is_refused(scoring):
    with pytest.raises(WorkflowTestError, match="not 'other'"):
        scoring.run("other", inputs=START, fakes=scoring_fakes())


def test_embedded_suite_cases_run_through_the_tool(tool, tmp_path):
    wf = project(tmp_path, package=BUNDLE)
    assert suite_refs(wf) == ["decision/then", "decision/else"]
    assert suite_case(wf, "decision/then")["passed"]
    assert suite_case(wf, "decision/else")["state"] == "completed"


def test_suite_cases_with_and_without_activities(scoring, respond):
    assert suite_refs(respond) == ["loop/approved", "loop/denied", "loop/unanswered"]
    assert suite_refs(scoring) == ["loop/batch", "loop/exists", "loop/explode"]
    for wf in (scoring, respond):
        for ref in suite_refs(wf):
            assert suite_case(wf, ref)["passed"], ref


def test_suite_case_reports_what_does_not_hold(scoring):
    case = CaseSession(scoring, "loop/batch").case

    def report(**changes):
        return CaseSession(scoring, "loop/batch", case={**copy.deepcopy(case), **changes}).run()

    assert report()["passed"]
    wrong = copy.deepcopy(case["expect"])
    wrong["assertions"][-1]["equals"] = 7
    assert report(expect=wrong)["issues"] == ["assertion_table"]
    unused = {**case["observations"][-1], "key": "never-read"}
    result = report(observations=[*case["observations"], unused])
    assert result["issues"] == ["unused_observation"] and not result["passed"]
    with pytest.raises(WorkflowTestError, match="step 'host': no observation answers read"):
        report(observations=[o for o in case["observations"] if o.get("op") != "sensor.get@2"])


def _why(wf, ref, monkeypatch, **expect):
    """What `workflow test` says of this case with other expectations"""
    case = copy.deepcopy(CaseSession(wf, ref).case)
    case["expect"].update(expect)
    monkeypatch.setattr(plugin, "_project", lambda config: wf)
    monkeypatch.setattr(plugin, "_case", lambda project, name: case)
    monkeypatch.setattr(plugin, "suite_case", lambda project, name: CaseSession(project, name).run())
    with pytest.raises(WorkflowTestError) as failed:
        SuiteCase.runtest(SimpleNamespace(config=None, ref=ref))
    return str(failed.value).splitlines()


def test_a_failed_suite_case_says_what_it_expected_and_what_it_got(scoring, monkeypatch):
    lines = _why(scoring, "loop/batch", monkeypatch, state="failed", assertions=[
        {"kind": "output", "equals": {"mode": "live", "score": -1, "more": [1]}},
        {"kind": "intent_count", "equals": 0},
        {"kind": "table", "pointer": f"/entity_scores/{SID}", "equals": {"score": 7}},
        {"kind": "table", "pointer": "/entity_scores/none", "equals": 7},
    ])
    assert lines == [
        "suite case loop/batch failed: assertion_output, assertion_table, assertion_table",
        '  state of the run: expected "failed", got "completed"',
        "  output /more: expected [1], got nothing",
        '  output /owner: expected nothing, got "eh_abc"',
        "  output /score: expected -1, got 2",
        f"  table /entity_scores/{SID}/score: expected 7, got 2",
        "  table /entity_scores/none: expected 7, got nothing",
    ]


def test_why_a_case_failed():
    at = {"step_id": "send", "path": [{"scope": "each", "key": "a"}], "attempt": 1}
    again = {**at, "attempt": 2}
    steps = [
        {"at": at, "state": "failed", "reason": "unknown", "deadline_ms": 5},
        {"at": again, "state": "completed", "deadline_ms": 5, "output": [{"token": "t0ps3cret", "id": 1}, 2],
         "intent": {"n": 1}, "approval_reason": {"text": "why"}},
    ]
    report = {"state": "completed", "steps": steps, "output": {"text": "y" * 900}, "about": {"subject": "host a"}}

    def why(kind, equals, tables=None, **more):
        case = {"observations": [], "expect": {"state": "completed", "assertions": [{"kind": kind, "equals": equals, **more}]}}
        return why_failed(case, {**report, "issues": [f"assertion_{kind}"]}, tables)

    here = "step 'send' in each[a]"
    assert why("step_state", "completed", at=at) == [f'{here}: state: expected "completed", got "failed"']
    assert why("reason", "timeout", at=at) == [f'{here}: reason: expected "timeout", got "unknown"']
    assert why("branch", "then", at=at) == [f'{here}: branch: expected "then", got ""']
    assert why("handled", "timeout", at=at) == [f'{here}: handled failure: expected "timeout", got null']
    assert why("receipt", 1, at=again) == [f"{here}, attempt 2: receipt: expected 1, got nothing"]
    assert why("collected", 3, at=again) == [f"{here}, attempt 2: number of collected items: expected 3, got 2"]
    assert why("approval_reason", "x", at=again) == [f'{here}, attempt 2: reason of the approval: expected "x", got "why"']
    assert why("attempts", 3) == ["number of attempts: expected 3, got 2"]
    assert why("intent_count", 3) == ["number of intents: expected 3, got 1"]
    assert why("read_count", 3) == ["number of reads: expected 3, got 0"]
    assert why("issue_codes", []) == ['reasons: expected [], got ["unknown"]']
    assert why("subject", "host b") == ['subject: expected "host b", got "host a"']
    assert why("deadline_ms", 5, at={**at, "step_id": "none"})[0].endswith("deadline_ms: expected 5, got nothing")
    # No credential, and no more than a person reads.
    assert why("output", [{"token": "0ther", "id": 1}, 2], at=again) == [
        f'{here}, attempt 2: output /0/token: expected "[redacted]", got "[redacted]"'
    ]
    assert why("output", {"api_key": "0ther", "id": 1}, pointer="/0", at=again) == [
        f'{here}, attempt 2: output /0/api_key: expected "[redacted]", got nothing',
        f'{here}, attempt 2: output /0/token: expected nothing, got "[redacted]"',
    ]
    assert why("output", {"text": "z"})[0].endswith('y... (902 characters)')
    assert len(why("output", {str(i): i for i in range(50)})) == 21

    def unknown(at):
        raise WorkflowTestError("cancels a run")

    assert why("table", 7, unknown, pointer="/t/k") == [
        "table /t/k: expected 7, and only the regional build has the records of this case"
    ]


def test_only_an_attempt_whose_code_runs_is_counted(scoring):
    """A build starts nothing for an attempt that the case ends with a fault, unless the attempt made reads."""
    explode = CaseSession(scoring, "loop/explode")
    faults = [o for o in explode.case["observations"] if o["kind"] == "fault"]
    assert [explode._activity({"at": o["at"]})["fault"] for o in faults] == [o["result"] for o in faults]
    assert len(faults) == 3 and scoring._activities["loop/explode"] == 0
    for ref, count in (("loop/batch", 1), ("loop/explode", 0)):
        assert CaseSession(scoring, ref).run()["passed"] and scoring._activities[ref] == count


def test_a_suite_case_whose_activity_fails(scoring, monkeypatch, capsys):
    """The code runs and fails its step, as in the build. A fault says how the platform ended the attempt."""
    case = CaseSession(scoring, "loop/batch").case
    reads = case["observations"]
    at = {"step_id": "score", "path": [], "attempt": 1}
    fault = {"kind": "fault", "at": at, "offset_ms": 9000, "op": "python", "result": {"status": "failed", "code": "oom"}}

    def explode(ctx, inputs):
        ctx.read("owner", {"type": "hostname", "value": "ws1.s1"}, key="owner")
        raise RuntimeError("boom")

    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(workflow_loop_scoring, "score", explode)

    def ends(observations, reason, attempts):
        last = {**at, "attempt": attempts}
        expect = {"state": "failed", "assertions": [{"kind": "reason", "at": last, "equals": reason}]}
        observations = sorted(observations, key=lambda o: o["offset_ms"])
        report = CaseSession(scoring, "loop/batch", case={**case, "observations": observations, "expect": expect}).run()
        assert report["passed"], report
        return report["clock_ms"] - case["clock_ms"]

    ends(reads, "user_error", 3)
    assert "RuntimeError: boom" in capsys.readouterr().out
    assert ends([*reads, fault], "oom", 1) == 9000
    # Its code ran, for the read that it made.
    assert scoring._activities["loop/batch"] == 1
    # Each attempt asks again for a read that failed, and ends when its answer comes.
    owner = next(o for o in reads if o.get("key") == "owner")
    others = [o for o in reads if o is not owner]
    for status, code, reason in (("denied", "denied", "user_error"), ("failed", "unknown", "infrastructure")):
        lost = [{**owner, "at": {**at, "attempt": n}, "offset_ms": 7000 * n, "result": {"status": status, "code": code}}
                for n in (1, 2, 3)]
        assert ends([*others, *lost], reason, 3) == 21000
    # The attempt ended after its first read: the case has no answer for the second.
    monkeypatch.setattr(workflow_loop_scoring, "score", lambda ctx, inputs: [
        ctx.read("owner", {"type": "hostname", "value": "ws1.s1"}, key=key) for key in ("owner", "again")])
    ends([*reads, fault], "oom", 1)


@pytest.mark.parametrize(
    "call,why",
    [
        (("warn", "m"), "the level is one of debug, info, warning, error, not 'warn'"),
        (("info", "é" * 8193), "the message is a text of at most 16384 bytes"),
        (("info", {"a": 1}), "the message is a text"),
        (("info", "m", {f"f{i}": i for i in range(65)}), "a dict of at most 64 fields"),
        (("info", "m", [1]), "a dict of at most 64 fields"),
        (("info", "m", {"hosts": ["a"]}), "field 'hosts' is a list"),
        (("info", "m", {"a" * 65: 1}), "1 to 64 bytes of visible text"),
        (("info", "m", {"a\nb": 1}), "1 to 64 bytes of visible text"),
        (("info", "m", {"apiKey": "x"}), "field 'apiKey' is named for a secret"),
        (("info", "m", {"at": object()}), "it is not JSON"),
        (("info", "m", {f"f{i}": "x" * 1000 for i in range(40)}), "over 32768 bytes together"),
    ],
)
def test_a_log_call_the_platform_refuses_ends_the_test(scoring, monkeypatch, call, why):
    def score(ctx, inputs):
        try:
            ctx.log(*call)
        except Exception:
            pass  # The platform ends the activity here too.
        return {"mode": "live", "owner": "", "score": 1}

    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(workflow_loop_scoring, "score", score)
    with pytest.raises(WorkflowTestError, match=re.escape(why)):
        scoring.run(inputs=START, fakes=scoring_fakes())


@pytest.mark.parametrize("reads,logs,why", [
    (1, 64, None),
    (0, 66, "ctx.log: an attempt makes at most 65 ctx.read and ctx.log calls together"),
    (2, 64, "ctx.log: an attempt makes at most 65 ctx.read and ctx.log calls together"),
    (16, 49, None),
    (17, 0, "ctx.read: an attempt makes at most 16 ctx.read calls, also of the same key"),
])
def test_an_attempt_makes_as_many_calls_as_the_platform_takes(scoring, monkeypatch, reads, logs, why):
    def score(ctx, inputs):
        for _ in range(reads):
            ctx.read("owner", {"type": "hostname", "value": "ws1.s1"}, key="owner")
        for n in range(logs):
            ctx.log("info", "host", {"n": n})
        return {"mode": "live", "owner": "", "score": 1}

    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(workflow_loop_scoring, "score", score)
    if why is None:
        run = scoring.run(inputs=START, fakes=scoring_fakes())
        assert run.state == "completed" and len(run.logs) == logs
        return
    with pytest.raises(WorkflowTestError, match=re.escape(why)):
        scoring.run(inputs=START, fakes=scoring_fakes())


def test_a_read_key_is_one_request_over_all_attempts(scoring, monkeypatch):
    """Also when the read failed. Asked again as it was, it counts once against max_calls."""
    limit = scoring.manifest["capabilities"]["reads"]["owner"]["max_calls"]
    values, tries = ["ws1.s1"], []

    def score(ctx, inputs):
        tries.append(None)
        for n in range(limit):
            ctx.read("owner", {"type": "hostname", "value": values[min(len(tries), len(values)) - 1]}, key=f"k{n}")
        return {"mode": "live", "owner": "", "score": 1}

    def fakes():
        tries.clear()
        fakes = scoring_fakes()

        def owner(args):
            if len(tries) == 1:
                raise Fault("failed", "not_sent")
            return OWNER

        fakes.reads["owner"] = owner
        return fakes

    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(workflow_loop_scoring, "score", score)
    run = scoring.run(inputs=START, fakes=fakes())
    assert run.state == "completed" and run.step("score").attempts == 2
    values.append("other")
    with pytest.raises(WorkflowTestError, match="key 'k0' was already used for another read of this step"):
        scoring.run(inputs=START, fakes=fakes())


def test_object_id_is_a_reserved_key(scoring, monkeypatch):
    answer = {"mode": "live", "owner": "object_id", "score": 1}
    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(workflow_loop_scoring, "score", lambda ctx, inputs: answer)
    assert scoring.run(inputs=START, fakes=scoring_fakes()).state == "completed"
    answer["found"] = [[{"object_id": None}]]
    with pytest.raises(WorkflowTestError, match="output of activity 'score' has a key named 'object_id'"):
        scoring.run(inputs=START, fakes=scoring_fakes())
    fakes = scoring_fakes()
    fakes.activities["score"] = answer
    with pytest.raises(WorkflowTestError, match=re.escape("fakes.activities['score'] has a key named 'object_id'")):
        scoring.run(inputs=START, fakes=fakes)


@pytest.mark.parametrize("faked", [False, True])
def test_object_id_is_reserved_in_an_input_too(scoring, monkeypatch, faked):
    activity = _Session._activity
    monkeypatch.setattr(
        _Session, "_activity", lambda self, m: activity(self, {**m, "input": {"batch": [{"object_id": "x"}]}})
    )
    fakes = scoring_fakes()
    if faked:
        fakes.activities["score"] = {"mode": "live", "owner": "", "score": 1}
    with pytest.raises(WorkflowTestError, match="input of activity 'score' has a key named 'object_id'"):
        scoring.run(inputs=START, fakes=fakes)


def test_an_attempt_that_is_lost_before_its_read_keeps_the_key(scoring, monkeypatch):
    """The first attempt asked with the key: a later one cannot use it for another request."""
    before = Fault("failed")
    before.asked = False
    monkeypatch.setattr(_Session, "_brokered", Mock(side_effect=[Fault("failed"), before]))
    values = iter("aab")
    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(
        workflow_loop_scoring, "score",
        lambda ctx, inputs: ctx.read("owner", {"type": "hostname", "value": next(values)}, key="k"),
    )
    with pytest.raises(WorkflowTestError, match="already used"):
        scoring.run(inputs=START, fakes=scoring_fakes())


def test_log_keeps_what_the_platform_keeps(scoring, monkeypatch):
    fields = {"author": "a", "auth type": None, "n": 1.5, "ok": True}

    def score(ctx, inputs):
        ctx.log("debug", "x" * 16384, fields)
        ctx.log("error", "")
        return {"mode": "live", "owner": "", "score": 1}

    with scoring.importable():
        import workflow_loop_scoring

    monkeypatch.setattr(workflow_loop_scoring, "score", score)
    run = scoring.run(inputs=START, fakes=scoring_fakes())
    assert run.state == "completed" and [(log["level"], log["fields"]) for log in run.logs] == [("debug", fields), ("error", {})]


def test_tool_crash_and_garbage_are_errors(standin, monkeypatch):
    wf = project(PROJECTS / "scoring", package=package("scoring"))
    real = toolchain._session

    def crash(executable, python, request, handler, timeout):
        return real(Path("/bin/true"), python, request, handler, timeout)

    monkeypatch.setattr(toolchain, "_session", crash)
    with pytest.raises(WorkflowTestError, match="ended without a result"):
        wf.run(inputs=START, fakes=scoring_fakes())


def test_session_deadline_covers_a_tool_that_stops_reading(standin, monkeypatch, tmp_path):
    """The request is larger than a pipe holds, so writing it blocks until the deadline."""
    stuck = tmp_path / "stuck"
    stuck.write_text("#!/bin/sh\nexec sleep 600\n")
    stuck.chmod(0o700)
    request = {"fill": "x" * (1 << 20)}
    with pytest.raises(ValueError, match="timed out"):
        toolchain._session(stuck, sys.executable, request, lambda m: {}, 0.2)


def test_projects_with_the_same_module_names_run_their_own_code(standin, tmp_path):
    start = {"inputs": START}
    seen = []
    for name in ("one", "two", "one"):
        root = tmp_path / name
        if not root.exists():
            shutil.copytree(PROJECTS / "scoring", root)
            module = root / "workflow_loop_scoring.py"
            module.write_text(module.read_text() + f"\nWHO = {name!r}\n")
        project(root, package=package("scoring")).run(fakes=scoring_fakes(), **start)
        seen.append(sys.modules["workflow_loop_scoring"].WHO)
    sys.modules.pop("workflow_loop_scoring", None)
    assert seen == ["one", "two", "one"]


def test_session_refuses_non_simulation_commands(standin):
    with pytest.raises(ValueError):
        Toolchain().session("build", lambda m: {})


def test_plugin_fixtures_and_suite_items(tmp_path, monkeypatch):
    """Run pytest itself with the plugin on a project, as `workflow test` does."""
    home = tmp_path / "home"
    monkeypatch.setattr(toolchain, "_HOME", home / ".limacharlie.d" / "workflow-tool")
    install_standin(tmp_path)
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
    done = subprocess.run([*args, "--workflow-suite", str(root)], cwd=root, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0 and "3 passed" in done.stdout, done.stdout + done.stderr
    done = subprocess.run([*args, str(root)], cwd=root, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0 and "1 passed" in done.stdout, done.stdout + done.stderr


def test_plugin_reports_undecided_cases_apart(tmp_path, monkeypatch):
    """An undecided case is no pass and no failure, and the run is not green."""
    home = tmp_path / "home"
    monkeypatch.setattr(toolchain, "_HOME", home / ".limacharlie.d" / "workflow-tool")
    install_standin(tmp_path)
    root = tmp_path / "proj"
    root.mkdir()
    shutil.copyfile(PROJECTS / "enrich.json", root / "bundle.json")
    (root / "workflow.toml").write_text("")
    shutil.copy(PROJECTS / "enrich/workflow_loop_enrich.py", root)
    (root / "conftest.py").write_text(
        "import json\n"
        "from limacharlie.workflow.testing import plugin, Project\n\n\n"
        "def pytest_configure(config):\n"
        "    bundle = json.load(open(str(config.rootpath / 'bundle.json')))\n"
        "    config.stash[plugin._PROJECT] = Project(str(config.rootpath), package=bundle)\n"
    )
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(__file__).parents[2]),
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    cli = [sys.executable, "-m", "limacharlie", "--output", "json", "workflow", "test", "--project", str(root)]

    def run(*args):
        done = subprocess.run([*cli, *args], env=env, capture_output=True, text=True, timeout=300)
        return done, json.loads(done.stdout)

    done, result = run("--junit", str(tmp_path / "report.xml"))
    assert done.returncode == 4 and not result["ok"] and result["not_decided_locally"], done.stderr
    assert "2 passed" in done.stderr and "1 not decided locally" in done.stderr, done.stderr
    assert " failed" not in done.stderr.splitlines()[-1] and "suite[loop/real-child]" in done.stderr, done.stderr
    assert "not_decided_locally" in (tmp_path / "report.xml").read_text()
    done, result = run("--case", "loop/faked")
    assert done.returncode == 0 and result["ok"], done.stderr
    # A real failure is never hidden behind an undecided case.
    (root / "test_flow.py").write_text("def test_wrong():\n    assert False\n")
    done, result = run()
    assert done.returncode == 4 and result["pytest_exit_code"] == 1 and "not_decided_locally" not in result, done.stderr
    assert "1 failed" in done.stderr and "1 not decided locally" in done.stderr, done.stderr
    # Nor behind -x: the undecided case, first here, does not end the run.
    (root / "conftest.py").write_text((root / "conftest.py").read_text() + (
        "\n\nimport pytest\n\n\n@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_modifyitems(items):\n    items.reverse()\n"
    ))
    done, result = run("--", "-x")
    assert "1 failed, 2 passed, 1 not decided locally" in done.stderr, done.stderr
    assert result["pytest_exit_code"] == 1 and "not_decided_locally" not in result, done.stderr
    # Nor when a plugin fails the session without a failed test, as pytest-cov does.
    (root / "test_flow.py").write_text("def test_right():\n    pass\n")
    done, result = run()
    assert result["pytest_exit_code"] == NOT_DECIDED_EXIT and result["not_decided_locally"], done.stderr
    done, result = run("--", "-p", "no:terminal")
    assert result["pytest_exit_code"] == NOT_DECIDED_EXIT, done.stderr
    conftest = (root / "conftest.py").read_text()
    for hook in ("@pytest.hookimpl(trylast=True)\ndef pytest_sessionfinish(session):\n",
                 "@pytest.hookimpl(hookwrapper=True)\ndef pytest_sessionfinish(session):\n    yield\n"):
        (root / "conftest.py").write_text(conftest + "\n\n" + hook + "    session.exitstatus = 1\n")
        done, result = run()
        assert result["pytest_exit_code"] == 1 and "not_decided_locally" not in result, done.stderr
    (root / "conftest.py").write_text(conftest + (
        "\n\n@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtestloop(session):\n    yield\n    session.testsfailed += 1\n"
    ))
    done, result = run()
    assert result["pytest_exit_code"] == 1 and "not_decided_locally" not in result, done.stderr


def test_the_suite_counts_the_activities_it_starts(tmp_path, monkeypatch):
    """As the regional build: too many fail the run, and more than half give a warning."""
    home = tmp_path / "home"
    monkeypatch.setattr(toolchain, "_HOME", home / ".limacharlie.d" / "workflow-tool")
    install_standin(tmp_path)
    root = tmp_path / "proj"
    shutil.copytree(PROJECTS / "scoring", root, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    shutil.copyfile(PROJECTS / "scoring.json", root / "bundle.json")
    (root / "conftest.py").write_text(
        "import json, os\n"
        "from limacharlie.workflow.testing import plugin, Project\n\n\n"
        "def pytest_configure(config):\n"
        "    plugin.LIMITS = {**plugin.LIMITS, 'suite_activities': int(os.environ['LIMIT'])}\n"
        "    bundle = json.load(open(str(config.rootpath / 'bundle.json')))\n"
        "    config.stash[plugin._PROJECT] = Project(str(config.rootpath), package=bundle)\n"
    )

    def run(limit, *args):
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(__file__).parents[2]),
               "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "LIMIT": str(limit)}
        cli = [sys.executable, "-m", "limacharlie", "--output", "json", "workflow", "test", "--project", str(root)]
        done = subprocess.run([*cli, *args], env=env, capture_output=True, text=True, timeout=300)
        return json.loads(done.stdout), done.stderr

    # Two of the three cases start one activity each.
    result, said = run(1)
    assert not result["ok"] and result["pytest_exit_code"] == 1 and "3 passed" in said, said
    assert "error[budget_exceeded]: The suite starts 2 activities, and a build may start 1." in said, said
    result, said = run(2)
    assert result["ok"] and "warning[budget_exceeded]: The suite starts 2 activities: a build may start 2" in said, said
    result, said = run(4)
    assert result["ok"] and "budget_exceeded" not in said, said
    # One case says nothing of the suite.
    result, said = run(0, "--case", "loop/batch")
    assert result["ok"] and "budget_exceeded" not in said, said


def test_a_fault_takes_every_outcome_that_the_catalog_lists():
    """For each operation: its own refusals and what every read or effect can end with, and nothing else."""
    every = {code for o in CATALOG["operations"].values() for code in o.get("refusals", ())}
    seen = set()
    for name, operation in CATALOG["operations"].items():
        kind, refusals = operation["kind"], set(operation.get("refusals", ()))
        common = set(_FAULTS[kind]["failed"])
        for code in refusals | common:
            assert Fault("failed", code).result(kind, name) == {"status": "failed", "code": code}, name
        for code in every - refusals - common:
            with pytest.raises(ValueError, match="is not a fault of"):
                Fault("failed", code).result(kind, name)
        if kind == "read":
            for code in refusals:
                assert Fault("failed", code).result("activity", name)["code"] == code, name
        seen.add(kind)
    assert seen == {"read", "effect"}


def test_skill_example_is_locked_to_this_sdk():
    """The shipped example must be re-locked whenever a pin of the published toolchain moves."""
    files = skills.skill_files()
    example = "examples/keyed-scoring/"
    lock = json.loads(files[example + "workflow.lock"])
    assert newest().has(lock)
    assert lock["pylock"]["sha256"] == sha256(files[example + "pylock.toml"])
    assert lock["dependency_spec_sha256"] == sha256(files[example + "pyproject.toml"])


if NATIVE:

    @pytest.mark.parametrize("name", ["respond", "scoring", "owner", "enrich", "layout"])
    def test_native_loop_packages_are_current(tmp_path, monkeypatch, name):
        native_install(tmp_path, monkeypatch)
        built = WorkflowProject(PROJECTS / name).build()
        assert built["ok"], built["diagnostics"]
        assert built["package"] == package(name)

    def test_native_run_while_the_suite_is_out_of_date(tmp_path, monkeypatch):
        native_install(tmp_path, monkeypatch)
        root = tmp_path / "respond"
        shutil.copytree(PROJECTS / "respond", root)
        suite = root / "tests/workflow.json"
        saved = suite.read_text()
        for stale in ("", '{"format":"limacharlie.workflow-tests","version":3,"suites":[]}', saved.replace("wait", "gone")):
            suite.write_text(stale)
            here = project(root)
            assert here.run(inputs=TARGET, fakes=respond_fakes()).state == "completed"
            assert here.run(inputs=TARGET, fakes=respond_fakes()).to_case("loop/again")
            with pytest.raises((WorkflowTestError, ValueError), match="does not compile|invalid Workflows JSON|has no case yet"):
                here.build()
        with pytest.raises(WorkflowTestError, match="the run does not fit the workflow:\n.*the inputs do not fit") as refused:
            project(root).run(inputs={}, fakes=respond_fakes())
        assert "workflow.json" not in str(refused.value)

    def test_native_skill_example(tmp_path, monkeypatch):
        """The example the skill ships compiles and its own tests and suite pass."""
        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        native_install(tmp_path, monkeypatch, home=home / ".limacharlie.d" / "workflow-tool")
        root = Path(skills.install(tmp_path)["path"]) / "examples/keyed-scoring"
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(__file__).parents[2]),
               "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p",
             "limacharlie.workflow.testing.plugin", "--workflow-suite", "."],
            cwd=root, env=env, capture_output=True, text=True, timeout=300,
        )
        assert done.returncode == 0 and "9 passed" in done.stdout, done.stdout + done.stderr

    def skill_blocks(kind, after):
        text = skills.skill_files()["reference.md"].decode().partition(after)[2]
        return re.findall(rf"^```{kind}\n(.*?)^```$", text, re.M | re.S)

    def test_native_skill_suite_case(tmp_path, monkeypatch):
        """The suite case that the reference writes by hand passes on the example."""
        native_install(tmp_path, monkeypatch)
        example = project(Path(skills.install(tmp_path)["path"]) / "examples/keyed-scoring")
        example.build()
        case = json.loads(skill_blocks("json", "A case can also be written by hand")[0])
        assert CaseSession(example, "scoring/kept", case=case).run()["passed"]

    def closed(**fields):
        return {"type": "object", "required": list(fields), "properties": fields, "additionalProperties": False}

    TEXT = {"type": "string"}
    HOST = closed(host=TEXT)
    LC = '[connections.lc]\nadapter = "lc@1"\noperations = [{}]\n'
    SENSOR = '[reads.sensor]\noperation = "sensor.get@2"\nbinding = "lc"\nprojection = ["/hostname"]\nmax_calls = 1\n'

    def skill_project(tmp_path, flow, code, inputs, outputs, activities, toml="", head="", case=None):
        """The example of the skill with another flow, for the blocks of the reference."""
        root = Path(skills.install(tmp_path)["path"]) / "examples/keyed-scoring"
        case = case or {"inputs": {"hosts": []}, "observations": [], "expect": {"state": "completed", "assertions": []}}
        text = (root / "workflow.toml").read_text().partition("[tables]")[0]
        entry = re.findall(r"@workflow\nasync def (\w+)", flow)[0]
        text = text.replace('"flow:score"', f'"flow:{entry}"') + head + toml
        files = {"schemas/event.json": inputs, "schemas/result.json": outputs,
                 "tests/workflow.json": suite_of("s", {"id": "c", "name": "c", "config": {}, "clock_ms": 1, "seed": 1, **case})}
        for alias, (function, takes, gives) in activities.items():
            files[f"schemas/{alias}_in.json"], files[f"schemas/{alias}_out.json"] = takes, gives
            text += (f'[activities.{alias}]\nentry = "activities.score:{function}"\ninputs = "schemas/{alias}_in.json"\n'
                     f'outputs = "schemas/{alias}_out.json"\nreads = []\ntimeout_seconds = 30\nclass = "small"\n\n')
        for name, value in files.items():
            (root / name).write_bytes(canonical(value))
        (root / "flow.py").write_text("from limacharlie.workflow import workflow\n\n\n" + flow)
        (root / "activities/score.py").write_text(code)
        (root / "workflow.toml").write_text(text)
        sys.modules.pop("activities.score", None)
        WorkflowProject(root).lock()
        return project(root)

    @pytest.mark.parametrize("answered", [True, False])
    def test_native_skill_signal(tmp_path, monkeypatch, answered):
        """The signal that the reference writes for a suite case answers the wait of its flow, and so does its timeout"""
        native_install(tmp_path, monkeypatch)
        text = skills.skill_files()["reference.md"].decode()
        wait = re.search(r'answer = await w\.signal\(.*?\)', text)[0]
        about = text.partition("- Signal: at its step")[2]
        signal = json.loads(re.search(r'`(\{"kind": "signal".*?\})`', about, re.S)[1])
        reason = signal["result"]["value"]["reason"]
        if not answered:
            signal |= json.loads("{" + re.search(r'`("result": .*?\})`', about.partition("nobody answers")[2])[1] + "}")
            signal["offset_ms"], reason = int(re.search(r"timeout_s=(\d+)", wait)[1]) * 1000, "none"
        flow = (
            "from limacharlie.workflow import NoAnswer\n\n\n@workflow\nasync def main(w, event):\n    try:\n"
            f"        {wait}\n    except NoAnswer:\n        return {{\"reason\": \"none\"}}\n"
            '    return {"reason": answer["value"]["reason"]}\n'
        )
        wf = skill_project(tmp_path, flow, "", closed(host=TEXT), closed(reason=TEXT), {}, case={
            "inputs": {"host": "h"}, "observations": [signal],
            "expect": {"state": "completed", "assertions": [{"kind": "output", "equals": {"reason": reason}}]},
        })
        report = CaseSession(wf, "s/c").run()
        assert report["passed"], report

    @pytest.mark.parametrize("wrong, named", [
        ({"kind": "signal", "offset_ms": 0, "op": "answer", "key": "answer", "value": {"reason": "Known host"}},
         ["has no `at`", "has no `result`", "it belongs in `result.value`"]),
        ({"kind": "signal", "offset_ms": 0, "op": "answer", "key": "answer",
          "at": {"step_id": "wait_human", "path": [], "attempt": 1}, "value": {"reason": "Known host"}},
         ["step `wait_human`", "has no `result`", "it belongs in `result.value`"]),
        ({"kind": "signal", "offset_ms": 0, "op": "answer", "key": "answer",
          "result": {"status": "ok", "value": {"reason": "Known host"}}}, ["has no `at`"]),
        ({"kind": "signal", "offset_ms": 0, "op": "answer", "at": {"step_id": "wait_human", "path": [], "attempt": 1},
          "result": {"status": "ok", "value": {"reason": "Known host"}}}, ["step `wait_human`", "has no `key`"]),
    ])
    def test_native_wrong_signal_gets_the_correct_form(tmp_path, monkeypatch, wrong, named):
        """The tool names the wrong fields and shows the form that passes, and nothing changes its text"""
        native_install(tmp_path, monkeypatch)
        flow = (
            '@workflow\nasync def main(w, event):\n    answer = await w.signal("wait_human", "answer", timeout_s=60)\n'
            '    return {"reason": answer["value"]["reason"]}\n'
        )
        case = {"inputs": {"host": "h"}, "observations": [wrong], "expect": {"state": "completed", "assertions": [
            {"kind": "output", "equals": {"reason": "Known host"}}]}}
        wf = skill_project(tmp_path, flow, "", closed(host=TEXT), closed(reason=TEXT), {}, case=case)
        [found] = wf._project().build()["diagnostics"]
        assert found["code"] == "invalid_suite", found
        assert all(text in found["message"] for text in named), found
        shown = json.loads(re.search(r'\{"kind": "signal".*\}\}', found["hint"])[0].replace("<payload>", '{"reason": "Known host"}')
                           .replace("<id>", "wait_human").replace("<name>", "answer"))
        right = skill_project(tmp_path / "right", flow, "", closed(host=TEXT), closed(reason=TEXT), {},
                              case={**case, "observations": [shown]})
        report = CaseSession(right, "s/c").run()
        assert report["passed"], report

    def test_native_skill_fan_out(tmp_path, monkeypatch):
        """The map of the reference compiles, and its activity and schema take what the map returns."""
        native_install(tmp_path, monkeypatch)
        flow, activity = skill_blocks("python", "## Fan-out and children")[:2]
        results = json.loads(skill_blocks("json", "## Fan-out and children")[0])
        checked = results["properties"]["results"]["items"]["properties"]["value"]
        score = closed(score={"type": "integer"})
        wf = skill_project(
            tmp_path, flow,
            activity + "\n\ndef check(ctx, inputs):\n    return {'host': inputs['host'], 'score': len(inputs['host'])}\n",
            closed(hosts={"type": "array", "items": HOST}), score,
            {"check_host": ("check", HOST, checked), "sum_scores": ("activity", results, score)},
        )
        run = wf.run(inputs={"hosts": [{"host": "ws1"}, {"host": "srv12"}]})
        assert run.state == "completed", run
        assert run.step("each").output == [
            {"state": "completed", "value": {"host": h, "score": len(h)}} for h in ("ws1", "srv12")
        ]
        assert run.output == {"score": 8}
        path = [{"scope": "each", "key": "ws1"}]
        assert run.step("check", path=path).output["score"] == 3 and run.step("check").output["score"] == 5
        assert run.ran("check", path=path) and not run.ran("check", path=[{"scope": "each", "key": "ws2"}])
        twice = wf.run(inputs={"hosts": [{"host": "ws1"}, {"host": "ws1"}]})
        assert twice.state == "failed" and "of item 1 is the key of an earlier item" in twice.detail and not twice.ran("each")
        many = wf.run(inputs={"hosts": [{"host": f"ws{n}"} for n in range(257)]})
        assert many.state == "failed" and "`each`" in many.detail and "257" in many.detail and "256" in many.detail

    @pytest.mark.parametrize("fault", [("failed", "unknown"), ("timed_out",)])
    def test_native_skill_fan_out_that_tolerates_failures(tmp_path, monkeypatch, fault):
        """The settled map of the reference takes a sensor that cannot be read, as its schema says."""
        native_install(tmp_path, monkeypatch)
        text = "that failed has a `reason` and no `value`"
        flow, code = skill_blocks("python", text)[:2]
        report = closed(found={"type": "array", "items": TEXT}, missing={"type": "integer"})
        wf = skill_project(
            tmp_path, flow, code, closed(sensors={"type": "array", "items": closed(sid=TEXT)}), report,
            {"report": ("report", json.loads(skill_blocks("json", text)[0]), report)},
            toml=LC.format('"sensor.get@2"') + SENSOR,
            case={"inputs": {"sensors": []}, "observations": [], "expect": {"state": "completed", "assertions": []}},
        )
        fakes = Fakes()

        def sensor(args):
            if args["sid"] != SID:
                raise Fault(*fault)
            return {**SENSOR_READ, "sid": args["sid"], "hostname": "ws1"}

        fakes.reads["sensor"] = sensor
        run = wf.run(inputs={"sensors": [{"sid": SID}, {"sid": SID.replace("0b", "1b")}]}, fakes=fakes)
        assert run.state == "completed" and run.output == {"found": ["ws1"], "missing": 1}, run
        good, bad = run.step("hosts").output
        assert good == {"state": "completed", "value": {"hostname": "ws1"}}
        assert bad["state"] == fault[0] and bad["reason"] and "value" not in bad

    COPIES = """@workflow
async def tidy(w, event):
    request = w.value("request", {"event_id": "e1", "group_id": event["group"], "reason": "Reported as phishing",
                                  "decided_on": event["read"], "copies": event["copies"]})
    intent = w.intent("move", "mail.quarantine_copies@2", connection="lc", target=event["group"], args=request,
                      operation_key="e1")
    ok = await w.approval("ask", intent, timeout_s=600)
    done = await w.effect("send", intent, approval=ok)
    return {"accepted": done.accepted}
"""

    @pytest.mark.parametrize("read, detail", [
        ({}, None),
        ({"updated_at": "2026-01-01T00:00:00Z"}, "the message changed since the verdict was read"),
        ({"msg_uuid": "33333333-4444-4444-8444-444444444444"}, "is not one of `copies`"),
    ])
    def test_native_copies_are_quarantined_on_the_verdict_that_was_read(tmp_path, monkeypatch, read, detail):
        native_install(tmp_path, monkeypatch)
        message = {"msg_uuid": "44444444-4444-4444-8444-444444444444", "updated_at": "2026-01-02T00:00:00Z"}
        copy = {**message, "mailbox_id": "u1", "mailbox_address": "u1@corp.example", "provider": "m365", "placement": "delivered"}
        inputs = {"group": "ab" * 32, "read": message, "copies": [copy]}
        # The unused activity keeps the shape of the example.
        wf = skill_project(
            tmp_path, COPIES, "def same(ctx, inputs):\n    return inputs\n",
            closed(group=TEXT, read=closed(**dict.fromkeys(message, TEXT)),
                   copies={"type": "array", "items": closed(**dict.fromkeys(copy, TEXT))}),
            closed(accepted={"type": "boolean"}), {},
            toml='effects = ["mail.quarantine_copies@2"]\napprovals = ["ask"]\n\n' + LC.format('"mail.quarantine_copies@2"'),
            case={"inputs": inputs, "observations": [], "expect": {"state": "completed", "assertions": []}},
        )
        fakes, asked = Fakes().ok("mail.quarantine_copies@2"), []
        fakes.approvals["ask"] = lambda *a: asked.append(a) or True
        run = wf.run(inputs={**inputs, "read": {**message, **read}}, fakes=fakes)
        if detail is None:
            assert run.state == "completed" and run.output == {"accepted": True} and len(asked) == 1, run
        else:
            assert run.state == "failed" and detail in run.detail and not asked and not run.effects, run.detail

    SEEDS = """async def draw(w, item):
    out = await w.activity("draw", "draw", item, timeout_s=30, retry={"max_attempts": 2, "backoff_s": 60, "on": ["exception"]})
    return out


@workflow
async def seeds(w, event):
    await w.sleep_until("later", event["at"], timeout_s=600)
    out = await w.map("each", fn=draw, items=event["items"], key_pointer="/id", concurrency=2, mode="all", timeout_s=600)
    return out
"""

    def test_native_each_item_has_its_own_random_and_the_current_clock(tmp_path, monkeypatch):
        native_install(tmp_path, monkeypatch)
        drawn = closed(id=TEXT, n=TEXT, clock={"type": "integer"})
        items = {"type": "array", "items": closed(id=TEXT)}
        code = (
            "TRIES = []\n\n\ndef draw(ctx, inputs):\n    n = str(ctx.random.random())\n"
            "    TRIES.append((inputs['id'], n))\n    if inputs['id'] == 'b' and len([t for t in TRIES if t[0] == 'b']) % 2:\n"
            "        raise RuntimeError('again')\n    return {'id': inputs['id'], 'n': n, 'clock': ctx.clock}\n"
        )
        wf = skill_project(
            tmp_path, SEEDS, code, closed(at={"type": "integer"}, items=items),
            {"type": "array", "items": closed(state=TEXT, value=drawn)}, {"draw": ("draw", closed(id=TEXT), drawn)},
            case={"inputs": {"at": 1, "items": []}, "observations": [], "expect": {"state": "completed", "assertions": []}},
        )
        fakes = Fakes()
        at = fakes.clock_ms + 300_000
        inputs = {"at": at, "items": [{"id": "a"}, {"id": "b"}]}
        run = wf.run(inputs=inputs, fakes=fakes)
        assert run.state == "completed", run
        a, b = (i["value"] for i in run.output)
        assert a["n"] != b["n"]
        # The body of a map sees the time after the wait, not the start of the run.
        assert a["clock"] == at
        # A retry draws the same numbers.
        first, second = (n for item, n in sys.modules["activities.score"].TRIES if item == "b")
        assert first == second
        assert wf.run(inputs=inputs, fakes=Fakes()).output == run.output
        assert wf.run(inputs=inputs, fakes=Fakes(), seed=2).output[0]["value"]["n"] != a["n"]

    CHANGE = """@workflow
async def change(w, event):
    host = await w.read("host", "adapter", args={"name": event["name"]}, timeout_s=10)
    await w.effect("disable", "adapter.disable@3", connection="lc", target="a1", operation_key="d1", timeout_s=10,
                   args={"name": "a1", "expected_version": host.get("version", "")})
    return {"found": host["found"]}
"""

    def test_native_skill_observations(tmp_path, monkeypatch):
        """The read, the effect and its assertion that the reference writes by hand fit a flow."""
        native_install(tmp_path, monkeypatch)
        block = json.loads(next(b for b in skill_blocks("json", "A case can also be written by hand") if "adapter.get" in b))
        case = {"inputs": {"name": "a1"}, **block}
        toml = LC.format('"adapter.disable@3", "adapter.get@1"') + SENSOR.replace("[reads.sensor]", "[reads.adapter]").replace(
            "sensor.get@2", "adapter.get@1").replace('"/hostname"', '"/found", "/version"')
        wf = skill_project(tmp_path, CHANGE, "", closed(name=TEXT), closed(found={"type": "boolean"}), {}, toml=toml,
                           head='effects = ["adapter.disable@3"]\n', case=case)
        wf.build()
        case = {"id": "c", "name": "c", "config": {}, "clock_ms": 1, "seed": 1, **case}
        report = CaseSession(wf, "s/c", case=case).run()
        assert report["passed"], report

    CONDITIONS = """@workflow
async def triage(w, event):
    severity = "low"
    if w.branch("has_user", event.get("user") is not None and event.user.vip or event["kind"] in ["server", "dc"]):
        severity = "high"
    if w.branch("counted", event["count"] == True):
        severity = "never"
    if w.branch("quiet", event["kind"] not in ["server", "dc", "laptop"] and not event["hosts"][0] == "ws1"):
        return {"severity": "none", "first": ""}
    else:
        return {"severity": severity, "first": event["hosts"][0]}
"""

    def test_native_conditions_of_a_flow(tmp_path, monkeypatch):
        """`and`, `or`, `in`, `is None`, a list index, a name assigned again in a branch, and two sides that return."""
        native_install(tmp_path, monkeypatch)
        takes = {**closed(kind=TEXT, count={"type": "integer"}, hosts={"type": "array", "items": TEXT},
                          user=closed(vip={"type": "boolean"}))}
        takes["required"] = ["count", "hosts", "kind"]
        start = {"kind": "laptop", "count": 1, "hosts": ["ws1", "ws2"]}
        wf = skill_project(tmp_path, CONDITIONS, "", takes, closed(first=TEXT, severity=TEXT), {},
                           case={"inputs": start, "observations": [], "expect": {"state": "completed", "assertions": []}})
        for change, severity in [({}, "low"), ({"user": {"vip": True}}, "high"), ({"user": {"vip": False}}, "low"),
                                 ({"kind": "dc"}, "high"), ({"kind": "phone"}, "low")]:
            run = wf.run(inputs={**start, **change})
            assert run.output == {"severity": severity, "first": "ws1"}, (change, run)
        assert wf.run(inputs={**start, "kind": "phone", "hosts": ["ws2"]}).output == {"severity": "none", "first": ""}
        assert wf.run(inputs={**start, "hosts": []}).state == "failed"

    @pytest.mark.parametrize("line,advice", [
        ('event["kind"] or "none"', "takes only conditions"),
        ('event["kind"] in event["hosts"]', "1 to 64 fixed texts"),
        ('event["hosts"][-1] == "a"', "counts from the start only"),
        ('event["kind"] is "a"', "only compares with None"),
    ])
    def test_native_a_condition_that_is_refused_says_what_to_write(tmp_path, monkeypatch, line, advice):
        native_install(tmp_path, monkeypatch)
        takes = closed(kind=TEXT, hosts={"type": "array", "items": TEXT})
        flow = f"""@workflow
async def triage(w, event):
    x = w.value("x", {line})
    return event
"""
        wf = skill_project(tmp_path, flow, "", takes, takes, {}, case={
            "inputs": {"kind": "a", "hosts": []}, "observations": [], "expect": {"state": "completed", "assertions": []}})
        shown = render(WorkflowProject(wf.root).validate()["diagnostics"], wf.root)
        assert shown.startswith("flow.py:6:") and advice in shown

    REFUSALS = {
        "adapter.disable@3": ("a1", {"name": "a1", "expected_version": "v1"}, "adapter_not_found"),
        "adapter.enable@3": ("a1", {"name": "a1", "expected_version": "v1"}, "adapter_changed"),
        "cases.merge@2": (
            7, {"case_number": 7, "expected_last_updated_at": "2026-12-18T10:11:12Z",
                "sources": [{"case_number": 8, "expected_last_updated_at": "2026-12-18T10:11:13Z"}]},
            "case_got_detections",
        ),
        "cases.note@2": (7, {"case_number": 7, "content": "Isolated"}, "case_merged"),
        "mail.quarantine@2": (
            "0f1e2d3c-4b5a-4968-8776-655443322110",
            {"msg_uuid": "0f1e2d3c-4b5a-4968-8776-655443322110", "provider": "m365", "mailbox_id": "m", "event_id": "e1",
             "expected_updated_at": "2026-12-18T10:11:12Z", "reason": "Malicious", "placement": "organization_policy"},
            "message_changed",
        ),
    }

    @pytest.mark.parametrize("operation", sorted(REFUSALS))
    def test_native_an_operation_says_why_it_refused(tmp_path, monkeypatch, operation):
        native_install(tmp_path, monkeypatch)
        target, args, reason = REFUSALS[operation]
        gated = CATALOG["operations"][operation].get("approval", False)
        # A quarantine reads the message first, so its connection lists that too.
        toml = LC.format('"mail.message@2", "mail.quarantine@2"' if operation == "mail.quarantine@2" else f'"{operation}"')
        toml = toml.replace("lc@1", CATALOG["operations"][operation]["adapter"] + "@1")
        action = f'{operation!r}, connection="lc", target={target!r}, args={args!r}, operation_key="e1"'
        plan, sent = "", action
        if gated:  # a person reads the plan before it is sent
            plan = f'    i = w.intent("plan", {action})\n    vote = await w.approval("ask", i, timeout_s=60)\n'
            sent = "i, approval=vote"
        flow = f"""from limacharlie.workflow import Failed


@workflow
async def act(w, event):
{plan}    try:
        await w.effect("send", {sent}, timeout_s=10)
    except Failed as failure:
        return {{"why": failure["reason"], "left": failure.get("merged_into", 0)}}
    return {{"why": "", "left": 0}}
"""
        wf = skill_project(
            tmp_path, flow, "", closed(id=TEXT), closed(left={"type": "integer"}, why=TEXT), {}, toml=toml,
            head=f'effects = ["{operation}"]\n' + ('approvals = ["ask"]\n' if gated else ""),
            case={"inputs": {"id": "e1"}, "observations": [], "expect": {"state": "completed", "assertions": []}})
        fakes = Fakes().ok(operation)
        fakes.approvals["ask"] = True
        run = wf.run(inputs={"id": "e1"}, fakes=fakes)
        assert run.output == {"why": "", "left": 0} and [e["operation"] for e in run.effects] == [operation], run
        merged = {"merged_into": 9} if reason == "case_merged" else {}

        def refuse(intent):
            raise Fault("failed", reason, **merged)

        fakes.effects[operation] = refuse
        assert wf.run(inputs={"id": "e1"}, fakes=fakes).output == {"why": reason, "left": merged.get("merged_into", 0)}

    ASK_DESK = """from limacharlie.workflow import Failed


@workflow
async def ask_desk(w, event):
    known = await w.read("known", "desk", args={"extension": "ext-desk", "action": "get_queue", "data": {}}, timeout_s=60)
    found = await w.activity("look", "look", {"id": event["id"]})
    try:
        made = await w.effect(
            "create", "extension.request@1", connection="lc", target=event["id"],
            args={"extension": "ext-desk", "action": "create_ticket",
                  "data": {"summary": event["id"], "api_key": "hive://secret/desk"}},
            projection=["/data/number"], timeout_s=160,
        )
    except Failed as failure:
        return {"said": failure.get("response", {}).get("message", ""), "number": 0, "last": known["data"]["last"]}
    return {"said": found["title"], "number": made.get("data", {}).get("number", 0), "last": known["data"]["last"]}
"""
    LOOK = """def look(ctx, inputs):
    data = {"id": inputs["id"]} if inputs["id"] != "secret" else {"id": " HIVE://secret/desk"}
    action = "drop_ticket" if inputs["id"] == "undeclared" else "find_ticket"
    answer = ctx.read("tickets", {"extension": "ext-desk", "action": action, "data": data}, key="t")
    assert "token" not in answer["data"] and answer["withheld_fields"] == ["/data/token"]
    return {"title": answer["data"]["title"]}
"""

    def test_native_an_action_of_an_extension(tmp_path, monkeypatch):
        native_install(tmp_path, monkeypatch)
        read = '[reads.{}]\noperation = "extension.read@1"\nbinding = "lc"\nprojection = ["/data"]\nmax_calls = 1\n'
        toml = LC.format('"extension.read@1", "extension.request@1"') + read.format("desk") + read.format("tickets")
        wf = skill_project(
            tmp_path, ASK_DESK, LOOK, closed(id=TEXT), closed(last={"type": "integer"}, number={"type": "integer"}, said=TEXT),
            {"look": ("look", closed(id=TEXT), closed(title=TEXT))},
            toml=toml + 'extensions = ["ext-desk/find_ticket"]\n', head='effects = ["extension.request@1"]\n',
            case={"inputs": {"id": "1"}, "observations": [], "expect": {"state": "completed", "assertions": []}})
        path = wf.root / "workflow.toml"
        path.write_text(path.read_text().replace("reads = []", 'reads = ["tickets"]'))
        WorkflowProject(wf.root).lock()
        built = project(wf.root)
        built.build()
        assert built.manifest["capabilities"]["extensions"] == ["ext-desk/create_ticket", "ext-desk/find_ticket", "ext-desk/get_queue"]
        doc, files = collect(wf.root, locked=False, check_suite=False)
        policy, _ = draft_policy(doc, files=files)
        assert policy["extensions"] == ["ext-desk/create_ticket", "ext-desk/find_ticket", "ext-desk/get_queue"]

        fakes = Fakes().ok("extension.request@1", data={"number": 9, "more": 1})
        fakes.reads["desk"] = {"data": {"last": 3}}
        fakes.reads["tickets"] = {"data": {"title": "Known", "token": "abcdefgh"}}
        run = built.run(inputs={"id": "1"}, fakes=fakes)
        assert run.output == {"said": "Known", "number": 9, "last": 3}, run
        assert run.effects[0]["args"]["data"] == {"summary": "1", "api_key": "hive://secret/desk"}

        def refuse(intent):
            raise Fault("failed", "extension_refused", response={"message": "The queue is closed"})

        fakes.effects["extension.request@1"] = refuse
        assert built.run(inputs={"id": "1"}, fakes=fakes).output == {"said": "The queue is closed", "number": 0, "last": 3}
        run = built.run(inputs={"id": "secret"}, fakes=fakes)
        assert run.state == "failed" and run.step("look").reason == "extension_secret_refused", run
        with pytest.raises(WorkflowTestError, match="list 'ext-desk/drop_ticket' in the extensions of this read"):
            built.run(inputs={"id": "undeclared"}, fakes=fakes)

    TWO_NAMES = """from limacharlie.workflow import Denied


@workflow
async def twice(w, event):
    first = w.intent("first", "adapter.disable@3", connection="lc", target="a1",
                     args={"name": "a1", "expected_version": "v1"}, operation_key="k1")
    second = w.intent("second", "adapter.disable@3", connection="also", target="a1",
                      args={"name": "a1", "expected_version": event["version"]}, operation_key=event["key"])
    try:
        vote = await w.approval("ask", first, timeout_s=60)
    except Denied:
        await w.effect("again", second, timeout_s=10)
        return event
    await w.effect("send", first, approval=vote, timeout_s=10)
    await w.effect("same", second, timeout_s=10)
    return event
"""

    def test_native_two_names_of_a_limacharlie_connection_are_one(tmp_path, monkeypatch):
        """A key belongs to the organization, and a denied action stays denied, whatever the name and the version that was read."""
        native_install(tmp_path, monkeypatch)
        toml = LC.format('"adapter.disable@3"') + LC.format('"adapter.disable@3"').replace("connections.lc", "connections.also")
        wf = skill_project(tmp_path, TWO_NAMES, "", closed(key=TEXT, version=TEXT), closed(key=TEXT, version=TEXT), {}, toml=toml,
                           head='effects = ["adapter.disable@3"]\napprovals = ["ask"]\n',
                           case={"inputs": {"key": "k1", "version": "v1"}, "observations": [], "expect": {"state": "completed", "assertions": []}})
        fakes = Fakes().ok("adapter.disable@3")
        fakes.approvals["ask"] = True
        assert wf.run(inputs={"key": "k2", "version": "v2"}, fakes=fakes).state == "completed"
        run = wf.run(inputs={"key": "k1", "version": "v1"}, fakes=fakes)
        assert run.state == "blocked" and run.step("same").reason == "operation_conflict", run
        fakes.approvals["ask"] = False
        run = wf.run(inputs={"key": "k2", "version": "v2"}, fakes=fakes)
        assert run.step("again").reason == "denied_by_person" and not run.effects, run

    TWO_VOTES = """from limacharlie.workflow import Denied


@workflow
async def main(w, event):
    i = w.intent("off", "adapter.disable@3", connection="lc", target="a1",
                 args={"name": "a1", "expected_version": "v1"}, operation_key="k1")
    try:
        ok = await w.approval("ask", i, quorum=2, timeout_s=60)
    except Denied as denial:
        return {"approved": denial["approved_by"], "denied": denial["denied_by"]}
    await w.effect("send", i, approval=ok, timeout_s=10)
    return {"approved": ok["approved_by"], "denied": ""}
"""

    def test_native_two_votes(tmp_path, monkeypatch):
        """Both who approve are named, and with a denial who had approved before it"""
        native_install(tmp_path, monkeypatch)
        out = closed(approved={"type": "array", "items": TEXT, "maxItems": 5}, denied=TEXT)
        wf = skill_project(tmp_path, TWO_VOTES, "", closed(), out, {}, toml=LC.format('"adapter.disable@3"'),
                           head='effects = ["adapter.disable@3"]\napprovals = ["ask"]\n',
                           case={"inputs": {}, "observations": [], "expect": {"state": "completed", "assertions": []}})
        both, last_denies = ["user:bo", "apikey:soc"], {"approved": ["user:bo"], "denied": "apikey:soc"}
        for decision, output in (
            (True, {"approved": ["user:approver-1", "user:approver-2"], "denied": ""}),
            (Answered(True, by=both), {"approved": both, "denied": ""}),
            (False, {"approved": [], "denied": "user:approver-1"}),
            (Answered(False, by=both), last_denies),
        ):
            fakes = Fakes().ok("adapter.disable@3")
            fakes.approvals["ask"] = decision
            run = wf.run(inputs={}, fakes=fakes)
            assert run.output == output and len(run.effects) == (output["denied"] == ""), run
            assert replayed(wf, run)["passed"]
        fakes.approvals["ask"] = Answered(True, by="user:bo")
        with pytest.raises(WorkflowTestError, match="decided by user:bo, and the approval has a quorum of 2"):
            wf.run(inputs={}, fakes=fakes)

    @pytest.mark.parametrize("approval, first", [
        ('{"approved_by": ok["approved_by"]}', ""), ('ok["approved_by"]', ""), ("copy", '    copy = w.value("copy", ok)\n'),
    ])
    def test_native_only_the_approval_itself_is_one(tmp_path, monkeypatch, approval, first):
        native_install(tmp_path, monkeypatch)
        send = '    await w.effect("send", i, approval='
        flow = TWO_VOTES.replace(send + "ok", first + send + approval)
        assert flow != TWO_VOTES
        out = closed(approved={"type": "array", "items": TEXT, "maxItems": 5}, denied=TEXT)
        wf = skill_project(tmp_path, flow, "", closed(), out, {}, toml=LC.format('"adapter.disable@3"'),
                           head='effects = ["adapter.disable@3"]\napprovals = ["ask"]\n',
                           case={"inputs": {}, "observations": [], "expect": {"state": "completed", "assertions": []}})
        found = wf._project().build()["diagnostics"]
        assert any("does not take an approval" in d["message"] for d in found), found

    IN_FLIGHT = """async def act(w, item):
    answer = await w.signal("answer", "go", timeout_s=600)
    return None


async def fan(w, item):
    await w.map("each", fn=act, items=item["items"], key_pointer="/id", concurrency=2, mode="all", timeout_s=600)
    return None


async def nap(w, item):
    await w.sleep_until("nap", 4102444800000, timeout_s=600)
    return None


async def aside(w, item):
    await w.group("rest", fn=nap, inputs=item, timeout_s=600)
    return None


async def inner(w, item):
    await w.group("both", fn=fan, inputs=item, timeout_s=600)
    return None


@workflow
async def outer(w, event):
    if w.branch("early_child", event["early"]):
        await w.sleep_until("never", 1, timeout_s=10)
    h = await w.spawn("bg", fn=inner, inputs=event, timeout_s=900)
    g = await w.spawn("aside", fn=aside, inputs=event, timeout_s=900)
    await w.sleep_until("pause", 1767225660000, timeout_s=600)
    i = w.intent("plan", "adapter.disable@3", connection="lc", target="a1",
                 args={"name": "a1", "expected_version": "v1"}, operation_key="a1")
    ok = await w.approval("ask", i, timeout_s=60)
    await w.effect("send", i, approval=ok, timeout_s=10)
    await w.join("early", h, timeout_s=60)
    await w.join("last", g, timeout_s=60)
    return {"ok": True}
"""

    ASK_EACH = """from limacharlie.workflow import workflow


async def ask(w, item):
    if w.branch("wrong", item["id"] == "wrong"):
        await w.activity("fail", "fail", item)
    i = w.intent("plan", "adapter.disable@3", connection="lc", target=item["id"],
                 args={"name": item["id"], "expected_version": "v1"}, operation_key=item["id"])
    await w.approval("ask", i, timeout_s=60)
    return item


@workflow
async def ask_each(w, event):
    await w.map("each", fn=ask, items=event["items"], key_pointer="/id", concurrency=1, mode="settled", timeout_s=600)
    return {"ok": True}
"""

    @pytest.mark.parametrize("items,reason", [(["a"], "denied"), (["wrong", "a"], "child_outcome")])
    def test_native_a_map_that_a_person_denied_says_so(tmp_path, monkeypatch, items, reason):
        """As in the service: denied only when nothing else went wrong in the map"""
        native_install(tmp_path, monkeypatch)
        each = {"type": "array", "items": closed(id=TEXT)}
        wf = skill_project(
            tmp_path, ASK_EACH, "def fail(ctx, inputs):\n    raise ValueError('no')\n", closed(items=each), closed(ok={"type": "boolean"}),
            {"fail": ("fail", closed(id=TEXT), closed(id=TEXT))},
            toml=LC.format('"adapter.disable@3"'), head='effects = ["adapter.disable@3"]\napprovals = ["ask"]\n',
            case={"inputs": {"items": []}, "observations": [], "expect": {"state": "completed", "assertions": []}},
        )
        fakes = Fakes()
        fakes.approvals["ask"] = False
        run = wf.run(inputs={"items": [{"id": i} for i in items]}, fakes=fakes)
        assert run.state == "blocked" and run.step("each").reason == reason, run

    def test_native_a_step_in_flight_when_the_run_ends_ran(tmp_path, monkeypatch):
        """A denied approval ends the run while the bodies of its spawns still wait."""
        native_install(tmp_path, monkeypatch)
        flag = {"type": "boolean"}
        items = {"type": "array", "items": closed(id=TEXT)}
        wf = skill_project(
            tmp_path, IN_FLIGHT, "", closed(early=flag, items=items), closed(ok=flag), {},
            toml=LC.format('"adapter.disable@3"'), head='effects = ["adapter.disable@3"]\napprovals = ["ask"]\n',
            case={"inputs": {"early": False, "items": []}, "observations": [], "expect": {"state": "completed", "assertions": []}},
        )
        fakes = Fakes()
        fakes.approvals["ask"] = False
        run = wf.run(inputs={"early": False, "items": [{"id": "a"}, {"id": "b"}]}, fakes=fakes)
        assert run.state == "blocked" and not run.effects and not run.ran("send"), run
        spawn = [{"scope": "bg", "key": ""}]
        group = [*spawn, {"scope": "both_child", "key": ""}]
        assert run.ran("answer") and run.ran("each") and run.ran("both")
        assert run.ran("each", path=group) and run.ran("both", path=spawn)
        assert run.ran("answer", path=[*group, {"scope": "each", "key": "b"}])
        assert not run.ran("answer", path=[*group, {"scope": "each", "key": "c"}])
        assert not run.ran("never") and not run.ran("last")
        # A sleep is not seen, but the group around it is.
        assert run.ran("rest") and not run.ran("nap")
        # This join is no group, although a step has the name of its body.
        assert run.ran("early_child") and not run.ran("early")
        with pytest.raises(KeyError, match="'answer' started, but the run ended before it did"):
            run.step("answer")
        with pytest.raises(KeyError, match="no step 'each' at"):
            run.ran("each", path=[*spawn, {"scope": "both", "key": ""}])


def test_a_field_that_an_answer_leaves_out_is_absent(monkeypatch):
    def shape(required, **properties):
        return {"type": "object", "additionalProperties": False, "required": required, "properties": properties}

    text = {"type": "string"}
    monkeypatch.setitem(SCHEMA["$defs"], "Owner", shape(["name"], name=text, mail=text))
    monkeypatch.setitem(SCHEMA["$defs"], "Found", shape(
        ["found", "by"], found={"type": "boolean"}, note=text, by={"$ref": "#/$defs/Owner"}, last={"$ref": "#/$defs/Owner"}))
    pointers = ["/found", "/note", "/by/name", "/by/mail", "/last/name"]
    full = {"found": True, "note": "n", "by": {"name": "a", "mail": "m"}, "last": {"name": "b"}}
    assert _projected(full, pointers, "Found") == full
    # Below an object that is left out, a required field is absent too.
    assert _projected({"found": False, "by": {"name": "a"}}, pointers, "Found") == {"found": False, "by": {"name": "a"}}
    for wrong, pointer in [({"by": {"name": "a"}}, "/found"), ({"found": True, "by": {}}, "/by/name"), (full, "/other")]:
        with pytest.raises(LookupError):
            _projected(wrong, [pointer], "Found")


def test_a_fault_takes_the_codes_with_which_the_operation_refuses():
    fault = Fault("failed", "case_changed")
    assert fault.result("effect", "cases.update@2") == {"status": "failed", "code": "case_changed"}
    for kind, *operations in [
        ("effect", "cases.create@2"), ("read", "cases.get@1"), ("activity", "cases.get@1"), ("activity",), ("approval",),
    ]:
        with pytest.raises(ValueError, match="is not a fault of"):
            fault.result(kind, *operations)
    assert Fault("failed", "access_denied").result("activity", "cases.get@1", "lookup.get@1")["code"] == "access_denied"


NO_CASE = {
    "case_number": 7, "found": False, "assignees": [], "summary": "", "detections_count": 0, "merged": False,
    "conclusion": "", "tags": [],
}
NOTE = {
    "id": "n1", "public": False, "type": "general", "author": "ana", "at": "2026-01-01T00:00:00Z", "text": "x",
    "edited": False, "redacted": False,
}


@pytest.fixture
def reading(scoring, monkeypatch):
    """Run the workflow with other code in its activity, which may read cases"""

    def run(code, **reads):
        def score(ctx, inputs):
            tries.append(None)
            code(ctx)
            return {"mode": "live", "owner": "", "score": 1}

        with scoring.importable():
            import workflow_loop_scoring

        monkeypatch.setattr(workflow_loop_scoring, "score", score)
        fakes, tries = scoring_fakes(), []
        fakes.reads.update(reads)
        got = scoring.run(inputs=START, fakes=fakes)
        assert len(tries) == got.step("score").attempts
        return got

    return run


def test_a_read_of_an_activity_leaves_out_what_the_answer_lacks(scoring, reading):
    seen = []
    run = reading(lambda ctx: seen.append(ctx.read("case", {"case_number": 7}, key="case")), case=NO_CASE)
    assert run.state == "completed" and seen == [{"case_number": 7, "found": False, "tags": []}]
    assert replayed(scoring, run)["passed"]
    assert seen[1:] == seen[:1]


@pytest.mark.parametrize("code, attempts", [("access_denied", 1), ("conflict", 1), ("not_sent", 3)])
def test_a_refused_read_ends_the_step_with_its_code(scoring, reading, code, attempts):
    def read(ctx):
        # The code cannot catch it either.
        try:
            ctx.read("case", {"case_number": 7}, key="case")
        except Exception:
            pytest.fail("the activity saw the refusal")

    run = reading(read, case=raising("failed", code))
    reason = code if attempts == 1 else "infrastructure"
    assert run.state == "failed" and (run.step("score").reason, run.step("score").attempts) == (reason, attempts)
    assert replayed(scoring, run)["passed"]


def test_all_reads_of_a_step_have_one_budget(scoring, reading):
    # Each page is within its own limit, and the budget is for all of them.
    page = {"found": True, "notes": [{**NOTE, "text": "x" * 8000}] * 7, "cursor": "next"}
    size = len(canonical({"notes": page["notes"], "cursor": "next"}))
    fit = (256 << 10) // size

    def pages(count):
        def read(ctx):
            for number in range(count):
                # The same key again costs nothing.
                for _ in range(2):
                    ctx.read("notes", {"case_number": 7, "page_size": 50}, key=f"page-{number}")
        return read

    assert reading(pages(fit), notes=page).state == "completed"
    run = reading(pages(fit + 1), notes=page)
    assert run.state == "failed" and (run.step("score").reason, run.step("score").attempts) == ("read_limit", 1)
    assert f"gave this step {size * (fit + 1)} bytes together" in repr(run)
    assert replayed(scoring, run)["passed"]
    with pytest.raises(WorkflowTestError, match=r"fakes.reads\['notes'\] is \d+ bytes, over the limit of 65536"):
        reading(pages(1), notes={**page, "notes": page["notes"] * 2})


@pytest.mark.parametrize("args", [
    {"case_number": 9007199254740992},
    {"case_number": 7, "more": [{"ids": (1, -9007199254740992)}]},  # nested, and before any other check
    {"case_number": 1e300},
    {"case_number": 10**400},
])
def test_a_number_that_json_cannot_carry_ends_the_step(scoring, reading, args):
    run = reading(lambda ctx: ctx.read("case", args, key="case"), case=NO_CASE)
    step = run.step("score")
    assert (run.state, step.reason, step.attempts) == ("failed", "number_too_large", 1)
    assert run.failures == [("score", (
        "A number that activity `score` passed to ctx.read in step `score` is too large to send exactly; "
        "send it as text."
    ))]
    assert not any(call["call"] == "read" and call.get("alias") == "case" for call in run.calls)
    assert replayed(scoring, run)["passed"]


def test_arguments_of_ctx_read_are_canonical(scoring, reading):
    asked = []

    def case(request):
        asked.append(request["case_number"])
        return {**NO_CASE, "case_number": request["case_number"]}

    run = reading(lambda ctx: ctx.read("case", {"case_number": 9007199254740991.0}, key="case"), case=case)
    assert run.state == "completed" and asked == [9007199254740991] and type(asked[0]) is int
    with pytest.raises(WorkflowTestError, match="the arguments are not JSON"):
        reading(lambda ctx: ctx.read("case", {"case_number": object()}, key="case"), case=case)


def test_one_note_or_a_page(reading):
    page = {"found": True, "notes": [NOTE], "cursor": ""}
    alone = {"case_number": 7, "note_id": "n1"}
    assert reading(lambda ctx: ctx.read("notes", alone, key="note"), notes=page).state == "completed"
    for more in ({"cursor": "next"}, {"page_size": 5}):
        with pytest.raises(WorkflowTestError, match="pass note_id alone"):
            reading(lambda ctx, more=more: ctx.read("notes", {**alone, **more}, key="note"), notes=page)


def test_a_search_ends_after_it_starts():
    # As the service: it refuses an empty or a reversed window.
    for end, why in ((999, "start_ms must be before end_ms"), (1000, "start_ms must be before end_ms"), (1001, None)):
        assert _wrong_request("search.query@2", {"query": "*", "start_ms": 1000, "end_ms": end}) == why


def test_a_faked_activity_fails_as_its_reads_can(scoring):
    for code in ("access_denied", "conflict", "read_limit"):
        fakes = scoring_fakes()
        fakes.activities["score"] = raising("failed", code)
        run = scoring.run(inputs=START, fakes=fakes)
        assert (run.state, run.step("score").reason, run.step("score").attempts) == ("failed", code, 1)
    fakes.activities["score"] = raising("failed", "case_changed")
    with pytest.raises(WorkflowTestError, match="is not a fault of an activity step with cases.get@1, cases.notes@1, entity"):
        scoring.run(inputs=START, fakes=fakes)
