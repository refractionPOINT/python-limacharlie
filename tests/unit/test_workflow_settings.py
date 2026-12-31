"""Settings that would have no effect, requests that an operation refuses, and one rendering for many organizations. Offline only."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.workflow import package_sha256
from limacharlie.workflow.contract import loads
from limacharlie.workflow.files import collect
from limacharlie.workflow.flowcheck import check_requests, check_settings
from limacharlie.workflow.testing import Fakes, WorkflowTestError
from limacharlie.workflow.testing.run import _Session
from tests.unit.test_sdk_workflows import directory  # noqa: F401
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401

RESPOND = Path(__file__).parent / "fixtures" / "workflows" / "respond"
# A flow that asks one question for 600 seconds and one approval for 60.
DOC, FILES = collect(RESPOND, locked=False, check_suite=False)
# What a policy needs for the messages of its monitor.
SENDS = {"identity": "hive://secret/bot", "extensions": ["ext-feedback/send_notification"]}


def invoke(*args, **kwargs):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", *map(str, args)], **kwargs)


def org(n):
    return f"00000000-0000-4000-8000-{n:012d}"


# ---- settings and the flow ----


@pytest.mark.parametrize("policy, said", [
    ({"monitor": {"questions": ["go"], "channel": "soc"}}, None),
    ({"monitor": {"questions": ["goo"], "channel": "soc"}}, "names goo, which the workflow never waits for, so nobody is told: did you mean go?"),
    ({"monitor": {"questions": ["verdict"], "channel": "soc"}}, "it waits for go"),
])
def test_a_question_that_no_step_asks_is_an_error(policy, said):
    found = check_settings(DOC, FILES, {**SENDS, **policy})
    assert [(f["code"], f["severity"]) for f in found] == ([("question_unknown", "error")] if said else [])
    assert said is None or said in found[0]["message"]


def test_a_question_with_a_computed_name_can_be_any():
    policy = {**SENDS, "monitor": {"questions": ["goo"], "channel": "soc"}}
    helper = b"async def ask(w, name):\n    return await w.signal('ask', name, timeout_s=60)\n"
    assert check_settings(DOC, {**FILES, "helper.py": helper}, policy) == []
    assert check_settings(DOC, {**FILES, "helper.py": helper.replace(b"'ask', name", b"'ask', 'other'")}, policy)


@pytest.mark.parametrize("policy, said", [
    ({"monitor": {"approval_reminders_seconds": [30, 59], "approvals": True, "channel": "soc"}}, None),
    ({"monitor": {"approval_reminders_seconds": [30, 60], "approvals": True, "channel": "soc"}},
     "monitor.approval_reminders_seconds has 60, and the longest approval of the flow ends after 60 seconds"),
    ({"monitor": {"approval_escalation": {"after_seconds": 60, "channel": "leads"}, "approvals": True, "channel": "soc"}},
     "monitor.approval_escalation.after_seconds is 60"),
    ({"monitor": {"approval_escalation": {"after_seconds": 59, "channel": "leads"}, "approvals": True, "channel": "soc"}}, None),
    ({"monitor": {"failures": True}}, "monitor.failures asks for messages, and there is no channel for them"),
    # Each of them sends an event without a channel too.
    ({"monitor": {"silence_seconds": 3600, "slow_seconds": 60, "volume_per_hour": 9, "backlog_runs": 9, "queue_depth": 9,
                  "lag_seconds": 60}}, None),
    ({"limits": {"run_seconds": 601}}, None),
    ({"limits": {"run_seconds": 600}}, "limits.run_seconds is 600, and the step wait may wait 600 seconds"),
    ({"limits": {"run_seconds": 30}}, "the step wait may wait 600 seconds, as may ask"),
    ({}, None),
    ({"identity": "", "monitor": {"failures": True, "channel": "soc"}}, "no message goes to it without an identity"),
    ({"extensions": ["ext-cases/create_case"], "monitor": {"failures": True, "channel": "soc"}},
     "monitor names a channel, and no message goes to it without ext-feedback/send_notification in extensions"),
    ({"identity": "", "extensions": [], "monitor": {"approvals": True, "approval_channel": "soc"}},
     "without an identity and ext-feedback/send_notification in extensions"),
    ({"extensions": [], "monitor": {"approval_channel": "soc", "questions": ["go"]}}, "monitor names a channel"),
    # Nothing would go there with the grant either.
    ({"extensions": [], "monitor": {"approval_channel": "soc"}}, None),
    ({"extensions": [], "monitor": {"approval_escalation": {"after_seconds": 59, "channel": "leads"}}}, None),
])
def test_a_setting_without_effect_is_a_warning(policy, said):
    found = check_settings(DOC, FILES, {**SENDS, **policy})
    assert [(f["code"], f["severity"]) for f in found] == ([("no_effect", "warning")] if said else [])
    assert said is None or said in found[0]["message"]


def test_an_approval_may_be_in_a_file_that_the_flow_imports():
    policy = {**SENDS, "monitor": {"approval_reminders_seconds": [90],"approvals": True, "channel": "soc"}}
    helper = b"async def ask(w, change):\n    return await w.approval('second', change, quorum=2, timeout_s=120)\n"
    assert check_settings(DOC, FILES, policy)
    assert check_settings(DOC, {**FILES, "helper.py": helper}, policy) == []
    [found] = check_settings(DOC, {**FILES, "helper.py": helper}, {"approvers": ["a@example.com"]})
    assert "the approval second needs" in found["message"]
    # A time that is computed, or a file that does not parse, can be any.
    for unknown in (helper.replace(b"120", b"LONG"), b"def"):
        assert check_settings(DOC, {**FILES, "helper.py": unknown}, policy) == []


def test_more_votes_than_approvers():
    files = {**FILES, "flow.py": FILES["flow.py"].replace(b"approval(\"ask\", change,", b"approval(\"ask\", change, quorum=2,")}
    assert check_settings(DOC, files, {}) == check_settings(DOC, files, {"approvers": ["a@example.com", "b@example.com"]}) == []
    [found] = check_settings(DOC, files, {"approvers": ["a@example.com"]})
    assert "approvers has 1 of the 2 people that the approval ask needs" in found["message"]


def test_what_only_a_run_knows_is_not_judged():
    files = {**FILES, "flow.py": FILES["flow.py"].replace(b'"go"', b'event["name"]').replace(b"timeout_s=60)", b"timeout_s=event[\"t\"])")}
    policy = {**SENDS, "monitor": {"questions": ["other"],"approval_reminders_seconds": [9999], "approvals": True, "channel": "soc"}}
    assert check_settings(DOC, files, policy) == []
    assert check_settings(DOC, {**FILES, "flow.py": b"def ("}, policy) == []


# ---- what an operation refuses ----


def _creating(operation, args, form):
    call = f'    made = {form}("open", "{operation}", connection="lc", args={args})\n'
    return {**FILES, "flow.py": FILES["flow.py"].replace(b"    ok = ", call.encode() + b"    ok = ")}


@pytest.mark.parametrize("form", ["w.intent", "await w.effect"])
@pytest.mark.parametrize("operation, args, said", [
    ("cases.create@2", '{"summary": "é", "severity": "urgent"}', "severity must be one of the strings critical, high, medium, low or info"),
    ("cases.create@2", '{"detection": {"cat": "x"}}', "detection.detection_id is required"),
    ("cases.create@2", '{"detection": {"detect_id": event["id"], "cat": "x"}}', "detection.detect_id is not a known field"),
    ("cases.create@2", '{"detection": {"detection_id": event["id"], "cat": "x", "priority": "3"}}', "detection.priority must be a whole number from 0"),
    ("cases.create@2", '{"title": "x"}', "title is not a known field"),
    ("sensor.tag@1", '{"sid": event["sid"], "add": "x"}', "add must be"),
    ("cases.note@2", '{"case_number": 3, "content": 4}', "content must be a string"),
    ("cases.create@2", '{"detection": {"detection_id": event["id"], "cat": event["cat"]}, "severity": event["s"]}', None),
    ("cases.create@2", '{"detection": {"detection_id": "%s", "cat": "x"}, "severity": "high"}' % ("a" * 128), None),
    ("cases.create@2", '{"detection": event["detection"], "severity": "high"}', None),
    ("cases.create@2", '{"detection": {**event}}', None),
    ("no.such@1", '{"severity": 4}', None),
    # A map and free JSON, with a part that only a run knows.
    ("http.send@1", '{"method": "POST", "path": "/x", "headers": {"X-Host": event["host"]}, "json": {"a": {"host": event["host"]}}}', None),
    ("http.send@1", '{"method": "POST", "path": "/x", "headers": {"X-Host": 4}}', "headers.X-Host must be a string"),
])
def test_a_fixed_value_that_an_operation_refuses_is_found_at_its_place(operation, args, said, form):
    files = _creating(operation, args, form)
    found = check_requests(DOC, files)
    if said is None:
        assert found == []
        return
    [wrong] = found
    assert (wrong["code"], wrong["severity"]) == ("invalid_request", "error") and said in wrong["message"]
    assert "request:" not in wrong["message"] and operation in wrong["message"]
    assert files["flow.py"][wrong["span"]["start_byte"]:wrong["span"]["end_byte"]].decode() in args


# ---- render ----


@pytest.fixture
def shared(directory, monkeypatch):  # noqa: F811
    """A project with a shared policy, and where the values and files of its organizations go"""
    monkeypatch.setattr(workflow, "Client", lambda **kw: pytest.fail("unexpected authentication"))
    around = directory.parent / f"{directory.name}-config"
    (around / "values").mkdir(parents=True)
    (around / "profile.json").write_text("{}")
    (around / "policy.json").write_text(json.dumps({
        **SENDS, "allow_manual": True, "max_active": 10, "monitor": {"failures": True, "channel": "soc"},
    }))
    return directory, around


def render(shared, *more, out=True):
    root, around = shared
    return invoke(
        "render", "demo", "--project", root, "--profile-file", around / "profile.json", "--policy-file", around / "policy.json",
        *(("--out", around / "all.yaml") if out else ()), "--org-values", around / "values",
        "--org-out", around / "orgs/{oid}/workflow-demo.yaml", *more,
    )


def own(shared, n, **values):
    (shared[1] / "values" / f"{org(n)}.json").write_text(json.dumps(values))


def policy_of(shared, n=None):
    path = shared[1] / ("all.yaml" if n is None else f"orgs/{org(n)}/workflow-demo.yaml")
    return yaml.safe_load(path.read_text())["hives"]["workflow_policy"]["demo"]["data"]


def test_every_organization_gets_the_same_package_and_its_own_values(shared):
    own(shared, 1, max_active=50, monitor={"channel": "soc-emea"})
    own(shared, 2, max_active=None)
    result = render(shared)
    assert result.exit_code == 0, result.stderr
    digest = package_sha256(shared[0])
    assert [row["oid"] for row in loads(result.stdout)["orgs"]] == [org(1), org(2)]
    everyone, first, second = policy_of(shared), policy_of(shared, 1), policy_of(shared, 2)
    assert {p["package_sha256"] for p in (everyone, first, second)} == {digest}
    assert first == {**everyone, "max_active": 50, "monitor": {"failures": True, "channel": "soc-emea"}}
    assert second == {k: v for k, v in everyone.items() if k != "max_active"}

    # What was written is what --check finds, and it writes nothing itself.
    assert render(shared, "--check").exit_code == 0
    own(shared, 2, max_active=7)
    stale = render(shared, "--check")
    assert stale.exit_code == 4 and policy_of(shared, 2) == second
    assert "1 of 3 files are not what the project, the profile and the policy say now" in stale.stdout
    assert org(2) in stale.stdout


def test_a_copied_policy_on_another_package_is_found(shared):
    own(shared, 1, max_active=50)
    assert render(shared).exit_code == 0
    copied = shared[1] / "orgs" / org(3)
    copied.mkdir()
    text = (shared[1] / "all.yaml").read_text().replace(package_sha256(shared[0]), "a" * 64)
    (copied / "mine.yaml").write_text(text)
    # A workflow of another name is not about this one.
    (copied / "other.yaml").write_text(text.replace('"demo":', '"another":'))
    warned, failed = render(shared), render(shared, "--check")
    said = f"1 file of an organization pins another package than {package_sha256(shared[0])[:12]} for demo"
    assert warned.exit_code == 0 and said in warned.stdout and f"mine.yaml ({'a' * 12})" in warned.stdout
    assert failed.exit_code == 4 and loads(failed.stdout)["ok"] is False
    assert [d["code"] for d in loads(failed.stdout)["diagnostics"] if d["severity"] == "error"] == ["other_package"]


def test_a_release_that_was_not_rendered_for_everybody_fails_the_check(shared):
    own(shared, 1, max_active=50)
    assert render(shared).exit_code == 0
    source = shared[0] / "flow.py"
    source.write_bytes(source.read_bytes() + b"\n")
    found = render(shared, "--check")
    assert found.exit_code == 4 and "2 of 2 files are of another package" in found.stdout


@pytest.mark.parametrize("name, text, said", [
    ("acme.json", "{}", "the name must be the ID of the organization"),
    (f"{org(1)}.json", "[]", "must be an object with the fields of the policy that differ"),
    (f"{org(1)}.json", "{", "is not valid JSON"),
    (f"{org(1)}.json", '{"max_actives": 1}', org(1)),
    (f"{org(1)}.json", '{"package_sha256": "%s"}' % ("a" * 64), org(1)),
])
def test_wrong_values_of_one_organization_write_nothing(shared, name, text, said):
    own(shared, 2, max_active=5)
    (shared[1] / "values" / name).write_text(text)
    result = render(shared)
    assert result.exit_code == 4 and said in result.stderr
    assert not (shared[1] / "all.yaml").exists() and not (shared[1] / "orgs").exists()


def test_a_question_that_nobody_asks_writes_nothing(shared):
    own(shared, 1, monitor={"questions": ["verdict"]})
    result = render(shared)
    assert result.exit_code == 4 and "monitor.questions names verdict" in result.stdout and "Nothing was written." in result.stderr
    assert org(1) in result.stdout and not (shared[1] / "all.yaml").exists()


def test_strict_turns_a_warning_into_an_error(shared):
    own(shared, 1, monitor={"channel": None})
    warned = render(shared)
    assert warned.exit_code == 0 and "there is no channel for them" in warned.stdout
    (shared[1] / "all.yaml").unlink()
    refused = render(shared, "--strict")
    assert refused.exit_code == 4 and not (shared[1] / "all.yaml").exists()


@pytest.mark.parametrize("options, said", [
    ((), "name the file to write with --out"),
    (("--org-values", "x"), "--org-values needs --org-out"),
    (("--out", "x.yaml", "--org-out", "orgs/a.yaml"), "--org-out must have {oid}"),
])
def test_render_says_which_option_is_missing(shared, options, said):
    result = invoke("render", "demo", "--project", shared[0], "--profile-file", shared[1] / "profile.json", *options)
    assert result.exit_code == 4 and said in result.stderr


# ---- the rest of what a new author meets ----


def test_validate_is_strict_on_request(local_project, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(type(local_project), "validate", lambda self: {"ok": True, "diagnostics": []})
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"allow_manual": True, "monitor": {"failures": True}}))
    args = ("validate", "--project", local_project.root, "--policy-file", policy)
    warned, refused = invoke(*args), invoke(*args, "--strict")
    assert warned.exit_code == 0 and "there is no channel for them" in warned.stdout
    assert refused.exit_code == 4 and loads(refused.stdout)["ok"] is False


def test_a_rule_that_the_service_refuses_when_it_is_saved(local_project, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(type(local_project), "validate", lambda self: {"ok": True, "diagnostics": []})
    manifest = local_project.root / "workflow.toml"
    manifest.write_text(manifest.read_text().replace('triggers = ["manual"]', 'triggers = ["dr", "manual"]'))
    rule = {"detect": {"op": "exists", "path": "event/flag"}, "respond": [
        {"action": "start workflow", "workflow": local_project.root.name, "inputs": {"flag": True}}]}
    rules = tmp_path / "rules.yaml"
    args = ("validate", "--project", local_project.root, "--rules", rules)
    rules.write_text(json.dumps({"hives": {"dr-general": {"ticket-changed": {"data": rule}}}}))
    warned, refused = invoke(*args), invoke(*args, "--strict")
    said = [(d["code"], d["severity"], "general.ticket-changed: the service refuses this rule" in d["message"])
            for result in (warned, refused) for d in loads(result.stdout)["diagnostics"]]
    assert said == [("rule_refused", "warning", True), ("rule_refused", "error", True)]
    assert (warned.exit_code, refused.exit_code) == (0, 4)
    rule["detect"]["event"] = "json"
    rules.write_text(json.dumps({"hives": {"dr-general": {"ticket-changed": {"data": rule}}}}))
    assert invoke(*args, "--strict").exit_code == 0


@pytest.mark.parametrize("suites", [[], [{"id": "main", "name": "main", "cases": []}]])
def test_a_project_without_a_case_can_be_locked(local_project, suites):  # noqa: F811
    suite = local_project.root / "tests" / "workflow.json"
    suite.write_text(json.dumps({**json.loads(suite.read_text()), "suites": suites}))
    assert invoke("lock", "--project", local_project.root).exit_code == 0
    suite.write_text(json.dumps({**json.loads(suite.read_text()), "suites": [{"id": "main"}]}))
    assert invoke("lock", "--project", local_project.root).exit_code == 4


def test_a_schema_answer_has_only_what_the_type_needs():
    whole = loads((Path(workflow.__file__).parents[1] / "workflow" / "schema.json").read_bytes())
    shown = loads(invoke("schema", "Policy").stdout)
    assert 0 < len(shown["$defs"]) < len(whole["$defs"])
    text = json.dumps(shown)
    assert all(f'"#/$defs/{name}"' in text or name == "Policy" for name in shown["$defs"])
