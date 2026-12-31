"""Run with mypy --warn-unused-ignores on Python 3.13. An action that no person approves is one call."""

from typing import Any, assert_type

from limacharlie.workflow import FlowControl
from limacharlie.workflow.models import CaseCreateResult, CaseInput, ExtensionInput, ExtensionResponse, HttpResponse, HttpSendInput, SensorIsolation, SensorRef


async def act(w: FlowControl, case: CaseInput, request: HttpSendInput, sensor: SensorRef) -> None:
    opened = await w.effect("open", "cases.create@2", connection="cases", target="host", args=case, operation_key="k", timeout_s=30)
    assert_type(opened, CaseCreateResult)
    assert_type(await w.effect("once", "cases.create@2", connection="cases", target="host", args=case), CaseCreateResult)
    assert_type(await w.effect("ask", "cases.create@2", connection="cases", target="host", args=case, callback={}), Any)
    assert_type(await w.effect("send", "http.send@1", connection="web", target="host", args=request), HttpResponse)
    part = await w.effect("part", "http.send@1", connection="web", target="host", args=request, projection=["/status"])
    assert_type(part, Any)
    call: ExtensionInput = {"extension": "ext-desk", "action": "create_ticket", "data": {"summary": "text"}}
    assert_type(await w.effect("ticket", "extension.request@1", connection="lc", target="host", args=call), ExtensionResponse)
    assert_type(
        await w.effect("rejoin", "sensor.rejoin@1", connection="lc", target=sensor["sid"], args=sensor), SensorIsolation
    )

    # A person reads a plan before it is sent, so these need w.intent and w.approval.
    await w.effect("isolate", "sensor.isolate@1", connection="lc", target=sensor["sid"], args=sensor)  # type: ignore[call-overload]
    plan = w.intent("plan", "cases.create@2", connection="cases", target="host", args=case, operation_key="k")
    ok = await w.approval("review", plan, timeout_s=60)
    await w.effect("approved", "cases.create@2", connection="cases", target="host", args=case, approval=ok)  # type: ignore[call-overload]
    await w.effect("undo", "cases.create@2", connection="cases", target="host", args=case, restore={})  # type: ignore[call-overload]
    # Only http.send@1 has an answer of its own form.
    await w.effect("fields", "cases.create@2", connection="cases", target="host", args=case, projection=["/x"])  # type: ignore[call-overload]
