"""scripts/org_emergency_stop.py against an in-memory cloud."""

import importlib.util
import json
import pathlib
import threading

import pytest

from limacharlie.client import Client
from limacharlie.errors import ApiError, PermissionDeniedError, RateLimitError

SCRIPT = pathlib.Path(__file__).parents[2] / "scripts" / "org_emergency_stop.py"
A = "aaaaaaaa-0000-4000-8000-000000000001"
B = "bbbbbbbb-0000-4000-8000-000000000002"
C = "cccccccc-0000-4000-8000-000000000003"
GID = "group-1"
LINUX, WINDOWS, MACOS, ADAPTER = 0x20000000, 0x10000000, 0x30000000, 0x90000000
ALL_PERMISSIONS = ["org.get", "module.update", "sensor.list", "sensor.tag"]


# Loaded with this file, so that both have the same SDK classes: other tests
# import the SDK again.
_spec = importlib.util.spec_from_file_location("org_emergency_stop", SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


class NoWait(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


class Cloud:
    """Answers the API routes the script uses, and keeps what it changed."""

    def __init__(self, state_path):
        self.state_path = state_path
        self.versions = {A: "lc_sensor_5.6.1", B: "lc_sensor_5.3.24", C: "none"}
        self.names = {A: "org-a", B: "org-b", C: "org-c"}
        self.permissions = {oid: list(ALL_PERMISSIONS) for oid in self.versions}
        self.sensors = {A: {}, B: {}, C: {}}
        self.writes = []
        self.requests = 0
        self.user_credentials = False
        self.errors = {}  # (verb, url) -> errors to raise, in order
        self.lock = threading.Lock()

    def add(self, oid, sid, tags=(), plat=LINUX, kind="endpoint"):
        self.sensors[oid][sid] = {
            "sid": sid, "tags": list(tags), "plat": plat, "sensor_kind": kind, "is_online": True}

    def tags(self, sid):
        return sorted(next(s[sid] for s in self.sensors.values() if sid in s)["tags"])

    def on_disk(self):
        return json.loads(self.state_path.read_text())["orgs"]

    def request(self, client, verb, url, params=None, query_params=None, **_):
        with self.lock:
            self.requests += 1
            pending = self.errors.get((verb, url))
            if pending:
                raise pending.pop(0)
            if verb != "GET":
                self.writes.append((verb, url, params or query_params))
            return self.route(client, verb, url, params, query_params or {})

    def route(self, client, verb, url, params, query):
        head, _, tail = url.partition("/")
        if url == "who" and self.user_credentials:
            return {"user_perms": self.permissions}
        if url == "who":
            return {"orgs": [client.oid], "perms": self.permissions[client.oid]}
        if url == "user/orgs":
            return {"orgs": [{"oid": o, "name": n} for o, n in self.names.items()], "total": len(self.names)}
        if url == f"groups/{GID}":
            return {"group": {"orgs": [{"org_id": o, "org_name": self.names[o]} for o in (A, B)]}}
        if head == "orgs":
            return {"name": self.names[tail], "sensor_version": self.versions[tail]}
        if head == "sensors":
            # One sensor per page, so that a missed page is a missed sensor.
            sids = sorted(self.sensors[tail])
            at = int(query.get("continuation_token", 0))
            page = {"sensors": [
                {**self.sensors[tail][s], **({} if query.get("with_tags") else {"tags": None})} for s in sids[at:at + 1]]}
            if at + 1 < len(sids):
                page["continuation_token"] = str(at + 1)
            return page
        if head == "modules" and verb == "POST":
            if query.get("is_sleep"):
                if self.versions[tail] != "none":
                    assert self.on_disk()[tail]["version"] == self.versions[tail].removeprefix("lc_sensor_")
                self.versions[tail] = "none"
            else:
                self.versions[tail] = "lc_sensor_" + query["specific_version"]
            return {}
        if tail == "tags":
            sensor = self.sensors[client.oid][head]
            assert head in self.on_disk()[client.oid]["sensors"]
            if verb == "POST":
                sensor["tags"] = sorted({*sensor["tags"], params["tags"]})
            else:
                sensor["tags"] = [t for t in sensor["tags"] if t != params["tag"]]
            return {}
        raise AssertionError(f"unexpected request {verb} {url}")


@pytest.fixture
def state_path(tmp_path):
    return tmp_path / "state.json"


@pytest.fixture
def cloud(monkeypatch, state_path):
    cloud = Cloud(state_path)
    monkeypatch.setenv("LC_OID", A)
    monkeypatch.setenv("LC_API_KEY", "00000000-0000-4000-8000-000000000000")
    monkeypatch.setattr(Client, "request", lambda self, *a, **k: cloud.request(self, *a, **k))
    monkeypatch.setattr(Client, "refresh_jwt", lambda self, *a, **k: None)
    return cloud


@pytest.fixture
def run(monkeypatch, cloud, state_path):
    """Run the script at a terminal where the person types `answer`."""
    monkeypatch.setattr(script, "INTERRUPTED", NoWait())

    def _run(*argv, answer=None, terminal=True):
        monkeypatch.setattr(script.sys.stdin, "isatty", lambda: terminal, raising=False)

        def typed(_prompt):
            assert answer is not None, "unexpected confirmation prompt"
            return answer
        monkeypatch.setattr("builtins.input", typed)
        if "--execute" in argv or argv[0] == "resume":
            argv = (*argv, "--state", str(state_path))
        return script.main(list(argv))
    return _run


@pytest.mark.parametrize("user_credentials", [False, True])
def test_dry_run_changes_nothing_and_names_what_is_wrong(run, cloud, state_path, capsys, user_credentials):
    cloud.user_credentials = user_credentials
    cloud.add(A, "a1", ["lc:stable"])
    cloud.add(A, "a2", ["lc:stable"], plat=ADAPTER, kind="feed")
    cloud.permissions[B].remove("module.update")
    assert run("stop", "--oid", A, "--oid", B) == 1
    out = capsys.readouterr().out
    assert "1 endpoint with tags that would keep it running" in out
    assert "1 other sensor (adapters, browsers): NOT stopped" in out
    assert "org-b [" + B + "]: missing permissions: module.update" in out
    assert "org-a [" + A + "]: missing" not in out
    assert cloud.writes == []
    assert not state_path.exists()


def test_dry_run_shows_what_still_runs_and_what_is_isolated(run, cloud, capsys):
    for sid, version, online in [
            ("awake", "lc_sensor_5.6.1", True), ("offline", "lc_sensor_5.6.1", False),
            ("asleep", "none", True), ("asleep-by-tag", "org-version", True), ("new", None, True)]:
        cloud.add(C, sid)
        cloud.sensors[C][sid].update(version=version, is_online=online)
    cloud.sensors[C]["awake"]["should_isolate"] = True
    assert run("stop", "--oid", C) == 0
    out = capsys.readouterr().out
    assert "asleep, 5 endpoints (4 online, 1 running)" in out
    assert "1 endpoint isolated from the network" in out


def test_execute_needs_a_terminal(run, cloud):
    assert run("stop", "--oid", A, "--execute", terminal=False, answer="STOP 1 ORG") == 2
    assert cloud.requests == 0


@pytest.mark.parametrize("answer", ["", "yes", "STOP", "STOP 1 ORG", "stop 2 orgs"])
def test_any_other_answer_cancels(run, cloud, state_path, answer):
    assert run("stop", "--group", GID, "--execute", answer=answer) == 2
    assert cloud.writes == []
    assert not state_path.exists()


def test_stop_then_resume_restores_every_org_and_tag(run, cloud):
    cloud.add(A, "plain", ["prod"])
    cloud.add(A, "stable", ["lc:stable", "prod"], plat=WINDOWS)
    cloud.add(A, "pinned", ["lc:version:5.5.1", "lc:limit-update"], plat=MACOS)
    cloud.add(A, "adapter", ["lc:stable"], plat=ADAPTER, kind="feed")
    cloud.add(B, "held", ["lc:limit-update"])
    cloud.add(B, "sleeping", ["lc:sleeper", "latest"])
    cloud.add(C, "awake-in-sleeping-org", ["experimental"])
    versions = dict(cloud.versions)
    tags = {sid: cloud.tags(sid) for s in cloud.sensors.values() for sid in s}

    assert run("stop", "--all-orgs", "--execute", answer="STOP 3 ORGS") == 0
    assert set(cloud.versions.values()) == {"none"}
    assert cloud.tags("plain") == ["prod"]
    assert cloud.tags("stable") == ["lc:sleeper", "lc:stable", "prod"]
    assert cloud.tags("pinned") == ["lc:sleeper", "lc:version:5.5.1"]
    assert cloud.tags("adapter") == ["lc:stable"]
    assert cloud.tags("held") == []
    assert cloud.tags("sleeping") == ["latest", "lc:sleeper"]
    assert cloud.tags("awake-in-sleeping-org") == ["experimental", "lc:sleeper"]

    assert run("resume") == 0  # Dry run.
    assert set(cloud.versions.values()) == {"none"}
    assert run("resume", "--execute", answer="RESUME 3 ORGS") == 0
    assert cloud.versions == versions
    assert {sid: cloud.tags(sid) for sid in tags} == tags

    cloud.writes.clear()
    assert run("resume", "--execute") == 0
    assert cloud.writes == []


def test_a_failed_stop_can_be_repeated_without_losing_the_version(run, cloud, capsys):
    cloud.add(A, "s1", ["lc:stable"])
    cloud.errors[("POST", f"modules/{B}")] = [PermissionDeniedError("no")]
    cloud.errors[("POST", "s1/tags")] = [PermissionDeniedError("no")]
    assert run("stop", "--group", GID, "--execute", answer="STOP 2 ORGS") == 1
    assert "2 organizations with a problem" in capsys.readouterr().out
    assert cloud.versions[A] == "none" and cloud.versions[B] == "lc_sensor_5.3.24"

    assert run("stop", "--group", GID, "--execute", answer="STOP 2 ORGS") == 0
    assert cloud.versions[A] == cloud.versions[B] == "none"
    assert cloud.tags("s1") == ["lc:sleeper", "lc:stable"]

    assert run("resume", "--execute", answer="RESUME 2 ORGS") == 0
    assert cloud.versions[A] == "lc_sensor_5.6.1" and cloud.versions[B] == "lc_sensor_5.3.24"
    assert cloud.tags("s1") == ["lc:stable"]


def test_a_failed_resume_can_be_repeated(run, cloud):
    cloud.add(A, "s1", ["lc:stable"])
    run("stop", "--group", GID, "--execute", answer="STOP 2 ORGS")
    cloud.errors[("DELETE", "s1/tags")] = [PermissionDeniedError("no")]
    cloud.errors[("POST", f"modules/{B}")] = [PermissionDeniedError("no")]
    assert run("resume", "--execute", answer="RESUME 2 ORGS") == 1
    assert cloud.versions[B] == "none"
    assert run("resume", "--execute", answer="RESUME 2 ORGS") == 0
    assert cloud.versions[B] == "lc_sensor_5.3.24"
    assert cloud.tags("s1") == ["lc:stable"]


def test_a_second_stop_after_a_resume_records_the_new_version(run, cloud):
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    run("resume", "--execute", answer="RESUME 1 ORG")
    cloud.versions[A] = "lc_sensor_5.7.0"
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    run("resume", "--execute", answer="RESUME 1 ORG")
    assert cloud.versions[A] == "lc_sensor_5.7.0"


def test_a_stop_right_after_a_resume_keeps_the_version(run, cloud):
    """The cloud can still answer "none" for a moment after a resume."""
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    run("resume", "--execute", answer="RESUME 1 ORG")
    cloud.versions[A] = "none"
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    assert run("resume", "--execute", answer="RESUME 1 ORG") == 0
    assert cloud.versions[A] == "lc_sensor_5.6.1"


@pytest.mark.parametrize("error", [KeyboardInterrupt, ZeroDivisionError])
def test_a_run_cut_short_says_how_to_continue(run, cloud, state_path, capsys, error):
    cloud.add(A, "s1", ["lc:stable"])
    cloud.errors[("POST", "s1/tags")] = [error()]
    if error is KeyboardInterrupt:
        assert run("stop", "--oid", A, "--execute", answer="STOP 1 ORG") == 130
    else:
        with pytest.raises(error):
            run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    assert f"with --state {state_path}" in capsys.readouterr().out
    assert script.INTERRUPTED.is_set()
    script.INTERRUPTED.clear()
    assert run("stop", "--oid", A, "--execute", answer="STOP 1 ORG") == 0
    assert run("resume", "--execute", answer="RESUME 1 ORG") == 0
    assert cloud.versions[A] == "lc_sensor_5.6.1" and cloud.tags("s1") == ["lc:stable"]


def test_resume_keeps_a_version_chosen_since_the_stop(run, cloud):
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    cloud.versions[A] = "lc_sensor_5.7.0"
    assert run("resume", "--execute", answer="RESUME 1 ORG") == 0
    assert cloud.versions[A] == "lc_sensor_5.7.0"


def test_resume_does_not_trust_an_old_answer_about_the_version(run, cloud):
    """Right after a stop, the cloud can still answer with the version from before it."""
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    cloud.versions[A] = "lc_sensor_5.6.1"
    cloud.writes.clear()
    assert run("resume", "--execute", answer="RESUME 1 ORG") == 0
    assert ("POST", f"modules/{A}", {"specific_version": "5.6.1"}) in cloud.writes


def test_resume_with_an_unknown_version_needs_one(run, cloud):
    cloud.versions[A] = ""
    run("stop", "--oid", A, "--execute", answer="STOP 1 ORG")
    assert run("resume", "--execute") == 1
    assert cloud.versions[A] == "none"
    assert run("resume", "--version", "lc_sensor_5.6.1", "--execute", answer="RESUME 1 ORG") == 0
    assert cloud.versions[A] == "lc_sensor_5.6.1"


def test_exclude_oid(run, cloud):
    assert run("stop", "--group", GID, "--exclude-oid", C, "--execute", answer="STOP 2 ORGS") == 2
    assert cloud.writes == []
    assert run("stop", "--group", GID, "--exclude-oid", B, "--execute", answer="STOP 1 ORG") == 0
    assert cloud.versions[A] == "none" and cloud.versions[B] == "lc_sensor_5.3.24"


def test_an_unreadable_org_does_not_hold_back_the_others(run, cloud):
    cloud.errors[("GET", f"orgs/{B}")] = [PermissionDeniedError("no")]
    assert run("stop", "--group", GID, "--execute", answer="STOP 1 ORG") == 1
    assert cloud.versions[A] == "none" and cloud.versions[B] == "lc_sensor_5.3.24"


def test_rate_limits_and_short_outages_are_waited_out(run, cloud):
    cloud.errors[("POST", f"modules/{A}")] = [
        *[RateLimitError(retry_after=30) for _ in range(6)],
        ApiError("unavailable", code=503), ConnectionResetError(),
    ]
    assert run("stop", "--oid", A, "--execute", answer="STOP 1 ORG") == 0
    assert cloud.versions[A] == "none"


def test_a_file_that_is_not_a_state_file_is_refused(run, cloud, state_path):
    state_path.write_text('{"orgs": {}}')
    assert run("stop", "--oid", A, "--execute", answer="STOP 1 ORG") == 2
    assert run("resume") == 2
    assert cloud.writes == []
