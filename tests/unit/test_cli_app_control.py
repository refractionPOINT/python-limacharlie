"""CLI tests for the app-control group (Application Control hives).

The group is a thin layer over the generic hive client: each subgroup must
target the right hive, send the record exactly as given, and leave validation
to the server.
"""

from __future__ import annotations

import json
from unittest.mock import patch, MagicMock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import get_explain


def _record(data):
    rec = MagicMock()
    rec.to_dict.return_value = {
        "data": data,
        "usr_mtd": {"enabled": True},
        "sys_mtd": {"etag": "e1"},
    }
    return rec


_GROUPS = [
    ("policy", "app_control_policy"),
    ("rule", "app_control_rule"),
]


@pytest.fixture
def hive():
    with patch("limacharlie.commands._hive_shortcut.Client"), \
         patch("limacharlie.commands._hive_shortcut.Organization"), \
         patch("limacharlie.commands._hive_shortcut.Hive") as hive_cls:
        mock_hive = MagicMock()
        hive_cls.return_value = mock_hive
        yield hive_cls, mock_hive


class TestAppControlGroups:
    @pytest.mark.parametrize("sub,hive_name", _GROUPS)
    def test_list_targets_the_right_hive(self, hive, sub, hive_name):
        hive_cls, mock_hive = hive
        mock_hive.list.return_value = {"one": _record({"x": 1})}

        result = CliRunner().invoke(cli, ["--output", "json", "app-control", sub, "list"])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == hive_name
        assert json.loads(result.output)["one"]["data"] == {"x": 1}

    @pytest.mark.parametrize("sub,hive_name", _GROUPS)
    def test_get_targets_the_right_hive(self, hive, sub, hive_name):
        hive_cls, mock_hive = hive
        mock_hive.get.return_value = _record({"x": 1})

        result = CliRunner().invoke(cli, ["--output", "json", "app-control", sub, "get", "--key", "k1"])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == hive_name
        mock_hive.get.assert_called_once_with("k1")

    @pytest.mark.parametrize("sub,hive_name", _GROUPS)
    def test_delete_requires_confirm(self, hive, sub, hive_name):
        hive_cls, mock_hive = hive

        result = CliRunner().invoke(cli, ["app-control", sub, "delete", "--key", "k1"])
        assert result.exit_code != 0
        mock_hive.delete.assert_not_called()

        mock_hive.delete.return_value = {}
        result = CliRunner().invoke(cli, ["app-control", sub, "delete", "--key", "k1", "--confirm"])
        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == hive_name
        mock_hive.delete.assert_called_once_with("k1")

    def test_policy_set_sends_the_record_unvalidated(self, hive, tmp_path):
        hive_cls, mock_hive = hive
        mock_hive.set.return_value = {}
        # An out-of-vocabulary mode must reach the server untouched: the
        # server is the only validator.
        body = tmp_path / "policy.yaml"
        body.write_text(
            "priority: 10\nplatforms: [windows]\ntags: [lab]\n"
            "mode: not-a-real-mode\nstance: allowlist\ntrust_os_vendor: true\n"
        )

        result = CliRunner().invoke(cli, [
            "app-control", "policy", "set", "--key", "p1",
            "--input-file", str(body), "--enabled",
        ])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "app_control_policy"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "p1"
        assert record.data == {
            "priority": 10, "platforms": ["windows"], "tags": ["lab"],
            "mode": "not-a-real-mode", "stance": "allowlist", "trust_os_vendor": True,
        }
        assert record.enabled is True

    def test_rule_set_uses_key_as_rule_id(self, hive, tmp_path):
        hive_cls, mock_hive = hive
        mock_hive.set.return_value = {}
        body = tmp_path / "rule.json"
        body.write_text(json.dumps({
            "action": "deny", "kind": "sha256", "value": "ab" * 32, "policies": ["p1"],
        }))

        result = CliRunner().invoke(cli, [
            "app-control", "rule", "set", "--key", "block-x", "--input-file", str(body),
        ])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "app_control_rule"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "block-x"
        assert record.data["policies"] == ["p1"]


class TestAppControlHelp:
    @pytest.mark.parametrize("sub", ["policy", "rule"])
    def test_every_subcommand_has_explain_text_at_its_full_path(self, sub):
        # --ai-help looks explain text up by the full dotted command path, so a
        # nested hive group must register under 'app-control.<sub>', not '<sub>'.
        for cmd in ("list", "get", "set", "delete", "enable", "disable", "tag.set", "tag.add", "tag.rm"):
            assert get_explain(f"app-control.{sub}.{cmd}"), f"app-control.{sub}.{cmd}"
        assert get_explain("app-control")
        assert get_explain(f"app-control.{sub}")

    @pytest.mark.parametrize("sub,needle", [("policy", "trust_os_vendor"), ("rule", "signer_root")])
    def test_ai_help_for_set_documents_the_record(self, sub, needle):
        result = CliRunner().invoke(cli, ["app-control", sub, "set", "--ai-help"])
        assert result.exit_code == 0, result.output
        assert needle in result.output

    def test_group_lists_both_subgroups(self):
        result = CliRunner().invoke(cli, ["app-control", "--help"])
        assert result.exit_code == 0, result.output
        assert "policy" in result.output
        assert "rule" in result.output

    @pytest.mark.parametrize("needle", ["linux", "on_enable", "notify_users", "show_tray_icon"])
    def test_policy_format_documents_every_field(self, needle):
        assert needle in get_explain("app-control.policy.set")

    def test_rule_format_documents_installer_rules(self):
        assert "installer" in get_explain("app-control.rule.set")

    def test_every_extension_command_has_explain_text(self):
        for path in ("status", "readiness", "signers", "observations", "observations.list",
                     "observations.get", "observations.hosts", "observations.summary",
                     "observations.set-status", "observations.allow"):
            assert get_explain(f"app-control.{path}"), path


# ---------------------------------------------------------------------------
# ext-app-control requests
# ---------------------------------------------------------------------------

def run(args):
    return CliRunner().invoke(cli, ["--output", "json"] + args)


@pytest.fixture
def ext():
    """``ext.calls`` lists (action, data, impersonated); ``ext.answers`` maps action -> answer."""
    with patch("limacharlie.commands.app_control.Client"), \
         patch("limacharlie.commands.app_control.Organization"), \
         patch("limacharlie.sdk.app_control.Extensions") as ext_cls:
        state = MagicMock()
        state.calls = []
        state.answers = {}

        def request(name, action, data=None, is_impersonated=False, unwrap=False):
            assert name == "ext-app-control" and unwrap is True
            state.calls.append((action, data, is_impersonated))
            answer = state.answers.get(action, {})
            return answer(data) if callable(answer) else answer

        ext_cls.return_value.request.side_effect = request
        yield state


class TestExtensionRequests:
    def test_status_runs_with_the_extension_key(self, ext):
        # get_status is declared not impersonated: the extension reads the
        # exfil config with its own key.
        ext.answers["get_status"] = {"event_collection": {"state": "ok", "ok": True}}
        result = run(["app-control", "status"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("get_status", {}, False)]
        assert json.loads(result.output)["event_collection"]["ok"] is True

    def test_list_maps_every_filter_and_sort(self, ext):
        result = run([
            "app-control", "observations", "list",
            "--status", "new", "--status", "pending", "--disposition", "would_block",
            "--platform", "linux", "--policy", "servers", "--signer", "Example Corp",
            "--signature-status", "2", "--not-vendor-trusted", "--not-denied-by-rule",
            "--first-seen-from", "1700000000000", "--last-seen-to", "1800000000000",
            "--search", "curl", "--sort-by", "hosts", "--asc", "--limit", "100", "--cursor", "c1",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("list_observations", {
            "filters": {
                "status": ["new", "pending"], "disposition": ["would_block"], "platform": ["linux"],
                "policy": "servers", "signer": "Example Corp", "signature_status": [2],
                "vendor_trusted": 0, "denied_by_rule": False,
                "first_seen_from": 1700000000000, "last_seen_to": 1800000000000, "search": "curl",
            },
            "sort_by": "hosts", "sort_asc": True, "cursor": "c1", "limit": 100,
        }, True)]

    def test_list_without_flags_sends_nothing(self, ext):
        result = run(["app-control", "observations", "list"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("list_observations", {}, True)]

    def test_reads_are_impersonated_with_their_fields(self, ext):
        for args in (
            ["observations", "get", "--app-id", "a1"],
            ["observations", "hosts", "--app-id", "a1", "--policy", "p", "--hostname-prefix", "web",
             "--limit", "10"],
            ["observations", "summary"],
            ["readiness", "--policy", "p"],
            ["readiness"],
            ["signers", "--prefix", "micro", "--cursor", "c2"],
        ):
            result = run(["app-control"] + args)
            assert result.exit_code == 0, result.output
        assert ext.calls == [
            ("get_observation", {"app_id": "a1"}, True),
            ("list_observation_hosts", {"app_id": "a1", "policy": "p", "hostname_prefix": "web", "limit": 10}, True),
            ("get_observation_summary", {}, True),
            ("get_readiness", {"policy": "p"}, True),
            ("get_readiness", {}, True),
            ("list_signers", {"prefix": "micro", "cursor": "c2"}, True),
        ]

    def test_set_status_by_ids(self, ext):
        ext.answers["set_observation_status"] = {"processed": 2, "done": True}
        result = run([
            "app-control", "observations", "set-status", "--to", "ignored",
            "--app-id", "a1", "--app-id", "a2", "--note", "known tool",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("set_observation_status", {
            "selection": {"app_ids": ["a1", "a2"]}, "status": "ignored", "note": "known tool",
        }, True)]
        assert json.loads(result.output) == {"processed": 2, "not_found": [], "done": True}

    def test_set_status_by_filter_continues_until_done(self, ext):
        pages = iter([
            {"processed": 2000, "done": False, "next_cursor": "k1"},
            {"processed": 5, "not_found": ["gone"], "done": True},
        ])
        ext.answers["set_observation_status"] = lambda data: next(pages)
        result = run([
            "app-control", "observations", "set-status", "--to", "pending",
            "--all-matching", "--status", "new", "--signer", "Example Corp", "--exclude-id", "a9",
        ])
        assert result.exit_code == 0, result.output
        selection = {"filter": {"status": ["new"], "signer": "Example Corp"}, "exclude_ids": ["a9"]}
        assert ext.calls == [
            ("set_observation_status", {"selection": selection, "status": "pending"}, True),
            ("set_observation_status", {"selection": selection, "status": "pending", "cursor": "k1"}, True),
        ]
        assert json.loads(result.output) == {"processed": 2005, "not_found": ["gone"], "done": True}

    def test_set_status_stops_on_a_repeated_cursor(self, ext):
        ext.answers["set_observation_status"] = {"processed": 1, "done": False, "next_cursor": "same"}
        result = run(["app-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code != 0
        assert "same continuation" in result.output
        assert len(ext.calls) == 2

    def test_set_status_stops_on_a_cursor_cycle(self, ext):
        answers = iter(["a", "b", "a", "b"])
        ext.answers["set_observation_status"] = lambda _data: {
            "processed": 1, "done": False, "next_cursor": next(answers),
        }
        result = run(["app-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code != 0
        assert "same continuation" in result.output
        assert len(ext.calls) == 3

    def test_all_matching_with_no_filter_selects_everything(self, ext):
        ext.answers["set_observation_status"] = {"processed": 0, "done": True}
        result = run(["app-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code == 0, result.output
        assert ext.calls[0][1]["selection"] == {"filter": {}}

    @pytest.mark.parametrize("args,needle", [
        ([], "--all-matching"),
        (["--app-id", "a1", "--all-matching"], "not both"),
        (["--app-id", "a1", "--status", "new"], "not both"),
    ])
    def test_selection_must_be_explicit(self, ext, args, needle):
        result = run(["app-control", "observations", "set-status", "--to", "ignored"] + args)
        assert result.exit_code != 0
        assert needle in result.output
        assert ext.calls == []

    def test_allowed_cannot_be_set_by_hand(self, ext):
        result = run(["app-control", "observations", "set-status", "--to", "allowed", "--app-id", "a1"])
        assert result.exit_code != 0
        assert ext.calls == []

    def test_allow_dry_run_sends_the_full_request(self, ext):
        ext.answers["allow_observations"] = {"dry_run": True, "plan_digest": "pd1"}
        result = run([
            "app-control", "observations", "allow", "--app-id", "a1", "--app-id", "a2",
            "--scope", "policies", "--scope-policy", "servers", "--scope-policy", "laptops",
            "--override", "a1=sha256", "--installer", "a2=signer", "--confirm-broad", "--dry-run",
        ])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("allow_observations", {
            "selection": {"app_ids": ["a1", "a2"]},
            "scope": {"mode": "policies", "policies": ["servers", "laptops"]},
            "dry_run": True, "confirm_broad": True,
            "overrides": {"a1": "sha256"}, "installers": {"a2": "signer"},
        }, True)]

    def test_allow_apply_needs_confirm(self, ext):
        result = run(["app-control", "observations", "allow", "--app-id", "a1", "--plan-digest", "pd1"])
        assert result.exit_code != 0
        assert "--dry-run" in result.output
        assert ext.calls == []

        # --confirm alone would write whatever matches now, unreviewed.
        result = run(["app-control", "observations", "allow", "--all-matching", "--status", "new",
                      "--confirm", "--confirm-broad"])
        assert result.exit_code != 0
        assert "--plan-digest" in result.output
        assert ext.calls == []

        result = run(["app-control", "observations", "allow", "--app-id", "a1", "--plan-digest", "pd1",
                      "--confirm"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("allow_observations", {"selection": {"app_ids": ["a1"]}, "plan_digest": "pd1"}, True)]

    def test_allow_scope_observed_and_filter_selection(self, ext):
        result = run(["app-control", "observations", "allow", "--all-matching", "--platform", "macos",
                      "--scope", "all", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert ext.calls[0][1] == {
            "selection": {"filter": {"platform": ["macos"]}}, "scope": {"mode": "all"}, "dry_run": True,
        }

    @pytest.mark.parametrize("args,needle", [
        (["--scope", "policies"], "--scope-policy"),
        (["--scope", "all", "--scope-policy", "p"], "--scope policies"),
        (["--override", "a1"], "APP_ID=KIND"),
        (["--override", "a1=bogus"], "APP_ID=KIND"),
        (["--installer", "a1=sha256"], "APP_ID=KIND"),
    ])
    def test_allow_refuses_bad_flags_before_sending(self, ext, args, needle):
        result = run(["app-control", "observations", "allow", "--app-id", "a1", "--dry-run"] + args)
        assert result.exit_code != 0
        assert needle in result.output
        assert ext.calls == []

    def test_scope_policy_alone_implies_policies_mode(self):
        from limacharlie.sdk.app_control import AppControl
        with patch("limacharlie.sdk.app_control.Extensions") as ext_cls:
            AppControl(MagicMock()).allow_observations({"app_ids": ["a1"]}, policies=["p1"], dry_run=True)
        data = ext_cls.return_value.request.call_args.kwargs["data"]
        assert data["scope"] == {"mode": "policies", "policies": ["p1"]}

    def test_set_status_refuses_a_missing_continuation(self, ext):
        ext.answers["set_observation_status"] = {"processed": 3, "done": False}
        result = run(["app-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code != 0
        assert "no continuation" in result.output
        assert len(ext.calls) == 1
