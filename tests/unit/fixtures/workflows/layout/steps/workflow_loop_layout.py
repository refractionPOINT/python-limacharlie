def owner(ctx, inputs):
    return {"owner": "team-" + inputs["name"]}


def site(ctx, inputs):
    return {"site": len(inputs["owner"])}
