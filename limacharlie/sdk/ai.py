"""AI generation SDK for LimaCharlie v2."""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Generator, TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import urlopen

from ..client import _create_ssl_context
from ..errors import ApiError

if TYPE_CHECKING:
    from .organization import Organization

_HIVE_SECRET_PREFIX = "hive://secret/"

# Fallback only.  The real ai-sessions host is resolved per-org from the
# ``ai`` entry of ``orgs/{oid}/url`` (see :meth:`AI._get_ai_url`) because
# it differs by deployment -- e.g. staging orgs return
# ``ai-staging.limacharlie.io``.
_AI_SESSIONS_URL = "https://ai.limacharlie.io"


class AI:
    """AI-powered generation of rules, queries, selectors, and playbooks."""

    def __init__(self, org: Organization) -> None:
        self._org = org
        self._ai_url: str | None = None

    @property
    def client(self) -> Any:
        """The underlying API client."""
        return self._org.client

    def _get_ai_url(self) -> str:
        """Resolve the ai-sessions base URL for this org.

        The per-org service URLs (``orgs/{oid}/url``) carry an ``ai``
        entry whose value depends on the deployment the org lives in
        (production orgs resolve to ``ai.limacharlie.io``, staging orgs
        to ``ai-staging.limacharlie.io``, etc.), so the host must not be
        hardcoded.  Mirrors the lazy, cached resolution used by
        :class:`~limacharlie.sdk.search.Search`.  Falls back to
        :data:`_AI_SESSIONS_URL` only when the org URL set has no ``ai``
        entry.
        """
        if self._ai_url is None:
            ai_url = self._org.get_urls().get("ai", "")
            if ai_url and not ai_url.startswith(("http://", "https://")):
                ai_url = "https://" + ai_url
            self._ai_url = ai_url or _AI_SESSIONS_URL
        return self._ai_url

    def _resolve_secret(self, value: str) -> str:
        """Resolve a value that may be a hive://secret/ reference."""
        if not value or not value.startswith(_HIVE_SECRET_PREFIX):
            return value
        secret_name = value[len(_HIVE_SECRET_PREFIX):]
        if not secret_name:
            raise ValueError("empty secret name in hive://secret/ reference")
        from .hive import Hive
        record = Hive(self._org, "secret").get(secret_name)
        return record.data["secret"]

    def _resolve_map_secrets(self, m: dict[str, str] | None) -> dict[str, str] | None:
        """Resolve hive://secret/ references in all values of a string map."""
        if not m:
            return m
        return {k: self._resolve_secret(v) for k, v in m.items()}

    def _org_auth_headers(self) -> dict[str, str]:
        """Identity headers for the org-scoped ai-sessions endpoints.

        Always carries ``X-LC-OID``.  A User API Key is scoped to a
        user rather than an org, so jwt.limacharlie.io can only resolve
        it when the UID accompanies the secret -- forward it via
        ``X-LC-UID``.  ai-sessions' OrgDualAuthMiddleware reads
        ``X-LC-UID`` only for the raw-API-key path and ignores it for
        JWT auth, so sending it whenever a uid is known is always safe.
        """
        headers = {"X-LC-OID": self.client._oid}
        if self.client._uid:
            headers["X-LC-UID"] = self.client._uid
        return headers

    # Fields copied verbatim from an ai_agent hive record into the
    # request's ``profile`` section.  Every entry in this tuple maps
    # one-to-one to a field on the server's ``ProfileContent`` type
    # (see ai-sessions/pkg/api/types.go).
    _PROFILE_SCALAR_FIELDS: tuple[str, ...] = (
        "allowed_tools", "denied_tools", "permission_mode",
        "model", "effort", "max_turns", "max_budget_usd", "task_budget_tokens",
        "ttl_seconds", "one_shot", "plugins", "system_prompt_suffix",
    )

    # Reasoning effort levels accepted by ai-sessions, lowest to highest.
    # Unset (None) sends nothing and leaves the model's own default.
    EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

    def start_session(self, definition_name: str, prompt: str | None = None,
                      name: str | None = None,
                      idempotent_key: str | None = None,
                      data: dict[str, Any] | None = None,
                      *,
                      model: str | None = None,
                      effort: str | None = None,
                      max_turns: int | None = None,
                      max_budget_usd: float | None = None,
                      task_budget_tokens: int | None = None,
                      ttl_seconds: int | None = None,
                      one_shot: bool | None = None,
                      permission_mode: str | None = None,
                      allowed_tools: list[str] | None = None,
                      denied_tools: list[str] | None = None,
                      plugins: list[str] | None = None,
                      environment: dict[str, str] | None = None,
                      system_prompt_suffix: str | None = None,
                      anthropic_key: str | None = None,
                      provider: str | None = None,
                      credentials: dict[str, str] | None = None,
                      lc_api_key: str | None = None,
                      lc_uid: str | None = None) -> dict[str, Any]:
        """Start an AI session using an ai_agent Hive definition as template.

        The definition stored in the ``ai_agent`` hive is treated as a
        template.  Any keyword arguments supplied here override the
        corresponding fields from the template.  ``environment`` is
        *merged* (override values win for matching keys); all other
        overrides *replace* the template value outright.

        Override values may be literal strings or ``hive://secret/<name>``
        references (same semantics as D&R rules); references are
        resolved automatically before the request is sent.

        Args:
            definition_name: Name of the ai_agent hive record to use as
                template.  Accepts either a bare record key (``my-agent``)
                or the ``hive://ai_agent/<name>`` URI form used by the
                D&R ``start ai agent`` action; the prefix is stripped and
                both resolve to the same record.
            prompt: Replace the prompt from the definition.
            name: Replace the session name.
            idempotent_key: Deduplication key.
            data: Dict appended to the prompt as yaml event data (for
                standalone CLI invocations that lack a D&R event).

        Keyword Args:
            model: Replace the model (provider-specific, e.g.
                ``claude-sonnet-4-6``, ``gpt-5.2``, ``openai/gpt-5-mini``).
            effort: Replace the reasoning effort (one of
                :attr:`EFFORT_LEVELS`: ``low``, ``medium``, ``high``,
                ``xhigh``, ``max``).  Higher levels think longer: better
                on hard investigations, but slower and more tokens on the
                AI provider's bill.  ``None`` keeps the template's value;
                ``""`` clears it so the model's own default applies.
                Passed through as is; the server validates it.
            max_turns: Replace the maximum number of agent turns.
            max_budget_usd: Replace the hard USD cost cap.
            task_budget_tokens: Replace the per-task token budget.
            ttl_seconds: Replace the session time-to-live.
            one_shot: When True, session auto-terminates after the
                initial prompt is complete.  Use ``False`` to force the
                template's one_shot off.
            permission_mode: Replace the permission mode
                (``acceptEdits``, ``plan``, ``bypassPermissions``).
            allowed_tools: Replace the allowed tools list.
            denied_tools: Replace the denied tools list.
            plugins: Replace the enabled plugins list.
            environment: Env vars merged with the template's environment;
                override values win on conflicts.  Values may be
                ``hive://secret/<name>`` references.
            system_prompt_suffix: Replace the text appended to the end of
                the session's system prompt.  Use it for fixed
                instructions: unlike ``prompt`` (the first message, sent
                with the event data), it is the same in every session
                of the template, so the AI provider's prompt cache can
                reuse it.  ``None`` keeps the template's value; ``""``
                clears it.  Sent as is (not templated); the server caps
                it at 65536 bytes.
            anthropic_key: Replace the Anthropic API key.  May be a
                literal key or a ``hive://secret/<name>`` reference.
            provider: Replace the template's LLM provider (e.g.
                ``anthropic``, ``openai``, ``google``, ``openrouter``).
                Not validated client-side — the server owns the provider
                list, so new providers need no SDK change.
            credentials: Replace the template's provider-agnostic
                ``credentials`` map (flat KEY→VALUE, optional ``auth``
                discriminator).  Values may be ``hive://secret/<name>``
                references; every value is resolved before sending.  The
                keys are forwarded verbatim for the server to interpret.
            lc_api_key: Replace the LC API key (literal or secret ref).
            lc_uid: Replace the LC user ID (literal or secret ref).

        Credential source precedence (first match wins): the
        ``credentials`` override, the ``anthropic_key`` override, the
        record's ``provider``/``credentials`` envelope, the record's
        record's ``anthropic_secret`` (kept ahead of bedrock/vertex so legacy
        combo records don't switch providers on upgrade), then the legacy
        ``bedrock`` block, then the legacy ``vertex`` block.

        Returns:
            dict: Session creation response with session_id and status.
        """
        from .hive import Hive

        # Accept both a bare record key and the hive://ai_agent/<name> URI
        # form (the form the D&R 'start ai agent' action references), so the
        # same identifier works from a rule and from the CLI/SDK.
        _HIVE_PREFIX = "hive://ai_agent/"
        if definition_name.startswith(_HIVE_PREFIX):
            definition_name = definition_name[len(_HIVE_PREFIX):]

        # Fetch the ai_agent definition; treat its fields as the template
        # that overrides stack on top of.
        record = Hive(self._org, "ai_agent").get(definition_name)
        defn = record.data or {}

        # ------------------------------------------------------------------
        # Provider credential source selection.
        #
        # The server accepts either the legacy inline ``anthropic_key`` or
        # the provider-agnostic envelope: ``provider`` + ``credentials`` (a
        # flat map the server projects onto its typed credential fields —
        # see ai-sessions pkg/api SessionRequest.ApplyCredentialsMap). This
        # SDK deliberately carries NO per-provider knowledge: whatever keys
        # the record or caller provides are secret-resolved and forwarded
        # verbatim, so adding a provider requires no SDK change.
        #
        # The legacy ``bedrock`` / ``vertex`` record blocks are adapted into
        # the envelope here (they were previously dropped on the floor and
        # the request failed with "anthropic_key is required").
        # ------------------------------------------------------------------
        def _bedrock_to_credentials(block: dict[str, Any]) -> dict[str, str]:
            creds: dict[str, str] = {"auth": "bedrock"}
            if block.get("region"):
                creds["region"] = block["region"]
            for src, dst in (("access_key_id_secret", "access_key_id"),
                             ("secret_access_key_secret", "secret_access_key"),
                             ("session_token_secret", "session_token"),
                             ("bearer_token_secret", "bearer_token")):
                if block.get(src):
                    creds[dst] = self._resolve_secret(block[src])
            return creds

        def _vertex_to_credentials(block: dict[str, Any]) -> dict[str, str]:
            creds: dict[str, str] = {"auth": "vertex"}
            if block.get("project_id"):
                creds["project_id"] = block["project_id"]
            if block.get("region"):
                creds["region"] = block["region"]
            if block.get("service_account_json_secret"):
                creds["service_account_json"] = self._resolve_secret(
                    block["service_account_json_secret"])
            return creds

        provider_final: str | None = provider or defn.get("provider") or None
        credentials_final: dict[str, str] | None = None
        anthropic_key_final = ""

        if credentials is not None:
            credentials_final = self._resolve_map_secrets(dict(credentials))
        elif anthropic_key is not None:
            anthropic_key_final = self._resolve_secret(anthropic_key)
        elif defn.get("credentials"):
            credentials_final = self._resolve_map_secrets(dict(defn["credentials"]))
        elif defn.get("anthropic_secret"):
            # Precedence deliberate: legacy records could historically carry
            # anthropic_secret ALONGSIDE a bedrock/vertex block (the old
            # validator never excluded that combination), and every launcher
            # ran anthropic while dropping the other blocks. Now that the
            # bedrock/vertex adapters work, anthropic_secret must keep
            # winning on combo records or their provider silently flips on
            # upgrade. New writes can't create combos (hive n-way rule).
            anthropic_key_final = self._resolve_secret(defn["anthropic_secret"])
        elif defn.get("bedrock"):
            provider_final = provider_final or "anthropic"
            credentials_final = _bedrock_to_credentials(defn["bedrock"])
        elif defn.get("vertex"):
            provider_final = provider_final or "anthropic"
            credentials_final = _vertex_to_credentials(defn["vertex"])
        else:
            anthropic_key_final = self._resolve_secret(
                defn.get("anthropic_secret", ""))

        lc_api_key_final = self._resolve_secret(
            lc_api_key if lc_api_key is not None
            else defn.get("lc_api_key_secret", "")
        )
        lc_uid_final = self._resolve_secret(
            lc_uid if lc_uid is not None
            else defn.get("lc_uid_secret", "")
        )

        # Fall back to the caller's own API key if nothing else produced one.
        if not lc_api_key_final:
            lc_api_key_final = self.client._api_key

        # Build the profile section by copying template fields verbatim.
        profile: dict[str, Any] = {}
        for field in self._PROFILE_SCALAR_FIELDS:
            if field in defn:
                profile[field] = defn[field]

        # Apply scalar / list overrides.  A None override means "keep template".
        scalar_overrides: dict[str, Any] = {
            "model": model,
            "effort": effort,
            "max_turns": max_turns,
            "max_budget_usd": max_budget_usd,
            "task_budget_tokens": task_budget_tokens,
            "ttl_seconds": ttl_seconds,
            "one_shot": one_shot,
            "permission_mode": permission_mode,
            "allowed_tools": allowed_tools,
            "denied_tools": denied_tools,
            "plugins": plugins,
            "system_prompt_suffix": system_prompt_suffix,
        }
        for field, value in scalar_overrides.items():
            if value is not None:
                profile[field] = value
        # An empty effort means the model's own default: send nothing.
        if not profile.get("effort"):
            profile.pop("effort", None)
        # An empty suffix means none: send nothing.
        if not profile.get("system_prompt_suffix"):
            profile.pop("system_prompt_suffix", None)

        # Environment: merge template + overrides (override wins on key collision).
        template_env = defn.get("environment") or {}
        if template_env or environment:
            merged_env: dict[str, str] = {}
            merged_env.update(template_env)
            if environment:
                merged_env.update(environment)
            profile["environment"] = self._resolve_map_secrets(merged_env)

        # Resolve secrets in MCP server configs (not currently overridable
        # from the CLI -- the template wins).
        if defn.get("mcp_servers"):
            resolved_servers: dict[str, Any] = {}
            for srv_name, srv_cfg in defn["mcp_servers"].items():
                srv = dict(srv_cfg)
                if srv.get("headers"):
                    srv["headers"] = self._resolve_map_secrets(srv["headers"])
                if srv.get("env"):
                    srv["env"] = self._resolve_map_secrets(srv["env"])
                resolved_servers[srv_name] = srv
            profile["mcp_servers"] = resolved_servers

        # Build the final prompt, optionally appending supplied data.
        final_prompt = prompt or defn.get("prompt", "")
        if data:
            import yaml
            final_prompt += "\n\nEvent data:\n```yaml\n" + yaml.safe_dump(data, default_flow_style=False).rstrip("\n") + "\n```"

        # Build the request body.  The envelope and the legacy inline field
        # are mutually exclusive on the server, so exactly one is emitted.
        request_body: dict[str, Any] = {
            "prompt": final_prompt,
            "trigger_source": "cli",
        }
        if credentials_final is not None:
            if provider_final:
                request_body["provider"] = provider_final
            request_body["credentials"] = credentials_final
        else:
            # Legacy path: anthropic_key stays unconditional (empty string
            # included) for wire compatibility with existing deployments.
            request_body["anthropic_key"] = anthropic_key_final
            if provider_final:
                request_body["provider"] = provider_final
        if lc_api_key_final:
            request_body["lc_api_key"] = lc_api_key_final
        if lc_uid_final:
            request_body["lc_uid"] = lc_uid_final
        if name or defn.get("name"):
            request_body["name"] = name or defn["name"]
        if idempotent_key:
            request_body["idempotent_key"] = idempotent_key
        if profile:
            request_body["profile"] = profile

        extra = self._org_auth_headers()

        # Use the raw API key when available (works with current and future
        # ai-sessions deployments).  Fall back to JWT auth for OAuth users
        # (requires OrgDualAuthMiddleware on the server side).
        if self.client._api_key is not None:
            extra["Authorization"] = f"Bearer {self.client._api_key}"
            return self.client.request(
                "POST", "v1/api/sessions",
                raw_body=json.dumps(request_body).encode(),
                content_type="application/json",
                is_no_auth=True,
                alt_root=self._get_ai_url(),
                extra_headers=extra,
            )

        return self.client.request(
            "POST", "v1/api/sessions",
            raw_body=json.dumps(request_body).encode(),
            content_type="application/json",
            alt_root=self._get_ai_url(),
            extra_headers=extra,
        )

    def generate_dr_rule(self, description: str) -> dict[str, Any]:
        """Generate a complete D&R rule from a natural language description.

        Args:
            description: Natural language description of the desired rule.

        Returns:
            dict: Generated rule with detect and respond components.
        """
        return self.client.request("POST", "ai/dr",
                                   params={"query": description})

    def generate_detection(self, description: str) -> dict[str, Any]:
        """Generate a detection component from a natural language description.

        Args:
            description: Natural language description of the detection logic.

        Returns:
            dict: Generated detection component.
        """
        return self.client.request("POST", "ai/detection",
                                   params={"query": description})

    def generate_response(self, description: str) -> dict[str, Any]:
        """Generate a response component from a natural language description.

        Args:
            description: Natural language description of the response action.

        Returns:
            dict: Generated response component.
        """
        return self.client.request("POST", "ai/response",
                                   params={"query": description})

    def generate_lcql(self, description: str) -> dict[str, Any]:
        """Generate an LCQL query from a natural language description.

        Args:
            description: Natural language description of the query.

        Returns:
            dict: Generated LCQL query.
        """
        return self.client.request("POST", "ai/lcql",
                                   params={"query": description})

    def generate_sensor_selector(self, description: str) -> dict[str, Any]:
        """Generate a sensor selector from a natural language description.

        Args:
            description: Natural language description of the target sensors.

        Returns:
            dict: Generated sensor selector expression.
        """
        return self.client.request("POST", "ai/sensor_selector",
                                   params={"query": description})

    def generate_playbook(self, description: str) -> dict[str, Any]:
        """Generate a Python playbook from a natural language description.

        Args:
            description: Natural language description of the playbook logic.

        Returns:
            dict: Generated Python playbook code.
        """
        return self.client.request("POST", "ai/playbook/python",
                                   params={"query": description})

    def summarize_detection(self, detection_data: dict[str, Any]) -> dict[str, Any]:
        """Generate a human-readable summary of a detection.

        Args:
            detection_data: Detection data dict to summarize.

        Returns:
            dict: Human-readable summary.
        """
        return self.client.request("POST", "ai/det_summary",
                                   params={"query": json.dumps(detection_data)})

    # ------------------------------------------------------------------
    # Org-scoped AI Session management
    # ------------------------------------------------------------------

    def _org_request(self, verb: str, path: str,
                     query_params: dict[str, str] | None = None,
                     ) -> dict[str, Any]:
        """Make an authenticated request to the ai-sessions org endpoints.

        The org endpoints accept both API keys and JWTs via
        OrgDualAuthMiddleware. We send the raw API key when available
        (same pattern as start_session) for maximum compatibility.
        """
        extra: dict[str, str] = self._org_auth_headers()
        if self.client._api_key is not None:
            extra["Authorization"] = f"Bearer {self.client._api_key}"
            return self.client.request(
                verb, path,
                query_params=query_params,
                is_no_auth=True,
                alt_root=self._get_ai_url(),
                extra_headers=extra,
            )
        return self.client.request(
            verb, path,
            query_params=query_params,
            alt_root=self._get_ai_url(),
            extra_headers=extra,
        )

    def list_sessions_page(self, status: str | None = None,
                           limit: int | None = None,
                           cursor: str | None = None,
                           ) -> dict[str, Any]:
        """Fetch a single page of AI sessions for the organization.

        Prefer :meth:`list_sessions` unless you specifically need raw
        pagination control (e.g. resuming from a stored cursor).

        Args:
            status: Filter by session status (running, ended, starting).
            limit: Max results per page (1-200, server default if unset).
            cursor: Pagination cursor from a previous response.

        Returns:
            dict with ``sessions`` list and ``next_cursor`` string.
        """
        qp: dict[str, str] = {}
        if status:
            qp["status"] = status
        if limit is not None:
            qp["limit"] = str(limit)
        if cursor:
            qp["cursor"] = cursor
        return self._org_request("GET", "v1/org/sessions",
                                 query_params=qp or None)

    def list_sessions(self, status: str | None = None,
                      limit: int | None = None,
                      page_size: int | None = None,
                      ) -> Generator[dict[str, Any], None, None]:
        """Iterate AI sessions for the organization, draining pagination.

        Args:
            status: Filter by session status (running, ended, starting).
            limit: Total cap on yielded sessions across all pages.
            page_size: Per-request page size sent to the server
                (1-200, server default if unset).

        Yields:
            dict: Session records.
        """
        cursor: str | None = None
        n_returned = 0
        while True:
            resp = self.list_sessions_page(status=status, limit=page_size,
                                           cursor=cursor)
            for s in resp.get("sessions", []) or []:
                yield s
                n_returned += 1
                if limit is not None and n_returned >= limit:
                    return
            cursor = resp.get("next_cursor") or None
            if not cursor:
                return

    def get_session(self, session_id: str) -> dict[str, Any]:
        """Get details of a specific AI session.

        Args:
            session_id: The session ID.

        Returns:
            dict with ``session`` object.
        """
        return self._org_request("GET", f"v1/org/sessions/{session_id}")

    def terminate_session(self, session_id: str) -> dict[str, Any]:
        """Terminate a running AI session.

        Args:
            session_id: The session ID to terminate.

        Returns:
            dict with ``terminated: true``.
        """
        return self._org_request("DELETE", f"v1/org/sessions/{session_id}")

    def get_session_history(self, session_id: str) -> dict[str, Any]:
        """Get the conversation history of an AI session.

        Args:
            session_id: The session ID.

        Returns:
            dict with ``messages`` list.
        """
        return self._org_request("GET", f"v1/org/sessions/{session_id}/history")

    def get_session_full_history_url(self, session_id: str) -> dict[str, Any]:
        """Get a short-lived signed URL for the full transcript of an ended session.

        The plain history endpoint only returns the most recent part of a
        conversation; this one covers the whole session.

        Args:
            session_id: The session ID.

        Returns:
            dict with ``url`` (signed GET URL, valid ~15 minutes),
            ``expires_at``, ``size_bytes``, ``content_type`` and ``filename``.

        Raises:
            ApiError: With status 409 (``response_body["error"] ==
                "session_running"``) while the session is still running.
            NotFoundError: If the session is unknown or past retention.
        """
        return self._org_request(
            "GET", f"v1/org/sessions/{session_id}/history/full")

    def download_session_full_history(self, session_id: str, path: str) -> dict[str, Any]:
        """Download the full transcript of an ended session to a local file.

        The file is gzip-compressed JSON (``{"session_id": ..., "messages":
        [...]}``). The signed URL is fetched with a bare HTTP GET, without
        LimaCharlie credentials: it is a pre-signed object-storage link.

        Args:
            session_id: The session ID.
            path: Local file to write.

        Returns:
            dict: The signed-URL response (see
            :meth:`get_session_full_history_url`) with ``path`` and
            ``bytes_written`` added.

        Raises:
            ApiError: With status 409 while the session is still running.
            NotFoundError: If the session is unknown or past retention.
        """
        info = self.get_session_full_history_url(session_id)
        return self._download_signed(info, path)

    def get_user_session_full_history_url(self, session_id: str) -> dict[str, Any]:
        """Get a signed URL for the full transcript of an ended user-owned session.

        Args:
            session_id: The session ID.

        Returns:
            dict with ``url`` (signed GET URL, valid ~15 minutes),
            ``expires_at``, ``size_bytes``, ``content_type`` and ``filename``.

        Raises:
            ApiError: With status 409 (``response_body["error"] ==
                "session_running"``) while the session is still running.
            NotFoundError: If the session is unknown or past retention.
        """
        return self._user_request(
            "GET", f"v1/sessions/{session_id}/history/full")

    def download_user_session_full_history(self, session_id: str, path: str) -> dict[str, Any]:
        """Download the full transcript of an ended user-owned session to a file.

        Same file format and guarantees as
        :meth:`download_session_full_history`.

        Args:
            session_id: The session ID.
            path: Local file to write.

        Returns:
            dict: The signed-URL response with ``path`` and
            ``bytes_written`` added.

        Raises:
            ApiError: With status 409 while the session is still running.
            NotFoundError: If the session is unknown or past retention.
        """
        info = self.get_user_session_full_history_url(session_id)
        return self._download_signed(info, path)

    @staticmethod
    def _download_signed(info: dict[str, Any], path: str) -> dict[str, Any]:
        """Fetch a signed full-history URL from ``info`` into ``path`` atomically."""
        url = info.get("url")
        if not url:
            raise ApiError(
                f"server returned no download URL: {info}",
                response_body=info,
            )
        if urlparse(url).scheme != "https":
            raise ApiError(
                "server returned a non-https download URL",
                response_body=info,
            )
        expected = info.get("size_bytes")
        written = 0
        # Download beside the target and rename on success so a failed or
        # cut-off transfer never leaves a partial file or clobbers a good one.
        fd, tmp = tempfile.mkstemp(
            prefix=".ai-session-", dir=os.path.dirname(os.path.abspath(path)))
        try:
            with os.fdopen(fd, "wb") as out, \
                    urlopen(url, timeout=300,
                            context=_create_ssl_context()) as body:
                while True:
                    chunk = body.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
            if expected is not None and written != expected:
                raise ApiError(
                    f"full history download incomplete: got {written} of "
                    f"{expected} bytes",
                )
            os.replace(tmp, path)
        except HTTPError as e:
            raise ApiError(
                f"full history download failed: HTTP {e.code}",
                status_code=e.code,
            ) from e
        except ApiError:
            raise
        except OSError as e:
            # URLError, timeouts and SSL errors are all OSError subclasses.
            raise ApiError(f"full history download failed: {e}") from e
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return {**info, "path": path, "bytes_written": written}

    def attach_session(self, session_id: str, *,
                       read_only: bool = False) -> "SessionAttachment":
        """Open a WebSocket attachment to a running AI session.

        The returned object is an async context manager yielding parsed
        JSON messages from the session.  See
        :mod:`limacharlie.sdk.ai_session` for the full protocol and
        helper classes.

        Args:
            session_id: The session to attach to.
            read_only: Use the org-scoped read-only endpoint instead of
                the owner-interactive one.  Required when the caller
                does not own the session.

        Returns:
            A :class:`SessionAttachment` instance.  Use ``async with``
            to connect, and :meth:`~SessionAttachment.messages` to
            iterate over streaming messages.
        """
        from .ai_session import SessionAttachment
        return SessionAttachment(self, session_id, read_only=read_only)

    def list_usage_identities(self) -> dict[str, Any]:
        """List all API key identities with AI session usage data.

        Returns:
            dict with ``identities`` list of strings.
        """
        return self._org_request("GET", "v1/org/usage/identities")

    def get_usage(self, identity: str) -> dict[str, Any]:
        """Get hourly token and cost usage for a specific API key identity.

        Args:
            identity: The API key identity name.

        Returns:
            dict with ``identity`` string and ``usage`` list of data points.
        """
        return self._org_request("GET", f"v1/org/usage/identities/{identity}")

    # ------------------------------------------------------------------
    # User-scoped endpoints: registration, Claude credential management,
    # and user-owned session creation.  Unlike the org endpoints above,
    # these identify the caller by their JWT's UID only and never carry
    # X-LC-OID.  They back the ``limacharlie ai chat`` and
    # ``limacharlie ai auth claude`` commands.
    # ------------------------------------------------------------------

    def _user_request(self, verb: str, path: str,
                      raw_body: bytes | None = None,
                      query_params: dict[str, str] | None = None,
                      ) -> dict[str, Any]:
        """Call an ai-sessions user-scoped endpoint with the caller's JWT.

        User-scoped endpoints on ai-sessions identify the caller via
        ``claims.UID()`` alone; sending X-LC-OID is unnecessary here
        and the routes don't accept raw API keys.
        """
        kwargs: dict[str, Any] = {"alt_root": self._get_ai_url()}
        if raw_body is not None:
            kwargs["raw_body"] = raw_body
            kwargs["content_type"] = "application/json"
        if query_params:
            kwargs["query_params"] = query_params
        return self.client.request(verb, path, **kwargs)

    def register_user(self) -> dict[str, Any]:
        """Register the authenticated user with ai-sessions (idempotent).

        Required once per UID before creating user-owned sessions or
        storing Claude credentials.  Safe to call repeatedly: the
        server returns the same ``registered_at`` on subsequent calls.

        Returns:
            dict with ``registered: true`` and ``registered_at``.
        """
        return self._user_request("POST", "v1/register", raw_body=b"")

    def claude_auth_status(self) -> dict[str, Any]:
        """Return whether the authenticated user has Claude credentials stored.

        Returns:
            dict with ``has_credentials`` (bool) and, when True,
            ``credential_type`` (``"oauth"`` or ``"apikey"``) and
            ``created_at`` (ISO-8601 string).
        """
        return self._user_request("GET", "v1/auth/claude/status")

    def claude_login_start(self) -> dict[str, Any]:
        """Begin the browser OAuth flow for storing a Claude OAuth token.

        Starts a pooled OAuth job on the server side; the returned
        ``oauth_session_id`` must be passed to
        :meth:`claude_login_get_url` (poll) and
        :meth:`claude_login_submit_code`.

        Returns:
            dict with ``oauth_session_id``, ``expires_in`` (seconds),
            and a user-facing ``message``.
        """
        return self._user_request("POST", "v1/auth/claude/start", raw_body=b"")

    def claude_login_get_url(self, oauth_session_id: str) -> dict[str, Any]:
        """Poll for the browser URL that completes the OAuth flow.

        The server spins up a headless browser that produces the URL;
        the first few calls typically return ``status="pending"`` until
        the URL is ready.

        Args:
            oauth_session_id: The ID returned from :meth:`claude_login_start`.

        Returns:
            dict with ``status`` (``pending``/``ready``/``failed``) and
            ``url`` when ``status="ready"``.
        """
        return self._user_request(
            "GET", "v1/auth/claude/url",
            query_params={"session_id": oauth_session_id},
        )

    def claude_login_submit_code(self, oauth_session_id: str,
                                 code: str) -> dict[str, Any]:
        """Complete the OAuth flow by submitting the code from the browser.

        Args:
            oauth_session_id: The ID returned from :meth:`claude_login_start`.
            code: The authorization code copied from the browser.

        Returns:
            dict with ``success`` and ``status`` (``completed`` on success).
        """
        body = json.dumps({
            "session_id": oauth_session_id,
            "code": code,
        }).encode()
        return self._user_request("POST", "v1/auth/claude/code", raw_body=body)

    def claude_set_apikey(self, api_key: str) -> dict[str, Any]:
        """Store a raw Anthropic API key for the authenticated user.

        Args:
            api_key: A literal Anthropic API key.  ``hive://secret/<name>``
                references are resolved before the request is sent.

        Returns:
            dict with ``success: true``.
        """
        resolved = self._resolve_secret(api_key)
        body = json.dumps({"api_key": resolved}).encode()
        return self._user_request("POST", "v1/auth/claude/apikey",
                                  raw_body=body)

    def claude_logout(self) -> dict[str, Any]:
        """Remove the authenticated user's stored Claude credentials."""
        return self._user_request("DELETE", "v1/auth/claude")

    def list_user_sessions_page(self, status: str | None = None,
                                limit: int | None = None,
                                cursor: str | None = None,
                                ) -> dict[str, Any]:
        """Fetch a single page of user-owned sessions.

        Prefer :meth:`list_user_sessions` unless you specifically need
        raw pagination control (e.g. resuming from a stored cursor).

        Args:
            status: Filter by session status (running, ended, starting).
            limit: Max results per page.
            cursor: Pagination cursor from a previous response.

        Returns:
            dict with ``sessions`` list and ``next_cursor`` string.
        """
        qp: dict[str, str] = {}
        if status:
            qp["status"] = status
        if limit is not None:
            qp["limit"] = str(limit)
        if cursor:
            qp["cursor"] = cursor
        return self._user_request("GET", "v1/sessions",
                                  query_params=qp or None)

    def list_user_sessions(self, status: str | None = None,
                           limit: int | None = None,
                           page_size: int | None = None,
                           ) -> Generator[dict[str, Any], None, None]:
        """Iterate sessions owned by the authenticated user.

        Mirrors :meth:`list_sessions` but hits the user-scoped
        ``GET /v1/sessions`` route, so it sees sessions created via
        :meth:`create_user_session` / ``ai chat`` instead of org-scoped
        sessions started via :meth:`start_session` / ``ai start-session``.

        Args:
            status: Filter by session status (running, ended, starting).
            limit: Total cap on yielded sessions across all pages.
            page_size: Per-request page size sent to the server
                (server default if unset).

        Yields:
            dict: Session records.
        """
        cursor: str | None = None
        n_returned = 0
        while True:
            resp = self.list_user_sessions_page(status=status, limit=page_size,
                                                cursor=cursor)
            for s in resp.get("sessions", []) or []:
                yield s
                n_returned += 1
                if limit is not None and n_returned >= limit:
                    return
            cursor = resp.get("next_cursor") or None
            if not cursor:
                return

    def get_user_session(self, session_id: str) -> dict[str, Any]:
        """Get details of a user-owned session.

        Args:
            session_id: The session ID.

        Returns:
            dict with ``session`` object.
        """
        return self._user_request("GET", f"v1/sessions/{session_id}")

    def terminate_user_session(self, session_id: str) -> dict[str, Any]:
        """Terminate a running user-owned session.

        Args:
            session_id: The session ID to terminate.

        Returns:
            dict with ``terminated: true``.
        """
        return self._user_request("DELETE", f"v1/sessions/{session_id}")

    def get_user_session_history(self, session_id: str) -> dict[str, Any]:
        """Get the conversation history of a user-owned session.

        Args:
            session_id: The session ID.

        Returns:
            dict with ``messages`` list.
        """
        return self._user_request("GET", f"v1/sessions/{session_id}/history")

    def create_user_session(self, *,
                            name: str | None = None,
                            idempotent_key: str | None = None,
                            model: str | None = None,
                            effort: str | None = None,
                            max_turns: int | None = None,
                            max_budget_usd: float | None = None,
                            task_budget_tokens: int | None = None,
                            one_shot: bool | None = None,
                            permission_mode: str | None = None,
                            allowed_tools: list[str] | None = None,
                            denied_tools: list[str] | None = None,
                            plugins: list[str] | None = None,
                            ) -> dict[str, Any]:
        """Create a user-owned AI session (interactive chat).

        Unlike :meth:`start_session` (org-scoped, runs an ai_agent
        template), this creates a bare interactive session owned by the
        authenticated UID.  Use :meth:`attach_session` to send prompts.

        The caller must have Claude credentials stored
        (:meth:`claude_set_apikey` or :meth:`claude_login_start`).

        Keyword Args mirror the :class:`CreateSessionRequest` fields
        accepted by ``POST /v1/sessions`` on ai-sessions (see
        ``internal/sessionmanager/models.go``).  ``effort`` is the
        reasoning effort (one of :attr:`EFFORT_LEVELS`); ``None`` or ``""``
        sends nothing and leaves the model's own default.

        Returns:
            dict representation of the created session (``id``,
            ``status``, ``created_at``, ...).
        """
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if idempotent_key is not None:
            body["idempotent_key"] = idempotent_key
        if model is not None:
            body["model"] = model
        if effort:
            body["effort"] = effort
        if max_turns is not None:
            body["max_turns"] = max_turns
        if max_budget_usd is not None:
            body["max_budget_usd"] = max_budget_usd
        if task_budget_tokens is not None:
            body["task_budget_tokens"] = task_budget_tokens
        if one_shot is not None:
            body["one_shot"] = one_shot
        if permission_mode is not None:
            body["permission_mode"] = permission_mode
        if allowed_tools is not None:
            body["allowed_tools"] = allowed_tools
        if denied_tools is not None:
            body["denied_tools"] = denied_tools
        if plugins is not None:
            body["plugins"] = plugins
        return self._user_request("POST", "v1/sessions",
                                  raw_body=json.dumps(body).encode())
