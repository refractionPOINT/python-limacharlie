"""Plain Hive publication, rendering and optional review with synthetic records."""

import pytest
import yaml
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.commands._workflow_publish import request_key
from limacharlie.sdk.workflows import WorkflowsError, render
from limacharlie.workflow import package_sha256, profile_sha256
from limacharlie.workflow.contract import canonical, loads, sha256, validate
from tests.unit.test_sdk_workflows import ID, TARGET, _upload, directory, gateway, sdk, send


def invoke(*args, **kwargs):
    return CliRunner().invoke(cli, ["--output", "json", "workflow", *args], **kwargs)


def test_offline_render(directory, monkeypatch):
    monkeypatch.setattr(workflow, "Client", lambda **kw: pytest.fail("unexpected authentication"))
    profile = {"config": {"count": 0, "active": False, "note": "0308", "empty": {}}}
    profile_path = directory / "profile.json"
    profile_path.write_bytes(canonical(profile))
    grants = directory / "grants.json"
    grants.write_text('{"allow_manual":true,"require_review":true}')
    config = directory / "sync.yaml"
    pkg = package_sha256(directory)
    assert loads(invoke("package-sha256", "--project", str(directory)).output) == {
        "package_sha256": pkg
    }
    digest = profile_sha256(profile)
    assert loads(invoke("profile-sha256", "--file", str(profile_path)).output) == {
        "profile_sha256": digest
    }
    result = invoke(
        "render",
        "demo",
        "--project",
        str(directory),
        "--profile",
        "blue",
        "--profile-file",
        str(profile_path),
        "--policy-file",
        str(grants),
        "--out",
        str(config),
    )
    assert result.exit_code == 0, result.output
    assert loads(result.output) == {
        "package_sha256": pkg,
        "profile_sha256": digest,
        "diagnostics": [{
            "severity": "warning",
            "code": "config_invalid",
            "message": "profile: config does not fit schemas/config.json: /active is not a declared property",
        }],
    }
    records = yaml.safe_load(config.read_bytes())["hives"]
    assert set(records) == {"workflow", "workflow_policy"}
    draft, policy = [records[k]["demo"] for k in ("workflow", "workflow_policy")]
    assert draft["usr_mtd"] == policy["usr_mtd"] == {"enabled": True}
    validate("WorkflowRecord", draft["data"])
    validate("Policy", policy["data"])
    assert draft["data"]["profiles"] == {"blue": profile}
    assert draft["data"]["package_sha256"] == policy["data"]["package_sha256"] == pkg
    assert policy["data"]["profile"] == "blue"
    assert policy["data"]["profile_sha256"] == digest
    assert policy["data"]["require_review"] and policy["data"]["allow_manual"]
    for bad in ({"package_sha256": ID}, {"require_tests": True}, {"identity": "private"}):
        with pytest.raises(ValueError):
            render(directory, "demo", profile, policy=bad)
    with pytest.raises(ValueError, match="credential"):
        render(directory, "demo", {"config": {"password": "private"}})
    empty = render(directory, "demo", {})["hives"]["workflow_policy"]["demo"]["data"]
    assert set(empty) == {"version", "profile", "package_sha256", "profile_sha256"}
    assert package_sha256(directory) == pkg
    source = directory / "flow.py"
    source.write_bytes(source.read_bytes() + b"\r\n")
    assert package_sha256(directory) != pkg


@pytest.mark.parametrize("state,code", [("completed", 0), ("failed", 4)])
def test_publish_wait_and_targets(directory, sdk, gateway, monkeypatch, state, code):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    monkeypatch.setattr("limacharlie.sdk._workflow_packages.time.sleep", lambda delay: None)
    calls, replies, origin = gateway
    files, data, build, upload = _upload(origin, directory)
    package = package_sha256(directory)
    queued = {"build_id": "one", "state": "queued", "revision": "1", "package_sha256": package}
    terminal = dict(queued, state=state, revision="3")
    if state == "completed":
        terminal["artifact_sha256"] = ID
    replies.extend(
        [
            (200, dict(upload, targets=[TARGET])),
            *[(201, {})] * len(data),
            (202, queued),
            (200, dict(queued, state="building", revision="2")),
            (200, terminal),
        ]
    )
    result = CliRunner(mix_stderr=False).invoke(cli, [
        "--output", "json", "workflow", "publish", "--project", str(directory), "--target", TARGET, "--idempotency-key", "k",
    ])
    assert result.exit_code == code, result.stderr
    assert loads(result.stdout)["package_sha256"] == package
    assert ("Correct the project, then run the same command again" in result.stderr) is (state == "failed")
    # The key of the requests is that of the content: see test_workflow_publish_again.py.
    key = request_key("k", package, (TARGET,))
    assert loads(calls[0][2]) == {"targets": [TARGET], "files": files, "idempotency_key": key}
    # Both SDKs send compile_project sha256("compile/" + key) and create_upload the key itself.
    assert loads(calls[-3][2]) == dict(build, upload_id="up", idempotency_key=sha256(b"compile/" + key.encode()))
    assert calls[-1][0].endswith("/packages/builds/one")
    assert not replies


def test_a_failed_publish_says_why_in_a_terminal(directory, sdk, gateway, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    calls, replies, origin = gateway
    _, data, _, upload = _upload(origin, directory)
    flow = (directory / "flow.py").read_bytes()
    failed = {
        "build_id": "one", "state": "failed", "revision": "3", "package_sha256": package_sha256(directory),
        "diagnostics": [
            {"code": "case_failed", "severity": "error", "message": "The case expects another text", "pointer": "/suites/0"},
            {"code": "case_failed", "severity": "error", "message": "one\x1b[2J\nThe build passed", "hint": "two\r\x1b[1A", "pointer": "/a\x1b"},
            {"code": "config_invalid", "severity": "error", "message": "Not this", "span": {
                "path": "flow.py", "file_sha256": sha256(flow), "start_byte": 0, "end_byte": 4}},
        ],
    }
    publish = ("publish", "--project", str(directory), "--idempotency-key", "k")
    said = "/suites/0: error[case_failed]: The case expects another text"
    for output, shown in (("table", True), ("json", False)):
        replies.extend([(200, upload), *[(201, {})] * len(data), (202, failed)])
        result = CliRunner(mix_stderr=False).invoke(cli, ["--output", output, "workflow", *publish])
        assert result.exit_code == 4, result.output
        assert (said in result.stderr) is shown and ("flow.py:1:1: error[config_invalid]: Not this" in result.stderr) is shown
        # Also later, when nobody has the project any more: then without its line.
        replies.append((200, failed))
        result = CliRunner(mix_stderr=False).invoke(cli, ["--output", output, "workflow", "builds", "get", "--build-id", "one"])
        assert (said in result.stderr) is shown and ("flow.py:byte 0: error" in result.stderr) is shown
        # What the service says cannot move the cursor, or look like a line of the CLI.
        assert "\x1b" not in result.stderr and "\r" not in result.stderr and "\nThe build passed" not in result.stderr


def test_publish_receipt_only(directory, sdk, gateway, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    calls, replies, origin = gateway
    _, data, _, upload = _upload(origin, directory)
    queued = dict(build_id="one", state="queued", revision="1", package_sha256=package_sha256(directory))
    replies.extend([(200, upload), *[(201, {})] * len(data), (202, queued)])
    result = invoke("publish", "--project", str(directory), "--wait", "0", "--idempotency-key", "k")
    assert result.exit_code == 0 and loads(result.output) == queued
    assert calls[-1][0].endswith("/packages/compile")
    assert not replies


def test_publish_refuses_bad_target_or_digest(directory, sdk, send, monkeypatch):
    origin = "http://localhost:8081"
    monkeypatch.setenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", origin)
    _, _, _, upload = _upload(origin, directory)
    for bad in ([], ["invalid"], [TARGET, TARGET], [TARGET] * 2049):
        with pytest.raises(ValueError):
            sdk.publish(directory, targets=bad, idempotency_key="upload")
    send.assert_not_called()
    send.return_value = 200, canonical(upload)
    with pytest.raises(WorkflowsError, match="outcome_unknown"):
        sdk.publish(directory, targets=[TARGET], idempotency_key="upload")
    assert send.call_count == 1
    monkeypatch.setattr("limacharlie.sdk._workflow_packages._put", lambda *a: None)
    package = package_sha256(directory)
    for state, patch, error in [
        ("queued", {}, "unexpected_package"),
        ("queued", {"package_sha256": ID}, "unexpected_package"),
        ("completed", {"artifact_sha256": ID}, "unexpected_package"),
        ("completed", {"package_sha256": package}, "unexpected_artifact"),
    ]:
        send.side_effect = [
            (200, canonical(upload)),
            (202, canonical({"build_id": "one", "state": state, "revision": "3", **patch})),
        ]
        with pytest.raises(WorkflowsError, match=error):
            sdk.publish(directory, idempotency_key="upload", wait=0)
    # A state of a later service neither fails nor completes the build.
    monkeypatch.setattr("limacharlie.sdk._workflow_packages.time.sleep", lambda seconds: None)
    build = {"build_id": "one", "state": "a_later_state", "revision": "3", "package_sha256": package}
    done = {**build, "state": "completed", "artifact_sha256": ID}
    send.side_effect = [(200, canonical(upload)), (202, canonical(build))]
    assert sdk.publish(directory, idempotency_key="upload", wait=0)["state"] == "a_later_state"
    send.side_effect = [(200, canonical(upload)), (202, canonical(build)), (200, canonical(done))]
    assert sdk.publish(directory, idempotency_key="upload", wait=60)["state"] == "completed"


@pytest.mark.parametrize("decision,reviewer", [("approve", "apikey:other"), ("deny", "user:other")])
def test_approval_only_access(sdk, send, monkeypatch, decision, reviewer):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    target = dict(
        workflow="demo",
        release_sha256=ID,
        package_sha256=ID,
        proof_sha256=ID,
        revision="7",
        author="apikey:author",
        review="awaiting_review",
        can_review=True,
    )
    send.return_value = 200, canonical(target)
    args = ["--release-sha256", ID]
    assert loads(invoke("review", "target", *args).output) == target
    assert send.call_args.args[0].endswith("/reviews/target")
    response = dict(
        target,
        review="approved" if decision == "approve" else "denied",
        reviewer=reviewer,
        can_review=False,
        revision="8",
    )
    send.return_value = 200, canonical(response)
    result = invoke(
        "review",
        decision,
        *args,
        "--proof-sha256",
        ID,
        "--expected-revision",
        "7",
        "--idempotency-key",
        "one",
    )
    assert result.exit_code == 0 and loads(result.output) == response
    assert send.call_count == 2
    assert loads(send.call_args.args[2]) == dict(
        release_sha256=ID,
        decision=decision,
        proof_sha256=ID,
        expected_revision="7",
        idempotency_key="one",
    )
    result = invoke(
        "review",
        "approve",
        "--file",
        "-",
        input=canonical(dict(loads(send.call_args.args[2]), decision="deny")),
    )
    assert result.exit_code == 4 and send.call_count == 2
    for patch in ({"review": "awaiting_review"}, {"revision": "0"}, {"release_sha256": "b" * 64}):
        send.return_value = 200, canonical({**response, **patch})
        with pytest.raises(WorkflowsError, match="outcome_unknown"):
            sdk.add_review(
                release_sha256=ID, decision=decision, proof_sha256=ID,
                expected_revision="7", idempotency_key="one",
            )


# With 3 stored and 5 named, a stop makes 4.
@pytest.mark.parametrize("revision, stops, goes", [
    ("0", 0, 0), ("04", 0, 0), ("4", 1, 0), ("5", 1, 0), ("6", 1, 1), ("7", 1, 0), ("12", 1, 0),
])
def test_a_stop_with_an_old_revision(sdk, send, revision, stops, goes):
    """A denial and a revocation take effect whatever revision they name. An approval needs the current one"""
    target = dict(workflow="demo", release_sha256=ID, package_sha256=ID, proof_sha256=ID, author="apikey:author", can_review=False)
    review = dict(release_sha256=ID, proof_sha256=ID, expected_revision="5", idempotency_key="one")
    fence = dict(expected_generation="5", idempotency_key="one", reason="why")
    for call, answer, ok in (
        (lambda: sdk.add_review(decision="approve", **review), {**target, "review": "approved", "revision": revision}, goes),
        (lambda: sdk.add_review(decision="deny", **review), {**target, "review": "denied", "revision": revision}, stops),
        (lambda: sdk.add_review(decision="revoke", **review), {**target, "review": "revoked", "revision": revision}, stops),
        (
            lambda: sdk.revoke(selector="workflow", value="demo", **fence),
            {"revocation_id": ID, "generation": revision, "denied": True}, stops,
        ),
        (
            lambda: sdk.revoke(selector="workflow", value="demo", **fence),
            {"revocation_id": ID, "generation": revision, "denied": False}, 0,
        ),
        (
            lambda: sdk.clear_revocation(revocation_id=ID, **fence),
            {"revocation_id": ID, "generation": revision, "denied": False}, goes,
        ),
    ):
        send.return_value = 200, canonical(answer)
        if ok:
            assert call() == answer
        else:
            with pytest.raises(WorkflowsError, match="outcome_unknown"):
                call()


@pytest.mark.parametrize("patch, said", [
    ({}, f"The update of demo is not approved and waits since 1970-01-01 00:00:07 UTC. New starts use the release before it, release {'b' * 64}"),
    (
        {"state": "blocked", "reason": "GRANT_EXCEEDED", "lost_triggers": ["dr_rules", "webhook_secret"]},
        f"and the release before it cannot start either (GRANT_EXCEEDED): release {'b' * 64}",
    ),
])
def test_what_goes_on_while_an_update_waits(sdk, send, monkeypatch, patch, said):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)

    def status_of(*args):
        return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", "status", *args])

    standing = {"release_sha256": "b" * 64, "package_sha256": "c" * 64, "since_ms": 5000, "state": "ready", **patch}
    status = {
        "workflow": "demo", "state": "awaiting_review", "release_sha256": ID, "package_sha256": ID,
        "waiting_since_ms": 7000, "standing": standing,
    }
    send.return_value = 200, canonical(status)
    result = status_of("get", "--workflow", "demo")
    assert result.exit_code == 0, result.stderr
    assert loads(result.stdout) == status and said in result.stderr
    assert ("took these ways to start it away: dr_rules, webhook_secret" in result.stderr) == bool(patch)
    denied = {k: v for k, v in status.items() if k != "waiting_since_ms"} | {"state": "denied", "workflow": "other"}
    ready = {"workflow": "third", "state": "ready"}
    send.return_value = 200, canonical({"items": [status, denied, ready]})
    result = status_of("list")
    assert result.exit_code == 0 and "2 of these are updates that nobody approved" in result.stderr
    assert ("For 2 of them that release cannot start either" in result.stderr) == bool(patch)
    send.return_value = 200, canonical(ready)
    assert "approved" not in status_of("get", "--workflow", "third").stderr


def test_a_changed_record_is_said(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)

    def said(answer, *args):
        send.return_value = 200, canonical(answer)
        result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", *args])
        assert result.exit_code == 0 and loads(result.stdout) == answer, result.stderr
        return result.stderr

    cause = {
        "replaced_sha256": ID, "since_sha256": ID, "at_ms": 5000, "saved": False, "records_more": 1, "records": [
            {"kind": "connection", "name": "crm", "by": "uid", "by_label": "a@example.test\u202e", "at_ms": 4000,
             "fields": [{"field": "host", "before": "a.test", "after": "b.test"}]},
            {"kind": "ai_agent", "name": "triage", "child": "owner", "last_writer": True, "fields": [],
             "notes": ["Its questions go to another provider now."]},
        ],
    }
    changed = (
        "Changed since the last approval: the connection crm (host), by a@example.test\\U0000202E\n"
        "Changed since the last approval: the AI agent triage of the child workflow owner, last written by somebody unknown\n"
        "  Its questions go to another provider now.\n1 more records changed\n"
        "Nobody who changed one of these records can approve the release.\n"
    )
    status = {"workflow": "demo", "state": "awaiting_review", "release_sha256": ID, "package_sha256": ID, "cause": cause}
    assert said(status, "status", "get", "--workflow", "demo").endswith(changed)
    # Nobody has to do anything about a release that is ready.
    assert said({**status, "state": "ready"}, "status", "get", "--workflow", "demo") == ""
    target = {
        "workflow": "demo", "release_sha256": ID, "package_sha256": ID, "proof_sha256": ID, "revision": "1",
        "author": "someone", "review": "awaiting_review", "can_review": False, "cause": cause,
    }
    assert said(target, "review", "target", "--release-sha256", ID) == changed
    refused = {
        "workflow": "demo", "state": "blocked", "reason": "STALE_REFERENCES",
        "stale_reference": {"kind": "connection", "name": "crm"},
        "change_refusal": {"field": "connections.crm", "message": "The policy does not allow the host b.test."},
    }
    line = "demo cannot go on with the connection crm as it is now: The policy does not allow the host b.test.\n"
    assert said(refused, "status", "get", "--workflow", "demo") == line
    page = {"items": [refused, {"workflow": "other", "state": "ready"}]}
    assert said(page, "status", "list") == "1 of these cannot go on with a record that changed: see change_refusal\n"


def test_find_a_package_by_the_digest_that_a_workflow_names(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    refusal = {
        "error_code": "unavailable", "reason_code": "NOT_SUPPORTED",
        "message": "this region does not support find_package yet", "retryable": False,
    }
    send.return_value = 503, canonical(refusal)
    result = invoke("package", "find", "--package-sha256", ID)
    assert result.exit_code != 0 and "this region does not support find_package yet" in result.output
    assert send.call_args.args[0].endswith("/packages/find") and loads(send.call_args.args[2]) == {"package_sha256": ID}
    assert send.call_count == 1


def test_activation_status_and_typed_error(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    status = {"workflow": "demo", "state": "blocked", "reason": "PACKAGE_PENDING"}
    send.return_value = 200, canonical(status)
    result = invoke("status", "get", "--workflow", "demo")
    assert result.exit_code == 0 and loads(result.output) == status
    assert send.call_args.args[0].endswith("/activations/demo")
    send.return_value = 200, canonical({"items": [status], "cursor": "more"})
    assert loads(invoke("status", "list", "--limit", "1").output)["cursor"] == "more"
    assert loads(send.call_args.args[2]) == {"limit": 1}
    err = dict(
        error_code="unprocessable",
        reason_code="PROFILE_MISMATCH",
        field="profile_sha256",
        retryable=False,
    )
    send.return_value = 422, canonical(err)
    policy = dict(version=3, package_sha256=ID, profile="default", profile_sha256=ID)
    result = invoke(
        "policy",
        "set",
        "demo",
        "--file",
        "-",
        "--etag",
        "0",
        "--expected-version",
        "",
        input=canonical(policy),
    )
    assert result.exit_code == 4 and loads(result.output).items() >= err.items()
    assert send.call_count == 3


def test_policy_refusal_is_never_retried(sdk, send):
    send.return_value = 409, canonical(
        dict(error_code="conflict", reason_code="PACKAGE_PENDING", retryable=True)
    )
    policy = dict(version=3, package_sha256=ID, profile="default", profile_sha256=profile_sha256({}))
    with pytest.raises(WorkflowsError) as refused:
        sdk.save_policy("demo", policy, etag="0", expected_version="")
    assert refused.value.reason_code == "PACKAGE_PENDING"
    send.assert_called_once()


def test_package_sha256_shared_fixture():
    # The Go SDK's tests hold the same project, byte for byte, and assert the
    # same digest, so both SDKs name a package identically.
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures" / "workflows" / "package"
    assert package_sha256(fixture) == "d5a70bcf8a8113e0c49fb1d8b829835472550816044e8195545a9276ca021639"
