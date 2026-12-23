"""Offline compiler protocol, collection and lock tests using only synthetic inputs."""

import base64
import json
import os
import select
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow import Toolchain, WorkflowProject, toolchain
from limacharlie.workflow.toolchain import COMPILER
from limacharlie.workflow.contract import CATALOG, binary, canonical, loads, sha256
from limacharlie.workflow.files import check_path, collect, lock_bytes
from limacharlie.workflow.project import junit, unpack

GOLDEN = Path(__file__).parent / "fixtures/workflows/decision.json"
ARTIFACT = "be199c1735b8d622738226fe69b0fc8e08f790b1701d5c295b78fac73dcf3496"
BUNDLE = loads(GOLDEN.read_bytes())
LOCK = loads(binary(BUNDLE["blobs"][BUNDLE["manifest"]["lock"]["sha256"]]))


PROBE_ARGS = "-I -S -c " + toolchain._PYTHON_PROBE


def fake_python(path, version="cpython 3 13 7", body=""):
    """A stand-in interpreter that answers only the isolated version probe."""
    path.write_text(f"""#!/bin/sh
[ -z "$SHOULD_NEVER_ESCAPE$HOME" ] || exit 9
[ "$LC_ALL" = C ] || exit 9
[ -z "$(ls -A)" ] || exit 9
[ "$*" = {PROBE_ARGS!r} ] || exit 9
{body}
echo {version}
""")
    path.chmod(0o700)
    return path


def manifest_doc(exe, **changes):
    return dict(
        {
            "version": "1.0.0",
            "platform": toolchain.host_platform(),
            "sha256": sha256(exe.read_bytes()),
            "pins": LOCK,
        },
        **changes,
    )


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Install a test protocol peer with no compiler or evaluator implementation."""
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "trusted")
    # The group of the test files may be this user's own. Here others are in it.
    monkeypatch.setattr(toolchain, "_private_group", lambda gid: False)
    monkeypatch.setenv("SHOULD_NEVER_ESCAPE", "private")
    exe = tmp_path / "peer"
    python = Path(sys.executable).resolve()
    response = canonical({"version": 1, "ok": True, "diagnostics": [], "catalog": CATALOG})
    exe.write_text(f"""#!{python} -I
import sys,json,os
req = json.load(sys.stdin)
assert "SHOULD_NEVER_ESCAPE" not in os.environ
assert os.environ["WORKFLOW_COMPILER_PYTHON"] == {str(tmp_path / "py" / "python3.13")!r}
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
    (tmp_path / "py").mkdir()
    interpreter = fake_python(tmp_path / "py" / "python3.13")
    manifest = tmp_path / "manifest"
    manifest.write_bytes(canonical(manifest_doc(exe)))
    return exe, manifest, sha256(manifest.read_bytes()), interpreter


@pytest.fixture
def project(install, tmp_path):
    Toolchain.install(*install)
    p = WorkflowProject(tmp_path / "sample")
    p.init()
    p.lock()
    return p


def test_install_fail_closed(install, monkeypatch):
    exe, path, digest, python = install
    monkeypatch.chdir(exe.parent)
    with pytest.raises(ValueError, match="missing workflow-tool"):
        Toolchain()
    with pytest.raises(ValueError, match="manifest digest mismatch"):
        Toolchain.install(exe, path, "a" * 64, python)
    compiler = dict(COMPILER, version="2.0.0")
    catalog = dict(toolchain.catalog_blob(), size=1)
    for doc, error in [
        (manifest_doc(exe, version="latest"), "manifest version"),
        (manifest_doc(exe, platform="plan9-mips"), "another platform"),
        (manifest_doc(exe, sha256="0" * 64), "workflow-tool digest mismatch"),
        (manifest_doc(exe, sha256="not-a-digest"), "hash must be a string of 64"),
        (manifest_doc(exe, python=str(python)), "exactly platform"),
        (manifest_doc(exe, python_sha256="0" * 64), "exactly platform"),
        ({k: v for k, v in manifest_doc(exe).items() if k != "pins"}, "exactly platform"),
        (manifest_doc(exe, pins=dict(LOCK, compiler=compiler)), "Lock|compiler or catalog"),
        (manifest_doc(exe, pins=dict(LOCK, catalog=catalog)), "catalog pin mismatch"),
        (manifest_doc(exe, pins={"compiler": COMPILER}), "Lock: format is required"),
        ([manifest_doc(exe)], "exactly platform"),
    ]:
        raw = canonical(doc)
        bad = exe.parent / "bad-manifest"
        bad.write_bytes(raw)
        with pytest.raises(ValueError, match=error):
            Toolchain.install(exe, bad, sha256(raw), python)
    # The trusted digest covers exact canonical bytes, not an equivalent document.
    pretty = json.dumps(manifest_doc(exe), indent=2).encode()
    path.write_bytes(pretty)
    with pytest.raises(ValueError, match="canonical JSON"):
        Toolchain.install(exe, path, sha256(pretty), python)
    path.write_bytes(canonical(manifest_doc(exe)))
    assert not toolchain._HOME.exists() or not list(toolchain._HOME.iterdir())
    result = Toolchain.install(exe, path, digest, python)
    assert result["manifest_sha256"] == digest
    assert result["sha256"] == sha256(exe.read_bytes())
    assert result["python"] == {"path": str(python), "sha256": sha256(python.read_bytes()), "version": "3.13.7"}
    assert set(result["trust"]) == {"distributor", "local"}
    tool = Toolchain()
    tool._binary.write_text("changed")
    with pytest.raises(ValueError, match="workflow-tool digest mismatch"):
        tool.verify()
    with pytest.raises(ValueError, match="workflow-tool digest mismatch"):
        Toolchain()


@pytest.mark.parametrize(
    "case, error",
    [
        ("relative", "absolute path"),
        ("missing", "does not exist"),
        ("directory", "executable regular file"),
        ("not_executable", "executable regular file"),
        ("world_writable", "writable by group or others"),
        ("group_writable", "writable by group or others"),
        ("old", "CPython 3.13"),
        ("pypy", "CPython 3.13"),
        ("garbage", "CPython 3.13"),
        ("fails", "CPython 3.13"),
        ("hangs", "compiler Python timed out"),
        ("floods", "compiler Python output exceeds limit"),
    ],
)
def test_install_refuses_untrusted_python(install, tmp_path, monkeypatch, case, error):
    exe, manifest, digest, python = install
    previous = Toolchain.install(*install)
    candidate = tmp_path / "py" / "candidate"
    if case == "relative":
        candidate = Path("py/python3.13")
        monkeypatch.chdir(tmp_path)
    elif case == "directory":
        candidate.mkdir()
    elif case == "not_executable":
        fake_python(candidate).chmod(0o600)
    elif case == "world_writable":
        fake_python(candidate).chmod(0o707)
    elif case == "group_writable":
        fake_python(candidate).chmod(0o770)
    elif case == "old":
        fake_python(candidate, "cpython 3 12 9")
    elif case == "pypy":
        fake_python(candidate, "pypy 3 13 0")
    elif case == "garbage":
        fake_python(candidate, "cpython 3 13 x")
    elif case == "fails":
        fake_python(candidate, body="exit 1")
    elif case == "hangs":
        fake_python(candidate, body="sleep 30")
    elif case == "floods":
        fake_python(candidate, body="yes cpython")
    with monkeypatch.context() as probe:
        if case == "hangs":
            probe.setattr(toolchain, "PYTHON_TIMEOUT", 1)
        with pytest.raises(ValueError, match=error):
            Toolchain.install(exe, manifest, digest, candidate)
    # The earlier working installation is still active and intact.
    assert Toolchain().verify() == previous
    assert {p.name for p in toolchain._HOME.iterdir()} == {"installed.json", previous["sha256"]}


@pytest.mark.parametrize("mode", [0o777, 0o775])
def test_untrusted_interpreter_ancestor(install, tmp_path, mode):
    exe, manifest, digest, python = install
    Toolchain.install(*install)
    current = Toolchain()
    python.parent.chmod(mode)
    with pytest.raises(ValueError, match="unsafe parent"):
        Toolchain.install(*install)
    with pytest.raises(ValueError, match="unsafe parent"):
        current.run("catalog")
    with pytest.raises(ValueError, match="unsafe parent"):
        Toolchain()

    # A protected leaf must not hide an unsafe ancestor.
    inner = python.parent / "inner"
    inner.mkdir(mode=0o700)
    candidate = fake_python(inner / "python")
    with pytest.raises(ValueError, match="unsafe parent"):
        Toolchain.install(exe, manifest, digest, candidate)


@pytest.mark.parametrize("change", ["executable", "writable", "redirect"])
def test_interpreter_recheck_preserves_digest(install, change):
    python = install[-1]
    Toolchain.install(*install)
    current = Toolchain()
    if change == "redirect":
        other = python.with_name("other")
        python.rename(other)
        python.symlink_to(other)
    else:
        python.chmod(0o600 if change == "executable" else 0o775)
    with pytest.raises(ValueError, match="executable regular file|writable by group|path changed"):
        current.verify()
    with pytest.raises(ValueError, match="executable regular file|writable by group|path changed"):
        current.run("catalog")


def test_install_never_runs_python_before_manifest_checks(install, tmp_path):
    exe, manifest, digest, _ = install
    marker = tmp_path / "ran"
    python = fake_python(tmp_path / "py" / "spy", body=f"touch {marker}")
    with pytest.raises(ValueError, match="manifest digest mismatch"):
        Toolchain.install(exe, manifest, "b" * 64, python)
    exe.write_text("tampered")
    with pytest.raises(ValueError, match="workflow-tool digest mismatch"):
        Toolchain.install(exe, manifest, digest, python)
    assert not marker.exists()


def test_install_resolves_and_pins_local_python(install, tmp_path):
    exe, manifest, digest, python = install
    link = tmp_path / "py" / "python3"
    link.symlink_to(python)
    result = Toolchain.install(exe, manifest, digest, link)
    receipt = loads((toolchain._HOME / "installed.json").read_bytes())
    assert receipt["python"] == result["python"]["path"] == str(python)
    assert receipt["manifest"] == loads(manifest.read_bytes())
    assert receipt["manifest_sha256"] == digest
    # The pinned interpreter changing after install fails closed before use.
    python.write_text(python.read_text() + "# changed\n")
    with pytest.raises(ValueError, match="compiler Python digest mismatch"):
        Toolchain()


@pytest.mark.parametrize(
    "tamper, error",
    [
        (lambda r: dict(r, manifest_sha256="c" * 64), "receipt was modified"),
        (lambda r: dict(r, manifest=dict(r["manifest"], sha256="d" * 64)), "receipt was modified"),
        (lambda r: dict(r, python="py/python3.13"), "receipt was modified"),
        (lambda r: dict(r, python_sha256="e" * 64), "compiler Python digest mismatch"),
        (lambda r: dict(r, python_version="3.13.8"), "version changed"),
        (lambda r: {k: v for k, v in r.items() if k != "python_version"}, "outdated workflow-tool receipt"),
        (
            # The earlier single-file receipt is not accepted.
            lambda r: dict(r["manifest"], python=r["python"], python_sha256=r["python_sha256"]),
            "outdated workflow-tool receipt",
        ),
    ],
)
def test_tampered_receipt_refused(install, tamper, error):
    Toolchain.install(*install)
    path = toolchain._HOME / "installed.json"
    path.write_bytes(canonical(tamper(loads(path.read_bytes()))))
    with pytest.raises(ValueError, match=error):
        Toolchain().verify()


def test_receipt_permissions_checked(install):
    Toolchain.install(*install)
    (toolchain._HOME / "installed.json").chmod(0o644)
    with pytest.raises(ValueError, match="receipt permissions"):
        Toolchain()


def test_cli_install_requires_local_python(install, tmp_path):
    exe, manifest, digest, python = install
    base = ["--output", "json", "workflow", "tool", "install", "--binary", str(exe),
            "--manifest", str(manifest), "--sha256", digest]
    missing = CliRunner().invoke(cli, base)
    assert missing.exit_code == 4 and "--python together" in missing.output
    relative = CliRunner().invoke(cli, base + ["--python", "python3.13"])
    assert relative.exit_code == 4
    assert "absolute path" in relative.output
    assert not (toolchain._HOME / "installed.json").exists()
    result = CliRunner().invoke(cli, base + ["--python", str(python)])
    assert result.exit_code == 0, result.output
    installed = json.loads(result.output)
    assert installed["manifest_sha256"] == digest
    assert installed["python"]["path"] == str(python)
    verified = CliRunner().invoke(cli, ["--output", "json", "workflow", "tool", "verify"])
    assert verified.exit_code == 0 and json.loads(verified.output) == installed


def native_install(tmp_path, monkeypatch, home=None):
    """Install the externally built native tool with an explicit local CPython 3.13."""
    monkeypatch.setattr(toolchain, "_HOME", home or tmp_path / "trusted")
    return Toolchain.install(
        Path(os.environ["LC_TEST_WORKFLOW_TOOL"]),
        Path(os.environ["LC_TEST_WORKFLOW_MANIFEST"]),
        os.environ["LC_TEST_WORKFLOW_SHA256"],
        Path(os.environ["LC_TEST_WORKFLOW_PYTHON"]),
    )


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


def _starter(project, name="nightly-export", **changes):
    """A starter as the service lists it: the files of a project, with the service's own lock"""
    _, files = collect(project.root, locked=True)
    files = {**files, "flow.py": files["flow.py"] + b"# " + name.encode() + b"\n", "workflow.lock": b"{}", **changes}
    return {
        "name": name,
        "title": "Nightly export",
        "purpose": "Export records",
        "files": {k: base64.b64encode(v).decode() for k, v in files.items() if v is not None},
    }


def test_templates_of_the_service(project, tmp_path):
    starter = _starter(project)
    # Those that this package has itself are not listed twice.
    starters = [_starter(project, "decision"), starter, _starter(project, "activity")]
    listed = project.templates(starters)
    assert [(t["id"], t["source"]) for t in listed] == [
        ("decision@1", "built-in"), ("activity@1", "built-in"), ("nightly-export", "service")]
    assert listed[2]["title"] == "Nightly export" and "category" not in listed[2]
    assert project.templates() == listed[:2]

    new = WorkflowProject(tmp_path / "new")
    with pytest.raises(ValueError, match="template digest mismatch"):
        new.init(template="nightly-export", template_sha256="a" * 64, starters=starters)
    with pytest.raises(ValueError, match="unknown template"):
        new.init(template="nightly-export")
    assert not new.root.exists()
    new.init(template="nightly-export", template_sha256=listed[2]["project_sha256"], starters=starters)
    assert (new.root / "flow.py").read_bytes() == binary(starter["files"]["flow.py"])
    # Locked here, with the pins of the installed toolchain.
    assert not (new.root / "workflow.lock").exists()
    assert new.lock()["runtime"] == LOCK["runtime"]
    # A built-in name is always the built-in template, with or without its version.
    WorkflowProject(tmp_path / "own").init(template="decision", starters=starters)
    assert (tmp_path / "own/flow.py").read_bytes() == (project.root / "flow.py").read_bytes()


def test_unusable_template_of_the_service_writes_nothing(project, tmp_path):
    toml = (project.root / "workflow.toml").read_bytes()
    other = toml.replace(canonical(LOCK["runtime"]["id"]), b'"another-runtime"')
    assert other != toml
    for changes, why in [({"workflow.toml": other}, "upgrade limacharlie"), ({"../x": b""}, "path"), ({"tests/workflow.json": b"{}"}, "format is required")]:
        new = WorkflowProject(tmp_path / "new")
        with pytest.raises(ValueError, match=why):
            new.init(template="nightly-export", starters=[_starter(project, **changes)])
        assert not new.root.exists()


def _cli(*args):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", "json", "workflow", *args])


@pytest.fixture
def service(monkeypatch):
    """The account of the CLI, and what the service answers. Each call is counted"""

    class Service:
        starters, calls = [], 0

        def get_authoring_catalog(self):
            self.calls += 1
            if isinstance(self.starters, Exception):
                raise self.starters
            return {"starters": self.starters}

        def account(self, oid="o", api_key="k", oauth=None):
            creds = {"oid": oid, "uid": None, "api_key": api_key, "oauth": oauth}
            monkeypatch.setattr(workflow, "resolve_credentials", lambda **kw: creds)

    service = Service()
    service.account()
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: service)
    return service


def test_cli_lists_the_templates_of_the_service(project, service):
    service.starters = [_starter(project)]
    ids = lambda result: [t["id"] for t in json.loads(result.stdout)]  # noqa: E731
    assert ids(_cli("template", "list")) == ["decision@1", "activity@1", "nightly-export"]
    service.account(api_key=None, oauth={"token": "t"})
    assert len(ids(_cli("template", "list"))) == 3
    assert service.calls == 2

    assert ids(_cli("template", "list", "--offline")) == ["decision@1", "activity@1"]
    for account in ({"oid": None}, {"api_key": None}):
        service.account(**account)
        result = _cli("template", "list")
        assert ids(result) == ["decision@1", "activity@1"] and "log in" in result.stderr
    assert service.calls == 2


def test_cli_does_not_hide_that_the_service_refused(project, service):
    service.starters = WorkflowsError("denied", 403)
    result = _cli("template", "list")
    assert result.exit_code == 2 and "--offline" in result.stderr


def test_cli_init_asks_the_service_only_for_its_templates(project, service, tmp_path):
    service.account(oid=None)
    assert _cli("init", str(tmp_path / "a"), "--template", "activity").exit_code == 0
    result = _cli("init", str(tmp_path / "b"), "--template", "nightly-export")
    assert result.exit_code != 0 and "not a built-in template (decision@1, activity@1)" in result.stderr
    assert service.calls == 0 and not (tmp_path / "b").exists()
    service.account()
    service.starters = [_starter(project)]
    assert _cli("init", str(tmp_path / "b"), "--template", "nightly-export").exit_code == 0
    assert (tmp_path / "b/workflow_types.pyi").exists() and service.calls == 1


def test_cli_child_needs_the_project_of_the_parent(project, tmp_path, monkeypatch):
    package = tmp_path / "package.json"
    package.write_bytes(canonical(BUNDLE))
    result = _cli("test", "--package", str(package), "--child", str(project.root))
    assert result.exit_code != 0 and "use --project" in result.stderr
    ran = []
    monkeypatch.setattr(workflow, "_run_pytest", lambda *args: ran.append(args) or {"ok": True})
    _cli("test", "--project", str(project.root), "--child", "x", "--child", "y")
    assert ran[0][0] == project.root and ran[0][5] == (Path("x"), Path("y"))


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
    (root / "deployment").mkdir(exist_ok=True)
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


def test_lock_names_a_missing_fixture_config_of_a_child(project):
    root, name = project.root, "workflow.test-children.json"
    manifest = (root / "workflow.toml").read_text()
    include = next(line for line in manifest.splitlines() if line.startswith("include = ["))
    listed = manifest.replace(include, include.replace("[", f'["{name}", ', 1), 1)
    pin = f'\n[children]\n"host-owner" = "{"a" * 64}"\n'
    before = (root / "workflow.lock").read_bytes()
    refused = f'{name} must have one config object.* write {{"host-owner":{{}}}} .* list the file in include'

    (root / "workflow.toml").write_text(manifest + pin)
    with pytest.raises(ValueError, match=refused):
        project.lock()
    (root / name).write_text('{"host-owner": {}}')
    with pytest.raises(ValueError, match=refused):
        project.lock()
    (root / "workflow.toml").write_text(listed + pin)
    for wrong in ("{}", '{"host-owner": 1}', '{"host-owner": {}, "other": {}}', "[]"):
        (root / name).write_text(wrong)
        with pytest.raises(ValueError, match=refused):
            project.lock()
    (root / name).write_text("{")
    with pytest.raises(ValueError, match=f"{name} is not JSON: "):
        project.lock()
    assert (root / "workflow.lock").read_bytes() == before
    (root / name).write_text('{"host-owner": {}}')
    assert project.lock()["children"] == {"host-owner": "a" * 64}


def test_lock_pins_what_a_question_uses(project):
    # A question is no connection. The platform asks, so the lock pins its own adapter.
    doc, files = collect(project.root, locked=True)
    pins = {**LOCK, "adapters": {"lc": {"version": "1", "blob": LOCK["pylock"]}}}
    assert loads(lock_bytes(doc, files, pins))["adapters"] == {}
    asks = {"verdict": {"agent": "analyst"}}
    assert loads(lock_bytes({**doc, "asks": asks}, files, pins))["adapters"] == pins["adapters"]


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
    # A parent and its children can share a directory: wheels of others are left alone.
    (project.wheels / "other-2.0-py3-none-any.whl").write_bytes(b"other")
    project.lock()
    assert project.vendor(tmp_path / "copies") == [name]
    from limacharlie.workflow import package_sha256
    from limacharlie.sdk._workflow_packages import _upload_data

    files, data, _, digest = _upload_data(project.root, project.wheels)
    assert digest == package_sha256(project.root, wheels_dir=project.wheels)
    assert [data[f["sha256"]] for f in files if f["kind"] == "wheel"] == [b"example"]
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="not the one that pylock.toml pins"):
        package_sha256(project.root, wheels_dir=project.wheels)
    with pytest.raises(ValueError, match="not the one that pylock.toml pins"):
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


DECISION = loads(binary(BUNDLE["blobs"][BUNDLE["manifest"]["suite"]["sha256"]]))["suites"][0]["cases"][0]
# What the service exports: keys may be null, and later versions add more.
EXPORT = {
    "evidence": {"version": 1, "artifact_sha256": ARTIFACT, "case": DECISION, "trace_sha256": "0" * 64},
    "activity_logs": None,
    "activity_outputs": None,
    "omitted": [],
    "added_later": {"x": 1},
    "incomplete": False,
}
STEP = {"step_id": "score", "path": [{"scope": "each", "key": "a" * 64}], "attempt": 2}


def test_replay_reads_the_services_export(project, monkeypatch):
    answer = {"version": 1, "ok": True, "diagnostics": [], "comparison": {"state": "matched"}}
    sent = []
    monkeypatch.setattr(project.tool, "run", lambda command, **fields: sent.append(fields) or dict(answer))
    assert project.replay(BUNDLE, EXPORT) == answer
    logs = {"b" * 64: {"Frames": [{"Level": "info", "Message": "m", "Fields": {}}], "Truncated": False}}
    with_activity = {
        **EXPORT, "activity_logs": logs, "activity_outputs": [{"at": STEP, "value": {"score": 1}}],
    }
    assert project.replay(BUNDLE, with_activity) == answer
    # The recorded output is no input of the replay, which runs the code again.
    assert sent == [{"package": BUNDLE, "evidence": EXPORT["evidence"]}] * 2
    # The local tool has no runtime for activities: say so, and name the steps.
    answer.update(ok=False, diagnostics=[{"code": "isolated_runtime_unavailable", "severity": "error", "message": "m"}])
    got = project.replay(BUNDLE, with_activity)
    assert not got["ok"] and got["recorded_activities"] == ["each/score attempt 2"]
    assert [d["code"] for d in got["diagnostics"]] == ["isolated_runtime_unavailable", "activity_replay_unavailable"]
    assert "run replay" in got["diagnostics"][1]["hint"]


@pytest.mark.parametrize("change, why", [
    ({"incomplete": True}, "^incomplete evidence export$"),
    ({"incomplete": None}, "^incomplete evidence export$"),
    ({"incomplete": True, "omitted": [
        {"at": STEP, "kind": "read", "reason": "too_large", "bytes": 70000}, {"kind": "input", "reason": "unavailable"}]},
     r"no value for each/score attempt 2 read \(too_large, 70000 bytes\), input \(unavailable\)$"),
    ({"omitted": [{"kind": "output", "reason": "too_many"}] * 25}, r"output \(too_many\), and 5 more$"),
    ({"omitted": [{"kind": "not\na kind", "reason": "x"}]}, "invalid evidence export: omitted"),
    ({"omitted": {"a": 1}}, "invalid evidence export: omitted"),
    ({"activity_outputs": {"a": 1}}, "invalid evidence export: activity_outputs"),
])
def test_replay_refuses_an_incomplete_export(project, monkeypatch, change, why):
    monkeypatch.setattr(project.tool, "run", lambda *a, **k: pytest.fail("replayed"))
    with pytest.raises(ValueError, match=why):
        project.replay(BUNDLE, {**EXPORT, **change})


@pytest.mark.skipif(
    "LC_TEST_WORKFLOW_TOOL" not in os.environ, reason="requires externally pinned native workflow-tool"
)
def test_native_workflow_tool(tmp_path, monkeypatch):
    native_install(tmp_path, monkeypatch)
    p = WorkflowProject(tmp_path / "local")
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


def test_invalid_bundle_writes_private_junit_error(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "config" / "tool")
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
    with pytest.raises(ValueError, match="unsafe workflow-tool") as e:
        Toolchain.install(*install)
    assert str(e.value).endswith(f"chmod go-w {path}")
    assert target.stat().st_mode == before
    assert not list(target.iterdir())


def test_rejected_catalog_keeps_active_install(install):
    previous = Toolchain.install(*install)
    exe, manifest, _, python = install
    # A protocol-valid success with no catalog fails the final catalog check.
    exe.write_text('#!/bin/sh\necho \'{"version":1,"ok":true,"diagnostics":[]}\'\n')
    digest = sha256(exe.read_bytes())
    manifest.write_bytes(canonical(dict(loads(manifest.read_bytes()), sha256=digest)))
    with pytest.raises(ValueError, match="wrong workflow-tool catalog"):
        Toolchain.install(exe, manifest, sha256(manifest.read_bytes()), python)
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
    native_install(tmp_path, monkeypatch)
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
    native_install(tmp_path, monkeypatch)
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
    native_install(tmp_path, monkeypatch)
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
