# Workflows (experimental)

Use `limacharlie workflow` to author, publish and run automations. Start them
manually, from a D&R rule, by signed webhook, on a schedule or as a child
of another workflow. The service is experimental and available to selected
organizations. Local commands such as `workflow digest` work without access.
This guide covers CLI 5.19.0. Run `limacharlie workflow catalog` to see
which features your organization has.

Workflows commands accept up to 64 levels of nested JSON objects and arrays,
including webhook bodies, test cases and private service responses.

A workflow is two Hive records under the same name, a slug matching
`^[a-z][a-z0-9_-]{0,63}$`:

| Record | Hive | Holds | Permissions |
|---|---|---|---|
| Source | `workflow` | `{"source": "<definition as JSON text>", "revisions": [...]}`, stored byte for byte | `workflow.get`, `workflow.set`, `workflow.del` |
| Policy | `workflow_policy` | `sha256` of the exact source it approves, trigger and action grants, identity, connections, and [governance, inspection and sharing settings](#governance-inspection-and-sharing-in-the-policy) | `workflow_policy.get`, `workflow_policy.set`, `workflow_policy.del` |

The policy must grant each trigger and action the workflow needs. The two records have separate
permissions on purpose: writing a source never changes what it may reach or
which key it runs with, and a changed source does not run until a policy writer
pins its new digest. The CLI never writes a policy as a side effect.

The runtime runs exactly the source whose digest is the policy's `sha256`,
taken from `source` or from `revisions`. Credentials never go in a source:
HTTP and connector steps name a policy connection, and a source cannot declare
one.

## Exact bytes

The policy pins the SHA-256 of the source's exact UTF-8 bytes, final newline
included. Reformatting the JSON, or an editor that adds or strips a newline,
changes the digest. So the CLI reads and writes source files as raw bytes:

- `--file` arguments are read as bytes (no newline translation, no BOM
  stripping) and stored unchanged.
- `workflow get --source-out FILE` and `workflow get --source` write the stored
  bytes with nothing added.
- `workflow digest --file FILE` prints the digest locally.

## Authoring

None of these store or run anything. Each needs `workflow.set`.

```sh
limacharlie workflow catalog                    # actions (control/read/write), input types, limits
limacharlie workflow catalog --example > example.json
limacharlie workflow validate --file wf.json    # digest and step count, or the refusal
limacharlie workflow simulate --file wf.json \
    --inputs-json '{"sid": "...", "register": true}' \
    --mocks-json '{"lookup": {"hostname": "h1"}, "review": {"decision": "approve"}}'
```

`simulate` sends no action, resolves no secret, does not sleep and stores no
run. Each remote action takes the output you mock for its step id; an approval
step takes `{"decision": "approve"}` or `{"decision": "deny"}`. A step with no
mock blocks the simulation. The answer has `state` (`completed`, `blocked`,
`denied` or `invalid`), `sha256`, per-step results and `issues`; the command
exits 4 when the state is `invalid`.

`import-story` converts an exported story (its raw JSON) into a draft source:

```sh
limacharlie workflow import-story --file story.json --source-out draft.json
```

It returns `compatible`, `issues` and, only when every part of the story can be
carried over, the draft `source` and its `sha256`. The draft is never saved,
published or run: review it, validate and simulate it, then save it yourself.
The command exits 4 when the story is not compatible. Requests are limited to
1 MiB.

## Publishing

```sh
limacharlie workflow save inventory --file wf.json               # create; refused if it exists
limacharlie workflow get inventory                               # etag, digest, metadata
limacharlie workflow save inventory --file wf.json --etag <etag> # replace that revision
```

A replace keeps the record's earlier sources in `revisions`, newest first, so
the approved source keeps running while the new one waits for a policy writer.
At most 10 earlier sources are kept and every source together is at most
512 KiB: the oldest go first, and the approved one is never dropped. When one
has to go, the CLI reads the approved digest from the policy
(`workflow_policy.get`), or takes it from `--approved-sha256`. `--no-revisions`
keeps no earlier source, and is refused while the policy approves one of them.
Replacing reads the record first, so it also needs `workflow.get`.

A policy writer, who has reviewed the exact file, then approves it:

```sh
limacharlie workflow policy set inventory --source-file wf.json --allow-manual \
    --dr-rule general.register-device \
    --identity hive://secret/inventory-key \
    --http-host inventory.example.org
```

`policy set` creates the policy, or with `--etag` replaces it whole (anything
not given is denied). For a new revision of the source, `policy pin` changes
only the digest and keeps the rest, fenced by the policy's current revision:

```sh
limacharlie workflow policy pin inventory --source-file wf.json
```

Pin a digest computed from the file you reviewed (`--source-file`), or give it
with `--sha256`; with both, they must match. Binding `--identity`, a
connection's secret or `--webhook-secret` also needs access to that secret.

### Revisions and rollback

```sh
limacharlie workflow revisions inventory                       # digests kept, current first
limacharlie workflow get inventory --revision <sha256> --source-out old.json
limacharlie workflow rollback inventory --sha256 <sha256>      # restore it as the draft
```

`rollback` makes the earlier source the record's `source`, byte for byte, and
moves the current one into `revisions`. It never changes the policy: unless the
restored digest is already the approved one, a policy writer reviews it and pins
it with `policy pin`. Needs `workflow.get` and `workflow.set`.

### Connections, triggers and subflows

```sh
limacharlie workflow policy set inventory --source-file wf.json \
    --http-host inventory.example.org --http-host auth.example.org \
    --connections-file connections.json \
    --webhook-secret hive://secret/inventory-hook --allow-schedule --allow-subflow
```

`connections.json` maps a connection name (a slug) to the credential an HTTP or
connector step may use by name. At most 16:

```json
{
  "inventory": {"host": "inventory.example.org", "secret": "hive://secret/inv-token", "kind": "bearer"},
  "tickets": {"host": "inventory.example.org", "secret": "hive://secret/tickets", "kind": "api_key", "header": "X-Api-Key"},
  "crm": {"host": "inventory.example.org", "secret": "hive://secret/crm", "kind": "oauth2",
          "token_url": "https://auth.example.org/oauth/token"}
}
```

| `kind` | The secret holds | Extra field |
|---|---|---|
| `bearer` | the raw token | |
| `basic` | `user:password` | |
| `api_key` | the raw key | `header` (required) |
| `oauth2` | JSON `{"client_id", "client_secret", "refresh_token"}` | `token_url` (required, absolute `https`) |

`host` and the `token_url` host must also be `--http-host` entries.

A source may declare `"triggers": {"webhook": true, "schedule": {"cron": "*/5 * * * *",
"timezone": "America/Vancouver", "missed": "skip", "inputs": {}}}`. The webhook
starts runs only while the policy names a `--webhook-secret`; the schedule only
with `--allow-schedule`. `--allow-subflow` lets another workflow start this one
as a `subflow` step.

### Start from a detection and response rule

For a workflow named `inventory` that expects a string `sid` and a numeric
`pid`, add this response to an endpoint rule that matches events with a
numeric `PROCESS_ID`. A template renders a string. A `$path` preserves the
field's JSON type.

```yaml
respond:
  - action: start workflow
    workflow: inventory
    inputs:
      sid: "{{ .routing.sid }}"
      pid: {$path: event/PROCESS_ID}
```

For a rule named `register-device` in `dr-general`, include
`--dr-rule general.register-device` when setting the policy, as above.
Keep the other grants when replacing a policy. The rule and the workflow
are separate records. A missing path or a resource ACL on the event
prevents delivery.

### Signed webhooks

A webhook carries no LimaCharlie credential: `POST
/v1/workflows/<oid>/hooks/<workflow>` with the run inputs as a JSON object
(at most 64 KiB) and three headers: `X-Workflow-Timestamp` (unix seconds, within
300 seconds of the service's clock), `X-Workflow-Id` (your id for the delivery,
1-128 ASCII letters, digits, underscores or hyphens) and `X-Workflow-Signature`, the lowercase hex HMAC-SHA256,
keyed with the secret's raw content (at least 32 bytes), of
`timestamp + "." + oid + "." + workflow + "." + id + "." + body`.

```sh
printf '%s' "$HOOK_SECRET" > hook.key       # no trailing newline: the file is read byte for byte
limacharlie workflow webhook sign inventory --body-file in.json --secret-file hook.key --id d-42
limacharlie workflow webhook send inventory --body-file in.json --secret-file hook.key --id d-42
```

`sign` prints the path and headers and sends nothing; `send` posts once and
prints the run receipt. Neither prints the secret or the body. Repeat an
uncertain `send` with the same `--id`.

Both records are created enabled, and an update keeps the record's metadata.
A disabled source or policy stops new starts and blocks further effects of
existing runs; re-enable one with
`limacharlie hive enable --hive-name workflow --key NAME` (or `workflow_policy`),
which needs `workflow.set.mtd` (or `workflow_policy.set.mtd`).

### Governance, inspection and sharing in the policy

Where the catalog announces `governance`, `inspection`, `shared_connections`,
`records`, `monitoring` or `private_actions`, a policy can also say:

| Flag (`policy set`) | Policy field | What it does |
|---|---|---|
| `--inspect-seconds N --inspect-field P` | `inspect_seconds`, `inspect_fields` | For N seconds (60 to 604800) after a run is created, `run inspect` shows those exact scalar fields (1 to 64 dotted paths that start with a step id or `input`, then slugs or zero-based array indexes). Both or neither. |
| `--shared-connection ALIAS=RECORD` | `shared_connections` | Use a `workflow_connection` record under ALIAS. Aliases never repeat an inline connection; at most 16 connections in all. Its hosts must also be in `http_hosts`, and you must be able to read the record and its secrets. A change or deletion takes effect at the next step, and a missing one fails closed. |
| `--require-review` / `--require-tests` | `require_review`, `require_tests` | Admit new starts only of a digest with an independent review approval / whose team tests the service ran and passed. |
| `--owner TEXT` | `owner` | Who owns it (1 to 128 bytes; display only). |
| `--max-active N` / `--max-starts-per-hour N` | `max_active`, `max_starts_per_hour` | At most 1 to 1000 active runs / 1 to 10000 starts an hour. |
| `--paused` | `paused` | Refuse new starts. |
| `--monitor-json '{...}'` | `monitor` | `failures`, `silence_seconds` (300 to 2592000), `slow_seconds` (1 to 86400), `volume_per_hour` (1 to 10000), `channel`. Alerts show in `workflow monitors`. |
| `--table T=read\|write` | `tables` | Grant a shared typed table (write includes read; at most 16). |
| `--ai-agent A --ai-max-budget-usd X --ai-max-steps N` | `ai_agents`, `ai_max_budget_usd`, `ai_max_steps` | AI agents it may call, the per-run budget (above 0, at most 100 USD) and steps (1 to 16). All three or none. |
| `--private-action A` | `private_actions` | Private actions a signal step may wait on (1 to 16; see [Private integrations](#private-integrations)). |

None of these fields can be set from a source. Any new grant has to be pinned
again by a policy writer.

### Contextual launch

A source may declare a root `launch` list (1 to 6 entries, one per kind):
which declared inputs a selected item fills.

```json
"launch": [{"kind": "detection", "bindings": {"detection_id": "detect_id", "sid": "sid"}}]
```

Kinds and their fields: `detection` (`detect_id`, `cat`, `sid` strings;
`detection` object), `sensor` (`sid`, `hostname`; `sensor`), `sensors`
(`sids` array), `case` (`case_number` number, `case_id` string, `case`),
`event` (`event` object, `sid`, `event_type`), `artifact` (`artifact_id`,
`sid`, `path`; `artifact`). Types must match exactly. Nothing starts on its
own:

```sh
limacharlie workflow launch inputs --file wf.json --kind detection --item-file det.json \
    --input reason=triage > inputs.json
limacharlie workflow run start my-flow --idempotency-key k1 --inputs-file inputs.json
```

`launch suggest --kind K` proposes bindings for inputs named `detection_id`,
`detect_id`, `sid`, `sids`, `case_number`, `case_id` or `artifact_id`. Both
commands are local.

## Runs

| Command | Permission |
|---|---|
| `workflow run start NAME --idempotency-key KEY [--inputs-json ...]` | `workflow.exec` |
| `workflow run list [--state STATE] [--workflow NAME] [--step STEP] [--cursor C] [--all]` | `workflow.run.get` |
| `workflow run get RUN_ID` | `workflow.run.get` |
| `workflow run replay RUN_ID [--file SRC]` | `workflow.run.get`, `workflow.set` |
| `workflow run approve RUN_ID --step S --approval-id A` | `workflow.approve`, `workflow.run.get` |
| `workflow run deny RUN_ID --step S --approval-id A` | `workflow.approve`, `workflow.run.get` |
| `workflow run cancel RUN_ID` | `workflow.cancel` |
| `workflow run recover RUN_ID --step S --expected-seq N` | `workflow.run.get`, `workflow.exec`, `workflow.approve` |
| `workflow run signal RUN_ID --step S --signal-id ID --data-file F` | `workflow.run.get`, `workflow.exec` |
| `workflow run inspect RUN_ID` | `workflow.run.get`, `workflow.get`, `workflow_policy.get`, `workflow_policy.set` |
| `workflow run reconcile RUN_ID --expected-seq N --outcome applied\|not_applied` | `workflow.run.get`, `workflow.exec`, `workflow.approve` |
| `workflow answer (--answer JSON \| --answer-file F) [--run-id R] [--step S]` | `workflow.run.get` |

Writes (start, approve, deny, cancel, recover, signal) are sent once and never retried by the
CLI. `--idempotency-key` is required and is yours: if a start's answer is lost,
run the same command again with the same key and inputs to get the same run.
Keys are scoped to the caller and organization. Reusing a key for different inputs or another workflow is a conflict. Approval ids
are single use; read the run (`run get`) to see whether an uncertain decision
was recorded. A run cancelled while a write is in flight ends `unknown`, since
the remote request cannot be recalled.

`run list --step review` finds every run that visited `review`, including
runs that finished. Use `--step invoke.report` for the `report` step of
a child started by `invoke`. Combine with `--state` to filter by current
run state. Use `run get` to see the current step.

`run list --state approval` lists runs waiting for an approval. While an
approval step needs more than one approver (`required_approvals`, 1 to 5,
distinct people), `run get` shows `approvals_required` and
`approvals_received`; any authorized deny ends it.

`run recover` resumes a failed run from its failed step. Only a failed read or
transform step under the same pinned policy is recovered: a write, an unknown
outcome or an expired run is refused. `--expected-seq` is the run's `seq` from
`run get`, so a run that moved on is not touched. The answer is a receipt.

`run signal` delivers a JSON object to a run waiting on a `signal` step (`run
get` shows its `signal_id`); the object becomes the step's output. A signal
never fulfils an approval. Recover and signal count against the run quota.

`run inspect` shows only the policy's `inspect_fields` that hold a scalar, only
while the run's inspection window lasts, and only with the run's policy still
granting them. A field may be missing. It is the only way to read a run's
values.

`run reconcile` records, after you checked the external system, whether a
write that ended `unknown` was applied. The run keeps its state and gains one
event (`reconciled_applied` or `reconciled_not_applied`). Sent once.

`run get` also shows, where the service has them, `private_action` while the
run waits on a private signal step, `prompt` (`question` and optional
`fields`, `assignees`, `deadline`) and `usage` (`cost_usd`, `input_tokens`,
`output_tokens`).

### Answering an `ai.ask` step from its AI Session

An `ai.ask` step starts one of the org's AI agents as an AI Session and waits
for its answer. The session's environment holds `LC_WF_RUN_ID`, `LC_WF_STEP`
and a one-time `LC_WF_ANSWER_TOKEN`, and its LimaCharlie identity is the
`ai_agent` record's own key, which needs `workflow.run.get`. The session
answers once:

```bash
limacharlie workflow answer --answer-file answer.json
```

- The answer is a JSON object holding exactly the fields the step declared
  (every one, no others), at most 16 KiB. Duplicate keys, `NaN` and
  `Infinity` are refused locally.
- The token is read from `LC_WF_ANSWER_TOKEN` only. There is no flag for it,
  so it never lands in a command line, a shell history or the session
  transcript. An answer that contains the token is refused before sending.
- The answer is sent once and never retried. The CLI prints the receipt
  (`run_id`, `state`, `sha256`); neither the token nor the answer appears in
  output, errors or debug output.
- Refusals: `bad_request` (400) means the answer does not match the declared
  fields; nothing was recorded and the step still waits, so fix it and send
  it again before the step's timeout. `forbidden` (403) is a wrong token,
  `not_found` (404) an unknown run, and `conflict` (409) a step that was
  already answered, timed out or whose run is over. A 403 without a code
  means the key lacks `workflow.run.get` (or is an API key without a key id).
- An answer is the step's output, never an approval. A key that answered a
  run cannot decide that run's approvals.

SDK: `Workflows(org).submit_answer(run_id, step, token, answer)`.

`run get` includes, where the service has it, a `trace`: per step its `use`,
`state`, `reason`, `duration_ms` and the names of its output `fields`, never
their values.

`run replay` shows the recorded path. Use `workflow simulate` with sample inputs
for custom responses. Replay omits step outputs.
For older runs, supply the exact approved source with `--file`. A different
digest is refused. A simulation whose state is `invalid` exits with code 4.

## Studio

The console includes a built-in template gallery and bulk recovery. The
CLI manages team templates through `workflow library` and recovers one
run at a time with `workflow run recover`.

### Impact

`workflow impact` simulates a source against up to 32 sample inputs at once and
returns counts only: samples per final state, per step how often it was
visited, skipped or blocked (an action is visited when attempted, including
the first blocked step), branch counts, and each sample's state, reason and
step. The result `id` is the sample's index. No input, mock, argument or output
comes back. It is side-effect free (no action, no write, no external call) but
counts against the run quota and is sent once. Needs `workflow.set`.

```sh
limacharlie workflow impact --file wf.json --samples-file samples.json --mocks-file mocks.json
```

`--samples-file` holds a JSON list of input objects (or an object keyed `"0"`
to `"31"`).

To see how a workflow would have handled recent detections, use
`--from-detections`. The CLI reads the detections with your own credentials
through the detections API (`insight.det.get`), maps fields to the source's
declared inputs locally, and sends only the mapped samples. The service never
reads detections for an impact. It is bounded: a window of at most 30 days
(`--since 7d`, or `--start`/`--end`), at most `--scan-limit` detections read
(default 200, at most 1000), at most `--limit` samples (default and maximum 32).

```sh
limacharlie workflow impact --file wf.json --from-detections --since 7d \
    --category my-rule --map sid=routing/sid --map path=detect/event/FILE_PATH \
    --inputs-json '{"dry_run": true}' --mocks-file mocks.json
```

`--map INPUT=PATH` (or `--mapping-file`, a JSON object) names a `/`-separated
field path in the detection. List indices and the duration in `--since` use
ASCII digits (0–9). List indices start at zero. `--inputs-json`
gives fixed inputs every sample shares. Inputs are typed as the source declares
them (`string`, `number`, `boolean`, `object`, `array`): a detection whose
mapped value is missing or of another type is skipped. `sampling.skipped`
counts the skips by input and reason, and `origins` maps each sample index to
its `detect_id`. No detection value is printed.

### Regression fixtures

`workflow test` runs typed fixtures against a source. Each case's inputs are
checked locally against the declared input types first (every declared input,
its exact type, nothing else); a case that does not fit fails without a call.
The others are simulated one by one. The report lists, per case, the state and
any mismatch (states, reasons and issue codes only). Exit code 4 when a case
fails, so it fits a CI job. Needs `workflow.set`.

```json
{"cases": [
  {"name": "approved path",
   "inputs": {"sid": "...", "register": true},
   "mocks": {"lookup": {"hostname": "h1"}, "review": {"decision": "approve"}},
   "expect": {"state": "completed", "steps": {"notify": "completed"}}},
  {"name": "denied by the reviewer",
   "inputs": {"sid": "...", "register": true},
   "mocks": {"review": {"decision": "deny"}},
   "expect": {"state": "denied"}}
]}
```

```sh
limacharlie workflow test --file wf.json --fixtures fixtures.json
```

`expect` takes `state` (`completed`, `blocked`, `denied` or `invalid`), `steps`
(step id to state), `reason` and `issues` (issue codes, any order).

### Operations

`workflow operations [--workflow NAME] [--window 1h|24h|7d|30d]` counts recent
runs by workflow and state, with each workflow's last run and p50/p95
durations where known. At most the 5000 most recent runs are counted;
`partial` is true when the window holds more. No run payload. Needs
`workflow.run.get`.

### Reviews

A revision (named by `--source-file`, the exact source, or `--sha256`) can be
discussed before a policy writer pins it. Reviews are discussion only: no
review changes a workflow or a policy, and approving one does not make it run.
Never put a secret in a comment (at most 2 KiB; `--message-file` reads it from
a file). The CLI sends a review write once. If it reports an unknown outcome,
run `workflow review list NAME --sha256 D` to check whether the comment or
decision was recorded before submitting it again.

| Command | Permission |
|---|---|
| `workflow review list NAME --sha256 D` | `workflow.get` |
| `workflow review request\|comment\|resolve\|withdraw NAME --sha256 D [--message M] [--thread ID]` | `workflow.get`, `workflow.set` |
| `workflow review approve\|changes NAME --sha256 D [--message M]` | `workflow.get`, `workflow_policy.set` |

The requester cannot approve their own request.

### Connection checks

`workflow connection check NAME --connection C --action A` runs the provider's
fixed read-only check through a connection the workflow's approved policy
already grants. No URL, header or credential can be given and none comes back:
the answer is a status, `ok`, `unsupported`, `denied` or `unavailable` (exit
code 4 unless `ok`). Sent once; counts against the run quota. Needs
`workflow_policy.get`, `workflow_policy.set` and `secret.get`.

### Read previews

`workflow preview NAME --step S --source-file wf.json [--input ...]` runs one
read step of the approved source once and prints its declared fields. Nothing
is stored and no run is made. Only an eligible read (a sensor read, a read-only
LimaCharlie call or a typed connector read) with arguments from inputs or
literals; no HTTP step, write, table, subflow or fan-out. `--environment test`
(the default) uses the shared connection's `test_secret`; `live` the real
credential. Sent once; counts against the run quota. Needs `workflow.get`,
`workflow.set`, `workflow_policy.get`, `workflow_policy.set`, `workflow.exec`
and `secret.get`.

### Shared records

| Command | Hive | Permission |
|---|---|---|
| `workflow connection list\|get\|set\|delete` | `workflow_connection` | `workflow_policy.get` / `.set` / `.del`, and access to each secret named |
| `workflow library list\|get\|set\|delete` | `workflow_library` | `workflow.get` / `.set` / `.del` |
| `workflow table list\|get\|set\|delete` | `workflow_table` | `workflow_policy.get` / `.set` / `.del` |

Writes create only, unless `--etag` names the revision to replace.

- A connection is `{host, secret, kind, header?, token_url?, test_secret?}`,
  the same rules as a policy's inline connection. It names secrets and never
  holds one. Rotate by replacing the secret's bytes.
- A library record is `{kind, content, workflow?}`: `tests` (named after its
  workflow), `template` or `canvas` (with `workflow`). `content` is JSON text of
  an object, at most 256 KiB, no duplicate keys and no Hive secret reference.
  It is data and never runs. Tests are
  `{"version": 1, "cases": [{"name", "inputs", "mocks", "expect": {"state", "steps"}}], "canvas"?, "suites"?}`,
  at most 32 cases.
- A table is `{columns: {column: type}, ttl_seconds}`: 1 to 32 columns of
  `string`, `number`, `boolean`, `timestamp`, `detection`, `case` or `run`,
  and a row TTL of 60 to 2592000 seconds. A `table` step uses it with
  `"table": "shared.<name>"` when the policy grants it.

`workflow records search TABLE [--all]` lists rows, 50 a page (`--all` reads at
most `--max-pages`, 20 by default). `records put` creates a row, or replaces it
with `--etag`; `records delete` needs `--etag` and `--confirm`. Search needs
`workflow.run.get`, `workflow_policy.get` and `workflow_policy.set`; put and
delete add `workflow.exec`, and are sent once.

`workflow monitors [--workflow NAME]` lists recent alerts (at most 100): the
workflow, a fixed `kind`, the time, `state` and, when there is one, the run.
Needs `workflow.run.get`.

### Private integrations

A `signal` step with `"private_action": "<slug>"` and
`"responder": "apikey:<key id>"` waits for a runner inside your network. The
policy must grant the action (`--private-action`). The runner reads a run only
when its workflow, approved digest, step and private action all match an action
in its local config. It then sends that action's one fixed HTTPS GET to one
fixed private address and signals back only the scalar fields the config maps.
Nothing from the cloud chooses an address, path, header or method, and the
runner never writes to the private service.

```sh
limacharlie workflow private check --config /etc/lc-private/runner.json   # local, no network
limacharlie workflow private run --config /etc/lc-private/runner.json     # or --once for a scheduler
```

```json
{"version": 1, "oid": "<oid>", "api_key_file": "/etc/lc-private/api_key", "poll_seconds": 30,
 "actions": [{"workflow": "enrich-asset", "sha256": "<approved digest>", "step": "asset",
   "action": "cmdb-asset",
   "endpoint": {"address": "10.20.30.40", "port": 443, "server_name": "cmdb.corp.internal",
     "ca_file": "/etc/lc-private/cmdb-ca.pem", "path": "/api/v2/summary",
     "credential_file": "/etc/lc-private/cmdb-token", "credential_header": "Authorization",
     "credential_prefix": "Bearer ", "timeout_seconds": 10, "max_response_bytes": 65536},
   "fields": {"owner": "data.owner", "open_tickets": "data.tickets.0.count"}}]}
```

- **Key.** `api_key_file` holds a dedicated org API key with exactly
  `workflow.run.get` and `workflow.exec`. The runner refuses a user key, a key
  for another org, or a key with any other permission, and checks again on
  every cycle. Its key id (`kid` in its token) is the signal step's
  `responder`. Its token is never written to the shared token cache.
- **Files.** Use regular files for the configuration, CA bundle and credentials.
  Supply only standard PEM `BEGIN CERTIFICATE` blocks in the CA bundle.
  The runner rejects mixed bundles with other PEM block types.
  Symbolic links are refused. The API key and `credential_file` must be readable by the runner's
  user only; the config and `ca_file` must not be writable by others. No secret
  goes in the config, an argument or the environment.
- **Network.** `address` is an IP literal in 10/8, 172.16/12, 192.168/16 or
  fc00::/7. Loopback, link-local, metadata, multicast and IPv4-mapped addresses
  are refused. No DNS lookup, no proxy and no redirect. TLS 1.2 or later,
  verified against `ca_file` alone and `server_name`. The answer must be JSON,
  at most `max_response_bytes` (up to 1 MiB) within `timeout_seconds` (up to 30).
- **Data.** Each `fields` entry maps an output name to a dotted path in the
  answer. Only strings (up to 1 KiB), finite numbers, booleans and null are
  sent; anything else, or a missing path, is left out.
- **Bounds.** At most 4 pages of waiting runs per workflow and 50 answers per
  cycle. A failed private request is tried at most 3 times, with backoff; a
  signal is sent once.
- **Logs.** Run ids, workflow and action names, counts and fixed error codes.
  Never a token, a credential, an answer or signal data.

### Preflight and staged rollouts

`workflow preflight NAME` reads the source and policy and reports whether they
agree: both present and enabled, the policy approves the stored source or a
kept revision (`draft_pending` when an earlier revision runs), and something
can start it. `--expected-file`/`--expected-sha256` report drift from the
source you mean to have deployed (`unexpected_source`), and
`--expected-policy-sha256` from the digest the policy should pin
(`unexpected_policy`). Exit code 4 when the records are not ready. Needs
`workflow.get` and `workflow_policy.get`; a record you may not read is reported
as `unauthorized`, a region without Workflows as `unsupported_region`.

A staged rollout keeps one source in every organization (with the previous one
in `revisions`) and lets each organization's policy pin decide which version
runs. Declare the stages in a file and check them, reading only:

```json
{"stages": [
  {"name": "canary", "orgs": ["<oid>"], "pin": "<new sha256>"},
  {"name": "stable", "orgs": ["<oid>", "<oid>"], "pin": "<previous sha256>"}
]}
```

```sh
limacharlie workflow stages check my-flow --rollout-file rollout.json --expected-file wf.json
```

Each organization is preflighted against its stage's digest; one that cannot
be read is reported, never stops the others. To promote, a policy writer pins
the new digest in the next stage's organizations (`workflow policy pin`); to
roll back, pins the previous one. Your credentials need `workflow.get` and
`workflow_policy.get` in every organization listed.

### Step kinds

The catalog lists the actions a step can `use` and, in `capabilities`, which of
these the service supports: `impact`, `operations`, `reviews`, `recovery`,
`signals`, `tables`, `approval_quorum`, `connection_check`,
`contextual_launch`, `inspection`, `preview_read`, `records`, `governance`,
`monitoring`, `shared_connections`, `team_library`, `private_actions` and
`run_budgets`. Simulate a
`signal` or `table` step with a mock object for its step id; simulations never
write a table.

## Monthly run caps

Where the catalog announces `run_budgets`, each organization counts its
workflow runs per UTC calendar month and can cap them, for the whole
organization and per workflow. These are run counts, not prices: nothing is
billed, and AI, Replay and other separately metered services are not part of
these caps.

One unit is one accepted new root run: a manual or contextual launch, a D&R
start, a schedule or a signed webhook. Steps, waits, retries, subflows,
recoveries, approvals, previews, simulations and tests are not counted, and
repeating a start with the same idempotency key (or a webhook with the same
delivery id) is the same run. A run that later fails, times out or is
cancelled still counts; one lost to a confirmed platform failure is credited
back in the month it started.

```sh
limacharlie workflow usage                                 # organization + first page of workflows
limacharlie workflow usage --all                           # every workflow, following pages
limacharlie workflow usage --workflow triage --month 2026-11
```

Each row has `started`, `credited`, `units` (started - credited), the counts
by trigger (`manual`, `dr`, `schedule`, `webhook`), the `limit` in force now
(also when reading an earlier month: earlier limits are not kept) and the cap's
`version`. `limit` is -1 for unlimited, 0 to stop every new start, or 1 to
1,000,000,000 runs a month. The CLI adds an `assessment`: `status`
(`unlimited`, `stopped`, `reached`, `alert` from 80%, or `ok`), the runs
`available`, `used_percent` and, for the current month only, a `forecast`
labelled as an estimate (the pace so far over the whole month). `--month`
reaches back 12 months. Reading usage needs `workflow.run.get`.

A cap lasts every month until changed and stays with a workflow's name if it
is deleted and created again. Setting one needs `workflow.run.get`,
`workflow_policy.get` and `workflow_policy.set`, and is fenced by the cap's
`version` (`"0"` for a cap never set):

```sh
limacharlie workflow budget set --workflow triage --limit 5000 --expected-version <version>
limacharlie workflow budget set --limit unlimited --expected-version 0     # the organization's cap
```

If the cap changed since you read it, the answer is `conflict` and nothing is
written: read the usage again and decide with the new value. Neither command
retries.

When a cap is reached, a new start is refused with `run_budget_exceeded`
(HTTP 409) and no run is created. Either cap stops it: the organization's or
the workflow's. Runs already started continue. Do not repeat the start; it
keeps being refused until someone raises a cap or the month ends at
`resets_at`. Starts-per-hour, concurrency and AI limits are separate and keep
their own errors.

### Caps across many organizations

An MSSP declares the caps of the organizations it manages in an allocation
file. Only the organizations and workflows the file names are read or written,
each with its own credentials:

```json
{"total": 50000,
 "orgs": [{"oid": "<oid>", "label": "acme", "limit": 20000,
           "workflows": {"triage": 5000, "enrich": -1}},
          {"oid": "<oid>", "label": "globex", "environment": "globex", "limit": 30000}]}
```

`total` is optional. When it is given, every organization needs a finite
`limit` and the limits must add up to at most `total`; the file is refused
otherwise. The total checks the allocation file. Each organization enforces its own
cap independently. Lowering a cap cannot undo usage already incurred this month.
A cap left out of the file stays unchanged. `environment` names configured credentials
(`limacharlie auth`) to use for that organization, for example a key per
organization; without it, the default credentials are used, and they need the
permissions above in every organization listed. At most 1,000 organizations
and 500 workflow caps per organization.

```sh
limacharlie workflow budget plan --allocations caps.json --out plan.json
limacharlie workflow budget apply --allocations caps.json --plan plan.json
limacharlie workflow budget verify --allocations caps.json
limacharlie workflow budget report --allocations caps.json --month 2026-11 --workflows
```

- `plan` reads only. For each cap that differs it lists the new `limit`, the
  `current_limit`, the `expected_version` it read, the month's `units`, and
  `below_usage` when the new cap is under what is already used (new starts
  then stop at once).
- `apply` requires a complete plan from the same allocation file and checks
  each requested limit against that file. With a fleet total, it reads all organization
  limits again, including unchanged ones. If a limit cannot be read or a
  needed change is missing, it stops before writing. It lowers organization
  caps first. Avoid concurrent edits across organizations because the fleet
  total is an allocation check, not a shared atomic limit. If a reduction fails, it skips the remaining phase. Each change
  uses the version the plan read and is sent once. A changed cap returns
  `conflict` and a lost reply returns `unknown`. Successful writes remain in
  effect. Run `verify` and make a new plan before trying again.
- `verify` reads the declared caps and lists each that differs from the file.
- `report` adds up one month's usage over the listed organizations, with each
  organization's assessment. `--month` defaults to the current UTC month by
  this computer's clock. `partial` is true when an organization could not be
  read; its usage is left out of the totals.

Each exits 4 when an organization could not be read, a cap differs (verify)
or a write was not applied (apply). `--concurrency` (1-16, default 8) sets how
many organizations are handled at once.

## Multiple organizations (experimental)

Where `workflow catalog` lists the `multi_org` capability, a workflow in one
organization (the controller) can act in other organizations in the same
region. It can act only where each of those organizations has granted it
access. A grant adds no permission, and the key a workflow uses in a target
stays in that target as a secret. Workflows without an `organization` field
behave as before.

| Record | Hive | Where | Holds |
|---|---|---|---|
| Fleet | `workflow_fleet/<slug>` | controller | `{"oids": [...]}`: 1 to 2000 other organizations |
| Grant | `workflow_delegation/<role>` | each target | which source organization and workflows, with which local identity, exact actions and pinned target workflows |
| Policy | `workflow_policy/<workflow>` | controller | `fleets`: fleet slug -> the roles the workflow may use |

All three use the `workflow_policy.*` permissions. No new permission name is
needed. Record files are strict JSON: unknown fields, `null`, duplicate keys,
repeated list entries and wildcards are refused. OIDs are lowercase UUIDs.

### Fleets

```sh
limacharlie workflow fleet set customers --oid <oid> --oid <oid>
limacharlie workflow fleet import-group customers --group <group-id> --dry-run
limacharlie workflow fleet import-group customers --group <group-id> --etag <etag>
```

A fleet is an explicit list. `import-group` copies the Organization Group's
current members (other than the controller) into the fleet once and shows what
it `added` and `removed`, compared with the fleet as it is now. Group
membership grants nothing: a later change to the group has no effect until you
import it again. Replacing an existing fleet needs its `--etag`, so a list is
never enlarged by accident. On an existing fleet, `--dry-run` without `--etag`
prints the current `etag` and says a write would be refused; without it,
`import-group` refuses and writes nothing. If you cannot read the fleet,
`added` and `removed` are left empty (`null`) rather than guessed. The service
checks membership again when a run dispatches, and refuses organizations that
were removed.

### Grants, in each target

Run these with the target organization's own credentials:

```json
{
  "source_oid": "<controller oid>",
  "workflows": ["hunt"],
  "identity": "hive://secret/target-key",
  "actions": ["lc.entity.search", "sensor.get", "extension:ext-cases/create_case"],
  "remote_workflows": {"investigate": "<sha256>"}
}
```

```sh
limacharlie workflow delegation set investigate --file grant.json
```

- `workflows`: 1 to 64 workflow slugs of the source organization that may use
  this role.
- `actions`: 1 to 128 exact names: `lc.<action>` (including extension-backed
  `lc` actions), `sensor.get`, `sensor.verify`, `sensor.isolate` or
  `extension:<extension>/<action>`. With `actions`, `identity` is required: a
  secret of this organization. Writing it needs `secret.get` on that secret.
- `remote_workflows`: 1 to 64 workflows of this organization that the source
  may start, each pinned to the exact digest approved. The target workflow's
  own policy must also approve that digest and set `--allow-subflow`.
  Granting one needs read access, in this organization, to that workflow's
  enabled policy (`workflow_policy.get`) and to every secret it uses
  (`secret.get`): its identity and each secret it references, including the
  secrets of shared connections. You also need read access to referenced
  connections, tables, AI agents and fleets. The service checks this when you create a
  grant, widen it (a new workflow or digest), re-enable it
  (`delegation enable`) or extend its expiry. A key that cannot read them is
  refused, so a grant never lends a workflow more than its writer could see.

Give `actions`, `remote_workflows` or both. Changing `identity`, `actions` or
`workflows` revokes the authority of runs already under way. The target's
audit shows each delegated run with `delegated_from`, without keys, payloads
or results.

### The source policy

```sh
limacharlie workflow policy set fanout --source-file fanout.json --allow-manual \
    --fleet customers=investigate,respond
```

`--fleet` maps a fleet to 1 to 32 roles (at most 32 fleets). Granting a fleet
requires that you can read the enabled fleet record. Nothing turns this on by
default.

### Steps that target another organization

A top-level `lc`, `sensor.get`, `sensor.verify`, `sensor.isolate` or `extension`
step may carry:

```json
"organization": {"fleet": "customers", "role": "investigate", "oid": "$input.customer"}
```

`fleet` and `role` are literal. `oid` is a literal OID or a `$input` / prior
output reference. The step's output returns to the controller, limited by the
target's grant. Each targeted write must come immediately after an
unconditional approval, which shows the OID, role and fleet. The read-only
`sensor.verify` can stand alone without approval. After `sensor.isolate`,
it must follow immediately with the same sensor and organization. Nested `foreach`,
`parallel` and `subflow` children cannot target another organization.

`remote_workflow` starts one workflow in the target, pinned by digest, and
waits for it to finish. It returns `{oid, run_id, state, reason}` and none of
the child's data. It needs an unconditional approval immediately before it.

`for_each_org` runs one approved workflow once per destination:

```json
{"id": "scan", "use": "for_each_org",
 "organization": {"fleet": "customers", "role": "investigate"},
 "workflow": "hunt", "sha256": "<digest>", "with": {"indicator": "$input.value"},
 "oids": "$input.targets", "max_organizations": 500, "concurrency": 8, "stop_after_failures": 10}
```

- Default `mode` `delegated`: a workflow in the controller, with
  `--allow-subflow` and pinned by digest, runs as the target role in each
  target. Every `lc`, sensor and extension step in it needs its exact action in
  the target's grant. `"mode": "remote"` instead starts each target's own
  approved workflow, like `remote_workflow`.
- `oids` (optional): a literal list or a `$input` path that selects a subset of
  the fleet. An OID outside the fleet is refused, and no list is truncated.
  `max_organizations` (1 to 2000) is required. `concurrency` is 1 to 32
  (default 4). `stop_after_failures` is 1 to 2000 (default 1); it stops further
  dispatch, and runs already started finish.
- One `for_each_org` per workflow, immediately after an unconditional approval.
  Only `transform`, `map` and `filter` steps may come before that approval.
  Ordinary local steps may follow, for example to aggregate or notify. A fleet
  workflow holds no other step that targets an organization.
- Output: `{count, completed, failed, skipped, items: [{oid, state}]}`. The
  counts cover every selected organization, and `failed` includes `unknown`,
  `blocked` and `cancelled`.
- Units: one per tenant actually started, charged to the controller workflow's
  monthly cap. Direct targeted steps and `remote_workflow` count as part of the
  controller run.

`simulate` takes mocks for targeted steps and sends nothing to a target.

### Before a run

```sh
limacharlie workflow fleet lint --file fanout.json
limacharlie workflow fleet plan fanout --inputs-json '{"targets": ["<oid>"]}' --inspect-targets
```

`lint` checks these rules locally and exits 4 on an issue. `plan` reads only.
It shows the exact OIDs, role, digest, concurrency, failure stop and maximum
units against the workflow's and the organization's monthly cap. A direct
action or remote workflow uses the one unit for the controller run. A fleet
coordinator uses one unit per tenant started, with no extra controller unit. With
`--inspect-targets` it also reads each target's grant with your own
credentials and marks it `eligible`, `refused` (with the reason) or `unknown`
when you cannot read it. A plan never claims more than it could read, and the
service checks the effective authority again on dispatch. Exits 4 when
something it read blocks the run, including a run whose maximum units exceed
what is left of the workflow's or the organization's monthly cap
(`over_budget`). A target that cannot be read for any reason (permissions,
sign-in, network or a server error) is `unknown` on its own and the others are
still checked; the reason is a fixed message, never the error's text.

### During and after a run

```sh
limacharlie workflow fleet status <run-id>
limacharlie workflow fleet retry <run-id>
```

`status` shows `organization_scope` (the frozen targets of a pending approval)
and `organization_runs` (each target's state, run ID and reason). A target's
own run shows `delegated_from`. Reading a target's run needs permissions in
that target.

`retry` starts nothing. It prints the OIDs to give a new run: targets that were
`skipped`, `blocked`, `failed`, `cancelled` or `expired`. It also prints
`inputs` when the source selects `oids` from an input. Targets whose outcome is
`unknown` are listed under `reconcile` and never retried, because a write may
have been applied. Check each one in its organization first. `denied` targets
are left out.

### Unattended onboarding with infrastructure as code

1. In each new target, with that organization's own API key: create the
   identity secret, then `sync push --hive-workflow-delegation` the grant.
2. In the controller: add the OID to the fleet file and
   `sync push --hive-workflow-fleet`, then push the policies that name the fleet
   (`--hive-workflow-policy`).
3. Check with `workflow fleet plan ... --inspect-targets`.

Neither hive is part of `--all` or `--all-available`. Push the target grant
before adding the OID to the fleet, so the first run finds it.

### Emergency stop

- Stop a run: `limacharlie workflow run cancel <run-id>`. This stops further
  dispatch and cancels child runs already started. Nothing is rolled back.
- Cut off a source from a target: no source can act through a disabled grant:
  `limacharlie workflow delegation disable <role>` in the target, or
  `delegation delete --confirm`.
- Stop new runs in the controller: `workflow policy set ... --paused` (with
  `--etag`), or `workflow fleet disable <fleet>`.

## Sync

`limacharlie sync pull|push` handles the Workflows hives only when named:
`--hive-workflow`, `--hive-workflow-policy`, `--hive-workflow-connection`,
`--hive-workflow-library`, `--hive-workflow-table`, `--hive-workflow-fleet` and
`--hive-workflow-delegation`. `--all` and
`--all-available` never include them. Sources are applied before policies. A
policy naming a connection or table that does not exist is refused, so push
connections and tables first. Table rows are never synced. A source record's
`revisions` and every policy field are pulled and pushed unchanged. See
[Infrastructure](infrastructure.md#permissions-each-hive-needs).

## Errors

A refusal from the Workflows service carries its code in `error_code`:
`bad_request` (400), `forbidden` (403), `not_found` (404), `conflict` (409) or
`unavailable` (503), and for a start `run_budget_exceeded` (409, see
[Monthly run caps](#monthly-run-caps)). A 404 without a code means the region does not serve
Workflows. With `--output json` the failure is written to stderr as a document.

When a refusal includes diagnostics, the CLI prints the path, code and message
for each issue. A gateway that returns only `bad_request` cannot identify the
offending step. Run `limacharlie workflow simulate --file wf.json` to get
diagnostics without starting a run.

If a save or delete times out or loses its connection, the write may have
committed. Read the source or policy again and check its current etag before
trying again. For a run start, reuse the original idempotency key and inputs.
For a decision or cancellation, read the run again first.

Debug output hides both request and response bodies for Workflows and for
infrastructure sync fetch and push, including full debug and curl output.
A push can carry the full configuration even when only some hives are selected.
