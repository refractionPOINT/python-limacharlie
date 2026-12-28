"""Compute portable workflow IDs from the same locked bytes used for publication."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from .contract import LIMITS, canonical, loads, sha256, validate
from .files import collect, wheels, wheels_folder


def _package_id(entries: list[dict]) -> str:
    counts = Counter()
    seen = set()
    for entry in entries:
        validate("SourceEntry", entry)
        role, path = entry["role"], entry["path"]
        if role == "source":
            validate("path", path)
            if len(path.encode()) > 256 or any(part in (".", "..") for part in path.split("/")):
                raise ValueError("invalid source path")
        elif path:
            raise ValueError("only source entries have paths")
        key = (role, entry["sha256"] if role == "wheel" else path)
        if key in seen:
            raise ValueError("duplicate package input")
        seen.add(key)
        counts[role] += 1
    if (
        not all(counts[role] == 1 for role in ("project", "lock", "pylock", "suite"))
        or not 1 <= counts["source"] <= LIMITS["source_files"]
        or counts["wheel"] > LIMITS["wheels"]
    ):
        raise ValueError("invalid package inventory")
    ordered = sorted(entries, key=lambda e: (e["role"], e["path"], e["sha256"]))
    return sha256(canonical(["wf.source.v1", "limacharlie.workflow-source", ordered]))


def _inventory(directory, wheels_dir):
    # Take a single snapshot. Never reopen project files between hashing and PUT.
    doc, files = collect(Path(directory), locked=True)
    lock = loads(files["workflow.lock"])
    validate("Lock", lock)
    pylock = files["pylock.toml"]
    project = files["pyproject.toml"]
    if (
        doc.get("runtime") != lock["runtime"]["id"]
        or doc.get("target") != lock["target"]
        or lock["dependency_spec_sha256"] != sha256(project)
        or lock["pylock"]["sha256"] != sha256(pylock)
        or lock["pylock"]["size"] != len(pylock)
    ):
        raise ValueError("workflow.lock does not match the project")
    dependencies = wheels(pylock, project, lock["target"], wheels_folder(Path(directory), wheels_dir))
    entries, data = [], {}

    def add(role, raw, path=""):
        digest = sha256(raw)
        data[digest] = raw
        entries.append({"role": role, "path": path, "size": len(raw), "sha256": digest})

    for path, raw in files.items():
        if path not in (doc["suite"], "workflow.lock", "pylock.toml"):
            add("source", raw, path)
    add("project", files["workflow.toml"])
    add("lock", files["workflow.lock"])
    add("pylock", pylock)
    add("suite", files[doc["suite"]])
    for raw in dependencies.values():
        add("wheel", raw)
    return doc, entries, data


def package_sha256(directory: str | Path, *, wheels_dir: str | Path | None = None) -> str:
    """Hash a locked project, including every locked wheel, without a compiler or account.

    Args:
        directory: Project directory containing workflow.toml and both locks.
        wheels_dir: Local directory containing all locked wheels, if any. Without it, ``wheels`` in the project.

    Returns:
        str: Portable source package SHA-256.

    Raises:
        ValueError: Invalid project, lock or dependency inventory.
        OSError: An input could not be read.
    """
    _, entries, _ = _inventory(directory, wheels_dir)
    return _package_id(entries)


def profile_sha256(profile: dict) -> str:
    """Hash a single profile while preserving nested empty, zero and false values.

    Args:
        profile: Non-secret workflow profile object.

    Returns:
        str: Portable profile SHA-256.

    Raises:
        ValueError: Invalid profile or non-interoperable JSON.
    """
    validate("Profile", profile)
    return sha256(canonical(["wf.profile.v1", {k: v for k, v in profile.items() if v != {}}]))
