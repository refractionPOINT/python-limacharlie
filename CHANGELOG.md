# Changelog

## NEXT

- `hive get` and `hive list` show what their help promises in `sys_mtd`: the `guid` of a record, who made and last changed it and
  when, and the last error with it. Until now they showed the etag alone, and the GUID that `workflow records uses` needs came
  only from `limacharlie api`. `hive export` and the other commands stay as they were. In the SDK it is `HiveRecord.to_dict(system=True)`.

### Endpoint Control replaces App Control and Network Control

- **New `limacharlie endpoint-control`**, for the new record types `endpoint_control_policy` and `endpoint_control_rule`. One policy
  covers programs and the network, and one rule says everything about an app. It has `policy` and `rule` (`list`, `get`, `set`,
  `delete`, `enable`, `disable`, `tag`), and the commands that `app-control` had: `status`, `readiness`, `signers` and `observations`.
- **`endpoint-control check` is new.** It says what happens to a program or a connection on a machine, and which policy and rule
  settle it.
- **Before a policy stops, the CLI says on how many machines.** `endpoint-control policy delete`, `policy disable`, and a
  `policy set` that changes which machines or areas the policy is for, show how many machines lose protection. `delete` always needs
  `--confirm`, the other two when machines would lose protection. If the machines can't be counted, nothing changes.
- **Removed: `limacharlie app-control` and `limacharlie network-control`.** Records of the old types stay available with
  `limacharlie hive`, and `app_control_policy` and `app_control_rule` still sync.
- **Changed in the SDK:** `limacharlie.sdk.app_control.AppControl` is now `limacharlie.sdk.endpoint_control.EndpointControl`. It has
  two new methods, `check` and `impact`. `allow_observations` writes `endpoint_control_rule` records.

### New permissions: `endpoint_control_policy` and `endpoint_control_rule` hives

- `sync pull --all`, `--hive-endpoint-control-policy` and `--hive-endpoint-control-rule` now read these two hives, which needs
  `app_control.get`, as for the App Control hives. A key without it fails `sync pull --all`; `sync pull --all-available` skips
  the hives with a warning. Pushing needs `app_control.set`, and read access to each Lookup that a rule names.
- `endpoint-control policy set`, `delete` and `disable` also need `app_control.get` and `ext.request`, to count the machines.
  `endpoint-control check` needs the same two.

## 5.45.0 - January 2, 2027

- **Workflows: `workflow run recover --run-id ID` tries the step that ended a run once more, without a job ID.** It takes the last step
  when that failed or was blocked and is a read or Python. `workflow run jobs` marks such a step (`can_recover`), and
  `workflow run get` prints the command. In the SDK, `Workflows.recoverable_job` finds it. The command needs the permissions that it
  needed before: `workflow.run.get`, `workflow.approve` and `workflow.exec`.
- **Workflows: `workflow records uses --selector table` says how many records the table has** (`records`, or `records_at_least` from
  10,000 on), which are lost when it is deleted. They are on the first page only. Without a number it is not known, which
  does not mean 0.
- Workflows: an approval that nobody can approve as things are now says so before somebody tries (`cannot_approve`), for example because its
  connection was changed after the run began. It can only be denied.
- Workflows: `starts_waiting_for_limit` names the starts that wait for the review of an update of the policy (`review`).
- Workflows: the calls of an organization's workflows to LimaCharlie have limits, such as 15 new cases in ten seconds. A step above one
  waits for its turn, and its `detail_code` in `workflow run jobs` says which one it is: `calls_per_second`,
  `cases_calls_per_second`, `new_cases_per_minute`, `history_reads_per_second` or `cases_busy`.
- Workflows: a run that a webhook started has `late_ms` too, when the start had to wait for a limit of the workflow.

## 5.44.0 - January 2, 2027

- Workflows: the command that `workflow health get` shows for the runs with an action of which nobody knows whether it was done
  names the organization. Without that it listed the runs of every organization that you can read.
- Workflows: `workflow run start --wait` says only once when a run begins later.
- **Workflows: starts by webhooks and schedules wait too when a limit is reached.** With `max_active` reached, a start by a D&R rule,
  a webhook or a schedule waits for the end of a run, up to `max_start_delay_seconds`, and is not refused or lost at once. In
  `starts_waiting_for_limit`, `last_lost_ms` says when the last start was lost, and `limit` can be `stopped` or `paused`: a stop or a
  pause ended starts that waited.
- **Workflows: `workflow status get` shows every stop that holds a workflow** (`other_stops`) and the stops that ended runs of it
  before (`earlier_stops`), with the command that lists what these runs left behind.
- Workflows: `workflow fleet status --health` and `workflow fleet attention` name the step where a run failed (`last_failed_at`,
  `failed_at`), and `workflow run get` the step that a person denied (`denied_step`).
- Workflows: `workflow fleet attention` says what the runs with an unclear outcome wait for beside it (`unclear_waiting_for`), and how
  many of the workflows with starts that wait did lose some (`start_limit_lost`).
- Workflows: `workflow run events` says what the step of each event does (`use`).

## 5.43.0 - January 1, 2027

- **Workflows: `workflow health get` and `workflow fleet attention --kind start_limit` say what holds every alert that waits to
  start a run, and why alerts were lost.** Besides the hourly limits, `starts_waiting_for_limit` can now name the part of the region that the
  organization has (`start_pace`), `max_active`, a full queue, the run budget and a delay of the service, with what to do about each.
  `scope` says whether a limit is that of the workflow or that of the organization. `expired_last_hour` counts every alert that was
  lost, also when the last try to start its run failed or a limit refused it at once.
- Workflows: `workflow health get` says how many runs have an action of which nobody knows whether it was done (`needs_resolution`).
- Workflows: a run that was accepted and begins later says why: the `reason` `start_pace` when its organization asks for more starts
  than its part, and `delayed` when whoever started it asked for the delay. `workflow run start` says it too, from the answer
  to the start (`reason`, `not_before_ms`).
- Workflows: `active_runs` of `workflow policy preview-revocation` and `workflow records uses` now counts the runs that wait for
  somebody to say what became of an action too, because they go on after that.
- Workflows: when a connection or its Secret was changed, replaced, turned off or deleted after the run began, a step that uses it
  cannot go on, and the service says `CONNECTION_CHANGED`. An approval that waits for such a step can only be denied.
- Workflows: in `workflow fleet attention`, `waits_for` has `approval` when nobody can tell whether you can decide it.
- Workflows: a refusal that is about a record that changed names it in `stale_reference` (`kind` and `name`), beside `remedy`.
  `WorkflowsError` has it too.
- Workflows: starts wait only when the whole organization asks for more than its part of the region. A few starts by hand begin at once,
  also then. That a workflow with up to 60 starts a minute never waits is no longer so.
- Workflows: a step that the service is too slow to send tries again for 10 minutes, and no longer for 60 seconds.

## 5.42.0 - January 1, 2027

- **Workflows: a run that waits says for what, in every list.** `waits_for` is there for each run that has not ended, also in
  `workflow run list` without a filter. It is empty when the run waits for no person. `workflow fleet attention` shows for each run what it waits
  for, and who can decide an approval that you cannot.
- **Workflows: `workflow run jobs --labels` names the items of a map by their own keys**, such as a host name, in place of a hash. The policy
  has to let people see values, and the audit log has each request. `workflow run item-labels` returns only the keys
  (`Workflows.get_item_labels`). It needs `workflow.evidence.get`.
- **Workflows: `workflow status get` and `workflow fleet status` say when a workflow cannot start because its saved version is turned off or
  expired** (`version_because`, `version_expired_at_ms`), and what to do. The refusal of a policy says it too. They also have
  since when new starts use the release (`live_since_ms`), and `fleet status --health` has the starts and failures of the last day
  (with a `+`, such as `1200+ starts, 0+ failed`, when there may be more).
- Workflows: `workflow run approval` says when an approval would send nothing because of a value in the request (`cannot_send`).
- **Breaking, Workflows: these fields of the JSON output and the SDK changed.** `failed_step` of a run and of `blocking_child` is now `failed_at`, with `step_id` and `use`.
  `targets_withheld` says why: `permission` or `restricted_run`. `earlier_version` of `workflow records uses` is now
  `unusable_because`: `changed`, `recreated` or `secret_gone`. `workflow run io` has the reason `inspection_no_time` when the
  policy keeps values for 0 seconds.

## 5.41.0 - December 31, 2026

- **Workflows: a run can begin when the event has no value for an input that a D&R rule names.** The input schema of the workflow
  decides. When it does not require the input, the run begins without it, and `workflow run get` names it (`inputs_missing`).
- **Workflows: `rule_faults` says which inputs did not fit.** It counts the starts of rules that began no run, with one of three reasons:
  `input_missing`, `input_invalid` and `key_missing`. They take the place of all reasons of before. `inputs` names the inputs.
  `workflow health get` and `workflow fleet attention --kind rule_fault` say it in words.
- **Workflows: `workflow records uses` shows what uses a connection or a table**: the releases, also through a child workflow, and
  their unfinished runs. For a connection it says which releases were made before it changed and cannot use it any more, and
  what the last `workflow connection check` found. It needs `workflow_policy.get`. It takes the place of
  `workflow policy preview-revocation` with the selectors `connection` and `table`, which are gone.
- **Workflows: a list of runs shows more of what waits for a person.** An action whose outcome nobody knows is in
  `pending_outcomes`, with the command that settles it. An approval that you cannot decide says who can (`deciders`).
- Workflows: `workflow run approval` has `may_decide`, `cannot_decide` and `may_decide_from_ms` at the top and no longer in
  `deciders`, so it also says that you voted already when the policy names nobody.
- Workflows: `workflow run jobs` says in `members` which places below a field an answer to `workflow run reconcile` must have, and
  in `can_check_again` where the service can look again itself what became of an action (`--outcome lookup`).
  `can_go_on` says whether the run goes on once you settled the action. `workflow run get` says when it doesn't.
- Workflows: `workflow fleet status --tag TAG` lists the workflows with a tag. `workflow fleet attention --longest-wait` has the run
  that has waited longest for a sandbox at the top, and says how many approvals only others can decide.
- Workflows: `workflow status get` shows the warnings that saving the policy would give now. The remedy `remove_access_tag` says that an
  access tag on the workflow's own record keeps it from running. Some refusals have a `detail_code`, which names the exact cause.
- Workflows: `workflow run get` says when a failed step is tried again, which value a step lacked, how long the run waited for a
  sandbox, and whether and until when the values of its steps are kept.
- Workflows: `workflow validate --rules` no longer warns about an input that some alerts lack when the workflow does not require it.

## 5.40.0 - December 31, 2026

- **Workflows: `workflow run io` shows why a service or an extension refused a step.** `response` has what it said, for a step that
  ended `http_refused` or `extension_refused`, also when the flow handled the failure. The policy has to let people see values
  (`inspect_step_values`), as for what a step takes and returns. `workflow run get` prints the command for a run that failed this way.
- Workflows: the approvals that wait, `workflow run changes`, `workflow held list` and what a stop leaves behind name the extension and its
  action, such as `ext-name/action`, in place of `extension.request@1`. The JSON has them in `extension` and `action`.
- **Workflows: when you say what an action answered, you no longer have to make up a value that you don't know.** Only the fields that
  every later path of the flow reads are `required`. `workflow run jobs` says which ones only some paths read (`some_paths`) and which
  have a default. `workflow run reconcile` says what the answer lacks (`answer_missing`). `Applied(...)` in tests follows the same rule.

## 5.39.0 - December 31, 2026

- **Workflows has a new Python environment, and this version is made for it.** Lock your projects again with
  `workflow lock --upgrade`, then build them. The environment before it is gone from the service.
- **Workflows: one call for an action.** `await w.effect("open_case", "cases.create@2", connection="cases", target=..., args={...})`
  names the step and all that it sends. `operation_key` can be left out: the action is then done once per run. The build says
  when a run could use that key twice (`shared_key`). `w.intent` stays for a plan that a person approves before it is sent.
  **Change your flows:** a plan that nobody approves and nothing else uses is refused (`separate_intent`).
- **Workflows: a flow can call the actions of extensions**, also of your own ones: `extension.request@1`, and `extension.read@1` for an
  action that only reads. The policy lists each action in `extensions`. `workflow policy draft` and `workflow validate` know which ones a
  project needs, and `workflow review target` shows them to who approves the release.
- Workflows: the files of a template of the service come only when you ask for that template, so there can be many more of them.
  `workflow template list` has no `project_sha256` for these any more. `workflow init` returns it for every template, for
  `--template-sha256`. New is `workflow authoring starter`. In the SDK, `WorkflowProject.init(starter=...)` takes the answer of
  `Workflows.get_starter()`.
- **Workflows: `workflow run decide --decision approve` needs `--intent-sha256`.** `workflow run approval` shows what would be sent, such
  as the extension, the action and the data, and prints the whole command. Without the value nothing is sent, also with `--file`.
  Denying works as before. The lists of runs name the operation of every approval that waits.
- Workflows: `entity.get@1` says with `account` whether a user is a `person` or a `service`, when a source says so.
- Workflows: `workflow init` and `workflow stubs` no longer stop at a read that selects a part of an answer in a form of its own, such as
  `/json/id` of `http.get@1` or `/data/id` of `extension.read@1`. Its type is `Any`, and it can be missing.
- Workflows: `workflow validate` and `workflow render` warn when a D&R rule that starts the workflow does not name its events, because the
  service refuses such a rule when you save it (`rule_refused`). With `--strict` it is an error. The service checks more than that.
- Workflows: `workflow validate` finds a wrong fixed value and a wrong call to a cloud service in such a `w.effect` too. Editors and type
  checkers know the arguments and the result of each operation.

## 5.38.0 - December 30, 2026

- **Workflows has a new Python environment, and this version is made for it.** Lock your projects again with
  `workflow lock --upgrade`, then build them. The environment before it is gone from the service.
- **Workflows: a flow can ask who and what is behind an indicator.** `entity.resolve@2` finds the one person or machine that has an
  email address, a host name, an IP address, a sensor or an account, `entity.get@1` reads what belongs to it, and
  `entity.activity@1` what happened around it: flagged email, detections, sensors and findings. They need Cloud Security.
  `entity.resolve@1` is gone: a flow that uses it takes the new one, whose answer has other fields.
- **Workflows: a flow can ask where IP addresses are**, and whose network announces them, with `ip.locate@1`. It is free, for up to
  1,000 addresses in one read.
- Workflows: `workflow schema <operation>` and `workflow policy draft` say which permissions a step can do without, and what is
  missing then (`optional_permissions`). `workflow schema` has the operation's own `limits` too.
- **Workflows: local tests act more like the service, so a test that passed before can fail.** A `ctx.read` with times that cannot be
  answered ends with `invalid_request`, and an `ip.locate@1` with too many addresses with `too_many_addresses`, whatever the fake says.
  A fake answer that no read gives is refused, and the message names the field.
- Workflows: when a step of a local test refuses its own arguments like that, the case that `run.to_case` makes has that refusal, and
  no longer the answer of the fake, which no run would get.

## 5.37.0 - December 30, 2026

- **Feedback: the playbook that an answer starts can act on the organization.** `feedback request-approval`, `request-ack` and
  `request-question` take `--playbook-credentials hive://secret/<name>`, the API key that the playbook runs with, and the three methods of
  the SDK take `playbook_credentials`. Without it the playbook gets no SDK, as before. You need access to the secret yourself.
- `feedback channel add` and `feedback channel update` take `--slack-signing-secret hive://secret/<name>`, with which every click in
  Slack is verified. A Slack channel needs it for requests with `--playbook-credentials`.

## 5.36.0 - December 30, 2026

- **Workflows: a connection can sign in with a private key** in place of a client secret, as Okta and Microsoft Entra ID want it. The
  record of a connection of `kind: oauth2` takes `client_auth: private_key_jwt`, and its secret has `client_id`, `private_key`, and
  `key_id` (Okta) or `certificate` (Microsoft). The guide for assistants has both forms.
  `workflow connection check` signs in with the key and says what is wrong with it.
- Workflows: in a local test, `Fault("denied")` of a read or an effect has the code `authorization_revoked`, the one that the service
  gives. The step ended with that reason before too. A denied approval keeps `denied`.
- Workflows: a local test refuses a header `DPoP` that a workflow sets itself, as the service does. The platform sends the proof of
  possession for a connection that needs one.

## 5.35.0 - December 30, 2026

- **Workflows: a run that a person denied is no failure.** The approval did its job. `workflow run list` and `workflow run events`
  show it as `denied (blocked)`, and `workflow run get` says it in words and exits with 0. In JSON `state` stays `blocked` with the
  `reason` `denied`. The service leaves such runs out of the failure counts, out of `run list --state failed_any` and `fleet attention`,
  and sends no failure message. `workflow health get` and `workflow health list` count them apart (`denied_last_hour`,
  `denied_last_day`). `run start --wait` still exits with 0 only for a run that completed.
- Workflows: in a local test, a child run, a map or a joined step that ended only because a person denied something in it has the
  reason `denied`, as in the service. Until now it was `child_outcome`.

## 5.34.0 - December 30, 2026

- **Workflows has a new Python environment, and this version is made for it.** Lock your projects again with
  `workflow lock --upgrade`, then build them. The environment before it is gone from the service.
- **Workflows: a flow knows who answered and who decided.** `w.signal` gives `answer["value"]` and `answer["answered_by"]`
  (`None` when the answer came through the workflow's webhook). The value of `w.approval` has `approved_by`, the list of all who
  approved, and `except Denied as denial:` gives `denial["denied_by"]`. A name is `user:<user ID>` or `apikey:<key ID>`, never an
  email address. **Change your flows:** what `answer` was is now `answer["value"]`.
- Workflows: tests say who answered: `fakes.signals["go"] = Answered(value, by="user:ana")`, and
  `Answered(True, by=["user:ana", "user:bo"])` for an approval. In a JSON test case an approval names who decided in `result.by`.
- **Workflows: `cases.create@2` replaces `cases.create@1`.** `severity` is one of `critical`, `high`, `medium`, `low` and
  `info`, and `detection` has named fields: `detection_id`, `cat`, and if you want `source`, `sid`, `hostname` and `priority`.
- Workflows: `detection.get@1` also returns the event that the rule matched (`detect`).
- Workflows: `search.query@1` is gone. `search.query@2` reads a search page by page.
- **Workflows: `ctx.utc()` and `ctx.printable()` in the steps.** The first writes the run's time as text. The second makes one
  line, or a quote, of text that others wrote, without characters that nobody sees, and cuts it to a number of bytes.
- Workflows: `workflow validate` finds a fixed value that any operation refuses, at its place in the flow. Until now it
  knew only the severity and the detection of a new case.
- **Workflows: `workflow validate --rules` warns when a rule needs a field that an alert may not have**, such as
  `{{ .detect_mtd.level }}` or `$path: priority`. For an alert without it the rule starts nothing. The warning shows how to
  write it with a default.
- **Workflows: alerts that a rule could not hand over.** When a D&R rule matches and cannot start its workflow, for example
  because the event has no value for the `key`, `workflow health get` says why, how often and which rule (`rule_faults`). The
  `state` is then `alerting`. `workflow fleet attention --kind rule_fault` lists such workflows of all organizations.
- Workflows: when your tests write a test case with `write_case`, `workflow test` runs everything once more with the new case.
  Until now the first run failed on the case of before, for example after `workflow lock --upgrade`. `workflow validate`
  and `workflow build` say it in the hint.
- Workflows: `workflow review list`, `workflow history` and `workflow fleet status` say which changed record made the service
  prepare a release again (`renewed`), as `workflow status get` does since 5.33.0. The history says it for a workflow without
  a required review too.
- Workflows: `workflow replays list` says why a replay timed out (`reason`), as `workflow replays get` does.

## 5.33.0 - December 30, 2026

- **Workflows: why a release waits for a review although nobody saved its policy.** When a connection, a Secret or an AI agent of
  a workflow changes, the service makes its release again. `workflow review target` and `workflow status get` now name what
  changed (`renewed`), and stderr says it in words: "made again because the Secret crm-key changed".
- Workflows: `workflow review target` says when you cannot approve the release, for example because another one took its place.
- **Workflows: `workflow status list --expired`** lists the workflows whose policy expired. In the SDK: `expired=True` of
  `list_activation_status`.
- Workflows: `workflow status get` names the child workflow whose change keeps the parent from running.
- Workflows: a wrong JSON test case shows every wrong field by its name, with the correct form, for all kinds of observations.

## 5.32.0 - December 29, 2026

- **Workflows: alerts that wait for an hourly limit.** Above `max_starts_per_hour` and the two limits for events, starts of D&R
  rules wait for a place instead of being refused. `workflow health get` says how many wait and how many expired, for each limit
  (`starts_waiting_for_limit`), and `workflow fleet attention --kind start_limit` lists such workflows of all organizations.
- Workflows: the guide for assistants says that a signal has no form. Several fields are one value: `{"answer": answer}`.

## 5.31.1 - December 29, 2026

- **Workflows: the guide for assistants shows the answer to a signal in a JSON test case.** Before, it named only some of the fields.
  Its example of a wait now ends before the run itself does, so the flow can handle that nobody answered.
  When an answer has another form, `workflow validate --strict` and `workflow test` now show the correct one.

## 5.31.0 - December 29, 2026

- **Workflows: `workflow test` installs the packages of the workflow by itself.** They come in the versions of `pylock.toml` into a
  folder that only the tests see, so the packages of limacharlie stay as they are. Before, it asked you to install them, and
  packages such as `requests` or `pyyaml` then broke a version that limacharlie needs. `--no-install` tests with what your Python
  has. For `pytest` started by hand there is `--workflow-packages`, with the `packages_dir` that `workflow test` prints.

## 5.30.0 - December 29, 2026

- **Workflows: say why you deny.** `workflow review deny`, `workflow review revoke` and `workflow run decide --decision deny` take
  `--note`, one line of at most 512 characters. The note is beside who decided: `review_note` in `review target`, `review list`,
  `release get` and `status get`, and `decision_note` in `run events`. No workflow can read it. An approval takes
  none. In the SDK: `note` of `add_review` and `decide`.
- **Workflows: which approvals are yours.** `run list`, `run get` and `run approval` say whether you can decide an approval, and
  when you cannot, why: the policy names others, the approval is escalated to you only later, you voted already, or the service
  cannot tell who you are (`may_decide`, `cannot_decide`). Approvals of others stay in the list. `run list --waits-on caller`
  leaves them out, `--waits-on others` lists only runs that wait for them, and `--wait-counts` counts both.
- **Workflows: what makes a blocked workflow run again.** `status get`, `status list`, `release get` and `fleet status` say what a
  person has to do (`remedy`), such as to restore a Secret, to correct a connection or to save the policy. A refused start has the same word.
- Workflows: the receipt of `run decide`, `held send` and `held drop` names the `workflow` and the `operation`.
- Workflows: `run approval` and `workflow --help` no longer say that somebody else has to decide. Whoever has `workflow.approve`
  can, also for a run that they started or a change that they saved.

## 5.29.0 - December 29, 2026

- **Workflows: a new environment for Python steps.** Packages come compiled and compressed, so steps start faster. It is the only
  one that runs from now on, here and in every region: run `limacharlie workflow lock --upgrade` in each project once, then publish
  it again.
- **Workflows: runs that wait for a sandbox.** `workflow fleet attention --kind waiting_for_sandbox` lists the runs with a Python
  step that has waited for a sandbox for more than 5 minutes, and counts them. They go on by themselves, so they are in the list
  only when you ask for them. `workflow health get` says how many of one workflow there are, and the list of steps of a run since
  when a step waits. In the SDK: `kinds` and `count_kinds` of `fleet_attention`.
- **Workflows: a changed connection, Secret or AI agent needs no save of the policy any more.** The next start makes a new release
  that uses it, and with `require_review` that release waits for an approval first. `fleet save-policies` stays for what still needs
  a save, such as a table that was made again or lost a column. This is a change of the service, and the texts say it.
- Workflows: the service leaves the folders named `tests` of Python packages out of what it builds, and a build says so with the
  warning `tests_left_out`. A step that needs a file from one fails with the `detail_code` `not_in_package`.
- `limacharlie --help` says what `api` and `completion` do.

## 5.28.0 - December 29, 2026

- **Workflows: whoever has `workflow.approve` can approve a release, also one that they saved, and decide an approval that a run
  waits for, also of a run that they started or gave input.** The service used to refuse both. Give the permission only to those
  who should approve. `approvers` in the policy still limits who may decide in a run.
- **Workflows: connections to AWS and Google Cloud.** A `workflow_connection` record takes `kind: aws` (`region`, `service`,
  and optional `role_arn` and `external_id`) and `kind: google_service_account` (`scope`, and optional `subject`). The
  platform signs each request. `workflow connection check` signs in, and `review target` shows the `action` of a call to
  AWS and the role, scope or user of the connection.
- **Workflows: a search that a service wants as a `POST` can be a read**, with `http.query@1`. The `workflow_connection`
  record declares it in `reads`: the path, what is always sent, and what a step may give. Such a call needs no approval.
  `review target` says which calls these are and who changed the connection last. `validate` compares the steps with the
  record when it is beside the project.
- `hive set`, `hive validate` and `sync push` refuse a `workflow_connection` record in which YAML took a text of `reads` for a
  date, a number or a boolean, and say which value needs quotes.
- **Workflows: `validate` warns about code that a sandbox stops**: a call in an activity that opens a connection, starts a
  thread or a process, or searches where a step of the flow could wait longer. Each warning has the file, the line and what
  to do instead. `--strict` doesn't count these.
- Workflows: `validate` checks connections to AWS and Google, and the calls that use them, when their records are beside
  the project or in a `--rules` path.
- Workflows: an answer of type `application/xml` arrives as `text`, at every connection.
- Workflows: when the code of a step fails, `run get` also says what to do about it, if the service knows (`hint` in `failure`
  of `run jobs`). A step whose code ended its own process says so.
- **Workflows: credentials in the answer of an outside service are withheld from a step**, by the name of the field, such as
  `access_token` or `client_secret`. `withheld_fields` in the answer names them. A step that needs one names it in its
  `projection`, and a reviewer sees that. LimaCharlie's own operations never get such a value: a step that would write it into
  a table or a tag ends with the reason `credential_in_data`. Tests with fakes do the same.
- **Workflows: `review target` says on stderr what a reviewer has to know**: who saved the policy since the last approval,
  who took an approval back, and which calls look like a risk.
- Workflows: `status get`, `status list` and `fleet status` have `expires_at_ms`, and stderr says when a policy expires within
  30 days. `fleet status` and `fleet attention` show the reason beside the state of a run.
- Workflows: `connection check` says whether the service took the credential (`checked` is `signed_in`) or only the form of the
  secret was checked (`form_only`). The codes of a failed sign-in can have a cause after a dot, such as
  `token_refused.invalid_client`.
- Workflows: a publish that a region refuses because it has an older toolchain than the lock says first to try again in a few
  minutes: the region may be in the middle of an update. `deps add` says for a package without a wheel that a step has no
  network, so the client library of a service would not help there.
- **Workflows: `workflow test` refuses what the sandbox refuses.** The code of a step cannot open a connection, look up a host
  name, or start a thread or a program, and gets the same errors as on the platform. The failure says what to use instead.
  Such a step used to pass here and fail in a run. Fakes, fixtures and tests can still do all of it.
- **Workflows: `workflow test` stops when a package of `pylock.toml` is installed in another version**, and prints the command
  that installs the right ones.
- **Workflows: a failed suite case says what it expected and what the run gave**, for each difference. It said only which kind
  of assertion failed. Values that look like a credential are not shown.
- **Workflows: `run start --wait SECONDS`** waits until the run has ended and prints it. The exit status is 0 only when it
  completed.
- Workflows: `run get` of a run that ended says how to see what its steps took and returned, and what that needs. `run io` says
  why the values are not there, and `policy draft` names the setting.
- Workflows: `workflow validate` prints `ok` and the diagnostics, without the plan and the source map, which `workflow graph` and
  `workflow build` have. stderr names the rules in the project and in `--rules` that start the workflow.
- Workflows: an answer about a policy that has just expired is no longer refused as `invalid_response`.
- **When a permission is missing, the advice names it** and says how to get it. It used to be `auth login` or the status page,
  also when the error itself named the permission.
- `api-key create` and `api-key delete` print their messages on stderr, so stdout has only the document with `--output json`.
- **Workflows: only the newest generation of the toolchain runs, here and in every region.** A project or a package of an
  older one is refused: run `limacharlie workflow lock --upgrade` in the project once, then publish it again. A toolchain that
  5.26.0 or older installed from files has to be installed again.
- Workflows tests: `fakes.signals[name] = value` replaces a value that was set before, for example in a fixture. It used to add
  a second signal, and the step took the first one. `del fakes.signals[name]` removes it.
- Workflows: when a workflow or its policy does not exist, `status get` names the missing record, if you may read such
  records (`record` in the error).

## 5.27.0 - December 28, 2026

- **A D&R rule can start a workflow of another organization.** `dr set`, `dr import`, `hive set`, `hive validate`,
  `hive rename` and `sync push` now save a rule whose `start workflow` action has `org`. They ask for a token of the
  rule's organization and the ones that its rules name, with only the permissions that saving a D&R rule needs. You
  need `workflow.exec` in each of them, with `limacharlie auth login` or a user API key. An organization's API key
  cannot do this. The error says in which organization the permission is missing. The SDK does the same in `Hive.set`,
  `Hive.validate`, `Hive.rename` and `Configs.push`.
- SDK: `Client.mint_jwt` takes `oids`, for a token of several organizations, and `perms`. `Extensions.request` takes
  `impersonator_jwt`.
- **`user permissions set-role` names the permissions that the user lost**, in a warning on stderr with the command that
  grants them again. A role replaces all the permissions that were granted to the user directly, and no role includes
  opt-in permissions such as `workflow.*`. Stdout and the exit code are the same as before.
- Fixed the help of `user permissions set-role`: it said that Owner has full access to all features.
- Workflows skill: a table keeps its records when its `columns` change. The guide said that it starts a fresh table.
- `user permissions add` takes several permissions: `--permission a,b`, or `--permission` repeated.
- Workflows: the next starts of a `[schedule]` with fixed hours follow the service on the days the clocks change. A local
  time that the clocks skip starts once, right after the jump: `30 2 * * *` had no start that day. One that they repeat
  starts the first time only: `30 1 * * *` had two. Schedules with `*` or `*/n` in the hour field still go on through the
  change.
- Workflows: a `workflow_connection` of kind `oauth2` can sign in with a client ID and secret alone (client credentials),
  as Microsoft Graph, CrowdStrike, ServiceNow and Zscaler want it. `WorkflowConnection` has the new fields `scope`,
  `token_params` and `client_auth`. `workflow connection check` signs in, and answers with a `code` and a `message` when
  that fails.
- Workflows: a number past 9007199254740991 in the `json` of a fake for `http.get@1` or `http.send@1` arrives as text with
  the same digits, as it does from a real service. It used to fail the test.
- SDK: `cancel_run` and `cancel_build` of Workflows no longer need `expected_revision`.
- **Workflows: while an update waits for its review, or after it was denied, new starts go on with the release before
  it.** `status get`, `status list` and `fleet status` show that release in `standing`, and since when the update waits in
  `waiting_since_ms`. stderr says it too. `fleet status --expect` counts an organization as behind while new starts there
  use another package. So an update to the expected one that nobody has approved yet counts as behind when `standing`,
  which names what runs until then, is on another package: the exit status is then 4.
- Workflows: fixed `outcome_unknown` for a denial or a revocation that took effect. The service takes `review deny`,
  `review revoke` and `policy revoke` whatever revision you name, so the one in the answer can be any, also a lower one.
- Workflows: `workflow package find --package-sha256 HASH` (SDK `find_package`) finds a package by the digest that a
  workflow or its policy names, also when it was never active. It needs `workflow.get`.
- **Workflows: `health get`, `health list` and `fleet status --health` say when connections of a workflow cannot sign in.**
  `connection_problems` has how many (`count`) and one of their codes (`code`), and stderr says it in words. The `state` of
  such a workflow stays as it is.
- **Workflows: a project that an earlier version locked needs `limacharlie workflow lock --upgrade` once** before you
  publish it again. limacharlie 5.26.0 cannot publish any more.
- **Workflows: later updates need no new lock.** From now on a project builds to the same package after an update of
  limacharlie, and `workflow lock` keeps it on its version of the toolchain. `workflow lock --upgrade` moves it to the
  newest one, and stderr says so.
- **Workflows: `http.send@1` takes `form`**, for a service that wants an HTML form (`application/x-www-form-urlencoded`).
- **Workflows: `search.query@2` reads a search page by page**, up to 100 rows each, and says why a page ended and what it
  could not read.
- Workflows: `omitted` in the answer of an HTTP step can be `invalid_json`, for a body that the service calls JSON and that
  is none. It was `unsupported_type`.
- **Workflows: `workflow deps add` puts Python packages in a project.** `limacharlie workflow deps add pydantic 'pandas>=2'`
  or `-r requirements.txt` chooses exact versions for the sandbox of the service, also on a Mac, writes `pyproject.toml`,
  `pylock.toml` and `workflow.lock`, and gets the wheels. It names a package that the sandbox cannot run, such as one that
  has only source code. `deps remove` takes packages out, and `deps fetch` gets the locked wheels after a clone. It uses
  pip, or uv when this Python has no pip. `workflow validate` says when a package hides a module of the project.
- Workflows: without `--wheels-dir`, the folder `wheels` in the project has its wheels.
- **Workflows: `workflow lock` refuses a version range in `pyproject.toml`**, such as `pandas>=2`. The service takes only an
  exact version there, so such a project could be locked and not published. The message says what to write.
- Workflows: `image` in `run jobs` and `run events` is the sandbox image that an activity ran in.
- Workflows: a lock or a package of a generation that this version does not have is refused with the advice to update
  limacharlie. `workflow lock` used to replace such a lock with an older one. It refuses a damaged lock too: restore the
  file, or run `workflow lock --upgrade`.
- `api-key create --store-secret NAME`: the output also has `secret`, with the name as `hive://secret/NAME`. It still has
  `api_key`, but a later version will not print the key with this option, and a note on stderr says so: a script should
  use the secret. When the key cannot be stored, the error says which key to delete, and does not print it.
- **Changed behavior:** `workflow publish` refuses a project whose test suite starts more than 64 activities before
  anything is uploaded. The region refused it before, after the upload. When the flow could start more, the command runs
  the suite to count them, which runs the project's code and needs pytest. stderr says so. `workflow validate --strict`
  does the same.
- **Changed behavior:** `write_case` and `run.to_case` record a failed attempt of an activity as a `fault` only when a fake
  ended it. When the code failed by itself, the build runs the code again, so a case can no longer hide a failure. The cases
  that they write also check the records that the run wrote. Cases that you have stay as they are.
- **Changed behavior:** in the local tests of workflows, the second run and all later ones with the same `Fakes`, or the same
  `tables`, have a run ID of their own. They used to replace what the first one saved under its ID.
- Workflows: `workflow publish` can be repeated with the same `--idempotency-key`. The same content is published once, a
  changed project is published anew, and after a build that failed because of the service the same command starts another
  one. The error says when that was the reason. `Workflows.publish` of the SDK still takes the key as it is.
- Workflows: `validate --rules` and `render` warn when a rule passes a field that no live alert or event has, such as
  `$path: ts`, which is added when an alert is stored. Such a rule starts nothing. With `--strict` it is an error.
- `hive set --etag ETAG` writes only if the record still has this etag. A write that is refused with `ETAG_MISMATCH` now
  says how to go on.
- Workflows: `policy draft --rule-name NAME` puts a rule in `dr_rules` whose file has no name, as `dr set` reads it.
- Workflows: a silence alarm, a limit of runs and the other limits of `monitor` need no feedback channel: they send their
  event without one. `render --strict` no longer refuses them.
- Workflows: a local run whose inputs or config do not fit their schema names the field and the schema. A local run that
  takes too long says how to give it more time: `run(..., timeout=SECONDS)`.
- **Changed output:** `workflow tool install` and `workflow tool verify` answer with a list, `generations`. Each entry has
  the fields that the answer had, and `generation`. `verify` also has `missing`, the generations that are not installed.
  SDK: `Toolchain.install_release` returns a list, and `Toolchain.verify_all` is new.
- Workflows: `get_authoring_catalog` takes `generation` (`workflow authoring catalog --generation`): `newest`, or an ID. The
  answer then has `generations`, all that the region builds with. `template list`, `init` and the advice after a refused
  `publish` use it.
- SDK: `WorkflowProject.lock` refuses a `tool` of another generation than the lock would be for.
- `workflow tool install` without files gets the toolchains of all generations. An installation from files is for one
  generation: install each one that your projects are locked for.

## 5.26.0 - December 26, 2026

### Breaking: two functions of `SessionAttachment` in the SDK

- The first argument of `approve_tool` and of `answer_question` is now called `request_id`. It was `tool_use_id` and
  `question_id`. Pass the `request_id` of the message that you answer. Code that passes the argument by its old name
  gets a `TypeError`. Answers of these two functions never reached the agent before.
- `approve_tool(..., scope="session")` without `pattern` is now a `ValueError`: it approved a single call.

### Workflows: the toolchain can be downloaded

- **The first `workflow` command that needs the compiler and simulator now downloads and installs them.** 5.25.0 has the
  code for it, but no files were published for it, so `workflow init`, `lock`, `build`, `test` and `publish --project`
  failed there with "missing workflow-tool for this version of limacharlie". Upgrade to use them. The toolchain runs on
  Linux and on macOS 13 or later, on amd64 and arm64, and needs a CPython 3.13 on the machine.
- On Windows these commands say that the toolchain runs in WSL (Windows Subsystem for Linux).
- The example of the Workflows skill is locked for this toolchain. Lock a project that you made with an earlier version
  again: `limacharlie workflow lock --project DIR`.

### Fixed: `cloudsec compliance run` on large accounts

- A compliance assessment that takes minutes no longer fails with a gateway timeout, and no longer starts over with each
  retry. The command asks for the same run until it is finished, for up to 15 minutes. If the run is still not finished,
  the error gives the run id: run the command again with `--run-id` to get the finished run. SDK:
  `create_compliance_run(timeout=...)` sets the limit.

### Host Posture: hosts by scan state

- `host-posture results hosts` takes `--state` (`scanned`, `waiting_for_sensor`, `waiting_for_answer`, `update_needed`,
  `access_restricted`), for example to list the hosts whose sensor is too old to scan. SDK: `query_hosts(state=...)`.

### Fixed: `ai session attach` and `ai chat`

- An approval or an answer now reaches the agent. The CLI sent it under a name that the service does not read, so the
  agent kept waiting. For the SDK see "Breaking" above.
- Answering `session` to an approval approves the later calls of that tool too. A Bash command can only be approved
  once: the service matches the start of a command, and what follows can write a file or run another command.
- What you type after a request is always the answer to it. It could be sent to the agent as a prompt.
- `/quit` detaches at once, also while an approval waits. `/interrupt` works there too. The command also ends by itself
  when the session ends, and not after one more Enter.
- Several options of a multiple-choice question can be chosen by number, such as `1,3`.

### Fixed: `case add-note`

- `--type` accepts `recommendation`, as the Cases API does.

### Fixed: help texts

- `extension config-set --ai-help` has working examples for the Lookup Manager, the YARA Manager and Integrity. The old
  ones used keys that these extensions ignore, so the configuration was saved and did nothing.
- `extension request --ai-help` does not offer `list_rules`, `add_rule` and `remove_rule` any more: no extension it
  named has them. Rules are the extension's configuration.
- `org config-set --ai-help` says that automatic sensor upgrades (`sensor_auto_upgrade`) are not available yet.
- `case --help` does not call Cases a closed beta any more.

### Workflows: runs are kept for 30 days

The Workflows service keeps a run for 30 days after its end, and not for 90. This version follows it.

- `workflow fleet attention --since` goes back 30 days at most. A longer time is refused before anything is sent.
- `workflow run observe` takes a window of at most 30 days (`--window-ms`, or `--from-ms` and `--until-ms`).
- Who stopped a workflow, who lifted the stop, and why, are known until 30 days after the lift.
- `workflow run graph` says that oldest events may be gone when the run began more than 60 days ago: the history keeps
  an event for 60 days.
- `capture.retention_seconds` of a policy is at most 2592000 (30 days), as before.

### Workflows: usage of one day, and what the runs used

- `workflow usage --period 2026-12-25` reads one UTC day. Before, only a month was accepted. In the SDK:
  `run_usage(period="2026-12-25")`. A day does not go with `--by source`, and `budget` still takes a month only.
- `Usage` has new fields: `runs_started`, `started_by_trigger`, `python_steps`, `python_ms`, `python_ms_at_least_10s`,
  `steps_by_kind`, `runs_by_python_time`, `runs_by_steps` and `kept_bytes`. They are missing when the service does not
  count them yet.

## 5.25.0 - December 25, 2026

This release has the new Workflows commands and SDK. They replace the experimental Workflows commands of 5.24.0 and earlier,
and projects made with those have to be written again. Workflows is not available in any production region yet, see the
[documentation](https://docs.limacharlie.io/3-detection-response/workflows/). Where an entry below asks for a later
Workflows service or a service of a generation up to 6, that is the first official release of the service.

### Security: orjson is not used any more

- **limacharlie does not install or use `orjson` any more.** Four advisories were published for it: GHSA-x24x-6cph-g679
  (critical: writes past its buffer when it encodes nested lists), GHSA-gxwc-9pfr-x84p (high: the same when it encodes
  text and numbers), GHSA-8w9h-qcf8-jg86 (high: can give a value to the wrong key when it parses) and
  GHSA-xx49-6mph-j9xm (medium: reads released memory). No release fixes them: 3.13.0, the newest, is affected. The CLI
  wrote its JSON output and the JSON in table and CSV cells with it, and events hold text that an attacker can choose.
  JSON now goes through Python's own `json`.
- An `orjson` that is installed already is ignored. Upgrading limacharlie does not remove it: run `pip uninstall orjson`
  when nothing else in that environment needs it.
- JSON output is the same, with these exceptions. Very small numbers are written `1e-07` and not `1e-7`. An integer
  beyond 64 bits and half of a surrogate pair (`"\ud800"`) are now written, where the command failed before.
- `search checkpoint-show` as a table does not leave out a page of results any more because one value in it is such a half
  pair or a number like `1e400`. Table and CSV output show the half pair as `\ud800`.
- Writing JSON takes 2 to 4 times as long: about 0.15 seconds for 20,000 events (27 MB) in one line. Indented JSON takes
  about 1 second for the same events on Python 3.10 to 3.12, and 0.2 seconds on 3.13 and later.
- `limacharlie.json_compat` has no `HAS_ORJSON` and no `backend_name` any more.

### Update before you use `approvers`

- **`approvers` in a policy needs this version or a later one.** 5.24.0 and earlier cannot write such a policy. A build
  from a commit after 5.24.0 that does not know `approvers` can remove it: `workflow rollback` wrote the policy without
  it and without a word, and then everybody who holds `workflow.approve` may decide.
- From this version on, no command removes a field that it does not know. `workflow rollback`, `workflow policy set`,
  `workflow policy update` and `workflow save` refuse, name the field and say to update. Nothing is written then.
  `workflow save` reads the record first and needs `workflow.get` for that.
- What is not in a file that you push is still removed: `sync push`, Git Sync and `workflow policy set` make the policy
  what the file says. When somebody set `approvers` in the console, add it to the file.

### Workflows: the CLI says what is wrong and what to do next

- **`workflow publish --target` works with a user API key or a login.** It sent a token of one organization, and the
  service refused it with a bare 401. It now sends the token of a fleet command, behind which the service looks up the
  permissions that you have now. So one publication can go to 2,048 organizations. A refusal names the organizations
  where `workflow.set` is missing. This needs the next version of the service: until then it is refused with a 403 that
  says so.
- **`workflow publish` waits when the service has no room for another build.** It sends the same request again until
  `--wait` is over, for 2 to 12 minutes, and says so once in a terminal. The time to send the files does not count. Before,
  it ended with an error. The same goes for a refusal because of too many requests (429) that says when to come back. When
  the service took nothing all the time, it says which idempotency key to use for the next try. In the SDK: `on_busy` of
  `publish`, and `hint` of the error. A refusal because of the limit of requests says that.
- **Many `workflow publish --wait` commands at once stay within the hourly limit for reads.** A build is polled every second
  at first, and less often the longer it takes, up to every 15 to 19 seconds. Before, it was every second all the time. The
  same goes for `--wait` of the other commands. After a 429, the wait goes on when the service says so. When the time is up
  then, the `reason` is `limit_reached`, a new value, with the limit in `message`. Before, it was `unavailable`. The exit
  status is still 4. The text says that the build may still be running, not to publish it again, and how to go on.
- `case list` says on stderr when the list is empty because you may not read the cases (`investigation.get`), or because the
  organization has no Cases. The list and the exit status stay as they were. In the SDK: `Cases.check_readable`.
- The commands about one run take its ID without the option: `workflow run get RUN_ID`. `--run-id` works as before.
- `workflow run get` says what the run is about: the subject, the sensor, the case, the detection and the event.
- An error with a code that this version does not know keeps what the service says about asking again (`retryable` and
  `retry_after_ms`). Before, it said that asking again does not help.
- When the service refuses a `workflow.lock` as made for another version, `workflow publish` says whether to lock again or to
  update limacharlie first. `workflow lock` says when it wrote the same lock as before.
- A wrong command line names the option or argument that is missing or wrong: `Missing option '--idempotency-key'`, not
  `Missing parameter: idempotency_key`. This is so for every command.
- `workflow publish` and the commands with `--wait` show in a terminal that the build still runs, and for how long. In the
  SDK: `on_poll` of `publish`.
- `workflow run decide` needs only `--run-id`, `--approval-id` and `--decision`. It reads the rest from the run, which
  needs `workflow.run.get`. In the SDK: `waiting_approval`. With `--intent-sha256` it refuses to decide about another
  action than the one that you looked at.
- SDK: a `Client` with a `jwt` and no `api_key` or `environment` uses that JWT for every Workflows call. When it expires,
  the call fails with `unauthorized`. Before, an API key from the environment or the config file, which can be another
  person's, replaced it. To renew it, give the client your `api_key` or an `on_refresh_auth`. The same holds for
  `Extensions.request` with `single_attempt=True`.
- `workflow run get` of a run that failed, was blocked, ran out of time or has an unclear outcome names the step, its
  place in your code, the reason and the next command. `run get` and `run approval` print the command for an approval.
- `workflow publish` and `workflow builds get` show in a terminal why a build failed. Before, they showed only the
  number of messages.
- `workflow fleet status --expect` with the organizations named by `--oid` or `--oids` names those that do not have the
  workflow (`missing`), and exits 4. Before, it said only how many there are and exited 0.
- `workflow init noisy-host` writes `name = "noisy-host"` in `workflow.toml`. Before, every project had the name of its
  template, such as `decision`, and `workflow policy draft` did not find the rules that start the workflow.
- `workflow render` and `workflow validate --policy-file` warn when `monitor` names a channel and the policy has no
  `identity` or no grant for `ext-feedback/send_notification`: no message goes out then.
- `sync push` shows the records that were refused, and why, one per line. Before, it showed the raw answer of the API
  when that had a second error code. In the SDK: `SyncFailedError`.
- A local test whose fake answer lacks several fields names all of them.
- `workflow run get` of a run that waits for an approval prints the command that shows the approval's ID.
- `workflow validate` and `workflow stubs` work in a project whose suite has no case yet.
- `workflow run list` in a narrow terminal shows the whole run IDs below the table.
- An error of a `workflow` command is text in a terminal. In a pipe or a script it is the JSON line that it was.
- `secret set` says when the secret is disabled, and how to enable it.

### New permissions: Workflows in many organizations, and AI questions

- `workflow fleet attention`, `fleet stop-changes` and `fleet status --health` need `workflow.run.get` in each
  organization, and so does the list of what stays behind in `fleet stop`. The targets in it need `workflow.approve`.
  `fleet stop` and `fleet lift` need `workflow.revoke`, `fleet set-secret` needs `secret.get.mtd` and `secret.set`, and
  `fleet save-policies` needs `workflow.get`, `workflow_policy.get` and `workflow_policy.set`.
- `workflow fleet stop-status` (SDK `fleet_stop_status`) needs `workflow_policy.get` in each organization.
- The warnings about channels in `workflow health get` and `health list` need `workflow_policy.get`. Without it the rest of
  the health is there as before.
- `workflow held list` needs `workflow.run.get` in each organization, and the targets in it `workflow.approve`.
  `workflow held send` and `held drop` need both.
- A workflow that uses `w.ask` needs `ai_agent.exec` on the API key in the `identity` of its policy.
- `workflow records put`, `merge`, `incr`, `delete`, `get` and `list` (SDK `change_records` and `search_records`) need
  `workflow.evidence.get` as well: a record can hold what a run read.

### Workflows: a change is refused when somebody changed the object since it was read

These need a workflow service of generation 6.

- An approval can stay open for hours. `cases.merge@2` takes the `last_updated_at` that the workflow read of each case
  (`expected_last_updated_at`, and `sources` instead of `source_case_numbers`), and `adapter.enable@3` and
  `adapter.disable@3` the `version` that the new read `adapter.get@1` gives (`expected_version`). That read needs the
  permission `cloudsensor.get.mtd`. When the object has
  another version by then, nothing is changed and the step fails with `case_changed`, `case_got_detections` or
  `adapter_changed`. `mail.quarantine_copies@2` fails with `message_changed` when the message that you decided on changed.
- `http.send@1` can set `If-Match` or `If-Unmodified-Since`, so a service writes only when the object still has the
  version that you read. A header value of `http.get@1` and `http.send@1` can come from the run, except in a header whose
  name looks like a credential.
- **These operations are gone. Use the later version**, then lock and build again: `adapter.enable@1`, `@2`,
  `adapter.disable@1`, `@2`, `cases.merge@1`, `cases.note@1`, `cases.note_receipt@1`, `cases.receipt@1`,
  `cases.update@1`, `event.around@1`, `mail.message@1`, `mail.quarantine@1`, `mail.quarantine_copies@1`,
  `sensor.get@1` and `sensor.list@1`.
- The review of a release (`http_calls`) names the headers that the run fills (`filled_headers`), and shows an
  international host name in its own letters as well (`host_readable`, `token_host_readable`).

### Workflows: who stopped a workflow, and what waits or is lost

These need the next workflow service. With an older one the new numbers and sentences are missing.

- `workflow fleet stop-status --stop-id ID` says where a stop holds or was lifted, and who made and lifted it, when and
  why. In the SDK: `fleet_stop_status` and `fleet_stop_status_pages`. Who and why are known until 90 days after the lift.
  `status get`, `status list` and `fleet status` name the child workflow when the stop is about that (`via_child`).
- A region starts only so many runs a minute. `workflow health get` and `health list` say how many starts waited for that
  in the last hour and how many were dropped, and how many steps waited because the service was slow to send their request.
  `run get` and `run list` say when a run that was accepted for later begins.
- A start or another change that is refused with `CAPACITY_BUSY` did nothing. The hint says to send it again with the same
  idempotency key.
- `workflow health get` and `health list` print a warning for each channel of the `monitor` that can deliver no message.
  `workflow monitors` says why nobody got a message, how the wait of an alert ended (`outcome`), when it was raised, and
  whether the list lacks an alert.
- `workflow run get` says which failures the flow handled, with the status of the answer that caused the first.
- `workflow fleet attention` says since when a run waits (`waiting_since_ms`), where it said when the run began, and
  for what the runs wait (`waiting_for`): an approval, an answer of a person or another signal. `run get` and
  `run list --state needs_person` have `waiting_since_ms` as well.
- `workflow run approval` names the headers whose value the run fills (`filled_headers`).
- `workflow evidence search` says why a run has no recording: the policy records nothing, or the recording is past its
  retention.

### Workflows: more Python in a flow, and refusals that say why

These need a workflow service of generation 5.

- **Lock and build your projects again** (`workflow lock`, `workflow build`) before you test or publish them with this
  version: the compiler and the catalog of operations are new. A `workflow-tool` that you installed from files is
  refused: run `workflow tool install` with the files of the new one first. Packages that run already keep running.
- In a flow, `and` and `or` join any number of conditions and stop at the first one that decides, as in Python.
  `x is None`, `x is not None`, `x in ["a", "b"]`, `x not in [...]` and `rows[0]` work. A branch can assign a name from
  before the `if` again, and both sides of an `if` can return.
- `and`, `or` and `not` take only true and false. A text, a number, an object or a list written there is refused when
  you check, and `True` is no longer equal to 1.
- `cases.note@2`, `mail.quarantine@2`, `adapter.disable@3` and `adapter.enable@3` name why they refused:
  the reason of the step is for example `case_not_found`, `message_changed` or `access_denied`, also in `except Failed`.
  `cases.note@2` does not write to a merged case: it fails with `case_merged` and names the case that is left. `mail.quarantine@2` also
  needs `mailsec.get` on the key of the workflow, and `cases.note@2` the extension grant `ext-cases/add_case_note`.
- A mistake in `workflow.toml` is shown at its line, with what to write instead.
- **`workflow test` can fail where it passed before**, because it now does what a live run does. An `operation_key`
  belongs to the organization (of `http.send@1`: to the workflow), so the same key for the same operation through
  another connection name is an `operation_conflict`. An action that a person denied stays denied through another
  connection name of a LimaCharlie service and with another version of what was read. Two connection names of an outside
  service stay two in a test.
- A test refuses what the sandbox refuses: an activity that opens a file to write fails with `PermissionError`, also in
  `/tmp`. Fakes, fixtures and tests can still write files.
- `Fault("failed", "unknown", response={"status": 500})` in a fake of `http.get@1` is an error of the service. When the
  last try ends with a 408, 429 or 5xx the step is `failed`, and `failure.status` is that status. Without an answer it is
  `timed_out`, as before.

### Workflows: easier to read

- `workflow get` and `get` of `workflow policy`, `connection`, `library` and `table` show the whole record in a
  terminal, with every item of a list, such as the `approvers`. Before, a list was only a number of items. `--output
  json` is as it was.
- `workflow run list --find` says that the search has not read all runs yet when a page is not the last. Before, it said
  "There is more", also when no other run matched.

### Workflows: look at, stop and change many organizations

These need a workflow service of generation 4. An organization in an older region is `unknown` with `NOT_SUPPORTED`: it
may have workflows, and nobody read or stopped them. The commands then exit 3 (a list) or 4 (a stop). With `NOT_OPEN`
Workflows is not open in its region, which is no failure.

- `workflow fleet attention` lists the runs that failed, wait for a person or have an unclear outcome, in every
  organization that you can read, each with its subject or host.
- `workflow fleet attention --ends-first` lists the wait that ends first at the top, and `--by-workflow` one row for each
  workflow that failed in an organization, with the number of failed runs. They need a service that knows them: a region
  that does not is named, with exit status 3. In the SDK: `order` and `by_workflow` of `fleet_attention`.
- `workflow fleet stop` stops a workflow, one version of it or everything in many organizations, and `workflow fleet
  lift` ends that stop. They show first what would happen, ask, report each organization, and can be repeated.
- A stop, a cancel and a revocation take nothing back: hosts that a workflow isolated stay isolated until someone
  reconnects them. `fleet stop` lists what stays behind before it asks and with its result, the isolated hosts first.
  `workflow fleet stop-changes` lists it for an earlier stop, also as CSV with `--output csv`. `run cancel` and `policy revoke` say it too.
- `workflow fleet stop --yes` sends the stop at once, without a preview. Without `--yes`, a preview that fails or is slow
  does not block the stop: the command says so and asks. Numbers that miss an organization say "at least", also at 0, and
  how many were not counted. More than 1,000 organizations are sent and read in parts.
- `workflow run changes` marks the hosts that a run left isolated (`host_isolated`), and `--hosts-isolated` lists only
  these. `run get` names them for a run that was cancelled or cut short. `workflow test` names the steps in your tests
  whose host stays isolated.
- A policy with a setting that could never have an effect is refused before it is sent, and by `workflow validate`, with
  what it needs: reminders, an escalation or an approval channel without approvals, reminder times that do not rise,
  approvers of an escalation without `approvers`, an entry of `approvers` twice in other letters, AI agents without
  `limits.ai_tokens`, and `ai_max_budget_usd` and `ai_max_steps`. One that is stored already can still be read.
- `workflow fleet set-secret` writes a new value of a Secret in many organizations, from a file or stdin.
- `workflow fleet save-policies` saves the policy of a workflow and of those that start it again, to accept a changed
  record.
- `workflow fleet status` lists an organization where Workflows is not open as `unknown` with `NOT_OPEN`. Before, it was
  missing. It exits 3 when an organization is `unknown` for another reason, because nobody read it. Before, it exited 0.
- `workflow fleet status --health` adds the last run and the open alerts. In a terminal the command now shows a table,
  and it says who stopped a workflow and why. `--oids FILE` reads the organizations from a file.
- In the SDK: `fleet_attention`, `fleet_attention_pages`, `fleet_stop`, `fleet_lift`, `fleet_stop_changes`,
  `fleet_stop_changes_pages`, `group_orgs`, `for_org`, `secret_etag`, `set_secret`, `policies_above` and
  `save_policy_again` of `Workflows`, and `health` of `fleet_activations`.
- `workflow run changes` names the run that made a change before (`made_by_run_id`) in its table, and says when nobody
  knows whether the run made a change that is there (`maker_unknown`).
- Where counting stopped early, `fleet attention` and `fleet stop-changes` say "at least" at every number, also at 0.
- `fleet attention`, `fleet status` and `fleet stop-changes` say how many organizations they leave out because you lack
  the permission, and that nothing was asked when you lack it everywhere. They exit 4 then. For the list of every
  organization, which names none, `fleet attention` and `fleet status` exit 4 only when nothing was asked. The first
  page has `asked`, `not_allowed` (at most 1,000) and `not_allowed_count` (all of them), also in the SDK. An older
  service cannot tell, and the first two commands say so.

### Workflows: decide what waits after the service was restored from a backup

Most writes of a run from before a restore wait for a decision, because they may have been done already in the time that
the backup does not have. `doc/cli/workflows.md` says which ones do not wait, and what an empty list does not say. An
organization in a region that cannot tell yet is `unknown` with `NOT_SUPPORTED`.

- `workflow held list` lists the actions that wait, in your organization or in many. The hosts that stay isolated
  meanwhile come first, in a table of their own.
- `workflow held send` lets them go out and `workflow held drop` ends their steps, for one action with `--run-id` or for
  many with `--workflow` or `--everything`. They show first what they would do and ask. An action that is sent may happen
  a second time. After a drop the command names the hosts that stay isolated, with the command that reconnects each. For
  more than 50 hosts it needs `--reconnect-file`, a new file that is written before anything is dropped. It drops nothing
  when it cannot name every host that would stay isolated.
- A drop is final for every held action that it covered: a later `held send --everything` does not bring it back. With the
  next workflow service, `held send` says how many stay dropped, in the preview and after the decision (`already_dropped`).
  With an older one it says nothing about them.
- With the next workflow service, a second event `workflow_restored` says what the restore means for what you had
  forbidden, and names what is forbidden once more (`still_forbidden`). See "After a restore" in `doc/cli/workflows.md`.
- `run get`, `run approval`, `run jobs` and `run changes` say what a restore left open.
- In the SDK: `held_action`, `decide_held_action`, `fleet_held_actions`, `fleet_held_actions_pages` and
  `fleet_decide_held`.

### Workflows: one release for many organizations, and settings that do nothing

- `workflow render --org-values DIR --org-out 'orgs/{oid}/workflow-NAME.yaml'` renders one shared policy and one file for
  each organization with values of its own, all from the same package. The file of an organization has only what differs.
  Before, a policy was copied for such an organization, and it stayed on the old release without an error.
- `workflow render --check` writes nothing and fails when a file is not what the command would write, or when an
  organization has a policy on another package. Use it in CI.
- `workflow fleet status --workflow W --expect PACKAGE_SHA256` marks the organizations on another package (`behind`) and
  exits 4 when there is one. `sync push` says when the draft and the policy of a workflow name different packages.
- When the service writes a policy and something in it has no effect, for example a channel that does not exist, it says
  so. `workflow policy set`, `policy update`, `hive set`, `hive validate` and `sync push` print each warning to stderr,
  and `fleet save-policies` has it in `detail`. The exit status stays 0. In the SDK the receipt of a policy has
  `warnings`, and `Configs.push` fills the list that you give it as `warnings`, also when it fails after a write.
  `SyncFailedError` has them in `warnings` too.
- `workflow validate` and `render` refuse a name in `monitor.questions` that the workflow never waits for, and warn about
  settings that do nothing: messages without a channel, a reminder or an escalation after the end of the approval, more
  votes than there are approvers, and a run limit that is shorter than a wait. `--strict` makes warnings errors.
- `workflow validate` and local runs refuse a `cases.create@1` request that Cases refuses: an unknown `severity`, and a
  `detection` without its `detect_id`.
- `workflow fleet stop`, `lift` and `stop-changes` take `--all-orgs`, for every organization that you can access. When the
  list of them cannot be read to its end, nothing is changed.
- `workflow fleet stop` prints the command that reconnects each host that stays isolated, and `--reconnect-file` writes
  all of them to a file, also from `fleet stop-changes`. Nothing is reconnected for you.
- A list that was begun more than 50 minutes ago cannot go on from its cursor. The commands say to read it again from the
  start. `run events` says who answered a question ("answered by").
- With a login or a user API key the `workflow fleet` commands need no `limacharlie --oid` and no default organization.
  Without credentials, or without an organization where one is needed, each command says which of the two is missing.
- `workflow lock` accepts a project without a test case yet. `workflow schema TYPE` prints only what the type needs.
- In the SDK: `accessible_orgs` of `Workflows`, `count_kinds` of `fleet_attention`, and
  `limacharlie.sdk.configs.workflow_package_notes`.

### Workflows: ask an AI, say what a run is about and why an approval is asked

These need a workflow service of generation 4. Run `limacharlie workflow lock` in a project before you use them.

- `w.ask` in a flow sends one question to an AI agent record of the organization, and gets an answer in the form of a
  schema of the project. `[asks]` in `workflow.toml` declares it. The profile names the record in `agents`, and the
  policy allows it in `ai_agents` and `limits.ai_tokens`. `policy draft`, `validate` and `stubs` know them.
- `[about]` in `workflow.toml` gives each run a subject, and its sensor, detection and case.
- `w.approval` takes `reason`, the author's words with places for values, and `facts`, the values.
- In a workflow test, `fakes.asks` answers the questions. `run.subject`, `run.about`, `run.changes` and
  `approval_reason` of a step are what people see of the run. `cause` of `Project.run` is the event that started it.
- New operations: `mail.message@3`, `mail.copies@1`, `mail.copies_action@1`, `mail.quarantine_copies@2`,
  `event.around@2`, `cases.list@1`, `cases.find_by_entity@1`, `cases.add_entity@1`, `cases.merge@2`, `notify.fleet@1`,
  and version 2 of `cases.receipt` and `cases.note_receipt`.
- `mail.quarantine_copies@2` needs `decided_on`, the message whose verdict you read and its `updated_at` then. A run
  ends with `decision_outdated` when the list of copies has another version of it: nobody is asked, nothing is sent.
- `changed` in the answers of `cases.merge@2` and `cases.add_entity@1` is missing when nobody knows who made the change.
  Read it with `result.get("changed", default)`. In a test, `Fakes().ok("cases.merge@2", changed=None)` leaves it out.
- `cases.find_by_entity@1` gives the case that is left when a case was merged, once, with the numbers of the merged ones
  in `merged_from`. `merged: true` marks a merged case that no other case is left of.
- A project can include `.md` and `.txt` files, such as the instructions of a question. They were refused before.
- `workflow run events` lists each question that a run asked, with its agent, model and tokens (`ask` of an event), and
  `run jobs` the last one of a step.

### Workflows: find a run by its subject, and see what it changed

These need a workflow service of generation 4. An older region says that it does not support them yet.

- `workflow run list --find TEXT` finds runs by their subject or a word of it, or by a whole host name, sensor ID, key,
  detection ID, case number, rule or person. `--find-in` looks in one of them only. In the SDK they are `find` and
  `find_in` of `Workflows.list_runs`. A run says what it is `about`: its `subject`, sensor, detection and case.
  Without `workflow.approve`, a search for a host or a case does not look at what the runs changed. The answer then has
  `changes_not_searched`, and the command says it.
- `workflow run changes --run-id ID` (SDK `Workflows.list_run_changes`) lists what a run and its child runs changed, what
  nobody knows about, and what will be undone. It needs `workflow.run.get`, and `workflow.approve` to see the targets.
  The service stops counting at a high number (`at_least` of `counts`). The command then says "at least", and never that
  nothing happened, and `run get` says that hosts may stay isolated.
- `workflow run approval` shows why the workflow asks (`reason`) and who may decide (`deciders`).
- `workflow policy update NAME --approver EMAIL` says who may decide the approvals of a workflow, and
  `--monitor-approval-channel` sends their messages to another channel. `approvers` is a live control: a rollback keeps
  the current list.
- In a terminal `workflow run list` and `run events` now show a table of the runs and of the events. They only said how
  many there are.
- The SDK takes the AI questions (`asks`, `agents`), reminders and escalation, and stops of a later service.
- `list_monitors` says in `message` what became of the last message about a workflow: `waiting`, `sent`, `not_sent` or
  `unconfirmed`. `run_id` is the run to open, which can be a child run and so of another workflow, and `step_id` the
  step in it. An alert without `run_id` is about no run, or about several. In a terminal `workflow monitors` shows a
  table. Health events have the step (`at`), the action (`effect_id`), what is still to be undone
  (`obligation_id`) and the run at the top (`top_run_id`).
- The event `workflow_rebuild_required` tells an organization once which of its workflows stop at `rebuild_by_ms` unless
  you build and release them again (`workflows` and `count`), and again 14 and 3 days before.
- `workflow test` counted an attempt that a case ends with a fault as started code, also when a build starts nothing for
  it. A suite close to the limit could fail for that reason.

### Workflows: child runs, the longest wait first, and why something is blocked, disabled or closed

- `workflow run list --parent-run-id ID` lists the runs that one run started. `--order wait_oldest` and `--order
  wait_newest` sort the runs that wait for a person by when their wait began, and set `--state needs_person`. In the SDK
  they are `parent_run_id` and `order` of `Workflows.list_runs`. New optional fields: `waiting_since_ms` of a run, and
  `incomplete` and `not_kept` of the list. With `--all`, `not_kept` is the sum of all pages.
- `run graph` has how many runs a step started (`child_runs`), and `incomplete` when the oldest history of the run is no
  longer kept.
- A blocked release names the record that changed in `stale_reference`, and a disabled policy says in
  `disabled_because` and `expired_at_ms` whether somebody turned it off or it expired. Both are in `status get`,
  `status list` and `fleet status`; `release get` has `stale_reference`.
- A job has `ended_ms`. For a request to another service whose outcome is not known, `address` is the path and query that
  went out, and `run jobs` shows it below the table. It needs `workflow.approve`.
- When an approval no longer waits, `run approval` says why: `APPROVAL_DECIDED`, `APPROVAL_EXPIRED`,
  `RUN_CANCELLED` or `RUN_ENDED`. A refusal without a reason can also be a missing permission, and the hint says so.
  `HISTORY_GONE` means that the list of child runs is no longer available.

### Workflows: every value of an approval

- `workflow run approval` and `Workflows.get_approval` show the approval of an outside request, a change of sensor tags,
  or a case update with tags. They failed with `unavailable` before, because such an action has lists and objects.
  `reads preview` and `reads sample` (`preview_read`, `draft_read`) show them too.
- In a terminal, these commands print the values below the table, whole. The table only said how many there are.

### Workflows: what a run waits for

- `workflow run list --waits-for approval` lists only the runs that wait for a person's approval. `signal` and
  `outcome` (of an action that nobody knows) work the same, and the option can be repeated. `--wait-counts` adds how
  many runs wait for each kind. Both set `--state needs_person`. A run has its kinds in `waits_for`, also in
  `run get`. In the SDK they are `waits_for` and `wait_counts` of `Workflows.list_runs`.
- `blocking_child` of the health numbers names the child workflow that keeps the release from running.
- With `--all`, a list keeps the fields that its first page has beside the items, such as the counts.
- When a region's service is older than a field of the request, the error says `this region does not support
  waits_for yet`, with the name of the field.

### Workflows: go on after a failed step

These need a workflow service of generation 3. Run `limacharlie workflow lock` in a project
before you use them.

- `except Failed as failure:` in a `try:` around one awaited step catches a step that failed
  after its retries. The handler goes on another way, or tells somebody and ends the run as
  failed with `raise`. It never catches an outcome that is not known, a denial or a cancel.
- In a workflow test, `run.handled("open_ticket")` is what the handler got, and the suite
  assertion `handled` checks its reason. `workflow test` names the handlers that nothing ran.
- `workflow run list --handled-failures` lists the runs that ended without failing after a
  handler took over. New optional fields: `handled_failures` of a run and of a step in the
  graph, `failure` of an event, and `handled_failures_last_hour`, `handled_failures_last_day`
  and `failure_alert_configured` of the health numbers.
- When nobody knows whether an action happened, the answer of a person now moves the run.
  `workflow run reconcile --outcome not_applied` fails the step, and its `except Failed` takes
  over. `--outcome applied` goes on, with the fields that the flow reads in `--answer-file` (or
  `answer` in `Workflows.reconcile_run`). `answer_fields` of the job lists them, and `workflow run
  jobs` shows them. `--answer` takes the JSON itself, and `--note` adds a note. The command reads the job, its
  revision and the action from the run (SDK `Workflows.unsettled_action`): `--step` chooses one of several. `finding` of a job and an event, and `findings` of a run,
  say who found what. The permissions are the same as before.
- In a workflow test, `Applied({...})` as the fake of an effect is an action that a person says was
  applied, and `Fault("failed", "not_applied")` one that was not. A fake can also fail with the
  reasons `send_window_passed`, `destination_busy`, `gateway_refused` and `request_refused`.
- A workflow test now ends an activity as a real run does in four more cases. A `ctx.read` that fails with
  `gateway_refused` or `request_refused` ends the step with that reason, and is not tried again. An activity that
  raises `MemoryError` fails with `oom`, and is not tried again. Code that catches everything (`except:`) can no
  longer go on after a failed `ctx.read`. A fake of an activity can fail with these two reasons too.
- `trigger["late_ms"]` is how many milliseconds later than its rule asked, or than the time of its
  schedule, the run began, and 0 when it was on time. In a workflow test,
  `trigger={"kind": "dr", "late_ms": 600000}` sets it, also with the kind `schedule`.
- The policy control `monitor.approvals: true` sends a message to `monitor.channel` when a run
  starts to wait for a person's approval.
- `workflow init` writes `deployment/grants.json`, a start for the policy that also says which
  feedback channel hears about a failed run and a waiting approval. `workflow render` refuses
  its placeholders.
- `w.effect(..., projection=["/json/id", "/status"])` for `http.send@1` gives the flow only these members
  of the answer, and `capture_fields` can name them.
- `await w.poll("step", "alias", args={...}, until=lambda answer: answer["json"]["state"] == "done", every_s=30,
  timeout_s=1800)` asks a declared read again until its answer is ready. `except NoAnswer` takes over when
  the time passes, with the reason `not_ready`, or `unknown` when nothing answered. In a workflow test the
  fake of the read answers each check, and `fakes.now_ms` is its time. `workflow run jobs` shows when a waiting step asks
  again.
- New reason `NEWER_ENGINE` (`unavailable`, retryable): a newer engine than the one that the region runs now wrote
  the state of the run. Nothing was done.
- A 429 to an `http.send@1` no longer fails the step at once: the service waits and sends the same
  request again until the step's `timeout_s`. `resend` of the job, which `workflow run jobs` shows, says when.
- After a refusal with a reason, a handler may send the same intent again under its `operation_key`.
- The schema of an activity's inputs may have open objects (`"additionalProperties": true`) below its top
  level, such as for what a service said when it refused.
- `workflow run list --state failed_any --top-level` lists the runs that the failure counts of the health
  numbers count, with `--failed-from-ms` and `--failed-until-ms` for the time of the failure. A run with an action whose
  outcome nobody knows has not failed: `--state needs_person` lists it.
- `workflow run list --state needs_person` lists the top-level runs that wait for a person now: for an approval, a
  signal or the outcome of an action, also in a child run. `--all` follows every page of `run list` and `run
  obligations`, and without it a line on stderr says when there is more.
- `workflow policy update NAME` (SDK `Workflows.update_controls`) changes live controls of a policy and nothing else,
  such as `--monitor-approvals --monitor-channel soc`, `--max-start-delay 30m`, `--paused` or `--unset max-active`.
- `Fakes.ok("cases.create@1", case_number=7)` answers an effect in a workflow test as the platform does when it
  worked, for every effect, so nobody writes a receipt by hand. A fake that the platform could not give is refused
  with the field that is wrong and what is expected there. `later.tables = fakes.tables` shares the records of one
  run with the next, and any other value is refused.
- `workflow schema OPERATION` describes every public operation offline: input, output, permissions, the extension that
  the policy must grant, limits, and why it can fail. `workflow catalog` works without an account, and `--offline`
  always gives the packaged catalog.
- `workflow policy draft` writes the smallest policy that a project needs. `workflow validate` takes `--profile-file`
  and `--policy-file` and refuses a config that does not fit its schema and a grant that the package lacks.
  `workflow render` says the same as warnings in `diagnostics`. Both compare the `inputs` of the D&R rules in the
  project, and in `--rules PATH`, with the input schema.
- `workflow lock`, `validate`, `build` and `test` check the cron expression, the time zone and the inputs of a
  `[schedule]` as the service does. `lock` and `validate` print the next three starts.
- `workflow test --wheels-dir DIR` gives the folder with the wheels also to `project(".")` in the tests.
  A `pylock.toml` that the service does not take is refused with what to write instead.
- `workflow graph` connects each step to the next one.
- The note of `workflow test` about `except Failed` handlers that nothing ran counts the runs of every
  `project(".")` in the tests. A JSON suite that is not valid is one failed test, and the project's own tests still run.
- `late_ms` of a run says how much later than its rule or its schedule asked it began, because the service was
  away. The policy control `max_start_delay_seconds` says how late a run may still begin.
- New optional fields: `ends_as` of a run that is being cancelled or waits for a person, which says the end it will
  have, `branch`, `failure` and `message` of a step in a build report, `due_ms` of a
  step in the graph that sleeps, `rebuild_required` and `rebuild_by_ms` of an activation, and `lift`
  and `blocking_child` of a release in the review list. `child_workflow`, `approval_expires_at_ms` and `voted` (whether
  you voted already) of a job, which `run jobs` shows, `child_workflows` of a step in the graph, and `workflow`,
  `operation`, `target_label` and `target_sensor` of an obligation. `added` marks a step that the compiler added,
  when `added_known` of the source map is true.

### Workflows: answers from outside, calls to other services, and flows that go on without an answer

These need a workflow service of generation 3. Run `limacharlie workflow lock` in a project
before you use the new steps.

- A flow can catch a denied approval (`except Denied:`) and a missing answer
  (`except NoAnswer:`) in a `try:` around one awaited step, and go on. A branch side
  and a handler may `return`, and a name that both sides of a branch assign has its value
  after the `if`.
- New steps: `w.sleep(step, seconds=...)`; `w.reference(step, kind, value)`, which binds
  an outside name such as a ticket number to the run; and `w.claim(step, key=...)`, with which
  runs that belong together hand their input to one of them.
- New operations: `http.get@1` and `http.send@1` call another service through a
  `workflow_connection` whose host is in the policy's `http_hosts`, `adapter.restart@1`,
  `cases.update@2` and `notify.person@2`, which sends a text of your own. `mail.message@2`
  answers `found: false` for an email that is not there, where `mail.message@1` fails the step.
- `workflow run answer` (SDK `Workflows.answer`) answers a waiting run by the name that
  it bound with `w.reference`. A service without a LimaCharlie key sends a signed
  request: `answer_headers` and `Workflows.answer_webhook` in the SDK.
- `workflow run signal` without `--step` or `--job-id` gives the value to the run's
  next wait for the name. A signal or answer that comes before the step waits is kept, at most 8
  for a run. The receipt then has `kept: true`, and the command says so on stderr.
- `cloud-adapter lease` and `cloud-adapter restart` (SDK `Hive.get_lease` and
  `Hive.restart`) show who runs a cloud adapter, and restart it without disabling it.
- `feedback channel add --allow-workflow-text` and the new `feedback channel update` say
  whether a channel accepts messages whose text the author of a workflow wrote
  (`notify.person@2`).
- In a workflow test: `fakes.references`, `fakes.claims`, and
  `Fault("failed", "http_refused", response={...})` for what a service answered. A signal
  that comes before its step waits is kept, as in a real run. An activity's
  `ctx.read` of `http.get@1` may ask only the `paths` that `workflow.toml` declares.
- A number past 9007199254740991 in the arguments of `ctx.read` fails the step with
  `number_too_large`, as in a real run: send a large ID as text.
- A read can select a whole object or list in its `projection`. The members named for a
  secret, such as `auth_token`, are left out of it, in tests too.
- New optional fields, absent when they are not known: `lift` (what brings a blocked
  release back) in the status and release commands; `call` (the request to an outside service),
  `decided_by`, `denied_at` and `reference_kinds` of jobs and events; `http_calls` and
  `can_deny` of a review target; `fields_withheld` of an approval; `withheld` of a
  release history page.
- `run approval`, `run get` and `run list` say on which sensor an action waits for approval: the
  sensor's ID and its host name, or "host name unknown" (`target_sensor`). An approval of a child
  run has the `run_id` with which to decide it, and `more_approvals` says that a run may wait for more.
- A review target lists for each outside call also its fixed `headers`, its `query` and the
  `token_host`, or in `code_chooses` what the code of an activity chooses.
- `sensor.list@2` returns pages that hold only sensors that match, and says with `truncated`
  that more match than it can page. Human output shows the warnings of a build that passed.
- A value of `params` of an HTTP call may not have `/` or `\` in it. Write a fixed slash as `%2F` in
  the path.
- `workflow test` counts the activities that the whole JSON suite starts. More than the 64
  that a regional build may start fail the run, and more than half give a warning.
- `workflow init` that fails leaves no empty parent folders behind, and names a
  template of the service that has no `workflow.toml`.

### New permissions: cloud adapter lease and restart, answers to a run

- `cloud-adapter lease` needs `cloudsensor.get.mtd`. `cloud-adapter restart` needs
  `cloudsensor.get.mtd` and `cloudsensor.set.mtd`.
- `workflow run answer` needs `workflow.run.get` and `workflow.exec`, like
  `workflow run signal`.
- No existing command needs a new permission.

### Workflows: templates of the service, real child workflows in local tests, and answers of a later service

- `workflow template list` and `workflow init --template` have all the templates
  of the service, not only the two that are built in. This needs an organization
  and `workflow.get`. Without credentials, and with `template list --offline`,
  you get the built-in ones as before. With credentials that lack `workflow.get`,
  `template list` now fails: use `--offline`.
- `workflow test --child DIR`, and `project(..., children=[DIR])` in pytest, run
  the real child workflow for a `w.subflow` that no fake answers. The child must
  build the package that the parent's lock pins.
- An answer with a value that this version does not know in a fixed list, such as
  a new alert or trigger kind, is no longer refused: the value is passed on as
  text. A release's policy and bindings are still refused, and so is every
  unknown value in what you send.
- `workflow init` removes the folder it made when the template does not fit this
  version. Before, a half-made project was left.
- An error with a code that this version does not know keeps the service's
  sentence, reason and field.
- New operations for flows: sensors (`sensor.get@2`, `sensor.list@2`,
  `sensor.count@1`, `sensor.isolate@1`, `sensor.rejoin@1`, `sensor.tag@1`), cases
  (`cases.get@1`, `cases.update@2`, `cases.notes@1`, `cases.note@2`,
  `cases.note_receipt@2`, `cases.link@1`), `detection.get@1`, `event.around@2`,
  `search.query@1`, `lookup.get@1`, `ioc.prevalence@1`, `notify.person@1` and
  `adapter.list@1`. `operations.md` of the authoring skill lists all operations with
  their fields, the permissions of the key and the reasons for which they refuse.
  A result can have longer names and tags than a flow may write: the service limits
  what it stores in characters, and an input has a limit in bytes.
- In a workflow test, `Fault("failed", code)` takes the codes with which the
  operation refuses (`refusals` in the catalog), and an optional field that a
  read does not return is absent for the flow and for `ctx.read`, as in a real run.
- In a workflow test, a `ctx.read` that is refused with such a code or with
  `conflict` ends its step with that code, without a retry. So does `read_limit`,
  when `ctx.read` gives one step more than 256 KiB. A `cases.notes@1` request with
  `note_id` and a page is refused, as in a real run.
- `w.run_id` and `w.org` name the run in what a flow writes, so no step may have the
  ID `run`. A test has fixed ones (`run.run_id`). A JSON suite case may name them in
  `run`, and `run.to_case` does so when the flow reads them.
- In a workflow test, `Fault("failed", "case_merged", merged_into=9)` names the case
  into which the case of a refused effect was merged. A failed map item then has it.
- `project(...).run()` in a test no longer needs a JSON suite that fits the flow: it
  builds with the run's own case. `workflow test`, `build` and `publish` still need one.
  In the SDK: `WorkflowProject.build(suite=...)`.
- A JSON suite case can have a `table_change`: something else than the run changes or
  deletes a record at a given time.
- A policy with `cases.create@1` needs the extension grant `ext-cases/create_case`.
  The service now refuses one without it (`GRANT_EXCEEDED`), and the start of a run
  under it. Before, the step failed.
- `policy preview-revocation --selector table --value GUID` shows which releases use a
  `workflow_table` record.
- New optional fields, absent when they are not known or not visible to the caller:
  - a readable name next to the ID of a user: `author_label`, `reviewer_label`,
    `started_by_label` and `actor_label`. It is for display only, and API keys have
    none.
  - runs: `parent_run_id`, `started_by` and `rule`. Replays: `waiting_since_ms`,
    `reason` and `waited_ms`, for one that waits for a free sandbox. Approvals:
    `approvers`.
  - build reports: how many cases `passed`, `failed` and were `not_decided`, and the
    `expected_state` of a case. `workflow graph`: the `description` of a step, which
    is the first docstring line of its function.
  - review targets: `constant_tags` and `dynamic_tags`, the sensor tags that the
    workflow writes. `fleet status`: `rebuild_required` and `rebuild_by_ms`.
  - schedules: `cron` and `timezone`. A revocation preview: `released_ms` and
    `revision`.
  - a map item that is refused with `case_merged`: `merged_into`.
- `run io --step-id` refuses an answer about another step, and values that do not
  name their step. An answer that only says why there are no values may leave the
  step out.

### Emergency stop script

- `scripts/org_emergency_stop.py` puts the Windows, macOS and Linux sensors of many
  organizations to sleep, and later restores their versions and tags. It is a
  standalone script in the repository, not a CLI command and not in the package. It
  is a dry run by default, and needs a typed confirmation to act. It needs
  `org.get`, `module.update`, `sensor.list` and `sensor.tag`. See
  `doc/emergency-stop.md`.

### Workflows: why a replay differs, where your code failed, and health of the last day

- `run replay` and `replays get`: for a `different` replay, `divergence` says how
  the recorded run and the new version each ended the first step that differs,
  with the values that `capture_fields` select. `missing` names what an
  `incomplete` replay lacks.
- `run jobs`: `failure` has the `exception_type` and your own lines that led to
  it (`frames`), and `next_check_ms` says when the service next looks up an
  unknown outcome.
- `run list` has `--from-ms` and `--until-ms`. `run io` has `--step-id`, for
  another step of the same job, and returns the `path` of the job. The reason
  `not_evaluated` means that the step has no value there.
- `health get` and `health list` have the numbers of the last day, `triggers`
  (what can start the workflow now) and `rebuild_required`, with `rebuild_by_ms`
  when the workflow still runs until that time. `health get` has `recent_runs`;
  `health list` has it with `--recent-runs N`.
- New reason `ENGINE_OLDER_THAN_PACKAGE` (`unavailable`, retryable): the region
  runs an older engine than the one that built the package, for example after a
  rollback. Nothing has to be rebuilt; the same request works again later.
- New reason `CHILD_PACKAGE_MISSING` (`denied`, field `children.<alias>`): your
  organization, or a target of the build, does not have the package that the lock
  pins for a child. Publish the child there first.
- `release get` has `reviews`, `submitted_ms` and `connections`. The release
  history has `reviewer` and `review`. A starter has `title`, `category` and `uses`.
- The new fields are optional and need no new permission. An absent one is not
  known or not visible to the caller.

### Workflow tests: late signals, and config names that no profile can hold

- In a workflow test, a faked signal that comes after the deadline of a wait no
  longer disappears with that wait. It answers the next wait for the same name,
  as in a real run.
- `Project.run` refuses a `config` that no profile can hold: a field with the name
  of a policy setting, for example `targets` or `mode`, a null, or a value that
  looks like a credential. Before, tests passed and the first save of the workflow
  record failed. Both errors name a field that has to be renamed.
- `workflow lock` refuses a parent whose `workflow.test-children.json` is missing,
  not listed in `include`, not JSON, or does not match `[children]`, and names the
  file and the content that it needs. Before, only the regional build refused it, with `invalid_package`.

### Workflows: `run signal` finds the waiting step

- `run signal` needs only `--run-id`, `--name` and `--value-file`. `--step` or
  `--job-id` chooses one of several waiting steps: the command then reads the job,
  the step and the revision from the run. Before it sends the signal it prints them on
  stderr with a new idempotency key: with `--file` and that line, the same command
  repeats the exact request. When that step does not wait it says so and sends nothing.
- SDK: `Workflows.waiting_signal(run_id)` returns those three fields for
  `signal_run`.
- Fixed: `run signal` refused its own `--name` option, so it worked only with `--file`.

### Workflows: later services keep working, and lists say why

- An answer with a field that this version does not know is accepted, and the
  JSON output and the SDK show that field as it was sent, without a check.
  Earlier versions refuse the whole answer with `invalid_response`, so
  upgrade: the fields below are the first that they refuse. Everything else is
  checked as before (required fields, types, limits, repeated keys). A release
  whose policy or bindings have an unknown field is still refused, because a
  person approves them. Requests, stored records and project files stay strict.
- A field that this version does not know never decides anything:
  not the exit status, the end of a `--wait` or whether pages agree. A request
  that has one is refused, so if you copy part of an answer into a request (for
  example the `at` of a job), copy only the fields that you know.
- A reason code that this version does not know no longer refuses the whole
  answer. The same goes for the codes that say why a replay is incomplete.
- A refusal names the fields that this version does not know in
  `unknown_fields` (SDK `WorkflowsError.unknown_fields`), never their values.
- `fleet status` (SDK `fleet_activations`) has `profile`, `profile_sha256`,
  `policy_sha256` and `blocking_child`. `policy_sha256` is equal for two orgs
  whose policies grant the same. It is for comparison only: a difference never
  means that a write is needed.
- `run approval` has `failed_inputs`: the steps that ended without a value, and
  whether the action uses them. `inputs_checked` says that the service looked.
- `run jobs` has `failure` (one sentence, the file and line, the number of
  items) and `blocking_child`.
- `run get` and `run list` have `started_ms`, `ended_ms`, `failed_step` and
  `attempts`. For a caller with `workflow.approve`, `run list` also has
  `pending_approvals`.
- `review list` has `grant_changes`: how many grants a release adds and removes
  against the release used last.
- `health list` has `alert_details` and, for a caller with
  `workflow_policy.get`, `monitor_configured`. A starter of `authoring catalog`
  has its `purpose` and `prerequisites`.
- All of these are optional and need no new permission. An absent one is not
  known or not visible to the caller; it never means zero or no.

### JSON and YAML output escape every terminal control character

- `--output json`, `--output jsonl` and `search run --expand` print the
  characters U+007F to U+009F as `\u` escapes. Some terminals act on them, so
  text that somebody else wrote, such as an email subject or a command line,
  could change what the screen shows. The output parses to the same data as
  before.
- `--output yaml` escapes U+0085, the only one that it printed raw. A text that
  holds it now also parses back to the same text.
- `--output yaml` keeps a no-break space at the very end of the output.

### Workflows: the toolchain installs itself

- The first `workflow` command that needs the compiler and simulator downloads
  the toolchain of this version of limacharlie, checks it against the SHA-256
  in the package before anything runs, installs it and says so in one line.
  Before, every author had to find three files and a digest.
- The compiler still needs a CPython 3.13 on the machine, which is now found:
  this Python, `PATH`, then the usual places. The CLI itself can run on another
  version. `workflow tool install --python PATH` chooses one.
- `workflow tool install` without files installs ahead of time. With `--binary`,
  `--manifest`, `--sha256` and `--python` it works as before, without network.
  `LC_NO_TOOLCHAIN_DOWNLOAD=1` turns every download off.
- A Python in a directory that only your own group can write is accepted when
  the system lists no other user in that group, as is one of the group `admin`
  on macOS. That is how uv, Homebrew and python.org install it on many machines.
- No toolchain is published for this version yet: a command that needs one says
  that it must be installed from its files.
- A project or a package of another toolchain version is refused with the
  command to run.
- `workflow tool install` also refreshes an installation whose Python is a
  launcher that now starts another version.

### Workflows: find the step that failed

- `workflow run jobs --state failed` (SDK `list_jobs(state=...)`) returns only
  the jobs in one state, looked for in the whole run. `--all` follows every
  page.
- A job has the run ID of the child run its step started, `child_run_id`, and a
  `GraphNode` has up to 5 of them, `child_run_ids`. The tables of `run jobs` and
  `run graph` have one row per step, and list the child runs in full below.
  `run graph` also lists there how often each step failed and took its error
  route, which a narrow table would cut.
- `run jobs`, `run events` and `run graph` say on stderr when there is another
  page. Before, a failed step on the second page was easy to miss.
- When a later page fails, `run jobs --all` and `fleet status --all` name the
  `--cursor` to resume from on stderr too.

### Workflows: see what a revocation stops, and list revocations and replays

- `workflow policy preview-revocation` (SDK `preview_revocation`) shows which
  releases and unfinished runs a revocation would stop, also through a pinned
  child workflow, and the `generation` to send with it. It changes nothing. With
  `--selector connection` it shows what uses a `workflow_connection` record, and
  there is no `generation`: no revocation names a connection.
- `workflow policy revocations` (SDK `list_revocations`) lists the revocations in
  force with who revoked, when and why. Both need `workflow.revoke`, as
  `policy revoke` does.
- `policy revoke` and `policy clear` (SDK `revoke` and
  `clear_revocation`) refuse a reason over 256 bytes before sending it. The
  service has always refused one.
- `workflow replays list` (SDK `list_replays`) lists the replays that the same
  user or API key created, newest first, while `replays get` would show them. It
  needs `workflow.get` and `workflow.evidence.get`, as `replays get` does.
- `health get` and `health list` return `counted_since_ms`: the start of the time
  that the numbers of the last hour cover, now the previous full clock hour and
  the current one. An install from master before this change refuses a reply that
  has it with `invalid_response`, so upgrade.

### Workflows: a lost answer no longer ends a wait

- `workflow publish`, and `--wait` of `builds get`, `builds compile` and
  `package test`, ask again when a poll gets no answer, a 408, a 429 or a 5xx,
  with backoff until the wait is over. Before, one lost answer ended the command with
  `unavailable` although the build went on. A poll takes at most 15 seconds.
- When the wait ends first, the output has the `build_id` and a `reason`,
  `wait_timeout` or `unavailable`, and stderr has the command to go on with. The
  exit status is 4, as for a timeout before. A refusal that ends the wait, such as
  `denied`, has the `build_id` and a `hint` on what to do.
- When the service that issues tokens does not answer, a workflow command says
  `unavailable` and exits 1. Before, it said `unauthorized` and exited 2.
- Every SDK call and command: a request for a token ends when the service is silent
  for 60 seconds. Before, it had no timeout and could hang.
- `run replay` of a run that was not recorded says that only a run with `capture`
  in its policy can be replayed.

### Workflows: tests say whether a step ran

- `run.ran("step_id")` in the testing package is true when the step ran, so a
  test can check that a branch was not taken. `run.step` still raises
  `KeyError` for a step that did not run, and says so when the flow has no step
  of that ID. A step that had started when the run ended counts as run, so an
  effect that was sent is not missed.
- An activity that raises in a suite case fails its step, in `workflow test` as in
  the regional build. A `ctx.read` can have a failed `read` observation.
- `ctx.log` in a local test refuses what fails the activity in production: another
  level, a message over 16 KiB, a list or dict as a value, or a field named for a
  secret. So do more than 65 `ctx.read` and `ctx.log` calls in one attempt, more
  than 16 `ctx.read` calls, and a key `object_id` in an activity's input or output.
- `Fault("failed")` of an effect has the code `not_sent`. An effect whose outcome
  is unknown is `Fault("unknown")`, and `Fault("timed_out")` now also ends as
  `needs_resolution`.
- The skill describes what `w.map` returns and its limits, how to write a suite
  case by hand, and other things that AI-written projects got wrong.

### Workflows: publishing needs no upload settings

- `workflow publish` no longer needs `WORKFLOWS_UPLOAD_ORIGIN` and
  `WORKFLOWS_UPLOAD_BUCKET`. The API answers with signed URLs, and only
  `https://storage.googleapis.com` is accepted. Before, every upload was refused
  when the variables were not set.
- When they are set, the variables narrow what is accepted:
  `WORKFLOWS_UPLOAD_BUCKET` allows only that bucket. `WORKFLOWS_UPLOAD_ORIGIN`
  can no longer name another host. `WORKFLOWS_LOCAL_UPLOAD_ORIGIN`, for a local
  stack, works as before.
- `hive set` and the other Hive commands say that the expiry of a refused record
  is in the past. They showed the raw code `INVALID_EXPIRY_TIME`.
- `workflow schema` and `limacharlie.workflow.models` follow the current
  contract: `Error` has a `message`, and `WorkflowConnection`,
  `WorkflowLibrary`, `SuiteReference`, `RecordAction` and `RecordMetadata` are
  new.

### Workflows: local tests with schemas outside `schemas/`

- `workflow test` and the pytest plugin take an activity's schemas from any
  path of the project, as the compiler does. A schema outside `schemas/` used to
  end the test with a `KeyError`.
- A record that is refused because its expiry is in the past says so. The
  message was the bare code `INVALID_EXPIRY_TIME`.

### Workflows: every refusal says why

- A refused start, signal, decision, review, revocation, run control or read
  shows its reason, the field or limit it is about and one sentence, for
  example `max_starts_per_hour is reached: the policy allows 100 runs an
  hour`. `WorkflowsError` has it in `reason_code`, `field` and `message`, and
  the `workflow` commands print the same keys. Before, most refusals had only
  `error_code`. The service may send reasons that this version does not list.
- Without a permission that a request needs, `message` names it, for example
  `the caller needs the permission workflow.exec`. A caller that may start a
  workflow but not read its policy is told which permission shows the reason.

### Workflows: a refused record says which field is wrong

- When the service refuses a `workflow`, `workflow_policy`,
  `workflow_connection`, `workflow_table` or `workflow_library` record, the
  CLI now shows the field and what is allowed there, for example
  `queue.ttl_seconds must be a whole number from 300 to 604800`. This covers
  `hive set`, `hive validate`, the `workflow` commands and `sync push`. The
  text holds no value of the record. An older service may repeat one: the
  `workflow` commands and `WorkflowsError` drop such a text, while `hive` and
  `sync push` show the answer as it came, as before.
- `WorkflowsError` has a `message` with that text (`None` otherwise).
  `str(error)` has it after the code, followed by a suggestion that fits the
  code. The JSON errors of the `workflow` commands have
  it under `message`; `error` stays the code.
- Documents that the SDK checks before it sends them (`workflow policy set`,
  `workflow render`, `save_policy`) are refused with the same sentences:
  `queue.ttl_seconds must be a whole number from 300 to 604800` replaces
  `invalid Policy/queue/ttl_seconds`.

### Workflows wave 2 (experimental, breaking)

- Keyed starts: `start_run(key=, delay_seconds=, start_at_ms=, flush=)` and
  `workflow run start NAME --key K --delay 15m --flush`. The receipt's
  `outcome` is `started`, `queued` or `pending`. Flows drain the key's queue
  with `w.collect`. `workflow queue list NAME` shows the backlog.
- Webhook signature v2. `webhook_headers(..., key=, delay_seconds=, flush=)`
  and `workflow webhook sign --key --delay --flush` sign
  `v2.<ts>.<oid>.<len(workflow)>:<workflow>.<len(id)>:<id>.<len(key)>:<key>.<delay>.<flush>.<body>` (`len` is the UTF-8 byte length; an absent key is `0:`, delay `0` when
  absent, flush `1` or `0`; `webhook_signed_bytes` returns the text). Version 1
  signatures are no longer produced.
- Tables: `change_records` (an atomic batch of `put`, `merge`, `incr` and
  `delete` ops with `if_etag` or `if_absent`) replaces `change_record`, and
  `workflow records change` takes the batch. New `workflow records
  put|merge|incr|delete|get|list`. Flows gain `w.table_get`, `w.table_read`,
  `w.table_write` and `w.flags`, and the reserved name `trigger`.
- Activity retries can opt into re-running on exceptions:
  `retry={"max_attempts": N, "backoff_s": B, "on": ["lost", "exception"]}`.
- Rollback and fleet: `workflow history NAME`, `workflow rollback NAME
  --back N | --to SHA` (one conditional policy write; prints the activation
  status), `workflow fleet status`, and the SDK's `release_history`,
  `rollback_policy`, `rollback_policy_document` and `fleet_activations`.
  `Workflows.list_reviews` is the review queue.
- Local dev loop: `workflow test` runs the project's pytest tests with the
  new `limacharlie.workflow.testing` plugin and every JSON suite case.
  Activities run in-process; reads, effects, tables, signals and keyed events
  are faked in memory. JSON suites are now version 3; version 2 suites are refused. `workflow test
  --package FILE` keeps testing a bundle's embedded suite.
- `workflow graph --format mermaid|json` renders a compiled plan offline.
  Compile errors print as `file:line:col: error[code]: message` with the
  source line, a caret and a hint in human output.
- `workflow skill install` installs a Claude skill for Workflows, versioned
  with this SDK.
- `workflow test` drives the tool's callback host. Reads and effects are
  checked against the operation's result model and projected as in
  production, `Fault` accepts only what the step can report, and
  `fakes.table_faults` maps a step ID to a `Fault`.
- `workflow usage --by source` replaces `--by-file`. It reads every page and
  returns all the source organizations; `--limit` and `--cursor` read one page.
  In the SDK, `usage_by_source` reads every page and `run_usage` takes `cursor`
  and `limit` (100 when it is not set).
- `workflow fleet status --all` and the SDK's `fleet_pages` ask again when a
  site does not answer, then list the org as `unknown` and go on. If a later
  page fails, `--all` prints what it has with the `error_code`, the
  `reason_code` and the cursor to resume from, and exits 4; `fleet_pages` raises
  after the last page, whose cursor resumes the walk. With a user API key or a login they cover every org of the user; a
  client given a `jwt` uses only that one, and the call fails as `unauthorized`
  when it expires, unless the client has an `on_refresh_auth`.
- `workflow test` applies the rules of the regional build and the service: the
  trigger fields, the table rules (keys, columns, TTL, timestamps, 32 ops over
  4 tables), activity input and output models, and the result size. A table
  read of a missing record returns `value: {}`, as in production. A record key
  follows the rule of a run key (any text without control characters, up to 256 bytes), a string value is any text, and a column whose name says
  that it holds a secret (`password`, `api_key`, `session_id`...) is refused.
- `workflow test` can fake a child workflow (`w.subflow`): set
  `fakes.children[alias]`, or give a suite case an observation of kind
  `subflow`. A suite case that calls a child without a fake is reported as "not
  decided locally" instead of failing with `missing_evidence`. The command
  still exits 4.
- A test's `trigger` and a suite case take `rule` for a start of kind `dr`.
- A flow module and its functions may start with a docstring. Refusals of the
  compiler and of the package and suite checks name the place and say what to
  write instead. The compiler pin moves: run `workflow lock` again with the
  matching `workflow-tool`.
- A value passed whole to an activity (`w.activity(id, alias, item)`) may lack an
  optional field of the input schema: the field stays absent in `inputs`.
  It used to fail the run with `invalid_input`. The fix is in the compiler, so
  run `workflow lock` again and build the package again.
- A run that ends because a value is missing or does not fit its schema says
  which one: `detail` in `workflow run events` and `run jobs`, and `run.detail` and the
  failure message in `workflow test`. It names places of the plan and of
  schemas, not values.
- A `GraphNode` tells how many of its steps wait for a sandbox (`queued`).
- `workflow replay` accepts the evidence exports of the service; it used to
  refuse them. For an incomplete export it names the steps whose value is left
  out (the first 20), with the reason. When a run used activities, which the local tool cannot
  run, the result lists those steps and points to `workflow run replay`.
- The SDK accepts an approval, a run inspection or a read sample of up to 1 MiB, plus
  4 KiB for its envelope (was 128 KiB). The text of the first two may contain `[redacted]`, escapes, and a marker where a long value was cut.
- `workflow rollback` reports a policy that was written although its status
  could not be read, and names the chosen release when the write fails.
  `workflow records` prints the idempotency key before it sends the change.
- A refused write of a Workflows Hive record keeps the service's reason and
  field. An unclassified HTTP 400 to a write without a version is now
  `outcome_unknown`, because the record may have been stored.
- A YAML error in a sync config file names the file, line and column, and a
  duplicate key is refused by name. No value of the file is printed.
- Request values are bounded as the service bounds them: signal and callback
  values 64 KiB, keyed start inputs 16 KiB. A webhook key that starts or ends
  with a space or tab is refused.
- New hosted reads: `workflow health get|list`, `workflow package plan`,
  `workflow run graph` and `workflow run io`.

### New permissions: Workflows wave 2

- `workflow queue list`, `workflow health get|list` and `workflow run graph`
  need `workflow.run.get`.
- `workflow run io` needs `workflow.run.get` and `workflow.evidence.get`.
- `workflow package plan` needs `workflow.get`.
- `workflow history`, `workflow fleet status` and `workflow records get|list`
  need `workflow_policy.get` (fleet: in each org listed).
- `workflow rollback` and `workflow records put|merge|incr|delete|change` need
  `workflow_policy.get` and `workflow_policy.set`.

### Workflows deployment and permissions (experimental)

- Publish a locked project with `workflow publish` or `Workflows.publish`.
  This requires `workflow.get` and `workflow.set`, plus `workflow.set` in
  each same-region `--target`. Explicit targets are the full recipient list.
  Publication waits for verification and grant delivery by default. Use
  `--wait 0` for the build receipt. Package transfer permissions are retired.
- Use `workflow package-sha256`, `workflow profile-sha256` and `workflow render`
  offline. Replace v2 records with v3. The two opt-in sync flags remain
  independent. Writing an enabled `workflow_policy` activates the release.
  Preparation, policy pinning, release reconciliation and package transfers
  have been removed. Authored tests run during regional verification.
- `workflow status get|list` requires `workflow_policy.get`. Review is optional.
  `get_review_target` and `add_review` now need only `workflow.approve`.
  A different user or API key can use `workflow review target|approve|deny|revoke`.
- A push the Infrastructure extension refused records of raises
  `SyncFailedError`, a subclass of the `ApiError` it raised before, with the
  same status, body and exit code (1). Its message is the extension's text,
  which names each refused record as `hive/key op: CODE (field): message`
  (up to 20), and `errors` holds those records as `SyncError` strings,
  parsed on a best-effort basis: a line that does not parse is kept as a
  plain string. Other failed requests raise as before.
- A sync answer that carries an `error` is a failure for every sync, not
  only Workflows ones: it raises `SyncFailedError` with the reason and, for
  a push, the refused records (`errors`), held-back records (`skipped`) and
  operations applied before the stop (`ops`) the answer lists. For
  Workflows hives this replaces the `ValidationError` raised before
  (`SyncFailedError` is still one), and `sync push` exits with 1, not 4.
- In the errors `Configs.push` returns, a record naming a hive or key is a
  `SyncError`, `hive=… key=… operation=… code=… : <message>`, with
  `error_code`, `reason_code`, `field`, `message` and `details`. Operations
  marked with an error code and records listed in `skipped` are returned as
  errors too, so `sync push` exits non-zero for them. Sync refuses
  redirects. A push that gets a 503 or 504 is not replayed, since it may
  have committed; a 429 is still retried when the client retries rate limits.
- Policy limits must be canonical positive values: integers from 1 (not
  `true` or `1.0`) and decimal strings without a leading zero (`"1"`, not
  `"01"` or `"0"`). The bundled contract schema holds every limit to 1 and
  up, as Hive does, and its zero-limit policy vector now uses valid limits.
- `workflow publish --explain`: without `--target`, only this organization
  receives the package; with any `--target`, list this organization too if
  it needs it.
- `Workflows.publish` sends the upload its idempotency key and the compile
  request `sha256("compile/" + key)`, as the Go SDK does, so a publication
  resumed from either SDK reuses the same build.

### Changed (breaking): sync files with duplicate keys are refused

- `sync push` and `Configs.push_from_file` refuse a configuration file in
  which a mapping repeats a key, anywhere in the file, with
  `Invalid sync configuration or ambiguous YAML keys`. YAML loaders used to
  keep the last value silently, so a file with a repeated hive or record name
  pushed only one of them. Remove or rename the repeated key.

### Workflows review inbox

- `Workflows.list_releases` and `workflow review list` list the
  organization's releases in one review state: `awaiting_review` (default),
  `approved`, `denied` or `revoked`. You can narrow the list to one workflow
  with `workflow`. Items come newest frozen first and carry the revision
  that `add_review` expects, the author, the reviewer, the review-gate
  blockers and `can_review`. Requires `workflow.get` and
  `workflow_policy.get`. A page whose items do not match the requested state
  is refused as `invalid_response`.

### Workflows reservation recovery

- Jobs can report a held sensor quota or ticket pair reservation. A signed-in
  operator can use `reconcile_run` with `outcome="release_reservation"` and
  a reference to verified evidence. Only future separately approved changes
  can proceed. The original action stays unresolved.

### Workflows tool install takes a local Python

- `workflow tool install` now needs `--python` with the absolute path of a
  trusted local CPython 3.13, and `Toolchain.install` takes it as a fourth
  argument. The distributor's platform manifest is now the canonical JSON
  object `{platform, version, sha256, pins}`, the same for every machine of
  a platform, with no interpreter path or digest. `--sha256` still pins the
  manifest bytes. The SDK records the interpreter's resolved path, digest and
  version in its private receipt and rechecks them before use. It also checks
  the resolved executable and parent directory permissions on every use.
  Shared libraries and Python modules are outside the executable digest.
- Earlier experimental manifests and receipts are refused. Run
  `workflow tool install` again with a new manifest and `--python`.
- `workflow tool verify` reports the distributor's `manifest_sha256`,
  executable, platform, compiler and catalog digests separately from the
  local `python` values.

### Workflows quota, mail, Okta and Jira actions

- Read `quota.sensor_plan@1`, `mail.message@1`, `mail.action@1`,
  `okta.user@1` and `jira.inspect@1`, and propose `quota.sensor_raise@1`,
  `mail.quarantine@1`, `okta.suspend@1` and `jira.sync@1`. Each of the four
  effects needs an approval. `w.intent` returns a `Reviewed[...]` value for
  them, and type checkers reject `w.effect` on it without `approval=`. The
  compiler refuses the same plan.
- Use the read's own values in the request, a stable event ID as both
  `event_id` and `operation_key`, and the documented target: `sensor_quota`,
  the message ID, the Okta user ID or the Jira issue ID. An uncertain send
  stays unresolved. Nothing retries, rolls back or undoes it automatically.
- New permissions for the organization identity: the quota plan needs
  `sensor.list` and the raise adds `billing.ctrl`; mail reads need
  `mailsec.get` and the quarantine adds `mailsec.act`. Okta and Jira use a
  shared `workflow_connection` record (`okta@1` API key, `jira@1` basic
  auth on an `atlassian.net` host) granted in the policy, not inline
  credentials.
- Rebuild experimental locks against the matching catalog and engine.

### Workflows host identity lookup

- Use `entity.resolve@1` with a hostname or sensor ID and an organization
  identity with `cloudsec.get`. A ready index and a single strong match
  are required to return a host ID. The observation timestamp records the
  lookup time. Keep the event time separately for backfills.
- Rebuild experimental locks against the matching catalog and engine.

### Workflows adapter actions

- Author independent `adapter.disable@1` and `adapter.enable@1` intents with
  `AdapterInput` and a separate operation key for each deliberate change. The
  target must match the adapter name. Users compose delays and approvals;
  cancellation does not turn an adapter back on. Results describe configuration,
  not adapter health or ownership of a future restore.
- These actions need `cloudsensor.get.mtd` and `cloudsensor.set.mtd` on the
  bound organization, alongside the normal workflow policy grants. Use a
  matching engine and gateway release; an uncertain write must not be retried
  automatically. Existing incompatible experimental package locks must be rebuilt.

### Workflows projects (experimental)

- Read complete hosted starters with `workflow authoring catalog`, submit
  source-only uploads with `workflow builds compile`, and inspect paginated
  hosted test reports and frozen release details. Compilation returns a build
  receipt and never changes a candidate or policy. Report and detail reads
  require both `workflow.get` and `workflow_policy.get`.
- Direct candidate saves, policy writes and their deletes now require the observed
  Hive `write_version` alongside the etag. Creation requires an explicitly
  empty version. The returned commit receipt is the ownership evidence;
  a later equal-content read cannot replace a lost receipt. Other Workflows
  resources keep their existing conditional-write behavior.
- Re-author experimental workflows as typed Python projects. The previous
  inline source, story, organization-targeting and private action interfaces
  have been removed. Use the [Workflows guide](doc/cli/workflows.md) for
  the pinned offline tool, locked packages and version 2 test suites.
- Only a JWT rejection allows a Workflows request to be resent after refresh.
  Workflow hives remain opt-in for sync, including when using `--all` or
  `--all-available`. Workflows requests require direct network access.

### New permissions for Workflows

- Evidence access is split across `workflow.evidence.get`,
  `workflow.evidence.replay`, `workflow.evidence.export` and
  `workflow.evidence.del`. Emergency revocation uses `workflow.revoke`.
- `workflow release current --workflow NAME` and SDK `get_current_release`
  read the matching release, live policy and etag with `workflow_policy.get`.
- Hosted `workflow package test` and SDK `test_package` require
  `workflow_policy.get` in addition to `workflow.get` and `workflow.set`.
  They test the supplied configuration and pinned child releases. Offline
  project tests do not need account permissions.
- Existing authoring, policy, execution, approval, cancellation and run-read
  permissions remain separate. Secret references require the applicable
  `secret.get` grants. The SDK never grants permissions automatically.
  See the [operation table](doc/cli/workflows.md#hosted-operations) for
  the complete set required by each request.

## 5.23.0

- Network Control is generally available in every region. The `network-control`
  help and documentation no longer call it a preview. Sensors enforce it on
  Windows, macOS and Linux from endpoint agent 5.6.0 (on Windows, with kernel
  driver 5.6.0 as well).
- `mitigation propose --in-scope` (SDK: `Mitigation.propose(in_scope=True)`)
  proposes every host that the extension's `scope` selects. It is for an
  organization that is not subscribed to Vulnerability Reporting, where there
  is no exposure data to choose hosts from.
- The `task send` help no longer says that a task waits for an offline sensor:
  it fails. Use `task reliable-send` for a sensor that may be offline.

## 5.22.0

- Fleet plans reject missing or malformed targeted actions before inspecting
  an organization. Standalone verification is a read with no approval.
  Verifying isolation uses the same target and follows the
  approved isolation step directly.

### Multi-organization Workflows (experimental)

Where the service announces the `multi_org` capability, a workflow in one
organization can act in other organizations of the same region that granted
it. Existing single-organization workflows, policies and sync jobs are
unchanged.

- New `workflow fleet list|get|set|import-group|delete|enable|disable`
  (`WorkflowFleets`, hive `workflow_fleet`, in the controller): named, explicit
  OID lists. `import-group` writes a one-time snapshot of an Organization
  Group's members; the group itself grants nothing, and replacing a fleet needs
  its `--etag`.
- New `workflow delegation list|get|set|delete|enable|disable` (hive
  `workflow_delegation`, written in each target with that organization's own
  credentials): which source organization's workflows may act there, with
  which local identity, exact actions and digest-pinned target workflows.
  `delegation disable` is the target's emergency stop.
- `workflow policy set --fleet FLEET=ROLE,...` and `build_policy(fleets=...)`
  add the policy's `fleets` grant.
- `workflow fleet lint` checks a source's organization-targeted,
  `remote_workflow` and `for_each_org` steps locally; `workflow fleet plan`
  shows a run's exact targets, role, digest, concurrency, failure stop and
  maximum units against the monthly cap, and with `--inspect-targets` each
  target's grant (unknown where it cannot be read). A run over a monthly cap
  is an `over_budget` issue and exits 4. A target that fails to read for any
  reason is `unknown` on its own, with a fixed reason, and the plan goes on.
  Malformed organization blocks, pins and inputs are reported, not crashed on.
- `workflow fleet import-group --dry-run` always compares with the current
  fleet, so `removed` is real without `--etag`, and prints the current `etag`.
  Without `--etag`, importing over an existing fleet is refused before any
  write.
- `workflow fleet lint` checks targeted children at any depth of `foreach`,
  `parallel` and `subflow` nesting.
- `--debug-full` hides request and response bodies of the `workflow_fleet` and
  `workflow_delegation` hives, as for the other Workflows hives.
- `workflow fleet status RUN` reads `organization_scope`, `organization_runs`
  and `delegated_from`; `workflow fleet retry RUN` prints the explicit OID
  subset (and inputs) of a new run for tenants that did not finish, and never
  includes one whose outcome is `unknown`.

### New permissions: `workflow_fleet` and `workflow_delegation` hives

- `sync pull --hive-workflow-fleet` and `--hive-workflow-delegation` read the
  new hives with `workflow_policy.get`; `sync push` writes them with
  `workflow_policy.set` (a delegation's `identity` also needs `secret.get` on
  that secret) and deletes with `workflow_policy.del`. A delegation with
  `remote_workflows` also needs, in the target, `workflow_policy.get` on each
  named workflow's enabled policy and `secret.get` on its identity and every
  secret it references, including shared connections' secrets. Read access to
  referenced connections, tables, AI agents and fleets is also required. This is checked
  when the grant is created, widened, re-enabled or has its expiry extended,
  so `sync push --hive-workflow-delegation` and `delegation enable` need them
  too. Neither hive is part of
  `--all` or `--all-available`, so existing backup jobs are not affected.
- `workflow fleet import-group` also reads the Organization Group, as
  `group get` does.

## 5.21.0

### Removed: the experimental Investigation Engine

`limacharlie investigate` never worked against the production API.

- Removed the `limacharlie investigate` command group, the
  `investigation_engine` discovery profile and the `investigation-engine` help
  topic.
- Removed the `limacharlie.sdk.investigation` module (`Investigation`,
  `InvestigationError`).
- `sync pull` and `sync push` no longer accept `--investigation-policy`,
  `--investigation-pack` or `--investigation-plan`, and `--all` and
  `Configs.ALL_HIVES` no longer include those three hives.
- `hive set`, `hive validate`, `hive import` and `sync push` no longer have a
  special YAML 1.2 boolean rule; it applied only to those hives.

Not affected: the `investigation` hive, cases, the `live_investigation` and
`investigation_management` discovery profiles, and the `investigation.*`
permissions.

## 5.20.0

### Application Control observations and Network Control (preview)

- `app-control status` (`AppControl.get_status`) reports whether sensors send
  the Application Control events that observations, alerts and policy replies
  depend on, and what to do when they do not.
- `app-control observations list|get|hosts|summary|set-status|allow`,
  `app-control readiness` and `app-control signers` wrap the extension's
  observation requests (new SDK module `limacharlie.sdk.app_control`).
  `set-status` triages by id or by filter (`--all-matching`) and continues
  until done; `allow` writes allow rules for observed applications, with a
  `--dry-run` plan that the apply (`--plan-digest` and `--confirm`, both
  required) must match.
- The `app-control policy set` and `rule set` help now covers Linux,
  `on_enable`, `notify_users`, `show_tray_icon` and installer rules.
- New `network-control policy|rule` groups manage the Network Control hives
  (`network_control_policy`, `network_control_rule`). Network Control is a
  preview: where it is not enabled the hives answer `UNKNOWN_HIVE`. It is not
  part of `sync`.
- Application Control and Network Control commands moved from the
  `platform_admin` discovery profile to a new `app_control` profile.
- No new permission: the observation reads need `app_control.get`,
  `set-status` and `allow` need `app_control.set`, all with `ext.request`;
  Network Control reuses `app_control.get` / `app_control.set`.

### Deception fleet board

- `deception fleet` (`Deception.fleet_summary`) reads the cross-tenant
  Deception board: one row per organization you can access, with board-mode
  sorting and filters (`--sort`, `--status`, `--only`, `--site`, `--query`,
  `--issue`, `--include-no-deception`; any filter without `--sort` sorts by
  `hits24h`) and an org `--group`. It fails rather than print an unfiltered
  board when a datacenter can't sort or filter it. It needs `ext.request` on
  each organization listed (organizations without it are left out).

### Mitigation records and catalog install

- `mitigation record list|get|set|delete|enable|disable|tag` manage the
  `mitigation` hive, and `mitigation record activate|deactivate`
  (`Mitigation.set_record_status`) change only a record's status,
  conditionally on its etag. As in the console, a disabled record is not
  activated.
- `mitigation catalog-install --id <id>` (`Mitigation.install_catalog_record`)
  installs a catalog record as a draft, or updates one, the way the console
  does; an edited record needs `--replace-edited`. Each `--id` gets its own
  result, and a refused one makes the command exit 1.
- No new permission: these use the `mitigation` hive's own permissions
  (`mitigation.get`; `mitigation.draft`, `mitigation.activate`, or
  `mitigation.set` with `sensor.task`).

### CLI fixes

- `limacharlie --help` and the getting-started guide named a
  `limacharlie discover` command that does not exist; the command is
  `limacharlie help discover`.
- `mitigation catalog-install` with several `--id` now reports a result for
  each id when one of them is refused for any LimaCharlie error (such as a
  missing permission), not only a validation or API error, so the ids already
  written are never hidden.

## 5.19.0

### Workflows command help and run states

- `workflow run list --step` now explains how to find a visited step in
  finished runs and child workflows. Shared record commands describe their
  operations in help. The CLI guide includes a D&R rule example.
- The SDK includes `blocked` in `TERMINAL_RUN_STATES` so clients can
  stop polling after a policy refusal. The known capability names now
  include the full catalog, including optional historical simulation.

### Workflows: monthly run usage and caps (experimental)

- `workflow usage` (`Workflows.get_run_usage`, `list_run_usage`) shows a UTC
  month's run usage per organization and workflow (started, credited, units,
  counts by trigger) with the cap in force, its version, and a local
  assessment: runs available, an 80% `alert`, `reached`, `stopped` or
  `unlimited`, and a labelled estimate for the current month. Counts only, no
  prices.
- `workflow budget set` (`Workflows.set_run_budget`) sets the organization's
  or one workflow's monthly cap (-1 unlimited, 0 stop new starts, up to
  1,000,000,000), fenced by the cap's version and sent once.
- `workflow budget plan|apply|verify|report`
  (`limacharlie.sdk.workflow_budgets`) manage declared caps across many
  organizations from an allocation file: explicit organization ids, optional
  per-organization credentials, finite shares that must fit an optional fleet
  total, a plan that lists every write with the version it read, an apply that
  sends exactly those writes once each and reports conflicts, and a verify and
  a usage report with totals and partial results.
- With a fleet total, apply now determines reductions from live limits
  and checks unchanged members for drift. `budget plan --out -` emits one
  JSON document.
- A start refused because a cap is reached now reads
  `run_budget_exceeded: No run was started: a monthly run cap is reached ...`
  with a suggestion to check `workflow usage` and not to repeat it
  (`error_code` `run_budget_exceeded`, HTTP 409, for `run start`,
  `Workflows.start_run` and `send_webhook`). `CAPABILITIES` adds
  `run_budgets`.

### New permissions: Workflows run caps

- `workflow usage` and `workflow budget report|verify|plan` need
  `workflow.run.get`. `workflow budget set` and `workflow budget apply` need
  `workflow.run.get`, `workflow_policy.get` and `workflow_policy.set`. For the
  fleet commands, the credentials need them in every organization the
  allocation file names.

### Workflows: governance, sharing and private integrations

- `build_policy` / `workflow policy set` take the new optional policy fields:
  `inspect_seconds` + `inspect_fields`, `shared_connections`,
  `require_review`, `require_tests`, `owner`, `max_active`,
  `max_starts_per_hour`, `paused`, `monitor`, `tables`, the AI grants
  (`ai_agents`, `ai_max_budget_usd`, `ai_max_steps`) and `private_actions`.
- New `Workflows` methods and commands: `inspect_run` / `run inspect`,
  `preview_read` / `preview`, `search_records`, `iter_records`,
  `change_record` / `records search|put|delete`, `reconcile_run` /
  `run reconcile`, `list_monitors` / `monitors`, and the shared records
  `workflow connection list|get|set|delete`, `workflow library ...` and
  `workflow table ...` (hives `workflow_connection`, `workflow_library`,
  `workflow_table`).
- `workflow launch inputs|suggest` (`launch_inputs`, `suggest_launch_bindings`,
  `source_launch`) map a selected detection, sensor, case, event or artifact
  to a source's declared inputs through its `launch` bindings, locally.
- `workflow private check|run` (`limacharlie.sdk.workflow_private`) is a
  customer-hosted runner that answers `private_action` signal steps with one
  fixed, read-only HTTPS GET per configured action to a private IP, using a
  dedicated org key that holds exactly `workflow.run.get` and `workflow.exec`.
- `workflow answer` (`Workflows.submit_answer`) answers an `ai.ask` step from
  the AI Session it started, once. It reads `LC_WF_RUN_ID`, `LC_WF_STEP` and
  `LC_WF_ANSWER_TOKEN` from the session's environment (the token has no flag)
  and sends the answer object (at most 16 KiB) to
  `POST /v1/workflows/{oid}/runs/{run_id}/answer`. Neither the token nor the
  answer is printed or logged. `CAPABILITIES` adds `requests` and
  `ai_answers`.
- `sync pull|push` take `--hive-workflow-connection`,
  `--hive-workflow-library` and `--hive-workflow-table`. `--all` and
  `--all-available` never include them.

### New permissions: Workflows governance, sharing and private integrations

- `workflow run inspect` needs `workflow.run.get`, `workflow.get`,
  `workflow_policy.get` and `workflow_policy.set`. `workflow preview` needs
  `workflow.get`, `workflow.set`, `workflow_policy.get`, `workflow_policy.set`,
  `workflow.exec` and `secret.get`. `workflow records search` needs
  `workflow.run.get`, `workflow_policy.get` and `workflow_policy.set`; `records
  put|delete` add `workflow.exec`. `workflow run reconcile` needs
  `workflow.run.get`, `workflow.exec` and `workflow.approve`. `workflow
  monitors` needs `workflow.run.get`.
- `workflow connection list|get|set|delete` and `--hive-workflow-connection`
  read with `workflow_policy.get` and write with `workflow_policy.set` (and
  access to each secret named); delete needs `workflow_policy.del`.
  `workflow table ...` and `--hive-workflow-table` take the same
  `workflow_policy.*` permissions. `workflow library ...` and
  `--hive-workflow-library` take `workflow.get`, `workflow.set` and
  `workflow.del`. `sync pull --all` and `--all-available` are unchanged.
- The private runner's key needs exactly `workflow.run.get` and
  `workflow.exec`, and nothing else.
- `workflow answer` needs `workflow.run.get`. In an AI Session that is the
  `ai_agent` record's own key: grant it `workflow.run.get` before using the
  agent in an `ai.ask` step.

### Workflows studio

- `workflow impact` now reports invalid `--since` durations as validation
  errors and counts invalid list indices as missing fields. Both accept
  ASCII digits and handle oversized numbers without a traceback.

- New `Workflows` methods and `limacharlie workflow` commands for the
  experimental Workflows studio routes: `recover_run` / `run recover`,
  `signal_run` / `run signal`, `impact`, `operations`, `list_reviews`,
  `add_review`, `decide_review` / `review ...`, `check_connection` /
  `connection check`, and `capabilities()` (the catalog's announced features).
- `workflow impact --from-detections` maps the org's recent detections (read
  with the caller's own credentials, at most 30 days, at most 1000 read and 32
  sampled) to typed sample inputs locally; the answer carries counts only.
- `workflow test` runs typed regression fixtures through simulation;
  `workflow preflight` and `workflow stages check` report drift and staged
  rollout readiness, reading only. Helpers live in
  `limacharlie.sdk.workflow_studio`.
- Recover, signal, review writes, impact and connection checks are sent once and
  never retried.

### New permissions: Workflows studio

- `workflow run recover` needs `workflow.run.get`, `workflow.exec` and
  `workflow.approve`; `workflow run signal` needs `workflow.run.get` and
  `workflow.exec`; `workflow impact` needs `workflow.set`, and with
  `--from-detections` also `insight.det.get`; `workflow operations` needs
  `workflow.run.get`; `workflow review list` needs `workflow.get`, the other
  review writes add `workflow.set`, and `review approve` / `review changes` add
  `workflow_policy.set`; `workflow connection check` needs
  `workflow_policy.get`, `workflow_policy.set` and `secret.get`;
  `workflow preflight` and `workflow stages check` need `workflow.get` and
  `workflow_policy.get`. No role grants these by default, and `sync pull --all`
  is unchanged.

### Workflows: revisions, rollback, replay, connections, triggers, webhooks (experimental)

- A workflow source record keeps up to 10 earlier exact sources in
  `revisions` (512 KiB for every source together), so the approved source
  keeps running while a new one waits for a policy writer. `save --etag`
  keeps the previous sources (deduplicated by digest, oldest dropped first,
  the approved one never dropped); `--no-revisions` keeps none and is refused
  while the policy approves one of them. `get` and `list` report the kept
  digests; new `workflow revisions`, `workflow get --revision <sha256>` and
  `workflow rollback --sha256 <sha256>`, which restores an earlier source as
  the draft and never changes the policy. SDK: `get_revision`,
  `rollback_workflow`, `save_workflow(keep_revisions=, approved_sha256=)`,
  `plan_revisions`, `source_revisions`.
- Policies take `connections` (named credentials for HTTP and connector
  steps: `host`, `secret`, `kind` `bearer`/`basic`/`api_key`/`oauth2`,
  `header` for `api_key`, `token_url` for `oauth2`; each host must be an
  `http_hosts` entry), `webhook_secret`, `allow_schedule` and
  `allow_subflow`: `policy set --connections-json|--connections-file
  --webhook-secret --allow-schedule --allow-subflow`. `policy pin` keeps
  them.
- `workflow run replay` (`Workflows.replay_run`) shows the recorded path
  on the original plan. The service does not evaluate inputs and
  nothing is sent or stored. `run list --workflow --step` filter the search.
  `run get` returns the per-step `trace` (names only, no values) where the
  service has it.
- `workflow webhook sign|send` (`webhook_headers`, `webhook_signature`,
  `send_webhook`) sign a webhook with the policy's webhook secret, read byte
  for byte from `--secret-file`. `send` posts once without a LimaCharlie
  credential; neither prints the secret or the body.
- `sync pull|push --hive-workflow --hive-workflow-policy` keep `revisions`
  and the new policy fields byte for byte.

### New permissions: Workflows revisions and replay

- `workflow save --etag` and `workflow rollback` now read the record before
  writing it, so they need `workflow.get` as well as `workflow.set`. When a
  save would drop an earlier source, it also reads the policy
  (`workflow_policy.get`) unless `--approved-sha256` is given.
- `workflow run replay` needs `workflow.run.get` and `workflow.set`.
- Binding a connection's `secret` or a `webhook_secret` in a policy needs
  access to that secret, as `identity` does.
- `workflow webhook send` uses no LimaCharlie permission: the signature is
  the only credential.

## Earlier updates through 5.18.0

### Mitigation

- New `limacharlie mitigation` command group and `Mitigation` SDK class
  (`limacharlie.sdk.mitigation`) for the `ext-mitigation` extension, which
  until now needed `extension request --impersonate` with raw JSON. Reading:
  `status`, `pipeline`, `proposals`, `catalog`, `catalog-status`, `exposure`,
  `exposure-summary`, `authoring-kit`, `validate`. Acting: `audit`, `propose`
  (`--dry-run`), `approve`, `reject`, `test-monitor`, `promote`, `remove`,
  `request-precheck`, `request-draft`, `tick`. `limacharlie help discover`
  lists them under the new `mitigation` profile.
- Commands that act on hosts take an explicit target (`--sid`, or
  `--all-exposed` / `--auto-excluded` / `--include` / `--all`). `approve`,
  `promote` and `remove` require `--confirm`, and so does a `propose` of every
  exposed or auto-excluded host unless it is a `--dry-run`. `approve` and
  `reject` take the proposal's exact `--hash` and `--digest`.

### New permissions: `mitigation` commands

- Every `mitigation` command runs with the caller's own credential and needs
  `ext.request` and `ext.conf.get`.
- `status`, `pipeline`, `proposals`, `catalog`, `catalog-status`, `exposure`,
  `exposure-summary`, `authoring-kit` and `validate` need `mitigation.get`.
- `audit` and `propose` need `mitigation.set`, `mitigation.get` and
  `sensor.get`; `tick` needs the same.
- `approve` and `promote` need `mitigation.approve` and `mitigation.get`
  (`approve` also `sensor.get` in an org whose sensors carry `acl:` tags);
  `reject` needs `mitigation.approve`.
- `test-monitor` needs `mitigation.get` and `sensor.task`.
- `remove`, `request-precheck` and `request-draft` need `mitigation.set`.

### Workflows (experimental)

- New `limacharlie workflow` command group and `Workflows` SDK class
  (`limacharlie.sdk.workflows`) for the Workflows API, which is served only in
  regions where Workflows are enabled (elsewhere every call answers that the
  feature is not enabled). Authoring: `catalog` (actions, input types, limits
  and an example), `validate`, `simulate` (a dry run against mocked step
  outputs: no action is sent, no secret is resolved, nothing is stored) and
  `import-story` (converts an exported story's JSON into a draft source; the
  draft is never saved or run). Sources: `list`, `get`, `save`, `delete`.
  Policies: `policy list|get|set|pin|delete`. Runs: `run start|list|get|
  approve|deny|cancel`.
- Sources are read and written as exact bytes, because a policy pins the
  SHA-256 of the source's exact text: `save --file` stores the file unchanged
  (final newline included), `get --source-out` writes the stored bytes back,
  and `digest` computes the digest locally. Saving a source never writes its
  policy; `policy set` and `policy pin` take the digest from `--source-file`
  (the file the policy writer reviewed) or `--sha256`. Record writes are
  create-only unless `--etag` names the revision to replace.
- `run start` requires `--idempotency-key`. Starts, decisions and
  cancellations are sent once: the SDK and CLI never retry them after a
  timeout or rate limit.

### New permissions: Workflows commands and the `workflow` / `workflow_policy` hives

- `workflow catalog`, `validate`, `simulate`, `import-story` and `save`
  need `workflow.set`; `workflow list` and `get` need `workflow.get` (and
  `workflow.get.mtd` to list); `workflow delete` needs `workflow.del`.
- `workflow policy list|get` need `workflow_policy.get` (and
  `workflow_policy.get.mtd` to list); `policy set` needs
  `workflow_policy.set`, `policy pin` `workflow_policy.get` and
  `workflow_policy.set`, `policy delete` `workflow_policy.del`. Binding an
  `identity` also needs access to that secret.
- `workflow run start` needs `workflow.exec`; `run list|get` need
  `workflow.run.get`; `run approve|deny` need `workflow.approve` and
  `workflow.run.get`; `run cancel` needs `workflow.cancel`.
- `sync pull|push` take `--hive-workflow` (reads need `workflow.get.mtd` and
  `workflow.get`; pushes `workflow.set`, `workflow.set.mtd`, and
  `workflow.del` with `--force`) and `--hive-workflow-policy` (reads need
  `workflow_policy.get.mtd` and `workflow_policy.get`; pushes
  `workflow_policy.set`, `workflow_policy.set.mtd`, and `workflow_policy.del`
  with `--force`). Neither hive is part of `--all` or `--all-available`, so
  existing `sync pull --all` jobs need no new permission.

### Fix: `user permissions set-role` failed with `missing email`

- `limacharlie user permissions set-role` and the SDK's
  `Organization.set_user_role` sent the email and role as a JSON body, which
  the API ignores for this endpoint, so every call failed with
  `API error (400): missing email`. They now send form-encoded fields, like the
  other user-permission calls.

### Cloud Security findings: `--resource-type` filter

- `limacharlie cloudsec finding list|facets|causes` and `export findings` take
  a repeatable `--resource-type`, and the SDK's `list_findings`,
  `get_finding_facets`, `list_finding_causes` and `export_findings_csv` take
  `resource_type=[...]`. Values are the type token of the finding's subject
  (`compute_instance`, `container_image`, `data_store`, `kube_cluster`,
  `kube_workload`, `identity`, `project`, `network`, `dns_zone`, `endpoint`,
  ...) plus `repository` and `none`. The vocabulary is open, so values are
  not validated client-side; the `resource_type` facet lists those present.

### `user invite` creates the account

- `limacharlie user invite` now does what the web console does. For each
  email it first creates the LimaCharlie account when the person has none
  (they get a link to set their password), then adds them to the
  organization. Before, it only added existing users: an email with no
  account failed with "user not found", so the person had to register
  first. It takes several emails (`--email a@x,b@x`, repeated, or `--file`
  with one per line) and `--role` (`Owner`, `Administrator`, `Operator`,
  `Viewer`, `Basic`). Output is a list with `outcome` (`added`,
  `already_member` or `invite_sent`), `account_created`, `sso_required`,
  `role` and a `note`. The role is not applied to someone who is already a
  member; use `user permissions set-role`. An email domain that enforces SSO
  gets no account and a sign-up email instead; the person signs in with SSO
  once, then you invite again. One failed email no longer stops the others;
  the command exits 1 and names it on stderr. A refusal (the caller may not
  add users) stops the run, so no further accounts are created.
- Creating accounts needs user credentials (`limacharlie auth login` or a
  user API key). With an organization API key the account step is refused and
  the add falls back to the sign-up email, which the `note` says. That
  fallback email needs `user.ctrl`.
- `limacharlie group member-add` creates the account the same way. Its output
  changes from the raw API response (`success`, `data`) to the outcome object
  (`email`, `outcome`, `account_created`, `sso_required`, `role`, `note`), so
  scripts that read `success` must change. Sending the fallback sign-up email
  needs user credentials that own the group.
- SDK: `Users.invite(email, role=None)` now does both steps and returns the
  per-email result (it used to return the raw API response). New
  `Users.create_account` and `Users.invite_to_group`; `Organization.add_user`
  takes `role` and `invite_missing`, and `Organization.add_group_member`
  takes `invite_missing`. `Groups.add_member` is unchanged and does not
  create accounts.

### Pricing API

- Added `limacharlie pricing show` and `limacharlie pricing estimate`, and the
  `Pricing` SDK class (`limacharlie.sdk.pricing`), for the Pricing API.
  `pricing show --public` and `pricing estimate --public` show list prices
  and send no credentials, so they work on a machine with none configured.
  Without a flag, the prices that apply to the signed-in user (a Builder
  Program tier or a custom plan) are shown, or list prices when no
  user credentials are configured. `--org` shows or estimates what the selected
  organization pays, with its discounts. `--region` picks `usa` (default),
  `europe`, `canada`, `india`, `uk` or `australia`. The table view lists
  product, unit, price, list price and free allowance; `--output json` has the
  full response. `--org` needs `org.get` and `billing.ctrl` on the
  organization; the other views need no permission.

### AI Sessions — system prompt suffix from `ai_agent` records

- `ai start-session --definition` now sends the record's
  `system_prompt_suffix` in the session profile, and takes
  `--system-prompt-suffix` to replace it (`""` clears it). The SDK's
  `start_session` takes a `system_prompt_suffix` keyword. The suffix is
  appended, unchanged, to the end of the system prompt, so fixed
  instructions kept there are identical in every session and the AI
  provider's prompt cache can reuse them. Per-run details still belong in
  `--prompt` or `--data`.

### Organization retention

- Added `limacharlie org retention` and `Organization.get_retention()` to
  read retention status. Use `--include-estimate` or `include_estimate=True`
  to request live storage usage and monthly upload estimates for the entire
  storage bucket, including artifacts. Both require `org.conf.get`.

### Legacy services removed (breaking)

The legacy service ("replicant") backends were retired. Commands that used
them now call the matching extension, or are removed.

- `task reliable-send`, `reliable-list` and `reliable-delete` now call the
  `ext-reliable-tasking` extension (`task`, `list`, `untask`).
  `--investigation-id` is sent as the extension's `context`. Subscribe with
  `limacharlie extension subscribe --name ext-reliable-tasking`.
- `sensor dump` now calls `ext-dumper` (`request_dump`, target `memory`).
  Subscribe with `limacharlie extension subscribe --name ext-dumper`.
- Removed the `job`, `spotcheck`, `exfil`, `integrity`, `logging` and `yara`
  commands. Running one prints which extension replaces it (`ext-exfil`,
  `ext-integrity`, `ext-artifact`, `ext-yara`). `sync` still manages those
  rules as code.
- SDK: removed `Organization.service_request()`,
  `Organization.get_available_services()`, `Organization.get_jobs()` and the
  `Jobs`, `Exfil`, `Integrity`, `LoggingRules` and `Yara` classes. Use
  `Extensions.request()` instead.
- No new permissions: extension requests use the permissions the extension
  already documents.

### Deception: `--observe-until` removed

- `limacharlie deception drops create` and `drops update` no longer take
  `--observe-until`, and `create_drop()` / `update_drop()` no longer take
  `observe_until`. Observe periods are removed from Deception: a drop in
  observe stays in observe until you set `--mode live`.

### Sealing help text

- `limacharlie endpoint-policy seal --ai-help` (and `unseal`) described sealing
  as locking the sensor's configuration. Sealing protects the installed sensor
  on Windows: local users, administrators included, can no longer stop,
  replace or uninstall it. The help, the `endpoint-policy` group help and the `Sensor.seal()` /
  `Sensor.unseal()` docstrings now say so, and the command reference shows the
  required `--confirm` flag.

### AI sessions: full transcript download

- `limacharlie ai session history --id <ID> --full [--output FILE]` downloads
  the complete transcript of an ended session (gzip-compressed JSON, default
  file `ai-session-<ID>.json.gz`; `--output -` writes decompressed JSON to
  stdout). A running session fails with a clear message until it ends.
- `limacharlie ai session history` prints a stderr hint pointing at `--full`
  when the server reports `truncated: true` (only the recent part returned).
- `limacharlie ai chats history` (user-owned sessions) gets the same `--full`
  and `--output` options and the same `truncated` hint.
- SDK: `AI.get_session_full_history_url(session_id)` and
  `AI.download_session_full_history(session_id, path)`. Both need the
  `ai_agent.get` permission, the same one `ai session history` already uses.

### Host Posture: unknown hosts and rule totals

- `results host` returns `found`: `false` when Host Posture has no record of
  the sensor id (the call still succeeds, with empty fields). `results rules`
  returns `total`, the number of enabled rules matching the filters whatever
  the page. Older backends return neither.

### Host Posture: unspecified benchmark, OS reasons and error counts

- `results standards` takes `--unspecified` (or `--benchmark -`) to list only
  the controls that name no benchmark. `--search` also matches a benchmark's
  short name, and each row then carries `matched_on`, `matched_rule_id` and
  `matched_rule_title`.
- `results standards` responses gain `hosts_total` (hosts scanned; 0 means
  nothing was scanned yet) and `hosts_os_pending` / `hosts_os_undetermined`
  (an exact split of `hosts_os_unknown`, top level and per benchmark).
- Host rows (`results hosts`, `host`, `standard`, `rule-hosts`) carry
  `os_reason`, why an undetermined OS could not be told; `rule-hosts` rows also
  carry `os` and `os_state`. `results standard` controls gain
  `hosts.error_any`, absent while hosts are still being re-counted. The explain
  texts define each field.

### Host Posture: benchmark catalog, OS state and clearer host counts

- New `limacharlie host-posture results benchmarks` (SDK:
  `HostPosture.list_benchmarks()`) lists every framework and benchmark the
  extension knows, used by a rule or not, so a rule's `<benchmark>:<control>`
  refs can be checked.
- `results hosts` takes `--os-state` (`unknown`, `identified`, `pending`,
  `undetermined`); SDK `query_hosts(os_state=...)`. Hosts now carry `os` and
  `os_state`.
- `results standards` responses gain `frameworks`, `hosts_os_unknown`, and per
  benchmark `short_name`, `hosts_in_scope` and `hosts`. `hosts_in_scope` of 0
  means "no hosts on this OS" only for an OS-specific benchmark.
- `results rules` gains `evaluated` (pass + fail + error, the number of hosts a
  rule assessed), `passing` and `subject_not_found`. The summary's
  `hosts_assessed` counts hosts scanned. The explain texts define each term.

### Host Posture: standards by benchmark, with drill-down

- `limacharlie host-posture results standards` now takes `--benchmark`,
  `--status` (`fail`, `error`, `pass`, `not_assessed`) and `--search` besides
  `--framework` (now `cis`, `stig`, `nist` or `pcidss`), pages with
  `--cursor`/`--limit` (at most 1000) and follows every page with `--all`.
  Controls are keyed `<framework>/<benchmark>/<control>`, host counts are exact
  distinct hosts, and the response carries a `summary` and per-benchmark
  coverage. The `--framework cce` value is gone: CCE is not a standard.
  OS-specific benchmarks count only hosts running the matching OS, and each
  benchmark reports `hosts_os_unknown`.
- Behaviour change for SDK callers: `HostPosture.query_standards()` now returns
  one page (the server default is 200 controls) with a `next_cursor`. Code that
  needs every control calls `query_all_standards()`.
- New `limacharlie host-posture results standard <key> [--host-status
  fail|error|pass]` shows one control with its rules and the hosts behind it.
  SDK: `HostPosture.query_standards()` (new filters and paging),
  `query_all_standards()` and `query_standard()`.
- `results standards --all` (and `query_all_standards()`) reports `complete` as
  true only when every page was complete, keeps `as_of` from the first page,
  and starts again from the first page once if the extension says the paging
  cursor expired ("request the first page again"); a second expiry is an error.
  The explain text now covers `as_of`, `complete_detail` and `rules_total`
  (rows list at most 25 rules; `results standard <key>` lists them all).

### Cloud Security: list an identity's grants exactly (`--source-urn`)

- `limacharlie cloudsec inventory list` and `cloudsec export inventory` take
  `--source-urn <urn>`, and `CloudSec.list_inventory()` /
  `export_inventory_csv()` take `source_urn`. With `--type HasPermission` it
  returns only the grants that identity holds. `-q` would also return grants
  that target it and grants of identities whose urn starts with the same text.
  It also works with `IsMemberOf` and `HasAppAccess`. Any other type is
  rejected with an error starting `invalid_selector:`.
- The SDK refuses an answer that does not acknowledge the selector, so a server
  that predates it can't return every row as if filtered. No new permission:
  it uses `cloudsec.get`, like the rest of the inventory.

### Add: `retention_months` org value (data retention in months)

- `retention_months` (`"12"`, `"18"`, `"24"` or `"36"`; unset means `"12"`) is
  an org value. `limacharlie org config-set --name retention_months --value 24`
  sets it, and `limacharlie sync pull|push --org-values` carries it under
  `org-value:`. Setting a value above 12 needs a paid plan and the
  `billing.ctrl` permission as well as `org.conf.set`; when the API refuses,
  `org config-set` fails with its reason and `sync push` lists it under
  `Errors:` and exits non-zero. The `org config-set` help and
  `doc/cli/platform-admin.md` document the value.

### Investigation Engine: answering an AI agent step

- New `limacharlie investigate answer (--answer JSON | --answer-file PATH)`
  answers the `ai_agent` step that started an AI session. The run, request and
  one-time answer token default from `LC_IE_RUN_ID`, `LC_IE_REQUEST_ID` and
  `LC_IE_ANSWER_TOKEN`; the token is never printed, never echoed in an error
  and kept out of `--debug` output. Refusals (invalid answer, wrong token,
  already answered, deadline passed, run no longer waiting) say what they mean.
  SDK: `Investigation.submit_agent_answer()`. `Client.request()` gains
  `redact_body` to keep a request body out of the debug output.
- `limacharlie investigate runs start` sends `parent_run` (from
  `LC_IE_RUN_ID`) when run inside such a session, so the engine asks no
  further agent for it.
- `investigate queue` documents the empty values of the engine's answer
  (`null` times and cap, a person's start with no `rule`), and `queue flush`
  no longer says it flushed starts when the engine answered `replayed: true`.

### Investigation Engine: the run queue

- New `limacharlie investigate queue` shows the org's run queue (starts waiting
  for a free slot: totals, oldest wait, counts by rule and template, the hour's
  cap counters, recent flushes), and `limacharlie investigate queue flush
  (--rule NAME | --template NAME | --all) [--note TEXT] [--yes]` cancels the
  starts that are queued and not yet running (running investigations are not
  touched; it cannot be undone; it shows the count and asks first unless
  `--yes`). SDK: `Investigation.get_queue()` and `Investigation.flush_queue()`.
  A deployment whose engine does not serve the queue yet answers "The run queue
  is not available on this deployment yet." The settings gain `limits.max_parallel_runs`
  and `limits.runs_per_hour`, which `investigate settings get` shows, and
  `runs list --state` accepts `flushed` and `capped`. They need the permissions
  the other investigation commands need (`investigation.get` and
  `insight.evt.get` to read, `investigation.set` and `insight.evt.get` to
  flush): no new permission.

### Deception

- New command group `limacharlie deception` and SDK class
  `limacharlie.sdk.deception.Deception` for the `ext-deception` extension:
  `config get/set/enable` (the `extension_config` record, compare-and-set on
  its etag; a new record is created enabled), `kinds`, `plan`, `deploy`,
  `rollout-status`, `restore-rules`, `list`, `list-hosts`, `verify`, `rotate`,
  `remove`, `coverage`, `test-fire`, `list-test-runs`, `list-test-paths`,
  `list-hits`, `list-readers`, `drops create/list/get/update/rotate/delete/
  draft-document` (`--save` writes a document or QR code to a file) and
  `uninstall` / `uninstall-status`. They need the permissions `extension
  request` and `extension config-get` / `config-set` already need
  (`ext.request`, `ext.conf.get`, `ext.conf.set`): no new permission. New
  discovery profile `deception`.

### Sync: the `investigation_pack` hive

- `sync pull` and `sync push` accept `--investigation-pack`, and `--all` and
  `--all-available` include it, so the packs of shared checks that
  Investigation Engine templates use are exported and applied with the rest of
  the organization's configuration. `Configs.ALL_HIVES` includes it, and the
  YAML 1.2 boolean rule that already applies to `investigation_policy` and
  `investigation_plan` records in config files applies to it too. The
  Infrastructure extension applies the settings record, then packs, then the
  templates that use them.

  **New permissions: `investigation_pack` hive.** The pack hive uses the
  `investigation_plan` permissions: `sync pull` needs
  `investigation_plan.get.mtd` and `investigation_plan.get`; `sync push` needs
  `investigation_plan.set` (+ `investigation_plan.set.mtd`), and removing a
  record needs `investigation_plan.del`. A key that already syncs
  `investigation_plan` needs no new permission, but Hive adds two rules for packs: an API key (as opposed to a person) can write a pack only when the enabled `investigation_policy/default` record carries the tag `allow-api-key-promotion` (setting it needs `investigation_policy.set.mtd`), and a changed pack source must carry a higher `version` than the stored one. Without the
  tag every pack write fails and the push stops there. The settings record is
  applied first, so a push that removes the tag and also changes a pack fails
  on the pack: remove the tag in a separate push after the pack changes. `sync pull --all` fails with a key
  that lacks the read permission; `--all-available` skips the hive with a
  warning. Where the Investigation Engine is not enabled the hive does not
  exist, and `sync pull` notes it as skipped.

### Breaking (experimental Investigation Engine): the template is the authority

The engine now does what a template says: there is no policy layer above it, so
the `investigate policy` commands are removed.

- Removed: `investigate policy get`, `ai`, `ai-set`, `status`, `pause` and
  `resume`. SDK: `Investigation.get_effective_policy()`, `get_ai_may_decide()`,
  `set_ai_may_decide()` and the constants `MANUAL_PAUSE_RECORD` and
  `DEFAULT_POLICY_RECORD`. Whether the AI may decide is the template's own
  `ai_may_decide` key. Run overrides can no longer carry `autonomy`,
  `ai_may_decide` or `operators`.
- New: `investigate settings get` (SDK `get_settings()`) shows the org settings
  the engine enforces, including who last saved the record (`set_by`, `set_at`)
  and the circuit breaker's usage. `investigate settings pause` and `resume`
  (SDK `pause_actions()`, `resume_actions()`) set the `paused` field of the
  `investigation_policy` record `default` with a compare-and-set, instead of
  saving or deleting the `autonomy-manual-pause` record. The authoring kit
  section `policy` is now `settings`.
- Migration: an org paused under the old scheme holds an
  `investigation_policy` record `autonomy-manual-pause` that `investigate` can
  no longer see or delete, and the engine no longer reads it. Check for it
  (`limacharlie hive get --hive-name investigation_policy --key autonomy-manual-pause`).
  If the org should stay paused, first make sure the `default` record holds none
  of the removed fields (`autonomy`, `ai_may_decide`, `match`, `operators`,
  `automation_routes`, `auto_investigation`): the Hive refuses a write that
  carries them, which would also refuse `settings pause` (the AI switch is now
  the template's `ai_may_decide`). A record that is clean already can simply be
  paused with `investigate settings pause`. When you have to convert the record
  by hand, save `paused: true` in that same write, so the org is never
  unpaused in between. Confirm with `investigate settings get`, and only then
  delete the old record with `limacharlie hive delete`.
- New permissions for these calls: `settings pause` and `settings resume` need
  `investigation_policy.get` and `investigation_policy.set` (resume no longer
  needs `investigation_policy.del`). `settings get` needs only
  `investigation.get` and `insight.evt.get`.
- `doc/cli/investigation-engine.md` describes the new `act` entry (`do`, a
  required `approval`, `lease`, `on_lease_end`, the close entry) and the
  template's `ai_may_decide`.

### Fixed

- `sync pull --all` no longer fails on hives the organization's region does not
  have (for example `investigation_policy` and `investigation_plan` where that
  product is not enabled). The Infrastructure extension now skips them for every
  pull, and the CLI prints `Note: skipped hive <hive>: it is not available for
  this organization, so there is nothing to back up.` on stderr and exits 0.
  Needs an Infrastructure extension that supports this.

### New permissions: hives that `sync pull --all` reads

- `sync pull --all` fails for the whole org when the API key cannot read one of
  the hives it expands to. Releases since 5.7.0 added hives to `--all`, so a key
  made before them lacks the permission and the job breaks. This release adds
  `sync pull --all-available`, which selects the same hives but skips the ones
  the key cannot read, with a warning naming the missing permission; use it for
  scheduled backups. `--all` stays strict. The full list of what each hive
  needs is in the "Permissions each hive needs" table in
  `doc/cli/infrastructure.md`.
- Hives that joined `--all`, with the permissions to grant. Reading a hive's
  records needs its metadata permission (`.get.mtd`) and reading each record's
  data needs `.get`; without `.get` the data comes back `null`. Pushing needs
  the set permission, and the delete permission for a forced push.
  Where the pull column lists a single permission (for example `acl.get`), it
  covers both listing and reading data. Where the push column lists no delete
  permission (for example `cloudsec.set`), the set permission also covers
  deletes.

  | Release | Hive (flag) | `sync pull` needs | `sync push` needs |
  |---|---|---|---|
  | 5.7.0 | `acl` (`--hive-acl`) | `acl.get` | `acl.set` |
  | 5.7.0 | `app_control_policy`, `app_control_rule` (`--hive-app-control-policy`, `--hive-app-control-rule`) | `app_control.get` | `app_control.set` |
  | 5.7.0 | `cloudsec_policy`, `cloudsec_query`, `cloudsec_code_rule` (`--hive-cloudsec-*`) | `cloudsec.get` | `cloudsec.set` |
  | 5.7.0 | `cloudsec_provider` (`--hive-cloudsec-provider`) | `cloudsec_provider.get.mtd`, `cloudsec_provider.get` | `cloudsec_provider.set` (+ `cloudsec_provider.set.mtd`), `cloudsec_provider.del` |
  | 5.7.0 | `mailsec_policy`, `dr-mail` (`--hive-mailsec-policy`, `--hive-dr-mail`) | `mailsec.get` | `mailsec.set` |
  | 5.7.0 | `mailsec_provider` (`--hive-mailsec-provider`) | `mailsec_provider.get.mtd`, `mailsec_provider.get` | `mailsec_provider.set` (+ `mailsec_provider.set.mtd`), `mailsec_provider.del` |
  | 5.13.1 | `host_posture_rule` (`--hive-host-posture-rule`) | `host_posture.get` | `host_posture.set` and `sensor.task` (delete: `host_posture.set`) |
  | 5.13.1 | `investigation_policy` (`--investigation-policy`) | `investigation_policy.get.mtd`, `investigation_policy.get` | `investigation_policy.set` (+ `investigation_policy.set.mtd`), `investigation_policy.del` |
  | 5.13.1 | `investigation_plan` (`--investigation-plan`) | `investigation_plan.get.mtd`, `investigation_plan.get` | `investigation_plan.set` (+ `investigation_plan.set.mtd`), `investigation_plan.del` |

  The `investigation_*` hives exist only where the Investigation Engine is
  enabled. 5.13.0 added no hive to `--all`.

### Docs: `sensor_auto_upgrade` takes a release channel

- The value of the `sensor_auto_upgrade` organization configuration names the
  sensor release channel to follow: `stable` or `latest`. `true` still works
  and means `stable`; `false` turns it off. The help of
  `limacharlie org config-set` and `doc/cli/platform-admin.md` say so. No
  behavior change: the CLI passes the value through to the API, which refuses
  one it does not know.

### Fix: `org config-set` help listed configuration names the API rejects

- The help of `limacharlie org config-set` (and `org config-get`) named
  `retention`, `sensor_version`, `twilio_*` and `otx_key`, none of which the
  API accepts. It now lists the accepted names and documents the new
  `sensor_auto_upgrade` setting, as does `doc/cli/platform-admin.md`. No
  behavior change: the CLI still passes any name through to the API.

### Fix: custom JWT expiry minted tokens valid for decades

- `Client.get_jwt(expiry_hours=...)`, and the commands built on it
  (`limacharlie search`, `limacharlie auth get-token --hours`), sent the
  JWT service an absolute unix timestamp as `expiry`. The service reads
  `expiry` as a lifetime in seconds, so those tokens were valid for about
  57 years instead of the requested hours. The SDK now sends the lifetime
  in seconds. The on-disk JWT cache neither stores nor reuses a token that
  expires more than a year out, and the first cache read after upgrading
  deletes every such token from the cache file. Tokens minted by older
  versions remain valid on the server until their own expiry.
  `refresh_jwt(expiry=...)` and `mint_jwt(expiry=...)` are documented as
  taking seconds.

### Investigation Engine: the v5 template model

- `limacharlie investigate` follows the engine's new template format: `gather`
  steps, `rules` (`escalate` / `close`, each with an id and a sentence),
  `ask_ai` questions and one optional `ai_review`. The old format (`facts`,
  `proofs`, `evidence`, `prior`, `signals`, `respond`, `decision`) is refused by
  the engine with `legacy_template_format`; the SDK converts nothing. Typed
  fields read as numbers or booleans are now `version`, `gather.*.pack_version`
  and `gather.*.always`; `act[].attrs` is read like step args.
- An `act` entry names the rules that fire it with `on_rules: [<rule id> | ai_review]`; the
  key `on` is gone (YAML 1.1 reads `on:` as `true`) and the engine refuses it.
- A `gather` step can carry `record:` (entities with verdicts, `each` outcomes, telemetry,
  artifacts), documented in the CLI reference and help; the SDK passes it through as text.
- A run ends with an outcome (`closed_by_rule`, `escalated_by_rule`,
  `closed_by_ai`, `escalated_by_ai`, `ai_recommends_benign`,
  `ai_recommends_malicious`, `couldnt_tell`, `conflict`) instead of a
  probability. `runs list --outcome` (SDK `list_runs(outcome=...)`,
  `RUN_OUTCOMES`) filters on it; `runs list` rows show the outcome and who
  decided. `runs get`, `runs steps` and `runs case` return `decided_by`,
  `recommendation`, `missing`, `ai_agent` and each step's `narrative`.
- `templates test` prints, per sample, the outcome, the deciding rule, the AI's
  recommendation and the rule and AI agreement with the analyst, and a summary
  with `rule_share`, per-rule agree/disagree and the AI's counts. `p`, prior,
  evidence and `agreement_rate` are gone.
- New `investigate policy ai` / `policy ai-set TEMPLATE MODE --confirm` (SDK
  `get_ai_may_decide`, `set_ai_may_decide`, `AI_MODES`) read and set the policy's
  `ai_may_decide` per template (`off`, `escalate`, `close_and_escalate`). The
  policy no longer has thresholds, mandatory checks or `min_confidence`.
- Files for the `investigation_policy` and `investigation_plan` hives (`hive set`,
  `hive validate` and `hive import` with those hive names, and those hives in a
  `sync push` config) are read with the YAML 1.2 boolean rule: only `true` and
  `false` are booleans, and `on`, `off`, `yes` and `no` stay strings. Before,
  `ai_may_decide: {"*": off}` was read as `false` and the Hive refused the policy.
  Every other file the CLI reads, other hives included, is read exactly as before.
- `policy ai-set '*' off` with no `default` policy record is refused (nothing is
  granted, so there is nothing to turn off) instead of creating a record.
- Child templates (`investigate:`) and composition locks are gone. The default
  library has one template per kind of alert (`mailsec-message`,
  `endpoint-detection`, ...).

### Host Posture

- New `limacharlie host-posture` command group for the `ext-host-posture`
  extension. `rules` (`list`, `get`, `set`, `delete`, `enable`, `disable`,
  `tag`) manages the new `host_posture_rule` hive; the server validates every
  rule. `install-defaults` writes LimaCharlie's default pack into the hive with
  your own permissions: the extension's `pack_status` decides each rule's fate
  (`new`, `current`, `update_available`, `edited`, `org_newer`) and the CLI
  computes no digest. It never overwrites silently, `--update` replaces only
  unedited rules the pack has a newer version of (etag-safe), `--force` also
  replaces edited and newer-than-pack ones, `--dry-run` writes nothing. `scan --sid` checks one
  online sensor, `sweep [--tag]` sweeps with reliable tasking, and `results`
  (`summary`, `hosts`, `host`, `rules`, `rule-hosts`, `standards`) reads the
  per-host results with server-side filters and paging. `status` reports the
  extension's health.
- `host_posture_rule` is listed by `hive list-types` and synced by `sync pull` /
  `sync push` with `--hive-host-posture-rule` (and by `--all`; SDK
  `Configs.ALL_HIVES`). New SDK class `limacharlie.sdk.host_posture.HostPosture`.
- `--all` now includes `host_posture_rule`, like every other hive. A forced
  `sync push --all` of a config file pulled before this change has no
  `host_posture_rule` key, so pull again first.
- Saving, enabling or disabling a rule needs `host_posture.set` and
  `sensor.task`; deleting needs `host_posture.set`.

### Sync - includes are merged in a fixed order

- `sync push` resolved `include:` through an unordered set, so when two
  included files defined the same record (hive record, output, org value...)
  the winner could change from run to run. Includes are now processed in the
  order listed, glob matches in sorted order, and a file reached twice is
  processed once. A later include overrides an earlier one, and an included
  file overrides the file that includes it, matching the Go SDK.
- `resources` entries are now unioned across files instead of the last file
  replacing the list, `extensions` no longer repeat names, and `rules` and
  `fps` from included files are merged instead of dropped.

### AI Sessions — reasoning effort

- `ai start-session` and `ai chat` take `--effort` (`low`, `medium`, `high`,
  `xhigh` or `max`) to set how long the model reasons. Higher levels do better
  on hard investigations, but they are slower and use more tokens on your AI
  provider's bill. Leaving it out sends nothing, so the model's own default
  applies as before.
- The SDK takes the same `effort` keyword on `AI.start_session` (in the
  session profile) and `AI.create_user_session`. An empty value sends nothing.
- `ai chat` and `ai session attach` hide the runner's `effort_set` notice like
  `model_set`, and show `effort_adjusted` and `effort_skipped`, which say when
  the runner changed or dropped the requested level for the model in use.
- The service accepts the field only while reasoning effort is enabled on it;
  otherwise it is ignored.

### Search - the detection stream is named `detection`

- The SDK docstrings and the `search run`, `search estimate` and
  `search saved-create` help named the detection stream `detect`, which the
  Search API rejects with HTTP 400. They now say `detection`, the name the
  API accepts (with `event` and `audit`).
- `Search.execute`, `Search.validate`, `Search.estimate` and
  `search saved-create` send `detect` as `detection`, so scripts and saved
  queries that used the documented name keep working. Outputs, Spout and
  firehose still use `detect`, which is correct there.

### Client - compressed API responses

- The SDK and CLI now ask the API for compressed responses
  (`Accept-Encoding`) and decode them transparently, so large responses such
  as search result pages transfer several times faster. Return values,
  parsed JSON and error messages are unchanged.
- zstd is requested when a decoder is available: the standard library on
  Python 3.14+, or the optional `zstandard` package
  (`pip install 'limacharlie[zstd]'`) on earlier versions. Otherwise gzip,
  from the standard library, is requested. No new required dependency.
- A truncated or corrupt compressed response raises the new
  `ResponseDecodeError` (a subclass of `ApiError`) instead of returning a
  partial body.
- Turn it off with `Client(compressed_responses=False)` or the
  `LC_NO_RESPONSE_COMPRESSION=1` environment variable.
- A compressed response may decode to at most 1 GiB, far above the largest
  API responses. The limit is enforced while decoding, so a response with an
  extreme compression ratio raises `ResponseDecodeError` instead of filling
  memory. Change it with `LC_MAX_DECODED_RESPONSE_BYTES=<bytes>` or
  `Client(max_decoded_response_bytes=...)`; 0 or a negative value removes it.
  Uncompressed responses are not limited.

### Investigation Engine — `limacharlie investigate` (experimental)

- `investigate policy pause`, `resume` and `status` no longer call the retired
  autonomy routes (they answer `410 route_control_retired`). Pausing is saving
  the `investigation_policy` record `autonomy-manual-pause`, resuming is
  deleting it and status reads it; they need `investigation_policy.set`, `.del`
  and `.get` (no longer `org.conf.set`). SDK: `Investigation.pause_actions()`,
  `resume_actions()` and `get_pause()` replace `set_autonomy()` and
  `get_autonomy()`.
- `InvestigationError` keeps the answer's `reason_code` (why a run start was
  refused) and `path` (the policy field a refusal names); both are in the
  error document and the reason code ends the message in table mode.
  Help text of `runs start --case-mode`, `runs list --verdict` and `stats`
  now states the real defaults and permissions.

- New `investigate stats [--template] [--since] [--until]` command and
  `Investigation.get_stats()` return the engine's performance statistics,
  including per-template, per-action-class counters (suggested, approved,
  denied, expired, auto-executed, failed, undone, held and why).
  `Investigation.get_track_record()`, `list_reopenings()` and the
  `investigate track-record` / `investigate reopenings` commands are removed.

- Add org-authored pack get/save/delete commands and SDK methods, preserve
  pack discovery metadata and resolved pack pins, and document version and
  digest locks for template composition.

- `investigate runs start` adds repeatable `--trust-lookup NAME` and
  `--trust-value VALUE` options, additive to template trust for one run only.
  The SDK validates the same optional request object and omits empty trust.
- New `investigate` command group and `limacharlie.sdk.investigation.Investigation`
  SDK class to build, test and tune Investigation Engine templates and to run
  investigations, so a person or an AI agent can drive the whole loop from the
  CLI: `kit` (authoring kit, fetched in sections), `operators`, `packs`,
  `templates list|get|validate|test|save|promote|delete|install-defaults`,
  `runs start|get|list|events|steps|case|cancel|delete`, `wave`,
  `actions list|approve|deny` and `policy get|status|pause|resume`. See
  `doc/cli/investigation-engine.md`.
- `templates save` always writes a DRAFT (a source that says `status: active`
  is refused; only a person's explicit `--status active` activates), never
  overwrites a record without `--overwrite`, and never replaces an active
  template with a draft. `templates test` dry-runs a template on real past
  detections or cases and prints per-sample verdicts and the agreement summary.
- Engine failures keep the engine's coded issues (`code`, `path`, `message`,
  `suggestion`) and error code verbatim, and say when the feature is not
  enabled for the deployment or the permissions are missing.
- `wave` and `templates test --samples-file` read YAML with 1.2 scalar rules (`off`/`yes`
  stay text, an unquoted date stays a string) so values reach the engine as written;
  unreadable or malformed input files and every Hive/API failure are reported as
  structured JSON (with the backend's `error_code`) in a structured output format.
- `templates install-defaults` reads the authoring kit's `library` section; it
  needs an engine version that serves it.
- The typed 401/403/404/422/429 errors raised for an HTTP error answer now carry
  the parsed answer as `response_body`, as `ApiError` already did.
- The `investigate` flags and help match the engine: `runs start --urgency` is
  `low|medium|high|critical` (default derived from the alert, else medium);
  `--auto` sends no plan (the engine refuses `plan.auto` for a person's run) so
  the engine picks the active template by `applies_to`, with new `--category`,
  `--severity`, `--priority` and `--tag` to say what the alert looks like;
  `templates test --strict` refuses overrides that would loosen the policy;
  `runs list --trigger` takes the trigger kind (detection, message, entity, case,
  question) and `--verdict` also takes `undecided`; `policy get` takes `--template`.

### Sync — `sync push` no longer turns quoted strings into numbers

- `sync push` (and `Configs.push` / `Configs.push_from_file`) stored some
  quoted strings as numbers: `'0308'`, `'0129'` and zero-padded IDs containing
  an 8 or 9 became 308, 129, ..., `'1e3'` became 1000 and `'0o17'` became 15.
  A D&R rule matching such a value then silently stopped matching. PyYAML
  (YAML 1.1) wrote these strings without quotes, and the server reads the
  config with YAML 1.2 rules, under which they are numbers. Every string in a
  pushed config is now written double-quoted, which is a string under any YAML
  version. Numbers, booleans, nulls, dates and binary values are written as
  before.
- Values already stored with the wrong type are corrected by pushing the
  config again with this version.

### Adapters — Palo Alto SaaS Security (`prisma_saas`)

- `cloud-adapter` and `external-adapter` help now document the `prisma_saas`
  adapter type (Palo Alto SaaS Security, formerly Prisma SaaS), including a
  `cloud-adapter set` example using a `hive://secret/` client secret. The type
  itself is discovered from the live adapter hive schema
  (`cloud-adapter list-types` / `schema --type prisma_saas`); no SDK change is
  needed to use it.

### Auth — OAuth login over SSH by pasting the redirect URL

- `auth login --oauth --no-browser` and `auth signup --no-browser` now finish
  the sign-in when the browser is on another machine. After signing in, copy
  the `http://localhost:808x/callback?...` URL from the browser's address bar
  (the page itself does not load) and paste it into the terminal. The local
  callback server still listens at the same time, so port forwarding keeps
  working. Works with Google and Microsoft, and with MFA.
- Over SSH with no `DISPLAY`/`WAYLAND_DISPLAY`, the CLI no longer tries to open
  a browser and behaves as if `--no-browser` was passed.
- Pasting is offered only when stdin is a terminal, and not on Windows
  (`select()` there does not work on stdin).

### Auth — `auth signup` selects the organization it creates

- `auth signup` read the new organization's ID from the wrong place in the API
  response, so it created the organization but never printed
  `Organization created: <OID>` and never made it the default. It now reads
  `data.oid`, as `org create` does, saves it as the default organization and
  prints it.
- When the response carries no ID, `auth signup` now exits with code 6 and says
  to run `limacharlie org list` and `limacharlie auth use-org <OID>`, instead
  of exiting 0 without a word. The sign-in is kept.
- New SDK helper `limacharlie.sdk.organization.oid_from_create_response()`
  reads the OID from an `Organization.create_org()` response.

### Hive — page-by-page listing in the CLI, and errors that say what to do

- `hive list`, `dr list` and every hive shortcut `list` command (`lookup list`,
  `fp list`, `secret list`, ...) take `--limit N` and `--cursor C` to read one
  page at a time, `--max-bytes` to bound a page, and `--tag-prefix` to keep the
  records with a matching tag. `--metadata-only` works with them.
- A paged listing prints the cursor of the next page: in `json`, `yaml` and
  `toon` output the result is `{"records": {...}, "next_cursor": "..."}`
  (`next_cursor` is empty on the last page); in `table`, `csv` and `jsonl`
  output the records print as usual and `next_cursor: ...` goes to stderr.
  Without these flags nothing changes: the whole hive is listed, paging by
  itself when the API says it is too large.
- `HIVE_LISTING_TOO_LARGE`, `INVALID_CURSOR`, `INCOMPLETE_RESULT` and
  `FP_LISTING_TOO_LARGE` answers now come with a suggestion naming the flag,
  SDK call or API parameter to use and a link to
  https://docs.limacharlie.io/8-reference/faq/large-and-incomplete-results/ .
  The error message itself, with the API's code and body, is unchanged.
  `ApiError` gains `error_code` and `skipped_hives`; `limacharlie api` prints
  the same advice as a `Hint:` line on stderr and leaves the body alone.
- `is_listing_too_large()` no longer matches the HTTP 413 of an
  `INCOMPLETE_RESULT` answer.

### `ai chat` and `ai session attach` open one WebSocket, not two

- `SessionAttachment.connect()` is now a no-op when the attachment is already
  connected. The CLI connected explicitly and then again on entering
  `async with`, leaving an orphaned socket on the server that could drop the
  live one with "no close frame received or sent".

### Hive — paginated and metadata-only listing

- New `Hive.list_mtd()` (server-side metadata-only listing), `Hive.list_page()`
  and `Hive.iter_pages()` (cursor paging, with `mtd_only`, `tag_prefix` and
  `max_bytes`), and `is_listing_too_large()`.
- `Hive.list()` keeps its signature; when the API refuses a whole-hive listing
  as too large (HTTP 413, `HIVE_LISTING_TOO_LARGE`) it reads the hive page by
  page and returns the combined result.
- `limacharlie hive list --metadata-only` (also on `dr list` and the hive
  shortcut `list` commands such as `lookup list`) lists names and metadata
  without the record data; `hive export` lists names without data before
  fetching each record.
- `Client.request()` takes `retry_gateway_timeout=False` to report a 504
  instead of retrying it; whole-hive listings use it so a timed-out heavy
  request is not replayed.
- Needs an API release that accepts `limit`, `cursor` and `mtd_only` on the
  hive listing. Against an older API the new calls still work: the whole hive
  comes back as one page, and `list_mtd()` drops the data client side.

### `auth signup` no longer calls the retired signup endpoint

- `limacharlie auth signup` no longer calls the legacy `signUp` Cloud
  Function. The user profile is created by the JWT service on the first
  token exchange, so the flow is now two steps: OAuth, then organization
  creation. Removes `limacharlie.signup` and the `SIGNUP_URL` and
  `INTERNAL_EMAIL_DOMAINS` constants.

### Email Security — exclude placement states from message and group lists

- `mailsec message list` and `mailsec group list` take a repeatable
  `--exclude-state` (SDK: `exclude_state=` on `Mailsec.list_messages` and
  `Mailsec.list_groups`) that hides mail in the given placement states
  (`delivered`, `quarantined`, `trashed`, `restored`, `bannered`, `spam`), for
  example `--exclude-state spam` to leave out provider spam-folder mail. It
  composes with `--state` (include first, then exclude); the same value in both
  is refused by the API. A group is hidden only when every copy is in an
  excluded state. Needs an API release that accepts `exclude_state`.

### Application Control hives and CLI

- New `limacharlie app-control policy` and `limacharlie app-control rule` command
  groups (`list`, `get`, `set`, `delete`, `enable`, `disable`, `tag`) over the
  `app_control_policy` and `app_control_rule` hives. The server validates
  records; the CLI does not.
- `app_control_policy` and `app_control_rule` are listed by `hive list-types`
  and synced by `sync pull` / `sync push` with `--hive-app-control-policy` and
  `--hive-app-control-rule` (and by `--all`; SDK `Configs.ALL_HIVES`).

### Email Security — branded warning banners

- `mailsec message action` and `mailsec message bulk-action` take `--text`
  (SDK: `text=`), the plain-text wording for one `banner_message` (at most 512
  characters, no `<` or `>`); the server refuses it on other actions.
- New `mailsec banner preview --file banner.json [--verdict V] [--text T]`
  (SDK `Mailsec.preview_banner`) renders a candidate `banners` policy exactly as
  recipients would see it, with the validator's reason when it would be refused.
- The deprecated, ignored `--banner` flag and `banner=` argument are removed.
  Needs an API release that serves `POST /banner/preview` and the `text` field.

### Email Security — customer sample submission

- New `Mailsec.submit_sample`, `withdraw_sample`, `list_submissions`,
  `get_submission` and `withdraw_submission`, and the CLI commands
  `mailsec message submit-sample <msg_uuid> --category missed_threat|false_positive|other --reason "..."`,
  `mailsec message withdraw-sample <msg_uuid>`, and
  `mailsec submission list|get|withdraw`. An organization that has opted in
  (a `mailsec_policy` record of type `sample_sharing`) can copy one message
  at a time to LimaCharlie to help improve detection; the copy is deleted after
  400 days or as soon as it is withdrawn, and `submission get` shows when
  the stored copy was accessed. Category and reason are checked locally, a
  refused submission exits non-zero, and `Mailsec.act_on_message` refuses
  `submit_sample` so the category and reason cannot be skipped. Needs an API
  release that serves the new routes.

### Cloud Security — code-scan pushes retry when the service is busy

- `CloudSec.ingest_code_results` (and so `cloudsec code ingest` and
  `cloudsec code scan --ingest`) now re-sends a push refused with HTTP 429 —
  the organization already has as many pushes in progress as it may
  (`error_code: "ingest_busy"`), or the request quota is spent. Nothing is
  recorded for a refused push, so the re-send is safe. Each wait honours the
  response's `Retry-After` (up to 120 seconds) as a floor, backs off
  exponentially without one, and adds random jitter; at most 5 re-sends and
  10 minutes of waiting in total. `busy_retries=0` restores the old behaviour.
- `RateLimitError.retry_after` is now filled from the response's `Retry-After`
  header when the client raises on the first 429 (without `--retry`, or with
  `Client.request(..., retry_quota_errors=False)`, which overrides the client's
  `--retry` setting for one call).

### Cloud Security — SBOM route

- `CloudSec.get_code_sbom` / `download_code_sbom` (and `cloudsec code sbom`)
  now call `GET /v1/cloudsec/{oid}/code/sbom?repo=<owner/name>` instead of
  `GET /v1/cloudsec/{oid}/code/repos/{owner%2Fname}/sbom`. Signatures and
  output are unchanged. Needs an API release that serves the new route.

### Email Security onboarding

- List `mailsec_provider`, `mailsec_policy`, and `dr-mail` in `hive list-types`.
- Cover explicit `backfill_days: 0` provider updates through CLI file parsing and SDK serialization.

### Cases

- `case create --detection` now encodes the detection for the extension's
  `json` schema field, fixing HTTP 400 responses that reported the supplied
  object was a map rather than JSON.

### Cloud Security — runtime package evidence (CS-15)

- **`cloudsec finding runtime-check`** asks whether the vulnerable code behind a
  package finding was actually observed running on the finding's cloud resource,
  and `CloudSec.check_finding_runtime` is the SDK method behind it. Informational
  only: it never changes the finding's risk score, status, identity or
  disposition.
- The answer is one of **five** rungs — `unknown`, `present`, `not_observed`,
  `loaded`, `executing` — with constants, a decoder and readers in
  `limacharlie.sdk.cloudsec`. `not_observed` is the only negative and it is **not
  a safety claim**: it says a complete telemetry window did not see the code run,
  not that the package is gone, that the finding is fixed, or that the
  vulnerability is not exploitable. A telemetry lapse comes back as `present` or
  `unknown` with a reason, never as a negative.
- `runtime_verdict()` reads the server's whole-resource verdict and
  `runtime_packages()` the per-package rows. `runtime_verdict` is a field read,
  not a local fold: the negative rung ranks *below* `present`, so reducing the
  rows yourself reports a whole-machine negative whenever nothing positive turned
  up, losing the veto a single incomplete package holds.
- Read `accepted` before `status`. The runtime-evidence feature is **default-off**,
  and with it off the call succeeds with `accepted: false` and reason
  `feature_disabled`. Asking is also what *starts* the measurement, so a first
  call is expected to be inconclusive: `complete: false` with
  `retry_after_seconds` means ask again.
- `dormant`, the pre-CS-15 spelling of `not_observed`, is decoded on read and can
  never be emitted. Unrelated uses of the word (dormant admin identities, AI
  session status, sensor sleep mode) are untouched.
- Needs the gateway route `POST /cloudsec/{oid}/findings/{id}/runtime-check`,
  which is not deployed yet; until it is, the call fails like any unknown route
  rather than answering from nothing.

### Cloud Security & Code Security — bind the GA gateway surface

Auditing `cloudsec` against the API gateway after the Code Security GA turned up
six live route groups the CLI never reached, and four findings selectors it
dropped. All of them are bound here.

- **Container images are now visible at all.** New `cloudsec image` group:
  `repos`, `repo-facets`, `list` and `get`, over the registry-backed image
  inventory. An image is keyed on its digest alone, so one row is the same
  artifact everywhere it is stored; the placement filters select images with at
  least one matching placement. `--all` walks the keyset cursor, which is the
  only correct way to page these — a short page is not necessarily the last.
- **`cloudsec code pr-check`** asks the code lane what a pull request
  INTRODUCES and publishes a GitHub check run on the head commit. `--action` is
  required: the gateway tolerates an absent action but the collection host
  behind it does not, so an omitted one fails every time — including the CI
  case this command exists for. `--action edited` additionally requires
  `--prev-base-sha`, refused client-side: `edited` also reports a title change,
  and sending one without the previous base would spend a published RPC on
  every description edit in a busy repository.
- **`cloudsec code webhook`** points a GitHub connection's App webhook at the
  org's adapter — the "Fix webhook" door. Without it, push rescans and
  pull-request checks could not be wired up from the CLI at all.
- **Vulnerability noise controls on the findings worklist.** `--grain`,
  `--fix-state`, `--exploit-band` and `--image-urn` now work on `finding list`,
  `finding facets`, `finding causes` and `export findings`; `--cause` now works
  on `list`, `facets` and `export` as well as `causes`. `--grain` is the
  load-bearing one: its absence is not "unconstrained" but re-engages the
  server's leading-grain default, so until now the CLI could not reach per-CVE
  findings at all, and could not pivot from an image to its findings. The three
  vocabularies are validated client-side, because a dropped `--grain` value
  answers a different question successfully.
- **Audit-grade compliance.** New `cloudsec compliance` verbs: `run` (persist an
  immutable assessment), `runs`, `attestations`, `attest`, `events` (the
  change-only drift stream), `export` (deterministic JSON/CSV/PDF, decoded to a
  file with `-o`), `schedules` and `schedule-set`. `compliance report` remains
  the live, point-in-time answer.
- **`cloudsec azure scope-hierarchy`** returns Azure scope containment evidence.
- `cloudsec image repos --scanning-state` is deliberately NOT repeatable. The
  backend takes a list, but the API gateway forwards only the first value, so a
  repeatable flag here would drop the rest without a word. (The gateway is
  where that should be fixed; until it is, the CLI does not claim a filter it
  cannot deliver.)
- `cloudsec code capabilities` and `cloudsec code fixes` shipped without ever
  reaching a discovery profile, so `limacharlie help discover` could not surface
  them. They are listed now, and a two-way coverage test — the one `mailsec`
  already had — fails when the cloudsec surface and the discovery map drift
  apart in either direction.
- The cloud-security CLI reference documented only the LOCAL `code scan`. It now
  covers the hosted code lane, pull-request checks, webhook wiring, container
  images, the vulnerability selectors and compliance v2.

### Cloud Security (CNAPP) — local code scans

- **`cloudsec code scan` runs static-analysis rules with the new scanner.** The
  default scanner image is now v0.16.0 (was v0.4.0). That scanner runs only the
  static-analysis rules it is given, so a `sast` pass needs a rule set. When
  `sast` is in `--scanners`, the CLI now passes LimaCharlie's default rule set
  (`--default-rules`). Without that, the pass would run no rules.
- **`--rules-file PATH`** runs a rule set document
  (`{"version":1,"records":[{"key":...,"rules":{"rules":[...]}}]}`) in place of
  the default rules. Before the scan starts, the CLI refuses a document the
  scanner would not accept (unknown fields, wrong version, missing or duplicate
  keys, over 32 MiB) or one that holds no rules.
- **`--org-rules`** runs the org's enabled, unexpired `cloudsec_code_rule`
  records, the same rules a hosted scan runs. The CLI warns about enabled
  records that have no rules, and refuses an org that has no usable rule.
- `--rules-file` and `--org-rules` cannot be combined, and both are refused
  when `sast` is not in `--scanners`. A scan without `sast` passes no rule-set
  flag, so it keeps working with older scanners.
- A custom `--image`/`--binary` that is older than v0.16.0 rejects the rule-set
  flags with a usage error. The CLI's error message for that case now says that
  `sast` needs scanner v0.16.0 or newer.

### Email Security

- **Campaign sweeps take an `attempt`**: `limacharlie mailsec campaign action
  --attempt <token>` / `Mailsec.act_on_campaign(attempt=...)` ask for a
  DELIBERATE second run. A sweep is idempotent per member — the per-member
  audit key is the campaign itself, so a double click or a retried request
  collapses onto the row each member already has — which meant a re-run after a
  provider outage overwrote the rows recording what failed. A new `attempt`
  composes with the campaign, minting a new action id per member and a new
  sweep record, so the retry is recorded *beside* the failure; repeating the
  same value collapses again. It is an opaque handle, bounded server-side at
  128 characters and refused rather than truncated, and it is not part of the
  confirmation token, so adding one after previewing does not invalidate it.
- `mailsec message bulk-action --ai-help` no longer ends with a stale paragraph
  claiming there is no `--reason`. The flag exists, and the justification it
  carries is recorded on the job's audit row and on every message's.
- **Tenant purge**: `limacharlie mailsec tenant purge` /
  `Mailsec.prepare_tenant_purge()` and `Mailsec.purge_tenant()` permanently
  delete everything Email Security holds for an organization — the message
  index and the long-term evidence lane, campaigns, sender profiles, the
  remediation audit trail, user reports, the stored raw messages and their
  parsed copies, the link-detonation results, and the organization's Email
  Security connection and policy configuration — and stop the mail connections
  at Microsoft or Google so the provider stops sending notifications. Two-step
  like `org delete`: without `--confirm` the command prints the warning and
  mints a token and deletes nothing, and the token is single-use and expires
  after five minutes. Owner-level authority (`mailsec.act` **and**
  `billing.ctrl` **and** `user.ctrl`), and the optional `--reason` (max 1024
  characters) is recorded in the organization's audit log next to the caller's
  identity. The purge is re-runnable: a partial one returns `complete: false`
  and counts what did NOT land beside what did, and the CLI exits non-zero in
  that case so a script cannot mistake a half-purged tenant for a finished one.
  Most organizations will never need it — the same data is deleted
  automatically 30 days after an organization unsubscribes from Email Security
  (a resubscribe inside that window cancels it) and immediately if the
  organization itself is deleted.
- The mailsec SDK gained a `_delete` helper alongside `_get`/`_post`; it had no
  DELETE route until now.

### Documentation

- **`doc/cli/email-security.md`**: the mailsec command surface had no page in
  the CLI reference at all. Added one, and linked it — plus the Cloud Security
  page, which existed but was missing from `doc/cli/README.md`'s index — from
  both command-reference tables.

## 5.6.1 - July 30, 2026

### Dependencies & Python support

- **`toon_format` moved to an optional `toon` extra** (was a hard dependency).
  The only `toon_format` release in our supported range is a pre-release
  (`0.9.0b1`), and uv before 0.12 refuses pre-releases reached through another
  package's metadata, so it cannot install any limacharlie version that
  requires one. It backtracks silently to 5.3.0 instead, so
  `uv tool install limacharlie` and `uvx limacharlie` land on the last release
  predating the dependency, with `uv tool upgrade` reporting "Nothing to
  upgrade". Pinning the exact pre-release does not help: those uv versions
  honour pre-release specifiers on direct requirements only. uv 0.12.0 changed
  its default to resolve transitive pre-releases the way pip does, so uv 0.12
  and later install the newest release either way; the extra is what unblocks
  everyone still on 0.11 or older. **Behavior change:** a default install no
  longer supports `--output toon`. `pip install 'limacharlie[toon]'` restores
  it. On uv older than 0.12, name the package directly
  (`uv tool install limacharlie --with 'toon-format>=0.9.0b1'`), because asking
  those versions for the extra hits the same transitive pre-release rule. The
  other five output formats are unaffected. Found and fixed by
  [@Nynir](https://github.com/Nynir) in #325, rebased and extended in #331
  (#324).
- **`--output toon` without the encoder now fails before the command runs.**
  The check moved into the CLI's argument handling, so a search no longer runs
  to completion, bills the organization, and buffers every page only to find
  at render time that it cannot encode the result. `--help` and shell
  completion still work without the extra. The error names both install forms
  (#331).

### Thanks

- [@Nynir](https://github.com/Nynir) for tracking down why uv installs were
  silently stuck on 5.3.0 and sending the fix (#324, #325). The failure mode
  was easy to miss from our side: uv reported success, just for a release
  three months of features behind.

## 5.6.0 - July 30, 2026

### Search

- **List open searches**: `limacharlie search queries [--state all|executing|idle]` /
  `Search.list_open_queries()` and `Search.iter_open_queries()` report the searches
  an organization currently has open and which of them consume its concurrency
  limit. Those are different numbers - a paginated search between pages is open
  and resumable but holds no slot - so the response reports `slotsHeld` separately
  from `count`. Each entry carries the query text and time range as submitted, who
  submitted it and from which client, how long the current page has been running,
  progress, how much it has scanned and been billed for, and when its slot and its
  resumability expire. This is what to reach for after a "maximum concurrent
  queries reached" rejection: it names what is holding the slots so the query worth
  cancelling is identifiable.

- **Report search limits**: `limacharlie search limits` / `Search.get_limits()` report the
  resolved per-organization search limits: how many searches may run at once, the shape of a
  page, how long results stay resumable, how long page results are kept, and any enforced
  execution deadlines. Every one of these was previously discoverable only by hitting it - a
  refusal for concurrency does not say what the cap was, and a paginated search stops being
  resumable with no way to have known the window. A limit that is not enforced is reported as
  `None` rather than `0`, since in a set of limits a zero would read as "nothing allowed".
  `capabilities.openQueryListing` says whether `search queries` can report searches that are
  open but idle on this deployment.

### Cloud Security (CNAPP)

- **Findings owner filter**: `cloudsec finding list|facets --owner ALICE
  [--unassigned]` / `list_findings(owner=[...])` filter the worklist by
  assigned owner. The gateway has always accepted the selector, so
  `finding set-owner` could assign an owner nothing could then filter by.
  The unassigned bucket is the empty owner value, so `--owner alice
  --unassigned` is "mine or nobody's" in one filter. `finding facets
  --owner-pin` keeps named owners in the `owner` facet, which is capped at
  the top 50 by count (`owner_truncated` says whether any were dropped) —
  it is not a filter and changes no count, and the pin shares those 50 slots
  with any `--owner` values, so it is a best effort past ~50 combined. `export findings` takes the
  owner filter too, so an export stays the set the list shows.

- **Shared-fix cause rollup**: `cloudsec finding causes` /
  `CloudSec.list_finding_causes()` group findings by the mutable object
  whose single edit resolves all of them ("change this one thing, close N
  findings"), under the same filters as `finding list`. `--cause` returns
  the count for one cause; otherwise the top causes by count plus
  `distinct`, the total matching causes, so the ranked head discloses its
  tail.

- **Closed vocabularies are validated client-side**: `--risk-band`,
  `--criticality` and `--tier` accept only `critical`/`high`/`medium`/`low`,
  because the backend fails CLOSED on an unknown value — a typo would have
  returned zero rows with a successful exit under a filter the user can see
  is applied. `--unclassified` selects the no-tier-assigned bucket (the
  empty value on the wire) and combines with a named tier, mirroring
  `--unassigned` for owners.

- **Identity access population**: `cloudsec ciem identities` /
  `CloudSec.list_identity_access()` — the ranked, server-filtered,
  keyset-paginated identity rollup (the pageable sibling of `ciem
  public-access`'s top-N). `ciem facets` now takes the SAME cross-filter
  (source/kind/criticality/risk_band/mfa plus the admin, external, public,
  disabled, crown-jewel, escalation, dormancy and sensitive-access
  tri-states), so a facet count describes the population the list returns —
  except for the no-tier bucket, which both rails skip when counting.

- **Data Security store list**: `cloudsec data-security stores` /
  `CloudSec.list_data_stores()` — the keyset-paginated DSPM row list, and
  `data-security facets` now takes the same cross-filter
  (provider/account/region/store_kind/tier/data_class plus the sensitivity
  and exposure tri-states).

- **Free-tier standing**: `cloudsec free-tier` /
  `CloudSec.get_free_tier()` report the org's tier, sensor quota and — for
  a free-tier org — its provider cap and how many connections it is using,
  so an upgrade prompt can precede the limit. It only describes the limits;
  the collector and the provider-record validator enforce them.

## 5.5.5 - July 28, 2026

### CLI

- **`--brief` listings for document hives**: `sop list --brief`, `note list
  --brief` and `ai-skill list --brief` reduce each record's `data` to the
  fields that say what it is (`description`, and for skills also `name` /
  `when_to_use`), dropping the body. The hive listing endpoint returns whole
  records, so listing these otherwise pulls back every procedure, note, and
  SKILL.md — including skills' bundled supporting files. That is costly when
  the caller is an agent deciding what applies and paying for the output in
  context: `--brief` gives it the index, and `get --key <name>` fetches the
  ones that matter. Default output is unchanged.

### Cloud Security (CNAPP)

- **Sensor↔cloud resolution keeps the resolver-readiness signal**:
  `CloudSec.resolve_sensors()` / `resolve_assets()` chunk large batches and
  merge the responses; the merge dropped `resolver_ready`, so a caller could
  not tell "no sensor runs on a cloud asset" from "the resolver is not
  provisioned in this datacenter". It is now carried through, pessimistically
  (one not-ready chunk makes the whole batch not-ready), and stays absent when
  the backend never sent it.

## 5.5.4 - July 23, 2026

### Organization

- **Set org description (org info)**: `Organization.set_description()` /
  `limacharlie org set-description --description ...` update an organization's
  description without renaming it (the helper re-submits the current name so
  only the description changes). `Organization.rename()` and `limacharlie org
  rename` also take an optional `description` to set both at once. The
  backend only exposes the description through the rename endpoint, so these
  are thin wrappers over `POST /v1/orgs/{oid}/name`.

## 5.5.3 - July 20, 2026

### Dependencies & Python support

- **`requests` 2.32.3 -> 2.33.0**: picks up the fix for GHSA-gc5v-m9x4-r6x2
  (insecure temp-file reuse in `extract_zipped_paths()`; vulnerable `<2.33.0`).
- **Minimum Python is now 3.10** (was 3.9). `requests` 2.33.0 requires Python
  `>=3.10`, and Python 3.9 reached end-of-life in October 2025. The 3.9 entries
  in the CI matrices, Cloud Build, and PyPI classifiers are removed, and the
  orjson/pytest version shims that existed only to keep 3.9 working are
  simplified (orjson uncapped `>=3.10.0`; pytest pinned to the CVE-fixed 9.0.3
  for all supported versions).

## 5.5.2 - July 17, 2026

### Cloud Security (CNAPP)

- **Multi-org fleet overview**: `limacharlie cloudsec fleet overview` /
  `CloudSec.get_fleet_overview()` — one posture row per authorized org plus
  cross-tenant rollups, narrowable with `--oid` (repeatable) and org
  `--group`. With user-scoped credentials the CLI mints a temporary
  multi-org token so the fleet spans every accessible org.
- **Provider coverage manifests**: `limacharlie cloudsec provider manifest
  [--type gcp]` / `CloudSec.get_provider_manifests()` — per-provider
  collectors, posture checks, support levels, known gaps, and the org's own
  scan coverage/freshness.
- **CSV exports**: `limacharlie cloudsec export
  {findings,inventory,compliance,query} [-o file.csv]` /
  `CloudSec.export_*_csv()` — server-side walk of the full filtered set
  (100k-row cap, formula-injection-sanitized cells).
- **Inventory provider filter**: `cloudsec inventory list --provider` /
  `list_inventory(provider=...)` scopes rows to one provider's sweep.
- Help-text refresh: valid findings sort keys (`lc_risk`, `severity`,
  `first_seen`), current provider examples, and new-command coverage in
  `--ai-help` explain texts.
- `Client.request(raw_response=True)` returns the response body as text
  (used by the CSV exports). New `Client.mint_jwt()` returns a
  request-scoped JWT (multi-org for user credentials when `oid` is omitted)
  without touching the client's own token, cache, or refresh callback.

## 5.2.0 - March 20, 2026

### CLI

- **Lazy command loading**: CLI startup is significantly faster. Commands are
  now loaded on-demand via a static map instead of eagerly importing all 49
  modules. `limacharlie.output` import is deferred to the CLI callback.
  Performance improvements across all operations (#261):
  - `limacharlie --version`: 114ms -> 55ms (52% faster)
  - `limacharlie --help`: 537ms -> 176ms (67% faster)
  - `limacharlie sensor list --help`: 220ms -> 105ms (52% faster)

- **`__version__` fix**: `limacharlie.__version__` now returns the correct
  version instead of `0.0.0.dev0`. Version is imported directly from `_version`
  (generated by setuptools-scm) instead of from `client.py` (#261).

- **Help topic name matching**: Help topics now match CLI command names
  (singular form). Both singular and plural forms resolve - e.g.
  `limacharlie help output` and `limacharlie help outputs` both work (#263).

### Configuration

- **Consolidated config directory**: All CLI config files (credentials, JWT
  cache, search checkpoints) are now unified under `~/.limacharlie.d/` on Unix
  and `%APPDATA%/limacharlie/` on Windows. A new `paths.py` module is the
  single source of truth for all path resolution (#257).

  Legacy `~/.limacharlie` configs are auto-detected with a warning. Users can
  migrate at their own pace via `limacharlie config migrate` (supports
  `--dry-run`, `--remove-old`, `--force`). Content verification before legacy
  file removal prevents data loss.

- **`config show-paths` command**: Displays all resolved paths, existence
  flags, and active environment variable overrides (#257).

- **`config migrate` command**: Copies files from legacy flat-file layout to
  the new `~/.limacharlie.d/` directory structure (#257).

- **New environment variables**: `LC_CONFIG_DIR` (override config directory),
  `LC_LEGACY_CONFIG=1` (force legacy layout, no warnings),
  `LC_NO_MIGRATION_WARNING=1` (suppress migration warning only) (#257).

### Cases

- **Summary on case create**: `case create` now accepts `--summary` to set a
  summary at creation time. The `Cases.create_case()` SDK method also accepts
  the new `summary` parameter (#262).

### Documentation

- **Shell completion setup**: Added setup instructions for bash, zsh, and fish
  tab-completion to the README (#260).

### CI

- **Version consistency checks**: All distribution build steps now verify that
  `importlib.metadata.version()` matches `limacharlie.__version__` and that the
  version is not the fallback `0.0.0.dev0` (#261).

- **PyPI stable sanity check**: New Cloud Build step installs the latest stable
  release from PyPI and verifies package imports, CLI entry point, `--help`,
  SDK core imports, key command groups, and completion generation (#261).

## 5.1.0 - March 18, 2026

### Search

- **Streaming output**: Search results are now streamed with constant memory
  for JSONL, JSON, expand, and table output formats. Previously all results
  were buffered in memory before rendering, which could cause OOM on large
  result sets (100K+ events). Memory behavior by format:
  - JSONL/JSON/expand: O(1) - one result at a time
  - table (live search): O(sample) - buffers ~3 pages for column width
    sampling, then streams remaining rows
  - table (checkpoint): O(columns) - two-pass file scan computes exact column
    widths without loading rows into memory
  - CSV/YAML: O(N) - inherent to format, unchanged

  Validated with a 30-day production search: RSS stabilized at 138 MB while
  the checkpoint file grew to 632 MB (484 result pages).

- **orjson integration**: Added `orjson` as an optional JSON backend (~3-10x
  faster than stdlib `json`). Used automatically when available for all JSON
  serialization/deserialization. Falls back to stdlib `json` if orjson cannot
  be installed on the platform.

- **Search poll retry with exponential backoff**: Individual poll GET requests
  that fail with transient errors (5xx, connection reset, timeout, SSL errors)
  are now automatically retried with exponential backoff (1s, 2s, 4s... capped
  at 30s, default 3 retries). Permanent errors (401, 403, 404, 422, 429) and
  search-engine body errors (e.g. "context canceled") are NOT retried.

- **Checkpoint/resume support**: New `--checkpoint`, `--resume`, and `--force`
  flags for `search run` allow incremental persistence of search results to a
  JSONL file. If the search is interrupted (Ctrl+C, network error, token
  expiry), the checkpoint preserves all results fetched so far. Resume uses
  server-side pagination tokens to skip directly to the next un-fetched page
  (no re-fetching). The server re-runs the query from the cursor position
  embedded in the token, so resume works even after long delays between
  sessions.

- **`search checkpoints` command**: Lists all local checkpoints with pages,
  events, time range progress %, token, and timestamps. Automatically cleans
  up stale metadata when data files are deleted. Shows human-readable file
  size. Sorted by created timestamp descending (most recent first).

- **`search checkpoint-show` command**: Displays results from a checkpoint data
  file through the same output pipeline as a live search (table, JSON, expand,
  raw, JSONL). Streams with constant memory for all formats except CSV/YAML.

- **Large search warnings**: Two independent warnings for searches without
  `--checkpoint`:
  1. Memory warning (>7 days, CSV/YAML only): suggests streaming formats or
     `--checkpoint`.
  2. Resumability warning (>14 days, all formats): recommends `--checkpoint`
     so interrupted searches can be resumed.

- **`--expand` flag**: New flag for `search run`, `search saved-run`, and
  `search checkpoint-show` that shows each event as a pretty-printed JSON block
  with a header showing timestamp, stream, and event type. Useful for
  investigating individual events in detail.

- **`--raw` flag**: New flag that shows the raw SearchResult API objects without
  unwrapping. Useful for debugging or accessing metadata like searchResultId,
  nextToken, and stats.

- **Checkpoint security hardening**: Checkpoint metadata directories
  (`~/.limacharlie.d/search_checkpoints/`) are created with 0o700 (owner-only)
  permissions. Data files use `O_EXCL|O_NOFOLLOW` for atomic creation with
  symlink rejection. All files get 0o600 permissions.

- **Billing cost notice**: Searches spanning more than 30 days now show a
  notice that additional costs may apply (data older than 30 days is not
  included in the base subscription). The notice includes the exact
  `limacharlie search estimate` command to check costs before running.

- **Validate/estimate exit codes**: `search validate` and `search estimate`
  now exit with code 1 when the server returns an error (e.g. invalid query
  syntax). Previously they always exited 0 regardless of the response.

- **Validate/estimate table output**: Stats and estimatedPrice fields are now
  flattened into individual columns (e.g. `stats.bytesScanned`,
  `price.value`) instead of being shown as truncated `{N keys}` summaries.
  Machine-readable formats (JSON, YAML) preserve the original nested
  structure.

- **Structured search errors**: Search failures now raise `SearchError` with
  `query_id`, `region`, `oid`, and `query` attributes for easier troubleshooting.
  Error messages include these fields in bracket-formatted context:
  `"Search failed [query_id=q-123, region=9157798c50af372c, oid=..., query=...]"`.
  Long queries are truncated to 120 characters in the message but the full query
  is always available via the `query` attribute.

- **Region extraction**: The search region identifier (hex hash from the search
  URL) is automatically extracted and included in error messages.

- **Default search token expiry**: Search queries (`search run`, `search saved-run`)
  now automatically generate a 4-hour JWT token instead of the default ~1 hour.
  This prevents mid-query JWT expiry on long-running searches. The default can be
  overridden via the `--token-expiry` CLI flag or by setting
  `search_token_expiry_hours` in `~/.limacharlie`.

- **Human-readable table output**: Search results in table mode are now
  unwrapped - event rows are flattened into a single table with timestamps,
  stream type, routing metadata, and event data as columns. Stats are shown on
  stderr. Machine-readable formats pass through the raw API response unchanged.

### Authentication

- **On-disk JWT caching**: JWTs are now cached to disk at
  `~/.limacharlie_jwt_cache` so that repeated CLI invocations reuse the same
  token instead of generating a new one each time. This reduces the number of
  active JWTs, eliminates a ~100-200ms HTTP roundtrip per command, and lowers
  load on `jwt.limacharlie.io`. Cached tokens are reused until they are within
  10 minutes of expiry, then a fresh one is fetched and cached automatically.

  The cache works for both API key and OAuth authentication paths. Search
  commands (`search run`, `search saved-run`) also benefit: if the cached JWT
  has enough remaining TTL for the requested expiry (default 4 hours), it is
  reused instead of generating a new long-lived token.

  If the server rejects a cached JWT (401), it is automatically invalidated, a
  fresh token is fetched, cached, and the request is retried.

  **Cache file security:**
  - File permissions: 0o600 (owner-only read/write)
  - Atomic writes via tempfile + `os.replace` (no partial reads)
  - Symlink rejection on read and write paths (`O_NOFOLLOW` on Unix)
  - Cross-platform (Linux, macOS, Windows)

  **Disabling the cache:**

  There are three ways to disable JWT caching:

  1. Set the `LC_NO_JWT_CACHE` environment variable:
     ```bash
     LC_NO_JWT_CACHE=1 limacharlie sensors list
     ```

  2. Set `no_jwt_cache: true` in `~/.limacharlie`:
     ```yaml
     oid: my-org-id
     api_key: my-api-key
     no_jwt_cache: true
     ```

  3. Use ephemeral credentials mode (also disables config file):
     ```bash
     LC_EPHEMERAL_CREDS=1 LC_OID=... LC_API_KEY=... limacharlie sensors list
     ```

  **Debug logging:**

  Use `--debug` to see cache operations:
  ```
  $ limacharlie --debug sensors list
  2026-03-14 12:00:00Z: JWT cache: checking /home/user/.limacharlie_jwt_cache
  2026-03-14 12:00:00Z: JWT cache: hit, reusing cached token (expires in 2847s, 47m)
  ```

- **`auth get-token` command**: New command to generate JWT tokens with custom
  expiry for long-running operations. Supports `--hours` for expiry duration and
  `--format json` for metadata output (token, expiry timestamp, oid).

- **`Client.get_jwt()` SDK method**: New method to generate JWT tokens with
  custom expiry programmatically.

### Cases

- **Severity on case update**: `case update` now accepts `--severity` to set
  or change the severity level of an existing case.

### CLI

- **`--no-warnings` flag**: New global flag that suppresses all advisory
  warnings (billing cost notices, memory buffering hints, checkpoint
  suggestions, token expiry warnings). Does not suppress errors or result
  output. Also configurable via `no_warnings: true` in `~/.limacharlie`
  for CI/CD pipelines.

- **`-h` short flag for help**: The `-h` flag now works on all commands and
  subcommands (previously only `--help` was recognized). Added
  `context_settings={"help_option_names": ["-h", "--help"]}` to the root
  Click group which propagates to all subcommands.

- **`--debug` for all commands**: The `--debug`, `--debug-full`, and
  `--debug-curl` flags now work on all CLI commands. Previously several
  commands were not wiring `debug_fn` through to the SDK `Client`.

- **Search subcommand help text**: Added missing Click docstrings for
  `validate`, `estimate`, `saved-get`, `saved-create`, `saved-delete`,
  `saved-run`, and `checkpoint-show` commands.

- **Updated `--ai-help` for search**: Added output format documentation to
  `search run` explain text covering streaming vs buffered behavior,
  `--expand`, `--raw`, and memory guidance.

### Packaging

- **PyPI metadata**: Added project URLs (Documentation, Repository, Issues,
  Changelog, REST API Docs) so links render correctly on the PyPI page.
  Updated description to "Python SDK and CLI for the LimaCharlie endpoint
  detection and response platform".

- **Python 3.9-3.14 support**: Added PyPI classifiers for Python 3.9 through
  3.14. CI now runs distribution install checks on all supported versions
  (3.9, 3.10, 3.11, 3.12, 3.13, 3.14) in parallel.

- **PyPI classifiers**: Added classifiers for development status
  (Production/Stable), audience (Developers, System Administrators), and topic
  (Security, System Monitoring).

### Dependencies

- **orjson**: Added as a runtime dependency for ~3-10x faster JSON
  serialization/deserialization. Uses split environment markers for Python
  version compatibility:
  - Python 3.9: orjson 3.10.x (last series with 3.9 support, capped `<3.11`)
  - Python 3.10+: latest orjson (currently 3.11.x)
  Falls back to stdlib `json` if orjson cannot be installed on the platform.

### Configuration

- **`get_config_value()` function**: New config helper for reading arbitrary
  config keys with environment-aware lookup.

- **Per-process config caching**: `load_config()` now caches its result for the
  process lifetime, avoiding repeated YAML parsing when multiple subsystems
  read the config file.

- **Cross-platform `save_config()`**: Config file writes now use a shared
  cross-platform `atomic_write` helper, fixing an existing bug on Windows where
  the Unix-only `os.chown` call would fail.

## 5.0.9 - March 13, 2026

- Add info severity level to cases CLI and SDK (#246).
- Add AI session lifecycle management and usage tracking (#245).

## 5.0.8 - March 12, 2026

- Clarify `key` vs `json_key` in installation key help for AI guidance (#244).

## 5.0.7 - March 11, 2026

- Update `ext-ticketing` references to `ext-cases` (#243).

## 5.0.6 - March 11, 2026

- Follow pagination tokens in search SDK to return all result pages (#242).

## 5.0.5 - March 10, 2026

- Rename ticket to case in SDK and CLI (#241).

## 5.0.4 - March 10, 2026

- Fix `auth whoami` without OID - now falls back to "-" instead of erroring (#240).

## 5.0.3 - March 10, 2026

- Add `--check-perm` and `--show-perms` flags to `auth whoami` (#239).
- Add `--data` option to `ai start-session` command (#238).
- Fix: don't send null data in metadata-only hive set requests (#236).
- Support full detection object in case create and detection add (#235).
- Fix `org list` to auto-paginate and return all results (#234).
- Fix help topic fallthrough, whoami output, and sync debug logging (#233).
- Fix enable/disable to preserve existing metadata (#232).
- Add enable/disable commands for Hive records (#231).
- Add `--sid` filter to case list for cross-detection sensor search (#230).
- Add case CLI commands for SOC case management (#224).
- Add AI session creation via ai_agent Hive definitions (#229).
- Fix incorrect LCQL syntax in search help, examples, and tests.
- Clean up CLI docstrings and standardize SDK documentation (#225).

## 5.0.2 - February 27, 2026

- Add `--use` flag to `org create` (#223).
- Add `dr convert-rules` CLI command for mass rule conversion (#220).
- Switch from TestPyPI to PyPI (#221).

## 5.0.1 - February 26, 2026

- Bump version to 5.0.1 for release (#218).
- Add `installation-key get` CLI command (#217).
- Fix incorrect location names in org create CLI help (#216).
- Update cloudbuild-pr image (#215).
- Add PyPI publishing via GitHub Actions (#214).
- Show web app URL after org create (#219).

## 5.0.0 - February 25, 2026

Complete rewrite of the CLI and SDK. This is a major release with breaking
changes.

### CLI Rewrite

- **Click framework**: The CLI has been rewritten from scratch using Click,
  replacing the legacy argparse-based implementation. All commands now follow a
  consistent `limacharlie <noun> <verb>` pattern across 50+ command groups.

- **Modular command architecture**: Each command group lives in its own module
  under `limacharlie/commands/`. Commands are auto-discovered and registered
  at startup.

- **Global option hoisting**: Options like `--output`, `--filter`, `--wide`,
  and `--oid` can appear anywhere on the command line, not just before the
  subcommand.

- **Smart output formatting**: New unified output system supporting JSON, YAML,
  CSV, table, and JSONL formats. TTY output defaults to tables with smart
  column truncation; piped output defaults to JSON. Use `--wide` to disable
  truncation, `--filter` for JMESPath expressions, and `--fields` for column
  selection.

- **Columnar tables for nested data**: Dict-of-dicts API responses are now
  rendered as columnar tables instead of key/JSON pairs.

- **Unwrapped API responses**: The SDK strips useless wrapper keys from API
  responses (e.g. `{"sensors": {...}}` returns the inner dict directly).

### Authentication

- **OAuth login**: `limacharlie auth login --oauth` opens a browser for Google
  or Microsoft authentication with MFA/2FA support. Use `--no-browser` for
  headless environments. Tokens are automatically refreshed on expiry.

- **Account signup**: `limacharlie auth signup` provides a full self-service
  onboarding flow (OAuth, account creation, organization setup).

- **Named environments**: The credential file (`~/.limacharlie`) now supports
  multiple named environments for multi-org workflows. Switch with
  `limacharlie auth use-env <name>`.

- **Early OID validation**: Missing organization ID is detected before any API
  call with an actionable error instead of a confusing "unknown api key"
  message.

- **Credential resolution order**: Explicit parameters, then environment
  variables (`LC_OID`, `LC_API_KEY`, `LC_UID`, `LC_CURRENT_ENV`), then named
  environment from config, then default credentials. New `LC_CREDS_FILE` and
  `LC_EPHEMERAL_CREDS` variables for CI/CD use.

### New SDK

- **New `Client` class** (`limacharlie/client.py`): Redesigned HTTP client with
  built-in JWT generation/refresh, exponential backoff retry, rate limit
  handling, and request debugging (`--debug`).

- **30+ SDK modules** under `limacharlie/sdk/`: Clean, composable interfaces
  covering the full LimaCharlie API surface, including: `organization`,
  `sensor`, `dr_rules`, `fp_rules`, `hive`, `search`, `insight`, `spout`,
  `firehose`, `artifacts`, `payloads`, `outputs`, `extensions`, `users`,
  `groups`, `api_keys`, `billing`, `ai`, `investigations`, `jobs`, `yara`,
  `configs`, `downloads`, `replay`, `integrity`, `exfil`, `logging_rules`,
  `installation_keys`, `arl`, `usp`.

- **Custom exception hierarchy**: All errors inherit from `LimaCharlieError`
  with meaningful exit codes (0=success, 1=general, 2=auth, 3=not found,
  4=validation, 5=rate limit) and actionable suggestion messages.

### AI-First Discoverability

- **`--ai-help` flag**: Available on every command and command group. Generates
  compact markdown with purpose, patterns, examples, and data structures,
  designed for LLM consumption. Replaces the old `--explain` flag.

- **`limacharlie discover`**: Lists all commands grouped by use-case profiles
  (sensor management, detection engineering, historical data, live
  investigation, threat response, fleet management, platform admin).

- **`limacharlie help <topic>`**: Inline help topics for LCQL, D&R rules, hive
  concepts, and more.

### New Commands

- `auth` - Login, logout, signup, whoami, environment management.
- `org` - Organization info, stats, URLs, config, errors, MITRE coverage,
  schema inspection, creation/deletion.
- `sensor` - List (with `--online` and `--selector` filters), get, delete,
  upgrade, export, dump, sweep, wait-online.
- `rule` / `fp` - D&R and false-positive rule CRUD, validation, testing,
  replay, import/export.
- `hive` / `secret` / `lookup` / `playbook` / `sop` - Generic and shortcut
  hive operations with validation.
- `task` - Sensor tasking including reliable task queues.
- `stream` - Real-time event, detection, and audit streaming (WebSocket and
  legacy TCP/TLS firehose).
- `search` - LCQL queries with estimation, validation, streaming, interactive
  REPL, and saved query management.
- `event` / `detection` / `audit` - Event inspection, detection browsing, audit
  log listing.
- `ioc` - IOC search, batch search, enrichment, host queries.
- `tag` - Individual and bulk tag operations.
- `endpoint-policy` - Network isolation, boot integrity sealing, status.
- `investigation` - Investigation management with automatic expansion.
- `ai` - LLM-powered rule, detection, response, and query generation.
- `extension` - Extension subscription, configuration, schema inspection.
- `download` - Sensor installer and adapter binary downloads.
- `output` / `artifact` / `payload` - Output integrations, artifact management,
  payload management.
- `user` / `group` / `api-key` - User, group, and API key management.
- `installation-key` / `ingestion-key` - Deployment key management.
- `external-adapter` / `cloud-adapter` / `cloud-sensor` - Adapter and cloud
  sensor configuration.
- `billing` - Billing status and invoicing.
- `yara` - YARA rule scanning.
- `replay` - Rule replay operations.
- `integrity` / `exfil` / `logging` - Integrity monitoring, exfiltration
  prevention, log collection rules.
- `sync` - Infrastructure-as-Code pull/push/diff.
- `job` / `spotcheck` / `arl` / `usp` / `note` / `schema` - Additional
  management commands.

### Sync Changes

- The sync system now uses the `ext-infrastructure` extension exclusively.
- Legacy `--rules` and `--fps` flags are replaced with hive-based flags
  (`--hive-dr-general`, `--hive-fp`, etc.).
- Version 3 configuration format with hive-based resource organization.

### Testing

- 60+ unit test files and 30+ integration test files covering all command
  groups, SDK modules, config management, output formatting, and OAuth flows.
- Comprehensive HTTP contract tests validating SDK methods against the Go
  backend API.

### Packaging

- Migrated from `setup.py` to `pyproject.toml`.
- Added type annotations and a `py.typed` marker.
- Minimum Python version: 3.9.
- New dependencies: `click>=8.0`, `jmespath`.
- Entry point changed to `limacharlie.cli:main`.

### Breaking Changes

- The legacy `Manager`, `Sensor`, and `Spout` classes have been replaced by the
  new SDK modules.
- CLI entry point moved from `limacharlie.__main__:main` to
  `limacharlie.cli:main`.
- `limacharlie login` is now `limacharlie auth login`.
- `--explain` renamed to `--ai-help`.
- `adapter` command split into `external-adapter` and `cloud-adapter`.
- `net-policy` renamed to `endpoint-policy`.
- `sensor online` removed; use `sensor list --online` instead.
- Sync flags `--rules`/`--fps` removed; use `--hive-dr-general`/`--hive-fp`.
- API responses are unwrapped by default (wrapper keys stripped).
- Configuration file format extended with named environments and OAuth token
  storage.

## 4.11.3 - January 15, 2026

- Internal packaging fix.

## 4.11.2 - January 13, 2026

- Add support for `external_adapter` hive in the SDK and CLI.

  The `external_adapter` hive stores configurations for external adapters that
  ingest non-endpoint telemetry data (Windows Event Logs, syslog, cloud service
  logs, etc.) into LimaCharlie.

  **New CLI flag:**

  - `--hive-external-adapter` - Sync external adapter configurations

  **Example CLI usage:**

  ```bash
  # Fetch external adapter configs
  limacharlie configs fetch --hive-external-adapter

  # Push external adapter configs
  limacharlie configs push --hive-external-adapter

  # Sync all hives including external_adapter
  limacharlie configs push --all
  ```

  **Example YAML configuration:**

  ```yaml
  hives:
    external_adapter:
      wel_dhcp:
        data:
          sensor_type: wel
          wel:
            client_options:
              platform: windows
              sensor_seed_key: wel-dhcp
              hostname: dhcp-server-01
              identity:
                oid: <org-id>
                installation_key: <installation-key>
            write_timeout_sec: 30
            evt_sources: "DhcpAdminEvents:'*'"
  ```

## 4.11.1 - January 12, 2026

- Add support for `model` and `ai_agent` hives in the SDK and CLI.

  **New CLI flags:**

  - `--hive-model` - Sync model configurations
  - `--hive-ai-agent` - Sync AI agent configurations

  **Example CLI usage:**

  ```bash
  # Fetch model and AI agent configs
  limacharlie configs fetch --hive-model --hive-ai-agent

  # Push model and AI agent configs
  limacharlie configs push --hive-model --hive-ai-agent
  ```

## 4.11.0 - December 19, 2025

- Add SDK methods and CLI commands for the new Search API.

  The Search API allows executing powerful queries against your organization's
  telemetry data (events, detections, audit logs) with automatic pagination
  support.

  **New SDK methods on Manager class:**

  - `validateSearch()` - Validate a query and get estimated pricing before
    execution.
  - `initiateSearch()` - Start a search query and get a query ID.
  - `pollSearchResults()` - Poll for results with pagination token support.
  - `executeSearch()` - High-level method that returns a generator yielding
    results with automatic pagination handling.
  - `cancelSearch()` - Cancel a running search query.

  **Example SDK usage:**

  ```python
  from limacharlie import Manager
  import time

  man = Manager()

  # Define time range
  end_time = int(time.time())
  start_time = end_time - 3600  # 1 hour ago

  # Execute search - returns a generator that automatically handles pagination
  for result in man.executeSearch(
      query="event_type = NETWORK_CONNECTIONS",
      start_time=start_time,
      end_time=end_time,
      stream='event'
  ):
      print(result)
  ```

  **New CLI commands:**

  - `limacharlie search-api validate` - Validate a query and see estimated cost.
  - `limacharlie search-api execute` - Execute a search with automatic pagination.

  The CLI supports flexible time formats including relative times (`now-1h`,
  `now-7d`), ISO dates, and Unix timestamps. Output can be written to JSONL
  or CSV files.

  **Example CLI usage:**

  ```bash
  # Validate a query
  limacharlie search-api validate \
    --query "event_type = NEW_PROCESS" \
    --start "now-1h" \
    --end "now"

  # Execute search and export to CSV
  limacharlie search-api execute \
    --query "event_type = DETECTION" \
    --start "now-24h" \
    --end "now" \
    --output-file detections.csv
  ```

  For more details, see the [Search API documentation](docs/SEARCH_API.md).

- Add support for Hive record validation API endpoint.

  The new `validate()` method on both `Hive` and `HiveRecord` classes allows
  dry-run validation of Hive records without storing them. This helps prevent
  invalid configurations from being committed.

  Example usage:
  ```python
  # Validate a record before setting it
  result = hive.validate(record)
  if 'error' not in result:
      # Safe to proceed with setting the record
      hive.set(record)
  ```

  Also adds `validate` action to the CLI:
  ```bash
  limacharlie hive validate <hive_name> -k <key> -d <data_file>
  ```

- Add new general `--debug-request` CLI flag.

  When this flag is used, CLI will output additional debugging information,
  including cURL commands which can be used to reproduce underlying requests
  made by the CLI.

  Keep in mind that this output can contain secrets (JWT authentication token)
  so be careful how you use it and where and how you share the output of the
  command when this flag is used.

  Example usage:

  ```bash
  limacharlie --debug-request query  --query "-1m | plat == linux | * | event/DOMAIN_NAME contains 'akamai'" --pretty
  ```

- Various improvements in the `limacharlie query` command, including support
  for colors in the interactive and non-interactive mode when using `--pretty`
  flag.

  Colors can use be disabled using `NO_COLOR=1` environment variable.

- The library now depenends on two additional dependencies - `pygments`,
  `rich`.

- Add support for new `--labs` and `--force-replay-url` argument to the
  `limacharlie query` command.

  This flag enables some functionality which is experimental. As such, users
  should not depend on it since there are no gurantees in terms of API stability,
  performance, user experience, etc. It can get changed or removed at any point
  without any prior notice.

  Example usage:

  ```bash
  limacharlie ---query "-1m | plat == linux | * | event/DOMAIN_NAME contains 'akamai'" --labs --force-replay-url=https://0651b4f82df0a29c.replay.limacharlie.io
  ```


## 4.9.13 - February 24, 2025

- Fix Docker image build.

- Docker image has been updated to be based on top of `python:3.12-slim`.

- Docker images are now versioned. In addition to the `latest` tag, new version
  specific tags will be available going forward, starting with this release.

  For example:

  * `refractionpoint/limacharlie:latest` -> Always points to the latest release.
  * `refractionpoint/limacharlie:4.9.13` -> Release version 4.9.13.

## 4.9.12 - February 21, 2025

- Add `whoami` alias for `who` command.

- Fix a possible race condition when writting credentials to `~/.limacharlie` file on disk.

- Add a new global `--debug` option. When this option is set and CLI command throws
  an exception, traceback will be printed to standard error.

- Add new `limacharlie users invite` command for inviting user(s) to LimaCharlie.

  **Example usage**

  Invite a single user:

  ```bash
  $ limacharlie users invite --email=test1@example.com
  ```

  Invite multiple users:

  ```bash
  $ limacharlie users invite --email=test1@example.com,test@example.com
  ```

  Invite multiple users (new line delimited entries in a file):

  ```
  $ cat users_to_invite.txt
  tomaz+test1@example.com
  tomaz+test2@example.com
  tomaz+test3@example.com
  tomaz+test4@example.com

  $ limacharlie users invite --file=users_to_invite.txt
  ```

  The corresponing API operations operates in the context of the user which means you need to specify a user scoped API key + UID when using `limacharlie login`.

  For more information, see https://docs.limacharlie.io/apidocs/introduction#getting-a-jwt.
