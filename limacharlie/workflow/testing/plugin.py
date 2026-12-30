"""pytest plugin for Workflows projects, loaded by ``limacharlie workflow test``.

To load it in a plain pytest run, pass ``-p limacharlie.workflow.testing.plugin``.

- Fixtures ``workflow_project`` (the project under ``--workflow-project``,
  default the rootdir) and ``workflow_fakes`` (fresh :class:`Fakes`).
- With ``--workflow-suite``, every case of the project's JSON suite (the
  build gate) also runs as a test item, offline, with activities in-process.
  Everything else in a case is answered by its own observations and seeds.
  A case that calls a child workflow it does not fake runs the child whose
  project is given with ``--workflow-child``. Without one it is reported as
  "not decided locally": not passed, not failed, and never a green run. It does not
  stop a run with ``-x``, except under pytest-xdist, which counts failed
  reports itself, as ``--stepwise`` does. When nothing else is wrong, the exit
  status is ``NOT_DECIDED_EXIT``.
- A run of the suite counts the activities that its cases start. More than a
  regional build may start fail the run, and more than half of them give a
  warning, because a test build runs the suite twice.
"""

from __future__ import annotations

import copy
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from ..contract import LIMITS, canonical, loads
from ..diagnostics import render as render_diagnostics
from ..testpackages import use
from .explain import why_failed
from .fakes import ASK, ASKS_AGAIN, Fakes, Fault
from .run import (
    _DEFAULT_WHEELS,
    _ISOLATED,
    _TRIED,
    NOT_DECIDED,
    UNSETTLED,
    NotDecidedLocally,
    Project,
    WorkflowTestError,
    _node,
    _place,
    _pointer,
    _polls,
    _Session,
    suite_of,
)

_PROJECT = pytest.StashKey[Project]()
_SUITE = pytest.StashKey["_Suite"]()
# pytest's own statuses are 0 to 5.
NOT_DECIDED_EXIT = 10
_OUTCOME = "not decided locally"


class _Suite:
    """What the suite cases of one session add up to.

    Undecided cases are counted apart from the failures. Their reports stay
    failed, so no other reporter shows them as passed. The activities that the
    cases started come with their reports, also from a pytest-xdist worker.
    """

    def __init__(self):
        self.count = 0
        self.session = None
        self.activities: dict[str, int] = {}

    @property
    def started(self) -> int:
        return sum(self.activities.values())

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self, session):
        self.session = session

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report):
        if hasattr(report, "workflow_activities"):
            self.activities[report.nodeid] = report.workflow_activities
        if _undecided(report) and self.session is not None:
            self.count += 1
            # The session counts this report next. Undone in advance, it never
            # reaches --maxfail, and the failures left are the real ones.
            self.session.testsfailed -= 1

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session):
        # Outermost: other plugins, and --max-warnings, fail the session here.
        yield
        if self.started > LIMITS["suite_activities"] and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if self.count and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = NOT_DECIDED_EXIT


def _undecided(report) -> bool:
    return report.failed and getattr(report, "workflow_not_decided", False)


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config):
    # Before any file of the project is imported. limacharlie and pytest are loaded already.
    if folder := early_config.known_args_namespace.workflow_packages:
        use(Path(folder).resolve(strict=True))


def pytest_configure(config):
    _TRIED.clear()
    _ISOLATED.clear()
    # For project(".") in the tests too, which seldom names it.
    _DEFAULT_WHEELS[:] = [Path(w).resolve() for w in [config.getoption("--workflow-wheels-dir")] if w]
    config.stash[_SUITE] = _Suite()
    config.pluginmanager.register(config.stash[_SUITE])


def pytest_addoption(parser):
    group = parser.getgroup("limacharlie-workflow")
    group.addoption("--workflow-project", default=None, help="Workflow project directory (default: rootdir).")
    group.addoption(
        "--workflow-wheels-dir",
        default=None,
        help="Directory with the locked wheels of the project and its children, also for project() in the tests.",
    )
    group.addoption(
        "--workflow-packages",
        default=None,
        help="Folder with the packages of pylock.toml: the packages_dir that limacharlie workflow test prints.",
    )
    group.addoption(
        "--workflow-child",
        action="append",
        default=[],
        help="Project directory of a child workflow, which then really runs. Repeatable.",
    )
    group.addoption(
        "--workflow-suite",
        action="store_true",
        default=False,
        help="Also run every case of the project's JSON suite (the build gate) offline.",
    )
    group.addoption(
        "--workflow-case",
        default=None,
        help="Run only this SUITE/CASE of the JSON suite (implies --workflow-suite, deselects the rest).",
    )


def _project(config) -> Project:
    if _PROJECT not in config.stash:
        directory = config.getoption("--workflow-project") or str(config.rootpath)
        config.stash[_PROJECT] = Project(
            directory,
            wheels_dir=config.getoption("--workflow-wheels-dir"),
            children=config.getoption("--workflow-child"),
        )
    return config.stash[_PROJECT]


@pytest.fixture
def workflow_project(request) -> Project:
    """The workflow project under test, compiled once per session"""
    return _project(request.config)


@pytest.fixture
def workflow_fakes() -> Fakes:
    """Fresh fakes for one run"""
    return Fakes()


class SuiteCase(pytest.Item):
    """One JSON suite case evaluated by the tool's simulator"""

    def __init__(self, *, ref: str, **kwargs):
        super().__init__(**kwargs)
        self.ref = ref

    def runtest(self):
        project = _project(self.config)
        report = suite_case(project, self.ref)
        if not report["passed"]:
            issues = ", ".join(report.get("issues", [])) or report["state"]
            lines = [f"suite case {self.ref} failed: {issues}", *([report["detail"]] if report.get("detail") else [])]
            lines += [f"  {line}" for line in why_failed(_case(project, self.ref), report, _Records(project, self.ref))]
            raise WorkflowTestError("\n".join(lines))

    def reportinfo(self):
        return Path(_project(self.config).root / "workflow.toml"), None, f"suite {self.ref}"

    def repr_failure(self, excinfo):
        if isinstance(excinfo.value, WorkflowTestError):
            return str(excinfo.value)
        return super().repr_failure(excinfo)


class BrokenSuite(pytest.Item):
    """The JSON suite as one failed test, when no case of it can run: the project's own tests still do"""

    def __init__(self, *, why: str, **kwargs):
        super().__init__(**kwargs)
        self.why = why

    def runtest(self):
        raise WorkflowTestError(self.why)

    def reportinfo(self):
        return self.path, None, "the JSON suite"

    def repr_failure(self, excinfo):
        return str(excinfo.value)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if isinstance(item, SuiteCase) and call.excinfo is not None and call.excinfo.errisinstance(NotDecidedLocally):
        outcome.get_result().workflow_not_decided = True
    # One case never says how many the whole suite starts.
    if isinstance(item, SuiteCase) and call.when == "call" and item.config.getoption("--workflow-case") is None:
        outcome.get_result().workflow_activities = _project(item.config)._activities.get(item.ref, 0)


@pytest.hookimpl(tryfirst=True)
def pytest_report_teststatus(report):
    if _undecided(report):
        return _OUTCOME, "N", ("NOT DECIDED", {"yellow": True})
    return None


def _activity_limit(started: int) -> str | None:
    """What to say about the activities that a suite starts, as the regional build counts them"""
    limit = LIMITS["suite_activities"]
    if started > limit:
        return (
            f"error[budget_exceeded]: The suite starts {started} activities, and a build may start {limit}. "
            "Keep the cases that prove the flow, and test the rest of the code with pytest."
        )
    if started > limit // 2:
        return (
            f"warning[budget_exceeded]: The suite starts {started} activities: a build may start {limit}, and a test "
            f"build with a config runs the suite twice, so it may start {limit // 2} for each run. "
            "Keep the cases that prove the flow, and test the rest of the code with pytest."
        )
    return None


def pytest_terminal_summary(terminalreporter, config):
    _note_untried(terminalreporter)
    _note_isolated(terminalreporter)
    if text := _activity_limit(config.stash[_SUITE].started):
        terminalreporter.section("workflow suite", yellow=True)
        terminalreporter.line(text)
    reports = terminalreporter.stats.get(_OUTCOME, [])
    if not reports:
        return
    terminalreporter.section("workflow cases " + _OUTCOME, yellow=True)
    for report in reports:
        terminalreporter.line(report.nodeid)
        terminalreporter.line(report.longreprtext)
    terminalreporter.line("To run a child here, give its project: --child DIR (in plain pytest --workflow-child DIR).")


def _note_untried(terminalreporter):
    """Name the ``except Failed`` handlers that nothing here ran. A note: it fails nothing"""
    config = terminalreporter.config
    project = config.stash.get(_PROJECT, None)
    if project is None or config.getoption("--workflow-case") or not (untried := project.untried_handlers()):
        return
    terminalreporter.section("workflow handlers that no case ran")
    terminalreporter.line(f"No test or suite case here ran the `except Failed` of: {', '.join(untried)}")
    terminalreporter.line('Make the step fail in one, with Fault("failed", ...) in its fake.')


def _note_isolated(terminalreporter):
    """Name the steps whose host stays isolated at the end of a run. A note: a containment is meant to do that"""
    if not (steps := sorted(set().union(*_ISOLATED.values()))):
        return
    terminalreporter.section("workflow hosts that stay isolated")
    terminalreporter.line(f"A run here ended with a host still isolated by: {', '.join(steps)}")
    terminalreporter.line("Nothing reconnects it after the run: a person must. run.changes has the hosts of a run.")


def suite_case(project: Project, ref: str) -> dict[str, Any]:
    """Evaluate one embedded suite case and return its report.

    A case with no activity runs entirely in the tool, as in the regional
    build. When a step needs an activity, the case runs again with activities
    in this process and everything else answered from its own observations.
    """
    package = project.package
    response = project._tool.run("test", package=package, case=ref, **project._linked())
    reports = response.get("reports") or []
    # A settled report may still be refused: a wrong final state or a failed
    # assertion, or an observation no step used.
    if len(reports) == 1 and reports[0]["state"] == NOT_DECIDED:
        raise NotDecidedLocally(render_diagnostics(response["diagnostics"], project.root))
    if len(reports) == 1 and reports[0]["state"] not in UNSETTLED:
        project._note_handled(reports[0])
        return reports[0]
    if any(d["code"] == "isolated_runtime_unavailable" for d in response["diagnostics"]):
        return CaseSession(project, ref).run()
    raise WorkflowTestError(
        f"suite case {ref} did not run:\n" + render_diagnostics(response["diagnostics"], project.root)
    )


class _Records:
    """The records of a case after a step, or at its end: the tool's report has none, so the case runs again for them"""

    def __init__(self, project: Project, ref: str):
        self._session = CaseSession(project, ref)
        self._ran = False

    def __call__(self, at: dict[str, Any] | None) -> dict[str, Any]:
        if not self._ran:
            # What an activity printed was shown at the first run.
            with redirect_stdout(StringIO()):
                self._session.run()
            self._ran = True
        # KeyError, so "nothing", for a step that wrote nothing.
        return self._session.snapshots[canonical(at) if at else b""]


class CaseSession(_Session):
    """Answers a suite case from its observations, and activities from this process"""

    def __init__(self, project: Project, ref: str, *, case: dict[str, Any] | None = None):
        if case is None:
            case = _case(project, ref)
        self.case = copy.deepcopy(case)
        super().__init__(project, Fakes(clock_ms=self.case["clock_ms"]), self.case["clock_ms"])
        self.ref = ref
        self.used: set[int] = set()
        project._activities[ref] = 0
        # Whether the case ends the attempt that runs with a fault.
        self.lost = False
        # Of each poll: when its first check was, and whether a check had no observation.
        self.polls: dict[bytes, tuple[int, bool]] = {}
        self.snapshots: dict[bytes, dict[str, Any]] = {}
        for alias, rows in self.case.get("tables", {}).items():
            self.fakes.tables[alias]
            for key, row in rows.items():
                self.fakes.store.seed(alias, key, row["value"], expires_at_ms=row.get("expires_at_ms"))

    def run(self) -> dict[str, Any]:
        if any(o["kind"] == "cancel" for o in self.case["observations"]):
            raise WorkflowTestError(
                f"suite case {self.ref} cancels a run that has activities; only the regional build can run it"
            )
        # The tool has no tables of its own in this mode: check those here.
        expected = self.case["expect"]["assertions"]
        tables = [a for a in expected if a["kind"] == "table"]
        case = {**self.case, "expect": {**self.case["expect"], "assertions": [a for a in expected if a not in tables]}}
        suite_id = self.ref.partition("/")[0]
        response = self.project._simulate(self, suite_of(suite_id, case), self.ref, 300)
        for step_id, tb in self.failures:
            print(f"activity at step {step_id!r} raised:\n{tb}")
        report = dict(response["reports"][0])
        self._change_tables(report["clock_ms"])
        for i, o in enumerate(self.case["observations"]):
            if o["kind"] == "table_change" and i not in self.used:
                raise WorkflowTestError(
                    f"suite case {self.ref}: the change of {o['op']!r} key {o['key']!r} at offset_ms "
                    f"{o['offset_ms']} comes after the run ended"
                )
        self.snapshots[b""] = self._snapshot(report["clock_ms"])
        issues = ["assertion_table" for a in tables if not self._table_holds(a)]
        if len(self.used) != len(self.case["observations"]):
            issues.append("unused_observation")
        report["issues"] = [*report["issues"], *issues]
        report["passed"] = report["passed"] and not issues
        return report

    def _find(self, kind, at, op, key="", request=None):
        for i, o in enumerate(self.case["observations"]):
            if (
                i not in self.used
                and (o["kind"], o.get("op", ""), o.get("key", "")) == (kind, op, key)
                and canonical(o["at"]) == canonical(at)
                and canonical(o.get("request")) == canonical(request)
            ):
                self.used.add(i)
                return o
        return None

    def _missing(self, kind, name, message):
        step_id = message["at"]["step_id"]
        raise WorkflowTestError(
            f"suite case {self.ref}: step {step_id!r}: no observation answers {kind} {name!r} "
            f"(attempt {message['at']['attempt']})"
        )

    def _answer(self, message, op, key="", request=None):
        kind = message["call"]
        o = self._find("fault", message["at"], "read") if kind == "read" else None
        o = o or self._find(kind, message["at"], op, key, request)
        if o is None:
            self._missing(kind, op, message)
        return self._reply(o)

    def _reply(self, o):
        result = o["result"]
        if result["status"] == "ok" and not result.get("by_person"):
            who = {"by": result["by"]} if "by" in result else {}
            return {"result": result.get("value"), **who, "offset_ms": o["offset_ms"]}
        return {"fault": result, "offset_ms": o["offset_ms"]}

    def _events(self, message):
        events = []
        for i, o in enumerate(self.case["observations"]):
            if o["kind"] == "event":
                self.used.add(i)
                events.append({k: o[k] for k in ("offset_ms", "value", "flush") if k in o})
        return {"result": events}

    def _effect(self, message):
        return self._answer(message, message["op"], request=message["request"])

    _approval = _effect

    def _read(self, message):
        node = _node(self.project, message["at"])
        if not _polls(node):
            return self._answer(message, message["op"], request=message["request"])
        # As the regional build: a check without an observation was not ready. The
        # tool asks again after a lost one too, and is told at the last check.
        place, now = _place(message["at"]), message["now_ms"]
        first, skipped = self.polls.get(place, (now, False))
        o = self._find("read", message["at"], message["op"], request=message["request"])
        if o is None:
            if message["at"]["attempt"] == 1 and not self._later_check(message, place):
                self._missing("read", message["op"], message)
            skipped = True
            o = {"offset_ms": self._offset(message), "result": {"status": "failed", "code": "unknown"}}
        self.polls[place] = first, skipped
        result, answered = o["result"], max(now, self.start_ms + o["offset_ms"])
        last = answered + node["with"]["every_s"]["literal"] * 1000 >= first + node["timeout_seconds"] * 1000
        if skipped and last and result["status"] == "failed" and result.get("code") in ASKS_AGAIN:
            return {"fault": {"status": "timed_out", "code": "not_ready"}, "offset_ms": o["offset_ms"]}
        return self._reply(o)

    def _ask(self, message):
        return self._answer({**message, "call": "read"}, ASK, request={"data": message["request"]})

    def _later_check(self, message, place):
        """Whether the case has the answer to a later check of this poll"""
        return any(
            i not in self.used and o["kind"] == "read" and "key" not in o and o["op"] == message["op"]
            and _place(o["at"]) == place and canonical(o["request"]) == canonical(message["request"])
            for i, o in enumerate(self.case["observations"])
        )

    def _signal(self, message):
        return self._answer(message, message["name"], key=message["name"])

    def _subflow(self, message):
        for i, o in enumerate(self.case["observations"]):
            if o["kind"] != "subflow" or canonical(o["at"]) != canonical(message["at"]) or o.get("op") != message["name"]:
                continue
            if "request" in o and canonical(o["request"]) != canonical(message["input"]):
                raise WorkflowTestError(
                    f"suite case {self.ref}: step {message['at']['step_id']!r}: the flow calls the child "
                    f"{message['name']!r} with other inputs than the `request` of its subflow observation"
                )
            self.used.add(i)
            return self._reply(o)
        # Not an error here: the tool ends the case as not decided.
        return {"missing": True}

    def _state(self, message):
        o = self._find(message["call"], message["at"], message["call"])
        return {"missing": True} if o is None else self._reply(o)

    _claim = _reference = _collect = _state

    def _change_tables(self, now_ms):
        """Make the case's own changes to records, those of someone else than the run, up to a time"""
        due = [
            (o["offset_ms"], i, o) for i, o in enumerate(self.case["observations"])
            if o["kind"] == "table_change" and i not in self.used and self.start_ms + o["offset_ms"] <= now_ms
        ]
        for _, i, o in sorted(due, key=lambda d: d[:2]):
            self.used.add(i)
            self.fakes.tables[o["op"]]
            if "value" in o:
                row = o["value"]
                self.fakes.store.seed(o["op"], o["key"], row["value"], expires_at_ms=row.get("expires_at_ms"))
            else:
                self.fakes.store.rows[o["op"]].pop(o["key"], None)

    def _table(self, message, run):
        self._change_tables(message["now_ms"])
        o = self._find("table_fault", message["at"], message["call"])
        if o is not None:
            return self._reply(o)
        reply = super()._table(message, run)
        if message["call"] == "table_write" and "result" in reply:
            self.snapshots[canonical(message["at"])] = self._snapshot(message["now_ms"])
        return reply

    def _snapshot(self, now):
        return {alias: {k: r["value"] for k, r in rows.items()} for alias, rows in self.fakes.store.live(now).items()}

    def _table_holds(self, assertion):
        snapshot = self.snapshots.get(canonical(assertion["at"]) if "at" in assertion else b"")
        try:
            return canonical(_pointer(snapshot, assertion.get("pointer", ""))) == canonical(assertion["equals"])
        except LookupError:
            return False

    def _brokered(self, message, alias, args, key, operation):
        o = self._find("read", message["at"], operation, key, args)
        if o is None:
            if self.lost:
                # The attempt ended before this read.
                fault = Fault("failed")
                fault.asked = False
                raise fault
            self._missing("ctx.read", f"{alias} key={key}", message)
        if o["result"]["status"] != "ok":
            fault = Fault(o["result"]["status"], o["result"].get("code"))
            fault.offset_ms = o["offset_ms"]
            raise fault
        return o["result"]["value"], o["offset_ms"]

    def _activity(self, message):
        at = message["at"]
        fault = self._find("fault", at, "python")
        reads = any(
            o["kind"] == "read" and canonical(o["at"]) == canonical(at) for o in self.case["observations"]
        )
        if fault is not None and not reads:
            # The case says how the attempt ended, and a build starts no code for it.
            return self._reply(fault)
        # Every attempt whose code runs counts, also a child's.
        self.project._activities[self.ref] += 1
        self.lost = fault is not None
        reply = self._call_activity(message)
        if fault is None:
            return reply
        # The case says how the attempt ended: the code ran only for the reads it made.
        return {**self._reply(fault), "offset_ms": max(reply["offset_ms"], fault["offset_ms"])}


def _suite(project: Project) -> dict[str, Any]:
    from ..project import unpack

    data, _, _ = unpack(project.package)
    return loads(data[project.manifest["suite"]["sha256"]])


def _case(project: Project, ref: str) -> dict[str, Any]:
    suite_id, _, case_id = ref.partition("/")
    return {(s["id"], c["id"]): c for s in _suite(project)["suites"] for c in s["cases"]}[suite_id, case_id]


def suite_refs(project: Project) -> list[str]:
    return [s["id"] + "/" + c["id"] for s in _suite(project)["suites"] for c in s["cases"]]


def pytest_collection_modifyitems(session, config, items):
    only = config.getoption("--workflow-case")
    if not config.getoption("--workflow-suite") and only is None:
        return
    project = _project(config)
    try:
        refs = suite_refs(project)
        project._linked()
    except (WorkflowTestError, ValueError, OSError) as exc:
        if only is not None or not items:
            raise pytest.UsageError(str(exc)) from None
        # The suite is often out of date while the flow is rewritten, and write_case brings it back.
        items.append(BrokenSuite.from_parent(session, name="suite", why=str(exc)))
        return
    if only is not None:
        if only not in refs:
            raise pytest.UsageError(f"unknown suite case {only!r}; the suite has {', '.join(refs)}")
        config.hook.pytest_deselected(items=list(items))
        items.clear()
        refs = [only]
    for ref in refs:
        items.append(SuiteCase.from_parent(session, name=f"suite[{ref}]", ref=ref))
