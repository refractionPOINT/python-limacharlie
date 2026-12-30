"""ctx.utc and ctx.printable of the test runner give what the sandbox gives: both run these cases."""

import inspect
import json
from pathlib import Path

import pytest

from limacharlie import workflow
from limacharlie.workflow.contract import sha256
from limacharlie.workflow.testing import ActivityContext

RAW = Path(__file__).with_name("workflow_step_vectors.json").read_bytes()
CASES = json.loads(RAW)


@pytest.fixture
def ctx():
    return ActivityContext(None, {"clock_ms": CASES["clock_ms"], "seed": 7})


def _check(case, call):
    if "error" in case:
        with pytest.raises(ValueError) as said:
            call()
        assert str(said.value) == case["error"]
    else:
        assert call() == case["value"]


def test_the_cases_are_those_of_the_sandbox():
    assert sha256(RAW) == "5aceb4b205eaca5d70b69a270b849a6cfcddf8fa0b1820aff4fa7c233383baf9"


@pytest.mark.parametrize("case", CASES["utc"], ids=lambda case: case["name"])
def test_utc(ctx, case):
    _check(case, lambda: ctx.utc(*case["args"]))


@pytest.mark.parametrize("case", CASES["printable"], ids=lambda case: case["name"])
def test_printable(ctx, case):
    _check(case, lambda: ctx.printable(case["text"], case.get("max_bytes"), quote=case.get("quote", False)))


@pytest.mark.parametrize("value", [None, 7, b"a", ["a", "b"]])
def test_printable_takes_only_text(ctx, value):
    with pytest.raises(TypeError):
        ctx.printable(value)


@pytest.mark.parametrize("name", ["utc", "printable"])
def test_the_editor_shows_the_same_signature(name):
    assert inspect.signature(getattr(workflow.ActivityContext, name)) == inspect.signature(getattr(ActivityContext, name))
