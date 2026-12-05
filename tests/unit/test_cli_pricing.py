"""CLI tests for ``limacharlie pricing`` over mocked HTTP."""

import io
import json
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.errors import AuthenticationError, ValidationError

OID = "11111111-2222-3333-4444-555555555555"

PRODUCTS = [
    {"key": "edr", "name": "EDR endpoint", "unit": "endpoint/month", "price": "2.85", "list_price": "3.00",
     "components": [{"label": "Sensor", "price": "2.35", "list_price": "2.50"}],
     "free": {"quantity": 2, "unit": "endpoint", "mode": "up_to", "free_tier_only": False}},
    {"key": "email_security", "name": "Email Security", "unit": "mailbox/month", "price": "1.00", "list_price": "1.00",
     "components": [{"label": "Mail", "price": "1.00", "list_price": "1.00", "note": "included"}],
     "free": {"quantity": 10, "unit": "mailbox", "mode": "included", "free_tier_only": True,
              "limits": [{"quantity": 5, "unit": "domain"}]}},
    {"key": "telemetry", "name": "Telemetry", "unit": "GB", "price": "0.20", "list_price": "0.20",
     "components": [], "free": None},
]


def _catalog(kind="public", **extra):
    return {"context": {"kind": kind, "region": "usa", "oid": extra.pop("oid", None),
                        "program": extra.pop("program", None), "custom_pricing": False},
            "currency": "USD", "products": PRODUCTS, "programs": [], "discounts": extra.pop("discounts", []),
            "billing_model": []}


ESTIMATE = {
    "context": {"kind": "public", "region": "usa"}, "currency": "USD",
    "lines": [{"product_key": "edr", "quantity": "500", "unit": "endpoint/month", "unit_price": "3.00",
               "amount": "1500.00", "free_applied": False, "note": ""},
              {"product_key": "email_security", "quantity": "5", "unit": "mailbox/month", "unit_price": "1.00",
               "amount": "0.00", "free_applied": True, "note": "free tier"}],
    "subtotal": "1500.00", "discounts": [{"name": "Launch", "amount": "-150.00"}], "total": "1350.00",
    "monthly_minimum": "1000.00", "disclaimer": "Estimate for one month.",
}


class _Resp(io.BytesIO):
    def getheaders(self):
        return []


class FakeApi:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        status, body = self.answers.pop(0)
        raw = json.dumps(body).encode()
        if status == 200:
            return _Resp(raw)
        raise HTTPError(request.full_url, status, "err", Message(), io.BytesIO(raw))


@pytest.fixture
def bare(monkeypatch, tmp_path):
    """A machine with no stored or environment credentials."""
    for var in ("LC_OID", "LC_API_KEY", "LC_UID", "LC_CURRENT_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("LC_CREDS_FILE", str(tmp_path / "no-such-config.yaml"))
    monkeypatch.setattr("limacharlie.config._get_config_path", lambda: str(tmp_path / "no-such-config.yaml"))
    monkeypatch.setattr("limacharlie.config._cached_config", None)
    monkeypatch.setattr("limacharlie.config._config_loaded", False)


@pytest.fixture
def creds(monkeypatch, bare):
    monkeypatch.setenv("LC_API_KEY", "key")
    monkeypatch.setenv("LC_UID", "uid")
    monkeypatch.setenv("LC_OID", OID)
    monkeypatch.setattr(Client, "refresh_jwt", lambda self, *a, **k: setattr(self, "_jwt", "orgjwt"))
    monkeypatch.setattr(Client, "mint_jwt", lambda self, **k: "userjwt")


def run(args, api):
    with patch("limacharlie.client.urlopen", api):
        return CliRunner().invoke(cli, args)


class TestShow:
    def test_works_with_no_credentials_and_sends_none(self, bare):
        api = FakeApi((200, _catalog()))
        result = run(["--output", "json", "pricing", "show", "--region", "europe"], api)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["context"]["kind"] == "public"
        assert api.requests[0].full_url.endswith("/v1/pricing?region=europe")
        assert not api.requests[0].has_header("Authorization")

    def test_public_flag_sends_no_credentials_even_when_configured(self, creds):
        api = FakeApi((200, _catalog()))
        result = run(["--output", "json", "pricing", "show", "--public"], api)
        assert result.exit_code == 0, result.output
        assert not api.requests[0].has_header("Authorization")

    def test_default_with_credentials_is_the_user_view(self, creds):
        api = FakeApi((200, _catalog("user")))
        result = run(["--output", "json", "pricing", "show"], api)
        assert result.exit_code == 0, result.output
        assert api.requests[0].get_header("Authorization") == "Bearer userjwt"

    def test_default_with_only_an_org_api_key_is_the_public_view(self, creds, monkeypatch):
        monkeypatch.delenv("LC_UID")
        api = FakeApi((200, _catalog()))
        result = run(["--output", "json", "pricing", "show"], api)
        assert result.exit_code == 0, result.output
        assert not api.requests[0].has_header("Authorization")

    def test_org_view_uses_the_org_route_and_token(self, creds):
        api = FakeApi((200, _catalog("org", oid=OID)))
        result = run(["--output", "json", "pricing", "show", "--org"], api)
        assert result.exit_code == 0, result.output
        assert api.requests[0].full_url.endswith(f"/v1/orgs/{OID}/pricing")
        assert api.requests[0].get_header("Authorization") == "Bearer orgjwt"

    def test_org_without_an_org_is_refused_before_any_call(self, bare):
        api = FakeApi()
        result = run(["pricing", "show", "--org"], api)
        assert result.exit_code != 0
        assert api.requests == []

    def test_org_and_public_conflict(self, bare):
        result = run(["pricing", "show", "--org", "--public"], FakeApi())
        assert result.exit_code != 0
        assert "cannot be used together" in result.output

    def test_region_with_org_is_refused(self, creds):
        api = FakeApi()
        result = run(["pricing", "show", "--org", "--region", "usa"], api)
        assert result.exit_code != 0
        assert "--region does not apply to --org" in result.output
        assert api.requests == []

    def test_table_shows_price_list_price_and_free_allowance(self, bare):
        result = run(["--output", "table", "pricing", "show"], FakeApi((200, _catalog())))
        assert result.exit_code == 0, result.output
        out = result.output
        assert "public prices | region usa | USD" in out
        for header in ("product", "unit", "price", "list price", "free allowance"):
            assert header in out
        edr = next(line for line in out.splitlines() if line.startswith("edr"))
        assert "$2.85" in edr and "$3.00" in edr and "up to 2 endpoint" in edr
        email = next(line for line in out.splitlines() if line.startswith("email_security"))
        assert "first 10 mailbox + 5 domain (free tier only)" in email
        assert "included" in email  # the component note

    def test_table_names_the_org_and_lists_discounts(self, creds):
        data = _catalog("org", oid=OID, program={"key": "builder", "tier": "T1"},
                        discounts=[{"name": "Launch", "percent_off": "10", "amount_off": None, "duration": "forever"}])
        result = run(["--output", "table", "pricing", "show", "--org"], FakeApi((200, data)))
        assert f"org {OID}" in result.output
        assert "Builder Program T1" in result.output
        assert "Launch: 10% off, forever" in result.output

    def test_table_keeps_every_column_on_a_narrow_terminal(self, bare, monkeypatch):
        monkeypatch.setenv("COLUMNS", "60")
        result = run(["--output", "table", "pricing", "show"], FakeApi((200, _catalog())))
        assert "list price" in result.output and "free allowance" in result.output

    def test_json_is_the_untouched_response(self, bare):
        result = run(["--output", "json", "pricing", "show"], FakeApi((200, _catalog())))
        assert json.loads(result.output) == _catalog()

    def test_unknown_region_prints_the_valid_values(self, bare):
        body = {"error": "unknown region, valid values: australia, canada, europe, india, uk, usa"}
        result = run(["pricing", "show", "--region", "mars"], FakeApi((400, body)))
        assert isinstance(result.exception, ValidationError)
        assert "valid values: australia, canada, europe, india, uk, usa" in str(result.exception)

    def test_invalid_credentials_exit_with_the_auth_code(self, creds):
        result = run(["pricing", "show"], FakeApi((401, {"error": "invalid token"})))
        assert isinstance(result.exception, AuthenticationError)
        assert "Authentication failed" in str(result.exception)


class TestEstimate:
    def test_posts_the_parsed_quantities(self, bare):
        api = FakeApi((200, ESTIMATE))
        result = run(["--output", "json", "pricing", "estimate", "--region", "uk",
                      "--quantity", "edr=500", "--quantity", "telemetry=200.5"], api)
        assert result.exit_code == 0, result.output
        assert api.requests[0].full_url.endswith("/v1/pricing/estimate")
        assert api.requests[0].get_header("Content-type") == "application/json"
        assert not api.requests[0].has_header("Authorization")
        assert json.loads(api.requests[0].data) == {"region": "uk", "quantities": {"edr": 500, "telemetry": 200.5}}
        assert json.loads(result.output)["total"] == "1350.00"

    def test_org_estimate_uses_the_org_route(self, creds):
        api = FakeApi((200, ESTIMATE))
        result = run(["--output", "json", "pricing", "estimate", "--org", "--quantity", "edr=5"], api)
        assert result.exit_code == 0, result.output
        assert api.requests[0].full_url.endswith(f"/v1/orgs/{OID}/pricing/estimate")
        assert api.requests[0].get_header("Authorization") == "Bearer orgjwt"

    def test_user_estimate_with_credentials(self, creds):
        api = FakeApi((200, ESTIMATE))
        result = run(["--output", "json", "pricing", "estimate", "--quantity", "edr=5"], api)
        assert result.exit_code == 0, result.output
        assert api.requests[0].get_header("Authorization") == "Bearer userjwt"

    def test_table(self, bare):
        result = run(["--output", "table", "pricing", "estimate", "--quantity", "edr=500"], FakeApi((200, ESTIMATE)))
        out = result.output
        assert result.exit_code == 0, out
        assert "unit price" in out and "free applied" in out
        assert "$1500.00" in out
        assert "Subtotal: $1500.00" in out
        assert "Discount (Launch): -150.00" in out
        assert "Total per month: $1350.00" in out
        assert "Monthly minimum: $1000.00" in out
        assert "Estimate for one month." in out

    def test_unknown_product_key_prints_the_valid_keys(self, bare):
        body = {"error": "unknown product key(s) bogus; valid keys: edr, telemetry"}
        result = run(["pricing", "estimate", "--quantity", "bogus=1"], FakeApi((400, body)))
        assert isinstance(result.exception, ValidationError)
        assert "valid keys: edr, telemetry" in str(result.exception)

    def test_invalid_credentials_exit_with_the_auth_code(self, creds):
        result = run(["pricing", "estimate", "--quantity", "edr=1"], FakeApi((401, {"error": "invalid token"})))
        assert isinstance(result.exception, AuthenticationError)

    @pytest.mark.parametrize("args, message", [
        ([], "At least one --quantity"),
        (["--quantity", "edr"], "expected KEY=NUMBER"),
        (["--quantity", "=5"], "expected KEY=NUMBER"),
        (["--quantity", "edr=lots"], "not a number"),
        (["--quantity", "edr=-1"], "cannot be negative"),
        (["--quantity", "edr=nan"], "must be finite"),
        (["--quantity", "edr=inf"], "must be finite"),
        (["--quantity", "edr=1", "--quantity", "edr=2"], "more than once"),
    ])
    def test_bad_quantities_never_reach_the_api(self, bare, args, message):
        api = FakeApi()
        result = run(["pricing", "estimate", *args], api)
        assert result.exit_code != 0
        assert message in result.output
        assert api.requests == []
