"""``hive set --etag``, and what a write says that the etag of the record stopped."""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.errors import ApiError
from limacharlie.sdk.hive import HiveRecord


def write(hive, *args, name="secret", **kwargs):
    hive.get_metadata.return_value = HiveRecord("k", etag="current")
    with patch("limacharlie.commands.hive.Client"), patch("limacharlie.commands.hive.Organization"), patch(
        "limacharlie.commands.hive.Hive", return_value=hive
    ):
        return CliRunner().invoke(cli, ["hive", "set", "--hive-name", name, "--key", "k", *args], **kwargs)


def test_get_and_list_show_the_guid_and_a_write_ignores_it():
    known = {
        "etag": "e", "guid": "g", "created_at": 1, "created_by": "ana@example.com", "last_mod": 2, "last_author": "bo@example.com",
        "last_error": "no", "last_error_ts": 3,
    }
    raw = {"data": {"a": 1}, "usr_mtd": {"enabled": True}, "sys_mtd": known}
    hive = MagicMock()
    hive.get.return_value = HiveRecord.from_raw("k", raw)
    hive.list_mtd.return_value = {"k": hive.get.return_value}
    hive.set.return_value = {"guid": "g"}
    ask = ["--output", "json", "hive"]
    with patch("limacharlie.commands.hive.Client"), patch("limacharlie.commands.hive.Organization"), patch(
        "limacharlie.commands.hive.Hive", return_value=hive
    ), patch("limacharlie.commands.hive.list_hive_records", return_value=({"k": hive.get.return_value}, None, False)):
        got = CliRunner().invoke(cli, [*ask, "get", "--hive-name", "lookup", "--key", "k"])
        listed = CliRunner().invoke(cli, [*ask, "list", "--hive-name", "lookup"])
        exported = CliRunner().invoke(cli, [*ask, "export", "--hive-name", "lookup"])
    assert json.loads(got.output) == raw and json.loads(listed.output) == {"k": raw}
    # A file that is kept and imported again does not change with each write.
    assert json.loads(exported.output) == {"k": {**raw, "sys_mtd": {"etag": "e"}}}
    assert write(hive, input=got.output).exit_code == 0
    sent = hive.set.call_args[0][0]
    assert (sent.etag, sent.data, sent.guid, sent.last_author) == ("e", {"a": 1}, None, None)


def test_the_flag_wins_over_the_etag_of_the_file():
    hive = MagicMock()
    hive.set.return_value = {"guid": "g"}
    document = json.dumps({"data": {"secret": "s"}, "etag": "of-the-file"})
    for args, sent in ((["--etag", "of-the-flag"], "of-the-flag"), ([], "of-the-file")):
        assert write(hive, *args, input=document).exit_code == 0
        assert hive.set.call_args[0][0].etag == sent


@pytest.mark.parametrize("etag, why", [("old", "has changed since you read that etag"), (None, "has to name its current etag")])
@pytest.mark.parametrize("name", ["secret", "workflow_policy"])
def test_a_refused_etag_says_how_to_go_on(etag, why, name):
    hive = MagicMock()
    hive.set.side_effect = ApiError("ETAG_MISMATCH: no", status_code=409)
    result = write(hive, *(["--etag", etag] if etag else []), name=name, input='{"data": {"a": 1}}')
    said = str(result.exception)
    assert result.exit_code != 0 and why in said and "ETAG_MISMATCH: no" in said
    assert f"limacharlie hive get --hive-name {name} --key k" in said and "--etag ETAG" in said
    assert ("limacharlie workflow rollback k" in said) is (name == "workflow_policy")


def test_another_refusal_stays_as_it_is():
    hive = MagicMock()
    hive.set.side_effect = ApiError("INVALID_DATA", status_code=400)
    result = write(hive, input='{"data": {"a": 1}}')
    assert "INVALID_DATA" in str(result.exception) and "etag" not in str(result.exception)
