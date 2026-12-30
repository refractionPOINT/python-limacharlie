from limacharlie.workflow import Flow, workflow


@workflow
async def respond(w: Flow, event: dict) -> dict:
    answer = await w.signal("wait", "go", timeout_s=600)
    change = w.intent(
        "propose",
        "adapter.disable@3",
        connection="lc",
        target=event["name"],
        args={"name": event["name"], "expected_version": "v1"},
        operation_key=event["name"],
    )
    ok = await w.approval("ask", change, timeout_s=60)
    receipt = await w.effect("apply", change, approval=ok, timeout_s=10)
    done = w.value("done", {"note": answer["value"]["note"], "changed": receipt["changed"]})
    return done
