"""In-memory Workflows tables with the engine's semantics.

The same rules the regional engine applies to ``change_records`` and to a
flow's ``table_write``: atomic batches, ``put``/``merge``/``incr``/``delete``,
``if_etag``/``if_absent`` preconditions, a TTL on every table, ``ttl_from``
and bounded never-expiring tables. Conformance is pinned by the shared
``table_vectors.json`` that the engine also executes.

Time is always explicit (``now_ms``), so a simulator's virtual clock drives
expiry deterministically.
"""

from __future__ import annotations

import copy
import re
from datetime import datetime
from typing import Any

from .contract import canonical, sha256, validate

DEFAULT_TTL_SECONDS = 604800
MIN_TTL_SECONDS = 60
MAX_KEY_BYTES = 256
MAX_READ_KEYS = 32
MAX_RECORD_BYTES = 8192
MAX_TABLES_PER_BATCH = 4
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REFERENCE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_COLUMN = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# A column that says, as whole words, that it holds a secret. "author",
# "headers" and "signature" are ordinary names.
_SECRET = re.compile(
    r"(?:^|[_-])(?:passwords?|passwd|secrets?|tokens?|cookies?|credentials?"
    r"|api[_-]*keys?|private[_-]*keys?|session[_-]*ids?)(?:[_-]|$)"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# RFC 3339: a date, a time and a timezone. A fraction may have any length.
_TIMESTAMP = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})"
)


_KEY_RULE = f"a record key is 1 to {MAX_KEY_BYTES} bytes of UTF-8 without control characters"


class TableInvalid(ValueError):
    """A schema, type or bound error: the whole batch is refused and nothing is written"""


def valid_key(key: Any) -> bool:
    """Whether key can name a record: 1 to 256 bytes of UTF-8 without control characters.

    Any other text is an ordinary key: a host name, a URL, a file path.
    """
    if not isinstance(key, str) or _CONTROL.search(key):
        return False
    try:
        return 0 < len(key.encode()) <= MAX_KEY_BYTES
    except UnicodeEncodeError:
        return False


def _check_columns(columns: Any) -> None:
    for column in columns:
        if not isinstance(column, str) or _COLUMN.fullmatch(column) is None:
            raise TableInvalid("a column name is 1 to 64 of a-z, 0-9, _ and -, and starts with a letter")
        if _SECRET.search(column):
            raise TableInvalid(f"column {column!r} names a secret: a table must not hold one")


def _number(x):
    return type(x) in (int, float)


def _timestamp(x):
    match = _TIMESTAMP.fullmatch(x) if isinstance(x, str) else None
    if match is None:
        return False
    seconds, zone = match.groups()
    try:
        datetime.fromisoformat(seconds + ("+00:00" if zone == "Z" else zone))
    except ValueError:
        return False
    return True


_CHECKS = {
    "string": lambda x: isinstance(x, str),
    "number": _number,
    "boolean": lambda x: type(x) is bool,
    "timestamp": _timestamp,
    "run": lambda x: isinstance(x, str) and _DIGEST.fullmatch(x) is not None,
    "detection": lambda x: isinstance(x, str) and _REFERENCE.fullmatch(x) is not None,
    "case": lambda x: isinstance(x, str) and _REFERENCE.fullmatch(x) is not None,
}


class Table:
    """One table definition (a ``workflow_table`` Hive record's data)"""

    def __init__(self, definition: dict[str, Any] | None = None):
        if definition is None:
            # A permissive local table: any scalar column, the default TTL.
            self.columns = None
            self.ttl_seconds = DEFAULT_TTL_SECONDS
            self.ttl_from = "write"
            self.max_records = 0
            return
        validate("WorkflowTable", definition)
        ttl = definition.get("ttl_seconds", DEFAULT_TTL_SECONDS)
        bounded = definition.get("max_records", 0)
        if (ttl == 0) != bool(bounded):
            raise TableInvalid("max_records is required exactly when ttl_seconds is 0")
        if 0 < ttl < MIN_TTL_SECONDS:
            raise TableInvalid(f"ttl_seconds is 0 or at least {MIN_TTL_SECONDS}")
        _check_columns(definition["columns"])
        self.columns = dict(definition["columns"])
        self.ttl_seconds = ttl
        self.ttl_from = definition.get("ttl_from", "write")
        self.max_records = bounded

    def accepts(self, value: Any) -> bool:
        """Whether value fits the table.

        Raises:
            TableInvalid: A column has a name that no table may have.
        """
        if not isinstance(value, dict):
            return False
        _check_columns(value)
        for column, x in value.items():
            if self.columns is None:
                if not (isinstance(x, str) or _number(x) or type(x) is bool):
                    return False
            elif column not in self.columns or not _CHECKS[self.columns[column]](x):
                return False
        try:
            return len(canonical(value)) <= MAX_RECORD_BYTES
        except ValueError:
            return False

    def column_type(self, column: str) -> str | None:
        if self.columns is None:
            return "number"
        return self.columns.get(column)


class TableStore:
    """Tables keyed by alias, each holding ``{key: {value, etag, expires_at_ms?}}``"""

    def __init__(self, tables: dict[str, dict[str, Any]] | None = None, *, strict: bool = False):
        self.tables: dict[str, Table] = {}
        self.rows: dict[str, dict[str, dict[str, Any]]] = {}
        self.strict = strict
        self._seq = 0
        # How many local runs used these records.
        self.runs = 0
        for alias, definition in (tables or {}).items():
            self.define(alias, definition)

    def define(self, alias: str, definition: dict[str, Any] | None) -> None:
        """Declare a table alias with its Hive definition (None = permissive)"""
        validate("id", alias)
        self.tables[alias] = Table(definition)
        self.rows.setdefault(alias, {})

    def _table(self, alias: str) -> Table:
        if alias not in self.tables:
            if self.strict:
                raise TableInvalid(f"unknown table {alias!r}")
            self.define(alias, None)
        return self.tables[alias]

    def _etag(self, alias: str, key: str) -> str:
        self._seq += 1
        return sha256(canonical(["wf.local.etag", alias, key, self._seq]))

    def seed(
        self,
        alias: str,
        key: str,
        value: dict[str, Any],
        *,
        etag: str | None = None,
        expires_at_ms: int | None = None,
    ) -> str:
        """Place a record directly, bypassing preconditions (test setup)"""
        table = self._table(alias)
        if not valid_key(key):
            raise TableInvalid(_KEY_RULE)
        if not table.accepts(value):
            raise TableInvalid(f"record does not match table {alias!r}")
        row: dict[str, Any] = {"value": copy.deepcopy(value), "etag": etag or self._etag(alias, key)}
        if expires_at_ms is not None and not table.max_records:
            row["expires_at_ms"] = expires_at_ms
        self.rows[alias][key] = row
        return row["etag"]

    def get(self, alias: str, key: str, now_ms: int) -> dict[str, Any] | None:
        """Return the live row, or None when absent or expired"""
        self._table(alias)
        row = self.rows[alias].get(key)
        if row is None or ("expires_at_ms" in row and now_ms >= row["expires_at_ms"]):
            return None
        return row

    def live(self, now_ms: int) -> dict[str, dict[str, dict[str, Any]]]:
        """Every live record as ``{alias: {key: {value, expires_at_ms?}}}``"""
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for alias, rows in self.rows.items():
            for key in rows:
                row = self.get(alias, key, now_ms)
                if row is not None:
                    entry = {"value": copy.deepcopy(row["value"])}
                    if "expires_at_ms" in row:
                        entry["expires_at_ms"] = row["expires_at_ms"]
                    out.setdefault(alias, {})[key] = entry
        return out

    def read(self, keys: list[dict[str, str]], now_ms: int) -> list[dict[str, Any]]:
        """Read records in key order; an absent one has an empty value and no etag"""
        if not isinstance(keys, list) or not 0 < len(keys) <= MAX_READ_KEYS:
            raise TableInvalid(f"table_read takes 1 to {MAX_READ_KEYS} keys")
        seen = set()
        for item in keys:
            try:
                validate("TableKey", item)
            except ValueError as exc:
                raise TableInvalid(str(exc)) from None
            if not valid_key(item["key"]):
                raise TableInvalid(_KEY_RULE)
            seen.add((item["table"], item["key"]))
        if len(seen) != len(keys):
            raise TableInvalid("each table and key may appear once per read")
        if len({alias for alias, _ in seen}) > MAX_TABLES_PER_BATCH:
            raise TableInvalid(f"a read spans at most {MAX_TABLES_PER_BATCH} tables")
        out = []
        for item in keys:
            row = self.get(item["table"], item["key"], now_ms)
            record: dict[str, Any] = {"table": item["table"], "key": item["key"], "value": {}}
            if row is not None:
                record["value"] = copy.deepcopy(row["value"])
                record["etag"] = row["etag"]
                if "expires_at_ms" in row:
                    record["expires_at_ms"] = row["expires_at_ms"]
            out.append(record)
        return out

    def _ttl(self, table: Table) -> int:
        return table.ttl_seconds

    def apply(self, ops: list[dict[str, Any]], now_ms: int) -> dict[str, Any]:
        """Apply one atomic batch and return RecordChanges.

        Raises:
            TableInvalid: Schema, type or bound error; nothing is written.
        """
        if not isinstance(ops, list) or not 0 < len(ops) <= 32:
            raise TableInvalid("a batch holds 1 to 32 ops")
        seen = set()
        for op in ops:
            try:
                validate("RecordOp", op)
            except ValueError as exc:
                raise TableInvalid(str(exc)) from None
            if not valid_key(op["key"]):
                raise TableInvalid(_KEY_RULE)
            pair = (op["table"], op["key"])
            if pair in seen:
                raise TableInvalid("each table and key may appear once per batch")
            seen.add(pair)
        if len({op["table"] for op in ops}) > MAX_TABLES_PER_BATCH:
            raise TableInvalid("a batch spans at most 4 tables")
        # Pass 1: schema, type and bound errors refuse the request.
        for op in ops:
            table = self._table(op["table"])
            kind = op["op"]
            ttl = self._ttl(table)
            if op.get("ttl_seconds") and not MIN_TTL_SECONDS <= op["ttl_seconds"] <= ttl:
                raise TableInvalid(f"a per-op ttl_seconds is {MIN_TTL_SECONDS} up to the table's TTL")
            if op.get("if_absent") and "if_etag" in op:
                raise TableInvalid("use if_etag or if_absent, not both")
            if kind in ("put", "merge"):
                if "value" not in op or not table.accepts(op["value"]):
                    raise TableInvalid(f"value does not match table {op['table']!r}")
                if {"column", "by"} & op.keys():
                    raise TableInvalid(f"{kind} takes no column or by")
            elif kind == "incr":
                if "value" in op:
                    raise TableInvalid("incr takes no value")
                _check_columns([op["column"]] if "column" in op else [])
                if "column" not in op or "by" not in op or table.column_type(op["column"]) != "number":
                    raise TableInvalid("incr needs a number column and by")
            elif {"value", "column", "by", "ttl_seconds"} & op.keys():
                raise TableInvalid("delete takes no value, column, by or ttl_seconds")
        # Pass 2: preconditions and counts against a scratch copy.
        scratch = {alias: dict(rows) for alias, rows in self.rows.items()}
        counts = {alias: len(self.live(now_ms).get(alias, {})) for alias in self.tables}
        seq = self._seq
        results: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []

        def current(alias, key):
            row = scratch[alias].get(key)
            if row is None or ("expires_at_ms" in row and now_ms >= row["expires_at_ms"]):
                return None
            return row

        for op in ops:
            alias, key, kind = op["table"], op["key"], op["op"]
            table = self.tables[alias]
            before = current(alias, key)
            if op.get("if_absent") and before is not None:
                conflicts.append({"table": alias, "key": key, "reason": "exists"})
                continue
            if "if_etag" in op and before is None:
                conflicts.append({"table": alias, "key": key, "reason": "absent"})
                continue
            if "if_etag" in op and op["if_etag"] != before["etag"]:
                conflicts.append({"table": alias, "key": key, "reason": "etag_mismatch"})
                continue
            if kind == "delete":
                if before is not None:
                    del scratch[alias][key]
                    counts[alias] -= 1
                    results.append({"table": alias, "key": key, "action": "delete"})
                else:
                    results.append({"table": alias, "key": key, "action": "noop"})
                continue
            if before is None and table.max_records:
                if counts[alias] >= table.max_records:
                    conflicts.append({"table": alias, "key": key, "reason": "table_full"})
                    continue
                counts[alias] += 1
            value = copy.deepcopy(before["value"]) if before is not None and kind != "put" else {}
            if kind == "put":
                value = copy.deepcopy(op["value"])
            elif kind == "merge":
                value.update(copy.deepcopy(op["value"]))
            else:
                number = value.get(op["column"], 0)
                if not _number(number):
                    raise TableInvalid(f"incr on a column of table {alias!r} that is not a number")
                value[op["column"]] = number + op["by"]
            if not table.accepts(value):
                raise TableInvalid(f"result does not match table {alias!r}")
            ttl = op.get("ttl_seconds") or self._ttl(table)
            row: dict[str, Any] = {"value": value}
            if ttl:
                row["expires_at_ms"] = now_ms + ttl * 1000
            if before is not None and table.ttl_from == "create":
                row.pop("expires_at_ms", None)
                if "expires_at_ms" in before:
                    row["expires_at_ms"] = before["expires_at_ms"]
            seq += 1
            row["etag"] = sha256(canonical(["wf.local.etag", alias, key, seq]))
            scratch[alias][key] = row
            results.append(
                {"table": alias, "key": key, "etag": row["etag"], "value": copy.deepcopy(value), "action": kind}
            )
        if conflicts:
            return {"ok": False, "results": [], "conflicts": conflicts}
        self.rows, self._seq = scratch, seq
        return {"ok": True, "results": results, "conflicts": []}
