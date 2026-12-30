"""The child of enrich: who owns a host."""

from limacharlie.workflow import Flow, workflow


@workflow
async def owner(w: Flow, event: dict) -> dict:
    """Wait for a go-ahead, then look the owner up. Its step and activity `label` are named like the parent's."""
    go = await w.signal("go", "go", timeout_s=60)
    found = await w.activity("label", "label", {"name": event["name"], "team": go["value"]["team"]})
    await w.table_write(
        "keep", ops=[{"table": "owners", "key": event["name"], "op": "put", "value": {"owner": found["owner"]}}]
    )
    return found
