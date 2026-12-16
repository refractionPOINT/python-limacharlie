"""Tests for ``limacharlie workflow fleet`` / ``workflow delegation`` and the policy --fleet option."""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands.sync import _resolve_sync_flags
from limacharlie.errors import ApiError

CTRL = "11111111-2222-3333-4444-555555555555"
T1 = "aaaaaaaa-0000-4000-8000-000000000001"
T2 = "aaaaaaaa-0000-4000-8000-000000000002"
SHA = "b" * 64


def run(args, fmt="json"):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", fmt] + args)


@pytest.fixture
def fleets():
    with patch("limacharlie.commands._workflow_org.Client"), \
            patch("limacharlie.commands._workflow_org.Organization"), \
            patch("limacharlie.commands._workflow_org._fl.WorkflowFleets") as cls:
        inst = MagicMock()
        cls.return_value = inst
        yield inst


class TestPolicyFleet:
    def test_fleet_option(self):
        with patch("limacharlie.commands.workflow.Client"), patch("limacharlie.commands.workflow.Organization"), \
                patch("limacharlie.commands.workflow.Workflows") as cls:
            cls.return_value.set_policy.return_value = {}
            result = run(["workflow", "policy", "set", "hunt", "--sha256", SHA,
                          "--fleet", "customers=investigate,respond", "--fleet", "partners=read"])
            assert result.exit_code == 0, result.stderr
            policy = cls.return_value.set_policy.call_args.args[1]
            assert policy["fleets"] == {"customers": ["investigate", "respond"], "partners": ["read"]}

    def test_bad_fleet_option(self):
        result = run(["workflow", "policy", "set", "hunt", "--sha256", SHA, "--fleet", "customers"])
        assert result.exit_code != 0


class TestFleetCommands:
    def test_set_from_oids_and_file(self, fleets, tmp_path):
        fleets.set_fleet.return_value = {"created": True}
        assert run(["workflow", "fleet", "set", "c", "--oid", T1, "--oid", T2]).exit_code == 0
        assert fleets.set_fleet.call_args.args == ("c", {"oids": [T1, T2]})
        f = tmp_path / "f.json"
        f.write_text('{"oids": ["%s"]}' % T1)
        assert run(["workflow", "fleet", "set", "c", "--file", str(f), "--etag", "e"]).exit_code == 0
        assert fleets.set_fleet.call_args.kwargs == {"etag": "e"}

    def test_set_file_is_strict(self, fleets, tmp_path):
        f = tmp_path / "f.json"
        f.write_text('{"oids": [], "oids": ["%s"]}' % T1)
        result = run(["workflow", "fleet", "set", "c", "--file", str(f)])
        assert result.exit_code != 0 and "duplicate" in result.stderr
        assert not fleets.set_fleet.called

    def test_set_needs_exactly_one_source(self, fleets):
        assert run(["workflow", "fleet", "set", "c"]).exit_code != 0

    def test_import_group(self, fleets):
        fleets.import_group.return_value = {"added": [T1]}
        result = run(["workflow", "fleet", "import-group", "c", "--group", "g1", "--dry-run"])
        assert result.exit_code == 0, result.stderr
        assert fleets.import_group.call_args.kwargs == {"etag": None, "dry_run": True}

    def test_delete_needs_confirm(self, fleets):
        assert run(["workflow", "fleet", "delete", "c"]).exit_code != 0
        assert not fleets.delete_fleet.called

    def test_disable(self, fleets):
        fleets.set_enabled.return_value = {}
        assert run(["workflow", "delegation", "disable", "investigate", "--etag", "e"]).exit_code == 0
        assert fleets.set_enabled.call_args.args == ("workflow_delegation", "investigate", False)
        assert run(["workflow", "fleet", "enable", "c"]).exit_code == 0
        assert fleets.set_enabled.call_args.args == ("workflow_fleet", "c", True)

    def test_lint_exit_code(self, tmp_path):
        good = tmp_path / "g.json"
        good.write_text(json.dumps({"schema": 1, "steps": [{"id": "a", "use": "transform"}]}))
        assert run(["workflow", "fleet", "lint", "--file", str(good)]).exit_code == 0
        bad = tmp_path / "b.json"
        bad.write_text(json.dumps({"schema": 1, "steps": [
            {"id": "x", "use": "sensor.isolate", "organization": {"fleet": "c", "role": "r", "oid": T1}}]}))
        result = run(["workflow", "fleet", "lint", "--file", str(bad)])
        assert result.exit_code == 4 and "approval_required" in result.stdout

    def test_plan_passes_inputs_and_exits_4_when_blocked(self, fleets):
        fleets.plan.return_value = {"ok": False}
        result = run(["workflow", "fleet", "plan", "fanout", "--inputs-json", json.dumps({"targets": [T1]})])
        assert result.exit_code == 4
        kwargs = fleets.plan.call_args.kwargs
        assert kwargs["inputs"] == {"targets": [T1]} and kwargs["target_access"] is None
        fleets.plan.return_value = {"ok": True}
        assert run(["workflow", "fleet", "plan", "fanout", "--inspect-targets"]).exit_code == 0
        assert callable(fleets.plan.call_args.kwargs["target_access"])

    def test_status_and_retry(self):
        run_doc = {"run_id": "r", "workflow": "fanout", "sha256": SHA, "state": "failed",
                   "organization_runs": [{"step": "s", "oid": T1, "state": "failed"},
                                         {"step": "s", "oid": T2, "state": "unknown"}]}
        source = json.dumps({"schema": 1, "steps": [{"id": "s", "use": "for_each_org", "oids": "$input.targets"}]})
        with patch("limacharlie.commands._workflow_org.Client"), \
                patch("limacharlie.commands._workflow_org.Organization"), \
                patch("limacharlie.sdk.workflows.Workflows.get_run", return_value=run_doc), \
                patch("limacharlie.sdk.workflows.Workflows.get_revision", return_value={"source": source}):
            status = run(["workflow", "fleet", "status", "r"])
            assert status.exit_code == 0, status.stderr
            assert json.loads(status.stdout)["counts"] == {"failed": 1, "unknown": 1}
            retry = run(["workflow", "fleet", "retry", "r"])
            assert retry.exit_code == 0, retry.stderr
            out = json.loads(retry.stdout)
            assert out["retry"] == [T1] and out["reconcile"] == [T2] and out["inputs"] == {"targets": [T1]}


class TestDelegationCommands:
    def test_set_from_flags(self, fleets):
        fleets.set_delegation.return_value = {}
        result = run(["workflow", "delegation", "set", "investigate", "--source-oid", CTRL, "--workflow", "hunt",
                      "--identity", "hive://secret/k", "--action", "sensor.get",
                      "--remote-workflow", f"investigate={SHA}"])
        assert result.exit_code == 0, result.stderr
        assert fleets.set_delegation.call_args.args[1] == {
            "source_oid": CTRL, "workflows": ["hunt"], "identity": "hive://secret/k",
            "actions": ["sensor.get"], "remote_workflows": {"investigate": SHA}}

    def test_file_and_flags_are_exclusive(self, fleets, tmp_path):
        f = tmp_path / "d.json"
        f.write_text("{}")
        assert run(["workflow", "delegation", "set", "r", "--file", str(f), "--workflow", "x"]).exit_code != 0

    def test_null_in_file_refused(self, fleets, tmp_path):
        f = tmp_path / "d.json"
        f.write_text('{"source_oid": null}')
        result = run(["workflow", "delegation", "set", "r", "--file", str(f)])
        assert result.exit_code != 0 and "null" in result.stderr


class TestSync:
    def test_all_never_includes_new_hives(self):
        flags = _resolve_sync_flags(True, False, False, False, False, False, False, False, False, False)
        assert "workflow_fleet" not in flags["sync_hives"] and "workflow_delegation" not in flags["sync_hives"]

    def test_flags_select_them(self):
        flags = _resolve_sync_flags(False, False, False, False, False, False, False, False, False, False,
                                    hive_workflow_fleet=True, hive_workflow_delegation=True)
        assert flags["sync_hives"] == {"workflow_fleet": True, "workflow_delegation": True}

    def test_help(self):
        out = CliRunner().invoke(cli, ["sync", "push", "--help"]).output
        assert "--hive-workflow-fleet" in out and "--hive-workflow-delegation" in out


def test_permission_error_surfaces_hint():
    org = MagicMock()
    org.oid = CTRL
    org.client.request.side_effect = ApiError(
        "denied", status_code=400, response_body={"error": "lc_error_code:UNAUTHORIZED - x"})
    from limacharlie.sdk.workflow_fleets import WorkflowFleets
    from limacharlie.sdk.workflows import WorkflowsError
    with pytest.raises(WorkflowsError) as exc:
        WorkflowFleets(org).get_delegation("r")
    assert "secret.get" in exc.value.suggestion
