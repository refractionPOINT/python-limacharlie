from limacharlie.workflow import Flow, workflow


@workflow
async def scoring(w: Flow, first: dict) -> dict:
    flags = await w.flags("flags", table="runtime_config")
    batch = await w.collect("batch", max_items=256, timeout_s=60)
    host = await w.read("host", "sensor", args={"sid": first["sid"]})
    result = await w.activity(
        "score",
        "score",
        {"batch": batch, "first": first, "hostname": host["hostname"], "mode": flags.get("mode", "live")},
        retry={"max_attempts": 3, "backoff_s": 2, "on": ["lost", "exception"]},
    )
    saved = await w.table_write(
        "save",
        ops=[
            {
                "table": "entity_scores",
                "key": first["sid"],
                "op": "put",
                "value": {"score": result["score"]},
                "if_absent": True,
            }
        ],
    )
    if w.branch("stored", saved["ok"]):
        w.value("fresh", True)
    else:
        w.value("existed", True)
    return result
