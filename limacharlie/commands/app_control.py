"""Application Control commands for LimaCharlie CLI v2.

Wraps the two Application Control hives:

* ``app_control_policy`` -- one record per policy (priority, platforms, tags,
  mode, stance, trust_os_vendor, on_enable, notify_users, show_tray_icon).
* ``app_control_rule`` -- one record per allow/deny/installer rule. The record
  name is the rule id; the rule names the policies it applies to.

Both hives are partitioned per organization and are governed by the
``app_control.get`` / ``app_control.set`` permissions. The hive commands are a
thin layer over the generic hive client: the server validates every record,
so the CLI does no client-side validation of field names or values.

It also wraps the user-facing requests of the ``ext-app-control`` extension
(:mod:`limacharlie.sdk.app_control`): ``status`` (whether sensors send the
Application Control events), ``readiness``, ``signers`` and the
``observations`` group (the applications sensors reported as blocked or
would-block: list, get, hosts, summary, set-status and allow).
"""

from __future__ import annotations

from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..sdk.app_control import (
    ALLOW_SCOPES,
    DISPOSITIONS,
    INSTALLER_KINDS,
    OBSERVATION_STATUSES,
    PLATFORMS,
    RULE_KINDS,
    SORT_FIELDS,
    TRIAGE_STATUSES,
    AppControl,
    build_filters,
    build_selection,
)
from ..sdk.organization import Organization
from ._hive_shortcut import PAGING_HELP, make_hive_group
from ._output_helpers import command_output

group = click.Group(
    "app-control",
    help="Manage Application Control policies and rules, and review observed applications.",
)

policy_group = make_hive_group(
    "policy", "app_control_policy", "Application Control policy",
    "Application Control policies", explain_prefix="app-control.policy",
)
rule_group = make_hive_group(
    "rule", "app_control_rule", "Application Control rule",
    "Application Control rules", explain_prefix="app-control.rule",
)
group.add_command(policy_group)
group.add_command(rule_group)


def _get_ac(ctx: click.Context) -> AppControl:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return AppControl(Organization(client))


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
                     help="Only applications a deny rule matched, or only the others."),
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

@group.command("status")
@pass_context
def status(ctx) -> None:
    """Whether sensors send the Application Control events.

    \b
    Examples:
      limacharlie app-control status
    """
    command_output(ctx, _get_ac(ctx).get_status())


@group.command("readiness")
@click.option("--policy", default=None, help="One policy; omit for every policy.")
@pass_context
def readiness(ctx, policy) -> None:
    """What enforcing a policy now would block.

    \b
    Examples:
      limacharlie app-control readiness --policy workstations
    """
    command_output(ctx, _get_ac(ctx).get_readiness(policy))


@group.command("signers")
@click.option("--prefix", default=None, help="Case-insensitive signer prefix.")
@_page_options
@pass_context
def signers(ctx, prefix, cursor, limit) -> None:
    """The signers observed in the org, with their application counts.

    \b
    Examples:
      limacharlie app-control signers --prefix micro
    """
    command_output(ctx, _get_ac(ctx).list_signers(prefix=prefix, cursor=cursor, limit=limit))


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
      limacharlie app-control observations list --status new --disposition would_block
      limacharlie app-control observations list --policy workstations --sort-by hosts
    """
    command_output(ctx, _get_ac(ctx).list_observations(
        filters=_filters(kw) or None, sort_by=sort_by, sort_asc=sort_asc, cursor=cursor, limit=limit,
    ))


@obs_group.command("get")
@click.option("--app-id", required=True, help="The application id.")
@pass_context
def obs_get(ctx, app_id) -> None:
    """One observed application: identity, per-policy totals, triage, top hosts."""
    command_output(ctx, _get_ac(ctx).get_observation(app_id))


@obs_group.command("hosts")
@click.option("--app-id", required=True, help="The application id.")
@click.option("--policy", default=None, help="Only hosts that hit this policy.")
@click.option("--hostname-prefix", default=None, help="Case-insensitive hostname prefix.")
@_page_options
@pass_context
def obs_hosts(ctx, app_id, policy, hostname_prefix, cursor, limit) -> None:
    """The hosts that reported an application, most recently seen first."""
    command_output(ctx, _get_ac(ctx).list_observation_hosts(
        app_id, policy=policy, hostname_prefix=hostname_prefix, cursor=cursor, limit=limit,
    ))


@obs_group.command("summary")
@pass_context
def obs_summary(ctx) -> None:
    """Observation counts by status and disposition, and ingest health."""
    command_output(ctx, _get_ac(ctx).get_observation_summary())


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
      limacharlie app-control observations set-status --to ignored --app-id <APP_ID>
      limacharlie app-control observations set-status --to pending \\
          --all-matching --status new --signer "Example Corp"
    """
    selection = _selection(app_ids, exclude_ids, all_matching, kw)
    ac = _get_ac(ctx)
    processed = 0
    not_found: list[str] = []
    cursor = None
    seen: set[str] = set()
    while True:
        resp = ac.set_observation_status(selection, new_status, note=note, cursor=cursor) or {}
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
              help=f"APP_ID=KIND: also write an installer rule ({', '.join(INSTALLER_KINDS)}); "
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
    """Write app_control_rule allow rules for observed applications.

    Review the plan with --dry-run, then apply it with --plan-digest and
    --confirm.

    \b
    Examples:
      limacharlie app-control observations allow --app-id <APP_ID> --dry-run
      limacharlie app-control observations allow --app-id <APP_ID> \\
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
    command_output(ctx, _get_ac(ctx).allow_observations(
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

register_explain("app-control", """\
Manage Application Control, which decides which programs may run on
endpoints (Windows, macOS and Linux).  Two kinds of records live in the
organization's hives:

  policy  A policy (hive 'app_control_policy').  It sets how and where
          the controls apply: its priority, platforms, tags, mode and
          stance.
  rule    An allow, deny or installer rule (hive 'app_control_rule').
          The record key is the rule id.  Each rule lists the policies
          it belongs to.

The 'ext-app-control' extension delivers the policies to the sensors and
records what they report:

  status        Whether sensors send the Application Control events.
  observations  Applications reported as blocked or would-block, or found
                running when a policy landed: list, get, hosts, summary,
                set-status (triage) and allow (write allow rules).
  readiness     What enforcing a policy now would block.
  signers       The signers observed in the org.

Both hives are per-organization.  Reading needs app_control.get and
writing needs app_control.set; the extension commands need ext.request
too, and set-status and allow need app_control.set.  The server validates
every record, so an invalid policy or rule is rejected with the reason.

Network Control (host firewall rules) is 'limacharlie network-control'.

Examples:
  limacharlie app-control policy list
  limacharlie app-control policy set --key workstations --input-file policy.yaml
  limacharlie app-control rule set --key block-tool-x --input-file rule.yaml
  limacharlie app-control status
  limacharlie app-control observations list --status new
  limacharlie app-control readiness --policy workstations
""")

register_explain("app-control.policy", """\
Manage Application Control policies (hive 'app_control_policy').  One
record per policy.  See 'limacharlie app-control policy set --ai-help'
for the record format.
""")

register_explain("app-control.rule", """\
Manage Application Control rules (hive 'app_control_rule').  One record
per allow, deny or installer rule, keyed by rule id.  See
'limacharlie app-control rule set --ai-help' for the record format.
""")

register_explain("app-control.policy.list", """\
List all Application Control policies stored in the organization.  Each
record is one policy.  The hive is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("app-control.policy.get", """\
Get a specific Application Control policy by key.  Returns the full
record including its data and metadata.
""")

register_explain("app-control.policy.set", """\
Create or update an Application Control policy.  The record key (--key)
is the policy name.

The data payload describes one policy:

  data:
    priority: 100            # integer
    platforms: [windows]     # list of: windows, macos, linux
    tags: [workstations]     # list of tags
    mode: permissive         # off | permissive | permissive_sync | enforcing
    stance: allowlist        # allowlist | blocklist
    trust_os_vendor: true    # boolean
    on_enable: report        # leave | report | terminate
    notify_users: false      # boolean
    show_tray_icon: false    # boolean

Fields:
  priority         Lower is evaluated first (default 0); ties go to the
                   record name.  A sensor gets the FIRST enabled policy
                   whose platforms and tags match it.
  platforms        Any-of.  Empty means Windows and macOS: a Linux sensor
                   is managed only by a policy that names linux.
  tags             The sensor must carry ALL of them; empty means any sensor.
  mode             off: nothing is evaluated.  permissive: evaluated after
                   the process starts, would-be blocks are reported, nothing
                   is blocked.  permissive_sync: the full blocking path runs
                   but always allows (soak this before enforcing).
                   enforcing: denied executions are blocked.
  stance           allowlist denies anything no rule allows; blocklist
                   allows anything no rule denies.  Required, no default.
  trust_os_vendor  Allow OS-vendor-signed programs (default true).  An
                   enforcing allowlist with this false is refused.
  on_enable        What happens to processes already running when the
                   policy lands: leave them, report the ones it would deny
                   (default), or terminate them (enforcing mode only).
  notify_users     Show each enforced block to the user as a desktop
                   notification (Windows and macOS; default false).
  show_tray_icon   Show the sensor's tray icon (default false).

Deleting a policy does not disarm sensors that already have it: set
mode: off to stand enforcement down.

The server validates the record and rejects invalid values with the
reason.  A new record sent with no metadata is enabled.  Passing --tag
or --comment without --enabled keeps an existing record's enabled state;
a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie app-control policy set --key workstations --input-file policy.yaml
  limacharlie app-control policy set --key workstations --input-file policy.yaml --enabled
""")

register_explain("app-control.policy.delete", """\
Delete an Application Control policy.  Requires --confirm.
""")

register_explain("app-control.rule.list", """\
List all Application Control rules stored in the organization.  Each
record is one allow, deny or installer rule, keyed by rule id.  The hive
is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("app-control.rule.get", """\
Get a specific Application Control rule by rule id.  Returns the full
record including its data and metadata.
""")

register_explain("app-control.rule.set", """\
Create or update an Application Control rule.  The record key (--key) is
the rule id, at most 64 bytes.

The data payload describes one rule:

  data:
    action: deny                     # allow | deny | installer
    kind: sha256                     # path | signer | signing_id | signer_root | sha256
    value: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    policies: [workstations]         # names of the policies the rule applies to

Fields:
  action    allow | deny | installer.  Deny rules win over allow rules.
            An installer names an updater: the programs it starts and
            the files they write are trusted; it never allows the
            installer itself, and it cannot be kind sha256.
  kind      path: exact path, or a directory prefix when the value ends
            with a separator (no wildcards).  signer: Authenticode subject
            (Windows) or Team ID (macOS).  signing_id: macOS signing
            identifier.  signer_root / sha256: 64-hex SHA-256 values (a
            signer_root is the certificate's SHA-256 thumbprint, not the
            SHA-1 one Windows shows by default).
  policies  Policy record names; empty means every policy.

Use --comment for a note and the record expiry for a temporary exception.
'app-control observations allow' writes allow rules for observed
applications, choosing the kind for you.

The server validates the record and rejects invalid values with the
reason.  A new record sent with no metadata is enabled.  Passing --tag
or --comment without --enabled keeps an existing record's enabled state;
a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie app-control rule set --key block-tool-x --input-file rule.yaml
  limacharlie app-control rule set --key block-tool-x --input-file rule.yaml --comment 'ticket 123' --enabled
""")

register_explain("app-control.rule.delete", """\
Delete an Application Control rule by rule id.  Requires --confirm.
""")

register_explain("app-control.status", """\
Report whether the org's sensors send the five APP_CONTROL_* events that
Observations, the alerts and the policy replies depend on.  It reads the
org's ext-exfil config and answers event_collection: state (ok,
rule_missing, rule_partial, no_exfil_config, exfil_config_disabled or
unknown), ok,
detail (what to do), and the rules collecting the events and what is
missing.  Runs with the extension's own key; needs ext.request.

Example:
  limacharlie app-control status
""")

register_explain("app-control.readiness", """\
Estimate, per policy, what enforcing it now would block: applications
needing attention (new and pending), accepted (ignored, still blocked
when enforcing) and covered (allowed), the hosts, and a lower bound of
blocks per day.  Needs app_control.get.

Examples:
  limacharlie app-control readiness
  limacharlie app-control readiness --policy workstations
""")

register_explain("app-control.signers", """\
List the distinct signers observed in the org with the number of observed
applications each signs, ordered by signer, case-insensitive.  A signer
as listed here is a valid --signer filter for 'observations list'.
Paged with --cursor / --limit.  Needs app_control.get.

Example:
  limacharlie app-control signers --prefix micro
""")

register_explain("app-control.observations", """\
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

register_explain("app-control.observations.list", """\
List observed applications, filtered and sorted by the extension, one
page at a time (--limit up to 200, default 50; pass next_cursor back as
--cursor).  Sort with --sort-by (last_seen, first_seen, hosts,
executions, name) and --asc/--desc.  See 'app-control observations
--ai-help' for the filters.

Examples:
  limacharlie app-control observations list --status new --disposition would_block
  limacharlie app-control observations list --signer "Example Corp" --sort-by hosts
""")

register_explain("app-control.observations.get", """\
Get one observed application by --app-id: its identity (name, path,
hash, signer, platforms), per-policy totals, triage record and the most
recently seen hosts.
""")

register_explain("app-control.observations.hosts", """\
List the hosts that reported one application (--app-id), most recently
seen first.  Narrow with --policy and --hostname-prefix; paged with
--cursor / --limit.
""")

register_explain("app-control.observations.summary", """\
Observation counts by triage status and by disposition (would_block,
enforced, resident, terminated), when data last arrived, and whether the
observation rules are installed.
""")

register_explain("app-control.observations.set-status", """\
Set the triage status of observed applications (--to new, ignored or
pending).  --status is a filter here, as in 'observations list'.  'allowed' cannot be set here: it is set by 'observations
allow', which writes the rule that backs it.

""" + _SELECTION_HELP + """  The extension processes a bounded number
of applications per call; this command continues until it is done and
prints the totals (processed, not_found).  Needs app_control.set.

Examples:
  limacharlie app-control observations set-status --to ignored --app-id <APP_ID>
  limacharlie app-control observations set-status --to pending \\
      --all-matching --status new --signer "Example Corp"
""")

register_explain("app-control.observations.allow", """\
Write app_control_rule allow rules for observed applications.  The
extension picks each rule's kind (signer, signing id, signer root, sha256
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
  limacharlie app-control observations allow --app-id <APP_ID> --dry-run
  limacharlie app-control observations allow --app-id <APP_ID> \\
      --plan-digest <DIGEST> --confirm
  limacharlie app-control observations allow --all-matching --status new \\
      --signer "Example Corp" --scope policies --scope-policy workstations --dry-run
""")
