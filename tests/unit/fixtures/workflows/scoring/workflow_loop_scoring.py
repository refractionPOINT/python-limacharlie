"""Activity of the scoring test project. MODES are set by the runtime_config table."""

CALLS = []


def score(ctx, inputs):
    CALLS.append(inputs)
    owner = ctx.read("owner", {"type": "hostname", "value": inputs["hostname"]}, key="owner")
    mode = inputs["mode"]
    if mode == "explode" or mode == "flaky" and len(CALLS) < 2:
        raise RuntimeError("boom from the activity")
    if mode == "swallow":
        try:
            ctx.read("owner", {"type": "hostname", "value": "other"}, key="second")
        except Exception:
            return {"mode": "swallowed", "owner": "", "score": 0}
    ctx.log("info", "scored", {"mode": mode})
    return {"mode": mode, "owner": owner.get("entity_id", ""), "score": 1 + len(inputs["batch"])}
