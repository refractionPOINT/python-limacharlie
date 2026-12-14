"""Tests for the ``limacharlie workflow`` CLI group."""

import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import WorkflowsError

SOURCE = '{\r\n\t"schema": 1,  \n  "inputs": {},\n  "steps": [{"id": "a", "use": "transform", "with": {"t": "hé"}}]\n}\n'
RAW = SOURCE.encode("utf-8")
SHA = hashlib.sha256(RAW).hexdigest()
RUN_ID = "b" * 64


@pytest.fixture
def sdk():
    """A mocked Workflows instance behind the CLI (no Client, no network)."""
    with patch("limacharlie.commands.workflow.Client"), \
            patch("limacharlie.commands.workflow.Organization"), \
            patch("limacharlie.commands.workflow.Workflows") as cls:
        inst = MagicMock()
        cls.return_value = inst
        yield inst


def run(args, input=None, fmt="json"):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", fmt] + args, input=input)


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "wf.json"
    p.write_bytes(RAW)
    return str(p)


class TestHelp:
    def test_group_lists_every_command(self):
        out = CliRunner().invoke(cli, ["workflow", "--help"]).output
        for name in ("catalog", "validate", "simulate", "import-story", "digest", "list", "get",
                     "save", "delete", "policy", "run"):
            assert name in out
        out = CliRunner().invoke(cli, ["workflow", "run", "--help"]).output
        for name in ("start", "list", "get", "approve", "deny", "cancel"):
            assert name in out

    def test_ai_help_explains_the_two_records(self):
        out = " ".join(CliRunner().invoke(cli, ["workflow", "--ai-help"]).output.split())
        assert "workflow_policy" in out
        assert "never touches the policy" in out

    def test_help_uses_no_vendor_name(self):
        out = CliRunner().invoke(cli, ["workflow", "import-story", "--ai-help"]).output.lower()
        assert "tines" not in out


class TestExactBytes:
    def test_validate_sends_the_file_unchanged(self, sdk, src):
        sdk.validate.return_value = {"sha256": SHA, "steps": 1}
        result = run(["workflow", "validate", "--file", src])
        assert result.exit_code == 0, result.stderr
        assert sdk.validate.call_args.args[0].encode("utf-8") == RAW
        assert json.loads(result.stdout) == {"sha256": SHA, "steps": 1}

    def test_stdin_is_read_as_bytes(self, sdk):
        sdk.validate.return_value = {}
        result = run(["workflow", "validate", "--file", "-"], input=RAW)
        assert result.exit_code == 0, result.stderr
        assert sdk.validate.call_args.args[0].encode("utf-8") == RAW

    def test_save_stores_the_file_unchanged(self, sdk, src):
        sdk.save_workflow.return_value = {"name": "inventory", "sha256": SHA}
        result = run(["workflow", "save", "inventory", "--file", src, "--etag", "e1"])
        assert result.exit_code == 0, result.stderr
        args, kwargs = sdk.save_workflow.call_args
        assert args[0] == "inventory"
        assert args[1].encode("utf-8") == RAW
        assert kwargs == {"etag": "e1", "keep_revisions": True, "approved_sha256": None}
        sdk.set_policy.assert_not_called()
        sdk.pin_policy.assert_not_called()

    def test_invalid_utf8_is_refused(self, sdk, tmp_path):
        p = tmp_path / "bad.json"
        p.write_bytes(b'{"a": "\xff"}')
        result = run(["workflow", "save", "inventory", "--file", str(p)])
        assert result.exit_code == 4
        sdk.save_workflow.assert_not_called()

    def test_digest_is_local(self, src):
        with patch("limacharlie.commands.workflow.Client") as client:
            result = run(["workflow", "digest", "--file", src])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == {"sha256": SHA, "bytes": len(RAW)}
        client.assert_not_called()

    def test_get_source_out_writes_the_stored_bytes(self, sdk, tmp_path):
        sdk.get_workflow.return_value = {"name": "inventory", "source": SOURCE, "sha256": SHA, "etag": "e1"}
        out = tmp_path / "out.json"
        result = run(["workflow", "get", "inventory", "--source-out", str(out)])
        assert result.exit_code == 0, result.stderr
        assert out.read_bytes() == RAW
        assert json.loads(result.stdout)["etag"] == "e1"

    def test_get_source_and_source_out_are_exclusive(self, sdk, tmp_path):
        result = run(["workflow", "get", "inventory", "--source", "--source-out", str(tmp_path / "x")])
        assert result.exit_code == 4
        sdk.get_workflow.assert_not_called()

    def test_get_source_prints_only_the_bytes(self, sdk):
        sdk.get_workflow.return_value = {"name": "inventory", "source": SOURCE, "sha256": SHA}
        result = CliRunner(mix_stderr=False).invoke(cli, ["workflow", "get", "inventory", "--source"])
        assert result.exit_code == 0, result.stderr
        assert result.stdout_bytes == RAW

    def test_catalog_example_prints_the_exact_example(self, sdk):
        sdk.get_catalog.return_value = {"schema": 1, "example": SOURCE}
        result = CliRunner(mix_stderr=False).invoke(cli, ["workflow", "catalog", "--example"])
        assert result.exit_code == 0, result.stderr
        assert result.stdout_bytes == RAW


class TestSimulate:
    def test_inputs_and_mocks(self, sdk, src, tmp_path):
        mocks = tmp_path / "mocks.json"
        mocks.write_text('{"review": {"decision": "approve"}}')
        sdk.simulate.return_value = {"state": "completed", "steps": [], "issues": []}
        result = run(["workflow", "simulate", "--file", src, "--inputs-json", '{"n": 1}',
                      "--input", "name=x", "--mocks-file", str(mocks)])
        assert result.exit_code == 0, result.stderr
        args, kwargs = sdk.simulate.call_args
        assert args[0].encode("utf-8") == RAW
        assert kwargs == {"inputs": {"n": 1, "name": "x"}, "mocks": {"review": {"decision": "approve"}}}

    def test_defaults_send_no_inputs_or_mocks(self, sdk, src):
        sdk.simulate.return_value = {"state": "blocked"}
        result = run(["workflow", "simulate", "--file", src])
        assert result.exit_code == 0
        assert sdk.simulate.call_args.kwargs == {"inputs": None, "mocks": None}

    def test_invalid_state_exits_4_with_the_answer_on_stdout(self, sdk, src):
        answer = {"state": "invalid", "issues": [{"path": "steps[0]", "code": "unknown_action", "message": "m"}]}
        sdk.simulate.return_value = answer
        result = run(["workflow", "simulate", "--file", src])
        assert result.exit_code == 4
        assert json.loads(result.stdout) == answer

    @pytest.mark.parametrize("args", [
        ["--inputs-json", "[1]"],
        ["--inputs-json", "{bad"],
        ["--inputs-json", '{"n": NaN}'],
        ["--mocks-json", "{}", "--mocks-file", "x.json"],
        ["--input", "novalue"],
        ["--inputs-json", '{"a": 1}', "--input", "a=2"],
    ])
    def test_bad_inputs_are_refused(self, sdk, src, args):
        result = run(["workflow", "simulate", "--file", src] + args)
        assert result.exit_code == 4
        sdk.simulate.assert_not_called()


class TestImportStory:
    def test_compatible_writes_the_draft_and_saves_nothing(self, sdk, tmp_path):
        story = tmp_path / "story.json"
        story.write_bytes(b'{"agents": []}\n')
        out = tmp_path / "draft.json"
        sdk.import_story.return_value = {"compatible": True, "source": SOURCE, "sha256": SHA, "issues": []}
        result = run(["workflow", "import-story", "--file", str(story), "--source-out", str(out)])
        assert result.exit_code == 0, result.stderr
        assert sdk.import_story.call_args.args[0] == '{"agents": []}\n'
        assert out.read_bytes() == RAW
        sdk.save_workflow.assert_not_called()
        sdk.set_policy.assert_not_called()
        sdk.start_run.assert_not_called()

    def test_incompatible_exits_4_and_writes_nothing(self, sdk, tmp_path):
        story = tmp_path / "story.json"
        story.write_text("{}")
        out = tmp_path / "draft.json"
        sdk.import_story.return_value = {"compatible": False, "issues": [{"path": "agents[0]", "code": "unsupported", "message": "m"}]}
        result = run(["workflow", "import-story", "--file", str(story), "--source-out", str(out)])
        assert result.exit_code == 4
        assert not out.exists()
        assert json.loads(result.stdout)["compatible"] is False


class TestPolicy:
    def test_set_pins_the_digest_of_the_reviewed_file(self, sdk, src):
        sdk.set_policy.return_value = {}
        result = run(["workflow", "policy", "set", "inventory", "--source-file", src, "--allow-manual",
                      "--dr-rule", "general.register-device", "--identity", "hive://secret/k",
                      "--http-host", "inventory.example.org", "--extension", "ext-cases/create_case"])
        assert result.exit_code == 0, result.stderr
        args, kwargs = sdk.set_policy.call_args
        assert args == ("inventory", {
            "sha256": SHA, "allow_manual": True, "dr_rules": ["general.register-device"],
            "identity": "hive://secret/k", "http_hosts": ["inventory.example.org"],
            "extensions": ["ext-cases/create_case"],
        })
        assert kwargs == {"etag": None}

    def test_set_without_flags_denies_everything(self, sdk):
        sdk.set_policy.return_value = {}
        result = run(["workflow", "policy", "set", "inventory", "--sha256", SHA])
        assert result.exit_code == 0, result.stderr
        assert sdk.set_policy.call_args.args[1] == {"sha256": SHA}

    def test_set_needs_a_digest(self, sdk):
        result = run(["workflow", "policy", "set", "inventory", "--allow-manual"])
        assert result.exit_code == 4
        sdk.set_policy.assert_not_called()

    def test_sha_and_file_must_agree(self, sdk, src):
        result = run(["workflow", "policy", "pin", "inventory", "--source-file", src, "--sha256", "0" * 64])
        assert result.exit_code == 4
        assert "is not the digest" in result.stderr
        sdk.pin_policy.assert_not_called()

    def test_pin(self, sdk, src):
        sdk.pin_policy.return_value = {"previous_sha256": "0" * 64}
        result = run(["workflow", "policy", "pin", "inventory", "--source-file", src, "--etag", "e3"])
        assert result.exit_code == 0, result.stderr
        assert sdk.pin_policy.call_args.args == ("inventory", SHA)
        assert sdk.pin_policy.call_args.kwargs == {"etag": "e3"}

    def test_delete_needs_confirm(self, sdk):
        sdk.delete_policy.return_value = {"success": True}
        assert run(["workflow", "policy", "delete", "inventory"]).exit_code == 4
        sdk.delete_policy.assert_not_called()
        assert run(["workflow", "policy", "delete", "inventory", "--confirm"]).exit_code == 0
        sdk.delete_policy.assert_called_once_with("inventory")


class TestRuns:
    def test_start_requires_an_idempotency_key(self, sdk):
        result = run(["workflow", "run", "start", "inventory"])
        assert result.exit_code == 2
        assert "--idempotency-key" in result.stderr
        sdk.start_run.assert_not_called()

    def test_start(self, sdk):
        sdk.start_run.return_value = {"run_id": RUN_ID, "state": "ready", "sha256": SHA}
        result = run(["workflow", "run", "start", "inventory", "--idempotency-key", "k-1",
                      "--inputs-json", '{"sid": "s", "register": true}'])
        assert result.exit_code == 0, result.stderr
        assert sdk.start_run.call_args.args == ("inventory", "k-1")
        assert sdk.start_run.call_args.kwargs == {"inputs": {"sid": "s", "register": True}}
        assert json.loads(result.stdout)["run_id"] == RUN_ID

    @pytest.mark.parametrize("verb", ["approve", "deny"])
    def test_decide(self, sdk, verb):
        sdk.decide.return_value = {"run_id": RUN_ID}
        result = run(["workflow", "run", verb, RUN_ID, "--step", "review", "--approval-id", "a1"])
        assert result.exit_code == 0, result.stderr
        sdk.decide.assert_called_once_with(RUN_ID, "review", "a1", verb)

    def test_decide_needs_the_step_and_approval_id(self, sdk):
        assert run(["workflow", "run", "approve", RUN_ID, "--step", "review"]).exit_code == 2
        sdk.decide.assert_not_called()

    def test_list_all_follows_pages(self, sdk):
        sdk.iter_runs.return_value = iter([{"run_id": "1"}, {"run_id": "2"}])
        result = run(["workflow", "run", "list", "--all", "--state", "approval"])
        assert result.exit_code == 0, result.stderr
        sdk.iter_runs.assert_called_once_with(state="approval", workflow=None, step=None)
        assert json.loads(result.stdout) == [{"run_id": "1"}, {"run_id": "2"}]

    def test_list_all_refuses_a_cursor(self, sdk):
        assert run(["workflow", "run", "list", "--all", "--cursor", "c"]).exit_code == 4

    def test_cancel(self, sdk):
        sdk.cancel_run.return_value = {"run_id": RUN_ID, "state": "cancelled"}
        assert run(["workflow", "run", "cancel", RUN_ID]).exit_code == 0
        sdk.cancel_run.assert_called_once_with(RUN_ID)


class TestErrors:
    def test_service_refusal_is_a_document_on_stderr(self, sdk):
        sdk.start_run.side_effect = WorkflowsError(
            "conflict: ...", status_code=409, response_body={"error": "conflict"})
        result = run(["workflow", "run", "start", "inventory", "--idempotency-key", "k"])
        assert result.exit_code == 1
        doc = json.loads(result.stderr)
        assert doc["error_code"] == "conflict"
        assert doc["status"] == 409
        assert result.stdout == ""

    def test_table_output_prints_text(self, sdk):
        sdk.get_run.side_effect = WorkflowsError("not_found: No such run.", status_code=404, response_body={"error": "not_found"})
        result = run(["workflow", "run", "get", RUN_ID], fmt="table")
        # In table mode the error propagates to the CLI's top-level handler, which prints it as text.
        assert isinstance(result.exception, WorkflowsError)
        assert "No such run" in str(result.exception)


@pytest.mark.parametrize("fmt", ["json", "table"])
def test_validation_issue_reaches_stderr(sdk, src, fmt):
    issue = {"path": "steps[0].use", "code": "unknown_action", "message": "Unknown step"}
    sdk.validate.side_effect = WorkflowsError("Invalid definition", status_code=400, issues=[issue])
    result = run(["workflow", "validate", "--file", src], fmt=fmt)
    assert result.exit_code != 0
    if fmt == "json":
        assert json.loads(result.stderr)["issues"] == [issue]
    else:
        assert "steps[0].use" in result.stderr and "Unknown step" in result.stderr


OLD = '{"schema": 1, "inputs": {}, "steps": [{"id": "a", "use": "transform", "with": {}}]}\r\n'
OLD_SHA = hashlib.sha256(OLD.encode("utf-8")).hexdigest()


class TestRevisions:
    def test_help_lists_the_new_commands(self):
        out = CliRunner().invoke(cli, ["workflow", "--help"]).output
        for name in ("revisions", "rollback", "webhook"):
            assert name in out
        assert "replay" in CliRunner().invoke(cli, ["workflow", "run", "--help"]).output

    def test_save_flags(self, sdk, src):
        sdk.save_workflow.return_value = {}
        result = run(["workflow", "save", "inventory", "--file", src, "--etag", "e1", "--no-revisions",
                      "--approved-sha256", SHA])
        assert result.exit_code == 0, result.stderr
        assert sdk.save_workflow.call_args.kwargs == {"etag": "e1", "keep_revisions": False, "approved_sha256": SHA}

    def test_no_revisions_needs_a_replace(self, sdk, src):
        assert run(["workflow", "save", "inventory", "--file", src, "--no-revisions"]).exit_code == 4
        sdk.save_workflow.assert_not_called()

    def test_revisions_lists_digests_without_sources(self, sdk):
        sdk.get_workflow.return_value = {
            "name": "inventory", "source": SOURCE, "sha256": SHA, "etag": "e1",
            "revisions": [{"sha256": OLD_SHA, "bytes": len(OLD), "source": OLD}],
        }
        result = run(["workflow", "revisions", "inventory"])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == [
            {"sha256": SHA, "bytes": len(RAW), "current": True},
            {"sha256": OLD_SHA, "bytes": len(OLD), "current": False},
        ]

    def test_get_revision_writes_its_exact_bytes(self, sdk, tmp_path):
        sdk.get_revision.return_value = {"name": "inventory", "sha256": OLD_SHA, "source": OLD, "current": False}
        out = tmp_path / "old.json"
        result = run(["workflow", "get", "inventory", "--revision", OLD_SHA, "--source-out", str(out)])
        assert result.exit_code == 0, result.stderr
        assert out.read_bytes() == OLD.encode("utf-8")
        sdk.get_revision.assert_called_once_with("inventory", OLD_SHA)
        sdk.get_workflow.assert_not_called()

    def test_rollback(self, sdk):
        sdk.rollback_workflow.return_value = {"sha256": OLD_SHA, "previous_sha256": SHA}
        result = run(["workflow", "rollback", "inventory", "--sha256", OLD_SHA, "--etag", "e1"])
        assert result.exit_code == 0, result.stderr
        sdk.rollback_workflow.assert_called_once_with("inventory", OLD_SHA, etag="e1", approved_sha256=None)
        sdk.pin_policy.assert_not_called()
        sdk.set_policy.assert_not_called()


class TestPolicyFields:
    def test_set_with_connections_and_triggers(self, sdk, tmp_path):
        sdk.set_policy.return_value = {}
        conns = {"inv": {"host": "inventory.example.org", "secret": "hive://secret/i", "kind": "api_key",
                         "header": "X-Api-Key"}}
        f = tmp_path / "c.json"
        f.write_text(json.dumps(conns))
        result = run(["workflow", "policy", "set", "inventory", "--sha256", SHA,
                      "--http-host", "inventory.example.org", "--connections-file", str(f),
                      "--webhook-secret", "hive://secret/hook", "--allow-schedule", "--allow-subflow"])
        assert result.exit_code == 0, result.stderr
        assert sdk.set_policy.call_args.args[1] == {
            "sha256": SHA, "http_hosts": ["inventory.example.org"], "connections": conns,
            "webhook_secret": "hive://secret/hook", "allow_schedule": True, "allow_subflow": True,
        }

    def test_connection_host_must_be_an_http_host(self, sdk):
        conns = json.dumps({"inv": {"host": "inventory.example.org", "secret": "hive://secret/i", "kind": "bearer"}})
        result = run(["workflow", "policy", "set", "inventory", "--sha256", SHA, "--connections-json", conns])
        assert result.exit_code == 4
        assert "http_hosts" in result.stderr
        sdk.set_policy.assert_not_called()


@pytest.mark.parametrize("group,noun", [
    ("connection", "shared connection"), ("library", "library"), ("table", "table"),
])
def test_record_command_help(group, noun):
    result = run(["workflow", group, "--help"])
    assert result.exit_code == 0
    for action in ("List", "Read a", "Delete a"):
        assert f"{action} {noun} record" in result.output


class TestReplayAndSearch:
    def test_visited_child_on_finished_run(self, sdk):
        sdk.list_runs.return_value = {"runs": [], "cursor": ""}
        args = ["workflow", "run", "list"]
        for flag in ("--help", "--ai-help"):
            assert "visited" in run(args + [flag]).output
        result = run(args + ["--state", "completed", "--step", "invoke.report"])
        assert result.exit_code == 0, result.stderr
        sdk.list_runs.assert_called_once_with(state="completed", cursor=None, workflow=None, step="invoke.report")

    def test_list_filters(self, sdk):
        sdk.list_runs.return_value = {"runs": [], "cursor": ""}
        result = run(["workflow", "run", "list", "--workflow", "inventory", "--step", "review"])
        assert result.exit_code == 0, result.stderr
        sdk.list_runs.assert_called_once_with(state=None, cursor=None, workflow="inventory", step="review")

    def test_replay_with_a_fixed_source(self, sdk, src):
        sdk.replay_run.return_value = {"state": "completed", "sha256": SHA}
        result = run(["workflow", "run", "replay", RUN_ID, "--file", src])
        assert result.exit_code == 0, result.stderr
        args, kwargs = sdk.replay_run.call_args
        assert args == (RUN_ID,)
        assert kwargs["source"].encode("utf-8") == RAW
        assert "mocks" not in kwargs
        assert run(["workflow", "run", "replay", RUN_ID, "--mocks-json", "{}"]).exit_code != 0
        sdk.replay_run.assert_called_once()

    def test_replay_invalid_exits_4(self, sdk):
        sdk.replay_run.return_value = {"state": "invalid", "issues": []}
        assert run(["workflow", "run", "replay", RUN_ID]).exit_code == 4
        assert sdk.replay_run.call_args.kwargs == {"source": None}


class TestWebhook:
    @pytest.fixture
    def files(self, tmp_path):
        body = tmp_path / "body.json"
        body.write_bytes(b'{"sid": "x"}\n')
        secret = tmp_path / "secret"
        secret.write_bytes(b"s3cr3t-value")
        return str(body), str(secret)

    def test_sign_is_local_and_never_prints_the_secret_or_body(self, files):
        from limacharlie.sdk.workflows import webhook_signature
        body, secret = files
        with patch("limacharlie.commands.workflow.Client") as client, \
                patch("limacharlie.commands.workflow.send_webhook") as send:
            result = run(["--oid", "org-1", "workflow", "webhook", "sign", "inventory", "--body-file", body,
                          "--secret-file", secret, "--id", "d-1", "--timestamp", "1700000000"])
        assert result.exit_code == 0, result.stderr
        client.assert_not_called()
        send.assert_not_called()
        out = json.loads(result.stdout)
        assert out["path"] == "/v1/workflows/org-1/hooks/inventory"
        assert out["headers"]["X-Workflow-Signature"] == webhook_signature(
            b"s3cr3t-value", 1700000000, "org-1", "inventory", "d-1", b'{"sid": "x"}\n')
        assert "s3cr3t" not in result.stdout + result.stderr
        assert '"sid"' not in result.stdout

    def test_send_passes_the_exact_bytes(self, files):
        body, secret = files
        with patch("limacharlie.commands.workflow.send_webhook") as send:
            send.return_value = {"run_id": RUN_ID, "state": "ready"}
            result = run(["--oid", "org-1", "workflow", "webhook", "send", "inventory", "--body-file", body,
                          "--secret-file", secret, "--id", "d-1"])
        assert result.exit_code == 0, result.stderr
        send.assert_called_once_with("org-1", "inventory", b'{"sid": "x"}\n', b"s3cr3t-value", "d-1", timestamp=None)

    def test_one_stdin_only(self):
        result = run(["--oid", "org-1", "workflow", "webhook", "sign", "inventory", "--body-file", "-",
                      "--secret-file", "-", "--id", "d"], input=b"{}")
        assert result.exit_code == 4
