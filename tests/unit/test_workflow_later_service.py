"""Answers of a service that is newer than this SDK. Offline only."""

import json
from copy import deepcopy
from urllib.parse import parse_qs

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.sdk.workflows import WorkflowsError, rollback_policy_document
from limacharlie.workflow.contract import canonical, loads, project, validate
from tests.unit.test_sdk_workflows import (  # noqa: F401
    DONE, FUTURE, ID, OID, QUEUED, TARGET, _release, sdk, send,
)
from tests.unit.test_workflow_contract import _least
from tests.unit.test_workflow_wave2 import invoke


@pytest.fixture
def cli_sdk(sdk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)


def _later(value, *paths):
    """The value with one more field in it, and in each of the objects at paths"""
    out = deepcopy(value)
    for path in ((), *paths):
        part = out
        for key in path:
            part = part[key]
        part["new_field"] = {"error_code": None}
    return out


def test_unknown_field_of_an_answer_reaches_the_caller(sdk, send):
    page = {
        "items": [
            {"revocation_id": ID, "selector": "workflow", "value": "triage", "generation": "3",
             "actor": "user:u", "reason": "r", "changed_ms": 1},
        ]
    }
    later = _later(page, ("items", 0))
    send.return_value = 200, canonical(later)
    assert sdk.list_revocations() == later
    # The rest of the answer is still checked.
    page["items"][0]["selector"] = "not a code"
    send.return_value = 200, canonical(_later(page, ("items", 0)))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.list_revocations()


def test_replay_says_how_each_side_ended_the_step(cli_sdk, send):
    at = {"step_id": "decide", "path": [], "attempt": 1}
    replay = {
        "replay_id": ID, "state": "different", "revision": "2", "created_ms": 1, "expires_at_ms": FUTURE,
        "comparison": {
            "state": "different", "added": [], "changed": [], "removed": [], "first_divergence": at,
            "divergence": {
                "recorded": {"state": "completed", "output": {"decision": "raise"}},
                "candidate": {"state": "completed", "output": {"decision": "keep"}, "output_omitted": "not_selected"},
            },
            "missing": [{"at": {**at, "step_id": "write_log"}, "kind": "step", "field": "write_log", "reason": "after_divergence"},
                        {"kind": "run", "reason": "a_later_reason"}],
        },
    }
    send.return_value = 200, canonical(replay)
    assert json.loads(invoke("replays", "get", "--replay-id", ID).stdout) == replay


@pytest.mark.parametrize("args, request_fields", [
    (["run", "list", "--from-ms", "5", "--until-ms", "9"], {"from_ms": 5, "until_ms": 9}),
    (["health", "list", "--recent-runs", "3"], {"recent_runs": 3}),
])
def test_new_filters_are_sent(cli_sdk, send, args, request_fields):
    send.return_value = 200, canonical({"items": []})
    assert invoke(*args).exit_code == 0
    assert request_fields.items() <= loads(send.call_args.args[2]).items()


def test_io_of_another_step_of_the_job(cli_sdk, send):
    reply = {
        "run_id": ID, "job_id": ID, "step_id": "enrich", "path": [{"scope": "each_host", "key": "h1"}],
        "available": True, "input": {"host": "h1"}, "input_truncated": False, "output_truncated": False,
    }
    send.return_value = 200, canonical(reply)
    result = invoke("run", "io", "--run-id", ID, "--job-id", ID, "--step-id", "enrich")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == reply
    assert loads(send.call_args.args[2])["step_id"] == "enrich"
    # A gap says why in lowercase, as the contract has it.
    replay = {"replay_id": ID, "state": "incomplete", "revision": "2", "created_ms": 1, "expires_at_ms": FUTURE,
              "comparison": {"state": "incomplete", "added": [], "changed": [], "removed": [],
                             "missing": [{"kind": "run", "reason": "NOT_A_GAP_REASON"}]}}
    send.return_value = 200, canonical(replay)
    assert invoke("replays", "get", "--replay-id", ID).exit_code == 1


def test_health_says_until_when_an_old_release_runs(cli_sdk, send):
    health = {**HEALTH, "rebuild_required": True, "rebuild_by_ms": FUTURE}
    send.return_value = 200, canonical(health)
    result = invoke("health", "get", "triage")
    assert result.exit_code == 0 and json.loads(result.stdout) == health
    send.return_value = 200, canonical({**health, "rebuild_by_ms": "soon"})
    assert invoke("health", "get", "triage").exit_code != 0


HEALTH = {
    "workflow": "triage", "active": "0", "waiting": "0", "pending_keys": "0", "queued_events": "0", "lag_ms": 0,
    "starts_last_hour": "0", "events_last_hour": "0", "failures_last_hour": "0", "refusals_last_hour": {}, "thresholds": {},
    "state": "ok", "alerts": [],
}


def test_unknown_field_shows_in_json_output(cli_sdk, send):
    side = {"state": "completed", "branch": "then", "new_field": [1]}
    replay = {
        "replay_id": ID, "state": "different", "revision": "2", "created_ms": 1, "expires_at_ms": FUTURE,
        "comparison": {"state": "different", "added": [], "changed": [], "removed": [],
                       "divergence": {"recorded": side}, "new_field": {"decision": "raise"}},
    }
    send.return_value = 200, canonical(replay)
    result = invoke("replays", "get", "--replay-id", ID)
    assert json.loads(result.stdout) == replay


LATER_FAILURE = {"ok": False, "blockers": ["x"], "reason": "wait_timeout"}


def test_unknown_field_never_decides_the_exit_status(cli_sdk, send):
    # Fields with a name that means a failure in other documents.
    for args, reply, code in (
        (["replays", "get", "--replay-id", ID], {"replay_id": ID, "state": "evaluating", "revision": "2"}, 0),
        (["replays", "get", "--replay-id", ID], {"replay_id": ID, "state": "failed", "revision": "2"}, 4),
        (["replays", "list"], {"items": []}, 0),
        (["records", "list", "--table", "t"], {"table": "t", "items": []}, 0),
        (["fleet", "status"], {"items": [], "asked": 1, "not_allowed": [], "not_allowed_count": 0}, 0),
        (["builds", "get", "--build-id", ID, "--wait", "1"], DONE, 0),
        (["builds", "get", "--build-id", ID, "--wait", "1"], {**QUEUED, "state": "failed"}, 4),
        (["builds", "get", "--build-id", ID], QUEUED, 0),
    ):
        send.return_value = 200, canonical({**reply, **LATER_FAILURE})
        result = invoke(*args)
        assert result.exit_code == code, (args, reply, result.output)
        assert "The time is up" not in result.output
        assert json.loads(result.stdout)["blockers"] == ["x"]


def test_unknown_field_that_differs_between_usage_pages(sdk, send):
    totals = {k: "1" for k in ("run_count", "provider_calls", "cpu_ms", "memory_mib_ms", "storage_bytes",
                               "egress_bytes", "ai_tokens", "cost_micros")}
    rows = [{"source_oid": oid, "run_count": "1", "event_count": "1"} for oid in (OID, TARGET)]
    pages = [
        {**totals, "sources": rows[:1], "cursor": "c1", "page_ms": 1},
        {**totals, "sources": rows[1:], "page_ms": 2},
    ]
    send.side_effect = [(200, canonical(page)) for page in pages]
    assert sdk.usage_by_source("2026-12") == {**totals, "sources": rows, "page_ms": 2}


def test_expired_rows_go_from_a_later_answer_too(sdk, send):
    row = {"replay_id": ID, "run_id": ID, "workflow": "triage", "state": "matched", "created_ms": 1}
    page = _later({"items": [{**row, "expires_at_ms": 2}, {**row, "expires_at_ms": FUTURE}]}, ("items", 1))
    send.return_value = 200, canonical(page)
    assert sdk.list_replays() == {**page, "items": page["items"][1:]}


def test_unknown_reason_does_not_refuse_an_answer(sdk, send):
    status = {"workflow": "triage", "state": "blocked", "reason": "A_LATER_REASON"}
    send.return_value = 200, canonical(status)
    assert sdk.get_activation_status(workflow="triage") == status
    for bad in ("not a code", "", 7):
        send.return_value = 200, canonical({**status, "reason": bad})
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.get_activation_status(workflow="triage")


def test_later_value_of_a_list_is_shown_as_text(cli_sdk, sdk, send):
    status = {"workflow": "triage", "state": "a_later_state"}
    send.return_value = 200, canonical(status)
    assert sdk.get_activation_status(workflow="triage") == status
    replay = {"replay_id": ID, "state": "a_later_state", "revision": "2"}
    for body in (replay, {**replay, "comparison": {"state": "a_later_state", "added": [], "changed": [], "removed": []}}):
        send.return_value = 200, canonical(body)
        assert sdk.get_replay(replay_id=ID) == body
    health = {
        "workflow": "triage", "active": "0", "waiting": "0", "pending_keys": "0", "queued_events": "0", "lag_ms": 0,
        "starts_last_hour": "0", "events_last_hour": "0", "failures_last_hour": "0",
        "refusals_last_hour": {"a_later_limit": "2"}, "thresholds": {}, "state": "alerting", "alerts": ["a_later_alert"],
    }
    send.return_value = 200, canonical(health)
    result = invoke("health", "get", "triage")
    assert result.exit_code == 0 and json.loads(result.stdout) == health


STALE = {"workflow": "triage", "state": "blocked", "reason": "STALE_REFERENCES",
         "stale_reference": {"kind": "a_later_record", "name": "notes"}}


@pytest.mark.parametrize(("args", "reply"), [
    (["status", "get", "triage"], STALE),
    (["status", "list"], {"items": [STALE]}),
    (["fleet", "status"], {"items": [{**STALE, "oid": OID}], "asked": 1, "not_allowed": [], "not_allowed_count": 0}),
])
@pytest.mark.parametrize("form", ["json", "table", "yaml", "jsonl"])
def test_later_kind_of_a_stale_reference(cli_sdk, send, args, reply, form):
    """Deep in an item of a list, and in every form of the output"""
    send.return_value = 200, canonical(reply)
    result = CliRunner().invoke(cli, ["--output", form, "--wide", "workflow", *args])
    assert result.exit_code == 0, result.output
    assert "triage" in result.stdout and "blocked" in result.stdout
    if form == "json":
        assert json.loads(result.stdout) == reply
    if form != "table" or args[1] == "get":
        assert "a_later_record" in result.stdout


HEALTH_EVENT = {"routing": {"oid": OID, "event_type": "workflow_a_later_event", "event_time": 1}}
EXPECT = {"state": "completed", "assertions": [{"kind": "a_later_kind", "equals": 1}]}


@pytest.mark.parametrize(("model", "value"), [("HealthEvent", HEALTH_EVENT), ("Expect", EXPECT)])
def test_later_value_in_what_the_service_writes(model, value):
    """Read, it stays as it is. In a file that a person writes, it is a mistake"""
    if model == "HealthEvent":
        value = {**value, "event": _least({"$ref": "#/$defs/HealthEventBody"})}
    assert project(model, value) == (value, [])
    with pytest.raises(ValueError):
        validate(model, value)


def test_later_error_code_keeps_what_the_service_says(cli_sdk, sdk, send):
    """The status gives the code: callers decide by it. All else stays, also whether and when to ask again"""
    error = {"error_code": "a_later_code", "retryable": True, "reason_code": "A_LATER_REASON", "field": "limit",
             "message": "The limit is 5.", "retry_after_ms": 2000}
    send.return_value = 409, canonical(error)
    with pytest.raises(WorkflowsError) as failure:
        sdk.list_revocations()
    e = failure.value
    assert (e.error_code, e.reason_code, e.field, e.message, e.retryable, e.retry_after_ms) == (
        "conflict", "A_LATER_REASON", "limit", "The limit is 5.", True, 2000)
    assert "The limit is 5." in invoke("policy", "revocations").output


def test_later_value_in_a_request_is_refused(sdk, send):
    with pytest.raises(ValueError):
        sdk.list_revocations(selector="a_later_selector")
    assert send.call_count == 0


def test_signal_request_holds_known_fields_only(sdk, send):
    at = {"step_id": "ask", "path": [{"scope": "each", "key": "a"}], "attempt": 1}
    job = {"job_id": ID, "at": at, "state": "signal", "revision": "7", "due_ms": 1, "actionable": True}
    send.return_value = 200, canonical(_later({"items": [job]}, ("items", 0), ("items", 0, "at"), ("items", 0, "at", "path", 0)))
    assert sdk.waiting_signal(ID) == {"job_id": ID, "at": at, "expected_revision": "7"}


def test_unknown_field_of_an_error_is_named(cli_sdk, sdk, send):
    error = {"error_code": "conflict", "retryable": False, "reason_code": "REVISION_CHANGED"}
    raised = []
    for body in (error, _later(error)):
        send.return_value = 409, canonical(body)
        with pytest.raises(WorkflowsError) as failure:
            sdk.list_revocations()
        raised.append(vars(failure.value) | {"text": str(failure.value)})
    # Never its value: an error shows nothing that this version cannot judge.
    assert [r.pop("unknown_fields") for r in raised] == [[], ["new_field"]]
    assert raised[0] == raised[1] and "conflict" in raised[0]["text"]
    assert json.loads(invoke("policy", "revocations").output)["unknown_fields"] == ["new_field"]
    send.return_value = 409, canonical(error)
    assert "unknown_fields" not in json.loads(invoke("policy", "revocations").output)


def test_unknown_field_of_a_fleet_page_reaches_the_caller(sdk, send):
    page = {
        "items": [
            {"oid": OID, "workflow": "score", "state": "blocked", "reason": "STALE_REFERENCES", "package_sha256": ID,
             "profile": "default", "profile_sha256": ID, "policy_sha256": ID, "blocking_child": "enrich",
             "name": "Tenant A"},
        ],
        "cursor": "c2",
    }
    later = _later(page, ("items", 0))
    send.return_value = 200, canonical(later)
    assert sdk.fleet_activations(workflow="score") == later


@pytest.mark.parametrize("field", ["profile", "profile_sha256", "policy_sha256", "blocking_child"])
def test_org_that_did_not_answer_has_no_facts(sdk, send, field):
    item = {"oid": OID, "state": "unknown", "reason": "SITE_UNAVAILABLE", field: ID}
    send.return_value = 200, canonical({"items": [item]})
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_activations()


def test_unknown_field_of_a_policy_refuses_the_release(sdk, send):
    # Who reviews a release decides from its policy: it is never shown with a
    # field missing.
    release = _release()
    send.return_value = 200, canonical(_later(release))
    assert sdk.get_release(release_sha256=release["release_sha256"]) == _later(release)
    send.return_value = 200, canonical(_later(release, ("policy",)))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_release(release_sha256=release["release_sha256"])


def test_unknown_field_of_a_policy_is_never_lost(cli_sdk, sdk, send, tmp_path):
    # An older command line that changes a policy keeps what a later service can set in it, or sends nothing.
    policy = _release()["policy"]
    receipt = {
        "record_id": {"hive": {"name": "workflow_policy", "partition": OID}, "name": "demo", "guid": "g"},
        "etag": "e2", "write_version": "w2",
    }

    for later in (_later(policy), _later({**policy, "monitor": {"failures": True}}, ("monitor",))):
        record = {"data": later, "usr_mtd": {"enabled": True}, "sys_mtd": {"etag": "e1", "write_version": "w1"}}
        file = tmp_path / "policy.json"
        file.write_bytes(canonical(later))
        send.side_effect = lambda path, method, *a, **k: (200, canonical(receipt if method == "POST" else record))
        send.reset_mock()
        shown = invoke("policy", "get", "demo")
        assert shown.exit_code == 0 and json.loads(shown.output)["data"] == later
        for args in (
            ("policy", "set", "demo", "--file", str(file), "--etag", "e1", "--expected-version", "w1"),
            ("policy", "update", "demo", "--paused"),
        ):
            refused = invoke(*args)
            assert refused.exit_code == 4, args
            field = "monitor.new_field" if "monitor" in later else "new_field"
            assert field in refused.output and "pip install --upgrade limacharlie" in refused.output
        with pytest.raises(ValueError):
            rollback_policy_document(policy, later)
        assert all(call.args[1] == "GET" for call in send.call_args_list)
        # Saved again as it is, it goes out complete.
        assert sdk.save_policy_again("demo", etag="e1", expected_version="w1") == receipt
        assert loads(parse_qs(send.call_args.args[2].decode())["data"][0]) == later
    with pytest.raises(ValueError, match="remove them: new_field. Nothing was written. Update first: pip install"):
        rollback_policy_document(policy, _later(policy))
    # What the release brings anyway is no loss.
    assert rollback_policy_document(policy, {**policy, "limits": {"new_field": 1}}) == policy


@pytest.mark.parametrize("path", [(), ("profiles", "default")])
def test_saving_a_workflow_never_loses_an_unknown_field(cli_sdk, sdk, send, tmp_path, path):
    stored = {"version": 3, "package_sha256": ID, "profiles": {"default": {}}}
    send.return_value = 200, canonical({"data": _later(stored, path) if path else _later(stored)})
    bindings = tmp_path / "bindings.json"
    bindings.write_text('{"default": {}}')
    refused = invoke(
        "save", "demo", "--package-sha256", ID, "--bindings-file", str(bindings), "--etag", "e1", "--expected-version", "w1",
    )
    assert refused.exit_code == 4 and "new_field" in refused.output and "--upgrade limacharlie" in refused.output
    assert [call.args[1] for call in send.call_args_list] == ["GET"]


def test_a_rollback_from_an_unknown_field_reads_nothing_more(sdk, send):
    record = {"data": _later(_release()["policy"]), "sys_mtd": {"etag": "e1", "write_version": "w1"}}
    send.return_value = 200, canonical(record)
    with pytest.raises(ValueError, match="new_field"):
        sdk.rollback_policy("demo", back=1)
    assert send.call_count == 1


def test_unknown_field_of_a_request_is_refused(sdk, send):
    with pytest.raises(TypeError):
        sdk.list_revocations(new_field=1)
    assert send.call_count == 0


def test_unknown_field_of_a_binding_refuses_the_details(sdk, send):
    details = {
        "release_sha256": ID, "package_sha256": ID, "artifact_sha256": ID, "intent_sha256": ID,
        "bindings_sha256": ID, "proof_sha256": ID, "revision": "1", "profile": "default", "author": "user:a",
        "config": {}, "tested": True, "gate": {"approved": False, "revoked": False},
        "bindings": [{"kind": "connection", "alias": "cases", "name": "cases-prod", "adapter": "cases@1"}],
    }
    later = _later(details, ("gate",))
    send.return_value = 200, canonical(later)
    assert sdk.get_release_details(release_sha256=ID, expected_revision="1") == later
    send.return_value = 200, canonical(_later(details, ("bindings", 0)))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_release_details(release_sha256=ID, expected_revision="1")
