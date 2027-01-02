"""Commands that used legacy services now use extensions or fail clearly."""

import base64
import gzip
import json
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from limacharlie.cli import cli

OID = "11111111-2222-3333-4444-555555555555"
SID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _run(module, args):
    org = MagicMock()
    org.oid = OID
    org.client.request.return_value = {"data": {"ok": True}}
    with patch(f"limacharlie.commands.{module}._get_org", return_value=org):
        result = CliRunner().invoke(cli, ["--oid", OID, "--output", "json"] + args)
    return result, org


def _sent(org):
    """Return (path, decoded request data, action) of the one API call."""
    org.client.request.assert_called_once()
    call = org.client.request.call_args
    params = call.kwargs["params"]
    data = json.loads(gzip.decompress(base64.b64decode(params["gzdata"])))
    return call.args[1], data, params["action"]


def test_reliable_send_uses_extension():
    result, org = _run("task", [
        "task", "reliable-send", "--sid", SID, "--command", "os_version",
        "--investigation-id", "inv-1", "--ttl", "60",
    ])
    assert result.exit_code == 0, result.output
    path, data, action = _sent(org)
    assert path == "extension/request/ext-reliable-tasking"
    assert action == "task"
    assert data == {"task": "os_version", "sid": SID, "context": "inv-1", "ttl": 60}


def test_reliable_list_uses_extension():
    result, org = _run("task", ["task", "reliable-list", "--sid", SID])
    assert result.exit_code == 0, result.output
    path, data, action = _sent(org)
    assert path == "extension/request/ext-reliable-tasking"
    assert (action, data) == ("list", {"sid": SID})


def test_reliable_delete_uses_extension():
    result, org = _run("task", [
        "task", "reliable-delete", "--sid", SID, "--task-id", "t-1",
    ])
    assert result.exit_code == 0, result.output
    path, data, action = _sent(org)
    assert path == "extension/request/ext-reliable-tasking"
    assert (action, data) == ("untask", {"sid": SID, "task_id": "t-1"})


def test_sensor_dump_uses_ext_dumper():
    result, org = _run("sensor", ["sensor", "dump", "--sid", SID, "--confirm"])
    assert result.exit_code == 0, result.output
    path, data, action = _sent(org)
    assert path == "extension/request/ext-dumper"
    assert (action, data) == ("request_dump", {"sid": SID, "target": "memory"})


def test_sensor_dump_requires_confirm():
    result, org = _run("sensor", ["sensor", "dump", "--sid", SID])
    assert result.exit_code == 4
    org.client.request.assert_not_called()


@pytest.mark.parametrize("name,extension", [
    ("exfil", "ext-exfil"),
    ("integrity", "ext-integrity"),
    ("logging", "ext-artifact"),
    ("yara", "ext-yara"),
    ("job", "ext-"),
    ("spotcheck", "ioc search"),
    ("app-control", "limacharlie endpoint-control"),
    ("network-control", "limacharlie endpoint-control"),
])
def test_removed_commands_explain_the_replacement(name, extension):
    result = CliRunner().invoke(cli, [name, "list"])
    assert result.exit_code == 2
    assert f"'{name}' was removed" in result.output
    assert extension in result.output


@pytest.mark.parametrize("name", [
    "exfil", "integrity", "logging", "yara", "job", "spotcheck", "app-control", "network-control"])
def test_removed_commands_are_not_listed(name):
    assert name not in cli.list_commands(click.Context(cli))
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert f"\n  {name} " not in result.output


@pytest.mark.parametrize("name", ["exfil", "yara", "job"])
def test_removed_command_does_not_break_resilient_parsing(name):
    # Shell completion parses with resilient_parsing=True and must not fail.
    ctx = cli.make_context("limacharlie", [name], resilient_parsing=True)
    assert ctx is not None
