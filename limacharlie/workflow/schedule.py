"""Check a ``[schedule]`` offline and say when it starts next, by the rules of the service."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, available_timezones

from .contract import canonical
from .shape import mismatch

_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of the month", 1, 31), ("month", 1, 12), ("day of the week", 0, 6))
_KEYS = {"cron", "timezone", "missed", "inputs"}
_SECOND, _MINUTE, _DAY = timedelta(seconds=1), timedelta(minutes=1), timedelta(days=1)
_INPUT_BYTES = 65536


def _number(text: str, name: str) -> int:
    if not re.fullmatch("[0-9]{1,9}", text):
        raise ValueError(f"the {name} has {text!r}, which is not a number")
    return int(text)


def _field(text: str, name: str, low: int, high: int) -> tuple[set[int], bool]:
    """The values of one cron field, and whether it stands for every value"""
    values: set[int] = set()
    every = False
    for part in filter(None, text.split(",")):
        span, *steps = part.split("/")
        first, *last = span.split("-")
        if first == "*":
            start, end, star = low, high, True
        elif len(last) > 1:
            raise ValueError(f"the {name} has {part!r}, which is not a range")
        else:
            start, star = _number(first, name), False
            end = _number(last[0], name) if last else start
        step = 1
        if len(steps) > 1:
            raise ValueError(f"the {name} has {part!r}, with more than one /")
        if steps:
            step = _number(steps[0], name)
            end = end if last else high  # "5/15" goes on to the end.
            star = star and step <= 1
        if step == 0:
            raise ValueError(f"the {name} has {part!r}: a step is 1 or more")
        if not low <= start <= end <= high:
            sunday = " (0 is Sunday)" if high == 6 else ""
            raise ValueError(f"the {name} has {part!r}: it goes from {low} to {high}{sunday}, lowest first")
        values.update(range(start, end + 1, step))
        every = every or star
    return values, every


class NoTimeZones(ValueError):
    """This computer has no time zone data, so nothing here can be said about one"""


class Cron:
    """A five-field cron expression: digits and ``* / , -`` only, as the service takes it.

    When both the day of the month and the day of the week are given, either is enough.

    Raises:
        ValueError: It is not one. The message says which field is wrong.
    """

    def __init__(self, text: str):
        fields = text.split() if isinstance(text, str) else []
        if len(fields) != len(_FIELDS):
            raise ValueError(f"it has {len(fields)} fields, not minute, hour, day of the month, month and day of the week")
        if re.search(r"[A-Za-z@?]", text):
            raise ValueError("it has names or signs that are not supported: use numbers, such as 1-5 for Monday to Friday")
        if not re.fullmatch(r"[0-9*/ ,-]{9,128}", text):
            raise ValueError("it may only have digits, spaces and * / , - and at most 128 characters")
        parsed = [_field(field, *limits) for field, limits in zip(fields, _FIELDS)]
        (self._minutes, _), (self._hours, _), (self._days, days), (self._months, _), (self._weekdays, weekdays) = parsed
        self._both_days = days or weekdays
        # Whether the hours stand for the time in between, and not for a time of day.
        self._every_hour = len(self._hours) == 24 or any(part.startswith("*") for part in fields[1].split(","))

    def _day(self, local: datetime) -> bool:
        day, weekday = local.day in self._days, local.isoweekday() % 7 in self._weekdays
        return day and weekday if self._both_days else day or weekday

    def next(self, after: datetime, zone: tzinfo) -> datetime | None:
        """The first start later than ``after``, in ``zone``. None when there is none in five years.

        Fixed hours are about the time of day: a time that the clocks skip starts
        once, right after the jump, and one that they repeat starts the first time
        only. Hours with a ``*`` go on through the change: a time that is skipped
        has no start, and one that is repeated has two.
        """
        at = after.astimezone(timezone.utc).replace(microsecond=0)
        start = self._through(at, zone) if self._every_hour else self._of_day(at, zone)
        return start and start.astimezone(zone)

    def _through(self, at: datetime, zone: tzinfo) -> datetime | None:
        """The next start of a schedule that goes on through a change of the clocks"""
        offset = _offset(at, zone)
        while (wall := self._on_wall(_wall(at, offset))) is not None:
            start = _moment(wall, offset)
            change = _change(at, start, offset, zone)
            if change is None:
                return start
            # From the change on, itself included, with the offset after it.
            at, offset = change - _SECOND, _offset(change, zone)
        return None

    def _of_day(self, at: datetime, zone: tzinfo) -> datetime | None:
        """The next start of a schedule about the time of day"""
        wall: datetime | None = _wall(at, _offset(at, zone))
        while (wall := self._on_wall(wall)) is not None:
            start = _instant(wall, zone)
            if start > at:  # Not when that time was shown before already, and comes again.
                return start
        return None

    def _on_wall(self, after: datetime) -> datetime | None:
        """The next match on a clock that never changes"""
        first = after.replace(second=0, microsecond=0) + _MINUTE
        limit = (after + _SECOND).year + 5
        day = datetime(first.year, first.month, first.day)
        while day.year <= limit:
            if day.month not in self._months:
                day = datetime(day.year + day.month // 12, day.month % 12 + 1, 1)
                continue
            if self._day(day):
                for hour in sorted(self._hours):
                    for minute in sorted(self._minutes):
                        if (at := day.replace(hour=hour, minute=minute)) >= first:
                            return at
            day += _DAY
        return None


def _offset(moment: datetime, zone: tzinfo) -> timedelta:
    return moment.astimezone(zone).utcoffset() or timedelta()


def _wall(moment: datetime, offset: timedelta) -> datetime:
    return moment.replace(tzinfo=None) + offset


def _moment(wall: datetime, offset: timedelta) -> datetime:
    return (wall - offset).replace(tzinfo=timezone.utc)


def _change(after: datetime, until: datetime, offset: timedelta, zone: tzinfo) -> datetime | None:
    """The first moment later than ``after``, up to ``until``, at which the zone no longer has ``offset``"""
    while after < until:
        end = min(after + _DAY, until)
        if _offset(end, zone) != offset:
            low, high = 0, (end - after) // _SECOND
            while high - low > 1:
                middle = (low + high) // 2
                if _offset(after + middle * _SECOND, zone) == offset:
                    low = middle
                else:
                    high = middle
            return after + high * _SECOND
        after = end
    return None


def _instant(wall: datetime, zone: tzinfo) -> datetime:
    """When the clocks show a time: the first time when they do twice, and the moment they jump over it when they never do"""
    first, second = (wall.replace(tzinfo=zone, fold=fold).utcoffset() or timedelta() for fold in (0, 1))
    start = _moment(wall, first)
    if first >= second:
        return start
    # Skipped: with the offset after the jump it is before it, and with the one before the jump after it.
    return _change(_moment(wall, second), start, first, zone) or start


def _zone(name: Any) -> tzinfo:
    if name == "UTC":
        return timezone.utc
    known = available_timezones()
    if not known:
        raise NoTimeZones("this computer has no time zone data to read schedule.timezone with: pip install tzdata")
    # Exact: a file system that ignores case would find "europe/paris" too, and the service would not.
    if not isinstance(name, str) or name not in known:
        if isinstance(name, str) and (same := next((k for k in known if k.casefold() == name.casefold()), None)):
            raise ValueError(f"schedule.timezone: {name!r} is not a time zone: did you mean {same!r}?")
        raise ValueError(
            f"schedule.timezone: {name!r} is not a time zone that this computer knows: use an IANA name such as "
            "America/Los_Angeles, or UTC. If it is a new one: pip install -U tzdata"
        )
    return ZoneInfo(name)


def next_starts(cron: str, zone: str, *, after: datetime | None = None, count: int = 3) -> list[datetime]:
    """The next starts of a schedule, in its own time zone.

    Args:
        cron: A five-field cron expression.
        zone: An IANA time zone.
        after: Starts later than this. Defaults to now.
        count: How many.

    Raises:
        ValueError: The service refuses the expression or the time zone, or it never starts.
        NoTimeZones: This computer has no time zone data. The expression is right.
    """
    try:
        parsed = Cron(cron)
    except ValueError as exc:
        raise ValueError(f"schedule.cron: {cron!r} is not a cron expression of the service: {exc}") from None
    place = _zone(zone)
    at: datetime | None = after or datetime.now(timezone.utc)
    starts: list[datetime] = []
    while at is not None and len(starts) < count:
        at = parsed.next(at, place)
        if at is not None:
            starts.append(at)
    if not starts:
        raise ValueError(f"schedule.cron: {cron!r} names a date that never comes")
    return starts


def check_schedule(doc: Mapping[str, Any], files: Mapping[str, bytes]) -> None:
    """Refuse a ``[schedule]`` of workflow.toml that the service refuses when a policy selects the package.

    Args:
        doc: The parsed workflow.toml.
        files: The files of the project, for the schema of the inputs.

    Raises:
        ValueError: What is wrong, and where.
    """
    schedule = doc.get("schedule")
    triggers = doc.get("triggers", [])
    if "schedule" not in triggers:
        if schedule is not None:
            raise ValueError('workflow.toml has a [schedule], but triggers does not have "schedule": add it, or remove the table')
        return
    if not isinstance(schedule, dict):
        raise ValueError(
            'the trigger "schedule" needs a [schedule] in workflow.toml, with cron, timezone, missed and inputs'
        )
    if schedule.keys() != _KEYS:
        wrong = [f"{k} is missing" for k in sorted(_KEYS - schedule.keys())]
        wrong += [f"{k} is not one of its fields" for k in sorted(schedule.keys() - _KEYS)]
        raise ValueError(f"[schedule] has cron, timezone, missed and inputs, and nothing else: {', '.join(wrong)}")
    if schedule["missed"] not in ("once", "skip"):
        raise ValueError('schedule.missed: use "once" or "skip"')
    with contextlib.suppress(NoTimeZones):
        next_starts(schedule["cron"], schedule["timezone"], count=1)
    try:
        raw = canonical(schedule["inputs"])
    except (TypeError, ValueError, RecursionError):
        raise ValueError("schedule.inputs is not JSON") from None
    if len(raw) > _INPUT_BYTES:
        raise ValueError(f"schedule.inputs is {len(raw)} bytes, over the limit of {_INPUT_BYTES}")
    path = doc.get("inputs")
    try:
        schema = json.loads(files[path])
        wrong_input = mismatch(schema, json.loads(raw))
    except (KeyError, TypeError, ValueError):
        return  # A schema that is missing or broken: the compiler says so.
    if wrong_input:
        raise ValueError(f"schedule.inputs does not fit {path}: {wrong_input}")
