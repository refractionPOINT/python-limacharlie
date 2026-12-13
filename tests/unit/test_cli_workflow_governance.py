"""CLI for policy grants, launch, inspection, previews, records, shared records and the private runner."""

import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli

SOURCE = json.dumps({"schema": 1, "inputs": {"detection_id": "string", "reason": "string"},
                     "launch": [{"kind": "detection", "bindings": {"detection_id": "detect_id"}}],
                     "steps": [{"id": "a", "use": "transform", "with": {}}]}) + "\n"
SHA = hashlib.sha256(SOURCE.encode()).hexdigest()
RUN_ID = "b" * 64
ETAG = "e" * 64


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
    p.write_text(SOURCE)
    return str(p)


class TestPolicySet:
    def test_new_flags_build_the_policy(self, sdk, src):
        sdk.set_policy.return_value = {"ok": True}
        result = run(["workflow", "policy", "set", "flow", "--source-file", src, "--allow-manual",
                      "--inspect-seconds", "3600", "--inspect-field", "a.hostname",
                      "--shared-connection", "jira=corp-jira", "--require-review", "--require-tests",
                      "--owner", "SOC", "--max-active", "5", "--max-starts-per-hour", "60", "--paused",
                      "--monitor-json", '{"failures": true}', "--table", "seen=write",
                      "--ai-agent", "triage", "--ai-max-budget-usd", "1.5", "--ai-max-steps", "3",
                      "--private-action", "cmdb-asset"])
        assert result.exit_code == 0, result.output + result.stderr
        name, policy = sdk.set_policy.call_args.args
        assert name == "flow"
        assert policy == {
            "sha256": SHA, "allow_manual": True, "inspect_seconds": 3600, "inspect_fields": ["a.hostname"],
            "shared_connections": {"jira": "corp-jira"}, "require_review": True, "require_tests": True,
            "paused": True, "owner": "SOC", "max_active": 5, "max_starts_per_hour": 60,
            "monitor": {"failures": True}, "tables": {"seen": "write"}, "ai_agents": ["triage"],
            "ai_max_budget_usd": 1.5, "ai_max_steps": 3, "private_actions": ["cmdb-asset"]}

    def test_without_new_flags_nothing_new_is_written(self, sdk, src):
        sdk.set_policy.return_value = {}
        assert run(["workflow", "policy", "set", "flow", "--source-file", src]).exit_code == 0
        assert sdk.set_policy.call_args.args[1] == {"sha256": SHA}

    def test_bad_pair_is_refused_before_any_call(self, sdk, src):
        result = run(["workflow", "policy", "set", "flow", "--source-file", src, "--table", "seen"])
        assert result.exit_code != 0
        sdk.set_policy.assert_not_called()


class TestLaunch:
    def test_inputs(self, sdk, src, tmp_path):
        item = tmp_path / "det.json"
        item.write_text(json.dumps({"detect_id": "d-1", "cat": "x"}))
        result = run(["workflow", "launch", "inputs", "--file", src, "--kind", "detection",
                      "--item-file", str(item), "--input", "reason=triage"])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.output) == {"detection_id": "d-1", "reason": "triage"}
        sdk.assert_not_called()

    def test_suggest(self, sdk, src):
        result = run(["workflow", "launch", "suggest", "--file", src, "--kind", "detection"])
        assert json.loads(result.output) == {"detection_id": "detect_id"}


class TestRoutes:
    def test_inspect_and_reconcile(self, sdk):
        sdk.inspect_run.return_value = {"run_id": RUN_ID, "fields": {}}
        assert run(["workflow", "run", "inspect", RUN_ID]).exit_code == 0
        sdk.inspect_run.assert_called_once_with(RUN_ID)
        sdk.reconcile_run.return_value = {"run_id": RUN_ID, "state": "unknown"}
        assert run(["workflow", "run", "reconcile", RUN_ID, "--expected-seq", "4",
                    "--outcome", "applied"]).exit_code == 0
        sdk.reconcile_run.assert_called_once_with(RUN_ID, "4", "applied")

    def test_preview_defaults_to_test(self, sdk, src):
        sdk.preview_read.return_value = {"fields": {}}
        result = run(["workflow", "preview", "flow", "--step", "lookup", "--source-file", src,
                      "--inputs-json", '{"sid": "s"}'])
        assert result.exit_code == 0, result.stderr
        sdk.preview_read.assert_called_once_with("flow", SHA, "lookup", {"sid": "s"}, environment="test")

    def test_monitors(self, sdk):
        sdk.list_monitors.return_value = {"alerts": [], "partial": False}
        assert run(["workflow", "monitors", "--workflow", "flow"]).exit_code == 0
        sdk.list_monitors.assert_called_once_with(workflow="flow")

    def test_records(self, sdk):
        sdk.search_records.return_value = {"rows": []}
        assert run(["workflow", "records", "search", "seen"]).exit_code == 0
        sdk.search_records.assert_called_once_with("seen", None)
        sdk.iter_records.return_value = iter([])
        assert run(["workflow", "records", "search", "seen", "--all", "--max-pages", "3"]).exit_code == 0
        sdk.iter_records.assert_called_once_with("seen", max_pages=3)
        sdk.change_record.return_value = {"changed": True}
        assert run(["workflow", "records", "put", "seen", "--key", "k", "--value-json", '{"a": 1}']).exit_code == 0
        sdk.change_record.assert_called_with("seen", "k", "put", value={"a": 1}, etag=None)

    def test_record_delete_needs_confirm(self, sdk):
        sdk.change_record.return_value = {"changed": True}
        assert run(["workflow", "records", "delete", "seen", "--key", "k", "--etag", ETAG]).exit_code != 0
        sdk.change_record.assert_not_called()
        assert run(["workflow", "records", "delete", "seen", "--key", "k", "--etag", ETAG, "--confirm"]).exit_code == 0
        sdk.change_record.assert_called_once_with("seen", "k", "delete", etag=ETAG)


class TestSharedRecords:
    def test_connection_set(self, sdk):
        sdk.set_connection.return_value = {}
        result = run(["workflow", "connection", "set", "jira", "--host", "jira.example.com",
                      "--secret", "hive://secret/jira", "--kind", "bearer", "--test-secret", "hive://secret/jira-test"])
        assert result.exit_code == 0, result.stderr
        sdk.set_connection.assert_called_once_with("jira", {
            "host": "jira.example.com", "secret": "hive://secret/jira", "kind": "bearer",
            "test_secret": "hive://secret/jira-test"}, etag=None)

    def test_library_set_reads_the_exact_text(self, sdk, tmp_path):
        content = tmp_path / "t.json"
        content.write_bytes(b'{"version": 1,\r\n "cases": []}')
        sdk.set_library.return_value = {}
        assert run(["workflow", "library", "set", "flow", "--kind", "tests", "--workflow", "flow",
                    "--content-file", str(content)]).exit_code == 0
        sdk.set_library.assert_called_once_with(
            "flow", {"kind": "tests", "content": '{"version": 1,\r\n "cases": []}', "workflow": "flow"}, etag=None)

    def test_table_set(self, sdk):
        sdk.set_table.return_value = {}
        assert run(["workflow", "table", "set", "seen", "--column", "host=string", "--column", "at=timestamp",
                    "--ttl-seconds", "86400", "--etag", "e1"]).exit_code == 0
        sdk.set_table.assert_called_once_with(
            "seen", {"columns": {"host": "string", "at": "timestamp"}, "ttl_seconds": 86400}, etag="e1")

    @pytest.mark.parametrize("group, method", [
        ("connection", "delete_connection"), ("library", "delete_library"), ("table", "delete_table")])
    def test_delete_needs_confirm(self, sdk, group, method):
        getattr(sdk, method).return_value = {}
        assert run(["workflow", group, "delete", "x"]).exit_code != 0
        getattr(sdk, method).assert_not_called()
        assert run(["workflow", group, "delete", "x", "--confirm"]).exit_code == 0
        getattr(sdk, method).assert_called_once_with("x")

    @pytest.mark.parametrize("group, method", [
        ("connection", "list_connections"), ("library", "list_library"), ("table", "list_tables")])
    def test_list(self, sdk, group, method):
        getattr(sdk, method).return_value = []
        assert run(["workflow", group, "list"]).exit_code == 0


class TestPrivate:
    def test_check_prints_no_secret(self, tmp_path):
        from tests.unit.test_sdk_workflow_private import API_KEY, CRED, _config

        ca = tmp_path / "ca.pem"
        ca.write_bytes(_ca_pem())
        path, _ = _config(tmp_path, {"ca.pem": str(ca)})
        result = run(["workflow", "private", "check", "--config", path])
        assert result.exit_code == 0, result.stderr
        out = json.loads(result.output)
        assert out["actions"][0]["endpoint"] == "cmdb.corp.internal at 10.20.30.40:8443"
        assert CRED not in result.output and API_KEY not in result.output

    def test_run_once_uses_its_own_key_and_prints_counts(self, tmp_path):
        from tests.unit.test_sdk_workflow_private import _config

        ca = tmp_path / "ca.pem"
        ca.write_bytes(_ca_pem())
        path, _ = _config(tmp_path, {"ca.pem": str(ca)})
        runner = MagicMock()
        runner.run_once.return_value = {"signalled": 1, "skipped": 0, "failed": 0}
        with patch("limacharlie.sdk.workflow_private.connect", return_value=(MagicMock(), lambda: "apikey:k")) as conn, \
                patch("limacharlie.sdk.workflow_private.PrivateRunner", return_value=runner):
            result = run(["workflow", "private", "run", "--config", path, "--once"])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.output) == {"signalled": 1, "skipped": 0, "failed": 0}
        assert conn.call_args.args[0]["oid"] == "11111111-2222-3333-4444-555555555555"

    def test_bad_config_exits_before_any_connection(self, tmp_path):
        path = tmp_path / "c.json"
        path.write_text('{"version": 1}')
        with patch("limacharlie.sdk.workflow_private.connect") as conn:
            result = run(["workflow", "private", "run", "--config", str(path)])
        assert result.exit_code != 0
        conn.assert_not_called()


def _ca_pem():
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test ca")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def test_new_commands_have_ai_help():
    for path in (["launch", "inputs"], ["run", "inspect"], ["run", "reconcile"], ["preview"], ["records", "put"],
                 ["monitors"], ["library", "set"], ["table", "set"], ["connection", "set"], ["private", "run"]):
        out = CliRunner().invoke(cli, ["workflow", *path, "--ai-help"]).output
        assert len(out) > 100, path


def test_sync_selects_the_shared_record_hives_only_when_named():
    from limacharlie.commands.sync import _resolve_sync_flags

    everything = _resolve_sync_flags(True, *([False] * 9))
    for hive in ("workflow_connection", "workflow_library", "workflow_table"):
        assert hive not in everything["sync_hives"]
    named = _resolve_sync_flags(False, *([False] * 9), hive_workflow_connection=True,
                                hive_workflow_library=True, hive_workflow_table=True)
    assert named["sync_hives"] == {"workflow_connection": True, "workflow_library": True, "workflow_table": True}
    out = CliRunner().invoke(cli, ["sync", "push", "--help"]).output
    assert "--hive-workflow-connection" in out and "--hive-workflow-table" in out
