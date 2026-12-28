"""Count the activities that a project's JSON suite starts, as the regional build does.

The build starts each one in a sandbox, and has a number that it may start. How
many a case starts depends on its data, so the suite has to run. It does so in
a process of its own (``python -m limacharlie.workflow.testing.count``), and
only when the flow could start more than the limit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple

from ..contract import LIMITS

LIMIT = LIMITS["suite_activities"]
_SECONDS = 300
# All that the process gets of the environment. This is no sandbox, and the project's code can still read the files
# of the person who counts. But no key or token comes to it by itself, and no Client in it finds a login.
_ENVIRONMENT = (
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE", "PYTHONPATH",
    "PYTHONHOME", "VIRTUAL_ENV",
)


class Count(NamedTuple):
    """What a suite starts. ``why`` says what keeps the number from being sure"""

    started: int = 0
    why: str | None = None

    @property
    def error(self) -> dict[str, str] | None:
        """The diagnostic of a suite that a build would refuse. It is never a guess: these activities did start"""
        if self.started <= LIMIT:
            return None
        least = "at least " if self.why else ""
        return {
            "code": "budget_exceeded",
            "severity": "error",
            "message": f"The suite starts {least}{self.started} activities, and a build may start {LIMIT}.",
            "hint": "Keep the cases that prove the flow, and test the rest of the code with pytest.",
        }


def count(directory: str | Path, *, wheels_dir: str | Path | None = None, quiet: bool = False) -> Count:
    """Count what the saved suite of a locked project starts. Nothing is downloaded or uploaded.

    Unless ``quiet``, a line on stderr says so when the suite runs.
    """
    root = Path(directory).resolve()
    args = [sys.executable, "-m", __name__, str(root), str(Path(wheels_dir).resolve()) if wheels_dir else ""]
    env = {k: os.environ[k] for k in _ENVIRONMENT if k in os.environ}
    with tempfile.TemporaryDirectory(prefix="limacharlie-count-") as nothing:
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "LC_CREDS_FILE": str(Path(nothing) / "config.yaml")})
        try:
            done = subprocess.run(
                [*args, "quiet" if quiet else ""],
                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=_SECONDS,
            )
            said, late = done.stdout, None
        except subprocess.TimeoutExpired as exc:
            said, late = exc.stdout or b"", f"it did not end in {_SECONDS} seconds"
    # The last whole line has all cases so far.
    lines = said.rpartition(b"\n")[0].splitlines()
    if not lines:
        return Count(why=late or "it could not run")
    last = json.loads(lines[-1])
    return Count(last["started"], late or last["why"] or (None if last["done"] else "it ended before its last case"))


def _most(steps: Iterable[list[dict[str, Any]]], cases: int) -> int | None:
    """The most activities that the cases can start, or None when the plan does not say: a map, a child"""
    most = 0
    for node in (n for nodes in steps for n in nodes):
        if node["use"] == "subflow" or node["use"] == "python" and node.get("scope"):
            return None
        if node["use"] == "python":
            most += node.get("retry", {}).get("max_attempts", 1)
    return most * cases


def _count(root: str, wheels: str | None, say: Callable[..., None], note: Callable[[str], None]) -> None:
    """``say`` gets the count after each case, and at the end why it is not sure, if it is not"""
    try:
        from ..project import WorkflowProject
        from ..toolchain import Toolchain

        # Without a download: a publication does not need the toolchain otherwise.
        tool = Toolchain(WorkflowProject(root).generation(), download=False)
    except (ValueError, OSError):
        return say(why="the toolchain of the project is not installed here (limacharlie workflow tool install)")
    try:
        from .plugin import Project, suite_case, suite_refs
    except ImportError:
        return say(why="pytest is not installed here (pip install pytest)")
    try:
        project = Project(root, wheels_dir=wheels, tool=tool)
        refs = suite_refs(project)
        most = _most(project.steps.values(), len(refs))
    except (AssertionError, ValueError, OSError) as exc:
        return say(why=f"the project does not build here: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}")
    if most is not None and most <= LIMIT:
        return say()
    note(f"Running the {len(refs)} cases of the test suite, to count the activities that a build would start.")
    left = 0
    for ref in refs:
        try:
            suite_case(project, ref)
        except BaseException:  # noqa: BLE001 - whatever ends a case here, the build says what is wrong with it
            left += 1
        say(sum(project._activities.values()), done=False)
    say(sum(project._activities.values()), f"{left} of its {len(refs)} cases did not run here" if left else None)


def _main(root: str, wheels: str, quiet: str) -> None:
    # What the project prints goes nowhere: the answer has the real stdout, and the note the real stderr.
    answer, screen = os.fdopen(os.dup(1), "w"), os.fdopen(os.dup(2), "w")
    nowhere = os.open(os.devnull, os.O_WRONLY)
    os.dup2(nowhere, 1)
    os.dup2(nowhere, 2)

    def say(started: int = 0, why: str | None = None, done: bool = True) -> None:
        print(json.dumps({"started": started, "why": why, "done": done}), file=answer, flush=True)

    _count(root, wheels or None, say, lambda text: None if quiet else print(text, file=screen, flush=True))


if __name__ == "__main__":
    _main(*sys.argv[1:])
