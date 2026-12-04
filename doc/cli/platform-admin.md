[Documentation](../README.md) > [CLI](README.md) > Platform Administration

# Platform Administration

Commands for organization management, users, groups, API keys, ingestion keys, billing, and audit logs.

## org

```bash
limacharlie org info                     # Name, sensor count, version, quotas
limacharlie org stats                    # Usage statistics
limacharlie org retention                # Requested, applied, and pending retention
limacharlie org retention --include-estimate --output json
limacharlie org quota-usage              # Enforced sensor quota usage + breakdown
limacharlie org urls                     # Service URLs (for firewall rules)
limacharlie org errors                   # Platform errors
limacharlie org dismiss-error --component <name>
limacharlie org config-get --name vt     # Read a config value
limacharlie org config-set --name vt --value <key>
limacharlie org config-set --name sensor_auto_upgrade --value stable  # See below
limacharlie org config-set --name retention_months --value 24       # See below
limacharlie org mitre                    # MITRE ATT&CK coverage report
limacharlie org schema                   # Event schemas
limacharlie org schema --event-type NEW_PROCESS
limacharlie org list                     # List accessible organizations
limacharlie org create --name my-org --location us
limacharlie org rename --name new-name
limacharlie org delete                   # Step 1: get confirmation token
limacharlie org delete --confirm-token <token>  # Step 2: confirm
```

`org config-set` accepts only these configuration names,
matched exactly (case-sensitive). Any other name is rejected by the API as
unknown.

| Name | Purpose | Permission to set |
|------|---------|-------------------|
| `vt`, `otx`, `domain`, `shodan`, `pagerduty`, `twilio`, `socprime`, `alphamountain`, `pangea`, `echotrail`, `hybrid_analysis`, `greynoise`, `ipqs` | Integration API keys and settings. | `org.conf.set` |
| `sensor_auto_upgrade` | Automatic sensor upgrades. | `org.conf.set` and `module.update` |
| `retention_months` | Data retention in months. | `org.conf.set`, plus `billing.ctrl` for a value above 12 |

Where automatic sensor upgrades are available, `sensor_auto_upgrade` keeps the
organization's sensors on a sensor release channel: when a new version of that
channel is published, they are upgraded automatically, in batches. The value
names the channel:

| Value | Meaning |
|-------|---------|
| `stable` | Follow the stable sensor version. Recommended. |
| `latest` | Follow the latest sensor version. |
| `true` | Same as `stable`. |
| `false` | Off. Unset and empty also mean off. |

The API refuses any other value. Where release channels are not available yet,
it accepts only `true` and `false`: use `true` to follow the stable version
there. Switching from `latest` to `stable` moves the
sensors down to the stable version. Automatic upgrades pause when the sensor
version is set by hand; setting the value again while it is already on resumes
them.

`retention_months` is the number of months telemetry is kept: `12` (the
default, also what an unset value means), `18`, `24` or `36`. The API refuses
any other value. Setting a value above 12 also needs a paid plan and the
`billing.ctrl` permission; when the API refuses, the command fails and prints
its reason. An increase applies immediately. A reduction is applied by the API
after a delay, and setting the previous value back before then cancels it.

`limacharlie sync pull|push --org-values` (or `--all`) carries `retention_months`
under `org-value:` like the other values. Quote it (`retention_months: "24"`).
`sync push` reports an API refusal in its `Errors:` list and exits non-zero.

Use `org retention` to read the requested, applied, and pending retention
settings (`requested_months`, `applied_months`, `pending_months`, and
`pending_until`) and extended storage usage (`extended_bytes` and
`extended_as_of`). The command requires `org.conf.get`.

With `--include-estimate`, the response may also include `usage_estimate` for
the entire storage bucket, including artifacts. It reports `as_of` (RFC3339),
`live_bytes`, and `monthly` upload estimates. Each entry carries a UTC
`month` (YYYY-MM), `upload_bytes_estimate`, and a `partial` flag. Months
without samples are omitted.

## user

```bash
limacharlie user list
limacharlie user invite --email user@example.com
limacharlie user remove --email user@example.com
limacharlie user permissions list
limacharlie user permissions add --email user@example.com --permission dr.set
limacharlie user permissions set-role --email user@example.com --role Administrator
```

## group

```bash
limacharlie group list
limacharlie group create --name my-group
limacharlie group member-add --group-id GID --email user@example.com
```

## api-key

```bash
limacharlie api-key list
limacharlie api-key create --name ci-key --permissions '["dr.list","sensor.list"]'
limacharlie api-key delete --key-hash HASH
```

## ingestion-key

```bash
limacharlie ingestion-key list
limacharlie ingestion-key create --name my-ingest-key
```

## billing

```bash
limacharlie billing status                     # Billing overview
limacharlie billing details                    # Detailed breakdown
```

## audit

```bash
limacharlie audit list --start 1704067200 --end 1704153600
```

## See Also

- [Organization SDK](../sdk/organization.md) — Organization Python class
- [Other SDK Classes](../sdk/other-classes.md) — Users, Billing, and more
- [Authentication](../authentication.md) — Credential setup
