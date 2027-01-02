"""CLI tests for the endpoint-control group.

The hive commands are a thin layer over the generic hive client: each subgroup
must target the right hive, send the record exactly as given, and leave
validation to the server. What they add is the impact of a policy change,
which has to be known before anything is written.
"""

from __future__ import annotations

import json
from unittest.mock import patch, MagicMock

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.discovery import get_explain
from limacharlie.errors import ApiError
from limacharlie.sdk.hive import HiveRecord


def _record(data):
    rec = MagicMock()
    rec.to_dict.return_value = {
        "data": data,
        "usr_mtd": {"enabled": True},
        "sys_mtd": {"etag": "e1"},
    }
    return rec


def _not_found():
    return ApiError("API error (400)", status_code=400, response_body={
        "data": {}, "error": "lc_error_code:RECORD_NOT_FOUND - record name 'p1'"})


_GROUPS = [
    ("policy", "endpoint_control_policy"),
    ("rule", "endpoint_control_rule"),
]


@pytest.fixture
def hive():
    with patch("limacharlie.commands._hive_shortcut.Client"), \
         patch("limacharlie.commands._hive_shortcut.Organization"), \
         patch("limacharlie.commands._hive_shortcut.Hive") as hive_cls:
        mock_hive = MagicMock()
        hive_cls.return_value = mock_hive
        yield hive_cls, mock_hive


class TestEndpointControlGroups:
    @pytest.mark.parametrize("sub,hive_name", _GROUPS)
    def test_list_targets_the_right_hive(self, hive, sub, hive_name):
        hive_cls, mock_hive = hive
        mock_hive.list.return_value = {"one": _record({"x": 1})}

        result = CliRunner().invoke(cli, ["--output", "json", "endpoint-control", sub, "list"])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == hive_name
        assert json.loads(result.output)["one"]["data"] == {"x": 1}

    @pytest.mark.parametrize("sub,hive_name", _GROUPS)
    def test_get_targets_the_right_hive(self, hive, sub, hive_name):
        hive_cls, mock_hive = hive
        mock_hive.get.return_value = _record({"x": 1})

        result = CliRunner().invoke(cli, ["--output", "json", "endpoint-control", sub, "get", "--key", "k1"])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == hive_name
        mock_hive.get.assert_called_once_with("k1")

    def test_rule_delete_requires_confirm(self, hive):
        hive_cls, mock_hive = hive

        result = CliRunner().invoke(cli, ["endpoint-control", "rule", "delete", "--key", "k1"])
        assert result.exit_code != 0
        mock_hive.delete.assert_not_called()

        mock_hive.delete.return_value = {}
        result = CliRunner().invoke(cli, ["endpoint-control", "rule", "delete", "--key", "k1", "--confirm"])
        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "endpoint_control_rule"
        mock_hive.delete.assert_called_once_with("k1")

    def test_policy_set_sends_the_record_unvalidated(self, hive, tmp_path):
        hive_cls, mock_hive = hive
        mock_hive.get.side_effect = _not_found()
        mock_hive.set.return_value = {}
        # An out-of-vocabulary mode must reach the server untouched: the
        # server is the only validator.
        body = tmp_path / "policy.yaml"
        body.write_text(
            "priority: 10\nplatforms: [windows]\ntags: [lab]\n"
            "programs: {mode: not-a-real-mode, default: block}\n"
        )

        result = CliRunner().invoke(cli, [
            "endpoint-control", "policy", "set", "--key", "p1",
            "--input-file", str(body), "--enabled",
        ])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "endpoint_control_policy"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "p1"
        assert record.data == {
            "priority": 10, "platforms": ["windows"], "tags": ["lab"],
            "programs": {"mode": "not-a-real-mode", "default": "block"},
        }
        assert record.enabled is True

    def test_rule_set_uses_key_as_rule_id(self, hive, tmp_path):
        hive_cls, mock_hive = hive
        mock_hive.set.return_value = {}
        body = tmp_path / "rule.json"
        body.write_text(json.dumps({
            "apps": [{"sha256": "ab" * 32}], "run": "block", "policies": ["p1"],
        }))

        result = CliRunner().invoke(cli, [
            "endpoint-control", "rule", "set", "--key", "block-x", "--input-file", str(body),
        ])

        assert result.exit_code == 0, result.output
        assert hive_cls.call_args[0][1] == "endpoint_control_rule"
        record = mock_hive.set.call_args[0][0]
        assert record.name == "block-x"
        assert record.data["policies"] == ["p1"]


class TestEndpointControlHelp:
    @pytest.mark.parametrize("sub", ["policy", "rule"])
    def test_every_subcommand_has_explain_text_at_its_full_path(self, sub):
        # --ai-help looks explain text up by the full dotted command path, so a
        # nested hive group must register under 'endpoint-control.<sub>', not '<sub>'.
        for cmd in ("list", "get", "set", "delete", "enable", "disable", "tag.set", "tag.add", "tag.rm"):
            assert get_explain(f"endpoint-control.{sub}.{cmd}"), f"endpoint-control.{sub}.{cmd}"
        assert get_explain("endpoint-control")
        assert get_explain(f"endpoint-control.{sub}")

    @pytest.mark.parametrize("sub,needle", [("policy", "trust_os_vendor"), ("rule", "signer_root")])
    def test_ai_help_for_set_documents_the_record(self, sub, needle):
        result = CliRunner().invoke(cli, ["endpoint-control", sub, "set", "--ai-help"])
        assert result.exit_code == 0, result.output
        assert needle in result.output

    def test_group_lists_both_subgroups(self):
        result = CliRunner().invoke(cli, ["endpoint-control", "--help"])
        assert result.exit_code == 0, result.output
        assert "policy" in result.output
        assert "rule" in result.output

    def test_every_extension_command_has_explain_text(self):
        for path in ("check", "status", "readiness", "signers", "observations", "observations.list",
                     "observations.get", "observations.hosts", "observations.summary",
                     "observations.set-status", "observations.allow"):
            assert get_explain(f"endpoint-control.{path}"), path


# ---------------------------------------------------------------------------
# ext-app-control requests
# ---------------------------------------------------------------------------

def run(args):
    return CliRunner().invoke(cli, ["--output", "json"] + args)


@pytest.fixture
def ext():
    """``ext.calls`` lists (action, data, impersonated); ``ext.answers`` maps action -> answer."""
    with patch("limacharlie.commands.endpoint_control.Client"), \
         patch("limacharlie.commands.endpoint_control.Organization"), \
         patch("limacharlie.sdk.endpoint_control.Extensions") as ext_cls:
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


def _impact(losing=0):
    """An impact answer where ``losing`` machines lose the programs area."""
    none = {"losing": 0, "changing_policy": 0, "gaining": 0}
    return {"total_sensors": 40, "programs": {"losing": losing, "changing_policy": 3, "gaining": 1}, "network": none}


_STORED = {
    "priority": 100, "platforms": ["windows", "linux"], "tags": ["a", "b"],
    "programs": {"mode": "enforcing", "default": "block"},
}


@pytest.fixture
def stored(hive):
    """The hive holds the enabled policy 'p1', with the data ``_STORED`` and the etag 'e1'."""
    _, mock_hive = hive

    def record(enabled=True, data=_STORED):
        return HiveRecord.from_raw("p1", {
            "data": data, "usr_mtd": {"enabled": enabled}, "sys_mtd": {"etag": "e1"}})

    mock_hive.record = record
    mock_hive.get.return_value = record()
    mock_hive.get_metadata.return_value = record(data=None)
    mock_hive.set.return_value = {}
    mock_hive.delete.return_value = {}
    return mock_hive


class TestPolicyImpact:
    """A policy never stops on machines without the command saying how many."""

    @staticmethod
    def _set(tmp_path, data, *flags):
        body = tmp_path / "policy.json"
        body.write_text(json.dumps(data))
        return run(["endpoint-control", "policy", "set", "--key", "p1", "--input-file", str(body), *flags])

    @staticmethod
    def _written(hive):
        return hive.set.called or hive.delete.called

    def test_delete_without_confirm_shows_the_machines_and_deletes_nothing(self, stored, ext):
        ext.answers["impact"] = _impact(losing=7)
        result = run(["endpoint-control", "policy", "delete", "--key", "p1"])
        assert result.exit_code != 0
        assert "7 lose protection" in result.output
        assert "Nothing was deleted" in result.output
        assert ext.calls == [("impact", {"policy": "p1", "change": "delete"}, True)]
        assert not self._written(stored)

    def test_delete_with_confirm_still_shows_the_machines(self, stored, ext):
        ext.answers["impact"] = _impact(losing=7)
        result = CliRunner(mix_stderr=False).invoke(
            cli, ["--quiet", "endpoint-control", "policy", "delete", "--key", "p1", "--confirm"])
        assert result.exit_code == 0, result.output
        assert "7 lose protection" in result.stderr
        stored.delete.assert_called_once_with("p1")

    def test_disable_needs_confirm_only_when_machines_lose_protection(self, stored, ext):
        command = ["endpoint-control", "policy", "disable", "--key", "p1"]
        ext.answers["impact"] = _impact(losing=1)
        result = run(command)
        assert result.exit_code != 0
        assert "--confirm" in result.output
        assert not self._written(stored)

        assert run(command + ["--confirm"]).exit_code == 0
        assert stored.set.call_args[0][0].enabled is False

        stored.set.reset_mock()
        stored.get_metadata.return_value = stored.record(data=None)
        ext.answers["impact"] = _impact(losing=0)
        assert run(command).exit_code == 0
        assert stored.set.called
        assert [call[1] for call in ext.calls] == [{"policy": "p1", "change": "disable"}] * 3

    def test_retargeting_sends_the_new_policy_and_replaces_what_was_counted(self, stored, ext, tmp_path):
        ext.answers["impact"] = _impact(losing=2)
        data = dict(_STORED, tags=["a", "b", "c"])
        result = self._set(tmp_path, data)
        assert result.exit_code != 0
        assert ext.calls == [("impact", {"policy": "p1", "change": "update", "data": data}, True)]
        assert not self._written(stored)

        result = self._set(tmp_path, data, "--confirm")
        assert result.exit_code == 0, result.output
        assert stored.set.call_args[0][0].etag == "e1"

    @pytest.mark.parametrize("change", [
        {"priority": 5},
        {"platforms": ["windows"]},
        {"platforms": []},
        {"exclude_tags": ["lab"]},
        {"network": {"mode": "audit", "inbound": "allow", "outbound": "allow"}},
        {"programs": None, "network": {"mode": "audit", "inbound": "allow", "outbound": "allow"}},
    ])
    def test_every_targeting_field_is_counted(self, stored, ext, tmp_path, change):
        ext.answers["impact"] = _impact(losing=1)
        assert self._set(tmp_path, dict(_STORED, **change)).exit_code != 0
        assert [call[0] for call in ext.calls] == ["impact"]
        assert not self._written(stored)

    @pytest.mark.parametrize("change", [
        {"programs": {"mode": "audit", "default": "allow"}},
        {"platforms": ["linux", "windows"], "tags": ["b", "a"]},
        {"exclude_tags": []},
    ])
    def test_an_edit_for_the_same_machines_asks_nothing(self, stored, ext, tmp_path, change):
        result = self._set(tmp_path, dict(_STORED, **change))
        assert result.exit_code == 0, result.output
        assert ext.calls == []
        assert stored.set.called

    def test_set_disabled_counts_as_disabling(self, stored, ext, tmp_path):
        ext.answers["impact"] = _impact(losing=1)
        assert self._set(tmp_path, _STORED, "--disabled").exit_code != 0
        assert ext.calls == [("impact", {"policy": "p1", "change": "disable"}, True)]
        assert not self._written(stored)

    def test_a_policy_that_is_off_or_new_has_no_machines_to_lose(self, stored, ext, tmp_path):
        stored.get.return_value = stored.record(enabled=False)
        assert self._set(tmp_path, dict(_STORED, tags=[])).exit_code == 0
        stored.get.side_effect = _not_found()
        assert self._set(tmp_path, _STORED).exit_code == 0
        assert ext.calls == []
        assert stored.set.call_count == 2

    @pytest.mark.parametrize("answer", [
        {},
        {"total_sensors": 40},
        {**_impact(), "network": {"losing": 0, "gaining": 0}},
        {**_impact(), "programs": {"losing": None, "changing_policy": 0, "gaining": 0}},
    ])
    def test_an_incomplete_answer_is_an_error_not_a_zero(self, stored, ext, answer):
        ext.answers["impact"] = answer
        for command in ("delete", "disable"):
            result = run(["endpoint-control", "policy", command, "--key", "p1", "--confirm"])
            assert result.exit_code != 0
            assert "not known how many machines" in result.output
        assert not self._written(stored)

    def test_a_failed_request_changes_nothing(self, stored, ext, tmp_path):
        def fail(_data):
            raise ApiError("the sensor list could not be read", status_code=500)

        ext.answers["impact"] = fail
        for result in (
            run(["endpoint-control", "policy", "delete", "--key", "p1", "--confirm"]),
            run(["endpoint-control", "policy", "disable", "--key", "p1", "--confirm"]),
            self._set(tmp_path, dict(_STORED, tags=[]), "--confirm"),
        ):
            assert result.exit_code != 0
            assert "could not be read" in str(result.exception)
        assert not self._written(stored)

    def test_a_policy_that_cannot_be_read_is_not_replaced(self, stored, ext, tmp_path):
        stored.get.side_effect = ApiError("boom", status_code=500)
        assert self._set(tmp_path, _STORED, "--confirm").exit_code != 0
        assert not self._written(stored)


class TestCheck:
    def test_a_program_on_a_sensor(self, ext):
        ext.answers["check"] = {"decision": "block", "rule": "no-tools"}
        result = run(["endpoint-control", "check", "--area", "programs", "--sid", "s1",
                      "--path", "/usr/bin/nc", "--sha256", "ab" * 32])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("check", {
            "area": "programs", "sid": "s1", "app": {"path": "/usr/bin/nc", "sha256": "ab" * 32},
        }, True)]
        assert json.loads(result.output)["rule"] == "no-tools"

    def test_a_connection_on_a_described_machine(self, ext):
        result = run(["endpoint-control", "check", "--area", "network", "--platform", "windows",
                      "--tag", "a", "--tag", "b", "--signer", "Example Corp", "--remote", "203.0.113.10",
                      "--domain", "example.com", "--port", "443", "--protocol", "tcp",
                      "--direction", "outbound", "--user", "svc"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("check", {
            "area": "network", "platform": "windows", "tags": ["a", "b"], "app": {"signer": "Example Corp"},
            "connection": {"remote": "203.0.113.10", "domain": "example.com", "port": 443, "protocol": "tcp",
                           "direction": "outbound", "user": "svc"},
        }, True)]

    @pytest.mark.parametrize("args,needle", [
        (["--area", "programs", "--path", "/x"], "--sid"),
        (["--area", "programs", "--path", "/x", "--sid", "s1", "--platform", "linux"], "--sid"),
        (["--area", "programs", "--path", "/x", "--sid", "s1", "--tag", "a"], "--tag"),
        (["--area", "programs", "--sid", "s1"], "which program"),
        (["--area", "programs", "--path", "/x", "--sid", "s1", "--port", "443"], "--area network"),
    ])
    def test_refuses_a_question_that_makes_no_sense(self, ext, args, needle):
        result = run(["endpoint-control", "check"] + args)
        assert result.exit_code != 0
        assert needle in result.output
        assert ext.calls == []


class TestExtensionRequests:
    def test_status_runs_with_the_extension_key(self, ext):
        # get_status is declared not impersonated: the extension reads the
        # exfil config with its own key.
        ext.answers["get_status"] = {"event_collection": {"state": "ok", "ok": True}}
        result = run(["endpoint-control", "status"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("get_status", {}, False)]
        assert json.loads(result.output)["event_collection"]["ok"] is True

    def test_list_maps_every_filter_and_sort(self, ext):
        result = run([
            "endpoint-control", "observations", "list",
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
        result = run(["endpoint-control", "observations", "list"])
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
            result = run(["endpoint-control"] + args)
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
            "endpoint-control", "observations", "set-status", "--to", "ignored",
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
            "endpoint-control", "observations", "set-status", "--to", "pending",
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
        result = run(["endpoint-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code != 0
        assert "same continuation" in result.output
        assert len(ext.calls) == 2

    def test_set_status_stops_on_a_cursor_cycle(self, ext):
        answers = iter(["a", "b", "a", "b"])
        ext.answers["set_observation_status"] = lambda _data: {
            "processed": 1, "done": False, "next_cursor": next(answers),
        }
        result = run(["endpoint-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code != 0
        assert "same continuation" in result.output
        assert len(ext.calls) == 3

    def test_all_matching_with_no_filter_selects_everything(self, ext):
        ext.answers["set_observation_status"] = {"processed": 0, "done": True}
        result = run(["endpoint-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code == 0, result.output
        assert ext.calls[0][1]["selection"] == {"filter": {}}

    @pytest.mark.parametrize("args,needle", [
        ([], "--all-matching"),
        (["--app-id", "a1", "--all-matching"], "not both"),
        (["--app-id", "a1", "--status", "new"], "not both"),
    ])
    def test_selection_must_be_explicit(self, ext, args, needle):
        result = run(["endpoint-control", "observations", "set-status", "--to", "ignored"] + args)
        assert result.exit_code != 0
        assert needle in result.output
        assert ext.calls == []

    def test_allowed_cannot_be_set_by_hand(self, ext):
        result = run(["endpoint-control", "observations", "set-status", "--to", "allowed", "--app-id", "a1"])
        assert result.exit_code != 0
        assert ext.calls == []

    def test_allow_dry_run_sends_the_full_request(self, ext):
        ext.answers["allow_observations"] = {"dry_run": True, "plan_digest": "pd1"}
        result = run([
            "endpoint-control", "observations", "allow", "--app-id", "a1", "--app-id", "a2",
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
        result = run(["endpoint-control", "observations", "allow", "--app-id", "a1", "--plan-digest", "pd1"])
        assert result.exit_code != 0
        assert "--dry-run" in result.output
        assert ext.calls == []

        # --confirm alone would write whatever matches now, unreviewed.
        result = run(["endpoint-control", "observations", "allow", "--all-matching", "--status", "new",
                      "--confirm", "--confirm-broad"])
        assert result.exit_code != 0
        assert "--plan-digest" in result.output
        assert ext.calls == []

        result = run(["endpoint-control", "observations", "allow", "--app-id", "a1", "--plan-digest", "pd1",
                      "--confirm"])
        assert result.exit_code == 0, result.output
        assert ext.calls == [("allow_observations", {"selection": {"app_ids": ["a1"]}, "plan_digest": "pd1"}, True)]

    def test_allow_scope_observed_and_filter_selection(self, ext):
        result = run(["endpoint-control", "observations", "allow", "--all-matching", "--platform", "macos",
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
        result = run(["endpoint-control", "observations", "allow", "--app-id", "a1", "--dry-run"] + args)
        assert result.exit_code != 0
        assert needle in result.output
        assert ext.calls == []

    def test_scope_policy_alone_implies_policies_mode(self):
        from limacharlie.sdk.endpoint_control import EndpointControl
        with patch("limacharlie.sdk.endpoint_control.Extensions") as ext_cls:
            EndpointControl(MagicMock()).allow_observations({"app_ids": ["a1"]}, policies=["p1"], dry_run=True)
        data = ext_cls.return_value.request.call_args.kwargs["data"]
        assert data["scope"] == {"mode": "policies", "policies": ["p1"]}

    def test_set_status_refuses_a_missing_continuation(self, ext):
        ext.answers["set_observation_status"] = {"processed": 3, "done": False}
        result = run(["endpoint-control", "observations", "set-status", "--to", "new", "--all-matching"])
        assert result.exit_code != 0
        assert "no continuation" in result.output
        assert len(ext.calls) == 1
