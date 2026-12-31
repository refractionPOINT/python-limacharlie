"""In-memory fakes for the local test loop. Nothing here touches the network."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, MutableMapping
from typing import Any

from ..contract import CATALOG, LIMITS, canonical, validate
from ..reads import HTTP_READS
from ..tables import TableStore
from .answers import _Ready, ready_answer
from .http import as_answered

# 2026-01-01T00:00:00Z: a fixed default so runs are reproducible.
DEFAULT_CLOCK_MS = 1767225600000
# The operation of a w.ask, which only a step of a flow has.
ASK = "ai.ask@1"
# The largest answer that reconcile_run takes from a person.
MAX_ENTERED = 64 << 10

_ADAPTER_FAULTS = {
    "failed": ("unknown", "not_sent", "conflict"),
    # Of a policy. A person denies an approval only.
    "denied": ("authorization_revoked", "denied"),
    "timed_out": ("deadline",),
}
# Reasons that the engine itself gives a read or an effect, whatever the operation. In all of them nothing was done.
_REFUSED = ("send_window_passed", "destination_busy", "gateway_refused", "request_refused")
# After these a w.poll asks again: nobody said anything about what it waits for.
ASKS_AGAIN = ("unknown", "not_sent", "send_window_passed", "destination_busy", "capacity_busy", "rate_limited")
# What each step can report when it fails. The first code is the default.
# A child workflow that did not complete has no code.
_FAULTS: dict[str, dict[str, tuple[str, ...]]] = {
    "read": {**_ADAPTER_FAULTS, "failed": ("unknown", "not_sent", "conflict", *_REFUSED)},
    # With the reasons of ai.ask@1, which failures() adds.
    "ask": {**_ADAPTER_FAULTS, "failed": ("unknown", "not_sent", "conflict", *_REFUSED)},
    # A poll asks again until its time passed: with answers that were not ready, or without any.
    "poll": {
        **_ADAPTER_FAULTS, "failed": ("unknown", "not_sent", "conflict", *_REFUSED), "timed_out": ("not_ready", "unknown"),
    },
    # An effect never fails with an unknown outcome: that needs resolution.
    "effect": {
        **_ADAPTER_FAULTS, "failed": ("not_sent", "conflict", *_REFUSED, "not_applied"), "unknown": ("outcome_unknown",),
    },
    "approval": {"denied": ("denied", "authorization_revoked"), "timed_out": ("deadline",)},
    "signal": {"timed_out": ("deadline",)},
    "reference": {"failed": ("reference_in_use",)},
    "claim": {"failed": ("budget_exceeded",)},
    "activity": {
        "failed": (
            "user_error", "infrastructure", "lease_expired", "oom", "timeout", "import_error", "output_too_large",
            "number_too_large", "read_limit", "credential_in_data", "conflict", "gateway_refused", "request_refused",
        )
    },
    "child": {"failed": (), "timed_out": (), "denied": (), "unknown": ()},
    "table": {"failed": ("table_invalid", "reference_invalid"), "denied": ("authorization_revoked",)},
}


def failures(kind: str, *operations: str) -> dict[str, tuple[str, ...]]:
    """The codes with which a ``kind`` step can fail, by status, with those for which its operations refuse"""
    faults = dict(_FAULTS[kind])
    for operation in (ASK,) if kind == "ask" else operations:
        refusals = CATALOG["operations"][operation].get("refusals", ())
        faults["failed"] += tuple(r for r in refusals if r not in faults["failed"])
    return faults


class Fault(Exception):
    """Raise from a fake to fail the step as the platform would: ``fakes.reads["user"] = Fault("denied")``.

    ``status`` and the ``code`` each step can report (the first is the default):

    - read: ``failed`` (``unknown``, ``not_sent``, ``conflict``), ``denied``
      (``authorization_revoked``, ``denied``), ``timed_out``
    - ``w.poll``: as a read, for the check that the fake answers. After
      ``failed`` with ``unknown``, ``not_sent``, ``rate_limited`` and others that say
      nothing about the answer it asks again. ``timed_out`` ends the poll:
      ``not_ready``, or ``unknown`` when no check got an answer
    - ``w.ask``: as a read, and ``failed`` also with ``ai_unavailable`` (the
      provider had no answer), ``ai_answer_invalid`` and ``ai_answer_cut`` (it did
      not fit the schema or ``max_output_tokens``), ``ai_refused``,
      ``ai_limit_reached`` (the policy's ``limits.ai_tokens``), ``agent_not_found``
      and the other ``refusals`` of ``ai.ask@1``. ``rate_limited`` is the end of the
      wait that the engine does first, within the time of the step
    - effect: ``failed`` (``not_sent``, ``conflict``, and ``not_applied``: the
      action went out and had no effect, which a person can also say of an
      unknown outcome), ``denied`` as a read, and ``unknown`` or
      ``timed_out``, an ambiguous outcome that needs resolution. For
      an action that a person says was applied, see :class:`Applied`
    - read and effect: ``failed`` also with ``send_window_passed``,
      ``destination_busy``, ``gateway_refused`` and ``request_refused``: the
      platform did not get the request through, and nothing was done
    - read and effect: ``failed`` also with each reason in the operation's
      ``refusals`` in the catalog, such as ``case_changed``. A read that is
      refused with one of these, or with ``conflict``, ``gateway_refused`` or
      ``request_refused``, is not retried, and a ``ctx.read`` ends its step
      with the same code
    - effect: ``Fault("failed", "case_merged", merged_into=9)`` names the case
      that the refused one was merged into. The failed item of a map has it
    - ``http.get@1``, ``http.query@1`` and ``http.send@1``: ``Fault("failed", "http_refused",
      response={"status": 409, "json": {...}})`` is what the service answered.
      The failed item of a map has it
    - ``extension.request@1`` and ``extension.read@1``: ``Fault("failed", "extension_refused",
      response={"message": "There is no such ticket"})`` is the extension that says it did nothing
    - ``http.get@1`` and ``http.query@1``: ``Fault("failed", "unknown",
      response={"status": 500})`` is an error of the service, which is no answer to the question. Without the
      response the service said nothing. When the last try ends so, the step is
      ``failed`` after an error, and ``timed_out`` after a silence
    - approval: ``denied``, ``timed_out``
    - activity: ``failed`` (``user_error``, which ``on: ["exception"]``
      retries, ``infrastructure`` and ``lease_expired``, retried as lost,
      ``oom``, ``timeout``, ``import_error``, ``output_too_large``,
      ``number_too_large``, ``read_limit``, ``credential_in_data``, and as its reads end it:
      ``conflict``, ``gateway_refused``, ``request_refused`` and the
      ``refusals`` of the reads it declares)
    - child workflow, without a code: ``failed`` (however the child ended,
      also cancelled or partial), ``timed_out`` (the step's own deadline),
      ``denied``, ``unknown`` (the child needs resolution)
    - ``w.reference``: ``failed`` (``reference_in_use``, another run holds the
      name), and ``w.claim``: ``failed`` (``budget_exceeded``, the run that owns the
      key cannot take more)
    - table step (``fakes.table_faults``): ``failed`` (``table_invalid``,
      ``reference_invalid``), ``denied``
    """

    # When the answer arrived, where a suite case says so.
    offset_ms = 0
    # False for a ctx.read that the case's attempt did not come to.
    asked = True

    def __init__(
        self,
        status: str = "failed",
        code: str | None = None,
        *,
        merged_into: int | None = None,
        response: dict[str, Any] | None = None,
    ):
        super().__init__(status if code is None else f"{status}:{code}")
        self.status = status
        self.code = code
        self.merged_into = merged_into
        self.response = response

    def result(self, kind: str, *operations: str) -> dict[str, Any]:
        """The fault as a ``kind`` step reports it; refuses one that step cannot have

        A read, an effect, and an activity for its reads, also take the
        reasons for which their operations refuse, as the catalog lists them.
        """
        faults = failures(kind, *operations)
        codes = faults.get(self.status)
        if codes == () and self.code is None:
            if self.response is not None or self.merged_into is not None:
                raise ValueError(f"{self}: the result of this step has no response and no merged_into")
            return {"status": self.status}
        code = self.code or (codes[0] if codes else None)
        if code not in (codes or ()):
            allowed = "; ".join(f"{s} ({', '.join(c)})" if c else s for s, c in faults.items())
            article = "an" if kind[0] in "ae" else "a"
            what = f"{article} {kind} step" + (f" with {', '.join(operations)}" if operations else "")
            raise ValueError(f"{self} is not a fault of {what}; use {allowed}")
        if self.response is not None and self.merged_into is not None:
            raise ValueError(f"{self}: use response or merged_into, not both")
        if self.response is not None:
            return {"status": self.status, "code": code, "value": self._checked_response(kind, code, operations)}
        if self.merged_into is None:
            return {"status": self.status, "code": code}
        if kind != "effect" or (self.status, code) != ("failed", "case_merged"):
            raise ValueError(f"{self}: only an effect that fails with case_merged has merged_into")
        if type(self.merged_into) is not int or not 0 < self.merged_into < 1 << 53:
            raise ValueError(f"{self}: merged_into is the number of a case, not {self.merged_into!r}")
        return {"status": self.status, "code": code, "value": {"merged_into": self.merged_into}}

    def _checked_response(self, kind: str, code: str | None, operations: tuple[str, ...]) -> dict[str, Any]:
        """A copy of the response as the run gets it; refuses one that the platform would not report"""
        if (self.status, code) == ("failed", "unknown") and not HTTP_READS.isdisjoint(operations):
            status = self.response.get("status") if isinstance(self.response, dict) else None
            if type(status) is not int or not (status in (408, 429) or 500 <= status < 600) or len(self.response) > 1:
                raise ValueError(
                    f"{self}: the error of a service is response={{\"status\": N}} with 408, 429 or 500 to 599, and nothing "
                    f"else of its answer, not {self.response!r}"
                )
            return dict(self.response)
        if (self.status, code) == ("failed", "extension_refused"):
            try:
                validate("ExtensionRefusal", self.response)
            except ValueError as exc:
                raise ValueError(f'{self}: response is what the extension says, {{"message": "..."}}: {exc}') from None
            return dict(self.response)
        if kind not in ("read", "poll", "effect") or (self.status, code) != ("failed", "http_refused"):
            raise ValueError(f"{self}: only an HTTP step that fails with http_refused, an HTTP read with unknown, or a call "
                "of an extension with extension_refused has a response")
        try:
            response = as_answered(self.response)
            validate("HttpResponse", response)
            size = len(canonical(response))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"{self}: response is not an HttpResponse: {exc}") from None
        status = self.response["status"]
        if not 400 <= status < 500 or status in (408, 429):
            raise ValueError(f"{self}: a service refuses with a status from 400 to 499, but not 408 or 429, not {status}")
        if status == 404 and not HTTP_READS.isdisjoint(operations):
            raise ValueError(f"{self}: for an HTTP read the status 404 is an ordinary answer, not a refusal")
        if len({"json", "text", "omitted"} & self.response.keys()) > 1:
            raise ValueError(f"{self}: a response has one of json, text and omitted")
        if size > LIMITS["http_result_bytes"]:
            raise ValueError(f"{self}: the response is {size} bytes, over the limit of {LIMITS['http_result_bytes']}")
        return copy.deepcopy(response)


class Applied(Fault):
    """An effect whose outcome was unknown until a person said that it was applied.

    ``fakes.effects["http.send@1"] = Applied({"json": {"id": "7"}})``: the run
    goes on, and the step's answer has only the fields that the person
    entered. The run refuses the fake when one is missing that every later
    path of the flow reads without a default. One that only some paths read
    may be missing: a step that reads it then fails.
    ``Applied()`` is one where nothing was entered. For an action with a
    callback the value is the callback's.
    """

    def __init__(self, value: Any = None):
        super().__init__("ok")
        self.value = {} if value is None else value

    def result(self, kind: str, *operations: str) -> dict[str, Any]:
        """What the ``kind`` step reports; refuses any step but an effect"""
        if kind != "effect":
            raise ValueError(f"a person says only of an effect that it was applied, not of a step of kind {kind}")
        try:
            size = len(canonical(self.value))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"the answer in Applied is not JSON: {exc}") from None
        if size > MAX_ENTERED:
            raise ValueError(f"the answer in Applied is {size} bytes, over the limit of {MAX_ENTERED}")
        return {"status": "ok", "by_person": True, "value": copy.deepcopy(self.value)}


class Answered:
    """Who gave an answer or a decision, together with it.

    ``by`` is a name, ``user:<user ID>`` or ``apikey:<key ID>``, or a list of them:

    - ``fakes.signals["go"] = Answered({"decision": "go"}, by="user:ana")``: one person
      or key sends an answer. Without ``Answered`` it comes through the workflow's webhook,
      and the flow reads ``answered_by`` as None
    - ``fakes.approvals["ask"] = Answered(True, by=["user:ana", "user:bo"])``: all who
      approve, as many as the quorum
    - ``fakes.approvals["ask"] = Answered(False, by=["user:ana", "user:bo"])``: ``bo`` denies
      after ``ana`` approved
    """

    def __init__(self, value: Any, by: str | list[str]):
        self.value = value
        self.by = [by] if isinstance(by, str) else list(by)
        if not self.by:
            raise ValueError("Answered needs who answered. A signal without a name comes through the workflow's webhook")
        for who in self.by:
            try:
                validate("principal", who)
            except ValueError:
                raise ValueError(
                    f"{who!r} is not a name: use 'user:<user ID>' or 'apikey:<key ID>', never an email address"
                ) from None


class Events:
    """Events that arrive in a keyed run's queue, at virtual offsets from the start"""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def at(self, offset_ms: int, value: dict[str, Any], *, flush: bool = False) -> "Events":
        """Queue ``value`` (a start's inputs) ``offset_ms`` after the run's start event"""
        if type(offset_ms) is not int or offset_ms < 0:
            raise ValueError("offset_ms must be a non-negative integer")
        if not isinstance(value, dict):
            raise ValueError("an event value is the inputs object of a keyed start")
        canonical(value)
        self.items.append({"offset_ms": offset_ms, "value": copy.deepcopy(value), "flush": flush})
        self.items.sort(key=lambda e: e["offset_ms"])
        return self

    def __len__(self) -> int:
        return len(self.items)


class Signals:
    """Signals delivered to ``w.signal`` waits: ``signals[name] = value`` or ``signals.at(...)``.

    A wait with no matching fake times out at its deadline, which is how a
    test exercises the timeout branch. ``signals[name] = value`` arrives as
    soon as a step waits for it, once: setting it again replaces it, and
    ``del signals[name]`` takes away all signals of that name. One with a time
    arrives at that time, as in a
    real run: when no step waits for its name yet, the run keeps it for the
    next wait, and a wait takes the oldest one of its name. A run keeps at most
    8 at once, over all names. A ninth is refused, and fails the test.
    An answer is one that the workflow's webhook got, unless the test says who sent it:
    ``signals[name] = Answered(value, by="user:ana")``, or ``signals.at(5000, name, value, by="user:ana")``.
    """

    def __init__(self) -> None:
        self._queue: dict[str, list[tuple[int | None, Any]]] = {}

    def __setitem__(self, name: str, value: Any) -> None:
        timed = [s for s in self._queue.get(name, []) if s[0] is not None]
        self._queue[name] = [*timed, (None, copy.deepcopy(value))]

    def __delitem__(self, name: str) -> None:
        if not self._queue.pop(name, None):
            raise KeyError(name)

    def at(self, offset_ms: int, name: str, value: Any, *, by: str | None = None) -> "Signals":
        """Deliver ``value`` on ``name`` at ``offset_ms`` after the run starts, sent by ``by`` or through the webhook"""
        if type(offset_ms) is not int or offset_ms < 0:
            raise ValueError("offset_ms must be a non-negative integer")
        if by is not None:
            value = Answered(value, by)
        self._queue.setdefault(name, []).append((offset_ms, copy.deepcopy(value)))
        return self

    def take(self, name: str, opened_ms: int, deadline_ms: int) -> tuple[int | None, Any] | None:
        """The signal that a wait gets, or None: the oldest kept one, else the first that comes in time.

        Times are after the run starts.
        """
        queue = self._queue.get(name, [])
        due = [s for s in queue if s[0] is None or s[0] < deadline_ms]
        if not due:
            return None
        first = min(due, key=lambda s: opened_ms if s[0] is None else s[0])
        # By identity: two signals can be equal, and a value can be anything.
        queue[:] = [s for s in queue if s is not first]
        return first

    def left(self, names: set[str]) -> list[tuple[int, str]]:
        """The time and name of each signal with a time that no wait has taken, of these names, oldest first"""
        return sorted((at, name) for name in names for at, _ in self._queue.get(name, []) if at is not None)

    def waiting(self, names: set[str], offset_ms: int) -> int:
        """How many signals that came by ``offset_ms`` no wait has taken, of these names"""
        return sum(at is not None and at <= offset_ms for name in names for at, _ in self._queue.get(name, []))


class TableView(MutableMapping):
    """One table alias as a mapping of key -> live value at the fakes' clock"""

    def __init__(self, fakes: "Fakes", alias: str):
        self._fakes = fakes
        self._alias = alias

    @property
    def _store(self) -> TableStore:
        return self._fakes.store

    def __getitem__(self, key: str) -> dict[str, Any]:
        row = self._store.get(self._alias, key, self._fakes.now_ms)
        if row is None:
            raise KeyError(key)
        return copy.deepcopy(row["value"])

    def __setitem__(self, key: str, value: dict[str, Any]) -> None:
        table = self._store._table(self._alias)
        expires = None
        if table.ttl_seconds:
            expires = self._fakes.now_ms + table.ttl_seconds * 1000
        self._store.seed(self._alias, key, value, expires_at_ms=expires)

    def __delitem__(self, key: str) -> None:
        if self._store.get(self._alias, key, self._fakes.now_ms) is None:
            raise KeyError(key)
        del self._store.rows[self._alias][key]

    def __iter__(self) -> Iterator[str]:
        return iter(list(self._store.live(self._fakes.now_ms).get(self._alias, {})))

    def __len__(self) -> int:
        return len(self._store.live(self._fakes.now_ms).get(self._alias, {}))

    def etag(self, key: str) -> str | None:
        """Return the record's current etag, for testing if_etag branches"""
        row = self._store.get(self._alias, key, self._fakes.now_ms)
        return None if row is None else row["etag"]


class Tables:
    """``fakes.tables[alias]`` views over one in-memory store with engine semantics"""

    def __init__(self, fakes: "Fakes"):
        self._fakes = fakes

    def define(self, alias: str, definition: dict[str, Any]) -> TableView:
        """Declare an alias with its ``workflow_table`` definition (columns, ttl_seconds, ...).

        An alias used without a definition accepts any column name the
        platform allows with a scalar value, and has the default 7-day TTL.
        Define it to get the column and type checks of the real table.
        """
        self._fakes.store.define(alias, definition)
        return TableView(self._fakes, alias)

    def __getitem__(self, alias: str) -> TableView:
        validate("id", alias)
        self._fakes.store._table(alias)
        return TableView(self._fakes, alias)

    def live(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Every live record at the fakes' clock, as a v3 suite ``tables`` seed"""
        return self._fakes.store.live(self._fakes.now_ms)


class Fakes:
    """Everything a local run needs from the outside world, faked in-process.

    - ``reads[alias]``: the operation's full result (its catalog ``outputs``
      model), or ``callable(args) -> result``. The flow and the activity see
      only the declared projection of it, and of an outside answer no field that
      looks like a credential, unless the projection names it: write the whole
      answer, with invented values. Raise :class:`Fault` to fail it.
      A ``w.poll`` asks its fake once for each check, and ``fakes.now_ms`` is the
      time of the check: ``lambda args: DONE if fakes.now_ms >= fakes.clock_ms + 60_000 else RUNNING``.
    - ``asks[alias]``: the answer of the AI to a ``w.ask``, in the form of the
      question's answer schema, or ``callable(data) -> answer``. No local run and
      no suite asks a real AI. A test with an answer that is wrong, or that the
      data talked the AI into, shows what the flow does then.
    - ``effects[operation]``: the operation's receipt (its ``outputs``
      model), or ``callable(intent) -> receipt``. :meth:`ok` writes it for
      you: ``fakes.ok("cases.create@2", case_number=7)``.
    - ``approvals[step_id]``: ``True``/``"approve"``, ``False``/``"deny"`` or
      ``callable(intent) -> bool``. ``user:approver-1`` decides, and with a quorum
      ``user:approver-2`` and so on approve too. :class:`Answered` names others.
    - ``activities[alias]``: optional override of a real activity, a value or
      ``callable(inputs) -> value``. Unset activities run your real code.
    - ``children[alias]``: the output of a child workflow (``w.subflow``), or
      ``callable(inputs) -> output``. Raise :class:`Fault` for a child that
      did not complete. Without a fake, the child runs if the project has it
      (``project(..., children=[DIR])``), with these same fakes.
    - ``claims[step_id]``: ``{"joined": True, "run_id": ...}``, another live run
      that owns the key of a ``w.claim``, or ``callable(request) -> that``.
      Without a fake this run owns the key, as no other run is here.
    - ``references[step_id]``: ``Fault("failed", "reference_in_use")`` when
      another run holds the name of a ``w.reference``. Without a fake it is bound.
    - ``signals``, ``events``: see :class:`Signals` and :class:`Events`.
    - ``tables[alias][key] = value``: seed records; read them after the run.
      ``later.tables = fakes.tables`` gives a later run the same records.
    - ``table_faults[step_id] = Fault(...)``: fail that table step.

    A read, question, effect, approval or child with no fake fails the test with the step ID.
    Any of these can also be a :class:`Fault` itself.
    """

    def __init__(self, *, clock_ms: int = DEFAULT_CLOCK_MS, tables: dict[str, dict] | None = None):
        if type(clock_ms) is not int or clock_ms < 1:
            raise ValueError("clock_ms must be a positive integer (epoch ms)")
        self.clock_ms = clock_ms
        self.now_ms = clock_ms
        self.reads: dict[str, Any] = {}
        self.asks: dict[str, Any] = {}
        self.effects: dict[str, Any] = {}
        self.approvals: dict[str, Any] = {}
        self.activities: dict[str, Any] = {}
        self.children: dict[str, Any] = {}
        self.claims: dict[str, Any] = {}
        self.references: dict[str, Any] = {}
        self.signals = Signals()
        self.events = Events()
        self.table_faults: dict[str, Fault] = {}
        self.store = TableStore(tables or {})
        self._tables = Tables(self)
        self._ready = _Ready()

    @property
    def tables(self) -> Tables:
        """The records of the project's tables. Set it to the ``tables`` of other fakes to share theirs"""
        return self._tables

    @tables.setter
    def tables(self, tables: Tables) -> None:
        if not isinstance(tables, Tables):
            raise TypeError(
                "fakes.tables takes the tables of other fakes (later.tables = first.tables). "
                "Set a record with fakes.tables[alias][key] = value"
            )
        # One store and two clocks: a record of the first run expires for the later one at its own time.
        self.store = tables._fakes.store

    def ok(self, operation: str, **fields: Any) -> "Fakes":
        """Answer an effect as the platform does when it worked, and return these fakes.

        ``Fakes().ok("cases.create@2", case_number=7).ok("sensor.isolate@1")``.
        The answer names what each request names, so it always fits. ``fields``
        are what the test chooses:

        - ``cases.create@2``: ``case_number`` (default: 1, 2, ...), ``case_id``,
          ``outcome="existing_detection"`` for a case that already had the detection
        - ``cases.note@2``: ``event_id``; ``cases.link@1``: ``changed``
        - ``cases.update@2``, ``cases.merge@2``: ``last_updated_at``, ``changed``
        - ``cases.add_entity@1``: ``changed``, and ``verdict``, the one that an entity
          which was there already had
        - ``changed=None`` of ``cases.merge@2`` and ``cases.add_entity@1`` leaves it out: the
          reply was lost, and the result is there, but nobody knows whether this request
          made it. A flow reads it with ``result.get("changed", default)``
        - ``http.send@1``: ``status`` (default 200), ``json``, ``text``
        - ``extension.request@1``: ``data`` (default ``{}``)
        - ``sensor.isolate@1``, ``sensor.rejoin@1``: ``isolated``, ``changed``
        - ``sensor.tag@1``: ``tags``, those the sensor had before
        - ``adapter.enable@3``, ``adapter.disable@3``: ``changed``
        - ``mail.quarantine@2``: ``action_id``, ``result`` (default ``pending``)
        - ``mail.quarantine_copies@2``: ``bulk_id``
        - ``notify.person@1``, ``@2``, ``notify.fleet@1``: ``notification_id``
        - ``adapter.restart@1``, ``jira.sync@1``, ``okta.suspend@1`` and
          ``quota.sensor_raise@1``: none

        An effect with a callback answers what the service calls back with:
        set ``fakes.effects[operation]`` for it.

        Raises:
            ValueError: No such effect, or its answer has no such field.
        """
        self.effects[operation] = ready_answer(operation, fields, self._ready, lambda: self.now_ms)
        return self

    def answer(self, kind: str, key: str, argument: Any) -> tuple[bool, Any]:
        """Return ``(found, value)`` for the fake of a step.

        The value of a constant fake is the test's own object: copy it before use.

        Raises:
            Fault: The fake is one, or raised one.
        """
        registry: dict[str, Any] = {
            "read": self.reads,
            "ask": self.asks,
            "effect": self.effects,
            "approval": self.approvals,
            "activity": self.activities,
            "child": self.children,
            "claim": self.claims,
            "reference": self.references,
        }[kind]
        if key not in registry:
            return False, None
        fake = registry[key]
        if isinstance(fake, Callable):
            fake = fake(copy.deepcopy(argument))
        if isinstance(fake, Fault):
            raise fake
        return True, fake
