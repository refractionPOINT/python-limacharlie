"""Regression tests for the retention status API and CLI."""

import json
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.sdk.organization import Organization


_STATUS = {
    "requested_months": 18,
    "applied_months": 24,
    "pending_months": 18,
    "pending_until": "2026-12-31T00:00:00Z",
    "extended_bytes": 0,
    "extended_as_of": None,
}

_ESTIMATE = {
    "as_of": "2026-12-03T12:00:00Z",
    "live_bytes": 438_301_229,
    "monthly": [
        {"month": "2026-10", "upload_bytes_estimate": 80_000_000, "partial": False},
        {"month": "2026-12", "upload_bytes_estimate": 2_000_000, "partial": True},
    ],
}


@pytest.fixture
def client():
    return Client(oid="test-oid", api_key="unused-key", jwt="test-jwt")


def _mock_response(monkeypatch, payload):
    response = Mock()
    response.getheaders.return_value = []
    response.read.return_value = json.dumps(payload).encode()
    urlopen = Mock(return_value=response)
    monkeypatch.setattr("limacharlie.client.urlopen", urlopen)
    return urlopen


def _assert_request(urlopen, query):
    urlopen.assert_called_once()
    request = urlopen.call_args.args[0]
    url = urlsplit(request.full_url)
    assert request.get_method() == "GET"
    assert url.path == "/v1/orgs/test-oid/retention"
    assert url.query == query


def test_sdk_get_retention_omits_estimate_query_by_default(monkeypatch, client):
    urlopen = _mock_response(monkeypatch, _STATUS)
    assert Organization(client).get_retention() == _STATUS
    _assert_request(urlopen, "")


@pytest.mark.parametrize(("flags", "query", "payload"), [
    ([], "", _STATUS),
    (["--include-estimate"], "include_estimate=true", {**_STATUS, "usage_estimate": _ESTIMATE}),
    (["--include-estimate"], "include_estimate=true", _STATUS),
], ids=["status-only", "estimate-returned", "estimate-unavailable"])
def test_cli_retention_preserves_api_response(monkeypatch, client, flags, query, payload):
    urlopen = _mock_response(monkeypatch, payload)
    monkeypatch.setattr("limacharlie.commands.org._get_client", lambda _ctx: client)
    result = CliRunner().invoke(cli, ["org", "retention", *flags, "--output", "json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == payload
    _assert_request(urlopen, query)


def test_cli_retention_help_and_discovery():
    runner = CliRunner()
    help_result = runner.invoke(cli, ["org", "retention", "--help"])
    assert help_result.exit_code == 0, help_result.output
    assert "--include-estimate" in help_result.output

    ai_help_result = runner.invoke(cli, ["org", "retention", "--ai-help"])
    assert ai_help_result.exit_code == 0, ai_help_result.output
    assert "org.conf.get" in ai_help_result.output
    assert "including artifacts" in ai_help_result.output

    discovery = runner.invoke(cli, ["help", "discover", "--profile", "platform_admin"])
    assert discovery.exit_code == 0, discovery.output
    assert "limacharlie org retention" in discovery.output
