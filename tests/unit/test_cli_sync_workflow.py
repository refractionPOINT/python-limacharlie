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


def test_pull_push_keeps_policy_fields_of_a_later_service(tmp_path, direct_sync):
    """new_field stands for any field that this version does not know."""
    hives = {"workflow_policy": _hives(SOURCES[0])["workflow_policy"]}
    hives["workflow_policy"]["inventory"]["data"].update(
        {
            "approvers": ["ana@provider.example"],
            "max_start_delay_seconds": 0,
            "monitor": {
                "approvals": True,
                "approval_reminders_seconds": [600, 3600],
                "approval_escalation": {"after_seconds": 7200, "approvers": ["lead@provider.example"]},
                "questions": ["reply"],
                "new_field": {"on": False, "list": [2, 1], "none": None},
            },
            "limits": {"ai_tokens": 1000, "new_field": 0},
            "new_field": {"on": False, "text": "", "list": [], "nested": {"ratio": 0.5}},
        }
    )
    expected = {"version": 3, "hives": hives}
    seen = []

    def transport(*args, **kwargs):
        action, payload = decode_request(*args, **kwargs)
        seen.append(action)
        if action == "fetch":
            return {"data": {"org": copy.deepcopy(expected)}}
        assert yaml.safe_load(payload["config"]) == expected
        return {"data": {"ops": []}}

    direct_sync[1].side_effect = transport
    for action in ("pull", "push"):
        result = CliRunner().invoke(
            cli, ["sync", action, "--config-file", str(tmp_path / "o.yaml"), "--hive-workflow-policy"]
        )
        assert result.exit_code == 0, result.output
    assert seen == ["fetch", "push"]
    assert yaml.safe_load((tmp_path / "o.yaml").read_text()) == expected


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
    for text, why in (
        ("version: 3\nhives:\n  workflow: {}\n  workflow: {}\n", ":4:3: duplicate key 'workflow'"),
        ("version: 3\nhives: [private-value\nx: y\n", ":3:2: not valid YAML"),
    ):
        path.write_text(text)
        result = CliRunner().invoke(cli, ["sync", "push", "--config-file", str(path), "--hive-workflow"])
        assert result.exit_code != 0
        assert f"{path}{why}" in str(result.exception) and "private-value" not in str(result.exception)
    path.write_bytes(b"version: \xff")
    result = CliRunner().invoke(cli, ["sync", "push", "--config-file", str(path), "--hive-workflow"])
    assert result.exit_code != 0 and "is not UTF-8 text" in str(result.exception)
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


# What the gateway answers when the Infrastructure extension refused a push:
# the extension's error text, which names each refused record, behind the
# extension manager's code.
REFUSED_TEXT = (
    "push refused 22 record(s) and held back 1 that depend on them:\n"
    "workflow_policy/demo add: policy_enum (data.profile): profile is not in the package\n"
    "acl/finance team update: INVALID: members: must be a list\n"
    "… and 20 more"
)
REFUSED_BODY = {"error": "lc_error_code:EXTENSION_ERROR - " + REFUSED_TEXT}


@pytest.fixture
def gateway(monkeypatch):
    """An organization whose client sends every request to a fake gateway answer."""
    org = Organization(Client(oid="test-oid", jwt="sync-test-jwt"))
    monkeypatch.setattr("limacharlie.commands.sync._get_org", lambda _ctx: org)
    answer = Mock()
    monkeypatch.setattr(org.client, "_rest_call", lambda *a, **k: answer())
    return org, answer


@pytest.mark.parametrize("before, code", [("", "EXTENSION_ERROR"), ("lc_error_code:EXTENSION_REQUEST_ERROR - ", "EXTENSION_REQUEST_ERROR")])
def test_refused_push_from_the_gateway(gateway, tmp_path, before, code):
    from limacharlie.errors import ApiError

    org, answer = gateway
    body = {"error": before + REFUSED_BODY["error"]}
    answer.return_value = (400, copy.deepcopy(body))
    config = {"version": 3, "hives": _hives("sample")}
    with pytest.raises(SyncFailedError) as refused:
        Configs(org).push(config, sync_hives={"workflow": True, "workflow_policy": True})
    err = refused.value
    # Still the ApiError a refused push always raised, with its exit code.
    assert isinstance(err, ApiError) and err.status_code == 400 and err.exit_code == 1
    assert err.response_body == body and err.error_code == code
    assert answer.call_count == 1
    assert err.reason == REFUSED_TEXT
    first, second, more = err.errors
    assert isinstance(first, SyncError) and isinstance(second, SyncError)
    # A line that names no record is kept as plain text.
    assert more == "… and 20 more" and not isinstance(more, SyncError)
    assert first.details == {"hive": "workflow_policy", "key": "demo", "operation": "add",
                             "code": "policy_enum", "field": "data.profile",
                             "error": "profile is not in the package"}
    assert second.details == {"hive": "acl", "key": "finance team", "operation": "update",
                              "code": "INVALID", "error": "members: must be a list"}
    assert str(err).startswith("Sync failed: " + REFUSED_TEXT + "\n")
    assert (err.skipped, err.ops) == ([], [])

    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    result = CliRunner().invoke(cli, [
        "sync", "push", "--config-file", str(path), "--hive-workflow", "--hive-workflow-policy",
    ])
    # The CLI's entry point prints the error and exits with its exit code.
    assert isinstance(result.exception, SyncFailedError) and result.exception.exit_code == 1
    assert REFUSED_TEXT in str(result.exception)


@pytest.mark.parametrize("text,errors", [
    ("push refused 1 record(s):\nnot a record line", ["not a record line"]),
    ("push refused 1 record(s):", []),
])
def test_refused_push_text_that_does_not_parse(gateway, text, errors):
    org, answer = gateway
    answer.return_value = (400, {"error": "lc_error_code:EXTENSION_ERROR - " + text})
    with pytest.raises(SyncFailedError) as refused:
        Configs(org).push({"version": 3, "hives": _hives("sample")}, sync_hives={"workflow": True})
    assert refused.value.reason == text and refused.value.errors == errors
    assert not any(isinstance(e, SyncError) for e in refused.value.errors)
    assert text in str(refused.value)


def test_refused_push_fields_and_messages_keep_their_text(gateway):
    # A field may hold parentheses, and only "\n" separates records: a message
    # with a Unicode line separator stays one record.
    text = ("push refused 1 record(s):\n"
            "workflow_policy/demo add: policy_enum (data.limits(run_seconds)): too\u2028long")
    org, answer = gateway
    answer.return_value = (400, {"error": "lc_error_code:EXTENSION_ERROR - " + text})
    with pytest.raises(SyncFailedError) as refused:
        Configs(org).push({"version": 3, "hives": _hives("sample")}, sync_hives={"workflow": True})
    (record,) = refused.value.errors
    assert record.details == {"hive": "workflow_policy", "key": "demo", "operation": "add", "code": "policy_enum",
                              "field": "data.limits(run_seconds)", "error": "too\u2028long"}


@pytest.mark.parametrize("status,body", [
    (400, {"error": "lc_error_code:EXTENSION_ERROR - invalid config"}),
    (400, {"error": "lc_error_code:EXTENSION_ERROR - other: push refused 1 record(s):"}),
    (500, {"error": "push refused 1 record(s):"}),
    (400, {"error": "lc_error_code:OTHER - push refused 1 record(s):"}),
    (400, {"error": "lc_error_code:EXTENSION_REQUEST_ERROR - push refused 1 record(s):"}),
    (403, {"error": "lc_error_code:EXTENSION_ERROR - push refused 1 record(s):"}),
])
def test_other_push_failures_are_unchanged(gateway, status, body):
    from limacharlie.errors import LimaCharlieError, error_from_status_code

    org, answer = gateway
    answer.return_value = (status, body)
    with pytest.raises(LimaCharlieError) as failed:
        Configs(org).push({"version": 3, "hives": _hives("sample")}, sync_hives={"workflow": True})
    assert not isinstance(failed.value, SyncFailedError)
    assert type(failed.value) is type(error_from_status_code(status, body))


def test_stopped_push_envelope_keeps_records_and_ops(direct_sync):
    org, send = direct_sync
    send.return_value = {"error": "server reason", "data": {
        "ops": [{"type": "hives", "name": "workflow/demo", "is_added": True, "is_removed": False}],
        "errors": [{"hive": "workflow_policy", "key": "demo", "operation": "add", "code": "policy_enum",
                    "reason_code": "policy_enum", "error": "profile is not in the package"}],
        "skipped": [{"hive": "workflow_policy", "key": "other", "operation": "update",
                     "depends_on": ["workflow_policy/demo"]}, "an entry of an unknown shape"],
    }}
    with pytest.raises(SyncFailedError) as refused:
        Configs(org).push({"version": 3, "hives": _hives("sample")},
                          sync_hives={"workflow": True, "workflow_policy": True})
    err = refused.value
    assert err.reason == "server reason"
    assert [e.details["key"] for e in err.errors] == ["demo"]
    assert err.skipped == ["workflow_policy/other (update) held back by workflow_policy/demo",
                           "an entry of an unknown shape"]
    assert err.ops == [("+", "hives", "workflow/demo")]
    shown = str(err)
    assert "profile is not in the package" in shown
    assert "Skipped: workflow_policy/other (update) held back by workflow_policy/demo" in shown
    assert "Applied before the stop: + hives: workflow/demo" in shown


def test_push_returns_unapplied_records(direct_sync, tmp_path):
    # A successful answer that lists records it did not apply returns them,
    # every skipped entry included whatever its shape.
    org, send = direct_sync
    send.return_value = {"data": {"ops": [], "errors": [
        {"hive": "workflow", "key": "demo", "operation": "add", "error": "not allowed"}, "plain text"],
        "skipped": [{"hive": "workflow", "key": "next", "operation": "add", "depends_on": ["workflow/demo"]}, 7]}}
    config = {"version": 3, "hives": _hives("sample")}
    _, errors = Configs(org).push(config, sync_hives={"workflow": True})
    assert errors == ["hive=workflow key=demo operation=add : not allowed", "plain text",
                      "workflow/next (add) held back by workflow/demo", "7"]
    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    result = CliRunner().invoke(cli, ["sync", "push", "--config-file", str(path), "--hive-workflow"])
    # The CLI exits with the number of errors, as before.
    assert result.exit_code == 4, result.output
    assert "not allowed" in result.output and "held back by workflow/demo" in result.output


_CHANNEL = "monitor.channel: Feedback has no channel with the name ops in this organization"


def test_a_push_says_what_the_service_warned_about(direct_sync, tmp_path):
    org, send = direct_sync
    config = {"version": 3, "hives": _hives("sample")}
    warning = {"hive": "workflow_policy", "key": "demo", "operation": "add",
               "code": "channel_not_found", "field": "monitor.channel", "message": _CHANNEL}
    later = {"hive": "workflow_policy", "key": "other", "operation": "update", "code": "later", "message": "queue: a\x1b\nb"}
    ops = [{"type": "hives", "name": "workflow_policy/demo", "is_added": True}]
    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    push = ["sync", "push", "--config-file", str(path), "--hive-workflow-policy"]
    plain = None
    # What cannot be read never makes a push that was done a failure.
    for sent, kept in (
        (None, []), ([], []), ("text", []), ([3, {"hive": "x"}], []),
        ([warning, later], [warning, {**later, "message": "queue: a b"}]),
    ):
        send.return_value = {"data": {"ops": ops, "errors": [], "skipped": [], **({} if sent is None else {"warnings": sent})}}
        said = []
        results, errors = Configs(org).push(config, sync_hives={"workflow_policy": True}, warnings=said)
        assert (errors, said) == ([], kept)
        assert Configs(org).push(config, sync_hives={"workflow_policy": True}) == (results, errors)
        result = CliRunner(mix_stderr=False).invoke(cli, push)
        assert result.exit_code == 0, result.stderr
        plain = plain or (result.stdout, result.stderr)
        assert result.stdout == plain[0]
        assert result.stderr == plain[1] + "".join(f"Warning: {w['hive']}/{w['key']}: {w['message']}\n" for w in kept)
        assert CliRunner(mix_stderr=False).invoke(cli, ["--quiet", *push]).stderr == ""


def test_a_push_that_fails_after_a_write_keeps_the_warning_about_it(direct_sync, tmp_path):
    org, send = direct_sync
    warning = {"hive": "workflow_policy", "key": "demo", "operation": "add", "code": "channel_not_found", "message": _CHANNEL}
    ops = [{"type": "hives", "name": "workflow_policy/demo", "is_added": True}]
    send.return_value = {"error": "it stopped", "data": {"ops": ops, "warnings": [warning]}}
    said, config = [], {"version": 3, "hives": _hives("sample")}
    with pytest.raises(SyncFailedError) as failed:
        Configs(org).push(config, sync_hives={"workflow_policy": True}, warnings=said)
    assert failed.value.warnings == said == [warning] and failed.value.ops
    path = tmp_path / "push.yaml"
    path.write_text(yaml.safe_dump(config))
    result = CliRunner(mix_stderr=False).invoke(cli, ["sync", "push", "--config-file", str(path), "--hive-workflow-policy"])
    assert result.exit_code == 1 and f"\nWarning: workflow_policy/demo: {_CHANNEL}" in str(result.exception)


@pytest.mark.parametrize("message", [_CHANNEL, "a tab\there", "long " * 400])
def test_the_warning_of_a_refused_push_is_no_refused_record(gateway, message):
    (org, answer), said = gateway, []
    warned = f"warning: workflow_policy/other: {message}".rstrip()
    text = "push refused 1 record(s):\nacl/team update: INVALID: members must be a list\n" + warned
    answer.return_value = (400, {"error": "lc_error_code:EXTENSION_ERROR - " + text})
    with pytest.raises(SyncFailedError) as refused:
        Configs(org).push({"version": 3, "hives": _hives("sample")}, sync_hives={"workflow": True}, warnings=said)
    assert [error.details["key"] for error in refused.value.errors] == ["team"]
    kept = " ".join(message.split())
    kept = kept if len(kept) <= 1024 else kept[:1024] + "..."
    assert refused.value.warnings == said == [{"hive": "workflow_policy", "key": "other", "message": kept}]
    assert warned in str(refused.value) and str(refused.value).lower().count("warning: ") == 1


def test_a_draft_and_a_policy_on_two_packages_are_named(direct_sync, tmp_path):
    _, send = direct_sync
    send.return_value = {"data": {"ops": []}}
    hives = _hives("sample")
    path = tmp_path / "push.yaml"
    push = ["sync", "push", "--config-file", str(path), "--hive-workflow"]
    path.write_text(yaml.safe_dump({"version": 3, "hives": hives}))
    assert "Note:" not in CliRunner().invoke(cli, [*push, "--hive-workflow-policy"]).output
    hives["workflow"]["inventory"]["data"]["package_sha256"] = "b" * 64
    path.write_text(yaml.safe_dump({"version": 3, "hives": hives}))
    result = CliRunner().invoke(cli, [*push, "--hive-workflow-policy"])
    assert result.exit_code == 0
    pinned = hives["workflow_policy"]["inventory"]["data"]["package_sha256"][:12]
    assert f"Note: inventory: the draft has package {'b' * 12} and the policy {pinned}, which is the one that runs" in result.output
    # A push of one of the two says nothing about the other.
    assert "Note:" not in CliRunner().invoke(cli, push).output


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
