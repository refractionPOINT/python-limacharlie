[Documentation](../README.md) > [CLI](README.md) > Mitigation

# Mitigation

Mitigation (`ext-mitigation`) covers hosts that have a known-exploited CVE and cannot be patched yet. The sensor applies one small reversible mitigation, reads the host back to confirm it, and removes it when the host is patched, the mitigation expires, or someone removes it. See the [Mitigations guide](https://docs.limacharlie.io/5-integrations/extensions/limacharlie/mitigations/) for the concepts.

Records live in the `mitigation` hive (`limacharlie hive list --hive-name mitigation`). The extension's settings (`mode`, `scope`, `rollout`, `monitor`, `auto_propose`, `ai`) are the `ext-mitigation` record of the `extension_config` hive (`limacharlie extension config-get --name ext-mitigation`).

Subscribe first: `limacharlie extension subscribe --name ext-mitigation`.

| Command | What it does |
|---|---|
| `mitigation status` | Proposals, per-host states, unusable records, unreachable hosts. `--proposal-id` shows one proposal with its hash, digest and holds. |
| `mitigation pipeline` | The board: proposed, monitoring, canary, rolling out, enforced, held. |
| `mitigation proposals` | Every proposal, newest first, filtered by mitigation and state, paged. |
| `mitigation catalog` / `catalog-status` | Records LimaCharlie ships; how they compare with the org's. |
| `mitigation exposure` | Hosts exposed to a CVE (`--cve`) or a mitigation's CVEs (`--id`). |
| `mitigation exposure-summary` | Known-exploited CVEs, what covers each, hosts not covered. |
| `mitigation audit` | Ask up to 50 hosts what applying would change. Nothing changes on the host. |
| `mitigation propose` | Propose a mitigation for named hosts or every exposed host. `--dry-run` shows what it would hold. |
| `mitigation approve` / `reject` | Decide a proposal by its exact hash and digest. |
| `mitigation test-monitor` | Check that monitoring hosts report what they would block (a harmless probe). |
| `mitigation promote` | Move monitoring hosts to enforce. |
| `mitigation remove` | Take a mitigation off named hosts or every host. |
| `mitigation authoring-kit` / `validate` | The record language; check a record without writing it. |
| `mitigation request-precheck` / `request-draft` | Ask the org's AI agent to check a proposal or draft a record. |
| `mitigation tick` | Run the engine's periodic passes now (at most once a minute). |

Each command sends one impersonated extension request: it runs with your own permissions. `extension request --name ext-mitigation --action <action> --impersonate` does the same with raw JSON. The extension validates every request. The CLI checks only its own flags:

- Every command that acts on hosts needs an explicit target. `propose` takes `--sid`, `--all-exposed` or `--auto-excluded`. `promote` takes `--sid` or `--include clean|all`. `remove` takes `--sid` or `--all`.
- `approve`, `promote` and `remove` require `--confirm`. So does `propose --all-exposed` or `--auto-excluded`, unless it is a `--dry-run`.
- `approve` and `reject` take the proposal's `--hash` and `--digest`. Read them from `mitigation proposals` or `mitigation status --proposal-id <id>`. The extension refuses a decision whose hash or digest is not the proposal's, so you approve exactly what you reviewed.
- `promote --expect-holds-file` (or `--expect-no-holds`) passes back the holds you read in `status --proposal-id`. The extension refuses the promotion (`holds_changed`) if they changed since.

The AI agent's own report actions and the engine's internal callbacks have no command.

## Lifecycle

```bash
limacharlie mitigation exposure-summary --filter covered
limacharlie mitigation catalog-status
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

A person, a user API key and an org API key are treated alike: permissions alone decide what a caller may do.
