"""Endpoint Control commands for LimaCharlie CLI v2.

Wraps the two Endpoint Control hives:

* ``endpoint_control_policy`` -- one record per group of machines: which
  sensors it is for, and the mode and default of the areas it covers
  (programs, network).
* ``endpoint_control_rule`` -- one record per app or per statement. The
  record name is the rule id that events show.

Both hives are partitioned per organization and are governed by the
``app_control.get`` / ``app_control.set`` permissions. The hive commands are a
thin layer over the generic hive client: the server validates every record,
so the CLI does no client-side validation of field names or values.

A policy that is deleted or disabled stops on the machines that no other
policy covers. ``policy delete``, ``policy disable`` and a ``policy set`` that
changes which machines the policy is for therefore ask the extension first how
many machines lose protection, and show it. Without an answer nothing changes.

It also wraps the user-facing requests of the ``ext-app-control`` extension
(:mod:`limacharlie.sdk.endpoint_control`): ``check`` (what happens on a
machine, and why), ``status`` (whether sensors send the events), ``readiness``,
``signers`` and the ``observations`` group (the applications sensors reported
as blocked or would-block: list, get, hosts, summary, set-status and allow).
"""

from __future__ import annotations

from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..errors import ApiError, LimaCharlieError
from ..sdk.endpoint_control import (
    ALLOW_SCOPES,
    AREAS,
    DIRECTIONS,
    DISPOSITIONS,
    INSTALLER_KINDS,
    OBSERVATION_STATUSES,
    PLATFORMS,
    POLICY_HIVE,
    PROTOCOLS,
    RULE_HIVE,
    RULE_KINDS,
    SORT_FIELDS,
    TRIAGE_STATUSES,
    EndpointControl,
    build_filters,
    build_selection,
)
from ..sdk.hive import Hive, HiveRecord, is_record_not_found
from ..sdk.organization import Organization
from ._hive_shortcut import PAGING_HELP, make_hive_group
from ._output_helpers import command_output

group = click.Group(
    "endpoint-control",
    help="Manage Endpoint Control (which programs may run, what the network allows) and review observed applications.",
)

_CHANGE_VERBS = {"delete": "Deleting", "disable": "Disabling", "update": "Changing"}


def _targeting(data: Any) -> Any:
    """What decides the machines and areas a policy is for, in a form that compares equal however it is written."""
    if not isinstance(data, dict):
        return data

    def names(key: str) -> Any:
        value = data.get(key)
        return sorted(value, key=str) if isinstance(value, list) else value or []

    return (
        data.get("priority") or 0,
        names("platforms") or sorted(PLATFORMS),
        names("tags"),
        names("exclude_tags"),
        [area for area in AREAS if data.get(area) is not None],
    )


def _policy_change(hive: Hive, record: HiveRecord) -> tuple[str, dict[str, Any] | None] | None:
    """The change that writing ``record`` makes to the machines of the stored policy, or None for no change."""
    try:
        stored = hive.get(record.name)
    except ApiError as err:
        if is_record_not_found(err):
            return None
        raise
    if stored.enabled is False:
        return None
    if record.etag is None:
        # What is counted is what gets replaced: a policy that somebody else saves meanwhile is refused.
        record.etag = stored.etag
    if record.enabled is False:
        return "disable", None
    if record.data is None or _targeting(record.data) == _targeting(stored.data):
        return None
    return "update", record.data


def _show_impact(ctx: click.Context, hive: Hive, change: str, record: HiveRecord, confirmed: bool) -> None:
    """Show how many machines lose protection, and stop a change that takes it away without --confirm."""
    data = None
    if change == "set":
        found = _policy_change(hive, record)
        if found is None:
            return
        change, data = found
    elif change == "disable" and record.enabled is False:
        return
    try:
        impact = _client(ctx).impact(record.name, change, data)
    except LimaCharlieError:
        click.echo("Nothing was changed: it is not known how many machines would lose protection.", err=True)
        raise
    # Always on stderr, also with --quiet: nobody should disarm machines without being told.
    click.echo(f"{_CHANGE_VERBS[change]} policy '{record.name}', out of {impact['total_sensors']} sensors:", err=True)
    for area in AREAS:
        count = impact[area]
        click.echo(
            f"  {area}: {count['losing']} lose protection, {count['changing_policy']} get another policy, "
            f"{count['gaining']} are newly covered", err=True)
    if not confirmed and change != "delete" and any(impact[area]["losing"] for area in AREAS):
        raise click.UsageError("Nothing was changed: machines would lose protection. To go on, add --confirm.")


policy_group = make_hive_group(
    "policy", POLICY_HIVE, "Endpoint Control policy",
    "Endpoint Control policies", explain_prefix="endpoint-control.policy", before_change=_show_impact,
)
rule_group = make_hive_group(
    "rule", RULE_HIVE, "Endpoint Control rule",
    "Endpoint Control rules", explain_prefix="endpoint-control.rule",
)
group.add_command(policy_group)
group.add_command(rule_group)


def _client(ctx: click.Context) -> EndpointControl:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return EndpointControl(Organization(client))


def _page_options(fn):
    fn = click.option("--cursor", default=None, help="The next_cursor of the previous page.")(fn)
    fn = click.option("--limit", type=click.IntRange(min=1, max=200), default=None,
                      help="Page size (default 50, at most 200).")(fn)
    return fn


def _filter_options(fn):
    """The observation filters, shared by list, set-status and allow."""
    options = [
        click.option("--status", "statuses", multiple=True, type=click.Choice(OBSERVATION_STATUSES),
                     help="Triage status (repeatable: any of them)."),
        click.option("--disposition", "dispositions", multiple=True, type=click.Choice(DISPOSITIONS),
                     help="would_block, enforced, resident or terminated (repeatable: any of them)."),
        click.option("--platform", "platforms", multiple=True, type=click.Choice(PLATFORMS),
                     help="Platform (repeatable: any of them)."),
        click.option("--policy", default=None, help="Only applications seen under this policy."),
        click.option("--signer", default=None, help="Only applications of this signer (as 'signers' spells it)."),
        click.option("--signature-status", "signature_statuses", multiple=True, type=int,
                     help="Sensor signature-status code (repeatable: any of them)."),
        click.option("--vendor-trusted/--not-vendor-trusted", "vendor_trusted", default=None,
                     help="Only applications the OS vendor trusts, or only the others."),
        click.option("--denied-by-rule/--not-denied-by-rule", "denied_by_rule", default=None,
                     help="Only applications a block rule matched, or only the others."),
        click.option("--first-seen-from", type=int, default=None, help="Epoch milliseconds."),
        click.option("--first-seen-to", type=int, default=None, help="Epoch milliseconds."),
        click.option("--last-seen-from", type=int, default=None, help="Epoch milliseconds."),
        click.option("--last-seen-to", type=int, default=None, help="Epoch milliseconds."),
        click.option("--search", default=None, help="Text searched in name, path, hash and signer."),
    ]
    for option in reversed(options):
        fn = option(fn)
    return fn


_FILTER_KEYS = (
    "statuses", "dispositions", "platforms", "policy", "signer", "signature_statuses",
    "vendor_trusted", "denied_by_rule", "first_seen_from", "first_seen_to",
    "last_seen_from", "last_seen_to", "search",
)


def _filters(kw: dict[str, Any]) -> dict[str, Any]:
    vendor = kw.get("vendor_trusted")
    return build_filters(
        status=list(kw.get("statuses") or ()),
        disposition=list(kw.get("dispositions") or ()),
        platform=list(kw.get("platforms") or ()),
        policy=kw.get("policy"),
        signer=kw.get("signer"),
        signature_status=list(kw.get("signature_statuses") or ()),
        vendor_trusted=None if vendor is None else int(vendor),
        denied_by_rule=kw.get("denied_by_rule"),
        first_seen_from=kw.get("first_seen_from"),
        first_seen_to=kw.get("first_seen_to"),
        last_seen_from=kw.get("last_seen_from"),
        last_seen_to=kw.get("last_seen_to"),
        search=kw.get("search"),
    )


def _selection(app_ids: tuple[str, ...], exclude_ids: tuple[str, ...], all_matching: bool,
               kw: dict[str, Any]) -> dict[str, Any]:
    """Build the selection from --app-id, or from the filters with --all-matching."""
    filters = _filters(kw)
    if app_ids:
        if filters or all_matching:
            raise click.UsageError("select by --app-id or by filters (with --all-matching), not both.")
        return build_selection(app_ids=list(app_ids), exclude_ids=list(exclude_ids))
    if not all_matching:
        raise click.UsageError(
            "name the applications with --app-id, or select every application matching the "
            "filters with --all-matching (no filter: every observed application)."
        )
    return build_selection(filter=filters, exclude_ids=list(exclude_ids))


def _pairs(values: tuple[str, ...], flag: str, kinds: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in values:
        app_id, sep, kind = item.rpartition("=")
        if not sep or not app_id or kind not in kinds:
            raise click.BadParameter(
                f"expected APP_ID=KIND with KIND one of {', '.join(kinds)}, got {item!r}",
                param_hint=flag,
            )
        out[app_id] = kind
    return out


_SELECTION_HELP = (
    "Select applications with --app-id (repeatable, at most 500), or with the filter options "
    "plus --all-matching (resolved by the extension, exact at any size); --exclude-id leaves "
    "some out."
)


# ---------------------------------------------------------------------------
# Extension requests
# ---------------------------------------------------------------------------

@group.command("check")
@click.option("--area", type=click.Choice(AREAS), required=True,
              help="programs: may this program run. network: may this connection happen.")
@click.option("--sid", default=None, help="The machine: a sensor ID.")
@click.option("--platform", type=click.Choice(PLATFORMS), default=None,
              help="Instead of --sid: the platform of a machine that you describe.")
@click.option("--tag", "-t", "tags", multiple=True, help="With --platform: a tag of that machine (repeatable).")
@click.option("--path", default=None, help="The program: its full path.")
@click.option("--signer", default=None, help="The program: its signer (Authenticode subject or Apple Team ID).")
@click.option("--signing-id", default=None, help="The program: its macOS signing identifier.")
@click.option("--signer-root", default=None, help="The program: the SHA-256 thumbprint of its root certificate.")
@click.option("--sha256", default=None, help="The program: its SHA-256.")
@click.option("--remote", default=None, help="The connection: the remote address.")
@click.option("--domain", default=None, help="The connection: the remote domain.")
@click.option("--port", type=click.IntRange(min=0, max=65535), default=None,
              help="The connection: the remote port (outbound) or the local port (inbound).")
@click.option("--protocol", type=click.Choice(PROTOCOLS), default=None, help="The connection: its protocol.")
@click.option("--direction", type=click.Choice(DIRECTIONS), default=None, help="The connection: its direction.")
@click.option("--user", default=None, help="The connection: the user it runs as.")
@pass_context
def check(ctx, area, sid, platform, tags, path, signer, signing_id, signer_root, sha256,
          remote, domain, port, protocol, direction, user) -> None:
    """What happens to a program or a connection on a machine, and why.

    \b
    Examples:
      limacharlie endpoint-control check --area programs --sid <SID> \\
          --path 'C:\\Tools\\tool.exe'
      limacharlie endpoint-control check --area network --platform windows \\
          --tag workstations --remote 203.0.113.10 --port 443 --protocol tcp
    """
    if bool(sid) == bool(platform):
        raise click.UsageError("name the machine with --sid, or describe one with --platform (and --tag).")
    if sid and tags:
        raise click.UsageError("--tag describes a machine and goes with --platform. A sensor has its own tags.")
    app = {key: value for key, value in (
        ("path", path), ("signer", signer), ("signing_id", signing_id),
        ("signer_root", signer_root), ("sha256", sha256),
    ) if value is not None}
    connection = {key: value for key, value in (
        ("remote", remote), ("domain", domain), ("port", port),
        ("protocol", protocol), ("direction", direction), ("user", user),
    ) if value is not None}
    if area == "programs" and connection:
        raise click.UsageError("the options of a connection go with --area network.")
    if area == "programs" and not app:
        raise click.UsageError("say which program: --path, --signer, --signing-id, --signer-root or --sha256.")
    command_output(ctx, _client(ctx).check(
        area, sid=sid, platform=platform, tags=list(tags), app=app, connection=connection,
    ))


@group.command("status")
@pass_context
def status(ctx) -> None:
    """Whether sensors send the events that observations depend on.

    \b
    Examples:
      limacharlie endpoint-control status
    """
    command_output(ctx, _client(ctx).get_status())


@group.command("readiness")
@click.option("--policy", default=None, help="One policy; omit for every policy.")
@pass_context
def readiness(ctx, policy) -> None:
    """What enforcing a policy now would block.

    \b
    Examples:
      limacharlie endpoint-control readiness --policy workstations
    """
    command_output(ctx, _client(ctx).get_readiness(policy))


@group.command("signers")
@click.option("--prefix", default=None, help="Case-insensitive signer prefix.")
@_page_options
@pass_context
def signers(ctx, prefix, cursor, limit) -> None:
    """The signers observed in the org, with their application counts.

    \b
    Examples:
      limacharlie endpoint-control signers --prefix micro
    """
    command_output(ctx, _client(ctx).list_signers(prefix=prefix, cursor=cursor, limit=limit))


obs_group = click.Group(
    "observations",
    help="Applications sensors reported as blocked or would-block, or found running when a policy landed.",
)
group.add_command(obs_group)


@obs_group.command("list")
@_filter_options
@click.option("--sort-by", type=click.Choice(SORT_FIELDS), default=None,
              help="last_seen (default), first_seen, hosts, executions or name.")
@click.option("--asc/--desc", "sort_asc", default=None, help="Sort order (default depends on --sort-by).")
@_page_options
@pass_context
def obs_list(ctx, sort_by, sort_asc, cursor, limit, **kw) -> None:
    """List observed applications, one page at a time.

    \b
    Examples:
      limacharlie endpoint-control observations list --status new --disposition would_block
      limacharlie endpoint-control observations list --policy workstations --sort-by hosts
    """
    command_output(ctx, _client(ctx).list_observations(
        filters=_filters(kw) or None, sort_by=sort_by, sort_asc=sort_asc, cursor=cursor, limit=limit,
    ))


@obs_group.command("get")
@click.option("--app-id", required=True, help="The application id.")
@pass_context
def obs_get(ctx, app_id) -> None:
    """One observed application: identity, per-policy totals, triage, top hosts."""
    command_output(ctx, _client(ctx).get_observation(app_id))


@obs_group.command("hosts")
@click.option("--app-id", required=True, help="The application id.")
@click.option("--policy", default=None, help="Only hosts that hit this policy.")
@click.option("--hostname-prefix", default=None, help="Case-insensitive hostname prefix.")
@_page_options
@pass_context
def obs_hosts(ctx, app_id, policy, hostname_prefix, cursor, limit) -> None:
    """The hosts that reported an application, most recently seen first."""
    command_output(ctx, _client(ctx).list_observation_hosts(
        app_id, policy=policy, hostname_prefix=hostname_prefix, cursor=cursor, limit=limit,
    ))


@obs_group.command("summary")
@pass_context
def obs_summary(ctx) -> None:
    """Observation counts by status and disposition, and ingest health."""
    command_output(ctx, _client(ctx).get_observation_summary())


@obs_group.command("set-status")
@click.option("--to", "new_status", type=click.Choice(TRIAGE_STATUSES), required=True,
              help="new, ignored or pending ('allowed' is set by 'observations allow').")
@click.option("--note", default=None, help="Optional note kept with the triage record.")
@click.option("--app-id", "app_ids", multiple=True, help="An application id (repeatable).")
@click.option("--exclude-id", "exclude_ids", multiple=True, help="An application id to leave out (repeatable).")
@click.option("--all-matching", is_flag=True, default=False,
              help="Select every application matching the filter options.")
@_filter_options
@pass_context
def obs_set_status(ctx, new_status, note, app_ids, exclude_ids, all_matching, **kw) -> None:
    """Set the triage status of observed applications.

    The extension processes a bounded number per call; this command calls
    again with the continuation until it is done and prints the totals.

    \b
    Examples:
      limacharlie endpoint-control observations set-status --to ignored --app-id <APP_ID>
      limacharlie endpoint-control observations set-status --to pending \\
          --all-matching --status new --signer "Example Corp"
    """
    selection = _selection(app_ids, exclude_ids, all_matching, kw)
    client = _client(ctx)
    processed = 0
    not_found: list[str] = []
    cursor = None
    seen: set[str] = set()
    while True:
        resp = client.set_observation_status(selection, new_status, note=note, cursor=cursor) or {}
        processed += int(resp.get("processed") or 0)
        not_found.extend(resp.get("not_found") or [])
        next_cursor = resp.get("next_cursor")
        if resp.get("done", True):
            break
        if not next_cursor:
            raise click.ClickException(
                f"the extension reported more to do but no continuation after {processed} applications; "
                "re-run the command to continue."
            )
        if next_cursor in seen:
            raise click.ClickException(
                f"the extension returned the same continuation twice after {processed} applications; "
                "re-run the command to continue."
            )
        seen.add(next_cursor)
        cursor = next_cursor
    command_output(ctx, {"processed": processed, "not_found": not_found, "done": True})


@obs_group.command("allow")
@click.option("--app-id", "app_ids", multiple=True, help="An application id (repeatable, at most 500).")
@click.option("--exclude-id", "exclude_ids", multiple=True, help="An application id to leave out (repeatable).")
@click.option("--all-matching", is_flag=True, default=False,
              help="Select every application matching the filter options.")
@_filter_options
@click.option("--scope", type=click.Choice(ALLOW_SCOPES), default=None,
              help="observed (default: the policies each application was seen under), all, or policies.")
@click.option("--scope-policy", "scope_policies", multiple=True,
              help="With --scope policies: a policy the rules apply to (repeatable).")
@click.option("--override", "overrides", multiple=True,
              help=f"APP_ID=KIND: the rule kind for one application ({', '.join(RULE_KINDS)}).")
@click.option("--installer", "installers", multiple=True,
              help=f"APP_ID=KIND: also write a trusted_installer rule ({', '.join(INSTALLER_KINDS)}); "
                   "needs --confirm-broad.")
@click.option("--confirm-broad", is_flag=True, default=False,
              help="Confirm rules that trust a whole signer or certificate root, and installer rules.")
@click.option("--dry-run", is_flag=True, default=False, help="Return the plan without writing anything.")
@click.option("--plan-digest", default=None,
              help="The plan_digest of the reviewed dry run (required to write): refused if the plan changed since.")
@click.option("--confirm", is_flag=True, default=False, help="Write the rules (with --plan-digest; not needed with --dry-run).")
@pass_context
def obs_allow(ctx, app_ids, exclude_ids, all_matching, scope, scope_policies, overrides, installers,
              confirm_broad, dry_run, plan_digest, confirm, **kw) -> None:
    """Write endpoint_control_rule allow rules for observed applications.

    Review the plan with --dry-run, then apply it with --plan-digest and
    --confirm.

    \b
    Examples:
      limacharlie endpoint-control observations allow --app-id <APP_ID> --dry-run
      limacharlie endpoint-control observations allow --app-id <APP_ID> \\
          --plan-digest <DIGEST> --confirm
    """
    selection = _selection(app_ids, exclude_ids, all_matching, kw)
    if scope_policies and scope not in (None, "policies"):
        raise click.UsageError("--scope-policy needs --scope policies.")
    if scope == "policies" and not scope_policies:
        raise click.UsageError("--scope policies needs at least one --scope-policy.")
    if not dry_run and (not confirm or not plan_digest):
        raise click.UsageError(
            "this writes allow rules. Review the plan with --dry-run first, then re-run with "
            "--plan-digest <plan_digest from the dry run> --confirm."
        )
    command_output(ctx, _client(ctx).allow_observations(
        selection,
        scope=scope,
        policies=list(scope_policies),
        dry_run=dry_run,
        confirm_broad=confirm_broad,
        overrides=_pairs(overrides, "--override", RULE_KINDS) or None,
        installers=_pairs(installers, "--installer", INSTALLER_KINDS) or None,
        plan_digest=plan_digest,
    ))


# ---------------------------------------------------------------------------
# Explain texts
# ---------------------------------------------------------------------------

register_explain("endpoint-control", """\
Manage Endpoint Control, which decides which programs may run on a
machine and what the network allows (Windows, macOS and Linux).  Two kinds
of records live in the organization's hives:

  policy  One per group of machines (hive 'endpoint_control_policy'): which
          sensors it is for, and the mode and the default of each area that
          it covers, programs and network.
  rule    One per app or per statement (hive 'endpoint_control_rule'): an
          app that may or may not run, or what may connect where.  The
          record key is the rule id that events show.

Rules have no order.  A block always wins.

The 'ext-app-control' extension delivers the policies to the sensors and
records what they report:

  check         What happens to a program or a connection on a machine,
                and which policy and rule decide it.  Changes nothing.
  status        Whether sensors send the events that observations need.
  observations  Applications reported as blocked or would-block, or found
                running when a policy landed: list, get, hosts, summary,
                set-status (triage) and allow (write allow rules).
  readiness     What enforcing a policy now would block.
  signers       The signers observed in the org.

Both hives are per-organization.  Reading needs app_control.get and
writing needs app_control.set; the extension commands need ext.request
too, and set-status and allow need app_control.set.  The server validates
every record, so an invalid policy or rule is rejected with the reason.

Sensors apply the network area from endpoint agent 5.6.0; on Windows they
also need kernel driver 5.6.0.

Examples:
  limacharlie endpoint-control policy list
  limacharlie endpoint-control policy set --key workstations --input-file policy.yaml
  limacharlie endpoint-control rule set --key block-tool-x --input-file rule.yaml
  limacharlie endpoint-control check --area programs --sid <SID> --path /usr/bin/nc
  limacharlie endpoint-control status
  limacharlie endpoint-control observations list --status new
  limacharlie endpoint-control readiness --policy workstations
""")

register_explain("endpoint-control.policy", """\
Manage Endpoint Control policies (hive 'endpoint_control_policy').  One
record per group of machines.  See 'limacharlie endpoint-control policy set
--ai-help' for the record format.

Deleting or disabling a policy stops it on the machines that no other policy
covers.  'delete', 'disable' and a 'set' that changes which machines the
policy is for first show how many machines lose protection.  This asks the
'ext-app-control' extension and needs app_control.get and ext.request.  If
the extension doesn't answer, nothing changes.
""")

register_explain("endpoint-control.rule", """\
Manage Endpoint Control rules (hive 'endpoint_control_rule').  One record
per app or per statement, keyed by rule id.  See 'limacharlie
endpoint-control rule set --ai-help' for the record format.
""")

register_explain("endpoint-control.policy.list", """\
List all Endpoint Control policies stored in the organization.  Each
record is one policy.  The hive is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("endpoint-control.policy.get", """\
Get a specific Endpoint Control policy by key.  Returns the full
record including its data and metadata.
""")

register_explain("endpoint-control.policy.set", """\
Create or update an Endpoint Control policy.  The record key (--key) is
the policy name that events show, at most 128 bytes.

The data payload describes one policy.  It covers at least one of the areas
programs and network:

  data:
    priority: 100              # integer, lower first (default 0)
    platforms: [windows]       # windows, macos, linux; empty = all three
    tags: [workstations]       # the sensor must have all of them
    exclude_tags: [lab]        # the sensor must have none of them
    show_tray_icon: false      # the sensor's tray icon (Windows and macOS)
    programs:
      mode: audit              # off | audit | rehearsal | enforcing
      default: block           # allow | block
      trust_os_vendor: true    # default true
      on_enable: report        # leave | report | terminate (default report)
      notify_users: false
    network:
      mode: audit              # off | audit | enforcing
      inbound: allow           # allow | block | report
      outbound: allow          # allow | block | report
      notify_users: false
      max_age_sec: 0           # 0, or 7200 to 31536000

Which policy applies: each area is settled on its own.  The first enabled
policy, by priority and then by name, that matches the sensor and has the
area decides it.  Where no policy covers an area, nothing in it is blocked.

The programs area:
  mode             off: nothing is checked.  audit: a program that the
                   policy would block runs, and is reported.  rehearsal: the
                   whole blocking path runs, then allows.  enforcing:
                   blocks.  Required.
  default          What happens to a program that no rule names.  Required.
  trust_os_vendor  Allow programs signed by the OS vendor.  enforcing with
                   'default: block' and this false is refused.
  on_enable        What happens to programs that already run when the policy
                   arrives: leave them, report the ones it would block, or
                   terminate them (enforcing only).

The network area:
  inbound, outbound  What happens to a connection that no rule settles.
                     Required.  'outbound: block' cuts a machine off from
                     everything that no rule allows, the cloud metadata
                     service included.  report lets it pass and reports it.
  max_age_sec        0 never ages.  Past this age, a sensor that cannot
                     reach LimaCharlie goes back to audit.

notify_users shows each block on the user's desktop (Windows and macOS).

Changing priority, platforms, tags, exclude_tags or the areas of an enabled
policy first shows how many machines lose protection, and so does disabling
it with --disabled.  If any do, the command needs --confirm.  The same goes
for 'policy disable'.

The server validates the record and rejects invalid values with the
reason.  A new record sent with no metadata is enabled.  Passing --tag
or --comment without --enabled keeps an existing record's enabled state;
a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie endpoint-control policy set --key workstations --input-file policy.yaml
  limacharlie endpoint-control policy set --key workstations --input-file policy.yaml --enabled
""")

register_explain("endpoint-control.policy.delete", """\
Delete an Endpoint Control policy.  The policy stops on every machine that
no other policy covers, the next time the sensor syncs.

Without --confirm the command only shows how many machines lose protection
and deletes nothing.  With --confirm it shows them and deletes the policy.
If the extension can't count them, nothing is deleted.

Example:
  limacharlie endpoint-control policy delete --key workstations --confirm
""")

register_explain("endpoint-control.policy.disable", """\
Disable an Endpoint Control policy (sets usr_mtd.enabled to false).  The
policy stops on every machine that no other policy covers, as when it is
deleted.  The command shows how many machines lose protection, and needs
--confirm if any do.  If the extension can't count them, nothing changes.
""")

register_explain("endpoint-control.rule.list", """\
List all Endpoint Control rules stored in the organization.  Each record is
one rule, keyed by rule id.  The hive is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("endpoint-control.rule.get", """\
Get a specific Endpoint Control rule by rule id.  Returns the full record
including its data and metadata.
""")

register_explain("endpoint-control.rule.set", """\
Create or update an Endpoint Control rule.  The record key (--key) is the
rule id that events show: at most 64 bytes, never 'default' and without
'~'.  A rule that says more than one thing is sent to sensors in parts and
can have a name of at most 58 bytes.  The events of its parts show
'<name>~2', '<name>~3' and so on.

An app that may run on the workstations:

  data:
    apps:
      - signer: "Example Corp"
    run: allow
    policies: [workstations]

An app that may only talk to its own service:

  data:
    apps:
      - path: 'C:\\Program Files\\Example\\agent.exe'
    include_children: false
    network:
      default: block
      allow: ['*.example.com']

A range that no machine may reach, except one address:

  data:
    apps: any
    network:
      block:
        - remote: [203.0.113.0/24]
          except: {remote: [203.0.113.10]}

Fields:
  apps               any, or 1 to 1024 selectors with one key each.  One
                     match is enough.  path: an exact path, or a folder
                     when it ends with a separator (no wildcards).  signer:
                     the Authenticode subject (Windows) or the Team ID
                     (macOS).  signing_id: the macOS signing identifier.
                     signer_root, sha256: SHA-256 values in 64 hex digits
                     (signer_root is the thumbprint of the root certificate).
  run                allow | block.  Needs named apps.  A block wins.
  trusted_installer  true: what this program starts and writes may run.  It
                     does not allow the program itself.  Not with sha256.
  network            Any of default, allow, block and report.
  include_children   Required with network on named apps.  Only false for now:
                     the limits are for the app, not for what it starts.
  policies           Policy names.  Empty means every policy.
  exclude_tags       The rule does not apply on machines with one of these.
  users, schedule, active_from, active_until
                     Narrow the network part.  Not with run or
                     trusted_installer.

The network part:
  default  allow | block: what happens to outbound connections of these apps
           that no entry settles.  Needs named apps.
  allow, block, report
           Lists of entries.  An entry is an address, a range or a domain
           ('example.com', '*.example.com'), or an object with any of:
             remote     Addresses, ranges, domains and {lookup: <name>}.
             ports      "443", "8000-8100" or 53.  The remote port outbound,
                        the local port inbound.  Not with icmp.
             protocols  tcp, udp, icmp.
             direction  outbound (default) | inbound | both.  Domains are
                        outbound only.
             except     In block only: what the block does not cover, by
                        remote (addresses and ranges), ports, protocols and
                        apps.
           What an entry leaves out matches anything.

How a connection is settled, with no order between rules:
  1. A block entry that matches: blocked.
  2. Outbound, and a rule that names the app has a default: allowed if an
     allow entry of a rule that names the app matches, else that default.
  3. Otherwise allowed if any allow entry matches, else the default of the
     policy.

users: a SID, group:<SID>, a uid, group:<gid>, an account name or
group:<name>.  schedule: {tz: America/New_York, windows: [{days: [mon, tue],
start: "08:00", end: "18:00"}]}; without tz, the time of the host.
active_from and active_until are RFC 3339 times.  Put quotes around times in
YAML.  You must be able to read each Lookup that a rule names.

Use --comment for a note and the record expiry for a temporary exception.
'endpoint-control observations allow' writes allow rules for observed
applications and picks the selector for you.

The server validates the record and rejects invalid values with the
reason.  A new record sent with no metadata is enabled.  Passing --tag
or --comment without --enabled keeps an existing record's enabled state;
a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie endpoint-control rule set --key block-tool-x --input-file rule.yaml
  limacharlie endpoint-control rule set --key block-tool-x --input-file rule.yaml --comment 'ticket 123' --enabled
""")

register_explain("endpoint-control.rule.delete", """\
Delete an Endpoint Control rule by rule id.  Requires --confirm.
""")

register_explain("endpoint-control.check", """\
Say what Endpoint Control does to a program or a connection on a machine,
and why.  It reads the saved records and changes nothing.

Name the machine with --sid, or describe one with --platform and --tag.

  --area programs  May this program run?  Say which one with --path,
                   --signer, --signing-id, --signer-root or --sha256.  Give
                   all that you know: a rule can name any of them.
  --area network   May this connection happen?  Describe it with --remote,
                   --domain, --port, --protocol, --direction and --user, and
                   the program with the options above.

The answer has the policy and its mode, the decision (allow, block, report
or none), whether it is enforced, the step and the rule that settled it, and
the reason in one sentence.  Read warnings too.  Needs app_control.get and
ext.request.

Examples:
  limacharlie endpoint-control check --area programs --sid <SID> \\
      --path 'C:\\Tools\\tool.exe' --signer "Example Corp"
  limacharlie endpoint-control check --area network --platform linux \\
      --tag servers --remote 203.0.113.10 --port 443 --protocol tcp
""")

register_explain("endpoint-control.status", """\
Report whether the org's sensors send the five APP_CONTROL_* events that
Observations, the alerts and the policy replies depend on.  It reads the
org's ext-exfil config and answers event_collection: state (ok,
rule_missing, rule_partial, no_exfil_config, exfil_config_disabled or
unknown), ok,
detail (what to do), and the rules collecting the events and what is
missing.  Runs with the extension's own key; needs ext.request.

Example:
  limacharlie endpoint-control status
""")

register_explain("endpoint-control.readiness", """\
Estimate, per policy, what enforcing it now would block: applications
needing attention (new and pending), accepted (ignored, still blocked
when enforcing) and covered (allowed), the hosts, and a lower bound of
blocks per day.  Needs app_control.get.

Examples:
  limacharlie endpoint-control readiness
  limacharlie endpoint-control readiness --policy workstations
""")

register_explain("endpoint-control.signers", """\
List the distinct signers observed in the org with the number of observed
applications each signs, ordered by signer, case-insensitive.  A signer
as listed here is a valid --signer filter for 'observations list'.
Paged with --cursor / --limit.  Needs app_control.get.

Example:
  limacharlie endpoint-control signers --prefix micro
""")

register_explain("endpoint-control.observations", """\
Observed applications: what sensors reported as blocked or would-block
(APP_CONTROL_DENIED and its summaries), or found already running when a
policy landed (APP_CONTROL_RESIDENT).  Each application has a triage
status: new, ignored, pending, or allowed (set only by 'allow', which
writes the rule that backs it).

  list        Filter, sort and page the applications.
  get         One application: per-policy totals, triage, top hosts.
  hosts       The hosts that reported one application.
  summary     Counts by status and disposition, and ingest health.
  set-status  Set the triage status (new, ignored or pending).
  allow       Write allow rules for applications (dry run first).

Reads need app_control.get; set-status and allow need app_control.set.
All of them need ext.request and run with your own credentials.

Filters (list, and the selection of set-status and allow): --status,
--disposition (would_block, enforced, resident, terminated), --platform,
--policy, --signer, --signature-status, --vendor-trusted /
--not-vendor-trusted, --denied-by-rule / --not-denied-by-rule,
--first-seen-from/--first-seen-to, --last-seen-from/--last-seen-to (epoch
milliseconds) and --search.  Repeatable filters match any of their
values; different filters are ANDed.
""")

register_explain("endpoint-control.observations.list", """\
List observed applications, filtered and sorted by the extension, one
page at a time (--limit up to 200, default 50; pass next_cursor back as
--cursor).  Sort with --sort-by (last_seen, first_seen, hosts,
executions, name) and --asc/--desc.  See 'endpoint-control
observations --ai-help' for the filters.

Examples:
  limacharlie endpoint-control observations list --status new --disposition would_block
  limacharlie endpoint-control observations list --signer "Example Corp" --sort-by hosts
""")

register_explain("endpoint-control.observations.get", """\
Get one observed application by --app-id: its identity (name, path,
hash, signer, platforms), per-policy totals, triage record and the most
recently seen hosts.
""")

register_explain("endpoint-control.observations.hosts", """\
List the hosts that reported one application (--app-id), most recently
seen first.  Narrow with --policy and --hostname-prefix; paged with
--cursor / --limit.
""")

register_explain("endpoint-control.observations.summary", """\
Observation counts by triage status and by disposition (would_block,
enforced, resident, terminated), when data last arrived, and whether the
observation rules are installed.
""")

register_explain("endpoint-control.observations.set-status", """\
Set the triage status of observed applications (--to new, ignored or
pending).  --status is a filter here, as in 'observations list'.  'allowed' cannot be set here: it is set by 'observations
allow', which writes the rule that backs it.

""" + _SELECTION_HELP + """  The extension processes a bounded number
of applications per call; this command continues until it is done and
prints the totals (processed, not_found).  Needs app_control.set.

Examples:
  limacharlie endpoint-control observations set-status --to ignored --app-id <APP_ID>
  limacharlie endpoint-control observations set-status --to pending \\
      --all-matching --status new --signer "Example Corp"
""")

register_explain("endpoint-control.observations.allow", """\
Write endpoint_control_rule allow rules for observed applications.  The
extension picks how each rule names its application (signer, signing id, signer root, sha256
or path, in that order of preference; on Linux the exact path when only
root can write there, else sha256) and refuses user-writable paths and
invalid signatures.  --override APP_ID=KIND forces a kind; an application
that cannot have it is skipped with the reason.

""" + _SELECTION_HELP + """

Scope (which policies the rules name): --scope observed (default: the
policies each application was seen under), all (every policy), or
policies with one or more --scope-policy.

Rules that trust everything a signer or certificate root signs, and
every installer rule (--installer APP_ID=KIND, KIND one of signer,
signing_id, signer_root or path), need --confirm-broad.

Workflow: run with --dry-run to get the plan and its plan_digest, then
re-run with --plan-digest <digest> --confirm.  Both are required to write:
the CLI never applies a plan nobody reviewed.  The apply is refused (and
nothing is written) if the plan changed since the dry run.  Needs
app_control.set.

Examples:
  limacharlie endpoint-control observations allow --app-id <APP_ID> --dry-run
  limacharlie endpoint-control observations allow --app-id <APP_ID> \\
      --plan-digest <DIGEST> --confirm
  limacharlie endpoint-control observations allow --all-matching --status new \\
      --signer "Example Corp" --scope policies --scope-policy workstations --dry-run
""")
