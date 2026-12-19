# Typed authoring example compiled by the pinned native tool test.

from limacharlie.workflow import Flow, workflow


@workflow
async def decide(w: Flow, event: dict) -> dict:
    name = "Example / %2F 東京"
    off = w.intent(
        "prepare_off", "adapter.disable@1", connection="native",
        target=name, args={"name": name}, operation_key="turn-off",
    )
    await w.effect("disable", off)
    await w.sleep_until("pause", 100, timeout_s=10)
    on = w.intent(
        "prepare_on", "adapter.enable@1", connection="native",
        target=name, args={"name": name}, operation_key="turn-on",
    )
    await w.effect("enable", on)
    return event
