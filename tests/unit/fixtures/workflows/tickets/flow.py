from limacharlie.workflow import Failed, Flow, workflow


@workflow
async def open_ticket(w: Flow, event: dict) -> dict:
    """Open a ticket. Without one, page somebody, and fail when that does not work either."""
    try:
        await w.read("owner", "owner", args={"type": "hostname", "value": event["host"]}, timeout_s=30)
    except Failed:
        w.value("no_owner", value=True)
    ticket = w.intent(
        "describe_ticket",
        "http.send@1",
        connection="tickets",
        target=event["host"],
        args={"method": "POST", "path": "/tickets", "json": {"title": event["title"]}},
        operation_key=event["id"],
    )
    try:
        sent = await w.effect("send_ticket", ticket, timeout_s=60)
    except Failed as failure:
        page = w.intent(
            "describe_page",
            "http.send@1",
            connection="pager",
            target="on-call",
            args={"method": "POST", "path": "/pages", "json": {"why": failure.detail}},
            operation_key=w.run_id,
        )
        try:
            await w.effect("page", page, timeout_s=30)
        except Failed:
            raise
        return {"tracked_in": "pager", "why": failure.reason, "status": failure.status}
    return {"tracked_in": "tickets", "why": "", "status": sent.status}
