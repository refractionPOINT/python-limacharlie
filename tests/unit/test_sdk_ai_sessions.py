"""Tests for AI.start_session in limacharlie.sdk.ai."""

import json
from unittest.mock import MagicMock, patch, call

import pytest

from limacharlie.sdk.ai import AI, _AI_SESSIONS_URL


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_org():
    org = MagicMock()
    org.oid = "test-oid"
    org.client = MagicMock()
    org.client._api_key = "test-api-key"
    org.client._oid = "test-oid"
    # Org-scoped credentials by default: no user id.  (Without this the
    # MagicMock would auto-vivify a truthy _uid and leak an X-LC-UID
    # header into every request.)
    org.client._uid = None
    # ai-sessions host is resolved per-org from orgs/{oid}/url; return the
    # production host so the resolved alt_root matches _AI_SESSIONS_URL.
    org.get_urls.return_value = {"ai": "ai.limacharlie.io"}
    return org


@pytest.fixture
def ai(mock_org):
    return AI(mock_org)


def _make_hive_record(data):
    """Return a mock HiveRecord with the given data dict."""
    record = MagicMock()
    record.data = data
    return record


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestStartSessionBasic:
    """Minimal definition with inline credentials (no hive://secret/ refs)."""

    def test_sends_correct_request(self, ai, mock_org):
        defn = {
            "prompt": "Analyze this event",
            "anthropic_secret": "sk-ant-literal",
            "lc_api_key_secret": "lc-key-literal",
            "model": "claude-sonnet-4-6",
            "max_turns": 10,
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {
                "session_id": "sess-123",
                "status": "pending",
            }

            result = ai.start_session("my-agent")

        # Verify hive was queried for the ai_agent record.
        MockHive.assert_called_with(mock_org, "ai_agent")
        hive_instance.get.assert_called_with("my-agent")

        # Verify the POST call.
        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("POST", "v1/api/sessions")
        assert call_args[1]["content_type"] == "application/json"
        assert call_args[1]["is_no_auth"] is True
        assert call_args[1]["alt_root"] == _AI_SESSIONS_URL
        assert call_args[1]["extra_headers"]["Authorization"] == "Bearer test-api-key"
        assert call_args[1]["extra_headers"]["X-LC-OID"] == "test-oid"

        body = json.loads(call_args[1]["raw_body"])
        assert body["prompt"] == "Analyze this event"
        assert body["anthropic_key"] == "sk-ant-literal"
        assert body["lc_api_key"] == "lc-key-literal"
        assert body["trigger_source"] == "cli"
        assert body["profile"]["model"] == "claude-sonnet-4-6"
        assert body["profile"]["max_turns"] == 10

        assert result == {"session_id": "sess-123", "status": "pending"}


class TestOrgRequestUidHeader:
    """X-LC-UID is forwarded for User API Keys so jwt.limacharlie.io
    can resolve a user-scoped key against the requested org."""

    def _start(self, ai, mock_org):
        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(
                {"prompt": "p", "anthropic_secret": "sk", "lc_api_key_secret": "k"}
            )
            mock_org.client.request.return_value = {"session_id": "s1"}
            ai.start_session("agent")
        return mock_org.client.request.call_args[1]["extra_headers"]

    def test_org_scoped_key_omits_uid_header(self, ai, mock_org):
        # mock_org defaults to _uid = None (org-scoped).
        headers = self._start(ai, mock_org)
        assert headers["X-LC-OID"] == "test-oid"
        assert "X-LC-UID" not in headers

    def test_user_scoped_key_sends_uid_header(self, ai, mock_org):
        mock_org.client._uid = "user-123"
        headers = self._start(ai, mock_org)
        assert headers["X-LC-OID"] == "test-oid"
        assert headers["X-LC-UID"] == "user-123"
        assert headers["Authorization"] == "Bearer test-api-key"

    def test_org_request_path_forwards_uid(self, ai, mock_org):
        # The same identity headers must reach the org session
        # management endpoints (list/get/terminate), not just
        # start-session.
        mock_org.client._uid = "user-123"
        mock_org.client.request.return_value = {"session": {}}
        ai.get_session("sess-1")
        headers = mock_org.client.request.call_args[1]["extra_headers"]
        assert headers["X-LC-OID"] == "test-oid"
        assert headers["X-LC-UID"] == "user-123"

    def test_org_request_omits_uid_when_org_scoped(self, ai, mock_org):
        mock_org.client.request.return_value = {"session": {}}
        ai.get_session("sess-1")
        headers = mock_org.client.request.call_args[1]["extra_headers"]
        assert "X-LC-UID" not in headers


class TestStartSessionSecretResolution:
    """Credentials that use hive://secret/ references get resolved."""

    def test_resolves_secrets(self, ai, mock_org):
        defn = {
            "prompt": "investigate",
            "anthropic_secret": "hive://secret/anthropic-key",
            "lc_api_key_secret": "hive://secret/lc-key",
            "lc_uid_secret": "hive://secret/lc-uid",
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance

            def get_side_effect(name):
                records = {
                    "my-agent": _make_hive_record(defn),
                    "anthropic-key": _make_hive_record({"secret": "sk-resolved"}),
                    "lc-key": _make_hive_record({"secret": "lc-resolved"}),
                    "lc-uid": _make_hive_record({"secret": "uid-resolved"}),
                }
                return records[name]

            hive_instance.get.side_effect = get_side_effect
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("my-agent")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body["anthropic_key"] == "sk-resolved"
        assert body["lc_api_key"] == "lc-resolved"
        assert body["lc_uid"] == "uid-resolved"


class TestStartSessionLcApiKeyFallback:
    """When lc_api_key_secret is not in the definition, falls back to client key."""

    def test_uses_client_api_key(self, ai, mock_org):
        defn = {
            "prompt": "analyze",
            "anthropic_secret": "sk-ant",
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("agent")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body["lc_api_key"] == "test-api-key"


class TestStartSessionOverrides:
    """Prompt and name can be overridden from CLI parameters."""

    def test_overrides_prompt_and_name(self, ai, mock_org):
        defn = {
            "prompt": "original prompt",
            "name": "original name",
            "anthropic_secret": "sk-ant",
            "lc_api_key_secret": "lc-key",
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("agent", prompt="override prompt",
                             name="override name", idempotent_key="dedup-1")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body["prompt"] == "override prompt"
        assert body["name"] == "override name"
        assert body["idempotent_key"] == "dedup-1"


class TestStartSessionData:
    """Data dict is appended to prompt as JSON."""

    def test_appends_data_to_prompt(self, ai, mock_org):
        defn = {
            "prompt": "Investigate the alert",
            "anthropic_secret": "sk-ant",
            "lc_api_key_secret": "lc-key",
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("agent", data={"hostname": "srv-01", "alert_id": "abc-123"})

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body["prompt"].startswith("Investigate the alert\n\nEvent data:\n```yaml\n")
        assert body["prompt"].endswith("\n```")
        import yaml
        embedded = yaml.safe_load(body["prompt"].split("```yaml\n", 1)[1].rsplit("\n```", 1)[0])
        assert embedded == {"hostname": "srv-01", "alert_id": "abc-123"}

    def test_no_data_leaves_prompt_unchanged(self, ai, mock_org):
        defn = {
            "prompt": "Investigate the alert",
            "anthropic_secret": "sk-ant",
            "lc_api_key_secret": "lc-key",
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("agent")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body["prompt"] == "Investigate the alert"


class TestStartSessionMCPServers:
    """MCP server configs have their secrets resolved."""

    def test_resolves_mcp_server_secrets(self, ai, mock_org):
        defn = {
            "prompt": "do things",
            "anthropic_secret": "sk-ant",
            "lc_api_key_secret": "lc-key",
            "mcp_servers": {
                "github": {
                    "type": "http",
                    "url": "https://api.github.com",
                    "headers": {
                        "Authorization": "hive://secret/gh-token",
                        "Accept": "application/json",
                    },
                },
                "local": {
                    "type": "stdio",
                    "command": "/usr/bin/tool",
                    "env": {
                        "API_KEY": "hive://secret/tool-key",
                        "DEBUG": "false",
                    },
                },
            },
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance

            def get_side_effect(name):
                records = {
                    "agent": _make_hive_record(defn),
                    "gh-token": _make_hive_record({"secret": "ghp_resolved"}),
                    "tool-key": _make_hive_record({"secret": "tool-resolved"}),
                }
                return records[name]

            hive_instance.get.side_effect = get_side_effect
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("agent")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        mcp = body["profile"]["mcp_servers"]
        assert mcp["github"]["headers"]["Authorization"] == "ghp_resolved"
        assert mcp["github"]["headers"]["Accept"] == "application/json"
        assert mcp["local"]["env"]["API_KEY"] == "tool-resolved"
        assert mcp["local"]["env"]["DEBUG"] == "false"


class TestStartSessionEnvironmentSecrets:
    """Environment map values with hive://secret/ are resolved."""

    def test_resolves_environment_secrets(self, ai, mock_org):
        defn = {
            "prompt": "go",
            "anthropic_secret": "sk-ant",
            "lc_api_key_secret": "lc-key",
            "environment": {
                "EXTERNAL_KEY": "hive://secret/ext-key",
                "PLAIN": "plain-value",
            },
        }

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance

            def get_side_effect(name):
                records = {
                    "agent": _make_hive_record(defn),
                    "ext-key": _make_hive_record({"secret": "ext-resolved"}),
                }
                return records[name]

            hive_instance.get.side_effect = get_side_effect
            mock_org.client.request.return_value = {"session_id": "s1"}

            ai.start_session("agent")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body["profile"]["environment"]["EXTERNAL_KEY"] == "ext-resolved"
        assert body["profile"]["environment"]["PLAIN"] == "plain-value"


# ---------------------------------------------------------------------------
# Profile field overrides (template-on-top-of-hive-record semantics)
# ---------------------------------------------------------------------------

def _minimal_defn(**extra):
    """A hive record with just enough to pass validation."""
    base = {
        "prompt": "template prompt",
        "anthropic_secret": "sk-template",
        "lc_api_key_secret": "lc-template",
    }
    base.update(extra)
    return base


def _run_start(ai, mock_org, defn, extra_records=None, **kwargs):
    """Run start_session with a stubbed hive and return the posted body."""
    records = {"agent": _make_hive_record(defn)}
    if extra_records:
        for name, data in extra_records.items():
            records[name] = _make_hive_record(data)

    with patch("limacharlie.sdk.hive.Hive") as MockHive:
        hive_instance = MagicMock()
        MockHive.return_value = hive_instance
        hive_instance.get.side_effect = lambda n: records[n]
        mock_org.client.request.return_value = {"session_id": "s1"}
        ai.start_session("agent", **kwargs)

    return json.loads(mock_org.client.request.call_args[1]["raw_body"])


class TestStartSessionScalarOverrides:
    """Individual scalar overrides replace matching template fields."""

    def test_model_override_replaces_template(self, ai, mock_org):
        defn = _minimal_defn(model="claude-opus-4-6", max_turns=50)
        body = _run_start(ai, mock_org, defn, model="claude-sonnet-4-6")
        assert body["profile"]["model"] == "claude-sonnet-4-6"
        # max_turns stays from template.
        assert body["profile"]["max_turns"] == 50

    def test_max_budget_override(self, ai, mock_org):
        defn = _minimal_defn(max_budget_usd=10.0)
        body = _run_start(ai, mock_org, defn, max_budget_usd=2.5)
        assert body["profile"]["max_budget_usd"] == 2.5

    def test_max_turns_override(self, ai, mock_org):
        defn = _minimal_defn(max_turns=100)
        body = _run_start(ai, mock_org, defn, max_turns=5)
        assert body["profile"]["max_turns"] == 5

    def test_task_budget_tokens_override(self, ai, mock_org):
        defn = _minimal_defn()
        body = _run_start(ai, mock_org, defn, task_budget_tokens=50000)
        assert body["profile"]["task_budget_tokens"] == 50000

    def test_ttl_seconds_override(self, ai, mock_org):
        defn = _minimal_defn(ttl_seconds=3600)
        body = _run_start(ai, mock_org, defn, ttl_seconds=60)
        assert body["profile"]["ttl_seconds"] == 60

    def test_permission_mode_override(self, ai, mock_org):
        defn = _minimal_defn(permission_mode="plan")
        body = _run_start(ai, mock_org, defn, permission_mode="acceptEdits")
        assert body["profile"]["permission_mode"] == "acceptEdits"

    def test_one_shot_forced_on(self, ai, mock_org):
        defn = _minimal_defn(one_shot=False)
        body = _run_start(ai, mock_org, defn, one_shot=True)
        assert body["profile"]["one_shot"] is True

    def test_one_shot_forced_off(self, ai, mock_org):
        defn = _minimal_defn(one_shot=True)
        body = _run_start(ai, mock_org, defn, one_shot=False)
        assert body["profile"]["one_shot"] is False

    def test_none_overrides_keep_template(self, ai, mock_org):
        """Passing no overrides leaves every template field intact."""
        defn = _minimal_defn(
            model="claude-opus-4-6",
            max_turns=10,
            max_budget_usd=5.0,
            permission_mode="plan",
            one_shot=True,
            ttl_seconds=120,
        )
        body = _run_start(ai, mock_org, defn)
        p = body["profile"]
        assert p["model"] == "claude-opus-4-6"
        assert p["max_turns"] == 10
        assert p["max_budget_usd"] == 5.0
        assert p["permission_mode"] == "plan"
        assert p["one_shot"] is True
        assert p["ttl_seconds"] == 120


class TestStartSessionListOverrides:
    """List fields replace (not merge) when overridden."""

    def test_allowed_tools_replaces(self, ai, mock_org):
        defn = _minimal_defn(allowed_tools=["Read", "Grep", "Bash", "Write"])
        body = _run_start(ai, mock_org, defn, allowed_tools=["Read"])
        assert body["profile"]["allowed_tools"] == ["Read"]

    def test_denied_tools_replaces(self, ai, mock_org):
        defn = _minimal_defn(denied_tools=["Bash"])
        body = _run_start(ai, mock_org, defn, denied_tools=["Bash", "Write"])
        assert body["profile"]["denied_tools"] == ["Bash", "Write"]

    def test_plugins_replaces(self, ai, mock_org):
        defn = _minimal_defn(plugins=["lc-essentials"])
        body = _run_start(ai, mock_org, defn,
                          plugins=["lc-essentials", "lc-advanced-skills"])
        assert body["profile"]["plugins"] == ["lc-essentials", "lc-advanced-skills"]

    def test_empty_list_override_replaces_with_empty(self, ai, mock_org):
        """Passing [] is distinct from not passing anything.

        An explicit empty list means "clear the template value"; None
        means "keep it".  This matches the CLI semantic where the flag
        defaults to None until the user supplies it.
        """
        defn = _minimal_defn(allowed_tools=["Read", "Bash"])
        body = _run_start(ai, mock_org, defn, allowed_tools=[])
        assert body["profile"]["allowed_tools"] == []


class TestStartSessionEnvironmentOverride:
    """Environment MERGES template + overrides, override wins on collisions."""

    def test_env_override_adds_new_keys(self, ai, mock_org):
        defn = _minimal_defn(environment={"BASE": "base-value"})
        body = _run_start(ai, mock_org, defn,
                          environment={"EXTRA": "extra-value"})
        env = body["profile"]["environment"]
        assert env["BASE"] == "base-value"
        assert env["EXTRA"] == "extra-value"

    def test_env_override_wins_on_collision(self, ai, mock_org):
        defn = _minimal_defn(environment={"SHARED": "from-template"})
        body = _run_start(ai, mock_org, defn,
                          environment={"SHARED": "from-cli"})
        assert body["profile"]["environment"]["SHARED"] == "from-cli"

    def test_env_override_secrets_resolve(self, ai, mock_org):
        defn = _minimal_defn(environment={"TEMPLATE_SECRET": "hive://secret/t-key"})
        body = _run_start(
            ai, mock_org, defn,
            environment={"OVERRIDE_SECRET": "hive://secret/o-key"},
            extra_records={
                "t-key": {"secret": "template-resolved"},
                "o-key": {"secret": "override-resolved"},
            },
        )
        env = body["profile"]["environment"]
        assert env["TEMPLATE_SECRET"] == "template-resolved"
        assert env["OVERRIDE_SECRET"] == "override-resolved"

    def test_env_override_without_template_env(self, ai, mock_org):
        defn = _minimal_defn()
        body = _run_start(ai, mock_org, defn,
                          environment={"NEW": "value"})
        assert body["profile"]["environment"] == {"NEW": "value"}


class TestStartSessionCredentialOverrides:
    """anthropic_key / lc_api_key / lc_uid overrides bypass the hive defaults."""

    def test_anthropic_key_literal_override(self, ai, mock_org):
        defn = _minimal_defn(anthropic_secret="sk-from-template")
        body = _run_start(ai, mock_org, defn, anthropic_key="sk-override")
        assert body["anthropic_key"] == "sk-override"

    def test_anthropic_key_secret_ref_override(self, ai, mock_org):
        defn = _minimal_defn(anthropic_secret="sk-from-template")
        body = _run_start(
            ai, mock_org, defn,
            anthropic_key="hive://secret/different-key",
            extra_records={"different-key": {"secret": "sk-resolved-via-override"}},
        )
        assert body["anthropic_key"] == "sk-resolved-via-override"

    def test_lc_api_key_override(self, ai, mock_org):
        defn = _minimal_defn(lc_api_key_secret="template-lc")
        body = _run_start(ai, mock_org, defn, lc_api_key="override-lc")
        assert body["lc_api_key"] == "override-lc"

    def test_lc_uid_override(self, ai, mock_org):
        defn = _minimal_defn()
        body = _run_start(ai, mock_org, defn, lc_uid="override-uid")
        assert body["lc_uid"] == "override-uid"


# ---------------------------------------------------------------------------
# CLI surface: parsing helpers and Click registration
# ---------------------------------------------------------------------------

class TestCliOverrideParsing:

    def test_split_csv_none_passthrough(self):
        from limacharlie.commands.ai import _split_csv
        assert _split_csv(None) is None

    def test_split_csv_splits_and_strips(self):
        from limacharlie.commands.ai import _split_csv
        assert _split_csv("a, b ,c,") == ["a", "b", "c"]

    def test_split_csv_empty_string_yields_empty_list(self):
        """Explicit empty value (-t '') clears the template list."""
        from limacharlie.commands.ai import _split_csv
        assert _split_csv("") == []

    def test_parse_env_kv_empty_tuple_returns_none(self):
        from limacharlie.commands.ai import _parse_env_kv
        assert _parse_env_kv(()) is None

    def test_parse_env_kv_builds_dict(self):
        from limacharlie.commands.ai import _parse_env_kv
        assert _parse_env_kv(("FOO=bar", "BAZ=qux")) == {"FOO": "bar", "BAZ": "qux"}

    def test_parse_env_kv_preserves_value_equals(self):
        """Only the first '=' splits; later ones stay in the value."""
        from limacharlie.commands.ai import _parse_env_kv
        assert _parse_env_kv(("URL=https://x?a=1",)) == {"URL": "https://x?a=1"}

    def test_parse_env_kv_rejects_bare_value(self):
        import click
        from limacharlie.commands.ai import _parse_env_kv
        with pytest.raises(click.BadParameter):
            _parse_env_kv(("no-equals-here",))

    def test_parse_env_kv_rejects_empty_key(self):
        import click
        from limacharlie.commands.ai import _parse_env_kv
        with pytest.raises(click.BadParameter):
            _parse_env_kv(("=bare",))


class TestStartSessionCliHelp:
    """The Click command exposes every override flag in --help output."""

    def test_help_lists_every_override(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        result = runner.invoke(cli, ["ai", "start-session", "--help"])
        assert result.exit_code == 0, result.output
        for flag in (
            "--model", "--effort", "--max-turns", "--max-budget-usd",
            "--task-budget-tokens", "--ttl-seconds", "--one-shot",
            "--permission-mode", "--allowed-tools", "--denied-tools",
            "--plugin", "--env", "--anthropic-key", "--lc-api-key", "--lc-uid",
        ):
            assert flag in result.output, f"missing flag in help: {flag}"


# ---------------------------------------------------------------------------
# User-scoped SDK methods backing `ai chat` and `ai auth claude`
# ---------------------------------------------------------------------------

class TestUserScopedRequestShape:
    """_user_request routes through client.request with JWT auth only."""

    def test_get_omits_oid_header_and_body(self, ai, mock_org):
        mock_org.client.request.return_value = {"has_credentials": False}

        result = ai.claude_auth_status()

        assert result == {"has_credentials": False}
        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("GET", "v1/auth/claude/status")
        assert call_args[1]["alt_root"] == _AI_SESSIONS_URL
        # User-scoped routes must NOT send X-LC-OID and must use JWT auth
        # (is_no_auth is absent → client.request attaches the JWT).
        assert "extra_headers" not in call_args[1]
        assert "is_no_auth" not in call_args[1]
        assert "raw_body" not in call_args[1]

    def test_post_sets_content_type_and_body(self, ai, mock_org):
        mock_org.client.request.return_value = {"success": True}

        ai.claude_set_apikey("sk-ant-literal")

        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("POST", "v1/auth/claude/apikey")
        assert call_args[1]["content_type"] == "application/json"
        body = json.loads(call_args[1]["raw_body"])
        assert body == {"api_key": "sk-ant-literal"}


class TestClaudeAuthSDK:

    def test_register_user_sends_empty_body(self, ai, mock_org):
        mock_org.client.request.return_value = {
            "registered": True,
            "registered_at": "2026-04-18T00:00:00Z",
        }

        result = ai.register_user()

        assert result["registered"] is True
        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("POST", "v1/register")
        # Empty raw_body triggers the JSON content-type path.
        assert call_args[1]["raw_body"] == b""
        assert call_args[1]["content_type"] == "application/json"

    def test_claude_login_start(self, ai, mock_org):
        mock_org.client.request.return_value = {
            "oauth_session_id": "os-1",
            "expires_in": 300,
            "message": "Poll /auth/claude/url for the OAuth URL",
        }

        result = ai.claude_login_start()

        assert result["oauth_session_id"] == "os-1"
        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("POST", "v1/auth/claude/start")

    def test_claude_login_get_url_passes_query_param(self, ai, mock_org):
        mock_org.client.request.return_value = {
            "status": "ready",
            "url": "https://claude.ai/oauth/authorize?code=...",
        }

        result = ai.claude_login_get_url("os-1")

        assert result["status"] == "ready"
        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("GET", "v1/auth/claude/url")
        assert call_args[1]["query_params"] == {"session_id": "os-1"}

    def test_claude_login_submit_code_body(self, ai, mock_org):
        mock_org.client.request.return_value = {
            "success": True,
            "status": "completed",
        }

        ai.claude_login_submit_code("os-1", "code-abc")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body == {"session_id": "os-1", "code": "code-abc"}

    def test_claude_set_apikey_resolves_hive_secret(self, ai, mock_org):
        """A hive://secret/<name> API key is resolved before sending."""
        mock_org.client.request.return_value = {"success": True}

        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(
                {"secret": "sk-ant-resolved"},
            )

            ai.claude_set_apikey("hive://secret/anthropic")

            MockHive.assert_called_with(mock_org, "secret")
            hive_instance.get.assert_called_with("anthropic")

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body == {"api_key": "sk-ant-resolved"}

    def test_claude_logout_deletes(self, ai, mock_org):
        mock_org.client.request.return_value = {"success": True}

        ai.claude_logout()

        assert mock_org.client.request.call_args[0] == (
            "DELETE", "v1/auth/claude",
        )


class TestUserSessionManagementSDK:
    """list/get/terminate/history mirror their org counterparts but
    target the user-scoped routes."""

    # --- single-page (list_user_sessions_page) ---

    def test_list_user_sessions_page_no_filters(self, ai, mock_org):
        mock_org.client.request.return_value = {
            "sessions": [], "next_cursor": "",
        }

        ai.list_user_sessions_page()

        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("GET", "v1/sessions")
        # No qp argument when no filters were passed.
        assert "query_params" not in call_args[1] or call_args[1]["query_params"] is None

    def test_list_user_sessions_page_passes_filters(self, ai, mock_org):
        mock_org.client.request.return_value = {
            "sessions": [], "next_cursor": "",
        }

        ai.list_user_sessions_page(status="running", limit=25, cursor="c-1")

        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("GET", "v1/sessions")
        assert call_args[1]["query_params"] == {
            "status": "running", "limit": "25", "cursor": "c-1",
        }

    # --- auto-drain generator (list_user_sessions) ---

    def test_list_user_sessions_drains_cursor(self, ai, mock_org):
        mock_org.client.request.side_effect = [
            {"sessions": [{"id": "s1"}, {"id": "s2"}], "next_cursor": "c-2"},
            {"sessions": [{"id": "s3"}], "next_cursor": None},
        ]

        result = list(ai.list_user_sessions())

        assert [s["id"] for s in result] == ["s1", "s2", "s3"]
        assert mock_org.client.request.call_count == 2
        # Second request carries the cursor from the first response.
        second_qp = mock_org.client.request.call_args_list[1][1]["query_params"]
        assert second_qp == {"cursor": "c-2"}

    def test_list_user_sessions_limit_stops_iteration(self, ai, mock_org):
        # Even when the server offers a next_cursor, reaching the total
        # limit on the current page stops draining and does not issue
        # another request.
        mock_org.client.request.return_value = {
            "sessions": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
            "next_cursor": "more",
        }

        result = list(ai.list_user_sessions(limit=2))

        assert [s["id"] for s in result] == ["s1", "s2"]
        assert mock_org.client.request.call_count == 1

    def test_list_user_sessions_empty_cursor_stops(self, ai, mock_org):
        # next_cursor == "" is treated the same as None: done.
        mock_org.client.request.return_value = {
            "sessions": [{"id": "s1"}],
            "next_cursor": "",
        }

        result = list(ai.list_user_sessions())

        assert [s["id"] for s in result] == ["s1"]
        assert mock_org.client.request.call_count == 1

    def test_list_user_sessions_page_size_maps_to_server_limit(self, ai, mock_org):
        # page_size is the server-side per-page cap; `limit` is the
        # client-side total cap and must not leak into the request qp.
        mock_org.client.request.return_value = {
            "sessions": [], "next_cursor": "",
        }

        list(ai.list_user_sessions(status="running", page_size=25))

        call_args = mock_org.client.request.call_args
        assert call_args[1]["query_params"] == {
            "status": "running", "limit": "25",
        }

    def test_get_user_session(self, ai, mock_org):
        mock_org.client.request.return_value = {"session": {"id": "u-1"}}

        ai.get_user_session("u-1")

        assert mock_org.client.request.call_args[0] == (
            "GET", "v1/sessions/u-1",
        )

    def test_terminate_user_session(self, ai, mock_org):
        mock_org.client.request.return_value = {"terminated": True}

        ai.terminate_user_session("u-1")

        assert mock_org.client.request.call_args[0] == (
            "DELETE", "v1/sessions/u-1",
        )

    def test_get_user_session_history(self, ai, mock_org):
        mock_org.client.request.return_value = {"messages": []}

        ai.get_user_session_history("u-1")

        assert mock_org.client.request.call_args[0] == (
            "GET", "v1/sessions/u-1/history",
        )


class TestCreateUserSession:

    def test_omits_fields_when_none(self, ai, mock_org):
        """Unset kwargs must not appear in the POST body at all, so the
        server applies its own defaults."""
        mock_org.client.request.return_value = {
            "id": "sess-user-1",
            "status": "starting",
        }

        ai.create_user_session()

        call_args = mock_org.client.request.call_args
        assert call_args[0] == ("POST", "v1/sessions")
        body = json.loads(call_args[1]["raw_body"])
        assert body == {}

    def test_sends_all_supplied_overrides(self, ai, mock_org):
        mock_org.client.request.return_value = {"id": "sess-1"}

        ai.create_user_session(
            name="chat test",
            idempotent_key="key-1",
            model="claude-sonnet-4-6",
            effort="high",
            max_turns=10,
            max_budget_usd=0.5,
            task_budget_tokens=5000,
            one_shot=False,
            permission_mode="acceptEdits",
            allowed_tools=["Read", "Grep"],
            denied_tools=["Bash"],
            plugins=["lc-essentials"],
        )

        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body == {
            "name": "chat test",
            "idempotent_key": "key-1",
            "model": "claude-sonnet-4-6",
            "effort": "high",
            "max_turns": 10,
            "max_budget_usd": 0.5,
            "task_budget_tokens": 5000,
            "one_shot": False,
            "permission_mode": "acceptEdits",
            "allowed_tools": ["Read", "Grep"],
            "denied_tools": ["Bash"],
            "plugins": ["lc-essentials"],
        }


# ---------------------------------------------------------------------------
# CLI: `ai auth claude` and `ai chat`
# ---------------------------------------------------------------------------

class TestAuthClaudeCommands:
    """CLI surface around Claude credential management."""

    def test_status_calls_sdk(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.claude_auth_status.return_value = {"has_credentials": False}

            result = runner.invoke(
                cli, ["--output", "json", "ai", "auth", "claude", "status"],
            )
            assert result.exit_code == 0, result.output
            sdk.claude_auth_status.assert_called_once_with()

    def test_set_key_rejects_both_sources(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            MockSDK.return_value = MagicMock()

            result = runner.invoke(cli, [
                "ai", "auth", "claude", "set-key",
                "--key", "sk-literal", "--key-from-stdin",
            ])
            # Mutually exclusive flags must fail fast with a usage error.
            assert result.exit_code != 0
            assert "mutually exclusive" in result.output.lower()

    def test_set_key_requires_one_source(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            MockSDK.return_value = MagicMock()

            result = runner.invoke(cli, ["ai", "auth", "claude", "set-key"])
            assert result.exit_code != 0
            assert "required" in result.output.lower()

    def test_set_key_reads_stdin(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.claude_set_apikey.return_value = {"success": True}

            result = runner.invoke(
                cli,
                ["--output", "json", "ai", "auth", "claude", "set-key",
                 "--key-from-stdin"],
                input="sk-ant-piped\n",
            )
            assert result.exit_code == 0, result.output
            sdk.claude_set_apikey.assert_called_once_with("sk-ant-piped")

    def test_logout_calls_sdk(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.claude_logout.return_value = {"success": True}

            result = runner.invoke(
                cli, ["--output", "json", "ai", "auth", "claude", "logout"],
            )
            assert result.exit_code == 0, result.output
            sdk.claude_logout.assert_called_once_with()


class TestChatCommand:
    """CLI surface around the interactive chat command."""

    def test_fails_fast_when_no_claude_credentials(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.claude_auth_status.return_value = {"has_credentials": False}

            result = runner.invoke(cli, ["ai", "chat", "hello"])

            assert result.exit_code != 0
            assert "No Claude credentials" in result.output
            # Must not attempt to create a session if creds missing.
            sdk.create_user_session.assert_not_called()
            sdk.register_user.assert_not_called()

    def test_happy_path_creates_and_attaches(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK, \
             patch("limacharlie.commands.ai._split_csv", side_effect=lambda v: None if v is None else v.split(",")), \
             patch("limacharlie.commands._ai_attach.run_attach", return_value=0) as mock_run:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.claude_auth_status.return_value = {
                "has_credentials": True, "credential_type": "apikey",
            }
            sdk.register_user.return_value = {"registered": True}
            # POST /v1/sessions wraps the session under "session" — same
            # shape as `ai session get`.
            sdk.create_user_session.return_value = {
                "session": {
                    "id": "sess-user-9", "status": "starting",
                },
            }

            result = runner.invoke(cli, [
                "ai", "chat", "hello there",
                "--model", "claude-sonnet-4-6",
                "--max-budget-usd", "0.10",
            ])

            assert result.exit_code == 0, result.output
            sdk.register_user.assert_called_once_with()
            # Overrides propagate as kwargs to create_user_session.
            create_kwargs = sdk.create_user_session.call_args.kwargs
            assert create_kwargs["model"] == "claude-sonnet-4-6"
            assert create_kwargs["max_budget_usd"] == 0.10
            # run_attach called with the created session id, interactive
            # mode on, initial_prompt from the CLI arg.
            mock_run.assert_called_once()
            kwargs = mock_run.call_args.kwargs
            assert mock_run.call_args.args[1] == "sess-user-9"
            assert kwargs["interactive"] is True
            assert kwargs["read_only"] is False
            assert kwargs["initial_prompt"] == "hello there"

    def test_help_lists_flags(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        result = runner.invoke(cli, ["ai", "chat", "--help"])
        assert result.exit_code == 0, result.output
        for flag in (
            "--name", "--model", "--effort", "--max-turns", "--max-budget-usd",
            "--task-budget-tokens", "--permission-mode",
            "--allowed-tools", "--denied-tools", "--plugin",
            "--idempotent-key",
        ):
            assert flag in result.output, f"missing flag in chat --help: {flag}"

    def test_does_not_consume_stdin_as_prompt(self):
        """Piping stdin must NOT become the initial prompt — gap-2 fix.

        Previously `echo 'hello' | ai chat` would silently use 'hello'
        as the opening prompt; now stdin is reserved for the
        interactive input loop after attach.
        """
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK, \
             patch("limacharlie.commands._ai_attach.run_attach", return_value=0) as mock_run:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.claude_auth_status.return_value = {"has_credentials": True}
            sdk.register_user.return_value = {"registered": True}
            sdk.create_user_session.return_value = {
                "session": {"id": "s-1", "status": "starting"},
            }

            result = runner.invoke(
                cli, ["ai", "chat"], input="should-not-become-prompt\n",
            )
            assert result.exit_code == 0, result.output
            assert mock_run.call_args.kwargs["initial_prompt"] is None


class TestChatsGroup:
    """`ai chats` subgroup mirrors `ai session` for user-owned sessions."""

    def _patched(self):
        return (
            patch("limacharlie.commands.ai._get_org"),
            patch("limacharlie.commands.ai.AISDK"),
        )

    def test_list_drains_by_default(self):
        # Default `chats list` auto-drains via the generator API.
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.list_user_sessions.return_value = iter([])

            result = runner.invoke(
                cli, ["--output", "json", "ai", "chats", "list",
                      "--status", "running", "--limit", "10"],
            )
            assert result.exit_code == 0, result.output
            sdk.list_user_sessions.assert_called_once_with(
                status="running", limit=10,
            )
            # Must not have touched the single-page path.
            sdk.list_user_sessions_page.assert_not_called()

    def test_list_with_cursor_uses_single_page(self):
        # Explicit --cursor opts into the single-page API so callers
        # can resume pagination themselves; output is the raw dict.
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.list_user_sessions_page.return_value = {
                "sessions": [], "next_cursor": "c-next",
            }

            result = runner.invoke(
                cli, ["--output", "json", "ai", "chats", "list",
                      "--status", "running", "--limit", "10",
                      "--cursor", "c-here"],
            )
            assert result.exit_code == 0, result.output
            sdk.list_user_sessions_page.assert_called_once_with(
                status="running", limit=10, cursor="c-here",
            )
            # Must not have fallen back to the auto-drain path.
            sdk.list_user_sessions.assert_not_called()
            # Raw pagination response preserved for the caller.
            assert "c-next" in result.output

    def test_get_truncates_prompt_by_default(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        long_prompt = "x" * 500
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.get_user_session.return_value = {
                "session": {"id": "u-1", "initial_prompt": long_prompt},
            }

            result = runner.invoke(
                cli, ["--output", "json", "ai", "chats", "get", "--id", "u-1"],
            )
            assert result.exit_code == 0, result.output
            # Truncation marker present, full text not.
            assert "..." in result.output
            assert long_prompt not in result.output
            sdk.get_user_session.assert_called_once_with("u-1")

    def test_get_full_prompt_flag_disables_truncation(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        long_prompt = "y" * 500
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.get_user_session.return_value = {
                "session": {"id": "u-1", "initial_prompt": long_prompt},
            }

            result = runner.invoke(cli, [
                "--output", "json", "ai", "chats", "get",
                "--id", "u-1", "--full-prompt",
            ])
            assert result.exit_code == 0, result.output
            assert long_prompt in result.output

    def test_terminate_calls_sdk(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.terminate_user_session.return_value = {"terminated": True}

            result = runner.invoke(cli, [
                "--output", "json", "ai", "chats", "terminate", "--id", "u-1",
            ])
            assert result.exit_code == 0, result.output
            sdk.terminate_user_session.assert_called_once_with("u-1")

    def test_history_filters_internal_subtypes(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.get_user_session_history.return_value = {
                "messages": [
                    {"type": "system", "payload": {"subtype": "model_set"}},
                    {"type": "assistant", "payload": {"text": "hi"}},
                ],
            }

            result = runner.invoke(
                cli, ["--output", "json", "ai", "chats", "history", "--id", "u-1"],
            )
            assert result.exit_code == 0, result.output
            # Internal model_set subtype filtered out, assistant kept.
            assert "model_set" not in result.output
            assert "assistant" in result.output

    def test_history_raw_keeps_everything(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk = MockSDK.return_value
            sdk.get_user_session_history.return_value = {
                "messages": [
                    {"type": "system", "payload": {"subtype": "model_set"}},
                ],
            }

            result = runner.invoke(cli, [
                "--output", "json", "ai", "chats", "history",
                "--id", "u-1", "--raw",
            ])
            assert result.exit_code == 0, result.output
            assert "model_set" in result.output


class TestStartSessionHiveUri:
    """start_session accepts both a bare key and the hive://ai_agent/<name>
    URI form (the form the D&R 'start ai agent' action references)."""

    def test_strips_hive_ai_agent_prefix(self, ai, mock_org):
        defn = {"prompt": "Go", "anthropic_secret": "sk", "lc_api_key_secret": "lc"}
        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {"session_id": "s", "status": "pending"}

            ai.start_session("hive://ai_agent/my-agent")

        # The URI prefix must be stripped before the hive lookup so it
        # resolves to the same record as the bare key.
        hive_instance.get.assert_called_with("my-agent")

    def test_bare_key_unchanged(self, ai, mock_org):
        defn = {"prompt": "Go", "anthropic_secret": "sk", "lc_api_key_secret": "lc"}
        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance
            hive_instance.get.return_value = _make_hive_record(defn)
            mock_org.client.request.return_value = {"session_id": "s", "status": "pending"}

            ai.start_session("my-agent")

        hive_instance.get.assert_called_with("my-agent")


class TestStartSessionProviderEnvelope:
    """Provider-agnostic provider/credentials envelope passthrough.

    The SDK must forward the record's flat credentials map verbatim
    (secret-resolved) with zero per-provider knowledge, and must never
    emit the legacy anthropic_key field alongside the envelope (the two
    are mutually exclusive server-side).
    """

    def _run(self, mock_org, ai, defn, secrets=None, **kwargs):
        with patch("limacharlie.sdk.hive.Hive") as MockHive:
            hive_instance = MagicMock()
            MockHive.return_value = hive_instance

            def get_side_effect(name):
                if name == "my-agent":
                    return _make_hive_record(defn)
                return _make_hive_record({"secret": (secrets or {})[name]})

            hive_instance.get.side_effect = get_side_effect
            mock_org.client.request.return_value = {"session_id": "s1"}
            ai.start_session("my-agent", **kwargs)
        return json.loads(mock_org.client.request.call_args[1]["raw_body"])

    def test_envelope_passthrough_resolves_secrets(self, ai, mock_org):
        defn = {
            "prompt": "p",
            "provider": "openrouter",
            "credentials": {
                "api_key": "hive://secret/or-key",
                # Unknown-to-the-SDK keys must pass through untouched: the
                # server owns interpretation.
                "some_future_key": "literal-value",
            },
        }
        body = self._run(mock_org, ai, defn, secrets={"or-key": "sk-or-resolved"})
        assert body["provider"] == "openrouter"
        assert body["credentials"]["api_key"] == "sk-or-resolved"
        assert body["credentials"]["some_future_key"] == "literal-value"
        assert "anthropic_key" not in body
        assert not any(
            v.startswith("hive://secret/") for v in body["credentials"].values()
        )

    def test_legacy_bedrock_block_adapted(self, ai, mock_org):
        defn = {
            "prompt": "p",
            "bedrock": {
                "region": "us-east-1",
                "access_key_id_secret": "hive://secret/ak",
                "secret_access_key_secret": "hive://secret/sk",
            },
        }
        body = self._run(mock_org, ai, defn, secrets={"ak": "AKIA123", "sk": "aws-secret"})
        assert body["provider"] == "anthropic"
        assert body["credentials"] == {
            "auth": "bedrock",
            "region": "us-east-1",
            "access_key_id": "AKIA123",
            "secret_access_key": "aws-secret",
        }
        assert "anthropic_key" not in body

    def test_legacy_combo_record_prefers_anthropic_secret(self, ai, mock_org):
        """A legacy record carrying anthropic_secret ALONGSIDE a bedrock
        block (the old hive validator allowed the combination) must keep
        running anthropic — the only behavior it ever had — instead of
        flipping to the now-working bedrock adapter on upgrade."""
        defn = {
            "prompt": "p",
            "anthropic_secret": "hive://secret/anth",
            "bedrock": {
                "region": "us-east-1",
                "access_key_id_secret": "hive://secret/ak",
                "secret_access_key_secret": "hive://secret/sk",
            },
        }
        body = self._run(mock_org, ai, defn, secrets={
            "anth": "sk-ant-legacy", "ak": "AKIA123", "sk": "aws-secret"})
        assert body["anthropic_key"] == "sk-ant-legacy"
        assert "credentials" not in body
        assert "provider" not in body

    def test_legacy_vertex_block_adapted(self, ai, mock_org):
        defn = {
            "prompt": "p",
            "vertex": {
                "project_id": "proj-1",
                "region": "us-central1",
                "service_account_json_secret": "hive://secret/sa",
            },
        }
        body = self._run(mock_org, ai, defn, secrets={"sa": "{\"type\":\"sa\"}"})
        assert body["provider"] == "anthropic"
        assert body["credentials"] == {
            "auth": "vertex",
            "project_id": "proj-1",
            "region": "us-central1",
            "service_account_json": "{\"type\":\"sa\"}",
        }
        assert "anthropic_key" not in body

    def test_anthropic_secret_record_unchanged(self, ai, mock_org):
        body = self._run(mock_org, ai, {"prompt": "p", "anthropic_secret": "sk-ant"})
        assert body["anthropic_key"] == "sk-ant"
        assert "provider" not in body
        assert "credentials" not in body

    def test_credentials_override_wins_over_record(self, ai, mock_org):
        defn = {
            "prompt": "p",
            "provider": "openai",
            "credentials": {"api_key": "record-key"},
        }
        body = self._run(
            mock_org, ai, defn,
            secrets={"g-key": "AIza-resolved"},
            provider="google",
            credentials={"api_key": "hive://secret/g-key"},
        )
        assert body["provider"] == "google"
        assert body["credentials"] == {"api_key": "AIza-resolved"}

    def test_anthropic_key_override_wins_over_legacy_blocks(self, ai, mock_org):
        defn = {
            "prompt": "p",
            "bedrock": {"region": "us-east-1"},
        }
        body = self._run(mock_org, ai, defn, anthropic_key="sk-override")
        assert body["anthropic_key"] == "sk-override"
        assert "credentials" not in body


# ---------------------------------------------------------------------------
# Reasoning effort
# ---------------------------------------------------------------------------

class TestEffort:
    """``effort`` reaches the request only when set; unset sends nothing."""

    def test_start_session_override_sets_profile_effort(self, ai, mock_org):
        body = _run_start(ai, mock_org, _minimal_defn(), effort="xhigh")
        assert body["profile"]["effort"] == "xhigh"

    def test_start_session_copies_template_effort(self, ai, mock_org):
        body = _run_start(ai, mock_org, _minimal_defn(effort="medium",
                                                      model="m1"))
        assert body["profile"]["effort"] == "medium"

    def test_start_session_override_replaces_template_effort(self, ai, mock_org):
        body = _run_start(ai, mock_org, _minimal_defn(effort="low"),
                          effort="max")
        assert body["profile"]["effort"] == "max"

    def test_start_session_empty_effort_sends_nothing(self, ai, mock_org):
        # An empty template value, or an empty override clearing a
        # template value, both mean the model's own default.
        body = _run_start(ai, mock_org, _minimal_defn(effort="", model="m1"))
        assert "effort" not in body["profile"]
        body = _run_start(ai, mock_org, _minimal_defn(effort="high",
                                                      model="m1"),
                          effort="")
        assert "effort" not in body["profile"]
        assert body["profile"]["model"] == "m1"

    def test_create_user_session_empty_effort_sends_nothing(self, ai, mock_org):
        mock_org.client.request.return_value = {"id": "sess-1"}
        ai.create_user_session(model="m1", effort="")
        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body == {"model": "m1"}
        ai.create_user_session(effort="low")
        body = json.loads(mock_org.client.request.call_args[1]["raw_body"])
        assert body == {"effort": "low"}

    def test_cli_start_session_passes_effort(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK, \
             patch("limacharlie.commands.ai._output"):
            result = runner.invoke(cli, [
                "ai", "start-session", "--definition", "my-agent",
                "--effort", "high",
            ])
            assert result.exit_code == 0, result.output
            kwargs = MockSDK.return_value.start_session.call_args.kwargs
            assert kwargs["effort"] == "high"

            result = runner.invoke(cli, [
                "ai", "start-session", "--definition", "my-agent",
            ])
            assert result.exit_code == 0, result.output
            kwargs = MockSDK.return_value.start_session.call_args.kwargs
            assert kwargs["effort"] is None

    @pytest.mark.parametrize("command", [
        ["ai", "start-session", "--definition", "my-agent"],
        ["ai", "chat", "hi"],
    ])
    def test_cli_rejects_unknown_effort(self, command):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            result = runner.invoke(cli, command + ["--effort", "extreme"])
            assert result.exit_code == 2
            assert "Invalid value for '--effort'" in result.output
            for level in ("low", "medium", "high", "xhigh", "max"):
                assert f"'{level}'" in result.output
            MockSDK.return_value.start_session.assert_not_called()
            MockSDK.return_value.create_user_session.assert_not_called()

    def test_cli_chat_passes_effort(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK, \
             patch("limacharlie.commands._ai_attach.run_attach", return_value=0):
            sdk = MockSDK.return_value
            sdk.claude_auth_status.return_value = {"has_credentials": True}
            sdk.create_user_session.return_value = {"session": {"id": "s1"}}

            result = runner.invoke(cli, ["ai", "chat", "hi", "--effort", "max"])
            assert result.exit_code == 0, result.output
            assert sdk.create_user_session.call_args.kwargs["effort"] == "max"

            result = runner.invoke(cli, ["ai", "chat", "hi"])
            assert result.exit_code == 0, result.output
            assert sdk.create_user_session.call_args.kwargs["effort"] is None


# ---------------------------------------------------------------------------
# Full session history download
# ---------------------------------------------------------------------------

_FULL_INFO = {
    "url": "https://storage.googleapis.com/bucket/history/s-1/full.json.gz?X-Goog-Signature=abc",
    "expires_at": "2026-12-01T10:15:00Z",
    "size_bytes": 13,
    "content_type": "application/gzip",
    "filename": "ai-session-s-1.json.gz",
}


class _FakeBody:
    """Context-manager stand-in for the urlopen response."""

    def __init__(self, data: bytes) -> None:
        import io
        self._io = io.BytesIO(data)

    def read(self, n=-1):
        return self._io.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestFullHistorySdk:

    def test_get_url_hits_full_route(self, ai, mock_org):
        mock_org.client.request.return_value = dict(_FULL_INFO)

        out = ai.get_session_full_history_url("s-1")

        assert out["filename"] == "ai-session-s-1.json.gz"
        assert mock_org.client.request.call_args[0] == (
            "GET", "v1/org/sessions/s-1/history/full",
        )

    def test_download_writes_file_without_lc_credentials(self, ai, mock_org, tmp_path):
        mock_org.client.request.return_value = dict(_FULL_INFO)
        dest = tmp_path / "out.json.gz"

        with patch("limacharlie.sdk.ai.urlopen",
                   return_value=_FakeBody(b"gzbytes-12345")) as uo:
            out = ai.download_session_full_history("s-1", str(dest))

        assert dest.read_bytes() == b"gzbytes-12345"
        assert out["bytes_written"] == 13
        assert out["path"] == str(dest)
        # Bare URL: no Request object carrying LC auth headers.
        assert uo.call_args[0][0] == _FULL_INFO["url"]

    def test_download_409_session_running_propagates(self, ai, mock_org, tmp_path):
        from limacharlie.errors import error_from_status_code
        mock_org.client.request.side_effect = error_from_status_code(
            409, {"error": "session_running"})

        with patch("limacharlie.sdk.ai.urlopen") as uo:
            with pytest.raises(Exception) as ei:
                ai.download_session_full_history("s-1", str(tmp_path / "x"))

        assert ei.value.status_code == 409
        assert ei.value.response_body == {"error": "session_running"}
        uo.assert_not_called()
        assert not (tmp_path / "x").exists()

    def test_download_404_propagates(self, ai, mock_org, tmp_path):
        from limacharlie.errors import NotFoundError, error_from_status_code
        mock_org.client.request.side_effect = error_from_status_code(
            404, {"error": "not_found"})

        with pytest.raises(NotFoundError):
            ai.download_session_full_history("s-1", str(tmp_path / "x"))

    def test_download_http_error_from_storage(self, ai, mock_org, tmp_path):
        from urllib.error import HTTPError
        from limacharlie.errors import ApiError
        mock_org.client.request.return_value = dict(_FULL_INFO)

        with patch("limacharlie.sdk.ai.urlopen",
                   side_effect=HTTPError("u", 403, "Forbidden", {}, None)):
            with pytest.raises(ApiError) as ei:
                ai.download_session_full_history("s-1", str(tmp_path / "x"))
        assert ei.value.status_code == 403

    def test_partial_download_leaves_existing_file_untouched(self, ai, mock_org, tmp_path):
        from limacharlie.errors import ApiError
        mock_org.client.request.return_value = dict(_FULL_INFO)
        dest = tmp_path / "out.json.gz"
        dest.write_bytes(b"previous-good")

        class _Dying(_FakeBody):
            def read(self, n=-1):
                if self._io.tell() > 0:
                    raise ConnectionResetError("reset")
                return self._io.read(4)

        with patch("limacharlie.sdk.ai.urlopen", return_value=_Dying(b"gzbytes-12345")):
            with pytest.raises(ApiError):
                ai.download_session_full_history("s-1", str(dest))

        assert dest.read_bytes() == b"previous-good"
        assert [p.name for p in tmp_path.iterdir()] == ["out.json.gz"]

    def test_short_download_is_rejected(self, ai, mock_org, tmp_path):
        from limacharlie.errors import ApiError
        mock_org.client.request.return_value = dict(_FULL_INFO)
        dest = tmp_path / "out.json.gz"

        with patch("limacharlie.sdk.ai.urlopen", return_value=_FakeBody(b"short")):
            with pytest.raises(ApiError, match="incomplete"):
                ai.download_session_full_history("s-1", str(dest))

        assert list(tmp_path.iterdir()) == []

    def test_non_https_url_is_rejected(self, ai, mock_org, tmp_path):
        from limacharlie.errors import ApiError
        info = dict(_FULL_INFO, url="file:///etc/passwd")
        mock_org.client.request.return_value = info

        with patch("limacharlie.sdk.ai.urlopen") as uo:
            with pytest.raises(ApiError):
                ai.download_session_full_history("s-1", str(tmp_path / "x"))
        uo.assert_not_called()

    def test_connection_failure_becomes_api_error(self, ai, mock_org, tmp_path):
        from urllib.error import URLError
        from limacharlie.errors import ApiError
        mock_org.client.request.return_value = dict(_FULL_INFO)

        with patch("limacharlie.sdk.ai.urlopen", side_effect=URLError("dns")):
            with pytest.raises(ApiError):
                ai.download_session_full_history("s-1", str(tmp_path / "x"))
        assert list(tmp_path.iterdir()) == []

    def test_missing_url_is_an_error(self, ai, mock_org, tmp_path):
        from limacharlie.errors import ApiError
        mock_org.client.request.return_value = {"expires_at": "x"}

        with pytest.raises(ApiError):
            ai.download_session_full_history("s-1", str(tmp_path / "x"))


class TestFullHistoryCli:

    def _run(self, args, sdk_setup):
        import click.testing
        from limacharlie.cli import cli

        with patch("limacharlie.commands.ai._get_org") as mock_get_org, \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            mock_get_org.return_value = MagicMock()
            sdk_setup(MockSDK.return_value)
            runner = click.testing.CliRunner()
            return runner.invoke(cli, ["--output", "json", "ai", "session", "history", *args]), MockSDK.return_value

    def test_truncated_prints_stderr_hint(self):
        import click.testing
        from limacharlie.cli import cli

        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            MockSDK.return_value.get_session_history.return_value = {
                "messages": [], "truncated": True, "full_history_available": True}
            result = click.testing.CliRunner(mix_stderr=False).invoke(
                cli, ["--output", "json", "ai", "session", "history", "--id", "s-1"])
        assert result.exit_code == 0, result.output
        assert "--full" in result.stderr
        assert json.loads(result.stdout)["truncated"] is True

    def test_not_truncated_has_no_hint(self):
        import click.testing
        from limacharlie.cli import cli

        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            MockSDK.return_value.get_session_history.return_value = {
                "messages": [], "truncated": False}
            result = click.testing.CliRunner(mix_stderr=False).invoke(
                cli, ["--output", "json", "ai", "session", "history", "--id", "s-1"])
        assert result.exit_code == 0, result.output
        assert "--full" not in result.stderr

    def test_full_default_filename(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        def setup(sdk):
            sdk.download_session_full_history.return_value = {"bytes_written": 7}

        result, sdk = self._run(["--id", "s-1", "--full"], setup)
        assert result.exit_code == 0, result.output
        sdk.download_session_full_history.assert_called_once_with(
            "s-1", "ai-session-s-1.json.gz")
        sdk.get_session_history.assert_not_called()

    def test_full_explicit_output(self, tmp_path):
        dest = str(tmp_path / "t.json.gz")

        def setup(sdk):
            sdk.download_session_full_history.return_value = {"bytes_written": 7}

        result, sdk = self._run(["--id", "s-1", "--full", "--output", dest], setup)
        assert result.exit_code == 0, result.output
        sdk.download_session_full_history.assert_called_once_with("s-1", dest)

    def test_full_stdout_decompresses(self):
        import gzip
        payload = b'{"session_id": "s-1", "messages": [{"type": "user"}]}'

        def setup(sdk):
            def dl(sid, path):
                with open(path, "wb") as f:
                    f.write(gzip.compress(payload))
                return {"bytes_written": 1}
            sdk.download_session_full_history.side_effect = dl

        import click.testing
        from limacharlie.cli import cli
        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            setup(MockSDK.return_value)
            # CliRunner replaces sys.stdout with an object exposing .buffer.
            result = click.testing.CliRunner().invoke(
                cli, ["ai", "session", "history", "--id", "s-1", "--full", "--output", "-"])
        assert result.exit_code == 0, result.output
        assert result.stdout_bytes == payload

    def test_full_running_session_message(self):
        from limacharlie.errors import error_from_status_code

        def setup(sdk):
            sdk.download_session_full_history.side_effect = error_from_status_code(
                409, {"error": "session_running"})

        result, _ = self._run(["--id", "s-1", "--full"], setup)
        assert result.exit_code != 0
        assert "still running" in result.output

    def test_full_404_exits_nonzero(self):
        from limacharlie.errors import error_from_status_code

        def setup(sdk):
            sdk.download_session_full_history.side_effect = error_from_status_code(
                404, {"error": "not_found"})

        result, _ = self._run(["--id", "s-1", "--full"], setup)
        assert result.exit_code != 0

    def test_output_without_full_is_usage_error(self):
        result, sdk = self._run(["--id", "s-1", "--output", "x"], lambda sdk: None)
        assert result.exit_code != 0
        sdk.get_session_history.assert_not_called()


class TestUserFullHistory:
    """User-owned sessions: same download, via the JWT-only user route."""

    def test_get_url_uses_user_route_with_jwt_auth(self, ai, mock_org):
        mock_org.client.request.return_value = dict(_FULL_INFO)

        out = ai.get_user_session_full_history_url("u-1")

        assert out["url"] == _FULL_INFO["url"]
        args, kwargs = mock_org.client.request.call_args
        assert args == ("GET", "v1/sessions/u-1/history/full")
        # _user_request: no raw API key / no-auth bypass.
        assert "is_no_auth" not in kwargs

    def test_download_writes_file(self, ai, mock_org, tmp_path):
        mock_org.client.request.return_value = dict(_FULL_INFO)
        dest = tmp_path / "u.json.gz"

        with patch("limacharlie.sdk.ai.urlopen",
                   return_value=_FakeBody(b"gzbytes-12345")):
            out = ai.download_user_session_full_history("u-1", str(dest))

        assert dest.read_bytes() == b"gzbytes-12345"
        assert out["bytes_written"] == 13

    def test_download_409_propagates_without_fetching(self, ai, mock_org, tmp_path):
        from limacharlie.errors import error_from_status_code
        mock_org.client.request.side_effect = error_from_status_code(
            409, {"error": "session_running"})

        with patch("limacharlie.sdk.ai.urlopen") as uo:
            with pytest.raises(Exception) as ei:
                ai.download_user_session_full_history("u-1", str(tmp_path / "x"))
        assert ei.value.status_code == 409
        uo.assert_not_called()


class TestChatsFullHistoryCli:

    def _invoke(self, args, setup):
        import click.testing
        from limacharlie.cli import cli

        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            setup(MockSDK.return_value)
            result = click.testing.CliRunner(mix_stderr=False).invoke(
                cli, ["--output", "json", "ai", "chats", "history", *args])
            return result, MockSDK.return_value

    def test_truncated_prints_hint(self):
        def setup(sdk):
            sdk.get_user_session_history.return_value = {
                "messages": [], "truncated": True}
        result, _ = self._invoke(["--id", "u-1"], setup)
        assert result.exit_code == 0, result.output
        assert "--full" in result.stderr

    def test_not_truncated_no_hint(self):
        def setup(sdk):
            sdk.get_user_session_history.return_value = {"messages": []}
        result, _ = self._invoke(["--id", "u-1"], setup)
        assert result.exit_code == 0, result.output
        assert result.stderr == ""

    def test_full_uses_user_download_default_name(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        def setup(sdk):
            sdk.download_user_session_full_history.return_value = {"bytes_written": 3}
        result, sdk = self._invoke(["--id", "u-1", "--full"], setup)
        assert result.exit_code == 0, result.output
        sdk.download_user_session_full_history.assert_called_once_with(
            "u-1", "ai-session-u-1.json.gz")
        sdk.download_session_full_history.assert_not_called()
        sdk.get_user_session_history.assert_not_called()

    def test_full_stdout_decompresses(self):
        import gzip
        import click.testing
        from limacharlie.cli import cli
        payload = b'{"session_id": "u-1", "messages": []}'

        def dl(sid, path):
            with open(path, "wb") as f:
                f.write(gzip.compress(payload))
            return {"bytes_written": 1}

        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK:
            MockSDK.return_value.download_user_session_full_history.side_effect = dl
            result = click.testing.CliRunner().invoke(
                cli, ["ai", "chats", "history", "--id", "u-1", "--full", "--output", "-"])
        assert result.exit_code == 0, result.output
        assert result.stdout_bytes == payload

    def test_full_running_message(self):
        from limacharlie.errors import error_from_status_code

        def setup(sdk):
            sdk.download_user_session_full_history.side_effect = error_from_status_code(
                409, {"error": "session_running"})
        result, _ = self._invoke(["--id", "u-1", "--full"], setup)
        assert result.exit_code != 0
        assert "still running" in result.stderr

    def test_output_without_full_is_usage_error(self):
        result, sdk = self._invoke(["--id", "u-1", "--output", "x"], lambda s: None)
        assert result.exit_code != 0
        sdk.get_user_session_history.assert_not_called()


# ---------------------------------------------------------------------------
# System prompt suffix
# ---------------------------------------------------------------------------

class TestSystemPromptSuffix:
    """The record's ``system_prompt_suffix`` goes to the profile unchanged;
    it never mixes with the prompt or the CLI's event data."""

    SUFFIX = "## Triage rules\n\nFields look like {{ .event.HOST }}.\n"

    def test_copies_template_suffix_to_profile_verbatim(self, ai, mock_org):
        body = _run_start(ai, mock_org,
                          _minimal_defn(system_prompt_suffix=self.SUFFIX),
                          data={"host": "web-1"})
        assert body["profile"]["system_prompt_suffix"] == self.SUFFIX
        assert "system_prompt_suffix" not in body
        assert "Triage rules" not in body["prompt"]

    def test_override_replaces_template_suffix(self, ai, mock_org):
        body = _run_start(ai, mock_org,
                          _minimal_defn(system_prompt_suffix="old"),
                          system_prompt_suffix="new")
        assert body["profile"]["system_prompt_suffix"] == "new"

    def test_empty_suffix_sends_nothing(self, ai, mock_org):
        body = _run_start(ai, mock_org,
                          _minimal_defn(system_prompt_suffix="", model="m1"))
        assert "system_prompt_suffix" not in body["profile"]
        body = _run_start(ai, mock_org,
                          _minimal_defn(system_prompt_suffix="old", model="m1"),
                          system_prompt_suffix="")
        assert "system_prompt_suffix" not in body["profile"]
        assert body["profile"]["model"] == "m1"

    def test_cli_start_session_passes_suffix(self):
        import click.testing
        from limacharlie.cli import cli

        runner = click.testing.CliRunner()
        with patch("limacharlie.commands.ai._get_org"), \
             patch("limacharlie.commands.ai.AISDK") as MockSDK, \
             patch("limacharlie.commands.ai._output"):
            result = runner.invoke(cli, [
                "ai", "start-session", "--definition", "my-agent",
                "--system-prompt-suffix", "Fixed rules.",
            ])
            assert result.exit_code == 0, result.output
            kwargs = MockSDK.return_value.start_session.call_args.kwargs
            assert kwargs["system_prompt_suffix"] == "Fixed rules."

            result = runner.invoke(cli, [
                "ai", "start-session", "--definition", "my-agent",
            ])
            assert result.exit_code == 0, result.output
            kwargs = MockSDK.return_value.start_session.call_args.kwargs
            assert kwargs["system_prompt_suffix"] is None
