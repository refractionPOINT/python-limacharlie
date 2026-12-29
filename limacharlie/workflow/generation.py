"""The generations of the Workflows toolchain that this version of limacharlie has.

A lock names a runtime, a compiler and a catalog. These three pins are the key of
a generation, and its number is only its name for people. ``toolchain.json`` has
one entry for each generation, with these pins and the files of its tool, and
``generations/N.json`` has its catalog and the types of its operations.

The table can have several, side by side: a project keeps the one of its lock, and
builds to the same bytes, until somebody moves it with ``lock --upgrade``. A lock
or a package of one that is not in the table is refused.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any

from . import release
from .contract import DEFS, canonical, sha256

PINS = ("runtime", "compiler", "catalog")
UPDATE = "update it with pip install --upgrade limacharlie"
_FOLDER = Path(__file__).parent / "generations"


@lru_cache(maxsize=None)
def _document(epoch: int) -> dict[str, Any]:
    return json.loads((_FOLDER / f"{epoch}.json").read_bytes())


class Generation:
    """One entry of ``toolchain.json``"""

    def __init__(self, entry: Mapping[str, Any]):
        self.epoch: int = entry["epoch"]
        self.version: str = entry["version"]
        self.pins: dict[str, Any] = {key: entry[key] for key in PINS}
        self.platforms: dict[str, Any] = entry["platforms"]

    @cached_property
    def id(self) -> str:
        return sha256(canonical(self.pins))

    @property
    def catalog(self) -> dict[str, Any]:
        """The catalog, as its tool has it"""
        return _document(self.epoch)["catalog"]

    @cached_property
    def defs(self) -> dict[str, Any]:
        """The types of the contract, with what the operations of this generation take and answer"""
        return {**DEFS, **_document(self.epoch)["schemas"]}

    def has(self, pins: Any) -> bool:
        """Whether a lock, a manifest of a package or the pins of a tool are of this generation"""
        return isinstance(pins, Mapping) and all(
            key in pins and canonical(pins[key]) == canonical(self.pins[key]) for key in PINS
        )

    @property
    def advice(self) -> str | None:
        """What to add when a project of this generation does not compile. None for the newest"""
        if self.epoch == newest().epoch:
            return None
        return (
            f"This project is locked for generation {self.epoch}. If the step uses something newer, move the project to "
            "the newest generation: with Update to the newest version in the console, or with "
            "`limacharlie workflow lock --upgrade` in the newest limacharlie."
        )


def generations() -> list[Generation]:
    """All of them, newest first"""
    return sorted(map(Generation, release.table()), key=lambda g: g.epoch, reverse=True)


def newest() -> Generation:
    return generations()[0]


def find(pins: Any) -> Generation | None:
    """The generation of a lock, or of anything else that has its three pins"""
    return next((g for g in generations() if g.has(pins)), None)


def numbered(epoch: int) -> Generation:
    """The generation that a person names"""
    known = generations()
    for found in known:
        if found.epoch == epoch:
            return found
    raise ValueError(
        f"this version of limacharlie does not have generation {epoch}, only {', '.join(str(g.epoch) for g in known)}"
        + (f": {UPDATE}" if epoch > known[0].epoch else "")
    )
