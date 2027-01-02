"""Offline Workflows gateway tests. No cloud, credentials or live operator actions."""

import base64
import io
import json
import socket
from http.client import IncompleteRead
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import urlopen
from unittest.mock import Mock

import pytest
import requests
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import workflow
from limacharlie.sdk import _workflow_http as http, _workflow_packages
from limacharlie.errors import LimaCharlieError
from limacharlie.sdk._workflow_packages import _upload_data
from limacharlie.sdk._workflow_wire import _verify
from limacharlie.sdk.configs import Configs
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import Workflows, WorkflowsError, webhook_headers
from limacharlie.workflow import package_sha256
from limacharlie.workflow.contract import CATALOG, ROUTES, canonical, loads, sha256
from tests.unit.test_workflow_project import ARTIFACT, BUNDLE

OID = "00000000-0000-4000-8000-000000000001"
TARGET = "00000000-0000-4000-8000-000000000002"
# sha256("compile/publish"): the compile key Go and Python derive from "publish".
COMPILE_KEY_PUBLISH = "35f9b09b774da8977e90bc0a98cdf0f0b5cb9dab88337d9eedd455ba82379b96"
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
        "version": 3,
        "package_sha256": ID,
        "profile_sha256": ID,
        "profile": "default",
        "require_review": True,
        "allow_manual": True,
    }
    return {
        "workflow": "demo",
        "artifact_sha256": ARTIFACT,
        "bindings_sha256": ID,
        "package_sha256": ID,
        "intent_sha256": ID,
        "author": "apikey:author",
        "profile": "default",
        "release_sha256": ID,
        "proof_sha256": ID,
        "state": "ready",
        "revision": "2",
        "blockers": [],
        "policy": policy,
        "policy_etag": "p1",
    }


def test_surface():
    docs = (Path(__file__).parents[2] / "doc/cli/workflows.md").read_text()
    # A signed answer is for services outside LimaCharlie: the SDK signs and sends it, the CLI does not.
    # A held action is decided with held send and held drop, which look first: tests/unit/test_workflow_held.py.
    assert set(workflow._COMMANDS) == set(ROUTES) - {"answer_webhook", "decide_held_action"}
    assert len(set(workflow._COMMANDS.values())) == len(workflow._COMMANDS)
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
        "operation": "sensor.get@2",
        "fields": {"hostname": "sample"},
        "observed_at_ms": 3,
    }
    send.return_value = 200, canonical(sample)
    assert sdk.preview_read(**req, consent=True) == sample
    # A read may answer with lists and objects.
    nested = dict(sample, operation="sensor.list@2", fields={"items": [{"tags": ["vip"]}], "x": {}})
    send.return_value = 200, canonical(nested)
    assert sdk.preview_read(**req, consent=True) == nested
    for change in [
        {"release_sha256": ARTIFACT},
        {"at": dict(AT, attempt=2)},
        {"fields": ["sample"]},
    ]:
        send.return_value = 200, canonical(dict(sample, **change))
        with pytest.raises(WorkflowsError):
            sdk.preview_read(**req, consent=True)


@pytest.mark.parametrize("name", ["inspection", "approval", "sample"])
def test_a_reply_that_shows_values_may_be_a_whole_step_input(sdk, gateway, name):
    _, replies, _ = gateway
    call, reply = {
        "inspection": (
            lambda: sdk.inspect_run(run_id=ID),
            {"workflow": "demo", "run_id": ID, "artifact_sha256": ARTIFACT, "expires_at_ms": FUTURE},
        ),
        "approval": (
            lambda: sdk.get_approval(run_id=ID, approval_id=ID),
            {
                "approval_id": ID, "intent_sha256": ID, "operation": "cases.create@2", "binding": "cases", "target_ref": ID,
                "arguments_sha256": ID, "quorum": 1, "votes": 0, "expires_at_ms": FUTURE,
            },
        ),
        "sample": (
            lambda: sdk.preview_read(
                workflow="demo", release_sha256=ID, at=AT, inputs={}, idempotency_key="k", consent=True
            ),
            {
                "workflow": "demo", "release_sha256": ID, "artifact_sha256": ARTIFACT, "at": AT,
                "operation": "sensor.get@2", "observed_at_ms": 3,
            },
        ),
    }[name]
    bound = (1 << 20) + (4 << 10)
    reply["fields"] = {"hostname": ""}
    reply["fields"]["hostname"] = "x" * (bound - len(canonical(reply)))
    replies.append((200, reply))
    assert call() == reply
    replies.append((200, {**reply, "fields": {"hostname": reply["fields"]["hostname"] + "x"}}))
    with pytest.raises(WorkflowsError, match="outcome_unknown" if name == "sample" else "unavailable"):
        call()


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
        "version": 3,
        "profiles": profiles,
        "package_sha256": ARTIFACT,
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


def test_policy_write_activates_without_a_release_call(sdk, send):
    policy = _release()["policy"]
    send.return_value = 200, canonical(_receipt("workflow_policy"))
    assert sdk.save_policy("demo", policy, etag="p1", expected_version="v1") == _receipt("workflow_policy")
    assert send.call_count == 1
    path, method, body, *_ = send.call_args.args
    assert method == "POST" and path.endswith(f"/hive/workflow_policy/{OID}/demo/data")
    form = parse_qs(body.decode())
    assert form["etag"] == ["p1"] and loads(form["data"][0]) == policy
    assert form["expected_version"] == ["v1"]
    for bad in [dict(policy, version=2), dict(policy, require_tests=True), dict(policy, identity="inline")]:
        with pytest.raises(ValueError):
            sdk.save_policy("demo", bad, etag="p1", expected_version="v1")
    assert send.call_count == 1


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


@pytest.fixture
def directory(tmp_path):
    from tests.unit.test_workflow_authoring import starter

    for name, encoded in starter()["files"].items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(base64.b64decode(encoded))
    return tmp_path


def _upload(origin, directory):
    files, data, build, _ = _upload_data(directory, None)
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


def test_publish_real_put_transport(directory, monkeypatch, sdk):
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
        files, data, build, upload = _upload(origin, directory)
        assert len(files) > len(upload["slots"]) and {f["kind"] for f in files} == {
            "source",
            "project",
            "tree",
            "pylock",
            "lock",
            "suite",
        }
        assert data[build["source_tree_sha256"]] == canonical(BUNDLE["manifest"]["source"])
        posted = []

        def gateway(client, op, verb, path, body, **kwargs):
            posted.append(loads(body))
            if op == "create_upload":
                return upload
            assert op == "compile_project"
            return {
                "state": "queued", "build_id": "build-1", "revision": "1",
                "package_sha256": package_sha256(directory),
            }

        monkeypatch.setattr("limacharlie.sdk.workflows._request", gateway)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            assert sdk.publish(directory, wait=0, idempotency_key="publish")["state"] == "queued"
        finally:
            server.shutdown()
            thread.join()
    assert posted == [
        {"files": files, "idempotency_key": "publish"},
        # compile_project gets sha256("compile/" + key), as in the Go SDK.
        dict(build, upload_id="up", idempotency_key=COMPILE_KEY_PUBLISH),
    ]
    assert len(calls) == len(data)
    for (path, headers, raw), slot in zip(calls, upload["slots"]):
        assert "Authorization" not in headers and "Cookie" not in headers
        assert headers["x-goog-if-generation-match"] == "0"
        assert headers["Content-Length"] == str(slot["size"])
        assert path.endswith(slot["sha256"] + "?sig=private") and raw == data[slot["sha256"]]


STORAGE = "https://storage.googleapis.com"


@pytest.fixture
def upload_env(monkeypatch):
    for name in ("LOCAL_UPLOAD_ORIGIN", "UPLOAD_ORIGIN", "UPLOAD_BUCKET"):
        monkeypatch.delenv("WORKFLOWS_" + name, raising=False)
    return lambda **values: [monkeypatch.setenv("WORKFLOWS_" + k, v) for k, v in values.items()]


def test_publish_needs_no_upload_settings(directory, sdk, send, upload_env):
    """The signed URLs of the API are enough, and the token never goes to the storage host"""
    _, data, _, upload = _upload(STORAGE + "/some-bucket", directory)
    receipt = {
        "state": "queued", "build_id": "build-1", "revision": "1", "package_sha256": package_sha256(directory),
    }
    send.side_effect = [(200, canonical(upload)), *[(200, b"")] * len(data), (202, canonical(receipt))]
    assert sdk.publish(directory, wait=0, idempotency_key="publish")["state"] == "queued"
    puts = send.call_args_list[1:-1]
    assert [c.args[0] for c in puts] == [s["url"] for s in upload["slots"]]
    for call in puts:
        assert call.args[1] == "PUT" and set(call.args[3]) == {"Content-Length", "x-goog-if-generation-match"}


def test_upload_settings_only_narrow(upload_env):
    url = STORAGE + "/some-bucket/quarantine/1/file?X-Goog-Signature=private"
    assert http._object_path(url) == "/some-bucket/quarantine/1/file"
    upload_env(UPLOAD_ORIGIN="", UPLOAD_BUCKET="")
    assert http._object_path(url)
    upload_env(UPLOAD_ORIGIN=STORAGE, UPLOAD_BUCKET="some-bucket")
    assert http._object_path(url)
    for settings in (
        {"UPLOAD_BUCKET": "some"},
        {"UPLOAD_BUCKET": "other-bucket"},
        {"UPLOAD_BUCKET": "some-bucket", "UPLOAD_ORIGIN": "https://store.invalid"},
    ):
        upload_env(**settings)
        with pytest.raises(ValueError, match="untrusted"):
            http._object_path(url)
    # Another host is never accepted, whatever the settings say.
    with pytest.raises(ValueError, match="untrusted"):
        http._object_path("https://store.invalid/some-bucket/file")


@pytest.mark.parametrize(
    "url",
    [
        "https://bad.invalid/bucket/file",
        "https://storage.googleapis.com.bad.invalid/bucket/file",
        "https://bucket.storage.googleapis.com/file/x",
        "https://storage.googleapis.com@bad.invalid/bucket/file",
        "https://bad.invalid\\@storage.googleapis.com/bucket/file",
        "https://user@storage.googleapis.com/bucket/file",
        "https://storage.googleapis.com:444/bucket/file",
        "https://storage.googleapis.com./bucket/file",
        "https://STORAGE.googleapis.com/bucket/file",
        "http://storage.googleapis.com/bucket/file",
        "//storage.googleapis.com/bucket/file",
        "https://storage.googleapis.com/bucket",
        "https://storage.googleapis.com/bucket/",
        "https://storage.googleapis.com//bucket/file",
        "https://storage.googleapis.com/-bucket/file",
        "https://storage.googleapis.com/Bucket/file",
        "https://storage.googleapis.com/bucket/../file",
        "https://storage.googleapis.com/bucket/%2e%2e/file",
        "https://storage.googleapis.com/bucket/file#",
        "https://storage.googleapis.com/bucket/file\r\nX-Injected: 1",
        "http://127.0.0.1:9876/bucket/file",
        "http://169.254.169.254/bucket/file",
    ],
)
def test_bad_late_slot_prevents_any_put(directory, upload_env, sdk, send, url):
    _, _, _, upload = _upload(STORAGE + "/bucket", directory)
    upload["slots"][-1]["url"] = url
    send.return_value = 200, canonical(upload)
    with pytest.raises(WorkflowsError) as e:
        sdk.publish(directory, wait=0, idempotency_key="publish")
    assert "private" not in str(e.value) and send.call_count == 1


def test_upload_correspondence_expiry_and_redirect(directory, monkeypatch, sdk, send):
    origin = "http://localhost:8081"
    monkeypatch.setenv("WORKFLOWS_LOCAL_UPLOAD_ORIGIN", origin)
    files, _, _, upload = _upload(origin, directory)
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
        sdk.publish(directory, wait=0, idempotency_key="once")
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
    stored = {"data": {"version": 3, "package_sha256": ARTIFACT, "profiles": {"default": {}}}}
    send.side_effect = [
        (200, canonical(stored)), (400, canonical({"error": "lc_error_code:ETAG_MISMATCH - private"})),
    ]
    with pytest.raises(WorkflowsError) as error:
        sdk.save_workflow("demo", ARTIFACT, {"default": {}}, etag="p1", expected_version="previous-version")
    assert error.value.status_code == 409 and error.value.error_code == "conflict"
    assert "private" not in str(error.value)
    assert [call.args[1] for call in send.call_args_list] == ["GET", "POST"]


def test_wait_deadline_and_resume_handle(sdk, send, monkeypatch):
    receipt = {"state": "queued", "revision": "1", "build_id": ID}
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 1, 1, 2, 2]
    monkeypatch.setattr(_workflow_packages, "time", clock)
    send.return_value = 200, canonical(receipt)
    out = workflow._wait(sdk, receipt, 2, ARTIFACT)
    assert out["ok"] is False and out["reason"] == "wait_timeout" and out["build_id"] == ID
    assert send.call_count == 1 and send.call_args.args[5] == 1
    with pytest.raises(WorkflowsError, match="unexpected_artifact"):
        workflow._wait(sdk, dict(receipt, state="completed", artifact_sha256=ID), 0, ARTIFACT)


@pytest.fixture
def pauses(monkeypatch):
    """A clock that only a sleep moves. Holds the length of each sleep."""
    slept = []
    clock = Mock()
    clock.monotonic.side_effect = lambda: sum(slept)
    clock.sleep.side_effect = slept.append
    monkeypatch.setattr(_workflow_packages, "time", clock)
    # The shortest of the pauses that chance allows: the most requests.
    monkeypatch.setattr(_workflow_packages.random, "uniform", lambda least, most: least)
    return slept


QUEUED = {"state": "queued", "revision": "1", "build_id": ID, "package_sha256": ID}
DONE = {**QUEUED, "state": "completed", "artifact_sha256": ARTIFACT}
BUSY = {"error_code": "unavailable", "retryable": True, "retry_after_ms": 20000}


def test_wait_survives_polls_without_an_answer(sdk, send, pauses):
    send.side_effect = [
        (504, b"upstream request timeout"),
        TimeoutError(),
        WorkflowsError("unavailable"),
        (429, b"{}"),
        (500, b""),
        (200, canonical(QUEUED)),
        (408, b""),
        (503, canonical(BUSY)),
        (200, canonical(DONE)),
    ]
    assert workflow._wait(sdk, QUEUED, 600, ARTIFACT) == DONE
    # The backoff starts again after an answer. No pause is shorter than the service asks, or
    # than a tenth of the time so far: 31 s before the first of the last three.
    assert pauses == pytest.approx([1, 1, 2, 4, 8, 15, 3.1, 3.41, 20])
    assert {(call.args[1], call.args[5]) for call in send.call_args_list} == {("GET", 15)}


def test_many_long_waits_stay_within_the_hourly_limit_for_reads(sdk, send, pauses):
    send.return_value = 200, canonical(QUEUED)
    assert workflow._wait(sdk, QUEUED, 25 * 60)["reason"] == "wait_timeout"
    assert pauses[:10] == [1] * 10 and pauses == sorted(pauses[:-2]) + pauses[-2:] and max(pauses) == 15
    # The service allows a caller 7200 reads an hour in one organization, for all its tools.
    assert 21 * send.call_count < 7200 / 2


def test_waits_that_began_together_spread_out(sdk, send, pauses, monkeypatch):
    monkeypatch.setattr(_workflow_packages.random, "uniform", lambda least, most: most)
    send.side_effect = [(200, canonical(QUEUED)), (429, canonical(LIMITED)), (200, canonical(DONE))]
    assert workflow._wait(sdk, QUEUED, 600) == DONE
    assert pauses == [1.25, 1.25, 75]


def test_a_build_that_ends_during_the_last_long_pause_is_seen(sdk, send, pauses):
    send.side_effect = lambda *args: (200, canonical(DONE if sum(pauses) >= 595 else QUEUED))
    assert workflow._wait(sdk, QUEUED, 600) == DONE
    assert sum(pauses) == 598


LIMITED = {
    "error_code": "budget_exceeded",
    "reason_code": "LIMIT_REACHED",
    "message": "the limit of 7200 requests of this kind in 60 minutes is reached; send the request again later",
    "retryable": True,
    "retry_after_ms": 60000,
}


def test_a_limit_of_requests_does_not_end_a_wait(sdk, send, pauses, monkeypatch):
    limited = 429, canonical(LIMITED)
    send.side_effect = [limited, limited, (200, canonical(DONE))]
    assert workflow._wait(sdk, QUEUED, 600) == DONE
    assert pauses == [1, 60, 60]

    # When the time is up all the same, the limit is named, and how to look at the build later.
    pauses.clear()
    send.side_effect = [(200, canonical(QUEUED))] + [limited] * 10
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    get = ["--output", "json", "workflow", "builds", "get", "--build-id", ID, "--wait", "180"]
    result = CliRunner(mix_stderr=False).invoke(cli, get)
    assert result.exit_code == 4
    expected = {**QUEUED, "ok": False, "reason": "limit_reached", "message": LIMITED["message"]}
    assert loads(result.stdout) == expected
    assert sum(pauses) == 180
    assert (
        f"too many requests: {LIMITED['message']}. The service accepted the build. The build may still be running, so do "
        f"not publish it again. Go on with: limacharlie workflow builds get --build-id {ID} --wait 600"
    ) in result.stderr

    # The service may give no sentence of its own.
    send.side_effect = None
    send.return_value = 429, canonical({k: v for k, v in LIMITED.items() if k != "message"})
    assert workflow._wait(sdk, QUEUED, 180)["message"] == "the limit for requests of this kind is reached"


@pytest.mark.parametrize("answers,reason", [(["lost"], "unavailable"), (["lost", "queued"], "wait_timeout")])
def test_wait_reports_the_build_when_the_time_is_up(sdk, send, pauses, answers, reason):
    replies = {"lost": (504, b""), "queued": (200, canonical(QUEUED))}
    send.side_effect = [replies[a] for a in answers] + [replies[answers[-1]]] * 100
    assert workflow._wait(sdk, QUEUED, 60) == {**QUEUED, "ok": False, "reason": reason}
    assert sum(pauses) == 60


@pytest.mark.parametrize("status,code", [(401, "unauthorized"), (403, "denied"), (404, "not_found"), (400, "invalid")])
def test_wait_ends_on_a_refusal(sdk, send, pauses, monkeypatch, status, code):
    monkeypatch.setattr(sdk._org.client, "refresh_jwt", lambda timeout: None)
    send.return_value = status, b"{}"
    with pytest.raises(WorkflowsError) as error:
        workflow._wait(sdk, QUEUED, 60)
    assert error.value.error_code == code and pauses == [1]
    assert error.value.build_id == ID


def test_a_healthy_service_is_not_unavailable_at_the_deadline(sdk, send, pauses):
    """The end of the wait cuts the last poll short: that says nothing about the service."""
    timeouts = []

    def poll(*args):
        timeouts.append(args[5])
        if args[5] < 15:
            pauses.append(args[5])  # the time it took
            raise WorkflowsError("unavailable")
        return 200, canonical(QUEUED)

    send.side_effect = poll
    assert workflow._wait(sdk, QUEUED, 30) == {**QUEUED, "ok": False, "reason": "wait_timeout"}
    assert min(timeouts) < 15


def test_a_short_wait_for_a_service_that_refuses_connections_is_unavailable(sdk, send, pauses):
    send.side_effect = WorkflowsError("unavailable")
    assert workflow._wait(sdk, QUEUED, 6)["reason"] == "unavailable"
    assert sum(pauses) == 6


def test_the_first_read_of_a_short_wait_has_its_full_time(sdk, send, pauses):
    send.return_value = 200, canonical(QUEUED)
    assert workflow._wait(sdk, {"build_id": ID}, 2)["state"] == "queued"
    assert [call.args[5] for call in send.call_args_list][0] == 15
    assert all(call.args[5] <= 2 for call in send.call_args_list[1:])


def test_cli_wait_for_a_build_repeats_its_first_read_too(sdk, send, pauses, monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    get = ["--output", "json", "workflow", "builds", "get", "--build-id", ID, "--wait", "60"]
    send.side_effect = [(504, b""), (200, canonical(DONE))]
    result = CliRunner(mix_stderr=False).invoke(cli, get)
    assert result.exit_code == 0 and loads(result.stdout) == DONE, result.output
    assert pauses == [1]

    send.side_effect = None
    send.return_value = 504, b""
    result = CliRunner(mix_stderr=False).invoke(cli, get)
    assert result.exit_code == 4
    assert loads(result.stdout) == {"build_id": ID, "ok": False, "reason": "unavailable"}
    go_on = (
        "The build may still be running, so do not publish it again. "
        f"Go on with: limacharlie workflow builds get --build-id {ID} --wait 600"
    )
    assert f"did not answer. {go_on}" in result.stderr
    other = CliRunner(mix_stderr=False).invoke(cli, ["--env", "my org", "--oid", OID, *get])
    assert f"limacharlie --env 'my org' --oid {OID} workflow builds get" in other.stderr
    for status, code, hint in [
        (403, "denied", f"First fix the credentials or their permissions. {go_on}"),
        (404, "not_found", "Check the build ID and the organization."),
        (400, "invalid", go_on),
    ]:
        send.return_value = status, b"{}"
        refused = loads(CliRunner(mix_stderr=False).invoke(cli, get).stderr)
        assert (refused["error_code"], refused["build_id"], refused["hint"]) == (code, ID, hint)
    send.return_value = 504, b""
    saved = CliRunner(mix_stderr=False).invoke(cli, [*get, "--out", str(tmp_path / "build.json")])
    assert saved.exit_code == 4 and loads(saved.stdout)["reason"] == "unavailable" and "Go on with" in saved.stderr


class BrokenBody(io.BytesIO):
    """The body of an answer that breaks off"""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def read(self, *args):
        raise self.error


@pytest.mark.parametrize("lost,code", [
    (HTTPError("https://jwt.invalid", 503, "", {}, None), "unavailable"),
    (URLError("timed out"), "unavailable"),
    (IncompleteRead(b""), "unavailable"),
    (HTTPError("https://jwt.invalid", 503, "", {}, BrokenBody(TimeoutError())), "unavailable"),
    (HTTPError("https://jwt.invalid", 503, "", {}, BrokenBody(IncompleteRead(b"x"))), "unavailable"),
    (HTTPError("https://jwt.invalid", 401, "", {}, BrokenBody(TimeoutError())), "unauthorized"),
    (HTTPError("https://jwt.invalid", 401, "", {}, None), "unauthorized"),
])
def test_a_token_service_without_an_answer_is_unavailable(send, monkeypatch, lost, code):
    monkeypatch.setattr(http.api, "urlopen", Mock(side_effect=lost))
    service = Workflows(Organization(Client(oid=OID, api_key="test-only")))
    service._org.client._jwt = None
    with pytest.raises(WorkflowsError) as error:
        service.get_build(build_id=ID)
    assert error.value.error_code == code
    send.assert_not_called()


def test_a_token_request_has_the_time_of_its_call(send, monkeypatch):
    asked = Mock(side_effect=URLError("offline"))
    monkeypatch.setattr(http.api, "urlopen", asked)
    clock = Mock()
    clock.monotonic.return_value = 100.0
    monkeypatch.setattr(http, "time", clock)
    client = Client(oid=OID, api_key="test-only")
    client._jwt = None
    client._timeout = 3
    with pytest.raises(WorkflowsError):
        Workflows(Organization(client)).get_build(build_id=ID)
    with pytest.raises(LimaCharlieError):
        client.refresh_jwt()
    assert [call.kwargs["timeout"] for call in asked.call_args_list] == [3, 60]


@pytest.fixture
def token_service(monkeypatch):
    """A loopback token service that accepts a connection and sends only what the test gives it."""
    # conftest.py blocks urlopen: this one only gets the loopback address below.
    monkeypatch.setattr(http.api, "urlopen", urlopen)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(10)
        monkeypatch.setattr(http.api, "JWT_URL", f"http://127.0.0.1:{listener.getsockname()[1]}")
        yield listener


@pytest.mark.parametrize("fleet", [False, True])
def test_a_silent_token_service_does_not_hang_a_call(send, token_service, fleet):
    service = Workflows(Organization(Client(oid=OID, api_key="test-only")))
    service._org.client._jwt = None
    service._org.client._timeout = 0.2
    with pytest.raises(WorkflowsError) as error:
        service.fleet_activations() if fleet else service.get_build(build_id=ID)
    assert error.value.error_code == "unavailable"
    token_service.accept()[0].close()  # the service was asked
    send.assert_not_called()


def test_a_page_instead_of_a_token_is_no_answer(send, token_service):
    def serve():
        peer, _ = token_service.accept()
        with peer, peer.makefile("rb") as request:
            length = 0
            while (line := request.readline()) not in (b"\r\n", b""):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            request.read(length)
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\nConnection: close\r\n\r\n<html></html>")

    thread = Thread(target=serve)
    thread.start()
    service = Workflows(Organization(Client(oid=OID, api_key="test-only")))
    service._org.client._jwt = None
    try:
        with pytest.raises(WorkflowsError) as error:
            service.get_build(build_id=ID)
    finally:
        thread.join()
    assert error.value.error_code == "unavailable"
    send.assert_not_called()


@pytest.mark.parametrize("status,code", [(None, "unavailable"), (503, "unavailable"), (400, "unauthorized")])
def test_an_oauth_refresh_without_an_answer_is_unavailable(send, monkeypatch, status, code):
    def post(url, data, timeout):
        assert 0 < timeout <= 10
        if status is None:
            raise requests.exceptions.ConnectionError("offline")
        response = requests.Response()
        response.status_code = status
        return response

    monkeypatch.setattr("limacharlie.oauth_firebase_simple.requests.post", post)
    client = Client(oid=OID, api_key="test-only")
    client._jwt = None
    client._oauth_creds = {"id_token": "old", "refresh_token": "r", "expires_at": 1, "provider": "google"}
    with pytest.raises(WorkflowsError) as error:
        Workflows(Organization(client)).get_build(build_id=ID)
    assert error.value.error_code == code
    send.assert_not_called()


@pytest.mark.parametrize("status,code", [(404, "not_found"), (403, "denied")])
def test_run_replay_says_that_a_run_must_be_recorded(sdk, send, monkeypatch, status, code):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    sentence = "there is no such object in this organization, or it is past its retention"
    send.return_value = status, canonical({"error_code": code, "retryable": False, "message": sentence})
    run = ["--output", "json", "workflow", "run"]
    result = CliRunner(mix_stderr=False).invoke(cli, [*run, "replay", "--run-id", ID, "--idempotency-key", "k"])
    error = loads(result.stderr)
    assert error["error_code"] == code and error["message"] == sentence
    assert "Only a recorded run can be replayed" in error["hint"] and "capture" in error["hint"]
    assert "hint" not in loads(CliRunner(mix_stderr=False).invoke(cli, [*run, "get", "--run-id", ID]).stderr)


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
        with pytest.raises(LimaCharlieError) as err:
            action()
        assert err.value.status_code == 302
        assert len(calls) == index and calls[-1][0] != "/redirect-target"
        assert calls[-1][1]["Authorization"] == "Bearer test-only"


def test_hive_get_page_and_refresh(sdk, gateway, monkeypatch):
    calls, replies, _ = gateway
    client = sdk._org.client
    client._given_credentials = True  # as with Client(jwt=..., api_key=...)
    refresh = Mock(side_effect=lambda timeout: setattr(client, "_jwt", "new"))
    monkeypatch.setattr(client, "refresh_jwt", refresh)
    record = {"data": {"version": 3}, "usr_mtd": {"enabled": False}, "sys_mtd": {"etag": "p1"}}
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
    refresh.assert_called_once()
    assert 0 < refresh.call_args.kwargs["timeout"] <= 45


@pytest.mark.parametrize("second", [200, 401, 429, 503, 504, None])
def test_sync_refresh_keeps_form_and_header_together(sdk, gateway, monkeypatch, second):
    calls, replies, _ = gateway
    refresh = Mock(side_effect=lambda client: setattr(client, "_jwt", "fresh+token"))
    sdk._org.client._on_refresh_auth = refresh
    configs = Configs(sdk._org)
    replies.extend([(401, {}), (second, {"data": {"ops": []}}) if second else None])
    sleeps = []
    monkeypatch.setattr("limacharlie.client.time.sleep", sleeps.append)

    def push():
        return configs.push({"hives": {"workflow": {}}}, sync_hives={"workflow": True})

    if second == 429:
        # A 429 was refused before it ran, so a push still waits and retries it;
        # a 503 or 504 may have committed and is never replayed.
        replies.append((200, {"data": {"ops": []}}))
        assert push() == ([], [])
        assert len(sleeps) == 1
        assert len(calls) == 3
        assert calls[2][2] == calls[1][2] and calls[2][1]["Authorization"] == calls[1][1]["Authorization"]
        del calls[2]
    elif second == 200:
        assert push() == ([], [])
    elif second is None:
        with pytest.raises(ConnectionError):
            push()
    else:
        with pytest.raises(LimaCharlieError) as err:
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


def test_resume_interrupted_publish(directory, sdk, gateway):
    calls, replies, origin = gateway
    files, data, build, upload = _upload(origin, directory)
    # First slot committed, then a refused second slot. Only the caller resumes.
    replies.extend([(200, upload), (201, {}), (409, {})])
    with pytest.raises(WorkflowsError, match="upload_refused"):
        sdk.publish(directory, wait=0, idempotency_key="publish")
    assert len(calls) == 3
    queued = {
        "state": "queued", "build_id": "build-1", "revision": "1",
        "package_sha256": package_sha256(directory),
    }
    replies.extend([(200, upload), (412, {})] + [(201, {})] * (len(data) - 1) + [(202, queued)])
    assert sdk.publish(directory, wait=0, idempotency_key="publish") == queued
    assert not replies
    assert calls[0][2] == calls[3][2] == canonical({"files": files, "idempotency_key": "publish"})
    for (path, headers, body), slot in zip(calls[4:-1], upload["slots"], strict=True):
        assert origin + path == slot["url"] and body == data[slot["sha256"]]
        assert "Authorization" not in headers
        assert headers["x-goog-if-generation-match"] == "0"
    assert calls[-1][0].endswith("/packages/compile")
    assert loads(calls[-1][2]) == dict(build, upload_id="up", idempotency_key=COMPILE_KEY_PUBLISH)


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
    for bad in [_release(), dict(opaque, package_sha256="c" * 64), dict(opaque, profile="other")]:
        send.return_value = 200, canonical(bad)
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.get_release(release_sha256=opaque["release_sha256"])


def test_hive_authoring_fields_round_trip(sdk, send):
    # The Hive service's authoring field classification cases.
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
    with pytest.raises(ValueError, match="credential"):
        sdk.save_workflow(
            "demo", ARTIFACT, {"default": {"config": field}}, etag="0", expected_version=""
        )
    data = {"kind": "template", "content": json.dumps(field)}
    with pytest.raises(ValueError, match="credential"):
        sdk.set_resource("workflow_library", "demo", data, etag="0")
    send.assert_not_called()


# Captured from the Hive service's workflow config and library content
# validation on the same object, including every authoring field
# classification case. True means accepted.
_AUTHORING = loads((Path(__file__).parent / "fixtures/workflows/authoring.json").read_bytes())


@pytest.mark.parametrize("case", _AUTHORING)
def test_direct_hive_authoring(sdk, send, case):
    profiles = {"default": {"config": case["config"]}}
    candidate = {"version": 3, "package_sha256": ARTIFACT, "profiles": profiles}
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
        if accepted:
            send.return_value = 200, canonical(_receipt())
            save()
            form = parse_qs(send.call_args.args[2].decode())
            assert canonical(loads(form["data"][0])) == canonical(data)
            assert send.call_count == 1
        else:
            with pytest.raises(ValueError):
                save()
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
            for s in ("evaluating", "failed", "timed_out", "different", "a_later_state")
        ],
        *[
            dict(_replay("evaluating"), state=s)
            for s in ("matched", "different", "incomplete", "nondeterministic")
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


GUID = "33333333-3333-3333-3333-333333333333"


def _preview(**over):
    out = {
        "selector": "workflow", "value": "triage", "generation": "0", "denied": False,
        "affected_workflows": 1, "affected_releases": 1, "active_runs": 2,
        "items": [{"workflow": "parent", "release_sha256": ID, "via_child": "triage", "active_runs": 2}],
    }
    out.update(over)
    return {k: v for k, v in out.items() if v is not None}


def _revocation(**over):
    return {
        "revocation_id": ID, "selector": "workflow", "value": "triage", "generation": "3",
        "actor": "user:u", "reason": "Token leaked, rotating", "changed_ms": 1, **over,
    }


def test_preview_revocation(sdk, send):
    send.return_value = 200, canonical(_preview())
    assert sdk.preview_revocation(selector="workflow", value="triage") == _preview()
    for bad in (
        _preview(value="other"),
        _preview(selector="org"),
        _preview(generation=None),
        _preview(items=_preview()["items"] * 2),
        _preview(items=[{**_preview()["items"][0], "via_child": "a b"}]),
    ):
        send.return_value = 200, canonical(bad)
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.preview_revocation(selector="workflow", value="triage", limit=1)
    send.reset_mock()
    with pytest.raises(ValueError):
        sdk.preview_revocation(selector="connection", value=GUID)
    assert not send.called


def _uses(**over):
    out = {
        "selector": "connection", "value": GUID, "affected_workflows": 1, "affected_releases": 2, "active_runs": 3,
        "items": [
            {"workflow": "triage", "release_sha256": ID, "active_runs": 2},
            {"workflow": "triage", "release_sha256": "b" * 64, "active_runs": 1, "unusable_because": "changed"},
        ],
        "last_check": {"at_ms": 1798617600000, "ok": False, "code": "token_refused"},
    }
    out.update(over)
    return {k: v for k, v in out.items() if v is not None}


def test_what_uses_a_record(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    ask = ["--output", "json", "workflow", "records", "uses", "--value", GUID, "--selector"]
    send.return_value = 200, canonical(_uses(cursor="next", incomplete=True))
    result = CliRunner(mix_stderr=False).invoke(cli, [*ask, "connection"])
    assert result.exit_code == 0 and loads(result.stdout) == _uses(cursor="next", incomplete=True)
    assert "Workflows that use it: at least 1. Their releases: at least 2. Runs of these that can still go on: at least 3." in result.stderr
    assert "A release with unusable_because cannot use the connection any more" in result.stderr
    assert "Last checked at 2026-12-30 08:00:00 UTC: it did not work (token_refused)." in result.stderr
    assert "--cursor=next" in result.stderr

    for check, said in (
        ({"checked": "signed_in"}, "no problem found. The service took the credential.\n"),
        ({"checked": "form_only"}, "no problem found. The secret has the right form. Nobody asked the service"),
        ({}, "no problem found.\n"), ({"checked": "a_later_way"}, "no problem found.\n"),
    ):
        # A later service's way to check is not in the contract: it is left out, and nothing is said of it.
        send.return_value = 200, canonical(_uses(last_check={"at_ms": 1798617600000, "ok": True, **check}))
        result = CliRunner(mix_stderr=False).invoke(cli, [*ask, "connection"])
        assert result.exit_code == 0 and f"Last checked at 2026-12-30 08:00:00 UTC: {said}" in result.stderr

    table = _uses(selector="table", last_check=None, items=_uses()["items"][:1])
    send.return_value = 200, canonical(table)
    result = CliRunner(mix_stderr=False).invoke(cli, [*ask, "table"])
    assert result.exit_code == 0 and loads(result.stdout) == table
    used = "Workflows that use it: 1. Their releases: 2. Runs of these that can still go on: 3.\n"
    # No number is not 0.
    assert result.stderr.startswith(f"{used}How many records the table has is not known:") and result.stderr.count("\n") == 2
    for count, said in (
        ({"records": 0}, "Records in the table: 0.\n"),
        ({"records": 12}, "Records in the table: 12. They are lost when it is deleted.\n"),
        ({"records": 10000, "records_at_least": True}, "Records in the table: at least 10000. They are lost when it is deleted.\n"),
    ):
        send.return_value = 200, canonical({**table, **count})
        result = CliRunner(mix_stderr=False).invoke(cli, [*ask, "table"])
        assert loads(result.stdout) == {**table, **count} and result.stderr == used + said
    # Only the first page has the number, so a later one says nothing about it.
    send.return_value = 200, canonical(table)
    assert CliRunner(mix_stderr=False).invoke(cli, [*ask, "table", "--cursor", "next"]).stderr == used

    send.return_value = 200, canonical(_uses(last_check=None, items=[]))
    result = CliRunner(mix_stderr=False).invoke(cli, [*ask, "connection"])
    assert "No check of the connection is known" in result.stderr and "unusable_because" not in result.stderr

    send.return_value = 200, canonical(_uses(last_check=None, items=[], affected_workflows=0, affected_releases=0, active_runs=0))
    result = CliRunner(mix_stderr=False).invoke(cli, [*ask, "connection"])
    assert result.stderr == "Workflows that use it: 0. Their releases: 0. Runs of these that can still go on: 0.\n"


@pytest.mark.parametrize("why, said", [
    ("changed", "changed after the release was made"), ("recreated", "the connection was deleted and made again after the release was made"),
    ("secret_gone", "the Secret that the connection names is missing, turned off or expired, has an access tag"),
])
def test_why_a_release_cannot_use_a_connection(sdk, send, monkeypatch, why, said):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    items = [dict(item) for item in _uses()["items"]]
    for item in items:
        item["unusable_because"] = why
    send.return_value = 200, canonical(_uses(items=items))
    ask = ["--output", "json", "workflow", "records", "uses", "--value", GUID, "--selector", "connection"]
    result = CliRunner(mix_stderr=False).invoke(cli, ask)
    assert result.exit_code == 0 and result.stderr.count(said) == 1, result.stderr


@pytest.mark.parametrize("selector, answer", [
    ("connection", {"value": "other"}), ("connection", {"selector": "table", "last_check": None}),
    ("table", {"selector": "table"}), ("table", {"selector": "table", "last_check": None}),
    ("connection", {"records": 3}),
    ("table", {"selector": "table", "last_check": None, "items": [], "records_at_least": True}),
])
def test_the_uses_of_another_record_are_refused(sdk, send, selector, answer):
    send.return_value = 200, canonical(_uses(**answer))
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.list_record_uses(selector=selector, value=GUID)


@pytest.mark.parametrize(
    "reason", ["Token leaked, rotating", "Jeton divulgué…", "on hold 👩‍💻", "one\ntwo", "é" * 128]
)
def test_the_reason_of_a_revocation_is_text(sdk, send, reason):
    page = {"items": [_revocation(reason=reason)]}
    send.return_value = 200, canonical(page)
    assert sdk.list_revocations() == page


@pytest.mark.parametrize(
    "op, query", [("revoke", {"selector": "workflow", "value": "triage"}), ("clear_revocation", {"revocation_id": ID})]
)
def test_a_reason_that_the_service_refuses_is_not_sent(sdk, send, op, query):
    query = {**query, "expected_generation": "0", "idempotency_key": "one"}
    fence = {"revocation_id": ID, "generation": "1", "denied": op == "revoke"}
    send.return_value = 200, canonical(fence)
    assert getattr(sdk, op)(reason="é" * 128, **query) == fence
    send.reset_mock()
    with pytest.raises(ValueError):
        getattr(sdk, op)(reason="é" * 129, **query)
    send.assert_not_called()


def test_list_revocations_and_replays_check_their_filters(sdk, send):
    replay = {
        "replay_id": ID, "run_id": ID, "workflow": "triage", "state": "matched", "created_ms": 1, "expires_at_ms": 9007199254740991
    }
    for op, query, good, bad in (
        ("list_revocations", {"selector": "workflow", "value": "triage"}, _revocation(), _revocation(value="other")),
        ("list_revocations", {"selector": "workflow"}, _revocation(), _revocation(selector="artifact", value=ID)),
        ("list_revocations", {}, _revocation(), _revocation(reason="")),
        ("list_revocations", {}, _revocation(), _revocation(reason="é" * 129)),
        ("list_replays", {"workflow": "triage"}, replay, {**replay, "workflow": "other"}),
        ("list_replays", {"run_id": ID}, replay, {**replay, "run_id": "b" * 64}),
        ("list_replays", {}, replay, {**replay, "state": "not a code"}),
        ("list_replays", {}, {**replay, "state": "timed_out", "reason": "no_sandbox"}, {**replay, "state": "timed_out", "reason": "Not a code"}),
    ):
        # A short page and an empty one are not the end while there is a cursor.
        pages = [{"items": [good], "cursor": "a"}, {"items": [], "cursor": "b"}, {"items": [good]}]
        send.side_effect = [(200, canonical(p)) for p in pages]
        assert list(sdk.pages(op, limit=2, **query)) == pages
        send.side_effect = [(200, canonical({"items": [bad]}))]
        with pytest.raises(WorkflowsError, match="invalid_response"):
            getattr(sdk, op)(**query)


def test_a_replay_that_expired_leaves_the_page(sdk, send):
    rows = [
        {"replay_id": c * 64, "run_id": ID, "workflow": "triage", "state": "matched", "created_ms": 1, "expires_at_ms": at}
        for c, at in (("a", 9007199254740991), ("b", 2))
    ]
    send.return_value = 200, canonical({"items": rows, "cursor": "next"})
    assert sdk.list_replays() == {"items": rows[:1], "cursor": "next"}


def test_cli_revocations_and_replays(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    for args, body in (
        (["policy", "preview-revocation", "--selector", "workflow", "--value", "triage"], _preview(cursor="next")),
        (["policy", "revocations", "--selector", "workflow"], {"items": [_revocation()], "cursor": "next"}),
        (["replays", "list", "--workflow", "triage"], {"items": [], "cursor": "next"}),
    ):
        send.return_value = 200, canonical(body)
        result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", *args])
        assert result.exit_code == 0 and loads(result.stdout) == body
        assert "--cursor=next" in result.stderr


def test_the_reason_of_a_revocation_cannot_drive_the_terminal(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    send.return_value = 200, canonical({"items": [_revocation(reason="a\x1b[2Jb\rc\x9bd")]})
    for output in (
        ["--output", "table", "--wide", "--filter", "items"],
        ["--output", "csv", "--filter", "items"],
        ["--output", "csv"],
        ["--output", "yaml"],
        ["--output", "json"],
        ["--output", "jsonl"],
    ):
        # color: without it, click removes the sequences that this test looks for.
        result = CliRunner(mix_stderr=False).invoke(
            cli, [*output, "workflow", "policy", "revocations"], color=True
        )
        shown = result.stdout_bytes.decode().replace("\r\n", "\n")  # The line ends of CSV.
        assert result.exit_code == 0 and "[2Jb" in shown
        assert not {"\x1b", "\r", "\x9b"} & set(shown)


def test_current_release_discovery(sdk, send, monkeypatch):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    frozen = _release()
    live = dict(
        frozen,
        state="blocked",
        blockers=["not_active"],
        policy_etag="current",
        policy=dict(frozen["policy"], paused=True),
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
        "package_sha256": ID,
        "intent_sha256": ID,
        "frozen_ms": 1800000000000,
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


def test_health_says_since_when_it_counts(sdk, send):
    health = {
        "workflow": "triage", "active": "0", "waiting": "0", "pending_keys": "0", "queued_events": "0", "lag_ms": 0,
        "counted_since_ms": 1797872400000, "starts_last_hour": "1", "events_last_hour": "1", "failures_last_hour": "0",
        "refusals_last_hour": {}, "thresholds": {}, "state": "ok", "alerts": [],
    }
    send.return_value = 200, canonical(health)
    assert sdk.get_health(workflow="triage") == health
