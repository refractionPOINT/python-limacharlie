"""CLI tests for the host-posture group (Host Posture extension and its rule hive)."""

from __future__ import annotations

import json
from unittest.mock import patch, MagicMock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import get_explain
from limacharlie.sdk.host_posture import SCAN_STATES


def _record(data):
    rec = MagicMock()
    rec.to_dict.return_value = {"data": data, "usr_mtd": {"enabled": True}, "sys_mtd": {"etag": "e1"}}
    return rec


@pytest.fixture
def hive():
    with patch("limacharlie.commands._hive_shortcut.Client"), \
         patch("limacharlie.commands._hive_shortcut.Organization"), \
         patch("limacharlie.commands._hive_shortcut.Hive") as hive_cls:
        mock_hive = MagicMock()
        hive_cls.return_value = mock_hive
        yield hive_cls, mock_hive


@pytest.fixture
def sdk():
    with patch("limacharlie.commands.host_posture.Client"), \
         patch("limacharlie.commands.host_posture.Organization"), \
         patch("limacharlie.commands.host_posture.HostPosture") as cls:
        inst = MagicMock()
        cls.return_value = inst
        yield inst


def run(args):
    return CliRunner().invoke(cli, ["--output", "json"] + args)


class TestRulesHive:
    def test_list_get_delete_target_the_rule_hive(self, hive):
        hive_cls, mock_hive = hive
        mock_hive.list.return_value = {"lc.a": _record({"rule": {"id": "lc.a"}})}
        mock_hive.get.return_value = _record({"rule": {"id": "lc.a"}})
        mock_hive.delete.return_value = {}

        assert run(["host-posture", "rules", "list"]).exit_code == 0
        assert hive_cls.call_args[0][1] == "host_posture_rule"
        assert run(["host-posture", "rules", "get", "--key", "lc.a"]).exit_code == 0
        mock_hive.get.assert_called_once_with("lc.a")
        # delete needs --confirm
        assert run(["host-posture", "rules", "delete", "--key", "lc.a"]).exit_code != 0
        mock_hive.delete.assert_not_called()
        assert run(["host-posture", "rules", "delete", "--key", "lc.a", "--confirm"]).exit_code == 0
        mock_hive.delete.assert_called_once_with("lc.a")

    def test_set_sends_the_record_unvalidated(self, hive, tmp_path):
        hive_cls, mock_hive = hive
        mock_hive.set.return_value = {}
        body = tmp_path / "rule.yaml"
        # Not a valid rule: the server is the only validator and must see it as is.
        body.write_text("rule: {id: acme.x, version: 1, nonsense: true}\nscope: {sensor_tags: [prod]}\n")

        result = run(["host-posture", "rules", "set", "--key", "acme.x", "--input-file", str(body), "--enabled"])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "host_posture_rule"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "acme.x" and record.enabled is True
        assert record.data == {"rule": {"id": "acme.x", "version": 1, "nonsense": True},
                               "scope": {"sensor_tags": ["prod"]}}

    def test_enable_and_disable_write_metadata_only(self, hive):
        _, mock_hive = hive
        mock_hive.get_metadata.return_value = MagicMock(data=None)
        mock_hive.set.return_value = {}
        assert run(["host-posture", "rules", "disable", "--key", "lc.a"]).exit_code == 0
        record = mock_hive.set.call_args[0][0]
        assert record.enabled is False and record.data is None


class TestCommands:
    def test_scan(self, sdk):
        sdk.scan.return_value = {"job_id": "j", "sid": "s1", "platform": "linux", "tasks_issued": 1}
        result = run(["host-posture", "scan", "--sid", "s1"])
        assert result.exit_code == 0, result.output
        sdk.scan.assert_called_once_with("s1")
        assert json.loads(result.output)["job_id"] == "j"

    def test_scan_requires_sid(self, sdk):
        assert run(["host-posture", "scan"]).exit_code != 0

    def test_sweep_tags(self, sdk):
        sdk.sweep.return_value = {"job_id": "j", "sensors_tasked": 3}
        assert run(["host-posture", "sweep"]).exit_code == 0
        sdk.sweep.assert_called_with(None)
        assert run(["host-posture", "sweep", "--tag", "prod", "--tag", "web"]).exit_code == 0
        sdk.sweep.assert_called_with(["prod", "web"])

    def test_status(self, sdk):
        sdk.status.return_value = {"rules": 3}
        assert run(["host-posture", "status"]).exit_code == 0
        sdk.status.assert_called_once_with()

    def test_install_defaults_arguments_and_failure_exit(self, sdk):
        sdk.install_default_pack.return_value = {"created": [], "updated": [], "skipped": [], "failed": []}
        assert run(["host-posture", "install-defaults"]).exit_code == 0
        sdk.install_default_pack.assert_called_with(None, update=False, force=False, enabled=True, dry_run=False)
        assert run(["host-posture", "install-defaults", "--id", "a", "--id", "b", "--update", "--force", "--disabled", "--dry-run"]).exit_code == 0
        sdk.install_default_pack.assert_called_with(["a", "b"], update=True, force=True, enabled=False, dry_run=True)
        sdk.install_default_pack.return_value = {"created": [], "updated": [], "skipped": [], "failed": [{"id": "a"}]}
        assert run(["host-posture", "install-defaults"]).exit_code == 1

    def test_results_queries_pass_server_side_filters(self, sdk):
        sdk.query_hosts.return_value = {"hosts": [], "next_cursor": ""}
        run(["host-posture", "results", "hosts", "--platform", "windows", "--severity", "high",
             "--status", "fail", "--search", "srv", "--limit", "10", "--cursor", "c"])
        sdk.query_hosts.assert_called_with(
            platform="windows", severity="high", status="fail", search="srv", os_state=None, state=None, cursor="c", limit=10)
        sdk.query_rules.return_value = {"rules": []}
        run(["host-posture", "results", "rules", "--severity", "critical"])
        sdk.query_rules.assert_called_with(severity="critical", platform=None, search=None, cursor=None, limit=None)
        sdk.query_rule_hosts.return_value = {"hosts": []}
        run(["host-posture", "results", "rule-hosts", "--rule-id", "lc.a"])
        sdk.query_rule_hosts.assert_called_with("lc.a", "fail", cursor=None, limit=None)
        sdk.query_host.return_value = {}
        run(["host-posture", "results", "host", "--sid", "s1"])
        sdk.query_host.assert_called_with("s1")
        sdk.query_summary.return_value = {}
        assert run(["host-posture", "results", "summary"]).exit_code == 0

    def test_standards_passes_filters_and_paging(self, sdk):
        sdk.query_standards.return_value = {"standards": []}
        assert run(["host-posture", "results", "standards"]).exit_code == 0
        sdk.query_standards.assert_called_with(
            framework=None, benchmark=None, status=None, search=None, cursor=None, limit=None)
        assert run(["host-posture", "results", "standards", "--framework", "stig", "--benchmark", "rhel-9",
                    "--status", "not_assessed", "--search", "ssh", "--cursor", "c", "--limit", "1000"]).exit_code == 0
        sdk.query_standards.assert_called_with(
            framework="stig", benchmark="rhel-9", status="not_assessed", search="ssh", cursor="c", limit=1000)
        sdk.query_all_standards.assert_not_called()

    def test_hosts_os_state_filter(self, sdk):
        sdk.query_hosts.return_value = {"hosts": []}
        assert run(["host-posture", "results", "hosts", "--os-state", "unknown"]).exit_code == 0
        sdk.query_hosts.assert_called_with(
            platform=None, severity=None, status=None, search=None, os_state="unknown", state=None, cursor=None, limit=None)
        assert run(["host-posture", "results", "hosts", "--os-state", "bogus"]).exit_code != 0

    def test_hosts_state_filter(self, sdk):
        sdk.query_hosts.return_value = {"hosts": []}
        assert run(["host-posture", "results", "hosts", "--state", "update_needed"]).exit_code == 0
        sdk.query_hosts.assert_called_with(
            platform=None, severity=None, status=None, search=None, os_state=None, state="update_needed",
            cursor=None, limit=None)
        assert run(["host-posture", "results", "hosts", "--state", "bogus"]).exit_code != 0

    def test_unspecified_selects_the_controls_with_no_benchmark(self, sdk):
        sdk.query_standards.return_value = {"standards": []}
        sdk.query_all_standards.return_value = {"standards": [], "next_cursor": ""}
        for args in (["--unspecified"], ["--benchmark", "-"], ["--unspecified", "--benchmark", "-"]):
            sdk.query_standards.reset_mock()
            assert run(["host-posture", "results", "standards", "--framework", "cis"] + args).exit_code == 0
            sdk.query_standards.assert_called_once_with(
                framework="cis", benchmark="-", status=None, search=None, cursor=None, limit=None)
        assert run(["host-posture", "results", "standards", "--unspecified", "--all", "--status", "fail"]).exit_code == 0
        sdk.query_all_standards.assert_called_with(
            framework=None, benchmark="-", status="fail", search=None, limit=None)
        sdk.query_standards.reset_mock()
        result = run(["host-posture", "results", "standards", "--unspecified", "--benchmark", "rhel-9"])
        assert result.exit_code != 0 and "--unspecified cannot be combined" in result.output
        sdk.query_standards.assert_not_called()

    def test_wave_two_and_three_fields_are_printed_untouched(self, sdk):
        standards = {
            "hosts_total": 0, "hosts_os_unknown": 3, "hosts_os_pending": 2, "hosts_os_undetermined": 1,
            "benchmarks": [{"benchmark": "rhel-9", "hosts_os_unknown": 3, "hosts_os_pending": 2,
                            "hosts_os_undetermined": 1}],
            "standards": [{"key": "cis//5.2.1", "matched_on": "rule", "matched_rule_id": "lc.a",
                           "matched_rule_title": "A"}],
        }
        sdk.query_standards.return_value = standards
        out = json.loads(run(["host-posture", "results", "standards", "--search", "lc.a"]).output)
        assert out == standards
        control = {"control": {"hosts": {"failing": 8, "error": 0, "error_any": 5}},
                   "hosts": [{"sid": "s", "os": "Windows", "os_state": "undetermined",
                              "os_reason": "ambiguous_build"}]}
        sdk.query_standard.return_value = control
        assert json.loads(run(["host-posture", "results", "standard", "cis//5.2.1"]).output) == control
        rule_hosts = {"hosts": [{"sid": "s", "os": "", "os_state": "undetermined", "os_reason": "no_distribution"}]}
        sdk.query_rule_hosts.return_value = rule_hosts
        assert json.loads(run(["host-posture", "results", "rule-hosts", "--rule-id", "lc.a"]).output) == rule_hosts

    def test_benchmarks_lists_the_catalog(self, sdk):
        sdk.list_benchmarks.return_value = {"frameworks": [], "benchmarks": []}
        assert run(["host-posture", "results", "benchmarks"]).exit_code == 0
        sdk.list_benchmarks.assert_called_once_with()

    def test_standards_all_follows_every_page(self, sdk):
        sdk.query_all_standards.return_value = {"standards": [], "next_cursor": ""}
        assert run(["host-posture", "results", "standards", "--all", "--framework", "cis", "--limit", "500"]).exit_code == 0
        sdk.query_all_standards.assert_called_with(
            framework="cis", benchmark=None, status=None, search=None, limit=500)
        sdk.query_standards.assert_not_called()

    def test_standard_drilldown(self, sdk):
        sdk.query_standard.return_value = {"hosts": []}
        assert run(["host-posture", "results", "standard", "cis//5.2.1"]).exit_code == 0
        sdk.query_standard.assert_called_with("cis//5.2.1", None, cursor=None, limit=None)
        assert run(["host-posture", "results", "standard", "stig/rhel-9/RHEL-09-255045",
                    "--host-status", "pass", "--cursor", "c", "--limit", "500"]).exit_code == 0
        sdk.query_standard.assert_called_with("stig/rhel-9/RHEL-09-255045", "pass", cursor="c", limit=500)

    def test_standards_filter_values_are_closed_sets(self, sdk):
        assert run(["host-posture", "results", "standards", "--framework", "cce"]).exit_code != 0
        assert run(["host-posture", "results", "standards", "--status", "unsupported"]).exit_code != 0
        assert run(["host-posture", "results", "standards", "--limit", "1001"]).exit_code != 0
        assert run(["host-posture", "results", "standard", "k", "--host-status", "not_assessed"]).exit_code != 0
        assert run(["host-posture", "results", "standard", "k", "--limit", "501"]).exit_code != 0
        assert run(["host-posture", "results", "standard"]).exit_code != 0

    def test_filter_values_are_closed_sets(self, sdk):
        assert run(["host-posture", "results", "hosts", "--severity", "bogus"]).exit_code != 0
        assert run(["host-posture", "results", "rule-hosts", "--rule-id", "x", "--status", "unsupported"]).exit_code != 0
        assert run(["host-posture", "results", "hosts", "--limit", "201"]).exit_code != 0


class TestHelp:
    def test_every_command_has_explain_text_at_its_full_path(self):
        for path in (
            "host-posture", "host-posture.rules", "host-posture.install-defaults", "host-posture.scan",
            "host-posture.sweep", "host-posture.status", "host-posture.results",
            "host-posture.results.summary", "host-posture.results.hosts", "host-posture.results.host",
            "host-posture.results.rules", "host-posture.results.rule-hosts", "host-posture.results.standards",
            "host-posture.results.standard", "host-posture.results.benchmarks",
        ):
            assert get_explain(path), path
        for cmd in ("list", "get", "set", "delete", "enable", "disable", "tag.set", "tag.add", "tag.rm"):
            assert get_explain(f"host-posture.rules.{cmd}"), cmd

    def test_standards_explain_texts_define_the_key_and_coverage(self):
        for path in ("host-posture.results.standards", "host-posture.results.standard"):
            text = get_explain(path)
            assert "<framework>/<benchmark>/<control>" in text
            assert "Coverage is partial" in text
        standards_text = get_explain("host-posture.results.standards")
        assert "hosts_os_unknown" in standards_text and "os_specific" in standards_text
        assert "complete    false" in standards_text
        assert "Ubuntu 22.04" in get_explain("host-posture.results.standard")
        assert "{control, hosts, next_cursor}" in get_explain("host-posture.results.standard")
        assert "cce" in get_explain("host-posture.results.standards").lower()
        for term in ("as_of", "complete_detail", "rules_total", "request the first page again"):
            assert term in standards_text, term

    def test_explain_texts_define_the_wave_one_terms(self):
        standards = get_explain("host-posture.results.standards")
        for term in ("hosts_in_scope", "short_name", "frameworks", "benchmark_short_name"):
            assert term in standards, term
        assert "ONLY when os_specific is true" in standards
        assert "pass, fail or error" in standards
        hosts = get_explain("host-posture.results.hosts")
        for term in ("identified", "pending", "undetermined", "--os-state", "--state", *SCAN_STATES):
            assert term in hosts, term
        rules = get_explain("host-posture.results.rules")
        for term in ("evaluated", "subject_not_found", "pass + fail + subject_not_found"):
            assert term in rules, term
        assert "hosts scanned" in get_explain("host-posture.results.summary")
        assert "os_state" in get_explain("host-posture.results.standard")
        assert "short_name" in get_explain("host-posture.results.benchmarks")

    def test_explain_texts_define_the_wave_two_and_three_terms(self):
        standards = get_explain("host-posture.results.standards")
        for term in ("hosts_os_pending", "hosts_os_undetermined", "hosts_total", "no hosts scanned yet",
                     "matched_on", "matched_rule_id", "matched_rule_title", "--unspecified", "--benchmark -"):
            assert term in standards, term
        assert "never promise one will" in standards
        hosts = get_explain("host-posture.results.hosts")
        for term in ("os_reason", "ambiguous_build", "unrecognized_build", "no_distribution", "no_version"):
            assert term in hosts, term
        standard = get_explain("host-posture.results.standard")
        for term in ("error_any", "ABSENT", "os_reason"):
            assert term in standard, term
        assert "os_reason" in get_explain("host-posture.results.rule-hosts")

    def test_permissions_are_documented_where_they_bite(self):
        assert "sensor.task" in get_explain("host-posture.rules.set")
        assert "sensor.task" in get_explain("host-posture.rules.enable")
        assert "sensor.task" in get_explain("host-posture.rules.disable")
        assert "host_posture.set" in get_explain("host-posture.rules.delete")

    def test_ai_help_for_set_documents_the_record(self):
        result = CliRunner().invoke(cli, ["host-posture", "rules", "set", "--ai-help"])
        assert result.exit_code == 0
        assert "exclude_sensor_tags" in result.output

    def test_hive_is_a_known_type(self):
        result = run(["hive", "list-types"])
        assert result.exit_code == 0 and "host_posture_rule" in result.output
