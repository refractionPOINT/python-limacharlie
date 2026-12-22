"""A project that keeps its schemas at its root and in a folder of its own."""

from limacharlie.workflow import Flow, workflow


@workflow
async def locate(w: Flow, event: dict) -> dict:
    owner = await w.activity("owner", "owner", event)
    site = await w.activity("site", "site", owner)
    return {"site": site["site"], "run": w.run_id}
