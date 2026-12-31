from limacharlie.workflow import Failed, Flow, workflow


@workflow
async def open_ticket(w: Flow, event: dict) -> dict:
    """Open a ticket. Without one, page somebody, and fail when that does not work either.

    A run that begins over an hour late pages nobody.
    """
    try:
        await w.read("owner", "owner", args={"type": "hostname", "value": event["host"]}, timeout_s=30)
    except Failed:
        w.value("no_owner", value=True)
    try:
        sent = await w.effect(
            "send_ticket",
            "http.send@1",
            connection="tickets",
            target=event["host"],
            args={"method": "POST", "path": "/tickets", "json": {"title": event["title"]}},
            operation_key=event["id"],
            projection=["/json/error", "/status"],
            timeout_s=60,
        )
    except Failed as failure:
        if w.branch("stale", trigger["late_ms"] > 3600000):
            return {"tracked_in": "nobody", "why": failure.reason, "status": failure.status}
        try:
            # Without an operation_key: once per run.
            await w.effect(
                "page",
                "http.send@1",
                connection="pager",
                target="on-call",
                args={"method": "POST", "path": "/pages", "json": {"why": failure.detail}},
                timeout_s=30,
            )
        except Failed:
            raise
        return {"tracked_in": "pager", "why": failure.reason, "status": failure.status}
    return {"tracked_in": "tickets", "why": "", "status": sent.status}
