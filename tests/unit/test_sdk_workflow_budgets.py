"""Tests for Workflows monthly run usage and caps: the routes, the refusal and the fleet helpers."""

import copy
import io
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from limacharlie.errors import ValidationError, error_from_status_code
from limacharlie.sdk import workflow_budgets as wb
from limacharlie.sdk import workflows as wf_mod
from limacharlie.sdk.workflows import (
    RUN_BUDGET_EXCEEDED,
    RUN_BUDGET_HINT,
    Workflows,
    WorkflowsError,
)

OID = "11111111-2222-3333-4444-555555555555"
OID2 = "22222222-3333-4444-5555-666666666666"
OID3 = "33333333-4444-5555-6666-777777777777"
V1 = "a" * 64
V2 = "b" * 64


def _row(workflow="", started=10, credited=1, limit=-1, version="0", manual=4, dr=3, schedule=2, webhook=1):
    return {"workflow": workflow, "started": started, "credited": credited, "units": started - credited,
            "manual": manual, "dr": dr, "schedule": schedule, "webhook": webhook,
            "limit": limit, "version": version}


def _usage(month="2026-11", workflows=(), org=None, nxt=None, resets="2026-12-01T00:00:00Z"):
    out = {"month": month, "resets_at": resets, "organization": org or _row(),
           "workflows": [_row(w) if isinstance(w, str) else w for w in workflows]}
    if nxt is not None:
        out["next"] = nxt
    return out


@pytest.fixture
def org():
    o = MagicMock()
    o.oid = OID
    o.client = MagicMock()
    return o


@pytest.fixture
def wf(org):
    return Workflows(org)


def _sent(org, index=-1):
    call = org.client.request.call_args_list[index]
    body = json.loads(call.kwargs["raw_body"]) if "raw_body" in call.kwargs else None
    return call.args[0], call.args[1], body, call.kwargs


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------

class TestUsage:
    def test_reads_with_an_empty_body_and_may_be_retried(self, wf, org):
        org.client.request.return_value = _usage(workflows=["alpha", "beta"])
        out = wf.get_run_usage()
        verb, path, body, kwargs = _sent(org)
        assert (verb, path, body) == ("POST", f"workflows/{OID}/usage", {})
        assert "retry_gateway_timeout" not in kwargs
        assert [r["workflow"] for r in out["workflows"]] == ["alpha", "beta"]
        assert out["organization"]["units"] == 9 and "next" not in out

    def test_sends_month_workflow_and_after(self, wf, org):
        org.client.request.return_value = _usage(workflows=["triage"])
        wf.get_run_usage("2026-11", workflow="triage")
        assert _sent(org)[2] == {"month": "2026-11", "workflow": "triage"}
        org.client.request.return_value = _usage(workflows=["zeta"])
        wf.get_run_usage(after="beta")
        assert _sent(org)[2] == {"after": "beta"}

    @pytest.mark.parametrize("kwargs,match", [
        ({"month": "2026-13"}, "month"), ({"month": "2026-1"}, "month"), ({"month": 202611}, "month"),
        ({"workflow": "Bad"}, "invalid workflow name"), ({"after": "-x"}, "invalid workflow name"),
        ({"workflow": "a", "after": "b"}, "not both"),
    ])
    def test_refuses_bad_arguments_without_a_call(self, wf, org, kwargs, match):
        with pytest.raises(ValidationError, match=match):
            wf.get_run_usage(**kwargs)
        org.client.request.assert_not_called()

    def test_a_december_month_resets_in_january(self, wf, org):
        org.client.request.return_value = _usage("2026-12", resets="2027-01-01T00:00:00Z")
        assert wf.get_run_usage("2026-12")["resets_at"] == "2027-01-01T00:00:00Z"

    def test_unknown_fields_are_dropped(self, wf, org):
        answer = _usage(workflows=["alpha"])
        answer["debug"] = "x"
        answer["organization"]["note"] = "y"
        org.client.request.return_value = answer
        out = wf.get_run_usage()
        assert "debug" not in out and "note" not in out["organization"]

    def test_a_single_workflow_answers_its_row_even_when_unknown(self, wf, org):
        org.client.request.return_value = _usage(workflows=[_row("ghost", 0, 0, -1, "0", 0, 0, 0, 0)])
        row = wf.get_run_usage(workflow="ghost")["workflows"][0]
        assert row == _row("ghost", 0, 0, -1, "0", 0, 0, 0, 0)

    @pytest.mark.parametrize("corrupt", [
        lambda a: a["organization"].update(units=99),
        lambda a: a["organization"].update(manual=99),
        lambda a: a["organization"].update(started=True),
        lambda a: a["organization"].update(credited=-1, units=11),
        lambda a: a["organization"].update(webhook=2**53, started=2**53 + 9, units=2**53 + 8),
        lambda a: a["organization"].update(limit=-2),
        lambda a: a["organization"].update(limit=1_000_000_001),
        lambda a: a["organization"].update(limit="5"),
        lambda a: a["organization"].update(version="A" * 64),
        lambda a: a["organization"].update(version=""),
        lambda a: a["organization"].update(workflow="alpha"),
        lambda a: a["organization"].pop("dr"),
        lambda a: a.update(organization=None),
        lambda a: a.update(month="2026-10"),
        lambda a: a.update(resets_at="2026-11-01T00:00:00Z"),
        lambda a: a.update(resets_at="2026-12-01"),
        lambda a: a.update(workflows=[_row("beta"), _row("alpha")]),
        lambda a: a.update(workflows=[_row("alpha"), _row("alpha")]),
        lambda a: a.update(workflows=[_row(f"w{i:03d}") for i in range(101)]),
        lambda a: a.update(workflows=[_row("")]),
        lambda a: a.update(workflows=[_row("alpha")], next="zeta"),
        lambda a: a.update(workflows=None),
    ])
    def test_an_inconsistent_answer_is_refused(self, wf, org, corrupt):
        answer = _usage(workflows=[])
        corrupt(answer)
        org.client.request.return_value = answer
        with pytest.raises(WorkflowsError, match="Invalid run usage answer"):
            wf.get_run_usage("2026-11")

    def test_a_single_workflow_answer_for_another_name_is_refused(self, wf, org):
        org.client.request.return_value = _usage(workflows=["other"])
        with pytest.raises(WorkflowsError, match="Invalid run usage answer"):
            wf.get_run_usage(workflow="triage")

    def test_a_page_must_start_after_the_cursor(self, wf, org):
        org.client.request.return_value = _usage(workflows=["alpha"])
        with pytest.raises(WorkflowsError, match="Invalid run usage answer"):
            wf.get_run_usage(after="beta")

    def test_list_follows_every_page_in_the_same_month(self, wf, org):
        org.client.request.side_effect = [
            _usage(workflows=["alpha", "beta"], nxt="beta"),
            _usage(workflows=["gamma"], nxt="gamma"),
            _usage(workflows=["omega"]),
        ]
        out = wf.list_run_usage()
        assert [r["workflow"] for r in out["workflows"]] == ["alpha", "beta", "gamma", "omega"]
        assert [_sent(org, i)[2] for i in range(3)] == [
            {}, {"month": "2026-11", "after": "beta"}, {"month": "2026-11", "after": "gamma"}]
        assert "next" not in out

    def test_list_stops_at_max_pages(self, wf, org):
        org.client.request.side_effect = [_usage(workflows=["alpha"], nxt="alpha"),
                                          _usage(workflows=["beta"], nxt="beta")]
        with pytest.raises(WorkflowsError, match="more than 2 pages"):
            wf.list_run_usage(max_pages=2)
        assert org.client.request.call_count == 2


# ---------------------------------------------------------------------------
# Setting a cap
# ---------------------------------------------------------------------------

class TestSetBudget:
    def test_sends_once_with_the_limit_as_canonical_text(self, wf, org):
        org.client.request.return_value = {"workflow": "", "limit": 0, "version": V1}
        assert wf.set_run_budget(0, "0") == {"workflow": "", "limit": 0, "version": V1}
        verb, path, body, kwargs = _sent(org)
        assert (verb, path, body) == ("POST", f"workflows/{OID}/budgets/set", {"limit": "0", "expected_version": "0"})
        assert kwargs["retry_gateway_timeout"] is False and kwargs["retry_quota_errors"] is False

    def test_a_workflow_cap(self, wf, org):
        org.client.request.return_value = {"workflow": "triage", "limit": -1, "version": V2}
        wf.set_run_budget("-1", V1, workflow="triage")
        assert _sent(org)[2] == {"limit": "-1", "expected_version": V1, "workflow": "triage"}

    @pytest.mark.parametrize("limit", [True, 1.0, "01", "+1", " 1", -2, 1_000_000_001, "unlimited", None, ""])
    def test_refuses_a_bad_limit(self, wf, org, limit):
        with pytest.raises(ValidationError, match="run cap"):
            wf.set_run_budget(limit, "0")
        org.client.request.assert_not_called()

    @pytest.mark.parametrize("version", ["", "1", "A" * 64, "a" * 63, None, 0])
    def test_refuses_a_bad_version(self, wf, org, version):
        with pytest.raises(ValidationError, match="expected_version"):
            wf.set_run_budget(5, version)
        org.client.request.assert_not_called()

    @pytest.mark.parametrize("answer", [
        {"workflow": "other", "limit": 5, "version": V1},
        {"workflow": "triage", "limit": 6, "version": V1},
        {"workflow": "triage", "limit": 5, "version": "0"},
        {"workflow": "triage", "limit": True, "version": V1},
    ])
    def test_an_answer_for_something_else_is_an_unknown_outcome(self, wf, org, answer):
        org.client.request.return_value = answer
        with pytest.raises(WorkflowsError, match="outcome is unknown") as exc:
            wf.set_run_budget(5, V1, workflow="triage")
        assert "usage" in exc.value.suggestion

    def test_a_stale_version_is_a_conflict_that_says_to_read_again(self, wf, org):
        org.client.request.side_effect = error_from_status_code(409, {"error": "conflict"})
        with pytest.raises(WorkflowsError) as exc:
            wf.set_run_budget(5, V1)
        assert exc.value.error_code == "conflict"
        assert "Nothing was written" in exc.value.suggestion and "new version" in exc.value.suggestion
        assert org.client.request.call_count == 1

    def test_a_timeout_is_not_retried_and_says_to_read_the_usage(self, wf, org):
        org.client.request.side_effect = error_from_status_code(504, {"error": "unavailable"})
        with pytest.raises(WorkflowsError) as exc:
            wf.set_run_budget(5, V1)
        assert "may or may not" in exc.value.suggestion and "usage" in exc.value.suggestion
        assert org.client.request.call_count == 1


# ---------------------------------------------------------------------------
# The refusal of a start
# ---------------------------------------------------------------------------

class TestRunBudgetExceeded:
    def test_a_refused_start_says_what_happened_and_what_to_do(self, wf, org):
        org.client.request.side_effect = error_from_status_code(409, {"error": RUN_BUDGET_EXCEEDED})
        with pytest.raises(WorkflowsError) as exc:
            wf.start_run("triage", "key-1", {"sid": "x"})
        err = exc.value
        assert err.error_code == RUN_BUDGET_EXCEEDED and err.status_code == 409
        assert str(err.raw_message).startswith("run_budget_exceeded: No run was started")
        assert "monthly run cap" in err.raw_message
        assert err.suggestion == RUN_BUDGET_HINT
        assert "Do not send it again" in err.suggestion and "workflow usage" in err.suggestion
        assert err.to_dict()["error_code"] == RUN_BUDGET_EXCEEDED
        assert org.client.request.call_count == 1
        kwargs = org.client.request.call_args.kwargs
        assert kwargs["retry_gateway_timeout"] is False and kwargs["retry_quota_errors"] is False

    def test_a_plain_conflict_keeps_its_meaning(self, wf, org):
        org.client.request.side_effect = error_from_status_code(409, {"error": "conflict"})
        with pytest.raises(WorkflowsError) as exc:
            wf.start_run("triage", "key-1")
        assert exc.value.error_code == "conflict" and exc.value.suggestion != RUN_BUDGET_HINT

    def test_a_webhook_refusal_is_explained_too(self):
        err = HTTPError("u", 409, "Conflict", {}, io.BytesIO(b'{"error": "run_budget_exceeded"}'))
        with patch("urllib.request.OpenerDirector.open", side_effect=err) as send:
            with pytest.raises(WorkflowsError) as exc:
                wf_mod.send_webhook(OID, "triage", b"{}", "k3y", "d-1", api_root="https://api.example.org")
        assert send.call_count == 1
        assert exc.value.error_code == RUN_BUDGET_EXCEEDED
        assert exc.value.suggestion == RUN_BUDGET_HINT
        assert "k3y" not in json.dumps(exc.value.to_dict())

    def test_an_unexpected_budget_code_on_an_answer_is_still_a_workflows_error(self, wf, org):
        # The answer route keeps only its own codes: anything else is relayed without the body.
        org.client.request.side_effect = error_from_status_code(409, {"error": RUN_BUDGET_EXCEEDED})
        with pytest.raises(WorkflowsError) as exc:
            wf.submit_answer("d" * 64, "ask", "c" * 64, {"ok": True})
        assert exc.value.error_code is None and exc.value.status_code == 409


# ---------------------------------------------------------------------------
# Assessment
# ---------------------------------------------------------------------------

def _ts(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


class TestAssess:
    @pytest.mark.parametrize("limit,units,status,available,pct", [
        (-1, 50, "unlimited", None, None),
        (0, 0, "stopped", 0, None),
        (100, 100, "reached", 0, 100.0),
        (100, 120, "reached", 0, 120.0),
        (100, 80, "alert", 20, 80.0),
        (100, 79, "ok", 21, 79.0),
    ])
    def test_status(self, limit, units, status, available, pct):
        row = _row(limit=limit, started=units, credited=0, manual=units, dr=0, schedule=0, webhook=0)
        out = wb.assess(row, "2026-10", now=_ts(2026, 11, 15))
        assert (out["status"], out["available"], out["used_percent"]) == (status, available, pct)
        assert out["forecast"] is None

    def test_forecast_is_a_labelled_estimate_for_the_current_month_only(self):
        row = _row(limit=100, started=40, credited=0, manual=40, dr=0, schedule=0, webhook=0)
        # 2026-11 has 30 days; at noon on the 16th, half the month has gone.
        out = wb.assess(row, "2026-11", now=_ts(2026, 11, 16))
        assert out["forecast"]["estimated_units"] == 80
        assert out["forecast"]["reaches_limit"] is False
        assert out["forecast"]["basis"].startswith("estimate")
        out = wb.assess(row, "2026-11", now=_ts(2026, 11, 7))
        assert out["forecast"]["reaches_limit"] is True

    def test_no_forecast_limit_flag_when_unlimited(self):
        out = wb.assess(_row(limit=-1), "2026-11", now=_ts(2026, 11, 16))
        assert "reaches_limit" not in out["forecast"]


# ---------------------------------------------------------------------------
# Allocation files
# ---------------------------------------------------------------------------

ALLOC = {
    "total": 1000,
    "orgs": [
        {"oid": OID, "label": "acme", "limit": 600, "workflows": {"triage": 100, "enrich": -1}},
        {"oid": OID2, "environment": "globex", "limit": 400},
    ],
}


class TestAllocations:
    def test_checks_and_sums(self):
        out = wb.check_allocations(ALLOC)
        assert out["total"] == 1000 and out["allocated"] == 1000
        assert out["orgs"][0]["workflows"] == {"enrich": -1, "triage": 100}
        assert out["orgs"][1] == {"oid": OID2, "label": None, "environment": "globex", "limit": 400, "workflows": {}}

    def test_an_org_may_be_listed_for_reports_only(self):
        out = wb.check_allocations({"orgs": [{"oid": OID}]})
        assert out["orgs"][0]["limit"] is None and out["total"] is None

    @pytest.mark.parametrize("change,match", [
        (lambda d: d.update(total=999), "more than the total"),
        (lambda d: d["orgs"][1].update(limit=-1), "finite limit"),
        (lambda d: d["orgs"][1].pop("limit"), "finite limit"),
        (lambda d: d["orgs"][1].update(oid=OID), "listed twice"),
        (lambda d: d["orgs"][1].update(oid="ABCDEF12-3333-4444-5555-666666666666"), "lowercase UUID"),
        (lambda d: d["orgs"][0].update(limit="600"), "JSON integer"),
        (lambda d: d["orgs"][0].update(limit=True), "run cap"),
        (lambda d: d["orgs"][0]["workflows"].update(Bad=1), "invalid workflow name"),
        (lambda d: d["orgs"][0]["workflows"].update(x=-5), "run cap"),
        (lambda d: d["orgs"][0]["workflows"].update(x="5"), "JSON integer"),
        (lambda d: d["orgs"][0].update(extra=1), "optional label"),
        (lambda d: d["orgs"][1].update(environment="bad env"), "environment"),
        (lambda d: d["orgs"][0].update(label=""), "label"),
        (lambda d: d.update(orgs=[]), "non-empty"),
        (lambda d: d.update(total=-1), "total"),
        (lambda d: d.update(select="all"), "optional \"total\""),
    ])
    def test_refusals(self, change, match):
        doc = copy.deepcopy(ALLOC)
        change(doc)
        with pytest.raises(ValidationError, match=match):
            wb.check_allocations(doc)

    def test_the_digest_ignores_formatting_but_not_content(self):
        a = wb.check_allocations(ALLOC)
        reordered = copy.deepcopy(ALLOC)
        reordered["orgs"][0]["workflows"] = {"enrich": -1, "triage": 100}
        assert wb.allocations_sha256(wb.check_allocations(reordered)) == wb.allocations_sha256(a)
        changed = copy.deepcopy(ALLOC)
        changed["orgs"][0]["workflows"]["triage"] = 101
        assert wb.allocations_sha256(wb.check_allocations(changed)) != wb.allocations_sha256(a)


# ---------------------------------------------------------------------------
# Fleet operations
# ---------------------------------------------------------------------------

class FakeOrg:
    """Per-organization caps and usage, with every call recorded."""

    def __init__(self, oid, caps, units=0, fail=None):
        self.oid, self.caps, self.units, self.fail = oid, dict(caps), units, fail
        self.calls = []

    def _row(self, name):
        limit, version = self.caps.get(name, (-1, "0"))
        units = self.units if name == "" else 0
        return _row(name, started=units, credited=0, manual=units, dr=0, schedule=0, webhook=0,
                    limit=limit, version=version)

    def get_run_usage(self, month=None, workflow=None, after=None):
        self.calls.append(("usage", month, workflow))
        if self.fail:
            raise self.fail
        return {"month": month or "2026-11", "resets_at": "2026-12-01T00:00:00Z",
                "organization": self._row(""), "workflows": [self._row(workflow)] if workflow else []}

    def list_run_usage(self, month=None):
        self.calls.append(("list", month))
        out = self.get_run_usage(month)
        out["workflows"] = [self._row(n) for n in sorted(self.caps) if n]
        return out

    def set_run_budget(self, limit, expected_version, workflow=None):
        self.calls.append(("set", limit, expected_version, workflow))
        name = workflow or ""
        if self.fail:
            raise self.fail
        if self.caps.get(name, (-1, "0"))[1] != expected_version:
            raise WorkflowsError("conflict", status_code=409, response_body={"error": "conflict"})
        self.caps[name] = (limit, V2)
        return {"workflow": name, "limit": limit, "version": V2}


def _fleet(orgs):
    by_oid = {o.oid: o for o in orgs}
    seen = []

    def workflows_for(entry):
        seen.append(entry)
        return by_oid[entry["oid"]]
    return workflows_for, seen


class TestFleet:
    def _alloc(self):
        return wb.check_allocations(ALLOC)

    def test_plan_lists_only_declared_differences_and_reads_nothing_else(self):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (100, V1), "other": (5, V1)}, units=550)
        globex = FakeOrg(OID2, {"": (400, V1)})
        workflows_for, seen = _fleet([acme, globex])
        plan = wb.plan_budgets(workflows_for, self._alloc())
        assert plan["changes"] == 1 and plan["errors"] == 0
        assert plan["allocations_sha256"] == wb.allocations_sha256(self._alloc())
        acme_row = plan["orgs"][0]
        assert acme_row["changes"] == [
            {"workflow": "", "limit": 600, "current_limit": 500, "expected_version": V1, "units": 550}]
        assert acme_row["unchanged"] == 2  # triage matches; enrich is -1 and never set
        assert plan["orgs"][1] == {"oid": OID2, "label": None, "changes": [], "unchanged": 1}
        assert ("usage", "2026-11", "other") not in acme.calls
        assert all(c[0] == "usage" for c in acme.calls + globex.calls)
        assert {e["environment"] for e in seen} == {None, "globex"}

    def test_plan_flags_a_cap_below_usage(self):
        acme = FakeOrg(OID, {"": (900, V1), "triage": (100, V1)}, units=700)
        globex = FakeOrg(OID2, {"": (400, V1)})
        plan = wb.plan_budgets(_fleet([acme, globex])[0], self._alloc())
        assert plan["orgs"][0]["changes"][0]["below_usage"] is True

    @pytest.mark.parametrize("failure", [error_from_status_code(403, "denied"), URLError("down")])
    def test_one_org_failing_never_stops_the_others(self, failure):
        acme = FakeOrg(OID, {}, fail=failure)
        globex = FakeOrg(OID2, {"": (1, V1)})
        plan = wb.plan_budgets(_fleet([acme, globex])[0], self._alloc())
        assert plan["errors"] == 1 and "error" in plan["orgs"][0]
        assert plan["orgs"][1]["changes"][0]["limit"] == 400

    def test_live_reduction_precedes_increase_even_with_edited_plan(self, monkeypatch):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (100, V1)})
        globex = FakeOrg(OID2, {"": (500, V1)})
        alloc = self._alloc()
        clients = _fleet([acme, globex])[0]
        plan = wb.plan_budgets(clients, alloc)
        plan["orgs"][1]["changes"][0]["current_limit"] = 1
        sent = []
        write = FakeOrg.set_run_budget

        def record(org, *args, **kwargs):
            sent.append(org.oid)
            return write(org, *args, **kwargs)

        monkeypatch.setattr(FakeOrg, "set_run_budget", record)
        result = wb.apply_plan(clients, wb.check_plan(plan, alloc), concurrency=1)
        assert result["applied"] == 2
        assert sent == [OID2, OID]

    def test_unchanged_fleet_member_must_still_match_and_be_readable(self):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (100, V1)})
        globex = FakeOrg(OID2, {"": (400, V1)})
        clients = _fleet([acme, globex])[0]
        alloc = self._alloc()
        planned = wb.check_plan(wb.plan_budgets(clients, alloc), alloc)
        globex.caps[""] = (550, V2)
        with pytest.raises(ValidationError, match="plan again"):
            wb.apply_plan(clients, planned)
        globex.fail = error_from_status_code(403, "denied")
        with pytest.raises(ValidationError, match="cannot verify"):
            wb.apply_plan(clients, planned)
        assert not any(c[0] == "set" for c in acme.calls + globex.calls)

    def test_no_reallocation_after_incomplete_read_or_conflicting_reduction(self):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (100, V1)})
        globex = FakeOrg(OID2, {"": (500, V1)})
        alloc = self._alloc()
        clients = _fleet([acme, globex])[0]
        plan = wb.plan_budgets(clients, alloc)
        with pytest.raises(ValidationError, match="incomplete"):
            wb.check_plan({**plan, "orgs": plan["orgs"][:1]}, alloc)
        globex.caps[""] = (450, V2)
        out = wb.apply_plan(clients, wb.check_plan(plan, alloc))
        assert out["conflicts"] == 1 and out["failed"] == 1
        assert not any(c[0] == "set" for c in acme.calls)
        assert out["orgs"][0]["results"][0]["error"] == "reduction_incomplete"

    def test_apply_sends_each_planned_write_once_and_reports_each_outcome(self):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (7, "0")})
        globex = FakeOrg(OID2, {"": (1, V1)})
        alloc = self._alloc()
        plan = wb.plan_budgets(_fleet([acme, globex])[0], alloc)
        # Someone changes globex's cap after the plan: its write must conflict, not overwrite.
        globex.caps[""] = (2, "c" * 64)
        planned = wb.check_plan(json.loads(json.dumps(plan)), alloc)
        out = wb.apply_plan(_fleet([acme, globex])[0], planned)
        assert (out["applied"], out["conflicts"], out["unknown"], out["failed"]) == (2, 1, 0, 0)
        assert acme.caps[""] == (600, V2) and acme.caps["triage"] == (100, V2)
        assert globex.caps[""] == (2, "c" * 64)
        assert [c for c in globex.calls if c[0] == "set"] == [("set", 400, V1, None)]
        assert out["orgs"][1]["results"][0]["result"] == "conflict"

    @pytest.mark.parametrize("failure,result", [
        (error_from_status_code(504, {"error": "unavailable"}), "unknown"),
        (WorkflowsError("The workflow write outcome is unknown", status_code=None), "unknown"),
        (error_from_status_code(403, "denied"), "failed"),
    ])
    def test_apply_never_retries_a_failed_write(self, failure, result):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (100, V1)})
        globex = FakeOrg(OID2, {"": (1, V1)})
        alloc = self._alloc()
        planned = wb.check_plan(wb.plan_budgets(_fleet([acme, globex])[0], alloc), alloc)
        # Fail only the write so the live allocation preflight still succeeds.
        acme.get_run_usage = lambda: {"organization": acme._row("")}
        acme.fail = failure
        out = wb.apply_plan(_fleet([acme, globex])[0], planned)
        assert out["orgs"][0]["results"][0]["result"] == result
        assert len([c for c in acme.calls if c[0] == "set"]) == 1
        assert out["applied"] == 1  # globex still applied

    def test_check_plan_refuses_a_plan_from_other_allocations_or_edited(self):
        acme = FakeOrg(OID, {"": (500, V1), "triage": (100, V1)})
        globex = FakeOrg(OID2, {"": (1, V1)})
        alloc = self._alloc()
        plan = wb.plan_budgets(_fleet([acme, globex])[0], alloc)
        other = copy.deepcopy(ALLOC)
        other["orgs"][1]["limit"] = 300
        with pytest.raises(ValidationError, match="other allocations"):
            wb.check_plan(plan, wb.check_allocations(other))
        edited = copy.deepcopy(plan)
        edited["orgs"][0]["changes"][0]["limit"] = 999
        with pytest.raises(ValidationError, match="not the one the allocations declare"):
            wb.check_plan(edited, alloc)
        edited = copy.deepcopy(plan)
        edited["orgs"][0]["changes"].append({"workflow": "other", "limit": 1, "expected_version": "0"})
        with pytest.raises(ValidationError, match="do not declare"):
            wb.check_plan(edited, alloc)
        edited = copy.deepcopy(plan)
        edited["orgs"].append({"oid": OID3, "changes": []})
        with pytest.raises(ValidationError, match="do not, or twice"):
            wb.check_plan(edited, alloc)
        edited = copy.deepcopy(plan)
        edited["orgs"][0]["changes"][0]["expected_version"] = "nope"
        with pytest.raises(ValidationError, match="expected_version"):
            wb.check_plan(edited, alloc)

    def test_verify_reports_drift_and_unread_orgs(self):
        acme = FakeOrg(OID, {"": (600, V1), "triage": (50, V1)})
        globex = FakeOrg(OID2, {}, fail=error_from_status_code(403, "denied"))
        out = wb.verify_budgets(_fleet([acme, globex])[0], self._alloc())
        assert out["in_sync"] is False and out["drifted"] == 1 and out["errors"] == 1
        assert out["orgs"][0]["drift"] == [{"workflow": "triage", "expected": 100, "actual": 50}]
        acme.caps["triage"] = (100, V2)
        globex.fail = None
        globex.caps[""] = (400, V1)
        assert wb.verify_budgets(_fleet([acme, globex])[0], self._alloc())["in_sync"] is True

    def test_report_adds_up_the_month_and_marks_a_partial_answer(self):
        acme = FakeOrg(OID, {"": (600, V1), "triage": (100, V1)}, units=500)
        globex = FakeOrg(OID2, {"": (-1, "0")}, units=30)
        third = FakeOrg(OID3, {}, fail=URLError("down"))
        alloc = wb.check_allocations({"orgs": [{"oid": OID}, {"oid": OID2}, {"oid": OID3}]})
        out = wb.fleet_report(_fleet([acme, globex, third])[0], alloc, month="2026-11", now=_ts(2026, 11, 16))
        t = out["totals"]
        assert (t["started"], t["units"], t["manual"], t["limit"], t["limited_orgs"], t["unlimited_orgs"]) == (
            530, 530, 530, 600, 1, 1)
        assert t["status"]["alert"] == 1 and t["status"]["unlimited"] == 1
        assert out["partial"] is True and out["errors"] == 1 and out["resets_at"] == "2026-12-01T00:00:00Z"
        assert out["orgs"][0]["usage"]["assessment"]["forecast"]["estimated_units"] == 1000
        assert ("usage", "2026-11", None) in acme.calls

    def test_report_defaults_to_the_current_utc_month_and_lists_workflows_on_request(self):
        acme = FakeOrg(OID, {"": (600, V1), "triage": (100, V1)})
        alloc = wb.check_allocations({"orgs": [{"oid": OID}]})
        out = wb.fleet_report(_fleet([acme])[0], alloc, include_workflows=True, now=_ts(2027, 1, 3))
        assert out["month"] == "2027-01" and acme.calls[0] == ("list", "2027-01")
        assert [w["workflow"] for w in out["orgs"][0]["workflows"]] == ["triage"]
        assert out["partial"] is False

    def test_concurrency_is_bounded(self):
        with pytest.raises(ValidationError, match="concurrency"):
            wb.plan_budgets(lambda e: None, self._alloc(), concurrency=17)
