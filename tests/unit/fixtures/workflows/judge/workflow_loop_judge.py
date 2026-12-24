def words(ctx, inputs):
    return {"words": inputs["command"].split()[:20]}
