"""The scoring logic: plain Python, tested directly and through the flow."""


def score_batch(first: dict, more: list[dict]) -> int:
    """Score a host from its detections: the highest priority plus one per extra detection"""
    detections = [first, *more]
    return max(d["priority"] for d in detections) + len(detections) - 1


def activity(ctx, inputs):
    score = score_batch(inputs["first"], inputs["more"])
    ctx.log("info", "scored", {"score": score, "shadow": inputs["shadow"]})
    return {"score": score, "shadow": inputs["shadow"]}
