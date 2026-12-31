"""Run a project's flow locally: the Go simulator drives, Python answers.

The plan runs in the same deterministic simulator as the regional build
(``workflow-tool``), so behaviour cannot drift between a laptop and the build.
Every activity, read, effect, approval, signal, claim and table operation is sent
back over stdio to this process and answered here: activities run in-process
(coverage and monkeypatching work), the rest comes from :class:`Fakes`.
"""

from __future__ import annotations

import _thread
import base64
import copy
import datetime
import errno
import functools
import importlib
import json
import os
import random
import re
import socket
import stat
import sys
import threading
import traceback
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..contract import DEFS, LIMITS, MAX_SAFE, canonical, loads, sha256, validate
from ..diagnostics import render as render_diagnostics
from ..files import CHILD_CONFIGS, has_no_case
from ..shape import mismatch as _mismatch
from ..tables import TableInvalid
from ..withheld import Held, withhold
from .answers import asks_secret, deeper, too_many_addresses, wrong_answer, wrong_time
from .fakes import ASK, Answered, Fakes, Fault
from .http import as_answered, wrong_template, wrong_values

LOCAL_SUITE = "local"
LOCAL_CASE = "run"
# The w.org of a local run.
_LOCAL_ORG = "00000000-0000-0000-0000-000000000000"
# The states of a report whose run stopped before its end.
UNSETTLED = ("", "incomplete")
# The state of a report that reached a child workflow nothing answers for.
NOT_DECIDED = "not_decided"
# Where Fakes keeps each kind that is not simply its plural.
_REGISTRIES = {"activity": "activities", "child": "children"}
_SEED = 1
# The wheels directory of `workflow test --wheels-dir`: that of every project here that names none.
_DEFAULT_WHEELS: list[str | Path] = []
# What str.isprintable lets through although nobody sees it: fillers, blanks and variation selectors.
_UNSEEN = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0\U0001d159"
    + "".join(map(chr, [*range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)]))
)
# Of each project root, the steps whose failure a handler took over in any run here.
_TRIED: dict[Path, set[tuple[tuple[str, ...], str]]] = {}
# Of each project root, the steps whose isolation of a host was not taken back when a run here ended.
_ISOLATED: dict[Path, set[str]] = {}
# The project root each project module was imported from.
_IMPORTED: dict[str, str] = {}


class WorkflowTestError(AssertionError):
    """The local run could not complete as a test (compile error, tool failure)"""


class NotDecidedLocally(WorkflowTestError):
    """A suite case calls a child workflow that is not here.

    Neither a pass nor a failure: the case says nothing until the build, or
    until the project gets the child's project (``children``), or until the
    case fakes the call with a ``subflow`` observation.
    """


class UnfakedCall(WorkflowTestError):
    """A read, question, effect, approval or child had no fake. Local runs never reach the network."""

    def __init__(self, kind: str, name: str, step_id: str):
        super().__init__(
            f"step {step_id!r}: {'question' if kind == 'ask' else kind} {name!r} has no fake; set fakes.{_registry(kind)}[{name!r}]"
            + (", or run the real one with project(..., children=[DIR])" if kind == "child" else "")
        )
        self.kind = kind
        self.name = name
        self.step_id = step_id


def _registry(kind: str) -> str:
    """The attribute of Fakes that holds this kind"""
    return _REGISTRIES.get(kind, kind + "s")


def _sandbox_json(output: Any) -> Any:
    """An activity's output as the sandbox sends it: a tuple is a list, an OrderedDict a dict"""
    return json.loads(json.dumps(output, allow_nan=False))


def _inexact(value: Any) -> bool:
    """Whether JSON holds a number past 2^53-1, which not every reader gets as it was sent"""
    if isinstance(value, dict):
        return any(map(_inexact, value.values()))
    if isinstance(value, list):
        return any(map(_inexact, value))
    return type(value) in (int, float) and abs(value) > MAX_SAFE


def _has_object_id(value: Any) -> bool:
    """Whether a dict anywhere in value has the key ``object_id``, which the platform reserves"""
    if isinstance(value, dict):
        return "object_id" in value or any(map(_has_object_id, value.values()))
    return isinstance(value, list) and any(map(_has_object_id, value))


def _is_test_outcome(exc: BaseException) -> bool:
    """Whether exc is pytest.fail(), skip(), xfail() or exit(), or a timeout: the test's own end"""
    pytest = sys.modules.get("pytest")
    return pytest is not None and isinstance(
        exc, (pytest.fail.Exception, pytest.skip.Exception, pytest.exit.Exception)
    )


# With the refusals of the operation: a read of an activity that ends so ends the step too. A retry gets the same answer.
_REFUSED_FOR_GOOD = ("conflict", "gateway_refused", "request_refused")
# What one attempt of an activity may ask of the platform, whatever max_calls says.
_MAX_CALLS = 65
_MAX_READ_CALLS = 16
# What all ctx.read results of a step may have together, over its attempts.
_READ_BUDGET = 256 << 10
_LOG_LEVELS = ("debug", "info", "warning", "error")
# A field that is named, as whole words, for a secret. "author" is an ordinary name.
_LOG_SECRET = re.compile(
    r"(?:^|_)(?:passwords?|passwd|secrets?|tokens?|cookies?|credentials?|api_?keys?|private_?keys?|session_?ids?)(?:_|$)"
)


def _log_mismatch(level: Any, message: Any, fields: Any) -> str | None:
    """Say what a ``ctx.log`` call breaks, or None. The rules are the platform's."""
    if level not in _LOG_LEVELS:
        return f"the level is one of {', '.join(_LOG_LEVELS)}, not {level!r}"
    if not isinstance(message, str) or len(message.encode()) > 16384:
        return "the message is a text of at most 16384 bytes"
    if not isinstance(fields, dict) or len(fields) > 64:
        return "fields is a dict of at most 64 fields"
    for name, value in fields.items():
        if not 0 < len(name.encode()) <= 64 or not all(
            (c := unicodedata.category(x)) == "Zs" or c[0] in "LMNPS" for x in name
        ):
            return f"field {name!r}: a name is 1 to 64 bytes of visible text"
        words = re.sub(r"[^a-z0-9]+", "_", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower())
        if _LOG_SECRET.search(words):
            return f"field {name!r} is named for a secret: a log must not hold one"
        if isinstance(value, (dict, list)):
            return f"field {name!r} is a {type(value).__name__}: a value is a text, a number, a boolean or None"
    if len(canonical({"Level": level, "Message": message, "Fields": fields})) > 32768:
        return "the message and the fields are over 32768 bytes together"
    return None


# The code of Python itself that imports a module from a file, and writes what it compiled.
_IMPORTER = "<frozen importlib._bootstrap_external>"


class _Refused:
    """What the sandbox refused an activity: the first file that it opened to write, and the errors of the rest"""

    def __init__(self) -> None:
        self.file: str | None = None
        self.errors: list[tuple[Exception, str]] = []

    def hint(self, exc: BaseException) -> str:
        """What to do instead, when this is why the activity failed with exc"""
        if self.file is not None:
            return (
                f"An activity cannot write files, also not in /tmp, and this one opened {self.file!r} to write. "
                "Keep the data in memory and return it.\n"
            )
        # A library often tries something at its import and goes on without it. That is no reason for a later error.
        chain, left = [], [exc]
        while left:
            if (one := left.pop()) is not None and not any(one is seen for seen in chain):
                chain.append(one)
                left += [one.__cause__, one.__context__]
        return next((why for error, why in self.errors if any(error is one for one in chain)), "")


class _Confined(threading.local):
    """Of this thread, what the activity that it runs was refused; None outside an activity"""

    refused: _Refused | None = None


_CONFINED = _Confined()
_NO_NETWORK = (
    "An activity has no network, in a local test as on the platform. To call another service, use http.get@1, "
    "http.query@1 or http.send@1 with a connection in the flow.\n"
)
_ONE_THREAD = "An activity runs in one thread, and cannot start another one or another program.\n"


@functools.cache
def _watch() -> None:
    """Refuse what the sandbox refuses, with its errors, so that code which catches them goes on as it does there.

    An activity cannot open a file to write, a socket, a thread or a program. Python cannot remove such a hook.
    """
    confined, to_write = _CONFINED, os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    names = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}
    threads = {"_thread.start_new_thread", "_thread.start_joinable_thread"}
    programs = {"subprocess.Popen", "os.fork", "os.forkpty", "os.posix_spawn", "os.system", "os.exec"}

    def hook(event: str, args: tuple[Any, ...]) -> None:
        refused = confined.refused
        if refused is None:
            return
        if event == "open":
            path, _, flags = args
            # Python keeps the modules that it compiles, and goes on when it cannot. Frame 1 is the code that opens the file.
            if flags & to_write and sys._getframe(1).f_code.co_filename != _IMPORTER:
                refused.file = refused.file or str(path)
                raise PermissionError(errno.EPERM, "Operation not permitted", path)
            return
        error: Exception
        if event == "socket.__new__" or event in programs:
            error = PermissionError(errno.EPERM, "Operation not permitted")
        elif event in names:
            error = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        elif event in threads:
            error = RuntimeError("can't start new thread")
        else:
            return
        refused.errors.append((error, _NO_NETWORK if event.startswith("socket.") else _ONE_THREAD))
        raise error

    if sys.version_info < (3, 12):
        # These versions start a thread without an event.
        start = _thread.start_new_thread

        def started(function: Callable[..., Any], args: tuple[Any, ...], *kwargs: Any) -> int:
            sys.audit("_thread.start_new_thread", function, args, *kwargs)
            return start(function, args, *kwargs)

        _thread.start_new_thread = threading._start_new_thread = started  # type: ignore[attr-defined]
    sys.addaudithook(hook)


@contextmanager
def _confine(refused: _Refused | None) -> Iterator[None]:
    """Refuse on this thread what the sandbox refuses and note it in refused, or allow it again with None"""
    before, _CONFINED.refused = _CONFINED.refused, refused
    try:
        yield
    finally:
        _CONFINED.refused = before


class ActivityContext:
    """The broker context passed to an activity running in-process"""

    def __init__(self, session: "_Session", message: dict[str, Any]):
        self.clock = message["clock_ms"]
        self.random = random.Random(message["seed"])
        self._session = session
        self._message = message
        self.logs: list[dict[str, Any]] = []
        self._calls = {"read": 0, "log": 0}
        # What ended the attempt. The platform stops the code there, so nothing that it does later counts.
        self._stop: _Stop | None = None

    def utc(self, ms: int | None = None) -> str:
        """The run's clock, or the moment ``ms``, as ``2026-12-30T05:40:12Z``"""
        ms = self.clock if ms is None else ms
        if isinstance(ms, bool) or not isinstance(ms, (int, float)):
            raise ValueError(f"ctx.utc: a {type(ms).__name__} is not a number of milliseconds")
        try:
            moment = datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=ms // 1000)
        except (OverflowError, ValueError):
            raise ValueError(f"ctx.utc: {ms} ms is not in the years 1 to 9999") from None
        return moment.isoformat(timespec="seconds") + "Z"

    def printable(self, text: str, max_bytes: int | None = None, *, quote: bool = False) -> str:
        """Text of others for people to read, without the characters that nobody sees or that turn it around.

        The sandbox has the same code, and both run the cases of ``step_vectors.json``.
        """
        if not isinstance(text, str):
            raise TypeError("ctx.printable: the text is not a str")
        if max_bytes is not None:
            if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
                raise ValueError(f"ctx.printable: max_bytes is a {type(max_bytes).__name__}, not a whole number")
            if max_bytes < 16:
                raise ValueError(f"ctx.printable: max_bytes is {max_bytes}, but at least 16")
        lines = (
            "".join(c if c.isprintable() and c not in _UNSEEN else " " for c in line)
            for line in (text.splitlines() if quote else [text])
        )
        if quote:
            out, mark = "\n".join(line.rstrip() for line in lines).strip("\n"), "\n\n(cut)"
            out = "\n".join(f"> {line}" if line else ">" for line in out.split("\n")) if out else ""
        else:
            out, mark = " ".join("".join(lines).split()), " (cut)"
        whole = out.encode()
        if max_bytes is None or len(whole) <= max_bytes:
            return out
        return whole[: max_bytes - len(mark)].decode(errors="ignore").rstrip() + mark

    def _ending(self, call: Callable[..., Any], *args: Any) -> Any:
        """Make a call to the platform, which may end the attempt: then every later one ends in the same way"""
        try:
            if self._stop is None:
                # The fakes that answer are the test's own code.
                with _confine(None):
                    return call(*args)
        except _Stop as stop:
            self._stop = stop
        raise self._stop

    def _count(self, name: str) -> None:
        """Count a call of this attempt, as the platform does: a read of a known key counts too"""
        self._calls[name] += 1
        if sum(self._calls.values()) > _MAX_CALLS:
            why = f"an attempt makes at most {_MAX_CALLS} ctx.read and ctx.log calls together"
        elif self._calls["read"] > _MAX_READ_CALLS:
            why = f"an attempt makes at most {_MAX_READ_CALLS} ctx.read calls, also of the same key"
        else:
            return
        raise _Stop(error=WorkflowTestError(f"step {self._message['at']['step_id']!r}: ctx.{name}: {why}"))

    def read(self, alias: str, args: dict[str, Any], *, key: str) -> Any:
        """Answer a declared read from ``fakes.reads[alias]``, projected as in production.

        A failed read ends the attempt; the activity cannot catch it.
        """
        return self._ending(self._read, alias, args, key)

    def _read(self, alias: str, args: dict[str, Any], key: str) -> Any:
        self._count("read")
        return self._session.activity_read(self._message, alias, args, key)

    def log(self, level: str, message: str, fields: dict[str, Any] | None = None) -> None:
        """Keep a private diagnostic in the run (never uploaded).

        A call that would fail the activity in production ends the test instead.
        """
        self._ending(self._log, level, message, fields)

    def _log(self, level: str, message: str, fields: dict[str, Any] | None) -> None:
        self._count("log")
        step_id = self._message["at"]["step_id"]
        try:
            fields = _sandbox_json({} if fields is None else fields)
            wrong = _log_mismatch(level, message, fields)
        except (TypeError, ValueError, RecursionError) as exc:
            wrong = f"it is not JSON: {exc}"
        if wrong:
            raise _Stop(error=WorkflowTestError(f"step {step_id!r}: ctx.log: {wrong}"))
        self.logs.append({"level": level, "message": message, "fields": fields})
        self._session.logs.append({"step_id": step_id, **self.logs[-1]})


class Step:
    """One step occurrence from the simulator's report"""

    def __init__(self, trace: dict[str, Any], attempts: int):
        self.trace = trace
        self.at = trace["at"]
        self.state = trace["state"]
        self.reason = trace.get("reason")
        # Why the step failed, when an ``except Failed`` took over.
        self.failure = trace.get("failure")
        # A sentence about the reason, where the engine has one.
        self.message = trace.get("message")
        self.branch = trace.get("branch")
        self.output = trace.get("output")
        self.intent = trace.get("intent")
        self.receipt = trace.get("receipt")
        # What the person who decides reads, for an approval with a ``reason``.
        self.approval_reason = trace.get("approval_reason", {}).get("text")
        self.clock_ms = trace["clock_ms"]
        self.attempts = attempts

    def __repr__(self) -> str:
        return f"Step({self.at['step_id']!r}, state={self.state!r}, attempts={self.attempts})"


class Run:
    """The outcome of one local run"""

    def __init__(self, project: "Project", response, session: "_Session", case, tables_seed, tables_end):
        self.response = response
        reports = response["reports"]
        self.report = reports[0]
        self.state = self.report["state"]
        self.detail = self.report.get("detail", "")
        self.output = self.report.get("output")
        self.steps = self.report["steps"]
        # The steps that refused their own arguments, whatever a fake answered.
        self._refused = {
            _key(s["at"]): s["reason"] for s in self.steps
            if s.get("reason") in ("extension_secret_refused", "invalid_request", "too_many_addresses")
        }
        # Its one line for people and the links to a sensor, detection, case and event, as [about] says them.
        self.about = self.report.get("about") or {}
        self.subject = self.about.get("subject")
        # What it changed outside, with the state of each change and of its undo, as `run changes` shows it.
        # host_isolated is on the isolation of each host that the run did not reconnect.
        self.changes = self.report.get("changes") or []
        self.calls = session.calls
        self.failures = session.failures
        self.logs = session.logs
        self.effects = session.effects
        self.intents = [s["intent"] for s in self.steps if s.get("intent") is not None]
        # What the flow reads as w.run_id. Its w.org is all zeros.
        self.run_id = case["run"]["run_id"] if "run" in case else _run_id(1)
        self._project = project
        self._case = case
        self._start_ms = session.start_ms
        self._tables_seed = tables_seed
        self._tables_end = tables_end

    def __repr__(self) -> str:
        text = f"Run(state={self.state!r}, steps={len(self.steps)})"
        if self.detail:
            text += "\n" + self.detail
        for step_id, tb in self.failures:
            text += f"\n--- activity {step_id!r} raised ---\n{tb}"
        return text

    def step(self, step_id: str, *, attempt: int | None = None, path: list | None = None) -> Step:
        """Return a step that ran: its last attempt, or the given one.

        Args:
            step_id: The step's ID.
            attempt: One attempt, from 1.
            path: Where a step of a ``w.map`` body ran, such as
                ``[{"scope": "map step ID", "key": "item key"}]``. In a
                ``w.spawn`` the key is ``""``, and in a ``w.group`` also the
                scope is ``"<step ID>_child"``. In a child workflow that
                really ran, the scope is the ``w.subflow`` step and the key the
                child's alias. Without it, the last one that ran, anywhere.

        Raises:
            KeyError: The step did not run (:meth:`ran` tells), the run ended
                before it did, or the flow has none.
        """
        ran = self.ran(step_id, path=path)
        matches = [s for s in self.steps if self._is_at(s["at"], step_id, path)]
        if ran and not matches:
            raise KeyError(f"step {step_id!r} started, but the run ended before it did")
        if not matches:
            raise KeyError(f"step {step_id!r} did not run" + (f". {self.detail}" if self.detail else ""))
        attempts = max(s["at"]["attempt"] for s in matches)
        if attempt is not None:
            matches = [s for s in matches if s["at"]["attempt"] == attempt]
            if not matches:
                raise KeyError(f"step {step_id!r} has no attempt {attempt}")
        return Step(matches[-1], attempts)

    def ran(self, step_id: str, *, path: list | None = None) -> bool:
        """Whether a step ran, also when it failed: ``assert not run.ran("save")``.

        A step of a branch that was not taken did not run. One that had started
        when the run ended did: its effect may have been sent. Only a
        ``sleep``, ``sleep_until`` or ``join`` that was still waiting is not
        seen, nor a map whose items all wait in one. ``path`` is as in :meth:`step`.

        Raises:
            KeyError: The flow has no such step there, so a misspelled ID does
                not pass. The item keys of ``path`` are not checked.
            ValueError: ``path`` is not a list of ``{"scope", "key"}``.
        """
        if path is not None and not (
            isinstance(path, list) and all(isinstance(p, dict) and p.keys() == {"scope", "key"} for p in path)
        ):
            raise ValueError('path is a list such as [{"scope": "map step ID", "key": "item key"}]')
        flow, scopes = (None, []) if path is None else _owner(self._project, path)
        flows = [self._project, *self._project.children.values()]
        nodes = [n for flow in flows for n in flow.steps.get(step_id, [])]
        if not nodes:
            raise KeyError(f"the flow has no step {step_id!r}")
        if flow is not None:
            nodes = [n for n in flow.steps.get(step_id, []) if n.get("scope", []) == scopes]
            if not nodes:
                raise KeyError(f"the flow has no step {step_id!r} at {path}")
        # What a step runs has it in its path. A w.group is a spawn and its join.
        child = f"{step_id}_child"
        scopes = {step_id, *(child for n in nodes if n["use"] == "join" and n["with"]["group"].get("ref") == child)}
        started = [s["at"] for s in self.steps] + [c["at"] for c in self.calls if "at" in c]
        return any(
            any(self._is_at(at, scope, path) for scope in scopes)
            or any(p["scope"] in scopes and path in (None, at["path"][:i]) for i, p in enumerate(at["path"]))
            for at in started
        )

    def handled(self, step_id: str, *, path: list | None = None) -> dict[str, Any] | None:
        """What an ``except Failed`` around the step got, or None when none took over.

        ``run.handled("open_ticket")["reason"] == "http_refused"``. It has ``step``,
        ``reason``, ``status``, ``detail`` and ``attempts``, and ``response`` or
        ``merged_into`` when the failure has one. A handler that ends in ``raise``
        took over too: see ``run.state``. ``path`` is as in :meth:`step`.

        Raises:
            KeyError: The flow has no such step there.
        """
        self.ran(step_id, path=path)  # a misspelled ID does not pass as "none took over"
        failed = [s for s in self.steps if s.get("failure") and self._is_at(s["at"], step_id, path)]
        if not failed:
            return None
        at = failed[-1]["at"]
        node = _node(self._project, at)
        caught = node["next"][failed[-1].get("branch", "error")]
        return next((s["output"] for s in self.steps if self._is_at(s["at"], caught, at["path"])), None)

    @staticmethod
    def _is_at(at: dict[str, Any], step_id: str, path: list | None) -> bool:
        return at["step_id"] == step_id and path in (None, at["path"])

    def to_case(self, ref: str, *, name: str | None = None) -> dict[str, Any]:
        """Serialize this run as a v3 suite case to promote into the build gate.

        Args:
            ref: ``suite_id/case_id``.
            name: Human case name, defaulting to the case ID.

        Returns:
            dict: ``{"suite_id", "case"}``. An activity's reads are recorded,
            not its output: the regional build runs its code in the sandbox.
            So it runs the code of an attempt that failed by itself again, which must
            fail in the same way. An attempt that a fake ended becomes a ``fault``.
            The records that the run wrote become ``table`` checks.

        Raises:
            ValueError: Bad ``ref``, an activity was replaced by a fake, or a
                fake's answer is one the platform could not give.

        A faked child stays faked in the case: the regional build checks its
        output against the pinned child but does not run it. Keep a case
        without the fake, which runs the real child there. A child that really
        ran is not faked in the case, which has the answers for its steps too.
        """
        suite_id, sep, case_id = ref.partition("/")
        if not sep:
            raise ValueError("expected suite_id/case_id")
        validate("id", suite_id)
        validate("id", case_id)
        case = copy.deepcopy(self._case)
        case["id"] = case_id
        case["name"] = name or case_id
        observations = list(case["observations"])
        assertions = []
        # The reads that a case has already, by step: a retry has them from the attempt that made them.
        recorded: dict[bytes, set[str]] = {}
        for call in self._without_repeats():
            for o in self._observed(call, recorded.setdefault(_place(call["at"]), set()) if "at" in call else set()):
                observations.append(o)
                if o["kind"] == "effect":
                    assertions.append({"kind": "intent", "at": o["at"], "equals": o["request"]})
        # Stable: answers that landed together keep the order they were asked in.
        observations.sort(key=lambda o: o["offset_ms"])
        case["observations"] = observations
        if self._tables_seed:
            case["tables"] = self._tables_seed
        if self.output is not None:
            assertions.append({"kind": "output", "equals": self.output})
        assertions.extend(
            {"kind": "handled", "at": s["at"], "equals": s["failure"]} for s in self.steps if s.get("failure")
        )
        assertions.extend(
            {"kind": "approval_reason", "at": s["at"], "equals": s["approval_reason"]["text"]}
            for s in self.steps if s.get("approval_reason")
        )
        if self.about.get("subject_from") == "workflow":
            assertions.append({"kind": "subject", "equals": self.subject})
        assertions.append({"kind": "intent_count", "equals": len(self.intents)})
        # Last, so that a run with many records keeps every other check.
        written = self._written()
        assertions.extend(written[: max(0, _MAX_ASSERTIONS - len(assertions))])
        case["expect"] = {"state": self.state, "assertions": assertions}
        if self._project._reads_run() or "run" in case:
            # Without a name the case would be another run than this one.
            case["run"] = {"run_id": self.run_id, "org": _LOCAL_ORG}
        validate("Case", case)
        self._project._check_case(suite_id, case)
        return {"suite_id": suite_id, "case": case}

    def _written(self) -> list[dict[str, Any]]:
        """A check of each record that the run wrote and that is there at its end"""
        keys = dict.fromkeys(
            (op["table"], op["key"])
            for call in self.calls if call["call"] == "table_write" and (call.get("result") or {}).get("ok")
            for op in call["ops"] if op["op"] != "delete"
        )
        return [
            {"kind": "table", "pointer": _to_pointer(alias, key), "equals": self._tables_end[alias][key]["value"]}
            for alias, key in keys if key in self._tables_end.get(alias, {})
        ]

    def _without_repeats(self) -> list[dict[str, Any]]:
        """The calls, less the checks of a poll that a case does not need.

        A check without an observation was not ready, so one that got the same
        answer as the check before it is left out. A poll that never got an
        answer is one observation of how it ended: its lost checks would be up
        to 1000, and without them a case would say that they were not ready.
        """
        polls: dict[bytes, list[dict[str, Any]]] = {}
        for call in self.calls:
            if call["call"] == "read" and "key" not in call and _polls(_node(self._project, call["at"])):
                polls.setdefault(_place(call["at"]), []).append(call)
        unanswered = {_place(s["at"]) for s in self.steps if (s["state"], s.get("reason")) == ("timed_out", "unknown")}
        out, kept = [], {}
        for call in self.calls:
            place = _place(call["at"]) if call["call"] == "read" else b""
            if place not in polls or call.get("missing"):
                out.append(call)
                continue
            if place in unanswered:
                if call is polls[place][-1]:
                    out.append({**call, "fault": {"status": "timed_out", "code": "unknown"}})
                continue
            said = _key([call.get("result"), call.get("fault")])
            if kept.get(place) != said:
                kept[place] = said
                out.append(call)
        return out

    def _observed(self, call: dict[str, Any], recorded: set[str]) -> list[dict[str, Any]]:
        """The suite observations that make the simulator give this call's answer again

        ``recorded`` has the keys of the reads of this step that the case has already.
        """
        kind = call["call"]
        if kind == "events" or kind == "read" and "key" in call:
            # Events come from the case; ctx.read entries from their activity.
            return []
        if call.get("missing"):
            return []  # a child that really ran, or a step that the engine's own rules answer
        fault = call.get("fault")
        result = {"status": "ok", "value": call["result"]} if fault is None else fault
        if "by" in call:
            result["by"] = call["by"]
        o = {"at": call["at"], "offset_ms": call.get("offset_ms", max(0, call["now_ms"] - self._start_ms))}
        if kind == "activity":
            if fault is not None and not call.get("own"):
                # Injected before the activity runs, so its reads are left out.
                return [{**o, "kind": "fault", "op": "python", "result": fault}]
            if call.get("faked"):
                raise ValueError(
                    f"step {call['at']['step_id']!r} used fakes.activities[{call['alias']!r}]: the build runs the "
                    "real code, so promote a run that does too"
                )
            new = [r for r in call["reads"] if r["key"] not in recorded]
            recorded.update(r["key"] for r in new)
            return [
                {
                    "kind": "read", "at": call["at"], "offset_ms": r["offset_ms"], "op": r["op"], "key": r["key"],
                    "request": r["request"], "result": {"status": "ok", "value": r["result"]},
                }
                for r in new
            ]
        if fault is None and kind in ("read", "effect") and (refused := self._refused.get(_key(call["at"]))):
            # The step's own refusal, not what the fake said.
            result = {"status": "failed", "code": refused}
        if kind in ("table_read", "table_write"):
            # The seeds replay an ordinary table step; only a failure is recorded.
            return [] if fault is None else [{**o, "kind": "table_fault", "op": kind, "result": fault}]
        if kind == "subflow":
            return [{**o, "kind": kind, "op": call["name"], "request": call["input"], "result": result}]
        if kind == "signal":
            return [{**o, "kind": kind, "op": call["name"], "key": call["name"], "result": result}]
        if kind in _STATE_KINDS:
            return [{**o, "kind": kind, "op": kind, "result": result}]
        if kind == "ask":
            # In a plan a question is a read of its own operation.
            return [{**o, "kind": "read", "op": ASK, "request": {"data": call["request"]}, "result": result}]
        return [{**o, "kind": kind, "op": call["op"], "request": call["request"], "result": result}]


class _Stop(BaseException):
    """Ends an activity from inside ``ctx.read``, as the platform does.

    Not an Exception: activity code that catches everything must not turn a
    failed read or a missing fake into an ordinary answer.
    """

    def __init__(
        self, *, error: WorkflowTestError | None = None, fault: dict[str, Any] | None = None, offset_ms: int = 0,
        faked: bool = False,
    ):
        super().__init__()
        # Whether a fake ended the attempt, and not what the code did.
        self.faked = faked
        self.error = error
        self.fault = fault
        self.offset_ms = offset_ms


def _pointer(value: Any, pointer: str) -> Any:
    """Resolve a JSON pointer, raising LookupError when it names nothing"""
    for part in pointer.split("/")[1:]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list) and part.isdigit():
            value = value[int(part)]
        elif isinstance(value, dict):
            value = value[part]
        else:
            raise LookupError(pointer)
    return value


def _left_out(value: Any, parts: list[str], model: str, defs: dict[str, Any] = DEFS) -> bool:
    """Whether an answer has nothing at a place that its model does not require"""
    shape: dict[str, Any] = {"$ref": f"#/$defs/{model}"}
    optional = False
    for part in parts:
        while "$ref" in shape:
            shape = defs[shape["$ref"].split("/")[-1]]
        if part not in shape.get("properties", {}):
            return False
        optional = optional or part not in shape.get("required", ())
        if part not in value:
            return optional
        shape, value = shape["properties"][part], value[part]
        if not isinstance(value, dict):
            return False
    return False


def _projected(value: Any, pointers: list[str], model: str, defs: dict[str, Any] = DEFS) -> dict[str, Any]:
    """Keep only a read's declared projection, which is all a flow or activity ever sees.

    A field that the operation may leave out, and this answer has not, is absent
    there too, never null. A list or object comes whole. The answer of an outside
    service has its own rule: :func:`~limacharlie.workflow.withheld.withhold`.
    """
    out: dict[str, Any] = {}
    for pointer in pointers:
        parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]]
        if _left_out(value, parts, model, defs):
            continue
        target = out
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = _pointer(value, pointer)
    return out


def _node(project: "Project", at: dict[str, Any]) -> dict[str, Any]:
    """The plan node of a step that ran. An ID can occur in several scopes, each with its own node"""
    flow, scopes = _owner(project, at["path"])
    return next(n for n in flow.steps[at["step_id"]] if n.get("scope", []) == scopes)


def _polls(node: dict[str, Any]) -> bool:
    """Whether a plan node is a ``w.poll``: a read that asks again until its answer is ready"""
    return node["use"] == "read" and "every_s" in node["with"]


def _key(value: Any) -> bytes:
    """Compare as JSON: 1 equals 1.0 and never True"""
    return canonical(value)


def _place(at: dict[str, Any]) -> bytes:
    """Where a step ran, whichever attempt it was"""
    return _key([at["path"], at["step_id"]])


def _owner(project: "Project", path: list[dict[str, Any]]) -> tuple["Project", list[str]]:
    """The project whose flow has a step at ``path``, and the scopes inside that flow.

    The steps of a child run have the step that calls it in their path, with the
    child's alias as the key.

    Raises:
        KeyError: The flow calls no such child there, or the child did not run here.
    """
    root, scopes = project, []
    for part in path:
        nodes = [n for n in project.steps.get(part["scope"], []) if n.get("scope", []) == scopes]
        if nodes and nodes[0].get("use") == "subflow":
            alias, called = part["key"], nodes[0]["with"]["child"]["literal"]
            if alias != called:
                raise KeyError(f"step {part['scope']!r} calls the child {called!r}, not {alias!r}")
            if project._pin(alias) not in root.children:
                raise KeyError(
                    f"the child {alias!r} of step {part['scope']!r} did not run here: it is faked, "
                    "or its project was not given"
                )
            project, scopes = root.children[project._pin(alias)], []
        else:
            scopes.append(part["scope"])
    return project, scopes


def _wrong_request(operation: str, args: dict[str, Any]) -> str | None:
    """Say what an operation refuses in arguments that fit its schema, or None"""
    if operation == "cases.notes@1" and "note_id" in args and ("cursor" in args or "page_size" in args):
        return "pass note_id alone to read that note, or page through the notes without it"
    if operation == "search.query@2" and args["start_ms"] >= args["end_ms"]:
        return "start_ms must be before end_ms"
    return wrong_template(args) if operation.startswith("http.") else None


class _Session:
    """Answers one case's callbacks. Subclasses choose where the answers come from."""

    def __init__(self, project: "Project", fakes: Fakes, start_ms: int):
        self.project = project
        self.fakes = fakes
        self.start_ms = start_ms
        self.events: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.failures: list[tuple[str, str]] = []
        self.logs: list[dict[str, Any]] = []
        self.effects: list[dict[str, Any]] = []
        self.unfaked: UnfakedCall | None = None
        # Each signal that a wait took: when it came and when the wait opened.
        self._signals_taken: list[tuple[int, int]] = []
        # Reads of one activity step by key: its retries reuse them.
        self._reads: dict[bytes, dict[str, dict[str, Any]]] = {}
        # How many bytes these reads gave the step.
        self._read_bytes: dict[bytes, int] = {}
        # What each key of a step asked for, also when the read failed: (alias, args).
        self._asked: dict[bytes, dict[str, tuple[str, bytes]]] = {}

    def __call__(self, message: dict[str, Any]) -> dict[str, Any]:
        kind = message["call"]
        now = message.get("now_ms")
        if kind not in _KINDS or type(now) is not int:
            raise WorkflowTestError(f"this SDK does not know the workflow-tool callback {kind!r}")
        self.fakes.now_ms = max(self.fakes.now_ms, now)
        record = copy.deepcopy(message)
        self.calls.append(record)
        try:
            reply = getattr(self, "_" + kind)(message)
        except UnfakedCall as exc:
            self.unfaked = self.unfaked or exc
            reply = {"missing": True}
        record.update(copy.deepcopy(reply))
        return reply

    def _offset(self, message):
        return max(0, message["now_ms"] - self.start_ms)

    def _failed(self, fault: Fault, kind: str, message: dict[str, Any]) -> dict[str, Any]:
        operations = []
        if kind in ("read", "poll", "effect"):
            operations = [message["op"]]
        elif kind == "activity":
            capabilities = _owner(self.project, message["at"]["path"])[0].manifest
            reads = capabilities["activities"][message["alias"]]["reads"]
            operations = sorted({capabilities["capabilities"]["reads"][alias]["operation"] for alias in reads})
        try:
            reply: dict[str, Any] = {"fault": fault.result(kind, *operations)}
        except ValueError as exc:
            raise WorkflowTestError(f"step {message['at']['step_id']!r}: {exc}") from None
        if fault.status == "timed_out":
            # A timeout is only known at the step's deadline.
            reply["offset_ms"] = _LAST_OFFSET_MS
        return reply

    def _fake(self, kind, name, argument, message, operation=""):
        """The answer of a fake. ``operation`` is the one that an adapter answers"""
        found, value = self.fakes.answer(kind, name, argument)
        if not found:
            raise UnfakedCall(kind, name, message["at"]["step_id"])
        return self._wire(
            _registry(kind), name, value, message, sandbox=kind == "activity", service=operation.startswith("http.")
        )

    def _wire(self, registry, name, value, message, *, sandbox=False, service=False):
        """A fake's own copy of its value; refuses one that is not JSON, naming the fake"""
        try:
            if sandbox:
                value = _sandbox_json(value)
            if service:
                value = as_answered(value)
            canonical(value)
        except (TypeError, ValueError, RecursionError) as exc:
            raise WorkflowTestError(
                f"step {message['at']['step_id']!r}: fakes.{registry}[{name!r}] is not JSON: {exc}"
            ) from None
        return copy.deepcopy(value)

    def _conforms(self, what: str, model: str, value: Any, step_id: str, defs: dict[str, Any] = DEFS) -> None:
        try:
            validate(model, value, defs=defs)
        except ValueError as exc:
            # The service's sentence names one field. Who writes a fake wants all that are missing at once.
            missing = [k for k in defs[model].get("required", ()) if k not in value] if isinstance(value, dict) else []
            more = f"\n  = it lacks {', '.join(missing)}" if len(missing) > 1 else ""
            raise WorkflowTestError(f"step {step_id!r}: {what} is not a {model}: {exc}{more}") from None

    def _answers(self, what: str, operation: str, value: Any, request: dict[str, Any], at: dict[str, Any]) -> None:
        """Refuse a fake that the platform could not answer this request with, naming the field"""
        # A flow and its children can be of different generations, and each gets the answers of its own.
        step_id, generation = at["step_id"], _owner(self.project, at["path"])[0].generation
        op = generation.catalog["operations"][operation]
        hint = f"\n  = hint: fakes.ok({operation!r}) answers it as the platform does" if op["kind"] == "effect" else ""
        try:
            self._conforms(what, op["outputs"], value, step_id, generation.defs)
        except WorkflowTestError as exc:
            raise WorkflowTestError(f"{exc}{hint}") from None
        if wrong := wrong_answer(operation, value, request):
            raise WorkflowTestError(
                f"step {step_id!r}: {what} does not fit `{operation}` and this request: {wrong}{hint}"
            )

    def _events(self, message):
        return {"result": self.events}

    def _read(self, message):
        alias = message["alias"]
        try:
            value = self._fake("read", alias, message["request"], message, message["op"])
        except Fault as fault:
            return self._failed(fault, "poll" if _polls(_node(self.project, message["at"])) else "read", message)
        op, request, at = message["op"], message["request"], message["at"]
        operation = _owner(self.project, at["path"])[0].generation.catalog["operations"][op]
        refused = wrong_time(op, request, message["now_ms"]) or (
            op == "ip.locate@1" and too_many_addresses(operation["limits"], request)
        )
        if not refused:  # else the step fails, whatever a fake says
            self._answers(f"fakes.reads[{alias!r}]", op, value, request, at)
        return {"result": value}

    def _ask(self, message):
        alias, step_id = message["alias"], message["at"]["step_id"]
        try:
            value = self._fake("ask", alias, message["request"], message)
        except Fault as fault:
            return self._failed(fault, "ask", message)
        project, _ = _owner(self.project, message["at"]["path"])
        path = project.manifest["capabilities"]["asks"][alias]["answer"]
        size = len(canonical(value))
        wrong = _mismatch(project.schema(path), loads(canonical(value)))
        if wrong is not None:
            wrong = f"does not match {path}: {wrong}"
        elif size > LIMITS["ask_answer_bytes"]:
            wrong = f"is {size} bytes, over the limit of {LIMITS['ask_answer_bytes']}"
        if wrong:
            raise WorkflowTestError(
                f"step {step_id!r}: fakes.asks[{alias!r}] {wrong}\n"
                '  = hint: for an AI whose answer does not fit, use Fault("failed", "ai_answer_invalid")'
            )
        return {"result": value}

    def _effect(self, message):
        self.effects.append(copy.deepcopy(message["request"]))
        op = message["op"]
        try:
            # An effect with a callback answers with the workflow's own output schema.
            callback = message["request"].get("callback")
            value = self._fake("effect", op, message["request"], message, "" if callback else op)
        except Fault as fault:
            return self._failed(fault, "effect", message)
        if not callback:
            self._answers(f"fakes.effects[{op!r}]", op, value, message["request"], message["at"])
        return {"result": value}

    def _approval(self, message):
        step_id, by = message["at"]["step_id"], None
        try:
            found, value = self.fakes.answer("approval", step_id, message["request"])
        except Fault as fault:
            return self._failed(fault, "approval", message)
        if not found:
            raise UnfakedCall("approval", step_id, step_id)
        if isinstance(value, Answered):
            value, by = value.value, value.by
        approved = self._wire("approvals", step_id, value, message) in (True, "approve", "approved")
        quorum = _node(self.project, message["at"])["with"].get("quorum", {}).get("literal", 1)
        if by is None:
            by = [f"user:approver-{i + 1}" for i in range(quorum if approved else 1)]
        if len(set(by)) != len(by) or (len(by) != quorum if approved else len(by) > quorum):
            raise WorkflowTestError(
                f"step {step_id!r}: fakes.approvals[{step_id!r}] is decided by {', '.join(by)}, and the approval has a quorum "
                f"of {quorum}. Name everybody once: all who approve, as many as the quorum, or for a denial those who approved "
                "before, fewer than the quorum, and last who denied"
            )
        return {"result": approved, "by": by}

    def _signal(self, message):
        node = _node(self.project, message["at"])
        name, opened = message["name"], self._offset(message)
        taken = self.fakes.signals.take(name, opened, opened + node["timeout_seconds"] * 1000)
        if taken is None:
            return self._failed(Fault("timed_out"), "signal", message)
        offset, value = taken
        who = {}
        if isinstance(value, Answered):
            value, who = value.value, {"by": value.by}
            if len(who["by"]) > 1:
                raise WorkflowTestError(
                    f"step {message['at']['step_id']!r}: fakes.signals[{name!r}] is sent by {', '.join(who['by'])}. "
                    "One person or key sends an answer"
                )
        value = self._wire("signals", name, value, message)
        size = len(canonical(value))
        if size > LIMITS["early_signal_bytes"]:
            raise WorkflowTestError(
                f"step {message['at']['step_id']!r}: fakes.signals[{name!r}] is {size} bytes, over the limit of "
                f"{LIMITS['early_signal_bytes']}"
            )
        if offset is None:
            return {"result": value, **who}
        if offset < opened:
            self._check_kept(name, offset, self.fakes.signals.waiting(self._signal_names(), offset))
        self._signals_taken.append((offset, opened))
        return {"result": value, **who, "offset_ms": offset}

    def check_left(self, clock_ms: int) -> None:
        """Refuse a signal that no step took, when the run had no place for it before it ended at ``clock_ms``"""
        names = self._signal_names()
        for offset, name in self.fakes.signals.left(names):
            if offset < clock_ms - self.start_ms:
                self._check_kept(name, offset, self.fakes.signals.waiting(names, offset) - 1)

    def _signal_names(self):
        flows = [self.project, *self.project.children.values()]
        nodes = [n for flow in flows for steps in flow.steps.values() for n in steps if n["use"] == "signal"]
        return {n["with"]["name"]["literal"] for n in nodes}

    def _check_kept(self, name, offset, kept):
        """Refuse a signal that came when the run already kept as many as it can: ``kept`` not taken, and the taken"""
        kept += sum(came <= offset < opened for came, opened in self._signals_taken)
        if kept >= LIMITS["early_signals"]:
            raise WorkflowTestError(
                f"signal {name!r} came at {offset} ms, when the run already kept "
                f"{kept} signals for steps that did not wait yet. A run keeps at most {LIMITS['early_signals']}, and "
                "refuses the next one (TOO_MANY_WAITING). Send it later, once a step took one of the others"
            )

    def _claim(self, message):
        step_id = message["at"]["step_id"]
        if step_id not in self.fakes.claims:
            return {"missing": True}  # no other run owns the key: the engine's own rule decides
        try:
            value = self._fake("claim", step_id, message.get("request"), message)
        except Fault as fault:
            return self._failed(fault, "claim", message)
        what = f"fakes.claims[{step_id!r}]"
        self._conforms(what, "ClaimResult", value, step_id)
        if not value["joined"]:
            raise WorkflowTestError(
                f"step {step_id!r}: {what} has joined False: without a fake this run owns the key, so remove it"
            )
        return {"result": value}

    def _reference(self, message):
        step_id = message["at"]["step_id"]
        if step_id not in self.fakes.references:
            return {"missing": True}
        try:
            value = self._fake("reference", step_id, message.get("request"), message)
        except Fault as fault:
            return self._failed(fault, "reference", message)
        if value is not None:
            raise WorkflowTestError(
                f"step {step_id!r}: fakes.references[{step_id!r}] must be None, or Fault(\"failed\", \"reference_in_use\")"
            )
        return {"result": None}

    def _collect(self, message):
        return {"missing": True}  # fakes.events are the queue, by the engine's own rules

    def _subflow(self, message):
        if message["name"] not in self.fakes.children:
            caller, _ = _owner(self.project, message["at"]["path"])
            if caller._pin(message["name"]) in self.project.children:
                return {"missing": True}  # the tool runs the child it was given
        try:
            value = self._fake("child", message["name"], message["input"], message)
        except Fault as fault:
            return self._failed(fault, "child", message)
        size = len(canonical(value))
        if size > LIMITS["result_bytes"]:
            raise WorkflowTestError(
                f"step {message['at']['step_id']!r}: fakes.children[{message['name']!r}] is {size} bytes, over the "
                f"limit of {LIMITS['result_bytes']}"
            )
        return {"result": value}

    def _table(self, message, run):
        fault = self.fakes.table_faults.get(message["at"]["step_id"])
        if fault is not None:
            return self._failed(fault, "table", message)
        try:
            return {"result": run(message["now_ms"])}
        except TableInvalid:
            return self._failed(Fault("failed", "table_invalid"), "table", message)

    def _table_read(self, message):
        return self._table(message, lambda now: self.fakes.store.read(message["keys"], now))

    def _table_write(self, message):
        return self._table(message, lambda now: self.fakes.store.apply(message["ops"], now))

    def _brokered(self, message, alias, args, key, operation):
        """The raw adapter value for one new ``ctx.read``, and when it arrived"""
        return self._fake("read", alias, args, message, operation), self._offset(message)

    def activity_read(self, message: dict[str, Any], alias: str, args: dict[str, Any], key: str) -> Any:
        """Answer ``ctx.read`` under the platform's rules: declared, keyed, bounded and projected"""
        at = message["at"]
        step_id = at["step_id"]
        project, _ = _owner(self.project, at["path"])
        activity = project.manifest["activities"][message["alias"]]

        def refuse(why):
            return _Stop(error=WorkflowTestError(f"step {step_id!r}: ctx.read({alias!r}): {why}"))

        # First of all, as the platform: it sends canonical JSON, so 1.0 is 1 from here on.
        try:
            args = _sandbox_json(args)
            if _inexact(args):
                self.failures.append((
                    step_id,
                    f"A number that activity `{message['alias']}` passed to ctx.read in step `{step_id}` is too large "
                    "to send exactly; send it as text.",
                ))
                raise _Stop(fault={"status": "failed", "code": "number_too_large"})
            args = loads(canonical(args))
        except (TypeError, ValueError, RecursionError) as exc:
            raise refuse(f"the arguments are not JSON: {exc}") from None
        if alias not in activity["reads"]:
            raise refuse("list the alias in the activity's reads")
        if not isinstance(key, str) or not 0 < len(key.encode()) <= 128:
            raise refuse("key is a string of 1 to 128 bytes")
        read = project.manifest["capabilities"]["reads"][alias]
        operation = project.generation.catalog["operations"][read["operation"]]
        slot = _key([step_id, at["path"]])
        done = self._reads.setdefault(slot, {})
        try:
            validate(operation["inputs"], args, defs=project.generation.defs)
        except ValueError as exc:
            raise refuse(f"the arguments are not a {operation['inputs']}: {exc}") from None
        if wrong := _wrong_request(read["operation"], args):
            raise refuse(wrong)
        if read["operation"] == "http.query@1":
            if args["entry"] not in read.get("entries", []):
                raise refuse(f"list {args['entry']!r} in the entries of this read in workflow.toml")
        elif read["operation"].startswith("http.") and args["path"] not in read.get("paths", []):
            raise refuse(f"list {args['path']!r} in the paths of this read in workflow.toml")
        elif read["operation"] == "extension.read@1":
            if (name := f"{args['extension']}/{args['action']}") not in read.get("extensions", []):
                raise refuse(f"list {name!r} in the extensions of this read in workflow.toml")
        # A key is one request over all attempts of the step, and counts once.
        asked = self._asked.setdefault(slot, {})
        new = key not in asked
        if new:
            if len(asked) >= LIMITS["read_keys"]:
                raise refuse(f"an activity makes at most {LIMITS['read_keys']} reads")
            if sum(a == alias for a, _ in asked.values()) >= read["max_calls"]:
                raise refuse(f"workflow.toml allows {read['max_calls']} calls (max_calls)")
            asked[key] = alias, _key(args)
        elif asked[key] != (alias, _key(args)):
            raise refuse(f"key {key!r} was already used for another read of this step")

        http = read["operation"].startswith("http.")
        outside = http or read["operation"] == "extension.read@1"

        def project_answer(value):
            if outside:
                answer, message["credentials"] = withhold(value, read["projection"], message.get("credentials", []))
                return answer
            try:
                return _projected(value, read["projection"], operation["outputs"], project.generation.defs)
            except LookupError as exc:
                raise refuse(f"the projection names a field the value lacks: {exc}") from None

        if http and (wrong := wrong_values(args)):
            self.failures.append((step_id, f"ctx.read({alias!r}): {wrong}"))
            raise _Stop(fault={"status": "failed", "code": "invalid_request"})
        if wrong := wrong_time(read["operation"], args, message["now_ms"]):
            self.failures.append((step_id, f"ctx.read({alias!r}): {wrong}"))
            raise _Stop(fault={"status": "failed", "code": "invalid_request"})
        if read["operation"] == "ip.locate@1" and (wrong := too_many_addresses(operation["limits"], args)):
            self.failures.append((step_id, f"ctx.read({alias!r}): {wrong}"))
            raise _Stop(fault={"status": "failed", "code": "too_many_addresses"})
        if read["operation"] == "extension.read@1":
            wrong, code = None, "invalid_request"
            if deeper(args["data"], operation["limits"]["levels"]):
                wrong = f"data has more than {operation['limits']['levels']} levels"
            elif asks_secret(args["data"]):
                wrong, code = "the code of an activity cannot pass a secret: call the action in a step of the flow", "extension_secret_refused"
            if wrong:
                self.failures.append((step_id, f"ctx.read({alias!r}): {wrong}"))
                raise _Stop(fault={"status": "failed", "code": code})
        # Only an outside service may get a credential that a step named in its projection.
        held = Held(() if http else message.get("credentials", ()))
        if name := next((name for name in sorted(args) if held.in_(args[name])), None):
            why = f"{name!r} holds a value that looks like a credential, which a step named in its projection"
            self.failures.append((step_id, f"ctx.read({alias!r}): {why}. Leave it out, or take another field."))
            raise _Stop(fault={"status": "failed", "code": "credential_in_data"})
        if key not in done:
            try:
                value, offset = self._brokered(message, alias, args, key, read["operation"])
                what = f"fakes.reads[{alias!r}]"
                self._answers(what, read["operation"], value, args, at)
                size = len(canonical(value))
                if size > LIMITS["result_bytes"]:
                    raise WorkflowTestError(
                        f"step {step_id!r}: {what} is {size} bytes, over the limit of {LIMITS['result_bytes']}"
                    )
            except Fault as fault:
                if new and not fault.asked:
                    del asked[key]
                result = fault.result("read", read["operation"])
                # The platform ends the attempt: the activity never sees it. A
                # refusal ends the step, because a retry gets the same answer.
                code = "user_error" if result["status"] == "denied" else "infrastructure"
                if result["code"] in (*_REFUSED_FOR_GOOD, *operation.get("refusals", ())):
                    code = result["code"]
                raise _Stop(fault={"status": "failed", "code": code}, offset_ms=fault.offset_ms, faked=True) from None
            except WorkflowTestError as exc:
                raise _Stop(error=exc) from None
            answered = {
                "call": "read", "at": at, "now_ms": message["now_ms"], "alias": alias, "op": read["operation"],
                "key": key, "request": copy.deepcopy(args), "result": copy.deepcopy(value), "offset_ms": offset,
            }
            given = self._read_bytes.get(slot, 0) + len(canonical(project_answer(value)))
            if given > _READ_BUDGET:
                why = f"ctx.read gave this step {given} bytes together, over the limit of {_READ_BUDGET}"
                self.failures.append((step_id, why))
                # A case needs this answer too: without it the step would not reach the limit.
                message.setdefault("reads", {})[key] = answered
                raise _Stop(fault={"status": "failed", "code": "read_limit"}, offset_ms=offset)
            self._read_bytes[slot] = given
            done[key] = answered
            self.calls.append(copy.deepcopy(done[key]))
        message.setdefault("reads", {})[key] = done[key]
        return copy.deepcopy(project_answer(done[key]["result"]))

    def _activity(self, message):
        alias = message["alias"]
        if alias in self.fakes.activities:
            self._check_reserved(message, f"the input of activity {alias!r}", message["input"])
            self.calls[-1]["faked"] = True
            try:
                value = self._fake("activity", alias, message["input"], message)
            except Fault as fault:
                return self._failed(fault, "activity", message)
            what = f"fakes.activities[{alias!r}]"
            size = len(canonical(value))
            if size > LIMITS["max_result_bytes"]:
                raise WorkflowTestError(
                    f"step {message['at']['step_id']!r}: {what} is {size} bytes, over the limit of "
                    f"{LIMITS['max_result_bytes']}"
                )
            self._check_output(message, what, value)
            return {"result": value}
        came = message.get("credentials", [])
        reply = self._call_activity(message)
        if message.get("credentials", []) != came:
            # The run has those too that the reads of the code named.
            reply["credentials"] = message["credentials"]
        return reply

    def _check_output(self, message, what, value):
        """Refuse a value the activity's own output schema refuses, naming the field"""
        self._check_reserved(message, what, value)
        project, _ = _owner(self.project, message["at"]["path"])
        path = project.manifest["activities"][message["alias"]]["outputs"]
        wrong = _mismatch(project.schema(path), loads(canonical(value)))
        if wrong is not None:
            raise WorkflowTestError(f"step {message['at']['step_id']!r}: {what} does not match {path}: {wrong}")

    def _check_reserved(self, message, what, value):
        if _has_object_id(value):
            raise WorkflowTestError(
                f"step {message['at']['step_id']!r}: {what} has a key named 'object_id', which the platform reserves "
                "at any depth: use another name"
            )

    def _call_activity(self, message):
        """Run the activity's own code in this process"""
        self._check_reserved(message, f"the input of activity {message['alias']!r}", message["input"])
        record = self.calls[-1]
        project, _ = _owner(self.project, message["at"]["path"])
        module_name, _, function = project.activity_entry(message["alias"]).partition(":")
        # As the sandbox: whatever the code raises fails the attempt, even SystemExit.
        code = "import_error"
        ctx = ActivityContext(self, message)
        refused = _Refused()
        _watch()

        def reads():
            return [copy.deepcopy(r) for r in message.get("reads", {}).values()]

        def failed(fault, offset_ms=0):
            """The code failed by itself, and does so again in the build"""
            record["own"], record["reads"] = True, reads()
            return {"fault": fault, "offset_ms": settled(offset_ms)}

        def settled(offset_ms=0):
            # The step settles once its last read has arrived.
            return max([self._offset(message), offset_ms, *(r["offset_ms"] for r in reads())])

        try:
            with project.importable(), _confine(refused):
                fn = getattr(importlib.import_module(module_name), function)
                code = "user_error"
                output = fn(ctx, copy.deepcopy(message["input"]))
            if ctx._stop is None:
                output = _sandbox_json(output)
                size = len(canonical(output))
        except KeyboardInterrupt:
            raise
        except BaseException as exc:
            if _is_test_outcome(exc):
                raise
            if ctx._stop is None:
                if isinstance(exc, MemoryError):
                    code = "oom"
                self.failures.append((message["at"]["step_id"], traceback.format_exc(limit=-8) + refused.hint(exc)))
                return failed({"status": "failed", "code": code})
        if ctx._stop is not None:
            # Also when the code caught it, and then returned or raised something else.
            if ctx._stop.error is not None:
                raise ctx._stop.error from None
            if not ctx._stop.faked:
                return failed(ctx._stop.fault, ctx._stop.offset_ms)
            return {"fault": ctx._stop.fault, "offset_ms": settled(ctx._stop.offset_ms)}
        if size > LIMITS["max_result_bytes"]:
            why = f"the output is {size} bytes, over the limit of {LIMITS['max_result_bytes']}"
            self.failures.append((message["at"]["step_id"], why))
            return failed({"status": "failed", "code": "output_too_large"})
        self._check_output(message, f"the output of activity {message['alias']!r}", output)
        record["reads"] = reads()
        return {"result": output, "offset_ms": settled()}


# pytest leaves the frames of this module out of a failure, which is in the test or the project (--full-trace has them).
__tracebackhide__ = True

# 30 days, the longest offset the simulator takes: past any step's deadline.
_LAST_OFFSET_MS = 2592000000
# Steps that concern other runs. Without an answer the engine's own rules decide.
_STATE_KINDS = {"reference", "claim", "collect"}
_KINDS = {
    "events", "activity", "read", "ask", "effect", "approval", "signal", "subflow", "table_read", "table_write", *_STATE_KINDS,
}


_MAX_ASSERTIONS = 100


def _run_id(number: int) -> str:
    """The run ID of a local run: that of its case, and another one for each further run with the same records"""
    return sha256(f"{LOCAL_SUITE}/{LOCAL_CASE}".encode() + (f"/{number}".encode() if number > 1 else b""))


def _to_pointer(*parts: str) -> str:
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts)


def suite_of(suite_id: str, case: dict[str, Any]) -> dict[str, Any]:
    """A v3 suite document holding one case"""
    return {
        "format": "limacharlie.workflow-tests",
        "version": 3,
        "suites": [{"id": suite_id, "name": suite_id, "cases": [case]}],
    }


_MAX_DELAY_SECONDS = 604800


def _start(trigger: dict[str, Any], now_ms: int) -> tuple[dict[str, Any], int]:
    """Split a trigger into what the flow sees and how long the start is held, in ms"""
    seen = {"kind": "manual", **{k: v for k, v in trigger.items() if k in ("kind", "source_oid", "key", "rule", "late_ms")}}
    held = {k: v for k, v in trigger.items() if k in ("delay_seconds", "start_at_ms", "flush")}
    unknown = sorted(set(trigger) - set(seen) - set(held))
    if unknown:
        raise WorkflowTestError(
            f"unknown trigger fields {unknown}: use kind, source_oid, key, rule, late_ms, "
            "delay_seconds, start_at_ms or flush"
        )
    if "rule" in seen and seen["kind"] != "dr":
        raise WorkflowTestError('trigger.rule is the D&R rule of a start of kind "dr"')
    if type(seen.get("late_ms")) is int and seen["late_ms"] == 0:
        del seen["late_ms"]  # A start on time has no late_ms, and the flow reads 0.
    if "late_ms" in seen and seen["kind"] not in ("dr", "schedule"):
        raise WorkflowTestError('trigger.late_ms is how late a start of kind "dr" or "schedule" began')
    try:
        validate("CaseTrigger", seen)
    except ValueError as exc:
        raise WorkflowTestError(f"invalid trigger: {exc}") from None
    if type(held.get("flush", False)) is not bool:
        raise WorkflowTestError("trigger.flush is true or false")
    if len(held.keys() - {"flush"}) == 2:
        raise WorkflowTestError("use delay_seconds or start_at_ms in a trigger, not both")
    delay_ms = 0
    if "delay_seconds" in held:
        delay = held["delay_seconds"]
        if type(delay) is not int or not 0 <= delay <= _MAX_DELAY_SECONDS:
            raise WorkflowTestError(f"trigger.delay_seconds is a whole number from 0 to {_MAX_DELAY_SECONDS}")
        delay_ms = delay * 1000
    elif "start_at_ms" in held:
        at = held["start_at_ms"]
        if type(at) is not int or at < 1 or at - now_ms > _MAX_DELAY_SECONDS * 1000:
            raise WorkflowTestError("trigger.start_at_ms is an epoch in ms, at most 7 days after fakes.clock_ms")
        delay_ms = max(0, at - now_ms)
    return seen, 0 if held.get("flush") else delay_ms


class Project:
    """A workflow project compiled once by the installed ``workflow-tool``"""

    def __init__(
        self,
        directory: str | Path = ".",
        *,
        wheels_dir: str | Path | None = None,
        tool=None,
        package: dict[str, Any] | None = None,
        children: Iterable["str | Path | Project"] = (),
    ):
        self.root = Path(directory).resolve()
        self._wheels = wheels_dir or (_DEFAULT_WHEELS[0] if _DEFAULT_WHEELS else None)
        # Given for every generation. Else each package is built with the tool of its lock.
        self._given_tool = tool
        self._own_tool: Any = tool
        self._built: dict[str, Any] | None = None
        # The package of a local run, with the run's own case for a suite.
        self._local: dict[str, Any] | None = None
        self._generation: Any = None
        self._schemas: dict[str, dict[str, Any]] = {}
        self._blobs: dict[str, bytes] | None = None
        self._steps: dict[str, list[dict[str, Any]]] | None = None
        # The steps, by scope and ID, whose failure a handler took over. None before the first run.
        self._handled: set[tuple[tuple[str, ...], str]] | None = None
        self._given = list(children)
        self._children: dict[str, Project] | None = None
        self._files: dict[str, str] = {}
        # What is wrong with the packages that are installed here. None before the first run, and empty when nothing is.
        self._install: str | None = None
        # How many activities each suite case started that ran here.
        self._activities: dict[str, int] = {}
        if package is not None:
            # A prebuilt Bundle (for example from `workflow build --out`).
            validate("Bundle", package)
            self._built = {"ok": True, "package": package}

    def _project(self):
        from ..project import WorkflowProject

        return WorkflowProject(self.root, wheels_dir=self._wheels, tool=self._given_tool)

    @property
    def generation(self):
        """The generation of the toolchain that the package that runs here is for"""
        if self._generation is None:
            from ..project import package_generation

            self._generation = package_generation(self._running)
        return self._generation

    @property
    def _tool(self):
        """The tool of the newest generation among this flow and its children: it runs the older ones as their own does"""
        if self._own_tool is None:
            from ..toolchain import Toolchain

            family = (self, *self.children.values())
            self._own_tool = Toolchain(max((p.generation for p in family), key=lambda g: g.epoch))
        return self._own_tool

    def build(self) -> dict[str, Any]:
        """Compile once; a refused compile raises with rendered diagnostics"""
        if self._built is None:
            result = self._project().build()
            if not result["ok"]:
                raise WorkflowTestError(
                    "workflow does not compile:\n" + render_diagnostics(result["diagnostics"], self.root)
                )
            self._built = result
        return self._built

    @property
    def package(self) -> dict[str, Any]:
        """The package of the project as saved, with its JSON suite"""
        return self.build()["package"]

    def _build_for(self, suite: dict[str, Any]) -> None:
        """Compile once for local runs, with the first one's case in place of the saved suite.

        The JSON suite may be out of date while the flow is being rewritten:
        only the cases of that suite need it, not a run from code.
        """
        if self._built is not None or self._local is not None:
            return
        from ..project import OLDER_GENERATION

        result = self._project().build(suite=suite)
        if not result["ok"]:
            diagnostics = result["diagnostics"]
            if diagnostics and all(d["code"] in ("invalid_suite", OLDER_GENERATION) for d in diagnostics):
                # The flow compiles. The case is in no file, so no place there is right.
                shown = [{k: v for k, v in d.items() if k not in ("span", "pointer")} for d in diagnostics]
                raise WorkflowTestError("the run does not fit the workflow:\n" + render_diagnostics(shown, self.root))
            raise WorkflowTestError("workflow does not compile:\n" + render_diagnostics(diagnostics, self.root))
        self._local = result

    @property
    def _running(self) -> dict[str, Any]:
        """The package that runs here: the project's, or the one compiled for local runs"""
        return (self._built or self._local or self.build())["package"]

    @property
    def manifest(self) -> dict[str, Any]:
        return self._running["manifest"]

    def schema(self, path: str) -> dict[str, Any]:
        """A schema of the project, as packaged, from any path that workflow.toml names"""
        if path not in self._schemas:
            self._schemas[path] = self._json(next(f["blob"] for f in self.manifest["source"] if f["path"] == path))
        return self._schemas[path]

    @property
    def steps(self) -> dict[str, list[dict[str, Any]]]:
        """The nodes of the plan by step ID. ``scope`` names the map, spawn or group steps around one."""
        if self._steps is None:
            self._steps = {}
            for node in self._json(self.manifest["plan"])["nodes"]:
                self._steps.setdefault(node["id"], []).append(node)
        return self._steps

    @property
    def children(self) -> dict[str, "Project"]:
        """The given projects of child workflows, also of children of children, by package digest"""
        if self._children is None:
            self._children, self._files = self._link()
        return self._children

    def _linked(self) -> dict[str, Any]:
        """What a request to the tool needs to run the children. Empty without any"""
        return {"files": self._files} if self.children else {}

    def _pin(self, alias: str) -> str:
        return self.manifest["capabilities"]["children"][alias]

    def _link(self) -> tuple[dict[str, "Project"], dict[str, str]]:
        """Match the given projects to the packages that the locks pin. Any other package is refused:
        a test with it would say nothing about the version that runs"""
        given = {}
        if self._given and self._local is None:
            self.build()
        for child in self._given:
            if not isinstance(child, Project):
                child = Project(child, wheels_dir=self._wheels, tool=self._given_tool)
            # A lock pins the child as saved, with its own suite.
            given[sha256(canonical(child.package["manifest"]))] = child
        linked: dict[str, Project] = {}
        files: dict[str, bytes] = {}
        pins = []

        def add(parent):
            for alias, digest in sorted(parent.manifest["capabilities"]["children"].items()):
                pins.append(f"{parent.manifest['name']} pins {alias} = {digest}")
                if digest not in given:
                    continue
                config = canonical(parent.schema(CHILD_CONFIGS)[alias])
                if files.setdefault(f"{digest}.config.json", config) != config:
                    raise WorkflowTestError(
                        f"two children pin the package {digest} with different configs in {CHILD_CONFIGS}: "
                        "a local run takes one config for a package. Fake one of the two"
                    )
                if digest not in linked:
                    linked[digest] = given[digest]
                    files[f"{digest}.bundle.json"] = canonical(given[digest].package)
                    add(given[digest])

        add(self)
        for digest, child in given.items():
            if digest not in linked:
                raise WorkflowTestError(
                    f"the child project {child.root} builds the package {digest}, which nothing here pins "
                    f"({'; '.join(pins) or 'there are no children'}). If it is the version you want, set its digest "
                    "under [children] in workflow.toml and run limacharlie workflow lock"
                )
        return linked, {name: base64.b64encode(raw).decode() for name, raw in files.items()}

    def _json(self, blob: dict[str, Any]) -> Any:
        from ..project import unpack

        if self._blobs is None:
            self._blobs = unpack(self._running)[0]
        return loads(self._blobs[blob["sha256"]])

    def _reads_run(self) -> bool:
        """Whether the flow, or a child that can run here, reads ``w.run_id`` or ``w.org``, or claims a key"""
        # The value of a claim names the run.
        return any(
            b'"ref":"run"' in canonical(p._json(p.manifest["plan"]))
            or any(n["use"] == "claim" for nodes in p.steps.values() for n in nodes)
            for p in (self, *self.children.values())
        )

    def activity_entry(self, alias: str) -> str:
        activities = self.manifest.get("activities", {})
        if alias not in activities:
            raise WorkflowTestError(f"unknown activity alias {alias!r}")
        return activities[alias]["entry"]

    @contextmanager
    def importable(self):
        """Import the project's own modules (activities) from its root"""
        root = str(self.root)
        # Two projects may name their modules alike: forget another project's.
        for name in [n for n, owner in _IMPORTED.items() if owner != root]:
            del _IMPORTED[name]
            sys.modules.pop(name, None)
        known = set(sys.modules)
        added = root not in sys.path
        if added:
            sys.path.insert(0, root)
        try:
            yield
        finally:
            for name in set(sys.modules) - known:
                module = sys.modules[name]
                paths = [getattr(module, "__file__", None) or "", *getattr(module, "__path__", [])]
                if any(p.startswith(root + os.sep) for p in paths):
                    _IMPORTED[name] = root
            if added:
                try:
                    sys.path.remove(root)
                except ValueError:
                    pass

    def _check_install(self) -> None:
        """Refuse to run activities with other versions of their packages than the lock has"""
        if self._install is None:
            from ..dependencies import other_versions

            self._install = other_versions(p.root for p in (self, *self.children.values())) or ""
        if self._install:
            raise WorkflowTestError(self._install)

    def _check_values(self, what: str, value: Any) -> None:
        """Name the field of a run's inputs or config that its schema refuses: the tool only says that one does"""
        path = self.manifest["schemas"][what]
        if wrong := _mismatch(self.schema(path), loads(canonical(value))):
            raise WorkflowTestError(f"{what} does not match {path}: {wrong}")

    def _simulate(self, session: _Session, suite: dict[str, Any], case: str, timeout: float) -> dict[str, Any]:
        """Run one suite case with its callbacks answered by session, to a settled report"""
        self._check_install()
        validate("Suite", suite)
        raised: list[Exception] = []

        def answer(message):
            try:
                return session(message)
            except Exception as exc:
                raised.append(exc)
                raise

        try:
            response = self._tool.session(
                "simulate", answer, timeout=timeout, package=self._running, suite=suite, case=case, **self._linked()
            )
        except ValueError as exc:
            if raised:
                # From a fake, not from the tool: keep it as it is.
                raise
            longer = ""
            if "timed out" in str(exc):
                longer = (
                    f". The run had {timeout:g} seconds of real time, which its fakes and activities use too: "
                    "give it more with run(..., timeout=SECONDS), at most 3600"
                )
            raise WorkflowTestError(f"workflow-tool failed: {exc}{longer}") from None
        if session.unfaked is not None:
            raise session.unfaked
        reports = response.get("reports") or []
        if len(reports) == 1 and reports[0]["state"] == NOT_DECIDED:
            raise NotDecidedLocally(render_diagnostics(response["diagnostics"], self.root))
        if len(reports) != 1 or reports[0]["state"] in UNSETTLED:
            raise WorkflowTestError(
                f"case {case} did not run to its end:\n" + render_diagnostics(response["diagnostics"], self.root)
            )
        self._note_handled(reports[0])
        return response

    def _note_handled(self, report: dict[str, Any]) -> None:
        """Keep which ``except Failed`` handlers ran, for :meth:`untried_handlers`, and which hosts stay isolated"""
        if left := {c["at"]["step_id"] for c in report.get("changes") or () if c.get("host_isolated")}:
            _ISOLATED.setdefault(self.root, set()).update(left)
        self._handled = _TRIED.setdefault(self.root, set())
        self._handled |= {
            (tuple(p["scope"] for p in s["at"]["path"]), s["at"]["step_id"]) for s in report["steps"] if s.get("failure")
        }

    def untried_handlers(self) -> list[str]:
        """The steps of this flow with an ``except Failed`` that no run of this project reached.

        It counts the runs of every object that this process opened on the
        same directory, such as ``project(".")`` in each test file.

        A step in the body of a ``w.map`` has the map's ID before it: ``each/check``.
        Empty before the first run of this object.
        """
        if self._handled is None:
            return []
        out = []
        for step_id, nodes in self.steps.items():
            for n in nodes:
                scope = tuple(n.get("scope", []))
                targets = set(n.get("next", {}).values())
                if any(
                    c["id"] in targets and c["use"] == "caught" and tuple(c.get("scope", [])) == scope
                    for found in self.steps.values() for c in found
                ) and (scope, step_id) not in self._handled:
                    out.append("/".join([*scope, step_id]))
        return sorted(out)

    def _check_case(self, suite_id: str, case: dict[str, Any]) -> None:
        """Refuse a promoted case the build would refuse or that does not give the run's outcome"""
        ref = f"{suite_id}/{case['id']}"
        response = self._tool.run(
            "simulate", package=self._running, suite=suite_of(suite_id, case), case=ref, **self._linked()
        )
        codes = {d["code"] for d in response["diagnostics"]}
        if "invalid_suite" in codes:
            shown = [{k: v for k, v in d.items() if k not in ("span", "pointer")} for d in response["diagnostics"]]
            raise ValueError(
                f"{ref}: a fake gave an answer the platform could not give; a result must match its request:\n"
                + render_diagnostics(shown, self.root)
            )
        # The build's sandbox runs activities; everything else is checked here.
        if not response["ok"] and "isolated_runtime_unavailable" not in codes:
            raise ValueError(f"{ref} does not replay:\n" + render_diagnostics(response["diagnostics"], self.root))

    def run(
        self,
        workflow: str | None = None,
        *,
        inputs: dict[str, Any],
        trigger: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        fakes: Fakes | None = None,
        seed: int = _SEED,
        timeout: float = 300,
        cause: dict[str, Any] | None = None,
    ) -> Run:
        """Run the flow once against fakes, offline.

        Args:
            workflow: The entry function or project name (checked when given).
            inputs: The start's inputs.
            trigger: ``{kind, source_oid?, key?, rule?, late_ms?}``, which the flow sees, and
                how the start is held: ``delay_seconds`` or ``start_at_ms``
                (at most 7 days), or ``flush`` to start at once. Events in
                ``fakes.events`` queue up while a keyed run is held; a flush
                event starts it at once. ``rule`` is for kind ``dr`` only, and ``late_ms``
                for ``dr`` and ``schedule``.
            config: Profile config for this run. Defaults to ``{}``. The rules
                of a saved profile apply: no field with the name of a policy
                setting, no null, and nothing that looks like a credential.
            fakes: The outside world. Defaults to empty fakes.
            seed: Activity random seed.
            timeout: Seconds of real time that the whole run may take, at most 3600. Raise it
                for fakes that are slow, such as one that makes a real search.
            cause: What the platform knows of the event that started a run of
                kind ``dr``: any of ``sid``, ``hostname``, ``detect_id``, ``event_id``
                and ``event_time_ms``. The flow does not see it. It gives
                ``run.about`` its links, and a subject when ``[about]`` has none.

        Returns:
            Run: State, output, steps, intents and every callback.

        Raises:
            UnfakedCall: A read, effect, approval or child had no fake.
            WorkflowTestError: The project does not compile or the tool failed.
        """
        fakes = fakes or Fakes()
        # The same rules that a profile is saved with, so a field that no
        # profile can hold fails here and not at the first deployment.
        from ...sdk.workflows import check_config

        try:
            check_config(config or {})
        except ValueError as exc:
            raise WorkflowTestError(str(exc)) from None
        case_trigger, delay_ms = _start(trigger or {}, fakes.clock_ms)
        start = fakes.clock_ms
        events = [dict(e) for e in fakes.events.items]
        if delay_ms:
            # The keyed run is held for the delay while events coalesce; a
            # flush event during the delay makes it due at once.
            flushes = [e["offset_ms"] for e in events if e["flush"] and e["offset_ms"] < delay_ms]
            shift = min([delay_ms, *flushes])
            start += shift
            for e in events:
                e["offset_ms"] = max(0, e["offset_ms"] - shift)
        fakes.now_ms = start
        tables_seed = fakes.tables.live()
        observations = []
        for e in events:
            o = {"kind": "event", "offset_ms": e["offset_ms"], "value": e["value"]}
            if e["flush"]:
                o["flush"] = True
            observations.append(o)
        case = {
            "id": LOCAL_CASE,
            "name": "local run",
            "inputs": inputs,
            "config": config or {},
            "clock_ms": start,
            "seed": seed,
            "trigger": case_trigger,
            "observations": observations,
            "expect": {"state": "completed", "assertions": []},
        }
        if cause is not None:
            if case_trigger["kind"] != "dr":
                raise WorkflowTestError('cause is the event of a start of kind "dr": add trigger={"kind": "dr"}')
            try:
                validate("RunCause", cause)
            except ValueError as exc:
                raise WorkflowTestError(f"invalid cause: {exc}") from None
            case["cause"] = copy.deepcopy(cause)
        number = fakes.store.runs + 1
        if number > 1:
            # Else a run would replace what the one before saved under its own ID.
            case["run"] = {"run_id": _run_id(number), "org": _LOCAL_ORG}
        suite = suite_of(LOCAL_SUITE, case)
        self._build_for(suite)
        manifest = self.manifest
        entry = manifest.get("entry", "")
        if workflow is not None and workflow not in (manifest.get("name"), entry.partition(":")[2]):
            raise WorkflowTestError(f"this project's flow is {entry!r}, not {workflow!r}")
        kinds = manifest["capabilities"]["triggers"]
        if case_trigger["kind"] not in kinds:
            raise WorkflowTestError(
                f"the trigger {case_trigger['kind']!r} is not one of this workflow: give the run one of {', '.join(kinds)}, "
                f"such as trigger={{'kind': {kinds[0]!r}}}, or add it to triggers in workflow.toml"
            )
        declared = manifest["capabilities"]["tables"]
        unknown = sorted(set(fakes.store.tables) - set(declared))
        if unknown:
            raise WorkflowTestError(f"tables {unknown} are not declared under [tables] in workflow.toml")
        self._check_values("inputs", inputs)
        self._check_values("config", config or {})
        session = _Session(self, fakes, start)
        session.events = events
        # A run that was refused above saved nothing.
        fakes.store.runs = number
        response = self._simulate(session, suite, f"{LOCAL_SUITE}/{LOCAL_CASE}", timeout)
        ended = response["reports"][0]["clock_ms"]
        session.check_left(ended)
        fakes.now_ms = max(fakes.now_ms, ended)
        run = Run(self, response, session, case, tables_seed, fakes.store.live(ended))
        for step_id, tb in session.failures:
            print(f"activity at step {step_id!r} raised:\n{tb}", file=sys.stderr)
        return run


def project(
    directory: str | Path = ".",
    *,
    wheels_dir: str | Path | None = None,
    tool=None,
    package: dict[str, Any] | None = None,
    children: Iterable["str | Path | Project"] = (),
) -> Project:
    """Open a workflow project for local runs; it compiles on first use.

    Args:
        directory: Project root (activities are imported from here).
        wheels_dir: Directory with the project's locked wheels, and with those
            of every child given as a directory. Defaults to that of
            ``limacharlie workflow test --wheels-dir``.
        tool: A Toolchain; defaults to the installed workflow-tool.
        package: Use this prebuilt Bundle instead of compiling.
        children: The projects of child workflows (``w.subflow``), also of
            children of children. Each must build a package that the lock pins.
            Give ``project(DIR, wheels_dir=...)`` for a child with wheels in a
            directory of their own.
            A call that ``fakes.children`` does not answer then runs the real
            child, with the config of ``workflow.test-children.json``. Its
            steps take their answers from the same fakes, by the same names.
    """
    return Project(directory, wheels_dir=wheels_dir, tool=tool, package=package, children=children)


def write_case(suite_path: str | Path, run: Run, ref: str, *, name: str | None = None) -> dict[str, Any]:
    """Insert or replace ``run.to_case(ref)`` in a v3 suite file and return the suite.

    The file stays readable: it is written indented, with its keys in the order
    they had, and keeps its permissions.
    """
    from ..toolchain import write_file

    promoted = run.to_case(ref, name=name)
    path = Path(suite_path)
    suite = loads(path.read_bytes())
    if not has_no_case(suite):
        validate("Suite", suite)
    for entry in suite["suites"]:
        if entry["id"] == promoted["suite_id"]:
            entry["cases"] = [c for c in entry["cases"] if c["id"] != promoted["case"]["id"]]
            entry["cases"].append(promoted["case"])
            break
    else:
        suite["suites"].append(
            {"id": promoted["suite_id"], "name": promoted["suite_id"], "cases": [promoted["case"]]}
        )
    validate("Suite", suite)
    text = json.dumps(suite, indent=2, ensure_ascii=False) + "\n"
    write_file(path, text.encode(), stat.S_IMODE(path.stat().st_mode))
    return suite
