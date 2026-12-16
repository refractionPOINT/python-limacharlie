[Documentation](../README.md) > [CLI](README.md) > Mitigation

# Mitigation

Mitigation (`ext-mitigation`) covers hosts that have a known-exploited CVE and cannot be patched yet. The sensor applies one small reversible mitigation, reads the host back to confirm it, and removes it when the host is patched, the mitigation expires, or someone removes it. See the [Mitigations guide](https://docs.limacharlie.io/5-integrations/extensions/limacharlie/mitigations/) for the concepts.

Records live in the `mitigation` hive (`limacharlie mitigation record list`). The extension's settings (`mode`, `scope`, `rollout`, `monitor`, `auto_propose`, `ai`) are the `ext-mitigation` record of the `extension_config` hive (`limacharlie extension config-get --name ext-mitigation`).

Subscribe first: `limacharlie extension subscribe --name ext-mitigation`.

| Command | What it does |
|---|---|
| `mitigation status` | Proposals, per-host states, unusable records, unreachable hosts. `--proposal-id` shows one proposal with its hash, digest and holds. |
| `mitigation pipeline` | The board: proposed, monitoring, canary, rolling out, enforced, held. |
| `mitigation proposals` | Every proposal, newest first, filtered by mitigation and state, paged. |
| `mitigation catalog` / `catalog-status` | Records LimaCharlie ships; how they compare with the org's. |
| `mitigation catalog-install` | Install a catalog record as a draft, or update one, the way the console does. |
| `mitigation record ...` | The org's records (`mitigation` hive): `list`, `get`, `set`, `delete`, `enable`, `disable`, `tag`, and `activate` / `deactivate`. |
| `mitigation exposure` | Hosts exposed to a CVE (`--cve`) or a mitigation's CVEs (`--id`). |
| `mitigation exposure-summary` | Known-exploited CVEs, what covers each, hosts not covered. |
| `mitigation audit` | Ask up to 50 hosts what applying would change. Nothing changes on the host. |
| `mitigation propose` | Propose a mitigation for named hosts, every exposed host or every host in scope. `--dry-run` shows what it would hold. |
| `mitigation approve` / `reject` | Decide a proposal by its exact hash and digest. |
| `mitigation test-monitor` | Check that monitoring hosts report what they would block (a harmless probe). |
| `mitigation promote` | Move monitoring hosts to enforce. |
| `mitigation remove` | Take a mitigation off named hosts or every host. |
| `mitigation authoring-kit` / `validate` | The record language; check a record without writing it. |
| `mitigation request-precheck` / `request-draft` | Ask the org's AI agent to check a proposal or draft a record. |
| `mitigation tick` | Run the engine's periodic passes now (at most once a minute). |

Each command sends one impersonated extension request: it runs with your own permissions. `extension request --name ext-mitigation --action <action> --impersonate` does the same with raw JSON. The extension validates every request. The CLI checks only its own flags:

- Every command that acts on hosts needs an explicit target. `propose` takes `--sid`, `--all-exposed`, `--auto-excluded` or `--in-scope`. `--in-scope` is for an organization without Vulnerability Reporting. `promote` takes `--sid` or `--include clean|all`. `remove` takes `--sid` or `--all`.
- `approve`, `promote` and `remove` require `--confirm`. So does `propose --all-exposed`, `--auto-excluded` or `--in-scope`, unless it is a `--dry-run`.
- `approve` and `reject` take the proposal's `--hash` and `--digest`. Read them from `mitigation proposals` or `mitigation status --proposal-id <id>`. The extension refuses a decision whose hash or digest is not the proposal's, so you approve exactly what you reviewed.
- `promote --expect-holds-file` (or `--expect-no-holds`) passes back the holds you read in `status --proposal-id`. The extension refuses the promotion (`holds_changed`) if they changed since.

The AI agent's own report actions (`draft_outcome`, `review_outcome`, `precheck_outcome`, `activate_own_draft`) and the engine's internal callbacks have no command: the agent calls them with `extension request`.

## Records

A record is one mitigation in the mitigation language (`mitigation authoring-kit` describes it; `mitigation validate` checks one without writing it). The record key is the mitigation id, and `data.status` is `draft` or `active`: only an active record is proposed and applied.

```bash
limacharlie mitigation catalog-status
limacharlie mitigation catalog-install --id <id>          # new: a draft, tagged lc:catalog-sha256:<hash>
limacharlie mitigation record get --key <id> --output yaml
limacharlie mitigation record activate --key <id>
limacharlie mitigation record set --key my-mitigation --input-file record.yaml
limacharlie mitigation record deactivate --key <id>       # the engine removes it from every host
```

`catalog-install` handles each `--id` by its catalog state. A `new` record is created as a draft, create-only (a record created meanwhile is left alone and reported `exists`). An `update_available` record is replaced by the catalog version, conditional on the record as read: it keeps its status and metadata, and an active record stays active, but the new version moves no host until it is proposed and approved. An `edited` record (changed in the org) is refused unless you pass `--replace-edited`. A `current` record is left as it is. A record whose state changed between the read and the write is not written (`changed`). An id that is refused (edited, not in the catalog, or a write the hive refused) is reported with outcome `refused` and its error; the other ids are still handled, and the command exits 1.

`record activate` and `record deactivate` read the record and write back only `data.status`, conditional on the etag read, so a change made meanwhile (another person, a Git Sync push) is refused instead of lost. As in the console, `record activate` doesn't activate a disabled record: it writes nothing, reports outcome `disabled` and exits 1. Enable it first (`record enable`).

## Lifecycle

```bash
limacharlie mitigation exposure-summary --filter covered
limacharlie mitigation catalog-status
limacharlie mitigation catalog-install --id <id>
limacharlie mitigation record activate --key <id>
limacharlie mitigation audit --id <id> --sid <sid>
limacharlie mitigation propose --id <id> --sid <sid> --enforcement monitor --dry-run
limacharlie mitigation propose --id <id> --sid <sid> --enforcement monitor
limacharlie mitigation proposals --id <id> --state awaiting_approval --output yaml
limacharlie mitigation approve --proposal-id <p> --hash <hash> --digest <digest> --confirm
limacharlie mitigation test-monitor --id <id> --sid <sid>
limacharlie mitigation status --proposal-id <p> --output yaml
limacharlie mitigation promote --proposal-id <p> --hash <hash> --sid <sid> --expect-no-holds --confirm
limacharlie mitigation remove --id <id> --sid <sid> --confirm
```

A manual removal keeps automatic proposals from proposing that host again for the record's current version. Propose it by hand to cover it again.

In a terminal (`--output table`, the default there), a list prints its rows as a table and the rest of the answer (cursor, totals) as YAML. Any other answer prints as YAML, so no value is cut. Every other `--output` format prints the answer whole.

## Permissions

Every command needs `ext.request` and `ext.conf.get`. The extension reads its own config with your credential.

| Command | Also needs |
|---|---|
| `status`, `pipeline`, `proposals`, `catalog`, `catalog-status`, `exposure`, `exposure-summary`, `authoring-kit`, `validate` | `mitigation.get` |
| `audit`, `propose` | `mitigation.set`, `mitigation.get`, `sensor.get` |
| `approve` | `mitigation.approve`, `mitigation.get` (and `sensor.get` in an org whose sensors carry `acl:` tags) |
| `reject` | `mitigation.approve` |
| `promote` | `mitigation.approve`, `mitigation.get` |
| `test-monitor` | `mitigation.get`, `sensor.task` |
| `remove`, `request-precheck`, `request-draft` | `mitigation.set` |
| `tick` | `mitigation.set`, `mitigation.get`, `sensor.get` |

The `record` commands and `catalog-install` write the `mitigation` hive directly and need only its permissions (not `ext.request`):

| Command | Needs |
|---|---|
| `record list`, `record get` | `mitigation.get` |
| `record set`, `delete`, `enable`, `disable`, `tag`, `deactivate` | `mitigation.set` and `sensor.task`; `mitigation.draft` is enough for a draft record |
| `record activate` | `mitigation.activate` (a draft made active, nothing else changed), or `mitigation.set` and `sensor.task` |
| `catalog-install` | `ext.request`, `ext.conf.get` and `mitigation.get` (to read the catalog), plus `mitigation.draft` for a new draft, or `mitigation.set` and `sensor.task` to replace an active record |

A person, a user API key and an org API key are treated alike: permissions alone decide what a caller may do.
