"""The packages of pylock.toml for ``workflow test``, in a folder of their own.

The tests need the versions of the lock, and limacharlie pins some of the same
packages to other versions. So they come into a folder that only the test
process sees, and the packages of limacharlie stay as they are.

A folder is there whole or not at all: pip fills one beside it, which then gets
its name. The name covers the lock, this Python and this platform. A test holds
its folder while it runs, and a folder that no test used for 30 days goes.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename

from ..file_utils import secure_makedirs
from .contract import canonical, sha256
from .dependencies import KEPT, WHERE, Dependencies, _here, _pip, _without_login, locked_here

try:
    import fcntl
except ImportError:
    # Windows, which renames no folder that a test has files open in.
    fcntl = None

_HOME = Path.home() / ".limacharlie.d" / "workflow-packages"
UNUSED_SECONDS = 30 * 24 * 3600


@contextmanager
def _hold(folder: Path, *, alone: bool = False) -> Iterator[bool]:
    """Keep a folder from being removed, or with ``alone`` find out that no test has it. False when that is not so"""
    if fcntl is None:
        yield folder.is_dir()
        return
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if alone else fcntl.LOCK_SH)
            # Between the two calls another test can have removed it.
            held = os.path.samestat(os.fstat(fd), os.stat(folder))
        except (BlockingIOError, FileNotFoundError):
            held = False
        yield held
    finally:
        os.close(fd)


def _remove_unused(home: Path) -> None:
    """Remove the folders that no test used for a while, also those of an install that was killed"""
    for folder in home.iterdir():
        with suppress(OSError), _hold(folder, alone=True) as free:
            if free and folder.stat().st_mtime < time.time() - UNUSED_SECONDS:
                # The name first: what is half gone is never found under it.
                gone = home / f".old-{uuid.uuid4().hex}"
                os.rename(folder, gone)
                shutil.rmtree(gone, ignore_errors=True)


def _fits(wheel: dict[str, Any]) -> bool:
    return not parse_wheel_filename(wheel["name"])[3].isdisjoint(sys_tags())


def _install(home: Path, pins: list[tuple[Dependencies, dict[str, Any]]], say: Callable[[str], None]) -> Path:
    """Fill a new folder with these wheels, or where one does not fit this computer with the same version from the index"""
    wheels, others = [], []
    new = Path(tempfile.mkdtemp(dir=home, prefix=".new-"))
    try:
        with tempfile.TemporaryDirectory(dir=home, prefix=".new-") as got:
            for dependencies, wheel in pins:
                if _fits(wheel):
                    dependencies._fetch_one(Path(got), wheel)
                    wheels.append(str(Path(got) / wheel["name"]))
                    continue
                name, version, _, _ = parse_wheel_filename(wheel["name"])
                # An index without the wheel of the lock can have a stranger's package of that name.
                try:
                    dependencies.from_index(Path(got), wheel)
                except ValueError as exc:
                    raise ValueError(
                        f"{name} {version}: the wheel in pylock.toml is for {WHERE}, and pip did not get it from the index, so "
                        f"another wheel there could be a stranger's. If {name} is your own, build a wheel of it for this "
                        f"computer and install that: {shlex.join([sys.executable, '-m', 'pip', 'install'])} FILE. pip said: {exc}"
                    ) from None
                others.append(f"{name}=={version}")
            done = subprocess.run(
                [
                    *_pip(for_this_computer=True), "install", "--disable-pip-version-check", "--no-input", "--progress-bar", "off", "--no-user",
                    "--target", str(new), "--no-deps", "--only-binary", ":all:", *([] if others else ["--no-index"]), "--",
                    *wheels, *others,
                ],
                env={**os.environ, "PIP_REQUIRE_VIRTUALENV": "0"}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", check=False,
            )
        if done.returncode:
            said = _without_login(done.stdout)
            errors = re.findall(r"^ERROR: (.+)", said, re.MULTILINE) or said.splitlines()[-10:]
            raise ValueError(
                "cannot get the packages of pylock.toml for the tests:\n" + "\n".join(errors[:10]) + "\nWith --no-install the "
                "tests run with the packages that this Python has. What it lacks then fails where it is imported."
            )
    except BaseException:
        shutil.rmtree(new, ignore_errors=True)
        raise
    count = len(pins)
    say(f"Installed the {f'{count} packages' if count > 1 else 'package'} of pylock.toml for the tests, apart from the packages of "
        "limacharlie.")
    if others:
        say(f"The wheel in pylock.toml is for {WHERE}, so these are other wheels of the same version, and nothing compared their "
            f"hash: {', '.join(others)}.")
    return new


@contextmanager
def packages(roots: Iterable[Path], wheels_dir: Path | None, say: Callable[[str], None]) -> Iterator[Path | None]:
    """The folder with the packages that these projects lock, held as long as the tests run

    Args:
        roots: The folders of a workflow and of the children that run with it.
        wheels_dir: Where their wheels are. ``wheels`` in each project without it.
        say: Takes a line for the user when something was installed.

    Returns:
        None when this Python has all of them in these versions already.
    """
    roots = list(dict.fromkeys(roots))
    if locked_here(roots):
        yield None
        return
    pins: dict[str, tuple[Dependencies, dict[str, Any]]] = {}
    for root in roots:
        if (root / "pylock.toml").is_file():
            dependencies = Dependencies(root, wheels_dir)
            for wheel in dependencies.pinned():
                name, version, _, _ = parse_wheel_filename(wheel["name"])
                # Another wheel of the same version is no better than the one that this Python has.
                if name not in KEPT and (_fits(wheel) or not _here(name, str(version))[1]):
                    pins.setdefault(name, (dependencies, wheel))
    secure_makedirs(str(_HOME))
    key = {
        "wheels": sorted(wheel["hashes"]["sha256"] for _, wheel in pins.values()),
        "python": [sys.implementation.cache_tag, sysconfig.get_config_var("EXT_SUFFIX")],
        "platform": sysconfig.get_platform(),
    }
    folder = _HOME / sha256(canonical(key))
    while True:
        with _hold(folder) as held:
            if held:
                os.utime(folder)
                _remove_unused(_HOME)
                yield folder
                return
        new = _install(_HOME, list(pins.values()), say)
        try:
            os.rename(new, folder)
        except OSError:
            # Another test was faster, and its folder has the same.
            shutil.rmtree(new, ignore_errors=True)
            if not folder.is_dir():
                raise


def use(folder: Path) -> None:
    """Let what is imported from now on come from this folder, and limacharlie and pytest keep what they have

    It comes before the other packages and after the standard library, as if it
    was installed.
    """
    # All that a test needs of limacharlie gets the versions of limacharlie, whatever the lock has.
    for name in ("check", "dependencies", "flowcheck", "graph", "project", "schedule"):
        importlib.import_module(f"limacharlie.workflow.{name}")
    library = {os.path.realpath(sysconfig.get_path(name)) for name in ("stdlib", "platstdlib")}
    library |= {os.path.join(path, "lib-dynload") for path in library}
    after = [n for n, path in enumerate(sys.path) if os.path.realpath(path) in library]
    sys.path.insert(after[-1] + 1 if after else len(sys.path), str(folder))
    importlib.invalidate_caches()
    here = {module.name for module in pkgutil.iter_modules([str(folder)])}
    # A folder without __init__.py, such as google, is part of a package too.
    here |= {path.name for path in folder.iterdir() if path.is_dir() and path.name.isidentifier()}
    for name in list(sys.modules):
        top = name.partition(".")[0]
        if top in here and top not in KEPT and top not in _RUNS_PYTEST and top not in sys.stdlib_module_names:
            del sys.modules[name]
    with suppress(OSError):
        os.utime(folder)


_RUNS_PYTEST = {"_pytest", "py", "xdist", "execnet"}
