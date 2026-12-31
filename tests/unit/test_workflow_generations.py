"""Projects of two generations of the toolchain on one machine, both made up: 1 has the pins of the shipped one."""

import base64
import copy
import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow as commands
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow import Toolchain, WorkflowProject, generation, release, toolchain
from limacharlie.workflow.contract import binary, canonical, loads, sha256
from limacharlie.workflow.generation import PINS, find, generations, newest, numbered
from limacharlie.workflow.project import unpack
from limacharlie.workflow.testing import Fakes, WorkflowTestError, project as local
from limacharlie.workflow.testing.run import _Session
from tests.unit.test_workflow_project import BUNDLE, DOCUMENT, EXPORT, LOCK, fake_python
from tests.unit.test_workflow_release import HOST, certificate, host  # noqa: F401  (fixtures)

SENTENCE = (
    "This project is locked for generation 1. If the step uses something newer, move the project to the newest "
    "generation: with Update to the newest version in the console, or with `limacharlie workflow lock --upgrade` in the "
    "newest limacharlie."
)
ADAPTER = {"lc": {"version": "1", "blob": {"sha256": "a" * 64, "size": 6, "media_type": "application/json"}}}
NEW_ADAPTER = {"tickets": {"version": "1", "blob": {"sha256": "b" * 64, "size": 7, "media_type": "application/json"}}}


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Both generations in the table, and a directory for the toolchains. Returns the pins of their tools"""
    first = {**release.table()[0], "epoch": 1}
    document = copy.deepcopy(DOCUMENT)
    document["schemas"]["HttpSendInput"]["properties"]["added"] = {"type": "object"}
    document["schemas"]["HttpResponse"]["properties"]["omitted"]["enum"].append("added")
    document["catalog"]["operations"]["http.send@1"]["description"] += " It has one more argument."
    raw = canonical(document["catalog"])
    blob = {"sha256": sha256(raw), "size": len(raw), "media_type": "application/json"}
    builder = {**first["runtime"]["builder_image"], "sha256": "b" * 64}
    second = {**first, "epoch": 2, "version": "2.0.0", "catalog": blob,
              "runtime": {**first["runtime"], "builder_image": builder}}
    # Not in order: the epoch says which is the newest.
    table = [first, second]
    monkeypatch.setattr(release, "table", lambda: table)
    monkeypatch.setattr(generation, "_document", {1: DOCUMENT, 2: document}.__getitem__)
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    monkeypatch.setattr(toolchain, "_private_group", lambda gid: False)
    (tmp_path / "py").mkdir()
    fake_python(tmp_path / "py" / "python3.13")
    return {
        1: {**LOCK, "adapters": ADAPTER},
        2: {**LOCK, **{key: second[key] for key in PINS}, "adapters": {**ADAPTER, **NEW_ADAPTER}},
    }


def files_of(tmp_path, epoch, pins):
    """The tool of a generation, which refuses every project, and its manifest"""
    exe = tmp_path / f"tool-{epoch}"
    answers = {
        "catalog": {"version": 1, "ok": True, "diagnostics": [], "catalog": numbered(epoch).catalog},
        "other": {"version": 1, "ok": False, "diagnostics": [
            {"severity": "error", "code": "unsupported_syntax", "message": f"from the tool of {epoch}"}]},
    }
    exe.write_text(f"""#!{Path(sys.executable).resolve()} -I
import json, sys
answers = json.loads({canonical(answers).decode()!r})
answer = answers.get(json.load(sys.stdin)["command"], answers["other"])
print(json.dumps(answer))
sys.exit(0 if answer["ok"] else 4)
""")
    exe.chmod(0o700)
    manifest = tmp_path / f"tool-{epoch}.json"
    manifest.write_bytes(canonical({
        "version": "1.0.0", "platform": toolchain.host_platform(), "sha256": sha256(exe.read_bytes()), "pins": pins,
    }))
    return exe, manifest


def install(tmp_path, epoch, pins):
    exe, manifest = files_of(tmp_path, epoch, pins)
    return Toolchain.install(exe, manifest, sha256(manifest.read_bytes()), tmp_path / "py" / "python3.13")


@pytest.fixture
def both(two, tmp_path):
    for epoch, pins in two.items():
        assert install(tmp_path, epoch, pins)["generation"] == epoch
    return two


@pytest.fixture
def old(both, tmp_path):
    """A project that is locked for 1"""
    project = WorkflowProject(tmp_path / "sample")
    project.init()
    project.lock(generation=1)
    return project


def run(*args):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", *map(str, args)])


def lock_of(project):
    return find(loads((project.root / "workflow.lock").read_bytes())).epoch


def moved(package, epoch):
    """The same package as built for another generation"""
    package = copy.deepcopy(package)
    m = package["manifest"]
    lock = {**loads(binary(package["blobs"].pop(m["lock"]["sha256"]))), **numbered(epoch).pins}
    raw = canonical(lock)
    m.update(numbered(epoch).pins, lock={**m["lock"], "sha256": sha256(raw), "size": len(raw)})
    package["blobs"][sha256(raw)] = base64.b64encode(raw).decode()
    return package


def test_the_pins_are_the_key(two):
    assert [g.epoch for g in generations()] == [2, 1] and newest().epoch == 2
    assert find(two[1]).epoch == 1 and find(two[2]).epoch == 2
    assert find(two[1]).id == sha256(canonical({key: two[1][key] for key in PINS}))
    for key in PINS:
        assert find({**two[1], key: {}}) is None and find({k: v for k, v in two[1].items() if k != key}) is None
    with pytest.raises(ValueError, match="does not have generation 3, only 2, 1: update it with pip install"):
        numbered(3)
    with pytest.raises(ValueError, match="does not have generation 0, only 2, 1$"):
        numbered(0)


def test_the_id_is_that_of_the_service():
    """The service computes the same one from the pins. A client asks for a generation with it"""
    assert numbered(12).id == "7f3762d5435185a9a8cbaed54c8e4befb3618586c551f4273917a23122796b3f"


def test_a_new_project_gets_the_newest(both, tmp_path):
    root = tmp_path / "fresh"
    assert run("workflow", "init", root).exit_code == 0
    done = run("workflow", "lock", "--project", root)
    assert done.exit_code == 0 and done.stderr == "" and lock_of(WorkflowProject(root)) == 2


def test_lock_keeps_the_generation(old):
    before = (old.root / "workflow.lock").read_bytes()
    # A dependency, and the first use of an adapter: each needs a new lock.
    with (old.root / "pyproject.toml").open("a") as f:
        f.write("# changed\n")
    with (old.root / "workflow.toml").open("a") as f:
        f.write('\n[connections.native]\nadapter = "lc@1"\noperations = []\n')
    done = run("workflow", "lock", "--project", old.root)
    assert done.exit_code == 0 and done.stderr == "", done.stderr
    assert lock_of(old) == 1 and (old.root / "workflow.lock").read_bytes() != before


def test_lock_says_when_the_generation_changes(old):
    first = (old.root / "workflow.lock").read_bytes()
    for args, said, epoch in [
        (["--upgrade"], "workflow.lock was for generation 1, and is now for generation 2 of the toolchain.\n", 2),
        (["--generation", "1"], "workflow.lock was for generation 2, and is now for generation 1 of the toolchain.\n", 1),
    ]:
        # Also with --quiet: nobody else sees that the project moved.
        done = CliRunner(mix_stderr=False).invoke(
            cli, ["--quiet", "--output", "json", "workflow", "lock", "--project", str(old.root), *args]
        )
        assert done.exit_code == 0 and done.stderr == said and lock_of(old) == epoch
        again = run("workflow", "lock", "--project", old.root, *args)
        assert again.exit_code == 0 and "did not change" in again.stderr and "was for" not in again.stderr
    assert (old.root / "workflow.lock").read_bytes() == first
    for args, why in ((["--upgrade", "--generation", "1"], "not both"), (["--generation", "9"], "does not have generation 9")):
        done = run("workflow", "lock", "--project", old.root, *args)
        assert done.exit_code == 4 and why in done.stderr
    assert (old.root / "workflow.lock").read_bytes() == first


def test_a_given_tool_never_locks_for_another_generation(old, both, tmp_path):
    raw = (old.root / "workflow.lock").read_bytes()
    given = WorkflowProject(old.root, tool=Toolchain(numbered(2)))
    for asked in ({}, {"generation": 1}):
        with pytest.raises(ValueError, match="the lock would be for generation 1, and the given tool is of another one"):
            given.lock(**asked)
    assert (old.root / "workflow.lock").read_bytes() == raw
    given.lock(upgrade=True)
    assert lock_of(old) == 2
    # A new project gets the generation of the tool.
    fresh = WorkflowProject(tmp_path / "fresh", tool=Toolchain(numbered(1)))
    fresh.init()
    fresh.lock()
    assert lock_of(fresh) == 1


@pytest.mark.parametrize("command", ["list", "init"])
@pytest.mark.parametrize("refusal", [
    None, WorkflowsError("unprocessable", 422, reason="UNSUPPORTED_VERSION", field="generation"),
    WorkflowsError("denied", 403),
])
def test_templates_of_the_service_are_those_of_the_newest_generation(both, tmp_path, monkeypatch, command, refusal):
    """A region without it is asked for what it lists by itself"""
    seen = []

    class Service:
        def get_authoring_catalog(self, generation=None):
            seen.append(generation)
            if refusal and generation:
                raise refusal
            return {"starters": [{"name": "from-service"}]}

        def get_starter(self, name, generation=None):
            files = {path: base64.b64encode(raw).decode() for path, raw in template.items()}
            return {"name": name, "files": files} if self.get_authoring_catalog(generation) else None

    source = WorkflowProject(tmp_path / "source")
    source.init()
    source.lock()
    template = {
        str(p.relative_to(source.root)): p.read_bytes()
        for p in source.root.rglob("*") if p.is_file() and "deployment" not in p.parts and p.suffix != ".pyi"
    }
    monkeypatch.setattr(commands, "_has_account", lambda ctx: True)
    monkeypatch.setattr(commands, "_get_workflows", lambda ctx: Service())
    args = ["template", "list"] if command == "list" else ["init", tmp_path / "made", "--template", "from-service"]
    done = run("workflow", *args)
    if refusal and refusal.status_code == 403:
        assert done.exit_code == 2 and seen == [newest().id]
        return
    assert done.exit_code == 0, done.stderr
    assert seen == ([newest().id, None] if refusal else [newest().id])


@pytest.mark.parametrize("raw, why, was", [
    (canonical({**LOCK, "catalog": {**LOCK["catalog"], "size": 1}}),
     "--upgrade, then publish again. If somebody locked it with a newer limacharlie, first update yours",
     "a generation that this version of limacharlie does not have"),
    (b"<<<<<<< HEAD\n", "workflow.lock is damaged", "a generation that this version of limacharlie does not have"),
    (b"{}", "workflow.lock is damaged", "a generation that this version of limacharlie does not have"),
])
def test_a_lock_of_no_known_generation_is_never_replaced_silently(old, raw, why, was):
    path = old.root / "workflow.lock"
    path.write_bytes(raw)
    for command in (["lock"], ["validate"], ["test"], ["build", "--out", "x"], ["stubs", "--out", "x"]):
        done = run("workflow", *command, "--project", old.root)
        assert done.exit_code == 4 and why in done.stderr and f"--project {old.root} --upgrade" in done.stderr, done.stderr
        assert path.read_bytes() == raw
    done = run("workflow", "lock", "--project", old.root, "--generation", "1")
    assert done.exit_code == 0 and lock_of(old) == 1
    assert done.stderr == f"workflow.lock was for {was}, and is now for generation 1 of the toolchain.\n"


def test_only_lock_writes_the_lock(old):
    path = old.root / "workflow.lock"
    before = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino
    for command, tool in (["validate"], 1), (["build", "--out", old.root / "x"], 1):
        done = run("workflow", *command, "--project", old.root)
        assert done.exit_code == 4 and f"from the tool of {tool}" in done.stdout
    old.stubs(old.root / "workflow_types.pyi")
    with pytest.raises(WorkflowTestError, match="from the tool of 1"):
        local(old.root).build()
    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) == before


def test_a_refused_project_hears_of_the_newer_generation(old):
    advice = {"code": "older_generation", "severity": "warning", "message": SENTENCE}
    for result in (old.validate(), old.build()):
        assert not result["ok"] and [d["code"] for d in result["diagnostics"]] == ["unsupported_syntax", "older_generation"]
        assert result["diagnostics"][1] == advice
    with pytest.raises(WorkflowTestError) as refused:
        local(old.root).build()
    assert SENTENCE in str(refused.value)
    old.lock(upgrade=True)
    for result in (old.validate(), old.build()):
        assert [d["message"] for d in result["diagnostics"]] == ["from the tool of 2"]


def test_an_adapter_of_the_newer_generation(old):
    with (old.root / "workflow.toml").open("a") as f:
        f.write('\n[connections.desk]\nadapter = "tickets@1"\noperations = []\n')
    with pytest.raises(ValueError) as refused:
        old.lock()
    assert str(refused.value) == f"missing adapter pin: the lock's toolchain does not have 'tickets@1'. {SENTENCE}"
    assert old.lock(upgrade=True)["adapters"] == NEW_ADAPTER


def test_a_package_is_opened_by_the_tool_of_its_generation(both, tmp_path, monkeypatch):
    used = []

    def answer(self, command, **fields):
        used.append((command, self.generation.epoch))
        return {"version": 1, "ok": True, "diagnostics": [], "comparison": {"state": "matched"}, "reports": [
            {"suite_id": "decision", "case_id": c, "passed": True} for c in ("then", "else")],
            "artifact_sha256": sha256(canonical((fields.get("package") or {"manifest": fields.get("manifest")})["manifest"]))}

    monkeypatch.setattr(Toolchain, "run", answer)
    here, later = WorkflowProject(tmp_path), moved(BUNDLE, 2)
    evidence = {**EXPORT["evidence"], "artifact_sha256": sha256(canonical(later["manifest"]))}
    here.test(BUNDLE)
    here.test(later)
    here.digest(later)
    assert used == [("test", 1), ("test", 2), ("validate", 2), ("digest", 2)]
    del used[:]
    # Two packages go to one tool: that of the newest.
    here.replay(BUNDLE, EXPORT)
    here.replay(BUNDLE, EXPORT, candidate=later)
    here.replay(later, evidence, candidate=BUNDLE)
    assert used == [("replay", 1), ("replay", 2), ("replay", 2)]


def test_a_package_of_no_known_generation(both, monkeypatch):
    later = moved(BUNDLE, 2)
    monkeypatch.setattr(release, "table", lambda first=release.table()[0]: [first])
    with pytest.raises(ValueError, match="built for a generation .* does not have: in its project, run limacharlie workflow lock --upgrade"):
        unpack(later)


@pytest.mark.parametrize("parent, child", [(1, 2), (2, 1), (1, 1)])
def test_a_parent_and_its_child_run_in_the_tool_of_the_newest(both, tmp_path, monkeypatch, parent, child):
    inner = local(tmp_path, package=moved(BUNDLE, child))
    outer = local(tmp_path, package=moved(BUNDLE, parent))
    outer._children, outer._files = {"digest": inner}, {}
    assert outer._tool.generation.epoch == max(parent, child)
    assert inner._tool.generation.epoch == child


@pytest.mark.parametrize("epoch", [1, 2])
def test_a_fake_answers_as_the_generation_of_its_flow(both, tmp_path, epoch):
    flow = local(tmp_path, package=moved(BUNDLE, epoch))
    session = _Session(flow, Fakes(), 0)
    at = {"step_id": "send", "path": [], "attempt": 1}

    def answers(omitted):
        session._answers("fakes.reads['x']", "http.get@1", {"status": 200, "omitted": omitted}, {"path": "/"}, at)

    answers("too_large")
    if epoch == 2:
        answers("added")
    else:
        with pytest.raises(WorkflowTestError, match="omitted must be one of"):
            answers("added")


@pytest.fixture
def online(two, host, tmp_path, monkeypatch):  # noqa: F811
    """Both toolchains, published"""
    served, seen, origin = host
    for entry in release.table():
        epoch = entry["epoch"]
        exe, manifest = files_of(tmp_path, epoch, two[epoch])
        served[f"/{epoch}/tool"], served[f"/{epoch}/tool.json"] = exe.read_bytes(), manifest.read_bytes()
        raw = manifest.read_bytes()
        entry["platforms"] = {HOST: {
            "manifest": {"url": f"{origin}/{epoch}/tool.json", "size": len(raw), "sha256": sha256(raw)},
            "binary": {"url": f"{origin}/{epoch}/tool", "size": len(exe.read_bytes())},
        }}
    monkeypatch.setattr(release, "python_candidates", lambda preferred=None: [tmp_path / "py" / "python3.13"])
    return served, seen


def test_a_project_downloads_only_its_own_toolchain(online, tmp_path):
    _, seen = online
    project = WorkflowProject(tmp_path / "sample")
    project.init()
    project.lock()
    assert {path for path, _ in seen} == {"/2/tool", "/2/tool.json"}
    project.lock(generation=1)
    assert [d["message"] for d in project.build()["diagnostics"]] == ["from the tool of 1", SENTENCE]
    assert len(seen) == 4


def test_after_tool_install_every_generation_builds_offline(online, tmp_path, monkeypatch):
    served, seen = online
    done = run("workflow", "tool", "install")
    assert done.exit_code == 0, done.stderr
    assert [g["generation"] for g in json.loads(done.stdout)["generations"]] == [2, 1]
    assert "toolchain 2.0.0" in done.stderr and len(done.stderr.splitlines()) == 2
    served.clear()
    del seen[:]
    monkeypatch.setenv(release.NO_DOWNLOAD, "1")
    for epoch in (1, 2):
        project = WorkflowProject(tmp_path / f"sample-{epoch}")
        project.init()
        project.lock(generation=epoch)
        assert project.build()["diagnostics"][0]["message"] == f"from the tool of {epoch}"
    verified = run("workflow", "tool", "verify")
    assert json.loads(verified.stdout) == {**json.loads(done.stdout), "missing": []} and seen == []


def test_an_installation_from_files_is_for_one_generation(two, tmp_path):
    install(tmp_path, 1, two[1])
    project = WorkflowProject(tmp_path / "sample")
    with pytest.raises(ValueError, match="missing workflow-tool of generation 2.* tool install --binary"):
        project.init()
    verified = json.loads(run("workflow", "tool", "verify").stdout)
    assert [g["generation"] for g in verified["generations"]] == [1] and verified["missing"] == [2]
    # The next one comes beside it.
    install(tmp_path, 2, two[2])
    project.init()
    project.lock(generation=1)
    assert project.build()["diagnostics"][0]["message"] == "from the tool of 1"
    assert json.loads(run("workflow", "tool", "verify").stdout)["missing"] == []
    # One that is damaged is an error, not a missing one.
    (toolchain._HOME / toolchain._receipt_name(numbered(1))).write_bytes(b"{}")
    assert run("workflow", "tool", "verify").exit_code == 4


def test_a_manifest_of_another_generation_is_refused(two, tmp_path):
    exe, manifest = files_of(tmp_path, 2, {**two[2], "catalog": {**two[2]["catalog"], "size": 1}})
    with pytest.raises(ValueError, match="of no generation"):
        Toolchain.install(exe, manifest, sha256(manifest.read_bytes()), tmp_path / "py" / "python3.13")


def test_schema_shows_the_newest_generation(two):
    assert "added" in json.loads(run("workflow", "schema", "http.send@1").stdout)["$defs"]["HttpSendInput"]["properties"]
    assert "added" in json.loads(run("workflow", "schema", "HttpSendInput").stdout)["$defs"]["HttpSendInput"]["properties"]
