"""workflow deps: which packages the sandbox gets, whatever the computer is. pip is the real one, and its index is here."""

import base64
import json
import sys
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import _workflow_deps
from limacharlie.workflow import WorkflowProject, dependencies, package_sha256
from limacharlie.workflow.dependencies import Index, Requirements, Wheel, _with_dependencies, check_files
from limacharlie.workflow.contract import sha256
from limacharlie.workflow.files import collect, toml, wheels
from tests.unit.test_workflow_project import install, project  # noqa: F401

LINUX = "cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64"
LOGIN = "robot:s3cret-word"


def wheel(folder, name, version="1.0", needs=(), extras=(), tag="py3-none-any", files=None):
    stem = f"{name.replace('-', '_')}-{version}"
    meta = "".join(
        ["Metadata-Version: 2.1\n", f"Name: {name}\nVersion: {version}\n"]
        + [f"Provides-Extra: {extra}\n" for extra in extras] + [f"Requires-Dist: {need}\n" for need in needs]
    )
    path = folder / f"{stem}-{tag}.whl"
    with zipfile.ZipFile(path, "w") as archive:
        for file, body in (files or {f"{name.replace('-', '_')}/__init__.py": "x = 1\n"}).items():
            archive.writestr(file, body)
        archive.writestr(f"{stem}.dist-info/METADATA", meta)
        archive.writestr(f"{stem}.dist-info/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
        archive.writestr(f"{stem}.dist-info/RECORD", "")
    return path


@pytest.fixture
def index(tmp_path):
    folder = tmp_path / "index"
    folder.mkdir()
    for version in ("1.0", "2.0"):
        wheel(folder, "base", version)
        wheel(folder, "app", version, extras=["more"], needs=[
            "base>=1", 'only-linux>=1; sys_platform == "linux"', 'only-windows; os_name == "nt"',
            'only-mac; platform_system == "Darwin"', 'only-arm; platform_machine == "arm64"',
            'only-old; python_full_version < "3.13"', 'extra-part; extra == "more"', "native",
        ])
    for name in ("only-linux", "only-windows", "only-mac", "only-arm", "only-old", "extra-part", "speed"):
        wheel(folder, name)
    for tag in (LINUX, "cp313-cp313-win_amd64", "cp313-cp313-macosx_11_0_arm64", "cp312-cp312-manylinux_2_17_x86_64"):
        wheel(folder, "native", tag=tag)
    # As msal does with PyJWT[crypto].
    wheel(folder, "auth", needs=["token[fast,gone]"])
    wheel(folder, "token", extras=["fast"], needs=['speed; extra == "fast"'])
    wheel(folder, "for-windows", tag="cp313-cp313-win_amd64")
    for name in ("from-source", "shared.name"):
        with tarfile.open(folder / f"{name}-1.0.tar.gz", "w:gz"):
            pass
    wheel(folder, "wants-source", needs=["from-source>=1"])
    return folder


@pytest.fixture(autouse=True)
def own_pip(monkeypatch, tmp_path):
    """Nothing of how pip is set up on this computer counts, and nothing leaves it"""
    monkeypatch.setenv("PIP_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("PIP_NO_CACHE_DIR", "1")
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:9/none")
    monkeypatch.setenv("PIP_RETRIES", "0")


def run(command, p, *args, index=None):
    where = ["--no-index", "--find-links", index] if index else []
    return CliRunner().invoke(cli, ["--output", "json", "workflow", "deps", command, "--project", *map(str, [p.root, *args, *where])])


def answer(result):
    assert result.exit_code == 0, result.output
    return json.JSONDecoder().raw_decode(result.output, result.output.index("{"))[0]


def refusal(result):
    assert result.exit_code == 4, result.output
    return result.output


def files(p):
    """What the project has of its packages"""
    return {name: (p.root / name).read_bytes() for name in ("pyproject.toml", "pylock.toml", "workflow.lock")}


def dependency_names(p):
    return toml((p.root / "pyproject.toml").read_bytes())["project"]["dependencies"]


def computer(monkeypatch, tmp_path, **values):
    """Let pip think that it runs on another computer"""
    folder = tmp_path / "site"
    folder.mkdir()
    (folder / "sitecustomize.py").write_text(
        "from pip._vendor.packaging import markers\n"
        "real = markers.default_environment\n"
        f"markers.default_environment = lambda: {{**real(), **{values!r}}}\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(folder))


WINDOWS = {"os_name": "nt", "sys_platform": "win32", "platform_system": "Windows", "platform_machine": "AMD64"}
MAC = {"sys_platform": "darwin", "platform_system": "Darwin", "platform_machine": "arm64"}


@pytest.mark.parametrize("sandbox", [True, False], ids=["", "pip-without-the-values-of-the-sandbox"])
@pytest.mark.parametrize("here", [WINDOWS, MAC, {"python_full_version": "3.12.1"}], ids=["windows", "mac", "python3.12"])
def test_the_packages_are_those_of_the_sandbox_on_every_computer(project, index, monkeypatch, tmp_path, here, sandbox):
    computer(monkeypatch, tmp_path, **here)
    if not sandbox:
        monkeypatch.setattr(dependencies, "_PIP", dependencies._PIP.replace("markers.default_environment =", "markers.unused ="))
    result = answer(run("add", project, "app>=1", index=index))
    assert result["dependencies"] == ["app==2.0"] == dependency_names(project)
    assert {p["name"]: p["needs"] for p in result["packages"]} == {
        "app": ["base", "native", "only-linux"], "base": [], "native": [], "only-linux": [],
    }
    assert bool(result["not_needed"]) == (not sandbox)
    assert f'native-1.0-{LINUX}.whl' in (project.root / "pylock.toml").read_text()
    assert project.lock()["pylock"]["size"] == len(files(project)["pylock.toml"])


def test_extras_become_packages_that_the_service_can_check(project, index):
    result = answer(run("add", project, "app[more]", "auth", index=index))
    # pyproject.toml takes no extra, so extra-part is there itself. What auth asks of token is in its own wheel.
    assert result["dependencies"] == ["app==2.0", "auth==1.0", "extra-part==1.0"]
    needs = {p["name"]: p["needs"] for p in result["packages"]}
    assert needs["auth"] == ["token"] and needs["token"] == ["speed"] and "extra-part" not in needs["app"]
    assert "app 2.0 has no extra moer. It has: more" in refusal(run("add", project, "app[moer]", index=index))


def test_a_requirements_file(project, index, tmp_path):
    (tmp_path / "more.txt").write_text("base < 2\n")
    (tmp_path / "pins.txt").write_text("native==1.0\n")
    main = tmp_path / "requirements.txt"
    text = (
        f"# ours\n--no-index\n--find-links {index}\napp[more] >=1,\\\n  <2 ; python_version >= '3.9'  # why\n"
        "for-windows==1.0 ; sys_platform == 'win32'\n-r more.txt\n-c pins.txt\n"
    )
    for raw in (text.encode(), text.replace("\n", "\r\n").encode("utf-16")):
        main.write_bytes(raw)
        assert [str(need) for need in Requirements([main]).needs] == ["app[more]<2,>=1", "base<2"]
        assert answer(run("add", project, "-r", main))["dependencies"] == ["app==1.0", "base==1.0", "extra-part==1.0"]
    main.write_text("-e git+https://robot:s3cret-word@example.com/x\n")
    said = refusal(run("add", project, "-r", main))
    assert "takes only wheels" in said and "s3cret" not in said and "robot" not in said
    main.write_text("-r requirements.txt\n")
    assert "includes itself" in refusal(run("add", project, "-r", main))


def test_a_requirements_file_with_hashes(project, index, tmp_path):
    # As pip-compile --generate-hashes writes it: a hash of every file of a version.
    answer(run("add", project, "auth", index=index))
    main = tmp_path / "requirements.txt"
    right = sha256((index / "base-1.0-py3-none-any.whl").read_bytes())
    text = f"--require-hashes\nbase==1.0 \\\n    --hash=sha256:{'0' * 64} \\\n    --hash=sha256:{right}\n    # via app\n"
    main.write_text(text)
    assert answer(run("add", project, "app", "-r", main, index=index))["dependencies"] == ["app==2.0", "auth==1.0", "base==1.0"]
    # app needs more than the file has, as when it was made on another computer.
    app = sha256((index / "app-1.0-py3-none-any.whl").read_bytes())
    main.write_text(f"{text}app==1.0 --hash=sha256:{app}\n")
    said = run("add", project, "-r", main, index=index)
    assert answer(said)["without_hash"] == [] and "no hash" not in said.output
    answer(run("remove", project, "app", index=index))
    said = run("add", project, "-r", main, index=index)
    assert answer(said)["without_hash"] == ["native", "only-linux"]
    assert "has no hash of native, only-linux, so nothing compared them" in said.output
    before = files(project)
    main.write_text(text.replace(right, "1" * 64))
    assert "the requirements file has none of the hashes of base-1.0-py3-none-any.whl" in refusal(run("add", project, "-r", main, index=index))
    # A constraint with a hash counts too, and a relative folder is that of the file.
    main.write_text("--find-links index\nbase\n-c pins.txt\n")
    (tmp_path / "pins.txt").write_text(f"base==1.0 --hash=sha256:{'1' * 64}\n")
    assert "none of the hashes of base-1.0" in refusal(run("add", project, "-r", main, "--no-index"))
    assert files(project) == before


def test_a_package_keeps_its_version_until_somebody_names_it(project, index):
    answer(run("add", project, "app==1", "base==1", index=index))
    result = answer(run("add", project, "auth", index=index))
    assert result["added"] == ["auth", "speed", "token"] and result["changed"] == []
    result = answer(run("remove", project, "base", "auth", index=index))
    assert result["removed"] == ["auth", "speed", "token"] and result["dependencies"] == ["app==1.0"]
    # base is still there for app, and nobody named it.
    result = answer(run("add", project, "app", index=index))
    assert result["changed"] == [{"name": "app", "from": "1.0", "to": "2.0"}]
    result = answer(run("add", project, "--upgrade", index=index))
    assert result["changed"] == [{"name": "base", "from": "1.0", "to": "2.0"}]
    assert "pyproject.toml does not have base" in refusal(run("remove", project, "base", index=index))
    result = answer(run("remove", project, "app", index=index))
    assert result["packages"] == [] and dependency_names(project) == []
    assert package_sha256(project.root)


def test_what_a_note_on_stderr_says(project, index, monkeypatch, tmp_path):
    wheel(index, "requests")
    wheel(index, "graph", needs=["graph-core"])
    wheel(index, "graph-core", needs=["graph", "requests"])
    (tmp_path / "requirements.txt").write_text("graph\nauth\n")
    said = run("add", project, "-r", tmp_path / "requirements.txt", index=index)
    assert answer(said) and "An activity has no network: graph can be imported there, and cannot connect" in said.output
    assert "python -m pip install auth==1.0 graph==1.0" in said.output and "is on generation" not in said.output
    # Once is enough.
    assert "no network" not in run("add", project, "app", index=index).output
    epoch = project.generation().epoch
    monkeypatch.setattr(_workflow_deps, "newest", lambda: SimpleNamespace(epoch=epoch + 1))
    said = run("add", project, "base", index=index)
    assert f"is on generation {epoch} of the toolchain" in said.output and f"generation {epoch + 1}." in said.output


def test_a_pre_release_that_somebody_named(project, index):
    wheel(index, "base", "3.0b1")
    assert "base==2.0" in answer(run("add", project, "app", "base", index=index))["dependencies"]
    result = answer(run("add", project, "base==3.0b1", index=index))
    assert result["dependencies"] == ["app==2.0", "base==3.0b1"] and project.lock()


def test_the_versions_that_somebody_wrote_by_hand(project, index):
    toml_file = project.root / "pyproject.toml"
    toml_file.write_text(toml_file.read_text().replace("dependencies = []", 'dependencies = ["base<2"]'))
    assert answer(run("add", project, index=index))["dependencies"] == ["base==1.0"]
    # A range in the file cannot be published, so the lock says it already.
    for written in ("base<2", "base ==1.0", "base==1", "base==1.*"):
        toml_file.write_text(toml_file.read_text().replace("base==1.0", written))
        with pytest.raises(ValueError, match="only an exact version there: write 'base==1.0'. limacharlie workflow deps add"):
            project.lock()
        toml_file.write_text(toml_file.read_text().replace(written, "base==1.0"))
    project.lock()


@pytest.mark.parametrize("wanted,why", [
    ("from-source", "from-source has only source code and no wheel"),
    ("Shared_Name", "shared-name has only source code and no wheel"),
    ("wants-source", "from-source, which wants-source needs, has only source code and no wheel"),
    ("for-windows", "for-windows has no wheel for CPython 3.13 on Linux x86_64, only for other systems"),
    ("nowhere", "the index has no package nowhere"),
    ("base>2", "no version of base fits base>2. The index has these for CPython 3.13 on Linux x86_64: 1.0, 2.0"),
    ("a b", "which is not a name with or without versions"),
    ("base@https://robot:s3cret-word@example.com/base.whl", "an address for base"),
])
def test_what_cannot_run_is_named_and_nothing_changes(project, index, wanted, why):
    before = files(project)
    result = run("add", project, wanted, index=index)
    assert result.exit_code != 0 and why in result.output and "s3cret" not in result.output
    assert files(project) == before and not (project.root / "wheels").exists()


def test_two_packages_that_do_not_fit_together(project, index):
    wheel(index, "wants-old", needs=["base<2"])
    before = files(project)
    said = refusal(run("add", project, "wants-old", "base>=2", index=index))
    assert "conflicting dependencies" in said and "wants-old 1.0 depends on base<2" in said and "Traceback" not in said
    assert files(project) == before


@pytest.mark.parametrize("extra,why", [
    ({"start.pth": "import os"}, "has start.pth, a kind of file that the service refuses"),
    ({"odd-1.0.data/data/lib/x": "\x7fELF"}, "has odd-1.0.data/data/lib/x, a kind of file"),
    ({"odd-1.0.data/other/x": ""}, "has odd-1.0.data/other/x, a kind of file"),
    ({"odd-1.0.data/data/lib/site-packages/x.py": ""}, "has odd-1.0.data/data/lib/site-packages/x.py, a kind of file"),
    ({"odd-1.0.data/scripts/x.so": ""}, "has odd-1.0.data/scripts/x.so, a kind of file"),
    ({"odd/A.py": "", "odd/a/__init__.py": ""}, "odd has two files for one module, which the service refuses: odd/A.py and odd/a/__init__.py"),
    ({"odd/A.txt": "", "odd/a.txt": ""}, "odd has odd/a.txt twice"),
    ({"odd/.libs/x.so.1": ""}, "has odd/.libs/x.so.1, a kind of file"),
    ({"odd/" + "x" * 260: ""}, "a path over 256 bytes"),
    ({"odd/__pycache__/gone.cpython-313.pyc": ""}, "without its source"),
    ({"odd/big.py": "#" * 500_000}, "more than 100 times its size"),
    ({"flow.py": ""}, "the project and odd both have the module or file flow"),
    ({"base.py": ""}, "odd and base both have the module or file base"),
])
def test_a_wheel_with_something_that_the_service_refuses(project, index, extra, why):
    def odd(extra):
        path = wheel(index, "odd", needs=["base"], files={"odd/__init__.py": "", **extra})
        if "big" in str(extra):
            with zipfile.ZipFile(path) as old:
                members = [(name, old.read(name)) for name in old.namelist()]
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as new:
                for name, body in members:
                    new.writestr(name, body)

    before = files(project)
    odd(extra)
    assert why in refusal(run("add", project, "odd", index=index))
    assert files(project) == before
    # What it leaves out is no reason.
    odd({"odd-1.0.data/scripts/odd": "\x7fELF", "odd-1.0.data/data/share/man/odd.1": "", "odd-1.0.data/headers/odd.h": "",
         "odd/.hidden": "", "odd/a.cpython-313-x86_64-linux-gnu.so": "", "odd/a.py": "", "odd/__pycache__/a.cpython-313.pyc": "", "odd/a.pyc": ""})
    answer(run("add", project, "odd", index=index))


# The cases of the next tests are those of the service's own tests.
COMPILED, SOURCE = "a/b.cpython-313-x86_64-linux-gnu.so", "a/b.py"


def together(folder, own, *packages):
    """What is said of the project and these wheels in one folder"""
    made = [Wheel(wheel(folder, f"w{n}", files=dict.fromkeys(names, "x = 1\n"))) for n, names in enumerate(packages)]
    try:
        check_files(made, own)
    except ValueError as exc:
        return str(exc)
    return None


def test_a_compiled_module_next_to_its_source(tmp_path):
    for names in (
        (COMPILED, SOURCE), (SOURCE, COMPILED), ("a/__init__.py", "a/__init__.cpython-313-x86_64-linux-gnu.so"),
        ("a/b.abi3.so", SOURCE), ("a/__init__.py", "a.py"), ("a.py", "a/__init__.py"), ("a/b/__init__.py", SOURCE),
    ):
        assert together(tmp_path, [], names) is None, names
    for names in (
        ("a/b.abi3.so", COMPILED), ("a/__init__.py", "a.cpython-313-x86_64-linux-gnu.so"), ("A/__init__.py", "a.py"),
        ("A/b.py", COMPILED), (COMPILED, SOURCE, "a/b.abi3.so"), (COMPILED, "a/b/__init__.py"),
        (COMPILED, SOURCE, "a/b/__init__.py"), ("a/b/__init__.abi3.so", SOURCE),
        ("a/b/__init__.abi3.so", "a/b/__init__.py", SOURCE),
    ):
        assert "w0 has two files for one module" in (together(tmp_path, [], names) or ""), names
    for own, packages in (
        ([SOURCE], [[COMPILED]]), (["a/b/__init__.py"], [[COMPILED]]), ([], [[SOURCE], [COMPILED]]),
        ([], [[SOURCE], ["a/b/__init__.py"]]),
    ):
        assert "both have the module or file a/b, and only one can" in (together(tmp_path, own, *packages) or ""), (own, packages)
    for own in (["b.py", "b.so"], ["b.py", "b/__init__.py"]):
        assert "the project has two files for one module" in (together(tmp_path, own, ["c.py"]) or "")


def test_a_module_that_hides_a_folder(tmp_path):
    for one, other in (
        ("src.py", "src/mod.py"), ("src.py", "Src/mod.py"), ("src.abi3.so", "src/a/b/mod.py"),
        ("a/src.py", "a/src/b/__init__.py"), ("src.py", "src/mod.abi3.so"),
    ):
        assert together(tmp_path, [], [one], [other]).startswith(f"{one} of w0 hides {other} of w1")
        assert together(tmp_path, [], [other], [one]).startswith(f"{one} of w1 hides {other} of w0")
        assert together(tmp_path, [other], [one]).startswith(f"{one} of w0 hides {other} of the project")
        assert together(tmp_path, [one], [other]).startswith(f"{one} of the project hides {other} of w0")
    for own, packages in (
        ([], [["google/cloud/a.py"], ["google/cloud/b.py", "google/auth/__init__.py"], ["google/c.py"]]),
        (["google/d.py"], [["google/cloud/a.py"]]),
        (["src/data.json"], [["src.py"], ["src/more.txt"]]),
        (["src2/mod.py"], [["src.py"], ["a/src/mod.py"]]),
        ([], [["src.py", "src/mod.py"]]),
        (["src.py", "src/mod.py"], [["a.py"]]),
        # As okta has it. Python takes the folder there, so src.py hides nothing.
        ([], [["src.py", "src/__init__.py"], ["src/mod.py"]]),
    ):
        assert together(tmp_path, own, *packages) is None, (own, packages)
    # The folder comes first only with an __init__.py that is in the package.
    assert "hides src/mod.py of w1" in together(tmp_path, [], ["src.py", "src/.hidden/__init__.py"], ["src/mod.py"])
    for own, packages in (
        ([], [["src.py", "src/__init__.py"], ["src.py"]]), ([], [["src/__init__.py"], ["src.py", "src/__init__.py"]]),
        (["src.py"], [["src.py", "src/__init__.py"]]), (["src/__init__.py"], [["src.py", "src/__init__.py"]]),
    ):
        assert "both have the module or file src" in together(tmp_path, own, *packages), (own, packages)


def test_validate_says_it_before_a_build(project, index, monkeypatch):
    monkeypatch.setattr(WorkflowProject, "_compile", lambda self, command, suite=None: {"ok": True, "diagnostics": []})
    answer(run("add", project, "app", index=index))
    assert project.validate()["ok"]
    (project.root / "activities").mkdir()
    (project.root / "activities" / "base.py").write_text("x = 1\n")
    config = project.root / "workflow.toml"
    config.write_text(config.read_text().replace("include = [", 'include = ["activities/*.py", "base.py", '))
    (project.root / "base.py").write_text("x = 1\n")
    project.lock()
    result = project.validate()
    assert not result["ok"] and [d["code"] for d in result["diagnostics"]] == ["invalid_wheel"]
    assert "the project and base both have the module or file base" in result["diagnostics"][0]["message"]


def test_a_private_package_that_somebody_else_published_too(project, index, tmp_path, server):
    own = tmp_path / "dist"
    own.mkdir()
    wheel(own, "base", "1.5", files={"base/__init__.py": "ours = True\n"})
    at, _ = server
    public = ["--index-url", f"http://{LOGIN}@{at}", "--find-links", own]
    said = run("add", project, "base", *public)
    assert answer(said)["dependencies"] == ["base==2.0"] and "Careful: base came from an index" in said.output
    said = run("add", project, "base==1.5", *public)
    assert answer(said)["dependencies"] == ["base==1.5"] and "Careful" not in said.output
    # What the index sent the first time is still in the folder wheels, and does not come back from there.
    said = run("add", project, "base", "--no-index", "--find-links", own)
    assert answer(said)["dependencies"] == ["base==1.5"] and "Careful" not in said.output
    # One that is locked stays, also when no index has it.
    wheel(own, "ours")
    answer(run("add", project, "ours", "--no-index", "--find-links", own))
    assert answer(run("add", project, "app", *public[:2]))["dependencies"] == ["app==2.0", "base==1.5", "ours==1.0"]


def test_a_locked_private_wheel_does_not_change_for_one_of_an_index(project, index, tmp_path, server):
    own = tmp_path / "dist"
    own.mkdir()
    ours = wheel(own, "base", "2.0", files={"base/__init__.py": "ours = True\n"})
    at, _ = server
    login = ["--index-url", f"http://{LOGIN}@{at}"]
    answer(run("add", project, "base", "--no-index", "--find-links", own))
    before = files(project)
    # As after a clone: the index has another base 2.0.
    (project.root / "wheels" / ours.name).unlink()
    for command in ("add", "fetch"):
        said = refusal(run(command, project, *login))
        assert "base 2.0: did not get the wheel base-2.0-py3-none-any.whl with the sha256 that pylock.toml pins" in said
        assert "name its folder with --find-links" in said and files(project) == before
    assert answer(run("fetch", project, *login, "--find-links", own))["fetched"] == [ours.name]
    assert (project.root / "wheels" / ours.name).read_bytes() == ours.read_bytes()
    (project.root / "wheels" / ours.name).unlink()
    assert answer(run("add", project, "auth", *login, "--find-links", own))["other_wheel"] == []
    assert (project.root / "wheels" / ours.name).read_bytes() == ours.read_bytes()
    # Somebody who names it gets that of the index, and hears of it.
    said = run("add", project, "base", *login)
    assert answer(said)["other_wheel"] == ["base"] and "The same version as before, and another wheel: base" in said.output


def test_a_lock_that_nobody_can_read(project, index):
    answer(run("add", project, "base<2", index=index))
    lock = project.root / "pylock.toml"
    good = lock.read_bytes()
    for bad in (b"<<<<<<< HEAD\n" + good, good.replace(b"wheels = ", b"archive = ")):
        lock.write_bytes(bad)
        before = files(project)
        assert "restore the file from Git and run the command again" in refusal(run("add", project, "app", index=index))
        assert files(project) == before
    assert answer(run("add", project, "--upgrade", index=index))["dependencies"] == ["base==2.0"]


def test_a_locked_version_that_does_not_fit_any_more(project, index):
    answer(run("add", project, "app==1", "base==1", index=index))
    answer(run("remove", project, "base", index=index))
    wheel(index, "wants-new", needs=["base>=2"])
    before = files(project)
    said = refusal(run("add", project, "wants-new", index=index))
    assert "base==1.0" in said and "or let all of them change with --upgrade" in said and files(project) == before
    result = answer(run("add", project, "wants-new", "base", index=index))
    assert result["dependencies"] == ["app==1.0", "base==2.0", "wants-new==1.0"]


def test_a_failure_in_the_middle_leaves_the_project_as_it_was(project, index, monkeypatch):
    (project.root / "pyproject.toml").chmod(0o644)
    answer(run("add", project, "base<2", index=index))
    before = files(project)

    def broken(self):
        assert files(project)["pyproject.toml"] != before["pyproject.toml"]
        (project.root / "workflow.lock").write_text("half")
        raise ValueError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowProject, "lock", broken)
        assert "no space" in refusal(run("add", project, "base", index=index))
    assert files(project) == before
    assert (project.root / "pyproject.toml").stat().st_mode & 0o777 == 0o644
    project.lock()


# ---- The wheels ----


def test_the_folder_wheels_needs_no_option(project, index, tmp_path):
    answer(run("add", project, "app", index=index))
    digest = package_sha256(project.root)
    assert len(project.vendor(tmp_path / "copy")) == 4
    # They are no source of the project, also when a pattern would take everything.
    config = project.root / "workflow.toml"
    config.write_text(config.read_text().replace("include = [", 'include = ["**/*.py", '))
    assert not [name for name in collect(project.root, locked=False)[1] if "wheels" in name]
    config.write_text(config.read_text().replace('"**/*.py", ', ""))
    (project.root / "wheels").rename(tmp_path / "wheels")
    with pytest.raises(ValueError, match="limacharlie workflow deps fetch, or name the folder that holds it with --wheels-dir"):
        project.lock()
    assert package_sha256(project.root, wheels_dir=tmp_path / "wheels") == digest
    # Another folder on the command line gets them, and the project then has none.
    own = tmp_path / "own"
    assert answer(run("add", project, "--wheels-dir", own, "auth", index=index))["wheels_dir"] == str(own)
    assert not (project.root / "wheels").exists() and WorkflowProject(project.root, wheels_dir=own).lock()


@pytest.fixture
def server(index):
    """An index with a login, whose files a test can change"""
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            if self.headers.get("Authorization") != "Basic " + base64.b64encode(LOGIN.encode()).decode():
                return self.reply(401, b"", [("WWW-Authenticate", "Basic")])
            name = self.path.strip("/").split("/")[-1]
            if (index / name).is_file():
                return self.reply(200, (index / name).read_bytes())
            found = [f for f in sorted(index.iterdir()) if f.name.lower().replace("_", "-").startswith(name + "-")]
            page = "".join(f'<a href="/files/{f.name}">{f.name}</a>' for f in found)
            return self.reply(200 if found else 404, page.encode(), [("Content-Type", "text/html")])

        def reply(self, status, body, headers=()):
            self.send_response(status)
            for header in [*headers, ("Content-Length", str(len(body)))]:
                self.send_header(*header)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{http.server_port}/simple", asked
    http.shutdown()
    http.server_close()


def test_fetch_takes_only_what_the_lock_pins(project, index, server):
    at, asked = server
    login = ["--index-url", f"http://{LOGIN}@{at}"]
    answer(run("add", project, "app", *login))
    before = files(project)
    first = {path.name: path.read_bytes() for path in (project.root / "wheels").iterdir()}
    assert answer(run("fetch", project, *login))["fetched"] == []
    # A damaged one comes again, and one that is right does not.
    (project.root / "wheels" / "base-2.0-py3-none-any.whl").write_bytes(b"half")
    asked.clear()
    assert answer(run("fetch", project, *login))["fetched"] == ["base-2.0-py3-none-any.whl"]
    assert not [path for path in asked if "app" in path]
    assert {path.name: path.read_bytes() for path in (project.root / "wheels").iterdir()} == first

    (project.root / "wheels" / "base-2.0-py3-none-any.whl").unlink()
    wheel(index, "base", "2.0", files={"base/__init__.py": "stolen = True\n"})
    said = refusal(run("fetch", project, *login))
    assert "base 2.0: did not get the wheel base-2.0-py3-none-any.whl with the sha256 that pylock.toml pins" in said
    assert files(project) == before and "base-2.0-py3-none-any.whl" not in {p.name for p in (project.root / "wheels").iterdir()}
    # deps add takes it only when somebody names it.
    assert "To take the other wheel of base, name it in the command" in refusal(run("add", project, *login))
    assert files(project) == before
    assert answer(run("add", project, "base", *login))["other_wheel"] == ["base"]


def test_a_login_is_nowhere_in_a_file_an_error_or_an_argument(project, server, monkeypatch):
    at, _ = server
    sent = []
    real = dependencies.subprocess.run
    monkeypatch.setattr(dependencies.subprocess, "run", lambda command, **more: sent.append(command) or real(command, **more))
    said = run("add", project, "app", "--index-url", f"http://{LOGIN}@{at}")
    answer(said)
    wrong = [
        refusal(run("add", project, "nowhere", "--index-url", f"http://{LOGIN}@{at}")),
        refusal(run("add", project, "auth", "--index-url", f"http://robot:s3cret-words@{at}")),
        refusal(run("add", project, "auth", "--index-url", "http://127.0.0.1:9/x", "--extra-index-url", f"http://{LOGIN}@127.0.0.1:9/x")),
    ]
    assert "the index has no package nowhere" in wrong[0] and "cannot read the index for auth" in wrong[1]
    path = project.root.parent / "requirements.txt"
    path.write_text(f"--index-url http://{LOGIN}@{at}\nnowhere\n")
    wrong.append(refusal(run("add", project, "-r", path)))
    assert "the index has no package nowhere" in wrong[-1]
    path.write_text(f"--index-url http://{LOGIN}@{at}\napp\n")
    kept = []
    monkeypatch.setattr(Requirements, "write", lambda self, folder, real=Requirements.write: (
        real(self, folder), kept.append((folder / "requirements.txt").read_text()))[0])
    wrong.append(run("add", project, "-r", path).output)
    assert "app==2.0" in wrong[-1] and "LC_PIP_LOGIN_0" in kept[0]
    # A variable that the user has in the file is for pip.
    monkeypatch.setenv("MY_LOGIN", LOGIN)
    path.write_text(f"--index-url http://${{MY_LOGIN}}@{at}\nauth\n")
    assert "auth==1.0" in run("add", project, "-r", path).output
    everything = [said.output, *kept, *wrong, str(sent), *(data.decode() for data in files(project).values())]
    assert sent and not [text for text in everything if "s3cret" in text or "robot" in text]
    assert Index(f"https://us%40er:pass%2Fword@{at}").clean("us@er, pass/word, https://x:y@z") == "****, ****, https://z"


def test_without_pip_uv_runs_it(monkeypatch):
    monkeypatch.setattr(dependencies, "find_spec", lambda name: None)
    monkeypatch.setattr(dependencies.shutil, "which", lambda name: "/bin/uv")
    assert dependencies._pip()[:6] == ["/bin/uv", "run", "--quiet", "--no-project", "--with", "pip"]
    monkeypatch.setattr(dependencies.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match=f"run {sys.executable} -m ensurepip, or install uv"):
        dependencies._pip()


# ---- pyproject.toml ----


@pytest.mark.parametrize("text,expected", [
    ('[project]\nname = "a"\ndependencies = []\n\n[tool.x]\na = 1\n',
     '[project]\nname = "a"\ndependencies = [\n    "b==1",\n]\n\n[tool.x]\na = 1\n'),
    ('[project]\nname = "a"  # it\ndependencies = [  # ours\n  "x[y]>1", # no ]\n  \'z\',\n]\n# end\n',
     '[project]\nname = "a"  # it\ndependencies = [\n    "b==1",\n]\n# end\n'),
    ('[project]\nname = "a"\n', '[project]\ndependencies = [\n    "b==1",\n]\nname = "a"\n'),
    ('[tool.x]\ndependencies = ["keep"]\n[project]', '[tool.x]\ndependencies = ["keep"]\n[project]\ndependencies = [\n    "b==1",\n]\n'),
    ('dependencies = ["x"]\n', 'dependencies = [\n    "b==1",\n]\n'),
    ('[project]\nname = "a"\n[tool.x]\ndependencies = ["keep"]\n',
     '[project]\ndependencies = [\n    "b==1",\n]\nname = "a"\n[tool.x]\ndependencies = ["keep"]\n'),
])
def test_only_the_dependencies_of_the_file_change(text, expected):
    assert _with_dependencies(text.encode(), ["b==1"]).decode() == expected


def test_a_form_of_the_file_that_nobody_expects_is_left_alone():
    with pytest.raises(ValueError, match="write this in pyproject.toml yourself"):
        _with_dependencies(b'project = {name = "a", dependencies = ["x"]}\n', ["b==1"])


def test_the_written_lock_is_the_one_that_the_service_takes(project, index):
    answer(run("add", project, "app", index=index))
    found = files(project)
    assert len(wheels(found["pylock.toml"], found["pyproject.toml"], "linux-amd64", Path(project.root) / "wheels")) == 4
