"""Tests for limacharlie.sdk.workflows (Workflows, experimental)."""

import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest

from limacharlie.client import Client
from limacharlie.errors import RateLimitError, ValidationError, error_from_status_code
from limacharlie.sdk import workflows as wf_mod
from limacharlie.sdk.hive import HiveRecord
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.workflows import (
    Workflows,
    WorkflowsError,
    build_policy,
    decode_source,
    source_sha256,
)

OID = "11111111-2222-3333-4444-555555555555"
RUN_ID = "a" * 64

# Bytes a reformatting step would change: CRLF, a tab, trailing spaces, a
# non-ASCII character, an escaped NUL and a final newline.
SOURCE = (
    '{\r\n\t"schema": 1,  \r\n  "inputs": {"name": "string"},\n'
    '  "steps": [{"id": "greet", "use": "transform", "with": {"text": "héllo \\u0000 \U0001F600"}}]\n}\n'
)
SOURCE_SHA = hashlib.sha256(SOURCE.encode("utf-8")).hexdigest()


@pytest.fixture
def mock_org():
    org = MagicMock()
    org.oid = OID
    org.client = MagicMock()
    org.client.request.return_value = {"run_id": RUN_ID, "state": "ready", "sha256": SOURCE_SHA}
    return org


@pytest.fixture
def wf(mock_org):
    return Workflows(mock_org)


@pytest.fixture
def hive():
    """The Hive the SDK reads records from."""
    with patch.object(wf_mod, "Hive") as cls:
        h = MagicMock()
        cls.return_value = h
        yield cls, h


def _call(mock_org):
    call = mock_org.client.request.call_args
    return call.args[0], call.args[1], call.kwargs


def _body(kwargs):
    return json.loads(kwargs["raw_body"])


class TestDigest:
    def test_digest_covers_the_exact_bytes(self):
        assert source_sha256(SOURCE) == SOURCE_SHA
        assert source_sha256(SOURCE.encode("utf-8")) == SOURCE_SHA
        # One byte less (no final newline) is another digest.
        assert source_sha256(SOURCE[:-1]) != SOURCE_SHA

    def test_decode_keeps_crlf_bom_and_final_newline(self):
        raw = b"\xef\xbb\xbf" + SOURCE.encode("utf-8")
        assert decode_source(raw).encode("utf-8") == raw

    def test_decode_refuses_invalid_utf8(self):
        with pytest.raises(ValidationError, match="not valid UTF-8"):
            decode_source(b"{\xff}")


class TestAuthoringRoutes:
    def test_catalog(self, wf, mock_org):
        mock_org.client.request.return_value = {"schema": 1}
        assert wf.get_catalog() == {"schema": 1}
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("GET", f"workflows/{OID}/catalog")
        assert "raw_body" not in kwargs

    def test_validate_sends_the_exact_source_and_keeps_it_out_of_debug(self, wf, mock_org):
        wf.validate(SOURCE)
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/validate")
        assert _body(kwargs) == {"source": SOURCE}
        assert kwargs["content_type"] == "application/json"
        assert kwargs["redact_body"] is True
        # A read may be re-sent by the client.
        assert "retry_gateway_timeout" not in kwargs

    def test_simulate_omits_optional_fields(self, wf, mock_org):
        wf.simulate(SOURCE)
        assert _body(_call(mock_org)[2]) == {"source": SOURCE}

    def test_simulate_with_inputs_and_mocks(self, wf, mock_org):
        mocks = {"lookup": {"hostname": "h1"}, "review": {"decision": "approve"}}
        wf.simulate(SOURCE, inputs={"name": "x"}, mocks=mocks)
        verb, path, kwargs = _call(mock_org)
        assert path == f"workflows/{OID}/simulate"
        assert _body(kwargs) == {"source": SOURCE, "inputs": {"name": "x"}, "mocks": mocks}
        assert kwargs["redact_body"] is True

    @pytest.mark.parametrize("mocks", [{"lookup": "h1"}, ["x"]])
    def test_simulate_refuses_malformed_mocks(self, wf, mock_org, mocks):
        with pytest.raises(ValidationError):
            wf.simulate(SOURCE, mocks=mocks)
        mock_org.client.request.assert_not_called()

    def test_import_story_is_a_read_with_the_raw_story(self, wf, mock_org):
        story = '{"agents": [], "links": []}\n'
        mock_org.client.request.return_value = {"compatible": False, "issues": []}
        wf.import_story(story)
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/import/tines")
        assert _body(kwargs) == {"story": story}
        assert "retry_gateway_timeout" not in kwargs

    def test_request_over_one_mib_is_refused_locally(self, wf, mock_org):
        with pytest.raises(ValidationError, match="limit is 1048576"):
            wf.import_story('"' + "x" * (1 << 20) + '"')
        mock_org.client.request.assert_not_called()

    def test_oversized_source_is_refused_locally(self, wf, mock_org):
        with pytest.raises(ValidationError, match="limit is 131072"):
            wf.validate("{" + " " * (128 * 1024) + "}")
        mock_org.client.request.assert_not_called()

    def test_oversized_inputs_are_refused_locally(self, wf, mock_org):
        with pytest.raises(ValidationError, match="limit is 65536"):
            wf.simulate(SOURCE, inputs={"name": "x" * (64 * 1024)})
        mock_org.client.request.assert_not_called()

    def test_nan_is_refused(self, wf, mock_org):
        with pytest.raises(ValidationError, match="JSON cannot carry"):
            wf.simulate(SOURCE, inputs={"n": float("nan")})


class TestRunRoutes:
    def test_start_is_a_write_sent_once(self, wf, mock_org):
        mock_org.client.request.return_value = {"run_id": RUN_ID, "state": "ready", "sha256": SOURCE_SHA}
        out = wf.start_run("inventory", "enrollment-42", inputs={"sid": "s"})
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/runs")
        assert _body(kwargs) == {"workflow": "inventory", "idempotency_key": "enrollment-42", "inputs": {"sid": "s"}}
        assert kwargs["retry_gateway_timeout"] is False
        assert kwargs["retry_quota_errors"] is False
        assert kwargs["redact_body"] is True
        assert out["run_id"] == RUN_ID

    @pytest.mark.parametrize("key", ["", "k\n", "k​", "é" * 65, None])
    def test_start_refuses_a_bad_idempotency_key(self, wf, mock_org, key):
        with pytest.raises(ValidationError):
            wf.start_run("inventory", key)
        mock_org.client.request.assert_not_called()

    def test_start_accepts_a_128_byte_key(self, wf, mock_org):
        wf.start_run("inventory", "é" * 64)
        assert _body(_call(mock_org)[2])["idempotency_key"] == "é" * 64

    @pytest.mark.parametrize("name", ["Inventory", "1abc", "a" * 65, "a/b", ""])
    def test_start_refuses_a_bad_workflow_name(self, wf, mock_org, name):
        with pytest.raises(ValidationError):
            wf.start_run(name, "k")

    def test_get_run(self, wf, mock_org):
        wf.get_run(RUN_ID)
        verb, path, _ = _call(mock_org)
        assert (verb, path) == ("GET", f"workflows/{OID}/runs/{RUN_ID}")

    @pytest.mark.parametrize("run_id", ["..", ".", "a/b", "", "x" * 129])
    def test_run_ids_are_checked(self, wf, mock_org, run_id):
        with pytest.raises(ValidationError):
            wf.get_run(run_id)
        mock_org.client.request.assert_not_called()

    def test_list_runs_sends_only_given_filters(self, wf, mock_org):
        wf.list_runs()
        assert _body(_call(mock_org)[2]) == {}
        wf.list_runs(state="approval", cursor="2026-12-11T00:00:00Z/" + RUN_ID)
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/runs/search")
        assert _body(kwargs) == {"state": "approval", "cursor": "2026-12-11T00:00:00Z/" + RUN_ID}
        assert "retry_gateway_timeout" not in kwargs

    def test_iter_runs_follows_the_cursor(self, wf, mock_org):
        mock_org.client.request.side_effect = [
            {"runs": [{"run_id": "1"}, {"run_id": "2"}], "cursor": "c1"},
            {"runs": [{"run_id": "3"}], "cursor": ""},
        ]
        assert [r["run_id"] for r in wf.iter_runs(state="completed")] == ["1", "2", "3"]
        bodies = [json.loads(c.kwargs["raw_body"]) for c in mock_org.client.request.call_args_list]
        assert bodies == [{"state": "completed"}, {"state": "completed", "cursor": "c1"}]

    def test_iter_runs_stops_on_a_repeated_cursor(self, wf, mock_org):
        mock_org.client.request.side_effect = [
            {"runs": [], "cursor": "c1"}, {"runs": [], "cursor": "c1"}, {"runs": [], "cursor": "c1"},
        ]
        with pytest.raises(WorkflowsError, match="repeated"):
            list(wf.iter_runs())

    def test_decide(self, wf, mock_org):
        wf.decide(RUN_ID, "review", "appr-1", "deny")
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/runs/{RUN_ID}/decision")
        assert _body(kwargs) == {"step": "review", "approval_id": "appr-1", "decision": "deny"}
        assert kwargs["retry_gateway_timeout"] is False

    def test_decide_refuses_other_decisions(self, wf, mock_org):
        with pytest.raises(ValidationError):
            wf.decide(RUN_ID, "review", "appr-1", "approved")
        mock_org.client.request.assert_not_called()

    def test_cancel_sends_an_empty_object(self, wf, mock_org):
        wf.cancel_run(RUN_ID)
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/runs/{RUN_ID}/cancel")
        assert kwargs["raw_body"] == b"{}"
        assert kwargs["retry_gateway_timeout"] is False


class TestNoSilentRetry:
    """Through the real Client: a write is one HTTP attempt, a read may be re-sent."""

    @pytest.fixture
    def real(self):
        client = Client(oid=OID, jwt="test-jwt")
        client._rest_call = MagicMock(return_value=(504, {"error": "workflows service timed out"}))
        with patch("limacharlie.client.time.sleep"):
            yield Workflows(Organization(client)), client._rest_call

    def test_start_after_a_gateway_timeout_is_not_replayed(self, real):
        wf, rest = real
        with pytest.raises(WorkflowsError) as info:
            wf.start_run("inventory", "k-1")
        assert rest.call_count == 1
        assert info.value.status_code == 504
        assert "same idempotency key" in info.value.suggestion

    def test_start_after_a_rate_limit_is_not_replayed(self, real):
        wf, rest = real
        rest.return_value = (429, {"error": "quota"})
        with pytest.raises(WorkflowsError) as info:
            wf.start_run("inventory", "k-1")
        assert rest.call_count == 1
        assert info.value.status_code == 429
        assert info.value.exit_code == RateLimitError.exit_code
        assert "same idempotency key" in info.value.suggestion

    @pytest.mark.parametrize("call", [
        lambda wf: wf.decide(RUN_ID, "review", "a1", "approve"),
        lambda wf: wf.cancel_run(RUN_ID),
    ])
    def test_decide_and_cancel_are_not_replayed(self, real, call):
        wf, rest = real
        with pytest.raises(WorkflowsError):
            call(wf)
        assert rest.call_count == 1

    def test_hive_writes_are_not_replayed(self, real):
        wf, rest = real
        with pytest.raises(WorkflowsError):
            wf.save_workflow("inventory", SOURCE)
        assert rest.call_count == 1

    def test_an_unavailable_write_is_reported_as_uncertain(self, real):
        wf, rest = real
        rest.return_value = (503, {"error": "unavailable"})
        with pytest.raises(WorkflowsError) as info:
            wf.cancel_run(RUN_ID)
        assert rest.call_count == 1
        assert info.value.error_code == "unavailable"
        assert "may or may not have applied" in info.value.suggestion

    def test_a_read_is_retried(self, real):
        wf, rest = real
        with pytest.raises(WorkflowsError) as info:
            wf.validate(SOURCE)
        assert rest.call_count > 1
        assert "can be retried" in info.value.suggestion

    def test_bodies_are_redacted_from_debug(self, real):
        wf, rest = real
        with pytest.raises(WorkflowsError):
            wf.simulate(SOURCE, inputs={"token": "s3cr3t"})
        assert rest.call_args.kwargs["redact_body"] is True


class TestErrors:
    @pytest.mark.parametrize("code,status", [
        ("bad_request", 400), ("forbidden", 403), ("not_found", 404), ("conflict", 409), ("unavailable", 503),
    ])
    def test_service_codes_are_kept(self, wf, mock_org, code, status):
        mock_org.client.request.side_effect = error_from_status_code(status, {"error": code})
        with pytest.raises(WorkflowsError) as info:
            wf.get_run(RUN_ID)
        assert info.value.error_code == code
        assert info.value.status_code == status
        assert info.value.to_dict()["error_code"] == code
        assert "enabled per region" not in str(info.value)

    def test_unknown_path_says_the_feature_is_off(self, wf, mock_org):
        mock_org.client.request.side_effect = error_from_status_code(404, {"error": "unknown api path"})
        with pytest.raises(WorkflowsError) as info:
            wf.get_catalog()
        assert info.value.error_code is None
        assert "enabled per region" in info.value.suggestion

    def test_gateway_permission_refusal_names_the_permissions(self, wf, mock_org):
        mock_org.client.request.side_effect = error_from_status_code(403, {"error": "unauthorized: missing workflow.exec"})
        with pytest.raises(WorkflowsError) as info:
            wf.start_run("inventory", "k")
        assert "workflow.exec" in info.value.suggestion
        assert "unauthorized: missing workflow.exec" in info.value.raw_message

    def test_hive_permission_refusal_names_the_hive_permissions(self, wf, hive):
        _, h = hive
        h.get.side_effect = error_from_status_code(400, {"error": "lc_error_code:UNAUTHORIZED - denied"})
        with pytest.raises(WorkflowsError) as info:
            wf.get_policy("inventory")
        assert info.value.exit_code == 2
        assert "workflow_policy.get" in info.value.suggestion


class TestSourceRecords:
    def test_save_creates_with_the_exact_bytes(self, wf, mock_org):
        out = wf.save_workflow("inventory", SOURCE)
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"hive/workflow/{OID}/inventory/data")
        params = kwargs["params"]
        assert json.loads(params["data"]) == {"source": SOURCE}
        assert json.loads(params["data"])["source"].encode("utf-8") == SOURCE.encode("utf-8")
        assert params["etag"] == wf_mod._CREATE_ONLY_ETAG
        # No metadata: the hive creates records enabled, so only workflow.set is needed.
        assert "usr_mtd" not in params
        assert kwargs["retry_gateway_timeout"] is False
        assert kwargs["redact_body"] is True
        assert out == {"name": "inventory", "sha256": SOURCE_SHA, "bytes": len(SOURCE.encode()), "created": True,
                       "revisions": [], "dropped": []}

    def test_save_with_etag_replaces_that_revision_and_keeps_metadata(self, wf, mock_org, hive):
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE}, etag="e1")
        wf.save_workflow("inventory", SOURCE, etag="e1")
        params = _call(mock_org)[2]["params"]
        assert params["etag"] == "e1"
        assert "usr_mtd" not in params

    def test_save_never_touches_the_policy(self, wf, mock_org):
        wf.save_workflow("inventory", SOURCE)
        paths = [c.args[1] for c in mock_org.client.request.call_args_list]
        assert paths == [f"hive/workflow/{OID}/inventory/data"]

    @pytest.mark.parametrize("source", ["", "   ", None])
    def test_save_refuses_an_empty_source(self, wf, mock_org, source):
        with pytest.raises(ValidationError):
            wf.save_workflow("inventory", source)
        mock_org.client.request.assert_not_called()

    def test_save_refuses_an_empty_etag(self, wf, mock_org):
        with pytest.raises(ValidationError):
            wf.save_workflow("inventory", SOURCE, etag="")

    def test_get_returns_the_exact_text_and_its_digest(self, wf, hive):
        cls, h = hive
        h.get.return_value = HiveRecord(name="inventory", data={"source": SOURCE}, enabled=True, etag="e1")
        out = wf.get_workflow("inventory")
        assert cls.call_args.args[1] == "workflow"
        assert out["source"] == SOURCE
        assert out["sha256"] == SOURCE_SHA
        assert out["etag"] == "e1"

    def test_list_reports_digests(self, wf, hive):
        _, h = hive
        h.list.return_value = {
            "b": HiveRecord(name="b", data={"source": SOURCE}, enabled=True, etag="e2"),
            "a": HiveRecord(name="a", data=None, enabled=False, etag="e1"),
        }
        out = wf.list_workflows()
        assert [r["name"] for r in out] == ["a", "b"]
        assert out[1]["sha256"] == SOURCE_SHA
        assert "sha256" not in out[0]


class TestPolicyRecords:
    def test_build_policy_denies_what_is_absent(self):
        assert build_policy(SOURCE_SHA) == {"sha256": SOURCE_SHA}

    def test_build_policy_full(self):
        p = build_policy(
            SOURCE_SHA, allow_manual=True, dr_rules=["general.register-device"],
            identity="hive://secret/inventory-key", http_hosts=["inventory.example.org"],
            extensions=["ext-cases/create_case"],
        )
        assert p == {
            "sha256": SOURCE_SHA, "allow_manual": True, "dr_rules": ["general.register-device"],
            "identity": "hive://secret/inventory-key", "http_hosts": ["inventory.example.org"],
            "extensions": ["ext-cases/create_case"],
        }

    @pytest.mark.parametrize("kwargs", [
        {"sha256": SOURCE_SHA.upper()},
        {"sha256": SOURCE_SHA[:-1]},
        {"sha256": SOURCE_SHA, "identity": "secret/x"},
        {"sha256": SOURCE_SHA, "identity": "hive://secret/a/b"},
        {"sha256": SOURCE_SHA, "http_hosts": "inventory.example.org"},
        {"sha256": SOURCE_SHA, "dr_rules": ["a", "a"]},
        {"sha256": SOURCE_SHA, "allow_manual": "yes"},
    ])
    def test_build_policy_refuses_bad_shapes(self, kwargs):
        sha = kwargs.pop("sha256")
        with pytest.raises(ValidationError):
            build_policy(sha, **kwargs)

    def test_set_policy_creates_only(self, wf, mock_org):
        out = wf.set_policy("inventory", {"sha256": SOURCE_SHA, "allow_manual": True})
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"hive/workflow_policy/{OID}/inventory/data")
        assert json.loads(kwargs["params"]["data"]) == {"sha256": SOURCE_SHA, "allow_manual": True}
        assert kwargs["params"]["etag"] == wf_mod._CREATE_ONLY_ETAG
        assert "usr_mtd" not in kwargs["params"]
        assert kwargs["retry_gateway_timeout"] is False
        assert out["created"] is True

    def test_set_policy_refuses_unknown_fields(self, wf, mock_org):
        with pytest.raises(ValidationError, match="unknown policy field"):
            wf.set_policy("inventory", {"sha256": SOURCE_SHA, "allow_all": True})
        mock_org.client.request.assert_not_called()

    def test_pin_changes_only_the_digest_fenced_by_the_read_revision(self, wf, mock_org, hive):
        _, h = hive
        current = {"sha256": "0" * 64, "allow_manual": True, "http_hosts": ["inventory.example.org"]}
        h.get.return_value = HiveRecord(name="inventory", data=dict(current), etag="e7")
        out = wf.pin_policy("inventory", SOURCE_SHA)
        params = _call(mock_org)[2]["params"]
        assert json.loads(params["data"]) == {**current, "sha256": SOURCE_SHA}
        assert params["etag"] == "e7"
        assert "usr_mtd" not in params
        assert out["previous_sha256"] == "0" * 64

    def test_pin_refuses_a_stale_reviewed_revision(self, wf, mock_org, hive):
        _, h = hive
        h.get.return_value = HiveRecord(name="inventory", data={"sha256": "0" * 64}, etag="e8")
        with pytest.raises(WorkflowsError, match="changed since revision e7"):
            wf.pin_policy("inventory", SOURCE_SHA, etag="e7")
        mock_org.client.request.assert_not_called()

    def test_delete_policy(self, wf, mock_org):
        wf.delete_policy("inventory")
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("DELETE", f"hive/workflow_policy/{OID}/inventory")
        assert kwargs["retry_gateway_timeout"] is kwargs["retry_quota_errors"] is False



@pytest.mark.parametrize("reply", [{}, None, {"run_id": "other", "state": "ready"}, {"run_id": RUN_ID}])
def test_malformed_write_receipt_is_uncertain(wf, mock_org, reply):
    mock_org.client.request.return_value = reply
    with pytest.raises(WorkflowsError, match="outcome is unknown"):
        wf.cancel_run(RUN_ID)
    mock_org.client.request.assert_called_once()


@pytest.mark.parametrize("operation", ["validate", "simulate", "import_story"])
def test_digest_must_agree(wf, mock_org, operation):
    mock_org.client.request.return_value = {"compatible": True, "source": SOURCE, "sha256": "0" * 64}
    with pytest.raises(WorkflowsError, match="digest"):
        getattr(wf, operation)(SOURCE)


def test_no_partial_import(wf, mock_org):
    mock_org.client.request.return_value = {"compatible": False, "source": SOURCE, "sha256": SOURCE_SHA}
    assert wf.import_story("é" * 200_000) == {"compatible": False, "issues": []}


def test_transport_disconnect(wf, mock_org):
    mock_org.client.request.side_effect = ConnectionResetError()
    with pytest.raises(WorkflowsError, match="outcome is unknown"):
        wf.start_run("test", "key")
    mock_org.client.request.assert_called_once()


@pytest.mark.parametrize("path", ["workflows/oid/simulate", "hive/workflow/oid/example", "hive/workflow_policy/oid"])
def test_full_debug_omits_workflow_payloads(path):
    lines = []
    client = Client(oid=OID, jwt="test-jwt", print_debug_fn=lines.append)
    client._debug_full_response = True
    with patch("limacharlie.client.urlopen") as send:
        send.return_value.getheaders.return_value = []
        send.return_value.read.return_value = b'{"output":"private-result"}'
        assert client.request("POST", path, raw_body=b'{"input":"private-input"}') == {"output": "private-result"}
    assert "[redacted]" in "\n".join(lines)
    assert "private-" not in "\n".join(lines)


def test_validation_keeps_coded_issues_and_message(wf, mock_org):
    issue = {"path": "steps[0].use", "code": "unknown_action", "message": "Unknown action"}
    mock_org.client.request.side_effect = error_from_status_code(400, {
        "error": "bad_request", "message": "Check the first step.",
        "issues": [dict(issue, input="private"), None, {"message": 42}],
    })
    with pytest.raises(WorkflowsError) as info:
        wf.validate(SOURCE)
    doc = info.value.to_dict()
    assert doc["issues"] == [issue]
    assert doc["error_code"] == "bad_request"
    assert "Check the first step." in doc["error"]
    assert "private" not in json.dumps(doc)


def test_bare_validation_refusal_offers_simulation(wf, mock_org):
    mock_org.client.request.side_effect = error_from_status_code(400, {"error": "bad_request"})
    with pytest.raises(WorkflowsError) as info:
        wf.validate(SOURCE)
    assert "simulate" in info.value.suggestion
    mock_org.client.request.assert_called_once()


@pytest.mark.parametrize("call", [
    lambda wf: wf.get_run(RUN_ID),
    lambda wf: wf.decide(RUN_ID, "review", "a1", "approve"),
    lambda wf: wf.cancel_run(RUN_ID),
])
def test_quota_hints_do_not_suggest_a_different_action(wf, mock_org, call):
    mock_org.client.request.side_effect = error_from_status_code(429, {"error": "quota"})
    with pytest.raises(WorkflowsError) as info:
        call(wf)
    assert "wait" in info.value.suggestion.lower()
    assert "start" not in info.value.suggestion
    assert "idempotency" not in info.value.suggestion


@pytest.mark.parametrize("call", [
    lambda wf: wf.save_workflow("inventory", SOURCE),
    lambda wf: wf.delete_workflow("inventory"),
    lambda wf: wf.set_policy("inventory", {"sha256": SOURCE_SHA}),
    lambda wf: wf.delete_policy("inventory"),
])
@pytest.mark.parametrize("err,status", [
    (ConnectionResetError("private"), None),
    (wf_mod.HTTPException("private"), None),
    *[(error_from_status_code(s, {"error": "private"}), s) for s in (408, 500, 504)],
])
def test_record_failures_are_uncertain_and_not_retried(wf, mock_org, call, err, status):
    mock_org.client.request.side_effect = err
    with pytest.raises(WorkflowsError, match="outcome is unknown") as info:
        call(wf)
    assert info.value.status_code == status
    assert "etag" in info.value.suggestion
    assert "private" not in str(info.value)
    mock_org.client.request.assert_called_once()


# ---------------------------------------------------------------------------
# Revisions, rollback, replay, search filters, policy fields, webhooks
# ---------------------------------------------------------------------------

def _src(n, pad=0):
    """A distinct source: CRLF and a final newline so any re-serialization shows."""
    return '{\r\n"schema": 1, "inputs": {}, "steps": [{"id": "s%d", "use": "transform", "with": {"p": "%s"}}]}\n' % (n, "x" * pad)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _written(mock_org):
    return json.loads(_call(mock_org)[2]["params"]["data"])


class TestRevisions:
    def test_replace_keeps_the_previous_source_byte_for_byte(self, wf, mock_org, hive):
        _, h = hive
        old = _src(1)
        h.get.return_value = HiveRecord(name="inventory", data={"source": old}, etag="e1")
        out = wf.save_workflow("inventory", SOURCE, etag="e1")
        data = _written(mock_org)
        assert data == {"source": SOURCE, "revisions": [old]}
        assert data["revisions"][0].encode("utf-8") == old.encode("utf-8")
        assert _call(mock_org)[2]["params"]["etag"] == "e1"
        assert out["revisions"] == [_sha(old)] and out["dropped"] == []
        # Saving never reads or writes the policy while nothing is dropped.
        assert [c.args[1] for c in hive[0].call_args_list] == ["workflow"]
        assert all("workflow_policy" not in c.args[1] for c in mock_org.client.request.call_args_list)

    def test_revisions_are_deduplicated_and_never_hold_the_new_source(self, wf, mock_org, hive):
        _, h = hive
        a, b = _src(1), _src(2)
        h.get.return_value = HiveRecord(name="inventory", data={"source": a, "revisions": [SOURCE, b, a]}, etag="e1")
        wf.save_workflow("inventory", SOURCE, etag="e1")
        assert _written(mock_org)["revisions"] == [a, b]

    def test_resaving_the_same_source_keeps_the_history(self, wf, mock_org, hive):
        _, h = hive
        a = _src(1)
        h.get.return_value = HiveRecord(name="inventory", data={"source": SOURCE, "revisions": [a]}, etag="e1")
        wf.save_workflow("inventory", SOURCE, etag="e1")
        assert _written(mock_org) == {"source": SOURCE, "revisions": [a]}

    def test_oldest_is_dropped_past_ten_and_the_approved_one_is_kept(self, wf, mock_org, hive):
        cls, h = hive
        history = [_src(i) for i in range(1, 12)]  # a full record, newest first; _src(11) is the oldest
        approved = history[-1]
        source_record = HiveRecord(name="inventory", data={"source": history[0], "revisions": history[1:]}, etag="e1")
        policy_record = HiveRecord(name="inventory", data={"sha256": _sha(approved)}, etag="p1")
        h.get.side_effect = lambda name: source_record if cls.call_args.args[1] == "workflow" else policy_record
        out = wf.save_workflow("inventory", SOURCE, etag="e1")
        kept = _written(mock_org)["revisions"]
        assert len(kept) == wf_mod.MAX_REVISIONS
        assert approved in kept
        assert history[-2] not in kept  # the oldest unapproved one went
        assert out["dropped"] == [_sha(history[-2])]
        assert [c.args[1] for c in cls.call_args_list] == ["workflow", "workflow_policy"]

    def test_bytes_over_512_kib_drop_the_oldest(self, wf, mock_org, hive):
        cls, h = hive
        big = [_src(i, pad=120 * 1024) for i in range(1, 5)]  # 4 x ~120 KiB
        new = _src(9, pad=100 * 1024)
        source_record = HiveRecord(name="inventory", data={"source": big[0], "revisions": big[1:]}, etag="e1")
        h.get.side_effect = lambda name: source_record if cls.call_args.args[1] == "workflow" else HiveRecord(
            name=name, data={"sha256": _sha(big[0])}, etag="p")
        wf.save_workflow("inventory", new, etag="e1")
        data = _written(mock_org)
        total = sum(len(t.encode("utf-8")) for t in [data["source"]] + data["revisions"])
        assert total <= wf_mod.MAX_RECORD_SOURCE_BYTES
        assert data["revisions"] == big[:3]

    def test_dropping_needs_the_approved_digest(self, wf, mock_org, hive):
        cls, h = hive
        history = [_src(i) for i in range(1, 12)]
        source_record = HiveRecord(name="inventory", data={"source": history[0], "revisions": history[1:]}, etag="e1")

        def get(name):
            if cls.call_args.args[1] == "workflow":
                return source_record
            raise error_from_status_code(403, "UNAUTHORIZED")
        h.get.side_effect = get
        with pytest.raises(WorkflowsError, match="cannot be read") as exc:
            wf.save_workflow("inventory", SOURCE, etag="e1")
        assert "approved" in exc.value.suggestion
        mock_org.client.request.assert_not_called()
        # Given explicitly, no policy read is needed.
        cls.reset_mock()
        h.get.side_effect = lambda name: source_record
        wf.save_workflow("inventory", SOURCE, etag="e1", approved_sha256=_sha(history[-1]))
        assert history[-1] in _written(mock_org)["revisions"]
        assert [c.args[1] for c in cls.call_args_list] == ["workflow"]

    def test_no_policy_means_nothing_is_approved(self, wf, mock_org, hive):
        cls, h = hive
        history = [_src(i) for i in range(1, 12)]
        source_record = HiveRecord(name="inventory", data={"source": history[0], "revisions": history[1:]}, etag="e1")

        def get(name):
            if cls.call_args.args[1] == "workflow":
                return source_record
            raise error_from_status_code(400, {"error": "lc_error_code:RECORD_NOT_FOUND - no such record"})
        h.get.side_effect = get
        out = wf.save_workflow("inventory", SOURCE, etag="e1")
        assert out["dropped"] == [_sha(history[-1])]

    def test_no_revisions_refuses_to_drop_the_approved_source(self, wf, mock_org, hive):
        cls, h = hive
        old = _src(1)
        source_record = HiveRecord(name="inventory", data={"source": old}, etag="e1")
        h.get.side_effect = lambda name: source_record if cls.call_args.args[1] == "workflow" else HiveRecord(
            name=name, data={"sha256": _sha(old)}, etag="p")
        with pytest.raises(WorkflowsError, match="stop starting"):
            wf.save_workflow("inventory", SOURCE, etag="e1", keep_revisions=False)
        mock_org.client.request.assert_not_called()

    def test_no_revisions_writes_the_source_alone(self, wf, mock_org, hive):
        cls, h = hive
        old = _src(1)
        source_record = HiveRecord(name="inventory", data={"source": old, "revisions": [_src(2)]}, etag="e1")
        h.get.side_effect = lambda name: source_record if cls.call_args.args[1] == "workflow" else HiveRecord(
            name=name, data={"sha256": SOURCE_SHA}, etag="p")
        out = wf.save_workflow("inventory", SOURCE, etag="e1", keep_revisions=False)
        assert _written(mock_org) == {"source": SOURCE}
        assert out["dropped"] == [_sha(old), _sha(_src(2))]

    def test_stale_etag_is_refused_before_writing(self, wf, mock_org, hive):
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": _src(1)}, etag="e2")
        with pytest.raises(WorkflowsError, match="changed since revision e1"):
            wf.save_workflow("inventory", SOURCE, etag="e1")
        mock_org.client.request.assert_not_called()

    def test_malformed_revisions_are_refused(self, wf, mock_org, hive):
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE, "revisions": "x"}, etag="e1")
        with pytest.raises(WorkflowsError, match="not a list"):
            wf.get_workflow("inventory")

    def test_get_returns_every_kept_source_exactly(self, wf, hive):
        old = _src(1)
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE, "revisions": [old]}, etag="e1")
        out = wf.get_workflow("inventory")
        assert out["revisions"] == [{"sha256": _sha(old), "bytes": len(old.encode()), "source": old}]

    def test_get_revision_by_digest(self, wf, hive):
        old = _src(1)
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE, "revisions": [old]}, etag="e1")
        assert wf.get_revision("inventory", _sha(old))["source"] == old
        assert wf.get_revision("inventory", SOURCE_SHA)["current"] is True
        with pytest.raises(WorkflowsError, match="no source with digest"):
            wf.get_revision("inventory", "0" * 64)

    def test_list_reports_revision_digests(self, wf, hive):
        old = _src(1)
        hive[1].list.return_value = {"a": HiveRecord(name="a", data={"source": SOURCE, "revisions": [old]}, etag="e")}
        assert wf.list_workflows()[0]["revisions"] == [_sha(old)]


class TestRollback:
    def test_restores_the_earlier_source_as_the_draft(self, wf, mock_org, hive):
        old = _src(1)
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE, "revisions": [old]}, etag="e1")
        out = wf.rollback_workflow("inventory", _sha(old))
        data = _written(mock_org)
        assert data == {"source": old, "revisions": [SOURCE]}
        assert data["source"].encode("utf-8") == old.encode("utf-8")
        assert out["sha256"] == _sha(old) and out["previous_sha256"] == SOURCE_SHA
        # The policy is never written.
        assert all("workflow_policy" not in c.args[1] for c in mock_org.client.request.call_args_list)

    def test_refuses_an_unknown_digest_or_the_current_one(self, wf, mock_org, hive):
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE}, etag="e1")
        with pytest.raises(WorkflowsError, match="no source with digest"):
            wf.rollback_workflow("inventory", "0" * 64)
        with pytest.raises(WorkflowsError, match="already the source"):
            wf.rollback_workflow("inventory", SOURCE_SHA)
        mock_org.client.request.assert_not_called()

    def test_refuses_a_stale_reviewed_etag(self, wf, mock_org, hive):
        old = _src(1)
        hive[1].get.return_value = HiveRecord(name="inventory", data={"source": SOURCE, "revisions": [old]}, etag="e2")
        with pytest.raises(WorkflowsError, match="changed since revision e1"):
            wf.rollback_workflow("inventory", _sha(old), etag="e1")
        mock_org.client.request.assert_not_called()


class TestReplayAndSearch:
    def test_replay_is_a_read_with_only_given_fields(self, wf, mock_org):
        mock_org.client.request.return_value = {"state": "completed", "steps": []}
        wf.replay_run(RUN_ID)
        verb, path, kwargs = _call(mock_org)
        assert (verb, path) == ("POST", f"workflows/{OID}/runs/{RUN_ID}/replay")
        assert _body(kwargs) == {}
        assert kwargs["redact_body"] is True
        assert "retry_gateway_timeout" not in kwargs

    def test_replay_with_a_source_checks_its_digest(self, wf, mock_org):
        mock_org.client.request.return_value = {"state": "completed", "sha256": SOURCE_SHA}
        mocks = {"lookup": {"hostname": "h"}}
        wf.replay_run(RUN_ID, mocks=mocks, source=SOURCE)
        assert _body(_call(mock_org)[2]) == {"mocks": mocks, "source": SOURCE}
        mock_org.client.request.return_value = {"state": "completed", "sha256": "0" * 64}
        with pytest.raises(WorkflowsError, match="digest"):
            wf.replay_run(RUN_ID, source=SOURCE)

    def test_replay_checks_the_run_id(self, wf, mock_org):
        with pytest.raises(ValidationError):
            wf.replay_run("../x")
        mock_org.client.request.assert_not_called()

    def test_search_filters(self, wf, mock_org):
        mock_org.client.request.return_value = {"runs": [], "cursor": ""}
        wf.list_runs(workflow="inventory", step="review")
        assert _body(_call(mock_org)[2]) == {"workflow": "inventory", "step": "review"}
        with pytest.raises(ValidationError):
            wf.list_runs(workflow="Not A Slug")

    def test_iter_runs_keeps_the_filters_on_every_page(self, wf, mock_org):
        mock_org.client.request.side_effect = [{"runs": [{"run_id": "1"}], "cursor": "c"}, {"runs": [], "cursor": ""}]
        assert list(wf.iter_runs(workflow="inventory")) == [{"run_id": "1"}]
        assert _body(mock_org.client.request.call_args_list[1].kwargs) == {"cursor": "c", "workflow": "inventory"}


HOSTS = ["inventory.example.org", "auth.example.org"]


class TestPolicyFields:
    def test_full_policy(self):
        connections = {
            "inv": {"host": "inventory.example.org", "secret": "hive://secret/inv", "kind": "bearer"},
            "key": {"host": "inventory.example.org", "secret": "hive://secret/k", "kind": "api_key", "header": "X-Api-Key"},
            "crm": {"host": "inventory.example.org", "secret": "hive://secret/crm", "kind": "oauth2",
                    "token_url": "https://auth.example.org/oauth/token"},
        }
        p = build_policy(SOURCE_SHA, http_hosts=HOSTS, connections=connections,
                         webhook_secret="hive://secret/hook", allow_schedule=True, allow_subflow=True)
        assert p["connections"] == connections
        assert p["webhook_secret"] == "hive://secret/hook"
        assert p["allow_schedule"] is True and p["allow_subflow"] is True

    def test_absent_is_denied(self):
        assert build_policy(SOURCE_SHA, connections={}) == {"sha256": SOURCE_SHA}

    @pytest.mark.parametrize("conn", [
        {"host": "other.example.org", "secret": "hive://secret/a", "kind": "bearer"},
        {"host": "inventory.example.org", "secret": "secret/a", "kind": "bearer"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "digest"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "api_key"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "bearer", "header": "X"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "oauth2"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "oauth2", "token_url": "http://auth.example.org/t"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "oauth2", "token_url": "https://evil.example.net/t"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "oauth2", "token_url": "https://auth.example.org:8443/t"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "bearer", "token_url": "https://auth.example.org/t"},
        {"host": "https://inventory.example.org", "secret": "hive://secret/a", "kind": "bearer"},
        {"host": "10.0.0.1", "secret": "hive://secret/a", "kind": "bearer"},
        {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "bearer", "token": "raw"},
    ])
    def test_bad_connections_are_refused(self, conn):
        with pytest.raises(ValidationError):
            build_policy(SOURCE_SHA, http_hosts=HOSTS + ["10.0.0.1"], connections={"c": conn})

    def test_bad_connection_name_and_count(self):
        ok = {"host": "inventory.example.org", "secret": "hive://secret/a", "kind": "bearer"}
        with pytest.raises(ValidationError):
            build_policy(SOURCE_SHA, http_hosts=HOSTS, connections={"Bad Name": ok})
        many = {f"c{i}": ok for i in range(wf_mod.MAX_CONNECTIONS + 1)}
        with pytest.raises(ValidationError, match="limit"):
            build_policy(SOURCE_SHA, http_hosts=HOSTS, connections=many)

    @pytest.mark.parametrize("kwargs", [
        {"webhook_secret": "hive://secret/a/b"}, {"allow_schedule": "yes"}, {"allow_subflow": 1},
    ])
    def test_bad_flags_are_refused(self, kwargs):
        with pytest.raises(ValidationError):
            build_policy(SOURCE_SHA, **kwargs)

    def test_set_policy_carries_the_new_fields(self, wf, mock_org):
        policy = {"sha256": SOURCE_SHA, "http_hosts": HOSTS, "webhook_secret": "hive://secret/hook",
                  "allow_schedule": True, "allow_subflow": True,
                  "connections": {"inv": {"host": "inventory.example.org", "secret": "hive://secret/i", "kind": "basic"}}}
        wf.set_policy("inventory", policy)
        assert _written(mock_org) == policy

    def test_pin_keeps_the_new_fields(self, wf, mock_org, hive):
        current = {"sha256": "0" * 64, "http_hosts": HOSTS, "webhook_secret": "hive://secret/hook",
                   "allow_schedule": True,
                   "connections": {"inv": {"host": "inventory.example.org", "secret": "hive://secret/i", "kind": "bearer"}}}
        hive[1].get.return_value = HiveRecord(name="inventory", data=dict(current), etag="e7")
        wf.pin_policy("inventory", SOURCE_SHA)
        assert _written(mock_org) == {**current, "sha256": SOURCE_SHA}


class TestWebhook:
    BODY = b'{"sid": "abc",\r\n "n": 1}'

    @pytest.mark.parametrize("root", ["http://localhost.example.org", "http://127.0.0.1@host",
                                     "https://me@host", "https://host?x=1", "https://host#frag"])
    def test_webhook_origin(self, root):
        with pytest.raises(ValidationError):
            wf_mod.send_webhook(OID, "inventory", b"{}", "k", "_d", api_root=root)

    def test_signature_covers_every_part(self):
        import hmac as hmac_mod
        sig = wf_mod.webhook_signature("k3y", 1700000000, OID, "inventory", "d-1", self.BODY)
        expected = hmac_mod.new(b"k3y", f"1700000000.{OID}.inventory.d-1.".encode() + self.BODY,
                                hashlib.sha256).hexdigest()
        assert sig == expected and len(sig) == 64 and sig == sig.lower()
        assert wf_mod.webhook_signature("k3y", 1700000000, OID, "inventory", "d-2", self.BODY) != sig

    def test_headers(self):
        h = wf_mod.webhook_headers("k3y", OID, "inventory", "d-1", self.BODY, timestamp=1700000000)
        assert h["X-Workflow-Timestamp"] == "1700000000"
        assert h["X-Workflow-Id"] == "d-1"
        assert h["X-Workflow-Signature"] == wf_mod.webhook_signature("k3y", 1700000000, OID, "inventory", "d-1", self.BODY)
        assert "k3y" not in json.dumps(h)

    @pytest.mark.parametrize("body", [b"[1]", b"not json", b"\xff", b'{"a": "' + b"x" * (64 * 1024) + b'"}'])
    def test_body_must_be_a_small_json_object(self, body):
        with pytest.raises(ValidationError):
            wf_mod.webhook_headers("k", OID, "inventory", "d", body)

    @pytest.mark.parametrize("delivery_id", ["", "a b", "x" * 129, "é", "a.b", "a:b"])
    def test_delivery_id_shape(self, delivery_id):
        with pytest.raises(ValidationError):
            wf_mod.webhook_headers("k", OID, "inventory", delivery_id, b"{}")

    def test_send_posts_the_exact_body_without_a_credential(self):
        answer = MagicMock()
        answer.read.return_value = json.dumps({"run_id": RUN_ID, "state": "ready", "sha256": SOURCE_SHA}).encode()
        answer.__enter__.return_value = answer
        with patch("urllib.request.OpenerDirector.open", return_value=answer) as send:
            out = wf_mod.send_webhook(OID, "inventory", self.BODY, "k3y", "d-1", timestamp=1700000000,
                                      api_root="https://api.example.org")
        request = send.call_args.args[0]
        assert request.full_url == f"https://api.example.org/v1/workflows/{OID}/hooks/inventory"
        assert request.data == self.BODY
        assert request.get_method() == "POST"
        assert "Authorization" not in request.headers
        assert request.headers["X-workflow-signature"] == wf_mod.webhook_signature(
            "k3y", 1700000000, OID, "inventory", "d-1", self.BODY)
        assert out["run_id"] == RUN_ID

    def test_send_refuses_plain_http(self):
        with pytest.raises(ValidationError, match="https"):
            wf_mod.send_webhook(OID, "inventory", b"{}", "k", "d", api_root="http://api.example.org")

    def test_send_is_once_and_a_lost_answer_is_uncertain(self):
        with patch("urllib.request.OpenerDirector.open", side_effect=OSError("reset")) as send:
            with pytest.raises(WorkflowsError, match="outcome is unknown") as exc:
                wf_mod.send_webhook(OID, "inventory", b"{}", "k", "d", api_root="https://api.example.org")
        assert send.call_count == 1
        assert "same delivery id" in exc.value.suggestion

    def test_send_relays_a_refusal_code_only(self):
        from urllib.error import HTTPError
        import io
        err = HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b'{"error": "forbidden", "message": "echo k3y"}'))
        with patch("urllib.request.OpenerDirector.open", side_effect=err):
            with pytest.raises(WorkflowsError) as exc:
                wf_mod.send_webhook(OID, "inventory", b"{}", "k3y", "d", api_root="https://api.example.org")
        assert exc.value.error_code == "forbidden"
        assert "k3y" not in str(exc.value) and "k3y" not in json.dumps(exc.value.to_dict())
