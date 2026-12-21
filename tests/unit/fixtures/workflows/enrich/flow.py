"""A parent that calls one child workflow."""

from limacharlie.workflow import Flow, workflow


@workflow
async def enrich(w: Flow, event: dict) -> dict:
    """Ask the child who owns the host."""
    host = await w.subflow("lookup", "host-owner", inputs={"name": event["name"]}, timeout_s=600)
    done = w.value("done", {"owner": host["owner"], "rule": trigger.get("rule", "")})
    return done
