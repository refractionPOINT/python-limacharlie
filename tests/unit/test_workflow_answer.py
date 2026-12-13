"""`workflow answer` / `Workflows.submit_answer`: an ai.ask step's AI Session answers its run once."""

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.errors import ValidationError, error_from_status_code
from limacharlie.sdk import workflows as wf_mod
from limacharlie.sdk.workflows import ANSWER_MEANINGS, MAX_ANSWER_BYTES, Workflows, WorkflowsError

OID = "11111111-2222-3333-4444-555555555555"
RUN_ID = "a1" * 32
TOKEN = "f0" * 32
SHA = "c" * 64
MARKER = "answer-marker-7f3e"
ANSWER = {"verdict": "benign", "confidence": 0.9, "reason": MARKER}
RECEIPT = {"run_id": RUN_ID, "state": "running", "sha256": SHA}


@pytest.fixture
def org():
    org = MagicMock()
    org.oid = OID
    org.client = MagicMock()
    return org


@pytest.fixture
def wf(org):
    return Workflows(org)


def _secret_free(text: str) -> None:
    assert TOKEN not in text
    assert MARKER not in text


class TestSubmitAnswer:
    def test_posts_once_to_the_answer_route_with_the_body_redacted(self, wf, org):
        org.client.request.return_value = RECEIPT
        assert wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER) == RECEIPT
        org.client.request.assert_called_once()
        call = org.client.request.call_args
        assert call.args == ("POST", f"workflows/{OID}/runs/{RUN_ID}/answer")
        assert json.loads(call.kwargs["raw_body"]) == {"step": "triage", "token": TOKEN, "answer": ANSWER}
        assert call.kwargs["redact_body"] is True
        assert call.kwargs["retry_gateway_timeout"] is False
        assert call.kwargs["retry_quota_errors"] is False

    @pytest.mark.parametrize("receipt", [{"run_id": "e" * 64, "state": "running"}, {"run_id": RUN_ID}, {}])
    def test_a_receipt_for_another_run_or_without_state_is_an_unknown_outcome(self, wf, org, receipt):
        org.client.request.return_value = receipt
        with pytest.raises(WorkflowsError, match="outcome is unknown"):
            wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER)

    def test_a_lost_connection_is_an_unknown_outcome_and_is_not_resent(self, wf, org):
        org.client.request.side_effect = OSError("reset")
        with pytest.raises(WorkflowsError, match="outcome is unknown") as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER)
        assert org.client.request.call_count == 1
        _secret_free(str(ei.value) + json.dumps(ei.value.to_dict()))

    @pytest.mark.parametrize("args", [
        ("A1" * 32, "triage", TOKEN, ANSWER),  # run id not lowercase
        ("r1", "triage", TOKEN, ANSWER),
        (RUN_ID, "Triage", TOKEN, ANSWER),  # step not a slug
        (RUN_ID, "", TOKEN, ANSWER),
        (RUN_ID, "triage", TOKEN.upper(), ANSWER),
        (RUN_ID, "triage", TOKEN[:-1], ANSWER),
        (RUN_ID, "triage", TOKEN, ["not", "an", "object"]),
        (RUN_ID, "triage", TOKEN, {"x": float("nan")}),
        (RUN_ID, "triage", TOKEN, {"x": object()}),
    ])
    def test_malformed_arguments_are_refused_before_any_request(self, wf, org, args):
        with pytest.raises(ValidationError) as ei:
            wf.submit_answer(*args)
        assert TOKEN not in str(ei.value) and TOKEN.upper() not in str(ei.value)
        org.client.request.assert_not_called()

    def test_the_size_limit_is_16_kib_of_compact_utf8_json(self, wf, org):
        org.client.request.return_value = RECEIPT
        overhead = len(json.dumps({"r": ""}, separators=(",", ":")))
        wf.submit_answer(RUN_ID, "triage", TOKEN, {"r": "x" * (MAX_ANSWER_BYTES - overhead)})
        with pytest.raises(ValidationError, match="limit is 16384") as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, {"r": "é" * (MAX_ANSWER_BYTES // 2)})
        assert "é" not in str(ei.value)
        assert org.client.request.call_count == 1

    def test_an_answer_that_holds_the_token_is_refused_before_any_request(self, wf, org):
        with pytest.raises(ValidationError, match="contains the answer token") as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, {"reason": f"my token is {TOKEN}"})
        assert TOKEN not in str(ei.value)
        org.client.request.assert_not_called()

    @pytest.mark.parametrize("status,code", [
        (400, "bad_request"), (403, "forbidden"), (404, "not_found"), (409, "conflict"), (503, "unavailable"),
    ])
    def test_each_service_code_says_what_it_means_and_keeps_nothing_sent(self, wf, org, status, code):
        # A hostile or buggy relay that echoed the request must not leak it either.
        echoed = {"error": code, "message": f"{TOKEN} {MARKER}",
                  "issues": [{"path": "answer.reason", "code": "invalid", "message": MARKER}]}
        org.client.request.side_effect = error_from_status_code(status, echoed)
        with pytest.raises(WorkflowsError) as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER)
        exc = ei.value
        assert exc.status_code == status
        assert exc.error_code == code
        assert exc.suggestion == ANSWER_MEANINGS[code]
        assert exc.response_body == {"error": code}
        assert exc.issues == [{"path": "answer.reason", "code": "invalid", "message": "invalid"}]
        assert exc.__cause__ is None and exc.__suppress_context__
        _secret_free(str(exc) + json.dumps(exc.to_dict()) + repr(exc.response_body))
        assert org.client.request.call_count == 1

    def test_a_403_without_a_service_code_names_the_permission(self, wf, org):
        org.client.request.side_effect = error_from_status_code(403, {"error": "unauthorized"})
        with pytest.raises(WorkflowsError) as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER)
        assert "workflow.run.get" in ei.value.suggestion
        assert ei.value.error_code is None

    def test_a_404_without_a_service_code_says_workflows_are_not_served(self, wf, org):
        org.client.request.side_effect = error_from_status_code(404, {"error": "not found"})
        with pytest.raises(WorkflowsError) as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER)
        assert "enabled per region" in ei.value.suggestion

    def test_a_gateway_message_that_quotes_the_token_is_redacted(self, wf, org):
        org.client.request.side_effect = error_from_status_code(400, f"bad token {TOKEN}")
        with pytest.raises(WorkflowsError) as ei:
            wf.submit_answer(RUN_ID, "triage", TOKEN, ANSWER)
        assert TOKEN not in str(ei.value) and "[token]" in str(ei.value)
        assert ei.value.response_body is None

    def test_through_a_real_client_with_every_debug_mode_nothing_secret_is_logged(self, monkeypatch):
        from limacharlie import client as client_mod

        class Response:
            def __init__(self):
                self._fp = io.BytesIO(json.dumps(RECEIPT).encode())

            def getheaders(self):
                return []

            def read(self, *args):
                return self._fp.read(*args)

            def close(self):
                pass

        sent = []
        monkeypatch.setattr(client_mod, "urlopen", lambda request, **kw: sent.append(request) or Response())
        log: list[str] = []
        with patch("limacharlie.client.resolve_credentials",
                   return_value={"oid": OID, "uid": None, "api_key": "k", "oauth": None}):
            client = client_mod.Client(print_debug_fn=log.append, debug_curl=True, debug_verbose=True,
                                       debug_full_response=True)
        client._jwt = "jwt"
        assert Workflows(SimpleNamespace(oid=OID, client=client)).submit_answer(RUN_ID, "triage", TOKEN, ANSWER) == RECEIPT
        assert len(sent) == 1
        assert json.loads(sent[0].data)["token"] == TOKEN
        shown = "\n".join(log)
        assert "--- request POST" in shown and "curl " in shown and f"runs/{RUN_ID}/answer" in shown
        _secret_free(shown)


def test_capabilities_list_the_answer_features():
    assert "ai_answers" in wf_mod.CAPABILITIES and "requests" in wf_mod.CAPABILITIES


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@pytest.fixture
def session_env(monkeypatch):
    monkeypatch.setenv("LC_WF_RUN_ID", RUN_ID)
    monkeypatch.setenv("LC_WF_STEP", "triage")
    monkeypatch.setenv("LC_WF_ANSWER_TOKEN", TOKEN)


@pytest.fixture
def sdk():
    with patch("limacharlie.commands.workflow.Client"), \
            patch("limacharlie.commands.workflow.Organization"), \
            patch("limacharlie.commands.workflow.Workflows") as cls:
        inst = MagicMock()
        inst.submit_answer.return_value = RECEIPT
        cls.return_value = inst
        yield inst


@pytest.fixture
def real_sdk():
    """The real Workflows over a mocked transport."""
    org = MagicMock()
    org.oid = OID
    with patch("limacharlie.commands.workflow.Client"), \
            patch("limacharlie.commands.workflow.Organization", return_value=org):
        yield org


def run(args, input=None, fmt="json"):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", fmt, "workflow", "answer"] + args, input=input)


@pytest.fixture
def answer_file(tmp_path):
    p = tmp_path / "answer.json"
    p.write_text(json.dumps(ANSWER))
    return str(p)


class TestAnswerCommand:
    def test_reads_the_session_environment_and_prints_only_the_receipt(self, sdk, session_env, answer_file):
        result = run(["--answer-file", answer_file])
        assert result.exit_code == 0, result.stderr
        sdk.submit_answer.assert_called_once_with(RUN_ID, "triage", TOKEN, ANSWER)
        assert json.loads(result.output) == RECEIPT
        _secret_free(result.output + result.stderr)

    def test_inline_answer_and_stdin(self, sdk, session_env):
        assert run(["--answer", json.dumps(ANSWER)]).exit_code == 0
        assert run(["--answer-file", "-"], input=json.dumps(ANSWER)).exit_code == 0
        assert [c.args for c in sdk.submit_answer.call_args_list] == [(RUN_ID, "triage", TOKEN, ANSWER)] * 2

    def test_run_and_step_flags_override_the_environment(self, sdk, session_env, answer_file):
        other = "b2" * 32
        assert run(["--run-id", other, "--step", "classify", "--answer-file", answer_file]).exit_code == 0
        sdk.submit_answer.assert_called_once_with(other, "classify", TOKEN, ANSWER)

    def test_there_is_no_token_flag(self, sdk, session_env, answer_file):
        result = run(["--token", TOKEN, "--answer-file", answer_file])
        assert result.exit_code == 2
        sdk.submit_answer.assert_not_called()

    @pytest.mark.parametrize("missing", ["LC_WF_RUN_ID", "LC_WF_STEP", "LC_WF_ANSWER_TOKEN"])
    def test_a_missing_or_blank_session_variable_is_refused_by_name(self, sdk, session_env, answer_file,
                                                                    monkeypatch, missing):
        monkeypatch.setenv(missing, "   ")
        result = run(["--answer-file", answer_file])
        assert result.exit_code == 2
        assert f"${missing} is not set" in result.stderr
        _secret_free(result.output + result.stderr)
        sdk.submit_answer.assert_not_called()

    @pytest.mark.parametrize("flag", ["--run-id", "--step"])
    def test_a_blank_flag_is_refused_not_defaulted(self, sdk, session_env, answer_file, flag):
        result = run([flag, " ", "--answer-file", answer_file])
        assert result.exit_code == 2 and f"{flag} must not be blank" in result.stderr
        sdk.submit_answer.assert_not_called()

    @pytest.mark.parametrize("args", [[], ["--answer", "{}", "--answer-file", "x.json"]])
    def test_exactly_one_answer_source(self, sdk, session_env, args):
        result = run(args)
        assert result.exit_code == 2 and "exactly one of --answer or --answer-file" in result.stderr
        sdk.submit_answer.assert_not_called()

    @pytest.mark.parametrize("text,reason", [
        ('{"verdict": "x", "verdict": "' + MARKER + '"}', "same key twice"),
        ('{"reason": "' + MARKER + '", ', "invalid JSON at line 1"),
        ('{"confidence": NaN, "reason": "' + MARKER + '"}', "not a valid JSON answer"),
        ('["' + MARKER + '"]', "must be a JSON object"),
    ])
    def test_a_bad_answer_is_refused_without_quoting_it(self, sdk, session_env, text, reason):
        result = run(["--answer", text])
        assert result.exit_code != 0
        assert reason in result.stderr
        _secret_free(result.output + result.stderr)
        sdk.submit_answer.assert_not_called()

    def test_an_unreadable_or_non_utf8_file_is_refused(self, sdk, session_env, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_bytes(b'{"reason": "\xff"}')
        assert "not valid UTF-8" in run(["--answer-file", str(bad)]).stderr
        assert "cannot read file" in run(["--answer-file", str(tmp_path / "missing.json")]).stderr
        sdk.submit_answer.assert_not_called()

    def test_a_malformed_token_is_refused_without_echoing_it(self, real_sdk, session_env, answer_file, monkeypatch):
        monkeypatch.setenv("LC_WF_ANSWER_TOKEN", "Secret-Token-Value")
        result = run(["--answer-file", answer_file])
        assert result.exit_code != 0
        assert "64 lowercase hex" in result.stderr and "Secret-Token-Value" not in result.stderr
        real_sdk.client.request.assert_not_called()

    @pytest.mark.parametrize("fmt", ["json", "table"])
    def test_a_refusal_is_reported_with_its_meaning_and_without_secrets(self, real_sdk, session_env, answer_file, fmt):
        real_sdk.client.request.side_effect = error_from_status_code(409, {"error": "conflict", "message": TOKEN})
        result = run(["--answer-file", answer_file], fmt=fmt)
        assert result.exit_code != 0
        assert real_sdk.client.request.call_count == 1
        _secret_free(result.output + result.stderr + repr(result.exception))
        if fmt == "json":
            doc = json.loads(result.stderr)
            assert doc["error_code"] == "conflict" and doc["status"] == 409
            assert "Too late to answer" in doc["suggestion"]

    def test_an_invalid_answer_refusal_sends_the_fixed_answer_on_the_next_call(self, real_sdk, session_env, answer_file):
        real_sdk.client.request.side_effect = [error_from_status_code(400, {"error": "bad_request"}), RECEIPT]
        first = run(["--answer-file", answer_file])
        assert first.exit_code != 0 and "still waits" in json.loads(first.stderr)["suggestion"]
        second = run(["--answer-file", answer_file])
        assert second.exit_code == 0 and json.loads(second.output) == RECEIPT
        assert real_sdk.client.request.call_count == 2


def test_answer_is_discoverable():
    from limacharlie.discovery import PROFILES

    assert any("workflow answer" in p["commands"] for p in PROFILES.values())
