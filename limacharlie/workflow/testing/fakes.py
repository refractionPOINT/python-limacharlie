"""In-memory fakes for the local test loop. Nothing here touches the network."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, MutableMapping
from typing import Any

from ..contract import canonical, validate
from ..tables import TableStore

# 2026-01-01T00:00:00Z: a fixed default so runs are reproducible.
DEFAULT_CLOCK_MS = 1767225600000

_READ_FAILURES = {"not_sent", "conflict", "unknown"}


class Fault(Exception):
    """Raise from a read or effect fake to return a failed result to the flow.

    ``status`` is one of ``failed`` (code ``not_sent``, ``conflict`` or
    ``unknown``), ``timed_out``, ``denied`` or, for effects only, ``unknown``
    (an ambiguous outcome).
    """

    def __init__(self, status: str = "failed", code: str = "unknown"):
        super().__init__(f"{status}:{code}")
        self.status = status
        self.code = code

    def result(self) -> dict[str, Any]:
        out = {"status": self.status}
        if self.code:
            out["code"] = self.code
        return out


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
    test exercises the timeout branch.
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

    def take(self, name: str) -> tuple[int | None, Any] | None:
        queue = self._queue.get(name)
        if not queue:
            return None
        return queue.pop(0)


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

        An alias used without a definition accepts any scalar column and has
        the default 7-day TTL. Define it to get the engine's type checks.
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

    - ``reads[alias]``: a value, or ``callable(args) -> value``. Raise
      :class:`Fault` for a failed read.
    - ``effects[operation]``: a value, or ``callable(intent) -> value``.
    - ``approvals[step_id]``: ``True``/``"approve"``, ``False``/``"deny"`` or
      ``callable(intent) -> bool``.
    - ``activities[alias]``: optional override of a real activity, a value or
      ``callable(inputs) -> value``. Unset activities run your real code.
    - ``signals``, ``events``: see :class:`Signals` and :class:`Events`.
    - ``tables[alias][key] = value``: seed records; read them after the run.
    - ``table_faults``: step IDs whose table operations fail as unavailable.

    A read, effect or approval with no fake fails the test with the step ID.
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
        self.signals = Signals()
        self.events = Events()
        self.table_faults: set[str] = set()
        self.store = TableStore(tables or {})
        self.tables = Tables(self)

    def answer(self, kind: str, key: str, argument: Any) -> tuple[bool, Any]:
        """Return ``(found, value)`` for a read, effect, approval or activity fake"""
        registry: dict[str, Any] = {
            "read": self.reads,
            "effect": self.effects,
            "approval": self.approvals,
            "activity": self.activities,
        }[kind]
        if key not in registry:
            return False, None
        fake = registry[key]
        value = fake(copy.deepcopy(argument)) if isinstance(fake, Callable) else copy.deepcopy(fake)
        return True, value
