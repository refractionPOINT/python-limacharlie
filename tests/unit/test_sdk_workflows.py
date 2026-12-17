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
    grants = sha256(canonical({"version": 2, "allow_manual": False, "operations": [], "targets": {}}))
    gates = sha256(canonical(["lc.gates.v1", True, False]))
    key = sha256(canonical(["lc.release.v1", OID, "demo", ARTIFACT, ID, grants, gates]))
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
    req = {"workflow": "demo", "release_sha256": ID, "at": AT, "inputs": {}, "idempotency_key": "sample"}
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
    for change in [{"release_sha256": ARTIFACT}, {"at": dict(AT, attempt=2)}, {"fields": {"x": {}}}]:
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
            period="2026-12", workflow="demo", expected_revision="0", limit="0", idempotency_key="cap"
        )["revision"]
        == "1"
    )
    with pytest.raises(ValueError):
        sdk.get_run_budget(period="2026-13")


def test_candidate_never_writes_metadata_or_policy(sdk, send):
    send.return_value = (200, b'{"etag":"written"}')
    profiles = {"default": {"config": {"check": False}, "targets": {"other": TARGET}}}
    sdk.save_workflow("demo", ARTIFACT, profiles, etag="0")
    assert send.call_count == 1
    path, _, body, *_ = send.call_args.args
    assert path.endswith(f"/hive/workflow/{OID}/demo/data")
    form = parse_qs(body.decode())
    assert form.keys() == {"data", "etag"} and form["etag"][0].startswith("create-only")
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
            sdk.save_workflow("demo", ARTIFACT, {"default": bad}, etag="1")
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
        sdk.pin_policy(prepared, etag="wrong")
    with pytest.raises(ValueError):
        sdk.pin_policy(dict(prepared, policy=dict(prepared["policy"], allow_manual=True)), etag="p1")
    assert send.call_count == 1
    for change in [
        {"revision": "3"},
        {"state": "revoked"},
        {"proof_sha256": ARTIFACT},
        {"blockers": ["review_required"]},
    ]:
        send.return_value = 200, canonical({**prepared, "state": "ready", **change})
        with pytest.raises(WorkflowsError, match="release_conflict"):
            sdk.pin_policy(prepared, etag="p1")
    ready = dict(prepared, state="ready", policy_etag="old")
    send.side_effect = [(200, canonical(ready)), (409, b'{"error_code":"conflict","retryable":false}')]
    with pytest.raises(WorkflowsError, match="conflict"):
        sdk.pin_policy(prepared, etag="p1")
    assert send.call_count == 7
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
    assert sdk.export_package(artifact_sha256=ARTIFACT, target_oid=TARGET, idempotency_key="share") == offer
    other = Workflows(Organization(Client(oid=TARGET, jwt="destination")))
    send.return_value = 202, canonical(dict(offer, state="queued"))
    other.import_package(source_oid=OID, artifact_sha256=ARTIFACT, transfer_id=ID, idempotency_key="receive")
    assert send.call_args.args[3]["Authorization"] == "Bearer destination"
    for bad in [dict(offer, target_oid=OID), dict(offer, expires_at_ms=1), dict(offer, artifact_sha256=ID)]:
        send.return_value = 202, canonical(bad)
        with pytest.raises(WorkflowsError):
            other.import_package(
                source_oid=OID, artifact_sha256=ARTIFACT, transfer_id=ID, idempotency_key="receive"
            )


def _upload(origin):
    files, data, build = _upload_data(BUNDLE, None)
    slots = [
        {"slot": str(i), "sha256": key, "size": len(data[key]), "url": f"{origin}/bucket/{key}?sig=private"}
        for i, key in enumerate(dict.fromkeys(f["sha256"] for f in files))
    ]
    return files, data, build, {"upload_id": "up", "expires_at_ms": FUTURE, "slots": slots}


def test_publish_real_put_transport(monkeypatch, sdk):
    calls = []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_PUT(self):
            calls.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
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
        cli, ["workflow", "run", "get", "--file", "-", "--run-id", ID], input=json.dumps({"run_id": ID})
    )
    assert result.exit_code == 4
    assert send.call_count == 1


def test_hive_stale_cas_is_a_conflict(sdk, send):
    send.return_value = 400, canonical({"error": "lc_error_code:ETAG_MISMATCH - private"})
    with pytest.raises(WorkflowsError) as error:
        sdk.save_workflow("demo", ARTIFACT, {}, etag="p1")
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
