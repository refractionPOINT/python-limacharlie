"""Lock the Workflows example and the test projects again for a new toolchain.

    python tools/workflow_relock.py BUNDLE

BUNDLE is the directory with the published files of the toolchain, as for
workflow_toolchain.py. Run it on Linux amd64 with CPython 3.13. It writes
``tests/native/workflow-tool.json``, the ``workflow.lock`` of the example that
the skill ships and of the projects in ``tests/unit/fixtures/workflows``, and the
packages that are built from them. The project ``package`` there is left alone: it
is a fixed example of a digest, which other SDKs share.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FIXTURES = ROOT / "tests/unit/fixtures/workflows"


def relock(bundle: Path, work: Path) -> None:
    # The toolchain is installed under HOME, which is read when it is imported.
    os.environ["HOME"] = str(work)
    from limacharlie.workflow import Toolchain, WorkflowProject
    from limacharlie.workflow.contract import canonical, loads, sha256

    def digest(package: dict) -> str:
        return sha256(canonical(package["manifest"]))

    def build(project: WorkflowProject, name: str) -> tuple[str, str]:
        """Write the package of a project, and return the digests of the old one and the new one"""
        project.lock()
        result = project.build()
        if not result["ok"]:
            raise SystemExit(f"{name} does not build: {result['diagnostics']}")
        path = FIXTURES / f"{name}.json"
        before = path.read_bytes()
        old, new = digest(loads(before)), digest(result["package"])
        path.write_bytes(canonical(result["package"]) + (b"\n" if before.endswith(b"\n") else b""))
        print(f"{name}: {old} -> {new}")
        return old, new

    manifest = bundle / "workflow-tool-linux-amd64.json"
    raw = manifest.read_bytes()
    Toolchain.install(manifest.with_suffix(""), manifest, sha256(raw), Path(sys.executable).resolve())
    (ROOT / "tests/native/workflow-tool.json").write_bytes(raw)
    WorkflowProject(ROOT / "limacharlie/workflow/skill/examples/keyed-scoring").lock()

    first = WorkflowProject(work / "decision")
    first.init()
    _, artifact = build(first, "decision")
    # The project enrich names its child, owner, by the digest of its package.
    old, new = build(WorkflowProject(FIXTURES / "owner"), "owner")
    child = FIXTURES / "enrich/workflow.toml"
    text = child.read_text()
    if old not in text:
        raise SystemExit(f"{child} does not name {old}, the digest of the package owner.json: restore both files from git")
    child.write_text(text.replace(old, new))
    for root in sorted(FIXTURES.iterdir()):
        if root.is_dir() and root.name not in ("owner", "package"):
            build(WorkflowProject(root), root.name)
    print(f"Set ARTIFACT in tests/unit/test_workflow_project.py to {artifact}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    with tempfile.TemporaryDirectory() as directory:
        relock(Path(sys.argv[1]).absolute(), Path(directory))
