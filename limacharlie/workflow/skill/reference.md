# Workflows reference

Every Flow call takes a literal, unique step ID first. `timeout_s` is a literal
integer. The step ID is what you see in run history, the canvas, `run io`,
test failures and suite assertions.

## Values and branches

```python
x = w.value("name", <expression>)          # name a computed value (not awaited)
if w.branch("is_high", event["priority"] >= 4):
    ...
else:
    ...
```

Every branch needs both arms in the plan (an empty arm is allowed). Return
after the `if`.

## Activities: run Python

```python
out = await w.activity("score", "score_entity", {"first": event, "more": batch},
                       timeout_s=30,
                       retry={"max_attempts": 4, "backoff_s": 5, "on": ["lost", "exception"]})
```

- Declared in `workflow.toml`:
  ```toml
  [activities.score_entity]
  entry = "activities.score:activity"
  inputs = "schemas/score_in.json"
  outputs = "schemas/score_out.json"
  reads = ["sensor"]
  timeout_seconds = 30
  class = "small"
  ```
- The entry is `def activity(ctx, inputs)`. `ctx.read(alias, args, key=...)`
  reads a declared projection; `ctx.log(level, message, fields)` logs.
- The third argument is either a dict literal (its keys become the inputs) or
  a value whose fields are the input schema's properties.
- `retry`: try n+1 waits `min(60, backoff_s * 2**(n-1))` seconds. Without
  `on`, only steps the platform lost are retried. `"exception"` also re-runs
  the activity, with the same input, when its code raises. The final failure
  keeps the last traceback summary.

## Reads

```python
host = await w.read("host", "sensor", args={"sid": event["sid"]}, timeout_s=10,
                    retry={"max_attempts": 3, "backoff_s": 2})
```

Reads take no `on`. A failed read fails the step; branch on data, not on
exceptions.

## Effects and approvals

```python
i = w.intent("open_case", "cases.create@1", connection="cases", target=host,
             args={...}, operation_key=event["detect_id"])
ok = await w.approval("approve", i, timeout_s=3600)          # for reviewed operations
receipt = await w.effect("do_open", i, approval=ok, timeout_s=10)
```

`operation_key` makes the effect idempotent. Approval-gated operations
(`quota.sensor_raise@1`, `mail.quarantine@1`, `okta.suspend@1`,
`jira.sync@1`) need `approval=`. `w.on_cancel("undo", intent)` registers a
compensation; `await w.restore("restore", intent, timeout_s=...)` runs one.

## Waiting

```python
answer = await w.signal("wait_human", "answer", timeout_s=86400)   # run signal --name answer
await w.sleep_until("later", event["due_ms"], timeout_s=604800)
```

## Fan-out and children

```python
async def one(w, item):
    r = await w.activity("check", "check_one", item)
    return r

results = await w.map("each", fn=one, items=event["items"], key_pointer="/id",
                      concurrency=8, mode="settled", timeout_s=600)
h = await w.spawn("bg", fn=one, inputs=event, timeout_s=600)
r = await w.join("bg_done", h, timeout_s=600)
r2 = await w.group("inline", fn=one, inputs=event, timeout_s=600)   # spawn + join
c = await w.subflow("enrich", "enrichment", inputs=event, timeout_s=600)
```

`mode` is `all`, `settled` or `quorum` (with `quorum=N`). Children of
`subflow` are declared in `workflow.toml` `children` and pinned by release.

## Keyed starts and `collect`

A start with a `key` (API `key=`, D&R `key:`, webhook `X-Workflow-Key`) goes
to the run that owns `(workflow, source org, key)`, or starts one. `delay`
holds a new run so events coalesce; `flush` makes it due now.

```python
@workflow
async def score(w: Flow, first: Inputs) -> Outputs:
    more = await w.collect("batch", max_items=256, timeout_s=60)
    ...
```

- No `until_ms`: return what is queued now (the usual call after a delay).
- `until_ms=T`: wait until `max_items` are queued, `T` passes or a flush
  event arrives, bounded by `timeout_s`.
- `max_items` ≤ 256, `max_bytes` ≤ 512 KiB.
- `release=True` (default): when the step completes the run stops owning the
  key; later events start a successor. `release=False` keeps it for another
  `collect`. An unkeyed run gets `[]`.
- `trigger.get("key")` and `trigger.get("source_oid")` tell the flow which
  entity and tenant it is batching.

Policy controls: `queue: {max_per_key, max_total, ttl_seconds}`,
`max_events_per_hour`, `max_events_per_source_hour`, `max_active`. Over a
limit the start is refused (`QUEUE_FULL`, `Budget`) and a health event is
emitted; nothing is dropped silently.

## Tables

A table is a Hive `workflow_table` record (columns, `ttl_seconds`, `ttl_from`,
`max_records`) bound by alias in the profile (`tables: {alias: record_name}`),
declared in `workflow.toml` (`[tables] alias = "read" | "write"`) and granted in
the policy (`tables: {alias: read | write}`).

```python
flags = await w.flags("flags", table="runtime_config")            # value or {}
rec = await w.table_get("prev", "entity_scores", trigger["key"])  # {table, key, value?, etag?}
recs = await w.table_read("many", keys=[{"table": "t", "key": "a"}, {"table": "t", "key": "b"}])
res = await w.table_write("save", ops=[
    {"table": "entity_scores", "key": trigger["key"], "op": "merge", "value": {"score": out["score"]}},
    {"table": "counters", "key": "scored", "op": "incr", "column": "n", "by": 1},
])
if w.branch("lost_race", not res["ok"]):
    ...
```

- Ops: `put` (replace), `merge` (shallow upsert), `incr` (number column,
  creates the record), `delete`. Preconditions: `if_etag` or `if_absent`.
  Up to 32 ops over 4 tables, each (table, key) once.
- All or nothing: a failed precondition writes nothing and returns
  `{"ok": false, "conflicts": [{table, key, reason}]}` with reason
  `etag_mismatch`, `exists`, `absent` or `table_full`. Type errors fail the
  step (`table_invalid`).
- A write commits with the step itself, exactly once.
- TTL: default 7 days; `ttl_from: write` restarts it on each write, `create`
  keeps the first expiry; per-op `ttl_seconds` may shorten it. `ttl_seconds: 0`
  never expires and requires `max_records` ≤ 10,000; a write that would add a
  key to a full table returns `table_full`.
- Columns are optional per record; unknown columns are refused. Records are
  at most 8 KiB. Changing `columns` starts a fresh table.
- Hot keys serialize: keep one key under about 10 writes per second, or shard
  a counter by key suffix.

### Flags

Config that must be reviewed and frozen goes in profile `config`. Config that
operators flip goes in a table. The recommended flags table:

```yaml
runtime_config:
  columns: {shadow: boolean, threshold: number}
  ttl_seconds: 0
  max_records: 64
```

Each `w.flags` call reads live and records the value for replay. Read once at
the start to pin a run to one value. Flip one with
`limacharlie workflow records merge --table runtime_config --key flags --set shadow=true`.

## Trigger environment

`trigger["kind"]` is `manual`, `dr`, `webhook`, `schedule`, `key` (a
successor started by leftover events) or `subflow`. `trigger.get("key")`,
`trigger.get("source_oid")` and `trigger.get("rule")` are present when they
apply. Use literal keys only.

## Testing API (`limacharlie.workflow.testing`)

| Name | Use |
|---|---|
| `project(path=".", *, package=None, wheels_dir=None)` | Build once, then `.run(...)` |
| `Project.run(workflow=None, *, inputs, trigger=None, config=None, fakes=None, seed=1)` | One offline run |
| `Fakes(clock_ms=...)` | `reads`, `effects`, `approvals`, `activities`, `signals`, `events`, `tables`, `table_faults` |
| `fakes.events.at(offset_ms, value, flush=False)` | Queue a keyed event |
| `fakes.signals[name] = value`, `fakes.signals.at(offset_ms, name, value)` | Answer `w.signal` |
| `fakes.tables.define(alias, definition)`, `fakes.tables[alias][key] = value` | Seed and inspect tables |
| `Fault(status, code)` | Raise from a fake to fail a read or effect |
| `run.state`, `run.output`, `run.step(id)`, `run.intents`, `run.effects`, `run.logs` | Assertions |
| `run.to_case(ref)`, `write_case(path, run, ref)` | Promote to the JSON suite |

The pytest plugin adds `--workflow-project`, `--workflow-suite`,
`--workflow-case SUITE/CASE` and the fixtures `workflow_project` and
`workflow_fakes`.

## Compile diagnostics

| Code | Fix |
|---|---|
| `await_required` | Await every operation except `value`, `intent`, `on_cancel`. |
| `literal_required` | Step IDs, aliases, keys and table names are literal strings. |
| `unsupported_syntax` | Use named Flow operations; move logic into an activity. |
| `branch_rebinding_unsupported` | Bind a new name inside the branch. |
| `branch_return_unsupported` | Return after the `if`. |
| `return_after_branch_required` | One branch must continue after the `if`. |
| `invalid_retry` | `retry={"max_attempts": N, "backoff_s": B, "on": [...]}`; reads take no `on`. |
| `invalid_group` | `fn=` names another async function in the module. |
| `activity_abi` | `def activity(ctx, inputs)`, no defaults or decorators. |
| `undeclared_read` | List the alias in the activity's `reads`, pass `key=`. |
| `unexpected_file` | Add the file to `include`. |
| `plan_limit` | At most 512 steps and 8 nested scopes. |
| `suite_version` | Suites are version 3. |

## CLI quick reference

```
workflow init | lock | validate | build | stubs | test | graph | publish | render
workflow status get NAME | status list
workflow run start NAME --input-file F [--key K] [--delay 15m] [--flush]
workflow run get|jobs|events|graph|io|signal|cancel ...
workflow queue list NAME        workflow health get NAME | health list
workflow records put|merge|incr|delete|get|list --table T --key K ...
workflow history NAME           workflow rollback NAME --back N | --to SHA
workflow fleet status [--workflow W] [--package P] [--group G] [--oid O ...] [--all]
workflow review list            workflow webhook sign NAME ... [--key K] [--delay S] [--flush]
workflow skill install [--dir .claude/skills]
```

`limacharlie --output json workflow schema OPERATION` prints any request's
exact schema.
