"""``user invite`` and ``group member-add``: account pre-creation, then the org/group add, over mocked HTTP."""

import io
import http.client
import json
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.errors import AuthenticationError, ValidationError
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.users import Users

OID = "11111111-2222-3333-4444-555555555555"
INVITE_PATH = "/v1/invite/user"
ADD_PATH = f"/v1/orgs/{OID}/users"
GROUP_PATH = "/v1/groups/gid-1/users"


class _Resp(io.BytesIO):
    def getheaders(self):
        return []


class FakeApi:
    """Answers by request path; each path has a queue of (status, body)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        path = request.full_url.split("api.limacharlie.io", 1)[1].split("?")[0]
        queue = self.routes[path]
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        if status == "conn":
            raise URLError("connection reset")
        if status == "trunc":
            raise http.client.IncompleteRead(b"{")
        if status == "html":
            return _Resp(b"<html>proxy page</html>")
        raw = json.dumps(body).encode()
        if status == 200:
            return _Resp(raw)
        raise HTTPError(request.full_url, status, "err", Message(), io.BytesIO(raw))

    def to(self, path):
        return [r for r in self.requests if r.full_url.split("?")[0].endswith(path)]

    @staticmethod
    def form(request):
        return {k: v[0] for k, v in parse_qs(request.data.decode()).items()}


@pytest.fixture
def creds(monkeypatch, tmp_path):
    for var in ("LC_OID", "LC_API_KEY", "LC_UID", "LC_CURRENT_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr("limacharlie.config._get_config_path", lambda: str(tmp_path / "no-such-config.yaml"))
    monkeypatch.setattr("limacharlie.config._cached_config", None)
    monkeypatch.setattr("limacharlie.config._config_loaded", False)
    monkeypatch.setenv("LC_API_KEY", "key")
    monkeypatch.setenv("LC_UID", "uid")
    monkeypatch.setenv("LC_OID", OID)
    monkeypatch.setattr(Client, "refresh_jwt", lambda self, *a, **k: setattr(self, "_jwt", "orgjwt"))
    monkeypatch.setattr(Client, "mint_jwt", lambda self, **k: "userjwt")


def run(args, api):
    with patch("limacharlie.client.urlopen", api):
        return CliRunner(mix_stderr=False).invoke(cli, args)


def invite(api, *extra):
    return run(["--output", "json", "user", "invite", *extra], api)


class TestUserInvite:
    def test_new_account_is_created_then_added_with_role(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Operator"})]})
        result = invite(api, "--email", "new@example.com", "--role", "operator")
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == [{
            "email": "new@example.com", "outcome": "added", "account_created": True,
            "sso_required": False, "role": "Operator",
        }]
        step1 = api.to(INVITE_PATH)[0]
        assert FakeApi.form(step1) == {"user_email": "new@example.com"}
        # Step 1 uses the minimal user token, step 2 the org token.
        assert step1.get_header("Authorization") == "Bearer userjwt"
        step2 = api.to(ADD_PATH)[0]
        assert FakeApi.form(step2) == {"email": "new@example.com", "invite_missing": "true", "role": "Operator"}
        assert step2.get_header("Authorization") == "Bearer orgjwt"
        assert api.requests.index(step1) < api.requests.index(step2)

    def test_role_is_omitted_when_not_given(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "new@example.com")
        assert result.exit_code == 0, result.stderr
        assert "role" not in FakeApi.form(api.to(ADD_PATH)[0])
        assert json.loads(result.stdout)[0]["role"] == "Basic"

    def test_existing_account_is_not_reported_as_created(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {"exists": True})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        out = json.loads(invite(api, "--email", "old@example.com").stdout)[0]
        assert (out["outcome"], out["account_created"], out["sso_required"]) == ("added", False, False)
        assert "note" not in out

    def test_sso_domain_gets_the_legacy_email_and_a_note(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {"sso_required": True})], ADD_PATH: [(200, {"invite_sent": True})]})
        out = json.loads(invite(api, "--email", "p@sso.example").stdout)[0]
        assert (out["outcome"], out["account_created"], out["sso_required"], out["role"]) == ("invite_sent", False, True, None)
        assert "SSO" in out["note"] and "invite again" in out["note"]

    def test_non_user_credentials_still_do_the_add_and_explain(self, creds):
        api = FakeApi({INVITE_PATH: [(401, {"error": "only users can invite users"})],
                       ADD_PATH: [(200, {"invite_sent": True})]})
        result = invite(api, "--email", "p@example.com")
        assert result.exit_code == 0, result.stderr
        out = json.loads(result.stdout)[0]
        assert (out["outcome"], out["account_created"], out["sso_required"]) == ("invite_sent", False, False)
        assert "user credentials" in out["note"] and "auth login" in out["note"]
        assert len(api.to(ADD_PATH)) == 1

    def test_org_key_that_cannot_mint_a_user_token_falls_back(self, creds, monkeypatch):
        def refuse(self, **k):
            raise AuthenticationError("Failed to get JWT: org key cannot mint a user token")
        monkeypatch.setattr(Client, "mint_jwt", refuse)
        api = FakeApi({ADD_PATH: [(200, {"invite_sent": True})]})
        out = json.loads(invite(api, "--email", "p@example.com").stdout)[0]
        assert out["outcome"] == "invite_sent" and "user credentials" in out["note"]
        assert api.to(INVITE_PATH) == []

    def test_other_step1_failure_is_noted_and_add_still_runs(self, creds):
        api = FakeApi({INVITE_PATH: [(403, {"error": "domain registered recently"})],
                       ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        out = json.loads(invite(api, "--email", "p@new-domain.example").stdout)[0]
        assert (out["outcome"], out["account_created"]) == ("added", False)

    def test_other_step1_failure_with_invite_sent_quotes_the_error(self, creds):
        api = FakeApi({INVITE_PATH: [(403, {"error": "domain registered recently"})],
                       ADD_PATH: [(200, {"invite_sent": True})]})
        out = json.loads(invite(api, "--email", "p@new-domain.example").stdout)[0]
        assert out["outcome"] == "invite_sent" and "registered recently" in out["note"]

    def test_already_member_says_the_role_was_not_applied(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {"exists": True})], ADD_PATH: [(200, {"success": True})]})
        out = json.loads(invite(api, "--email", "m@example.com", "--role", "Viewer").stdout)[0]
        assert (out["outcome"], out["role"]) == ("already_member", None)
        assert "not applied" in out["note"] and "user permissions set-role" in out["note"]

    def test_step2_failure_among_several_is_reported_and_the_rest_go_on(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})],
                       ADD_PATH: [(200, {"success": True, "role": "Basic"}),
                                  (400, {"error": "bad request"}),
                                  (200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "a@example.com,b@example.com", "--email", "c@example.com")
        assert result.exit_code == 1
        assert [r["email"] for r in json.loads(result.stdout)] == ["a@example.com", "c@example.com"]
        assert "b@example.com" in result.stderr and "bad request" in result.stderr
        assert len(api.to(ADD_PATH)) == 3

    def test_a_refusal_to_add_stops_the_batch_before_more_accounts_are_created(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(403, {"error": "no permission"})]})
        result = invite(api, "--email", "a@example.com,b@example.com,c@example.com")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == []
        assert len(api.to(INVITE_PATH)) == 1 and len(api.to(ADD_PATH)) == 1
        assert "account was created" in result.stderr
        assert "b@example.com, c@example.com" in result.stderr

    def test_a_transient_mint_error_is_retried_on_the_next_email(self, creds, monkeypatch):
        calls = []

        def flaky(self, **k):
            calls.append(k)
            if len(calls) == 1:
                raise AuthenticationError("Failed to get JWT: timed out")
            return "userjwt"
        monkeypatch.setattr(Client, "mint_jwt", flaky)
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        out = json.loads(invite(api, "--email", "a@example.com,b@example.com").stdout)
        assert [(r["email"], r["account_created"]) for r in out] == [("a@example.com", False), ("b@example.com", True)]
        assert len(api.to(INVITE_PATH)) == 1

    def test_user_token_is_renewed_in_a_long_batch(self, creds, monkeypatch):
        minted = []
        monkeypatch.setattr(Client, "mint_jwt", lambda self, **k: minted.append(k) or "userjwt")
        monkeypatch.setattr("limacharlie.sdk.users._USER_JWT_TTL_SECONDS", -1)
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        invite(api, "--email", "a@example.com,b@example.com,c@example.com")
        assert len(minted) == 3

    def test_all_failing_still_prints_an_empty_list(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(400, {"error": "bad"})]})
        result = invite(api, "--email", "a@example.com")
        assert result.exit_code == 1 and json.loads(result.stdout) == []

    def test_network_failure_on_step1_does_not_block_the_add(self, creds):
        api = FakeApi({INVITE_PATH: [("conn", None)], ADD_PATH: [(200, {"invite_sent": True})]})
        result = invite(api, "--email", "a@example.com")
        assert result.exit_code == 0, result.stderr
        out = json.loads(result.stdout)[0]
        assert out["outcome"] == "invite_sent" and "connection reset" in out["note"]

    def test_network_failure_on_step2_is_reported_and_keeps_earlier_results(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})],
                       ADD_PATH: [(200, {"success": True, "role": "Basic"}), ("conn", None),
                                  (200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "a@example.com,b@example.com,c@example.com")
        assert result.exit_code == 1
        assert [r["email"] for r in json.loads(result.stdout)] == ["a@example.com", "c@example.com"]
        assert "b@example.com" in result.stderr and "account was created" in result.stderr

    def test_gateway_timeout_is_not_replayed_for_the_account_creation_or_the_add(self, creds):
        api = FakeApi({INVITE_PATH: [(504, {"error": "timeout"})], ADD_PATH: [(504, {"error": "timeout"})]})
        result = invite(api, "--email", "a@example.com")
        assert result.exit_code == 1
        assert len(api.to(INVITE_PATH)) == 1 and len(api.to(ADD_PATH)) == 1

    def test_a_non_object_answer_to_the_add_is_an_error_for_that_email(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, None), (200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "a@example.com,b@example.com")
        assert result.exit_code == 1
        assert [r["email"] for r in json.loads(result.stdout)] == ["b@example.com"]
        assert "Unexpected answer" in result.stderr

    def test_a_non_json_200_is_not_an_account_creation(self, creds):
        api = FakeApi({INVITE_PATH: [("html", None)], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        out = json.loads(invite(api, "--email", "a@example.com").stdout)[0]
        assert out["outcome"] == "added" and out["account_created"] is False

    def test_a_non_json_200_to_the_add_is_an_error(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [("html", None)]})
        result = invite(api, "--email", "a@example.com")
        assert result.exit_code == 1 and "not JSON" in result.stderr and json.loads(result.stdout) == []

    def test_a_truncated_response_does_not_abort_the_batch(self, creds):
        api = FakeApi({INVITE_PATH: [("trunc", None), (200, {}), (200, {})],
                       ADD_PATH: [(200, {"success": True, "role": "Basic"}), ("trunc", None),
                                  (200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "a@example.com,b@example.com,c@example.com")
        assert result.exit_code == 1
        assert [r["email"] for r in json.loads(result.stdout)] == ["a@example.com", "c@example.com"]
        assert len(api.to(ADD_PATH)) == 3

    def test_a_transient_org_token_failure_does_not_stop_the_batch(self, creds, monkeypatch):
        real = Organization.add_user
        calls = []

        def add_user(self, *a, **k):
            calls.append(1)
            if len(calls) == 1:
                # What the client raises when the org token cannot be fetched.
                raise AuthenticationError("Failed to get JWT: timed out")
            return real(self, *a, **k)
        monkeypatch.setattr(Organization, "add_user", add_user)
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "a@example.com,b@example.com")
        assert result.exit_code == 1 and "Stopping" not in result.stderr
        assert [r["email"] for r in json.loads(result.stdout)] == ["b@example.com"]

    def test_a_rate_limited_mint_is_retried_not_cached(self, creds, monkeypatch):
        calls = []

        def mint(self, **k):
            calls.append(1)
            if len(calls) == 1:
                raise AuthenticationError("Failed to get JWT: slow down", code=429)
            return "userjwt"
        monkeypatch.setattr(Client, "mint_jwt", mint)
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"}), (200, {"success": True, "role": "Basic"})]})
        out = json.loads(invite(api, "--email", "a@example.com,b@example.com").stdout)
        assert [r["account_created"] for r in out] == [False, True]

    def test_a_malformed_org_id_means_no_account_is_created(self, creds, monkeypatch):
        monkeypatch.setenv("LC_OID", "not-a-uuid")
        api = FakeApi({})
        result = invite(api, "--email", "a@example.com,b@example.com")
        assert result.exit_code == 1 and "valid organization ID" in result.stderr
        assert api.requests == []

    def test_no_organization_means_no_account_is_created(self, creds, monkeypatch):
        monkeypatch.delenv("LC_OID")
        api = FakeApi({})
        result = invite(api, "--email", "a@example.com,b@example.com")
        assert result.exit_code == 1 and "organization ID is required" in result.stderr
        assert api.requests == []

    def test_file_with_a_bom_is_read(self, creds, tmp_path):
        f = tmp_path / "emails.txt"
        f.write_bytes("\ufeff# team\na@example.com\n".encode("utf-8"))
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--file", str(f))
        assert [r["email"] for r in json.loads(result.stdout)] == ["a@example.com"]

    def test_file_that_is_not_utf8_is_a_usage_error(self, creds, tmp_path):
        f = tmp_path / "emails.txt"
        f.write_bytes("caf\xe9@example.com\n".encode("latin-1"))
        api = FakeApi({})
        result = invite(api, "--file", str(f))
        assert result.exit_code == 2 and "not UTF-8" in result.stderr and api.requests == []

    @pytest.mark.parametrize("bad", ["a@@example.com", "a@", "@example.com", "a b@example.com", "a\t@example.com"])
    def test_malformed_addresses_are_refused(self, creds, bad):
        api = FakeApi({})
        result = invite(api, "--email", bad)
        assert result.exit_code == 2 and api.requests == []

    def test_user_token_is_minted_once_for_a_batch(self, creds, monkeypatch):
        minted = []
        monkeypatch.setattr(Client, "mint_jwt", lambda self, **k: minted.append(k) or "userjwt")
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        invite(api, "--email", "a@example.com,b@example.com,c@example.com")
        assert minted == [{"oid": "-"}]

    def test_file_is_parsed_and_merged_with_email_without_duplicates(self, creds, tmp_path):
        f = tmp_path / "emails.txt"
        f.write_text("# team\nfile1@example.com\n\n  file2@example.com  \nA@example.com\n")
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Basic"})]})
        result = invite(api, "--email", "a@example.com", "--file", str(f))
        assert result.exit_code == 0, result.stderr
        assert [r["email"] for r in json.loads(result.stdout)] == ["a@example.com", "file1@example.com", "file2@example.com"]

    def test_requires_an_email_or_file(self, creds):
        api = FakeApi({})
        result = invite(api)
        assert result.exit_code != 0 and "at least one email" in result.stderr.lower()
        assert api.requests == []

    def test_empty_file_is_refused(self, creds, tmp_path):
        f = tmp_path / "empty.txt"
        f.write_text("# nobody\n\n")
        result = invite(FakeApi({}), "--file", str(f))
        assert result.exit_code != 0 and "at least one email" in result.stderr.lower()

    def test_malformed_email_is_refused_before_any_call(self, creds):
        api = FakeApi({})
        result = invite(api, "--email", "ok@example.com,not-an-email")
        assert result.exit_code != 0 and "not-an-email" in result.stderr
        assert api.requests == []

    def test_unknown_role_is_refused(self, creds):
        result = invite(FakeApi({}), "--email", "a@example.com", "--role", "Superuser")
        assert result.exit_code != 0


class TestGroupMemberAdd:
    def test_account_is_created_then_member_added_with_invite_missing(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], GROUP_PATH: [(200, {"data": {}, "success": True})]})
        result = run(["--output", "json", "group", "member-add", "--gid", "gid-1", "--email", "n@example.com"], api)
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == {
            "email": "n@example.com", "outcome": "added", "account_created": True,
            "sso_required": False, "role": None,
        }
        assert FakeApi.form(api.to(GROUP_PATH)[0]) == {"member_email": "n@example.com", "invite_missing": "true"}

    def test_invite_sent_is_read_from_the_data_wrapper(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {"sso_required": True})],
                       GROUP_PATH: [(200, {"data": {"invite_sent": True}, "success": True})]})
        result = run(["--output", "json", "group", "member-add", "--gid", "gid-1", "--email", "n@sso.example"], api)
        out = json.loads(result.stdout)
        assert (out["outcome"], out["sso_required"]) == ("invite_sent", True)
        assert "SSO" in out["note"]

    def test_group_add_failure_is_an_error(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], GROUP_PATH: [(400, {"error": "Not in group owners. "})]})
        result = run(["group", "member-add", "--gid", "gid-1", "--email", "n@example.com"], api)
        assert result.exit_code != 0
        assert len(api.to(GROUP_PATH)) == 1 and "Not in group owners" in str(result.exception)
        assert "account was created" in result.stderr

    def test_a_malformed_email_is_refused_before_any_call(self, creds):
        api = FakeApi({})
        result = run(["group", "member-add", "--gid", "gid-1", "--email", " "], api)
        assert result.exit_code != 0 and api.requests == []


class TestSdkInvite:
    def test_unknown_role_is_refused_before_the_account_is_created(self, creds):
        api = FakeApi({})
        with patch("limacharlie.client.urlopen", api):
            with pytest.raises(ValidationError, match="Unknown role"):
                Users(Organization(Client())).invite("a@example.com", role="Superuser")
        assert api.requests == []

    def test_role_is_matched_case_insensitively(self, creds):
        api = FakeApi({INVITE_PATH: [(200, {})], ADD_PATH: [(200, {"success": True, "role": "Viewer"})]})
        with patch("limacharlie.client.urlopen", api):
            result = Users(Organization(Client())).invite("a@example.com", role="viewer")
        assert result["role"] == "Viewer"
        assert FakeApi.form(api.to(ADD_PATH)[0])["role"] == "Viewer"
