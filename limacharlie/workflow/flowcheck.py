"""Compare the steps of a flow with what a policy sets for them, offline.

A policy and a package are written apart, and each is valid without the other.
Together a setting can have no effect: a message about a question that the flow
never asks, or a reminder after the end of the approval. The service accepts
these, so this is where an author hears of them.

The flow is only parsed here, never run. What it computes, such as a time limit
that is not a literal, is not checked.
"""

from __future__ import annotations

import ast
import difflib
from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from .contract import CATALOG, DEFS, sha256, validate

# What a run may take when limits.run_seconds is absent.
_RUN_SECONDS = 86400
# The steps that wait for somebody or for a time.
_WAITS = ("approval", "signal", "sleep", "sleep_until", "collect", "subflow", "poll")
_SEND = "ext-feedback/send_notification"


class _Step(NamedTuple):
    use: str
    name: str
    call: ast.Call

    def argument(self, key: str, place: int | None = None) -> ast.expr | None:
        """An argument by its name, or by its place after the step's own name"""
        for keyword in self.call.keywords:
            if keyword.arg == key:
                return keyword.value
        if place is not None and len(self.call.args) > place:
            return self.call.args[place]
        return None

    def number(self, key: str) -> int | None:
        value = self.argument(key)
        return value.value if isinstance(value, ast.Constant) and type(value.value) is int else None


def _tree(files: Mapping[str, bytes], path: str) -> ast.Module | None:
    """A parsed file, or None for one that is not there or does not parse: the compiler says why"""
    try:
        return ast.parse(files[path])
    except (KeyError, SyntaxError, ValueError, RecursionError):
        return None


def _steps(files: Mapping[str, bytes], path: str) -> Iterator[_Step]:
    """The steps of a file, with the name of each if it is a literal"""
    for call in ast.walk(_tree(files, path) or ast.Module([], [])):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
            first = call.args[0] if call.args else None
            name = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""
            yield _Step(call.func.attr, name, call)


def _flow_file(doc: Mapping[str, Any]) -> str:
    return str(doc.get("entry", "")).partition(":")[0].replace(".", "/") + ".py"


def _finding(code: str, message: str, severity: str, hint: str | None = None) -> dict[str, Any]:
    return {"code": code, "severity": severity, "message": message, **({"hint": hint} if hint else {})}


def _spans(files: Mapping[str, bytes], path: str, node: ast.expr) -> dict[str, Any]:
    starts = [0]
    for line in files[path].splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return {
        "path": path, "file_sha256": sha256(files[path]), "start_byte": starts[node.lineno - 1] + node.col_offset,
        "end_byte": starts[(node.end_lineno or node.lineno) - 1] + (node.end_col_offset or node.col_offset),
    }


def _listed(names) -> str:
    names = sorted(names)
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _questions(doc: Mapping[str, Any], files: Mapping[str, bytes], named: list[Any]) -> Iterator[dict[str, Any]]:
    """The names in monitor.questions that no w.signal of the package waits for: their message can never be sent"""
    known: set[str] = set()
    for path in files:
        if not path.endswith(".py"):
            continue
        for step in _steps(files, path):
            if step.use != "signal":
                continue
            name = step.argument("name", 1)
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                known.add(name.value)
            else:
                return  # A name that is computed can be any of them, also in a file that the flow imports.
    if _tree(files, _flow_file(doc)) is None:
        return
    for name in named:
        if name in known or not isinstance(name, str):
            continue
        near = difflib.get_close_matches(name, sorted(known), 1, 0.6)
        waits = f"it waits for {_listed(known)}" if known else "it has no w.signal"
        yield _finding(
            "question_unknown",
            f"policy: monitor.questions names {name}, which the workflow never waits for, so nobody is told: "
            + (f"did you mean {near[0]}?" if near else waits),
            "error",
            "Write the name that a w.signal of the flow has as its second argument, or remove the entry.",
        )


def check_settings(doc: Mapping[str, Any], files: Mapping[str, bytes], policy: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Say which settings of a policy have no effect on this project's flow.

    Args:
        doc: The parsed workflow.toml.
        files: The files of the project.
        policy: The grants and live controls. They fit their schema.
    """
    out: list[dict[str, Any]] = []

    def idle(message: str) -> None:
        out.append(_finding("no_effect", f"policy: {message}", "warning"))

    monitor = policy.get("monitor") or {}
    out += _questions(doc, files, monitor.get("questions") or [])
    # A step may be in a file that the flow imports. In one that does not parse, nobody knows.
    sources = [path for path in files if path.endswith(".py")]
    readable = _flow_file(doc) in files and all(_tree(files, path) for path in sources)
    steps = [step for path in sources for step in _steps(files, path)] if readable else []
    approvals = [step for step in steps if step.use == "approval"]

    # Messages without a place to go.
    asks = [key for key in ("approvals", "questions") if monitor.get(key)]
    if asks and not monitor.get("channel") and not monitor.get("approval_channel"):
        idle(f"monitor.{' and monitor.'.join(asks)} ask for messages, and there is no channel for them: set monitor.channel")
    # Not its limits, such as silence_seconds: each sends an event too, which a D&R rule can take. A failed run has its
    # event without any setting.
    if monitor.get("failures") and not monitor.get("channel"):
        idle("monitor.failures asks for messages, and there is no channel for them: set monitor.channel")
    lacks = [] if policy.get("identity") else ["an identity"]
    if _SEND not in (policy.get("extensions") or []):
        lacks.append(f"{_SEND} in extensions")
    # Only a channel that would get a message: approval_channel is for approvals and questions, an escalation for approvals.
    escalates = monitor.get("approvals") and (monitor.get("approval_escalation") or {}).get("channel")
    if lacks and (monitor.get("channel") or asks and monitor.get("approval_channel") or escalates):
        idle(f"monitor names a channel, and no message goes to it without {' and '.join(lacks)}")

    # Messages about an approval that has ended.
    times = [step.number("timeout_s") for step in approvals]
    if steps and None not in times:
        longest = max((t for t in times if t is not None), default=0)
        ends = f"the longest approval of the flow ends after {longest} seconds" if times else "the flow asks for no approval"
        late = [t for t in monitor.get("approval_reminders_seconds") or [] if t >= longest]
        if late:
            idle(f"monitor.approval_reminders_seconds has {', '.join(map(str, late))}, and {ends}: this reminder is never sent")
        escalation = monitor.get("approval_escalation") or {}
        if escalation and escalation["after_seconds"] >= longest:
            who = " and its approvers are never added" if escalation.get("approvers") else ""
            idle(f"monitor.approval_escalation.after_seconds is {escalation['after_seconds']}, and {ends}: it is never sent{who}")

    # Votes that nobody can give.
    if "approvers" in policy:
        listed = {*policy["approvers"], *(monitor.get("approval_escalation") or {}).get("approvers", ())}
        for step in approvals:
            votes = step.number("quorum")
            if votes is not None and votes > len(listed):
                idle(
                    f"approvers has {len(listed)} of the {votes} people that the approval {step.name} needs: the step ends "
                    "with too_few_approvers, and nobody is asked"
                )

    # Waits that the run does not live to see.
    limit = (policy.get("limits") or {}).get("run_seconds") or _RUN_SECONDS
    long = {}
    for step in steps:
        if step.use in _WAITS:
            seconds = step.number("seconds" if step.use == "sleep" else "timeout_s")
            if seconds is not None and seconds >= limit:
                long.setdefault(step.name, seconds)
    if long:
        name = max(long, key=lambda k: long[k])
        said = f"limits.run_seconds is {limit}" if (policy.get("limits") or {}).get("run_seconds") else (
            f"a run ends after {limit} seconds, as limits.run_seconds is absent"
        )
        more = f", as may {_listed(long.keys() - {name})}" if len(long) > 1 else ""
        idle(
            f"{said}, and the step {name} may wait {long[name]} seconds{more}: the run then ends first, without the steps "
            "that follow and without except NoAnswer"
        )
    return out


_LATER = object()


def _literal(node: ast.expr) -> Any:
    """What a node says before a run, with _LATER for the parts that only a run knows"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) for k in node.keys):
        return {k.value: _literal(v) for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
    return _LATER


def _is_late(value: Any) -> bool:
    return value is _LATER or isinstance(value, dict) and any(map(_is_late, value.values()))


def _field_fault(schema: Mapping[str, Any], field: str, value: Any) -> str | None:
    """Why an operation refuses a field of its request, or None. Of an object, the fields that only a run knows count as good"""
    kind = schema["properties"].get(field, {})
    kind = DEFS.get(kind.get("$ref", "").rpartition("/")[-1], kind)
    if isinstance(value, dict) and "properties" in kind:
        later = {k for k, v in value.items() if _is_late(v) and k in kind["properties"]}
        value = {k: None if _is_late(v) else v for k, v in value.items() if k not in later}
        kind = {**kind, "required": [k for k in kind.get("required", []) if k not in later]}
    if _is_late(value):
        return None  # a map or free JSON, which cannot be judged without the part that only a run knows
    only = {field: kind} if field in schema["properties"] else {}
    try:
        validate("request", {field: value}, defs={**DEFS, "request": {**schema, "properties": only, "required": []}})
    except ValueError as error:
        return str(error).removeprefix("request: ")
    return None


def extension_actions(doc: Mapping[str, Any], files: Mapping[str, bytes]) -> list[str]:
    """The actions of extensions that a project calls, as ``extensions`` of a policy lists them

    One whose name is not written out is left out: such a call does not build.
    """
    found: set[str] = set()
    reads = doc.get("reads")
    asks = {k: v for k, v in (reads if isinstance(reads, dict) else {}).items() if isinstance(v, dict) and v.get("operation") == "extension.read@1"}
    for read in asks.values():
        listed = read.get("extensions")
        found |= {x for x in (listed if isinstance(listed, list) else ()) if isinstance(x, str)}
    for path in files:
        if not path.endswith(".py"):
            continue
        for step in _steps(files, path):
            named, args = step.argument("alias" if step.use in ("read", "poll") else "operation", 1), step.argument("args")
            if not isinstance(named, ast.Constant) or not isinstance(args, ast.Dict):
                continue
            if step.use in ("read", "poll") and named.value in asks or step.use in ("intent", "effect") and named.value == "extension.request@1":
                fixed = {k.value: v.value for k, v in zip(args.keys, args.values) if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}
                if isinstance(fixed.get("extension"), str) and isinstance(fixed.get("action"), str):
                    found.add(f"{fixed['extension']}/{fixed['action']}")
    return sorted(found)


def check_requests(doc: Mapping[str, Any], files: Mapping[str, bytes]) -> list[dict[str, Any]]:
    """Say which fixed values of the flow's requests do not fit their operation: a run would only find them there"""
    out, path = [], _flow_file(doc)
    for step in _steps(files, path):
        operation, args = step.argument("operation", 1), step.argument("args")
        # A w.effect with a plan has neither: what it sends is in the plan's own step.
        if step.use not in ("intent", "effect") or not isinstance(operation, ast.Constant) or not isinstance(args, ast.Dict):
            continue
        schema = DEFS.get(CATALOG["operations"].get(operation.value, {}).get("inputs"), {})
        if "properties" not in schema:
            continue
        for key, node in zip(args.keys, args.values):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                continue
            value = _literal(node)
            if value is _LATER:
                continue
            if wrong := _field_fault(schema, key.value, value):
                out.append({
                    **_finding("invalid_request", f"step {step.name}: `{operation.value}` refuses this: {wrong}.", "error"),
                    "span": _spans(files, path, node),
                })
    return out
