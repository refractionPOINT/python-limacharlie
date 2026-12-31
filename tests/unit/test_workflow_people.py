"""People and machines (entity.*): what a ctx.read refuses itself, whatever a fake answers, and what the CLI says of them."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from limacharlie.workflow.check import draft_policy
from limacharlie.workflow.describe import describe_operation
from limacharlie.workflow.generation import newest
from limacharlie.workflow.testing import Fakes, WorkflowTestError
from limacharlie.workflow.testing.answers import wrong_answer
from limacharlie.workflow.testing.run import Run, _key, _Session, _Stop

DAY = 24 * 3600 * 1000
ANSWERS = json.loads((Path(__file__).parent / "fixtures/workflows/answers.json").read_text())
NOW = Fakes().clock_ms


@pytest.fixture
def reads():
    capabilities = {alias: {"adapter": "lc", "operation": operation, "projection": ["/outcome"], "max_calls": 4}
                    for alias, operation in (("who", "entity.resolve@2"), ("seen", "entity.activity@1"))}
    manifest = {"activities": {"look": {"reads": sorted(capabilities)}}, "capabilities": {"reads": capabilities}}
    fakes = Fakes()
    fakes.reads["who"] = {
        "outcome": "none", "candidates": [], "confirmed_count": 0, "possible_count": 0, "logons_status": "ok",
        "observed_at_ms": NOW, "freshness": [],
    }
    fakes.reads["seen"] = {"outcome": "none", "complete": False, "logons_status": "ok", "observed_at_ms": NOW}
    session = _Session(SimpleNamespace(manifest=manifest, children={}, generation=newest()), fakes, NOW)
    message = {"alias": "look", "at": {"step_id": "look", "path": [], "attempt": 1}, "now_ms": NOW}
    return session, lambda alias, args: session.activity_read(message, alias, args, "k")


@pytest.mark.parametrize("alias, args, wrong", [
    ("who", {"value": "192.0.2.1", "at_ms": NOW}, None),
    ("who", {"value": " 2001:db8::1 ", "type": "ip", "at_ms": NOW}, None),
    ("who", {"value": "desk", "type": "hostname"}, None),
    ("who", {"value": "desk", "at_ms": NOW}, "no IP address"),
    ("who", {"value": "192.0.2.1", "type": "hostname", "at_ms": NOW}, "no IP address"),
    ("who", {"value": "192.0.2.300", "type": "ip", "at_ms": NOW}, "no IP address"),
    ("seen", {}, None),
    ("seen", {"since_ms": NOW - 30 * DAY - 3600 * 1000}, None),
    ("seen", {"since_ms": NOW - 30 * DAY - 3600 * 1000 - 1}, "more than 30 days ago"),
    ("seen", {"since_ms": NOW - 90 * DAY, "until_ms": NOW - 60 * DAY}, None),
    ("seen", {"since_ms": NOW - 90 * DAY, "until_ms": NOW - 60 * DAY + 1}, "at most 30 days after"),
    ("seen", {"since_ms": NOW, "until_ms": NOW - 1}, "must not be before"),
    ("seen", {"until_ms": NOW}, None),
])
def test_a_time_that_nobody_can_answer_for_ends_the_step(reads, alias, args, wrong):
    session, read = reads
    if alias == "seen":
        args = {"entity_id": "eu_abc", **args}
    if wrong is None:
        assert read(alias, args) == {"outcome": "none"} and not session.failures
        return
    with pytest.raises(_Stop) as stop:
        read(alias, args)
    assert stop.value.fault == {"status": "failed", "code": "invalid_request"}
    assert wrong in session.failures[-1][1]


@pytest.mark.parametrize("op, request_, wrong", [
    ("entity.activity@1", {"entity_id": "eu_abc", "since_ms": NOW - 40 * DAY}, {"complete": True}),
    ("ip.locate@1", {"ips": ["192.0.2.1"] * 101}, {"results": []}),
])
def test_a_step_that_refuses_its_arguments_does_not_look_at_the_fake(reads, op, request_, wrong):
    session, _ = reads
    at = {"step_id": "look", "path": [], "attempt": 1}
    session.fakes.reads["seen"] = {
        "entity.activity@1": session.fakes.reads["seen"],
        "ip.locate@1": {"data_version": "2026-12", "attribution": {"text": "t", "url": "u"}, "results": []},
    }[op] | wrong
    call = {"call": "read", "alias": "seen", "op": op, "at": at, "now_ms": NOW, "request": request_}
    assert "result" in session._read(call)
    few = {"entity_id": "eu_abc"} if op == "entity.activity@1" else {"ips": ["192.0.2.1"]}
    with pytest.raises(WorkflowTestError, match="does not fit"):
        session._read({**call, "request": few})


@pytest.mark.parametrize("kind", ["read", "effect", "activity"])
def test_a_case_has_the_refusal_of_the_step_and_not_the_answer_of_the_fake(kind):
    at, other = ({"step_id": s, "path": [], "attempt": 1} for s in ("look", "other"))
    run = SimpleNamespace(_start_ms=NOW, _refused={_key(at): "invalid_request"})

    def observed(at, **said):
        call = {"call": kind, "at": at, "now_ms": NOW, "op": "o", "request": {}, "reads": [], "own": True, **said}
        return [o["result"] for o in Run._observed(run, call, set())]

    ok, refusal = {"status": "ok", "value": 1}, {"status": "failed", "code": "invalid_request"}
    assert observed(at, result=1) == ([] if kind == "activity" else [refusal])
    assert observed(other, result=1) == ([] if kind == "activity" else [ok])
    if kind != "activity":
        fault = {"status": "failed", "code": "invalid_request", "value": {"status": 400}}
        assert observed(at, fault=fault) == [fault]


@pytest.mark.parametrize("operation", ["entity.resolve@2", "entity.get@1", "entity.activity@1"])
def test_a_wrong_answer_names_its_field(operation):
    """The verdicts come from the service's own check: test_workflow_offline.py compares them"""
    wrong = [wrong_answer(operation, value, args) for op, ok, value, args in ANSWERS if op == operation and not ok]
    fields = newest().defs[newest().catalog["operations"][operation]["outputs"]]["properties"]
    assert len(wrong) > 10
    for said in wrong:
        named = re.match(r"(\w+(?: and \w+)*)(?:\[\d+\])?(?:\.\w+)? must ", said)
        assert named and set(named[1].split(" and ")) <= set(fields), said


def test_a_permission_that_a_step_can_do_without_is_not_missing():
    found = describe_operation("entity.get")
    assert found["permissions"] == ["cloudsec.get"]
    assert list(found["optional_permissions"]) == ["insight.evt.get"]
    assert describe_operation("cases.get")["optional_permissions"] == {}
    located = describe_operation("ip.locate")["limits"]
    assert (located["addresses"], located["asn_bytes"]) == (1000, 20) and located["result_bytes"]

    def identity(*names):
        doc = {"connections": {"lc": {"adapter": "lc@1", "operations": list(names)}},
               "reads": {f"r{i}": {"operation": n, "binding": "lc"} for i, n in enumerate(names)}}
        return next(line for line in draft_policy(doc)[1] if line.startswith("identity: "))

    first, *more = identity("entity.get@1").splitlines()
    assert first == "identity: a secret with an API key that has cloudsec.get"
    assert more == ["  entity.get@1 can do without insight.evt.get. Without it there are no logons, and logons_status is no_permission."]
    # Another step needs it, so the key has to have it.
    assert identity("entity.get@1", "ioc.prevalence@1") == (
        "identity: a secret with an API key that has cloudsec.get, insight.evt.get")
