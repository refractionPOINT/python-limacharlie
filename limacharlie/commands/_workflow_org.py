"""``limacharlie workflow fleet`` and ``workflow delegation`` (experimental).

Multi-organization Workflows: fleets in the controller, grants in each
target, a local lint and dry run, per-target run status, and the explicit
subset for retrying a fleet run. Registered on the ``workflow`` group by
:mod:`limacharlie.commands.workflow`. Nothing here starts a run, and every
write is sent once.
"""

from __future__ import annotations

from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..errors import LimaCharlieError, ValidationError
from ..sdk import workflow_fleets as _fl
from ..sdk.organization import Organization
from ._output_helpers import command_output


_EXPLAIN_FLEET = """\
Multi-organization Workflows (experimental, same region only). A controller
organization's workflow acts in another organization only where that
organization granted it, with a key that stays in that organization.

  controller: workflow fleet set customers --oid <oid> ...   (workflow_policy.set)
              workflow policy set hunt ... --fleet customers=investigate
  each target: workflow delegation set investigate --file grant.json
              (workflow_policy.set and secret.get on the identity, run there;
              a remote workflow grant also needs read access to that
              workflow's enabled policy and its secrets, connections, tables,
              AI agents and fleets, on create, widen, re-enable and expiry
              extension)

A fleet is an explicit OID list. `fleet import-group` writes a one-time
snapshot of an Organization Group's members; the group itself grants nothing,
and a later group change has no effect until imported again. Replacing a fleet
needs its --etag.

Before a run: `fleet lint` checks the source's multi-organization steps,
`fleet plan` shows the exact OIDs, role, digest, concurrency, failure stop,
maximum units against the monthly cap and, with --inspect-targets, each
target's grant (unknown where you cannot read it). After a run: `fleet status`
shows each target's state, and `fleet retry` prints the explicit OID subset
of a new run, never the tenants whose outcome is unknown.

Emergency stop: `workflow run cancel <run>` stops further dispatch and cancels
the children already started (nothing is rolled back). A target can cut off a
source at once with `workflow delegation disable <role>`; a controller with
`workflow fleet disable <fleet>` or by pausing the policy.
"""

for _path in ("workflow.fleet", "workflow.delegation"):
    register_explain(_path, _EXPLAIN_FLEET)


def _org_for(ctx: click.Context, oid: str | None = None) -> Organization:
    client = Client(
        oid=oid or ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return Organization(client)


def _fleets(ctx: click.Context) -> _fl.WorkflowFleets:
    return _fl.WorkflowFleets(_org_for(ctx))


def _record_file(path: str, what: str) -> dict[str, Any]:
    from .workflow import _read_bytes
    return _fl.load_strict_json(_read_bytes(path, "--file"), what)


def _pairs(values: tuple[str, ...], flag: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise ValidationError(f"{flag}: expected KEY=VALUE, got {value!r}")
        key, item = value.split("=", 1)
        if key in out:
            raise ValidationError(f"{flag}: {key!r} is given twice")
        out[key] = item
    return out


def register(group: click.Group, errors: Any, inputs_options: Any, inputs: Any, read_source: Any) -> None:
    """Add the ``fleet`` and ``delegation`` groups to the ``workflow`` group."""

    @group.group("fleet")
    def fleet_group() -> None:
        """Multi-organization fleets, planning and run status (experimental)."""

    @fleet_group.command("list")
    @pass_context
    @errors
    def fleet_list(ctx) -> None:
        """List the controller's fleets."""
        command_output(ctx, _fleets(ctx).list_fleets())

    @fleet_group.command("get")
    @click.argument("name")
    @pass_context
    @errors
    def fleet_get(ctx, name) -> None:
        """Read a fleet."""
        command_output(ctx, _fleets(ctx).get_fleet(name))

    @fleet_group.command("set")
    @click.argument("name")
    @click.option("--oid", "oids", multiple=True, help="A member organization (repeatable).")
    @click.option("--file", "-f", "file_path", default=None, help='The record as strict JSON {"oids": [...]}.')
    @click.option("--etag", default=None, help="Revision to replace whole; omit to create only.")
    @pass_context
    @errors
    def fleet_set(ctx, name, oids, file_path, etag) -> None:
        """Create a fleet, or replace its OID list whole with --etag."""
        if bool(oids) == bool(file_path):
            raise ValidationError("give --oid (repeatable) or --file, not both")
        data = _record_file(file_path, "fleet record") if file_path else {"oids": list(oids)}
        command_output(ctx, _fleets(ctx).set_fleet(name, data, etag=etag))

    @fleet_group.command("import-group")
    @click.argument("name")
    @click.option("--group", "group_id", required=True, help="The Organization Group whose members to snapshot.")
    @click.option("--etag", default=None, help="The fleet revision to replace; omit to create only.")
    @click.option("--dry-run", is_flag=True, default=False, help="Show the OIDs and the change; write nothing.")
    @pass_context
    @errors
    def fleet_import(ctx, name, group_id, etag, dry_run) -> None:
        """Write a fleet from a one-time snapshot of an Organization Group's members."""
        command_output(ctx, _fleets(ctx).import_group(name, group_id, etag=etag, dry_run=dry_run))

    @fleet_group.command("delete")
    @click.argument("name")
    @click.option("--confirm", is_flag=True, default=False, help="Confirm the deletion (required).")
    @pass_context
    @errors
    def fleet_delete(ctx, name, confirm) -> None:
        """Delete a fleet."""
        if not confirm:
            raise ValidationError("deleting a fleet needs --confirm")
        command_output(ctx, _fleets(ctx).delete_fleet(name))

    _toggle_commands(fleet_group, _fl.FLEET_HIVE, "fleet", errors)

    @fleet_group.command("lint")
    @click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
    @pass_context
    @errors
    def fleet_lint(ctx, file_path) -> None:
        """Check a source's multi-organization steps locally (nothing is sent)."""
        issues = _fl.lint_source(read_source(file_path))
        command_output(ctx, {"issues": issues, "ok": not issues})
        if issues:
            ctx.exit(4)

    @fleet_group.command("plan")
    @click.argument("workflow")
    @click.option("--file", "-f", "file_path", default=None,
                  help="The exact source; default: the stored source of WORKFLOW.")
    @inputs_options
    @click.option("--inspect-targets", is_flag=True, default=False,
                  help="Also read each target's grant with your own credentials (unknown where you cannot).")
    @pass_context
    @errors
    def fleet_plan(ctx, workflow, file_path, inputs_json, inputs_file, input_pairs, inspect_targets) -> None:
        """Dry-run a multi-organization workflow: exact targets, limits and what is known of each grant."""
        source = read_source(file_path) if file_path else None
        access = None
        if inspect_targets:
            def access(oid: str) -> _fl.WorkflowFleets | None:
                try:
                    return _fl.WorkflowFleets(_org_for(ctx, oid))
                except LimaCharlieError:
                    return None
        plan = _fleets(ctx).plan(workflow, source=source,
                                 inputs=inputs(inputs_json, inputs_file, input_pairs),
                                 target_access=access)
        command_output(ctx, plan)
        if not plan["ok"]:
            ctx.exit(4)

    @fleet_group.command("status")
    @click.argument("run_id")
    @pass_context
    @errors
    def fleet_status(ctx, run_id) -> None:
        """Show a run's per-organization states and receipts (no values)."""
        from ..sdk.workflows import Workflows
        command_output(ctx, _fl.organization_status(Workflows(_org_for(ctx)).get_run(run_id)))

    @fleet_group.command("retry")
    @click.argument("run_id")
    @click.option("--file", "-f", "file_path", default=None,
                  help="The run's exact source; default: the stored source that run used.")
    @click.option("--step", default=None, help="The for_each_org step id, when the run has several targeted steps.")
    @pass_context
    @errors
    def fleet_retry(ctx, run_id, file_path, step) -> None:
        """Print the explicit OIDs (and inputs) of a new run retrying a finished run's unfinished tenants."""
        from ..sdk.workflows import Workflows
        wf = Workflows(_org_for(ctx))
        run = wf.get_run(run_id)
        if file_path:
            source = read_source(file_path)
        else:
            source = wf.get_revision(run["workflow"], run["sha256"])["source"]
        command_output(ctx, _fl.retry_subset(run, source, step=step))

    @group.group("delegation")
    def delegation_group() -> None:
        """Grants this organization gives a source organization's workflows (experimental)."""

    @delegation_group.command("list")
    @pass_context
    @errors
    def delegation_list(ctx) -> None:
        """List the grants this organization gives."""
        command_output(ctx, _fleets(ctx).list_delegations())

    @delegation_group.command("get")
    @click.argument("role")
    @pass_context
    @errors
    def delegation_get(ctx, role) -> None:
        """Read a grant."""
        command_output(ctx, _fleets(ctx).get_delegation(role))

    @delegation_group.command("set")
    @click.argument("role")
    @click.option("--file", "-f", "file_path", default=None, help="The record as strict JSON.")
    @click.option("--source-oid", default=None, help="The controller organization.")
    @click.option("--workflow", "workflows", multiple=True, help="A source workflow slug (repeatable).")
    @click.option("--identity", default=None, help="hive://secret/<name> of THIS organization (with --action).")
    @click.option("--action", "actions", multiple=True,
                  help="lc.<action>, sensor.get|verify|isolate or extension:<ext>/<action> (repeatable).")
    @click.option("--remote-workflow", "remote_workflows", multiple=True,
                  help="WORKFLOW=SHA256: a local workflow the source may start (repeatable). Needs read "
                       "access to its enabled policy and its secrets, connections, tables, AI agents and fleets.")
    @click.option("--etag", default=None, help="Revision to replace whole; omit to create only.")
    @pass_context
    @errors
    def delegation_set(ctx, role, file_path, source_oid, workflows, identity, actions, remote_workflows,
                       etag) -> None:
        """Create a grant in this organization, or replace it whole with --etag."""
        flags = source_oid or workflows or identity or actions or remote_workflows
        if bool(file_path) == bool(flags):
            raise ValidationError("give --file or the field options, not both")
        if file_path:
            data = _record_file(file_path, "delegation record")
        else:
            data = {"source_oid": source_oid, "workflows": list(workflows)}
            if source_oid is None:
                data.pop("source_oid")
            if identity is not None:
                data["identity"] = identity
            if actions:
                data["actions"] = list(actions)
            if remote_workflows:
                data["remote_workflows"] = _pairs(remote_workflows, "--remote-workflow")
        command_output(ctx, _fleets(ctx).set_delegation(role, data, etag=etag))

    @delegation_group.command("delete")
    @click.argument("role")
    @click.option("--confirm", is_flag=True, default=False, help="Confirm the deletion (required).")
    @pass_context
    @errors
    def delegation_delete(ctx, role, confirm) -> None:
        """Delete a grant."""
        if not confirm:
            raise ValidationError("deleting a grant needs --confirm")
        command_output(ctx, _fleets(ctx).delete_delegation(role))

    _toggle_commands(delegation_group, _fl.DELEGATION_HIVE, "grant", errors)


def _toggle_commands(grp: click.Group, hive: str, noun: str, errors: Any) -> None:
    for verb, enabled in (("enable", True), ("disable", False)):
        def make(enabled: bool = enabled, verb: str = verb) -> None:
            @grp.command(verb, help=f"{verb.capitalize()} a {noun}, keeping its data (sent once).")
            @click.argument("name")
            @click.option("--etag", default=None, help="The revision you read; refused if it changed.")
            @pass_context
            @errors
            def toggle(ctx, name, etag) -> None:
                command_output(ctx, _fleets(ctx).set_enabled(hive, name, enabled, etag=etag))
        make()
