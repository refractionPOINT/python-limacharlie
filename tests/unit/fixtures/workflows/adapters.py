# Typed authoring example compiled by the pinned native tool test.

from limacharlie.workflow import Flow, workflow


@workflow
async def decide(w: Flow, event: dict) -> dict:
    name = "Example / %2F 東京"
    await w.effect(
        "disable", "adapter.disable@3", connection="native",
        target=name, args={"name": name, "expected_version": "v1"}, operation_key="turn-off",
    )
    await w.sleep_until("pause", 100, timeout_s=10)
    await w.effect(
        "enable", "adapter.enable@3", connection="native",
        target=name, args={"name": name, "expected_version": "v2"}, operation_key="turn-on",
    )
    return event
