"""Activity of the reasons test project. A test puts its own code in the place of ``work``."""


def work(ctx, inputs):
    return {"found": ctx.read("record", {"lookup": "hosts", "key": inputs["host"]}, key="record")["found"]}
