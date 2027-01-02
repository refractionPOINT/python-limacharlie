[Documentation](../README.md) > [CLI](README.md) > Hive & Data Stores

# Hive & Data Stores

Hives are key-value stores for LimaCharlie configuration data. Several hive types have dedicated shortcut commands for simpler syntax.

## hive

```bash
# Generic hive access
limacharlie hive list --hive-name dr-general
limacharlie hive list --hive-name lookup --metadata-only   # names and metadata, no record data
limacharlie hive list --hive-name lookup --limit 100       # one page of at most 100 records
limacharlie hive list --hive-name lookup --limit 100 --cursor "<next_cursor>"   # the next page
limacharlie hive get --hive-name dr-general --key my-rule
limacharlie hive set --hive-name secret --key my-key --input-file data.json
limacharlie hive delete --hive-name secret --key my-key --confirm
```

The flag is `--hive-name`; `--category` does not exist and never has.

Every `list` command of the hive shortcuts below (`secret`, `lookup`, `playbook`, ...)
and `dr list` also takes `--metadata-only` and the paging options below.

### Listing a large hive page by page

| Option | Effect |
|---|---|
| `--limit N` | List one page of at most `N` records, in record name order. The server caps it at 500 and also bounds a page by size, so a page can be shorter. |
| `--cursor C` | Continue from the `next_cursor` of the previous page. Selects the paged listing, like `--limit` (default page size 50). |
| `--max-bytes N` | With `--limit` or `--cursor`: stop a page before it exceeds `N` bytes (a page always holds at least one record). |
| `--tag-prefix P` | Only list records with a tag starting with `P`. On its own it walks every page and prints the whole result. |
| `--metadata-only` | Names and metadata only, no record data. |

A paged listing prints where the next page starts. With `--output json`, `yaml` or `toon` the result is
`{"records": {...}, "next_cursor": "..."}`, and `next_cursor` is empty on the last page. With `table`, `csv` or `jsonl`
the records print as usual and `next_cursor: ...` is printed on stderr (`No more pages.` on the last page), so stdout stays parseable.
Keep going until there is no `next_cursor`:

```bash
CURSOR=""
while :; do
  PAGE=$(limacharlie lookup list --limit 100 ${CURSOR:+--cursor "$CURSOR"} --output json)
  echo "$PAGE" | jq -r '.records | keys[]'
  CURSOR=$(echo "$PAGE" | jq -r '.next_cursor')
  [ -z "$CURSOR" ] && break
done
```

Without `--limit` or `--cursor` the whole hive is listed, as before; a hive too large for one response is then read page by page automatically.
In a paged listing, `--filter` and `--fields` apply to the `{records, next_cursor}` document with `json`, `yaml` and `toon` output, and to the bare records map with `table`, `csv` and `jsonl` (the cursor is on stderr there).

If the API refuses a result as too large or incomplete (`HIVE_LISTING_TOO_LARGE`, `INVALID_CURSOR`, `INCOMPLETE_RESULT`, `FP_LISTING_TOO_LARGE`), the CLI error ends with a `Suggestion:` naming the fix and linking to
[Large and Incomplete Results](https://docs.limacharlie.io/8-reference/faq/large-and-incomplete-results/). For raw `limacharlie api` calls the same advice is printed as a `Hint:` line on stderr and the response body is untouched.
There is no dedicated command for Stories or ACL resources; to accept a partial result use `limacharlie api 'orgs/{oid}/stories?allow_partial=true'` (keep the parameter in the URL: `-f` on its own turns the call into a POST).

### Security product configuration

`limacharlie hive list-types` includes the product configuration hives:

| Hive | Purpose |
|---|---|
| `cloudsec_provider` | Cloud, identity, SaaS, and source-control connections |
| `cloudsec_policy` | Cloud posture and Code Security policies |
| `cloudsec_query` | Saved Cloud Security graph queries |
| `cloudsec_code_rule` | Enabled Code Security rules, including editable defaults and custom rules |
| `mailsec_provider` | Microsoft 365, Google Workspace and IMAP mail connections |
| `mailsec_policy` | Email Security policies |
| `dr-mail` | Email detection and verdict rules |
| `endpoint_control_policy` | Endpoint Control policies (see [Endpoint Control](endpoint-control.md)) |
| `endpoint_control_rule` | Endpoint Control rules |
| `app_control_policy`, `app_control_rule` | App Control, replaced by Endpoint Control |
| `network_control_policy`, `network_control_rule` | Network Control, replaced by Endpoint Control |
| `mitigation` | Mitigation records (see [Mitigation](mitigation.md)) |
| `host_posture_rule` | Host Posture rules (see [Host Posture](host-posture.md)) |

Store provider credentials in `secret` records and reference them with `hive://secret/<key>`. Most hives default new records to disabled; `cloudsec_policy`, `acl`, `mitigation`, and the Endpoint Control hives (and the four that they replace) default them to enabled. Pass `--enabled` or `--disabled` to be explicit. See the [Cloud Security](cloud-security.md) and [Email Security](email-security.md) onboarding guides before creating connections.

### Metadata on `hive set`

A record's metadata (`usr_mtd`: `enabled`, `tags`, `comment`, `expiry`) is replaced as a
whole whenever any is sent, and a metadata block without `enabled` is stored as disabled.
`hive set` therefore treats `--enabled`, `--disabled`, `--tag-add`, `--tag-rm`, `--comment` and `--expiry` as metadata:

| You pass | What is sent |
|----------|--------------|
| data only | No metadata. An existing record keeps its metadata; a new one gets the hive's default. |
| data with a `usr_mtd` block in the input | The block, with any flags applied on top. It is authoritative: a block without `enabled` (even `{}`) means disabled. A null `usr_mtd:` counts as absent. |
| data with metadata flags and no `usr_mtd` block | The record's current metadata is read and merged: the enabled state and every field you did not set are kept. If the record does not exist, it is created with the flags as given; without `--enabled` that means disabled, and a warning on stderr says to pass `--enabled`. If reading the metadata is denied (it needs `<hive>.get.mtd`), an explicit `--enabled/--disabled` sends the flags as given, with a warning; otherwise the command aborts, as it does on any other error reading the record. |
| no data, metadata flags | A metadata-only update, merged the same way. |

The shortcut commands below, and `dr set`, merge the same way for `--tag`, `--comment`
and `--enabled/--disabled`, except that their `--tag` replaces the tag list rather than
adding to it.

### What the service says about a record

`hive get` and `hive list` show in `sys_mtd` the etag and the `guid` of a record, who made and last changed it and when (`created_by`,
`created_at`, `last_author`, `last_mod`), and the last error with it (`last_error`, `last_error_ts`). A write ignores all of these
except the etag. `limacharlie workflow records uses` takes the `guid`.

### Conditional writes

`hive get` shows the etag of a record. `hive set --etag ETAG` writes only if the record still has it, and so does a
field `etag` in the input, which the flag overrides. An update of a `workflow_policy` always needs one. When the write
is refused with `ETAG_MISMATCH`, read the record again, and check that your change still fits. To go back to an earlier release
of a workflow, or to change one setting of its policy, `limacharlie workflow rollback` and `limacharlie workflow policy
update` need no etag.

### Expiry

A record can expire. `usr_mtd.expiry` is a Unix epoch in **milliseconds** (`0` = never),
which is how the hive stores and compares it.

```bash
# --expiry takes SECONDS, like every other timestamp flag in this CLI, and converts.
limacharlie hive set --hive-name secret --key my-key --expiry 1789459200

# A value written into the record is sent EXACTLY as given, so it must be milliseconds —
# which is what makes `hive get ... | hive set ...` round-trip.
limacharlie hive get --hive-name secret --key my-key | \
  limacharlie hive set --hive-name secret --key my-key
```

## Shortcut Commands

These commands provide simpler syntax for specific hive categories. They support the same operations as the generic `hive` command.

### secret

```bash
limacharlie secret list
limacharlie secret get --key my-secret
limacharlie secret set --key my-secret --input-file secret.json
limacharlie secret delete --key my-secret --confirm
```

A new secret is disabled until you enable it, and nothing can use it until then. Add `--enabled` to `secret set`, or run
`limacharlie secret enable --key my-secret` afterwards. `secret set` says so when the secret is disabled.

### lookup

```bash
limacharlie lookup list
limacharlie lookup set --key ioc-list --input-file iocs.json
```

### playbook

```bash
limacharlie playbook list
```

### note

```bash
limacharlie note list
limacharlie note list --brief          # descriptions only, without the note bodies
```

### sop

```bash
limacharlie sop list
limacharlie sop list --brief           # descriptions only, without the procedure bodies
limacharlie sop get --key ransomware-response
```

### ai-skill

```bash
limacharlie ai-skill list
limacharlie ai-skill list --brief      # name/description/when_to_use, without SKILL.md bodies or bundled files
limacharlie ai-skill get --key triage
```

`list` returns whole records, so for these three hives it includes every
document body. `--brief` reduces each record's `data` to the fields that say
what it is, leaving metadata intact — list to find what you want, then `get`
the ones you need.

### adapter (external-adapter)

```bash
limacharlie external-adapter list
```

### cloud-sensor (cloud-adapter)

```bash
limacharlie cloud-adapter list
limacharlie cloud-adapter lease --key my-webhook     # does a host run it now, and since when
limacharlie cloud-adapter restart --key my-webhook   # restart it without disabling it
```

`lease` needs `cloudsensor.get.mtd`, `restart` also `cloudsensor.set.mtd`. A restart is
done once `lease` shows `is_held` with another `holder` than the `holder_before` of the
answer. It is refused for an adapter that is disabled or has just started, which leaves the
adapter alone. When no clear answer comes, look at the lease and do not send it again.

### app

User-authored, AI-generated mini web apps (a self-contained HTML document
rendered in a sandboxed iframe by the web UI).

```bash
limacharlie app list
limacharlie app get --key my-app
limacharlie app set --key my-app --input-file app.yaml
limacharlie app delete --key my-app --confirm
```

### endpoint-control

Endpoint Control (`endpoint_control_policy`, `endpoint_control_rule`) has its
own group, `limacharlie endpoint-control`, with the usual hive verbs, `check`,
and the extension's status and observations. Before a policy is deleted,
disabled or retargeted it shows how many machines lose protection, which
`limacharlie hive` doesn't. See [Endpoint Control](endpoint-control.md).

## extension

```bash
limacharlie extension list                    # Subscribed extensions
limacharlie extension list-available          # All available extensions
limacharlie extension subscribe --name lookup/my-resource
limacharlie extension unsubscribe --name lookup/my-resource
limacharlie extension request --name my-ext --action do-thing --data '{}'
limacharlie extension schema --name my-ext
limacharlie extension config-list --name my-ext
```

## See Also

- [Hive SDK](../sdk/hive.md) — Hive and HiveRecord Python classes
- [Other SDK Classes](../sdk/other-classes.md) — Extensions class
- [Infrastructure](infrastructure.md) — Sync hive data with infrastructure-as-code
