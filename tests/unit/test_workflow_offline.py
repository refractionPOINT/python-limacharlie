"""What an author learns without an account: from a wrong fake, a schedule, a policy, a rule and an operation's name."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.sdk.workflows import render
from limacharlie.workflow import WorkflowProject
from limacharlie.workflow.check import (
    check_policy,
    check_profile,
    check_rules,
    draft_policy,
    extension_grant,
)
from limacharlie.workflow.contract import CATALOG, DEFS, canonical, sha256, validate
from limacharlie.workflow.describe import describe_operation
from limacharlie.workflow.files import wheels
from limacharlie.workflow.graph import mermaid, model
from limacharlie.workflow.schedule import NoTimeZones, check_schedule, next_starts
from limacharlie.workflow.testing import Fakes, WorkflowTestError, project
from limacharlie.workflow.testing import run as kit
from limacharlie.workflow.testing.answers import READY, ready_fields, wrong_answer
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401
from tests.unit.test_workflow_testing import TARGET, respond, respond_fakes, tool  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures" / "workflows"
EFFECTS = sorted(n for n, op in CATALOG["operations"].items() if op["kind"] == "effect")
# Answers with the verdict of the service's own check: [operation, accepted, answer, request].
ANSWERS = json.loads((FIXTURES / "answers.json").read_text())
CRON = json.loads((FIXTURES / "cron.json").read_text())


# ---- Fakes ----


def test_a_wrong_answer_is_the_one_that_the_service_refuses():
    for operation, accepted, value, request in ANSWERS:
        validate(CATALOG["operations"][operation]["outputs"], value)
        assert (wrong_answer(operation, value, request) is None) == accepted, (operation, value, request)
    assert {a[0] for a in ANSWERS} >= set(EFFECTS)


def test_a_page_of_a_search_holds_48_kib():
    page = next(a[2] for a in ANSWERS if a[0] == "search.query@2" and a[1])
    request = {"args": {"query": "q", "start_ms": 1, "end_ms": 2}}
    full = [{"text": "é" * 12_000 + "x" * 565}, {"text": "x" * 24_565}]
    assert wrong_answer("search.query@2", {**page, "rows": full}, request) is None
    full[1]["text"] += "x"
    assert "at most 49152 bytes of JSON, not 49153" in wrong_answer("search.query@2", {**page, "rows": full}, request)


def test_every_effect_has_a_ready_answer():
    assert sorted(READY) == EFFECTS
    seen = set()
    for operation, _, _, request in ANSWERS:
        if operation not in READY:
            continue
        seen.add(operation)
        fakes = Fakes().ok(operation)
        _, value = fakes.answer("effect", operation, request)
        validate(CATALOG["operations"][operation]["outputs"], value)
        assert wrong_answer(operation, value, request) is None, (operation, value)
    assert sorted(seen) == EFFECTS


@pytest.mark.parametrize("operation", ["cases.merge@2", "cases.add_entity@1"])
def test_an_answer_may_not_know_who_made_the_change(operation):
    request = next(a[3] for a in ANSWERS if a[0] == operation and a[1])
    _, value = Fakes().ok(operation, changed=None).answer("effect", operation, request)
    validate(CATALOG["operations"][operation]["outputs"], value)
    assert "changed" not in value and wrong_answer(operation, value, request) is None
    if operation == "cases.add_entity@1":
        # The entity was found with what the request asked for: another verdict would be another change.
        other = next(v for v in ("malicious", "benign") if v != request["args"].get("verdict"))
        assert "verdict" in wrong_answer(operation, {**value, "verdict": other}, request)


def test_a_ready_case_has_its_own_number():
    fakes = Fakes().ok("cases.create@2")
    first, second = ({"args": {"summary": s}} for s in "ab")
    numbers = [fakes.answer("effect", "cases.create@2", i)[1]["case_number"] for i in (first, second, first)]
    assert numbers == [1, 2, 1]
    fakes.ok("cases.create@2", case_number=7, outcome="existing_detection")
    value = fakes.answer("effect", "cases.create@2", first)[1]
    assert (value["case_number"], value["receipt"]["case_number"], value["created"]) == (7, 7, 0)


@pytest.mark.parametrize("operation,fields,why", [
    ("cases.create@2", {"number": 7}, "has no field number: it takes case_number, case_id, outcome"),
    ("okta.suspend@1", {"status": 7}, "has no field status: it takes none"),
    ("cases.get@1", {}, "is a read: set fakes.reads"),
    ("cases.made@1", {}, "is not an effect"),
])
def test_a_ready_answer_takes_known_fields_only(operation, fields, why):
    with pytest.raises(ValueError, match=why):
        Fakes().ok(operation, **fields)


def test_the_docstring_of_ok_names_every_field():
    text = Fakes.ok.__doc__
    for operation in READY:
        assert operation.partition("@")[0] in text
        assert all(f"``{field}" in text for field in ready_fields(operation)), operation


def test_an_effect_with_a_callback_has_no_ready_answer():
    with pytest.raises(ValueError, match="what the service calls back with"):
        Fakes().ok("http.send@1").answer("effect", "http.send@1", {"args": {}, "callback": {"name": "x"}})


def test_a_wrong_fake_names_its_field_and_the_ready_one(respond):  # noqa: F811
    with pytest.raises(WorkflowTestError) as refused:
        respond.run(inputs=TARGET, fakes=respond_fakes(receipt={"changed": True, "enabled": True, "name": "a1"}))
    text = str(refused.value)
    assert "enabled must be what this operation does: False, not True" in text and "fakes.ok('adapter.disable@3')" in text and "step '" in text


def test_a_ready_answer_runs(respond):  # noqa: F811
    run = respond.run(inputs=TARGET, fakes=respond_fakes(receipt={}).ok("adapter.disable@3"))
    assert run.state == "completed" and run.output == {"changed": True, "note": "isolate"}
    assert run.to_case("respond/ready")


def test_later_fakes_share_the_tables_of_the_first():
    first, later = Fakes(), Fakes(clock_ms=2_000_000_000_000)
    first.tables["runs"]["a"] = {"n": 1}
    later.tables = first.tables
    later.tables["seen"]["b"] = {"n": 2}
    assert dict(first.tables["seen"]) == {"b": {"n": 2}}
    # The record of the first run expired long before.
    assert dict(first.tables["runs"]) == {"a": {"n": 1}} and dict(later.tables["runs"]) == {}
    with pytest.raises(TypeError, match=r"fakes.tables\[alias\]\[key\] = value"):
        later.tables = {"runs": {}}


# ---- Schedules ----


def test_starts_are_those_of_the_service():
    for cron, zone, after, want in CRON["starts"]:
        try:
            got = next_starts(cron, zone, after=datetime.fromtimestamp(after, timezone.utc), count=len(want))
        except NoTimeZones as exc:
            pytest.fail(f"the tests need time zone data: {exc}")
        assert [int(s.timestamp()) for s in got] == want, (cron, zone, after)


def test_starts_when_the_clocks_change():
    # The service has the same table. A fixed hour starts once that day, and hours with a star go on through the change.
    # It is about 2024: no update of the time zone data changes the past.
    for cron, zone, after, want in CRON["clocks"]:
        try:
            got = next_starts(cron, zone, after=datetime.fromisoformat(after.replace("Z", "+00:00")), count=len(want))
        except NoTimeZones as exc:
            pytest.fail(f"the tests need time zone data: {exc}")
        assert [s.isoformat().replace("+00:00", "Z") for s in got] == want, (cron, zone, after)


def test_a_cron_expression_that_the_service_refuses():
    for cron in CRON["refused"]:
        with pytest.raises(ValueError, match="schedule.cron"):
            next_starts(cron, "UTC")
    for cron in CRON["accepted"]:
        assert next_starts(cron, "UTC")


SCHEDULE = {"cron": "0 7 * * 1-5", "timezone": "America/Vancouver", "missed": "skip", "inputs": {"n": 1}}
NUMBERS = {
    "in.json": canonical({
        "type": "object", "required": ["n"], "additionalProperties": False,
        "properties": {"n": {"type": "integer"}, "host": {"type": "string"}},
    })
}


@pytest.mark.parametrize("change,why", [
    ({"cron": "0 7 * * MON"}, "use numbers, such as 1-5"),
    ({"cron": "0 7 * * 7"}, "0 is Sunday"),
    ({"timezone": "Vancouver"}, "is not a time zone"),
    ({"timezone": "america/vancouver"}, "did you mean 'America/Vancouver'"),
    ({"missed": "all"}, 'use "once" or "skip"'),
    ({"inputs": {"n": "1"}}, "does not fit in.json: /n is not of type integer"),
    ({"inputs": {}}, "/n is missing"),
    ({"every": 5}, "every is not one of its fields"),
])
def test_a_wrong_schedule_is_named(change, why):
    doc = {"triggers": ["schedule"], "inputs": "in.json", "schedule": SCHEDULE}
    check_schedule(doc, NUMBERS)
    with pytest.raises(ValueError, match=why):
        check_schedule({**doc, "schedule": {**SCHEDULE, **change}}, NUMBERS)


def test_a_schedule_and_its_trigger_go_together():
    check_schedule({"triggers": ["manual"]}, {})
    with pytest.raises(ValueError, match="needs a \\[schedule\\]"):
        check_schedule({"triggers": ["schedule"]}, {})
    with pytest.raises(ValueError, match='triggers does not have "schedule"'):
        check_schedule({"triggers": ["manual"], "schedule": SCHEDULE}, {})


# ---- Policy, profile and rules ----

DOC = {
    "name": "respond", "triggers": ["manual", "dr"], "inputs": "in.json", "config": "config.json",
    "connections": {
        "cases": {"adapter": "cases@1", "operations": ["cases.create@2", "cases.get@1"]},
        "pager": {"adapter": "http@1", "operations": ["http.send@1"]},
    },
    "tables": {"seen": "write"}, "targets": [], "children": {},
    "activities": {"score": {"class": "small"}},
    "capture_fields": ["input.n"],
}
CONFIG = {"type": "object", "required": ["channel"], "additionalProperties": False, "properties": {"channel": {"type": "string"}}}
FILES = {**NUMBERS, "config.json": canonical(CONFIG)}
PROFILE = {"config": {"channel": "soc"}, "connections": {"pager": "pager-eu"}, "tables": {"seen": "seen-hosts"}}


def messages(findings, severity=None):
    return [f["message"] for f in findings if severity in (None, f["severity"])]


def test_every_extension_request_has_its_grant():
    for name, op in CATALOG["operations"].items():
        if op["inputs"] == "ExtensionInput":
            assert extension_grant(name) is None  # the action that each call names, see extension_actions
            continue
        assert (extension_grant(name) is not None) == ("ext.request" in op.get("permissions", []) or name == "jira.sync@1")


def test_the_draft_is_what_the_check_wants():
    policy, todo = draft_policy(DOC, PROFILE, ["general.risky"])
    assert policy == {
        "allow_manual": True,
        "dr_rules": ["general.risky"],
        "identity": "hive://secret/change-me",
        "operations": ["cases.create@2", "cases.get@1", "http.send@1"],
        "extensions": ["ext-cases/create_case"],
        "activity_classes": ["small"],
        "shared_connections": {"pager": "pager-eu"},
        "http_hosts": [],
        "tables": {"seen-hosts": "write"},
    }
    assert any("investigation.get" in line for line in todo) and any(line.startswith("http_hosts") for line in todo)
    policy["http_hosts"] = ["api.example.com"]
    assert check_policy(DOC, policy, PROFILE) == []
    # Nothing in it is there without a need.
    for field in set(policy) - {"allow_manual", "dr_rules"}:
        assert messages(check_policy(DOC, {k: v for k, v in policy.items() if k != field}, PROFILE), "error"), field
    validate("Policy", {"version": 3, "package_sha256": "0" * 64, "profile": "p", "profile_sha256": "0" * 64, **policy})


def test_what_a_policy_lacks_is_named():
    policy, _ = draft_policy(DOC, PROFILE)
    policy.update(operations=["cases.get@1", "http.sned@1"], extensions=[], tables={"seen-hosts": "read"}, allow_manual=False)
    policy.update(shared_connections={"pager": "other"}, http_hosts=["h"], capture={"fields": ["input.n", "input.x"]})
    found = messages(check_policy(DOC, policy, PROFILE))
    assert found == [
        "policy: operations has http.sned@1, which is not an operation: did you mean http.send@1?",
        "policy: operations must include cases.create@2, which the package uses",
        "policy: extensions must include ext-cases/create_case, which cases.create@2 needs",
        "policy: operations must include http.send@1, which the package uses",
        "policy: shared_connections has other for pager, and the profile has pager-eu",
        "policy: tables must grant write on seen-hosts, the record of the package's table seen",
        "policy: capture.fields has input.x, which is not a field that the package lets a policy capture",
        "policy: nothing starts this workflow, as allow_manual or dr_rules is not set",
    ]


def test_no_policy_is_one_finding():
    assert len(check_policy(DOC, None, PROFILE)) == 1


def test_what_a_profile_lacks_is_named():
    assert check_profile(DOC, FILES, PROFILE) == []
    found = messages(check_profile(DOC, FILES, {
        "config": {"chanel": "soc"}, "connections": {"cases": "x", "gone": "y"}, "children": {"tell": "0" * 64},
    }))
    assert found == [
        "profile: config does not fit config.json: /channel is missing",
        "profile: connections has cases, and cases@1 acts with the identity of the policy: remove it",
        "profile: connections must name the workflow_connection record for pager, a connection of the package to http@1",
        "profile: connections has gone, which is not in the package",
        "profile: tables must name the workflow_table record for seen, a table of the package",
        "profile: children must be exactly the child workflows of the package: {}",
    ]


@pytest.mark.parametrize("inputs,why", [
    ('{n: {$path: event/N}, host: "{{ .routing.hostname }}"}', None),
    ("{n: 4}", None),
    ('{n: "{{ .event.N }}"}', "/n is a template, which always gives a text, and the schema has the type integer"),
    ("{n: 4, hostname: x}", "/hostname is not a declared property"),
    ("{host: x}", "/n is missing"),
    ("{n: four}", "/n is not of type integer"),
    ("", "/n is missing"),
])
def test_the_inputs_of_a_rule(tmp_path, inputs, why):
    rule = f"""
hives:
  dr-general:
    risky:
      data:
        detect: {{event: json, op: exists, path: event}}
        respond:
        - action: start workflow
          workflow: respond
          inputs: {inputs}
        - action: start workflow
          workflow: another
          inputs: {{}}
"""
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "dr.yaml").write_text(rule)
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "dr.yaml").write_text(rule.replace("inputs: ", "inputs: {}\n          other: "))
    found = check_rules(DOC, FILES, "respond", [tmp_path], {"dr_rules": ["general.risky"]})
    assert [why in m and "general.risky" in m for m in messages(found, "warning")] == ([True] if why else [])
    assert messages(check_rules(DOC, FILES, "respond", [tmp_path], {}))[-1].endswith(
        "dr_rules of the policy does not have general.risky"
    )


@pytest.mark.parametrize("target, action, read", [
    ("detection", "inputs: {n: {$path: ts}}", ("inputs/n", "ts", "is added when the alert is stored", "gen_time")),
    ("detection", 'inputs: {n: 4}\n    key: "{{ .namespace }}"', ("key", "namespace", "is added when the alert is stored")),
    ("detection", "inputs: {n: {$path: event/N}}", ("inputs/n", "event", "detect/event")),
    ("detection", 'inputs: {n: 4, host: "{{ with .detect }}{{ $.ts }}{{ .ts }}{{ end }}"}', ("inputs/host", "ts")),
    ("detection", 'inputs: {n: 4, host: "{{ $d := .detect }}{{ $d.ts }} .ts {{ \\".ts\\" }}"}', None),
    ("detection", 'inputs: {n: {$path: detect/event/N}, host: "{{ .cat }}{{ .routing.hostname }}"}', None),
    ("detection", 'inputs: {n: {$path: gen_time}, host: "{{ (index .rule_tags 0).ts }}"}', None),
    ("edr", "inputs: {n: {$path: ts}}", ("inputs/n", "ts", "is added when the event is stored", "routing/event_time")),
    ("edr", "inputs: {n: {$path: detect/event/N}}", ("inputs/n", "detect", "write event")),
    ("edr", "inputs: {n: {$path: event/N}}", None),
    ("schedule", "inputs: {n: {$path: ts}}", None),  # Each kind of these events has its own form.
])
def test_a_rule_that_reads_what_no_live_event_has(tmp_path, target, action, read):
    (tmp_path / "rule.yaml").write_text(
        f"detect: {{op: exists, path: cat, target: {target}}}\n"
        f"respond:\n  - action: start workflow\n    workflow: respond\n    {action}\n"
    )
    found = [f for f in check_rules(DOC, FILES, "respond", [tmp_path]) if f["code"] == "field_not_live"]
    assert [f["severity"] for f in found] == (["warning"] if read else [])
    if read:
        where, field, *more = read
        said = f"{found[0]['message']} {found[0]['hint']}"
        assert f"{where} reads {field}, and a live" in said and all(text in said for text in more), said


LEVEL = '"{{ .detect_mtd.level }}"'


@pytest.mark.parametrize("detect, action, read", [
    ("op: exists, path: cat", f"inputs: {{n: 4, host: {LEVEL}}}",
     ("inputs/host", "detect_mtd/level", """'{{ default "" .detect_mtd.level }}'""", "op: exists, path: detect_mtd/level")),
    ("op: exists, path: cat", "inputs: {n: {$path: priority}}",
     ("inputs/n", "priority", "A $path has no default", """'{{ default "" .priority }}'""")),
    ("op: exists, path: cat", "inputs: {n: {$path: 'rule_tags/[0]'}}", ("inputs/n", "rule_tags/[0]", "path: rule_tags/[0].")),
    # An empty key is refused, and a delay is a duration.
    ("op: exists, path: cat", 'inputs: {n: 4}\n    key: "{{ .cat }}-{{- $.detect_data.user -}}"',
     ("key", "detect_data/user", """'{{ default "none" .detect_data.user }}'""")),
    ("op: exists, path: cat", 'inputs: {n: 4}\n    delay: "{{ .detect_mtd.wait }}"', ("delay", "detect_mtd/wait", 'default "0s"')),
    ("op: exists, path: cat", 'inputs: {n: 4}\n    flush: "{{ .detect_mtd.now }}"', ("flush", "detect_mtd/now", 'default "false"')),
    ("op: exists, path: cat", 'inputs: {n: 4, host: "{{ if .link }}x{{ end }}{{ .link }}"}', ("inputs/host", "link")),
    # The detection is about something else, or leaves out the alerts that have it.
    ("op: exists, path: detect_mtd/title", f"inputs: {{n: 4, host: {LEVEL}}}", ("inputs/host", "detect_mtd/level")),
    ("op: is, path: cat, value: noise, not: true", f"inputs: {{n: 4, host: {LEVEL}}}", ("inputs/host", "detect_mtd/level")),
    ("op: is greater than, path: priority, value: 3", f"inputs: {{n: 4, host: {LEVEL}}}", ("inputs/host", "detect_mtd/level")),
    # Handled, or in a place where that cannot be seen.
    ("op: exists, path: cat", """inputs: {n: 4, host: '{{ default "" .detect_mtd.level }}'}""", None),
    ("op: exists, path: cat", """inputs: {n: 4, host: '{{ .detect_mtd.level | default "" }}'}""", None),
    ("op: exists, path: cat", 'inputs: {n: 4, host: "{{ if .detect_mtd }}{{ .detect_mtd.level }}{{ else }}x{{ end }}"}', None),
    ("op: exists, path: cat", 'inputs: {n: 4, host: "{{ with .detect_mtd }}{{ .link }}{{ end }}"}', None),
    ("op: exists, path: cat", """inputs: {n: 4, host: '{{ "{{ .link }}" }} .link'}""", None),
    ("op: exists, path: cat", "inputs: {n: 4}\n    delay: '{{ if ge .priority 4 }}0s{{ else }}15m{{ end }}'", None),
    # Every alert has these, or it depends on the event.
    ("op: exists, path: cat", 'inputs: {n: {$path: gen_time}, host: "{{ .cat }}{{ .source_rule }}{{ .routing.hostname }}"}', None),
    ("op: exists, path: cat", "inputs: {n: {$path: detect/event/N}}", None),
    # The rule takes only alerts that have it, or alerts of rules that its author knows.
    ("op: exists, path: detect_mtd/level", f"inputs: {{n: 4, host: {LEVEL}}}", None),
    ("op: is greater than, path: priority, value: 3", "inputs: {n: {$path: priority}}", None),
    ("op: exists, path: detect_mtd/scores/total", "inputs: {n: {$path: detect_mtd/scores}}", None),
    ("op: or, rules: [{op: is, path: cat, value: a}, {op: starts with, path: cat, value: b}]", f"inputs: {{n: 4, host: {LEVEL}}}", None),
])
def test_a_rule_that_reads_what_an_alert_may_not_have(tmp_path, detect, action, read):
    (tmp_path / "rule.yaml").write_text(
        f"detect: {{target: detection, {detect}}}\nrespond:\n  - action: start workflow\n    workflow: respond\n    {action}\n"
    )
    # Here the workflow requires both inputs.
    needs_both = {**FILES, "in.json": canonical({**json.loads(FILES["in.json"]), "required": ["host", "n"]})}
    found = [f for f in check_rules(DOC, needs_both, "respond", [tmp_path]) if f["code"] != "rule_inputs"]
    assert [(f["code"], f["severity"]) for f in found] == ([("field_may_be_missing", "warning")] if read else []), found
    if read:
        where, field, *more = read
        said = f"{found[0]['message']} {found[0]['hint']}"
        assert f"{where} reads {field}, and not every alert has it" in said and all(text in said for text in more), said
        then = {"key": "never runs without its key", "delay": "the rule starts nothing", "flush": "the rule starts nothing"}
        assert then.get(where, "no run begins, because the workflow requires that input") in said
        assert ("Or take the input out of required" in said) == where.startswith("inputs/")


@pytest.mark.parametrize("inputs, needed", [
    # A run begins without an input that the schema does not require, at every depth.
    (f"{{n: 4, host: {LEVEL}}}", None),
    ("{n: {$path: priority}}", "inputs/n"),
    (f"{{n: 4, by: {{name: {LEVEL}, id: x, all: []}}}}", None),
    (f"{{n: 4, by: {{name: x, id: {LEVEL}, all: []}}}}", "inputs/by/id"),
    # A list with such an item is left out as a whole.
    (f"{{n: 4, tags: [a, {LEVEL}]}}", None),
    (f"{{n: 4, by: {{name: x, id: y, all: [{{id: {LEVEL}}}]}}}}", "inputs/by/all/0/id"),
])
def test_an_input_that_a_run_can_do_without(tmp_path, inputs, needed):
    text = {"type": "string", "maxLength": 64}
    item = {"type": "object", "required": ["id"], "additionalProperties": False, "properties": {"id": text}}
    by = {"type": "object", "required": ["all", "id"], "additionalProperties": False, "properties": {
        "name": text, "id": text, "all": {"type": "array", "maxItems": 4, "items": item}}}
    schema = {"type": "object", "required": ["n"], "additionalProperties": False, "properties": {
        "n": {"type": "integer"}, "host": text, "by": by, "tags": {"type": "array", "maxItems": 4, "items": text}}}
    (tmp_path / "rule.yaml").write_text(
        "detect: {target: detection, op: exists, path: cat}\n"
        f"respond:\n  - action: start workflow\n    workflow: respond\n    inputs: {inputs}\n"
    )
    found = check_rules(DOC, {**FILES, "in.json": canonical(schema)}, "respond", [tmp_path])
    said = [f["message"] for f in found if f["code"] == "field_may_be_missing"]
    assert [f"{needed} reads" in m for m in said] == ([True] if needed else []), found


@pytest.mark.parametrize("detect, accepted", [
    ("{op: exists, path: event/N}", False),
    ("{target: edr, op: exists, path: event/N}", False),
    ("{target: 5, op: exists, path: event/N}", False),  # Not a text, so it counts as missing.
    ("{event: json, op: exists, path: event/N}", True),
    ("{target: edr, event: json, op: exists, path: event/N}", True),
    ("{event: [json], op: exists, path: event/N}", False),
    ("{events: [json, NEW_PROCESS], op: exists, path: event/N}", True),
    ("{events: json, op: exists, path: event/N}", False),
    ("{events: [json, 4], op: exists, path: event/N}", False),
    ("{op: is tagged, tag: vip}", True),
    ("{op: is, path: routing/investigation_id, value: a}", True),
    ("{op: is, path: routing/hostname, value: a}", False),
    *((f"{{op: {op}, rules: [{first}, {{op: exists, path: event/N}}]}}", accepted) for op in ("and", "or") for first, accepted in (
        ("{op: is tagged, tag: vip}", True), ("{op: is, path: routing/investigation_id, value: a}", True),
        ("{event: json, op: exists, path: event/N}", False),
    )),
    ("{op: and, rules: [{op: exists, path: event/N}, {op: is tagged, tag: vip}]}", False),
    ("{op: and, rules: [{op: is tagged, tag: vip}, text]}", False),
    ("{op: and, rules: []}", False),
    ("{op: and, rules: {op: is tagged, tag: vip}}", False),
    ("{op: exists, path: event/N, rules: [{op: is tagged, tag: vip}]}", False),
    ("{target: detection, op: exists, path: cat}", True),
    ("{target: schedule, op: exists, path: event/N}", True),
])
def test_a_rule_that_does_not_name_its_events(tmp_path, detect, accepted):
    action = "{action: start workflow, workflow: respond, inputs: {n: 4}}"
    (tmp_path / "rule.yaml").write_text(f"detect: {detect}\nrespond: [{action}, {action}]\n")
    found = check_rules(DOC, FILES, "respond", [tmp_path])
    # Once for a rule, however often it starts the workflow.
    assert [(f["code"], f["severity"]) for f in found] == ([] if accepted else [("rule_refused", "warning")]), found
    if not accepted:
        assert found[0]["message"].startswith(f"{tmp_path / 'rule.yaml'}: ") and "event: json" in found[0]["message"]


@pytest.mark.parametrize("name, accepted", [
    ("ticket-changed", False), ("svc-desk-ex", True), ("svc-desk", False), ("desk-ex", False),
])
def test_the_name_of_a_rule_that_does_not_name_its_events(tmp_path, name, accepted):
    rules = {name: {"data": {
        "detect": {"op": "exists", "path": "event/N"},
        "respond": [{"action": "start workflow", "workflow": "respond", "inputs": {"n": 4}}],
    }}, "another": {"data": {
        "detect": {"op": "exists", "path": "event/N"}, "respond": [{"action": "start workflow", "workflow": "another"}],
    }}}
    (tmp_path / "rules.yaml").write_text(json.dumps({"hives": {"dr-general": rules}}))
    found = check_rules(DOC, FILES, "respond", [tmp_path])
    assert [f["code"] for f in found] == ([] if accepted else ["rule_refused"])
    assert all(f"general.{name}: " in f["message"] for f in found)


def test_an_action_outside_a_rule_has_no_rule_name(tmp_path):
    (tmp_path / "odd.yaml").write_text("hives: {action: start workflow, workflow: respond, inputs: {n: 4}}")
    assert check_rules(DOC, FILES, "respond", [tmp_path], {"dr_rules": []}) == []


def test_a_rule_file_that_is_not_yaml_is_named(tmp_path):
    (tmp_path / "dr.yml").write_text("respond:\n- action: start workflow\n  {{ bad")
    assert messages(check_rules(DOC, FILES, "respond", [tmp_path])) == [
        f"{tmp_path / 'dr.yml'} is not YAML, so its rules are not checked"
    ]


def test_the_placeholders_of_a_draft_are_refused(tmp_path):
    for policy, field in (
        ({"webhook_secret": "hive://secret/change-me"}, "webhook_secret"),
        ({"targets": {"eu": {"oid": "x", "api_key": "hive://secret/change-me"}}}, "targets.eu.api_key"),
    ):
        with pytest.raises(ValueError, match=f"^policy: {re.escape(field)} is still a placeholder: "):
            render(FIXTURES / "package", "respond", {}, policy=policy)


# ---- Operations by name ----


def test_every_operation_is_described_offline():
    for name, op in CATALOG["operations"].items():
        found = describe_operation(name)
        assert set(found["refusals"]) <= set(found["failures"]["failed"])
        assert {found[k]["$ref"].split("/")[-1] for k in ("inputs", "outputs")} == {op["inputs"], op["outputs"]}
        used = set(re.findall(r'#/\$defs/(\w+)', json.dumps(found)))
        assert used == set(found["$defs"]) <= set(DEFS)


def invoke(*args):
    return CliRunner().invoke(cli, ["--output", "json", "workflow", *map(str, args)])


def answer(result):
    """The JSON of a command, whose notes this click may have mixed in"""
    return json.JSONDecoder().raw_decode(result.output, result.output.index("{"))[0]


@pytest.fixture
def no_account(tmp_path, monkeypatch):
    for name in ("LC_OID", "LC_API_KEY", "LC_UID", "LC_CURRENT_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LC_CREDS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("HOME", str(tmp_path))


def test_schema_and_catalog_need_no_account(no_account):
    newest = answer(invoke("schema", "cases.update"))
    assert newest["operation"] == "cases.update@2" and newest["permissions"] == ["investigation.get", "investigation.set"]
    assert "did you mean http.send@1?" in invoke("schema", "http.sned@1").output
    assert "did you mean CaseInput?" in invoke("schema", "CaseInputs").output
    for args in ((), ("--offline",)):
        listed = invoke("catalog", *args)
        assert listed.exit_code == 0 and ("log in" in listed.output) == (not args)
        assert answer(listed)["operations"].keys() == CATALOG["operations"].keys()


# ---- pylock.toml and named files ----

WHEEL = "example-1.0.0-py3-none-any.whl"
PYPROJECT = b'[project]\nname = "p"\ndependencies = ["example"]\n'


def pylock(entry, head='lock-version = "1.0"\n'):
    return f"{head}{entry}".encode()


def entry(**change):
    fields = {"name": '"example"', "version": '"1.0.0"', "wheels": wheel(), **change}
    return "[[packages]]\n" + "".join(f"{k} = {v}\n" for k, v in fields.items() if v is not None)


def wheel(**change):
    fields = {"name": f'"{WHEEL}"', "size": "7", "hashes": f'{{sha256 = "{sha256(b"example")}"}}', **change}
    return "[{" + ", ".join(f"{k} = {v}" for k, v in fields.items() if v is not None) + "}]"


@pytest.fixture
def store(tmp_path):
    (tmp_path / WHEEL).write_bytes(b"example")
    return tmp_path


@pytest.mark.parametrize("lock,project,why", [
    (pylock(entry(archive='{url = "file:///x"}', wheels=None, version=None)), PYPROJECT, "has archive, which the service does not read"),
    (pylock(entry(wheels=wheel(url='"https://x"', size=None))), PYPROJECT, "has hashes, name, url, and must have exactly name, size"),
    (pylock(entry(wheels="[]")), PYPROJECT, "must have exactly one wheel"),
    (pylock(entry(name='"Example"')), PYPROJECT, "write it in lower case"),
    (pylock(entry(version='"2.0.0"')), PYPROJECT, "the wheel of another one"),
    (pylock(entry() + entry()), PYPROJECT, "sort the packages by name, each once"),
    (pylock(entry(), 'lock-version = "2.0"\n'), PYPROJECT, 'lock-version must be "1.0"'),
    (pylock(entry(), 'lock-version = "1.0"\nextras = []\n'), PYPROJECT, "remove extras"),
    (pylock(entry(wheels=wheel(name='"example-1.0.0-cp312-cp312-win_amd64.whl"'))), PYPROJECT, "does not run on linux-amd64"),
    (pylock(entry(**{"requires-python": '"<3.13"'})), PYPROJECT, "must allow 3.13"),
    (pylock(""), PYPROJECT, "example, a dependency in pyproject.toml, is missing"),
    (pylock(entry()), PYPROJECT.replace(b'"example"', b'"example>2"'), "wants 'example>2'"),
    (pylock(entry()), PYPROJECT.replace(b'"example"', b'"example[x]"'), "with no URL, extra or marker"),
    (pylock(entry()), b'[project]\nname = "p"\ndependencies = []\n', "nothing depends on example"),
    (pylock(entry(dependencies='[{name = "gone"}]')), PYPROJECT, "gone, a dependency of example, is missing"),
])
def test_a_wrong_pylock_says_what_to_change(store, lock, project, why):
    with pytest.raises(ValueError) as refused:
        wheels(lock, project, "linux-amd64", store)
    assert str(refused.value).startswith("pylock.toml: ") and why in str(refused.value)


def test_the_entry_that_a_refusal_shows_is_right(store):
    with pytest.raises(ValueError) as refused:
        wheels(pylock(entry(archive="{}", wheels=None)), PYPROJECT, "linux-amd64", store)
    shown = str(refused.value).partition("write\n")[2]
    assert wheels(pylock(shown), PYPROJECT, "linux-amd64", store) == {WHEEL: b"example"}


def test_a_wheel_that_is_not_the_pinned_one(store):
    good = pylock(entry())
    with pytest.raises(ValueError, match="with --wheels-dir"):
        wheels(good, PYPROJECT, "linux-amd64", None)
    (store / WHEEL).write_bytes(b"changed!")
    with pytest.raises(ValueError, match="it has 8 bytes and the sha256"):
        wheels(good, PYPROJECT, "linux-amd64", store)
    (store / WHEEL).unlink()
    with pytest.raises(ValueError, match="is not in"):
        wheels(good, PYPROJECT, "linux-amd64", store)


@pytest.mark.parametrize("change,why", [
    (("flow.py", "flow.py\", \"gone.py"), "include has gone.py, and there is no file gone.py"),
    (("schemas/event.json", "event.json"), "inputs is event.json, and there is no file event.json"),
])
def test_a_missing_file_is_named(local_project, change, why):  # noqa: F811
    toml = local_project.root / "workflow.toml"
    text = toml.read_text()
    old, new = (f'"{part}"' for part in change)
    assert old in text
    toml.write_text(text.replace(old, new))
    with pytest.raises(ValueError, match=f"^workflow.toml: {why}$"):
        local_project.lock()


# ---- The picture ----


def node(step, use="value", scope=(), **following):
    return {"id": step, "use": use, "scope": list(scope), "next": following, "with": {}}


def test_consecutive_steps_are_connected():
    plan = {"entry": "a", "nodes": [
        node("a"), node("each", "map"), node("one", scope=["each"]), node("two", "return", ["each"]),
        node("ask", "branch", then="yes", **{"else": "no"}), node("yes", next="both"), node("no", "return"),
        node("both", "effect", error="caught"), node("caught", "raise"), node("last"),
    ]}
    graph = model(plan)
    assert {(e["from"], e["to"], e["label"]) for e in graph["edges"]} == {
        ("a", "each", ""), ("each", "ask", ""), ("each", "one", "each"), ("one", "two", ""),
        ("ask", "yes", "then"), ("ask", "no", "else"), ("yes", "both", ""),
        ("both", "caught", "error"), ("both", "caught", ""),
    } and mermaid(graph).count("-->") == len(graph["edges"]) + 1


# ---- The commands ----

SCHEDULED = '''
[schedule]
cron = "0 7 * * 1-5"
timezone = "UTC"
missed = "skip"
inputs = {flag = true}
'''


def test_validate_compares_a_project_with_its_surroundings(local_project, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(WorkflowProject, "validate", lambda self: {"ok": True, "diagnostics": []})
    root = local_project.root
    where = ("--project", root)
    draft = tmp_path / "policy.json"
    assert answer(invoke("policy", "draft", *where, "--out", draft)) == {"policy": str(draft)}
    assert "cannot use the file" in invoke("policy", "draft", *where, "--out", draft).output  # Never over a file.
    policy = json.loads(draft.read_text())
    assert policy == answer(invoke("policy", "draft", *where))
    # A rule in the form of dr set has no name of its own.
    names = ("--rule-name", "mine", "--rule-name", "managed.theirs")
    assert "triggers in workflow.toml does not have dr" in invoke("policy", "draft", *where, *names).output
    manifest = (root / "workflow.toml").read_text()
    (root / "workflow.toml").write_text(re.sub(r"(?m)^triggers = .*$", 'triggers = ["dr", "manual"]', manifest))
    assert answer(invoke("policy", "draft", *where, *names))["dr_rules"] == ["general.mine", "managed.theirs"]
    (root / "workflow.toml").write_text(manifest)

    profile = tmp_path / "profile.json"
    profile.write_text("{}")
    around = ("--profile-file", profile, "--policy-file", draft)
    good = invoke("validate", *where, *around)
    assert good.exit_code == 0 and answer(good)["ok"], good.output
    assert "Rules here" not in good.output and "No rule" not in good.output
    # Whether it looked at the right rules, which nobody sees when nothing is wrong.
    name = re.search(r'(?m)^name = "(.*)"$', manifest)[1]
    (tmp_path / "rules").mkdir()
    none = invoke("validate", *where, "--rules", tmp_path / "rules")
    assert f"No rule in --rules starts the workflow {name}" in none.output
    monkeypatch.setattr("limacharlie.commands.workflow._check_around", lambda *args: None)
    rule = tmp_path / "rules/mine.yaml"
    rule.write_text(json.dumps({"hives": {"dr-general": {"mine": {"data": {"respond": [
        {"action": "start workflow", "workflow": name},
    ]}}}}}))
    assert f"Rules here that start it: {rule}: general.mine" in invoke("validate", *where, "--rules", tmp_path / "rules").output
    monkeypatch.undo()
    monkeypatch.setattr(WorkflowProject, "validate", lambda self: {"ok": True, "diagnostics": [], "plan": {}, "source_map": {}})
    assert answer(invoke("validate", *where)) == {"ok": True, "diagnostics": []}

    draft.write_text(json.dumps({"allow_manual": False}))
    profile.write_text(json.dumps({"config": {"surprise": 1}}))
    bad = invoke("validate", *where, *around)
    found = answer(bad)
    assert bad.exit_code == 4 and not found["ok"]
    assert {d["code"] for d in found["diagnostics"]} >= {"config_invalid", "never_starts"}
    # The same before the suite has a case, but not when the flow does not compile.
    suite = root / "tests/workflow.json"
    saved = suite.read_bytes()
    suite.write_text(json.dumps({"format": "limacharlie.workflow-tests", "version": 3, "suites": []}))
    for code, around_too in ("no_case", True), ("syntax_error", False):
        wrong = {"code": code, "severity": "error", "message": "m"}
        monkeypatch.setattr(WorkflowProject, "validate", lambda self, d=wrong: {"ok": False, "diagnostics": [d]})
        unfinished = invoke("validate", *where, *around)
        assert unfinished.exit_code == 4
        codes = [d["code"] for d in answer(unfinished)["diagnostics"]]
        assert codes[0] == code and ({"config_invalid", "never_starts"} <= set(codes)) is around_too
    suite.write_bytes(saved)
    monkeypatch.setattr(WorkflowProject, "validate", lambda self: {"ok": True, "diagnostics": []})
    # A setting that could never have an effect.
    unheard = tmp_path / "unheard.json"
    unheard.write_text(json.dumps({"monitor": {"approvals": True, "approval_escalation": {
        "after_seconds": 60, "channel": "leads", "approvers": ["key:k-1"],
    }}}))
    refused = invoke("validate", *where, "--policy-file", unheard)
    assert refused.exit_code == 4
    assert "policy: monitor.approval_escalation.approvers needs approvers: without that list everybody" in refused.output
    # render writes its file and says the same as warnings.
    out = tmp_path / "sync.yaml"
    rendered = invoke("render", "demo", *where, *around, "--out", out)
    assert rendered.exit_code == 0 and out.exists()
    assert {d["severity"] for d in answer(rendered)["diagnostics"]} == {"warning"}


def test_lock_refuses_a_schedule_and_prints_its_starts(local_project):  # noqa: F811
    toml = local_project.root / "workflow.toml"
    text = toml.read_text().replace('triggers = ["manual"]', 'triggers = ["manual", "schedule"]')
    toml.write_text(text + SCHEDULED)
    locked = invoke("lock", "--project", local_project.root)
    assert locked.exit_code == 0 and locked.output.count(" 07:00") == 3, locked.output
    toml.write_text(text + SCHEDULED.replace("1-5", "MON"))
    refused = invoke("lock", "--project", local_project.root)
    assert refused.exit_code == 4 and "use numbers, such as 1-5" in refused.output


# ---- pytest in a project ----


def run_pytest(root, *args):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2]), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "limacharlie.workflow.testing.plugin"]
    return subprocess.run([*command, *args, str(root)], cwd=root, env=env, capture_output=True, text=True, timeout=300)


def test_a_broken_suite_leaves_the_tests_of_the_project(tmp_path):
    (tmp_path / "workflow.toml").write_text("")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "workflow.json").write_text("{")
    (tmp_path / "tests" / "test_one.py").write_text("def test_ok():\n    pass\n")
    done = run_pytest(tmp_path, "--workflow-suite")
    assert done.returncode == 1 and "1 failed, 1 passed" in done.stdout, done.stdout + done.stderr


def test_the_wheels_of_the_command_are_those_of_every_project(tmp_path, monkeypatch):
    monkeypatch.setattr(kit, "_DEFAULT_WHEELS", [tmp_path])
    assert project(FIXTURES / "respond")._wheels == tmp_path
    assert project(FIXTURES / "respond", wheels_dir=FIXTURES)._wheels == FIXTURES
