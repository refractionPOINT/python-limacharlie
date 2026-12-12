"""Workflow hives are synced only when named, and their sources survive pull and push byte for byte."""
import copy
import hashlib

import pytest
import yaml
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands.sync import _HIVE_FLAG_MAP, _resolve_sync_flags
from limacharlie.sdk.configs import Configs, _dump_push_config, _load_config_text
from tests.unit.test_cli_sync_acl import sync_transport, decode_request  # noqa: F401

# Text a YAML round trip could alter: CRLF, tabs, leading and trailing spaces,
# a final newline, a lone CR, non-ASCII, an escaped NUL, a long line that the
# dumper folds, a '#' and a ': ' that look like YAML, and a numeric-looking line.
SOURCES = [
    '{\n  "schema": 1,\n  "inputs": {},\n  "steps": [{"id": "a", "use": "transform", "with": {}}]\n}\n',
    '{\r\n\t"schema": 1,   \r\n  "inputs": {"x": "string"},\r\n  "steps": [{"id": "a", "use": "transform", "with": {"t": "  lead and trail  "}}]\r\n}',
    '  {"schema":1,"inputs":{},"steps":[{"id":"a","use":"transform","with":{"u":"hé\U0001F600 \\u0000 # not: a comment"}}]}\n\n',
    '{"schema": 1, "inputs": {}, "steps": [{"id": "a", "use": "transform", "with": {"long": "' + "word " * 60 + '"}}]}\r',
    "0308\n",
]


def _hives(source):
    sha = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return {
        "workflow": {"inventory": {"data": {"source": source}, "usr_mtd": {"enabled": True}}},
        "workflow_policy": {"inventory": {"data": {
            "sha256": sha, "allow_manual": True, "http_hosts": ["inventory.example.org"],
            "identity": "hive://secret/inventory-key"}, "usr_mtd": {"enabled": True}}},
    }


class TestSelection:
    def test_all_does_not_include_the_workflow_hives(self):
        flags = _resolve_sync_flags(True, False, False, False, False, False, False, False, False, False)
        assert "workflow" not in flags["sync_hives"]
        assert "workflow_policy" not in flags["sync_hives"]
        assert set(flags["sync_hives"]) == set(_HIVE_FLAG_MAP.values())

    def test_explicit_flags_select_them(self):
        flags = _resolve_sync_flags(False, False, False, False, False, False, False, False, False, False,
                                    hive_workflow=True, hive_workflow_policy=True)
        assert flags["sync_hives"] == {"workflow": True, "workflow_policy": True}

    def test_they_are_not_in_the_all_hives_set(self):
        assert not Configs.EXPLICIT_HIVES & Configs.ALL_HIVES
        assert not Configs.EXPLICIT_HIVES & set(_HIVE_FLAG_MAP.values())

    @pytest.mark.parametrize("flag", ["--all", "--all-available"])
    def test_pull_all_never_asks_for_them(self, tmp_path, sync_transport, flag):  # noqa: F811
        def transport(*args, **kwargs):
            action, payload = decode_request(*args, **kwargs)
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
            action, payload = decode_request(*args, **kwargs)
            assert "workflow" not in payload["options"]["sync_hives"]
            assert "workflow_policy" not in payload["options"]["sync_hives"]
            return {"data": {"ops": []}}
        sync_transport.side_effect = transport
        result = CliRunner().invoke(cli, ["sync", "push", "--config-file", str(cfg), "--all"])
        assert result.exit_code == 0, result.output

    def test_help_lists_the_flags(self):
        out = CliRunner().invoke(cli, ["sync", "pull", "--help"]).output
        assert "--hive-workflow" in out and "--hive-workflow-policy" in out


@pytest.mark.parametrize("source", SOURCES)
def test_pull_push_keeps_the_source_bytes(tmp_path, sync_transport, source):  # noqa: F811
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
        assert pushed["hives"]["workflow"]["inventory"]["data"]["source"].encode("utf-8") == source.encode("utf-8")
        return {"data": {"ops": []}}

    sync_transport.side_effect = transport
    destination = tmp_path / "workflows.yaml"
    for action in ("pull", "push"):
        result = CliRunner().invoke(cli, ["sync", action, "--config-file", str(destination),
                                          "--hive-workflow", "--hive-workflow-policy"])
        assert result.exit_code == 0, result.output
    assert seen == ["fetch", "push"]
    stored = _load_config_text(destination.read_text())
    assert stored["hives"]["workflow"]["inventory"]["data"]["source"].encode("utf-8") == source.encode("utf-8")


@pytest.mark.parametrize("source", SOURCES)
def test_push_document_is_double_quoted(source):
    """Every string in the push document is a double-quoted scalar, which YAML 1.1 and 1.2 read alike."""
    doc = _dump_push_config({"version": 3, "hives": _hives(source)})
    assert yaml.safe_load(doc)["hives"]["workflow"]["inventory"]["data"]["source"] == source
    plain = {e.value for e in yaml.parse(doc) if isinstance(e, yaml.ScalarEvent) and e.style is None}
    assert plain <= {"3", "true"}  # only the version number and the booleans are unquoted


@pytest.mark.parametrize("hive", ["workflow", "workflow_policy"])
@pytest.mark.parametrize("curl", [False, True])
def test_sync_debug_redacts_both_directions(hive, curl):
    from unittest.mock import patch
    from limacharlie.client import Client
    from limacharlie.sdk.organization import Organization

    lines = []
    client = Client(oid="org", jwt="private-token", print_debug_fn=lines.append,
                    debug_full_response=True, debug_curl=curl)
    configs = Configs(Organization(client))
    with patch("limacharlie.client.urlopen") as send:
        send.return_value.getheaders.return_value = []
        send.return_value.read.return_value = b'{"data":{"org":{"source":"private-result"}}}'
        assert configs.fetch(sync_hives={hive: True})["source"] == "private-result"
        configs.push({"version": 3, "hives": _hives("private-input")}, sync_hives={hive: True})
        assert send.call_count == 2
    log = "\n".join(lines)
    assert "[redacted]" in log
    assert "private-" not in log
    assert "gzdata=" not in log


def _hives_with_history(source, revisions):
    """A record keeping earlier sources, and a policy with every optional grant."""
    hives = _hives(source)
    hives["workflow"]["inventory"]["data"]["revisions"] = list(revisions)
    hives["workflow_policy"]["inventory"]["data"].update({
        "http_hosts": ["inventory.example.org", "auth.example.org"],
        "connections": {
            "inv": {"host": "inventory.example.org", "secret": "hive://secret/inv", "kind": "api_key",
                    "header": "X-Api-Key"},
            "crm": {"host": "inventory.example.org", "secret": "hive://secret/crm", "kind": "oauth2",
                    "token_url": "https://auth.example.org/oauth/token"},
        },
        "webhook_secret": "hive://secret/hook",
        "allow_schedule": True,
        "allow_subflow": True,
    })
    return hives


@pytest.mark.parametrize("source", SOURCES)
def test_pull_push_keeps_revisions_and_policy_grants(tmp_path, sync_transport, source):  # noqa: F811
    revisions = [s for s in SOURCES if s != source]
    expected = {"version": 3, "hives": _hives_with_history(source, revisions)}

    def transport(*args, **kwargs):
        action, payload = decode_request(*args, **kwargs)
        if action == "fetch":
            return {"data": {"org": copy.deepcopy(expected)}}
        pushed = yaml.safe_load(payload["config"])
        assert pushed == expected
        kept = pushed["hives"]["workflow"]["inventory"]["data"]["revisions"]
        assert [r.encode("utf-8") for r in kept] == [r.encode("utf-8") for r in revisions]
        return {"data": {"ops": []}}

    sync_transport.side_effect = transport
    destination = tmp_path / "workflows.yaml"
    for action in ("pull", "push"):
        result = CliRunner().invoke(cli, ["sync", action, "--config-file", str(destination),
                                          "--hive-workflow", "--hive-workflow-policy"])
        assert result.exit_code == 0, result.output
    stored = _load_config_text(destination.read_text())
    data = stored["hives"]["workflow"]["inventory"]["data"]
    assert data["source"].encode("utf-8") == source.encode("utf-8")
    assert [r.encode("utf-8") for r in data["revisions"]] == [r.encode("utf-8") for r in revisions]
    assert stored["hives"]["workflow_policy"] == expected["hives"]["workflow_policy"]


def test_push_document_quotes_every_revision():
    doc = _dump_push_config({"version": 3, "hives": _hives_with_history(SOURCES[0], SOURCES[1:])})
    assert yaml.safe_load(doc)["hives"]["workflow"]["inventory"]["data"]["revisions"] == SOURCES[1:]
    plain = {e.value for e in yaml.parse(doc) if isinstance(e, yaml.ScalarEvent) and e.style is None}
    assert plain <= {"3", "true"}
