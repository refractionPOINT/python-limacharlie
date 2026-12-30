"""Test Workflows locally under pytest: no upload, no account, no network.

    from limacharlie.workflow.testing import project, Fakes

    def test_low_waits_then_scores(wf=project(".")):
        fakes = Fakes()
        fakes.events.at(60_000, {"detect_id": "d2", "priority": 1})
        fakes.tables["runtime_config"]["flags"] = {"shadow_scoring": True}
        run = wf.run("score", inputs={"detect_id": "d1", "priority": 1},
                     trigger={"kind": "dr", "key": "ws1", "delay_seconds": 900}, fakes=fakes)
        assert run.state == "completed"
        assert run.step("batch").output == [{"detect_id": "d2", "priority": 1}]

The plan runs in the installed workflow-tool's simulator, the same one the
regional build uses, on a virtual clock. Activities run in this process.
"""

from .fakes import DEFAULT_CLOCK_MS, Answered, Applied, Events, Fakes, Fault, Signals, TableView
from .run import (
    ActivityContext,
    NotDecidedLocally,
    Project,
    Run,
    Step,
    UnfakedCall,
    WorkflowTestError,
    project,
    write_case,
)

__all__ = [
    "Answered",
    "Applied",
    "ActivityContext",
    "DEFAULT_CLOCK_MS",
    "Events",
    "Fakes",
    "Fault",
    "NotDecidedLocally",
    "Project",
    "Run",
    "Signals",
    "Step",
    "TableView",
    "UnfakedCall",
    "WorkflowTestError",
    "project",
    "write_case",
]
