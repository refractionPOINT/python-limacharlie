"""The packages that `workflow test` installs apart from those of limacharlie."""

import importlib.metadata
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from packaging.tags import Tag

from limacharlie.workflow import testpackages
from limacharlie.workflow.dependencies import Dependencies
from tests.unit.test_workflow_deps import LINUX, answer, own_pip, run, wheel  # noqa: F401
from tests.unit.test_workflow_project import install, project  # noqa: F401

REPO = Path(__file__).parents[2]
# What limacharlie or pytest imports in a test, and a name in it that both need.
OURS = {
    "pyyaml": "yaml", "packaging": "packaging", "typing-extensions": "typing_extensions", "rfc8785": "rfc8785",
    "pygments": "pygments", "jmespath": "jmespath", "tabulate": "tabulate",
}


@pytest.fixture
def index(tmp_path):
    folder = tmp_path / "index"
    folder.mkdir()
    for version in ("0.1", "999.0"):
        for name, module in OURS.items():
            wheel(folder, name, version, files={f"{module}/__init__.py": f"which = {version!r}\n"})
    wheel(folder, "base", files={"base/__init__.py": "", "base/part.py": "x = 1\n"})
    wheel(folder, "native", tag=LINUX)
    return folder


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "packages"
    monkeypatch.setattr(testpackages, "_HOME", folder)
    return folder


@pytest.fixture
def get(project, home):
    """Install what the project locks, and let the folder go"""
    said = []

    def get(**how):
        with testpackages.packages([project.root], None, said.append, **how) as folder:
            return folder

    get.said = said
    return get


def workflow_test(p, tmp_path, *args):
    """The command in a process of its own, as a user runs it, and where pip reaches no index"""
    env = {**os.environ, "HOME": str(tmp_path / "home"), "PYTHONPATH": str(REPO), "PIP_NO_INDEX": "1"}
    done = subprocess.run(
        [sys.executable, "-m", "limacharlie", "--output", "json", "workflow", "test", "--no-suite", "--project", str(p.root), *args],
        env=env, capture_output=True, text=True, check=False,
    )
    return done, json.loads(done.stdout) if done.stdout else None


@pytest.mark.parametrize("version", ["0.1", "999.0"], ids=["older", "newer"])
def test_the_project_gets_the_lock_and_limacharlie_keeps_its_own(project, index, tmp_path, version):
    answer(run("add", project, *(f"{name}=={version}" for name in OURS), index=index))
    (project.root / "tests").mkdir(exist_ok=True)
    (project.root / "tests/test_versions.py").write_text(f"""
import importlib, importlib.metadata, sys
import pytest

@pytest.mark.parametrize("name, module", {list(OURS.items())!r})
def test_version(name, module):
    assert importlib.import_module(module).which == {version!r}
    assert importlib.metadata.version(name) == {version!r}

def test_limacharlie_works_with_its_own():
    from limacharlie.workflow import check, contract, files, models
    from limacharlie.workflow.testing import Fakes, project
    assert check.yaml.safe_load("a: 1") == {{"a": 1}} and contract.canonical({{"b": 1}}) == b'{{"b":1}}'
    assert files.SpecifierSet(">=3").contains("3.13") and models.NotRequired
    assert project(".").manifest["name"] and Fakes()
""")
    done, result = workflow_test(project, tmp_path, "--", "tests/test_versions.py")
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"Installed the {len(OURS)} packages of pylock.toml for the tests, apart from the packages of limacharlie." in done.stderr
    folder = Path(result["packages_dir"])
    assert folder.parent == tmp_path / "home/.limacharlie.d/workflow-packages" and list(folder.parent.iterdir()) == [folder]
    # The second time there is nothing to install, and pytest by hand can have the folder too.
    done, again = workflow_test(project, tmp_path, "--", "tests/test_versions.py")
    assert again == result and "Installed" not in done.stderr
    by_hand = [sys.executable, "-m", "pytest", "-q", "-p", "limacharlie.workflow.testing.plugin", "tests/test_versions.py"]
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    assert subprocess.run([*by_hand, "--workflow-packages", folder], cwd=project.root, env=env, check=False).returncode == 0
    assert subprocess.run(by_hand, cwd=project.root, env=env, check=False).returncode == 1


def test_a_test_needs_nothing_more_of_limacharlie_once_it_runs(project, index, tmp_path):
    """A module that came later would get the packages of the project"""
    answer(run("add", project, "base", index=index))
    (project.root / "tests").mkdir(exist_ok=True)
    (project.root / "tests/conftest.py").write_text(
        "import sys\nfrom base import part\nBEFORE = {name for name in sys.modules if name.startswith('limacharlie.')}\n"
        "def pytest_sessionfinish():\n"
        "    print('LATER', sorted({name for name in sys.modules if name.startswith('limacharlie.')} - BEFORE))\n"
    )
    (project.root / "tests/test_all.py").write_text(
        "from limacharlie.workflow.testing import Fakes, project\n"
        "def test_it():\n    wf = project('.')\n    wf._check_install()\n    assert wf.manifest and Fakes()\n"
    )
    done, _ = workflow_test(project, tmp_path, "--", "-s", "tests/test_all.py")
    assert done.returncode == 0 and "LATER []" in done.stderr, done.stderr


def test_nothing_is_installed_that_this_python_has(project, index, get, home):
    here = importlib.metadata.version("pyyaml")
    wheel(index, "pyyaml", here)
    answer(run("add", project, f"pyyaml=={here}", index=index))
    assert get() is None and not home.exists() and not get.said


def test_the_name_covers_the_lock_the_python_and_the_platform(project, index, get, monkeypatch):
    answer(run("add", project, "base", index=index))
    names = [get()]
    monkeypatch.setattr(testpackages.sys.implementation, "cache_tag", "cpython-399")
    names.append(get())
    monkeypatch.setattr(testpackages.sysconfig, "get_platform", lambda: "another")
    names.append(get())
    answer(run("add", project, "native", index=index))
    monkeypatch.setattr(testpackages, "sys_tags", lambda: [Tag("py3", "none", "any"), *_tags(LINUX)])
    monkeypatch.setattr(testpackages, "_install", lambda home, pins, say: Path(testpackages.tempfile.mkdtemp(dir=home)))
    names.append(get())
    assert len(set(names)) == 4 and all(name.is_dir() for name in names)


def _tags(text):
    python, abi, platforms = text.split("-")
    return [Tag(python, abi, platform) for platform in platforms.split(".")]


def test_an_install_that_fails_leaves_nothing(project, index, get, home):
    answer(run("add", project, "base", index=index))
    locked = next((project.root / "wheels").iterdir())
    locked.write_bytes(b"cut short")
    with pytest.raises(ValueError, match="did not get the wheel base-1.0-py3-none-any.whl with the sha256"):
        get()
    assert not list(home.iterdir()) and not get.said
    # Not by its name either: a process that was killed can leave half a folder.
    (home / ".new-half").mkdir()
    wheel(project.root / "wheels", "base", files={"base/__init__.py": "", "base/part.py": "x = 1\n"})
    answer(run("add", project, "base", index=index))
    assert (get() / "base/part.py").is_file()


def test_what_pip_says_when_it_fails(project, index, get, home, monkeypatch):
    answer(run("add", project, "native", index=index))
    monkeypatch.setattr(testpackages, "sys_tags", lambda: [Tag("py3", "none", "any")])
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setattr(Dependencies, "from_index", lambda *_: None)
    with pytest.raises(ValueError, match="(?s)No matching distribution found for native==1.0.*With --no-install"):
        get()
    assert not list(home.iterdir())


def test_two_tests_at_the_same_time_share_one_whole_folder(project, index, get, home, monkeypatch):
    answer(run("add", project, "base", index=index))
    both, real, folders = threading.Barrier(2, timeout=60), testpackages._install, []

    def together(*args):
        new = real(*args)
        both.wait()
        return new

    monkeypatch.setattr(testpackages, "_install", together)
    threads = [threading.Thread(target=lambda: folders.append(get())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(folders) == 2 and set(folders) == set(home.iterdir()) and (folders[0] / "base/part.py").is_file()


def test_old_folders_go_on_windows_too(project, index, get, home, monkeypatch):
    monkeypatch.setattr(testpackages, "fcntl", None)
    answer(run("add", project, "base", index=index))
    (home / "unused").mkdir(parents=True)
    os.utime(home / "unused", (0, 0))
    folder = get()
    assert get() == folder and [path.name for path in home.iterdir()] == [folder.name]
    assert len(get.said) == 1


def test_a_folder_goes_when_no_test_used_it_for_long(project, index, get, home):
    answer(run("add", project, "base", index=index))
    home.mkdir()
    long_ago = time.time() - testpackages.UNUSED_SECONDS - 60
    for name in ("unused", "in-use", "recent", ".new-killed"):
        (home / name / "sub").mkdir(parents=True)
        if name != "recent":
            os.utime(home / name, (long_ago, long_ago))
    with testpackages._hold(home / "in-use") as held:
        assert held
        folder = get()
    assert {path.name for path in home.iterdir()} == {"in-use", "recent", folder.name}
    # An old one that a test takes again is not old any more.
    os.utime(folder, (long_ago, long_ago))
    assert get() == folder and folder.stat().st_mtime > long_ago
    assert {path.name for path in home.iterdir()} == {"recent", folder.name}


def test_a_package_of_this_python_does_where_the_wheel_of_the_lock_does_not_fit(project, index, get, monkeypatch):
    answer(run("add", project, "native", "base", index=index))
    monkeypatch.setattr(testpackages, "sys_tags", lambda: [Tag("py3", "none", "any")])
    monkeypatch.setattr(testpackages, "_here", lambda name, version: (version, name == "native"))
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    folder = get()
    assert (folder / "base").is_dir() and not (folder / "native").exists()


def test_another_computer_gets_another_wheel_and_hears_of_it(project, index, get, home, monkeypatch, tmp_path):
    answer(run("add", project, "native", "base", index=index))
    # Any Python can take this one, so that the test needs no Mac.
    other_index = tmp_path / "other"
    other_index.mkdir()
    wheel(other_index, "native", files={"native/__init__.py": "here = True\n"})
    monkeypatch.setattr(testpackages, "sys_tags", lambda: [Tag("py3", "none", "any")])
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(other_index))
    # An index that has not the wheel of the lock can have a stranger's package.
    with pytest.raises(ValueError, match="native 1.0: .* could be a stranger's.*pip install FILE"):
        get()
    assert not get.said and not list(home.iterdir())
    # The index has the wheel of the lock too, which pip would take on Linux.
    monkeypatch.setattr(Dependencies, "from_index", lambda *_: None)
    folder = get()
    assert (folder / "base/part.py").is_file() and "here" in (folder / "native/__init__.py").read_text()
    installed, other = get.said
    assert installed.startswith("Installed the 2 packages")
    assert "nothing compared their hash: native==1.0." in other and "base" not in other


def test_no_install_takes_what_this_python_has(project, index, tmp_path):
    answer(run("add", project, "pyyaml==0.1", index=index))
    done, _ = workflow_test(project, tmp_path, "--no-install")
    assert done.returncode == 4 and "pyyaml" in done.stderr and "(the lock has 0.1)" in done.stderr
    assert not (tmp_path / "home/.limacharlie.d/workflow-packages").exists()
