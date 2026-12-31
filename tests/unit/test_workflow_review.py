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
TARGET = {
    "workflow": "demo", "release_sha256": ID, "package_sha256": ID, "proof_sha256": ID, "revision": "1",
    "author": "someone", "review": "awaiting_review", "can_review": True,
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


def test_what_happened_since_the_last_approval(target):
    assert target(
        policy_saves=[
            {"by": "u3", "at_ms": AT, "fields": ["http_hosts", "limits.run_seconds"], "added": 2, "removed": 1},
            {"child": "owner", "at_ms": AT, "first": True},
        ],
        policy_saves_more=4,
        approval_taken_back={"release_sha256": ID, "by": "u4", "at_ms": AT},
    ).replace(" at 2026-12-28 23:20:00 UTC", "") == (
        "The policy was saved by u3: http_hosts, limits.run_seconds, 2 grants added, 1 grant removed\n"
        "The policy of the child workflow owner was saved for the first time by somebody unknown\n"
        "4 more saves of a policy since the last approval\n"
        f"The approval of release {ID} was taken back by u4\n"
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


def test_the_actions_of_extensions_that_it_calls(target):
    call = {"extension": "ext-desk", "action": "create_ticket"}
    own = "the extension does this with its own key, not with that of the workflow"
    assert target(extension_calls=[
        {**call, "parameters": ["api_key", "summary"], "secrets": ["desk"], "credential_fields": ["/data/token"]},
        {**call, "action": "wipe", "approval": True, "run_chooses": True},
        {**call, "action": "find", "read": True, "activity": "look", "code_chooses": True},
        {**call, "action": "list", "code_chooses": True},
    ]) == (
        f"ext-desk/create_ticket: {own}. It gets api_key, summary. With the secret desk\n"
        f"ext-desk/wipe: {own}. A person approves each call. What it gets comes from the run, also the names of the parameters\n"
        f"ext-desk/find: {own}. It says that this only reads. The code of activity look decides what it gets\n"
        f"ext-desk/list: {own}. The code of the workflow decides what it gets\n"
        "The workflow reads /data/token, a field that looks like a credential\n"
    )


def test_a_policy_that_ends_soon(target, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: AT / 1000 - 86400)
    assert target(expires_at_ms=AT) == "The policy expires at 2026-12-28 23:20:00 UTC, and nothing starts from then on\n"
    assert target(expires_at_ms=AT + 31 * 86_400_000) == ""
    # It has ended already.
    assert target(expires_at_ms=AT - 2 * 86_400_000) == ""


def test_what_an_activation_says(said, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: AT / 1000 - 86400)
    ends = {**STATUS, "expires_at_ms": AT}
    assert said("ActivationStatus", STATUS, "status", "get", "--workflow", "demo") == ""
    assert said("ActivationStatus", ends, "status", "get", "--workflow", "demo") == (
        "The policy expires at 2026-12-28 23:20:00 UTC, and nothing starts from then on\n"
    )
    page = {"items": [ends, {"workflow": "other", "state": "ready"}]}
    assert said("ActivationStatusPage", page, "status", "list") == (
        "The policies of 1 of these expire within 30 days: see expires_at_ms\n"
    )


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
