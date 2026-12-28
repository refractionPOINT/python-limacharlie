"""Choose, download and lock the Python packages of a project for the sandbox of the service.

pip resolves and downloads, with the settings of this computer. It gets the
values of the sandbox for the markers of a package (``sys_platform == "win32"``),
because it would take those of this computer. Nothing of a package runs here:
only wheels are taken, and of a wheel only its metadata is read.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import stat
import sys
import tempfile
import zipfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from copy import copy
from email.parser import BytesParser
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
# What the service takes of all the wheels together, unpacked.
FILES, FILE_BYTES, UNPACKED = 32768, 128 << 20, 384 << 20
# pip has no option for the values of markers. It runs in a process of its own, without the project's files on its path.
_PIP = f"""
import runpy, sys
sys.path[:] = [p for p in sys.path if p]
from pip._vendor.packaging import markers
markers.default_environment = lambda original=markers.default_environment: {SANDBOX!r}
sys.argv[0] = "pip"
runpy.run_module("pip", run_name="__main__", alter_sys=True)
"""


def _pip() -> list[str]:
    """The command that runs pip: of this Python, or one that uv provides"""
    if find_spec("pip"):
        return [sys.executable, "-c", _PIP]
    if uv := shutil.which("uv"):
        return [uv, "run", "--quiet", "--no-project", "--with", "pip", "python", "-c", _PIP]
    raise ValueError(
        f"this needs pip or uv, and neither is there: run {sys.executable} -m ensurepip, or install uv"
    )


def _without_login(text: str) -> str:
    """The text without the user name and the password in an address"""
    return re.sub(r"(?<=://)[^/\s@]+@", "", text)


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
        self._secrets = set()
        for url in [index_url or "", *extra_index_urls, *links]:
            login = urlsplit(url).netloc.rpartition("@")[0]
            for part in (login, *login.split(":", 1)):
                self._secrets |= {part, unquote(part)}

    def clean(self, text: str) -> str:
        """The text without the user names and the passwords of the addresses, also where they stand alone"""
        text = _without_login(text)
        # A very short one would also be in other words.
        for secret in sorted((s for s in self._secrets if len(s) > 3), key=len, reverse=True):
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
    skipped = [re.sub(r"[-_.]+", "-", line).lower() for line in said.splitlines() if "Skipping link:" in line]
    if any("none of the wheel's tags" in line and f"/{name}-" in line for line in skipped):
        return f"{name}{needs} has no wheel for {WHERE}, only for other systems or another Python, so the sandbox cannot run it"
    if any(f"no sources permitted for {name}:" in line for line in skipped):
        return (
            f"{name}{needs} has only source code and no wheel. The service builds nothing: it needs a wheel for {WHERE}. "
            "Use another package or version, or build that wheel yourself and name its folder with --find-links"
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


def read_requirements(path: Path, seen: tuple[Path, ...] = ()) -> list[Requirement]:
    """The packages that a requirements file names. pip itself reads the options in it"""
    path = path.resolve()
    if path in seen:
        raise ValueError(f"{path.name} includes itself")
    out: list[Requirement] = []
    raw = path.read_bytes()
    # PowerShell writes UTF-16.
    text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors="replace")
    text = re.sub(r"\\\n", " ", text.replace("\r\n", "\n"))
    for line in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        line = re.split(r"\s--(?:hash|config-settings|global-option)\b", line, maxsplit=1)[0].strip()
        if more := re.fullmatch(r"(?:-r|--requirement)[\s=]*(.+)", line):
            out += read_requirements(path.parent / more[1].strip("'\""), (*seen, path))
        elif re.match(r"(-e|--editable)\b", line):
            raise ValueError(f"{path.name} has {_without_login(line)!r}: a workflow takes only wheels")
        elif line and not line.startswith("-"):
            if (found := _requirement(line, path.name)) is not None:
                out.append(found)
    return out


class _Wheel:
    """What a wheel says of itself"""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.name, self.version, _, _ = parse_wheel_filename(path.name)
            with zipfile.ZipFile(path) as archive:
                self.members = archive.infolist()
                info = archive.getinfo("-".join(path.name.split("-")[:2]) + ".dist-info/METADATA")
                if info.file_size > 4 << 20:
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

    def _is_library(self, member: zipfile.ZipInfo) -> bool:
        if re.search(r"\.so(?:\.|$)", member.filename):
            return True
        with zipfile.ZipFile(self.path) as archive, archive.open(member) as stream:
            return stream.read(4) == b"\x7fELF"

    def installs(self) -> list[str]:
        """The files that the sandbox gets of it. The service refuses the whole wheel for some that it could have"""
        out, compiled, unpacked = [], [], 0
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
                or (left_out and kind != "scripts" and self._is_library(member))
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


def _check_files(wheels: Iterable[_Wheel], project: Iterable[str]) -> None:
    """What the service would refuse when it puts the wheels and the project in one folder"""
    count = unpacked = 0
    owner: dict[str, str] = {}
    for name, paths in [("the project", project), *((wheel.name, wheel.installs()) for wheel in wheels)]:
        places: set[str] = set()
        modules: dict[str, tuple[str, str]] = {}
        for path in paths:
            if path.casefold() in places:
                raise ValueError(f"{name} has {path} twice, which the service refuses")
            places.add(path.casefold())
            module = re.sub(r"(?:\.(?:cpython-313-x86_64-linux-gnu|abi3))?\.(?:py|so)$", "", path)
            if module == path:
                continue
            key = module.removesuffix("/__init__").casefold()
            # Only a compiled module beside its own source is one module.
            if key in modules and modules[key] != (module, {".py": ".so", ".so": ".py"}[path[-3:]]):
                raise ValueError(f"{name} has two files for the module {key.replace('/', '.')}, which the service refuses: {path}")
            modules[key] = (module, path[-3:])
        places |= modules.keys()
        if both := sorted(places & owner.keys()):
            raise ValueError(f"{owner[both[0]]} and {name} both have the module or file {both[0]}, and only one can")
        owner.update(dict.fromkeys(places, name))
    for wheel in wheels:
        count += len(wheel.members)
        unpacked += sum(member.file_size for member in wheel.members)
    if count > FILES or unpacked > UNPACKED:
        raise ValueError(
            f"the packages have {count} files with {unpacked >> 20} MiB together: the service takes at most {FILES} files "
            f"and {UNPACKED >> 20} MiB"
        )


def _extras(need: Requirement) -> set[str]:
    return {canonicalize_name(extra) for extra in need.extras}


def _direct(named: Iterable[Requirement], found: dict[str, _Wheel], missing: dict[str, str]) -> list[str]:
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


def _closure(direct: Iterable[str], found: dict[str, _Wheel], missing: dict[str, str]) -> dict[str, list[str]]:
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
            if found[other].version not in need.specifier:
                raise ValueError(f"{name} needs {need.name}{need.specifier}, and {other} is {found[other].version}")
            if other != name:
                edges[name].add(other)
            more = {(other, e) for e in {"", *(_extras(need) & found[other].extras)}} - asked
            asked |= more
            pending += more
    return {name: sorted(needs) for name, needs in edges.items()}


def _lock_text(edges: dict[str, list[str]], found: dict[str, _Wheel]) -> bytes:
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


def _locked(raw: bytes) -> dict[str, tuple[str, str]]:
    """The version and the hash of each package in pylock.toml. A file that nobody can read has none"""
    try:
        return {p["name"]: (p["version"], p["wheels"][0]["hashes"]["sha256"]) for p in toml(raw).get("packages", [])}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {}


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
        in_files = [need for path in files for need in read_requirements(path)]
        new = {canonicalize_name(need.name) for need in given + in_files}
        kept = {canonicalize_name(need.name): need for need in _named(project)}
        gone = {canonicalize_name(name) for name in without}
        if unknown := sorted(gone - kept.keys()):
            raise ValueError(f"pyproject.toml does not have {', '.join(unknown)}")
        if upgrade:
            for need in kept.values():
                need.specifier = SpecifierSet()
        given = [need for name, need in kept.items() if name not in new | gone] + given
        wanted = given + in_files
        old = _locked(lock)
        still = {} if upgrade else {name: version for name, (version, _) in old.items() if name not in new}
        with self._new_wheels() as directory:
            asked = [str(need) for need in given]
            found: dict[str, _Wheel] = {}
            edges: dict[str, list[str]] = {}
            direct: list[str] = []
            while wanted:
                found = self._download(directory, asked, files, still)
                missing: dict[str, str] = {}
                direct = _direct(wanted, found, missing)
                edges = _closure(direct, found, missing)
                # pip reads the markers for the sandbox. This is for one that reads them for this computer.
                if not missing:
                    break
                if again := sorted(missing.keys() & {canonicalize_name(Requirement(text).name) for text in asked}):
                    raise ValueError(f"pip did not get {', '.join(again)}")
                asked += missing.values()
            _check_files([found[name] for name in edges], [name for name in sources if name.endswith(".py")])
            pins = [f"{name}=={found[name].version}" for name in direct]
            changed = {"pyproject.toml": _with_dependencies(project, pins), "pylock.toml": _lock_text(edges, found)}
            # The rules of the service, before anything changes.
            wheels(changed["pylock.toml"], changed["pyproject.toml"], TARGET, directory)
            for name in edges:
                os.replace(found[name].path, self.folder / found[name].path.name)
        now = _locked(changed["pylock.toml"])
        return changed, {
            "dependencies": pins,
            "packages": [{"name": name, "version": now[name][0], "needs": edges[name]} for name in now],
            "added": [name for name in now if name not in old],
            "removed": sorted(old.keys() - now.keys()),
            "changed": [
                {"name": name, "from": old[name][0], "to": version}
                for name, (version, _) in now.items() if name in old and old[name][0] != version
            ],
            # The same version from another index, or a wheel that somebody built again.
            "other_wheel": [name for name in now if name in old and old[name][0] == now[name][0] and old[name] != now[name]],
            "not_needed": sorted(found.keys() - now.keys()),
            "wheels_dir": str(self.folder),
        }

    def _download(self, directory: Path, asked: list[str], files: Sequence[Path], still: dict[str, str]) -> dict[str, _Wheel]:
        for path in directory.glob("*.whl"):
            path.unlink()  # Of the round before.
        args = ["--dest", str(directory)]
        for path in files:
            args += ["--requirement", str(path)]
        index = copy(self.index)
        if any(self.folder.glob("*.whl")):
            # One of your own may be in no index.
            index.folders = [*index.folders, str(self.folder.resolve())]
        # A package that nobody named keeps its version, if the others allow it.
        locked = directory / "locked.txt"
        locked.write_text("".join(f"{name}=={version}\n" for name, version in still.items()))
        try:
            _run_pip([*args, "--constraint", str(locked), "--", *asked], index)
        except ValueError:
            if not still:
                raise
            _run_pip([*args, "--", *asked], index)
        found: dict[str, _Wheel] = {}
        for path in sorted(directory.glob("*.whl")):
            wheel = _Wheel(path)
            if wheel.name in found:
                raise ValueError(f"pip got two wheels of {wheel.name}: {found[wheel.name].path.name} and {path.name}")
            found[wheel.name] = wheel
        return found

    def fetch(self) -> dict[str, Any]:
        """Get the wheels that pylock.toml pins, and nothing else. The hash in it decides, whatever the index sends"""
        _, sources = collect(self.root, locked=False, check_suite=False)
        pinned = wheel_specs(sources["pylock.toml"], sources["pyproject.toml"], TARGET, self.folder)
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
        only = directory / "only.txt"
        only.write_text(f"{name}=={version} --hash=sha256:{wheel['hashes']['sha256']}\n")
        why = ""
        try:
            _run_pip(["--dest", str(directory), "--no-deps", "--require-hashes", "--requirement", str(only)], self.index)
        except ValueError as exc:
            why = f". {exc}"
        if not self._has(directory, wheel):
            raise ValueError(
                f"{name} {version}: did not get the wheel {wheel['name']} with the sha256 that pylock.toml pins{why}"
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
