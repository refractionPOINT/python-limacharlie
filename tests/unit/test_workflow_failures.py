"""What a failed step does in a test: is it tried again, which handler takes over, and how many attempts it had.

Every reason that a fake can give is decided here by hand, from the rules of the service. A test of an author must not
pass on a path that a live run does not take.

CI has no native tool. There, the retries and the handlers are those of workflow_standin.py, so this shows only that the
stand-in and the table agree. Run it with LC_TEST_WORKFLOW_TOOLS to check the table against the service's own rules.
"""

import sys
from types import SimpleNamespace

import pytest

from limacharlie.workflow.contract import CATALOG, LIMITS
from limacharlie.workflow.testing import Fakes, Fault, project
from limacharlie.workflow.testing.fakes import _FAULTS
from tests.unit.test_workflow_testing import PROJECTS, package, raising, replayed, tool  # noqa: F401

# Nobody answered: the read is made again, and `except NoAnswer` is for it once the retries are over.
UNANSWERED = ("unknown", "not_sent", "send_window_passed")
# Asking again gets the same answer, or the platform asked again already.
FINAL = ("conflict", "destination_busy", "gateway_refused", "request_refused")
ASK_REFUSALS = tuple(CATALOG["operations"]["http.get@1"]["refusals"])
RECORD_REFUSALS = tuple(CATALOG["operations"]["lookup.get@1"]["refusals"])
SEND_REFUSALS = tuple(CATALOG["operations"]["http.send@1"]["refusals"])
# The platform lost the attempt, or the code raised: the step's retry asks for both.
TRIED_AGAIN = ("user_error", "infrastructure", "lease_expired")


@pytest.fixture
def reasons(tool):  # noqa: F811
    sys.modules.pop("workflow_loop_reasons", None)
    yield project(PROJECTS / "reasons", package=package("reasons"))
    sys.modules.pop("workflow_loop_reasons", None)


@pytest.fixture
def ran(reasons, monkeypatch):
    """Run the flow with one failure: the output of the run, or its state when no handler took over"""

    def run(step, *, ask=None, work=None, code=None, record=None, act=None, host="ws1"):
        fakes = Fakes()
        fakes.reads["status"] = raising(*ask) if ask else lambda args: {"status": 200, "json": {"state": "done"}}
        fakes.reads["record"] = raising(*record) if record else lambda args: {"found": True, "value": {}}
        fakes.effects["http.send@1"] = raising(*act) if act else lambda request: {"status": 201}
        if work:
            fakes.activities["work"] = raising(*work)
        if code:
            with reasons.importable():
                import workflow_loop_reasons

                monkeypatch.setattr(workflow_loop_reasons, "work", code)
        got = reasons.run(inputs={"host": host, "wait": step == "wait"}, fakes=fakes)
        # The case that the test is promoted to takes the same path. A build runs the real code of an activity.
        assert work or replayed(reasons, got)["passed"]
        if got.state != "completed":
            return got.state, got.step(step).reason, got.step(step).attempts
        out = got.output
        if out["handler"] == "failed":
            assert got.step(step).attempts == out["attempts"] and got.handled(step)["attempts"] == out["attempts"]
            return "failed", out["reason"], out["attempts"]
        return out["handler"], got.step(step).reason, got.step(step).attempts

    return run


def table(kind, *, refusals, rows):
    """(status, code) of every fault that a step of ``kind`` can have, with what is expected of it"""
    want = {(status, code): (handler, reason or code, attempts)
            for (status, codes), (handler, reason, attempts) in rows.items() for code in codes}
    known = {(status, code) for status, codes in _FAULTS[kind].items() for code in codes}
    refusals = {("failed", code) for code in refusals}
    assert want.keys() == known | refusals, "decide what a live run does with the new reasons"
    return [pytest.param(*fault, expected, id=":".join(fault)) for fault, expected in want.items()]


READS = table("read", refusals=ASK_REFUSALS, rows={
    ("failed", UNANSWERED): ("no_answer", None, 3),
    ("failed", FINAL + ASK_REFUSALS): ("failed", None, 1),
    ("timed_out", ("deadline",)): ("no_answer", None, 1),
    ("denied", ("denied", "authorization_revoked")): ("blocked", "authorization_revoked", 1),
})
# Three checks fit into the time of the poll.
POLLS = table("poll", refusals=ASK_REFUSALS, rows={
    ("failed", (*UNANSWERED, "destination_busy", "capacity_busy")): ("no_answer", "unknown", 3),
    ("failed", ("conflict", "gateway_refused", "request_refused",
                *(code for code in ASK_REFUSALS if code != "capacity_busy"))): ("failed", None, 1),
    ("timed_out", ("not_ready", "unknown")): ("no_answer", None, 1),
    ("denied", ("denied", "authorization_revoked")): ("blocked", "authorization_revoked", 1),
})
EFFECTS = table("effect", refusals=SEND_REFUSALS, rows={
    # An action is never sent again by itself.
    ("failed", ("not_sent", "send_window_passed", "not_applied", *FINAL, *SEND_REFUSALS)): ("failed", None, 1),
    ("denied", ("denied", "authorization_revoked")): ("blocked", "authorization_revoked", 1),
    ("unknown", ("outcome_unknown",)): ("needs_resolution", None, 1),
    ("timed_out", ("deadline",)): ("needs_resolution", "outcome_unknown", 1),
})
ACTIVITIES = table("activity", refusals=RECORD_REFUSALS, rows={
    ("failed", TRIED_AGAIN): ("failed", None, 3),
    ("failed", ("oom", "timeout", "import_error", "output_too_large", "number_too_large", "read_limit", "credential_in_data", "conflict",
                "gateway_refused", "request_refused", *RECORD_REFUSALS)): ("failed", None, 1),
})
# The same faults of a read, when the code of an activity makes it.
CODE_READS = table("read", refusals=RECORD_REFUSALS, rows={
    ("failed", (*UNANSWERED, "destination_busy")): ("failed", "infrastructure", 3),
    ("timed_out", ("deadline",)): ("failed", "infrastructure", 3),
    ("failed", ("conflict", "gateway_refused", "request_refused", *RECORD_REFUSALS)): ("failed", None, 1),
    ("denied", ("denied", "authorization_revoked")): ("failed", "user_error", 3),
})


@pytest.mark.parametrize("kind,code", [
    *((kind, "authorization_revoked") for kind in ("read", "ask", "poll", "effect", "table")), ("approval", "denied"),
])
def test_a_denied_step_has_the_code_of_a_live_run_by_default(kind, code):
    # A person denies an approval. Everything else is refused by the policy.
    assert Fault("denied").result(kind) == {"status": "denied", "code": code}


@pytest.mark.parametrize("status,code,expected", READS)
def test_a_read(ran, status, code, expected):
    assert ran("ask", ask=(status, code)) == expected


@pytest.mark.parametrize("status,code,expected", POLLS)
def test_a_poll(ran, status, code, expected):
    assert ran("wait", ask=(status, code)) == expected


@pytest.mark.parametrize("status,code,expected", EFFECTS)
def test_an_action(ran, status, code, expected):
    assert ran("act", act=(status, code)) == expected


@pytest.mark.parametrize("status,code,expected", ACTIVITIES)
def test_an_activity(ran, status, code, expected):
    assert ran("work", work=(status, code)) == expected


@pytest.mark.parametrize("status,code,expected", CODE_READS)
def test_a_read_of_an_activity(ran, status, code, expected):
    assert ran("work", record=(status, code)) == expected


def raises(error):
    def work(ctx, inputs):
        raise error

    return work


@pytest.mark.parametrize("code,expected", [
    (raises(ValueError("x")), ("user_error", 3)),
    (raises(SystemExit(0)), ("user_error", 3)),
    (lambda ctx, inputs: object(), ("user_error", 3)),
    # The same code needs the same memory again.
    (raises(MemoryError()), ("oom", 1)),
    (lambda ctx, inputs: {"found": True, "more": "x" * LIMITS["max_result_bytes"]}, ("output_too_large", 1)),
    (lambda ctx, inputs: ctx.read("record", {"lookup": "hosts", "key": 2**53}, key="k"), ("number_too_large", 1)),
], ids=["raises", "exits", "no JSON", "memory", "output", "number"])
def test_the_code_of_an_activity(ran, code, expected):
    assert ran("work", code=code) == ("failed", *expected)


@pytest.mark.parametrize("error,expected", [(ImportError("x"), "import_error"), (MemoryError(), "oom")])
def test_a_module_that_does_not_load(ran, monkeypatch, error, expected):
    def load(name):
        raise error

    monkeypatch.setattr("limacharlie.workflow.testing.run.importlib", SimpleNamespace(import_module=load))
    assert ran("work") == ("failed", expected, 1)


def test_code_that_catches_everything_does_not_see_a_failed_read(ran):
    """The platform ends the attempt at the read: nothing that the code does later counts."""
    later = []

    def answers(ctx, inputs):
        try:
            ctx.read("record", {"lookup": "hosts", "key": "a"}, key="a")
        except BaseException:
            later.append(1)
        return {"found": False}

    def raises_another(ctx, inputs):
        try:
            ctx.read("record", {"lookup": "hosts", "key": "a"}, key="a")
        finally:
            raise ValueError("another")

    def reads_again(ctx, inputs):
        for key in ("a", "b"):
            try:
                ctx.read("record", {"lookup": "hosts", "key": key}, key=key)
            except BaseException:
                continue
        return {"found": False}

    for code in (answers, raises_another, reads_again):
        assert ran("work", code=code, record=("failed", "conflict")) == ("failed", "conflict", 1)
        assert ran("work", code=code, record=("failed", "unknown")) == ("failed", "infrastructure", 3)
    assert later


@pytest.mark.parametrize("step", ["ask", "wait"])
def test_an_input_over_the_limit_is_never_tried_again(ran, step):
    """It would be as large again, and nobody was asked: `except NoAnswer` is not for it."""
    assert ran(step, host="x" * 60000) == ("failed", "input_too_large", 1)
