"""Tests for limacharlie.sdk.cloudsec module."""

import base64
import json
import re

from unittest.mock import MagicMock

import pytest

from limacharlie.errors import ApiError
from limacharlie.sdk.cloudsec import CloudSec


OID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def mock_org():
    org = MagicMock()
    org.oid = OID
    org.client = MagicMock()
    return org


@pytest.fixture
def cs(mock_org):
    return CloudSec(mock_org)


def _get_call(mock_org):
    """Pull (url, query_pairs) out of a mocked GET client.request call."""
    args, kwargs = mock_org.client.request.call_args
    assert args[0] == "GET"
    return args[1], kwargs.get("query_params")


def _post_call(mock_org):
    """Pull (url, decoded_json_body) out of a mocked POST client.request call."""
    args, kwargs = mock_org.client.request.call_args
    assert args[0] == "POST"
    assert kwargs["content_type"] == "application/json"
    return args[1], json.loads(kwargs["raw_body"])


class TestBasics:
    def test_oid_property(self, cs):
        assert cs.oid == OID

    def test_get_omits_empty_query(self, cs, mock_org):
        mock_org.client.request.return_value = {"chokepoints": []}
        cs.list_chokepoints()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/chokepoints"
        assert qp is None


class TestFindings:
    def test_list_findings_defaults(self, cs, mock_org):
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings"
        assert qp is None

    def test_list_findings_all_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {}
        cs.list_findings(
            severity=["CRITICAL", "HIGH"],
            finding_class=["toxic_combination"],
            status=["open"],
            account=["acct-1"],
            reachable=True,
            kev=False,
            q="prod",
            sort="lc_risk",
            order="desc",
            cursor="c1",
            limit=50,
        )
        _, qp = _get_call(mock_org)
        # Repeatable keys appear once per value; booleans are lowered.
        assert qp == [
            ("severity", "CRITICAL"),
            ("severity", "HIGH"),
            ("finding_class", "toxic_combination"),
            ("status", "open"),
            ("account", "acct-1"),
            ("reachable", "true"),
            ("kev", "false"),
            ("q", "prod"),
            ("sort", "lc_risk"),
            ("order", "desc"),
            ("cursor", "c1"),
            ("limit", "50"),
        ]

    def test_finding_facets_takes_filters_only(self, cs, mock_org):
        mock_org.client.request.return_value = {}
        cs.get_finding_facets(severity=["LOW"], kev=True)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/facets"
        assert qp == [("severity", "LOW"), ("kev", "true")]

    def test_source_selector_reaches_every_findings_route(self, cs, mock_org):
        """The producer selector rides the SHARED query builder.

        All four findings routes take it, which is the point: a page, its
        facet counts, the shared-fix rollup and the CSV export are the same
        filtered set or none of them can be compared to each other.
        """
        for call, route in [
            (lambda: cs.list_findings(source="hosted"), f"cloudsec/{OID}/findings"),
            (lambda: cs.get_finding_facets(source="hosted"), f"cloudsec/{OID}/findings/facets"),
            (lambda: cs.list_finding_causes(source="hosted"), f"cloudsec/{OID}/findings/causes"),
        ]:
            mock_org.client.request.return_value = {}
            call()
            url, qp = _get_call(mock_org)
            assert url == route
            assert ("source", "hosted") in qp, f"{route} dropped the selector"

    def test_source_is_a_scalar_and_absent_by_default(self, cs, mock_org):
        """Omitted means UNCONSTRAINED and must add no query pair at all.

        A `source=` on the wire with an empty value would be an unrecognised
        producer at the backend, which matches nothing — so an unfiltered
        call would come back empty.
        """
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings()
        _, qp = _get_call(mock_org)
        assert qp is None

        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings(source="both")
        _, qp = _get_call(mock_org)
        assert qp == [("source", "both")], (
            "'both' travels to the server, which is what treats it as "
            "unconstrained — the CLI must not decide that locally"
        )

    def test_get_finding(self, cs, mock_org):
        mock_org.client.request.return_value = {"finding": {}}
        cs.get_finding("fnd_abc")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/fnd_abc"
        assert qp is None


class TestFindingWrites:
    def test_set_finding_status(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        cs.set_finding_status(
            "fnd_abc", "accepted", reason="known", expires_at=1767225600,
        )
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/fnd_abc/status"
        assert body == {"resolution": {
            "kind": "accepted", "reason": "known", "expires_at": 1767225600,
        }}

    def test_set_finding_status_reopen_omits_optionals(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        cs.set_finding_status("fnd_abc", "open")
        _, body = _post_call(mock_org)
        assert body == {"resolution": {"kind": "open"}}

    def test_bulk_set_finding_status(self, cs, mock_org):
        mock_org.client.request.return_value = {"updated": 2}
        cs.bulk_set_finding_status(["fnd_a", "fnd_b"], "mitigated", reason="fixed")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/bulk/status"
        assert body == {
            "finding_ids": ["fnd_a", "fnd_b"],
            "resolution": {"kind": "mitigated", "reason": "fixed"},
        }

    def test_set_finding_owner_empty_clears(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        cs.set_finding_owner("fnd_abc", "")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/fnd_abc/owner"
        assert body == {"owner": ""}

    def test_set_finding_ticket(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        cs.set_finding_ticket("fnd_abc", "JIRA-123")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/fnd_abc/ticket"
        assert body == {"ticket": "JIRA-123"}


class TestAttackPathsAndCiem:
    def test_list_attack_paths_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {"paths": []}
        cs.list_attack_paths(severity=["CRITICAL"], q="db")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/attack-paths"
        assert qp == [("severity", "CRITICAL"), ("q", "db")]

    def test_public_access(self, cs, mock_org):
        mock_org.client.request.return_value = {"access": []}
        cs.get_public_access()
        url, _ = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/ciem/public-access"

    def test_identity_facets(self, cs, mock_org):
        mock_org.client.request.return_value = {"facets": {}}
        cs.get_identity_facets()
        url, _ = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/ciem/facets"


class TestInventoryAndResources:
    def test_list_inventory_maps_type_selector(self, cs, mock_org):
        mock_org.client.request.return_value = {"resources": []}
        cs.list_inventory(resource_type="gcp_bucket", region="us-central1", limit=10)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/inventory"
        # resource_type is sent as the gateway's `type` selector.
        assert qp == [
            ("type", "gcp_bucket"), ("region", "us-central1"), ("limit", "10"),
        ]

    def test_list_inventory_provider_selector(self, cs, mock_org):
        mock_org.client.request.return_value = {"resources": []}
        cs.list_inventory(provider="okta")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/inventory"
        assert qp == [("provider", "okta")]

    def test_list_inventory_source_urn_selector(self, cs, mock_org):
        urn = "lcrn:1:oid:auth0:identity:user/auth0|42"
        mock_org.client.request.return_value = {"resources": [], "applied_source_urn": urn}
        cs.list_inventory(resource_type="HasPermission", source_urn=urn, q="bucket")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/inventory"
        assert qp == [
            ("type", "HasPermission"), ("q", "bucket"), ("source_urn", urn),
        ]

    def test_list_inventory_empty_source_urn_reaches_the_wire(self, cs, mock_org):
        # An empty selector must be sent (and refused by the gateway), never dropped:
        # dropping it would silently list every grant in the org.
        mock_org.client.request.return_value = {"resources": [], "applied_source_urn": ""}
        cs.list_inventory(resource_type="HasPermission", source_urn="")
        _, qp = _get_call(mock_org)
        assert ("source_urn", "") in qp

    @pytest.mark.parametrize("response", [
        {"resources": [{"urn": "every-grant"}]},
        {"resources": [{"urn": "every-grant"}], "applied_source_urn": "lcrn:1:oid:lc:identity:other"},
    ])
    def test_list_inventory_refuses_unacknowledged_source_urn(self, cs, mock_org, response):
        # A gateway that predates the selector drops it and answers with every row.
        mock_org.client.request.return_value = response
        with pytest.raises(RuntimeError, match="source_urn"):
            cs.list_inventory(resource_type="HasPermission", source_urn="lcrn:1:oid:lc:identity:a")

    def test_export_inventory_source_urn_receipt_checked_and_stripped(self, cs, mock_org):
        urn = "lcrn:1:oid:auth0:identity:user/auth0|42"
        token = base64.urlsafe_b64encode(urn.encode()).decode().rstrip("=")
        mock_org.client.request.return_value = f"# lc_source_urn_v1={token}\nurn\ngrant\n"
        assert cs.export_inventory_csv(resource_type="HasPermission", source_urn=urn) == "urn\ngrant\n"
        _, qp = _get_call(mock_org)
        assert ("source_urn", urn) in qp

    def test_export_inventory_both_receipts(self, cs, mock_org):
        urn = "lcrn:1:oid:lc:identity:a"
        iac = base64.urlsafe_b64encode(b'{"has_iac_origin":true}').decode().rstrip("=")
        src = base64.urlsafe_b64encode(urn.encode()).decode().rstrip("=")
        mock_org.client.request.return_value = (
            f"# lc_iac_filters_v1={iac}\n# lc_source_urn_v1={src}\nurn\ngrant\n"
        )
        out = cs.export_inventory_csv(resource_type="HasPermission", source_urn=urn, has_iac_origin=True)
        assert out == "urn\ngrant\n"

    @pytest.mark.parametrize("body", [
        "urn\nevery-grant\n",
        "# lc_source_urn_v1=" + base64.urlsafe_b64encode(b"lcrn:1:oid:lc:identity:other").decode().rstrip("=") + "\nurn\nx\n",
    ])
    def test_export_inventory_refuses_unacknowledged_source_urn(self, cs, mock_org, body):
        mock_org.client.request.return_value = body
        with pytest.raises(RuntimeError, match="source_urn"):
            cs.export_inventory_csv(resource_type="HasPermission", source_urn="lcrn:1:oid:lc:identity:a")

    def test_inventory_facets(self, cs, mock_org):
        mock_org.client.request.return_value = {}
        cs.get_inventory_facets()
        url, _ = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/inventory/facets"

    def test_data_security_facets(self, cs, mock_org):
        mock_org.client.request.return_value = {}
        cs.get_data_security_facets()
        url, _ = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/data-security/facets"

    def test_get_resource(self, cs, mock_org):
        mock_org.client.request.return_value = {"resource": None}
        cs.get_resource("lcrn:x")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/resource"
        assert qp == [("urn", "lcrn:x")]


class TestGraphAndQueries:
    def test_graph_neighbors(self, cs, mock_org):
        mock_org.client.request.return_value = {"graph": {}}
        cs.get_graph_neighbors("lcrn:x", limit=500)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/graph/neighbors"
        assert qp == [("urn", "lcrn:x"), ("limit", "500")]

    def test_list_queries(self, cs, mock_org):
        mock_org.client.request.return_value = {"queries": []}
        cs.list_queries()
        url, _ = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/queries"

    def test_run_query_named(self, cs, mock_org):
        mock_org.client.request.return_value = {"rows": []}
        cs.run_query(named="public_data_stores")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/query"
        assert body == {"named": "public_data_stores"}

    def test_run_query_dsl_with_projection(self, cs, mock_org):
        mock_org.client.request.return_value = {"rows": []}
        cs.run_query(query={"match": "x"}, project="graph")
        _, body = _post_call(mock_org)
        assert body == {"query": {"match": "x"}, "project": "graph"}


class TestCompliance:
    def test_report_default(self, cs, mock_org):
        mock_org.client.request.return_value = {"report": {}}
        cs.get_compliance()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance"
        assert qp is None

    def test_report_assignment(self, cs, mock_org):
        mock_org.client.request.return_value = {"report": {}}
        cs.get_compliance(assignment="prod-scope")
        _, qp = _get_call(mock_org)
        assert qp == [("assignment", "prod-scope")]

    def test_frameworks_and_assignments(self, cs, mock_org):
        mock_org.client.request.return_value = {}
        cs.list_compliance_frameworks()
        assert _get_call(mock_org)[0] == f"cloudsec/{OID}/compliance/frameworks"
        cs.list_compliance_assignments()
        assert _get_call(mock_org)[0] == f"cloudsec/{OID}/compliance/assignments"


class TestOverviewTrendsChokepoints:
    def test_overview_trend_days(self, cs, mock_org):
        mock_org.client.request.return_value = {"score": 0}
        cs.get_overview(trend_days=90)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/overview"
        assert qp == [("trend_days", "90")]

    def test_changes_limit(self, cs, mock_org):
        mock_org.client.request.return_value = {"changes": []}
        cs.list_changes(limit=100)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/changes"
        assert qp == [("limit", "100")]

    def test_risk_trend(self, cs, mock_org):
        mock_org.client.request.return_value = {"trend": []}
        cs.get_risk_trend()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/risk-trend"
        assert qp is None

    def test_scan_status_provider(self, cs, mock_org):
        mock_org.client.request.return_value = {"status": {}}
        cs.get_scan_status(provider="aws")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/scan-status"
        assert qp == [("provider", "aws")]

    def test_scan_status_provider_is_case_normalized(self, cs, mock_org):
        # The backend scan-state read is a case-sensitive lookup keyed on
        # lowercase provider ids; "AWS" would silently read as never-scanned.
        mock_org.client.request.return_value = {"status": {}}
        cs.get_scan_status(provider=" AWS ")
        _, qp = _get_call(mock_org)
        assert qp == [("provider", "aws")]

    def test_dismiss_chokepoint_with_reason(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        cs.dismiss_chokepoint("lcrn:x", reason="decom")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/chokepoints/dismiss"
        assert body == {"urn": "lcrn:x", "reason": "decom"}

    def test_restore_chokepoint(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        cs.restore_chokepoint("lcrn:x")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/chokepoints/restore"
        assert body == {"urn": "lcrn:x"}


class TestResolution:
    def test_resolve_sensors_bulk(self, cs, mock_org):
        mock_org.client.request.return_value = {"resolved": []}
        cs.resolve_sensors(["sid-1", "sid-2"])
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/resolve/sensors"
        assert qp == [("sid", "sid-1"), ("sid", "sid-2")]

    def test_resolve_assets_bulk(self, cs, mock_org):
        mock_org.client.request.return_value = {"resolved": []}
        cs.resolve_assets(["lcrn:a", "lcrn:b"])
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/resolve/assets"
        assert qp == [("urn", "lcrn:a"), ("urn", "lcrn:b")]

    def test_resolve_sensors_chunks_large_batches(self, cs, mock_org):
        # Ids ride as repeated query params, so large batches must be
        # split to stay within the ~8KB URL limit, and the per-chunk
        # responses merged.
        sids = [f"sid-{i}" for i in range(250)]
        mock_org.client.request.side_effect = [
            {"resolved": [{"sid": "a"}], "unresolved": ["x"]},
            {"resolved": [{"sid": "b"}], "unresolved": []},
            {"resolved": [], "unresolved": ["y"]},
        ]
        out = cs.resolve_sensors(sids)
        calls = mock_org.client.request.call_args_list
        assert len(calls) == 3
        sent = [kwargs["query_params"] for _, kwargs in calls]
        assert [len(qp) for qp in sent] == [100, 100, 50]
        # Every id is sent exactly once, in order.
        assert [v for qp in sent for _, v in qp] == sids
        assert out == {
            "resolved": [{"sid": "a"}, {"sid": "b"}],
            "unresolved": ["x", "y"],
        }

    def test_resolve_sensors_keeps_readiness_signal(self, cs, mock_org):
        # resolver_ready ("redis-cloudsec is provisioned") is how a caller tells
        # "no sensor runs on a cloud asset" from "the resolver is not running
        # here". Dropping it in the merge hands the caller silence instead.
        mock_org.client.request.side_effect = [
            {"resolved": [{"sid": "a"}], "unresolved": [], "resolver_ready": True},
            {"resolved": [{"sid": "b"}], "unresolved": [], "resolver_ready": True},
        ]
        out = cs.resolve_sensors([f"sid-{i}" for i in range(150)])
        assert out["resolver_ready"] is True

    def test_resolve_sensors_readiness_is_pessimistic_across_chunks(self, cs, mock_org):
        # One chunk served by a datacenter without the resolver makes the whole
        # merged answer unreliable: report not-ready rather than averaging it away.
        mock_org.client.request.side_effect = [
            {"resolved": [{"sid": "a"}], "unresolved": [], "resolver_ready": True},
            {"resolved": [], "unresolved": ["x"], "resolver_ready": False},
        ]
        out = cs.resolve_sensors([f"sid-{i}" for i in range(150)])
        assert out["resolver_ready"] is False

    def test_resolve_sensors_omits_a_signal_an_older_backend_never_sent(self, cs, mock_org):
        # A gateway/DC that predates the flag must not gain a fabricated one.
        mock_org.client.request.return_value = {"resolved": [], "unresolved": ["x"]}
        out = cs.resolve_sensors(["sid-1"])
        assert out == {"resolved": [], "unresolved": ["x"]}

    def test_resolve_assets_empty_batch_makes_no_request(self, cs, mock_org):
        out = cs.resolve_assets([])
        mock_org.client.request.assert_not_called()
        assert out == {"resolved": [], "unresolved": []}


class TestCaasm:
    def test_list_assets(self, cs, mock_org):
        mock_org.client.request.return_value = {"resources": []}
        cs.list_caasm_assets(q="laptop", limit=50)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/caasm/assets"
        assert qp == [("q", "laptop"), ("limit", "50")]

    def test_list_coverage(self, cs, mock_org):
        mock_org.client.request.return_value = {"findings": []}
        cs.list_caasm_coverage(status=["open"], severity=["HIGH"], cursor="c")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/caasm/coverage"
        assert qp == [("status", "open"), ("severity", "HIGH"), ("cursor", "c")]

    def test_policy_get(self, cs, mock_org):
        mock_org.client.request.return_value = {"resources": []}
        cs.get_caasm_policy()
        url, _ = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/caasm/policy"

    def test_policy_set(self, cs, mock_org):
        mock_org.client.request.return_value = {"ok": True}
        policy = {"expect": [{"label": "edr", "capability": "edr", "kinds": ["device"]}]}
        cs.set_caasm_policy(policy)
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/caasm/policy"
        assert body == {"policy": policy}

    def test_ingest_records(self, cs, mock_org):
        mock_org.client.request.return_value = {"result": {}}
        cs.caasm_ingest("okta", records=[{"id": "u1"}])
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/caasm/ingest"
        assert body == {"source": "okta", "records": [{"id": "u1"}]}

    def test_ingest_single_record(self, cs, mock_org):
        mock_org.client.request.return_value = {"result": {}}
        cs.caasm_ingest("crowdstrike", record={"device_id": "d1"})
        _, body = _post_call(mock_org)
        assert body == {"source": "crowdstrike", "record": {"device_id": "d1"}}


class TestProvider:
    def test_test_provider(self, cs, mock_org):
        mock_org.client.request.return_value = {"supported": True, "report": {}}
        provider = {"provider_type": "gcp", "credentials": "hive://secret/gcp-sa"}
        cs.test_provider(provider)
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/providers/test"
        assert body == {"provider": provider}

    def test_provider_manifests_all(self, cs, mock_org):
        mock_org.client.request.return_value = {"manifests": []}
        cs.get_provider_manifests()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/providers/manifest"
        assert qp is None

    def test_provider_manifests_single(self, cs, mock_org):
        mock_org.client.request.return_value = {"manifest": {}}
        cs.get_provider_manifests(provider_type="gcp")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/providers/manifest"
        assert qp == [("type", "gcp")]


class TestFleetOverview:
    def test_fleet_overview_user_creds_request_scoped_token(self, cs, mock_org):
        client = mock_org.client
        client._uid = "user-1"
        client._oauth_creds = None
        client._jwt = "org-scoped-jwt"
        client.mint_jwt.return_value = "thin-user-jwt"
        client.request.return_value = {"orgs": [], "next_cursor": ""}
        cs.get_fleet_overview(oids=["o1", "o2"], group="g1", limit=50, trend_days=90)
        # A thin user JWT avoids a huge all-org permission map in the header.
        client.mint_jwt.assert_called_once_with(oid="-")
        client.refresh_jwt.assert_not_called()
        args, kwargs = client.request.call_args
        # ...and sent as a request-scoped Authorization header against the
        # NON-oid-scoped fleet path, bypassing the client's own JWT.
        assert args == ("GET", "cloudsec/fleet/overview")
        assert kwargs["is_no_auth"] is True
        assert kwargs["extra_headers"] == {"Authorization": "Bearer thin-user-jwt"}
        assert kwargs["query_params"] == [
            ("oids", "o1"), ("oids", "o2"), ("group", "g1"),
            ("limit", "50"), ("trend_days", "90"),
        ]
        # The client's own JWT was never touched.
        assert client._jwt == "org-scoped-jwt"

    def test_fleet_overview_token_cached_across_pages(self, cs, mock_org):
        client = mock_org.client
        client._uid = "user-1"
        client._oauth_creds = None
        client.mint_jwt.return_value = "thin-user-jwt"
        client.request.return_value = {"orgs": [], "next_cursor": "c2"}
        cs.get_fleet_overview()
        cs.get_fleet_overview(cursor="c2")
        # One mint serves the whole paged sweep.
        client.mint_jwt.assert_called_once_with(oid="-")
        assert client.request.call_count == 2

    def test_fleet_overview_401_reminted_once(self, cs, mock_org):
        from limacharlie.errors import AuthenticationError
        client = mock_org.client
        client._uid = "user-1"
        client._oauth_creds = None
        client.mint_jwt.side_effect = ["stale-jwt", "fresh-jwt"]
        client.request.side_effect = [
            AuthenticationError("401"), {"orgs": []},
        ]
        out = cs.get_fleet_overview()
        assert out == {"orgs": []}
        # The 401 re-minted the thin user token (not the client's org-scoped
        # refresh) and retried with it.
        assert client.mint_jwt.call_count == 2
        assert all(call.kwargs == {"oid": "-"} for call in client.mint_jwt.call_args_list)
        assert client.request.call_args[1]["extra_headers"] == {
            "Authorization": "Bearer fresh-jwt",
        }
        client.refresh_jwt.assert_not_called()

    def test_fleet_overview_persistent_401_raises(self, cs, mock_org):
        from limacharlie.errors import AuthenticationError
        client = mock_org.client
        client._uid = "user-1"
        client._oauth_creds = None
        client.mint_jwt.return_value = "thin-user-jwt"
        client.request.side_effect = AuthenticationError("401")
        with pytest.raises(AuthenticationError):
            cs.get_fleet_overview()
        # The cached token was dropped so the next call starts fresh.
        assert cs._fleet_jwt is None

    def test_fleet_overview_org_key_uses_current_jwt(self, cs, mock_org):
        client = mock_org.client
        client._uid = None
        client._oauth_creds = None
        client.request.return_value = {"orgs": []}
        cs.get_fleet_overview()
        client.mint_jwt.assert_not_called()
        client.refresh_jwt.assert_not_called()
        args, kwargs = client.request.call_args
        assert args == ("GET", "cloudsec/fleet/overview")
        assert kwargs["query_params"] is None

    def test_fleet_overview_all_orgs_opt_out(self, cs, mock_org):
        client = mock_org.client
        client._uid = "user-1"
        client._oauth_creds = None
        client.request.return_value = {"orgs": []}
        cs.get_fleet_overview(all_orgs=False)
        client.mint_jwt.assert_not_called()
        client.refresh_jwt.assert_not_called()


class TestCsvExports:
    def test_export_findings_csv(self, cs, mock_org):
        mock_org.client.request.return_value = "col_a,col_b\n1,2\n"
        out = cs.export_findings_csv(severity=["CRITICAL"], status=["open"], q="prod")
        args, kwargs = mock_org.client.request.call_args
        assert args == ("GET", f"cloudsec/{OID}/findings")
        assert kwargs["query_params"] == [
            ("severity", "CRITICAL"), ("status", "open"), ("q", "prod"),
            ("format", "csv"),
        ]
        assert kwargs["raw_response"] is True
        assert out == "col_a,col_b\n1,2\n"

    def test_export_inventory_csv(self, cs, mock_org):
        mock_org.client.request.return_value = "urn\n"
        cs.export_inventory_csv(resource_type="Bucket", provider="gcp")
        args, kwargs = mock_org.client.request.call_args
        assert args == ("GET", f"cloudsec/{OID}/inventory")
        assert kwargs["query_params"] == [
            ("type", "Bucket"), ("provider", "gcp"), ("format", "csv"),
        ]
        assert kwargs["raw_response"] is True

    def test_export_compliance_csv(self, cs, mock_org):
        mock_org.client.request.return_value = "control\n"
        cs.export_compliance_csv(framework="cis-aws")
        args, kwargs = mock_org.client.request.call_args
        assert args == ("GET", f"cloudsec/{OID}/compliance")
        assert kwargs["query_params"] == [
            ("framework", "cis-aws"), ("format", "csv"),
        ]
        assert kwargs["raw_response"] is True

    def test_export_query_csv(self, cs, mock_org):
        mock_org.client.request.return_value = "a\n"
        cs.export_query_csv(named="public_data_stores")
        args, kwargs = mock_org.client.request.call_args
        assert args == ("POST", f"cloudsec/{OID}/query")
        assert kwargs["query_params"] == [("format", "csv")]
        assert json.loads(kwargs["raw_body"]) == {"named": "public_data_stores"}
        assert kwargs["raw_response"] is True

    def test_export_inventory_csv_account_empty(self, cs, mock_org):
        mock_org.client.request.return_value = "urn\n"
        cs.export_inventory_csv(provider="gcp", account_empty=True)
        _, kwargs = mock_org.client.request.call_args
        assert kwargs["query_params"] == [
            ("provider", "gcp"), ("account_empty", "true"), ("format", "csv"),
        ]


class TestFindingClassesAndTopology:
    def test_finding_classes(self, cs, mock_org):
        mock_org.client.request.return_value = {"classes": ["misconfig"]}
        cs.get_finding_classes()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/classes"
        assert qp is None

    def test_topology(self, cs, mock_org):
        mock_org.client.request.return_value = {"available": True}
        cs.get_topology()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/topology"
        assert qp is None


class TestIdentityGet:
    def test_get_identity(self, cs, mock_org):
        mock_org.client.request.return_value = {"identity": {}}
        cs.get_identity("lcrn:sa")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/ciem/identity"
        assert qp == [("urn", "lcrn:sa")]


class TestInventoryAccountEmpty:
    def test_list_inventory_account_empty(self, cs, mock_org):
        mock_org.client.request.return_value = {"resources": []}
        cs.list_inventory(account_empty=True)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/inventory"
        assert qp == [("account_empty", "true")]

    def test_deprecated_alias_is_preserved_on_wire(self, cs, mock_org):
        mock_org.client.request.return_value = {"resources": []}
        cs.list_inventory(account_unscoped=True)
        _, qp = _get_call(mock_org)
        assert qp == [("account_unscoped", "true")]

    def test_list_inventory_false_is_omitted(self, cs, mock_org):
        # The estate-wide default must not accidentally select the accountless bucket.
        mock_org.client.request.return_value = {"resources": []}
        cs.list_inventory(account_empty=False)
        _, qp = _get_call(mock_org)
        assert qp is None

    def test_conflicting_aliases_are_rejected(self, cs):
        with pytest.raises(ValueError, match="cannot have different values"):
            cs.list_inventory(account_empty=True, account_unscoped=False)


class TestPolicyAuthoring:
    def test_policy_vocabulary(self, cs, mock_org):
        mock_org.client.request.return_value = {"surfaces": {}}
        cs.get_policy_vocabulary()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/policy/vocabulary"
        assert qp is None

    def test_suggest_minimal(self, cs, mock_org):
        mock_org.client.request.return_value = {"values": []}
        cs.suggest_policy_values("name", "prod")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/policy/suggest"
        assert body == {"dimension": "name", "q": "prod"}

    def test_suggest_all_options(self, cs, mock_org):
        mock_org.client.request.return_value = {"values": []}
        cs.suggest_policy_values("account", "1234", target="compute", limit=10)
        _, body = _post_call(mock_org)
        assert body == {
            "dimension": "account", "q": "1234",
            "target": "compute", "limit": 10,
        }

    def test_simulate_resource_match_minimal(self, cs, mock_org):
        mock_org.client.request.return_value = {"evaluated": 0, "matched": 0}
        cs.simulate_resource_match([{"name_glob": "prod-*"}])
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/simulate/resources"
        assert body == {"rules": [{"name_glob": "prod-*"}]}

    def test_simulate_resource_match_all_options(self, cs, mock_org):
        mock_org.client.request.return_value = {"evaluated": 0, "matched": 0}
        cs.simulate_resource_match(
            [{"tag": "pci"}], target="data_store",
            surface="classification.data_stores",
            resource_types=["DataStore"], sample_limit=10,
        )
        _, body = _post_call(mock_org)
        assert body == {
            "rules": [{"tag": "pci"}], "target": "data_store",
            "surface": "classification.data_stores",
            "resource_types": ["DataStore"], "sample_limit": 10,
        }

    def test_simulate_finding_match(self, cs, mock_org):
        mock_org.client.request.return_value = {"evaluated": 1, "matched": 1}
        cs.simulate_finding_match({"finding_class": "misconfig"}, sample_limit=5)
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/simulate/findings"
        assert body == {"match": {"finding_class": "misconfig"}, "sample_limit": 5}

    def test_simulate_finding_match_empty_match(self, cs, mock_org):
        mock_org.client.request.return_value = {"evaluated": 9, "matched": 9}
        cs.simulate_finding_match({})
        _, body = _post_call(mock_org)
        assert body == {"match": {}}


class TestOwnerSelector:
    def test_owner_values_are_repeated(self, cs, mock_org):
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings(owner=["alice@corp.com", "bob@corp.com"])
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings"
        assert qp == [
            ("owner", "alice@corp.com"), ("owner", "bob@corp.com"),
        ]

    def test_empty_owner_selects_the_unassigned_bucket(self, cs, mock_org):
        # The empty string is a REAL selection here (findings nobody owns),
        # so it must reach the wire as `owner=` rather than be dropped as
        # an unset value — dropping it would widen the read to the estate.
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings(owner=[""])
        _, qp = _get_call(mock_org)
        assert qp == [("owner", "")]

    def test_owner_mine_or_nobodys(self, cs, mock_org):
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings(owner=["alice@corp.com", ""])
        _, qp = _get_call(mock_org)
        assert qp == [("owner", "alice@corp.com"), ("owner", "")]

    def test_no_owner_sends_no_selector(self, cs, mock_org):
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings()
        _, qp = _get_call(mock_org)
        assert qp is None

    def test_facets_owner_pin_rides_alongside_the_filter(self, cs, mock_org):
        mock_org.client.request.return_value = {"facets": {}}
        cs.get_finding_facets(owner=[""], owner_pin=["me@corp.com"])
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/facets"
        assert qp == [("owner", ""), ("owner_pin", "me@corp.com")]

    def test_export_carries_the_owner_filter(self, cs, mock_org):
        mock_org.client.request.return_value = "urn\n"
        cs.export_findings_csv(owner=["alice@corp.com"], status=["open"])
        _, kwargs = mock_org.client.request.call_args
        assert kwargs["query_params"] == [
            ("status", "open"), ("owner", "alice@corp.com"), ("format", "csv"),
        ]


class TestFindingCauses:
    def test_rollup_defaults(self, cs, mock_org):
        mock_org.client.request.return_value = {"causes": [], "distinct": 0}
        cs.list_finding_causes()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings/causes"
        assert qp is None

    def test_rollup_with_filters_and_limit(self, cs, mock_org):
        mock_org.client.request.return_value = {"causes": [], "distinct": 0}
        cs.list_finding_causes(
            severity=["CRITICAL"], status=["open"], owner=[""], limit=5,
        )
        _, qp = _get_call(mock_org)
        assert qp == [
            ("severity", "CRITICAL"), ("status", "open"), ("owner", ""),
            ("limit", "5"),
        ]

    def test_single_cause_count(self, cs, mock_org):
        mock_org.client.request.return_value = {
            "causes": [{"key": "lcrn:fw", "count": 22}], "distinct": 1,
        }
        cs.list_finding_causes(cause="lcrn:fw")
        _, qp = _get_call(mock_org)
        assert qp == [("cause", "lcrn:fw")]


class TestIdentityAccessList:
    def test_full_cross_filter(self, cs, mock_org):
        mock_org.client.request.return_value = {
            "principals": [], "next_cursor": None,
        }
        cs.list_identity_access(
            source=["okta", "gcp"], account=["proj-1"],
            region=["us-central1"], kind=["service_account"],
            criticality=["critical"], risk_band=["critical"], mfa="off",
            admin=True, external=False, with_sensitive=True,
            q="deploy", cursor="c1", limit=50,
        )
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/ciem/identities"
        assert qp == [
            ("account", "proj-1"), ("region", "us-central1"),
            ("source", "okta"), ("source", "gcp"),
            ("kind", "service_account"), ("criticality", "critical"),
            ("risk_band", "critical"), ("mfa", "off"),
            ("admin", "true"), ("external", "false"),
            ("with_sensitive", "true"), ("q", "deploy"),
            ("cursor", "c1"), ("limit", "50"),
        ]

    def test_unset_tristate_sends_nothing(self, cs, mock_org):
        # Absent is NOT false: forwarding a false would pin the dimension.
        mock_org.client.request.return_value = {"principals": []}
        cs.list_identity_access()
        _, qp = _get_call(mock_org)
        assert qp is None

    def test_false_tristate_is_forwarded(self, cs, mock_org):
        mock_org.client.request.return_value = {"principals": []}
        cs.list_identity_access(admin=False)
        _, qp = _get_call(mock_org)
        assert qp == [("admin", "false")]

    def test_facets_take_the_same_filter(self, cs, mock_org):
        mock_org.client.request.return_value = {"facets": {}}
        cs.get_identity_facets(kind=["user"], mfa="unknown", public=True)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/ciem/facets"
        assert qp == [("kind", "user"), ("mfa", "unknown"), ("public", "true")]

    def test_facets_unfiltered_is_unchanged(self, cs, mock_org):
        mock_org.client.request.return_value = {"facets": {}}
        cs.get_identity_facets()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/ciem/facets"
        assert qp is None


class TestDataStoreList:
    def test_full_cross_filter(self, cs, mock_org):
        mock_org.client.request.return_value = {
            "stores": [], "next_cursor": "",
        }
        cs.list_data_stores(
            provider=["gcp"], account=["proj-1"], region=["us-central1"],
            store_kind=["bucket"], tier=["critical"], data_class=["pii"],
            sensitivity=True, exposure=False, q="prod", limit=50,
        )
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/data-security/stores"
        assert qp == [
            ("provider", "gcp"), ("account", "proj-1"),
            ("region", "us-central1"), ("store_kind", "bucket"),
            ("tier", "critical"), ("data_class", "pii"),
            ("sensitivity", "true"), ("exposure", "false"),
            ("q", "prod"), ("limit", "50"),
        ]

    def test_unscoped_bucket_selector_survives(self, cs, mock_org):
        # An empty placement value selects the unscoped bucket.
        mock_org.client.request.return_value = {"stores": []}
        cs.list_data_stores(account=[""])
        _, qp = _get_call(mock_org)
        assert qp == [("account", "")]

    def test_facets_take_the_same_filter(self, cs, mock_org):
        mock_org.client.request.return_value = {"facets": {}}
        cs.get_data_security_facets(store_kind=["bucket"], exposure=True)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/data-security/facets"
        assert qp == [("store_kind", "bucket"), ("exposure", "true")]

    def test_facets_unfiltered_is_unchanged(self, cs, mock_org):
        mock_org.client.request.return_value = {"facets": {}}
        cs.get_data_security_facets()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/data-security/facets"
        assert qp is None


class TestFreeTier:
    def test_free_tier(self, cs, mock_org):
        mock_org.client.request.return_value = {
            "is_free_tier": True, "sensor_quota": 2, "max_providers": 2,
            "enabled_providers": 1,
        }
        out = cs.get_free_tier()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/free-tier"
        assert qp is None
        assert out["max_providers"] == 2


class TestCodeLane:
    """The AppSec code lane's read surface."""

    def test_list_code_repos_defaults(self, cs, mock_org):
        mock_org.client.request.return_value = {"repos": []}
        cs.list_code_repos()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/repos"
        assert qp is None

    def test_list_code_repos_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {"repos": []}
        cs.list_code_repos(q="fixtures", has_findings=True,
                           provider="github", cursor="c1", limit=50)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/repos"
        assert ("q", "fixtures") in qp
        assert ("has_findings", "true") in qp
        assert ("provider", "github") in qp
        assert ("cursor", "c1") in qp
        assert ("limit", "50") in qp

    def test_has_findings_false_is_a_real_selection(self, cs, mock_org):
        """False must reach the wire; only None means 'no constraint'.

        Dropping it would silently return the whole repository list under a
        filter the caller believes is narrowing it to the clean ones.
        """
        mock_org.client.request.return_value = {"repos": []}
        cs.list_code_repos(has_findings=False)
        _, qp = _get_call(mock_org)
        assert ("has_findings", "false") in qp

        mock_org.client.request.return_value = {"repos": []}
        cs.list_code_repos(has_findings=None)
        _, qp = _get_call(mock_org)
        assert qp is None

    def test_iter_code_repos_follows_short_pages(self, cs, mock_org):
        """A filtered page can be SHORT and still not be the last one.

        The walk must be driven by next_cursor, never by the page length —
        stopping on a short page silently truncates the caller's inventory.
        """
        pages = [
            {"repos": [{"repo": "acme/api"}], "next_cursor": "c1"},
            {"repos": [], "next_cursor": "c2"},
            {"repos": [{"repo": "acme/web"}], "next_cursor": ""},
        ]
        mock_org.client.request.side_effect = pages
        got = list(cs.iter_code_repos(q="acme"))
        assert [r["repo"] for r in got] == ["acme/api", "acme/web"]
        assert mock_org.client.request.call_count == 3

    def test_get_code_status(self, cs, mock_org):
        mock_org.client.request.return_value = {"code": [], "totals": {}}
        cs.get_code_status()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/status"
        assert qp is None

    def test_get_code_sbom_sends_the_key_as_a_query_value(self, cs, mock_org):
        """The repository key goes in ``?repo=``, never in the path.

        The key holds a '/', so as a path segment it would need encoding
        that intermediaries may undo; as a query value it is carried as-is.
        """
        mock_org.client.request.return_value = {"sbom": None}
        cs.get_code_sbom("acme/api")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/sbom"
        assert qp == [("repo", "acme/api")]

    def test_get_code_sbom_provider(self, cs, mock_org):
        mock_org.client.request.return_value = {"sbom": None}
        cs.get_code_sbom("acme/platform/api", provider="gitlab")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/sbom"
        assert qp == [("repo", "acme/platform/api"), ("provider", "gitlab")]

    def test_rescan_code_repo_posts_the_trigger(self, cs, mock_org):
        mock_org.client.request.return_value = {"accepted": True}
        cs.rescan_code_repo("refractionPOINT/lc-appsec-fixtures",
                            ref="refs/heads/main", provider="github")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/code/scan"
        assert body == {
            "repo": "refractionPOINT/lc-appsec-fixtures",
            "source": "manual",
            "ref": "refs/heads/main",
            "provider": "github",
        }

    def test_rescan_code_repo_omits_optionals(self, cs, mock_org):
        """An empty ref must not reach the wire.

        The host declines a ref that names a branch other than the one the
        last scan cloned, and an empty string is not 'unspecified' to a
        gateway that bounds every non-empty field it forwards.
        """
        mock_org.client.request.return_value = {"accepted": True}
        cs.rescan_code_repo("api")
        _, body = _post_call(mock_org)
        assert body == {"repo": "api", "source": "manual"}
    def test_autofix_code_finding_posts_only_the_finding_id(self, cs, mock_org):
        """The finding id is the ONLY input that decides anything.

        There is deliberately no package or version parameter: the backend
        resolves the id against the dependency rows its own scan produced, so
        a fix can never be requested for a package or a version the org's own
        scan did not find. A body that could carry them would be the way past
        that.
        """
        mock_org.client.request.return_value = {"accepted": True}
        cs.autofix_code_finding("fnd_" + "a" * 32)
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/code/autofix"
        assert body == {"finding_id": "fnd_" + "a" * 32}

    def test_autofix_code_finding_forwards_the_repository_hint(self, cs, mock_org):
        mock_org.client.request.return_value = {"accepted": True}
        cs.autofix_code_finding("fnd_" + "b" * 32,
                                repo="refractionPOINT/lc-appsec-fixtures",
                                provider="github")
        _, body = _post_call(mock_org)
        assert body == {
            "finding_id": "fnd_" + "b" * 32,
            "repo": "refractionPOINT/lc-appsec-fixtures",
            "provider": "github",
        }

    def test_ingest_code_results_sends_bytes_as_base64(self, cs, mock_org):
        """A document read from a file is sent base64, NOT decoded and re-encoded.

        The documents this takes are files — the scanner writes report.json.gz —
        so decoding a gzip stream locally only to re-serialize it as JSON would
        parse a multi-megabyte payload twice, and could not represent a
        compressed one at all.
        """
        mock_org.client.request.return_value = {"result": {}}
        cs.ingest_code_results("acme/api", "report", b"\x1f\x8bnot-really-gzip",
                               commit="c0ffee")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/code/ingest"
        assert body["repo"] == "acme/api"
        assert body["source"] == "report"
        assert body["commit"] == "c0ffee"
        assert base64.b64decode(body["document_b64"]) == b"\x1f\x8bnot-really-gzip"
        assert "document" not in body

    def test_ingest_code_results_sends_an_object_as_an_object(self, cs, mock_org):
        """An already-parsed document goes in `document`: re-encoding it to base64
        would make the gateway's JSON body opaque for no gain."""
        mock_org.client.request.return_value = {"result": {}}
        cs.ingest_code_results("acme/api", "sarif", {"version": "2.1.0", "runs": []})
        _, body = _post_call(mock_org)
        assert body["document"] == {"version": "2.1.0", "runs": []}
        assert "document_b64" not in body

    def test_ingest_code_results_sends_the_default_branch(self, cs, mock_org):
        """The shipping branch reaches the backend, because for a repository
        LimaCharlie does not collect nothing else can state it — and it is
        omitted, never guessed, when the caller does not know it."""
        mock_org.client.request.return_value = {"result": {}}
        cs.ingest_code_results("byo-only/demo", "sarif", "{}", default_branch="trunk")
        _, body = _post_call(mock_org)
        assert body["default_branch"] == "trunk"

    def test_ingest_code_results_omits_what_was_not_given(self, cs, mock_org):
        """An absent commit must not become an empty one: '' is a value, and a
        finding stamped with a blank revision is worse than one with none."""
        mock_org.client.request.return_value = {"result": {}}
        cs.ingest_code_results("acme/api", "cyclonedx", "{}")
        _, body = _post_call(mock_org)
        assert "commit" not in body and "ref" not in body and "provider" not in body

    def test_download_code_sbom_returns_none_when_absent(self, cs, mock_org):
        """No SBOM yet is a normal answer, not an exception."""
        mock_org.client.request.return_value = {
            "sbom": None, "reason": "sbom_not_generated_yet"}
        assert cs.download_code_sbom("acme/api") is None

    def test_repo_filter_rides_the_findings_worklist(self, cs, mock_org):
        """repo is an ordinary findings selector, on every worklist read."""
        for call, path in (
            (lambda: cs.list_findings(repo=["acme/api", "acme/web"]), "findings"),
            (lambda: cs.get_finding_facets(repo=["acme/api", "acme/web"]), "findings/facets"),
            (lambda: cs.list_finding_causes(repo=["acme/api", "acme/web"]), "findings/causes"),
        ):
            mock_org.client.request.reset_mock()
            mock_org.client.request.return_value = {}
            call()
            url, qp = _get_call(mock_org)
            assert url == f"cloudsec/{OID}/{path}"
            assert ("repo", "acme/api") in qp
            assert ("repo", "acme/web") in qp

    def test_get_code_capabilities_omits_empty_repo(self, cs, mock_org):
        mock_org.client.request.return_value = {"connections": []}
        cs.get_code_capabilities()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/capabilities"
        assert qp is None

    def test_get_code_capabilities_forwards_repo(self, cs, mock_org):
        """A GitLab repository nested under a group/subgroup namespace is a
        valid key here too — this call does not split it, so the whole
        string simply rides the query param."""
        mock_org.client.request.return_value = {"connections": []}
        cs.get_code_capabilities(repo="acme/platform/backend")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/capabilities"
        assert qp == [("repo", "acme/platform/backend")]

    def test_get_code_fixes_defaults(self, cs, mock_org):
        mock_org.client.request.return_value = {"fixes": [], "distinct": 0}
        cs.get_code_fixes()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/fixes"
        assert qp is None

    def test_get_code_fixes_forwards_cursor_and_limit(self, cs, mock_org):
        mock_org.client.request.return_value = {"fixes": [], "distinct": 0}
        cs.get_code_fixes(cursor="abc", limit=20)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/fixes"
        assert ("cursor", "abc") in qp
        assert ("limit", "20") in qp

    def test_iter_code_fixes_follows_the_cursor(self, cs, mock_org):
        """A short page is not necessarily the last one — the walk must
        follow next_cursor until it is empty, the same rule
        iter_code_repos already follows."""
        pages = [
            {"fixes": [{"key": "a"}], "next_cursor": "page2"},
            {"fixes": [{"key": "b"}], "next_cursor": ""},
        ]
        mock_org.client.request.side_effect = pages
        got = list(cs.iter_code_fixes())
        assert got == [{"key": "a"}, {"key": "b"}]
        assert mock_org.client.request.call_count == 2


class TestFindingVulnerabilitySelectors:
    def test_repeatable_keys_reach_the_wire_once_per_value(self, cs, mock_org):
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings(
            grain=["package", "cve"],
            fix_state=["fix_available"],
            exploit_band=["kev_overdue", "kev_due"],
            image_urn=["lcrn:img:a", "lcrn:img:b"],
            resource_type=["compute_instance", "none"],
            cause="lcrn:fw/allow-all",
        )
        _url, qp = _get_call(mock_org)
        assert ("grain", "package") in qp
        assert ("grain", "cve") in qp
        assert ("fix_state", "fix_available") in qp
        assert ("exploit_band", "kev_overdue") in qp
        assert ("exploit_band", "kev_due") in qp
        assert ("image_urn", "lcrn:img:a") in qp
        assert ("image_urn", "lcrn:img:b") in qp
        assert ("resource_type", "compute_instance") in qp
        assert ("resource_type", "none") in qp
        assert ("cause", "lcrn:fw/allow-all") in qp

    def test_unset_selectors_are_absent_not_empty(self, cs, mock_org):
        """An omitted grain must not reach the wire at all.

        Sending `grain=` would be a value, and the server treats an
        unrecognised value as "matches nothing" — a confidently empty
        worklist. Absence is what means "apply the default".
        """
        mock_org.client.request.return_value = {"findings": []}
        cs.list_findings(severity=["HIGH"])
        _url, qp = _get_call(mock_org)
        keys = {k for k, _ in qp}
        assert "grain" not in keys
        assert "fix_state" not in keys
        assert "exploit_band" not in keys
        assert "resource_type" not in keys
        assert "image_urn" not in keys
        assert "cause" not in keys

    def test_facets_and_causes_and_export_take_them_too(self, cs, mock_org):
        for call, key in (
            (lambda: cs.get_finding_facets(grain=["cve"], resource_type=["identity"]), "findings/facets"),
            (lambda: cs.list_finding_causes(grain=["cve"], resource_type=["identity"]), "findings/causes"),
        ):
            mock_org.client.request.return_value = {}
            call()
            url, qp = _get_call(mock_org)
            assert url.endswith(key)
            assert ("grain", "cve") in qp
            assert ("resource_type", "identity") in qp

        mock_org.client.request.return_value = "a,b\n"
        cs.export_findings_csv(grain=["cve"], image_urn=["lcrn:img:a"],
                               resource_type=["identity"])
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/findings"
        assert ("grain", "cve") in qp
        assert ("image_urn", "lcrn:img:a") in qp
        assert ("resource_type", "identity") in qp
        assert ("format", "csv") in qp


class TestCodePRCheckAndWebhook:
    def test_check_pull_request_body(self, cs, mock_org):
        mock_org.client.request.return_value = {"accepted": True}
        cs.check_pull_request(
            "acme/api", 42, "a" * 40, "b" * 40, "edited",
            prev_base_sha="c" * 40,
        )
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/code/pr_check"
        assert body == {
            "repo": "acme/api", "pr": 42,
            "base_sha": "a" * 40, "head_sha": "b" * 40,
            "action": "edited", "prev_base_sha": "c" * 40,
        }

    def test_check_pull_request_always_sends_an_action(self, cs, mock_org):
        """The minimal body still carries `action`.

        The gateway tolerates an absent action, but the collection host
        behind it tests membership of a closed set with no empty-string
        exemption — so a body without one is refused every time. `action`
        is a required argument for that reason, and the minimal request
        must not be one the server cannot accept.
        """
        mock_org.client.request.return_value = {"accepted": True}
        cs.check_pull_request("acme/api", 1, "a" * 40, "b" * 40,
                              "synchronize")
        _url, body = _post_call(mock_org)
        assert set(body) == {"repo", "pr", "base_sha", "head_sha", "action"}
        assert body["action"] == "synchronize"

    def test_action_is_required(self, cs, mock_org):
        with pytest.raises(TypeError):
            cs.check_pull_request("acme/api", 1, "a" * 40, "b" * 40)

    def test_configure_code_webhook_body(self, cs, mock_org):
        mock_org.client.request.return_value = {"state": "available"}
        cs.configure_code_webhook("my-github", "https://h/o/k/s", "s" * 24)
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/code/webhook"
        assert body == {"connection": "my-github",
                        "url": "https://h/o/k/s", "secret": "s" * 24}


class TestContainerImages:
    def test_list_image_repos_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {"image_repos": []}
        cs.list_image_repos(
            q="prod", provider=["aws"], registry=["r1"], region=["us-east-1"],
            has_findings=False, has_images=True,
            scanning_state="disabled", sort="risk", order="desc",
            limit=50,
        )
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/image-repos"
        assert ("has_findings", "false") in qp
        assert ("has_images", "true") in qp
        # Scalar on the wire: the gateway reads only the first value, so
        # sending a list would drop every value after it in silence.
        assert [v for k, v in qp if k == "scanning_state"] == ["disabled"]
        assert ("sort", "risk") in qp

    def test_tri_state_none_is_absent(self, cs, mock_org):
        mock_org.client.request.return_value = {"image_repos": []}
        cs.list_image_repos(provider=["aws"])
        _url, qp = _get_call(mock_org)
        keys = {k for k, _ in qp}
        assert "has_findings" not in keys
        assert "has_images" not in keys

    def test_image_repo_facets_url(self, cs, mock_org):
        mock_org.client.request.return_value = {"total": 0}
        cs.get_image_repo_facets(provider=["gcp"])
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/image-repos/facets"
        assert qp == [("provider", "gcp")]

    def test_list_container_images_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {"images": []}
        cs.list_container_images(
            repo_urn=["lcrn:repo:1"], tag=["latest", "v2"], findings="with",
            running=True, signed=False, sort="pushed",
        )
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/images"
        assert ("repo_urn", "lcrn:repo:1") in qp
        assert ("tag", "latest") in qp
        assert ("tag", "v2") in qp
        assert ("findings", "with") in qp
        assert ("running", "true") in qp
        assert ("signed", "false") in qp

    def test_get_container_image_quotes_the_digest(self, cs, mock_org):
        """The digest carries a ':' and must not split the path."""
        mock_org.client.request.return_value = {"image": {}}
        digest = "sha256:" + "ab" * 32
        cs.get_container_image(digest)
        url, _qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/code/images/sha256%3A" + "ab" * 32

    def test_iter_container_images_follows_the_cursor(self, cs, mock_org):
        """A short page is not the last one — only next_cursor says so."""
        pages = [
            {"images": [{"urn": "a"}], "next_cursor": "c1"},
            {"images": [{"urn": "b"}, {"urn": "c"}], "next_cursor": ""},
        ]
        mock_org.client.request.side_effect = pages
        assert [r["urn"] for r in cs.iter_container_images()] == \
            ["a", "b", "c"]
        assert mock_org.client.request.call_count == 2

    def test_iter_image_repos_follows_the_cursor(self, cs, mock_org):
        pages = [
            {"image_repos": [{"urn": "a"}], "next_cursor": "c1"},
            {"image_repos": [], "next_cursor": ""},
        ]
        mock_org.client.request.side_effect = pages
        assert [r["urn"] for r in cs.iter_image_repos()] == ["a"]
        assert mock_org.client.request.call_count == 2


class TestComplianceV2SDK:
    def test_create_run_omits_unset(self, cs, mock_org):
        mock_org.client.request.return_value = {"run": {}}
        cs.create_compliance_run(assignment="prod")
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance/v2"
        assert re.fullmatch("[0-9a-f]{32}", body.pop("run_id"))
        assert body == {"assignment": "prod"}

    def test_create_run_asks_for_the_same_run_until_it_is_finished(self, cs, mock_org, monkeypatch):
        """The assessment outlives a 504. A new run id would start another one."""
        waits = []
        monkeypatch.setattr("limacharlie.sdk.cloudsec.time.sleep", waits.append)
        mock_org.client.request.side_effect = [
            ApiError("timeout", status_code=504), ApiError("timeout", status_code=504), {"run": {"run_id": "r"}}]
        assert cs.create_compliance_run(framework="cis-aws") == {"run": {"run_id": "r"}}
        calls = mock_org.client.request.call_args_list
        assert len({c.kwargs["raw_body"] for c in calls}) == 1
        assert [c.kwargs["retry_gateway_timeout"] for c in calls] == [False] * 3
        assert len(waits) == 2

    def test_create_run_that_is_not_finished_in_time_names_the_run(self, cs, mock_org):
        mock_org.client.request.side_effect = ApiError("timeout", status_code=504)
        with pytest.raises(ApiError, match="--run-id audit-q4") as err:
            cs.create_compliance_run(run_id="audit-q4", timeout=0)
        assert err.value.status_code == 504
        assert mock_org.client.request.call_count == 1

    def test_create_run_does_not_repeat_a_refusal(self, cs, mock_org):
        mock_org.client.request.side_effect = ApiError("unknown compliance assignment", status_code=400)
        with pytest.raises(ApiError, match="unknown compliance assignment"):
            cs.create_compliance_run(assignment="nope")
        assert mock_org.client.request.call_count == 1

    def test_list_runs_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {"runs": []}
        cs.list_compliance_runs(run_id="r1", limit=10)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance/runs"
        assert ("run_id", "r1") in qp
        assert ("limit", "10") in qp

    def test_attestation_body_and_scope_ride_separately(self, cs, mock_org):
        """The scope is a query selector; the revision is the body."""
        mock_org.client.request.return_value = {"attestations": []}
        att = {"id": "a1", "revision": 2, "control_key": "1.1",
               "outcome": "pass"}
        cs.create_compliance_attestation(att, assignment="prod",
                                         framework="cis-aws")
        args, kwargs = mock_org.client.request.call_args
        assert args[0] == "POST"
        assert args[1] == f"cloudsec/{OID}/compliance/attestations"
        assert json.loads(kwargs["raw_body"]) == att
        assert set(kwargs["query_params"]) == {("framework", "cis-aws"),
                                               ("assignment", "prod")}

    def test_events_selectors(self, cs, mock_org):
        mock_org.client.request.return_value = {"events": []}
        cs.list_compliance_events(assignment="prod", days=30, limit=500)
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance/events"
        assert set(qp) == {("assignment", "prod"), ("days", "30"),
                           ("limit", "500")}

    def test_export_sends_format_not_fmt(self, cs, mock_org):
        """The wire name is `format`; `fmt` only avoids shadowing a builtin."""
        mock_org.client.request.return_value = {"format": "pdf"}
        cs.export_compliance_run("r1", fmt="pdf", brand="Acme")
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance/export"
        assert set(qp) == {("run_id", "r1"), ("format", "pdf"),
                           ("brand", "Acme")}

    def test_schedules_read_and_write(self, cs, mock_org):
        mock_org.client.request.return_value = {"schedules": []}
        cs.list_compliance_schedules()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance/schedules"
        assert qp is None

        sched = {"id": "s1", "revision": 1}
        cs.set_compliance_schedule(sched)
        url, body = _post_call(mock_org)
        assert url == f"cloudsec/{OID}/compliance/schedules"
        assert body == sched

    def test_azure_scope_hierarchy(self, cs, mock_org):
        mock_org.client.request.return_value = {"edges": [],
                                                "traversable": False}
        cs.get_azure_scope_hierarchy()
        url, qp = _get_call(mock_org)
        assert url == f"cloudsec/{OID}/azure/scope-hierarchy"
        assert qp is None


def _iac_response(receipt, method):
    if method.startswith('export_'):
        token = base64.urlsafe_b64encode(json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()).decode().rstrip('=')
        return '# lc_iac_filters_v1=' + token + '\nname\nfixture\n'
    return {'applied_iac_filters': receipt}


class TestIaCQuerySelectors:
    @pytest.mark.parametrize('method', ['list_findings', 'get_finding_facets', 'list_finding_causes', 'export_findings_csv'])
    def test_same_selectors_and_tenant_on_every_finding_surface(self, cs, mock_org, method):
        mock_org.client.request.return_value = _iac_response({"has_iac_origin": False, "iac_attribution": ["unknown", "ambiguous"]}, method)
        getattr(cs, method)(has_iac_origin=False, iac_attribution=['unknown', 'ambiguous'])
        url, pairs = _get_call(mock_org)
        assert url.startswith(f'cloudsec/{OID}/')
        assert ('has_iac_origin', 'false') in pairs
        assert [v for k, v in pairs if k == 'iac_attribution'] == ['unknown', 'ambiguous']
        assert all(k != 'oid' for k, _ in pairs)

    @pytest.mark.parametrize('method', ['list_inventory', 'get_inventory_facets', 'export_inventory_csv'])
    def test_inventory_false_is_not_omitted(self, cs, mock_org, method):
        mock_org.client.request.return_value = _iac_response({"has_iac_origin": False}, method)
        getattr(cs, method)(has_iac_origin=False)
        url, pairs = _get_call(mock_org)
        assert url.startswith(f'cloudsec/{OID}/')
        assert ('has_iac_origin', 'false') in pairs

    @pytest.mark.parametrize('value', ['', 'false', 0, 1, [], {}])
    @pytest.mark.parametrize('method', ['list_findings', 'get_finding_facets', 'list_finding_causes', 'export_findings_csv', 'list_inventory', 'get_inventory_facets', 'export_inventory_csv'])
    def test_malformed_boolean_never_sends_request(self, cs, mock_org, value, method):
        with pytest.raises(ValueError):
            getattr(cs, method)(has_iac_origin=value)
        mock_org.client.request.assert_not_called()

    @pytest.mark.parametrize('value', [[], 'unknown', ['safe'], ['unknown'] * 5, [None], [{}], ['UNKNOWN']])
    def test_malformed_verdict_never_sends_request(self, cs, mock_org, value):
        with pytest.raises(ValueError):
            cs.list_findings(iac_attribution=value)
        mock_org.client.request.assert_not_called()

    def test_other_tenant_cannot_change_bound_client(self, cs, mock_org):
        other = MagicMock()
        other.oid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        other.client.request.return_value = _iac_response({'has_iac_origin': True}, 'list_inventory')
        mock_org.client.request.return_value = _iac_response({'has_iac_origin': True}, 'list_inventory')
        CloudSec(other).list_inventory(has_iac_origin=True)
        cs.list_inventory(has_iac_origin=True)
        assert _get_call(mock_org)[0] == f'cloudsec/{OID}/inventory'
        assert _get_call(other)[0] == f'cloudsec/{other.oid}/inventory'


@pytest.mark.parametrize('method', ['list_findings', 'get_finding_facets', 'list_finding_causes', 'export_findings_csv', 'list_inventory', 'get_inventory_facets', 'export_inventory_csv'])
def test_iac_query_refuses_legacy_or_mismatched_server(cs, mock_org, method):
    for receipt in [None, {}, {'has_iac_origin': True}, {'has_iac_origin': 0}]:
        mock_org.client.request.return_value = _iac_response(receipt, method)
        with pytest.raises(RuntimeError, match='not acknowledged'):
            getattr(cs, method)(has_iac_origin=False)


def test_iac_csv_receipt_is_removed_after_validation(cs, mock_org):
    mock_org.client.request.return_value = _iac_response({'has_iac_origin': False}, 'export_inventory_csv')
    assert cs.export_inventory_csv(has_iac_origin=False) == 'name\nfixture\n'
    for invalid in ['name\nfixture\n', '# lc_iac_filters_v1=%%%\nname\n', '# lc_iac_filters_v1=' + 'a' * 1024 + '\n']:
        mock_org.client.request.return_value = invalid
        with pytest.raises(RuntimeError, match='not acknowledged'):
            cs.export_inventory_csv(has_iac_origin=False)


class TestCodeProvenance:
    def test_raw_bundle_bytes_and_tenant_path(self, cs, mock_org):
        raw = b'{ "mediaType" : "bundle" }'
        cs.push_code_provenance(raw)
        args, kwargs = mock_org.client.request.call_args
        assert args == ("POST", f"cloudsec/{OID}/code/provenance")
        assert kwargs["raw_body"] == raw
        assert kwargs["content_type"] == "application/json"

    def test_bounds_before_network(self, cs, mock_org):
        with pytest.raises(ValueError):
            cs.push_code_provenance(b"x" * ((1 << 20) + 1))
        mock_org.client.request.assert_not_called()

    def test_read_selectors(self, cs, mock_org):
        cs.list_code_provenance(commit="b" * 40, digest="sha256:" + "a" * 64, cursor="page")
        path, params = _get_call(mock_org)
        assert path == f"cloudsec/{OID}/code/provenance"
        assert dict(params) == {"commit": "b" * 40, "digest": "sha256:" + "a" * 64, "cursor": "page"}

    @pytest.mark.parametrize("document", [1_000_000_000, None, [1, 2], True])
    def test_wrong_type_rejected_without_allocation_or_network(self, cs, mock_org, document):
        with pytest.raises(TypeError):
            cs.push_code_provenance(document)
        mock_org.client.request.assert_not_called()


class TestProductContractUpdates:
    def test_m365_certificate_stays_org_scoped_and_preserves_replace(self, cs, mock_org):
        cs.mint_m365_certificate("my-entra", client_id="application-guid", replace=True)
        path, body = _post_call(mock_org)
        assert path == f"cloudsec/{OID}/providers/m365/certificate"
        assert body == {"connection": "my-entra", "client_id": "application-guid", "replace": True}

    def test_m365_certificate_is_idempotent_by_default(self, cs, mock_org):
        cs.mint_m365_certificate("my-entra")
        _, body = _post_call(mock_org)
        assert body == {"connection": "my-entra", "replace": False}

    def test_lineage_filter_requires_server_receipt_and_normalizes_or_values(self, cs, mock_org):
        mock_org.client.request.return_value = {"images": [], "applied_lineage_status": ["asserted", "unknown"]}
        cs.list_container_images(lineage_status=["unknown", " asserted ", "unknown"], cursor="page2")
        _, pairs = _get_call(mock_org)
        assert pairs == [("lineage_status", "asserted"), ("lineage_status", "unknown"), ("cursor", "page2")]

    @pytest.mark.parametrize("receipt", [None, [], ["inferred"], "unknown"])
    def test_lineage_filter_refuses_unacknowledged_result(self, cs, mock_org, receipt):
        mock_org.client.request.return_value = {"images": [], "applied_lineage_status": receipt}
        with pytest.raises(RuntimeError, match="not acknowledged"):
            cs.list_container_images(lineage_status=["unknown"])

    @pytest.mark.parametrize("selector", [[], [""], ["verfied"], "unknown", [None]])
    def test_invalid_lineage_filter_never_widens_request(self, cs, mock_org, selector):
        with pytest.raises(ValueError, match="lineage_status"):
            cs.list_container_images(lineage_status=selector)
        mock_org.client.request.assert_not_called()

    @pytest.mark.parametrize("value", [True, False])
    def test_lineage_facets_preserve_explicit_boolean(self, cs, mock_org, value):
        cs.get_image_repo_facets(lineage_facet=value, provider=["aws"])
        _, pairs = _get_call(mock_org)
        assert pairs == [("provider", "aws"), ("lineage_facet", str(value).lower())]

    def test_caasm_posture_empty_is_unreported_not_unfiltered(self, cs, mock_org):
        cs.list_caasm_assets(kind=["device"], source=["okta", "ms_graph"],
                             posture_encryption=["", "encrypted"], posture_managed=["managed"],
                             posture_screen_lock=["enabled"], posture_compromised=["false"],
                             sort="last_seen", cursor="c2", limit=10)
        _, pairs = _get_call(mock_org)
        assert pairs == [("kind", "device"), ("source", "okta"), ("source", "ms_graph"),
                         ("posture_encryption", ""), ("posture_encryption", "encrypted"),
                         ("posture_screen_lock", "enabled"), ("posture_compromised", "false"),
                         ("posture_managed", "managed"), ("sort", "last_seen"),
                         ("cursor", "c2"), ("limit", "10")]

    @pytest.mark.parametrize("method", ["export_findings_csv", "export_inventory_csv"])
    def test_chunked_csv_preserves_resume_cursor_and_filter(self, cs, mock_org, method):
        mock_org.client.request.return_value = "name\nexample\n# next_cursor=c3\n"
        result = getattr(cs, method)(q="example", max_rows=2000, cursor="c2")
        _, pairs = _get_call(mock_org)
        assert pairs == [("q", "example"), ("max_rows", "2000"), ("cursor", "c2"), ("format", "csv")]
        assert result.endswith("# next_cursor=c3\n")
        assert mock_org.client.request.call_args.kwargs["raw_response"] is True

    @pytest.mark.parametrize("method", ["export_findings_csv", "export_inventory_csv"])
    @pytest.mark.parametrize("args", [{"max_rows": 0}, {"max_rows": 100001}, {"max_rows": True},
                                     {"max_rows": 1.5}, {"cursor": "c2"}])
    def test_invalid_export_chunk_never_resumes_at_wrong_position(self, cs, mock_org, method, args):
        with pytest.raises(ValueError):
            getattr(cs, method)(**args)
        mock_org.client.request.assert_not_called()


@pytest.mark.parametrize("provider", ["gitlab", "bitbucket"])
def test_scm_pr_check_resolves_base_without_caller_sha(cs, mock_org, provider):
    cs.check_pull_request("acme/api", 42, head_sha="b" * 40, action="synchronize", provider=provider)
    _, body = _post_call(mock_org)
    assert "base_sha" not in body
    assert body["head_sha"] == "b" * 40
    assert body["provider"] == provider


def test_github_pr_check_requires_base_before_http(cs, mock_org):
    with pytest.raises(ValueError, match="base_sha"):
        cs.check_pull_request("acme/api", 42, head_sha="b" * 40, action="opened")
    mock_org.client.request.assert_not_called()
