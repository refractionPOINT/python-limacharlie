"""Configuration sync (Infrastructure-as-Code) commands for LimaCharlie CLI v2.

Commands for pulling and pushing organization configuration to/from
the cloud via the ext-infrastructure extension.  This enables
Infrastructure-as-Code workflows where the entire org configuration
is stored in version-controlled YAML files.

D&R rules and FP rules are synced through their respective hives
(--hive-dr-general, --hive-dr-managed, --hive-dr-service, --hive-fp)
rather than the legacy --rules / --fps flags.
"""

from __future__ import annotations

from typing import Any, Callable

import click

from ..cli import pass_context
from ..client import Client
from ..sdk.organization import Organization
from ..sdk.configs import Configs, workflow_package_notes
from ..output import format_output, detect_output_format
from ..discovery import register_explain


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _output(ctx: click.Context, data: Any) -> None:
    fmt = ctx.obj.output_format or detect_output_format()
    if not ctx.obj.quiet:
        click.echo(format_output(data, fmt))


def _get_org(ctx: click.Context) -> Organization:
    client = Client(oid=ctx.obj.oid, environment=ctx.obj.environment, print_debug_fn=ctx.obj.debug_fn, debug_full_response=ctx.obj.debug_full, debug_curl=ctx.obj.debug_curl, debug_verbose=ctx.obj.debug_verbose)
    return Organization(client)


# Common sync flags used by both pull and push
_SYNC_FLAGS = [
    click.option("--all", "sync_all", is_flag=True, default=False, help="Sync all resource types."),
    click.option("--outputs", is_flag=True, default=False, help="Sync output configurations."),
    click.option("--integrity", is_flag=True, default=False, help="Sync integrity rules."),
    click.option("--exfil", is_flag=True, default=False, help="Sync exfil rules."),
    click.option("--artifact", is_flag=True, default=False, help="Sync artifact/logging rules."),
    click.option("--resources", is_flag=True, default=False, help="Sync resource subscriptions."),
    click.option("--extensions", is_flag=True, default=False, help="Sync extension subscriptions."),
    click.option("--org-values", is_flag=True, default=False, help="Sync org config values."),
    click.option("--installation-keys", is_flag=True, default=False, help="Sync installation keys."),
    click.option("--yara", is_flag=True, default=False, help="Sync YARA rules and sources."),
    # Hive flags
    click.option("--hive-cloudsec-policy", is_flag=True, default=False, help="Sync cloudsec_policy records."),
    click.option("--hive-cloudsec-provider", is_flag=True, default=False, help="Sync cloudsec_provider records."),
    click.option("--hive-cloudsec-query", is_flag=True, default=False, help="Sync cloudsec_query records."),
    click.option("--hive-cloudsec-code-rule", is_flag=True, default=False, help="Sync cloudsec_code_rule records."),
    click.option("--hive-mailsec-provider", is_flag=True, default=False, help="Sync mailsec_provider records."),
    click.option("--hive-dr-mail", is_flag=True, default=False, help="Sync Email Security rules."),
    click.option("--hive-mailsec-policy", is_flag=True, default=False, help="Sync Email Security policy."),
    click.option("--hive-endpoint-control-policy", is_flag=True, default=False, help="Sync Endpoint Control policies."),
    click.option("--hive-endpoint-control-rule", is_flag=True, default=False, help="Sync Endpoint Control rules."),
    click.option("--hive-app-control-policy", is_flag=True, default=False,
                 help="Sync App Control policies (replaced by Endpoint Control)."),
    click.option("--hive-app-control-rule", is_flag=True, default=False,
                 help="Sync App Control rules (replaced by Endpoint Control)."),
    click.option("--hive-host-posture-rule", is_flag=True, default=False, help="Sync Host Posture rules."),
    click.option("--hive-acl", is_flag=True, default=False, help="Sync ACL scope membership (hive)."),
    click.option("--hive-dr-general", is_flag=True, default=False, help="Sync D&R rules (general hive)."),
    click.option("--hive-dr-managed", is_flag=True, default=False, help="Sync D&R rules (managed hive)."),
    click.option("--hive-dr-service", is_flag=True, default=False, help="Sync D&R rules (service hive)."),
    click.option("--hive-fp", is_flag=True, default=False, help="Sync false positive rules (hive)."),
    click.option("--hive-cloud-sensor", is_flag=True, default=False, help="Sync cloud sensor configs (hive)."),
    click.option("--hive-extension-config", is_flag=True, default=False, help="Sync extension configs (hive)."),
    click.option("--hive-yara", is_flag=True, default=False, help="Sync YARA rules (hive)."),
    click.option("--hive-lookup", is_flag=True, default=False, help="Sync lookups (hive)."),
    click.option("--hive-secret", is_flag=True, default=False, help="Sync secrets (hive)."),
    click.option("--hive-query", is_flag=True, default=False, help="Sync saved queries (hive)."),
    click.option("--hive-playbook", is_flag=True, default=False, help="Sync playbooks (hive)."),
    click.option("--hive-ai-agent", is_flag=True, default=False, help="Sync AI agents (hive)."),
    click.option("--hive-ai-skill", is_flag=True, default=False, help="Sync AI skills (hive)."),
    click.option("--hive-ai-memory", is_flag=True, default=False, help="Sync AI agent memories (hive)."),
    click.option("--hive-external-adapter", is_flag=True, default=False, help="Sync external adapters (hive)."),
    click.option("--hive-workflow", is_flag=True, default=False,
                 help="Sync workflow candidates (hive; experimental). Never part of --all."),
    click.option("--hive-workflow-policy", is_flag=True, default=False,
                 help="Sync workflow policies. Enabled writes activate. Never part of --all."),
    click.option("--hive-workflow-connection", is_flag=True, default=False,
                 help="Sync shared workflow connections (hive; experimental). Never part of --all."),
    click.option("--hive-workflow-library", is_flag=True, default=False,
                 help="Sync the workflow team library (hive; experimental). Never part of --all."),
    click.option("--hive-workflow-table", is_flag=True, default=False,
                 help="Sync shared workflow table schemas (hive; experimental). Never part of --all."),
]

# Maps CLI flag name -> hive name sent to the backend
_HIVE_FLAG_MAP = {
    "hive_cloudsec_policy": "cloudsec_policy",
    "hive_cloudsec_provider": "cloudsec_provider",
    "hive_cloudsec_query": "cloudsec_query",
    "hive_cloudsec_code_rule": "cloudsec_code_rule",
    "hive_mailsec_provider": "mailsec_provider",
    "hive_acl": "acl",
    "hive_dr_general": "dr-general",
    "hive_dr_mail": "dr-mail",
    "hive_mailsec_policy": "mailsec_policy",
    "hive_endpoint_control_policy": "endpoint_control_policy",
    "hive_endpoint_control_rule": "endpoint_control_rule",
    "hive_app_control_policy": "app_control_policy",
    "hive_app_control_rule": "app_control_rule",
    "hive_host_posture_rule": "host_posture_rule",
    "hive_dr_managed": "dr-managed",
    "hive_dr_service": "dr-service",
    "hive_fp": "fp",
    "hive_cloud_sensor": "cloud_sensor",
    "hive_extension_config": "extension_config",
    "hive_yara": "yara",
    "hive_lookup": "lookup",
    "hive_secret": "secret",
    "hive_query": "query",
    "hive_playbook": "playbook",
    "hive_ai_agent": "ai_agent",
    "hive_ai_skill": "ai_skill",
    "hive_ai_memory": "ai_memory",
    "hive_external_adapter": "external_adapter",
}

# Hives synced only when their own flag is given: --all and --all-available
# never include them. Workflows are experimental and enabled per region, and a
# policy grants authority, so a scheduled "everything" backup or restore must
# not start reading or writing them on a CLI upgrade.
_EXPLICIT_HIVE_FLAG_MAP = {
    f"hive_{hive}": hive for hive in sorted(Configs.EXPLICIT_HIVES)
}


def _add_sync_flags(func: Callable[..., Any]) -> Callable[..., Any]:
    for decorator in reversed(_SYNC_FLAGS):
        func = decorator(func)
    return func


def _resolve_sync_flags(sync_all: bool, outputs: bool,
                         integrity: bool, exfil: bool, artifact: bool,
                         resources: bool, extensions: bool, org_values: bool,
                         installation_keys: bool, yara_flag: bool,
                         **hive_kwargs: bool) -> dict[str, Any]:
    """Resolve sync flags, expanding --all into individual flags.

    Returns a dict suitable for passing to Configs.fetch() / Configs.push().
    """
    sync_hives: dict[str, bool] = {}
    for flag_name, hive_name in _HIVE_FLAG_MAP.items():
        if sync_all or hive_kwargs.get(flag_name, False):
            sync_hives[hive_name] = True
    for flag_name, hive_name in _EXPLICIT_HIVE_FLAG_MAP.items():
        if hive_kwargs.get(flag_name, False):
            sync_hives[hive_name] = True

    return {
        "sync_outputs": sync_all or outputs,
        "sync_integrity": sync_all or integrity,
        "sync_exfil": sync_all or exfil,
        "sync_artifact": sync_all or artifact,
        "sync_resources": sync_all or resources,
        "sync_extensions": sync_all or extensions,
        "sync_org_values": sync_all or org_values,
        "sync_installation_keys": sync_all or installation_keys,
        "sync_yara": sync_all or yara_flag,
        "sync_hives": sync_hives,
    }


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------

@click.group("sync")
def group() -> None:
    """Sync organization configuration (Infrastructure-as-Code).

    Pull configuration from the cloud into local YAML files, or
    push local configuration to the cloud.  This enables version-
    controlled management of the entire org configuration.

    Uses the ext-infrastructure extension for all operations.
    D&R rules and FP rules are synced via hives (--hive-dr-general,
    --hive-fp, etc.) rather than the legacy --rules / --fps flags.

    A config file can "include:" other files (globs allowed).  Includes
    are processed in the order listed, globs in sorted order; a later
    include overrides an earlier one, and an included file overrides
    the file that includes it, record by record.
    """


# ---------------------------------------------------------------------------
# pull
# ---------------------------------------------------------------------------

_EXPLAIN_PULL = """\
Fetch the current organization configuration from the cloud and
save it to a local YAML file.  This enables Infrastructure-as-Code
workflows where the entire org configuration is version-controlled.

--all is strict: it fails if the key cannot read one of the hives (a new
hive added by a CLI release can break a scheduled backup that way).
--all-available selects the same set but skips hives the key has no
permission for: a "Warning: skipped hive <hive>: this key lacks
<permission>" line is printed on stderr (even with --quiet) and the
command still exits 0.  Use --all-available for scheduled backups.  It
cannot be combined with --all; explicit --hive-* flags are redundant with
it except for opt-in hives (the skipping still applies). A hive named only by an explicit
--hive-* flag stays strict.  --all-available is pull-only and needs a
backend that supports skipping (an older one fails on the first
unreadable hive, as with --all).

A hive the API does not know in this organization's region (for example one
whose product is not enabled there) is always skipped, with --all and explicit
--hive-* flags too, since there is nothing to back up: a "Note: skipped hive
<hive>: it is not available for this organization" line is printed on stderr
(even with --quiet) and the command still exits 0.  This needs a recent
Infrastructure extension.

The saved YAML file uses version 3 format with top-level keys for
each resource type:

    version: 3
    outputs:
      my-syslog-output:
        module: syslog
        dest_host: 10.0.0.1
        ...
    integrity:
      my-fim-rule:
        patterns:
          - /etc/passwd
        ...
    hives:
      dr-general:
        my-dr-rule:
          detect:
            ...
          respond:
            ...
      fp:
        my-fp-rule:
          ...
    installation_keys:
      - desc: production linux
        tags:
          - production
          - linux

Resource type flags:
  --outputs              Output configurations
  --integrity            Integrity monitoring rules
  --exfil                Exfil prevention rules
  --artifact             Artifact/logging rules
  --resources            Resource subscriptions (marketplace add-ons)
  --extensions           Extension subscriptions
  --org-values           Organization config values
  --installation-keys    Installation keys
  --yara                 YARA rules and sources

Hive flags (for syncing hive-based resources):
  --hive-acl             ACL scope membership
  --hive-dr-mail         Email Security rules
  --hive-mailsec-policy  Email Security policy
  --hive-endpoint-control-policy  Endpoint Control policies
  --hive-endpoint-control-rule    Endpoint Control rules
  --hive-app-control-policy  App Control policies (replaced by Endpoint Control)
  --hive-app-control-rule    App Control rules (replaced by Endpoint Control)
  --hive-host-posture-rule   Host Posture rules
  --hive-dr-general      D&R rules (general namespace)
  --hive-dr-managed      D&R rules (managed namespace)
  --hive-dr-service      D&R rules (service namespace)
  --hive-fp              False positive rules
  --hive-cloud-sensor    Cloud sensor configs
  --hive-extension-config  Extension configs
  --hive-yara            YARA rules (hive)
  --hive-lookup          Lookups
  --hive-cloudsec-policy  cloudsec_policy records
  --hive-cloudsec-provider  cloudsec_provider records
  --hive-cloudsec-query  cloudsec_query records
  --hive-cloudsec-code-rule  cloudsec_code_rule records
  --hive-mailsec-provider  mailsec_provider records
  --hive-secret          Secrets
  --hive-query           Saved queries
  --hive-playbook        Playbooks
  --hive-ai-agent        AI agents
  --hive-ai-skill        AI skills (Claude Code skill definitions)
  --hive-ai-memory       AI agent memories (partial-merge updates)
  --hive-external-adapter  External adapters

Experimental hives, synced only when named (never by --all or --all-available):
  --hive-workflow        Candidate package digests and non-secret profiles
  --hive-workflow-policy  Policies selecting a package and profile. Enabled writes activate.
  --hive-workflow-connection  Shared workflow connections (secret names only)
  --hive-workflow-library  Workflow suite references, templates and canvases
  --hive-workflow-table  Shared workflow table schemas (not their rows)

Examples:
  limacharlie sync pull --config-file org.yaml --all
  limacharlie sync pull --config-file org.yaml --all-available
  limacharlie sync pull --config-file dr.yaml --hive-dr-general --hive-fp
  limacharlie sync pull --config-file outputs.yaml --outputs
"""
register_explain("sync.pull", _EXPLAIN_PULL)


@group.command()
@click.option(
    "--config-file", required=True, type=click.Path(),
    help="Path to save the configuration YAML file.",
)
@click.option(
    "--all-available", "all_available", is_flag=True, default=False,
    help="Like --all, but skip hives this key cannot read (with a warning on stderr) "
         "instead of failing. Recommended for scheduled backups. Cannot be combined with --all.",
)
@_add_sync_flags
@pass_context
def pull(ctx, config_file, all_available, sync_all, outputs, integrity,
         exfil, artifact, resources, extensions, org_values,
         installation_keys, yara,
         hive_dr_general, hive_dr_mail, hive_mailsec_policy,
         hive_endpoint_control_policy, hive_endpoint_control_rule,
         hive_app_control_policy, hive_app_control_rule, hive_host_posture_rule, hive_dr_managed, hive_dr_service,
         hive_fp, hive_cloud_sensor, hive_extension_config,
         hive_yara, hive_lookup, hive_secret, hive_query,
         hive_playbook, hive_ai_agent, hive_ai_skill, hive_ai_memory,
         hive_cloudsec_policy, hive_cloudsec_provider, hive_cloudsec_query, hive_cloudsec_code_rule, hive_mailsec_provider,
         hive_external_adapter, hive_acl,
         hive_workflow, hive_workflow_policy, hive_workflow_connection, hive_workflow_library,
         hive_workflow_table) -> None:
    if sync_all and all_available:
        click.echo(
            "Error: --all and --all-available cannot be used together.\n"
            "Suggestion: Use --all-available to skip hives this key cannot read, or --all to fail on them.",
            err=True,
        )
        ctx.exit(4)
        return

    flags = _resolve_sync_flags(
        sync_all or all_available, outputs, integrity, exfil,
        artifact, resources, extensions, org_values,
        installation_keys, yara,
        hive_acl=hive_acl,
        hive_cloudsec_policy=hive_cloudsec_policy,
        hive_cloudsec_provider=hive_cloudsec_provider,
        hive_cloudsec_query=hive_cloudsec_query,
        hive_cloudsec_code_rule=hive_cloudsec_code_rule,
        hive_mailsec_provider=hive_mailsec_provider,
        hive_dr_general=hive_dr_general,
        hive_dr_mail=hive_dr_mail,
        hive_mailsec_policy=hive_mailsec_policy,
        hive_endpoint_control_policy=hive_endpoint_control_policy,
        hive_endpoint_control_rule=hive_endpoint_control_rule,
        hive_app_control_policy=hive_app_control_policy,
        hive_app_control_rule=hive_app_control_rule,
        hive_host_posture_rule=hive_host_posture_rule,
        hive_dr_managed=hive_dr_managed,
        hive_dr_service=hive_dr_service,
        hive_fp=hive_fp,
        hive_cloud_sensor=hive_cloud_sensor,
        hive_extension_config=hive_extension_config,
        hive_yara=hive_yara,
        hive_lookup=hive_lookup,
        hive_secret=hive_secret,
        hive_query=hive_query,
        hive_playbook=hive_playbook,
        hive_ai_agent=hive_ai_agent,
        hive_ai_skill=hive_ai_skill,
        hive_ai_memory=hive_ai_memory,
        hive_external_adapter=hive_external_adapter,
        hive_workflow=hive_workflow,
        hive_workflow_policy=hive_workflow_policy,
        hive_workflow_connection=hive_workflow_connection,
        hive_workflow_library=hive_workflow_library,
        hive_workflow_table=hive_workflow_table,
    )

    if not any(flags.values()):
        click.echo(
            "Error: Specify --all, --all-available or at least one resource type flag.\n"
            "Suggestion: Use --all-available to fetch everything this key can read, or specific flags like --outputs or --hive-dr-general.",
            err=True,
        )
        ctx.exit(4)
        return

    org = _get_org(ctx)
    configs = Configs(org)
    skipped: list[dict[str, Any]] = []
    data = configs.fetch_to_file(
        config_file, skipped_hives=skipped,
        skip_unauthorized_hives=all_available, **flags,
    )
    # Always on stderr, even with --quiet: a scheduled backup must not hide
    # that part of the org was left out of the file.  Reported for every
    # pull, not only --all-available: the backend skips hives the org's
    # region does not know even for --all and explicit --hive-* flags.
    for item in skipped:
        hive = item.get("hive", "unknown")
        if item.get("reason") == "unknown_hive":
            click.echo(
                f"Note: skipped hive {hive}: it is not available for this organization, "
                "so there is nothing to back up.", err=True)
            continue
        perm = item.get("permission")
        if perm:
            msg = f"this key lacks {perm}; grant it to include this hive in the sync."
        else:
            msg = f"this key is not authorized to read it ({item.get('error', 'unauthorized')}); grant access to include this hive in the sync."
        click.echo(f"Warning: skipped hive {hive}: {msg}", err=True)
    if not ctx.obj.quiet:
        click.echo(f"Configuration saved to {config_file}.")
    _output(ctx, data)


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------

_EXPLAIN_PUSH = """\
Push a local YAML configuration file to the cloud.  Use --all to push
everything in the file, or use specific flags to push only certain
resource types.

The YAML file must use version 3 format (same as produced by pull):

    version: 3
    hives:
      dr-general:
        my-dr-rule:
          detect:
            op: ends with
            event: NEW_PROCESS
            path: event/FILE_PATH
            value: evil.exe
          respond:
            - action: report
              name: evil-process-detected

Use --dry-run to preview changes without applying them.  The output
shows which resources would be added, modified, or removed.

Use --force to remove cloud resources not present in the local file.
Without --force, push only adds or updates; it never removes.

A push that removes, disables or retargets an Endpoint Control policy stops
it on the machines that no other policy covers, and doesn't say how many.
Look at --dry-run first. 'limacharlie endpoint-control policy delete' without
--confirm shows the number for one policy.

Workflows hives are opt-in. Publish the package first. --hive-workflow
writes drafts with workflow.set. --hive-workflow-policy writes policies
with workflow_policy.set. Writing an enabled policy activates it. If
require_review is true, a user or API key with workflow.approve reviews the
release. Provision referenced Secrets separately.

Use --hive-acl to sync ACL scope membership. Writing scope membership or
adding/removing acl: tags requires acl.set on the syncing identity, in
addition to the usual resource permissions.

A D&R rule that starts a workflow of another organization (org) needs
workflow.exec in both, and a user's credentials ('limacharlie auth
login' or a user API key): the API key of an organization cannot push
such a rule.

Examples:
  limacharlie sync push --config-file org.yaml --all
  limacharlie sync push --config-file org.yaml --all --dry-run
  limacharlie sync push --config-file org.yaml --hive-dr-general --force
"""
register_explain("sync.push", _EXPLAIN_PUSH)


@group.command()
@click.option(
    "--config-file", required=True, type=click.Path(exists=True),
    help="Path to the configuration YAML file to push.",
)
@click.option("--force", is_flag=True, default=False, help="Remove cloud resources not in local file.")
@click.option("--dry-run", is_flag=True, default=False, help="Preview changes without applying.")
@_add_sync_flags
@pass_context
def push(ctx, config_file, force, dry_run, sync_all, outputs,
         integrity, exfil, artifact, resources, extensions, org_values,
         installation_keys, yara,
         hive_dr_general, hive_dr_mail, hive_mailsec_policy,
         hive_endpoint_control_policy, hive_endpoint_control_rule,
         hive_app_control_policy, hive_app_control_rule, hive_host_posture_rule, hive_dr_managed, hive_dr_service,
         hive_fp, hive_cloud_sensor, hive_extension_config,
         hive_yara, hive_lookup, hive_secret, hive_query,
         hive_playbook, hive_ai_agent, hive_ai_skill, hive_ai_memory,
         hive_cloudsec_policy, hive_cloudsec_provider, hive_cloudsec_query, hive_cloudsec_code_rule, hive_mailsec_provider,
         hive_external_adapter, hive_acl,
         hive_workflow, hive_workflow_policy, hive_workflow_connection, hive_workflow_library,
         hive_workflow_table) -> None:
    flags = _resolve_sync_flags(
        sync_all, outputs, integrity, exfil,
        artifact, resources, extensions, org_values,
        installation_keys, yara,
        hive_acl=hive_acl,
        hive_cloudsec_policy=hive_cloudsec_policy,
        hive_cloudsec_provider=hive_cloudsec_provider,
        hive_cloudsec_query=hive_cloudsec_query,
        hive_cloudsec_code_rule=hive_cloudsec_code_rule,
        hive_mailsec_provider=hive_mailsec_provider,
        hive_dr_general=hive_dr_general,
        hive_dr_mail=hive_dr_mail,
        hive_mailsec_policy=hive_mailsec_policy,
        hive_endpoint_control_policy=hive_endpoint_control_policy,
        hive_endpoint_control_rule=hive_endpoint_control_rule,
        hive_app_control_policy=hive_app_control_policy,
        hive_app_control_rule=hive_app_control_rule,
        hive_host_posture_rule=hive_host_posture_rule,
        hive_dr_managed=hive_dr_managed,
        hive_dr_service=hive_dr_service,
        hive_fp=hive_fp,
        hive_cloud_sensor=hive_cloud_sensor,
        hive_extension_config=hive_extension_config,
        hive_yara=hive_yara,
        hive_lookup=hive_lookup,
        hive_secret=hive_secret,
        hive_query=hive_query,
        hive_playbook=hive_playbook,
        hive_ai_agent=hive_ai_agent,
        hive_ai_skill=hive_ai_skill,
        hive_ai_memory=hive_ai_memory,
        hive_external_adapter=hive_external_adapter,
        hive_workflow=hive_workflow,
        hive_workflow_policy=hive_workflow_policy,
        hive_workflow_connection=hive_workflow_connection,
        hive_workflow_library=hive_workflow_library,
        hive_workflow_table=hive_workflow_table,
    )

    if not any(flags.values()):
        click.echo(
            "Error: Specify --all or at least one resource type flag.\n"
            "Suggestion: Use --all to push everything, or specific flags like --outputs or --hive-dr-general.",
            err=True,
        )
        ctx.exit(4)
        return

    org = _get_org(ctx)
    configs = Configs(org)
    warnings: list[dict[str, str]] = []
    results, errors = configs.push_from_file(
        config_file,
        warnings=warnings,
        is_force=force,
        is_dry_run=dry_run,
        **flags,
    )

    if not ctx.obj.quiet:
        if dry_run:
            click.echo("Dry run results:")
        for op, rtype, name in results:
            click.echo(f"  {op} {rtype}: {name}")
        if not results and not errors:
            click.echo("  No changes.")
        if errors:
            click.echo("Errors:", err=True)
            for err in errors:
                click.echo(f"  {err}", err=True)
        for warning in warnings:
            click.echo(f"Warning: {warning.get('hive', '')}/{warning.get('key', '')}: {warning['message']}", err=True)
        if hive_workflow and hive_workflow_policy:
            for text in workflow_package_notes(config_file):
                click.echo(f"Note: {text}", err=True)
    _output(ctx, [{"op": op, "type": rtype, "name": name} for op, rtype, name in results])
    if errors:
        ctx.exit(min(len(errors), 125))
