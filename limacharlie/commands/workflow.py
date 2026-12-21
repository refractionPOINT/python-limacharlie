"""Offline authoring and explicit Workflows operations."""

from __future__ import annotations

import functools
import json
from pathlib import Path

import click

from ..client import Client
from ..discovery import register_explain
from ..errors import LimaCharlieError
from ..sdk.organization import Organization
from ..sdk._workflow_packages import _wait
from ..sdk.workflows import Workflows, WorkflowsError, render, webhook_headers
from ..workflow import Toolchain, WorkflowProject, package_sha256, profile_sha256
from ..workflow.contract import DEFS, ROUTES, SCHEMA, canonical, loads, sha256, validate
from ..workflow.toolchain import MAX_REQUEST, read_file, write_file
from ._output_helpers import command_output


def _get_workflows(ctx):
    return Workflows(
        Organization(
            Client(
                oid=ctx.obj.oid,
                environment=ctx.obj.environment,
                print_debug_fn=ctx.obj.debug_fn,
                debug_full_response=ctx.obj.debug_full,
                debug_curl=ctx.obj.debug_curl,
                debug_verbose=ctx.obj.debug_verbose,
            )
        )
    )


def _output(ctx, result, *, discovery=False):
    if isinstance(result, dict):
        result = {k: v for k, v in result.items() if k != "package" or "diagnostics" not in result}
    command_output(ctx, result)
    if (
        not discovery
        and isinstance(result, dict)
        and (
            result.get("ok") is False
            or result.get("state")
            in {
                "incomplete",
                "nondeterministic",
                "blocked",
                "failed",
                "timed_out",
                "needs_resolution",
            }
            or result.get("blockers")
        )
    ):
        ctx.exit(4)


def _command(fn, *, discovery=False):
    @click.pass_context
    @functools.wraps(fn)
    def command(ctx, *args, **kwargs):
        try:
            _output(ctx, fn(ctx, *args, **kwargs), discovery=discovery)
        except LimaCharlieError as exc:
            info = {"error": exc.raw_message, "status": exc.status_code}
            if isinstance(exc, WorkflowsError):
                info.update(
                    error_code=exc.error_code,
                    reason_code=exc.reason_code,
                    field=exc.field,
                    retryable=exc.retryable,
                    retry_after_ms=exc.retry_after_ms,
                )
            click.echo(json.dumps(info), err=True)
            ctx.exit(exc.exit_code)
        except (ValueError, OSError, KeyError, RecursionError, TypeError) as exc:
            # Never echo input bytes, URLs, credentials or parser excerpts.
            message = str(exc) if type(exc) is ValueError else "invalid or unreadable workflow file"
            click.echo(
                json.dumps(
                    {
                        "version": 1,
                        "ok": False,
                        "diagnostics": [
                            {"code": "invalid", "severity": "error", "message": message}
                        ],
                    }
                ),
                err=True,
            )
            ctx.exit(4)

    return command


@click.group("workflow")
def group():
    """Publish projects, render Hive records and inspect activation status.

    Publish a locked project, then sync the rendered workflow and workflow_policy
    records. Writing an enabled policy activates it. Optional review accepts a
    different user or API key with workflow.approve.
    """


register_explain(
    "workflow",
    """Use tool install with the distributor's binary and manifest, the
manifest SHA-256 from a trusted source and the absolute path of a local CPython
3.13, then init, lock, validate, build and test without an account. Use schema NAME for exact request
shapes. Use render offline for two v3 records, publish for regional verification,
then sync push --hive-workflow --hive-workflow-policy. Writing the enabled policy
activates it. Inspect status get or status list. If require_review is true, another
user or API key with workflow.approve can use review target, then review approve
or review deny. Retain the same idempotency key on an uncertain submission.""",
)


def _parent(path):
    parent = group
    for name in path.split():
        if name not in parent.commands:
            parent.add_command(click.Group(name))
        parent = parent.commands[name]
    return parent


def _add(path, callback, params, help_text, *, discovery=False):
    prefix, _, name = path.rpartition(" ")
    _parent(prefix).add_command(
        click.Command(
            name, params=params, help=help_text, callback=_command(callback, discovery=discovery)
        )
    )


def _file(path, limit=MAX_REQUEST):
    if str(path) == "-":
        data = click.get_binary_stream("stdin").read(limit + 1)
        if len(data) > limit:
            raise ValueError("workflow file too large")
        return data
    return read_file(Path(path), limit)


def _doc(path):
    return loads(_file(path))


def _write(path, data):
    if str(path) == "-":
        raise ValueError("use a private output file")
    write_file(Path(path), data)


@_parent("tool").command("install")
@click.option("--binary", type=Path, required=True, help="Distributor workflow-tool executable.")
@click.option("--manifest", type=Path, required=True, help="Distributor platform manifest.")
@click.option(
    "--sha256",
    required=True,
    help="SHA-256 of the manifest from a source you trust independently of the files.",
)
@click.option(
    "--python",
    type=Path,
    required=True,
    help="Absolute path of a trusted local CPython 3.13 for the compiler.",
)
@_command
def install(ctx, binary, manifest, sha256, python):
    """Install a distributor workflow-tool with a local compiler Python.

    The manifest digest pins the executable, platform, compiler, catalog and
    runtime pins. The interpreter is your local choice, resolved and pinned
    in a private receipt. Never downloads or searches PATH.
    """
    return Toolchain.install(binary, manifest, sha256, python)


@_parent("tool").command("verify")
@_command
def verify(ctx):
    """Recheck the distributor pins, the local compiler Python and the catalog."""
    return Toolchain().verify()


@group.command("schema")
@click.argument("name")
@_command
def schema(ctx, name):
    """Show the schema for a named type or public operation."""
    if name in ROUTES:
        name = ROUTES[name]["request"]
    if name not in DEFS:
        raise ValueError("unknown schema or public operation")
    return {**SCHEMA, "$ref": "#/$defs/" + name}


@_parent("template").command("list")
@_command
def templates(ctx):
    """List built-in offline starters for the installed runtime."""
    return WorkflowProject().templates()


@group.command("init")
@click.option("--template", default="decision@1", help="Built-in template ID and version.")
@click.option("--template-sha256", help="Expected project hash from template list.")
@click.argument("directory", type=Path)
@_command
def init(ctx, directory, template, template_sha256):
    """Create a new decision project with synthetic cases and editor stubs."""
    WorkflowProject(directory).init(template=template, template_sha256=template_sha256)
    return {"project": str(directory)}


def _project_command(name, description):
    def run(ctx, project, wheels_dir, locked=True, out=None):
        p = WorkflowProject(project, wheels_dir=wheels_dir)
        if name == "lock":
            return p.lock()
        if name == "validate":
            return p.validate()
        if name == "build":
            return p.build(out)
        if name == "vendor":
            return {"wheels": p.vendor(out)}
        p.stubs(out)
        return {"stubs": str(out)}

    params = [
        click.Option(["--project"], type=Path, default="."),
        click.Option(["--wheels-dir"], type=Path),
    ]
    if name != "lock":
        params.append(
            click.Option(
                ["--locked"], is_flag=True, default=True, help="Always require an exact lock."
            )
        )
    if name in {"build", "vendor", "stubs"}:
        params.append(click.Option(["--out"], type=Path, required=True))
    _add(name, run, params, description)


_project_command("lock", "Verify the offline pylock and freeze the installed toolchain.")
_project_command("validate", "Validate locked source files without importing them.")
_project_command("build", "Write the verified immutable Bundle to a file.")
_project_command("vendor", "Copy locked wheels to a new directory.")
_project_command("stubs", "Generate project input, config, read and activity editor hints.")


@group.command("digest")
@click.option("--package", required=True)
@_command
def digest(ctx, package):
    """Verify a bundle and show its artifact digest."""
    return {"artifact_sha256": WorkflowProject().digest(_doc(package))}


@group.command("test")
@click.option("--package", required=True)
@click.option("--case", help="Select SUITE/CASE for a diagnostic run.")
@click.option("--junit", type=Path)
@_command
def test(ctx, package, case, junit):
    """Run the embedded suite offline. Local reports never confer release authority."""
    try:
        return WorkflowProject().test(_doc(package), case=case, junit_path=junit)
    except (ValueError, OSError, KeyError, RecursionError, TypeError):
        if junit is not None:
            from ..workflow.project import junit as harness_report

            write_file(junit, harness_report({"ok": False}))
        raise


@group.command("simulate")
@click.option("--package", required=True)
@click.option("--case")
@click.option("--suite")
@_command
def simulate(ctx, package, case, suite):
    """Run offline diagnostics with an optional version 2 suite."""
    return WorkflowProject().simulate(
        _doc(package), suite=_doc(suite) if suite else None, case=case
    )


@group.command("replay")
@click.option("--package", required=True)
@click.option("--evidence", required=True)
@click.option("--candidate")
@_command
def replay(ctx, package, evidence, candidate):
    """Replay a deliberately exported observation bundle offline."""
    return WorkflowProject().replay(
        _doc(package), _doc(evidence), candidate=_doc(candidate) if candidate else None
    )


@group.command("package-sha256")
@click.option("--project", type=Path, default=".")
@click.option("--wheels-dir", type=Path)
@_command
def package_digest(ctx, project, wheels_dir):
    """Hash a locked project and its wheels offline."""
    return {"package_sha256": package_sha256(project, wheels_dir=wheels_dir)}


@group.command("profile-sha256")
@click.option("--file", required=True, help="One non-secret profile as JSON.")
@_command
def profile_digest(ctx, file):
    """Hash a profile offline, including all nested configuration values."""
    return {"profile_sha256": profile_sha256(_doc(file))}


@group.command("render")
@click.argument("name")
@click.option("--project", type=Path, default=".")
@click.option("--wheels-dir", type=Path)
@click.option("--profile", default="default", show_default=True)
@click.option("--profile-file", required=True, help="One non-secret profile as JSON.")
@click.option("--policy-file", help="JSON grants and controls. Defaults to no grants.")
@click.option("--out", required=True, help="Destination sync YAML with both enabled records.")
@_command
def render_command(ctx, name, project, wheels_dir, profile, profile_file, policy_file, out):
    """Render two v3 Hive records offline. Pushing the enabled policy activates it."""
    from ..sdk.configs import _dump_push_config

    config = render(
        project,
        name,
        _doc(profile_file),
        profile_name=profile,
        policy=_doc(policy_file) if policy_file else None,
        wheels_dir=wheels_dir,
    )
    _write(out, _dump_push_config(config).encode())
    policy = config["hives"]["workflow_policy"][name]["data"]
    return {k: policy[k] for k in ("package_sha256", "profile_sha256")}


@group.command("save")
@click.argument("name")
@click.option("--package-sha256", required=True)
@click.option("--bindings-file", required=True, help="A JSON map of non-secret profiles.")
@click.option("--etag", required=True, help="Observed candidate etag, or 0 for create only.")
@click.option(
    "--expected-version", required=True, help="Observed write version; empty for creation."
)
@_command
def save(ctx, name, package_sha256, bindings_file, etag, expected_version):
    """Save a workflow candidate with workflow.set. Does not change policy."""
    return _get_workflows(ctx).save_workflow(
        name, package_sha256, _doc(bindings_file), etag=etag, expected_version=expected_version
    )


@_parent("policy").command("set")
@click.argument("name")
@click.option("--file", required=True, help="Complete v3 policy data as JSON.")
@click.option("--etag", required=True, help="Observed policy etag or 0 for creation.")
@click.option(
    "--expected-version", required=True, help="Observed write version, empty for creation."
)
@_command
def set_policy(ctx, name, file, etag, expected_version):
    """Write policy with workflow_policy.set. An enabled policy activates on write."""
    return _get_workflows(ctx).save_policy(
        name, _doc(file), etag=etag, expected_version=expected_version
    )


@_parent("webhook").command("sign")
@click.argument("workflow")
@click.option("--secret-file", required=True, help="Exact secret bytes. Do not append a newline.")
@click.option("--delivery-id", required=True)
@click.option("--file", required=True, help="Exact input object bytes.")
@_command
def sign(ctx, workflow, secret_file, delivery_id, file):
    """Sign a webhook for the explicit --oid without sending it."""
    raw = _file(file, 65536)
    headers = webhook_headers(_file(secret_file, 65536), ctx.obj.oid, workflow, delivery_id, raw)
    return {
        "workflow": workflow,
        "body": raw.decode(),
        "timestamp": headers["X-Workflow-Timestamp"],
        "id": delivery_id,
        "signature": headers["X-Workflow-Signature"],
    }


@group.command("publish")
@click.option("--project", type=Path, default=".")
@click.option("--idempotency-key", required=True, help="Stable key for this publication.")
@click.option("--wheels-dir", type=Path)
@click.option(
    "--target",
    multiple=True,
    help="Repeat for every same-region recipient, including this org if desired. Requires workflow.set.",
)
@click.option(
    "--wait",
    type=click.IntRange(0, 3600),
    default=600,
    show_default=True,
    help="Seconds to wait for verification and grants. Use 0 for the build receipt.",
)
@_command
def publish(ctx, project, idempotency_key, wheels_dir, target, wait):
    """Upload a locked project and report package_sha256. Wait for grants by default.

    Requires workflow.get and workflow.set. Leaves Hive records unchanged.
    """
    return _get_workflows(ctx).publish(
        project,
        idempotency_key=idempotency_key,
        wheels_dir=wheels_dir,
        targets=list(target) or None,
        wait=wait,
    )


@_parent("package").command("download")
@click.option("--artifact-sha256", required=True)
@click.option("--out", required=True)
@_command
def download(ctx, artifact_sha256, out):
    """Fetch the complete package including exact source and map with workflow.get."""
    bundle = _get_workflows(ctx).download_package(artifact_sha256)
    _write(out, canonical(bundle))
    return {"artifact_sha256": artifact_sha256}


@_parent("evidence").command("download")
@click.option("--export-id", required=True)
@click.option("--out", required=True)
@_command
def download_evidence(ctx, export_id, out):
    """Read expiring export chunks and verify the complete private file."""
    data = _get_workflows(ctx).download_evidence(export_id)
    _write(out, data)
    return {"export_id": export_id, "size": len(data), "sha256": sha256(data)}


def _resource(prefix, hive):
    def listing(ctx, cursor, limit):
        return _get_workflows(ctx).list_records(hive, cursor=cursor, limit=limit)

    def get(ctx, name):
        return _get_workflows(ctx).get_record(hive, name)

    def set_data(ctx, name, file, etag):
        return _get_workflows(ctx).set_resource(hive, name, _doc(file), etag=etag)

    def delete(ctx, name, etag=None, expected_version=None):
        return _get_workflows(ctx).delete_record(
            hive, name, etag=etag, expected_version=expected_version
        )

    def add(verb, callback, params):
        _add(
            (prefix + " " + verb).strip(), callback, params, f"{verb.capitalize()} {hive} records."
        )

    add(
        "list",
        listing,
        [click.Option(["--cursor"]), click.Option(["--limit"], type=int, default=100)],
    )
    add("get", get, [click.Argument(["name"])])
    delete_params = [click.Argument(["name"])]
    if hive in {"workflow", "workflow_policy"}:
        delete_params.extend(
            [
                click.Option(["--etag"], required=True),
                click.Option(["--expected-version"], required=True),
            ]
        )
    add("delete", delete, delete_params)
    if hive not in {"workflow", "workflow_policy"}:
        add(
            "set",
            set_data,
            [
                click.Argument(["name"]),
                click.Option(["--file"], required=True),
                click.Option(["--etag"], required=True, help="Use 0 for create only."),
            ],
        )


_resource("", "workflow")
for _hive in ("policy", "connection", "library", "table"):
    _resource(_hive, "workflow_" + _hive)


_COMMANDS = {
    "get_authoring_catalog": "authoring catalog",
    "compile_project": "builds compile",
    "get_build_report": "builds report",
    "get_release_details": "release details",
    "catalog": "catalog",
    "change_records": "records change",
    "list_queue": "queue list",
    "get_health": "health get",
    "list_health": "health list",
    "list_release_history": "history",
    "get_plan_view": "package plan",
    "get_run_graph": "run graph",
    "get_step_io": "run io",
    "search_records": "records search",
    "check_connection": "connection check",
    "preview_read": "reads preview",
    "create_read_session": "reads open",
    "draft_read": "reads sample",
    "get_read_session": "reads get",
    "close_read_session": "reads close",
    "create_upload": "package upload",
    "get_build": "builds get",
    "cancel_build": "builds cancel",
    "get_package": "package get",
    "get_blob": "package blob",
    "test_package": "package test",
    "get_release": "release get",
    "get_current_release": "release current",
    "get_activation_status": "status get",
    "list_activation_status": "status list",
    "get_review_target": "review target",
    "add_review": "review approve",
    "list_releases": "review list",
    "revoke": "policy revoke",
    "clear_revocation": "policy clear",
    "start_run": "run start",
    "get_run": "run get",
    "list_runs": "run list",
    "observe_runs": "run observe",
    "list_jobs": "run jobs",
    "list_events": "run events",
    "inspect_run": "run inspect",
    "get_approval": "run approval",
    "decide": "run decide",
    "cancel_run": "run cancel",
    "signal_run": "run signal",
    "recover_run": "run recover",
    "reconcile_run": "run reconcile",
    "list_obligations": "run obligations",
    "callback": "callback",
    "start_webhook_run": "webhook send",
    "get_schedule": "schedule get",
    "list_monitors": "monitors",
    "operations": "operations",
    "run_usage": "usage",
    "set_run_budget": "budget set",
    "get_run_budget": "budget get",
    "create_replay": "run replay",
    "get_replay": "replays get",
    "search_evidence": "evidence search",
    "get_evidence": "evidence get",
    "export_evidence": "evidence export",
    "get_export": "evidence status",
    "read_export": "evidence read",
    "delete_evidence": "evidence delete",
}


# Generated commands that also take the workflow name as a positional NAME.
_POSITIONAL_WORKFLOW = {
    "start_run",
    "list_queue",
    "get_health",
    "list_release_history",
    "get_activation_status",
    "get_current_release",
}
_FIELD_HELP = {
    "key": "Batch key: events with the same key and source org go to the run that owns it, or start one.",
    "start_at_ms": "Hold a new keyed run until this epoch ms (at most 7 days ahead). Not with --delay.",
}
_FLAG_HELP = {
    "flush": "Start now, and wake the run that owns this key if it is waiting.",
    "release": "Release ownership of the key after this step.",
    "dry_run": "Run every check without changing anything.",
}


def parse_duration(text) -> int:
    """Parse ``90``, ``90s``, ``15m``, ``1h30m`` or ``2d`` into whole seconds (0-604800)"""
    import re

    text = str(text).strip()
    if re.fullmatch(r"[0-9]{1,7}", text):
        seconds = int(text)
    else:
        parts = re.fullmatch(r"(?:([0-9]+)d)?(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?", text)
        if not text or parts is None:
            raise ValueError("invalid duration, use 90, 90s, 15m or 1h30m")
        d, h, m, sec = (int(x or 0) for x in parts.groups())
        seconds = ((d * 24 + h) * 60 + m) * 60 + sec
    if not 0 <= seconds <= 604800:
        raise ValueError("delay must be between 0 and 7 days")
    return seconds


def _remote(op, path):
    route = ROUTES[op]
    schema = DEFS[route["request"]]
    params = [click.Option(["--file"], help=f"Complete {route['request']} JSON, or - for stdin.")]
    json_fields = set()
    private_slots = op == "create_upload"
    waitable = op in {"test_package", "compile_project", "get_build"}
    decision = path.split()[-1] if op == "add_review" else None
    positional = op in _POSITIONAL_WORKFLOW
    if positional:
        params.append(click.Argument(["name"], required=False))
    for key, field in schema["properties"].items():
        if decision and key == "decision":
            continue
        if "$ref" in field:
            field = DEFS[field["$ref"].split("/")[-1]]
        hint = ("Required. " if key in schema["required"] else "Optional. ") + _FIELD_HELP.get(key, "")
        hint = hint.strip()
        option = "--" + key.replace("_", "-")
        if key == "delay_seconds":
            params.append(
                click.Option(
                    ["--delay", "delay_seconds"],
                    help="Hold a new keyed run this long while events coalesce: 90, 90s, 15m, 1h30m (max 168h).",
                )
            )
        elif field.get("type") == "boolean":
            params.append(
                click.Option([option], is_flag=True, default=None, help=_FLAG_HELP.get(key, hint))
            )
        elif field.get("type") == "integer":
            params.append(click.Option([option], type=int, help=hint))
        elif "enum" in field or field.get("type") == "string":
            kind = click.Choice(field["enum"]) if "enum" in field else str
            params.append(click.Option([option], type=kind, help=hint))
        else:
            json_fields.add(key)
            names = [option + "-file", key]
            if key == "inputs":
                names.insert(1, "--input-file")
            params.append(click.Option(names, help=hint + " JSON file."))
    if waitable:
        params.append(
            click.Option(["--wait"], type=click.IntRange(1, 3600), help="Maximum wait in seconds.")
        )
    params.append(
        click.Option(["--out"], required=private_slots, help="Write a private JSON response file.")
    )

    def remote(ctx, file, out, wait=None, name=None, **values):
        data = _doc(file) if file else {}
        if not isinstance(data, dict):
            raise ValueError("expected a request object")
        if name is not None:
            if values.get("workflow") not in (None, name):
                raise ValueError("workflow given twice")
            values["workflow"] = name
        if values.get("delay_seconds") is not None:
            values["delay_seconds"] = parse_duration(values["delay_seconds"])
        if decision:
            if data.get("decision", decision) != decision:
                raise ValueError("decision conflicts with review command")
            data["decision"] = decision
        for key, value in values.items():
            if value is not None:
                if key in data:
                    raise ValueError("duplicate request field")
                data[key] = _doc(value) if key in json_fields else value
        validate(route["request"], data)
        service = _get_workflows(ctx)
        result = getattr(service, op)(**data)
        if wait:
            result = _wait(
                service, result, wait, data.get("artifact_sha256"), package_id=result.get("package_sha256")
            )
        if out:
            _write(out, canonical(result))
            if private_slots:
                return {"upload_id": result["upload_id"], "expires_at_ms": result["expires_at_ms"]}
            return {
                k: result[k]
                for k in ("state", "ok", "blockers", "build_id", "release_sha256")
                if k in result
            } | {"saved": True}
        return result

    help_text = getattr(Workflows, op).__doc__.splitlines()[0]
    if decision:
        help_text = f"{decision.capitalize()} a release with workflow.approve as a user or API key."
    _add(
        path,
        remote,
        params,
        help_text
        + (
            " A 202 receipt acknowledges submission only." if route["success_status"] == 202 else ""
        ),
        discovery=op in {"get_current_release", "get_activation_status"},
    )


for _operation, _path in [
    *_COMMANDS.items(),
    ("add_review", "review deny"),
    ("add_review", "review revoke"),
]:
    _remote(_operation, _path)
    _explain = getattr(Workflows, _operation).__doc__
    if _operation == "add_review":
        _explain = (
            "Use review target first. Check can_review, author and package, then supply the "
            "exact release_sha256, proof_sha256 and expected_revision. The command sets the "
            "decision. Use a stable idempotency key. The release author cannot approve."
        )
    register_explain("workflow." + _path.replace(" ", "."), _explain)

register_explain(
    "workflow.publish",
    "Supply --project, --idempotency-key and any locked --wheels-dir. Repeat --target for "
    "every recipient, including this organization if it needs the package. Compare the verified package_sha256 "
    "with the rendered policy. Resume a timeout with builds get --build-id ID.",
)
register_explain(
    "workflow.render",
    "Use one non-secret JSON profile with --profile-file. Pass explicit grants and controls "
    "with --policy-file. Both records in --out are enabled. Sync the draft before the policy.",
)
register_explain("workflow.package-sha256", "Include both locks, the suite and every locked wheel.")
register_explain("workflow.profile-sha256", "Supply one JSON profile object with --file.")
_parent("status").help = "Read live activation states and reasons with workflow_policy.get."
_parent("review").help = "Inspect or decide optional release reviews as a user or API key."
