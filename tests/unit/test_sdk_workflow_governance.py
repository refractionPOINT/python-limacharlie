"""Workflows policy grants, launch bindings, shared records and the inspection/preview/record/reconcile/monitor routes."""

import json
from unittest.mock import MagicMock, patch

import pytest

from limacharlie.errors import ApiError, ValidationError
from limacharlie.sdk import workflows as wf_mod
from limacharlie.sdk.hive import HiveRecord
from limacharlie.sdk.workflows import (
    Workflows,
    WorkflowsError,
    build_connection_record,
    build_policy,
    check_field_path,
    check_library_record,
    check_table_record,
    launch_inputs,
    source_launch,
    suggest_launch_bindings,
)

OID = "11111111-2222-3333-4444-555555555555"
SHA = "b" * 64
RUN_ID = "c" * 64
ETAG = "d" * 64


@pytest.fixture
def org():
    org = MagicMock()
    org.oid = OID
    org.client = MagicMock()
    return org


@pytest.fixture
def wf(org):
    return Workflows(org)


def _sent(org):
    call = org.client.request.call_args
    return call.args[0], call.args[1], call.kwargs, json.loads(call.kwargs["raw_body"])


# ---------------------------------------------------------------------------
# Policy fields
# ---------------------------------------------------------------------------

class TestPolicyFields:
    def test_every_new_field_round_trips(self):
        data = build_policy(
            SHA, inspect_seconds=3600, inspect_fields=["lookup.hostname", "input.sids.0"],
            connections={"crm": {"host": "crm.example.com", "secret": "hive://secret/crm", "kind": "bearer"}},
            http_hosts=["crm.example.com"], shared_connections={"jira": "corp-jira"},
            require_review=True, require_tests=True, owner="SOC team", max_active=10,
            max_starts_per_hour=100, paused=True,
            monitor={"failures": True, "silence_seconds": 3600, "channel": "soc-alerts"},
            tables={"seen-hosts": "write", "vip": "read"},
            ai_agents=["triage"], ai_max_budget_usd=2.5, ai_max_steps=4,
            private_actions=["cmdb-asset"],
        )
        assert data["inspect_seconds"] == 3600
        assert data["inspect_fields"] == ["lookup.hostname", "input.sids.0"]
        assert data["shared_connections"] == {"jira": "corp-jira"}
        assert data["require_review"] is data["require_tests"] is data["paused"] is True
        assert data["monitor"] == {"failures": True, "silence_seconds": 3600, "channel": "soc-alerts"}
        assert data["tables"] == {"seen-hosts": "write", "vip": "read"}
        assert (data["ai_agents"], data["ai_max_budget_usd"], data["ai_max_steps"]) == (["triage"], 2.5, 4)
        assert data["private_actions"] == ["cmdb-asset"]

    def test_absent_and_false_fields_are_left_out(self):
        assert build_policy(SHA, require_review=False, paused=False, inspect_seconds=0) == {"sha256": SHA}

    @pytest.mark.parametrize("kwargs, match", [
        ({"inspect_seconds": 3600}, "inspect_fields must list"),
        ({"inspect_fields": ["a.b"]}, "needs inspect_seconds"),
        ({"inspect_seconds": 59, "inspect_fields": ["a.b"]}, "from 60 to 604800"),
        ({"inspect_seconds": True, "inspect_fields": ["a.b"]}, "from 60 to 604800"),
        ({"inspect_seconds": 60, "inspect_fields": ["a.b", "a.b"]}, "twice"),
        ({"inspect_seconds": 60, "inspect_fields": ["a.b"] * 0}, "inspect_fields must list"),
        ({"shared_connections": {"crm": "x"},
          "connections": {"crm": {"host": "a.example.com", "secret": "hive://secret/s", "kind": "bearer"}},
          "http_hosts": ["a.example.com"]}, "also an inline connection"),
        ({"shared_connections": {f"c{i}": "x" for i in range(17)}}, "more than 16"),
        ({"shared_connections": {"Bad": "x"}}, "slug"),
        ({"owner": ""}, "non-empty"),
        ({"owner": "x" * 129}, "128"),
        ({"owner": "a\nb"}, "control"),
        ({"max_active": 0}, "1 to 1000"),
        ({"max_starts_per_hour": 10001}, "1 to 10000"),
        ({"paused": "yes"}, "boolean"),
        ({"monitor": {}}, "watch something"),
        ({"monitor": {"silence_seconds": 299}}, "300 to 2592000"),
        ({"monitor": {"slow_seconds": 86401}}, "1 to 86400"),
        ({"monitor": {"failures": True, "detail": "x"}}, "unknown field"),
        ({"tables": {"t": "admin"}}, "read or write"),
        ({"tables": {f"t{i}": "read" for i in range(17)}}, "1 to 16"),
        ({"ai_agents": ["a"]}, "go together"),
        ({"ai_agents": ["a"], "ai_max_budget_usd": 0, "ai_max_steps": 1}, "above 0"),
        ({"ai_agents": ["a"], "ai_max_budget_usd": 101, "ai_max_steps": 1}, "above 0"),
        ({"ai_agents": ["a"], "ai_max_budget_usd": float("nan"), "ai_max_steps": 1}, "above 0"),
        ({"ai_agents": ["a", "a"], "ai_max_budget_usd": 1, "ai_max_steps": 1}, "twice"),
        ({"ai_agents": ["a"], "ai_max_budget_usd": 1, "ai_max_steps": 17}, "1 to 16"),
        ({"private_actions": []}, "1 to 16"),
        ({"private_actions": ["x", "x"]}, "twice"),
    ])
    def test_bad_values_are_refused(self, kwargs, match):
        with pytest.raises(ValidationError, match=match):
            build_policy(SHA, **kwargs)

    @pytest.mark.parametrize("path", ["lookup.hostname", "input.sids.0", "a.b.10", "s." + ".".join(["x"] * 15)])
    def test_field_paths_accepted(self, path):
        assert check_field_path(path) == path

    @pytest.mark.parametrize("path", [
        "lookup", "0.x", "a.01", "a.B", "a..b", "a.b c", "a." + "x" * 65, "s." + ".".join(["x"] * 16), "",
    ])
    def test_field_paths_refused(self, path):
        with pytest.raises(ValidationError):
            check_field_path(path)

    def test_set_policy_accepts_and_writes_the_new_fields(self, wf, org):
        policy = {"sha256": SHA, "private_actions": ["cmdb"], "owner": "SOC", "require_tests": True}
        out = wf.set_policy("flow", policy)
        assert out["policy"] == policy
        params = org.client.request.call_args.kwargs["params"]
        assert json.loads(params["data"]) == policy

    def test_set_policy_still_refuses_unknown_fields(self, wf, org):
        with pytest.raises(ValidationError, match="unknown policy field"):
            wf.set_policy("flow", {"sha256": SHA, "launch": []})
        org.client.request.assert_not_called()

    def test_pin_keeps_the_new_fields(self, wf, org):
        rec = HiveRecord(name="flow", data={"sha256": "a" * 64, "private_actions": ["x"], "paused": True}, etag="e1")
        with patch.object(wf_mod, "Hive") as cls:
            cls.return_value.get.return_value = rec
            out = wf.pin_policy("flow", SHA)
        assert out["policy"] == {"sha256": SHA, "private_actions": ["x"], "paused": True}


# ---------------------------------------------------------------------------
# Contextual launch
# ---------------------------------------------------------------------------

def _source(launch=None, inputs=None):
    doc = {"schema": 1, "inputs": inputs if inputs is not None else
           {"detection_id": "string", "sid": "string", "reason": "string", "case_number": "number"},
           "steps": [{"id": "a", "use": "transform", "with": {}}]}
    if launch is not None:
        doc["launch"] = launch
    return json.dumps(doc)


class TestLaunch:
    def test_inputs_bound_from_the_item_plus_operator_inputs(self):
        src = _source([{"kind": "detection", "bindings": {"detection_id": "detect_id", "sid": "sid"}}])
        item = {"detect_id": "d-1", "sid": "s-1", "cat": "x", "detection": {}}
        assert launch_inputs(src, "detection", item, {"reason": "triage"}) == {
            "detection_id": "d-1", "sid": "s-1", "reason": "triage"}

    def test_strict_types(self):
        src = _source([{"kind": "case", "bindings": {"case_number": "case_number"}}])
        with pytest.raises(ValidationError, match="not a number"):
            launch_inputs(src, "case", {"case_number": "12"})
        with pytest.raises(ValidationError, match="not a number"):
            launch_inputs(src, "case", {"case_number": True})
        assert launch_inputs(src, "case", {"case_number": 12}) == {"case_number": 12}

    def test_missing_field_kind_and_conflicting_extra(self):
        src = _source([{"kind": "sensor", "bindings": {"sid": "sid"}}])
        with pytest.raises(ValidationError, match="has no sid"):
            launch_inputs(src, "sensor", {"hostname": "h"})
        with pytest.raises(ValidationError, match="no launch from a case"):
            launch_inputs(src, "case", {})
        with pytest.raises(ValidationError, match="bound from the sensor"):
            launch_inputs(src, "sensor", {"sid": "s"}, {"sid": "other"})

    @pytest.mark.parametrize("launch, match", [
        ([], "1 to 6"),
        ([{"kind": "detection", "bindings": {}}] * 7, "1 to 6"),
        ([{"kind": "alert", "bindings": {}}], "kind must be"),
        ([{"kind": "sensor", "bindings": {}}, {"kind": "sensor", "bindings": {}}], "twice"),
        ([{"kind": "sensor", "bindings": {"nope": "sid"}}], "no input"),
        ([{"kind": "sensor", "bindings": {"sid": "detect_id"}}], "no field"),
        ([{"kind": "case", "bindings": {"sid": "case_number"}}], "is a number"),
        ([{"kind": "sensor", "bindings": {}, "auto": True}], "exactly"),
    ])
    def test_bad_launch_refused(self, launch, match):
        with pytest.raises(ValidationError, match=match):
            source_launch(_source(launch))

    def test_suggestions_use_exact_known_names_and_types(self):
        src = _source(inputs={"detection_id": "string", "sid": "string", "sids": "string", "hostname": "string"})
        assert suggest_launch_bindings(src, "detection") == {"detection_id": "detect_id", "sid": "sid"}
        # sids is declared as a string, so the array field is not suggested; hostname is not a known identifier.
        assert suggest_launch_bindings(src, "sensors") == {}
        assert suggest_launch_bindings(src, "sensor") == {"sid": "sid"}


# ---------------------------------------------------------------------------
# Shared records
# ---------------------------------------------------------------------------

class TestRecordShapes:
    def test_connection_with_test_secret(self):
        data = build_connection_record("jira.example.com", "hive://secret/jira", "api_key", header="X-Key",
                                       test_secret="hive://secret/jira-test")
        assert data == {"host": "jira.example.com", "secret": "hive://secret/jira", "kind": "api_key",
                        "header": "X-Key", "test_secret": "hive://secret/jira-test"}

    @pytest.mark.parametrize("kwargs, match", [
        ({"test_secret": "hive://secret/s"}, "separate secret"),
        ({"test_secret": "plain"}, "hive://secret"),
        ({"header": "X"}, "only for an api_key"),
    ])
    def test_connection_refused(self, kwargs, match):
        with pytest.raises(ValidationError, match=match):
            build_connection_record("a.example.com", "hive://secret/s", "bearer", **kwargs)

    def test_tests_record(self):
        content = json.dumps({"version": 1, "cases": [
            {"name": "ok", "inputs": {}, "mocks": {}, "expect": {"state": "completed", "steps": {"a": "completed"}}}]})
        data = check_library_record("flow", {"kind": "tests", "content": content, "workflow": "flow"})
        assert data == {"kind": "tests", "content": content, "workflow": "flow"}

    @pytest.mark.parametrize("name, data, match", [
        ("other", {"kind": "tests", "content": '{"version":1,"cases":[]}', "workflow": "flow"}, "named after"),
        ("flow", {"kind": "tests", "content": '{"version":1,"cases":[]}'}, "invalid workflow name"),
        ("t", {"kind": "template", "content": '{"a":1,"a":2}'}, "duplicate key"),
        ("t", {"kind": "template", "content": '{"s":"hive://secret/x"}'}, "Hive secret"),
        ("t", {"kind": "template", "content": "[1]"}, "JSON object"),
        ("t", {"kind": "template", "content": '{"a":NaN}'}, "not valid JSON"),
        ("t", {"kind": "template", "content": '{"a":"' + "x" * (256 * 1024) + '"}'}, "limit is 262144"),
        ("t", {"kind": "script", "content": "{}"}, "kind must be"),
        ("t", {"kind": "template", "content": "{}", "run": True}, "unknown field"),
        ("flow", {"kind": "tests", "workflow": "flow",
                  "content": json.dumps({"version": 1, "cases": [
                      {"name": "x", "inputs": {}, "mocks": {}, "expect": {"state": "completed"}}] * 2})}, "unique"),
        ("flow", {"kind": "tests", "workflow": "flow",
                  "content": json.dumps({"version": 1, "cases": [
                      {"name": str(i), "inputs": {}, "mocks": {}, "expect": {"state": "completed"}}
                      for i in range(33)]})}, "at most 32"),
        ("flow", {"kind": "tests", "workflow": "flow", "content": '{"version":2,"cases":[]}'}, "version"),
    ])
    def test_library_refused(self, name, data, match):
        with pytest.raises(ValidationError, match=match):
            check_library_record(name, data)

    def test_table_record(self):
        data = {"columns": {"host": "string", "seen": "timestamp", "det": "detection"}, "ttl_seconds": 86400}
        assert check_table_record(data) == data

    @pytest.mark.parametrize("data, match", [
        ({"columns": {"a": "string"}}, "exactly"),
        ({"columns": {"a": "string"}, "ttl_seconds": 59}, "60 to 2592000"),
        ({"columns": {}, "ttl_seconds": 60}, "1 to 32"),
        ({"columns": {"a": "blob"}, "ttl_seconds": 60}, "type must be"),
        ({"columns": {"A": "string"}, "ttl_seconds": 60}, "slug"),
        ({"columns": {"a": "string"}, "ttl_seconds": 60, "extra": 1}, "exactly"),
    ])
    def test_table_refused(self, data, match):
        with pytest.raises(ValidationError, match=match):
            check_table_record(data)


class TestRecordHives:
    @pytest.mark.parametrize("method, hive, data", [
        ("set_connection", "workflow_connection", {"host": "a.example.com", "secret": "hive://secret/s",
                                                   "kind": "bearer"}),
        ("set_table", "workflow_table", {"columns": {"a": "string"}, "ttl_seconds": 60}),
        ("set_library", "workflow_library", {"kind": "template", "content": "{}"}),
    ])
    def test_create_is_create_only_and_sent_once(self, wf, org, method, hive, data):
        out = getattr(wf, method)("rec", data)
        assert out == {"name": "rec", "data": data, "created": True}
        call = org.client.request.call_args
        assert call.args == ("POST", f"hive/{hive}/{OID}/rec/data")
        assert call.kwargs["params"]["etag"] == wf_mod._CREATE_ONLY_ETAG
        assert call.kwargs["retry_gateway_timeout"] is False and call.kwargs["redact_body"] is True

    def test_replace_sends_the_etag(self, wf, org):
        wf.set_table("rec", {"columns": {"a": "string"}, "ttl_seconds": 60}, etag="e7")
        assert org.client.request.call_args.kwargs["params"]["etag"] == "e7"

    def test_bad_data_is_not_sent(self, wf, org):
        with pytest.raises(ValidationError):
            wf.set_table("rec", {"columns": {"a": "blob"}, "ttl_seconds": 60})
        org.client.request.assert_not_called()

    def test_denied_read_names_the_permission(self, wf):
        with patch.object(wf_mod, "Hive") as cls:
            cls.return_value.list.side_effect = ApiError("permission denied", status_code=403)
            with patch.object(wf_mod, "is_permission_denied", return_value=True):
                with pytest.raises(WorkflowsError) as err:
                    wf.list_connections()
        assert "workflow_policy.get" in err.value.suggestion
        assert err.value.status_code == 403

    def test_list_and_delete(self, wf, org):
        rec = HiveRecord(name="t", data={"columns": {"a": "string"}, "ttl_seconds": 60}, enabled=True, etag="e")
        with patch.object(wf_mod, "Hive") as cls:
            cls.return_value.list.return_value = {"t": rec}
            rows = wf.list_tables()
        assert rows[0]["name"] == "t" and rows[0]["data"]["ttl_seconds"] == 60 and rows[0]["etag"] == "e"
        wf.delete_library("t")
        assert org.client.request.call_args.args == ("DELETE", f"hive/workflow_library/{OID}/t")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class TestInspect:
    def test_inspect(self, wf, org):
        answer = {"run_id": RUN_ID, "workflow": "flow", "sha256": SHA, "expires_at": "2026-12-14T00:00:00Z",
                  "fields": {"lookup.hostname": "h1", "lookup.count": 3, "lookup.ok": None}}
        org.client.request.return_value = answer
        assert wf.inspect_run(RUN_ID) == answer
        verb, path, kwargs, body = _sent(org)
        assert (verb, path, body) == ("POST", f"workflows/{OID}/runs/{RUN_ID}/inspect", {})
        assert "retry_gateway_timeout" not in kwargs

    @pytest.mark.parametrize("run_id", ["C" * 64, "c" * 63, "run-1", "../" + "c" * 61])
    def test_only_canonical_run_ids(self, wf, org, run_id):
        with pytest.raises(ValidationError):
            wf.inspect_run(run_id)
        org.client.request.assert_not_called()

    @pytest.mark.parametrize("answer", [
        {"run_id": "e" * 64, "fields": {}},
        {"run_id": RUN_ID, "fields": {"a.b": {"nested": 1}}},
        {"run_id": RUN_ID, "fields": {"a.b": [1]}},
        {"run_id": RUN_ID},
    ])
    def test_bad_answers_refused(self, wf, org, answer):
        org.client.request.return_value = answer
        with pytest.raises(WorkflowsError):
            wf.inspect_run(RUN_ID)


class TestPreview:
    def test_preview_is_sent_once(self, wf, org):
        org.client.request.return_value = {"workflow": "flow", "step": "lookup", "sha256": SHA, "fields": {"x.y": 1}}
        out = wf.preview_read("flow", SHA, "lookup", {"sid": "s"})
        assert out["fields"] == {"x.y": 1}
        verb, path, kwargs, body = _sent(org)
        assert path == f"workflows/{OID}/preview"
        assert body == {"workflow": "flow", "sha256": SHA, "step": "lookup", "inputs": {"sid": "s"},
                        "environment": "test"}
        assert kwargs["retry_gateway_timeout"] is False and kwargs["retry_quota_errors"] is False

    def test_answer_for_another_step_is_refused(self, wf, org):
        org.client.request.return_value = {"workflow": "flow", "step": "other", "sha256": SHA, "fields": {}}
        with pytest.raises(WorkflowsError, match="another workflow"):
            wf.preview_read("flow", SHA, "lookup", {}, environment="live")

    def test_bad_environment(self, wf, org):
        with pytest.raises(ValidationError):
            wf.preview_read("flow", SHA, "lookup", {}, environment="prod")
        org.client.request.assert_not_called()


class TestRecords:
    def test_search_page(self, wf, org):
        page = {"rows": [{"key": "k", "value": {"a": 1}, "expires_at": "t", "etag": ETAG}], "cursor": "f" * 64}
        org.client.request.return_value = page
        assert wf.search_records("seen", cursor="e" * 64) == page
        assert _sent(org)[3] == {"table": "seen", "cursor": "e" * 64}

    @pytest.mark.parametrize("page", [
        {"rows": [{"key": "k", "value": {}, "etag": ETAG}] * 51},
        {"rows": [{"key": "k", "value": "v", "etag": ETAG}]},
        {"rows": [], "cursor": "../x"},
        {},
    ])
    def test_malformed_page(self, wf, org, page):
        org.client.request.return_value = page
        with pytest.raises(WorkflowsError):
            wf.search_records("seen")

    def test_iter_is_bounded(self, wf, org):
        org.client.request.side_effect = [
            {"rows": [{"key": str(i), "value": {}, "etag": ETAG}], "cursor": f"{i:064x}"} for i in range(1, 4)]
        with pytest.raises(WorkflowsError, match="more than 2 pages"):
            list(wf.iter_records("seen", max_pages=2))

    def test_iter_refuses_a_repeated_cursor(self, wf, org):
        org.client.request.return_value = {"rows": [], "cursor": "f" * 64}
        with pytest.raises(WorkflowsError, match="repeated"):
            list(wf.iter_records("seen"))

    def test_put_create_only_and_replace(self, wf, org):
        org.client.request.return_value = {"changed": True}
        assert wf.change_record("seen", "k", "put", value={"a": 1}) == {"changed": True}
        verb, path, kwargs, body = _sent(org)
        assert path == f"workflows/{OID}/records/change"
        assert body == {"table": "seen", "key": "k", "action": "put", "value": {"a": 1}}
        assert kwargs["retry_gateway_timeout"] is False
        wf.change_record("seen", "k", "put", value={"a": 2}, etag=ETAG)
        assert _sent(org)[3]["etag"] == ETAG

    @pytest.mark.parametrize("kwargs, match", [
        ({"action": "delete"}, "needs the row's etag"),
        ({"action": "delete", "etag": ETAG, "value": {}}, "no value"),
        ({"action": "put"}, "JSON object"),
        ({"action": "put", "value": {}, "etag": "nope"}, "64 lowercase hex"),
        ({"action": "upsert"}, "put or delete"),
    ])
    def test_change_refused_locally(self, wf, org, kwargs, match):
        with pytest.raises(ValidationError, match=match):
            wf.change_record("seen", "k", **kwargs)
        org.client.request.assert_not_called()

    def test_key_bounds(self, wf, org):
        with pytest.raises(ValidationError, match="512"):
            wf.change_record("seen", "é" * 257, "delete", etag=ETAG)

    def test_malformed_change_answer_is_an_unknown_outcome(self, wf, org):
        org.client.request.return_value = {}
        with pytest.raises(WorkflowsError, match="outcome is unknown") as err:
            wf.change_record("seen", "k", "delete", etag=ETAG)
        assert "Search the table" in err.value.suggestion

    def test_gateway_timeout_on_change_is_reported_as_uncertain(self, wf, org):
        org.client.request.side_effect = ApiError("timeout", status_code=504)
        with pytest.raises(WorkflowsError) as err:
            wf.change_record("seen", "k", "delete", etag=ETAG)
        assert "may or may not" in err.value.suggestion


class TestReconcileAndMonitors:
    def test_reconcile(self, wf, org):
        org.client.request.return_value = {"run_id": RUN_ID, "state": "unknown", "sha256": SHA}
        wf.reconcile_run(RUN_ID, 9, "not_applied")
        verb, path, kwargs, body = _sent(org)
        assert path == f"workflows/{OID}/runs/{RUN_ID}/reconcile"
        assert body == {"expected_seq": "9", "outcome": "not_applied"}
        assert kwargs["retry_gateway_timeout"] is False

    def test_reconcile_receipt_for_another_run_is_unknown(self, wf, org):
        org.client.request.return_value = {"run_id": "e" * 64, "state": "unknown"}
        with pytest.raises(WorkflowsError, match="outcome is unknown"):
            wf.reconcile_run(RUN_ID, 9, "applied")

    @pytest.mark.parametrize("args", [(RUN_ID, 0, "applied"), (RUN_ID, 1, "maybe"), ("x", 1, "applied")])
    def test_reconcile_refused_locally(self, wf, org, args):
        with pytest.raises(ValidationError):
            wf.reconcile_run(*args)
        org.client.request.assert_not_called()

    def test_monitors(self, wf, org):
        answer = {"alerts": [{"workflow": "flow", "kind": "silence", "at": "t", "state": "open"}], "partial": False}
        org.client.request.return_value = answer
        assert wf.list_monitors("flow") == answer
        assert _sent(org)[3] == {"workflow": "flow"}

    @pytest.mark.parametrize("answer", [{"alerts": [{}] * 101, "partial": False}, {"alerts": []}, {"partial": True}])
    def test_monitors_malformed(self, wf, org, answer):
        org.client.request.return_value = answer
        with pytest.raises(WorkflowsError):
            wf.list_monitors()


def test_blocked_run_stops_polling():
    assert "blocked" in wf_mod.TERMINAL_RUN_STATES


def test_capabilities_include_the_new_features():
    for cap in ("expressions", "revisions", "triggers", "foreach", "subflow", "on_error", "http_options",
                "connectors", "replay", "settled", "history", "contextual_launch", "inspection", "preview_read", "records", "governance", "monitoring",
                "shared_connections", "team_library", "private_actions"):
        assert cap in wf_mod.CAPABILITIES


def test_new_hive_paths_are_redacted_in_debug():
    from limacharlie.client import Client

    client = Client(oid=OID, api_key="k", jwt="t")
    seen = []
    client._debug_request = lambda verb, url, headers, body, redact: seen.append(redact)
    client._debug_curl_cmd = lambda *a: None
    with patch("limacharlie.client.urlopen", side_effect=OSError("offline")):
        for hive in ("workflow_connection", "workflow_library", "workflow_table"):
            with pytest.raises(Exception):
                client._rest_call(f"hive/{hive}/{OID}/x/data", "GET")
    assert seen == [True, True, True]


def test_deep_library_returns_validation_error():
    with pytest.raises(ValidationError):
        check_library_record("demo", {"kind": "template", "content": "[" * 12000 + "]" * 12000})


def test_source_depth_bound():
    assert source_launch('{"a":' + '[' * 63 + ']' * 63 + '}') == []
    for depth in (64, 12000):
        with pytest.raises(ValidationError):
            source_launch('{"a":' + '[' * depth + ']' * depth + '}')
