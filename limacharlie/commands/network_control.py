"""Network Control commands for LimaCharlie CLI v2.

Wraps the two Network Control hives, which the ``ext-app-control`` extension
reads to build the host firewall policy each sensor enforces:

* ``network_control_policy`` -- one record per policy (targeting, mode, the
  default action per direction, notifications, maximum age, priority).
* ``network_control_rule`` -- one record per allow/deny/monitor rule. The
  record name is the rule id the sensor reports when the rule fires.

Both hives are partitioned per organization and reuse the Application Control
permissions (``app_control.get`` / ``app_control.set``). The server validates
every record, so the CLI does no client-side validation.

Network Control is available in every region and comes with
``ext-app-control``. Sensors enforce it on Windows, macOS and Linux from
endpoint agent 5.6.0 (on Windows, with kernel driver 5.6.0 as well).
"""

from __future__ import annotations

import click

from ._hive_shortcut import PAGING_HELP, make_hive_group
from ..discovery import register_explain

group = click.Group(
    "network-control",
    help="Manage Network Control (host firewall) policies and rules.",
)

policy_group = make_hive_group(
    "policy", "network_control_policy", "Network Control policy",
    "Network Control policies", explain_prefix="network-control.policy",
)
rule_group = make_hive_group(
    "rule", "network_control_rule", "Network Control rule",
    "Network Control rules", explain_prefix="network-control.rule",
)
group.add_command(policy_group)
group.add_command(rule_group)

_REQUIREMENTS = """\
Network Control comes with the 'ext-app-control' extension.  Sensors
enforce it on Windows, macOS and Linux from endpoint agent 5.6.0; on
Windows they also need kernel driver 5.6.0.
"""

register_explain("network-control", """\
Manage Network Control, the host firewall the sensor enforces itself
(Windows, macOS and Linux).  Two kinds of records live in the
organization's hives; the 'ext-app-control' extension joins them and
delivers a signed policy to each sensor:

  policy  WHO gets a posture and how hard it is enforced (hive
          'network_control_policy'): targeting, mode, the default
          action per direction, notifications, maximum age, priority.
  rule    WHAT is allowed, denied or only reported (hive
          'network_control_rule').  The record key is the rule id the
          sensor reports when the rule fires.

Both are per-organization and reuse the Application Control permissions:
reading needs app_control.get and writing needs app_control.set.  The
server validates every record, so an invalid policy or rule is rejected
with the reason.

""" + _REQUIREMENTS + """
Examples:
  limacharlie network-control policy list
  limacharlie network-control policy set --key servers --input-file policy.yaml
  limacharlie network-control rule set --key allow-dns --input-file rule.yaml
""")

register_explain("network-control.policy", """\
Manage Network Control policies (hive 'network_control_policy').  One
record per policy.  See 'limacharlie network-control policy set
--ai-help' for the record format.

""" + _REQUIREMENTS)

register_explain("network-control.rule", """\
Manage Network Control rules (hive 'network_control_rule').  One record
per rule, keyed by rule id.  See 'limacharlie network-control rule set
--ai-help' for the record format.

""" + _REQUIREMENTS)

register_explain("network-control.policy.list", """\
List all Network Control policies stored in the organization.  Each
record is one policy.  The hive is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("network-control.policy.get", """\
Get a specific Network Control policy by key.  Returns the full record
including its data and metadata.
""")

register_explain("network-control.policy.set", """\
Create or update a Network Control policy.  The record key (--key) is
the policy name, at most 128 bytes (it is sent to every sensor the
policy reaches as its label).

The data payload describes one policy:

  data:
    priority: 10                 # integer, lower first
    platforms: [windows, linux]  # list of: windows, macos, linux
    tags: [servers]              # list of tags
    mode: permissive             # off | permissive | permissive_sync | enforcing
    default_inbound: deny        # allow | deny | monitor
    default_outbound: allow      # allow | deny | monitor
    notify_users: false          # boolean
    max_age_sec: 0               # 0, or 7200 to 31536000

Fields:
  priority          Lower is evaluated first (default 0); ties go to the
                    record name.  A sensor gets the FIRST enabled policy
                    whose platforms and tags match it.
  platforms         Any-of; empty means all three platforms.
  tags              The sensor must carry ALL of them (at most 64);
                    empty means any sensor.
  mode              off: nothing is judged.  permissive and
                    permissive_sync: flows are judged and would-denies
                    reported, nothing is blocked.  enforcing: denied
                    flows are blocked.
  default_inbound   What an inbound flow no rule matches gets.  Required.
  default_outbound  What an outbound flow no rule matches gets.  Required:
                    an outbound deny cuts the host off from everything no
                    rule allows, the cloud metadata service included.
                    monitor lets the flow through and reports a would-deny
                    naming the rule id 'default'.
  notify_users      Show each enforced deny to the user as a desktop
                    notification (Windows and macOS; default false).
  max_age_sec       0 never ages.  Otherwise, past this age the sensor
                    demotes the policy to permissive; it asks for a
                    re-sign from half the age.

Only enabled records apply.  A sensor that stops matching any policy keeps
what it last received: set mode: off to stand enforcement down.

""" + _REQUIREMENTS + """
The server validates the record and rejects invalid values with the
reason.  A new record sent with no metadata is enabled.  Passing --tag
or --comment without --enabled keeps an existing record's enabled state;
a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie network-control policy set --key servers --input-file policy.yaml
  limacharlie network-control policy set --key servers --input-file policy.yaml --enabled
""")

register_explain("network-control.policy.delete", """\
Delete a Network Control policy.  Requires --confirm.  Sensors keep the
policy they last received: set mode: off first to stand enforcement down.
""")

register_explain("network-control.rule.list", """\
List all Network Control rules stored in the organization.  Each record
is one rule, keyed by rule id.  The hive is per-org (OID-partitioned).
""" + "\n" + PAGING_HELP)

register_explain("network-control.rule.get", """\
Get a specific Network Control rule by rule id.  Returns the full record
including its data and metadata.
""")

register_explain("network-control.rule.set", """\
Create or update a Network Control rule.  The record key (--key) is the
rule id the sensor reports when the rule fires: at most 64 bytes, never
'default'.  Name it for what it means ('allow-dns', not 'rule1').

Rules are judged in 'order' ascending (ties by rule id) and the FIRST
rule that matches decides: an ordered first-match firewall.  A monitor
rule never changes what passes: it reports a would-deny and judging goes
on to the next rule.

The data payload describes one rule:

  data:
    order: 100                       # required, 0 to 4294967295
    action: allow                    # allow | deny | monitor
    direction: outbound              # inbound | outbound | both
    protocols: [udp, tcp]            # any of tcp, udp, icmp; empty = any
    ports: ["53", "8000-8100", 443]  # "N", "L-H" or N; not with icmp
    remote_nets:                     # inline CIDRs and/or Lookups of CIDRs
      cidrs: [10.0.0.0/8]
      lookups: [corp-networks]
    remote_domains:                  # outbound only; domains and/or Lookups
      domains: [example.com]
      lookups: [allowed-domains]
    apps:                            # application selectors, as App Control
      - kind: signer                 # path | signer | signing_id | signer_root | sha256
        value: "Example Corp"
    users: ["S-1-5-18", "group:admins", "1000"]
    schedule:
      tz: America/New_York
      windows:
        - days: [mon, tue, wed, thu, fri]
          start: "08:00"
          end: "18:00"
    not_before: "2026-01-01T00:00:00Z"
    not_after: "2026-12-31T23:59:59Z"
    policies: [servers]              # policy names; empty = every policy

Every field but order, action and direction is optional, and an absent
one matches anything.  remote_nets and remote_domains are an OR within a
rule.  Outbound rules match the remote port, inbound rules the local
port.  users: a SID, group:<SID>, a uid, group:<gid>, an account name or
group:<name>.  remote_domains needs direction outbound.  A schedule
window takes 1 to 7 days and HH:MM times (24-hour; an end of 24:00 is
the end of the day, an end before the start runs past midnight); an
empty tz means the host's own time zone.  not_before / not_after are RFC
3339 times the sensor enforces even offline.  A Lookup you name must be readable by you: its
contents are copied into the signed policy.

Use --comment for a note and the record expiry for a temporary rule.

""" + _REQUIREMENTS + """
The server validates the record and rejects invalid values with the
reason.  A new record sent with no metadata is enabled.  Passing --tag
or --comment without --enabled keeps an existing record's enabled state;
a record that does not exist yet is created DISABLED (with a warning),
so pass --enabled with them when creating.

Provide data via --input-file (YAML/JSON) or pipe through stdin.

Examples:
  limacharlie network-control rule set --key allow-dns --input-file rule.yaml
  limacharlie network-control rule set --key allow-dns --input-file rule.yaml --comment 'ticket 123' --enabled
""")

register_explain("network-control.rule.delete", """\
Delete a Network Control rule by rule id.  Requires --confirm.
""")
