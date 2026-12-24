# Operations

Generated from the catalog of this SDK version. A read is `w.read` or `ctx.read`, an effect is `w.intent` and
`w.effect` (see `reference.md`). A `?` marks a field that may be absent: never null, so read it with a default
or check for it.

## Reads

### `adapter.list@1`

List one page of adapters (cloud sensors) and whether each is enabled. No last-seen time: sensor.list@2 has it for the sensors of the hostname the adapter reports.

- args: `cursor`?, `limit`?
- result: `cursor`, `items`
- permissions of the key: `cloudsensor.get.mtd`

### `ai.ask@1`

Ask the organization's own AI agent record one question and get an answer in the form of the package's schema. It uses the record's provider, key and model.

- it is `w.ask` of a question under `[asks]`, never `w.read` (see `reference.md`)
- args: `data`
- result: the fields of the project's own schema
- permissions of the key: `ai_agent.exec`
- can refuse with: `access_denied`, `agent_changed`, `agent_disabled`, `agent_not_found`, `ai_answer_cut`, `ai_answer_invalid`, `ai_key_rejected`, `ai_limit_reached`, `ai_refused`, `ai_request_refused`, `ai_unavailable`, `rate_limited`

### `cases.find_by_entity@1`

List up to 100 cases that hold an entity, such as an IP or a hash, newest first. Instead of a merged case it names the one that is left. more: true means there may be older ones.

- args: `type`, `value`
- result: `items`, `more`, `value`
- permissions of the key: `investigation.get`
- can refuse with: `access_denied`, `invalid_request`, `request_refused`

### `cases.get@1`

Read a case: status, severity, classification, assignees, summary, conclusion, tags and version. found: false when there is no such case. A merged case names merged_into, unless none survives.

- args: `case_number`
- result: `assignees`, `case_number`, `classification`?, `conclusion`, `detections_count`, `found`, `last_updated_at`?, `merged`, `merged_into`?, `severity`?, `status`?, `summary`, `tags`
- permissions of the key: `investigation.get`
- can refuse with: `access_denied`

### `cases.list@1`

List one page of the cases created in a time range, newest first; pass the cursor back for the next. Merged cases are left out. A long page ends early.

- args: `created_from_ms`, `created_until_ms`, `cursor`?, `limit`?, `severity`?, `status`?, `tag`?
- result: `cursor`, `items`
- permissions of the key: `investigation.get`
- can refuse with: `access_denied`, `invalid_request`, `request_refused`

### `cases.note_receipt@1`

Read the receipt of a case note by its operation key.

- args: `operation_key`
- result: `receipt`, `resource_state`
- permissions of the key: `ext.request`

### `cases.note_receipt@2`

Read the receipt of a case note by its operation key. found: false when nothing is stored under the key now.

- args: `operation_key`
- result: `found`, `receipt`?, `resource_state`?
- permissions of the key: `ext.request`
- can refuse with: `access_denied`, `gateway_refused`, `request_refused`, `tenant_inactive`

### `cases.notes@1`

Read one page of a case's notes, newest first, private notes included; pass the cursor back for the next. Long notes make a page shorter. note_id reads that note alone.

- args: `case_number`, `cursor`?, `note_id`?, `page_size`?
- result: `cursor`, `found`, `notes`
- permissions of the key: `investigation.get`
- can refuse with: `access_denied`, `invalid_request`

### `cases.receipt@1`

Read the receipt of a case creation by its operation key.

- args: `operation_key`
- result: `receipt`, `resource_state`
- permissions of the key: `ext.request`

### `cases.receipt@2`

Read the receipt of a case creation by its operation key. found: false when nothing is stored under the key now.

- args: `operation_key`
- result: `found`, `receipt`?, `resource_state`?
- permissions of the key: `ext.request`
- can refuse with: `access_denied`, `gateway_refused`, `request_refused`, `tenant_inactive`

### `detection.get@1`

Read a detection by its ID.

- args: `detection_id`
- result: `cat`, `detect_mtd`, `detection_id`, `found`, `priority`, `routing`, `sid`, `source`, `ts_ms`
- permissions of the key: `insight.det.get`

### `entity.resolve@1`

Resolve a hostname or sensor ID to one host entity, with how sure the match is.

- args: `type`, `value`
- result: `ambiguous`, `approximate`, `confidence`, `entity_id`, `index_ready`, `input`, `match_count`, `observed_at_ms`, `possible_count`, `source_count`, `stale_source_count`
- permissions of the key: `cloudsec.get`

### `event.around@1`

Read the sensor's events from before to after a detection (each side up to 10 minutes). found: false when the detection is gone or names no sensor; reason says which.

- args: `after_s`?, `before_s`?, `detection_id`, `limit`?
- result: `end_ms`, `found`, `partial`, `reason`?, `rows`, `sid`?, `start_ms`
- permissions of the key: `insight.det.get`, `insight.evt.get`

### `event.around@2`

Read the sensor's events closest to a detection, up to 10 minutes on each side. complete_from_ms and complete_until_ms say how far the rows reach.

- args: `after_s`?, `before_s`?, `detection_id`, `event_types`?, `limit`?
- result: `complete_from_ms`, `complete_until_ms`, `detected_ms`?, `end_ms`, `found`, `partial`, `reason`?, `rows`, `sid`?, `start_ms`
- permissions of the key: `insight.det.get`, `insight.evt.get`
- can refuse with: `access_denied`

### `http.get@1`

GET a path of a host the policy lists, with the credential of a shared connection. A 404 is an answer, with its status.

- args: `headers`?, `params`?, `path`, `query`?
- result: `content_type`?, `json`?, `omitted`?, `status`, `text`?
- can refuse with: `address_refused`, `capacity_busy`, `http_refused`, `invalid_request`, `no_ipv4_address`, `redirect_refused`

### `ioc.prevalence@1`

Count hosts that saw an indicator in 4 separate windows (0-1, 1-7, 7-30, 30-365 days ago); do not add them up. seen: any window has a host. Hashes, domains and IPs match in any case.

- args: `name`, `type`
- result: `hosts_0_1d`, `hosts_1_7d`, `hosts_30_365d`, `hosts_7_30d`, `seen`
- permissions of the key: `insight.evt.get`

### `jira.inspect@1`

Compare a case with its linked Jira issue and plan the next sync step.

- args: `case_id`, `case_number`, `case_status`?, `field`, `issue_id`, `jira_status`?, `origin`, `project_id`, `source_id`?, `transition_id`?
- result: `case_revision`, `case_status`, `content_sha256`, `cursor`, `decision`, `jira_revision`, `jira_status`, `peer_id`

### `lookup.get@1`

Read one entry of a lookup.

- args: `key`, `lookup`
- result: `found`, `value`
- permissions of the key: `lookup.get`, `lookup.get.mtd`
- can refuse with: `lookup_too_large`, `lookup_value_too_large`

### `mail.action@1`

Read the outcome of a quarantine action.

- args: `action_id`, `request`
- result: `action_id`, `completed_at`, `msg_uuid`, `placement`, `result`
- permissions of the key: `mailsec.get`

### `mail.copies@1`

List up to 200 copies of one email in the mailboxes of the organization. more: true means there are more.

- args: `msg_uuid`
- result: `found`, `group_id`?, `items`, `more`, `total`
- permissions of the key: `mailsec.get`
- can refuse with: `access_denied`, `mail_not_enabled`, `request_refused`

### `mail.copies_action@1`

Read what a quarantine of copies has done so far, for each copy.

- args: `bulk_id`
- result: `bulk_id`, `counts`?, `found`, `items`, `state`?
- permissions of the key: `mailsec.get`
- can refuse with: `access_denied`, `mail_not_enabled`

### `mail.message@1`

Read an email's verdict and mailbox, without its content.

- args: `msg_uuid`
- result: `mailbox_id`, `msg_uuid`, `provider`, `updated_at`, `verdict`
- permissions of the key: `mailsec.get`

### `mail.message@2`

Read an email's verdict and mailbox, without its content. found: false when the organization has no such email, or has it no longer.

- args: `msg_uuid`
- result: `found`, `mailbox_id`?, `msg_uuid`, `provider`?, `updated_at`?, `verdict`?
- permissions of the key: `mailsec.get`
- can refuse with: `access_denied`

### `mail.message@3`

Read an email's verdict, mailbox, sender and subject, as the message claims them. Never the body.

- args: `msg_uuid`
- result: `found`, `mailbox_id`?, `msg_uuid`, `provider`?, `sender`?, `sender_domain`?, `subject`?, `subject_cut`?, `updated_at`?, `verdict`?
- permissions of the key: `mailsec.get`
- can refuse with: `access_denied`

### `okta.user@1`

Read an Okta user's status and revision.

- args: `user_id`
- result: `org_id`, `principal_id`, `revision`, `status`, `user_id`

### `quota.sensor_plan@1`

Compare sensor usage with the quota and plan a raise.

- args: `ceiling`, `cooldown_seconds`, `headroom`, `increment`
- result: `cooldown_until_ms`, `decision`, `desired`, `last_requested`, `observed_at_ms`, `pending`, `quota`, `revision`, `usage`
- permissions of the key: `sensor.list`

### `search.query@1`

Run a search over a time window, only when it costs nothing; a search that would be billed is refused before it starts.

- args: `end_ms`, `limit`?, `query`, `start_ms`, `stream`?
- result: `count`, `partial`, `rows`
- permissions of the key: `insight.evt.get`
- can refuse with: `search_not_free`

### `sensor.count@1`

Count the sensors a selector matches, up to at_most. more: true means at least that many match: the count is not exact then.

- args: `at_most`?, `online_only`?, `selector`
- result: `count`, `more`
- permissions of the key: `sensor.list`

### `sensor.get@1`

Read a sensor's hostname.

- args: `sid`
- result: `hostname`, `sid`
- permissions of the key: `sensor.get`

### `sensor.get@2`

Read a sensor: hostname, platform, online state, tags, isolation and last_seen_ms, when it last connected (not its last event). A sensor not in the organization is found: false.

- args: `sid`
- result: `architecture`, `found`, `hostname`, `isolated`, `isolation_requested`, `last_seen_ms`, `online`, `platform`, `sid`, `tags`, `tags_complete`
- permissions of the key: `sensor.get`

### `sensor.list@1`

Read the sensors a selector matches, looking at limit (up to 100) sensors of the organization at a time: a page can be empty although more match. Use sensor.list@2, whose pages hold matches.

- args: `cursor`?, `limit`?, `online_only`?, `selector`
- result: `cursor`, `items`
- permissions of the key: `sensor.list`

### `sensor.list@2`

List one page (up to 100) of the sensors a selector matches; pass the cursor back for the next. last_seen_ms is the last connection, not the last event. truncated: over 20,000 match.

- args: `cursor`?, `limit`?, `online_only`?, `selector`
- result: `cursor`, `items`, `truncated`
- permissions of the key: `sensor.get`, `sensor.list`
- can refuse with: `invalid_request`

## Effects

### `adapter.disable@1`

Stop an adapter (cloud sensor) from collecting by disabling its record.

- args: `name`
- result: `changed`, `enabled`, `name`
- permissions of the key: `cloudsensor.get.mtd`, `cloudsensor.set.mtd`

### `adapter.disable@2`

Stop an adapter (cloud sensor) from collecting by disabling its record. A refusal says why, and then nothing was changed.

- args: `name`
- result: `changed`, `enabled`, `name`
- permissions of the key: `cloudsensor.get.mtd`, `cloudsensor.set.mtd`
- can refuse with: `access_denied`, `adapter_changed`, `adapter_not_found`, `destination_busy`, `invalid_request`, `unauthorized_acl_tag`

### `adapter.enable@1`

Start an adapter (cloud sensor) collecting again by enabling its record.

- args: `name`
- result: `changed`, `enabled`, `name`
- permissions of the key: `cloudsensor.get.mtd`, `cloudsensor.set.mtd`

### `adapter.enable@2`

Start an adapter (cloud sensor) collecting again by enabling its record. A refusal says why, and then nothing was changed.

- args: `name`
- result: `changed`, `enabled`, `name`
- permissions of the key: `cloudsensor.get.mtd`, `cloudsensor.set.mtd`
- can refuse with: `access_denied`, `adapter_changed`, `adapter_not_found`, `destination_busy`, `invalid_request`, `unauthorized_acl_tag`

### `adapter.restart@1`

Restart a cloud adapter: its host lets go of it and a host takes it again; never turns it off. A few events may arrive twice, and a webhook whose sender never confirms may resend all.

- args: `name`
- result: `name`, `restarted_at_ms`
- permissions of the key: `cloudsensor.get.mtd`, `cloudsensor.set.mtd`
- can refuse with: `access_denied`, `adapter_changing`, `adapter_disabled`, `adapter_not_found`, `adapter_runs_once`, `destination_busy`, `gateway_refused`, `just_started`, `not_applied`

### `cases.add_entity@1`

Add an entity to a case. One that the case already has stays as it is, with changed: false.

- args: `case_number`, `note`?, `type`, `value`, `verdict`?
- result: `case_number`, `changed`?, `type`, `value`, `verdict`?
- permissions of the key: `investigation.get`, `investigation.set`
- can refuse with: `access_denied`, `case_merged`, `case_not_found`, `destination_busy`, `invalid_request`, `request_refused`

### `cases.create@1`

Open a case, or return the case that already holds the detection.

- args: `ai_client`?, `ai_session_id`?, `detection`?, `severity`?, `summary`
- result: `case_number`, `created`, `receipt`, `replayed`, `resource_state`
- permissions of the key: `ext.request`

### `cases.link@1`

Link a detection to a case. A detection can be in several cases; one already in this case is linked with changed: false.

- args: `case_number`, `detection_id`
- result: `case_number`, `changed`, `linked`
- permissions of the key: `insight.det.get`, `investigation.get`, `investigation.set`
- can refuse with: `access_denied`, `case_merged`, `case_not_found`, `destination_busy`, `detection_not_found`, `invalid_request`

### `cases.merge@1`

Move the detections of up to 20 cases into one case and close them. Notes, entities and files stay in the closed cases. This cannot be undone.

- args: `case_number`, `source_case_numbers`
- result: `case_number`, `changed`?, `last_updated_at`, `merged`
- needs an approval
- permissions of the key: `investigation.get`, `investigation.set`
- can refuse with: `access_denied`, `case_closed`, `case_merged`, `case_not_found`, `destination_busy`, `invalid_request`, `merge_too_large`, `request_refused`

### `cases.note@1`

Add a note to a case, once. A public note, which a customer reads, needs an approval by default.

- args: `case_number`, `content`, `note_type`?, `public`?
- result: `receipt`, `replayed`, `resource_state`
- may need an approval, by `public`
- permissions of the key: `ext.request`
- can refuse with: `case_not_found`, `destination_busy`, `gateway_refused`, `invalid_request`, `operation_conflict`, `request_refused`, `tenant_inactive`

### `cases.note@2`

Add a note to a case, once. A merged case is refused, and the refusal names the one that is left. A public note, which a customer reads, needs an approval by default.

- args: `case_number`, `content`, `note_type`?, `public`?
- result: `receipt`, `replayed`, `resource_state`
- may need an approval, by `public`
- permissions of the key: `ext.request`
- can refuse with: `case_merged`, `case_not_found`, `destination_busy`, `gateway_refused`, `invalid_request`, `operation_conflict`, `request_refused`, `tenant_inactive`

### `cases.update@1`

Change a case status, severity, assignees, classification, summary, conclusion or tags (the whole list), or reopen it, only if the case is still at the version that was read.

- args: `assignees`?, `case_number`, `classification`?, `conclusion`?, `expected_last_updated_at`, `reopen`?, `severity`?, `status`?, `summary`?, `tags`?
- result: `case_number`, `changed`, `last_updated_at`
- permissions of the key: `investigation.get`, `investigation.set`
- can refuse with: `access_denied`, `case_changed`, `case_merged`, `case_not_found`, `destination_busy`, `invalid_request`, `invalid_transition`

### `cases.update@2`

Change a case status, severity, assignees, classification, summary, conclusion or tags (the whole list; lengths in characters), or reopen it, only if the case is still at the version that was read.

- args: `assignees`?, `case_number`, `classification`?, `conclusion`?, `expected_last_updated_at`, `reopen`?, `severity`?, `status`?, `summary`?, `tags`?
- result: `case_number`, `changed`, `last_updated_at`
- permissions of the key: `investigation.get`, `investigation.set`
- can refuse with: `access_denied`, `case_changed`, `case_merged`, `case_not_found`, `destination_busy`, `invalid_request`, `invalid_transition`

### `http.send@1`

POST, PUT, PATCH or DELETE to a host the policy lists, with a shared connection's credential. A lost reply is resent only if the connection names an idempotency_header.

- args: `headers`?, `json`?, `method`, `params`?, `path`, `query`?, `text`?
- result: `content_type`?, `json`?, `omitted`?, `status`, `text`?
- can refuse with: `address_refused`, `capacity_busy`, `http_refused`, `invalid_request`, `no_ipv4_address`, `rate_limited`

### `jira.sync@1`

Copy a case's status or comment to its linked Jira issue, once.

- args: `event_id`, `link`, `plan`
- result: `case_revision`, `comment_id`, `content_sha256`, `cursor`, `field`, `jira_revision`, `note_id`, `origin`
- needs an approval

### `mail.quarantine@1`

Move an email to quarantine under the organization's mail policy.

- args: `event_id`, `expected_updated_at`, `mailbox_id`, `msg_uuid`, `placement`, `provider`, `reason`
- result: `action_id`, `msg_uuid`, `result`
- needs an approval
- permissions of the key: `mailsec.act`

### `mail.quarantine@2`

Move an email to quarantine under the organization's mail policy. A refusal says why, and then nothing was moved.

- args: `event_id`, `expected_updated_at`, `mailbox_id`, `msg_uuid`, `placement`, `provider`, `reason`
- result: `action_id`, `msg_uuid`, `result`
- needs an approval
- permissions of the key: `mailsec.act`, `mailsec.get`
- can refuse with: `access_denied`, `destination_busy`, `mail_not_enabled`, `message_changed`, `message_not_found`

### `mail.quarantine_copies@1`

Quarantine the listed copies of one email. decided_on is the one whose verdict was read, at that version. A copy that changed later is left alone. mail.copies_action@1 tells the outcome.

- args: `copies`, `decided_on`, `event_id`, `group_id`, `reason`
- result: `accepted`, `bulk_id`
- needs an approval
- permissions of the key: `mailsec.act`, `mailsec.get`
- can refuse with: `access_denied`, `destination_busy`, `invalid_request`, `mail_not_enabled`, `not_one_group`, `request_refused`, `too_many_copies`

### `notify.fleet@1`

Send a fixed notice that a workflow needs attention in one or more organizations, with a link to the page of all organizations.

- args: `channel`, `kind`, `workflow`
- result: `notification_id`
- permissions of the key: `ext.request`
- can refuse with: `access_denied`, `destination_busy`, `invalid_request`, `request_refused`

### `notify.person@1`

Send a fixed notice with a link to this run to a feedback channel. The message holds no text of the author: the details are on the run page.

- args: `channel`, `step`?
- result: `notification_id`
- permissions of the key: `ext.request`
- can refuse with: `access_denied`, `destination_busy`, `invalid_request`, `request_refused`

### `notify.person@2`

Send the workflow's own text, marked as written by it, with a link to this run, to a feedback channel that allows it. Links in it cannot be clicked.

- args: `channel`, `step`?, `text`
- result: `notification_id`
- permissions of the key: `ext.request`
- can refuse with: `access_denied`, `channel_refuses_text`, `destination_busy`, `invalid_request`, `request_refused`

### `okta.suspend@1`

Suspend an active Okta user, if the user has not changed since it was read.

- args: `event_id`, `expected_revision`, `expected_status`, `org_id`, `principal_id`, `user_id`
- result: `acknowledged`, `org_id`, `principal_id`, `revision`, `user_id`
- needs an approval

### `quota.sensor_raise@1`

Raise the sensor quota to the planned value.

- args: `ceiling`, `cooldown_seconds`, `desired`, `event_id`, `expected_quota`, `headroom`, `increment`, `revision`
- result: `requested`
- needs an approval
- permissions of the key: `billing.ctrl`, `sensor.list`

### `sensor.isolate@1`

Isolate a sensor from the network. An offline sensor applies it when it reconnects.

- args: `sid`
- result: `changed`, `isolated`, `requested`, `sid`
- needs an approval
- permissions of the key: `sensor.get`, `sensor.task`
- can refuse with: `access_denied`, `destination_busy`, `invalid_request`, `sensor_not_found`

### `sensor.rejoin@1`

Return an isolated sensor to the network. An offline sensor applies it when it reconnects.

- args: `sid`
- result: `changed`, `isolated`, `requested`, `sid`
- permissions of the key: `sensor.get`, `sensor.task`
- can refuse with: `access_denied`, `destination_busy`, `invalid_request`, `sensor_not_found`

### `sensor.tag@1`

Add or remove tags on a sensor. Tags starting with acl: or lc: need an approval by default.

- args: `add`?, `remove`?, `sid`, `ttl_s`?
- result: `sid`, `tags`, `tags_complete`
- may need an approval, by `add`, `remove`
- permissions of the key: `sensor.get`, `sensor.tag`
- can refuse with: `access_denied`, `destination_busy`, `invalid_request`, `sensor_not_found`, `unauthorized_acl_tag`
