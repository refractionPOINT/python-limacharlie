"""Cloud Security (CNAPP) commands for LimaCharlie CLI v2.

Commands for the ``/cloudsec`` API surface: the merged, risk-ranked
findings worklist (CSPM misconfigurations + attack paths + CIEM) with
its facet and shared-fix (cause) rollups, the identity access
population, the cloud resource inventory, the Data Security (DSPM)
store list and facets, the pre-aggregated estate topology and
security graph, compliance assessment, the risk overview, CAASM
(third-party asset attack surface), sensor<->cloud-asset resolution,
finding triage, the free-tier standing, and the cloudsec_policy
authoring aids (vocabulary, autocomplete, and the "Simulate" matcher
previews).

Reads usually require ``cloudsec.get`` and writes usually require
``cloudsec.set``. AutoFix and remediation writes require ``cloudsec.respond``;
reading an IaC map receipt requires ``cloudsec.set``. Every command requires the org to be subscribed to
the ``ext-cloud-security`` extension:

  limacharlie extension subscribe --name ext-cloud-security

Provider credentials and the cloudsec policies are hive records —
manage them with the hive commands (``limacharlie hive list
--hive-name cloudsec_provider``, same for ``cloudsec_policy`` and
``cloudsec_query``);
the one provider command here is the pre-save credential preflight
(``cloudsec provider test``).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import zlib
import os
import subprocess
import tempfile
import time
import uuid
from typing import Any

import click

from ..cli import pass_context
from ..client import Client
from ..sdk.organization import Organization
from ..sdk.cloudsec import (
    CloudSec, chain_stage_summary, coverage_summary, runtime_packages, runtime_verdict,
)
from ..sdk.hive import Hive
from ..output import format_output, detect_output_format
from ..discovery import register_explain


# DEFAULT_CODE_SCANNER_IMAGE is the published scanner image `cloudsec code scan` runs.
#
# It is pinned to a TAG rather than floating on `latest`, because a scan's findings depend on
# which engines produced them: a moving tag would silently change what a local scan reports
# between two runs of the same command on the same tree, and the report records the versions
# it used precisely so that question has an answer.
#
# From v0.16.0 the scanner carries no static-analysis rules of its own: a local `sast` pass runs
# only the rule set it is handed, either `--default-rules` (LimaCharlie's shipped default set,
# compiled into the binary) or `--rules-file` (a rule set document). Older scanners reject both
# flags, which is why MIN_RULES_SCANNER_VERSION is named in the error a custom --image/--binary
# gets when it does.
DEFAULT_CODE_SCANNER_IMAGE = "gcr.io/legion-212720/github.com/refractionpoint/lc-code-scanner:v0.24.0"
MIN_RULES_SCANNER_VERSION = "v0.16.0"

# The hive an organization's static-analysis rules live in, one Opengrep rule file per record,
# and the only version of the rule set document the scanner reads.
CODE_RULE_HIVE = "cloudsec_code_rule"
CODE_RULES_WIRE_VERSION = 1
# The scanner refuses a rule set document larger than this.
MAX_CODE_RULES_BYTES = 32 << 20

# The scanner's exit code for a usage or configuration error (nothing ran). An older scanner
# given a flag it does not know exits with it too.
SCANNER_EXIT_USAGE = 2

# Where a LOCAL scan gets its vulnerability data.
#
# The image deliberately ships no defaults for these: inside the hosted sandbox the only
# reachable source is our own mirror, and a default pointing anywhere else would work on a
# developer's machine and then fail inside the sandbox — where the failure reads as "no
# vulnerabilities found". A local scan is the other case, and it is the one these are for:
# the machine has ordinary internet access, and the upstream public databases are what it
# should use. Override with --db-repo / --java-db-repo for an air-gapped or rate-limited
# network, which is exactly when a mirror of your own is worth having.
DEFAULT_TRIVY_DB_REPO = "ghcr.io/aquasecurity/trivy-db:2"
DEFAULT_TRIVY_JAVA_DB_REPO = "ghcr.io/aquasecurity/trivy-java-db:1"

# The scanner passes a local scan can run, and the two it cannot.
#
# `secrets` and `secrets_history` are refused rather than passed through because they cannot
# WORK here and fail confusingly: the scanner keys a credential's identity with a
# deployment-side salt this command does not have, refuses to look without one, and exits
# with a configuration error that reads like a broken install. The honest answer belongs at
# the flag, not three layers down.
LOCAL_SCANNERS = ("sca", "iac", "sast", "licenses", "images")
UNAVAILABLE_LOCAL_SCANNERS = ("secrets", "secrets_history")

# maxCodeIngestBytes on the collection host, mirrored so an over-cap document is refused
# here — with the size in the message — instead of arriving as a gateway 400 about a body.
MAX_CODE_INGEST_BYTES = 20 * 1024 * 1024


def _run_states_its_execution(run: dict) -> bool:
    """Whether a SARIF run already says, itself, whether its tool ran to completion.

    The test is for the FIELD, not for the array. `"invocations": [{}]` is a run with an
    invocation that states nothing: the server reads a missing `executionSuccessful` as
    unsuccessful, so such a document closes nothing, and treating it as "the tool already
    spoke" would decline to stamp at the one moment stamping was needed.
    """
    for inv in run.get("invocations") or []:
        if isinstance(inv, dict) and "executionSuccessful" in inv:
            return True
    return False


def _stamp_sarif_execution(document: bytes, succeeded: bool) -> tuple[bytes, int, int]:
    """Record, in a SARIF document, whether the scanner that produced it ran to completion.

    WHY THIS EXISTS. A pushed SARIF closes a finding it previously reported only when the
    document proves the tool actually RAN — SARIF 2.1.0 says so itself, with
    ``run.invocations[].executionSuccessful``. Without that proof the push is additive: its
    findings land and nothing closes. The rule is there because a scan step with a broken
    ``--config`` still emits the tool's full rule catalogue and zero results, and reading
    that as "the repository is clean now" resolves somebody's real vulnerabilities.

    The trouble is that Trivy — whose output is the common case for this command — does not
    emit ``invocations`` at all, so its documents can never close anything on their own. The
    fact it omits is one the CI job HAS: it knows whether the command exited 0. This is how
    the job says so.

    WHAT THIS IS NOT. The stamped object is byte-identical to one the tool could have
    written, and the server reads ``invocations`` as the TOOL's record. Nothing downstream
    can distinguish "Trivy said it succeeded" from "a CI job asserted it did" — the
    provenance stored on the finding is the document's driver name, not the pushing key. So
    do not describe this as an attributable assertion; it is the caller filling in a field
    the tool left blank, and it is only as good as the caller's care.

    A run that already STATES its execution result is left alone, in either direction. The
    tool's claim about its own execution outranks the caller's, and a wrapper that overwrote
    a tool's ``executionSuccessful: false`` with ``true`` would manufacture exactly the
    authority this whole rule exists to withhold.

    Returns the document (gzipped again if it arrived gzipped), how many runs were stamped,
    and how many runs the document holds — so the caller can tell "nothing to do because the
    tool already spoke" apart from "nothing to do because there are no runs", which are very
    different things to report.
    """
    was_gzipped = document[:2] == b"\x1f\x8b"
    if was_gzipped:
        try:
            raw = gzip.decompress(document)
        except (OSError, EOFError, zlib.error) as e:
            # THREE exception types, because gzip corruption raises three and none of them
            # is a ValueError. A truncated stream is EOFError; a bad header or a failed CRC
            # is BadGzipFile (an OSError); and corruption INSIDE the deflate stream is
            # zlib.error, which subclasses neither. Missing that third one left the guard
            # blind to the shape it was written for — the CLI's catch-all would print a bare
            # "Error -3 while decompressing data" with no filename and no mention of gzip.
            raise click.ClickException(
                "--scanner-succeeded/--scanner-failed has to read the document to record "
                "the result in it, and this one is not a readable gzip stream: %s" % (e,))
    else:
        raw = document
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise click.ClickException(
            "--scanner-succeeded/--scanner-failed has to read the document to record the "
            "result in it, and this one is not valid JSON: %s" % (e,))
    if not isinstance(doc, dict) or not isinstance(doc.get("runs"), list):
        raise click.ClickException(
            "--scanner-succeeded/--scanner-failed expects a SARIF document with a 'runs' "
            "array; this one has none.")

    runs = [r for r in doc["runs"] if isinstance(r, dict)]
    stamped = 0
    for run in runs:
        if _run_states_its_execution(run):
            continue
        run["invocations"] = [{"executionSuccessful": bool(succeeded)}]
        stamped += 1
    if stamped == 0:
        return document, 0, len(runs)

    # ensure_ascii=False: the default escapes every non-ASCII character to \uXXXX, which on a
    # document whose messages carry non-Latin text nearly DOUBLES it (measured 1.94x on a
    # 1.1 MB CJK sample). Since the size cap below is applied to the stamped bytes, that
    # inflation could refuse a file that is comfortably under the limit on disk, with an
    # error quoting a byte count matching nothing the operator can see.
    #
    # allow_nan=False: Python parses a JSON number too large for a float (1e400) into `inf`
    # and, by default, writes it back out as the bare token `Infinity` — which is NOT valid
    # JSON, and which Go's encoding/json on the server rejects outright. Re-serializing is
    # the only reason that can happen: without this flag the original bytes are forwarded
    # untouched and the server never sees it. Refusing here, naming the document, beats
    # turning a document the server could read into one it cannot.
    try:
        out = json.dumps(doc, separators=(",", ":"), ensure_ascii=False,
                         allow_nan=False).encode("utf-8")
    except ValueError as e:
        raise click.ClickException(
            "--scanner-succeeded/--scanner-failed has to rewrite the document to record the "
            "result in it, and this one holds a number JSON cannot represent (%s). Push it "
            "without the flag and add \"invocations\":[{\"executionSuccessful\":true}] to "
            "each run yourself." % (e,))
    return (gzip.compress(out) if was_gzipped else out), stamped, len(runs)


# ---------------------------------------------------------------------------
# Explain texts
# ---------------------------------------------------------------------------

_EXPLAIN_OVERVIEW = """\
Composed risk overview for the org in one round-trip: the risk
score, severity distribution, top attack paths, account coverage,
the score trend, and recent finding changes.

Examples:
  limacharlie cloudsec overview
  limacharlie cloudsec overview --trend-days 90
"""

_EXPLAIN_CHANGES = """\
Recent cloud-finding lifecycle changes (created/closed), newest
first.

Examples:
  limacharlie cloudsec changes
  limacharlie cloudsec changes --limit 100
"""

_EXPLAIN_RISK_TREND = """\
The org's risk-score history over time (the Overview sparkline),
oldest first.

Examples:
  limacharlie cloudsec risk-trend --trend-days 90
"""

_EXPLAIN_SCAN_STATUS = """\
Cloud-collection run status for one provider: whether a sweep is in
progress, when it last started/completed, the last diff stats, and
any error.

Examples:
  limacharlie cloudsec scan-status
  limacharlie cloudsec scan-status --provider aws
"""

_EXPLAIN_FREE_TIER = """\
Where the org stands on the cloud-security free tier, and the limits
that apply to it: is_free_tier, sensor_quota, and — for a free-tier
org only — max_providers plus enabled_providers ("you are using N of
M provider connections"). A paying org has no provider cap, so those
two fields are absent for one.

This endpoint only DESCRIBES the limits; the collector and the
provider-record validator enforce them, so a limit applies whether or
not you call this. enabled_providers is omitted rather than zeroed
when the count could not be read, so an absent field means "unknown",
never "none configured". There is no trial countdown here — the
authoritative clock lives in the datacenter, and the collector
publishes a gated reason through 'cloudsec scan-status'.

Example:
  limacharlie cloudsec free-tier
"""

_EXPLAIN_FINDING_LIST = """\
List the merged, risk-ranked cloud-security findings (CSPM
misconfigurations + graph toxic-combination attack paths + CIEM
access), ordered by lc_risk.

Repeatable filters are OR within a key and AND across keys:

  --severity CRITICAL --severity HIGH --class toxic_combination

Finding classes: toxic_combination, public_exposure, ciem_risk,
privilege_escalation, vulnerability, misconfig, coverage_gap,
device_posture. The canonical, always current list is served by
'cloudsec finding classes'.

--owner filters by assigned owner (set with 'finding set-owner');
--unassigned selects the untriaged bucket and combines with --owner,
so "mine or nobody's" is --owner me@corp.com --unassigned.

Pagination is keyset-based: pass the previous page's next_cursor
via --cursor.

Examples:
  limacharlie cloudsec finding list --severity CRITICAL
  limacharlie cloudsec finding list --class public_exposure --kev
  limacharlie cloudsec finding list --status open --limit 50
  limacharlie cloudsec finding list --owner alice@corp.com --status open
  limacharlie cloudsec finding list --unassigned --severity CRITICAL
"""

_EXPLAIN_FINDING_FACETS = """\
Cross-filtered facet counts for the findings worklist under the
same filter selectors as 'finding list'. Each facet dimension is
counted against the other active filters.

The 'owner' facet is keyed by owner, with the empty string holding the
unassigned bucket, and is capped at the top 50 owners by count —
'owner_truncated' says whether any were dropped. --owner-pin keeps
named owners in that capped facet even when they would not rank into
it (pass your own identity so your row stays reachable on an estate
with more owners than the cap). It is NOT a filter: it selects no rows
and changes no count.

That guarantee is bounded by the same cap rather than absolute: pins
share the 50 slots with any --owner values (and the unassigned bucket
takes one, outranking every pin), so past ~50 combined a pin can still
be dropped and 'owner_truncated' cannot tell you it was. Render a
pinned-but-absent owner as zero.

Examples:
  limacharlie cloudsec finding facets --severity CRITICAL
  limacharlie cloudsec finding facets --owner-pin me@corp.com
"""

_EXPLAIN_FINDING_CAUSES = """\
Findings grouped by their CAUSE — the mutable object (a firewall
rule, the principal an attack path's grants land on) whose single
edit resolves every finding under it. Lets a worklist be worked by
fix instead of by row: "change this one thing, close N findings".

Only cause-bearing findings contribute. Attack-path causes include firewall
rules and entitled identities. Repository SCA findings carry cause kind
'vulnerable_package' for a shared package upgrade; other vulnerability
findings may have no cause. Counts need not sum to the whole worklist.
An empty rollup does not mean there are no findings.

Takes the same filters as 'finding list', so a rollup can be scoped
exactly like the list it summarizes. Pass --cause for the count of
one cause (an empty 'causes' means no finding under the filter
carries it); omit it for the top causes by count (--limit, default
20, cap 200). 'distinct' is the total number of matching causes, so
you can tell how much tail the head hides.

A count is a whole-population figure rather than a capped one, but it
is computed on each finding's STORED status, which lags a disposition
that expired on its own: an acceptance past its expiry still counts as
accepted until the backstop rewrites it, while reading that finding
returns it as open. Treat a count as a ranking and scale signal.

'kind' is an open vocabulary that grows server-side; treat an
unrecognized value as "some object" rather than assuming a class.

Examples:
  limacharlie cloudsec finding causes
  limacharlie cloudsec finding causes --severity CRITICAL --limit 5
  limacharlie cloudsec finding causes --cause "lcrn:...:firewalls/allow-all"
"""

_EXPLAIN_FINDING_GET = """\
Get a single finding by its id (e.g. fnd_<fingerprint>).

Example:
  limacharlie cloudsec finding get fnd_0123abcd...
"""

_EXPLAIN_FINDING_CLASSES = """\
The canonical finding_class vocabulary served from the backend enum
(the valid values for the 'finding list --class' filter and for a
suppression-policy finding_class matcher), so you never guess at the
valid set.

Example:
  limacharlie cloudsec finding classes
"""

_EXPLAIN_FINDING_RUNTIME_CHECK = """\
Ask whether the code behind a package finding actually ran, using the
endpoint telemetry LimaCharlie already has for the finding's cloud
resource. Informational only: it never changes the finding's risk
score, its status or its identity.

The answer is one of five rungs, and only one of them is negative:

  unknown       no usable evidence (missing, stale, expired,
                unattributable or conflicting)
  present       an agent is there, but the telemetry cannot carry a claim
  not_observed  a COMPLETE telemetry window saw the package never run
  loaded        the package is mapped into a running process
  executing     the package IS the running executable

'not_observed' is NOT a safety claim. It says a complete window did not
see the code run - not that the package is gone, that the finding is
fixed, or that the vulnerability is not exploitable. Nothing here proves
anything about exploitability.

A telemetry lapse never yields a negative: an interrupted or too-young
window, a shed write, a truncated watch list, a versionless package or an
unattributable one all come back as 'present' or unknown WITH a reason.
A negative is reported only for a complete window over a complete
sensor set.

ASKING IS WHAT STARTS THE MEASUREMENT. The check publishes this
finding's packages as relevant so the agents begin summarizing them, and
evidence accumulates over the following minutes. So a first call is
EXPECTED to be inconclusive: 'complete' false with a
'retry_after_seconds' means the window has not matured, so ask again. It
is not a finished answer.

The runtime-evidence feature is DEFAULT-OFF. With it off the call still
succeeds and returns accepted=false with reason 'feature_disabled' - an
explicit "we did not run", never a fabricated verdict. Read 'accepted'
before reading 'status'.

--verdict prints the server's own whole-resource verdict instead of the
full response. It is a field read, not a local fold: the backend computes
that verdict, and re-deriving it from the rows is the one mistake worth
naming - the negative rung ranks BELOW 'present' on purpose, so taking
the strongest per-package answer reports a whole-machine negative
whenever nothing positive turned up, losing the veto that one incomplete
package is supposed to exercise.

--packages prints just the per-package rows.

Example:
  limacharlie cloudsec finding runtime-check fnd_0123abcd
  limacharlie cloudsec finding runtime-check fnd_0123abcd --verdict
  limacharlie cloudsec finding runtime-check fnd_0123abcd --packages
"""

_EXPLAIN_FINDING_RESOLVE = """\
Disposition a finding: record an operator resolution, or reopen it.

--kind is one of:
  mitigated       the risk was fixed
  accepted        the risk is accepted (optionally until --expires-at)
  false_positive  the finding was wrong
  open            clear the disposition and reopen (owner/ticket kept)

--expires-at is unix seconds and only meaningful with 'accepted'.

Examples:
  limacharlie cloudsec finding resolve fnd_abc... --kind mitigated --reason "SG tightened"
  limacharlie cloudsec finding resolve fnd_abc... --kind accepted --expires-at "$(date -d '+90 days' +%s)"
  limacharlie cloudsec finding resolve fnd_abc... --kind open
"""

_EXPLAIN_FINDING_BULK_RESOLVE = """\
Apply one resolution to at most 500 findings in a single call.

--kind is mitigated, accepted, or false_positive. Reopening is a
single-finding operation only (the bulk API does not accept 'open');
use 'finding resolve <id> --kind open' per finding.

Example:
  limacharlie cloudsec finding bulk-resolve --finding-id fnd_a... --finding-id fnd_b... \\
      --kind false_positive --reason "expected configuration"
"""

_EXPLAIN_FINDING_SET_OWNER = """\
Assign the owner of a finding, or clear it with --clear.

Examples:
  limacharlie cloudsec finding set-owner fnd_abc... --owner alice@corp.com
  limacharlie cloudsec finding set-owner fnd_abc... --clear
"""

_EXPLAIN_FINDING_SET_TICKET = """\
Link a ticket id/url to a finding, or clear it with --clear.

Examples:
  limacharlie cloudsec finding set-ticket fnd_abc... --ticket JIRA-123
  limacharlie cloudsec finding set-ticket fnd_abc... --clear
"""

_EXPLAIN_ATTACK_PATH_LIST = """\
The headline toxic-combination attack paths for the org
(internet-exposed workload with a KEV vulnerability that can reach
a sensitive resource). Accepts the severity/account/status/q
selectors to narrow the list.

Examples:
  limacharlie cloudsec attack-path list
  limacharlie cloudsec attack-path list --severity CRITICAL
"""

_EXPLAIN_CIEM_PUBLIC_ACCESS = """\
CIEM: which identities have public or external access to sensitive
resources.

Example:
  limacharlie cloudsec ciem public-access
"""

_EXPLAIN_CIEM_FACETS = """\
CIEM identity facet counts (identity kinds, MFA state, risk bands,
plus the admin/external/public/disabled/dormant/escalation/
sensitive-access rollups and the total), so the identity view can
lead with insight before the row list.

The selectors CROSS-FILTER the rail: each dimension is counted under
the other active selectors but not its own, so a value's count is
exactly how many rows selecting it would list. With no selectors the
response is the whole-population rollup. It takes the SAME selectors
as 'ciem identities', so the counts and that list describe the same
population — with ONE exception: the no-tier bucket that
--unclassified selects is skipped when counting, so it is the only
selection whose count the rail cannot give you.

--mfa unknown is everyone the MFA question does not apply to (no
identity-provider observation, or non-human) — it is NOT 'off'. The
boolean filters are tri-state: omitting one leaves the dimension
unconstrained, which is not the same as pinning it false.

Examples:
  limacharlie cloudsec ciem facets
  limacharlie cloudsec ciem facets --kind service_account --admin
"""

_EXPLAIN_CIEM_IDENTITIES = """\
One page of the Access screen's identity population: the same
per-principal effective-access rollup rows 'ciem public-access'
carries (grant / privileged / sensitive-reach counts, posture facets,
risk score), but server-filtered and pageable instead of a
risk-ranked top-N.

Takes the same selectors as 'ciem facets', so the rail's counts and
this list describe the same population — except for the no-tier bucket
(--unclassified), which the rail skips when counting. Ranked by risk score
descending by default; a walk that spans a projector recompute can
move a row across the cursor, so use it for browsing rather than for
exact exports.

--account / --region are served from the projector's merged view: on a
tenant whose view has not been built yet the call fails loudly rather
than returning a misleading zero.

Examples:
  limacharlie cloudsec ciem identities --limit 50
  limacharlie cloudsec ciem identities --kind service_account --can-escalate
  limacharlie cloudsec ciem identities --external --with-sensitive
  limacharlie cloudsec ciem identities --mfa off --admin
"""

_EXPLAIN_CIEM_IDENTITY = """\
The single-identity effective-access rollup for one identity URN: the
same row shape 'ciem public-access' carries (grant / privileged /
sensitive-reach counts, posture facets, risk score) but for ANY
identity, not just the risk-ranked top-N. Powers the Identity 360
view. Returns a null identity when the URN is not a known identity.

Example:
  limacharlie cloudsec ciem identity "lcrn:gcp:...:serviceAccount/deploy"
"""

_EXPLAIN_INVENTORY_LIST = """\
List the cloud resource inventory (system-of-record rows).

--provider scopes to the producing sweep (e.g. gcp, aws, azure,
okta, google_workspace) — useful when several providers feed the
same org.

Examples:
  limacharlie cloudsec inventory list
  limacharlie cloudsec inventory list --type gcp_bucket --region us-central1
  limacharlie cloudsec inventory list --provider okta
  limacharlie cloudsec inventory list -q prod --limit 50

--source-urn lists one identity's grants exactly: with --type
HasPermission it returns only the grants that identity holds. -q is a
substring search, so it also returns grants that target the identity
and grants of identities whose urn starts with the same text. It also
takes --type IsMemberOf (the member) and HasAppAccess (the assigned
identity); any other type is rejected. A page can hold fewer rows than
--limit while next_cursor is set, so keep following the cursor.

  limacharlie cloudsec inventory list --type HasPermission \
    --source-urn "lcrn:1:<oid>:gcp:identity:..."
"""

_EXPLAIN_INVENTORY_FACETS = """\
Inventory facet counts by type/account/region.

Example:
  limacharlie cloudsec inventory facets
"""

_EXPLAIN_TOPOLOGY = """\
The pre-aggregated estate topology powering the Topology view:
per-scope node counts and inter-scope relationship rollups, an
O(#scopes) response that is exact at any estate size (independent of
resource count).

'available' is false when the projector has not yet materialized this
org — fall back to 'inventory list' in that case.

Example:
  limacharlie cloudsec topology
"""

_EXPLAIN_DATA_SECURITY_FACETS = """\
DSPM data-store facet counts: total/sensitive/public/public-sensitive
data stores plus store-kind, sensitivity, and exposure histograms.

The selectors cross-filter the rail (each dimension counted under the
other active selectors but not its own) and are the SAME ones 'stores'
takes, so the counts describe the population that list returns — except
for the no-tier bucket (--unclassified), which the rail skips when
counting and therefore cannot predict.

Examples:
  limacharlie cloudsec data-security facets
  limacharlie cloudsec data-security facets --store-kind bucket
"""

_EXPLAIN_DATA_SECURITY_STORES = """\
One keyset page of the org's data stores, served from the
materialized graph store under the same selectors as
'data-security facets' — so the filtered list stays exact at any
estate size instead of client-filtering a capped walk.

--sensitive / --public are tri-state: omitting one leaves the
dimension unconstrained; --no-sensitive / --no-public pin it to
false. Rows are ordered by a stable stored key, so a full walk with
--cursor is safe.

Examples:
  limacharlie cloudsec data-security stores --limit 50
  limacharlie cloudsec data-security stores --sensitive --public
  limacharlie cloudsec data-security stores --store-kind bucket --data-class pii
"""

_EXPLAIN_RESOURCE_GET = """\
Get the single canonical record for any urn the system-of-record or
security graph knows (including derived nodes like vulnerabilities
and identities that have no inventory row). Returns a null resource
when the urn is unknown.

Example:
  limacharlie cloudsec resource get "lcrn:gcp:...:bucket/prod-data"
"""

_EXPLAIN_GRAPH_NEIGHBORS = """\
Expand a resource's 1-hop neighborhood in the security graph: every
node directly connected to the urn (either direction) plus the
connecting edges. Server-bounded and ranked (sensitive -> public ->
data/identity); 'truncated' is true past the cap.

Examples:
  limacharlie cloudsec graph neighbors "lcrn:gcp:...:instance/web-1"
  limacharlie cloudsec graph neighbors "lcrn:..." --limit 500
"""

_EXPLAIN_QUERY_LIST = """\
List the named graph queries available in the query pack (name,
title, description, and the underlying DSL).

Saved org-defined queries live in the cloudsec_query hive
(limacharlie hive list --hive-name cloudsec_query).

Example:
  limacharlie cloudsec query list
"""

_EXPLAIN_QUERY_RUN = """\
Run a graph query against the org's security graph. Provide exactly
one of --named (a query-pack name), --text (a text query), or
--query-json (a raw DSL object). Returns alias->urn rows.

Examples:
  limacharlie cloudsec query run --named public_data_stores
  limacharlie cloudsec query run --text 'MATCH (d:DataStore {is_sensitive: true})<-[:has_permission_on]-(i:Identity {is_external: true}) RETURN i, d'
  limacharlie cloudsec query run --query-json '{"anchor": ...}' --project graph
"""

_EXPLAIN_COMPLIANCE_REPORT = """\
Per-control pass/fail compliance assessment against the org's open
findings, with evidence and a summary score. Defaults to the
cis-gcp framework; pass --assignment to evaluate a named scoped
assignment instead (--framework is then ignored).

Examples:
  limacharlie cloudsec compliance report
  limacharlie cloudsec compliance report --framework cis-aws
  limacharlie cloudsec compliance report --assignment prod-scope
"""

_EXPLAIN_COMPLIANCE_FRAMEWORKS = """\
List the selectable compliance frameworks (id, name, version,
control count).

Example:
  limacharlie cloudsec compliance frameworks
"""

_EXPLAIN_COMPLIANCE_ASSIGNMENTS = """\
List the org's scoped compliance assignments (name, framework,
scope, and a full scoped summary score per assignment). Empty when
the org has defined none.

Example:
  limacharlie cloudsec compliance assignments
"""

_EXPLAIN_CHOKEPOINT_LIST = """\
Estate-wide chokepoints: the shared attack-path hops ranked by how
many distinct paths each one breaks, plus the total path count — so
"fix this one resource" can be framed as "closes N of M paths".

Example:
  limacharlie cloudsec chokepoint list
"""

_EXPLAIN_CHOKEPOINT_DISMISS = """\
Dismiss an estate-wide choke point (by its resource urn) so it no
longer surfaces on the risk overview. Optionally records a reason.

Example:
  limacharlie cloudsec chokepoint dismiss "lcrn:..." --reason "planned decom"
"""

_EXPLAIN_CHOKEPOINT_RESTORE = """\
Restore (un-dismiss) a previously dismissed choke point so it
surfaces on the risk overview again.

Example:
  limacharlie cloudsec chokepoint restore "lcrn:..."
"""

_EXPLAIN_RESOLVE_SENSORS = """\
Resolve LimaCharlie sensor ids to the cloud asset (URN, with
posture flags) each runs on. Pass any number of SIDs — requests are
chunked automatically to stay within URL limits; unresolved sensors
are returned in 'unresolved'.

Example:
  limacharlie cloudsec resolve sensors <SID1> <SID2>
"""

_EXPLAIN_RESOLVE_ASSETS = """\
Resolve cloud asset URNs to the LimaCharlie sensor ids running on
each. Pass any number of URNs — requests are chunked automatically
to stay within URL limits; unresolved URNs are returned in
'unresolved'.

Example:
  limacharlie cloudsec resolve assets "lcrn:...instance/web-1"
"""

_EXPLAIN_CAASM_ASSETS = """\
The merged third-party asset inventory: every device/identity the
org's connected tools (EDR / IdP / MDM / scanners) report,
entity-resolved to one row per real asset with per-source
provenance in props. Filter with repeatable --kind, --source and
--posture-encryption/--posture-screen-lock/--posture-compromised/--posture-managed.
An empty posture value selects unreported facts, not compliant assets.
--sort last_seen shows newest observations first; urn is the stable default.

Examples:
  limacharlie cloudsec caasm assets
  limacharlie cloudsec caasm assets -q laptop --limit 50
"""

_EXPLAIN_CAASM_COVERAGE = """\
Coverage-gap findings: assets observed by at least one connected
tool but missing a tool the org's expected-coverage policy requires
(e.g. seen by the IdP, no EDR). Same shape as 'finding list' with
the coverage_gap class stamped server-side.

Examples:
  limacharlie cloudsec caasm coverage
  limacharlie cloudsec caasm coverage --status open --severity HIGH
"""

_EXPLAIN_CAASM_POLICY_GET = """\
Get the stored expected-coverage policy. The response is the
standard resource-list shape: 'resources' holds zero rows (no
policy declared — coverage evaluation is then a no-op) or one row
whose 'props' object is the policy ({expect:[...]}).

Example:
  limacharlie cloudsec caasm policy get
"""

_EXPLAIN_CAASM_POLICY_SET = """\
Set (upsert) the expected-coverage policy: the declarative
expectations the coverage engine evaluates over the merged asset
inventory. Validated server-side; an invalid policy is rejected.

The policy can come from inline JSON, a JSON/YAML file, or stdin.

Examples:
  limacharlie cloudsec caasm policy set \\
      --policy-json '{"expect":[{"label":"edr-on-devices","capability":"edr","kinds":["device"]}]}'
  limacharlie cloudsec caasm policy set --input-file policy.yaml
  cat policy.yaml | limacharlie cloudsec caasm policy set
"""

_EXPLAIN_CAASM_INGEST = """\
Ingest a batch of raw third-party asset records into the merged
asset inventory. --source names the CAASM source the records come
from (today: sentinelone, crowdstrike, defender, okta, entraid,
ms_graph, wiz — the registry grows and is validated server-side);
records are the raw vendor-shaped JSON objects that source ships.
Re-ingesting identical records is a no-op (idempotent). Chunk large
imports — the request body is capped at 1 MiB.

Examples:
  limacharlie cloudsec caasm ingest --source okta --records-file users.json
  limacharlie cloudsec caasm ingest --source crowdstrike --record-json '{...}'
"""

_EXPLAIN_FLEET_OVERVIEW = """\
Multi-org fleet posture board in one call: one posture row per
authorized org (score, severity distribution, trend direction,
coverage/freshness, usage counters) plus, on the first page, the
cross-tenant rollups (widely-recurring rules, fleet risk
distribution, orgs with failing providers).

The org set is every org your credentials can see — narrowed with
--oid (repeatable) and/or an org --group — intersected with the orgs
where you hold cloudsec.get and that are subscribed to the
cloud-security extension. Orgs failing either filter are silently
excluded and counted in 'skipped'. With user-scoped credentials the
CLI mints a temporary thin user token for the call, so the fleet is
NOT limited to the configured --oid.

Keyset-paginated by org (default 25, cap 100); the resolved org set
is capped at 500 — narrow with --oid or --group past that.

Examples:
  limacharlie cloudsec fleet overview
  limacharlie cloudsec fleet overview --group <GROUP_ID> --trend-days 90
  limacharlie cloudsec fleet overview --oid <OID1> --oid <OID2>
"""

_EXPLAIN_PROVIDER_MANIFEST = """\
Per-provider coverage manifests: for each provider, the collectors
(resource kinds + edge kinds) with their status, the posture checks
that can fire, the activity/CIEM support level, the validation
grade, the known gaps, and the org's own scan coverage/freshness —
the honest picture of what the platform CAN collect merged with what
THIS org's connection actually got.

Pass --type to fetch a single provider's manifest (returned under
'manifest' instead of 'manifests'), including a provider the org has
never swept.

Examples:
  limacharlie cloudsec provider manifest
  limacharlie cloudsec provider manifest --type gcp
"""

_EXPLAIN_EXPORT_FINDINGS = """\
Export the (filtered) findings worklist as CSV. The server walks the
FULL filtered set (no pagination), capped at 100k rows — a trailing
'#' comment row marks a truncated export. Takes the same filters as
'finding list'. Use --max-rows to bound each request and resume with
--cursor from the trailing '# next_cursor=<token>' row. Keep filters unchanged.
Without --max-rows the export starts at the beginning.

Examples:
  limacharlie cloudsec export findings -o findings.csv
  limacharlie cloudsec export findings --severity CRITICAL --status open
"""

_EXPLAIN_EXPORT_INVENTORY = """\
Export the (filtered) cloud resource inventory as CSV. The server
walks the full filtered set (no pagination), capped at 100k rows.
Takes the same filters as 'inventory list'. Use --max-rows to bound each request
and resume with --cursor from its trailing '# next_cursor=<token>' row.
Keep filters unchanged; --cursor requires --max-rows.

Examples:
  limacharlie cloudsec export inventory -o inventory.csv
  limacharlie cloudsec export inventory --provider okta
  limacharlie cloudsec export inventory --type HasPermission --source-urn <identity urn>
"""

_EXPLAIN_EXPORT_COMPLIANCE = """\
Export a compliance assessment as CSV. Takes the same selectors as
'compliance report' (--framework, or --assignment for a scoped
assignment).

Examples:
  limacharlie cloudsec export compliance -o cis-gcp.csv
  limacharlie cloudsec export compliance --framework cis-aws -o cis-aws.csv
"""

_EXPLAIN_EXPORT_QUERY = """\
Run a graph query and export the rows as CSV. Takes the same query
selectors as 'query run' (exactly one of --named / --text /
--query-json).

Examples:
  limacharlie cloudsec export query --named public_data_stores -o rows.csv
  limacharlie cloudsec export query --text 'MATCH (d:DataStore {is_sensitive: true})<-[:has_permission_on]-(i:Identity {is_external: true}) RETURN i, d'
"""

_EXPLAIN_PROVIDER_TEST = """\
Preflight a cloud provider configuration before saving it: connect
to the provider with the given credentials (ephemeral — never
stored) and probe every permission surface collection needs.
report.ok is the overall verdict over the REQUIRED checks; a failed
optional check flags a gracefully-degraded surface, not a failure.

A token that carries MORE than a check needs is accepted — only a
MISSING required scope fails a check, and a failed check reports that
scope as uncovered rather than refusing the connection outright.

The input is a cloudsec_provider hive record shape; 'credentials'
may be inline plaintext or a hive://secret/<name> reference. Saved
provider configs are managed via the hive:

  limacharlie hive set --hive-name cloudsec_provider --key my-gcp \\
      --input-file provider.json --enabled

GitHub, GitLab and Bitbucket Cloud are supported provider_type values.
For GitHub, credentials is a JSON credential with a private_key field containing
an App PEM private key, or a reference to a secret holding that JSON credential:

  {"provider_type": "github", "github_org": "acme", "github_app_id": "123",
   "github_installation_id": "456", "credentials": "hive://secret/github-key"}

This tests collection credentials only. It does not probe actions_credentials,
github_actions_app_id / github_actions_installation_id, gitlab_write_credentials
or bitbucket_write_credentials. Use 'code capabilities' for workflow permissions.

GitLab additionally requires the token's account to hold at least
Reporter on the WHOLE group named by gitlab_namespace — a token
scoped to a single project inside that group fails the
namespace_membership check with an explanatory error, because a
per-project scope cannot be trusted to see the whole namespace as
collection sweeps it. There is deliberately no per-project
alternative. A self-managed GitLab instance (gitlab_base_url) is
inventoried and assessed like GitLab.com, but its repositories cannot
be code-scanned — the scanning sandbox can only reach GitLab.com.
Bitbucket has no self-managed (Data Center) support at all; there is
no base-url field for it.

  {"provider_type": "gitlab", "gitlab_namespace": "acme/platform",
   "credentials": "hive://secret/gitlab-token"}
  {"provider_type": "gitlab", "gitlab_namespace": "acme",
   "gitlab_base_url": "https://gitlab.acme.internal",
   "credentials": "hive://secret/gitlab-token"}
  {"provider_type": "bitbucket", "bitbucket_workspace": "acme",
   "credentials": "hive://secret/bitbucket-token"}

The record can come from inline JSON, a JSON/YAML file, or stdin.

Examples:
  limacharlie cloudsec provider test --input-file provider.yaml
  limacharlie cloudsec provider test --provider-json '{"provider_type":"gcp",...}'
  limacharlie cloudsec provider test --provider-json \\
      '{"provider_type":"gitlab","gitlab_namespace":"acme/platform","credentials":"hive://secret/gitlab-token"}'
"""

_EXPLAIN_POLICY_VOCABULARY = """\
The server-driven vocabulary that the cloudsec_policy rule form
(Data Classification / Coverage / Exclusions) renders against: the
per-surface capability table (which matcher dimensions each policy
surface honors), the closed vocabularies (resource types grouped per
section, providers, criticality tiers, content classes, suggested
classes), and the org's in-use histograms (accounts, regions, label
keys, network tags, resource types) — so you author against real
tokens instead of guessing.

The policies themselves are hive records (limacharlie hive list
--hive-name cloudsec_policy).

Example:
  limacharlie cloudsec policy vocabulary
"""

_EXPLAIN_POLICY_SUGGEST = """\
Live matcher-value autocomplete from the org's own inventory (the
companion to 'policy vocabulary' for the high-cardinality
dimensions).

--dimension is one of:
  name     walk the estate's policy-matchable resources for names
           containing the typed --q
  account  filter the account facet by --q

--target optionally narrows the walked resource family to the rule
set being edited (data_store | compute | identity | any).

Examples:
  limacharlie cloudsec policy suggest --dimension name -q prod
  limacharlie cloudsec policy suggest --dimension account -q 1234 --limit 10
  limacharlie cloudsec policy suggest --dimension name -q data --target data_store
"""

_EXPLAIN_SIMULATE_RESOURCES = """\
"Simulate" preflight: evaluate a set of cloudsec_policy resource
matcher rules (account_contains / account_glob / name_contains /
name_glob / label / label_key_present / tag — rules compose as OR)
against the org's stored inventory BEFORE you save them, so a
glob/label typo is visible as an actionable result instead of a
silent "matches nothing" after the next sweep. Read-only: nothing is
saved.

Returns evaluated / matched / indeterminate counts, a bounded sample
of matching resources, and truncated=true when the walk hit its
size/time bound. 'indeterminate' counts resources whose stored row
cannot evaluate a label constraint (their type does not persist
labels).

--target (data_store | compute | identity | any, default any) scopes
the walked resource family to the rule set being edited. The rules
come from inline JSON, a JSON/YAML file, or stdin (a JSON array of
rule objects).

Examples:
  limacharlie cloudsec simulate resources \\
      --rules-json '[{"name_glob":"prod-*"}]' --target data_store
  limacharlie cloudsec simulate resources --input-file rules.yaml
  cat rules.json | limacharlie cloudsec simulate resources
"""

_EXPLAIN_SIMULATE_FINDINGS = """\
"Simulate" preflight: evaluate a suppression-policy matcher
(finding_class / rule / account globs / urn_prefix / max_severity)
against the org's OPEN findings using the exact matching semantics
the suppression engine applies, so you see what a rule would
disposition before saving it. Read-only: nothing is dispositioned.

An EMPTY match is allowed — it matches everything up to the default
severity ceiling, and showing that blast radius is the point.

The match object comes from inline JSON, a JSON/YAML file, or stdin.

Examples:
  limacharlie cloudsec simulate findings \\
      --match-json '{"finding_class":"misconfig","max_severity":"LOW"}'
  limacharlie cloudsec simulate findings --input-file match.yaml
"""

register_explain("cloudsec.overview", _EXPLAIN_OVERVIEW)
register_explain("cloudsec.changes", _EXPLAIN_CHANGES)
register_explain("cloudsec.risk-trend", _EXPLAIN_RISK_TREND)
register_explain("cloudsec.scan-status", _EXPLAIN_SCAN_STATUS)
register_explain("cloudsec.topology", _EXPLAIN_TOPOLOGY)
register_explain("cloudsec.free-tier", _EXPLAIN_FREE_TIER)
register_explain("cloudsec.finding.list", _EXPLAIN_FINDING_LIST)
register_explain("cloudsec.finding.facets", _EXPLAIN_FINDING_FACETS)
register_explain("cloudsec.finding.causes", _EXPLAIN_FINDING_CAUSES)
register_explain("cloudsec.finding.classes", _EXPLAIN_FINDING_CLASSES)
register_explain("cloudsec.finding.get", _EXPLAIN_FINDING_GET)
register_explain("cloudsec.finding.runtime-check", _EXPLAIN_FINDING_RUNTIME_CHECK)
register_explain("cloudsec.finding.resolve", _EXPLAIN_FINDING_RESOLVE)
register_explain("cloudsec.finding.bulk-resolve", _EXPLAIN_FINDING_BULK_RESOLVE)
register_explain("cloudsec.finding.set-owner", _EXPLAIN_FINDING_SET_OWNER)
register_explain("cloudsec.finding.set-ticket", _EXPLAIN_FINDING_SET_TICKET)
register_explain("cloudsec.attack-path.list", _EXPLAIN_ATTACK_PATH_LIST)
register_explain("cloudsec.ciem.public-access", _EXPLAIN_CIEM_PUBLIC_ACCESS)
register_explain("cloudsec.ciem.facets", _EXPLAIN_CIEM_FACETS)
register_explain("cloudsec.ciem.identity", _EXPLAIN_CIEM_IDENTITY)
register_explain("cloudsec.ciem.identities", _EXPLAIN_CIEM_IDENTITIES)
register_explain("cloudsec.inventory.list", _EXPLAIN_INVENTORY_LIST)
register_explain("cloudsec.inventory.facets", _EXPLAIN_INVENTORY_FACETS)
register_explain("cloudsec.data-security.facets", _EXPLAIN_DATA_SECURITY_FACETS)
register_explain("cloudsec.data-security.stores", _EXPLAIN_DATA_SECURITY_STORES)
register_explain("cloudsec.resource.get", _EXPLAIN_RESOURCE_GET)
register_explain("cloudsec.graph.neighbors", _EXPLAIN_GRAPH_NEIGHBORS)
register_explain("cloudsec.query.list", _EXPLAIN_QUERY_LIST)
register_explain("cloudsec.query.run", _EXPLAIN_QUERY_RUN)
register_explain("cloudsec.compliance.report", _EXPLAIN_COMPLIANCE_REPORT)
register_explain("cloudsec.compliance.frameworks", _EXPLAIN_COMPLIANCE_FRAMEWORKS)
register_explain("cloudsec.compliance.assignments", _EXPLAIN_COMPLIANCE_ASSIGNMENTS)
register_explain("cloudsec.chokepoint.list", _EXPLAIN_CHOKEPOINT_LIST)
register_explain("cloudsec.chokepoint.dismiss", _EXPLAIN_CHOKEPOINT_DISMISS)
register_explain("cloudsec.chokepoint.restore", _EXPLAIN_CHOKEPOINT_RESTORE)
register_explain("cloudsec.resolve.sensors", _EXPLAIN_RESOLVE_SENSORS)
register_explain("cloudsec.resolve.assets", _EXPLAIN_RESOLVE_ASSETS)
register_explain("cloudsec.caasm.assets", _EXPLAIN_CAASM_ASSETS)
register_explain("cloudsec.caasm.coverage", _EXPLAIN_CAASM_COVERAGE)
register_explain("cloudsec.caasm.policy.get", _EXPLAIN_CAASM_POLICY_GET)
register_explain("cloudsec.caasm.policy.set", _EXPLAIN_CAASM_POLICY_SET)
register_explain("cloudsec.caasm.ingest", _EXPLAIN_CAASM_INGEST)
register_explain("cloudsec.provider.m365-certificate", """Generate an Entra/Microsoft 365 connection certificate; requires cloudsec.set
and secret.set. The private key stays in the organization secret store.
Repeat calls return the existing certificate. --replace updates the stored key pair
immediately; existing authentication may stop until the new certificate is uploaded.
Use --out connection.cer to save the public certificate, upload it to your Entra
app registration, and put the returned credentials reference in cloudsec_provider.
Example: limacharlie cloudsec provider m365-certificate my-entra --out connection.cer
""")
register_explain("cloudsec.provider.test", _EXPLAIN_PROVIDER_TEST)
register_explain("cloudsec.provider.manifest", _EXPLAIN_PROVIDER_MANIFEST)
register_explain("cloudsec.policy.vocabulary", _EXPLAIN_POLICY_VOCABULARY)
register_explain("cloudsec.policy.suggest", _EXPLAIN_POLICY_SUGGEST)
register_explain("cloudsec.simulate.resources", _EXPLAIN_SIMULATE_RESOURCES)
register_explain("cloudsec.simulate.findings", _EXPLAIN_SIMULATE_FINDINGS)
register_explain("cloudsec.fleet.overview", _EXPLAIN_FLEET_OVERVIEW)
register_explain("cloudsec.export.findings", _EXPLAIN_EXPORT_FINDINGS)
register_explain("cloudsec.export.inventory", _EXPLAIN_EXPORT_INVENTORY)
register_explain("cloudsec.export.compliance", _EXPLAIN_EXPORT_COMPLIANCE)
register_explain("cloudsec.export.query", _EXPLAIN_EXPORT_QUERY)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _output(ctx: click.Context, data: Any) -> None:
    fmt = ctx.obj.output_format or detect_output_format()
    if not ctx.obj.quiet:
        click.echo(format_output(data, fmt))


def _get_cloudsec(ctx: click.Context) -> CloudSec:
    return CloudSec(_get_org(ctx))


def _get_org(ctx: click.Context) -> Organization:
    client = Client(
        oid=ctx.obj.oid,
        environment=ctx.obj.environment,
        print_debug_fn=ctx.obj.debug_fn,
        debug_full_response=ctx.obj.debug_full,
        debug_curl=ctx.obj.debug_curl,
        debug_verbose=ctx.obj.debug_verbose,
    )
    return Organization(client)


def _parse_json_opt(value: str | None, param_hint: str) -> Any:
    """Parse a JSON CLI option value, raising a clean usage error."""
    if value is None:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise click.BadParameter(f"invalid JSON: {exc}", param_hint=param_hint)


from ._input_helpers import load_file as _load_file, load_stdin as _load_stdin


def _one_of(param_hint: str, **provided: Any) -> None:
    """Require exactly one of the given options to be set, and non-empty.

    ``None`` means absent; an explicit empty string is an error (either as
    the single provided option, or alongside a real one — both are
    ambiguous invocations worth rejecting, not guessing about).
    """
    given = [k for k, v in provided.items() if v is not None]
    if len(given) != 1:
        names = ", ".join(f"--{k.replace('_', '-')}" for k in provided)
        raise click.UsageError(
            f"provide exactly one of {names} for {param_hint}",
        )
    if not provided[given[0]]:
        raise click.BadParameter(
            "must not be empty", param_hint=f"--{given[0].replace('_', '-')}",
        )


def _load_json_object_arg(
    *,
    inline: str | None,
    inline_hint: str,
    input_file: str | None,
    file_hint: str,
    what: str,
    shape_msg: str,
) -> dict[str, Any]:
    """Load a required JSON-object argument from inline JSON, a file, or stdin.

    At most one of the inline/file options may be set; with neither, piped
    stdin is read (YAML or JSON). The result must be an object — a `null`
    or non-object input is rejected here rather than reaching the server.
    """
    if inline is not None and input_file is not None:
        raise click.UsageError(
            f"provide only one of {inline_hint} or {file_hint} for {what}",
        )
    if inline is not None:
        if not inline.strip():
            raise click.BadParameter("must not be empty", param_hint=inline_hint)
        value = _parse_json_opt(inline, inline_hint)
        hint = inline_hint
    elif input_file is not None:
        value = _load_file(input_file, file_hint)
        hint = file_hint
    else:
        value = _load_stdin()
        hint = "stdin"
        if value is None:
            raise click.UsageError(
                f"provide {inline_hint}, {file_hint}, or pipe {what} via stdin",
            )
    if not isinstance(value, dict):
        raise click.BadParameter(shape_msg, param_hint=hint)
    return value


def _load_json_array_arg(
    *,
    inline: str | None,
    inline_hint: str,
    input_file: str | None,
    file_hint: str,
    what: str,
    shape_msg: str,
) -> list[Any]:
    """Load a required JSON-array argument from inline JSON, a file, or stdin.

    The list-shaped sibling of :func:`_load_json_object_arg` (used for the
    simulate rule set). At most one of the inline/file options may be set;
    with neither, piped stdin is read (YAML or JSON). The result must be a
    list — a `null` or non-list input is rejected here rather than reaching
    the server.
    """
    if inline is not None and input_file is not None:
        raise click.UsageError(
            f"provide only one of {inline_hint} or {file_hint} for {what}",
        )
    if inline is not None:
        if not inline.strip():
            raise click.BadParameter("must not be empty", param_hint=inline_hint)
        value = _parse_json_opt(inline, inline_hint)
        hint = inline_hint
    elif input_file is not None:
        value = _load_file(input_file, file_hint)
        hint = file_hint
    else:
        value = _load_stdin()
        hint = "stdin"
        if value is None:
            raise click.UsageError(
                f"provide {inline_hint}, {file_hint}, or pipe {what} via stdin",
            )
    if not isinstance(value, list):
        raise click.BadParameter(shape_msg, param_hint=hint)
    return value


# Resolution kinds are a fixed server contract; 'open' (reopen) is only
# accepted by the single-finding endpoint, not the bulk one.
_KIND_CHOICES = click.Choice(
    ["mitigated", "accepted", "false_positive", "open"], case_sensitive=False,
)
_BULK_KIND_CHOICES = click.Choice(
    ["mitigated", "accepted", "false_positive"], case_sensitive=False,
)
_ORDER_CHOICES = click.Choice(["asc", "desc"], case_sensitive=False)
# The policy-authoring walk-type filter and suggest dimension ARE fixed,
# small, closed server contracts (unlike the growing provider/source
# registries) — a click.Choice gives clean up-front validation and tab
# completion without pinning a moving target.
_SIMULATE_TARGET_CHOICES = click.Choice(
    ["data_store", "compute", "identity", "any"], case_sensitive=False,
)
_SIMULATE_SURFACE_CHOICES = click.Choice([
    "classification.data_stores", "classification.compute",
    "classification.identities", "coverage", "exclusions.collection",
    "exclusions.emission", "compliance.scope",
], case_sensitive=False)
_SUGGEST_DIMENSION_CHOICES = click.Choice(
    ["name", "account"], case_sensitive=False,
)
# The identity MFA selector is three-state by contract ("unknown" is not
# "off"), and the set is closed server-side — a Choice keeps a typo from
# reading as "no MFA constraint".
_MFA_CHOICES = click.Choice(["on", "off", "unknown"], case_sensitive=False)
# Risk bands partition the whole score space and criticality tiers are a
# fixed assign-side vocabulary, so both are closed sets like --kind is not.
# They get a Choice because the backend fails CLOSED on an unknown value:
# an unrecognized band contributes a FALSE predicate and a misspelled tier
# matches no row, so a typo would exit 0 with an empty result under a
# filter the user can see is applied — the worst of both answers.
_RISK_BAND_CHOICES = click.Choice(
    ["critical", "high", "medium", "low"], case_sensitive=False,
)
_TIER_CHOICES = _RISK_BAND_CHOICES
# Provider and CAASM-source values are deliberately NOT click.Choice lists:
# both are growing server-side registries (new providers/sources ship without
# a CLI release) and the server rejects unknown values with a clean error.


def _paging_options(f):
    f = click.option(
        "--limit", default=None, type=int,
        help="Page size (server clamps to 1000).",
    )(f)
    f = click.option(
        "--cursor", default=None,
        help="Keyset-pagination token (next_cursor from the previous page).",
    )(f)
    return f


def _selector_with_empty(values, include_empty: bool) -> list[str] | None:
    """Fold a "…or none of them" flag into a repeatable wire selector.

    Several dimensions express "not set" as the EMPTY value rather than
    as a separate parameter: an unowned finding, an unclassified
    criticality tier. That value rides the same repeatable selector, so
    "mine or nobody's" is one filter with two values. No selection at
    all returns None, so the request carries no constraint on the
    dimension (an empty list would narrow it to the not-set bucket).
    """
    out = list(values)
    if include_empty:
        out.append("")
    return out or None


def _iac_origin_option(f):
    return click.option("--has-iac-origin/--no-has-iac-origin", default=None,
                        help="Filter recorded IaC origin evidence. No recorded evidence does not prove no IaC exists; omit for no constraint.")(f)


def _finding_filter_options(f):
    """The findings worklist filter selectors (shared by list/facets).

    Click stacks decorators bottom-up, so the option that should show
    first in --help is applied last.
    """
    f = _iac_origin_option(f)
    f = click.option("--iac-attribution", "iac_attributions", multiple=True,
                     type=click.Choice(["attributed", "ambiguous", "none", "unknown"]),
                     help="IaC attribution verdict; repeat up to four times. Missing evidence is unknown, never safe.")(f)
    f = click.option(
        "-q", "--search", "q", default=None,
        help="Substring search over the findings.",
    )(f)
    f = click.option(
        "--grain", "grains", multiple=True,
        type=click.Choice(["package", "cve", "other"]),
        help="Which UNIT OF WORK a vulnerability finding states; "
             "repeatable (OR). 'package' = upgrade <pkg> on host X, "
             "closing N CVEs; 'cve' = one finding per CVE; 'other' = "
             "everything else, including the container-image and "
             "source-repository vulnerability lanes. UNLIKE every other "
             "filter here, OMITTING this is NOT 'no constraint': the "
             "default worklist leads with the package grain and EXCLUDES "
             "the per-CVE rollups a package finding already states pair "
             "for pair, so a pair is never counted twice. Pass "
             "--grain cve to reach every per-CVE finding, or both values "
             "for the union. The 'grain' facet always reports the full "
             "per-grain population, so you can see what the default holds "
             "back.",
    )(f)
    f = click.option(
        "--exploit-band", "exploit_bands", multiple=True,
        type=click.Choice(["kev_overdue", "kev_due", "exploit_likely",
                           "exploit_probable", "elevated", "baseline",
                           "none"]),
        help="Exploit-urgency band, most urgent first; repeatable (OR). "
             "KEV dominates EPSS; a KEV entry with no parseable due date "
             "bands kev_due, never kev_overdue. 'none' selects findings "
             "with no exploit signal at all.",
    )(f)
    f = click.option(
        "--resource-type", "resource_types", multiple=True,
        help="Filter by the resource type of the finding's subject; "
             "repeatable (OR). Takes the type token of the subject urn: "
             "compute_instance, container_image, data_store, kube_cluster, "
             "kube_workload, identity, project, network, dns_zone, "
             "endpoint, ... plus 'repository' (source-repository "
             "findings) and 'none' (no type). The vocabulary is open, so "
             "'cloudsec finding facets' lists the values present.",
    )(f)
    f = click.option(
        "--fix-state", "fix_states", multiple=True,
        type=click.Choice(["fix_available", "no_fix", "unknown"]),
        help="Fix availability; repeatable (OR). 'unknown' is a "
             "first-class value and NOT a synonym for no_fix — a fixed "
             "version nobody collected is not a fix that does not exist. "
             "'no_fix' is asserted only on a positive signal (a malicious "
             "package, or a VEX assertion that makes the fix moot).",
    )(f)
    f = click.option(
        "--image-urn", "image_urns", multiple=True,
        help="Filter to findings on a container image; repeatable (OR). "
             "Takes the FULL image urn as 'cloudsec image list' returns "
             "it, not a bare sha256: digest — a digest matches nothing "
             "and says so with an empty page. This is how you pivot from "
             "an image to its findings.",
    )(f)
    f = click.option(
        "--unassigned", is_flag=True, default=False,
        help="Include findings with no owner (the untriaged bucket); "
             "combines with --owner.",
    )(f)
    f = click.option(
        "--sla", "sla_states", multiple=True,
        help="Filter by remediation-SLA state; repeatable (OR): breached, "
             "due_soon, on_track, exempt (the finding is not open, so the "
             "clock does not report on it), none (no SLA clause covers it). "
             "There is no built-in default SLA, so every finding reads "
             "'none' until the org writes an 'sla' cloudsec_policy record.",
    )(f)
    f = click.option(
        "--owner", "owners", multiple=True,
        help="Filter by assigned owner; repeatable (OR). Use --unassigned "
             "for findings nobody owns.",
    )(f)
    f = click.option(
        "--kev/--no-kev", "kev", default=None,
        help="Only findings with (without) a KEV vulnerability.",
    )(f)
    f = click.option(
        "--reachable/--no-reachable", "reachable", default=None,
        help="Only findings on (non-)reachable resources.",
    )(f)
    f = click.option(
        "--source", "source", default=None,
        type=click.Choice(["hosted", "ingest", "other", "none", "both"]),
        help="Filter by WHICH SCANNER found it (the AppSec code lane's "
             "producer): 'hosted' = the scan LimaCharlie ran; 'ingest' = a "
             "document your own pipeline pushed ('cloudsec code ingest', or "
             "'cloudsec code scan --ingest'); 'other' = a producer that is "
             "neither, today the source control's own detectors; 'none' = no "
             "code provenance at all, which on a cloud estate is nearly every "
             "finding. 'both' (the default) applies no filter. Not a list — "
             "'both' is what a multi-value selection would mean. The server "
             "applies it inside the paged query, so 'finding facets' counts "
             "under it describe the same set the list returns; the 'source' "
             "facet's values sum to its total on an UNFILTERED read (like "
             "every dimension it excludes its own filter, while the total "
             "applies it).",
    )(f)
    f = click.option(
        "--repo", "repos", multiple=True,
        help="Filter to findings about a source repository, keyed "
             "'<owner>/<name>' as 'cloudsec code repos' returns it (a "
             "GitLab repository nested under a group/subgroup namespace "
             "carries that whole path, e.g. 'group/subgroup/name'); "
             "repeatable (OR). This is the AppSec code lane's selector — "
             "cloud findings have no repository, so any --repo excludes "
             "them, and an unknown repository returns nothing rather than "
             "everything.",
    )(f)
    f = click.option(
        "--account", "accounts", multiple=True,
        help="Filter by cloud account; repeatable (OR).",
    )(f)
    f = click.option(
        "--status", "statuses", multiple=True,
        help="Filter by status (open/resolved/accepted); repeatable (OR). "
             "'accepted' is a live risk acceptance (the risk remains, on purpose); "
             "'resolved' means mitigated or false-positive.",
    )(f)
    f = click.option(
        "--class", "finding_classes", multiple=True,
        help="Filter by finding class; repeatable (OR). Values: toxic_combination, "
             "public_exposure, ciem_risk, privilege_escalation, vulnerability, misconfig, "
             "malware, secret, scan_finding, coverage_gap, workload_coverage_gap, "
             "vuln_coverage_gap, authz_coverage_gap, device_posture, code_weakness, "
             "license_risk, eol_runtime, iac_drift, operational. See 'finding classes'.",
    )(f)
    f = click.option(
        "--severity", "severities", multiple=True,
        help="Filter by severity (CRITICAL/HIGH/MEDIUM/LOW/INFO); repeatable (OR).",
    )(f)
    return f


def _inventory_filter_options(f):
    """The inventory filter selectors (shared by list/export)."""
    f = _iac_origin_option(f)
    f = click.option(
        "--account-empty", "account_empty", is_flag=True, default=False,
        help="Select only resources that have no cloud account.",
    )(f)
    f = click.option(
        "--all-accounts", "all_accounts", is_flag=True, default=False,
        help="Span the whole estate. This is already the default and the flag is "
             "retained for compatibility.",
    )(f)
    f = click.option(
        "--source-urn", "source_urn", default=None,
        help="Exact match on a relationship's source endpoint, e.g. the identity "
             "holding a grant. Requires --type HasPermission, IsMemberOf or "
             "HasAppAccess. Unlike -q, excludes rows that target the identity and "
             "identities whose urn shares a prefix.",
    )(f)
    f = click.option(
        "-q", "--search", "q", default=None, help="Substring search.",
    )(f)
    f = click.option(
        "--region", default=None, help="Filter by region.",
    )(f)
    f = click.option(
        "--account", default=None, help="Filter by cloud account.",
    )(f)
    f = click.option(
        "--provider", default=None,
        help="Filter by the producing provider sweep (e.g. gcp, okta, google_workspace).",
    )(f)
    f = click.option(
        "--type", "resource_type", default=None, help="Filter by resource type.",
    )(f)
    return f


def _inventory_account_empty(account: str | None, all_accounts: bool,
                             account_empty: bool) -> bool | None:
    """Translate CLI account scope flags to the API's accountless-bucket selector.

    Inventory is estate-wide when no account selector is sent. Historically the CLI
    implemented ``--all-accounts`` by sending the deprecated
    ``account_unscoped=true`` selector; that parameter actually means account == '' and
    silently hid every cloud-account resource. Keep the old flag as a compatibility no-op
    and expose the real account-empty selection with an unambiguous name.
    """
    selected = int(bool(account)) + int(all_accounts) + int(account_empty)
    if selected > 1:
        raise click.UsageError(
            "--account, --all-accounts, and --account-empty are mutually exclusive."
        )
    return True if account_empty else None


def _identity_filter_options(f):
    """The merged-identity cross-filter (shared by ciem facets/identities).

    One decorator for both routes on purpose: a dimension that reaches
    the list and not the rail is how a facet count stops describing the
    list it annotates. The boolean flags are tri-state — omitted leaves
    the dimension unconstrained, which is not the same as pinning it
    false, which is why every one of them defaults to None rather than
    being an is_flag.
    """
    f = click.option(
        "-q", "--search", "q", default=None,
        help="Substring filter over the identity's urn/email/kind.",
    )(f)
    for opt, help_text in [
        ("--with-sensitive/--no-with-sensitive",
         "Holds (or not) at least one non-deny grant on a sensitive resource."),
        ("--dormant-90d/--no-dormant-90d",
         "No observed activity in 90 days (or some)."),
        ("--can-escalate/--no-can-escalate",
         "Can (or cannot) escalate its own privileges."),
        ("--crown-jewel/--no-crown-jewel",
         "Declared sensitive by the org's cloudsec_policy (or not) — the "
         "flag any matching rule sets, independent of whether that rule "
         "also assigned a tier (see --criticality)."),
        ("--disabled/--no-disabled", "Disabled (or enabled) identities."),
        ("--public/--no-public",
         "Public principals (allUsers / allAuthenticatedUsers and "
         "equivalents), or not."),
        ("--external/--no-external",
         "Outside (or inside) the org's own domains."),
        ("--admin/--no-admin", "Holds (or does not hold) an admin role."),
    ]:
        f = click.option(
            opt, default=None, help=f"{help_text} Omit for no constraint.",
        )(f)
    f = click.option(
        "--mfa", default=None, type=_MFA_CHOICES,
        help="MFA state: on | off | unknown. 'unknown' is everyone the "
             "question does not apply to (no IdP observation, or non-human) "
             "— it is NOT 'off'.",
    )(f)
    f = click.option(
        "--risk-band", "risk_bands", multiple=True, type=_RISK_BAND_CHOICES,
        help="Filter by risk band; repeatable (OR). The band token the rail "
             "renders, not a numeric range.",
    )(f)
    f = click.option(
        "--unclassified", "unclassified", is_flag=True, default=False,
        help="Include identities with no TIER assigned; combines with "
             "--criticality. Wider than --no-crown-jewel: a declared crown "
             "jewel whose policy rule sets no tier lands here too. The "
             "criticality facet does not count this bucket, so 'facets' "
             "cannot predict how many rows it returns.",
    )(f)
    f = click.option(
        "--criticality", "criticalities", multiple=True, type=_TIER_CHOICES,
        help="Filter by assigned criticality tier; repeatable (OR). The tier "
             "a cloudsec_policy rule assigned, which is a different column "
             "from the crown-jewel flag --crown-jewel reads. Use "
             "--unclassified for identities with no tier.",
    )(f)
    f = click.option(
        "--kind", "kinds", multiple=True,
        help="Filter by identity kind (user, service_account, group, "
             "ai_agent, ...); repeatable (OR).",
    )(f)
    f = click.option(
        "--region", "regions", multiple=True,
        help="Filter by region; repeatable (OR). Served from the projector's "
             "merged view — fails loudly on a tenant whose view is unbuilt.",
    )(f)
    f = click.option(
        "--account", "accounts", multiple=True,
        help="Filter by account/project; repeatable (OR). Served from the "
             "merged view, like --region.",
    )(f)
    f = click.option(
        "--source", "sources", multiple=True,
        help="Filter by producing sweep (okta, gcp, google_workspace, ...); "
             "repeatable (OR). Same dimension 'inventory list' calls "
             "--provider.",
    )(f)
    return f


def _data_store_filter_options(f):
    """The Data Security cross-filter (shared by data-security facets/stores).

    Shared for the same reason as the identity filter: the facet counts
    must describe the population the store list returns. The one value
    this cannot cover is the empty tier, which the facet pass skips.
    """
    f = click.option(
        "-q", "--search", "q", default=None,
        help="Substring filter over the store's name/urn.",
    )(f)
    f = click.option(
        "--public/--no-public", "exposure", default=None,
        help="The 'exposure' dimension: only publicly-exposed (or only "
             "non-public) stores. Omit for no constraint.",
    )(f)
    f = click.option(
        "--sensitive/--no-sensitive", "sensitivity", default=None,
        help="The 'sensitivity' dimension: only sensitive (or only "
             "non-sensitive) stores. Omit for no constraint.",
    )(f)
    f = click.option(
        "--data-class", "data_classes", multiple=True,
        help="Filter by content class (pii, secrets, ...); repeatable (OR).",
    )(f)
    f = click.option(
        "--unclassified", "unclassified", is_flag=True, default=False,
        help="Include stores with no criticality tier assigned; combines "
             "with --tier. The tier facet does not count this bucket, so "
             "'facets' cannot predict how many rows it returns.",
    )(f)
    f = click.option(
        "--tier", "tiers", multiple=True, type=_TIER_CHOICES,
        help="Filter by criticality tier; repeatable (OR). Use "
             "--unclassified for stores with no tier.",
    )(f)
    f = click.option(
        "--store-kind", "store_kinds", multiple=True,
        help="Filter by store kind (bucket, sql_instance, ...); "
             "repeatable (OR).",
    )(f)
    f = click.option(
        "--region", "regions", multiple=True,
        help="Filter by region; repeatable (OR).",
    )(f)
    f = click.option(
        "--account", "accounts", multiple=True,
        help="Filter by account/project; repeatable (OR).",
    )(f)
    f = click.option(
        "--provider", "providers", multiple=True,
        help="Filter by provider; repeatable (OR).",
    )(f)
    return f


def _sort_options(f):
    f = click.option(
        "--order", default=None, type=_ORDER_CHOICES,
        help="Sort order: desc (default) or asc.",
    )(f)
    f = click.option(
        "--sort", default=None,
        help="Sort key: lc_risk (default), severity, first_seen, or due_at. "
             "due_at is the one key that defaults to ASCENDING (soonest due "
             "first) and puts findings with no due date last, not out.",
    )(f)
    return f


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------

@click.group("cloudsec")
def group() -> None:
    """Cloud Security (CNAPP): findings, inventory, graph, compliance.

    Requires the org to be subscribed to the ext-cloud-security
    extension. Reads usually need 'cloudsec.get'; triage and most
    other writes need 'cloudsec.set'. AutoFix and remediation writes
    need 'cloudsec.respond', and IaC map status needs 'cloudsec.set'. Provider configs and policies
    are hive records (cloudsec_provider / cloudsec_policy hives).

    \b
    Subgroups / commands:
      entity              Pivot/resolve User/Host identifiers, cards and activity
      overview            Composed risk overview (score, top paths, trend)
      changes             Recent finding created/closed feed
      risk-trend          Risk-score history
      scan-status         Cloud-collection run status per provider
      topology            Pre-aggregated estate topology (exact at scale)
      free-tier           Free-tier standing and the limits that apply
      fleet overview      Multi-org fleet posture board (MSSP)
      remediation ...     Governed remediation runs and approval decisions
      finding ...         Findings worklist + triage (resolve, owner, ticket, causes, classes)
      attack-path list    Headline toxic-combination attack paths
      ciem ...            Identity access (public-access, facets, identities, identity)
      inventory ...       Cloud resource inventory
      data-security ...   DSPM data-store facets + store list
      resource get        Canonical record for any urn
      graph neighbors     1-hop graph expansion around a urn
      query ...           Graph queries (list pack, run)
      compliance ...      Live assessment + immutable runs, attestations,
                          drift events, exports, schedules
      chokepoint ...      Estate-wide chokepoints (list, dismiss, restore)
      resolve ...         Sensor <-> cloud asset resolution
      code ...            AppSec code lane (repos, status, sbom, PR checks)
      image ...           Container images (repos, list, get)
      azure ...           Azure scope containment evidence
      caasm ...           Third-party asset inventory, coverage, ingest
      provider ...        Credential preflight + coverage manifests
      policy ...          cloudsec_policy vocabulary + autocomplete
      simulate ...        Preview a policy matcher (resources, findings)
      export ...          CSV exports (findings, inventory, compliance, query)
    """


# ---------------------------------------------------------------------------
# Top-level reads
# ---------------------------------------------------------------------------

@group.command("overview")
@click.option("--trend-days", default=None, type=int, help="Days of score trend to include (default 30).")
@pass_context
def overview(ctx, trend_days) -> None:
    """Composed risk overview for the org.

    \b
    Example:
      limacharlie cloudsec overview --trend-days 90
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_overview(trend_days=trend_days))


@group.command("changes")
@click.option("--limit", default=None, type=int, help="Max change events (default 50).")
@pass_context
def changes(ctx, limit) -> None:
    """Recent finding lifecycle changes (created/closed), newest first.

    \b
    Example:
      limacharlie cloudsec changes --limit 100
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_changes(limit=limit))


@group.command("risk-trend")
@click.option("--trend-days", default=None, type=int, help="Days of score trend to include (default 30).")
@pass_context
def risk_trend(ctx, trend_days) -> None:
    """The org's risk-score history, oldest first.

    \b
    Example:
      limacharlie cloudsec risk-trend --trend-days 90
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_risk_trend(trend_days=trend_days))


@group.command("scan-status")
@click.option("--provider", default=None,
              help="Provider (e.g. gcp, aws, azure, oci, okta, entra, "
                   "google_workspace, 1password, cloudflare, auth0, github, "
                   "gitlab, bitbucket, openai, anthropic, limacharlie, "
                   "servicenow, crowdstrike, sentinelone, sap_btp); "
                   "validated server-side; default gcp.")
@pass_context
def scan_status(ctx, provider) -> None:
    """Cloud-collection run status for a provider.

    \b
    Example:
      limacharlie cloudsec scan-status --provider aws
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_scan_status(provider=provider))


@group.command("topology")
@pass_context
def topology(ctx) -> None:
    """Pre-aggregated estate topology (exact at any scale).

    \b
    Example:
      limacharlie cloudsec topology
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_topology())


@group.command("free-tier")
@pass_context
def free_tier(ctx) -> None:
    """Free-tier standing and the limits that apply to the org.

    \b
    Example:
      limacharlie cloudsec free-tier
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_free_tier())


# ---------------------------------------------------------------------------
# code subgroup (AppSec code lane)
# ---------------------------------------------------------------------------

@group.group("code")
def code_group() -> None:
    """AppSec code lane: repositories, scan status, SBOM export, connection
    capabilities, the dependency-upgrade queue, and the developer-facing
    pull-request check.

    The lane scans a connected source-control organization's repositories
    and emits findings into the same worklist the cloud collectors feed,
    so the findings themselves are read with 'cloudsec finding list
    --repo <owner>/<name>'. The commands here are the repository-shaped
    views and triggers that worklist cannot give you: repos, status,
    capabilities, fixes, sbom, scan, rescan, autofix, ingest, pr-check
    and webhook, plus iac-map, provenance, impact and coverage.

    Container images are their own inventory — see 'cloudsec image'.
    """


@code_group.command("repos")
@click.option("-q", "--search", "q", default=None,
              help="Substring over the repository key and urn.")
@click.option("--with-findings/--without-findings", "has_findings", default=None,
              help="Only repositories that do (or do not) have at least one "
                   "OPEN finding. Omit for no constraint — note that "
                   "--without-findings is a real selection, not 'no filter'.")
@click.option("--provider", default=None,
              help="Source-control provider (e.g. github). Omit for all.")
@click.option("--all", "walk_all", is_flag=True, default=False,
              help="Follow the cursor and return EVERY matching repository "
                   "instead of one page. Filtered pages can be short without "
                   "being last, so this is the safe way to get a full list.")
@click.option("--cursor", default=None, help="next_cursor from the previous page.")
@click.option("--limit", default=None, type=int, help="Page size (default 100, server cap 500).")
@pass_context
def code_repos(ctx, q, has_findings, provider, walk_all, cursor, limit) -> None:
    """List the org's repositories with their scan state and finding counts.

    Each row carries 'repo' (the '<owner>/<name>' key the other code
    commands take), the connector's view of the repository, the code-scan
    state, and the OPEN finding rollup.

    'scan_status' is scanned, partial or unknown. 'partial' means the scan
    tripped a limit, so the finding set is INCOMPLETE — not a clean bill.
    'unknown' means this view has no scan state for the repository and says
    so rather than guessing; 'cloudsec code status' is the authoritative
    view of the run.

    \b
    Examples:
      limacharlie cloudsec code repos
      limacharlie cloudsec code repos --with-findings --all
      limacharlie cloudsec code repos -q appsec-fixtures
    """
    cs = _get_cloudsec(ctx)
    if walk_all:
        repos = list(cs.iter_code_repos(
            q=q, has_findings=has_findings, provider=provider, limit=limit))
        _output(ctx, {"repos": repos, "next_cursor": ""})
        return
    _output(ctx, cs.list_code_repos(
        q=q, has_findings=has_findings, provider=provider,
        cursor=cursor, limit=limit,
    ))


@code_group.command("status")
@pass_context
def code_status(ctx) -> None:
    """Code-lane run status per source-control connection, plus totals.

    An empty 'code' list means the lane has never run in this org. It does
    NOT mean the lane is off — that is the org's code_scanning
    cloudsec_policy record, not this call.

    \b
    Example:
      limacharlie cloudsec code status
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_code_status())


@code_group.command("capabilities")
@click.option("--repo", default=None,
              help="Narrow each owning connection's answer to this repository "
                   "('<owner>/<name>' as 'code repos' returns it). Other "
                   "connections remain listed unchanged.")
@pass_context
def code_capabilities(ctx, repo) -> None:
    """What each source-control connection may actually DO: scanning, PR
    checks, PR comments, dependency AutoFix.

    GitHub connections are always reported. GitLab.com and Bitbucket Cloud
    connections appear when their workflow support is enabled in this
    deployment; absence does not mean repository scanning is off. Use
    'cloudsec provider manifest' to inspect collection coverage.

    A capability of 'available' means the control MAY be offered, not that
    it fires on its own: 'pr_checks' reading 'available' says the
    connection COULD publish a check run, not that anything is wired to
    trigger one.

    \b
    Examples:
      limacharlie cloudsec code capabilities
      limacharlie cloudsec code capabilities --repo acme/api
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_code_capabilities(repo=repo))


@code_group.command("fixes")
@click.option("--all", "walk_all", is_flag=True, default=False,
              help="Follow all available pages; preserves the server total and "
                   "reports truncation if paging stops before that total.")
@click.option("--cursor", default=None,
              help="Opaque pagination token (next_cursor from the previous page).")
@click.option("--limit", default=None, type=int,
              help="Page size (backend default 5, max 20 — a larger ask is "
                   "reduced to that; NOT the 1000-row cap other paged "
                   "cloudsec commands share).")
@pass_context
def code_fixes(ctx, walk_all, cursor, limit) -> None:
    """The dependency-upgrade queue: open SCA findings grouped by the single
    package upgrade that would close them, ranked by leverage.

    Each entry names the package, the version that fixes it, how many
    findings and repositories it closes, and a
    'representative_finding_id' usable with 'cloudsec code autofix'.
    Use 'cause_key' with 'cloudsec finding list --cause <cause_key>' to
    drill down to the findings for one upgrade.

    \b
    Examples:
      limacharlie cloudsec code fixes
      limacharlie cloudsec code fixes --limit 20
      limacharlie cloudsec code fixes --all
    """
    cs = _get_cloudsec(ctx)
    if walk_all:
        fixes = []
        page_cursor = cursor
        seen = set()
        while True:
            page = cs.get_code_fixes(cursor=page_cursor, limit=limit)
            fixes.extend(page.get("fixes", []))
            page_cursor = page.get("next_cursor") or ""
            if not page_cursor:
                break
            if page_cursor in seen:
                raise click.ClickException("the API repeated a fix cursor; the walk is incomplete")
            seen.add(page_cursor)
        result = dict(page, fixes=fixes, next_cursor="")
        # A cursor walk is not a snapshot: missing totals or a resumed walk
        # cannot establish that the entire queue was read.
        total = page.get("distinct")
        result["truncated"] = bool(cursor) or not isinstance(total, int) or total > len(fixes)
        _output(ctx, result)
        return
    _output(ctx, cs.get_code_fixes(cursor=cursor, limit=limit))


@code_group.command("sbom")
@click.option("--repo", required=True,
              help="Repository key '<owner>/<name>' as 'code repos' returns it.")
@click.option("--provider", default=None,
              help="Source-control provider the key belongs to (default github).")
@click.option("-o", "--output", "output_path", default=None,
              help="Download the SBOM document to this path (gzipped "
                   "CycloneDX). Omit to print the signed link and its "
                   "metadata instead.")
@pass_context
def code_sbom(ctx, repo, provider, output_path) -> None:
    """Get a repository's SBOM: the signed link, or the document itself.

    A repository with no SBOM yet is not an error — the command reports the
    reason (the first scan has not completed, or the lane is not enabled in
    this datacenter) and exits non-zero only when -o was requested, since
    there is then nothing to write.

    The link is short-lived and leaves the API's auth boundary, so fetch it
    promptly and do not store it.

    \b
    Examples:
      limacharlie cloudsec code sbom --repo acme/api
      limacharlie cloudsec code sbom --repo acme/api -o api-sbom.json.gz
    """
    cs = _get_cloudsec(ctx)
    if not output_path:
        _output(ctx, cs.get_code_sbom(repo, provider=provider))
        return
    body = cs.download_code_sbom(repo, provider=provider)
    if body is None:
        # Report WHY, from the same response the download consulted, rather
        # than writing an empty file that looks like an SBOM of nothing.
        resp = cs.get_code_sbom(repo, provider=provider)
        raise click.ClickException(
            "no SBOM available for %s (%s)"
            % (repo, resp.get("reason") or "unknown reason"))
    with open(output_path, "wb") as f:
        f.write(body)
    _output(ctx, {"repo": repo, "written": output_path, "size_bytes": len(body)})


@code_group.command("rescan")
@click.argument("repo")
@click.option("--ref", default=None,
              help="The git ref a push landed on (refs/heads/main). Optional "
                   "— the lane scans the default branch either way, and a ref "
                   "naming another branch is declined because scanning again "
                   "would re-report the same commit.")
@click.option("--provider", default=None,
              help="Source-control provider the repository belongs to "
                   "(default github).")
@pass_context
def code_rescan(ctx, repo, ref, provider) -> None:
    """Rescan ONE repository now instead of waiting for its schedule.

    REPO is '<owner>/<name>', the bare repository name, or its urn.

    This is the manual door onto the trigger a push webhook takes. It
    ACCEPTS and returns — the scan runs for minutes in a sandbox — and it is
    debounced per repository ('debounce_seconds' in the response: a burst
    collapses into one scan).

    'accepted' does NOT mean a scan will run. Each of these is a quiet
    no-op: a repository outside the org's code_scanning policy scope, one
    over the free-tier quota or the per-connection daily cap, one in a
    failure backoff, or a connection whose collection is paused right then.
    Read the outcome per repository with 'cloudsec code repos', not from
    this response and not from 'cloudsec code status' — that row is the
    estate pass's, and a one-repository run deliberately does not touch it.

    \b
    Examples:
      limacharlie cloudsec code rescan acme/api
      limacharlie cloudsec code rescan api --ref refs/heads/main
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.rescan_code_repo(repo, ref=ref, provider=provider))

@code_group.command("pr-check")
@click.argument("repo")
@click.option("--pr", required=True, type=int,
              help="The pull-request number.")
@click.option("--base-sha", default=None,
              help="Full base commit id. Required for GitHub; optional for GitLab.com and Bitbucket Cloud. The provider resolves the authoritative base.")
@click.option("--head-sha", required=True,
              help="The FULL commit id of the head. A branch or tag name is "
                   "refused: the check is published ON the commit, and a ref "
                   "would let it be attached to a commit nobody proposed.")
@click.option("--action", required=True,
              type=click.Choice(["opened", "synchronize", "reopened", "edited"]),
              help="The webhook action. Required: the collection host checks "
                   "membership of this closed set with no empty-string "
                   "exemption, so a request carrying no action is refused "
                   "unconditionally. Every other pull-request event leaves "
                   "what the pull request introduces untouched and is refused "
                   "too. A CI job with no webhook to quote should send "
                   "'synchronize', which is what a push to an open pull "
                   "request is.")
@click.option("--prev-base-sha", default=None,
              help="REQUIRED with --action edited: the full commit id the "
                   "pull request was based on before the edit (the webhook's "
                   "changes.base.sha.from).")
@click.option("--base-ref", default=None,
              help="Optional branch the pull request targets.")
@click.option("--head-ref", default=None,
              help="Optional branch the pull request comes from.")
@click.option("--provider", default=None,
              help="Source-control provider (default github).")
@pass_context
def code_pr_check(ctx, repo, pr, base_sha, head_sha, action, prev_base_sha,
                  base_ref, head_ref, provider) -> None:
    """Ask the code lane what a pull request INTRODUCES, as a check run.

    REPO is '<owner>/<name>', the bare repository name, or its urn.

    The lane scans the pull request's base and head and publishes a provider
    check on the head commit reporting only what is NEW in it; the
    repository's own findings stay on 'cloudsec code repos'. Its normal
    caller is the shipped D&R rule on the org's source-control webhook —
    this is the same door for a CI job.

    The pull request is READ FROM THE PROVIDER before anything is scanned
    and what it says wins: the check is published only when the pull
    request is open, belongs to this repository, and its head commit is
    the --head-sha you sent.

    '--action edited' is in the set for ONE of the things a provider
    reports with it: a pull request RETARGETED at a different base branch,
    which changes the diff under review without pushing a commit. A title
    or body change is reported the same way and changes nothing, so
    --prev-base-sha is what tells them apart. It is evidence, never a scan
    input: the check is refused if the base did not actually move, so an
    editing spree costs no scan.

    'accepted' means QUEUED, never that a check will appear. It is
    debounced per pull request ('debounce_seconds': a push of several
    commits becomes one check), and each of these is a quiet no-op: a
    connection whose GitHub App lacks Checks and Pull requests write
    ('cloudsec code capabilities' names the missing permission), a
    repository outside the code_scanning policy scope or with pr_checks
    off, one over the free-tier quota, a connection that has spent its
    daily write budget, or a connection paused right then. A scan that
    cannot complete publishes a NEUTRAL check run, never a failure.

    \b
    Examples:
      limacharlie cloudsec code pr-check acme/api --pr 42 \\
        --base-sha 1111111111111111111111111111111111111111 \\
        --head-sha 2222222222222222222222222222222222222222 --action synchronize
      limacharlie cloudsec code pr-check acme/api --pr 42 --action edited \\
        --base-sha <new-base> --head-sha <head> --prev-base-sha <old-base>
    """
    selected_provider = (provider or "github").strip().lower()
    if selected_provider not in ("gitlab", "bitbucket") and not base_sha:
        raise click.UsageError("--base-sha is required for GitHub pull-request checks")
    if selected_provider in ("gitlab", "bitbucket") and action == "edited":
        raise click.UsageError("--action edited is GitHub-only")
    if action == "edited" and not prev_base_sha:
        raise click.UsageError(
            "--action edited needs --prev-base-sha: an edited pull request is "
            "checked only when it retargeted its base branch, and a title or "
            "body change is reported with the same action. Pass the webhook's "
            "changes.base.sha.from.",
        )
    if prev_base_sha and action != "edited":
        raise click.UsageError(
            "--prev-base-sha is only meaningful with --action edited.",
        )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.check_pull_request(
        repo, pr, base_sha, head_sha, action,
        prev_base_sha=prev_base_sha,
        base_ref=base_ref, head_ref=head_ref, provider=provider,
    ))


@code_group.command("webhook")
@click.option("--connection", required=True,
              help="The cloudsec_provider hive record name of a GitHub "
                   "connection.")
@click.option("--url", required=True,
              help="The adapter's hook url: "
                   "https://<this org's hooks domain>/<oid>/"
                   "github-code-webhook-<connection>/<url secret> — the "
                   "adapter's own name, whose 'github-code-webhook-' PREFIX "
                   "is what the server enforces on that segment. The hooks "
                   "domain is the 'url.hooks' value of 'limacharlie org "
                   "url', always under .hook.limacharlie.io. https only, no "
                   "credentials, port, query or fragment.")
@click.option("--secret", required=True,
              help="The webhook signing secret the adapter verifies "
                   "(X-Hub-Signature-256): 20 to 256 characters, no whitespace "
                   "and no control characters. Never logged or echoed back.")
@pass_context
def code_webhook(ctx, connection, url, secret) -> None:
    """Point a GitHub connection's App webhook at this org's adapter.

    Push rescans and pull-request checks are driven by the GitHub App's
    OWN webhook — one per App, covering every repository the App is
    installed on. A connection whose App has no webhook, or one pointing
    elsewhere, is repaired here.

    The url rule is narrow on purpose: a caller who could name any url
    could redirect an org's source-control event stream, and the secret
    needed to accept it, to a server they control. Neither the url nor the
    secret is ever returned or logged.

    Returns the connection's RE-DETECTED webhook status. A SUCCESSFUL call
    can still report state 'unavailable' with reason 'missing_events':
    event subscriptions (Push, Pull request) cannot be changed through the
    API, so an org owner has to tick them in the App's settings. The same
    is true of an App whose webhook is not Active — GitHub's API cannot
    create one, so that refusal ('webhook_not_active') also needs a human.

    A timeout ('reason': 'timeout') MAY STILL HAVE BEEN APPLIED — re-read
    the status with 'cloudsec code capabilities' rather than retrying
    blindly. 'host_unavailable' is transient and safe to retry; the write
    is idempotent.

    \b
    Example:
      limacharlie cloudsec code webhook --connection my-github \\
        --url "https://<domain>/<oid>/github-code-webhook-my-github/<secret>" \\
        --secret "$WEBHOOK_SECRET"
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.configure_code_webhook(connection, url, secret))


@code_group.command("autofix")
@click.argument("finding_id")
@click.option("--repo", default=None,
              help="Repository hint, validated by the gateway (no whitespace, "
                   "bounded length). It is NOT forwarded: the repository is "
                   "resolved from the finding itself, and the response reports "
                   "the repository the run actually targets.")
@click.option("--provider", default=None,
              help="Provider hint, validated but not forwarded; the finding "
                   "decides the provider.")
@pass_context
def code_autofix(ctx, finding_id, repo, provider) -> None:
    """Open a pull request fixing a dependency finding.

    FINDING_ID is the id of an open dependency (SCA) finding, as 'cloudsec
    finding list' returns it. Supported ecosystems: npm, pip, go and maven.

    The finding id is the only input that decides anything: the backend
    resolves it against the dependency rows ITS OWN scan produced and raises
    that package to that advisory's fixed version. There is deliberately no
    way to name a package or a version here.

    Requires cloudsec.respond; cloudsec.set alone gets missing_permission.
    A click creates a remediation run with you as requester and approver.
    'accepted' means the run exists, not that a pull request does. Use the
    returned run_id with 'cloudsec remediation get' to follow its result.
    Refused before a run exists: 404 'finding_not_found', 503 'disabled'
    (remediation off) or 'unavailable' (retryable), 422 'action_unavailable',
    429 'capacity' (active-run limit) or the per-identity request quota.
    A run that cannot open a pull request ends 'failed' with a closed
    'failure_reason', for example 'write_app_not_configured',
    'write_app_lacks_contents', 'finding_not_autofixable',
    'repository_not_connected', 'autofix_pr_already_open' or
    'autofix_budget_exhausted'; read it with 'cloudsec remediation get'.
    A major-version raise is proposed, never silent: the finding's code block
    carries 'autofix_major_upgrade' with 'autofix_from_line' and
    'autofix_to_line' before you ask, the pull request title says
    '(major upgrade)', and the run's change.upgrade records the same verdict.
    A merged PR
    with no recorded deployment scope ends 'pr_merged_unverifiable'; a PR
    closed without merge ends 'pr_closed'. Neither means verified.

    Lockfiles: npm lockfiles (package-lock.json, npm-shrinkwrap.json,
    yarn.lock and pnpm-lock.yaml) are updated when supported. An unsupported
    yarn or pnpm rewrite is refused before a job runs. A package-lock that
    cannot be updated (for example with autofix_registry_access false) is
    flagged lockfile_stale with the command to run. For go, go.sum is updated
    from verified checksum-database entries; a missing or uncompletable go.sum
    refuses the fix. Review the PR's recorded outcome and limitations.

    \b
    Examples:
      limacharlie cloudsec code autofix fnd_2290bab86c1b4d0374d1e2666f64aeca
      limacharlie cloudsec code autofix fnd_2290... --repo acme/api
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.autofix_code_finding(finding_id, repo=repo, provider=provider))

@code_group.command("ingest")
@click.option("--repo", required=True,
              help="Repository key as 'code repos' returns it. GitLab keys keep the full "
                   "namespace (group/subgroup/name) and need --provider gitlab; GitHub "
                   "and Bitbucket need a flat <owner>/<name>.")
@click.option("--source", required=True,
              type=click.Choice(["sarif", "cyclonedx", "report"]),
              help="Format of the document: a SARIF results file, a CycloneDX "
                   "bill of materials, or the LimaCharlie scanner's own "
                   "lc-code-report/v1 document.")
@click.option("-f", "--file", "file_path", required=True,
              help="Path to the document: at most 20 MiB on the wire and 64 MiB decompressed. A '.gz' file is sent compressed.")
@click.option("--commit", default=None,
              help="The revision the document describes. Recorded, not verified.")
@click.option("--ref", default=None,
              help="The branch or tag the document describes. Only the default branch "
                   "updates repository findings; omit this for a connected repository "
                   "without a stored default branch.")
@click.option("--default-branch", "default_branch", default=None,
              help="The repository's shipping branch. Send it with an explicit branch "
                   "ref for a repository created through ingest; on a connected "
                   "repository, an explicit ref alone cannot establish the default.")
@click.option("--provider", default=None,
              help="Source-control provider the key belongs to (default github).")
@click.option("--scanner-succeeded/--scanner-failed", "scanner_succeeded", default=None,
              help="SARIF only: record in the document whether the scanner that produced "
                   "it ran to completion. A SARIF closes findings it previously reported "
                   "ONLY if it says its run succeeded, and Trivy does not write that field "
                   "at all — so without this a Trivy push never closes anything. Pass "
                   "--scanner-succeeded when your scan step exited 0. A run that already "
                   "states its own result is left alone. It does not help a secret scanner: "
                   "credential findings are never ingested from any pushed document.")
@pass_context
def code_ingest(ctx, repo, source, file_path, commit, ref, default_branch, provider,
                scanner_succeeded) -> None:
    """Push scan results your own pipeline produced for one repository.

    Findings are deduplicated against the hosted scan by IDENTITY, so
    pushing something the hosted scanner also found updates it rather than
    duplicating it, and re-pushing an identical document writes nothing.

    The repository does not have to be one LimaCharlie collects. Pushing for
    a repository no connected source-control organization covers creates it,
    carrying only what the push vouches for, and 'cloudsec code repos' shows
    it with source 'ingest' (and 'both' once a connection collects it too).
    Such a repository counts against the free tier's repository quota exactly
    like a collected one, and is removed with its findings if it goes a month
    with no push that moves its commit. It must still be selected by an
    enabled code_scanning policy.

    Two things in the response are worth reading rather than skimming.
    'notes' lists what the FORMAT could not carry — 'secrets_not_ingestable'
    means credential findings were deliberately dropped, because a pushed
    document cannot carry the keyed digest a secret is identified by and the
    plaintext is never accepted. And 'closed' counts findings THIS source
    previously reported and no longer does; a pushed document can never
    close what the hosted scanner found.

    WHEN A SARIF CLOSES NOTHING, THIS IS USUALLY WHY. A pushed SARIF is
    treated as an authoritative enumeration — one whose missing findings mean
    "fixed" rather than "not looked for" — only when the document says its
    run succeeded, in SARIF's own 'invocations[].executionSuccessful'. A scan
    step with a broken config still emits the tool's whole rule catalogue and
    zero results, and believing that would resolve real vulnerabilities. Trivy
    does not write the field at all, so pass --scanner-succeeded when your
    scan step exited 0 and the CLI records it for you. You will see
    'sarif_no_invocation_evidence' in 'notes' when it is missing, and
    'sarif_execution_unsuccessful' when the document says the run failed. The
    'report' source states its coverage directly and needs none of this.

    THE FLAG DOES NOT HELP A SECRET SCANNER. Credential findings are never
    ingested from a pushed document in any format — 'secrets_not_ingestable'
    in 'notes' — because the format cannot carry the keyed digest a secret is
    identified by and the matched value is never accepted. A gitleaks SARIF
    therefore creates no findings to close, with or without this flag; use
    the hosted scan's secrets scanner for that class.

    \b
    Examples:
      limacharlie cloudsec code ingest --repo acme/api --source sarif -f trivy.sarif \\
          --scanner-succeeded
      limacharlie cloudsec code ingest --repo acme/api --source report -f report.json.gz \\
          --commit "$GITHUB_SHA"
    """
    with open(file_path, "rb") as f:
        document = f.read()
    on_disk = len(document)
    if scanner_succeeded is not None:
        if source != "sarif":
            raise click.ClickException(
                "--scanner-succeeded/--scanner-failed applies to --source sarif only. A "
                "'report' document states its own coverage, and a CycloneDX bill of "
                "materials makes no claim about a scan having run.")
        document, stamped, runs = _stamp_sarif_execution(document, scanner_succeeded)
        if stamped == 0:
            # Three different nothings, and saying the wrong one sends the operator the
            # wrong way — "already stated" reads as reassurance, and it is the wrong
            # reassurance for a document that simply has no runs to stamp.
            click.echo(
                "note: %s has no runs, so there was nothing to record." % (file_path,)
                if runs == 0 else
                "note: every run in %s already states its own execution result; "
                "the flag changed nothing." % (file_path,), err=True)
    if len(document) > MAX_CODE_INGEST_BYTES:
        # Refused here, with the size, rather than as a gateway error about a request body.
        # When the stamp is what pushed it over, say THAT: telling somebody to narrow a scan
        # that was under the limit before we rewrote it sends them after the wrong problem.
        if on_disk <= MAX_CODE_INGEST_BYTES:
            raise click.ClickException(
                "%s is %d bytes on disk, under the %d limit, but recording the scanner "
                "result re-serialized it to %d. Push it without "
                "--scanner-succeeded/--scanner-failed and add "
                "\"invocations\":[{\"executionSuccessful\":true}] to each run yourself, or "
                "narrow the scan." % (file_path, on_disk, MAX_CODE_INGEST_BYTES, len(document)))
        raise click.ClickException(
            "%s is %d bytes; the ingest limit is %d. Narrow the scan, or push the "
            "sections separately." % (file_path, on_disk, MAX_CODE_INGEST_BYTES))
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.ingest_code_results(
        repo, source, document, commit=commit, ref=ref,
        default_branch=default_branch, provider=provider))


@code_group.group("provenance")
def code_provenance_group():
    """Push and inspect immutable build provenance."""


@code_provenance_group.command("push")
@click.option("--file", "-f", "file_path", required=True, type=click.Path(exists=True, dir_okay=False), help="LC/SLSA/Sigstore JSON document, at most 1 MiB; 60 uploads/minute per identity, with bounded 429 backoff.")
@click.pass_context
def code_provenance_push(ctx, file_path):
    """Push a CI-produced document; the server assigns trust and tenant identity."""
    with open(file_path, "rb") as stream:
        document = stream.read((1 << 20) + 1)
    if not document or len(document) > 1 << 20:
        raise click.ClickException("provenance document must be between 1 byte and 1 MiB")
    _output(ctx, _get_cloudsec(ctx).push_code_provenance(document))


@code_provenance_group.command("list")
@click.option("--repo-urn", help="Canonical repository URN in this organization.")
@click.option("--commit", help="Full hexadecimal source commit.")
@click.option("--digest", help="OCI sha256 artifact digest.")
@click.option("--cursor", help="Opaque next-page cursor.")
@click.pass_context
def code_provenance_list(ctx, repo_urn, commit, digest, cursor):
    """Read attestations; filtered-out conflicts still resolve to unknown."""
    _output(ctx, _get_cloudsec(ctx).list_code_provenance(
        repo_urn=repo_urn, commit=commit, digest=digest, cursor=cursor))


@code_group.command("impact")
@click.option("--repo-urn", default=None, help="Canonical repository URN in this organization.")
@click.option("--commit", default=None, help="Full hexadecimal commit (with --repo-urn).")
@click.option("--finding-id", default=None, help="One IaC code finding id instead of a repository.")
@pass_context
def code_impact(ctx, repo_urn, commit, finding_id) -> None:
    """Show which live resources a repository's infrastructure code touches.

    Anything the server could not fully establish is 'partial' with a closed
    reason, never "no impact". Exposure, privilege and sensitivity are positive
    facts: 'not_established' does not mean safe.

    \b
    Examples:
      limacharlie cloudsec code impact --repo-urn lcrn:1:<oid>:github:... --commit <sha>
      limacharlie cloudsec code impact --finding-id fnd_0123...
    """
    try:
        _output(ctx, _get_cloudsec(ctx).get_code_impact(repo_urn=repo_urn, commit=commit, finding_id=finding_id))
    except ValueError as e:
        raise click.UsageError(str(e)) from None


@code_group.command("coverage")
@click.option("--summary", is_flag=True, default=False,
              help="Print one row per metric: counts, the percentage only when it may "
                   "be shown, and otherwise the reason and next action.")
@pass_context
def code_coverage(ctx, summary) -> None:
    """Show Code Security coverage with explicit denominators.

    Every metric is listed. An unmeasured metric has no numbers at all, never
    0 of 0. A percentage appears only for a complete, fresh, untruncated count
    with a positive denominator; otherwise the counts are shown with the reason
    and what to do next.

    \b
    Examples:
      limacharlie cloudsec code coverage
      limacharlie cloudsec code coverage --summary
    """
    response = _get_cloudsec(ctx).get_code_coverage()
    if summary:
        _output(ctx, {"coverage": coverage_summary(response), "reason": (response or {}).get("reason", "")})
    else:
        _output(ctx, response)


@code_group.command("scan")
@click.argument("path", type=click.Path(exists=True, file_okay=False), default=".")
@click.option("--repo", default=None,
              help="Repository key '<owner>/<name>' to attribute the results to. "
                   "Required with --ingest; inferred from the checkout's git "
                   "origin when it can be.")
@click.option("--commit", default=None,
              help="The revision scanned. Read from the checkout when omitted.")
@click.option("--ingest/--no-ingest", "do_ingest", default=False,
              help="Push the report to LimaCharlie when the scan finishes.")
@click.option("--image", "image", default=None,
              help="Scanner image to run. The default requires registry access; use an image you can pull or --binary.")
@click.option("--binary", "binary", default=None,
              help="Run this scanner-agent binary instead of the container.")
@click.option("-o", "--output", "output_path", default=None,
              help="Write the report here (default: a temporary file).")
@click.option("--scanners", default="sca,iac,licenses",
              help="Comma-separated scanners to run. 'secrets' is OFF by default "
                   "on purpose — see the command help.")
@click.option("--timeout", "timeout_s", default=1800, show_default=True,
              help="Seconds to allow the scan.")
@click.option("--db-repo", "db_repo", default=DEFAULT_TRIVY_DB_REPO, show_default=True,
              help="Vulnerability database to scan against.")
@click.option("--java-db-repo", "java_db_repo", default=DEFAULT_TRIVY_JAVA_DB_REPO,
              show_default=True, help="Java artifact index to resolve jars against.")
@click.option("--checks-repo", "checks_repo", default=None,
              help="Infrastructure-checks bundle. Omit to use the checks compiled into "
                   "the scanner, which is what a local scan normally wants.")
@click.option("--ref", default=None, help="The branch or tag scanned, for context.")
@click.option("--default-branch", default=None,
              help="Shipping branch for ingest-created repositories. Inferred from local "
                   "origin HEAD when available; otherwise supply it with an explicit "
                   "branch --ref for a new repository. No branch name is guessed.")
@click.option("--provider", default=None,
              help="Source-control provider. Inferred from origin host (github.com, "
                   "gitlab.com or bitbucket.org); ingestion requires an explicit "
                   "provider for other hosts or no origin.")
@click.option("--rules-file", "rules_file", default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="Run the sast scanner with this rule set document "
                   "({\"version\":1,\"records\":[...]}) instead of LimaCharlie's default "
                   "rules. Needs sast in --scanners.")
@click.option("--org-rules", "org_rules", is_flag=True, default=False,
              help="Run the sast scanner with this org's enabled cloudsec_code_rule "
                   "records (what a hosted scan runs) instead of LimaCharlie's default "
                   "rules. Needs sast in --scanners.")
@pass_context
def code_scan(ctx, path, repo, commit, do_ingest, image, binary,
              output_path, scanners, timeout_s, db_repo, java_db_repo,
              checks_repo, ref, default_branch, provider, rules_file, org_rules) -> None:
    """Scan a local checkout with the LimaCharlie code scanner.

    Runs the scanner over PATH (default: the current directory) and writes a
    lc-code-report/v1 document. With --ingest the report is pushed to this org, where
    it lands on exactly the rows a hosted scan of the same repository would
    write — the report format is loss-free, so the identities match and
    nothing is duplicated.

    The scanner runs in a container by default; --binary runs an already
    installed scanner-agent instead. The default image requires registry
    access; supply --image with an accessible scanner image or --binary
    if you cannot pull it. Nothing about the checkout leaves your
    machine except the report.

    STATIC ANALYSIS RULES. The scanner has no rules of its own. When sast is
    in --scanners it runs LimaCharlie's default rule set unless you pass
    --rules-file PATH (a rule set document) or --org-rules (this org's
    enabled cloudsec_code_rule records, the rules a hosted scan runs); give
    at most one. A custom --image or --binary must be scanner v0.16.0 or
    newer to run sast: older scanners reject the rule flags.

    SECRET SCANNING IS OFF BY DEFAULT and turning it on here is usually not
    what you want. A secret's identity in this pipeline is a digest keyed by
    a deployment-side salt this command does not have, so locally-found
    credentials would not dedupe against the hosted scan's, and the ingest
    refuses them for the same reason. Use the hosted lane for secrets.

    \b
    Examples:
      limacharlie cloudsec code scan -o report.json.gz
      limacharlie cloudsec code scan ~/src/api --repo acme/api --ingest \\
          --commit "$(git -C ~/src/api rev-parse HEAD)"
      limacharlie cloudsec code scan --scanners sca,sast -o report.json.gz
      limacharlie cloudsec code scan --scanners sast --org-rules -o report.json.gz
      limacharlie cloudsec code scan --scanners sast --rules-file rules.json \\
          -o report.json.gz
    """
    root = os.path.abspath(path)
    if commit is None:
        commit = _git_head(root)
    if repo is None:
        repo = _git_repo_key(root)
    if do_ingest and not repo:
        raise click.ClickException(
            "--ingest needs --repo '<owner>/<name>': this checkout's git origin "
            "did not name one, and the repository a finding belongs to is not "
            "something to guess")
    if provider is None:
        host, _ = _git_remote(root)
        provider = {"github.com": "github", "gitlab.com": "gitlab",
                    "bitbucket.org": "bitbucket"}.get(host)
        if do_ingest and provider is None:
            raise click.UsageError(
                "cannot infer the source-control provider from origin; pass --provider "
                "for an unknown/self-managed host or a checkout without origin")
    if default_branch is None and do_ingest:
        origin_head = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if origin_head and origin_head.startswith("refs/remotes/origin/"):
            default_branch = origin_head[len("refs/remotes/origin/"):]
    if not do_ingest and not output_path:
        # Checked BEFORE the scan, not after: the report would be written into a
        # temporary directory and deleted with it, so the command would spend
        # minutes of somebody's time and leave nothing behind.
        raise click.ClickException(
            "nothing to do with the report: pass --ingest to push it, or "
            "-o PATH to keep it")

    wanted = _resolve_local_scanners(scanners)
    rules_mode = _resolve_rules_mode(wanted, rules_file, org_rules)
    rules_document = None
    if rules_mode == "file":
        # Read and checked now rather than handed over unread: a document the scanner
        # refuses would otherwise surface after the other engines have already run.
        rules_document = _read_rules_file(rules_file)
    if ":" in root:
        # The checkout is bind-mounted as "<path>:/scan/src:ro", so a ':' in the path
        # mis-splits and docker answers with an opaque "invalid mode".
        raise click.ClickException(
            "the path %r contains ':', which cannot be mounted into the scanner; "
            "scan it from a path without one" % root)
    if output_path:
        # Probed BEFORE the scan for the same reason the two checks above are: discovering
        # an unwritable destination after twenty minutes of scanning helps nobody.
        try:
            with open(output_path, "ab"):
                pass
        except OSError as exc:
            raise click.ClickException("cannot write %s: %s" % (output_path, exc))
    if rules_mode == "org":
        # Fetched after every local check, so a typo in a flag costs no API call, and
        # before the scan, so an org with no usable rules is reported in seconds.
        rules_document = _org_rules_document(ctx)

    with tempfile.TemporaryDirectory(prefix="lc-code-scan-") as workdir:
        # The report is always produced inside this private directory and copied out
        # afterwards. Writing it straight to --output would mean mounting whatever
        # directory the caller named into the container, which hands a container running
        # third-party engines write access to a directory it has no business in.
        report_path = os.path.join(workdir, "report.json.gz")
        spec = {
            "job_id": "cli-%s" % uuid.uuid4().hex[:12],
            # Carried for the agent's own logging only; the scan is local and the
            # agent makes no per-tenant decision from it.
            "oid": getattr(ctx.obj, 'oid', None) or "",
            "mode": "repo",
            "source": {"kind": "local", "org": "", "repo": "", "clone_url": "", "ref": "",
                       "default_branch": ""},
            "local_path": root,
            "scanners": {s: (s in wanted) for s in
                         LOCAL_SCANNERS + UNAVAILABLE_LOCAL_SCANNERS},
        }
        _run_code_scanner(spec, root, report_path, workdir,
                          image=image, binary=binary, timeout_s=timeout_s,
                          db_repo=db_repo, java_db_repo=java_db_repo,
                          checks_repo=checks_repo, rules_mode=rules_mode,
                          rules_document=rules_document)
        with open(report_path, "rb") as f:
            document = f.read()

        result = {"bytes": len(document), "repo": repo, "commit": commit}
        if output_path:
            with open(output_path, "wb") as f:
                f.write(document)
            result["written"] = output_path
        if do_ingest:
            cs = _get_cloudsec(ctx)
            result["ingest"] = cs.ingest_code_results(
                repo, "report", document, commit=commit, ref=ref,
                default_branch=default_branch, provider=provider)
        _output(ctx, result)


def _resolve_local_scanners(scanners: str) -> list[str]:
    """Parse --scanners, refusing what a local scan cannot run.

    Unknown names used to be dropped silently, so `--scanners sca,iacc` ran a
    narrower scan and reported success without ever mentioning the pass that did
    not happen — a scan that looks clean because nobody looked."""
    wanted = [s.strip().lower() for s in scanners.split(",") if s.strip()]
    if not wanted:
        raise click.ClickException("--scanners is empty; name at least one of: %s"
                                   % ", ".join(LOCAL_SCANNERS))
    unavailable = [s for s in wanted if s in UNAVAILABLE_LOCAL_SCANNERS]
    if unavailable:
        raise click.ClickException(
            "%s cannot run in a local scan: a credential's identity here is a digest keyed "
            "by a value only the hosted lane holds, so locally-found secrets would neither "
            "dedupe against the hosted scan's nor be accepted by the ingest. Use the hosted "
            "lane for secrets." % ", ".join(unavailable))
    unknown = [s for s in wanted if s not in LOCAL_SCANNERS]
    if unknown:
        raise click.ClickException(
            "unknown scanner(s) %s; available: %s"
            % (", ".join(unknown), ", ".join(LOCAL_SCANNERS)))
    return wanted


def _resolve_rules_mode(wanted: list[str], rules_file: str | None,
                        org_rules: bool) -> str | None:
    """Which static-analysis rule set a local scan hands the scanner.

    None when sast is not requested (the scanner is given no rule flag at all, so a
    scan without sast still works on an older scanner); otherwise "default", "file"
    or "org". A rule option without sast is refused rather than ignored: it asks
    for a pass that would not run."""
    if rules_file and org_rules:
        raise click.ClickException(
            "--rules-file and --org-rules name two different rule sets; give one")
    if "sast" not in wanted:
        if rules_file or org_rules:
            raise click.ClickException(
                "%s only applies to the sast scanner, which is not in --scanners; "
                "add sast (e.g. --scanners sca,iac,licenses,sast)"
                % ("--rules-file" if rules_file else "--org-rules"))
        return None
    if rules_file:
        return "file"
    if org_rules:
        return "org"
    return "default"


def _read_rules_file(path: str) -> bytes:
    """Read a rule set document and check it the way the scanner will.

    The scanner reports a document it cannot read as a failed static-analysis
    section and still exits 0, so a malformed file would look like a successful
    scan that found nothing. The envelope is therefore checked here as strictly as
    the scanner parses it: no unknown fields, an integer version, a unique
    non-empty key and a rules object on every record, the size cap, and at least
    one rule to run. What is inside a rule is left to the scanner, which reports
    and skips a bad rule rather than the whole set."""
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_CODE_RULES_BYTES + 1)
    except OSError as exc:
        raise click.ClickException("cannot read %s: %s" % (path, exc))
    if len(raw) > MAX_CODE_RULES_BYTES:
        raise click.ClickException(
            "%s is larger than the scanner's %d-byte rule set limit"
            % (path, MAX_CODE_RULES_BYTES))
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise click.ClickException("%s is not JSON: %s" % (path, exc))
    shape = ("{\"version\":%d,\"records\":[{\"key\":...,\"rules\":{\"rules\":[...]}}]}"
             % CODE_RULES_WIRE_VERSION)
    if (not isinstance(doc, dict) or set(doc) - {"version", "records"}
            or type(doc.get("version")) is not int
            or doc.get("version") != CODE_RULES_WIRE_VERSION
            or not isinstance(doc.get("records"), list)):
        raise click.ClickException(
            "%s is not a code rule set document: expected exactly %s" % (path, shape))
    seen = set()
    rules_total = 0
    for i, rec in enumerate(doc["records"]):
        if (not isinstance(rec, dict) or set(rec) - {"key", "rules"}
                or not isinstance(rec.get("key"), str)
                or not rec.get("key") or not isinstance(rec.get("rules"), dict)):
            raise click.ClickException(
                "%s: record %d must hold exactly a non-empty \"key\" and a \"rules\" "
                "object ({\"rules\":[...]})" % (path, i))
        if rec["key"] in seen:
            raise click.ClickException(
                "%s: duplicate record key %r" % (path, rec["key"]))
        seen.add(rec["key"])
        inner = rec["rules"].get("rules")
        if isinstance(inner, list):
            rules_total += len(inner)
    if rules_total == 0:
        raise click.ClickException(
            "%s holds no rules, so the sast pass would run nothing" % path)
    return raw


def _org_rules_document(ctx: click.Context) -> bytes:
    """Build the rule set document a hosted scan of this org runs.

    The same composition the hosted code lane uses: ENABLED, unexpired
    cloudsec_code_rule records, sorted by key, each contributing only its `rules`
    array. A record with no rules is skipped with a warning (the hosted lane reports
    it the same way), and an org with no usable rule is refused before the scan
    rather than producing a sast pass that ran nothing."""
    org = _get_org(ctx)
    try:
        records = Hive(org, CODE_RULE_HIVE).list()
    except Exception as exc:
        raise click.ClickException(
            "cannot read this org's %s records: %s" % (CODE_RULE_HIVE, exc))
    now_ms = int(time.time() * 1000)
    out = []
    skipped = []
    for name in sorted(records):
        rec = records[name]
        if not rec.enabled:
            continue
        if rec.expiry and rec.expiry < now_ms:
            continue
        rules = (rec.data or {}).get("rules")
        if not isinstance(rules, list) or not rules:
            skipped.append(name)
            continue
        out.append({"key": name, "rules": {"rules": rules}})
    for name in skipped:
        click.echo("warning: %s record %r has no non-empty rules array; skipped"
                   % (CODE_RULE_HIVE, name), err=True)
    if not out:
        raise click.ClickException(
            "this org has no enabled %s record with rules, so --org-rules would run "
            "no static analysis; drop --org-rules to use LimaCharlie's default rules"
            % CODE_RULE_HIVE)
    # Rendered in the hosted lane's layout (version first, then records; key, then rules;
    # rule objects with sorted keys, compact, no HTML escaping) so the same records give
    # the same bytes wherever that is achievable.
    parts = ['{"key":%s,"rules":%s}' % (_canonical_json(r["key"]),
                                        _canonical_json(r["rules"])) for r in out]
    body = '{"version":%d,"records":[%s]}' % (CODE_RULES_WIRE_VERSION, ",".join(parts))
    raw = body.encode("utf-8")
    if len(raw) > MAX_CODE_RULES_BYTES:
        raise click.ClickException(
            "this org's enabled %s records are %d bytes as a rule set, over the "
            "scanner's %d-byte limit" % (CODE_RULE_HIVE, len(raw), MAX_CODE_RULES_BYTES))
    return raw


def _canonical_json(v: Any) -> str:
    """Compact JSON with sorted keys and no HTML escaping, escaping U+2028/U+2029 the
    way Go's encoder does."""
    return (json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def _git_head(root: str) -> str | None:
    """The checked-out commit, or None. A checkout that is not a git working
    tree is a perfectly good thing to scan; it just cannot say which revision
    it is, and a fabricated one would mislabel every finding."""
    return _git(root, "rev-parse", "HEAD")


def _git_repo_key(root: str) -> str | None:
    """The repository key from the checkout's origin remote, or None.

    Read from the remote rather than from the directory name: the directory
    is whatever the person cloned it as, and the repository a finding belongs
    to is an identity, not a label.

    The key is the remote's FULL path (minus host and ``.git``), not just its
    last two segments: a flat-owner remote (GitHub, Bitbucket) is already
    exactly ``owner/name``, but a GitLab repository nested under a
    group/subgroup namespace publishes that whole path as its key
    (``acme/platform/backend``, not ``platform/backend``). The provider key
    is read by cutting on the LAST '/', so dropping any leading segment here would report a
    DIFFERENT repository under a key that happens to still look valid."""
    return _git_remote(root)[1]


def _git_remote(root: str) -> tuple[str | None, str | None]:
    from urllib.parse import urlsplit

    url = _git(root, "config", "--get", "remote.origin.url")
    if not url:
        return None, None
    if "://" in url:
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in ("https", "http", "ssh", "git"):
                return None, None
            host, tail = parsed.hostname, parsed.path.lstrip("/")
        except ValueError:
            return None, None
    elif ":" in url:
        host, _, tail = url.partition(":")
        host = host.rpartition("@")[2].lower()
    else:
        return None, None
    if not host or ("." not in host and host != "localhost"):
        return None, None
    tail = tail.rstrip("/").removesuffix(".git")
    parts = [p for p in tail.split("/") if p]
    if len(parts) < 2:
        return host, None
    return host, "/".join(parts)


def _git(root: str, *args: str) -> str | None:
    try:
        out = subprocess.run(("git", "-C", root) + args, capture_output=True,
                             timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace").strip() or None


def _run_code_scanner(spec: dict, root: str, report_path: str, workdir: str,
                      *, image: str | None, binary: str | None, timeout_s: int,
                      db_repo: str, java_db_repo: str,
                      checks_repo: str | None, rules_mode: str | None = None,
                      rules_document: bytes | None = None) -> None:
    """Run the scanner over a local checkout, writing report_path.

    Two backends, one contract: the agent reads a spec and writes a gzipped
    report. The container is the default because it carries the pinned engines
    and their databases; a locally installed binary is offered because a CI
    job that already has one should not pay for a pull.
    """
    spec_path = os.path.join(workdir, "spec.json")
    # The scanner takes its data sources from the environment and refuses to start without
    # them — which is the right behaviour for the sandbox and means a local run has to
    # supply them.
    env = dict(os.environ)
    env["TRIVY_DB_REPOSITORY"] = db_repo
    env["TRIVY_JAVA_DB_REPOSITORY"] = java_db_repo
    extra_args: list[str] = []
    if checks_repo:
        env["TRIVY_CHECKS_BUNDLE_REPOSITORY"] = checks_repo
    else:
        # The checks compiled into the binary. A local scan has no mirror to point at, and
        # the alternative — refusing to scan infrastructure files — would be a silent gap.
        extra_args.append("--embedded-checks")

    # The rule set document, when there is one, is written into the private working
    # directory: that directory is the container's /scan, so the same file serves both
    # backends without mounting anything the caller named.
    rules_name = "rules.json"
    if rules_mode in ("file", "org"):
        if rules_document is None:
            raise ValueError("rules_mode %r needs rules_document" % rules_mode)
        with open(os.path.join(workdir, rules_name), "wb") as f:
            f.write(rules_document)
    elif rules_mode == "default":
        extra_args.append("--default-rules")
    elif rules_mode is not None:
        raise ValueError("unknown rules_mode %r" % rules_mode)

    # A scanner we did not pin may predate the rule flags. It fails as a usage error before
    # anything runs, and "the scanner exited 2" alone would not say why.
    usage_hint = None
    if rules_mode and (binary or image):
        usage_hint = (
            "if the scanner reported an unknown flag (--default-rules / --rules-file), it "
            "is older than %s: static analysis needs %s or newer. Use the default image, a "
            "newer --image/--binary, or drop sast from --scanners"
            % (MIN_RULES_SCANNER_VERSION, MIN_RULES_SCANNER_VERSION))

    if binary:
        with open(spec_path, "w") as f:
            json.dump(spec, f)
        cmd = [binary, "--spec", spec_path, "--out", report_path] + extra_args
        if rules_mode in ("file", "org"):
            cmd += ["--rules-file", os.path.join(workdir, rules_name)]
        _run(cmd, timeout_s, env=env, usage_hint=usage_hint)
        return

    # In the container the checkout is mounted read-only at a fixed path, so the spec has to
    # name THAT path rather than the host's.
    #
    # The private working directory is mounted as the container's whole scratch volume
    # (/scan), which is what the engines unpack databases and layers into. Mounting only an
    # output directory looked tidier and does not work: the container runs as the invoking
    # user (so the report comes back readable) and that user does not own the image's own
    # /scan.
    container_spec = dict(spec, local_path="/scan/src")
    with open(spec_path, "w") as f:
        json.dump(container_spec, f)
    container = "lc-code-scan-%s" % uuid.uuid4().hex[:12]
    cmd = [
        "docker", "run", "--rm",
        # A name, so a scan that outruns --timeout can actually be stopped: killing the
        # docker CLI leaves the container running, and the temporary directory it is
        # writing into is about to be removed under it.
        "--name", container,
        "-v", "%s:/scan" % workdir,
        "-v", "%s:/scan/src:ro" % root,
        "-e", "TRIVY_DB_REPOSITORY=%s" % db_repo,
        "-e", "TRIVY_JAVA_DB_REPOSITORY=%s" % java_db_repo,
        "-e", "HOME=/scan",
    ]
    if hasattr(os, "getuid"):
        # As the invoking user, so the report comes back readable. The container's own
        # identity is irrelevant here — there is no sandbox boundary on a laptop — and a
        # root-owned artifact in somebody's temporary directory is a nuisance at best.
        # Absent on Windows, where the daemon does not map host uids anyway.
        cmd += ["--user", "%d:%d" % (os.getuid(), os.getgid())]
    if checks_repo:
        cmd += ["-e", "TRIVY_CHECKS_BUNDLE_REPOSITORY=%s" % checks_repo]
    cmd += [
        image or DEFAULT_CODE_SCANNER_IMAGE,
        "--spec", "/scan/spec.json",
        "--out", "/scan/%s" % os.path.basename(report_path),
    ] + extra_args
    if rules_mode in ("file", "org"):
        cmd += ["--rules-file", "/scan/%s" % rules_name]
    _run(cmd, timeout_s, container=container, usage_hint=usage_hint)


def _run(cmd: list[str], timeout_s: int, *, env: dict | None = None,
         container: str | None = None, usage_hint: str | None = None) -> None:
    try:
        proc = subprocess.run(cmd, timeout=timeout_s, check=False, env=env)
    except FileNotFoundError:
        raise click.ClickException(
            "%s is not installed or not on PATH" % cmd[0])
    except subprocess.TimeoutExpired:
        if container:
            # The timeout killed the docker CLI, not the container: the daemon keeps
            # running it, and the workspace it is writing into is removed a moment from
            # now. Stop it explicitly, best-effort — a failure to kill must not replace the
            # timeout message with a docker one.
            try:
                subprocess.run(["docker", "kill", container], timeout=30,
                               check=False, capture_output=True)
            except (OSError, subprocess.SubprocessError):
                pass
        raise click.ClickException(
            "the scan did not finish within %d seconds" % timeout_s)
    if container and proc.returncode in (125, 126, 127):
        raise click.ClickException(
            "Docker could not start the scanner (exit %d). Check the Docker error "
            "and registry access, or use --image with an accessible scanner image "
            "or --binary with an installed scanner-agent." % proc.returncode)
    if proc.returncode != 0:
        # The agent's exit codes are a closed vocabulary and it prints a
        # machine-readable line before a fatal exit, so the caller is pointed at
        # that rather than told a number.
        msg = ("the scanner exited %d; its last line names the reason "
               "(error_code=...)" % proc.returncode)
        if usage_hint and proc.returncode == SCANNER_EXIT_USAGE:
            msg += "; " + usage_hint
        raise click.ClickException(msg)


# ---------------------------------------------------------------------------
# image subgroup (registry-backed container image inventory)
# ---------------------------------------------------------------------------

def _image_repo_filter_options(f):
    """The image-repository selectors (shared by repos/facets)."""
    f = click.option(
        "-q", "--search", "q", default=None,
        help="Substring over the repository path, display name, registry "
             "and urn.",
    )(f)
    f = click.option(
        "--scanning-state", "scanning_state", default=None,
        type=click.Choice(["enabled", "disabled", "unknown"]),
        help="Native registry vulnerability-scanning state. NOT repeatable: "
             "the backend would take several, but the API forwards only one, "
             "so a second value would be dropped without a word. 'unknown' "
             "means the registry did not report the state, not that scanning "
             "is off.",
    )(f)
    f = click.option(
        "--with-images/--without-images", "has_images", default=None,
        help="Only repositories that do (or do not) currently contain any "
             "image. Omit for no constraint — --without-images is a real "
             "selection, not 'no filter'.",
    )(f)
    f = click.option(
        "--with-findings/--without-findings", "has_findings", default=None,
        help="Only repositories that do (or do not) have at least one OPEN "
             "finding. Omit for no constraint.",
    )(f)
    f = click.option(
        "--region", "regions", multiple=True,
        help="Registry region; repeatable (OR). Note this one always "
             "constrains the facet rail as well, so there is no region facet.",
    )(f)
    f = click.option(
        "--registry", "registries", multiple=True,
        help="Registry host; repeatable (OR).",
    )(f)
    f = click.option(
        "--account", "accounts", multiple=True,
        help="Cloud account; repeatable (OR).",
    )(f)
    f = click.option(
        "--provider", "providers", multiple=True,
        help="Cloud provider; repeatable (OR).",
    )(f)
    return f


@group.group("image")
def image_group() -> None:
    """Container images: the registry-backed image inventory.

    An image is keyed on its DIGEST ALONE, so one row is the same artifact
    everywhere it is stored — tags, registry and push time belong to the
    repository<->image membership, not to the image. The placement filters
    on 'image list' therefore select images with AT LEAST ONE matching
    placement; the row still reports its other placements.

    Findings on an image are read from the worklist with
    'cloudsec finding list --image-urn <urn>'.
    """


@image_group.command("repos")
@_image_repo_filter_options
@click.option("--sort", default=None,
              type=click.Choice(["name", "risk", "images", "last_pushed"]),
              help="Sort key (default name). Validated here because the "
                   "server silently coerces an unrecognised key to 'name' "
                   "rather than refusing it, which would hand you a "
                   "successful, wrongly-ordered page.")
@click.option("--order", default=None, type=click.Choice(["asc", "desc"]),
              help="Sort order. The default follows the sort key: asc for "
                   "name, desc for the rest.")
@click.option("--all", "walk_all", is_flag=True, default=False,
              help="Follow the cursor and return EVERY matching repository "
                   "instead of one page.")
@_paging_options
@pass_context
def image_repos(ctx, q, providers, accounts, registries, regions,
                has_findings, has_images, scanning_state, sort, order,
                walk_all, cursor, limit) -> None:
    """List connected container-image repositories with their rollups.

    'total' is the size of the whole filtered set, not of the page.
    'top_severity' is ABSENT when a repository has no open findings — a
    missing key means "none", never INFO.

    Read 'coverage' before concluding anything from an empty list: mode
    'observed_only' means no registry inventory was collected at all, so
    an empty list with repository_inventory_available false means "not
    collected", never "zero repositories".

    \b
    Examples:
      limacharlie cloudsec image repos
      limacharlie cloudsec image repos --with-findings --sort risk
      limacharlie cloudsec image repos --provider aws --registry 123.dkr.ecr.us-east-1.amazonaws.com
      limacharlie cloudsec image repos --scanning-state disabled --all
    """
    cs = _get_cloudsec(ctx)
    selectors = dict(
        q=q,
        provider=list(providers) or None,
        account=list(accounts) or None,
        registry=list(registries) or None,
        region=list(regions) or None,
        has_findings=has_findings,
        has_images=has_images,
        scanning_state=scanning_state,
        sort=sort,
        order=order,
    )
    if walk_all:
        rows = list(cs.iter_image_repos(limit=limit, **selectors))
        _output(ctx, {"image_repos": rows, "total": len(rows),
                      "next_cursor": ""})
        return
    _output(ctx, cs.list_image_repos(cursor=cursor, limit=limit, **selectors))


@image_group.command("repo-facets")
@click.option("--lineage-facet/--no-lineage-facet", default=None,
              help="Include digest-global effective lineage counts. Repository filters do not narrow them.")
@_image_repo_filter_options
@pass_context
def image_repo_facets(ctx, q, providers, accounts, registries, regions,
                      has_findings, has_images, scanning_state, lineage_facet) -> None:
    """Cross-filtered facet counts for the image-repository list.

    Takes the same selectors as 'image repos' (this endpoint has no
    paging), so the rail describes the population that list returns.

    Each faceted dimension excludes its OWN selector, so the rail answers
    "what if I changed this one filter" — with three exceptions that
    always constrain every count: --region, --with-images and
    --with-findings (and the -q search). That is why there is no region
    facet. The empty string is a real bucket meaning "the provider did not
    report it".

    \b
    Examples:
      limacharlie cloudsec image repo-facets
      limacharlie cloudsec image repo-facets --with-findings
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_image_repo_facets(
        q=q,
        provider=list(providers) or None,
        account=list(accounts) or None,
        registry=list(registries) or None,
        region=list(regions) or None,
        has_findings=has_findings,
        has_images=has_images,
        scanning_state=scanning_state,
        lineage_facet=lineage_facet,
    ))


@image_group.command("list")
@click.option("--lineage-status", "lineage_statuses", multiple=True,
              type=click.Choice(["verified", "asserted", "inferred", "ambiguous", "unknown"]),
              help="Effective source-lineage status; repeatable (OR). Stale decisions match unknown.")
@click.option("-q", "--search", "q", default=None,
              help="Substring over the image name and urn, and the joined "
                   "repository path, registry host and tags.")
@click.option("--repo-urn", "repo_urns", multiple=True,
              help="Image-repository urn, as 'image repos' returns it; "
                   "repeatable (OR).")
@click.option("--provider", "providers", multiple=True,
              help="Cloud provider; repeatable (OR). Matched on the image's "
                   "PLACEMENTS.")
@click.option("--account", "accounts", multiple=True,
              help="Cloud account; repeatable (OR). Matched on placements.")
@click.option("--registry", "registries", multiple=True,
              help="Registry host; repeatable (OR). Matched on placements.")
@click.option("--tag", "tags", multiple=True,
              help="Exact tag; repeatable (OR). Matched on placements.")
@click.option("--findings", default=None,
              type=click.Choice(["any", "with", "without"]),
              help="Open-finding selector (default any). Not a list.")
@click.option("--running/--not-running", "running", default=None,
              help="Only images observed running on a workload (or not). "
                   "Omit for no constraint.")
@click.option("--signed/--unsigned", "signed", default=None,
              help="Only signed (or unsigned) images. Omit for no "
                   "constraint — and note signing status is recorded only "
                   "when a provider reports it, so an image whose status is "
                   "UNKNOWN matches NEITHER. The field is not echoed back in "
                   "the row either.")
@click.option("--sort", default=None,
              type=click.Choice(["name", "risk", "pushed"]),
              help="Sort key (default name). Validated here because the "
                   "server silently coerces an unrecognised key to 'name'.")
@click.option("--order", default=None, type=click.Choice(["asc", "desc"]),
              help="Sort order (default asc for name, desc otherwise).")
@click.option("--all", "walk_all", is_flag=True, default=False,
              help="Follow the cursor and return EVERY matching image "
                   "instead of one page.")
@_paging_options
@pass_context
def image_list(ctx, q, repo_urns, providers, accounts, registries, tags,
               findings, running, signed, lineage_statuses, sort, order, walk_all, cursor,
               limit) -> None:
    """List container images, keyed by digest.

    Each row's 'urn' is what 'cloudsec finding list --image-urn' takes.
    'repositories' is a BOUNDED SAMPLE of 100 placements — read
    'repository_count' for the truth and 'repositories_truncated' for
    whether you are seeing all of them; tags inside a placement are capped
    the same way.

    'top_severity' is ABSENT when there are no open findings.
    Counts and the risk/pushed sort keys come from a rollup rebuilt once
    per collection pass, so they describe the last rebuild rather than
    this instant.

    \b
    Examples:
      limacharlie cloudsec image list --findings with --sort risk
      limacharlie cloudsec image list --running --registry gcr.io
      limacharlie cloudsec image list --tag latest --all
      limacharlie cloudsec image list --repo-urn "lcrn:..." --limit 50
    """
    cs = _get_cloudsec(ctx)
    selectors = dict(
        q=q,
        repo_urn=list(repo_urns) or None,
        provider=list(providers) or None,
        account=list(accounts) or None,
        registry=list(registries) or None,
        tag=list(tags) or None,
        findings=findings,
        running=running,
        signed=signed,
        lineage_status=list(lineage_statuses) or None,
        sort=sort,
        order=order,
    )
    if walk_all:
        rows = list(cs.iter_container_images(limit=limit, **selectors))
        _output(ctx, {"images": rows, "total": len(rows), "next_cursor": ""})
        return
    _output(ctx, cs.list_container_images(
        cursor=cursor, limit=limit, **selectors))


@image_group.command("get")
@click.argument("digest")
@pass_context
def image_get(ctx, digest) -> None:
    """Get one image by digest, with its placements and where it runs.

    DIGEST is 'sha256:' plus 64 lowercase hex characters, exactly as
    'image list' returns it. A digest the org has never seen is "not
    found", not an empty result.

    'memberships', 'workloads' and 'source_repositories' are BOUNDED
    SAMPLES of 100 with no pagination — the paired *_count is the truth.
    Only memberships carry a _truncated flag; for the other two, compare
    the list length against the count yourself. To get past 100
    placements, use 'image list --repo-urn ...' instead.

    \b
    Example:
      limacharlie cloudsec image get sha256:0123abcd...
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_container_image(digest))


# ---------------------------------------------------------------------------
# fleet subgroup (multi-org)
# ---------------------------------------------------------------------------

@group.group("fleet")
def fleet_group() -> None:
    """Multi-org fleet views (MSSP)."""


@fleet_group.command("overview")
@click.option("--oid", "oids", multiple=True,
              help="Explicit org id to include; repeatable. Omit (with no --group) "
                   "to span every org your credentials can see.")
@click.option("--group", "group_id", default=None,
              help="An org-group id: include the group's member orgs "
                   "(you must be a member or owner of the group).")
@click.option("--trend-days", default=None, type=int,
              help="Days of score-trend window per org (default 30).")
@click.option("--limit", default=None, type=int,
              help="Orgs per page (default 25, cap 100).")
@click.option("--cursor", default=None,
              help="Keyset-pagination token (next_cursor from the previous page).")
@pass_context
def fleet_overview(ctx, oids, group_id, trend_days, limit, cursor) -> None:
    """Multi-org fleet posture board: one row per authorized org.

    \b
    Examples:
      limacharlie cloudsec fleet overview
      limacharlie cloudsec fleet overview --group <GROUP_ID> --trend-days 90
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_fleet_overview(
        oids=list(oids) or None,
        group=group_id,
        cursor=cursor,
        limit=limit,
        trend_days=trend_days,
    ))


# ---------------------------------------------------------------------------
# finding subgroup
# ---------------------------------------------------------------------------

@group.group("finding")
def finding_group() -> None:
    """Findings worklist: list, facets, get, and triage writes."""


@finding_group.command("list")
@_finding_filter_options
@click.option("--cause", default=None,
              help="Exact shared-fix cause key, as 'cloudsec finding causes' "
                   "returns it. Scopes to the findings that one edit would "
                   "close; an unknown key returns nothing.")
@_sort_options
@_paging_options
@pass_context
def finding_list(ctx, has_iac_origin, iac_attributions, severities, finding_classes, statuses, accounts, repos,
                 image_urns, fix_states, exploit_bands, resource_types, grains,
                 source, owners, unassigned, sla_states, reachable, kev, q,
                 cause, sort, order, cursor, limit) -> None:
    """List the merged, risk-ranked cloud-security findings.

    \b
    Examples:
      limacharlie cloudsec finding list --severity CRITICAL --severity HIGH
      limacharlie cloudsec finding list --class public_exposure --kev
      limacharlie cloudsec finding list --owner alice@corp.com
      limacharlie cloudsec finding list --unassigned
      limacharlie cloudsec finding list --sla breached --sort due_at
      limacharlie cloudsec finding list --repo acme/api
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_findings(
        has_iac_origin=has_iac_origin,
        iac_attribution=list(iac_attributions) or None,
        severity=list(severities) or None,
        finding_class=list(finding_classes) or None,
        status=list(statuses) or None,
        account=list(accounts) or None,
        repo=list(repos) or None,
        image_urn=list(image_urns) or None,
        fix_state=list(fix_states) or None,
        exploit_band=list(exploit_bands) or None,
        resource_type=list(resource_types) or None,
        grain=list(grains) or None,
        cause=cause,
        source=source,
        owner=_selector_with_empty(owners, unassigned),
        sla=list(sla_states) or None,
        reachable=reachable,
        kev=kev,
        q=q,
        sort=sort,
        order=order,
        cursor=cursor,
        limit=limit,
    ))


@finding_group.command("facets")
@_finding_filter_options
@click.option("--cause", default=None,
              help="Exact shared-fix cause key, as 'cloudsec finding causes' "
                   "returns it. Scopes to the findings that one edit would "
                   "close; an unknown key returns nothing.")
@click.option("--owner-pin", "owner_pins", multiple=True,
              help="Keep these owners in the capped 'owner' facet even when "
                   "they would not rank into it (pass your own identity); "
                   "repeatable. NOT a filter — selects no rows, changes no "
                   "count. Bounded by the cap: pins share the facet's 50 "
                   "slots with any --owner values, so past ~50 combined a "
                   "pin can still be dropped.")
@pass_context
def finding_facets(ctx, has_iac_origin, iac_attributions, severities, finding_classes, statuses, accounts, repos,
                   image_urns, fix_states, exploit_bands, resource_types, grains,
                   source, owners, unassigned, sla_states, reachable, kev, q,
                   cause, owner_pins) -> None:
    """Cross-filtered facet counts for the findings worklist.

    \b
    Examples:
      limacharlie cloudsec finding facets --severity CRITICAL
      limacharlie cloudsec finding facets --owner-pin me@corp.com
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_finding_facets(
        has_iac_origin=has_iac_origin,
        iac_attribution=list(iac_attributions) or None,
        severity=list(severities) or None,
        finding_class=list(finding_classes) or None,
        status=list(statuses) or None,
        account=list(accounts) or None,
        repo=list(repos) or None,
        image_urn=list(image_urns) or None,
        fix_state=list(fix_states) or None,
        exploit_band=list(exploit_bands) or None,
        resource_type=list(resource_types) or None,
        grain=list(grains) or None,
        cause=cause,
        source=source,
        owner=_selector_with_empty(owners, unassigned),
        owner_pin=list(owner_pins) or None,
        sla=list(sla_states) or None,
        reachable=reachable,
        kev=kev,
        q=q,
    ))


@finding_group.command("causes")
@_finding_filter_options
@click.option("--cause", default=None,
              help="One cause key: return the count for that cause alone "
                   "instead of the ranked rollup (empty when no finding "
                   "under the filter carries it).")
@click.option("--limit", default=None, type=int,
              help="Rollup size (default 20, cap 200). Not a page size — the "
                   "rollup is not paginated; 'distinct' reports the tail.")
@pass_context
def finding_causes(ctx, has_iac_origin, iac_attributions, severities, finding_classes, statuses, accounts, repos,
                   image_urns, fix_states, exploit_bands, resource_types, grains,
                   source, owners, unassigned, sla_states, reachable, kev, q,
                   cause, limit) -> None:
    """Findings grouped by CAUSE: one edit that closes N findings.

    \b
    Examples:
      limacharlie cloudsec finding causes --severity CRITICAL --limit 5
      limacharlie cloudsec finding causes --cause "lcrn:...:firewalls/allow-all"
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_finding_causes(
        cause=cause,
        has_iac_origin=has_iac_origin,
        iac_attribution=list(iac_attributions) or None,
        severity=list(severities) or None,
        finding_class=list(finding_classes) or None,
        status=list(statuses) or None,
        account=list(accounts) or None,
        repo=list(repos) or None,
        image_urn=list(image_urns) or None,
        fix_state=list(fix_states) or None,
        exploit_band=list(exploit_bands) or None,
        resource_type=list(resource_types) or None,
        grain=list(grains) or None,
        source=source,
        owner=_selector_with_empty(owners, unassigned),
        sla=list(sla_states) or None,
        reachable=reachable,
        kev=kev,
        q=q,
        limit=limit,
    ))


@finding_group.command("classes")
@pass_context
def finding_classes(ctx) -> None:
    """List the canonical finding_class vocabulary (backend enum).

    \b
    Example:
      limacharlie cloudsec finding classes
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_finding_classes())


@finding_group.command("get")
@click.argument("finding_id")
@pass_context
def finding_get(ctx, finding_id) -> None:
    """Get a single finding by FINDING_ID.

    \b
    Example:
      limacharlie cloudsec finding get fnd_0123abcd
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_finding(finding_id))


@finding_group.command("runtime-check")
@click.argument("finding_id")
@click.option("--verdict", "verdict_only", is_flag=True, default=False,
              help="Print the server's own whole-resource verdict instead of the full "
                   "response. A field read, not a local fold: re-deriving it from the "
                   "per-package rows loses the veto that one incomplete package holds "
                   "over a whole-machine negative.")
@click.option("--packages", "packages_only", is_flag=True, default=False,
              help="Print just the per-package rows, with statuses decoded.")
@pass_context
def finding_runtime_check(ctx, finding_id, verdict_only, packages_only) -> None:
    """Ask whether the code behind package finding FINDING_ID actually ran.

    Informational only — it never changes the finding's risk score or status.
    The verdict is one of five rungs: unknown, present, not_observed, loaded,
    executing.

    'not_observed' means a COMPLETE telemetry window did not see the code run —
    not that the package is gone, that the finding is fixed, or that the
    vulnerability is not exploitable. Nothing here proves anything about
    exploitability. A telemetry lapse never yields a negative — it comes back as
    'present' or unknown, with a reason.

    Asking is what starts the measurement, so a first call is expected to be
    inconclusive: 'complete' false with a 'retry_after_seconds' means the window
    has not matured yet. The feature is default-off; with it off the call returns
    accepted=false with reason 'feature_disabled', which is not a statement that
    nothing ran.

    \b
    Examples:
      limacharlie cloudsec finding runtime-check fnd_abc
      limacharlie cloudsec finding runtime-check fnd_abc --verdict
    """
    if verdict_only and packages_only:
        raise click.UsageError("provide at most one of --verdict or --packages")
    cs = _get_cloudsec(ctx)
    response = cs.check_finding_runtime(finding_id)
    if verdict_only:
        _output(ctx, runtime_verdict(response))
    elif packages_only:
        _output(ctx, {"packages": runtime_packages(response)})
    else:
        _output(ctx, response)


@finding_group.command("chain")
@click.argument("finding_id")
@click.option("--runtime", "with_runtime", is_flag=True, default=False,
              help="Include the current runtime evidence on the observed stage. Reads "
                   "existing evidence only; 'finding runtime-check' starts a measurement.")
@click.option("--summary", is_flag=True, default=False,
              help="Print one row per stage instead of the full response.")
@pass_context
def finding_chain(ctx, finding_id, with_runtime, summary) -> None:
    """Show the evidence chain for FINDING_ID.

    Eight stages: declared, committed, built, running, exposed, observed,
    responded, verified. Each is proven, partial, unknown or not_applicable,
    with a reason and, when not proven, the next action. A reason this client
    does not recognise is printed exactly as the server sent it.

    'proven' means the evidence is complete, not that the news is good: read
    the outcome. An unknown stage is never a statement that something is safe,
    unexposed or fixed.

    \b
    Examples:
      limacharlie cloudsec finding chain fnd_0123...
      limacharlie cloudsec finding chain fnd_0123... --summary
    """
    try:
        response = _get_cloudsec(ctx).get_finding_evidence_chain(finding_id, runtime=with_runtime)
    except ValueError as e:
        raise click.UsageError(str(e)) from None
    if summary:
        chain = (response or {}).get("chain") or {}
        _output(ctx, {"gaps": chain.get("gaps"), "complete": chain.get("complete"),
                      "stages": chain_stage_summary(response), "reason": (response or {}).get("reason", "")})
    else:
        _output(ctx, response)


@finding_group.command("resolve")
@click.argument("finding_id")
@click.option("--kind", required=True, type=_KIND_CHOICES,
              help="Resolution kind; 'open' reopens the finding.")
@click.option("--reason", default=None, help="Optional operator note.")
@click.option("--expires-at", default=None, type=int,
              help="Unix seconds; only meaningful with --kind accepted. Omit for a "
                   "permanent acceptance — an expiry is optional, not required.")
@pass_context
def finding_resolve(ctx, finding_id, kind, reason, expires_at) -> None:
    """Disposition (or reopen, with --kind open) FINDING_ID.

    \b
    Examples:
      limacharlie cloudsec finding resolve fnd_abc --kind mitigated
      limacharlie cloudsec finding resolve fnd_abc --kind open
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.set_finding_status(
        finding_id, kind, reason=reason, expires_at=expires_at,
    ))


@finding_group.command("bulk-resolve")
@click.option("--finding-id", "finding_ids", multiple=True, required=True,
              help="Finding id; repeat for each finding (at most 500 per call).")
@click.option("--kind", required=True, type=_BULK_KIND_CHOICES,
              help="Resolution kind (reopen is single-finding only: use 'finding resolve --kind open').")
@click.option("--reason", default=None, help="Optional operator note.")
@click.option("--expires-at", default=None, type=int,
              help="Unix seconds; only meaningful with --kind accepted. Omit for a "
                   "permanent acceptance — an expiry is optional, not required.")
@pass_context
def finding_bulk_resolve(ctx, finding_ids, kind, reason, expires_at) -> None:
    """Apply one resolution to many findings.

    \b
    Example:
      limacharlie cloudsec finding bulk-resolve --finding-id fnd_a --finding-id fnd_b --kind mitigated
    """
    if len(finding_ids) > 500:
        raise click.UsageError("bulk resolution accepts at most 500 finding IDs per call")
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.bulk_set_finding_status(
        list(finding_ids), kind, reason=reason, expires_at=expires_at,
    ))


@finding_group.command("set-owner")
@click.argument("finding_id")
@click.option("--owner", default=None, help="The owner to assign.")
@click.option("--clear", is_flag=True, default=False, help="Clear the owner.")
@pass_context
def finding_set_owner(ctx, finding_id, owner, clear) -> None:
    """Assign (or clear, with --clear) the owner of FINDING_ID.

    \b
    Example:
      limacharlie cloudsec finding set-owner fnd_abc --owner alice@corp.com
    """
    if clear == (owner is not None):
        raise click.UsageError("provide exactly one of --owner or --clear")
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.set_finding_owner(finding_id, "" if clear else owner))


@finding_group.command("set-ticket")
@click.argument("finding_id")
@click.option("--ticket", default=None, help="The ticket id/url to link.")
@click.option("--clear", is_flag=True, default=False, help="Clear the ticket.")
@pass_context
def finding_set_ticket(ctx, finding_id, ticket, clear) -> None:
    """Link (or clear, with --clear) a ticket to FINDING_ID.

    \b
    Example:
      limacharlie cloudsec finding set-ticket fnd_abc --ticket JIRA-123
    """
    if clear == (ticket is not None):
        raise click.UsageError("provide exactly one of --ticket or --clear")
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.set_finding_ticket(finding_id, "" if clear else ticket))


# ---------------------------------------------------------------------------
# attack-path subgroup
# ---------------------------------------------------------------------------

@group.group("remediation")
def remediation_group() -> None:
    """Request, review and decide Code Security remediation runs.

    A run never acts before a human approves it. Creating and deciding need the
    cloudsec.respond permission, which cloudsec.set does not imply.
    """


@remediation_group.command("list")
@click.option("--finding-id", default=None, help="Only runs for this finding.")
@click.option("--cursor", default=None, help="Opaque next-page cursor.")
@pass_context
def remediation_list(ctx, finding_id, cursor) -> None:
    """List remediation runs, newest first."""
    _output(ctx, _get_cloudsec(ctx).list_remediations(finding_id=finding_id, cursor=cursor))


@remediation_group.command("get")
@click.argument("run_id")
@pass_context
def remediation_get(ctx, run_id) -> None:
    """Show one remediation run and its steps."""
    try:
        _output(ctx, _get_cloudsec(ctx).get_remediation(run_id))
    except ValueError as e:
        raise click.UsageError(str(e)) from None


@remediation_group.command("create")
@click.argument("finding_id")
@click.option("--action", "action", required=True,
              help="Action: open_fix_pr (image package vulnerabilities; repository "
                   "dependencies use 'code autofix'), ai_fix_pr (SAST/IaC), "
                   "temporary_detection, notify_ticket, isolate_endpoint, "
                   "validate_detection or validate_runtime. These require deployment "
                   "support and eligible targets. disable_credential is reserved and "
                   "unavailable; simulated is deployment-gated test support. "
                   "The server resolves targets from the finding.")
@click.option("--idempotency-key", default=None,
              help="Replay-safe key; a repeat returns the same run. Generated when omitted.")
@pass_context
def remediation_create(ctx, finding_id, action, idempotency_key) -> None:
    """Request a remediation run for FINDING_ID. It waits for approval before acting."""
    key = idempotency_key or f"cli-{uuid.uuid4()}"
    try:
        _output(ctx, _get_cloudsec(ctx).create_remediation(finding_id, action, key))
    except ValueError as e:
        raise click.UsageError(str(e)) from None


# Which states each decision applies to, mirrored from the server so a stale review
# is refused locally before anything is sent. The server re-checks everything.
_DECIDABLE = {
    "approve": ("awaiting_approval",),
    "reject": ("awaiting_approval",),
    "cancel": ("requested", "planning", "awaiting_approval", "executing"),
}


_DECIDED = {"approve": "approved", "reject": "rejected", "cancel": "cancelled"}


def _decision_token(oid: str, run: dict[str, Any], decision: str) -> str:
    """Bind a confirmation to exactly what was reviewed.

    The token is derived from the org, run, decision, generation and target
    digest, so it stops matching as soon as the run or its targets change.
    """
    material = "|".join([oid, str(run.get("run_id", "")), decision,
                         str(run.get("generation", "")), str(run.get("scope_digest", ""))])
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def _remediation_decide(ctx, run_id: str, decision: str, confirm: str | None) -> None:
    cs = _get_cloudsec(ctx)
    try:
        detail = (cs.get_remediation(run_id) or {}).get("result") or {}
    except ValueError as e:
        raise click.UsageError(str(e)) from None
    run = detail.get("run") or {}
    state = run.get("state", "")
    if state not in _DECIDABLE[decision]:
        raise click.ClickException(f"run {run_id} is '{state}'; it cannot be {_DECIDED[decision]} now")
    generation = run.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0 or \
            (decision == "approve" and not run.get("scope_digest")):
        raise click.ClickException(
            f"run {run_id} does not carry a reviewable generation and target digest; "
            "it cannot be decided from here")
    token = _decision_token(cs.oid, run, decision)
    if not confirm:
        # Review only: nothing is sent. The operator reads exactly what the decision
        # applies to, then repeats the command with the token.
        _output(ctx, {
            "review": {
                "decision": decision,
                "run_id": run.get("run_id"),
                "finding_id": run.get("finding_id"),
                "action": run.get("action"),
                "state": state,
                "targets": (run.get("scope") or {}).get("targets", []),
                "old_digests": (run.get("scope") or {}).get("old_digests", []),
                "scope_truncated": bool((run.get("scope") or {}).get("truncated", False)),
                "expected": run.get("expected"),
                "deadline_at": run.get("deadline_at"),
                "generation": run.get("generation"),
                "scope_digest": run.get("scope_digest"),
            },
            "confirm": token,
            "next": f"re-run with --confirm {token} to {decision} exactly this run; "
                    "the token stops matching if the run or its targets change",
        })
        return
    if confirm != token:
        raise click.ClickException(
            "confirmation does not match the run as it is now (it changed since the review, "
            "or the token is for another run or decision); review it again")
    _output(ctx, cs.decide_remediation(run_id, decision, generation,
                                       run.get("scope_digest") if decision == "approve" else None))


_CONFIRM_HELP = ("Token printed by the same command without --confirm. Without it nothing "
                 "is sent: the command only prints what the decision would apply to.")


@remediation_group.command("approve")
@click.argument("run_id")
@click.option("--confirm", default=None, help=_CONFIRM_HELP)
@pass_context
def remediation_approve(ctx, run_id, confirm) -> None:
    """Approve RUN_ID after reviewing its targets. Two steps: review, then --confirm."""
    _remediation_decide(ctx, run_id, "approve", confirm)


@remediation_group.command("reject")
@click.argument("run_id")
@click.option("--confirm", default=None, help=_CONFIRM_HELP)
@pass_context
def remediation_reject(ctx, run_id, confirm) -> None:
    """Reject RUN_ID. Two steps: review, then --confirm."""
    _remediation_decide(ctx, run_id, "reject", confirm)


@remediation_group.command("cancel")
@click.argument("run_id")
@click.option("--confirm", default=None, help=_CONFIRM_HELP)
@pass_context
def remediation_cancel(ctx, run_id, confirm) -> None:
    """Cancel RUN_ID while it has not finished. Two steps: review, then --confirm."""
    _remediation_decide(ctx, run_id, "cancel", confirm)


@group.group("attack-path")
def attack_path_group() -> None:
    """Headline toxic-combination attack paths."""


@attack_path_group.command("list")
@click.option("--severity", "severities", multiple=True, help="Filter by severity; repeatable (OR).")
@click.option("--account", "accounts", multiple=True, help="Filter by cloud account; repeatable (OR).")
@click.option("--status", "statuses", multiple=True, help="Filter by status; repeatable (OR).")
@click.option("-q", "--search", "q", default=None, help="Substring search.")
@pass_context
def attack_path_list(ctx, severities, accounts, statuses, q) -> None:
    """List the headline toxic-combination attack paths.

    \b
    Example:
      limacharlie cloudsec attack-path list --severity CRITICAL
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_attack_paths(
        severity=list(severities) or None,
        account=list(accounts) or None,
        status=list(statuses) or None,
        q=q,
    ))


# ---------------------------------------------------------------------------
# ciem subgroup
# ---------------------------------------------------------------------------

@group.group("ciem")
def ciem_group() -> None:
    """CIEM identity access views."""


@ciem_group.command("public-access")
@pass_context
def ciem_public_access(ctx) -> None:
    """Public/external access to sensitive resources.

    \b
    Example:
      limacharlie cloudsec ciem public-access
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_public_access())


@ciem_group.command("facets")
@_identity_filter_options
@pass_context
def ciem_facets(ctx, sources, accounts, regions, kinds, criticalities,
                unclassified, risk_bands, mfa, admin, external, public,
                disabled, crown_jewel, can_escalate, dormant_90d,
                with_sensitive, q) -> None:
    """CIEM identity facet counts (cross-filtered by the same selectors).

    \b
    Examples:
      limacharlie cloudsec ciem facets
      limacharlie cloudsec ciem facets --kind service_account --admin
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_identity_facets(
        source=list(sources) or None,
        account=list(accounts) or None,
        region=list(regions) or None,
        kind=list(kinds) or None,
        criticality=_selector_with_empty(criticalities, unclassified),
        risk_band=list(risk_bands) or None,
        mfa=mfa,
        admin=admin,
        external=external,
        public=public,
        disabled=disabled,
        crown_jewel=crown_jewel,
        can_escalate=can_escalate,
        dormant_90d=dormant_90d,
        with_sensitive=with_sensitive,
        q=q,
    ))


@ciem_group.command("identities")
@_identity_filter_options
@_paging_options
@pass_context
def ciem_identities(ctx, sources, accounts, regions, kinds, criticalities,
                    unclassified, risk_bands, mfa, admin, external, public,
                    disabled, crown_jewel, can_escalate, dormant_90d,
                    with_sensitive, q, cursor, limit) -> None:
    """One risk-ranked page of the identity access population.

    \b
    Examples:
      limacharlie cloudsec ciem identities --limit 50
      limacharlie cloudsec ciem identities --external --with-sensitive
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_identity_access(
        source=list(sources) or None,
        account=list(accounts) or None,
        region=list(regions) or None,
        kind=list(kinds) or None,
        criticality=_selector_with_empty(criticalities, unclassified),
        risk_band=list(risk_bands) or None,
        mfa=mfa,
        admin=admin,
        external=external,
        public=public,
        disabled=disabled,
        crown_jewel=crown_jewel,
        can_escalate=can_escalate,
        dormant_90d=dormant_90d,
        with_sensitive=with_sensitive,
        q=q,
        cursor=cursor,
        limit=limit,
    ))


@ciem_group.command("identity")
@click.argument("urn")
@pass_context
def ciem_identity(ctx, urn) -> None:
    """Single-identity effective-access rollup for URN (null when unknown).

    \b
    Example:
      limacharlie cloudsec ciem identity "lcrn:gcp:...:serviceAccount/deploy"
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_identity(urn))


# ---------------------------------------------------------------------------
# inventory subgroup
# ---------------------------------------------------------------------------

@group.group("inventory")
def inventory_group() -> None:
    """Cloud resource inventory."""


@inventory_group.command("list")
@_inventory_filter_options
@_paging_options
@pass_context
def inventory_list(ctx, has_iac_origin, resource_type, provider, account, region, q,
                   source_urn, all_accounts, account_empty, cursor, limit) -> None:
    """List the cloud resource inventory.

    \b
    Examples:
      limacharlie cloudsec inventory list --type gcp_bucket
      limacharlie cloudsec inventory list --provider okta
      limacharlie cloudsec inventory list -q prod --limit 50
      limacharlie cloudsec inventory list --all-accounts
      limacharlie cloudsec inventory list --account-empty
      limacharlie cloudsec inventory list --type HasPermission --source-urn <identity urn>
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_inventory(
        resource_type=resource_type, provider=provider, account=account,
        region=region, q=q, source_urn=source_urn, has_iac_origin=has_iac_origin,
        account_empty=_inventory_account_empty(
            account, all_accounts, account_empty),
        cursor=cursor, limit=limit,
    ))


@inventory_group.command("facets")
@_iac_origin_option
@pass_context
def inventory_facets(ctx, has_iac_origin) -> None:
    """Inventory facet counts by type/account/region.

    \b
    Example:
      limacharlie cloudsec inventory facets
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_inventory_facets(has_iac_origin=has_iac_origin))


# ---------------------------------------------------------------------------
# data-security subgroup
# ---------------------------------------------------------------------------

@group.group("data-security")
def data_security_group() -> None:
    """DSPM data-store views."""


@data_security_group.command("facets")
@_data_store_filter_options
@pass_context
def data_security_facets(ctx, providers, accounts, regions, store_kinds,
                         tiers, unclassified, data_classes, sensitivity,
                         exposure, q) -> None:
    """DSPM data-store facet counts (cross-filtered by the same selectors).

    \b
    Examples:
      limacharlie cloudsec data-security facets
      limacharlie cloudsec data-security facets --store-kind bucket
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_data_security_facets(
        provider=list(providers) or None,
        account=list(accounts) or None,
        region=list(regions) or None,
        store_kind=list(store_kinds) or None,
        tier=_selector_with_empty(tiers, unclassified),
        data_class=list(data_classes) or None,
        sensitivity=sensitivity,
        exposure=exposure,
        q=q,
    ))


@data_security_group.command("stores")
@_data_store_filter_options
@_paging_options
@pass_context
def data_security_stores(ctx, providers, accounts, regions, store_kinds,
                         tiers, unclassified, data_classes, sensitivity,
                         exposure, q, cursor, limit) -> None:
    """One keyset page of the org's data stores.

    \b
    Examples:
      limacharlie cloudsec data-security stores --limit 50
      limacharlie cloudsec data-security stores --sensitive --public
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_data_stores(
        provider=list(providers) or None,
        account=list(accounts) or None,
        region=list(regions) or None,
        store_kind=list(store_kinds) or None,
        tier=_selector_with_empty(tiers, unclassified),
        data_class=list(data_classes) or None,
        sensitivity=sensitivity,
        exposure=exposure,
        q=q,
        cursor=cursor,
        limit=limit,
    ))


# ---------------------------------------------------------------------------
# resource subgroup
# ---------------------------------------------------------------------------

@group.group("resource")
def resource_group() -> None:
    """Point lookups for canonical resource records."""


@resource_group.command("get")
@click.argument("urn")
@pass_context
def resource_get(ctx, urn) -> None:
    """Get the canonical record for URN (null when unknown).

    \b
    Example:
      limacharlie cloudsec resource get "lcrn:gcp:...:bucket/prod-data"
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_resource(urn))


# ---------------------------------------------------------------------------
# graph subgroup
# ---------------------------------------------------------------------------

@group.group("graph")
def graph_group() -> None:
    """Security graph expansion."""


@graph_group.command("neighbors")
@click.argument("urn")
@click.option("--limit", default=None, type=int, help="Max neighbors (default 200, cap 500).")
@pass_context
def graph_neighbors(ctx, urn, limit) -> None:
    """Expand URN's 1-hop neighborhood in the security graph.

    \b
    Example:
      limacharlie cloudsec graph neighbors "lcrn:...instance/web-1" --limit 500
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_graph_neighbors(urn, limit=limit))


# ---------------------------------------------------------------------------
# query subgroup
# ---------------------------------------------------------------------------

@group.group("query")
def query_group() -> None:
    """Graph queries: list the query pack, run a query."""


@query_group.command("list")
@pass_context
def query_list(ctx) -> None:
    """List the named graph queries in the query pack.

    \b
    Example:
      limacharlie cloudsec query list
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_queries())


@query_group.command("run")
@click.option("--named", default=None, help="A query-pack name (see 'query list').")
@click.option("--text", default=None, help="A text query.")
@click.option("--query-json", default=None, help="A raw query DSL object as JSON.")
@click.option("--project", type=click.Choice(["graph"]), default=None,
              help="Also return a drawable projection: 'graph' adds an induced subgraph over the matched URNs.")
@pass_context
def query_run(ctx, named, text, query_json, project) -> None:
    """Run a graph query (one of --named / --text / --query-json).

    \b
    Examples:
      limacharlie cloudsec query run --named public_data_stores
      limacharlie cloudsec query run --text 'MATCH (d:DataStore {is_sensitive: true})<-[:has_permission_on]-(i:Identity {is_external: true}) RETURN i, d'
    """
    _one_of("the query", named=named, text=text, query_json=query_json)
    query = None
    if query_json:
        query = _parse_json_opt(query_json, "--query-json")
        # Unconditional: a JSON `null` must not slip through as "no query".
        if not isinstance(query, dict):
            raise click.BadParameter("must decode to a JSON object", param_hint="--query-json")
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.run_query(
        named=named, text=text, query=query, project=project,
    ))


# ---------------------------------------------------------------------------
# compliance subgroup
# ---------------------------------------------------------------------------

@group.group("compliance")
def compliance_group() -> None:
    """Compliance: live assessment, immutable runs, attestations, schedules.

    'report' is the live, point-in-time answer and keeps nothing. 'run'
    persists an assessment as an immutable run that 'runs', 'export' and
    the drift stream ('events') are read against — the audit-grade half,
    for when somebody has to prove what was true on a date. 'attest'
    records manual evidence for controls no detector can grade.
    """


@compliance_group.command("report")
@click.option("--framework", default=None,
              help="Framework id (default cis-gcp); ignored when --assignment is set.")
@click.option("--assignment", default=None,
              help="Named scoped assignment to evaluate instead of the whole estate.")
@pass_context
def compliance_report(ctx, framework, assignment) -> None:
    """Per-control pass/fail compliance assessment.

    \b
    Examples:
      limacharlie cloudsec compliance report --framework cis-aws
      limacharlie cloudsec compliance report --assignment prod-scope
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_compliance(framework=framework, assignment=assignment))


@compliance_group.command("frameworks")
@pass_context
def compliance_frameworks(ctx) -> None:
    """List the selectable compliance frameworks.

    \b
    Example:
      limacharlie cloudsec compliance frameworks
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_compliance_frameworks())


@compliance_group.command("assignments")
@pass_context
def compliance_assignments(ctx) -> None:
    """List the org's scoped compliance assignments.

    \b
    Example:
      limacharlie cloudsec compliance assignments
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_compliance_assignments())

# --- compliance v2: immutable runs, attestations, drift, schedules ---------
#
# 'compliance report' above is the live, point-in-time answer and keeps
# nothing. Everything below is the audit-grade half: an assessment is
# PERSISTED as an immutable run, manual evidence is recorded as
# append-only attestation revisions, control-state changes accumulate as a
# drift stream, and a run renders to a deterministic artifact months later.


@compliance_group.command("run")
@click.option("--framework", default=None,
              help="Framework id for an estate-wide run. Ignored when "
                   "--assignment is set — the assignment's own framework "
                   "wins.")
@click.option("--assignment", default=None,
              help="Named assignment to assess instead of the whole estate.")
@click.option("--run-id", default=None,
              help="Idempotency key. WITHOUT one, every invocation performs "
                   "a full assessment and writes a NEW run. WITH one, a retry replays the stored run "
                   "instead of re-assessing — and is refused, rather than "
                   "quietly assessing something else, if the scope moved.")
@pass_context
def compliance_run(ctx, framework, assignment, run_id) -> None:
    """Assess compliance and PERSIST the result as an immutable run.

    This is the expensive verb on this surface: it evaluates every control
    against the estate. 'compliance runs' and 'compliance export' are what
    you read; this is what you schedule.

    A large estate takes minutes to assess. The command waits for it, up to
    15 minutes. If it is not finished by then, the error gives the run id:
    run the same command again with --run-id to get the finished run.

    In the summary, 'score' covers ASSESSABLE controls only and
    'low_coverage' is true when that is under half the gradeable ones —
    never show the score without the coverage beside it.

    Check 'applicable' FIRST. False means nothing was assessable at all,
    so a 0 there does not mean "failed everything" — and 'low_coverage'
    is false in that case too, because it is only computed when
    'applicable' is true.

    \b
    Examples:
      limacharlie cloudsec compliance run --framework cis-aws
      limacharlie cloudsec compliance run --assignment prod-scope
      limacharlie cloudsec compliance run --assignment prod-scope --run-id 2026-Q3
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.create_compliance_run(
        framework=framework, assignment=assignment, run_id=run_id))


@compliance_group.command("runs")
@click.option("--run-id", default=None,
              help="Read ONE run and its historical control snapshot. The "
                   "other selectors are ignored when this is set.")
@click.option("--framework", default=None,
              help="Framework id (default cis-gcp).")
@click.option("--assignment", default=None,
              help="Assignment name (default: the whole estate).")
@click.option("--limit", default=None, type=int,
              help="Maximum runs (default 50, max 200; a larger ask falls "
                   "back to the default rather than clamping to the max).")
@pass_context
def compliance_runs(ctx, run_id, framework, assignment, limit) -> None:
    """List completed compliance runs, or read one in full.

    Unlike 'compliance run', the list does NOT derive the framework from
    the assignment: pass both or neither, because an assignment without
    its matching framework returns an empty list rather than an error.

    \b
    Examples:
      limacharlie cloudsec compliance runs
      limacharlie cloudsec compliance runs --assignment prod-scope --framework cis-aws
      limacharlie cloudsec compliance runs --run-id 9f2c...
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_compliance_runs(
        run_id=run_id, framework=framework, assignment=assignment,
        limit=limit))


@compliance_group.command("attestations")
@click.option("--framework", default=None, help="Framework id (default cis-gcp).")
@click.option("--assignment", default=None,
              help="Assignment name (default: the whole estate).")
@pass_context
def compliance_attestations(ctx, framework, assignment) -> None:
    """List the attestation revisions for an assignment + framework.

    Returns EVERY revision, not just the current ones — only the highest
    revision of each id counts toward an assessment; the earlier ones are
    the audit trail.

    \b
    Example:
      limacharlie cloudsec compliance attestations --assignment prod-scope
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_compliance_attestations(
        framework=framework, assignment=assignment))


@compliance_group.command("attest")
@click.option("--framework", default=None, help="Framework id (default cis-gcp).")
@click.option("--assignment", default=None,
              help="Assignment name (default: the whole estate).")
@click.option("--attestation", "attestation_json", default=None,
              help="The attestation revision as inline JSON.")
@click.option("--input-file", default=None,
              help="Read the attestation revision from a JSON/YAML file.")
@pass_context
def compliance_attest(ctx, framework, assignment, attestation_json,
                      input_file) -> None:
    """Write one attributed, immutable attestation revision.

    Manual evidence for a control no detector can grade. REQUIRED: 'id',
    'revision' (an integer >= 1), 'control_key', 'outcome' (pass, fail or
    not_applicable), 'effective_at' and 'expires_at' (after effective_at).

    'approved_at' is optional to write and load-bearing to use: an
    attestation without it is stored and returned but never counts toward
    a control, so omitting it writes a record that silently does nothing.
    'rationale' is not validated either, but it is the only field that
    says WHY a human asserted this — write it.

    Also optional: 'requirement_id', 'evidence_refs' (entries must be
    https://, output:// or ticket:// urls with no embedded credentials),
    'compensating_control_ref' and 'supersedes_id'.

    The server owns the attribution: assessor, approver, revoked_by,
    created_at and the whole scope are stamped from your identity and
    overwrite anything you send.

    Only a REVOCATION is pinned to exactly previous + 1, because the
    server copies that prior revision forward. An ordinary superseding
    revision is merely inserted, so its (id, revision) must be unused —
    and since only the highest revision of an id is ever consulted, one
    written below the current high-water mark is accepted and then inert.
    Nothing refuses it, so raise the number yourself.

    REVOCATION IS A LATER REVISION, never a delete: re-send the same 'id'
    with 'revision' exactly one higher and a 'revoked_at'. Everything else
    in that body is ignored — the server carries the previous revision
    forward and overlays only those two fields, so the original author's
    attribution survives and yours is recorded separately.

    An attestation counts only while approved, unrevoked, inside its
    window, AND while its framework version, control key and scope still
    match. Editing an assignment's scope silently orphans the attestations
    written under the old one.

    \b
    Examples:
      limacharlie cloudsec compliance attest --assignment prod-scope --input-file att.json
      limacharlie cloudsec compliance attest --attestation '{"id":"a1","revision":1,...}'
    """
    attestation = _load_json_object_arg(
        inline=attestation_json,
        inline_hint="--attestation",
        input_file=input_file,
        file_hint="--input-file",
        what="the attestation revision",
        shape_msg="must decode to a JSON object (an attestation revision)",
    )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.create_compliance_attestation(
        attestation, framework=framework, assignment=assignment))


@compliance_group.command("events")
@click.option("--assignment", default=None,
              help="Assignment name (default: the whole estate). There is "
                   "deliberately no framework selector — events are keyed on "
                   "the assignment alone.")
@click.option("--days", default=None, type=int,
              help="Lookback in days. Default 90, ceiling 3650 — and an ask "
                   "ABOVE the ceiling falls back to the DEFAULT rather than "
                   "clamping to it, so --days 5000 is 90 days, not 3650.")
@click.option("--limit", default=None, type=int,
              help="Maximum events. Default 200, ceiling 1000, with the same "
                   "fall-back-to-default behaviour.")
@pass_context
def compliance_events(ctx, assignment, days, limit) -> None:
    """The compliance drift stream: material control-state changes.

    CHANGE-ONLY: an event is appended only when a control's result
    fingerprint moves, so a control that stayed PASS across ten runs
    produces one event, not ten. An empty window means "nothing moved",
    never "nothing ran".

    \b
    Examples:
      limacharlie cloudsec compliance events --days 30
      limacharlie cloudsec compliance events --assignment prod-scope --limit 500
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_compliance_events(
        assignment=assignment, days=days, limit=limit))


@compliance_group.command("export")
@click.option("--run-id", required=True,
              help="The immutable run id, as 'compliance runs' returns it.")
@click.option("--format", "fmt", default=None,
              type=click.Choice(["json", "csv", "pdf"]),
              help="Artifact format (default json).")
@click.option("--brand", default=None,
              help="PDF only: the heading (default 'LimaCharlie Cloud Security').")
@click.option("-o", "--output", "output_path", default=None,
              help="Write the decoded document here. Omit to print the "
                   "envelope, whose 'content' is base64.")
@pass_context
def compliance_export(ctx, run_id, fmt, brand, output_path) -> None:
    """Render a stored compliance run as a deterministic artifact.

    Reads the STORED run, never the live estate, and the JSON snapshot
    carries no generation timestamp on purpose: exporting the same run id
    a year from now returns the same bytes.

    The PDF is an executive handoff, one line per control, with non-ASCII
    replaced. Use json or csv when something downstream has to parse it.

    \b
    Examples:
      limacharlie cloudsec compliance export --run-id 9f2c... -o run.json
      limacharlie cloudsec compliance export --run-id 9f2c... --format pdf -o run.pdf
    """
    cs = _get_cloudsec(ctx)
    result = cs.export_compliance_run(run_id, fmt=fmt, brand=brand)
    if output_path is None:
        _output(ctx, result)
        return
    content = result.get("content")
    if content is None:
        raise click.ClickException(
            f"the export of run '{run_id}' carried no content to write")
    # The server emits the document as raw bytes; this JSON transport
    # base64-encodes them on the way out. Decode a string, but accept bytes
    # as-is rather than failing on a transport that did not encode them —
    # the caller asked for a file, and guessing wrong here would write
    # nothing at all.
    if isinstance(content, str):
        try:
            content = base64.b64decode(content, validate=True)
        except Exception as e:
            raise click.ClickException(
                f"the export of run '{run_id}' did not decode as base64: {e}")
    elif not isinstance(content, (bytes, bytearray)):
        raise click.ClickException(
            f"the export of run '{run_id}' carried a "
            f"{type(content).__name__} where the document was expected")
    with open(output_path, "wb") as f:
        f.write(content)
    click.echo(f"Wrote {len(content)} bytes to {output_path}.")


@compliance_group.command("schedules")
@pass_context
def compliance_schedules(ctx) -> None:
    """List the org's recurring compliance assessment schedules.

    \b
    Example:
      limacharlie cloudsec compliance schedules
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_compliance_schedules())


@compliance_group.command("schedule-set")
@click.option("--schedule", "schedule_json", default=None,
              help="The schedule as inline JSON.")
@click.option("--input-file", default=None,
              help="Read the schedule from a JSON/YAML file.")
@pass_context
def compliance_schedule_set(ctx, schedule_json, input_file) -> None:
    """Create or revise a recurring compliance assessment schedule.

    Required: 'id', 'assignment', 'framework_id', 'owner', 'cadence'
    (weekly or monthly), 'delivery' (output, email or webhook),
    'destination_ref', 'formats' (a non-empty list of json/csv/pdf with no
    duplicates), 'next_run_at' and 'revision' (an integer >= 1).
    'enabled' is optional.

    'destination_ref' must be an output:// or secret:// reference —
    credentials and webhook secrets are never carried inline.

    'revision' is an optimistic-concurrency token, not a version label: an
    edit must RAISE it (any higher value, not strictly +1). A lower
    revision is refused; the same revision is a no-op if the content is
    identical and a refusal if it is not. 'created_by' and 'updated_by'
    are stamped from your identity, and 'created_by' on an existing
    schedule is immutable.

    \b
    Example:
      limacharlie cloudsec compliance schedule-set --input-file schedule.json
    """
    schedule = _load_json_object_arg(
        inline=schedule_json,
        inline_hint="--schedule",
        input_file=input_file,
        file_hint="--input-file",
        what="the schedule",
        shape_msg="must decode to a JSON object (a compliance schedule)",
    )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.set_compliance_schedule(schedule))


# ---------------------------------------------------------------------------
# azure subgroup
# ---------------------------------------------------------------------------

@group.group("azure")
def azure_group() -> None:
    """Azure-specific views of the estate."""


@azure_group.command("scope-hierarchy")
@pass_context
def azure_scope_hierarchy(ctx) -> None:
    """Azure scope containment: tenant, management group, subscription,
    resource group, resource.

    'traversable' is false, and that is a CONTRACT rather than a status
    that might change. Containment is held outside the property graph on
    purpose: it can explain inherited authorization, but it must never
    become a free traversal step in a graph query, because "contained by"
    is not "can reach".

    \b
    Example:
      limacharlie cloudsec azure scope-hierarchy
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_azure_scope_hierarchy())


# ---------------------------------------------------------------------------
# chokepoint subgroup
# ---------------------------------------------------------------------------

@group.group("chokepoint")
def chokepoint_group() -> None:
    """Estate-wide chokepoints: list, dismiss, restore."""


@chokepoint_group.command("list")
@pass_context
def chokepoint_list(ctx) -> None:
    """Estate-wide chokepoints ranked by attack paths broken.

    \b
    Example:
      limacharlie cloudsec chokepoint list
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_chokepoints())


@chokepoint_group.command("dismiss")
@click.argument("urn")
@click.option("--reason", default=None, help="Optional reason recorded with the dismissal.")
@pass_context
def chokepoint_dismiss(ctx, urn, reason) -> None:
    """Dismiss the choke point at URN from the risk overview.

    \b
    Example:
      limacharlie cloudsec chokepoint dismiss "lcrn:..." --reason "planned decom"
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.dismiss_chokepoint(urn, reason=reason))


@chokepoint_group.command("restore")
@click.argument("urn")
@pass_context
def chokepoint_restore(ctx, urn) -> None:
    """Restore (un-dismiss) the choke point at URN.

    \b
    Example:
      limacharlie cloudsec chokepoint restore "lcrn:..."
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.restore_chokepoint(urn))


# ---------------------------------------------------------------------------
# resolve subgroup
# ---------------------------------------------------------------------------

@group.group("resolve")
def resolve_group() -> None:
    """Sensor <-> cloud asset resolution (fusion mapping)."""


@resolve_group.command("sensors")
@click.argument("sids", nargs=-1, required=True)
@pass_context
def resolve_sensors(ctx, sids) -> None:
    """Resolve SIDS to the cloud asset each sensor runs on.

    Any number of SIDs — requests are chunked automatically.

    \b
    Example:
      limacharlie cloudsec resolve sensors <SID1> <SID2>
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.resolve_sensors(list(sids)))


@resolve_group.command("assets")
@click.argument("urns", nargs=-1, required=True)
@pass_context
def resolve_assets(ctx, urns) -> None:
    """Resolve asset URNS to the sensors running on each.

    Any number of URNs — requests are chunked automatically.

    \b
    Example:
      limacharlie cloudsec resolve assets "lcrn:...instance/web-1"
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.resolve_assets(list(urns)))


# ---------------------------------------------------------------------------
# caasm subgroup
# ---------------------------------------------------------------------------

@group.group("caasm")
def caasm_group() -> None:
    """CAASM: third-party asset inventory, coverage gaps, policy, ingest."""


@caasm_group.command("assets")
@click.option("--kind", "kinds", multiple=True, help="Asset kind, for example device or user; repeatable (OR).")
@click.option("--source", "sources", multiple=True, help="Observing tool; repeatable (OR).")
@click.option("--posture-encryption", multiple=True, help="Reported encryption value; repeatable. Empty selects unreported.")
@click.option("--posture-screen-lock", multiple=True, help="Reported screen-lock value; repeatable. Empty selects unreported.")
@click.option("--posture-compromised", multiple=True, help="Reported compromised value; repeatable. Empty selects unreported.")
@click.option("--posture-managed", multiple=True, help="Reported managed value; repeatable. Empty selects unreported.")
@click.option("--sort", default=None, type=click.Choice(["urn", "last_seen"]),
              help="Stable urn order (default) or newest observation first.")
@click.option("-q", "--search", "q", default=None, help="Substring filter over asset urn/name.")
@_paging_options
@pass_context
def caasm_assets(ctx, q, kinds, sources, posture_encryption, posture_screen_lock,
                 posture_compromised, posture_managed, sort, cursor, limit) -> None:
    """The merged third-party asset inventory.

    \b
    Example:
      limacharlie cloudsec caasm assets -q laptop --limit 50
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_caasm_assets(
        q=q, kind=list(kinds) or None, source=list(sources) or None,
        posture_encryption=list(posture_encryption) or None,
        posture_screen_lock=list(posture_screen_lock) or None,
        posture_compromised=list(posture_compromised) or None,
        posture_managed=list(posture_managed) or None, sort=sort,
        cursor=cursor, limit=limit,
    ))


@caasm_group.command("coverage")
@click.option("--status", "statuses", multiple=True, help="Filter by finding status; repeatable (OR).")
@click.option("--severity", "severities", multiple=True, help="Filter by severity; repeatable (OR).")
@click.option("-q", "--search", "q", default=None, help="Substring search.")
@_sort_options
@_paging_options
@pass_context
def caasm_coverage(ctx, statuses, severities, q, sort, order, cursor, limit) -> None:
    """Coverage-gap findings (assets missing a required tool).

    \b
    Example:
      limacharlie cloudsec caasm coverage --status open --severity HIGH
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.list_caasm_coverage(
        status=list(statuses) or None,
        severity=list(severities) or None,
        q=q, sort=sort, order=order, cursor=cursor, limit=limit,
    ))


@caasm_group.group("policy")
def caasm_policy_group() -> None:
    """The expected-coverage policy."""


@caasm_policy_group.command("get")
@pass_context
def caasm_policy_get(ctx) -> None:
    """Get the stored expected-coverage policy.

    \b
    Example:
      limacharlie cloudsec caasm policy get
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_caasm_policy())


@caasm_policy_group.command("set")
@click.option("--policy-json", default=None, help="The policy as inline JSON ({expect:[...]}).")
@click.option("--input-file", default=None, type=click.Path(exists=True, dir_okay=False),
              help="Read the policy from a JSON or YAML file.")
@pass_context
def caasm_policy_set(ctx, policy_json, input_file) -> None:
    """Set (upsert) the expected-coverage policy.

    The policy can also be piped via stdin (JSON or YAML).

    \b
    Example:
      limacharlie cloudsec caasm policy set --input-file policy.yaml
    """
    policy = _load_json_object_arg(
        inline=policy_json, inline_hint="--policy-json",
        input_file=input_file, file_hint="--input-file",
        what="the policy",
        shape_msg="must decode to a JSON object ({expect:[...]})",
    )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.set_caasm_policy(policy))


@caasm_group.command("ingest")
@click.option("--source", required=True,
              help="The CAASM source the records come from (e.g. sentinelone, "
                   "crowdstrike, defender, okta, entraid, ms_graph, wiz); "
                   "validated server-side.")
@click.option("--records-file", default=None, type=click.Path(exists=True, dir_okay=False),
              help="JSON or YAML file holding an array of raw vendor-shaped records.")
@click.option("--record-json", default=None, help="A single raw record as inline JSON.")
@click.option("--policy-json", default=None, help="Optional inline coverage policy override (JSON).")
@pass_context
def caasm_ingest(ctx, source, records_file, record_json, policy_json) -> None:
    """Ingest raw third-party asset records into the merged inventory.

    \b
    Examples:
      limacharlie cloudsec caasm ingest --source okta --records-file users.json
      limacharlie cloudsec caasm ingest --source crowdstrike --record-json '{...}'
    """
    _one_of("the records", records_file=records_file, record_json=record_json)
    records = None
    record = None
    if records_file:
        records = _load_file(records_file, "--records-file")
        # Unconditional: a file whose content is `null` (or any non-array)
        # must not slip through as a silent records-less ingest.
        if not isinstance(records, list):
            raise click.BadParameter(
                "must decode to a JSON array of records", param_hint="--records-file",
            )
    else:
        record = _parse_json_opt(record_json, "--record-json")
        if not isinstance(record, dict):
            raise click.BadParameter("must decode to a JSON object", param_hint="--record-json")
    policy = None
    if policy_json:
        policy = _parse_json_opt(policy_json, "--policy-json")
        if not isinstance(policy, dict):
            raise click.BadParameter("must decode to a JSON object", param_hint="--policy-json")
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.caasm_ingest(
        source, records=records, record=record, policy=policy,
    ))


# ---------------------------------------------------------------------------
# provider subgroup
# ---------------------------------------------------------------------------

@group.group("provider")
def provider_group() -> None:
    """Provider preflight + coverage manifests (configs live in the cloudsec_provider hive)."""


@provider_group.command("manifest")
@click.option("--type", "provider_type", default=None,
              help="Fetch a single provider's manifest (e.g. gcp, aws, azure, okta); "
                   "omit to list every provider the org has a manifest or a sweep for.")
@pass_context
def provider_manifest(ctx, provider_type) -> None:
    """Per-provider coverage manifests (what CAN be collected vs what was).

    \b
    Examples:
      limacharlie cloudsec provider manifest
      limacharlie cloudsec provider manifest --type gcp
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_provider_manifests(provider_type=provider_type))


@provider_group.command("m365-certificate")
@click.argument("connection")
@click.option("--client-id", default=None, help="Entra application's client id (GUID).")
@click.option("--replace", is_flag=True, default=False,
              help="Replace the stored key pair immediately. Existing authentication may stop until you upload the new public certificate.")
@click.option("--out", "output_path", default=None, type=click.Path(dir_okay=False),
              help="Save the public DER certificate as a .cer file for Entra upload.")
@pass_context
def provider_m365_certificate(ctx, connection, client_id, replace, output_path) -> None:
    """Generate an Entra/Microsoft 365 connection certificate.

    Requires cloudsec.set and secret.set. The private key stays in the
    organization's secret store. Repeat calls return the existing certificate.
    Upload the public certificate to your Entra app registration and use the
    returned credentials reference in your cloudsec_provider record.

    \b
    Example:
      limacharlie cloudsec provider m365-certificate my-entra --out connection.cer
    """
    result = _get_cloudsec(ctx).mint_m365_certificate(
        connection, client_id=client_id, replace=replace,
    )
    if output_path:
        try:
            certificate = base64.b64decode(result["certificate"], validate=True)
            if not certificate:
                raise ValueError("empty certificate")
        except (KeyError, TypeError, ValueError):
            raise click.ClickException("server did not return a valid public certificate") from None
        try:
            with open(output_path, "wb") as destination:
                destination.write(certificate)
        except OSError as error:
            raise click.ClickException("cannot write public certificate: %s" % error) from error
    _output(ctx, result)


@provider_group.command("test")
@click.option("--provider-json", default=None,
              help="The provider record (cloudsec_provider hive shape) as inline JSON.")
@click.option("--input-file", default=None, type=click.Path(exists=True, dir_okay=False),
              help="Read the provider record from a JSON or YAML file.")
@pass_context
def provider_test(ctx, provider_json, input_file) -> None:
    """Preflight a provider configuration (credentials are never stored).

    The record can also be piped via stdin (JSON or YAML).

    \b
    Example:
      limacharlie cloudsec provider test --input-file provider.yaml
    """
    provider = _load_json_object_arg(
        inline=provider_json, inline_hint="--provider-json",
        input_file=input_file, file_hint="--input-file",
        what="the provider record",
        shape_msg="must decode to a JSON object (cloudsec_provider record shape)",
    )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.test_provider(provider))


# ---------------------------------------------------------------------------
# policy subgroup (cloudsec_policy authoring aids)
# ---------------------------------------------------------------------------

@group.group("policy")
def policy_group() -> None:
    """cloudsec_policy authoring aids: vocabulary + live autocomplete.

    The policies themselves are hive records (limacharlie hive list
    cloudsec_policy); these are the read-only helpers the rule form
    uses. See also the 'simulate' subgroup to preview a matcher.
    """


@policy_group.command("vocabulary")
@pass_context
def policy_vocabulary(ctx) -> None:
    """The server-driven cloudsec_policy authoring vocabulary.

    \b
    Example:
      limacharlie cloudsec policy vocabulary
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.get_policy_vocabulary())


@policy_group.command("suggest")
@click.option("--dimension", required=True, type=_SUGGEST_DIMENSION_CHOICES,
              help="Which matcher dimension to suggest values for (name/account).")
@click.option("-q", "--search", "q", required=True,
              help="The typed fragment to match (case-insensitive substring).")
@click.option("--target", default=None, type=_SIMULATE_TARGET_CHOICES,
              help="Narrow the walked resource family to the rule set being edited.")
@click.option("--limit", default=None, type=int,
              help="Max suggestions (default 20, cap 50).")
@pass_context
def policy_suggest(ctx, dimension, q, target, limit) -> None:
    """Live matcher-value autocomplete from the org's own inventory.

    \b
    Examples:
      limacharlie cloudsec policy suggest --dimension name -q prod
      limacharlie cloudsec policy suggest --dimension account -q 1234 --limit 10
    """
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.suggest_policy_values(
        dimension, q, target=target, limit=limit,
    ))


# ---------------------------------------------------------------------------
# simulate subgroup ("Simulate" policy preflights)
# ---------------------------------------------------------------------------

@group.group("simulate")
def simulate_group() -> None:
    """Preview a cloudsec_policy matcher against the estate (read-only).

    Both previews evaluate an IN-EDIT matcher against the org's current
    data with the exact semantics the engine applies, so a typo is
    visible before you save the policy. Nothing is persisted.
    """


@simulate_group.command("resources")
@click.option("--rules-json", default=None,
              help="The matcher rules as inline JSON (an array of rule objects).")
@click.option("--input-file", default=None, type=click.Path(exists=True, dir_okay=False),
              help="Read the rules (JSON array) from a JSON or YAML file.")
@click.option("--target", default=None, type=_SIMULATE_TARGET_CHOICES,
              help="Which rule set is simulated (default any); scopes the walked family.")
@click.option("--surface", default=None, type=_SIMULATE_SURFACE_CHOICES,
              help="Validate against the policy surface that will store the rule.")
@click.option("--resource-type", "resource_types", multiple=True,
              help="Explicit resource_type narrowing (exclusions rules); repeatable.")
@click.option("--sample-limit", default=None, type=int,
              help="Sample size to return (default 25, cap 100).")
@pass_context
def simulate_resources(ctx, rules_json, input_file, target, surface, resource_types,
                       sample_limit) -> None:
    """Preview a resource-matcher rule set against the stored inventory.

    The rules can also be piped via stdin (JSON or YAML array).

    \b
    Examples:
      limacharlie cloudsec simulate resources \\
          --rules-json '[{"name_glob":"prod-*"}]' --target data_store
      limacharlie cloudsec simulate resources --input-file rules.yaml
    """
    rules = _load_json_array_arg(
        inline=rules_json, inline_hint="--rules-json",
        input_file=input_file, file_hint="--input-file",
        what="the rules",
        shape_msg="must decode to a JSON array of rule objects",
    )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.simulate_resource_match(
        rules, target=target, surface=surface,
        resource_types=list(resource_types) or None,
        sample_limit=sample_limit,
    ))


@simulate_group.command("findings")
@click.option("--match-json", default=None,
              help="The suppression matcher as inline JSON (an object; {} allowed).")
@click.option("--input-file", default=None, type=click.Path(exists=True, dir_okay=False),
              help="Read the match object from a JSON or YAML file.")
@click.option("--sample-limit", default=None, type=int,
              help="Sample size to return (default 25, cap 100).")
@pass_context
def simulate_findings(ctx, match_json, input_file, sample_limit) -> None:
    """Preview a suppression matcher against the org's OPEN findings.

    The match object can also be piped via stdin (JSON or YAML). An empty
    match ({}) is valid: it matches everything up to the default severity
    ceiling.

    \b
    Examples:
      limacharlie cloudsec simulate findings \\
          --match-json '{"finding_class":"misconfig","max_severity":"LOW"}'
      limacharlie cloudsec simulate findings --input-file match.yaml
    """
    match = _load_json_object_arg(
        inline=match_json, inline_hint="--match-json",
        input_file=input_file, file_hint="--input-file",
        what="the match",
        shape_msg="must decode to a JSON object (a suppression matcher; {} allowed)",
    )
    cs = _get_cloudsec(ctx)
    _output(ctx, cs.simulate_finding_match(match, sample_limit=sample_limit))


# ---------------------------------------------------------------------------
# export subgroup (CSV)
# ---------------------------------------------------------------------------

def _emit_csv(ctx: click.Context, csv_text: str, output_path: str | None) -> None:
    """Write a CSV export to a file (-o) or stdout.

    The CSV is raw data, not a structured object — it bypasses the
    --output format machinery on purpose.
    """
    if output_path:
        with open(output_path, "w", encoding="utf-8", newline="") as f:
            f.write(csv_text)
        if not ctx.obj.quiet:
            click.echo(f"wrote {output_path}", err=True)
    else:
        click.echo(csv_text, nl=False)


def _export_chunk_options(f):
    f = click.option("--max-rows", default=None, type=click.IntRange(1, 100000),
                     help="Bound findings/inventory CSV to roughly this many rows, rounded to 1000-row pages. Read the trailing next_cursor comment.")(f)
    return click.option("--cursor", default=None,
                        help="Resume token from a bounded export; requires --max-rows and unchanged filters.")(f)


def _export_output_option(f):
    return click.option(
        "-o", "--output-file", "output_path", default=None,
        type=click.Path(dir_okay=False, writable=True),
        help="Write the CSV to this file instead of stdout.",
    )(f)


@group.group("export")
def export_group() -> None:
    """CSV exports of the read surface.

    The server walks the FULL filtered set (no pagination), capped at
    100k rows; a trailing '#' comment row marks a truncated export.
    """


@export_group.command("findings")
@_export_chunk_options
@_finding_filter_options
@click.option("--cause", default=None,
              help="Exact shared-fix cause key, as 'cloudsec finding causes' "
                   "returns it. Scopes the export to the findings that one "
                   "edit would close; an unknown key exports nothing.")
@_sort_options
@_export_output_option
@pass_context
def export_findings(ctx, has_iac_origin, iac_attributions, severities, finding_classes, statuses, accounts, repos,
                    image_urns, fix_states, exploit_bands, resource_types, grains,
                    source, owners, unassigned, sla_states, reachable, kev, q,
                    cause, sort, order, output_path, max_rows, cursor) -> None:
    """Export the (filtered) findings worklist as CSV.

    \b
    Examples:
      limacharlie cloudsec export findings -o findings.csv
      limacharlie cloudsec export findings --severity CRITICAL --status open
      limacharlie cloudsec export findings --owner alice@corp.com
    """
    if cursor and max_rows is None:
        raise click.UsageError("--cursor requires --max-rows for a resumable export")
    cs = _get_cloudsec(ctx)
    _emit_csv(ctx, cs.export_findings_csv(
        has_iac_origin=has_iac_origin,
        iac_attribution=list(iac_attributions) or None,
        severity=list(severities) or None,
        finding_class=list(finding_classes) or None,
        status=list(statuses) or None,
        account=list(accounts) or None,
        repo=list(repos) or None,
        image_urn=list(image_urns) or None,
        fix_state=list(fix_states) or None,
        exploit_band=list(exploit_bands) or None,
        resource_type=list(resource_types) or None,
        grain=list(grains) or None,
        cause=cause,
        source=source,
        owner=_selector_with_empty(owners, unassigned),
        sla=list(sla_states) or None,
        reachable=reachable,
        kev=kev,
        q=q,
        sort=sort,
        order=order,
        max_rows=max_rows, cursor=cursor,
    ), output_path)


@export_group.command("inventory")
@_export_chunk_options
@_inventory_filter_options
@_export_output_option
@pass_context
def export_inventory(ctx, has_iac_origin, resource_type, provider, account, region, q,
                     source_urn, all_accounts, account_empty, output_path, max_rows,
                     cursor) -> None:
    """Export the (filtered) cloud resource inventory as CSV.

    \b
    Examples:
      limacharlie cloudsec export inventory -o inventory.csv
      limacharlie cloudsec export inventory --provider okta
    """
    if cursor and max_rows is None:
        raise click.UsageError("--cursor requires --max-rows for a resumable export")
    cs = _get_cloudsec(ctx)
    _emit_csv(ctx, cs.export_inventory_csv(
        resource_type=resource_type, provider=provider, account=account,
        region=region, q=q, source_urn=source_urn, has_iac_origin=has_iac_origin,
        max_rows=max_rows, cursor=cursor,
        account_empty=_inventory_account_empty(
            account, all_accounts, account_empty),
    ), output_path)


@export_group.command("compliance")
@click.option("--framework", default=None,
              help="Framework id (default cis-gcp); ignored when --assignment is set.")
@click.option("--assignment", default=None,
              help="Named scoped assignment to evaluate instead of the whole estate.")
@_export_output_option
@pass_context
def export_compliance(ctx, framework, assignment, output_path) -> None:
    """Export a compliance assessment as CSV.

    \b
    Examples:
      limacharlie cloudsec export compliance -o cis-gcp.csv
      limacharlie cloudsec export compliance --framework cis-aws -o cis-aws.csv
    """
    cs = _get_cloudsec(ctx)
    _emit_csv(ctx, cs.export_compliance_csv(
        framework=framework, assignment=assignment,
    ), output_path)


@export_group.command("query")
@click.option("--named", default=None, help="A query-pack name (see 'query list').")
@click.option("--text", default=None, help="A text query.")
@click.option("--query-json", default=None, help="A raw query DSL object as JSON.")
@click.option("--project", type=click.Choice(["graph"]), default=None,
              help="Also return a drawable projection: 'graph' adds an induced subgraph over the matched URNs.")
@_export_output_option
@pass_context
def export_query(ctx, named, text, query_json, project, output_path) -> None:
    """Run a graph query and export the rows as CSV.

    \b
    Examples:
      limacharlie cloudsec export query --named public_data_stores -o rows.csv
    """
    _one_of("the query", named=named, text=text, query_json=query_json)
    query = None
    if query_json:
        query = _parse_json_opt(query_json, "--query-json")
        if not isinstance(query, dict):
            raise click.BadParameter("must decode to a JSON object", param_hint="--query-json")
    cs = _get_cloudsec(ctx)
    _emit_csv(ctx, cs.export_query_csv(
        named=named, text=text, query=query, project=project,
    ), output_path)


@code_group.group("iac-map")
def code_iac_map() -> None:
    """Extract sanitized IaC evidence locally, then push it explicitly."""


@code_iac_map.command("extract")
@click.option("--input", "input_path", required=True, type=click.Path(exists=True, dir_okay=False), help="Local terraform show -json file; raw bytes never leave this machine.")
@click.option("--source-kind", required=True, type=click.Choice(["state_identity", "plan_desired"]), help="State identity only, or allowlisted desired plan booleans.")
@click.option("--repository", required=True, help="Repository owner/name.")
@click.option("--commit", required=True, help="Full source commit (40 or 64 lowercase hex characters).")
@click.option("--workspace", default="default", show_default=True, help="Workspace identity; never evaluated as an expression.")
@click.option("--provider", default="github", type=click.Choice(["github", "gitlab", "bitbucket"]), show_default=True)
@click.option("--tool", default="terraform", type=click.Choice(["terraform", "opentofu"]), show_default=True)
@click.option("--observed-at", default=None, help="RFC3339 observation timestamp; default is extraction time.")
def code_iac_map_extract(input_path, source_kind, repository, commit, workspace, provider, tool, observed_at) -> None:
    """Write sanitized lc-iac-map/v1 JSON to stdout without authenticating.

    Install the iac-map-extract binary from the LimaCharlie scanner distribution
    on PATH. It reads a local show-json file offline, retaining no source or
    secrets. State is identity-only. Plan output includes only allowlisted
    booleans. A partial result is honest incomplete evidence, never absence.
    Upload is a separate explicit push command.
    """
    import shutil
    from ..sdk.iac_map import MAX_BYTES, validate_iac_map
    binary = shutil.which("iac-map-extract")
    if binary is None:
        raise click.ClickException("install the scanner's iac-map-extract binary on PATH, then retry")
    args = [binary, "--input", os.path.abspath(input_path), "--source-kind", source_kind,
            "--repository", repository, "--commit", commit, "--workspace", workspace,
            "--provider", provider, "--tool", tool]
    if observed_at:
        args.extend(["--observed-at", observed_at])
    # The trusted offline binary has its own byte/node/time caps. Do not pass
    # SDK tokens/environment to it or relay potentially sensitive error output.
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=subprocess.DEVNULL, timeout=120, check=False,
                                    env={"PATH": os.defpath})
            output.seek(0)
            raw = output.read(MAX_BYTES + 1)
            if result.returncode != 0:
                raise ValueError("extractor refused input")
            raw = validate_iac_map(raw)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise click.ClickException("offline IaC extraction failed; use bounded terraform show -json input and verify the metadata") from None
    click.get_binary_stream("stdout").write(raw.rstrip(b"\n") + b"\n")


@code_iac_map.command("push")
@click.option("--input", "input_path", required=True, type=click.Path(exists=True, dir_okay=False), help="Local sanitized lc-iac-map/v1 JSON, at most 20 MiB; 30 uploads/minute per identity, with bounded 429 backoff. Raw state/plans are refused.")
@pass_context
def code_iac_map_push(ctx, input_path) -> None:
    """Push only locally sanitized IaC JSON; requires cloudsec.set.

    Run iac-map extract first. No source code or raw Terraform state/plan is
    uploaded. Failed/partial snapshots preserve prior mappings, and identical
    published replay writes nothing. Feature availability depends on rollout.
    """
    from ..sdk.iac_map import MAX_BYTES, validate_iac_map
    try:
        with open(input_path, "rb") as source:
            raw = validate_iac_map(source.read(MAX_BYTES + 1))
    except (OSError, ValueError):
        raise click.ClickException("invalid sanitized IaC map; run cloudsec code iac-map extract first") from None
    cloudsec = _get_cloudsec(ctx)
    document = json.loads(raw)
    result = cloudsec.push_iac_map(raw)
    receipt = result.get("result", {})
    if receipt.get("status") != "processing":
        _output(ctx, result)
        return
    digest = receipt.get("hash")
    if not isinstance(digest, str) or len(digest) != 64:
        raise click.ClickException("IaC map receipt is missing its hash; retry the push")
    selectors = {
        "repository": document["repository"]["name"],
        "provider": document["repository"]["provider"],
        "workspace": document["workspace"],
        "source_kind": document["source_kind"],
        "hash": digest,
    }
    deadline = time.monotonic() + 15 * 60
    retries = 0
    while time.monotonic() < deadline:
        time.sleep(2)
        status = cloudsec.get_iac_map_status(**selectors).get("status")
        if status == "published":
            receipt["status"] = "published"
            _output(ctx, result)
            return
        if status == "retryable":
            if retries >= 5:
                raise click.ClickException("IaC map worker interrupted repeatedly; retry the same push")
            result = cloudsec.push_iac_map(raw)
            receipt = result.get("result", {})
            if receipt.get("status") == "published":
                _output(ctx, result)
                return
            if receipt.get("status") != "processing":
                raise click.ClickException("IaC map resubmission returned an invalid receipt")
            digest = receipt.get("hash")
            if not isinstance(digest, str) or len(digest) != 64:
                raise click.ClickException("IaC map resubmission is missing its hash")
            selectors["hash"] = digest
            retries += 1
        elif status == "superseded":
            raise click.ClickException("IaC map was superseded by a newer document")
        elif status != "processing":
            raise click.ClickException("IaC map status is unavailable; retry the same push")
    raise click.ClickException("IaC map is still processing; retry the same push to check its status")


@code_iac_map.command("status")
@click.option("--repository", required=True, help="Repository owner/name from the sanitized map.")
@click.option("--provider", required=True,
              type=click.Choice(["github", "gitlab", "bitbucket"]),
              help="Source-control provider from the sanitized map.")
@click.option("--workspace", required=True, help="Workspace from the sanitized map.")
@click.option("--source-kind", required=True,
              type=click.Choice(["state_identity", "plan_desired"]),
              help="Source kind from the sanitized map.")
@click.option("--hash", "receipt_hash", required=True,
              help="64-character lowercase content hash from the push receipt.")
@pass_context
def code_iac_map_status(ctx, repository, provider, workspace, source_kind,
                        receipt_hash) -> None:
    """Read one exact IaC map receipt; requires cloudsec.set.

    A processing receipt is not yet visible. Retryable means the same sanitized
    document may be pushed again; superseded means a newer map replaced it.
    Only published means the map is visible. The command exits successfully
    when the status read succeeds, so check the returned status before using
    the map as evidence.
    """
    if len(receipt_hash) != 64 or any(c not in "0123456789abcdef" for c in receipt_hash):
        raise click.BadParameter("must be 64 lowercase hexadecimal characters", param_hint="--hash")
    response = _get_cloudsec(ctx).get_iac_map_status(
        repository=repository, provider=provider, workspace=workspace,
        source_kind=source_kind, hash=receipt_hash)
    if not isinstance(response, dict) or response.get("status") not in (
            "processing", "published", "retryable", "superseded") or response.get("hash") != receipt_hash:
        raise click.ClickException("IaC map status response did not match the requested receipt")
    _output(ctx, response)


_EXPLAIN_ENTITY_RESOLVE = """\
Resolve one or more identifiers (up to 100) into User (eu_...) and
Host (eh_...) entities across EDR, Email Security and Cloud Security.
Returns candidates only; it never fetches cards. To resolve one
identifier and read its cards in one step use 'entity pivot'.

Requires cloudsec.get and an enabled Cloud Security subscription.
Identifiers the sightings index could use also need insight.evt.get;
without it the response carries sightings: "forbidden" and the
sighting-derived matches are omitted.

Common --type values (omit it and the shape is detected): email,
hostname, fqdn, ip, mac, ad_account (DOMAIN\\user), ad_account_short,
username, windows_sid, sensor_id, device_id, serial, cloud_instance_id,
aws_arn, graph_urn, entra_object_id, okta_user_id, gws_user_id,
github_login, github_user_id. The list is owned by the API and grows;
an unknown type is rejected by the API with a 400, not by this CLI.
--type applies to every --identifier in the call. --at (Unix seconds)
resolves an IP as of that time.

Reading the response:
  results[]          One per input: input, detected_types, matches,
                     possible, ambiguous.
  matches            Entities the identifier maps to. confidence is
                     'authoritative' (a unique, verified identifier)
                     or 'corroborated' (several independent sources
                     agree).
  possible           Unconfirmed candidates (confidence 'possible',
                     e.g. a bare username). Never treat as the same
                     entity without more evidence.
  ambiguous: true    The input maps to several CONFIRMED entities
                     (e.g. a shared hostname). Do NOT pick one;
                     inspect each or use a more specific identifier.
  approximate: true  A time-based IP match from sightings; the
                     holder interval is approximate.
  index_ready: false The index has not finished its first pass; empty
                     results mean "not indexed yet", not "unknown".
  feature_disabled   The reader is not enabled for this org.
  sources[]          Per-source freshness (last_success, stale).
  observed_matches[] Leads from other security products, see below.
  observations       Status of the observed lookups, see below.

Observed leads (other products' events). Adapter events from Sophos,
CrowdStrike, Office 365, Entra ID, Okta and Duo are read for devices.
Add selectors to look one up (up to 4 in total, needs insight.evt.get):
  --foreign-hostname NAME     a hostname another product reports.
  --observation-selector JSON a JSON object: {"type":"vendor_device_id",
      "platform":"sophos","value":"<device id>"} (optional "origin_sid";
      forward-compatible with new selector types). Platforms are
      currently sophos, crowdstrike, office365, entraid, okta, duo; the
      API validates them and rejects unknown ones with a 400.
--at pins the UTC day searched; without it the newest days are read
(30 days at most, 20 rows per panel). Answers are ONLY in
observed_matches[{selector, devices[], truncated?}], never in matches:
they are approximate LEADS (for example "same hostname and internal IP
observed that day"), not proof of the same machine, and never merge
entities. Each device carries a confidence (corroborated at most) and a
reason; describe it by that reason.
An input with --type hostname that the inventory does not know is also
looked up as a foreign hostname automatically, only when it has no
inventory or possible match and only in the room explicit selectors
leave under the 4-selector bound (untyped inputs never are).
observations.status: ok; incomplete (a bound cut the evidence);
unavailable (could not be read); forbidden (no insight.evt.get). Only
ok with nothing found means none; the others never do.
--identifier stays required: the API needs 1 to 100 identifiers even
when you pass selectors.

Examples:
  limacharlie cloudsec entity resolve --identifier alice@example.com
  limacharlie cloudsec entity resolve --identifier alice@example.com --identifier web-01 --identifier 'CORP\\alice'
  limacharlie cloudsec entity resolve --identifier 203.0.113.7 --type ip --at 1791000000
  limacharlie cloudsec entity resolve --identifier web-01 --foreign-hostname WEB-01
  limacharlie cloudsec entity resolve --identifier web-01 --observation-selector '{"type":"vendor_device_id","platform":"sophos","value":"<device id>"}'

Workflow: resolve (or pivot) -> get the card -> activity.
"""

_EXPLAIN_ENTITY_PIVOT = """\
Resolve ONE identifier and fetch the entity cards it unambiguously
names, in one step: 'what is this identifier?'.

Requires cloudsec.get and an enabled Cloud Security subscription.
Costs one resolve plus one card read per qualifying match; with
insight.evt.get each card read also runs a bounded observed-lead lookup
(30 days, capped queries and rows, short deadline).

Which cards are read: only for results that are NOT ambiguous, and only
for matches whose confidence is 'authoritative' or 'corroborated',
de-duplicated, at most 10. Ambiguous results and 'possible' matches
are never followed; they stay in 'candidates' for you to judge.

Reading the response:
  cards              Card responses exactly as 'entity get' returns
                     them (card, index_ready, redirect_to, ...).
  candidates         The raw resolve results (matches, possible,
                     ambiguous), always present. A non-empty
                     'possible' or ambiguous: true is unresolved.
  truncated: true    More than 10 cards qualified, or a card read
                     failed. The list is incomplete.
  card_errors[]      {entity_id, status: "unavailable"} for each card
                     that could not be read; retry with 'entity get'.
  index_ready        Every other top-level key of the resolve
                     response (index_ready, sources, sightings,
                     feature_disabled, ...) is passed through. No
                     cards are read when index_ready is not true or
                     feature_disabled is true; "no cards" then means
                     "not indexed yet / not enabled", not "unknown".
  observed_matches   Leads from other security products' events for
                     --foreign-hostname / --observation-selector (and
                     an unknown --type hostname input). LEADS, never
                     matches: they are NOT followed into cards and
                     never merge entities; weigh them yourself.
  observations       status ok | incomplete | unavailable | forbidden
                     (forbidden = no insight.evt.get). Only ok with
                     nothing found means none; the others never do.

Pass --type to skip shape detection (free text; the API validates it,
e.g. email, hostname, ip, ad_account, windows_sid, sensor_id,
github_login). --at (Unix seconds) resolves an IP as of that time and
pins the UTC day of selector lookups.

Selectors (up to 4 in total, same as 'entity resolve'): --foreign-hostname
NAME, and --observation-selector JSON such as
{"type":"vendor_device_id","platform":"sophos","value":"<device id>"}
(optional "origin_sid"). Platforms are currently sophos, crowdstrike,
office365, entraid, okta, duo; the API validates them. An input typed
--type hostname that the inventory does not know is also looked up as a
foreign hostname automatically, in the room explicit selectors leave
under the 4-selector bound. Observed lookups need insight.evt.get;
read them as leads described by their reason (for example "same hostname
and internal IP observed that day"), never as the same machine. Bounds: 30 days, 20 rows per panel.

Examples:
  limacharlie cloudsec entity pivot --identifier alice@example.com
  limacharlie cloudsec entity pivot --identifier web-01 --type hostname
  limacharlie cloudsec entity pivot --identifier 203.0.113.7 --type ip --at 1791000000
  limacharlie cloudsec entity pivot --identifier web-01 --observation-selector '{"type":"vendor_device_id","platform":"crowdstrike","value":"<device id>"}'

Workflow: pivot -> read cards -> 'entity activity --entity-id ...'.
"""

_EXPLAIN_ENTITY_GET = """\
Read the card of one entity by its opaque id (eu_... User, eh_... Host)
from resolve, pivot or search.

Requires cloudsec.get and an enabled Cloud Security subscription.
Recent sightings in the card and the observed panels (also_seen_as,
cloud_sign_ins) need insight.evt.get; without it the response has
sightings: "forbidden", recent_activity is omitted and observations
is forbidden.
--sightings-days (1..365, default 30) sets the recent-activity window.

Reading the response:
  card               entity (id, kind, display_name, attrs),
                     identifiers (type, value, confidence, sources,
                     first_seen/last_seen), relationships,
                     recent_activity, possible_matches (unconfirmed),
                     cloud context, pivots (where to look next and
                     the permission it needs), sources freshness.
  telemetry_sources  Attached adapter, Chrome profile and mailbox
                     sensors (sid, platform, identity_type, hostname,
                     identity_source). identity_source 'mapping' is a
                     customer-declared, unconfirmed identity; 'parser'
                     comes from a built-in parser.
  attrs.external     true when no directory-backed record has joined
                     this User (known only through an adapter, or
                     flagged external by its provider). It is not a
                     verdict that the actor is malicious. A Chrome
                     extension sensor (hostname <email>@<32 hex>)
                     attaches to the signed-in person's User, as a
                     telemetry source (identity_type email), not to a
                     Host; with no directory record matched that User
                     is attrs.external.
  card.also_seen_as  Host cards only: devices that OTHER security
                     products (Sophos, CrowdStrike, Office 365, Entra
                     ID, Okta, Duo) report and that may be this Host.
                     Each has confidence corroborated or possible, a
                     reason and approximate: true. LEADS ("same
                     hostname and internal IP observed that day"),
                     never proof of the same machine; entities are
                     never merged.
  card.cloud_sign_ins  Host and User cards: sampled sign-ins linked by
                     source address (Host) or principal (User). The
                     candidate Hosts of a sign-in are always possible
                     (shared NAT/VPN egress).
  observations       status ok | incomplete (a bound cut the
                     evidence) | unavailable (not readable now) |
                     forbidden (no insight.evt.get), with queries and
                     rows, and an optional reason: schema_missing,
                     deadline, query_budget, bounds or error. Only ok
                     with empty panels means none; incomplete,
                     unavailable and forbidden never do.
                     Bounds: 30 days, 20 rows per panel.
  redirect_to        The id was MERGED into another entity. The card
                     returned is the SURVIVOR's card, not the id you
                     asked for; use redirect_to from now on. If the
                     survivor is retired, card is null and
                     redirect_to is still set. The kind can change
                     across a redirect: an old eh_ Host id of a
                     Chrome browser profile now redirects to an eu_
                     User, so do not assume the kind you asked for.
  card: null         with index_ready: true  -> unknown id.
                     with index_ready: false -> not indexed yet; try
                     again later. Neither proves the entity does not
                     exist.
  feature_disabled   The reader is not enabled for this org.

Examples:
  limacharlie cloudsec entity get --entity-id eu_aaaaaaaaaaaaaaaaaaaaaaaaaa
  limacharlie cloudsec entity get --entity-id eh_aaaaaaaaaaaaaaaaaaaaaaaaaa --sightings-days 90

Workflow: resolve/pivot -> get -> activity (or sightings).
"""

_EXPLAIN_ENTITY_SEARCH = """\
Find entities by identifier PREFIX (at least two characters, at most
512 UTF-8 bytes): a display name, email, hostname, etc. Use it to
discover ids when you only know part of a name; use 'entity resolve'
or 'pivot' when you have the full identifier.

Requires cloudsec.get and an enabled Cloud Security subscription.
--kind user|host narrows the result. --limit is 1..100 per page.

Reading the response:
  entities[]         id, kind, display_name and 'matched' (the
                     identifier type/value that matched the prefix).
  next_cursor        Present and non-empty means MORE results exist:
                     pass it back with --cursor to continue. A page
                     is complete only when next_cursor is absent or
                     empty.
  index_ready: false The index has not finished its first pass; an
                     empty list is not "no such entity".

Examples:
  limacharlie cloudsec entity search --q alice
  limacharlie cloudsec entity search --q web- --kind host --limit 50
  limacharlie cloudsec entity search --q web- --kind host --cursor <next_cursor>

Workflow: search -> get --entity-id <id> -> activity.
"""

_EXPLAIN_ENTITY_SIGHTINGS = """\
Read one page of the raw sightings behind an entity: which sensor saw
which user, logon, internal/external IP or hostname, per day.

Requires cloudsec.get, an enabled Cloud Security subscription AND
insight.evt.get; without the latter the API answers HTTP 403
(resolve/get instead return sightings: "forbidden").

--kind user|logon|int_ip|ext_ip|hostname filters. --since is inclusive
and --until exclusive (Unix seconds). --limit is 1..500.

Reading the response:
  sightings[]        sid, kind, value, day, first_ts/last_ts and,
                     where known, user_entity_id / host_entity_id to
                     pivot into the related entity.
  best_effort: true  Always set: sightings are best-effort, deduped
                     intervals from collected events, not a complete
                     login audit. A missing sighting does NOT prove
                     the entity was inactive.
  next_cursor        Present and non-empty means more rows: pass it
                     back with --cursor. Page until it is absent.

Examples:
  limacharlie cloudsec entity sightings --entity-id eh_aaaaaaaaaaaaaaaaaaaaaaaaaa
  limacharlie cloudsec entity sightings --entity-id eh_aaaaaaaaaaaaaaaaaaaaaaaaaa --kind logon --since 1790000000 --limit 200
  limacharlie cloudsec entity sightings --entity-id eh_aaaaaaaaaaaaaaaaaaaaaaaaaa --cursor <next_cursor>

Workflow: resolve/pivot -> get -> sightings for the raw evidence.
"""

_EXPLAIN_ENTITY_ACTIVITY = """\
Cross-product activity for one entity: email, detections, sensor state
and cloud findings, each read with the CALLER's own permission for that
product. Defaults to all four sources and the last 30 days; the maximum
window is 30 days (--since/--until in Unix seconds). Select sources by
repeating --source email|detections|sensor|cloud.

Requires cloudsec.get and an enabled Cloud Security subscription, plus
per product: email needs mailsec.get (Email Security enabled),
detections need insight.det.get, sensor needs sensor.get.

Reading the response: one entry per requested source with
  status            ok | forbidden (you lack the permission) |
                    not_subscribed (product not enabled) |
                    unavailable | timeout.
  items             Bounded list of activity items.
  truncated         true means items were cut off.
  link              A full-view link into the product.
Anything other than status ok, and any truncated source, is UNKNOWN
and never evidence of no activity. The window filters email and
detections (and the host sightings used to select sensors); sensor
state and open cloud findings are current, not windowed.

Examples:
  limacharlie cloudsec entity activity --entity-id eu_aaaaaaaaaaaaaaaaaaaaaaaaaa
  limacharlie cloudsec entity activity --entity-id eh_aaaaaaaaaaaaaaaaaaaaaaaaaa --source sensor --source cloud
  limacharlie cloudsec entity activity --entity-id eu_aaaaaaaaaaaaaaaaaaaaaaaaaa --since 1790000000 --until 1791000000

Workflow: resolve/pivot -> get -> activity for what the entity did.
"""


@group.group("entity")
def entity_group() -> None:
    """Entity Pivot: resolve User/Host identifiers, cards and activity.

    Possible matches are unconfirmed. Missing or truncated activity does not
    establish absence. Reads need cloudsec.get and Cloud Security enabled.
    Observed leads from other security products (resolve/pivot selectors,
    card also_seen_as and cloud_sign_ins) also need insight.evt.get and are
    approximate, never a merge.

    \b
    Typical flow:
      pivot       One identifier -> candidates plus the cards it names
      resolve     Up to 100 identifiers -> candidates only
      search      Find ids by identifier prefix
      get         Read one entity card
      activity    Email, detections, sensor and cloud activity
      sightings   Raw best-effort sightings (needs insight.evt.get)
    """


def _observation_selector_options(f):
    """The observed-pivot selector flags shared by resolve and pivot."""
    f = click.option(
        "--observation-selector", "observation_selector_json", multiple=True,
        help="Selector as a JSON object, e.g. "
             "'{\"type\":\"vendor_device_id\",\"platform\":\"sophos\",\"value\":\"ID\"}'. "
             "Optional origin_sid. Repeatable; at most 4 selectors in total "
             "with --foreign-hostname. The API validates types and platforms. "
             "Needs insight.evt.get.")(f)
    return click.option(
        "--foreign-hostname", "foreign_hostnames", multiple=True,
        help="Look the hostname up in other security products' events "
             "(selector type foreign_hostname). Repeatable; at most 4 "
             "selectors in total. Needs insight.evt.get.")(f)


def _observation_selectors(foreign_hostnames, observation_selector_json):
    """Build the selector list from the CLI flags, or None when none were given."""
    selectors = [{"type": "foreign_hostname", "value": name} for name in foreign_hostnames]
    for raw in observation_selector_json:
        try:
            selector = json.loads(raw)
        except ValueError as exc:
            raise click.BadParameter(f"not valid JSON: {exc}", param_hint="--observation-selector")
        if not isinstance(selector, dict):
            raise click.BadParameter("must be a JSON object", param_hint="--observation-selector")
        selectors.append(selector)
    if len(selectors) > 4:
        raise click.UsageError(
            "at most 4 observation selectors in total across --foreign-hostname and --observation-selector")
    return selectors or None


@entity_group.command("resolve")
@click.option("--identifier", "identifiers", required=True, multiple=True,
              help="Identifier to resolve; repeat up to 100 times. Required (the API "
                   "needs at least one identifier, even with observation selectors).")
@click.option("--type", "identifier_type", default=None,
              help="Optional identifier type for all inputs; omit for shape detection.")
@click.option("--at", default=None, type=click.IntRange(min=0),
              help="Unix seconds for historical IP resolution; pins the UTC day of observation selectors.")
@_observation_selector_options
@pass_context
def entity_resolve(ctx, identifiers, identifier_type, at, foreign_hostnames,
                   observation_selector_json) -> None:
    """Resolve identifiers and show all ambiguous and possible candidates.

    Selectors (--foreign-hostname, --observation-selector) add observed
    leads from other security products, answered only in observed_matches.
    """
    values = [{"value": value, **({"type": identifier_type} if identifier_type is not None else {})}
              for value in identifiers]
    selectors = _observation_selectors(foreign_hostnames, observation_selector_json)
    _output(ctx, _get_cloudsec(ctx).resolve_entities(
        values, at=at, observation_selectors=selectors))


@entity_group.command("pivot")
@click.option("--identifier", required=True,
              help="One identifier to resolve (at most 1024 bytes).")
@click.option("--type", "identifier_type", default=None,
              help="Optional identifier type; omit for shape detection. The API validates it.")
@click.option("--at", default=None, type=click.IntRange(min=0),
              help="Unix seconds for historical IP resolution; pins the UTC day of observation selectors.")
@_observation_selector_options
@pass_context
def entity_pivot(ctx, identifier, identifier_type, at, foreign_hostnames,
                 observation_selector_json) -> None:
    """Resolve one identifier and fetch the cards of its unambiguous matches.

    Ambiguous results and possible matches are never followed; they stay
    in 'candidates'. At most 10 cards are read. Selectors add observed
    leads (observed_matches), which are never followed into cards.
    """
    selectors = _observation_selectors(foreign_hostnames, observation_selector_json)
    _output(ctx, _get_cloudsec(ctx).pivot_entity(
        identifier, type=identifier_type, at=at, observation_selectors=selectors))


@entity_group.command("get")
@click.option("--entity-id", required=True, help="Opaque entity ID from resolve or search.")
@click.option("--sightings-days", default=None, type=click.IntRange(1, 365),
              help="Recent activity days; default 30.")
@pass_context
def entity_get(ctx, entity_id, sightings_days) -> None:
    """Get an entity card; preserve redirects, unknown IDs and index readiness."""
    _output(ctx, _get_cloudsec(ctx).get_entity(entity_id, sightings_days=sightings_days))


@entity_group.command("search")
@click.option("--q", required=True, help="Identifier prefix with at least two characters and at most 512 UTF-8 bytes.")
@click.option("--kind", default=None, type=click.Choice(["user", "host"]))
@click.option("--limit", default=None, type=click.IntRange(1, 100))
@click.option("--cursor", default=None, help="Opaque next_cursor from the previous page.")
@pass_context
def entity_search(ctx, q, kind, limit, cursor) -> None:
    """Search one page; next_cursor means additional results remain."""
    if len(q.strip()) < 2 or len(q.encode()) > 512:
        raise click.BadParameter("must contain at least two characters and at most 512 UTF-8 bytes", param_hint="--q")
    _output(ctx, _get_cloudsec(ctx).search_entities(q, kind=kind, limit=limit, cursor=cursor))


@entity_group.command("sightings")
@click.option("--entity-id", required=True)
@click.option("--kind", default=None,
              type=click.Choice(["user", "logon", "int_ip", "ext_ip", "hostname"]))
@click.option("--since", default=None, type=click.IntRange(min=0), help="Inclusive Unix seconds.")
@click.option("--until", default=None, type=click.IntRange(min=0), help="Exclusive Unix seconds.")
@click.option("--limit", default=None, type=click.IntRange(1, 500))
@click.option("--cursor", default=None, help="Opaque next_cursor from the previous page.")
@pass_context
def entity_sightings(ctx, entity_id, kind, since, until, limit, cursor) -> None:
    """Read one page of best-effort user, logon, IP or hostname sightings."""
    _output(ctx, _get_cloudsec(ctx).list_entity_sightings(
        entity_id, kind=kind, since=since, until=until, limit=limit, cursor=cursor))


@entity_group.command("activity")
@click.option("--entity-id", required=True)
@click.option("--since", default=None, type=click.IntRange(min=0), help="Unix seconds; default last 30 days.")
@click.option("--until", default=None, type=click.IntRange(min=0), help="Unix seconds; default now.")
@click.option("--source", "sources", multiple=True,
              type=click.Choice(["email", "detections", "sensor", "cloud"]),
              help="Select a source; repeat for several. Default all four.")
@pass_context
def entity_activity(ctx, entity_id, since, until, sources) -> None:
    """Read bounded activity with per-source permissions and availability."""
    _output(ctx, _get_cloudsec(ctx).get_entity_activity(
        entity_id, since=since, until=until, sources=list(sources) if sources else None))


register_explain("cloudsec.entity.resolve", _EXPLAIN_ENTITY_RESOLVE)
register_explain("cloudsec.entity.pivot", _EXPLAIN_ENTITY_PIVOT)
register_explain("cloudsec.entity.get", _EXPLAIN_ENTITY_GET)
register_explain("cloudsec.entity.search", _EXPLAIN_ENTITY_SEARCH)
register_explain("cloudsec.entity.sightings", _EXPLAIN_ENTITY_SIGHTINGS)
register_explain("cloudsec.entity.activity", _EXPLAIN_ENTITY_ACTIVITY)
