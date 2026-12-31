---
name: limacharlie-workflows
description: Write, test, publish and operate LimaCharlie Workflows (Python flows compiled to durable plans). Use when creating or changing a workflow project (workflow.toml, flow.py, activities), writing pytest tests for a flow, publishing a release, writing its workflow_policy, flipping table flags, rolling back, or debugging a compile error, a failed build or a run.
---

# LimaCharlie Workflows

A workflow is a Python project. The orchestration function (`flow.py`) is not
executed as Python: the compiler parses it and lowers it to a plan of named
steps that the platform runs durably (timers, retries, approvals, exactly-once
table writes). General Python logic goes in **activities**, which run in an
isolated sandbox. This skill matches the SDK it ships with; reinstall it after
upgrading (`limacharlie workflow skill install`).

Read `reference.md` (next to this file) for every Flow primitive with its exact
arguments, `operations.md` for what a flow can read and change on the platform, and
`examples/` for a complete project with tests.

## Project layout

```
my-flow/
  workflow.toml        # name, entry, schemas, suite, capabilities, activities
  flow.py              # the @workflow orchestration (compiled, never imported)
  activities/score.py  # activity code: def activity(ctx, inputs) -> value
  schemas/event.json   # closed JSON schemas for inputs, outputs, config, activities
  schemas/config.json
  prompts/verdict.md   # the instructions of a w.ask, when there is one
  tests/workflow.json  # JSON suite (version 3): the regional build gate
  tests/test_flow.py   # pytest tests: the dev loop
  pyproject.toml, pylock.toml, workflow.lock   # pinned dependencies (commit them)
```

Start with `limacharlie workflow init NAME --template activity@1` (`limacharlie
workflow template list` shows more, also those of the service), then
`limacharlie workflow lock --project NAME`. After changing schemas or aliases run
`limacharlie workflow stubs --project NAME --out NAME/workflow_types.pyi` for
typed `Inputs`, `Config` and `ProjectFlow` hints.

An activity can use packages from PyPI:
`limacharlie workflow deps add pydantic 'pandas>=2' --project NAME`, or
`-r requirements.txt`. Never write `pylock.toml` by hand. See "Python packages" in
`reference.md`.

## The Python subset in a flow

The compiler accepts only this, and refuses anything else with a located error:

- Module level: imports and `async def` functions taking exactly `(w, inputs)`.
  The entry is decorated with `@workflow`. The others are the bodies of
  `w.map`, `w.spawn` and `w.group`, with or without the decorator. Nothing
  else: no constants, classes or helpers. The module and each function may
  start with a docstring.
- Statements: `x = await w.<op>("step_id", ...)`, `await w.<op>(...)`,
  `x = <expression>`, `if w.branch("step_id", <condition>): ... else: ...`
  (also `elif w.branch(...)`), `try:` around one awaited step with
  `except Denied:`, `except NoAnswer:` or `except Failed as failure:`, and `return <expression>` (not
  `return await`).
- Expressions: literals, names, `a["key"]` / `a.key` with **literal** keys
  or a fixed list index from the start (`rows[0]`),
  `a.get("key", <literal default>)`, dicts with literal string keys, lists,
  one comparison (`==`, `!=`, `<`, `<=`, `>`, `>=`), `is None` / `is not None`,
  `x in ["a", "b"]` / `not in` with 1 to 64 fixed texts, numbers, True, False or None, and
  `not`, `and`, `or` of conditions. `and` and `or` stop at the first side that decides, as in
  Python, and take only true and false: write `event.name != ""`, not `event.name`.
  `True` is not equal to 1. `a["key"]` and `a.key` fail the run when the key is
  absent; `.get` gives the default (None without one). Use `.get` for every
  optional field, table flag and trigger field.
- Every step ID is a literal string, unique in its scope. Aliases, operations
  and table names are literals.
- Three names are always in scope: the input parameter, `config` (the release's
  frozen profile config) and `trigger` (`trigger["kind"]`, `trigger.get("key", "")`,
  `trigger.get("source_oid", "")`, `trigger.get("rule", "")`, `trigger["late_ms"]`). Compare an
  optional one with `""`: `trigger.get("key", "") != ""` is true only in a
  keyed run.
- No loops, no arithmetic, no function calls other than `w.<op>` and `.get`. A branch
  side or an `except` handler may `return`, also both sides of a branch when nothing follows it.
  A side may assign a name from before the `if` again. A new name that both sides of a branch
  assign, or the only side that goes on, exists after the `if`; any other new name of a
  branch does not. An `except` handler cannot assign a name from before its `try` again. Iterate with `w.map`, wait for an answer with `w.poll`, compute in an activity.
- `w.run_id` and `w.org` are the IDs of this run and its organization, to name the run
  in what it writes. In tests `w.org` is all zeros and `run.run_id` has the other.
- The body of a `w.map`, `w.spawn` or `w.group` sees only its own input,
  `config` and `trigger`, not the names of the function that calls it.
- Everything awaited except `w.value`, `w.intent` and `w.on_cancel`.

## Flow primitives (summary; exact signatures in reference.md)

| Need | Primitive |
|---|---|
| Name a value / branch | `w.value`, `w.branch` |
| Run Python | `await w.activity("step", "alias", inputs, retry={...})` |
| Read platform data | `await w.read("step", "alias", args={...})` |
| Ask until something is ready | `await w.poll("step", "alias", args={...}, until=lambda answer: answer["json"]["state"] == "done", every_s=30, timeout_s=1800)` |
| Ask an AI agent of the organization | `await w.ask("step", "alias", data={...})`, answered in the form of your schema. An answer is an opinion: approve what matters |
| Change something outside | `await w.effect("step", "cases.create@2", connection="cases", target=..., args={...}, operation_key=...)`. Without `operation_key` it is done once per run |
| Change something that a person approves first | `plan = w.intent(...)`, `ok = await w.approval(..., plan, reason="Isolate {host}", facts={"host": ...})`, then `await w.effect("step", plan, approval=ok)` |
| Say in one line what a run is about | `subject` of `[about]` in `workflow.toml` |
| Call another service | the operations `http.get@1` (a read), `http.query@1` (a search that is sent as a `POST`) and `http.send@1` (an effect), through a connection of the adapter `http@1` |
| Call an action of an extension | the operations `extension.request@1` (an effect) and `extension.read@1` (a read), through a connection of the adapter `lc@1` |
| Wait | `await w.signal(...)`: the answer is `["value"]`, and who sent it `["answered_by"]`. `await w.sleep("step", seconds=30)`, `await w.sleep_until(...)` |
| Go on when a person denies, or nobody answers | `try:` / `except Denied:` / `except NoAnswer:` |
| Know who decided | `ok["approved_by"]` of `w.approval`, and `denial["denied_by"]` in `except Denied as denial:` |
| Go on, or tell somebody, when a step fails | `try:` / `except Failed as failure:`, with `raise` at its end when the run should fail |
| Let an outside system answer by its own name, such as a ticket number | `await w.reference("step", "ticket", ticket_id)` before the `w.signal` |
| Let one run handle what belongs together | `group = await w.claim("step", key=...)`, then `group.joined` |
| Fan out / sub-flows | `w.map`, `w.spawn` + `w.join`, `w.group`, `w.subflow`. `w.map` returns `[{"state": "completed", "value": ...}]` (a failed item has `reason` instead of `value`), the others the plain value |
| Batch events for one key | `await w.collect("step", max_items=..., timeout_s=...)` |
| Live config and flags | `await w.flags("step", table="runtime_config")` |
| Key-value data | `await w.table_get`, `w.table_read`, `w.table_write` |
| Take a change back later in the flow | the opposite action as its own step, such as `sensor.rejoin@1`. It does not run after a cancel or a stop |

## The test loop

pytest is the dev loop. JSON suites are the build gate. `run.to_case` moves a
test from one to the other.

```python
from limacharlie.workflow.testing import Fakes, project

wf = project(".")

def test_low_priority_waits_then_scores():
    fakes = Fakes()
    fakes.events.at(60_000, {"detect_id": "d2", "priority": 1})
    fakes.tables["runtime_config"]["flags"] = {"shadow": False}
    run = wf.run("score", inputs={"detect_id": "d1", "priority": 1},
                 trigger={"kind": "dr", "key": "ws1", "delay_seconds": 900}, fakes=fakes)
    assert run.state == "completed", run
    assert run.step("batch").output == [{"detect_id": "d2", "priority": 1}]
    assert fakes.tables["entity_scores"]["ws1"]["score"] == 2
```

`examples/keyed-scoring/` is the whole project. Copy it, run
`limacharlie workflow lock --project .`, then
`limacharlie workflow test`.

- `limacharlie workflow test` runs pytest in the project with the plugin and
  every JSON suite case. Pass pytest options after `--`
  (`limacharlie workflow test -- -k shadow --cov=activities`). `--case SUITE/CASE`
  runs one suite case, `--no-suite` only pytest, `--junit FILE` a report.
- The plan runs in the same simulator as the regional build, on a virtual
  clock: delays, timers, `collect` waits and table TTLs are instant.
- Activities run in your interpreter, so coverage, fixtures and
  `monkeypatch` work. Fake one with `fakes.activities["alias"] = value_or_fn`.
  An activity cannot open a file to write, here or in production. Here only
  the thread of the activity is checked, not one that it starts.
- Reads, questions, effects and approvals never reach the network. An unfaked one fails
  the test with its step ID (`UnfakedCall`). Fake reads by alias
  (`fakes.reads["sensor"] = lambda args: {...}`), questions to an AI too
  (`fakes.asks["verdict"] = {...}`), effects by operation
  (`fakes.ok("cases.create@2", case_number=7)`, for every effect), approvals by
  step ID. Do not write a receipt by hand. A read or `fakes.effects[operation]`
  fake returns the operation's **full** result and must match its request
  (`limacharlie workflow schema sensor.get@2` prints it, offline); the error names
  the wrong field. The flow sees only the declared `projection`.
- A child workflow (`w.subflow`) runs when its project is given:
  `project(".", children=["../enrich"])`, or `workflow test --child ../enrich`
  for the JSON suite. It must build the package that the lock pins, and uses the
  same fakes. Or fake it by alias: `fakes.children["enrich"] = {...}`. A JSON
  suite case with neither its project nor a `subflow` observation is reported as
  `not decided locally`, and the command does not succeed: the regional build
  runs the real child.
- Raise `Fault(status, code)` from a fake to fail that step, for example
  `Fault("failed", "not_sent")` or `Fault("denied")`. A failed step ends the
  run: check `run.state` and `run.step(id).reason`. A step that reads a
  missing value fails without running. When that ends the run, `run.detail`
  names the value. It is empty when the run does not end as `failed`, for
  example because a map that tolerates failures let it go on.
- Tables are in memory with the engine's TTL, preconditions, `merge`/`incr`
  and `max_records`. Seed with `fakes.tables[alias][key] = value`, give
  types with `fakes.tables.define(alias, {"columns": {...}, ...})`, and read
  them back after the run.
- `run.step(id)` has `state`, `output`, `reason`, `branch` and `attempts`. It
  raises `KeyError` for a step that did not run, such as one of a branch that was
  not taken: write `assert not run.ran("save_score")`.
- A flow that writes a new column needs it in the `workflow_table` record, and
  in the tests' `fakes.tables.define`: without it the step fails with
  `table_invalid`.
- A raising activity fails its step; `repr(run)` shows the traceback.
- For a timestamp write `ctx.utc()`, and for text of others in a case or a message
  `ctx.printable(text, max_bytes=...)`, not a helper of your own.
- A failed `ctx.read` ends the attempt. The activity cannot catch it, here
  or in production.
- Promote a scenario into the build gate:
  `write_case("tests/workflow.json", run, "suite/case-id")`. The build runs
  your real activity code, so a run that used `fakes.activities` is refused
  unless the fake only raised a `Fault`. It also runs the code of an attempt that
  failed by itself, so repair the code first or the case expects that failure. The
  case checks the output, what each effect sent and the records that the run wrote. When the
  tests change the suite, `workflow test` runs everything once more with it.

It needs CPython 3.13 on the machine. The first command that needs the
toolchain downloads and verifies it. When that is not possible, the message
gives the `limacharlie workflow tool install` command to run (see the CLI docs).

A project keeps the generation of the toolchain that its `workflow.lock` is for,
and only `lock` changes that file. When a command says that the project is locked
for a generation that this limacharlie does not have, run
`limacharlie workflow lock --upgrade`, then publish again. If somebody locked it
with a newer limacharlie, update yours instead. When a project does not compile
and the diagnostic `older_generation` comes with it, the step may use something
that its generation does not have: `lock --upgrade` moves the project to the
newest one.

## Publish and activate

1. `limacharlie workflow lock --project .` then `limacharlie workflow build --project . --locked --out pkg.json` (offline check).
2. `limacharlie workflow publish --project . --idempotency-key KEY --wait 600`
   uploads once; the region builds and runs the JSON suite. The same command works again after a change of the
   project. It uploads nothing when the suite starts more than 64 activities: it runs the suite to count them when the
   flow could start more, and so does `validate --strict`. Note the
   `package_sha256`. With `reason` `wait_timeout` or `unavailable` only the wait
   ended: go on with `limacharlie workflow builds get --build-id ID --wait 600`.
3. Write two Hive records (Infrastructure as Code: `sync push`, Terraform or
   the API): `workflow/NAME` (package and profiles: `config`, `tables`,
   `connections`, `targets`, `children`) and `workflow_policy/NAME` (package,
   profile, grants and live controls). `limacharlie workflow render NAME ...`
   writes both offline. Never copy a policy for one organization: put what differs into `values/OID.json` and render
   with `--org-values values --org-out 'orgs/{oid}/workflow-NAME.yaml'`. `limacharlie workflow policy draft --project .` prints the smallest
   policy for the project, and `workflow validate --profile-file F --policy-file F --rules DIR`
   says what a policy, a profile or a rule's `inputs` lacks. It also warns when a rule reads a field that no live
   alert has, such as `$path: ts`: that one is added when the alert is stored, so use `gen_time`. And it warns when the rule
   needs what only some alerts have, such as `{{ .detect_mtd.level }}` or `$path: priority`, for its `key` or for an input that
   the workflow requires: for an alert without it no run begins. Write `'{{ default "" .detect_mtd.level }}'`, or make the input
   optional. For a rule file in
   the form of `dr set`, which has no name, give `policy draft` `--rule-name NAME`. **Writing an enabled policy activates the release.**
4. Check: `limacharlie workflow status get NAME`. States: `ready`,
   `awaiting_review`, `paused`, `disabled`, `denied`, `revoked`, `blocked`
   (read `reason`). With `require_review`, `standing` is the release that new
   starts use until somebody approves the update: without it nothing starts.

Policy grants a flow needs: `tables: {RECORD_NAME: read | write}` (the names of the
`workflow_table` records that the profile binds, not the aliases),
`dr_rules`, `allow_manual`, `operations`, `connections`, and `extensions` for
`cases.create@2` (`ext-cases/create_case`), `cases.note@2` (`ext-cases/add_case_note`),
`notify.person@1` and `notify.person@2` (`ext-feedback/send_notification`): without it the policy is refused
with `GRANT_EXCEEDED`. `http_hosts` lists each host that `http.get@1`, `http.query@1` and `http.send@1`
may call. `ai_agents` lists the `ai_agent` records that `w.ask` may use, and `limits.ai_tokens` says how
many tokens one run may use. Live controls
(`paused`, `max_active`, `max_starts_per_hour`, `max_events_per_hour`,
`max_events_per_source_hour`, `queue`, `source_orgs`, `keep_releases`,
`max_start_delay_seconds`, `owner`, `monitor`, `approvers`) change without a new release: in the policy's file, or
for a policy that no file is the source of with `limacharlie workflow policy update NAME --monitor-channel soc
--monitor-failures --monitor-approvals --max-start-delay 30m`.

## Operate

- Start: `limacharlie workflow run start NAME --input-file e.json --key HOST --delay 15m [--flush]`. With
  `--wait 600` it waits for the end and exits with 0 only when the run completed.
  The receipt's `outcome` is `started`, `queued` (added to the run that owns
  the key) or `pending` (waiting for capacity).
- Answer a run that waits: `limacharlie workflow run signal --run-id ID --name NAME --value-file F`,
  or by the outside name that the flow bound with `w.reference`:
  `limacharlie workflow run answer --workflow NAME --kind ticket --reference SEC-42 --name ticket_update --value-file F`.
  `kept: true` in the receipt says that no step waits for it yet: the run keeps the value for its next wait.
- Backlog: `limacharlie workflow queue list NAME`, `limacharlie workflow health get NAME`.
- A rule matched and no run began: `rule_faults` of `limacharlie workflow health get NAME` has the reason (`input_missing`,
  `input_invalid` or `key_missing`), the number, the rule and the inputs. Give the field a default in the rule, or take the input
  out of `required`: the run then begins without it, and `inputs_missing` of the run names it. For all
  orgs: `limacharlie workflow fleet attention --kind rule_fault --all`.
- Flags (not a release): `limacharlie workflow records merge --table runtime_config --key flags --set shadow=true`.
  It prints its idempotency key on stderr first: pass it back with `--idempotency-key` if the outcome was uncertain.
- History and rollback: `limacharlie workflow history NAME`, then
  `limacharlie workflow rollback NAME --back 1` (or `--to RELEASE_SHA`). One
  Hive write: the old package, profile and grants with today's live controls.
  It prints the activation status. If the write fails, try again with `--to` and
  the `release_sha256` in the error, not `--back`. A release older than `keep_releases` must be
  re-published from its commit.
- Fleet: `limacharlie workflow fleet status --workflow NAME --all` shows which
  release each org runs. With `--expect PACKAGE_SHA256` it exits 4 when an org runs another one. An
  update that nobody has approved yet counts as behind when `standing`, which names what runs until then, is on another
  package. With `--health`, `connection_problems` says that connections of a workflow cannot sign in: its `state` stays
  `ready`, and `workflow health get NAME` in that org names them. Look for `unknown` items: an org whose site does not
  answer is listed as `unknown` with `SITE_UNAVAILABLE` (`NOT_SUPPORTED`: its region cannot answer yet, so the
  org may have workflows that nobody read; `NOT_OPEN`: Workflows is not open there). The exit status is 3 when an org is `unknown`
  for another reason than `NOT_OPEN`: do not take the list as complete then. If a later page fails, it exits 4 (or 3)
  with the items it has and a `cursor` to resume from. `fleet attention --all` lists the runs that failed or wait for a person.
  Both leave out the organizations where you lack the permission. An empty list is good news only when `asked` is above
  0, and only for those: `not_allowed_count` says how many are left out. Without `asked` the service cannot tell.
- Emergency: `limacharlie workflow fleet stop --workflow NAME --group G --reason "..."` ends the running runs and
  refuses new ones until `fleet lift --stop-id ID`. Look first with `--dry-run`. A stop, a cancel, a revocation and
  the deadline of a run take nothing back: hosts that the workflow isolated stay isolated until someone reconnects
  them. Tell the user which ones: `fleet stop-changes --stop-id ID` (`--reconnect-file F` writes the command for each host; never run them yourself), or `run changes --run-id ID --hosts-isolated`. Never add `--yes` for a stop, a lift,
  `fleet set-secret` or `fleet save-policies` that the user did not ask for. After a partial failure send the
  same command again with the stop ID, or with the same `--results` file. Never put the value of a Secret
  into a command: it goes into a file.
- After a restore from a backup, most actions of older runs wait with the reason `restored`, because they may have been
  done already. `workflow held list` shows them, isolated hosts first. Its help names the writes that do not wait, so an
  empty list does not say that nothing happened twice. Whether to send or drop them is the user's decision:
  show the `--dry-run` of `held send` or `held drop`, say that a sent action may happen a second time and that a host
  stays isolated after a drop (`--reconnect-file F` keeps the command for each), and never add `--yes` yourself.
- Reviews: `limacharlie workflow review list` lists releases awaiting review.
  Whoever has `workflow.approve` can approve a release, also one that they saved, and decide an approval that a
  run waits for, also of a run that they started. When the policy has `approvers`, only those decide in a run.
  So never approve a release or an action without being asked: show the user `review target` or `run approval`,
  and what stderr says with it, and let them decide. stderr also says when they cannot decide it, and why.
  `--note TEXT` with a denial or a revocation says why: write what the user said, and ask them when they gave no reason.
- A workflow that is `blocked`: `status get NAME` says on stderr what a person has to do (`remedy`). Tell the user. Save a
  policy or publish only when they ask for it.
- A review although nobody saved the policy: when a connection, a Secret or an AI agent that the workflow uses changes, the
  service prepares the release again. With `require_review` it waits for a review, and nothing starts until then.
  `review target`, `review list`, `history`, `status get` and `fleet status` name what changed (`renewed`).
- Plan for PR review: `limacharlie workflow graph --format mermaid`.

## Debugging

- Compile errors print as `flow.py:12:9: error[await_required]: ...` with the
  source line, a caret and a hint (human output; `--output json` keeps the span in
  `diagnostics[].span`). The hint line says what to write instead. The
  common ones are in `reference.md`.
- A failed run: `limacharlie workflow run get --run-id ID`, then
  `run jobs --run-id ID --state failed --all` (also `blocked`, `timed_out` and
  `needs_resolution`) finds the step. If all four are empty, look in `subflow`
  (the step waits for a child run that needs resolution) and `cancelled`. When
  the step has a `child_run_id`, repeat with that run ID (`run list
  --parent-run-id ID --all` lists all the runs that a run started). Then `run graph`
  (per-step counts), `run io` (what a step took and returned, or in `response` what a service or extension said when it refused, with `--step-id` for the step that was refused: needs
  `workflow.evidence.get`, and `inspect_step_values: true` with `inspect_seconds` in the
  policy when the run began), `run events`.
- A run in `needs_resolution` has not failed: a person has to say whether an action happened. `run list --state
  needs_person` lists it, `--state failed_any` and a D&R rule on `workflow_run_failed` do not. Add
  `workflow_run_unclear` to that rule.
- A run that a person denied has not failed either: `state` is `blocked` and `reason` is `denied`. The failure counts,
  `--state failed_any` and `workflow_run_failed` leave it out, and `denied_last_day` of `health get` counts it.
- The event `workflow_rebuild_required` in the `deployment` stream names the workflows (`workflows`, at most 100, and
  `count`, up to 1000) that stop at `rebuild_by_ms`: `workflow lock --upgrade`, build and
  release each of them again before then.
- A failed build: `limacharlie workflow builds get --build-id ID` and
  `builds report`; the diagnostic `step_id` names the phase.
- Reproduce locally: write a pytest test with the same inputs and fakes, or
  `limacharlie workflow replay --package pkg.json --evidence export.json`. A
  run with activities replays only in its region: `limacharlie workflow run replay`.
  Only a recorded run can be replayed or exported: its policy had `capture` when it
  started. Without a recording the answer is `not_found`. A recorded run is `denied`
  when the live policy no longer has `capture`.
