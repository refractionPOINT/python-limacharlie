# Workflows v2

Use a Python project to build and test an immutable package. A candidate
selects the package and profile bindings for an organization. A separate,
reviewed policy controls what may run. The v2 commands replace the earlier
experimental inline-source commands and files.

## Build and test offline

Obtain the native `workflow-tool` binary and its platform manifest from the
toolchain distributor, and the SHA-256 of that manifest from a source you
trust independently of those files. Use a POSIX host and a trusted local
CPython 3.13 installation outside the project. There is no PATH search,
automatic download, account lookup or hosted fallback.

```bash
limacharlie workflow tool install --binary "$BINARY" --manifest "$MANIFEST" \
  --sha256 "$TRUSTED_SHA256" --python /usr/bin/python3.13
limacharlie workflow tool verify
limacharlie workflow template list
limacharlie workflow init demo --template decision@1
limacharlie workflow lock --project demo
limacharlie workflow validate --project demo --locked
limacharlie workflow stubs --project demo --out demo/workflow_types.pyi
limacharlie workflow build --project demo --locked --out demo.json
limacharlie workflow digest --package demo.json
limacharlie --output json workflow test --package demo.json --junit report.xml
limacharlie workflow simulate --package demo.json --case decision/then
```

The platform manifest is the canonical (RFC 8785) JSON object with exactly
`platform` (for example `linux-amd64`), `version` (`1.0.0`), the binary's
`sha256` and `pins` conforming to `limacharlie --output json workflow schema
Lock`. Its bytes must match `--sha256` exactly. Before running anything, the
SDK checks the platform, the binary digest and that the compiler and catalog
pins equal the ones embedded in this SDK. The manifest names no paths and
nothing in it is executed.

`--python` is your own choice and is not covered by the distributor's digest.
Choose an absolute path in a trusted Python installation, including its
shared libraries and standard library. The digest covers only the interpreter
executable. Changes to a shared `libpython` or Python modules can change
compiler behavior even when that digest matches.

The SDK resolves links on installation. It checks that the resolved executable
and its parent directories belong to you or root. The executable must have
execute permission. Group or public write permission is refused except on
sticky directories such as `/tmp`, where each child is also checked. The SDK
repeats these checks before use and rejects a redirected path.
It runs the interpreter once with `-I -S`, in an empty private
directory and with no environment, to confirm CPython 3.13. The resolved
path, SHA-256 and version are kept in a private receipt next to the verified
manifest under `~/.limacharlie.d/workflow-tool`. Every later command rechecks
the receipt and the digests of the executable and the interpreter, and
refuses a change. `tool verify` also repeats the version check. Run
`tool install` again after upgrading Python. A failed install keeps the
previous working installation. `tool verify` reports the distributor values
(`manifest_sha256`, `sha256`, `platform`, compiler and catalog digests)
separately from the local `python` values. A hash supplied by a project does
not establish trust.

Use `--template-sha256` with a digest from `template list` to check the
starter files before creation. The default project includes an async
`@workflow` function, closed JSON schemas and a version 2 suite with both
branch outcomes. The compiler parses source without importing it. Use
literal step IDs and aliases and the named operations on `Flow`. Generate
`ProjectFlow`, `Inputs`, `Config` and `Outputs` hints with `stubs` after
editing schemas or aliases. The compiler checks the supported syntax.

Use `init sample --template activity@1` to separate an ordinary Python
decision helper from its activity entry point. For trusted code only, run
`python3.13 -m pytest tests/test_classify.py` inside that example with
pytest installed. This executes Python directly and only checks the helper.
Package tests that require an unavailable isolated runtime report
`isolated_runtime_unavailable`. Local test results never satisfy a hosted gate.

### Project inputs and outputs

- `workflow.toml` declares the entry, runtime, target, include patterns,
  schemas, suite and capabilities. Use narrow project-relative POSIX paths.
  Hidden files, deployments, captures, caches, builds and wheel stores are
  excluded. Links, path escapes and case collisions are refused. Inspect the
  source list before publishing. Keep credentials and generated bundles out
  of included files.
- Use static `pyproject.toml` dependencies and a single-target
  `pylock.toml` version 1.0 with sorted normalized package names, versions,
  dependency references and one compatible wheel per package. Each wheel
  needs its basename, size and `hashes.sha256`. Supply `--wheels-dir DIR`
  for projects with wheels. No source builds, markers, extras or URL
  dependencies are resolved. `vendor --project demo --wheels-dir DIR --out NEW`
  copies the verified closure to a new directory.
- `lock` records exact dependency inputs and installed runtime, compiler,
  catalog and adapter pins in `workflow.lock`. Validation and builds always
  enforce the lock. Commit both lock files. Keep source bytes unchanged
  across systems, including line endings.
- `build` writes a Bundle containing exact source, suite, plan, source map
  and lock blobs. The artifact ID is SHA-256 over the RFC 8785 manifest.
  Wheel bytes travel separately. The project blob is the exact
  `workflow.toml`. The tree blob is the canonical manifest source array,
  sorted by UTF-8 path. Identical bytes share one upload slot across kinds.
- `test` uses the packaged suite. Select `--case SUITE/CASE` for diagnosis
  or pass `--suite FILE` to `simulate` for a working suite. JSON includes
  diagnostics with source spans when available. JUnit omits private values.
  Refusals and unsuccessful reports return a nonzero exit status.
- `replay --package demo.json --evidence export.json [--candidate next.json]`
  compares a baseline and optional candidate offline. It refuses mismatched
  artifacts and incomplete exports.

```python
from limacharlie.workflow import WorkflowProject

project = WorkflowProject("demo")
result = project.build()
if result["ok"]:
    report = project.test(result["package"])
    assert report["ok"], report["diagnostics"]
```

## Compile a source upload on the service

`workflow authoring catalog` (SDK `get_authoring_catalog`) returns complete
starter files, including both lock files and the suite, with the currently
supported runtime, compiler and adapter pins. File values are exact base64
bytes. The client checks the lock pins and dependency-file hashes before
returning a catalog. Reading the catalog requires `workflow.get`.

For hosted source compilation, use `uploads create` with the exact source,
project, source-tree, lock, suite and wheel inventory, and upload the bytes to
the returned create-only slots. Omit plan and source-map associations: the
service generates those in two isolated compilations. Submit the completed
upload with `builds compile --file compile.json --wait 120` (SDK
`compile_project`). Use `workflow schema compile_project` for the request
shape. `base_artifact_sha256` can identify a same-organization package whose
retained wheels exactly match the new lock; it does not relax verification.
Compilation requires `workflow.get` and `workflow.set`.

The command returns a build receipt. `--wait` polls `builds get`; it does not
resubmit compilation. An uncertain submission remains uncertain until the
service can reconcile it. A completed build supplies the artifact digest for
`package download`. It does not save a candidate, approve a release or alter
policy. The offline `build` and verified `package publish` path remains
available when you already have a compiled bundle.

After a hosted package test finishes, `builds report --build-id ID` returns
bounded authored and bound case results, with step offsets and continuation
cursors. Reports omit input and output values and expire after 90 days.
`release details --release-sha256 HASH --expected-revision REVISION` reads the
frozen profile, configuration, binding projections and current review gate.
Use the revision from a fresh release read; refresh when the service reports
a conflict. These two reads require both `workflow.get` and
`workflow_policy.get`. SDK `pages` follows their opaque cursors; a cursor
expires after ten minutes, so restart the read if it expires.

## Publish and authorize separately

Put `--oid "$OID"` and `--output json` before `workflow` on hosted commands.
Use a principal with the listed permissions. Save private output in a
protected directory and avoid logging signed URLs, evidence or inputs.

Workflows API calls, Workflows Hive reads and writes, sync with any Workflows
hive selected, and signed uploads require direct network access. These
requests ignore `HTTPS_PROXY` and `HTTP_PROXY` and never follow redirects.
Allow direct access to the API and your configured upload origin.

1. Configure the exact trusted HTTPS origin in `WORKFLOWS_UPLOAD_ORIGIN`
   and first path segment in `WORKFLOWS_UPLOAD_BUCKET`. For a local stack
   only, set `WORKFLOWS_LOCAL_UPLOAD_ORIGIN=scheme://host:port` instead.
   `package publish --file demo.json --idempotency-key "$KEY" --wait 60`
   uploads verified bytes without forwarding API credentials or following
   redirects. Use `--wheels-dir` for locked wheels. To resume an interrupted
   upload, use the identical package and key while the slots are valid. A
   412 for a validated create-only slot means the object already exists.
   The SDK continues to the remaining slots and submits the build. The
   service must verify object ownership, generation, size and digest before
   accepting any content. A 202 response only acknowledges submission.
   Resume with `builds get --build-id "$BUILD"`
   and compare the completed artifact digest with `digest`. Run hosted
   `package test` separately when required. Its request file contains
   `artifact_sha256`, `idempotency_key`, optional non-secret `config`, and
   optional `children` mapping declared aliases to exact child release IDs.
   Omitted configuration and children mean empty objects. The service runs
   the authored suite and tests the supplied binding separately; both must
   pass. Changing configuration or a child release requires a matching test
   proof. Do not put credentials in configuration.
2. `save demo --artifact-sha256 "$HASH" --bindings-file profiles.json --etag 0 --expected-version ''`
   creates a candidate with `workflow.set`. For the decision example use
   `{"default":{}}` as the profiles document. For edits read `get demo`
   and supply both `sys_mtd.etag` and `sys_mtd.write_version` from that read.
   Profiles contain non-secret config and
   references. Native adapters need no mutable connection entry.
3. Read `policy get demo` from Hive. Use the current etag or `"0"` for
   confirmed absence. Retain the matching write version, or an empty string
   for creation. `release prepare --file proposal.json --out prepared.json`
   takes the workflow, profile, artifact_sha256, policy_etag, full
   proposed_policy without version or pins, and a stable idempotency_key.
   Inspect the proposed grants, proof and blockers. Preparation writes no policy.
4. Reviewers find releases waiting for them with `review list` (optionally
   `--workflow demo`; `--state approved|denied|revoked` for decided ones).
   Items are newest first and show the revision, author, blockers and
   `can_review` (false for the author, contributors and API keys).
   For review use `review decide` with the exact release, proof, decision
   and expected revision. After review prepare again with a new key and
   current policy etag. The same immutable release can have a fresh CAS
   base. Never take a historical etag from `release get` for a policy write.
5. Review the entire fresh file, including pause state and limits. Apply
   `policy pin --file prepared.json --etag "$ETAG" --expected-version "$VERSION"` with
   `workflow_policy.get`, `workflow_policy.set` and applicable `secret.get`
   permissions. The SDK verifies readiness, proof, revision and pins and
   submits one conditional Hive data write. Metadata is preserved. Retain
   the committing `{record_id,etag,write_version}` receipt and use its etag
   for `release reconcile` with the prepared release ID.
   A staged release blocked only by `not_active` can be pinned once the
   proof and review checks pass. Refresh and re-evaluate on conflict.
   Verify the result with `release current --workflow demo`.
6. Start explicitly with `run start --workflow demo --inputs-file event.json
   --idempotency-key "$RUN_KEY"`. Follow the receipt with `run get`,
   `run jobs` and `run events`. An approval is bound to its approval ID,
   exact job, step, scope path, attempt, intent hash and observed revision.
   Review outstanding obligations before recovery. Reconcile unknown
   effects with evidence before attempting more work.

If a job shows a `sensor_quota` or `ticket_pair` hold in
`held_reservation`, check the destination and record what you found.
Use a signed-in human account with `workflow.run.get`, `workflow.approve`
and `workflow.exec`. Submit `run reconcile` with the exact job occurrence,
effect ID, current revision, a fresh idempotency key,
`outcome="release_reservation"` and a nonblank `evidence_ref` pointing to
that record. Keep credentials and message contents out of the reference.

This records who released the hold and allows a later change to be planned
and approved separately. The original outcome stays unknown. Releasing
the hold neither retries the operation nor resumes the run. If a receipt
has since arrived, refresh the job and use `lookup` instead.

Candidate and policy deletes also require the observed etag and version.
An equal-content edit still changes the version. A missing version on an older
record or server must be resolved before a guarded write; there is no unguarded
fallback. `write_version_mismatch` means refresh and review again;
`write_version_unsupported` means the server cannot honor the guard.
`outcome_unknown` preserves uncertainty and supplies no ownership receipt.
Reading matching content afterward does not prove which caller committed it.
Do not automatically repeat that write or use the read as rollback authority.

Only an explicit 401 on a JWT-authenticated request allows one refresh and
resend. Keep the key and exact request together. A connection failure before
sending returns `unavailable`. On an uncertain outcome check current state
before resubmitting the original request. A changed command needs a different key. A 409 can indicate a
revision conflict, incomplete result or unknown outcome. The SDK exposes
`WorkflowsError` with the status and available reason and retry guidance.

## Operator reference

- For workflow candidates use `list`, `get NAME`, `save` and `delete NAME`.
  The `policy`, `connection`, `library` and `table` groups have `list`, `get`
  and `delete`. For the last three use `set NAME --file DATA --etag ETAG`.
  Hive deletes have no etag precondition. See [Hive permissions and
  opt-in sync](infrastructure.md). Shared table rows use `records search`
  and `records change` with an empty etag for creation only.
- Selecting any Workflows hive for `sync push` requires unique string keys
  and forbids YAML aliases and merges throughout the file and every include.
  Use a separate alias-free Workflows file if other sections rely on aliases.
- Candidate config and library content follow the same credential checks
  on direct saves and selected sync pushes. Use numbers for settings such
  as `max_tokens` and `token_count` and booleans for `oauth_enabled`.
  Credential fields such as `password_value` or `secret_key` cannot hold
  numbers either. A sensitive subtree such as `secret_rotation` may contain
  typed settings, but cannot carry nonempty strings. Neither record accepts
  JSON null. Config reserves policy names and rejects embedded authorization
  values. Library content can describe a canvas edge with `source` and
  `target`, but cannot embed a retired workflow document.
- `release current --workflow demo` (SDK `get_current_release(workflow="demo")`)
  needs `workflow_policy.get`. It reads the matching prepared release with
  the live policy and etag, even when paused or blocked. The lookup succeeds
  in either state. Check the state and blockers before starting a run.
  No prepared match returns `not_found`. A concurrent selection change can
  return `conflict`. Use the server-issued release and binding digests as
  opaque IDs. `release get` by digest returns the original policy and etag.
- For artifact distribution, use `package export` as the source principal
  with an explicit target. Use `package import` as the target principal
  with the same artifact hash, source OID and issued transfer ID. Check
  `package transfer` for progress. `package download --artifact-sha256 HASH
  --out bundle.json` retrieves a verified source bundle.
- Live `connection check`, `reads preview`, `reads open` and `reads sample`
  require explicit `--consent`. A draft session is bound to a candidate,
  approved release and operator. Respect approved aliases and projections.
  Close the session with its current revision. Offline tests never open one.
- `webhook sign NAME --secret-file KEY --delivery-id ID --file INPUT`
  signs exact object bytes locally for the explicit OID. The key file must
  contain the exact secret bytes. Do not append a newline. The CLI preserves
  every byte, including any trailing LF or CRLF. Protect the result
  and pass it to `webhook send --file FILE`. A callback requires an authorized
  principal matching the committed issuer, correlation and deadline.
- `run inspect` can return a 403 with a closed reason. For private exports
  use `evidence export`, `evidence status` and then `evidence download
  --export-id ID --out FILE` before expiry. The SDK verifies offsets,
  lengths and the whole-content hash. Replay, export and deletion require
  separate permissions. Use the same identity to create and read an export.
- Submit `run replay --run-id ID --idempotency-key KEY` once. If the state
  is `evaluating`, use `replays get --replay-id ID` with the same identity.
  A zero exit status while evaluating means the request succeeded. Wait
  for a terminal state before using the result. Keep revisions as opaque
  strings. States `matched`, `different`, `incomplete` and `nondeterministic`
  include a comparison with the same state. States `failed` and `timed_out`
  describe execution failures and have no comparison. The CLI exits 4 for
  incomplete, nondeterministic, failed or timed-out results.
- `budget get --period YYYY-MM [--workflow NAME]` reads an accounting month
  in UTC. Omit the workflow for the organization cap. Revision `"0"` and
  limit `"0"` mean unconfigured and still report actual use. Zero at any
  stored revision blocks starts. Both scopes apply. Send decimal strings
  to `budget set` with the observed expected_revision and a new command key.

## Hosted operations

Use `limacharlie --output json workflow schema OPERATION` for the complete
request schema, including references. Each command below takes `--file`
with a JSON object or `-` for stdin. Alternatively use field names as
hyphenated flags and `--FIELD-file` for JSON values. Duplicate fields are
rejected. Use `--out FILE` to save the private JSON response. This is
mandatory for `package upload`. Build and hosted test commands support
`--wait SECONDS` for bounded polling.

In Python construct `Workflows(org)` from `limacharlie.sdk.workflows` with
an authenticated `Organization`. Pass request fields as keyword arguments.
Use `service.pages("list_runs", workflow="demo", limit=50)` to follow
opaque cursors, with the same filters throughout. The CLI returns one page
and accepts `--cursor`. Preserve cursors until a page has no successor.
A page limit or repeated cursor raises an error.

| After `workflow` | SDK method | Request | HTTP response | Required access |
|---|---|---|---|---|
| `budget get` | `get_run_budget` | `GetRunBudgetRequest` | 200 `Budget` | `workflow_policy.get` |
| `budget set` | `set_run_budget` | `SetRunBudgetRequest` | 200 `Budget` | `workflow_policy.set` |
| `authoring catalog` | `get_authoring_catalog` | `GetAuthoringCatalogRequest` | 200 `AuthoringCatalog` | `workflow.get` |
| `builds compile` | `compile_project` | `CompileProjectRequest` | 202 `Build` | `workflow.get`, `workflow.set` |
| `builds report` | `get_build_report` | `GetBuildReportRequest` | 200 `BuildReport` | `workflow.get`, `workflow_policy.get` |
| `release details` | `get_release_details` | `GetReleaseDetailsRequest` | 200 `ReleaseDetails` | `workflow.get`, `workflow_policy.get` |
| `builds cancel` | `cancel_build` | `CancelBuildRequest` | 200 `Build` | `workflow.set` |
| `builds create` | `create_build` | `CreateBuildRequest` | 202 `Build` | `workflow.set` |
| `builds get` | `get_build` | `GetBuildRequest` | 200 `Build` | `workflow.get` |
| `callback` | `callback` | `CallbackRequest` | 200 `Delivery` | `workflow.exec` |
| `catalog` | `catalog` | `CatalogRequest` | 200 `Catalog` | `workflow.get` |
| `connection check` | `check_connection` | `CheckConnectionRequest` | 200 `Probe` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `evidence delete` | `delete_evidence` | `DeleteEvidenceRequest` | 200 `Capture` | `workflow.evidence.del` |
| `evidence export` | `export_evidence` | `ExportEvidenceRequest` | 202 `Export` | `workflow.evidence.export`, `workflow.evidence.get` |
| `evidence get` | `get_evidence` | `GetEvidenceRequest` | 200 `Capture` | `workflow.evidence.get` |
| `evidence read` | `read_export` | `ReadExportRequest` | 200 `ExportChunk` | `workflow.evidence.export`, `workflow.evidence.get` |
| `evidence search` | `search_evidence` | `SearchEvidenceRequest` | 200 `CapturePage` | `workflow.evidence.get` |
| `evidence status` | `get_export` | `GetExportRequest` | 200 `Export` | `workflow.evidence.export`, `workflow.evidence.get` |
| `monitors` | `list_monitors` | `ListMonitorsRequest` | 200 `Monitors` | `workflow.run.get` |
| `operations` | `operations` | `OperationsRequest` | 200 `Operations` | `workflow.run.get` |
| `package blob` | `get_blob` | `GetBlobRequest` | 200 `PackageChunk` | `workflow.get` |
| `package export` | `export_package` | `ExportPackageRequest` | 202 `Transfer` | `workflow.get`, `workflow.package.distribute` |
| `package get` | `get_package` | `GetPackageRequest` | 200 `Artifact` | `workflow.get` |
| `package import` | `import_package` | `ImportPackageRequest` | 202 `Transfer` | `workflow.set`, `workflow.package.distribute` |
| `package test` | `test_package` | `TestPackageRequest` | 202 `Build` | `workflow.get`, `workflow.set`, `workflow_policy.get` |
| `package transfer` | `get_transfer` | `GetTransferRequest` | 200 `Transfer` | `workflow.package.distribute` |
| `package upload` | `create_upload` | `CreateUploadRequest` | 200 `Upload` | `workflow.set` |
| `policy clear` | `clear_revocation` | `ClearRevocationRequest` | 200 `Fence` | `workflow.revoke` |
| `policy revoke` | `revoke` | `RevokeRequest` | 200 `Fence` | `workflow.revoke` |
| `reads close` | `close_read_session` | `CloseReadSessionRequest` | 200 `ReadSession` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads get` | `get_read_session` | `GetReadSessionRequest` | 200 `ReadSession` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads open` | `create_read_session` | `CreateReadSessionRequest` | 200 `ReadSession` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads preview` | `preview_read` | `PreviewReadRequest` | 200 `Sample` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `reads sample` | `draft_read` | `DraftReadRequest` | 200 `Sample` | `workflow.get`, `workflow_policy.get`, `workflow.exec`, `workflow.evidence.get` |
| `records change` | `change_record` | `ChangeRecordRequest` | 200 `RecordChange` | `workflow_policy.get`, `workflow_policy.set` |
| `records search` | `search_records` | `SearchRecordsRequest` | 200 `RecordPage` | `workflow_policy.get` |
| `release current` | `get_current_release` | `GetCurrentReleaseRequest` | 200 `Release` | `workflow_policy.get` |
| `release get` | `get_release` | `GetReleaseRequest` | 200 `Release` | `workflow_policy.get` |
| `release prepare` | `prepare_release` | `PrepareReleaseRequest` | 200 `Release` | `workflow_policy.set`, `workflow_policy.get`, `workflow.get` |
| `release reconcile` | `reconcile_release` | `ReconcileReleaseRequest` | 200 `Release` | `workflow_policy.set`, `workflow_policy.get` |
| `replays get` | `get_replay` | `GetReplayRequest` | 200 `Replay` | `workflow.get`, `workflow.evidence.get` |
| `review decide` | `add_review` | `AddReviewRequest` | 200 `Release` | `workflow.approve`, `workflow.get`, `workflow_policy.get` |
| `review list` | `list_releases` | `ListReleasesRequest` | 200 `ReleasePage` | `workflow.get`, `workflow_policy.get` |
| `run approval` | `get_approval` | `GetApprovalRequest` | 200 `ApprovalDetail` | `workflow.run.get`, `workflow.approve` |
| `run cancel` | `cancel_run` | `CancelRunRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.cancel` |
| `run decide` | `decide` | `DecideRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.approve` |
| `run events` | `list_events` | `ListEventsRequest` | 200 `EventPage` | `workflow.run.get` |
| `run get` | `get_run` | `GetRunRequest` | 200 `Run` | `workflow.run.get` |
| `run inspect` | `inspect_run` | `InspectRunRequest` | 200 `Inspection` | `workflow.run.get`, `workflow_policy.get`, `workflow.evidence.get` |
| `run jobs` | `list_jobs` | `ListJobsRequest` | 200 `JobPage` | `workflow.run.get` |
| `run observe` | `observe_runs` | `ObserveRunsRequest` | 200 `RunHealthPage` | `workflow.run.get` |
| `run list` | `list_runs` | `ListRunsRequest` | 200 `RunPage` | `workflow.run.get` |
| `run obligations` | `list_obligations` | `ListObligationsRequest` | 200 `ObligationPage` | `workflow.run.get` |
| `run reconcile` | `reconcile_run` | `ReconcileRunRequest` | 200 `Receipt` | `workflow.run.get`, `workflow.approve`, `workflow.exec` |
| `run recover` | `recover_run` | `RecoverRunRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.approve`, `workflow.exec` |
| `run replay` | `create_replay` | `CreateReplayRequest` | 202 `Replay` | `workflow.get`, `workflow.evidence.replay`, `workflow.evidence.get` |
| `run signal` | `signal_run` | `SignalRunRequest` | 202 `Receipt` | `workflow.run.get`, `workflow.exec` |
| `run start` | `start_run` | `StartRunRequest` | 202 `Receipt` | `workflow.exec` |
| `schedule get` | `get_schedule` | `GetScheduleRequest` | 200 `ScheduleStatus` | `workflow_policy.get` |
| `usage` | `run_usage` | `RunUsageRequest` | 200 `Usage` | `workflow_policy.get` |
| `webhook send` | `start_webhook_run` | `StartWebhookRunRequest` | 202 `Receipt` | Webhook HMAC |

### Release health coverage

`workflow run observe --file query.json` reads one page for an exact workflow,
release and half-open creation interval `[from_ms, until_ms)`. The interval is
limited to the retained health window. Use `Workflows.pages("observe_runs", ...)`
to follow the cursor; it checks the snapshot identity and duplicate run IDs.
Only the final page has `covered_through_ms == until_ms`; an intermediate page
has zero coverage. Do not use a partial page or a failed request as evidence of
a quiet, healthy release. The page counts top-level runs; child outcomes belong
to their parent result.
