"""Mitigation commands for LimaCharlie CLI v2.

Wraps the ``ext-mitigation`` extension (reversible mitigations for hosts with a
known-exploited CVE that cannot be patched yet):

* ``status`` / ``pipeline`` / ``proposals`` -- where things stand.
* ``catalog`` / ``catalog-status`` -- the records LimaCharlie ships.
* ``exposure`` / ``exposure-summary`` -- which hosts are exposed, and coverage.
* ``audit`` / ``propose`` (``--dry-run``) / ``approve`` / ``reject`` -- roll out.
* ``test-monitor`` / ``promote`` -- monitor mode, then enforce.
* ``remove`` -- take a mitigation off hosts.
* ``authoring-kit`` / ``validate`` -- write records.
* ``record`` -- the org's records (the ``mitigation`` hive): list, get, set,
  delete, enable, disable, tag, activate, deactivate.
* ``catalog-install`` -- install or update a catalog record, as the console does.
* ``request-precheck`` / ``request-draft`` / ``tick``.

Every action is impersonated (it runs with the caller's own permissions). The
extension validates every request, so the CLI checks only its own flags: an
explicit host target for anything that acts on hosts, and ``--confirm`` for
anything that changes hosts or covers every exposed host.
"""

from __future__ import annotations

from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..errors import LimaCharlieError
from ..sdk.mitigation import (
    ENFORCEMENTS,
    EXPOSURE_FILTERS,
    PIPELINE_FILTERS,
    PIPELINE_STAGES,
    PLATFORMS,
    PROMOTE_INCLUDES,
    PROPOSAL_STATES,
    STATUS_BUCKETS,
    Mitigation,
)
from ..sdk.organization import Organization
from ._hive_shortcut import make_hive_group
from ._input_helpers import load_file, load_stdin
from .. import output as output_state
from ..output import detect_output_format, format_output
from ._output_helpers import command_output

group = click.Group(
    "mitigation",
    help="Mitigation: reversible host mitigations for known-exploited CVEs (status, propose, approve, promote, remove).",
)


def _get_mit(ctx: click.Context) -> Mitigation:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return Mitigation(Organization(client))


def _out(ctx: click.Context, rows: str | None, data: Any) -> None:
    """Print an answer.

    Every format but a table prints the answer whole. A table cannot show
    nested values, so it shows the answer's ``rows`` list as a table followed
    by the rest of the answer as YAML (cursor included), an answer that is
    itself a list of rows (``rows=""``) as a table, and any other answer as
    YAML. With --filter or --fields the answer is printed as usual.
    """
    fmt = ctx.obj.output_format or detect_output_format()
    if fmt != "table" or ctx.obj.quiet or output_state._filter_expr or output_state._fields:
        command_output(ctx, data)
        return
    if rows == "" and isinstance(data, list) and data and all(isinstance(r, dict) for r in data):
        click.echo(format_output(data, "table"))
        return
    if rows and isinstance(data, dict) and isinstance(data.get(rows), list) and data[rows] \
            and all(isinstance(r, dict) for r in data[rows]):
        items = data[rows]
        if rows == "proposals":
            # The API sends alphabetized keys. At terminal width the first
            # few fields would hide both the proposal identity and its state.
            first = ("id", "state", "proposal_id", "enforcement", "hosts", "breakage")
            items = [{**{k: row[k] for k in first if k in row}, **row} for row in items]
        click.echo(format_output(items, "table"))
        rest = {k: v for k, v in data.items() if k != rows and v not in (None, "", [], {})}
        if rest:
            click.echo(format_output(rest, "yaml"))
        return
    click.echo(format_output(data, "yaml"))


def _require_confirm(confirm: bool, what: str) -> None:
    if not confirm:
        raise click.UsageError(f"{what} Re-run with --confirm to proceed.")


def _page_options(max_limit: int):
    def deco(fn):
        fn = click.option("--cursor", default=None, help="The cursor of the previous page.")(fn)
        fn = click.option("--limit", type=click.IntRange(min=1, max=max_limit), default=None,
                          help=f"Page size (at most {max_limit}).")(fn)
        return fn
    return deco


_ID_HELP = "The mitigation id (the record key in the 'mitigation' hive)."
_HOLDS_HELP = (
    "Before a promotion, read the proposal's holds with 'mitigation status --proposal-id <id>' and pass them "
    "back with --expect-holds-file (or --expect-no-holds when it lists none): the extension then refuses "
    "the promotion (holds_changed) if the holds changed since you read them."
)

# ---------------------------------------------------------------------------
# Explain texts
# ---------------------------------------------------------------------------

register_explain("mitigation", """\
Mitigation ('ext-mitigation') covers hosts that have a known-exploited CVE and
cannot be patched yet: the sensor applies one small reversible mitigation,
reads the host back to confirm it, and removes it when the host is patched, the
mitigation expires, or someone removes it. Guide:
https://docs.limacharlie.io/5-integrations/extensions/limacharlie/mitigations/

Records live in the 'mitigation' hive ('mitigation record ...', or install
them from the catalog with 'mitigation catalog-install'). The extension's
settings (mode, scope, rollout, monitor, auto_propose, ai) are the
'ext-mitigation' record of the 'extension_config' hive
('limacharlie extension config-get/config-set --name ext-mitigation').

  status            Proposals, per-host states, unusable records, unreachable hosts.
  pipeline          The board: proposed, monitoring, canary, rolling out, enforced, held.
  proposals         Every proposal, filtered and paged (hash and digest included).
  catalog           Records LimaCharlie ships (catalog-status: against the org's).
  catalog-install   Install or update a catalog record in the org (as a draft).
  record            The org's records: list, get, set, delete, enable, disable,
                    tag, activate, deactivate.
  exposure          Hosts exposed to a CVE or a mitigation's CVEs.
  exposure-summary  Known-exploited CVEs, what covers them, hosts not covered.
  audit             Ask hosts what applying would change (changes nothing).
  propose           Propose for named hosts or every exposed host (--dry-run first).
  approve / reject  Decide a proposal, by its exact hash and digest.
  test-monitor      Check monitoring hosts report what they would block.
  promote           Move monitoring hosts to enforce.
  remove            Take a mitigation off named hosts or every host.
  authoring-kit     The record language; 'validate' checks a record.
  request-precheck  Ask the org's AI agent to check a proposal again.
  request-draft     Ask the org's AI agent to draft a record for a CVE.
  tick              Run the engine's periodic passes now.

Every action runs with your own credential (ext.request, ext.conf.get and the
mitigation.* permission it needs; see the reference). Commands that change
hosts (approve, promote, remove) and broad proposals require --confirm; every
command that acts on hosts needs an explicit target.

Lifecycle:
  limacharlie extension subscribe --name ext-mitigation
  limacharlie mitigation exposure-summary --filter covered
  limacharlie mitigation catalog-status
  limacharlie mitigation catalog-install --id <id>
  limacharlie mitigation record activate --key <id>
  limacharlie mitigation audit --id <id> --sid <sid>
  limacharlie mitigation propose --id <id> --sid <sid> --enforcement monitor --dry-run
  limacharlie mitigation propose --id <id> --sid <sid> --enforcement monitor
  limacharlie mitigation proposals --id <id> --state awaiting_approval
  limacharlie mitigation approve --proposal-id <p> --hash <h> --digest <d> --confirm
  limacharlie mitigation test-monitor --id <id> --sid <sid>
  limacharlie mitigation promote --proposal-id <p> --hash <h> --sid <sid> --confirm
  limacharlie mitigation remove --id <id> --sid <sid> --confirm
""")

register_explain("mitigation.status", """\
With no flag: the org-wide view (the newest 50 proposals, per-host counts,
unusable records, unreachable hosts, and the exfil and config blocks). Use
'mitigation proposals' to list every proposal.

--proposal-id   One proposal with its waves, its hash and digest (what approve
                and reject need) and its holds (what promote --expect-holds-file
                compares); host filters then apply to that proposal's hosts.
--audit-id      One audit's results (no exfil or config block).
--id            Hosts of one mitigation; with --bucket held|failed exactly the
                hosts the Pipeline counts there; with --auto-excluded the hosts
                automatic proposals will not propose again.
--state / --state-in / --monitor / --hostname-prefix / --order filter hosts.

Needs mitigation.get.
""")

register_explain("mitigation.pipeline", """\
The org's mitigations as a board. Without --stage: the cards per column, a
revision per column, the cards that need a person and the org's exposure line.
With --stage: that column's cards, paged with --cursor. With --id: that
mitigation's card alone (not with the other flags). --filter kev keeps actively
exploited CVEs; needs_you keeps cards with a next step for a person.

Needs mitigation.get.
""")

register_explain("mitigation.proposals", """\
The org's proposals, newest first. Pass each page's cursor back with --cursor
until none is returned; a cursor works only with the filters it was issued for.
Each proposal carries its id, hash and digest: approve and reject need all three.

Needs mitigation.get.
""")

register_explain("mitigation.catalog", """\
The mitigation records LimaCharlie ships, with their hashes. Install one as a
draft with your own permissions ('mitigation catalog-install --id <id>', which
tags it lc:catalog-sha256:<first 32 hex of its hash>), review it, then
activate it ('mitigation record activate --key <id>').

Needs mitigation.get.
""")

register_explain("mitigation.catalog-status", """\
Catalog records against the org's: new, update_available, current, edited.

Needs mitigation.get.
""")

register_explain("mitigation.exposure", """\
Hosts exposed to a CVE (--cve) or to a mitigation's CVEs (--id), from the
vulnerability extension, with, per mitigation covering the CVE, whether the
engine would act and why not. Paged with --cursor.

Needs mitigation.get.
""")

register_explain("mitigation.exposure-summary", """\
Every known-exploited CVE the org's hosts have, the mitigations available (the
org's records, then catalog records not installed), hosts per state and hosts
not covered; ranked by hosts not covered. totals are the org's whatever the
filter. Paged with --cursor (same filters).

Needs mitigation.get.
""")

register_explain("mitigation.audit", """\
Ask up to 50 named hosts what applying an active mitigation would change. The
sensor runs it in audit mode: nothing changes on the host. The answer lists
results by status with an audit_id ('mitigation status --audit-id <id>').
--enforcement monitor predicts a monitor apply.

Needs mitigation.set, mitigation.get and sensor.get.
""")

register_explain("mitigation.propose", """\
Create a proposal for an active mitigation. Nothing is applied until it is
approved, except in the org's 'auto' mode, where the engine approves a proposal
at or below max_auto_breakage by itself.

Choose the hosts explicitly:
  --sid <sid> (repeatable)  exactly these hosts;
  --all-exposed             every eligible exposed host (requires --confirm);
  --auto-excluded           the hosts automatic proposals will not propose
                            again (requires --confirm; not with --replaces);
  --in-scope                every host the extension's 'scope' selects, with no
                            exposure check (requires --confirm; not with
                            --replaces). Only in an org not subscribed to
                            ext-vulnerability-reporting, where --all-exposed
                            is refused (vuln_not_subscribed).

--dry-run creates nothing: it answers how many hosts the proposal would hold,
its canaries, every host left out and why, and the state it would start in.
It needs no --confirm. Run it first.

--enforcement monitor: the hosts report what it would block and nothing is
blocked until a promotion; --monitor-for sets the window. --replaces <proposal>
supersedes a proposal of the same mitigation waiting for approval
(--exclude-sid leaves some of its hosts out).

Needs mitigation.set, mitigation.get and sensor.get (and sensor.list with
--in-scope).
""")

register_explain("mitigation.approve", """\
Approve a proposal: the hosts are tasked, canaries first. The approval names
exactly what it approves: --hash (the mitigation hash) and --digest (the
proposal's digest) must be the proposal's, from 'mitigation proposals' or
'mitigation status --proposal-id <id>'; the extension refuses any other.
--enforcement monitor approves an enforce proposal as a monitor rollout (nothing
is blocked until a promotion). Requires --confirm.

Needs mitigation.approve and mitigation.get (and sensor.get in an org whose
sensors carry acl: tags).
""")

register_explain("mitigation.reject", """\
Reject a proposal by its exact --hash and --digest: nothing of it is applied.

Needs mitigation.approve.
""")

register_explain("mitigation.test-monitor", """\
Each named monitoring host (1 to 20) runs the monitor's harmless probe, sent
with your credential, and reports it as a test, never as a would-block. The
result shows on the host row as last_test ('mitigation status --id <id>').

Needs mitigation.get and sensor.task.
""")

register_explain("mitigation.promote", """\
Promote hosts of a monitor proposal to enforce. --hash must be the proposal's.
Choose the hosts explicitly:
  --sid <sid> (repeatable)  exactly these monitoring hosts, at once, without
                            the canary gate (at most 500);
  --include clean           every host whose window completed clean, through
                            the canary gate (canaries first, the rest after
                            rollout.wait);
  --include all             every monitoring host, would-blocks and incomplete
                            windows included, through the canary gate.

""" + _HOLDS_HELP + """

Requires --confirm. Needs mitigation.approve and mitigation.get.
""")

register_explain("mitigation.remove", """\
Remove a mitigation from --sid hosts (repeatable) or --all hosts. Hosts nothing
was sent to are removed at once; the others are tasked to remove it and confirm.
--accept-unconfirmed also ends the wait of hosts whose removal is pending a
reboot: they show removed, unconfirmed. A manual removal keeps automatic
proposals from proposing that host again for the record's current version;
propose it by hand to cover it again. Requires --confirm.

Needs mitigation.set.
""")

register_explain("mitigation.authoring-kit", """\
The record language: action types per platform, their arguments, limits,
problem codes, catalog examples and how to choose a narrow mitigation.

Needs mitigation.get.
""")

register_explain("mitigation.validate", """\
Check a record without writing it (--input-file or stdin, YAML or JSON: the
record's data as the 'mitigation' hive stores it). Answers ok, its hash, every
problem, the narrowness warnings and the sensor request it becomes.

Needs mitigation.get.
""")

register_explain("mitigation.request-precheck", """\
Ask the org's AI agent to check a proposal waiting for approval (again). Needs
ai.agent and ai.precheck.enabled in the extension config; counts against
ai.precheck.daily_prechecks.

Needs mitigation.set.
""")

register_explain("mitigation.request-draft", """\
Ask the org's drafting agent to draft a record for a known-exploited CVE no
record lists, now. Needs ai.agent and ai.drafting.enabled; counts against
ai.daily_drafts (rate_limited when used up).

Needs mitigation.set.
""")

register_explain("mitigation.tick", """\
Run the org's periodic engine passes now (rollout waves, expiry, re-read,
removals): exactly what the scheduled tick runs. At most once a minute per org
(rate_limited otherwise); busy when the scheduled tick is running.

Needs mitigation.set, mitigation.get and sensor.get.
""")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

@group.command("status")
@click.option("--proposal-id", default=None, help="One proposal, with its waves, hash, digest and holds.")
@click.option("--audit-id", default=None, help="One audit's results.")
@click.option("--id", "mitigation_id", default=None, help="Hosts of one mitigation.")
@click.option("--state", default=None, help="Hosts in one state.")
@click.option("--state-in", "states", multiple=True, help="Hosts in any of these states (repeatable).")
@click.option("--monitor", default=None,
              help="With --state monitoring: in_window, clean, would_block, incomplete, promoting or promotion_refused.")
@click.option("--hostname-prefix", default=None, help="Hosts whose name starts with this.")
@click.option("--order", type=click.Choice(["updated"]), default=None, help="updated: newest change first.")
@click.option("--bucket", type=click.Choice(STATUS_BUCKETS), default=None,
              help="With --id: the Pipeline's held or failed hosts.")
@click.option("--auto-excluded", is_flag=True, default=False,
              help="With --id: hosts automatic proposals will not propose again.")
@_page_options(500)
@pass_context
def status(ctx, proposal_id, audit_id, mitigation_id, state, states, monitor, hostname_prefix,
           order, bucket, auto_excluded, cursor, limit) -> None:
    """Proposals, per-host states, unusable records and unreachable hosts."""
    _out(ctx, None, _get_mit(ctx).status(
        proposal_id=proposal_id, audit_id=audit_id, mitigation_id=mitigation_id, state=state,
        states=list(states), monitor=monitor, hostname_prefix=hostname_prefix, order=order,
        bucket=bucket, auto_excluded=auto_excluded, cursor=cursor, limit=limit,
    ))


@group.command("pipeline")
@click.option("--stage", type=click.Choice(PIPELINE_STAGES), default=None, help="One column's cards, paged.")
@click.option("--filter", "filter_", type=click.Choice(PIPELINE_FILTERS), default=None,
              help="kev or needs_you.")
@click.option("--id", "mitigation_id", default=None, help="One mitigation's card (not with the other flags).")
@_page_options(100)
@pass_context
def pipeline(ctx, stage, filter_, mitigation_id, cursor, limit) -> None:
    """The org's mitigations as a board."""
    if mitigation_id and (stage or filter_ or cursor or limit):
        raise click.UsageError("--id is not used with --stage, --filter, --cursor or --limit.")
    _out(ctx, "cards", _get_mit(ctx).pipeline(
        stage=stage, filter=filter_, mitigation_id=mitigation_id, cursor=cursor, limit=limit,
    ))


@group.command("proposals")
@click.option("--id", "mitigation_id", default=None, help="Only proposals of this mitigation id.")
@click.option("--state", type=click.Choice(PROPOSAL_STATES), default=None, help="Only proposals in this state.")
@click.option("--auto-batch-id", default=None, help="Only this automatic batch (not with --id or --state).")
@_page_options(200)
@pass_context
def proposals(ctx, mitigation_id, state, auto_batch_id, cursor, limit) -> None:
    """The org's proposals, newest first (with hash and digest)."""
    _out(ctx, "proposals", _get_mit(ctx).proposals(
        mitigation_id=mitigation_id, state=state, auto_batch_id=auto_batch_id, cursor=cursor, limit=limit,
    ))


@group.command("catalog")
@pass_context
def catalog(ctx) -> None:
    """The mitigation records LimaCharlie ships."""
    _out(ctx, None, _get_mit(ctx).catalog())


@group.command("catalog-status")
@pass_context
def catalog_status(ctx) -> None:
    """Catalog records against the org's: new, update_available, current, edited."""
    _out(ctx, "", _get_mit(ctx).catalog_status())


@group.command("catalog-install")
@click.option("--id", "record_ids", multiple=True, required=True,
              help="A catalog record id (repeatable).")
@click.option("--replace-edited", is_flag=True, default=False,
              help="Also replace records the org edited since they were installed (discards those edits).")
@pass_context
def catalog_install(ctx, record_ids, replace_edited) -> None:
    """Install or update catalog records in the org's 'mitigation' hive.

    \b
    Examples:
      limacharlie mitigation catalog-install --id <id>
      limacharlie mitigation catalog-install --id <id> --replace-edited
    """
    mit = _get_mit(ctx)
    # Read once for every id; each update still re-checks its own state after reading the record.
    catalog = mit.catalog()
    states = mit.catalog_status()
    results: list[dict] = []
    failed = False
    for rid in record_ids:
        # One id refused never hides what the ids before it already wrote.
        try:
            results.append(mit.install_catalog_record(
                rid, replace_edited=replace_edited, catalog=catalog, catalog_states=states,
            ))
        except LimaCharlieError as exc:
            failed = True
            results.append({"id": rid, "outcome": "refused", "error": str(exc)})
    _out(ctx, "", results)
    if failed:
        ctx.exit(1)


@group.command("exposure")
@click.option("--cve", default=None, help="A CVE id.")
@click.option("--id", "mitigation_id", default=None, help="A mitigation id (its CVEs).")
@_page_options(500)
@pass_context
def exposure(ctx, cve, mitigation_id, cursor, limit) -> None:
    """Hosts exposed to a CVE or a mitigation's CVEs, with the engine's state."""
    if bool(cve) == bool(mitigation_id):
        raise click.UsageError("Give exactly one of --cve or --id.")
    _out(ctx, "hosts", _get_mit(ctx).exposure(cve=cve, mitigation_id=mitigation_id, cursor=cursor, limit=limit))


@group.command("exposure-summary")
@click.option("--filter", "filter_", type=click.Choice(EXPOSURE_FILTERS), default=None,
              help="all (default), covered or uncovered.")
@click.option("--cve-prefix", default=None, help="Only CVEs whose id starts with this.")
@click.option("--platform", type=click.Choice(PLATFORMS), default=None, help="Only CVEs with hosts on this platform.")
@click.option("--cve", "cves", multiple=True, help="Only these CVEs (repeatable, at most 200).")
@click.option("--ai-state", "ai_states", multiple=True, help="Only CVEs in these AI states (repeatable).")
@_page_options(200)
@pass_context
def exposure_summary(ctx, filter_, cve_prefix, platform, cves, ai_states, cursor, limit) -> None:
    """Known-exploited CVEs, what covers each, hosts not covered."""
    _out(ctx, "cves", _get_mit(ctx).exposure_summary(
        filter=filter_, cve_prefix=cve_prefix, platform=platform, cves=list(cves),
        ai_states=list(ai_states), cursor=cursor, limit=limit,
    ))


@group.command("authoring-kit")
@click.option("--platform", type=click.Choice(PLATFORMS), default=None, help="Only this platform's action types.")
@pass_context
def authoring_kit(ctx, platform) -> None:
    """The record language: action types, arguments, limits and examples."""
    _out(ctx, None, _get_mit(ctx).authoring_kit(platform=platform))


@group.command("validate")
@click.option("--input-file", type=click.Path(exists=True), default=None,
              help="The record's data (YAML or JSON); stdin when absent.")
@click.option("--id", "mitigation_id", default=None, help="The record key; empty checks only the data.")
@pass_context
def validate(ctx, input_file, mitigation_id) -> None:
    """Check a record without writing it."""
    record = load_file(input_file, "--input-file") if input_file else load_stdin()
    if not isinstance(record, dict):
        raise click.UsageError("Provide the record's data (a mapping) via --input-file or stdin.")
    _out(ctx, None, _get_mit(ctx).validate(record, mitigation_id=mitigation_id))


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------

@group.command("audit")
@click.option("--id", "mitigation_id", required=True, help=_ID_HELP)
@click.option("--sid", "sids", multiple=True, required=True, help="A host to ask (repeatable, at most 50).")
@click.option("--enforcement", type=click.Choice(ENFORCEMENTS), default=None,
              help="monitor: predict a monitor apply.")
@pass_context
def audit(ctx, mitigation_id, sids, enforcement) -> None:
    """Ask hosts what applying a mitigation would change (changes nothing)."""
    if len(sids) > 50:
        raise click.UsageError("At most 50 --sid.")
    _out(ctx, None, _get_mit(ctx).audit(mitigation_id, list(sids), enforcement=enforcement))


@group.command("propose")
@click.option("--id", "mitigation_id", required=True, help=_ID_HELP)
@click.option("--sid", "sids", multiple=True, help="A host to propose (repeatable).")
@click.option("--all-exposed", is_flag=True, default=False,
              help="Every eligible exposed host (requires --confirm unless --dry-run).")
@click.option("--auto-excluded", is_flag=True, default=False,
              help="The hosts automatic proposals will not propose again (requires --confirm unless --dry-run).")
@click.option("--in-scope", is_flag=True, default=False,
              help="Every host the extension's scope selects, with no exposure check (requires --confirm unless --dry-run). "
                   "Only in an org not subscribed to ext-vulnerability-reporting.")
@click.option("--canary", "canaries", multiple=True,
              help="A canary host (repeatable); none: rollout.canary_tag, else a 5% sample.")
@click.option("--enforcement", type=click.Choice(ENFORCEMENTS), default=None,
              help="monitor or enforce; default: the record's.")
@click.option("--monitor-for", default=None, help="Monitor window: <n>m, <n>h or <n>d (10m to 30d).")
@click.option("--replaces", default=None, help="A proposal of this mitigation waiting for approval to supersede.")
@click.option("--exclude-sid", "exclude_sids", multiple=True,
              help="With --replaces: a host of the replaced proposal to leave out (repeatable).")
@click.option("--note", default=None, help="Why.")
@click.option("--dry-run", is_flag=True, default=False, help="Create nothing: show what the proposal would hold.")
@click.option("--confirm", is_flag=True, default=False, help="Confirm a proposal for every exposed, auto-excluded or in-scope host.")
@pass_context
def propose(ctx, mitigation_id, sids, all_exposed, auto_excluded, in_scope, canaries, enforcement, monitor_for,
            replaces, exclude_sids, note, dry_run, confirm) -> None:
    """Propose a mitigation for hosts (nothing applies until approved)."""
    targets = sum(1 for t in (bool(sids), all_exposed, auto_excluded, in_scope) if t)
    if targets != 1:
        raise click.UsageError("Choose the hosts: exactly one of --sid, --all-exposed, --auto-excluded or --in-scope.")
    if auto_excluded and replaces:
        raise click.UsageError("--auto-excluded is not used with --replaces.")
    if in_scope and replaces:
        raise click.UsageError("--in-scope is not used with --replaces.")
    if exclude_sids and not replaces:
        raise click.UsageError("--exclude-sid needs --replaces.")
    if (all_exposed or auto_excluded or in_scope) and not dry_run:
        _require_confirm(confirm, "This proposes the mitigation for every eligible host it selects "
                                  "(run it with --dry-run first to see them).")
    _out(ctx, None, _get_mit(ctx).propose(
        mitigation_id, sids=list(sids), canaries=list(canaries), note=note, enforcement=enforcement,
        monitor_for=monitor_for, replaces=replaces, exclude_sids=list(exclude_sids),
        auto_excluded=auto_excluded, in_scope=in_scope, dry_run=dry_run,
    ))


def _decision_options(fn):
    fn = click.option("--note", default=None, help="Why (kept as the decision note).")(fn)
    fn = click.option("--digest", required=True, help="The proposal's digest (mitigation proposals / status).")(fn)
    fn = click.option("--hash", "hash_", required=True, help="The mitigation hash the proposal names.")(fn)
    fn = click.option("--proposal-id", required=True, help="The proposal.")(fn)
    return fn


@group.command("approve")
@_decision_options
@click.option("--enforcement", type=click.Choice(ENFORCEMENTS), default=None,
              help="monitor: approve an enforce proposal as a monitor rollout. Default: as proposed.")
@click.option("--confirm", is_flag=True, default=False, help="Confirm the approval (required).")
@pass_context
def approve(ctx, proposal_id, hash_, digest, note, enforcement, confirm) -> None:
    """Approve a proposal by its exact hash and digest."""
    _require_confirm(confirm, "Approving tasks the proposal's hosts (canaries first).")
    _out(ctx, None, _get_mit(ctx).approve(proposal_id, hash_, digest, note=note, enforcement=enforcement))


@group.command("reject")
@_decision_options
@pass_context
def reject(ctx, proposal_id, hash_, digest, note) -> None:
    """Reject a proposal by its exact hash and digest (nothing is applied)."""
    _out(ctx, None, _get_mit(ctx).reject(proposal_id, hash_, digest, note=note))


@group.command("test-monitor")
@click.option("--id", "mitigation_id", required=True, help="The mitigation id the hosts monitor.")
@click.option("--sid", "sids", multiple=True, required=True, help="A monitoring host to test (repeatable, 1 to 20).")
@pass_context
def test_monitor(ctx, mitigation_id, sids) -> None:
    """Check that monitoring hosts report what they would block."""
    if len(sids) > 20:
        raise click.UsageError("At most 20 --sid.")
    _out(ctx, None, _get_mit(ctx).test_monitor(mitigation_id, list(sids)))


@group.command("promote")
@click.option("--proposal-id", required=True, help="The monitor proposal.")
@click.option("--hash", "hash_", required=True, help="The mitigation hash the proposal names.")
@click.option("--sid", "sids", multiple=True,
              help="Exactly this monitoring host, without the canary gate (repeatable, at most 500).")
@click.option("--include", type=click.Choice(PROMOTE_INCLUDES), default=None,
              help="clean or all monitoring hosts, through the canary gate.")
@click.option("--expect-holds-file", type=click.Path(exists=True), default=None,
              help="The proposal's holds as status lists them (YAML or JSON list); refused if they changed.")
@click.option("--expect-no-holds", is_flag=True, default=False,
              help="Confirm the proposal has no hold; refused if it has one.")
@click.option("--note", default=None, help="Why.")
@click.option("--confirm", is_flag=True, default=False, help="Confirm the promotion to enforce (required).")
@pass_context
def promote(ctx, proposal_id, hash_, sids, include, expect_holds_file, expect_no_holds, note, confirm) -> None:
    """Promote hosts of a monitor proposal to enforce."""
    if bool(sids) == bool(include):
        raise click.UsageError("Choose the hosts: exactly one of --sid or --include.")
    if len(sids) > 500:
        raise click.UsageError("At most 500 --sid.")
    if expect_holds_file and expect_no_holds:
        raise click.UsageError("--expect-holds-file and --expect-no-holds are mutually exclusive.")
    expect_holds = None
    if expect_no_holds:
        expect_holds = []
    elif expect_holds_file:
        expect_holds = load_file(expect_holds_file, "--expect-holds-file")
        if not isinstance(expect_holds, list) or not all(isinstance(h, dict) for h in expect_holds):
            raise click.BadParameter("must hold a list of holds", param_hint="--expect-holds-file")
    _require_confirm(confirm, "Promoting makes the mitigation enforce (block) on the selected hosts.")
    _out(ctx, None, _get_mit(ctx).promote(
        proposal_id, hash_, include=include, sids=list(sids), note=note, expect_holds=expect_holds,
    ))


@group.command("remove")
@click.option("--id", "mitigation_id", required=True, help=_ID_HELP)
@click.option("--sid", "sids", multiple=True, help="A host to remove it from (repeatable).")
@click.option("--all", "all_hosts", is_flag=True, default=False, help="Every host holding it.")
@click.option("--accept-unconfirmed", is_flag=True, default=False,
              help="Also end the wait of hosts whose removal is pending a reboot.")
@click.option("--confirm", is_flag=True, default=False, help="Confirm the removal (required).")
@pass_context
def remove(ctx, mitigation_id, sids, all_hosts, accept_unconfirmed, confirm) -> None:
    """Remove a mitigation from hosts."""
    if bool(sids) == all_hosts:
        raise click.UsageError("Choose the hosts: exactly one of --sid or --all.")
    _require_confirm(confirm, "Removing takes the mitigation off "
                              + ("every host holding it." if all_hosts else "the named hosts."))
    _out(ctx, None, _get_mit(ctx).remove(
        mitigation_id, sids=list(sids), all_hosts=all_hosts, accept_unconfirmed=accept_unconfirmed,
    ))


@group.command("request-precheck")
@click.option("--proposal-id", required=True, help="A proposal waiting for approval.")
@pass_context
def request_precheck(ctx, proposal_id) -> None:
    """Ask the org's AI agent to check a proposal (again)."""
    _out(ctx, None, _get_mit(ctx).request_precheck(proposal_id))


@group.command("request-draft")
@click.option("--cve", required=True, help="A known-exploited CVE no record lists.")
@pass_context
def request_draft(ctx, cve) -> None:
    """Ask the org's AI agent to draft a record for a CVE now."""
    _out(ctx, None, _get_mit(ctx).request_draft(cve))


@group.command("tick")
@pass_context
def tick(ctx) -> None:
    """Run the org's periodic engine passes now."""
    _out(ctx, None, _get_mit(ctx).tick())


# ---------------------------------------------------------------------------
# record (the 'mitigation' hive)
# ---------------------------------------------------------------------------

record_group = make_hive_group(
    "record", "mitigation", "mitigation record", "mitigation records",
    explain_prefix="mitigation.record",
)
group.add_command(record_group)


def _record_status_command(name: str, status: str, summary: str):
    @record_group.command(name)
    @click.option("--key", required=True, help="The mitigation id (the record key).")
    @pass_context
    def cmd(ctx, key) -> None:
        result = _get_mit(ctx).set_record_status(key, status)
        _out(ctx, None, result)
        if result.get("outcome") == "disabled":
            # Asked to activate, nothing was written.
            ctx.exit(1)

    cmd.__doc__ = summary
    cmd.help = summary
    return cmd


_record_status_command(
    "activate", "active",
    "Make a draft record active (the engine may then propose it). Only the status changes.",
)
_record_status_command(
    "deactivate", "draft",
    "Put an active record back to draft (the engine removes it from every host).",
)

register_explain("mitigation.catalog-install", """\
Install or update catalog records in the org's 'mitigation' hive with your own
credential, the way the console does. Each --id is handled by its catalog state
('mitigation catalog-status'):

  new               Created as a draft, create-only, tagged with the catalog
                    tag. A record that appeared meanwhile is left alone (exists).
  update_available  Replaced by the catalog version, conditional on the record
                    as read, keeping its status (an active record stays active:
                    the new version moves no host until it is proposed and
                    approved) and its metadata, with the catalog tag updated.
  edited            The org changed the record. Refused unless --replace-edited,
                    which replaces it like an update (the edits are lost).
  current           Nothing to do.

A record whose catalog state changed between the read and the write is not
written (changed). Prints one result per id: id, state, outcome (installed,
updated, current, exists or changed). An id that is refused (edited without
--replace-edited, not in the catalog, or a write the hive refused) gets
outcome refused and its error; the other ids are still handled, and the
command exits 1.

Needs mitigation.get, and mitigation.draft (a draft record) or mitigation.set
and sensor.task (replacing an active record).

Examples:
  limacharlie mitigation catalog-install --id <id>
  limacharlie mitigation catalog-install --id <id> --replace-edited
""")

register_explain("mitigation.record", """\
The org's mitigation records: the 'mitigation' hive, one record per mitigation,
the record key being the mitigation id. The record language (action types per
platform, their arguments and limits) is in 'mitigation authoring-kit'; check a
record without writing it with 'mitigation validate'. A record is a draft or
active (data.status): only an active record is proposed and applied.

  list, get, set, delete, enable, disable, tag   The usual hive commands.
  activate / deactivate                          Change only the status.

Permissions: reading needs mitigation.get. Writing, deleting and changing
metadata need mitigation.set and sensor.task; mitigation.draft is enough for a
draft record, and mitigation.activate to make a draft active with nothing else
changed. Deleting or deactivating an active record makes the engine remove it
from every host.

Examples:
  limacharlie mitigation record list
  limacharlie mitigation record get --key <id>
  limacharlie mitigation record set --key <id> --input-file record.yaml
  limacharlie mitigation record activate --key <id>
""")

register_explain("mitigation.record.set", """\
Create or update a mitigation record (hive 'mitigation'). The record key (--key)
is the mitigation id. The data is the record in the mitigation language: see
'mitigation authoring-kit' for its fields and 'mitigation validate' to check a
record first. Write new records with status: draft; 'mitigation record
activate' makes one active.

The hive validates the record and refuses an invalid one with the reason.
A new record sent with no metadata is enabled. Passing --tag or --comment without --enabled keeps an existing record's enabled
state; a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Example:
  limacharlie mitigation record set --key <id> --input-file record.yaml
""")

register_explain("mitigation.record.activate", """\
Make a draft mitigation record active: the record is read and written back
with only data.status changed, conditional on the etag read, so a change made
meanwhile is refused instead of lost. An active record is proposed under the
org's mode (auto-propose, or 'mitigation propose'); nothing reaches a host
before a proposal is approved. A disabled record is not activated (as in the
console): nothing is written, the outcome is disabled and the command exits
1; enable it first ('mitigation record enable'). Needs mitigation.activate,
or mitigation.set and sensor.task.

Example:
  limacharlie mitigation record activate --key <id>
""")

register_explain("mitigation.record.deactivate", """\
Put an active mitigation record back to draft, changing only data.status
(conditional on the etag read). The engine then removes the mitigation from
every host. Needs mitigation.set and sensor.task.

Example:
  limacharlie mitigation record deactivate --key <id>
""")
