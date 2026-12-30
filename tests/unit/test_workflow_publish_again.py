"""One publish command, again and again: what is published once, what twice, and what is refused before. Offline only."""

import json
import os
import subprocess

import pytest
from click.testing import CliRunner

from limacharlie.cli import cli
from limacharlie.commands import workflow
from limacharlie.commands._workflow_publish import lost_by_the_service, publish, request_key
from limacharlie.sdk._workflow_http import _upload_expired
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow import WorkflowProject, toolchain
from limacharlie.workflow.testing import count as counting
from limacharlie.workflow.testing import project as local
from limacharlie.workflow.testing.count import LIMIT, Count, count
from tests.unit.test_sdk_workflows import TARGET, directory, sdk, send, upload_env  # noqa: F401
from tests.unit.test_workflow_testing import PROJECTS, package, standin  # noqa: F401

PACKAGE = "a" * 64
LOST = {"state": "failed", "diagnostics": [{"code": "infrastructure", "severity": "error", "message": "no room"}]}
WRONG = {"state": "failed", "diagnostics": [{"code": "case_failed", "severity": "error", "message": "no"}]}
DONE = {"state": "completed", "diagnostics": []}


def expired():
    return WorkflowsError("conflict", 409, reason="STATE_CHANGED", field="idempotency_key")


class Service:
    """Answers each key with one build, as the region does. ``after`` is how many polls a new build takes"""

    def __init__(self, *builds, after=3):
        self.new, self.after, self.known, self.keys = list(builds), after, {}, []

    def publish(self, directory, *, idempotency_key, targets, on_poll):
        self.keys.append(idempotency_key)
        again = idempotency_key in self.known
        if not again:
            self.known[idempotency_key] = self.new.pop(0)
        for _ in range(1 if again else self.after):
            on_poll({})
        if isinstance(found := self.known[idempotency_key], Exception):
            raise found
        return found


def send_it(service, content=PACKAGE, key="k"):
    return publish(service, ".", idempotency_key=key, package_sha256=content, targets=(), on_poll=None)


def test_a_key_is_for_one_content_and_its_recipients():
    one = request_key("k", PACKAGE, ("a", "b"))
    assert one == request_key("k", PACKAGE, ("b", "a"))
    # Another formula would publish again, after an upgrade, what is published already.
    assert request_key("k", PACKAGE, ("t",)) == "eea3e0bb6cbdfb83108dc16f8597f952915d471b71a63b0469863eeb03db28cf"
    others = [
        request_key("l", PACKAGE, ("a", "b")), request_key("k", "b" * 64, ("a", "b")), request_key("k", PACKAGE, ("a",)),
        request_key("k", PACKAGE, ("a", "b"), 1),
    ]
    assert len({one, *others}) == 5


def test_the_same_command_publishes_the_same_content_once():
    service = Service(DONE)
    assert send_it(service) == send_it(service)
    assert len(service.known) == 1


def test_the_same_command_publishes_a_corrected_project():
    service = Service(WRONG, DONE)
    build, advice = send_it(service)
    assert build is WRONG and "Correct the project" in advice
    # Without a correction it is the same build, and no other one.
    assert send_it(service) == (build, advice) and len(service.known) == 1
    assert send_it(service, "b" * 64)[0] is DONE


def test_a_build_that_the_service_lost_is_built_again_by_the_next_command():
    service = Service(LOST, LOST, DONE)
    for _ in range(2):
        build, advice = send_it(service)
        assert build is LOST and "because of the service, and not because of your project" in advice
        assert advice.endswith("Run the same command again.")
    assert send_it(service)[0] is DONE
    # Everybody who runs it now goes the same way to the same build.
    assert send_it(service)[0] is DONE and len(service.known) == 3
    assert service.keys[-3:] == [request_key("k", PACKAGE, (), n) for n in range(3)]


def test_a_service_that_loses_every_build_needs_a_new_key():
    service = Service(*[LOST] * 6)
    for _ in range(6):
        send_it(service)
    build, advice = send_it(service)
    assert build is LOST and "6 times" in advice and "new --idempotency-key" in advice and len(service.known) == 6


def test_an_upload_that_has_expired_is_made_again():
    service = Service(expired(), DONE)
    assert send_it(service)[0] is DONE and len(service.keys) == 2
    other = WorkflowsError("conflict", 409, reason="KEY_REUSED", field="idempotency_key")
    for refused, times in ((other, 1), (expired(), 6)):
        service = Service(*[refused] * 6)
        with pytest.raises(WorkflowsError):
            send_it(service)
        assert len(service.keys) == times


def test_what_the_sdk_says_of_its_key_is_not_said_of_that_of_the_command():
    busy = WorkflowsError("unavailable", 503, reason="CAPACITY_BUSY")
    busy.hint = "Publish again later, with a new idempotency key."
    with pytest.raises(WorkflowsError) as refused:
        send_it(Service(busy))
    assert refused.value.hint == "Run the same command again later."
    with pytest.raises(WorkflowsError, match="upload_expired: .* Run the same command again"):
        send_it(Service(_upload_expired()))


@pytest.mark.parametrize("code, step, lost", [
    ("infrastructure", None, True), ("queue_expired", None, True), ("no_sandbox", None, True),
    ("no_sandbox", "slot-1", True), ("no_sandbox", "slot-2", True), ("timed_out", "compile", True), ("timed_out", None, True),
    ("timed_out", "slot-3", False), ("case_failed", None, False), ("suite_activities", None, False),
])
def test_who_a_failed_build_is_because_of(code, step, lost):
    diagnostic = {"code": code, "severity": "error", "message": "m", **({"step_id": step} if step else {})}
    build = {"state": "failed", "diagnostics": [{"code": "note", "severity": "warning", "message": "m"}, diagnostic]}
    assert lost_by_the_service(build) is lost
    assert not lost_by_the_service({**build, "state": "completed"}) and not lost_by_the_service({"state": "failed"})


# ---- The count before the upload ----


def run(*args, output="json"):
    return CliRunner(mix_stderr=False).invoke(cli, ["--output", output, "workflow", *map(str, args)])


def test_a_suite_that_a_build_refuses_is_not_uploaded(directory, sdk, send, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    monkeypatch.setattr(counting, "count", lambda *args, **options: Count(LIMIT + 1))
    refused = run("publish", "--project", directory, "--idempotency-key", "k")
    assert refused.exit_code != 0 and not send.called
    assert f"The suite starts {LIMIT + 1} activities, and a build may start {LIMIT}." in refused.stderr
    assert "Nothing was uploaded." in refused.stderr


def test_only_a_terminal_hears_that_nobody_counted(directory, sdk, monkeypatch):  # noqa: F811
    """Without one, stderr is for the error of the command alone"""
    asked = []
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)
    monkeypatch.setattr(workflow, "publish_content", lambda *args, **options: ({"state": "queued"}, ""))
    monkeypatch.setattr(counting, "count", lambda *args, quiet, **options: asked.append(quiet) or Count(0, "no pytest"))
    for terminal in (True, False):
        monkeypatch.setattr(workflow, "_at_a_terminal", lambda: terminal)
        done = run("publish", "--project", directory, "--idempotency-key", "k", "--wait", 0)
        assert done.exit_code == 0 and ("not counted for sure: no pytest" in done.stderr) is terminal
    assert asked == [False, True]


def test_a_count_that_is_not_sure_refuses_only_what_is_over_the_limit():
    assert Count(LIMIT, "it ended").error is None and Count(LIMIT).error is None
    assert f"starts at least {LIMIT + 1} activities" in Count(LIMIT + 1, "it ended").error["message"]


def test_a_strict_validation_counts_too(directory, monkeypatch):  # noqa: F811
    counted = [Count(LIMIT + 1), Count(0, "pytest is not installed here")]
    monkeypatch.setattr(WorkflowProject, "validate", lambda self: {"ok": True, "diagnostics": []})
    monkeypatch.setattr(counting, "count", lambda *args, **options: counted.pop(0))
    assert json.loads(run("validate", "--project", directory).stdout)["ok"] and len(counted) == 2
    result = json.loads(run("validate", "--project", directory, "--strict").stdout)
    assert not result["ok"] and [d["code"] for d in result["diagnostics"]] == ["budget_exceeded"]
    unsure = run("validate", "--project", directory, "--strict", output="table")
    assert unsure.exit_code == 0 and "not counted for sure: pytest is not installed here" in unsure.stderr


def test_only_a_suite_that_could_start_too_many_runs(standin, monkeypatch):  # noqa: F811
    scoring = local(PROJECTS / "scoring", package=package("scoring"))
    monkeypatch.setattr("limacharlie.workflow.testing.plugin.Project", lambda *args, **options: scoring)
    monkeypatch.setattr(WorkflowProject, "generation", lambda self: None)
    said, notes = [], []

    def say(started=0, why=None, done=True):
        said.append((started, why, done))

    # Three cases of one activity with three attempts: at most 9.
    counting._count(PROJECTS / "scoring", None, say, notes.append)
    assert said == [(0, None, True)] and not notes
    monkeypatch.setattr(counting, "LIMIT", 8)
    counting._count(PROJECTS / "scoring", None, say, notes.append)
    assert len(notes) == 1 and notes[0].startswith("Running the 3 cases of the test suite")
    assert said[1:] == [*[(n, None, False) for n in (s[0] for s in said[1:-1])], (2, None, True)] and len(said) == 5
    # What cannot be bounded has to run.
    child, each = {"use": "subflow"}, {"use": "python", "scope": ["each"]}
    assert counting._most([[child]], 1) is None and counting._most([[each]], 1) is None
    assert counting._most([[{"use": "python"}, {"use": "read"}], [{"use": "python", "retry": {"max_attempts": 4}}]], 3) == 15


def test_a_project_that_cannot_be_counted_says_why(tmp_path, directory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(toolchain, "_HOME", tmp_path / "none")
    said = []
    counting._count(directory, None, lambda started=0, why=None, done=True: said.append(why), said.append)
    assert len(said) == 1 and "limacharlie workflow tool install" in said[0]


@pytest.mark.parametrize("printed, late, expected", [
    ('{"started": 3, "why": null, "done": false}\n{"started": 9, "why": null, "done": true}\n', False, Count(9)),
    ('{"started": 3, "why": null, "done": false}\n{"star', False, Count(3, "it ended before its last case")),
    ('{"started": 3, "why": null, "done": false}\n', True, Count(3, "it did not end in 300 seconds")),
    ("", False, Count(0, "it could not run")),
])
def test_the_answer_of_the_process_that_counts(tmp_path, monkeypatch, printed, late, expected):
    seen = {}

    def process(args, **options):
        seen.update(options)
        if late:
            raise subprocess.TimeoutExpired(args, options["timeout"], output=printed.encode())
        return subprocess.CompletedProcess(args, 0, printed.encode())

    for name in ("LC_API_KEY", "LC_JWT", "LC_OID", "LC_LOGS_TOKEN", "LC_CREDS_FILE", "LC_CONFIG_DIR", "SOME_TOKEN"):
        monkeypatch.setenv(name, "secret")
    monkeypatch.setattr(counting.subprocess, "run", process)
    assert count(tmp_path) == expected
    assert "secret" not in seen["env"].values() and seen["env"]["PATH"] == os.environ["PATH"]
    assert not os.path.exists(seen["env"]["LC_CREDS_FILE"])
