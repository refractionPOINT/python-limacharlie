"""In-memory fakes for the local test loop. Nothing here touches the network."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, MutableMapping
from typing import Any

from ..contract import CATALOG, canonical, validate
from ..tables import TableStore

# 2026-01-01T00:00:00Z: a fixed default so runs are reproducible.
DEFAULT_CLOCK_MS = 1767225600000

_ADAPTER_FAULTS = {
    "failed": ("unknown", "not_sent", "conflict"),
    "denied": ("denied", "authorization_revoked"),
    "timed_out": ("deadline",),
}
# What each step can report when it fails. The first code is the default.
# A child workflow that did not complete has no code.
_FAULTS: dict[str, dict[str, tuple[str, ...]]] = {
    "read": _ADAPTER_FAULTS,
    # An effect never fails with an unknown outcome: that needs resolution.
    "effect": {**_ADAPTER_FAULTS, "failed": ("not_sent", "conflict"), "unknown": ("outcome_unknown",)},
    "approval": {"denied": _ADAPTER_FAULTS["denied"], "timed_out": ("deadline",)},
    "signal": {"timed_out": ("deadline",)},
    "activity": {
        "failed": (
            "user_error", "infrastructure", "lease_expired", "oom", "timeout", "import_error", "output_too_large",
            "conflict", "read_limit",
        )
    },
    "child": {"failed": (), "timed_out": (), "denied": (), "unknown": ()},
    "table": {"failed": ("table_invalid", "reference_invalid"), "denied": ("authorization_revoked",)},
}


class Fault(Exception):
    """Raise from a read, effect, approval, activity or child fake to fail the step as the platform would.

    ``status`` and the ``code`` each step can report (the first is the default):

    - read: ``failed`` (``unknown``, ``not_sent``, ``conflict``), ``denied``
      (``denied``, ``authorization_revoked``), ``timed_out``
    - effect: ``failed`` (``not_sent``, ``conflict``), ``denied`` as a read,
      and ``unknown`` or ``timed_out``, an ambiguous outcome that needs
      resolution
    - read and effect: ``failed`` also with each reason in the operation's
      ``refusals`` in the catalog, such as ``case_changed``. A read that is
      refused with one of these or with ``conflict`` is not retried, and a
      ``ctx.read`` ends its step with the same code
    - effect: ``Fault("failed", "case_merged", merged_into=9)`` names the case
      that the refused one was merged into. The failed item of a map has it
    - approval: ``denied``, ``timed_out``
    - activity: ``failed`` (``user_error``, which ``on: ["exception"]``
      retries, ``infrastructure`` and ``lease_expired``, retried as lost,
      ``oom``, ``timeout``, ``import_error``, ``output_too_large``,
      ``read_limit``, ``conflict`` and the ``refusals`` of the reads it declares)
    - child workflow, without a code: ``failed`` (however the child ended,
      also cancelled or partial), ``timed_out`` (the step's own deadline),
      ``denied``, ``unknown`` (the child needs resolution)
    - table step (``fakes.table_faults``): ``failed`` (``table_invalid``,
      ``reference_invalid``), ``denied``
    """

    # When the answer arrived, where a suite case says so.
    offset_ms = 0
    # False for a ctx.read that the case's attempt did not come to.
    asked = True

    def __init__(self, status: str = "failed", code: str | None = None, *, merged_into: int | None = None):
        super().__init__(status if code is None else f"{status}:{code}")
        self.status = status
        self.code = code
        self.merged_into = merged_into

    def result(self, kind: str, *operations: str) -> dict[str, Any]:
        """The fault as a ``kind`` step reports it; refuses one that step cannot have

        A read, an effect, and an activity for its reads, also take the
        reasons for which their operations refuse, as the catalog lists them.
        """
        faults = dict(_FAULTS[kind])
        for operation in operations:
            refusals = CATALOG["operations"][operation].get("refusals", ())
            faults["failed"] += tuple(r for r in refusals if r not in faults["failed"])
        codes = faults.get(self.status)
        if codes == () and self.code is None:
            return {"status": self.status}
        code = self.code or (codes[0] if codes else None)
        if code not in (codes or ()):
            allowed = "; ".join(f"{s} ({', '.join(c)})" if c else s for s, c in faults.items())
            article = "an" if kind[0] in "ae" else "a"
            what = f"{article} {kind} step" + (f" with {', '.join(operations)}" if operations else "")
            raise ValueError(f"{self} is not a fault of {what}; use {allowed}")
        if self.merged_into is None:
            return {"status": self.status, "code": code}
        if kind != "effect" or (self.status, code) != ("failed", "case_merged"):
            raise ValueError(f"{self}: only an effect that fails with case_merged has merged_into")
        if type(self.merged_into) is not int or not 0 < self.merged_into < 1 << 53:
            raise ValueError(f"{self}: merged_into is the number of a case, not {self.merged_into!r}")
        return {"status": self.status, "code": code, "value": {"merged_into": self.merged_into}}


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
    soon as a step waits for it. One with a time arrives only at that time, as
    in a real run: before the wait opens or after its deadline it is refused.
    It answers another wait for the name when that one is open at the time.
    """

    def __init__(self) -> None:
        self._queue: dict[str, list[tuple[int | None, Any]]] = {}

    def __setitem__(self, name: str, value: Any) -> None:
        self._queue.setdefault(name, []).append((None, copy.deepcopy(value)))

    def at(self, offset_ms: int, name: str, value: Any) -> "Signals":
        """Deliver ``value`` on ``name`` at ``offset_ms`` after the run starts"""
        if type(offset_ms) is not int or offset_ms < 0:
            raise ValueError("offset_ms must be a non-negative integer")
        self._queue.setdefault(name, []).append((offset_ms, copy.deepcopy(value)))
        return self

    def take(self, name: str, opened_ms: int, deadline_ms: int) -> tuple[int | None, Any] | None:
        """The first signal that comes while a wait is open, or None. Times are after the run starts"""
        queue = self._queue.get(name, [])
        due = [s for s in queue if s[0] is None or opened_ms <= s[0] < deadline_ms]
        if not due:
            return None
        first = min(due, key=lambda s: opened_ms if s[0] is None else s[0])
        # By identity: two signals can be equal, and a value can be anything.
        queue[:] = [s for s in queue if s is not first]
        return first

    def drop_early(self, name: str, opened_ms: int) -> list[int]:
        """Remove the signals that came before ``opened_ms`` and that no wait took. Return when they came"""
        queue = self._queue.get(name, [])
        early = [at for at, _ in queue if at is not None and at < opened_ms]
        queue[:] = [s for s in queue if s[0] is None or s[0] >= opened_ms]
        return early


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
      only the declared projection of it. Raise :class:`Fault` to fail it.
    - ``effects[operation]``: the operation's receipt (its ``outputs``
      model), or ``callable(intent) -> receipt``.
    - ``approvals[step_id]``: ``True``/``"approve"``, ``False``/``"deny"`` or
      ``callable(intent) -> bool``.
    - ``activities[alias]``: optional override of a real activity, a value or
      ``callable(inputs) -> value``. Unset activities run your real code.
    - ``children[alias]``: the output of a child workflow (``w.subflow``), or
      ``callable(inputs) -> output``. Raise :class:`Fault` for a child that
      did not complete. Without a fake, the child runs if the project has it
      (``project(..., children=[DIR])``), with these same fakes.
    - ``signals``, ``events``: see :class:`Signals` and :class:`Events`.
    - ``tables[alias][key] = value``: seed records; read them after the run.
    - ``table_faults[step_id] = Fault(...)``: fail that table step.

    A read, effect, approval or child with no fake fails the test with the step ID.
    """

    def __init__(self, *, clock_ms: int = DEFAULT_CLOCK_MS, tables: dict[str, dict] | None = None):
        if type(clock_ms) is not int or clock_ms < 1:
            raise ValueError("clock_ms must be a positive integer (epoch ms)")
        self.clock_ms = clock_ms
        self.now_ms = clock_ms
        self.reads: dict[str, Any] = {}
        self.effects: dict[str, Any] = {}
        self.approvals: dict[str, Any] = {}
        self.activities: dict[str, Any] = {}
        self.children: dict[str, Any] = {}
        self.signals = Signals()
        self.events = Events()
        self.table_faults: dict[str, Fault] = {}
        self.store = TableStore(tables or {})
        self.tables = Tables(self)

    def answer(self, kind: str, key: str, argument: Any) -> tuple[bool, Any]:
        """Return ``(found, value)`` for a read, effect, approval, activity or child fake.

        The value of a constant fake is the test's own object: copy it before use.
        """
        registry: dict[str, Any] = {
            "read": self.reads,
            "effect": self.effects,
            "approval": self.approvals,
            "activity": self.activities,
            "child": self.children,
        }[kind]
        if key not in registry:
            return False, None
        fake = registry[key]
        return True, fake(copy.deepcopy(argument)) if isinstance(fake, Callable) else fake
