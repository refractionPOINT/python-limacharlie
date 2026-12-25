"""JSON for the CLI's output, on Python's own ``json``.

This used orjson, a native extension, until four memory-safety and
correctness advisories were published for it with no fixed release
(GHSA-x24x-6cph-g679, GHSA-gxwc-9pfr-x84p, GHSA-8w9h-qcf8-jg86 and
GHSA-xx49-6mph-j9xm). What goes through here is often data that an attacker
can influence, such as the fields of an event, so orjson is not used even
when it is installed.

Plain ``json.dumps`` and ``json.loads`` do not write and accept the same
things as orjson. The functions here keep what scripts that read the output
rely on: text is not escaped to ASCII, NaN and Infinity are ``null``, a
datetime is ISO 8601, and what cannot be encoded is a ``TypeError``.

Usage:
    from limacharlie.json_compat import dumps, loads, dumps_pretty

    # Compact JSON (no extra whitespace)
    s = dumps({"key": "value"})

    # Pretty-printed JSON (2-space indent)
    s = dumps_pretty({"key": "value"})

    # Parse JSON (str or bytes)
    obj = loads('{"key": "value"}')
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import math
import re
import uuid
from typing import Any

# Every level of pretty-printed JSON is indented further, so the output grows
# with the square of the depth: 20 KB of brackets would become 200 MB.
_MAX_PRETTY_DEPTH = 254

_CONTAINERS = (dict, list, tuple)

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _deeper_than(data: Any, limit: int) -> bool:
    """Whether objects and lists are nested in more than ``limit`` levels."""
    level = [data] if isinstance(data, _CONTAINERS) else []
    for _ in range(limit):
        if not level:
            return False
        # By identity, so that a value that contains itself does not multiply.
        level = list({
            id(v): v
            for c in level
            for v in (c.values() if isinstance(c, dict) else c)
            if isinstance(v, _CONTAINERS)
        }.values())
    return bool(level)


def _default(value: Any) -> Any:
    """Turn a value that ``json`` does not know into one that it does."""
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in dataclasses.fields(value) if not f.name.startswith("_")}
    raise TypeError(f"Type is not JSON serializable: {type(value).__name__}")


def _plain(value: Any) -> Any:
    """Copy a value into what ``json`` can write as valid JSON.

    Python's encoder has no hook for a key or for a float, so a document with
    a date as a key, or with NaN in it, has to be rewritten first.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, dict):
        copy = {}
        for k, v in value.items():
            if not isinstance(k, (str, int)):
                k = _plain(k)
                if isinstance(k, (dict, list)):
                    raise TypeError("A JSON object key cannot be an object or a list")
            copy[k] = _plain(v)
        return copy
    if isinstance(value, (list, tuple)):
        items = []
        for v in value:
            items.append(_plain(v))
        return items
    return _plain(_default(value))


def _encode(data: Any, **layout: Any) -> str:
    def encode(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, default=_default, **layout)

    try:
        try:
            document = encode(data)
        except (TypeError, ValueError):
            # Rare, so only then pay for a copy: a key that is not a JSON
            # scalar, NaN or Infinity, or something that has no JSON form.
            document = encode(_plain(data))
    except RecursionError:
        raise TypeError("Not JSON serializable: nested too deeply, or contains itself") from None
    except ValueError as e:
        raise TypeError(f"Not JSON serializable: {e}") from e

    # Half of a surrogate pair, which "\ud800" in a parsed document can be,
    # has no UTF-8 form: printing it would fail. It only occurs in a string,
    # where the escape is valid.
    if document.isascii():
        return document
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", document)


def dumps(data: Any) -> str:
    """Serialize to compact JSON string (no extra whitespace).

    Args:
        data: Any JSON-serializable Python object.

    Returns:
        Compact JSON string.

    Raises:
        TypeError: A value or a key has no JSON form.
    """
    return _encode(data, separators=(",", ":"))


def dumps_pretty(data: Any) -> str:
    """Serialize to pretty-printed JSON (2-space indent).

    Args:
        data: Any JSON-serializable Python object.

    Returns:
        Pretty-printed JSON string.

    Raises:
        TypeError: A value or a key has no JSON form, or the data is nested
            more than 254 levels deep.
    """
    if _deeper_than(data, _MAX_PRETTY_DEPTH):
        raise TypeError(f"Nested more than {_MAX_PRETTY_DEPTH} levels deep, too deep for indented JSON")
    return _encode(data, indent=2)


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Parse JSON from a string or from UTF-8 bytes.

    Args:
        data: JSON string or bytes.

    Returns:
        Parsed Python object.

    Raises:
        json.JSONDecodeError: The input is not JSON, not UTF-8, or nested
            too deeply. It is a ``ValueError``.
    """
    try:
        return json.loads(data if isinstance(data, str) else str(data, "utf-8"))
    except json.JSONDecodeError:
        raise
    except RecursionError:
        raise json.JSONDecodeError("Nested too deeply", "", 0) from None
    except ValueError as e:
        # Bytes that are not UTF-8, or an integer of thousands of digits.
        raise json.JSONDecodeError(str(e), "", 0) from e
