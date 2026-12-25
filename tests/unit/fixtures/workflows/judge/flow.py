"""Ask an AI about a command, and stop the adapter that ran it when a person agrees."""

from limacharlie.workflow import Failed, Flow, workflow


@workflow
async def judge(w: Flow, event: dict) -> dict:
    found = await w.activity("words", "words", {"command": event["command"]})
    try:
        said = await w.ask(
            "judge",
            "verdict",
            data={"host": event["host"], "words": found["words"]},
            timeout_s=30,
            retry={"max_attempts": 2, "backoff_s": 5},
        )
    except Failed as failure:
        return {"verdict": "unsure", "why": failure.reason}
    if w.branch("is_fine", said["verdict"] != "malicious"):
        return {"verdict": said["verdict"], "why": said["why"]}
    stop = w.intent(
        "propose",
        "adapter.disable@3",
        connection="lc",
        target=event["host"],
        args={"name": event["host"], "expected_version": "v1"},
        operation_key=event["host"],
    )
    ok = await w.approval(
        "ask",
        stop,
        timeout_s=3600,
        reason="Stop {host}: the AI calls its command malicious. {why}",
        facts={"host": event["host"], "why": said["why"]},
    )
    await w.effect("apply", stop, approval=ok, timeout_s=10)
    return {"verdict": said["verdict"], "why": said["why"]}
