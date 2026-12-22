"""Reproducible project assembly and portable test execution."""

from __future__ import annotations

import base64
import contextlib
import re
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .contract import LIMITS, binary, canonical, loads, sha256, validate
from .files import check_child_configs, check_path, collect, lock_bytes, toml, wheels
from .toolchain import COMPILER, Toolchain, catalog_blob, write_file


def _step_name(at: Any) -> str:
    """Name a recorded step without its item keys, which are digests"""
    validate("Occurrence", at)
    scope = "".join(item["scope"] + "/" for item in at["path"])
    return f"{scope}{at['step_id']}" + (f" attempt {at['attempt']}" if at["attempt"] > 1 else "")


def _omitted(items: Any) -> str:
    """Describe the values that an evidence export leaves out"""
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("invalid evidence export: omitted")
    names = []
    for item in items:
        kind, reason, size = item.get("kind"), item.get("reason"), item.get("bytes")
        if not all(isinstance(x, str) and re.fullmatch("[a-z_]{1,64}", x) for x in (kind, reason)):
            raise ValueError("invalid evidence export: omitted")
        where = f"{_step_name(item['at'])} {kind}" if item.get("at") is not None else kind
        names.append(f"{where} ({reason}{f', {size} bytes' if type(size) is int else ''})")
    more = [f"and {len(names) - 20} more"] if len(names) > 20 else []
    return ", ".join(names[:20] + more)


def _exported(export: dict) -> tuple[Any, list[str]]:
    """Open an evidence export: its evidence, and the steps with a recorded activity output.

    The export may have keys that this version does not know.
    """
    omitted = _omitted(export.get("omitted") or [])
    if export.get("incomplete") is not False or omitted:
        detail = f": it has no value for {omitted}" if omitted else ""
        raise ValueError(f"incomplete evidence export{detail}")
    outputs = export.get("activity_outputs") or []
    if not isinstance(outputs, list) or not all(isinstance(item, dict) for item in outputs):
        raise ValueError("invalid evidence export: activity_outputs")
    return export["evidence"], [_step_name(item.get("at")) for item in outputs]


def _starter(pins):
    def schema(fields):
        return canonical(
            {"type": "object", "required": list(fields), "properties": fields, "additionalProperties": False}
        )

    cases = []
    for flag, label in [(True, "then"), (False, "else")]:
        cases.append(
            {
                "id": label,
                "name": label,
                "inputs": {"flag": flag},
                "config": {},
                "seed": 7,
                "clock_ms": 10,
                "observations": [],
                "expect": {
                    "state": "completed",
                    "assertions": [
                        {
                            "kind": "branch",
                            "at": {"step_id": "respond", "path": [], "attempt": 1},
                            "equals": label,
                        },
                        {"kind": "output", "equals": {"flag": flag}},
                        {"kind": "intent_count", "equals": 0},
                    ],
                },
            }
        )
    suite = {
        "format": "limacharlie.workflow-tests",
        "version": 3,
        "suites": [{"id": "decision", "name": "Branch coverage", "cases": cases}],
    }
    return {
        "workflow.toml": f"""format = 1
name = "decision"
entry = "flow:decide"
include = ["flow.py", "schemas/*.json"]
inputs = "schemas/event.json"
outputs = "schemas/event.json"
config = "schemas/config.json"
suite = "tests/workflow.json"
runtime = {canonical(pins["runtime"]["id"]).decode()}
target = {canonical(pins["target"]).decode()}
triggers = ["manual"]
""".encode(),
        "flow.py": b"""from limacharlie.workflow import Flow, workflow
from workflow_types import Inputs


@workflow
async def decide(w: Flow, event: Inputs) -> Inputs:
    if w.branch("respond", event["flag"]):
        w.value("review", True)
    else:
        w.value("skip", False)
    return event
""",
        "schemas/event.json": schema({"flag": {"type": "boolean"}}),
        "schemas/config.json": schema({}),
        "tests/workflow.json": canonical(suite),
        "pyproject.toml": b'[project]\nname = "decision"\nversion = "1.0.0"\ndependencies = []\n',
        "pylock.toml": b'lock-version = "1.0"\npackages = []\n',
    }


TEMPLATES = ("decision@1", "activity@1")


def _template(pins, name):
    if name not in TEMPLATES:
        raise ValueError("unknown built-in template")
    files = _starter(pins)
    if name == "activity@1":
        files["workflow.toml"] = (
            files["workflow.toml"].replace(b'"flow.py",', b'"flow.py", "decisions/*.py",')
            + b"""
[activities.classify]
entry = "decisions.classify:activity"
inputs = "schemas/event.json"
outputs = "schemas/event.json"
reads = []
timeout_seconds = 5
class = "small"
"""
        )
        files["flow.py"] = (
            files["flow.py"]
            .replace(
                b"from limacharlie.workflow import Flow, workflow\nfrom workflow_types import Inputs",
                b"from limacharlie.workflow import workflow\nfrom workflow_types import Inputs, ProjectFlow as Flow",
            )
            .replace(
                b"    return event",
                b'    answer = await w.activity("classify", "classify", event)\n    return answer',
            )
        )
        files["decisions/classify.py"] = b"""def classify(flag: bool) -> dict[str, bool]:
    return {"flag": flag}


def activity(ctx, inputs):
    return classify(inputs["flag"])
"""
        files["tests/test_classify.py"] = b"""from decisions.classify import classify


def test_decision():
    assert classify(True) == {"flag": True}
    assert classify(False) == {"flag": False}
"""
    return files


def _template_hash(files):
    return sha256(canonical({k: sha256(v) for k, v in files.items()}))


def _source(manifest):
    paths = {}
    seen = set()
    total = 0
    previous = ""
    if len(manifest["source"]) > LIMITS["source_files"]:
        raise ValueError("source file limit exceeded")
    for item in manifest["source"]:
        name = item["path"]
        check_path(name)
        total += item["blob"]["size"]
        if name <= previous or name.casefold() in seen or total > LIMITS["source_bytes"]:
            raise ValueError("invalid source index order, size or collision")
        seen.add(name.casefold())
        previous = name
        paths[name] = item["blob"]
    if (
        not {"workflow.toml", "pyproject.toml"} <= paths.keys()
        or {"pylock.toml", "workflow.lock"} & paths.keys()
    ):
        raise ValueError("invalid source tree")
    return paths


def unpack(bundle: dict) -> tuple[dict[str, bytes], dict, bytes]:
    """Check the exact package closure without interpreting any operations"""
    validate("Bundle", bundle)
    m = bundle["manifest"]
    refs = _source(m)
    data = {}
    if (
        len(bundle["blobs"]) > LIMITS["source_files"] + 6
        or sum(map(len, bundle["blobs"].values())) > 56 << 20
    ):
        raise ValueError("oversize package")

    def get(blob, limit):
        key = blob["sha256"]
        if key not in bundle["blobs"] or blob["size"] > limit:
            raise ValueError("missing or oversized blob")
        if key not in data:
            data[key] = binary(bundle["blobs"][key])
            if sha256(data[key]) != key:
                raise ValueError("blob digest mismatch")
        if len(data[key]) != blob["size"]:
            raise ValueError("blob length mismatch")
        return data[key]

    files = {name: get(ref, LIMITS["source_bytes"]) for name, ref in refs.items()}
    for raw in files.values():
        raw.decode()
    lock = loads(get(m["lock"], 1 << 20))
    validate("Lock", lock)
    pylock = get(lock["pylock"], 1 << 20)
    doc = toml(files["workflow.toml"])
    suite_path = doc.get("suite")
    if (
        type(doc.get("format")) is not int
        or doc["format"] != 1
        or not isinstance(suite_path, str)
        or suite_path in refs
        or not suite_path.endswith(".json")
    ):
        raise ValueError("invalid project")
    if lock["compiler"] != COMPILER:
        raise ValueError(
            "the package was built with another version of the toolchain than the one of this limacharlie: "
            "in its project, run limacharlie workflow lock and limacharlie workflow build again"
        )
    check_path(suite_path)
    if lock_bytes(doc, {**files, "pylock.toml": pylock}, lock) != canonical(lock):
        raise ValueError("inconsistent project and lock")
    if (
        any(
            canonical(lock[key]) != canonical(m[key])
            for key in ("adapters", "catalog", "runtime", "compiler")
        )
        or lock["children"] != m["capabilities"]["children"]
        or m["catalog"] != catalog_blob()
        or lock["dependency_spec_sha256"] != sha256(files["pyproject.toml"])
    ):
        raise ValueError("mismatched package lock")
    tree = canonical(m["source"])
    for activity in m["activities"].values():
        if get(activity["code"], LIMITS["source_bytes"]) != tree:
            raise ValueError("mismatched activity source tree")
    for field, model in [("plan", "Plan"), ("source_map", "SourceMap"), ("suite", "Suite")]:
        value = loads(get(m[field], LIMITS[field + "_bytes"]))
        validate(model, value)
        if field != "suite" and canonical(value) != data[m[field]["sha256"]]:
            raise ValueError("noncanonical generated document")
        if field == "source_map" and value["plan_sha256"] != m["plan"]["sha256"]:
            raise ValueError("source map references a different plan")
    if data.keys() != bundle["blobs"].keys():
        raise ValueError("unreferenced package data")
    return data, lock, tree


def junit(report: dict) -> bytes:
    """Write only case identifiers and verdicts, excluding inputs, outputs and diagnostics text"""
    cases = report.get("reports", [])
    failed = [case for case in cases if not case["passed"]]
    error = int(not report["ok"] and not failed)
    root = ET.Element(
        "testsuite",
        name="workflow",
        tests=str(len(cases) + error),
        failures=str(len(failed)),
        errors=str(error),
    )
    for case in cases:
        element = ET.SubElement(root, "testcase", classname=case["suite_id"], name=case["case_id"])
        if not case["passed"]:
            undecided = case["state"] == "not_decided"
            why = "Not decided locally: the case calls a child workflow" if undecided else "Workflow assertions failed"
            ET.SubElement(element, "failure", message=why)
    if error:
        ET.SubElement(ET.SubElement(root, "testcase", name="harness"), "error", message="Workflow refused")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


class WorkflowProject:
    """Build and test a project with no account, import or live fallback

    The toolchain is installed on first use: see ``Toolchain``.
    """

    def __init__(self, directory: str | Path = ".", *, wheels_dir: str | Path | None = None):
        self.root = Path(directory)
        self.wheels = Path(wheels_dir) if wheels_dir else None
        self.tool = Toolchain()

    def templates(self) -> list[dict]:
        """List built-in templates for the installed runtime with exact project hashes"""
        return [
            {"id": name, "project_sha256": _template_hash(_template(self.tool.pins, name))}
            for name in TEMPLATES
        ]

    def init(self, *, template: str = "decision@1", template_sha256: str | None = None) -> None:
        """Create a new synthetic project after checking the optional template pin"""
        files = _template(self.tool.pins, template)
        if template_sha256 is not None and template_sha256 != _template_hash(files):
            raise ValueError("template digest mismatch")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
        for name, raw in files.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            write_file(path, raw)
        self.stubs(self.root / "workflow_types.pyi", locked=False)

    def _files(self, locked=True):
        doc, files = collect(self.root, locked=locked)
        lock = lock_bytes(doc, files, self.tool.pins, self._relock())
        if locked and files["workflow.lock"] != lock:
            raise ValueError(self._stale_lock(files["workflow.lock"], loads(lock)))
        dependencies = wheels(files["pylock.toml"], files["pyproject.toml"], doc["target"], self.wheels)
        files["workflow.lock"] = lock
        return doc, files, dependencies

    def _relock(self) -> str:
        """The command that locks this project again"""
        command = ["limacharlie", "workflow", "lock", "--project", str(self.root)]
        if self.wheels is not None:
            command += ["--wheels-dir", str(self.wheels)]
        return shlex.join(command)

    def _stale_lock(self, raw: bytes, lock: dict) -> str:
        """Say why the lock does not match, and the command that makes it match"""
        why = "workflow.lock does not match the project and installed pins"
        with contextlib.suppress(ValueError, TypeError, KeyError):
            old = loads(raw)
            if any(canonical(old[k]) != canonical(lock[k]) for k in ("compiler", "catalog", "runtime")):
                why = "the project was locked with another version of the toolchain than the one of this limacharlie"
        return f"{why}: run {self._relock()}"

    def lock(self) -> dict:
        """Freeze the explicit toolchain and verify the existing offline Python resolution"""
        doc, files, _ = self._files(locked=False)
        check_child_configs(doc.get("children", {}), files)
        write_file(self.root / "workflow.lock", files["workflow.lock"])
        return loads(files["workflow.lock"])

    def vendor(self, out: Path) -> list[str]:
        """Copy only verified locked wheels to a new offline store"""
        _, _, dependencies = self._files()
        out.mkdir(parents=True, exist_ok=False, mode=0o700)
        for name, data in dependencies.items():
            write_file(out / name, data)
        return list(dependencies)

    def _compile(self, command):
        doc, files, _ = self._files()
        result = self.tool.run(
            command, files={name: base64.b64encode(b).decode() for name, b in files.items()}
        )
        if result["ok"]:
            package = result.get("package")
            if not isinstance(package, dict):
                raise ValueError("compiler returned no package")
            data, lock, _ = unpack(package)
            m = package["manifest"]
            expected = {name: data[ref["sha256"]] for name, ref in _source(m).items()}
            expected.update(
                {
                    "workflow.lock": data[m["lock"]["sha256"]],
                    "pylock.toml": data[lock["pylock"]["sha256"]],
                    doc["suite"]: data[m["suite"]["sha256"]],
                }
            )
            if (
                expected != files
                or result.get("artifact_sha256") != sha256(canonical(m))
                or any(canonical(result.get(k)) != data[m[k]["sha256"]] for k in ("source_map", "plan"))
            ):
                raise ValueError("compiler returned inconsistent package")
        return result

    def validate(self) -> dict:
        """Check a locked project and preserve source diagnostics"""
        return self._compile("validate")

    def build(self, out: Path | None = None) -> dict:
        """Compile and optionally write a canonical Bundle document"""
        result = self._compile("build")
        if out is not None and result["ok"]:
            write_file(out, canonical(result["package"]))
        return result

    def digest(self, package: dict) -> str:
        """Obtain a verified package identity from workflow-tool"""
        unpack(package)
        if not self.tool.run("validate", package=package)["ok"]:
            raise ValueError("package refused")
        response = self.tool.run("digest", manifest=package["manifest"])
        if response.get("artifact_sha256") != sha256(canonical(package["manifest"])):
            raise ValueError("artifact digest mismatch")
        return response["artifact_sha256"]

    def test(self, package: dict, *, case: str | None = None, junit_path: Path | None = None) -> dict:
        """Run the packaged suite or a diagnostic subset and retain every report"""
        return self._evaluate("test", package, case, None, junit_path)

    def simulate(self, package: dict, *, suite: dict | None = None, case: str | None = None) -> dict:
        """Evaluate optional working fixtures without changing the package"""
        return self._evaluate("simulate", package, case, suite, None)

    def _evaluate(self, command, package, case, suite, junit_path):
        data, _, _ = unpack(package)
        m = package["manifest"]
        fields: dict[str, Any] = {}
        if suite is None:
            suite = loads(data[m["suite"]["sha256"]])
        else:
            validate("Suite", suite)
            fields["suite"] = suite
        expected = [s["id"] + "/" + t["id"] for s in suite["suites"] for t in s["cases"]]
        if case is not None:
            if case not in expected:
                raise ValueError("unknown suite/case")
            fields["case"] = case
            expected = [case]
        report = self.tool.run(command, package=package, **fields)
        if report["ok"]:
            cases = report.get("reports", [])
            if (
                not cases
                or [t["suite_id"] + "/" + t["case_id"] for t in cases] != expected
                or any(not t["passed"] for t in cases)
                or report.get("artifact_sha256") != sha256(canonical(m))
            ):
                raise ValueError("incomplete workflow-tool suite result")
        if junit_path is not None:
            write_file(junit_path, junit(report))
        return report

    def replay(self, package: dict, evidence: dict, *, candidate: dict | None = None) -> dict:
        """Compare exported evidence against the baseline and an optional candidate.

        Takes the export as downloaded, or only its ``evidence``. A replay runs
        the code again: a recorded activity output is never used in place of
        the activity. The local tool cannot run activities, so when the replay
        of such a run fails, ``recorded_activities`` in the result names the
        steps whose output the export holds, and a diagnostic points to the
        hosted replay (``limacharlie workflow run replay``).

        Raises:
            ValueError: The export is invalid, does not match the package, or
                is incomplete. The message names the steps whose value the
                export leaves out (the first 20), and why.
        """
        unpack(package)
        activities: list[str] = []
        if isinstance(evidence, dict) and "evidence" in evidence:
            evidence, activities = _exported(evidence)
        validate("Evidence", evidence)
        if evidence["artifact_sha256"] != sha256(canonical(package["manifest"])):
            raise ValueError("evidence does not match baseline artifact")
        fields: dict[str, Any] = {}
        if candidate is not None:
            unpack(candidate)
            fields["candidate"] = candidate
        result = self.tool.run("replay", package=package, evidence=evidence, **fields)
        if result["ok"] and result.get("comparison", {}).get("state") not in {"matched", "different"}:
            result["ok"] = False
        if not result["ok"] and activities:
            result["recorded_activities"] = activities
            result["diagnostics"] = [
                *result["diagnostics"],
                {
                    "code": "activity_replay_unavailable",
                    "severity": "error",
                    "message": "This run used activities, which the local replay cannot run.",
                    "hint": "Replay it in its region: limacharlie workflow run replay --run-id ID --idempotency-key KEY",
                },
            ]
        return result

    def stubs(self, out: Path, *, locked=True) -> None:
        """Generate editor hints from project schemas and declared catalog aliases"""
        from .stubs import generate

        doc, files, _ = self._files(locked)
        write_file(out, generate(doc, files).encode())
