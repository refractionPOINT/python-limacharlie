"""What stderr says about a release that waits for its review, and about a connection that was checked"""

import time

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical, loads, validate
from tests.unit.test_sdk_workflows import ID, sdk, send  # noqa: F401

AT = 1_798_500_000_000  # 2026-12-28 23:20:00 UTC
CAUSE = {
    "replaced_sha256": ID, "since_sha256": ID, "at_ms": 5000, "saved": False, "records_more": 1, "records": [
        {"kind": "connection", "name": "crm", "by": "uid", "by_label": "a@example.test‮", "at_ms": AT,
         "fields": [{"field": "host", "before": "a.test", "after": "b.test"}]},
        {"kind": "ai_agent", "name": "triage", "child": "owner", "last_writer": True, "fields": [],
         "notes": ["Its questions go to another provider now."]},
    ],
}
CHANGED = (
    "Changed since the last approval: the connection crm (host), by a@example.test\\U0000202E at 2026-12-28 23:20:00 UTC\n"
    "Changed since the last approval: the AI agent triage of the child workflow owner, last written by somebody unknown\n"
    "  Its questions go to another provider now.\n1 more records changed\n"
)
TARGET = {
    "workflow": "demo", "release_sha256": ID, "package_sha256": ID, "proof_sha256": ID, "revision": "1",
    "author": "someone", "review": "awaiting_review", "can_review": False,
}
STATUS = {"workflow": "demo", "state": "awaiting_review", "release_sha256": ID, "package_sha256": ID}


@pytest.fixture
def said(sdk, send, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)

    def run(model, answer, *args):
        validate(model, answer)
        send.return_value = 200, canonical(answer)
        result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", *args])
        assert result.exit_code == 0 and loads(result.stdout) == answer, result.stderr
        return result.stderr

    return run


@pytest.fixture
def target(said):
    return lambda **more: said("ReviewTarget", {**TARGET, **more}, "review", "target", "--release-sha256", ID)


def test_nothing_to_say(target):
    assert target() == ""


def test_who_changed_a_record_and_may_not_approve(target):
    assert target(cause=CAUSE) == CHANGED
    editors = [
        {"kind": "connection", "name": "crm", "by": "uid", "by_label": "a@example.test"},
        {"kind": "table", "name": "seen", "by": "uid", "by_label": "a@example.test"},
        {"kind": "ai_agent", "name": "triage", "by": "me", "yours": True}, {"kind": "secret", "name": "key"},
        {"kind": "secret", "name": "key", "by_label": "b@example.test"},
    ]
    assert target(cause={**CAUSE, "editors": editors, "editors_more": 2}) == CHANGED + (
        "You changed one of these records, so you can't approve the release\n"
        "Can't approve it, because they changed one of these records: a@example.test, b@example.test, and 2 more\n"
    )


def test_what_happened_since_the_last_approval(target):
    assert target(
        needs_save=True,
        new_records=[
            {"kind": "connection", "name": "crm", "made_by": "u1", "made_by_label": "a@example.test", "made_ms": AT,
             "by": "u2", "at_ms": AT, "yours": True},
            {"kind": "secret", "name": "key", "child": "owner"},
        ],
        new_records_more=3,
        unreviewed={"editors": [{"kind": "table", "name": "seen", "by": "u1", "yours": True, "at_ms": AT}, {}],
                    "editors_more": 1, "off_by": "u1", "off_ms": AT, "on_by": "u2"},
        policy_saves=[
            {"by": "u3", "at_ms": AT, "fields": ["http_hosts", "limits.run_seconds"], "added": 2, "removed": 1},
            {"child": "owner", "at_ms": AT},
        ],
        policy_saves_more=4,
        approval_taken_back={"release_sha256": ID, "by": "u4", "at_ms": AT},
        cleared_stops=[{"scope": "org", "reason": "odd\nstarts", "by": "u5", "at_ms": AT, "cleared_ms": AT}],
    ).replace(" at 2026-12-28 23:20:00 UTC", "") == (
        "Nobody can approve this release: somebody has to save the policy again, and somebody else can approve after that. "
        "It can be denied all the same\n"
        "New in this workflow: the connection crm, made by a@example.test, last changed by u2. One of them is you\n"
        "New in this workflow: the Secret key of the child workflow owner, made by somebody unknown\n"
        "3 more records are new in this workflow\n"
        "Changed while no review was required: the table seen, by you\n"
        "Changed while no review was required: a record, by somebody unknown\n"
        "1 more records changed while no review was required\n"
        "The review was turned off by u1 and on by u2\n"
        "The policy was saved by u3: http_hosts, limits.run_seconds, 2 grants added, 1 grant removed\n"
        "The policy of the child workflow owner was saved by somebody unknown\n"
        "4 more saves of a policy since the last approval\n"
        f"The approval of release {ID} was taken back by u4\n"
        "Every workflow was stopped by u5: odd\\x0astarts. Somebody unknown lifted that\n"
    )


def test_what_its_calls_can_do(target):
    call = {"connection": "logs", "host": "logs.example.test", "method": "POST", "path": "/v1/{x}/search",
            "declared_read": True, "entry": "errors"}
    twice = (
        "It runs without approval and may be sent more than once. If it changes something at the service, that can happen twice."
    )
    head = "logs.example.test /v1/{x}/search: sent as POST, declared as a read (errors) by the connection logs"
    assert target(http_calls=[
        {**call, "changed_by": "u1", "changed_by_label": "a@example.test", "changed_ms": AT},
        {**call, "path_unclear": True, "credential_fields": ["/json/token"]},
        {"connection": "crm", "host": "crm.example.test", "method": "GET", "path": "/a", "credential_fields": ["/json/token"]},
        {key: value for key, value in call.items() if key != "entry"},
    ]) == (
        f"{head}, last changed by a@example.test at 2026-12-28 23:20:00 UTC. {twice}\n"
        f"{head}. Nobody knows who changed it last. {twice} "
        "The path doesn't say that this reads. A POST to such a path often creates something.\n"
        f"{head.replace(' (errors)', '')}. Nobody knows who changed it last. {twice}\n"
        "The workflow reads /json/token, a field that looks like a credential\n"
    )


def test_a_policy_that_ends_soon(target, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: AT / 1000 - 86400)
    assert target(expires_at_ms=AT) == "The policy expires at 2026-12-28 23:20:00 UTC, and nothing starts from then on\n"
    assert target(expires_at_ms=AT + 31 * 86_400_000) == ""
    # It has ended already.
    assert target(expires_at_ms=AT - 2 * 86_400_000) == ""


def test_what_an_activation_says(said):
    def status(answer):
        return said("ActivationStatus", answer, "status", "get", "--workflow", "demo")

    assert status({**STATUS, "cause": CAUSE}) == CHANGED
    # Nobody has to do anything about a release that is ready.
    assert status({**STATUS, "state": "ready", "cause": CAUSE}) == ""
    assert status({**STATUS, "needs_save": True}).startswith("Nobody can approve this release: somebody has to save")
    refused = {
        "workflow": "demo", "state": "blocked", "reason": "STALE_REFERENCES",
        "stale_reference": {"kind": "connection", "name": "crm"},
        "change_refusal": {"field": "connections.crm", "message": "The policy does not allow the host b.test."},
    }
    assert status(refused) == "demo is blocked because of the connection crm: The policy does not allow the host b.test.\n"
    page = {"items": [refused, {**STATUS, "needs_save": True}, {"workflow": "other", "state": "ready"}]}
    assert said("ActivationStatusPage", page, "status", "list") == (
        "demo is blocked because of the connection crm: The policy does not allow the host b.test.\n"
        "1 of these cannot be approved until somebody saves the policy again: see needs_save\n"
    )


def test_a_long_list_of_refusals_ends(said):
    refused = [
        {"workflow": f"w{number}", "state": "blocked", "change_refusal": {"message": "Save the policy again."}}
        for number in range(12)
    ]
    assert said("ActivationStatusPage", {"items": refused}, "status", "list").splitlines() == [
        *(f"w{number} is blocked: Save the policy again." for number in range(10)),
        "2 more cannot go on with a record that changed: see change_refusal",
    ]


@pytest.mark.parametrize("checked, words", [
    ("signed_in", "The service took the credential.\n"),
    ("form_only", "The secret has the right form. Nobody asked the service whether it takes it: only a call can tell.\n"),
    (None, ""),
])
def test_what_an_ok_of_a_connection_stands_on(said, checked, words):
    probe = {"workflow": "demo", "release_sha256": ID, "connection": "crm", "status": "ok"}
    if checked:
        probe["checked"] = checked
    assert said("Probe", probe, "connection", "check", "--workflow", "demo", "--release-sha256", ID, "--connection", "crm",
                "--operation", "http.get@1", "--consent", "--idempotency-key", "k1") == words


def test_a_missing_record_is_named(sdk, send, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    record = {"kind": "workflow_policy", "name": "demo"}
    send.return_value = 404, canonical({
        "error_code": "not_found", "reason_code": "NOT_FOUND", "retryable": False, "record": record,
    })
    with pytest.raises(WorkflowsError) as refused:
        sdk.get_activation_status(workflow="demo")
    assert refused.value.record == record
    result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", "status", "get", "--workflow", "demo"])
    assert loads(result.stderr)["record"] == record
    monkeypatch.setattr(workflow, "_at_a_terminal", lambda: True)
    result = CliRunner(mix_stderr=False).invoke(cli, ["workflow", "status", "get", "--workflow", "demo"])
    assert "  Record: workflow_policy demo\n" in result.stderr
