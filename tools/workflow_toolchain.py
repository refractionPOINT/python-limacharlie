"""Fill limacharlie/workflow/toolchain.json when the Workflows toolchain is released.

    python tools/workflow_toolchain.py BUNDLE --version 1.2.3 --base-url https://HOST/PATH/1.2.3

BUNDLE is the directory that the engine's packaging script wrote: for each
platform the executable ``workflow-tool-PLATFORM`` and its manifest
``workflow-tool-PLATFORM.json``. Publish exactly these files under the base URL,
at names that never change content, and run this from a checkout of the SDK
version that ships the table. It refuses files that this SDK would refuse to
install, and changes nothing then. Nothing is uploaded or downloaded.

``--clear`` empties the table: do that when the compiler or the catalog of the
SDK moves before the matching toolchain is published.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from limacharlie.workflow import toolchain  # noqa: E402
from limacharlie.workflow.contract import canonical, loads, sha256  # noqa: E402

TABLE = ROOT / "limacharlie/workflow/toolchain.json"
PLATFORMS = ("darwin-amd64", "darwin-arm64", "linux-amd64", "linux-arm64")
EMPTY = {"version": "", "compiler_sha256": "", "catalog_sha256": "", "platforms": {}}


def make(bundle: Path, version: str, base_url: str) -> dict:
    """The table for a bundle, or ValueError when this SDK would refuse one of its files"""
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}", version):
        raise ValueError("--version must be a release name such as 1.2.3")
    base_url = base_url.rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9.-]+(/[A-Za-z0-9._~+-]+)*", base_url):
        raise ValueError("--base-url must be a plain https URL")
    platforms, pins = {}, set()
    for platform in PLATFORMS:
        name = f"workflow-tool-{platform}"
        raw = toolchain.read_file(bundle / f"{name}.json", 1 << 20)
        manifest = loads(raw)
        if canonical(manifest) != raw:
            raise ValueError(f"{name}.json is not canonical JSON")
        toolchain._check_manifest(manifest, platform)
        binary = toolchain._check_tool(manifest, bundle / name)
        pins.add(canonical(manifest["pins"]))
        platforms[platform] = {
            "manifest": {"url": f"{base_url}/{name}.json", "size": len(raw), "sha256": sha256(raw)},
            "binary": {"url": f"{base_url}/{name}", "size": len(binary)},
        }
    if len(pins) != 1:
        raise ValueError("the platforms do not have the same pins")
    return {
        "version": version,
        "compiler_sha256": toolchain.COMPILER["blob"]["sha256"],
        "catalog_sha256": toolchain.catalog_blob()["sha256"],
        "platforms": platforms,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bundle", type=Path, nargs="?")
    parser.add_argument("--version")
    parser.add_argument("--base-url")
    parser.add_argument("--clear", action="store_true")
    args = parser.parse_args()
    given = [args.bundle, args.version, args.base_url]
    if args.clear if any(given) else not args.clear:
        parser.error("give BUNDLE, --version and --base-url, or only --clear")
    if not args.clear and not all(given):
        parser.error("BUNDLE, --version and --base-url go together")
    try:
        table = EMPTY if args.clear else make(args.bundle, args.version, args.base_url)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    TABLE.write_text(json.dumps(table, indent=2) + "\n")


if __name__ == "__main__":
    main()
