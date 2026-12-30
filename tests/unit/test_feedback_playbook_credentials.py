"""The API key of the playbook that a feedback answer starts."""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.feedback import Feedback

REF = "hive://secret/playbook-api-key"

METHODS = ["request_simple_approval", "request_acknowledgement", "request_question"]
COMMANDS = {
    "request-approval": "request_simple_approval",
    "request-ack": "request_acknowledgement",
    "request-question": "request_question",
}


@pytest.mark.parametrize("method", METHODS)
def test_sdk_sends_the_reference_only_when_given(method):
    with patch("limacharlie.sdk.feedback.Extensions") as extensions:
        request = extensions.return_value.request
        feedback = Feedback(MagicMock())

        getattr(feedback, method)("web", "Isolate?", "playbook", playbook_name="contain", playbook_credentials=REF)
        assert request.call_args.args == ("ext-feedback", method)
        assert request.call_args.kwargs["data"] == {
            "channel": "web",
            "question": "Isolate?",
            "feedback_destination": "playbook",
            "playbook_name": "contain",
            "playbook_credentials": REF,
        }

        getattr(feedback, method)("web", "Isolate?", "playbook", playbook_name="contain")
        assert "playbook_credentials" not in request.call_args.kwargs["data"]


@pytest.mark.parametrize("command", COMMANDS)
def test_cli_passes_the_reference_on_as_it_is(command):
    args = [
        "--oid", "00000000-0000-0000-0000-000000000000",
        "feedback", command, "--channel", "web", "--question", "Isolate?",
        "--destination", "playbook", "--playbook", "contain",
    ]
    with patch("limacharlie.commands.feedback._get_feedback") as get_feedback:
        method = getattr(get_feedback.return_value, COMMANDS[command])
        method.return_value = {"request_id": "r"}

        result = CliRunner().invoke(cli, args + ["--playbook-credentials", REF])
        assert result.exit_code == 0, result.output
        assert method.call_args.kwargs["playbook_credentials"] == REF

        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert method.call_args.kwargs["playbook_credentials"] is None


@pytest.fixture
def channels():
    """Runs a channel command on two channels, and gives its result and what it saved."""
    def run(*args):
        record = MagicMock()
        record.data = {"channels": [
            {"name": "ops", "channel_type": "slack", "output_name": "s", "later_field": 1, "slack_signing_secret": "old"},
            {"name": "web", "channel_type": "web"},
        ]}
        with patch("limacharlie.sdk.feedback.Hive") as hive:
            hive.return_value.get.return_value = record
            hive.return_value.set.return_value = {}
            result = CliRunner().invoke(cli, ["--oid", "00000000-0000-0000-0000-000000000000", "feedback", "channel", *args])
            saved = {c["name"]: c for c in record.data["channels"]} if hive.return_value.set.called else None
        return result, saved
    return run


def test_cli_channel_signing_secret(channels):
    ref = "hive://secret/slack-signing-secret"
    _, saved = channels("add", "--name", "n", "--type", "slack", "--output-name", "s", "--slack-signing-secret", ref)
    assert saved["n"] == {"name": "n", "channel_type": "slack", "output_name": "s", "slack_signing_secret": ref}

    ops = {"name": "ops", "channel_type": "slack", "output_name": "s", "later_field": 1}
    _, saved = channels("update", "--name", "ops", "--slack-signing-secret", ref)
    assert saved["ops"] == {**ops, "slack_signing_secret": ref}
    _, saved = channels("update", "--name", "ops", "--output-name", "s2")
    assert saved["ops"] == {**ops, "output_name": "s2", "slack_signing_secret": "old"}
    _, saved = channels("update", "--name", "ops", "--slack-signing-secret", "")
    assert saved["ops"] == ops

    for args in (
        ("add", "--name", "n", "--type", "web", "--slack-signing-secret", ref),
        ("update", "--name", "web", "--slack-signing-secret", ref),
        ("update", "--name", "ops"),
    ):
        result, saved = channels(*args)
        assert result.exit_code != 0 and saved is None
