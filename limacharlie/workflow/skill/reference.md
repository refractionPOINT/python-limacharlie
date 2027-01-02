# Workflows reference

Every Flow call takes a literal, unique step ID first. `timeout_s` is a literal
integer. The step ID is what you see in run history, the canvas, `run io`,
test failures and suite assertions.

`timeout_s` is required for `approval`, `signal`, `sleep_until`, `collect`,
`map`, `spawn`, `join`, `group`, `subflow` and `restore`. An activity defaults
to its `timeout_seconds` in `workflow.toml`, and `ask` to 60 seconds, its most.
Reads, effects and table steps default to 10 seconds, `extension.request@1` to
160 and `extension.read@1` to 40. `sleep`, `reference` and
`claim` take none.

## `workflow.toml`

```toml
format = 1
name = "score-entity"
entry = "flow:score"                      # module:function
include = ["flow.py", "activities/*.py", "prompts/*.md", "schemas/*.json"]
inputs = "schemas/event.json"
outputs = "schemas/result.json"
config = "schemas/config.json"
suite = "tests/workflow.json"             # not matched by include
runtime = "cpython-3.13-linux-amd64"
target = "linux-amd64"
triggers = ["dr", "manual"]               # dr, manual, schedule, subflow, webhook
effects = ["adapter.disable@3"]           # every operation of a w.effect or w.intent
approvals = ["ask"]                       # every w.approval step ID

[about]                                   # see "What a run is about"
subject = "Score {input.hostname}"

[asks.verdict]                            # see "Ask an AI"
agent = "analyst"                         # a name of your own: the profile binds it to an ai_agent record
instructions = "prompts/verdict.md"
answer = "schemas/verdict.json"
max_output_tokens = 400

[connections.lc]                          # exactly the operations the project uses
adapter = "lc@1"
operations = ["adapter.disable@3", "sensor.get@2"]

[reads.sensor]
operation = "sensor.get@2"
binding = "lc"                            # a connection
projection = ["/hostname"]                # the only fields the code sees
max_calls = 1                             # per step, 1 to 8
# paths = ["/v2/users/{id}"]              # http.get@1 in an activity: see "Calls to another service"
# entries = ["search_devices"]            # http.query@1 in an activity: see "Searches that are sent as a POST"

[tables]
entity_scores = "write"
runtime_config = "read"

[activities.score_entity]                 # see "Activities"
```

Lists are sorted. What is declared must be used and what is used must be
declared, or the build refuses the project with `invalid_package`.

Schemas are a closed subset of JSON Schema: `type`, `properties`, `required`,
`additionalProperties`, `items`, `enum`, `maxItems` and `maxLength`. Every
object, nested ones too, needs `properties` and `"additionalProperties":
false`; every array needs `items`. Anything else is refused as
`invalid_package`, with the file and the JSON pointer.

Only the inputs of an activity may have open objects, below the top level: `{"type": "object",
"additionalProperties": true}`. Use one for the entries of a settled map, or for
`failure.get("response", {})`. What it declares is still checked. Its content comes from
outside: read what you need from it, and return that.

## What a run is about

```toml
[about]
subject = "Isolate {input.hostname} for {trigger.rule}"
sensor = "input.sid"
detection = "input.detect_id"
case = "input.case_number"
```

People see the subject in the list of runs and on approvals, and find the run by it.
The events of the run in the `deployment` stream have it too.

- A place in the subject is `{input.FIELD}`, `{trigger.key}` or `{trigger.rule}`. The field is a text or a
  whole number at the top level of the input schema. The other three name one such value, without braces.
- The subject has at most 160 bytes, and a value at most 100: longer ones are cut. Characters that
  cannot be seen are taken out of a value.
- When a value of the subject is missing, the run takes the next that it has: the subject of its parent
  run, the host of the event that started it, or its key. A missing value never fails a run.
- Everybody who can see runs sees the subject. A field with the name of a secret is refused.
- In a test, `run.subject` and `run.about`. `cause={"sid": ..., "hostname": ..., "detect_id": ...}` of
  `Project.run` is the event of a start of kind `dr`: the flow does not see it, `about` does.

## Values and branches

```python
x = w.value("name", <expression>)          # name a computed value (not awaited)
if w.branch("is_high", event["priority"] >= 4):
    ...
else:
    ...
```

A side may `return`, which ends the flow there. When both sides do, nothing may
follow the `if` (`unreachable`). A name that both sides assign, or that the only
side that goes on assigns, has its value after the `if`:

```python
if w.branch("is_vip", user["vip"]):
    team = "tier2"
else:
    team = "tier1"
opened = await w.effect("open_case", "cases.create@2", connection="cases", target=team, ...)
```

A side may also assign a name again that was assigned before the `if`:

```python
severity = "medium"
if w.branch("on_server", host["kind"] in ["server", "domain_controller"] and user is not None):
    severity = "high"
opened = await w.effect("open_case", "cases.create@2", connection="cases", target="soc", args={"severity": severity, ...}, ...)
```

An `except` handler cannot do that (`branch_rebinding_unsupported`).

- `and`, `or` and `not` take conditions: true or false. Any other value fails the run, and one written in
  the code is refused. `and` and `or` stop at the first side that decides, so
  `event.get("user") is not None and event.user.vip` reads `vip` only when there is a user.
- `x in [...]` and `x not in [...]` take a list written there, of 1 to 64 texts, numbers, `True`, `False` or `None`.
- `rows[0]` reads a fixed place of a list, counted from the start. An empty list fails the run: check it before.
- `True` is not equal to 1, nor `False` to 0.
- An optional field in the answer of an operation is read with `.get`, also after a check that it is there.

Read an optional field with `.get`: `flags.get("shadow", False)`. The key and
the default are literals, and the default is None when you leave it out.
`x["key"]` and `x.key` fail the run when the key is absent. The history of the
run (`workflow run events`) and `run.detail` in a test name the missing value:
"`/key` of `input` is missing."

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
  reads a declared projection. `args` is JSON. A number past 9007199254740991 in it
  fails the step with `number_too_large`, without a retry: send a large ID as text.
- `class` is the size of the sandbox: `small` (1 GiB of memory, half a core), `standard` (2 GiB, one core) or `large` (4 GiB, two
  cores). `small` may use up to one core while there is room, so the same code can take twice as long in another run: set
  `timeout_seconds` for half a core.
- `ctx.log(level, message, fields)` logs. The level is `debug`, `info`, `warning`
  or `error`, and the message at most 16384 bytes. `fields` has at most 64 texts,
  numbers, booleans or None: no lists or dicts. A field name is at most 64
  bytes and doesn't say that it holds a secret (`password`, `api_key`,
  `token`...). Message and fields are at most 32768 bytes together. A call that
  breaks this fails the activity.
- One attempt makes at most 65 `ctx.read` and `ctx.log` calls together: log a
  summary, not a line per item. At most 16 are reads, also of the same key.
- An activity cannot write files, also not in `/tmp`. Opening a file to write,
  create, truncate or append fails with `PermissionError`, and so does a library
  that writes a cache or a temporary file. Keep data in memory and return it, and
  keep state between runs in a table. Reading the files of the package works. A
  test refuses it in the same way while the activity's own code runs: fakes,
  fixtures and tests can write files.
- An activity has no network and one thread: a connection, the lookup of a host
  name, a thread, `asyncio` and another program fail, in a test with the same errors as on
  the platform. Call a service with `http.get@1`, `http.query@1` or `http.send@1`.
- `object_id` is reserved: no key of an activity's input or output has that name,
  at any depth.
- `ctx.clock` is the time in epoch ms at which the step was scheduled, and
  `ctx.random` a `random.Random` with a seed of its own for every run, step and
  item. Use them instead of `time`, `datetime.now` and `random`: a replay gets the
  same time and numbers. A retry of the step gets the same numbers too.
- `ctx.utc()` is that time as `2026-12-30T05:40:12Z`, and `ctx.utc(ms)` another moment, such
  as a `last_seen_ms`.
- `ctx.printable(text, max_bytes=None, quote=False)` is for text of others that people will read, such as a
  hostname or a command line in a case. Each character that nobody sees or that turns
  the text around becomes a space. The result is one line, or with `quote=True` every line behind `> `.
  With `max_bytes` (a whole number, at least 16) a longer one is cut to that many UTF-8 bytes and ends in `(cut)`.
  **It removes characters, nothing more:** Markdown and links in the text still work.
- `timeout_s` of a call is at most the `timeout_seconds` declared here, which is
  at most 120: to give a step longer, raise both. The `inputs` schema is an
  object; `outputs` can have any type.
- `key` names the read within the step: a retry of the step reuses the
  result it already has, so a key always has the same `args`. At most 8 keys, and
  `max_calls` per alias. A failed read ends the attempt and cannot be caught.
- The third argument is either a dict literal (its keys become the inputs) or
  a value whose fields are the input schema's properties, such as the `item`
  of a map. A field the value lacks stays absent in `inputs` (it is not None)
  when the schema doesn't require it, and fails the run when it does.
- `retry`: try n+1 waits `min(60, backoff_s * 2**(n-1))` seconds. Without
  `on`, only steps the platform lost are retried. `"exception"` also re-runs
  the activity, with the same input, when its code raises. The final failure
  keeps the last traceback summary.

### Python packages

```
limacharlie workflow deps add pydantic 'pandas>=2' --project NAME   # or -r requirements.txt
limacharlie workflow deps fetch --project NAME                      # after a git clone, in CI
```

`deps add` chooses exact versions for the sandbox (CPython 3.13 on Linux x86_64), locks them with everything that they
need, and puts the wheels in the folder `wheels`, where the other commands find them. Commit `pyproject.toml`,
`pylock.toml` and `workflow.lock`, not `wheels`. `pyproject.toml` takes only exact versions and no extras: `deps add`
takes a range or `requests[socks]` and writes what the service wants. For a private wheel use
`deps add shared-code --no-index --find-links DIR`: with an index a stranger's package of that name could come instead.
`workflow test` installs the locked versions by itself, into a folder that only the tests see (`packages_dir` in its result).
Never install them into the Python of limacharlie. `pytest` started by hand needs `--workflow-packages PACKAGES_DIR`.

The service builds no source code. For a package without a wheel for the sandbox, `deps add` says so by name: take
another package. An activity has no network and writes no files, so `requests` or `boto3` installs and cannot connect:
see "Calls to another service".
Folders named `tests` of the packages are left out of the build, with the warning `tests_left_out`. A step that needs a file
from one passes a test here and fails on the platform with the `detail_code` `not_in_package`: copy what it needs into the project.
`matplotlib` works from 3.11 on: an earlier version starts a thread when it is imported, which the sandbox refuses.

## Reads

```python
host = await w.read("host", "sensor", args={"sid": event["sid"]}, timeout_s=10,
                    retry={"max_attempts": 3, "backoff_s": 2})
```

`operations.md` lists the operations, their fields and why they refuse. Reads take no `on`.
A failed read fails the step; branch on data, not on
exceptions.

### Ask until it is ready

```python
from limacharlie.workflow import Flow, NoAnswer, workflow

try:
    report = await w.poll("wait_for_verdict", "sandbox_job", args={"path": "/jobs/{id}", "params": {"id": job}},
                          until=lambda answer: answer["json"]["state"] == "done",
                          every_s=30, timeout_s=1800)
except NoAnswer:
    return {"verdict": "none in 30 minutes"}
```

- It works for every declared read, and its value is the first answer that meets the condition.
- `until` is a `lambda` of one name with a condition as in an `if`. It sees that answer (its
  projection) and what the flow has, and calls no Python. A field that the answer lacks, or that has another type,
  means not ready.
- `every_s` (5 to 86400) is the time from an answer to the next check, and `timeout_s` is for all
  checks together: longer than `every_s`, and at most 1000 checks. Both are numbers in the source. There is no `retry`.
- A check that got no answer, or a 429, is made again at the next one. Any other refusal, such as a
  4xx, fails the step at once: `except Failed`.
- When the time passes, the step is `timed_out` with the reason `not_ready`, or `unknown` when no
  check got an answer. `except NoAnswer` takes both, and without it `except Failed` does.
- Each check is one provider call of the run's limit (4096, or what the policy says).

## Ask an AI

```python
try:
    said = await w.ask("judge", "verdict", data={"host": event["hostname"], "command": event["command"]},
                       timeout_s=60, retry={"max_attempts": 3, "backoff_s": 5})
except Failed as failure:
    return {"verdict": "unsure", "why": failure.reason}
if w.branch("is_bad", said["verdict"] == "malicious"):
    ...
```

`w.ask` sends one question to an AI agent of the organization (a record of the hive `ai_agent`) and gives
the flow an answer in the form of your schema. It uses the provider, the key and the model of that record.
The AI has no tools and does not remember the last question.

- `[asks.ALIAS]` in `workflow.toml` names the agent, the file with the instructions, the schema of the
  answer and `max_output_tokens` (at most 32768). Both files must match `include`. The instructions are UTF-8
  text of at most 16384 bytes. The schema has at most 8192 bytes and describes an object. Every field is in
  `required`, a text has `maxLength` or `enum`, and a list `maxItems`. Use `enum` for a value that a branch
  compares.
- `data` is an object of at most 65536 bytes. What changes from run to run goes there, never into the
  instructions. The answer has at most 16384 bytes.
- **The answer is an opinion.** `data` holds text that an attacker can write, and that text can talk the AI into
  an answer. Say in the instructions that the data is untrusted, keep the choices few, and put a
  `w.approval` before an action that hurts when the answer is wrong. The approval, the run and the
  release review show that an AI was asked.
- With `retry`, a question is asked again when it got no answer, and also after `ai_unavailable`, `ai_answer_invalid`
  and `rate_limited`. Every attempt costs tokens.
- `except Failed` catches every refusal below. `except NoAnswer` takes only a question that was lost.
  Write one of them: a provider is sometimes down, and a flow without a handler then fails.
- The profile binds the agent: `"agents": {"analyst": "soc-analyst"}`. The policy needs an `identity` whose
  key has `ai_agent.exec`, `"ai_agents": ["soc-analyst"]` and `"limits": {"ai_tokens": 40000}`, the most tokens
  that one run may use. Before a question goes out, the service counts one token for each byte that it sends
  (your instructions, the schema, the data and the prompt of the record), 2048 more, and `max_output_tokens`.
  A question that does not fit in what is left fails with `ai_limit_reached`. `workflow policy draft` writes a start.
- The release pins the agent's record. When somebody changes it, the next start makes a new release that uses it. With
  `require_review` that release waits for an approval first, so a reviewed flow never gets another model unseen.

| `reason` | What happened |
|---|---|
| `ai_unavailable` | The provider did not answer in time, or had an error |
| `rate_limited` | The provider was busy for as long as the step could wait |
| `ai_answer_invalid`, `ai_answer_cut` | The answer does not fit the schema, or ended at `max_output_tokens` |
| `ai_refused` | The model declined to answer |
| `ai_limit_reached` | `limits.ai_tokens` of the policy |
| `ai_key_rejected`, `ai_request_refused` | The provider refuses the record's key, or its model or request |
| `agent_not_found`, `agent_disabled`, `agent_changed`, `access_denied` | The record is gone, off, another one than the release has, or the key may not use it |

No test and no suite asks a real AI. `fakes.asks["verdict"]` is the answer, or a function of `data`:

```python
fakes.asks["verdict"] = lambda data: {"verdict": "malicious", "why": "It hides a download."}
```

Test the flow with an answer that is wrong, and with a function that raises
`Fault("failed", "ai_answer_invalid")`.

## Effects and approvals

```python
opened = await w.effect("open_case", "cases.create@2", connection="cases", target=event["hostname"],
                        args={"severity": "high", "summary": summary["text"]},
                        operation_key=event["detect_id"], timeout_s=30)
```

One call names the step, the operation and all that it needs, and returns the result. The operation is a literal.
`operation_key`, `callback`, `projection` and `timeout_s` (10 seconds without it, 160 for `extension.request@1`) can be left out.

`operation_key` makes the effect idempotent: the same request under the same key is sent once and gives the same answer,
also in another run of the workflow. Another request under that key ends with `operation_conflict`. **Without a key the
action is done once per run**, for the key is then `w.run_id`. A workflow that starts twice for one detection acts twice
then: for once per detection, give the detection's ID. A key has to name one action, so the build refuses a missing one
with `shared_key` when the run could use its ID twice for one operation:

- The step runs for each item of a `w.map`, or its function is started from more than one place.
- Another step of the same operation has no key either, or has `operation_key=w.run_id`. This also counts on two sides of
  a branch.

Give such a step an ID of the item, or a word for the action and the ID (`page/<ID>`). A flow cannot join texts: let an
activity make that key. All `http.send@1` of a workflow are one operation, also to different services, so
the same key for two services ends with `operation_conflict`: put a word for the service into each.

An action that a person approves is a plan first, because they read it before it is sent:

```python
plan = w.intent("plan", "sensor.isolate@1", connection="lc", target=event["sid"],
                args={"sid": event["sid"]}, operation_key=event["detect_id"])
ok = await w.approval("approve", plan, timeout_s=3600,
                      reason="Isolate {host}: {count} files were renamed in a minute.",
                      facts={"host": event["hostname"], "count": judged["count"]})
receipt = await w.effect("isolate", plan, approval=ok, timeout_s=60)
```

Any operation can be asked for like that. `w.intent` is only for a plan that something besides its one effect uses, such as an
approval, or a second send. Without one the build refuses it with `separate_intent`: write the action in `w.effect` itself.
The plan of a one-call step `open_case` is the step `open_case_intent`, which `workflow graph` and a run's history show.
No other step can have that ID.

`reason` tells the person why the run asks. It is a literal of at most 300 bytes, and data comes in only
through `facts`: at most 8, each a text, a number or a boolean. A value is cut at 100 bytes and shown in quotes, so it
cannot pass for your words. Each fact is named in the reason, and each `{place}` has a fact. Write `{{` and `}}` for
braces. In a test, `run.step("approve").approval_reason` is the text that the person reads.

A case of `cases.create@2` holds a detection when you give what the flow knows of it, by these names:

```python
args={"summary": summary["text"], "detection": {"detection_id": event["detect_id"], "cat": event["cat"],
      "sid": event["sid"], "hostname": event["hostname"], "priority": event["priority"]}}
```

`detection_id` and `cat` are required; `source`, `sid`, `hostname` and `priority` can be left out. The case shows the
detection as you gave it, and nobody compares it with the stored one. Without a `severity` the case takes the one that
fits the `priority`, else `low`. When a case holds the detection already, the answer is that case
(`receipt.outcome` is `existing_detection`), and with several of them the step fails with `ambiguous_detection`.

`detection.get@1` returns in `detect` what the rule matched, `{"event": {...}, "routing": {...}}`. An event of more than
48 KiB is left out, and `detect_omitted` says `too_large`. So read it with `.get("detect")` in an activity. A
`projection` with `/detect` needs `/detect_omitted` too, or `workflow validate` refuses it.

Approval-gated operations
(`quota.sensor_raise@1`, `mail.quarantine@2`, `mail.quarantine_copies@2`, `cases.merge@2`, `okta.suspend@1`,
`jira.sync@1`, `sensor.isolate@1`) need `approval=`. So do `cases.note@2` with a `public`
note and `sensor.tag@1` with a tag that starts with `acl:` or `lc:`, or when these are
computed. LimaCharlie stores tags in lower case: adding `Vip` gives `vip` in the result,
and a fake that answers with `Vip` is refused. The `target` of an effect on a sensor, a case or a channel equals the `sid`,
`case_number` or `channel` in its `args`. That of `mail.quarantine_copies@2` is the `group_id`, and its
`operation_key` is the `event_id` in its `args`. A denied or late approval ends the run
(`blocked` or `timed_out`), unless the flow catches it (below). After a denial the same
action can no longer be asked for or sent in that run or its children: the step fails with
`denied_by_person`. It stays the same action with another version of what you read, with another
`operation_key`, and through another connection of a LimaCharlie service. For an outside service another
account is another action; a test takes each connection name for one account. The approver is a user or an org API key with
`workflow.approve`, also who started the run or gave it input. `approvers` in the policy names who may decide, when not
everybody with the permission should. With several votes a user's API keys count as that user; an org API key is its own person.

An approval can stay open for hours, so some operations take the version of what you read and refuse when it is
another one by then. Nothing is changed in that case.

| Operation | What you give | The refusal |
|---|---|---|
| `cases.update@2` | `expected_last_updated_at`: `last_updated_at` of `cases.get@1` | `case_changed` |
| `cases.merge@2` | the same for the target, and in `sources` for each case that is merged into it | `case_changed`, or `case_got_detections` when only detections were added |
| `adapter.enable@3`, `adapter.disable@3` | `expected_version`: `version` of `adapter.get@1` | `adapter_changed` |
| `mail.quarantine@2` | `expected_updated_at`: `updated_at` of `mail.message@2` or `@3` | `message_changed` |
| `mail.quarantine_copies@2` | `decided_on`, see below | `message_changed` |

Copy each version exactly as it was read, and read after the workflow's own last write to that object: a note moves the
version of a case too. A switch answers without the new version, so a flow that turns an adapter off and on again reads
`adapter.get@1` in between. After such a refusal read again, decide again, ask for a new approval, and use a new
`operation_key`, for example one with the version in it: the old key with other `args` ends with `operation_conflict`.

`mail.quarantine_copies@2` also takes `decided_on`: the `msg_uuid` and `updated_at` of the message whose verdict you
read. `mail.copies@1` lists no verdicts and is read later. If the list does not have that message at exactly that
version, the run ends at the `w.intent` with `decision_outdated`. Nobody is asked and nothing is sent, in a deployed run
and in a test, where `run.detail` says why. No `try` goes around `w.intent`. A changed message is a normal case: let
the activity that prepares the arguments compare the two versions, and branch on it. Read the message again when they
differ, or ask a person. In a `map` with `mode="settled"` only that item fails, with the reason `decision_outdated`.

A cancel, a stop, a revocation and the deadline of the run take nothing back. A step that would reconnect a host
later does not run any more, so the host stays isolated until someone reconnects it. `w.on_cancel("undo", plan)`
and `await w.restore("restore", plan, timeout_s=...)` are for a plan with `restore`, which no operation of
today's catalog takes.

## When nobody answers, or a person denies

```python
from limacharlie.workflow import Denied, Flow, NoAnswer, workflow

try:
    ok = await w.approval("ask", i, timeout_s=3600)
except Denied as denial:
    return {"result": "denied", "by": denial["denied_by"]}
except NoAnswer:
    return {"result": "no_answer", "by": ""}
receipt = await w.effect("do_it", i, approval=ok)
return {"result": "done", "by": ok["approved_by"][0]}
```

- `ok["approved_by"]` lists all who approved, in the order of their votes. In `except Denied as denial:`,
  `denial["denied_by"]` is who denied, and `denial["approved_by"]` lists who had approved before that. A name is
  `user:<user ID>` or `apikey:<key ID>`, never an email address: the same that `workflow run events` shows as `decided_by`.
- Pass `ok` itself to `approval=`. No other value is an approval: not a name in it, not a copy, not an object that the
  flow makes.

- The `try` has exactly one awaited step. `except Denied:` is for `w.approval` only.
  `except NoAnswer:` is for `w.approval`, `w.signal`, `w.collect`, `w.subflow`, `w.poll`, a `w.read` or `w.ask` that
  stays without an answer after its retries, and an effect with a callback. It takes no `as`:
  nobody answered, so there is nothing to read. There is no `else` or `finally` (`invalid_try`): steps
  after the `try` run on both paths, and none of them runs after a cancel.
- The name that the step assigns has no value in a handler. After the `try` it has one only
  when every handler returns (`unanswered_name`, `handler_name`).
- A step that fails still ends the run, unless you catch that too: see the next section.
- In a test, `fakes.approvals["ask"] = False` is a denial and `Fault("timed_out")` no
  answer. `run.step("ask").branch` is then `"denied"` or `"timed_out"`. `user:approver-1` decides, and with a
  quorum `user:approver-2` and so on approve too. To name others, use
  `Answered(True, by=["user:ana", "user:bo"])`, or `Answered(False, by=["user:ana", "user:bo"])` when `bo` denies after
  `ana` approved.

## When a step fails

```python
from limacharlie.workflow import Failed, Flow, workflow

try:
    await w.effect("open_ticket", "http.send@1", connection="tickets", target=event["host"],
                   args={"method": "POST", "path": "/tickets", "json": {"title": event["title"]}},
                   operation_key=event["detect_id"], timeout_s=60)
except Failed as failure:
    await w.effect("tell_soc", "notify.person@2", connection="feedback", target="soc",
                   args={"channel": "soc", "text": failure.detail}, timeout_s=30)
    raise
```

- `Failed` goes around one awaited `w.activity`, `w.read`, `w.ask`, `w.poll`, `w.effect`, `w.map`, `w.group`,
  `w.join`, `w.subflow`, `w.reference`, `w.flags` or table step. `retry` runs first.
- `raise` alone, as the last statement of the handler, ends the run as `failed` with the step and
  the reason of the failure. Without it the run goes on, and ends as `completed` with
  `handled_failures`.
- `failure` has `step`, `reason` (a code), `status` (of HTTP, else 0), `detail` (one sentence
  without foreign text, good for a message) and `attempts`. `failure.get("response", {})` is
  what a service answered with `http_refused`, or an extension with `extension_refused` (`run io` shows it too), and
  `failure.get("merged_into", 0)` the case of
  `case_merged`. To treat one reason in another way:
  `if w.branch("gone", failure.reason == "sensor_not_found"):`.
- **It catches what is over, and not what is uncertain.** An `http.send@1` that is refused (4xx) or
  never left is caught. One that times out, loses its connection or gets a 5xx may have done what
  you asked: no handler runs, and the run waits for a person.
- Never caught: a denial, a cancel, the deadline of the run, a permission that was taken away, a
  limit of the policy, and a mistake in the flow such as a missing field.
- A read without `except NoAnswer` also comes here when it got no answer.
- After a refusal with a reason the same action may go out again under its `operation_key`: nothing
  was done. Another action needs its own key (`reused_key`).
- After the `try`, the name has a value only when every handler returns. To go on with a default
  value, put the `try` in a function that returns on both paths and call it with `w.group`.
- In a test, `Fault("failed", "not_sent")` in a fake makes the step fail.
  `run.handled("open_ticket")` is what the handler got, or None. `workflow test` names the
  handlers that no test or case ran.
- The policy's `monitor: {failures: true, channel: ...}` tells a channel about a run that failed.
  It covers what no handler catches, so set both. `approvals: true` there tells it that a run
  waits for a person's approval.

## Calls to another service

`http.get@1` is a read, `http.send@1` an effect. Both go through a connection of the adapter
`http@1`, whose `workflow_connection` record has the host and the credential. A search that the service wants as a `POST`
is a read too, with `http.query@1`: see "Searches that are sent as a POST".

A service that gives an app a client ID and a secret, and wants a short-lived access token with each
call (Microsoft Graph, CrowdStrike, ServiceNow, Zscaler), needs `kind: oauth2`. The platform gets and
renews the token. The secret is `{"client_id": "...", "client_secret": "..."}`:

```yaml
host: graph.microsoft.com
kind: oauth2
secret: hive://secret/graph-app
token_url: https://login.microsoftonline.com/<tenant ID>/oauth2/v2.0/token
scope: https://graph.microsoft.com/.default
```

`token_params` has more fields that the token service wants (`audience`, `resource`, `member_cid`), and
`client_auth: basic` sends the ID and the secret in the `Authorization` header instead of the body. List
the host of `token_url` in the policy's `http_hosts` too. `limacharlie workflow connection check` signs in and says what
is wrong. A step that cannot sign in ends with nothing sent, and its `detail` says why.

A service that takes a signature in place of a secret (Okta, Microsoft Entra ID) needs `client_auth: private_key_jwt` in the
record, also of `kind: oauth2`. The platform signs with the private key and never sends it. The secret is then:

| Service | The secret |
|---|---|
| Okta | `{"client_id": "...", "private_key": "...", "key_id": "..."}`, with the ID that Okta gave the public key |
| Microsoft Entra ID | `{"client_id": "...", "private_key": "...", "certificate": "..."}`, with the certificate that is registered for the app |

- `private_key` is PEM text without a passphrase, with `\n` for each line break in the JSON: RSA with 2048 to 4096 bits, or EC
  with the curve P-256. A certificate needs an RSA key.
- Use `key_id` or `certificate`, not both. The names of the fields are lower case, and no other field is taken.
- In a secret of any `oauth2` connection a `scope` is refused: it belongs in the record.

AWS and Google Cloud have kinds of their own. The platform signs each request, and no code of the workflow sees the key:

```yaml
host: ec2.us-east-1.amazonaws.com
kind: aws                         # the secret is {"access_key_id": "...", "secret_access_key": "..."}
secret: hive://secret/aws-reader
service: ec2                      # the name that AWS signs with
region: us-east-1
role_arn: arn:aws:iam::123456789012:role/reader   # optional, with external_id when the role asks for one
```

```yaml
host: compute.googleapis.com
kind: google_service_account      # the secret is the whole key file of the service account
secret: hive://secret/gcp-reader
scope: https://www.googleapis.com/auth/cloud-platform
```

`subject` names the user that a Google service account acts as (domain-wide delegation). With a role, list
`sts.<region>.amazonaws.com` in the policy's `http_hosts` too, and for Google `oauth2.googleapis.com`.

- Most services of AWS take the action from the request and not from its path. Write it as fixed text, once: `Action` in `query`
  or `form`, or the header `X-Amz-Target`. `http.get@1` takes only actions that begin with `Describe`, `Get`, `List`, `Lookup`,
  `Search` or `BatchGet`. The code of an activity can't choose an action: make such a call in a step of the flow.
- A call whose answer is a credential, such as a new access key or the value of a stored secret, is refused.
- An answer in XML, as EC2 and IAM give it, arrives as `text`. Read it in an activity with `xml.etree.ElementTree`.

```python
sent = await w.effect("close", "http.send@1", connection="tickets", target=ticket["id"],
                      args={"method": "POST", "path": "/tickets/{id}/close", "params": {"id": ticket["id"]},
                            "json": {"note": "done"}}, operation_key=ticket["id"])
```

- `method`, `path`, and the names in `params`, `query` and `headers` are literals. Data fills only
  the values of these three, and the body (one of `json`, `text` and `form`). A value of `params` becomes one part of the path. When it is
  empty, has a `/` or `\` in it, or makes the part `.` or `..` (alone or before a `;`), the
  step fails with `invalid_request`, and nothing is sent. Write a fixed slash as `%2F` in the
  path: `/projects/{group}%2F{name}`. The path is ASCII: percent-encode other characters.
- `form` sends an HTML form (`application/x-www-form-urlencoded`), as Twilio, Slack and many token services want it:
  `"form": {"to": event.to, "tag": ["a", "b"]}`. It is a dict of 1 to 256 fields, each a text or a list of 1 to 256 texts,
  which repeats the field. Write a number as text: `f"{n}"`. The encoded form is at most 64 KiB. The platform sets the
  `Content-Type` header, for `json` and `text` too: leave it out.
- The value of a header is printable ASCII, at most 1024 bytes, and with anything else in it the step fails with
  `invalid_request`. A header whose name has `access-key` in it or looks like a credential takes only fixed text.
  A value from an event can choose the account that the service acts for (`X-Account-Id`): check it in the flow first.
- `http.send@1` can write only what has not changed: `"headers": {"If-Match": user.etag}`. A service that has another
  version answers 412, and the step fails with `http_refused` and `failure.status` 412. `If-Match` takes one version in
  double quotes, which are a part of it (`"33a64df5"`), never a list or `*`. When the service gives the version without
  them, let an activity add them. `If-Unmodified-Since` takes a date that the service gave, in the form
  `Thu, 24 Dec 2026 08:00:00 GMT`. Use one of the two, and put the version into the `operation_key`. A service that does
  not know the header writes without a check, so look it up in its documentation. A flow gets the body of an answer and
  not its headers, so the version has to be in a body.
- An activity that uses `ctx.read` with `http.get@1` declares the paths it may ask, sorted, in
  `[reads.x]`: `paths = ["/v2/users/{id}"]`. It passes one of them as `path`, with its `params`.
- The answer has `status` and the body in `json` or `text`, or in `omitted` why there is none. `invalid_json` there is a
  body that the service calls JSON and that is none.
  A 404 of `http.get@1` is an answer, not a failure. Another 4xx fails the step with
  `http_refused`. In a test:
  `Fault("failed", "http_refused", response={"status": 409, "json": {...}})`.
  Of a refused read you get `status` and what its `projection` selects.
- A number past 9007199254740991 in the `json` of an answer arrives as text with the digits that the
  service sent, so an ID can be a number in one answer and text in the next. Where it can be large, compare
  it in an activity, with `str(x["id"])` on both sides. A fake that answers with such a number gives the flow the same text.
- A 408, 429 or 5xx is no answer: `http.get@1` is tried again (`retry`), and then fails with `unknown`.
  `except NoAnswer` takes that as it takes a silence. Without it the step is `failed`, and
  `failure.status` is the status. After a silence at the end it is `timed_out`, with the status 0.
  In a test: `Fault("failed", "unknown", response={"status": 500})`.
- `await w.effect("close", "http.send@1", ..., projection=["/json/id", "/status"])` gives the flow only these
  members, 1 to 32 of `/status`, `/content_type`, `/text`, `/omitted`, `/json` and what is below
  `/json`. `omitted` is always there when the body is not. Read one that may be missing with `.get`. `capture_fields` can then name them
  (`send_close.json.id`), which makes the replay complete. Of a refusal, `response` has the status and
  the named members: name the service's error field too if a handler reads it. A fake returns the
  whole answer.
- A credential in the `json` of an answer is withheld: a text, a number or a list under a name that ends with `password`,
  `passwd`, `passphrase`, `secret`, `authorization`, `token`, `jwt`, `api_key`, `access_key`, `private_key` or `secret_key`, in any spelling. Page marks
  such as `next_token` stay, and so do `true`, `false`, `null` and `""`. `withheld_fields` in the answer names the places
  (`/json/items/*/secret`), and `withheld_more` says that there were more. Neither goes into a `projection`.
  A fake returns the whole answer, and the test withholds the same fields.
- To use such a field, name it: `projection=["/json/id", "/json/token"]`. One inside a list of objects can't be named. The
  value can go to other steps, to activities, to child workflows and into another HTTP call. A reviewer sees that the workflow
  reads it, and everything that people read has `[redacted]` in its place. No operation of LimaCharlie gets it: a message or
  a note has `[redacted]` there, and a table row, a tag, a lookup key, a query or an `operation_key` with it ends the step as
  `blocked` with the reason `credential_in_data`. So a token can't be kept in a table for the next run: get a new one in
  each run, or let a connection of kind `oauth2` sign in.
- A 429 to an `http.send@1` means that nothing was done. The platform waits as `Retry-After`
  says and sends the same request again, under the same approval, until the step's `timeout_s`. Give the
  step a long one, such as `timeout_s=900`. When the time is over it fails with `rate_limited`. A fake
  of `rate_limited` is that end: a test does not wait.
- A `Retry-After` holds up every call of the organization through that connection. A step that waits
  for it, or ends `capacity_busy` because its `timeout_s` was shorter, has the `detail_code`
  `service_asked_to_wait` and the time in `detail`. `timeout_s=300` fits most services.
- An `http.send@1` without an answer has an unknown outcome and waits for a person, unless the
  connection names an `idempotency_header`: then the platform sends it again by itself.

### Searches that are sent as a POST

Many services take a search as a `POST`. With `http.send@1` it would need an approval or a grant for a write. `http.query@1`
makes it a read: nobody approves it, and it is sent again when no answer comes. So a write that is declared as a read by
mistake can happen without approval, and more than once. The platform can't notice that. Give the key read permissions only.

The connection's record declares each of these reads, and a step only names one:

```yaml
host: api.vendor.example
kind: bearer
secret: hive://secret/vendor
reads:
  - name: search_devices
    path: /v1/{tenant}/devices/search
    query:
      api-version: {value: "2026-06-01"}   # always sent
      cursor: {free: true}                 # a step may give it
    fixed: {scope: endpoints}              # members of the body that are always sent
    free: [filter, limit]                  # members of the body that a step may give
```

```python
page = await w.read("devices", args={"entry": "search_devices", "params": {"tenant": "acme"},
    "json": {"filter": text, "limit": 100}})
```

- `entry` is text in quotes. `params` has exactly the places of the path. `query`, `headers` and `json` have only names that the
  entry leaves free. An entry with `body: form` takes `form` in the place of `json`. The answer and its failures are those of `http.get@1`.
- An activity that uses `ctx.read` with it lists the names that it may ask, sorted, in `[reads.x]`:
  `entries = ["search_devices"]`. A read that only the flow uses has no `entries`.
- For AWS, `action` names the operation, such as `DescribeInstances`, or the whole `X-Amz-Target`. The service refuses an entry
  that isn't surely a read, when the record is saved, and says why. Use `http.send@1` for such a call.
- Put versions, dates and words such as `on` in quotes: YAML takes `2026-06-01` for a date and `010` for the number 8.
- A test doesn't know the record. `limacharlie workflow validate` compares the steps with it when the record is a YAML file beside the project or
  in a `--rules` path, and `--profile-file` or `--policy-file` names it.
- When an entry changes, the next start of a workflow that uses it makes a new release, which waits for an approval with `require_review`. Other workflows on that connection keep theirs.

## Actions of extensions

A flow can call an action of any extension that the organization is subscribed to, also of one that the organization wrote:

```python
try:
    made = await w.effect(
        "create_ticket", "extension.request@1", connection="lc", target=event["host"],
        args={"extension": "ext-servicedesk", "action": "create_ticket",
              "data": {"summary": event["summary"], "api_key": "hive://secret/servicedesk"}},
        operation_key=event["detect_id"])
except Failed as failure:
    return {"number": "", "why": failure.get("response", {}).get("message", "")}
return {"number": made.get("data", {}).get("number", ""), "why": ""}
```

- `extension` and `action` are literals (`invalid_extension_call`), and `data` has the parameters of the action. For the actions of an
  extension and their parameters: `limacharlie extension schema --name ext-servicedesk`.
- The connection has the adapter `lc@1`. The policy lists each action in `extensions` (`ext-servicedesk/create_ticket`), and its
  identity has `ext.request`. **The extension acts with its own key**, which can do more than the identity of the policy.
- `extension.request@1` is sent once. When nobody knows how it ended, the run waits for a person. The step ends with the first
  answer, and what the extension does after it is not in it. One request takes up to 150 seconds, so leave `timeout_s` out: the
  step then has 160.
- The `operation_key` counts for one action of one extension, so a detection's ID can be the key in two services.
- `extension.read@1` calls an action that the extension marks as one that only reads. Declare it under `[reads.x]`, with a `projection`
  such as `["/data/items"]`, and pass `extension`, `action` and `data` as `args` of `w.read` or `w.poll`. An activity that uses it with
  `ctx.read` lists the actions there, sorted: `extensions = ["ext-servicedesk/find_ticket"]`.
- A parameter that the extension declares as a secret takes only `"hive://secret/<name>"`, written there as text. No value of the run and
  no other parameter can have such a reference (`extension_secret_refused`), and the build refuses one inside a longer text. Whoever
  saves the policy is warned (`secret_unreadable`) when the secret is missing, disabled or expired.
- The answer has `data` in the extension's own form, or in `omitted` why it is not there: `too_large` (over 64 KiB), `too_deep` or
  `inexact_number`. The action was done all the same. Read it with `.get`. `projection=["/data/number"]` keeps only these members. In
  a read, a larger answer then fits (up to 256 KiB). For a request the whole answer counts. Credentials in it are withheld, as in an
  answer of `http.send@1`.
- Some actions need an approval, as those that isolate a machine, suspend a user, run a command or a task, quarantine email or call any
  endpoint of a service (`api_call`). The build names them. For any other action, ask when it matters.
- `run` of `ext-cloud-cli` needs one with the `tool` `okta`, `m365` or `az`, and not with others such as `gcloud` or `aws`. Write `tool`
  as text in quotes, and so `name` and `credentials` of `run_playbook` of `ext-playbook`. An activity cannot call these two actions.
- What LimaCharlie has an operation for, such as a case or a message, takes that operation (`extension_use_operation`). Actions that act
  as the person who asks, or on many organizations, cannot be called.

| `reason` | What happened. Nothing was done |
|---|---|
| `extension_refused` | The extension says that it did nothing. `failure.get("response", {})` has its `message` |
| `extension_not_found` | The organization is not subscribed to it, or it was deleted |
| `extension_action_unknown`, `extension_parameter_unknown` | It has no such action or parameter, or a needed parameter is missing |
| `extension_not_read_only` | `extension.read@1` of an action that does more than read |
| `extension_impersonated`, `extension_fleet_action` | The action is for a person, or for many organizations |
| `extension_misconfigured` | It is not set up here |
| `extension_not_reached` | It could not be reached, or the call could not be prepared just then. A read is made again within its `retry`. For a request, another run can send it again |

In a test, `Fakes().ok("extension.request@1", data={"number": 7})` answers it. For several actions, use a function of the request:
`fakes.effects["extension.request@1"] = lambda request: {"data": ANSWERS[request["args"]["action"]]}`. A refusal of the extension is
`Fault("failed", "extension_refused", response={"message": "The queue is closed"})`.

## Searching in pages

`search.query@2` reads one page of a search: up to `limit` rows (1 to 100, 10 by default) and 48 KiB of them. Pass its
`cursor` back, with the same query, window and stream, for the next one. It is empty when nothing is left. Read
the pages in an activity, with `max_calls = 4` in `[reads.logons]`:

```python
def activity(ctx, inputs):
    rows, count, cursor, missing = [], 0, "", 0
    for n in range(4):                       # 4 full pages and their cursors fit in the 256 KiB of a step
        args = {"query": inputs["query"], "start_ms": inputs["start_ms"], "end_ms": inputs["end_ms"], "limit": 50}
        page = ctx.read("logons", args | ({"cursor": cursor} if cursor else {}), key=f"page-{n}")
        count += len(page["rows"])
        rows = rows or page["rows"]          # the first page with rows: 48 KiB at most, the output has 128 KiB
        missing += sum(c for name, c in page["missing"].items() if name != "other_reasons")
        cursor = page["cursor"]
        if not cursor:
            break
    return {"count": count, "rows": rows, "complete": page["stopped"] == "end" and not missing}
```

- `stopped` says why the page ends: `end` (the whole window was read), `limit` (the page is full), `time` (the time of
  the read was over, and the page can have few rows or none) or `cut` (the service ended the search early and it cannot go
  on). `limit` and `time` have a `cursor`, `end` and `cut` have none.
- `missing` counts what the page passed over, such as `large_events` and `read_errors`. Say in the result when it is not
  complete, as above: no rows are proof of nothing then.
- Only a search that costs nothing runs. One that would be billed fails with `search_not_free`, one that the service cannot
  run with `query_refused`. A cursor lasts an hour, sometimes 15 minutes, and then fails with `cursor_expired`: read
  the search from its beginning.
- All pages together, cursors included, count for the 256 KiB that an activity may read. So 4 full pages at most: a fifth
  ends the step with `read_limit`. Name the fields that you need in the query, so that the rows are small.
- The output of an activity has at most 128 KiB, which is less than 3 full pages: more ends the step with
  `output_too_large`. Return a count, a summary or the fields that the flow needs, and not every row. A page can have
  48 KiB in a few rows, so a limit on the number of rows does not help.
- A fake is one whole page, with `"count"` as the number of its rows:

```python
NONE = {"large_events": 0, "large_rows": 0, "read_errors": 0, "unreadable": 0, "too_slow": 0, "other": 0, "other_reasons": []}
page = {"rows": [{"user": "a"}], "count": 1, "cursor": "", "stopped": "end", "missing": NONE}
fakes.reads["logons"] = lambda args: page if "cursor" in args else page | {"cursor": "c", "stopped": "limit"}
```

## People and machines

Cloud Security knows which addresses, accounts, sensors and cloud records belong to the same person or machine, an
entity. Find the entity first, then ask what belongs to it or what happened around it:

```toml
[reads.person]
operation = "entity.resolve@2"
binding = "lc"
projection = ["/approximate", "/entity_id", "/kind", "/logons_status", "/outcome"]    # it has to be sorted
max_calls = 1
```

```python
who = await w.read("who", "person", args={"type": "email", "value": event["recipient"]}, timeout_s=60)
if w.branch("is_known", who["outcome"] == "matched"):
    seen = await w.read("seen", "activity", args={"entity_id": who.get("entity_id", "")}, timeout_s=60)
```

- Only `outcome: matched` has an `entity_id`: exactly one confirmed person or machine. The others are `ambiguous`,
  `possible`, `none` and `not_ready`. The build refuses `who["entity_id"]`, also inside a branch on `outcome`. Read
  `who.get("entity_id", "")`.
- A value that is no identifier of its `type` ends the step with `invalid_request`, as `Ann <ann@example.com>` does for an
  `email`. So does one that many machines share, such as the host name `localhost` or the MAC address of a virtual machine. An
  indicator of an alert can be either, so take the read in a `try` with `except Failed`.
- `at_ms` asks who had an IP address at that time. With anything else the step ends with `invalid_request`, and without
  `insight.evt.get` with `time_needs_permission`. It looks at the 2 hours before that time, but in data with one span per
  sensor, address and day. So a match may have had the address at another time of that day, and somebody else at yours.
- With `logons_status: no_permission`, an IP address matches only what the inventory says of it now, and other machines may have it
  too. `approximate: true` says that the entity had it at some time in the last 30 days, or around `at_ms`. Look at
  both before you act on a machine: they have to be in the projection. Read `who.get("approximate", False)`, as it is there
  only with `matched`.
- `entity.get@1` is the card: `emails`, `sensor_ids`, `logons`, `cloud`, `directory`. `left_out` counts what did not fit.
  `account` of a user is `person` or `service`, and is missing when no source says so. A service that uses an ordinary account
  counts as `person`. Ask the user only on `person`, and let somebody look when there is no `account`.
- `entity.activity@1` has flagged `email`, `detections`, `sensors` and `findings`, each with its own `status`. Only `ok`
  with an empty list says that nothing was found. `complete` says that everything known was looked at, not that all is well.
- The window is 30 days at most. `since_ms` alone means until now, so a start longer ago needs `until_ms` too, or the step ends
  with `invalid_request`. The time of an old alert is such a start.
- `hidden_by_scope: true` says that an access tag may have hidden something from the workflow's key.
- Names and accounts can be written by strangers: use `ctx.printable` before you show them, and never let them decide alone.
- In a test, a `ctx.read` in an activity checks the times and not whether a value fits its `type`. A `w.read` checks both.

## Where an IP address is

```python
def activity(ctx, inputs):
    found = ctx.read("where", {"ips": inputs["ips"], "fields": ["as_org", "asn", "country_code"]}, key="where")
    return {"countries": sorted({one.get("country_code", "") for one in found["results"]})}
```

- `ip.locate@1` is free. `results` has one entry for each address, in the same order. What is not known is left out, so read each
  field with a default. A text that is no address has `scope: invalid` and nothing else.
- How many addresses one read takes depends on `fields` alone: 1,000 with `asn` and `country_code`, 380 with `as_org` too, 100
  with all. One more ends the step with `too_many_addresses`. An activity makes up to 8 reads, so 6,000 addresses with their
  country code and network number fit in one step.
- Show `attribution`, with its link, where a person sees a location. It says where a network is used, not where somebody is.

## Waiting

```python
answer = await w.signal("wait_human", "answer", timeout_s=28800)   # run signal --run-id ID --name answer --value-file F
await w.sleep("gather", seconds=120)                               # 1 second to 30 days
await w.sleep_until("later", event["due_ms"], timeout_s=604800)
```

`answer["value"]` is what was sent. `answer["answered_by"]` is who sent it: `user:<user ID>` or `apikey:<key ID>`,
never an email address, and `None` when it came through the workflow's webhook. A field of the output schema has
one type, so a flow that returns the name says what stands there for nobody:

```python
if w.branch("nobody_named", answer["answered_by"] is None):
    who = "webhook"
else:
    who = answer["answered_by"]
```

When nobody answers there is no
`answer`: the run ends as `timed_out`, or goes on in `except NoAnswer:`.

A signal has no form. Whoever answers can send any JSON value. Give it to an activity as one input:
`await w.activity("check", "check_answer", {"answer": answer["value"]})`. A value that does not fit the input
schema ends the run as `failed`, so require only the fields that the run cannot go on without, and let
the activity say what happens without the others. To ask the question itself, send it with
`notify.person@2` before the wait.
In the policy, `monitor: {"questions": ["answer"], "channel": "soc"}` tells a feedback channel
in fixed text that a run waits for one of these signals.

A signal that comes before its step waits is kept for the run's next wait of that
name. A run keeps at most 8, each at most 64 KiB. The next one is refused with
`TOO_MANY_WAITING`, and a name that the run never waits for with `NO_SUCH_WAIT`.

An outside system often knows a ticket number and not a run ID. Bind the number to the
run first, then wait:

```python
await w.reference("link_ticket", "ticket", ticket["id"])
reply = await w.signal("wait_for_ticket", "ticket_update", timeout_s=28800)
```

`run answer --workflow NAME --kind ticket --reference SEC-42 --name ticket_update --value-file F`
then gives the value to the wait. The kind is a literal: 1 to 64 lowercase letters, digits,
`_` and `-`, a letter first. The value is a text of 1 to 256 bytes. While another live run
holds the same name the step fails with `reference_in_use`. A run holds at most 32, until it
ends. An answer never decides an approval.

A run ends after 24 hours, whatever the `timeout_s` of its steps, and then no
`except NoAnswer:` runs: let the wait end earlier. In the policy,
`limits: {run_seconds: 604800}` allows more, up to 30 days. Tests always have the
24 hours.

## Fan-out and children

```python
async def check_one(w, item):                    # runs once per item
    out = await w.activity("check", "check_host", item)
    return out                                   # {"host": "ws1", "score": 3}

@workflow
async def triage(w, event):
    results = await w.map("each", fn=check_one, items=event["hosts"], key_pointer="/host",
                          concurrency=8, mode="all", timeout_s=600)
    total = await w.activity("total", "sum_scores", {"results": results})
    return total
```

`w.map` returns one entry per item, in the order of the items, with what the
body returned under `value`:
`[{"state": "completed", "value": {"host": "ws1", "score": 3}}, ...]`. An
activity that takes the list unwraps it, and its input schema says the same:

```python
def activity(ctx, inputs):
    return {"score": sum(r["value"]["score"] for r in inputs["results"])}
```

```json
{"type": "object", "required": ["results"], "additionalProperties": false, "properties": {
  "results": {"type": "array", "items": {"type": "object", "required": ["state", "value"],
    "additionalProperties": false, "properties": {"state": {"type": "string"}, "value": {
      "type": "object", "required": ["host", "score"], "additionalProperties": false,
      "properties": {"host": {"type": "string"}, "score": {"type": "integer"}}}}}}}}
```

- `items` is a list of at most 256. More fail the run with `too_many_items`: split
  the list in an activity, or start a run per part. An empty one gives `[]`, but
  fails with `"quorum"`. `key_pointer` names a text field of 1 to 128 bytes that differs in
  every item, or is `""` when the items are texts. A list whose schema says that the
  key is not text is refused by the build. Two items with the same key
  fail the run before the map starts (`run.detail` names the item): remove
  duplicates in an activity first. `concurrency` is 1 to 16. It, `mode`,
  `quorum` and `key_pointer` are literals.
- The body sees only its item, `config` and `trigger`. When it needs more, build
  the items with those fields in an activity.
- `mode="all"`: a failed item fails the run. `"settled"` allows failed items and
  `"quorum"` with `quorum=N` needs N good ones. A denied item, or an effect whose
  outcome is unknown, ends the run in every mode (`blocked`, `needs_resolution`).
- All runs of an organization share its calls to LimaCharlie: 32 in a second, of them 5 to Cases and 5 reads of stored
  events and detections, and 15 new cases in ten seconds. A step above that waits for its turn and then goes on, so a map that
  opens 200 cases needs more than two minutes: give it the `timeout_s` for that.
- An item that failed has a `reason` and no `value`:
  `{"state": "failed", "reason": "user_error"}`. The state can also be
  `"timed_out"`: compare it with `"completed"`. With the reason `case_merged` it also has
  `merged_into`, the number of the surviving case, when that is known. With `"settled"` or `"quorum"`,
  make `value`, `reason` and `merged_into` optional in the schema of the activity that takes the
  list, and read `value` only from completed items:

```python
async def look_up(w, item):
    host = await w.read("host", "sensor", args={"sid": item["sid"]}, timeout_s=10)
    return host

@workflow
async def inventory(w, event):
    hosts = await w.map("hosts", fn=look_up, items=event["sensors"], key_pointer="/sid",
                        concurrency=8, mode="settled", timeout_s=600)
    out = await w.activity("report", "report", {"hosts": hosts})
    return out
```

```python
def report(ctx, inputs):
    found = [h["value"]["hostname"] for h in inputs["hosts"] if h["state"] == "completed"]
    return {"found": found, "missing": len(inputs["hosts"]) - len(found)}
```

```json
{"type": "object", "required": ["hosts"], "additionalProperties": false, "properties": {
  "hosts": {"type": "array", "items": {"type": "object", "required": ["state"],
    "additionalProperties": false, "properties": {
      "state": {"type": "string"}, "reason": {"type": "string"},
      "value": {"type": "object", "required": ["hostname"], "additionalProperties": false,
        "properties": {"hostname": {"type": "string"}}}}}}}}
```

The others return the plain value, without `state`:

```python
h = await w.spawn("bg", fn=check_one, inputs=host, timeout_s=600)
r = await w.join("bg_done", h, timeout_s=600)                       # on every path after the spawn
r2 = await w.group("inline", fn=check_one, inputs=host, timeout_s=600)   # spawn + join
c = await w.subflow("enrich", "enrichment", inputs=event, timeout_s=600)
```

Children of `subflow` are declared in `workflow.toml` `children` and pinned by
release.

Locally a child runs when its project is given: `project(".", children=["../enrich"])`
in pytest, `workflow test --child ../enrich` for the JSON suite too. The project must build
the package that the lock pins. The child gets its config from
`workflow.test-children.json` and uses the same fakes as the parent.

To fake it, set `fakes.children["enrichment"]` in pytest; in a
JSON suite case add an observation that answers the call:

```json
{"kind": "subflow", "at": {"step_id": "enrich", "path": [], "attempt": 1}, "offset_ms": 2000,
 "op": "enrichment", "request": {"host": "ws1"}, "result": {"status": "failed"}}
```

`result` is `{"status": "ok", "value": <the child's output>}`, or `failed`,
`timed_out`, `denied` or `unknown` without a `code`. Leave `request` out to
accept any inputs. The fake wins everywhere, also in the regional build, which
checks it and the call's inputs against the schemas of the pinned child.

Without a fake the regional build runs the real child. A local run without the
child's project reports the case as `not decided locally`: neither passed nor failed, and
`workflow test` does not succeed. Fake a child to test what the parent does
when it fails. Keep at least one case with the real child: only that proves
they fit together.

A parent always needs its locked children published first, and
`workflow.test-children.json` in its project source with a fixture config per
child alias, even when every case fakes them. `workflow lock` says so when the
file is missing or does not match `[children]`. The build refuses the package
when a child is not published.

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
- `max_items` 1 to 256, `max_bytes` 16 KiB to 512 KiB (one event can be
  16 KiB). Both, and `release`, are literals.
- `release=True` (default): when the step completes the run stops owning the
  key; later events start a successor. `release=False` keeps it for another
  `collect`. An unkeyed run gets `[]`.
- `trigger.get("key", "")` and `trigger.get("source_oid", "")` tell the flow
  which entity and tenant it is batching.

Policy controls: `queue: {max_per_key, max_total, ttl_seconds}`,
`max_events_per_hour`, `max_events_per_source_hour`, `max_active`. Over
`max_active`, a start by a D&R rule, a webhook or a schedule waits, up to
`max_start_delay_seconds`, and so does any start with a key. One of a D&R rule
waits for the hourly limits too. Otherwise, over a limit the start is refused (`QUEUE_FULL` for the queue, `LIMIT_REACHED` for the
others; the error names the policy field and its value) and a health event is
emitted; nothing is dropped silently.

### `w.claim`: join the run that has the key

A keyed start needs the key before the run starts. When only the flow can find it (the user
behind an alert), claim it in the flow:

```python
who = await w.activity("find_user", "find_user", event)
group = await w.claim("same_user", key=who["user"])
if w.branch("already_handled", group["joined"]):
    return {"result": "joined", "run": group["run_id"]}
await w.sleep("gather", seconds=120)
more = await w.collect("take_all", max_items=200, timeout_s=60)
```

The first run owns the key (`joined` is False) until a `w.collect` with `release=True` or
its end. A later run joins it: its input goes to the queue of the owner, `run_id` names the
owner, and the later run returns. The owner's `w.collect` takes what is queued, so wait
first. The key is a text of 1 to 256 bytes. A run holds one key: another `w.claim` lets go
of the first. When the queue is full the step fails with `budget_exceeded`.

`claim`, `reference` and `sleep` need no entry in `workflow.toml`, but a project that was
locked by an older version needs `limacharlie workflow lock --upgrade` first.

## Tables

A table is a Hive `workflow_table` record (columns, `ttl_seconds`, `ttl_from`,
`max_records`) bound by alias in the profile (`tables: {alias: record_name}`),
declared in `workflow.toml` (`[tables] alias = "read" | "write"`) and granted in
the policy by the name of the record, not by the alias
(`tables: {record_name: read | write}`).

```python
flags = await w.flags("flags", table="runtime_config")            # value or {}: use flags.get("shadow", False)
rec = await w.table_get("prev", "entity_scores", trigger["key"])  # {table, key, value, etag?}; value is {} when absent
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
  keeps the first expiry; per-op `ttl_seconds` may shorten it. A TTL is at least 60 seconds. `ttl_seconds: 0`
  never expires and requires `max_records` ≤ 10,000; a write that would add a
  key to a full table returns `table_full`.
- A key is 1 to 256 bytes of UTF-8 without control characters: a host name, a
  URL or a file path is fine. A read takes up to 32 different keys over 4 tables.
- A string value is any UTF-8 text, with line breaks and URLs. A `timestamp` is
  RFC 3339 with a timezone.
- A column name is `[a-z][a-z0-9_-]{0,63}`. A name that says it holds a secret
  (`password`, `api_key`, `access_token`, `session_id`...) is refused.
- Columns are optional per record; unknown columns are refused. Records are
  at most 8 KiB.
- `columns` can change while the table is in use. After a new column, records,
  workflows and waiting runs go on. A removed column keeps its values out of
  sight until it is added again, and a workflow that uses it is `blocked` until
  then. A column cannot get another type: use a new name.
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
successor started by leftover events) or `subflow`. `key`, `source_oid` and
`rule` are set only when they apply: read them with `trigger.get("key", "")`
and compare with `""`.

`trigger["late_ms"]` is how many milliseconds later than its rule or its webhook asked, or than the
time of its schedule, the run began. It is always a number: 0 for a run on time, for
one that a person or an API key started, for one of an event that waited in the queue of its key,
and in a child run. With it a flow leaves out what nobody needs any more:

```python
if w.branch("fresh", trigger["late_ms"] < 600000):
    await w.effect("page", "notify.person@2", connection="feedback", target="soc", args={"channel": "soc", "text": told["text"]})
```

Read it by that name: a flow that passes on the whole `trigger` does not find it there.

## Testing API (`limacharlie.workflow.testing`)

| Name | Use |
|---|---|
| `project(path=".", *, package=None, wheels_dir=None, children=())` | Build once, then `.run(...)`. `children`: the projects of child workflows, which then really run |
| `Project.run(workflow=None, *, inputs, trigger=None, config=None, fakes=None, seed=1, timeout=300, cause=None)` | One offline run. `cause` is the event of a start of kind `dr`, for `run.about`. `timeout` is in seconds of real time, at most 3600: raise it for slow fakes, such as real searches |
| `Fakes(clock_ms=...)` | `reads`, `asks`, `effects`, `approvals`, `activities`, `children`, `signals`, `events`, `references`, `claims`, `tables`, `table_faults` |
| `fakes.events.at(offset_ms, value, flush=False)` | Queue a keyed event |
| `fakes.signals[name] = value`, `fakes.signals.at(offset_ms, name, value, by=None)` | Answer `w.signal`. It comes through the webhook, unless the test says who sent it: `by="user:ana"`, or `fakes.signals[name] = Answered(value, by="user:ana")`. Without a time it comes when a step waits, once: setting it again replaces it, `del fakes.signals[name]` removes it, and a second signal of the name needs `at`. One that comes before the wait is kept, at most 8 |
| `fakes.claims[step_id] = {"joined": True, "run_id": "<64 hex digits>"}` | Another run owns the key. Without a fake this run owns it |
| `fakes.references[step_id] = Fault("failed", "reference_in_use")` | Another run holds the reference. Without a fake it is bound |
| `fakes.tables.define(alias, definition)`, `fakes.tables[alias][key] = value` | Seed and inspect tables |
| `fakes.ok(operation, **fields)` | Answer an effect as the platform does when it worked, such as `fakes.ok("cases.create@2", case_number=7)`. Every effect has one; `help(Fakes.ok)` lists the fields. Returns the fakes |
| `later.tables = fakes.tables` | Give a later run the records of this one |
| `run.run_id` | What the flow reads as `w.run_id`. Each further run with the same fakes or the same tables has another one |
| `Fault(status, code)` | Raise from a fake to fail that step. `Fault("failed", "case_merged", merged_into=9)` in an effect also names the surviving case, and `Fault("failed", "http_refused", response={...})` what a service answered. `Fault("failed", "unknown", response={"status": 500})` is an error of the service that `http.get@1` asked |
| `fakes.effects[op] = Applied({"json": {"id": "7"}})` | Nobody knew the outcome until a person said that it was applied. The step's answer has only the fields that they entered. The run refuses the fake when one is missing that every later path of the flow reads without a default. One that only some paths read may be missing: a step that reads it then fails |
| `fakes.table_faults[step_id] = Fault(...)` | Fail a table step |
| `run.detail` | Which value was missing, did not fit its schema or was over a limit, when that ended the run |
| `run.run_id` | What the flow read as `w.run_id`. `w.org` is all zeros |
| `run.state`, `run.output`, `run.intents`, `run.effects`, `run.logs` | Assertions |
| `run.subject`, `run.about` | What people read of the run, and its links to a sensor, detection, case and event |
| `run.changes` | What it changed outside, with the `state` of each change and of its `undo`. A call of an extension has its `extension` and `action`. `host_isolated` is on the isolation of each host that the run did not reconnect. `workflow test` names those steps at its end |
| `run.step(id)` | A step that ran: `.state`, `.output`, `.reason`, `.branch` (`"then"`, `"else"`, or `"denied"`, `"timed_out"` and `"error"` when an `except` took over), `.failure` (why it failed, when `except Failed` took over), `.attempts`. `KeyError` when it did not run, or had not ended when the run did |
| `run.ran(id)` | Whether a step ran, also when it failed or had not ended when the run did (but not an unfinished sleep, `collect` or `join`, or a map whose items all wait in one): `assert not run.ran("save_score")`. `KeyError` when the flow has no such step |
| `run.step("check", path=[{"scope": "each", "key": "ws1"}])` | The step of one `w.map` item, also with `run.ran`. In a `w.spawn` the key is `""`, in a `w.group` the scope is `"<step ID>_child"` and the key `""`. A misspelled item key gives `False`. Without `path`, the last one that ran |
| `run.handled(id)` | What an `except Failed` around the step got (`["reason"]`, `["status"]`, ...), or `None` when none took over |
| `run.to_case(ref)`, `write_case(path, run, ref)` | Promote to the JSON suite |

What each step can report (the first code is the default):

| Step | `Fault` |
|---|---|
| read | `failed` (`unknown`, `not_sent`, `conflict`, `send_window_passed`, `destination_busy`, `gateway_refused`, `request_refused`, or a code of the operation's `refusals` in the catalog), `denied` (`authorization_revoked`, `denied`), `timed_out` |
| `w.poll` | as a read, for the check that the fake answers. It asks again after `unknown`, `not_sent`, `send_window_passed`, `destination_busy`, `capacity_busy` and `rate_limited`. `timed_out` (`not_ready`, or `unknown`: no check got an answer) ends it |
| `w.ask` | as a read, and `failed` with one of the reasons under "Ask an AI". `rate_limited` is the end of the wait: a test does not wait |
| effect | `failed` (`not_sent`, `conflict`, `not_applied` when a person or a check found that it did not happen, the four other codes of a read that say why nothing was sent, or one of the operation's `refusals`), `denied` as a read, `unknown` or `timed_out`: the change may or may not have happened (`needs_resolution`) |
| approval | `denied`, `timed_out`; return `False` for a plain denial |
| `w.reference` | `failed` (`reference_in_use`) |
| `w.claim` | `failed` (`budget_exceeded`) |
| activity | `failed` (`user_error`, `infrastructure`, `lease_expired`, `oom`, `timeout`, `import_error`, `output_too_large`, `number_too_large`, `read_limit`, `conflict`, `gateway_refused`, `request_refused`, or one of the `refusals` of the reads it declares) |
| child (`w.subflow`) | `failed`, `timed_out`, `denied`, `unknown`, without a code. `failed` is any child that did not complete, also cancelled or partial |
| table step | `failed` (`table_invalid`, `reference_invalid`), `denied` |

A signal with no fake times out. With `signals.at`, so does one that comes after the
deadline of the step. `on: ["lost"]` retries `infrastructure` and
`lease_expired`, and `unknown`, `not_sent` and `send_window_passed` of a read, which
`except NoAnswer` then takes; `"exception"` retries `user_error`. Every other failure ends the
step at once, also an activity that is out of memory (`MemoryError` is `oom`). A test runs
the code of an activity without its limits of time and memory: try those with `Fault("failed", "timeout")`
and `Fault("failed", "oom")`. The `reason` of a step is
that code, except `authorization_revoked` for a denied read or effect (a denied
approval has `denied`). It is `user_error` for an activity that raises, `deadline`
for a wait out of time, `child_timeout` for a child out of time,
`child_needs_resolution` for an `unknown` child, `child_outcome` for a map, join or
child that failed, and `outcome_unknown` for an effect without an answer. A map, join or
child that ended only because a person denied something in it has `denied`.

Read and effect fakes return the operation's full result, checked against its
model, not the projection. Tables a test seeds must be declared under
`[tables]`.

`trigger` takes `kind`, `source_oid`, `key`, `rule` (`kind: "dr"` only) and `late_ms`
(`kind: "dr"` or `"schedule"`), which the flow sees, and
`delay_seconds` or `start_at_ms` (at most 7 days) or `flush`, which say how long
the start is held. A test can't give a start by a webhook a `late_ms` yet: test that branch with `kind: "dr"`. An activity's output, real or
faked, must match its output schema and stay within 128 KiB.

`run.to_case` records reads, questions, effects, approvals, signals, references, claims, faked children, events, table seeds
and the faults that a fake raised, and checks the case with the tool. An activity whose own code failed has no fault in
the case: the build runs the code, and the case holds as long as it fails in the same way. It asserts the final state, the
output, the intents and each failure that a handler took over
(`{"kind": "handled", "at": {...}, "equals": "not_sent"}`, with `null` for none), and the texts for people:
`{"kind": "subject", "equals": "Isolate ws-14"}` when `[about]` gives the subject, and
`{"kind": "approval_reason", "at": {...}, "equals": "..."}`. It also has a check of each record that the run
wrote, as long as the case has room (100 checks): `{"kind": "table", "pointer":
"/entity_scores/ws1", "equals": {"score": 3}}`. A longer pointer checks one field of it. A case that
cancels a run with activities runs only in the regional build.

When the flow reads `w.run_id` or `w.org`, the case names them:
`"run": {"run_id": "<64 hex digits>", "org": "<UUID>"}`. A case without `run` has the
SHA-256 of `suite/case` as its `run_id` and an all-zero `org`.

`Project.run` does not read the JSON suite, so it works while you change the flow
before the suite. The suite must fit again for `limacharlie workflow test` and `build`.

A regional build starts at most 64 activities for the whole suite (`suite_activities` in the
catalog). Every attempt whose code runs counts, also those of children. One that the case ends
with a `fault` and that made no reads starts nothing. A test build with a config runs the suite twice. `limacharlie workflow test` counts them: more than 64 fail the run
(`budget_exceeded`), more than 32 give a warning. `validate --strict` and `publish` refuse such a suite too. Keep the cases that prove the flow in the
suite, and test the rest of the code with pytest.

`tables` holds the records that are there at the start. To say that something else
changes one in the middle of the run, add a `table_change` by hand:
`{"kind": "table_change", "offset_ms": 2000, "op": "entity_scores", "key": "ws1",
"value": {"value": {"score": 9}}}`. `op` is the alias, `value` may also have
`expires_at_ms`, and without `value` the record is deleted. A table step at or after
`offset_ms` sees it, and so do the `table` assertions. One after the end of the run, or of a
table that `workflow.toml` does not declare, is refused. In `Project.run`, a fake may change `fakes.tables[alias][key]`
between the read and the write; `to_case` does not record that change.

A case can also be written by hand. Activities run their real code, `tables`
seeds records, and `observations` answers reads, effects, approvals, signals and
children. This one fits `examples/keyed-scoring`:

```json
{"id": "kept", "name": "Shadow mode keeps the old score", "clock_ms": 1767225600000, "seed": 1, "config": {},
 "inputs": {"detect_id": "d1", "priority": 1}, "trigger": {"kind": "dr", "key": "ws1"}, "observations": [],
 "tables": {"runtime_config": {"flags": {"value": {"shadow": true}}}, "entity_scores": {"ws1": {"value": {"score": 4}}}},
 "expect": {"state": "completed", "assertions": [
   {"kind": "output", "equals": {"score": 1, "shadow": true}},
   {"kind": "table", "pointer": "/entity_scores/ws1/score", "equals": 4},
   {"kind": "branch", "at": {"step_id": "save", "path": [], "attempt": 1}, "equals": "else"},
   {"kind": "attempts", "at": {"step_id": "save_score", "path": [], "attempt": 1}, "equals": 0}]}}
```

`output` with `at` checks a step's output, `step_state` and `reason` how it
ended. `attempts` counts the one attempt that `at` names: 0 says that it did not
run (or had not ended when the run did), and 1 with `"attempt": 2` that there
was a retry. A misspelled `step_id` also gives 0, so copy the ID and check the
`branch` too.

`observations` are in the order of `offset_ms`. This flow has the read step
`host` of an `adapter.get@1` alias, then `disable`, a
`w.effect("disable", "adapter.disable@3", ...)`:

```json
{"observations": [
   {"kind": "read", "at": {"step_id": "host", "path": [], "attempt": 1}, "offset_ms": 0, "op": "adapter.get@1",
    "request": {"name": "a1"}, "result": {"status": "ok", "value": {"name": "a1", "found": true, "enabled": true, "version": "v7"}}},
   {"kind": "effect", "at": {"step_id": "disable", "path": [], "attempt": 1}, "offset_ms": 0, "op": "adapter.disable@3",
    "request": {"operation": "adapter.disable@3", "connection": "lc", "target": "a1",
                "args": {"name": "a1", "expected_version": "v7"}, "operation_key": "d1"},
    "result": {"status": "ok", "value": {"name": "a1", "enabled": false, "changed": true}}}],
 "expect": {"state": "completed", "assertions": [
   {"kind": "intent", "at": {"step_id": "disable", "path": [], "attempt": 1},
    "equals": {"operation": "adapter.disable@3", "connection": "lc", "target": "a1",
               "args": {"name": "a1", "expected_version": "v7"}, "operation_key": "d1"}}]}}
```

- `op` is the operation, not the alias. `request` is the exact `args` of the
  read, or the whole intent. `value` is the full result, not the projection.
- Every effect needs that `intent` assertion: `at` is the `w.effect` step, not
  the plan before it, and `equals` is the whole request.
- `ctx.read`: a `read` at the activity's step, with its `"key"`.
- `w.ask`: `kind` `read`, `op` `ai.ask@1`, `request` `{"data": {...}}`, and the answer is the `value` in `result`.
- Approval: `kind` `approval` at its step, `op` and `request` as the effect, and
  `"result": {"status": "ok", "value": true, "by": ["user:ana"]}`. `by` has all who approved, as many as the
  quorum. For a denial `value` is false, and `by` ends with who denied.
- Signal: at its step, without `request`, and `op` and `key` are both its name. The answer is in `result`, like that of a read:
  `{"kind": "signal", "at": {"step_id": "wait_human", "path": [], "attempt": 1}, "offset_ms": 0, "op": "answer",
  "key": "answer", "result": {"status": "ok", "value": {"reason": "Known host"}}}`.
  With `"by": ["user:ana"]` in `result`, `ana` sent it, and without `by` it came through the webhook.
  When nobody answers: `"result": {"status": "timed_out", "code": "deadline"}`.
- `kind` and `op` both `reference`, `claim` or `collect` at its step, no `request`: what another
  run did. A reference is `failed` with `reference_in_use`. A claim has the `value`
  `{"joined": true, "run_id": "<64 hex digits>"}`. A collect has the list of inputs it took.
  Without one the case has no other run: the reference is bound, the key is this run's, and a
  collect takes what `events` queued.
- `w.poll`: `kind` `read`, and `attempt` is the number of the check, up to 1000. A check without an
  observation was not ready, so the one that ended the poll is enough. With only an answer that is not
  ready, or `timed_out` with the code `not_ready` or `unknown`, the time of the poll passes. `run.to_case` leaves out a check that
  got the same answer as the one before.
- A failure: `"result": {"status": "failed", "code": "not_sent"}`, without `value`
  (the `Fault` table has the codes).
- A failed `ctx.read` is such a `read`. It ends the attempt: the step fails with
  `infrastructure`, or `user_error` when the read was denied. A read that is refused
  with `conflict` or one of the operation's `refusals` fails it with that code, and it
  is not retried. So does `read_limit`: `ctx.read` gave the step more than 256 KiB.
  `number_too_large` ends it before anything is read.
- On a retry, a `ctx.read` that succeeded on an earlier attempt is reused: give it
  once, at that attempt. One that failed needs a new `read` at the next `attempt`.
- An activity that raises needs no observation: its step fails with `user_error`.
  To make the platform lose an attempt, add `kind` `fault`, `op` `python`, no
  `request`, code `infrastructure`.
- A step in a map has its item in `path`: `[{"scope": "each", "key": "ws1"}]`.

`limacharlie workflow test` loads the pytest plugin (in a plain pytest run:
`-p limacharlie.workflow.testing.plugin`). It adds `--workflow-project`, `--workflow-suite`,
`--workflow-case SUITE/CASE` and the fixtures `workflow_project` and
`workflow_fakes`.

## Compile diagnostics

| Code | Fix |
|---|---|
| `await_required`, `await_forbidden` | Await every operation except `value`, `intent` and `on_cancel`. |
| `literal_required` | Step IDs, aliases, operations and table names are string literals. |
| `invalid_get` | `.get` takes a literal key and a literal default. |
| `unsupported_syntax`, `lowering_failed` | Use named Flow operations; move logic into an activity. |
| `unknown_operation`, `invalid_arguments` | Check the call against this reference. |
| `invalid_timeout`, `timeout_required` | `timeout_s=60`, a positive integer literal. |
| `invalid_every` | `every_s=30` of a `w.poll`: an integer literal from 5 to 86400. |
| `invalid_retry` | `retry={"max_attempts": N, "backoff_s": B}` on a read or activity; only an activity takes `"on"`. |
| `duplicate_step`, `reserved_name` | Pick another step ID. `input`, `config`, `trigger` and `run` are taken. A `w.effect("x", "<operation>", ...)` also takes `x_intent`. |
| `shared_key` | A `w.effect` without `operation_key` is done once per run, and the run could use that key twice: in a `w.map`, in a function started from more than one place, or beside another step of the same operation with no key or with `w.run_id`. Give it a key that names this one action. |
| `separate_intent` | A `w.effect` sends a plan of `w.intent` that no person approves and nothing else uses. Write the action in `w.effect` itself. |
| `flow_rebinding` | Bind a new name. |
| `branch_rebinding_unsupported` | An `except` handler assigns a name from before its `try`. Use a new name there. |
| `unreachable`, `missing_return` | Nothing follows a `return`, or an `if` whose sides both return. Every path of the flow returns. |
| `invalid_try` | One awaited step in `try:`, then `except Denied:` (an approval), `except NoAnswer:` or `except Failed:`. |
| `reused_key` | An effect in an `except Failed` handler has the operation and the `operation_key` of the step that failed, and is another action. Give it its own key, or send the same action again. |
| `unanswered_name`, `handler_name` | The step has no value in its handler. Return in every handler to use the name after the `try`. |
| `invalid_sleep` | `await w.sleep("pause", seconds=30)`, 1 to 2592000. |
| `invalid_reference`, `invalid_claim` | A literal kind, and a text of 1 to 256 bytes. |
| `invalid_http_call` | The method, path and the names in `params`, `query` and `headers` are literals. An activity declares its `paths`. |
| `invalid_extension_call` | `extension` and `action` are literals, and `args` and `data` dicts. An activity's read lists its `extensions`. |
| `invalid_module` | Only imports and `async def name(w, inputs)` in a flow module. A docstring may come first. No constant, class or plain helper. |
| `undefined_name` | Use the input, `config`, `trigger` or a name assigned above. Constants go where they are used, or in config. |
| `branch_name` | Only one side assigns the name. Assign it on both sides, or let the other side return. |
| `invalid_group` | `fn=` names another async function of the module, without recursion. |
| `invalid_collect` | `max_items` 1 to 256, `max_bytes` 16384 to 524288, `release` a literal. |
| `unknown_activity`, `undeclared_read`, `undeclared_child`, `undeclared_table` | Declare it in `workflow.toml`. An activity also lists its reads. |
| `undeclared_ask` | Declare the question under `[asks.ALIAS]`, and ask it with `w.ask`, not `w.read`. |
| `invalid_ask` | `data` is an object, and `timeout_s` 1 to 60. |
| `invalid_reason` | The `reason` of an approval is a text in the code. Each `{place}` has a fact, and each fact a place. |
| `table_write_denied` | Declare the table as `"write"`. |
| `invalid_table_key`, `invalid_table_op` | Dict literals as shown under Tables: at most 32, over 4 tables. |
| `read_key_required` | `ctx.read("alias", args, key="...")`. |
| `activity_abi` | `def activity(ctx, inputs)`, no defaults or decorators. |
| `invalid_project` | Fix `workflow.toml`: the message names the field and what to write. |
| `unexpected_file` | The file is not part of the package. Add it to `include` only if the flow or an activity uses it; otherwise leave it as it is. Never delete it for this. |
| `invalid_package` | A declaration does not match its use (also a `timeout_s` over the activity's `timeout_seconds`), or a schema is not closed. The message names the file, the place and what is missing. |
| `invalid_plan` | A gated effect has no `approval=`, or a value is out of its limits. |
| `question_unknown` | `monitor.questions` has a name that no `w.signal` waits for: write the name in the flow. |
| `sandbox_limit` | A warning: the sandbox stops this call, and the message says why. Use an HTTP step to reach a service, and `w.map` to do many things at once. Leave it only when the code catches the error. |
| `no_effect` | A warning: the setting is valid and does nothing here, such as a reminder after the end of the approval. Correct or remove it. `--strict` makes it an error. |
| `invalid_request` | The operation refuses this fixed value of `args`: the message names the field and what it takes. |
| `other_package`, `not_rendered` | From `workflow render --check`: render again and commit the files. A policy that was copied for an organization becomes a file in the folder of `--org-values`. |
| `grant_exceeded`, `config_invalid`, `reference_invalid`, `never_starts` | From `workflow validate --policy-file F --profile-file F` and `render`: the message names the grant or the field. |
| `rule_refused` | A D&R rule that starts the workflow does not name its events, and the service refuses it: write `event:` or `events:` in its `detect`. `--strict` makes it an error. |
| `rule_inputs`, `rule_not_granted` | A D&R rule that starts the workflow: correct its `inputs`, or add it to `dr_rules`. |
| `field_not_live`, `field_may_be_missing` | A D&R rule reads a field that no live alert or event has, or that some alerts lack. Without a value for the `key`, or for an input that the schema requires, no run begins. Without an optional input it begins, and `inputs_missing` of the run names it. In a template: `'{{ default "" .detect_mtd.level }}'`, and in `key` a default that is not empty. A `$path` has no default. |
| `invalid_pylock`, `invalid_wheel` | Run `limacharlie workflow deps add` without a name: it locks the packages of `pyproject.toml` again. After a merge conflict in `pylock.toml`, restore one side of it first. When the message names two files for one module, rename yours. |
| `older_generation` | A warning beside the errors: the lock is for an older generation of the toolchain. If the step uses something newer, run `limacharlie workflow lock --upgrade`. |
| `plan_limit` | At most 512 steps and 8 nested scopes. |
| `suite_version`, `invalid_suite` | Suites are version 3. Each observation is used, in time order. The message names the case and the step. |
| `budget_exceeded` | The suite starts more activities than a build may start. Test some of the code with pytest instead. |
| `not_decided_locally` | The case calls a child workflow. Give its project (`--child`), fake the call, or let the regional build run it. |

## CLI quick reference

```
workflow init | lock | validate | build | stubs | test | graph | publish | render
workflow validate [--profile-file F] [--policy-file F] [--rules PATH] [--strict]   # offline: grants, config, rule inputs, settings without effect
workflow render NAME --profile-file F --policy-file F --out F [--org-values DIR --org-out 'orgs/{oid}/workflow-NAME.yaml'] [--check] [--strict]   # one file for all, and one for each organization with values of its own
workflow policy draft [--profile-file F] [--rules PATH] [--out F]        # the smallest policy, offline
workflow schema OPERATION       workflow catalog --offline
workflow status get NAME | status list                    # remedy: what a person has to do before a blocked one runs again. renewed: which records changed
workflow status list --expired                          # the workflows whose policy expired, which no other list has
workflow run start NAME --input-file F [--key K] [--delay 15m] [--flush] [--wait 600]   # --wait: until it ended, exit 0 when completed
workflow run get|events|graph|io|signal|cancel ...
workflow run answer --workflow W --kind K --reference R --name N --value-file F
workflow run list --state needs_person --all               # runs that wait for an approval, a signal or an answer
workflow run list --waits-for approval|signal|outcome [--waits-for ...] [--wait-counts]   # only these, and how many of each
workflow run list --waits-on caller|others                # without the approvals that you may not decide, or only the runs that wait for others
workflow run approval --run-id ID --approval-id A   # what would be sent, and the whole command that decides it
workflow run decide --run-id ID --approval-id A --intent-sha256 H --decision approve   # H from run approval: approving needs it
workflow run decide --run-id ID --approval-id A --decision deny [--note WHY]
workflow run list --find TEXT [--find-in case]            # by subject or a word of it, host, sensor, key, detection, case, rule, person
workflow run changes --run-id ID [--hosts-isolated] [--all]   # what the run and its child runs changed, or only the hosts it left isolated
workflow run jobs --run-id ID [--state failed] [--all]    # child_run_id is the run to open next
workflow run recover --run-id ID                          # try the failed or blocked last step once more, a read or Python: run jobs says can_recover
workflow run reconcile --run-id ID --outcome applied|not_applied|lookup --evidence-ref REF [--answer JSON] [--note TEXT]   # run jobs says in answer_fields what the answer needs, and in can_check_again where lookup works
workflow held list [--workflow W] [--group G | --oid O ... | --all-orgs] [--all]   # actions that wait since the service was restored from a backup
workflow held send|drop --run-id ID [--step S] [--job-id J] [--effect-id E] | --workflow W | --everything --reason R [--group G | --all-orgs] [--dry-run] [--yes]   # send: each may happen a second time
workflow policy update NAME [--max-start-delay 30m] [--monitor-approvals] [--unset CONTROL]
workflow queue list NAME        workflow health get NAME | health list
workflow records put|merge|incr|delete|get|list --table T --key K ...
workflow records uses --selector connection|table --value GUID   # which releases and runs use a record: look before you change or disable it
workflow history NAME           workflow rollback NAME --back N | --to SHA
workflow fleet status [--workflow W] [--package P] [--tag T] [--health] [--group G] [--oid O ...] [--oids FILE] [--all]
workflow fleet status --workflow W --expect PACKAGE_SHA256 --all   # which organizations run another package: exit 4
workflow fleet attention [--kind failed|waiting|unclear|waiting_for_sandbox|start_limit|rule_fault] [--since 24h] [--all]   # runs that need attention, in all organizations
workflow fleet attention --ends-first | --longest-wait | --by-workflow [--since 7d]   # the wait that ends first | the longest wait for a sandbox | one row for each workflow that failed
workflow fleet stop --workflow W | --package-sha256 P | --everything --reason R --group G | --all-orgs [--dry-run] [--yes] [--reconnect-file F]
workflow fleet stop-changes --stop-id ID | --workflow W | --everything --group G | --all-orgs [--all] [--reconnect-file F]   # what a stop leaves behind, isolated hosts first; `limacharlie --output csv` for a file
workflow fleet stop-status --stop-id ID [--group G | --oid O ...] [--all]   # where a stop holds or was lifted, by whom and why
workflow fleet lift --stop-id ID --reason R --group G | --all-orgs [--dry-run] [--yes]
workflow fleet set-secret --name S --values KEYS.csv | --value-file F --group G [--results DONE.csv] [--yes]
workflow fleet save-policies --workflow W --group G [--results DONE.csv] [--yes]   # after a table was made again or lost a column; a changed connection, Secret or agent needs no save
workflow usage --period YYYY-MM | YYYY-MM-DD [--workflow W]    # one UTC month or day
workflow usage --period YYYY-MM --by source [--workflow W]    # with every source org, a month only
workflow review list            workflow webhook sign NAME ... [--key K] [--delay S] [--flush]
workflow skill install [--dir .claude/skills]
```

`limacharlie --output json workflow schema OPERATION` prints any request's
exact schema.
