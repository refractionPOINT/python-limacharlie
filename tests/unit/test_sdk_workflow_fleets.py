"""Multi-organization Workflows: fleet and delegation records, policy fleets, lint, plan, status and retry."""

import hashlib
import io
import json
from email.message import Message
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import unquote

import pytest

from limacharlie.client import Client
from limacharlie.errors import ApiError, AuthenticationError, LimaCharlieError, ValidationError
from limacharlie.sdk import workflow_fleets as fl
from limacharlie.sdk.workflows import Workflows, WorkflowsError, build_policy

CTRL = "11111111-2222-3333-4444-555555555555"
T1 = "aaaaaaaa-0000-4000-8000-000000000001"
T2 = "aaaaaaaa-0000-4000-8000-000000000002"
T3 = "aaaaaaaa-0000-4000-8000-000000000003"
SHA = "b" * 64
CHILD_SHA = "c" * 64
ETAG = "e1"


class FakeHive:
    """An org whose client answers hive record calls from a dict, and records writes."""

    def __init__(self, oid, records=None, denied=(), groups=None):
        self.oid = oid
        self.records = records or {}  # (hive, name) -> raw record
        self.denied = set(denied)  # hives that answer 403
        self.writes = []
        self.groups = groups or {}
        self.client = MagicMock()
        self.client.request.side_effect = self._request

    def get_group(self, gid):
        return self.groups[gid]

    def _request(self, verb, path, **kwargs):
        parts = [unquote(p) for p in path.split("/")]
        assert parts[0] == "hive", path
        hive = parts[1]
        if hive in self.denied:
            raise ApiError("denied", status_code=400,
                           response_body={"error": "lc_error_code:UNAUTHORIZED - missing permission"})
        if verb == "GET" and len(parts) == 3:
            return {n: r for (h, n), r in self.records.items() if h == hive}
        name = parts[3]
        if verb == "GET":
            if (hive, name) not in self.records:
                raise ApiError("missing", status_code=400,
                               response_body={"error": "lc_error_code:RECORD_NOT_FOUND - no record"})
            return self.records[(hive, name)]
        self.writes.append((verb, hive, name, parts[4] if len(parts) > 4 else None, kwargs.get("params")))
        return {}


def _raw(data, enabled=True, etag=ETAG, **usr):
    return {"data": data, "usr_mtd": {"enabled": enabled, **usr}, "sys_mtd": {"etag": etag}}


# ---------------------------------------------------------------------------
# Record checks
# ---------------------------------------------------------------------------

class TestRecords:
    def test_fleet_record(self):
        assert fl.check_fleet_record({"oids": [T1, T2]}, CTRL) == {"oids": [T1, T2]}

    @pytest.mark.parametrize("data, match", [
        ({}, "needs oids"),
        ({"oids": []}, "1 to 2000"),
        ({"oids": [T1, T1]}, "twice"),
        ({"oids": [CTRL]}, "controller"),
        ({"oids": [T1.upper()]}, "canonical lowercase"),
        ({"oids": ["00000000-0000-0000-0000-000000000000"]}, "nonzero"),
        ({"oids": ["*"]}, "canonical"),
        ({"oids": [T1], "extra": 1}, "unknown field"),
        ({"OIDS": [T1]}, "unknown field"),
        ({"oids": T1}, "must be a list"),
    ])
    def test_fleet_refusals(self, data, match):
        with pytest.raises(ValidationError, match=match):
            fl.check_fleet_record(data, CTRL)

    def test_fleet_size_limit(self):
        oids = ["aaaaaaaa-0000-4000-8000-%012x" % (i + 1) for i in range(2001)]
        with pytest.raises(ValidationError, match="1 to 2000"):
            fl.check_fleet_record({"oids": oids})
        assert len(fl.check_fleet_record({"oids": oids[:2000]})["oids"]) == 2000

    def test_strict_json(self):
        assert fl.load_strict_json('{"oids": ["%s"]}' % T1) == {"oids": [T1]}
        for text, match in [('{"oids": [], "oids": []}', "duplicate"), ('{"oids": null}', "null"),
                            ('{"oids": [null]}', "null"), ('{"a": NaN}', "NaN"), ("[]", "object"),
                            ('{"a": {"b": null}}', "null")]:
            with pytest.raises(ValidationError, match=match):
                fl.load_strict_json(text)

    def test_delegation_record(self):
        data = {
            "source_oid": CTRL, "workflows": ["hunt"], "identity": "hive://secret/target-key",
            "actions": ["lc.entity.search", "sensor.get", "extension:ext-cases/create_case"],
            "remote_workflows": {"investigate": SHA},
        }
        assert fl.check_delegation_record(data, T1) == data
        only_remote = {"source_oid": CTRL, "workflows": ["hunt"], "remote_workflows": {"investigate": SHA}}
        assert fl.check_delegation_record(only_remote, T1) == only_remote

    @pytest.mark.parametrize("change, match", [
        ({"source_oid": T1}, "another organization"),
        ({"workflows": []}, "1 to 64"),
        ({"workflows": ["Hunt"]}, "slug"),
        ({"identity": None}, "identity"),
        ({"identity": "hive://secret/a/b"}, "local secret"),
        ({"actions": ["lc.*"]}, "exact names"),
        ({"actions": ["sensor.task"]}, "exact names"),
        ({"actions": ["extension:ext-cases"]}, "exact names"),
        ({"actions": ["lc." + "a" * 97]}, "exact names"),
        ({"actions": ["sensor.get", "sensor.get"]}, "twice"),
        ({"remote_workflows": {"x": "B" * 64}}, "lowercase hex"),
        ({"remote_workflows": {}}, "1 to 64"),
        ({"secret": "x"}, "unknown field"),
    ])
    def test_delegation_refusals(self, change, match):
        data = {"source_oid": CTRL, "workflows": ["hunt"], "identity": "hive://secret/k", "actions": ["sensor.get"]}
        data.update(change)
        data = {k: v for k, v in data.items() if v is not None}
        with pytest.raises(ValidationError, match=match):
            fl.check_delegation_record(data, T1)

    def test_delegation_needs_a_grant_and_identity_only_with_actions(self):
        with pytest.raises(ValidationError, match="actions, remote_workflows or both"):
            fl.check_delegation_record({"source_oid": CTRL, "workflows": ["hunt"]})
        with pytest.raises(ValidationError, match="only for a delegation with actions"):
            fl.check_delegation_record({"source_oid": CTRL, "workflows": ["hunt"], "identity": "hive://secret/k",
                                        "remote_workflows": {"a": SHA}})

    def test_lc_action_with_dots(self):
        assert fl.check_action_name("lc.sensor.tag.add") == "lc.sensor.tag.add"


class TestPolicyFleets:
    def test_build_policy_fleets(self):
        data = build_policy(SHA, fleets={"customers": ["investigate", "respond"], "a": ["x"]})
        assert data["fleets"] == {"a": ["x"], "customers": ["investigate", "respond"]}
        assert "fleets" not in build_policy(SHA)

    @pytest.mark.parametrize("fleets, match", [
        ({}, "1 to 32"),
        ({"c": []}, "1 to 32"),
        ({"c": ["r", "r"]}, "twice"),
        ({"C": ["r"]}, "slug"),
        ({"c": ["*"]}, "slug"),
        ({f"f{i}": ["r"] for i in range(33)}, "1 to 32"),
    ])
    def test_refusals(self, fleets, match):
        with pytest.raises(ValidationError, match=match):
            build_policy(SHA, fleets=fleets)

    def test_set_policy_accepts_and_pin_keeps_fleets(self):
        org = FakeHive(CTRL, {("workflow_policy", "hunt"): _raw({"sha256": SHA, "fleets": {"c": ["r"]}})})
        wf = Workflows(org)
        wf.set_policy("hunt", {"sha256": SHA, "fleets": {"c": ["r"]}})
        assert json.loads(org.writes[-1][4]["data"])["fleets"] == {"c": ["r"]}
        wf.pin_policy("hunt", "a" * 64)
        assert json.loads(org.writes[-1][4]["data"]) == {"sha256": "a" * 64, "fleets": {"c": ["r"]}}


# ---------------------------------------------------------------------------
# Hive operations
# ---------------------------------------------------------------------------

class TestFleetRecords:
    def test_set_fleet_creates_only_and_refuses_itself(self):
        org = FakeHive(CTRL)
        out = fl.WorkflowFleets(org).set_fleet("customers", {"oids": [T1]})
        assert out["created"] is True
        verb, hive, name, target, params = org.writes[0]
        assert (verb, hive, name, target) == ("POST", "workflow_fleet", "customers", "data")
        assert params["etag"].startswith("create-only")
        with pytest.raises(ValidationError, match="controller"):
            fl.WorkflowFleets(org).set_fleet("customers", {"oids": [CTRL]})

    def test_read_denied_names_the_permission(self):
        org = FakeHive(CTRL, denied={"workflow_fleet"})
        with pytest.raises(WorkflowsError) as exc:
            fl.WorkflowFleets(org).list_fleets()
        assert "workflow_policy.get" in exc.value.suggestion

    def test_set_delegation_checks_against_target(self):
        org = FakeHive(T1)
        with pytest.raises(ValidationError, match="another organization"):
            fl.WorkflowFleets(org).set_delegation("investigate", {"source_oid": T1, "workflows": ["hunt"],
                                                                  "remote_workflows": {"a": SHA}})
        fl.WorkflowFleets(org).set_delegation("investigate", {"source_oid": CTRL, "workflows": ["hunt"],
                                                              "remote_workflows": {"a": SHA}}, etag="e9")
        assert org.writes[0][4]["etag"] == "e9"

    def test_disable_keeps_metadata_and_is_fenced(self):
        org = FakeHive(T1, {("workflow_delegation", "investigate"):
                            _raw({}, enabled=True, expiry=123, tags=["x"])})
        out = fl.WorkflowFleets(org).set_enabled("workflow_delegation", "investigate", False)
        assert out["enabled"] is False
        verb, hive, name, target, params = org.writes[0]
        assert target == "mtd" and params["etag"] == ETAG
        assert json.loads(params["usr_mtd"]) == {"enabled": False, "expiry": 123, "tags": ["x"]}
        with pytest.raises(WorkflowsError, match="changed since"):
            fl.WorkflowFleets(org).set_enabled("workflow_delegation", "investigate", True, etag="old")
        with pytest.raises(ValidationError):
            fl.WorkflowFleets(org).set_enabled("workflow", "investigate", True)

    def test_disable_is_sent_once(self):
        org = FakeHive(T1, {("workflow_delegation", "r"): _raw({})})
        fl.WorkflowFleets(org).set_enabled("workflow_delegation", "r", False)
        get_call, write_call = org.client.request.call_args_list
        assert write_call.kwargs["retry_gateway_timeout"] is False
        assert write_call.kwargs["retry_quota_errors"] is False


class TestGroupImport:
    def _org(self, existing=None):
        group = {"group": {"group_id": "g1", "name": "MSSP", "owners": [], "members": [], "perms": [],
                           "orgs": [{"org_id": T2, "org_name": "b"}, {"org_id": T1, "org_name": "a"},
                                    {"org_id": CTRL, "org_name": "controller"}]}}
        records = {("workflow_fleet", "customers"): _raw({"oids": existing})} if existing else {}
        return FakeHive(CTRL, records, groups={"g1": group})

    def test_snapshot_excludes_controller_and_sorts(self):
        assert fl.WorkflowFleets(self._org()).group_snapshot("g1") == [T1, T2]

    def test_create(self):
        org = self._org()
        out = fl.WorkflowFleets(org).import_group("customers", "g1")
        assert out["added"] == [T1, T2] and out["removed"] == [] and out["created"] is True
        assert json.loads(org.writes[0][4]["data"]) == {"oids": [T1, T2]}

    def test_replace_needs_current_etag_and_shows_change(self):
        org = self._org(existing=[T1, T3])
        out = fl.WorkflowFleets(org).import_group("customers", "g1", etag=ETAG, dry_run=True)
        assert (out["added"], out["removed"], out["written"]) == ([T2], [T3], False)
        assert org.writes == []
        with pytest.raises(WorkflowsError, match="changed since"):
            fl.WorkflowFleets(org).import_group("customers", "g1", etag="stale")

    def test_existing_fleet_is_not_overwritten_without_etag(self):
        org = self._org(existing=[T1])
        with pytest.raises(WorkflowsError, match="give its etag") as err:
            fl.WorkflowFleets(org).import_group("customers", "g1")
        assert err.value.status_code == 409 and ETAG in str(err.value)
        assert org.writes == []

    def test_dry_run_without_etag_shows_the_real_change(self):
        # The documented flow: preview first, then write with --etag. The preview must
        # show the organizations the write would drop.
        org = self._org(existing=[T1, T3])
        out = fl.WorkflowFleets(org).import_group("customers", "g1", dry_run=True)
        assert (out["added"], out["removed"], out["exists"]) == ([T2], [T3], True)
        assert out["etag"] == ETAG and "give its etag" in out["refused"]
        assert org.writes == []

    def test_dry_run_of_a_new_fleet(self):
        out = fl.WorkflowFleets(self._org()).import_group("customers", "g1", dry_run=True)
        assert (out["added"], out["removed"], out["exists"]) == ([T1, T2], [], False)
        assert "refused" not in out and "etag" not in out

    def test_etag_for_a_missing_fleet_is_refused(self):
        org = self._org()
        with pytest.raises(WorkflowsError, match="does not exist"):
            fl.WorkflowFleets(org).import_group("customers", "g1", etag=ETAG)
        assert org.writes == []

    def test_unreadable_fleet_shows_no_guessed_change(self):
        org = self._org(existing=[T1])
        org.denied.add("workflow_fleet")
        out = fl.WorkflowFleets(org).import_group("customers", "g1", dry_run=True)
        assert out["added"] is None and out["removed"] is None and out["exists"] is None
        assert out["current"]["state"] == "unknown"
        with pytest.raises(WorkflowsError, match="cannot read"):
            fl.WorkflowFleets(org).import_group("customers", "g1", etag=ETAG)

    def test_empty_group(self):
        org = FakeHive(CTRL, groups={"g": {"group": {"orgs": [{"org_id": CTRL, "org_name": "c"}]}}})
        with pytest.raises(ValidationError, match="no organization other"):
            fl.WorkflowFleets(org).group_snapshot("g")


# ---------------------------------------------------------------------------
# Source lint
# ---------------------------------------------------------------------------

def _src(steps, **top):
    return json.dumps({"schema": 1, "inputs": {"customer": "string", "targets": "array"}, "steps": steps, **top})


APPROVE = {"id": "ok", "use": "approval", "with": {"message": "go"}}
ORG = {"fleet": "customers", "role": "investigate", "oid": "$input.customer"}
FOR_EACH = {"id": "scan", "use": "for_each_org", "organization": {"fleet": "customers", "role": "investigate"},
            "workflow": "hunt", "sha256": CHILD_SHA, "with": {"indicator": "$input.value"},
            "max_organizations": 500, "concurrency": 8, "stop_after_failures": 10}


class TestLint:
    def test_single_org_source_has_no_issue(self):
        assert fl.lint_source(_src([{"id": "a", "use": "transform", "with": {"v": None}}])) == []

    def test_targeted_read_and_approved_write(self):
        steps = [{"id": "g", "use": "sensor.get", "organization": ORG, "with": {}},
                 APPROVE, {"id": "iso", "use": "sensor.isolate", "organization": ORG, "with": {}},
                 {"id": "check", "use": "sensor.verify", "organization": ORG, "with": {}}]
        assert fl.lint_source(_src(steps)) == []

    def test_verify_follows_isolation_in_the_same_organization(self):
        isolate = {"id": "isolate", "use": "sensor.isolate", "organization": ORG}
        verify = {"id": "verify", "use": "sensor.verify", "organization": ORG}
        assert fl.lint_source(_src([APPROVE, isolate, verify])) == []
        assert fl.lint_source(_src([verify])) == []
        verify["organization"] = dict(ORG, oid=T2)
        issues = fl.lint_source(_src([APPROVE, isolate, verify]))
        assert any(i["path"] == "steps[2].organization" and "isolated organization" in i["message"] for i in issues)
        issues = fl.lint_source(_src([APPROVE, isolate, dict(APPROVE, id="again"), verify]))
        assert any(i["path"] == "steps[1]" and "immediately" in i["message"] for i in issues)

    def test_write_without_approval_or_with_conditional_approval(self):
        cond = dict(APPROVE, when={"ref": "$input.x", "equals": True})
        for steps in ([{"id": "x", "use": "extension", "action": "ext-cases/create_case", "organization": ORG}],
                      [cond, {"id": "x", "use": "sensor.isolate", "organization": ORG}]):
            codes = [i["code"] for i in fl.lint_source(_src(steps))]
            assert "approval_required" in codes

    @pytest.mark.parametrize("org, path", [
        ({"fleet": "$input.f", "role": "r", "oid": T1}, "fleet"),
        ({"fleet": "f", "role": "$input.r", "oid": T1}, "role"),
        ({"fleet": "f", "role": "r", "oid": "not-a-uuid"}, "oid"),
        ({"fleet": "f", "role": "r"}, "oid"),
    ])
    def test_literal_fleet_and_role(self, org, path):
        issues = fl.lint_source(_src([{"id": "g", "use": "lc", "action": "x", "organization": org}]))
        assert any(i["path"].endswith(path) for i in issues), issues

    def test_unsupported_step_and_nested_children(self):
        steps = [{"id": "h", "use": "http.get", "organization": ORG},
                 {"id": "fe", "use": "foreach", "items": "$input.x", "do": {"id": "d", "use": "lc", "organization": ORG}},
                 {"id": "p", "use": "parallel", "branches": [{"id": "b", "use": "sensor.get", "organization": ORG}]},
                 {"id": "s", "use": "subflow", "workflow": "x", "sha256": SHA, "organization": ORG}]
        paths = {i["path"] for i in fl.lint_source(_src(steps))}
        assert {"steps[0].organization", "steps[1].do", "steps[2].branches[0]", "steps[3]"} <= paths

    def test_deeply_nested_children(self):
        remote = {"id": "r", "use": "remote_workflow", "organization": ORG, "workflow": "w", "sha256": SHA}
        steps = [
            {"id": "fe", "use": "foreach", "items": "$input.x", "do": {
                "id": "p", "use": "parallel", "branches": [
                    {"id": "b0", "use": "transform"},
                    {"id": "b1", "use": "sensor.get", "organization": ORG}]}},
            {"id": "p2", "use": "parallel", "branches": [
                {"id": "x", "use": "transform"},
                {"id": "fe2", "use": "foreach", "do": {"id": "fe3", "use": "foreach", "do": remote}}]},
            {"id": "fe4", "use": "foreach", "do": {"id": "s", "use": "subflow", "organization": ORG}},
        ]
        paths = {i["path"] for i in fl.lint_source(_src(steps)) if i["code"] == "invalid_step"}
        assert paths == {"steps[0].do.branches[1]", "steps[1].branches[1].do.do", "steps[2].do"}

    def test_malformed_nesting_is_not_a_crash(self):
        steps = [{"id": "p", "use": "parallel", "branches": {"a": ORG}},
                 {"id": "f", "use": "foreach", "do": [ORG]},
                 {"id": "q", "use": "parallel", "branches": ["x", None, [ORG]]}]
        assert fl.lint_source(_src(steps)) == []

    def test_untargeted_nested_children_have_no_issue(self):
        steps = [{"id": "fe", "use": "foreach", "do": {"id": "p", "use": "parallel", "branches": [
            {"id": "a", "use": "sensor.get"}, {"id": "b", "use": "lc", "action": "x"}]}}]
        assert fl.lint_source(_src(steps)) == []

    def test_top_level_fleets_forbidden(self):
        assert fl.lint_source(_src([], fleets={"c": ["r"]}))[0]["path"] == "fleets"

    def test_remote_workflow(self):
        step = {"id": "investigate", "use": "remote_workflow", "organization": ORG, "workflow": "hunt",
                "sha256": SHA, "with": {"indicator": "$input.value"}}
        assert fl.lint_source(_src([APPROVE, step])) == []
        assert [i["code"] for i in fl.lint_source(_src([step]))] == ["approval_required"]
        bad = dict(step, sha256="$input.sha", extra=1)
        assert len(fl.lint_source(_src([APPROVE, bad]))) == 2

    def test_for_each_org(self):
        pre = {"id": "t", "use": "transform", "with": {}}
        after = {"id": "n", "use": "http.post", "connection": "slack"}
        assert fl.lint_source(_src([pre, APPROVE, FOR_EACH, after])) == []
        assert fl.lint_source(_src([APPROVE, dict(FOR_EACH, oids="$input.targets", mode="remote")])) == []

    @pytest.mark.parametrize("change, code_path", [
        ({"max_organizations": None}, "max_organizations"),
        ({"max_organizations": 2001}, "max_organizations"),
        ({"concurrency": 33}, "concurrency"),
        ({"stop_after_failures": 0}, "stop_after_failures"),
        ({"mode": "fanout"}, "mode"),
        ({"oids": [T1, T1]}, "oids"),
        ({"oids": [T1, T2], "max_organizations": 1}, "oids"),
        ({"organization": {"fleet": "c", "role": "r", "oid": T1}}, "organization"),
    ])
    def test_for_each_org_refusals(self, change, code_path):
        step = {k: v for k, v in dict(FOR_EACH, **change).items() if v is not None}
        issues = fl.lint_source(_src([APPROVE, step]))
        assert any(code_path in i["path"] or code_path in i["message"] for i in issues), issues

    def test_coordinator_rules(self):
        get = {"id": "g", "use": "sensor.get", "organization": ORG}
        issues = fl.lint_source(_src([get, APPROVE, FOR_EACH, FOR_EACH]))
        msgs = " ".join(i["message"] for i in issues)
        assert "at most one for_each_org" in msgs
        assert "no other organization-targeted step" in msgs
        assert "only transform, map and filter" in msgs
        assert "approval_required" in [i["code"] for i in fl.lint_source(_src([FOR_EACH]))]

    def test_required_and_delegated_actions(self):
        child = _src([{"id": "a", "use": "lc", "action": "entity.search"},
                      {"id": "b", "use": "foreach", "do": {"id": "c", "use": "extension", "action": "ext-cases/create_case"}},
                      {"id": "d", "use": "sensor.isolate"}, {"id": "e", "use": "transform"}])
        assert fl.delegated_actions(child) == ["extension:ext-cases/create_case", "lc.entity.search", "sensor.isolate"]

    def test_delegated_actions_at_depth(self):
        child = _src([{"id": "p", "use": "parallel", "branches": [
            {"id": "f", "use": "foreach", "do": {"id": "g", "use": "sensor.get"}},
            {"id": "q", "use": "transform"}]}])
        assert fl.delegated_actions(child) == ["sensor.get"]


# ---------------------------------------------------------------------------
# Run metadata and retry
# ---------------------------------------------------------------------------

RUN = {
    "run_id": "r1", "workflow": "fanout", "sha256": SHA, "state": "completed",
    "organization_runs": [
        {"step": "scan", "oid": T1, "state": "completed", "run_id": "c1"},
        {"step": "scan", "oid": T2, "state": "failed", "reason": "timeout"},
        {"step": "scan", "oid": T3, "state": "unknown", "run_id": "c3"},
        {"step": "scan", "oid": "aaaaaaaa-0000-4000-8000-000000000004", "state": "skipped"},
        {"step": "scan", "oid": "aaaaaaaa-0000-4000-8000-000000000005", "state": "denied"},
        {"step": "scan", "oid": "aaaaaaaa-0000-4000-8000-000000000006", "state": "blocked"},
    ],
}


class TestRuntime:
    def test_status(self):
        st = fl.organization_status(dict(RUN, organization_scope={"step": "scan", "fleet": "c", "role": "r",
                                                                  "oids": [T1]}))
        assert st["counts"] == {"blocked": 1, "completed": 1, "denied": 1, "failed": 1, "skipped": 1, "unknown": 1}
        assert st["scope"]["oids"] == [T1] and st["delegated_from"] is None

    def test_status_of_a_single_org_run(self):
        st = fl.organization_status({"run_id": "r", "state": "completed"})
        assert st["targets"] == [] and st["scope"] is None

    def test_status_shape_errors(self):
        for bad in ({"organization_runs": {}}, {"organization_runs": [{"oid": T1}]},
                    {"organization_scope": {"step": "s"}}, {"delegated_from": "x"}):
            with pytest.raises(WorkflowsError):
                fl.organization_status(bad)

    def test_retry_never_includes_unknown(self):
        source = _src([APPROVE, dict(FOR_EACH, oids="$input.targets")])
        out = fl.retry_subset(RUN, source)
        assert out["retry"] == [T2, "aaaaaaaa-0000-4000-8000-000000000004", "aaaaaaaa-0000-4000-8000-000000000006"]
        assert out["reconcile"] == [T3]
        assert out["denied"] == ["aaaaaaaa-0000-4000-8000-000000000005"]
        assert out["inputs"] == {"targets": out["retry"]}

    def test_retry_without_an_input_selector_says_so(self):
        out = fl.retry_subset(RUN, _src([APPROVE, FOR_EACH]))
        assert out["inputs"] is None and "cannot be limited" in out["note"]

    def test_retry_refuses_active_runs(self):
        with pytest.raises(ValidationError, match="wait until it finishes"):
            fl.retry_subset(dict(RUN, state="running"))
        with pytest.raises(ValidationError, match="no organization_runs"):
            fl.retry_subset({"state": "completed", "run_id": "r"})


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

class TestPlan:
    SOURCE = _src([APPROVE, dict(FOR_EACH, oids="$input.targets")])
    CHILD = _src([{"id": "a", "use": "lc", "action": "entity.search"}])

    def _controller(self, fleet=(T1, T2), fleets=None, denied=()):
        digest = hashlib.sha256(self.SOURCE.encode()).hexdigest()
        records = {
            ("workflow_fleet", "customers"): _raw({"oids": list(fleet)}),
            ("workflow_policy", "fanout"): _raw({"sha256": digest,
                                                 "fleets": fleets or {"customers": ["investigate"]}}),
            ("workflow", "hunt"): _raw({"source": self.CHILD}),
            ("workflow_policy", "hunt"): _raw({"allow_subflow": True,
                                                "sha256": hashlib.sha256(self.CHILD.encode()).hexdigest()}),
        }
        return FakeHive(CTRL, records, denied=denied)

    def _usage(self, limit=10, units=8):
        row = {"workflow": "fanout", "limit": limit, "units": units}
        return {"month": "2026-12", "workflows": [row], "organization": {"limit": -1, "units": 0}}

    def _plan(self, org, inputs, access=None, usage=None):
        f = fl.WorkflowFleets(org)
        child_sha = hashlib.sha256(self.CHILD.encode()).hexdigest()
        source = self.SOURCE.replace(CHILD_SHA, child_sha)
        org.records[("workflow_policy", "fanout")]["data"]["sha256"] = hashlib.sha256(source.encode()).hexdigest()
        with patch.object(Workflows, "get_run_usage", return_value=usage or self._usage()):
            return f.plan("fanout", source=source, inputs=inputs, target_access=access), child_sha

    def test_exact_targets_limits_and_budget(self):
        plan, child_sha = self._plan(self._controller(), {"targets": [T1, T2]})
        step = plan["steps"][0]
        assert step["oids"] == [T1, T2] and step["role"] == "investigate" and step["sha256"] == child_sha
        assert (step["concurrency"], step["stop_after_failures"], step["mode"]) == (8, 10, "delegated")
        assert plan["max_units"] == 2
        assert plan["budget"]["workflow"] == {"limit": 10, "units": 8, "remaining": 2, "fits": True}
        assert plan["policy"]["approved"] is True
        assert plan["ok"] is True and plan["unknown_targets"] == 2

    def test_over_budget_is_shown(self):
        plan, _ = self._plan(self._controller(), {"targets": [T1, T2]}, usage=self._usage(limit=9))
        assert plan["budget"]["workflow"]["fits"] is False
        assert [i["code"] for i in plan["issues"]] == ["over_budget"]
        assert plan["ok"] is False

    def test_organization_cap_also_blocks(self):
        usage = self._usage()
        usage["organization"] = {"limit": 5, "units": 5}
        plan, _ = self._plan(self._controller(), {"targets": [T1]}, usage=usage)
        assert plan["budget"]["organization"]["fits"] is False
        assert any(i["code"] == "over_budget" and "organization" in i["message"] for i in plan["issues"])
        assert plan["ok"] is False

    def test_malformed_usage_is_unknown_not_a_crash(self):
        usage = {"month": "2026-12", "workflows": ["x"], "organization": {"limit": 5, "units": "lots"}}
        plan, _ = self._plan(self._controller(), {"targets": [T1]}, usage=usage)
        assert plan["budget"]["organization"]["state"] == "unknown"

    @pytest.mark.parametrize("targets", [
        [[T1]], [{"oid": T1}], {"oid": T1}, [T1, [T2, [T3]]], "x", 7, [None], [True],
    ])
    def test_malformed_input_selection(self, targets):
        plan, _ = self._plan(self._controller(), {"targets": targets})
        assert any(i["code"] == "invalid_target" for i in plan["issues"])
        assert plan["ok"] is False and plan["steps"][0]["oids"] is None

    def test_no_silent_intersection(self):
        plan, _ = self._plan(self._controller(fleet=(T1,)), {"targets": [T1, T2]})
        assert any(i["code"] == "not_in_fleet" and T2 in i["message"] for i in plan["issues"])
        assert plan["ok"] is False

    def test_role_not_granted_by_policy(self):
        plan, _ = self._plan(self._controller(fleets={"customers": ["respond"]}), {"targets": [T1]})
        assert any(i["code"] == "not_granted" for i in plan["issues"])

    def test_prior_step_reference(self):
        source = _src([{"id": "prepare", "use": "transform", "with": {"ids": [T1]}},
                       APPROVE, dict(FOR_EACH, oids="$prepare.ids")])
        assert fl.lint_source(source) == []

    def test_missing_input(self):
        plan, _ = self._plan(self._controller(), {})
        assert any(i["code"] == "missing_input" for i in plan["issues"])

    def test_unreadable_fleet_and_budget_are_unknown(self):
        org = self._controller(denied={"workflow_fleet"})
        f = fl.WorkflowFleets(org)
        with patch.object(Workflows, "get_run_usage", side_effect=WorkflowsError("no", status_code=403)):
            plan = f.plan("fanout", source=self.SOURCE, inputs={"targets": [T1]})
        assert plan["steps"][0]["fleet_state"] == "unknown"
        assert plan["budget"]["state"] == "unknown"

    def test_whole_fleet_unreadable_leaves_units_unknown(self):
        source = _src([APPROVE, FOR_EACH])
        org = self._controller(denied={"workflow_fleet"})
        plan = fl.WorkflowFleets(org).plan("fanout", source=source)
        assert plan["max_units"] is None and plan["budget"]["state"] == "unknown"

    def test_child_must_be_enabled_and_approved(self):
        org = self._controller()
        org.records[("workflow_policy", "hunt")]["data"]["paused"] = True
        plan, _ = self._plan(org, {"targets": [T1]}, access=lambda _: None)
        assert plan["steps"][0]["child"]["state"] == "refused"

    def test_target_grants(self):
        good = {"source_oid": CTRL, "workflows": ["fanout"], "identity": "hive://secret/k",
                "actions": ["lc.entity.search"]}
        targets = {
            T1: FakeHive(T1, {("workflow_delegation", "investigate"): _raw(good)}),
            T2: FakeHive(T2, {("workflow_delegation", "investigate"): _raw(dict(good, actions=["sensor.get"]))}),
        }

        def access(oid):
            return fl.WorkflowFleets(targets[oid]) if oid in targets else None

        org = self._controller(fleet=(T1, T2, T3))
        plan, _ = self._plan(org, {"targets": [T1, T2, T3]}, access=access)
        grants = {t["oid"]: t["grant"] for t in plan["steps"][0]["targets"]}
        assert grants[T1] == {"state": "eligible"}
        assert grants[T2]["state"] == "refused" and "lc.entity.search" in grants[T2]["reason"]
        assert grants[T3]["state"] == "unknown"
        assert plan["ok"] is False and plan["refused_targets"] == 1 and plan["unknown_targets"] == 1

    def test_missing_or_denied_grant(self):
        targets = {T1: FakeHive(T1), T2: FakeHive(T2, denied={"workflow_delegation"})}
        plan, _ = self._plan(self._controller(), {"targets": [T1, T2]},
                             access=lambda oid: fl.WorkflowFleets(targets[oid]))
        grants = {t["oid"]: t["grant"]["state"] for t in plan["steps"][0]["targets"]}
        assert grants == {T1: "refused", T2: "unknown"}

    def _good_grant(self):
        return {"source_oid": CTRL, "workflows": ["fanout"], "identity": "hive://secret/k",
                "actions": ["lc.entity.search"]}

    @pytest.mark.parametrize("failure", [
        ApiError("upstream private-detail", status_code=500, response_body={"error": "private-detail"}),
        AuthenticationError("token private-detail", code=None),
        AuthenticationError("token private-detail", code=500),
        OSError("private-detail"),
        TimeoutError("private-detail"),
    ])
    def test_one_failing_target_is_unknown_and_others_are_evaluated(self, failure):
        bad = FakeHive(T2)
        bad.client.request.side_effect = failure
        targets = {T1: FakeHive(T1, {("workflow_delegation", "investigate"): _raw(self._good_grant())}),
                   T2: bad, T3: FakeHive(T3)}
        plan, _ = self._plan(self._controller(fleet=(T1, T2, T3)), {"targets": [T1, T2, T3]},
                             access=lambda oid: fl.WorkflowFleets(targets[oid]))
        grants = {t["oid"]: t["grant"] for t in plan["steps"][0]["targets"]}
        assert grants[T1] == {"state": "eligible"}
        assert grants[T2] == {"state": "unknown", "reason": "cannot inspect: the organization could not be read"}
        assert grants[T3]["state"] == "refused"
        assert "private-detail" not in json.dumps(plan)

    def test_access_failure_is_unknown_without_its_text(self):
        def access(oid):
            if oid == T1:
                raise AuthenticationError("private-detail")
            return None
        plan, _ = self._plan(self._controller(), {"targets": [T1, T2]}, access=access)
        grants = {t["oid"]: t["grant"] for t in plan["steps"][0]["targets"]}
        assert grants[T1]["reason"] == "cannot inspect: the organization could not be read"
        assert grants[T2]["reason"] == "cannot inspect: no access to this organization"
        assert "private-detail" not in json.dumps(plan)

    @pytest.mark.parametrize("record", [
        {"data": "x", "usr_mtd": {"enabled": True}, "sys_mtd": {"etag": ETAG}},
        _raw({"source_oid": CTRL, "workflows": "fanout", "actions": {"lc.entity.search": 1}}),
        _raw({"source_oid": CTRL, "workflows": ["fanout"], "actions": "lc.entity.search"}),
    ])
    def test_malformed_target_grant_is_never_eligible(self, record):
        target = FakeHive(T1, {("workflow_delegation", "investigate"): record})
        plan, _ = self._plan(self._controller(), {"targets": [T1]},
                             access=lambda oid: fl.WorkflowFleets(target))
        grant = plan["steps"][0]["targets"][0]["grant"]
        assert grant["state"] in ("refused", "unknown")
        assert plan["ok"] is (grant["state"] == "unknown")

    def test_malformed_organization_blocks_are_reported_not_crashed(self):
        # Each is a lint issue; plan reports it and skips lookups that assume a slug.
        bad = [
            dict(FOR_EACH, organization={"fleet": ["customers"], "role": "investigate"}, oids=[T1]),
            dict(FOR_EACH, organization={"fleet": "customers"}, oids=[T1]),
            {k: v for k, v in dict(FOR_EACH, oids=[T1]).items() if k != "sha256"},
            dict(FOR_EACH, organization={"fleet": {"a": 1}, "role": ["r"]}, oids=[T1], workflow=["hunt"]),
        ]
        for step in bad:
            source = _src([APPROVE, step])
            org = self._controller()
            org.records[("workflow_policy", "fanout")]["data"]["sha256"] = hashlib.sha256(source.encode()).hexdigest()
            calls = []

            def access(oid):
                calls.append(oid)
                return fl.WorkflowFleets(FakeHive(oid))
            with patch.object(Workflows, "get_run_usage", return_value=self._usage()):
                plan = fl.WorkflowFleets(org).plan("fanout", source=source, target_access=access)
            assert plan["ok"] is False and plan["issues"], step
            assert all(t["grant"]["state"] == "unknown" for t in plan["steps"][0]["targets"]), step
            assert "_pinned" not in plan["steps"][0] and "_valid_org" not in plan["steps"][0]
            assert calls == [], step

    @pytest.mark.parametrize("use", ["lc", "extension"])
    @pytest.mark.parametrize("fields", [{}, {"action": []}, {"action": ""}, {"action": "$input.action"}])
    def test_invalid_action_never_inspects_a_target(self, use, fields):
        step = {"id": "read", "use": use, "organization": ORG, **fields}
        calls = []
        with patch.object(Workflows, "get_run_usage", return_value=self._usage()):
            plan = fl.WorkflowFleets(self._controller()).plan(
                "fanout", source=_src([APPROVE, step]), inputs={"customer": T1}, target_access=calls.append)
        assert not plan["ok"]
        assert any(i["path"].endswith(".action") and i["code"] == "invalid_step" for i in plan["issues"])
        assert plan["steps"][0]["targets"][0]["grant"]["state"] == "unknown"
        assert calls == []

    def test_malformed_direct_and_remote_steps(self):
        steps = [APPROVE, {"id": "g", "use": "sensor.get", "organization": {"fleet": ["x"], "role": "r", "oid": T1}},
                 APPROVE, {"id": "r", "use": "remote_workflow", "organization": ORG, "workflow": "w"}]
        source = _src(steps)
        with patch.object(Workflows, "get_run_usage", return_value=self._usage()):
            plan = fl.WorkflowFleets(self._controller()).plan(
                "fanout", source=source, inputs={"customer": T1},
                target_access=lambda oid: fl.WorkflowFleets(FakeHive(oid)))
        assert plan["ok"] is False
        for entry in plan["steps"]:
            assert entry["targets"][0]["grant"]["reason"] == fl._TARGET_INVALID_STEP

    @pytest.mark.parametrize("use,action", [("lc", "$input.a"), ("lc", "Entity.Search"), ("extension", "bad")])
    def test_nested_invalid_child_action_does_not_disappear(self, use, action):
        self.CHILD = _src([{"use": "branch", "branches": [{"use": use, "action": action}]}])
        with pytest.raises(fl.ValidationError, match="invalid delegated action"):
            fl.delegated_actions(self.CHILD)
        target = FakeHive(T1, {("workflow_delegation", "investigate"): _raw(
            {"source_oid": CTRL, "workflows": ["fanout"], "identity": "hive://secret/k", "actions": ["sensor.get"]})})
        plan, _ = self._plan(self._controller(), {"targets": [T1]}, lambda oid: fl.WorkflowFleets(target))
        assert not plan["ok"]
        assert plan["steps"][0]["child"]["state"] == "refused"
        assert plan["steps"][0]["targets"][0]["grant"]["state"] == "refused"

    def test_child_with_string_prompt_or_bad_source(self):
        for child in (_src([{"id": "a", "use": "approval", "prompt": "go"}]), "not json", json.dumps({"steps": {}})):
            org = self._controller()
            org.records[("workflow", "hunt")]["data"]["source"] = child
            org.records[("workflow_policy", "hunt")]["data"]["sha256"] = hashlib.sha256(child.encode()).hexdigest()
            source = self.SOURCE.replace(CHILD_SHA, hashlib.sha256(child.encode()).hexdigest())
            org.records[("workflow_policy", "fanout")]["data"]["sha256"] = hashlib.sha256(source.encode()).hexdigest()
            with patch.object(Workflows, "get_run_usage", return_value=self._usage()):
                plan = fl.WorkflowFleets(org).plan("fanout", source=source, inputs={"targets": [T1]},
                                                   target_access=lambda oid: None)
            assert plan["steps"][0]["child"]["state"] in ("checked", "unknown"), child

    def test_remote_workflow_grant(self):
        source = _src([APPROVE, {"id": "inv", "use": "remote_workflow", "organization": ORG,
                                 "workflow": "investigate", "sha256": SHA}])
        target = FakeHive(T1, {
            ("workflow_delegation", "investigate"): _raw({"source_oid": CTRL, "workflows": ["fanout"],
                                                          "remote_workflows": {"investigate": SHA}}),
            ("workflow_policy", "investigate"): _raw({"sha256": SHA}),
        })
        org = self._controller()
        org.records[("workflow_policy", "fanout")]["data"]["sha256"] = hashlib.sha256(source.encode()).hexdigest()
        with patch.object(Workflows, "get_run_usage", return_value=self._usage()):
            plan = fl.WorkflowFleets(org).plan("fanout", source=source, inputs={"customer": T1},
                                               target_access=lambda oid: fl.WorkflowFleets(target))
        grant = plan["steps"][0]["targets"][0]["grant"]
        assert grant["state"] == "refused" and "allow_subflow" in grant["reason"]
        assert plan["max_units"] == 1


# ---------------------------------------------------------------------------
# Debug output
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["hive/workflow_fleet/oid/customers", "hive/workflow_delegation/oid/investigate"])
def test_full_debug_omits_fleet_and_delegation_payloads(path):
    lines = []
    client = Client(oid=CTRL, jwt="test-jwt", print_debug_fn=lines.append)
    client._debug_full_response = True
    with patch("limacharlie.client.urlopen") as send:
        send.return_value.getheaders.return_value = []
        send.return_value.read.return_value = b'{"data":{"identity":"hive://secret/private-key"}}'
        client.request("POST", path, raw_body=b'{"source_oid":"private-source"}')
    assert "[redacted]" in "\n".join(lines)
    assert "private-" not in "\n".join(lines)


@pytest.mark.parametrize("path", ["hive/workflow_fleet/oid/customers", "hive/workflow_delegation/oid/investigate"])
def test_full_debug_omits_fleet_and_delegation_error_bodies(path):
    lines = []
    client = Client(oid=CTRL, jwt="test-jwt", print_debug_fn=lines.append)
    client._debug_full_response = True
    error = HTTPError("https://api", 400, "bad", Message(), io.BytesIO(b'{"error":"private-identity"}'))
    with patch("limacharlie.client.urlopen", side_effect=error), pytest.raises(LimaCharlieError):
        client.request("GET", path)
    assert "[redacted]" in "\n".join(lines)
    assert "private-" not in "\n".join(lines)
