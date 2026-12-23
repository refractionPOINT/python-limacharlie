"""Activity of the handoff test project."""


def classify(ctx, inputs):
    return {"user": inputs["user"].lower()}
