[Documentation](../README.md) > [CLI](README.md) > Detection & Response

# Detection & Response

Commands for D&R rules, false positive rules, rule replay testing, detections, and AI-assisted generation.

## dr

```bash
limacharlie dr list
limacharlie dr list --namespace managed
limacharlie dr get --key my-rule
# Save a reviewed rule (new rules default to disabled).
limacharlie dr set --key my-rule --input-file rule.yaml
# Explicitly create/update and enable an authorized rule.
limacharlie dr set --key my-rule --detect detect.yaml --respond respond.yaml --enabled
limacharlie dr test --input-file rule.yaml --events events.json
limacharlie dr validate --detect detect.yaml --respond respond.yaml
limacharlie dr delete --key my-rule --confirm
```

`dr set` and `dr validate` use `--detect` and `--respond` file paths;
`dr test --events` also takes a file path. `dr test --input-file` requires
a bare rule: extract `data` first if using an exported full Hive record. A bare rule contains
`detect` and `respond`. For metadata, use a full Hive record with the rule inside
`data` and `usr_mtd` alongside it. Mixing metadata into a bare rule is rejected;
`data.usr_mtd.enabled` is not the record's enabled state. `--enabled` overrides
input metadata. Read back the record to verify its top-level `usr_mtd.enabled`.

Syntax validation does not test coverage. Use positive and negative test events,
and historical replay where available, before enabling a rule.

## fp

```bash
limacharlie fp list
limacharlie fp get --key my-fp
limacharlie fp set --key my-fp --input-file fp.yaml --enabled
limacharlie fp delete --key my-fp --confirm
```

## replay

```bash
limacharlie replay run --name my-rule --start 1704067200 --end 1704153600
limacharlie replay run --detect-file detect.yaml --respond-file respond.yaml --start 1704067200 --end 1704153600
limacharlie replay run --detect-file detect.yaml --respond-file respond.yaml --start 1704067200 --end 1704153600 --selector '"prod" in tags'
limacharlie dr replay --name my-rule --start 1704067200 --end 1704153600 --sid SENSOR_ID
```

Scope a replay with `--sid` or `--selector` to the sensors the rule is meant for.
A replay that stops early (its server-side deadline, an unreadable batch, an
oversized event) still answers with the matches found so far. When
`stats.results_partial` is true, `stats.stop_reason` names a stop,
`stats.skipped_events` is not empty, or `error` is set, the results cover only part
of the window: zero matches does not show the rule is clean. `dr replay` and
`replay run` print a warning to stderr in that case. Re-run with a narrower scope
or a shorter window.

When `stats.stop_reason` is `cooldown`, the replay was not started. An identical
rule over an overlapping time range recently stopped on its time limit, so this
one would end the same way. The answer is HTTP 200 with no results, an `error`
with the server's advice, and a `Retry-After` header. The SDK's `Replay.run`
adds that header to the returned dict as `retry_after` (seconds, or `null` when
absent or unreadable). `dr replay` and `replay run` print an error and exit with
status 5, the same status as a rate limit, without re-sending. Wait for
`retry_after`, or send the replay for fewer sensors or a time range that does not
overlap. With `--wait`, the CLI sleeps for `retry_after` (up to an hour) and sends
the replay once more; it never re-sends more than once.

```bash
limacharlie dr replay --name my-rule --start 1704067200 --end 1704153600 --wait
```

A replay is sent once. A gateway timeout or a dropped connection is reported as
an error and not re-sent, because the scan it started may still be running.

## detection

```bash
limacharlie detection list --start 1704067200 --end 1704153600
limacharlie detection get --id DETECT_ID
```

## ai

```bash
limacharlie ai generate-rule --prompt 'detect powershell downloading files'
limacharlie ai generate-detection --description 'detect suspicious process execution'
limacharlie ai generate-response --description 'report the detection'
limacharlie ai generate-query --prompt 'find all DNS lookups to evil.com'
limacharlie ai generate-selector --description 'all Windows servers'
limacharlie ai generate-playbook --description 'respond to ransomware detection'
limacharlie ai summarize-detection --detection-id DETECT_ID
```

All `ai generate-*` commands accept `--prompt` and `--description` as aliases.
Their JSON/YAML output contains a `response` field; save the generated component
inside that field, not the outer envelope, when preparing component files.
The CLI exits with an error for missing, null, empty, or unresolved generated
results. Do not treat those as usable rules or weaken the requested coverage just
to get a smaller response.

## See Also

- [Detection Rules SDK](../sdk/detection-rules.md) — DRRules, FPRules, Replay Python classes
- [Data & Query](data-query.md) — Search and event history
- [Infrastructure](infrastructure.md) — Sync rules with infrastructure-as-code
