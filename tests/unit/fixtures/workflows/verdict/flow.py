from limacharlie.workflow import Failed, Flow, NoAnswer, workflow


@workflow
async def wait_for_verdict(w: Flow, event: dict) -> dict:
    """Ask a sandbox every 30 seconds, for 5 minutes, what it thinks of a file."""
    try:
        report = await w.poll(
            "report",
            "sandbox_job",
            args={"path": "/jobs/{id}", "params": {"id": event["job"]}},
            until=lambda answer: answer["json"]["state"] == "done",
            every_s=30,
            timeout_s=300,
        )
    except NoAnswer:
        return {"verdict": "none in 5 minutes"}
    except Failed as failure:
        return {"verdict": failure.reason}
    return {"verdict": report["json"]["verdict"]}
