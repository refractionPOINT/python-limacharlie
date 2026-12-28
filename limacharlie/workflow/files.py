"""Bounded, read-only project and wheel collection. Never import a project."""

from __future__ import annotations

import fnmatch
import os
import re
import stat
import sys
import unicodedata
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from .contract import LIMITS, canonical, loads, sha256, validate

EXCLUDED = {
    "deployment",
    "deployments",
    "__pycache__",
    "node_modules",
    "captures",
    "venv",
    "dist",
    "build",
    "wheels",
}
# The folder of a project that has its wheels, when nobody names another one.
WHEELS = "wheels"
SPECIAL = {"workflow.toml", "pyproject.toml", "workflow.lock", "pylock.toml"}
CHILD_CONFIGS = "workflow.test-children.json"
# What a project may have besides its own files. The last two hold instructions to an AI ([asks]).
_SOURCES = (".py", ".json", ".pyi", ".toml", ".md", ".txt")


def check_path(name: str) -> None:
    """Require a canonical project-relative POSIX path"""
    validate("path", name)
    if (
        ":" in name
        or any(unicodedata.category(c) in ("Mn", "Cf", "Cc") for c in name)
        or any(
            p.startswith(".") or p.casefold() in EXCLUDED or p.endswith((" ", ".")) for p in name.split("/")
        )
    ):
        raise ValueError(
            f"{name!r} is not a path that a project can have: it is below the project, and no part of it starts with a "
            f"dot or is one of {', '.join(sorted(EXCLUDED))}. Code that several projects share comes as a wheel"
        )


@contextmanager
def _open_at(parent, name, directory=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(fd, name, path, limit, used=0):
    """Read the file name of the folder fd. path is its place in the project, and used what others took of the limit"""
    with _open_at(fd, name) as stream:
        info = os.fstat(stream)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{path} is not a file that a project can have: a regular file without hard links")
        if used and used + info.st_size > limit:
            raise ValueError(f"{path} has {info.st_size} bytes: the sources of a project have at most {limit} bytes in all")
        if info.st_size > limit:
            raise ValueError(f"{path} has {info.st_size} bytes, and may have at most {limit}")
        with os.fdopen(stream, "rb", closefd=False) as f:
            data = f.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("project file changed while reading")
        return data


def toml(raw: bytes) -> dict:
    """Parse UTF-8 TOML without including file contents in diagnostics"""
    try:
        return tomllib.loads(raw.decode())
    except (ValueError, RecursionError):
        raise ValueError("invalid project TOML") from None


def _matches(path, pattern):
    # Match complete paths, including zero segments for **. Path.match
    # matches suffixes and does not have full_match semantics before 3.13.
    parts = path.split("/")
    glob = pattern.split("/")

    @lru_cache(None)
    def match(i, j):
        if j == len(glob):
            return i == len(parts)
        if glob[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], glob[j]) and match(i + 1, j + 1)

    return match(0, 0)


def collect(root: Path, *, locked: bool, check_suite: bool = True) -> tuple[dict, dict[str, bytes]]:
    """Collect only declared project files using directory-relative no-follow opens"""
    files: dict[str, bytes] = {}
    seen = set()
    examined = 0
    total = 0

    def visit(fd, prefix):
        nonlocal examined, total
        with os.scandir(fd) as entries:
            for entry in entries:
                examined += 1
                if examined > 32768:
                    raise ValueError("too many directory entries")
                if entry.name.startswith(".") or entry.name.casefold() in EXCLUDED:
                    continue
                name = prefix + entry.name
                if entry.is_symlink():
                    raise ValueError(
                        f"{name} is a symlink, which a project cannot have. Copy the file, or make a wheel of code that "
                        "several projects share"
                    )
                if entry.is_dir(follow_symlinks=False):
                    check_path(name)
                    with _open_at(fd, entry.name, True) as child:
                        visit(child, name + "/")
                    continue
                if name == "workflow.toml" or (name == "workflow.lock" and not locked):
                    continue
                if name not in required and not any(_matches(name, p) for p in patterns):
                    continue
                check_path(name)
                if name.casefold() in seen:
                    raise ValueError("case-folding path collision")
                seen.add(name.casefold())
                if name not in required and not name.endswith(_SOURCES):
                    raise ValueError(
                        f"include matches {name}: a project has files that end in {', '.join(_SOURCES)}. "
                        "Make the pattern in include narrower"
                    )
                if name == suite:
                    data = _read(fd, entry.name, name, LIMITS["suite_bytes"])
                elif name in {"pylock.toml", "workflow.lock"}:
                    data = _read(fd, entry.name, name, 1 << 20)
                else:
                    data = _read(fd, entry.name, name, LIMITS["source_bytes"], used=total)
                data.decode()
                if name not in {suite, "workflow.lock", "pylock.toml"}:
                    total += len(data)
                files[name] = data
                if len(files) > LIMITS["source_files"] + 3:
                    raise ValueError("too many source files")

    with _open_at(None, root, True) as fd:
        raw = _read(fd, "workflow.toml", "workflow.toml", 1 << 20)
        doc = toml(raw)
        if type(doc.get("format")) is not int or doc["format"] != 1:
            raise ValueError("expected workflow.toml format 1")
        patterns, suite = doc.get("include", []), doc.get("suite")
        if not isinstance(suite, str):
            raise ValueError("missing suite path")
        check_path(suite)
        if suite in SPECIAL or not suite.endswith(".json"):
            raise ValueError("invalid suite path")
        if type(patterns) is not list or not 1 <= len(patterns) <= LIMITS["source_files"]:
            raise ValueError("invalid source includes")
        for pattern in patterns:
            check_path(pattern)
        required = SPECIAL | {suite}
        if not locked:
            required.remove("workflow.lock")
        files["workflow.toml"] = raw
        total = len(raw)
        seen.add("workflow.toml")
        visit(fd, "")
    if required - files.keys():
        raise ValueError("missing " + ", ".join(sorted(required - files.keys())))
    if len(files) - len(required) + 2 > LIMITS["source_files"]:
        raise ValueError("too many source files")
    _check_named(doc, files, root)
    if check_suite:
        saved = loads(files[suite])
        if has_no_case(saved):
            raise ValueError(
                f"{suite} has no case yet: run the flow in a pytest test, save that run there with write_case, and run "
                "this again. A case that a test saved just now counts from the next run"
            )
        validate("Suite", saved)
    return doc, dict(sorted(files.items()))


def has_no_case(suite) -> bool:
    """Whether a suite is that of a project that has no case yet"""
    return (
        isinstance(suite, dict) and suite.keys() == {"format", "version", "suites"} and isinstance(suite["suites"], list)
        and all(isinstance(s, dict) and isinstance(s.get("id"), str) and s.get("cases") == [] for s in suite["suites"])
    )


def _check_named(doc, files, root):
    """Refuse a file that workflow.toml names and the package does not have"""
    names = [(f"include has {p}", p) for p in doc["include"] if not re.search(r"[*?\[]", p)]
    parts = [("", doc)]
    if isinstance(doc.get("activities"), dict):
        parts += [(f"activities.{alias}.", a) for alias, a in doc["activities"].items() if isinstance(a, dict)]
    for prefix, part in parts:
        for key in ("inputs", "outputs", "config"):
            if isinstance(part.get(key), str):
                names.append((f"{prefix}{key} is {part[key]}", part[key]))
        if isinstance(part.get("entry"), str):
            names.append((f"{prefix}entry is {part['entry']}", part["entry"].partition(":")[0].replace(".", "/") + ".py"))
    for what, name in names:
        if name in files or name in SPECIAL:  # The lock may not be there yet.
            continue
        if (root / name).is_file():
            raise ValueError(f"workflow.toml: {what}, and include does not have {name}: add it")
        raise ValueError(f"workflow.toml: {what}, and there is no file {name}")


_LOCK_KEYS = {"lock-version", "packages", "created-by", "requires-python"}
_PACKAGE_KEYS = {"name", "version", "wheels", "dependencies", "requires-python"}
_WHEEL_KEYS = {"name", "size", "hashes"}


def _names(keys) -> str:
    return ", ".join(sorted(keys))


def _package_entry(name: str, directory: Path | None) -> str:
    """How pylock.toml names a package: from its wheel in the wheels directory, if there is one"""
    wheel, version, size, digest = f"{name.replace('-', '_')}-1.0.0-py3-none-any.whl", "1.0.0", "BYTES", "SHA256"
    for path in sorted(directory.glob("*.whl"))[:1024] if directory is not None and directory.is_dir() else []:
        try:
            found, at, _, _ = parse_wheel_filename(path.name)
            if found == name and path.stat().st_size <= LIMITS["wheel_bytes"]:
                data = path.read_bytes()
                wheel, version, size, digest = path.name, str(at), str(len(data)), sha256(data)
        except (ValueError, OSError):
            continue
    return (
        f"run limacharlie workflow deps add {name}, or write"
        f'\n[[packages]]\nname = "{name}"\nversion = "{version}"\n'
        f'wheels = [{{name = "{wheel}", size = {size}, hashes = {{sha256 = "{digest}"}}}}]'
    )


def _locked_package(p, previous, target, directory):
    """Check one package of pylock.toml, and return its version and its wheel"""
    name = p.get("name")
    if not isinstance(name, str) or canonicalize_name(name) != name:
        raise ValueError(f"a package has the name {name!r}: write it in lower case, with - between words")
    if previous is not None and name <= previous:
        raise ValueError(f"the package {name} comes after {previous}: sort the packages by name, each once")
    if extra := set(p) - _PACKAGE_KEYS:
        raise ValueError(
            f"the package {name} has {_names(extra)}, which the service does not read (pip lock writes it): "
            + _package_entry(name, directory)
        )
    version, found = p.get("version"), p.get("wheels")
    if not isinstance(version, str):
        raise ValueError(f"the package {name} has no version: " + _package_entry(name, directory))
    if not isinstance(found, list) or len(found) != 1 or not isinstance(found[0], dict):
        raise ValueError(f"the package {name} must have exactly one wheel, for {target}: " + _package_entry(name, directory))
    wheel = found[0]
    if set(wheel) != _WHEEL_KEYS:
        raise ValueError(
            f"the wheel of {name} has {_names(wheel) or 'nothing'}, and must have exactly name, size and hashes: "
            + _package_entry(name, directory)
        )
    if type(wheel["size"]) is not int or wheel["size"] <= 0:
        raise ValueError(f"the wheel of {name} must have its size in bytes")
    if not isinstance(wheel["hashes"], dict) or set(wheel["hashes"]) != {"sha256"}:
        raise ValueError(f"the wheel of {name} must have hashes = {{sha256 = ...}} and no other hash")
    try:
        validate("hash", wheel["hashes"]["sha256"])
    except ValueError:
        raise ValueError(f"the sha256 of the wheel of {name} must be 64 characters of 0-9 and a-f") from None
    if not isinstance(wheel["name"], str) or "/" in wheel["name"]:
        raise ValueError(f"the wheel of {name} must have the name of its file, without a folder")
    check_path(wheel["name"])
    try:
        found_name, found_version, _, tags = parse_wheel_filename(wheel["name"])
    except ValueError:
        raise ValueError(f"{wheel['name']!r} is not the file name of a wheel") from None
    if found_name != name or found_version != Version(version):
        raise ValueError(f"the package {name} {version} has the wheel of another one, {wheel['name']}")
    if not any(_compatible(t, target) for t in tags):
        raise ValueError(f"the wheel {wheel['name']} does not run on {target} with CPython 3.13")
    return Version(version), wheel


def _wheel_specs(pylock, project, target, directory=None):
    """The wheels of pylock.toml, once it is complete and fits pyproject.toml. Every refusal says what to change"""
    lock = toml(pylock)
    packages = lock.get("packages", [])
    if lock.get("lock-version") != "1.0":
        raise ValueError('lock-version must be "1.0"')
    if extra := set(lock) - _LOCK_KEYS:
        raise ValueError(f"remove {_names(extra)}: only {_names(_LOCK_KEYS)} are supported")
    if type(packages) is not list or not all(isinstance(p, dict) for p in packages):
        raise ValueError("packages must be a list of [[packages]]")
    if len(packages) > LIMITS["wheels"]:
        raise ValueError(f"{len(packages)} packages are over the limit of {LIMITS['wheels']}")
    spec = toml(project)
    deps = spec.get("project", spec)
    if not isinstance(deps, dict) or deps.get("dynamic") or spec.get("build-system"):
        raise ValueError("pyproject.toml must have static dependencies, and no build-system")
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    for where, record in [("pylock.toml", lock), ("pyproject.toml", deps), *((p.get("name"), p) for p in packages)]:
        python = record.get("requires-python", "")
        try:
            fits = SpecifierSet(python).contains("3.13")
        except (InvalidSpecifier, TypeError, AttributeError):
            fits = False
        if not fits:
            raise ValueError(f"requires-python of {where} is {python!r}, and must allow 3.13")
    versions: dict[str, Version] = {}
    written = {}
    result = []
    edges = {}
    total = 0
    previous = None
    for p in packages:
        version, wheel = _locked_package(p, previous, target, directory)
        previous = p["name"]
        versions[previous] = version
        written[previous] = p["version"]
        edges[previous] = p.get("dependencies", [])
        total += wheel["size"]
        if total > LIMITS["wheel_bytes"]:
            raise ValueError(f"the wheels are over the limit of {LIMITS['wheel_bytes']} bytes together")
        result.append(wheel)
    wanted = set()
    if not isinstance(deps.get("dependencies", []), list):
        raise ValueError("dependencies in pyproject.toml must be a list")
    for dependency in deps.get("dependencies", []):
        try:
            req = Requirement(dependency)
        except (ValueError, TypeError):
            raise ValueError(f"pyproject.toml has the dependency {dependency!r}, which is not a requirement") from None
        name = canonicalize_name(req.name)
        if req.url or req.extras or req.marker:
            raise ValueError(
                f"pyproject.toml has the dependency {dependency!r}: write only a name and versions, "
                "with no URL, extra or marker"
            )
        if name not in versions:
            raise ValueError(f"{name}, a dependency in pyproject.toml, is missing: " + _package_entry(name, directory))
        if not req.specifier.contains(versions[name], prereleases=True):
            raise ValueError(f"{name} is {versions[name]} here, and pyproject.toml wants {dependency!r}")
        locked = f"{req.name}=={written[name]}"
        if dependency not in (req.name, locked):
            # The service compares the texts.
            raise ValueError(
                f"pyproject.toml has the dependency {dependency!r}, and the service takes only an exact version there: "
                f"write {locked!r}. limacharlie workflow deps add takes a range and writes the version that it chose"
            )
        wanted.add(name)
    pending = list(wanted)
    while pending:
        parent = pending.pop()
        if not isinstance(edges[parent], list):
            raise ValueError(f"dependencies of {parent} must be a list")
        for ref in edges[parent]:
            if not isinstance(ref, dict) or not isinstance(ref.get("name"), str) or set(ref) - {"name", "version"}:
                raise ValueError(f'a dependency of {parent} must be {{name = "..."}}, with or without version')
            if ref["name"] not in versions:
                raise ValueError(f"{ref['name']}, a dependency of {parent}, is missing")
            if "version" in ref and ref["version"] != str(versions[ref["name"]]):
                raise ValueError(f"{parent} depends on {ref['name']} {ref['version']}, and {versions[ref['name']]} is here")
            if ref["name"] not in wanted:
                wanted.add(ref["name"])
                pending.append(ref["name"])
    if unused := versions.keys() - wanted:
        raise ValueError(
            f"nothing depends on {_names(unused)}: add it to dependencies in pyproject.toml, or to those of the package "
            "that needs it, or remove it"
        )
    return result


def _compatible(tag, target):
    if tag.platform == "any":
        return tag.interpreter in {"py3", "py313", "cp313"} and tag.abi == "none"
    arch = {"linux-amd64": "x86_64", "linux-arm64": "aarch64"}.get(target)
    return bool(
        arch
        and re.fullmatch(r"(?:manylinux(?:2014|_2_\d+)|linux)_" + arch, tag.platform)
        and (
            (tag.interpreter == "cp313" and tag.abi in {"cp313", "none"})
            or (tag.abi == "abi3" and re.fullmatch(r"cp3(?:[2-9]|1[0-3])", tag.interpreter))
        )
    )


def wheel_specs(pylock: bytes, project: bytes, target: str, directory: Path | None) -> list[dict]:
    """The wheels that pylock.toml pins, once it is complete and fits pyproject.toml"""
    try:
        return _wheel_specs(pylock, project, target, directory)
    except ValueError as exc:
        raise ValueError(f"pylock.toml: {exc}") from None
    except (TypeError, AttributeError, KeyError):
        raise ValueError("pylock.toml is not a lock file that the service can read") from None


def wheels_folder(root: Path, given: str | Path | None) -> Path | None:
    """Where the wheels of a project are: the folder that somebody named, else ``wheels`` in it"""
    return Path(given) if given else root / WHEELS if (root / WHEELS).is_dir() else None


def wheels(pylock: bytes, project: bytes, target: str, directory: Path | None) -> dict[str, bytes]:
    """Verify the complete offline wheel selection against the dependency intent"""
    specs = wheel_specs(pylock, project, target, directory)
    if not specs:
        return {}
    if directory is None:
        raise ValueError(
            f"pylock.toml has the wheel {specs[0]['name']}, and the project has no folder {WHEELS}: get it with "
            "limacharlie workflow deps fetch, or name the folder that holds it with --wheels-dir (wheels_dir in Python)"
        )
    result = {}
    with _open_at(None, directory, True) as fd:
        for spec in specs:
            try:
                data = _read(fd, spec["name"], spec["name"], LIMITS["wheel_bytes"])
            except FileNotFoundError:
                raise ValueError(
                    f"the wheel {spec['name']} of pylock.toml is not in {directory}: get it with limacharlie workflow deps fetch"
                ) from None
            if len(data) != spec["size"] or sha256(data) != spec["hashes"]["sha256"]:
                raise ValueError(
                    f"the wheel {spec['name']} is not the one that pylock.toml pins: it has {len(data)} bytes and the "
                    f"sha256 {sha256(data)}"
                )
            result[spec["name"]] = data
    return result


def check_child_configs(children, files):
    """The service builds a parent only with one fixture config for each locked child"""
    raw = files.get(CHILD_CONFIGS)
    if not children and raw is None:
        return
    try:
        configs = loads(raw) if raw is not None else {}
    except ValueError as error:
        raise ValueError(f"{CHILD_CONFIGS} is not JSON: {error}") from None
    if (
        not isinstance(configs, dict)
        or configs.keys() != children.keys()
        or not all(isinstance(config, dict) for config in configs.values())
    ):
        example = canonical({name: {} for name in sorted(children)}).decode()
        raise ValueError(
            f"{CHILD_CONFIGS} must have one config object for each child in [children], and nothing else: "
            f"write {example} with the config each child needs in tests, and list the file in include"
        )


class MissingAdapter(ValueError):
    """The toolchain of the lock does not have an adapter of the project"""


def lock_bytes(doc, files, pins, relock="limacharlie workflow lock"):
    """Derive a lock from externally verified platform pins and exact local inputs

    ``relock`` is the command an error names.
    """
    if (
        doc.get("target") != pins["target"]
        or doc.get("runtime") != pins["runtime"]["id"]
        or pins["runtime"]["abi"] != "cp313"
    ):
        want = f"runtime = {canonical(pins['runtime']['id']).decode()} and target = {canonical(pins['target']).decode()}"
        raise ValueError(
            f"workflow.toml names a runtime or target that this version of the toolchain does not have: "
            f"set {want} in it, then run {relock}"
        )
    connections = doc.get("connections", {})
    if not isinstance(connections, dict):
        raise ValueError("invalid connections")
    used = []
    for conn in connections.values():
        if not isinstance(conn, dict) or not isinstance(conn.get("adapter"), str):
            raise ValueError("missing adapter")
        used.append(conn["adapter"])
    if doc.get("asks"):
        # A question has no connection: the platform itself asks.
        used.append("lc@1")
    adapters = {}
    for adapter in used:
        name, _, version = adapter.partition("@")
        if name not in pins["adapters"] or pins["adapters"][name]["version"] != version:
            raise MissingAdapter(f"missing adapter pin: the lock's toolchain does not have {adapter!r}")
        adapters[name] = pins["adapters"][name]
    raw = files["pylock.toml"]
    lock = dict(
        pins,
        adapters=adapters,
        children=doc.get("children", {}),
        dependency_spec_sha256=sha256(files["pyproject.toml"]),
        pylock={"sha256": sha256(raw), "size": len(raw), "media_type": "application/toml"},
    )
    validate("Lock", lock)
    return canonical(lock)
