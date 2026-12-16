"""Workflows commands for LimaCharlie CLI v2 (experimental).

``limacharlie workflow ...`` authors, publishes and runs Workflows:

  catalog -> write the source -> validate -> simulate -> save the source
  -> a policy writer pins its digest (policy set / policy pin) -> run start.

Sources are read and written as exact bytes: a file's content (final newline
included) is what is stored and what the digest covers. Nothing here writes a
policy as a side effect, derives a digest from what is stored, or retries a
write.
"""

from __future__ import annotations

import functools
import json
import os
import sys
from typing import Any, Callable

import click

from ..cli import pass_context
from ..client import Client
from ..config import resolve_credentials
from ..discovery import register_explain
from ..sdk._workflow_json import load_json
from ..errors import LimaCharlieError, ValidationError
from ..output import detect_output_format, format_output
from ..sdk.organization import Organization
from ..sdk.workflows import (
    Workflows,
    WorkflowsError,
    build_policy,
    decode_source,
    send_webhook,
    source_sha256,
    webhook_headers,
)
from ..sdk import workflows as _wf_mod
from ._output_helpers import command_output

# A well-formed answer that says "no" (invalid simulation, incompatible story):
# the CLI's validation exit code.
EXIT_REFUSED = 4

_STRUCTURED = ("json", "yaml", "toon", "jsonl")


# ---------------------------------------------------------------------------
# Explain texts
# ---------------------------------------------------------------------------

_EXPLAIN_GROUP = """\
Author, publish and run Workflows (experimental, available to selected
organizations). Local commands such as digest work without service access.

A workflow is two records under the same slug (^[a-z][a-z0-9_-]{0,63}$):

  - the source, hive `workflow`: the definition as JSON text, stored byte for
    byte, with up to 10 earlier exact sources kept as `revisions` (workflow
    save / get / list / revisions / rollback / delete);
  - the policy, hive `workflow_policy`: the SHA-256 of the exact source it
    approves and what the workflow may do (allow_manual, dr_rules, identity,
    http_hosts, extensions, connections, webhook_secret, allow_schedule,
    allow_subflow, organization_keys), plus optional governance, inspection, sharing, AI and
    private action settings. Use workflow policy set --help for all options.

The two have separate permissions on purpose. Saving a source never touches the
policy, and a changed source does not run until a policy writer pins its new
digest. Until then the approved source keeps running from `revisions`: the
runtime always runs exactly the source whose digest the policy pins. The digest
covers the file's exact bytes, final newline included: reformatting the JSON
changes it (`workflow digest` computes it locally). Credentials never go in a
source. Cross-organization steps name controller Secret references only.
Use workflow organizations lint, plan, status and retry to review them.

Authoring loop (steps 1-4 store and run nothing; they need workflow.set):

  1. limacharlie workflow catalog                       (actions, limits, an example)
  2. write the source file
  3. limacharlie workflow validate --file wf.json
  4. limacharlie workflow simulate --file wf.json --inputs-json '{...}' --mocks-file mocks.json
  5. limacharlie workflow save my-flow --file wf.json   (create; --etag to replace)
  6. a policy writer: limacharlie workflow policy set my-flow --source-file wf.json --allow-manual ...
     (or, for a new revision: workflow policy pin my-flow --source-file wf.json)
  7. limacharlie workflow run start my-flow --idempotency-key <your key> --inputs-json '{...}'

To go back to an earlier source: `workflow revisions my-flow`, then
`workflow rollback my-flow --sha256 <digest>` (it becomes the draft; a policy
writer pins it unless it is already the approved digest). `workflow run replay
<run_id>` re-simulates a run offline, optionally with a fixed source. A source
may declare `triggers` (webhook, schedule): a webhook also needs the policy's
webhook_secret, a schedule the policy's allow_schedule.

An exported story can be converted to a draft source with `workflow import-story`
(a draft only: review, validate and save it yourself).

Studio (where the catalog's `capabilities` announce them): `workflow test` runs
typed regression fixtures; `workflow impact` simulates up to 32 samples, from a
file or mapped locally from recent detections (--from-detections), and returns
counts only; `workflow review ...` discusses a revision (never pins it);
`workflow preflight` and `workflow stages check` report drift and staged
rollout readiness; `workflow operations` counts recent runs; `workflow run
recover` / `run signal` resume a failed run or feed a waiting signal step;
`workflow connection check` tests a granted connection. None of these is
retried automatically, and none prints an input, mock or output value.

`workflow usage` shows the month's run usage against the monthly run caps;
`workflow budget set` changes one cap, and `workflow budget plan / apply /
verify / report` manage declared caps across many organizations from a file.

`workflow answer` is what an `ai.ask` step's AI Session runs to answer its run,
once (run, step and one-time token from LC_WF_*; needs workflow.run.get).

Permissions: workflow.set (save, validate, simulate, catalog, import-story),
workflow.get / workflow.del (read / delete sources), workflow_policy.get / .set /
.del (policies), workflow.exec (start), workflow.run.get (read runs),
workflow.approve + workflow.run.get (approve / deny), workflow.cancel (cancel),
workflow.run.get + workflow.set (replay), workflow.run.get (usage), workflow.run.get +
workflow_policy.get + workflow_policy.set (budget set). Replacing or rolling back a source also
reads it (workflow.get).
"""

_EXPLAIN_CATALOG = """\
Print the authoring catalog: input types, every action a step can `use` with
its kind (control, read or write), description and fields, the limits (steps,
source bytes, input bytes) and an example workflow (literal JSON text). Needs
workflow.set.

  limacharlie workflow catalog
  limacharlie workflow catalog --example > example.json   (the example's exact bytes)
"""

_EXPLAIN_VALIDATE = """\
Compile a source without storing it. Prints the digest a policy must pin and the
step count, or the service's refusal. Needs workflow.set.

  limacharlie workflow validate --file wf.json
"""

_EXPLAIN_SIMULATE = """\
Dry-run a source. Nothing real happens: no action is sent, no secret is
resolved, no wait sleeps and nothing is stored. Each remote action uses the
output you mock for its step id; an approval step takes a mock of
{"decision": "approve"} or {"decision": "deny"}. A step without a mock blocks
the simulation (state: blocked). Exit code 4 when the state is `invalid`
(issues explain why). Inputs and mocks may hold sensitive values: they are never
logged. Needs workflow.set.

  limacharlie workflow simulate --file wf.json --inputs-json '{"sid": "..."}' \\
      --mocks-json '{"lookup": {"hostname": "h1"}, "review": {"decision": "approve"}}'
"""

_EXPLAIN_IMPORT = """\
Convert an exported story (its raw JSON) to a draft workflow source. Prints
`compatible`, the `issues` and, when compatible, the draft `source` and its
`sha256`. Nothing is saved, published or run: review the draft, then validate,
simulate and save it yourself. Exit code 4 when the story is not compatible.
Needs workflow.set.

  limacharlie workflow import-story --file story.json --source-out draft.json
"""

_EXPLAIN_DIGEST = """\
Print the SHA-256 of a source file's exact bytes: the digest a policy pins.
Local only (no API call).

  limacharlie workflow digest --file wf.json
"""

_EXPLAIN_LIST = """\
List the org's workflow sources with their digest, size and revision. Needs
workflow.get.
"""

_EXPLAIN_GET = """\
Read a workflow source. --source-out writes the exact stored bytes to a file
(no newline added); --source prints them to stdout. --revision <sha256> reads
one of the earlier sources the record keeps instead. Needs workflow.get.

  limacharlie workflow get my-flow --source-out wf.json
  limacharlie workflow get my-flow --revision <sha256> --source-out old.json
"""

_EXPLAIN_REVISIONS = """\
List the sources a workflow record holds, newest first: the current source
(current: true) and the earlier ones kept in `revisions`, each with its digest
and size. Compare a digest with the policy's sha256 to see which one runs.
Needs workflow.get.
"""

_EXPLAIN_ROLLBACK = """\
Restore an earlier source, byte for byte, as the workflow's draft: it becomes
the record's source and the current one moves into revisions. The policy is
not changed. If the restored digest is not the approved one, it runs only after
a policy writer reviews it (`workflow get --revision`) and pins it. Needs
workflow.get and workflow.set.

  limacharlie workflow rollback my-flow --sha256 <digest>
"""

_EXPLAIN_SAVE = """\
Store a source from a file's exact bytes. Without --etag the record is created
and the write is refused if it exists; with --etag (from `workflow get`) it
replaces that revision. Saving never writes the policy: the new digest runs only
after a policy writer pins it, and until then the approved source keeps running
from `revisions`. A replace keeps the earlier sources (at most 10, 512 KiB in
all, oldest dropped first, the approved one never dropped). When one has to be
dropped, the approved digest is read from the policy (workflow_policy.get) or
given with --approved-sha256. --no-revisions keeps no earlier source, and is
refused while the policy approves one of them. Needs workflow.set and, to
replace, workflow.get.

  limacharlie workflow save my-flow --file wf.json
  limacharlie workflow save my-flow --file wf.json --etag <etag>
"""

_EXPLAIN_DELETE = """\
Delete a workflow source (its policy is kept). Needs workflow.del and --confirm.
"""

_EXPLAIN_POLICY = """\
Manage a workflow's policy (hive `workflow_policy`, permissions
workflow_policy.get / .set / .del). The policy pins the SHA-256 of the exact
source it approves and lists what the workflow may do; everything absent is
denied. Pin a digest you computed from the file you reviewed (--source-file or
--sha256), never one read back from the org.
"""

_EXPLAIN_POLICY_SET = """\
Write a whole policy. Without --etag it is created and refused if it exists;
with --etag it replaces that revision whole (anything not given is denied).
The digest comes from --source-file (the exact bytes you reviewed) or --sha256.

  limacharlie workflow policy set my-flow --source-file wf.json --allow-manual \\
      --dr-rule general.register-device --identity hive://secret/inventory-key \\
      --http-host inventory.example.org --extension ext-cases/create_case

Connections (--connections-json / --connections-file) name the credentials HTTP
and connector steps may use; a source never holds one. At most 16:

  {"inventory": {"host": "inventory.example.org", "secret": "hive://secret/inv-token",
                 "kind": "bearer"},
   "crm": {"host": "api.example.com", "secret": "hive://secret/crm", "kind": "oauth2",
           "token_url": "https://auth.example.com/token"}}

kind is bearer (the secret is the raw token), basic (user:password), api_key (the
raw key; header names the HTTP header) or oauth2 (JSON {client_id, client_secret,
refresh_token}; token_url is required). Each host and token_url host must also
be an --http-host. --webhook-secret hive://secret/<name> is the HMAC key of the
source's webhook trigger; --allow-schedule lets its schedule trigger start runs;
--allow-subflow lets another workflow start it as a subflow.

Binding --identity, a connection's secret or --webhook-secret also needs access
to that secret. Repeat --organization-key hive://secret/<name> to grant
controller Secrets for other organizations. Creating or widening this grant
or approving another digest requires secret.get on all retained keys.
"""

_EXPLAIN_POLICY_PIN = """\
Approve a new source revision: change only the policy's digest, keep the rest.
The write is fenced by the policy's current revision (or --etag when given).

  limacharlie workflow policy pin my-flow --source-file wf.json
"""

_EXPLAIN_RUN_START = """\
Start a run of a published workflow. --idempotency-key is required and is your
own: if the answer is lost, run the same command again with the same key and
inputs to get the same run (the same key with other inputs is a conflict). The
start is sent once and never retried. Needs workflow.exec.

`run_budget_exceeded` means a monthly run cap (the organization's or the
workflow's) is reached: no run started. Do not repeat it; `workflow usage
--workflow <name>` shows the caps and when they reset, and `workflow budget
set` raises one.

  limacharlie workflow run start my-flow --idempotency-key enrollment-42 \\
      --inputs-json '{"sid": "...", "register": true}'
"""

_EXPLAIN_RUN_LIST = """\
List runs, newest first (50 per page). --state approval lists the runs waiting
for an approval. --workflow filters by name. --step finds runs that visited
a step, including finished runs. For a child step use parent.child.
--all follows every page. Needs workflow.run.get.
"""

_EXPLAIN_RUN_GET = """\
Read a run: its state, current step, pending approval (approval_id,
next_action), ordered events and, where available, a trace of each step (use,
state, reason, duration and output field names; no values). Needs
workflow.run.get.
"""

_EXPLAIN_RUN_REPLAY = """\
Show the run's recorded path on its original plan. Use workflow simulate
with sample inputs to try different responses.
--file must match the approved digest. The result omits outputs. Nothing
real happens: no action is sent, no secret is resolved, nothing is stored and
no run starts. Exit code 4 when the state is `invalid`. Needs workflow.run.get
and workflow.set.

  limacharlie workflow run replay <run_id> --file approved.json
"""

_EXPLAIN_WEBHOOK = """\
Signed webhooks start a workflow whose source declares "triggers":
{"webhook": true} and whose policy names a webhook_secret. The request carries
no LimaCharlie credential: POST /v1/workflows/<oid>/hooks/<workflow> with a JSON
object body (the inputs, at most 64 KiB) and the headers X-Workflow-Timestamp
(unix seconds, within 300 s of the service's clock), X-Workflow-Id (your id for
the delivery) and X-Workflow-Signature: the lowercase hex HMAC-SHA256, keyed
with the secret's raw content, of timestamp.oid.workflow.id.body.

  limacharlie workflow webhook sign my-flow --body-file in.json --secret-file key --id d-1
  limacharlie workflow webhook send my-flow --body-file in.json --secret-file key --id d-1

--secret-file is read byte for byte (write it with printf '%s', not echo). The
secret and the body are never printed. `send` is sent once: repeat it with the
same --id to learn the outcome of an uncertain delivery.
"""

_EXPLAIN_RUN_DECIDE = """\
Decide a run's pending approval. Read the run first (`workflow run get`) for the
step and approval_id; approval ids are single use. Sent once. Needs
workflow.approve and workflow.run.get.

  limacharlie workflow run approve <run_id> --step review --approval-id <id>
  limacharlie workflow run deny <run_id> --step review --approval-id <id>
"""

_EXPLAIN_RUN_CANCEL = """\
Cancel a run. A write already dispatched cannot be recalled: a run cancelled
during a write ends `unknown`, to reconcile externally. Needs workflow.cancel.
"""

for _path, _text in {
    "workflow": _EXPLAIN_GROUP,
    "workflow.catalog": _EXPLAIN_CATALOG,
    "workflow.validate": _EXPLAIN_VALIDATE,
    "workflow.simulate": _EXPLAIN_SIMULATE,
    "workflow.import-story": _EXPLAIN_IMPORT,
    "workflow.digest": _EXPLAIN_DIGEST,
    "workflow.list": _EXPLAIN_LIST,
    "workflow.get": _EXPLAIN_GET,
    "workflow.revisions": _EXPLAIN_REVISIONS,
    "workflow.rollback": _EXPLAIN_ROLLBACK,
    "workflow.save": _EXPLAIN_SAVE,
    "workflow.delete": _EXPLAIN_DELETE,
    "workflow.policy": _EXPLAIN_POLICY,
    "workflow.policy.set": _EXPLAIN_POLICY_SET,
    "workflow.policy.pin": _EXPLAIN_POLICY_PIN,
    "workflow.run.start": _EXPLAIN_RUN_START,
    "workflow.run.list": _EXPLAIN_RUN_LIST,
    "workflow.run.get": _EXPLAIN_RUN_GET,
    "workflow.run.replay": _EXPLAIN_RUN_REPLAY,
    "workflow.webhook": _EXPLAIN_WEBHOOK,
    "workflow.webhook.sign": _EXPLAIN_WEBHOOK,
    "workflow.webhook.send": _EXPLAIN_WEBHOOK,
    "workflow.run.approve": _EXPLAIN_RUN_DECIDE,
    "workflow.run.deny": _EXPLAIN_RUN_DECIDE,
    "workflow.run.cancel": _EXPLAIN_RUN_CANCEL,
}.items():
    register_explain(_path, _text)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_controller(ctx: click.Context) -> Organization:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return Organization(client)


def _get_workflows(ctx: click.Context) -> Workflows:
    return Workflows(_get_controller(ctx))


def _fmt(ctx: click.Context) -> str:
    return ctx.obj.output_format or detect_output_format()


def _error_document(exc: LimaCharlieError) -> dict[str, Any]:
    if isinstance(exc, WorkflowsError):
        return exc.to_dict()
    out: dict[str, Any] = {"error": exc.raw_message, "status": exc.status_code}
    code = getattr(exc, "error_code", None)
    if code:
        out["error_code"] = code
    if exc.suggestion:
        out["suggestion"] = exc.suggestion
    return out


def _errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """In a structured output format, write a failure to stderr as a document and exit with its code."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except LimaCharlieError as exc:
            ctx = click.get_current_context()
            if _fmt(ctx) not in _STRUCTURED:
                if isinstance(exc, WorkflowsError):
                    for issue in exc.issues:
                        click.echo(f"{issue['path']} [{issue['code']}] {issue['message']}", err=True)
                raise
            click.echo(format_output(_error_document(exc), _fmt(ctx)), err=True)
            ctx.exit(exc.exit_code or 1)
    return wrapper


def _read_bytes(path: str, flag: str) -> bytes:
    """Read a file's exact bytes, or stdin's for ``-``."""
    if path == "-":
        return click.get_binary_stream("stdin").read()
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as exc:
        raise ValidationError(f"{flag}: cannot read file: {exc}") from exc


def _read_source(path: str, flag: str = "--file") -> str:
    return decode_source(_read_bytes(path, flag))


def _write_bytes(path: str, text: str) -> None:
    """Write text as its exact UTF-8 bytes (no newline translation), or to stdout for ``-``."""
    data = text.encode("utf-8")
    if path == "-":
        out = click.get_binary_stream("stdout")
        out.write(data)
        out.flush()
        return
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise ValidationError(f"cannot write {path}: {exc}") from exc


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _json_object(text: str, flag: str) -> dict[str, Any]:
    try:
        value = load_json(text, object_pairs_hook=_wf_mod._no_duplicate_keys, parse_constant=_reject_constant)
    except ValueError as exc:
        raise ValidationError(f"{flag}: invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"{flag}: must be a JSON object")
    return value


def _object_option(json_text: str | None, file_path: str | None, name: str) -> dict[str, Any] | None:
    if json_text is not None and file_path is not None:
        raise ValidationError(f"use --{name}-json or --{name}-file, not both")
    if json_text is not None:
        return _json_object(json_text, f"--{name}-json")
    if file_path is not None:
        return _json_object(decode_source(_read_bytes(file_path, f"--{name}-file")), f"--{name}-file")
    return None


def _inputs(inputs_json: str | None, inputs_file: str | None, pairs: tuple[str, ...]) -> dict[str, Any] | None:
    inputs = _object_option(inputs_json, inputs_file, "inputs")
    if pairs:
        inputs = dict(inputs or {})
        for pair in pairs:
            if "=" not in pair:
                raise ValidationError(f"--input: expected KEY=VALUE, got {pair!r}")
            key, value = pair.split("=", 1)
            if key in inputs:
                raise ValidationError(f"--input: {key!r} is given twice")
            inputs[key] = value
    return inputs


def _inputs_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    fn = click.option("--input", "input_pairs", multiple=True, help="Input KEY=VALUE (repeatable; the value is a string).")(fn)
    fn = click.option("--inputs-file", default=None, help="Inputs as a JSON object in a file ('-' for stdin).")(fn)
    fn = click.option("--inputs-json", default=None, help="Inputs as a JSON object (typed values).")(fn)
    return fn


def _digest_from(source_file: str | None, sha256: str | None, *,
                 file_flag: str = "--source-file", sha_flag: str = "--sha256") -> str:
    if source_file is None and sha256 is None:
        raise ValidationError(f"give {file_flag} (the exact source you reviewed) or {sha_flag}")
    digest = source_sha256(_read_bytes(source_file, file_flag)) if source_file is not None else None
    if sha256 is not None and digest is not None and sha256 != digest:
        raise ValidationError(f"{sha_flag} {sha256} is not the digest of {file_flag} ({digest})")
    return digest or sha256  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------

@click.group("workflow")
def group() -> None:
    """Author, publish and run Workflows (experimental)."""


@group.command("catalog")
@click.option("--example", is_flag=True, default=False, help="Print only the example workflow's exact text.")
@pass_context
@_errors
def catalog_cmd(ctx, example) -> None:
    """Show the actions, input types, limits and an example workflow."""
    data = _get_workflows(ctx).get_catalog()
    if example:
        text = data.get("example") if isinstance(data, dict) else None
        if not isinstance(text, str):
            raise WorkflowsError("the catalog has no example", status_code=None)
        _write_bytes("-", text)
        return
    command_output(ctx, data)


@group.command("validate")
@click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
@pass_context
@_errors
def validate_cmd(ctx, file_path) -> None:
    """Compile a source without storing it; print its digest and step count."""
    command_output(ctx, _get_workflows(ctx).validate(_read_source(file_path)))


@group.command("simulate")
@click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
@_inputs_options
@click.option("--mocks-json", default=None, help="Mocks as a JSON object: step id -> output object, or {\"decision\": \"approve\"|\"deny\"}.")
@click.option("--mocks-file", default=None, help="Mocks as a JSON object in a file.")
@pass_context
@_errors
def simulate_cmd(ctx, file_path, inputs_json, inputs_file, input_pairs, mocks_json, mocks_file) -> None:
    """Dry-run a source against mocked outputs (no real action, nothing stored)."""
    source = _read_source(file_path)
    inputs = _inputs(inputs_json, inputs_file, input_pairs)
    mocks = _object_option(mocks_json, mocks_file, "mocks")
    result = _get_workflows(ctx).simulate(source, inputs=inputs, mocks=mocks)
    command_output(ctx, result)
    if isinstance(result, dict) and result.get("state") == "invalid":
        ctx.exit(EXIT_REFUSED)


@group.command("import-story")
@click.option("--file", "-f", "file_path", required=True, help="Story export (raw JSON) file ('-' for stdin).")
@click.option("--source-out", default=None, help="Also write the draft source's exact text to this file.")
@pass_context
@_errors
def import_story_cmd(ctx, file_path, source_out) -> None:
    """Convert an exported story to a draft workflow source (nothing is saved or run)."""
    result = _get_workflows(ctx).import_story(_read_source(file_path))
    compatible = isinstance(result, dict) and result.get("compatible") is True
    source = result.get("source") if isinstance(result, dict) else None
    if source_out and compatible and isinstance(source, str):
        _write_bytes(source_out, source)
    command_output(ctx, result)
    if not compatible:
        ctx.exit(EXIT_REFUSED)


@group.command("digest")
@click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
@pass_context
@_errors
def digest_cmd(ctx, file_path) -> None:
    """Print the SHA-256 of a source file's exact bytes (local, no API call)."""
    raw = _read_bytes(file_path, "--file")
    command_output(ctx, {"sha256": source_sha256(raw), "bytes": len(raw)})


@group.command("list")
@pass_context
@_errors
def list_cmd(ctx) -> None:
    """List workflow sources with their digests."""
    command_output(ctx, _get_workflows(ctx).list_workflows())


@group.command("get")
@click.argument("name")
@click.option("--source", "source_only", is_flag=True, default=False, help="Print only the exact source bytes to stdout.")
@click.option("--source-out", default=None, help="Write the exact source bytes to this file.")
@click.option("--revision", "revision", default=None, help="Read the kept source with this SHA-256 instead.")
@pass_context
@_errors
def get_cmd(ctx, name, source_only, source_out, revision) -> None:
    """Read a workflow source record."""
    if source_only and source_out:
        raise ValidationError("use --source or --source-out, not both")
    wf = _get_workflows(ctx)
    record = wf.get_revision(name, revision) if revision else wf.get_workflow(name)
    if source_only:
        _write_bytes("-", record["source"])
        return
    if source_out:
        _write_bytes(source_out, record["source"])
    command_output(ctx, record)


@group.command("save")
@click.argument("name")
@click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin); stored byte for byte.")
@click.option("--etag", default=None, help="Revision to replace (from `workflow get`); omit to create only.")
@click.option("--no-revisions", is_flag=True, default=False,
              help="Keep no earlier source (refused while the policy approves one).")
@click.option("--approved-sha256", default=None,
              help="The digest the policy approves, if you cannot read the policy.")
@pass_context
@_errors
def save_cmd(ctx, name, file_path, etag, no_revisions, approved_sha256) -> None:
    """Store a workflow source (never writes the policy)."""
    if no_revisions and etag is None:
        raise ValidationError("--no-revisions applies to a replace (--etag)")
    command_output(ctx, _get_workflows(ctx).save_workflow(
        name, _read_source(file_path), etag=etag, keep_revisions=not no_revisions,
        approved_sha256=approved_sha256))


@group.command("revisions")
@click.argument("name")
@pass_context
@_errors
def revisions_cmd(ctx, name) -> None:
    """List the sources a workflow record holds (current first) with their digests."""
    record = _get_workflows(ctx).get_workflow(name)
    rows = [{"sha256": record["sha256"], "bytes": len(record["source"].encode("utf-8")), "current": True}]
    rows += [{"sha256": r["sha256"], "bytes": r["bytes"], "current": False} for r in record["revisions"]]
    command_output(ctx, rows)


@group.command("rollback")
@click.argument("name")
@click.option("--sha256", required=True, help="The digest of the earlier source to restore.")
@click.option("--etag", default=None, help="The record revision you reviewed; refused if it changed.")
@click.option("--approved-sha256", default=None,
              help="The digest the policy approves, if you cannot read the policy.")
@pass_context
@_errors
def rollback_cmd(ctx, name, sha256, etag, approved_sha256) -> None:
    """Restore an earlier source as the draft (the policy is not changed)."""
    command_output(ctx, _get_workflows(ctx).rollback_workflow(
        name, sha256, etag=etag, approved_sha256=approved_sha256))


@group.command("delete")
@click.argument("name")
@click.option("--confirm", is_flag=True, default=False, help="Confirm the deletion (required).")
@pass_context
@_errors
def delete_cmd(ctx, name, confirm) -> None:
    """Delete a workflow source (its policy is kept)."""
    if not confirm:
        raise ValidationError("deleting a workflow source needs --confirm")
    command_output(ctx, _get_workflows(ctx).delete_workflow(name))


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

@group.group("policy")
def policy_group() -> None:
    """Manage workflow policies (separately authorized)."""


@policy_group.command("list")
@pass_context
@_errors
def policy_list(ctx) -> None:
    """List workflow policies."""
    command_output(ctx, _get_workflows(ctx).list_policies())


@policy_group.command("get")
@click.argument("name")
@pass_context
@_errors
def policy_get(ctx, name) -> None:
    """Read a workflow's policy."""
    command_output(ctx, _get_workflows(ctx).get_policy(name))


@policy_group.command("set")
@click.argument("name")
@click.option("--source-file", default=None, help="The exact source you reviewed: its digest is pinned.")
@click.option("--sha256", default=None, help="The digest to pin (with --source-file, must match it).")
@click.option("--allow-manual", is_flag=True, default=False, help="Let a person or API key with workflow.exec start it.")
@click.option("--dr-rule", "dr_rules", multiple=True, help="D&R rule that may start it (repeatable).")
@click.option("--identity", default=None, help="hive://secret/<name>: the key the workflow runs with.")
@click.option("--http-host", "http_hosts", multiple=True, help="Host the workflow may reach (repeatable).")
@click.option("--extension", "extensions", multiple=True, help="<extension>/<action> it may call (repeatable).")
@click.option("--connections-json", default=None, help="Connections as a JSON object: name -> {host, secret, kind, ...}.")
@click.option("--connections-file", default=None, help="Connections as a JSON object in a file.")
@click.option("--webhook-secret", default=None, help="hive://secret/<name>: the HMAC key of its webhook trigger.")
@click.option("--allow-schedule", is_flag=True, default=False, help="Let its schedule trigger start runs.")
@click.option("--allow-subflow", is_flag=True, default=False, help="Let another workflow start it as a subflow.")
@click.option("--inspect-seconds", type=int, default=None, help="Inspection window from run creation (60-604800).")
@click.option("--inspect-field", "inspect_fields", multiple=True,
              help="A scalar output field that can be inspected, e.g. lookup.hostname (repeatable).")
@click.option("--shared-connection", "shared_connections", multiple=True,
              help="ALIAS=RECORD: a workflow_connection record under an alias (repeatable).")
@click.option("--require-review", is_flag=True, default=False, help="Admit starts only of an independently approved digest.")
@click.option("--require-tests", is_flag=True, default=False, help="Admit starts only of a digest whose team tests passed.")
@click.option("--owner", default=None, help="Who owns it (display only).")
@click.option("--max-active", type=int, default=None, help="The most runs active at once (1-1000).")
@click.option("--max-starts-per-hour", type=int, default=None, help="The most starts per hour (1-10000).")
@click.option("--paused", is_flag=True, default=False, help="Refuse new starts.")
@click.option("--monitor-json", default=None,
              help="Monitor as a JSON object: {failures, silence_seconds, slow_seconds, volume_per_hour, channel}.")
@click.option("--monitor-file", default=None, help="Monitor as a JSON object in a file.")
@click.option("--table", "tables", multiple=True, help="TABLE=read|write: a shared table grant (repeatable).")
@click.option("--ai-agent", "ai_agents", multiple=True, help="An AI agent it may call (repeatable).")
@click.option("--ai-max-budget-usd", type=float, default=None, help="Per-run AI budget ceiling (above 0, at most 100).")
@click.option("--ai-max-steps", type=int, default=None, help="Per-run AI step ceiling (1-16).")
@click.option("--private-action", "private_actions", multiple=True,
              help="A private action a signal step may wait on (repeatable).")
@click.option("--organization-key", "organization_keys", multiple=True,
              help="Grant a controller Secret for organization targets (hive://secret/<name>, repeatable).")
@click.option("--etag", default=None, help="Revision to replace whole; omit to create only.")
@pass_context
@_errors
def policy_set(ctx, name, source_file, sha256, allow_manual, dr_rules, identity, http_hosts, extensions,
               connections_json, connections_file, webhook_secret, allow_schedule, allow_subflow,
               inspect_seconds, inspect_fields, shared_connections, require_review, require_tests, owner,
               max_active, max_starts_per_hour, paused, monitor_json, monitor_file, tables, ai_agents,
               ai_max_budget_usd, ai_max_steps, private_actions, organization_keys, etag) -> None:
    """Write a whole policy (create, or replace a revision with --etag)."""
    policy = build_policy(
        _digest_from(source_file, sha256),
        allow_manual=allow_manual,
        dr_rules=list(dr_rules),
        identity=identity,
        http_hosts=list(http_hosts),
        extensions=list(extensions),
        connections=_object_option(connections_json, connections_file, "connections"),
        webhook_secret=webhook_secret,
        allow_schedule=allow_schedule,
        allow_subflow=allow_subflow,
        inspect_seconds=inspect_seconds,
        inspect_fields=list(inspect_fields) or None,
        shared_connections=_pairs(shared_connections, "--shared-connection") or None,
        require_review=require_review,
        require_tests=require_tests,
        owner=owner,
        max_active=max_active,
        max_starts_per_hour=max_starts_per_hour,
        paused=paused,
        monitor=_object_option(monitor_json, monitor_file, "monitor"),
        tables=_pairs(tables, "--table") or None,
        ai_agents=list(ai_agents) or None,
        ai_max_budget_usd=ai_max_budget_usd,
        ai_max_steps=ai_max_steps,
        private_actions=list(private_actions) or None,
        organization_keys=list(organization_keys) or None,
    )
    command_output(ctx, _get_workflows(ctx).set_policy(name, policy, etag=etag))


@policy_group.command("pin")
@click.argument("name")
@click.option("--source-file", default=None, help="The exact source you reviewed: its digest is pinned.")
@click.option("--sha256", default=None, help="The digest to pin (with --source-file, must match it).")
@click.option("--etag", default=None, help="The policy revision you reviewed; refused if it changed.")
@pass_context
@_errors
def policy_pin(ctx, name, source_file, sha256, etag) -> None:
    """Approve a new source revision: change only the policy's digest."""
    command_output(ctx, _get_workflows(ctx).pin_policy(name, _digest_from(source_file, sha256), etag=etag))


@policy_group.command("delete")
@click.argument("name")
@click.option("--confirm", is_flag=True, default=False, help="Confirm the deletion (required).")
@pass_context
@_errors
def policy_delete(ctx, name, confirm) -> None:
    """Delete a workflow's policy (the workflow can no longer start)."""
    if not confirm:
        raise ValidationError("deleting a workflow policy needs --confirm")
    command_output(ctx, _get_workflows(ctx).delete_policy(name))


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

@group.group("run")
def run_group() -> None:
    """Start, read, decide and cancel workflow runs."""


@run_group.command("start")
@click.argument("name")
@click.option("--idempotency-key", required=True, help="Your own key for this start; repeat it to retry an uncertain start.")
@_inputs_options
@pass_context
@_errors
def run_start(ctx, name, idempotency_key, inputs_json, inputs_file, input_pairs) -> None:
    """Start a run (sent once, never retried)."""
    inputs = _inputs(inputs_json, inputs_file, input_pairs)
    command_output(ctx, _get_workflows(ctx).start_run(name, idempotency_key, inputs=inputs))


@run_group.command("list")
@click.option("--state", default=None, help="Only runs in this state (approval lists pending approvals).")
@click.option("--workflow", default=None, help="Only runs of this workflow.")
@click.option("--step", default=None, help="Only runs that visited this step, including finished runs.")
@click.option("--cursor", default=None, help="The cursor of the previous page.")
@click.option("--all", "fetch_all", is_flag=True, default=False, help="Follow every page and print all runs.")
@pass_context
@_errors
def run_list(ctx, state, workflow, step, cursor, fetch_all) -> None:
    """List runs, newest first."""
    wf = _get_workflows(ctx)
    if fetch_all:
        if cursor:
            raise ValidationError("--all starts from the first page; drop --cursor")
        command_output(ctx, list(wf.iter_runs(state=state, workflow=workflow, step=step)))
        return
    command_output(ctx, wf.list_runs(state=state, cursor=cursor, workflow=workflow, step=step))


@run_group.command("get")
@click.argument("run_id")
@pass_context
@_errors
def run_get(ctx, run_id) -> None:
    """Read a run with its pending approval and events."""
    command_output(ctx, _get_workflows(ctx).get_run(run_id))


@run_group.command("replay")
@click.argument("run_id")
@click.option("--file", "-f", "file_path", default=None, help="Supply the exact approved source ('-' for stdin).")
@pass_context
@_errors
def run_replay(ctx, run_id, file_path) -> None:
    """Show a run's recorded path without evaluating its inputs."""
    source = _read_source(file_path) if file_path is not None else None
    result = _get_workflows(ctx).replay_run(run_id, source=source)
    command_output(ctx, result)
    if isinstance(result, dict) and result.get("state") == "invalid":
        ctx.exit(EXIT_REFUSED)


def _decide_command(decision: str) -> Callable[..., Any]:
    @click.argument("run_id")
    @click.option("--step", required=True, help="The approval step id (from `workflow run get`).")
    @click.option("--approval-id", required=True, help="The pending approval id (from `workflow run get`).")
    @pass_context
    @_errors
    def cmd(ctx, run_id, step, approval_id) -> None:
        command_output(ctx, _get_workflows(ctx).decide(run_id, step, approval_id, decision))
    cmd.__doc__ = f"{decision.capitalize()} a run's pending approval (sent once)."
    return cmd


run_group.command("approve")(_decide_command("approve"))
run_group.command("deny")(_decide_command("deny"))


@run_group.command("cancel")
@click.argument("run_id")
@pass_context
@_errors
def run_cancel(ctx, run_id) -> None:
    """Cancel a run (a dispatched write cannot be recalled)."""
    command_output(ctx, _get_workflows(ctx).cancel_run(run_id))


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------

@group.group("webhook")
def webhook_group() -> None:
    """Sign or send a workflow webhook (no LimaCharlie credential)."""


def _webhook_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    fn = click.option("--timestamp", type=int, default=None, help="Unix seconds to sign (default: now).")(fn)
    fn = click.option("--id", "delivery_id", required=True, help="Your id for this delivery (1-128 of A-Z a-z 0-9 _ -).")(fn)
    fn = click.option("--secret-file", required=True, help="File holding the webhook secret's raw content, byte for byte ('-' for stdin).")(fn)
    fn = click.option("--body-file", required=True, help="The exact body: the inputs as a JSON object ('-' for stdin).")(fn)
    fn = click.argument("name")(fn)
    return fn


def _webhook_oid(ctx: click.Context) -> str:
    """The organization the webhook targets: --oid, LC_OID or the configured environment (no credential used)."""
    oid = resolve_credentials(oid=ctx.obj.oid, environment=ctx.obj.environment).get("oid")
    if not oid:
        raise ValidationError("an organization ID is required (--oid, LC_OID or a configured environment)")
    return oid


def _webhook_material(body_file: str, secret_file: str) -> tuple[bytes, bytes]:
    if body_file == "-" and secret_file == "-":
        raise ValidationError("only one of --body-file and --secret-file can be stdin")
    return _read_bytes(body_file, "--body-file"), _read_bytes(secret_file, "--secret-file")


@webhook_group.command("sign")
@_webhook_options
@pass_context
@_errors
def webhook_sign(ctx, name, body_file, secret_file, delivery_id, timestamp) -> None:
    """Print the URL path and headers of a signed webhook (local, nothing sent)."""
    oid = _webhook_oid(ctx)
    body, secret = _webhook_material(body_file, secret_file)
    headers = webhook_headers(secret, oid, name, delivery_id, body, timestamp=timestamp)
    command_output(ctx, {"path": f"/v1/workflows/{oid}/hooks/{name}", "headers": headers})


@webhook_group.command("send")
@_webhook_options
@pass_context
@_errors
def webhook_send(ctx, name, body_file, secret_file, delivery_id, timestamp) -> None:
    """Send a signed webhook once and print the run receipt."""
    oid = _webhook_oid(ctx)
    body, secret = _webhook_material(body_file, secret_file)
    command_output(ctx, send_webhook(oid, name, body, secret, delivery_id, timestamp=timestamp))


# ---------------------------------------------------------------------------
# Studio: recovery, signals, impact, fixtures, operations, reviews,
# connections, preflight and stages
# ---------------------------------------------------------------------------

def _read_json_object(path: str, flag: str) -> dict[str, Any]:
    return _json_object(decode_source(_read_bytes(path, flag)), flag)


def _optional_message(message: str | None, message_file: str | None) -> str | None:
    if message is not None and message_file is not None:
        raise ValidationError("use --message or --message-file, not both")
    if message_file is not None:
        return decode_source(_read_bytes(message_file, "--message-file"))
    return message


def _review_digest(source_file: str | None, sha256: str | None) -> str:
    return _digest_from(source_file, sha256)


def _parse_since(value: str) -> int:
    from ..sdk.workflow_studio import MAX_DETECTION_WINDOW_SECONDS, _bounded_decimal

    unit = {"h": 3600, "d": 86400}.get(value[-1:])
    count = _bounded_decimal(value[:-1], MAX_DETECTION_WINDOW_SECONDS // unit) if unit else None
    if not unit or not count:
        raise ValidationError("--since must be like 24h or 7d, up to 30 days")
    return count * unit


@run_group.command("recover")
@click.argument("run_id")
@click.option("--step", required=True, help="The failed step id (from `workflow run get`).")
@click.option("--expected-seq", required=True, help="The run's current seq (from `workflow run get`).")
@pass_context
@_errors
def run_recover(ctx, run_id, step, expected_seq) -> None:
    """Resume a failed run from a failed read or transform step (sent once)."""
    command_output(ctx, _get_workflows(ctx).recover_run(run_id, step, expected_seq))


@run_group.command("signal")
@click.argument("run_id")
@click.option("--step", required=True, help="The signal step id (from `workflow run get`).")
@click.option("--signal-id", required=True, help="The signal id the run waits on (from `workflow run get`).")
@click.option("--data-json", default=None, help="The data to deliver, as a JSON object.")
@click.option("--data-file", default=None, help="The data to deliver, as a JSON object in a file ('-' for stdin).")
@pass_context
@_errors
def run_signal(ctx, run_id, step, signal_id, data_json, data_file) -> None:
    """Deliver data to a run waiting on a signal step (sent once)."""
    data = _object_option(data_json, data_file, "data")
    if data is None:
        raise ValidationError("give --data-json or --data-file")
    command_output(ctx, _get_workflows(ctx).signal_run(run_id, step, signal_id, data))


@group.command("impact")
@click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
@click.option("--samples-file", default=None,
              help="Sample inputs: a JSON list of input objects, or an object keyed \"0\"..\"31\".")
@click.option("--from-detections", is_flag=True, default=False,
              help="Build the samples from the org's recent detections, read with your own credentials (insight.det.get).")
@click.option("--map", "map_pairs", multiple=True,
              help="With --from-detections: INPUT=FIELD/PATH, e.g. sid=routing/sid (repeatable).")
@click.option("--mapping-file", default=None, help="With --from-detections: a JSON object input -> field path.")
@click.option("--since", default=None, help="With --from-detections: the window up to now, like 24h or 7d (at most 30d).")
@click.option("--start", type=int, default=None, help="With --from-detections: window start, unix seconds.")
@click.option("--end", type=int, default=None, help="With --from-detections: window end, unix seconds.")
@click.option("--category", default=None, help="With --from-detections: only detections of this category.")
@click.option("--limit", type=int, default=32, show_default=True, help="With --from-detections: the most samples (1-32).")
@click.option("--scan-limit", type=int, default=200, show_default=True,
              help="With --from-detections: the most detections read (1-1000).")
@_inputs_options
@click.option("--mocks-json", default=None, help="Mocks as a JSON object, shared by every sample.")
@click.option("--mocks-file", default=None, help="Mocks as a JSON object in a file.")
@pass_context
@_errors
def impact_cmd(ctx, file_path, samples_file, from_detections, map_pairs, mapping_file, since, start, end, category,
               limit, scan_limit, inputs_json, inputs_file, input_pairs, mocks_json, mocks_file) -> None:
    """Simulate a source against up to 32 samples (counts only; nothing runs)."""
    from ..sdk.workflow_studio import detection_impact

    source = _read_source(file_path)
    mocks = _object_option(mocks_json, mocks_file, "mocks")
    base = _inputs(inputs_json, inputs_file, input_pairs)
    wf = _get_workflows(ctx)
    if from_detections == (samples_file is not None):
        raise ValidationError("give --samples-file or --from-detections")
    if samples_file is not None:
        if map_pairs or mapping_file or since or start is not None or end is not None or category or base:
            raise ValidationError("--map, --mapping-file, the window, --category and inputs go with --from-detections")
        try:
            samples = load_json(decode_source(_read_bytes(samples_file, "--samples-file")),
                                 parse_constant=_reject_constant)
        except ValueError as exc:
            raise ValidationError(f"--samples-file: invalid JSON: {exc}") from exc
        command_output(ctx, wf.impact(source, samples, mocks=mocks))
        return
    mapping = _read_json_object(mapping_file, "--mapping-file") if mapping_file else {}
    for pair in map_pairs:
        if "=" not in pair:
            raise ValidationError(f"--map: expected INPUT=FIELD/PATH, got {pair!r}")
        key, path = pair.split("=", 1)
        if key in mapping:
            raise ValidationError(f"--map: {key!r} is mapped twice")
        mapping[key] = path
    if since is not None:
        if start is not None or end is not None:
            raise ValidationError("use --since or --start/--end, not both")
        import time as _time
        end = int(_time.time())
        start = end - _parse_since(since)
    if start is None or end is None:
        raise ValidationError("give --since, or --start and --end")
    command_output(ctx, detection_impact(
        wf, source, mapping, start, end, category=category, limit=limit, scan_limit=scan_limit,
        base_inputs=base, mocks=mocks))


@group.command("test")
@click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
@click.option("--fixtures", "fixtures_file", required=True, help="Fixtures file: {\"cases\": [...]} (JSON).")
@pass_context
@_errors
def test_cmd(ctx, file_path, fixtures_file) -> None:
    """Run typed regression fixtures against a source through simulation."""
    from ..sdk.workflow_studio import run_fixtures

    if file_path == "-" and fixtures_file == "-":
        raise ValidationError("only one of --file and --fixtures can be stdin")
    source = _read_source(file_path)
    doc = _read_json_object(fixtures_file, "--fixtures")
    report = run_fixtures(_get_workflows(ctx), source, doc)
    command_output(ctx, report)
    if report["failed"]:
        ctx.exit(EXIT_REFUSED)


@group.command("operations")
@click.option("--workflow", default=None, help="Only this workflow.")
@click.option("--window", type=click.Choice(["1h", "24h", "7d", "30d"]), default=None,
              help="The window (default 24h).")
@pass_context
@_errors
def operations_cmd(ctx, workflow, window) -> None:
    """Count recent runs by workflow and state (no run payload)."""
    command_output(ctx, _get_workflows(ctx).operations(workflow=workflow, window=window))


@group.command("preflight")
@click.argument("name")
@click.option("--expected-file", default=None, help="The source you mean to have deployed: its digest is expected.")
@click.option("--expected-sha256", default=None, help="The source digest you mean to have deployed.")
@click.option("--expected-policy-sha256", default=None, help="The digest the policy should pin.")
@pass_context
@_errors
def preflight_cmd(ctx, name, expected_file, expected_sha256, expected_policy_sha256) -> None:
    """Check that a workflow's source and policy agree (reads only)."""
    from ..sdk.workflow_studio import preflight

    expected = None
    if expected_file is not None or expected_sha256 is not None:
        expected = _digest_from(expected_file, expected_sha256,
                                file_flag="--expected-file", sha_flag="--expected-sha256")
    report = preflight(_get_workflows(ctx), name, expected_sha256=expected,
                       expected_policy_sha256=expected_policy_sha256)
    command_output(ctx, report)
    if not report["records_ready"]:
        ctx.exit(EXIT_REFUSED)


@group.group("stages")
def stages_group() -> None:
    """Check a staged rollout across organizations (reads only)."""


@stages_group.command("check")
@click.argument("name")
@click.option("--rollout-file", required=True,
              help="JSON {\"stages\": [{\"name\", \"orgs\": [oid, ...], \"pin\": \"<sha256>\"}]}.")
@click.option("--expected-file", default=None, help="The source every org should store: its digest is expected.")
@click.option("--expected-sha256", default=None, help="The source digest every org should store.")
@click.option("--concurrency", type=int, default=8, show_default=True, help="Organizations read at once (1-16).")
@pass_context
@_errors
def stages_check(ctx, name, rollout_file, expected_file, expected_sha256, concurrency) -> None:
    """Preflight every org of each stage against the digest the stage pins."""
    from ..sdk.workflow_studio import check_stages, stages_preflight

    stages = check_stages(_read_json_object(rollout_file, "--rollout-file"))
    expected = None
    if expected_file is not None or expected_sha256 is not None:
        expected = _digest_from(expected_file, expected_sha256,
                                file_flag="--expected-file", sha_flag="--expected-sha256")

    def workflows_for(oid: str) -> Workflows:
        client = Client(
            oid=oid,
            environment=ctx.obj.environment,
            print_debug_fn=ctx.obj.debug_fn,
            debug_full_response=ctx.obj.debug_full,
            debug_curl=ctx.obj.debug_curl,
            debug_verbose=ctx.obj.debug_verbose,
        )
        return Workflows(Organization(client))

    report = stages_preflight(workflows_for, name, stages, expected_sha256=expected, concurrency=concurrency)
    command_output(ctx, report)
    if any(s["ready"] != s["total"] for s in report["stages"]):
        ctx.exit(EXIT_REFUSED)


@group.group("review")
def review_group() -> None:
    """Discuss and decide a workflow revision (never writes a policy)."""


def _review_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    fn = click.option("--sha256", default=None, help="The revision's digest.")(fn)
    fn = click.option("--source-file", default=None, help="The revision's exact source: its digest is used.")(fn)
    fn = click.argument("name")(fn)
    return fn


def _message_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    fn = click.option("--message-file", default=None, help="The comment, from a file (at most 2 KiB).")(fn)
    fn = click.option("--message", default=None, help="The comment (at most 2 KiB; never put a secret in it).")(fn)
    return fn


@review_group.command("list")
@_review_options
@pass_context
@_errors
def review_list(ctx, name, source_file, sha256) -> None:
    """List a revision's review discussion."""
    command_output(ctx, _get_workflows(ctx).list_reviews(name, _review_digest(source_file, sha256)))


def _review_action_command(action: str) -> Callable[..., Any]:
    @_review_options
    @_message_options
    @click.option("--thread", default=None, help="The id of the entry this one answers or resolves.")
    @pass_context
    @_errors
    def cmd(ctx, name, source_file, sha256, message, message_file, thread) -> None:
        command_output(ctx, _get_workflows(ctx).add_review(
            name, _review_digest(source_file, sha256), action,
            message=_optional_message(message, message_file), thread=thread))
    cmd.__doc__ = {
        "request": "Ask for a revision to be reviewed (sent once).",
        "comment": "Comment on a revision's review (sent once).",
        "resolve": "Resolve a review thread (sent once).",
        "withdraw": "Withdraw a review request (sent once).",
    }[action]
    return cmd


def _review_decision_command(decision: str) -> Callable[..., Any]:
    @_review_options
    @_message_options
    @pass_context
    @_errors
    def cmd(ctx, name, source_file, sha256, message, message_file) -> None:
        command_output(ctx, _get_workflows(ctx).decide_review(
            name, _review_digest(source_file, sha256), decision,
            message=_optional_message(message, message_file)))
    cmd.__doc__ = ("Approve a revision (records the decision; never pins the policy)." if decision == "approve"
                   else "Ask for changes to a revision (sent once).")
    return cmd


for _action in ("request", "comment", "resolve", "withdraw"):
    review_group.command(_action)(_review_action_command(_action))
review_group.command("approve")(_review_decision_command("approve"))
review_group.command("changes")(_review_decision_command("changes"))


@group.group("connection")
def connection_group() -> None:
    """Manage shared connections and check a workflow's approved connection."""


@connection_group.command("check")
@click.argument("name")
@click.option("--connection", required=True, help="The connection's name in the policy.")
@click.option("--action", required=True, help="The connector action whose provider is checked.")
@pass_context
@_errors
def connection_check(ctx, name, connection, action) -> None:
    """Run the provider's fixed read-only check (sent once; returns a status only)."""
    result = _get_workflows(ctx).check_connection(name, connection, action)
    command_output(ctx, result)
    if result["status"] != "ok":
        ctx.exit(EXIT_REFUSED)


_EXPLAIN_RUN_RECOVER = """\
Resume a failed run from its failed step. Only a failed read or transform step
under the same pinned policy is recovered; a write, an unknown outcome or an
expired run is refused. --expected-seq is the run's `seq` from `workflow run
get`: a run that moved on since you read it is not touched. Sent once and never
retried; counts against the run quota. Needs workflow.run.get, workflow.exec
and workflow.approve.

  limacharlie workflow run get <run_id>        (note step and seq)
  limacharlie workflow run recover <run_id> --step lookup --expected-seq 7
"""

_EXPLAIN_RUN_SIGNAL = """\
Deliver data to a run waiting on a `signal` step (`workflow run get` shows
the step and its signal_id). The data object becomes the step's output. A
signal never fulfils an approval. Sent once and never retried; counts against
the run quota. Needs workflow.run.get and workflow.exec.

  limacharlie workflow run signal <run_id> --step wait-ack --signal-id <id> \\
      --data-file ack.json
"""

_EXPLAIN_IMPACT = """\
Simulate a source against up to 32 sample inputs at once and print counts only:
how many samples end in each state, how often each step was visited, skipped
or blocked, branch counts, and each sample's state (its id is the sample's
index). No input, mock, argument or output comes back. Nothing runs, nothing is
written and no external service is called. It counts against the run quota and
is sent once. Needs workflow.set.

Samples from a file (a JSON list of input objects):

  limacharlie workflow impact --file wf.json --samples-file samples.json --mocks-file mocks.json

Samples from the org's recent detections (bounded: a window of at most 30 days,
at most --scan-limit detections read, at most 32 samples). The detections are
read here with your own credentials (insight.det.get) and mapped to the
source's declared inputs locally; the service never reads them. Each --map
names an input and a /-separated detection field path. A detection whose
mapped value is missing or of the wrong type is skipped, and the skips are
counted by input name (no values printed). `origins` maps each sample index
back to its detect_id.

  limacharlie workflow impact --file wf.json --from-detections --since 7d \\
      --category my-rule --map sid=routing/sid --map path=detect/event/FILE_PATH \\
      --inputs-json '{"dry_run": true}' --mocks-file mocks.json
"""

_EXPLAIN_TEST = """\
Run typed regression fixtures against a source. Each case's inputs are first
checked against the source's declared input types (every declared input,
exact type, nothing else); a case that does not fit fails without a call.
The others are simulated one by one (nothing runs or is stored). The report
holds states and issue codes only, never inputs, mocks or outputs. Exit code 4
when a case fails. Needs workflow.set.

  {"cases": [
    {"name": "approved path",
     "inputs": {"sid": "...", "register": true},
     "mocks": {"lookup": {"hostname": "h1"}, "review": {"decision": "approve"}},
     "expect": {"state": "completed", "steps": {"notify": "completed"}}},
    {"name": "denied", "inputs": {...}, "mocks": {"review": {"decision": "deny"}},
     "expect": {"state": "denied"}}]}

  limacharlie workflow test --file wf.json --fixtures fixtures.json

expect takes state, steps (step id -> state), reason and issues (codes).
"""

_EXPLAIN_OPERATIONS = """\
Count the org's recent runs by workflow and state over a window (1h, 24h, 7d
or 30d; default 24h), with each workflow's last run and, where known, p50 and
p95 durations. At most the 5000 most recent runs are counted; `partial` is
true when the window holds more. No run payload. Needs workflow.run.get.
"""

_EXPLAIN_PREFLIGHT = """\
Check, reading only, that a workflow's source and policy agree: both present
and enabled, the policy approves the stored source or a kept revision,
something can start it. --expected-file / --expected-sha256 report drift from
the source you mean to have deployed (unexpected_source);
--expected-policy-sha256 from the digest the policy should pin
(unexpected_policy). Exit code 4 when the records are not ready. Needs
workflow.get and workflow_policy.get.

  limacharlie workflow preflight my-flow --expected-file wf.json
"""

_EXPLAIN_STAGES = """\
Check a staged rollout across organizations, reading only. The rollout file
declares each stage's organizations and the digest their policies pin:

  {"stages": [{"name": "canary", "orgs": ["<oid>"], "pin": "<new sha256>"},
              {"name": "stable", "orgs": ["<oid>", "<oid>"], "pin": "<previous sha256>"}]}

Every org is preflighted against its stage's digest (and --expected-file, the
source every org should store with the earlier one kept in revisions). To
promote, a policy writer pins the new digest in the next stage's orgs
(`workflow policy pin`); to roll back, pins the previous one. Exit code 4 when
any org is not ready. Your credentials need workflow.get and
workflow_policy.get in every org listed.

  limacharlie workflow stages check my-flow --rollout-file rollout.json --expected-file wf.json
"""

_EXPLAIN_REVIEW = """\
Discuss a workflow revision (named by --source-file, the exact source, or
--sha256) before a policy writer pins it. Discussion only: no review changes a
workflow or a policy, and approving one does not make it run. Never put a
secret in a comment (at most 2 KiB; --message-file reads it from a file). Writes
are sent once.

  limacharlie workflow review request my-flow --source-file wf.json --message "Adds the CRM step"
  limacharlie workflow review list my-flow --source-file wf.json
  limacharlie workflow review comment my-flow --sha256 <digest> --thread <id> --message "..."
  limacharlie workflow review approve my-flow --sha256 <digest>
  limacharlie workflow policy pin my-flow --source-file wf.json      (what makes it run)

Permissions: workflow.get (list), + workflow.set (request, comment, resolve,
withdraw), + workflow_policy.set (approve, changes). The requester cannot
approve their own request.
"""

_EXPLAIN_CONNECTION = """\
Check a connection that the workflow's approved policy already grants, with
the provider's fixed read-only check. No URL, header or credential can be given
and none is printed: only a status (ok, unsupported, denied, unavailable).
Exit code 4 when it is not ok. Sent once; counts against the run quota. Needs
workflow_policy.get, workflow_policy.set and secret.get.

  limacharlie workflow connection check my-flow --connection crm --action crm/get_contact
"""

for _path, _text in {
    "workflow.run.recover": _EXPLAIN_RUN_RECOVER,
    "workflow.run.signal": _EXPLAIN_RUN_SIGNAL,
    "workflow.impact": _EXPLAIN_IMPACT,
    "workflow.test": _EXPLAIN_TEST,
    "workflow.operations": _EXPLAIN_OPERATIONS,
    "workflow.preflight": _EXPLAIN_PREFLIGHT,
    "workflow.stages": _EXPLAIN_STAGES,
    "workflow.stages.check": _EXPLAIN_STAGES,
    "workflow.review": _EXPLAIN_REVIEW,
    "workflow.review.list": _EXPLAIN_REVIEW,
    "workflow.review.request": _EXPLAIN_REVIEW,
    "workflow.review.comment": _EXPLAIN_REVIEW,
    "workflow.review.resolve": _EXPLAIN_REVIEW,
    "workflow.review.withdraw": _EXPLAIN_REVIEW,
    "workflow.review.approve": _EXPLAIN_REVIEW,
    "workflow.review.changes": _EXPLAIN_REVIEW,
    "workflow.connection": _EXPLAIN_CONNECTION,
    "workflow.connection.check": _EXPLAIN_CONNECTION,
}.items():
    register_explain(_path, _text)


# ---------------------------------------------------------------------------
# Contextual launch (local), inspection, read preview, shared records,
# reconcile, monitors, team library, shared connections and the private runner
# ---------------------------------------------------------------------------

def _pairs(values: tuple[str, ...], flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in values:
        if "=" not in pair:
            raise ValidationError(f"{flag}: expected KEY=VALUE, got {pair!r}")
        key, value = pair.split("=", 1)
        if key in out:
            raise ValidationError(f"{flag}: {key!r} is given twice")
        out[key] = value
    return out


@group.group("launch")
def launch_group() -> None:
    """Map a selected item to a source's declared inputs (local, nothing starts)."""


@launch_group.command("inputs")
@click.option("--file", "-f", "file_path", required=True, help="The approved workflow source file.")
@click.option("--kind", required=True, type=click.Choice(list(_wf_mod.LAUNCH_KINDS)), help="The selected item's kind.")
@click.option("--item-file", required=True, help="The selected item as a JSON object ('-' for stdin).")
@_inputs_options
@pass_context
@_errors
def launch_inputs_cmd(ctx, file_path, kind, item_file, inputs_json, inputs_file, input_pairs) -> None:
    """Build start inputs from an item through the source's launch bindings."""
    if file_path == "-" and item_file == "-":
        raise ValidationError("only one of --file and --item-file can be stdin")
    source = _read_source(file_path)
    item = _read_json_object(item_file, "--item-file")
    extra = _inputs(inputs_json, inputs_file, input_pairs)
    command_output(ctx, _wf_mod.launch_inputs(source, kind, item, extra))


@launch_group.command("suggest")
@click.option("--file", "-f", "file_path", required=True, help="The workflow source file.")
@click.option("--kind", required=True, type=click.Choice(list(_wf_mod.LAUNCH_KINDS)), help="The item kind.")
@pass_context
@_errors
def launch_suggest_cmd(ctx, file_path, kind) -> None:
    """Suggest bindings on exact known identifier inputs (never applied on their own)."""
    command_output(ctx, _wf_mod.suggest_launch_bindings(_read_source(file_path), kind))


@run_group.command("inspect")
@click.argument("run_id")
@pass_context
@_errors
def run_inspect(ctx, run_id) -> None:
    """Read the scalar fields the run's policy lets you inspect, while its window lasts."""
    command_output(ctx, _get_workflows(ctx).inspect_run(run_id))


@run_group.command("reconcile")
@click.argument("run_id")
@click.option("--expected-seq", required=True, help="The run's current seq (from `workflow run get`).")
@click.option("--outcome", required=True, type=click.Choice(list(_wf_mod.RECONCILE_OUTCOMES)),
              help="What you checked really happened to the unknown write.")
@pass_context
@_errors
def run_reconcile(ctx, run_id, expected_seq, outcome) -> None:
    """Record whether a run's unknown write was applied (sent once; the state is kept)."""
    command_output(ctx, _get_workflows(ctx).reconcile_run(run_id, expected_seq, outcome))


@group.command("preview")
@click.argument("name")
@click.option("--step", required=True, help="The read step to run.")
@click.option("--source-file", default=None, help="The approved source: its digest is sent.")
@click.option("--sha256", default=None, help="The approved digest.")
@click.option("--environment", type=click.Choice(list(_wf_mod.PREVIEW_ENVIRONMENTS)), default="test",
              show_default=True, help="test uses the shared connection's test_secret.")
@_inputs_options
@pass_context
@_errors
def preview_cmd(ctx, name, step, source_file, sha256, environment, inputs_json, inputs_file, input_pairs) -> None:
    """Run one approved read step once and print its declared fields (nothing stored)."""
    inputs = _inputs(inputs_json, inputs_file, input_pairs) or {}
    command_output(ctx, _get_workflows(ctx).preview_read(
        name, _digest_from(source_file, sha256), step, inputs, environment=environment))


@group.command("monitors")
@click.option("--workflow", default=None, help="Only this workflow.")
@pass_context
@_errors
def monitors_cmd(ctx, workflow) -> None:
    """List recent monitor alerts (fixed codes, no detail)."""
    command_output(ctx, _get_workflows(ctx).list_monitors(workflow=workflow))


@group.group("records")
def records_group() -> None:
    """Read and change rows of shared typed tables."""


@records_group.command("search")
@click.argument("table")
@click.option("--cursor", default=None, help="The previous page's cursor.")
@click.option("--all", "fetch_all", is_flag=True, default=False, help="Follow the pages (at most --max-pages).")
@click.option("--max-pages", type=int, default=20, show_default=True, help="With --all: the most pages (1-200).")
@pass_context
@_errors
def records_search(ctx, table, cursor, fetch_all, max_pages) -> None:
    """List a table's rows, 50 per page."""
    wf = _get_workflows(ctx)
    if fetch_all:
        if cursor:
            raise ValidationError("--all starts from the first page; drop --cursor")
        command_output(ctx, list(wf.iter_records(table, max_pages=max_pages)))
        return
    command_output(ctx, wf.search_records(table, cursor))


@records_group.command("put")
@click.argument("table")
@click.option("--key", required=True, help="The row key (at most 512 bytes).")
@click.option("--value-json", default=None, help="The row as a JSON object.")
@click.option("--value-file", default=None, help="The row as a JSON object in a file ('-' for stdin).")
@click.option("--etag", default=None, help="The row's etag to replace it; omit to create only.")
@pass_context
@_errors
def records_put(ctx, table, key, value_json, value_file, etag) -> None:
    """Create a row, or replace it at its etag (sent once)."""
    value = _object_option(value_json, value_file, "value")
    if value is None:
        raise ValidationError("give --value-json or --value-file")
    command_output(ctx, _get_workflows(ctx).change_record(table, key, "put", value=value, etag=etag))


@records_group.command("delete")
@click.argument("table")
@click.option("--key", required=True, help="The row key.")
@click.option("--etag", required=True, help="The row's etag.")
@click.option("--confirm", is_flag=True, default=False, help="Confirm the deletion (required).")
@pass_context
@_errors
def records_delete(ctx, table, key, etag, confirm) -> None:
    """Delete a row at its etag (sent once)."""
    if not confirm:
        raise ValidationError("deleting a row needs --confirm")
    command_output(ctx, _get_workflows(ctx).change_record(table, key, "delete", etag=etag))


def _record_commands(grp: click.Group, noun: str, lister: str, getter: str, deleter: str) -> None:
    @grp.command("list", help=f"List {noun} records.")
    @pass_context
    @_errors
    def list_cmd(ctx) -> None:
        command_output(ctx, getattr(_get_workflows(ctx), lister)())

    @grp.command("get", help=f"Read a {noun} record.")
    @click.argument("name")
    @pass_context
    @_errors
    def get_cmd(ctx, name) -> None:
        command_output(ctx, getattr(_get_workflows(ctx), getter)(name))

    @grp.command("delete", help=f"Delete a {noun} record.")
    @click.argument("name")
    @click.option("--confirm", is_flag=True, default=False, help="Confirm the deletion (required).")
    @pass_context
    @_errors
    def delete_cmd(ctx, name, confirm) -> None:
        if not confirm:
            raise ValidationError(f"deleting a {noun} record needs --confirm")
        command_output(ctx, getattr(_get_workflows(ctx), deleter)(name))


_record_commands(connection_group, "shared connection", "list_connections", "get_connection", "delete_connection")


@connection_group.command("set")
@click.argument("name")
@click.option("--host", required=True, help="The DNS host the credential is for.")
@click.option("--secret", required=True, help="hive://secret/<name>: the credential.")
@click.option("--kind", required=True, type=click.Choice(list(_wf_mod.CONNECTION_KINDS)), help="What the secret holds.")
@click.option("--header", default=None, help="The header name (api_key only).")
@click.option("--token-url", default=None, help="The https token URL (oauth2 only).")
@click.option("--test-secret", default=None, help="hive://secret/<name>: a separate credential for test previews.")
@click.option("--etag", default=None, help="Revision to replace; omit to create only.")
@pass_context
@_errors
def connection_set(ctx, name, host, secret, kind, header, token_url, test_secret, etag) -> None:
    """Create or replace a shared connection (names secrets; never holds them)."""
    data = _wf_mod.build_connection_record(host, secret, kind, header=header, token_url=token_url,
                                           test_secret=test_secret)
    command_output(ctx, _get_workflows(ctx).set_connection(name, data, etag=etag))


@group.group("library")
def library_group() -> None:
    """Share tests, templates and canvases with the team."""


_record_commands(library_group, "library", "list_library", "get_library", "delete_library")


@library_group.command("set")
@click.argument("name")
@click.option("--kind", required=True, type=click.Choice(list(_wf_mod.LIBRARY_KINDS)), help="What the record holds.")
@click.option("--content-file", required=True, help="The content: a JSON object, stored as its exact text.")
@click.option("--workflow", default=None, help="The workflow (required for tests and canvas).")
@click.option("--etag", default=None, help="Revision to replace; omit to create only.")
@pass_context
@_errors
def library_set(ctx, name, kind, content_file, workflow, etag) -> None:
    """Create or replace a library record (content is data, never run)."""
    data: dict[str, Any] = {"kind": kind, "content": decode_source(_read_bytes(content_file, "--content-file"))}
    if workflow is not None:
        data["workflow"] = workflow
    command_output(ctx, _get_workflows(ctx).set_library(name, data, etag=etag))


@group.group("table")
def table_group() -> None:
    """Manage shared typed table schemas."""


_record_commands(table_group, "table", "list_tables", "get_table", "delete_table")


@table_group.command("set")
@click.argument("name")
@click.option("--column", "columns", multiple=True, required=True,
              help=f"COLUMN=TYPE, TYPE one of {', '.join(_wf_mod.TABLE_COLUMN_TYPES)} (repeatable).")
@click.option("--ttl-seconds", type=int, required=True, help="Row lifetime, 60 to 2592000 seconds.")
@click.option("--etag", default=None, help="Revision to replace; omit to create only.")
@pass_context
@_errors
def table_set(ctx, name, columns, ttl_seconds, etag) -> None:
    """Create or replace a shared table's schema."""
    data = {"columns": _pairs(columns, "--column"), "ttl_seconds": ttl_seconds}
    command_output(ctx, _get_workflows(ctx).set_table(name, data, etag=etag))


@group.group("private")
def private_group() -> None:
    """Run the customer-hosted private read-only integration runner."""


@private_group.command("check")
@click.option("--config", "config_path", required=True, help="The runner's config file.")
@pass_context
@_errors
def private_check(ctx, config_path) -> None:
    """Check the config and the files it names (no network)."""
    from ..sdk.workflow_private import load_config

    config = load_config(config_path)
    command_output(ctx, {
        "oid": config["oid"],
        "poll_seconds": config["poll_seconds"],
        "actions": [{
            "workflow": a["workflow"], "sha256": a["sha256"], "step": a["step"], "action": a["action"],
            "endpoint": f"{a['endpoint']['server_name']} at {a['endpoint']['address']}:{a['endpoint']['port']}",
            "fields": sorted(a["fields"]),
        } for a in config["actions"]],
    })


@private_group.command("run")
@click.option("--config", "config_path", required=True, help="The runner's config file.")
@click.option("--once", is_flag=True, default=False, help="Poll once and exit (for a scheduler).")
@pass_context
@_errors
def private_run(ctx, config_path, once) -> None:
    """Answer private signal steps with the configured fixed reads (its own key; no CLI credential)."""
    import logging
    import signal as _signal
    import threading

    from ..sdk.workflow_private import PrivateRunner, connect, load_config

    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config(config_path)
    workflows, identity = connect(config)
    runner = PrivateRunner(config, workflows, identity)
    if once:
        command_output(ctx, runner.run_once())
        return
    stop = threading.Event()
    for sig in (_signal.SIGTERM, _signal.SIGINT):
        _signal.signal(sig, lambda *_: stop.set())
    runner.run_forever(stop)


_EXPLAIN_LAUNCH = """\
Build a start's inputs from a selected detection, sensor, set of sensors, case,
event or artifact through the source's `launch` bindings, locally. Each bound
input takes the item's field when its type matches exactly; give every other
input yourself. Nothing starts: pass the result to `workflow run start
--inputs-file`. Use the source the policy approves. `launch suggest` proposes
bindings for inputs named detection_id/detect_id, sid, sids, case_number,
case_id or artifact_id; a suggestion is never applied on its own.

  limacharlie workflow launch inputs --file wf.json --kind detection --item-file det.json \\
      --input reason="triage" > inputs.json
  limacharlie workflow run start my-flow --idempotency-key k1 --inputs-file inputs.json
"""

_EXPLAIN_INSPECT = """\
Read the exact scalar fields the run's policy lets you inspect (policy
inspect_fields), while its window (inspect_seconds from the run's creation)
lasts. A field may be absent. Nothing else of the run's data is shown. Needs
workflow.run.get, workflow.get, workflow_policy.get and workflow_policy.set.

  limacharlie workflow run inspect <run_id>
"""

_EXPLAIN_RECONCILE = """\
Record what really happened to a run's write that ended `unknown`, after you
checked the external system: applied or not_applied. The run's terminal state
is kept and one immutable event is added. Sent once. Needs workflow.run.get,
workflow.exec and workflow.approve.

  limacharlie workflow run reconcile <run_id> --expected-seq 9 --outcome not_applied
"""

_EXPLAIN_PREVIEW = """\
Run one read step of the approved source once and print its declared fields
(nothing is stored, no run is made). Only an eligible read whose arguments are
inputs or literals. --environment test (default) uses the shared connection's
test_secret; live uses the real credential. Sent once and counts against the
run quota. Needs workflow.get, workflow.set, workflow_policy.get,
workflow_policy.set, workflow.exec and secret.get.

  limacharlie workflow preview my-flow --step lookup --source-file wf.json --input sid=...
"""

_EXPLAIN_RECORDS = """\
Rows of shared typed tables (`workflow table` declares them). search lists 50
rows a page (--all follows at most --max-pages); put creates a row, or replaces
it with --etag; delete needs the row's etag. Writes are sent once. search needs
workflow.run.get, workflow_policy.get and workflow_policy.set; put and delete add
workflow.exec.

  limacharlie workflow records search seen-hosts --all
  limacharlie workflow records put seen-hosts --key host-1 --value-json '{"first": "2026-12-13T00:00:00Z"}'
"""

_EXPLAIN_MONITORS = """\
List recent monitor alerts (at most 100): workflow, kind, time, state and
the run when there is one. Fixed codes, no detail. Policies declare monitors.
Needs workflow.run.get.
"""

_EXPLAIN_RECORD_HIVES = """\
Shared Workflows records (each named by a slug; writes are fenced by --etag,
and without one only create):

  workflow connection list|get|set|delete   hive workflow_connection: a connection
      policies share by alias (shared_connections). It names secrets and never holds
      them. workflow_policy.get / .set / .del, and access to each secret named.
  workflow library list|get|set|delete      hive workflow_library: team tests
      (named after the workflow), templates and canvases. Content is JSON data,
      never run, with no secret reference. workflow.get / .set / .del.
  workflow table list|get|set|delete        hive workflow_table: a shared typed
      table's columns and row TTL. workflow_policy.get / .set / .del.
"""

_EXPLAIN_PRIVATE = """\
Run the private read-only integration runner on a host inside your network.
It answers workflow `signal` steps that name a `private_action` granted by the
policy's private_actions. It polls the org for waiting runs and acts only on a
run whose workflow, approved source digest, step and private_action all match
an action in its local config. For that action it sends one fixed HTTPS GET to
one fixed private IP, and signals back only the scalar fields the config maps.
Nothing from the cloud chooses an address, path, header or method. It never
writes to the private service.

The config (JSON; no secret in it; not writable by others):

  {"version": 1, "oid": "<oid>", "api_key_file": "/etc/lc-private/api_key",
   "poll_seconds": 30,
   "actions": [{"workflow": "enrich-asset", "sha256": "<approved digest>",
     "step": "asset", "action": "cmdb-asset",
     "endpoint": {"address": "10.20.30.40", "port": 443,
       "server_name": "cmdb.corp.internal", "ca_file": "/etc/lc-private/cmdb-ca.pem",
       "path": "/api/v2/summary", "credential_file": "/etc/lc-private/cmdb-token",
       "credential_header": "Authorization", "credential_prefix": "Bearer "},
     "fields": {"owner": "data.owner", "open_tickets": "data.tickets.0.count"}}]}

The API key file holds a dedicated org API key with exactly workflow.run.get
and workflow.exec; the runner refuses any other key. Its key id is the signal
step's responder (apikey:<id>). Secret files must be readable by the runner's
user only. The address must be a private IP literal (10/8, 172.16/12,
192.168/16, fc00::/7; never loopback, link-local or metadata). TLS 1.2+ is
verified against ca_file alone and server_name. No DNS, no proxy, no
redirects. Logs hold run ids, names and codes only.

  limacharlie workflow private check --config /etc/lc-private/runner.json
  limacharlie workflow private run --config /etc/lc-private/runner.json
"""

for _path, _text in {
    "workflow.launch": _EXPLAIN_LAUNCH,
    "workflow.launch.inputs": _EXPLAIN_LAUNCH,
    "workflow.launch.suggest": _EXPLAIN_LAUNCH,
    "workflow.run.inspect": _EXPLAIN_INSPECT,
    "workflow.run.reconcile": _EXPLAIN_RECONCILE,
    "workflow.preview": _EXPLAIN_PREVIEW,
    "workflow.records": _EXPLAIN_RECORDS,
    "workflow.records.search": _EXPLAIN_RECORDS,
    "workflow.records.put": _EXPLAIN_RECORDS,
    "workflow.records.delete": _EXPLAIN_RECORDS,
    "workflow.monitors": _EXPLAIN_MONITORS,
    "workflow.library": _EXPLAIN_RECORD_HIVES,
    "workflow.table": _EXPLAIN_RECORD_HIVES,
    "workflow.connection.list": _EXPLAIN_RECORD_HIVES,
    "workflow.connection.get": _EXPLAIN_RECORD_HIVES,
    "workflow.connection.set": _EXPLAIN_RECORD_HIVES,
    "workflow.connection.delete": _EXPLAIN_RECORD_HIVES,
    "workflow.private": _EXPLAIN_PRIVATE,
    "workflow.private.check": _EXPLAIN_PRIVATE,
    "workflow.private.run": _EXPLAIN_PRIVATE,
}.items():
    register_explain(_path, _text)


# ---------------------------------------------------------------------------
# answer (an ai.ask step's AI Session answers its run)
# ---------------------------------------------------------------------------

_EXPLAIN_ANSWER = """\
Answer the `ai.ask` step that started this AI Session, exactly once. The run
id, the step and the one-time answer token come from the session's
environment: LC_WF_RUN_ID, LC_WF_STEP and LC_WF_ANSWER_TOKEN. The token is
read from the environment only, never from a flag, and is never printed. The
organization is the session's own (LC_OID and its key).

The answer is a JSON object holding exactly the fields the step declared
(every one, no others), at most 16 KiB. It becomes the step's output; it never
approves anything. An answer that does not match is refused with nothing
recorded and the step keeps waiting: fix it and send it again before the
step's timeout. An answer after the step was answered or timed out is refused
(conflict). Sent once, never retried. Prints the receipt (run_id, state,
sha256), never the answer or the token. Needs workflow.run.get.

  limacharlie workflow answer --answer-file answer.json
  limacharlie workflow answer --answer '{"verdict": "benign", "confidence": 0.9, "reason": "..."}'
"""

register_explain("workflow.answer", _EXPLAIN_ANSWER)


def _strict_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("an object holds the same key twice")
        out[key] = value
    return out


def _answer_object(text: str, flag: str) -> dict[str, Any]:
    """Parse an answer strictly; an error names the flag and position, never the content."""
    try:
        value = load_json(text, parse_constant=_reject_constant, object_pairs_hook=_strict_object_pairs)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{flag}: invalid JSON at line {exc.lineno} column {exc.colno}: {exc.msg}") from None
    except (ValueError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and "same key twice" in str(exc) else "not a valid JSON answer"
        raise ValidationError(f"{flag}: {reason}") from None
    if not isinstance(value, dict):
        raise ValidationError(f"{flag}: must be a JSON object")
    return value


def _session_value(flag_value: str | None, flag: str, env: str) -> str:
    """A flag's value, else the session environment's; a value is never quoted back."""
    if flag_value is not None:
        if not flag_value.strip():
            raise click.UsageError(f"{flag} must not be blank.")
        return flag_value.strip()
    value = os.environ.get(env, "").strip()
    if not value:
        raise click.UsageError(
            f"${env} is not set: this command answers the ai.ask step of the workflow run that started this "
            f"AI Session" + (f" (or give {flag})." if flag else "."))
    return value


@group.command("answer")
@click.option("--run-id", default=None, help=f"The run (default: ${_wf_mod.ENV_ANSWER_RUN_ID}).")
@click.option("--step", default=None, help=f"The ai.ask step (default: ${_wf_mod.ENV_ANSWER_STEP}).")
@click.option("--answer", "answer_json", default=None, help="The answer as a JSON object: exactly the fields the step declared.")
@click.option("--answer-file", default=None, help="The answer as a JSON object in a file ('-' for stdin).")
@pass_context
@_errors
def answer_cmd(ctx, run_id, step, answer_json, answer_file) -> None:
    """Answer the ai.ask step that started this AI Session (sent once; the token comes from $LC_WF_ANSWER_TOKEN)."""
    if (answer_json is None) == (answer_file is None):
        raise click.UsageError("Give exactly one of --answer or --answer-file.")
    run_id = _session_value(run_id, "--run-id", _wf_mod.ENV_ANSWER_RUN_ID)
    step = _session_value(step, "--step", _wf_mod.ENV_ANSWER_STEP)
    token = _session_value(None, "", _wf_mod.ENV_ANSWER_TOKEN)
    if answer_file is not None:
        raw = _read_bytes(answer_file, "--answer-file")
        if len(raw) > _wf_mod.MAX_REQUEST_BYTES:
            raise ValidationError(f"--answer-file: the file is over {_wf_mod.MAX_REQUEST_BYTES} bytes")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValidationError("--answer-file: the file is not valid UTF-8") from None
        answer = _answer_object(text, "--answer-file")
    else:
        answer = _answer_object(answer_json, "--answer")
    command_output(ctx, _get_workflows(ctx).submit_answer(run_id, step, token, answer))


# ---------------------------------------------------------------------------
# Monthly run usage and caps
# ---------------------------------------------------------------------------

_EXPLAIN_USAGE = """\
Show a UTC month's run usage and the monthly run caps (experimental; where the
service announces `run_budgets`). Reads only. Needs workflow.run.get.

One unit is one accepted new root run: a manual or contextual launch, a D&R
start, a schedule or a signed webhook. Direct targeting counts once. A
for_each_org batch instead counts one controller unit per started target.
Other steps, waits, retries, subflows,
recoveries, approvals, previews, simulations and tests are not counted, nor
the same start repeated with its idempotency key. A run that later fails,
times out or is cancelled still counts; a run lost to a confirmed platform
failure is `credited` back, so `units` = started - credited. Each row also
counts starts by trigger (manual, dr, schedule, webhook).

`limit` is the cap in force now, also when reading an earlier month: -1 is
unlimited, 0 stops every new start, otherwise the runs allowed per UTC month.
A start is refused with `run_budget_exceeded` when either the organization's
or the workflow's cap is reached; runs already started continue. Usage resets
at `resets_at` (the start of the next UTC month); caps stay until changed.
Other limits (starts per hour, concurrency, AI budgets) are separate. These
are run counts, not prices: nothing here is billed.

Each row gets an `assessment`: status (unlimited, stopped, reached, alert at
80%, ok), runs `available`, `used_percent` and, for the current month, a
`forecast` labelled as an estimate (the pace so far, over the whole month).

  limacharlie workflow usage                          (organization + first page)
  limacharlie workflow usage --all                    (every workflow)
  limacharlie workflow usage --workflow triage --month 2026-11
"""

_EXPLAIN_BUDGET = """\
Set monthly run caps (experimental). Needs workflow.run.get,
workflow_policy.get and workflow_policy.set.

`budget set` changes one cap in the current organization. It is fenced by the
cap's version from `workflow usage` ("0" for a cap never set): if anyone
changed the cap since, the service answers `conflict` and writes nothing. It
is sent once and never retried.

  limacharlie workflow usage --workflow triage        (read limit and version)
  limacharlie workflow budget set --workflow triage --limit 5000 --expected-version <version>
  limacharlie workflow budget set --limit unlimited --expected-version 0   (the organization)

A cap lasts every month until changed, and stays with a workflow's name when
it is deleted and created again. Lowering a cap below what is used stops new
starts at once; it never stops a run already started.

For many organizations, declare the caps in an allocation file. Only the
organizations and workflows it names are read or written; nothing is
selected for you:

  {"total": 50000,
   "orgs": [{"oid": "<oid>", "label": "acme", "limit": 20000,
             "workflows": {"triage": 5000, "enrich": -1}},
            {"oid": "<oid>", "label": "globex", "environment": "globex", "limit": 30000}]}

`total` is optional; when given, every organization needs a finite limit and
the limits must add up to at most `total`. A cap left out of the file is
neither read nor changed. `environment` names the configured credentials
(`limacharlie auth`) to use for that organization; without it the default
credentials are used. The credentials need the permissions above in every
organization listed (workflow.run.get alone for report and verify).

  limacharlie workflow budget plan --allocations caps.json --out plan.json
  limacharlie workflow budget apply --allocations caps.json --plan plan.json
  limacharlie workflow budget verify --allocations caps.json
  limacharlie workflow budget report --allocations caps.json [--month 2026-11] [--workflows]

`plan` reads only and lists each write with the version it read and whether
the new cap is below what is already used. `apply` sends exactly the writes
of a plan made from the same file, once each: a cap changed since the plan is
a `conflict` and left alone, a lost answer is `unknown` (run verify). With a
fleet total, apply checks every live organization limit first. Reductions must
all succeed before any increases. Nothing is retried. Plan again and apply the
new plan. `verify` reports every declared cap that differs. `report` adds up
the month's usage over the listed organizations; `partial` is true when one
could not be read. Each exits 4 when something is not as declared, not
applied or not read.
"""

for _path, _text in {
    "workflow.usage": _EXPLAIN_USAGE,
    "workflow.budget": _EXPLAIN_BUDGET,
    "workflow.budget.set": _EXPLAIN_BUDGET,
    "workflow.budget.plan": _EXPLAIN_BUDGET,
    "workflow.budget.apply": _EXPLAIN_BUDGET,
    "workflow.budget.verify": _EXPLAIN_BUDGET,
    "workflow.budget.report": _EXPLAIN_BUDGET,
}.items():
    register_explain(_path, _text)


def _assessed(answer: dict[str, Any]) -> dict[str, Any]:
    from ..sdk.workflow_budgets import assess

    month = answer["month"]
    out = dict(answer)
    out["organization"] = {**answer["organization"], "assessment": assess(answer["organization"], month)}
    out["workflows"] = [{**row, "assessment": assess(row, month)} for row in answer["workflows"]]
    return out


def _cli_limit(value: str) -> int:
    from ..sdk.workflows import UNLIMITED_RUNS, check_run_limit

    if value == "unlimited":
        return UNLIMITED_RUNS
    try:
        return check_run_limit(value)
    except ValidationError as exc:
        raise ValidationError(f"--limit: {exc} (or 'unlimited')") from None


def _fleet(ctx: click.Context, allocations_file: str) -> tuple[dict[str, Any], Callable[[dict[str, Any]], Workflows]]:
    """Read an allocation file and build the per-organization client factory."""
    from ..config import list_environments
    from ..sdk.workflow_budgets import check_allocations

    allocations = check_allocations(_read_json_object(allocations_file, "--allocations"))
    named = {o["environment"] for o in allocations["orgs"] if o["environment"]}
    if named:
        known = set(list_environments())
        missing = sorted(named - known)
        if missing:
            raise ValidationError(f"--allocations names environments that are not configured: {', '.join(missing)}")

    def workflows_for(org: dict[str, Any]) -> Workflows:
        client = Client(
            oid=org["oid"],
            environment=org.get("environment") or ctx.obj.environment,
            print_debug_fn=ctx.obj.debug_fn,
            debug_full_response=ctx.obj.debug_full,
            debug_curl=ctx.obj.debug_curl,
            debug_verbose=ctx.obj.debug_verbose,
        )
        return Workflows(Organization(client))

    return allocations, workflows_for


def _concurrency_option(fn: Callable[..., Any]) -> Callable[..., Any]:
    return click.option("--concurrency", type=int, default=8, show_default=True,
                        help="Organizations handled at once (1-16).")(fn)


@group.command("usage")
@click.option("--month", default=None, help="YYYY-MM (UTC): the current month (default) or one of the 12 before.")
@click.option("--workflow", default=None, help="Only this workflow (also when it has no usage or cap).")
@click.option("--after", default=None, help="The `next` of the previous page.")
@click.option("--all", "fetch_all", is_flag=True, default=False, help="Follow every page.")
@pass_context
@_errors
def usage_cmd(ctx, month, workflow, after, fetch_all) -> None:
    """Show a month's run usage and the monthly run caps (reads only)."""
    workflows = _get_workflows(ctx)
    if fetch_all:
        if workflow is not None or after is not None:
            raise ValidationError("--all takes neither --workflow nor --after")
        answer = workflows.list_run_usage(month)
    else:
        answer = workflows.get_run_usage(month, workflow=workflow, after=after)
    command_output(ctx, _assessed(answer))


@group.group("budget")
def budget_group() -> None:
    """Set monthly run caps, for one organization or many from a file."""


@budget_group.command("set")
@click.option("--workflow", default=None, help="The workflow; the organization's cap when omitted.")
@click.option("--limit", "limit", required=True,
              help="Runs per UTC month: 1-1000000000, 0 (stop new starts) or 'unlimited' (-1).")
@click.option("--expected-version", required=True, help="The cap's version from `workflow usage` (\"0\" if never set).")
@pass_context
@_errors
def budget_set(ctx, workflow, limit, expected_version) -> None:
    """Set one monthly run cap, fenced by its version (sent once)."""
    command_output(ctx, _get_workflows(ctx).set_run_budget(_cli_limit(limit), expected_version, workflow=workflow))


@budget_group.command("plan")
@click.option("--allocations", "allocations_file", required=True, help="The allocation file (JSON).")
@click.option("--out", "out_file", default=None, help="Also write the plan to this file, for `budget apply`.")
@_concurrency_option
@pass_context
@_errors
def budget_plan(ctx, allocations_file, out_file, concurrency) -> None:
    """Read the declared caps and list the writes that would match the file (reads only)."""
    from ..sdk.workflow_budgets import plan_budgets

    allocations, workflows_for = _fleet(ctx, allocations_file)
    plan = plan_budgets(workflows_for, allocations, concurrency=concurrency)
    if out_file is not None:
        _write_bytes(out_file, json.dumps(plan, indent=2) + "\n")
    if out_file != "-":
        command_output(ctx, plan)
    if plan["errors"]:
        ctx.exit(EXIT_REFUSED)


@budget_group.command("apply")
@click.option("--allocations", "allocations_file", required=True, help="The allocation file the plan was made from.")
@click.option("--plan", "plan_file", required=True, help="The plan `budget plan --out` wrote.")
@_concurrency_option
@pass_context
@_errors
def budget_apply(ctx, allocations_file, plan_file, concurrency) -> None:
    """Send a plan's writes once each, fenced by the versions it read (never retried)."""
    from ..sdk.workflow_budgets import apply_plan, check_plan

    allocations, workflows_for = _fleet(ctx, allocations_file)
    planned = check_plan(_read_json_object(plan_file, "--plan"), allocations)
    result = apply_plan(workflows_for, planned, concurrency=concurrency)
    command_output(ctx, result)
    if result["conflicts"] or result["unknown"] or result["failed"]:
        ctx.exit(EXIT_REFUSED)


@budget_group.command("verify")
@click.option("--allocations", "allocations_file", required=True, help="The allocation file (JSON).")
@_concurrency_option
@pass_context
@_errors
def budget_verify(ctx, allocations_file, concurrency) -> None:
    """Report every declared cap that differs from the file (reads only)."""
    from ..sdk.workflow_budgets import verify_budgets

    allocations, workflows_for = _fleet(ctx, allocations_file)
    result = verify_budgets(workflows_for, allocations, concurrency=concurrency)
    command_output(ctx, result)
    if not result["in_sync"]:
        ctx.exit(EXIT_REFUSED)


@budget_group.command("report")
@click.option("--allocations", "allocations_file", required=True, help="The allocation file naming the organizations.")
@click.option("--month", default=None, help="YYYY-MM (UTC); default the current month by this computer's clock.")
@click.option("--workflows", "include_workflows", is_flag=True, default=False,
              help="Also list every workflow of each organization.")
@_concurrency_option
@pass_context
@_errors
def budget_report(ctx, allocations_file, month, include_workflows, concurrency) -> None:
    """Add up a month's run usage over the listed organizations (reads only)."""
    from ..sdk.workflow_budgets import fleet_report

    allocations, workflows_for = _fleet(ctx, allocations_file)
    report = fleet_report(workflows_for, allocations, month=month, include_workflows=include_workflows,
                          concurrency=concurrency)
    command_output(ctx, report)
    if report["partial"]:
        ctx.exit(EXIT_REFUSED)


from . import _workflow_org  # noqa: E402

_workflow_org.register(group, _errors, _inputs_options, _inputs, _read_source, _get_controller)
