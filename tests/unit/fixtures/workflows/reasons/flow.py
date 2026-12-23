from limacharlie.workflow import Failed, Flow, NoAnswer, workflow


@workflow
async def reasons(w: Flow, event: dict) -> dict:
    """Calls of each kind, with every handler they can have: which one takes over from a failure?

    The query is over the limit of a step's input when the host is a text of 60 KiB.
    """
    if w.branch("waits", event["wait"]):
        try:
            await w.poll(
                "wait",
                "status",
                args={
                    "path": "/status",
                    "query": {
                        "a": event["host"], "b": event["host"], "c": event["host"],
                        "d": event["host"], "e": event["host"], "f": event["host"],
                        "g": event["host"], "h": event["host"], "i": event["host"],
                    },
                },
                until=lambda answer: answer["json"]["state"] == "done",
                every_s=10,
                timeout_s=30,
            )
        except NoAnswer:
            return {"handler": "no_answer", "reason": "", "attempts": 0}
        except Failed as failure:
            return {"handler": "failed", "reason": failure.reason, "attempts": failure.attempts}
        return {"handler": "none", "reason": "", "attempts": 0}
    try:
        await w.read(
            "ask",
            "status",
            args={
                "path": "/status",
                "query": {
                    "a": event["host"], "b": event["host"], "c": event["host"],
                    "d": event["host"], "e": event["host"], "f": event["host"],
                    "g": event["host"], "h": event["host"], "i": event["host"],
                },
            },
            timeout_s=60,
            retry={"max_attempts": 3, "backoff_s": 1},
        )
    except NoAnswer:
        return {"handler": "no_answer", "reason": "", "attempts": 0}
    except Failed as failure:
        return {"handler": "failed", "reason": failure.reason, "attempts": failure.attempts}
    try:
        await w.activity(
            "work",
            "work",
            {"host": event["host"]},
            retry={"max_attempts": 3, "backoff_s": 1, "on": ["lost", "exception"]},
        )
    except Failed as failure:
        return {"handler": "failed", "reason": failure.reason, "attempts": failure.attempts}
    call = w.intent(
        "describe",
        "http.send@1",
        connection="tickets",
        target=event["host"],
        args={"method": "POST", "path": "/tickets", "json": {"host": event["host"]}},
        operation_key=w.run_id,
    )
    try:
        await w.effect("act", call, timeout_s=60)
    except Failed as failure:
        return {"handler": "failed", "reason": failure.reason, "attempts": failure.attempts}
    return {"handler": "none", "reason": "", "attempts": 0}
