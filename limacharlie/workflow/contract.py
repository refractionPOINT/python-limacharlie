"""Strict Workflows wire documents from the pinned public contract."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from functools import partial
from pathlib import Path
from typing import Any

import rfc8785

from .explain import explain

_ROOT = Path(__file__).parent
SCHEMA = json.loads((_ROOT / "schema.json").read_bytes())
DEFS = SCHEMA["$defs"]
ROUTES = {k: v for k, v in json.loads((_ROOT / "routes.json").read_bytes()).items() if v["path"]}
CATALOG = json.loads((_ROOT / "catalog.json").read_bytes())
LIMITS = CATALOG["limits"]
MAX_SAFE = (1 << 53) - 1


def _fits(pattern, value):
    # Of a pattern with an end, all of the value: "$" alone would let a line break follow.
    return (re.fullmatch if pattern.endswith("$") else re.search)(pattern, value)


def sha256(data: bytes) -> str:
    """Hash exact bytes as lowercase SHA-256"""
    return hashlib.sha256(data).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _check(value, depth=0):
    if depth > 64:
        raise ValueError("JSON nesting exceeds 64")
    kind = type(value)
    if kind is str:
        value.encode()
    elif kind in (float, int):
        if not -MAX_SAFE <= value <= MAX_SAFE:
            raise ValueError("non-interoperable number")
    elif kind is list:
        for item in value:
            _check(item, depth + 1)
    elif kind is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("non-string JSON key")
            key.encode()
            _check(item, depth + 1)
    elif value is not None and kind is not bool:
        raise ValueError("invalid JSON value")


def _float(token: str) -> float:
    value = float(token)
    if value == 0 and re.search("[1-9]", token.lower().partition("e")[0]):
        raise ValueError("nonzero number underflowed")
    return value


def loads(raw: bytes | str) -> Any:
    """Read one UTF-8 document without duplicate keys, unsafe numbers or surrogate replacement"""
    try:
        value = json.loads(
            raw.decode("utf-8") if isinstance(raw, bytes) else raw,
            object_pairs_hook=_pairs,
            parse_float=_float,
        )
        _check(value)
        return value
    except (ValueError, RecursionError):
        raise ValueError("invalid Workflows JSON") from None


def canonical(value: Any) -> bytes:
    """Encode a generated document in RFC 8785 form"""
    _check(value)
    return rfc8785.dumps(value)


def binary(text: str) -> bytes:
    """Decode standard padded base64 and require zero pad bits"""
    value = base64.b64decode(text, validate=True)
    if base64.b64encode(value).decode() != text:
        raise ValueError("non-canonical base64")
    return value


def validate(name: str, value: Any, at: str = "", defs: dict[str, Any] = DEFS) -> None:
    """Check a named wire document including byte limits and strict integer tokens

    The ValueError says which field is wrong and what is allowed there, never
    its value. at is the path of value in the document the caller wrote. defs has
    the types: those of one generation for what an operation takes and answers.
    """
    if name not in defs:
        raise ValueError("unknown Workflows schema")
    _check(value)
    try:
        _shape(defs[name], value, name, defs=defs)
    except ValueError:
        accepts = partial(_accepts, defs=defs)
        raise ValueError(explain(defs, name, value, accepts, at) or f"invalid {name}") from None


# These codes explain a reply, and no request has one. A later service may send
# one that this version does not list: the rest of the answer is still good.
REASON = re.compile(r"[A-Za-z][A-Za-z_]{0,63}")
_OPEN_CODES = frozenset(f"#/$defs/{name}" for name in ("reason", "output_omitted"))
# In a reply, a value of any other closed list that this version does not know.
_LATER_VALUE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")

# An unknown field or value in one of these refuses the reply: what a reviewer
# grants with a release is never shown with something missing or not understood,
# and the digest of a manifest covers all of it.
_NEVER_PROJECTED = frozenset({"Policy", "Capabilities", "BindingDetail", "Manifest"})


def project(name: str, value: Any) -> tuple[Any, list[str]]:
    """Check a reply, setting aside the object fields that this contract does not know

    A released SDK then keeps working with a service that has more optional
    fields. A value that a closed list of this contract does not have stays as
    it is, as text: a caller shows it, and never takes it for one it knows. Only
    where alternatives are told apart by their values must each one be known.
    Everything else is checked as validate does. Returns the known part
    and the sorted paths of the other fields: "*" stands for a map key or an
    index, and a path never holds a value. The given value is not changed: give
    that one to the caller, who then sees every field that the service sent.

    Only for replies: a request, a record or a file with an unknown field must
    fail, or its author would believe that the field took effect. The same goes
    for a value that is not in its list.
    """
    ref = {"$ref": "#/$defs/" + name}
    try:
        validate(name, value)
        return value, []
    except ValueError:
        dropped: set[str] = set()
        try:
            known = _prune(ref, value, "", dropped)
            _check(known)
            _shape(ref, known, name, later=True)
        except (KeyError, ValueError):
            known = None
        if known is None:
            raise
    return known, sorted(dropped)


def unknown_fields(name: str, value: Any) -> list[str]:
    """The fields of a record that this contract does not know, such as ``monitor.new_field``

    "*" stands for a map key or an index, and no value is in a path. A write
    that builds a record itself must not remove them without a word.
    """
    found: set[str] = set()

    def walk(s, value, path):
        if "$ref" in s:
            s = DEFS[s["$ref"].split("/")[-1]]
        if isinstance(value, dict):
            props, extra = s.get("properties", {}), s.get("additionalProperties", {})
            for key, child in value.items():
                if key in props:
                    walk(props[key], child, [*path, key])
                elif extra is False:
                    found.add(".".join([*path, key if re.fullmatch("[A-Za-z0-9_.-]{1,64}", key) else "?"]))
                elif isinstance(extra, dict):
                    walk(extra, child, [*path, "*"])
        elif isinstance(value, list):
            for item in value:
                walk(s.get("items", {}), item, [*path, "*"])

    walk(DEFS[name], value, [])
    return sorted(found)


def _prune(s, value, path, dropped):
    # Only removes. The caller checks what is left. Raises ValueError when the
    # value cannot match whatever is removed.
    if "$ref" in s:
        name = s["$ref"].split("/")[-1]
        if name in _NEVER_PROJECTED:
            _shape(DEFS[name], value, path)
            return value
        return _prune(DEFS[name], value, path, dropped)
    if "oneOf" in s:
        return _prune_one_of(s["oneOf"], value, path, dropped)
    if isinstance(value, dict):
        props, extra = s.get("properties", {}), s.get("additionalProperties", {})
        for key in s.get("required", ()):
            # These tell alternatives apart without a walk through them.
            if key not in value or props[key].get("const", value[key]) != value[key]:
                raise ValueError(f"invalid {path}/{key}")
        out = {}
        for key, child in value.items():
            if key in props:
                out[key] = _prune(props[key], child, f"{path}/{key}", dropped)
            elif extra is False:
                dropped.add(f"{path}/{key if re.fullmatch('[A-Za-z0-9_.-]{1,64}', key) else '?'}")
            else:
                out[key] = _prune(extra, child, path + "/*", dropped)
        return out
    if isinstance(value, list) and "items" in s:
        return [_prune(s["items"], item, path + "/*", dropped) for item in value]
    return value


def _prune_one_of(variants, value, path, dropped):
    # As sent, or else pruned for it: exactly one alternative must match.
    # With two, nothing says which one the sender meant.
    strict = sum(_accepts(variant, value) for variant in variants)
    if strict:
        if strict > 1:
            raise ValueError(f"ambiguous {path}")
        return value
    found = []
    for variant in variants:
        mine: set[str] = set()
        try:
            known = _prune(variant, value, path, mine)
            _shape(variant, known, path)
        except ValueError:
            continue
        found.append((known, mine))
    if len(found) != 1:
        raise ValueError(f"invalid {path}")
    dropped |= found[0][1]
    return found[0][0]


def _accepts(schema, value, defs=DEFS):
    try:
        _shape(schema, value, "", defs=defs)
    except ValueError:
        return False
    return True


def _shape(s, value, path, later=False, defs=DEFS):
    # Only the pinned schema vocabulary is interpreted here. Never resolve remote
    # references or interpret a project schema. Compilation belongs to workflow-tool.
    if "$ref" in s:
        if s["$ref"] in _OPEN_CODES and isinstance(value, str) and REASON.fullmatch(value):
            return
        name = s["$ref"].split("/")[-1]
        later = later and name not in _NEVER_PROJECTED
        s = {**defs[name], **{k: v for k, v in s.items() if k != "$ref"}}
    kind = s.get("type")
    if "oneOf" in s:
        matches = 0
        for variant in s["oneOf"]:
            try:
                _shape(variant, value, path, defs=defs)
            except ValueError:
                continue
            matches += 1
        if matches == 1:
            return
    elif "const" in s:
        # One text is a closed list of one. Where it must be there, it tells alternatives apart: _prune refuses another.
        known = s["const"]
        if type(value) is type(known) and (value == known or later and isinstance(known, str) and _LATER_VALUE.fullmatch(value)):
            return
    elif "enum" in s:
        if value in s["enum"] or later and isinstance(value, str) and _LATER_VALUE.fullmatch(value):
            return
    elif kind == "object" and isinstance(value, dict):
        if not s.get("minProperties", 0) <= len(value) <= s.get("maxProperties", math.inf):
            raise ValueError(f"invalid property count in {path}")
        for key in s.get("required", ()):
            if key not in value:
                raise ValueError(f"missing {path}/{key}")
        for key, child in value.items():
            if "propertyNames" in s:
                _shape(s["propertyNames"], key, path, later, defs)
            props = s.get("properties", {})
            sub = props.get(key, s.get("additionalProperties", {}))
            if sub is False:
                raise ValueError(f"unexpected field in {path}")
            _shape(sub, child, path + "/" + (key if key in props else "*"), later, defs)
        return
    elif kind == "array" and isinstance(value, list):
        if s.get("minItems", 0) <= len(value) <= s.get("maxItems", math.inf):
            for index, item in enumerate(value):
                _shape(s["items"], item, f"{path}/{index}", later, defs)
            if s.get("uniqueItems") and len({canonical(v) for v in value}) != len(value):
                raise ValueError(f"duplicate item in {path}")
            return
    elif kind == "string" and isinstance(value, str):
        if (
            s.get("minLength", 0) <= len(value) <= s.get("maxLength", math.inf)
            and len(value.encode()) <= s.get("x-maxBytes", math.inf)
            and ("pattern" not in s or _fits(s["pattern"], value))
        ):
            if s.get("contentEncoding") == "base64":
                binary(value)
            return
    elif kind == "integer" and type(value) is int and s["minimum"] <= value <= s["maximum"]:
        return
    elif kind == "boolean" and type(value) is bool:
        return
    elif kind == "number" and type(value) in (float, int):
        return
    elif not s:
        return
    raise ValueError(f"invalid {path}")
