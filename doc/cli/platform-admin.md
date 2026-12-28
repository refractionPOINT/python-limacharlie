[Documentation](../README.md) > [CLI](README.md) > Platform Administration

# Platform Administration

Commands for organization management, users, groups, API keys, ingestion keys, billing, pricing, and audit logs.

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
limacharlie user invite --email a@example.com,b@example.com --role Operator
limacharlie user invite --file emails.txt --role Viewer
limacharlie user remove --email user@example.com
limacharlie user permissions list
limacharlie user permissions add --email user@example.com --permission dr.set
limacharlie user permissions add --email user@example.com --permission workflow.get,workflow.set,workflow.exec
limacharlie user permissions set-role --email user@example.com --role Administrator
```

`user permissions set-role` replaces all the permissions that were granted to
the user directly. No role, not even `Owner`, includes the opt-in permissions
such as `workflow.*`, so setting a role removes them, also when the user
already has that role. The command names the permissions that the user lost in
a warning on stderr; its exit code and stdout stay the same. Grant them again
with `user permissions add`.

`user permissions add` takes several permissions, separated by commas or with
`--permission` repeated. They are granted one by one. If one fails, the ones
before it stay granted, and stderr says which were granted and which were not.

## group

```bash
limacharlie group list
limacharlie group create --name my-group
limacharlie group member-add --gid GID --email user@example.com
```

### Inviting people

`user invite` takes `--email` (one address, several separated by commas, or the
option repeated), `--file` (one address per line; blank lines and lines
starting with `#` are ignored) and `--role` (`Owner`, `Administrator`,
`Operator`, `Viewer` or `Basic`; the default is `Basic`). At least one of
`--email` or `--file` is required.

For each address the command does what the web console does:

1. It creates the LimaCharlie account if the person has none, and emails them
   a link to set their password. This is a user-level call, so it needs user
   credentials (`limacharlie auth login` or a user API key). Nothing is
   created or sent when the account already exists or when the email domain
   enforces SSO.
2. It adds the address to the organization with the role. If step 1 fails
   (for example with an organization API key, which cannot create accounts),
   this step still runs.

The output lists, per address, `email`, `outcome`, `account_created`,
`sso_required`, `role` (the role granted, or `null`) and, when useful, `note`.
`outcome` is one of:

- `added`: now a member with `role`.
- `already_member`: was already a member. The requested role was **not**
  applied; use `limacharlie user permissions set-role`.
- `invite_sent`: no account could be linked to the email, so the person was
  emailed a request to sign up. The `note` says why: the domain enforces SSO
  (the person must sign in with their company SSO once, then run the invite
  again), the credentials cannot create accounts, the account creation was
  refused (for example a recently registered domain), or the account could not
  be found right after creation. Run the invite again once they have signed
  up. Sending this email needs `user.ctrl`.

If adding an address fails, the error goes to stderr, the other addresses are
still processed, and the exit code is 1. A refusal (401/403: the caller may not
add users, or no organization is selected) stops the run instead, so no more
accounts are created; the addresses not processed are listed on stderr.

`group member-add` works the same way (account creation, then the group add).
Its output has the same fields (the group add never reports a role), and its
outcome is `added` or `invite_sent`; the API does not report whether the
person was already in the group. The sign-up email fallback needs user
credentials that own the group.

## api-key

```bash
limacharlie api-key list
limacharlie api-key create --name ci-key --permissions dr.list,sensor.list
# Store the key as a secret. The output names the secret. It still has the key too, which will end in a later version.
limacharlie api-key create --name ci-key --permissions dr.list,sensor.list --store-secret ci-key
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

## pricing

Reads the [Pricing API](https://docs.limacharlie.io/7-administration/billing/pricing-api/): what LimaCharlie costs, straight from the billing system. The public view needs no credentials, so it works on a machine that has never run `auth login`.

```bash
limacharlie pricing show                       # Your prices (list prices without user credentials)
limacharlie pricing show --public              # List prices, sends no credentials
limacharlie pricing show --region europe       # usa (default), europe, canada, india, uk, australia
limacharlie --oid <OID> pricing show --org     # What the organization pays, plus its active discounts
limacharlie pricing estimate --quantity edr=500 --quantity telemetry=200
limacharlie pricing estimate --public --region europe --quantity edr=50
limacharlie --oid <OID> pricing estimate --org --quantity edr=500 --quantity email_security=300
```

Which prices you get:

| Flag | Prices | Needs |
|------|--------|-------|
| `--public` | List prices. | Nothing. |
| none | Your own prices (for example a Builder Program tier or a custom plan for your email domain), what a new organization you create would pay. List prices when no user credentials (a login or a user API key) are configured. An organization API key is not a user token, so it gets list prices. | Optional: user credentials. |
| `--org` | What the selected organization pays today, with its active discounts listed separately (`show`) or applied (`estimate`). | `org.get` and `billing.ctrl` on the organization. |

`--region` does not apply to `show --org`: the organization's own region is used.

The table view of `pricing show` has one row per product: the product key, its unit, the price in this context, the public list price, and the free allowance. `up to N` means free while the total is at or below N and every unit is billed above it (2 EDR endpoints are free, 3 are billed as 3). `first N` means only the units above N are billed. `(free tier only)` means the allowance applies only while the organization's sensor quota is 2 or less. A `note` column appears when a product is `included` in the plan or `not_applicable` to the organization. Use `--output json` for the full response: components and plan ids, product notes and documentation links, Builder Program tiers, discounts and billing notes.

`pricing estimate` takes `--quantity KEY=NUMBER` once per product, with the keys `pricing show` prints. It estimates one month and excludes taxes. An unknown region or product key is refused with the list of valid values. Invalid or expired credentials fail with an authentication error rather than falling back to list prices.

## audit

```bash
limacharlie audit list --start 1704067200 --end 1704153600
```

## See Also

- [Organization SDK](../sdk/organization.md) — Organization Python class
- [Other SDK Classes](../sdk/other-classes.md) — Users, Billing, and more
- [Authentication](../authentication.md) — Credential setup
