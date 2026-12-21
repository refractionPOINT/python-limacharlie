"""Run with `limacharlie workflow test` from the project root."""

from activities.score import score_batch
from limacharlie.workflow.testing import Fakes, project

wf = project(".")
LOW = {"detect_id": "d1", "priority": 1}
DR_KEYED = {"kind": "dr", "key": "ws1", "delay_seconds": 900}


def scores_table(fakes):
    fakes.tables.define("runtime_config", {"columns": {"shadow": "boolean"}, "ttl_seconds": 0, "max_records": 64})
    fakes.tables.define("entity_scores", {"columns": {"score": "number"}})


def test_score_batch():
    assert score_batch(LOW, []) == 1
    assert score_batch(LOW, [{"detect_id": "d2", "priority": 4}]) == 5


def test_low_priority_waits_for_more_then_saves():
    fakes = Fakes()
    scores_table(fakes)
    fakes.events.at(60_000, {"detect_id": "d2", "priority": 2})
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    assert run.state == "completed", run
    assert run.step("batch").output == [{"detect_id": "d2", "priority": 2}]
    assert run.output == {"score": 3, "shadow": False}
    assert fakes.tables["entity_scores"]["ws1"] == {"score": 3}


def test_shadow_mode_scores_without_saving():
    fakes = Fakes()
    scores_table(fakes)
    fakes.tables["runtime_config"]["flags"] = {"shadow": True}
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    assert run.output == {"score": 1, "shadow": True}
    assert "ws1" not in fakes.tables["entity_scores"]


def test_promote_to_build_gate():
    fakes = Fakes()
    scores_table(fakes)
    run = wf.run("score", inputs=LOW, trigger=DR_KEYED, fakes=fakes)
    promoted = run.to_case("scoring/single-low")
    assert promoted["case"]["trigger"]["key"] == "ws1"
    # write_case("tests/workflow.json", run, "scoring/single-low") appends it to the suite.
