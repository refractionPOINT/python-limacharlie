"""Committed Hive versions are required for Workflows ownership; no cloud calls."""

import json
from copy import deepcopy
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import hive, workflow
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow.contract import canonical
from tests.unit.test_sdk_workflows import OID, _receipt, sdk, send
from tests.unit.test_workflow_project import ARTIFACT


def _write_answers(send, status, answer):
    """The answer to a write. The read of the stored record before it works"""
    stored = {"data": {"version": 3, "package_sha256": ARTIFACT, "profiles": {"default": {}}}}
    send.side_effect = lambda path, method, *args, **kwargs: (
        (200, canonical(stored)) if method == "GET" else (status, canonical(answer))
    )


def _sent(send):
    return [call.args[1] for call in send.call_args_list]


def test_read_preserves_authoritative_metadata(sdk, send):
    raw = {
        "data": {"version": 3},
        "usr_mtd": {"enabled": True},
        "sys_mtd": {"etag": "same-content", "write_version": "new-version", "guid": "record-guid"},
    }
    send.return_value = 200, canonical(raw)
    assert sdk.get_record("workflow", "demo") == raw
    send.return_value = 200, canonical({"demo": raw})
    assert sdk.list_records("workflow")["records"]["demo"] == raw


def test_versioned_write_preserves_opaque_values(sdk, send):
    _write_answers(send, 200, _receipt())
    version, etag = "opaque+&=/é", "same-content"
    assert (
        sdk.save_workflow("demo", ARTIFACT, {"default": {}}, etag=etag, expected_version=version) == _receipt()
    )
    form = parse_qs(send.call_args.args[2].decode(), keep_blank_values=True)
    assert form["expected_version"] == [version] and form["etag"] == [etag]
    assert _sent(send) == ["GET", "POST"]


@pytest.mark.parametrize(
    "etag,version", [("0", "old"), ("existing", ""), ("existing", None), ("existing", "é" * 65)]
)
def test_missing_or_inconsistent_precondition_never_sends(sdk, send, etag, version):
    with pytest.raises(ValueError):
        sdk.save_workflow("demo", ARTIFACT, {"default": {}}, etag=etag, expected_version=version)
    send.assert_not_called()


@pytest.mark.parametrize(
    "change", ["missing", "unchanged", "tenant", "hive", "name", "guid"]
)
def test_invalid_commit_receipt_stays_unknown(sdk, send, change):
    receipt = deepcopy(_receipt())
    if change == "missing":
        del receipt["write_version"]
    elif change == "unchanged":
        receipt["write_version"] = "old"
    elif change == "tenant":
        receipt["record_id"]["hive"]["partition"] = "other-tenant"
    elif change == "hive":
        receipt["record_id"]["hive"]["name"] = "workflow_policy"
    else:
        receipt["record_id"][change] = "" if change == "guid" else "other-record"
    _write_answers(send, 200, receipt)
    with pytest.raises(WorkflowsError, match="outcome_unknown"):
        sdk.save_workflow("demo", ARTIFACT, {"default": {}}, etag="same", expected_version="old")
    assert _sent(send) == ["GET", "POST"]


def test_commit_receipt_of_a_later_service(sdk, send):
    receipt = deepcopy(_receipt())
    for part in (receipt, receipt["record_id"], receipt["record_id"]["hive"]):
        part["new_field"] = {"x": 1}
    _write_answers(send, 200, receipt)
    assert (
        sdk.save_workflow("demo", ARTIFACT, {"default": {}}, etag="same", expected_version="old") == _receipt()
    )


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (409, "WRITE_VERSION_MISMATCH", "write_version_mismatch"),
        (400, "WRITE_VERSION_UNSUPPORTED", "write_version_unsupported"),
        (502, "WRITE_OUTCOME_UNKNOWN", "outcome_unknown"),
    ],
)
def test_version_errors_never_retry_or_infer_receipt(sdk, send, status, code, expected):
    _write_answers(send, status, {"error_code": code, "error": "private", "retryable": False})
    with pytest.raises(WorkflowsError) as error:
        sdk.save_workflow("demo", ARTIFACT, {"default": {}}, etag="same", expected_version="old")
    assert error.value.error_code == expected and not error.value.retryable
    assert "private" not in str(error.value) and _sent(send) == ["GET", "POST"]


def test_guarded_delete_and_unchanged_resource_delete(sdk, send):
    send.return_value = 200, b"{}"
    with pytest.raises(ValueError):
        sdk.delete_record("workflow", "demo")
    assert sdk.delete_record("workflow", "demo", etag="same", expected_version="v+1") == {}
    request = send.call_args.args
    assert request[1] == "DELETE"
    assert parse_qs(urlsplit(request[0]).query) == {"etag": ["same"], "expected_version": ["v+1"]}
    sdk.delete_record("workflow_library", "demo")
    assert send.call_args.args[0].endswith(f"/hive/workflow_library/{OID}/demo")


def test_cli_create_requires_explicit_empty_version(sdk, send, monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    profiles = tmp_path / "profiles.json"
    profiles.write_text('{"default": {}}')
    args = [
        "workflow",
        "save",
        "demo",
        "--package-sha256",
        ARTIFACT,
        "--bindings-file",
        str(profiles),
        "--etag",
        "0",
    ]
    assert CliRunner().invoke(cli, args).exit_code != 0
    send.assert_not_called()
    send.return_value = 200, canonical(_receipt())
    result = CliRunner().invoke(cli, args + ["--expected-version", ""])
    assert result.exit_code == 0, result.output
    assert parse_qs(send.call_args.args[2].decode(), keep_blank_values=True)[
        "expected_version"
    ] == [""]


_WARNING = {
    "code": "channel_not_found", "field": "monitor.channel",
    "message": "monitor.channel: Feedback has no channel with the name ops in this organization",
}


def _warned(warnings):
    receipt = deepcopy(_receipt())
    receipt["record_id"]["hive"]["name"] = "workflow_policy"
    return {**receipt, "warnings": warnings}


def test_a_written_policy_says_what_it_cannot_do(sdk, send, monkeypatch, tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text("{}")
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    for check in ("validate", "_policy", "_settings"):
        monkeypatch.setattr(f"limacharlie.sdk.workflows.{check}", lambda *args: None)
    args = ["--output", "json", "workflow", "policy", "set", "demo", "--file", str(policy), "--etag", "0", "--expected-version", ""]
    later = {"code": "later", "message": "queue: a\x1b[31m\nb", "more": 1}
    # A list that cannot be read never makes a write that was done a failure.
    for sent, kept in (
        ([_WARNING, later], [_WARNING, {"code": "later", "message": "queue: a [31m b"}]),
        ([], None), ("text", None), ([1, {"code": "x"}, {"message": 5}], None), (None, None),
    ):
        _write_answers(send, 200, _warned(sent))
        result = CliRunner(mix_stderr=False).invoke(cli, args)
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout).get("warnings") == kept
        assert result.stderr == "".join(f"Warning: {w['message']}\n" for w in kept or ())


@pytest.mark.parametrize("command, answer", [
    (["set"], {"guid": "g", "warnings": [_WARNING]}), (["validate"], {"warnings": [_WARNING]}),
])
def test_the_hive_commands_say_it_too(monkeypatch, command, answer):
    monkeypatch.setattr(hive, "_get_org", lambda ctx: None)
    monkeypatch.setattr(hive, "Hive", lambda org, name: Mock(set=lambda record: dict(answer), validate=lambda record: dict(answer)))
    for name, said in (("workflow_policy", 1), ("lookup", 0)):
        args = ["--output", "json", "hive", *command, "--hive-name", name, "--key", "demo"]
        result = CliRunner(mix_stderr=False).invoke(cli, args, input='{"data": {"version": 3}}')
        assert result.exit_code == 0, result.stderr
        assert result.stderr.count(f"Warning: {_WARNING['message']}") == said
        assert '"channel_not_found"' in result.stdout
