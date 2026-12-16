"""Controller-side tools for cross-organization Workflows."""

from __future__ import annotations

from typing import Any

import click

from ..cli import pass_context
from ..discovery import register_explain
from ..errors import ValidationError
from ..sdk import workflow_organizations as organizations
from ..sdk.workflows import Workflows
from ._output_helpers import command_output


register_explain("workflow.organizations", """\
Omit organization to run locally. For another destination, set organization
to {"oid":"$input.customer","api_key":"hive://secret/customer-key"}.
Store that customer's API key in the controller. Grant the reference with
workflow policy set --organization-key hive://secret/customer-key.
For a batch, declare literal pairs in for_each_org.targets and use oids
to select an exact subset. Approve each targeted write and each batch.

Lint works offline. Plan reads only controller sources, policies and usage.
Actual destination API-key access remains unverified. Status shows controller
receipts. Retry prints a subset to review and starts nothing. Reconcile
unknown outcomes before doing anything else. Cancel in the controller with
workflow run cancel RUN_ID to stop further dispatch.
""")


def register(group: click.Group, errors: Any, inputs_options: Any, inputs: Any,
             read_source: Any, controller: Any) -> None:
    """Register the organizations subgroup on workflow."""

    @group.group("organizations")
    def organizations_group() -> None:
        """Check cross-organization targeting and review controller runs."""

    @organizations_group.command("lint")
    @click.option("--file", "-f", "file_path", required=True, help="Workflow source file ('-' for stdin).")
    @pass_context
    @errors
    def lint(ctx, file_path) -> None:
        """Check organization targets locally. Supply the global --oid to exclude the controller."""
        issues = organizations.lint_source(read_source(file_path), controller_oid=ctx.obj.oid)
        command_output(ctx, {"issues": issues, "ok": not issues})
        if issues:
            ctx.exit(4)

    @organizations_group.command("plan")
    @click.argument("workflow")
    @click.option("--file", "-f", "file_path", default=None, help="Exact source (defaults to the stored draft).")
    @inputs_options
    @pass_context
    @errors
    def plan(ctx, workflow, file_path, inputs_json, inputs_file, input_pairs) -> None:
        """Check destinations, policy and caps. Target API-key access remains unverified."""
        source = read_source(file_path) if file_path else None
        values = inputs(inputs_json, inputs_file, input_pairs)
        report = organizations.WorkflowOrganizations(controller(ctx)).plan(workflow, source=source, inputs=values)
        command_output(ctx, report)
        if not report["ok"]:
            ctx.exit(4)

    @organizations_group.command("status")
    @click.argument("run_id")
    @pass_context
    @errors
    def status(ctx, run_id) -> None:
        """Show approval scope, controller run IDs and per-destination outcomes."""
        command_output(ctx, organizations.organization_status(Workflows(controller(ctx)).get_run(run_id)))

    @organizations_group.command("retry")
    @click.argument("run_id")
    @click.option("--file", "-f", "file_path", default=None, help="Exact run source (defaults to its saved revision).")
    @pass_context
    @errors
    def retry(ctx, run_id, file_path) -> None:
        """Print a subset for review. Never start a run or retry an unknown outcome."""
        wf = Workflows(controller(ctx))
        run = wf.get_run(run_id)
        if not run.get("sha256") or not run.get("workflow"):
            raise ValidationError("the run must identify its workflow and exact revision")
        source = read_source(file_path) if file_path else wf.get_revision(run["workflow"], run["sha256"])["source"]
        command_output(ctx, organizations.retry_subset(run, source))
