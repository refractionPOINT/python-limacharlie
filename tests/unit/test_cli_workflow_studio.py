"""Tests for the ``limacharlie workflow`` studio commands."""

import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import PROFILES

SOURCE = json.dumps({"schema": 1, "inputs": {"sid": "string"}, "steps": [{"id": "a", "use": "transform"}]}) + "\n"
RAW = SOURCE.encode("utf-8")
SHA = hashlib.sha256(RAW).hexdigest()
SECRET = "s3cr3t-value-never-printed"


@pytest.fixture
def sdk():
    with patch("limacharlie.commands.workflow.Client"), \
            patch("limacharlie.commands.workflow.Organization"), \
            patch("limacharlie.commands.workflow.Workflows") as cls:
        inst = MagicMock()
        cls.return_value = inst
        yield inst


def run(args, input=None):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json"] + args, input=input)


@pytest.fixture
def src(tmp_path):
    p = tmp_path / "wf.json"
    p.write_bytes(RAW)
    return str(p)


def _write(tmp_path, name, value):
    p = tmp_path / name
    p.write_text(json.dumps(value))
    return str(p)


def test_help_lists_the_studio_commands():
    out = CliRunner().invoke(cli, ["workflow", "--help"]).output
    for name in ("impact", "test", "operations", "preflight", "stages", "review", "connection"):
        assert name in out
    out = CliRunner().invoke(cli, ["workflow", "run", "--help"]).output
    assert "recover" in out and "signal" in out


def test_every_studio_command_is_discoverable():
    listed = {c for p in PROFILES.values() for c in p.get("commands", [])}
    for cmd in ("workflow impact", "workflow test", "workflow preflight", "workflow stages check",
                "workflow run recover", "workflow run signal", "workflow review approve",
                "workflow connection check", "workflow operations"):
        assert cmd in listed


def test_ai_help_has_no_vendor_name():
    for path in (["impact"], ["test"], ["review"], ["stages"]):
        out = CliRunner().invoke(cli, ["workflow", *path, "--ai-help"]).output.lower()
        assert "tines" not in out and out.strip()


class TestRunCommands:
    def test_recover(self, sdk):
        sdk.recover_run.return_value = {"run_id": "r", "state": "running", "sha256": SHA}
        r = run(["workflow", "run", "recover", "r", "--step", "a", "--expected-seq", "7"])
        assert r.exit_code == 0, r.stderr
        sdk.recover_run.assert_called_once_with("r", "a", "7")

    def test_signal_reads_data_from_a_file_and_never_prints_it(self, sdk, tmp_path):
        sdk.signal_run.return_value = {"run_id": "r", "state": "running", "sha256": SHA}
        data = _write(tmp_path, "d.json", {"token": SECRET})
        r = run(["workflow", "run", "signal", "r", "--step", "w", "--signal-id", "s1", "--data-file", data])
        assert r.exit_code == 0, r.stderr
        sdk.signal_run.assert_called_once_with("r", "w", "s1", {"token": SECRET})
        assert SECRET not in r.output + r.stderr

    def test_signal_needs_data(self, sdk):
        r = run(["workflow", "run", "signal", "r", "--step", "w", "--signal-id", "s1"])
        assert r.exit_code != 0
        sdk.signal_run.assert_not_called()


class TestImpact:
    def test_from_a_samples_file(self, sdk, src, tmp_path):
        sdk.impact.return_value = {"sha256": SHA, "total": 1, "states": {}, "steps": [], "results": []}
        samples = _write(tmp_path, "s.json", [{"sid": SECRET}])
        r = run(["workflow", "impact", "--file", src, "--samples-file", samples, "--mocks-json", "{}"])
        assert r.exit_code == 0, r.stderr
        sdk.impact.assert_called_once_with(SOURCE, [{"sid": SECRET}], mocks={})
        assert SECRET not in r.output

    @pytest.mark.parametrize("since,hours", [("7d", 168), ("30d", 720), ("0720h", 720)])
    def test_from_detections_maps_locally(self, sdk, src, tmp_path, since, hours):
        mapping = _write(tmp_path, "m.json", {"sid": "routing/sid"})
        with patch("limacharlie.sdk.workflow_studio.detection_impact") as impact:
            impact.return_value = {"total": 0}
            r = run(["workflow", "impact", "--file", src, "--from-detections", "--since", since,
                     "--mapping-file", mapping, "--map", "x=detect/event/X", "--category", "rule",
                     "--limit", "5", "--scan-limit", "50", "--inputs-json", '{"flag": true}'])
        assert r.exit_code == 0, r.stderr
        args, kwargs = impact.call_args
        assert args[1] == SOURCE and args[2] == {"sid": "routing/sid", "x": "detect/event/X"}
        assert args[4] - args[3] == hours * 3600
        assert kwargs == {"category": "rule", "limit": 5, "scan_limit": 50, "base_inputs": {"flag": True},
                          "mocks": None}

    @pytest.mark.parametrize("extra,match", [
        ([], "--samples-file or --from-detections"),
        (["--from-detections", "--map", "sid=routing/sid"], "--since"),
        (["--from-detections", "--map", "sid=routing/sid", "--since", "7w"], "--since must be"),
        (["--from-detections", "--map", "sid", "--since", "1d"], "INPUT=FIELD"),
        (["--from-detections", "--since", "1d", "--start", "1", "--end", "2"], "not both"),
    ])
    def test_refuses_bad_options(self, sdk, src, extra, match):
        r = run(["workflow", "impact", "--file", src, *extra])
        assert r.exit_code != 0
        assert match in r.stderr
        sdk.impact.assert_not_called()

    @pytest.mark.parametrize("since", ["²d", "１h", "9" * 5000 + "h", "0d", "31d", "721h"],
                             ids=["superscript", "fullwidth", "oversized", "zero", "days", "hours"])
    def test_invalid_since_is_a_validation_error(self, sdk, src, since):
        with patch("limacharlie.sdk.workflow_studio.detection_impact") as impact:
            r = run(["workflow", "impact", "--file", src, "--from-detections",
                     "--map", "sid=routing/sid", "--since", since])
        assert r.exit_code != 0
        assert "--since must be" in r.stderr
        impact.assert_not_called()

    def test_mapping_options_need_detections(self, sdk, src, tmp_path):
        samples = _write(tmp_path, "s.json", [{}])
        r = run(["workflow", "impact", "--file", src, "--samples-file", samples, "--since", "1d"])
        assert r.exit_code != 0 and "go with --from-detections" in r.stderr


class TestFixtures:
    def test_exit_4_on_a_failing_case_and_no_values_printed(self, sdk, src, tmp_path):
        sdk.simulate.side_effect = [
            {"state": "completed", "steps": [{"step": "a", "state": "completed", "output": {"v": SECRET}}]},
            {"state": "blocked", "steps": []},
        ]
        fixtures = _write(tmp_path, "f.json", {"cases": [
            {"name": "one", "inputs": {"sid": SECRET}, "expect": {"state": "completed"}},
            {"name": "two", "inputs": {"sid": "x"}, "expect": {"state": "completed"}},
        ]})
        r = run(["workflow", "test", "--file", src, "--fixtures", fixtures])
        assert r.exit_code == 4
        report = json.loads(r.output)
        assert (report["passed"], report["failed"]) == (1, 1)
        assert SECRET not in r.output + r.stderr

    def test_all_pass(self, sdk, src, tmp_path):
        sdk.simulate.return_value = {"state": "completed", "steps": []}
        fixtures = _write(tmp_path, "f.json", {"cases": [
            {"name": "one", "inputs": {"sid": "x"}, "expect": {"state": "completed"}}]})
        r = run(["workflow", "test", "--file", src, "--fixtures", fixtures])
        assert r.exit_code == 0, r.stderr


class TestPreflightAndStages:
    def test_preflight_exit_code_follows_readiness(self, sdk, src):
        with patch("limacharlie.sdk.workflow_studio.preflight") as pf:
            pf.return_value = {"records_ready": False, "issues": [{"code": "policy_missing"}]}
            r = run(["workflow", "preflight", "triage", "--expected-file", src])
            assert r.exit_code == 4
            assert pf.call_args.kwargs == {"expected_sha256": SHA, "expected_policy_sha256": None}
            pf.return_value = {"records_ready": True, "issues": []}
            assert run(["workflow", "preflight", "triage"]).exit_code == 0

    @pytest.mark.parametrize("stages", [False, True])
    def test_expected_digest_errors_name_the_actual_flags(self, sdk, tmp_path, src, stages):
        cmd = ["workflow", "preflight", "triage"]
        if stages:
            rollout = _write(tmp_path, "r.json", {"stages": [{"name": "canary", "orgs": ["o1"], "pin": SHA}]})
            cmd = ["workflow", "stages", "check", "triage", "--rollout-file", rollout]
        missing = run(cmd + ["--expected-file", str(tmp_path / "missing.json")])
        assert missing.exit_code != 0
        assert "--expected-file: cannot read file" in missing.stderr
        mismatch = run(cmd + ["--expected-file", src, "--expected-sha256", "0" * 64])
        assert mismatch.exit_code != 0
        assert "--expected-sha256" in mismatch.stderr and "--expected-file" in mismatch.stderr
        assert "--source-file" not in mismatch.stderr and "--sha256" not in mismatch.stderr

    def test_stages_check(self, sdk, tmp_path):
        rollout = _write(tmp_path, "r.json", {"stages": [{"name": "canary", "orgs": ["o1"], "pin": SHA}]})
        with patch("limacharlie.sdk.workflow_studio.stages_preflight") as sp:
            sp.return_value = {"workflow": "triage", "stages": [{"name": "canary", "ready": 0, "total": 1}]}
            r = run(["workflow", "stages", "check", "triage", "--rollout-file", rollout])
        assert r.exit_code == 4
        assert sp.call_args.args[1:] == ("triage", [{"name": "canary", "orgs": ["o1"], "pin": SHA}])


class TestReviews:
    ANSWER = {"events": [], "partial": False}

    def test_request_uses_the_source_digest(self, sdk, src):
        sdk.add_review.return_value = self.ANSWER
        r = run(["workflow", "review", "request", "triage", "--source-file", src, "--message", "please"])
        assert r.exit_code == 0, r.stderr
        sdk.add_review.assert_called_once_with("triage", SHA, "request", message="please", thread=None)

    def test_approve_and_changes(self, sdk, tmp_path):
        sdk.decide_review.return_value = self.ANSWER
        msg = tmp_path / "m.txt"
        msg.write_text("looks good\n")
        assert run(["workflow", "review", "approve", "triage", "--sha256", SHA, "--message-file", str(msg)]).exit_code == 0
        sdk.decide_review.assert_called_with("triage", SHA, "approve", message="looks good\n")
        assert run(["workflow", "review", "changes", "triage", "--sha256", SHA]).exit_code == 0
        sdk.decide_review.assert_called_with("triage", SHA, "changes", message=None)

    def test_a_digest_is_required(self, sdk):
        r = run(["workflow", "review", "list", "triage"])
        assert r.exit_code != 0
        sdk.list_reviews.assert_not_called()


class TestOperationsAndConnections:
    def test_operations(self, sdk):
        sdk.operations.return_value = {"total": 0}
        assert run(["workflow", "operations", "--window", "7d"]).exit_code == 0
        sdk.operations.assert_called_once_with(workflow=None, window="7d")
        assert run(["workflow", "operations", "--window", "2d"]).exit_code != 0

    @pytest.mark.parametrize("status,code", [("ok", 0), ("denied", 4), ("unavailable", 4)])
    def test_connection_check(self, sdk, status, code):
        sdk.check_connection.return_value = {"status": status}
        r = run(["workflow", "connection", "check", "triage", "--connection", "crm", "--action", "crm/get"])
        assert r.exit_code == code
        assert json.loads(r.output) == {"status": status}
