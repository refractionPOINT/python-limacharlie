"""A parent that calls one child workflow."""

from limacharlie.workflow import Flow, workflow


@workflow
async def enrich(w: Flow, event: dict) -> dict:
    """Ask the child who owns the host, then name the team in this project's own code."""
    host = await w.subflow("lookup", "host-owner", inputs={"name": event["name"]}, timeout_s=600)
    team = await w.activity("label", "label", {"owner": host["owner"]})
    done = w.value("done", {"owner": team["owner"], "rule": trigger.get("rule", "")})
    return done
