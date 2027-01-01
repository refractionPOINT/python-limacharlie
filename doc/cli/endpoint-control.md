[Documentation](../README.md) > [CLI](README.md) > Endpoint Control

# Endpoint Control

Endpoint Control decides which programs may run on a machine and what the network allows, on Windows, macOS and Linux. You write policies and rules as Hive records. The `ext-app-control` extension delivers them to the sensors (`limacharlie extension subscribe --name ext-app-control`).

| Command | What it does |
|---|---|
| `endpoint-control policy ...` | Policies (hive `endpoint_control_policy`): `list`, `get`, `set`, `delete`, `enable`, `disable`, `tag`. |
| `endpoint-control rule ...` | Rules (hive `endpoint_control_rule`), same verbs. |
| `endpoint-control check` | What happens to a program or a connection on a machine, and why. |
| `endpoint-control status` | Whether sensors send the events that observations need. |
| `endpoint-control observations list` / `get` / `hosts` / `summary` | Applications sensors reported as blocked or would-block, or found running when a policy landed. |
| `endpoint-control observations set-status` | Triage observed applications: new, ignored or pending. |
| `endpoint-control observations allow` | Write allow rules for observed applications (dry run first). |
| `endpoint-control readiness` | What enforcing a policy now would block. |
| `endpoint-control signers` | The signers observed in the org. |

The server validates every record and every request. The CLI doesn't, so an invalid value is rejected with the server's reason. `--ai-help` on any command prints its full reference, including every record field.

These commands replace `limacharlie app-control` and `limacharlie network-control`. Records of the old types stay available with `limacharlie hive` (`--hive-name app_control_policy`, for example).

## Policies

```bash
limacharlie endpoint-control policy list
limacharlie endpoint-control policy set --key workstations --input-file policy.yaml --enabled
```

There is one record per policy. The record key is the policy name that events show, at most 128 bytes. A policy covers at least one of the areas `programs` and `network`:

```yaml
priority: 100              # lower first; ties go to the record name (default 0)
platforms: [windows]       # windows, macos, linux; empty = all three
tags: [workstations]       # the sensor must have all of them
exclude_tags: [lab]        # the sensor must have none of them
show_tray_icon: false
programs:
  mode: audit              # off | audit | rehearsal | enforcing
  default: block           # allow | block: a program that no rule names
  trust_os_vendor: true    # default true
  on_enable: report        # leave | report | terminate (default report)
  notify_users: false      # desktop notification on a block
network:
  mode: audit              # off | audit | enforcing
  inbound: allow           # allow | block | report
  outbound: allow          # allow | block | report
  notify_users: false
  max_age_sec: 0           # 0, or 7200 to 31536000
```

Each area is settled on its own: the first enabled policy, by `priority` and then by name, that matches the sensor and has the area. Where no policy covers an area, nothing in it is blocked.

Sensors apply the network area from endpoint agent 5.6.0. On Windows they also need kernel driver 5.6.0.

### Deleting, disabling or retargeting a policy

A policy that is deleted or disabled stops on the machines that no other policy covers, and so does a policy that no longer matches them. These commands ask the extension first how many machines lose protection, and print it on stderr:

```console
$ limacharlie endpoint-control policy delete --key workstations
Deleting policy 'workstations', out of 1200 sensors:
  programs: 40 lose protection, 12 get another policy, 0 are newly covered
  network: 0 lose protection, 0 get another policy, 0 are newly covered
Error: Nothing was deleted: this needs the --confirm flag.
```

| Command | When it asks | When it needs `--confirm` |
|---|---|---|
| `policy delete` | Always | Always |
| `policy disable` | When the policy is enabled | When machines lose protection |
| `policy set` | When an enabled policy gets another priority, other platforms, tags or excluded tags, gains or loses an area, or is disabled | When machines lose protection |

If the extension can't count the machines, the command fails and changes nothing. A changed `mode` is not counted. That includes `mode: off`, which also stops an area.

`limacharlie hive` and `limacharlie sync` don't ask. Look at `sync push --dry-run` before you push a file that removes or changes a policy.

## Rules

```bash
limacharlie endpoint-control rule set --key block-tool-x --input-file rule.yaml --enabled
limacharlie endpoint-control rule delete --key block-tool-x --confirm
```

There is one record per app or per statement. The record key is the rule ID that events show: at most 64 bytes, never `default` and without `~`. Rules have no order, and a block always wins.

A program that may not run:

```yaml
apps:
  - sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
run: block
policies: [workstations]   # names of policies; empty = every policy
```

An app that may run, and whose updater may bring new programs:

```yaml
apps:
  - path: 'C:\Program Files\Example\updater.exe'
run: allow
trusted_installer: true
```

An app that may only talk to its own service:

```yaml
apps:
  - signer: "Example Corp"
include_children: false
network:
  default: block
  allow: ["*.example.com"]
```

A range that no machine may reach, except one address:

```yaml
apps: any
network:
  block:
    - remote: [203.0.113.0/24]
      except: {remote: [203.0.113.10]}
```

| Field | Meaning |
|---|---|
| `apps` | `any`, or 1 to 1,024 selectors with one key each: `path`, `signer`, `signing_id`, `signer_root` or `sha256`. One match is enough. |
| `run` | `allow` or `block`. Needs named apps. |
| `trusted_installer` | `true`: what this program starts, and the files that those processes write, may run. It doesn't allow the program itself. Not with `sha256`. |
| `network.default` | `allow` or `block`, for outbound connections of these apps that no entry settles. Needs named apps. |
| `network.allow`, `block`, `report` | Lists of entries. An entry is an address, a range or a domain, or an object with any of `remote`, `ports`, `protocols`, `direction` (default `outbound`) and, in `block`, `except`. |
| `include_children` | Required with `network` on named apps. Only `false` is accepted: the limits are for the app, not for what it starts. |
| `policies` | The policies that the rule is for, at most 64. Empty means every policy. |
| `exclude_tags` | The rule doesn't apply on sensors with one of these tags. |
| `users`, `schedule`, `active_from`, `active_until` | Narrow the network part. Not with `run` or `trusted_installer`. Put quotes around times in YAML. |

A rule that says more than one thing is sent to the sensors in parts, and its name can have at most 58 bytes. The events of its parts show `<name>~2`, `<name>~3` and so on.

To name a Lookup in `remote`, write `{lookup: <name>}`. You must be able to read that Lookup yourself.

A new policy or rule that is sent without metadata is enabled, unlike in most hives. `--tag` or `--comment` without `--enabled` keeps the enabled state of an existing record, but creates a new one disabled (a warning says so). Pass `--enabled` with them when you create a record.

## Check a machine

`check` says what happens to a program or a connection, and which policy and rule settle it. It reads the saved records and changes nothing.

```bash
limacharlie endpoint-control check --area programs --sid <SID> \
    --path 'C:\Tools\tool.exe' --signer "Example Corp"
limacharlie endpoint-control check --area network --platform linux --tag servers \
    --remote 203.0.113.10 --port 443 --protocol tcp
```

Name the machine with `--sid`, or describe one with `--platform` and `--tag`. Give all that you know about the program (`--path`, `--signer`, `--signing-id`, `--signer-root`, `--sha256`), because a rule can name any of it. A connection takes `--remote`, `--domain`, `--port`, `--protocol`, `--direction` and `--user`.

The answer has the `policy` and its `mode`, the `decision` (`allow`, `block`, `report` or `none`), whether it is `enforced`, the `step` and the `rule` that settled it, the `reason` in one sentence, and `warnings`.

## Policies and rules as code

Both hives sync with `limacharlie sync` (`--hive-endpoint-control-policy`, `--hive-endpoint-control-rule`, and `--all`). See [Infrastructure](infrastructure.md#endpoint-control-as-code).

## Event collection status

```bash
limacharlie endpoint-control status
```

Observations, the alerts and the policy replies depend on sensors sending the five `APP_CONTROL_*` events through the org's `ext-exfil` config. `status` answers `event_collection` with a `state` (`ok`, `rule_missing`, `rule_partial`, `no_exfil_config`, `exfil_config_disabled` or `unknown`), `ok`, the rules that collect the events, what is missing, and a `detail` that says what to do.

## Observations

Observations are the applications sensors reported as blocked or would-block, or found already running when a policy landed. Each has a triage status: `new`, `ignored`, `pending`, or `allowed` (set only by `allow`, which writes the rule that backs it).

```bash
limacharlie endpoint-control observations summary
limacharlie endpoint-control observations list --status new --disposition would_block --sort-by hosts
limacharlie endpoint-control observations get --app-id <APP_ID>
limacharlie endpoint-control observations hosts --app-id <APP_ID> --policy workstations
limacharlie endpoint-control signers --prefix micro
limacharlie endpoint-control readiness --policy workstations
```

Filters: `--status`, `--disposition` (`would_block`, `enforced`, `resident`, `terminated`), `--platform`, `--policy`, `--signer`, `--signature-status`, `--vendor-trusted` / `--not-vendor-trusted`, `--denied-by-rule` / `--not-denied-by-rule`, `--first-seen-from` / `--first-seen-to` / `--last-seen-from` / `--last-seen-to` (epoch milliseconds) and `--search`. Repeatable filters match any of their values; different filters are ANDed. Lists return one page (`--limit` up to 200); pass `next_cursor` back as `--cursor`.

### Triage and allow

`set-status` and `allow` select applications with `--app-id` (repeatable, at most 500), or with the filters above plus `--all-matching`, which the extension resolves itself so "everything matching" is exact at any size. `--exclude-id` leaves some out. Without `--app-id` or `--all-matching` nothing is sent.

```bash
limacharlie endpoint-control observations set-status --to ignored --app-id <APP_ID> --note "known tool"
limacharlie endpoint-control observations set-status --to pending --all-matching --status new --signer "Example Corp"
```

`set-status --to` takes `new`, `ignored` or `pending`. The extension processes a bounded number of applications per call; the command continues until it is done and prints the totals.

```bash
limacharlie endpoint-control observations allow --app-id <APP_ID> --dry-run
limacharlie endpoint-control observations allow --app-id <APP_ID> --plan-digest <DIGEST> --confirm
limacharlie endpoint-control observations allow --all-matching --status new --signer "Example Corp" \
    --scope policies --scope-policy workstations --confirm-broad --dry-run
```

`allow` writes `endpoint_control_rule` allow rules. The extension picks what each rule names (signer, signing ID, signer root, SHA-256 or path, in that order of preference; on Linux the exact path when only root can write there, else SHA-256) and refuses user-writable paths and invalid signatures. `--override APP_ID=KIND` forces a kind. `--scope` sets which policies the rules name: `observed` (default: the policies each application was seen under), `all`, or `policies` with `--scope-policy`. Rules that trust a whole signer or certificate root, and trusted installers (`--installer APP_ID=KIND`), need `--confirm-broad`. Run `--dry-run` first, then apply with the dry run's `--plan-digest` and `--confirm`. The CLI requires both to write, so it never applies a plan nobody reviewed. The apply is refused, writing nothing, if the plan changed since.

## Permissions

| Command | Needs |
|---|---|
| `policy` / `rule`: `list`, `get` | `app_control.get` |
| `rule`: `set`, `delete`, `enable`, `disable`, `tag` | `app_control.set` (`enable`, `disable`, `tag` and the metadata flags of `set` also read the record: `app_control.get`) |
| `policy`: `set`, `delete`, `enable`, `disable`, `tag` | `app_control.set`, `app_control.get`, and `ext.request` to count the machines |
| `check` | `ext.request`, `app_control.get` |
| `status` | `ext.request` |
| `observations list`, `get`, `hosts`, `summary`, `readiness`, `signers` | `ext.request`, `app_control.get` |
| `observations set-status`, `allow` | `ext.request`, `app_control.set` |

`check`, the count of machines and the observation commands run with your own credentials. `status` runs with the extension's own key.
