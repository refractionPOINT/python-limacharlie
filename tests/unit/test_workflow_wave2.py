"""Keyed starts, record batches, rollback, fleet, graph, diagnostics and the skill. Offline only."""

import ast
import hashlib
import hmac
import json
import tomllib
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import workflow
from limacharlie.sdk import _workflow_http as http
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
        assert headers.get("X-Workflow-Key") == r.get("key")
        assert headers.get("X-Workflow-Delay") == (str(r["delay_seconds"]) if r.get("delay_seconds") else None)
        assert headers.get("X-Workflow-Flush") == ("1" if r.get("flush") else None)
    assert signed_json_bodies >= 4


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
    result = invoke("records", "merge", "--table", "runtime_config", "--key", "flags",
                    "--set", "shadow=true", "--set", "label=blue", "--set", "limit=5")
    assert result.exit_code == 0, result.output
    out = loads(result.output)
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


def test_cli_records_get(cli_sdk, send):
    row = {"key": "k", "value": {"x": 1}, "etag": ID}
    send.return_value = 200, canonical({"table": "t", "items": [row]})
    result = invoke("records", "get", "--table", "t", "--key", "k")
    assert result.exit_code == 0, result.output
    assert loads(result.output) == row
    assert loads(send.call_args.args[2]) == {"table": "t", "key": "k", "limit": 1}
    send.return_value = 200, canonical({"table": "t", "items": []})
    assert invoke("records", "get", "--table", "t", "--key", "k").exit_code != 0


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


def test_cli_rollback(monkeypatch, rollback_sdk):
    sdk, calls = rollback_sdk
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    result = invoke("rollback", "score", "--back", "1")
    assert result.exit_code == 0, result.output
    out = loads(result.output)
    assert out["release_sha256"] == OLD and out["status"]["state"] == "ready"
    assert invoke("rollback", "score").exit_code == 4
    assert invoke("rollback", "score", "--back", "1", "--to", OLD).exit_code == 4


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
    for bad in ({"oids": []}, {"oids": [OID, OID]}, {"oids": ["nope"]}, {"limit": 257}, {"workflow": "Bad Name"}):
        with pytest.raises(ValueError):
            sdk.fleet_activations(**bad)
    assert send.call_count == calls


def test_cli_fleet_status_all_pages(cli_sdk, send):
    first = {"items": [{"oid": OID, "workflow": "score", "state": "ready"}], "cursor": OID}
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
        "message": "Cannot lower orchestration.",
        "hint": HINTS["unsupported_syntax"],
        "span": {"path": "flow.py", "file_sha256": sha256(source), "start_byte": start, "end_byte": start + 7},
    }
    text = render_one(diag, {"flow.py": source})
    lines = text.splitlines()
    assert lines[0] == "flow.py:2:9: error[await_required]: Cannot lower orchestration."
    assert lines[2] == "2 | flags = w.flags('f', table='t')"
    assert lines[3] == "  |         ^^^^^^^"
    assert lines[4] == f"  = hint: {HINTS['await_required']}"
    # A changed file is not misattributed: the byte offset is shown instead.
    assert render_one(diag, {"flow.py": source + b"#"}).startswith("flow.py:byte 14: error[await_required]")
    assert render([{"code": "suite_version", "message": "v2", "step_id": "suite"}], {}).startswith(
        "step suite: error[suite_version]: v2"
    )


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
            manifest = tomllib.loads(data.decode())
            assert manifest["entry"] == "flow:score"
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
    missing = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "json", "workflow", "test", "--project", str(tmp_path / "none")]
    )
    assert missing.exit_code == 4
