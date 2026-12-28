"""Reproducible project assembly and portable test execution."""

from __future__ import annotations

import base64
import contextlib
import json
import re
import shlex
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .contract import LIMITS, binary, canonical, loads, sha256, validate
from .files import MissingAdapter, check_child_configs, check_path, collect, has_no_case, lock_bytes, toml, wheels, wheels_folder
from .generation import PINS, UPDATE, Generation, find, newest, numbered
from .schedule import check_schedule
from .toolchain import Toolchain, read_file, write_file

# The diagnostic that adds what a newer generation is for. The service has the same sentence.
OLDER_GENERATION = "older_generation"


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


# What `init` writes next to a project for `workflow render --policy-file`. The
# folder is never a part of the package.
GRANTS = "deployment/grants.json"
# What the author replaces in it, or deletes.
IDENTITY_PLACEHOLDER = "hive://secret/change-me"
CHANNEL_PLACEHOLDER = "change-me"

# What `validate` gives the compiler for a project that has no case yet.
_STAND_IN_SUITE = {
    "format": "limacharlie.workflow-tests",
    "version": 3,
    "suites": [{"id": "none", "name": "none", "cases": [{
        "id": "none", "name": "none", "inputs": {}, "config": {}, "clock_ms": 0, "seed": 0, "observations": [],
        "expect": {"state": "completed", "assertions": []},
    }]}],
}


def _grants(files):
    """The first grants of a project: who hears about a failed run or a waiting approval is in sight from the start"""
    grants: dict[str, Any] = {"allow_manual": True} if "manual" in toml(files["workflow.toml"]).get("triggers", []) else {}
    grants |= {
        "identity": IDENTITY_PLACEHOLDER,
        "extensions": ["ext-feedback/send_notification"],
        "monitor": {"failures": True, "approvals": True, "channel": CHANNEL_PLACEHOLDER},
    }
    return (json.dumps(grants, indent=2) + "\n").encode()


def _named(raw: bytes, name: str) -> bytes:
    """workflow.toml with the name of its folder, where that can be the name of a record

    ``policy draft`` and ``validate`` look for the rules that start a workflow of this name.
    """
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
        return raw
    return re.sub(rb'(?m)^name = "[^"\n]*"$', b'name = "%s"' % name.encode(), raw, count=1)


TEMPLATES = {"decision@1": "One decision", "activity@1": "One Python activity"}
_STARTER_FACTS = ("title", "category", "purpose", "uses", "prerequisites")


def built_in(name: str) -> str | None:
    """The ID of a built-in template, given with or without its version. None for any other"""
    return next((x for x in TEMPLATES if name in (x, x.partition("@")[0])), None)


def _service_files(starter):
    """The project files of a starter of the service. Its lock has the service's pins: lock it here instead"""
    files = {name: binary(data) for name, data in starter["files"].items() if name != "workflow.lock"}
    for name in files:
        check_path(name)
    return files


def _template(pins, name):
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


def package_generation(package: dict) -> Generation:
    """The generation that a package was built for"""
    found = find(package["manifest"])
    if found is None:
        raise ValueError(
            "the package was built for a generation of the toolchain that this version of limacharlie does not have: "
            f"{UPDATE}. If you have the latest version, the generation is no longer supported: in the project of the "
            "package, run limacharlie workflow lock --upgrade and limacharlie workflow build again"
        )
    return found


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
    package_generation(bundle)
    check_path(suite_path)
    if lock_bytes(doc, {**files, "pylock.toml": pylock}, lock) != canonical(lock):
        raise ValueError("inconsistent project and lock")
    if (
        any(
            canonical(lock[key]) != canonical(m[key])
            for key in ("adapters", "catalog", "runtime", "compiler")
        )
        or lock["children"] != m["capabilities"]["children"]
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

    The lock of a project, or its package, says for which generation of the
    toolchain it is. The toolchain of that one is installed on first use: see
    ``Toolchain``. Only :meth:`lock` changes the lock.

    Args:
        directory: The folder of the project.
        wheels_dir: The folder with the wheels of ``pylock.toml``. Without it, ``wheels`` in the project.
        tool: Use this toolchain, whatever the generation.
    """

    def __init__(
        self, directory: str | Path = ".", *, wheels_dir: str | Path | None = None, tool: Toolchain | None = None
    ):
        self.root = Path(directory)
        self.wheels = Path(wheels_dir) if wheels_dir else None
        self._given = tool
        self._tools: dict[int, Toolchain] = {}

    def _tool(self, generation: Generation) -> Toolchain:
        if self._given is not None:
            return self._given
        if generation.epoch not in self._tools:
            self._tools[generation.epoch] = Toolchain(generation)
        return self._tools[generation.epoch]

    def generation(self) -> Generation | None:
        """The generation of the lock that the project has. None without a lock

        Raises:
            ValueError: The lock is damaged, or for a generation that this version does not have.
        """
        try:
            return self._locked_for(read_file(self.root / "workflow.lock", 1 << 20))
        except FileNotFoundError:
            return None

    def _locked_for(self, raw: bytes) -> Generation:
        lock, relock = None, self._relock()
        with contextlib.suppress(ValueError):
            lock = loads(raw)
        if not isinstance(lock, dict) or not lock.keys() >= set(PINS):
            raise ValueError(
                "workflow.lock is damaged, so it does not say which generation of the toolchain the project is for: "
                f"restore it, or lock the project again for the newest with {relock} --upgrade"
            )
        found = find(lock)
        if found is None:
            # Never only "lock again": that would take a project that somebody moved to a newer one back.
            raise ValueError(
                "the project is locked for a generation of the toolchain that this version of limacharlie does not "
                f"have: {UPDATE}. If you have the latest version, the generation is no longer supported: run "
                f"{relock} --upgrade"
            )
        return found

    def templates(self, starters: Iterable[Any] = ()) -> list[dict]:
        """List the templates that ``init`` takes, with exact project hashes.

        Args:
            starters: The ``starters`` of ``Workflows.get_authoring_catalog()``.
                Without them the list has only the templates of this package.
                A starter with the name of one of those is that one.
        """
        pins = self._tool(newest()).pins
        out: list[dict] = [
            {
                "id": name,
                "source": "built-in",
                "title": title,
                "project_sha256": _template_hash(_template(pins, name)),
            }
            for name, title in TEMPLATES.items()
        ]
        for starter in starters:
            if not built_in(starter["name"]):
                facts = {k: starter[k] for k in _STARTER_FACTS if starter.get(k)}
                digest = _template_hash(_service_files(starter))
                out.append({"id": starter["name"], "source": "service", **facts, "project_sha256": digest})
        return out

    def init(
        self, *, template: str = "decision@1", template_sha256: str | None = None, starters: Iterable[Any] = ()
    ) -> None:
        """Create a new synthetic project after checking the optional template pin.

        Its ``deployment/grants.json`` is a start for the policy. A message goes to
        a feedback channel when a run fails, once ``identity`` and
        ``monitor.channel`` in it name yours. It is not a part of the package.

        Args:
            template: An ID of :meth:`templates`.
            template_sha256: The ``project_sha256`` that the template must have.
            starters: As in :meth:`templates`. Needed only for a template of the service.
        """
        pins = self._tool(newest()).pins
        if name := built_in(template):
            files = _template(pins, name)
        else:
            files = next((_service_files(s) for s in starters if s["name"] == template), None)
            if files is None:
                raise ValueError("unknown template: see limacharlie workflow template list")
            if "workflow.toml" not in files:
                raise ValueError(f"the template {template} of the service has no workflow.toml: it is not a project")
            runtime = pins["runtime"]["id"]
            if toml(files["workflow.toml"]).get("runtime") != runtime:
                raise ValueError(
                    f"this template is for another runtime than the {runtime} of this limacharlie: upgrade limacharlie"
                )
        if template_sha256 is not None and template_sha256 != _template_hash(files):
            raise ValueError("template digest mismatch")
        made = []
        for parent in self.root.absolute().parents:
            if parent.exists():
                break
            made.append(parent)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
        try:
            for name, raw in files.items():
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                write_file(path, _named(raw, self.root.name) if name == "workflow.toml" else raw)
            (self.root / GRANTS).parent.mkdir()
            write_file(self.root / GRANTS, _grants(files))
            self.stubs(self.root / "workflow_types.pyi", locked=False)
        except BaseException:
            # A template that does not fit this version leaves nothing behind.
            shutil.rmtree(self.root, ignore_errors=True)
            with contextlib.suppress(OSError):
                for parent in made:
                    parent.rmdir()  # only an empty folder: another may have come meanwhile
            raise

    def _files(self, generation: Generation | None = None, check_suite=True):
        """The checked files of the project, with a lock for ``generation``. Without one, its own must be right"""
        locked = generation is None
        doc, files = collect(self.root, locked=locked, check_suite=check_suite)
        check_schedule(doc, files)
        if generation is None:
            generation = self._locked_for(files["workflow.lock"])
        try:
            lock = lock_bytes(doc, files, self._tool(generation).pins, self._relock())
        except MissingAdapter as exc:
            raise ValueError(f"{exc}. {generation.advice}" if generation.advice else str(exc)) from None
        if locked and files["workflow.lock"] != lock:
            raise ValueError(f"workflow.lock does not match the project and its toolchain: run {self._relock()}")
        dependencies = wheels(files["pylock.toml"], files["pyproject.toml"], doc["target"], wheels_folder(self.root, self.wheels))
        files["workflow.lock"] = lock
        return generation, doc, files, dependencies

    def _relock(self) -> str:
        """The command that locks this project again"""
        command = ["limacharlie", "workflow", "lock", "--project", str(self.root)]
        if self.wheels is not None:
            command += ["--wheels-dir", str(self.wheels)]
        return shlex.join(command)

    def lock(self, *, upgrade: bool = False, generation: int | None = None) -> dict:
        """Freeze the explicit toolchain and verify the existing offline Python resolution

        A project keeps the generation of the lock that it has. A new one gets
        the newest. The suite may have no case yet: the first run of a test
        writes one. A build and a publication refuse such a suite.

        Args:
            upgrade: Move the project to the newest generation of this version.
            generation: Move the project to this one, also back.

        Raises:
            ValueError: The project cannot be locked, or ``tool`` is of another generation.
        """
        if upgrade and generation is not None:
            raise ValueError("give upgrade or a generation, not both")
        if generation is not None:
            chosen = numbered(generation)
        elif upgrade:
            chosen = newest()
        else:
            chosen = self.generation() or self._given and find(self._given.pins) or newest()
        if self._given is not None and not chosen.has(self._given.pins):
            raise ValueError(f"the lock would be for generation {chosen.epoch}, and the given tool is of another one")
        _, doc, files, _ = self._files(chosen, check_suite=False)
        suite = loads(files[doc["suite"]])
        if not has_no_case(suite):
            validate("Suite", suite)
        check_child_configs(doc.get("children", {}), files)
        write_file(self.root / "workflow.lock", files["workflow.lock"])
        return loads(files["workflow.lock"])

    def vendor(self, out: Path) -> list[str]:
        """Copy only verified locked wheels to a new offline store"""
        *_, dependencies = self._files()
        out.mkdir(parents=True, exist_ok=False, mode=0o700)
        for name, data in dependencies.items():
            write_file(out / name, data)
        return list(dependencies)

    def _compile(self, command, suite=None):
        generation, doc, files, _ = self._files(check_suite=suite is None)
        fields: dict[str, Any] = {} if suite is None else {"suite": suite}
        result = self._tool(generation).run(
            command, files={name: base64.b64encode(b).decode() for name, b in files.items()}, **fields
        )
        if suite is not None:
            files[doc["suite"]] = canonical(suite)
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
        elif generation.advice:
            result["diagnostics"].append(
                {"code": OLDER_GENERATION, "severity": "warning", "message": generation.advice}
            )
        return result

    def validate(self) -> dict:
        """Check a locked project and preserve source diagnostics

        With a suite that has no case yet, the flow is checked all the same.
        What is left to say then is that a build needs a case.
        """
        doc, files = collect(self.root, locked=True, check_suite=False)
        result = self._validate(doc, files)
        if refused := self._refused_wheels(files):
            result["ok"] = False
            result["diagnostics"].append({"code": "invalid_wheel", "severity": "error", "message": refused})
        return result

    def _refused_wheels(self, files: dict[str, bytes]) -> str | None:
        """Why the build would refuse a wheel that the lock pins. The builder of generation 6 has other rules"""
        generation, folder = self.generation(), wheels_folder(self.root, self.wheels)
        if generation is None or generation.epoch < 7 or folder is None:
            return None
        from .dependencies import check_wheels

        names = [package["wheels"][0]["name"] for package in toml(files["pylock.toml"]).get("packages", [])]
        return check_wheels(folder, names, [name for name in files if name.endswith(".py")])

    def _validate(self, doc, files) -> dict:
        if not has_no_case(loads(files[doc["suite"]])):
            return self._compile("validate")
        # The compiler takes no suite without a case. Of this one only the flow and the files count:
        # nobody wrote the case, so nothing that is wrong with it is for the user.
        checked = self._compile("build", _STAND_IN_SUITE)
        found = [
            d for d in checked["diagnostics"]
            if d["code"] != "invalid_suite" and not (d.get("pointer") or "").startswith("/suites")
        ]
        if not any(d["severity"] == "error" for d in found):
            found = [d for d in found if d["code"] != OLDER_GENERATION]
            found.append({
                "code": "no_case", "severity": "error",
                "message": f"The flow compiles, but {doc['suite']} has no case yet, and a build needs one.",
                "hint": "Run the flow in a pytest test, and save that run there with write_case.",
            })
        return {"ok": False, "diagnostics": found}

    def build(self, out: Path | None = None, *, suite: dict | None = None) -> dict:
        """Compile and optionally write a canonical Bundle document

        With ``suite`` the package holds that suite in place of the saved one,
        which may then be out of date: for a local run, not for a publication.
        """
        if suite is not None:
            validate("Suite", suite)
        result = self._compile("build", suite)
        if out is not None and result["ok"]:
            write_file(out, canonical(result["package"]))
        return result

    def digest(self, package: dict) -> str:
        """Obtain a verified package identity from workflow-tool"""
        unpack(package)
        tool = self._tool(package_generation(package))
        if not tool.run("validate", package=package)["ok"]:
            raise ValueError("package refused")
        response = tool.run("digest", manifest=package["manifest"])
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
        report = self._tool(package_generation(package)).run(command, package=package, **fields)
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
        generation = package_generation(package)
        if candidate is not None:
            unpack(candidate)
            fields["candidate"] = candidate
            # The tool of a generation opens the packages of the older ones too, and answers as their own does.
            generation = max(generation, package_generation(candidate), key=lambda g: g.epoch)
        result = self._tool(generation).run("replay", package=package, evidence=evidence, **fields)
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

        generation, doc, files, _ = self._files(None if locked else self.generation() or newest(), check_suite=False)
        if not has_no_case(suite := loads(files[doc["suite"]])):
            validate("Suite", suite)
        write_file(out, generate(doc, files, generation).encode())
