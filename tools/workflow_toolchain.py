"""Add a generation of the Workflows toolchain to limacharlie/workflow/toolchain.json, and check that file.

    python tools/workflow_toolchain.py BUNDLE --generation 7 --version 1.2.3 --base-url https://HOST/PATH/1.2.3
    python tools/workflow_toolchain.py --check [--save DIRECTORY]

BUNDLE is the directory that the engine's packaging script wrote: for each
platform the executable ``workflow-tool-PLATFORM`` and its manifest
``workflow-tool-PLATFORM.json``. Publish exactly these files under the base URL,
at names that never change content. Copy ``generations/7.json`` from the contract
of the engine first: it has the catalog and the types that belong to the tool.
Run this from a checkout of the SDK version that ships the table. It refuses
files that this SDK would refuse to install, and changes nothing then. Nothing is
uploaded or downloaded.

The new entry comes beside the others. The pins of an entry never change. Only
its files can be replaced, by others with the same pins. Until Workflows is
generally available, only the newest generation runs: take the entry before it
out by hand, with its ``generations/N.json``, and set ``OLDEST``. From then on a
project keeps the generation of its lock, and an entry is never taken out.

``--check`` downloads the files of every generation and platform as an
installation does. It fails when a generation has no entry or no files, or when
the table names a file that is not there or has other content. A release to PyPI
runs it first, because such a version could not build every project. ``--save``
keeps the files that it verified in a new directory, with a folder for each
generation.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from limacharlie.workflow import release, toolchain  # noqa: E402
from limacharlie.workflow.contract import CATALOG, canonical, loads, sha256  # noqa: E402
from limacharlie.workflow.generation import PINS, Generation  # noqa: E402

TABLE = ROOT / "limacharlie/workflow/toolchain.json"
FOLDER = ROOT / "limacharlie/workflow/generations"
PLATFORMS = ("darwin-amd64", "darwin-arm64", "linux-amd64", "linux-arm64")
# The first generation that a release must have. A lock of an older one is refused.
OLDEST = 11


def _fits(generation: Generation) -> bool:
    """Whether the catalog in generations/N.json is the one that the entry pins"""
    raw = canonical(generation.catalog)
    return (generation.pins["catalog"]["sha256"], generation.pins["catalog"]["size"]) == (sha256(raw), len(raw))


def make(bundle: Path, epoch: int, version: str, base_url: str) -> dict:
    """The entry for a bundle, or ValueError when this SDK would refuse one of its files"""
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}", version):
        raise ValueError("--version must be a release name such as 1.2.3")
    base_url = base_url.rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9.-]+(/[A-Za-z0-9._~+-]+)*", base_url):
        raise ValueError("--base-url must be a plain https URL")
    platforms, pins = {}, {}
    for platform in PLATFORMS:
        name = f"workflow-tool-{platform}"
        raw = toolchain.read_file(bundle / f"{name}.json", 1 << 20)
        manifest = loads(raw)
        if canonical(manifest) != raw:
            raise ValueError(f"{name}.json is not canonical JSON")
        pins[canonical(manifest["pins"])] = manifest["pins"]
        entry = {"epoch": epoch, "version": version, **{key: manifest["pins"][key] for key in PINS}, "platforms": {}}
        toolchain._check_manifest(manifest, platform, Generation(entry))
        binary = toolchain._check_tool(manifest, bundle / name)
        platforms[platform] = {
            "manifest": {"url": f"{base_url}/{name}.json", "size": len(raw), "sha256": sha256(raw)},
            "binary": {"url": f"{base_url}/{name}", "size": len(binary)},
        }
    if len(pins) != 1:
        raise ValueError("the platforms do not have the same pins")
    if not _fits(Generation(entry)):
        raise ValueError(f"generations/{epoch}.json has another catalog than the bundle")
    return {**entry, "platforms": platforms}


def add(table: list[dict], entry: dict) -> list[dict]:
    """The table with one more entry, newest first"""
    new = Generation(entry)
    for old in map(Generation, table):
        if (old.epoch == new.epoch) != (old.id == new.id):
            raise ValueError(
                f"generation {old.epoch} is in the table with "
                + ("other pins, which never change" if old.epoch == new.epoch else "the same pins")
            )
    kept = [e for e in table if e["epoch"] != new.epoch]
    return sorted([*kept, entry], key=lambda e: e["epoch"], reverse=True)


def check(table: list[dict], epochs: set[int], save: Path | None = None) -> list[str]:
    """What is wrong for the users of a release with this table, or nothing. epochs are those with a catalog"""
    has = {e["epoch"] for e in table}
    wrong = [
        f"generation {n} has no entry: publish its toolchain and add it before the release"
        for n in sorted((epochs | {OLDEST}) - has)
    ]
    wrong += [f"generation {n} has no generations/{n}.json" for n in sorted(has - epochs)]
    if has and max(has) in epochs and Generation(max(table, key=lambda e: e["epoch"])).catalog != CATALOG:
        wrong.append("catalog.json is not the catalog of the newest generation")
    for entry in table:
        if entry["epoch"] in epochs:
            wrong += [f"generation {entry['epoch']}: {w}" for w in _check_entry(Generation(entry), save)]
    return wrong


def _check_entry(generation: Generation, save: Path | None) -> list[str]:
    wrong = []
    if not _fits(generation):
        wrong.append("its catalog is not the one that its entry pins")
    if missing := sorted(set(PLATFORMS) - set(generation.platforms)):
        wrong.append(f"the table has no files for {', '.join(missing)}")
    if save:
        save = save / str(generation.epoch)
        save.mkdir(parents=True)
    for platform, files in sorted(generation.platforms.items()):
        try:
            raw = release.download(files["manifest"]["url"], files["manifest"]["size"])
            if sha256(raw) != files["manifest"]["sha256"]:
                raise ValueError(f"{files['manifest']['url']} has other content than the table says")
            manifest = loads(raw)
            toolchain._check_manifest(manifest, platform, generation)
            binary = release.download(files["binary"]["url"], files["binary"]["size"])
            if sha256(binary) != manifest["sha256"]:
                raise ValueError(f"{files['binary']['url']} has other content than its manifest says")
            if save:
                toolchain.write_file(save / f"workflow-tool-{platform}.json", raw)
                toolchain.write_file(save / f"workflow-tool-{platform}", binary, 0o700)
        except ValueError as exc:
            wrong.append(f"{platform}: {exc}")
    return wrong


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bundle", type=Path, nargs="?")
    parser.add_argument("--generation", type=int)
    parser.add_argument("--version")
    parser.add_argument("--base-url")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    given = [args.bundle, args.generation, args.version, args.base_url]
    if args.check == any(x is not None for x in given):
        parser.error("give BUNDLE, --generation, --version and --base-url, or only --check")
    if not args.check and None in given:
        parser.error("BUNDLE, --generation, --version and --base-url go together")
    if args.save and not args.check:
        parser.error("--save goes with --check")
    table = release.table()
    if args.check:
        if args.save:
            try:
                args.save.mkdir(parents=True)
            except OSError as exc:
                parser.error(f"--save takes a new directory: {exc}")
        if wrong := check(table, {int(p.stem) for p in FOLDER.glob("*.json")}, args.save):
            sys.exit("\n".join(wrong))
        for entry in table:
            print(
                f"the files of the Workflows toolchain {entry['version']}, for generation {entry['epoch']}, are "
                f"published for {', '.join(entry['platforms'])}"
            )
        return
    try:
        table = add(table, make(args.bundle, args.generation, args.version, args.base_url))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    TABLE.write_text(json.dumps(table, indent=2) + "\n")


if __name__ == "__main__":
    main()
