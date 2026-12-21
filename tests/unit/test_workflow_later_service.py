"""Answers of a service that is newer than this SDK. Offline only."""

from copy import deepcopy

import pytest

from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_sdk_workflows import ID, OID, _release, sdk, send  # noqa: F401


def _later(value, *paths):
    """The value with one more field in it, and in each of the objects at paths"""
    out = deepcopy(value)
    for path in ((), *paths):
        part = out
        for key in path:
            part = part[key]
        part["new_field"] = {"error_code": None}
    return out


def test_unknown_field_of_an_answer_is_left_out(sdk, send):
    page = {
        "items": [
            {"revocation_id": ID, "selector": "workflow", "value": "triage", "generation": "3",
             "actor": "user:u", "reason": "r", "changed_ms": 1},
        ]
    }
    send.return_value = 200, canonical(_later(page, ("items", 0)))
    assert sdk.list_revocations() == page
    # The rest of the answer is still checked.
    page["items"][0]["selector"] = "other"
    send.return_value = 200, canonical(_later(page, ("items", 0)))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.list_revocations()


def test_unknown_field_of_an_error_is_left_out(sdk, send):
    error = {"error_code": "conflict", "retryable": False, "reason_code": "REVISION_CHANGED"}
    raised = []
    for body in (error, _later(error)):
        send.return_value = 409, canonical(body)
        with pytest.raises(WorkflowsError) as failure:
            sdk.list_revocations()
        raised.append(vars(failure.value) | {"text": str(failure.value)})
    assert raised[0] == raised[1] and "conflict" in raised[0]["text"]


def test_unknown_field_of_a_fleet_page_is_left_out(sdk, send):
    page = {
        "items": [
            {"oid": OID, "workflow": "score", "state": "blocked", "reason": "STALE_REFERENCES", "package_sha256": ID,
             "profile": "default", "profile_sha256": ID, "policy_sha256": ID, "blocking_child": "enrich",
             "name": "Tenant A"},
        ],
        "cursor": "c2",
    }
    send.return_value = 200, canonical(_later(page, ("items", 0)))
    assert sdk.fleet_activations(workflow="score") == page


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
    assert sdk.get_release(release_sha256=release["release_sha256"]) == release
    send.return_value = 200, canonical(_later(release, ("policy",)))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_release(release_sha256=release["release_sha256"])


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
    send.return_value = 200, canonical(_later(details, ("gate",)))
    assert sdk.get_release_details(release_sha256=ID, expected_revision="1") == details
    send.return_value = 200, canonical(_later(details, ("bindings", 0)))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_release_details(release_sha256=ID, expected_revision="1")
