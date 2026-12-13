"""Tests for the Workflows studio: the new routes and the local helpers."""

import hashlib
import json
import time
from http.client import HTTPException
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

from limacharlie.errors import LimaCharlieError, ValidationError, error_from_status_code
from limacharlie.sdk import workflow_studio as studio
from limacharlie.sdk.hive import HiveRecord
from limacharlie.sdk.workflows import Workflows, WorkflowsError

OID = "11111111-2222-3333-4444-555555555555"
RUN_ID = "r-1"
SOURCE = json.dumps({
    "schema": 1,
    "inputs": {"sid": "string", "score": "number", "flag": "boolean"},
    "steps": [{"id": "lookup", "use": "sensor_get", "with": {"sid": "{{ input.sid }}"}}],
}) + "\n"
SHA = hashlib.sha256(SOURCE.encode("utf-8")).hexdigest()
OTHER_SHA = "b" * 64
SECRET = "s3cr3t-value-never-printed"


@pytest.fixture
def org():
    o = MagicMock()
    o.oid = OID
    o.client = MagicMock()
    return o


@pytest.fixture
def wf(org):
    return Workflows(org)


def _sent(org):
    call = org.client.request.call_args
    body = json.loads(call.kwargs["raw_body"]) if "raw_body" in call.kwargs else None
    return call.args[0], call.args[1], body, call.kwargs


def _impact_answer(ids, sha=SHA):
    return {"sha256": sha, "total": len(ids), "states": {"completed": len(ids)},
            "steps": [{"step": "lookup", "use": "sensor_get", "visited": len(ids), "skipped": 0, "blocked": 0}],
            "results": [{"id": i, "state": "completed"} for i in ids]}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class TestRecover:
    def test_sends_once_with_the_seq_as_decimal_text(self, wf, org):
        org.client.request.return_value = {"run_id": RUN_ID, "state": "running", "sha256": SHA}
        assert wf.recover_run(RUN_ID, "lookup", 7)["state"] == "running"
        verb, path, body, kwargs = _sent(org)
        assert (verb, path) == ("POST", f"workflows/{OID}/runs/{RUN_ID}/recover")
        assert body == {"step": "lookup", "expected_seq": "7"}
        assert kwargs["retry_gateway_timeout"] is False and kwargs["retry_quota_errors"] is False
        assert kwargs["redact_body"] is True

    @pytest.mark.parametrize("seq", [0, -1, "07", "1.5", True, "9223372036854775808", None, ""])
    def test_refuses_a_bad_seq(self, wf, org, seq):
        with pytest.raises(ValidationError, match="expected_seq"):
            wf.recover_run(RUN_ID, "lookup", seq)
        org.client.request.assert_not_called()

    def test_a_receipt_for_another_run_is_an_unknown_outcome(self, wf, org):
        org.client.request.return_value = {"run_id": "other", "state": "running", "sha256": SHA}
        with pytest.raises(WorkflowsError, match="outcome is unknown") as info:
            wf.recover_run(RUN_ID, "lookup", "3")
        assert "seq" in info.value.suggestion

    def test_a_timeout_is_not_retried_and_says_to_read_the_run(self, wf, org):
        org.client.request.side_effect = error_from_status_code(504, {"error": "unavailable"})
        with pytest.raises(WorkflowsError) as info:
            wf.recover_run(RUN_ID, "lookup", "3")
        assert "may or may not" in info.value.suggestion
        assert org.client.request.call_count == 1


class TestSignal:
    def test_sends_the_data_once(self, wf, org):
        org.client.request.return_value = {"run_id": RUN_ID, "state": "running", "sha256": SHA}
        wf.signal_run(RUN_ID, "wait", "sig-1", {"ack": True})
        verb, path, body, kwargs = _sent(org)
        assert path.endswith(f"/runs/{RUN_ID}/signal")
        assert body == {"step": "wait", "signal_id": "sig-1", "data": {"ack": True}}
        assert kwargs["retry_gateway_timeout"] is False

    @pytest.mark.parametrize("data", [None, [], "x"])
    def test_data_must_be_an_object(self, wf, data):
        with pytest.raises(ValidationError, match="data"):
            wf.signal_run(RUN_ID, "wait", "sig-1", data)

    def test_refuses_a_bad_signal_id(self, wf):
        with pytest.raises(ValidationError, match="signal_id"):
            wf.signal_run(RUN_ID, "wait", "a/b", {})


class TestImpact:
    def test_a_list_is_keyed_by_index_and_sent_once(self, wf, org):
        org.client.request.return_value = _impact_answer(["0", "1"])
        out = wf.impact(SOURCE, [{"sid": "a"}, {"sid": "b"}], mocks={"lookup": {"h": 1}})
        verb, path, body, kwargs = _sent(org)
        assert path == f"workflows/{OID}/impact"
        assert body["samples"] == {"0": {"sid": "a"}, "1": {"sid": "b"}}
        assert body["mocks"] == {"lookup": {"h": 1}}
        assert kwargs["retry_gateway_timeout"] is False and kwargs["retry_quota_errors"] is False
        assert out["total"] == 2

    @pytest.mark.parametrize("samples,match", [
        ([], "1 to 32"),
        ([{}] * 33, "1 to 32"),
        ({"32": {}}, "indexes"),
        ({"01": {}}, "indexes"),
        ([[]], "JSON object"),
        ("x", "samples must be"),
    ])
    def test_refuses_bad_samples(self, wf, org, samples, match):
        with pytest.raises(ValidationError, match=match):
            wf.impact(SOURCE, samples)
        org.client.request.assert_not_called()

    def test_refuses_an_answer_for_another_digest(self, wf, org):
        org.client.request.return_value = _impact_answer(["0"], sha=OTHER_SHA)
        with pytest.raises(WorkflowsError, match="digest"):
            wf.impact(SOURCE, [{}])

    def test_refuses_an_answer_naming_a_sample_not_sent(self, wf, org):
        org.client.request.return_value = _impact_answer(["0", "5"])
        with pytest.raises(WorkflowsError, match="not sent"):
            wf.impact(SOURCE, [{}])

    def test_a_timeout_says_it_was_not_repeated(self, wf, org):
        org.client.request.side_effect = error_from_status_code(504, {"error": "unavailable"})
        with pytest.raises(WorkflowsError) as info:
            wf.impact(SOURCE, [{}])
        assert "not repeated" in info.value.suggestion
        assert org.client.request.call_count == 1


class TestOperations:
    def test_body_and_read_retries(self, wf, org):
        org.client.request.return_value = {"window": "7d", "total": 0, "workflows": [], "states": {}}
        wf.operations(workflow="triage", window="7d")
        verb, path, body, kwargs = _sent(org)
        assert path.endswith("/operations") and body == {"workflow": "triage", "window": "7d"}
        assert "retry_gateway_timeout" not in kwargs

    def test_refuses_an_unknown_window(self, wf):
        with pytest.raises(ValidationError, match="window"):
            wf.operations(window="2d")


class TestReviews:
    ANSWER = {"events": [{"id": "e1", "at": "2026-12-12T00:00:00Z", "actor": "user:u", "action": "request"}],
              "partial": False}

    def test_list_is_a_read(self, wf, org):
        org.client.request.return_value = self.ANSWER
        assert wf.list_reviews("triage", SHA) == self.ANSWER
        verb, path, body, kwargs = _sent(org)
        assert path.endswith("/reviews/search") and body == {"workflow": "triage", "sha256": SHA}
        assert "retry_gateway_timeout" not in kwargs

    def test_add_is_sent_once_and_keeps_newlines(self, wf, org):
        org.client.request.return_value = self.ANSWER
        wf.add_review("triage", SHA, "comment", message="line 1\n\tline 2", thread="e1")
        verb, path, body, kwargs = _sent(org)
        assert path.endswith("/reviews")
        assert body == {"workflow": "triage", "sha256": SHA, "action": "comment",
                        "message": "line 1\n\tline 2", "thread": "e1"}
        assert kwargs["retry_gateway_timeout"] is False

    def test_a_review_write_needs_no_run_receipt(self, wf, org):
        org.client.request.return_value = self.ANSWER
        assert wf.decide_review("triage", SHA, "approve")["events"]
        assert _sent(org)[2]["decision"] == "approve"

    @pytest.mark.parametrize("message", ["", "   ", "x" * 2049, "é" * 1025, "bell\x07", "rtl\u202e"])
    def test_refuses_a_bad_message(self, wf, org, message):
        with pytest.raises(ValidationError, match="message"):
            wf.add_review("triage", SHA, "comment", message=message)
        org.client.request.assert_not_called()

    def test_refuses_unknown_actions_and_decisions(self, wf):
        with pytest.raises(ValidationError, match="action"):
            wf.add_review("triage", SHA, "approve")
        with pytest.raises(ValidationError, match="decision"):
            wf.decide_review("triage", SHA, "deny")
        with pytest.raises(ValidationError, match="sha256"):
            wf.list_reviews("triage", "ABC")

    def test_a_lost_review_write_says_to_list_the_reviews(self, wf, org):
        org.client.request.side_effect = OSError("reset")
        with pytest.raises(WorkflowsError, match="outcome is unknown") as info:
            wf.add_review("triage", SHA, "request")
        assert "reviews" in info.value.suggestion

    @pytest.mark.parametrize("reply", [None, [], {"partial": False}, {"events": []},
                                       {"events": "invalid", "partial": False}])
    @pytest.mark.parametrize("decision", [False, True])
    def test_unconfirmed_review_writes_are_never_repeated(self, wf, org, reply, decision):
        org.client.request.return_value = reply
        with pytest.raises(WorkflowsError, match="outcome is unknown") as info:
            if decision:
                wf.decide_review("triage", SHA, "approve")
            else:
                wf.add_review("triage", SHA, "comment", message="check the host")
        assert info.value.status_code is None
        assert "List the revision's reviews" in info.value.suggestion
        org.client.request.assert_called_once()
        kwargs = org.client.request.call_args.kwargs
        assert kwargs["retry_gateway_timeout"] is kwargs["retry_quota_errors"] is False

    def test_message_requires_valid_utf8(self, wf, org):
        with pytest.raises(ValidationError, match="message is not valid UTF-8"):
            wf.add_review("triage", SHA, "comment", message="\ud800")
        org.client.request.assert_not_called()

    def test_refuses_a_malformed_discussion(self, wf, org):
        org.client.request.return_value = {"events": "x"}
        with pytest.raises(WorkflowsError, match="review"):
            wf.list_reviews("triage", SHA)


class TestConnectionCheck:
    def test_returns_the_status_only(self, wf, org):
        org.client.request.return_value = {"status": "ok", "detail": SECRET}
        assert wf.check_connection("triage", "crm", "crm/get_contact") == {"status": "ok"}
        verb, path, body, kwargs = _sent(org)
        assert path.endswith("/connections/check")
        assert body == {"workflow": "triage", "connection": "crm", "action": "crm/get_contact"}
        assert kwargs["retry_gateway_timeout"] is False

    def test_refuses_an_answer_without_status(self, wf, org):
        org.client.request.return_value = {}
        with pytest.raises(WorkflowsError, match="status"):
            wf.check_connection("triage", "crm", "x")


def test_capabilities_reads_the_catalog(wf, org):
    org.client.request.return_value = {"capabilities": ["impact", "signals", 3]}
    assert wf.capabilities() == ["impact", "signals"]
    org.client.request.return_value = {}
    assert wf.capabilities() == []


# ---------------------------------------------------------------------------
# Typed inputs and detection mapping
# ---------------------------------------------------------------------------

DECLARED = {"sid": "string", "score": "number", "flag": "boolean"}


class TestTypedInputs:
    def test_declared_inputs(self):
        assert studio.declared_inputs(SOURCE) == DECLARED

    @pytest.mark.parametrize("source,match", [
        ("{", "not JSON"),
        ('{"inputs": []}', "no inputs"),
        ('{"inputs": {"a": "int"}}', "unknown type"),
    ])
    def test_declared_inputs_refuses(self, source, match):
        with pytest.raises(ValidationError, match=match):
            studio.declared_inputs(source)

    def test_check_inputs_is_exact_and_names_no_value(self):
        issues = studio.check_inputs(DECLARED, {"sid": SECRET, "score": True, "extra": 1})
        assert {(i["path"], i["code"]) for i in issues} == {
            ("inputs.score", "type"), ("inputs.flag", "missing"), ("inputs.extra", "undeclared")}
        assert SECRET not in json.dumps(issues)
        assert studio.check_inputs(DECLARED, {"sid": "a", "score": 1.5, "flag": False}) == []


def _detection(i, **event):
    return {"detect_id": f"d-{i}", "cat": "rule", "routing": {"sid": f"sid-{i}", "tags": ["a", "b"]},
            "detect": {"event": event}}


class TestDetectionSamples:
    def test_field_value(self):
        d = _detection(0, SCORE=3)
        assert studio.field_value(d, "routing/sid") == (True, "sid-0")
        assert studio.field_value(d, "routing/tags/1") == (True, "b")
        assert studio.field_value(d, "routing/tags/2") == (False, None)
        assert studio.field_value(d, "detect/event/NOPE") == (False, None)

    @pytest.mark.parametrize("index", ["²", "１", "9" * 5000], ids=["superscript", "fullwidth", "oversized"])
    def test_invalid_list_index_skips_sample_but_still_works_as_an_object_key(self, index):
        out = studio.samples_from_detections(
            [_detection(0)], {"sid": "routing/tags/" + index}, {"sid": "string"})
        assert out["samples"] == {}
        assert out["skipped"] == {"sid: missing": 1}
        assert studio.field_value({index: "value"}, index) == (True, "value")

    def test_list_index_bounds_and_leading_zeroes(self):
        assert studio.field_value([], "0") == (False, None)
        assert studio.field_value(["first"], "0000") == (True, "first")
        assert studio.field_value(["first", "second"], "0001") == (True, "second")

    def test_maps_types_and_counts_skips_without_values(self):
        detections = [_detection(0, SCORE=3), _detection(1, SCORE=SECRET), _detection(2), _detection(3, SCORE=1.5)]
        out = studio.samples_from_detections(
            detections, {"sid": "routing/sid", "score": "detect/event/SCORE"}, DECLARED, base_inputs={"flag": True})
        assert out["samples"] == {"0": {"flag": True, "sid": "sid-0", "score": 3},
                                  "1": {"flag": True, "sid": "sid-3", "score": 1.5}}
        assert out["origins"] == {"0": {"detect_id": "d-0"}, "1": {"detect_id": "d-3"}}
        assert out["skipped"] == {"score: type": 1, "score: missing": 1}
        assert out["scanned"] == 4
        assert SECRET not in json.dumps({k: v for k, v in out.items() if k != "samples"})

    def test_an_unmapped_declared_input_skips_every_detection(self):
        out = studio.samples_from_detections([_detection(0)], {"sid": "routing/sid"}, DECLARED)
        assert out["samples"] == {}
        assert out["skipped"] == {"flag: missing": 1, "score: missing": 1}

    def test_stops_at_the_limit(self):
        out = studio.samples_from_detections(
            (_detection(i, SCORE=i) for i in range(100)),
            {"sid": "routing/sid", "score": "detect/event/SCORE"}, DECLARED, base_inputs={"flag": False}, limit=3)
        assert len(out["samples"]) == 3 and out["scanned"] == 3

    @pytest.mark.parametrize("mapping,base,match", [
        ({}, None, "non-empty"),
        ({"nope": "a/b"}, None, "does not declare"),
        ({"sid": "a//b"}, None, "field path"),
        ({"sid": "routing/sid"}, {"sid": "x"}, "both fixed and mapped"),
    ])
    def test_refuses_bad_mappings(self, mapping, base, match):
        with pytest.raises(ValidationError, match=match):
            studio.samples_from_detections([], mapping, DECLARED, base_inputs=base)

    @pytest.mark.parametrize("start,end,match", [
        (100, 100, "after start"),
        (100, 100 + 31 * 86400, "30 days"),
        (0, 10, "positive"),
        (int(time.time()) + 3600, int(time.time()) + 7200, "future"),
    ])
    def test_window_is_bounded(self, start, end, match):
        with pytest.raises(ValidationError, match=match):
            studio.check_detection_window(start, end)


class TestDetectionImpact:
    MAPPING = {"sid": "routing/sid", "score": "detect/event/SCORE"}

    def _window(self):
        end = int(time.time())
        return end - 86400, end

    def test_reads_bounded_detections_and_sends_only_mapped_samples(self, wf, org):
        read = []

        def detections(start, end, limit=None, category=None):
            assert (limit, category) == (5, "rule")
            for i in range(50):
                read.append(i)
                yield _detection(i, SCORE=i, PRIVATE=SECRET)

        org.get_detections.side_effect = detections
        org.client.request.return_value = _impact_answer(["0", "1"])
        start, end = self._window()
        out = studio.detection_impact(wf, SOURCE, self.MAPPING, start, end, category="rule",
                                      limit=2, scan_limit=5, base_inputs={"flag": True})
        body = _sent(org)[2]
        assert body["samples"] == {"0": {"flag": True, "sid": "sid-0", "score": 0},
                                   "1": {"flag": True, "sid": "sid-1", "score": 1}}
        assert SECRET not in json.dumps(body)
        assert len(read) <= 3
        assert out["origins"]["1"] == {"detect_id": "d-1"}
        assert out["sampling"]["sampled"] == 2

    def test_the_scan_limit_bounds_what_is_read(self, wf, org):
        read = []

        def detections(start, end, limit=None, category=None):
            for i in range(50):
                read.append(i)
                yield _detection(i)

        org.get_detections.side_effect = detections
        start, end = self._window()
        with pytest.raises(ValidationError, match="no detection"):
            studio.detection_impact(wf, SOURCE, self.MAPPING, start, end, scan_limit=4, base_inputs={"flag": True})
        assert len(read) == 4
        org.client.request.assert_not_called()

    def test_validates_before_reading(self, wf, org):
        start, end = self._window()
        with pytest.raises(ValidationError, match="scan_limit"):
            studio.detection_impact(wf, SOURCE, self.MAPPING, start, end, scan_limit=1001)
        with pytest.raises(ValidationError, match="does not declare"):
            studio.detection_impact(wf, SOURCE, {"x": "a"}, start, end)
        org.get_detections.assert_not_called()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _sim(state, steps=(), issues=(), reason=None):
    out = {"state": state, "sha256": SHA, "steps": [{"step": s, "use": "x", "state": st, "output": {"v": SECRET}}
                                                     for s, st in steps], "issues": list(issues)}
    if reason:
        out["reason"] = reason
    return out


class TestFixtures:
    GOOD = {"sid": "a", "score": 1, "flag": True}

    def test_passes_and_fails_by_state_step_and_issue(self, wf, org):
        doc = {"cases": [
            {"name": "ok", "inputs": self.GOOD, "mocks": {"lookup": {"h": 1}},
             "expect": {"state": "completed", "steps": {"lookup": "completed"}}},
            {"name": "wrong", "inputs": self.GOOD, "expect": {"state": "completed", "steps": {"lookup": "completed"},
                                                              "issues": ["x"]}},
        ]}
        org.client.request.side_effect = [
            _sim("completed", [("lookup", "completed")]),
            _sim("blocked", [("lookup", "blocked")], issues=[{"path": "p", "code": "y", "message": "m"}]),
        ]
        report = studio.run_fixtures(wf, SOURCE, doc)
        assert (report["passed"], report["failed"]) == (1, 1)
        assert report["cases"][0] == {"name": "ok", "ok": True, "state": "completed", "failures": []}
        assert {f["path"] for f in report["cases"][1]["failures"]} == {"state", "steps.lookup", "issues"}
        assert SECRET not in json.dumps(report)
        first = json.loads(org.client.request.call_args_list[0].kwargs["raw_body"])
        assert first["inputs"] == self.GOOD and first["mocks"] == {"lookup": {"h": 1}}

    def test_a_mistyped_case_fails_without_a_call(self, wf, org):
        doc = {"cases": [{"name": "typed", "inputs": {"sid": SECRET, "score": "1", "flag": True},
                          "expect": {"state": "completed"}}]}
        report = studio.run_fixtures(wf, SOURCE, doc)
        org.client.request.assert_not_called()
        assert report["failed"] == 1
        assert report["cases"][0]["failures"][0]["path"] == "inputs.score"
        assert SECRET not in json.dumps(report)

    def test_reason_comes_from_the_run_or_a_step(self):
        result = {"state": "blocked", "steps": [{"step": "a", "state": "blocked", "reason": "no_mock"}]}
        assert studio.compare_simulation({"reason": "no_mock"}, result) == []
        assert studio.compare_simulation({"reason": "other"}, result)[0]["actual"] == "no_mock"

    @pytest.mark.parametrize("doc,match", [
        ({}, "cases"),
        ({"cases": [{"name": "a", "expect": {"state": "done"}}]}, "expect.state"),
        ({"cases": [{"name": "a", "expect": {}}]}, "non-empty"),
        ({"cases": [{"name": "a", "expect": {"state": "completed"}, "extra": 1}]}, "unknown"),
        ({"cases": [{"name": "a", "expect": {"state": "completed"}}] * 2}, "twice"),
        ({"cases": [{"name": "a", "expect": {"steps": {"s": 1}}}]}, "steps"),
        ({"cases": [{"name": "a", "mocks": {"s": 1}, "expect": {"state": "completed"}}]}, "mocks"),
        ({"cases": [{"name": str(i), "expect": {"state": "completed"}} for i in range(201)]}, "limit"),
    ])
    def test_refuses_malformed_fixtures(self, doc, match):
        with pytest.raises(ValidationError, match=match):
            studio.load_fixtures(doc, DECLARED)


# ---------------------------------------------------------------------------
# Preflight and stages
# ---------------------------------------------------------------------------

def _err(code):
    return error_from_status_code(400, {"error": f"lc_error_code:{code} - detail"})


@pytest.fixture
def records():
    """Patch the Hive so each hive answers from a dict (a record, or an exception to raise)."""
    store = {}

    def make(org, hive):
        h = MagicMock()

        def get(name):
            value = store.get(hive)
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise _err("RECORD_NOT_FOUND")
            return value
        h.get.side_effect = get
        return h

    with patch.object(studio, "Hive", side_effect=make):
        yield store


def _source(text=SOURCE, revisions=None, enabled=True):
    data = {"source": text}
    if revisions:
        data["revisions"] = revisions
    return HiveRecord(name="triage", data=data, enabled=enabled)


def _policy(sha=SHA, enabled=True, **fields):
    return HiveRecord(name="triage", data={"sha256": sha, "allow_manual": True, **fields}, enabled=enabled)


def _codes(report):
    return sorted(i["code"] for i in report["issues"])


class TestPreflight:
    def test_ready(self, wf, records):
        records.update(workflow=_source(), workflow_policy=_policy())
        out = studio.preflight(wf, "triage", expected_sha256=SHA, expected_policy_sha256=SHA)
        assert out["records_ready"] is True and out["issues"] == []
        assert out["source"]["sha256"] == SHA
        assert "source" not in json.dumps(out["source"]).replace('"sha256"', "")  # no source text

    def test_draft_pending_runs_the_approved_revision(self, wf, records):
        old = SOURCE.replace("lookup", "older")
        records.update(workflow=_source(revisions=[old]),
                       workflow_policy=_policy(hashlib.sha256(old.encode()).hexdigest()))
        out = studio.preflight(wf, "triage")
        assert out["approved_revision"] is True and out["records_ready"] is True
        assert _codes(out) == ["draft_pending"]

    def test_drift_and_mismatch(self, wf, records):
        records.update(workflow=_source(), workflow_policy=_policy(OTHER_SHA))
        out = studio.preflight(wf, "triage", expected_sha256=OTHER_SHA, expected_policy_sha256=SHA)
        assert _codes(out) == ["digest_mismatch", "unexpected_policy", "unexpected_source"]
        assert out["records_ready"] is False

    def test_missing_policy_is_a_draft(self, wf, records):
        records.update(workflow=_source())
        out = studio.preflight(wf, "triage")
        assert _codes(out) == ["policy_missing"] and out["records_ready"] is False

    def test_disabled_and_no_trigger(self, wf, records):
        records.update(workflow=_source(enabled=False),
                       workflow_policy=HiveRecord(name="t", data={"sha256": SHA, "webhook_secret": "hive://secret/x"},
                                                  enabled=False))
        out = studio.preflight(wf, "triage")
        assert _codes(out) == ["no_trigger", "policy_disabled", "source_disabled"]

    def test_a_webhook_trigger_with_a_secret_can_start_it(self, wf, records):
        text = json.dumps({"schema": 1, "inputs": {}, "triggers": {"webhook": True}, "steps": []})
        records.update(workflow=_source(text),
                       workflow_policy=HiveRecord(name="t", data={"sha256": hashlib.sha256(text.encode()).hexdigest(),
                                                                  "webhook_secret": "hive://secret/x"}, enabled=True))
        assert studio.preflight(wf, "triage")["records_ready"] is True

    def test_unreadable_records_are_reported(self, wf, records):
        records.update(workflow=_err("UNAUTHORIZED"), workflow_policy=error_from_status_code(403, "denied"))
        out = studio.preflight(wf, "triage")
        assert _codes(out) == ["unauthorized", "unauthorized"]

    def test_an_unknown_hive_is_an_unsupported_region(self, wf, records):
        records.update(workflow=_err("UNKNOWN_HIVE"))
        out = studio.preflight(wf, "triage")
        assert out["supported"] is False and _codes(out) == ["unsupported_region"]

    def test_other_failures_are_raised(self, wf, records):
        records.update(workflow=error_from_status_code(500, "boom"))
        with pytest.raises(LimaCharlieError):
            studio.preflight(wf, "triage")


class TestStages:
    def test_check_stages(self):
        stages = studio.check_stages({"stages": [{"name": "canary", "orgs": ["a"], "pin": SHA},
                                                 {"name": "stable", "orgs": ["b", "c"], "pin": OTHER_SHA}]})
        assert [s["name"] for s in stages] == ["canary", "stable"]

    @pytest.mark.parametrize("doc,match", [
        ({"stages": []}, "non-empty"),
        ({"stages": [{"name": "a", "orgs": ["x"], "pin": "nope"}]}, "sha256"),
        ({"stages": [{"name": "a", "orgs": ["x"], "pin": SHA}, {"name": "b", "orgs": ["x"], "pin": SHA}]}, "stages"),
        ({"stages": [{"name": "a", "orgs": [], "pin": SHA}]}, "orgs"),
        ({"stages": [{"name": "a", "orgs": ["x"], "pin": SHA, "auto": True}]}, "object with"),
    ])
    def test_check_stages_refuses(self, doc, match):
        with pytest.raises(ValidationError, match=match):
            studio.check_stages(doc)

    @pytest.mark.parametrize("failure", [error_from_status_code(500, "boom"), URLError(SECRET),
                                         TimeoutError(SECRET), HTTPException(SECRET)])
    def test_each_org_is_checked_against_its_stage_and_failures_stay_local(self, failure):
        stages = studio.check_stages({"stages": [{"name": "canary", "orgs": ["a", "bad"], "pin": SHA},
                                                 {"name": "stable", "orgs": ["c"], "pin": OTHER_SHA}]})
        seen = {}

        def fake(workflows, name, expected_sha256=None, expected_policy_sha256=None):
            if workflows == "bad":
                raise failure
            seen[workflows] = expected_policy_sha256
            return {"records_ready": workflows == "a"}

        with patch.object(studio, "preflight", side_effect=fake):
            out = studio.stages_preflight(lambda oid: oid, "triage", stages, concurrency=2)
        assert seen == {"a": SHA, "c": OTHER_SHA}
        canary, stable = out["stages"]
        assert (canary["ready"], canary["total"], stable["ready"]) == (1, 2, 0)
        assert canary["orgs"][1]["oid"] == "bad" and "error" in canary["orgs"][1]
        if isinstance(failure, LimaCharlieError):
            assert canary["orgs"][1]["status"] == 500
        else:
            assert canary["orgs"][1] == {"oid": "bad", "error": "no answer from the service", "status": None}
        assert stable["orgs"] == [{"oid": "c", "preflight": {"records_ready": False}}]
        assert SECRET not in json.dumps(out)
