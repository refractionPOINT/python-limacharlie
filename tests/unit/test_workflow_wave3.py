"""Handoffs between runs and people, answers by reference, HTTP steps and adapter restarts. Offline only.

The flow is fixtures/workflows/handoff. Its scenarios run through workflow_standin.py,
and also through the real tool when LC_TEST_WORKFLOW_TOOLS is set.
"""

import hashlib
import hmac
import json
import sys
from http.client import IncompleteRead
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.commands import cloud_sensor, feedback as feedback_command
from limacharlie.errors import ApiError, AuthenticationError, PermissionDeniedError
from limacharlie.sdk._workflow_wire import _prepare
from limacharlie.sdk.feedback import Feedback
from limacharlie.sdk.hive import Hive, HiveRecord, RestartOutcomeUnknown
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import WorkflowsError, answer_headers, answer_signed_bytes
from limacharlie import workflow
from limacharlie.workflow import WorkflowProject, graph
from limacharlie.workflow.contract import CATALOG, canonical, loads, validate
from limacharlie.workflow.testing.answers import _CHECKS
from limacharlie.workflow.files import collect
from limacharlie.workflow.generation import newest
from limacharlie.workflow.skills import skill_files
from limacharlie.workflow.stubs import generate
from limacharlie.workflow.toolchain import write_file
from limacharlie.workflow.testing import Answered, Fakes, Fault,WorkflowTestError, project
from limacharlie.workflow.testing.http import wrong_header, wrong_template, wrong_values
from limacharlie.workflow.testing.plugin import suite_case, suite_refs
from limacharlie.workflow.testing.run import _Session, _Stop
from tests.unit.test_workflow_project import _starter, install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401
from tests.unit.test_workflow_testing import PROJECTS, package, replayed, tool  # noqa: F401
from tests.unit.test_workflow_wave2 import ID, OID, cli_sdk, sdk, send  # noqa: F401

TICKET = {"ticket": "SEC-1", "user": "Ann"}
OTHER_RUN = "b" * 64


# ---- the flow, locally ----


@pytest.fixture
def handoff(tool):  # noqa: F811
    sys.modules.pop("workflow_loop_handoff", None)
    yield project(PROJECTS / "handoff", package=package("handoff"))
    sys.modules.pop("workflow_loop_handoff", None)


def answered(approval=True):
    fakes = Fakes()
    fakes.signals["ticket_update"] = {"note": "close it"}
    fakes.approvals["ask"] = approval
    fakes.effects["http.send@1"] = {"status": 202}
    return fakes


def test_the_suite_of_the_project_passes(handoff):
    refs = suite_refs(handoff)
    assert refs == ["loop/joined", "loop/silent"]
    for ref in refs:
        assert suite_case(handoff, ref)["passed"], ref


def test_the_owner_of_a_key_waits_and_collects(handoff):
    fakes = answered()
    fakes.events.at(60_000, {"ticket": "SEC-2", "user": "ann"})
    run = handoff.run(inputs=TICKET, fakes=fakes)
    assert run.output == {"result": "queued", "detail": "close it"}
    assert run.step("gather").clock_ms == fakes.clock_ms + 120_000
    assert run.step("same_user").output["joined"] is False
    assert run.step("take_all").output == [{"ticket": "SEC-2", "user": "ann"}]
    sent = run.intents[0]["args"]
    assert sent["path"] == "/tickets/{id}/close" and sent["params"] == {"id": "SEC-1"}
    assert sent["json"]["events"] == [{"ticket": "SEC-2", "user": "ann"}]
    assert replayed(handoff, run)["passed"]


def test_a_run_joins_the_owner_of_its_key(handoff):
    fakes = Fakes()
    fakes.claims["same_user"] = {"joined": True, "run_id": OTHER_RUN}
    run = handoff.run(inputs=TICKET, fakes=fakes)
    assert run.output == {"result": "joined", "detail": OTHER_RUN}
    assert not run.ran("gather") and replayed(handoff, run)["passed"]


def test_a_claim_fake_is_only_for_another_owner(handoff):
    fakes = Fakes()
    fakes.claims["same_user"] = {"joined": False, "run_id": OTHER_RUN}
    with pytest.raises(WorkflowTestError, match="this run owns the key, so remove it"):
        handoff.run(inputs=TICKET, fakes=fakes)


@pytest.mark.parametrize("group, step, fault, reason", [
    ("references", "link", Fault("failed", "reference_in_use"), "reference_in_use"),
    ("claims", "same_user", Fault(), "budget_exceeded"),
])
def test_a_refused_reference_or_claim_fails_the_run(handoff, group, step, fault, reason):
    fakes = Fakes()
    getattr(fakes, group)[step] = fault
    run = handoff.run(inputs=TICKET, fakes=fakes)
    assert run.state == "failed" and run.step(step).reason == reason
    assert replayed(handoff, run)["passed"]


@pytest.mark.parametrize("approval, result, state, branch", [
    (False, "denied", "blocked", "denied"),
    (Fault("timed_out"), "no_answer", "timed_out", "timed_out"),
])
def test_a_handler_runs_when_nobody_approves(handoff, approval, result, state, branch):
    run = handoff.run(inputs=TICKET, fakes=answered(approval))
    assert run.state == "completed" and run.output["result"] == result
    assert (run.step("ask").state, run.step("ask").branch) == (state, branch)
    assert not run.ran("send") and replayed(handoff, run)["passed"]


def test_the_handler_of_a_denial_reads_who_denied(handoff):
    run = handoff.run(inputs=TICKET, fakes=answered(Answered(False, by="apikey:soc")))
    assert run.output == {"result": "denied", "detail": "apikey:soc"}
    assert run.step("ask").output == {"denied_by": "apikey:soc", "approved_by": []}
    assert replayed(handoff, run)["passed"]


def test_a_handler_runs_when_no_signal_comes(handoff):
    run = handoff.run(inputs=TICKET, fakes=Fakes())
    assert run.output == {"result": "no_reply", "detail": "SEC-1"}
    assert run.step("wait").branch == "timed_out"


def test_an_early_signal_is_kept_for_its_wait(handoff):
    fakes = answered()
    # It comes long before the wait opens, which is after the sleep of 120 s.
    fakes.signals = type(fakes.signals)().at(5000, "ticket_update", {"note": "early"})
    run = handoff.run(inputs=TICKET, fakes=fakes)
    assert run.output["detail"] == "early"
    assert run.step("wait").clock_ms == fakes.clock_ms + 120_000
    assert replayed(handoff, run)["passed"]


def test_a_run_keeps_eight_signals(handoff):
    def early(fakes, count):
        fakes.signals = type(fakes.signals)()
        for i in reversed(range(count)):
            fakes.signals.at(1000 + i, "ticket_update", {"note": str(i)})
        return fakes

    assert handoff.run(inputs=TICKET, fakes=early(answered(), 8)).output["detail"] == "0"
    # The ninth is refused when it comes, also when no step would take it.
    with pytest.raises(WorkflowTestError, match="came at 1008 ms.* kept 8 signals.*TOO_MANY_WAITING"):
        handoff.run(inputs=TICKET, fakes=early(answered(), 9))
    # One that comes after the run ended is not part of it.
    fakes = early(answered(), 8)
    fakes.signals.at(10**9, "ticket_update", {"note": "late"})
    assert handoff.run(inputs=TICKET, fakes=fakes).output["detail"] == "0"
    fakes = early(Fakes(), 9)
    # The run takes the oldest, so it is the ninth that has no place.
    session = _Session(
        SimpleNamespace(steps={"wait": [{"use": "signal", "timeout_seconds": 60, "with": {"name": {"literal": "ticket_update"}}}]},
                        children={}), fakes, fakes.clock_ms)
    at = {"step_id": "wait", "path": [], "attempt": 1}
    ask = {"call": "signal", "at": at, "now_ms": fakes.clock_ms + 5000, "name": "ticket_update"}
    for i in range(8):
        assert session(ask)["result"] == {"note": str(i)}
    with pytest.raises(WorkflowTestError, match="TOO_MANY_WAITING"):
        session(ask)


def test_an_outside_service_refuses(handoff):
    fakes = answered()
    refusal = {"status": 409, "json": {"error": "already closed"}}
    fakes.effects["http.send@1"] = Fault("failed", "http_refused", response=refusal)
    run = handoff.run(inputs=TICKET, fakes=fakes)
    assert run.state == "failed" and run.step("send").reason == "http_refused"
    assert run.step("send").output == refusal
    assert replayed(handoff, run)["passed"]


@pytest.mark.parametrize("fault, kind, operation, why", [
    (Fault("failed", "not_sent", response={"status": 409}), "effect", "http.send@1", "only an HTTP step that fails"),
    (Fault("failed", "http_refused", response={"status": 500}), "effect", "http.send@1", "from 400 to 499"),
    (Fault("failed", "http_refused", response={"status": 429}), "read", "http.get@1", "from 400 to 499"),
    (Fault("failed", "http_refused", response={"status": 404}), "read", "http.get@1", "ordinary answer"),
    (Fault("failed", "http_refused", response={"status": 409, "json": 1, "text": "x"}), "effect", "http.send@1", "one of json"),
    (Fault("failed", "http_refused", response={"status": 409, "text": "x" * 70_000}), "effect", "http.send@1", "over the limit"),
    (Fault("failed", "http_refused", response={"code": 409}), "effect", "http.send@1", "not an HttpResponse"),
    (Fault("failed", "unknown", response={"status": 404}), "read", "http.get@1", "408, 429 or 500 to 599"),
    (Fault("failed", "unknown", response={"status": 500, "text": "x"}), "poll", "http.get@1", "nothing else"),
    (Fault("failed", "unknown", response={"status": True}), "read", "http.get@1", "408, 429 or 500 to 599"),
    (Fault("failed", "unknown", response=500), "read", "http.get@1", "408, 429 or 500 to 599"),
    (Fault("failed", "unknown", response={"status": 500}), "read", "sensor.get@2", "only an HTTP step"),
])
def test_a_response_that_no_service_gives(fault, kind, operation, why):
    with pytest.raises(ValueError, match=why):
        fault.result(kind, operation)


def test_a_question_to_a_service_can_end_with_its_error():
    for kind, status in (("read", 500), ("read", 429), ("poll", 503)):
        fault = Fault("failed", "unknown", response={"status": status})
        assert fault.result(kind, "http.get@1") == {"status": "failed", "code": "unknown", "value": {"status": status}}
    # An action that got the same answer may have been done.
    with pytest.raises(ValueError, match="not a fault of an effect"):
        Fault("failed", "unknown", response={"status": 500}).result("effect", "http.send@1")
    said = dict(status=500, json={})
    assert 'the code unknown and response={"status": 500}' in _CHECKS["http.get@1"](said, {}, {})
    assert "response" not in _CHECKS["http.send@1"](said, {}, {})


def test_a_404_refuses_a_send_and_not_a_get():
    gone = Fault("failed", "http_refused", response={"status": 404})
    assert gone.result("effect", "http.send@1")["value"] == {"status": 404}


# ---- HTTP requests of an activity ----


@pytest.mark.parametrize("args, why", [
    ({"path": "//evil.example/x"}, "not a path template"),
    ({"path": "/a/{id"}, "not a path template"),
    ({"path": "/a/%zz"}, "not a path template"),
    ({"path": "/a/{id}"}, "one value for each placeholder"),
    ({"path": "/a", "params": {"id": "1"}}, "one value for each placeholder"),
    ({"path": "/a", "headers": {"Authorization": "x"}}, "cannot set the header"),
    ({"path": "/a", "headers": {"X-Trace": "1", "x_trace": "2"}}, "cannot set the header"),
])
def test_a_request_that_the_code_cannot_make(args, why):
    assert why in wrong_template(args)


@pytest.mark.parametrize("args", [
    {"path": "/a/{id}", "params": {"id": ""}},
    {"path": "/a/{id}", "params": {"id": ".."}},
    {"path": "/a/{id}", "params": {"id": "x/../y"}},
    {"path": "/a/{id}", "params": {"id": "7/delete"}},
    {"path": "/a/{id}", "params": {"id": "7\\delete"}},
    {"path": "/a/{id}", "params": {"id": "x\\.."}},
    {"path": "/a/{id}", "params": {"id": "a\nb"}},
    {"path": "/a/{x}{y}", "params": {"x": ".", "y": "."}},
    {"path": "/a/%2e{x}", "params": {"x": "."}},
    {"path": "/a/{id}", "params": {"id": "..;/admin"}},
    {"path": "/a/..{x}", "params": {"x": ";x"}},
    {"path": "/a/..;x/admin"},
    {"path": "/a", "query": {"q": "a\0"}},
])
def test_a_value_that_makes_no_request(args):
    assert wrong_template(args) is None and wrong_values(args)


def test_a_request_that_can_go_out():
    args = {
        "path": "/v2/{org}%2Fx/users/{id}..{to}", "params": {"org": "a b", "id": "x:y..z", "to": "v2;b"}, "query": {"q": "日/"},
        "headers": {"X-Trace": "1", "X-Idempotency-Id": "2", "X-Record-Population": "3"},
    }
    assert wrong_template(args) is None and wrong_values(args) is None


@pytest.mark.parametrize("name", [
    "Cookie", "X_Api_Key", "x-session-id", "If-Match", "X-Forwarded-For", "Idempotency_Key", "Remote-User", "X-Remote-Group", "Impersonate-User", "Proxy",
    "DPoP",
])
def test_headers_that_the_code_does_not_set(name):
    assert wrong_header(name)


def asking(args, *, paths=("/users/{id}",), answer=None):
    """What an activity of one attempt gets from ctx.read of an http.get@1"""
    read = {"operation": "http.get@1", "binding": "dir", "projection": ["/status", "/json"], "max_calls": 2, "paths": list(paths)}
    manifest = {"activities": {"look": {"reads": ["user"]}}, "capabilities": {"reads": {"user": read}}}
    fakes = Fakes()
    fakes.reads["user"] = answer or {"status": 200, "json": {"name": "ann", "auth_token": "x"}}
    session = _Session(SimpleNamespace(manifest=manifest, steps={}, children={}, generation=newest()), fakes, fakes.clock_ms)
    message = {"alias": "look", "at": {"step_id": "look", "path": [], "attempt": 1}, "now_ms": fakes.clock_ms}
    try:
        return session.activity_read(message, "user", args, "k"), session
    except _Stop as stop:
        return stop, session


def test_an_activity_asks_only_the_declared_paths():
    good, _ = asking({"path": "/users/{id}", "params": {"id": "ann"}})
    # Less the credential, and with its place.
    assert good == {"status": 200, "json": {"name": "ann"}, "withheld_fields": ["/json/auth_token"]}
    other, _ = asking({"path": "/admins/{id}", "params": {"id": "ann"}})
    assert "list '/admins/{id}' in the paths of this read in workflow.toml" in str(other.error)
    none, _ = asking({"path": "/users/{id}", "params": {"id": "ann"}}, paths=())
    assert "in the paths of this read" in str(none.error)
    bad, session = asking({"path": "/users/{id}", "params": {"id": ".."}})
    assert bad.fault == {"status": "failed", "code": "invalid_request"} and not session.calls
    assert session.failures == [("look", "ctx.read('user'): the path has a part that is . or ..")]


SENT = {"id": 9223372036854775807, "ids": [-(1 << 53), (1 << 53) - 1, 1e300], "ok": True, "note": "a\0b \ud800 😀"}
GOT = {
    "id": "9223372036854775807", "ids": ["-9007199254740992", 9007199254740991, "1e+300"], "ok": True,
    "note": "a\0b � \U0001f600",
}


def test_a_large_number_of_a_service_arrives_as_text(handoff):
    seen, _ = asking({"path": "/users/{id}", "params": {"id": "ann"}}, answer={"status": 200, "json": SENT})
    assert seen == {"status": 200, "json": GOT}
    refused = Fault("failed", "http_refused", response={"status": 409, "json": SENT})
    assert refused.result("effect", "http.send@1")["value"] == {"status": 409, "json": GOT}
    fakes = answered()
    fakes.effects["http.send@1"] = {"status": 202, "json": SENT}
    run = handoff.run(inputs=TICKET, fakes=fakes)
    assert run.step("send").output == {"status": 202, "json": GOT}
    assert replayed(handoff, run)["passed"]
    # Only the body of a service is read this way.
    wrong, _ = asking({"path": "/users/{id}", "params": {"id": "ann"}}, answer={"status": 1 << 60, "json": SENT})
    assert "non-interoperable number" in str(wrong.error)


def test_graph_of_handoffs():
    from limacharlie.workflow.project import unpack

    bundle = package("handoff")
    data, _, _ = unpack(bundle)
    m = bundle["manifest"]
    model = graph.model(loads(data[m["plan"]["sha256"]]), loads(data[m["source_map"]["sha256"]]))
    labels = {(e["from"], e["label"]) for e in model["edges"] if e.get("label")}
    assert {("ask", "denied"), ("ask", "timed_out"), ("wait", "timed_out"), ("joined", "then")} <= labels
    text = graph.mermaid(model)
    assert "reference ticket" in text and "sleep 120s" in text and "-- denied -->" in text


# ---- a new project ----


def test_init_leaves_no_parent_folder_behind(local_project, tmp_path, monkeypatch):  # noqa: F811
    starter = _starter(local_project, **{"workflow.toml": None})
    root = tmp_path / "a/b/new"
    with pytest.raises(ValueError, match="nightly-export of the service has no workflow.toml"):
        WorkflowProject(root).init(template="nightly-export", starter=starter)
    # This one is refused once its files are written: a schema that it names is missing.
    broken = _starter(local_project, **{"schemas/config.json": None})
    made = []
    monkeypatch.setattr("limacharlie.workflow.project.write_file", lambda path, raw: made.append(path) or write_file(path, raw))
    (tmp_path / "a").mkdir()
    with pytest.raises(ValueError, match="there is no file schemas/config.json"):
        WorkflowProject(root).init(template="nightly-export", starter=broken)
    assert root / "workflow.toml" in made
    # What was there before stays.
    assert (tmp_path / "a").is_dir() and not (tmp_path / "a/b").exists()


def test_text_of_a_project_schema_never_becomes_a_type(local_project):  # noqa: F811
    doc, files = collect(local_project.root, locked=True)
    files = {**files, doc["inputs"]: canonical({
        "type": "object", "additionalProperties": False, "properties": {"a": "int})\nimport os"},
    })}
    with pytest.raises(ValueError, match="invalid or oversized schema"):
        generate(doc, files)


# ---- answers by an outside reference ----

SECRET = b"s" * 32
ANSWER = {"workflow": "ticket-watch", "kind": "ticket", "reference": "SEC-é", "name": "ticket_update"}
RECEIPT = {"run_id": ID, "state": "accepted", "revision": "8", "release_sha256": ID, "artifact_sha256": ID}


def test_a_signed_answer_covers_every_field():
    body = b'{"note":"ok"}'
    signed = answer_signed_bytes(123, OID, "ticket-watch", "d1", "ticket", "SEC-é", "ticket_update", body)
    assert signed == f"a1.123.{OID}.12:ticket-watch.2:d1.6:ticket.6:SEC-é.13:ticket_update.".encode() + body
    headers = answer_headers(SECRET, OID, "ticket-watch", "d1", "ticket", "SEC-é", "ticket_update", body, timestamp=123)
    signature = hmac.new(SECRET, signed, hashlib.sha256).hexdigest()
    path, raw, sent = _prepare("answer_webhook", OID, {
        **ANSWER, "id": "d1", "timestamp": "123", "signature": signature, "body": body.decode(), "idempotency_key": "d1",
    })
    assert path.endswith(f"/{OID}/answers/webhook") and raw == body and sent == headers
    assert headers["X-Workflow-Reference"].encode("latin-1") == "SEC-é".encode()
    # Moving a character from one field to the next gives another text.
    assert answer_signed_bytes(1, OID, "a", "bc", "k", "r", "n", b"1") != answer_signed_bytes(1, OID, "ab", "c", "k", "r", "n", b"1")


@pytest.mark.parametrize("changes", [
    {"reference": " SEC"}, {"reference": "a\nb"}, {"reference": "x" * 257}, {"kind": "No"}, {"delivery_id": "a b"},
    {"body": b"{"}, {"body": b'"' + b"x" * 65536 + b'"'}, {"secret": b"short"},
])
def test_an_answer_that_cannot_be_signed(changes):
    good = {
        "secret": SECRET, "oid": OID, "workflow": "ticket-watch", "delivery_id": "d1", "kind": "ticket", "reference": "SEC-1",
        "name": "go", "body": b"[1]",
    }
    assert answer_headers(**good)["X-Workflow-Signal"] == "go"  # the answer is any JSON value
    with pytest.raises(ValueError):
        answer_headers(**{**good, **changes})


def test_a_signed_answer_needs_no_token(sdk, send):  # noqa: F811
    send.return_value = (200, canonical({**RECEIPT, "kept": True}))
    body = b'"yes"'
    headers = answer_headers(SECRET, OID, "ticket-watch", "d1", "ticket", "SEC-1", "go", body, timestamp=123)
    receipt = sdk.answer_webhook(
        workflow="ticket-watch", kind="ticket", reference="SEC-1", name="go", body=body.decode(), id="d1", timestamp="123",
        signature=headers["X-Workflow-Signature"], idempotency_key="d1",
    )
    assert receipt["kept"] is True
    assert "Authorization" not in send.call_args.args[3]
    with pytest.raises(ValueError, match="is its id"):
        sdk.answer_webhook(
            workflow="ticket-watch", kind="ticket", reference="SEC-1", name="go", body=body.decode(), id="d1",
            timestamp="123", signature=ID, idempotency_key="other",
        )


@pytest.fixture
def ask(cli_sdk, send, tmp_path):  # noqa: F811
    value = tmp_path / "reply.json"
    value.write_text('{"note": "ok"}')

    def run(*args, receipt=RECEIPT):
        send.reset_mock()
        send.side_effect = [(202 if args[0] == "signal" else 200, canonical(receipt))]
        result = CliRunner(mix_stderr=False).invoke(
            cli, ["--output", "json", "workflow", "run", *args, "--value-file", str(value)])
        return result, [loads(c.args[2]) for c in send.call_args_list]

    return run


ANSWER_ARGS = ("answer", "--workflow", "ticket-watch", "--kind", "ticket", "--reference", "SEC-42", "--name", "ticket_update")


def test_cli_answer(ask, send):  # noqa: F811
    result, sent = ask(*ANSWER_ARGS)
    assert result.exit_code == 0, result.stderr
    key = sent[0].pop("idempotency_key")
    assert send.call_args.args[0].endswith("/answers") and sent == [
        {"workflow": "ticket-watch", "kind": "ticket", "reference": "SEC-42", "name": "ticket_update", "value": {"note": "ok"}}
    ]
    assert f"--idempotency-key {key}" in result.stderr and "Kept" not in result.stderr
    result, sent = ask(*ANSWER_ARGS, "--idempotency-key", "mine")
    assert result.stderr == "" and sent[0]["idempotency_key"] == "mine"


@pytest.mark.parametrize("args", [ANSWER_ARGS, ("signal", "--run-id", ID, "--name", "ticket_update")])
def test_cli_says_when_no_step_waits_yet(ask, args):
    result, _ = ask(*args, receipt={**RECEIPT, "kept": True})
    assert result.exit_code == 0 and loads(result.stdout)["kept"] is True
    assert "Kept: no step waits for ticket_update yet." in result.stderr


def test_cli_answer_that_nobody_waits_for(cli_sdk, send):  # noqa: F811
    refusal = {"retryable": False, "error_code": "not_found", "reason_code": "NO_SUCH_WAIT", "message": "nothing waits for this"}
    send.side_effect = [(404, canonical(refusal))]
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["workflow", "run", *ANSWER_ARGS, "--value-file", "-"], input="1")
    assert result.exit_code != 0 and "NO_SUCH_WAIT" in result.stderr


# ---- contract fields ----


def test_new_response_fields():
    validate("Receipt", {**RECEIPT, "kept": True})
    call = {
        "connection": "tracker", "host": "example.com", "method": "POST", "path": "/v2/users/{id}", "status": 201,
        "sent_bytes": 23, "received_bytes": 11, "duration_ms": 5, "operation_id": ID,
    }
    validate("OutsideCall", call)
    endpoint = {"connection": "tracker", "host": "example.com", "method": "GET", "path": "/v2", "token_host": "id.example.com"}
    validate("HttpEndpoint", {**endpoint, "activity": "look", "code_chooses": ["headers", "query"]})
    validate("HttpEndpoint", {**endpoint, "headers": {"X-Trace": "1"}, "query": [{"name": "empty", "value": ""}, {"name": "filled"}]})
    with pytest.raises(ValueError):
        validate("HttpEndpoint", {"connection": "tracker", "host": "example.com", "method": "TRACE", "path": "/v2"})


def test_the_exceptions_are_those_that_the_catalog_lists():
    """A flow may catch exactly these, and each goes on in the handler that the catalog names."""
    exported = {n for n in workflow.__all__ if isinstance(getattr(workflow, n), type) and issubclass(getattr(workflow, n), Exception)}
    assert exported == CATALOG["handlers"].keys()
    guide = skill_files()["reference.md"].decode()
    for name, branch in CATALOG["handlers"].items():
        assert f"except {name}:" in guide and f'"{branch}"' in guide


SENSOR = "11111111-2222-4333-8444-555555555555"
WAITING = {"approval_id": ID, "operation": "sensor.isolate@1", "expires_at_ms": 2**53 - 1}
RUN = {
    "run_id": ID, "workflow": "contain", "state": "awaiting_approval", "revision": "1", "artifact_sha256": ID, "release_sha256": ID,
    "bindings_sha256": ID, "created_ms": 1, "deadline_ms": 2, "trigger": "manual",
}


def test_cli_names_the_sensor_of_an_approval(cli_sdk, send):  # noqa: F811
    def say(answer, *args, flags=("--output", "json")):
        send.side_effect = [(200, canonical(answer))]
        result = CliRunner(mix_stderr=False).invoke(cli, [*flags, "workflow", "run", *args])
        assert result.exit_code == 0, result.stderr
        if flags[0] == "--output":
            assert loads(result.stdout) == answer
            # The next command is tested in test_workflow_next_step.
            return "".join(x for x in result.stderr.splitlines(True) if not x.startswith("To "))
        return result.stderr

    detail = {
        **WAITING, "intent_sha256": ID, "binding": "lc", "target_ref": ID, "arguments_sha256": ID, "fields": {}, "quorum": 1, "votes": 0,
    }
    ask = ("approval", "--run-id", ID, "--approval-id", ID)
    assert say(detail, *ask) == f"Approval {ID}: sensor.isolate@1\n"
    detail["target_sensor"] = {"sid": SENSOR}
    line = f"Approval {ID}: sensor.isolate@1 on sensor {SENSOR} "
    assert say(detail, *ask) == line + "(host name unknown)\n"
    # A sensor chooses its own name.
    detail["target_sensor"]["hostname"] = "ws1\x1b[2K\nApproval"
    said = say(detail, *ask)
    assert said.startswith(line + "(ws1") and "\x1b" not in said and said.count("\n") == 1
    assert say(detail, *ask, flags=("--quiet",)) == ""
    # An operation of a later version is any text.
    said = say({**detail, "operation": "later\x1b[2K\nApproval"}, *ask)
    assert "\x1b" not in said and said.count("\n") == 1

    child = {**WAITING, "run_id": OTHER_RUN, "target_sensor": {"sid": SENSOR, "hostname": "ws1"}}
    run = {**RUN, "pending_approvals": [WAITING, child], "more_approvals": True}
    said = say(run, "get", "--run-id", ID)
    assert said == (
        f"Approval {ID}: sensor.isolate@1\n"
        f"{line}(ws1), of a child run, decide it with --run-id {OTHER_RUN}\n"
        "More approvals may wait than are listed (more_approvals).\n"
    )
    assert say({"items": [RUN, run]}, "list") == said
    assert say({"items": [RUN]}, "list") == ""


def test_cli_shows_the_warnings_of_a_build_that_passed(tool, monkeypatch, tmp_path):  # noqa: F811
    warning = {"code": "superseded_operation", "severity": "warning", "message": "pages can be empty", "hint": "Use another."}
    built = {"ok": True, "diagnostics": [warning]}
    monkeypatch.setattr(WorkflowProject, "build", lambda self, out=None: built)
    for flags, shown in ((("--output", "table"), True), (("--output", "json"), False), (("--output", "table", "--quiet"), False)):
        result = CliRunner(mix_stderr=False).invoke(cli, [*flags, "workflow", "build", "--project", str(tmp_path), "--out", str(tmp_path / "p")])
        assert result.exit_code == 0 and ("warning[superseded_operation]: pages can be empty" in result.stderr) is shown, result.stderr


# ---- cloud adapters ----


@pytest.fixture
def adapters(monkeypatch):
    client = Client(oid=OID, jwt="test-only")
    asked = []

    def request(verb, url, **options):
        asked.append((verb, url, options))
        if isinstance(asked_result[0], BaseException):
            raise asked_result[0]
        return asked_result[0]

    asked_result = [None]
    monkeypatch.setattr(client, "request", request)
    hive = Hive(Organization(client), "cloud_sensor")
    monkeypatch.setattr(cloud_sensor, "_hive", lambda ctx: hive)

    def answer(value):
        asked.clear()
        asked_result[0] = value
        return hive, asked

    return answer


LEASE = {"name": "a/b", "is_enabled": True, "is_held": True, "holder": "h1", "held_since": 5}


def test_lease_and_restart_of_an_adapter(adapters):
    hive, asked = adapters(LEASE)
    assert hive.get_lease("a/b") == LEASE
    assert asked == [("GET", f"hive/cloud_sensor/{OID}/a%2Fb/lease", {})]
    hive, asked = adapters({"name": "a/b", "holder_before": "h1", "requested_at": 6})
    assert hive.restart("a/b")["holder_before"] == "h1"
    # Sent once, whatever the answer.
    assert asked == [("POST", f"hive/cloud_sensor/{OID}/a%2Fb/restart", {"retry_quota_errors": False, "retry_gateway_timeout": False})]


@pytest.mark.parametrize("error, refused", [
    (ApiError("lc_error_code: RECORD_DISABLED", status_code=400), True),
    (PermissionDeniedError("no"), True),
    (AuthenticationError("no key"), True),
    (AuthenticationError("no token", code=503), True),
    (IncompleteRead(b"{"), False),
    (ApiError("not passed on", status_code=503, response_body={"error": "the restart was not sent; retry", "retry": True}), True),
    (ApiError("a proxy", status_code=503, response_body="<html>"), False),
    (ApiError("a proxy", status_code=503, response_body={"error": "unavailable"}), False),
    (ApiError("gone", status_code=502), False),
    (ApiError("late", status_code=504), False),
    (ApiError("late", status_code=408), False),
    (ApiError("connection lost"), False),
    (ConnectionResetError(), False),
])
def test_a_restart_without_a_clear_answer(adapters, error, refused):
    hive, asked = adapters(error)
    with pytest.raises(type(error) if refused else RestartOutcomeUnknown) as raised:
        hive.restart("a")
    assert len(asked) == 1 and isinstance(raised.value, RestartOutcomeUnknown) != refused
    if not refused:
        assert "Do not send it again" in raised.value.suggestion


@pytest.mark.parametrize("reply", [{}, None, {"name": "b"}])
def test_an_unreadable_answer_about_an_adapter(adapters, reply):
    # The client gives {} for a 200 whose body is empty or is not JSON.
    hive, asked = adapters(reply)
    with pytest.raises(RestartOutcomeUnknown):
        hive.restart("a")
    assert len(asked) == 1
    with pytest.raises(ApiError, match="cannot be read"):
        hive.get_lease("a")


def test_cli_cloud_adapter_lease_and_restart(adapters):
    adapters(LEASE)
    result = CliRunner().invoke(cli, ["--output", "json", "cloud-adapter", "lease", "--key", "a/b"])
    assert result.exit_code == 0 and json.loads(result.output) == LEASE
    _, asked = adapters(ApiError("late", status_code=504))
    result = CliRunner().invoke(cli, ["cloud-adapter", "restart", "--key", "a/b"])
    assert isinstance(result.exception, RestartOutcomeUnknown) and len(asked) == 1


# ---- feedback channels ----


@pytest.fixture
def channels(monkeypatch):
    record = HiveRecord("ext-feedback", data={"channels": [
        {"name": "web", "channel_type": "web"},
        {"name": "ops", "channel_type": "slack", "output_name": "slack-1", "later_field": 1},
    ]})
    saved = []
    fb = Feedback(SimpleNamespace(oid=OID, client=None))
    monkeypatch.setattr(fb, "_get_config", lambda: record)
    monkeypatch.setattr(fb, "_set_config", lambda r: saved.append(json.loads(json.dumps(r.data["channels"]))) or {"ok": True})
    monkeypatch.setattr(feedback_command, "_get_feedback", lambda ctx: fb)

    def run(*args):
        saved.clear()
        result = CliRunner().invoke(cli, ["feedback", "channel", *args])
        return result, {c["name"]: c for c in saved[-1]} if saved else None

    return run


def test_cli_channel_accepts_workflow_text(channels):
    _, saved = channels("add", "--name", "n1", "--type", "slack", "--output-name", "s", "--allow-workflow-text")
    assert saved["n1"] == {"name": "n1", "channel_type": "slack", "output_name": "s", "allow_workflow_text": True}
    _, saved = channels("add", "--name", "n2", "--type", "web")
    assert saved["n2"] == {"name": "n2", "channel_type": "web"}


def test_cli_channel_update_changes_only_what_is_given(channels):
    ops = {"name": "ops", "channel_type": "slack", "output_name": "slack-1", "later_field": 1}
    _, saved = channels("update", "--name", "ops", "--allow-workflow-text")
    assert saved["ops"] == {**ops, "allow_workflow_text": True} and saved["web"] == {"name": "web", "channel_type": "web"}
    _, saved = channels("update", "--name", "ops", "--output-name", "slack-2")
    assert saved["ops"] == {**ops, "output_name": "slack-2", "allow_workflow_text": True}
    _, saved = channels("update", "--name", "ops", "--no-allow-workflow-text")
    assert saved["ops"]["allow_workflow_text"] is False
    _, saved = channels("update", "--name", "web", "--output-name", "")
    assert saved["web"] == {"name": "web", "channel_type": "web"}
    for args in (("--name", "ops"), ("--name", "ops", "--output-name", ""), ("--name", "nope", "--allow-workflow-text")):
        result, saved = channels("update", *args)
        assert result.exit_code != 0 and saved is None
