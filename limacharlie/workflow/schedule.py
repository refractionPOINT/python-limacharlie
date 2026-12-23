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
_SECOND, _MINUTE, _HOUR = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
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

    def _day(self, local: datetime) -> bool:
        day, weekday = local.day in self._days, local.isoweekday() % 7 in self._weekdays
        return day and weekday if self._both_days else day or weekday

    def next(self, after: datetime, zone: tzinfo) -> datetime | None:
        """The first start later than ``after``, in ``zone``. None when there is none in five years.

        A local time that the clocks skip has no start that day, and one that
        they repeat has two.
        """

        def there(moment: datetime) -> datetime:
            return moment.astimezone(zone)

        def moment(local: datetime) -> datetime:
            # The instant of a wall clock time. Which one, for a time that is skipped or repeated, is the service's choice.
            wall = local.replace(tzinfo=timezone.utc)
            guess = wall - _offset(there(wall))
            return wall - _offset(there(guess))

        at = after.astimezone(timezone.utc).replace(microsecond=0) + _SECOND
        limit = there(at).year + 5
        reset = False
        while there(at).year <= limit:
            local = there(at)
            wrapped = False
            while there(at).month not in self._months:
                local = there(at)
                if not reset:
                    reset, local = True, there(moment(datetime(local.year, local.month, 1)))
                naive = local.replace(tzinfo=None)
                following = naive.replace(year=naive.year + naive.month // 12, month=naive.month % 12 + 1, day=1)
                at = moment(following + timedelta(days=naive.day - 1))
                if there(at).month == 1:
                    wrapped = True
                    break
            while not wrapped and not self._day(there(at)):
                local = there(at)
                if not reset:
                    reset, local = True, there(moment(datetime(local.year, local.month, local.day)))
                at = moment(local.replace(tzinfo=None) + timedelta(days=1))
                hour = there(at).hour
                if hour:  # Midnight is a time that the clocks skipped.
                    at += _HOUR * (24 - hour if hour > 12 else -hour)
                wrapped = there(at).day == 1
            while not wrapped and there(at).hour not in self._hours:
                local = there(at)
                if not reset:
                    reset, at = True, moment(datetime(local.year, local.month, local.day, local.hour))
                at += _HOUR
                wrapped = there(at).hour == 0
            while not wrapped and there(at).minute not in self._minutes:
                if not reset:
                    reset, at = True, at.replace(second=0)
                at += _MINUTE
                wrapped = there(at).minute == 0
            if not wrapped and at.second:
                at, wrapped = at.replace(second=0) + _MINUTE, True
            if not wrapped:
                return there(at)
        return None


def _offset(moment: datetime) -> timedelta:
    return moment.utcoffset() or timedelta()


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
