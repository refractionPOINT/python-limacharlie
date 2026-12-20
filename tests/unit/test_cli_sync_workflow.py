"""Workflow hives are synced only when named, and v3 records survive pull and push without restoring grants."""

import copy
import hashlib
from unittest.mock import Mock

import pytest
import yaml
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.sdk.organization import Organization
from limacharlie.workflow import profile_sha256
from limacharlie.commands.sync import _HIVE_FLAG_MAP, _resolve_sync_flags
from limacharlie.sdk.configs import Configs, SyncError, SyncFailedError, _dump_push_config
from tests.unit.test_cli_sync_acl import sync_transport, decode_request  # noqa: F401

# Text a YAML round trip could alter: CRLF, tabs, leading and trailing spaces,
# a final newline, a lone CR, non-ASCII, an escaped NUL, a long line that the
# dumper folds, a '#' and a ': ' that look like YAML, and a numeric-looking line.
SOURCES = [
    "sample\n",
    "\r\n\t  lead and trail  \r\n",
    "  hé😀 \\u0000 # not: a comment\n\n",
    "word " * 60 + "\r",
    "0308\n",
]


def _hives(source):
    sha = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return {
        "workflow": {
            "inventory": {
                "data": {
                    "version": 3,
                    "package_sha256": sha,
                    "profiles": {"default": {"config": {"note": source}}},
                },
                "usr_mtd": {"enabled": True},
            }
        },
        "workflow_policy": {
            "inventory": {
                "data": {
                    "version": 3,
                    "package_sha256": sha,
                    "profile": "default",
                    "profile_sha256": profile_sha256({"config": {"note": source}}),
                    "allow_manual": True,
                    "http_hosts": ["inventory.example.org"],
                    "identity": "hive://secret/inventory-key",
                },
                "usr_mtd": {"enabled": True},
            }
        },
    }


class TestSelection:
    def test_all_does_not_include_the_workflow_hives(self):
        flags = _resolve_sync_flags(True, False, False, False, False, False, False, False, False, False)
        assert "workflow" not in flags["sync_hives"]
        assert "workflow_policy" not in flags["sync_hives"]
        assert set(flags["sync_hives"]) == set(_HIVE_FLAG_MAP.values())

    def test_explicit_flags_select_them(self):
        flags = _resolve_sync_flags(
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            hive_workflow=True,
            hive_workflow_policy=True,
        )
        assert flags["sync_hives"] == {"workflow": True, "workflow_policy": True}

    def test_they_are_not_in_the_all_hives_set(self):
        assert not Configs.EXPLICIT_HIVES & Configs.ALL_HIVES
        assert not Configs.EXPLICIT_HIVES & set(_HIVE_FLAG_MAP.values())

    @pytest.mark.parametrize("flag", ["--all", "--all-available"])
    def test_pull_all_never_asks_for_them(self, tmp_path, sync_transport, flag):  # noqa: F811
        def transport(*args, **kwargs):
            action, payload = decode_request(*args, params=kwargs["params"])
            selected = payload["options"]["sync_hives"]
            assert "workflow" not in selected and "workflow_policy" not in selected
            return {"data": {"org": {"version": 3}}}

        sync_transport.side_effect = transport
        result = CliRunner().invoke(cli, ["sync", "pull", "--config-file", str(tmp_path / "o.yaml"), flag])
        assert result.exit_code == 0, result.output
        assert sync_transport.call_count == 1

    def test_push_all_never_sends_them(self, tmp_path, sync_transport):  # noqa: F811
        cfg = tmp_path / "o.yaml"
        cfg.write_text(yaml.safe_dump({"version": 3, "hives": _hives(SOURCES[0])}))

        def transport(*args, **kwargs):
            action, payload = decode_request(*args, params=kwargs["params"])
            assert "workflow" not in payload["options"]["sync_hives"]
            assert "workflow_policy" not in payload["options"]["sync_hives"]
            return {"data": {"ops": []}}

        sync_transport.side_effect = transport
        result = CliRunner().invoke(cli, ["sync", "push", "--config-file", str(cfg), "--all"])
        assert result.exit_code == 0, result.output

    def test_help_lists_the_flags(self):
        out = CliRunner().invoke(cli, ["sync", "pull", "--help"]).output
        assert "--hive-workflow" in out and "--hive-workflow-policy" in out


@pytest.fixture
def direct_sync(monkeypatch):
    org = Organization(Client(oid="test-oid", jwt="sync-test-jwt"))
    monkeypatch.setattr("limacharlie.commands.sync._get_org", lambda _ctx: org)
    send = Mock()
    monkeypatch.setattr(org.client, "request", send)
    return org, send


@pytest.mark.parametrize("source", SOURCES)
def test_pull_push_keeps_the_source_bytes(tmp_path, direct_sync, source):
    expected = {"version": 3, "hives": _hives(source)}
    seen = []

    def transport(*args, **kwargs):
        action, payload = decode_request(*args, **kwargs)
        assert payload["options"]["sync_hives"] == {"workflow": True, "workflow_policy": True}
        seen.append(action)
        if action == "fetch":
            return {"data": {"org": copy.deepcopy(expected)}}
        pushed = yaml.safe_load(payload["config"])
        assert pushed == expected
        assert pushed["hives"]["workflow"]["inventory"]["data"]["profiles"]["default"]["config"][
            "note"
        ].encode("utf-8") == source.encode("utf-8")
        return {"data": {"ops": []}}

    direct_sync[1].side_effect = transport
    destination = tmp_path / "workflows.yaml"
    for action in ("pull", "push"):
        result = CliRunner().invoke(
            cli,
            ["sync", action, "--config-file", str(destination), "--hive-workflow", "--hive-workflow-policy"],
        )
        assert result.exit_code == 0, result.output
    assert seen == ["fetch", "push"]
    stored = yaml.safe_load(destination.read_text())
    assert stored["hives"]["workflow"]["inventory"]["data"]["profiles"]["default"]["config"]["note"].encode(
        "utf-8"
    ) == source.encode("utf-8")


@pytest.mark.parametrize("source", SOURCES)
def test_push_document_is_double_quoted(source):
    """Every string in the push document is a double-quoted scalar, which YAML 1.1 and 1.2 read alike."""
    doc = _dump_push_config({"version": 3, "hives": _hives(source)})
    assert (
        yaml.safe_load(doc)["hives"]["workflow"]["inventory"]["data"]["profiles"]["default"]["config"]["note"]
        == source
    )
    plain = {e.value for e in yaml.parse(doc) if isinstance(e, yaml.ScalarEvent) and e.style is None}
    assert plain <= {"2", "3", "true"}  # only the version number and the booleans are unquoted


@pytest.mark.parametrize("hive", ["workflow", "workflow_policy"])
@pytest.mark.parametrize("curl", [False, True])
def test_sync_debug_redacts_both_directions(hive, curl):
    from unittest.mock import patch

    lines = []
    client = Client(
        oid="org", jwt="private-token", print_debug_fn=lines.append, debug_full_response=True, debug_curl=curl
    )
    configs = Configs(Organization(client))
    with patch("limacharlie.client.build_opener") as opener:
        send = opener.return_value.open
        send.return_value.read.return_value = b'{"data":{"org":{"source":"private-result"}}}'
        send.return_value.getheaders.return_value = []
        assert configs.fetch(sync_hives={hive: True})["source"] == "private-result"
        configs.push({"version": 3, "hives": _hives("private-input")}, sync_hives={hive: True})
        assert send.call_count == 2
    log = "\n".join(lines)
    assert "private-" not in log
    assert "gzdata=" not in log


def test_source_only_push_strips_even_stale_policy_and_is_sent_once(direct_sync):
    config = {"version": 3, "hives": _hives("sample")}
    config["hives"]["workflow_policy"]["inventory"]["data"] = {"sha256": "obsolete", "allow_manual": True}
    org, send = direct_sync
    send.return_value = {"data": {"ops": []}}
    Configs(org).push(config, sync_hives={"workflow": True})
    assert send.call_count == 1
    _, payload = decode_request(*send.call_args.args, **send.call_args.kwargs)
    assert set(yaml.safe_load(payload["config"])["hives"]) == {"workflow"}
    assert "workflow_policy" in config["hives"]


@pytest.mark.parametrize("extra", [{"is_force": True}, {"ignore_inaccessible": True}, {}])
def test_ordinary_push_options_and_server_validation(direct_sync, extra):
    org, send = direct_sync
    send.return_value = {"data": {"ops": []}}
    # Server-side validation applies to all hives, including unknown future versions.
    config = {"version": 3, "hives": {"workflow": {"demo": {"data": {"version": 99}}}}}
    Configs(org).push(config, sync_hives={"workflow": True}, **extra)
    _, request = decode_request(*send.call_args.args, **send.call_args.kwargs)
    assert yaml.safe_load(request["config"]) == config
    assert all(request["options"][k] == v for k, v in extra.items())
    assert set(request["options"]["sync_hives"]) == {"workflow"}


def test_duplicate_workflow_yaml_refused(tmp_path, sync_transport):  # noqa: F811
    path = tmp_path / "push.yaml"
    path.write_text("version: 3\nhives:\n  workflow: {}\n  workflow: {}\n")
    result = CliRunner().invoke(cli, ["sync", "push", "--config-file", str(path), "--hive-workflow"])
    assert result.exit_code != 0
    sync_transport.assert_not_called()


@pytest.mark.parametrize("response", [{}, {"error": "server reason", "data": {}}, {"data": {}, "retry": True},
                                      {"error": "server reason"}])
@pytest.mark.parametrize("action", ["fetch", "push"])
def test_application_error_never_looks_like_empty_sync(direct_sync, response, action):
    from limacharlie.errors import ValidationError

    org, send = direct_sync
    service = Configs(org)
    send.return_value = response
    with pytest.raises(ValidationError) as error:
        if action == "fetch":
            service.fetch(sync_hives={"workflow": True})
        else:
            service.push({"version": 3, "hives": _hives("sample")}, sync_hives={"workflow": True})
    if "error" in response:
        # The server's reason is what the caller needs to fix the push.
        assert isinstance(error.value, SyncFailedError)
        assert error.value.reason == "server reason"
        assert "Sync failed: server reason" in str(error.value)
        assert error.value.errors == []
    else:
        assert "Sync did not return a successful response" in str(error.value)
    assert send.call_count == 1


# What the Infrastructure extension answers when a push stops at a record the
# API refused: a success whose data carries the error text of the failed
# write, that record with the codes the API gave (the Go SDK's
# SyncRefusedRecord) and the records it held back. An older extension sent
# the reason as the envelope's error instead.
REFUSED_REASON = ('sync_hives "workflow_policy": workflow_policy/demo: 400 Bad Request: '
                  '{"error":"profile is not in the package","error_code":"INVALID_RECORD",'
                  '"reason_code":"policy_enum","field":"data.profile"}')
REFUSED_DATA = {
    "ops": [{"type": "hives", "name": "workflow/demo", "is_added": True, "is_removed": False}],
    "errors": [{
        "error_code": "INVALID_RECORD", "reason_code": "policy_enum", "field": "data.profile",
        "hive": "workflow_policy", "key": "demo", "operation": "add", "code": "policy_enum",
        "error": "profile is not in the package",
    }],
    "skipped": [{"hive": "workflow_policy", "key": "other", "operation": "update",
                 "depends_on": ["workflow_policy/demo"]}],
}
REFUSED_PUSHES = {
    "data_error": {"data": dict(REFUSED_DATA, error=REFUSED_REASON)},
    "envelope_error": {"error": REFUSED_REASON, "data": REFUSED_DATA},
}


@pytest.mark.parametrize("shape", sorted(REFUSED_PUSHES))
def test_refused_push_keeps_reason_and_record(direct_sync, tmp_path, shape):
    org, send = direct_sync
    send.return_value = copy.deepcopy(REFUSED_PUSHES[shape])
    config = {"version": 3, "hives": _hives("sample")}
    with pytest.raises(SyncFailedError) as refused:
        Configs(org).push(config, sync_hives={"workflow": True, "workflow_policy": True})
    assert refused.value.reason == REFUSED_REASON
    [record] = refused.value.errors
    assert isinstance(record, SyncError)
    assert record.details == {
        "hive": "workflow_policy", "key": "demo", "operation": "add", "code": "policy_enum",
        "error_code": "INVALID_RECORD", "reason_code": "policy_enum", "field": "data.profile",
        "error": "profile is not in the package",
    }
    assert (record.error_code, record.reason_code, record.field) == ("INVALID_RECORD", "policy_enum", "data.profile")
    assert record.message == "profile is not in the package"
    assert str(record) == ("hive=workflow_policy key=demo operation=add code=policy_enum "
                           "error_code=INVALID_RECORD reason_code=policy_enum field=data.profile"
                           " : profile is not in the package")
    assert refused.value.skipped == [{"hive": "workflow_policy", "key": "other", "operation": "update",
                                      "depends_on": ["workflow_policy/demo"]}]

    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    result = CliRunner().invoke(cli, [
        "sync", "push", "--config-file", str(path), "--hive-workflow", "--hive-workflow-policy",
    ])
    # The CLI's entry point prints the error and exits with its exit code.
    assert isinstance(result.exception, SyncFailedError) and result.exception.exit_code == 4
    shown = str(result.exception)
    assert "profile is not in the package" in shown
    assert "key=demo" in shown and "reason_code=policy_enum" in shown and "field=data.profile" in shown
    assert "Skipped: workflow_policy/other (update) held back by workflow_policy/demo" in shown


@pytest.mark.parametrize("data", [
    {"errors": [{"hive": "workflow", "key": "demo", "operation": "add", "error": "not allowed"}]},
    {"errors": ["workflow/demo: not allowed"]},
    {"skipped": [{"hive": "workflow", "key": "demo", "operation": "add", "depends_on": ["workflow/base"]}]},
])
def test_push_with_unapplied_records_is_a_failure(direct_sync, data):
    # Records a push did not apply fail it even when the server gave no reason.
    org, send = direct_sync
    send.return_value = {"data": dict(data, ops=[])}
    with pytest.raises(SyncFailedError) as failed:
        Configs(org).push({"version": 3, "hives": _hives("sample")}, sync_hives={"workflow": True})
    assert failed.value.reason == "1 record(s) were not applied"
    assert len(failed.value.errors) + len(failed.value.skipped) == 1


def test_record_without_codes_keeps_hive_key_and_message():
    from limacharlie.sdk.configs import _record_errors

    [record] = _record_errors([{"hive": "workflow", "key": "demo", "operation": "remove",
                                "error": "record is locked"}])
    assert isinstance(record, SyncError)
    assert str(record) == "hive=workflow key=demo operation=remove : record is locked"
    assert record.details == {"hive": "workflow", "key": "demo", "operation": "remove",
                              "error": "record is locked"}
    assert record.error_code is None
    assert _record_errors([{"error": "plain"}, "text", 3]) == ["plain", "text", "3"]


def test_successful_push_envelope(direct_sync):
    org, send = direct_sync
    send.return_value = {"data": {"ops": [
        {"type": "hives", "name": "workflow/demo", "is_added": True, "is_removed": False},
        {"type": "hives", "name": "workflow_policy/demo", "is_added": False, "is_removed": False},
    ]}}
    results, errors = Configs(org).push({"version": 3, "hives": _hives("sample")},
                                        sync_hives={"workflow": True, "workflow_policy": True})
    assert results == [("+", "hives", "workflow/demo"), ("=", "hives", "workflow_policy/demo")]
    assert errors == []


@pytest.mark.parametrize("hive", ["workflow_policy", "acl"])
def test_sync_reports_typed_op_failures(direct_sync, tmp_path, hive):
    org, send = direct_sync
    error = {"type": f"hive.{hive}", "name": "one", "error_code": "unprocessable",
             "reason_code": "REFERENCE_INVALID", "field": "connections/main"}
    send.return_value = {"data": {"ops": [dict(error, error="server text")]}}
    config = {"version": 3, "hives": {hive: {"one": {"data": {}}}}}
    _, errors = Configs(org).push(config, sync_hives={hive: True})
    assert errors[0].details == dict(error, error="server text")
    assert errors[0].reason_code == "REFERENCE_INVALID"
    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    result = CliRunner().invoke(cli, [
        "sync", "push", "--config-file", str(path), "--hive-" + hive.replace("_", "-")
    ])
    assert result.exit_code == 1
    assert all(v in result.output for v in error.values())
    assert "server text" in result.output


@pytest.mark.parametrize("hive", ["workflow_policy", "acl"])
def test_sync_reports_typed_record_failures(direct_sync, tmp_path, hive):
    org, send = direct_sync
    error = {"hive": hive, "key": "one", "operation": "add", "error_code": "unprocessable",
             "reason_code": "REFERENCE_INVALID", "field": "connections/main"}
    send.return_value = {"data": {"ops": [], "errors": [dict(error, error="server text")]}}
    config = {"version": 3, "hives": {hive: {"one": {"data": {}}}}}
    with pytest.raises(SyncFailedError) as failed:
        Configs(org).push(config, sync_hives={hive: True})
    assert failed.value.errors[0].details == dict(error, error="server text")
    assert failed.value.errors[0].reason_code == "REFERENCE_INVALID"
    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    result = CliRunner().invoke(cli, [
        "sync", "push", "--config-file", str(path), "--hive-" + hive.replace("_", "-")
    ])
    assert isinstance(result.exception, SyncFailedError) and result.exception.exit_code == 4
    assert all(v in str(result.exception) for v in error.values())
    assert "server text" in str(result.exception)
