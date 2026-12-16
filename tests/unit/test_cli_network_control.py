"""CLI tests for the network-control group (the Network Control hives).

The group is a thin layer over the generic hive client: each subgroup must
target the right hive, send the record exactly as given (the server is the
only validator), and register its --ai-help text at the full command path.
"""

from __future__ import annotations

import json
from unittest.mock import patch, MagicMock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import get_explain

_GROUPS = [
    ("policy", "network_control_policy"),
    ("rule", "network_control_rule"),
]


@pytest.fixture
def hive():
    with patch("limacharlie.commands._hive_shortcut.Client"), \
         patch("limacharlie.commands._hive_shortcut.Organization"), \
         patch("limacharlie.commands._hive_shortcut.Hive") as hive_cls:
        mock_hive = MagicMock()
        hive_cls.return_value = mock_hive
        yield hive_cls, mock_hive


class TestNetworkControlGroups:
    @pytest.mark.parametrize("sub,hive_name", _GROUPS)
    def test_get_and_delete_target_the_right_hive(self, hive, sub, hive_name):
        hive_cls, mock_hive = hive
        rec = MagicMock()
        rec.to_dict.return_value = {"data": {"x": 1}, "usr_mtd": {"enabled": True}, "sys_mtd": {}}
        mock_hive.get.return_value = rec
        mock_hive.delete.return_value = {}

        result = CliRunner().invoke(cli, ["--output", "json", "network-control", sub, "get", "--key", "k1"])
        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == hive_name
        mock_hive.get.assert_called_once_with("k1")

        result = CliRunner().invoke(cli, ["network-control", sub, "delete", "--key", "k1"])
        assert result.exit_code != 0
        mock_hive.delete.assert_not_called()
        result = CliRunner().invoke(cli, ["network-control", sub, "delete", "--key", "k1", "--confirm"])
        assert result.exit_code == 0, result.output
        mock_hive.delete.assert_called_once_with("k1")

    def test_rule_set_sends_the_record_as_given(self, hive, tmp_path):
        hive_cls, mock_hive = hive
        mock_hive.set.return_value = {}
        rule = {
            "order": 100, "action": "allow", "direction": "outbound", "protocols": ["udp", "tcp"],
            "ports": ["53", "8000-8100", 443], "remote_domains": {"lookups": ["allowed-domains"]},
            "schedule": {"tz": "America/New_York",
                         "windows": [{"days": ["mon"], "start": "08:00", "end": "18:00"}]},
            "policies": ["servers"],
        }
        body = tmp_path / "rule.json"
        body.write_text(json.dumps(rule))

        result = CliRunner().invoke(cli, [
            "network-control", "rule", "set", "--key", "allow-dns", "--input-file", str(body), "--enabled",
        ])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "network_control_rule"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "allow-dns"
        assert record.data == rule
        assert record.enabled is True


class TestNetworkControlHelp:
    @pytest.mark.parametrize("sub", ["policy", "rule"])
    def test_every_subcommand_has_explain_text_at_its_full_path(self, sub):
        for cmd in ("list", "get", "set", "delete", "enable", "disable", "tag.set", "tag.add", "tag.rm"):
            assert get_explain(f"network-control.{sub}.{cmd}"), f"network-control.{sub}.{cmd}"
        assert get_explain(f"network-control.{sub}")

    @pytest.mark.parametrize("topic", ["network-control", "network-control.policy", "network-control.rule"])
    def test_help_states_what_enforcement_needs(self, topic):
        text = get_explain(topic)
        for needle in ("ext-app-control", "agent 5.6.0", "driver 5.6.0"):
            assert needle in text, needle
        assert "preview" not in text.lower()

    @pytest.mark.parametrize("sub,needles", [
        ("policy", ["default_inbound", "default_outbound", "max_age_sec", "linux"]),
        ("rule", ["order", "remote_nets", "remote_domains", "schedule", "first-match", "'default'"]),
    ])
    def test_ai_help_for_set_documents_the_record(self, sub, needles):
        result = CliRunner().invoke(cli, ["network-control", sub, "set", "--ai-help"])
        assert result.exit_code == 0, result.output
        for needle in needles:
            assert needle in result.output, needle
