"""Tests for limacharlie.sdk.pricing: the four Pricing API calls over mocked HTTP."""

import io
import json
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from limacharlie.client import Client
from limacharlie.errors import (
    ApiError,
    AuthenticationError,
    PermissionDeniedError,
    ValidationError,
)
from limacharlie.sdk.pricing import Pricing

OID = "11111111-2222-3333-4444-555555555555"
CATALOG = {"context": {"kind": "public", "region": "usa"}, "currency": "USD", "products": []}


class _Resp(io.BytesIO):
    def getheaders(self):
        return []


class FakeApi:
    """Stands in for ``urlopen``: records requests and answers from a queue."""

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

    @property
    def last(self):
        return self.requests[-1]


def _client(**kw):
    kw.setdefault("jwt", "orgjwt")
    return Client(oid=kw.pop("oid", OID), api_key="k", **kw)


def _header(request, name):
    return request.get_header(name.capitalize())


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """No stored credentials: anonymous calls must work from a bare machine."""
    for var in ("LC_OID", "LC_API_KEY", "LC_UID", "LC_CURRENT_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("LC_CREDS_FILE", str(tmp_path / "no-such-config.yaml"))
    monkeypatch.setattr("limacharlie.config._get_config_path", lambda: str(tmp_path / "no-such-config.yaml"))
    monkeypatch.setattr("limacharlie.config._cached_config", None)
    monkeypatch.setattr("limacharlie.config._config_loaded", False)


class TestPublic:
    def test_sends_no_credentials_and_the_region(self, isolated):
        api = FakeApi((200, CATALOG))
        with patch("limacharlie.client.urlopen", api):
            result = Pricing.anonymous().get_public(region="europe")
        assert result == CATALOG
        assert api.last.get_method() == "GET"
        assert api.last.full_url.endswith("/v1/pricing?region=europe")
        assert not api.last.has_header("Authorization")

    def test_never_sends_the_clients_token(self):
        api = FakeApi((200, CATALOG))
        with patch("limacharlie.client.urlopen", api):
            Pricing(_client()).get_public()
        assert api.last.full_url.endswith("/v1/pricing")
        assert not api.last.has_header("Authorization")

    def test_unknown_region_is_a_validation_error_naming_valid_values(self):
        body = {"error": "unknown region, valid values: australia, canada, europe, india, uk, usa",
                "valid_regions": ["australia", "canada", "europe", "india", "uk", "usa"]}
        api = FakeApi((400, body))
        with patch("limacharlie.client.urlopen", api):
            with pytest.raises(ValidationError) as exc:
                Pricing(_client()).get_public(region="mars")
        assert "valid values: australia, canada, europe, india, uk, usa" in str(exc.value)
        assert exc.value.response_body == body
        assert exc.value.exit_code == 4

    def test_catalog_unavailable_stays_an_api_error(self):
        api = FakeApi((503, {"error": "pricing catalog unavailable"}))
        with patch("limacharlie.client.urlopen", api):
            with pytest.raises(ApiError) as exc:
                Pricing(_client()).get_public()
        assert exc.value.status_code == 503


class TestUser:
    def test_sends_a_minimal_user_token_without_replacing_the_clients(self):
        client = _client()
        api = FakeApi((200, {**CATALOG, "context": {"kind": "user", "region": "usa"}}))
        with patch("limacharlie.client.urlopen", api), \
                patch.object(Client, "mint_jwt", return_value="userjwt") as mint:
            result = Pricing(client).get_user(region="canada")
        mint.assert_called_once_with(oid="-")
        assert result["context"]["kind"] == "user"
        assert api.last.full_url.endswith("/v1/pricing?region=canada")
        assert _header(api.last, "Authorization") == "Bearer userjwt"
        assert client._jwt == "orgjwt"

    def test_invalid_credentials_are_a_401(self):
        api = FakeApi((401, {"error": "invalid token"}))
        with patch("limacharlie.client.urlopen", api), \
                patch.object(Client, "mint_jwt", return_value="stale"):
            with pytest.raises(AuthenticationError) as exc:
                Pricing(_client()).get_user()
        assert exc.value.exit_code == 2
        assert len(api.requests) == 1  # no retry with the org token

    def test_without_credentials_there_is_no_token_to_mint(self, isolated):
        client = Client(oid=None)
        with patch("limacharlie.client.urlopen", FakeApi()):
            with pytest.raises(AuthenticationError):
                Pricing(client).get_user()


class TestOrg:
    def test_gets_the_org_prices_with_the_clients_token(self):
        api = FakeApi((200, {**CATALOG, "context": {"kind": "org", "oid": OID}}))
        with patch("limacharlie.client.urlopen", api):
            result = Pricing(_client()).get_org()
        assert result["context"]["oid"] == OID
        assert api.last.full_url.endswith(f"/v1/orgs/{OID}/pricing")
        assert _header(api.last, "Authorization") == "Bearer orgjwt"

    def test_explicit_oid_wins_over_the_clients(self):
        api = FakeApi((200, CATALOG))
        with patch("limacharlie.client.urlopen", api):
            Pricing(_client(), oid="other-oid").get_org()
        assert "/orgs/other-oid/pricing" in api.last.full_url

    def test_from_org(self):
        class _Org:
            oid = "org-x"
            client = _client()

        api = FakeApi((200, CATALOG))
        with patch("limacharlie.client.urlopen", api):
            Pricing.from_org(_Org()).get_org()
        assert "/orgs/org-x/pricing" in api.last.full_url

    def test_needs_an_oid(self):
        for client_oid in (None, "-"):
            with pytest.raises(ValidationError, match="organization ID"):
                Pricing(_client(oid=client_oid)).get_org()

    def test_missing_permissions_are_a_403(self):
        api = FakeApi((403, {"error": "missing billing.ctrl"}))
        with patch("limacharlie.client.urlopen", api):
            with pytest.raises(PermissionDeniedError):
                Pricing(_client()).get_org()


ESTIMATE = {"context": {"kind": "public"}, "lines": [], "total": "0.00"}


class TestEstimate:
    def test_public_posts_json_without_credentials(self):
        api = FakeApi((200, ESTIMATE))
        with patch("limacharlie.client.urlopen", api):
            result = Pricing(_client()).estimate_public({"edr": 500, "telemetry": 200.5}, region="uk")
        assert result == ESTIMATE
        assert api.last.get_method() == "POST"
        assert api.last.full_url.endswith("/v1/pricing/estimate")
        assert _header(api.last, "Content-type") == "application/json"
        assert not api.last.has_header("Authorization")
        assert json.loads(api.last.data) == {"region": "uk", "quantities": {"edr": 500, "telemetry": 200.5}}

    def test_region_is_omitted_when_not_given(self):
        api = FakeApi((200, ESTIMATE))
        with patch("limacharlie.client.urlopen", api):
            Pricing(_client()).estimate_public({"edr": 5})
        assert json.loads(api.last.data) == {"quantities": {"edr": 5}}

    def test_user_sends_the_user_token(self):
        api = FakeApi((200, ESTIMATE))
        with patch("limacharlie.client.urlopen", api), \
                patch.object(Client, "mint_jwt", return_value="userjwt"):
            Pricing(_client()).estimate_user({"edr": 5})
        assert _header(api.last, "Authorization") == "Bearer userjwt"
        assert api.last.full_url.endswith("/v1/pricing/estimate")

    def test_org_posts_to_the_org_route_with_the_clients_token(self):
        api = FakeApi((200, ESTIMATE))
        with patch("limacharlie.client.urlopen", api):
            Pricing(_client()).estimate_org({"edr": 5})
        assert api.last.full_url.endswith(f"/v1/orgs/{OID}/pricing/estimate")
        assert _header(api.last, "Authorization") == "Bearer orgjwt"
        assert _header(api.last, "Content-type") == "application/json"

    def test_unknown_product_key_is_a_validation_error(self):
        api = FakeApi((400, {"error": "unknown product key(s) bogus; valid keys: edr, telemetry"}))
        with patch("limacharlie.client.urlopen", api):
            with pytest.raises(ValidationError, match="valid keys: edr, telemetry"):
                Pricing(_client()).estimate_public({"bogus": 1})

    @pytest.mark.parametrize("quantities", [{}, None])
    def test_empty_quantities_never_reach_the_api(self, quantities):
        api = FakeApi()
        with patch("limacharlie.client.urlopen", api):
            with pytest.raises(ValidationError):
                Pricing(_client()).estimate_public(quantities)
        assert api.requests == []
