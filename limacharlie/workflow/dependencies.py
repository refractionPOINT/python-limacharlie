"""Choose, download and lock the Python packages of a project for the sandbox of the service.

pip resolves and downloads, with the settings of this computer. It gets the
values of the sandbox for the markers of a package (``sys_platform == "win32"``),
because it would take those of this computer. Nothing of a package runs here:
only wheels are taken, and of a wheel only its metadata is read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Container, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from copy import copy
from email.parser import BytesParser
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from .contract import LIMITS, sha256
from .files import WHEELS, collect, toml, wheel_specs, wheels
from .toolchain import read_file, write_file

TARGET = "linux-amd64"
# What the sandbox answers to a marker.
PYTHON = "3.13.18"
SANDBOX = {
    "implementation_name": "cpython",
    "implementation_version": PYTHON,
    "os_name": "posix",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "platform_release": "",
    "platform_system": "Linux",
    "platform_version": "",
    "python_full_version": PYTHON,
    "python_version": "3.13",
    "sys_platform": "linux",
}
# The newest glibc that a wheel may ask for.
GLIBC = 41
PLATFORMS = [f"manylinux_2_{n}_x86_64" for n in range(GLIBC, 4, -1)] + [
    f"manylinux{n}_x86_64" for n in ("2014", "2010", "1")
]
WHERE = "CPython 3.13 on Linux x86_64"
# What runs the tests is loaded before the packages of a project, so its version is the one of this Python.
KEPT = frozenset({"limacharlie", "pytest", "pluggy", "iniconfig"})
# What the service takes of all the wheels together, unpacked.
FILES, FILE_BYTES, UNPACKED = 32768, 128 << 20, 384 << 20
# pip has no option for the values of markers. It runs in a process of its own, without the project's files on its path.
_PIP = f"""
import runpy, sys
sys.path[:] = [p for p in sys.path if p]
from pip._vendor.packaging import markers
markers.default_environment = lambda: {SANDBOX!r}
sys.argv[0] = "pip"
runpy.run_module("pip", run_name="__main__", alter_sys=True)
"""
# Nor one for this: a package of the first argument comes only from a place that has the very wheel of the lock too.
# pip takes all its places for one, so a stranger's wheel on a public index could stand in for the one of a private index.
_PIP_HERE = """
import hashlib, json, os, runpy, sys
sys.path[:] = [p for p in sys.path if p]
from pip._internal.index.package_finder import PackageFinder
from pip._internal.utils.hashes import Hashes
locked = json.loads(sys.argv.pop(1))
real = PackageFinder.evaluate_links

def is_locked(link, name, sha256):
    if link.filename != name:
        return False
    if link.is_file and not link.has_hash:
        with open(link.file_path, "rb") as file:
            return hashlib.sha256(file.read()).hexdigest() == sha256
    return link.is_hash_allowed(Hashes({"sha256": [sha256]}))

def evaluate_links(self, link_evaluator, links):
    links = list(links)
    wheel = locked.get(link_evaluator._canonical_name)
    if wheel:
        places = {}
        for link in links:
            place = str(link.comes_from or (os.path.dirname(link.file_path) if link.is_file else link.url))
            places.setdefault(place, []).append(link)
        links = [link for place in places.values() if any(is_locked(one, *wheel) for one in place) for link in place]
    return real(self, link_evaluator, links)

PackageFinder.evaluate_links = evaluate_links
sys.argv[0] = "pip"
runpy.run_module("pip", run_name="__main__", alter_sys=True)
"""


def _pip(here: dict[str, tuple[str, str]] | None = None) -> list[str]:
    """The command that runs pip: of this Python, or one that uv provides. It chooses for the sandbox

    Args:
        here: Choose for this computer instead. Has the wheel of the lock and its sha256 for the packages that come from
            an index.
    """
    how = ["-c", _PIP] if here is None else ["-c", _PIP_HERE, json.dumps(here)]
    if find_spec("pip"):
        return [sys.executable, *how]
    if uv := shutil.which("uv"):
        same = [] if here is None else ["--python", sys.executable]
        return [uv, "run", "--quiet", "--no-project", *same, "--with", "pip", "python", *how]
    raise ValueError(
        f"this needs pip or uv, and neither is there: run {sys.executable} -m ensurepip, or install uv"
    )


def _without_login(text: str) -> str:
    """The text without the user name and the password in an address"""
    return re.sub(r"(?<=://)[^/\s@]+@", "", text)


def _parts(login: str) -> set[str]:
    """A login, its user name and its password, also as they are without the escapes of an address"""
    return {text for part in (login, *login.split(":", 1)) for text in (part, unquote(part))}


class Index:
    """Where the packages come from. Without anything it is what pip is set to on this computer"""

    def __init__(
        self, index_url: str | None = None, extra_index_urls: Sequence[str] = (), find_links: Sequence[str] = (),
        no_index: bool = False,
    ):
        links = [link for link in find_links if "://" in link]
        self.folders = [link for link in find_links if "://" not in link]
        self.args = ["--no-index"] if no_index else []
        # An address can have a password in it, and everybody on this computer can read the arguments of a process.
        given = {
            "PIP_INDEX_URL": [index_url] if index_url else [], "PIP_EXTRA_INDEX_URL": extra_index_urls,
            "PIP_FIND_LINKS": links,
        }
        self.env = {name: " ".join(urls) for name, urls in given.items() if urls}
        self.secrets: set[str] = set()
        for url in [index_url or "", *extra_index_urls, *links]:
            self.secrets |= _parts(urlsplit(url).netloc.rpartition("@")[0])

    def clean(self, text: str) -> str:
        """The text without the user names and the passwords of the addresses, also where they stand alone"""
        text = _without_login(text)
        # A very short one would also be in other words.
        for secret in sorted((s for s in self.secrets if len(s) > 3), key=len, reverse=True):
            text = text.replace(secret, "****")
        return text


def _failure(said: str) -> str:
    """Why pip found nothing, from what it said. The usual reason is a package without a wheel for the sandbox"""
    found = re.search(r"No matching distribution found for (.+)", said)
    if not found:
        # What is above it is the log, and what is below is where in pip it happened.
        errors = re.search(r"^ERROR: .*?(?=^Exception information|^Traceback|\Z)", said, re.MULTILINE | re.DOTALL)
        lines = [line for line in (errors[0] if errors else said[-4000:]).splitlines() if line.strip()]
        return "pip could not get the packages:\n" + "\n".join(lines[:40])
    what = found[1].strip()
    name = canonicalize_name(re.split(r"[\s<>=!~;\[(]", what, maxsplit=1)[0])
    by = re.search(r"satisfies the requirement .*?\(from ([^)]+)\) \(from versions", said)
    # pip names a chain: c from b from a, and only the first needs it.
    needs = f", which {by[1].split('->')[-1].split(' (from ')[0].strip()} needs," if by and "-r " not in by[1] else ""
    versions = re.search(r"\(from versions: (.+)\)", said)
    if versions and versions[1] != "none":
        return f"no version of {name}{needs} fits {what}. The index has these for {WHERE}: {versions[1]}"
    # A line names the package that pip looked for, which is another one when a page has files of several.
    file = re.compile(rf"/{re.escape(name)}-\d")
    skipped = [
        line for line in said.splitlines()
        if "Skipping link:" in line and file.search(re.sub(r"[-_.]+", "-", line).lower())
    ]
    if any("none of the wheel's tags" in line for line in skipped):
        return f"{name}{needs} has no wheel for {WHERE}, only for other systems or another Python, so the sandbox cannot run it"
    if any("No sources permitted for" in line for line in skipped):
        return (
            f"{name}{needs} has only source code and no wheel. The service builds nothing: it needs a wheel for {WHERE}. "
            "Use another package or version, or build that wheel yourself and name its folder with --find-links. If it is the "
            "client library of a service, a wheel does not help: a step has no network, so call the service with http.get@1, "
            "http.query@1 or http.send@1"
        )
    # An index without the package answers 404.
    broken = re.search(r"Could not fetch URL (\S+): (?!404 )(.+?)(?: - skipping)?$", said, re.MULTILINE)
    if broken:
        return f"pip cannot read the index for {name}: {broken[1]}: {broken[2][:300]}"
    if "require a different python version" in said:
        return f"no version of {name}{needs} runs with Python 3.13"
    return f"the index has no package {name}{needs[:-1] if needs else ''}. If it is your own, name its index with --index-url"


def _run_pip(args: list[str], index: Index) -> None:
    command = [
        *_pip(), "download", "-vv", "--disable-pip-version-check", "--no-input", "--progress-bar", "off",
        "--only-binary", ":all:", "--implementation", "cp", "--python-version", PYTHON, "--abi", "cp313",
        *(part for platform in PLATFORMS for part in ("--platform", platform)),
        *index.args, *(part for folder in index.folders for part in ("--find-links", folder)), *args,
    ]
    done = subprocess.run(
        command, env={**os.environ, **index.env}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", check=False,
    )
    if done.returncode:
        raise ValueError(index.clean(_failure(done.stdout)))


def _requirement(text: str, where: str) -> Requirement | None:
    """One requirement, or None when the sandbox does not need it"""
    try:
        found = Requirement(text)
    except ValueError:
        raise ValueError(f"{where} has {_without_login(text)!r}, which is not a name with or without versions") from None
    if found.url:
        raise ValueError(f"{where} has an address for {found.name}: give the name, and the folder of the wheel with --find-links")
    if found.marker is not None and not found.marker.evaluate({**SANDBOX, "extra": ""}):
        return None
    found.marker = None
    return found


class Requirements:
    """What requirements files ask for

    pip reads a copy without the hashes. With one hash it would want a hash of
    everything, also of what the project has already. ``check_hash`` checks them.
    """

    def __init__(self, files: Iterable[Path] = ()):
        self.needs: list[Requirement] = []
        self.env: dict[str, str] = {}
        self.secrets: set[str] = set()
        self._constraints: list[Requirement] = []
        self._options: list[str] = []
        self._hashes: dict[str, set[tuple[str, str]]] = {}
        for path in files:
            self._read(path, self.needs, ())

    def _read(self, path: Path, out: list[Requirement], seen: tuple[Path, ...]) -> None:
        path = path.resolve()
        if path in seen:
            raise ValueError(f"{path.name} includes itself")
        raw = path.read_bytes()
        # PowerShell writes UTF-16.
        text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors="replace")
        text = re.sub(r"\\\n", " ", text.replace("\r\n", "\n"))
        for line in text.splitlines():
            line = re.sub(r"(^|\s)#.*$", "", line).strip()
            if more := re.fullmatch(r"(-r|--requirement|-c|--constraint)[\s=]*(.+)", line):
                into = self._constraints if "c" in more[1][:3] else out
                self._read(path.parent / more[2].strip("'\""), into, (*seen, path))
            elif re.match(r"(-e|--editable)\b", line):
                raise ValueError(f"{path.name} has {_without_login(line)!r}: a workflow takes only wheels")
            elif line.startswith("-"):
                self._option(path, line)
            elif line:
                name = re.split(r"\s--(?:hash|config-settings|global-option)\b", line, maxsplit=1)[0].strip()
                if (found := _requirement(name, path.name)) is not None:
                    out.append(found)
                    hashes = re.findall(r"\s--hash[\s=]+(\w+):([0-9a-fA-F]+)", line)
                    self._hashes.setdefault(canonicalize_name(found.name), set()).update(
                        (kind, digest.lower()) for kind, digest in hashes
                    )

    def _option(self, path: Path, line: str) -> None:
        if line == "--require-hashes":
            return
        links = re.fullmatch(r"(?:-f|--find-links)[\s=]*(.+)", line)
        if links and (path.parent / links[1].strip("'\"")).exists():
            line = f"--find-links {shlex.quote(str(path.parent / links[1].strip(chr(39) + chr(34))))}"

        def hidden(login: re.Match) -> str:
            if "${" in login[0]:
                return login[0]  # pip itself puts the variable of the user in.
            name = f"LC_PIP_LOGIN_{len(self.env)}"
            self.env[name] = login[0]
            self.secrets |= _parts(login[0])
            return f"${{{name}}}"

        self._options.append(re.sub(r"(?<=://)[^/\s@]+(?=@)", hidden, line))

    def write(self, directory: Path) -> list[str]:
        """Write the copy for pip, without a password in it, and return the arguments that name it"""
        plain, constraints = directory / "requirements.txt", directory / "constraints.txt"
        plain.write_text("".join(f"{line}\n" for line in [*self._options, *map(str, self.needs)]), encoding="utf-8")
        constraints.write_text("".join(f"{need}\n" for need in self._constraints), encoding="utf-8")
        return ["--requirement", str(plain), "--constraint", str(constraints)]

    def without_hash(self, names: Iterable[str]) -> list[str]:
        """Those of these packages that a file with hashes has none for"""
        return [name for name in names if not self._hashes.get(name)] if any(self._hashes.values()) else []

    def check_hash(self, wheel: Wheel) -> None:
        """Refuse a wheel that is none of those that the files allow"""
        allowed = self._hashes.get(wheel.name)
        if not allowed:
            return
        data = wheel.path.read_bytes()
        for kind, digest in allowed:
            if kind in ("sha256", "sha384", "sha512") and hashlib.new(kind, data).hexdigest() == digest:
                return
        raise ValueError(
            f"the requirements file has none of the hashes of {wheel.path.name}, whose sha256 is {sha256(data)}. Either the "
            "file has no hash of the wheel for the sandbox, or somebody changed the package"
        )


class Wheel:
    """What a wheel says of itself"""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.name, self.version, _, _ = parse_wheel_filename(path.name)
            with zipfile.ZipFile(path) as archive:
                self.members = archive.infolist()
                info = archive.getinfo("-".join(path.name.split("-")[:2]) + ".dist-info/METADATA")
                if info.file_size > 16 << 20:
                    raise ValueError()
                meta = BytesParser().parsebytes(archive.read(info))
            if canonicalize_name(meta["Name"]) != self.name or Version(meta["Version"]) != self.version:
                raise ValueError()
            self.needs = [Requirement(line) for line in meta.get_all("Requires-Dist", [])]
            self.extras = {canonicalize_name(extra) for extra in meta.get_all("Provides-Extra", [])}
        except (ValueError, KeyError, TypeError, NotImplementedError, zipfile.BadZipFile):
            raise ValueError(f"{path.name} is not a wheel that the service can read") from None

    def wants(self, extras: Iterable[str] = ("",)) -> list[Requirement]:
        """What it needs in the sandbox, with these extras of it. "" is what it always needs"""
        out = []
        for need in self.needs:
            if any(need.marker.evaluate({**SANDBOX, "extra": extra}) if need.marker else not extra for extra in extras):
                if need.url:
                    raise ValueError(f"{self.name} needs {need.name} from an address, which the service does not take")
                out.append(need)
        return out

    @staticmethod
    def _is_library(archive: zipfile.ZipFile, member: zipfile.ZipInfo, by_content: bool) -> bool:
        if re.search(r"\.so(?:\.|$)", member.filename):
            return True
        if not by_content:
            return False
        with archive.open(member) as stream:
            return stream.read(4) == b"\x7fELF"

    def installs(self) -> list[str]:
        """The files that the sandbox gets of it. The service refuses the whole wheel for some that it could have"""
        try:
            with zipfile.ZipFile(self.path) as archive:
                return self._installs(archive)
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError):
            raise ValueError(f"{self.path.name} is not a wheel that the service can read") from None

    def _installs(self, archive: zipfile.ZipFile) -> list[str]:
        out: list[str] = []
        compiled: list[str] = []
        unpacked = 0
        for member in self.members:
            path = member.filename
            if len(path.encode()) > 256:
                raise ValueError(f"{self.name} {self.version} has a path over 256 bytes, which the service refuses: {path}")
            if member.is_dir():
                continue
            unpacked += member.file_size
            if member.file_size > FILE_BYTES:
                raise ValueError(
                    f"{self.name} {self.version} has {path} with {member.file_size >> 20} MiB: the service takes at most "
                    f"{FILE_BYTES >> 20} MiB for one file"
                )
            top, _, rest = path.partition("/")
            kind, target = ("purelib", path) if not top.endswith(".data") else rest.partition("/")[::2]
            # Commands, manual pages and hidden files are left out. Without a library among them the package would fail.
            left_out = kind in ("scripts", "data", "headers") or target.startswith(".") or "/." in target
            if (
                path.lower().endswith((".pth", ".pyo", ".egg-link"))
                or kind not in ("purelib", "platlib", "scripts", "data", "headers")
                or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
                or (left_out and self._is_library(archive, member, by_content=kind != "scripts"))
                # Modules in a folder that is only left out would be gone.
                or (kind == "data" and "site-packages/" in target.lower())
            ):
                raise ValueError(f"{self.name} {self.version} has {path}, a kind of file that the service refuses")
            if left_out:
                continue
            (compiled if target.lower().endswith(".pyc") else out).append(target)
        if unpacked > 100 * self.path.stat().st_size:
            raise ValueError(f"{self.name} {self.version} unpacks to more than 100 times its size, which the service refuses")
        sources = set(out)
        for path in compiled:
            source = re.sub(r"(?:__pycache__/([^./]+)\.[^/]+|([^/]+))\.pyc$", lambda m: f"{m[1] or m[2]}.py", path)
            if source not in sources:
                raise ValueError(f"{self.name} {self.version} has {path} without its source, which the service refuses")
        return out


def _module(path: str) -> str | None:
    module = re.sub(r"(?:\.(?:cpython-313-x86_64-linux-gnu|abi3))?\.(?:py|so)$", "", path)
    return None if module == path else module


def _modules(name: str, paths: Iterable[str], alone: bool) -> dict[str, list[str]]:
    """The modules of one package with their files, in lower case

    A wheel may have two pairs, of which Python takes the same file everywhere:
    x.so before the x.py that it was made of, and x/__init__.py before x.py.
    """
    modules: dict[str, list[str]] = {}
    for path in paths:
        if module := _module(path):
            modules.setdefault(module.removesuffix("/__init__").casefold(), []).append(path)
    for same in modules.values():
        if len(same) > 1:
            (one, first), (other, second) = sorted((_module(path) or "", path[-3:]) for path in same[:2])
            pair = one == other and first != second or other == one + "/__init__" and first == second == ".py"
            if alone or len(same) > 2 or not pair:
                raise ValueError(f"{name} has two files for one module, which the service refuses: {' and '.join(same)}")
    return modules


def check_files(wheels: Sequence[Wheel], project: Iterable[str]) -> None:
    """Say what the service would refuse when it puts the wheels and the project in one folder"""
    taken: dict[str, str] = {}
    # The modules that are a single file, and a module below each folder, with the packages that have them.
    single: dict[str, tuple[str, str]] = {}
    below: dict[str, dict[str, str]] = {}
    for name, paths in [("the project", list(project)), *((wheel.name, wheel.installs()) for wheel in wheels)]:
        modules = _modules(name, paths, name == "the project")
        places = {path.casefold() for path in paths}
        if len(places) < len(paths):
            twice = next(path for at, path in enumerate(paths) if path.casefold() in map(str.casefold, paths[:at]))
            raise ValueError(f"{name} has {twice} twice, which the service refuses")
        places |= modules.keys()
        if both := sorted(places & taken.keys()):
            raise ValueError(f"{taken[both[0]]} and {name} both have the module or file {both[0]}, and only one can")
        taken.update(dict.fromkeys(places, name))
        for key, same in modules.items():
            if not any((_module(path) or "").endswith("/__init__") for path in same):
                single[key] = (name, same[0])
            for path in same:
                parts = (_module(path) or "").casefold().split("/")
                for n in range(1, len(parts)):
                    below.setdefault("/".join(parts[:n]), {}).setdefault(name, path)
    for key in sorted(single.keys() & below.keys()):
        name, path = single[key]
        # Python takes the file, and never looks into a folder without __init__.py.
        for other, hidden in below[key].items():
            if other != name:
                raise ValueError(f"{path} of {name} hides {hidden} of {other}, which the service refuses: rename one of them")
    count = sum(len(wheel.members) for wheel in wheels)
    unpacked = sum(member.file_size for wheel in wheels for member in wheel.members)
    if count > FILES or unpacked > UNPACKED:
        raise ValueError(
            f"the packages have {count} files with {unpacked >> 20} MiB together: the service takes at most {FILES} files "
            f"and {UNPACKED >> 20} MiB"
        )


def check_wheels(folder: Path, names: Iterable[str], project: Iterable[str]) -> str | None:
    """Why the service would refuse the locked wheels beside this project, or None"""
    try:
        check_files([Wheel(folder / name) for name in names], project)
    except ValueError as exc:
        return str(exc)
    return None


def _extras(need: Requirement) -> set[str]:
    return {canonicalize_name(extra) for extra in need.extras}


def _direct(named: Iterable[Requirement], found: dict[str, Wheel], missing: dict[str, str]) -> list[str]:
    """What pyproject.toml has to name. It takes no extras, so the packages of an extra are there themselves"""
    out: dict[str, set[str]] = {}
    for need in named:
        name = canonicalize_name(need.name)
        if name in found and (unknown := sorted(_extras(need) - found[name].extras)):
            has = ", ".join(sorted(found[name].extras)) or "none"
            raise ValueError(f"{name} {found[name].version} has no extra {', '.join(unknown)}. It has: {has}")
    pending = list(named)
    while pending:
        need = pending.pop()
        name, extras = canonicalize_name(need.name), _extras(need)
        if name in out and extras <= out[name]:
            continue
        if name not in found:
            missing[name] = f"{need.name}{need.specifier}"
            continue
        out[name] = out.get(name, set()) | extras
        plain = {canonicalize_name(need.name) for need in found[name].wants()}
        pending += [
            need for need in found[name].wants(out[name]) if canonicalize_name(need.name) not in plain or need.extras
        ]
    return sorted(out)


def _closure(direct: Iterable[str], found: dict[str, Wheel], missing: dict[str, str]) -> dict[str, list[str]]:
    """What each package needs, as the service reads it from the wheels

    A package gets the extras that others ask of it. One that it does not have adds nothing.
    """
    edges: dict[str, set[str]] = {}
    asked = {(name, "") for name in direct}
    pending = list(asked)
    while pending:
        name, extra = pending.pop()
        edges.setdefault(name, set())
        for need in found[name].wants((extra,)):
            other = canonicalize_name(need.name)
            if other not in found:
                missing[other] = f"{need.name}{need.specifier}"
                continue
            # pip takes a pre-release when somebody named it, or when there is nothing else.
            if not need.specifier.contains(found[other].version, prereleases=True):
                raise ValueError(f"{name} needs {need.name}{need.specifier}, and {other} is {found[other].version}")
            if other != name:
                edges[name].add(other)
            more = {(other, e) for e in {"", *(_extras(need) & found[other].extras)}} - asked
            asked |= more
            pending += more
    return {name: sorted(needs) for name, needs in edges.items()}


def _lock_text(edges: dict[str, list[str]], found: dict[str, Wheel]) -> bytes:
    out = ['lock-version = "1.0"\n']
    if not edges:
        out.append("packages = []\n")
    for name in sorted(edges):
        data = found[name].path.read_bytes()
        out.append(
            f'\n[[packages]]\nname = "{name}"\nversion = "{found[name].version}"\n'
            f'wheels = [{{name = "{found[name].path.name}", size = {len(data)}, hashes = {{sha256 = "{sha256(data)}"}}}}]\n'
        )
        if edges[name]:
            out.append("dependencies = [" + ", ".join(f'{{name = "{other}"}}' for other in edges[name]) + "]\n")
    return "".join(out).encode()


def _with_dependencies(raw: bytes, pins: list[str]) -> bytes:
    """pyproject.toml with these dependencies, and everything else as it was"""
    text = raw.decode()
    before = toml(raw)
    lines = "".join(f'    "{pin}",\n' for pin in pins)
    value = f"dependencies = [\n{lines}]" if pins else "dependencies = []"
    # A string, a comment, or anything else that is no bracket.
    listed = r"""\[(?:"(?:[^"\\\n]|\\.)*"|'[^'\n]*'|\#[^\n]*|[^\]"'\#])*\]"""
    table = re.search(r"^[ \t]*\[[ \t]*project[ \t]*\][^\n]*(?:\n|\Z)", text, re.MULTILINE)
    start = table.end() if table else 0
    rest = re.search(r"^[ \t]*\[", text[start:], re.MULTILINE) if table else re.search(r"^[ \t]*\[(?!\s*$)", text, re.MULTILINE)
    old = re.compile(rf"^[ \t]*dependencies[ \t]*=[ \t]*{listed}", re.MULTILINE).search(text, start)
    if old and rest and old.start() >= start + rest.start():
        # A list over several lines can have a line that starts with a bracket: only what is before the list counts.
        old = None
    if old:
        new = text[: old.start()] + value + text[old.end():]
    else:
        gap = "" if not text[:start] or text[:start].endswith("\n") else "\n"
        new = text[:start] + gap + value + "\n" + text[start:]
    after = new.encode()

    def others(doc: dict) -> dict:
        doc = {**doc, **({"project": dict(doc["project"])} if isinstance(doc.get("project"), dict) else {})}
        doc.get("project", doc).pop("dependencies", None)
        return doc

    try:
        changed = toml(after)
        fits = others(changed) == others(before) and changed.get("project", changed)["dependencies"] == pins
    except (ValueError, KeyError):
        fits = False
    if not fits:
        raise ValueError(f"write this in pyproject.toml yourself, and run the command again: {value}")
    return after


def _named(raw: bytes) -> list[Requirement]:
    """The dependencies that pyproject.toml has"""
    spec = toml(raw)
    listed = spec.get("project", spec)
    listed = listed.get("dependencies", []) if isinstance(listed, dict) else None
    if not isinstance(listed, list) or not all(isinstance(line, str) for line in listed):
        raise ValueError("dependencies in pyproject.toml must be a list of texts")
    return [need for line in listed if (need := _requirement(line, "pyproject.toml")) is not None]


def _locked(raw: bytes) -> dict[str, tuple[str, str, str]]:
    """The version, the hash and the file name of each package in pylock.toml"""
    try:
        return {
            p["name"]: (p["version"], p["wheels"][0]["hashes"]["sha256"], p["wheels"][0]["name"])
            for p in toml(raw).get("packages", [])
        }
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        # Without the locked hashes an index could give another package of the same name.
        raise ValueError(
            "pylock.toml cannot be read, so it does not say which wheels the project has. After a merge conflict, restore "
            "the file from Git and run the command again. To choose every package again, without it, use deps add --upgrade"
        ) from None


class _TwoVersions(ValueError):
    """Two projects lock another version of the same package"""


def _pins(roots: Iterable[Path]) -> dict[str, str]:
    """The version of each package that these projects lock. One Python can have only one of them"""
    pinned: dict[str, tuple[str, Path]] = {}
    for root in dict.fromkeys(roots):
        lock = root / "pylock.toml"
        for name, (version, _, _) in (_locked(read_file(lock, LIMITS["source_bytes"])) if lock.is_file() else {}).items():
            before, where = pinned.setdefault(name, (version, root))
            if before != version:
                raise _TwoVersions(
                    f"{where} locks {name} {before} and {root} locks {name} {version}, and one Python has only one of them. "
                    "Lock the same version in both, or fake the child in this test: the regional build runs each with its own."
                )
    return {name: version for name, (version, _) in pinned.items()}


def _here(name: str, version: str) -> tuple[str | None, bool]:
    """The version of a package that this Python has, and whether it is this one"""
    try:
        here = installed_version(name)
    except PackageNotFoundError:
        return None, False
    return here, SpecifierSet(f"=={version}").contains(here, prereleases=True)


def locked_here(roots: Iterable[Path]) -> bool:
    """Whether this Python has every package that these projects lock, in the version of the lock"""
    return all(_here(name, version)[1] for name, version in _pins(roots).items())


def other_versions(roots: Iterable[Path], only: Container[str] | None = None) -> str | None:
    """Why the activities of these projects would run with other packages here than in the sandbox

    A package that is not installed at all is no such reason: importing it fails and says so.

    Args:
        roots: The folders of a workflow and of the children that run with it.
        only: Look only at these packages.
    """
    wrong, install = [], []
    try:
        pins = _pins(roots)
    except _TwoVersions as exc:
        return str(exc)
    for name, version in pins.items():
        here, same = _here(name, version)
        if same or only is not None and name not in only:
            continue
        if here is not None:
            wrong.append(f"{name} {here} (the lock has {version})")
        install.append(f"{name}=={version}")
    if not wrong:
        return None
    # The packages of a project would break those of limacharlie here. What runs pytest cannot come from anywhere else.
    get = "limacharlie workflow test gets what the lock has, without --no-install. pytest started by hand takes it with " \
        "--workflow-packages and the packages_dir that workflow test prints" if only is None else \
        f"Install what the lock has: python -m pip install {shlex.join(install)}"
    return (
        f"This Python has other versions than the lock: {', '.join(wrong)}. A test with them says nothing about the run on "
        f"the platform. {get}"
    )


class Dependencies:
    """The Python packages of a project

    Args:
        root: The folder of the project.
        folder: Where the wheels are. ``wheels`` in the project without it.
        index: Where the packages come from.
    """

    def __init__(self, root: Path, folder: Path | None = None, index: Index | None = None):
        self.root = root
        self.folder = folder or root / WHEELS
        self.index = index or Index()

    @contextmanager
    def _new_wheels(self) -> Iterator[Path]:
        """A folder for what comes, on the disk of the others. Without a success nothing of it stays"""
        made = not self.folder.exists()
        self.folder.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(dir=self.folder, prefix=".new-") as directory:
                yield Path(directory)
        except BaseException:
            if made:
                with suppress(OSError):
                    self.folder.rmdir()
            raise

    def choose(
        self, named: Sequence[str] = (), files: Sequence[Path] = (), *, without: Sequence[str] = (), upgrade: bool = False,
    ) -> tuple[dict[str, bytes], dict[str, Any]]:
        """Choose the packages of the project with these beside or instead of its own, and get their wheels

        Args:
            named: Names with or without versions and extras, such as ``pandas>=2``.
            files: Requirements files.
            without: Names that pyproject.toml has now, and shall not have.
            upgrade: Take the newest of everything, not the versions that are locked.

        Returns:
            The new pyproject.toml and pylock.toml, and what is in them. The project does not have them yet.
        """
        doc, sources = collect(self.root, locked=False, check_suite=False)
        if doc.get("target") != TARGET:
            raise ValueError(f"packages can only be chosen for {TARGET}, and workflow.toml has the target {doc.get('target')!r}")
        project, lock = sources["pyproject.toml"], sources["pylock.toml"]
        given = [need for text in named if (need := _requirement(text, "the command")) is not None]
        in_files = Requirements(files)
        new = {canonicalize_name(need.name) for need in given + in_files.needs}
        kept = {canonicalize_name(need.name): need for need in _named(project)}
        gone = {canonicalize_name(name) for name in without}
        if unknown := sorted(gone - kept.keys()):
            raise ValueError(f"pyproject.toml does not have {', '.join(unknown)}")
        if upgrade:
            for need in kept.values():
                need.specifier = SpecifierSet()
        given = [need for name, need in kept.items() if name not in new | gone] + given
        wanted = given + in_files.needs
        try:
            old = _locked(lock)
        except ValueError:
            if not upgrade:
                raise
            old = {}
        still = {} if upgrade else {name: at for name, at in old.items() if name not in new}
        with self._new_wheels() as directory:
            asked = [str(need) for need in given]
            found: dict[str, Wheel] = {}
            edges: dict[str, list[str]] = {}
            direct: list[str] = []
            while wanted:
                found = self._download(directory, asked, in_files, still)
                missing: dict[str, str] = {}
                direct = _direct(wanted, found, missing)
                edges = _closure(direct, found, missing)
                # pip reads the markers for the sandbox. This is for one that reads them for this computer.
                if not missing:
                    break
                if again := sorted(missing.keys() & {canonicalize_name(Requirement(text).name) for text in asked}):
                    raise ValueError(f"pip did not get {', '.join(again)}")
                asked += missing.values()
            for name in edges:
                in_files.check_hash(found[name])
            check_files([found[name] for name in edges], [name for name in sources if name.endswith(".py")])
            pins = [f"{name}=={found[name].version}" for name in direct]
            changed = {"pyproject.toml": _with_dependencies(project, pins), "pylock.toml": _lock_text(edges, found)}
            # The rules of the service, before anything changes.
            wheels(changed["pylock.toml"], changed["pyproject.toml"], TARGET, directory)
            for name in edges:
                os.replace(found[name].path, self.folder / found[name].path.name)
        now = _locked(changed["pylock.toml"])
        # Somebody else can publish the name of a private package.
        own = self._own()
        return changed, {
            "dependencies": pins,
            "packages": [{"name": name, "version": now[name][0], "needs": edges[name]} for name in now],
            "added": [name for name in now if name not in old],
            "removed": sorted(old.keys() - now.keys()),
            "changed": [
                {"name": name, "from": old[name][0], "to": version}
                for name, (version, _, _) in now.items() if name in old and old[name][0] != version
            ],
            # The same version from another index, or a wheel that somebody built again.
            "other_wheel": [name for name in now if name in old and old[name][0] == now[name][0] and old[name] != now[name]],
            "not_from_find_links": [
                name for name in now if name in own and now[name][1] not in own[name]
            ],
            # Such a file made on a Mac does not have what only Linux needs.
            "without_hash": in_files.without_hash(name for name in now if old.get(name) != now[name]),
            "not_needed": sorted(found.keys() - now.keys()),
            "wheels_dir": str(self.folder),
        }

    def _own(self) -> dict[str, set[str]]:
        """The packages in the folders of --find-links, with the hashes of their wheels"""
        out: dict[str, set[str]] = {}
        for path in [path for folder in self.index.folders for path in Path(folder).glob("*.whl")]:
            with suppress(ValueError):
                out.setdefault(parse_wheel_filename(path.name)[0], set()).add(sha256(path.read_bytes()))
        return out

    def _download(
        self, directory: Path, asked: list[str], files: Requirements, still: dict[str, tuple[str, str, str]]
    ) -> dict[str, Wheel]:
        for path in directory.glob("*.whl"):
            path.unlink()  # Of the round before.
        args = ["--dest", str(directory), *files.write(directory)]
        # A package that nobody named keeps its version and its wheel: it may be in no index.
        # Other wheels in the folder do not count. They are what somebody had once.
        locked = directory / "locked.txt"
        locked.write_text("".join(f"{name}=={version}\n" for name, (version, _, _) in still.items()))
        kept = directory / "kept"
        kept.mkdir(exist_ok=True)
        hashes = {digest for _, digest, _ in still.values()}
        for path in self.folder.glob("*.whl"):
            if sha256(path.read_bytes()) in hashes:
                shutil.copyfile(path, kept / path.name)
        index = copy(self.index)
        index.folders = [*index.folders, str(kept)]
        index.env, index.secrets = {**index.env, **files.env}, index.secrets | files.secrets
        try:
            _run_pip([*args, "--constraint", str(locked), "--", *asked], index)
        except ValueError as exc:
            if not still or not re.search("conflict|constraint", str(exc)):
                raise
            raise ValueError(
                f"{exc}\nThe packages that you did not name keep the versions of pylock.toml. Name one too to change its "
                "version, or let all of them change with --upgrade"
            ) from None
        found: dict[str, Wheel] = {}
        for path in sorted(directory.glob("*.whl")):
            wheel = Wheel(path)
            if wheel.name in found:
                raise ValueError(f"pip got two wheels of {wheel.name}: {found[wheel.name].path.name} and {path.name}")
            found[wheel.name] = wheel
        for name, (version, digest, file) in still.items():
            if name in found and str(found[name].version) == version and sha256(found[name].path.read_bytes()) != digest:
                # Nobody asked for another wheel than the locked one. The index may have the package of a stranger.
                pinned = directory / "pinned"
                pinned.mkdir(exist_ok=True)
                try:
                    self._fetch_one(pinned, {"name": file, "hashes": {"sha256": digest}})
                except ValueError as exc:
                    raise ValueError(f"{exc}\nTo take the other wheel of {name}, name it in the command") from None
                found[name].path.unlink()
                os.replace(pinned / file, directory / file)
                found[name] = Wheel(directory / file)
        return found

    def pinned(self) -> list[dict[str, Any]]:
        """The wheels that pylock.toml pins"""
        _, sources = collect(self.root, locked=False, check_suite=False)
        return wheel_specs(sources["pylock.toml"], sources["pyproject.toml"], TARGET, self.folder)

    def fetch(self) -> dict[str, Any]:
        """Get the wheels that pylock.toml pins, and nothing else. The hash in it decides, whatever the index sends"""
        pinned = self.pinned()
        missing = [wheel for wheel in pinned if not self._has(self.folder, wheel)]
        if missing:
            with self._new_wheels() as directory:
                for wheel in missing:
                    self._fetch_one(directory, wheel)
                for wheel in missing:
                    os.replace(directory / wheel["name"], self.folder / wheel["name"])
        return {
            "fetched": [wheel["name"] for wheel in missing],
            "present": [wheel["name"] for wheel in pinned if wheel not in missing],
            "wheels_dir": str(self.folder),
        }

    @staticmethod
    def _has(folder: Path, wheel: dict[str, Any]) -> bool:
        try:
            return sha256(read_file(folder / wheel["name"], LIMITS["wheel_bytes"])) == wheel["hashes"]["sha256"]
        except (OSError, ValueError):
            return False

    def _fetch_one(self, directory: Path, wheel: dict[str, Any]) -> None:
        name, version, _, _ = parse_wheel_filename(wheel["name"])
        for folder in (self.folder, *map(Path, self.index.folders)):
            # Before any index, which may have another wheel of that name and version.
            if self._has(folder, wheel):
                shutil.copyfile(folder / wheel["name"], directory / wheel["name"])
                return
        only = directory / "only.txt"
        only.write_text(f"{name}=={version} --hash=sha256:{wheel['hashes']['sha256']}\n")
        why = ""
        try:
            _run_pip(["--dest", str(directory), "--no-deps", "--require-hashes", "--requirement", str(only)], self.index)
        except ValueError as exc:
            why = f". {exc}"
        if not self._has(directory, wheel):
            raise ValueError(
                f"{name} {version}: did not get the wheel {wheel['name']} with the sha256 that pylock.toml pins. If it is "
                f"your own, name its folder with --find-links{why}"
            )


def write_all(root: Path, changed: dict[str, bytes], finish: Callable[[], Any]) -> Any:
    """Write files of a project and ``finish``, which locks it. When that fails, everything is as it was"""
    before: dict[Path, tuple[bytes, int] | None] = {}
    for path in [root / name for name in (*changed, "workflow.lock")]:
        before[path] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.exists() else None
    try:
        for name, data in changed.items():
            was = before[root / name]
            write_file(root / name, data, was[1] if was else 0o600)
        return finish()
    except BaseException:
        for path, was in before.items():
            if was is None:
                path.unlink(missing_ok=True)
            else:
                write_file(path, *was)
        raise
