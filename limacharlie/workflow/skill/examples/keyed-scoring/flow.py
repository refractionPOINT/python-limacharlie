# Score one host per batch of detections.
#
# D&R starts this workflow with `key: '{{ .routing.hostname }}'`, a 15 minute
# delay for low priorities and `flush` for priority 4 and up. Detections for
# the same host that arrive while a run owns the key are queued, and `collect`
# drains them, so one run scores the whole batch.
from limacharlie.workflow import workflow
from workflow_types import Inputs, Outputs, ProjectFlow as Flow


@workflow
async def score(w: Flow, first: Inputs) -> Outputs:
    # Read the live flags once, so the whole run sees one value.
    flags = await w.flags("flags", table="runtime_config")
    more = await w.collect("batch", max_items=256, timeout_s=60)
    result = await w.activity(
        "score",
        "score_entity",
        {"first": first, "more": more, "shadow": flags.get("shadow", False)},
        retry={"max_attempts": 3, "backoff_s": 5, "on": ["lost", "exception"]},
    )
    # A run without a key has no host to save the score under.
    if w.branch("save", trigger.get("key", "") != "" and not result["shadow"]):
        await w.table_write(
            "save_score",
            ops=[
                {
                    "table": "entity_scores",
                    "key": trigger["key"],
                    "op": "merge",
                    "value": {"score": result["score"]},
                }
            ],
        )
    return result
