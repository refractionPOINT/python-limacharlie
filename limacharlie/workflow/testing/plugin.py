"""pytest plugin for Workflows projects (entry point ``limacharlie_workflow``).

- Fixtures ``workflow_project`` (the project under ``--workflow-project``,
  default the rootdir) and ``workflow_fakes`` (fresh :class:`Fakes`).
- With ``--workflow-suite``, every case of the project's JSON suite (the
  build gate) also runs as a test item, offline, with activities in-process.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ..contract import loads
from ..diagnostics import render as render_diagnostics
from .fakes import Fakes
from .run import Project, WorkflowTestError

_PROJECT = pytest.StashKey[Project]()


def pytest_addoption(parser):
    group = parser.getgroup("limacharlie-workflow")
    group.addoption("--workflow-project", default=None, help="Workflow project directory (default: rootdir).")
    group.addoption("--workflow-wheels-dir", default=None, help="Directory with the project's locked wheels.")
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
        config.stash[_PROJECT] = Project(directory, wheels_dir=config.getoption("--workflow-wheels-dir"))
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
    """One JSON suite case evaluated by the tool, activities answered in-process"""

    def __init__(self, *, ref: str, **kwargs):
        super().__init__(**kwargs)
        self.ref = ref

    def runtest(self):
        project = _project(self.config)
        report = suite_case(project, self.ref)
        if not report["passed"]:
            issues = ", ".join(report.get("issues", [])) or report["state"]
            raise WorkflowTestError(f"suite case {self.ref} failed: {issues}")

    def reportinfo(self):
        return Path(_project(self.config).root / "workflow.toml"), None, f"suite {self.ref}"

    def repr_failure(self, excinfo):
        if isinstance(excinfo.value, WorkflowTestError):
            return str(excinfo.value)
        return super().repr_failure(excinfo)


def suite_case(project: Project, ref: str) -> dict:
    """Evaluate one embedded suite case; activities run in this process"""
    from .run import _Session

    session = _Session(project, Fakes())
    session.project_start_ms = 0

    def handler(message):
        if message["call"] != "activity":
            return {"error": {"code": "unsupported", "message": "suite cases answer from observations"}}
        return session(message)

    response = project._tool.session("test", handler, package=project.package, case=ref)
    reports = response.get("reports") or []
    if len(reports) != 1:
        raise WorkflowTestError(
            f"suite case {ref} did not run:\n" + render_diagnostics(response.get("diagnostics", []), project.root)
        )
    for step_id, tb in session.failures:
        print(f"activity at step {step_id!r} raised:\n{tb}")
    return reports[0]


def suite_refs(project: Project) -> list[str]:
    from ..project import unpack

    data, _, _ = unpack(project.package)
    suite = loads(data[project.manifest["suite"]["sha256"]])
    return [s["id"] + "/" + c["id"] for s in suite["suites"] for c in s["cases"]]


def pytest_collection_modifyitems(session, config, items):
    only = config.getoption("--workflow-case")
    if not config.getoption("--workflow-suite") and only is None:
        return
    project = _project(config)
    try:
        refs = suite_refs(project)
    except WorkflowTestError as exc:
        raise pytest.UsageError(str(exc)) from None
    if only is not None:
        if only not in refs:
            raise pytest.UsageError(f"unknown suite case {only!r}; the suite has {', '.join(refs)}")
        config.hook.pytest_deselected(items=list(items))
        items.clear()
        refs = [only]
    for ref in refs:
        items.append(SuiteCase.from_parent(session, name=f"suite[{ref}]", ref=ref))
