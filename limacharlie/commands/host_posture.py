"""Host Posture commands for LimaCharlie CLI v2.

Wraps the ``ext-host-posture`` extension and its ``host_posture_rule`` hive:

* ``rules`` -- the hive, one record per rule (record name = rule id).
* ``install-defaults`` -- write LimaCharlie's default pack into the hive.
* ``scan`` / ``sweep`` -- check one sensor now, or sweep the fleet now.
* ``results`` -- the per-host results the extension keeps.

Rules are validated by the server when saved, so the CLI does no client-side
validation of a rule.
"""

from __future__ import annotations

import click

from ..cli import pass_context
from ..client import Client
from ..discovery import register_explain
from ..sdk.host_posture import (
    HostPosture, SEVERITIES, STANDARD_FRAMEWORKS, STANDARD_HOST_STATUSES, STANDARD_STATUSES, STATUSES,
)
from ..sdk.organization import Organization
from ._hive_shortcut import PAGING_HELP, make_hive_group
from ._output_helpers import command_output

group = click.Group(
    "host-posture",
    help="Host Posture: misconfiguration checks on Windows, macOS and Linux hosts.",
)

rules_group = make_hive_group(
    "rules", "host_posture_rule", "Host Posture rule",
    "Host Posture rules", explain_prefix="host-posture.rules",
)
group.add_command(rules_group)


@click.group("results")
def results_group() -> None:
    """Per-host results: summary, hosts, host, rules, rule-hosts, standards, standard."""


group.add_command(results_group)


def _get_hp(ctx: click.Context) -> HostPosture:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return HostPosture(Organization(client))


_PAGE_HELP = (
    "Lists are filtered and paged on the server. --limit is at most 200 (default 50); "
    "pass the next_cursor of a page as --cursor to get the next one."
)


def _page_options(fn):
    fn = click.option("--cursor", default=None, help="next_cursor of the previous page.")(fn)
    fn = click.option("--limit", type=click.IntRange(min=1, max=200), default=None,
                      help="Page size (default 50, at most 200).")(fn)
    return fn


register_explain("host-posture", """\
Host Posture checks Windows, macOS and Linux sensors for misconfigurations.
The checks are rules stored in the organization's 'host_posture_rule' hive,
one record per rule (the record name is the rule id). The extension
('ext-host-posture') ships no rules: install LimaCharlie's default pack with
'install-defaults', then edit, disable or add your own. Every rule is
equally trusted, whoever wrote it.

  rules             The hive: list, get, set, delete, enable, disable, tag.
  install-defaults  Write the default pack into the hive.
  scan              Check one online sensor now.
  sweep             Sweep sensors now (reaches offline sensors later).
  results           Per-host results: summary, hosts, host, rules,
                    rule-hosts, standards (controls), standard (one control).
  status            Extension health: build, pack version, rule counts.

Permissions: host_posture.get reads, host_posture.set writes. Saving,
enabling and disabling a rule ALSO need sensor.task (a rule runs on the
sensors); deleting a rule needs only host_posture.set.

Examples:
  limacharlie host-posture install-defaults
  limacharlie host-posture results summary
  limacharlie host-posture scan --sid <SID>
""")

register_explain("host-posture.rules", """\
Manage Host Posture rules (hive 'host_posture_rule').  One record per rule,
keyed by rule id.  See 'limacharlie host-posture rules set --ai-help' for the
record format.
""")

register_explain("host-posture.rules.list", """\
List the Host Posture rules stored in the organization (the rule documents,
not results; for per-rule pass and fail counts use 'host-posture results rules').
The hive is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("host-posture.rules.get", """\
Get one Host Posture rule by rule id, with its data and metadata.
""")

register_explain("host-posture.rules.set", """\
Create or update a Host Posture rule.  The record key (--key) is the rule id
and must equal rule.id.

The data payload:

  data:
    rule:                          # one lc-posture/v1 signature document
      apiVersion: lc-posture/v1
      kind: Signature
      id: acme.linux.fs.protected-symlinks
      version: 1
      title: ...
      severity: medium             # critical | high | medium | low | info
      platforms: [linux]           # linux | windows | macos
      probes: {...}
      violation: '...'
      remediation: {text: ...}
      tests: [...]                 # optional; when present they must all pass
    scope:                         # optional
      sensor_tags: [prod]          # run only on sensors with one of these tags
      exclude_sensor_tags: [kiosk] # skip sensors with any of these (wins)

No other top-level key is accepted.  Each tag list holds at most 32 tags of
at most 128 bytes, and the rule document is at most 128 KiB.  The server
validates the whole rule, including its tests, and refuses it with the field
path of every problem.

Permissions: host_posture.set AND sensor.task (checked when saving).

The server stores a new record with no metadata according to the hive's
default; pass --enabled to be sure the rule runs.  Passing --tag or --comment
without --enabled keeps an existing record's enabled state; a record that does
not exist yet is created DISABLED (with a warning).

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie host-posture rules set --key acme.linux.fs.protected-symlinks --input-file rule.yaml --enabled
""")

register_explain("host-posture.rules.delete", """\
Delete a Host Posture rule by rule id.  Requires --confirm.  Needs
host_posture.set (not sensor.task).  The findings it raised close as retired;
in Cloud Security the rule's finding closes as 'rule removed'.
""")

register_explain("host-posture.rules.enable", """\
Enable a rule.  Needs host_posture.set AND sensor.task.
""")

register_explain("host-posture.rules.disable", """\
Disable a rule so it stops running on sensors.  Needs host_posture.set AND
sensor.task.  In Cloud Security the rule's finding closes as 'rule removed',
never as resolved.
""")

register_explain("host-posture.install-defaults", """\
Write LimaCharlie's default pack of rules into this org's 'host_posture_rule'
hive, with YOUR permissions (host_posture.set and sensor.task).  After that a
default rule is an ordinary record you can edit, disable or delete.

The extension decides what each pack rule needs ('pack_status'); this command
computes nothing itself.  Per rule:
  new               Created, enabled (--disabled creates them disabled), with
                    the tags lc:default-pack and lc:pack-sha256:<digest>
                    (the digest exactly as the extension returned it).
                    Creation is conditional, so a record that appears in the
                    meantime is not replaced.
  current           Your record is the pack's, unedited, same version.  Skipped.
  update_available  Unedited, and the pack has a newer version.  Replaced only
                    with --update (or --force).  The write is conditional on
                    the etag that was read, after the state is checked again.  Enabled state, expiry, other tags,
                    ui_actions and your own comment are kept.
  edited            Your record differs from what the pack installed, or has
                    no digest tag (checked first).  Skipped unless --force.
  org_newer         Unedited, but its version is higher than the pack's.
                    Skipped unless --force.

If a write finds the record changed meanwhile (a new rule that appeared, an
update that lost the etag race), nothing is retried: the rule is skipped, and
'pack_status' is read again so the entry reports state_now.

--force implies --update.  --id (repeatable) installs only those rules.
--dry-run reports what would happen and writes nothing.

Result: pack_version, created, updated, skipped (each with a reason) and
failed.  Exits 1 when something failed.

Examples:
  limacharlie host-posture install-defaults
  limacharlie host-posture install-defaults --dry-run
  limacharlie host-posture install-defaults --update
  limacharlie host-posture install-defaults --id lc.windows.network.smb1-server --disabled
""")

register_explain("host-posture.scan", """\
Scan one ONLINE sensor now with every enabled rule that applies to it.
Returns {job_id, sid, platform, tasks_issued}.  Results appear as the sensor
replies ('host-posture results host --sid ...').  To reach sensors that may
be offline use 'sweep'.
""")

register_explain("host-posture.sweep", """\
Sweep sensors now with reliable tasking, which also reaches sensors that are
offline now.  Without --tag every supported sensor is swept (subject to the
extension's scope_tags); with --tag only sensors carrying at least one of the
tags.  Returns {job_id, sensors_tasked}.

Examples:
  limacharlie host-posture sweep
  limacharlie host-posture sweep --tag prod --tag web
""")

register_explain("host-posture.status", """\
Extension health: build identity, pack version and rule counts, and any rule
record that failed to parse.
""")

register_explain("host-posture.results", """\
Per-host results kept by the extension.  Statuses: pass, fail, error,
not_applicable, unsupported.  Severities: critical, high, medium, low, info.
""" + _PAGE_HELP)

register_explain("host-posture.results.summary", """\
Org-wide counts: hosts assessed and failing, results by status, failing hosts by
severity, enabled rules, the last sweep and cloud_security
(published | not_subscribed | error).
""")

register_explain("host-posture.results.hosts", """\
List hosts with their failing and error counts and worst severity (server-side
filters).  """ + _PAGE_HELP)

register_explain("host-posture.results.host", """\
Every rule result of one host with its evidence and first and last seen times.
""")

register_explain("host-posture.results.rules", """\
List rules with the number of hosts assessed, failing, in error and not
applicable (server-side filters).  """ + _PAGE_HELP)

register_explain("host-posture.results.rule-hosts", """\
List the hosts that have a given status for one rule.  """ + _PAGE_HELP)

register_explain("host-posture.results.standards", """\
List the standard controls (CIS, DISA STIG, NIST SP 800-53, PCI DSS) that the
org's enabled rules check, with a status and exact host counts per control.
Filtering, sorting and paging are done on the server.

What a control is: rules declare which standard controls they implement
('standards' on the rule document). A control is identified by a key
'<framework>/<benchmark>/<control>', e.g. 'cis/ubuntu-22.04/5.2.6',
'stig/rhel-9/RHEL-09-255045' or 'nist/800-53r5/CM-6'. The benchmark is the
product and version the control id belongs to, because the same id means
different things in different benchmarks (CIS 5.2.1 on Linux is not CIS 5.2.1
on Kubernetes). It is empty ('cis//5.2.1') only when a rule gave a bare id for
a framework with no default benchmark. Frameworks: cis, stig, nist, pcidss. CCE
ids are a cross-reference registry, not a standard, and are never listed here.

How the numbers are computed, per control, over hosts that have a current
result for ANY enabled rule mapped to it (not_applicable and unsupported
results do not make a host assessed):
  host status  fail if the host fails any mapped rule; else error if any
               mapped rule errored; else pass.
  hosts        assessed = distinct hosts with a pass, fail or error result;
               failing, error and passing partition assessed exactly. Hosts are
               counted once, never summed across rules.
  OS-specific benchmarks (e.g. cis/ubuntu-22.04, stig/rhel-9, Windows Server
               2022) count only hosts whose OS matches the benchmark: an Ubuntu
               host is never counted under a RHEL 9 control even when the same
               rule maps to both. The sensor's OS is learned alongside each
               scan; a host whose OS is not known yet is NOT counted under an
               OS-specific benchmark, and the benchmark's 'hosts_os_unknown'
               says how many such hosts run one of its rules ("N hosts not yet
               identified"). Treat the counts as a lower bound while it is
               above 0. Benchmarks that are not OS-specific (NIST, PCI DSS,
               CIS Docker, CIS Kubernetes) count every host running a mapped
               rule.
  status       fail if any host fails; else error if any host errored; else
               pass if any host was assessed; else not_assessed (a rule maps
               to the control but no host has a result yet).
  worst_severity  worst severity among the control's FAILING rules, or among
               all its rules when none fails.
Rows are sorted fail, error, not_assessed, pass, then by failing hosts
(descending), worst severity and key.

Coverage is partial. Only controls that at least one enabled rule maps to
appear; 'pass' means the checks that exist pass, NOT that the host complies
with the whole benchmark. Per benchmark, 'controls_checked' is how many
controls are covered and 'controls_total' is the benchmark's size when
known (null otherwise). Do not report compliance as a percentage of a
benchmark. Titles are given for STIG and NIST; CIS and PCI DSS carry ids and
links only.

Output: {summary, benchmarks, standards, next_cursor, complete}.
  summary     {controls, fail, error, pass, not_assessed} over the whole
              filtered set, before paging.
  benchmarks  one entry per benchmark present: name, version, url, platforms,
              os_specific (true when only hosts running that OS count),
              controls_checked, controls_total, hosts_os_unknown (hosts whose
              OS is not identified yet, so not counted under an OS-specific
              benchmark) and its own status summary.
  as_of       when the counts were read (RFC 3339). Every page of one listing
              reads the counts as of its first page, so they have the same
              as_of and results landing meanwhile neither skip nor repeat a
              control.
  complete    false while hosts are still being re-counted after a change to
              the rules' standards mappings (a rule enabled, disabled or
              edited, a control catalog change, an upgrade): until then a
              control's counts mix hosts counted under the old and the new
              mapping. Re-counting runs with every scan reply and each
              30-minute tick; a small change reaches a large fleet in one or
              two ticks, a full re-count takes hours (days when no sweep
              runs). Re-run the query before reporting the counts as final.
              With --all, complete is true only when every page was complete.
  complete_detail  set when complete is false: what is mixed and how it
              converges.
  standards   the page of controls: key, framework, benchmark, control,
              benchmark_name, title, url, status, worst_severity, hosts
              {assessed, failing, error, passing} and rules (each with its own
              host counts). A row lists at most its first 25 rules, most
              failing first; rules_total is the number of rules mapped to the
              control. When rules_total is above 25, 'results standard <key>'
              lists them all.
Use 'results standard <key>' for the hosts behind one control.

Paging: a page holds --limit controls (default 200, at most 1000); pass the
next_cursor of a page as --cursor. A cursor must be used within 50 minutes,
and the enabled rules must not change after the first page; otherwise the
request fails with "request the first page again". --all follows every page
and prints all controls with the summary, benchmarks and as_of of the first
page; if a cursor expires mid-listing it starts again from the first page
once, then fails if that happens again.

--search matches, case-insensitively, a substring of the control id, its
title, the benchmark name or a mapped rule's id or title.

Examples:
  limacharlie host-posture results standards --status fail
  limacharlie host-posture results standards --framework stig --benchmark rhel-9 --all
  limacharlie host-posture results standards --search ssh
""")

register_explain("host-posture.results.standard", """\
One standard control with its rules and the hosts behind its numbers.
KEY is '<framework>/<benchmark>/<control>' exactly as 'results standards'
prints it in 'key' (e.g. stig/rhel-9/RHEL-09-255045; for a control with no
benchmark the middle part is empty: cis//5.2.1). An unknown key fails with
'control not found'.

Output: {control, hosts, next_cursor}.
  control  the control row as in 'results standards' (status, worst_severity,
           exact host counts, rules with their host counts), with 'description'
           and 'remediation' added on each rule.
  hosts    one page of {sid, hostname, platform, os, status, failing_rules,
           error_rules, last_seen}; os is a display string such as
           "Ubuntu 22.04", empty when the host's OS is not known yet. Only
           hosts matching an OS-specific benchmark's OS are listed.
A host's status for the control is fail if it fails any
mapped rule, else error if any rule errored, else pass; failing_rules and
error_rules name the rules responsible.

--host-status chooses which hosts are listed: fail (default), error or pass.
Coverage is partial: this control is only what the mapped rules check, not
the whole benchmark requirement.  Paging: --limit (default 100, at most
500), then pass next_cursor as --cursor.

Examples:
  limacharlie host-posture results standard stig/rhel-9/RHEL-09-255045
  limacharlie host-posture results standard cis/ubuntu-22.04/5.2.6 --host-status pass
""")


@group.command("install-defaults")
@click.option("--id", "ids", multiple=True, help="Install only this rule id of the pack (repeatable).")
@click.option("--update", is_flag=True, default=False,
              help="Also replace unedited rules for which the pack has a newer version.")
@click.option("--force", is_flag=True, default=False,
              help="Also replace edited rules and rules newer than the pack's (implies --update).")
@click.option("--disabled", is_flag=True, default=False, help="Create new rules disabled.")
@click.option("--dry-run", is_flag=True, default=False, help="Report what would happen and write nothing.")
@pass_context
def install_defaults(ctx, ids, update, force, disabled, dry_run) -> None:
    """Write LimaCharlie's default pack into the org's rule hive (never overwrites silently)."""
    result = _get_hp(ctx).install_default_pack(
        list(ids) or None, update=update, force=force, enabled=not disabled, dry_run=dry_run,
    )
    command_output(ctx, result)
    if result["failed"]:
        ctx.exit(1)


@group.command("scan")
@click.option("--sid", required=True, help="Sensor ID to scan (must be online).")
@pass_context
def scan(ctx, sid) -> None:
    """Scan one online sensor now."""
    command_output(ctx, _get_hp(ctx).scan(sid))


@group.command("sweep")
@click.option("--tag", "tags", multiple=True, help="Only sensors with this tag (repeatable, any-of).")
@pass_context
def sweep(ctx, tags) -> None:
    """Sweep sensors now, including offline ones when they return."""
    command_output(ctx, _get_hp(ctx).sweep(list(tags) or None))


@group.command("status")
@pass_context
def status(ctx) -> None:
    """Extension health: build, pack version, rule counts."""
    command_output(ctx, _get_hp(ctx).status())


@results_group.command("summary")
@pass_context
def results_summary(ctx) -> None:
    """Org-wide counts of hosts, results and failing severities."""
    command_output(ctx, _get_hp(ctx).query_summary())


@results_group.command("hosts")
@click.option("--platform", default=None, help="Filter by platform (windows, linux, macos).")
@click.option("--severity", type=click.Choice(SEVERITIES), default=None, help="Filter by worst severity.")
@click.option("--status", "status_", type=click.Choice(STATUSES), default=None, help="Filter by result status.")
@click.option("--search", default=None, help="Search hostnames.")
@_page_options
@pass_context
def results_hosts(ctx, platform, severity, status_, search, cursor, limit) -> None:
    """List hosts with their failing counts."""
    command_output(ctx, _get_hp(ctx).query_hosts(
        platform=platform, severity=severity, status=status_, search=search, cursor=cursor, limit=limit,
    ))


@results_group.command("host")
@click.option("--sid", required=True, help="Sensor ID.")
@pass_context
def results_host(ctx, sid) -> None:
    """Every rule result of one host."""
    command_output(ctx, _get_hp(ctx).query_host(sid))


@results_group.command("rules")
@click.option("--severity", type=click.Choice(SEVERITIES), default=None, help="Filter by severity.")
@click.option("--platform", default=None, help="Filter by platform.")
@click.option("--search", default=None, help="Search rule ids and titles.")
@_page_options
@pass_context
def results_rules(ctx, severity, platform, search, cursor, limit) -> None:
    """List rules with assessed, failing and error host counts."""
    command_output(ctx, _get_hp(ctx).query_rules(
        severity=severity, platform=platform, search=search, cursor=cursor, limit=limit,
    ))


@results_group.command("rule-hosts")
@click.option("--rule-id", required=True, help="Rule id.")
@click.option("--status", "status_", type=click.Choice(["fail", "error", "pass", "not_applicable"]),
              default="fail", show_default=True, help="Result status to list.")
@_page_options
@pass_context
def results_rule_hosts(ctx, rule_id, status_, cursor, limit) -> None:
    """List the hosts with a given status for one rule."""
    command_output(ctx, _get_hp(ctx).query_rule_hosts(rule_id, status_, cursor=cursor, limit=limit))


@results_group.command("standards")
@click.option("--framework", type=click.Choice(STANDARD_FRAMEWORKS), default=None, help="Only this framework.")
@click.option("--benchmark", default=None, help="Only this benchmark (e.g. rhel-9, ubuntu-22.04, kubernetes).")
@click.option("--status", "status_", type=click.Choice(STANDARD_STATUSES), default=None,
              help="Only controls with this status.")
@click.option("--search", default=None,
              help="Substring of a control id, title, benchmark name or mapped rule id or title.")
@click.option("--cursor", default=None, help="next_cursor of the previous page.")
@click.option("--limit", type=click.IntRange(min=1, max=1000), default=None,
              help="Page size (default 200, at most 1000).")
@click.option("--all", "fetch_all", is_flag=True, default=False,
              help="Follow every page and print all controls (--cursor is ignored; --limit is the page size).")
@pass_context
def results_standards(ctx, framework, benchmark, status_, search, cursor, limit, fetch_all) -> None:
    """List standard controls with their status and exact host counts."""
    hp = _get_hp(ctx)
    if fetch_all:
        command_output(ctx, hp.query_all_standards(
            framework=framework, benchmark=benchmark, status=status_, search=search, limit=limit))
        return
    command_output(ctx, hp.query_standards(
        framework=framework, benchmark=benchmark, status=status_, search=search, cursor=cursor, limit=limit))


@results_group.command("standard")
@click.argument("key")
@click.option("--host-status", type=click.Choice(STANDARD_HOST_STATUSES), default=None,
              help="Which hosts to list: fail (default), error or pass.")
@click.option("--cursor", default=None, help="next_cursor of the previous page of hosts.")
@click.option("--limit", type=click.IntRange(min=1, max=500), default=None,
              help="Page size (default 100, at most 500).")
@pass_context
def results_standard(ctx, key, host_status, cursor, limit) -> None:
    """One control (KEY is framework/benchmark/control) with its rules and hosts."""
    command_output(ctx, _get_hp(ctx).query_standard(key, host_status, cursor=cursor, limit=limit))
