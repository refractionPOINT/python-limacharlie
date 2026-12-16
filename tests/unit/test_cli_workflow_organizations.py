"""Command surface for controller-owned organizations and policy grants."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands.sync import _EXPLICIT_HIVE_FLAG_MAP
from limacharlie.sdk.workflows import source_sha256

OID = "aaaaaaaa-0000-4000-8000-000000000001"
KEY = "hive://secret/customer"
PAIR = {"oid": OID, "api_key": KEY}
SOURCE = json.dumps({"schema": 1, "inputs": {"customers": "array"}, "steps": [
    {"id": "review", "use": "approval"},
    {"id": "scan", "use": "for_each_org", "targets": [PAIR], "oids": "$input.customers",
     "workflow": "hunt", "sha256": "b" * 64, "max_organizations": 1},
]})


def run(*args, stdin=None):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", *args], input=stdin)


@pytest.fixture
def controller():
    with patch("limacharlie.commands.workflow.Client"), patch("limacharlie.commands.workflow.Organization") as org:
        yield org


def test_grants_repeat_and_are_opt_in(controller):
    with patch("limacharlie.commands.workflow.Workflows.set_policy", return_value={}) as write:
        args = ["workflow", "policy", "set", "hunt", "--sha256", "a" * 64, "--etag", "known"]
        assert run(*args).exit_code == 0
        assert "organization_keys" not in write.call_args.args[1]
        result = run(*args, "--organization-key", KEY, "--organization-key", KEY + "-2")
        assert result.exit_code == 0, result.stderr
        assert write.call_args.args[1]["organization_keys"] == [KEY, KEY + "-2"]
        assert write.call_args.kwargs == {"etag": "known"}
        bad = run(*args, "--organization-key", "raw-key")
        assert bad.exit_code == 4 and "raw-key" not in bad.stderr
        assert run(*args, "--organization-key", KEY, "--organization-key", KEY).exit_code == 4
        assert write.call_count == 2


def test_lint_offline_and_exclude_controller():
    with patch("limacharlie.commands.workflow.Client") as client:
        args = ["workflow", "organizations", "lint", "--file", "-"]
        assert run(*args, stdin=SOURCE).exit_code == 0
        assert run("--oid", OID, *args, stdin=SOURCE).exit_code == 4
        assert run(*args, stdin=SOURCE.replace(KEY, "bad")).exit_code == 4
        client.assert_not_called()


def test_plan_input_and_refusal(controller):
    with patch("limacharlie.commands._workflow_org.organizations.WorkflowOrganizations.plan",
               return_value={"ok": False, "target_api_key_access": "unverified"}) as plan:
        args = ["workflow", "organizations", "plan", "batch", "--file", "-"]
        result = run(*args, "--inputs-json", json.dumps({"customers": [OID]}), stdin=SOURCE)
        assert result.exit_code == 4 and "unverified" in result.stdout
        plan.assert_called_once_with("batch", source=SOURCE, inputs={"customers": [OID]})
        assert run(*args, "--inputs-json", '{"a":1,"a":2}', stdin=SOURCE).exit_code == 4
        assert plan.call_count == 1


def test_status_retry_only_read_run_and_exact_revision(controller):
    doc = {"run_id": "parent", "workflow": "batch", "sha256": source_sha256(SOURCE), "state": "failed",
           "organization_runs": [{"step": "scan", "oid": OID, "state": "failed", "run_id": "child"}]}
    with patch("limacharlie.commands._workflow_org.Workflows") as cls:
        wf = cls.return_value
        wf.get_run.return_value = doc
        wf.get_revision.return_value = {"source": SOURCE}
        result = run("workflow", "organizations", "status", "parent")
        assert result.exit_code == 0 and json.loads(result.stdout)["counts"] == {"failed": 1}
        result = run("workflow", "organizations", "retry", "parent")
        assert result.exit_code == 0
        output = json.loads(result.stdout)
        assert output["inputs"] == {"customers": [OID]}
        assert (output["run_id"], output["workflow"], output["sha256"]) == ("parent", "batch", doc["sha256"])
        wf.get_revision.assert_called_once_with("batch", source_sha256(SOURCE))
        assert run("workflow", "organizations", "retry", "parent", "-f", "-", stdin=SOURCE + " ").exit_code == 4
        assert {c[0] for c in wf.method_calls} == {"get_run", "get_revision"}


def test_retired_commands_and_sync_flags_removed():
    for name in ("fleet", "delegation"):
        assert run("workflow", name, "--help").exit_code != 0
        assert "workflow_" + name not in _EXPLICIT_HIVE_FLAG_MAP.values()
        for verb in ("pull", "push"):
            assert "--hive-workflow-" + name not in run("sync", verb, "--help").stdout
    assert run("workflow", "organizations", "plan", "batch", "--inspect-targets").exit_code != 0
    assert run("workflow", "policy", "set", "hunt", "--fleet", "a=b").exit_code != 0
