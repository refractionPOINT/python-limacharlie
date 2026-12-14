"""Tests for ``limacharlie workflow usage`` and ``limacharlie workflow budget ...``."""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import PROFILES
from limacharlie.errors import error_from_status_code
from limacharlie.sdk.workflows import RUN_BUDGET_EXCEEDED, WorkflowsError

OID = "11111111-2222-3333-4444-555555555555"
OID2 = "22222222-3333-4444-5555-666666666666"
V1 = "a" * 64


def _row(workflow="", units=0, limit=-1, version="0"):
    return {"workflow": workflow, "started": units, "credited": 0, "units": units, "manual": units,
            "dr": 0, "schedule": 0, "webhook": 0, "limit": limit, "version": version}


def _usage(workflows=(), month="2026-11"):
    return {"month": month, "resets_at": "2026-12-01T00:00:00Z", "organization": _row(limit=100, units=90),
            "workflows": [_row(w) for w in workflows]}


@pytest.fixture
def sdk():
    with patch("limacharlie.commands.workflow.Client") as client_cls, \
            patch("limacharlie.commands.workflow.Organization"), \
            patch("limacharlie.commands.workflow.Workflows") as cls:
        inst = MagicMock()
        cls.return_value = inst
        inst.client_cls = client_cls
        yield inst


def run(args):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json"] + args)


def _write(tmp_path, name, value):
    p = tmp_path / name
    p.write_text(json.dumps(value))
    return str(p)


ALLOC = {"total": 500, "orgs": [{"oid": OID, "label": "acme", "limit": 300, "workflows": {"triage": 50}},
                                {"oid": OID2, "limit": 200}]}


def test_commands_are_listed_and_discoverable():
    out = CliRunner().invoke(cli, ["workflow", "--help"]).output
    assert "usage" in out and "budget" in out
    out = CliRunner().invoke(cli, ["workflow", "budget", "--help"]).output
    for name in ("set", "plan", "apply", "verify", "report"):
        assert name in out
    listed = {c for p in PROFILES.values() for c in p.get("commands", [])}
    for cmd in ("workflow usage", "workflow budget set", "workflow budget plan", "workflow budget apply",
                "workflow budget verify", "workflow budget report"):
        assert cmd in listed


@pytest.mark.parametrize("path,text", [(["usage"], "run_budget_exceeded"), (["budget", "plan"], "allocation file"),
                                       (["run", "start"], "run_budget_exceeded")])
def test_ai_help_covers_caps_and_the_refusal(path, text):
    out = CliRunner().invoke(cli, ["workflow", *path, "--ai-help"]).output
    assert text in out


class TestUsage:
    def test_one_page_with_assessments(self, sdk):
        sdk.get_run_usage.return_value = _usage(["triage"])
        r = run(["workflow", "usage", "--month", "2026-11"])
        assert r.exit_code == 0, r.stderr
        sdk.get_run_usage.assert_called_once_with("2026-11", workflow=None, after=None)
        out = json.loads(r.output)
        assert out["organization"]["assessment"]["status"] == "alert"
        assert out["organization"]["assessment"]["available"] == 10
        assert out["workflows"][0]["assessment"]["status"] == "unlimited"

    def test_all_follows_pages(self, sdk):
        sdk.list_run_usage.return_value = _usage(["a", "b"])
        assert run(["workflow", "usage", "--all"]).exit_code == 0
        sdk.list_run_usage.assert_called_once_with(None)
        assert run(["workflow", "usage", "--all", "--workflow", "a"]).exit_code != 0


class TestBudgetSet:
    @pytest.mark.parametrize("given,sent", [("unlimited", -1), ("0", 0), ("5000", 5000), ("-1", -1)])
    def test_limits(self, sdk, given, sent):
        sdk.set_run_budget.return_value = {"workflow": "triage", "limit": sent, "version": V1}
        r = run(["workflow", "budget", "set", "--workflow", "triage", "--limit", given, "--expected-version", "0"])
        assert r.exit_code == 0, r.stderr
        sdk.set_run_budget.assert_called_once_with(sent, "0", workflow="triage")

    @pytest.mark.parametrize("given", ["lots", "1e3", "-2", "1000000001", "05"])
    def test_bad_limits_are_refused_locally(self, sdk, given):
        r = run(["workflow", "budget", "set", "--limit", given, "--expected-version", "0"])
        assert r.exit_code != 0 and "--limit" in r.stderr
        sdk.set_run_budget.assert_not_called()


class TestStartRefusal:
    def test_run_budget_exceeded_is_explained_on_stderr(self, sdk, tmp_path):
        from limacharlie.sdk.workflows import _wrap_error
        sdk.start_run.side_effect = _wrap_error(
            error_from_status_code(409, {"error": RUN_BUDGET_EXCEEDED}), True, "runs")
        r = run(["workflow", "run", "start", "triage", "--idempotency-key", "k1"])
        assert r.exit_code != 0
        doc = json.loads(r.stderr)
        assert doc["error_code"] == RUN_BUDGET_EXCEEDED and doc["status"] == 409
        assert "monthly run cap" in doc["error"] and "workflow usage" in doc["suggestion"]
        assert sdk.start_run.call_count == 1


class TestFleet:
    def test_plan_writes_the_plan_and_uses_each_orgs_credentials(self, sdk, tmp_path):
        alloc = _write(tmp_path, "caps.json", ALLOC)
        out_file = tmp_path / "plan.json"
        plan = {"allocations_sha256": "f" * 64, "changes": 0, "errors": 0, "orgs": []}
        with patch("limacharlie.sdk.workflow_budgets.plan_budgets", return_value=plan) as pb:
            r = run(["workflow", "budget", "plan", "--allocations", alloc, "--out", str(out_file)])
        assert r.exit_code == 0, r.stderr
        assert json.loads(out_file.read_text()) == plan
        workflows_for, allocations = pb.call_args.args
        assert [o["oid"] for o in allocations["orgs"]] == [OID, OID2]
        workflows_for({"oid": OID2, "environment": None})
        assert sdk.client_cls.call_args.kwargs["oid"] == OID2

    def test_plan_stdout_is_one_document(self, sdk, tmp_path):
        alloc = _write(tmp_path, "caps.json", ALLOC)
        plan = {"orgs": [], "changes": 0, "errors": 0}
        with patch("limacharlie.sdk.workflow_budgets.plan_budgets", return_value=plan):
            result = run(["workflow", "budget", "plan", "--allocations", alloc, "--out", "-"])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.output) == plan

    def test_plan_exits_4_when_an_org_was_not_read(self, sdk, tmp_path):
        alloc = _write(tmp_path, "caps.json", ALLOC)
        with patch("limacharlie.sdk.workflow_budgets.plan_budgets",
                   return_value={"changes": 0, "errors": 1, "orgs": []}):
            assert run(["workflow", "budget", "plan", "--allocations", alloc]).exit_code == 4

    def test_a_named_environment_must_exist_before_anything_is_read(self, sdk, tmp_path):
        doc = json.loads(json.dumps(ALLOC))
        doc["orgs"][1]["environment"] = "globex"
        alloc = _write(tmp_path, "caps.json", doc)
        with patch("limacharlie.config.list_environments", return_value=["default"]), \
                patch("limacharlie.sdk.workflow_budgets.plan_budgets") as pb:
            r = run(["workflow", "budget", "plan", "--allocations", alloc])
        assert r.exit_code != 0 and "globex" in r.stderr
        pb.assert_not_called()
        with patch("limacharlie.config.list_environments", return_value=["default", "globex"]), \
                patch("limacharlie.sdk.workflow_budgets.plan_budgets",
                      return_value={"changes": 0, "errors": 0, "orgs": []}) as pb:
            assert run(["workflow", "budget", "plan", "--allocations", alloc]).exit_code == 0
        pb.call_args.args[0]({"oid": OID2, "environment": "globex"})
        assert sdk.client_cls.call_args.kwargs["environment"] == "globex"

    def test_shares_over_the_total_are_refused_before_any_call(self, sdk, tmp_path):
        doc = json.loads(json.dumps(ALLOC))
        doc["total"] = 499
        alloc = _write(tmp_path, "caps.json", doc)
        r = run(["workflow", "budget", "plan", "--allocations", alloc])
        assert r.exit_code != 0 and "more than the total" in r.stderr
        sdk.get_run_usage.assert_not_called()

    def test_apply_end_to_end_conflict_exits_4(self, sdk, tmp_path):
        from limacharlie.sdk import workflow_budgets as wb
        alloc_doc = wb.check_allocations(ALLOC)
        plan = {"allocations_sha256": wb.allocations_sha256(alloc_doc), "changes": 2, "orgs": [
            {"oid": OID, "changes": [{"workflow": "", "limit": 300, "current_limit": 100, "expected_version": V1}]},
            {"oid": OID2, "changes": [{"workflow": "", "limit": 200, "current_limit": 100, "expected_version": "0"}]}]}
        sdk.get_run_usage.return_value = _usage()
        sdk.set_run_budget.side_effect = [
            {"workflow": "", "limit": 300, "version": "b" * 64},
            WorkflowsError("conflict", status_code=409, response_body={"error": "conflict"}),
        ]
        r = run(["workflow", "budget", "apply", "--allocations", _write(tmp_path, "caps.json", ALLOC),
                 "--plan", _write(tmp_path, "plan.json", plan), "--concurrency", "1"])
        assert r.exit_code == 4, r.stderr
        out = json.loads(r.output)
        assert (out["applied"], out["conflicts"]) == (1, 1)
        assert sdk.set_run_budget.call_count == 2

    def test_apply_refuses_a_plan_from_another_file(self, sdk, tmp_path):
        plan = {"allocations_sha256": "0" * 64, "orgs": []}
        r = run(["workflow", "budget", "apply", "--allocations", _write(tmp_path, "caps.json", ALLOC),
                 "--plan", _write(tmp_path, "plan.json", plan)])
        assert r.exit_code != 0 and "other allocations" in r.stderr
        sdk.set_run_budget.assert_not_called()

    @pytest.mark.parametrize("in_sync,code", [(True, 0), (False, 4)])
    def test_verify(self, sdk, tmp_path, in_sync, code):
        with patch("limacharlie.sdk.workflow_budgets.verify_budgets",
                   return_value={"in_sync": in_sync, "drifted": 0, "errors": 0, "orgs": []}):
            assert run(["workflow", "budget", "verify", "--allocations",
                        _write(tmp_path, "caps.json", ALLOC)]).exit_code == code

    @pytest.mark.parametrize("partial,code", [(False, 0), (True, 4)])
    def test_report(self, sdk, tmp_path, partial, code):
        with patch("limacharlie.sdk.workflow_budgets.fleet_report",
                   return_value={"partial": partial, "orgs": []}) as fr:
            r = run(["workflow", "budget", "report", "--allocations", _write(tmp_path, "caps.json", ALLOC),
                     "--month", "2026-10", "--workflows"])
        assert r.exit_code == code
        assert fr.call_args.kwargs == {"month": "2026-10", "include_workflows": True, "concurrency": 8}
