[Documentation](../README.md) > [CLI](README.md) > Host Posture

# Host Posture

Host Posture (`ext-host-posture`) checks Windows, macOS and Linux sensors for misconfigurations. The checks are rules in the organization's `host_posture_rule` hive, one record per rule. The extension ships no rules: install LimaCharlie's default pack, then edit, disable or add your own. Every rule is equally trusted, whoever wrote it.

Subscribe first: `limacharlie extension subscribe --name ext-host-posture`.

| Command | What it does |
|---|---|
| `host-posture install-defaults` | Write the default pack into the rule hive. |
| `host-posture rules ...` | The rule hive: `list`, `get`, `set`, `delete`, `enable`, `disable`, `tag`. |
| `host-posture scan --sid SID` | Check one online sensor now. |
| `host-posture sweep [--tag TAG]` | Sweep sensors now, including offline ones when they return. |
| `host-posture results ...` | Per-host results: `summary`, `hosts`, `host`, `rules`, `rule-hosts`, `standards`, `standard`, `benchmarks`. |
| `host-posture status` | Extension health: build, pack version, rule counts. |

## Permissions

- `host_posture.get` reads rules and results. `host_posture.set` writes rules.
- Saving a rule (`rules set`), and `rules enable` and `rules disable`, also need `sensor.task`, because a rule runs on your sensors.
- `rules delete` needs only `host_posture.set`.

## install-defaults

```bash
limacharlie host-posture install-defaults
limacharlie host-posture install-defaults --dry-run
limacharlie host-posture install-defaults --update
limacharlie host-posture install-defaults --id lc.windows.network.smb1-server --disabled
```

The command reads the pack from the extension and writes each rule into your hive with **your** permissions. The extension decides what each rule needs (`pack_status`); the CLI computes nothing itself. Nothing is overwritten silently:

| State | Meaning | What the command does |
|---|---|---|
| `new` | No record for it. | Creates it, enabled (`--disabled` creates it disabled). Creation is conditional, so a record that appears in the meantime is not replaced. |
| `current` | Your record is the pack's rule, unedited, at the same version. | Nothing. |
| `update_available` | Unedited, and the pack has a newer version. | Replaces it with `--update`. The state is checked again after the record is read, and the write is conditional on that read's etag. Enabled state, expiry, other tags, `ui_actions` and your own comment are kept. |
| `edited` | Your record differs from what the pack installed, or has no digest tag. Checked first. | Skips it unless `--force`. |
| `org_newer` | Your record is unedited but its version is higher than the pack's. | Skips it unless `--force`. |

If a write finds the record changed meanwhile (a new rule that appeared, an update that lost the etag race), nothing is retried: the rule is skipped and `pack_status` is read again, so the entry reports `state_now`.

`--force` implies `--update`. `--id` (repeatable) installs only those rules. `--dry-run` writes nothing.

Records the command writes carry the tag `lc:default-pack`, a tag `lc:pack-sha256:<digest>` with the digest exactly as the extension returned it with the pack, and a comment naming the pack version. The extension compares that digest with the record as it is now to tell an edited rule from an unedited one. A record without the tag counts as edited.

The output has `pack_version`, `created`, `updated`, `skipped` (each with a `reason`) and `failed`. The command exits 1 when a write failed.

## rules

```bash
limacharlie host-posture rules list
limacharlie host-posture rules get --key lc.linux.kernel.ptrace-scope
limacharlie host-posture rules set --key acme.linux.fs.protected-symlinks --input-file rule.yaml --enabled
limacharlie host-posture rules disable --key lc.linux.kernel.ptrace-scope
limacharlie host-posture rules delete --key acme.linux.fs.protected-symlinks --confirm
```

A record (`data`):

```yaml
data:
  rule:                        # one lc-posture/v1 rule document
    apiVersion: lc-posture/v1
    kind: Signature
    id: acme.linux.fs.protected-symlinks   # must equal the record key
    version: 1
    # ... probes, violation, evidence, remediation, tests
  scope:                       # optional
    sensor_tags: [prod]        # run only on sensors with one of these tags
    exclude_sensor_tags: [kiosk]   # skip sensors with any of these (wins)
```

The server validates the whole rule, including its tests, and refuses it with the field path of every problem; the CLI does not validate. Pass `--enabled` when creating a record, as with other hives, so that the rule runs. See the [rule format](https://docs.limacharlie.io/7-administration/config-hive/host-posture-rule/) and [how to write rules](https://docs.limacharlie.io/5-integrations/extensions/limacharlie/host-posture-writing-rules/).

The rule hive also syncs with `limacharlie sync` (`--hive-host-posture-rule`, and `--all`) and works with the generic `limacharlie hive` commands (`--hive-name host_posture_rule`).

## scan and sweep

```bash
limacharlie host-posture scan --sid 11111111-2222-3333-4444-555555555555
limacharlie host-posture sweep
limacharlie host-posture sweep --tag prod --tag web
```

`scan` needs an online sensor and returns `job_id`, `sid`, `platform` and `tasks_issued`. `sweep` uses reliable tasking, so it also reaches sensors that are offline now, and returns `job_id` and `sensors_tasked`. With `--tag`, only sensors carrying at least one of the tags are swept.

## results

```bash
limacharlie host-posture results summary
limacharlie host-posture results hosts --severity high --platform windows --limit 50
limacharlie host-posture results hosts --os-state unknown
limacharlie host-posture results host --sid 11111111-2222-3333-4444-555555555555
limacharlie host-posture results rules --severity critical
limacharlie host-posture results rule-hosts --rule-id lc.windows.network.smb1-server --status fail
limacharlie host-posture results standards --status fail
limacharlie host-posture results standards --framework stig --benchmark rhel-9 --all
limacharlie host-posture results standards --unspecified --framework cis
limacharlie host-posture results standard stig/rhel-9/RHEL-09-255045 --host-status fail
limacharlie host-posture results benchmarks
```

Filtering and paging happen on the server. `--limit` is at most 200 (default 50); pass a page's `next_cursor` as `--cursor` to get the next. Statuses are `pass`, `fail`, `error`, `not_applicable` and `unsupported`; severities are `critical`, `high`, `medium`, `low` and `info`.

### Hosts, rules and the OS state

Each host row of `results hosts` (and `results host`, and the hosts of `results standard`) has `os`, a display name such as `Ubuntu 22.04` (empty when not known), and `os_state`:

| `os_state` | Meaning |
|---|---|
| `identified` | The OS is known precisely enough to count the host under OS-specific benchmarks (a Windows product, otherwise a version). |
| `pending` | The host has not answered the OS question yet. Its next scan asks, so it is identified after that scan. |
| `undetermined` | The host answered but its OS cannot be classified (for example a Windows build shared by a client and a server release, or a Linux host whose release files name no distribution). Scans keep asking, but another scan rarely changes it. |

Each of those host rows, and the host rows of `results rule-hosts` (which also have `os` and `os_state`), has `os_reason`: empty unless `os_state` is `undetermined`, and then one of the following. Another scan is unlikely to change any of them, so never expect one to. A value not listed here can appear in a later release: show a generic sentence for it.

| `os_reason` | Meaning |
|---|---|
| `ambiguous_build` | A Windows build that a client and a server release share (14393 is Windows 10 and Windows Server 2016) and the host did not say which. `os` reads just `Windows`. |
| `unrecognized_build` | A Windows build the extension cannot place in one known product (a server build newer than its table, or a very old build). `os` reads `Windows` or `Windows Server`. |
| `no_distribution` | A Linux host whose release files name no distribution, only the kernel. `os` is empty. |
| `no_version` | The distribution (or macOS) is known but not its version, as on a rolling release. `os` names it. |

`results hosts --os-state` filters on it; `unknown` means `pending` or `undetermined`. A host that is not identified is left out of OS-specific benchmarks. The `unknown` list can be longer than the `hosts_os_unknown` of `results standards`, because it also holds unidentified hosts that ran no rule of an OS-specific benchmark.

`results host` also has `found`: `false` means Host Posture has no record of that sensor id (never tasked or scanned by the extension, or removed with its sensor); the command still succeeds, the other fields are empty and `results` is `[]`. `found: true` with no results is a known sensor that has not answered a scan yet.

`results rules` also returns `total`, the number of enabled rules matching the filters whatever the page, so you can say "50 of 110 rules loaded". It gives each rule `evaluated`: the hosts with a pass, fail or error result, which is the number of hosts the rule assessed. It splits exactly into `failing`, `errors` and `passing`. `subject_not_found` counts hosts where a failure closed because its subject is gone. `assessed` is pass + fail + `subject_not_found` (Cloud Security's definition, errors are not in it); prefer `evaluated`.

"Assessed" has three meanings: `results standards`, `results standard` and `results rules` (as `evaluated`) count hosts with a pass, fail or error result; `results summary`'s `hosts_assessed` counts hosts that hold a result of any status, that is hosts scanned.

### Benchmarks

`results benchmarks` lists the whole benchmark catalog, whether an enabled rule uses a benchmark or not: `frameworks` (`id`, `name`, `cross_reference`, `default_benchmark`) and `benchmarks` (`framework`, `benchmark` slug, `name`, `short_name`, `version`, `platforms`, `os_specific`, `url`, `controls_total`). A rule's `standards` refs are `<benchmark>:<control>`; a slug missing from this list is accepted but has no name, link or OS attribution, so check refs against it.

### Standards

`results standards` lists the standard controls (CIS, DISA STIG, NIST SP 800-53, PCI DSS) that the org's enabled rules map to. A control is identified by `<framework>/<benchmark>/<control>` (for example `stig/rhel-9/RHEL-09-255045`), because the same control id means different things in different benchmarks. `--framework` (`cis`, `stig`, `nist`, `pcidss`), `--benchmark`, `--status` (`fail`, `error`, `pass`, `not_assessed`) and `--search` filter on the server. `--unspecified` (or `--benchmark -`) lists only the controls that name no benchmark, the keys of the form `framework//control` (a CIS reference written without its benchmark, for example); it is exact, runs on the server and combines with `--framework`, `--status` and `--search`. `--unspecified` with a `--benchmark` other than `-` is refused. Like any `--benchmark` value it narrows `standards` and `summary`, not `benchmarks`. `--search` also matches a benchmark's short name (`RHEL 9 STIG`) and its `framework/benchmark` slug, and with it every row says why it matched: `matched_on` is `control` (the control id or full key), `title`, `benchmark` or `rule` (the first that matches, in that order), and for `rule`, `matched_rule_id` and `matched_rule_title` name the first matching rule by id, which can be beyond the 25 rules on the row (otherwise both are empty; without `--search` the three fields are absent). Pages hold at most 1000 controls (default 200): pass `next_cursor` as `--cursor`, or use `--all` to follow every page. A cursor must be used within 50 minutes and the enabled rules must not change after the first page, otherwise the extension answers "request the first page again"; `--all` then restarts from the first page once and fails if it happens again.

The response has a `summary` of the filtered set, `frameworks` (`id` and `name` of every framework of the enabled rules, ignoring the filters), `hosts_total` (distinct hosts that answered at least one scan, whatever their OS and the filters; the same number as `hosts_assessed` of `results summary`: `0` means nothing has been scanned yet, so no benchmark has hosts because nothing was looked at, and "no hosts scanned yet" is the right reading, never "no hosts on this OS"), `hosts_os_unknown` (distinct hosts not identified in at least one benchmark, ignoring the filters; the per-benchmark values overlap, so never add them up) with its exact split `hosts_os_pending` (hosts that have not answered the OS question yet: the next scan asks) and `hosts_os_undetermined` (every other unknown host: another scan is unlikely to settle it, so never promise one will; only when it is 0 can you say the unknown hosts will be identified after their next scan). Each benchmark has the same two fields for its own `hosts_os_unknown`, and they add up to it. They are missing from an older backend. The response also has one entry per benchmark with `short_name` (such as `RHEL 9 STIG`), `controls_checked`, `controls_total` (null when unknown), `hosts_in_scope` and `hosts` (`assessed`, `failing`, `error`, `passing`: distinct hosts with a result on any of its controls), and the `standards` themselves (each with `benchmark_short_name`). `hosts_in_scope` is how many hosts the benchmark applies to: for an `os_specific` benchmark the identified hosts whose OS matches, with or without results; otherwise the hosts with a result on it. 0 means "no hosts on this OS" only for an `os_specific` benchmark once `hosts_total` is above 0, and even then it can change while `hosts_os_unknown` is above 0 or `complete` is false. For any other benchmark 0 only means no host has a result yet. Host counts are exact distinct hosts: a host is `failing` for a control if it fails any mapped rule, else `error` if any rule errored, else `passing`. OS-specific benchmarks (for example `cis/ubuntu-22.04` or `stig/rhel-9`) count only hosts running the matching OS; a host whose OS is not identified yet is not counted, and the benchmark's `os_specific` and `hosts_os_unknown` say which benchmarks are affected and by how many hosts. `as_of` is when the counts were read (all pages of one listing share it). The response's `complete` is false while hosts are still being re-counted after a change to the rules' standards mappings, and `complete_detail` says what is mixed; re-counting takes one to two 30-minute ticks for a small change and hours for a full re-count. With `--all`, `complete` is true only when every page was. Each control row lists at most its first 25 rules; `rules_total` is the full number, and `results standard <key>` lists them all. Coverage is partial: only controls that an enabled rule maps to appear, so `pass` means the checks that exist pass, not that the host complies with the whole benchmark. CCE ids are a cross-reference registry and are never listed.

`results standard <key>` drills into one control and returns `{control, hosts, next_cursor}`: `control` is the row `results standards` lists, with each rule's description and remediation added, and `hosts` is one page of hosts. `--host-status` picks the hosts listed (`fail` by default, `error` or `pass`); `--limit` is at most 500 (default 100). An unknown key fails with `control not found`. The control's `hosts` object has `error_any` besides `assessed`, `failing`, `error` and `passing`: the distinct hosts with at least one of the control's rules in error, whatever their status. `error` holds only hosts whose worst status is error (no failing rule), so `error_any - error` is the number of failing hosts that also have errors (`8 failing, 5 of them also with errors`). `error_any` is absent while some hosts are still being re-counted under the current rule mapping (a rule or catalog change, or right after an upgrade, when `results standards` shows `complete` false): never read it as 0, read it as "errors only". It is not on `results standards` rows or per rule.

`results summary` reports `cloud_security` as `published`, `not_subscribed` or `error`: organizations also subscribed to Cloud Security additionally get one rolled-up finding per failing rule there.
