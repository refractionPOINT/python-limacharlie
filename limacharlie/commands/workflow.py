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
import sys
from typing import Any, Callable

import click

from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..errors import LimaCharlieError, ValidationError
from ..output import detect_output_format, format_output
from ..sdk.organization import Organization
from ..sdk.workflows import (
    Workflows,
    WorkflowsError,
    build_policy,
    decode_source,
    source_sha256,
)
from ._output_helpers import command_output

# A well-formed answer that says "no" (invalid simulation, incompatible story):
# the CLI's validation exit code.
EXIT_REFUSED = 4

_STRUCTURED = ("json", "yaml", "toon", "jsonl")


# ---------------------------------------------------------------------------
# Explain texts
# ---------------------------------------------------------------------------

_EXPLAIN_GROUP = """\
Author, publish and run Workflows (experimental; enabled per region, so these
commands answer "not enabled" elsewhere).

A workflow is two records under the same slug (^[a-z][a-z0-9_-]{0,63}$):

  - the source, hive `workflow`: the definition as JSON text, stored byte for
    byte (workflow save / get / list / delete);
  - the policy, hive `workflow_policy`: the SHA-256 of the exact source it
    approves and what the workflow may do (allow_manual, dr_rules, identity,
    http_hosts, extensions). Everything absent is denied.

The two have separate permissions on purpose. Saving a source never touches the
policy, and a changed source does not run until a policy writer pins its new
digest. The digest covers the file's exact bytes, final newline included:
reformatting the JSON changes it (`workflow digest` computes it locally).

Authoring loop (steps 1-4 store and run nothing; they need workflow.set):

  1. limacharlie workflow catalog                       (actions, limits, an example)
  2. write the source file
  3. limacharlie workflow validate --file wf.json
  4. limacharlie workflow simulate --file wf.json --inputs-json '{...}' --mocks-file mocks.json
  5. limacharlie workflow save my-flow --file wf.json   (create; --etag to replace)
  6. a policy writer: limacharlie workflow policy set my-flow --source-file wf.json --allow-manual ...
     (or, for a new revision: workflow policy pin my-flow --source-file wf.json)
  7. limacharlie workflow run start my-flow --idempotency-key <your key> --inputs-json '{...}'

An exported story can be converted to a draft source with `workflow import-story`
(a draft only: review, validate and save it yourself).

Permissions: workflow.set (save, validate, simulate, catalog, import-story),
workflow.get / workflow.del (read / delete sources), workflow_policy.get / .set /
.del (policies), workflow.exec (start), workflow.run.get (read runs),
workflow.approve + workflow.run.get (approve / deny), workflow.cancel (cancel).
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
(no newline added); --source prints them to stdout. Needs workflow.get.

  limacharlie workflow get my-flow --source-out wf.json
"""

_EXPLAIN_SAVE = """\
Store a source from a file's exact bytes. Without --etag the record is created
and the write is refused if it exists; with --etag (from `workflow get`) it
replaces that revision. Saving never writes the policy: the new digest runs only
after a policy writer pins it. Needs workflow.set.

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

Binding --identity also needs access to that secret.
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

  limacharlie workflow run start my-flow --idempotency-key enrollment-42 \\
      --inputs-json '{"sid": "...", "register": true}'
"""

_EXPLAIN_RUN_LIST = """\
List runs, newest first (50 per page). --state approval lists the runs waiting
for an approval. --all follows every page. Needs workflow.run.get.
"""

_EXPLAIN_RUN_GET = """\
Read a run: its state, current step, pending approval (approval_id,
next_action) and ordered events. Needs workflow.run.get.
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
    "workflow.save": _EXPLAIN_SAVE,
    "workflow.delete": _EXPLAIN_DELETE,
    "workflow.policy": _EXPLAIN_POLICY,
    "workflow.policy.set": _EXPLAIN_POLICY_SET,
    "workflow.policy.pin": _EXPLAIN_POLICY_PIN,
    "workflow.run.start": _EXPLAIN_RUN_START,
    "workflow.run.list": _EXPLAIN_RUN_LIST,
    "workflow.run.get": _EXPLAIN_RUN_GET,
    "workflow.run.approve": _EXPLAIN_RUN_DECIDE,
    "workflow.run.deny": _EXPLAIN_RUN_DECIDE,
    "workflow.run.cancel": _EXPLAIN_RUN_CANCEL,
}.items():
    register_explain(_path, _text)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_workflows(ctx: click.Context) -> Workflows:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return Workflows(Organization(client))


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
        value = json.loads(text, parse_constant=_reject_constant)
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


def _digest_from(source_file: str | None, sha256: str | None) -> str:
    if source_file is None and sha256 is None:
        raise ValidationError("give --source-file (the exact source you reviewed) or --sha256")
    digest = source_sha256(_read_bytes(source_file, "--source-file")) if source_file is not None else None
    if sha256 is not None and digest is not None and sha256 != digest:
        raise ValidationError(f"--sha256 {sha256} is not the digest of --source-file ({digest})")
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
@pass_context
@_errors
def get_cmd(ctx, name, source_only, source_out) -> None:
    """Read a workflow source record."""
    if source_only and source_out:
        raise ValidationError("use --source or --source-out, not both")
    record = _get_workflows(ctx).get_workflow(name)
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
@pass_context
@_errors
def save_cmd(ctx, name, file_path, etag) -> None:
    """Store a workflow source (never writes the policy)."""
    command_output(ctx, _get_workflows(ctx).save_workflow(name, _read_source(file_path), etag=etag))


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
@click.option("--etag", default=None, help="Revision to replace whole; omit to create only.")
@pass_context
@_errors
def policy_set(ctx, name, source_file, sha256, allow_manual, dr_rules, identity, http_hosts, extensions, etag) -> None:
    """Write a whole policy (create, or replace a revision with --etag)."""
    policy = build_policy(
        _digest_from(source_file, sha256),
        allow_manual=allow_manual,
        dr_rules=list(dr_rules),
        identity=identity,
        http_hosts=list(http_hosts),
        extensions=list(extensions),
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
@click.option("--cursor", default=None, help="The cursor of the previous page.")
@click.option("--all", "fetch_all", is_flag=True, default=False, help="Follow every page and print all runs.")
@pass_context
@_errors
def run_list(ctx, state, cursor, fetch_all) -> None:
    """List runs, newest first."""
    wf = _get_workflows(ctx)
    if fetch_all:
        if cursor:
            raise ValidationError("--all starts from the first page; drop --cursor")
        command_output(ctx, list(wf.iter_runs(state=state)))
        return
    command_output(ctx, wf.list_runs(state=state, cursor=cursor))


@run_group.command("get")
@click.argument("run_id")
@pass_context
@_errors
def run_get(ctx, run_id) -> None:
    """Read a run with its pending approval and events."""
    command_output(ctx, _get_workflows(ctx).get_run(run_id))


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
