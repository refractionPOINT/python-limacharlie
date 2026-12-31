"""The local loop with the real compiler and simulator, where the unit tests use stand-ins.

Nothing here is skipped: without the tool these tests fail. README.md says how to get it.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from limacharlie.workflow import WorkflowProject, testing
from limacharlie.workflow.contract import canonical, loads, sha256
from limacharlie.workflow.testing.count import LIMIT, Count, count
from tests.unit.test_workflow_deps import wheel
from tests.unit.test_workflow_project import ARTIFACT, BUNDLE, EXPORT, GOLDEN, OPERATIONS, native_install
from tests.unit.test_workflow_testpackages import OURS


@pytest.fixture(autouse=True)
def tool(tmp_path, monkeypatch):
    native_install(tmp_path, monkeypatch)


def test_workflow_tool(tmp_path):
    # The folder names the workflow, and BUNDLE is the one named "decision".
    p = WorkflowProject(tmp_path / "decision")
    p.init()
    p.lock()
    assert p.validate()["ok"]
    assert p.build()["package"] == BUNDLE
    assert p.digest(BUNDLE) == ARTIFACT
    assert p.test(BUNDLE, junit_path=tmp_path / "suite.xml")["ok"]
    assert p.simulate(BUNDLE, case="decision/else")["ok"]

    def digest(value):
        return sha256(canonical(value))

    # A real recording of the first case, in the form of the service's export.
    recorded = p.test(BUNDLE)["reports"][0]
    marks = [
        digest(["lc.mark.v1", s["at"], s["state"], s.get("branch", ""), s.get("output"), s.get("intent")])
        for s in recorded["steps"]
    ]
    trace = digest(["lc.trace.v2", recorded["state"], sorted(marks), recorded["output"]])
    exported = {**EXPORT, "evidence": {**EXPORT["evidence"], "trace_sha256": trace}}
    replayed = p.replay(BUNDLE, exported, candidate=BUNDLE)
    assert replayed["ok"] and replayed["comparison"]["state"] == "matched"
    assert p.replay(BUNDLE, EXPORT)["comparison"]["state"] == "nondeterministic"
    suite = loads((p.root / "tests/workflow.json").read_bytes())
    suite["suites"][0]["cases"][0]["expect"]["assertions"][0]["equals"] = "else"
    report = p.simulate(BUNDLE, suite=suite)
    assert not report["ok"] and not report["reports"][0]["passed"]
    marker = tmp_path / "must-not-exist"
    (p.root / "flow.py").write_text(f"open({str(marker)!r}, 'w')\n")
    result = p.validate()
    assert not result["ok"] and result["diagnostics"][0]["span"]["path"] == "flow.py"
    assert not marker.exists()

    activity = WorkflowProject(tmp_path / "activity")
    selected = activity.templates()[1]
    with pytest.raises(ValueError, match="digest mismatch"):
        activity.init(template=selected["id"], template_sha256="a" * 64)
    activity.init(template=selected["id"], template_sha256=selected["project_sha256"])
    activity.lock()
    result = activity.build()
    assert result["ok"], result["diagnostics"]
    assert "activity" in result["source_map"]["nodes"][-1]
    report = activity.test(result["package"])
    assert not report["ok"]
    assert report["diagnostics"][0]["code"] == "isolated_runtime_unavailable"
    evidence = {**EXPORT["evidence"], "artifact_sha256": digest(result["package"]["manifest"])}
    outputs = [{"at": {"step_id": "respond", "path": [], "attempt": 1}, "value": {"flag": True}}]
    report = activity.replay(result["package"], {**EXPORT, "evidence": evidence, "activity_outputs": outputs})
    assert not report["ok"] and report["recorded_activities"] == ["respond"]


def test_a_suite_is_counted_before_a_publication(tmp_path, monkeypatch):
    """In a process of its own, as the command does it"""
    native_install(tmp_path, monkeypatch, home=tmp_path / ".limacharlie.d" / "workflow-tool")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[2]))
    activity = WorkflowProject(tmp_path / "activity")
    activity.init(template=activity.templates()[1]["id"])
    path = activity.root / "tests/workflow.json"
    suite = loads(path.read_bytes())
    only = suite["suites"][0]
    case = only["cases"][0]

    def counted(cases):
        # A suite has at most 50 cases.
        parts = {f"part-{n}": [] for n in range(2)}
        for n in range(cases):
            parts[f"part-{n % 2}"].append({**case, "id": f"case-{n}"})
        suite["suites"] = [{**only, "id": name, "cases": part} for name, part in parts.items()]
        path.write_bytes(canonical(suite))
        activity.lock()
        return count(activity.root)

    assert counted(LIMIT) == Count()  # It cannot start more, so it does not run.
    over = counted(LIMIT + 1)
    assert over == Count(LIMIT + 1) and over.error["code"] == "budget_exceeded"


def test_adapter_composition(tmp_path):
    project = WorkflowProject(tmp_path / "adapters")
    project.init()
    (project.root / "flow.py").write_bytes(GOLDEN.with_name("adapters.py").read_bytes())
    with (project.root / "workflow.toml").open("a") as manifest:
        manifest.write("""
effects = ["adapter.disable@3", "adapter.enable@3"]

[connections.native]
adapter = "lc@1"
operations = ["adapter.disable@3", "adapter.enable@3"]
""")
    project.lock()
    result = project.build()
    assert result["ok"], result["diagnostics"]
    assert [n["use"] for n in result["plan"]["nodes"]] == [
        "intent", "effect", "sleep_until", "intent", "effect"
    ]


# Approval-gated provider effects with their reads, written as users would.
PROVIDER_FLOWS = {
    "quota": ("""
[connections.native]
adapter = "lc@1"
operations = ["quota.sensor_plan@1", "quota.sensor_raise@1"]

[reads.capacity]
operation = "quota.sensor_plan@1"
binding = "native"
projection = ["/decision", "/desired", "/quota", "/revision"]
max_calls = 1
""", """
    plan = await w.read("plan", "capacity", headroom=110, increment=20, ceiling=200, cooldown_seconds=60)
    if w.branch("needed", plan.decision == "raise"):
        change = w.intent("change", "quota.sensor_raise@1", connection="native", target="sensor_quota",
                          args={"event_id": "evt-1", "revision": plan.revision, "expected_quota": plan.quota,
                                "desired": plan.desired, "headroom": 110, "increment": 20, "ceiling": 200,
                                "cooldown_seconds": 60},
                          operation_key="evt-1")
        {gate}
"""),
    "mail": ("""
[connections.native]
adapter = "lc@1"
operations = ["mail.action@1", "mail.message@2", "mail.quarantine@2"]

[reads.message]
operation = "mail.message@2"
binding = "native"
projection = ["/mailbox_id", "/msg_uuid", "/provider", "/updated_at", "/verdict"]
max_calls = 1

[reads.audit]
operation = "mail.action@1"
binding = "native"
projection = ["/completed_at", "/placement"]
max_calls = 1
""", """
    mail = await w.read("classify", "message", msg_uuid="0f1e2d3c-4b5a-4968-8776-655443322110")
    if w.branch("isolate", mail.get("verdict", "unknown") == "malicious"):
        request = w.value("request", {"msg_uuid": mail.msg_uuid, "mailbox_id": mail.get("mailbox_id", ""),
                                      "provider": mail.get("provider", "m365"),
                                      "expected_updated_at": mail.get("updated_at", ""),
                                      "reason": "Reviewed malicious message", "event_id": "evt-1",
                                      "placement": "organization_policy"})
        change = w.intent("propose", "mail.quarantine@2", connection="native", target=mail.msg_uuid,
                          args=request, operation_key="evt-1")
        {gate}
        audit = await w.read("verify", "audit", request=request, action_id="")
        w.value("observed", audit.placement == "quarantine_observed")
"""),
    "okta": ("""
[connections.directory]
adapter = "okta@1"
operations = ["okta.suspend@1", "okta.user@1"]

[reads.account]
operation = "okta.user@1"
binding = "directory"
projection = ["/org_id", "/principal_id", "/revision", "/status", "/user_id"]
max_calls = 2
""", """
    user = await w.read("resolve", "account", user_id="00uabcdefghij0123456")
    if w.branch("eligible", user.status == "ACTIVE" and user.user_id != user.principal_id):
        change = w.intent("propose", "okta.suspend@1", connection="directory", target=user.user_id,
                          args={"user_id": user.user_id, "org_id": user.org_id,
                                "principal_id": user.principal_id, "event_id": "evt-1",
                                "expected_revision": user.revision, "expected_status": "ACTIVE"},
                          operation_key="evt-1")
        {gate}
    current = await w.read("verify", "account", user_id=user.user_id)
    w.value("suspended", current.status == "SUSPENDED")
"""),
    "jira": ("""
[connections.desk]
adapter = "jira@1"
operations = ["jira.inspect@1", "jira.sync@1"]

[reads.inspect]
operation = "jira.inspect@1"
binding = "desk"
projection = ["/case_revision", "/case_status", "/content_sha256", "/cursor", "/decision", "/jira_revision", "/jira_status", "/peer_id"]
max_calls = 1
""", """
    link = w.value("link", {"case_number": 42, "case_id": "0f1e2d3c-4b5a-4968-8776-655443322110",
                            "project_id": "10000", "issue_id": "10001", "origin": "jira",
                            "field": "status", "case_status": "resolved", "jira_status": "3",
                            "transition_id": "31"})
    plan = await w.read("inspect_pair", "inspect", args=link)
    if w.branch("changed", plan.decision == "send"):
        change = w.intent("propose", "jira.sync@1", connection="desk", target="10001",
                          args={"link": link, "plan": plan, "event_id": "evt-1"}, operation_key="evt-1")
        {gate}
"""),
}
APPROVED = """vote = await w.approval("approve", change, timeout_s=300)
        await w.effect("send", change, approval=vote, timeout_s=30)"""


def _provider_project(tmp_path, name, gate):
    manifest, body = PROVIDER_FLOWS[name]
    project = WorkflowProject(tmp_path / f"{name}-{len(gate)}")
    project.init()
    approvals = '\napprovals = ["approve"]' if "approval(" in gate else ""
    with (project.root / "workflow.toml").open("a") as toml:
        toml.write(f'\neffects = ["{OPERATIONS[name]}"]{approvals}\n{manifest}')
    (project.root / "flow.py").write_text(
        "from limacharlie.workflow import Flow, workflow\n\n\n@workflow\n"
        "async def decide(w: Flow, event: dict) -> dict:"
        + body.replace("{gate}", gate) + "    return event\n"
    )
    project.lock()
    return project


@pytest.mark.parametrize("name", sorted(PROVIDER_FLOWS))
def test_provider_effects(tmp_path, name):
    result = _provider_project(tmp_path, name, APPROVED).build()
    assert result["ok"], result["diagnostics"]
    nodes = result["plan"]["nodes"]
    uses = [n["use"] for n in nodes]
    assert uses.count("approval") == 1 and uses.count("effect") == 1
    assert uses.index("read") < uses.index("intent") < uses.index("approval") < uses.index("effect")
    effect = next(n for n in nodes if n["use"] == "effect")
    assert "approval" in effect["with"]
    # The plan refuses the same effect when no approval guards it.
    unguarded = _provider_project(tmp_path, name, 'await w.effect("send", change, timeout_s=30)').build()
    assert not unguarded["ok"]
    assert [d["code"] for d in unguarded["diagnostics"]] == ["invalid_plan"]


FORM = """format = 1
name = "form"
entry = "flow:report"
include = ["activities/*.py", "flow.py", "schemas/*.json"]
inputs = "schemas/event.json"
outputs = "schemas/result.json"
config = "schemas/config.json"
suite = "tests/workflow.json"
runtime = "cpython-3.13-linux-amd64"
target = "linux-amd64"
triggers = ["manual"]
effects = ["http.send@1"]

[connections.lc]
adapter = "lc@1"
operations = ["search.query@2"]

[connections.sms]
adapter = "http@1"
operations = ["http.send@1"]

[reads.logons]
operation = "search.query@2"
binding = "lc"
projection = ["/cursor", "/missing", "/rows", "/stopped"]
max_calls = 4

[activities.count]
entry = "activities.logons:activity"
inputs = "schemas/event.json"
outputs = "schemas/result.json"
reads = ["logons"]
timeout_seconds = 60
class = "small"
"""
FORM_FLOW = """from limacharlie.workflow import Flow, workflow
from workflow_types import Inputs, Outputs


@workflow
async def report(w: Flow, event: Inputs) -> Outputs:
    found = await w.activity("search", "count", event)
    await w.effect("send_sms", "http.send@1", connection="sms", target=event["to"], operation_key=event["to"],
                   args={"method": "POST", "path": "/messages", "form": {"to": event["to"], "tag": ["a", "b"]}})
    return found
"""
FORM_ACTIVITY = """def activity(ctx, inputs):
    count, cursor, missing = 0, "", 0
    for n in range(4):
        args = {"query": "event:LOGON", "start_ms": inputs["start_ms"], "end_ms": inputs["end_ms"], "limit": 2}
        page = ctx.read("logons", args | ({"cursor": cursor} if cursor else {}), key=f"page-{n}")
        count += len(page["rows"])
        missing += sum(v for k, v in page["missing"].items() if k != "other_reasons")
        cursor = page["cursor"]
        if not cursor:
            break
    return {"count": count, "complete": page["stopped"] == "end" and not missing}
"""


SEARCH_FLOW = """from limacharlie.workflow import Flow, workflow
from workflow_types import Inputs, Outputs


@workflow
async def report(w: Flow, event: Inputs) -> Outputs:
    found = await w.activity("search", "count", event)
    return found
"""


def test_the_skill_reads_a_search_in_pages_that_fit(tmp_path):
    """Agents copy this example. A search that finds a lot gives full pages, and a step reads 256 KiB and returns 128 KiB."""
    import limacharlie.workflow

    skill = (Path(limacharlie.workflow.__file__).parent / "skill" / "reference.md").read_text()
    section = skill.split("## Searching in pages\n")[1].split("\n## ")[0]
    code = section.split("```python\n")[1].split("```")[0]
    calls = int(section.split("`max_calls = ")[1].split("`")[0])
    row = {"type": "object", "additionalProperties": False, "properties": {"text": {"type": "string"}}}
    types = {"query": {"type": "string"}, "start_ms": {"type": "integer"}, "end_ms": {"type": "integer"},
             "count": {"type": "integer"}, "complete": {"type": "boolean"}, "rows": {"type": "array", "items": row}}

    def run(name, code, calls):
        project = WorkflowProject(tmp_path / name)
        project.init()
        (project.root / "activities").mkdir()
        manifest = FORM.split('effects = [')[0] + "\n[connections.lc]" + FORM.split("[connections.lc]")[1]
        manifest = manifest.split("[connections.sms]")[0] + "[reads.logons]" + manifest.split("[reads.logons]")[1]
        for path, text in {
            "workflow.toml": manifest.replace("max_calls = 4", f"max_calls = {calls}"), "flow.py": SEARCH_FLOW,
            "activities/__init__.py": "", "activities/logons.py": code,
        }.items():
            (project.root / path).write_text(text)
        for schema, fields in {"event": ("query", "start_ms", "end_ms"), "result": ("count", "rows", "complete")}.items():
            (project.root / "schemas" / f"{schema}.json").write_bytes(canonical({
                "type": "object", "additionalProperties": False, "required": sorted(fields),
                "properties": {k: types[k] for k in fields},
            }))
        project.lock()
        fakes = testing.Fakes()
        rows = [{"text": ""}, {"text": "x"}]
        rows[0]["text"] = "x" * ((48 << 10) - len(canonical(rows)))
        none = {k: 0 for k in ("large_events", "large_rows", "read_errors", "unreadable", "too_slow", "other")}
        longest = loads((Path(limacharlie.workflow.__file__).parent / "schema.json").read_bytes())["$defs"]["search_cursor"]
        fakes.reads["logons"] = {"rows": rows, "count": 2, "cursor": "c" * longest["maxLength"], "stopped": "limit",
                                 "missing": {**none, "other_reasons": []}}
        return testing.project(project.root).run(
            "form", inputs={"query": "event:LOGON", "start_ms": 1000, "end_ms": 2000}, fakes=fakes)

    done = run("as-written", code, calls)
    assert done.state == "completed" and len(done.output["rows"]) == 2
    assert (done.output["count"], done.output["complete"]) == (2 * calls, False)
    # The limits hold in a test as they do in a run, so the example is at them and not far below.
    more = run("more-pages", code.replace(f"range({calls})", f"range({calls + 1})"), calls + 1)
    assert more.state != "completed" and "over the limit of 262144" in str(more.failures)
    every = run("every-row", code.replace("rows = rows or page", "rows += page"), calls)
    assert every.state != "completed" and "over the limit of 131072" in str(every.failures)


def test_a_form_and_the_pages_of_a_search(tmp_path):
    """A field of http.send@1 for an HTML form, and search.query@2"""
    project = WorkflowProject(tmp_path / "form")
    project.init()
    root = project.root
    (root / "activities").mkdir()
    for path, text in {
        "workflow.toml": FORM, "flow.py": FORM_FLOW, "activities/__init__.py": "", "activities/logons.py": FORM_ACTIVITY,
    }.items():
        (root / path).write_text(text)
    for name, fields in {
        "event": {"to": "string", "start_ms": "integer", "end_ms": "integer"},
        "result": {"count": "integer", "complete": "boolean"},
    }.items():
        (root / "schemas" / f"{name}.json").write_bytes(canonical({
            "type": "object", "additionalProperties": False, "required": sorted(fields),
            "properties": {k: {"type": v} for k, v in fields.items()},
        }))
    project.lock()
    wf = testing.project(root)
    inputs = {"to": "+15550100", "start_ms": 1000, "end_ms": 2000}
    none = {k: 0 for k in ("large_events", "large_rows", "read_errors", "unreadable", "too_slow", "other")}

    def page(rows, stopped, cursor="", **missing):
        return {
            "rows": [{"n": n} for n in range(rows)], "count": rows, "cursor": cursor, "stopped": stopped,
            "missing": {**none, "other_reasons": [], **missing},
        }

    def run(answer):
        fakes = testing.Fakes()
        fakes.reads["logons"] = answer
        fakes.ok("http.send@1")
        return wf.run("form", inputs=inputs, fakes=fakes)

    done = run(lambda args: page(1, "end") if "cursor" in args else page(2, "limit", "c"))
    assert done.state == "completed" and done.output == {"count": 3, "complete": True}
    assert done.effects[0]["args"]["form"] == {"to": "+15550100", "tag": ["a", "b"]}
    assert run(page(0, "cut", other=1, other_reasons=["row_cap"])).output == {"count": 0, "complete": False}
    for wrong, why in (
        (page(1, "end", "c"), "cursor must be empty when stopped is 'end'"),
        (page(1, "time"), "cursor must be there when stopped is 'time'"),
        (page(3, "end"), "at most the limit of the request: 2, not 3"),
        ({**page(1, "end"), "count": 2}, "count must be the number of rows: 1, not 2"),
        (page(0, "end", other=1), "must have other_reasons"),
        (page(0, "end", other=2, other_reasons=["b", "a"]), "must be sorted"),
    ):
        with pytest.raises(testing.WorkflowTestError, match=why):
            run(wrong)
    for code in ("query_refused", "cursor_expired", "search_not_free"):
        failed = run(testing.Fault("failed", code))
        assert (failed.state, failed.step("search").reason) == ("failed", code)


def test_reads_of_people_and_machines(tmp_path):
    project = WorkflowProject(tmp_path / "identity")
    project.init()
    with (project.root / "workflow.toml").open("a") as manifest:
        manifest.write("""
[connections.native]
adapter = "lc@1"
operations = ["entity.activity@1", "entity.resolve@2"]

[reads.host]
operation = "entity.resolve@2"
binding = "native"
projection = ["/entity_id", "/outcome"]
max_calls = 1

[reads.seen]
operation = "entity.activity@1"
binding = "native"
projection = ["/complete"]
max_calls = 1
""")
    flow = """from limacharlie.workflow import Flow, workflow


@workflow
async def decide(w: Flow, event: dict) -> dict:
    found = await w.read("lookup", "host", args=HOST)
    if w.branch("known", found["outcome"] == "matched"):
        await w.read("around", "seen", args={"entity_id": ID, SINCE})
    return event
"""
    now = testing.Fakes().clock_ms
    day = 24 * 3600 * 1000
    one = {"entity_id": "eh_abc", "kind": "host", "confidence": "authoritative", "approximate": False}
    found = {
        **one, "outcome": "matched", "candidates": [{**one, "via_type": "hostname"}], "confirmed_count": 1,
        "possible_count": 0, "logons_status": "ok", "observed_at_ms": now, "freshness": [],
    }
    nobody = {"outcome": "none", "complete": False, "logons_status": "ok", "observed_at_ms": now}

    def run(host='{"type": "hostname", "value": "desk"}', since=f'"since_ms": {now - 30 * day}', name='found.get("entity_id", "")'):
        text = flow.replace("HOST", host).replace("SINCE", since).replace("ID", name)
        (project.root / "flow.py").write_text(text)
        project.lock()
        result = project.build()
        if not result["ok"]:
            return result["diagnostics"]
        fakes = testing.Fakes()
        fakes.reads["host"], fakes.reads["seen"] = found, nobody
        return testing.project(project.root).run("decide", inputs={"flag": True}, fakes=fakes)

    # As the guide says: also inside the branch, the ID needs a default.
    assert "entity_id" in str(run(name='found["entity_id"]'))
    assert run().state == "completed"
    # The service refuses these itself, whatever a fake says, and so does a case that is made from the run.
    for wrong, step in (
        ({"host": '{"type": "hostname", "value": "localhost"}'}, "lookup"),
        ({"host": f'{{"type": "hostname", "value": "desk", "at_ms": {now}}}'}, "lookup"),
        ({"since": f'"since_ms": {now - 40 * day}'}, "around"),
        ({"since": f'"since_ms": {now - 40 * day}, "until_ms": {now - 9 * day}'}, "around"),
        ({"since": f'"since_ms": {now}, "until_ms": {now - 1}'}, "around"),
    ):
        done = run(**wrong)
        assert (done.state, done.step(step).reason) == ("failed", "invalid_request"), wrong
        case = done.to_case("loop/refused")["case"]
        assert case["observations"][-1]["result"] == {"status": "failed", "code": "invalid_request"}


DESK = """format = 1
name = "desk"
entry = "flow:open_ticket"
include = ["flow.py", "schemas/*.json"]
inputs = "schemas/event.json"
outputs = "schemas/result.json"
config = "schemas/config.json"
suite = "tests/workflow.json"
runtime = "cpython-3.13-linux-amd64"
target = "linux-amd64"
triggers = ["manual"]
effects = ["extension.request@1", "http.send@1"]

[connections.lc]
adapter = "lc@1"
operations = ["extension.request@1"]

[connections.desk]
adapter = "http@1"
operations = ["http.send@1"]
"""
DESK_FLOW = """from limacharlie.workflow import Flow, workflow
from workflow_types import Inputs, Outputs


@workflow
async def open_ticket(w: Flow, event: Inputs) -> Outputs:
    sent = await w.effect("send_ticket", "http.send@1", connection="desk", target=event["who"],
                          args={"method": "POST", "path": "/tickets", "json": {"who": event["who"]}})
    if w.branch("tell", event["tell"]):
        await w.effect("tell_them", "extension.request@1", connection="lc", target=event["who"],
                       args={"extension": "ext-desk", "action": "tell", "data": {"id": sent["json"]["id"]}})
    return {"status": sent["status"], "kind": sent.get("content_type", "")}
"""


def test_a_person_enters_only_what_every_path_reads(tmp_path):
    """The three kinds of answer fields, and the name of an extension's action in the list of changes"""
    project = WorkflowProject(tmp_path / "desk")
    project.init()
    root = project.root
    (root / "workflow.toml").write_text(DESK)
    (root / "flow.py").write_text(DESK_FLOW)
    for name, fields in {
        "event": {"who": "string", "tell": "boolean"}, "result": {"status": "integer", "kind": "string"},
    }.items():
        (root / "schemas" / f"{name}.json").write_bytes(canonical({
            "type": "object", "additionalProperties": False, "required": sorted(fields),
            "properties": {k: {"type": v} for k, v in fields.items()},
        }))
    project.lock()

    def run(entered, tell):
        fakes = testing.Fakes()
        fakes.effects["http.send@1"] = testing.Applied(entered)
        fakes.effects["extension.request@1"] = {"data": {}}
        return testing.project(root).run("desk", inputs={"who": "ana", "tell": tell}, fakes=fakes)

    # Every path reads the status, only one reads the ID, and the content type has a default.
    done = run({"status": 201, "json": {"id": "7"}}, True)
    assert done.state == "completed" and done.output == {"status": 201, "kind": ""}
    assert [(c["operation"], c.get("extension"), c.get("action")) for c in done.changes] == [
        ("http.send@1", None, None), ("extension.request@1", "ext-desk", "tell"),
    ]
    assert run({"status": 201}, False).output == {"status": 201, "kind": ""}
    lacks = run({"status": 201}, True)
    assert lacks.state == "failed" and [c["operation"] for c in lacks.changes] == ["http.send@1"]
    with pytest.raises(testing.WorkflowTestError, match="/status"):
        run({"json": {"id": "7"}}, True)


@pytest.mark.parametrize("version", ["0.1", "999.0"], ids=["older", "newer"])
def test_a_whole_test_with_other_versions_than_limacharlie_has(tmp_path, monkeypatch, version):
    """The tool and the plugin run on the packages of limacharlie, and the step on those of the lock"""
    native_install(tmp_path, monkeypatch, home=tmp_path / ".limacharlie.d" / "workflow-tool")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[2]))
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    index = tmp_path / "index"
    index.mkdir()
    for name, module in OURS.items():
        wheel(index, name, version, files={f"{module}/__init__.py": f"which = {version!r}\n"})
    project = WorkflowProject(tmp_path / "sample")
    project.init(template="activity@1")

    def workflow(*args):
        command = [sys.executable, "-m", "limacharlie", "--output", "json", "workflow", *args]
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=300)
        assert done.returncode == 0, done.stdout + done.stderr
        return loads(done.stdout.encode()), done.stderr

    workflow("deps", "add", "--project", str(project.root), *(f"{name}=={version}" for name in OURS), "--no-index", "--find-links", str(index))
    code = project.root / "decisions/classify.py"
    code.write_text(
        "import packaging, rfc8785, typing_extensions, yaml\n\n"
        f"assert {{m.which for m in (packaging, rfc8785, typing_extensions, yaml)}} == {{{version!r}}}\n\n" + code.read_text()
    )
    # A module of limacharlie that came later would get the packages of the project.
    (project.root / "tests/conftest.py").write_text(
        "import sys\nBEFORE = {name for name in sys.modules if name.startswith('limacharlie.')}\n\n"
        "def pytest_sessionfinish():\n"
        "    print('LATER', sorted({name for name in sys.modules if name.startswith('limacharlie.')} - BEFORE))\n"
    )
    (project.root / "tests/test_all.py").write_text(
        "from limacharlie.workflow.testing import Fakes, project\n\n"
        "def test_it():\n    wf = project('.')\n    wf._check_install()\n    assert wf.manifest and Fakes()\n"
    )
    workflow("lock", "--project", str(project.root))
    result, said = workflow("test", "--project", str(project.root), "--", "-s")
    assert result["packages_dir"].startswith(str(tmp_path / ".limacharlie.d/workflow-packages"))
    assert "LATER []" in said, said


def test_a_suite_that_the_tests_write_runs_as_they_leave_it(tmp_path, monkeypatch):
    """After a new environment, or a change of the flow, one `workflow test` brings the suite back"""
    native_install(tmp_path, monkeypatch, home=tmp_path / ".limacharlie.d" / "workflow-tool")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[2]))
    root = tmp_path / "respond"
    shutil.copytree(Path(__file__).parents[1] / "unit/fixtures/workflows/respond", root)
    suite = root / "tests/workflow.json"
    behind = loads(suite.read_bytes())
    behind["suites"][0]["cases"] = [case] = [c for c in behind["suites"][0]["cases"] if c["id"] == "approved"]
    [approval] = [o for o in case["observations"] if o["kind"] == "approval"]
    del approval["result"]["by"]
    behind = canonical(behind)
    suite.write_bytes(behind)
    WorkflowProject(root).lock()

    def workflow(command, *args):
        command = [sys.executable, "-m", "limacharlie", "--output", "json", "workflow", command, "--project", str(root), *args]
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=300)
        return done.returncode, loads(done.stdout.encode()), done.stderr

    code, result, _ = workflow("validate")
    assert code == 4 and "write_case" not in str(result), result
    # Tests that write nothing: a suite that is behind stays wrong, and nothing runs twice.
    test = root / "tests/test_flow.py"
    test.write_text("# write_case() would do it\ndef test_it():\n    pass\n")
    assert "write_case" not in str(workflow("validate")[1])
    code, result, said = workflow("test")
    assert code == 4 and not result["ok"] and said.count("test session starts") == 1, said

    write = (
        "from limacharlie.workflow.testing import Answered, Fakes, project, write_case\n\n\n"
        "def test_it():\n"
        "    fakes = Fakes()\n"
        "    fakes.signals['go'] = Answered({'note': 'ok'}, by='user:ana')\n"
        "    fakes.approvals['ask'] = Answered(True, by='user:bo')\n"
        "    fakes.ok('adapter.disable@3')\n"
        "    run = project('.').run(inputs={'name': 'one'}, fakes=fakes)\n"
        "    assert run.state == 'completed', repr(run)\n"
        "    write_case('tests/workflow.json', run, 'loop/approved')\n"
    )
    test.write_text(write)
    (root / "tests/a_folder.py").mkdir()  # nothing to read, and no reason to stop
    code, result, _ = workflow("validate")
    assert code == 4 and all("limacharlie workflow test" in d["hint"] for d in result["diagnostics"]), result
    code, result, said = workflow("test")
    assert code == 0 and result["ok"], said
    assert said.count("test session starts") == 2 and "everything runs once more" in said, said
    assert suite.read_bytes() != behind and workflow("validate")[0] == 0
    code, _, said = workflow("test")
    assert code == 0 and said.count("test session starts") == 1, said
    # With --no-suite nothing depends on the suite.
    suite.write_bytes(behind)
    code, _, said = workflow("test", "--no-suite")
    assert code == 0 and said.count("test session starts") == 1, said
