"""A note with a denial, who may decide, and what a blocked workflow needs. Offline only."""

import json

import pytest

from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_sdk_workflows import _release
from tests.unit.test_workflow_about import APPROVAL
from tests.unit.test_workflow_waits import asked, invoke, pages
from tests.unit.test_workflow_wave2 import cli_sdk, sdk, send  # noqa: F401
from tests.unit.test_workflow_wave3 import RUN

ID, OTHER = "a" * 64, "b" * 64
AT = {"step_id": "act", "path": [], "attempt": 1}
NOTE = "Not during the freeze, ask again on Monday"
ESCALATES = 1798617600000  # 2026-12-30 08:00:00 UTC
REVIEW = {"release_sha256": ID, "proof_sha256": OTHER, "expected_revision": "1", "idempotency_key": "k"}
TARGET = {
    "workflow": "contain", "release_sha256": ID, "package_sha256": ID, "proof_sha256": OTHER, "revision": "2",
    "author": "ana@provider.example", "can_review": False,
}
DECISION = {
    "run_id": ID, "job_id": ID, "at": AT, "approval_id": OTHER, "intent_sha256": ID, "expected_revision": "3",
    "idempotency_key": "k",
}
WAITING = {"approval_id": OTHER, "operation": "sensor.isolate@1", "expires_at_ms": ESCALATES + 1}


def flags(request):
    return [part for k, v in request.items() for part in (f"--{k.replace('_', '-')}", v)]


def refusal(status=403, code="denied", **more):
    return status, canonical({"error_code": code, "retryable": False, **more})


# ---- the note ----


@pytest.mark.parametrize("word, review", [("deny", "denied"), ("revoke", "revoked")])
def test_a_note_with_a_denied_release(cli_sdk, send, word, review):  # noqa: F811
    said = {**TARGET, "review": review, "reviewer": "bo@provider.example", "review_note": NOTE}
    send.return_value = pages(said)[0]
    result = invoke("review", word, *flags(REVIEW), "--note", NOTE)
    assert result.exit_code == 0 and json.loads(result.stdout) == said, result.stderr
    assert asked(send)[0]["note"] == NOTE and asked(send)[0]["decision"] == word


def test_an_approval_takes_no_note(cli_sdk, sdk, send, tmp_path):  # noqa: F811
    refused = invoke("review", "approve", *flags(REVIEW), "--note", NOTE)
    assert refused.exit_code == 2 and "--note" in refused.stderr
    (tmp_path / "review.json").write_text(json.dumps({**REVIEW, "note": NOTE}))
    refused = invoke("review", "approve", "--file", str(tmp_path / "review.json"))
    assert refused.exit_code == 4 and "an approval takes none" in refused.stderr
    refused = invoke("run", "decide", "--run-id", ID, "--approval-id", OTHER, "--decision", "approve", "--note", NOTE)
    assert refused.exit_code == 4 and "--note goes with --decision deny" in refused.stderr
    with pytest.raises(ValueError, match="an approval takes none"):
        sdk.decide(decision="approve", note=NOTE, **DECISION)
    assert not send.called


def test_a_note_with_a_denied_approval(cli_sdk, sdk, send):  # noqa: F811
    job = {**{k: DECISION[k] for k in ("job_id", "at", "approval_id", "intent_sha256")}, "revision": "3", "state": "approval"}
    receipt = {"state": "accepted", "revision": "4", "workflow": "contain", "operation": "sensor.isolate@1"}
    send.side_effect = [*pages({"items": [job]}), (202, canonical(receipt))]
    result = invoke("run", "decide", "--run-id", ID, "--approval-id", OTHER, "--decision", "deny", "--note", NOTE)
    assert result.exit_code == 0 and json.loads(result.stdout) == receipt, result.stderr
    assert asked(send)[1]["note"] == NOTE

    send.side_effect = None
    for wrong in ("two\nlines", "x" * 513, ""):
        send.reset_mock()
        with pytest.raises(ValueError, match="note must be one line of 1 to 512 characters") as refused:
            sdk.decide(decision="deny", note=wrong, **DECISION)
        assert not send.called and "lines" not in str(refused.value)


def test_the_note_is_in_the_history_of_the_run(cli_sdk, send):  # noqa: F811
    event = {
        "seq": "7", "job_id": ID, "at": AT, "state": "denied", "committed_at": "2026-12-29T15:00:00.123Z",
        "decided_by": "bo@provider.example", "decision_note": NOTE,
    }
    send.return_value = pages({"items": [event]})[0]
    shown = invoke("run", "events", "--run-id", ID)
    assert shown.exit_code == 0 and json.loads(shown.stdout)["items"] == [event], shown.stderr
    assert NOTE in " ".join(invoke("run", "events", "--run-id", ID, output="yaml").stdout.split())
    from limacharlie.commands.workflow import _event_rows

    assert _event_rows([event])[0]["decision_note"] == NOTE

    job = {"job_id": ID, "at": AT, "revision": "4", "state": "denied", "decided_by": "bo@provider.example", "decision_note": NOTE}
    send.return_value = pages({"items": [job]})[0]
    shown = invoke("run", "jobs", "--run-id", ID, output="table").stdout
    assert f"What a person said with the decision:\n  act  {NOTE} (bo@provider.example)\n" in shown


# ---- who may decide ----


@pytest.mark.parametrize("known, said", [
    ({"may_decide": True}, "you can decide it"),
    ({"may_decide": False}, "you cannot decide it"),
    ({"may_decide": False, "cannot_decide": "not_listed"}, "you cannot decide it: the policy names others as its approvers"),
    ({"may_decide": False, "cannot_decide": "already_voted"}, "you cannot decide it: you voted on it already"),
    ({"may_decide": False, "cannot_decide": "unnamed"}, "you cannot decide it: the service cannot tell who you are"),
    ({"may_decide": False, "cannot_decide": "of_a_later_service"}, "you cannot decide it: of_a_later_service"),
    ({"may_decide": False, "cannot_decide": "not_yet"}, "you cannot decide it: the approval is not escalated to you yet"),
    ({"may_decide": False, "cannot_decide": "not_yet", "may_decide_from_ms": ESCALATES},
     "you can decide it from 2026-12-30 08:00:00 UTC on, when it is escalated to you"),
])
def test_a_list_says_who_may_decide_and_hides_nothing(cli_sdk, send, known, said):  # noqa: F811
    run = {**RUN, "pending_approvals": [{**WAITING, **known}]}
    send.return_value = pages({"items": [run]})[0]
    result = invoke("run", "list", "--waits-for", "approval")
    assert result.exit_code == 0 and json.loads(result.stdout)["items"] == [run]
    assert result.stderr == f"Approval {OTHER}: sensor.isolate@1, {said}\n"

    # Also without deciders: whoever voted already may not vote again.
    detail = {k: v for k, v in APPROVAL.items() if k not in ("deciders", "may_decide", "cannot_decide")}
    send.return_value = pages({**detail, **known})[0]
    look = invoke("run", "approval", "--run-id", ID, "--approval-id", APPROVAL["approval_id"]).stderr
    assert ("To decide it: limacharlie workflow run decide" in look) is (known["may_decide"] is True)
    assert (said[1:] + "\n" in look) is (known["may_decide"] is False)


def test_unknown_is_no_refusal(cli_sdk, send):  # noqa: F811
    send.return_value = pages({"items": [{**RUN, "pending_approvals": [WAITING]}]})[0]
    assert "decide" not in invoke("run", "list").stderr
    for deciders in ({}, {"deciders": {"entries": ["ana@provider.example"]}}):
        detail = {k: v for k, v in APPROVAL.items() if k not in ("deciders", "may_decide", "cannot_decide")}
        send.return_value = pages({**detail, **deciders})[0]
        look = invoke("run", "approval", "--run-id", ID, "--approval-id", APPROVAL["approval_id"]).stderr
        assert "To decide it: limacharlie workflow run decide" in look and "cannot" not in look


@pytest.mark.parametrize("who, said", [
    ({"may_decide": False, "deciders": ["ana@provider.example", "key:k-1"], "deciders_more": 3},
     "you cannot decide it, now it waits for ana@provider.example or key:k-1 and 3 more"),
    ({"may_decide": False, "deciders": ["ana@provider.example"]}, "you cannot decide it, now it waits for ana@provider.example"),
    # Who can decide needs no names of others.
    ({"may_decide": True, "deciders": ["ana@provider.example"]}, "you can decide it"),
])
def test_a_list_says_for_whom_an_approval_waits(cli_sdk, send, who, said):  # noqa: F811
    send.return_value = pages({"items": [{**RUN, "pending_approvals": [{**WAITING, **who}]}]})[0]
    assert invoke("run", "list").stderr == f"Approval {OTHER}: sensor.isolate@1, {said}\n"


def test_a_list_has_the_command_for_an_unknown_outcome(cli_sdk, send):  # noqa: F811
    sensor = {"sid": "11111111-1111-4111-8111-111111111111", "hostname": "ws\x1b1"}
    run = {**RUN, "more_outcomes": True, "pending_outcomes": [
        {"job_id": ID, "effect_id": ID, "operation": "sensor.isolate@1", "target_sensor": sensor},
        {"job_id": OTHER, "effect_id": ID, "run_id": OTHER, "operation": "extension.request@1", "extension": "ext-x", "action": "go"},
    ]}
    send.return_value = pages({"items": [run]})[0]
    result = invoke("run", "list")
    assert result.exit_code == 0 and json.loads(result.stdout)["items"] == [run]
    first, second, more = result.stderr.splitlines()
    assert first.startswith(f"Nobody knows whether sensor.isolate@1 on sensor {sensor['sid']} (ws") and "\x1b" not in first
    assert f"run reconcile --run-id {run['run_id']} --job-id {ID} --outcome applied (or not_applied) --evidence-ref TICKET" in first
    assert second.startswith("Nobody knows whether ext-x/go was done.") and f"--run-id {OTHER} --job-id {OTHER} " in second
    assert more == "More actions with an unknown outcome may wait than are listed (more_outcomes)."


def test_the_runs_that_wait_for_the_caller(cli_sdk, send):  # noqa: F811
    send.return_value = pages({"items": []})[0]
    for who in ("caller", "others"):
        send.reset_mock()
        assert invoke("run", "list", "--waits-on", who).exit_code == 0
        assert asked(send) == [{"waits_on": who, "state": "needs_person", "top_level": True}]


def test_a_refused_decision_says_why(cli_sdk, sdk, send):  # noqa: F811
    send.return_value = refusal(reason_code="DECIDER_NOT_ALLOWED", cannot_decide="already_voted")
    with pytest.raises(WorkflowsError) as refused:
        sdk.decide(decision="deny", **DECISION)
    assert (refused.value.cannot_decide, refused.value.remedy) == ("already_voted", None)
    given = {k: v for k, v in DECISION.items() if k != "at"}
    job = {**{k: given[k] for k in ("job_id", "approval_id", "intent_sha256")}, "at": AT, "revision": "3", "state": "approval"}
    send.side_effect = [*pages({"items": [job]}), send.return_value]
    result = invoke("run", "decide", "--run-id", ID, "--approval-id", OTHER, "--decision", "deny")
    said = json.loads(result.stderr.splitlines()[-1])
    assert said["cannot_decide"] == "already_voted" and "remedy" not in said
    assert said["hint"] == "You cannot decide it: you voted on it already."


# ---- what a blocked workflow needs ----


SECRET = {"stale_reference": {"kind": "secret", "name": "crm-key"}}
BLOCKED = {"workflow": "contain", "state": "blocked", "reason": "STALE_REFERENCES", "lift": "save"}


@pytest.mark.parametrize("more, said", [
    ({"remedy": "restore_record", **SECRET},
     "contain: the Secret crm-key was removed, was disabled or cannot be read. Restore it or enable it.\n"),
    ({"remedy": "correct_record", "stale_reference": {"kind": "connection", "name": "crm"}},
     "contain: the connection crm cannot be used as it is. Correct it.\n"),
    ({"remedy": "save_policy", "stale_reference": {"kind": "table", "name": "notes"}},
     "contain: the table notes changed. Save the policy of contain again to accept the change, or change what the policy allows.\n"),
    ({"remedy": "save_policy"}, "contain: save the policy of contain again to accept the change, or change what the policy allows.\n"),
    # The child was changed, and may be able to start.
    ({"remedy": "save_policy", "blocking_child": "lookup", "lift": "release"},
     "contain: its child workflow lookup changed. Save the policy of contain again to accept the change, or change what"),
    ({"remedy": "publish_version"}, "contain: its policy names another package than the published one."),
    ({"remedy": "fix_child", "blocking_child": "lookup"}, "contain: its child workflow lookup cannot be started."),
    ({"remedy": "remove_access_tag"},
     "contain: an access tag (acl: or segment:) on the workflow record contain keeps it from running. Remove that tag from"),
    ({"remedy": "remove_access_tag", "reason": "NOT_ALLOWED"},
     "contain: an access tag (acl: or segment:) on the policy contain keeps it from running. Remove that tag from the record.\n"),
    ({"remedy": "restore_record", "stale_reference": {"kind": "secret", "name": "a‮ b"}}, "the Secret a\\U0000202E b was"),
    # Unknown is not said, and the word of a later service is in the output.
    (SECRET, ""),
    ({"remedy": "of_a_later_service", **SECRET}, ""),
])
def test_what_a_person_has_to_do(cli_sdk, send, more, said):  # noqa: F811
    status = {**BLOCKED, **more}
    send.return_value = pages(status)[0]
    one = invoke("status", "get", "contain")
    assert json.loads(one.stdout) == status and said in one.stderr and bool(one.stderr) is bool(said), one.stderr


@pytest.mark.parametrize("more, said", [
    ({"version_because": "turned_off"}, "contain: its saved version is turned off, so nothing starts. Enable the workflow record.\n"),
    ({"version_because": "expired", "version_expired_at_ms": 1000},
     "contain: its saved version expired at 1970-01-01 00:00:01 UTC, so nothing starts. Save it again with a later expiry, or with none.\n"),
])
def test_a_saved_version_that_cannot_be_used(cli_sdk, sdk, send, more, said):  # noqa: F811
    status = {"workflow": "contain", "state": "blocked", "reason": "CANDIDATE_NOT_FOUND", **more}
    send.return_value = pages(status)[0]
    one = invoke("status", "get", "contain")
    assert json.loads(one.stdout) == status and one.stderr == said

    # The refusal of a policy says it too.
    send.return_value = refusal(422, "unprocessable", reason_code="CANDIDATE_NOT_FOUND", **more)
    with pytest.raises(WorkflowsError) as refused:
        sdk.get_activation_status(workflow="contain")
    assert refused.value.version_because == more["version_because"]
    assert refused.value.version_expired_at_ms == more.get("version_expired_at_ms")
    told = json.loads(invoke("status", "get", "contain").stderr.splitlines()[-1])
    assert {k: told[k] for k in more} == more


def test_since_when_new_starts_use_a_release(cli_sdk, send):  # noqa: F811
    line = f"New starts use release {ID} since 1970-01-01 00:00:01 UTC\n"
    status = {"workflow": "contain", "state": "ready", "release_sha256": ID, "live_since_ms": 1000}
    send.return_value = pages(status)[0]
    one = invoke("status", "get", "contain")
    assert json.loads(one.stdout) == status and one.stderr == line
    # A list has it in its rows.
    send.return_value = pages({"items": [status, {**status, "workflow": "zeta"}]})[0]
    assert "New starts" not in invoke("status", "list").stderr
    # Of the releases of one workflow, one is live.
    rows = [
        {"release_sha256": release, "package_sha256": ID, "profile": "default", "selected_ms": 9, "author": "ana",
         "policy": {"package_sha256": ID, "profile": "default"}, **more}
        for release, more in ((ID, {"live": True, "live_since_ms": 1000}), (OTHER, {"live": False}))
    ]
    send.return_value = pages({"workflow": "contain", "items": rows})[0]
    assert invoke("history", "contain").stderr == line


def test_an_approval_that_would_send_nothing(cli_sdk, send):  # noqa: F811
    for cannot, said in (
        ({"why": "empty", "param": "host\u202e"}, "cannot be sent: the value of host\\U0000202E is empty."),
        ({"why": "slash", "param": "id"}, "cannot be sent: the value of id holds a slash or a backslash."),
        ({"why": "dots", "param": "id"}, "cannot be sent: the value of id makes a part of the path . or ..."),
        ({"why": "other"}, "cannot be sent."),
    ):
        answer = {**APPROVAL, "cannot_send": cannot}
        send.return_value = pages(answer)[0]
        for shape in ("json", "table"):
            look = invoke("run", "approval", "--run-id", ID, "--approval-id", APPROVAL["approval_id"], output=shape)
            assert f"This request {said} Once approved, the step ends with invalid_request, and nothing goes out.\n" in look.stderr
            assert shape == "table" or json.loads(look.stdout) == answer
            assert shape == "json" or "cannot_send" not in look.stdout


def test_an_approval_that_can_only_be_denied(cli_sdk, send):  # noqa: F811
    look = ("run", "approval", "--run-id", ID, "--approval-id", APPROVAL["approval_id"])
    for may, said in (
        ({"may_decide": True}, f"To deny it: limacharlie workflow run decide --run-id {ID} --approval-id {APPROVAL['approval_id']} --decision deny\n"),
        ({"may_decide": False, "cannot_decide": "already_voted"}, "You cannot decide it: "),
    ):
        answer = {**APPROVAL, **may, "cannot_approve": "connection_changed"}
        send.return_value = pages(answer)[0]
        for shape in ("json", "table"):
            result = invoke(*look, output=shape)
            assert "Nobody can approve this as things are now: the connection of the action, or its Secret, was changed" in result.stderr
            assert "It can only be denied." in result.stderr and said in result.stderr
            # No command that the service refuses.
            assert "--decision approve" not in result.stderr
            assert json.loads(result.stdout) == answer if shape == "json" else "cannot_approve" not in result.stdout
    # A reason of a later service is shown as it is.
    send.return_value = pages({**APPROVAL, "may_decide": True, "cannot_approve": "a_later_reason"})[0]
    assert "Nobody can approve this as things are now: a_later_reason. It can only be denied." in invoke(*look).stderr


def test_the_warnings_of_a_policy_in_force(cli_sdk, send):  # noqa: F811
    warning = {"code": "secret_unreadable", "field": "secrets", "message": "secrets: crm-key cannot be read", "secrets": ["crm-key"]}
    status = {"workflow": "contain", "state": "ready", "warnings": [warning]}
    send.return_value = pages(status)[0]
    result = invoke("status", "get", "contain")
    assert result.exit_code == 0 and json.loads(result.stdout) == status
    assert result.stderr == "Warning: secrets: crm-key cannot be read\n"


def test_a_refusal_names_its_exact_cause(cli_sdk, sdk, send):  # noqa: F811
    send.return_value = refusal(
        422, "unprocessable", reason_code="GRANT_EXCEEDED", field="shared_connections.crm", detail_code="connection_not_granted",
    )
    with pytest.raises(WorkflowsError) as refused:
        sdk.start_run(workflow="contain", inputs={}, idempotency_key="k")
    assert refused.value.detail_code == "connection_not_granted"
    said = json.loads(invoke("status", "get", "contain").stderr.splitlines()[-1])
    assert said["reason_code"] == "GRANT_EXCEEDED" and said["detail_code"] == "connection_not_granted"


def test_a_start_of_another_workflow_is_refused(sdk, send):  # noqa: F811
    receipt = {"run_id": ID, "state": "active", "revision": "1", "outcome": "started", "workflow": "contain"}
    send.return_value = 202, canonical(receipt)
    assert sdk.start_run(workflow="contain", inputs={}, idempotency_key="k") == receipt
    with pytest.raises(WorkflowsError, match="outcome_unknown"):
        sdk.start_run(workflow="other", inputs={}, idempotency_key="k")


def test_the_repair_of_a_release(cli_sdk, send):  # noqa: F811
    live = {**_release(), "state": "blocked", "blockers": ["stale_references"], "remedy": "restore_record", **SECRET}
    for look in (("get", "--release-sha256", live["release_sha256"]), ("current", "--workflow", "demo")):
        send.return_value = pages(live)[0]
        result = invoke("release", *look)
        assert json.loads(result.stdout) == live and "demo: the Secret crm-key was removed" in result.stderr, result.stderr


def test_the_repairs_of_many_organizations(cli_sdk, send):  # noqa: F811
    broken = {**BLOCKED, "remedy": "restore_record", **SECRET}
    stop = {"stop_id": "00000000-0000-4000-8000-000000000009", "at_ms": 1, "reason": "wait", "scope": "workflow"}
    rows = [
        *({**broken, "oid": f"00000000-0000-4000-8000-00000000000{n}"} for n in (1, 2)),
        {"workflow": "other", "state": "blocked", "reason": "STOPPED", "stop": stop, "oid": "00000000-0000-4000-8000-000000000003"},
    ]
    send.return_value = pages({"items": rows, "asked": 3, "not_allowed": [], "not_allowed_count": 0})[0]
    said = invoke("fleet", "status").stderr
    repair = "contain in 2 organizations: the Secret crm-key was removed, was disabled or cannot be read. Restore it or enable it.\n"
    assert said.count(repair) == 1 and 0 < said.index("other is stopped") + 1 < said.index(repair), said


def test_many_repairs_in_a_list():
    from limacharlie.commands._workflow_review import repair_lines

    orgs = [{**BLOCKED, "remedy": "restore_record", **SECRET, "oid": str(n)} for n in range(3)]
    assert repair_lines(orgs)[0].startswith("contain in 3 organizations: the Secret crm-key was removed")
    many = [{**BLOCKED, "workflow": f"w{n}", "remedy": "save_policy"} for n in range(25)]
    lines = repair_lines(many)
    assert len(lines) == 21 and lines[-1].startswith("5 more need a repair")
    assert len(repair_lines(many[:20])) == 20


CRM = {"kind": "secret", "name": "crm-key"}


@pytest.mark.parametrize("renewed, said", [
    ({"records": [CRM]}, "made again because the Secret crm-key changed"),
    ({"records": [CRM, {"kind": "connection", "name": "crm", "child": "lookup"}, {"kind": "ai_agent", "name": "triage"}]},
     "made again because the Secret crm-key, the connection crm of the child workflow lookup and the AI agent triage changed"),
    ({"records": [CRM], "more": 2}, "made again because the Secret crm-key and at least 2 more changed"),
    ({"records": [{**CRM, "name": f"s{n}"} for n in range(7)], "more": 1},
     "the Secret s3, the Secret s4 and at least 3 more changed"),
    ({"more": 1}, "made again because at least 1 record changed"),
    ({"more": 4}, "made again because at least 4 records changed"),
    ({}, "made again because a record that it uses changed"),
    # A record of a later kind, and a name that would change the terminal.
    ({"records": [{"kind": "table_view", "name": "a\u202eb"}]}, "because the table_view a\\U0000202Eb changed"),
])
def test_a_review_although_nobody_saved(cli_sdk, send, renewed, said):  # noqa: F811
    target = {**TARGET, "review": "awaiting_review", "can_review": True, "renewed": renewed}
    send.return_value = pages(target)[0]
    shown = invoke("review", "target", "--release-sha256", target["release_sha256"])
    assert json.loads(shown.stdout) == target
    assert "Nobody saved the policy for this release. It was " in shown.stderr and f"{said}\n" in shown.stderr, shown.stderr
    status = {"workflow": "contain", "state": "awaiting_review", "reason": "REVIEW_REQUIRED", "renewed": renewed}
    send.return_value = pages(status)[0]
    shown = invoke("status", "get", "contain")
    assert json.loads(shown.stdout) == status
    assert "contain waits for a review: its release was made again because" in shown.stderr and f"{said}.\n" in shown.stderr


def test_the_releases_of_a_list_that_nobody_saved(cli_sdk, send):  # noqa: F811
    known = {k: v for k, v in _release().items() if k not in ("state", "policy", "policy_etag")}
    rows = [
        {**known, "release_sha256": f"{n}" * 64, "review": "awaiting_review", "can_review": True, "frozen_ms": 1} for n in (1, 2)
    ]
    rows[0]["renewed"] = {"records": [CRM]}
    send.return_value = pages({"items": rows})[0]
    shown = invoke("review", "list")
    assert shown.exit_code == 0 and json.loads(shown.stdout)["items"] == rows, shown.stderr
    assert shown.stderr.splitlines() == [
        f"Release {'1' * 64} of {rows[0]['workflow']} was made again because the Secret crm-key changed, and waits for a review.",
    ]


def test_the_releases_of_the_history_that_nobody_saved(cli_sdk, send):  # noqa: F811
    renewed = [
        {"review": "awaiting_review", "renewed": {"records": [CRM]}}, {"review": "approved", "renewed": {"more": 1}},
        {"review": "approved"}, {"renewed": {}},  # The last one needed no review.
    ]
    rows = [
        {"release_sha256": f"{n}" * 64, "package_sha256": ID, "profile": "default", "selected_ms": 9 - n, "author": "ana",
         "policy": {"package_sha256": ID, "profile": "default"}, "live": n == 1, **more} for n, more in enumerate(renewed, 1)
    ]
    send.return_value = pages({"workflow": "contain", "items": rows})[0]
    shown = invoke("history", "contain")
    assert shown.exit_code == 0 and json.loads(shown.stdout)["items"] == rows, shown.stderr
    assert shown.stderr.splitlines() == [
        f"Release {'1' * 64} was made again because the Secret crm-key changed, and waits for a review.",
        f"Release {'2' * 64} was made again because at least 1 record changed.",
        f"Release {'4' * 64} was made again because a record that it uses changed.",
    ]


def test_a_changed_record_in_many_organizations(cli_sdk, send):  # noqa: F811
    waits = {"workflow": "contain", "state": "awaiting_review", "reason": "REVIEW_REQUIRED", "renewed": {"records": [CRM]}}
    rows = [
        *({**waits, "oid": f"00000000-0000-4000-8000-00000000000{n}"} for n in (1, 2)),
        {**waits, "oid": "00000000-0000-4000-8000-000000000003", "renewed": {"records": [CRM], "more": 2}},
    ]
    send.return_value = pages({"items": rows, "asked": 3, "not_allowed": [], "not_allowed_count": 0})[0]
    said = invoke("fleet", "status").stderr
    assert "contain waits for a review in 2 organizations: its release was made again because the Secret crm-key changed.\n" in said
    assert "contain waits for a review: its release was made again because the Secret crm-key and at least 2 more changed.\n" in said


@pytest.mark.parametrize("review, can_review, told", [
    ("awaiting_review", False, True), ("awaiting_review", True, False), ("approved", False, False),
])
def test_a_release_that_the_caller_cannot_approve(cli_sdk, send, review, can_review, told):  # noqa: F811
    target = {**TARGET, "review": review, "can_review": can_review, "renewed": {"records": [CRM]}}
    send.return_value = pages(target)[0]
    shown = invoke("review", "target", "--release-sha256", target["release_sha256"])
    first = shown.stderr.splitlines()[0]
    assert first.startswith("You cannot approve this release") is told, shown.stderr
    assert (f"workflow status get {target['workflow']} " in first) is told, shown.stderr


def test_the_workflows_whose_policy_expired(cli_sdk, send):  # noqa: F811
    gone = {"workflow": "contain", "state": "disabled", "disabled_because": "expired", "expired_at_ms": 7}
    send.return_value = pages({"items": [gone], "cursor": "c"})[0]
    result = invoke("status", "list", "--expired")
    assert result.exit_code == 0 and json.loads(result.stdout)["items"] == [gone]
    assert asked(send) == [{"expired": True}]
    send.return_value = pages({"items": [gone, {"workflow": "other", "state": "ready"}]})[0]
    result = invoke("status", "list", "--expired")
    assert result.exit_code != 0 and "invalid_response" in result.stderr, result.stderr
    assert invoke("status", "list").exit_code == 0


def test_a_refused_start_says_what_helps(sdk, cli_sdk, send, tmp_path):  # noqa: F811
    said = "The Secret `crm-key` was removed, was disabled or cannot be read. Restore it or enable it."
    send.return_value = refusal(
        409, "conflict", reason_code="STALE_REFERENCES", field="connections.crm", message=said, remedy="restore_record",
        stale_reference={"kind": "secret", "name": "crm-key"},
    )
    (tmp_path / "input.json").write_text("{}")
    result = invoke("run", "start", "contain", "--input-file", str(tmp_path / "input.json"), "--idempotency-key", "k")
    error = json.loads(result.stderr.splitlines()[-1])
    assert result.exit_code == 4 and (error["remedy"], error["message"]) == ("restore_record", said)
    assert "cannot_decide" not in error and error["stale_reference"] == {"kind": "secret", "name": "crm-key"}
    with pytest.raises(WorkflowsError) as refused:
        sdk.get_activation_status(workflow="contain")
    assert refused.value.stale_reference == {"kind": "secret", "name": "crm-key"}


def test_a_person_sees_the_remedy_of_a_refusal(capsys):
    from limacharlie.commands import workflow

    class Ctx:
        class obj:
            output_format = "table"

    real, workflow._at_a_terminal = workflow._at_a_terminal, lambda: True
    try:
        workflow._say_error(Ctx, {}, "no", {"error_code": "conflict", "remedy": "fix_child"})
        workflow._say_error(Ctx, {}, "no", {"remedy": "restore_record", "stale_reference": {"kind": "secret", "name": "crm-key"}})
        workflow._say_error(Ctx, {}, "no", {"error_code": "unprocessable", "version_because": "expired", "version_expired_at_ms": 1000})
    finally:
        workflow._at_a_terminal = real
    shown = capsys.readouterr().err
    assert "  Record: secret crm-key\n  Remedy: restore_record\n" in shown
    assert "  Remedy: fix_child\n" in shown and "  The saved version of the workflow expired at 1970-01-01 00:00:01 UTC\n" in shown
