[Documentation](../README.md) > [SDK](README.md) > Security Products

# Cloud Security, Code Security, and Email Security

Use `CloudSec` for both Cloud Security and Code Security, and `Mailsec` for Email Security. Both take an authenticated `Organization`; its UUID determines which tenant every request addresses.

Install or upgrade with `python -m pip install --upgrade limacharlie`. See [installation](../getting-started.md#installation) for setup.

```python
from limacharlie.client import Client
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.cloudsec import CloudSec
from limacharlie.sdk.mailsec import Mailsec

# Uses the selected organization's saved CLI credentials.
org = Organization(Client())
cloud = CloudSec(org)
mail = Mailsec(org)
```

Enable each product once using `limacharlie extension subscribe --name ext-cloud-security` or `--name ext-email-security`. Save credentials in the secret Hive and reference them from `cloudsec_provider` or `mailsec_provider` records. Follow the full [Cloud Security](https://docs.limacharlie.io/cloud-security/getting-started/) and [Email Security](https://docs.limacharlie.io/email-security/getting-started/) provider guides.

## Cloud and Code Security

Check collection health and coverage before reviewing findings. Code scanning additionally needs a supported source-control connection and a `cloudsec_policy` record of type `code_scanning`.

```python
print(cloud.get_scan_status())
print(cloud.get_provider_manifests(provider_type="gcp"))
print(cloud.list_findings(severity=["CRITICAL", "HIGH"], status=["open"]))

print(cloud.get_code_capabilities())
print(cloud.get_code_status())
for repository in cloud.iter_code_repos(limit=100):
    print(repository["repo"], repository.get("scan_status"))
print(cloud.get_code_coverage())
```

`partial`, `unknown`, stale evidence, or an unmatched code-to-cloud join describes a coverage gap. Scans are asynchronous: acceptance is not completion. Availability depends on the provider and deployment; consult `get_code_capabilities()` before configuring PR checks or remediation.

`cloudsec.get` permits ordinary reads. `cloudsec.set` permits ordinary writes; AutoFix and remediation decisions require `cloudsec.respond`. Provider records use `cloudsec_provider.*` and credentials use `secret.*`; policy, saved-query, and code-rule Hives reuse `cloudsec.get/set`.

See the [Cloud and Code Security CLI reference](../cli/cloud-security.md) for build provenance, sanitized IaC maps, runtime evidence, container lineage, and governed remediation.

Entity Pivot `search_entities(q)` accepts prefixes of at least two characters and at most 512 UTF-8 bytes; it preserves `next_cursor` for additional pages.

`pivot_entity(identifier, type=None, at=None, observation_selectors=None)` resolves one identifier and reads the cards of its non-ambiguous `authoritative` or `corroborated` matches (at most 10, de-duplicated). It returns `cards`, `candidates` (the raw resolve results, where ambiguous and `possible` matches stay), every other top-level resolve key, and `truncated` / `card_errors` when more than 10 qualified or a card read failed. No cards are read when `index_ready` is not true or `feature_disabled` is true. `resolve_entities` and `pivot_entity` accept any identifier `type` of at most 64 bytes; the API rejects types it does not know.

`resolve_entities(..., observation_selectors=None)` and `pivot_entity(..., observation_selectors=None)` take at most 4 selectors that look up devices other security products report (Sophos, CrowdStrike, Office 365, Entra ID, Okta, Duo): `{"type": "vendor_device_id", "platform": "sophos", "value": "<device id>"}` (optional `origin_sid`) or `{"type": "foreign_hostname", "value": "<name>"}`. The client checks only the shape (a list of at most 4 dicts holding just `type`, `value`, `platform` and `origin_sid`, each a non-empty string of at most 512 bytes) and raises `ValueError` otherwise; the API owns the selector types and platforms and returns HTTP 400 for unknown ones. Selectors need `insight.evt.get`. Answers are leads, never matches: they come back in the top-level `observed_matches` with `observations` (`status` is `ok`, `incomplete`, `unavailable` or `forbidden`; only `ok` with nothing found means none), `pivot_entity` passes both through and never follows them into cards, and `at` pins the UTC day searched. An input typed `hostname` that the inventory does not know is also looked up as a foreign hostname automatically. `get_entity` cards add `also_seen_as` (Host) and `cloud_sign_ins` (Host and User) under the same permission, and a `redirect_to` can change kind (an old `eh_` Host id of a Chrome browser profile redirects to an `eu_` User).

```python
pivot = cloud.pivot_entity("fixture@example.com", type="email")
for card in pivot["cards"]:
    print(card["card"]["entity"]["id"], card.get("redirect_to"))

observed = cloud.resolve_entities(
    [{"value": "web-01"}],
    observation_selectors=[{"type": "foreign_hostname", "value": "WEB-01"}],
)
print(observed["observations"]["status"], observed.get("observed_matches"))
```

## Email Security

Connect a small pilot scope first. The connection test accepts the **saved provider record name**, rather than a credential or provider name.

```python
print(mail.get_onboarding(provider="m365"))
print(mail.test_connection("pilot"))
print(mail.get_coverage(window_days=7))
print(mail.list_messages(limit=20))  # confirm benign pilot mail arrived, too

# Keep the same filters while walking opaque cursors.
cursor = None
while True:
    page = mail.list_messages(
        verdict=["suspicious", "malicious"], cursor=cursor, limit=200,
    )
    for message in page.get("messages", []):
        print(message)
    cursor = page.get("next_cursor")
    if not cursor:
        break
```

`get_message(msg_uuid)` returns the indexed message and its parsed representation, preferring the preserved message used to judge it. Inspect `mdm_source` and `mdm_unavailable_reason`: older or unavailable content may use a reparse or have no parsed representation.

Raw EML is bytes and requires a separate permission and an audited justification:

```python
raw = mail.get_message_eml("<MSG_UUID>", justification="incident investigation")
with open("suspect.eml", "wb") as output:
    output.write(raw)
```

To inspect a local file without ingesting it, preserve its bytes with base64:

```python
import base64

with open("suspect.eml", "rb") as source:
    encoded = base64.b64encode(source.read()).decode("ascii")
print(mail.analyze(eml_b64=encoded, org_domains=["corp.example"]))
```

`mailsec.get` permits structured reads, `mailsec.set` changes triage and rules, and `mailsec.act` remediates provider mail, revises verdicts, and tests connections. Original-byte downloads require both `mailsec.get` and `mailsec.get.eml`. Provider records use `mailsec_provider.*` and credentials use `secret.*`; policy and `dr-mail` Hives reuse `mailsec.get/set`.

An organization that has opted in (a `mailsec_policy` record of type `sample_sharing`) can copy one message at a time to LimaCharlie to improve detection. `submit_sample(msg_uuid, category, reason)` needs `mailsec.act`, sends the original message to LimaCharlie (deleted after 400 days, or on `withdraw_sample(msg_uuid)` / `withdraw_submission(submission_id)`), and raises `ValueError` for an unknown category (`missed_threat`, `false_positive`, `other`) or a reason that is blank or over 1024 characters. A refusal comes back as `result: "failed"` with `error`, not as an exception. `list_submissions()` (paginated, always returns `enabled` and `available`) and `get_submission()` (includes `reviews`, one timestamp per recorded access to the copy) need `mailsec.get`.

Start with `alert_only`. Manual provider actions need an explicit `force=True` override in that mode; inspect the action and audit outcome. Bulk and campaign actions use preview and confirmation so the executed selection matches what was reviewed. See the [Email Security CLI reference](../cli/email-security.md) for these workflows, verdict revisions, campaigns, user reports, and offboarding.

## Deception

`Deception` wraps the `ext-deception` extension (subscribe with `limacharlie extension subscribe --name ext-deception`). Each method sends one extension request and returns its `data`; the extension validates everything, and arguments left as `None` (or `False`, or an empty list) are left out of the request.

```python
from limacharlie.sdk.deception import Deception

dec = Deception(org)
record = dec.get_config()                     # the extension_config record, with its etag
config = record.data
config["policies"][0]["mode"] = "live"
dec.set_config(config, etag=record.etag)      # compare-and-set; refused if saved meanwhile
print(dec.plan()["plan"])
dec.deploy()
print(dec.rollout_status()["deploy"])

page = dec.list_hosts(sort="problems", summary=True)
hits = dec.list_hits(layer="use", event_types=["deception_hit", "deception_drop_hit"])
drop = dec.create_drop("url", "finance wiki: payroll page")
print(drop["paste"]["url"])
```

`set_config()` keeps an existing record's metadata unless `enabled` or `usr_mtd` is given, and creates a missing record enabled (conditionally, so a record created meanwhile is not replaced). `update_drop()` and `rotate_drop()` are compare-and-set on the drop's `version`; with `version=None` they read the current one first. Lists return one page: pass `next_page_token` back as `page_token` until it is empty. Requests need `ext.request`; the configuration record needs `ext.conf.get` and `ext.conf.set`. See the [Deception CLI reference](../cli/deception.md).

`fleet_summary()` reads the cross-tenant board (`GET /deception/fleet/summary`, not scoped to the client's organization): one row per organization the caller can access and holds `ext.request` on, optionally an org `group`'s members, keyset-paged with `cursor`; the first page carries `rollups`. `sort`, `direction`, `statuses`, `only`, `sites`, `include_no_deception`, `query` and `issue` turn on board mode (the API orders and filters the whole scope; `sort` defaults to `hits24h`). In board mode it raises `ApiError` when a datacenter can't sort or filter the board, or doesn't confirm it applied `issue`, so an unfiltered board is never returned as the filtered one. With user credentials it mints a thin user token for the call (cached across pages, minted again once on a 401) and never touches the client's own token.

```python
page = dec.fleet_summary(sort="status", statuses=["broken", "needs_attention"])
while True:
    for row in page["orgs"]:
        print(row["oid"], row.get("status"))
    if not page.get("next_cursor"):
        break
    page = dec.fleet_summary(sort="status", statuses=["broken", "needs_attention"], cursor=page["next_cursor"])
```

## Mitigation

`Mitigation` wraps the `ext-mitigation` extension (subscribe with `limacharlie extension subscribe --name ext-mitigation`). Each method sends one impersonated extension request, so it runs with the caller's own `mitigation.*` permissions, and returns its `data`. Arguments left as `None` (or `False`, or an empty list) are left out of the request.

```python
from limacharlie.sdk.mitigation import Mitigation

mit = Mitigation(org)
print(mit.pipeline(filter="needs_you"))
mit.audit("my-mitigation", [sid])
print(mit.propose("my-mitigation", sids=[sid], enforcement="monitor", dry_run=True))
mit.propose("my-mitigation", sids=[sid], enforcement="monitor")
p = mit.proposals(mitigation_id="my-mitigation", state="awaiting_approval")["proposals"][0]
mit.approve(p["id"], p["hash"], p["digest"])     # the exact hash and digest, or refused
mit.test_monitor("my-mitigation", [sid])
mit.promote(p["id"], p["hash"], sids=[sid], expect_holds=[])
mit.remove("my-mitigation", sids=[sid])
```

`catalog()` and `catalog_status()` return lists. `install_catalog_record(id, replace_edited=False)` writes a catalog record into the org's `mitigation` hive the way the console does: a new record as a draft (create-only), an `update_available` one replaced conditionally on its etag while keeping its status and metadata, an `edited` one only with `replace_edited`; it returns the `outcome` (`installed`, `updated`, `current`, `exists` or `changed`). `set_record_status(id, "active" | "draft")` changes only a record's `data.status`, conditionally on its etag. Paged reads return `cursor` while more match: pass it back until it is absent. See the [Mitigation CLI reference](../cli/mitigation.md) for the permissions each call needs.

## Endpoint Control

`EndpointControl` (`limacharlie.sdk.endpoint_control`) wraps the user-facing requests of the `ext-app-control` extension. Policies and rules are Hive records (`endpoint_control_policy`, `endpoint_control_rule`): use `Hive` or the `endpoint-control` CLI group.

```python
from limacharlie.sdk.endpoint_control import POLICY_HIVE, EndpointControl, build_filters, build_selection
from limacharlie.sdk.hive import Hive

ec = EndpointControl(org)

# What happens on a machine, and which policy and rule settle it.
answer = ec.check("programs", sid=sid, app={"path": "/usr/bin/nc"})
print(answer["decision"], answer["enforced"], answer["reason"])
ec.check("network", platform="linux", tags=["servers"],
         connection={"remote": "203.0.113.10", "port": 443, "protocol": "tcp"})

# A deleted policy stops on the machines that no other policy covers. Count them first.
impact = ec.impact("workstations", "delete")
if impact["programs"]["losing"] == 0 and impact["network"]["losing"] == 0:
    Hive(org, POLICY_HIVE).delete("workstations")

print(ec.get_status()["event_collection"])          # do sensors send the APP_CONTROL_* events?
print(ec.get_observation_summary())
page = ec.list_observations(filters=build_filters(status=["new"], disposition=["would_block"]),
                            sort_by="hosts", limit=200)
app_id = page["observations"][0]["app_id"]
print(ec.get_observation(app_id), ec.list_observation_hosts(app_id))
print(ec.get_readiness("workstations"), ec.list_signers(prefix="micro"))

sel = build_selection(app_ids=[app_id])
plan = ec.allow_observations(sel, dry_run=True)
ec.allow_observations(sel, plan_digest=plan["plan_digest"])   # refused if the plan changed

sel = build_selection(filter=build_filters(signer="Example Corp", status=["new"]))
cursor = None
while True:
    r = ec.set_observation_status(sel, "ignored", cursor=cursor)
    if r.get("done", True):
        break
    cursor = r["next_cursor"]
```

`impact()` takes `delete`, `disable` or `update` (with the new policy in `data`) and raises `ApiError` when the extension doesn't answer with every count, so a missing count is never read as zero. `Hive` and `Configs` change a policy without counting.

`get_status()` runs with the extension's own key and needs `ext.request`. The other calls are impersonated: reads, `check()` and `impact()` need `app_control.get`, `set_observation_status()` and `allow_observations()` need `app_control.set`, all with `ext.request`. A selection takes explicit `app_ids` (at most 500) or a `filter` the extension resolves; `{}` as the filter selects every observed application. See the [Endpoint Control CLI reference](../cli/endpoint-control.md).

## Pagination and filters

List methods return one page unless documented as iterators. A short page can still have a `next_cursor`; continue until it is empty. Keep the original filters and return cursors verbatim. Boolean selectors are tri-state: omit them for no constraint, use `True` for a positive selection, and `False` for a negative selection. `list_similar_messages()` returns a bounded candidate set and does not support cursor pagination.
