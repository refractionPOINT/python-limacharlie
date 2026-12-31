"""Named like the module of the parent: each project imports its own."""


def label(ctx, inputs):
    seen = ctx.read("entity", {"type": "hostname", "value": inputs["name"]}, key="entity")
    return {"owner": inputs["team"], "site": seen.get("entity_id", "")}
