"""Offline compiler protocol, collection and lock tests using only synthetic inputs."""

import json
import os
import select
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.workflow import Toolchain, WorkflowProject, toolchain
from limacharlie.workflow.contract import CATALOG, binary, canonical, loads, sha256
from limacharlie.workflow.files import check_path, collect
from limacharlie.workflow.project import junit, unpack

GOLDEN = Path(__file__).parent / "fixtures/workflows/decision.json"
ARTIFACT = "6bdab4191a53662b86488747019c0ae1be1fe0df71332048889cc144da6dbfb4"
BUNDLE = loads(GOLDEN.read_bytes())
LOCK = loads(binary(BUNDLE["blobs"][BUNDLE["manifest"]["lock"]["sha256"]]))


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Install a test protocol peer with no compiler or evaluator implementation."""
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    monkeypatch.setenv("SHOULD_NEVER_ESCAPE", "private")
    exe = tmp_path / "peer"
    python = Path(sys.executable).resolve()
    response = canonical({"version": 1, "ok": True, "diagnostics": [], "catalog": CATALOG})
    exe.write_text(f"""#!{python} -I
import sys,json,os
req = json.load(sys.stdin)
assert "SHOULD_NEVER_ESCAPE" not in os.environ
if req["command"] == "catalog":
    print({response.decode()!r})
elif req["command"] == "validate":
    print('{{"version":1,"ok":false,"diagnostics":[{{"severity":"error","code":"unsupported_syntax","message":"synthetic"}}]}}')
    sys.exit(4)
elif req["command"] == "digest":
    print("x"*100000)
else:
    import time
    time.sleep(30)
""")
    receipt = {
        "version": "1.0.0",
        "platform": toolchain.host_platform(),
        "sha256": sha256(exe.read_bytes()),
        "python": str(python),
        "python_sha256": sha256(python.read_bytes()),
        "pins": LOCK,
    }
    manifest = tmp_path / "manifest"
    manifest.write_bytes(canonical(receipt))
    return exe, manifest, sha256(manifest.read_bytes())


@pytest.fixture
def project(install, tmp_path):
    Toolchain.install(*install)
    p = WorkflowProject(tmp_path / "sample")
    p.init()
    p.lock()
    return p


def test_install_fail_closed(install, monkeypatch):
    exe, path, digest = install
    monkeypatch.chdir(exe.parent)
    with pytest.raises(ValueError):
        Toolchain()
    with pytest.raises(ValueError):
        Toolchain.install(exe, path, "a" * 64)
    for name, value in [
        ("version", "latest"),
        ("platform", "unknown"),
        ("python", "python3"),
        ("python_sha256", "0" * 64),
        ("sha256", "0" * 64),
    ]:
        saved = path.read_bytes()
        path.write_bytes(canonical(dict(loads(saved), **{name: value})))
        with pytest.raises(ValueError):
            Toolchain.install(exe, path, sha256(path.read_bytes()))
        path.write_bytes(saved)
    Toolchain.install(exe, path, digest)
    tool = Toolchain()
    tool._binary.write_text("changed")
    with pytest.raises(ValueError, match="digest mismatch"):
        tool.verify()


def test_refusal_output_deadline(project, monkeypatch):
    assert project.validate()["diagnostics"][0]["code"] == "unsupported_syntax"
    result = CliRunner().invoke(
        cli, ["--output", "json", "workflow", "validate", "--project", str(project.root)]
    )
    assert result.exit_code == 4
    assert not json.loads(result.output)["ok"]
    monkeypatch.setattr(toolchain, "MAX_RESPONSE", 4096)
    with pytest.raises(ValueError, match="output exceeds"):
        project.tool.run("digest")
    with pytest.raises(ValueError, match="timed out"):
        project.tool.run("test", timeout=0.1)
    monkeypatch.setattr(toolchain, "MAX_REQUEST", 1)
    with pytest.raises(ValueError, match="input"):
        project.tool.run("validate")


def test_template_and_canonical_bundle(project):
    assert sha256(canonical(BUNDLE["manifest"])) == ARTIFACT
    doc, files = collect(project.root, locked=True)
    raw, lock, tree = unpack(BUNDLE)
    m = BUNDLE["manifest"]
    assert lock == LOCK
    assert tree == canonical(m["source"])
    assert sorted(files) == sorted(
        [entry["path"] for entry in m["source"]] + ["workflow.lock", "pylock.toml", doc["suite"]]
    )
    assert files["workflow.lock"] == canonical(lock)
    assert files[doc["suite"]] == raw[m["suite"]["sha256"]]
    for entry in m["source"]:
        assert files[entry["path"]] == raw[entry["blob"]["sha256"]]
    with pytest.raises(FileExistsError):
        project.init()


@pytest.mark.parametrize(
    "bad",
    [
        "/abc",
        "foo/../abc",
        "foo/./bar",
        "foo//bar",
        "a\\b",
        "a:b",
        ".env",
        "deployment/x",
        "e\u0301",
        "a\n",
        "a" * 257,
    ],
)
def test_bad_paths(bad):
    with pytest.raises(ValueError):
        check_path(bad)


def test_ambiguous_or_unsafe_source(project, tmp_path):
    root = project.root
    (root / ".env").write_text("private")
    (root / "deployment").mkdir()
    (root / "deployment" / "secret.json").write_text("private")
    assert all(b"private" not in raw for raw in collect(root, locked=True)[1].values())
    malicious = root / "schemas" / "case.json"
    malicious.symlink_to(root / ".env")
    with pytest.raises(ValueError, match="symlink"):
        project.validate()
    malicious.unlink()
    os.link(root / ".env", malicious)
    with pytest.raises(ValueError, match="links"):
        project.validate()
    malicious.unlink()
    (root / "schemas/EVENT.json").write_text("{}")
    with pytest.raises(ValueError, match="collision"):
        project.validate()


def test_tampering_never_rewrites_lock(project):
    for filename in ["pylock.toml", "pyproject.toml", "workflow.lock"]:
        path = project.root / filename
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with pytest.raises(ValueError, match="lock"):
            project.validate()
        assert path.read_bytes() == original + b"\n"
        path.write_bytes(original)
    for mutate in ["order", "extra", "data", "length", "case"]:
        bundle = loads(GOLDEN.read_bytes())
        source = bundle["manifest"]["source"]
        if mutate == "order":
            source.reverse()
        if mutate == "extra":
            bundle["blobs"]["extra"] = ""
        if mutate == "data":
            bundle["blobs"][source[0]["blob"]["sha256"]] = "YQ=="
        if mutate == "length":
            source[0]["blob"]["size"] += 1
        if mutate == "case":
            source[1]["path"] = source[0]["path"].upper()
        with pytest.raises(ValueError):
            unpack(bundle)


def test_wheels(project, tmp_path):
    project.wheels = tmp_path / "store"
    project.wheels.mkdir()
    name = "sample-1.0-py3-none-any.whl"
    path = project.wheels / name
    path.write_bytes(b"example")
    (project.root / "pyproject.toml").write_text('[project]\ndependencies=["sample==1.0"]')
    lock = project.root / "pylock.toml"
    raw = f'''lock-version="1.0"
[[packages]]
name="sample"
version="1.0"
[[packages.wheels]]
name="{name}"
size=7
hashes.sha256="{sha256(b"example")}"
'''
    for bad in [
        raw.replace("none-any", "cp310-win32"),
        raw.replace("size=7", "size=0"),
        raw.replace('name="sample"', 'name="extra"'),
        raw.replace("1.0-py", "1.1-py"),
        raw.replace("sha256", "md5"),
        raw.replace(name, "../" + name),
    ]:
        lock.write_text(bad)
        with pytest.raises(ValueError):
            project.lock()
    lock.write_text(raw)
    project.lock()
    assert project.vendor(tmp_path / "copies") == [name]
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        project.validate()


def test_junit_and_partial_report(project, monkeypatch):
    fake = {
        "ok": True,
        "reports": [{"suite_id": "decision", "case_id": "then", "passed": True}],
        "artifact_sha256": ARTIFACT,
    }
    monkeypatch.setattr(project.tool, "run", lambda *a, **k: fake)
    with pytest.raises(ValueError, match="incomplete"):
        project.test(BUNDLE)
    assert project.test(BUNDLE, case="decision/then") == fake
    assert ET.fromstring(junit({"ok": False})).get("errors") == "1"
    with pytest.raises(ValueError, match="incomplete"):
        project.replay(BUNDLE, {"evidence": {}, "incomplete": True, "activity_logs": {}})


@pytest.mark.skipif(
    "LC_TEST_WORKFLOW_TOOL" not in os.environ, reason="requires externally pinned native workflow-tool"
)
def test_native_workflow_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    Toolchain.install(
        Path(os.environ["LC_TEST_WORKFLOW_TOOL"]),
        Path(os.environ["LC_TEST_WORKFLOW_MANIFEST"]),
        os.environ["LC_TEST_WORKFLOW_SHA256"],
    )
    p = WorkflowProject(tmp_path / "local")
    p.init()
    p.lock()
    assert p.validate()["ok"]
    assert p.build()["package"] == BUNDLE
    assert p.digest(BUNDLE) == ARTIFACT
    assert p.test(BUNDLE, junit_path=tmp_path / "suite.xml")["ok"]
    assert p.simulate(BUNDLE, case="decision/else")["ok"]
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


def test_read_hints_follow_broker_projections(project):
    from limacharlie.workflow.stubs import generate

    doc, files = collect(project.root, locked=True)
    read = {"operation": "sensor.get@1", "projection": ["/hostname"]}
    doc["reads"] = {"host": read}
    stub = generate(doc, files)
    assert "'hostname': str" in stub and "'sid':" not in stub
    assert "m.SensorInput" in stub and "m.SensorOutput" not in stub
    read["projection"] = ["/unknown"]
    with pytest.raises(ValueError):
        generate(doc, files)


def test_invalid_bundle_writes_private_junit_error(tmp_path):
    source = tmp_path / "bad.json"
    source.write_text("not JSON")
    dest = tmp_path / "report.xml"
    result = CliRunner().invoke(cli, ["workflow", "test", "--package", str(source), "--junit", str(dest)])
    assert result.exit_code == 4
    assert ET.parse(dest).getroot().get("errors") == "1"
    assert "not JSON" not in result.output


def test_install_private_from_first_mkdir(install, tmp_path, monkeypatch):
    home = tmp_path / ".limacharlie.d" / "workflow-tool"
    monkeypatch.setattr(toolchain, "_HOME", home)
    previous = os.umask(0o002)
    try:
        receipt = Toolchain.install(*install)
    finally:
        os.umask(previous)
    assert Toolchain().verify() == receipt
    for path in (home.parent, home):
        assert path.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("parent", [True, False])
@pytest.mark.parametrize("symlink", [True, False])
def test_install_refuses_unsafe_existing_path(install, tmp_path, monkeypatch, parent, symlink):
    home = tmp_path / "config" / "tool"
    monkeypatch.setattr(toolchain, "_HOME", home)
    path = home.parent if parent else home
    if not parent:
        home.parent.mkdir(mode=0o700)
    target = tmp_path / "elsewhere" if symlink else path
    target.mkdir()
    target.chmod(0o755 if symlink else 0o775)
    before = target.stat().st_mode
    if symlink:
        path.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe workflow-tool"):
        Toolchain.install(*install)
    assert target.stat().st_mode == before
    assert not list(target.iterdir())


def test_rejected_catalog_keeps_active_install(install):
    previous = Toolchain.install(*install)
    exe, manifest, _ = install
    # A protocol-valid success with no catalog fails the final catalog check.
    exe.write_text('#!/bin/sh\necho \'{"version":1,"ok":true,"diagnostics":[]}\'\n')
    digest = sha256(exe.read_bytes())
    manifest.write_bytes(canonical(dict(loads(manifest.read_bytes()), sha256=digest)))
    with pytest.raises(ValueError, match="wrong workflow-tool catalog"):
        Toolchain.install(exe, manifest, sha256(manifest.read_bytes()))
    assert Toolchain().verify() == previous
    assert {p.name for p in toolchain._HOME.iterdir()} == {"installed.json", previous["sha256"]}


def test_exchange_cleans_group_after_success(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "_HOME", tmp_path)
    # The grandchild releases stdout but holds this separate pipe open.
    # EOF proves the group was cleaned up even after the direct peer exited.
    fifo = tmp_path / "held"
    os.mkfifo(fifo)
    peer = tmp_path / "peer"
    peer.write_text(f"""#!{Path(sys.executable).resolve()} -I
import os, signal
if os.fork():
    os._exit(0)
writer = os.open({str(fifo)!r}, os.O_WRONLY)
print(os.getpid(), flush=True)
os.close(1)
signal.pause()
""")
    peer.chmod(0o700)
    with os.fdopen(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK), "rb") as reader:
        status, raw = toolchain._exchange(peer, sys.executable, b"", 5)
        if not select.select([reader], [], [], 2)[0]:
            os.kill(int(raw), toolchain.signal.SIGKILL)
            pytest.fail("grandchild survived the completed exchange")
        assert status == 0 and int(raw) > 0 and reader.read() == b""


@pytest.mark.skipif(
    "LC_TEST_WORKFLOW_TOOL" not in os.environ, reason="requires externally pinned native workflow-tool"
)
def test_native_adapter_composition(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    Toolchain.install(
        Path(os.environ["LC_TEST_WORKFLOW_TOOL"]),
        Path(os.environ["LC_TEST_WORKFLOW_MANIFEST"]),
        os.environ["LC_TEST_WORKFLOW_SHA256"],
    )
    project = WorkflowProject(tmp_path / "adapters")
    project.init()
    (project.root / "flow.py").write_bytes(GOLDEN.with_name("adapters.py").read_bytes())
    with (project.root / "workflow.toml").open("a") as manifest:
        manifest.write("""
effects = ["adapter.disable@1", "adapter.enable@1"]

[connections.native]
adapter = "lc@1"
operations = ["adapter.disable@1", "adapter.enable@1"]
""")
    project.lock()
    result = project.build()
    assert result["ok"], result["diagnostics"]
    assert [n["use"] for n in result["plan"]["nodes"]] == [
        "intent", "effect", "sleep_until", "intent", "effect"
    ]


def test_identity_read_hints(project):
    from limacharlie.workflow.stubs import generate

    doc, files = collect(project.root, locked=True)
    doc["reads"] = {"host": {
        "operation": "entity.resolve@1",
        "projection": ["/entity_id", "/observed_at_ms"],
    }}
    stub = generate(doc, files)
    assert "m.EntityInput" in stub
    assert "'entity_id': str" in stub and "'observed_at_ms': int" in stub
    assert "'confidence':" not in stub and "m.EntityResult" not in stub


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
operations = ["mail.action@1", "mail.message@1", "mail.quarantine@1"]

[reads.message]
operation = "mail.message@1"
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
    if w.branch("isolate", mail.verdict == "malicious"):
        request = w.value("request", {"msg_uuid": mail.msg_uuid, "mailbox_id": mail.mailbox_id,
                                      "provider": mail.provider, "expected_updated_at": mail.updated_at,
                                      "reason": "Reviewed malicious message", "event_id": "evt-1",
                                      "placement": "organization_policy"})
        change = w.intent("propose", "mail.quarantine@1", connection="native", target=mail.msg_uuid,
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
OPERATIONS = {
    "quota": "quota.sensor_raise@1", "mail": "mail.quarantine@1",
    "okta": "okta.suspend@1", "jira": "jira.sync@1",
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


@pytest.mark.skipif(
    "LC_TEST_WORKFLOW_TOOL" not in os.environ, reason="requires externally pinned native workflow-tool"
)
@pytest.mark.parametrize("name", sorted(PROVIDER_FLOWS))
def test_native_provider_effects(tmp_path, monkeypatch, name):
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    Toolchain.install(
        Path(os.environ["LC_TEST_WORKFLOW_TOOL"]),
        Path(os.environ["LC_TEST_WORKFLOW_MANIFEST"]),
        os.environ["LC_TEST_WORKFLOW_SHA256"],
    )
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


@pytest.mark.skipif("LC_TEST_WORKFLOW_TOOL" not in os.environ, reason="requires pinned native tool")
def test_native_host_read(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    Toolchain.install(
        Path(os.environ["LC_TEST_WORKFLOW_TOOL"]),
        Path(os.environ["LC_TEST_WORKFLOW_MANIFEST"]),
        os.environ["LC_TEST_WORKFLOW_SHA256"],
    )
    project = WorkflowProject(tmp_path / "identity")
    project.init()
    with (project.root / "workflow.toml").open("a") as manifest:
        manifest.write("""
[connections.native]
adapter = "lc@1"
operations = ["entity.resolve@1"]

[reads.host]
operation = "entity.resolve@1"
binding = "native"
projection = ["/entity_id", "/observed_at_ms"]
max_calls = 1
""")
    (project.root / "flow.py").write_text("""from limacharlie.workflow import Flow, workflow


@workflow
async def decide(w: Flow, event: dict) -> dict:
    match = await w.read("lookup", "host", type="hostname", value="desk")
    w.value("identity", match.entity_id)
    w.value("observed", match.observed_at_ms)
    return event
""")
    project.lock()
    result = project.build()
    assert result["ok"], result["diagnostics"]
    assert result["plan"]["nodes"][0]["use"] == "read"


@pytest.mark.parametrize("operation, inputs, projection, present, absent", [
    ("quota.sensor_plan@1", "QuotaPlanInput", ["/decision", "/revision"],
     ["'decision': Literal['sufficient', 'raise', 'limit', 'cooldown', 'pending', 'drift']", "'revision': str"],
     ["'usage':"]),
    ("mail.message@1", "MailInput", ["/verdict", "/updated_at"],
     ["'verdict': Literal['malicious',", "'updated_at': str"], ["'mailbox_id':"]),
    ("mail.action@1", "MailActionInput", ["/placement"],
     ["'placement': Literal['unconfirmed', 'fallback', 'already_quarantined', 'quarantine_observed']"],
     ["'completed_at':"]),
    ("okta.user@1", "OktaUserInput", ["/status", "/revision"],
     ["'status': Literal['STAGED',", "'revision': str"], ["'principal_id':"]),
    ("jira.inspect@1", "TicketLink", ["/decision", "/cursor"],
     ["'decision': Literal['send', 'matched', 'echo', 'local_only', 'conflict', 'pending']"],
     ["'peer_id':"]),
])
def test_provider_read_hints(project, operation, inputs, projection, present, absent):
    from limacharlie.workflow.stubs import generate

    doc, files = collect(project.root, locked=True)
    doc["reads"] = {"lookup": {"operation": operation, "projection": projection}}
    stub = generate(doc, files)
    assert f"args: m.{inputs}" in stub
    for text in present:
        assert text in stub
    for text in absent:
        assert text not in stub


def test_provider_effects_not_readable(project):
    from limacharlie.workflow.stubs import generate

    doc, files = collect(project.root, locked=True)
    for operation in OPERATIONS.values():
        doc["reads"] = {"lookup": {"operation": operation, "projection": ["/event_id"]}}
        with pytest.raises(ValueError):
            generate(doc, files)
