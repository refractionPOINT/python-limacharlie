# Workflows (experimental)

`limacharlie workflow` authors, publishes and runs Workflows: declarative
automations that start from an API call or a D&R rule. Workflows are enabled per
region; where they are off, these commands report that the feature is not
enabled.

A workflow is two Hive records under the same name, a slug matching
`^[a-z][a-z0-9_-]{0,63}$`:

| Record | Hive | Holds | Permissions |
|---|---|---|---|
| Source | `workflow` | `{"source": "<definition as JSON text>"}`, stored byte for byte | `workflow.get`, `workflow.set`, `workflow.del` |
| Policy | `workflow_policy` | `sha256` of the exact source it approves, and `allow_manual`, `dr_rules`, `identity`, `http_hosts`, `extensions` | `workflow_policy.get`, `workflow_policy.set`, `workflow_policy.del` |

Everything a policy leaves out is denied. The two records have separate
permissions on purpose: writing a source never changes what it may reach or
which key it runs with, and a changed source does not run until a policy writer
pins its new digest. The CLI never writes a policy as a side effect.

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
with `--sha256`; with both, they must match. Binding `--identity` also needs
access to that secret.

Both records are created enabled, and an update keeps the record's metadata.
A disabled source or policy stops new starts and blocks further effects of
existing runs; re-enable one with
`limacharlie hive enable --hive-name workflow --key NAME` (or `workflow_policy`),
which needs `workflow.set.mtd` (or `workflow_policy.set.mtd`).

## Runs

| Command | Permission |
|---|---|
| `workflow run start NAME --idempotency-key KEY [--inputs-json ...]` | `workflow.exec` |
| `workflow run list [--state STATE] [--cursor C] [--all]` | `workflow.run.get` |
| `workflow run get RUN_ID` | `workflow.run.get` |
| `workflow run approve RUN_ID --step S --approval-id A` | `workflow.approve`, `workflow.run.get` |
| `workflow run deny RUN_ID --step S --approval-id A` | `workflow.approve`, `workflow.run.get` |
| `workflow run cancel RUN_ID` | `workflow.cancel` |

Writes (start, approve, deny, cancel) are sent once and never retried by the
CLI. `--idempotency-key` is required and is yours: if a start's answer is lost,
run the same command again with the same key and inputs to get the same run.
Keys are scoped to the caller and organization. Reusing a key for different inputs or another workflow is a conflict. Approval ids
are single use; read the run (`run get`) to see whether an uncertain decision
was recorded. A run cancelled while a write is in flight ends `unknown`, since
the remote request cannot be recalled.

`run list --state approval` lists runs waiting for an approval.

## Sync

`limacharlie sync pull|push` handles the two hives only when named:
`--hive-workflow` and `--hive-workflow-policy`. `--all` and `--all-available`
never include them. Sources are applied before policies. See
[Infrastructure](infrastructure.md#permissions-each-hive-needs).

## Errors

A refusal from the Workflows service carries its code in `error_code`:
`bad_request` (400), `forbidden` (403), `not_found` (404), `conflict` (409) or
`unavailable` (503). A 404 without a code means the region does not serve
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
