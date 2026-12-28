"""Say why a suite case failed: what it expects, and what the run gave"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

from ..contract import canonical
from ..withheld import redacted
from .run import WorkflowTestError, _pointer, _to_pointer

# Stands for a value that is not there, which None is not: JSON has a null.
_NOTHING = object()
_MOST_TEXT = 400
_MOST_LINES = 20
_NAMES = {
    "step_state": "state", "issue_codes": "reasons", "intent_count": "number of intents", "attempts": "number of attempts",
    "read_count": "number of reads", "collected": "number of collected items", "approval_reason": "reason of the approval",
    "handled": "handled failure", "deadline_ms": "deadline_ms",
}
# Fields of a step in a report that an assertion reads as they are.
_FIELDS = {"step_state": "state", "reason": "reason", "branch": "branch", "deadline_ms": "deadline_ms"}

Tables = Callable[[Any], Any]


def _same(one: Any, other: Any) -> bool:
    return _NOTHING not in (one, other) and canonical(one) == canonical(other)


def _step(at: dict[str, Any]) -> str:
    inside = "".join(f" in {part['scope']}[{part['key']}]" for part in at.get("path", ()))
    return f"step {at['step_id']!r}{inside}" + (f", attempt {at['attempt']}" if at.get("attempt", 1) > 1 else "")


def _given(case: dict[str, Any], report: dict[str, Any], assertion: dict[str, Any], tables: Tables) -> Any:
    """What the run gave for the thing that an assertion is about, before its pointer. The rules are the simulator's"""
    kind, at = assertion["kind"], assertion.get("at")
    if kind == "table":
        return tables(at)
    if kind == "subject":
        return (report.get("about") or {}).get("subject")
    if kind == "output" and at is None:
        return report.get("output", _NOTHING)
    steps = [s for s in report["steps"] if at is None or _same(s["at"], at)]
    if kind == "issue_codes":
        return sorted(s["reason"] for s in steps if s.get("reason"))
    if kind == "attempts":
        return len(steps)
    if kind == "intent_count":
        return sum(s.get("intent") is not None for s in steps)
    if kind == "read_count":
        return sum(o["kind"] == "read" and (at is None or _same(o["at"], at)) for o in case["observations"])
    if kind == "collected":
        lists = [s["output"] for s in steps if s["state"] == "completed" and isinstance(s.get("output"), list)]
        return len(lists[0]) if lists else _NOTHING
    if not steps:
        return _NOTHING
    if kind in _FIELDS:
        return steps[-1].get(_FIELDS[kind], "")
    if kind == "handled":
        return steps[-1].get("failure") or None
    if kind == "approval_reason":
        return (steps[-1].get("approval_reason") or {}).get("text")
    return steps[-1].get(kind, _NOTHING)


def _differences(place: str, expected: Any, given: Any) -> Iterator[tuple[str, Any, Any]]:
    """The innermost members in which two values differ"""
    if isinstance(expected, dict) and isinstance(given, dict):
        for name in sorted(expected.keys() | given.keys()):
            yield from _differences(place + _to_pointer(name), expected.get(name, _NOTHING), given.get(name, _NOTHING))
    elif isinstance(expected, list) and isinstance(given, list) and len(expected) == len(given):
        for i, (one, other) in enumerate(zip(expected, given)):
            yield from _differences(f"{place}/{i}", one, other)
    elif not _same(expected, given):
        yield place, expected, given


def _shown(value: Any, place: str) -> str:
    if value is _NOTHING:
        return "nothing"
    text = json.dumps(redacted(value, place), ensure_ascii=False)
    return text if len(text) <= _MOST_TEXT else f"{text[:_MOST_TEXT]}... ({len(text)} characters)"


def why_failed(case: dict[str, Any], report: dict[str, Any], tables: Tables) -> list[str]:
    """What a failed case expects and what its run gave, a line for each difference

    A text that looks like a credential is not shown, as everywhere.

    Args:
        case: The suite case.
        report: Its report, which did not pass.
        tables: Gives the records after a step, or at the end for None. Called only when an assertion about them failed.
            Raises WorkflowTestError when nobody knows them here.
    """
    lines, expect = [], case["expect"]
    if report["state"] != expect["state"]:
        lines.append(f"state of the run: expected {_shown(expect['state'], '')}, got {_shown(report['state'], '')}")
        for step in report["steps"]:
            if step["state"] not in ("completed", "skipped"):
                lines.append(f"{_step(step['at'])} ended {step['state']!r}" + (f" ({step['reason']})" if step.get("reason") else ""))
                break
    for assertion in expect["assertions"]:
        kind, at, pointer = assertion["kind"], assertion.get("at"), assertion.get("pointer", "")
        if f"assertion_{kind}" not in report["issues"]:
            continue
        what = (f"{_step(at)}: " if at else "") + _NAMES.get(kind, kind)
        try:
            given = _given(case, report, assertion, tables)
            given = given if given is _NOTHING else _pointer(given, pointer)
        except LookupError:
            given = _NOTHING
        except WorkflowTestError:
            lines.append(f"{what}{' ' + pointer if pointer else ''}: expected {_shown(assertion['equals'], pointer)}, and only the "
                         "regional build has the records of this case")
            continue
        for place, one, other in _differences(pointer, assertion["equals"], given):
            lines.append(f"{what}{' ' + place if place else ''}: expected {_shown(one, place)}, got {_shown(other, place)}")
    if "unused_observation" in report["issues"]:
        lines.append("an observation of the case answered nothing: the run did not ask for it")
    return lines if len(lines) <= _MOST_LINES else [*lines[:_MOST_LINES], f"and {len(lines) - _MOST_LINES} more"]
