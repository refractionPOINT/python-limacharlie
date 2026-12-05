[Documentation](../README.md) > [SDK](README.md) > Other Classes

# Other Classes

Additional SDK classes for extensions, artifacts, payloads, outputs, AI, billing, cases, and more.

## Extensions

```python
from limacharlie.sdk.extensions import Extensions

ext = Extensions(org)
subscribed = ext.list_subscribed()
ext.subscribe("my-extension")
result = ext.request("my-extension", "do-action", {"key": "value"})
```

## Artifacts

```python
from limacharlie.sdk.artifacts import Artifacts

artifacts = Artifacts(org, access_token="your-ingestion-key")
artifacts.upload("/path/to/file", source="my-source", retention_days=30)
artifact_list = artifacts.list()
```

## Payloads

```python
from limacharlie.sdk.payloads import Payloads
```

See `limacharlie.sdk.payloads` for upload, download, listing, and deletion.

## Outputs

```python
from limacharlie.sdk.outputs import Outputs
```

Outputs can also be managed directly from the `Organization` class:

```python
outputs = org.get_outputs()
org.add_output("my-output", "syslog", "event", dest_host="1.2.3.4:514")
org.delete_output("my-output")
```

## AI

```python
from limacharlie.sdk.ai import AI
```

AI-assisted generation of rules, queries, selectors, and playbooks.

## Billing

```python
from limacharlie.sdk.billing import Billing
```

Billing status and detailed usage breakdowns.

## Pricing

```python
from limacharlie.sdk.pricing import Pricing

# List prices: no credentials needed.
prices = Pricing.anonymous().get_public(region="europe")

pricing = Pricing(client)                 # or Pricing.from_org(org)
pricing.get_user()                        # the signed-in user's prices
pricing.get_org()                         # what the org pays (org.get + billing.ctrl)

quote = pricing.estimate_org({"edr": 500, "telemetry": 200})
print(quote["total"])                     # decimal string, dollars per month
```

Wraps the Pricing API: `get_public`, `get_user`, `get_org` and the matching `estimate_*` calls. Money values are decimal strings; use `decimal.Decimal` for arithmetic. An unknown region or product key raises `ValidationError` with the valid values in its message; invalid credentials raise `AuthenticationError`.

## Users

```python
from limacharlie.sdk.users import Users
```

User invitation, removal, and permission management.

## Investigations

```python
from limacharlie.sdk.investigations import Investigations
```

Investigation tracking and management.

## Downloads

```python
from limacharlie.sdk.downloads import downloads
```

Sensor installer and adapter binary downloads.

## Cases

```python
from limacharlie.sdk.cases import Cases

cases = Cases(org)

# Create a case (with or without a detection)
cases.create_case(severity="high")
cases.create_case(detection=detection_dict, severity="critical")

# List/filter cases
cases.list_cases(status=["new", "acknowledged"], severity=["high", "critical"])
cases.list_cases(assignee="analyst@company.com", tag=["apt", "ransomware"])
cases.list_cases(sensor_id="sid-1234", search="mimikatz")

# Update case fields (status, severity, assignee, classification, tags, etc.)
cases.update_case(42, status="in_progress", assignee="analyst@company.com")
cases.bulk_update([42, 43, 44], status="resolved", classification="true_positive")
cases.merge(target_case_number=42, source_case_numbers=[43, 44])

# Notes (types: general, analysis, remediation, escalation, handoff, to_stakeholder, from_stakeholder)
cases.add_note(42, "Initial triage complete.", note_type="analysis")

# Entities / IOCs (types: ip, domain, hash, url, user, email, file, process, registry, other)
cases.add_entity(42, "ip", "10.0.0.1", verdict="malicious")
cases.list_entities(42)
cases.search_entities("domain", "evil.com")

# Telemetry links
cases.add_telemetry(42, event_dict, event_summary="Lateral movement observed")
cases.list_telemetry(42)

# Artifacts
cases.add_artifact(42, "memory_dump", description="LSASS dump from host-01")
cases.list_artifacts(42)

# Detections
cases.add_detection(42, detection_dict)
cases.list_detections(42)

# Export (bundles case + detections + entities + telemetry + artifacts)
full_case = cases.export_case(42)

# Dashboard and reporting
cases.dashboard_counts()
cases.report_summary(time_from="2026-01-01T00:00:00Z", time_to="2026-03-01T00:00:00Z")

# Configuration
cases.get_config()
cases.set_config({"auto_acknowledge_minutes": 30})

# Assignees
cases.list_assignees()
```

SOC case lifecycle management, investigation tracking (entities, telemetry, artifacts), reporting with MTTA/MTTR metrics, and configuration.

## CloudSec

```python
from limacharlie.sdk.cloudsec import CloudSec

cs = CloudSec(org)

# Findings worklist + triage
cs.list_findings(severity=["CRITICAL"], status=["open"])
cs.get_finding("fnd_abc")
cs.set_finding_status("fnd_abc", "mitigated", reason="SG tightened")

# Owner filter: "" is the unassigned bucket, so this is "mine or nobody's"
cs.list_findings(owner=["alice@corp.com", ""])
cs.get_finding_facets(owner_pin=["alice@corp.com"])   # keep my row in the capped facet

# Shared-fix rollup: one edit that closes N findings
cs.list_finding_causes(severity=["CRITICAL"], limit=5)

# Inventory, graph, compliance, overview
cs.list_inventory(provider="gcp", resource_type="Bucket")
cs.run_query(named="public-buckets")
cs.get_compliance(framework="cis-gcp")
cs.get_overview(trend_days=90)

# Identity access population + Data Security stores (same selectors as their facets)
cs.list_identity_access(kind=["service_account"], can_escalate=True)
cs.list_data_stores(store_kind=["bucket"], sensitivity=True, exposure=True)

# Free-tier standing and the limits that apply
cs.get_free_tier()

# Multi-org fleet posture (MSSP)
cs.get_fleet_overview(group="my-group-id")

# CSV exports (full filtered set, 100k-row cap)
csv_text = cs.export_findings_csv(severity=["CRITICAL"])

# Providers
cs.test_provider({"provider_type": "gcp", "credentials": "hive://secret/gcp-sa"})
cs.get_provider_manifests(provider_type="gcp")
```

The Cloud Security (CNAPP) surface also includes Code Security: repository and container-image scans, build provenance, sanitized IaC mapping, code-to-cloud impact, runtime evidence, and governed remediation. Availability depends on the provider and deployment. See [Security Products](security-products.md) for SDK onboarding and [CLI: cloudsec](../cli/cloud-security.md) for the command-line equivalents.

## Mailsec

`limacharlie.sdk.mailsec.Mailsec` wraps Email Security onboarding, provider tests, coverage, messages, justified EML downloads, verdict revisions, campaigns, remediation, and user reports. See [Security Products](security-products.md#email-security) for setup, examples, and pagination, and [CLI: mailsec](../cli/email-security.md) for complete workflows.

## Investigation

`limacharlie.sdk.investigation.Investigation` wraps the Investigation Engine (experimental): the authoring kit, plan validation and dry runs on past alerts, template records (saved as drafts unless a person passes `status="active"`), runs, waves, the approvals inbox, the org settings (`get_settings`) and the pause of automatic actions (`get_pause`, `pause_actions`, `resume_actions`: the `paused` field of the `default` settings record) and performance statistics (`get_stats`). Failures raise `InvestigationError`, which keeps the engine's `error_code`, `reason_code` (a refused run start), `path` (a refused settings field) and coded `issues`. See [CLI: investigate](../cli/investigation-engine.md) for the workflow and permissions.

## See Also

- [CLI: case](../cli/other-commands.md#case) — Case CLI commands
- [CLI: extension](../cli/hive-data.md#extension) — Extension CLI commands
- [CLI: artifact, payload, output](../cli/infrastructure.md) — Infrastructure CLI commands
- [Organization](organization.md) — Outputs and rules via Organization class
