"""What an action or a read shows a person: lists and objects too, in the SDK and in every output format. Offline only."""

import json

import pytest
import yaml
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_sdk_workflows import ARTIFACT, AT, FUTURE, ID
from tests.unit.test_workflow_wave2 import cli_sdk, sdk, send  # noqa: F401

SID = "00000000-0000-4000-8000-000000000003"
BODY = '{"body":"' + "Host isolated, see the case. " * 8 + '","labels":["edr","triaged"]}'
# As the service shows each action to somebody who may decide it.
SHOWN = {
    "http.send@1": {
        "host": "api.example.com",
        "method": "POST",
        "path": "/v1/tickets/{id}/notes",
        "params": {"id": "SEC-42"},
        "query": {"notify": "yes"},
        "headers": {"X-Team": "SOC"},
        "json": BODY,
        "address": [
            {"text": "/v1/tickets/"}, {"text": "SEC-42", "filled": True}, {"text": "/notes"},
            {"text": "?notify="}, {"text": "[redacted]", "filled": True, "hidden": True},
        ],
    },
    "sensor.tag@1": {"sid": SID, "add": ["triaged", "vip"], "remove": ["new"], "ttl_s": 3600},
    "cases.update@2": {
        "case_number": 7, "expected_last_updated_at": "2026-12-01T00:00:00Z", "status": "resolved",
        "tags": ["phishing", "vip", "emea", "q4"], "assignees": [], "conclusion": "Line one.\nLine two.",
    },
}


def approval(operation, fields=None):
    return {
        "approval_id": ID, "intent_sha256": ID, "operation": operation, "binding": "demo", "target_ref": ID,
        "arguments_sha256": ID, "quorum": 1, "votes": 0, "expires_at_ms": FUTURE, "fields": fields or SHOWN[operation],
    }


def sample(fields):
    return {
        "workflow": "demo", "release_sha256": ID, "artifact_sha256": ARTIFACT, "at": AT, "operation": "sensor.list@1",
        "observed_at_ms": 3, "fields": fields,
    }


def show(*args, output):
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", output, "workflow", "run", "approval", "--run-id", ID, "--approval-id", ID, *args]
    )
    assert result.exit_code == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("operation", SHOWN)
def test_an_approval_shows_the_whole_action(cli_sdk, send, operation):  # noqa: F811
    detail = approval(operation)
    send.return_value = 200, canonical(detail)
    assert cli_sdk.get_approval(run_id=ID, approval_id=ID) == detail
    assert json.loads(show(output="json")) == detail
    assert yaml.safe_load(show(output="yaml")) == detail

    # A terminal gets a table. The action is below it, and nothing of it is counted or cut.
    head, below = show(output="table").split("\nfields:\n")
    assert operation in head and "keys}" not in head
    assert yaml.safe_load(below) == detail["fields"]


def test_how_a_terminal_shows_an_action(cli_sdk, send):  # noqa: F811
    send.return_value = 200, canonical(approval("cases.update@2"))
    assert show(output="table").split("\nfields:\n")[1] == (
        "  assignees: []\n"
        "  case_number: 7\n"
        "  conclusion: |-\n"
        "    Line one.\n"
        "    Line two.\n"
        "  expected_last_updated_at: '2026-12-01T00:00:00Z'\n"
        "  status: resolved\n"
        "  tags:\n"
        "  - phishing\n"
        "  - vip\n"
        "  - emea\n"
        "  - q4\n"
    )
    send.return_value = 200, canonical(approval("http.send@1"))
    assert f"  json: '{BODY}'\n" in show(output="table")


@pytest.mark.parametrize("text", ["a\x1b[2Jb", "a\nb\x1b[2Jc", "a\x9b2Jb", "a\x85b\nc", "a\rb\nc", "a\u202egnp.exe", "a\n\u200bb"])
def test_a_value_never_controls_the_terminal(cli_sdk, send, text):  # noqa: F811
    send.return_value = 200, canonical(approval("notify.person@2", {"text": text, "list": [{text: 1}]}))
    shown = show(output="table")
    assert not set(shown) & {"\x1b", "\x9b", "\x85", "\r", "\u202e", "\u200b"}
    assert yaml.safe_load(shown.split("\nfields:\n")[1]) == {"text": text, "list": [{text: 1}]}


def test_saved_to_a_file(cli_sdk, send, tmp_path):  # noqa: F811
    detail = approval("sensor.tag@1")
    send.return_value = 200, canonical(detail)
    for output in ("json", "table"):
        path = tmp_path / f"{output}.json"
        assert "vip" not in show("--out", str(path), output=output)
        assert json.loads(path.read_text()) == detail


def test_chosen_columns_stay_a_table(cli_sdk, send):  # noqa: F811
    send.return_value = 200, canonical(approval("sensor.tag@1"))
    result = CliRunner(mix_stderr=False).invoke(
        cli, ["--output", "table", "--fields", "operation", "workflow", "run", "approval", "--run-id", ID, "--approval-id", ID]
    )
    assert result.exit_code == 0 and "sensor.tag@1" in result.stdout and "fields:" not in result.stdout


def test_a_sample_shows_lists_and_objects(cli_sdk, send, tmp_path):  # noqa: F811
    fields = {"items": [{"sid": SID, "tags": ["vip", "emea"]}], "next": {"cursor": None}}
    request = {"workflow": "demo", "release_sha256": ID, "at": AT, "inputs": {}, "idempotency_key": "k"}
    send.return_value = 200, canonical(sample(fields))
    assert cli_sdk.preview_read(**request, consent=True) == sample(fields)

    path = tmp_path / "request.json"
    path.write_text(json.dumps({**request, "consent": True}))
    for output in ("json", "table"):
        result = CliRunner(mix_stderr=False).invoke(
            cli, ["--output", output, "workflow", "reads", "preview", "--file", str(path)]
        )
        assert result.exit_code == 0, result.stderr
        shown = json.loads(result.stdout)["fields"] if output == "json" else yaml.safe_load(result.stdout.split("\nfields:\n")[1])
        assert shown == fields


def test_what_is_still_refused(sdk, send):  # noqa: F811
    # An approval without an object of fields breaks the contract, and an inspection shows single values only.
    send.return_value = 200, canonical({**approval("sensor.tag@1"), "fields": ["vip"]})
    with pytest.raises(WorkflowsError):
        sdk.get_approval(run_id=ID, approval_id=ID)
    inspection = {"workflow": "demo", "run_id": ID, "artifact_sha256": ARTIFACT, "expires_at_ms": FUTURE}
    send.return_value = 200, canonical({**inspection, "fields": {"tags": ["vip"]}})
    with pytest.raises(WorkflowsError):
        sdk.inspect_run(run_id=ID)


def test_the_history_shows_each_question_to_an_ai(cli_sdk, send):  # noqa: F811
    def event(state, attempt=1, **more):
        at = {"step_id": "judge", "path": [{"scope": "each", "key": "2"}], "attempt": attempt}
        return {"job_id": ID, "seq": "1", "at": at, "state": state, "committed_at": "2026-12-23T18:04:05.123456789Z", **more}

    asked = {"alias": "verdict", "agent": "soc-analyst", "model": "m\x1b[2J", "input_tokens": 210, "output_tokens": 30}
    guessed = {"alias": "verdict", "agent": "soc-analyst", "input_tokens": 3248, "output_tokens": 400, "estimated": True}
    page = {"items": [
        event("ready", reason="ai_unavailable", ask=guessed), event("completed", 2, ask=asked),
        event("approval", decided_by_label="ana@example.com"),
    ]}
    send.return_value = 200, canonical(page)

    def events(*options):
        result = CliRunner(mix_stderr=False).invoke(cli, [*options, "workflow", "run", "events", "--run-id", ID])
        assert result.exit_code == 0, result.stderr
        return result.stdout

    table, below = events("--output", "table", "-W").split("\nQuestions to an AI:\n")
    assert "2026-12-23T18:04:05Z" in table and "ready (ai_unavailable)" in table and "ana@example.com" in table
    assert below == (
        "  each[2]/judge  verdict: agent soc-analyst, at most 3248 tokens in and at most 400 out\n"
        "  each[2]/judge  verdict: agent soc-analyst, model m\\x1b[2J, 210 tokens in and 30 out\n"
    )
    assert json.loads(events("--output", "json")) == page
    assert events("--output", "table", "--quiet") == ""

    send.return_value = 200, canonical({"items": [event("approval")]})
    assert "Questions" not in events("--output", "table")

    # Who answered a question did not decide an approval.
    for waits, said in (("signal", "answered by ana@example.com"), ("approval", "ana@example.com")):
        done = event("completed", reason="next", decided_by="user:ana", decided_by_label="ana@example.com")
        send.return_value = 200, canonical({"items": [event(waits), done]})
        shown = events("--output", "table", "-W")
        assert said in shown and ("answered by" in shown) == (waits == "signal")

    # A job knows only the question of the step that it is at.
    job = {"job_id": ID, "at": page["items"][0]["at"], "state": "failed", "revision": "3", "ask": guessed}
    send.return_value = 200, canonical({"items": [job]})
    result = CliRunner(mix_stderr=False).invoke(cli, ["--output", "table", "workflow", "run", "jobs", "--run-id", ID])
    assert "\n  each[2]/judge  verdict: agent soc-analyst, at most 3248 tokens in and at most 400 out\n" in result.stdout
