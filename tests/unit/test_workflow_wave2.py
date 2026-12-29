"""Keyed starts, record batches, rollback, fleet, graph, diagnostics and the skill. Offline only."""

import ast
import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote_plus

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import workflow
from limacharlie.commands.hive import _record_from_input
from limacharlie.errors import error_from_status_code
from limacharlie.sdk import _workflow_http as http
from limacharlie.sdk._workflow_wire import _prepare
from limacharlie.sdk.hive import Hive
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import (
    LIVE_CONTROLS,
    Workflows,
    WorkflowsError,
    rollback_policy_document,
    webhook_headers,
    webhook_signed_bytes,
)
from limacharlie.workflow import graph, skills
from limacharlie.workflow.contract import canonical, loads, sha256
from limacharlie.workflow.diagnostics import HINTS, render, render_one
from limacharlie.workflow.project import unpack
from tests.unit.test_workflow_project import BUNDLE

OID = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
ID = "a" * 64
OLD = "b" * 64
OLDER = "c" * 64


@pytest.fixture
def sdk(monkeypatch):
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    return Workflows(Organization(Client(oid=OID, jwt="test-only", is_retry_quota_errors=True)))


@pytest.fixture
def send(monkeypatch):
    sender = Mock()
    monkeypatch.setattr(http, "_http", sender)
    return sender


@pytest.fixture
def cli_sdk(monkeypatch, sdk):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    return sdk


def invoke(*args, input=None):
    return CliRunner().invoke(cli, ["--output", "json", "workflow", *args], input=input)


# ---- keyed starts and webhook signature v2 ----


def _webhook_vectors():
    from importlib.resources import files

    return json.loads(files("limacharlie.workflow").joinpath("vectors.json").read_bytes())["webhook"]


def test_webhook_v2_matches_the_contract_vectors():
    vectors = _webhook_vectors()
    secret, oid = vectors["secret"].encode(), vectors["oid"]
    assert vectors["cases"][1]["signed"] != vectors["cases"][2]["signed"]
    signed_json_bodies = 0
    for case in vectors["cases"]:
        r = case["request"]
        batching = {"key": r.get("key"), "delay_seconds": r.get("delay_seconds"), "flush": r.get("flush", False)}
        body = r["body"].encode()
        signed = webhook_signed_bytes(int(r["timestamp"]), oid, r["workflow"], r["id"], body, **batching)
        assert signed == case["signed"].encode(), case
        assert hmac.new(secret, signed, hashlib.sha256).hexdigest() == case["signature"]
        try:
            is_object = isinstance(json.loads(body), dict)
        except ValueError:
            is_object = False
        if not is_object:
            # webhook_headers only signs JSON object bodies; the text above is still pinned.
            continue
        signed_json_bodies += 1
        headers = webhook_headers(secret, oid, r["workflow"], r["id"], body, timestamp=int(r["timestamp"]), **batching)
        assert headers["X-Workflow-Signature"] == case["signature"]
        # HTTP libraries send header text as Latin-1: the bytes on the wire are the signed UTF-8 ones.
        assert headers.get("X-Workflow-Key", "").encode("latin-1") == r.get("key", "").encode()
        assert headers.get("X-Workflow-Delay") == (str(r["delay_seconds"]) if r.get("delay_seconds") else None)
        assert headers.get("X-Workflow-Flush") == ("1" if r.get("flush") else None)
    assert signed_json_bodies >= 4


def test_webhook_send_puts_the_signed_key_bytes_on_the_wire():
    """A non-ASCII key travels as the UTF-8 bytes the signature covers"""
    vectors = _webhook_vectors()
    case = next(c for c in vectors["cases"] if not c["request"].get("key", "").isascii())
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["key"] = self.headers.get("X-Workflow-Key").encode("latin-1")
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(202)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    _, raw, headers = _prepare("start_webhook_run", vectors["oid"], {**case["request"], "signature": case["signature"]})
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        http._http(f"http://127.0.0.1:{server.server_port}/", "POST", raw, headers, 1024, 10)
        thread.join(30)
    assert seen["key"] == case["request"]["key"].encode()
    assert webhook_headers(b"s" * 32, OID, "score", "e", b"{}", key="\u65e5")["X-Workflow-Key"].encode("latin-1") == "\u65e5".encode()


def test_webhook_v2_refuses_bad_batching_fields():
    body = b'{"detect_id":"d1"}'
    secret = b"s" * 32
    headers = webhook_headers(secret, OID, "score", "evt-1", body, key="ws1", delay_seconds=900, timestamp=123)
    # Moving an event to another key changes the signature: nobody can re-batch it.
    moved = webhook_headers(secret, OID, "score", "evt-1", body, key="ws2", delay_seconds=900, timestamp=123)
    assert moved["X-Workflow-Signature"] != headers["X-Workflow-Signature"]
    for bad in ({"key": ""}, {"key": "a\nb"}, {"key": "k" * 257}, {"delay_seconds": 604801}):
        with pytest.raises(ValueError):
            webhook_headers(secret, OID, "score", "evt-1", body, timestamp=123, **bad)


def test_keyed_start_wire(sdk, send):
    receipt = {"state": "queued", "outcome": "queued", "key": "ws1", "run_id": ID, "source_oid": OID}
    send.return_value = 202, canonical(receipt)
    out = sdk.start_run(workflow="score", inputs={"p": 1}, idempotency_key="k1", key="ws1", delay_seconds=900)
    assert out == receipt
    assert loads(send.call_args.args[2]) == {
        "workflow": "score",
        "inputs": {"p": 1},
        "idempotency_key": "k1",
        "key": "ws1",
        "delay_seconds": 900,
    }
    # A mutation's unverifiable answer is an uncertain outcome, never a success.
    send.return_value = 202, canonical({**receipt, "key": "ws2"})
    with pytest.raises(WorkflowsError, match="outcome_unknown"):
        sdk.start_run(workflow="score", inputs={}, idempotency_key="k2", key="ws1")
    calls = send.call_count
    with pytest.raises(ValueError):
        sdk.start_run(
            workflow="score", inputs={}, idempotency_key="k3", delay_seconds=5, start_at_ms=4102444800000
        )
    assert send.call_count == calls


def test_cli_run_start_keyed(cli_sdk, send, tmp_path):
    send.return_value = 202, canonical({"state": "queued", "outcome": "started", "key": "ws1", "run_id": ID})
    event = tmp_path / "e.json"
    event.write_text('{"p":1}')
    result = invoke(
        "run", "start", "score", "--input-file", str(event), "--idempotency-key", "k1",
        "--key", "ws1", "--delay", "15m", "--flush",
    )
    assert result.exit_code == 0, result.output
    assert loads(send.call_args.args[2]) == {
        "workflow": "score",
        "inputs": {"p": 1},
        "idempotency_key": "k1",
        "key": "ws1",
        "delay_seconds": 900,
        "flush": True,
    }
    assert invoke("run", "start", "score", "--input-file", str(event), "--idempotency-key", "k",
                  "--delay", "8d").exit_code == 4


@pytest.mark.parametrize(
    "text,seconds", [("90", 90), ("90s", 90), ("15m", 900), ("1h30m", 5400), ("7d", 604800), ("0", 0)]
)
def test_parse_duration(text, seconds):
    assert workflow.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "15x", "8d", "1.5h", "-1", "m"])
def test_parse_duration_refuses(text):
    with pytest.raises(ValueError):
        workflow.parse_duration(text)


def test_cli_webhook_sign_v2(tmp_path):
    secret = tmp_path / "secret"
    secret.write_bytes(b"s" * 32)
    body = tmp_path / "body.json"
    body.write_bytes(b'{"p":1}')
    result = CliRunner().invoke(
        cli,
        ["--oid", OID, "--output", "json", "workflow", "webhook", "sign", "score",
         "--secret-file", str(secret), "--delivery-id", "d1", "--file", str(body),
         "--key", "ws1", "--delay", "2m", "--flush"],
    )
    assert result.exit_code == 0, result.output
    out = loads(result.output)
    assert out["key"] == "ws1" and out["delay_seconds"] == 120 and out["flush"] is True
    ts = int(out["timestamp"])
    expected = webhook_headers(b"s" * 32, OID, "score", "d1", b'{"p":1}', key="ws1",
                               delay_seconds=120, flush=True, timestamp=ts)
    assert out["signature"] == expected["X-Workflow-Signature"]


# ---- record batches ----


def test_change_records_refuses_bad_batches_before_sending(sdk, send):
    good = {"table": "t", "key": "a", "op": "put", "value": {"x": 1}}
    bad_batches = [
        [good, dict(good)],
        [{"table": f"t{i}", "key": "a", "op": "delete"} for i in range(5)],
        [{"table": "t", "key": "a", "op": "incr", "by": 1}],
        [{"table": "t", "key": "a", "op": "merge", "value": {"x": 1}, "column": "x"}],
        [dict(good, if_absent=True, if_etag=ID)],
    ]
    for ops in bad_batches:
        with pytest.raises(ValueError):
            sdk.change_records(ops=ops, idempotency_key="k")
    assert send.call_count == 0


def test_change_records_checks_results(sdk, send):
    ops = [
        {"table": "t", "key": "a", "op": "merge", "value": {"x": 1}},
        {"table": "c", "key": "n", "op": "incr", "column": "n", "by": 2},
    ]
    ok = {
        "ok": True,
        "conflicts": [],
        "results": [
            {"table": "t", "key": "a", "action": "merge", "etag": ID, "value": {"x": 1}},
            {"table": "c", "key": "n", "action": "incr", "etag": OLD, "value": {"n": 2}},
        ],
    }
    send.return_value = 200, canonical(ok)
    assert sdk.change_records(ops=ops, idempotency_key="k") == ok
    url, method, raw, *_ = send.call_args.args
    assert url.endswith(f"/v1/workflows/{OID}/records/change") and method == "POST"
    assert loads(raw) == {"ops": ops, "idempotency_key": "k"}
    swapped = dict(ok, results=list(reversed(ok["results"])))
    conflict_elsewhere = {"ok": False, "results": [], "conflicts": [{"table": "x", "key": "a", "reason": "exists"}]}
    partial = {"ok": False, "results": ok["results"][:1], "conflicts": [{"table": "t", "key": "a", "reason": "exists"}]}
    for bad in (swapped, conflict_elsewhere, partial):
        send.return_value = 200, canonical(bad)
        with pytest.raises(WorkflowsError, match="outcome_unknown"):
            sdk.change_records(ops=ops, idempotency_key="k")
    conflict = {"ok": False, "results": [], "conflicts": [{"table": "t", "key": "a", "reason": "table_full"}]}
    send.return_value = 200, canonical(conflict)
    assert sdk.change_records(ops=ops, idempotency_key="k") == conflict


def test_cli_records_verbs(cli_sdk, send):
    send.return_value = 200, canonical(
        {"ok": True, "conflicts": [], "results": [{"table": "runtime_config", "key": "flags", "action": "merge", "etag": ID}]}
    )
    merge = ["--output", "json", "workflow", "records", "merge", "--table", "runtime_config", "--key", "flags",
             "--set", "shadow=true", "--set", "label=blue", "--set", "limit=5"]
    result = CliRunner(mix_stderr=False).invoke(cli, merge)
    assert result.exit_code == 0, result.output
    out = loads(result.stdout)
    sent = loads(send.call_args.args[2])
    assert out["idempotency_key"] == sent["idempotency_key"] and len(sent["idempotency_key"]) == 32
    assert sent["ops"] == [{"table": "runtime_config", "key": "flags", "op": "merge",
                            "value": {"shadow": True, "label": "blue", "limit": 5}}]
    send.return_value = 200, canonical(
        {"ok": True, "conflicts": [], "results": [{"table": "c", "key": "n", "action": "incr", "etag": ID}]}
    )
    result = invoke("records", "incr", "--table", "c", "--key", "n", "--column", "n", "--by", "3",
                    "--idempotency-key", "fixed")
    assert result.exit_code == 0, result.output
    assert loads(send.call_args.args[2]) == {
        "ops": [{"table": "c", "key": "n", "op": "incr", "column": "n", "by": 3}],
        "idempotency_key": "fixed",
    }
    # An explicit by 0 is sent: it is a valid increment that creates the record.
    result = invoke("records", "incr", "--table", "c", "--key", "n", "--column", "n", "--by", "0",
                    "--idempotency-key", "zero")
    assert result.exit_code == 0, result.output
    assert loads(send.call_args.args[2])["ops"] == [{"table": "c", "key": "n", "op": "incr", "column": "n", "by": 0}]
    send.return_value = 200, canonical(
        {"ok": False, "results": [], "conflicts": [{"table": "t", "key": "k", "reason": "etag_mismatch"}]}
    )
    result = invoke("records", "delete", "--table", "t", "--key", "k", "--if-etag", ID)
    assert result.exit_code == 4
    assert loads(send.call_args.args[2])["ops"] == [{"table": "t", "key": "k", "op": "delete", "if_etag": ID}]
    assert invoke("records", "put", "--table", "t", "--key", "k", "--set", "novalue").exit_code == 4


def test_cli_records_shows_the_generated_key_when_the_outcome_is_unknown(cli_sdk, send):
    send.side_effect = OSError("connection lost")
    args = ["--output", "json", "workflow", "records", "delete", "--table", "t", "--key", "k"]
    result = CliRunner(mix_stderr=False).invoke(cli, args)
    assert result.exit_code != 0
    assert f"Idempotency key: {loads(send.call_args.args[2])['idempotency_key']}" in result.stderr.splitlines()


def test_cli_records_get(cli_sdk, send):
    row = {"key": "k", "value": {"x": 1}, "etag": ID}
    send.return_value = 200, canonical({"table": "t", "items": [row]})
    result = invoke("records", "get", "--table", "t", "--key", "k")
    assert result.exit_code == 0, result.output
    assert loads(result.output) == row
    assert loads(send.call_args.args[2]) == {"table": "t", "key": "k", "limit": 1}
    send.return_value = 200, canonical({"table": "t", "items": []})
    assert invoke("records", "get", "--table", "t", "--key", "k").exit_code != 0


# ---- value limits and read projections ----


def _sized(n, overhead):
    """A string that makes canonical JSON of n bytes with overhead other bytes"""
    return "x" * (n - overhead - 2)


def _inputs(n):
    return {"a": _sized(n, len('{"a":}'))}


@pytest.mark.parametrize("limit, call", [
    (512 << 10, lambda sdk, n: sdk.start_run(workflow="score", inputs=_inputs(n), idempotency_key="k")),
    (16 << 10, lambda sdk, n: sdk.start_run(workflow="score", inputs=_inputs(n), key="h", idempotency_key="k")),
    (64 << 10, lambda sdk, n: sdk.signal_run(
        run_id=ID, job_id=OLD, at={"step_id": "s", "path": [], "attempt": 1}, expected_revision="1",
        name="go", value=_sized(n, 0), idempotency_key="k")),
])
def test_values_are_bounded_as_the_service_bounds_them(sdk, send, limit, call):
    send.return_value = 503, b"{}"
    with pytest.raises(WorkflowsError):
        call(sdk, limit)
    assert send.call_count == 1
    with pytest.raises(ValueError):
        call(sdk, limit + 1)
    assert send.call_count == 1


def test_webhook_key_padding_and_keyed_body(sdk, send):
    secret = b"s" * 32
    for key in (" h", "h "):
        with pytest.raises(ValueError, match="space or tab"):
            webhook_headers(secret, OID, "score", "d1", b"{}", key=key)
        with pytest.raises(ValueError, match="space or tab"):
            sdk.start_webhook_run(workflow="score", id="d1", timestamp="1", signature=ID, body="{}", key=key)
    webhook_headers(secret, OID, "score", "d1", canonical(_inputs(16 << 10)), key="h")
    webhook_headers(secret, OID, "score", "d1", canonical(_inputs(64 << 10)))
    with pytest.raises(ValueError, match="16 KiB"):
        webhook_headers(secret, OID, "score", "d1", canonical(_inputs((16 << 10) + 1)), key="h")
    assert not send.called


def test_run_graph_page_holds_one_plan(sdk, send):
    def reply(n):
        node = {"scope": [], "use": "run", "states": {"succeeded": 1}, "attempts": 1, "job_ids": [],
                "values_available": False}
        return 200, canonical({"run_id": ID, "items": [dict(node, step_id=f"s{i}") for i in range(n)]})

    send.return_value = reply(512)
    assert len(sdk.get_run_graph(run_id=ID)["items"]) == 512
    send.return_value = reply(101)
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_run_graph(run_id=ID, limit=100)


JOB = {"job_id": OLD, "at": {"step_id": "enrich", "path": [], "attempt": 1}, "state": "failed", "revision": "3"}
CHILD = "c" * 64


def test_jobs_state_filter(sdk, send):
    page = {"items": [dict(JOB, reason="child_outcome", child_run_id=CHILD)], "cursor": "c1"}
    send.side_effect = [(200, canonical(p)) for p in (page, {"items": [], "cursor": "c2"}, {"items": [JOB]})]
    pages = list(sdk.pages("list_jobs", run_id=ID, state="failed"))
    # An empty page with a cursor is not the end.
    assert [len(p["items"]) for p in pages] == [1, 0, 1] and pages[0]["items"][0]["child_run_id"] == CHILD
    sent = [loads(c.args[2]) for c in send.call_args_list]
    assert sent == [{"state": "failed", **c} for c in ({}, {"cursor": "c1"}, {"cursor": "c2"})]
    send.side_effect = None
    send.return_value = 200, canonical({"items": [dict(JOB, state="completed")]})
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.list_jobs(run_id=ID, state="failed")
    calls = send.call_count
    for state in ("succeeded", "FAILED", ""):
        with pytest.raises(ValueError):
            sdk.list_jobs(run_id=ID, state=state)
    assert send.call_count == calls


def test_cli_run_jobs_pages(cli_sdk, send):
    run = CliRunner(mix_stderr=False).invoke
    jobs = ["--output", "json", "workflow", "run", "jobs", "--run-id", ID, "--state", "failed"]
    first, last = {"items": [JOB], "cursor": "c 1"}, {"items": [dict(JOB, child_run_id=CHILD)]}
    send.side_effect = [(200, canonical(first))]
    result = run(cli, jobs)
    # One page is still valid JSON on stdout, and it says that it is not all.
    assert result.exit_code == 0 and loads(result.stdout) == first
    assert result.stderr == "There is more: add --all, or repeat the command with --cursor='c 1'\n"
    send.side_effect = [(200, canonical(p)) for p in (first, {"items": [], "cursor": "c2"}, last)]
    result = run(cli, [*jobs, "--all"])
    assert result.exit_code == 0 and result.stderr == ""
    assert loads(result.stdout) == {"items": [*first["items"], *last["items"]]}
    assert loads(send.call_args.args[2]) == {"state": "failed", "limit": 100, "cursor": "c2"}
    send.side_effect = [(200, canonical(first)), (429, canonical({"error": "quota exceeded"}))]
    result = run(cli, [*jobs, "--all"])
    assert result.exit_code == 4
    assert result.stderr == "The list is incomplete (budget_exceeded): resume with --cursor='c 1'\n"
    assert loads(result.stdout)["items"] == first["items"] and loads(result.stdout)["cursor"] == "c 1"
    # A list that was begun too long ago does not go on from its cursor.
    stale = 400, canonical({"error_code": "invalid", "reason_code": "REQUEST_INVALID", "field": "cursor", "retryable": False})
    send.side_effect = [(200, canonical(first)), stale]
    result = run(cli, [*jobs, "--all"])
    assert result.exit_code == 4 and "cursor" not in loads(result.stdout)
    assert "Read it again from the start" in result.stderr and "resume" not in result.stderr
    send.side_effect = [stale]
    result = run(cli, [*jobs, "--cursor", "c 1"])
    assert result.exit_code == 4 and "Read it again from the start" in loads(result.stderr)["hint"]
    send.side_effect = None
    result = run(cli, [*jobs[:-1], "succeeded"])
    assert result.exit_code == 2 and "needs_resolution" in result.stderr


WAIT = dict(JOB, state="signal", revision="7")
RECEIPT = {"run_id": ID, "state": "accepted", "revision": "8", "release_sha256": ID, "artifact_sha256": ID}


@pytest.fixture
def signal(cli_sdk, send, tmp_path):
    """`run signal` of a run with these waiting jobs, and the requests it sent"""
    answer = tmp_path / "answer.json"
    answer.write_text('{"ok": true}')

    def run(jobs, *args):
        send.reset_mock()
        send.side_effect = [*((200, canonical(p)) for p in jobs), (202, canonical(RECEIPT))]
        result = CliRunner(mix_stderr=False).invoke(cli, [
            "--output", "json", "workflow", "run", "signal", "--run-id", ID, "--name", "go",
            "--value-file", str(answer), *args,
        ])
        return result, [loads(c.args[2]) for c in send.call_args_list]

    return run


def test_cli_signal_goes_to_the_next_wait(signal):
    """Without a step or job nothing is read first: the run may not wait yet"""
    result, sent = signal([])
    key = sent[0]["idempotency_key"]
    assert result.exit_code == 0 and sent == [{"name": "go", "value": {"ok": True}, "idempotency_key": key}]
    assert f"--idempotency-key {key}" in result.stderr


def test_cli_signal_reads_the_job_from_the_run(signal, send, tmp_path):
    result, sent = signal([{"items": [], "cursor": "c1"}, {"items": [WAIT]}], "--step", "enrich")
    assert result.exit_code == 0 and loads(result.stdout) == RECEIPT
    assert [r.get("state") for r in sent] == ["signal", "signal", None]
    head, line = result.stderr.splitlines()
    again = loads(line.encode())
    assert head.startswith("Sending to the step enrich") and again.keys() == {
        "job_id", "at", "expected_revision", "idempotency_key"
    }
    assert f"/runs/{ID}/" in str(send.call_args.args) and sent[-1] == {
        "job_id": OLD, "at": WAIT["at"], "expected_revision": "7", "name": "go", "value": {"ok": True},
        "idempotency_key": again["idempotency_key"],
    }
    # The printed request is the exact retry: it does not look at the run again.
    retry = tmp_path / "again.json"
    retry.write_text(line)
    result, repeated = signal([], "--file", str(retry))
    assert result.exit_code == 0 and result.stderr == "" and repeated == sent[-1:]
    result, sent = signal([{"items": [WAIT]}], "--step", "enrich", "--idempotency-key", "mine")
    assert result.exit_code == 0 and '"mine"' in result.stderr and sent[-1]["idempotency_key"] == "mine"


def test_cli_signal_chooses_between_waits(signal):
    items = [dict(WAIT, job_id=j, at=dict(WAIT["at"], step_id="each_wait", path=[{"scope": "each", "key": k}]))
             for j, k in ((ID, "a"), (OLDER, "b"))]
    jobs = [{"items": [WAIT, *items]}]
    result, sent = signal(jobs, "--step", "enrich")
    assert result.exit_code == 0 and sent[-1]["job_id"] == OLD
    result, sent = signal(jobs, "--step", "each_wait")
    assert result.exit_code == 4 and "Choose a job ID" in result.stderr and len(sent) == 1
    result, sent = signal(jobs, "--job-id", OLDER)
    assert result.exit_code == 0 and sent[-1]["at"] == items[1]["at"]


@pytest.mark.parametrize("jobs, args, message", [
    ([WAIT], ("--step", "other"), "that step does not wait for a signal now"),
    ([WAIT], ("--job-id", OLDER), "that job does not wait for a signal now"),
    ([], ("--step", "enrich", "--idempotency-key", "k"), "If you sent this signal before, it may have arrived"),
])
def test_cli_signal_without_a_wait_sends_nothing(signal, jobs, args, message):
    result, sent = signal([{"items": jobs}], *args)
    assert result.exit_code == 4 and message in result.stderr and len(sent) == 1


def test_cli_signal_names_a_missing_run(cli_sdk, send):
    result = invoke("run", "signal", "--name", "go")
    assert result.exit_code == 4 and "--run-id is required" in result.output and not send.called


def test_cli_signal_with_every_option_reads_nothing(signal, tmp_path):
    at = tmp_path / "at.json"
    at.write_bytes(canonical(WAIT["at"]))
    given = ["--job-id", OLD, "--at-file", str(at), "--expected-revision", "7", "--idempotency-key", "k"]
    result, sent = signal([], *given)
    assert result.exit_code == 0 and result.stderr == "" and len(sent) == 1 and sent[0]["name"] == "go"
    for args, message in ((given[:4], "together"), ([*given, "--step", "enrich"], "--step is for finding")):
        result, sent = signal([], *args)
        assert result.exit_code == 4 and message in result.stderr and not sent


def test_cli_child_runs_can_be_copied(cli_sdk, send):
    """A table cuts long values, so it lists the child runs below"""
    run = CliRunner(mix_stderr=False).invoke
    at = {"step_id": "enrich", "path": [{"scope": "each", "key": "2"}], "attempt": 1}
    send.return_value = 200, canonical({"items": [JOB, dict(JOB, at=at, reason="child_outcome", child_run_id=CHILD)]})
    result = run(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", ID])
    assert result.exit_code == 0 and "child_outcome" in result.stdout
    assert f"  each[2]/enrich  {CHILD}\n" in result.stdout
    node = {"step_id": "enrich", "scope": ["each"], "use": "lc/subflow", "states": {"failed": 2}, "attempts": 2,
            "job_ids": [], "child_run_ids": [CHILD, OLD], "values_available": False}
    send.return_value = 200, canonical({"run_id": ID, "items": [node]})
    result = run(cli, ["--output", "table", "workflow", "run", "graph", "--run-id", ID])
    assert result.exit_code == 0 and "failed: 2" in result.stdout
    assert f"  each/enrich  {CHILD}\n  each/enrich  {OLD}\n" in result.stdout
    result = run(cli, ["--output", "json", "workflow", "run", "graph", "--run-id", ID])
    assert loads(result.stdout)["items"] == [node]


@pytest.mark.parametrize("columns", ["200", "80", "20"])
def test_cli_graph_never_cuts_the_error_route(cli_sdk, send, monkeypatch, columns):
    """A failure that took its error route is a completed step: only this count tells"""
    monkeypatch.setenv("COLUMNS", columns)
    node = {"step_id": "enrich", "scope": [], "use": "python", "states": {"completed": 1200, "failed": 34, "timed_out": 5},
            "attempts": 1, "job_ids": [], "values_available": False, "branches": {"error": 1100}}
    choice = dict(node, step_id="choice", use="branch", states={"completed": 7}, branches={"else": 3, "then": 4})
    send.return_value = 200, canonical({"run_id": ID, "items": [node, choice]})
    run = CliRunner(mix_stderr=False).invoke
    graph = ["workflow", "run", "graph", "--run-id", ID]
    result = run(cli, ["--output", "table", *graph])
    assert result.exit_code == 0
    assert result.stdout.endswith("\nFailed, then took the error route (times):\n  enrich  1100\n")
    # What went wrong comes before what may be cut.
    assert columns == "20" or "failed: 34" in result.stdout.split("\nFailed, then")[0]
    assert "error route" not in run(cli, ["--fields", "step", "--output", "table", *graph]).stdout
    assert run(cli, ["--quiet", "--output", "table", *graph]).stdout == ""
    assert loads(run(cli, ["--output", "json", *graph]).stdout)["items"] == [node, choice]


def test_cli_steps_table_edges(cli_sdk, send, tmp_path):
    run = CliRunner(mix_stderr=False).invoke
    jobs = ["--output", "table", "workflow", "run", "jobs", "--run-id", ID]
    at = {"step_id": "enrich", "path": [{"scope": "each", "key": "\x1b[2J\x9b"}], "attempt": 1}
    page = {"items": [dict(JOB, at=at, child_run_id=CHILD)], "cursor": "c 1"}
    send.side_effect = [(200, canonical(page)), (429, canonical({"error": "quota exceeded"}))]
    result = run(cli, [*jobs, "--all"])
    # The table has no cursor, so stderr names it.
    assert result.exit_code == 4 and "--cursor='c 1'" in result.stderr
    assert "\x1b" not in result.stdout and "\x9b" not in result.stdout
    assert result.stdout.endswith(f"/enrich  {CHILD}\n")
    send.side_effect = [(200, canonical({"items": [], "cursor": "c2"}))]
    result = run(cli, jobs)
    assert result.exit_code == 0 and "--cursor=c2" in result.stderr
    request = tmp_path / "request.json"
    request.write_bytes(canonical({"run_id": ID, "state": "failed", "cursor": "c2"}))
    send.side_effect = [(200, canonical(p)) for p in ({"items": [], "cursor": "c3"}, {"items": [JOB]})]
    result = run(cli, ["workflow", "run", "jobs", "--file", str(request), "--all"])
    assert result.exit_code == 0
    assert [loads(c.args[2])["cursor"] for c in send.call_args_list[-2:]] == ["c2", "c3"]
    # Here --fields names columns, and the list of child runs is one of them.
    send.side_effect = [(200, canonical(page))]
    result = run(cli, ["--fields", "step,state", *jobs])
    assert "failed" in result.stdout and "enrich" in result.stdout and CHILD not in result.stdout


@pytest.mark.parametrize("command", ["jobs", "events", "graph"])
def test_cli_run_pages_to_a_file(cli_sdk, send, tmp_path, command):
    run = CliRunner(mix_stderr=False).invoke
    out = tmp_path / "page.json"
    page = {"items": [], "cursor": "c 1", **({"run_id": ID} if command == "graph" else {})}
    send.return_value = 200, canonical(page)
    result = run(cli, ["--output", "json", "workflow", "run", command, "--run-id", ID, "--out", str(out)])
    assert result.exit_code == 0 and loads(result.stdout) == {"saved": True}
    assert loads(out.read_bytes()) == page and "--cursor='c 1'" in result.stderr


def test_cli_all_jobs_to_a_file_keep_the_cursor(cli_sdk, send, tmp_path):
    out = tmp_path / "jobs.json"
    send.side_effect = [(200, canonical({"items": [JOB], "cursor": "c 1"})), (429, canonical({"error": "quota exceeded"}))]
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", ID, "--all", "--out", str(out)]
    )
    assert result.exit_code == 4 and "--cursor='c 1'" in result.stderr
    saved = loads(out.read_bytes())
    assert saved["items"] == [JOB] and saved["cursor"] == "c 1" and saved["ok"] is False


def test_step_io_carries_values_only_when_available(sdk, send):
    base = {"run_id": ID, "job_id": OLD, "input_truncated": False, "output_truncated": False}
    refused = dict(base, available=False, reason="inspection_expired")
    for reply, valid in (
        (dict(base, available=True, input={"a": 1}), True),
        (refused, True),
        (dict(refused, input={"a": 1}), False),
        (dict(refused, output_truncated=True), False),
    ):
        send.return_value = 200, canonical(reply)
        if valid:
            assert sdk.get_step_io(run_id=ID, job_id=OLD) == reply
        else:
            with pytest.raises(WorkflowsError, match="invalid_response"):
                sdk.get_step_io(run_id=ID, job_id=OLD)


def test_step_io_is_of_the_requested_step(sdk, send):
    reply = {
        "run_id": ID, "job_id": OLD, "available": True, "input": {"a": 1}, "input_truncated": False,
        "output_truncated": False,
    }
    for step in ("other", None):
        send.return_value = 200, canonical({**reply, "step_id": step} if step else reply)
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.get_step_io(run_id=ID, job_id=OLD, step_id="enrich")
    send.return_value = 200, canonical({**reply, "step_id": "enrich"})
    assert sdk.get_step_io(run_id=ID, job_id=OLD, step_id="enrich")["input"] == {"a": 1}


@pytest.mark.parametrize(
    "reason", ["inspection_disabled", "inspection_expired", "authorization_revoked", "not_evaluated"]
)
def test_step_io_says_why_a_requested_step_has_no_values(sdk, send, reason):
    reply = {
        "run_id": ID, "job_id": OLD, "available": False, "reason": reason, "input_truncated": False,
        "output_truncated": False,
    }
    for answer in (reply, {**reply, "step_id": "enrich"}):
        send.return_value = 200, canonical(answer)
        assert sdk.get_step_io(run_id=ID, job_id=OLD, step_id="enrich") == answer
    send.return_value = 200, canonical({**reply, "step_id": "other"})
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.get_step_io(run_id=ID, job_id=OLD, step_id="enrich")


# ---- rollback ----

RELEASE_POLICY = {
    "version": 3,
    "package_sha256": OLD,
    "profile_sha256": OLD,
    "profile": "default",
    "allow_manual": True,
    "paused": True,
    "max_active": 5,
}
LIVE_POLICY = {
    "version": 3,
    "package_sha256": ID,
    "profile_sha256": ID,
    "profile": "next",
    "allow_manual": True,
    "require_review": True,
    "max_active": 50,
    "keep_releases": 3,
    "queue": {"max_per_key": 10, "max_total": 100, "ttl_seconds": 300},
}


def test_rollback_document_keeps_live_controls():
    policy = rollback_policy_document(RELEASE_POLICY, LIVE_POLICY)
    assert policy["package_sha256"] == OLD and policy["profile"] == "default"
    # Executable fields come from the release: review was off then.
    assert "require_review" not in policy
    # Live controls come from today's record: the old release's pause does not come back.
    assert "paused" not in policy
    assert policy["max_active"] == 50 and policy["keep_releases"] == 3
    assert policy["queue"] == LIVE_POLICY["queue"]
    assert set(LIVE_CONTROLS) >= {"paused", "queue", "source_orgs", "monitor", "keep_releases"}
    with pytest.raises(ValueError):
        rollback_policy_document(dict(RELEASE_POLICY, profile=7), LIVE_POLICY)


def _history():
    def entry(release, package, live):
        return {
            "release_sha256": release, "package_sha256": package, "profile": "default",
            "selected_ms": 1, "author": "user:a", "live": live,
            "policy": dict(RELEASE_POLICY, package_sha256=package),
        }
    return [entry(ID, ID, True), entry(OLD, OLD, False), entry(OLDER, OLDER, False)]


@pytest.fixture
def rollback_sdk(sdk, monkeypatch):
    calls = {}
    monkeypatch.setattr(sdk, "release_history", lambda workflow: _history())
    monkeypatch.setattr(
        sdk, "get_record",
        lambda hive, name: {"data": LIVE_POLICY, "sys_mtd": {"etag": "e1", "write_version": "w1"}},
    )

    def save_policy(name, policy, *, etag, expected_version):
        calls["save"] = (name, policy, etag, expected_version)
        return {"name": name}

    monkeypatch.setattr(sdk, "save_policy", save_policy)
    monkeypatch.setattr(sdk, "get_activation_status", lambda workflow: {"workflow": workflow, "state": "ready"})
    return sdk, calls


def test_rollback_policy(rollback_sdk):
    sdk, calls = rollback_sdk
    out = sdk.rollback_policy("score", back=2)
    assert out["release"]["release_sha256"] == OLDER
    name, policy, etag, version = calls["save"]
    assert (name, etag, version) == ("score", "e1", "w1")
    assert policy["package_sha256"] == OLDER and policy["max_active"] == 50
    assert out["status"]["state"] == "ready"
    assert sdk.rollback_policy("score", to=OLD)["release"]["release_sha256"] == OLD
    for kwargs in ({"to": "d" * 64}, {"to": ID}, {"back": 3}, {"back": 0}, {}, {"to": OLD, "back": 1}):
        with pytest.raises(ValueError):
            sdk.rollback_policy("score", **kwargs)


# A record's system metadata as the service returns it, with a key this SDK does not know.
SYS_MTD = {
    "etag": "etag-1", "write_version": "version-1", "guid": "read-guid", "created_by": "read-creator",
    "created_at": 111222333, "last_author": "read-author", "last_mod": 444555666,
    "last_content_author_person": "read-person",
}


def _only_preconditions(sent):
    text = unquote_plus(sent if isinstance(sent, str) else sent.decode())
    return "etag-1" in text and not any(
        str(v) in text for k, v in SYS_MTD.items() if k not in ("etag", "write_version")
    ) and "sys_mtd" not in text and "last_content_author_person" not in text


def test_policy_read_modify_write_sends_only_the_preconditions(sdk, send):
    receipt = {
        "record_id": {"hive": {"name": "workflow_policy", "partition": OID}, "name": "score", "guid": "g"},
        "etag": "etag-2", "write_version": "version-2",
    }
    record = {"data": LIVE_POLICY, "usr_mtd": {"enabled": True}, "sys_mtd": SYS_MTD}
    send.return_value = 200, canonical(record)
    read = sdk.get_record("workflow_policy", "score")
    assert read["sys_mtd"]["last_content_author_person"] == "read-person"
    send.return_value = 200, canonical(receipt)
    sdk.save_policy(
        "score", {**read["data"], "paused": True},
        etag=read["sys_mtd"]["etag"], expected_version=read["sys_mtd"]["write_version"],
    )
    form = parse_qs(send.call_args.args[2].decode())
    assert set(form) == {"data", "etag", "expected_version"}
    assert _only_preconditions(send.call_args.args[2])

    history = {"workflow": "score", "items": _history()}
    status = {"workflow": "score", "state": "ready"}
    send.side_effect = [(200, canonical(d)) for d in (record, history, receipt, status)]
    sdk.rollback_policy("score", back=1)
    assert _only_preconditions(send.call_args_list[-2].args[2])


def test_hive_record_read_modify_write_sends_only_the_etag():
    raw = {"data": {"v": 1}, "usr_mtd": {"enabled": True, "tags": ["prod"]}, "sys_mtd": SYS_MTD}
    client = Mock(oid=OID)
    client.request.return_value = raw
    org = Mock(oid=OID, client=client)
    hive = Hive(org, "workflow_table")
    record = hive.get("scores")
    record.data["v"] = 2
    hive.set(record)
    # `hive get` piped into `hive set` sends the same.
    hive.set(_record_from_input("scores", raw))
    writes = [c.kwargs["params"] for c in client.request.call_args_list if c.args[0] == "POST"]
    assert len(writes) == 2
    for params in writes:
        assert set(params) == {"data", "usr_mtd", "etag"} and _only_preconditions(json.dumps(params))


def _usage(first=1, count=0, cursor=None, runs="7"):
    usage = dict.fromkeys(
        ("provider_calls", "cpu_ms", "memory_mib_ms", "storage_bytes", "egress_bytes", "ai_tokens", "cost_micros"), "0")
    usage["run_count"] = runs
    if count:
        usage["sources"] = [
            {"source_oid": f"00000000-0000-4000-8000-{n:012d}", "run_count": "1", "event_count": "2"}
            for n in range(first, first + count)
        ]
    if cursor:
        usage["cursor"] = cursor
    return usage


def _requests(send):
    return [loads(call.args[2]) for call in send.call_args_list]


def test_usage_by_source_follows_every_page(sdk, send):
    pages = [_usage(1, 100, "c1"), _usage(101, 100, "c2"), _usage(201, 1)]
    send.side_effect = [(200, canonical(page)) for page in pages]
    usage = sdk.usage_by_source("2026-12", workflow="score")
    assert usage["sources"] == [row for page in pages for row in page["sources"]]
    # The totals are the month's, not summed over the pages.
    assert usage["run_count"] == "7" and "cursor" not in usage
    query = {"period": "2026-12", "by": "source", "workflow": "score", "limit": 100}
    assert _requests(send) == [query, {**query, "cursor": "c1"}, {**query, "cursor": "c2"}]
    send.side_effect = [(200, canonical(_usage()))]
    assert sdk.usage_by_source("2026-12") == {**_usage(), "sources": []}


@pytest.mark.parametrize("last", [
    _usage(3, 1, runs="8"),  # other totals
    _usage(2, 1),  # a source already read
    _usage(3, 1, "c1"),  # the same cursor again
    _usage(cursor="c2"),  # a cursor after no source
])
def test_usage_by_source_never_returns_a_partial_list(sdk, send, last):
    send.side_effect = [(200, canonical(_usage(1, 2, "c1"))), (200, canonical(last))]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.usage_by_source("2026-12")


def test_run_usage_checks_the_request_and_the_page(sdk, send):
    for query in ({"cursor": "c1"}, {"limit": 5}, {"by": "source", "limit": 101}):
        with pytest.raises(ValueError):
            sdk.run_usage(period="2026-12", **query)
    send.assert_not_called()
    by_source = {"by": "source", "limit": 2}
    unordered = _usage(1, 2)
    unordered["sources"].reverse()
    for query, page, ok in (
        ({}, _usage(), True),
        ({}, _usage(1, 1), False),
        (by_source, _usage(1, 2, "c1"), True),
        (by_source, _usage(), True),
        (by_source, _usage(1, 3), False),
        (by_source, unordered, False),
        ({"by": "source"}, _usage(1, 100, "c1"), True),
        ({"by": "source"}, _usage(1, 101), False),
    ):
        send.return_value = 200, canonical(page)
        if ok:
            assert sdk.run_usage(period="2026-12", **query) == page
            # The transport is told to accept a page of that size.
            assert send.call_args.args[4] >= len(canonical(page))
        else:
            with pytest.raises(WorkflowsError, match="invalid_response"):
                sdk.run_usage(period="2026-12", **query)


DAY = {
    **_usage(), "runs_started": "3", "started_by_trigger": {"dr": "2", "manual": "1"}, "python_steps": "4",
    "python_ms": "900", "python_ms_at_least_10s": "40000", "steps_by_kind": {"python": "4", "later_kind": "1"},
    "runs_by_python_time": {"up_to_10s": "3"}, "runs_by_steps": {"up_to_10": "3"}, "kept_bytes": "77",
}


def test_run_usage_takes_a_month_or_a_day(sdk, send):
    send.return_value = 200, canonical(DAY)
    for period in ("2026-12", "2026-12-25", "2028-02-29"):
        assert sdk.run_usage(period=period) == DAY
        assert _requests(send)[-1] == {"period": period}
    send.reset_mock()
    for period in ("2026-13", "2026-12-32", "2026-02-29", "2026-12-5", "2026", "20261225", "2026-12-25T00", "2026-12-25\n"):
        with pytest.raises(ValueError, match="YYYY-MM or a day as YYYY-MM-DD"):
            sdk.run_usage(period=period)
    with pytest.raises(ValueError, match="by: source needs a month"):
        sdk.usage_by_source("2026-12-25")
    # A budget is for a month.
    with pytest.raises(ValueError, match="month as YYYY-MM$"):
        sdk.get_run_budget(period="2026-12-25")
    send.assert_not_called()


def test_usage_by_source_checks_the_numbers_by_day_too(sdk, send):
    first = {**DAY, **_usage(1, 2, "c1")}
    send.side_effect = [(200, canonical(first)), (200, canonical({**DAY, **_usage(3, 1)}))]
    assert sdk.usage_by_source("2026-12") == {**DAY, **_usage(1, 3)}
    send.side_effect = [(200, canonical(first)), (200, canonical({**DAY, **_usage(3, 1), "python_ms": "901"}))]
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.usage_by_source("2026-12")


@pytest.mark.parametrize("output", ["json", "table"])
def test_cli_usage_of_a_day(cli_sdk, send, output):
    send.return_value = 200, canonical(DAY)
    result = CliRunner().invoke(cli, ["--output", output, "workflow", "usage", "--period", "2026-12-25"])
    assert result.exit_code == 0, result.output
    assert _requests(send) == [{"period": "2026-12-25"}]
    if output == "json":
        assert loads(result.output) == DAY
    else:
        assert "python_ms_at_least_10s" in result.output and "40000" in result.output
    assert invoke("usage", "--period", "2026-12-25", "--by", "source").exit_code == 4
    assert send.call_count == 1


def test_cli_usage_by_source(cli_sdk, send):
    query = {"period": "2026-12", "by": "source", "limit": 100}
    args = ("usage", "--period", "2026-12", "--by", "source")
    send.side_effect = [(200, canonical(_usage(1, 2, "c1"))), (200, canonical(_usage(3, 1)))]
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    assert loads(result.output) == _usage(1, 3)
    assert _requests(send) == [query, {**query, "cursor": "c1"}]
    # With --limit or --cursor the caller pages.
    send.reset_mock()
    send.side_effect = [(200, canonical(_usage(1, 2, "c1")))]
    result = invoke(*args, "--limit", "2")
    assert loads(result.output) == _usage(1, 2, "c1")
    assert _requests(send) == [{**query, "limit": 2}]
    assert invoke("usage", "--period", "2026-12", "--by", "workflow").exit_code == 2
    calls = send.call_count
    for option in (("--limit", "2"), ("--cursor", "c1")):
        refused = invoke("usage", "--period", "2026-12", *option)
        assert refused.exit_code == 4 and "--cursor and --limit need --by source" in refused.output
    assert send.call_count == calls


def test_rollback_back_needs_a_live_release(rollback_sdk, monkeypatch):
    sdk, calls = rollback_sdk
    monkeypatch.setattr(sdk, "release_history", lambda workflow: [dict(e, live=False) for e in _history()])
    with pytest.raises(ValueError, match="no release is live"):
        sdk.rollback_policy("score", back=1)
    assert "save" not in calls
    assert sdk.rollback_policy("score", to=ID)["release"]["release_sha256"] == ID


def test_rollback_policy_failures_name_the_release(rollback_sdk, monkeypatch):
    sdk, _ = rollback_sdk
    monkeypatch.setattr(sdk, "get_activation_status", Mock(side_effect=WorkflowsError("unavailable", 503)))
    out = sdk.rollback_policy("score", back=1)
    # The policy was written: a failed status read must not look like a failed rollback.
    assert out["write"] == {"name": "score"}
    assert out["status"] == {"workflow": "score", "state": "unknown", "reason": "unavailable"}
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    rollback = ["--output", "json", "workflow", "rollback", "score", "--back", "1"]
    result = CliRunner(mix_stderr=False).invoke(cli, rollback)
    assert result.exit_code == 0 and loads(result.stdout)["status"]["state"] == "unknown"
    assert "The policy was written, but its status could not be read" in result.stderr

    monkeypatch.setattr(sdk, "save_policy", Mock(side_effect=WorkflowsError("outcome_unknown", 502)))
    with pytest.raises(WorkflowsError, match="outcome_unknown") as caught:
        sdk.rollback_policy("score", back=1)
    assert caught.value.release_sha256 == OLD
    result = CliRunner(mix_stderr=False).invoke(cli, rollback)
    assert result.exit_code != 0
    error = json.loads(result.stderr)
    assert error["release_sha256"] == OLD and f"--to {OLD}" in error["hint"]


# The service's own bodies for a Hive write that did not happen or may have.
@pytest.mark.parametrize("status, body, want", [
    (422, {"error_code": "unprocessable", "reason_code": "PACKAGE_MISMATCH", "field": "package_sha256",
           "retryable": False, "http_status": 422, "error": "PACKAGE_MISMATCH"},
     ("unprocessable", "PACKAGE_MISMATCH", "package_sha256", False)),
    (409, {"error_code": "conflict", "reason_code": "PACKAGE_PENDING", "field": "package_sha256", "retryable": True,
           "http_status": 409, "error": "PACKAGE_PENDING"}, ("conflict", "PACKAGE_PENDING", "package_sha256", True)),
    (503, {"error_code": "unavailable", "retryable": True, "http_status": 503, "error": "unavailable"},
     ("unavailable", None, None, True)),
    (502, {"error": "write outcome unknown", "error_code": "WRITE_OUTCOME_UNKNOWN", "retryable": False},
     ("outcome_unknown", None, None, False)),
    # A write without a version: any failure comes back as a 400.
    (400, {"error": "deadline exceeded", "retry": True}, ("outcome_unknown", None, None, False)),
    (400, {"error": "deadline exceeded", "retry": False}, ("outcome_unknown", None, None, False)),
    (400, {"error": "lc_error_code:INVALID_RECORD - x", "retry": False}, ("invalid", None, None, False)),
    (400, {"error": "invalid workflow record"}, ("invalid", None, None, False)),
])
def test_hive_write_errors_keep_the_reason(status, body, want):
    e = http._error("hive", status, body, True)
    assert (e.error_code, e.reason_code, e.field, bool(e.retryable)) == want


_PAST_EXPIRY = ("the expiry of the record is in the past: it must be a later time, in milliseconds since 1970, "
                "or 0 for no expiry")
_REFUSED = {"error_code": "invalid", "field": "dr_rules[1]", "retryable": False, "http_status": 400,
            "error": "dr_rules[1] must be a string, not a number"}


@pytest.mark.parametrize("op, body, message", [
    ("hive", _REFUSED, "dr_rules[1] must be a string, not a number"),
    # The record store has rules of its own and answers with its error code.
    ("hive", {"error": "lc_error_code:INVALID - workflow_policy/score: http_hosts[0] must not be an IP address",
              "retry": False}, "workflow_policy/score: http_hosts[0] must not be an IP address"),
    # An expiry in the past has only a code there, inside another one.
    *[("hive", {"error": code, "retry": retry}, _PAST_EXPIRY) for retry in (False, True)
      for code in ("lc_error_code:INVALID - lc_error_code:INVALID_EXPIRY_TIME", "lc_error_code:INVALID_EXPIRY_TIME")],
    ("hive", dict(_REFUSED, error="a\x1b[31m\nb"), "a [31m b"),
    ("hive", dict(_REFUSED, error="x" * 5000), "x" * 1024 + "..."),
    ("hive", {"error": "lc_error_code:INVALID - workflow_policy/score: identity must be hive://secret/<name>",
              "retry": False}, "workflow_policy/score: identity must be hive://secret/<name>"),
    ("hive", {"error": 'lc_error_code:INVALID - workflow_policy/score: inspect_fields[0] must start with a step id or "input"',
              "retry": False}, 'workflow_policy/score: inspect_fields[0] must start with a step id or "input"'),
    # An earlier record store showed values: its text is dropped, not its code.
    ("hive", {"error": "lc_error_code:INVALID - workflow_connection/slack: secret hive://secret/canary: this write binds "
                       "the connection's secrets, so the workflow would use that secret", "retry": False}, None),
    ("hive", {"error": 'lc_error_code:INVALID - workflow_policy/score: workflow_policy: http_hosts[0]: host "canary" '
                       "must be lowercase", "retry": False}, None),
    ("hive", {"error": 'lc_error_code:INVALID - workflow_policy/score: owner "canary" is wrong', "retry": False}, None),
    ("hive", {"error": 'lc_error_code:INVALID - workflow_policy/score: letters, "_" or "-"', "retry": False},
     'workflow_policy/score: letters, "_" or "-"'),
    # No sentence, or a text that is not about a record.
    ("hive", dict(_REFUSED, error="invalid"), None),
    ("hive", {"error": "proxy text"}, None),
    ("hive", {"error": "lc_error_code:QUOTA - private text"}, None),
    ("start_run", _REFUSED, None),
])
def test_refused_record_says_what_is_wrong(op, body, message, monkeypatch, sdk):
    e = http._error(op, 400, body, True)
    assert (e.error_code, e.message) == ("invalid", message)
    assert e.raw_message == ("invalid" if message is None else f"invalid: {message}")
    monkeypatch.setattr(sdk, "rollback_policy", Mock(side_effect=e))
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    result = CliRunner(mix_stderr=False).invoke(cli, ["workflow", "rollback", "score", "--back", "1"])
    shown = json.loads(result.stderr)
    assert result.exit_code == 4 and shown["error"] == "invalid" and shown["error_code"] == "invalid"
    assert shown.get("message") == message and shown["field"] == e.field


def _error_body(code, retryable=False, **more):
    return dict(more, error_code=code, retryable=retryable)


@pytest.mark.parametrize("op", ["start_run", "signal_run", "decide", "add_review", "revoke", "cancel_run", "get_run"])
@pytest.mark.parametrize("status, body, want", [
    # The service knows more reasons than the contract of this version.
    (429, _error_body("budget_exceeded", reason_code="LIMIT_REACHED", field="max_starts_per_hour", retry_after_ms=9,
                      message="max_starts_per_hour is reached: the policy allows 100 runs an hour"),
     ("budget_exceeded", "LIMIT_REACHED", "max_starts_per_hour",
      "max_starts_per_hour is reached: the policy allows 100 runs an hour")),
    (403, _error_body("denied", reason_code="POLICY_PAUSED", field="paused"), ("denied", "POLICY_PAUSED", "paused", None)),
    (400, _error_body("invalid", message="a\x1b[31m\nb"), ("invalid", None, None, "a [31m b")),
    (413, _error_body("invalid", reason_code="REQUEST_INVALID", message="the request body must be at most 1 MiB"),
     ("invalid", "REQUEST_INVALID", None, "the request body must be at most 1 MiB")),
    (503, _error_body("unavailable", True, reason_code="ENGINE_OLDER_THAN_PACKAGE", field="package_sha256"),
     ("unavailable", "ENGINE_OLDER_THAN_PACKAGE", "package_sha256", None)),
    # Not an error of the contract: the code of the status, and none of the text.
    (403, _error_body("denied", reason_code="not a reason!", message="proxy text"), ("denied", None, None, None)),
    (403, _error_body("denied", debug="proxy text"), ("denied", None, None, None)),
    (409, _error_body("denied", message="proxy text"), ("conflict", None, None, None)),
    (401, {"error": "unauthorized: missing permission workflow.exec"},
     ("unauthorized", None, None, "the caller needs the permission workflow.exec")),
    (401, {"error": "unauthorized: org proxy text"}, ("unauthorized", None, None, None)),
])
def test_every_refusal_says_why(op, status, body, want):
    e = http._error(op, status, body, op != "get_run")
    assert (e.error_code, e.reason_code, e.field, e.message) == want
    assert "proxy text" not in str(e)


def test_only_workflow_routes_ask_for_detail(monkeypatch):
    seen = []
    monkeypatch.setattr(http, "_http", lambda url, verb, body, headers, *a: seen.append(headers) or (200, b"{}"))
    given = {"Content-Type": "application/json"}
    http._request(None, "start_run", "POST", "x", b"{}", mutation=True, headers=given)
    http._request(None, "hive", "POST", "x", b"{}", mutation=True, headers=given)
    assert [h.get("Accept") for h in seen] == ["application/json; errors=detailed", None]
    assert given == {"Content-Type": "application/json"}


@pytest.mark.parametrize("status, body, text", [
    (400, _REFUSED, "API error (400): dr_rules[1] must be a string, not a number (invalid, field dr_rules[1])"),
    (422, {"error_code": "unprocessable", "reason_code": "TEST_FAILED", "retryable": False, "http_status": 422,
           "error": "the package failed its own tests (TEST_FAILED)"},
     "Validation error: the package failed its own tests (TEST_FAILED) (unprocessable)"),
])
def test_hive_command_shows_the_refusal(status, body, text):
    e = error_from_status_code(status, body)
    assert e.raw_message == text and e.response_body == body and "write it again" in e.suggestion
    # Any other answer is shown as it came.
    for other in (
        {k: v for k, v in body.items() if k != "http_status"},
        {k: v for k, v in body.items() if k != "retryable"},
        dict(body, error_code="invalid_argument"),
        dict(body, detail="x"),
        dict(body, error_code="outcome_unknown"),
    ):
        assert str(other) in str(error_from_status_code(status, other))


@pytest.mark.parametrize("code", [
    "lc_error_code:INVALID - lc_error_code:INVALID_EXPIRY_TIME", "lc_error_code:INVALID_EXPIRY_TIME",
])
def test_hive_command_says_that_the_expiry_is_in_the_past(code):
    body = {"error": code, "retry": False}
    e = error_from_status_code(400, body)
    assert e.raw_message == f"API error (400): {_PAST_EXPIRY}" and e.response_body == body
    assert "write it again" in e.suggestion
    assert code in str(error_from_status_code(500, body))


def test_hive_command_bounds_the_refusal():
    e = error_from_status_code(400, dict(_REFUSED, error="a\x1b[31m\nb\u202e" + "x" * 5000, reason_code="b\nad", field="a b"))
    assert e.raw_message == "API error (400): a [31m b " + "x" * 1015 + "... (invalid)"


def test_no_code_is_said_twice():
    text = "identity: the secret robot is disabled; enable it (unprocessable)"
    body = {"error_code": "unprocessable", "retryable": False, "http_status": 422, "error": text}
    e = http._error("hive", 422, body, True)
    assert e.raw_message == e.message == text and e.error_code == "unprocessable"
    assert error_from_status_code(422, body).raw_message == f"Validation error: {text}"
    # The code of another refusal is not this one.
    assert http._error("hive", 422, dict(body, error="x (invalid)"), True).raw_message == "unprocessable: x (invalid)"


def test_refusal_says_what_to_do():
    e = http._error("hive", 400, {"error": "lc_error_code:INVALID - workflow_policy/score: a table could not be read now",
                                  "retry": True}, True)
    assert e.retryable and e.suggestion == "Try again later."
    e = http._error("hive", 400, {"error": "lc_error_code:INVALID_EXPIRY_TIME", "retry": True}, True)
    assert not e.retryable and e.suggestion.startswith("Correct")
    e = http._error("hive", 400, _REFUSED, True)
    assert str(e) == f"invalid: {_REFUSED['error']}\nSuggestion: Correct the request or the record and try again."


def test_search_records_leaves_out_expired_rows(sdk, send):
    def row(key, expires):
        return {"key": key, "etag": ID, "value": {"n": 1}, "expires_at_ms": expires}

    live = row("live", 1 << 52)
    send.return_value = 200, canonical({"table": "t", "items": [row("gone", 1), live], "cursor": "next"})
    assert sdk.search_records(table="t") == {"table": "t", "items": [live], "cursor": "next"}


def test_release_history_describes_its_own_release(sdk, send):
    entry = _history()[0]
    send.return_value = 200, canonical({"workflow": "score", "items": [dict(entry, package_sha256=OLD)]})
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.release_history("score")


def test_cli_rollback(monkeypatch, rollback_sdk):
    sdk, calls = rollback_sdk
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    result = invoke("rollback", "score", "--back", "1")
    assert result.exit_code == 0, result.output
    out = loads(result.output)
    assert out["release_sha256"] == OLD and out["status"]["state"] == "ready"
    assert invoke("rollback", "score").exit_code == 4
    assert invoke("rollback", "score", "--back", "1", "--to", OLD).exit_code == 4


@pytest.mark.parametrize("status, said", [
    ({"state": "ready", "release_sha256": OLD, "package_sha256": OLD}, ""),
    ({"state": "ready", "release_sha256": "e" * 64, "package_sha256": OLD},
     f"A record that this version uses changed since, so it has a new release: {'e' * 64}\n"),
    ({"state": "awaiting_review", "release_sha256": "e" * 64, "package_sha256": OLD},
     f"A record that this version uses changed since, so it has a new release: {'e' * 64}. It waits for a review\n"),
    # Somebody saved another version in the meantime.
    ({"state": "ready", "release_sha256": ID, "package_sha256": ID}, ""),
    ({"state": "blocked", "release_sha256": OLD, "package_sha256": OLD, "change_refusal": {"message": "Save it again."}},
     "score is blocked: Save it again.\n"),
])
def test_cli_rollback_after_a_record_changed(monkeypatch, rollback_sdk, status, said):
    sdk, _ = rollback_sdk
    monkeypatch.setattr(sdk, "get_activation_status", lambda workflow: {"workflow": workflow, **status})
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", "rollback", "score", "--back", "1"])
    assert result.exit_code == 0 and result.stderr == said
    out = loads(result.stdout)
    assert out["release_sha256"] == OLD and out["status"] == {"workflow": "score", **status}


def test_release_history_pages(sdk, send):
    page = {"workflow": "score", "items": _history()[:1], "cursor": "n"}
    last = {"workflow": "score", "items": _history()[1:]}
    send.side_effect = [(200, canonical(page)), (200, canonical(last))]
    assert [e["release_sha256"] for e in sdk.release_history("score")] == [ID, OLD, OLDER]
    assert loads(send.call_args_list[1].args[2]) == {"workflow": "score", "cursor": "n"}


# ---- fleet and reviews ----


def test_fleet_activations(sdk, send):
    page = {
        "items": [
            {"oid": OID, "workflow": "score", "state": "ready", "package_sha256": ID, "name": "Tenant A"},
            {"oid": OTHER, "workflow": "score", "state": "unknown", "reason": "SITE_UNAVAILABLE"},
        ],
        "cursor": OTHER,
    }
    send.return_value = 200, canonical(page)
    out = sdk.fleet_activations(workflow="score", package_sha256=ID, limit=2)
    assert out == page
    url, method, raw, *_ = send.call_args.args
    assert url == "https://gateway.invalid/v1/workflows-fleet/activations" and method == "POST"
    assert loads(raw) == {"workflow": "score", "package_sha256": ID, "limit": 2}
    for bad in (
        {"items": [{"oid": OID, "workflow": "other", "state": "ready"}]},
        {"items": [{"oid": OID, "workflow": "score", "state": "ready", "package_sha256": OLD}]},
        {"items": [{"oid": OID, "workflow": "score", "state": "sideways"}]},
        {"items": [{"oid": OID, "workflow": "score", "state": "ready", "name": 5}]},
    ):
        send.return_value = 200, canonical(bad)
        with pytest.raises(WorkflowsError, match="invalid_response"):
            sdk.fleet_activations(workflow="score", package_sha256=ID)
    calls = send.call_count
    for bad in ({"oids": []}, {"oids": [OID, OID]}, {"oids": ["nope"]}, {"limit": 2049}, {"workflow": "Bad Name"}, {"group_id": "g"}, {"cursor": "a.b"}):
        with pytest.raises(ValueError):
            sdk.fleet_activations(**bad)
    assert send.call_count == calls


UNKNOWN = {"oid": OID, "state": "unknown", "reason": "SITE_UNAVAILABLE"}


@pytest.mark.parametrize("reason", ["NOT_OPEN", "NOT_SUPPORTED", "ORG_NOT_IN_REGION"])
def test_fleet_pages_do_not_ask_again_for_an_org_that_cannot_answer(sdk, monkeypatch, reason):
    row = {**UNKNOWN, "reason": reason}
    pages = [{"items": [], "cursor": "c1"}, {"items": [row], "cursor": "c2"}, {"items": []}]
    waits, asked = [], []
    monkeypatch.setattr("limacharlie.sdk.workflows.time.sleep", waits.append)
    monkeypatch.setattr(sdk, "fleet_activations", lambda **query: asked.append(query.get("cursor")) or pages[len(asked) - 1])
    assert [item for page in sdk.fleet_pages() for item in page["items"]] == [row]
    assert asked == [None, "c1", "c2"] and not waits
READY = {"oid": OID, "workflow": "score", "state": "ready", "package_sha256": ID}


@pytest.mark.parametrize("query, page, valid", [
    # Without a workflow filter, an unknown org names no workflow.
    ({}, {"items": [READY, dict(UNKNOWN, oid=OTHER)]}, True),
    ({}, {"items": [dict(UNKNOWN, workflow="score")]}, False),
    ({}, {"items": [dict(UNKNOWN, package_sha256=ID)]}, False),
    ({}, {"items": [READY, dict(READY, workflow="triage")], "cursor": "c2"}, True),
    ({}, {"items": [dict(READY, workflow="triage"), READY]}, False),
    ({}, {"items": [READY, READY]}, False),
    ({}, {"items": [], "cursor": "c.2"}, False),
    ({"oids": [OTHER]}, {"items": [READY]}, False),
    # A group adds its members to the explicit orgs.
    ({"oids": [OTHER], "group_id": OTHER}, {"items": [READY]}, True),
    # A cursor always moves.
    ({"cursor": "c1"}, {"items": [UNKNOWN], "cursor": "c1"}, False),
    ({"cursor": "c1"}, {"items": [], "cursor": "c1"}, False),
    ({"cursor": "c1"}, {"items": [READY], "cursor": "c1"}, False),
])
def test_fleet_page_is_bound_to_its_request(sdk, send, query, page, valid):
    send.return_value = 200, canonical(page)
    if valid:
        assert sdk.fleet_activations(**query) == page
        return
    with pytest.raises(WorkflowsError, match="invalid_response"):
        sdk.fleet_activations(**query)


def _fleet_page(cursor, *rows):
    """A fleet page of (org number, workflow) rows; without a workflow the org did not answer"""
    items = []
    for n, name in rows:
        oid = f"00000000-0000-4000-8000-{n:012d}"
        items.append(dict(READY, oid=oid, workflow=name) if name else dict(UNKNOWN, oid=oid))
    return {"items": items, "cursor": cursor} if cursor else {"items": items}


@pytest.fixture
def no_wait(monkeypatch):
    waits = []
    monkeypatch.setattr("limacharlie.sdk.workflows.time.sleep", waits.append)
    return waits


FIRST_PAGE = _fleet_page("c0", (1, "a"))
STAYS_DOWN = [FIRST_PAGE, _fleet_page("c1", (1, None)), _fleet_page("c2", (1, None)), _fleet_page("c3", (1, None)),
              _fleet_page("c4", (1, None)), _fleet_page("c5", (1, None))]


@pytest.mark.parametrize("replies, asked, yielded, max_pages, fails", [
    # The org answers at the third try. Tries do not use up the page budget.
    ([*STAYS_DOWN[:3], _fleet_page(None, (1, "b"))], ["c0", "c1", "c2"], [FIRST_PAGE, _fleet_page(None, (1, "b"))], 2, None),
    # It never answers: the last page's cursor asks for the rest of the org again.
    (STAYS_DOWN, ["c0", "c1", "c2", "c3", "c4"], [FIRST_PAGE, _fleet_page("c0", (1, None))], 9, "unavailable"),
    # The service gives up on the org in a page that lists only it.
    ([*STAYS_DOWN[:5], _fleet_page(None, (2, "a")), _fleet_page("d1", (1, None))], ["c0", "c1", "c2", "c3", "c4", "c0"],
     [FIRST_PAGE, _fleet_page("c4", (1, None)), _fleet_page(None, (2, "a"))], 3, None),
    # The service lists the org as unknown and moves on in one page.
    ([*STAYS_DOWN[:2], _fleet_page("c2", (1, None), (2, "a")), _fleet_page(None, (3, "a"))], ["c0", "c1", "c2"],
     [FIRST_PAGE, _fleet_page("c2", (1, None), (2, "a")), _fleet_page(None, (3, "a"))], 3, None),
    # An empty page: the rest of the org may still follow.
    ([*STAYS_DOWN[:2], _fleet_page("c2"), _fleet_page(None, (1, "b"))], ["c0", "c1", "c2"],
     [FIRST_PAGE, _fleet_page(None, (1, "b"))], 3, None),
    # An empty page is an answer: the service then retries three times again.
    ([*STAYS_DOWN[:3], _fleet_page("c3"), _fleet_page("c4", (1, None)), _fleet_page("c5", (1, None)),
      _fleet_page("c6", (1, None)), _fleet_page("c7", (1, None), (2, "a")), _fleet_page(None, (3, "a"))],
     ["c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7"],
     [FIRST_PAGE, _fleet_page("c7", (1, None), (2, "a")), _fleet_page(None, (3, "a"))], 9, None),
    # Another org follows. Asked again, the first one still does not answer.
    ([*STAYS_DOWN[:2], _fleet_page(None, (3, "a")), _fleet_page("d1", (1, None))], ["c0", "c1", "c0"],
     [FIRST_PAGE, _fleet_page("c1", (1, None)), _fleet_page(None, (3, "a"))], 3, None),
    # Nothing follows: the same question.
    ([*STAYS_DOWN[:2], _fleet_page(None), _fleet_page("d1", (1, None))], ["c0", "c1", "c0"],
     [FIRST_PAGE, _fleet_page("c1", (1, None)), _fleet_page(None)], 3, None),
    # Asked again, it answers that it had nothing more.
    ([*STAYS_DOWN[:2], _fleet_page(None, (3, "a")), _fleet_page(None, (3, "a"))], ["c0", "c1", "c0"],
     [FIRST_PAGE, _fleet_page(None, (3, "a"))], 2, None),
    # Asked again, it has more, and the walk goes on from there.
    ([*STAYS_DOWN[:2], _fleet_page(None, (3, "a")), _fleet_page("c1", (1, "b")), _fleet_page(None, (3, "a"))],
     ["c0", "c1", "c0", "c1"], [FIRST_PAGE, _fleet_page("c1", (1, "b")), _fleet_page(None, (3, "a"))], 3, None),
    # Two orgs do not answer.
    ([*STAYS_DOWN[:2], _fleet_page("c2", (3, None)), _fleet_page("d1", (1, None)), _fleet_page("c3", (3, None)),
      _fleet_page("c4", (3, None)), _fleet_page("c5", (3, None)), _fleet_page("c6", (3, None))],
     ["c0", "c1", "c0", "c2", "c3", "c4", "c5"],
     [FIRST_PAGE, _fleet_page("c1", (1, None)), _fleet_page("c1", (3, None))], 9, "unavailable"),
    # The first was complete, and only the second does not answer at once.
    ([*STAYS_DOWN[:2], _fleet_page("c2", (3, None)), _fleet_page("d1", (3, None)), _fleet_page(None, (3, "a"))],
     ["c0", "c1", "c0", "c2"], [FIRST_PAGE, _fleet_page(None, (3, "a"))], 2, None),
    # The first page ended inside org 1, which had nothing more. Asked again
    # from there, org 1 is the one that does not answer: org 2 stays unknown.
    ([FIRST_PAGE, _fleet_page("c1", (2, None)), _fleet_page(None, (3, "a")), _fleet_page("d1", (1, None))],
     ["c0", "c1", "c0"], [FIRST_PAGE, _fleet_page("c1", (2, None)), _fleet_page(None, (3, "a"))], 3, None),
    # The answer leads through the cursors that the walk already used.
    ([FIRST_PAGE, _fleet_page("c1", (2, None)), _fleet_page("c2"), _fleet_page(None, (3, "a")),
      _fleet_page("c1", (2, "a")), _fleet_page("c2"), _fleet_page(None, (3, "a"))],
     ["c0", "c1", "c2", "c0", "c1", "c2"],
     [FIRST_PAGE, _fleet_page("c1", (2, "a")), _fleet_page("c2"), _fleet_page(None, (3, "a"))], 9, None),
    # Never more pages than asked for, and the last one's cursor resumes the walk.
    ([*STAYS_DOWN[:2], _fleet_page(None, (3, "a")), _fleet_page("d1", (1, None))], ["c0", "c1", "c0"],
     [FIRST_PAGE, _fleet_page("c1", (1, None))], 2, "page_limit_reached"),
    ([*STAYS_DOWN[:2], _fleet_page("c2")], ["c0", "c1"], [FIRST_PAGE, _fleet_page("c2", (1, None))], 2, "page_limit_reached"),
])
def test_fleet_pages_asks_again(sdk, send, no_wait, replies, asked, yielded, max_pages, fails):
    send.side_effect = [(200, canonical(p)) for p in replies]
    got = []
    if fails:
        with pytest.raises(WorkflowsError, match=fails) as caught:
            got.extend(iter_into(got, sdk.fleet_pages(max_pages=max_pages)))
        if fails == "unavailable":
            assert caught.value.retryable and caught.value.reason_code == "SITE_UNAVAILABLE"
    else:
        got = list(sdk.fleet_pages(max_pages=max_pages))
    assert got == yielded
    assert _requests(send) == [{}] + [{"cursor": c} for c in asked]


def iter_into(seen, pages):
    """Keep what a generator yielded before it raised"""
    for page in pages:
        seen.append(page)
    return []


@pytest.mark.parametrize("budget", range(1, 9))
def test_resuming_a_stopped_fleet_walk_makes_progress(sdk, monkeypatch, no_wait, budget):
    """Also when an org never answers and as many empty pages follow it as the budget allows."""
    def answer(cursor, **query):  # org 1 is unreachable, org 6 is the only one with a policy
        n = int(cursor[1:])
        return _fleet_page(None, (6, "a")) if n == 6 else _fleet_page(f"p{n + 1}", *([(1, None)] if n == 1 else []))

    monkeypatch.setattr(sdk, "fleet_activations", answer)
    items, cursor = [], "p1"
    for _ in range(10):
        try:
            for page in sdk.fleet_pages(cursor=cursor, max_pages=budget):
                items += page["items"]
                cursor = page.get("cursor")
            break
        except WorkflowsError as exc:
            assert exc.error_code == "page_limit_reached"
    else:
        pytest.fail("the walk never ends")
    assert items == _fleet_page(None, (1, None), (6, "a"))["items"]


@pytest.mark.parametrize("replies, reached", [
    ([_fleet_page("c1", (1, None)), _fleet_page("c2")], "c2"),
    # The request that asks again for the held org fails.
    ([_fleet_page("c1", (1, None)), _fleet_page("c2"), _fleet_page(None, (3, "a"))], "c2"),
])
def test_a_failed_request_does_not_lose_the_position_of_a_fleet_walk(sdk, send, no_wait, replies, reached):
    send.side_effect = [*((200, canonical(p)) for p in replies), (429, canonical({"error": "quota exceeded"}))]
    got = []
    with pytest.raises(WorkflowsError, match="budget_exceeded"):
        got.extend(iter_into(got, sdk.fleet_pages(cursor="c0")))
    assert got == [_fleet_page(reached, (1, None))]


def test_fleet_pages_bounds_the_requests(sdk, send, no_wait):
    """A service that never moves on does not hold the caller for ever."""
    send.side_effect = lambda *a, **k: (200, canonical(_fleet_page(f"e{send.call_count}", (send.call_count, None))))
    got = []
    with pytest.raises(WorkflowsError, match="page_limit_reached"):
        got.extend(iter_into(got, sdk.fleet_pages(cursor="c0", max_pages=2)))
    # The last page's cursor is the position reached. The last request asked
    # again for an org before it.
    assert [page["cursor"] for page in got] == [f"e{send.call_count - 1}"]
    assert send.call_count <= 60


@pytest.mark.parametrize("key, ok", [
    ("a\u0085\u202eb", True), ("invoice\u202egnp.exe", True), ("\u0645\u06cc\u200c\u062e", True), ("k" * 256, True),
    ("k" * 257, False), ("a\nb", False), ("a\x7fb", False),
])
def test_run_keys_and_record_keys_follow_one_rule(sdk, send, key, ok):
    receipt = {"run_id": ID, "state": "accepted", "revision": "1", "release_sha256": ID, "artifact_sha256": ID, "key": key}
    for use, answer in (
        (lambda: sdk.search_records(table="scores", key=key), (200, {"table": "scores", "items": []})),
        (lambda: sdk.start_run(workflow="triage", inputs={}, key=key, idempotency_key="k1"), (202, receipt)),
    ):
        send.reset_mock()
        send.return_value = answer[0], canonical(answer[1])
        if ok:
            use()
            assert loads(send.call_args.args[2])["key"] == key
        else:
            with pytest.raises(ValueError, match="key"):
                use()
            send.assert_not_called()


def test_fleet_pages_waits_between_tries(sdk, send, no_wait):
    send.side_effect = [(200, canonical(p)) for p in STAYS_DOWN]
    with pytest.raises(WorkflowsError):
        list(sdk.fleet_pages())
    assert no_wait == [1, 2, 4, 0]


def test_fleet_token_spans_the_users_orgs(send, monkeypatch):
    """A user's token for one org would narrow the fleet to that org."""
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    send.return_value = 200, canonical({"items": []})
    for credentials, scope in (({"uid": "user", "api_key": "key"}, "-"), ({"api_key": "key"}, None)):
        client = Client(oid=OID, **credentials)
        minted = []
        monkeypatch.setattr(client, "mint_jwt", lambda **kw: minted.append(kw.get("oid")) or "fleet-token")
        monkeypatch.setattr(client, "refresh_jwt", lambda *a, **kw: setattr(client, "_jwt", "org-token"))
        service = Workflows(Organization(client))
        for _ in range(2):
            service.fleet_activations()
        fleet = send.call_args.args[3]["Authorization"]
        service.list_reviews()
        assert send.call_args.args[3]["Authorization"] == "Bearer org-token"
        if scope:
            assert minted == [scope] and fleet == "Bearer fleet-token"
        else:
            assert minted == [] and fleet == "Bearer org-token"


@pytest.mark.parametrize("credentials, own, wide", [
    ({"uid": "user", "api_key": "key"}, "org-token", "user-token"),
    ({"api_key": "key"}, "org-token", "org-token"),
    ({"jwt": "given"}, "given", "given"),
])
def test_only_a_package_for_other_orgs_has_the_token_of_a_fleet_call(send, monkeypatch, credentials, own, wide):
    """The gateway needs a permission in each target. The token of the project's org has it in that org alone."""
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    client = Client(oid=OID, **credentials)
    minted = []
    monkeypatch.setattr(client, "mint_jwt", lambda **kw: minted.append(kw.get("oid")) or "user-token")
    monkeypatch.setattr(client, "refresh_jwt", lambda *a, **kw: setattr(client, "_jwt", "org-token"))
    service = Workflows(Organization(client))
    build = dict(
        project_sha256=ID, lock_sha256=ID, source_tree_sha256=ID, suite_sha256=ID, runtime_id="python",
        upload_id="up", idempotency_key="k",
    )
    queued = 202, canonical({"build_id": "one", "state": "queued", "revision": "1"})

    def refusal(status, **error):
        return status, canonical({"retryable": False, **error})

    def used(call, *replies, fails=None):
        send.reset_mock()
        send.side_effect = replies
        if fails is None:
            call()
        else:
            with pytest.raises(WorkflowsError, match=fails):
                call()
        assert len({call.args[2] for call in send.call_args_list}) == 1
        return [call.args[3]["Authorization"].removeprefix("Bearer ") for call in send.call_args_list]

    def upload(**targets):
        return lambda: service.create_upload(files=[{"kind": "source", "sha256": ID, "size": 3}], idempotency_key="k", **targets)

    def compiled(upload_id="up"):
        return service.compile_project(**{**build, "upload_id": upload_id})

    # Without other orgs the token of the org is enough, and no other one is asked for.
    busy = refusal(429, error_code="budget_exceeded")
    assert used(upload(), busy, fails="budget_exceeded") == [own]
    assert used(compiled, queued) == [own]
    assert minted == []
    # With targets the first upload already has the wide one.
    assert used(upload(targets=[OID, OTHER]), busy, fails="budget_exceeded") == [wide]
    # Unless the package is for its own org alone.
    assert used(upload(targets=[OID]), busy, fails="budget_exceeded") == [own]
    # A build does not say whom its upload is for: the service does, and nothing is built by then.
    targets = refusal(403, error_code="denied", reason_code="NOT_ALLOWED", field="targets")
    if wide == own:
        assert used(compiled, targets, fails="denied") == [own]
    else:
        assert used(lambda: compiled("other"), targets, targets, fails="denied") == [own, wide]
        # A repeat of the same build begins with the token that it needs.
        assert used(lambda: compiled("busy"), targets, busy, fails="budget_exceeded") == [own, wide]
        assert used(lambda: compiled("busy"), queued) == [wide]
        assert minted == ["-"]
    # Any other refusal stands.
    assert used(compiled, refusal(403, error_code="denied", reason_code="NOT_ALLOWED"), fails="denied") == [own]
    assert used(compiled, refusal(400, error_code="invalid", field="targets"), fails="invalid") == [own]
    for status in 400, 409, 429:
        later = refusal(status, error_code="a_later_code", reason_code="NOT_ALLOWED", field="targets")
        assert used(compiled, later, fails=".") == [own]


def test_a_build_keeps_a_given_token(send, monkeypatch):
    """The JWT ends between the upload and the build: a key that nobody named may be of somebody else."""
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    monkeypatch.setenv("LC_API_KEY", "ambient")
    monkeypatch.setenv("LC_UID", "ambient")
    build = dict(
        project_sha256=ID, lock_sha256=ID, source_tree_sha256=ID, suite_sha256=ID, runtime_id="python",
        upload_id="up", idempotency_key="k",
    )
    queued = 202, canonical({"build_id": "one", "state": "queued", "revision": "1"})
    targets = 403, canonical({"error_code": "denied", "reason_code": "NOT_ALLOWED", "field": "targets", "retryable": False})

    def used(*replies, replaced="given-token", **given):
        client = Client(oid=OID, jwt="given-token", **given)
        client._jwt = replaced
        monkeypatch.setattr(client, "mint_jwt", Mock(side_effect=AssertionError("minted a token")))
        monkeypatch.setattr(client, "refresh_jwt", lambda timeout=None: setattr(client, "_jwt", "new-token"))
        send.reset_mock()
        send.side_effect = replies
        try:
            Workflows(Organization(client)).compile_project(**build)
        except WorkflowsError as exc:
            refused = exc.error_code
        else:
            refused = None
        return refused, [c.args[3]["Authorization"].removeprefix("Bearer ") for c in send.call_args_list]

    assert used((401, b"{}")) == ("unauthorized", ["given-token"])
    assert used(targets) == ("denied", ["given-token"])
    # Another call of the client has replaced the JWT, or dropped it.
    for replaced in ("somebody-else", None):
        assert used(queued, replaced=replaced) == (None, ["given-token"])
        assert used((401, b"{}"), replaced=replaced) == ("unauthorized", ["given-token"])
    # The caller named the key too, or renews the JWT.
    assert used(queued, api_key="own", replaced="new-token") == (None, ["new-token"])
    assert used((401, b"{}"), queued, api_key="own") == (None, ["given-token", "new-token"])
    renew = {"on_refresh_auth": lambda c: setattr(c, "_jwt", "renewed-token")}
    assert used((401, b"{}"), queued, **renew) == (None, ["given-token", "renewed-token"])


def test_fleet_keeps_a_given_token(send, monkeypatch):
    """A caller's JWT is the identity, whatever credentials the environment holds."""
    monkeypatch.setattr(http.api, "ROOT_URL", "https://gateway.invalid")
    monkeypatch.setenv("LC_API_KEY", "ambient")
    monkeypatch.setenv("LC_UID", "ambient")
    send.return_value = 200, canonical({"items": []})
    client = Client(oid=OID, jwt="given-token")
    assert client._api_key == "ambient" and client._uid == "ambient"
    monkeypatch.setattr(client, "mint_jwt", Mock(side_effect=AssertionError("minted a token")))
    monkeypatch.setattr(client, "refresh_jwt", lambda timeout=None: setattr(client, "_jwt", "ambient-token"))
    service = Workflows(Organization(client))
    service.fleet_activations()
    assert send.call_args.args[3]["Authorization"] == "Bearer given-token"
    # Refused, or replaced by another call: never the ambient identity.
    client.refresh_jwt()
    send.reset_mock()
    send.return_value = 401, b"{}"
    for _ in range(2):
        with pytest.raises(WorkflowsError, match="unauthorized"):
            service.fleet_activations()
    assert [c.args[3]["Authorization"] for c in send.call_args_list] == ["Bearer given-token"] * 2
    # The caller's own renewal is used.
    client = Client(oid=OID, jwt="given-token", on_refresh_auth=lambda c: setattr(c, "_jwt", "renewed-token"))
    send.reset_mock()
    send.side_effect = [(401, b"{}"), (200, canonical({"items": []}))]
    Workflows(Organization(client)).fleet_activations()
    assert [c.args[3]["Authorization"] for c in send.call_args_list] == ["Bearer given-token", "Bearer renewed-token"]


def test_cli_fleet_status_incomplete(cli_sdk, send, no_wait):
    send.side_effect = [(200, canonical(p)) for p in STAYS_DOWN]
    result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", "fleet", "status", "--all"])
    assert result.exit_code == 3 and "not complete for 1 organization, whose region" in result.stderr
    assert "resume with --cursor=c0" in result.stderr
    assert loads(result.stdout) == {
        "ok": False, "error_code": "unavailable", "reason_code": "SITE_UNAVAILABLE",
        "items": [*FIRST_PAGE["items"], *STAYS_DOWN[1]["items"]],
        "cursor": "c0",
    }
    # Any later failure keeps what was read; one on the first page has nothing to keep.
    status = ["--output", "json", "workflow", "fleet", "status", "--all"]
    quota = 429, canonical({"error": "quota exceeded"})
    send.side_effect = [(200, canonical(FIRST_PAGE)), quota]
    result = CliRunner(mix_stderr=False).invoke(cli, status)
    assert result.exit_code == 4 and "budget_exceeded" in result.stderr
    assert loads(result.stdout) == {
        "ok": False, "error_code": "budget_exceeded", "reason_code": None,
        "items": FIRST_PAGE["items"], "cursor": "c0"}
    send.side_effect = [quota]
    result = CliRunner(mix_stderr=False).invoke(cli, status)
    assert result.exit_code != 0 and not result.stdout


def test_cli_fleet_status_all_pages(cli_sdk, send):
    first = {
        "items": [{"oid": OID, "workflow": "score", "state": "ready"}], "cursor": OID,
        "asked": 2, "not_allowed": [], "not_allowed_count": 0,
    }
    last = {"items": [{"oid": OTHER, "workflow": "score", "state": "paused"}]}
    send.side_effect = [(200, canonical(first)), (200, canonical(last))]
    result = invoke("fleet", "status", "--workflow", "score", "--all")
    assert result.exit_code == 0, result.output
    assert [i["oid"] for i in loads(result.output)["items"]] == [OID, OTHER]
    assert loads(send.call_args_list[1].args[2]) == {"workflow": "score", "cursor": OID}


def test_list_reviews_is_the_awaiting_review_queue(sdk, send):
    send.return_value = 200, canonical({"items": []})
    assert sdk.list_reviews(workflow="score") == {"items": []}
    assert loads(send.call_args.args[2]) == {"workflow": "score", "state": "awaiting_review"}


# ---- graph, diagnostics, skill ----


def _bundle_files():
    data, _, _ = unpack(BUNDLE)
    m = BUNDLE["manifest"]
    plan = loads(data[m["plan"]["sha256"]])
    source_map = loads(data[m["source_map"]["sha256"]])
    files = {s["path"]: data[s["blob"]["sha256"]] for s in m["source"] if s.get("path")}
    return plan, source_map, files


def test_graph_model_and_mermaid():
    plan, source_map, files = _bundle_files()
    model = graph.model(plan, source_map, files)
    ids = {n["id"] for n in model["nodes"]}
    assert model["entry"] == plan["entry"] and ids == {n["id"] for n in plan["nodes"]}
    assert {e["label"] for e in model["edges"] if e["from"] == "respond"} == {"then", "else"}
    sourced = [n for n in model["nodes"] if "source" in n]
    assert sourced and all(n["source"].startswith("flow.py:") for n in sourced)
    assert not any("description" in n for n in model["nodes"])
    source_map["nodes"][0]["description"] = "Isolate the host."
    described = [n for n in graph.model(plan, source_map)["nodes"] if "description" in n]
    assert [(n["id"], n["description"]) for n in described] == [(source_map["nodes"][0]["step_id"], "Isolate the host.")]
    text = graph.mermaid(model)
    assert text.startswith("flowchart TD\n")
    assert "respond<br/>branch" in text and "n0 -- then --> n1" in text and "n0 -- else --> n2" in text


def test_cli_graph_from_package(tmp_path):
    package = tmp_path / "pkg.json"
    package.write_bytes(canonical(BUNDLE))
    result = CliRunner().invoke(cli, ["workflow", "graph", "--package", str(package)])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("flowchart TD\n")
    result = invoke("graph", "--package", str(package), "--format", "json")
    assert result.exit_code == 0, result.output
    assert loads(result.output)["entry"] == "respond"


def test_diagnostics_render_caret_and_hint():
    source = b"x = 1\nflags = w.flags('f', table='t')\n"
    start = source.index(b"w.flags")
    diag = {
        "code": "await_required",
        "severity": "error",
        "message": "`w.flags` must be awaited.",
        "hint": "Write `x = await w.flags(...)`.",
        "span": {"path": "flow.py", "file_sha256": sha256(source), "start_byte": start, "end_byte": start + 7},
    }
    text = render_one(diag, {"flow.py": source})
    lines = text.splitlines()
    assert lines[0] == "flow.py:2:9: error[await_required]: `w.flags` must be awaited."
    assert lines[2] == "2 | flags = w.flags('f', table='t')"
    assert lines[3] == "  |         ^^^^^^^"
    assert lines[4] == "  = hint: Write `x = await w.flags(...)`."
    # A changed file is not misattributed: the byte offset is shown instead.
    assert render_one(diag, {"flow.py": source + b"#"}).startswith("flow.py:byte 14: error[await_required]")
    assert render([{"code": "suite_version", "message": "v2", "step_id": "suite"}], {}).startswith(
        "step suite: error[suite_version]: v2"
    )
    # A file from Windows shows its line without the end of it.
    windows = source.replace(b"\n", b"\r\n")
    span = {"path": "flow.py", "file_sha256": sha256(windows), "start_byte": start + 1, "end_byte": start + 8}
    assert render_one({**diag, "span": span}, {"flow.py": windows}) == text
    # A diagnostic without a hint gets this SDK's advice for its code.
    assert render_one({"code": "suite_version", "message": "v2"}).endswith(f"  = hint: {HINTS['suite_version']}")


def test_diagnostics_render_reads_project_files(tmp_path):
    (tmp_path / "flow.py").write_bytes(b"abc\n")
    diag = {"code": "syntax_error", "message": "bad",
            "span": {"path": "flow.py", "file_sha256": sha256(b"abc\n"), "start_byte": 1, "end_byte": 2}}
    assert render([diag], tmp_path).startswith("flow.py:1:2: error[syntax_error]: bad")
    escape = dict(diag, span=dict(diag["span"], path="../outside.py"))
    assert render([escape], tmp_path).startswith("../outside.py:byte 1:")


def test_skill_ships_and_installs(tmp_path):
    files = skills.skill_files()
    assert {"SKILL.md", "reference.md"} <= set(files)
    assert files["SKILL.md"].startswith(b"---\nname: limacharlie-workflows\n")
    example = "examples/keyed-scoring/"
    for rel, data in files.items():
        if rel.endswith(".py"):
            ast.parse(data, rel)
        elif rel.endswith(".json"):
            json.loads(data)
        elif rel.endswith(".toml"):
            tomllib.loads(data.decode())
    assert tomllib.loads(files[example + "workflow.toml"].decode())["entry"] == "flow:score"
    assert example + "tests/test_flow.py" in files
    result = invoke("skill", "install", "--dir", str(tmp_path))
    assert result.exit_code == 0, result.output
    out = loads(result.output)
    assert out["changed"] is True
    target = tmp_path / "limacharlie-workflows"
    assert (target / "SKILL.md").read_bytes() == files["SKILL.md"]
    again = loads(invoke("skill", "install", "--dir", str(tmp_path)).output)
    assert again["changed"] is False and again["sha256"] == out["sha256"]
    (target / "SKILL.md").write_text("edited")
    assert invoke("skill", "install", "--dir", str(tmp_path)).exit_code == 4
    assert (target / "SKILL.md").read_text() == "edited"
    assert loads(invoke("skill", "install", "--dir", str(tmp_path), "--force").output)["changed"] is True
    assert (target / "SKILL.md").read_bytes() == files["SKILL.md"]


def test_cli_test_runs_project_pytest(tmp_path, monkeypatch):
    (tmp_path / "workflow.toml").write_text('name = "demo"\n')
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_logic.py").write_text(
        "def test_passes(workflow_fakes):\n    assert workflow_fakes.tables.live() == {}\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "json", "workflow", "test", "--project", str(tmp_path), "--no-suite"]
    )
    assert result.exit_code == 0, (result.output, result.stderr)
    assert loads(result.output) == {"ok": True, "pytest_exit_code": 0, "project": str(tmp_path.resolve())}
    (tmp_path / "tests" / "test_logic.py").write_text("def test_fails():\n    assert False\n")
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "json", "workflow", "test", "--project", str(tmp_path), "--no-suite", "--", "-q"]
    )
    assert result.exit_code == 4
    assert loads(result.output)["pytest_exit_code"] == 1
    # A test path after -- runs only that path.
    (tmp_path / "tests" / "test_other.py").write_text("def test_other():\n    pass\n")
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "json", "workflow", "test", "--project", str(tmp_path), "--no-suite", "--", "tests/test_other.py"]
    )
    assert result.exit_code == 0, (result.output, result.stderr)
    missing = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "json", "workflow", "test", "--project", str(tmp_path / "none")]
    )
    assert missing.exit_code == 4
