"""Publications while the service has no room, and with a lock of another toolchain. Offline only."""

import json
import time as clock_of_the_machine
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from limacharlie import cli as cli_module
from limacharlie.commands import workflow
from limacharlie.cli import cli
from limacharlie.sdk import _workflow_http as http
from limacharlie.sdk import _workflow_packages as packages
from limacharlie.sdk.workflows import WorkflowsError
from limacharlie.workflow import package_sha256, release
from limacharlie.workflow.contract import canonical, loads
from limacharlie.workflow.generation import PINS
from tests.unit.test_sdk_workflows import STORAGE, _upload, directory, sdk, send, upload_env  # noqa: F401
from tests.unit.test_workflow_project import install  # noqa: F401
from tests.unit.test_workflow_project import project as local_project  # noqa: F401

BUSY = 503, canonical(
    {"error_code": "unavailable", "reason_code": "CAPACITY_BUSY", "retryable": True, "retry_after_ms": 10000,
     "message": "16 builds of the organization wait"}
)
LIMITED = 429, canonical(
    {"error_code": "budget_exceeded", "reason_code": "LIMIT_REACHED", "retryable": True, "retry_after_ms": 60000,
     "message": "the limit of requests is reached", "error": "api quota exceeded"}
)


@pytest.fixture
def pauses(monkeypatch):
    """A clock that only a pause moves. Holds the length of each pause."""
    slept, start = [], clock_of_the_machine.time()
    clock = SimpleNamespace(
        monotonic=lambda: float(sum(slept)), time=lambda: start + sum(slept), sleep=slept.append
    )
    monkeypatch.setattr(packages, "time", clock)
    monkeypatch.setattr(http, "time", clock)
    return slept


@pytest.fixture
def service(directory, send, upload_env, pauses):  # noqa: F811
    """What the service answers to an upload and a build, in turn. Every file is taken at once"""
    _, _, _, upload = _upload(STORAGE + "/some-bucket", directory)
    queued = {"state": "queued", "build_id": "build-1", "revision": "1", "package_sha256": package_sha256(directory)}

    class Service:
        def __init__(self):
            self.minutes = 15  # that an upload is good for
            self.uploads, self.builds, self.polls = [], [], []
            self.asked = {"uploads": [], "compile": []}

        def __call__(self, url, verb, body, *args):
            if verb == "PUT":
                return 200, b""
            if verb == "GET":
                self.polls.append(url)
                return 200, canonical(queued)
            kind = url.rsplit("/", 1)[1]
            self.asked[kind].append(loads(body))
            replies = self.uploads if kind == "uploads" else self.builds
            if replies:
                return replies.pop(0)
            if kind == "uploads":
                expires = int((http.time.time() + self.minutes * 60) * 1000)
                return 200, canonical({**upload, "expires_at_ms": expires})
            return 202, canonical(queued)

    send.side_effect = made = Service()
    return made


@pytest.mark.parametrize("refusal, least", [(BUSY, 10), (LIMITED, 60)])
def test_a_busy_service_takes_the_same_requests_later(directory, sdk, service, pauses, refusal, least):  # noqa: F811
    service.uploads[:] = service.builds[:] = [refusal, refusal]
    told = []
    built = sdk.publish(directory, idempotency_key="k", wait=0, on_busy=lambda: told.append(len(pauses)))
    assert built["build_id"] == "build-1"
    for asked in service.asked.values():
        assert len(asked) == 3 and asked[0] == asked[1] == asked[2]
    # Never sooner than the service asks, and not all callers at the same moment.
    assert len(pauses) == 4 and all(least <= p <= least * 1.5 for p in pauses) and len(set(pauses)) > 1
    assert told == [0]


def test_the_pauses_grow_without_a_time_from_the_service(directory, sdk, service, pauses, monkeypatch):  # noqa: F811
    monkeypatch.setattr(packages.random, "uniform", lambda low, high: low)
    unsaid = 503, canonical({"error_code": "unavailable", "reason_code": "CAPACITY_BUSY", "retryable": True})
    service.uploads[:] = [unsaid] * 6
    sdk.publish(directory, idempotency_key="k", wait=0)
    assert pauses == [1, 2, 4, 8, 10, 10]


@pytest.mark.parametrize("wait, most", [(0, 720), (30, 120), (300, 300), (3600, 720)])
def test_a_service_without_room_ends_the_publication(directory, sdk, service, pauses, wait, most):  # noqa: F811
    service.uploads[:] = [BUSY] * 1000
    with pytest.raises(WorkflowsError) as refused:
        sdk.publish(directory, idempotency_key="k", wait=wait)
    assert refused.value.reason_code == "CAPACITY_BUSY" and "16 builds" in str(refused.value)
    assert most - 15 < sum(pauses) <= most
    assert refused.value.hint == "Nothing was uploaded. Publish again later."
    assert not service.asked["compile"]


def test_a_limit_with_a_code_of_a_later_service_is_repeated(directory, sdk, service, pauses):  # noqa: F811
    service.uploads.append((429, canonical({"error_code": "a_later_code", "retryable": True, "retry_after_ms": 20000})))
    assert sdk.publish(directory, idempotency_key="k", wait=0)["build_id"] == "build-1"
    assert len(service.asked["uploads"]) == 2 and pauses[0] >= 20


def test_sending_the_files_is_no_wait_for_room(directory, sdk, service, pauses, monkeypatch):  # noqa: F811
    """A slow line must not use up the time in which the build may find room"""
    monkeypatch.setattr(packages, "_put", lambda *args: pauses.append(60))
    service.builds[:] = [BUSY] * 3
    assert sdk.publish(directory, idempotency_key="k", wait=30)["build_id"] == "build-1"
    assert pauses.count(60) > 2 and len(service.asked["compile"]) == 4


@pytest.mark.parametrize("wait, minutes, hint", [
    (120, 15.5, "same idempotency key in the next 13 minutes, or later with a new one"),
    (0, 12.5, "later, with a new idempotency key"),
])
def test_a_build_without_room_says_which_key_is_good(directory, sdk, service, pauses, wait, minutes, hint, monkeypatch):  # noqa: F811
    monkeypatch.setattr(packages.random, "uniform", lambda low, high: low)
    service.minutes = minutes
    service.builds[:] = [BUSY] * 1000
    with pytest.raises(WorkflowsError, match="unavailable") as refused:
        sdk.publish(directory, idempotency_key="k", wait=wait)
    assert hint in refused.value.hint


def test_a_wait_longer_than_the_upload_lives_needs_a_new_key(directory, sdk, service, pauses):  # noqa: F811
    service.minutes = 10
    service.builds.append((429, canonical({**loads(LIMITED[1]), "retry_after_ms": 20 * 60 * 1000})))
    with pytest.raises(WorkflowsError) as refused:
        sdk.publish(directory, idempotency_key="k", wait=0)
    assert refused.value.hint == "Publish again later, with a new idempotency key." and not pauses


def test_an_upload_that_expires_while_the_build_waits_is_not_sent_again(directory, sdk, service, pauses):  # noqa: F811
    service.minutes = 2
    service.builds[:] = [BUSY] * 1000
    with pytest.raises(WorkflowsError, match="upload_expired.*new idempotency key"):
        sdk.publish(directory, idempotency_key="k", wait=600)
    assert sum(pauses) < 120


@pytest.mark.parametrize("status, answer, code", [
    # The key of an upload that has expired.
    (409, {"error_code": "conflict", "reason_code": "STATE_CHANGED", "field": "idempotency_key", "retryable": False,
           "message": "the upload has expired; publish again with a new idempotency key"}, "conflict"),
    (503, {"error_code": "unavailable", "reason_code": "ENGINE_UNAVAILABLE", "retryable": True}, "unavailable"),
    (503, {"error_code": "unavailable", "reason_code": "CAPACITY_BUSY", "retryable": False}, "unavailable"),
    (503, {}, "outcome_unknown"),
    (504, {}, "outcome_unknown"),
    (429, {"error": "api quota for this route exceeded"}, "budget_exceeded"),
    # A wait of zero says nothing about when.
    (429, {"error_code": "budget_exceeded", "reason_code": "LIMIT_REACHED", "retryable": True, "retry_after_ms": 0,
           "message": "the limit for requests of this kind is reached"}, "budget_exceeded"),
])
def test_any_other_refusal_ends_it(directory, sdk, service, pauses, status, answer, code):  # noqa: F811
    for kind, replies in (("uploads", service.uploads), ("compile", service.builds)):
        for asked in service.asked.values():
            asked.clear()
        replies.append((status, canonical(answer)))
        with pytest.raises(WorkflowsError) as refused:
            sdk.publish(directory, idempotency_key="k", wait=0)
        assert refused.value.error_code == code and len(service.asked[kind]) == 1 and not pauses
        if "message" in answer:
            assert answer["message"] in str(refused.value)
        if status == 429:
            assert "the limit for requests of this kind" in str(refused.value) and "exceeded:" in str(refused.value)


def test_the_text_of_the_gateway_is_no_unknown_field(directory, sdk, service, pauses):  # noqa: F811
    service.uploads[:] = [LIMITED] * 1000
    with pytest.raises(WorkflowsError, match="the limit of requests is reached") as refused:
        sdk.publish(directory, idempotency_key="k", wait=30)
    assert refused.value.reason_code == "LIMIT_REACHED" and refused.value.unknown_fields == []


@pytest.mark.parametrize("status, answer, said", [
    (409, {"error_code": "conflict", "reason_code": "STATE_CHANGED", "field": "idempotency_key", "retryable": False,
           "message": "the upload has expired; publish again with a new idempotency key"}, "with a new idempotency key"),
    # An earlier service.
    (403, {"error_code": "denied"}, "denied"),
])
def test_a_second_publication_after_the_upload_expired_stops_at_the_refusal(directory, sdk, service, pauses, status, answer, said):  # noqa: F811
    assert sdk.publish(directory, idempotency_key="k", wait=0)["build_id"] == "build-1"
    service.uploads.append((status, canonical(answer)))
    with pytest.raises(WorkflowsError, match=said):
        sdk.publish(directory, idempotency_key="k", wait=0)
    # The key is the caller's: no other one is made up for them.
    assert [asked["idempotency_key"] for asked in service.asked["uploads"]] == ["k", "k"]
    assert len(service.asked["compile"]) == 1 and not pauses


def test_the_time_without_room_counts_as_waiting(directory, sdk, service, pauses):  # noqa: F811
    service.uploads[:] = service.builds[:] = [BUSY, BUSY]
    built = sdk.publish(directory, idempotency_key="k", wait=90)
    assert built["ok"] is False and built["reason"] == "wait_timeout" and built["build_id"] == "build-1"
    assert sum(pauses) == pytest.approx(90) and service.polls


# ---- the CLI ----


@pytest.fixture
def publish(directory, sdk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(workflow, "_get_workflows", lambda ctx: sdk)

    def run(*args, terminal=True, output="table"):
        monkeypatch.setattr(workflow, "_at_a_terminal", lambda: terminal)
        return CliRunner(mix_stderr=False).invoke(
            cli, [*args, "--output", output, "workflow", "publish", "--project", str(directory), "--idempotency-key", "k", "--wait", "0"]
        )

    return run


def test_a_terminal_says_once_that_the_service_is_busy(publish, service, pauses):
    for given, times in (({}, 1), ({"terminal": False}, 0)):
        service.uploads[:] = service.builds[:] = [BUSY, BUSY]
        said = publish(**given)
        assert said.exit_code == 0, said.stderr
        assert said.stderr.count("goes on by itself") == times
    service.uploads[:] = [BUSY]
    assert publish("--quiet").stderr == ""


def test_a_publication_that_found_no_room_says_how_to_go_on(publish, service, pauses):
    service.uploads[:] = [BUSY] * 1000
    said = publish()
    assert said.exit_code == 1 and "Nothing was uploaded. Publish again later." in said.stderr
    service.uploads[:] = [BUSY] * 1000
    assert json.loads(publish(terminal=False).stderr)["hint"] == "Nothing was uploaded. Publish again later."


OTHER = {"sha256": "d" * 64, "size": 1, "media_type": "application/json"}


@pytest.mark.parametrize("mine, theirs, said", [
    (6, [6], "The lock is for a toolchain of the service. Run {lock}, then publish again."),
    # One of the generations that the region builds with, but not the newest: the lock is stale for another reason.
    (6, [7, 6], "The lock is for a toolchain of the service. Run {lock}, then publish again."),
    # The region is behind the lock, or has withdrawn its generation.
    (7, [6], "The lock is for a newer toolchain than this region has, which may be in the middle of an update. Publish again in a "
           "few minutes. If it is still refused, run {lock} --generation 6, then publish again."),
    (6, [7], "The service of this region has a newer toolchain than the lock. Run {lock} --upgrade, then publish again."),
    # This limacharlie does not have the newest generation of the region.
    (7, [None, 6], "run {lock} --generation 6, then publish again."),
    (6, [None], "does not have the toolchain of the service, so locking again with it changes nothing. Update it with pip "
              "install --upgrade limacharlie, run {lock} --upgrade, then publish again. If you have the latest version, "
              "the service of this region is not updated yet."),
    (6, WorkflowsError("denied", 403), "Update it with pip install --upgrade limacharlie, run {lock} --upgrade, then publish again."),
    # Somebody with a newer limacharlie locked it.
    (None, [6], "Update it with pip install --upgrade limacharlie, run {lock} --upgrade, then publish again."),
])
@pytest.mark.parametrize("field", ["runtime_id", "lock_sha256"])
@pytest.mark.parametrize("later", [True, False])
def test_a_lock_of_another_version_says_what_to_do(publish, directory, request, sdk, monkeypatch, mine, theirs, said, field, later):  # noqa: F811
    if not later and isinstance(theirs, list):
        theirs = theirs[-1:]  # An older service has one generation and does not know the argument.
    entry = release.table()[0]
    table = {6: {**entry, "epoch": 6}, 7: {**entry, "epoch": 7, "catalog": OTHER}}
    unknown = {**entry, "catalog": {**OTHER, "size": 2}}
    monkeypatch.setattr(release, "table", lambda: list(table.values()))
    path = directory / "workflow.lock"
    lock = loads(path.read_bytes())
    path.write_bytes(canonical({**lock, **{key: table.get(mine, unknown)[key] for key in PINS}}))

    def catalog(generation=None):
        if isinstance(theirs, Exception):
            raise theirs
        if generation and not later:
            raise WorkflowsError("invalid", 400)
        listed = [{key: table.get(epoch, unknown)[key] for key in PINS} for epoch in theirs]
        return {**listed[0], "starters": [], **({"generations": listed} if generation else {})}

    monkeypatch.setattr(sdk, "get_authoring_catalog", catalog)
    # Only now: it holds the digest of the package.
    service = request.getfixturevalue("service")
    refusal = {"error_code": "unprocessable", "reason_code": "UNSUPPORTED_VERSION", "field": field, "retryable": False}
    service.builds.append((422, canonical(refusal)))
    text = " ".join(publish().stderr.split())
    assert said.format(lock=f"limacharlie workflow lock --project {directory}") in text


def test_a_child_of_another_version_is_not_about_this_lock(publish, service, sdk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sdk, "get_authoring_catalog", lambda: pytest.fail("asked"))
    refusal = {"error_code": "unprocessable", "reason_code": "UNSUPPORTED_VERSION", "field": "children.look", "retryable": False,
               "message": "build the child again"}
    service.builds.append((422, canonical(refusal)))
    assert "build the child again" in publish().stderr


def test_a_lock_that_changes_nothing_says_so(local_project):  # noqa: F811
    def lock(*args):
        made = CliRunner(mix_stderr=False).invoke(cli, [*args, "--output", "json", "workflow", "lock", "--project", str(local_project.root)])
        assert made.exit_code == 0, made.stderr
        return made.stderr

    again = lock()
    assert "workflow.lock did not change" in again and "pip install --upgrade limacharlie" in again
    assert lock("--quiet") == ""
    (local_project.root / "workflow.lock").unlink()
    assert lock() == ""


@pytest.mark.parametrize("args, said", [
    (["workflow", "publish"], "Missing option '--idempotency-key'"),
    (["workflow", "init", "--template"], "Option '--template' requires an argument"),
    (["workflow", "publish", "--idempotency-key", "k", "--wait", "soon"], "Invalid value for '--wait': 'soon' is not a valid integer range"),
    (["workflow", "render"], "Missing argument 'NAME'"),
])
def test_a_wrong_command_line_names_the_option(monkeypatch, capsys, args, said):
    monkeypatch.setattr(cli_module.sys, "argv", ["limacharlie", *args])
    with pytest.raises(SystemExit) as ended:
        cli_module.main()
    assert ended.value.code == 1 and capsys.readouterr().err.startswith(f"Error: {said}")
