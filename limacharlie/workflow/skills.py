"""Install the Workflows Claude skill that ships with this SDK."""

from __future__ import annotations

import hashlib
import shutil
from importlib import resources
from pathlib import Path
from typing import Any

SKILL_NAME = "limacharlie-workflows"


def _files(root) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    stack = [(root, "")]
    while stack:
        node, prefix = stack.pop()
        for child in node.iterdir():
            rel = f"{prefix}{child.name}"
            if child.name.startswith((".", "__")):
                continue
            if child.is_dir():
                stack.append((child, rel + "/"))
            else:
                out[rel] = child.read_bytes()
    return out


def skill_files() -> dict[str, bytes]:
    """Return the packaged skill as ``{relative path: bytes}``"""
    files = _files(resources.files("limacharlie.workflow") / "skill")
    if "SKILL.md" not in files:
        raise RuntimeError("this installation does not include the workflow skill")
    return files


def install(directory: Path | str, *, force: bool = False) -> dict[str, Any]:
    """Copy the skill to ``directory/limacharlie-workflows``.

    An existing copy is replaced only with ``force``; a copy identical to the
    packaged one is left as it is.
    """
    files = skill_files()
    target = Path(directory) / SKILL_NAME
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(rel.encode() + b"\0" + hashlib.sha256(files[rel]).digest())
    report = {"path": str(target), "files": sorted(files), "sha256": digest.hexdigest()}
    if target.exists():
        current = _files(target) if target.is_dir() else None
        if current == files:
            return {**report, "changed": False}
        if not force:
            raise ValueError(f"{target} exists and differs; pass --force to replace it")
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
    staging = target.with_name(f".{SKILL_NAME}.tmp")
    if staging.exists():
        shutil.rmtree(staging)
    for rel, data in files.items():
        path = staging / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    staging.rename(target)
    return {**report, "changed": True}
