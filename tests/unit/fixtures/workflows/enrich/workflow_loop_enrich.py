def label(ctx, inputs):
    # The child may leave site out: then it is absent here, not None.
    return {"owner": "-".join(["team", inputs["owner"], *([str(inputs["site"])] if "site" in inputs else [])])}
