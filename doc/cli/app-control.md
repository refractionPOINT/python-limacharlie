[Documentation](../README.md) > [CLI](README.md) > Application Control and Network Control

# Application Control and Network Control

Application Control decides which programs may run on endpoints (Windows, macOS and Linux). Network Control is the host firewall the sensor enforces itself. Both are authored as Hive records and delivered to the sensors by the `ext-app-control` extension (`limacharlie extension subscribe --name ext-app-control`).

| Command | What it does |
|---|---|
| `app-control policy ...` | Policies (hive `app_control_policy`): `list`, `get`, `set`, `delete`, `enable`, `disable`, `tag`. |
| `app-control rule ...` | Allow, deny and installer rules (hive `app_control_rule`), same verbs. |
| `app-control status` | Whether sensors send the Application Control events. |
| `app-control observations list` / `get` / `hosts` / `summary` | Applications sensors reported as blocked or would-block, or found running when a policy landed. |
| `app-control observations set-status` | Triage observed applications: new, ignored or pending. |
| `app-control observations allow` | Write allow rules for observed applications (dry run first). |
| `app-control readiness` | What enforcing a policy now would block. |
| `app-control signers` | The signers observed in the org. |
| `network-control policy ...` | Network Control policies (hive `network_control_policy`). |
| `network-control rule ...` | Network Control rules (hive `network_control_rule`). |

The server validates every record and every request; the CLI does not, so an invalid value is rejected with the reason. `--ai-help` on any command prints its full reference, including every record field.

## Application Control policies and rules

```bash
limacharlie app-control policy list
limacharlie app-control policy set --key workstations --input-file policy.yaml --enabled
limacharlie app-control rule set --key block-tool-x --input-file rule.yaml --enabled
limacharlie app-control rule delete --key block-tool-x --confirm
```

A policy record (`app_control_policy`, one record per policy, keyed by policy name):

```yaml
priority: 100              # lower first; ties go to the record name
platforms: [windows]       # windows, macos, linux; empty = windows and macos
tags: [workstations]       # the sensor must carry all of them
mode: permissive           # off | permissive | permissive_sync | enforcing
stance: allowlist          # allowlist | blocklist (required)
trust_os_vendor: true      # default true
on_enable: report          # leave | report | terminate (default report)
notify_users: false        # desktop notification on an enforced block
show_tray_icon: false
```

A rule record (`app_control_rule`); the record key is the rule ID, at most 64 bytes:

```yaml
action: deny               # allow | deny | installer
kind: sha256               # path | signer | signing_id | signer_root | sha256
value: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
policies: [workstations]   # names of the policy records; empty = every policy
```

A sensor gets the first enabled policy (lowest `priority`, then record name) whose platforms and tags match it, together with every enabled rule that names that policy or names none. Deny rules win over allow rules. An `installer` rule trusts what an updater starts and the files those processes write, never the updater itself, and cannot be `sha256`. A Linux sensor is managed only by a policy that names `linux`. Deleting a policy does not disarm sensors that already have it; set `mode: off` instead.

Unlike most hives, a new record on these hives is enabled when it is sent with no metadata. Passing `--tag` or `--comment` without `--enabled` keeps an existing record's enabled state, but creates a record that does not exist yet disabled (a warning says so), so pass `--enabled` with them when creating. The same hives are reachable with `limacharlie hive` (`--hive-name app_control_policy`) and sync with `limacharlie sync` (`--hive-app-control-policy`, `--hive-app-control-rule`).

## Event collection status

```bash
limacharlie app-control status
```

Observations, the alerts and the policy replies depend on sensors sending the five `APP_CONTROL_*` events through the org's `ext-exfil` config. `status` answers `event_collection` with a `state` (`ok`, `rule_missing`, `rule_partial`, `no_exfil_config`, `exfil_config_disabled` or `unknown`), `ok`, the rules that collect the events, what is missing, and a `detail` that says what to do.

## Observations

Observations are the applications sensors reported as blocked or would-block, or found already running when a policy landed. Each has a triage status: `new`, `ignored`, `pending`, or `allowed` (set only by `allow`, which writes the rule that backs it).

```bash
limacharlie app-control observations summary
limacharlie app-control observations list --status new --disposition would_block --sort-by hosts
limacharlie app-control observations get --app-id <APP_ID>
limacharlie app-control observations hosts --app-id <APP_ID> --policy workstations
limacharlie app-control signers --prefix micro
limacharlie app-control readiness --policy workstations
```

Filters: `--status`, `--disposition` (`would_block`, `enforced`, `resident`, `terminated`), `--platform`, `--policy`, `--signer`, `--signature-status`, `--vendor-trusted` / `--not-vendor-trusted`, `--denied-by-rule` / `--not-denied-by-rule`, `--first-seen-from` / `--first-seen-to` / `--last-seen-from` / `--last-seen-to` (epoch milliseconds) and `--search`. Repeatable filters match any of their values; different filters are ANDed. Lists return one page (`--limit` up to 200); pass `next_cursor` back as `--cursor`.

### Triage and allow

`set-status` and `allow` select applications with `--app-id` (repeatable, at most 500), or with the filters above plus `--all-matching`, which the extension resolves itself so "everything matching" is exact at any size. `--exclude-id` leaves some out. Without `--app-id` or `--all-matching` nothing is sent.

```bash
limacharlie app-control observations set-status --to ignored --app-id <APP_ID> --note "known tool"
limacharlie app-control observations set-status --to pending --all-matching --status new --signer "Example Corp"
```

`set-status --to` takes `new`, `ignored` or `pending`. The extension processes a bounded number of applications per call; the command continues until it is done and prints the totals.

```bash
limacharlie app-control observations allow --app-id <APP_ID> --dry-run
limacharlie app-control observations allow --app-id <APP_ID> --plan-digest <DIGEST> --confirm
limacharlie app-control observations allow --all-matching --status new --signer "Example Corp" \
    --scope policies --scope-policy workstations --confirm-broad --dry-run
```

`allow` writes `app_control_rule` allow rules. The extension picks each rule's kind (signer, signing ID, signer root, SHA-256 or path, in that order of preference; on Linux the exact path when only root can write there, else SHA-256) and refuses user-writable paths and invalid signatures. `--override APP_ID=KIND` forces a kind. `--scope` sets which policies the rules name: `observed` (default: the policies each application was seen under), `all`, or `policies` with `--scope-policy`. Rules that trust a whole signer or certificate root, and installer rules (`--installer APP_ID=KIND`), need `--confirm-broad`. Run `--dry-run` first, then apply with the dry run's `--plan-digest` and `--confirm`. The CLI requires both to write, so it never applies a plan nobody reviewed. The apply is refused, writing nothing, if the plan changed since.

## Network Control

Network Control is available in every region. It comes with the `ext-app-control` extension and reuses its permissions, `app_control.get` and `app_control.set`. Sensors enforce it on Windows, macOS and Linux from endpoint agent 5.6.0; on Windows they also need kernel driver 5.6.0. See the [Network Control documentation](https://docs.limacharlie.io/5-integrations/extensions/limacharlie/network-control/).

```bash
limacharlie network-control policy set --key servers --input-file policy.yaml --enabled
limacharlie network-control rule set --key allow-dns --input-file rule.yaml --enabled
limacharlie network-control rule list
```

A policy record (`network_control_policy`); the record key is the policy name, at most 128 bytes:

```yaml
priority: 10               # lower first; ties go to the record name
platforms: [windows, linux] # windows, macos, linux; empty = all three
tags: [servers]            # the sensor must carry all of them
mode: permissive           # off | permissive | permissive_sync | enforcing
default_inbound: deny      # allow | deny | monitor (required)
default_outbound: allow    # allow | deny | monitor (required)
notify_users: false
max_age_sec: 0             # 0, or 7200 to 31536000
```

A rule record (`network_control_rule`); the record key is the rule ID the sensor reports when the rule fires, at most 64 bytes and never `default`:

```yaml
order: 100                 # required; lowest first, the first matching rule decides
action: allow              # allow | deny | monitor
direction: outbound        # inbound | outbound | both
protocols: [udp, tcp]      # tcp, udp, icmp; empty = any
ports: ["53", "8000-8100"] # not with icmp
remote_nets: {cidrs: [10.0.0.0/8], lookups: [corp-networks]}
remote_domains: {domains: [example.com]}   # outbound rules only
apps: [{kind: signer, value: "Example Corp"}]
users: ["S-1-5-18", "group:admins"]
schedule: {tz: America/New_York, windows: [{days: [mon, tue], start: "08:00", end: "18:00"}]}
policies: [servers]        # empty = every policy
```

Rules are an ordered first-match firewall: the lowest `order` that matches decides. A `monitor` rule (or default) never changes what passes; it reports a would-deny and judging goes on. A flow no rule matches gets the policy's default for its direction; an outbound `deny` default cuts the host off from everything no rule allows, the cloud metadata service included. A Lookup a rule names must be readable by the writer. Network Control records are enabled by default when sent with no metadata, like Application Control's.

## Permissions

| Command | Needs |
|---|---|
| `app-control policy` / `rule` and `network-control policy` / `rule`: `list`, `get` | `app_control.get` |
| The same: `set`, `delete`, `enable`, `disable`, `tag` | `app_control.set` |
| `app-control status` | `ext.request` |
| `app-control observations list`, `get`, `hosts`, `summary`, `readiness`, `signers` | `ext.request`, `app_control.get` |
| `app-control observations set-status`, `allow` | `ext.request`, `app_control.set` |

The observation commands run with your own credentials. `status` runs with the extension's own key. No permission is new: Network Control reuses the Application Control permissions.
