"""``user permissions add`` and ``set-role``: several permissions, and the loss warning, over mocked HTTP."""

import http.client
import io
import json
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.client import Client
from limacharlie.errors import PermissionDeniedError

OID = "11111111-2222-3333-4444-555555555555"
USER = "user@example.com"
LIST = ("GET", f"/v1/orgs/{OID}/users/permissions")
ADD = ("POST", f"/v1/orgs/{OID}/users/permissions")
ROLE = ("PUT", f"/v1/orgs/{OID}/users/role")
OPERATOR = ["org.get", "sensor.list", "sensor.task"]


class _Resp(io.BytesIO):
    def getheaders(self):
        return []


class FakeApi:
    """Answers by (method, path); each route has a queue of exceptions or (status, body)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls = []

    def __call__(self, request, timeout=None, context=None):
        route = (request.get_method(), request.full_url.split("api.limacharlie.io", 1)[1].split("?")[0])
        form = {k: v[0] for k, v in parse_qs((request.data or b"").decode()).items()}
        self.calls.append((route, form))
        answer = self.routes[route].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, body = answer
        raw = json.dumps(body).encode()
        if status == 200:
            return _Resp(raw)
        raise HTTPError(request.full_url, status, "err", Message(), io.BytesIO(raw))


@pytest.fixture(autouse=True)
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


def run(api, *args, flags=("--output", "json")):
    with patch("limacharlie.client.urlopen", api):
        return CliRunner(mix_stderr=False).invoke(cli, [*flags, "user", "permissions", *args])


def role_ok(perms=OPERATOR):
    return (200, {"success": True, "role": "Operator", "permissions": perms})


def perms_of(users):
    return (200, {"user_permissions": users})


class TestSetRole:
    def set_role(self, listed, answer, **kwargs):
        api = FakeApi({LIST: [listed], ROLE: [answer]})
        return api, run(api, "set-role", "--email", USER, "--role", "Operator", **kwargs)

    def test_names_exactly_what_was_lost(self):
        api, result = self.set_role(
            perms_of({USER: [*OPERATOR, "workflow.set", "workflow.get"], "other@example.com": ["billing.ctrl"]}),
            role_ok(),
        )
        assert result.exit_code == 0
        assert [route for route, _ in api.calls] == [LIST, ROLE]
        assert api.calls[1][1] == {"email": USER, "role": "Operator"}
        assert "lost 2 permissions that the role Operator does not include: workflow.get, workflow.set\n" in result.stderr
        assert f"user permissions add --email {USER} --permission workflow.get,workflow.set\n" in result.stderr
        assert "billing.ctrl" not in result.stderr

    @pytest.mark.parametrize("listed", [
        perms_of({USER: [*OPERATOR, "workflow.get"]}),
        perms_of({USER: OPERATOR}),
        (500, {"error": "boom"}),
    ])
    def test_stdout_is_the_same_whatever_the_warning(self, listed):
        _, result = self.set_role(listed, role_ok())
        first, rest = result.stdout.split("\n", 1)
        assert first == f"Role 'Operator' set for '{USER}'."
        assert json.loads(rest) == role_ok()[1]

    @pytest.mark.parametrize("users", [{USER: ["org.get"]}, {USER: None}, {}, None])
    def test_no_warning_when_nothing_is_lost(self, users):
        _, result = self.set_role(perms_of(users), role_ok())
        assert result.exit_code == 0
        assert result.stderr == ""

    def test_the_email_case_does_not_matter(self):
        _, result = self.set_role(perms_of({"User@Example.com": ["workflow.get"]}), role_ok())
        assert "lost 1 permission that the role Operator does not include: workflow.get\n" in result.stderr

    def test_quiet_still_warns(self):
        _, result = self.set_role(perms_of({USER: ["workflow.get"]}), role_ok(), flags=("--quiet",))
        assert result.stdout == ""
        assert "workflow.get" in result.stderr

    @pytest.mark.parametrize("failure", [
        (500, {"error": "boom"}), URLError("reset"), http.client.IncompleteRead(b"{"),
    ])
    def test_the_role_is_set_when_the_read_fails(self, failure):
        api, result = self.set_role(failure, role_ok())
        assert result.exit_code == 0
        assert api.calls[-1][0] == ROLE
        assert "could not be read" in result.stderr

    @pytest.mark.parametrize("failure", [(500, {"error": "boom"}), URLError("reset"), KeyboardInterrupt()])
    def test_an_unclear_failure_keeps_the_old_list(self, failure):
        _, result = self.set_role(perms_of({USER: ["workflow.set", "org.get"]}), failure)
        assert result.exit_code != 0
        assert "Before this command: org.get, workflow.set\n" in result.stderr
        assert result.stdout == ""

    def test_an_answer_without_a_list_keeps_the_old_list(self):
        _, result = self.set_role(perms_of({USER: ["workflow.set"]}), (200, {"success": True}))
        assert result.exit_code == 0
        assert "Before this command: workflow.set\n" in result.stderr

    def test_a_refusal_changed_nothing_so_nothing_is_listed(self):
        _, result = self.set_role(perms_of({USER: ["workflow.set"]}), (403, {"error": "no"}))
        assert isinstance(result.exception, PermissionDeniedError)
        assert "workflow.set" not in result.stderr


class TestAdd:
    def add(self, answers, *args):
        api = FakeApi({ADD: answers})
        return api, run(api, "add", "--email", USER, *args)

    def test_one_permission_prints_what_it_always_did(self):
        api, result = self.add([(200, {"success": True})], "--permission", "dr.set")
        assert result.exit_code == 0
        assert api.calls == [(ADD, {"email": USER, "perm": "dr.set"})]
        first, rest = result.stdout.split("\n", 1)
        assert first == f"Permission 'dr.set' granted to '{USER}'."
        assert json.loads(rest) == {"success": True}

    def test_commas_and_repeats_are_granted_once_each_in_order(self):
        api, result = self.add(
            [(200, {"success": True})] * 3, "--permission", "c.get, a.get,,c.get", "--permission", "b.get",
        )
        assert result.exit_code == 0
        assert [form["perm"] for _, form in api.calls] == ["c.get", "a.get", "b.get"]

    def test_a_failure_says_what_was_granted_and_what_was_not(self):
        api, result = self.add(
            [(200, {"success": True}), (400, {"error": "unknown permission"})], "--permission", "a.get,nope,b.get,c.get",
        )
        assert result.exit_code != 0
        assert len(api.calls) == 2
        assert "Failed on 'nope'" in result.stderr
        assert "Granted: a.get\n" in result.stderr
        assert "Not tried: b.get, c.get\n" in result.stderr

    def test_only_blanks_is_a_usage_error(self):
        api, result = self.add([], "--permission", " , ")
        assert result.exit_code == 2
        assert api.calls == []
        assert "at least one permission" in result.stderr


def test_the_help_does_not_promise_everything_to_owner():
    result = CliRunner().invoke(cli, ["user", "permissions", "set-role", "--ai-help"])
    assert "Full access" not in result.output
    assert "opt-in" in result.output
