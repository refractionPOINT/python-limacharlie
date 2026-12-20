"""Offline Workflows gateway tests. No cloud, credentials or live operator actions."""

import base64
import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import workflow
from limacharlie.sdk import _workflow_http as http
from limacharlie.sdk._workflow_packages import _upload_data
from limacharlie.sdk._workflow_wire import _verify
from limacharlie.sdk.configs import Configs
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import Workflows, WorkflowsError, webhook_headers
from limacharlie.workflow.contract import CATALOG, ROUTES, canonical, loads, sha256
from tests.unit.test_workflow_project import ARTIFACT, BUNDLE

OID = "00000000-0000-4000-8000-000000000001"
TARGET = "00000000-0000-4000-8000-000000000002"
ID = "a" * 64
AT = {"step_id": "decision", "attempt": 1, "path": [{"scope": "batch", "key": "x"}]}
FUTURE = 4102444800000
RECEIPT = {
    "artifact_sha256": ARTIFACT,
    "release_sha256": ID,
    "revision": "1",
    "state": "accepted",
    "run_id": ID,
}


@pytest.fixture
def sdk(monkeypatch):
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    return Workflows(Organization(Client(oid=OID, jwt="test-only", is_retry_quota_errors=True)))


@pytest.fixture
def send(monkeypatch):
    sender = Mock()
    monkeypatch.setattr(http, "_http", sender)
    return sender


def _receipt(hive="workflow"):
    return {
        "record_id": {
            "hive": {"name": hive, "partition": OID},
            "name": "demo",
            "guid": "record-guid",
        },
        "etag": "committed-etag",
        "write_version": "committed-version",
    }


def _release():
    policy = {
        "version": 2,
        "require_review": True,
        "require_tests": False,
        "operations": [],
        "paused": False,
        "targets": {},
        "allow_manual": False,
        "max_active": 0,
        "bindings_sha256": ID,
        "approved_artifact_sha256": ARTIFACT,
    }
    # Opaque synthetic server identities. Clients must not derive these from policy.
    grants = "14a0409b0df5c86c60b9c0d6ede499fcf6530626395d949c96041c204ce6eab8"
    gates = "ae6146836946727000db498589fe923df1f010cc6c7ebd373943a562571f3d66"
    key = "91167f71e47c4be785f02675a8250d31b2c792940447aaa23b61aa105d661976"
    return {
        "workflow": "demo",
        "artifact_sha256": ARTIFACT,
        "bindings_sha256": ID,
        "grant_ceiling_sha256": grants,
        "gate_policy_sha256": gates,
        "release_sha256": key,
        "proof_sha256": ID,
        "state": "prepared",
        "revision": "2",
        "blockers": [],
        "policy": policy,
        "policy_etag": "p1",
    }


def test_surface():
    docs = (Path(__file__).parents[2] / "doc/cli/workflows.md").read_text()
    assert set(workflow._COMMANDS) == set(ROUTES)
    assert len(set(workflow._COMMANDS.values())) == len(ROUTES)
    for name, path in workflow._COMMANDS.items():
        route = ROUTES[name]
        grants = ", ".join(f"`{p}`" for p in route["permission"]) or "Webhook HMAC"
        assert (
            f"| `{path}` | `{name}` | `{route['request']}` | {route['success_status']} "
            f"`{route['response']}` | {grants} |"
        ) in docs
        command = workflow.group
        for part in path.split():
            command = command.commands[part]
        assert {p.name for p in command.params} >= {"file", "out"}
        assert all(grant in command.help for grant in ROUTES[name]["permission"])


def test_no_credentials_required_for_local_schema(monkeypatch):
    monkeypatch.setattr(
        workflow, "Client", lambda **kw: pytest.fail("local command attempted authentication")
    )
    result = CliRunner().invoke(cli, ["--output", "json", "workflow", "schema", "start_run"])
    assert result.exit_code == 0, result.output
    assert loads(result.output)["$ref"] == "#/$defs/StartRunRequest"


def test_hosted_suite_preserves_binding_inputs(sdk, send):
    send.return_value = (
        202,
        canonical({"state": "queued", "build_id": "tests", "revision": "1"}),
    )
    config = {"enabled": False, "threshold": 0, "labels": []}
    children = {"enrichment": "c" * 64}
    assert (
        sdk.test_package(
            artifact_sha256=ARTIFACT,
            config=config,
            children=children,
            idempotency_key="bound-test",
        )["state"]
        == "queued"
    )
    assert send.call_args.args[0].endswith(f"/packages/{ARTIFACT}/test")
    request = loads(send.call_args.args[2])
    assert request == {
        "config": config,
        "children": children,
        "idempotency_key": "bound-test",
    }
    assert "workflow_policy.get" in ROUTES["test_package"]["permission"]


def test_paging_and_routing(send, sdk):
    send.side_effect = [(200, b'{"items":[],"cursor":"one"}'), (200, b'{"items":[]}')]
    assert len(list(sdk.pages("list_events", run_id=ID, limit=5))) == 2
    url, method, raw, headers, *_ = send.call_args.args
    assert url == f"https://gateway.invalid/v1/workflows/{OID}/runs/{ID}/events"
    assert method == "POST" and loads(raw) == {"cursor": "one", "limit": 5}
    assert headers["Authorization"] == "Bearer test-only"
    send.side_effect = None
    send.return_value = (200, b'{"items":[],"cursor":"one"}')
    with pytest.raises(WorkflowsError):
        list(sdk.pages("list_runs", max_pages=1))
    with pytest.raises(WorkflowsError):
        list(sdk.pages("list_runs", max_pages=10))
    with pytest.raises(ValueError):
        list(sdk.pages("start_run"))


@pytest.mark.parametrize("bad", ["", "..", "a/b", "%2e", "a?b", "a\n", "a#b", "a@b"])
def test_invalid_route_never_sent(sdk, send, bad):
    with pytest.raises(ValueError):
        sdk.get_build(build_id=bad)
    send.assert_not_called()


@pytest.mark.parametrize(
    "result",
    [
        (202, b'{"malformed":true}'),
        (200, canonical(RECEIPT)),
        (202, b'{"run_id":"bogus",' + canonical(RECEIPT)[1:]),
        (202, canonical(dict(RECEIPT, run_id="b" * 64))),
        (502, b"private-body"),
        (401, b"private-body"),
        (429, b"private-body"),
        (504, b"private-body"),
        OSError("private-body"),
    ],
)
def test_never_retry_or_expose_body(sdk, send, result):
    send.side_effect = [result]
    with pytest.raises(WorkflowsError) as error:
        sdk.cancel_run(run_id=ID, expected_revision="5", idempotency_key="one")
    assert "private-body" not in str(error.value) and send.call_count == 1
    if not isinstance(result, tuple) or result[0] not in (401, 429):
        assert error.value.error_code == "outcome_unknown"


def test_explicit_consent_and_observation_echo(sdk, send):
    req = {
        "workflow": "demo",
        "release_sha256": ID,
        "at": AT,
        "inputs": {},
        "idempotency_key": "sample",
    }
    with pytest.raises(ValueError):
        sdk.preview_read(**req, consent=False)
    send.assert_not_called()
    sample = {
        "workflow": "demo",
        "release_sha256": ID,
        "artifact_sha256": ARTIFACT,
        "at": AT,
        "operation": "sensor.get@1",
        "fields": {"hostname": "sample"},
        "observed_at_ms": 3,
    }
    send.return_value = 200, canonical(sample)
    assert sdk.preview_read(**req, consent=True) == sample
    for change in [
        {"release_sha256": ARTIFACT},
        {"at": dict(AT, attempt=2)},
        {"fields": {"x": {}}},
    ]:
        send.return_value = 200, canonical(dict(sample, **change))
        with pytest.raises(WorkflowsError):
            sdk.preview_read(**req, consent=True)


def test_inspection_denial_and_expiry(sdk, send):
    for reason in ["inspection_disabled", "inspection_expired", "authorization_revoked", "private"]:
        send.return_value = 403, canonical({"error": "forbidden", "reason_code": reason})
        with pytest.raises(WorkflowsError) as e:
            sdk.inspect_run(run_id=ID)
        assert e.value.reason_code == (None if reason == "private" else reason)
        with pytest.raises(WorkflowsError) as e:
            sdk.get_run(run_id=ID)
        assert e.value.reason_code is None
    send.return_value = (
        200,
        canonical(
            {
                "workflow": "demo",
                "run_id": ID,
                "artifact_sha256": ARTIFACT,
                "expires_at_ms": 1,
                "fields": {"message": "private"},
            }
        ),
    )
    with pytest.raises(WorkflowsError) as e:
        sdk.inspect_run(run_id=ID)
    assert "private" not in str(e.value)


def test_budget_read_scope_and_configured_zero(sdk, send):
    budget = {"revision": "0", "period": "2026-12", "limit": "0", "used": "4"}
    send.return_value = 200, canonical(budget)
    assert sdk.get_run_budget(period="2026-12") == budget
    assert send.call_args.args[:3] == (
        f"https://gateway.invalid/v1/workflows/{OID}/budgets?period=2026-12",
        "GET",
        None,
    )
    with pytest.raises(WorkflowsError):
        sdk.get_run_budget(period="2026-12", workflow="demo")
    send.return_value = 200, canonical(dict(budget, workflow="demo", revision="1"))
    assert (
        sdk.set_run_budget(
            period="2026-12",
            workflow="demo",
            expected_revision="0",
            limit="0",
            idempotency_key="cap",
        )["revision"]
        == "1"
    )
    with pytest.raises(ValueError):
        sdk.get_run_budget(period="2026-13")


def test_candidate_never_writes_metadata_or_policy(sdk, send):
    send.return_value = (200, canonical(_receipt()))
    profiles = {"default": {"config": {"check": False}, "targets": {"other": TARGET}}}
    sdk.save_workflow("demo", ARTIFACT, profiles, etag="0", expected_version="")
    assert send.call_count == 1
    path, _, body, *_ = send.call_args.args
    assert path.endswith(f"/hive/workflow/{OID}/demo/data")
    form = parse_qs(body.decode(), keep_blank_values=True)
    assert form["expected_version"] == [""]
    assert form.keys() == {"data", "etag", "expected_version"} and form["etag"][0].startswith(
        "create-only"
    )
    assert loads(form["data"][0]) == {
        "version": 2,
        "profiles": profiles,
        "candidate_artifact_sha256": ARTIFACT,
    }
    for bad in [
        {"identity": "x"},
        {"config": {"secret": "x"}},
        {"targets": {"here": OID}},
        {"config": {"nested": [{"x": "hive://secret/deny"}]}},
        {"config": {"x": None}},
    ]:
        with pytest.raises(ValueError):
            sdk.save_workflow(
                "demo", ARTIFACT, {"default": bad}, etag="1", expected_version="previous-version"
            )
    with pytest.raises(ValueError):
        sdk.set_resource("workflow_policy", "demo", {}, etag="0")
    assert send.call_count == 1


def test_prepare_and_pin_with_fresh_etag(sdk, send):
    prepared = _release()
    proposal = {
        k: v
        for k, v in prepared["policy"].items()
        if k not in ("version", "approved_artifact_sha256", "bindings_sha256")
    }
    send.return_value = 200, canonical(prepared)
    assert (
        sdk.prepare_release(
            workflow="demo",
            artifact_sha256=ARTIFACT,
            profile="default",
            policy_etag="p1",
            proposed_policy=proposal,
            idempotency_key="prepare",
        )
        == prepared
    )
    assert send.call_count == 1
    assert loads(send.call_args.args[2])["proposed_policy"] == proposal
    with pytest.raises(ValueError):
        sdk.pin_policy(prepared, etag="wrong", expected_version="previous-version")
    assert send.call_count == 1
    send.return_value = 200, canonical(dict(prepared, state="ready"))
    with pytest.raises(WorkflowsError, match="release_conflict"):
        sdk.pin_policy(
            dict(prepared, policy=dict(prepared["policy"], allow_manual=True)),
            etag="p1",
            expected_version="previous-version",
        )
    assert send.call_count == 2 and send.call_args.args[1] == "GET"
    for change in [
        {"revision": "3"},
        {"state": "revoked"},
        {"proof_sha256": ARTIFACT},
        {"blockers": ["review_required"]},
    ]:
        send.return_value = 200, canonical({**prepared, "state": "ready", **change})
        with pytest.raises(WorkflowsError, match="release_conflict"):
            sdk.pin_policy(prepared, etag="p1", expected_version="previous-version")
    ready = dict(prepared, state="ready", policy_etag="old")
    send.side_effect = [
        (200, canonical(ready)),
        (409, b'{"error_code":"conflict","retryable":false}'),
    ]
    with pytest.raises(WorkflowsError, match="conflict"):
        sdk.pin_policy(prepared, etag="p1", expected_version="previous-version")
    assert send.call_count == 8
    path, method, body, *_ = send.call_args.args
    assert method == "POST" and path.endswith(f"/hive/workflow_policy/{OID}/demo/data")
    form = parse_qs(body.decode())
    assert form["etag"] == ["p1"] and loads(form["data"][0]) == prepared["policy"]


def test_webhook_exact_bytes_and_no_bearer(sdk, send):
    body = '{"flag":true}\r\n'.encode()
    headers = webhook_headers(b"s" * 32, OID, "demo", "event-1", body, timestamp=123)
    send.return_value = 202, canonical(RECEIPT)
    sdk.start_webhook_run(
        workflow="demo",
        id="event-1",
        timestamp="123",
        signature=headers["X-Workflow-Signature"],
        body=body.decode(),
    )
    assert send.call_args.args[2:4] == (body, headers)


def test_distribution_binds_both_principals(sdk, send):
    offer = {
        "transfer_id": ID,
        "source_oid": OID,
        "target_oid": TARGET,
        "state": "offered",
        "artifact_sha256": ARTIFACT,
        "expires_at_ms": FUTURE,
    }
    send.return_value = 202, canonical(offer)
    assert (
        sdk.export_package(artifact_sha256=ARTIFACT, target_oid=TARGET, idempotency_key="share")
        == offer
    )
    other = Workflows(Organization(Client(oid=TARGET, jwt="destination")))
    send.return_value = 202, canonical(dict(offer, state="queued"))
    other.import_package(
        source_oid=OID, artifact_sha256=ARTIFACT, transfer_id=ID, idempotency_key="receive"
    )
    assert send.call_args.args[3]["Authorization"] == "Bearer destination"
    for bad in [
        dict(offer, target_oid=OID),
        dict(offer, expires_at_ms=1),
        dict(offer, artifact_sha256=ID),
    ]:
        send.return_value = 202, canonical(bad)
        with pytest.raises(WorkflowsError):
            other.import_package(
                source_oid=OID, artifact_sha256=ARTIFACT, transfer_id=ID, idempotency_key="receive"
            )


def _upload(origin):
    files, data, build = _upload_data(BUNDLE, None)
    slots = [
        {
            "slot": str(i),
            "sha256": key,
            "size": len(data[key]),
            "url": f"{origin}/bucket/{key}?sig=private",
        }
        for i, key in enumerate(dict.fromkeys(f["sha256"] for f in files))
    ]
    return files, data, build, {"upload_id": "up", "expires_at_ms": FUTURE, "slots": slots}


def test_publish_real_put_transport(monkeypatch, sdk):
    calls = []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_PUT(self):
            calls.append(
                (self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"])))
            )
            self.send_response(201)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Server) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", origin)
        files, data, build, upload = _upload(origin)
        assert len(files) > len(upload["slots"]) and {f["kind"] for f in files} == {
            "source",
            "project",
            "tree",
            "pylock",
            "lock",
            "suite",
            "plan",
            "source_map",
        }
        assert data[build["source_tree_sha256"]] == canonical(BUNDLE["manifest"]["source"])
        posted = []

        def gateway(client, op, verb, path, body, **kwargs):
            posted.append(loads(body))
            if op == "create_upload":
                return upload
            assert op == "create_build"
            return {"state": "queued", "build_id": "build-1", "revision": "1"}

        monkeypatch.setattr("limacharlie.sdk.workflows._request", gateway)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            assert sdk.publish_package(BUNDLE, idempotency_key="publish")["state"] == "queued"
        finally:
            server.shutdown()
            thread.join()
    assert posted == [
        {"files": files, "idempotency_key": "publish"},
        dict(build, upload_id="up", idempotency_key="publish"),
    ]
    assert len(calls) == len(data)
    for (path, headers, raw), slot in zip(calls, upload["slots"]):
        assert "Authorization" not in headers and "Cookie" not in headers
        assert headers["x-goog-if-generation-match"] == "0"
        assert headers["Content-Length"] == str(slot["size"])
        assert path.endswith(slot["sha256"] + "?sig=private") and raw == data[slot["sha256"]]


@pytest.mark.parametrize(
    "url",
    [
        "https://bad.invalid/bucket/file",
        "https://store.invalid/bucket2/file",
        "https://store.invalid/bucket/../file",
        "https://store.invalid/bucket/%2e%2e/file",
        "http://store.invalid/bucket/file",
        "https://user@store.invalid/bucket/file",
        "https://store.invalid/bucket/file#",
        "http://127.0.0.1:9876/file",
    ],
)
def test_bad_late_slot_prevents_any_put(monkeypatch, sdk, send, url):
    monkeypatch.delenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", raising=False)
    monkeypatch.setenv("WORKFLOWS_UPLOAD_ORIGIN", "https://store.invalid")
    monkeypatch.setenv("WORKFLOWS_UPLOAD_BUCKET", "bucket")
    _, _, _, upload = _upload("https://store.invalid")
    upload["slots"][-1]["url"] = url
    send.return_value = 200, canonical(upload)
    with pytest.raises(WorkflowsError) as e:
        sdk.publish_package(BUNDLE, idempotency_key="publish")
    assert "private" not in str(e.value) and send.call_count == 1


def test_upload_correspondence_expiry_and_redirect(monkeypatch, sdk, send):
    origin = "http://localhost:8081"
    monkeypatch.setenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", origin)
    files, _, _, upload = _upload(origin)
    slots = upload["slots"]
    for bad in [
        dict(upload, expires_at_ms=1),
        dict(upload, slots=slots[:-1]),
        dict(upload, slots=slots[::-1]),
        dict(upload, slots=[dict(slots[0], size=1000), *slots[1:]]),
    ]:
        with pytest.raises(ValueError):
            _verify("create_upload", OID, {"files": files}, bad)
    send.side_effect = [(200, canonical(upload)), (307, b"private")]
    with pytest.raises(WorkflowsError, match="upload_refused"):
        sdk.publish_package(BUNDLE, idempotency_key="once")
    assert send.call_count == 2
    with pytest.raises(ValueError):
        sdk.create_upload(files=[files[0], dict(files[0], size=0)], idempotency_key="invalid")
    assert send.call_count == 2


def test_package_and_evidence_reassembly(sdk, send):
    def gateway(url, method, body, *args):
        if "/blobs/" in url:
            digest = url.split("/")[-1]
            value = BUNDLE["blobs"][digest]
            return 200, canonical(
                {
                    "artifact_sha256": ARTIFACT,
                    "sha256": digest,
                    "size": len(base64.b64decode(value)),
                    "offset": 0,
                    "data": value,
                    "eof": True,
                }
            )
        return 200, canonical(
            {"artifact_sha256": ARTIFACT, "manifest": BUNDLE["manifest"], "provenance_sha256": ID}
        )

    send.side_effect = gateway
    assert sdk.download_package(ARTIFACT) == BUNDLE
    status = {"export_id": ID, "evidence_id": ID, "state": "ready", "expires_at_ms": FUTURE}
    raw = b"x" * (CATALOG["limits"]["chunk_bytes"] + 1)
    chunk = {
        "export_id": ID,
        "evidence_id": ID,
        "expires_at_ms": FUTURE,
        "sha256": sha256(raw),
        "offset": 0,
        "size": len(raw),
        "data": base64.b64encode(raw[:-1]).decode(),
        "eof": False,
    }
    last = dict(chunk, offset=len(raw) - 1, data="eA==", eof=True)
    for changed in [
        {"data": "eQ=="},
        {"offset": 55},
        {"sha256": ID},
        {"expires_at_ms": FUTURE - 1},
        {"evidence_id": ARTIFACT},
        {},
    ]:
        send.side_effect = [
            (200, canonical(status)),
            (200, canonical(chunk)),
            (200, canonical(dict(last, **changed))),
        ]
        if changed:
            with pytest.raises((WorkflowsError, ValueError)):
                sdk.download_evidence(ID)
        else:
            assert sdk.download_evidence(ID) == raw


def test_cli_file_and_explicit_args(monkeypatch, sdk, send):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    send.return_value = 202, canonical(RECEIPT)
    args = [
        "--output",
        "json",
        "workflow",
        "run",
        "start",
        "--workflow",
        "demo",
        "--inputs-file",
        "-",
        "--idempotency-key",
        "request-1",
    ]
    result = CliRunner().invoke(cli, args, input='{"flag":false}')
    assert result.exit_code == 0, result.output
    assert loads(result.output) == RECEIPT
    assert loads(send.call_args.args[2]) == {
        "inputs": {"flag": False},
        "workflow": "demo",
        "idempotency_key": "request-1",
    }
    for raw in ['{"flag":true,"flag":false}', '{"flag":1e99}']:
        assert CliRunner().invoke(cli, args, input=raw).exit_code == 4
    result = CliRunner().invoke(
        cli,
        ["workflow", "run", "get", "--file", "-", "--run-id", ID],
        input=json.dumps({"run_id": ID}),
    )
    assert result.exit_code == 4
    assert send.call_count == 1


def test_hive_stale_cas_is_a_conflict(sdk, send):
    send.return_value = 400, canonical({"error": "lc_error_code:ETAG_MISMATCH - private"})
    with pytest.raises(WorkflowsError) as error:
        sdk.save_workflow("demo", ARTIFACT, {}, etag="p1", expected_version="previous-version")
    assert error.value.status_code == 409 and error.value.error_code == "conflict"
    assert "private" not in str(error.value)
    assert send.call_count == 1


def test_wait_deadline_and_resume_handle(sdk, send, monkeypatch):
    receipt = {"state": "queued", "revision": "1", "build_id": ID}
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 1, 1, 2, 2]
    monkeypatch.setattr(workflow, "time", clock)
    send.return_value = 200, canonical(receipt)
    out = workflow._wait(sdk, receipt, 2, ARTIFACT)
    assert out["ok"] is False and out["reason"] == "wait_timeout" and out["build_id"] == ID
    assert send.call_count == 1 and send.call_args.args[5] == 1
    with pytest.raises(WorkflowsError, match="unexpected_artifact"):
        workflow._wait(sdk, dict(receipt, state="completed", artifact_sha256=ID), 0, ARTIFACT)


@pytest.fixture
def gateway(sdk, monkeypatch):
    """A loopback-only HTTP peer. A None reply closes after reading the entire request."""
    calls = []
    replies = []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_call(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.path, self.headers, body))
            reply = replies.pop(0) if replies else (500, {})
            if reply is None:
                return
            status, data = reply
            self.send_response(status)
            if status == 302:
                self.send_header("Location", origin + "/redirect-target")
            self.end_headers()
            self.wfile.write(canonical(data))

        do_GET = do_POST = do_PUT = handle_call

    with HTTPServer(("127.0.0.1", 0), Server) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(http.api, "ROOT_URL", origin)
        monkeypatch.setenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", origin)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield calls, replies, origin
        finally:
            server.shutdown()
            thread.join()


def test_hive_and_selected_sync_reject_redirects(sdk, gateway):
    calls, replies, _ = gateway
    configs = Configs(sdk._org)
    selected = {"workflow": True}
    for index, action in enumerate(
        (
            lambda: sdk.get_record("workflow", "demo"),
            lambda: sdk.list_records("workflow"),
            lambda: configs.fetch(sync_hives=selected),
            lambda: configs.push({"hives": {"workflow": {}}}, sync_hives=selected),
        ),
        start=1,
    ):
        replies.append((302, {}))
        with pytest.raises(WorkflowsError) as err:
            action()
        assert err.value.status_code == 302
        assert len(calls) == index and calls[-1][0] != "/redirect-target"
        assert calls[-1][1]["Authorization"] == "Bearer test-only"


def test_hive_get_page_and_refresh(sdk, gateway, monkeypatch):
    calls, replies, _ = gateway
    client = sdk._org.client
    refresh = Mock(side_effect=lambda: setattr(client, "_jwt", "new"))
    monkeypatch.setattr(client, "refresh_jwt", refresh)
    record = {"data": {"version": 2}, "usr_mtd": {"enabled": False}, "sys_mtd": {"etag": "p1"}}
    replies.extend(
        [(401, {}), (200, record), (200, {"records": {"demo": record}, "next_cursor": "n"})]
    )
    assert sdk.get_record("workflow", "demo") == record
    assert sdk.list_records("workflow", limit=2, cursor="a&b") == {
        "records": {"demo": record},
        "cursor": "n",
    }
    assert [entry[1]["Authorization"] for entry in calls] == [
        "Bearer test-only",
        "Bearer new",
        "Bearer new",
    ]
    assert calls[0][0] == calls[1][0] == f"/v1/hive/workflow/{OID}/demo/data"
    assert calls[2][0] == f"/v1/hive/workflow/{OID}?limit=2&cursor=a%26b"
    refresh.assert_called_once_with()


@pytest.mark.parametrize("second", [200, 401, 429, 504, None])
def test_sync_refresh_keeps_form_and_header_together(sdk, gateway, second):
    calls, replies, _ = gateway
    refresh = Mock(side_effect=lambda client: setattr(client, "_jwt", "fresh+token"))
    sdk._org.client._on_refresh_auth = refresh
    configs = Configs(sdk._org)
    replies.extend([(401, {}), (second, {"data": {"ops": []}}) if second else None])

    def push():
        return configs.push({"hives": {"workflow": {}}}, sync_hives={"workflow": True})

    if second == 200:
        assert push() == ([], [])
    else:
        with pytest.raises(WorkflowsError) as err:
            push()
        assert err.value.status_code == second
    refresh.assert_called_once_with(sdk._org.client)
    assert len(calls) == 2
    forms = []
    for (path, headers, body), jwt in zip(calls, ["test-only", "fresh+token"]):
        assert path == "/v1/extension/request/ext-infrastructure"
        assert headers["Authorization"] == "Bearer " + jwt
        fields = parse_qs(body.decode())
        assert fields.pop("impersonator_jwt") == [jwt]
        forms.append(fields)
    assert forms[0] == forms[1]


def test_authenticated_mutation_and_hmac_webhook(sdk, gateway):
    calls, replies, _ = gateway
    refresh = Mock(side_effect=lambda client: setattr(client, "_jwt", "fresh"))
    sdk._org.client._on_refresh_auth = refresh
    replies.extend([(401, {}), (401, {}), (401, {})])
    with pytest.raises(WorkflowsError, match="unauthorized"):
        sdk.cancel_run(run_id=ID, expected_revision="5", idempotency_key="one")
    assert len(calls) == 2 and calls[0][2] == calls[1][2]
    assert calls[1][1]["Authorization"] == "Bearer fresh"
    signature = webhook_headers(b"s" * 32, OID, "demo", "event", b"{}", timestamp=123)
    with pytest.raises(WorkflowsError, match="unauthorized"):
        sdk.start_webhook_run(
            workflow="demo",
            id="event",
            timestamp="123",
            signature=signature["X-Workflow-Signature"],
            body="{}",
        )
    assert len(calls) == 3 and "Authorization" not in calls[-1][1]
    refresh.assert_called_once()


def test_connect_failure_before_mutation_is_unavailable(sdk, monkeypatch):
    connect = Mock(side_effect=ConnectionRefusedError("private"))
    monkeypatch.setattr(http.http.client.HTTPSConnection, "connect", connect)
    with pytest.raises(WorkflowsError, match="unavailable") as err:
        sdk.cancel_run(run_id=ID, expected_revision="5", idempotency_key="one")
    assert "private" not in str(err.value)
    connect.assert_called_once()


def test_resume_interrupted_publish(sdk, gateway):
    calls, replies, origin = gateway
    files, data, build, upload = _upload(origin)
    # First slot committed, then a refused second slot. Only the caller resumes.
    replies.extend([(200, upload), (201, {}), (409, {})])
    with pytest.raises(WorkflowsError, match="upload_refused"):
        sdk.publish_package(BUNDLE, idempotency_key="publish")
    assert len(calls) == 3
    queued = {"state": "queued", "build_id": "build-1", "revision": "1"}
    replies.extend([(200, upload), (412, {})] + [(201, {})] * (len(data) - 1) + [(202, queued)])
    assert sdk.publish_package(BUNDLE, idempotency_key="publish") == queued
    assert not replies
    assert calls[0][2] == calls[3][2] == canonical({"files": files, "idempotency_key": "publish"})
    for (path, headers, body), slot in zip(calls[4:-1], upload["slots"], strict=True):
        assert origin + path == slot["url"] and body == data[slot["sha256"]]
        assert "Authorization" not in headers
        assert headers["x-goog-if-generation-match"] == "0"
    assert calls[-1][0].endswith("/packages/builds")
    assert loads(calls[-1][2]) == dict(build, upload_id="up", idempotency_key="publish")


def test_upload_timeout_scales_and_stops_at_expiry(send, monkeypatch):
    monkeypatch.setenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", "http://localhost:8080")
    monkeypatch.setattr(http, "time", Mock(time=lambda: 1000))
    send.return_value = (204, b"")
    url = "http://localhost:8080/blob"
    for length, expiry, timeout in [(0, 2000, 60), (1 << 20, 2000, 64), (1 << 20, 1010, 10)]:
        http._put(url, bytes(length), expiry * 1000)
        assert send.call_args.args[5] == timeout
    with pytest.raises(WorkflowsError, match="upload_expired"):
        http._put(url, b"", 1000000)
    assert send.call_count == 3


def test_release_identity_is_server_supplied(sdk, send):
    # The engine also binds private workflow and child identities. The SDK
    # checks the echoed ID and approved pair without reconstructing the hash.
    opaque = dict(_release(), release_sha256="b" * 64)
    send.return_value = 200, canonical(opaque)
    assert sdk.get_release(release_sha256=opaque["release_sha256"]) == opaque
    for bad in [_release(), dict(opaque, bindings_sha256="c" * 64)]:
        send.return_value = 200, canonical(bad)
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.get_release(release_sha256=opaque["release_sha256"])


def test_hive_authoring_fields_round_trip(sdk, send):
    # legion_config_hive ec202377 TestWorkflowAuthoringFieldClassification
    fields = {
        "max_tokens": 1024,
        "maxOutputTokens": 4096,
        "token_limit": 8000,
        "tokens": 0,
        "oauth_enabled": False,
        "require_auth_token": True,
        "cookie_consent": True,
        "session_timeout": 30,
        "secret_rotation": {"enabled": True},
        "token_count": 12,
        "token_ttl": 30,
        "token_length": 16,
        "token_expires_in": 60,
        "password": "",
        "nested": {"tokens": [], "client_secret": {}},
        "author": "synthetic",
        "monkey": "label",
        "sessionTimeout": 30,
        "APIKeyCount": 2,
    }
    send.return_value = 200, canonical(_receipt())
    sdk.save_workflow(
        "demo", ARTIFACT, {"default": {"config": fields}}, etag="0", expected_version=""
    )
    form = parse_qs(send.call_args.args[2].decode())
    assert canonical(loads(form["data"][0])["profiles"]["default"]["config"]) == canonical(fields)
    data = {"kind": "template", "content": json.dumps(fields)}
    sdk.set_resource("workflow_library", "demo", data, etag="0")
    assert loads(parse_qs(send.call_args.args[2].decode())["data"][0]) == data


@pytest.mark.parametrize(
    "field",
    [
        {"access_token": 42},
        {"client_secret": 42},
        {"db_password": 42},
        {"x-api-key": 42},
        {"password": False},
        {"password": {"value": 42}},
        {"passwords": [42]},
        {"tokens": [42]},
        {"PassWord": "synthetic"},
        {"client_SeCrEt": 42},
        {"ACCESS_TOKEN": 42},
        {"accessToken": 42},
        {"clientSecret": 42},
        {"APIKey": 42},
        {"privateKey": 42},
        {"token_count": "synthetic"},
        {"oauth_enabled": "synthetic"},
        {"max_tokens": "synthetic"},
        {"secret_rotation": {"value": "synthetic"}},
        {"client_secret": [{"value": "synthetic"}]},
        {"safe": "hive://secret/fixture"},
        {"safe": "https://example.invalid/?sig=synthetic"},
        {"safe": "link?%74oken=synthetic"},
        {"access_token": 0},
        {"max_tokens": True},
        {"secret_rotation": [{"a": ""}, {"b": "synthetic"}]},
    ],
)
def test_hive_authoring_credentials_rejected_before_send(sdk, send, field):
    from limacharlie.errors import ValidationError

    with pytest.raises(ValueError, match="credential"):
        sdk.save_workflow(
            "demo", ARTIFACT, {"default": {"config": field}}, etag="0", expected_version=""
        )
    data = {"kind": "template", "content": json.dumps(field)}
    with pytest.raises(ValueError, match="credential"):
        sdk.set_resource("workflow_library", "demo", data, etag="0")
    with pytest.raises(ValidationError):
        Configs(sdk._org).push(
            {"hives": {"workflow_library": {"demo": {"data": data}}}},
            sync_hives={"workflow_library": True},
        )
    send.assert_not_called()


# Captured from legion_config_hive ec202377 ParseWorkflowConfig and
# ValidateWorkflowLibraryContent on the same object, including every case
# from TestWorkflowAuthoringFieldClassification. True means accepted.
_AUTHORING = loads((Path(__file__).parent / "fixtures/workflows/authoring.json").read_bytes())


@pytest.mark.parametrize("case", _AUTHORING)
def test_hive_authoring_and_selected_sync(sdk, send, case):
    from limacharlie.errors import ValidationError

    profiles = {"default": {"config": case["config"]}}
    candidate = {"version": 2, "candidate_artifact_sha256": ARTIFACT, "profiles": profiles}
    library = {"kind": "template", "content": json.dumps(case["config"])}
    for hive, data, accepted, save in (
        (
            "workflow",
            candidate,
            case["candidate"],
            lambda: sdk.save_workflow("demo", ARTIFACT, profiles, etag="0", expected_version=""),
        ),
        (
            "workflow_library",
            library,
            case["library"],
            lambda: sdk.set_resource("workflow_library", "demo", library, etag="0"),
        ),
    ):
        send.reset_mock()
        config = {"hives": {hive: {"demo": {"data": data}}}}
        sync = Configs(sdk._org)
        if accepted:
            send.return_value = 200, canonical(_receipt())
            save()
            form = parse_qs(send.call_args.args[2].decode())
            assert canonical(loads(form["data"][0])) == canonical(data)
            send.return_value = 200, b'{"data":{"ops":[]}}'
            sync.push(config, sync_hives={hive: True})
            assert send.call_count == 2
        else:
            with pytest.raises(ValueError):
                save()
            with pytest.raises(ValidationError):
                sync.push(config, sync_hives={hive: True})
            send.assert_not_called()


def test_authoring_whitespace_matches_hive(sdk, send):
    send.return_value = 200, canonical(_receipt())
    for label in ("\vBasic\vfoo", "Bearer\u2002x"):
        sdk.save_workflow(
            "demo",
            ARTIFACT,
            {"default": {"config": {"label": label}}},
            etag="0",
            expected_version="",
        )
    with pytest.raises(ValueError, match="credential"):
        sdk.save_workflow(
            "demo",
            ARTIFACT,
            {"default": {"config": {"label": "abc://a\vb@"}}},
            etag="0",
            expected_version="",
        )
    assert send.call_count == 2


def _replay(state):
    out = {"replay_id": ID, "revision": "9007199254740993", "state": state}
    if state in {"matched", "different", "incomplete", "nondeterministic"}:
        out["comparison"] = {"state": state, "added": [], "changed": [], "removed": []}
    return out


@pytest.mark.parametrize(
    "state",
    ["evaluating", "matched", "different", "incomplete", "nondeterministic", "failed", "timed_out"],
)
def test_replay_create_and_get_are_consistent(sdk, send, state):
    replay = _replay(state)
    send.side_effect = [(202, canonical(replay)), (200, canonical(replay))]
    assert sdk.create_replay(run_id=ID, idempotency_key="once") == replay
    assert sdk.get_replay(replay_id=ID) == replay
    assert send.call_count == 2


@pytest.mark.parametrize(
    "replay",
    [
        *[
            dict(_replay("matched"), state=s)
            for s in ("evaluating", "failed", "timed_out", "different")
        ],
        *[
            dict(_replay("evaluating"), state=s)
            for s in ("matched", "different", "incomplete", "nondeterministic", "unknown")
        ],
    ],
)
def test_inconsistent_replay_never_retries(sdk, send, replay):
    send.side_effect = [(202, canonical(replay)), (200, canonical(replay))]
    with pytest.raises(WorkflowsError, match="outcome_unknown"):
        sdk.create_replay(run_id=ID, idempotency_key="once")
    assert send.call_count == 1
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_replay(replay_id=ID)
    assert send.call_count == 2


def test_cli_follow_pending_replay(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    runner = CliRunner()
    for state, code in [("evaluating", 0), ("matched", 0), ("failed", 4), ("timed_out", 4)]:
        replay = _replay(state)
        send.return_value = 200, canonical(replay)
        result = runner.invoke(
            cli, ["--output", "json", "workflow", "replays", "get", "--replay-id", ID]
        )
        assert result.exit_code == code
        assert loads(result.output) == replay


def test_current_release_discovery(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    prepared = _release()
    live = dict(
        prepared,
        state="blocked",
        blockers=["not_active"],
        policy_etag="current",
        policy=dict(prepared["policy"], paused=True),
        release_sha256="e" * 64,
    )
    send.return_value = 200, canonical(live)
    assert sdk.get_current_release(workflow="demo") == live
    assert send.call_args.args[:3] == (
        f"https://gateway.invalid/v1/workflows/{OID}/releases/current/demo",
        "GET",
        None,
    )
    result = CliRunner().invoke(
        cli, ["--output", "json", "workflow", "release", "current", "--workflow", "demo"]
    )
    assert result.exit_code == 0 and loads(result.output) == live
    with pytest.raises(ValueError):
        sdk.get_current_release(workflow="../demo")
    assert send.call_count == 2
    for status, code in [(404, "not_found"), (409, "conflict")]:
        send.return_value = status, canonical({"error_code": code, "retryable": False})
        with pytest.raises(WorkflowsError, match=code):
            sdk.get_current_release(workflow="demo")
    send.return_value = 200, canonical(dict(live, workflow="other"))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_current_release(workflow="demo")
    assert send.call_count == 5


def test_only_inactive_staged_release_can_be_pinned(sdk, send):
    prepared = _release()
    staged = dict(
        prepared,
        state="blocked",
        blockers=["not_active"],
        policy_etag="historical",
        policy=dict(prepared["policy"], paused=True, owner="previous"),
    )
    for change in [
        {"blockers": ["review_required"]},
        {"blockers": ["not_active", "review_required"]},
        {"blockers": []},
        {"state": "revoked"},
        {"proof_sha256": ARTIFACT},
        {"grant_ceiling_sha256": ID},
        {"policy": dict(staged["policy"], require_review=False)},
    ]:
        send.return_value = 200, canonical(dict(staged, **change))
        with pytest.raises(WorkflowsError, match="release_conflict"):
            sdk.pin_policy(prepared, etag="p1", expected_version="previous-version")
    assert all(call.args[1] == "GET" for call in send.call_args_list)
    send.side_effect = [(200, canonical(staged)), (200, canonical(_receipt("workflow_policy")))]
    assert sdk.pin_policy(prepared, etag="p1", expected_version="previous-version") == _receipt(
        "workflow_policy"
    )
    body = parse_qs(send.call_args.args[2].decode())
    assert body["etag"] == ["p1"] and loads(body["data"][0]) == prepared["policy"]


def test_review_inbox(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    item = {
        "workflow": "demo",
        "release_sha256": ID,
        "artifact_sha256": ARTIFACT,
        "bindings_sha256": ID,
        "proof_sha256": ID,
        "revision": "1",
        "profile": "default",
        "author": "apikey:automation",
        "review": "awaiting_review",
        "can_review": True,
        "blockers": ["review_required"],
        "prepared_ms": 1800000000000,
    }
    page = {"items": [item], "cursor": "next"}
    send.return_value = 200, canonical(page)
    assert sdk.list_releases(workflow="demo", limit=10) == page
    url, method, raw, *_ = send.call_args.args
    assert url == f"https://gateway.invalid/v1/workflows/{OID}/releases/search"
    assert method == "POST" and loads(raw) == {"workflow": "demo", "limit": 10}
    result = CliRunner().invoke(cli, ["--output", "json", "workflow", "review", "list"])
    assert result.exit_code == 0 and loads(result.output) == page
    # The page must match the requested review state and workflow.
    for kwargs in ({"state": "approved"}, {"workflow": "other"}):
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.list_releases(**kwargs)
    approved = dict(item, review="approved", reviewer="user:reviewer", blockers=[])
    send.return_value = 200, canonical({"items": [approved]})
    assert sdk.list_releases(state="approved")["items"] == [approved]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.list_releases()
    for bad in ({"state": "pending"}, {"workflow": "Not A Slug"}, {"limit": 101}):
        with pytest.raises(ValueError):
            sdk.list_releases(**bad)
    assert send.call_count == 6
