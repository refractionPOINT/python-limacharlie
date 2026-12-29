"""The entries of ``reads`` in a ``workflow_connection`` record: which searches ``http.query@1`` may send as a POST.

This module says two things. A value that YAML took for something else than text, such as a date, when a record is
written from a file. And a step that doesn't fit the entry it names, when the record is beside the project.

Whether an entry is a read at all is for the service to say, when the record is saved: it has the rules and the tables of
the clouds. No message repeats a value of a record.
"""

from __future__ import annotations

import ast
import datetime
import re
from collections.abc import Iterator, Mapping
from typing import Any

# A 404 is an answer to these, and they are sent again after an error of the service.
HTTP_READS = frozenset({"http.get@1", "http.query@1"})

_PLACE = re.compile(r"\{([^{}]*)\}")
_QUOTE = "Put it in quotes."


def _yaml_took(value: Any) -> str | None:
    """What YAML made of a text without quotes, or None"""
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, (datetime.date, datetime.time)):
        return "a date"
    return "binary data" if isinstance(value, bytes) else None


def _wrong(at: str, value: Any) -> Iterator[str]:
    if took := _yaml_took(value):
        yield f"{at} has to be text, and YAML reads it as {took}. {_QUOTE}"


def _names(at: str, value: Any) -> Iterator[str]:
    for name in value if isinstance(value, dict) else ():
        if took := _yaml_took(name):
            yield f"a name in {at} has to be text, and YAML reads it as {took}. {_QUOTE}"


def _in_json(at: str, value: Any) -> Iterator[str]:
    """What JSON has no form for, at any depth. A number and a boolean are what they look like"""
    if isinstance(value, dict):
        yield from _names(at, value)
        for name, item in value.items():
            yield from _in_json(f"{at}.{name}", item)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _in_json(f"{at}[{i}]", item)
    elif isinstance(value, (datetime.date, datetime.time, bytes)):
        yield from _wrong(at, value)


def is_form(entry: Mapping[str, Any]) -> bool:
    """Whether the body of an entry is a form. The action of an older service of AWS is a field of one"""
    if "body" in entry:
        return entry["body"] == "form"
    action = entry.get("action")
    return isinstance(action, str) and action != "" and "." not in action


def not_text(data: Any) -> str | None:
    """The first value of ``reads`` that has to be text and that YAML took for something else, or None"""
    entries = data.get("reads") if isinstance(data, dict) else None
    for i, entry in enumerate(entries if isinstance(entries, list) else ()):
        if isinstance(entry, dict) and (found := next(_entry_faults(f"reads[{i}]", entry), None)):
            return found
    return None


def _entry_faults(at: str, entry: dict[str, Any]) -> Iterator[str]:
    yield from _names(at, entry)
    for field in ("name", "path", "body", "action"):
        yield from _wrong(f"{at}.{field}", entry.get(field))
    for field in ("query", "headers"):
        params = entry.get(field)
        yield from _names(f"{at}.{field}", params)
        for name, param in params.items() if isinstance(params, dict) else ():
            if isinstance(param, dict):
                yield from _wrong(f"{at}.{field}.{name}.value", param.get("value"))
    free = entry.get("free")
    for j, name in enumerate(free if isinstance(free, list) else ()):
        yield from _wrong(f"{at}.free[{j}]", name)
    fixed = entry.get("fixed")
    yield from _in_json(f"{at}.fixed", fixed)
    if is_form(entry) and isinstance(fixed, dict):
        for name, value in fixed.items():
            for item in value if isinstance(value, list) else [value]:
                yield from _wrong(f"{at}.fixed.{name}", item)


def _plain(name: str) -> str:
    """A name as the most tolerant services read it: its letters and digits"""
    return "".join(c for c in name.casefold() if c.isalnum())


def _parts(node: ast.expr | None) -> dict[str, ast.expr] | None:
    """The members of a dict as it stands in the flow, or None when only a run knows their names"""
    if not isinstance(node, ast.Dict):
        return None
    out = {}
    for key, value in zip(node.keys, node.values):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            return None
        out[key.value] = value
    return out


def _fixed_or_closed(what: str, name: str, fixed: Any, free: Any) -> str | None:
    if _plain(name) in {_plain(str(n)) for n in fixed}:
        return f"the connection sets the {what} {name} itself; leave it out of the step"
    # page[size] is a member of page to some services, so only the service can say whether that fits.
    if not {_plain(name), _plain(re.split(r"[.\[]", name)[0])} & {_plain(str(n)) for n in free}:
        return f"the connection doesn't leave the {what} {name} to the step; add it to `free` of the entry"
    return None


def call_fault(data: Mapping[str, Any], args: ast.expr | None) -> tuple[str, ast.expr] | None:
    """Why the service refuses a step's read by its entry, and where that stands in the flow. None when it doesn't, or
    when only a run knows"""
    given = _parts(args)
    if given is None or not isinstance(named := given.get("entry"), ast.Constant):
        return None
    entry = entry_named(data, named.value)
    if entry is None:
        return f"the connection has no read {named.value}; add it to `reads` of the record, or use a name that is there", named
    form = is_form(entry)
    if other := given.get("json" if form else "form"):
        right = "a form; write it as `form`" if form else "JSON; write it as `json`"
        return f"the connection says that the body is {right}", other
    path = entry.get("path")
    params = _parts(given["params"]) if "params" in given else {}
    if isinstance(path, str) and params is not None and set(_PLACE.findall(path)) != params.keys():
        return "`params` has to have exactly the places of the entry's path", given.get("params", named)
    for field, what in (("query", "query parameter"), ("headers", "header")):
        entries = entry.get(field) if isinstance(entry.get(field), dict) else {}
        free = [n for n, p in entries.items() if isinstance(p, dict) and p.get("free") is True]
        for name, node in (_parts(given.get(field)) or {}).items():
            if why := _fixed_or_closed(what, name, entries.keys() - free, free):
                return why, node
    # The service refuses a record in which these are something else. Here it is only no reason to stop.
    fixed, free = entry.get("fixed"), entry.get("free")
    fixed, free = fixed if isinstance(fixed, dict) else {}, free if isinstance(free, list) else []
    for name, node in (_parts(given.get("form" if form else "json")) or {}).items():
        if why := _fixed_or_closed("field", name, fixed, free):
            return why, node
    return None


def entry_named(data: Mapping[str, Any], name: Any) -> dict[str, Any] | None:
    entries = data.get("reads")
    return next((e for e in entries if isinstance(e, dict) and e.get("name") == name), None) if isinstance(entries, list) else None
