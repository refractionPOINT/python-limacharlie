"""Run with `limacharlie workflow test` from the project root."""

import pytest

from activities.score import score_batch
from limacharlie.workflow.testing import Fakes, Fault, project

wf = project(".")
LOW = {"detect_id": "d1", "priority": 1}
MEDIUM = {"detect_id": "d2", "priority": 2}
DR_KEYED = {"kind": "dr", "key": "ws1", "delay_seconds": 900}


@pytest.fixture
def fakes():
    fakes = Fakes()
    # The same definitions as the workflow_table records.
    fakes.tables.define("runtime_config", {"columns": {"shadow": "boolean"}, "ttl_seconds": 0, "max_records": 64})
    fakes.tables.define("entity_scores", {"columns": {"score": "number"}})
    return fakes


def test_score_batch():
    assert score_batch(LOW, []) == 1
    assert score_batch(LOW, [{"detect_id": "d2", "priority": 4}]) == 5


def test_low_priority_waits_for_more_then_saves(fakes):
    fakes.events.at(60_000, MEDIUM)
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    assert run.state == "completed", run
    assert run.step("batch").output == [MEDIUM]
    assert run.output == {"score": 3, "shadow": False}
    assert fakes.tables["entity_scores"]["ws1"] == {"score": 3}


def test_shadow_mode_scores_without_saving(fakes):
    fakes.tables["runtime_config"]["flags"] = {"shadow": True}
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    assert run.output == {"score": 1, "shadow": True}
    assert not run.ran("save_score")
    assert "ws1" not in fakes.tables["entity_scores"]


def test_a_run_without_a_key_saves_nothing(fakes):
    run = wf.run("score", inputs=LOW, fakes=fakes)
    assert run.output == {"score": 1, "shadow": False}
    assert not fakes.tables["entity_scores"]


def test_the_run_fails_when_the_score_cannot_be_saved(fakes):
    fakes.table_faults["save_score"] = Fault("denied")
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    assert run.state == "blocked"
    assert run.step("save_score").reason == "authorization_revoked"


def test_promote_to_build_gate(fakes):
    fakes.events.at(60_000, MEDIUM)
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    case = run.to_case("scoring/batch")["case"]
    assert case["trigger"] == {"kind": "dr", "key": "ws1"}
    # write_case("tests/workflow.json", run, "scoring/batch") puts it in the suite.
