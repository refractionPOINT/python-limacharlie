from limacharlie.workflow import Flow, workflow
from workflow_types import Inputs


@workflow
async def decide(w: Flow, event: Inputs) -> Inputs:
    if w.branch("respond", event["flag"]):
        w.value("review", True)
    else:
        w.value("skip", False)
    return event
