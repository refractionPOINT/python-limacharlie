"""Emergency stop for LimaCharlie endpoint sensors, across one or many organizations.

    stop     Unload the sensor's active components on every Windows, macOS and
             Linux endpoint of the selected organizations. Only the small agent
             on disk keeps running, connected to the cloud. No telemetry, no
             detection, no response until you resume.
    resume   Put back what "stop" changed, from the state file it wrote.

Both are a DRY RUN unless you add --execute. With --execute, the script asks you
to type a confirmation in an interactive terminal. There is no way around that
prompt: this turns endpoint protection off, so a person has to decide it.

    python scripts/org_emergency_stop.py stop --all-orgs
    python scripts/org_emergency_stop.py stop --all-orgs --execute
    python scripts/org_emergency_stop.py resume --state FILE --execute

Read doc/emergency-stop.md before you need it: it says what this does not stop,
and what to do when the LimaCharlie cloud itself is the problem.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.client import HTTPException
from typing import Any

from limacharlie.client import Client
from limacharlie.errors import LimaCharlieError, NotFoundError, RateLimitError
from limacharlie.sdk.organization import Organization
from limacharlie.sdk.sensor import Sensor

STATE_FORMAT = 1
ASLEEP = "none"
SLEEP_TAG = "lc:sleeper"
SLEEP_TAGS = {SLEEP_TAG, "lc:sleep"}
# A sensor with one of these follows its own version, not the organization's.
VERSION_TAGS = {"latest", "lc:latest", "lc:stable", "experimental", "lc:experimental"}
VERSION_TAG_PREFIX = "lc:version:"
# Keeps the running components loaded until the sensor restarts.
HOLD_TAG = "lc:limit-update"
ENDPOINT_PLATFORMS = {0x10000000, 0x20000000, 0x30000000}  # Windows, Linux, macOS

PERMISSIONS = ("org.get", "module.update", "sensor.list", "sensor.tag")
WORKERS = 16
# Waking an organization makes the cloud rebuild its sensor packages, one
# organization at a time. More parallel requests would only time out.
WAKE_WORKERS = 4
RATE_LIMIT_PATIENCE_SECONDS = 900
MAX_TRANSIENT_FAILURES = 4

REQUEST_TIMEOUT_SECONDS = 120

ERRORS = (LimaCharlieError, OSError, HTTPException)
# Set when the run is cut short, so that no worker keeps waiting to retry.
INTERRUPTED = threading.Event()


class Abort(Exception):
    """Stop before changing anything, with a message for the user."""


def clean(value: Any) -> str:
    """Names come from the platform: keep control characters off the terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(value))


def first_line(error: BaseException) -> str:
    return clean((str(error).splitlines() or [""])[0] or type(error).__name__)


def plain_version(value: str | None) -> str:
    """'lc_sensor_5.6.1' and 'lc_sensor_5.6.1.zip' -> '5.6.1', the form the API takes."""
    return (value or "").strip().removeprefix("lc_sensor_").removesuffix(".zip")


def call(fn: Callable[[], Any]) -> Any:
    """Run one idempotent API call, waiting out rate limits and short outages."""
    give_up_at = time.monotonic() + RATE_LIMIT_PATIENCE_SECONDS
    failures = 0
    while True:
        try:
            return fn()
        except RateLimitError as e:
            wait = (e.retry_after or 10) + random.uniform(0, 5)
            if time.monotonic() + wait > give_up_at:
                raise
        except ERRORS as e:
            transient = (
                not isinstance(e, LimaCharlieError)
                or (e.status_code or 0) >= 500
                or getattr(e, "unanswered", False)
            )
            failures += 1
            if not transient or failures >= MAX_TRANSIENT_FAILURES:
                raise
            wait = 2 ** failures
        if INTERRUPTED.wait(wait):
            raise LimaCharlieError("Interrupted.")


def in_parallel(
    fn: Callable[..., Any], items: Iterable[tuple], workers: int = WORKERS,
) -> Iterable[tuple[tuple, Any, Exception | None]]:
    """Yield (item, result, error) as each fn(*item) finishes."""
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(fn, *item): item for item in items}
        for future in as_completed(futures):
            try:
                yield futures[future], future.result(), None
            except ERRORS as e:
                yield futures[future], None, e
    except BaseException:
        INTERRUPTED.set()
        raise
    finally:
        # Let the requests in flight finish, start no other.
        pool.shutdown(wait=True, cancel_futures=True)


class Api:
    """The few SDK calls this script makes, with one client per organization."""

    def __init__(self, environment: str | None) -> None:
        self._environment = environment
        self._orgs: dict[str, Organization] = {}
        self._lock = threading.Lock()

    def org(self, oid: str) -> Organization:
        with self._lock:
            if oid not in self._orgs:
                self._orgs[oid] = Organization(Client(oid=oid, environment=self._environment, timeout=REQUEST_TIMEOUT_SECONDS))
            return self._orgs[oid]

    def _user(self) -> Organization:
        # A token for the user alone: no organization is selected yet.
        client = Client(environment=self._environment, timeout=REQUEST_TIMEOUT_SECONDS)
        call(lambda: client.refresh_jwt(oid_override="-"))
        return Organization(client)

    def all_orgs(self) -> dict[str, str]:
        user = self._user()
        listed = call(user.list_accessible_orgs)
        names = listed.get("names") or {}
        return {oid: names.get(oid, "") for oid in listed.get("orgs") or []}

    def group_orgs(self, gid: str) -> dict[str, str]:
        user = self._user()
        group = call(lambda: user.get_group(gid))
        return {o["org_id"]: o.get("org_name") or "" for o in (group.get("group") or {}).get("orgs") or []}

    def info(self, oid: str) -> dict[str, Any]:
        return call(self.org(oid).get_info)

    def missing_permissions(self, oid: str) -> list[str]:
        who = call(self.org(oid).who_am_i)
        if "user_perms" in who:
            held = who["user_perms"].get(oid) or []
        else:
            held = (who.get("perms") or []) if oid in (who.get("orgs") or []) else []
        return [p for p in PERMISSIONS if p not in held]

    def sensors(self, oid: str) -> list[dict[str, Any]]:
        client = self.org(oid).client
        found: list[dict[str, Any]] = []
        query = {"with_tags": "true"}
        while True:
            page = call(lambda: client.request("GET", f"sensors/{oid}", query_params=dict(query)))
            found.extend(page.get("sensors") or [])
            token = page.get("continuation_token")
            if not token:
                return found
            query["continuation_token"] = token

    def sleep(self, oid: str) -> None:
        call(lambda: self.org(oid).set_sensor_version(is_sleep=True))

    def set_version(self, oid: str, version: str) -> None:
        call(lambda: self.org(oid).set_sensor_version(version=version))

    def change_tags(self, oid: str, sid: str, add: list[str], remove: list[str]) -> None:
        sensor = Sensor(self.org(oid), sid)
        try:
            for tag in add:
                call(lambda: sensor.add_tag(tag))
            for tag in remove:
                call(lambda: sensor.remove_tag(tag))
        except NotFoundError:
            pass  # Deleted since it was listed.


def is_endpoint(sensor: dict[str, Any]) -> bool:
    return sensor.get("sensor_kind", "endpoint") == "endpoint" and sensor.get("plat") in ENDPOINT_PLATFORMS


def is_running(sensor: dict[str, Any]) -> bool:
    """Whether it is online with its components loaded, as of its last check-in."""
    # A sleeping sensor reports "none", or "org-version" when a tag put it to sleep.
    return bool(sensor.get("is_online")) and (sensor.get("version") or "").startswith("lc_sensor_")


def tag_changes(sensor: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The tags (to add, to remove) for this sensor to follow its organization to sleep."""
    tags = sensor.get("tags") or []
    own_version = any(t in VERSION_TAGS or t.startswith(VERSION_TAG_PREFIX) for t in tags)
    add = [SLEEP_TAG] if own_version and not SLEEP_TAGS.intersection(tags) else []
    remove = [HOLD_TAG] if HOLD_TAG in tags else []
    return add, remove


class State:
    """What "resume" needs. Always on disk before the change it describes."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.orgs: dict[str, dict[str, Any]] = {}
        self.exists = os.path.exists(path)
        if self.exists:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if data["format"] != STATE_FORMAT:
                    raise ValueError(f"unknown format {data['format']!r}")
                self.orgs = data["orgs"]
            except (ValueError, KeyError, TypeError) as e:
                raise Abort(f"{path} is not a state file of this script: {e}") from e

    def save(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        fd, temporary = tempfile.mkstemp(dir=directory, prefix=".emergency-stop-")  # Mode 0600.
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"format": STATE_FORMAT, "orgs": self.orgs}, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise
        self.exists = True

    def record_version(self, oid: str, name: str, version: str) -> None:
        entry = self.orgs.setdefault(oid, {"version": version, "sensors": {}})
        if entry.get("resumed"):
            entry["sensors"] = {}
        if version not in ("", ASLEEP):
            # Otherwise it is our own earlier stop, or an old answer from before a
            # resume: never lose the real version to it.
            entry["version"] = version
        entry["resumed"] = False
        entry["name"] = name

    def record_tags(self, oid: str, sid: str, add: list[str], remove: list[str]) -> None:
        sensor = self.orgs[oid]["sensors"].setdefault(sid, {"added": [], "removed": []})
        sensor["added"] = sorted({*sensor["added"], *add})
        sensor["removed"] = sorted({*sensor["removed"], *remove})


class Report:
    def __init__(self) -> None:
        self.failed: dict[str, str] = {}

    def fail(self, oid: str, name: str, what: str, error: BaseException | str) -> None:
        reason = first_line(error) if isinstance(error, BaseException) else clean(error)
        self.failed.setdefault(oid, name)
        print(f"  FAILED   {label(oid, name)}: {what}: {reason}")


def label(oid: str, name: str) -> str:
    return f"{clean(name) or '(no name)'} [{oid}]"


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def confirm(action: str, count: int) -> None:
    phrase = f"{action} {plural(count, 'org').upper()}"
    print(f"\nType {phrase} to go ahead, anything else to cancel.")
    try:
        answer = input("> ")
    except EOFError:
        answer = ""
    if answer.strip() != phrase:
        raise Abort("Cancelled. Nothing was changed.")


def read_versions(api: Api, orgs: dict[str, str], report: Report) -> dict[str, str]:
    """Read each organization's name (into orgs) and sensor version."""
    versions: dict[str, str] = {}
    for (oid,), info, error in in_parallel(api.info, [(oid,) for oid in orgs]):
        if error:
            report.fail(oid, orgs[oid], "cannot read the organization, it is left out", error)
            continue
        orgs[oid] = info.get("name") or orgs[oid]
        versions[oid] = plain_version(info.get("sensor_version"))
    return versions


def selected_orgs(api: Api, args: argparse.Namespace) -> dict[str, str]:
    if args.all_orgs:
        orgs = api.all_orgs()
    elif args.group:
        orgs = api.group_orgs(args.group)
    else:
        orgs = dict.fromkeys(args.oid, "")
    unknown = set(args.exclude_oid) - set(orgs)
    if unknown:
        # A typo here would stop an organization that must keep running.
        raise Abort(f"--exclude-oid is not in the selection: {', '.join(sorted(unknown))}")
    orgs = {oid: name for oid, name in orgs.items() if oid not in args.exclude_oid}
    if not orgs:
        raise Abort("No organization selected.")
    return orgs


def preview_org(api: Api, oid: str) -> tuple[list[str], list[dict[str, Any]]]:
    missing = api.missing_permissions(oid)
    return missing, [] if "sensor.list" in missing else api.sensors(oid)


def preview_stop(api: Api, orgs: dict[str, str], versions: dict[str, str], report: Report) -> None:
    for (_, oid), result, error in in_parallel(preview_org, [(api, oid) for oid in versions]):
        if error:
            report.fail(oid, orgs[oid], "cannot check it", error)
            continue
        missing, sensors = result
        endpoints = [s for s in sensors if is_endpoint(s)]
        online = sum(1 for s in endpoints if s.get("is_online"))
        exceptions = sum(1 for s in endpoints if any(tag_changes(s)))
        others = len(sensors) - len(endpoints)
        isolated = sum(1 for s in endpoints if s.get("is_isolated") or s.get("should_isolate"))
        state = "asleep" if versions[oid] == ASLEEP else f"version {versions[oid] or 'unknown'}"
        print(
            f"  {label(oid, orgs[oid])}: {state}, {plural(len(endpoints), 'endpoint')}"
            f" ({online} online, {sum(map(is_running, endpoints))} running)")
        if isolated:
            print(f"    {plural(isolated, 'endpoint')} isolated from the network: 'stop' can give the network access back")
        if exceptions:
            print(f"    {plural(exceptions, 'endpoint')} with tags that would keep it running: 'stop' changes these tags")
        if others:
            print(f"    {plural(others, 'other sensor')} (adapters, browsers): NOT stopped by this script")
        if missing:
            report.fail(oid, orgs[oid], "missing permissions", ", ".join(missing))


def stop(api: Api, args: argparse.Namespace) -> int:
    report = Report()
    orgs = selected_orgs(api, args)
    print(f"Reading {plural(len(orgs), 'organization')}...")
    versions = read_versions(api, orgs, report)
    if not args.execute:
        preview_stop(api, orgs, versions, report)
        print("\nDry run: nothing was changed. Add --execute to stop these sensors.")
        return finish(report)
    if not versions:
        return finish(report)

    path = args.state or f"emergency-stop-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    state = State(path)
    for oid in sorted(versions, key=lambda o: orgs[o].lower()):
        note = ""
        if versions[oid] == ASLEEP:
            if state.orgs.get(oid, {}).get("version", ASLEEP) == ASLEEP:
                note = "  ALREADY ASLEEP: 'resume' will leave it asleep. If this script stopped it, use --state with that run's file"
        print(f"  {label(oid, orgs[oid])}: version {versions[oid] or 'unknown'}{note}")
    print("\nThis turns off telemetry, detection and response on every endpoint of the organizations above.")
    print("Endpoints that LimaCharlie isolated from the network can get their network access back.")
    confirm("STOP", len(versions))

    for oid, version in versions.items():
        state.record_version(oid, orgs[oid], version)
    state.save()
    print(f"State file: {state.path}\nKeep it: 'resume' needs it.\n")

    try:
        stopped = []
        for (oid,), _, error in in_parallel(api.sleep, [(oid,) for oid in versions]):
            if error:
                report.fail(oid, orgs[oid], "cannot stop it", error)
            else:
                stopped.append(oid)
                print(f"  stopped  {label(oid, orgs[oid])}")

        # Every organization is on its way down. Now the endpoints whose tags keep them up.
        changes = []
        for (oid,), sensors, error in in_parallel(api.sensors, [(oid,) for oid in stopped]):
            if error:
                report.fail(oid, orgs[oid], "cannot look for endpoints that ignore the stop", error)
                continue
            org_changes = [(oid, s["sid"], *tag_changes(s)) for s in sensors if is_endpoint(s) and any(tag_changes(s))]
            for change in org_changes:
                state.record_tags(*change)
            if org_changes:
                state.save()
                changes.extend(org_changes)
        apply_tags(api, orgs, changes, report)
    except BaseException:
        print("\nCut short: only part of the organizations are stopped.")
        print(f"To continue, run the same command again with --state {state.path}")
        raise

    print("\nOnline endpoints unload within about 10 to 20 minutes, offline ones when they reconnect.")
    if report.failed:
        print(f"To retry, run the same command again with --state {state.path}")
    print(f"To undo: python {sys.argv[0]} resume --state {state.path} --execute")
    return finish(report)


def apply_tags(api: Api, orgs: dict[str, str], changes: list[tuple], report: Report) -> set[str]:
    """Apply (oid, sid, add, remove) changes. Returns the organizations with a failure."""
    failed: set[str] = set()
    done = 0
    for (oid, sid, _, _), _, error in in_parallel(api.change_tags, changes):
        if error:
            failed.add(oid)
            report.fail(oid, orgs[oid], f"cannot change the tags of sensor {sid}", error)
        else:
            done += 1
    if changes:
        print(f"  changed the tags of {done} of {plural(len(changes), 'endpoint')}")
    return failed


def resume(api: Api, args: argparse.Namespace) -> int:
    report = Report()
    state = State(args.state)
    if not state.exists:
        raise Abort(f"No such state file: {args.state}")
    unknown = set(args.oid) - set(state.orgs)
    if unknown:
        raise Abort(f"Not in the state file: {', '.join(sorted(unknown))}")
    orgs = {
        oid: entry.get("name", "") for oid, entry in state.orgs.items()
        if not entry.get("resumed") and (not args.oid or oid in args.oid)
    }
    if not orgs:
        print("Everything selected in this state file is already resumed.")
        return 0

    print(f"Reading {plural(len(orgs), 'organization')}...")
    versions = read_versions(api, orgs, report)
    plan: dict[str, str | None] = {}  # The version to set, None to leave it alone.
    for oid in sorted(versions, key=lambda o: orgs[o].lower()):
        recorded, current = state.orgs[oid]["version"], versions[oid]
        if recorded == ASLEEP:
            plan[oid], what = None, "was asleep before the stop, stays asleep"
        elif current not in ("", ASLEEP, recorded):
            # Somebody chose this version since. The recorded version, on the other
            # hand, can be an old answer from just before the stop: set it again.
            plan[oid], what = None, f"already on version {current}, version left as it is"
        elif args.version or recorded:
            plan[oid] = args.version or recorded
            what = f"wake on version {plan[oid]}"
        else:
            report.fail(oid, orgs[oid], "its version before the stop is unknown", "choose one with --version")
            continue
        sensors = len(state.orgs[oid]["sensors"])
        print(f"  {label(oid, orgs[oid])}: {what}" + (f", restore the tags of {plural(sensors, 'endpoint')}" if sensors else ""))
    if not args.execute:
        print("\nDry run: nothing was changed. Add --execute to resume these sensors.")
        return finish(report)
    if not plan:
        return finish(report)
    confirm("RESUME", len(plan))

    try:
        awake = {oid for oid, version in plan.items() if version is None}
        to_wake = [(oid, version) for oid, version in plan.items() if version is not None]
        for (oid, version), _, error in in_parallel(api.set_version, to_wake, WAKE_WORKERS):
            if error:
                report.fail(oid, orgs[oid], f"cannot wake it on version {version}", error)
            else:
                awake.add(oid)
                print(f"  resumed  {label(oid, orgs[oid])} on version {version}")
        changes = [
            (oid, sid, tags["removed"], tags["added"])
            for oid in awake for sid, tags in state.orgs[oid]["sensors"].items()
        ]
        for oid in awake - apply_tags(api, orgs, changes, report):
            state.orgs[oid]["resumed"] = True
        state.save()
    except BaseException:
        print("\nCut short: run the same command again to continue.")
        raise

    print("\nOnline endpoints load again within about 10 to 20 minutes, offline ones when they reconnect.")
    if report.failed:
        print("To retry, run the same command again.")
    return finish(report)


def finish(report: Report) -> int:
    if not report.failed:
        return 0
    print(f"\n{plural(len(report.failed), 'organization')} with a problem:")
    for oid, name in report.failed.items():
        print(f"  {label(oid, name)}")
    return 1


def oid_type(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an organization ID: {value!r}") from None


def version_type(value: str) -> str:
    version = plain_version(value)
    if not version or version == ASLEEP:
        raise argparse.ArgumentTypeError("expected a sensor version, like 5.6.1")
    return version


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--execute", action="store_true", help="make the changes, after a typed confirmation (default: dry run)")
    common.add_argument("--environment", help="credentials environment of the limacharlie configuration file")

    p = commands.add_parser("stop", parents=[common], help="stop the endpoint sensors of the selected organizations")
    scope = p.add_mutually_exclusive_group(required=True)
    scope.add_argument("--oid", action="append", type=oid_type, metavar="OID", help="one organization (repeatable)")
    scope.add_argument("--group", metavar="GID", help="every organization of an organization group you own")
    scope.add_argument("--all-orgs", action="store_true", help="every organization your user can access")
    p.add_argument("--exclude-oid", action="append", type=oid_type, default=[], metavar="OID", help="leave this organization out (repeatable)")
    p.add_argument("--state", metavar="FILE", help="state file to write, or to continue from (default: a new file in this directory)")

    p = commands.add_parser("resume", parents=[common], help="undo a stop, from its state file")
    p.add_argument("--state", metavar="FILE", required=True, help="state file written by 'stop'")
    p.add_argument("--oid", action="append", type=oid_type, default=[], metavar="OID", help="resume only this organization (repeatable)")
    p.add_argument("--version", type=version_type, help="wake on this sensor version, not on the one from before the stop")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.execute and not sys.stdin.isatty():
            raise Abort("--execute needs a person at an interactive terminal. Nothing was changed.")
        return {"stop": stop, "resume": resume}[args.command](Api(args.environment), args)
    except Abort as e:
        print(e, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except ERRORS as e:
        print(f"Error: {clean(e)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
