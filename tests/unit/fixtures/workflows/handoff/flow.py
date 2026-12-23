from limacharlie.workflow import Denied, Flow, NoAnswer, workflow


@workflow
async def handoff(w: Flow, event: dict) -> dict:
    who = await w.activity("classify", "classify", event)
    await w.reference("link", "ticket", event["ticket"])
    group = await w.claim("same_user", key=who["user"])
    if w.branch("joined", group["joined"]):
        return {"result": "joined", "detail": group["run_id"]}
    await w.sleep("gather", seconds=120)
    more = await w.collect("take_all", max_items=10, timeout_s=60)
    try:
        reply = await w.signal("wait", "ticket_update", timeout_s=600)
    except NoAnswer:
        return {"result": "no_reply", "detail": event["ticket"]}
    close = w.intent(
        "propose",
        "http.send@1",
        connection="tickets",
        target=event["ticket"],
        args={
            "method": "POST",
            "path": "/tickets/{id}/close",
            "params": {"id": event["ticket"]},
            "json": {"note": reply["note"], "events": more},
        },
        operation_key=event["ticket"],
    )
    try:
        ok = await w.approval("ask", close, timeout_s=600)
    except Denied:
        return {"result": "denied", "detail": reply["note"]}
    except NoAnswer:
        return {"result": "no_answer", "detail": reply["note"]}
    sent = await w.effect("send", close, approval=ok)
    if w.branch("accepted", sent["status"] == 202):
        result = "queued"
    else:
        result = "closed"
    return {"result": result, "detail": reply["note"]}
