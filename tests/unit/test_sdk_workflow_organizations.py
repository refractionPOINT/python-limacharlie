"""Controller-side targeting, policy, dispatch planning and receipts."""

import json
from unittest.mock import MagicMock

import pytest

from limacharlie.errors import ApiError, ValidationError
from limacharlie.sdk.workflow_organizations import (
    WorkflowOrganizations, lint_source, organization_status, retry_subset,
)
from limacharlie.sdk.workflow_studio import samples_from_detections
from limacharlie.sdk.workflows import Workflows, WorkflowsError, build_policy, check_library_record, source_sha256

CTRL = "11111111-2222-3333-4444-555555555555"
T1 = "aaaaaaaa-0000-4000-8000-000000000001"
T2 = "aaaaaaaa-0000-4000-8000-000000000002"
T3 = "aaaaaaaa-0000-4000-8000-000000000003"
K1, K2 = "hive://secret/one", "hive://secret/two"
ONE, TWO = {"oid": T1, "api_key": K1}, {"oid": T2, "api_key": K2}
GET = {"id": "read", "use": "sensor.get", "with": {"sid": "abc"}}
APPROVE = {"id": "ok", "use": "approval"}


def source(*steps, **top):
    return json.dumps({"schema": 1, "inputs": {"targets": "array"}, "steps": steps, **top})


def assert_issue(text, code, path, message=None):
    issues = lint_source(text, controller_oid=CTRL)
    assert issues and (issues[0]["code"], issues[0]["path"]) == (code, path), issues
    if message:
        assert message in issues[0]["message"], issues
    return issues


CHILD = source(GET, inputs={})
BATCH = {"id": "batch", "use": "for_each_org", "workflow": "hunt", "sha256": source_sha256(CHILD),
         "targets": [ONE, TWO], "max_organizations": 2, "oids": "$input.targets"}
SOURCE = source(APPROVE, BATCH)


def raw(data, enabled=True):
    return {"data": data, "usr_mtd": {"enabled": enabled}, "sys_mtd": {"etag": "e1"}}


def usage(name=""):
    return {"workflow": name, "started": 2, "credited": 0, "units": 2, "manual": 2, "dr": 0,
            "schedule": 0, "webhook": 0, "limit": -1, "version": "0"}


class Controller:
    """Reject any call outside the precise controller read set."""

    oid = CTRL

    def __init__(self, text=SOURCE, child=CHILD):
        self.client = MagicMock()
        self.client.request.side_effect = self.request
        self.policy = {"sha256": source_sha256(text), "organization_keys": [K1, K2]}
        self.reusable = {"sha256": source_sha256(child), "allow_subflow": True}
        self.records = {
            f"hive/workflow/{CTRL}/fanout/data": raw({"source": text}),
            f"hive/workflow_policy/{CTRL}/fanout/data": raw(self.policy),
            f"hive/workflow/{CTRL}/hunt/data": raw({"source": "draft", "revisions": [child]}),
            f"hive/workflow_policy/{CTRL}/hunt/data": raw(self.reusable),
        }
        self.usage = {"month": "2026-11", "resets_at": "2026-12-01T00:00:00Z",
                      "organization": usage(), "workflows": [usage("fanout")]}

    def request(self, verb, path, **kwargs):
        if verb == "POST":
            assert path == f"workflows/{CTRL}/usage"
            assert json.loads(kwargs["raw_body"]) == {"workflow": "fanout"}
            return self.usage
        assert verb == "GET" and path in self.records
        if self.records[path] is None:
            raise ApiError("private error", status_code=403)
        return self.records[path]

    def plan(self, **inputs):
        return WorkflowOrganizations(self).plan("fanout", inputs=inputs)


def test_pin_preserves_every_grant_and_etag():
    org = Controller()
    org.client.request.side_effect = None
    wf = Workflows(org)
    policy = build_policy("b" * 64, organization_keys=[K2, K1], allow_manual=True, identity="hive://secret/local",
                          extensions=["ext-cases/create_case"], max_active=4)
    wf.set_policy("fanout", policy, etag="known")
    params = org.client.request.call_args.kwargs["params"]
    assert json.loads(params["data"]) == policy and params["etag"] == "known"
    org.client.request.return_value = raw(policy)
    wf.pin_policy("fanout", "a" * 64)
    params = org.client.request.call_args.kwargs["params"]
    assert json.loads(params["data"]) == dict(policy, sha256="a" * 64) and params["etag"] == "e1"
    assert "organization_keys" not in build_policy("b" * 64)
    assert build_policy("b" * 64, organization_keys=[])["organization_keys"] == []


@pytest.mark.parametrize("ref", [None, "raw-value", "hive://secret/", K1 + "/", K1 + "\\a", K1 + "\x00",
                                 K1 + " ", K1 + "$input.id", K1 + "{}", "hive://secret/" + "é" * 129, {}, []])
def test_bad_key_never_echoed(ref):
    with pytest.raises(ValidationError) as exc:
        build_policy("a" * 64, organization_keys=[ref])
    issues = assert_issue(source(dict(GET, organization=dict(ONE, api_key=ref))),
                          "invalid_step", "steps[0]", "literal controller Secret")
    assert "raw-value" not in str(exc.value) + str(issues)


def test_grants_bounds_and_retired_policy():
    keys = [f"{K1}-{i}" for i in range(2000)]
    assert build_policy("b" * 64, organization_keys=keys)["organization_keys"] == keys
    org = Controller()
    for grant in ({"fleets": {}}, {"organization_keys": None}, {"organization_keys": K1},
                  {"organization_keys": keys + [K2]}, {"organization_keys": [K1, K1]}):
        with pytest.raises(ValidationError):
            Workflows(org).set_policy("fanout", dict(grant, sha256="a" * 64))
    org.client.request.assert_not_called()


@pytest.mark.parametrize("pair, reason", [
    (None, "exactly oid and api_key"), ([], "exactly oid and api_key"), ({}, "exactly oid and api_key"),
    ({"oid": T1}, "exactly oid and api_key"), (dict(ONE, role="read"), "exactly oid and api_key"),
    (dict(ONE, oid=CTRL), "controller itself"), (dict(ONE, oid=T1.upper()), "lowercase nonzero"),
    (dict(ONE, oid="$later.id"), "existing input"), (dict(ONE, oid="$input.none"), "existing input"),
    (dict(ONE, oid="00000000-0000-0000-0000-000000000000"), "lowercase nonzero"),
])
def test_pair_is_closed_and_nonlocal(pair, reason):
    assert_issue(source(dict(GET, organization=pair)), "invalid_step", "steps[0]", reason)


@pytest.mark.parametrize("change, reason", [
    ({"mode": "remote"}, "use organization"), ({"organization": ONE}, "explicit targets"),
    ({"targets": []}, "1 to 2000 targets"), ({"targets": None}, "1 to 2000 targets"),
    ({"targets": [ONE, dict(TWO, oid=T1)]}, "distinct organization IDs"),
    ({"targets": [dict(ONE, oid="$input.targets")]}, "lowercase nonzero"),
    ({"targets": [dict(ONE, oid=CTRL)]}, "controller itself"),
    ({"targets": [dict(ONE, api_key="raw")]}, "literal controller Secret"),
    ({"max_organizations": True}, "max_organizations must"), ({"max_organizations": 2001}, "max_organizations must"),
    ({"max_organizations": None}, "max_organizations must"), ({"stop_after_failures": 0}, "stop_after_failures must"),
    ({"concurrency": 33}, "concurrency must"), ({"concurrency": None}, "concurrency must"),
    ({"with": []}, "with must"), ({"sha256": []}, "pin a literal"), ({"workflow": []}, "pin a literal"),
    ({"oids": []}, "nonempty list"), ({"oids": None}, "nonempty list"), ({"oids": [T3]}, "must be declared"),
    ({"oids": [T1, T1]}, "only once"), ({"oids": [T1, T2], "max_organizations": 1}, "within max_organizations"),
])
def test_invalid_batch(change, reason):
    assert_issue(source(APPROVE, dict(BATCH, **change)), "invalid_step", "steps[1]", reason)


def test_limits_and_ordering():
    batch = BATCH.copy()
    del batch["oids"]
    assert not lint_source(source(APPROVE, batch))
    assert_issue(source(APPROVE, dict(batch, max_organizations=1)), "invalid_step", "steps[1]", "within max_organizations")
    assert_issue(source(APPROVE, batch, dict(batch, id="other")), "invalid_step", "steps", "at most one")
    assert_issue(source(GET, APPROVE, batch), "invalid_step", "steps[0]", "may precede batch")
    assert_issue(source(APPROVE, batch, dict(GET, organization=ONE)), "invalid_step", "steps[2]", "outside a batch")
    assert_issue(source(dict(APPROVE, when={}), batch), "approval_required", "steps[1]")
    assert_issue(source(APPROVE, dict(batch, when={})), "approval_required", "steps[1]")
    assert_issue(source(batch), "approval_required", "steps[0]")
    assert_issue(source(APPROVE, batch) + " " * 131072, "invalid_source", "source", "limit is 131072")
    for step in (GET, dict(GET, organization=ONE)):
        steps = [dict(step, id=f"s{i}") for i in range(65)]
        assert_issue(source(*steps), "invalid_source", "steps", "1 to 64 steps")


def test_strict_decoded_paths_and_retired_syntax():
    step = dict(GET, organization=ONE)
    assert not lint_source(source(step).replace("hive", r"h\u0069ve"))
    assert_issue(source(step).replace('"oid":', r'"oid":"bad","o\u0069d":'), "invalid_source", "source", "duplicate")
    # Use an action with arbitrary arguments so the sensor sid check cannot mask an error.
    action = dict(step, use="lc", action="case.count")
    for data in ({"api_key": K1}, {"steps.0.organization.api_key": K1}, {K1: 1},
                 {"nested": [{"target": K1}]}, {"apiKey": "raw"}, {"authorization": "Bearer raw"},
                 {"route": "bad"}, {"REGION": "other"}, {"x": "https://user:pass@example.org"}):
        assert_issue(source(dict(action, **{"with": data})).replace("hive", r"h\u0069ve"),
                     "invalid_step", "steps[0]", "route overrides or credentials")
    assert_issue(source(step, organization_keys=[K1]), "invalid_field", "source")
    assert_issue(source(GET, policy={"organization_keys": []}), "invalid_field", "policy.organization_keys")
    assert_issue(source({"id": "x", "use": "remote_workflow"}), "invalid_step", "steps[0]")
    for use in ("subflow", "http.get", "approval"):
        assert_issue(source(dict(step, use=use)), "invalid_step", "steps[0]", "top-level LC")
    nested = {"id": "p", "use": "parallel", "branches": [{"use": "foreach", "do": step}]}
    assert_issue(source(nested), "invalid_step", "steps[0]", "only top-level")


def test_read_and_protected_write():
    verify = dict(GET, use="sensor.verify", organization=ONE)
    assert not lint_source(source(verify))
    isolate = dict(verify, id="isolate", use="sensor.isolate")
    approval = dict(APPROVE, **{"with": GET["with"]})
    assert not lint_source(source(approval, isolate, verify))
    for changed in (dict(verify, organization=dict(ONE, api_key=K2)), dict(verify, **{"with": {"sid": "other"}})):
        assert_issue(source(approval, isolate, changed), "approval_required", "steps[1]", "verify isolation")
    for use, action in (("extension", "ext-cases/create_case"), ("lc", "sensor.tag.add")):
        write = dict(GET, use=use, action=action, organization=ONE)
        assert_issue(source(write), "approval_required", "steps[0]")
        assert not lint_source(source(APPROVE, write))
        assert_issue(source(APPROVE, dict(write, when={})), "approval_required", "steps[1]")


@pytest.mark.parametrize("use", ["lc", "extension"])
@pytest.mark.parametrize("fields", [{}, {"action": []}, {"action": " "}, {"action": "$input.name"},
                                     {"action": "Entity.Search"}, {"action": "double..dot"}])
def test_bad_action_in_direct_and_reusable(use, fields):
    action = dict(GET, use=use, **fields)
    report = Controller(source(dict(action, organization=ONE))).plan()
    assert not report["ok"] and report["issues"][0]["path"].endswith(".action")
    child = source(action, inputs={})
    report = Controller(source(APPROVE, dict(BATCH, sha256=source_sha256(child))), child).plan(targets=[T1])
    assert not report["ok"] and report["steps"][0]["child"]["state"] == "refused"


def test_controller_only_plan_preserves_exact_order_and_checks_every_grant():
    org = Controller()
    report = org.plan(targets=[T2, T1])
    assert report["ok"], report
    assert report["max_units"] == 2 and report["target_api_key_access"] == "unverified"
    step = report["steps"][0]
    assert step["targets"] == [TWO, ONE] and step["concurrency"] == 4 and step["stop_after_failures"] == 1
    assert step["sha256"] == BATCH["sha256"] and step["child"]["actions"] == ["sensor.get"]
    assert org.client.request.call_count == 5
    org.policy["organization_keys"] = [K1]
    report = org.plan(targets=[T1])
    assert report["policy"]["missing_organization_keys"] == [K2] and not report["ok"]


def test_nested_input_and_multiple_keys_same_destination():
    step = dict(GET, organization=dict(ONE, oid="$input.targets.0.oid"))
    org = Controller(source(step, dict(GET, id="again", organization=dict(ONE, api_key=K2))))
    report = org.plan(targets=[{"oid": T1}])
    assert report["ok"] and report["max_units"] == 1
    assert [s["targets"] for s in report["steps"]] == [[ONE], [dict(ONE, api_key=K2)]]
    assert not org.plan(targets=[{"oid": CTRL}])["ok"]
    assert not org.plan(targets=[])["ok"]


@pytest.mark.parametrize("value", [None, {}, [], [T1, T1], [T1, T2], [T3], [CTRL], ["raw-key"], [{}]])
def test_invalid_selection_is_never_truncated_or_substituted(value):
    report = Controller(source(APPROVE, dict(BATCH, max_organizations=1))).plan(targets=value)
    assert not report["ok"] and report["max_units"] is None and report["steps"][0]["targets"] is None
    assert "raw-key" not in str(report)


def test_unresolved_step_and_budget_refusal():
    step = dict(GET, organization=dict(ONE, oid="$prep.oid"))
    org = Controller(source({"id": "prep", "use": "transform"}, step))
    report = org.plan()
    assert not report["ok"] and report["steps"][0]["targets"] is None
    for scope in ("organization", "workflows"):
        org = Controller()
        row = org.usage[scope] if scope == "organization" else org.usage[scope][0]
        row["limit"] = 3
        report = org.plan(targets=[T1, T2])
        assert not report["ok"] and report["issues"][0]["code"] == "over_budget"
        assert org.plan(targets=[T1])["ok"]


def test_unavailable_policy_inactive_child_and_stale_pin():
    org = Controller()
    org.reusable["allow_subflow"] = False
    assert not org.plan(targets=[T1])["ok"]
    org.reusable["allow_subflow"] = True
    org.policy["sha256"] = "a" * 64
    assert not org.plan(targets=[T1])["ok"]
    org.records[f"hive/workflow_policy/{CTRL}/fanout/data"] = None
    report = org.plan(targets=[T1])
    assert not report["ok"] and "private error" not in str(report)


def run_doc():
    return {"run_id": "parent", "sha256": source_sha256(SOURCE), "workflow": "fanout", "state": "failed",
            "organization_runs": [{"step": "batch", "oid": T1, "state": "blocked", "reason": "run_budget_exceeded"},
                                  {"step": "batch", "oid": T2, "state": "unknown", "run_id": "child"}]}


def test_scope_receipts_and_parent():
    scope = {"step": "batch", "targets": [TWO, ONE]}
    parent = {"step": "batch", "oid": T2, "workflow": "fanout", "run_id": "parent"}
    assert organization_status({"organization_scope": scope})["scope"] == scope
    assert organization_status({"organization_parent": parent})["organization_parent"] == parent
    status = organization_status(run_doc())
    assert status["counts"] == {"blocked": 1, "unknown": 1} and status["targets"][1]["run_id"] == "child"
    for bad in ({"organization_scope": {"oids": [T1]}}, {"organization_scope": dict(scope, targets=[ONE, ONE])},
                {"organization_parent": dict(parent, api_key="raw")}, {"organization_runs": [dict(ONE, state="failed")]}):
        with pytest.raises(WorkflowsError):
            organization_status(bad)


def test_retry_binds_revision_and_never_retries_unknown():
    run = run_doc()
    out = retry_subset(run, SOURCE)
    assert (out["run_id"], out["workflow"], out["sha256"]) == ("parent", "fanout", source_sha256(SOURCE))
    for field in ("run_id", "workflow", "sha256"):
        with pytest.raises(ValidationError):
            retry_subset({k: v for k, v in run.items() if k != field}, SOURCE)
    assert out["inputs"] == {"targets": [T1]} and out["retry"] == [T1] and out["reconcile"] == [T2]
    for state in ("completed", "denied", "running", "unknown"):
        run["organization_runs"][0]["state"] = state
        assert retry_subset(run, SOURCE)["inputs"] is None
    for bad in (dict(run, state="running"), dict(run, sha256="a" * 64)):
        with pytest.raises(ValidationError):
            retry_subset(bad, SOURCE)
    run["organization_runs"][0].update(oid=T2, state="failed")
    with pytest.raises(WorkflowsError):
        retry_subset(run, SOURCE)
    run["organization_runs"][0].update(oid=T3)
    with pytest.raises(ValidationError):
        retry_subset(run, SOURCE)


def test_exact_source_and_retained_revisions_use_the_same_credential_rules():
    org = Controller()
    org.client.request.side_effect = None
    wf = Workflows(org)
    text = source(dict(GET, organization=ONE)) + "\r\n"
    wf.save_workflow("hunt", text)
    assert json.loads(org.client.request.call_args.kwargs["params"]["data"]) == {"source": text}
    bad = source(dict(GET, **{"with": {"nested": [K1]}})).replace("hive", r"h\u0069ve")
    org.client.request.reset_mock()
    with pytest.raises(ValidationError):
        wf.save_workflow("hunt", bad)
    org.client.request.assert_not_called()
    org.client.request.return_value = raw({"source": text, "revisions": [bad]})
    with pytest.raises(ValidationError, match="revisions"):
        wf.save_workflow("hunt", SOURCE, etag="e1")
    assert [c.args[0] for c in org.client.request.call_args_list] == ["GET"]


def test_secret_paths_do_not_extend_to_inputs_mocks_or_library_content():
    org = Controller()
    wf = Workflows(org)
    for value in ({"organization": ONE}, {"a": [K1]}, {"api_key": "raw"}, {"organization": dict(ONE, api_key="raw")},
                  {K1: "field"}, {"nested": (K1,)}):
        with pytest.raises(ValidationError, match="Secret references"):
            wf.start_run("hunt", "once", inputs=value)
        with pytest.raises(ValidationError):
            wf.simulate(SOURCE, inputs=value)
        with pytest.raises(ValidationError):
            wf.simulate(SOURCE, mocks={"batch": value})
        with pytest.raises(ValidationError):
            check_library_record("sample", {"kind": "template",
                                            "content": json.dumps(value).replace("hive", r"h\u0069ve")})
    org.client.request.assert_not_called()


def test_extension_grant_and_recursion():
    step = dict(GET, organization=ONE, use="extension", action="ext-cases/create_case")
    org = Controller(source(APPROVE, step))
    assert not org.plan()["ok"]
    org.policy["extensions"] = ["ext-cases/create_case"]
    assert org.plan()["ok"]
    for child in (SOURCE, source(dict(GET, organization=ONE)), source(dict(GET, use="subflow"))):
        parent = source(APPROVE, dict(BATCH, sha256=source_sha256(child)))
        assert not Controller(parent, child).plan(targets=[T1])["ok"]


def test_literal_batch_cannot_offer_a_whole_run_as_a_retry():
    text = source(APPROVE, dict(BATCH, oids=[T1, T2]))
    out = retry_subset(dict(run_doc(), sha256=source_sha256(text)), text)
    assert out["retry"] == [T1] and out["inputs"] is None and "Do not rerun" in out["note"]


def test_email_execution_requires_matching_approved_preview():
    args = {"action": "quarantine", "msg_uuids": ["msg"]}
    preview = {"id": "preview", "use": "lc", "action": "email.bulk.preview", "organization": ONE, "with": args}
    execute = dict(preview, id="execute", action="email.bulk.execute",
                   **{"with": dict(args, confirm="$preview.confirm")})
    assert not lint_source(source(preview, APPROVE, execute))
    assert_issue(source(preview, APPROVE, dict(execute, organization=TWO)), "approval_required", "steps[2]")


EVIDENCE = {
    "subject": "Your password: expired today",
    "url": "https://example.com/reset?token=abcdef123",
    "repo": "ssh://git@example.com/x.git",
    "message": "Bearer sample-text",
}


def test_save_local_draft_preserves_approved_evidence_and_nested_local_steps():
    org = Controller()
    org.client.request.side_effect = None
    wf = Workflows(org)
    approved = json.dumps({"schema": 1, "steps": [{"id": "a", "use": "transform", "with": EVIDENCE}]}) + "\r\n"
    draft = source({"id": "p", "use": "parallel", "branches": [
        {"use": "foreach", "concurrency": 2, "targets": ["host"], "do": GET}]},
        {"id": "parse", "use": "transform", "role": "analyst", "mode": "text",
         "with": {"event": {"organization": "example", **EVIDENCE}}})
    current = '{"schema":1,"steps":[{"id":"a","use":"transform"}]}'
    assert not lint_source(approved) and not lint_source(draft)
    wf.save_workflow("hunt", approved)
    assert json.loads(org.client.request.call_args.kwargs["params"]["data"]) == {"source": approved}
    org.client.request.return_value = raw({"source": current, "revisions": [approved]})
    result = wf.save_workflow("hunt", draft, etag="e1", approved_sha256=source_sha256(approved))
    assert result["dropped"] == [] and result["revisions"] == [source_sha256(current), source_sha256(approved)]
    assert json.loads(org.client.request.call_args.kwargs["params"]["data"]) == {
        "source": draft, "revisions": [current, approved]}


def test_local_event_survives_start_preview_simulation_impact_and_library():
    org = Controller()
    request = org.client.request
    request.side_effect = None
    wf = Workflows(org)
    declared = {key: "string" for key in EVIDENCE}
    text = source(GET, inputs=declared)
    digest = source_sha256(text)
    mocks = {"read": {"event": EVIDENCE}}
    request.return_value = {"run_id": "run", "state": "completed", "sha256": digest}
    wf.start_run("hunt", "once", inputs=EVIDENCE)
    assert json.loads(request.call_args.kwargs["raw_body"])["inputs"] == EVIDENCE
    wf.simulate(text, inputs=EVIDENCE, mocks=mocks)
    assert json.loads(request.call_args.kwargs["raw_body"]) == {"source": text, "inputs": EVIDENCE, "mocks": mocks}
    request.return_value = {"workflow": "hunt", "step": "read", "fields": {}, "sha256": digest}
    wf.preview_read("hunt", digest, "read", EVIDENCE)
    assert json.loads(request.call_args.kwargs["raw_body"])["inputs"] == EVIDENCE
    samples = samples_from_detections([{"event": EVIDENCE}], {k: f"event/{k}" for k in declared}, declared)
    assert samples["samples"] == {"0": EVIDENCE} and not samples["skipped"]
    request.return_value = {"sha256": digest, "results": [{"id": "0"}]}
    wf.impact(text, samples["samples"], mocks=mocks)
    assert json.loads(request.call_args.kwargs["raw_body"]) == {"source": text, "samples": {"0": EVIDENCE}, "mocks": mocks}
    case = {"name": "phishing", "inputs": EVIDENCE, "mocks": mocks, "expect": {"state": "completed"}}
    for kind, content in (("tests", {"version": 1, "cases": [case]}), ("template", EVIDENCE)):
        record = {"kind": kind, "workflow": "hunt", "content": json.dumps(content)}
        assert check_library_record("hunt", record) == record


def test_targeted_sources_still_reject_credential_patterns_in_drafts_history_and_plans():
    org = Controller()
    request = org.client.request
    request.side_effect = None
    wf = Workflows(org)
    step = {"id": "read", "use": "lc", "action": "case.count", "organization": ONE, "with": EVIDENCE}
    bad = source(step).replace("organization", r"organi\u007aation")
    assert_issue(bad, "invalid_step", "steps[0]", "credentials")
    with pytest.raises(ValidationError, match="credentials"):
        wf.save_workflow("hunt", bad)
    request.assert_not_called()
    request.return_value = raw({"source": CHILD, "revisions": [bad]})
    with pytest.raises(ValidationError, match=r"revisions\[1\].*credentials"):
        wf.save_workflow("hunt", SOURCE, etag="e1")
    assert [c.args[0] for c in request.call_args_list] == ["GET"]
    result = Controller().plan(targets=[T1], event=EVIDENCE)
    assert not result["ok"] and "credentials" in result["issues"][0]["message"]


def test_local_evidence_in_reusable_is_checked_when_planning_a_batch():
    child = source({"id": "a", "use": "transform", "with": EVIDENCE})
    assert not lint_source(child)
    parent = source(APPROVE, dict(BATCH, sha256=source_sha256(child)))
    report = Controller(parent, child).plan(targets=[T1])
    assert [(issue["code"], issue["path"]) for issue in report["issues"]] == [
        ("invalid_child", "steps[1].workflow")]
