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
from .toolchain import catalog_blob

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
SPECIAL = {"workflow.toml", "pyproject.toml", "workflow.lock", "pylock.toml"}
CHILD_CONFIGS = "workflow.test-children.json"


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
        raise ValueError("unsafe project path")


@contextmanager
def _open_at(parent, name, directory=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(fd, name, limit):
    with _open_at(fd, name) as stream:
        info = os.fstat(stream)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("expected a bounded regular file without links")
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
                    raise ValueError("project contains a symlink")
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
                if name not in required and not name.endswith((".py", ".json", ".pyi", ".toml")):
                    raise ValueError("unsupported source file in include")
                if name == suite:
                    limit = LIMITS["suite_bytes"]
                elif name in {"pylock.toml", "workflow.lock"}:
                    limit = 1 << 20
                else:
                    limit = LIMITS["source_bytes"] - total
                data = _read(fd, entry.name, limit)
                data.decode()
                if name not in {suite, "workflow.lock", "pylock.toml"}:
                    total += len(data)
                files[name] = data
                if len(files) > LIMITS["source_files"] + 3:
                    raise ValueError("too many source files")

    with _open_at(None, root, True) as fd:
        raw = _read(fd, "workflow.toml", 1 << 20)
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
    if check_suite:
        validate("Suite", loads(files[suite]))
    return doc, dict(sorted(files.items()))


def _wheel_specs(pylock, project, target):
    lock = toml(pylock)
    packages = lock.get("packages", [])
    if (
        lock.get("lock-version") != "1.0"
        or type(packages) is not list
        or len(packages) > LIMITS["wheels"]
        or set(lock) - {"lock-version", "packages", "created-by", "requires-python"}
    ):
        raise ValueError("unsupported pylock.toml")
    spec = toml(project)
    deps = spec.get("project", spec)
    if not isinstance(deps, dict) or deps.get("dynamic") or spec.get("build-system"):
        raise ValueError("dynamic dependencies and build hooks are unsupported")
    from packaging.specifiers import SpecifierSet

    for record in [lock, deps, *packages]:
        if not isinstance(record, dict) or not SpecifierSet(record.get("requires-python", "")).contains(
            "3.13"
        ):
            raise ValueError("incompatible Python requirement")
    versions: dict[str, Version] = {}
    result = []
    edges = {}
    total = 0
    for p in packages:
        name, version = p.get("name"), p.get("version")
        if (
            not isinstance(name, str)
            or not isinstance(version, str)
            or canonicalize_name(name, validate=True) != name
            or versions
            and name <= next(reversed(versions))
            or set(p) - {"name", "version", "wheels", "dependencies", "requires-python"}
            or not isinstance(p.get("wheels"), list)
            or len(p["wheels"]) != 1
        ):
            raise ValueError("expected sorted normalized single-wheel packages")
        versions[name] = Version(version)
        edges[name] = p.get("dependencies", [])
        wheel = p["wheels"][0]
        if (
            not isinstance(wheel, dict)
            or set(wheel) != {"name", "size", "hashes"}
            or type(wheel["size"]) is not int
            or wheel["size"] <= 0
            or not isinstance(wheel["name"], str)
            or not isinstance(wheel["hashes"], dict)
            or set(wheel["hashes"]) != {"sha256"}
        ):
            raise ValueError("wheel needs a local name, size and exact SHA-256")
        validate("hash", wheel["hashes"]["sha256"])
        check_path(wheel["name"])
        if "/" in wheel["name"]:
            raise ValueError("wheel name must be a basename")
        wname, wversion, _, tags = parse_wheel_filename(wheel["name"])
        if wname != name or wversion != versions[name] or not any(_compatible(t, target) for t in tags):
            raise ValueError("wheel identity or ABI mismatch")
        total += wheel["size"]
        if total > LIMITS["wheel_bytes"]:
            raise ValueError("wheel budget exceeded")
        result.append(wheel)
    wanted = set()
    if not isinstance(deps.get("dependencies", []), list):
        raise ValueError("expected a list of Python requirements")
    for dependency in deps.get("dependencies", []):
        if not isinstance(dependency, str):
            raise ValueError("invalid dependency")
        req = Requirement(dependency)
        name = canonicalize_name(req.name)
        if (
            req.url
            or req.extras
            or req.marker
            or name not in versions
            or not req.specifier.contains(versions[name], prereleases=True)
        ):
            raise ValueError("unresolved Python dependency")
        wanted.add(name)
    pending = list(wanted)
    while pending:
        values = edges[pending.pop()]
        if not isinstance(values, list):
            raise ValueError("invalid dependency graph")
        for ref in values:
            if (
                not isinstance(ref, dict)
                or set(ref) - {"name", "version"}
                or not isinstance(ref.get("name"), str)
                or ref["name"] not in versions
                or ("version" in ref and ref["version"] != str(versions[ref["name"]]))
            ):
                raise ValueError("unresolved wheel dependency")
            if ref["name"] not in wanted:
                wanted.add(ref["name"])
                pending.append(ref["name"])
    if wanted != versions.keys():
        raise ValueError("unreferenced locked dependency")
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


def wheels(pylock: bytes, project: bytes, target: str, directory: Path | None) -> dict[str, bytes]:
    """Verify the complete offline wheel selection against the dependency intent"""
    try:
        specs = _wheel_specs(pylock, project, target)
    except (TypeError, AttributeError, ValueError, KeyError):
        raise ValueError("invalid or incompatible pylock.toml dependency closure") from None
    if not specs:
        return {}
    if directory is None:
        raise ValueError("missing offline wheel directory")
    result = {}
    with _open_at(None, directory, True) as fd:
        for spec in specs:
            data = _read(fd, spec["name"], spec["size"])
            if len(data) != spec["size"] or sha256(data) != spec["hashes"]["sha256"]:
                raise ValueError("locked wheel size or digest mismatch")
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
    adapters = {}
    for conn in connections.values():
        if not isinstance(conn, dict) or not isinstance(conn.get("adapter"), str):
            raise ValueError("missing adapter")
        name, _, version = conn["adapter"].partition("@")
        if name not in pins["adapters"] or pins["adapters"][name]["version"] != version:
            raise ValueError("missing adapter pin")
        adapters[name] = pins["adapters"][name]
    raw = files["pylock.toml"]
    lock = dict(
        pins,
        catalog=catalog_blob(),
        adapters=adapters,
        children=doc.get("children", {}),
        dependency_spec_sha256=sha256(files["pyproject.toml"]),
        pylock={"sha256": sha256(raw), "size": len(raw), "media_type": "application/toml"},
    )
    validate("Lock", lock)
    return canonical(lock)
