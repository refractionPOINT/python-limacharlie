"""Run a project's flow locally: the Go simulator drives, Python answers.

The plan runs in the same deterministic simulator as the regional build
(``workflow-tool``), so behaviour cannot drift between a laptop and the build.
Every activity, read, effect, approval, signal and table operation is sent
back over stdio to this process and answered here: activities run in-process
(coverage and monkeypatching work), the rest comes from :class:`Fakes`.
"""

from __future__ import annotations

import copy
import importlib
import sys
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..contract import canonical, loads, validate
from ..diagnostics import render as render_diagnostics
from ..tables import TableInvalid
from .fakes import DEFAULT_CLOCK_MS, Fakes, Fault

LOCAL_SUITE = "local"
LOCAL_CASE = "run"
_SEED = 1


class WorkflowTestError(AssertionError):
    """The local run could not complete as a test (compile error, tool failure)"""


class UnfakedCall(WorkflowTestError):
    """A read, effect or approval had no fake. Local runs never reach the network."""

    def __init__(self, kind: str, name: str, step_id: str):
        super().__init__(
            f"step {step_id!r}: {kind} {name!r} has no fake; set fakes.{kind}s[{name!r}]"
        )
        self.kind = kind
        self.name = name
        self.step_id = step_id


class ActivityContext:
    """The broker context passed to an activity running in-process"""

    def __init__(self, session: "_Session", message: dict[str, Any]):
        self.clock = message["now_ms"]
        import random

        self.random = random.Random(message.get("seed", _SEED))
        self._session = session
        self._message = message
        self.logs: list[dict[str, Any]] = []

    def read(self, alias: str, args: dict[str, Any], *, key: str) -> Any:
        """Answer a declared read from ``fakes.reads[alias]``"""
        return self._session.activity_read(self._message, alias, args, key)

    def log(self, level: str, message: str, fields: dict[str, Any] | None = None) -> None:
        """Keep a private diagnostic in the run (never uploaded)"""
        self.logs.append({"level": level, "message": message, "fields": fields or {}})
        self._session.logs.append({"step_id": self._message["at"]["step_id"], **self.logs[-1]})


class Step:
    """One step occurrence from the simulator's report"""

    def __init__(self, trace: dict[str, Any], attempts: int):
        self.trace = trace
        self.at = trace["at"]
        self.state = trace["state"]
        self.reason = trace.get("reason")
        self.branch = trace.get("branch")
        self.output = trace.get("output")
        self.intent = trace.get("intent")
        self.receipt = trace.get("receipt")
        self.clock_ms = trace["clock_ms"]
        self.attempts = attempts

    def __repr__(self) -> str:
        return f"Step({self.at['step_id']!r}, state={self.state!r}, attempts={self.attempts})"


class Run:
    """The outcome of one local run"""

    def __init__(self, response, case, calls, failures, logs, effects, start_ms, tables_seed):
        self.response = response
        self.diagnostics = response.get("diagnostics", [])
        reports = response.get("reports") or []
        self.report = reports[0] if reports else None
        self.state = self.report["state"] if self.report else "failed"
        self.output = self.report.get("output") if self.report else None
        self.steps = [s for s in (self.report or {}).get("steps", [])]
        self.calls = calls
        self.failures = failures
        self.logs = logs
        self.effects = effects
        self.intents = [s["intent"] for s in self.steps if s.get("intent") is not None]
        self._case = case
        self._start_ms = start_ms
        self._tables_seed = tables_seed

    def __repr__(self) -> str:
        text = f"Run(state={self.state!r}, steps={len(self.steps)})"
        for step_id, tb in self.failures:
            text += f"\n--- activity {step_id!r} raised ---\n{tb}"
        return text

    def step(self, step_id: str, *, attempt: int | None = None, path: list | None = None) -> Step:
        """Return a step's last attempt (or the given one) in the root scope or ``path``"""
        matches = [
            s
            for s in self.steps
            if s["at"]["step_id"] == step_id and (path is None or s["at"]["path"] == path)
        ]
        if not matches:
            raise KeyError(f"step {step_id!r} did not run")
        attempts = max(s["at"]["attempt"] for s in matches)
        if attempt is not None:
            matches = [s for s in matches if s["at"]["attempt"] == attempt]
            if not matches:
                raise KeyError(f"step {step_id!r} has no attempt {attempt}")
        return Step(matches[-1], attempts)

    def to_case(self, ref: str, *, name: str | None = None) -> dict[str, Any]:
        """Serialize this run as a v3 suite case to promote into the build gate.

        Args:
            ref: ``suite_id/case_id``.
            name: Human case name, defaulting to the case ID.

        Returns:
            dict: ``{"suite_id", "case"}``. Activities are not recorded: the
            regional build runs them in its sandbox.
        """
        suite_id, sep, case_id = ref.partition("/")
        if not sep:
            raise ValueError("expected suite_id/case_id")
        validate("id", suite_id)
        validate("id", case_id)
        case = copy.deepcopy(self._case)
        case["id"] = case_id
        case["name"] = name or case_id
        observations = list(case.get("observations", []))
        assertions = []
        for call in self.calls:
            kind = call["call"]
            offset = max(0, call["now_ms"] - self._start_ms)
            result = call.get("result")
            if kind in ("read", "effect", "approval") and result is not None:
                o = {
                    "kind": kind,
                    "at": call["at"],
                    "offset_ms": offset,
                    "op": call["op"],
                    "request": call["request"],
                    "result": result,
                }
                if call.get("key"):
                    o["key"] = call["key"]
                observations.append(o)
                if kind == "effect":
                    assertions.append({"kind": "intent", "at": call["at"], "equals": call["request"]})
            elif kind == "signal" and result is not None and result["status"] == "ok":
                observations.append(
                    {
                        "kind": "signal",
                        "at": call["at"],
                        "offset_ms": max(offset, call.get("at_ms", call["now_ms"]) - self._start_ms),
                        "op": call["name"],
                        "key": call["name"],
                        "result": result,
                    }
                )
            elif kind in ("table_read", "table_write") and call.get("fault"):
                observations.append(
                    {"kind": "table_fault", "at": call["at"], "offset_ms": offset, "op": kind, "result": result}
                )
        observations.sort(key=lambda o: o["offset_ms"])
        case["observations"] = observations
        if self._tables_seed:
            case["tables"] = self._tables_seed
        if self.output is not None:
            assertions.append({"kind": "output", "equals": self.output})
        assertions.append({"kind": "intent_count", "equals": len(self.intents)})
        case["expect"] = {"state": self.state, "assertions": assertions}
        validate("Case", case)
        return {"suite_id": suite_id, "case": case}


class _Session:
    def __init__(self, project, fakes: Fakes):
        self.project = project
        self.fakes = fakes
        self.calls: list[dict[str, Any]] = []
        self.failures: list[tuple[str, str]] = []
        self.logs: list[dict[str, Any]] = []
        self.effects: list[dict[str, Any]] = []
        self.unfaked: UnfakedCall | None = None

    def _tick(self, message):
        now = message.get("now_ms")
        if type(now) is not int:
            raise WorkflowTestError("workflow-tool callback has no virtual clock")
        self.fakes.now_ms = max(self.fakes.now_ms, now)

    def _unfaked(self, kind, name, message):
        self.unfaked = UnfakedCall(kind, name, message["at"]["step_id"])
        return {"error": {"code": "unfaked", "message": str(self.unfaked)}}

    def __call__(self, message: dict[str, Any]) -> dict[str, Any]:
        kind = message["call"]
        self._tick(message)
        record = copy.deepcopy(message)
        self.calls.append(record)
        try:
            reply = getattr(self, "_" + kind)(message) if kind in _KINDS else None
        except UnfakedCall as exc:
            self.unfaked = self.unfaked or exc
            reply = {"error": {"code": "unfaked", "message": str(exc)}}
        if reply is None:
            reply = {"error": {"code": "unsupported", "message": f"unknown callback {kind!r}"}}
        if "result" in reply:
            record["result"] = reply["result"]
        if "at_ms" in reply:
            record["at_ms"] = reply["at_ms"]
        if reply.get("fault"):
            record["fault"] = True
            reply = {k: v for k, v in reply.items() if k != "fault"}
        return reply

    def _fake(self, kind, name, argument, message):
        try:
            found, value = self.fakes.answer(kind, name, argument)
        except Fault as fault:
            return {"result": fault.result()}
        if not found:
            raise UnfakedCall(kind, name, message["at"]["step_id"])
        canonical(value)
        return {"result": {"status": "ok", "value": value}}

    def _read(self, message):
        return self._fake("read", message["alias"], message["request"], message)

    def _effect(self, message):
        self.effects.append(copy.deepcopy(message["request"]))
        return self._fake("effect", message["op"], message["request"], message)

    def _approval(self, message):
        step_id = message["at"]["step_id"]
        reply = self._fake("approval", step_id, message["request"], message)
        if reply["result"]["status"] == "ok":
            value = reply["result"]["value"]
            reply["result"]["value"] = value in (True, "approve", "approved")
        return reply

    def _signal(self, message):
        taken = self.fakes.signals.take(message["name"])
        if taken is None:
            return {"result": {"status": "timed_out", "code": "deadline"}}
        offset, value = taken
        reply = {"result": {"status": "ok", "value": value}}
        if offset is not None:
            reply["at_ms"] = max(message["now_ms"], self.project_start_ms + offset)
        return reply

    def _table_read(self, message):
        if message["at"]["step_id"] in self.fakes.table_faults:
            return {"result": {"status": "failed", "code": "unavailable"}, "fault": True}
        try:
            records = self.fakes.store.read(message["keys"], message["now_ms"])
        except TableInvalid:
            return {"result": {"status": "failed", "code": "table_invalid"}}
        return {"result": {"status": "ok", "value": records}}

    def _table_write(self, message):
        if message["at"]["step_id"] in self.fakes.table_faults:
            return {"result": {"status": "failed", "code": "unavailable"}, "fault": True}
        try:
            changes = self.fakes.store.apply(message["ops"], message["now_ms"])
        except TableInvalid:
            return {"result": {"status": "failed", "code": "table_invalid"}}
        return {"result": {"status": "ok", "value": changes}}

    def activity_read(self, message, alias, args, key):
        found, value = self.fakes.answer("read", alias, args)
        if not found:
            raise UnfakedCall("read", alias, message["at"]["step_id"])
        operation = self.project.read_operation(alias)
        self.calls.append(
            {
                "call": "read",
                "at": message["at"],
                "now_ms": message["now_ms"],
                "op": operation,
                "alias": alias,
                "key": key,
                "request": copy.deepcopy(args),
                "result": {"status": "ok", "value": copy.deepcopy(value)},
            }
        )
        return copy.deepcopy(value)

    def _activity(self, message):
        alias = message["alias"]
        step_id = message["at"]["step_id"]
        if alias in self.fakes.activities:
            return self._fake("activity", alias, message["input"], message)
        entry = message.get("entry") or self.project.activity_entry(alias)
        module_name, _, function = entry.partition(":")
        ctx = ActivityContext(self, message)
        try:
            with self.project.importable():
                fn = getattr(importlib.import_module(module_name), function)
            output = fn(ctx, copy.deepcopy(message["input"]))
            canonical(output)
        except UnfakedCall:
            raise
        except Exception:
            self.failures.append((step_id, traceback.format_exc(limit=-8)))
            return {"result": {"status": "failed", "code": "user_error"}}
        return {"result": {"status": "ok", "value": output}}


_KINDS = {"activity", "read", "effect", "approval", "signal", "table_read", "table_write"}


class Project:
    """A workflow project compiled once by the installed ``workflow-tool``"""

    def __init__(
        self,
        directory: str | Path = ".",
        *,
        wheels_dir: str | Path | None = None,
        tool=None,
        package: dict[str, Any] | None = None,
    ):
        self.root = Path(directory).resolve()
        self._wheels = wheels_dir
        self._tool = tool
        self._built: dict[str, Any] | None = None
        if package is not None:
            # A prebuilt Bundle (for example from `workflow build --out`).
            validate("Bundle", package)
            self._built = {"ok": True, "package": package}
        if self._tool is None and package is not None:
            from ..toolchain import Toolchain

            self._tool = Toolchain()

    def _project(self):
        from ..project import WorkflowProject

        project = WorkflowProject.__new__(WorkflowProject)
        project.root = self.root
        project.wheels = Path(self._wheels) if self._wheels else None
        if self._tool is None:
            from ..toolchain import Toolchain

            self._tool = Toolchain()
        project.tool = self._tool
        return project

    def build(self) -> dict[str, Any]:
        """Compile once; a refused compile raises with rendered diagnostics"""
        if self._built is None:
            result = self._project().build()
            if not result["ok"]:
                raise WorkflowTestError(
                    "workflow does not compile:\n" + render_diagnostics(result["diagnostics"], self.root)
                )
            self._built = result
        return self._built

    @property
    def package(self) -> dict[str, Any]:
        return self.build()["package"]

    @property
    def manifest(self) -> dict[str, Any]:
        return self.package["manifest"]

    def activity_entry(self, alias: str) -> str:
        activities = self.manifest.get("activities", {})
        if alias not in activities:
            raise WorkflowTestError(f"unknown activity alias {alias!r}")
        return activities[alias]["entry"]

    def read_operation(self, alias: str) -> str:
        reads = self.manifest.get("capabilities", {}).get("reads", {})
        return reads.get(alias, {}).get("operation", alias)

    @contextmanager
    def importable(self):
        """Import the project's own modules (activities) from its root"""
        root = str(self.root)
        added = root not in sys.path
        if added:
            sys.path.insert(0, root)
        try:
            yield
        finally:
            if added:
                try:
                    sys.path.remove(root)
                except ValueError:
                    pass

    def run(
        self,
        workflow: str | None = None,
        *,
        inputs: dict[str, Any],
        trigger: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        fakes: Fakes | None = None,
        seed: int = _SEED,
        timeout: float = 300,
    ) -> Run:
        """Run the flow once against fakes, offline.

        Args:
            workflow: The entry function or project name (checked when given).
            inputs: The start's inputs.
            trigger: ``{kind, source_oid?, key?, delay_seconds?}``. A keyed
                start with a delay holds the run while ``fakes.events`` queue
                up; a flush event before the delay ends starts it at once.
            config: Profile config for this run. Defaults to ``{}``.
            fakes: The outside world. Defaults to empty fakes.
            seed: Activity random seed.
            timeout: Wall-clock bound on the whole run.

        Returns:
            Run: State, output, steps, intents and every callback.

        Raises:
            UnfakedCall: A read, effect or approval had no fake.
            WorkflowTestError: The project does not compile or the tool failed.
        """
        fakes = fakes or Fakes()
        manifest = self.manifest
        entry = manifest.get("entry", "")
        if workflow is not None and workflow not in (manifest.get("name"), entry.partition(":")[2]):
            raise WorkflowTestError(f"this project's flow is {entry!r}, not {workflow!r}")
        trigger = dict(trigger or {"kind": "manual"})
        delay_ms = int(trigger.pop("delay_seconds", 0) or 0) * 1000
        case_trigger = {k: v for k, v in trigger.items() if k in ("kind", "source_oid", "key")}
        case_trigger.setdefault("kind", "manual")
        start = fakes.clock_ms
        events = [dict(e) for e in fakes.events.items]
        if delay_ms:
            # The keyed run is held for the delay while events coalesce; a
            # flush event during the delay makes it due at once.
            flushes = [e["offset_ms"] for e in events if e["flush"] and e["offset_ms"] < delay_ms]
            shift = min([delay_ms, *flushes])
            start += shift
            for e in events:
                e["offset_ms"] = max(0, e["offset_ms"] - shift)
        tables_seed = fakes.tables.live()
        observations = []
        for e in events:
            o = {"kind": "event", "offset_ms": e["offset_ms"], "value": e["value"]}
            if e["flush"]:
                o["flush"] = True
            observations.append(o)
        case = {
            "id": LOCAL_CASE,
            "name": "local run",
            "inputs": inputs,
            "config": config or {},
            "clock_ms": start,
            "seed": seed,
            "trigger": case_trigger,
            "observations": observations,
            "expect": {"state": "completed", "assertions": []},
        }
        suite = {
            "format": "limacharlie.workflow-tests",
            "version": 3,
            "suites": [{"id": LOCAL_SUITE, "name": "local", "cases": [case]}],
        }
        validate("Suite", suite)
        session = _Session(self, fakes)
        session.project_start_ms = start
        fakes.now_ms = start
        try:
            response = self._tool.session(
                "simulate",
                session,
                timeout=timeout,
                package=self.package,
                suite=suite,
                case=f"{LOCAL_SUITE}/{LOCAL_CASE}",
            )
        except ValueError as exc:
            if session.unfaked is not None:
                raise session.unfaked from None
            raise WorkflowTestError(f"workflow-tool failed: {exc}") from None
        if session.unfaked is not None:
            raise session.unfaked
        if not response.get("reports"):
            raise WorkflowTestError(
                "workflow-tool returned no report:\n"
                + render_diagnostics(response.get("diagnostics", []), self.root)
            )
        run = Run(
            response, case, session.calls, session.failures, session.logs, session.effects, start, tables_seed
        )
        for step_id, tb in session.failures:
            print(f"activity at step {step_id!r} raised:\n{tb}", file=sys.stderr)
        return run


def project(
    directory: str | Path = ".",
    *,
    wheels_dir: str | Path | None = None,
    tool=None,
    package: dict[str, Any] | None = None,
) -> Project:
    """Open a workflow project for local runs; it compiles on first use.

    Args:
        directory: Project root (activities are imported from here).
        wheels_dir: Directory with the project's locked wheels.
        tool: A Toolchain; defaults to the installed workflow-tool.
        package: Use this prebuilt Bundle instead of compiling.
    """
    return Project(directory, wheels_dir=wheels_dir, tool=tool, package=package)


def write_case(suite_path: str | Path, run: Run, ref: str, *, name: str | None = None) -> dict[str, Any]:
    """Insert or replace ``run.to_case(ref)`` in a v3 suite file and return the suite"""
    from ..toolchain import write_file

    promoted = run.to_case(ref, name=name)
    path = Path(suite_path)
    suite = loads(path.read_bytes())
    validate("Suite", suite)
    for entry in suite["suites"]:
        if entry["id"] == promoted["suite_id"]:
            entry["cases"] = [c for c in entry["cases"] if c["id"] != promoted["case"]["id"]]
            entry["cases"].append(promoted["case"])
            break
    else:
        suite["suites"].append(
            {"id": promoted["suite_id"], "name": promoted["suite_id"], "cases": [promoted["case"]]}
        )
    validate("Suite", suite)
    write_file(path, canonical(suite))
    return suite
