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
