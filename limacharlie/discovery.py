"""Command discovery and explain system for LimaCharlie CLI v2.

Provides profile-based command grouping, help topics, and contextual
explain texts consumed by the --ai-help system.
"""

from __future__ import annotations

from typing import Any

# Use-case profiles shared with lc-mcp-server. Its ``historical_data_readonly``
# and ``cloud_security_readonly`` profiles are permission-restricted variants,
# not distinct discovery use cases. The CLI also keeps its older
# ``sensor_management`` and ``cases`` profiles; they are separate profiles whose
# commands overlap ``fleet_management`` and ``investigation_management``.
MCP_USE_CASE_PROFILES = frozenset({
    "core",
    "historical_data",
    "live_investigation",
    "threat_response",
    "fleet_management",
    "detection_engineering",
    "platform_admin",
    "ai_powered",
    "api_access",
    "investigation_management",
    "cloud_security",
})

# Profile definitions mapping use-case profiles to their relevant command groups
PROFILES = {
    "core": {
        "description": "Authentication, local configuration, shell completion, and built-in help",
        "commands": [
            "auth login", "auth logout", "auth whoami", "auth use-org",
            "auth test", "auth use-env", "auth list-envs", "auth list-orgs",
            "auth signup", "auth get-token",
            "config show-paths", "config migrate",
            "completion",
            "help discover", "help topic", "help cheatsheet",
        ],
    },
    "sensor_management": {
        "description": "Sensor lifecycle, deployment, and monitoring commands",
        "commands": [
            "sensor list", "sensor get", "sensor delete",
            "sensor wait-online", "sensor upgrade", "sensor set-version",
            "sensor export", "sensor dump", "sensor sweep",
            "tag list", "tag add", "tag remove", "tag find",
            "tag mass-add", "tag mass-remove",
            "endpoint-policy isolate", "endpoint-policy rejoin", "endpoint-policy status",
            "endpoint-policy seal", "endpoint-policy unseal",
            "installation-key list", "installation-key create", "installation-key delete",
        ],
    },
    "detection_engineering": {
        "description": "D&R rule creation, testing, deployment, and false positives",
        "commands": [
            "dr list", "dr get", "dr set", "dr delete",
            "dr test", "dr replay", "dr validate", "dr export", "dr import",
            "dr convert-rules",
            "fp list", "fp get", "fp set", "fp delete",
            "schema list", "schema get", "schema reset",
            "usp validate",
            "replay run",
            "ai generate-rule", "ai generate-detection", "ai generate-response",
        ],
    },
    "historical_data": {
        "description": "Searching, querying, and analyzing historical telemetry",
        "commands": [
            "search run", "search validate", "search estimate",
            "search saved-list", "search saved-get", "search saved-create", "search saved-delete",
            "event list", "event get", "event children", "event overview", "event timeline",
            "event types", "event schema", "event retention",
            "detection list", "detection get",
            "ai generate-query",
        ],
    },
    "live_investigation": {
        "description": "Real-time sensor tasking, streaming, and IOC searching",
        "commands": [
            "task send", "task request", "task reliable-send", "task reliable-list",
            "stream events", "stream detections", "stream audit",
            "ioc search", "ioc batch-search", "ioc hosts", "ioc enrich", "ioc batch-enrich",
            "stream firehose",
            "artifact list", "artifact upload", "artifact download",
            "payload list", "payload upload", "payload download", "payload delete",
        ],
    },
    "threat_response": {
        "description": "Incident response: isolation, tagging, sensor management and response workflows during threats",
        "commands": [
            "endpoint-policy isolate", "endpoint-policy rejoin",
            "tag add", "tag mass-add",
            "task send", "task request",
            "sensor dump", "sensor sweep",
            "case list", "case get", "case update", "case add-note", "case edit-note", "case redact-note",
            "case entity add", "case entity search",
            "mailsec message list", "mailsec message get", "mailsec message action",
            "mailsec message bulk-action", "mailsec campaign action",
            "workflow budget get", "workflow budget set", "workflow build", "workflow builds cancel",
            "workflow builds get", "workflow callback", "workflow catalog",
            "workflow authoring catalog", "workflow authoring starter", "workflow builds compile", "workflow builds report", "workflow release details",
            "workflow connection check", "workflow connection delete", "workflow connection get",
            "workflow connection list", "workflow connection set", "workflow delete", "workflow digest",
            "workflow evidence delete", "workflow evidence download", "workflow evidence export",
            "workflow evidence get", "workflow evidence read", "workflow evidence search",
            "workflow evidence status", "workflow get", "workflow init", "workflow library delete",
            "workflow library get", "workflow library list", "workflow library set", "workflow list",
            "workflow lock", "workflow monitors", "workflow operations", "workflow package blob",
            "workflow package download", "workflow package find", "workflow package get",
            "workflow publish", "workflow render", "workflow package test",
            "workflow package upload", "workflow policy clear",
            "workflow policy delete", "workflow policy draft", "workflow policy get", "workflow policy list", "workflow policy set", "workflow policy update",
            "workflow policy revoke", "workflow policy preview-revocation", "workflow policy revocations",
            "workflow reads close", "workflow reads get", "workflow reads open",
            "workflow reads preview", "workflow reads sample", "workflow records change", "workflow records uses",
            "workflow records search", "workflow release current", "workflow release get",
            "workflow status get", "workflow status list", "workflow review target",
            "workflow package-sha256", "workflow profile-sha256", "workflow review approve",
            "workflow review deny", "workflow review revoke", "workflow replay", "workflow replays get", "workflow replays list",
            "workflow review list",
            "workflow run approval", "workflow run cancel", "workflow run changes", "workflow run decide", "workflow run events",
            "workflow run get", "workflow run inspect", "workflow run jobs", "workflow run list", "workflow run observe",
            "workflow run obligations", "workflow run reconcile", "workflow run recover", "workflow run replay",
            "workflow run signal", "workflow run answer", "workflow run start", "workflow save", "workflow schedule get",
            "workflow schema", "workflow simulate", "workflow stubs", "workflow table delete",
            "workflow table get", "workflow table list", "workflow table set", "workflow template list",
            "workflow test", "workflow deps add", "workflow deps fetch", "workflow deps remove",
            "workflow tool install", "workflow tool verify", "workflow usage",
            "workflow validate", "workflow vendor", "workflow webhook send", "workflow webhook sign",
            "workflow fleet attention", "workflow fleet lift", "workflow fleet save-policies", "workflow fleet set-secret",
            "workflow fleet stop", "workflow fleet stop-changes", "workflow fleet stop-status",
            "workflow fleet status", "workflow graph", "workflow health get", "workflow health list",
            "workflow held drop", "workflow held list", "workflow held send",
            "workflow history", "workflow package plan", "workflow queue list", "workflow records delete",
            "workflow records get", "workflow records incr", "workflow records list", "workflow records merge",
            "workflow records put", "workflow rollback", "workflow run graph", "workflow run io",
            "workflow run item-labels",
            "workflow skill install",
        ],
    },
    "fleet_management": {
        "description": "Installation keys, deployment, upgrades, downloads, and fleet-wide operations",
        "commands": [
            "installation-key list", "installation-key create", "installation-key delete",
            "download sensor", "download adapter", "download list",
            "sensor upgrade", "sensor set-version", "sensor export",
            "tag mass-add", "tag mass-remove",
            "sync pull", "sync push",
        ],
    },
    "platform_admin": {
        "description": "Organization, users, groups, API and ingestion keys, billing, outputs, adapters, extensions, and hive records (apps, lookups, notes, playbooks, secrets, SOPs)",
        "commands": [
            "org info", "org list", "org create", "org delete", "org config-get",
            "org config-set", "org urls", "org stats", "org retention", "org errors",
            "user list", "user invite", "user remove", "user permissions list",
            "group list", "group create", "group delete", "group member-add",
            "api-key list", "api-key create", "api-key delete",
            "billing status", "billing details", "billing plans",
            "pricing show", "pricing estimate",
            "output list", "output create", "output delete",
            "audit list",
            "api",
            "host-posture rules list", "host-posture rules get", "host-posture rules set",
            "host-posture rules delete", "host-posture rules enable", "host-posture rules disable",
            "host-posture rules tag set", "host-posture rules tag add", "host-posture rules tag rm",
            "host-posture install-defaults", "host-posture scan", "host-posture sweep", "host-posture status",
            "host-posture results summary", "host-posture results hosts", "host-posture results host",
            "host-posture results rules", "host-posture results rule-hosts", "host-posture results standards",
            "host-posture results standard", "host-posture results benchmarks",
            "app list", "app get", "app set", "app delete",
            "app enable", "app disable", "app tag set", "app tag add", "app tag rm",
            "cloud-adapter list", "cloud-adapter get", "cloud-adapter set", "cloud-adapter delete",
            "cloud-adapter enable", "cloud-adapter disable", "cloud-adapter tag set",
            "cloud-adapter tag add", "cloud-adapter tag rm", "cloud-adapter list-types",
            "cloud-adapter schema", "cloud-adapter sensors", "cloud-adapter lease", "cloud-adapter restart",
            "external-adapter list", "external-adapter get", "external-adapter set", "external-adapter delete",
            "external-adapter enable", "external-adapter disable", "external-adapter tag set",
            "external-adapter tag add", "external-adapter tag rm", "external-adapter list-types",
            "external-adapter schema", "external-adapter sensors",
            "extension list", "extension subscribe", "extension unsubscribe", "extension list-available",
            "extension rekey", "extension schema", "extension request",
            "extension config-list", "extension config-get", "extension config-set", "extension config-delete",
            "hive list", "hive get", "hive set", "hive delete", "hive enable", "hive disable",
            "hive validate", "hive schema", "hive rename", "hive list-types", "hive export", "hive import",
            "ingestion-key list", "ingestion-key create", "ingestion-key delete",
            "lookup list", "lookup get", "lookup set", "lookup delete",
            "lookup enable", "lookup disable", "lookup tag set", "lookup tag add", "lookup tag rm",
            "note list", "note get", "note set", "note delete",
            "note enable", "note disable", "note tag set", "note tag add", "note tag rm",
            "playbook list", "playbook get", "playbook set", "playbook delete",
            "playbook enable", "playbook disable", "playbook tag set", "playbook tag add", "playbook tag rm",
            "secret list", "secret get", "secret set", "secret delete",
            "secret enable", "secret disable", "secret tag set", "secret tag add", "secret tag rm",
            "sop list", "sop get", "sop set", "sop delete",
            "sop enable", "sop disable", "sop tag set", "sop tag add", "sop tag rm",
        ],
    },
    "ai_powered": {
        "description": "AI-powered generation of rules, queries, selectors, and playbooks, plus AI cost models, memory, and skills",
        "commands": [
            "ai generate-rule", "ai generate-detection", "ai generate-response",
            "ai generate-query", "ai generate-selector", "ai generate-playbook",
            "ai summarize-detection",
            "ai-cost-model list", "ai-cost-model get", "ai-cost-model set", "ai-cost-model delete",
            "ai-cost-model enable", "ai-cost-model disable", "ai-cost-model tag set",
            "ai-cost-model tag add", "ai-cost-model tag rm",
            "ai-memory list-records", "ai-memory list", "ai-memory get",
            "ai-memory set", "ai-memory delete", "ai-memory delete-record",
            "ai-skill list", "ai-skill get", "ai-skill set", "ai-skill delete",
            "ai-skill enable", "ai-skill disable", "ai-skill tag set", "ai-skill tag add", "ai-skill tag rm",
        ],
    },
    "api_access": {
        "description": "Direct API access and authentication for automation",
        "commands": [
            "api",
            "auth get-token", "auth whoami", "auth test",
        ],
    },
    "cases": {
        "description": "SOC case lifecycle, investigation tracking, and reporting",
        "commands": [
            "case list", "case get", "case update",
            "case add-note", "case edit-note", "case redact-note", "case bulk-update", "case merge",
            "case entity list", "case entity add", "case entity update",
            "case entity remove", "case entity search",
            "case telemetry list", "case telemetry add",
            "case telemetry update", "case telemetry remove",
            "case artifact list", "case artifact add", "case artifact remove",
            "case detection list", "case detection add", "case detection remove",
            "case tag set", "case tag add", "case tag remove",
            "case report", "case dashboard",
            "case config-get", "case config-set",
            "case assignees",
        ],
    },
    "investigation_management": {
        "description": "Case workflows, analyst feedback, notes, and investigation artifacts",
        "commands": [
            "case list", "case get", "case update", "case add-note", "case edit-note", "case redact-note",
            "case bulk-update", "case merge", "case report", "case dashboard",
            "feedback request-approval", "feedback request-ack", "feedback request-question",
            "feedback channel list", "feedback channel add", "feedback channel update", "feedback channel remove",
            "note list", "note get", "note set", "note delete",
            "artifact list", "artifact upload", "artifact download",
        ],
    },
    "cloud_security": {
        "description": "Cloud and Code Security: onboarding, posture, identity, findings, code-to-cloud risk, and remediation",
        "commands": [
            "cloudsec overview", "cloudsec changes", "cloudsec risk-trend", "cloudsec scan-status",
            "cloudsec topology", "cloudsec free-tier",
            "cloudsec code repos", "cloudsec code status", "cloudsec code sbom",
            "cloudsec code capabilities", "cloudsec code fixes",
            "cloudsec code rescan", "cloudsec code autofix", "cloudsec code ingest", "cloudsec code scan",
            "cloudsec code pr-check", "cloudsec code webhook",
            "cloudsec code iac-map extract", "cloudsec code iac-map push",
            "cloudsec code iac-map status",

            "cloudsec code provenance push", "cloudsec code provenance list",
            "cloudsec code impact", "cloudsec code coverage",
            "cloudsec image repos", "cloudsec image repo-facets",
            "cloudsec image list", "cloudsec image get",
            "cloudsec fleet overview",
            "cloudsec finding list", "cloudsec finding facets", "cloudsec finding causes",
            "cloudsec finding classes", "cloudsec finding get",
            "cloudsec finding runtime-check", "cloudsec finding chain", "cloudsec finding resolve",
            "cloudsec finding bulk-resolve", "cloudsec finding set-owner", "cloudsec finding set-ticket",
            "cloudsec remediation list", "cloudsec remediation get", "cloudsec remediation create",
            "cloudsec remediation approve", "cloudsec remediation reject", "cloudsec remediation cancel",
            "cloudsec attack-path list",
            "cloudsec ciem public-access", "cloudsec ciem facets", "cloudsec ciem identities", "cloudsec ciem identity",
            "cloudsec inventory list", "cloudsec inventory facets",
            "cloudsec data-security facets", "cloudsec data-security stores",
            "cloudsec resource get", "cloudsec graph neighbors",
            "cloudsec query list", "cloudsec query run",
            "cloudsec compliance report", "cloudsec compliance frameworks", "cloudsec compliance assignments",
            "cloudsec compliance run", "cloudsec compliance runs",
            "cloudsec compliance attestations", "cloudsec compliance attest",
            "cloudsec compliance events", "cloudsec compliance export",
            "cloudsec compliance schedules", "cloudsec compliance schedule-set",
            "cloudsec azure scope-hierarchy",
            "cloudsec chokepoint list", "cloudsec chokepoint dismiss", "cloudsec chokepoint restore",
            "cloudsec resolve sensors", "cloudsec resolve assets",
            "cloudsec entity pivot", "cloudsec entity resolve", "cloudsec entity get", "cloudsec entity search",
            "cloudsec entity sightings", "cloudsec entity activity",
            "cloudsec caasm assets", "cloudsec caasm coverage", "cloudsec caasm policy get",
            "cloudsec caasm policy set", "cloudsec caasm ingest",
            "cloudsec provider manifest", "cloudsec provider test", "cloudsec provider m365-certificate",
            "cloudsec policy vocabulary", "cloudsec policy suggest",
            "cloudsec simulate resources", "cloudsec simulate findings",
            "cloudsec export findings", "cloudsec export inventory",
            "cloudsec export compliance", "cloudsec export query",
            "vulnerability scan", "vulnerability dashboard",
            "vulnerability cve list", "vulnerability cve get", "vulnerability cve hosts",
            "vulnerability cve packages", "vulnerability cve epss-history",
            "vulnerability host list", "vulnerability host packages",
            "vulnerability finding resolve", "vulnerability finding bulk-resolve",
            "vulnerability finding list", "vulnerability finding reset",
            "vulnerability snapshot list",
        ],
    },
    "email_security": {
        "description": "Email security: provider onboarding, mailbox coverage, mail triage, verdicts, campaigns, remediation, and reports",
        "commands": [
            "mailsec coverage",
            "mailsec provider-quarantine list", "mailsec release-request list",
            "mailsec message list", "mailsec message get", "mailsec message eml",
            "mailsec message similar", "mailsec message action",
            "mailsec message revise", "mailsec message revisions",
 "mailsec message disposition", "mailsec message bulk-disposition", "mailsec message release",
            "mailsec message bulk-action", "mailsec message bulk-status",
            "mailsec group list",
            "mailsec group get",
            "mailsec group preview",
            "mailsec group status",
            "mailsec group confirm",
            "mailsec message submit-sample", "mailsec message withdraw-sample",
            "mailsec submission list", "mailsec submission get", "mailsec submission withdraw",
            "mailsec campaign list", "mailsec campaign get", "mailsec campaign members", "mailsec campaign action",
            "mailsec sender get",
            "mailsec action get",
            "mailsec analyze",
            "mailsec report list", "mailsec report get",
            "mailsec report resolve", "mailsec report reopen",
            "mailsec rule validate", "mailsec rule backtest", "mailsec banner preview",
            "mailsec connection test",
            "mailsec onboarding",
            "mailsec tenant purge",
        ],
    },
    "deception": {
        "description": "Deception: decoys on endpoints and drops anywhere, their configuration, rollout, coverage, test-fire, hits and uninstall",
        "commands": [
            "deception config get", "deception config set", "deception config enable",
            "deception kinds", "deception plan", "deception deploy", "deception rollout-status",
            "deception restore-rules",
            "deception list", "deception list-hosts",
            "deception verify", "deception rotate", "deception remove",
            "deception coverage", "deception test-fire",
            "deception list-test-runs", "deception list-test-paths",
            "deception list-hits", "deception list-readers",
            "deception drops create", "deception drops list", "deception drops get",
            "deception drops update", "deception drops rotate", "deception drops delete",
            "deception drops draft-document",
            "deception uninstall", "deception uninstall-status",
            "deception fleet",
        ],
    },
    "mitigation": {
        "description": "Mitigation: reversible host mitigations for known-exploited CVEs: exposure, catalog, audit, propose, approve, monitor, promote and remove",
        "commands": [
            "mitigation status", "mitigation pipeline", "mitigation proposals",
            "mitigation catalog", "mitigation catalog-status",
            "mitigation exposure", "mitigation exposure-summary",
            "mitigation audit", "mitigation propose", "mitigation approve", "mitigation reject",
            "mitigation test-monitor", "mitigation promote", "mitigation remove",
            "mitigation authoring-kit", "mitigation validate",
            "mitigation request-precheck", "mitigation request-draft", "mitigation tick",
            "mitigation catalog-install",
            "mitigation record list", "mitigation record get", "mitigation record set",
            "mitigation record delete", "mitigation record enable", "mitigation record disable",
            "mitigation record tag set", "mitigation record tag add", "mitigation record tag rm",
            "mitigation record activate", "mitigation record deactivate",
        ],
    },
    "app_control": {
        "description": "Application Control and Network Control: policies and rules, event collection status, observed applications (triage, allow rules), enforcement readiness and signers",
        "commands": [
            "app-control policy list", "app-control policy get", "app-control policy set",
            "app-control policy delete", "app-control policy enable", "app-control policy disable",
            "app-control policy tag set", "app-control policy tag add", "app-control policy tag rm",
            "app-control rule list", "app-control rule get", "app-control rule set",
            "app-control rule delete", "app-control rule enable", "app-control rule disable",
            "app-control rule tag set", "app-control rule tag add", "app-control rule tag rm",
            "app-control status", "app-control readiness", "app-control signers",
            "app-control observations list", "app-control observations get",
            "app-control observations hosts", "app-control observations summary",
            "app-control observations set-status", "app-control observations allow",
            "network-control policy list", "network-control policy get", "network-control policy set",
            "network-control policy delete", "network-control policy enable", "network-control policy disable",
            "network-control policy tag set", "network-control policy tag add", "network-control policy tag rm",
            "network-control rule list", "network-control rule get", "network-control rule set",
            "network-control rule delete", "network-control rule enable", "network-control rule disable",
            "network-control rule tag set", "network-control rule tag add", "network-control rule tag rm",
        ],
    },
    "data_access": {
        "description": "Retrieve data through the Authenticated Resource Locator (ARL) resolver",
        "commands": [
            "arl get",
        ],
    },
}

# Explain text registry - populated by commands via @explain decorator or register_explain()
_EXPLAIN_REGISTRY = {}


def register_explain(command_path: str, text: str) -> None:
    """Register explain text for a command.

    Args:
        command_path: Dotted command path (e.g., 'rule.create').
        text: Multi-paragraph explain text.
    """
    _EXPLAIN_REGISTRY[command_path] = text


def get_explain(command_path: str) -> str | None:
    """Get explain text for a command.

    Args:
        command_path: Dotted command path.

    Returns:
        str or None.
    """
    return _EXPLAIN_REGISTRY.get(command_path)


def get_profile(name: str) -> dict[str, Any] | None:
    """Get profile definition by name.

    Args:
        name: Profile name.

    Returns:
        dict with 'description' and 'commands' or None.
    """
    return PROFILES.get(name)


def list_profiles() -> list[tuple[str, str]]:
    """List all available profile names and descriptions.

    Returns:
        list of (name, description) tuples.
    """
    return [(name, info["description"]) for name, info in PROFILES.items()]


def format_discovery(profile_name: str | None = None) -> str:
    """Format the discovery output.

    Args:
        profile_name: Optional profile name to filter by.

    Returns:
        str: Formatted discovery text.
    """
    if profile_name:
        profile = get_profile(profile_name)
        if profile is None:
            available = ", ".join(PROFILES.keys())
            return f"Unknown profile: {profile_name}\nAvailable profiles: {available}"

        lines = [f"Profile: {profile_name}", f"  {profile['description']}", "", "Commands:"]
        for cmd in profile["commands"]:
            lines.append(f"  limacharlie {cmd}")
        return "\n".join(lines)

    # Show all profiles
    lines = ["LimaCharlie CLI - Command Discovery", "=" * 40, ""]
    for name, info in PROFILES.items():
        lines.append(f"[{name}]")
        lines.append(f"  {info['description']}")
        lines.append(f"  Commands: {len(info['commands'])}")
        lines.append("")

    lines.append("Use 'limacharlie help discover --profile <name>' for command details.")
    lines.append("Use 'limacharlie help <topic>' for concept guides.")
    return "\n".join(lines)
