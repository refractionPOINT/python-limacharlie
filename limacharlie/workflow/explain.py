"""Say which field of a refused Workflows document is wrong and what is allowed.

The sentences are the ones the service uses, so a mistake reads the same when
the SDK finds it offline and when a write is refused. They never hold a value
of the document: people paste credentials into the wrong field.
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_MESSAGE_BYTES = 512
_MAX_FIELD_BYTES = 256

# Definitions whose rule is a pattern, or whose range needs more than its bounds.
_WORDS = {
    "id": 'a string that starts with a lowercase letter and then has at most 63 lowercase letters, digits, "_" or "-"',
    "hash": "a string of 64 lowercase hexadecimal characters (a SHA-256 digest)",
    "oid": "a string holding an organization ID (a lowercase UUID)",
    "dec": "a string holding a whole number of at most 19 digits",
    "pos_dec": "a string holding a whole number of at most 19 digits, 1 or more, without leading zeros",
    "path": "a string of 1 to 256 characters without a backslash or an empty path segment",
    "key": "a string of 1 to 128 characters",
    "runkey": "a string of 1 to 256 bytes without control characters",
    "decider": "an email address or key:<id>, the ID of an API key",
    "finding_note": "one line of 1 to 512 characters without control characters",
    "record_key": "a string of 1 to 256 bytes without control characters",
    "table_ttl": "0 (rows never expire, needs max_records) or a whole number from 60 to 31536000",
}
_KINDS = {
    "object": "an object",
    "array": "a list",
    "string": "a string",
    "number": "a number",
    "integer": "a number",
    "boolean": "a boolean",
}

# How the tokens of common services start.
_TOKEN = re.compile(
    r"gh[pousr]_|github_pat_|glpat-|xox[a-z]-|[sr]k[_-](?:live|test|proj|ant)[_-]|A[KS]IA[A-Z0-9]|AIza|eyJ"
)


def plain_name(name: Any) -> bool:
    """Report whether a name written in a document may be shown.

    At most 64 letters, digits, _ and -, and not shaped like a key (a UUID, 16
    or more letters and digits mixed in one word, or a well-known token prefix).
    """
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", name):
        return False
    if _TOKEN.match(name):
        return False
    if re.fullmatch(r"[0-9a-fA-F]{32}", name.replace("-", "")):
        return False
    return not any(len(word) >= 16 and re.search("[0-9]", word) for word in re.split("[_-]", name))


class _Spot:
    """A place in a document.

    hidden means that a name below path may not be shown, so path is the closest
    parent that can be. below is the path under that name, and lost means that
    it has a name that may not be shown either.
    """

    def __init__(self, path="", hidden=False, below="", lost=False, root="the record"):
        self.path, self.hidden, self.below, self.lost, self.root = path, hidden, below, lost, root

    def _add(self, part, shown=True):
        if self.lost:
            return self
        base = self.below if self.hidden else self.path
        if shown and len(base) + len(part) <= _MAX_FIELD_BYTES:
            joined = base + part if base else part.removeprefix(".")
            if self.hidden:
                return _Spot(self.path, True, joined, root=self.root)
            return _Spot(joined, root=self.root)
        return _Spot(self.path, True, self.below, lost=self.hidden, root=self.root)

    def field(self, name):
        return self._add(f".{name}", plain_name(name))

    def item(self, index):
        return self._add(f"[{index}]")

    def says(self, rule):
        if self.hidden:
            where = f"an entry of {self.path} whose name is not shown" if self.path else "a field whose name is not shown"
            if self.lost:
                where = f"a part of {where}"
            elif self.below:
                where = f"{self.below} in {where}"
        else:
            where = self.path or self.root
        text = f"{where} {rule}"
        if where != self.root and self.root != "the record":
            text = f"{self.root}: {text}"
        # Every part is ASCII: shown names, numbers and text of the schema.
        return text if len(text) <= MAX_MESSAGE_BYTES else text[: MAX_MESSAGE_BYTES - 3] + "..."


def _kind_of(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    return {str: "a string", list: "a list", dict: "an object"}.get(type(value), "another type")


def _list(names, last):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" {last} " + names[-1]


def _distance(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a):
        diagonal, row[0] = row[0], i + 1
        for j, y in enumerate(b):
            cost = diagonal + (x != y)
            diagonal = row[j + 1]
            row[j + 1] = min(cost, row[j] + 1, row[j + 1] + 1)
    return row[-1]


def _closest(name, known):
    def fold(text):
        return text.replace("_", "").replace("-", "").lower()

    best, distance = "", 4
    for candidate in known:
        n = _distance(fold(name), fold(candidate))
        if n < distance and n <= max(1, len(fold(candidate)) // 4):
            best, distance = candidate, n
    if best or len(name) < 4:
        return best
    # hosts for http_hosts: the only known name that ends in it.
    ends = [k for k in known if k.endswith("_" + name.lower())]
    return ends[0] if len(ends) == 1 else ""


class _Explainer:
    def __init__(self, defs):
        self.defs = defs

    def resolve(self, s):
        name = ""
        while "$ref" in s:
            name = s["$ref"].split("/")[-1]
            s = {**self.defs[name], **{k: v for k, v in s.items() if k != "$ref"}}
        return s, name

    def describe(self, s):
        """Complete "must be" for what the schema accepts"""
        s, name = self.resolve(s)
        if name in _WORDS:
            return _WORDS[name]
        if "const" in s:
            return json.dumps(s["const"])
        if "enum" in s:
            return "one of the documented strings" if len(s["enum"]) > 12 else "one of the strings " + _list(s["enum"], "or")
        if "oneOf" in s:
            return "one of the documented forms"
        kind = s.get("type")
        if kind == "integer":
            if s["maximum"] >= (1 << 53) - 1:
                return f"a whole number, {s['minimum']} or more"
            return f"a whole number from {s['minimum']} to {s['maximum']}"
        if kind == "string":
            if "pattern" in s:
                return "a string in the documented format"
            if "contentEncoding" in s:
                return "a base64 string"
            if s.get("maxLength"):
                return f"a string of {s.get('minLength', 0)} to {s['maxLength']} characters"
        return {"boolean": "a boolean (true or false)"}.get(kind) or _KINDS.get(kind, "valid")

    def must(self, s, value, at):
        rule = "must be " + self.describe(s)
        s, _ = self.resolve(s)
        if "const" in s:
            want = _kind_of(s["const"])
        else:
            want = "a string" if "enum" in s else _KINDS.get(s.get("type"), "")
        got = _kind_of(value)
        return at.says(rule + (f", not {got}" if want and want != got else ""))

    def size(self, n, low, high, at):
        if high is not None and low and not low <= n <= high:
            return at.says(f"must hold from {low} to {high} entries")
        if high is not None and n > high:
            return at.says(f"must hold at most {high} entries")
        if n < low:
            return at.says(f"must hold at least {low} entries")
        return None

    def explain(self, ref, value, at, accepts):
        """Return the first problem, or None when the value is valid

        accepts tells whether a schema accepts a value: the validator decides,
        this class only finds the place and the words.
        """
        if accepts(ref, value):
            return None
        s, _ = self.resolve(ref)
        if s.get("type") == "object" and isinstance(value, dict):
            return self.object(s, value, at, accepts)
        if s.get("type") == "array" and isinstance(value, list):
            problem = self.size(len(value), s.get("minItems", 0), s.get("maxItems"), at)
            if problem:
                return problem
            for index, item in enumerate(value):
                problem = self.explain(s["items"], item, at.item(index), accepts)
                if problem:
                    return problem
                if s.get("uniqueItems") and item in value[:index]:
                    return at.item(index).says("repeats an earlier entry")
        return self.must(ref, value, at)

    def object(self, s, value, at, accepts):
        props = s.get("properties", {})
        names = sorted(value, key=str)
        if "version" in value and "version" in props:
            problem = self.explain(props["version"], value["version"], at.field("version"), accepts)
            if problem:
                return problem
        if s.get("additionalProperties") is False:
            for name in names:
                if name not in props:
                    return self.unknown(props, name, at)
        problem = self.size(len(value), s.get("minProperties", 0), s.get("maxProperties"), at)
        if problem:
            return problem
        for name in s.get("required", ()):
            if name not in value:
                return at.field(name).says("is required and must be " + self.describe(props.get(name, {})))
        for name in names:
            if "propertyNames" in s and not accepts(s["propertyNames"], name):
                return at.field(name).says(
                    "does not have an allowed name; a name must be " + self.describe(s["propertyNames"])
                )
            sub = props.get(name, s.get("additionalProperties", {}))
            problem = self.explain(sub, value[name], at.field(name), accepts)
            if problem:
                return problem
        return at.says("is not valid")

    def unknown(self, props, name, at):
        known = sorted(props)
        where = at.field(name)
        hint = f"; the known fields are {_list(known, 'and')}" if 0 < len(known) <= 12 else ""
        if where.lost or (where.hidden and not at.hidden):
            return at.says("has an unknown field, whose name is not shown" + hint)
        close = _closest(name, known)
        if close:
            return where.says(f"is not a known field; did you mean {close}?")
        for parent in known:
            if name in self.resolve(props[parent])[0].get("properties", {}):
                return where.says(f"is not a known field here; did you mean {parent}.{name}?")
        return where.says("is not a known field" + hint)


def explain(defs: dict, name: str, value: Any, accepts: Any, at: str = "") -> str | None:
    """Return one sentence on why value is not a valid document of the named schema

    Args:
        defs: Definitions of the bundled schema.
        name: Definition that refused the document.
        value: The document.
        accepts: Function of a schema and a value that tells whether it is valid.
        at: Path of value in a larger document.

    Returns:
        str: The field and what is allowed there, never a value. None when the
        document is valid.
    """
    # Other documents, and bare values such as a digest, go by their schema name.
    root = "the record" if at or name in ("Policy", "WorkflowRecord", "WorkflowTable") else name
    return _Explainer(defs).explain({"$ref": "#/$defs/" + name}, value, _Spot(at, root=root), accepts)
